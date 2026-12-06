"""Проверка раскладки до замера: без неё отказ зоны проверяет лотерею."""

from __future__ import annotations

import json

from lab.cluster import Kube
from lab.models import Placement, zone_spread_errors


def test_sentinel_accepts_one_pod_per_zone() -> None:
    placement = [
        Placement("redis-0", "a", "master"),
        Placement("redis-1", "d", "replica"),
        Placement("redis-2", "e", "replica"),
    ]
    assert zone_spread_errors(placement, kind="sentinel") == []


def test_sentinel_rejects_two_pods_in_one_zone() -> None:
    placement = [
        Placement("redis-0", "a", "master"),
        Placement("redis-1", "a", "replica"),
        Placement("redis-2", "d", "replica"),
    ]
    errors = zone_spread_errors(placement, kind="sentinel")
    assert errors == ["в зоне a несколько подов: redis-0, redis-1"]


def test_cluster_checks_masters_not_replicas() -> None:
    placement = [
        Placement("leader-0", "a", "master"),
        Placement("follower-0", "a", "replica"),
        Placement("leader-1", "d", "master"),
        Placement("follower-1", "d", "replica"),
        Placement("leader-2", "e", "master"),
        Placement("follower-2", "e", "replica"),
    ]
    assert zone_spread_errors(placement, kind="cluster") == []


def test_cluster_rejects_two_masters_in_one_zone() -> None:
    placement = [
        Placement("leader-0", "a", "master"),
        Placement("leader-1", "a", "master"),
        Placement("leader-2", "d", "master"),
    ]
    errors = zone_spread_errors(placement, kind="cluster")
    assert errors == ["в зоне a несколько мастеров: leader-0, leader-1"]


def test_missing_zone_is_an_error() -> None:
    placement = [Placement("redis-0", "", "master")]
    assert zone_spread_errors(placement, kind="sentinel") == [
        "у пода redis-0 не определена зона"
    ]


def test_empty_placement_is_an_error() -> None:
    assert zone_spread_errors([], kind="cluster") == ["нет подов с данными"]


def test_node_zones_reads_zone_label() -> None:
    nodes = {
        "items": [
            {
                "metadata": {
                    "name": "node-a",
                    "labels": {"topology.kubernetes.io/zone": "ru-central1-a"},
                }
            },
            {"metadata": {"name": "node-b", "labels": {}}},
        ]
    }
    kube = Kube(runner=lambda args, timeout=None: json.dumps(nodes))
    assert kube.node_zones() == {"node-a": "ru-central1-a"}
