"""Writer: монотонный счётчик, подтверждение после WAIT, учёт ошибок."""

from __future__ import annotations

import threading

import pytest

from lab.workload import (
    KEY_PREFIX,
    Committed,
    Writer,
    build_value,
    classify_error,
    collect_present,
    key_prefix_for,
    parse_seq,
)


class FakeClient:
    def __init__(self, *, confirmed: int = 1, fail_first: int = 0, error: str = "READONLY") -> None:
        self.confirmed = confirmed
        self.fail_first = fail_first
        self.error = error
        self.writes: dict[str, str] = {}
        self.calls = 0
        self._lock = threading.Lock()

    def set(self, name: str, value: str) -> None:
        self.writes[name] = value

    def wait(self, num_replicas: int, timeout: int) -> int:
        with self._lock:
            self.calls += 1
            if self.calls <= self.fail_first:
                raise RuntimeError(f"-{self.error} You can't write against a read only replica")
        return self.confirmed

    def scan_iter(self, match: str, count: int = 1000) -> list[str]:
        return [key for key in self.writes if key.startswith(match.rstrip("*"))]

    def mget(self, keys: list[str]) -> list[str | None]:
        return [self.writes.get(key) for key in keys]


def test_committed_watermark_with_out_of_order_acks() -> None:
    committed = Committed()
    committed.ack(2)
    assert committed.watermark == 0
    committed.ack(1)
    assert committed.watermark == 2
    committed.ack(3)
    committed.ack(5)
    assert committed.watermark == 3
    assert committed.gaps == 1


def test_build_and_parse_value() -> None:
    value = build_value(42, 100, host="redis-cloudpirates-0")
    assert len(value) == 100
    assert value.startswith("42|redis-cloudpirates-0|")
    assert parse_seq(value) == 42
    assert parse_seq("not-a-seq|x") is None


def test_writer_counts_confirmed_only_after_wait() -> None:
    client = FakeClient(confirmed=1)
    writer = Writer(lambda: client, threads=1, wait_timeout_ms=50)
    stats = writer.run(0.2)
    assert stats.sent > 0
    assert stats.confirmed == stats.sent
    assert stats.errors == {}
    assert stats.rate_per_s > 0


def test_writer_does_not_confirm_without_replica() -> None:
    client = FakeClient(confirmed=0)
    writer = Writer(lambda: client, threads=1, wait_timeout_ms=50)
    stats = writer.run(0.2)
    assert stats.sent > 0
    assert stats.confirmed == 0
    assert stats.errors["WAIT"] > 0


def test_writer_classifies_errors_per_type() -> None:
    client = FakeClient(fail_first=3, error="CLUSTERDOWN")
    writer = Writer(lambda: client, threads=1, wait_timeout_ms=50)
    stats = writer.run(0.2)
    assert stats.errors["CLUSTERDOWN"] >= 1


def test_writer_reconnects_after_error() -> None:
    connects = 0

    def connect() -> FakeClient:
        nonlocal connects
        connects += 1
        return FakeClient(confirmed=1, fail_first=1 if connects == 1 else 0)

    writer = Writer(connect, threads=1, wait_timeout_ms=50)
    stats = writer.run(0.2)
    assert connects > 1
    assert stats.confirmed > 0
    assert stats.resumes >= 1


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("-MOVED 1234 10.0.0.1:6379", "MOVED"),
        ("-READONLY You can't write against a read only replica.", "READONLY"),
        ("-CLUSTERDOWN The cluster is down", "CLUSTERDOWN"),
        ("Timeout reading from socket", "timeout"),
        ("Connection reset by peer", "connection"),
        ("-NOPERM this user has no permissions", "NOPERM"),
    ],
)
def test_classify_error(message: str, expected: str) -> None:
    assert classify_error(RuntimeError(message)) == expected


def test_collect_present_reads_only_confirmed_range() -> None:
    client = FakeClient()
    for seq in (1, 2, 4):
        client.set(f"{KEY_PREFIX}{seq}", build_value(seq, 40))
    assert collect_present(client) == {1, 2, 4}


def test_key_prefix_keeps_every_key_in_one_slot() -> None:
    """Без общего хеш-тега кластер отвечает MOVED на каждый второй ключ."""

    from redis.crc import key_slot

    slots = {key_slot(f"{KEY_PREFIX}{seq}".encode()) for seq in range(1, 101)}
    assert len(slots) == 1, slots


def test_copy_key_prefix_keeps_copies_in_different_slots() -> None:
    """У копий разные хеш-теги: ключи `a` и `b` не смешиваются в одном слоте."""

    from redis.crc import key_slot

    first = key_prefix_for("a")
    second = key_prefix_for("b")
    assert first == "{lab-a}:k:"
    assert second == "{lab-b}:k:"
    assert key_slot(first.encode()) != key_slot(second.encode())
    # Без копии префикс прежний: старые прогоны и README остаются валидными.
    assert key_prefix_for(None) == KEY_PREFIX
    for prefix in (first, second):
        assert len({key_slot(f"{prefix}{seq}".encode()) for seq in range(1, 101)}) == 1
