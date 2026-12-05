"""Нагрузочный клиент: `redis-benchmark` с нескольких профилей.

Замер идёт из отдельного пода с закреплённым образом, а не из пода данных:
клиент и сервер не должны делить один CPU-лимит, иначе цифры описывают
конкуренцию за ядро, а не Redis или Valkey. Один и тот же клиент для всех
четырёх вариантов делает сравнение сопоставимым.

Ключи профиля живут в одном слоте: у Sentinel-вариантов это просто префикс,
у кластера — литеральный хеш-тег, который указывает на слот конкретного
мастера. Поэтому кластерный вариант меряется по каждому шарду отдельно, прямо
по IP мастера, а итог складывается: `--cluster` разложил бы ключи по слотам
сам, и тогда часть GET промахивалась бы мимо записанного значения.

Размер записи подобран под диск стенда: на 5 ГиБ network-ssd последовательная
запись (`dd oflag=direct`) давала около 16 МБ/с, и AOF с `appendfsync everysec`
упирался в те же 16 МБ/с. Сейчас под данные отдано 10 ГиБ, но профили не
менялись, поэтому старый замер остаётся нижней границей. Если гнать больше,
мастер перестаёт отвечать Sentinel на `down-after-milliseconds` и вместо
замера движка получается замер failover. Поэтому у профиля разделены
параметры чтения и записи: читать можно глубоким пайплайном (память), писать
— так, чтобы AOF успевал.
"""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from redis.crc import key_slot

from .cluster import Kube, exec_argv, run_command
from .models import LabError
from .parsing import parse_info

# Тот же образ и digest, что у CloudPirates: клиент не должен отличаться от
# сервера по версии протокола, а плавающих тегов в стенде нет.
BENCH_IMAGE = (
    "docker.io/redis:8.12.0@sha256:"
    "56a1737794e36c3ebe8a4544a8ab421af3ab1a6488fb2238aec228c404933fed"
)
BENCH_PREFIX = "redis-benchmark"
BENCH_LABELS = {"app.kubernetes.io/name": "redis-benchmark"}
KEY_PREFIX = "perf:key"

# Замер задержки идёт одним клиентом без пайплайна, поэтому его объём задан
# отдельно: миллион запросов в таком режиме шёл бы десятки минут и упирался
# в таймаут kubectl exec.
LATENCY_REQUESTS = 20_000

# Сколько ждать, пока AOF допишется и перестанет переписываться, прежде чем
# мерить задержку. Дольше ждать смысла нет: перезапись на 200 МБ идёт минуты.
AOF_IDLE_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class Profile:
    """Один профиль нагрузки.

    `clients`/`pipeline` — для чтения, `write_clients`/`write_pipeline` — для
    записи. Разделение нужно из-за диска: чтение держит глубокий пайплайн,
    запись идёт медленнее, чтобы AOF успевал, а Sentinel не считал мастер
    мёртвым.
    """

    name: str
    keyspace: int
    data_size: int
    clients: int
    pipeline: int
    requests: int
    threads: int = 1
    write_clients: int | None = None
    write_pipeline: int | None = None

    @property
    def preload_requests(self) -> int:
        """Сколько SET сделать до замера, чтобы GET читал существующие ключи."""

        return self.keyspace

    @property
    def set_clients(self) -> int:
        return self.write_clients or self.clients

    @property
    def set_pipeline(self) -> int:
        return self.write_pipeline or self.pipeline


