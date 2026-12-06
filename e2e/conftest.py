"""Общие фикстуры: выбор вариантов, артефакты, отчёт, доступ к стенду.

В pr-режиме (по умолчанию) сценарии с маркером `cluster` исключены через
`addopts`, поэтому кластерные фикстуры не создаются вовсе.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lab.cluster import Kube
from lab.report import Report
from variants import SPECS, create


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--variant",
        action="append",
        default=[],
        metavar="NAME",
        help="вариант для прогона (можно несколько); по умолчанию все четыре",
    )
    parser.addoption("--run-id", default=None, help="идентификатор прогона для artifacts/")
    parser.addoption("--artifacts-dir", default=None, help="куда писать report.json/report.md")
    parser.addoption("--context", default=None, help="kubectl --context")
    parser.addoption("--namespace", default="redis-valkey-lab", help="namespace вариантов")


# Порядок сценариев, а не алфавит файлов. `install` проверяет раскладку по
# зонам и готовность подов, поэтому должен идти первым; после `failover`
# мастером шарда становится реплика из соседней зоны, и инвариант «мастера в
# разных зонах» законно перестаёт выполняться — тогда установка измеряет
# последствия предыдущего сценария, а не свежую установку. `drain` — последним:
# он вытесняет поды всех четырёх вариантов сразу.
SCENARIO_ORDER = {"install": 0, "failover": 1, "performance": 2, "drain": 9}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    def key(item: pytest.Item) -> tuple[int, str, str]:
        scenario = item.path.stem.removeprefix("test_")
        return (SCENARIO_ORDER.get(scenario, 50), str(item.path), item.name)

    items.sort(key=key)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Сценарий с аргументом `variant_name` получает по тесту на каждый вариант."""

    if "variant_name" in metafunc.fixturenames:
        requested = metafunc.config.getoption("--variant") or []
        unknown = [name for name in requested if name not in SPECS]
        if unknown:
            raise pytest.UsageError(f"неизвестные варианты: {', '.join(unknown)}")
        metafunc.parametrize("variant_name", requested or list(SPECS), scope="session")


def _default_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


@pytest.fixture(scope="session")
def run_id(pytestconfig: pytest.Config) -> str:
    return pytestconfig.getoption("--run-id") or _default_run_id()


@pytest.fixture(scope="session")
def artifacts_dir(pytestconfig: pytest.Config, run_id: str) -> Path:
    configured = pytestconfig.getoption("--artifacts-dir")
    base = Path(configured) if configured else Path(__file__).parent / "artifacts"
    directory = base / run_id
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@pytest.fixture(scope="session")
def cluster_available(pytestconfig: pytest.Config) -> bool:
    """Один раз за прогон проверяем, что kubeconfig ведёт на живой стенд."""

    context = pytestconfig.getoption("--context") or os.environ.get("E2E_KUBE_CONTEXT")
    client = Kube(namespace=pytestconfig.getoption("--namespace"), context=context)
    return client.ready()


@pytest.fixture(scope="session")
def kube(pytestconfig: pytest.Config, cluster_available: bool) -> Kube:
    if not cluster_available:
        pytest.skip("нет доступа к кластеру: нужен kubeconfig и запущенный стенд")
    context = pytestconfig.getoption("--context") or os.environ.get("E2E_KUBE_CONTEXT")
    return Kube(namespace=pytestconfig.getoption("--namespace"), context=context)


@pytest.fixture(scope="session")
def report(artifacts_dir: Path, run_id: str) -> Report:
    instance = Report(
        {
            "id": run_id,
            "started": datetime.now(UTC).isoformat(timespec="seconds"),
            "git_sha": _git_sha(),
        }
    )
    yield instance
    instance.write(artifacts_dir)


@pytest.fixture(scope="session")
def variant(variant_name: str, kube: Kube) -> object:
    return create(variant_name, kube)


def _git_sha() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
