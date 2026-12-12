"""DNS-окно Sentinel при отказе CoreDNS: с NodeLocal DNSCache и без.

Меряется не вариант, а платформа. Два отказа:

- `dns` — гасим только поды CoreDNS на заданное время, узлы и данные живы.
  Изолирует эффект DNS: окно задаётся вручную, стенд не пересоздаётся.
- `zone` — останавливаем узел, на котором стоит реплика CoreDNS. Реалистично,
  но теряется под данных, а восстановление узла добавляет минуты.

Ячейка действительна, только если число реплик CoreDNS и состояние
NodeLocal DNSCache совпали с заданными: managed-аддон может откатить `scale`,
и тогда замер идёт не по той конфигурации.

Запуск — отдельным проходом, никогда вместе с drain и отказом зоны:

    E2E_DNS_MATRIX=1 E2E_ALLOW_DESTRUCTIVE=1 pytest -m dns_matrix
"""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from lab.cluster import Kube
from lab.dns import (
    CommandProbe,
    CoreDns,
    NodeLocalDns,
    QuorumWatch,
    first_change,
    outage_window,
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
from variants import SENTINEL_VARIANTS, create
from variants.base import SentinelTarget, Variant

from .helpers import dump_artifact, env_float, env_int

pytestmark = [pytest.mark.cluster, pytest.mark.destructive, pytest.mark.dns_matrix]

OUTAGE_MODES = ("dns", "zone")
NODE_LOCAL_CELLS = (False, True)

CORE_DNS_REPLICAS = env_int("E2E_DNS_COREDNS_REPLICAS", 3)
DNS_OUTAGE_S = env_float("E2E_DNS_OUTAGE_S", 180.0)
PROBE_INTERVAL_S = env_float("E2E_DNS_PROBE_INTERVAL_S", 0.2)
PROBE_TIMEOUT_S = env_float("E2E_DNS_PROBE_TIMEOUT_S", 1.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 300.0)
NODE_TIMEOUT_S = env_float("E2E_DNS_NODE_TIMEOUT_S", 900.0)


def _installed_variants(kube: Kube) -> list[Variant]:
    return [variant for variant in (create(name, kube) for name in SENTINEL_VARIANTS) if variant.pods()]


def _restart_data_pods(variant: Variant) -> None:
    """Пересоздать поды данных: `resolv.conf` читается при старте контейнера.

    Без этого шага включение или выключение NodeLocal DNSCache не влияет на
    замер — поды продолжат ходить по старой конфигурации DNS.
    """

    for pod in variant.data_pods():
        variant.restart_pod(pod.name)
    variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)


def _zone(kube: Kube, node: str) -> str:
    return kube.node_zones().get(node, "") if node else ""


def _node_with_coredns(coredns: CoreDns) -> str:
    for pod in coredns.pods():
        if pod.node:
            return pod.node
    raise LabError("не нашёл под CoreDNS с узлом: останавливать нечего")


def _ask(variant: Variant, targets: Mapping[str, SentinelTarget]) -> Callable[[str], str]:
    group = str(variant.spec.master_group)

    def ask(pod: str) -> str:
        return variant.ask_sentinel(
            targets[pod],
            "SENTINEL",
            "get-master-addr-by-name",
            group,
            timeout=PROBE_TIMEOUT_S,
        )

    return ask


def _quorum(variant: Variant, targets: Mapping[str, SentinelTarget], pods: list[str]) -> Callable[[], int | None]:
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


def _wait_outage_and_recovery(probes: Mapping[str, tuple[CommandProbe, QuorumWatch]], *, timeout_s: float) -> bool:
    """Дождаться, пока все пробы увидят отказ и снова ответят."""

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if probes and all(_failed_and_recovered(probe) for probe, _ in probes.values()):
            return True
        time.sleep(1)
    return False


def _wait_node_up(kube: Kube, node: str) -> None:
    deadline = time.monotonic() + NODE_TIMEOUT_S
    while not kube.node_ready(node):
        if time.monotonic() > deadline:
            raise LabError(f"узел {node} не вернулся в Ready за {NODE_TIMEOUT_S:.0f} с")
        time.sleep(2)


