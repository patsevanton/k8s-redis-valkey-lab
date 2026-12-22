"""Сетевой partition: writer-цикл, снимки, split-brain, зоны и потеря ключей."""

from __future__ import annotations

import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from lab.models import Node, Pod
from lab.partition import (
    Attempt,
    ClusterObservation,
    InfoObservation,
    NetworkSnapshot,
    ProbeObservation,
    SentinelObservation,
    _collect_data,
    analyze_snapshots,
    choose_isolated_zone,
    classify_attempt_error,
    first_confirmed_after,
    local_first,
    master_change_time,
    measure_partition_loss,
    parse_partition_key,
    parse_writer_log,
    partition_key_prefix,
    partition_run_prefix,
    replication_restored,
    seeds_from_pods,
    sentinel_auth_tokens,
    summarize_snapshot,
    summarize_writer_attempts,
    writer_script,
    zone_pods,
)

RUN_ID = "20261222T000000Z-abcdef"


def _line(
    *,
    zone: str = "ru-central1-a",
    ts: float = 100.0,
    seq: int = 1,
    master: str = "10.0.0.1:6379",
    status: str = "confirmed",
    set_resp: str = "OK",
    wait_resp: str = "1",
    get_resp: str = "1/a/100.0",
    rc: int = 0,
    hint: str = "-",
) -> str:
    return (
        f"E2E|{zone}|{ts}|{seq}|{master}|{status}|{set_resp}|{wait_resp}"
        f"|{get_resp}|{rc}|{hint}"
    )


class FakeKube:
    def __init__(self, output: str = "", *, error: Exception | None = None) -> None:
        self.output = output
        self.error = error
        self.calls: list[tuple[str, list[str], str | None, float | None]] = []

    def exec(self, pod: str, command, *, container=None, namespace=None, timeout=None) -> str:
        self.calls.append((pod, list(command), container, timeout))
        if self.error:
            raise self.error
        return self.output


class FakeVariant:
    def __init__(self, *, kind: str = "sentinel", password: str | None = None) -> None:
        self.spec = SimpleNamespace(
            kind=kind,
            sentinel_user="sentinel" if password else None,
            sentinel_password_key="sentinel.password" if password else None,
        )
        self._password = password
        self.pods = [
            Pod("redis-0", "10.0.0.10", "node-a", "Running", True),
            Pod("redis-1", "10.0.0.11", "node-d", "Running", True),
            Pod("redis-2", "10.0.0.12", "node-f", "Running", True),
        ]

    def sentinel_password(self) -> str | None:
        return self._password

    def data_pods(self) -> list[Pod]:
        return list(self.pods)

    def sentinel_pods(self) -> list[Pod]:
        return list(self.pods)

    def masters(self) -> list[Node]:
        return [Node("redis-0", "10.0.0.10", 6379, "master")]

    def write_node(self) -> Node:
        return self.masters()[0]


# --- Манифесты в writer-скрипте --------------------------------------------


def test_sentinel_writer_keeps_sentinel_auth_out_of_data_client() -> None:
    variant = FakeVariant(password="s3cr3t")
    script = writer_script(
        kind="sentinel",
        zone="ru-central1-a",
        key_prefix="{lab}:k:partition:run:a:k:",
        sentinel_seeds=[("10.0.0.10", 26379)],
        master_group="mymaster",
        sentinel_auth_tokens=sentinel_auth_tokens(variant),
    )
    assert script.count("s3cr3t") == 1
    data_block = script[script.index("redis_data()") : script.index("redis_cluster()")]
    assert "s3cr3t" not in data_block
    assert "--no-auth-warning" in data_block
    assert "--user" not in data_block
    assert "WAIT_REPLICAS=1" in script
    assert "redis_cluster" in script


