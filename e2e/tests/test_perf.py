"""Нагрузочный клиент: разбор CSV, хеш-теги и сложение шардов."""

from __future__ import annotations

import pytest
from redis.crc import key_slot

import lab.perf
from lab.models import LabError
from lab.perf import (
    PROFILES,
    Benchmark,
    Profile,
    UsageSummary,
    aggregate,
    bench_manifest,
    benchmark_argv,
    client_zone_for,
    find_hash_tag,
    key_template,
    merge_benchmarks,
    parse_csv,
    parse_quantity_bytes,
    saturation_clients,
    wait_server_ready,
)

CSV = """\
"SET","150000.00","0.211","0.048","0.199","0.319","0.447","1.110"
"GET","180000.00","0.180","0.040","0.167","0.271","0.391","0.990"
"""


def test_parse_csv() -> None:
    parsed = parse_csv(CSV)
    assert [item.title for item in parsed] == ["SET", "GET"]
    assert parsed[0].ops_per_s == 150_000.0
    assert parsed[0].p50_ms == 0.199
    assert parsed[1].p99_ms == 0.391


def test_parse_csv_skips_cluster_banner() -> None:
    output = "Cluster has 3 master nodes:\n\nMaster 0: abc 10.0.0.1:6379\n\n" + CSV
    assert len(parse_csv(output)) == 2


def test_parse_csv_skips_non_numeric() -> None:
    assert parse_csv('"SET","oops","0","0","0","0","0","0"\n') == []


def test_find_hash_tag_matches_slot() -> None:
    tag = find_hash_tag(0)
    assert key_slot(tag.encode()) == 0


def test_key_template_with_tag_keeps_slot() -> None:
    tag = find_hash_tag(5461)
    template = key_template(tag)
    assert f"{{{tag}}}" in template
    assert key_slot(f"perf:key:{{{tag}}}:1".encode()) == 5461


def test_key_template_without_tag() -> None:
    assert key_template(None) == "perf:key:__rand_int__"


def test_benchmark_argv_passes_size_and_threads() -> None:
    profile = Profile(
        name="test", keyspace=1000, data_size=64, clients=10, pipeline=4, requests=500, threads=2
    )
    argv = benchmark_argv(host="10.0.0.5", port=6379, profile=profile, command="SET", tag=None)
    assert argv[0] == "redis-benchmark"
    assert argv[argv.index("-P") + 1] == "4"
    assert argv[argv.index("--threads") + 1] == "2"
    assert argv[-2] == "perf:key:__rand_int__"
    assert len(argv[-1]) == 64


def test_benchmark_argv_get_has_no_payload() -> None:
    profile = Profile(
        name="test", keyspace=10, data_size=64, clients=1, pipeline=1, requests=10
    )
    argv = benchmark_argv(host="10.0.0.5", port=6379, profile=profile, command="GET", tag=None)
    assert argv[-1] == "perf:key:__rand_int__"


def test_aggregate_sums_throughput_and_takes_worst_latency() -> None:
    def run(ops: float, p99: float) -> dict[str, Benchmark]:
        return {
            "SET": Benchmark("SET", ops, 0.1, 0.1, 0.2, p99, p99 + 1),
            "GET": Benchmark("GET", ops, 0.1, 0.1, 0.2, p99, p99 + 1),
        }

    merged = aggregate([run(100.0, 1.0), run(200.0, 2.0)])
    assert merged["set_ops_s"] == 300.0
    assert merged["get_ops_s"] == 300.0
    assert merged["set_p99_ms"] == 2.0
    assert merged["get_p99_ms"] == 2.0


def test_aggregate_empty() -> None:
    assert aggregate([]) == {}


def test_client_zone_is_never_the_target_zone() -> None:
    zones = ["ru-central1-a", "ru-central1-d", "ru-central1-e"]
    chosen = {zone: client_zone_for(zone, zones) for zone in zones}
    assert chosen == {
        "ru-central1-a": "ru-central1-d",
        "ru-central1-d": "ru-central1-e",
        "ru-central1-e": "ru-central1-a",
    }
    assert all(zone != client for zone, client in chosen.items())


def test_client_zone_unknown_target_falls_back() -> None:
    assert client_zone_for("", ["ru-central1-a", "ru-central1-d"]) == "ru-central1-a"


def test_bench_manifest_pins_node() -> None:
    manifest = bench_manifest("redis-valkey-lab", name="redis-benchmark-1", node="node-a")
    assert manifest["metadata"]["name"] == "redis-benchmark-1"
    assert manifest["spec"]["nodeName"] == "node-a"
    resources = manifest["spec"]["containers"][0]["resources"]
    assert resources["requests"]["cpu"] == "250m"
    assert resources["limits"]["cpu"] == "3"


