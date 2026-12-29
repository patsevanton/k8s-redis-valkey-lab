"""Помощники сценария отказа узла: план, события и восстановление пода."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from lab.dns import NodeSample
from lab.models import LabError
from scenarios.test_node_failure import (
    _event_matches,
    _failover_priorities,
    _multi_attach_events,
    _node_timeline,
    _operator_orientations,
    _parse_rfc3339,
)


def test_parse_rfc3339_with_fraction() -> None:
    assert _parse_rfc3339("2026-12-29T05:00:00.123456Z") == datetime(
        2026, 12, 29, 5, 0, 0, 123456, tzinfo=UTC
    )


def test_operator_orientations_keep_one_master_per_zone() -> None:
    pairs = [
        ("shard0-a", "shard0-d"),
        ("shard1-d", "shard1-f"),
        ("shard2-f", "shard2-a"),
    ]
    pod_zone = {
        "shard0-a": "a",
        "shard0-d": "d",
        "shard1-d": "d",
        "shard1-f": "f",
        "shard2-f": "f",
        "shard2-a": "a",
    }

    assert _operator_orientations(pairs, pod_zone) == [
        ("shard0-a", "shard1-d", "shard2-f"),
        ("shard0-d", "shard1-f", "shard2-a"),
    ]


def test_operator_orientations_fail_without_zone_spread() -> None:
    pairs = [("a", "d"), ("b", "e"), ("c", "f")]
    pod_zone = {
        "a": "a",
        "d": "d",
        "b": "a",
        "e": "d",
        "c": "a",
        "f": "d",
    }
    with pytest.raises(LabError, match="раскладки"):
        _operator_orientations(pairs, pod_zone)


class FakeEventsKube:
    def __init__(self, items: list[dict]) -> None:
        self.payload = {"items": items}

    def get_raw(self, path: str) -> str:
        assert path == "/api/v1/events"
        return json.dumps(self.payload)


def test_multi_attach_uses_recurrence_inside_window() -> None:
    t0 = datetime(2026, 12, 29, 5, 0, 0, tzinfo=UTC)
    item = {
        "reason": "FailedAttachVolume",
        "message": "Multi-Attach error for volume pvc-1",
        "firstTimestamp": (t0 - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lastTimestamp": (t0 + timedelta(seconds=17)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "involvedObject": {"kind": "Pod", "name": "redis-0", "namespace": "lab"},
    }
    events, error = _multi_attach_events(FakeEventsKube([item]), t0)

    assert error is None
    assert [event["t_s"] for event in events] == [17.0]
    assert events[0]["object_name"] == "redis-0"


def test_multi_attach_ignores_only_old_events() -> None:
    t0 = datetime(2026, 12, 29, 5, 0, 0, tzinfo=UTC)
    item = {
        "reason": "FailedAttachVolume",
        "message": "Multi-Attach error for volume pvc-1",
        "firstTimestamp": (t0 - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lastTimestamp": (t0 - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    events, error = _multi_attach_events(FakeEventsKube([item]), t0)

    assert error is None
    assert events == []


def test_event_matches_pod_or_claim() -> None:
    by_pod = {"object_name": "redis-0", "message": "Multi-Attach error"}
    by_claim = {
        "object_name": "pvc-123",
        "message": "Multi-Attach error for volume pvc-123",
    }
    assert _event_matches(by_pod, "redis-0", [])
    assert _event_matches(by_claim, "redis-0", ["pvc-123"])
    assert not _event_matches(by_claim, "redis-0", [])
    assert not _event_matches(
        {"object_name": "redis-1", "message": "Multi-Attach error"}, "redis-0", []
    )


class FakeNodeWatch:
    def __init__(self, samples: list[NodeSample]) -> None:
        self._samples = samples

    def transitions(self) -> list[NodeSample]:
        return list(self._samples)


def test_node_timeline_marks_not_ready_unknown_and_return() -> None:
    t0 = 100.0
    samples = [
        NodeSample(99.0, "True", None, (), False),
        NodeSample(110.0, "False", "NodeStatusUnknown", ("node.kubernetes.io/unreachable",), False),
        NodeSample(170.0, "Unknown", "NodeStatusUnknown", ("node.kubernetes.io/unreachable",), False),
        NodeSample(300.0, "True", "KubeletReady", (), False),
    ]
    timeline = _node_timeline(FakeNodeWatch(samples), t0)  # type: ignore[arg-type]

    assert timeline["t_not_ready_s"] == 10.0
    assert timeline["t_node_unknown_s"] == 70.0
    assert timeline["t_node_ready_return_s"] == 200.0


def test_failover_priorities_prefer_target() -> None:
    priorities = _failover_priorities(
        ["redis-cloudpirates-0", "redis-cloudpirates-1", "redis-cloudpirates-2"],
        "redis-cloudpirates-1",
    )

    assert priorities["redis-cloudpirates-1"] == 1
    assert priorities["redis-cloudpirates-0"] == 1000
    assert priorities["redis-cloudpirates-2"] == 1000
