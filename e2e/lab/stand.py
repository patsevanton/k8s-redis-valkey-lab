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

from .cluster import run_command

DESTRUCTIVE_ENV = "E2E_ALLOW_DESTRUCTIVE"
DNS_MATRIX_ENV = "E2E_DNS_MATRIX"
# Остановка и запуск узла в Yandex Cloud идут через API: 10 минут — потолок
# на случай очереди операций, а не ожидаемое время.
NODE_COMMAND_TIMEOUT_S = 600.0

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


def dns_matrix_allowed() -> bool:
    """DNS-матрица долгая (часы) и не должна попадать в обычный ночной прогон."""

    return os.environ.get(DNS_MATRIX_ENV, "").strip().lower() in _TRUTHY


def assert_dns_matrix_allowed() -> None:
    if dns_matrix_allowed():
        return
    raise StandError(
        f"DNS-матрица: отказ CoreDNS меряется отдельным проходом и включает "
        f"только с {DNS_MATRIX_ENV}=1"
    )


def stop_node(name: str) -> None:
    """Погасить узел через `yc compute instance stop`.

    Имя узла Kubernetes в managed-кластере совпадает с именем инстанса;
    если оно не совпало, `yc` вернёт ошибку и сценарий упадёт, а не измерит
    чужой узел. Каталог берётся из профиля `yc`.
    """

    run_command(
        ["yc", "compute", "instance", "stop", "--name", name], timeout=NODE_COMMAND_TIMEOUT_S
    )


def start_node(name: str) -> None:
    run_command(
        ["yc", "compute", "instance", "start", "--name", name], timeout=NODE_COMMAND_TIMEOUT_S
    )
