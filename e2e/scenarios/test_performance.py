"""Пропускная способность и задержка на одинаковой нагрузке.

Сценарий дополняет отказоустойчивость: там важно, как быстро варианты
переключаются, здесь — сколько запросов они держат и с какой задержкой.
Профили заданы в `lab/perf.py`: пайплайн на мелком значении, смешанная
нагрузка 1 КиБ, крупное значение 20 КиБ и задержка без очереди.

Замер идёт последовательно по вариантам и по шардам: параллельный прогон
поделил бы CPU и диск узлов и сравнивал бы не движки, а расписание.

Один профиль может не дойти до конца: при пайплайне в десятки тысяч
одновременных команд мастер на 1 CPU успевает не ответить Sentinel за
`down-after-milliseconds`, и вариант уходит в failover прямо во время замера.
Тогда `redis-benchmark` получает обрыв, а тест — понятную ошибку. Такой
профиль повторяется один раз на новом мастере, а факт повтора попадает в
отчёт: цифры должны описывать движок, а не совпавшее с замером переключение.
"""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from lab.cluster import Kube
from lab.models import LabError
from lab.perf import (
    BENCH_PREFIX,
    LATENCY_REQUESTS,
    PROFILES,
    Benchmark,
    Profile,
    UsageSampler,
    aggregate,
    client_zone_for,
    ensure_bench_pods,
    find_hash_tag,
    merge_server_metrics,
    redis_cli,
    remove_bench_pods,
    run_profile,
    run_saturation,
    saturation_clients,
    server_stats,
    wait_server_ready,
)
from lab.report import Report, ScenarioResult
from variants import create
from variants.base import Variant

from .helpers import dump_artifact

pytestmark = [pytest.mark.cluster, pytest.mark.performance]

# Сколько ждать восстановления варианта после обрыва на замере.
RECOVERY_TIMEOUT_S = 300.0

# Какую копию меряем, когда стоят обе: вторая нужна контролем, что замер не
# задел её.
MEASURED_COPY = "a"
# Ключи профилей нагрузки: по ним видно, получила ли простаивающая копия хоть
# одну запись.
IDLE_KEY_MATCH = "perf:key*"

Target = tuple[str, str, int, str | None]


def _count_keys(variant: Variant, match: str) -> int:
    """Сколько ключей по маске лежит на узлах варианта."""

    import redis as redis_py

    total = 0
    for node in variant.read_nodes():
        with variant.kube.port_forward(node.pod, node.port) as local_port:
            client = redis_py.Redis(
                host="127.0.0.1", port=local_port, socket_timeout=10, decode_responses=True
            )
            try:
                total += sum(1 for _ in client.scan_iter(match=match, count=1000))
            finally:
                client.close()
    return total


def _idle_snapshot(variant: Variant) -> dict[str, Any]:
    """Состояние простаивающей копии: мастер, ключи замера, evictions, AOF."""

    stats = server_stats(variant.read_nodes(), variant.kube)
    return {
        "master": variant.master().pod,
        "bench_keys": _count_keys(variant, IDLE_KEY_MATCH),
        "keys": int(stats.get("keys", 0)),
        "evicted_keys": int(stats.get("evicted_keys", 0)),
        "aof_rewrite_in_progress": int(stats.get("aof_rewrite_in_progress", 0)),
    }


def _idle_untouched(before: dict[str, Any] | None, after: dict[str, Any] | None) -> bool:
    """Простаивающая копия не получила ни записи, ни failover.

    Проверяется ровно то, что замер мог испортить: мастер `b` остался тем же,
    ключей профиля в `b` нет, evictions не появились, AOF не переписывается.
    Ключи других сценариев (`{lab}:k:`, маркеры сосуществования) не в счёт.
    """

    if before is None or after is None:
        return True
    return (
        after["master"] == before["master"]
        and after["bench_keys"] == 0
        and after["evicted_keys"] == 0
        and not after["aof_rewrite_in_progress"]
    )


def _selected_profiles() -> list[Profile]:
    requested = os.environ.get("E2E_PERF_PROFILES", "")
    names = [name.strip() for name in requested.split(",") if name.strip()] or list(PROFILES)
    unknown = [name for name in names if name not in PROFILES]
    if unknown:
        raise pytest.UsageError(f"неизвестные профили нагрузки: {', '.join(unknown)}")
    return [PROFILES[name] for name in names]


def _latency_requests() -> int:
    return int(os.environ.get("E2E_PERF_LATENCY_REQUESTS", LATENCY_REQUESTS))


