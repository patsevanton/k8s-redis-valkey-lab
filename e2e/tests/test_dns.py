"""DNS-аддоны: гашение CoreDNS не откатывается автоскейлером.

`kube-dns-autoscaler` в Managed K8s пересчитывает реплики CoreDNS по числу
узлов. Без его остановки `scale --replicas=0` живёт несколько секунд, и
ячейка «отказ DNS» меряет не отказ, а нормальную работу: без остановки
автоскейлера вместо нуля реплик остаётся две.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from lab.dns import AUTOSCALER_DEPLOYMENT, CoreDns, ProbeSample
from lab.models import LabError, Pod
from scenarios.test_dns_matrix import _ask, _probe_pods, _wait_outage_and_recovery
from variants.base import SentinelTarget


class FakeCoreDnsKube:
    def __init__(self, *, replicas: int = 2, autoscaler: int | None = 1) -> None:
        self.coredns = replicas
        self.autoscaler = autoscaler
        self.calls: list[tuple[str, str, int]] = []
        self.zones = {f"node-{i}": f"zone-{i}" for i in range(4)}

    def base(self, namespace: str | None = None) -> list[str]:
        return ["kubectl", "-n", namespace or ""]

    def run(self, args, *, timeout=None) -> str:
        # ["kubectl", "-n", "kube-system", "scale", "deployment", NAME, "--replicas=N"]
        name = args[5]
        replicas = int(args[6].split("=", 1)[1])
        if name == "coredns":
            self.coredns = replicas
        else:
            self.autoscaler = replicas
        self.calls.append(("scale", name, replicas))
        return ""

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        if name == "coredns":
            return {"spec": {"replicas": self.coredns}}
        if name == AUTOSCALER_DEPLOYMENT and self.autoscaler is not None:
            return {
                "spec": {"replicas": self.autoscaler},
                "status": {"availableReplicas": 0 if self.autoscaler == 0 else 1},
            }
        raise LabError(f"нет {kind}/{name}")

    def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
        return [
            Pod(name=f"coredns-{i}", ip="", node=f"node-{i % 4}", phase="Running", ready=True)
            for i in range(self.coredns)
        ]

    def node_zones(self) -> dict[str, str]:
        return dict(self.zones)


def test_outage_stops_autoscaler_first_and_restores_it_last() -> None:
    kube = FakeCoreDnsKube(replicas=2, autoscaler=1)
    coredns = CoreDns(kube)

    with coredns.outage(seconds=0):
        assert kube.coredns == 0
        assert kube.autoscaler == 0

    assert kube.coredns == 2
    assert kube.autoscaler == 1
    assert kube.calls == [
        ("scale", AUTOSCALER_DEPLOYMENT, 0),
        ("scale", "coredns", 0),
        ("scale", "coredns", 2),
        ("scale", AUTOSCALER_DEPLOYMENT, 1),
    ]


def test_outage_without_autoscaler_touches_only_coredns() -> None:
    kube = FakeCoreDnsKube(replicas=3, autoscaler=None)
    coredns = CoreDns(kube)

    with coredns.outage(seconds=0):
        assert kube.coredns == 0

    assert kube.coredns == 3
    assert kube.calls == [("scale", "coredns", 0), ("scale", "coredns", 3)]


def test_outage_restores_autoscaler_when_probe_fails() -> None:
    kube = FakeCoreDnsKube(replicas=2, autoscaler=1)
    coredns = CoreDns(kube)

    with (
        pytest.raises(RuntimeError),
        coredns.outage(seconds=0),
    ):
        raise RuntimeError("проба упала")

    assert kube.coredns == 2
    assert kube.autoscaler == 1


class FakeProbe:
    """Проба, которой заранее заданы ответы: без потоков и kubectl."""

    def __init__(self, answers: list[bool]) -> None:
        self.samples = [
            ProbeSample(at=float(i), ok=ok, latency_s=0.001) for i, ok in enumerate(answers)
        ]


def test_wait_returns_when_every_probe_failed_and_recovered() -> None:
    probes = {"a": (FakeProbe([True, False, True]), object())}

    started = time.monotonic()
    assert _wait_outage_and_recovery(probes, timeout_s=5, quiet_after_s=60) is True
    assert time.monotonic() - started < 2


def test_wait_returns_after_quiet_window_when_dns_survived() -> None:
    """Отказ зоны не обязан ломать DNS: окно нулевое, ждать 15 минут нечего."""

    probes = {"a": (FakeProbe([True, True, True]), object())}

    started = time.monotonic()
    assert _wait_outage_and_recovery(probes, timeout_s=30, quiet_after_s=1) is True
    assert time.monotonic() - started < 5


def test_wait_keeps_waiting_while_probe_still_fails() -> None:
    probes = {"a": (FakeProbe([True, False]), object())}

    assert _wait_outage_and_recovery(probes, timeout_s=2, quiet_after_s=0.5) is False


class FakeAskVariant:
    """Вариант, у которого ответ Sentinel и разрешение имени заданы заранее."""

    def __init__(self, answer: str, *, resolve_error: Exception | None = None) -> None:
        self.spec = SimpleNamespace(master_group="mymaster")
        self.answer = answer
        self.resolve_error = resolve_error
        self.exec_calls: list[tuple[str, list[str], str | None]] = []
        self.kube = SimpleNamespace(exec=self._exec)

    def ask_sentinel(self, target, *args, timeout=None) -> str:
        return self.answer

    def _exec(self, pod, command, *, container=None, timeout=None) -> str:
        self.exec_calls.append((pod, list(command), container))
        if self.resolve_error:
            raise self.resolve_error
        return "10.0.0.1 host"


def test_ask_resolves_hostname_answer_through_dns() -> None:
    """Клиент разрешает имя из ответа Sentinel, поэтому проба делает то же."""

    variant = FakeAskVariant("redis-0.redis-headless.ns.svc.cluster.local\n6379")
    ask = _ask(variant, {"pod-0": SentinelTarget("pod-0", "sentinel")})

    assert ask("pod-0").startswith("redis-0")
    assert variant.exec_calls == [
        (
            "pod-0",
            ["getent", "hosts", "redis-0.redis-headless.ns.svc.cluster.local"],
            "sentinel",
        )
    ]


def test_ask_does_not_resolve_ip_answer() -> None:
    """groundhog2k анонсирует по IP: DNS ему не нужен, лишний exec не делается."""

    variant = FakeAskVariant("10.112.2.195\n6379")
    ask = _ask(variant, {"pod-0": SentinelTarget("pod-0", "redis-sentinel")})

    ask("pod-0")

    assert variant.exec_calls == []


def test_ask_fails_when_hostname_does_not_resolve() -> None:
    variant = FakeAskVariant(
        "redis-0.ns.svc.cluster.local\n6379", resolve_error=LabError("getent: not found")
    )
    ask = _ask(variant, {"pod-0": SentinelTarget("pod-0", "sentinel")})

    with pytest.raises(LabError):
        ask("pod-0")


class FakeProbeVariant:
    """Вариант, у которого известны поды и под мастера."""

    def __init__(self, pods: list[Pod], *, master: str) -> None:
        self._pods = pods
        self._master = master

    def sentinel_pods(self) -> list[Pod]:
        return self._pods

    def master(self):
        return SimpleNamespace(pod=self._master)


def _sentinel_pods() -> list[Pod]:
    return [
        Pod(name=f"pod-{i}", ip=f"10.0.0.{i}", node=f"node-{i}", phase="Running", ready=True)
        for i in range(3)
    ]


def test_probe_pods_excludes_master_pod() -> None:
    """Своё имя под мастера разрешает из /etc/hosts, а не через CoreDNS."""

    variant = FakeProbeVariant(_sentinel_pods(), master="pod-0")
    targets = {pod.name: SentinelTarget(pod.name, "sentinel") for pod in _sentinel_pods()}

    assert _probe_pods(variant, targets, stopped_node="") == ["pod-1", "pod-2"]


def test_probe_pods_excludes_pods_on_stopped_node() -> None:
    variant = FakeProbeVariant(_sentinel_pods(), master="pod-0")
    targets = {pod.name: SentinelTarget(pod.name, "sentinel") for pod in _sentinel_pods()}

    assert _probe_pods(variant, targets, stopped_node="node-1") == ["pod-2"]


def test_probe_pods_keeps_master_when_no_other_pods() -> None:
    variant = FakeProbeVariant(_sentinel_pods()[:1], master="pod-0")
    targets = {pod.name: SentinelTarget(pod.name, "sentinel") for pod in _sentinel_pods()}

    assert _probe_pods(variant, targets, stopped_node="") == ["pod-0"]
