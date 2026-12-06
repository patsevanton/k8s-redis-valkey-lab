"""Разрешение разрушительных сценариев на стенде.

`kubectl drain` и остановка узла вытесняют поды всех четырёх вариантов сразу.
На одноразовом стенде это проверка, на чужом кластере — инцидент, поэтому
сценарий запускается только при явном `E2E_ALLOW_DESTRUCTIVE=1`. Проверка по
переменной окружения, а не по имени кластера: стенд переживает пересоздания,
а имя `yc-redis-valkey-lab` меняется вместе с terraform-переменными.

Создание и удаление эфемерного стенда (`terraform`, `yc`, чистка дисков) здесь
пока не реализовано — это веха 3 из `e2e/DESIGN.md`.
"""

from __future__ import annotations

import os

DESTRUCTIVE_ENV = "E2E_ALLOW_DESTRUCTIVE"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class StandError(RuntimeError):
    """Сценарий запрещён на этом стенде."""


def destructive_allowed() -> bool:
    return os.environ.get(DESTRUCTIVE_ENV, "").strip().lower() in _TRUTHY


def assert_destructive_allowed(action: str) -> None:
    """Пропустить сценарий, если стенд не помечен как одноразовый.

    Исключение, а не `pytest.skip`, чтобы модуль оставался проверяемым без
    pytest: сценарий сам решает, превратить отказ в `skip` или в ошибку.
    """

    if destructive_allowed():
        return
    raise StandError(
        f"{action}: сценарий вытесняет поды сразу всех вариантов и разрешён "
        f"только на одноразовом стенде; включите {DESTRUCTIVE_ENV}=1"
    )
