"""Сетевой разрыв и деградация между зонами при живых узлах.

Сценарий destructive: поды, Sentinel, kubelet и диски `yc-network-ssd`
остаются живы, а Chaos Mesh (`NetworkChaos`) режет или замедляет трафик
между подами варианта и пробами в разных зонах. Поэтому он проверяет другой
класс отказа, чем остановка ВМ узла:

- **partition** — DROP в обе стороны между одной зоной и остальными на
  `E2E_NETWORK_OUTAGE_S` секунд (по умолчанию 60, диапазон из issue #152 —
  60–120 с);
- **degradation** — `tc netem` с задержкой и потерями (по умолчанию 150 мс и
  10 %) на то же окно.

Клиент и проба живут внутри pod network: writer через `kubectl port-forward`
идёт мимо правил пода и не увидел бы разрыв. На каждую зону поднимается под с
`redis-cli`, в нём крутится shell-writer, а снимки состояния снимаются через
`kubectl exec` в поды данных, Sentinel и пробы. Снятие правил — в `finally`,
как `uncordon` в `test_drain`; CR удаляется до остановки writer и уборки проб.

Ограничения методики: `NetworkChaos` действует в network namespace подов и
целится только в поды варианта и проб, поэтому не затрагивает I/O сетевого
диска `yc-network-ssd` и связь kubelet→API. CoreDNS живёт в `kube-system` вне
namespace-scoped Chaos Mesh стенда, поэтому мёртвые DNS-endpoints здесь не
моделируются — это отдельный сценарий DNS-матрицы.
"""

from __future__ import annotations

import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from lab.chaos import (
    MODES,
    PARTITION,
    ChaosMesh,
    network_chaos_manifest,
    write_manifest,
)
from lab.models import Health, LabError
from lab.partition import (
    Attempt,
    NetworkSnapshot,
    PodWriter,
    analyze_snapshots,
    choose_isolated_zone,
    collect_snapshot,
    first_confirmed_after,
    local_first,
    master_change_time,
    measure_partition_loss,
    parse_writer_log,
    partition_key_prefix,
    partition_run_prefix,
    read_present_by_zone,
    replication_restored,
    seeds_from_pods,
    sentinel_auth_tokens,
    summarize_snapshot,
    summarize_writer_attempts,
    writer_script,
    zone_pods,
)
from lab.perf import ensure_bench_pods, remove_bench_pods
from lab.report import Report, ScenarioResult
from lab.rpo import loss_window_s
from lab.stand import StandError, assert_destructive_allowed
from variants.base import Variant

from .helpers import ScenarioTimeout, dump_artifact, env_float, env_int, wait_for

pytestmark = [pytest.mark.cluster, pytest.mark.destructive]

OUTAGE_S = env_float("E2E_NETWORK_OUTAGE_S", 60.0)
SAMPLE_INTERVAL_S = env_float("E2E_NETWORK_SAMPLE_INTERVAL_S", 5.0)
STABILIZE_S = env_float("E2E_NETWORK_STABILIZE_S", 5.0)
INJECT_TIMEOUT_S = env_float("E2E_NETWORK_INJECT_TIMEOUT_S", 90.0)
DELETE_TIMEOUT_S = env_float("E2E_NETWORK_DELETE_TIMEOUT_S", 120.0)
RECOVERY_TIMEOUT_S = env_float("E2E_NETWORK_RECOVERY_TIMEOUT_S", 300.0)
RECOVERY_POLL_S = env_float("E2E_NETWORK_RECOVERY_POLL_S", 2.0)
RECOVERY_SETTLE_S = env_float("E2E_NETWORK_RECOVERY_SETTLE_S", 3.0)
WRITER_WAIT_S = env_float("E2E_NETWORK_WRITER_WAIT_S", 90.0)
WRITER_INTERVAL_S = env_float("E2E_NETWORK_WRITE_INTERVAL_S", 0.2)
WAIT_REPLICAS = env_int("E2E_NETWORK_WAIT_REPLICAS", 1)
WAIT_TIMEOUT_MS = env_int("E2E_NETWORK_WAIT_TIMEOUT_MS", 1000)
RPO_WINDOW_S = env_float("E2E_NETWORK_RPO_WINDOW_S", 1.0)
DELAY_MS = env_int("E2E_NETWORK_DELAY_MS", 150)
JITTER_MS = env_int("E2E_NETWORK_JITTER_MS", 50)
LOSS_PERCENT = env_int("E2E_NETWORK_LOSS_PERCENT", 10)
# CR живёт дольше окна отказа: если снятие в finally задержится, правила
# снимутся по duration, а не оставят стенд отрезанным.
CHAOS_MARGIN_S = 120.0


