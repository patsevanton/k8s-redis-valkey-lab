"""Writer: монотонный счётчик, подтверждение через WAIT и учёт потерь.

Writer не знает, куда пишет: клиент приходит фабрикой `connect()`. Поэтому
ядро проверяется на фейковом клиенте, а на стенде та же фабрика поднимает
port-forward к текущему мастеру и переподключается после failover.
"""

from __future__ import annotations

import socket
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

# Хеш-тег держит все ключи в одном слоте: у кластерных вариантов запись
# иначе получает MOVED при каждом переходе через границу слота. Один слот —
# это один шард, и сценарий отказа мастера проверяет ровно его.
KEY_PREFIX = "{lab}:k:"


def key_prefix_for(copy: str | None) -> str:
    """Префикс ключей копии: разные хеш-теги у `a` и `b`.

    Копии одного варианта стоят в разных namespace и не видят ключи друг
    друга и так, но тег в ключе нужен сценарию сосуществования: он проверяет,
    что запись в `a` не появилась в `b` и что кластер разложил ключи копий по
    своим слотам.
    """

    return f"{{lab-{copy}}}:k:" if copy else KEY_PREFIX


class RedisLike(Protocol):
    def set(self, name: str, value: str) -> Any: ...

    def wait(self, num_replicas: int, timeout: int) -> int: ...


class Committed:
    """Непрерывный префикс подтверждённых записей.

    Четыре потока подтверждают записи вразнобой: `WAIT` для seq=11 может
    вернуться раньше, чем для seq=10. Watermark — максимальный seq, для
    которого подтверждены все записи до него включительно.
    """

    def __init__(self) -> None:
        self._acked: set[int] = set()
        self._watermark = 0
        self._lock = threading.Lock()

    def ack(self, seq: int) -> None:
        with self._lock:
            self._acked.add(seq)
            while self._watermark + 1 in self._acked:
                self._acked.discard(self._watermark + 1)
                self._watermark += 1

    @property
    def watermark(self) -> int:
        with self._lock:
            return self._watermark

    @property
    def gaps(self) -> int:
        """Сколько записей подтверждено, но ждёт закрытия дырки в префиксе."""

        with self._lock:
            return len(self._acked)


def classify_error(exc: BaseException) -> str:
    """Ошибка записи → метка для отчёта.

    Смотрим и тип, и текст: redis-py кидает `ResponseError` на всё, а код
    причины (`READONLY`, `MOVED`, `CLUSTERDOWN`) приходит только строкой.
    """

    text = f"{type(exc).__name__}: {exc}".upper()
    for marker in ("READONLY", "MOVED", "ASK", "CLUSTERDOWN", "TRYAGAIN", "LOADING", "NOPERM"):
        if marker in text:
            return marker
    if "TIMEOUT" in text:
        return "timeout"
    if "CONNECTION" in text or "BROKENPIPE" in text or "EOF" in text:
        return "connection"
    return type(exc).__name__


@dataclass
class WriterStats:
    sent: int = 0
    confirmed: int = 0
    errors: Counter[str] = field(default_factory=Counter)
    duration_s: float = 0.0
    last_confirm_at: float | None = None
    # Сколько раз запись возобновлялась после ошибки соединения: сценарий
    # считает от этого числа первую успешную запись после отказа мастера.
    resumes: int = 0
    committed: Committed = field(default_factory=Committed)

    @property
    def rate_per_s(self) -> float:
        return self.sent / self.duration_s if self.duration_s > 0 else 0.0

    def summary(self) -> dict[str, Any]:
        return {
            "writes_sent": self.sent,
            "writes_confirmed": self.confirmed,
            "write_rate_per_s": round(self.rate_per_s, 1),
            "errors": dict(self.errors),
        }


def build_value(seq: int, payload_bytes: int, *, host: str | None = None) -> str:
    """Значение фиксированного размера: seq, pod, timestamp и добивка."""

    host = host or socket.gethostname()
    head = f"{seq}|{host}|{time.time():.3f}|"
    if len(head) >= payload_bytes:
        return head[:payload_bytes]
    return head + "x" * (payload_bytes - len(head))


def parse_seq(value: str | bytes) -> int | None:
    if isinstance(value, bytes):
        value = value.decode()
    first, _, _ = value.partition("|")
    return int(first) if first.isdigit() else None