def test_bench_manifest_marks_owner() -> None:
    manifest = bench_manifest(
        "redis-valkey-lab",
        name="redis-benchmark-gw1-0",
        node="node-a",
        instance="redis-benchmark-gw1",
    )
    assert manifest["metadata"]["labels"]["app.kubernetes.io/instance"] == "redis-benchmark-gw1"


def test_unknown_tag_slot_fails_loudly() -> None:
    with pytest.raises(ValueError):
        find_hash_tag(16384, attempts=10)


def test_wait_server_ready_skips_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    """После failover мастер отвечает LOADING — ждём, а не роняем повтор."""

    monkeypatch.setattr(lab.perf.time, "sleep", lambda _seconds: None)
    pings = iter(["LOADING Redis is loading the dataset in memory", "PONG"])

    def call(*args: str) -> str:
        if args == ("PING",):
            return next(pings)
        return "# Persistence\nloading:0\n"

    wait_server_ready(call, timeout_s=1)


def test_wait_server_ready_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab.perf.time, "sleep", lambda _seconds: None)

    def call(*args: str) -> str:
        return "PONG" if args == ("PING",) else "# Persistence\nloading:1\n"

    with pytest.raises(LabError):
        wait_server_ready(call, timeout_s=0)


def test_merge_benchmarks_sums_rps_and_takes_worst_latency() -> None:
    merged = merge_benchmarks(
        [
            Benchmark("SET", 1000.0, 1.0, 0.5, 0.9, 2.0, 5.0),
            Benchmark("SET", 1500.0, 2.0, 0.7, 1.2, 3.0, 6.0),
        ]
    )
    assert merged.ops_per_s == 2500.0
    assert merged.p50_ms == 0.7
    assert merged.p99_ms == 3.0
    assert merged.max_ms == 6.0


def test_merge_benchmarks_requires_results() -> None:
    with pytest.raises(ValueError):
        merge_benchmarks([])


def test_saturation_clients_avoid_target_zone_and_cycle() -> None:
    pods = {
        "ru-central1-a": "redis-benchmark-0",
        "ru-central1-d": "redis-benchmark-1",
        "ru-central1-e": "redis-benchmark-2",
    }
    selected = saturation_clients("ru-central1-a", pods, 2)
    assert selected[0] == "redis-benchmark-1"
    assert set(selected) == {"redis-benchmark-1", "redis-benchmark-2"}
    assert len(saturation_clients("ru-central1-a", pods, 5)) == 5


def test_saturation_profile_runs_clients_in_parallel() -> None:
    profile = PROFILES["saturation-1kb"]
    assert profile.client_copies == 2
    assert profile.set_clients < profile.clients


def test_benchmark_argv_rejects_value_over_linux_argument_limit() -> None:
    profile = Profile(
        name="too-big",
        keyspace=10,
        data_size=200 * 1024,
        clients=1,
        pipeline=1,
        requests=10,
    )
    with pytest.raises(ValueError):
        benchmark_argv(host="h", port=6379, profile=profile, command="SET", tag=None)


def test_heavy_profiles_are_larger_than_before() -> None:
    assert PROFILES["pipeline-64b"].requests == 3_000_000
    assert PROFILES["payload-20kb"].keyspace >= 20_000
    assert PROFILES["payload-120kb"].data_size == 120 * 1024
    assert "pipeline-8kb" in PROFILES


def test_parse_quantity_bytes_handles_kubernetes_units() -> None:
    assert parse_quantity_bytes("32Gi") == 32 * 1024**3
    assert parse_quantity_bytes("16446720Ki") == 16446720 * 1024
    assert parse_quantity_bytes("16384") == 16384
    assert parse_quantity_bytes("") == 0.0
    assert parse_quantity_bytes("мусор") == 0.0


def test_usage_summary_reports_utilization() -> None:
    summary = UsageSummary(
        samples=4,
        node_cpu_max_cores=2.5,
        node_cpu_capacity_cores=4.0,
        node_memory_max_pct=55.5,
        top_pod="redis-benchmark-0",
        top_pod_cpu_cores=2.1,
    )
    metrics = summary.as_metrics()
    assert metrics["node_cpu_util_pct"] == 62.5
    assert metrics["top_pod"] == "redis-benchmark-0"
    assert metrics["top_pod_cpu_cores"] == 2.1


def test_usage_summary_without_pod_or_samples() -> None:
    metrics = UsageSummary().as_metrics()
    assert metrics["node_cpu_util_pct"] == 0.0
    assert "top_pod" not in metrics
