"""Мелочи сценариев: ожидание, артефакты, константы из окружения.

Ничего специфичного для варианта здесь нет — только то, что нужно каждому
сценарию, чтобы не повторять таймауты и запись снимков.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


class ScenarioTimeout(RuntimeError):
    """Ожидаемое состояние не наступило за отведённое время."""


def env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def wait_for(
    predicate: Callable[[], bool],
    *,
    timeout_s: float,
    interval_s: float = 0.2,
    message: str,
) -> float:
    """Ждать выполнения условия и вернуть, сколько это заняло.

    Ошибки предиката не прерывают ожидание: во время failover `master()` и
    `health()` законно могут падать, пока Sentinel или кластер не договорятся.
    """

    started = time.monotonic()
    last_error: Exception | None = None
    while time.monotonic() - started <= timeout_s:
        try:
            if predicate():
                return time.monotonic() - started
            last_error = None
        except Exception as exc:  # noqa: BLE001 — состояние стенда переходное
            last_error = exc
        time.sleep(interval_s)
    suffix = f"; последняя ошибка: {last_error}" if last_error else ""
    raise ScenarioTimeout(f"{message} за {timeout_s:.0f} с{suffix}")


def dump_artifact(artifacts_dir: Path, name: str, payload: dict[str, Any]) -> str:
    path = artifacts_dir / f"{name}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path.name