# Замеры чтения упираются в сеть и CPU клиента — их можно наращивать сколько
# угодно. Запись упирается в диск: на 5 ГиБ network-ssd замер давал 15,8 МБ/с
# (`dd oflag=direct`), и если гнать больше, AOF перестаёт успевать, мастер не отвечает Sentinel на `down-after-milliseconds` и вместо
# замера движка получается замер failover. Поэтому в профилях объём записи
# держится около 5 МБ/с, а «мощнее» растёт глубина чтения, число клиентов и
# объём выборки.
PROFILES: dict[str, Profile] = {
    # Максимальная пропускная способность: мелкое значение, глубокий пайплайн,
    # четыре потока клиента. Чтение даёт сотни тысяч rps и упирается в сеть.
    # Запись на 64 Б может идти глубоко: 100 тыс. rps — это 6,4 МБ/с AOF, диск
    # стенда (15,8 МБ/с) успевает. На крупных значениях пайплайн записи мельче
    # уже из-за байтов в секунду.
    "pipeline-64b": Profile(
        name="pipeline-64b",
        keyspace=200_000,
        data_size=64,
        clients=128,
        pipeline=32,
        requests=2_000_000,
        threads=4,
        write_clients=32,
        write_pipeline=16,
    ),
    # Пропускная способность на среднем размере: 1 КиБ, глубокий пайплайн.
    # Отдельный профиль показывает, где заканчивается сеть, а не разбор
    # мелких команд.
    "pipeline-1kb": Profile(
        name="pipeline-1kb",
        keyspace=100_000,
        data_size=1024,
        clients=128,
        pipeline=32,
        requests=1_000_000,
        threads=4,
        write_clients=6,
        write_pipeline=4,
    ),
    # Кэш-нагрузка: значение 1 КиБ. Чтение идёт глубоким пайплайном, запись —
    # умеренным: 1 КиБ на 5 тыс. rps это уже 5 МБ/с AOF.
    "mixed-1kb": Profile(
        name="mixed-1kb",
        keyspace=100_000,
        data_size=1024,
        clients=64,
        pipeline=16,
        requests=500_000,
        threads=4,
        write_clients=6,
        write_pipeline=4,
    ),
    # Крупное значение из README: 20 КиБ. Набор — 10 000 ключей, около 200 МБ
    # данных на вариант: при большем наборе перезапись AOF с copy-on-write
    # замедляет мастер и добавляет failover, которого в замере движка нет.
    "payload-20kb": Profile(
        name="payload-20kb",
        keyspace=10_000,
        data_size=20_480,
        clients=8,
        pipeline=4,
        requests=50_000,
        threads=4,
        write_clients=1,
        write_pipeline=1,
    ),
    # Очень крупное значение: проверяет сеть и память на объектах, близких к
    # реальным в кэше. Набор тот же по объёму — около 200 МБ.
    "payload-100kb": Profile(
        name="payload-100kb",
        keyspace=2_000,
        data_size=102_400,
        clients=4,
        pipeline=2,
        requests=10_000,
        threads=4,
        write_clients=1,
        write_pipeline=1,
    ),
    # Задержка без очереди: один клиент, без пайплайна, маленький набор.
    # 20 000 запросов: на распределённом стенде меньшая выборка съедается
    # разбросом p99.
    "latency-1kb": Profile(
        name="latency-1kb",
        keyspace=2_000,
        data_size=1024,
        clients=1,
        pipeline=1,
        requests=20_000,
    ),
}


@dataclass(frozen=True)
class Benchmark:
    """Результат одного прогона redis-benchmark по одному тесту."""

    title: str
    ops_per_s: float
    avg_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float


def parse_csv(output: str) -> list[Benchmark]:
    """Разобрать `--csv`: title, rps, avg, min, p50, p95, p99, max.

    В stdout кроме строк CSV бывает шапка вида `Cluster has N master nodes`,
    поэтому берём только строки, которые дают восемь полей и числовые значения.
    """

    results: list[Benchmark] = []
    for row in csv.reader(io.StringIO(output)):
        if len(row) != 8:
            continue
        try:
            values = [float(field) for field in row[1:]]
        except ValueError:
            continue
        results.append(
            Benchmark(
                # В custom-команде title — вся строка `SET key value`: значение
                # в 20 КиБ раздуло бы артефакт. Для отчёта хватает имени команды.
                title=row[0].strip().split(" ", 1)[0],
                ops_per_s=values[0],
                avg_ms=values[1],
                p50_ms=values[3],
                p95_ms=values[4],
                p99_ms=values[5],
                max_ms=values[6],
            )
        )
    return results


