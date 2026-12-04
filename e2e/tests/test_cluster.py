"""Ошибка запуска команды: причина из stderr или из последней строки stdout."""

from __future__ import annotations

import sys

import pytest

from lab.cluster import run_command
from lab.models import LabError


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
