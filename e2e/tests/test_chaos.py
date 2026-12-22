"""Chaos Mesh: манифесты NetworkChaos, разбор статуса и жизненный цикл CR."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from lab.chaos import (
    CHAOS_CRD,
    CONTROLLER_DEPLOYMENT,
    DAEMON_DAEMONSET,
    DEGRADATION,
    PARTITION,
    ChaosMesh,
    network_chaos_manifest,
    parse_chaos_status,
    pod_selector,
    write_manifest,
)
from lab.models import LabError

NS = "redis-valkey-lab"


def _injected_payload(phase: str = "Injected") -> dict:
    return {
        "status": {
            "experiment": {
                "containerRecords": [
                    {
                        "id": "pod-1",
                        "selectorKey": "redis-valkey-lab/pod-1",
                        "phase": phase,
                        "injectedCount": 1,
                        "recoveredCount": 0,
                        "events": [
                            {
                                "type": "Normal",
                                "operation": "Apply",
                                "message": "successfully apply tc",
                            }
                        ],
                    }
                ]
            }
        }
    }


def test_pod_selector_uses_exact_unique_pods() -> None:
    assert pod_selector(NS, ["b", "a", "b"]) == {
        "namespaces": [NS],
        "pods": {NS: ["a", "b"]},
    }


def test_pod_selector_rejects_empty() -> None:
    with pytest.raises(ValueError, match="хотя бы один"):
        pod_selector(NS, [])


def test_partition_manifest_drops_both_directions() -> None:
    manifest = network_chaos_manifest(
        NS,
        name="partition-a",
        mode=PARTITION,
        source_pods=["pod-a", "probe-a"],
        target_pods=["pod-d", "probe-d"],
        duration_s=180,
    )
    assert manifest["apiVersion"] == "chaos-mesh.org/v1alpha1"
    assert manifest["kind"] == "NetworkChaos"
    assert manifest["metadata"] == {"name": "partition-a", "namespace": NS}
    spec = manifest["spec"]
    assert spec["action"] == "partition"
    assert spec["direction"] == "both"
    assert spec["mode"] == "all"
    assert spec["duration"] == "180s"
    assert spec["selector"] == {
        "namespaces": [NS],
        "pods": {NS: ["pod-a", "probe-a"]},
    }
    assert spec["target"] == {
        "mode": "all",
        "selector": {"namespaces": [NS], "pods": {NS: ["pod-d", "probe-d"]}},
    }
    assert "delay" not in spec
    assert "loss" not in spec
    assert "nodeSelectors" not in spec["selector"]


def test_degradation_manifest_combines_netem_delay_and_loss() -> None:
    manifest = network_chaos_manifest(
        NS,
        name="degrade",
        mode=DEGRADATION,
        source_pods=["pod-a"],
        target_pods=["pod-d"],
        duration_s=60,
        delay_ms=150,
        jitter_ms=50,
        loss_percent=10,
    )
    spec = manifest["spec"]
    assert spec["action"] == "netem"
    assert spec["delay"] == {"latency": "150ms", "jitter": "50ms", "correlation": "0"}
    assert spec["loss"] == {"loss": "10", "correlation": "0"}
    assert spec["target"]["mode"] == "all"


@pytest.mark.parametrize("mode", ["drop", "", "NETEM"])
def test_manifest_rejects_unknown_mode(mode: str) -> None:
    with pytest.raises(ValueError, match="режим"):
        network_chaos_manifest(
            NS,
            name="bad",
            mode=mode,
            source_pods=["a"],
            target_pods=["b"],
            duration_s=60,
        )


@pytest.mark.parametrize("duration", [0, 0.5, -1])
def test_manifest_rejects_short_duration(duration: float) -> None:
    with pytest.raises(ValueError, match="не меньше секунды"):
        network_chaos_manifest(
            NS,
            name="bad",
            mode=PARTITION,
            source_pods=["a"],
            target_pods=["b"],
            duration_s=duration,
        )


def test_write_manifest_round_trips_yaml(tmp_path: Path) -> None:
    manifest = network_chaos_manifest(
        NS,
        name="partition",
        mode=PARTITION,
        source_pods=["a"],
        target_pods=["b"],
        duration_s=60,
    )
    path = write_manifest(tmp_path / "nested" / "chaos.yaml", manifest)
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == manifest


def test_parse_status_injected() -> None:
    status = parse_chaos_status(_injected_payload())
    assert status.injected is True
    assert status.failed is False
    assert status.records[0].phase == "Injected"
    assert status.records[0].selector_key == "redis-valkey-lab/pod-1"


def test_parse_status_without_records_is_not_injected() -> None:
    status = parse_chaos_status({})
    assert status.injected is False
    assert status.failed is False
    assert status.describe() == "нет containerRecords"


@pytest.mark.parametrize("phase", ["Failed", "Error", "NotInjected", "Not Injected"])
def test_parse_status_detects_failed_phase(phase: str) -> None:
    status = parse_chaos_status(_injected_payload(phase))
    assert status.failed is True
    assert status.injected is False


def test_parse_status_detects_failed_event() -> None:
    payload = copy.deepcopy(_injected_payload())
    record = payload["status"]["experiment"]["containerRecords"][0]
    record["events"].append(
        {"type": "Warning", "operation": "Apply", "message": "failed to apply tc"}
    )
    status = parse_chaos_status(payload)
    assert status.failed is True
    assert status.injected is False
    assert any("failed to apply tc" in item for item in status.failed_events)


def test_parse_status_requires_injected_count() -> None:
    payload = _injected_payload()
    payload["status"]["experiment"]["containerRecords"][0]["injectedCount"] = 0
    assert parse_chaos_status(payload).injected is False


class FakeKube:
    """Минимальный kubectl: объекты chaos-mesh и вызовы run/apply."""

    def __init__(self, objects: dict[tuple[str, str], dict | Exception]) -> None:
        self.objects = objects
        self.namespace = NS
        self.applied: list[str] = []
        self.runs: list[tuple[list[str], float | None]] = []

    def base(self, namespace: str | None = None) -> list[str]:
        return ["kubectl", "-n", namespace or self.namespace]

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        key = (kind, name)
        value = self.objects.get(key)
        if value is None:
            raise LabError(f"нет {kind}/{name}")
        if isinstance(value, Exception):
            raise value
        return value

    def apply(self, path: str) -> str:
        self.applied.append(path)
        return ""

    def run(self, args, *, timeout=None) -> str:
        self.runs.append((list(args), timeout))
        return ""


def _objects_ready() -> dict[tuple[str, str], dict]:
    return {
        ("crd", CHAOS_CRD): {"metadata": {"name": CHAOS_CRD}},
        ("deployment", CONTROLLER_DEPLOYMENT): {"status": {"readyReplicas": 1}},
        ("daemonset", DAEMON_DAEMONSET): {
            "status": {"desiredNumberScheduled": 6, "numberReady": 6}
        },
    }


def test_require_installed_checks_crd_controller_daemon() -> None:
    chaos = ChaosMesh(FakeKube(_objects_ready()))
    chaos.require_installed()


def test_require_installed_reports_missing_crd() -> None:
    objects = _objects_ready()
    objects.pop(("crd", CHAOS_CRD))
    with pytest.raises(LabError, match="CRD networkchaos"):
        ChaosMesh(FakeKube(objects)).require_installed()


def test_require_installed_reports_not_ready_controller() -> None:
    objects = _objects_ready()
    objects[("deployment", CONTROLLER_DEPLOYMENT)] = {"status": {"readyReplicas": 0}}
    with pytest.raises(LabError, match="readyReplicas=0"):
        ChaosMesh(FakeKube(objects)).require_installed()


def test_require_installed_reports_daemon_not_ready() -> None:
    objects = _objects_ready()
    objects[("daemonset", DAEMON_DAEMONSET)] = {
        "status": {"desiredNumberScheduled": 6, "numberReady": 5}
    }
    with pytest.raises(LabError, match="Ready 5 из 6"):
        ChaosMesh(FakeKube(objects)).require_installed()


def test_wait_injected_returns_when_all_records_injected() -> None:
    kube = FakeKube({("networkchaos", "chaos-a"): _injected_payload()})
    chaos = ChaosMesh(kube)
    assert chaos.wait_injected("chaos-a", timeout_s=0.1, interval_s=0.01) < 1


def test_wait_injected_raises_on_failed_record() -> None:
    kube = FakeKube({("networkchaos", "chaos-a"): _injected_payload("Failed")})
    chaos = ChaosMesh(kube)
    with pytest.raises(LabError, match="не внедрён"):
        chaos.wait_injected("chaos-a", timeout_s=0.1, interval_s=0.01)


def test_wait_injected_raises_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.chaos.time.sleep", lambda _: None)
    kube = FakeKube({("networkchaos", "chaos-a"): {"status": {}}})
    chaos = ChaosMesh(kube)
    with pytest.raises(LabError, match="за 0 с"):
        chaos.wait_injected("chaos-a", timeout_s=0, interval_s=0.01)


def test_delete_waits_for_finalizer_recovery() -> None:
    kube = FakeKube({})
    chaos = ChaosMesh(kube)
    chaos.delete("chaos-a", timeout_s=90)
    args, timeout = kube.runs[-1]
    assert args == [
        "kubectl",
        "-n",
        NS,
        "delete",
        "networkchaos",
        "chaos-a",
        "--ignore-not-found",
        "--wait=true",
        "--timeout=90s",
    ]
    assert timeout == 110


def test_active_deletes_experiment_when_body_fails(tmp_path: Path) -> None:
    kube = FakeKube({("networkchaos", "chaos-a"): _injected_payload()})
    chaos = ChaosMesh(kube)
    manifest = tmp_path / "chaos.yaml"
    manifest.write_text("kind: NetworkChaos\n", encoding="utf-8")

    with pytest.raises(RuntimeError), chaos.active(manifest, name="chaos-a"):
        raise RuntimeError("сценарий упал")

    assert kube.applied == [str(manifest)]
    assert kube.runs[-1][0][3:6] == ["delete", "networkchaos", "chaos-a"]