def find_hash_tag(slot: int, *, attempts: int = 200_000) -> str:
    """Найти короткий тег, CRC16 которого попадает ровно в нужный слот.

    Литеральный `{tag}` в ключе фиксирует слот: кластер тогда не отвечает
    MOVED, а замер читает и пишет один шард. Тег подбирается перебором, потому
    что CRC16 не обращается.
    """

    for index in range(attempts):
        tag = f"t{index}"
        if key_slot(tag.encode()) == slot:
            return tag
    raise ValueError(f"не удалось подобрать хеш-тег для слота {slot}")


def key_template(tag: str | None) -> str:
    if tag:
        return f"{KEY_PREFIX}:{{{tag}}}:__rand_int__"
    return f"{KEY_PREFIX}:__rand_int__"


def benchmark_argv(
    *,
    host: str,
    port: int,
    profile: Profile,
    command: str,
    tag: str | None,
    requests: int | None = None,
    clients: int | None = None,
    pipeline: int | None = None,
    threads: int | None = None,
) -> list[str]:
    """Аргументы redis-benchmark для custom-команды (SET/GET)."""

    args = [
        "redis-benchmark",
        "-h",
        host,
        "-p",
        str(port),
        "-n",
        str(requests if requests is not None else profile.requests),
        "-c",
        str(clients if clients is not None else profile.clients),
        "-P",
        str(pipeline if pipeline is not None else profile.pipeline),
        "--threads",
        str(threads if threads is not None else profile.threads),
        "-r",
        str(profile.keyspace),
        "--csv",
        command,
        key_template(tag),
    ]
    if command.upper() == "SET":
        args.append("x" * profile.data_size)
    return args


def run_in_bench(
    kube: Kube,
    bench_pod: str,
    args: list[str],
    *,
    timeout: float = 900,
) -> str:
    """Выполнить команду в поде клиента."""

    return run_command(
        exec_argv(
            namespace=kube.namespace,
            context=kube.context,
            pod=bench_pod,
            command=args,
        ),
        timeout=timeout,
    )


def redis_cli(kube: Kube, bench_pod: str, host: str, port: int, *args: str) -> str:
    """`redis-cli` из пода клиента к конкретному узлу."""

    return run_in_bench(
        kube,
        bench_pod,
        ["redis-cli", "-h", host, "-p", str(port), *args],
        timeout=120,
    )


def wait_server_ready(
    call: Callable[..., str],
    *,
    timeout_s: float = 300.0,
) -> None:
    """Дождаться, пока узел ответит на PING и перестанет грузить датасет.

    После failover новый мастер может ещё загружать RDB: `redis-benchmark` в
    этот момент получает `LOADING Redis is loading the dataset in memory` и
    завершается с кодом 1, а повтор профиля падает на том же месте. Ждём до
    первого запроса, чтобы повтор описывал движок, а не загрузку.
    """

    deadline = time.monotonic() + timeout_s
    last = "нет ответа"
    while True:
        try:
            pong = call("PING").strip()
            loading = parse_info(call("INFO", "persistence")).get("persistence", {}).get("loading", "0")
            last = f"PING={pong!r}, loading={loading}"
            if pong.endswith("PONG") and loading == "0":
                return
        except LabError as exc:
            last = str(exc).strip().splitlines()[-1][:200]
        if time.monotonic() > deadline:
            raise LabError(f"узел не готов к замеру за {timeout_s:.0f} с: {last}")
        time.sleep(1)


