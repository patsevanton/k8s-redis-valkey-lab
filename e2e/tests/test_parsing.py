"""Парсеры: формат ответов redis-cli зафиксирован на образцах со стенда."""

from __future__ import annotations

import pytest

from lab.parsing import (
    overlapping_slots,
    parse_ckquorum,
    parse_cluster_info,
    parse_cluster_node_lines,
    parse_cluster_nodes,
    parse_info,
    parse_sentinel_master,
    parse_sentinel_replicas,
    parse_wait,
    split_cluster_address,
)


def test_sentinel_master_addr() -> None:
    assert parse_sentinel_master("10.112.0.5\n6379\n") == ("10.112.0.5", 6379)
    assert parse_sentinel_master('"10.112.0.5"\n"6379"\n') == ("10.112.0.5", 6379)


def test_sentinel_master_addr_fqdn() -> None:
    answer = "redis-cloudpirates-0.redis-cloudpirates-headless.redis-valkey-lab.svc.cluster.local\n6379"
    assert parse_sentinel_master(answer) == (
        "redis-cloudpirates-0.redis-cloudpirates-headless.redis-valkey-lab.svc.cluster.local",
        6379,
    )


@pytest.mark.parametrize("answer", ["", "nil", "(nil)", "10.0.0.1"])
def test_sentinel_master_addr_invalid(answer: str) -> None:
    with pytest.raises(ValueError):
        parse_sentinel_master(answer)


def test_sentinel_replicas() -> None:
    answer = """\
name
10.112.0.6:6379
ip
10.112.0.6
port
6379
flags
slave
master-link-status
up
name
10.112.0.7:6379
ip
10.112.0.7
port
6379
flags
slave
master-link-status
up
"""
    replicas = parse_sentinel_replicas(answer)
    assert [node.address for node in replicas] == ["10.112.0.6:6379", "10.112.0.7:6379"]
    assert {node.role for node in replicas} == {"replica"}


CLUSTER_NODES = """\
0a1b2c3d4e5f 10.112.0.10:6379@16379 myself,master - 0 1700000000000 1 connected 0-5460
1a1b2c3d4e5f 10.112.0.11:6379@16379 master - 0 1700000000000 2 connected 5461-10922
2a1b2c3d4e5f 10.112.0.12:6379@16379 master - 0 1700000000000 3 connected 10923-16383
3a1b2c3d4e5f 10.112.0.13:6379@16379 slave 0a1b2c3d4e5f 0 1700000000000 1 connected
4a1b2c3d4e5f 10.112.0.14:6379@16379 slave 1a1b2c3d4e5f 0 1700000000000 2 connected
5a1b2c3d4e5f 10.112.0.15:6379@16379 slave 2a1b2c3d4e5f 0 1700000000000 3 connected
"""


def test_cluster_nodes_roles_and_slots() -> None:
    parsed = parse_cluster_node_lines(CLUSTER_NODES)
    assert len(parsed) == 6
    roles = [node.role for node, _ in parsed]
    assert roles.count("master") == 3 and roles.count("replica") == 3
    first_node, first_slots = parsed[0]
    assert first_node.ip == "10.112.0.10"
    assert first_slots == [(0, 5460)]
    assert parsed[3][1] == []


def test_cluster_nodes_with_hostname_and_migration() -> None:
    line = (
        "aaaa 1.2.3.4:6379@16379,node-0.example master - 0 0 1 connected "
        "0-100 [101->-bbbb] 102"
    )
    (node, slots), = parse_cluster_node_lines(line)
    assert node.address == "1.2.3.4:6379"
    assert slots == [(0, 100), (102, 102)]


def test_cluster_nodes_skips_noaddr() -> None:
    line = "aaaa :0@0 noaddr,fail? master - 0 0 0 disconnected"
    assert parse_cluster_nodes(line) == []


def test_split_cluster_address() -> None:
    assert split_cluster_address("10.0.0.1:6379@16379,host") == ("10.0.0.1", 6379)
    with pytest.raises(ValueError):
        split_cluster_address("10.0.0.1")


def test_cluster_info() -> None:
    text = "# Cluster\r\ncluster_state:ok\r\ncluster_slots_assigned:16384\r\ncluster_slots_fail:0\r\n"
    assert parse_cluster_info(text) == {
        "cluster_state": "ok",
        "cluster_slots_assigned": "16384",
        "cluster_slots_fail": "0",
    }


def test_info_sections() -> None:
    text = "# Server\nredis_version:8.12.1\nmode:standalone\n\n# Replication\nrole:master\n"
    assert parse_info(text) == {
        "server": {"redis_version": "8.12.1", "mode": "standalone"},
        "replication": {"role": "master"},
    }


def test_ckquorum() -> None:
    assert parse_ckquorum("OK 3 usable Sentinels. Quorum and failover authorization can be reached")
    assert not parse_ckquorum("NOQUORUM 1 usable Sentinels. Not enough for quorum")


def test_wait() -> None:
    assert parse_wait("1\n") == 1
    with pytest.raises(ValueError):
        parse_wait("ERR WAIT cannot be used with replica instances")


def test_overlapping_slots_detects_split_brain() -> None:
    assert overlapping_slots([("a", [(0, 10)]), ("b", [(11, 20)])]) == set()
    assert overlapping_slots([("a", [(0, 10)]), ("b", [(5, 20)])]) == set(range(5, 11))
