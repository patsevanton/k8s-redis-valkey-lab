"""Расчёт потери подтверждённых записей (RPO).

Writer подтверждает запись только после `WAIT`, поэтому «подтверждённая»
последовательность — это непрерывный префикс `1..confirmed_max`. Проверяем
именно префикс: дырка внутри него означает потерю не меньшую, чем хвост.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class Loss:
    confirmed_max: int
    present_max: int
    missing: int
    max_missing_seq: int | None

    @property
    def lost(self) -> int:
        """Сколько подтверждённых записей не доехало до уцелевшей реплики.

        Считаем все пропуски внутри подтверждённого префикса, а не только
        хвост: дырка в середине — такая же потеря, и RPO она нарушает.
        """

        return self.missing

    @property
    def tail_gap(self) -> int:
        """Потеря хвоста: подтверждено больше, чем осталось на узле."""

        return self.confirmed_max - self.present_max

    def within(self, limit: int) -> bool:
        """Укладывается ли потеря в допустимый предел (в записях)."""

        return self.lost <= limit


def measure(confirmed_max: int, present: Iterable[int]) -> Loss:
    """Сравнить подтверждённый префикс с тем, что реально лежит на узлах.

    `present` может содержать записи новее `confirmed_max` — их писал writer
    после снятия watermark, для RPO они не важны.
    """

    if confirmed_max < 0:
        raise ValueError("confirmed_max не может быть отрицательным")
    present_set = {seq for seq in present if 0 < seq <= confirmed_max}
    present_max = max(present_set, default=0)
    missing = confirmed_max - len(present_set)
    max_missing: int | None = None
    if missing:
        for seq in range(confirmed_max, 0, -1):
            if seq not in present_set:
                max_missing = seq
                break
    return Loss(
        confirmed_max=confirmed_max,
        present_max=present_max,
        missing=missing,
        max_missing_seq=max_missing,
    )


def loss_window_s(lost: int, rate_per_s: float) -> float | None:
    """Оценить окно потери в секундах по измеренной скорости записи.

    Точных меток времени у потерянных записей нет — их не подтвердили.
    Поэтому окно считается как потеря / скорость; при нулевой скорости
    вернуть нечего.
    """

    if rate_per_s <= 0:
        return None
    return lost / rate_per_s
