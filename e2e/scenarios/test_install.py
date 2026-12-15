"""Установка варианта: поды Ready, кворум или слоты в норме.

Сценарий ничего не выбирает: вариант приходит адаптером, инварианты общие.
"""

from __future__ import annotations

from contextlib import suppress

import pytest

from lab.models import LabError
from lab.report import Report, ScenarioResult
from variants.base import Variant

pytestmark = pytest.mark.cluster


def test_install(installed: Variant, report: Report) -> None:
    # Сценарий идёт первым (порядок задан в `conftest.py`), но установка могла
    # случиться и в прошлом прогоне: ждём готовность, иначе проверка измеряет
    # хвост предыдущего сценария.
    with suppress(LabError):
        installed.wait_ready(timeout_s=300)
    health = installed.health()
    placement_errors = installed.placement_errors()
    invariants = {
        "pods_ready": all(pod.ready for pod in installed.pods()),
        "master_known": installed.master().pod != "",
        "health_ok": health.ready,
        # Без развязки по зонам отказ зоны проверяет не вариант, а то, куда
        # случайно сели поды.
        "zone_spread": not placement_errors,
    }
    report.record(
        installed.label,
        "install",
        ScenarioResult(
            status="pass" if all(invariants.values()) else "fail",
            metrics={
                "pods": len(installed.pods()),
                "quorum": health.quorum,
                "slots_assigned": health.slots_assigned,
            },
            invariants=invariants,
        ),
    )
    assert all(invariants.values()), f"{health}; раскладка: {placement_errors}"
