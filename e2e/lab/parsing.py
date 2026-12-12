"""Парсеры вывода Redis/Valkey и Sentinel.

Всё, что сценарий или адаптер получает из `redis-cli`, проходит через эти
функции. Поэтому формат ответа зафиксирован тестами, а не проверяется глазами
на стенде.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .models import Node


def _nonempty_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def parse_sentinel_master(text: str) -> tuple[str, int]:
    """`SENTINEL get-master-addr-by-name <group>` → (ip, port).

    redis-cli печатает два элемента массива построчно. Пустой ответ (nil)
    означает, что Sentinel не знает группу — это не «мастер не найден», а
    ошибка стенда, поэтому ValueError.
    """

    lines = [line.strip('"') for line in _nonempty_lines(text)]
    if not lines or lines[0].lower() in {"nil", "(nil)", "null"}:
        raise ValueError("Sentinel не вернул адрес мастера")
    if len(lines) < 2:
        raise ValueError(f"ожидались ip и port, получено: {text!r}")
    ip, port = lines[0], lines[1]
    if not port.isdigit():
        raise ValueError(f"порт не число: {port!r}")
    return ip, int(port)


def parse_sentinel_replicas(text: str) -> list[Node]:
    """`SENTINEL replicas <group>` → реплики мастера.

    Вывод — плоский поток «ключ, значение», блоки разделены повтором `name`.
    """

    fields: dict[str, str] = {}
    blocks: list[dict[str, str]] = []
    pending_key: str | None = None

    for line in _nonempty_lines(text):
        line = line.strip('"')
        if pending_key is None:
            pending_key = line
            continue
        if pending_key == "name" and "name" in fields:
            blocks.append(fields)
            fields = {}
        fields[pending_key] = line
        pending_key = None
    if fields:
        blocks.append(fields)

    replicas: list[Node] = []
    for block in blocks:
        ip = block.get("ip")
        port = block.get("port")
        if not ip or not port or not port.isdigit():
            continue
        replicas.append(Node(pod=block.get("name", ""), ip=ip, port=int(port), role="replica"))
    return replicas


def split_cluster_address(address: str) -> tuple[str, int]:
    """`ip:port@cport,hostname` → (ip, port)."""

    host_part = address.split(",", 1)[0].split("@", 1)[0]
    host, _, port = host_part.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"не разобрать адрес узла: {address!r}")
    return host, int(port)


def parse_slot_ranges(tokens: Iterable[str]) -> list[tuple[int, int]]:
    """Хвост строки `CLUSTER NODES` → диапазоны слотов.

    Мигрирующие слоты (`[1234->-abcd]`) пропускаем: они не принадлежат узлу
    окончательно и в проверке покрытия только мешают.
    """

    ranges: list[tuple[int, int]] = []
    for token in tokens:
        if token.startswith("["):
            continue
        start, sep, end = token.partition("-")
        if not start.isdigit():
            continue
        first = int(start)
        last = int(end) if sep and end.isdigit() else first
        ranges.append((first, last))
    return ranges


def parse_cluster_node_lines(text: str) -> list[tuple[Node, list[tuple[int, int]]]]:
    """`CLUSTER NODES` → узлы вместе с их слотами.

    Строка: id, addr, flags, master, ping, pong, epoch, link, слоты.
    Узлы без адреса (`noaddr`) пропускаем: подключиться к ним нельзя.
    """

    result: list[tuple[Node, list[tuple[int, int]]]] = []
    for line in _nonempty_lines(text):
        parts = line.split()
        if len(parts) < 8:
            continue
        node_id, address, flags = parts[0], parts[1], parts[2]
        flag_set = set(flags.split(","))
        if "noaddr" in flag_set:
            continue
        host, port = split_cluster_address(address)
        role = "master" if "master" in flag_set else "replica" if "slave" in flag_set else "unknown"
        node = Node(pod="", ip=host, port=port, role=role, node_id=node_id)
        result.append((node, parse_slot_ranges(parts[8:])))
    return result


def parse_cluster_nodes(text: str) -> list[Node]:
    """`CLUSTER NODES` → только узлы, без слотов."""

    return [node for node, _ in parse_cluster_node_lines(text)]


def parse_cluster_info(text: str) -> dict[str, str]:
    """`CLUSTER INFO` → словарь ключ-значение без комментариев."""

    info: dict[str, str] = {}
    for line in _nonempty_lines(text):
        if line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        info[key.strip()] = value.strip()
    return info


def parse_info(text: str) -> dict[str, dict[str, str]]:
    """`INFO` → секции: {"server": {"redis_version": "8.12.2", ...}}."""

    sections: dict[str, dict[str, str]] = {}
    current = "default"
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            current = line.lstrip("#").strip().lower()
            sections.setdefault(current, {})
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        sections.setdefault(current, {})[key] = value
    return sections


def parse_ckquorum(text: str) -> bool:
    """`SENTINEL ckquorum` → достижим ли кворум и авторизация failover."""

    lines = _nonempty_lines(text)
    return bool(lines) and lines[0].upper().startswith("OK")


_USABLE_RE = re.compile(r"(\d+)\s+usable", re.IGNORECASE)


def parse_ckquorum_usable(text: str) -> int | None:
    """`SENTINEL ckquorum` → сколько Sentinel считается живыми.

    `OK 3 usable Sentinels` и `NOQUORUM 2 usable Sentinels` несут одно и то же
    число: ответившие Sentinel видны и тогда, когда кворума уже нет.
    """

    match = _USABLE_RE.search(text)
    return int(match.group(1)) if match else None


def parse_wait(text: str) -> int:
    """`WAIT <n> <ms>` → сколько реплик подтвердили запись."""

    lines = _nonempty_lines(text)
    if not lines or not lines[0].isdigit():
        raise ValueError(f"WAIT вернул не число: {text!r}")
    return int(lines[0])


def overlapping_slots(
    slots_by_node: Iterable[tuple[str, Iterable[tuple[int, int]]]],
) -> set[int]:
    """Слоты, которые заявили два разных узла: признак split-brain."""

    owners: dict[int, str] = {}
    conflicts: set[int] = set()
    for node_id, ranges in slots_by_node:
        for first, last in ranges:
            for slot in range(first, last + 1):
                owner = owners.setdefault(slot, node_id)
                if owner != node_id:
                    conflicts.add(slot)
    return conflicts