def _run_cell(
    kube: Kube,
    report: Report,
    *,
    outage: str,
    node_local_dns: bool,
) -> dict:
    coredns = CoreDns(kube)
    node_local = NodeLocalDns(kube)
    variants = _installed_variants(kube)
    if not variants:
        raise LabError("в namespace нет подов Sentinel-вариантов: мерить нечего")

    original_replicas = coredns.replicas()
    node_local_before = node_local.installed()
    stopped_node = ""
    probes: dict[str, tuple[CommandProbe, QuorumWatch]] = {}
    cell_result: dict = {"outage": outage, "node_local_dns": node_local_dns}
    try:
        coredns.set_replicas(CORE_DNS_REPLICAS)
        state = coredns.wait_replicas(CORE_DNS_REPLICAS)
        if outage == "zone":
            stopped_node = _node_with_coredns(coredns)
        node_local.set_enabled(node_local_dns)
        valid = state.matches(CORE_DNS_REPLICAS) and node_local.installed() == node_local_dns
        cell = report.add_dns_cell(
            core_dns_replicas=state.replicas,
            core_dns_zones=list(state.zones),
            node_local_dns=node_local_dns,
            killed_zone=_zone(kube, stopped_node),
            outage=outage,
            valid=valid,
        )

        for variant in variants:
            _restart_data_pods(variant)

        for variant in variants:
            targets = {target.pod: target for target in variant.sentinel_targets()}
            pods = [
                pod.name
                for pod in variant.data_pods()
                if pod.node != stopped_node and pod.name in targets
            ]
            probe = CommandProbe(
                _ask(variant, targets), pods, interval_s=PROBE_INTERVAL_S, timeout_s=PROBE_TIMEOUT_S
            )
            quorum = QuorumWatch(_quorum(variant, targets, pods))
            probe.start()
            quorum.start()
            probes[variant.name] = (probe, quorum)

        if outage == "dns":
            with coredns.outage(seconds=DNS_OUTAGE_S):
                pass
            recovered = _wait_outage_and_recovery(probes, timeout_s=RECOVERY_TIMEOUT_S)
        else:
            stop_node(stopped_node)
            recovered = _wait_outage_and_recovery(probes, timeout_s=NODE_TIMEOUT_S)
            start_node(stopped_node)
            _wait_node_up(kube, stopped_node)

        for variant in variants:
            variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)

        for name, (probe, quorum) in probes.items():
            probe.stop()
            quorum.stop()
            report.record_dns(
                cell,
                name,
                dns_window_s=outage_window(probe.samples),
                dns_quorum_min=quorum.minimum(),
                t_switch_s=first_change(probe.samples),
            )
        cell_result.update(
            {
                "valid": valid,
                "core_dns_replicas": state.replicas,
                "core_dns_zones": list(state.zones),
                "node_local_dns_before": node_local_before,
                "killed_node": stopped_node,
                "recovered": recovered,
                "variants": {
                    name: {
                        "dns_window_s": outage_window(probe.samples),
                        "dns_quorum_min": quorum.minimum(),
                        "t_switch_s": first_change(probe.samples),
                        "samples": len(probe.samples),
                    }
                    for name, (probe, quorum) in probes.items()
                },
            }
        )
    finally:
        for probe, quorum in probes.values():
            probe.stop()
            quorum.stop()
        if stopped_node and not kube.node_ready(stopped_node):
            start_node(stopped_node)
            _wait_node_up(kube, stopped_node)
        node_local.set_enabled(node_local_before)
        coredns.set_replicas(original_replicas)
        coredns.wait_replicas(original_replicas)
        for variant in variants:
            _restart_data_pods(variant)
    return cell_result


@pytest.mark.parametrize(
    "node_local_dns", NODE_LOCAL_CELLS, ids=["без-node-local", "с-node-local"]
)
@pytest.mark.parametrize("outage", OUTAGE_MODES, ids=["dns", "zone"])
def test_dns_matrix(
    kube: Kube,
    report: Report,
    artifacts_dir: Path,
    outage: str,
    node_local_dns: bool,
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

    result = _run_cell(kube, report, outage=outage, node_local_dns=node_local_dns)
    suffix = "nodelocal" if node_local_dns else "plain"
    dump_artifact(artifacts_dir, f"dns-{outage}-{suffix}", result)