class Writer:
    def __init__(
        self,
        connect: Callable[[], RedisLike],
        *,
        payload_bytes: int = 20_000,
        threads: int = 4,
        wait_replicas: int = 1,
        wait_timeout_ms: int = 1000,
        key_prefix: str = KEY_PREFIX,
    ) -> None:
        if threads < 1:
            raise ValueError("нужен хотя бы один поток")
        self._connect = connect
        self._payload_bytes = payload_bytes
        self._threads = threads
        self._wait_replicas = wait_replicas
        self._wait_timeout_ms = wait_timeout_ms
        self._key_prefix = key_prefix
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._seq = 0
        self.stats = WriterStats()

    def next_seq(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _worker(self) -> None:
        client: RedisLike | None = None
        seq = self.next_seq()
        # Ошибка была, а подтверждения после неё ещё не было. Взводим флаг на
        # любой ошибке и снимаем на первой подтверждённой записи: это и есть
        # возобновление записи после отказа, его ждёт сценарий.
        saw_error = False
        while not self._stop.is_set():
            if client is None:
                try:
                    client = self._connect()
                except Exception as exc:  # noqa: BLE001 — на стенде причины разные
                    saw_error = True
                    self._count_error(exc)
                    time.sleep(0.2)
                    continue
            try:
                client.set(f"{self._key_prefix}{seq}", build_value(seq, self._payload_bytes))
                with self._lock:
                    self.stats.sent += 1
                confirmed = client.wait(self._wait_replicas, self._wait_timeout_ms)
            except Exception as exc:  # noqa: BLE001
                saw_error = True
                self._count_error(exc)
                client = None
                continue
            if confirmed >= self._wait_replicas:
                self.stats.committed.ack(seq)
                with self._lock:
                    self.stats.confirmed = self.stats.committed.watermark
                    self.stats.last_confirm_at = time.time()
                    if saw_error:
                        self.stats.resumes += 1
                        saw_error = False
                seq = self.next_seq()
            else:
                # Запись прошла, но реплика её не подтвердила: повторяем тот же
                # seq, иначе непрерывный префикс подтверждений останется с дыркой.
                self._count_error_name("WAIT")

    def _count_error(self, exc: BaseException) -> None:
        self._count_error_name(classify_error(exc))

    def _count_error_name(self, name: str) -> None:
        with self._lock:
            self.stats.errors[name] += 1

    def run(self, duration_s: float, *, join_timeout_s: float = 30) -> WriterStats:
        started = time.monotonic()
        workers = [
            threading.Thread(target=self._worker, name=f"writer-{i}", daemon=True)
            for i in range(self._threads)
        ]
        for worker in workers:
            worker.start()
        try:
            self._stop.wait(duration_s)
        finally:
            self._stop.set()
            for worker in workers:
                worker.join(timeout=join_timeout_s)
        self.stats.duration_s = time.monotonic() - started
        self.stats.confirmed = self.stats.committed.watermark
        return self.stats

    def stop(self) -> None:
        self._stop.set()


def collect_present(client: Any, *, prefix: str = KEY_PREFIX, batch: int = 1000) -> set[int]:
    """Прочитать, какие seq реально лежат на узле (SCAN + MGET)."""

    present: set[int] = set()
    batch_keys: list[str] = []
    for key in client.scan_iter(match=f"{prefix}*", count=batch):
        batch_keys.append(key)
        if len(batch_keys) >= batch:
            present |= _mget_seqs(client, batch_keys)
            batch_keys = []
    if batch_keys:
        present |= _mget_seqs(client, batch_keys)
    return present


def read_present(kube: Any, nodes: Iterable[Any], *, prefix: str = KEY_PREFIX) -> set[int]:
    """Собрать seq со всех узлов данных: у кластера ключи разложены по шардам."""

    import redis as redis_py

    present: set[int] = set()
    for node in nodes:
        with kube.port_forward(node.pod, node.port) as local_port:
            client = redis_py.Redis(
                host="127.0.0.1", port=local_port, socket_timeout=10, decode_responses=True
            )
            try:
                present |= collect_present(client, prefix=prefix)
            finally:
                client.close()
    return present


def _mget_seqs(client: Any, keys: Iterable[str]) -> set[int]:
    keys = list(keys)
    values = client.mget(keys)
    return {seq for value in values if value is not None and (seq := parse_seq(value)) is not None}
