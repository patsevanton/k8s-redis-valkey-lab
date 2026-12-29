"""Модели, которыми обмениваются lab, variants и сценарии.

Ни одна из них не знает про конкретный вариант: Sentinel, CLUSTER NODES и
имена контейнеров превращаются в эти структуры внутри адаптеров.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["master", "replica", "unknown"]


@dataclass(frozen=True)
class Pod:
    """Под с данными или Sentinel, как его видит kubectl."""

    name: str
    ip: str
    node: str
    phase: str
    ready: bool
    labels: dict[str, str] = field(default_factory=dict)
    # Namespace нужен копиям одного варианта: имена подов у них совпадают,
    # а drain и отчёт должны различать `...-a/redis-0` и `...-b/redis-0`.
    namespace: str = ""
    # UID отличает пересозданный StatefulSet-под с тем же именем.
    uid: str = ""


@dataclass(frozen=True)
class Node:
    """Узел данных: под, его адрес и роль в текущей топологии."""

    pod: str
    ip: str
    port: int = 6379
    role: Role = "unknown"
    node_id: str = ""

    @property
    def address(self) -> str:
        return f"{self.ip}:{self.port}"


@dataclass(frozen=True)
class PodReturnState:
    """Состояние пересозданного пода на пути возврата в кластер.

    Для Sentinel ожидается `role:slave` и `master_link_status:up`, для
    кластера — запись replica в `CLUSTER NODES` и `cluster_slots_fail:0`.
    У valkey-operator после failback под может снова стать primary: это
    отличимо от одиночного мастера без слотов и считается возвратом.
    """

    pod: str
    expected_role: str
    returned: bool
    exists: bool = False
    phase: str | None = None
    ready: bool | None = None
    ip: str | None = None
    node: str | None = None
    role: str = "unknown"
    master_link_status: str | None = None
    replication: dict[str, str] = field(default_factory=dict)
    replication_raw: str = ""
    cluster_node: dict[str, Any] | None = None
    cluster_nodes: str = ""
    cluster_info: dict[str, str] = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True)
class Health:
    """Структура вместо строки: сценарии сравнивают поля, не парсят CLI.

    Для Sentinel заполняются quorum/quorum_expected/master_agreement,
    для кластера — cluster_state/slots_assigned/slots_fail/known_nodes.
    """

    kind: Literal["sentinel", "cluster"]
    ready: bool
    quorum: int | None = None
    quorum_expected: int | None = None
    master: tuple[str, int] | None = None
    master_agreement: bool | None = None
    ckquorum_ok: bool | None = None
    ckquorum_usable: int | None = None
    cluster_state: str | None = None
    slots_assigned: int | None = None
    slots_fail: int | None = None
    known_nodes: int | None = None


class LabError(RuntimeError):
    """Ошибка стенда или варианта, которую сценарий показывает как есть."""


@dataclass(frozen=True)
class Placement:
    """Где стоит под данных: зона и роль в текущей топологии."""

    pod: str
    zone: str
    role: Role


def zone_spread_errors(
    placement: list[Placement], *, kind: Literal["sentinel", "cluster"]
) -> list[str]:
    """Проверить раскладку до замера: иначе отказ зоны проверяет лотерею.

    У Sentinel-схемы все поды данных должны стоять в разных зонах, иначе
    потеря зоны уносит кворум. У кластера в разных зонах должны стоять
    мастера: два мастера в одной зоне — это отказ всего кластера, а не
    деградация одного шарда.
    """

    if not placement:
        return ["нет подов с данными"]
    errors = [f"у пода {item.pod} не определена зона" for item in placement if not item.zone]
    if kind == "cluster":
        checked = [item for item in placement if item.role == "master"]
        if not checked:
            errors.append("в раскладке нет мастеров")
    else:
        checked = placement

    by_zone: dict[str, list[str]] = {}
    for item in checked:
        if item.zone:
            by_zone.setdefault(item.zone, []).append(item.pod)
    for zone, pods in sorted(by_zone.items()):
        if len(pods) > 1:
            what = "мастеров" if kind == "cluster" else "подов"
            errors.append(f"в зоне {zone} несколько {what}: {', '.join(pods)}")
    return errors
