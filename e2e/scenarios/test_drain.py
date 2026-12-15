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
# Окно, за которое вариант должен остаться здоровым, пока узел в cordon.
HEALTH_SETTLE_S = env_float("E2E_DRAIN_HEALTH_SETTLE_S", 60.0)


def _installed_variants(kube: Kube, copies: tuple[str | None, ...]) -> list[Variant]:
    """Варианты и их копии, которые сейчас стоят.

    Drain не должен требовать все четыре варианта и обе копии: он идёт по
    тому, что реально установлено в этой сессии.
    """

    variants = (create(name, kube, copy=copy) for name in SPECS for copy in copies)
    return [variant for variant in variants if variant.pods()]


def _pods_on_node(kube: Kube, node: str) -> dict[str, str]:
    """`namespace/имя` → IP. У копий имена подов совпадают, namespace — нет.

    Имя у StatefulSet после пересоздания то же, IP — новый, поэтому вытеснение
    считается по паре «namespace/имя».
    """

    return {
        f"{pod.namespace}/{pod.name}": pod.ip
        for pod in kube.get_pods_all_namespaces()
        if pod.node == node
    }


def _healthy(variant: Variant) -> bool:
    """Здоровье варианта; исключение во время вытеснения — это «не здоров»."""

    try:
        return variant.health().ready
    except Exception:  # noqa: BLE001 — мастер или Sentinel может быть недоступен
        return False


def _healthy_within(variant: Variant, timeout_s: float) -> tuple[bool, float | None]:
    """Дождаться здоровья варианта, пока узел ещё в cordon.

    Мгновенный снимок сразу после drain ловит момент между вытеснением пода и
    выбором нового мастера: Sentinel и CLUSTER NODES успевают разойтись на
    секунды. Ждём ограниченно и записываем, за сколько вариант вернулся.
    """

    started = time.monotonic()
    deadline = started + timeout_s
    while True:
        if _healthy(variant):
            return True, round(time.monotonic() - started, 1)
        if time.monotonic() > deadline:
            return False, None
        time.sleep(2)


def test_drain(
    kube: Kube,
    report: Report,
    artifacts_dir: Path,
    copies: tuple[str | None, ...],
) -> None:
    try:
        assert_destructive_allowed("drain")
    except StandError as exc:
        pytest.skip(str(exc))

    variants = _installed_variants(kube, copies)
    if not variants:
        pytest.skip("в namespace нет подов вариантов: drain нечего проверять")

    zones = kube.node_zones()
    if not zones:
        pytest.skip("не удалось получить список узлов стенда")

    # Baseline до drain: сценарий идёт после failover, и поды могли уже
    # пересоздаваться. Если вариант был нездоров до обслуживания, drain за это
    # не отвечает — такая запись идёт в заметки, а не в провал инварианта.
    healthy_before = {variant.label: _healthy(variant) for variant in variants}

    nodes: dict[str, dict[str, object]] = {}
    health_by_node: dict[str, dict[str, bool]] = {}
    restore_by_node: dict[str, dict[str, float | None]] = {}
    notes: list[str] = []
    for node in sorted(zones):
        before = _pods_on_node(kube, node)
        started = time.monotonic()
        health: dict[str, bool] = {}
        recovered: dict[str, float | None] = {}
        completed = False
        output = ""
        elapsed = 0.0
        try:
            completed, output = kube.drain(node, timeout_s=DRAIN_TIMEOUT_S)
            # Время drain — до ожидания здоровья: settle-окно иначе попадёт
            # в метрику как время самого drain.
            elapsed = round(time.monotonic() - started, 1)
            # Здоровье снимаем, пока узел ещё в cordon: именно в этом
            # состоянии вариант остаётся, если drain не смог переехать.
            for variant in variants:
                health[variant.label], recovered[variant.label] = _healthy_within(
                    variant, HEALTH_SETTLE_S
                )
        finally:
            # kubectl переводит узел в cordon до вытеснения, поэтому uncordon
            # нужен и при таймауте, и при ошибке.
            kube.uncordon(node)
        after = _pods_on_node(kube, node)

        t_node: float | None = None
        try:
            t_node = round(
                wait_for(
                    lambda node=node: kube.node_ready(node),
                    timeout_s=RECOVERY_TIMEOUT_S,
                    message=f"узел {node} не вернулся в Ready",
                ),
                1,
            )
        except ScenarioTimeout as exc:
            notes.append(str(exc))

        # Восстановление считаем по каждому варианту отдельно: общий
        # `all(...)` валил бы все четыре варианта из-за одного и не показывал,
        # кто именно не вернулся.
        restore: dict[str, float | None] = {}
        for variant in variants:
            try:
                restore[variant.label] = round(
                    wait_for(
                        lambda variant=variant: variant.health().ready,
                        timeout_s=RECOVERY_TIMEOUT_S,
                        message=f"{variant.label} не восстановился после drain",
                    ),
                    1,
                )
            except ScenarioTimeout as exc:
                restore[variant.label] = None
                notes.append(str(exc))

        health_by_node[node] = health
        restore_by_node[node] = restore
        nodes[node] = {
            "zone": zones[node],
            "drain_completed": completed,
            "elapsed_s": elapsed,
            "pods_before": sorted(before),
            # Сравниваем не имена, а IP: StatefulSet возвращает под с тем же
            # именем, и разница множеств имён всегда пустая.
            "evicted": sorted(name for name, ip in before.items() if after.get(name) != ip),
            "healthy_before": healthy_before,
            "healthy_after_drain": health,
            "t_healthy_s": recovered,
            "t_node_ready_s": t_node,
            "t_restore_s": restore,
            "output": output[-400:],
        }

    artifact = dump_artifact(artifacts_dir, "drain", {"nodes": nodes})
    drain_completed = all(bool(item["drain_completed"]) for item in nodes.values())
    restore_times = {
        variant.label: [
            restore_by_node[node].get(variant.label)
            for node in nodes
            if restore_by_node[node].get(variant.label) is not None
        ]
        for variant in variants
    }

    failed: list[str] = []
    for variant in variants:
        unhealthy = [node for node in nodes if not health_by_node[node].get(variant.label, False)]
        baseline_note = ""
        if not healthy_before.get(variant.label, False):
            baseline_note = (
                f"{variant.label} был нездоров ещё до drain: "
                f"проверка после обслуживания его не оценивает"
            )
            unhealthy = []
        invariants = {
            "healthy_after_drain": not unhealthy,
            "restored": len(restore_times[variant.label]) == len(nodes),
        }
        note_parts = [
            f"нездоров после drain: {', '.join(unhealthy)}" if unhealthy else "",
            baseline_note,
            *notes,
        ]
        result = ScenarioResult(
            status="pass" if all(invariants.values()) else "fail",
            metrics={
                "nodes": len(nodes),
                # Ожидаемо False при строгом spread: поду некуда встать,
                # пока узел в cordon. Это метрика, а не инвариант.
                "drain_completed": drain_completed,
                "t_restore_max_s": (
                    max(restore_times[variant.label]) if restore_times[variant.label] else None
                ),
            },
            invariants=invariants,
            artifacts=[artifact],
            notes="; ".join(part for part in note_parts if part) or None,
        )
        report.record(variant.label, "drain", result)
        if not all(invariants.values()):
            failed.append(f"{variant.label}: {invariants}")

    assert not failed, "; ".join(failed)
