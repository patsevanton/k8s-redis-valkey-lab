"""Интерфейс Variant и всё, что общего у четырёх вариантов.

Адаптер знает только свою упаковку: чарт, имена контейнеров, селекторы.
Sentinel, CLUSTER NODES и покрытие слотов разбираются здесь один раз, поэтому
сценарии сравнивают поля `Node` и `Health`, а не строки CLI.
"""

from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from redis.crc import key_slot

from lab.cluster import Kube
from lab.models import Health, LabError, Node, Placement, Pod, PodReturnState, zone_spread_errors
from lab.parsing import (
    overlapping_slots,
    parse_ckquorum,
    parse_ckquorum_usable,
    parse_cluster_info,
    parse_cluster_node_lines,
    parse_info,
    parse_sentinel_master,
    parse_sentinel_replicas,
)
from lab.workload import key_prefix_for

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_NAMESPACE = "redis-valkey-lab"


class VariantError(LabError):
    """Вариант не в том состоянии, в котором его ждёт сценарий."""


@dataclass(frozen=True)
class Chart:
    ref: str
    version: str
    repo: str | None = None

    @property
    def label(self) -> str:
        return f"{self.ref}:{self.version}"


@dataclass(frozen=True)
class Spec:
    name: str
    kind: Literal["sentinel", "cluster"]
    mode: str
    release: str
    namespace: str = DEFAULT_NAMESPACE
    # Копия варианта: `a` или `b`. Release name и values у копий одинаковые
    # (метки намеренно совпадают, как у двух приложений в одном кластере),
    # различается только namespace. `None` — обычный прогон в одном namespace.
    copy: str | None = None
    chart: Chart | None = None
    values_file: Path | None = None
    operator_chart: Chart | None = None
    operator_namespace: str | None = None
    cr_file: Path | None = None
    pod_selector: str = ""
    # Сколько подов с данными должно быть после установки. Нужно при ожидании
    # готовности: StatefulSet создаёт поды по одному, и без счётчика первый
    # же Ready под выглядит как готовый вариант.
    pods_expected: int = 3
    sentinel_selector: str | None = None
    data_container: str | None = None
    sentinel_container: str | None = None
    data_port: int = 6379
    sentinel_port: int = 26379
    master_group: str | None = None
    sentinel_user: str | None = None
    sentinel_password_key: str | None = None
    quorum: int = 2
    # Сколько реплик должно подтвердить запись (WAIT N), чтобы writer счёл её
    # подтверждённой. У Sentinel-вариантов реплик две: WAIT 1 подтверждает
    # запись только на одной из них, и если Sentinel поднимет вторую, хвост
    # теряется. RPO меряет потерю подтверждённых, поэтому подтверждаем на всех.
    write_wait_replicas: int = 1

    def __post_init__(self) -> None:
        if self.kind == "sentinel" and not self.master_group:
            raise ValueError(f"{self.name}: для Sentinel нужен master_group")
        if not self.pod_selector:
            raise ValueError(f"{self.name}: нужен pod_selector")


@dataclass(frozen=True)
class SentinelTarget:
    pod: str
    container: str | None


def helm_install_argv(
    chart: Chart,
    release: str,
    namespace: str,
    *,
    values_file: Path | None = None,
) -> list[str]:
    """`helm upgrade --install` с явными версией, namespace и values."""

    args = [
        "upgrade",
        "--install",
        release,
        chart.ref,
        "--version",
        chart.version,
        "-n",
        namespace,
        "--create-namespace",
    ]
    if chart.repo:
        args += ["--repo", chart.repo]
    if values_file:
        args += ["-f", str(values_file)]
    return args


