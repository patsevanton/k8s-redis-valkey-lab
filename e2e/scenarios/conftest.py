"""Фикстуры сценариев: вариант ставится один раз на прогон."""

from __future__ import annotations

from pathlib import Path

import pytest

from lab.report import Report
from variants.base import Variant

from .helpers import dump_artifact

# Что уже поставлено в этом прогоне. Параметризация `variant_name` задаётся
# в каждом модуле отдельно, поэтому pytest создаёт сессионную фикстуру заново
# на каждый файл сценариев; без этой метки установка повторялась бы трижды.
_INSTALLED = pytest.StashKey[set[str]]()


@pytest.fixture(scope="session")
def installed(
    variant: Variant, report: Report, artifacts_dir: Path, pytestconfig: pytest.Config
) -> Variant:
    """Поставить вариант и записать его в отчёт — до сценариев отказа."""

    done = pytestconfig.stash.setdefault(_INSTALLED, set())
    if variant.name in done:
        return variant
    variant.install()
    variant.wait_ready(timeout_s=900)
    described = variant.describe()
    report.add_variant(variant.name, **described)
    dump_artifact(
        artifacts_dir,
        f"{variant.name}-install",
        {"describe": described, "pods": [pod.__dict__ for pod in variant.pods()]},
    )
    done.add(variant.name)
    return variant