def _targets(variant: Variant) -> list[Target]:
    """Куда бьёт клиент: под, IP, порт и литеральный хеш-тег для кластера."""

    if variant.spec.kind == "sentinel":
        node = variant.write_node()
        return [(node.pod, node.ip, node.port, None)]

    targets: list[Target] = []
    for node, slots in variant.cluster_view().primaries():  # type: ignore[attr-defined]
        if not slots:
            continue
        # Первый слот диапазона гарантированно принадлежит этому мастеру.
        tag = find_hash_tag(slots[0][0])
        targets.append((node.pod, node.ip, node.port, tag))
    if not targets:
        raise RuntimeError(f"{variant.name}: в CLUSTER NODES нет мастеров со слотами")
    return targets


def _measure(
    variant: Variant,
    bench_pods: dict[str, str],
    profile: Profile,
    latency_requests: int,
) -> tuple[list[Target], list[dict[str, Benchmark]], list[dict[str, Any]], dict[str, Any]]:
    """Прогнать профиль по всем целям варианта.

    Клиент берётся из другой зоны, чем мастер: замер с того же узла идёт
    через loopback и на порядок обгоняет сеть, поэтому `client_zone_for`
    всегда выбирает соседнюю зону.

    Профиль насыщения запускает несколько клиентов одновременно: один
    `redis-benchmark` ограничен ядрами своего пода, и без копий замер описывал
    бы клиент, а не мастер. Пик загрузки узлов снимает фоновый сэмплер.
    """

    zones = sorted(bench_pods)
    placement = {item.pod: item.zone for item in variant.placement()}
    targets = _targets(variant)
    runs: list[dict[str, Benchmark]] = []
    details: list[dict[str, Any]] = []
    sampler = UsageSampler(variant.kube).start()
    try:
        for pod, host, port, tag in targets:
            target_zone = placement.get(pod, "")
            client_zone = client_zone_for(target_zone, zones)
            if profile.client_copies > 1:
                clients = saturation_clients(target_zone, bench_pods, profile.client_copies)
                result, meta = run_saturation(
                    variant.kube,
                    clients,
                    host=host,
                    port=port,
                    profile=profile,
                    tag=tag,
                    latency_requests=latency_requests,
                )
                client = ",".join(clients)
            else:
                client = bench_pods[client_zone]
                result, meta = run_profile(
                    variant.kube,
                    client,
                    host=host,
                    port=port,
                    profile=profile,
                    tag=tag,
                    latency_requests=latency_requests,
                )
            runs.append(result)
            details.append(
                {
                    **meta,
                    "pod": pod,
                    "target_zone": target_zone,
                    "client_pod": client,
                    "client_zone": client_zone,
                    "runs": {name: item.__dict__ for name, item in result.items()},
                }
            )
    finally:
        usage = sampler.stop().as_metrics()
    return targets, runs, details, usage


def _flush(variant: Variant, bench_pods: dict[str, str]) -> None:
    """Сбросить датасет перед замером.

    Стенд переживает несколько прогонов и сценариев: без сброса в базе
    остаются ключи прошлого замера и `test_failover`, и профили меряют разный
    объём данных. Чистим каждый узел, в который пишет сценарий: у кластера это
    все мастера со слотами.
    """

    bench = bench_pods[min(bench_pods)]
    for _, host, port, _ in _targets(variant):
        wait_server_ready(partial(redis_cli, variant.kube, bench, host, port))
        redis_cli(variant.kube, bench, host, port, "FLUSHALL")


def _bench_prefix() -> str:
    """Клиенты воркера xdist не должны совпадать по имени и метке с чужими."""

    worker = os.environ.get("PYTEST_XDIST_WORKER")
    return f"{BENCH_PREFIX}-{worker}" if worker else BENCH_PREFIX


@pytest.fixture(scope="session")
def bench_pods(variant: Variant, artifacts_dir: Path) -> dict[str, str]:
    """Клиенты стоят в namespace измеряемой копии.

    Имена подов клиента закреплены за индексом зоны, а копии варианта живут в
    разных namespace: клиент вне namespace копии измерял бы мастер через
    чужой namespace и мешал бы клиентам соседней копии.
    """

    prefix = _bench_prefix()
    pods = ensure_bench_pods(variant.kube, artifacts_dir, variant.kube.node_zones(), prefix=prefix)
    yield pods
    remove_bench_pods(variant.kube, pods)


