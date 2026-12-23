"""DNS-окно Sentinel redis-cloudpirates: с NodeLocal DNSCache и без.

Проверяется только `redis-cloudpirates`: в issue #123 влияние NodeLocal
DNSCache на другие варианты не требуется. Два отказа:

- `dns` — гасим только поды CoreDNS на заданное время, узлы и данные живы.
  Изолирует эффект DNS: окно задаётся вручную, стенд не пересоздаётся.
- `zone` — останавливаем узел, на котором стоит реплика CoreDNS. Реалистично,
  но теряется под данных, а восстановление узла добавляет минуты.

Ячейка действительна, только если число реплик CoreDNS и состояние
NodeLocal DNSCache совпали с заданными: managed-аддон может откатить `scale`,
и тогда замер идёт не по той конфигурации.

Ячейки `zone` можно зафиксировать на одном узле или зоне через
`E2E_DNS_STOP_NODE` / `E2E_DNS_ZONE`, а повторить пару на одном стенде через
`E2E_DNS_REPEATS`. Для каждой ячейки сохраняются размещение CoreDNS, Sentinel
и проб, время удаления адреса из Endpoints `kube-dns`, время готовности новой
реплики CoreDNS, TTL и счётчики кэша NodeLocal DNSCache.

Запуск — отдельным проходом, никогда вместе с drain и отказом зоны:

    E2E_DNS_MATRIX=1 E2E_ALLOW_DESTRUCTIVE=1 pytest -m dns_matrix
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from lab.cluster import Kube
from lab.dns import (
    KUBE_SYSTEM,
    CommandProbe,
    CoreDns,
    EndpointsWatch,
    NodeLocalDns,
    QuorumWatch,
    first_change,
    outage_window,
    select_stop_node,
)
from lab.models import LabError
from lab.parsing import parse_ckquorum_usable
from lab.report import Report
from lab.stand import (
    StandError,
    assert_destructive_allowed,
    assert_dns_matrix_allowed,
    start_node,
    stop_node,
)
from variants import create
from variants.base import SentinelTarget, SentinelVariant, Variant

from .helpers import dump_artifact, env_float, env_int

pytestmark = [pytest.mark.cluster, pytest.mark.destructive, pytest.mark.dns_matrix]

OUTAGE_MODES = ("dns", "zone")
NODE_LOCAL_CELLS = (False, True)
DNS_MATRIX_VARIANTS = ("redis-cloudpirates",)

CORE_DNS_REPLICAS = env_int("E2E_DNS_COREDNS_REPLICAS", 3)
DNS_OUTAGE_S = env_float("E2E_DNS_OUTAGE_S", 180.0)
PROBE_INTERVAL_S = env_float("E2E_DNS_PROBE_INTERVAL_S", 0.2)
# `kubectl exec` до пода идёт через API-сервер и на стенде занимает около
# секунды (0,96–1,12 с). Таймаут 1 с превращал пробу в
# измерение задержки exec: каждый вызов «падал», и окно DNS получалось null
# без единого отказа DNS. Запас — на очередь API-сервера при отказе узла.
PROBE_TIMEOUT_S = env_float("E2E_DNS_PROBE_TIMEOUT_S", 5.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 300.0)
NODE_TIMEOUT_S = env_float("E2E_DNS_NODE_TIMEOUT_S", 900.0)
# Сколько наблюдать отказ, прежде чем признать, что DNS его пережил.
QUIET_AFTER_S = env_float("E2E_DNS_QUIET_AFTER_S", 120.0)
# Фиксация узла/зоны и повторы: иначе пары ячеек сравнивают разные узлы.
STOP_NODE = os.environ.get("E2E_DNS_STOP_NODE", "").strip() or None
STOP_ZONE = os.environ.get("E2E_DNS_ZONE", "").strip() or None
REPEATS = max(1, env_int("E2E_DNS_REPEATS", 1))
ENDPOINTS_INTERVAL_S = env_float("E2E_DNS_ENDPOINTS_INTERVAL_S", 0.5)
COREDNS_READY_TIMEOUT_S = env_float("E2E_DNS_COREDNS_READY_TIMEOUT_S", 600.0)


def _measured_variants(kube: Kube) -> list[Variant]:
    return [
        variant
        for variant in (create(name, kube) for name in DNS_MATRIX_VARIANTS)
        if variant.pods()
    ]


def _restart_data_pods(variant: Variant) -> None:
    """Пересоздать поды данных: `resolv.conf` читается при старте контейнера.

    Без этого шага включение или выключение NodeLocal DNSCache не влияет на
    замер — поды продолжат ходить по старой конфигурации DNS.
    """

    names = {pod.name for pod in variant.data_pods()} | {
        pod.name for pod in variant.sentinel_pods()
    }
    for name in sorted(names):
        variant.restart_pod(name)
        # Ждём вариант после каждого пода: одновременный рестарт всех Sentinel
        # оставляет их с разными мастерами, и `master_agreement` не сходится
        # за 300 с.
        variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)


def _zone(kube: Kube, node: str) -> str:
    return kube.node_zones().get(node, "") if node else ""


def _ensure_coredns_on_node(kube: Kube, coredns: CoreDns, node: str) -> None:
    """Переместить реплику CoreDNS на заданный узел, если её там нет.

    После остановки узла managed-контроллер может поставить новую реплику на
    соседний узел той же зоны; чтобы следующая ячейка остановила тот же узел,
    удаляем реплику с другого узла (сначала той же зоны) и ждём, пока
    планировщик выберет нужный. Число попыток ограничено, ошибка не маскируется.
    """

    zones = kube.node_zones()
    target_zone = zones.get(node, "")
    for _ in range(6):
        pods = coredns.pods()
        nodes = {pod.node for pod in pods if pod.node}
        if node in nodes:
            return
        if not pods:
            raise LabError("нет подов CoreDNS: переносить нечего")
        wrong = next(
            (
                pod
                for pod in pods
                if pod.node and pod.node != node and zones.get(pod.node) == target_zone
            ),
            None,
        )
        if wrong is None:
            wrong = next((pod for pod in pods if pod.node and pod.node != node), None)
        if wrong is None:
            raise LabError("у подов CoreDNS не проставлены узлы")
        kube.with_namespace(KUBE_SYSTEM).delete_pod(wrong.name, wait=False, grace=0)
        coredns.wait_replicas(CORE_DNS_REPLICAS)
    if node not in {pod.node for pod in coredns.pods()}:
        raise LabError(f"не удалось поставить реплику CoreDNS на узел {node}")


def _pod_entry(pod, zones: Mapping[str, str]) -> dict:
    return {
        "pod": pod.name,
        "node": pod.node,
        "zone": zones.get(pod.node, ""),
        "ip": pod.ip,
        "ready": pod.ready,
    }


def _placement_snapshot(
    kube: Kube,
    coredns: CoreDns,
    variants: list[Variant],
    probe_pods: Mapping[str, list[str]],
) -> dict:
    """Размещение CoreDNS, данных, Sentinel и проб на момент начала ячейки."""

    zones = kube.node_zones()
    result: dict = {
        "core_dns": [_pod_entry(pod, zones) for pod in coredns.pods()],
        "variants": {},
    }
    for variant in variants:
        entry: dict = {"probe_pods": []}
        for key, getter in (
            ("data", variant.data_pods),
            ("sentinel", variant.sentinel_pods),
        ):
            try:
                pods = getter()
            except Exception:  # noqa: BLE001 — размещение не должно ронять замер
                pods = []
            entry[key] = [_pod_entry(pod, zones) for pod in pods]
        sentinel_by_name = {pod["pod"]: pod for pod in entry["sentinel"]}
        data_by_name = {pod["pod"]: pod for pod in entry["data"]}
        try:
            master = variant.master().pod
        except LabError:
            master = None
        master_entry = data_by_name.get(master) or sentinel_by_name.get(master)
        entry["master_pod"] = master
        entry["master_node"] = master_entry["node"] if master_entry else None
        entry["master_zone"] = master_entry["zone"] if master_entry else None
        entry["probe_pods"] = [
            {
                "pod": name,
                "node": (
                    sentinel_by_name.get(name) or data_by_name.get(name) or {}
                ).get("node"),
                "zone": (
                    sentinel_by_name.get(name) or data_by_name.get(name) or {}
                ).get("zone"),
            }
            for name in probe_pods.get(variant.name, [])
        ]
        result["variants"][variant.name] = entry
    return result


def _coredns_target_ips(coredns: CoreDns, node: str | None = None) -> list[str]:
    return [
        pod.ip
        for pod in coredns.pods()
        if pod.ip and (node is None or pod.node == node)
    ]


def _wait_coredns_ready_after(
    coredns: CoreDns,
    stopped_node: str,
    replicas: int,
    *,
    since: float,
    timeout_s: float,
) -> float | None:
    """Дождаться новой реплики CoreDNS вместо остановленной, вернуть время."""

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        pods = coredns.pods()
        ready_elsewhere = [
            pod for pod in pods if pod.ready and pod.node and pod.node != stopped_node
        ]
        if len(ready_elsewhere) >= replicas:
            return round(time.monotonic() - since, 1)
        time.sleep(1)
    return None


def _metric_delta(
    before: Mapping[str, Mapping[str, float]],
    after: Mapping[str, Mapping[str, float]],
    needle: str,
) -> float | int | None:
    """Прирост счётчиков кэша по подам с учётом пересоздания пода."""

    found = False
    total = 0.0
    for pod, values in after.items():
        for metric, value in values.items():
            if needle not in metric or not metric.endswith("_total"):
                continue
            found = True
            previous = before.get(pod, {}).get(metric)
            if previous is None:
                total += value
            else:
                total += max(0.0, value - previous)
    if not found:
        return None
    return int(total) if float(total).is_integer() else round(total, 1)


def _is_ip(address: str) -> bool:
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    return True


def _ask(variant: Variant, targets: Mapping[str, SentinelTarget]) -> Callable[[str], str]:
    group = str(variant.spec.master_group)

    def ask(pod: str) -> str:
        target = targets[pod]
        answer = variant.ask_sentinel(
            target,
            "SENTINEL",
            "get-master-addr-by-name",
            group,
            timeout=PROBE_TIMEOUT_S,
        )
        address = answer.splitlines()[0].strip() if answer else ""
        # Sentinel отдаёт клиенту адрес мастера. Если это имя, клиент
        # разрешает его через CoreDNS на каждом подключении, и отказ DNS
        # рвёт соединение, даже когда сам Sentinel отвечает. Адрес-IP
        # разрешать не нужно. Проверка идёт в том же поде и контейнере, что
        # и запрос.
        if address and not _is_ip(address):
            variant.kube.exec(
                target.pod,
                ["getent", "hosts", address],
                container=target.container,
                timeout=PROBE_TIMEOUT_S,
            )
        return answer

    return ask


def _quorum(
    variant: Variant, targets: Mapping[str, SentinelTarget], pods: list[str]
) -> Callable[[], int | None]:
    """Сколько Sentinel считают себя живыми: максимум из ответов `ckquorum`."""

    group = str(variant.spec.master_group)

    def ask() -> int | None:
        usable: int | None = None
        for pod in pods:
            try:
                answer = variant.ask_sentinel(
                    targets[pod], "SENTINEL", "ckquorum", group, timeout=PROBE_TIMEOUT_S
                )
            except Exception:  # noqa: BLE001 — под может быть уже недоступен
                answer = ""
            value = parse_ckquorum_usable(answer)
            if value is not None and (usable is None or value > usable):
                usable = value
        return usable

    return ask


def _failed_and_recovered(probe: CommandProbe) -> bool:
    """Проба уже падала и снова отвечает; до отказа это ещё не «восстановилась»."""

    samples = probe.samples
    return bool(samples) and samples[-1].ok and any(not sample.ok for sample in samples)


def _answers(probe: CommandProbe) -> bool:
    return bool(probe.samples) and probe.samples[-1].ok


def _wait_outage_and_recovery(
    probes: Mapping[str, tuple[CommandProbe, QuorumWatch]],
    *,
    timeout_s: float,
    quiet_after_s: float | None = None,
) -> bool:
    """Дождаться конца окна отказа.

    Полный цикл — все пробы увидели отказ и снова отвечают. Второй выход
    нужен, когда отказа не было вовсе: отказ зоны не обязан ломать DNS, если
    реплики CoreDNS стоят в других зонах, а Sentinel с анонсом по IP вообще
    не ходят в DNS. Тогда после `quiet_after_s` наблюдения и живых пробах
    окно равно нулю — ждать 15 минут нечего.
    """

    started = time.monotonic()
    deadline = started + timeout_s
    while time.monotonic() < deadline:
        if probes and all(_failed_and_recovered(probe) for probe, _ in probes.values()):
            return True
        if (
            quiet_after_s is not None
            and time.monotonic() - started >= quiet_after_s
            and all(_answers(probe) for probe, _ in probes.values())
        ):
            return True
        time.sleep(1)
    return False


def _wait_node_up(kube: Kube, node: str) -> None:
    deadline = time.monotonic() + NODE_TIMEOUT_S
    while not kube.node_ready(node):
        if time.monotonic() > deadline:
            raise LabError(f"узел {node} не вернулся в Ready за {NODE_TIMEOUT_S:.0f} с")
        time.sleep(2)


def _probe_pods(
    variant: SentinelVariant,
    targets: Mapping[str, SentinelTarget],
    *,
    stopped_node: str,
) -> list[str]:
    """Поды для пробы: живые и не под мастера.

    Под мастера исключается, потому что своё полное имя он разрешает из
    `/etc/hosts`, и `getent hosts` не идёт в CoreDNS: проба из него давала
    нулевое окно при выключенном CoreDNS. Если живых подов кроме мастера
    нет, мастер остаётся: лучше измерить хотя бы доступность Sentinel.
    """

    candidates = [
        pod.name
        for pod in variant.sentinel_pods()
        if pod.node != stopped_node and pod.name in targets
    ]
    try:
        master_pod = variant.master().pod
    except LabError:
        return candidates
    without_master = [name for name in candidates if name != master_pod]
    return without_master or candidates


def _run_cell(
    kube: Kube,
    report: Report,
    *,
    outage: str,
    node_local_dns: bool,
    repeat: int | None = None,
) -> dict:
    coredns = CoreDns(kube)
    node_local = NodeLocalDns(kube)
    variants = _measured_variants(kube)
    if not variants:
        raise LabError("в namespace нет подов redis-cloudpirates: мерить нечего")

    original_replicas = coredns.replicas()
    node_local_before = node_local.installed()
    # Перезапуск подов нужен только когда меняется DNS-конфигурация: он
    # перечитывает `resolv.conf` при старте. В ячейке «без NodeLocal» при
    # исходном «без NodeLocal» менять нечего, и лишний рестарт всех подов
    # только добавляет риск раскола Sentinel.
    restart_needed = node_local_before != node_local_dns
    # Автоскейлер DNS считает реплики по числу узлов и на время ячейки
    # отключается: иначе он возвращает свои две реплики поверх трёх, которые
    # ставит матрица, и часть ячеек меряет не то состояние.
    autoscaler_replicas = coredns.autoscaler_replicas()
    stopped_node = ""
    probes: dict[str, tuple[CommandProbe, QuorumWatch]] = {}
    endpoints: EndpointsWatch | None = None
    endpoint_removed_s: float | None = None
    coredns_ready_s: float | None = None
    nodelocal_ttl = {"ttl_s": None, "denial_ttl_s": None}
    nodelocal_before: dict[str, dict[str, float]] = {}
    nodelocal_after: dict[str, dict[str, float]] = {}
    cell_result: dict = {"outage": outage, "node_local_dns": node_local_dns}
    if repeat is not None:
        cell_result["repeat"] = repeat
    try:
        if autoscaler_replicas:
            coredns.set_autoscaler_replicas(0)
            coredns.wait_autoscaler_stopped()
        coredns.set_replicas(CORE_DNS_REPLICAS)
        state = coredns.wait_replicas(CORE_DNS_REPLICAS)
        if outage == "zone":
            stopped_node = select_stop_node(kube, coredns, node=STOP_NODE, zone=STOP_ZONE)
            _ensure_coredns_on_node(kube, coredns, stopped_node)
            state = coredns.wait_replicas(CORE_DNS_REPLICAS)
        node_local.set_enabled(node_local_dns)
        valid = state.matches(CORE_DNS_REPLICAS) and node_local.installed() == node_local_dns

        if restart_needed:
            for variant in variants:
                _restart_data_pods(variant)

        # Managed K8s может удалить DaemonSet NodeLocal DNSCache через 10–20 с
        # после apply. Перепроверяем после рестарта подов, чтобы не мерить
        # обычный CoreDNS под видом ячейки с NodeLocal.
        if node_local.installed() != node_local_dns:
            raise LabError(
                f"состояние NodeLocal DNSCache изменилось: ожидали {node_local_dns}, "
                f"получили {node_local.installed()}"
            )

        probe_pods: dict[str, list[str]] = {}
        for variant in variants:
            targets = {target.pod: target for target in variant.sentinel_targets()}
            pods = _probe_pods(variant, targets, stopped_node=stopped_node)
            probe_pods[variant.name] = pods
            probe = CommandProbe(
                _ask(variant, targets), pods, interval_s=PROBE_INTERVAL_S, timeout_s=PROBE_TIMEOUT_S
            )
            quorum = QuorumWatch(_quorum(variant, targets, pods))
            probes[variant.name] = (probe, quorum)

        placement = _placement_snapshot(kube, coredns, variants, probe_pods)
        if node_local_dns:
            nodelocal_ttl = node_local.corefile_ttl()
            nodelocal_before = node_local.metrics_by_pod()
        cell = report.add_dns_cell(
            core_dns_replicas=state.replicas,
            core_dns_zones=list(state.zones),
            node_local_dns=node_local_dns,
            killed_zone=_zone(kube, stopped_node),
            killed_node=stopped_node or None,
            outage=outage,
            valid=valid,
            repeat=repeat,
            node_local_ttl_s=nodelocal_ttl["ttl_s"],
            node_local_denial_ttl_s=nodelocal_ttl["denial_ttl_s"],
            placement=placement,
        )

        for probe, quorum in probes.values():
            probe.start()
            quorum.start()

        endpoints = EndpointsWatch(kube, interval_s=ENDPOINTS_INTERVAL_S)
        endpoints.start()

        if outage == "dns":
            target_ips = _coredns_target_ips(coredns)
            outage_started: list[float] = []
            restore_started = 0.0
            with coredns.outage(
                seconds=DNS_OUTAGE_S,
                on_started=lambda: outage_started.append(time.monotonic()),
            ):
                # Тело выполняется после паузы, прямо перед восстановлением
                # реплик: по этой метке считается готовность CoreDNS.
                restore_started = time.monotonic()
            triggered = outage_started[0] if outage_started else restore_started
            coredns_ready_s = round(time.monotonic() - restore_started, 1)
            recovered = _wait_outage_and_recovery(
                probes, timeout_s=RECOVERY_TIMEOUT_S, quiet_after_s=QUIET_AFTER_S
            )
        else:
            target_ips = _coredns_target_ips(coredns, stopped_node)
            triggered = time.monotonic()
            stop_node(stopped_node)
            coredns_ready_s = _wait_coredns_ready_after(
                coredns,
                stopped_node,
                CORE_DNS_REPLICAS,
                since=triggered,
                timeout_s=COREDNS_READY_TIMEOUT_S,
            )
            recovered = _wait_outage_and_recovery(
                probes, timeout_s=NODE_TIMEOUT_S, quiet_after_s=QUIET_AFTER_S
            )
            start_node(stopped_node)
            _wait_node_up(kube, stopped_node)
            if node_local_dns:
                node_local.wait_ready(timeout_s=NODE_TIMEOUT_S)

        endpoints.stop()
        endpoint_removed_s = endpoints.removal_after(triggered, target_ips)
        if node_local_dns:
            nodelocal_after = node_local.metrics_by_pod()
        nodelocal_misses = (
            _metric_delta(nodelocal_before, nodelocal_after, "misses_total")
            if node_local_dns
            else None
        )
        nodelocal_hits = (
            _metric_delta(nodelocal_before, nodelocal_after, "hits_total")
            if node_local_dns
            else None
        )

        for variant in variants:
            variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)

        for name, (probe, quorum) in probes.items():
            probe.stop()
            quorum.stop()
            window = outage_window(probe.samples)
            quorum_min = quorum.minimum()
            switch = first_change(probe.samples)
            report.record_dns(
                cell,
                name,
                dns_window_s=window,
                dns_quorum_min=quorum_min,
                t_switch_s=switch,
                t_endpoint_removed_s=endpoint_removed_s,
                t_coredns_ready_s=coredns_ready_s,
                node_local_misses=nodelocal_misses,
                node_local_hits=nodelocal_hits,
                samples=len(probe.samples),
            )
            cell_result.setdefault("variants", {})[name] = {
                "dns_window_s": window,
                "dns_quorum_min": quorum_min,
                "t_switch_s": switch,
                "samples": len(probe.samples),
            }
        cell_result.update(
            {
                "valid": valid,
                "core_dns_replicas": state.replicas,
                "core_dns_zones": list(state.zones),
                "node_local_dns_before": node_local_before,
                "killed_node": stopped_node,
                "killed_zone": _zone(kube, stopped_node),
                "repeat": repeat,
                "t_endpoint_removed_s": endpoint_removed_s,
                "t_coredns_ready_s": coredns_ready_s,
                "endpoint_ips": target_ips,
                "node_local_ttl_s": nodelocal_ttl["ttl_s"],
                "node_local_denial_ttl_s": nodelocal_ttl["denial_ttl_s"],
                "node_local_misses": nodelocal_misses,
                "node_local_hits": nodelocal_hits,
                "node_local_metrics": nodelocal_after if node_local_dns else {},
                "placement": placement,
                "endpoint_samples": len(endpoints.samples) if endpoints else 0,
                "recovered": recovered,
            }
        )
    finally:
        if endpoints is not None:
            endpoints.stop()
        for probe, quorum in probes.values():
            probe.stop()
            quorum.stop()
        if stopped_node and not kube.node_ready(stopped_node):
            start_node(stopped_node)
            _wait_node_up(kube, stopped_node)
        node_local.set_enabled(node_local_before)
        coredns.set_replicas(original_replicas)
        coredns.wait_replicas(original_replicas)
        if autoscaler_replicas:
            coredns.set_autoscaler_replicas(autoscaler_replicas)
        if restart_needed:
            for variant in variants:
                _restart_data_pods(variant)
    return cell_result


@pytest.mark.parametrize(
    "node_local_dns", NODE_LOCAL_CELLS, ids=["plain", "nodelocal"]
)
@pytest.mark.parametrize("outage", OUTAGE_MODES, ids=["dns", "zone"])
@pytest.mark.parametrize("repeat", range(REPEATS), ids=[f"r{i + 1}" for i in range(REPEATS)])
def test_dns_matrix(
    kube: Kube,
    report: Report,
    artifacts_dir: Path,
    outage: str,
    node_local_dns: bool,
    repeat: int,
) -> None:
    try:
        assert_dns_matrix_allowed()
        assert_destructive_allowed("DNS-матрица")
    except StandError as exc:
        pytest.skip(str(exc))
    if node_local_dns and not os.environ.get("E2E_NODELOCALDNS_MANIFEST", "").strip():
        pytest.skip("нет E2E_NODELOCALDNS_MANIFEST: ячейку с NodeLocal DNSCache не собрать")
    if outage == "zone" and shutil.which("yc") is None:
        pytest.skip("нет yc: узел не остановить")

    result = _run_cell(
        kube,
        report,
        outage=outage,
        node_local_dns=node_local_dns,
        repeat=repeat + 1 if REPEATS > 1 else None,
    )
    suffix = "nodelocal" if node_local_dns else "plain"
    name = f"dns-{outage}-{suffix}"
    if REPEATS > 1:
        name += f"-r{repeat + 1}"
    dump_artifact(artifacts_dir, name, result)
