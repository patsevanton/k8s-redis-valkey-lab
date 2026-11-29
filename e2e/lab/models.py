"""Модели, которыми обмениваются lab, variants и сценарии.

Ни одна из них не знает про конкретный вариант: Sentinel, CLUSTER NODES и
имена контейнеров превращаются в эти структуры внутри адаптеров.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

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
    cluster_state: str | None = None
    slots_assigned: int | None = None
    slots_fail: int | None = None
    known_nodes: int | None = None


class LabError(RuntimeError):
    """Ошибка стенда или варианта, которую сценарий показывает как есть."""
