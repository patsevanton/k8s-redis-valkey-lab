"""Обёртка над kubectl: текст ошибки команды и argv для drain."""

from __future__ import annotations

import json
import sys

import pytest

from lab.cluster import Kube, run_command
from lab.models import LabError


def test_run_command_timeout_is_lab_error() -> None:
    """Зависший `kubectl exec` — ошибка стенда, а не падение сценария.

    TimeoutExpired не ловится обработкой LabError в test_performance, и один
    зависший мастер ронял весь прогон вместо повтора профиля.
    """

    args = [sys.executable, "-c", "import time; time.sleep(5)"]
    with pytest.raises(LabError) as raised:
        run_command(args, timeout=0.2)
    assert "не уложилась в 0 с" in str(raised.value)


def test_run_command_prefers_stderr() -> None:
    args = [sys.executable, "-c", "import sys; sys.stderr.write('stderr text'); sys.exit(2)"]
    with pytest.raises(LabError) as raised:
        run_command(args)
    assert "stderr text" in str(raised.value)
    assert "завершилась с 2" in str(raised.value)


def test_run_command_falls_back_to_stdout() -> None:
    """`redis-benchmark` печатает ошибку в stdout, а не в stderr."""

    args = [sys.executable, "-c", "print('Error: server closed the connection'); raise SystemExit(1)"]
    with pytest.raises(LabError) as raised:
        run_command(args)
    assert "Error: server closed the connection" in str(raised.value)


def test_run_command_keeps_stdout_when_stderr_is_kubectl_wrapper() -> None:
    """`kubectl exec` пишет в stderr только код возврата, причину — в stdout."""

    script = (
        "import sys; "
        "sys.stderr.write('command terminated with exit code 1\\n'); "
        "print('LOADING Redis is loading the dataset in memory'); "
        "raise SystemExit(1)"
    )
    with pytest.raises(LabError) as raised:
        run_command([sys.executable, "-c", script])
    message = str(raised.value)
    assert "LOADING Redis is loading the dataset in memory" in message
    assert "command terminated with exit code 1" in message


def test_drain_returns_failure_instead_of_raising() -> None:
    """Остановка на PDB — ожидаемый исход, а не исключение сценария."""

    calls: list[tuple[list[str], float | None]] = []

    def runner(args: list[str], timeout: float | None = None) -> str:
        calls.append((list(args), timeout))
        raise LabError("error: cannot delete Pods with local storage")

    kube = Kube(runner=runner)
    ok, output = kube.drain("node-a", timeout_s=5)
    assert ok is False
    assert "cannot delete Pods" in output
    argv, timeout = calls[0]
    assert argv[0] == "kubectl"
    assert argv[1:3] == ["drain", "node-a"]
    assert "--ignore-daemonsets" in argv
    assert "--timeout=5s" in argv
    # Процесс должен жить дольше kubectl: тот отдаёт таймаут сам.
    assert timeout == 35


def test_uncordon_keeps_node_out_of_namespace() -> None:
    calls: list[list[str]] = []

    def runner(args: list[str], timeout: float | None = None) -> str:
        calls.append(list(args))
        return ""

    Kube(runner=runner).uncordon("node-a")
    assert calls == [["kubectl", "uncordon", "node-a"]]


def _pods_payload(count: int) -> str:
    """JSON `kubectl get pods -o json` с `count` готовыми подами."""

    items = [
        {
            "metadata": {"name": f"pod-{index}"},
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }
        for index in range(count)
    ]
    return json.dumps({"items": items})


def test_wait_pods_ready_requires_expected_count(monkeypatch) -> None:
    """Один Ready под ещё не означает, что StatefulSet поднял весь вариант."""

    monkeypatch.setattr("lab.cluster.time.sleep", lambda _seconds: None)
    counts = [1, 1, 2, 3]

    def runner(_args, _timeout=None) -> str:
        return _pods_payload(counts.pop(0) if len(counts) > 1 else counts[0])

    kube = Kube(namespace="redis-valkey-lab", runner=runner)
    pods = kube.wait_pods_ready("app=redis", timeout_s=60, expected=3)
    assert len(pods) == 3
