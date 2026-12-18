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

import ipaddress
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
from variants.base import SentinelTarget, SentinelVariant, Variant

from .helpers import dump_artifact, env_float, env_int

pytestmark = [pytest.mark.cluster, pytest.mark.destructive, pytest.mark.dns_matrix]

OUTAGE_MODES = ("dns", "zone")
NODE_LOCAL_CELLS = (False, True)

CORE_DNS_REPLICAS = env_int("E2E_DNS_COREDNS_REPLICAS", 3)
DNS_OUTAGE_S = env_float("E2E_DNS_OUTAGE_S", 180.0)
PROBE_INTERVAL_S = env_float("E2E_DNS_PROBE_INTERVAL_S", 0.2)
# `kubectl exec` до пода идёт через API-сервер и на стенде занимает около
# секунды (0,96–1,12 с). Таймаут 1 с превращал пробу в
# измерение задержки exec: у cloudpirates и valkey-official каждый вызов
# «падал», и окно DNS получалось null без единого отказа DNS. Запас — на
# очередь API-сервера при отказе узла.
PROBE_TIMEOUT_S = env_float("E2E_DNS_PROBE_TIMEOUT_S", 5.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 300.0)
NODE_TIMEOUT_S = env_float("E2E_DNS_NODE_TIMEOUT_S", 900.0)
# Сколько наблюдать отказ, прежде чем признать, что DNS его пережил.
QUIET_AFTER_S = env_float("E2E_DNS_QUIET_AFTER_S", 120.0)


def _installed_variants(kube: Kube) -> list[Variant]:
    return [variant for variant in (create(name, kube) for name in SENTINEL_VARIANTS) if variant.pods()]


def _restart_data_pods(variant: Variant) -> None:
    """Пересоздать поды данных: `resolv.conf` читается при старте контейнера.

    Без этого шага включение или выключение NodeLocal DNSCache не влияет на
    замер — поды продолжат ходить по старой конфигурации DNS.
    """

    # У официального чарта Valkey Sentinel — отдельный StatefulSet, и его
    # `resolv.conf` тоже читается при старте: без пересоздания этих подов
    # ячейка с NodeLocal DNSCache мерила бы старую конфигурацию DNS.
    names = {pod.name for pod in variant.data_pods()} | {
        pod.name for pod in variant.sentinel_pods()
    }
    for name in sorted(names):
        variant.restart_pod(name)
        # Ждём вариант после каждого пода: одновременный рестарт всех Sentinel
        # оставляет их с разными мастерами (valkey-official: один считает
        # мастером valkey-official-1, два других — 0), и `master_agreement`
        # не сходится за 300 с.
        variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)


def _zone(kube: Kube, node: str) -> str:
    return kube.node_zones().get(node, "") if node else ""


def _node_with_coredns(coredns: CoreDns, avoid: set[str] | None = None) -> str:
    """Узел с репликой CoreDNS; по возможности без подов groundhog2k.

    У groundhog2k известный дефект: после пересоздания пода Sentinel помнит
    старый IP и уходит в `NOQUORUM` (#77). Ячейка меряет DNS-окно, поэтому
    не останавливаем узел с его подом, если есть другой узел с CoreDNS.
    """

    pods = [pod for pod in coredns.pods() if pod.node]
    avoid = avoid or set()
    for pod in pods:
        if pod.node not in avoid:
            return pod.node
    for pod in pods:
        return pod.node
    raise LabError("не нашёл под CoreDNS с узлом: останавливать нечего")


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
        # разрешать не нужно: groundhog2k анонсирует по IP, и DNS ему не
        # нужен. Проверка идёт в том же поде и контейнере, что и запрос.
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
    `/etc/hosts`, и `getent hosts` не идёт в CoreDNS. Проба из него давала
    нулевое окно при выключенном CoreDNS: cloudpirates показывает 0,0 с, а
    valkey-official с отдельными подами Sentinel — 211 с.
    Если живых подов кроме мастера нет, мастер остаётся: лучше измерить
    хотя бы доступность Sentinel.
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
) -> dict:
    coredns = CoreDns(kube)
    node_local = NodeLocalDns(kube)
    variants = _installed_variants(kube)
    if not variants:
        raise LabError("в namespace нет подов Sentinel-вариантов: мерить нечего")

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
    cell_result: dict = {"outage": outage, "node_local_dns": node_local_dns}
    try:
        if autoscaler_replicas:
            coredns.set_autoscaler_replicas(0)
            coredns.wait_autoscaler_stopped()
        coredns.set_replicas(CORE_DNS_REPLICAS)
        state = coredns.wait_replicas(CORE_DNS_REPLICAS)
        if outage == "zone":
            avoid = {
                pod.node
                for variant in variants
                if variant.name == "redis-groundhog2k"
                for pod in variant.pods()
                if pod.node
            }
            stopped_node = _node_with_coredns(coredns, avoid=avoid)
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

        for variant in variants:
            targets = {target.pod: target for target in variant.sentinel_targets()}
            pods = _probe_pods(variant, targets, stopped_node=stopped_node)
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
            recovered = _wait_outage_and_recovery(
                probes, timeout_s=RECOVERY_TIMEOUT_S, quiet_after_s=QUIET_AFTER_S
            )
        else:
            stop_node(stopped_node)
            recovered = _wait_outage_and_recovery(
                probes, timeout_s=NODE_TIMEOUT_S, quiet_after_s=QUIET_AFTER_S
            )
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
