"""Общие фикстуры: выбор вариантов, артефакты, отчёт, доступ к стенду.

В pr-режиме (по умолчанию) сценарии с маркером `cluster` исключены через
`addopts`, поэтому кластерные фикстуры не создаются вовсе.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lab.cluster import Kube
from lab.report import Report
from variants import COPY_LABELS, SPECS, create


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
    parser.addoption(
        "--copy",
        action="append",
        default=[],
        metavar="LABEL",
        help=(
            "копия варианта в своём namespace (<namespace>-LABEL), можно несколько; "
            "по умолчанию вариант ставится один раз в --namespace"
        ),
    )


# Порядок сценариев, а не алфавит файлов. `install` проверяет раскладку по
# зонам и готовность подов, поэтому должен идти первым; после `failover`
# мастером шарда становится реплика из соседней зоны, и инвариант «мастера в
# разных зонах» законно перестаёт выполняться — тогда установка измеряет
# последствия предыдущего сценария, а не свежую установку. `coexistence` идёт
# после функциональных сценариев и до `performance`: замер пропускной
# способности должен идти на стенде без лишних копий. `network_partition`
# идёт после неразрушительных сценариев и перед `drain`: сетевой эксперимент
# не вытесняет поды, но на время опыта режет связь между зонами. `drain` —
# после сети; `node_failure` останавливает ВМ и тоже задевает все варианты
# сразу, поэтому идёт последним.
SCENARIO_ORDER = {
    "install": 0,
    "failover": 1,
    "coexistence": 2,
    "performance": 3,
    "network_partition": 8,
    "drain": 9,
    "node_failure": 10,
}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    def key(item: pytest.Item) -> tuple[int, str, str]:
        scenario = item.path.stem.removeprefix("test_")
        return (SCENARIO_ORDER.get(scenario, 50), str(item.path), item.name)

    items.sort(key=key)


def pytest_configure(config: pytest.Config) -> None:
    """Не дать параллельному прогону разложить тесты одного варианта по воркерам.

    Без `loadgroup` install, failover и performance одного варианта попадают в
    разные процессы, и каждый воркер ставит релиз своим session-фикстуром:
    `helm upgrade --install` падает с `release: already exists`, а проверка
    установки видит под, который в этот момент удаляет соседний сценарий.
    """

    try:
        workers = config.getoption("numprocesses")
    except ValueError:  # xdist не установлен
        return
    if workers and config.getoption("dist", "no") != "loadgroup":
        raise pytest.UsageError(
            "параллельный прогон сценариев требует --dist loadgroup: "
            "иначе тесты одного варианта расходятся по воркерам и одновременно "
            "ставят один и тот же релиз"
        )


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Сценарий с аргументом `variant_name` получает по тесту на каждый вариант."""

    if "variant_name" in metafunc.fixturenames:
        requested = metafunc.config.getoption("--variant") or []
        unknown = [name for name in requested if name not in SPECS]
        if unknown:
            raise pytest.UsageError(f"неизвестные варианты: {', '.join(unknown)}")
        names = requested or list(SPECS)
        # Все сценарии одного варианта — в одну группу: так `--dist loadgroup`
        # отправляет их в один воркер, и релиз ставится один раз.
        metafunc.parametrize(
            "variant_name",
            [pytest.param(name, marks=pytest.mark.xdist_group(name)) for name in names],
            scope="session",
        )

    # `variant` тянет за собой `copy_name`, поэтому `--copy` попадает в
    # параметризацию каждого кластерного сценария: две копии — два теста на
    # вариант. Без флага копия одна (None) — поведение прежнее.
    if "copy_name" in metafunc.fixturenames:
        requested = metafunc.config.getoption("--copy") or []
        unknown = [label for label in requested if label not in COPY_LABELS]
        if unknown:
            raise pytest.UsageError(
                f"неизвестные копии: {', '.join(unknown)}; есть: {', '.join(COPY_LABELS)}"
            )
        copies: list[str | None] = list(dict.fromkeys(requested)) or [None]
        # Отказ мастера и замер идут только по копии `a`: копия `b` стоит
        # контролем и трафика не получает. Пропускаем её на сборке, чтобы
        # фикстуры (клиенты замера) не создавались в её namespace.
        measured_only = getattr(metafunc.module, "__name__", "").rsplit(".", 1)[-1] in {
            "test_failover",
            "test_performance",
        }
        params = []
        for label in copies:
            marks = []
            if measured_only and label == "b" and "a" in copies:
                marks.append(
                    pytest.mark.skip(
                        reason="сценарий измеряется на копии a, копия b стоит контролем"
                    )
                )
            params.append(pytest.param(label, id=f"copy-{label or 'none'}", marks=marks))
        metafunc.parametrize("copy_name", params, scope="session")


def _default_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def _run_id(config: pytest.Config) -> str:
    """Один run-id на контроллер и всех воркеров xdist.

    Воркеры — отдельные процессы: свой `_default_run_id()` дал бы каждому
    свой каталог артефактов, и контроллер не собрал бы общий отчёт. Поэтому
    контроллер кладёт выбранный id в окружение, которое наследуют воркеры.
    """

    requested = config.getoption("--run-id")
    if requested:
        return requested
    if not hasattr(config, "workerinput"):  # контроллер
        run = os.environ.get("E2E_RUN_ID") or _default_run_id()
        os.environ["E2E_RUN_ID"] = run
        return run
    return os.environ.get("E2E_RUN_ID") or _default_run_id()


def _artifacts_dir(config: pytest.Config) -> Path:
    configured = config.getoption("--artifacts-dir")
    base = Path(configured) if configured else Path(__file__).parent / "artifacts"
    directory = base / _run_id(config)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Собрать отчёт из частей воркеров xdist.

    Без этого каждый воркер пишет свой `report.json` в один каталог, и в
    файле остаются сценарии последнего воркера. Воркер отдаёт часть как
    `report-<worker>.json`, контроллер сливает части и удаляет их.
    """

    config = session.config
    if hasattr(config, "workerinput"):  # воркер: его часть заберёт контроллер
        return
    shards = sorted(_artifacts_dir(config).glob("report-*.json"))
    if not shards:
        return
    merged: Report | None = None
    for path in shards:
        part = Report.from_dict(json.loads(path.read_text(encoding="utf-8")))
        if merged is None:
            merged = part
        else:
            merged.merge(part)
    assert merged is not None
    merged.write(_artifacts_dir(config))
    for path in shards:
        path.unlink()


@pytest.fixture(scope="session")
def run_id(pytestconfig: pytest.Config) -> str:
    return _run_id(pytestconfig)


@pytest.fixture(scope="session")
def artifacts_dir(pytestconfig: pytest.Config, run_id: str) -> Path:
    return _artifacts_dir(pytestconfig)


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
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker:
        # Воркер отдаёт только свою часть: общий отчёт соберёт контроллер.
        instance.write_shard(artifacts_dir, worker)
    else:
        instance.write(artifacts_dir)


@pytest.fixture(scope="session")
def variant(variant_name: str, copy_name: str | None, kube: Kube) -> object:
    return create(variant_name, kube, copy=copy_name)


@pytest.fixture(scope="session")
def copy_name() -> str | None:
    """Копия варианта: значение подставляет параметризация из `--copy`."""

    return None


@pytest.fixture(scope="session")
def copies(pytestconfig: pytest.Config) -> tuple[str | None, ...]:
    """Все запрошенные копии: сценарии, которые не привязаны к варианту (drain)."""

    requested = pytestconfig.getoption("--copy") or []
    return tuple(dict.fromkeys(requested)) or (None,)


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
