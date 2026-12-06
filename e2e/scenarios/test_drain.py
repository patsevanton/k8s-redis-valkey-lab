"""Плановое обслуживание узла: настоящий `kubectl drain`.

Сценарий не локальный для варианта: узлов три, и на каждом стоят поды всех
четырёх релизов. Поэтому он идёт последним и не запускается параллельно с
остальными.

Жёсткое разложение по зонам (`DoNotSchedule`) означает, что вытесненному поду
некуда встать, пока узел в `cordon`: drain останавливается на втором поде и
дожидается таймаута. Это ожидаемый исход, а не сбой — он записывается в
метрику `drain_completed`, а проверяется то, что действительно важно: вариант
сохранил кворум и здоровье, пока узел разбирали, и вернулся после `uncordon`.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from lab.cluster import Kube
from lab.report import Report, ScenarioResult
from lab.stand import StandError, assert_destructive_allowed
from variants import SPECS, create
from variants.base import Variant

from .helpers import ScenarioTimeout, dump_artifact, env_float, wait_for

pytestmark = [pytest.mark.cluster, pytest.mark.destructive]

DRAIN_TIMEOUT_S = env_float("E2E_DRAIN_TIMEOUT_S", 120.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 300.0)


def _installed_variants(kube: Kube) -> list[Variant]:
    """Варианты, которые сейчас стоят: drain не должен требовать все четыре."""

    return [variant for variant in (create(name, kube) for name in SPECS) if variant.pods()]


def _pods_on_node(kube: Kube, node: str) -> list[str]:
    return sorted(pod.name for pod in kube.get_pods("") if pod.node == node)


def _healthy(variant: Variant) -> bool:
    """Здоровье варианта; исключение во время вытеснения — это «не здоров»."""

    try:
        return variant.health().ready
    except Exception:  # noqa: BLE001 — мастер или Sentinel может быть недоступен
        return False


def test_drain(
    kube: Kube,
    report: Report,
    artifacts_dir: Path,
) -> None:
    try:
        assert_destructive_allowed("drain")
    except StandError as exc:
        pytest.skip(str(exc))

    variants = _installed_variants(kube)
    if not variants:
        pytest.skip("в namespace нет подов вариантов: drain нечего проверять")

    zones = kube.node_zones()
    if not zones:
        pytest.skip("не удалось получить список узлов стенда")

    nodes: dict[str, dict[str, object]] = {}
    health_by_node: dict[str, dict[str, bool]] = {}
    notes: list[str] = []
    for node in sorted(zones):
        before = _pods_on_node(kube, node)
        started = time.monotonic()
        health: dict[str, bool] = {}
        completed = False
        output = ""
        try:
            completed, output = kube.drain(node, timeout_s=DRAIN_TIMEOUT_S)
            # Здоровье снимаем, пока узел ещё в cordon: именно в этом
            # состоянии вариант остаётся, если drain не смог переехать.
            health = {variant.name: _healthy(variant) for variant in variants}
        finally:
            # kubectl переводит узел в cordon до вытеснения, поэтому uncordon
            # нужен и при таймауте, и при ошибке.
            kube.uncordon(node)
        elapsed = round(time.monotonic() - started, 1)
        after = _pods_on_node(kube, node)

        t_node: float | None = None
        t_ready: float | None = None
        try:
            t_node = round(
                wait_for(
                    lambda node=node: kube.node_ready(node),
                    timeout_s=RECOVERY_TIMEOUT_S,
                    message=f"узел {node} не вернулся в Ready",
                ),
                1,
            )
            t_ready = round(
                wait_for(
                    lambda: all(variant.health().ready for variant in variants),
                    timeout_s=RECOVERY_TIMEOUT_S,
                    message="варианты не восстановились после drain",
                ),
                1,
            )
        except ScenarioTimeout as exc:
            notes.append(str(exc))

        health_by_node[node] = health
        nodes[node] = {
            "zone": zones[node],
            "drain_completed": completed,
            "elapsed_s": elapsed,
            "pods_before": before,
            "evicted": sorted(set(before) - set(after)),
            "healthy_after_drain": health,
            "t_node_ready_s": t_node,
            "t_variants_ready_s": t_ready,
            "output": output[-400:],
        }

    artifact = dump_artifact(artifacts_dir, "drain", {"nodes": nodes})
    drain_completed = all(bool(item["drain_completed"]) for item in nodes.values())
    restore_times = [
        item["t_variants_ready_s"]
        for item in nodes.values()
        if item["t_variants_ready_s"] is not None
    ]

    failed: list[str] = []
    for variant in variants:
        unhealthy = [node for node in nodes if not health_by_node[node].get(variant.name, False)]
        invariants = {
            "healthy_after_drain": not unhealthy,
            "restored": len(restore_times) == len(nodes),
        }
        note_parts = [
            f"нездоров после drain: {', '.join(unhealthy)}" if unhealthy else "",
            *notes,
        ]
        result = ScenarioResult(
            status="pass" if all(invariants.values()) else "fail",
            metrics={
                "nodes": len(nodes),
                # Ожидаемо False при жёстком spread: поду некуда встать,
                # пока узел в cordon. Это метрика, а не инвариант.
                "drain_completed": drain_completed,
                "t_restore_max_s": max(restore_times) if restore_times else None,
            },
            invariants=invariants,
            artifacts=[artifact],
            notes="; ".join(part for part in note_parts if part) or None,
        )
        report.record(variant.name, "drain", result)
        if not all(invariants.values()):
            failed.append(f"{variant.name}: {invariants}")

    assert not failed, "; ".join(failed)
