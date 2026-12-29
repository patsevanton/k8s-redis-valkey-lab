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
import time
from collections.abc import Callable

from .cluster import Kube, run_command
from .models import LabError

DESTRUCTIVE_ENV = "E2E_ALLOW_DESTRUCTIVE"
DNS_MATRIX_ENV = "E2E_DNS_MATRIX"
# Остановка и запуск узла в Yandex Cloud идут через API: 10 минут — потолок
# на случай очереди операций, а не ожидаемое время.
NODE_COMMAND_TIMEOUT_S = 600.0

_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Taint-и, которые облачный и node-контроллеры оставляют на вернувшемся после
# остановки узле. Пока они висят, новые поды CoreDNS, NodeLocal DNSCache и
# вариантов на узел не садятся, и следующая ячейка меряет уже не ту
# платформу.
STALE_NODE_TAINTS = (
    "node.cloudprovider.kubernetes.io/shutdown",
    "node.kubernetes.io/unreachable",
    "node.kubernetes.io/not-ready",
)
STALE_POD_CLEANUP_ATTEMPTS = 3
STALE_POD_CLEANUP_INTERVAL_S = 2.0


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
    инстанса не находят узел стенда.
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


def stop_node(name: str, *, on_start: Callable[[], None] | None = None) -> dict:
    """Погасить узел через `yc compute instance stop` и вернуть метки вызова.

    Имя узла Kubernetes в managed-кластере совпадает с именем инстанса;
    если оно не совпало, `yc` вернёт ошибку и сценарий упадёт, а не измерит
    чужой узел. Каталог берётся из `YC_FOLDER_ID`, если переменная задана:
    профиль `yc` может указывать на другой каталог, и тогда `--name` не
    находит инстанс стенда.

    Остановить узел Managed K8s через Instance Group нельзя: API отвечает
    «entity management is only allowed to managed-kubernetes.nodeGroup».
    Поэтому инстанс гасится напрямую, а группа через несколько минут сама
    возвращает его в RUNNING — это и есть поведение платформы, которое
    сценарий измеряет.

    Возвращаются монотонные метки начала и конца именно вызова `stop`
    (`started`, `finished`): по ним сценарий считает длительность остановки
    ВМ и время от начала вызова до удаления endpoint. Проверка статуса до
    вызова в длительность не входит.
    """

    instance_id, status = instance_id_and_status(name)
    if status == "STOPPED":
        now = time.monotonic()
        return {
            "instance_id": instance_id,
            "status_before": status,
            "called": False,
            "started": now,
            "finished": now,
            "duration_s": 0.0,
        }
    started = time.monotonic()
    if on_start is not None:
        # T0 сценария — начало именно вызова `yc compute instance stop`.
        # Колбэк позволяет запустить фоновые наблюдатели до возврата
        # команды, которая блокирует поток на десятки секунд.
        on_start()
    run_command(
        ["yc", "compute", "instance", "stop", "--id", instance_id],
        timeout=NODE_COMMAND_TIMEOUT_S,
    )
    finished = time.monotonic()
    return {
        "instance_id": instance_id,
        "status_before": status,
        "called": True,
        "started": started,
        "finished": finished,
        "duration_s": round(finished - started, 3),
    }


def start_node(name: str) -> None:
    """Поднять узел обратно, если он всё ещё выключен.

    Уже работающий или запускающийся инстанс — не ошибка: у Managed K8s
    группа возвращает узел в RUNNING сама, и к моменту восстановления он
    может быть уже поднят или в состоянии STARTING.
    """

    instance_id, status = instance_id_and_status(name)
    if status in {"RUNNING", "STARTING"}:
        return
    run_command(
        ["yc", "compute", "instance", "start", "--id", instance_id],
        timeout=NODE_COMMAND_TIMEOUT_S,
    )


def cleanup_stale_pods(
    kube: Kube,
    *,
    attempts: int = STALE_POD_CLEANUP_ATTEMPTS,
    interval_s: float = STALE_POD_CLEANUP_INTERVAL_S,
) -> dict:
    """Удалить поды `ContainerStatusUnknown` и проверить, что они исчезли.

    После остановки узла контроллеры пересоздают поды, а прежние остаются в
    API с этим статусом: kubelet остановленной ВМ удаление не подтвердил. За
    серию ячеек DNS-матрицы таких подов накопилось больше тысячи, и CoreDNS
    с StatefulSet видели лишние мёртвые поды. Удаление идёт пакетом на
    namespace с `--force --grace-period=0 --wait=false`, затем список
    перечитывается: `ok` — это проверка, что подов со статусом
    `ContainerStatusUnknown` больше нет.
    """

    before = kube.stale_unknown_pods()
    remaining = before
    errors: list[str] = []
    total_attempts = max(1, attempts)
    for attempt in range(total_attempts):
        if not remaining:
            break
        by_namespace: dict[str, list[str]] = {}
        for pod in remaining:
            by_namespace.setdefault(pod.namespace, []).append(pod.name)
        attempt_errors: list[str] = []
        for namespace, names in sorted(by_namespace.items()):
            try:
                kube.with_namespace(namespace).delete_pods(
                    names,
                    wait=False,
                    grace=0,
                    force=True,
                    ignore_not_found=True,
                )
            except LabError as exc:
                attempt_errors.append(f"{namespace}: {exc}")
        errors = attempt_errors
        remaining = kube.stale_unknown_pods()
        if remaining and attempt + 1 < total_attempts:
            time.sleep(interval_s)
    return {
        "stale_pods_before": len(before),
        "stale_pods_after": len(remaining),
        "stale_pods_remaining": [f"{pod.namespace}/{pod.name}" for pod in remaining[:20]],
        "errors": errors[:20],
        "ok": not remaining,
    }


def cleanup_node_taints(kube: Kube, node: str) -> dict:
    """Снять оставшиеся taint-и вернувшегося узла и проверить их список."""

    before = kube.node_taints(node)
    stale_before = [key for key in before if key in STALE_NODE_TAINTS]
    removed = kube.remove_node_taints(node, STALE_NODE_TAINTS)
    after = kube.node_taints(node)
    stale_after = [key for key in after if key in STALE_NODE_TAINTS]
    return {
        "node": node,
        "node_taints_before": before,
        "stale_taints_before": stale_before,
        "stale_taints_removed": removed,
        "stale_taints_after": stale_after,
        "node_taints_after": after,
        "ok": not stale_after,
    }


def cleanup_after_node_return(kube: Kube, node: str) -> dict:
    """Проверка и очистка стенда после возврата остановленного узла.

    Сначала удаляются мёртвые поды `ContainerStatusUnknown`, затем снимаются
    оставшиеся taint-и: без этого новый под CoreDNS или NodeLocal DNSCache не
    сядет на вернувшийся узел, а старые мёртвые поды помешают проверке
    готовности. Результат — счётчики до/после и `ok` для проверки в сценарии.
    """

    pods = cleanup_stale_pods(kube)
    taints = cleanup_node_taints(kube, node)
    return {
        "stale_pods": pods,
        "node_taints": taints,
        "ok": pods["ok"] and taints["ok"],
    }
