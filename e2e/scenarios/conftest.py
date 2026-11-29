"""Фикстуры сценариев: вариант ставится один раз на прогон."""

from __future__ import annotations

from pathlib import Path

import pytest

from lab.report import Report
from variants.base import Variant

from .helpers import dump_artifact


@pytest.fixture(scope="session")
def installed(variant: Variant, report: Report, artifacts_dir: Path) -> Variant:
    """Поставить вариант и записать его в отчёт — до сценариев отказа."""

    variant.install()
    variant.wait_ready(timeout_s=900)
    described = variant.describe()
    report.add_variant(variant.name, **described)
    dump_artifact(
        artifacts_dir,
        f"{variant.name}-install",
        {"describe": described, "pods": [pod.__dict__ for pod in variant.pods()]},
    )
    return variant
