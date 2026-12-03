"""Отчёт: JSON-структура и таблицы markdown фиксированы тестами."""

from __future__ import annotations

import json

import pytest

from lab.report import Report, ScenarioResult


def _report() -> Report:
    report = Report({"id": "20261129T120000Z-abcdef", "node_count": 3})
    report.add_variant(
        "redis-cloudpirates",
        chart="redis:0.42.0",
        image="redis:8.12.0",
        server_version="8.12.0",
        mode="replication",
    )
    report.add_variant(
        "valkey-operator",
        chart=None,
        image="valkey:9.2.1",
        server_version="9.2.1",
        mode="cluster",
    )
    return report


def test_json_shape(tmp_path) -> None:
    report = _report()
    report.record(
        "redis-cloudpirates",
        "failover",
        ScenarioResult(
            status="pass",
            metrics={"t_master_changed_s": 3.4, "writes_confirmed": 120345},
            invariants={"no_split_brain": True, "rpo_ok": False},
            artifacts=["logs/cloudpirates-sentinel-0.log"],
        ),
    )
    json_path, md_path = report.write(tmp_path)
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    scenario = payload["variants"]["redis-cloudpirates"]["scenarios"]["failover"]
    assert payload["run"]["id"] == "20261129T120000Z-abcdef"
    assert scenario["status"] == "pass"
    assert scenario["metrics"]["t_master_changed_s"] == 3.4
    assert scenario["invariants"]["rpo_ok"] is False
    assert scenario["artifacts"] == ["logs/cloudpirates-sentinel-0.log"]
    assert md_path.exists()


def test_markdown_table_columns_are_union_of_metrics() -> None:
    report = _report()
    report.record(
        "redis-cloudpirates",
        "failover",
        ScenarioResult(status="pass", metrics={"t_first_write_s": 4.4}, invariants={"rpo_ok": True}),
    )
    report.record(
        "valkey-operator",
        "failover",
        ScenarioResult(status="fail", metrics={"t_first_write_s": 2.8, "writes_lost": 12}),
    )
    markdown = report.to_markdown()
    header = next(line for line in markdown.splitlines() if line.startswith("| Вариант | Статус"))
    assert "t_first_write_s" in header and "writes_lost" in header
    assert "| `redis-cloudpirates` | pass | 4.4 | — | да |" in markdown
    assert "| `valkey-operator` | fail | 2.8 | 12 | — |" in markdown


def test_add_variant_twice_keeps_scenarios() -> None:
    report = _report()
    report.add_variant("redis-cloudpirates", chart="0.42.1")
    report.record(
        "redis-cloudpirates",
        "install",
        ScenarioResult(status="pass", metrics={"pods": 3}),
    )
    report.add_variant("redis-cloudpirates", chart="0.42.1")

    scenarios = report.to_dict()["variants"]["redis-cloudpirates"]["scenarios"]
    assert "install" in scenarios


def test_dns_matrix_block() -> None:
    report = _report()
    cell = report.add_dns_cell(
        core_dns_replicas=2,
        core_dns_zones=["a", "d"],
        node_local_dns=False,
        killed_zone="a",
    )
    report.record_dns(
        cell,
        "redis-cloudpirates",
        dns_window_s=95.0,
        dns_quorum_min=1,
        t_switch_s=1.0,
        t_first_write_s=1.2,
    )
    payload = report.to_dict()
    assert payload["dns_matrix"][0]["core_dns_zones"] == ["a", "d"]
    assert payload["dns_matrix"][0]["variants"]["redis-cloudpirates"]["dns_window_s"] == 95.0
    markdown = report.to_markdown()
    assert "DNS-матрица" in markdown
    assert "NodeLocal DNSCache: выкл" in markdown
    assert "| `redis-cloudpirates` | 95.0 | 1 | 1.0 | 1.2 | — |" in markdown


def test_unknown_status_rejected() -> None:
    with pytest.raises(ValueError):
        ScenarioResult(status="broken")  # type: ignore[arg-type]


def test_notes_only_when_set() -> None:
    report = _report()
    report.record("redis-cloudpirates", "install", ScenarioResult(status="pass"))
    report.record(
        "redis-cloudpirates",
        "zone_failure",
        ScenarioResult(status="invalid", notes="узел умер сам: preemptible"),
    )
    scenarios = report.to_dict()["variants"]["redis-cloudpirates"]["scenarios"]
    assert "notes" not in scenarios["install"]
    assert scenarios["zone_failure"]["notes"] == "узел умер сам: preemptible"
