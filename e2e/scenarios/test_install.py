"""Установка варианта: поды Ready, кворум или слоты в норме.

Сценарий ничего не выбирает: вариант приходит адаптером, инварианты общие.
"""

from __future__ import annotations

import pytest

from lab.report import Report, ScenarioResult
from variants.base import Variant

pytestmark = pytest.mark.cluster


def test_install(installed: Variant, report: Report) -> None:
    health = installed.health()
    invariants = {
        "pods_ready": all(pod.ready for pod in installed.pods()),
        "master_known": installed.master().pod != "",
        "health_ok": health.ready,
    }
    report.record(
        installed.name,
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
    assert all(invariants.values()), health