def _health(variant: Variant) -> Health | None:
    try:
        return variant.health()
    except Exception:  # noqa: BLE001 — во время отказа мастер может не отвечать
        return None


def _healthy(variant: Variant) -> bool:
    health = _health(variant)
    return bool(health and health.ready)


def _pod_clocks(kube: Any, probe_pods: dict[str, str]) -> dict[str, float | None]:
    """Часы каждой пробы: сравнение меток writer и границы отказа без хоста."""

    def one(item: tuple[str, str]) -> tuple[str, float | None]:
        zone, pod = item
        try:
            output = kube.exec(pod, ["sh", "-c", "date +%s.%N"], timeout=10)
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            return zone, float(lines[-1]) if lines else None
        except Exception:  # noqa: BLE001 — проба может быть недоступна
            return zone, None

    if not probe_pods:
        return {}
    with ThreadPoolExecutor(max_workers=len(probe_pods)) as pool:
        return dict(pool.map(one, sorted(probe_pods.items())))


def _refs(clocks: dict[str, float | None], fallback: float) -> dict[str, float]:
    return {
        zone: value if value is not None else fallback
        for zone, value in clocks.items()
    }


def _read_attempts(
    kube: Any, probe_pods: dict[str, str], logs: dict[str, str] | None = None
) -> dict[str, list[Attempt]]:
    """Снять логи writer со всех проб; ошибка одной зоны не роняет остальные."""

    def one(zone: str) -> tuple[str, list[Attempt]]:
        if logs is not None:
            return zone, parse_writer_log(logs.get(zone, ""))
        pod = probe_pods.get(zone, "")
        try:
            log = writer_log(kube, pod)
        except Exception:  # noqa: BLE001
            log = ""
        return zone, parse_writer_log(log)

    zones = sorted(probe_pods)
    if not zones:
        return {}
    with ThreadPoolExecutor(max_workers=len(zones)) as pool:
        return dict(pool.map(one, zones))


def writer_log(kube: Any, pod: str) -> str:
    """Прочитать накопленный лог writer в поде-пробе."""

    return kube.exec(
        pod,
        ["sh", "-c", "cat /tmp/e2e-network-partition.log 2>/dev/null || true"],
        timeout=15,
    )


def _resource_name(raw: str) -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
    return name[:200].rstrip("-") or "network-chaos"


def _zone_refs_for_attempts(
    attempts_by_zone: dict[str, list[Attempt]],
    refs: dict[str, float],
) -> dict[str, float]:
    """Для каждой зоны — первая подтверждённая запись после её опорной метки."""

    result: dict[str, float] = {}
    for zone, attempts in attempts_by_zone.items():
        ref = refs.get(zone)
        if ref is None:
            continue
        first = first_confirmed_after(attempts, timestamp=ref)
        if zone in first:
            result[zone] = max(0.0, first[zone] - ref)
    return result