def test_cluster_writer_uses_redirect_and_wait_default() -> None:
    script = writer_script(
        kind="cluster",
        zone="ru-central1-a",
        key_prefix="{lab}:k:partition:run:a:k:",
        data_seeds=[("10.0.0.10", 6379)],
    )
    cluster_block = script[script.index("redis_cluster()") : script.index("flat()")]
    assert "--no-auth-warning -c" in cluster_block
    assert "WAIT_REPLICAS=1" in script
    assert "KIND=cluster" in script


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"kind": "bad", "sentinel_seeds": [("a", 1)]}, "неизвестный вид"),
        ({"kind": "sentinel", "sentinel_seeds": []}, "нужны адреса Sentinel"),
        ({"kind": "cluster", "data_seeds": []}, "нужны адреса подов данных"),
    ],
)
def test_writer_script_rejects_bad_input(kwargs: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        writer_script(zone="z", key_prefix="p", **kwargs)


@pytest.mark.parametrize("kind", ["sentinel", "cluster"])
def test_writer_script_is_valid_posix_shell(kind: str) -> None:
    script = writer_script(
        kind=kind,
        zone="ru-central1-a",
        key_prefix="{lab}:k:partition:run:a:k:",
        sentinel_seeds=[("10.0.0.10", 26379)],
        data_seeds=[("10.0.0.10", 6379)],
        master_group="mymaster",
        sentinel_auth_tokens=["--no-auth-warning"],
    )
    result = subprocess.run(
        ["sh", "-n"], input=script, text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("kind", ["sentinel", "cluster"])
def test_writer_script_runs_redis_cli_under_timeout(kind: str, tmp_path) -> None:
    """redis-cli в writer вызывается через timeout, а не как shell-функция."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_cli = bin_dir / "redis-cli"
    fake_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "if 'SENTINEL' in args:\n"
        "    print('10.0.0.1')\n"
        "    print('6379')\n"
        "else:\n"
        "    value = ''\n"
        "    for line in sys.stdin.read().splitlines():\n"
        "        if line.startswith('SET '):\n"
        "            value = line.split(' ', 2)[2]\n"
        "    if '-c' in args:\n"
        "        print('-> Redirected to slot [6901] located at 10.0.0.1:6379')\n"
        "    print('OK')\n"
        "    print('1')\n"
        "    print(value)\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    stop = tmp_path / "stop"
    log = tmp_path / "writer.log"
    script = tmp_path / "writer.sh"
    script.write_text(
        writer_script(
            kind=kind,
            zone="ru-central1-a",
            key_prefix="{lab}:k:partition:run:a:k:",
            sentinel_seeds=[("10.0.0.10", 26379)],
            data_seeds=[("10.0.0.10", 6379)],
            master_group="mymaster",
            sentinel_auth_tokens=["--no-auth-warning"],
            write_interval_s=0.02,
            stop_file=str(stop),
            log_file=str(log),
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    process = subprocess.Popen(["sh", str(script)], env=env)
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if log.exists() and "|confirmed|" in log.read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        stop.touch()
        process.wait(timeout=5)
    finally:
        stop.touch()
        if process.poll() is None:
            process.kill()
            process.wait()
    attempts = parse_writer_log(log.read_text(encoding="utf-8"))
    assert attempts
    assert any(item.confirmed for item in attempts)


# --- Разбор лога writer -----------------------------------------------------


def test_parse_writer_log_skips_broken_lines() -> None:
    text = "\n".join(
        [
            "not a line",
            _line(seq=1),
            "E2E|too|few",
            _line(seq=2, ts=101.0),
            "E2E|z|bad|seq|m|s|OK|1|v|0|-",
        ]
    )
    attempts = parse_writer_log(text)
    assert [item.seq for item in attempts] == [1, 2]
    assert all(item.confirmed for item in attempts)


@pytest.mark.parametrize(
    ("status", "set_resp", "wait_resp", "get_resp", "rc", "hint", "expected"),
    [
        ("confirmed", "OK", "1", "v", 0, "-", None),
        ("wait_short", "OK", "0", "v", 0, "-", "WAIT"),
        ("mismatch", "OK", "1", "other", 0, "-", "MISMATCH"),
        ("error", "OK", "0", "v", 124, "-", "timeout"),
        ("error", "MOVED 1 10.0.0.1:6379", "0", "v", 0, "-", "MOVED"),
        ("error", "-READONLY ...", "0", "v", 0, "-", "READONLY"),
        ("error", "CLUSTERDOWN ...", "0", "v", 0, "-", "CLUSTERDOWN"),
        ("error", "-", "-", "-", 0, "discovery", "discovery"),
        ("error", "ERR connection refused", "0", "v", 1, "-", "connection"),
        ("error", "", "", "", 1, "-", "connection"),
        ("error", "", "", "", 0, "-", "other"),
    ],
)
def test_classify_attempt_error(
    status: str, set_resp: str, wait_resp: str, get_resp: str, rc: int, hint: str, expected
) -> None:
    assert (
        classify_attempt_error(
            status=status,
            set_resp=set_resp,
            wait_resp=wait_resp,
            get_resp=get_resp,
            rc=rc,
            error_hint=hint,
        )
        == expected
    )


def test_summarize_writer_attempts_rates_and_errors() -> None:
    attempts = [
        Attempt("a", 100.0, 1, "m", "confirmed", "OK", "1", "v", 0, "-", None),
        Attempt("a", 101.0, 2, "m", "confirmed", "OK", "1", "v", 0, "-", None),
        Attempt("a", 102.0, 2, "m", "wait_short", "OK", "0", "v", 0, "-", "WAIT"),
        Attempt("d", 100.0, 1, "m", "mismatch", "OK", "1", "bad", 0, "-", "MISMATCH"),
    ]
    summary = summarize_writer_attempts(attempts)
    assert summary["attempts"] == 4
    assert summary["writes_set_ok"] == 4
    assert summary["writes_confirmed"] == 2
    assert summary["gets_mismatch"] == 1
    assert summary["errors"] == {"MISMATCH": 1, "WAIT": 1}
    assert summary["zones"]["a"]["confirmed"] == 2
    assert summary["zones"]["a"]["confirm_rate_per_s"] == 1.0
    assert summary["zones"]["d"]["errors"] == {"MISMATCH": 1}
    assert summary["confirmed_by_zone"]["a"] == {1, 2}
    assert summary["duration_s"] == 2.0


def test_summarize_writer_attempts_empty() -> None:
    summary = summarize_writer_attempts([])
    assert summary["writes_confirmed"] == 0
    assert summary["write_rate_per_s"] == 0.0
    assert summary["confirmed_by_zone"] == {}


def test_first_confirmed_after_uses_first_per_zone() -> None:
    attempts = [
        Attempt("a", 5.0, 1, "m", "confirmed", "OK", "1", "v", 0, "-", None),
        Attempt("a", 12.0, 2, "m", "confirmed", "OK", "1", "v", 0, "-", None),
        Attempt("a", 11.0, 3, "m", "confirmed", "OK", "1", "v", 0, "-", None),
        Attempt("d", 13.0, 1, "m", "confirmed", "OK", "1", "v", 0, "-", None),
        Attempt("f", 14.0, 1, "m", "wait_short", "OK", "0", "v", 0, "-", "WAIT"),
    ]
    assert first_confirmed_after(attempts, timestamp=10.0) == {"a": 11.0, "d": 13.0}


# --- Ключи и потеря ---------------------------------------------------------


def test_partition_key_prefix_keeps_hash_tag_and_parses_seq() -> None:
    from redis.crc import key_slot

    run_prefix = partition_run_prefix(None, RUN_ID)
    prefix = partition_key_prefix(None, RUN_ID, "ru-central1-a", "partition")
    assert prefix.startswith(run_prefix)
    assert key_slot(f"{prefix}1".encode()) == key_slot(b"{lab}:k:")
    assert parse_partition_key(
        f"{prefix}17", run_prefix=run_prefix, mode="partition"
    ) == ("ru-central1-a", 17)
    assert parse_partition_key(f"{prefix}17", run_prefix=run_prefix, mode="degradation") is None
    assert parse_partition_key("other", run_prefix=run_prefix, mode="partition") is None
    assert parse_partition_key(
        f"{prefix}x", run_prefix=run_prefix, mode="partition"
    ) is None


def test_copy_key_prefix_uses_its_own_hash_tag() -> None:
    from redis.crc import key_slot

    first = partition_key_prefix("a", RUN_ID, "a", "partition")
    second = partition_key_prefix("b", RUN_ID, "a", "partition")
    assert key_slot(first.encode()) != key_slot(second.encode())


def test_measure_partition_loss_sums_zones_and_reports_watermark() -> None:
    loss = measure_partition_loss(
        {"a": {1, 2, 3}, "d": {1, 2}},
        {"a": {1, 2}, "d": {1, 2}},
    )
    assert loss.confirmed_by_zone == {"a": 3, "d": 2}
    assert loss.present_by_zone == {"a": 2, "d": 2}
    assert loss.lost_by_zone == {"a": 1, "d": 0}
    assert loss.lost_total == 1
    assert loss.confirmed_total == 5
    assert loss.present_total == 4
    assert loss.max_missing_seq == 3
    assert loss.within(1) is True
    assert loss.within(0) is False


def test_measure_partition_loss_no_keys() -> None:
    loss = measure_partition_loss({}, {})
    assert loss.lost_total == 0
    assert loss.max_missing_seq is None
    assert loss.within(0)


# --- Снимки и анализ --------------------------------------------------------


def _snapshot(
    ts: float,
    *,
    kind: str = "sentinel",
    info: tuple[InfoObservation, ...] = (),
    sentinels: tuple[SentinelObservation, ...] = (),
    cluster: tuple[ClusterObservation, ...] = (),
    probes: tuple[ProbeObservation, ...] = (),
) -> NetworkSnapshot:
    return NetworkSnapshot(
        ts=ts,
        phase="outage",
        kind=kind,
        info=info,
        sentinels=sentinels,
        cluster=cluster,
        probes=probes,
    )


def _healthy_sentinel_snapshot(ts: float, master: str = "redis-0") -> NetworkSnapshot:
    info = (
        InfoObservation("redis-0", "a", "master", connected_slaves=2),
        InfoObservation("redis-1", "d", "replica", "up", master_host="10.0.0.10"),
        InfoObservation("redis-2", "f", "replica", "up", master_host="10.0.0.10"),
    )
    sentinels = (
        SentinelObservation("redis-0", "a", "10.0.0.10:6379", 3, True),
        SentinelObservation("redis-1", "d", "10.0.0.10:6379", 3, True),
        SentinelObservation("redis-2", "f", "10.0.0.10:6379", 3, True),
    )
    return _snapshot(ts, info=info, sentinels=sentinels)


def test_summarize_snapshot_sentinel_healthy() -> None:
    summary = summarize_snapshot(_healthy_sentinel_snapshot(10.0))
    assert summary["masters"] == ["redis-0"]
    assert summary["masters_count"] == 1
    assert summary["replicas"] == 2
    assert summary["replicas_up"] == 2
    assert summary["sentinel_disagree"] is False
    assert summary["quorum_min"] == 3
    assert summary["sentinel_ckquorum_ok_count"] == 3
    assert summary["split_brain"] is False
    assert replication_restored(summary, kind="sentinel", expected_pods=3)


def test_summarize_snapshot_sentinel_split_brain_and_error_counts() -> None:
    snapshot = _snapshot(
        10.0,
        info=(
            InfoObservation("redis-0", "a", "master"),
            InfoObservation("redis-1", "d", "master"),
            InfoObservation("redis-2", "f", "replica", "down"),
            InfoObservation("redis-3", "f", "unknown", error="boom"),
        ),
        sentinels=(
            SentinelObservation("redis-0", "a", "10.0.0.10:6379", 2, False),
            SentinelObservation("redis-1", "d", "10.0.0.11:6379", 2, True),
            SentinelObservation("redis-2", "f", error="timeout"),
        ),
        probes=(
            ProbeObservation("a", "probe-a", sentinel_answers={"10.0.0.10:26379": "10.0.0.10:6379"}),
            ProbeObservation("d", "probe-d", sentinel_answers={"10.0.0.11:26379": "10.0.0.11:6379"}),
        ),
    )
    summary = summarize_snapshot(snapshot)
    assert summary["masters_count"] == 2
    assert summary["sentinel_answers"] == ["10.0.0.10:6379", "10.0.0.11:6379"]
    assert summary["sentinel_disagree"] is True
    assert summary["split_brain"] is True
    assert summary["info_error_count"] == 1
    assert summary["sentinel_error_count"] == 1
    assert summary["probe_multi_view"] is True
    assert summary["probe_errors"] == {}
    assert replication_restored(summary, kind="sentinel", expected_pods=3) is False


def test_summarize_snapshot_cluster_conflicts_and_views() -> None:
    snapshot = _snapshot(
        10.0,
        kind="cluster",
        info=(
            InfoObservation("c-0", "a", "master"),
            InfoObservation("c-1", "d", "replica", "up"),
        ),
        cluster=(
            ClusterObservation(
                "c-0",
                "a",
                cluster_state="ok",
                slots_assigned=16384,
                slots_fail=0,
                masters=("10.0.0.10:6379",),
                conflicts=1,
            ),
            ClusterObservation(
                "c-1",
                "d",
                cluster_state="fail",
                slots_assigned=16384,
                slots_fail=2,
                masters=("10.0.0.11:6379",),
                conflicts=0,
            ),
        ),
        probes=(
            ProbeObservation("a", "probe-a", cluster_masters=("10.0.0.10:6379",)),
            ProbeObservation("d", "probe-d", cluster_masters=("10.0.0.11:6379",)),
        ),
    )
    summary = summarize_snapshot(snapshot)
    assert summary["cluster_fail"] is True
    assert summary["slots_fail_max"] == 2
    assert summary["slots_assigned_min"] == 16384
    assert summary["conflicts_total"] == 1
    assert summary["cluster_view_disagree"] is True
    assert summary["split_brain"] is True
    assert summary["probe_multi_view"] is True


def test_replication_restored_requires_all_replicas_and_cluster_masters() -> None:
    down_replica = _snapshot(
        1.0,
        info=(
            InfoObservation("r0", "a", "master"),
            InfoObservation("r1", "d", "replica", "down"),
            InfoObservation("r2", "f", "replica", "up"),
        ),
    )
    assert replication_restored(
        summarize_snapshot(down_replica), kind="sentinel", expected_pods=3
    ) is False

    cluster_ok = _snapshot(
        1.0,
        kind="cluster",
        info=(
            InfoObservation("c0", "a", "master"),
            InfoObservation("c1", "a", "replica", "up"),
            InfoObservation("c2", "d", "master"),
            InfoObservation("c3", "d", "replica", "up"),
            InfoObservation("c4", "f", "master"),
            InfoObservation("c5", "f", "replica", "up"),
        ),
    )
    summary = summarize_snapshot(cluster_ok)
    assert replication_restored(summary, kind="cluster", expected_pods=6)
    assert replication_restored(summary, kind="cluster", expected_pods=4) is False


def test_analyze_snapshots_aggregates_maxima() -> None:
    snapshots = [
        _healthy_sentinel_snapshot(1.0),
        _snapshot(
            2.0,
            info=(
                InfoObservation("redis-0", "a", "master"),
                InfoObservation("redis-1", "d", "master"),
                InfoObservation("redis-2", "f", "replica", "down"),
            ),
            sentinels=(
                SentinelObservation("redis-0", "a", "10.0.0.10:6379", 1, False),
                SentinelObservation("redis-1", "d", "10.0.0.11:6379", 1, False),
                SentinelObservation("redis-2", "f", error="timeout"),
            ),
        ),
        _healthy_sentinel_snapshot(3.0),
    ]
    analysis = analyze_snapshots(snapshots)
    assert analysis["masters_max"] == 2
    assert analysis["split_brain_seen"] is True
    assert analysis["sentinel_disagree_seen"] is True
    assert analysis["quorum_min"] == 1
    assert analysis["sentinel_errors_max"] == 1
    assert analysis["final"]["split_brain"] is False
    assert analysis["baseline"]["split_brain"] is False


def test_analyze_empty_snapshots() -> None:
    assert analyze_snapshots([]) == {}


def test_master_change_time_uses_explicit_baseline_and_since() -> None:
    baseline = _healthy_sentinel_snapshot(1.0)
    before = _healthy_sentinel_snapshot(2.0)
    changed = _snapshot(
        3.0,
        info=(
            InfoObservation("redis-0", "a", "replica", "up"),
            InfoObservation("redis-1", "d", "master"),
            InfoObservation("redis-2", "f", "replica", "up"),
        ),
        sentinels=(
            SentinelObservation("redis-1", "d", "10.0.0.11:6379", 2, True),
        ),
    )
    assert master_change_time([changed], baseline=baseline) == 3.0
    assert master_change_time([before], baseline=baseline, since=2.5) is None
    assert master_change_time([changed], baseline=baseline, since=3.5) is None
    assert master_change_time([], baseline=baseline) is None


def test_master_change_time_detects_sentinel_disagreement() -> None:
    baseline = _healthy_sentinel_snapshot(1.0)
    disagreed = _snapshot(
        2.0,
        info=baseline.info,
        sentinels=(
            SentinelObservation("redis-0", "a", "10.0.0.10:6379", 3, True),
            SentinelObservation("redis-1", "d", "10.0.0.11:6379", 3, True),
        ),
    )
    assert master_change_time([disagreed], baseline=baseline) == 2.0


# --- Выбор зоны, поды и снимок данных ---------------------------------------


def test_choose_isolated_zone_prefers_write_master_zone_on_tie() -> None:
    variant = FakeVariant()
    zones = {"node-a": "ru-central1-a", "node-d": "ru-central1-d", "node-f": "ru-central1-f"}
    variant.masters = lambda: [
        Node("redis-0", "10.0.0.10", 6379, "master"),
        Node("redis-1", "10.0.0.11", 6379, "master"),
    ]
    variant.write_node = lambda: Node("redis-1", "10.0.0.11", 6379, "master")
    assert choose_isolated_zone(variant, zones) == "ru-central1-d"


def test_choose_isolated_zone_accepts_suffix_and_rejects_unknown() -> None:
    variant = FakeVariant()
    zones = {"node-a": "ru-central1-a", "node-d": "ru-central1-d"}
    assert choose_isolated_zone(variant, zones, requested="d") == "ru-central1-d"
    assert choose_isolated_zone(variant, zones, requested="ru-central1-a") == "ru-central1-a"
    with pytest.raises(Exception, match="не найдена"):
        choose_isolated_zone(variant, zones, requested="f")


def test_choose_isolated_zone_falls_back_to_data_zone() -> None:
    variant = FakeVariant()
    variant.masters = list
    zones = {"node-a": "ru-central1-a", "node-d": "ru-central1-d"}
    assert choose_isolated_zone(variant, zones) == "ru-central1-a"


def test_zone_pods_splits_data_sentinel_and_probes() -> None:
    variant = FakeVariant()
    variant.pods = [
        Pod("redis-0", "10.0.0.10", "node-a", "Running", True),
        Pod("redis-1", "10.0.0.11", "node-d", "Running", True),
    ]
    zones = {"node-a": "a", "node-d": "d"}
    source, target = zone_pods(
        variant,
        zones,
        {"a": "probe-a", "d": "probe-d"},
        isolated_zone="a",
    )
    assert source == ["probe-a", "redis-0"]
    assert target == ["probe-d", "redis-1"]


def test_zone_pods_requires_both_sides() -> None:
    variant = FakeVariant()
    variant.pods = [Pod("redis-0", "10.0.0.10", "node-a", "Running", True)]
    with pytest.raises(Exception, match="по обе стороны"):
        zone_pods(variant, {"node-a": "a"}, {"a": "probe-a"}, isolated_zone="a")


def test_seeds_from_pods_skips_empty_and_invalid_ip() -> None:
    pods = [
        Pod("r0", "10.0.0.10", "node-a", "Running", True),
        Pod("r1", "", "node-d", "Running", True),
        Pod("r2", "not-an-ip", "node-f", "Running", True),
    ]
    zones = {"node-a": "a", "node-d": "d", "node-f": "f"}
    assert seeds_from_pods(pods, zones, 6379) == [("10.0.0.10", "a", 6379)]


def test_local_first_orders_local_zone_before_others() -> None:
    seeds = [("10.0.0.12", "f", 6379), ("10.0.0.10", "a", 6379), ("10.0.0.11", "d", 6379)]
    assert local_first(seeds, "d") == [
        ("10.0.0.11", 6379),
        ("10.0.0.10", 6379),
        ("10.0.0.12", 6379),
    ]


def test_collect_data_normalizes_slave_role_to_replica() -> None:
    output = (
        "__INFO__\n# Replication\nrole:slave\nmaster_host:10.0.0.10\n"
        "master_port:6379\nmaster_link_status:up\n__END__"
    )
    kube = FakeKube(output)
    variant = SimpleNamespace(
        spec=SimpleNamespace(kind="sentinel", data_port=6379, data_container="redis"),
        kube=kube,
    )
    pod = Pod("redis-1", "10.0.0.11", "node-d", "Running", True)
    info, cluster = _collect_data(variant, pod, "d", 5.0)
    assert cluster is None
    assert info.role == "replica"
    assert info.master_link_status == "up"
    assert info.master_host == "10.0.0.10"
    assert info.master_port == 6379
    assert info.error is None
    assert kube.calls[0][2] == "redis"
