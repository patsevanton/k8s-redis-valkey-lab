"""Разрушительные сценарии запускаются только по явному разрешению."""

from __future__ import annotations

import json

import pytest

from lab import stand
from lab.cluster import Kube
from lab.stand import (
    DESTRUCTIVE_ENV,
    StandError,
    assert_destructive_allowed,
    cleanup_after_node_return,
    cleanup_stale_pods,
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


def _unknown_pod_item(name: str, namespace: str) -> dict:
    return {
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"nodeName": "node-a"},
        "status": {
            "phase": "Unknown",
            "containerStatuses": [
                {"state": {"waiting": {"reason": "ContainerStatusUnknown"}}}
            ],
        },
    }


class FakeKubeState:
    """Состояние кластера для проверки очистки через настоящий `Kube`."""

    def __init__(
        self,
        *,
        stale: list[tuple[str, str]] | None = None,
        taints: list[str] | None = None,
        stuck: bool = False,
    ) -> None:
        self.stale = list(stale or [])
        self.taints = list(taints or [])
        self.stuck = stuck
        self.calls: list[list[str]] = []

    def __call__(self, args, _timeout=None) -> str:
        args = list(args)
        self.calls.append(args)
        joined = " ".join(args)
        if " get pods -A " in joined:
            return json.dumps(
                {
                    "items": [
                        _unknown_pod_item(name, namespace)
                        for namespace, name in self.stale
                    ]
                }
            )
        if " get node " in joined:
            return json.dumps(
                {
                    "spec": {
                        "taints": [
                            {"key": key, "effect": "NoSchedule"} for key in self.taints
                        ]
                    }
                }
            )
        if " delete pod " in joined:
            namespace = args[args.index("-n") + 1]
            rest = args[args.index("pod") + 1 :]
            names = []
            for value in rest:
                if value.startswith("--"):
                    break
                names.append(value)
            if not self.stuck:
                for name in names:
                    if (namespace, name) in self.stale:
                        self.stale.remove((namespace, name))
            return ""
        if " taint nodes " in joined:
            key = args[-1].removesuffix("-")
            if key in self.taints:
                self.taints.remove(key)
            return ""
        raise AssertionError(f"неожиданная команда: {args}")


def test_cleanup_after_node_return_removes_stale_pods_and_taints() -> None:
    """После возврата узла мёртвые поды и taint-и снимаются, чужие taint-и целы."""

    state = FakeKubeState(
        stale=[("redis-valkey-lab", "old-0"), ("kube-system", "coredns-old")],
        taints=[
            "node.cloudprovider.kubernetes.io/shutdown",
            "node.kubernetes.io/unreachable",
            "node.kubernetes.io/not-ready",
            "custom-taint",
        ],
    )
    kube = Kube(namespace="redis-valkey-lab", runner=state)

    result = cleanup_after_node_return(kube, "rc1a-redis-iced")

    assert result["ok"] is True
    assert result["stale_pods"]["stale_pods_before"] == 2
    assert result["stale_pods"]["stale_pods_after"] == 0
    assert result["node_taints"]["stale_taints_before"] == [
        "node.cloudprovider.kubernetes.io/shutdown",
        "node.kubernetes.io/not-ready",
        "node.kubernetes.io/unreachable",
    ]
    assert result["node_taints"]["stale_taints_removed"] == [
        "node.cloudprovider.kubernetes.io/shutdown",
        "node.kubernetes.io/unreachable",
        "node.kubernetes.io/not-ready",
    ]
    assert result["node_taints"]["node_taints_after"] == ["custom-taint"]
    delete_calls = [call for call in state.calls if "delete" in call]
    assert len(delete_calls) == 2
    assert all("--force" in call and "--grace-period=0" in call for call in delete_calls)
    assert not any("custom-taint-" in " ".join(call) for call in state.calls)


def test_cleanup_after_node_return_leaves_clean_stand_untouched() -> None:
    state = FakeKubeState(taints=["node-role.kubernetes.io/worker"])
    kube = Kube(namespace="redis-valkey-lab", runner=state)

    result = cleanup_after_node_return(kube, "rc1a-redis-iced")

    assert result["ok"] is True
    assert result["stale_pods"]["stale_pods_before"] == 0
    assert result["node_taints"]["stale_taints_removed"] == []
    assert result["node_taints"]["node_taints_after"] == ["node-role.kubernetes.io/worker"]
    assert not any("delete" in call or "taint" in call for call in state.calls)


def test_cleanup_stale_pods_reports_stuck_pods(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверка не молчит, если под с ContainerStatusUnknown не удалился."""

    monkeypatch.setattr("lab.stand.time.sleep", lambda _seconds: None)
    state = FakeKubeState(stale=[("redis-valkey-lab", "zombie-0")], stuck=True)
    kube = Kube(namespace="redis-valkey-lab", runner=state)

    result = cleanup_stale_pods(kube, attempts=2, interval_s=0)

    assert result["ok"] is False
    assert result["stale_pods_before"] == 1
    assert result["stale_pods_after"] == 1
    assert result["stale_pods_remaining"] == ["redis-valkey-lab/zombie-0"]
    assert len([call for call in state.calls if "delete" in call]) == 2