def test_performance(
    installed: Variant,
    report: Report,
    artifacts_dir: Path,
    bench_pods: dict[str, str],
    copies: tuple[str | None, ...],
    kube: Kube,
) -> None:
    variant = installed
    if variant.spec.copy and variant.spec.copy != MEASURED_COPY and MEASURED_COPY in copies:
        pytest.skip(
            f"замер идёт на копии {MEASURED_COPY}: копия {variant.spec.copy} "
            f"стоит контролем и трафика не получает"
        )
    # Вторая копия нужна контролем: обе стоят весь прогон, а замер идёт только
    # по одной, и отчёт подтверждает, что простаивающая не получила записей.
    idle: Variant | None = None
    if variant.spec.copy != "b" and "b" in copies:
        idle = create(variant.name, kube, copy="b")
    idle_before = _idle_snapshot(idle) if idle else None
    profiles = _selected_profiles()
    latency_requests = _latency_requests()
    artifact: dict[str, Any] = {"variant": variant.label, "profiles": {}}

    recorded = 0
    for profile in profiles:
        # Чистим перед каждым профилем, а не один раз на вариант: иначе набор
        # растёт от профиля к профилю и `payload-100kb` пишет поверх 350 МБ
        # прошлых ключей. Перезапись AOF на таком объёме занимает диск дольше
        # `down-after-milliseconds`, и вместо замера движка получается failover.
        _flush(variant, bench_pods)
        retry: str | None = None
        try:
            targets, runs, details, usage = _measure(
                variant, bench_pods, profile, latency_requests
            )
        except (LabError, RuntimeError) as exc:
            # Мастер не выдержал пайплайн и ушёл в failover — ждём, пока вариант
            # договорится, и повторяем профиль уже на новом мастере.
            retry = str(exc).strip().splitlines()[-1][:300]
            variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)
            targets, runs, details, usage = _measure(
                variant, bench_pods, profile, latency_requests
            )

        metrics = aggregate(runs)
        metrics.update(merge_server_metrics(details))
        metrics.update(server_stats(variant.read_nodes(), variant.kube))
        metrics.update(usage)
        metrics["benchmark_retries"] = 1 if retry else 0
        aof_kept_up = all(
            bool(detail.get("aof_idle_after_write", True)) for detail in details
        )
        idle_after = _idle_snapshot(idle) if idle else None
        idle_untouched = _idle_untouched(idle_before, idle_after)
        artifact["profiles"][profile.name] = {
            "targets": [
                {"pod": pod, "host": host, "port": port, "tag": tag}
                for pod, host, port, tag in targets
            ],
            "runs": details,
            "usage": usage,
            "retry": retry,
            "idle_copy": {"before": idle_before, "after": idle_after} if idle else None,
        }
        # Снимок после каждого профиля: если следующий упрётся в таймаут,
        # уже снятые цифры останутся в артефакте, а не пропадут вместе с тестом.
        dump_artifact(artifacts_dir, f"{variant.label}-performance", artifact)

        notes = (
            f"{profile.data_size} Б, {profile.requests} запросов; "
            f"чтение {profile.clients}×{profile.pipeline}, "
            f"запись {profile.set_clients}×{profile.set_pipeline}; "
            f"клиентов на мастер: {profile.client_copies}; "
            f"шардов: {len(targets)}; "
            f"задержка — {latency_requests} запросов одним клиентом"
        )
        if retry:
            notes += f"; первый прогон прервался: {retry}"
        if not aof_kept_up:
            notes += "; AOF не успел за диском — замер записи ограничен стендом"
        if idle:
            notes += f"; копия {idle.spec.copy} стояла рядом и трафика не получала"
            if not idle_untouched:
                notes += f": {idle_after}"
        invariants = {
            "benchmark_completed": True,
            "no_failover_during_benchmark": retry is None,
            "aof_kept_up": aof_kept_up,
        }
        if idle:
            invariants["idle_copy_untouched"] = idle_untouched
        report.record(
            variant.label,
            f"performance_{profile.name.replace('-', '_')}",
            ScenarioResult(
                status="pass",
                metrics=metrics,
                invariants=invariants,
                artifacts=[f"{variant.label}-performance.json"],
                notes=notes,
            ),
        )
        recorded += 1

    assert recorded == len(profiles), "не все профили попали в отчёт"
    if idle:
        final = _idle_snapshot(idle)
        assert _idle_untouched(idle_before, final), (
            f"копия {idle.label} стояла рядом, но получила записи или failover: "
            f"{idle_before} → {final}"
        )