class Variant:
    """Общая часть адаптера: установка, поды, перезапуск, описание."""

    spec: Spec

    def __init__(self, kube: Kube, *, spec: Spec | None = None) -> None:
        # Копия живёт в своём namespace, поэтому ей нужен и свой spec: имя
        # релиза и values те же, namespace другой.
        self.kube = kube
        self.spec = spec if spec is not None else type(self).spec

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def label(self) -> str:
        """Имя варианта для отчёта и артефактов: `name` или `name-a`."""

        return f"{self.name}-{self.spec.copy}" if self.spec.copy else self.name

    @property
    def namespace(self) -> str:
        return self.spec.namespace

    def values(self) -> dict[str, Any]:
        if not self.spec.values_file:
            return {}
        loaded = yaml.safe_load(self.spec.values_file.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}

    def sentinel_password(self) -> str | None:
        key = self.spec.sentinel_password_key
        if not key:
            return None
        value: Any = self.values()
        for part in key.split("."):
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return str(value) if value else None

    def install(self) -> None:
        spec = self.spec
        if spec.operator_chart:
            self.kube.helm(
                *helm_install_argv(
                    spec.operator_chart,
                    spec.release,
                    spec.operator_namespace or spec.namespace,
                    values_file=spec.values_file,
                )
            )
        if spec.chart:
            self.kube.helm(
                *helm_install_argv(
                    spec.chart, spec.release, spec.namespace, values_file=spec.values_file
                )
            )
        if spec.cr_file:
            # У valkey-operator namespace копии не создаёт ни один helm-релиз:
            # оператор живёт в общем valkey-operator, а CR — в namespace копии.
            self.kube.ensure_namespace(self.namespace)
            self.kube.apply(str(self._cr_path()))

    def uninstall(self, *, include_operator: bool = True) -> None:
        """Снять релиз/CR варианта.

        У valkey-operator оператор живёт в общем namespace один на все копии:
        при удалении только копии `b` его нельзя снимать, иначе останется без
        оператора копия `a` (`include_operator=False`).
        """

        spec = self.spec
        if spec.cr_file:
            self.kube.delete_file(str(self._cr_path()))
        if spec.chart:
            self.kube.helm("uninstall", spec.release, "-n", spec.namespace, "--ignore-not-found")
        if spec.operator_chart and include_operator:
            self.kube.helm(
                "uninstall",
                spec.release,
                "-n",
                spec.operator_namespace or spec.namespace,
                "--ignore-not-found",
            )

    def pods(self) -> list[Pod]:
        return self.kube.get_pods(self.spec.pod_selector)

    def cr_manifest(self) -> str:
        """CR варианта с namespace копии.

        `kubectl apply -n` не переписывает namespace из манифеста, а падает на
        расхождении, поэтому namespace подставляется в манифест: у двух копий
        CR называются одинаково (`valkey-cluster`) и различаются только
        namespace.
        """

        if self.spec.cr_file is None:
            raise VariantError(f"{self.name}: у варианта нет CR")
        text = self.spec.cr_file.read_text(encoding="utf-8")
        docs = [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]
        for doc in docs:
            doc.setdefault("metadata", {})["namespace"] = self.namespace
        return yaml.safe_dump_all(docs, allow_unicode=True, sort_keys=False)

    def _cr_path(self) -> Path:
        """Временный файл с CR: `kubectl apply` берёт файл, а не текст."""

        directory = Path(tempfile.mkdtemp(prefix="e2e-cr-"))
        path = directory / f"{self.label}.yaml"
        path.write_text(self.cr_manifest(), encoding="utf-8")
        return path

    def data_pods(self) -> list[Pod]:
        """Поды с данными: у Sentinel-вариантов это они же, у кластера — тоже."""

        return self.pods()

    def wait_ready(self, timeout_s: float = 300) -> None:
        self.kube.wait_pods_ready(
            self.spec.pod_selector, timeout_s=timeout_s, expected=self.spec.pods_expected
        )
        deadline = time.monotonic() + timeout_s
        while True:
            health = self.health()
            if health.ready:
                return
            if time.monotonic() > deadline:
                raise VariantError(f"{self.name}: не здоров после установки: {health}")
            time.sleep(2)

    def restart_pod(self, pod: str, *, force: bool = False) -> None:
        """Удалить под. `force` — без grace-периода и preStop-хуков."""

        self.kube.delete_pod(pod, wait=False, grace=0 if force else None)

    def nodes(self, *, timeout: float | None = None) -> list[Node]:
        raise NotImplementedError

    def master(self, *, timeout: float | None = None) -> Node:
        raise NotImplementedError

    def replicas(self, *, timeout: float | None = None) -> list[Node]:
        raise NotImplementedError

    def wait_replicas(self) -> int:
        return self.spec.write_wait_replicas

    def write_node(
        self, key_prefix: str | None = None, *, timeout: float | None = None
    ) -> Node:
        """Узел, в который пишет сценарий: у Sentinel это мастер.

        У кластера мастеров несколько, и ключи writer-клиента живут в одном слоте
        (хеш-тег `key_prefix_for(copy)`), поэтому писать надо в шард, которому этот слот
        принадлежит, иначе каждый SET получает MOVED.
        """

        return self.master(timeout=timeout)

    def masters(self, *, timeout: float | None = None) -> list[Node]:
        """Все мастера: у Sentinel один, у кластера по одному на шард."""

        return [self.master(timeout=timeout)]

    def placement(self) -> list[Placement]:
        """Под данных → зона и роль. Роль берётся из текущей топологии."""

        zones = self.kube.node_zones()
        master_pods = {node.pod for node in self.masters()}
        return [
            Placement(
                pod=pod.name,
                zone=zones.get(pod.node, ""),
                role="master" if pod.name in master_pods else "replica",
            )
            for pod in self.data_pods()
        ]

    def placement_errors(self) -> list[str]:
        """Раскладка, при которой отказ зоны не проверит то, что заявлено."""

        return zone_spread_errors(self.placement(), kind=self.spec.kind)

    def health(self) -> Health:
        raise NotImplementedError

    def read_replication_raw(self, pod: str) -> str:
        """Сырой `INFO replication` пода данных: `redis-cli`/`valkey-cli`."""

        last_error: Exception | None = None
        for cli in ("redis-cli", "valkey-cli"):
            try:
                output = self.kube.exec(
                    pod,
                    [
                        cli,
                        "--no-auth-warning",
                        "-p",
                        str(self.spec.data_port),
                        "INFO",
                        "replication",
                    ],
                    container=self.spec.data_container,
                )
            except LabError as exc:
                last_error = exc
                continue
            if parse_info(output).get("replication"):
                return output
            last_error = VariantError(f"{cli} вернул пустой INFO replication")
        raise VariantError(
            f"{self.name}: INFO replication не получен для {pod}: {last_error}"
        )

    def read_replication(self, pod: str) -> dict[str, str]:
        """`INFO replication` пода данных: пара `redis-cli`/`valkey-cli`."""

        return parse_info(self.read_replication_raw(pod)).get("replication", {})

    def pod_return_state(self, pod: str) -> PodReturnState:
        raise NotImplementedError

    def read_nodes(self) -> list[Node]:
        """Узлы, с которых читать данные: мастер или все мастера шардов."""

        return [self.master()]

    def describe(self) -> dict[str, Any]:
        return {
            "chart": self.spec.chart.label if self.spec.chart else None,
            "image": self.image(),
            "server_version": self.server_version(),
            "mode": self.spec.mode,
        }

    def server_version(self) -> str | None:
        """Версия сервера из `INFO server` через redis-cli или valkey-cli."""

        try:
            pod = self.master().pod
        except LabError:
            pods = self.data_pods()
            pod = pods[0].name if pods else ""
        if not pod:
            return None
        for cli in ("redis-cli", "valkey-cli"):
            try:
                info = self.kube.exec(
                    pod,
                    [cli, "--no-auth-warning", "-p", str(self.spec.data_port), "INFO", "server"],
                    container=self.spec.data_container,
                )
            except LabError:
                continue
            section = parse_info(info).get("server", {})
            # Valkey 9 держит в INFO совместимый redis_version (7.2.4) и
            # настоящую версию в valkey_version; берём вторую.
            version = section.get("valkey_version") or section.get("redis_version")
            if version:
                return version
        return None

    def image(self) -> str | None:
        pods = self.data_pods()
        if not pods:
            return None
        try:
            pod = self.kube.get_object("pod", pods[0].name)
        except LabError:
            return None
        containers = pod.get("spec", {}).get("containers", [])
        for container in containers:
            if self.spec.data_container in (None, container.get("name")):
                return container.get("image")
        return None

    def _pods_by_address(self) -> tuple[dict[str, Pod], dict[str, Pod]]:
        pods = self.data_pods()
        return {p.ip: p for p in pods if p.ip}, {p.name: p for p in pods}

    def resolve(self, address: str, port: int) -> Node:
        """Адрес из Sentinel/CLUSTER NODES → под.

        Все Sentinel-варианты в текущем профиле анонсируют FQDN (у groundhog2k
        для этого включён `haMode.useDnsNames: true`); IP остаётся поддержкой
        прежних замеров и кластерных адресов. Поэтому сначала ищем по IP, затем
        по первому лейблу имени (это имя пода) и только потом сдаёмся.
        """

        by_ip, by_name = self._pods_by_address()
        pod = by_ip.get(address) or by_name.get(address.split(".", 1)[0])
        if not pod:
            raise VariantError(f"{self.name}: адрес {address}:{port} не соответствует ни одному поду")
        return Node(pod=pod.name, ip=pod.ip, port=port)


