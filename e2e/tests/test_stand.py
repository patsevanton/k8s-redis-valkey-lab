"""Разрушительные сценарии запускаются только по явному разрешению."""

from __future__ import annotations

import pytest

from lab.stand import (
    DESTRUCTIVE_ENV,
    StandError,
    assert_destructive_allowed,
    destructive_allowed,
)


def test_destructive_denied_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DESTRUCTIVE_ENV, raising=False)
    assert destructive_allowed() is False
    with pytest.raises(StandError, match=DESTRUCTIVE_ENV):
        assert_destructive_allowed("drain")


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_destructive_allowed_by_opt_in(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(DESTRUCTIVE_ENV, value)
    assert destructive_allowed() is True
    assert_destructive_allowed("drain")


@pytest.mark.parametrize("value", ["", "0", "false", "no", "maybe"])
def test_destructive_rejects_other_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(DESTRUCTIVE_ENV, value)
    assert destructive_allowed() is False
    with pytest.raises(StandError):
        assert_destructive_allowed("drain")