def wait_aof_idle(
    kube: Kube,
    bench_pod: str,
    host: str,
    port: int,
    *,
    timeout_s: float = AOF_IDLE_TIMEOUT_S,
) -> bool:
    """Дождаться, пока AOF не переписывается и RDB не сохраняется.

    Иначе замер задержки попадает в момент, когда мастер ждёт диск, и цифра
    описывает перезапись AOF, а не обработку команд. `False` — не дождались,
    это фиксируется в артефакте, но прогон не рвёт.
    """

    deadline = time.monotonic() + timeout_s
    while True:
        info = parse_info(redis_cli(kube, bench_pod, host, port, "INFO", "persistence")).get(
            "persistence", {}
        )
        busy = info.get("aof_rewrite_in_progress") == "1" or info.get("rdb_bgsave_in_progress") == "1"
        if not busy:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(1)


def _percentiles(raw: str) -> dict[str, float]:
    """`p50=0.001,p99=4.015` → микросекунды, как их отдаёт Redis.

    Redis 8 пишет перцентили с наносекундной точностью и не переводит их в
    целые: p50 у SET — это доли микросекунды. В миллисекундах такие значения
    округлились бы до нуля.
    """

    parsed: dict[str, float] = {}
    for chunk in raw.split(","):
        name, _, value = chunk.partition("=")
        if name and value:
            with suppress(ValueError):
                parsed[name] = float(value)
    return parsed


def server_latency(
    kube: Kube, bench_pod: str, host: str, port: int
) -> dict[str, float]:
    """Серверная задержка по `INFO latencystats`: без сети и без клиента.

    Клиентский p50 из пода на другом узле включает RTT (в этом стенде около
    5 мс), поэтому по нему нельзя сравнивать движки. Здесь — время от разбора
    команды до ответа на стороне сервера.
    """

    stats = parse_info(redis_cli(kube, bench_pod, host, port, "INFO", "latencystats")).get(
        "latencystats", {}
    )
    metrics: dict[str, float] = {}
    for command, prefix in (("set", "server_set"), ("get", "server_get")):
        percentiles = _percentiles(stats.get(f"latency_percentiles_usec_{command}", ""))
        for name in ("p50", "p99"):
            if name in percentiles:
                # Наносекунды целым числом: отчёт печатает float с одним
                # знаком, и микросекунды вида 0,001 превратились бы в 0,0.
                metrics[f"{prefix}_{name}_ns"] = float(round(percentiles[name] * 1000))
    return metrics


def bench_manifest(namespace: str, *, name: str, node: str, image: str = BENCH_IMAGE) -> dict[str, Any]:
    """Под клиента, жёстко привязанный к узлу.

    Клиент ставится не на узел с мастером: замер с того же узла идёт через
    loopback и даёт в разы больше, чем замер из соседней зоны (в этом стенде —
    десятые доли миллисекунды против пяти). Тогда таблица сравнивала бы не
    движки, а то, куда случайно сел под клиента.
    """

    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": BENCH_LABELS,
        },
        "spec": {
            "restartPolicy": "Never",
            "nodeName": node,
            "containers": [
                {
                    "name": "bench",
                    "image": image,
                    "command": ["sleep", "86400"],
                    # Клиентских подов по одному на узел. На узлах 4 vCPU
                    # клиенту отдаём до трёх ядер: он не должен быть узким
                    # местом раньше сервера, но и не вытесняет поды данных.
                    "resources": {
                        "requests": {"cpu": "250m", "memory": "256Mi"},
                        # Три ядра на время замера.
                        "limits": {"cpu": "3", "memory": "1Gi"},
                    },
                }
            ],
        },
    }