def _round(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


def _writers_for_zones(
    variant: Variant,
    probe_pods: dict[str, str],
    zones: dict[str, str],
    *,
    run_id: str,
    network_mode: str,
) -> dict[str, PodWriter]:
    spec = variant.spec
    data_pods = variant.data_pods()
    sentinel_pods = (
        variant.sentinel_pods()
        if spec.kind == "sentinel" and hasattr(variant, "sentinel_pods")
        else []
    )
    data_seeds = seeds_from_pods(data_pods, zones, spec.data_port)
    sentinel_seeds = seeds_from_pods(sentinel_pods, zones, spec.sentinel_port)
    auth = sentinel_auth_tokens(variant)
    writers: dict[str, PodWriter] = {}
    for zone in sorted(probe_pods):
        prefix = partition_key_prefix(variant.spec.copy, run_id, zone, network_mode)
        if spec.kind == "sentinel":
            script = writer_script(
                kind="sentinel",
                zone=zone,
                key_prefix=prefix,
                sentinel_seeds=local_first(sentinel_seeds, zone),
                master_group=str(spec.master_group),
                sentinel_auth_tokens=auth,
                wait_replicas=WAIT_REPLICAS,
                wait_timeout_ms=WAIT_TIMEOUT_MS,
                write_interval_s=WRITER_INTERVAL_S,
            )
        else:
            script = writer_script(
                kind="cluster",
                zone=zone,
                key_prefix=prefix,
                data_seeds=local_first(data_seeds, zone),
                wait_replicas=WAIT_REPLICAS,
                wait_timeout_ms=WAIT_TIMEOUT_MS,
                write_interval_s=WRITER_INTERVAL_S,
            )
        writers[zone] = PodWriter(
            variant.kube,
            pod=probe_pods[zone],
            zone=zone,
            script=script,
        )
    return writers


def _check_writer_confirmed(
    kube: Any,
    probe_pods: dict[str, str],
    writers: dict[str, PodWriter],
) -> bool:
    attempts = _read_attempts(kube, probe_pods)
    return all(
        any(item.confirmed for item in attempts.get(zone, []))
        for zone in writers
    )


def _summary_artifact(summary: dict[str, Any]) -> dict[str, Any]:
    result = {
        key: value
        for key, value in summary.items()
        if key != "confirmed_by_zone"
    }
    result["confirmed_by_zone"] = {
        zone: sorted(seqs)
        for zone, seqs in summary.get("confirmed_by_zone", {}).items()
    }
    return result


@pytest.mark.parametrize("network_mode", MODES)
def test_network_partition(
    installed: Variant,
    report: Report,
    artifacts_dir: Path,
    run_id: str,
    network_mode: str,
) -> None:
    variant = installed
    try:
        assert_destructive_allowed("network_partition")
    except StandError as exc:
        pytest.skip(str(exc))
    if variant.spec.copy:
        pytest.skip(
            "Chaos Mesh настроен namespace-scoped на redis-valkey-lab: "
            "копия в отдельном namespace сценарием не изолируется"
        )

    zones = variant.kube.node_zones()
    if not zones:
        pytest.skip("не удалось получить список узлов стенда")
    placement = variant.placement()
    missing_zones = [item.pod for item in placement if not item.zone]
    if missing_zones:
        pytest.fail("не определена зона у подов: " + ", ".join(missing_zones))
    if variant.spec.kind == "sentinel":
        placement_errors = variant.placement_errors()
        if placement_errors:
            pytest.fail("раскладка не годится для сетевого отказа: " + "; ".join(placement_errors))

    chaos = ChaosMesh(variant.kube, namespace=variant.namespace)
    try:
        chaos.require_installed()
    except LabError as exc:
        pytest.skip(str(exc))

    if not _healthy(variant):
        pytest.fail("вариант не здоров до сетевого отказа: " + str(_health(variant)))

    isolated_zone = choose_isolated_zone(
        variant,
        zones,
        requested=(os.environ.get("E2E_NETWORK_ZONE") or None),
    )
    run_prefix = partition_run_prefix(variant.spec.copy, run_id)
    probe_prefix = f"e2e-netprobe-{variant.label}-{network_mode}"
    probe_pods: dict[str, str] = {}
    writers: dict[str, PodWriter] = {}
    logs_by_zone: dict[str, str] = {}
    snapshots: list[NetworkSnapshot] = []
    notes: list[str] = []
    baseline_snapshot: NetworkSnapshot | None = None
    health_before: Health | None = None
    final_health: Health | None = None
    chaos_name = _resource_name(f"network-{variant.label}-{network_mode}-{run_id}")
    manifest: dict[str, Any] = {}
    source_pods: list[str] = []
    target_pods: list[str] = []
    fault_started: float | None = None
    injected_at: float | None = None
    outage_refs: dict[str, float] = {}
    recovery_started: float | None = None
    recovery_refs: dict[str, float] = {}
    deletion_elapsed: float | None = None
    injected_elapsed: float | None = None
    t_health_restored: float | None = None
    t_replication_restored: float | None = None
    t_write_loop: float | None = None
    zone_list: list[str] = []

    try:
        probe_pods = ensure_bench_pods(
            variant.kube,
            artifacts_dir,
            zones,
            prefix=probe_prefix,
        )
        zone_list = sorted(probe_pods)
        source_pods, target_pods = zone_pods(
            variant,
            zones,
            probe_pods,
            isolated_zone=isolated_zone,
        )
        writers = _writers_for_zones(
            variant,
            probe_pods,
            zones,
            run_id=run_id,
            network_mode=network_mode,
        )
        for writer in writers.values():
            writer.start()
        for writer in writers.values():
            writer.wait_started(timeout_s=30.0)
        try:
            wait_for(
                lambda: _check_writer_confirmed(variant.kube, probe_pods, writers),
                timeout_s=WRITER_WAIT_S,
                interval_s=1.0,
                message="writer не подтвердил первую запись во всех зонах",
            )
        except ScenarioTimeout as exc:
            notes.append(str(exc))
        time.sleep(STABILIZE_S)
        baseline_snapshot = collect_snapshot(
            variant, zones, probe_pods, phase="baseline"
        )
        snapshots.append(baseline_snapshot)
        health_before = _health(variant)

        manifest = network_chaos_manifest(
            variant.namespace,
            name=chaos_name,
            mode=network_mode,
            source_pods=source_pods,
            target_pods=target_pods,
            duration_s=OUTAGE_S + CHAOS_MARGIN_S,
            delay_ms=DELAY_MS,
            jitter_ms=JITTER_MS,
            loss_percent=LOSS_PERCENT,
        )
        manifest_path = write_manifest(
            artifacts_dir / f"{variant.label}-{network_mode}-networkchaos.yaml",
            manifest,
        )

        fault_started = time.time()
        chaos.create(manifest_path)
        try:
            injected_elapsed = chaos.wait_injected(chaos_name, timeout_s=INJECT_TIMEOUT_S)
            injected_at = time.time()
            outage_refs = _refs(
                _pod_clocks(variant.kube, probe_pods),
                injected_at,
            )
            snapshots.append(
                collect_snapshot(variant, zones, probe_pods, phase="outage")
            )
            outage_end = injected_at + OUTAGE_S
            while True:
                remaining = outage_end - time.time()
                if remaining <= 0:
                    break
                time.sleep(min(SAMPLE_INTERVAL_S, remaining))
                snapshots.append(
                    collect_snapshot(variant, zones, probe_pods, phase="outage")
                )
        finally:
            deletion_started = time.time()
            chaos.delete(chaos_name, timeout_s=DELETE_TIMEOUT_S)
            recovery_started = time.time()
            deletion_elapsed = recovery_started - deletion_started
            recovery_refs = _refs(
                _pod_clocks(variant.kube, probe_pods),
                recovery_started,
            )

        deadline = recovery_started + RECOVERY_TIMEOUT_S
        while True:
            snapshot = collect_snapshot(
                variant, zones, probe_pods, phase="recovery"
            )
            snapshots.append(snapshot)
            summary = summarize_snapshot(snapshot)
            if (
                t_health_restored is None
                and _healthy(variant)
            ):
                t_health_restored = max(0.0, time.time() - recovery_started)
            if (
                t_replication_restored is None
                and replication_restored(
                    summary,
                    kind=variant.spec.kind,
                    expected_pods=variant.spec.pods_expected,
                )
            ):
                t_replication_restored = max(0.0, snapshot.ts - recovery_started)
            if t_write_loop is None:
                live_attempts = _read_attempts(variant.kube, probe_pods)
                elapsed = _zone_refs_for_attempts(live_attempts, recovery_refs)
                if writers and all(zone in elapsed for zone in writers):
                    t_write_loop = max(elapsed.values())
            if (
                t_health_restored is not None
                and t_replication_restored is not None
                and t_write_loop is not None
            ):
                break
            if time.time() >= deadline:
                notes.append(
                    f"восстановление не завершилось за {RECOVERY_TIMEOUT_S:.0f} с: "
                    f"health={t_health_restored}, replication={t_replication_restored}, "
                    f"write={t_write_loop}"
                )
                break
            time.sleep(min(RECOVERY_POLL_S, max(0.0, deadline - time.time())))

        if RECOVERY_SETTLE_S > 0:
            time.sleep(RECOVERY_SETTLE_S)
            snapshots.append(
                collect_snapshot(variant, zones, probe_pods, phase="recovery")
            )
        final_health = _health(variant)
    finally:
        for writer in writers.values():
            with suppress(Exception):
                logs_by_zone[writer.zone] = writer.stop_and_read()
        for zone, writer in writers.items():
            logs_by_zone.setdefault(zone, "")
        if probe_pods:
            remove_bench_pods(variant.kube, probe_pods)
        else:
            with suppress(Exception):
                variant.kube.run(
                    variant.kube.base()
                    + [
                        "delete",
                        "pod",
                        "-l",
                        (
                            f"app.kubernetes.io/name=redis-benchmark,"
                            f"app.kubernetes.io/instance={probe_prefix}"
                        ),
                        "--ignore-not-found",
                        "--wait=false",
                    ],
                    timeout=120,
                )
        with suppress(Exception):
            chaos.delete(chaos_name, timeout_s=DELETE_TIMEOUT_S)

    attempts_by_zone = {
        zone: parse_writer_log(logs_by_zone.get(zone, ""))
        for zone in sorted(probe_pods)
    }
    all_attempts = [item for items in attempts_by_zone.values() for item in items]
    writer_summary = summarize_writer_attempts(all_attempts)
    recovery_elapsed = _zone_refs_for_attempts(attempts_by_zone, recovery_refs)
    t_write_recovered = (
        max(recovery_elapsed.values())
        if writers and all(zone in recovery_elapsed for zone in writers)
        else None
    )
    if t_write_recovered is None and t_write_loop is not None:
        t_write_recovered = t_write_loop

    outage_elapsed = _zone_refs_for_attempts(attempts_by_zone, outage_refs)
    isolated_write = recovery_elapsed.get(isolated_zone)

    final_snapshot = snapshots[-1] if snapshots else None
    final_summary = summarize_snapshot(final_snapshot) if final_snapshot else {}
    baseline_summary = summarize_snapshot(baseline_snapshot) if baseline_snapshot else {}
    analysis = analyze_snapshots(snapshots)
    change_ts = master_change_time(
        snapshots,
        baseline=baseline_snapshot,
        since=injected_at if injected_at is not None else fault_started,
    )
    change_ref = injected_at if injected_at is not None else fault_started
    t_master_changed = (
        max(0.0, change_ts - change_ref)
        if change_ts is not None and change_ref is not None
        else None
    )

    try:
        present = read_present_by_zone(
            variant.kube,
            variant.read_nodes(),
            run_prefix=run_prefix,
            zones=zone_list,
            mode=network_mode,
        )
    except Exception as exc:  # noqa: BLE001 — unhealthy вариант не должен скрыть отчёт
        notes.append(f"не удалось прочитать оставшиеся ключи: {exc}")
        present = {zone: set() for zone in zone_list}
    loss = measure_partition_loss(
        writer_summary.get("confirmed_by_zone", {}),
        present,
    )
    rate = float(writer_summary.get("write_rate_per_s") or 0.0)
    rpo_limit = max(1, int(rate * RPO_WINDOW_S))

    health_ready = bool(final_health and final_health.ready)
    all_zones_write = t_write_recovered is not None
    replication_ok = replication_restored(
        final_summary,
        kind=variant.spec.kind,
        expected_pods=variant.spec.pods_expected,
    )
    no_split_brain = (
        final_summary.get("split_brain") is False
        and (final_health is None or final_health.master_agreement is not False)
    )
    rpo_ok = loss.within(rpo_limit)

    invariants: dict[str, bool] = {
        "health_ok": health_ready,
        "write_resumed": all_zones_write,
        "replication_restored": replication_ok,
        "no_split_brain": no_split_brain,
        "rpo_ok": rpo_ok,
    }
    if variant.spec.kind == "sentinel":
        expected_quorum = variant.spec.quorum
        invariants["quorum_restored"] = bool(
            final_health
            and final_health.quorum is not None
            and final_health.quorum >= expected_quorum
        )
    else:
        invariants["slots_ok"] = bool(
            final_health
            and final_health.slots_assigned == 16384
            and final_health.slots_fail == 0
        )

    error_kinds = "; ".join(
        f"{kind}={count}" for kind, count in sorted(writer_summary["errors"].items())
    )
    baseline_masters = set(baseline_summary.get("masters") or [])
    master_zones = {
        item.zone for item in placement if item.pod in baseline_masters
    }
    metrics: dict[str, Any] = {
        "isolated_zone": isolated_zone,
        "isolated_zone_is_master": isolated_zone in master_zones,
        "writes_confirmed": writer_summary["writes_confirmed"],
        "writes_set_ok": writer_summary["writes_set_ok"],
        "write_rate_per_s": writer_summary["write_rate_per_s"],
        "gets_mismatch": writer_summary["gets_mismatch"],
        "write_errors_total": sum(writer_summary["errors"].values()),
        "write_errors_kinds": error_kinds or "-",
        "t_master_changed_s": _round(t_master_changed),
        "t_first_write_after_fault_s": _round(
            min(outage_elapsed.values()) if outage_elapsed else None
        ),
        "t_isolated_zone_write_s": _round(isolated_write),
        "t_write_resumed_s": _round(t_write_recovered),
        "t_replication_restored_s": _round(t_replication_restored),
        "t_health_restored_s": _round(t_health_restored),
        "t_chaos_delete_s": _round(deletion_elapsed),
        "t_chaos_inject_s": _round(injected_elapsed),
        "masters_max": analysis.get("masters_max"),
        "split_brain_seen": analysis.get("split_brain_seen"),
        "sentinel_disagree_seen": analysis.get("sentinel_disagree_seen"),
        "quorum_min": analysis.get("quorum_min"),
        "cluster_fail_seen": analysis.get("cluster_fail_seen"),
        "slots_fail_max": analysis.get("slots_fail_max"),
        "slots_assigned_min": analysis.get("slots_assigned_min"),
        "conflicts_max": analysis.get("conflicts_max"),
        "probe_multi_view_seen": analysis.get("probe_multi_view_seen"),
        "confirmed_max": max(loss.confirmed_by_zone.values(), default=0),
        "present_max": max(loss.present_by_zone.values(), default=0),
        "writes_lost": loss.lost_total,
        "max_missing_seq": loss.max_missing_seq,
        "loss_window_s": _round(loss_window_s(loss.lost_total, rate)),
        "rpo_limit": rpo_limit,
    }
    artifact = dump_artifact(
        artifacts_dir,
        f"{variant.label}-{network_mode}",
        {
            "variant": variant.label,
            "mode": network_mode,
            "isolated_zone": isolated_zone,
            "source_pods": source_pods,
            "target_pods": target_pods,
            "probe_pods": probe_pods,
            "zones": zones,
            "manifest": manifest,
            "placement": [item.__dict__ for item in placement],
            "health_before": health_before.__dict__ if health_before else None,
            "health_final": final_health.__dict__ if final_health else None,
            "baseline": baseline_summary,
            "final": final_summary,
            "analysis": analysis,
            "snapshots": [snapshot.to_dict() for snapshot in snapshots],
            "writer": _summary_artifact(writer_summary),
            "writer_logs": logs_by_zone,
            "loss": {
                **loss.__dict__,
                "confirmed_keys_by_zone": {
                    zone: sorted(seqs)
                    for zone, seqs in writer_summary.get("confirmed_by_zone", {}).items()
                },
                "present_keys_by_zone": {
                    zone: sorted(seqs) for zone, seqs in present.items()
                },
            },
            "timings": {
                "fault_started": fault_started,
                "injected_at": injected_at,
                "recovery_started": recovery_started,
                "outage_refs": outage_refs,
                "recovery_refs": recovery_refs,
                "outage_elapsed": outage_elapsed,
                "recovery_elapsed": recovery_elapsed,
                "t_master_changed_s": t_master_changed,
                "t_health_restored_s": t_health_restored,
                "t_replication_restored_s": t_replication_restored,
                "t_chaos_delete_s": deletion_elapsed,
            },
            "invariants": invariants,
            "notes": notes,
        },
    )
    status = "pass" if all(invariants.values()) else "fail"
    scenario_name = (
        "network_partition" if network_mode == PARTITION else "network_degradation"
    )
    report.record(
        variant.label,
        scenario_name,
        ScenarioResult(
            status=status,
            metrics=metrics,
            invariants=invariants,
            artifacts=[artifact],
            notes="; ".join(notes) or None,
        ),
    )
    assert all(invariants.values()), f"{variant.label}/{network_mode}: {invariants}"
