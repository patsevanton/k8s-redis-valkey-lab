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

import json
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


def _folder_args() -> list[str]:
    """`--folder-id` из `YC_FOLDER_ID`, если переменная задана.

    Профиль `yc` может указывать на другой каталог, и тогда команды по имени
    инстанса не находят узел стенда (так и упал прогон 2026-12-13).
    """

    folder_id = os.environ.get("YC_FOLDER_ID", "").strip()
    return ["--folder-id", folder_id] if folder_id else []


def instance_id_and_status(name: str) -> tuple[str, str]:
    payload = json.loads(
        run_command(
            ["yc", "compute", "instance", "get", "--name", name, "--format", "json"]
            + _folder_args()
        )
    )
    return payload["id"], payload.get("status", "")


def stop_node(name: str) -> None:
    """Погасить узел через `yc compute instance stop`.

    Имя узла Kubernetes в managed-кластере совпадает с именем инстанса;
    если оно не совпало, `yc` вернёт ошибку и сценарий упадёт, а не измерит
    чужой узел. Каталог берётся из `YC_FOLDER_ID`, если переменная задана:
    профиль `yc` может указывать на другой каталог, и тогда `--name` не
    находит инстанс стенда (так и упал прогон 2026-12-13).

    Остановить узел Managed K8s через Instance Group нельзя: API отвечает
    «entity management is only allowed to managed-kubernetes.nodeGroup».
    Поэтому инстанс гасится напрямую, а группа через несколько минут сама
    возвращает его в RUNNING — это и есть поведение платформы, которое
    сценарий измеряет.
    """

    instance_id, status = instance_id_and_status(name)
    if status == "STOPPED":
        return
    run_command(
        ["yc", "compute", "instance", "stop", "--id", instance_id],
        timeout=NODE_COMMAND_TIMEOUT_S,
    )


def start_node(name: str) -> None:
    """Поднять узел обратно, если он всё ещё выключен.

    Уже работающий инстанс — не ошибка: у Managed K8s группа возвращает узел
    в RUNNING сама, и к моменту восстановления он может быть уже поднят.
    """

    instance_id, status = instance_id_and_status(name)
    if status == "RUNNING":
        return
    run_command(
        ["yc", "compute", "instance", "start", "--id", instance_id],
        timeout=NODE_COMMAND_TIMEOUT_S,
    )
