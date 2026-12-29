"""Отказ узла: две последовательные остановки ВМ в одной зоне.

Сценарий общий для стенда: в каждой зоне два узла, на каждом стоят поды всех
четырёх вариантов. Одной остановкой нельзя задеть мастеров всех вариантов,
поэтому мастера заранее переводятся на поды целевой зоны, а затем по очереди
останавливаются оба её узла. Каждый вариант попадает под остановку своего
мастера ровно один раз; из этого шага и берётся его результат `node_failure`.

Реплика CoreDNS на останавливаемом узле изолируется: автоскейлер DNS
приостанавливается, реплика уводится на другой узел, число реплик не
меняется. Влияние мёртвого endpoint CoreDNS на Sentinel — отдельная серия
DNS-матрицы, а не этот сценарий.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from redis.crc import key_slot

from lab.cluster import Kube
from lab.dns import CoreDns, NodeLocalDns, NodeWatch
from lab.models import Health, LabError, Pod
from lab.parsing import parse_ckquorum, parse_ckquorum_usable
from lab.report import Report, ScenarioResult
from lab.rpo import loss_window_s, measure
from lab.stand import (
    StandError,
    assert_destructive_allowed,
    cleanup_after_node_return,
    start_node,
    stop_node,
)
from lab.workload import Writer, read_present
from variants import SPECS, create
from variants.base import ClusterVariant, RedisFactory, SentinelVariant, Variant

from .helpers import ScenarioTimeout, dump_artifact, env_float, env_int, wait_for

pytestmark = [pytest.mark.cluster, pytest.mark.destructive]

WRITER_THREADS = env_int("E2E_WRITER_THREADS", 4)
PAYLOAD_BYTES = env_int("E2E_PAYLOAD_BYTES", 20_000)
STABILIZE_S = env_float("E2E_STABILIZE_S", 30.0)
RTO_TIMEOUT_S = env_float("E2E_RTO_TIMEOUT_S", 180.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 600.0)
RPO_WINDOW_S = env_float("E2E_RPO_WINDOW_S", 1.0)
NODE_RETURN_TIMEOUT_S = env_float("E2E_NODE_RETURN_TIMEOUT_S", 600.0)
POD_RECREATE_TIMEOUT_S = env_float("E2E_NODE_POD_TIMEOUT_S", 600.0)
COREDNS_TIMEOUT_S = env_float("E2E_NODE_COREDNS_TIMEOUT_S", 600.0)
POLL_S = env_float("E2E_NODE_POLL_S", 1.0)
TARGET_ZONE_ENV = "E2E_NODE_FAILURE_ZONE"
NODE_LOCAL_TIMEOUT_S = env_float("E2E_NODE_LOCAL_TIMEOUT_S", 300.0)
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
LOG_LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\s+(?P<message>.*)$"
)
SENTINEL_MARKERS = (
    "+try-failover",
    "+selected-slave",
    "+promoted-slave",
    "+failover-end",
    "+switch-master",
    "+config-update-from",
    "+new-epoch",
)


@dataclass(frozen=True)
class VariantPlan:
    """Куда в целевой зоне переводится мастер варианта."""

    target_pod: str
    node: str
    desired_masters: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    zone: str
    nodes: tuple[str, str]
    variants: dict[str, VariantPlan]


@dataclass
class PodWatchState:
    initial_uid: str
    initial_phase: str
    initial_ready: bool
    initial_node: str
    recreated_at: float | None = None
    running_at: float | None = None
    ready_at: float | None = None
    current_uid: str = ""
    current_phase: str = ""
    current_ready: bool = False
    current_node: str = ""
    current_ip: str = ""


@dataclass
class WatchResult:
    """Что успел записать фоновый наблюдатель варианта от T0."""

    master_before: str
    expected_sentinels: int = 0
    master_after: str = ""
    master_changed_at: float | None = None
    master_samples: list[dict[str, Any]] = field(default_factory=list)
    write_resumed_at: float | None = None
    quorum_down_at: float | None = None
    quorum_restored_at: float | None = None
    usable_min: int | None = None
    health_ok_after: bool = False
    health_after: dict[str, Any] = field(default_factory=dict)
    master_agreement_ok: bool = True
    pods: dict[str, PodWatchState] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    samples: int = 0


def _installed_variants(kube: Kube, copies: tuple[str | None, ...]) -> list[Variant]:
    variants = (create(name, kube, copy=copy) for name in SPECS for copy in copies)
    return [variant for variant in variants if variant.pods()]


def _parse_rfc3339(value: str) -> datetime:
    match = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z$", value.strip())
    if not match:
        raise ValueError(f"не RFC3339: {value!r}")
    base = datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC)
    fraction = (match.group(2) or "0")[:6].ljust(6, "0")
    return base + timedelta(microseconds=int(fraction))


def _operator_pairs(variant: ClusterVariant) -> list[tuple[str, str]]:
    """Пары «мастер — его реплика» по шардам из CLUSTER NODES."""

    records = variant.cluster_records(timeout=10)
    masters = [record for record in records if record.role == "master"]
    if not masters:
        raise LabError(f"{variant.label}: в CLUSTER NODES нет мастеров")
    pairs: list[tuple[str, str]] = []
    for master in masters:
        replicas = [
            record
            for record in records
            if record.role == "replica" and record.master_id == master.node_id
        ]
        if len(replicas) != 1:
            raise LabError(
                f"{variant.label}: у мастера {master.pod} {len(replicas)} реплик, ожидалась одна"
            )
        pairs.append(tuple(sorted((master.pod, replicas[0].pod))))
    known = [pod for pair in pairs for pod in pair]
    if len(set(known)) != len(known) or len(known) != len(records):
        raise LabError(f"{variant.label}: шарды в CLUSTER NODES не разбиваются на пары")
    return sorted(pairs)


def _operator_orientations(
    pairs: list[tuple[str, str]], pod_zone: dict[str, str]
) -> list[tuple[str, ...]]:
    """Все раскладки мастеров, где в каждой зоне ровно один мастер."""

    orientations: list[tuple[str, ...]] = []
    for choice in product((0, 1), repeat=len(pairs)):
        chosen = tuple(pairs[index][choice[index]] for index in range(len(pairs)))
        zones = [pod_zone.get(pod, "") for pod in chosen]
        if all(zones) and len(set(zones)) == len(pairs):
            orientations.append(chosen)
    if not orientations:
        raise LabError("нет раскладки мастеров valkey-operator 1/1/1 по зонам")
    return orientations


def _choose_plan(kube: Kube, variants: list[Variant]) -> Plan:
    zones = kube.node_zones()
    by_zone: dict[str, list[str]] = {}
    for node, zone in zones.items():
        if zone:
            by_zone.setdefault(zone, []).append(node)
    candidates = sorted(zone for zone, nodes in by_zone.items() if len(nodes) == 2)
    requested = (os.environ.get(TARGET_ZONE_ENV) or "").strip()
    if requested:
        if requested not in candidates:
            raise LabError(
                f"{TARGET_ZONE_ENV}={requested!r}: нужна зона с двумя узлами; есть {candidates}"
            )
        candidates = [requested]
    if not candidates:
        raise LabError(f"нет зоны с двумя узлами: {json.dumps(by_zone, ensure_ascii=False)}")

    best_score: tuple[int, str] | None = None
    best_plan: Plan | None = None
    for zone in candidates:
        zone_nodes = tuple(sorted(by_zone[zone]))
        options_per_variant: list[list[VariantPlan]] = []
        possible = True
        for variant in variants:
            pods = variant.data_pods()
            if isinstance(variant, ClusterVariant):
                pairs = _operator_pairs(variant)
                pod_zone = {pod.name: zones.get(pod.node, "") for pod in pods}
                options: list[VariantPlan] = []
                for orientation in _operator_orientations(pairs, pod_zone):
                    in_zone = [pod for pod in orientation if pod_zone.get(pod) == zone]
                    if len(in_zone) != 1:
                        continue
                    pod = in_zone[0]
                    node = next((item.node for item in pods if item.name == pod), "")
                    if node in zone_nodes:
                        options.append(VariantPlan(pod, node, tuple(sorted(orientation))))
                if not options:
                    possible = False
                    break
                options_per_variant.append(options)
            else:
                in_zone = [pod for pod in pods if pod.node in zone_nodes]
                if len(in_zone) != 1:
                    possible = False
                    break
                options_per_variant.append([VariantPlan(in_zone[0].name, in_zone[0].node)])
        if not possible:
            continue
        for combo in product(*options_per_variant):
            mapping = {variant.label: item for variant, item in zip(variants, combo)}
            counts = Counter(item.node for item in combo)
            score = (max(counts.values()), zone)
            if best_score is None or score < best_score:
                best_score = score
                best_plan = Plan(zone=zone, nodes=zone_nodes, variants=mapping)
    if best_plan is None:
        raise LabError("не удалось выбрать целевую зону: у вариантов нет подов в её узлах")
    return best_plan


def _sentinel_answer(variant: SentinelVariant, *args: str, timeout: float = 10.0) -> str:
    errors: list[str] = []
    for target in variant.sentinel_targets():
        try:
            return variant.ask_sentinel(target, *args, timeout=timeout)
        except LabError as exc:
            errors.append(f"{target.pod}: {exc}")
    raise LabError(f"{variant.label}: Sentinel не ответил: {'; '.join(errors)}")


def _sentinel_ip_errors(variant: SentinelVariant) -> list[str]:
    errors: list[str] = []
    group = str(variant.spec.master_group)
    for target in variant.sentinel_targets():
        for command in ("replicas", "sentinels"):
            try:
                answer = variant.ask_sentinel(
                    target, "SENTINEL", command, group, timeout=10
                )
            except LabError as exc:
                errors.append(f"{target.pod} SENTINEL {command}: {exc}")
                continue
            found = sorted(set(IPV4_RE.findall(answer)))
            if found:
                errors.append(f"{target.pod} SENTINEL {command}: IP вместо FQDN {found}")
    return errors


def _wait_health_ready(variant: Variant, *, timeout_s: float, message: str) -> None:
    def ready() -> bool:
        health = variant.health(timeout=10)
        if not health.ready:
            return False
        if isinstance(variant, SentinelVariant):
            expected = len(variant.sentinel_pods())
            return bool(
                health.ckquorum_ok
                and (health.ckquorum_usable or 0) >= expected
                and health.master_agreement is not False
            )
        return True

    wait_for(
        ready,
        timeout_s=timeout_s,
        interval_s=1.0,
        message=message,
    )


def _sentinel_replica_priorities(variant: SentinelVariant) -> dict[str, int] | None:
    """Приоритеты реплик, которые видит Sentinel: под → число реплик."""

    fields: dict[str, str] = {}
    blocks: list[dict[str, str]] = []
    pending_key: str | None = None
    try:
        text = _sentinel_answer(
            variant, "SENTINEL", "replicas", str(variant.spec.master_group), timeout=10
        )
    except LabError:
        return None
    for line in (item.strip().strip('"') for item in text.splitlines() if item.strip()):
        if pending_key is None:
            pending_key = line
            continue
        if pending_key == "name" and "name" in fields:
            blocks.append(fields)
            fields = {}
        fields[pending_key] = line
        pending_key = None
    if fields:
        blocks.append(fields)
    priorities: dict[str, int] = {}
    for block in blocks:
        address = block.get("ip") or block.get("name") or ""
        port = block.get("port") or str(variant.spec.data_port)
        if not address or not port.isdigit():
            continue
        try:
            pod = variant.resolve(address, int(port)).pod
        except LabError:
            continue
        raw = block.get("slave-priority") or block.get("replica-priority")
        if raw and raw.lstrip("-").isdigit():
            priorities[pod] = int(raw)
    return priorities


def _wait_sentinel_priorities(
    variant: SentinelVariant, expected: dict[str, int], *, timeout_s: float = 45.0
) -> None:
    """Дать Sentinel увидеть новые `replica-priority` до `SENTINEL FAILOVER`."""

    deadline = time.monotonic() + timeout_s
    seen: dict[str, int] | None = None
    while time.monotonic() < deadline:
        seen = _sentinel_replica_priorities(variant)
        if seen is not None and all(seen.get(pod) == value for pod, value in expected.items()):
            return
        time.sleep(1.0)
    raise LabError(
        f"{variant.label}: Sentinel не увидел replica-priority {expected} за "
        f"{timeout_s:.0f} с; видел {seen}"
    )


def _failover_priorities(pods: list[str], target_pod: str) -> dict[str, int]:
    """`replica-priority` для выбора целевого пода: у Sentinel меньше — лучше."""

    return {name: 1 if name == target_pod else 1000 for name in pods}


def _ensure_sentinel_master(variant: SentinelVariant, target_pod: str) -> None:
    current = variant.master(timeout=10).pod
    if current != target_pod:
        pods = [pod.name for pod in variant.data_pods()]
        if target_pod not in pods or current not in pods:
            raise LabError(
                f"{variant.label}: мастер {current} или цель {target_pod} не из подов {pods}"
            )
        priorities = _failover_priorities(pods, target_pod)
        try:
            for name, priority in priorities.items():
                variant.set_replica_priority(name, priority, timeout=10)
            _wait_sentinel_priorities(
                variant,
                {name: priority for name, priority in priorities.items() if name != current},
            )
            variant.force_failover(timeout=10)
            wait_for(
                lambda: variant.master(timeout=10).pod == target_pod,
                timeout_s=RTO_TIMEOUT_S,
                interval_s=1.0,
                message=f"{variant.label}: мастер не переведён на {target_pod}",
            )
        finally:
            for name in pods:
                with suppress(LabError):
                    variant.set_replica_priority(name, 100, timeout=10)
    wait_for(
        lambda: variant.read_replication(target_pod).get("role") == "master",
        timeout_s=RTO_TIMEOUT_S,
        interval_s=1.0,
        message=f"{variant.label}: {target_pod} не стал мастером",
    )
    _wait_health_ready(
        variant,
        timeout_s=RECOVERY_TIMEOUT_S,
        message=f"{variant.label}: не здоров после перевода мастера",
    )


def _pair_master(variant: ClusterVariant, pair: tuple[str, str]) -> str:
    try:
        records = variant.cluster_records(timeout=10)
    except LabError:
        return ""
    for record in records:
        if record.role == "master" and record.pod in pair:
            return record.pod
    return ""


def _ensure_operator_orientation(variant: ClusterVariant, desired_masters: tuple[str, ...]) -> None:
    desired = set(desired_masters)
    pairs = _operator_pairs(variant)
    if len(pairs) != len(desired):
        raise LabError(
            f"{variant.label}: шардов {len(pairs)}, а мастеров в раскладке {len(desired)}"
        )
    for pair in pairs:
        targets = [pod for pod in pair if pod in desired]
        if len(targets) != 1:
            raise LabError(f"{variant.label}: в паре {pair} нет ровно одного желаемого мастера")
        target = targets[0]
        if _pair_master(variant, pair) != target:
            variant.cluster_failover(target, timeout=60)
            wait_for(
                lambda pair=pair, target=target: _pair_master(variant, pair) == target,
                timeout_s=RTO_TIMEOUT_S,
                interval_s=1.0,
                message=f"{variant.label}: шард не переведён на {target}",
            )
            _wait_health_ready(
                variant,
                timeout_s=RECOVERY_TIMEOUT_S,
                message=f"{variant.label}: не здоров после CLUSTER FAILOVER",
            )
    _wait_health_ready(
        variant,
        timeout_s=RECOVERY_TIMEOUT_S,
        message=f"{variant.label}: не здоров после раскладки мастеров",
    )


def _operator_zone_errors(variant: ClusterVariant) -> list[str]:
    zones = variant.kube.node_zones()
    pods = {pod.name: pod for pod in variant.data_pods()}
    try:
        records = variant.cluster_records(timeout=10)
    except LabError as exc:
        return [f"CLUSTER NODES: {exc}"]
    masters = [record.pod for record in records if record.role == "master"]
    errors: list[str] = []
    by_zone: dict[str, list[str]] = {}
    for pod in masters:
        item = pods.get(pod)
        zone = zones.get(item.node, "") if item else ""
        if not zone:
            errors.append(f"у мастера {pod} не определена зона")
            continue
        by_zone.setdefault(zone, []).append(pod)
    for zone, names in sorted(by_zone.items()):
        if len(names) > 1:
            errors.append(f"в зоне {zone} несколько мастеров: {', '.join(names)}")
    return errors


def _coredns_off_node(kube: Kube, coredns: CoreDns, node: str, replicas: int) -> dict[str, Any]:
    """Увести реплики CoreDNS с узла, не меняя их числа, и вернуть снимок."""

    pods_before = coredns.pods()
    on_node = [pod for pod in pods_before if pod.node == node]
    result: dict[str, Any] = {
        "node": node,
        "replicas": replicas,
        "moved": bool(on_node),
        "pods_before": [
            {"name": pod.name, "node": pod.node, "ready": pod.ready, "ip": pod.ip}
            for pod in pods_before
        ],
    }
    if not on_node:
        return result
    cordoned = False
    try:
        kube.cordon(node)
        cordoned = True
        for pod in on_node:
            kube.with_namespace("kube-system").delete_pod(
                pod.name, wait=False, grace=0, ignore_not_found=True
            )
        deadline = time.monotonic() + COREDNS_TIMEOUT_S
        while True:
            pods_now = coredns.pods()
            ready = len(pods_now) == replicas and all(pod.ready for pod in pods_now)
            if ready and all(pod.node != node for pod in pods_now):
                break
            if time.monotonic() > deadline:
                state = ", ".join(f"{pod.name}={pod.node}/{pod.ready}" for pod in pods_now)
                raise LabError(
                    f"CoreDNS не ушёл с узла {node} за {COREDNS_TIMEOUT_S:.0f} с: {state}"
                )
            time.sleep(1)
    finally:
        if cordoned:
            kube.uncordon(node)
    pods_after = coredns.pods()
    if any(pod.node == node for pod in pods_after):
        raise LabError(f"на узле {node} снова есть под CoreDNS после uncordon")
    result["pods_after"] = [
        {"name": pod.name, "node": pod.node, "ready": pod.ready, "ip": pod.ip} for pod in pods_after
    ]
    return result


def _event_timestamps(item: dict[str, Any]) -> list[datetime]:
    values: list[datetime] = []
    for key in ("firstTimestamp", "lastTimestamp", "eventTime"):
        raw = item.get(key)
        if not raw:
            continue
        with suppress(ValueError):
            values.append(_parse_rfc3339(str(raw)))
    series = item.get("series") or {}
    raw = series.get("lastObservedTime")
    if raw:
        with suppress(ValueError):
            values.append(_parse_rfc3339(str(raw)))
    return values


def _multi_attach_events(kube: Kube, t0_wall: datetime) -> tuple[list[dict[str, Any]], str | None]:
    try:
        payload = json.loads(kube.get_raw("/api/v1/events") or "{}")
    except Exception as exc:  # noqa: BLE001 — события нужны только для метрики
        return [], str(exc)
    events: list[dict[str, Any]] = []
    for item in payload.get("items") or []:
        reason = str(item.get("reason") or "")
        message = str(item.get("message") or "")
        if "multi-attach" not in message.lower() and "multiattach" not in reason.lower():
            continue
        # Повторяющееся событие хранит и первый, и последний момент серии:
        # старый firstTimestamp от прошлого шага не должен скрыть новое
        # возникновение Multi-Attach после T0.
        candidates = [
            relative
            for timestamp in _event_timestamps(item)
            if -5 <= (relative := (timestamp - t0_wall).total_seconds()) <= 1800
        ]
        if not candidates:
            continue
        relative = min(candidates)
        involved = item.get("involvedObject") or {}
        events.append(
            {
                "t_s": round(relative, 2),
                "reason": reason,
                "message": message,
                "object_kind": involved.get("kind"),
                "object_name": involved.get("name"),
                "namespace": involved.get("namespace"),
            }
        )
    events.sort(key=lambda entry: entry["t_s"])
    return events, None


def _pod_claims(kube: Kube, variant: Variant, pod: str) -> list[str]:
    try:
        item = kube.with_namespace(variant.namespace).get_object("pod", pod)
    except LabError:
        return []
    claims: list[str] = []
    for volume in item.get("spec", {}).get("volumes") or []:
        claim = (volume.get("persistentVolumeClaim") or {}).get("claimName")
        if claim:
            claims.append(str(claim))
    return claims


class VariantWatcher:
    """Фоновый наблюдатель одного варианта от T0 до конца шага.

    Отдельный поток на вариант нужен, чтобы метрики всех четырёх вариантов
    отсчитывались от одного T0 и не ждали друг друга: пока один вариант
    переключает мастера, остальные продолжают опрашиваться.
    """

    def __init__(
        self,
        variant: Variant,
        *,
        prefix: str,
        writer: Writer,
        resumes_before: int,
        tracked_pods: list[Pod],
        master_before: str,
        expected_sentinels: int,
        stopped_node: str,
        t0: float,
    ) -> None:
        self.variant = variant
        self.prefix = prefix
        self.writer = writer
        self.resumes_before = resumes_before
        self.expected_sentinels = expected_sentinels
        self.stopped_node = stopped_node
        self.t0 = t0
        self.result = WatchResult(
            master_before=master_before,
            expected_sentinels=expected_sentinels,
            pods={
                pod.name: PodWatchState(
                    initial_uid=pod.uid,
                    initial_phase=pod.phase,
                    initial_ready=pod.ready,
                    initial_node=pod.node,
                )
                for pod in tracked_pods
            },
        )
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"node-watch-{variant.label}", daemon=True
        )
        self._loop = 0
        self._last_pods: list[Pod] = []
        self._last_sentinel_pods: list[Pod] = []
        self._sentinel_targets = (
            variant.sentinel_targets() if isinstance(variant, SentinelVariant) else []
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=15)

    def preferred(self) -> str | None:
        pods = (
            self._last_sentinel_pods
            if isinstance(self.variant, SentinelVariant)
            else self._last_pods
        )
        for pod in pods:
            if pod.node != self.stopped_node and pod.ready:
                return pod.name
        for pod in pods:
            if pod.node != self.stopped_node:
                return pod.name
        return pods[0].name if pods else None

    def _poll_pods(self, now: float) -> None:
        try:
            pods = self.variant.pods()
        except Exception as exc:  # noqa: BLE001 — API может быть переходным
            self._remember_error(f"pods: {exc}")
            return
        self._last_pods = pods
        if isinstance(self.variant, SentinelVariant):
            selector = self.variant.spec.sentinel_selector
            if selector:
                try:
                    self._last_sentinel_pods = self.variant.kube.get_pods(selector)
                except Exception:  # noqa: BLE001 — поды Sentinel опрашиваются отдельно
                    self._last_sentinel_pods = pods
            else:
                self._last_sentinel_pods = pods
        all_pods = list(pods)
        if isinstance(self.variant, SentinelVariant):
            all_pods.extend(self._last_sentinel_pods)
        by_name = {pod.name: pod for pod in all_pods}
        for name, state in self.result.pods.items():
            current = by_name.get(name)
            if current is None:
                # Исчезновение старого пода — ещё не пересоздание: новый UID
                # мог появиться только следующим сэмплом.
                state.current_phase = "Missing"
                state.current_ready = False
                continue
            if current.uid != state.initial_uid:
                if state.recreated_at is None:
                    state.recreated_at = now
                state.current_uid = current.uid
                state.current_phase = current.phase
                state.current_ready = current.ready
                state.current_node = current.node
                state.current_ip = current.ip
                if current.phase == "Running" and state.running_at is None:
                    state.running_at = now
                if current.ready and state.ready_at is None:
                    state.ready_at = now

    def _poll_master(self, now: float) -> None:
        preferred = self.preferred()
        try:
            if isinstance(self.variant, SentinelVariant):
                node = self.variant.master(timeout=3, preferred=preferred)
            else:
                view = self.variant.cluster_view(timeout=3, preferred=preferred)
                node = view.master_for_slot(key_slot(self.prefix.encode()))
        except Exception as exc:  # noqa: BLE001 — во время переключения мастера может не быть
            self._remember_error(f"master: {exc}")
            return
        if node.pod != self.result.master_before:
            if self.result.master_changed_at is None:
                self.result.master_changed_at = now
            self.result.master_after = node.pod

    def _poll_sentinel_quorum(self, now: float) -> None:
        if not isinstance(self.variant, SentinelVariant):
            return
        alive = {pod.name for pod in self._last_sentinel_pods if pod.node != self.stopped_node}
        group = str(self.variant.spec.master_group)
        for target in self._sentinel_targets:
            if alive and target.pod not in alive:
                continue
            try:
                text = self.variant.ask_sentinel(target, "SENTINEL", "ckquorum", group, timeout=3)
            except LabError:
                continue
            ok = parse_ckquorum(text)
            usable = parse_ckquorum_usable(text)
            if usable is not None:
                self.result.usable_min = (
                    usable
                    if self.result.usable_min is None
                    else min(self.result.usable_min, usable)
                )
                if usable < self.expected_sentinels:
                    if self.result.quorum_down_at is None:
                        self.result.quorum_down_at = now
                elif (
                    self.result.quorum_down_at is not None
                    and ok
                    and usable >= self.expected_sentinels
                    and self.result.quorum_restored_at is None
                ):
                    self.result.quorum_restored_at = now
            return

    def _poll_cluster_health(self, now: float) -> None:
        if not isinstance(self.variant, ClusterVariant):
            return
        preferred = self.preferred()
        try:
            health = self.variant.health(timeout=5, preferred=preferred)
        except Exception as exc:  # noqa: BLE001 — кластер переходный
            self._remember_error(f"health: {exc}")
            return
        if (
            health.cluster_state == "ok"
            and health.slots_fail == 0
            and health.slots_assigned == 16384
        ):
            self.result.health_ok_after = True
            if self.result.master_changed_at is not None and self.result.quorum_restored_at is None:
                self.result.quorum_restored_at = now
        else:
            self.result.health_ok_after = False
            if self.result.quorum_down_at is None:
                self.result.quorum_down_at = now

    def _remember_error(self, text: str) -> None:
        if len(self.result.errors) < 12 and text not in self.result.errors:
            self.result.errors.append(text[:300])

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            self._poll_pods(started)
            self._poll_master(started)
            if isinstance(self.variant, SentinelVariant):
                self._poll_sentinel_quorum(started)
            elif self._loop % 2 == 0:
                self._poll_cluster_health(started)
            if (
                self.writer.stats.resumes > self.resumes_before
                and self.result.write_resumed_at is None
            ):
                self.result.write_resumed_at = started
            self.result.samples += 1
            self._loop += 1
            elapsed = time.monotonic() - started
            self._stop.wait(max(0.1, POLL_S - elapsed))


def _key_prefix(step: int, variant: Variant, *, affected: bool, target_pod: str | None) -> str:
    """Уникальный на шаг и вариант префикс ключей; у кластера — слот нужного шарда."""

    if isinstance(variant, ClusterVariant) and affected and target_pod:
        view = variant.cluster_view(timeout=10)
        slots: list[tuple[int, int]] | None = None
        for node, node_slots in view.primaries():
            if node.pod == target_pod:
                slots = list(node_slots)
                break
        if not slots:
            raise LabError(f"{variant.label}: у мастера {target_pod} нет слотов")
        for index in range(1, 2000):
            candidate = f"{{nf-s{step}-{variant.label}-{index}}}:k:"
            slot = key_slot(candidate.encode())
            if any(first <= slot <= last for first, last in slots):
                return candidate
        raise LabError(f"{variant.label}: не найден префикс в слотах {target_pod}")
    return f"{{nf-s{step}-{variant.label}}}:k:"


def _check_preconditions(
    kube: Kube,
    variables: list[Variant],
    plan: Plan,
    *,
    step: int,
    node: str,
    coredns: CoreDns,
    replicas: int,
) -> dict[str, Any]:
    errors: list[str] = []
    details: dict[str, Any] = {}
    coredns_pods = coredns.pods()
    on_node = [pod.name for pod in coredns_pods if pod.node == node]
    if on_node:
        errors.append(f"на узле {node} осталась реплика CoreDNS: {on_node}")
    if len(coredns_pods) != replicas or not all(pod.ready for pod in coredns_pods):
        errors.append(
            f"CoreDNS не в норме: подов {len(coredns_pods)}, нужно {replicas}, "
            f"готово {sum(pod.ready for pod in coredns_pods)}"
        )
    for variant in variables:
        planned = plan.variants[variant.label]
        affected = planned.node == node
        entry: dict[str, Any] = {
            "affected": affected,
            "target_pod": planned.target_pod,
            "target_node": planned.node,
        }
        if isinstance(variant, SentinelVariant):
            try:
                health = variant.health(timeout=10)
                entry["health"] = health.__dict__
            except LabError as exc:
                errors.append(f"{variant.label}: health недоступен: {exc}")
                details[variant.label] = entry
                continue
            expected = len(variant.sentinel_pods())
            entry["expected_sentinels"] = expected
            if not health.ready:
                errors.append(f"{variant.label}: не здоров перед остановкой: {health}")
            ip_errors = _sentinel_ip_errors(variant)
            entry["sentinel_ip_errors"] = ip_errors
            errors.extend(f"{variant.label}: {error}" for error in ip_errors)
            if affected:
                try:
                    current = variant.master(timeout=10).pod
                    entry["master"] = current
                    if current != planned.target_pod:
                        errors.append(
                            f"{variant.label}: мастер {current}, ожидался {planned.target_pod}"
                        )
                    role = variant.read_replication(planned.target_pod).get("role")
                    entry["target_role"] = role
                    if role != "master":
                        errors.append(
                            f"{variant.label}: роль {planned.target_pod} = {role!r}, ожидался master"
                        )
                except LabError as exc:
                    errors.append(f"{variant.label}: не удалось проверить мастера: {exc}")
                if not (health.ckquorum_ok and (health.ckquorum_usable or 0) >= expected):
                    errors.append(
                        f"{variant.label}: ckquorum {health.ckquorum_ok!r}/"
                        f"{health.ckquorum_usable}, ожидалось OK {expected} usable"
                    )
        else:
            try:
                health = variant.health(timeout=10)
                entry["health"] = health.__dict__
            except LabError as exc:
                errors.append(f"{variant.label}: health недоступен: {exc}")
                details[variant.label] = entry
                continue
            if (
                health.cluster_state != "ok"
                or health.slots_fail != 0
                or health.slots_assigned != 16384
            ):
                errors.append(f"{variant.label}: кластер не в норме: {health}")
            if affected:
                zone_errors = _operator_zone_errors(variant)
                entry["zone_errors"] = zone_errors
                errors.extend(f"{variant.label}: {error}" for error in zone_errors)
                try:
                    records = variant.cluster_records(timeout=10)
                    masters = sorted(record.pod for record in records if record.role == "master")
                    entry["masters"] = masters
                    if planned.target_pod not in masters:
                        errors.append(
                            f"{variant.label}: {planned.target_pod} не мастер из {masters}"
                        )
                except LabError as exc:
                    errors.append(f"{variant.label}: CLUSTER NODES недоступен: {exc}")
        details[variant.label] = entry
    return {
        "step": step,
        "node": node,
        "errors": errors,
        "details": details,
        "core_dns_pods": [
            {"name": pod.name, "node": pod.node, "ready": pod.ready, "ip": pod.ip}
            for pod in coredns_pods
        ],
    }


def _sentinel_events(variant: SentinelVariant, t0_wall: datetime) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    since = (t0_wall - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for pod in variant.sentinel_pods():
        try:
            output = variant.kube.logs(
                pod.name,
                container=variant.spec.sentinel_container,
                namespace=variant.namespace,
                timestamps=True,
                since_time=since,
                timeout=20,
            )
        except Exception:  # noqa: BLE001, S112 — под мог быть удалён вместе с логами
            continue
        for line in output.splitlines():
            match = LOG_LINE_RE.match(line.strip())
            if not match:
                continue
            try:
                timestamp = _parse_rfc3339(match.group("ts"))
            except ValueError:
                continue
            relative = (timestamp - t0_wall).total_seconds()
            if relative < -1 or relative > 1800:
                continue
            message = match.group("message")
            for marker in SENTINEL_MARKERS:
                if marker in message:
                    events.append(
                        {
                            "pod": pod.name,
                            "marker": marker,
                            "t_s": round(relative, 2),
                            "message": message[:400],
                        }
                    )
    events.sort(key=lambda entry: entry["t_s"])
    return events


def _node_timeline(watch: NodeWatch, t0: float) -> dict[str, Any]:
    transitions: list[dict[str, Any]] = []
    t_not_ready: float | None = None
    t_unknown: float | None = None
    t_ready_return: float | None = None
    seen_not_ready = False
    for sample in watch.transitions():
        if sample.at < t0 - 1.0:
            continue
        t_s = round(max(0.0, sample.at - t0), 2)
        transitions.append(
            {
                "t_s": t_s,
                "ready_status": sample.ready_status,
                "ready_reason": sample.ready_reason,
                "taints": list(sample.taints),
                "unschedulable": sample.unschedulable,
            }
        )
        if sample.ready_status != "True" and not seen_not_ready:
            seen_not_ready = True
            t_not_ready = t_s
        if sample.ready_status == "Unknown" and t_unknown is None:
            t_unknown = t_s
        if seen_not_ready and sample.ready_status == "True" and t_ready_return is None:
            t_ready_return = t_s
    return {
        "transitions": transitions,
        "t_not_ready_s": t_not_ready,
        "t_node_unknown_s": t_unknown,
        "t_node_ready_return_s": t_ready_return,
    }


def _safe_health(variant: Variant) -> Health | None:
    try:
        return variant.health(timeout=10)
    except Exception:  # noqa: BLE001 — снимок здоровья не должен ронять шаг
        return None


def _final_master(variant: Variant, prefix: str) -> str:
    try:
        return variant.write_node(prefix, timeout=10).pod
    except Exception:  # noqa: BLE001 — мастер мог не ответить на снимке
        return ""


def _relative(moment: float | None, t0: float) -> float | None:
    if moment is None:
        return None
    return round(max(0.0, moment - t0), 2)


def _event_matches(event: dict[str, Any], pod: str, claims: list[str]) -> bool:
    text = f"{event.get('object_name') or ''} {event.get('message') or ''}"
    return pod in text or any(claim and claim in text for claim in claims)


def _pods_ready(variant: Variant) -> bool:
    try:
        pods = variant.data_pods()
        if len(pods) < variant.spec.pods_expected or not all(pod.ready for pod in pods):
            return False
        if isinstance(variant, SentinelVariant):
            sentinels = variant.sentinel_pods()
            if len(sentinels) < variant.spec.pods_expected:
                return False
            if not all(pod.ready for pod in sentinels):
                return False
    except LabError:
        return False
    return True


def _wait_pods_and_health(variant: Variant, *, timeout_s: float) -> None:
    wait_for(
        lambda: _pods_ready(variant),
        timeout_s=timeout_s,
        interval_s=2.0,
        message=f"{variant.label}: поды не стали Ready",
    )
    _wait_health_ready(
        variant,
        timeout_s=timeout_s,
        message=f"{variant.label}: вариант не здоров после возврата узла",
    )


def _wait_after_node_return(
    kube: Kube,
    variants: list[Variant],
    node: str,
    *,
    coredns: CoreDns,
    replicas: int,
    notes: list[str],
) -> dict[str, Any]:
    """Поднять узел, дождаться его и всех подов, почистить хвосты остановки."""

    started = time.monotonic()
    start_error: str | None = None
    try:
        start_node(node)
    except Exception as exc:  # noqa: BLE001 — узел может уже подниматься сам
        start_error = str(exc)
        notes.append(f"{node}: start_node: {exc}")
    node_ready = False
    try:
        wait_for(
            lambda: kube.node_ready(node),
            timeout_s=NODE_RETURN_TIMEOUT_S,
            interval_s=2.0,
            message=f"узел {node} не вернулся в Ready",
        )
        node_ready = True
    except ScenarioTimeout as exc:
        notes.append(str(exc))
    cleanup = cleanup_after_node_return(kube, node)
    if not cleanup["ok"]:
        notes.append(f"{node}: очистка после возврата не прошла: {cleanup}")
    wait_errors: list[str] = []
    for variant in variants:
        try:
            _wait_pods_and_health(variant, timeout_s=RECOVERY_TIMEOUT_S)
        except (ScenarioTimeout, LabError) as exc:
            wait_errors.append(str(exc))
            notes.append(str(exc))
    nodelocal = NodeLocalDns(kube)
    nodelocal_ready = False
    try:
        if nodelocal.installed():
            nodelocal.wait_ready(timeout_s=NODE_LOCAL_TIMEOUT_S)
            nodelocal_ready = True
        else:
            notes.append("NodeLocal DNSCache не установлен на стенде")
    except Exception as exc:  # noqa: BLE001 — узел мог вернуться с задержкой DaemonSet
        notes.append(f"NodeLocal DNSCache не готов: {exc}")
    coredns_ready = False
    try:
        coredns.wait_replicas(replicas, timeout_s=COREDNS_TIMEOUT_S)
        coredns_ready = True
    except LabError as exc:
        notes.append(f"CoreDNS не готов после возврата {node}: {exc}")
    return {
        "node": node,
        "node_ready": node_ready,
        "t_ready_s": round(time.monotonic() - started, 2),
        "start_error": start_error,
        "cleanup": cleanup,
        "wait_errors": wait_errors,
        "node_local_ready": nodelocal_ready,
        "core_dns_ready": coredns_ready,
    }


def _build_variant_entry(
    variant: Variant,
    *,
    plan_entry: VariantPlan,
    affected: bool,
    node: str,
    t0: float,
    res: WatchResult,
    prefix: str,
    stats_summary: dict[str, Any],
    stats_rate: float,
    stats_resumes: int,
    resumes_before: int,
    loss: Any,
    loss_error: str | None,
    rpo_limit: int,
    health_before: dict[str, Any] | None,
    health_after: dict[str, Any] | None,
    final_master: str,
    sentinel_events: list[dict[str, Any]],
    events: list[dict[str, Any]],
    claims: dict[str, list[str]],
    node_metrics: dict[str, Any],
) -> dict[str, Any]:
    target_state = res.pods.get(plan_entry.target_pod) if affected else None
    t_master_changed = _relative(res.master_changed_at, t0)
    t_write_resumed = _relative(res.write_resumed_at, t0)
    t_quorum_restored = _relative(res.quorum_restored_at, t0)
    t_pod_recreated = _relative(target_state.recreated_at, t0) if target_state else None
    t_pod_running = _relative(target_state.running_at, t0) if target_state else None
    t_pod_ready = _relative(target_state.ready_at, t0) if target_state else None
    try_markers = [event["t_s"] for event in sentinel_events if event["marker"] == "+try-failover"]
    switch_markers = [
        event["t_s"] for event in sentinel_events if event["marker"] == "+switch-master"
    ]
    t_try_failover = min(try_markers) if try_markers else None
    t_switch_master = min(switch_markers) if switch_markers else None
    target_claims = claims.get(plan_entry.target_pod, []) if affected else []
    matched_events: list[dict[str, Any]] = []
    if affected:
        matched_events = [
            event for event in events if _event_matches(event, plan_entry.target_pod, target_claims)
        ]
    multi_attach_delay = matched_events[0]["t_s"] if matched_events else None
    master_after = final_master or res.master_after or res.master_before
    metrics: dict[str, Any] = {
        "node": node,
        "affected": affected,
        "target_pod": plan_entry.target_pod,
        "master_before": res.master_before,
        "master_after": master_after,
        "t_not_ready_s": node_metrics.get("t_not_ready_s"),
        "t_stop_call_end_s": node_metrics.get("t_stop_call_end_s"),
        "t_try_failover_s": t_try_failover,
        "t_switch_master_s": t_switch_master,
        "t_master_changed_s": t_master_changed,
        "t_failover_accepted_s": (
            t_master_changed if isinstance(variant, ClusterVariant) else None
        ),
        "t_pod_recreated_s": t_pod_recreated,
        "t_pod_running_s": t_pod_running,
        "t_pod_ready_s": t_pod_ready,
        "multi_attach_delay_s": multi_attach_delay,
        "t_write_resumed_s": t_write_resumed,
        "t_quorum_restored_s": t_quorum_restored,
        "usable_min": res.usable_min,
        **stats_summary,
        "writer_resumes": stats_resumes - resumes_before,
        "writer_errors_total": sum(stats_summary.get("errors", {}).values()),
    }
    if loss is not None:
        metrics.update(
            {
                "confirmed_max": loss.confirmed_max,
                "present_max": loss.present_max,
                "writes_lost": loss.lost,
                "max_missing_seq": loss.max_missing_seq,
                "loss_window_s": loss_window_s(loss.lost, stats_rate),
                "rpo_limit": rpo_limit,
            }
        )
    else:
        metrics.update(
            {
                "confirmed_max": None,
                "present_max": None,
                "writes_lost": None,
                "max_missing_seq": None,
                "loss_window_s": None,
                "rpo_limit": rpo_limit,
            }
        )
    pods_detail = {
        name: {
            "initial_uid": state.initial_uid,
            "initial_phase": state.initial_phase,
            "initial_ready": state.initial_ready,
            "initial_node": state.initial_node,
            "recreated_s": _relative(state.recreated_at, t0),
            "running_s": _relative(state.running_at, t0),
            "ready_s": _relative(state.ready_at, t0),
            "current_uid": state.current_uid,
            "current_phase": state.current_phase,
            "current_ready": state.current_ready,
            "current_node": state.current_node,
            "current_ip": state.current_ip,
        }
        for name, state in res.pods.items()
    }
    details = {
        "prefix": prefix,
        "affected": affected,
        "target_pod": plan_entry.target_pod,
        "target_node": plan_entry.node,
        "master_before": res.master_before,
        "master_after": master_after,
        "master_changed_at_s": t_master_changed,
        "quorum_down_s": _relative(res.quorum_down_at, t0),
        "quorum_restored_s": t_quorum_restored,
        "usable_min": res.usable_min,
        "write_resumed_s": t_write_resumed,
        "health_before": health_before,
        "health_after": health_after,
        "loss_error": loss_error,
        "pod_states": pods_detail,
        "sentinel_events": sentinel_events,
        "multi_attach_events": matched_events,
        "expected_sentinels": res.expected_sentinels,
        "watch_errors": res.errors,
        "samples": res.samples,
    }
    return {"metrics": metrics, "details": details}


def _health_dict(health: Health | None) -> dict[str, Any] | None:
    return health.__dict__ if health is not None else None


def _recovery_ready(
    variant: Variant,
    watcher: VariantWatcher,
    *,
    affected: bool,
    target_pod: str,
    expected_sentinels: int,
    writer: Writer,
    confirmed_before: int,
    resumes_before: int,
) -> bool:
    try:
        health = variant.health(timeout=5, preferred=watcher.preferred())
    except Exception:  # noqa: BLE001 — мастер или Sentinel может быть недоступен
        return False
    if not health.ready or health.master_agreement is False:
        return False
    if isinstance(variant, SentinelVariant) and not (
        health.ckquorum_ok and (health.ckquorum_usable or 0) >= expected_sentinels
    ):
        return False
    if writer.stats.confirmed <= confirmed_before:
        return False
    if not affected:
        return True
    if watcher.result.master_changed_at is None:
        return False
    state = watcher.result.pods.get(target_pod)
    if state is None:
        return False
    if state.ready_at is None or not state.current_ready:
        return False
    if state.current_phase != "Running":
        return False
    if not state.current_uid or state.current_uid == state.initial_uid:
        return False
    return writer.stats.resumes > resumes_before


def _run_step(
    kube: Kube,
    variants: list[Variant],
    plan: Plan,
    *,
    step: int,
    node: str,
    artifacts_dir: Path,
    coredns: CoreDns,
    replicas: int,
) -> dict[str, Any]:
    notes: list[str] = []
    core_dns_isolation = _coredns_off_node(kube, coredns, node, replicas)
    preconditions = _check_preconditions(
        kube,
        variants,
        plan,
        step=step,
        node=node,
        coredns=coredns,
        replicas=replicas,
    )
    if preconditions["errors"]:
        raise LabError(
            f"шаг {step}: предусловия перед остановкой {node} не выполнены: "
            + "; ".join(preconditions["errors"])
        )

    affected_by_variant = {
        variant.label: plan.variants[variant.label].node == node for variant in variants
    }
    target_by_variant = {
        variant.label: plan.variants[variant.label].target_pod for variant in variants
    }
    prefixes = {
        variant.label: _key_prefix(
            step,
            variant,
            affected=affected_by_variant[variant.label],
            target_pod=target_by_variant[variant.label],
        )
        for variant in variants
    }
    factories: dict[str, RedisFactory] = {}
    writers: dict[str, Writer] = {}
    writer_threads: dict[str, threading.Thread] = {}
    watchers: dict[str, VariantWatcher] = {}
    writer_baselines: dict[str, tuple[int, int]] = {}
    health_before: dict[str, Health | None] = {}
    master_before: dict[str, str] = {}
    claims: dict[str, list[str]] = {}
    tracked_pods: dict[str, list[Pod]] = {}
    sentinel_counts: dict[str, int] = {}
    pods_before: dict[str, list[Pod]] = {}
    watchers_started = False
    stop_done = False
    node_return: dict[str, Any] | None = None
    stop_result: dict[str, Any] | None = None
    node_watch: NodeWatch | None = None
    t0 = time.monotonic()
    t0_wall = datetime.now(UTC)

    try:
        for variant in variants:
            label = variant.label
            prefix = prefixes[label]
            factory = RedisFactory(
                variant,
                key_prefix=prefix,
                lookup_timeout=5.0,
            )
            writer = Writer(
                factory,
                threads=WRITER_THREADS,
                payload_bytes=PAYLOAD_BYTES,
                wait_replicas=variant.wait_replicas(),
                key_prefix=prefix,
            )
            factories[label] = factory
            writers[label] = writer
            thread = threading.Thread(
                target=lambda item=writer: item.run(7200),
                name=f"node-writer-{label}",
                daemon=True,
            )
            writer_threads[label] = thread
            thread.start()
        for variant in variants:
            label = variant.label
            wait_for(
                lambda item=writers[label]: item.stats.sent > 0,
                timeout_s=120.0,
                interval_s=0.5,
                message=f"{label}: writer не начал писать",
            )
        time.sleep(STABILIZE_S)
        for variant in variants:
            label = variant.label
            pods_before[label] = variant.data_pods()
            sentinels = variant.sentinel_pods() if isinstance(variant, SentinelVariant) else []
            sentinel_counts[label] = len(sentinels)
            unique: dict[str, Pod] = {}
            for pod in [*pods_before[label], *sentinels]:
                unique[pod.name] = pod
            tracked_pods[label] = list(unique.values())
            health_before[label] = _safe_health(variant)
            master_before[label] = variant.write_node(prefixes[label], timeout=10).pod
            if affected_by_variant[label]:
                target_pod = target_by_variant[label]
                claims[target_pod] = _pod_claims(kube, variant, target_pod)
            writer_baselines[label] = (
                writers[label].stats.confirmed,
                writers[label].stats.resumes,
            )
            watchers[label] = VariantWatcher(
                variant,
                prefix=prefixes[label],
                writer=writers[label],
                resumes_before=writers[label].stats.resumes,
                tracked_pods=tracked_pods[label],
                master_before=master_before[label],
                expected_sentinels=sentinel_counts[label],
                stopped_node=node,
                t0=0.0,
            )

        node_watch = NodeWatch(kube, node)
        node_watch.start()

        def on_start() -> None:
            nonlocal t0, t0_wall, watchers_started
            t0 = time.monotonic()
            t0_wall = datetime.now(UTC)
            for watcher in watchers.values():
                watcher.t0 = t0
                watcher.start()
            watchers_started = True

        stop_result = stop_node(node, on_start=on_start)
        if not stop_result.get("called"):
            raise LabError(
                f"шаг {step}: узел {node} уже в статусе {stop_result.get('status_before')}, "
                "остановка не выполнялась"
            )
        stop_done = True
        node_metrics: dict[str, Any] = {
            "t_stop_call_end_s": round(max(0.0, stop_result["finished"] - t0), 2)
        }
        for variant in variants:
            label = variant.label
            confirmed_before, resumes_before = writer_baselines[label]
            wait_for(
                lambda variant=variant, label=label, confirmed_before=confirmed_before, resumes_before=resumes_before: (
                    _recovery_ready(
                        variant,
                        watchers[label],
                        affected=affected_by_variant[label],
                        target_pod=target_by_variant[label],
                        expected_sentinels=sentinel_counts[label],
                        writer=writers[label],
                        confirmed_before=confirmed_before,
                        resumes_before=resumes_before,
                    )
                ),
                timeout_s=RECOVERY_TIMEOUT_S,
                interval_s=2.0,
                message=(f"шаг {step}, {label}: вариант не восстановился после остановки {node}"),
            )
        for writer in writers.values():
            writer.stop()
        for thread in writer_threads.values():
            thread.join(timeout=60)
        for watcher in watchers.values():
            watcher.stop()
        watchers_started = False

        health_after: dict[str, Health | None] = {}
        final_masters: dict[str, str] = {}
        stats_summaries: dict[str, dict[str, Any]] = {}
        stats_rates: dict[str, float] = {}
        stats_resumes: dict[str, int] = {}
        tokens: dict[str, str] = {}
        events: list[dict[str, Any]] = []
        events_error: str | None = None
        losses: dict[str, Any] = {}
        loss_errors: dict[str, str | None] = {}
        limits: dict[str, int] = {}
        for variant in variants:
            label = variant.label
            health_after[label] = _safe_health(variant)
            final_masters[label] = _final_master(variant, prefixes[label])
            stats = writers[label].stats
            stats_summaries[label] = stats.summary()
            stats_rates[label] = stats.rate_per_s
            stats_resumes[label] = stats.resumes
            limits[label] = max(1, int(stats.rate_per_s * RPO_WINDOW_S))
            if isinstance(variant, SentinelVariant):
                tokens[label] = _sentinel_events(variant, t0_wall)
        events, events_error = _multi_attach_events(kube, t0_wall)
        if events_error:
            notes.append(f"события Multi-Attach не прочитаны: {events_error}")
        for variant in variants:
            label = variant.label
            try:
                present = read_present(
                    kube,
                    variant.read_nodes(),
                    prefix=prefixes[label],
                )
                losses[label] = measure(writers[label].stats.confirmed, present)
                loss_errors[label] = None
            except Exception as exc:  # noqa: BLE001 — снимок RPO не должен прятать отказ
                losses[label] = None
                loss_errors[label] = str(exc)

        node_return = _wait_after_node_return(
            kube,
            variants,
            node,
            coredns=coredns,
            replicas=replicas,
            notes=notes,
        )
        if node_watch is not None:
            node_watch.stop()
            timeline = _node_timeline(node_watch, t0)
        else:
            timeline = _node_timeline(NodeWatch(kube, node), t0)
        node_metrics["t_not_ready_s"] = timeline["t_not_ready_s"]
        node_metrics["t_node_unknown_s"] = timeline["t_node_unknown_s"]
        node_metrics["t_node_ready_return_s"] = timeline["t_node_ready_return_s"]

        entries: dict[str, Any] = {}
        for variant in variants:
            label = variant.label
            entries[label] = _build_variant_entry(
                variant,
                plan_entry=plan.variants[label],
                affected=affected_by_variant[label],
                node=node,
                t0=t0,
                res=watchers[label].result,
                prefix=prefixes[label],
                stats_summary=stats_summaries[label],
                stats_rate=stats_rates[label],
                stats_resumes=stats_resumes[label],
                resumes_before=writer_baselines[label][1],
                loss=losses[label],
                loss_error=loss_errors[label],
                rpo_limit=limits[label],
                health_before=_health_dict(health_before[label]),
                health_after=_health_dict(health_after[label]),
                final_master=final_masters[label],
                sentinel_events=tokens.get(label, []),
                events=events,
                claims=claims,
                node_metrics=node_metrics,
            )
        payload = {
            "step": step,
            "zone": plan.zone,
            "node": node,
            "preconditions": preconditions,
            "core_dns_isolation": core_dns_isolation,
            "stop": {
                "instance_id": stop_result.get("instance_id"),
                "status_before": stop_result.get("status_before"),
                "called": stop_result.get("called"),
                "duration_s": stop_result.get("duration_s"),
                "t0_wall": t0_wall.isoformat(),
            },
            "node_timeline": timeline,
            "node_return": node_return,
            "variants": entries,
            "notes": notes,
        }
        artifact = dump_artifact(artifacts_dir, f"node-failure-step-{step}", payload)
        return {
            "step": step,
            "node": node,
            "zone": plan.zone,
            "artifact": artifact,
            "payload": payload,
            "entries": entries,
            "node_return": node_return,
            "notes": notes,
        }
    finally:
        for writer in writers.values():
            writer.stop()
        for thread in writer_threads.values():
            if thread.is_alive():
                thread.join(timeout=60)
        if watchers_started:
            for watcher in watchers.values():
                if watcher._thread.ident is not None:
                    watcher.stop()
        if stop_done and node_return is None:
            try:
                node_return = _wait_after_node_return(
                    kube,
                    variants,
                    node,
                    coredns=coredns,
                    replicas=replicas,
                    notes=notes,
                )
            except Exception as exc:  # noqa: BLE001 — не маскировать исходную ошибку
                notes.append(f"{node}: возврат узла после ошибки: {exc}")
        if node_watch is not None and node_watch._thread.ident is not None:
            node_watch.stop()


def _post_return_errors(variant: Variant) -> list[str]:
    errors: list[str] = []
    health = _safe_health(variant)
    if health is None:
        return ["здоровье недоступно после возврата узла"]
    if not health.ready:
        errors.append(f"не здоров после возврата узла: {health}")
    if isinstance(variant, SentinelVariant):
        expected = len(variant.sentinel_pods())
        if not health.ckquorum_ok or (health.ckquorum_usable or 0) < expected:
            errors.append(
                f"ckquorum {health.ckquorum_ok!r}/"
                f"{health.ckquorum_usable}, ожидалось OK {expected} usable"
            )
        errors.extend(_sentinel_ip_errors(variant))
    elif (
        health.cluster_state != "ok"
        or health.slots_assigned != 16384
        or health.slots_fail != 0
        or health.master_agreement is False
    ):
        errors.append(f"кластер не в норме после возврата узла: {health}")
    if not _pods_ready(variant):
        errors.append("не все поды варианта Ready после возврата узла")
    return errors


def test_node_failure(
    kube: Kube,
    report: Report,
    artifacts_dir: Path,
    copies: tuple[str | None, ...],
) -> None:
    try:
        assert_destructive_allowed("node_failure")
    except StandError as exc:
        pytest.skip(str(exc))

    variants = _installed_variants(kube, copies)
    if not variants:
        pytest.skip("в namespace нет подов вариантов: node_failure нечего проверять")
    zones = kube.node_zones()
    if not zones:
        pytest.skip("не удалось получить список узлов стенда")

    plan = _choose_plan(kube, variants)
    coredns = CoreDns(kube)
    autoscaler_replicas = coredns.autoscaler_replicas()
    replicas = coredns.replicas()
    notes: list[str] = []
    steps: list[dict[str, Any]] = []
    post_errors: dict[str, list[str]] = {}
    try:
        if autoscaler_replicas:
            coredns.set_autoscaler_replicas(0)
            coredns.wait_autoscaler_stopped()
        replicas = coredns.replicas()
        coredns.wait_replicas(replicas, timeout_s=COREDNS_TIMEOUT_S)
        for variant in variants:
            planned = plan.variants[variant.label]
            if isinstance(variant, SentinelVariant):
                _ensure_sentinel_master(variant, planned.target_pod)
            else:
                _ensure_operator_orientation(variant, planned.desired_masters)
        for index, node in enumerate(plan.nodes, start=1):
            steps.append(
                _run_step(
                    kube,
                    variants,
                    plan,
                    step=index,
                    node=node,
                    artifacts_dir=artifacts_dir,
                    coredns=coredns,
                    replicas=replicas,
                )
            )
        post_errors = {variant.label: _post_return_errors(variant) for variant in variants}
    finally:
        if autoscaler_replicas:
            try:
                coredns.set_autoscaler_replicas(autoscaler_replicas)
            except Exception as exc:  # noqa: BLE001 — не маскировать исходную ошибку
                notes.append(f"не удалось вернуть kube-dns-autoscaler: {exc}")

    artifact_names = [step["artifact"] for step in steps]
    failed: list[str] = []
    metric_keys = (
        "errors",
        "master_before",
        "master_after",
        "t_not_ready_s",
        "t_stop_call_end_s",
        "t_try_failover_s",
        "t_switch_master_s",
        "t_failover_accepted_s",
        "t_master_changed_s",
        "t_pod_recreated_s",
        "t_pod_running_s",
        "t_pod_ready_s",
        "multi_attach_delay_s",
        "t_write_resumed_s",
        "t_quorum_restored_s",
        "usable_min",
        "writer_resumes",
        "writes_sent",
        "writes_confirmed",
        "write_rate_per_s",
        "writer_errors_total",
        "confirmed_max",
        "present_max",
        "writes_lost",
        "max_missing_seq",
        "loss_window_s",
        "rpo_limit",
    )
    for variant in variants:
        label = variant.label
        affected_steps = [
            step for step in steps if step["payload"]["variants"][label]["details"]["affected"]
        ]
        note_parts: list[str] = [*notes]
        for step in steps:
            for note in step["notes"]:
                note_parts.append(f"шаг {step['step']}: {note}")
        if len(affected_steps) != 1:
            invariants = {"affected_once": False}
            report.record(
                label,
                "node_failure",
                ScenarioResult(
                    status="fail",
                    metrics={"nodes": len(plan.nodes), "affected_steps": len(affected_steps)},
                    invariants=invariants,
                    artifacts=artifact_names,
                    notes=(f"вариант задет в {len(affected_steps)} шагах, ожидался один"),
                ),
            )
            failed.append(f"{label}: вариант задет в {len(affected_steps)} шагах")
            continue
        chosen = affected_steps[0]
        step_no = chosen["step"]
        node = chosen["node"]
        entry = chosen["entries"][label]
        metrics = entry["metrics"]
        details = entry["details"]
        target_pod = str(details.get("target_pod") or "")
        state = (details.get("pod_states") or {}).get(target_pod, {})
        health_after = details.get("health_after") or {}
        pod_ready = bool(
            state.get("recreated_s") is not None
            and state.get("ready_s") is not None
            and state.get("current_ready")
            and state.get("current_uid")
            and state.get("current_uid") != state.get("initial_uid")
            and state.get("current_node") != node
        )
        master_changed = details.get("master_changed_at_s") is not None
        write_resumed = bool(
            metrics.get("t_write_resumed_s") is not None or (metrics.get("writer_resumes") or 0) > 0
        )
        health_ok = bool(health_after.get("ready"))
        no_split_brain = health_after.get("master_agreement") is not False
        rpo_ok = bool(
            metrics.get("writes_lost") is not None
            and metrics.get("rpo_limit") is not None
            and metrics["writes_lost"] <= metrics["rpo_limit"]
        )
        invariants: dict[str, bool] = {
            "master_changed": master_changed,
            "write_resumed": write_resumed,
            "health_ok": health_ok,
            "no_split_brain": no_split_brain,
            "pod_ready": pod_ready,
            "rpo_ok": rpo_ok,
        }
        if isinstance(variant, SentinelVariant):
            expected_sentinels = int(details.get("expected_sentinels") or 0)
            quorum_restored = bool(
                health_after.get("ready")
                and health_after.get("ckquorum_ok")
                and (health_after.get("ckquorum_usable") or 0) >= expected_sentinels
            )
            invariants["quorum_restored"] = quorum_restored
            if details.get("quorum_down_s") is None:
                note_parts.append(
                    f"шаг {step_no}: {label}: кворум Sentinel не терялся "
                    f"(usable_min={metrics.get('usable_min')})"
                )
        else:
            slots_ok = bool(
                health_after.get("cluster_state") == "ok"
                and health_after.get("slots_assigned") == 16384
                and health_after.get("slots_fail") == 0
                and health_after.get("master_agreement") is not False
            )
            invariants["slots_ok"] = slots_ok
        errors_after = post_errors.get(label, [])
        invariants["post_return_ok"] = not errors_after
        if errors_after:
            note_parts.append("после возврата узла: " + "; ".join(errors_after))
        report_metrics: dict[str, Any] = {
            "step": step_no,
            "node": node,
            "zone": chosen["zone"],
        }
        for key in metric_keys:
            report_metrics[key] = metrics.get(key)
        status = "pass" if all(invariants.values()) else "fail"
        report.record(
            label,
            "node_failure",
            ScenarioResult(
                status=status,
                metrics=report_metrics,
                invariants=invariants,
                artifacts=artifact_names,
                notes="; ".join(dict.fromkeys(part for part in note_parts if part)) or None,
            ),
        )
        if not all(invariants.values()):
            failed.append(f"{label}: {invariants}")

    assert not failed, "; ".join(failed)
