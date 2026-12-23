"""Разрушительные сценарии запускаются только по явному разрешению."""

from __future__ import annotations

import json

import pytest

from lab import stand
from lab.stand import (
    DESTRUCTIVE_ENV,
    StandError,
    assert_destructive_allowed,
    destructive_allowed,
    start_node,
    stop_node,
)


def test_stop_node_uses_yc_folder_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Профиль `yc` может указывать на другой каталог, чем стенд.

    `yc compute instance stop --name rc1a-...` падает, если в профиле
    чужой каталог. Каталог стенда задаётся `YC_FOLDER_ID`.
    """

    calls: list[list[str]] = []
    monkeypatch.setattr(
        stand,
        "run_command",
        lambda args, **kwargs: calls.append(list(args))
        or json.dumps({"id": "inst-1", "status": "RUNNING"}),
    )
    monkeypatch.setenv("YC_FOLDER_ID", "b1gan85blpvh22m8vn4o")

    stand.instance_id_and_status("rc1a-redis-yfax")

    assert calls == [
        [
            "yc",
            "compute",
            "instance",
            "get",
            "--name",
            "rc1a-redis-yfax",
            "--format",
            "json",
            "--folder-id",
            "b1gan85blpvh22m8vn4o",
        ]
    ]


class FakeYc:
    """Ответы `yc` на `compute instance get/stop/start`."""

    def __init__(self, *, status: str = "RUNNING") -> None:
        self.status = status
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs) -> str:
        args = list(args)
        self.calls.append(args)
        if args[2:4] == ["instance", "get"]:
            return json.dumps({"id": "inst-1", "status": self.status})
        if args[2:4] == ["instance", "stop"]:
            self.status = "STOPPED"
            return ""
        if args[2:4] == ["instance", "start"]:
            self.status = "RUNNING"
            return ""
        raise AssertionError(f"неожиданная команда: {args}")


def test_stop_node_uses_instance_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Узлы Managed K8s нельзя останавливать через Instance Group.

    API отвечает «entity management is only allowed to
    managed-kubernetes.nodeGroup», поэтому узел гасится напрямую, а группа
    сама возвращает его в RUNNING.
    """

    yc = FakeYc()
    monkeypatch.setattr(stand, "run_command", yc)
    monkeypatch.delenv("YC_FOLDER_ID", raising=False)

    stop_node("rc1d-redis-elov")
    start_node("rc1d-redis-elov")

    assert ["yc", "compute", "instance", "stop", "--id", "inst-1"] in yc.calls
    assert ["yc", "compute", "instance", "start", "--id", "inst-1"] in yc.calls


def test_stop_node_skips_stopped_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    yc = FakeYc(status="STOPPED")
    monkeypatch.setattr(stand, "run_command", yc)
    monkeypatch.delenv("YC_FOLDER_ID", raising=False)

    stop_node("rc1d-redis-elov")

    assert len(yc.calls) == 1


def test_start_node_skips_running_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ зоны мог закончиться сам: запуск работающего узла — не ошибка."""

    yc = FakeYc(status="RUNNING")
    monkeypatch.setattr(stand, "run_command", yc)
    monkeypatch.delenv("YC_FOLDER_ID", raising=False)

    start_node("rc1d-redis-elov")

    assert len(yc.calls) == 1


def test_start_node_skips_starting_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Managed K8s уже поднимает узел: `yc start` в STARTING не нужен.

    Группа узлов возвращает остановленный инстанс сама; повторный `start`
    в состоянии STARTING API отклоняет с FailedPrecondition.
    """

    yc = FakeYc(status="STARTING")
    monkeypatch.setattr(stand, "run_command", yc)
    monkeypatch.delenv("YC_FOLDER_ID", raising=False)

    start_node("rc1d-redis-elov")

    assert len(yc.calls) == 1


def test_destructive_denied_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DESTRUCTIVE_ENV, raising=False)
    assert destructive_allowed() is False
    with pytest.raises(StandError, match=DESTRUCTIVE_ENV):
        assert_destructive_allowed("drain")


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_destructive_allowed_by_opt_in(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(DESTRUCTIVE_ENV, value)
    assert destructive_allowed() is True
    assert_destructive_allowed("drain")


@pytest.mark.parametrize("value", ["", "0", "false", "no", "maybe"])
def test_destructive_rejects_other_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(DESTRUCTIVE_ENV, value)
    assert destructive_allowed() is False
    with pytest.raises(StandError):
        assert_destructive_allowed("drain")