class SentinelVariant(Variant):
    def sentinel_pods(self) -> list[Pod]:
        """Поды, в которых живёт Sentinel.

        У groundhog2k и CloudPirates это те же поды, что и с данными, а у
        официального чарта Valkey — отдельный StatefulSet. Пробам DNS нужен
        именно под с Sentinel: `data_pods()` у официального чарта вернул бы
        поды без Sentinel, и пересечение с `sentinel_targets()` пустое.
        """

        if self.spec.sentinel_selector:
            return self.kube.get_pods(self.spec.sentinel_selector)
        return self.data_pods()

    def sentinel_targets(self) -> list[SentinelTarget]:
        return [
            SentinelTarget(p.name, self.spec.sentinel_container) for p in self.sentinel_pods()
        ]

    def sentinel_command(self, *args: str) -> list[str]:
        spec = self.spec
        command = ["redis-cli", "-h", "127.0.0.1", "-p", str(spec.sentinel_port), "--no-auth-warning"]
        auth = self.sentinel_password()
        if spec.sentinel_user:
            command += ["--user", spec.sentinel_user]
        if auth:
            command += ["-a", auth]
        command += list(args)
        return command

    def ask_sentinel(self, target: SentinelTarget, *args: str, timeout: float | None = None) -> str:
        return self.kube.exec(
            target.pod,
            self.sentinel_command(*args),
            container=target.container,
            timeout=timeout,
        )

    def _ordered_targets(self, preferred: str | None) -> list[SentinelTarget]:
        targets = self.sentinel_targets()
        if preferred:
            targets.sort(key=lambda target: target.pod != preferred)
        return targets

    def _first_answer(
        self,
        *args: str,
        timeout: float | None = None,
        preferred: str | None = None,
    ) -> tuple[SentinelTarget, str]:
        errors: list[str] = []
        for target in self._ordered_targets(preferred):
            try:
                return target, self.ask_sentinel(target, *args, timeout=timeout)
            except LabError as exc:
                errors.append(f"{target.pod}: {exc}")
        raise VariantError(f"{self.name}: ни один Sentinel не ответил: {'; '.join(errors)}")

    def write_node(
        self, key_prefix: str | None = None, *, timeout: float | None = None
    ) -> Node:
        return self.master(timeout=timeout)

    def master(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> Node:
        _, answer = self._first_answer(
            "SENTINEL",
            "get-master-addr-by-name",
            str(self.spec.master_group),
            timeout=timeout,
            preferred=preferred,
        )
        address, port = parse_sentinel_master(answer)
        return replace(self.resolve(address, port), role="master")

    def replicas(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> list[Node]:
        _, answer = self._first_answer(
            "SENTINEL", "replicas", str(self.spec.master_group), timeout=timeout, preferred=preferred
        )
        replicas: list[Node] = []
        for node in parse_sentinel_replicas(answer):
            try:
                replicas.append(replace(self.resolve(node.ip, node.port), role="replica"))
            except VariantError:
                continue
        return replicas

    def nodes(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> list[Node]:
        master = self.master(timeout=timeout, preferred=preferred)
        return [master, *self.replicas(timeout=timeout, preferred=preferred)]

    def masters(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> list[Node]:
        return [self.master(timeout=timeout, preferred=preferred)]

    def health(self, *, timeout: float | None = None, preferred: str | None = None) -> Health:
        expected = self.spec.quorum
        answered: list[tuple[str, int]] = []
        ckquorum: bool | None = None
        usable: int | None = None
        for target in self._ordered_targets(preferred):
            try:
                address, port = parse_sentinel_master(
                    self.ask_sentinel(
                        target,
                        "SENTINEL",
                        "get-master-addr-by-name",
                        str(self.spec.master_group),
                        timeout=timeout,
                    )
                )
            except (LabError, ValueError):
                continue
            answered.append((address, port))
            if ckquorum is None:
                try:
                    text = self.ask_sentinel(
                        target,
                        "SENTINEL",
                        "ckquorum",
                        str(self.spec.master_group),
                        timeout=timeout,
                    )
                    ckquorum = parse_ckquorum(text)
                    usable = parse_ckquorum_usable(text)
                except LabError:
                    ckquorum = False
        agreement = len(set(answered)) == 1 if answered else False
        return Health(
            kind="sentinel",
            ready=len(answered) >= expected and agreement and bool(ckquorum),
            quorum=len(answered),
            quorum_expected=expected,
            master=answered[0] if answered else None,
            master_agreement=agreement,
            ckquorum_ok=ckquorum,
            ckquorum_usable=usable,
        )

    def _data_cli(self, pod: str, *args: str, timeout: float | None = None) -> str:
        """Команда серверу данных: redis-cli или valkey-cli в зависимости от образа."""

        last_error: Exception | None = None
        for cli in ("redis-cli", "valkey-cli"):
            try:
                return self.kube.exec(
                    pod,
                    [cli, "--no-auth-warning", "-p", str(self.spec.data_port), *args],
                    container=self.spec.data_container,
                    timeout=timeout,
                )
            except LabError as exc:
                last_error = exc
        raise VariantError(f"{self.name}: команда {args} не выполнена в {pod}: {last_error}")

    def set_replica_priority(
        self, pod: str, priority: int, *, timeout: float | None = None
    ) -> None:
        self._data_cli(pod, "CONFIG", "SET", "replica-priority", str(priority), timeout=timeout)

    def force_failover(self, *, timeout: float | None = None) -> str:
        _, answer = self._first_answer(
            "SENTINEL", "FAILOVER", str(self.spec.master_group), timeout=timeout
        )
        text = answer.strip()
        if text != "OK":
            raise VariantError(f"{self.name}: SENTINEL FAILOVER вернул {text!r}")
        return text

    def pod_return_state(self, pod: str) -> PodReturnState:
        current = next((item for item in self.data_pods() if item.name == pod), None)
        exists = current is not None
        replication: dict[str, str] = {}
        replication_raw = ""
        replication_error: str | None = None
        if exists:
            try:
                replication_raw = self.read_replication_raw(pod)
                replication = parse_info(replication_raw).get("replication", {})
            except Exception as exc:  # noqa: BLE001 — под ещё может стартовать
                replication_error = str(exc)
        raw_role = str(replication.get("role") or "").lower()
        role = (
            "master"
            if raw_role == "master"
            else "replica"
            if raw_role in {"slave", "replica"}
            else "unknown"
        )
        link = replication.get("master_link_status")
        returned = False
        if not exists:
            reason = "под не найден среди подов данных"
        elif current.ready is False:
            reason = f"под не Ready (phase={current.phase})"
        elif replication_error:
            reason = f"INFO replication недоступен: {replication_error}"
        elif role != "replica":
            reason = f"роль {role}, ожидалась replica"
        elif link != "up":
            reason = f"master_link_status={link or 'нет'}, ожидался up"
        else:
            returned = True
            reason = "replica, master_link_status:up"
        return PodReturnState(
            pod=pod,
            expected_role="replica",
            returned=returned,
            exists=exists,
            phase=current.phase if current else None,
            ready=current.ready if current else None,
            ip=current.ip if current else None,
            node=current.node if current else None,
            role=role,
            master_link_status=link,
            replication=replication,
            replication_raw=replication_raw,
            reason=reason,
        )


@dataclass(frozen=True)
class ClusterRecord:
    """Строка CLUSTER NODES с разрешённым подом и master_id."""

    pod: str
    node_id: str
    role: str
    master_id: str
    slots: list[tuple[int, int]]
    flags: tuple[str, ...]


@dataclass(frozen=True)
class ClusterView:
    nodes: list[tuple[Node, list[tuple[int, int]]]]

    def primaries(self) -> list[tuple[Node, list[tuple[int, int]]]]:
        return [(node, slots) for node, slots in self.nodes if node.role == "master"]

    def master_for_slot(self, slot: int) -> Node:
        """Мастер шарда, которому принадлежит слот."""

        for node, slots in self.primaries():
            if any(first <= slot <= last for first, last in slots):
                return node
        primaries = self.primaries()
        if not primaries:
            raise VariantError("в CLUSTER NODES нет ни одного мастера")
        return primaries[0][0]

    def master(self) -> Node:
        """Мастер шарда, которому принадлежит слот 0."""

        return self.master_for_slot(0)

    def replicas_of(self, master: Node) -> list[Node]:
        return [node for node, _ in self.nodes if node.role == "replica"]

    def conflicts(self) -> set[int]:
        return overlapping_slots((node.node_id, slots) for node, slots in self.nodes)


class ClusterVariant(Variant):
    def cluster_records(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> list[ClusterRecord]:
        _, output = self._cluster_text("CLUSTER", "NODES", timeout=timeout, preferred=preferred)
        records: list[ClusterRecord] = []
        for line in output.splitlines():
            parts = line.split()
            if len(parts) < 8:
                continue
            flags = tuple(parts[2].split(","))
            if "noaddr" in flags:
                continue
            try:
                parsed = parse_cluster_node_lines(line)
            except Exception:  # noqa: BLE001 — частичный вывод во время отказа
                parsed = []
            if not parsed:
                continue
            node, slots = parsed[0]
            try:
                pod = self.resolve(node.ip, node.port).pod
            except VariantError:
                continue
            records.append(
                ClusterRecord(
                    pod=pod,
                    node_id=node.node_id,
                    role=node.role,
                    master_id="" if parts[3] in {"-", ""} else parts[3],
                    slots=list(slots),
                    flags=flags,
                )
            )
        if not records:
            raise VariantError(f"{self.name}: CLUSTER NODES не содержит известных подов")
        return records

    def cluster_view(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> ClusterView:
        pods = self.data_pods()
        if preferred:
            pods = sorted(pods, key=lambda item: item.name != preferred)
        if not pods:
            raise VariantError(f"{self.name}: нет подов с данными")
        last_error: Exception | None = None
        for pod in pods:
            try:
                output = self.kube.exec(
                    pod.name,
                    ["redis-cli", "--no-auth-warning", "-p", str(self.spec.data_port), "CLUSTER", "NODES"],
                    container=self.spec.data_container,
                    timeout=timeout,
                )
            except LabError as exc:
                last_error = exc
                continue
            lines = parse_cluster_node_lines(output)
            if not lines:
                continue
            resolved: list[tuple[Node, list[tuple[int, int]]]] = []
            for node, slots in lines:
                try:
                    node = replace(self.resolve(node.ip, node.port), node_id=node.node_id, role=node.role)
                except VariantError:
                    continue
                resolved.append((node, slots))
            return ClusterView(resolved)
        raise VariantError(f"{self.name}: CLUSTER NODES не получен: {last_error}")

    def master(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> Node:
        return self.cluster_view(timeout=timeout, preferred=preferred).master()

    def write_node(
        self, key_prefix: str | None = None, *, timeout: float | None = None
    ) -> Node:
        prefix = key_prefix or key_prefix_for(self.spec.copy)
        return self.cluster_view(timeout=timeout).master_for_slot(key_slot(prefix.encode()))

    def masters(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> list[Node]:
        return [
            node
            for node, _ in self.cluster_view(timeout=timeout, preferred=preferred).primaries()
        ]

    def replicas(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> list[Node]:
        return [
            node
            for node, _ in self.cluster_view(timeout=timeout, preferred=preferred).nodes
            if node.role == "replica"
        ]

    def nodes(
        self, *, timeout: float | None = None, preferred: str | None = None
    ) -> list[Node]:
        return [node for node, _ in self.cluster_view(timeout=timeout, preferred=preferred).nodes]

    def read_nodes(self) -> list[Node]:
        return self.masters()

    def health(self, *, timeout: float | None = None, preferred: str | None = None) -> Health:
        pods = self.data_pods()
        if preferred:
            pods = sorted(pods, key=lambda item: item.name != preferred)
        info: dict[str, str] = {}
        for pod in pods:
            try:
                info = parse_cluster_info(
                    self.kube.exec(
                        pod.name,
                        ["redis-cli", "--no-auth-warning", "-p", str(self.spec.data_port), "CLUSTER", "INFO"],
                        container=self.spec.data_container,
                        timeout=timeout,
                    )
                )
                break
            except LabError:
                continue
        if not info:
            return Health(kind="cluster", ready=False)
        view = self.cluster_view(timeout=timeout, preferred=preferred)
        conflicts = view.conflicts()
        assigned = _int(info.get("cluster_slots_assigned"))
        failed = _int(info.get("cluster_slots_fail"))
        state = info.get("cluster_state")
        return Health(
            kind="cluster",
            ready=(
                state == "ok"
                and assigned == 16384
                and failed == 0
                and not conflicts
            ),
            cluster_state=state,
            slots_assigned=assigned,
            slots_fail=failed,
            known_nodes=_int(info.get("cluster_known_nodes")),
            master_agreement=not conflicts,
        )

    def _cluster_exec(self, pod: str, *args: str, timeout: float | None = None) -> str:
        return self.kube.exec(
            pod,
            [
                "redis-cli",
                "--no-auth-warning",
                "-p",
                str(self.spec.data_port),
                *args,
            ],
            container=self.spec.data_container,
            timeout=timeout,
        )

    def _cluster_text(
        self,
        *args: str,
        preferred: str | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str]:
        pods = self.data_pods()
        if preferred:
            pods = sorted(pods, key=lambda item: item.name != preferred)
        last_error: Exception | None = None
        for pod in pods:
            try:
                output = self._cluster_exec(pod.name, *args, timeout=timeout).strip()
            except LabError as exc:
                last_error = exc
                continue
            if output:
                return pod.name, output
            last_error = VariantError(f"пустой ответ на {' '.join(args)}")
        raise VariantError(
            f"{self.name}: {' '.join(args)} не получен: {last_error}"
        )

    def cluster_failover(self, pod: str, *, timeout: float | None = None) -> str:
        """Плановая смена мастера шарда на реплике `pod`."""

        return self._cluster_exec(pod, "CLUSTER", "FAILOVER", timeout=timeout).strip()

    def pod_return_state(self, pod: str) -> PodReturnState:
        pods = self.data_pods()
        current = next((item for item in pods if item.name == pod), None)
        exists = current is not None
        replication: dict[str, str] = {}
        replication_raw = ""
        if exists:
            try:
                replication_raw = self.read_replication_raw(pod)
                replication = parse_info(replication_raw).get("replication", {})
            except Exception:  # noqa: BLE001 — под может быть ещё не готов
                replication = {}
        nodes_text = ""
        nodes_error: str | None = None
        info_error: str | None = None
        cluster_info: dict[str, str] = {}
        try:
            _, nodes_text = self._cluster_text(
                "CLUSTER", "NODES", preferred=pod if exists else None
            )
        except Exception as exc:  # noqa: BLE001 — кластер переходный
            nodes_error = str(exc)
        try:
            _, info_text = self._cluster_text(
                "CLUSTER", "INFO", preferred=pod if exists else None
            )
            cluster_info = parse_cluster_info(info_text)
        except Exception as exc:  # noqa: BLE001 — кластер переходный
            info_error = str(exc)

        target_entry: dict[str, Any] | None = None
        resolved: list[tuple[dict[str, Any], list[tuple[int, int]]]] = []
        for line in nodes_text.splitlines():
            parts = line.split()
            if len(parts) < 8:
                continue
            try:
                parsed = parse_cluster_node_lines(line)
            except Exception:  # noqa: BLE001 — частичный вывод во время отказа
                parsed = []
            for node, slots in parsed:
                try:
                    resolved_pod = self.resolve(node.ip, node.port).pod
                except VariantError:
                    continue
                flags = set(parts[2].split(","))
                entry = {
                    "node_id": node.node_id,
                    "address": node.address,
                    "pod": resolved_pod,
                    "role": node.role,
                    "flags": sorted(flags),
                    "master_id": parts[3] if parts[3] != "-" else "",
                    "slots": [
                        f"{first}-{last}" if first != last else str(first)
                        for first, last in slots
                    ],
                }
                resolved.append((entry, slots))
                if resolved_pod == pod:
                    target_entry = entry

        raw_role = str(replication.get("role") or "").lower()
        replication_role = (
            "master"
            if raw_role == "master"
            else "replica"
            if raw_role in {"slave", "replica"}
            else "unknown"
        )
        role = target_entry["role"] if target_entry else replication_role
        link = replication.get("master_link_status")
        slots_fail = _int(cluster_info.get("cluster_slots_fail"))
        assigned = _int(cluster_info.get("cluster_slots_assigned"))
        failback_primary = False
        if target_entry and target_entry["role"] == "master" and target_entry["slots"]:
            has_replica = any(
                entry["role"] == "replica"
                and entry["master_id"] == target_entry["node_id"]
                for entry, _ in resolved
            )
            failback_primary = (
                has_replica and slots_fail == 0 and assigned == 16384
            )

        returned = False
        if not exists:
            reason = "под не найден среди подов данных"
        elif current.ready is False:
            reason = f"под не Ready (phase={current.phase})"
        elif nodes_error:
            reason = f"CLUSTER NODES недоступен: {nodes_error}"
        elif info_error:
            reason = f"CLUSTER INFO недоступен: {info_error}"
        elif target_entry is None:
            reason = "под не известен в CLUSTER NODES"
        elif slots_fail != 0:
            reason = f"cluster_slots_fail={slots_fail}, ожидался 0"
        elif role == "replica":
            returned = True
            reason = "replica в CLUSTER NODES, cluster_slots_fail:0"
        elif failback_primary:
            returned = True
            reason = "primary после failback со слотами и репликой, cluster_slots_fail:0"
        elif target_entry["role"] == "master":
            returned = False
            reason = "под известен как master без слотов, ожидалась replica"
        else:
            returned = False
            reason = f"роль {role}, ожидалась replica"

        return PodReturnState(
            pod=pod,
            expected_role="replica",
            returned=returned,
            exists=exists,
            phase=current.phase if current else None,
            ready=current.ready if current else None,
            ip=current.ip if current else None,
            node=current.node if current else None,
            role=role,
            master_link_status=link,
            replication=replication,
            replication_raw=replication_raw,
            cluster_node=target_entry,
            cluster_nodes=nodes_text,
            cluster_info=cluster_info,
            reason=reason,
        )


def _int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


class RedisFactory:
    """Фабрика клиентов для writer: каждый connect — новый port-forward к мастеру.

    При удалении пода мастера туннель рвётся, writer получает ошибку и зовёт
    фабрику снова; та заново спрашивает у Sentinel/кластера, кто теперь мастер.
    """

    def __init__(
        self,
        variant: Variant,
        *,
        socket_timeout: float = 5.0,
        key_prefix: str | None = None,
        lookup_timeout: float | None = None,
    ) -> None:
        self.variant = variant
        self.socket_timeout = socket_timeout
        self.key_prefix = key_prefix
        self.lookup_timeout = lookup_timeout
        self._forwards: list[Any] = []

    def __call__(self) -> Any:
        import redis as redis_py

        node = self.variant.write_node(self.key_prefix, timeout=self.lookup_timeout)
        forward = self.variant.kube.open_port_forward(node.pod, node.port)
        self._forwards.append(forward)
        return redis_py.Redis(
            host="127.0.0.1",
            port=forward.local_port,
            socket_timeout=self.socket_timeout,
            decode_responses=True,
        )

    def close(self) -> None:
        for forward in self._forwards:
            forward.close()
        self._forwards.clear()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
