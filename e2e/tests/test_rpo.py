"""RPO: потеря считается по непрерывному префиксу подтверждённых записей."""

from __future__ import annotations

import pytest

from lab.rpo import loss_window_s, measure


def test_no_loss() -> None:
    loss = measure(100, range(1, 101))
    assert loss.lost == 0
    assert loss.missing == 0
    assert loss.max_missing_seq is None
    assert loss.within(0)


def test_tail_loss() -> None:
    loss = measure(100, range(1, 91))
    assert loss.confirmed_max == 100
    assert loss.present_max == 90
    assert loss.lost == 10
    assert loss.tail_gap == 10
    assert loss.max_missing_seq == 100
    assert not loss.within(5)


def test_gap_inside_prefix_counts_as_loss() -> None:
    present = list(range(1, 101))
    present.remove(50)
    loss = measure(100, present)
    assert loss.lost == 1
    assert loss.max_missing_seq == 50
    assert loss.present_max == 100


def test_writes_after_watermark_ignored() -> None:
    loss = measure(100, [*range(1, 101), 101, 102])
    assert loss.lost == 0


def test_nothing_present() -> None:
    loss = measure(1000, [])
    assert loss.lost == 1000
    assert loss.present_max == 0
    assert loss.max_missing_seq == 1000


def test_negative_confirmed_rejected() -> None:
    with pytest.raises(ValueError):
        measure(-1, [])


def test_loss_window() -> None:
    assert loss_window_s(10, 100.0) == pytest.approx(0.1)
    assert loss_window_s(10, 0.0) is None