def ensure_bench_pods(
    kube: Kube, artifacts_dir: Path, node_zones: dict[str, str], image: str = BENCH_IMAGE
) -> dict[str, str]:
    """Создать по поду клиента на каждый узел и дождаться Ready.

    `node_zones` — имя узла → зона, как их отдаёт `Kube.node_zones()`.
    Возвращает зона → имя пода: для каждого замера берётся клиент из другой
    зоны.
    """

    # Спецификация пода неизменяема, а имя клиента закреплено за индексом
    # зоны: если на стенде остались клиенты прошлого прогона (например, с
    # другим набором узлов), `apply` упадёт на смене `nodeName`. Поэтому
    # сначала убираем всё, что помечено как клиент.
    with suppress(Exception):  # уборка не должна ронять прогон
        run_command(
            kube.base()
            + ["delete", "pod", "-l", "app.kubernetes.io/name=redis-benchmark", "--ignore-not-found"],
            timeout=300,
        )

    by_zone = {zone: node for node, zone in node_zones.items()}
    pods: dict[str, str] = {}
    manifests: list[dict[str, Any]] = []
    for index, (zone, node) in enumerate(sorted(by_zone.items())):
        name = f"{BENCH_PREFIX}-{index}"
        pods[zone] = name
        manifests.append(bench_manifest(kube.namespace, name=name, node=node, image=image))
    path = artifacts_dir / f"{BENCH_PREFIX}-pods.yaml"
    path.write_text(
        yaml.safe_dump_all(manifests, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    kube.apply(str(path))
    for name in pods.values():
        kube.wait_pod_ready(name, timeout_s=600)
    return pods


def remove_bench_pods(kube: Kube, pods: dict[str, str]) -> None:
    for name in pods.values():
        args = kube.base() + ["delete", "pod", name, "--ignore-not-found", "--wait=false"]
        with suppress(Exception):  # уборка не должна ронять прогон
            run_command(args, timeout=120)


def client_zone_for(target_zone: str, zones: list[str]) -> str:
    """Зона клиента: следующая по кругу, чтобы замер всегда шёл между зонами.

    Один и тот же переход для всех вариантов: мастер в `a` меряется из `d`,
    в `d` — из `e`, в `e` — из `a`. Иначе у вариантов с мастером в разных
    зонах отличалась бы ещё и цена перехода.
    """

    if not zones:
        raise ValueError("нет зон для выбора клиента")
    if target_zone not in zones:
        return min(zones)
    return zones[(zones.index(target_zone) + 1) % len(zones)]


def run_profile(
    kube: Kube,
    bench_pod: str,
    *,
    host: str,
    port: int,
    profile: Profile,
    tag: str | None,
    latency_requests: int = LATENCY_REQUESTS,
) -> tuple[dict[str, Benchmark], dict[str, Any]]:
    """Прогнать профиль на одном узле: preload, задержка, SET, GET.

    SET и GET идут разными вызовами: `-t` в custom-команде не работает, а
    один вызов меряет только одну команду. Зато оба используют один и тот же
    набор ключей, поэтому GET читает то, что записал SET.

    Задержка меряется до тяжёлой записи и после того, как AOF перестал
    переписываться: иначе клиентский p99 описывал бы диск, а не сервер.
    """

    # Повтор профиля после failover приходит на узел, который может ещё
    # грузить RDB. `redis-benchmark` в этот момент получает `LOADING` и
    # завершается с кодом 1, поэтому ждём готовности до первого запроса.
    wait_server_ready(lambda *args: redis_cli(kube, bench_pod, host, port, *args))

    run_in_bench(
        kube,
        bench_pod,
        benchmark_argv(
            host=host,
            port=port,
            profile=profile,
            command="SET",
            tag=tag,
            requests=profile.preload_requests,
        ),
    )
    runs: dict[str, Benchmark] = {}

    # Preload мог запустить перезапись AOF (на 16 МБ/с диска стенда это
    # обычное дело), и замер задержки на её фоне описывал бы диск, а не
    # сервер.
    preload_idle = wait_aof_idle(kube, bench_pod, host, port)

    # Отдельный замер задержки без очереди клиентов.
    latency_output = run_in_bench(
        kube,
        bench_pod,
        benchmark_argv(
            host=host,
            port=port,
            profile=profile,
            command="GET",
            tag=tag,
            requests=latency_requests,
            clients=1,
            pipeline=1,
            threads=1,
        ),
        timeout=300,
    )
    parsed = parse_csv(latency_output)
    if parsed:
        runs["GET-latency"] = parsed[0]

    # Серверные перцентили копятся с момента старта пода: обнуляем, чтобы они
    # относились к этому профилю, а не ко всем предыдущим.
    redis_cli(kube, bench_pod, host, port, "CONFIG", "RESETSTAT")

    for command in ("SET", "GET"):
        is_set = command == "SET"
        output = run_in_bench(
            kube,
            bench_pod,
            benchmark_argv(
                host=host,
                port=port,
                profile=profile,
                command=command,
                tag=tag,
                clients=profile.set_clients if is_set else profile.clients,
                pipeline=profile.set_pipeline if is_set else profile.pipeline,
            ),
        )
        parsed = parse_csv(output)
        if not parsed:
            raise RuntimeError(
                f"{profile.name}/{command}: redis-benchmark не дал CSV, вывод: {output[-500:]}"
            )
        runs[command] = parsed[0]

    # После записи мастер ещё дописывает AOF: GET на этом фоне меряет fsync,
    # а не чтение. Ждём, сколько отведено, и не рвём прогон, если не успели.
    aof_idle = wait_aof_idle(kube, bench_pod, host, port)
    meta: dict[str, Any] = {
        "host": host,
        "port": port,
        "tag": tag,
        "profile": profile.name,
        "latency_requests": latency_requests,
        "aof_idle_after_preload": preload_idle,
        "aof_idle_after_write": aof_idle,
    }
    meta.update(server_latency(kube, bench_pod, host, port))
    return runs, meta


def aggregate(results: list[dict[str, Benchmark]]) -> dict[str, float]:
    """Сложить шарды: пропускная способность суммируется, задержка — худшая."""

    merged: dict[str, float] = {}
    if not results:
        return merged
    for prefix in ("SET", "GET", "GET-latency"):
        present = [item[prefix] for item in results if prefix in item]
        if not present:
            continue
        key = prefix.lower().replace("-", "_")
        merged[f"{key}_ops_s"] = round(sum(item.ops_per_s for item in present), 1)
        merged[f"{key}_p50_ms"] = round(max(item.p50_ms for item in present), 3)
        merged[f"{key}_p99_ms"] = round(max(item.p99_ms for item in present), 3)
    return merged


def merge_server_metrics(details: list[dict[str, Any]]) -> dict[str, float]:
    """Серверные перцентили по шардам: берём худший шард."""

    merged: dict[str, float] = {}
    for key in ("server_set_p50_ns", "server_set_p99_ns", "server_get_p50_ns", "server_get_p99_ns"):
        values = [float(item[key]) for item in details if key in item]
        if values:
            merged[key] = max(values)
    return merged


def server_stats(nodes: list[Any], kube: Kube) -> dict[str, float]:
    """Серверные метрики после профиля: память, ключи, вытеснения, AOF."""

    import redis as redis_py

    used_memory = 0
    keys = 0
    evicted = 0
    aof_rewrite = 0
    for node in nodes:
        with kube.port_forward(node.pod, node.port) as local_port:
            client = redis_py.Redis(
                host="127.0.0.1", port=local_port, socket_timeout=10, decode_responses=True
            )
            try:
                info = client.info()
            finally:
                client.close()
        used_memory += int(info.get("used_memory", 0))
        db0 = info.get("db0")
        keys += int(db0.get("keys", 0)) if isinstance(db0, dict) else 0
        evicted += int(info.get("evicted_keys", 0))
        aof_rewrite += 1 if info.get("aof_rewrite_in_progress") else 0
    return {
        "memory_used_mb": round(used_memory / 1024 / 1024, 1),
        "keys": keys,
        "evicted_keys": evicted,
        "aof_rewrite_in_progress": aof_rewrite,
    }
