"""DNS-аддоны: гашение CoreDNS не откатывается автоскейлером.

`kube-dns-autoscaler` в Managed K8s пересчитывает реплики CoreDNS по числу
узлов. Без его остановки `scale --replicas=0` живёт несколько секунд, и
ячейка «отказ DNS» меряет не отказ, а нормальную работу: без остановки
автоскейлера вместо нуля реплик остаётся две.
"""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lab.dns import (
    AUTOSCALER_DEPLOYMENT,
    NODELOCAL_DNS_IP,
    CoreDns,
    DirectDnsSample,
    EndpointSample,
    EndpointsWatch,
    NodeLocalDns,
    PodDnsConfig,
    ProbeSample,
    ProbeStage,
    direct_probe_script,
    dns_query_packet,
    last_answer_and_first_timeout,
    parse_direct_probe_line,
    resolv_conf_nameservers,
    resolv_conf_options,
    select_stop_node,
)
from lab.models import LabError, Pod
from lab.report import Report
from scenarios.test_dns_matrix import (
    DNS_MATRIX_VARIANTS,
    _ask,
    _dns_path,
    _matrix_variants,
    _metric_delta,
    _probe_pods,
    _wait_outage_and_recovery,
)
from variants.base import SentinelTarget


class FakeCoreDnsKube:
    def __init__(
        self,
        *,
        replicas: int = 2,
        autoscaler: int | None = 1,
        ready: bool = True,
        pod_nodes: list[str] | None = None,
    ) -> None:
        self.coredns = replicas
        self.autoscaler = autoscaler
        self.ready = ready
        self.calls: list[tuple[str, str, int]] = []
        self.pod_nodes = pod_nodes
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
        nodes = self.pod_nodes or [f"node-{i % 4}" for i in range(self.coredns)]
        return [
            Pod(
                name=f"coredns-{i}",
                ip="",
                node=nodes[i % len(nodes)],
                phase="Running",
                ready=self.ready,
            )
            for i in range(self.coredns)
        ]

    def node_zones(self) -> dict[str, str]:
        return dict(self.zones)


def test_dns_matrix_measures_only_redis_cloudpirates() -> None:
    """Issue #123: влияние NodeLocal DNSCache нужно только для cloudpirates."""

    assert DNS_MATRIX_VARIANTS == ("redis-cloudpirates",)


def test_dns_matrix_variants_env_override(monkeypatch) -> None:
    """Issue #240: отдельный прогон может выбрать другой вариант матрицы."""

    monkeypatch.delenv("E2E_DNS_MATRIX_VARIANTS", raising=False)
    assert _matrix_variants() == ("redis-cloudpirates",)

    monkeypatch.setenv("E2E_DNS_MATRIX_VARIANTS", "redis-groundhog2k")
    assert _matrix_variants() == ("redis-groundhog2k",)

    monkeypatch.setenv("E2E_DNS_MATRIX_VARIANTS", "redis-cloudpirates, redis-groundhog2k")
    assert _matrix_variants() == ("redis-cloudpirates", "redis-groundhog2k")


def test_wait_replicas_requires_ready_coredns_pods(monkeypatch) -> None:
    """Не готовая реплика CoreDNS не попадает в Endpoints: замер zone был бы 0 с."""

    monkeypatch.setattr("lab.dns.time.sleep", lambda _: None)
    kube = FakeCoreDnsKube(replicas=3, ready=False)

    with pytest.raises(LabError, match="готово 0"):
        CoreDns(kube).wait_replicas(3, timeout_s=0)

    kube.ready = True
    assert CoreDns(kube).wait_replicas(3, timeout_s=0).replicas == 3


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

    with pytest.raises(LabError) as exc_info:
        ask("pod-0")
    stages = exc_info.value.stages
    assert [stage.stage for stage in stages] == ["sentinel", "getent"]
    assert stages[0].ok is True
    assert stages[1].ok is False
    assert "getent: not found" in stages[1].error


def test_ask_records_stages_for_success() -> None:
    variant = FakeAskVariant("redis-0.ns.svc.cluster.local\n6379")
    ask = _ask(variant, {"pod-0": SentinelTarget("pod-0", "sentinel")})

    answer = ask("pod-0")

    assert [stage.stage for stage in answer.stages] == ["sentinel", "getent"]
    assert all(stage.ok for stage in answer.stages)
    assert answer.stages[0].command == "SENTINEL get-master-addr-by-name mymaster"
    assert answer.stages[1].command == "getent hosts redis-0.ns.svc.cluster.local"


def test_command_probe_keeps_pod_and_error_stage() -> None:
    from lab.dns import CommandProbe

    def ask(pod: str) -> str:
        if pod == "pod-0":
            stage = ProbeStage(
                at=0.0,
                stage="getent",
                command="getent hosts redis-0",
                ok=False,
                latency_s=1.0,
                error="LabError: timed out",
            )
            error = LabError("timed out")
            error.stages = (stage,)
            raise error
        return "10.0.0.1\n6379"

    probe = CommandProbe(
        ask,
        ["pod-0", "pod-1"],
        pod_meta={"pod-1": ("node-1", "zone-1")},
    )
    sample = probe._sample_once()

    assert sample.ok is True
    assert sample.pod == "pod-1"
    assert sample.zone == "zone-1"
    assert sample.value == "10.0.0.1\n6379"
    assert [attempt.pod for attempt in sample.attempts] == ["pod-0", "pod-1"]
    assert [attempt.ok for attempt in sample.attempts] == [False, True]
    assert [item.stage for item in sample.attempts[0].stages] == ["getent"]
    assert sample.attempts[0].stages[0].ok is False
    assert "LabError: timed out" in sample.attempts[0].error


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


class FakeNodeLocalKube:
    """Сервис kube-dns и Corefile CoreDNS для проверки рендера манифеста."""

    def __init__(self, *, domain: str | None = "cluster.local") -> None:
        self.domain = domain

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        if kind == "service" and name == "kube-dns":
            return {"spec": {"clusterIP": "10.96.0.2"}}
        if kind == "configmap" and name == "coredns" and self.domain:
            corefile = (
                ".:53 {\n"
                "    kubernetes cluster.local in-addr.arpa ip6.arpa {\n"
                "        pods insecure\n"
                "    }\n"
                "}\n"
            )
            return {"data": {"Corefile": corefile.replace("cluster.local", self.domain)}}
        raise LabError(f"нет {kind}/{name}")


def test_nodelocal_manifest_replaces_cluster_domain(tmp_path) -> None:
    """Без подстановки домена Corefile остаётся с `__PILLAR__DNS__DOMAIN__`."""

    manifest = tmp_path / "nodelocaldns.yaml"
    manifest.write_text(
        "metadata:\n"
        "  labels:\n"
        "    addonmanager.kubernetes.io/mode: Reconcile\n"
        "    kubernetes.io/cluster-service: \"true\"\n"
        "data:\n"
        "  Corefile: |\n"
        "    __PILLAR__DNS__DOMAIN__:53 {\n"
        "        bind __PILLAR__LOCAL__DNS__ __PILLAR__DNS__SERVER__\n"
        "        forward . __PILLAR__CLUSTER__DNS__\n"
        "    }\n"
        "        forward . __PILLAR__UPSTREAM__SERVERS__\n"
        "        args: [\"-localip\", \"__PILLAR__LOCAL__DNS__,__PILLAR__DNS__SERVER__\"]\n",
        encoding="utf-8",
    )

    rendered = NodeLocalDns(FakeNodeLocalKube(domain="lab.local"))._render(manifest)

    assert "lab.local:53" in rendered
    assert "bind 169.254.20.10 10.96.0.2" in rendered
    assert "__PILLAR__DNS__DOMAIN__" not in rendered
    # Эти два плейсхолдера заменяет сам node-cache при старте.
    assert "__PILLAR__CLUSTER__DNS__" in rendered
    assert "__PILLAR__UPSTREAM__SERVERS__" in rendered
    # Managed K8s удаляет DaemonSet с этими метками вне своего набора аддонов.
    assert "addonmanager.kubernetes.io/mode" not in rendered
    assert "kubernetes.io/cluster-service" not in rendered


def test_nodelocal_manifest_falls_back_to_cluster_local(tmp_path) -> None:
    manifest = tmp_path / "nodelocaldns.yaml"
    manifest.write_text("    __PILLAR__DNS__DOMAIN__:53 {}\n", encoding="utf-8")

    rendered = NodeLocalDns(FakeNodeLocalKube(domain=None))._render(manifest)

    assert rendered.startswith("    cluster.local:53")


class FakeNodeLocalApplyKube:
    """Kube с namespace варианта: проверяет, что apply идёт в kube-system."""

    def __init__(self, namespace: str = "redis-valkey-lab", state: dict | None = None) -> None:
        self.namespace = namespace
        self.state = state if state is not None else {
            "applied": [],
            "deleted": [],
            "ready": [],
            "installed": False,
            "rendered": "",
        }

    def with_namespace(self, namespace: str) -> FakeNodeLocalApplyKube:
        return FakeNodeLocalApplyKube(namespace, self.state)

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        if kind == "service" and name == "kube-dns":
            return {"spec": {"clusterIP": "10.96.0.2"}}
        if kind == "configmap" and name == "coredns":
            return {
                "data": {
                    "Corefile": ".:53 {\n    kubernetes cluster.local in-addr.arpa ip6.arpa\n}\n"
                }
            }
        raise LabError(f"нет {kind}/{name}")

    def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
        if self.state["installed"]:
            return [Pod(name="node-local-dns-x", ip="", node="node-0", phase="Running", ready=True)]
        return []

    def apply(self, path: str) -> str:
        self.state["applied"].append(self.namespace)
        self.state["rendered"] = Path(path).read_text(encoding="utf-8")
        self.state["installed"] = True
        return ""

    def delete_file(self, path: str) -> str:
        self.state["deleted"].append(self.namespace)
        self.state["installed"] = False
        return ""

    def wait_pods_ready(
        self, selector: str, *, timeout_s: float = 300, expected: int | None = None,
        namespace: str | None = None,
    ) -> list[Pod]:
        self.state["ready"].append((self.namespace, namespace))
        return self.get_pods(selector, namespace=namespace)


def test_nodelocal_apply_and_delete_go_to_kube_system(tmp_path, monkeypatch) -> None:
    manifest = tmp_path / "nodelocaldns.yaml"
    manifest.write_text("    __PILLAR__DNS__DOMAIN__:53 {}\n", encoding="utf-8")
    monkeypatch.setenv("E2E_NODELOCALDNS_MANIFEST", str(manifest))
    kube = FakeNodeLocalApplyKube()
    node_local = NodeLocalDns(kube)

    node_local.set_enabled(True)

    assert kube.state["applied"] == ["kube-system"]
    assert kube.state["ready"] == [("kube-system", None)]
    assert kube.state["rendered"].startswith("    cluster.local:53")

    node_local.set_enabled(False)

    assert kube.state["deleted"] == ["kube-system"]


def test_select_stop_node_respects_zone_and_node() -> None:
    kube = FakeCoreDnsKube(replicas=3)
    coredns = CoreDns(kube)

    assert select_stop_node(kube, coredns, zone="zone-2") == "node-2"
    assert select_stop_node(kube, coredns, node="node-2", zone="zone-2") == "node-2"
    # Если реплики CoreDNS в зоне нет, узел выбирается детерминированно:
    # сценарий перенесёт реплику на него перед остановкой.
    assert select_stop_node(kube, coredns, zone="zone-3") == "node-3"

    with pytest.raises(LabError, match="запрошена зона"):
        select_stop_node(kube, coredns, node="node-1", zone="zone-2")
    with pytest.raises(LabError, match="не найдена в кластере"):
        select_stop_node(kube, coredns, zone="zone-x")
    with pytest.raises(LabError, match="не найден в кластере"):
        select_stop_node(kube, coredns, node="node-x")


def test_select_stop_node_prefers_zone_node_with_coredns() -> None:
    """Не переносим реплику, если в зоне уже есть узел с CoreDNS."""

    kube = FakeCoreDnsKube(replicas=1, pod_nodes=["node-b"])
    kube.zones = {"node-a": "zone-x", "node-b": "zone-x"}
    coredns = CoreDns(kube)

    assert select_stop_node(kube, coredns, zone="zone-x") == "node-b"


class FakeEndpointsKube:
    def __init__(
        self, ips: list[str], *, not_ready: list[str] | None = None
    ) -> None:
        self.ips = ips
        self.not_ready = list(not_ready or [])

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        assert kind == "endpoints" and name == "kube-dns" and namespace == "kube-system"
        return {
            "subsets": [
                {
                    "addresses": [{"ip": ip} for ip in self.ips],
                    "notReadyAddresses": [{"ip": ip} for ip in self.not_ready],
                },
            ]
        }


def test_endpoints_watch_reads_and_finds_removal() -> None:
    watch = EndpointsWatch(FakeEndpointsKube(["10.0.0.1", "10.0.0.2"]))
    assert watch._read() == (("10.0.0.1", "10.0.0.2"), ())

    watch.samples = [
        EndpointSample(
            at=10.0,
            addresses=("10.0.0.1", "10.0.0.2"),
            not_ready_addresses=("10.0.0.2",),
        ),
        EndpointSample(
            at=11.0,
            addresses=("10.0.0.1",),
            not_ready_addresses=("10.0.0.2",),
        ),
        EndpointSample(
            at=12.0,
            addresses=("10.0.0.1",),
            not_ready_addresses=("10.0.0.2",),
        ),
        EndpointSample(at=13.0, addresses=("10.0.0.1",), not_ready_addresses=()),
    ]
    assert watch.removal_after(9.5, ["10.0.0.2"]) == 1.5
    assert watch.removal_after(11.5, ["10.0.0.2"]) == 0.5
    assert watch.removal_after(9.5, ["10.0.0.9"]) == 0.5
    assert watch.removal_after(9.5, []) is None
    assert watch.removal_after(9.5, ["10.0.0.2"], field="notReadyAddresses") == 3.5
    assert watch.removal_after(9.5, ["10.0.0.9"], field="notReadyAddresses") is None
    assert watch.not_ready_seen(["10.0.0.2"]) is True
    assert watch.not_ready_seen(["10.0.0.9"]) is False


def test_direct_probe_packet_and_script() -> None:
    packet = dns_query_packet()
    assert packet[:12] == bytes.fromhex("4c4101000001000000000000")
    assert b"kubernetes" in packet and b"cluster" in packet

    script = direct_probe_script(["10.0.0.7"], timeout_s=0.5, interval_s=0.2)
    assert "/dev/udp/$ip/53" in script
    assert "read -r -n 1 -t 0.5" in script
    assert "read -r -t 0.05 stop_line" in script
    assert "stop_rc=$?" in script
    assert "{ exec 3<&-; } 2>/dev/null" in script
    assert "sleep 0.15" in script
    assert "for ip in 10.0.0.7" in script


def test_direct_probe_line_parser() -> None:
    assert parse_direct_probe_line("10.0.0.7 ok 1 ") == ("10.0.0.7", "ok", 1, None)
    assert parse_direct_probe_line("10.0.0.7 timeout 501 timeout") == (
        "10.0.0.7",
        "timeout",
        501,
        "timeout",
    )
    assert parse_direct_probe_line("10.0.0.7 error 2 read_rc=1") == (
        "10.0.0.7",
        "error",
        2,
        "read_rc=1",
    )
    assert parse_direct_probe_line("bash: line 1: ...") is None


def test_last_answer_and_first_timeout() -> None:
    def sample(at: float, ok: bool) -> DirectDnsSample:
        return DirectDnsSample(
            at=at,
            finished_at=at + 0.001,
            ip="10.0.0.7",
            ok=ok,
            status="ok" if ok else "timeout",
            latency_s=0.001,
            error=None if ok else "timeout",
        )

    samples = [sample(9.0, True), sample(10.0, True), sample(10.2, False), sample(20.0, True)]
    last_ok, timeout = last_answer_and_first_timeout(samples, since=9.5, until=15.0)
    assert last_ok is not None and last_ok.ok
    assert last_ok.finished_at == 10.001
    assert timeout is not None and timeout.status == "timeout"
    assert timeout.finished_at == pytest.approx(10.201)


class FakeNodeLocalMetricsKube:
    def __init__(self, metrics: dict[str, str]) -> None:
        self.metrics = metrics

    def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
        return [
            Pod(name=name, ip="", node=f"node-{i}", phase="Running", ready=True)
            for i, name in enumerate(self.metrics)
        ]

    def pod_metrics(
        self, pod: str, port: int, *, namespace: str | None = None, path: str = "metrics"
    ) -> str:
        assert port == 9253 and namespace == "kube-system"
        return self.metrics[pod]


def test_nodelocal_metrics_and_ttl_are_parsed() -> None:
    kube = FakeNodeLocalMetricsKube(
        {
            "node-local-dns-a": (
                "# TYPE coredns_cache_misses_total counter\n"
                'coredns_cache_misses_total{server="dns://:53"} 10\n'
                'coredns_cache_hits_total{server="dns://:53"} 40\n'
                'coredns_cache_entries{server="dns://:53",type="success"} 7\n'
            ),
            "node-local-dns-b": (
                'coredns_cache_misses_total{server="dns://:53"} 5\n'
                'coredns_cache_hits_total{server="dns://:53"} 2\n'
            ),
        }
    )
    node_local = NodeLocalDns(kube)

    by_pod = node_local.metrics_by_pod()
    assert by_pod["node-local-dns-a"]["coredns_cache_misses_total"] == 10.0
    assert node_local.metrics()["coredns_cache_hits_total"] == 42.0
    assert (
        _metric_delta(
            by_pod,
            {
                **by_pod,
                "node-local-dns-a": {"coredns_cache_misses_total": 17.0},
                "node-local-dns-b": {"coredns_cache_misses_total": 8.0},
            },
            "misses_total",
        )
        == 10
    )


class FakeCoreDnsMetricsKube:
    def __init__(self, metrics: dict[str, str]) -> None:
        self.metrics = metrics

    def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
        assert selector == "k8s-app=kube-dns" and namespace == "kube-system"
        return [
            Pod(name=name, ip="", node=f"node-{i}", phase="Running", ready=True)
            for i, name in enumerate(self.metrics)
        ]

    def pod_metrics(
        self, pod: str, port: int, *, namespace: str | None = None, path: str = "metrics"
    ) -> str:
        assert port == 9153 and namespace == "kube-system"
        return self.metrics[pod]


def test_coredns_metrics_are_parsed_on_port_9153() -> None:
    kube = FakeCoreDnsMetricsKube(
        {
            "coredns-a": (
                'coredns_cache_requests_total{server="dns://:53"} 100\n'
                'coredns_cache_misses_total{server="dns://:53"} 10\n'
                'coredns_cache_hits_total{server="dns://:53"} 90\n'
            ),
            "coredns-b": (
                'coredns_cache_requests_total{server="dns://:53"} 50\n'
                'coredns_cache_misses_total{server="dns://:53"} 5\n'
            ),
        }
    )
    coredns = CoreDns(kube)

    by_pod = coredns.metrics_by_pod()
    assert by_pod["coredns-a"]["coredns_cache_requests_total"] == 100.0
    assert by_pod["coredns-b"]["coredns_cache_misses_total"] == 5.0
    assert "coredns_cache_hits_total" not in by_pod["coredns-b"]


class FakeNodeLocalConfigKube:
    def __init__(self, corefile: str) -> None:
        self.corefile = corefile

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        assert kind == "configmap" and name == "node-local-dns" and namespace == "kube-system"
        return {"data": {"Corefile": self.corefile}}


def test_nodelocal_corefile_ttl() -> None:
    corefile = (
        "cluster.local:53 {\n"
        "    cache {\n"
        "        success 9984 30\n"
        "        denial 9984 5\n"
        "    }\n"
        "}\n"
    )
    assert NodeLocalDns(FakeNodeLocalConfigKube(corefile)).corefile_ttl() == {
        "ttl_s": 30,
        "denial_ttl_s": 5,
    }
    plain = ".:53 {\n    cache 30\n}\n"
    assert NodeLocalDns(FakeNodeLocalConfigKube(plain)).corefile_ttl() == {
        "ttl_s": 30,
        "denial_ttl_s": None,
    }


def test_resolv_conf_parses_nameservers_and_options() -> None:
    content = (
        "search redis-valkey-lab.svc.cluster.local svc.cluster.local cluster.local\n"
        "nameserver 169.254.20.10\n"
        "nameserver 10.96.0.2\n"
        "options ndots:2 timeout:1 attempts:2 edns0\n"
    )

    assert resolv_conf_nameservers(content) == ("169.254.20.10", "10.96.0.2")
    assert resolv_conf_options(content) == {
        "ndots": "2",
        "timeout": "1",
        "attempts": "2",
        "edns0": None,
    }


def _merge_dict(target: dict, patch: dict) -> None:
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            child = target.get(key)
            if not isinstance(child, dict):
                child = {}
                target[key] = child
            _merge_dict(child, value)
        else:
            target[key] = value


class FakePodDnsKube:
    """StatefulSet варианта и merge-patch через `kubectl patch`."""

    def __init__(self, template_spec: dict | None = None) -> None:
        self.statefulset = {
            "metadata": {"name": "redis-cloudpirates", "namespace": "redis-valkey-lab"},
            "spec": {
                "updateStrategy": {"type": "RollingUpdate"},
                "template": {
                    "metadata": {
                        "labels": {"app.kubernetes.io/instance": "redis-cloudpirates"}
                    },
                    "spec": copy.deepcopy(template_spec or {}),
                },
            },
        }
        self.patches: list[dict] = []

    def base(self, namespace: str | None = None) -> list[str]:
        return ["kubectl", "-n", namespace or ""]

    def list_objects(self, kind: str, *, namespace: str | None = None) -> list[dict]:
        assert kind == "statefulset"
        return [copy.deepcopy(self.statefulset)]

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        assert kind == "statefulset"
        return copy.deepcopy(self.statefulset)

    def run(self, args, *, timeout=None) -> str:
        assert args[3:5] == ["patch", "statefulset"]
        payload = json.loads(args[-1])
        self.patches.append(payload)
        _merge_dict(self.statefulset, payload)
        return ""


def test_pod_dns_config_forces_nodelocal_and_restores() -> None:
    """ClusterFirst + nameservers не перехватывает DNS: нужен dnsPolicy None."""

    kube = FakePodDnsKube(
        {
            "dnsPolicy": "ClusterFirst",
            "dnsConfig": {"options": [{"name": "ndots", "value": "2"}]},
        }
    )
    controller = PodDnsConfig(
        kube,
        namespace="redis-valkey-lab",
        selector="app.kubernetes.io/instance=redis-cloudpirates",
        cluster="cluster.local",
    )
    backups = controller.capture()

    assert controller.force(backups) is True
    spec = kube.statefulset["spec"]
    assert spec["updateStrategy"]["type"] == "OnDelete"
    pod_spec = spec["template"]["spec"]
    assert pod_spec["dnsPolicy"] == "None"
    assert pod_spec["dnsConfig"]["nameservers"] == [NODELOCAL_DNS_IP]
    assert pod_spec["dnsConfig"]["searches"] == [
        "redis-valkey-lab.svc.cluster.local",
        "svc.cluster.local",
        "cluster.local",
    ]
    assert pod_spec["dnsConfig"]["options"] == [{"name": "ndots", "value": "2"}]

    assert controller.force(backups) is False
    assert controller.restore(backups) is True
    pod_spec = kube.statefulset["spec"]["template"]["spec"]
    assert pod_spec["dnsPolicy"] == "ClusterFirst"
    assert "nameservers" not in pod_spec["dnsConfig"]
    assert "searches" not in pod_spec["dnsConfig"]
    assert pod_spec["dnsConfig"]["options"] == [{"name": "ndots", "value": "2"}]
    assert controller.restore(backups) is False

    controller.restore_update_strategy(backups)
    assert kube.statefulset["spec"]["updateStrategy"]["type"] == "RollingUpdate"


def test_pod_dns_config_capture_fails_without_statefulset() -> None:
    kube = FakePodDnsKube()
    controller = PodDnsConfig(kube, namespace="other", selector="app=other")

    with pytest.raises(LabError, match="нет StatefulSet"):
        controller.capture()


def test_dns_path_requires_nodelocal_nameserver_and_counters() -> None:
    valid_resolv = {
        "redis-cloudpirates": {
            "pod-1": {"ok": True, "nameservers": [NODELOCAL_DNS_IP]},
        }
    }
    valid_probe = {
        "redis-cloudpirates": {
            "ok": True,
            "coredns_cache_requests": 2,
            "node_local_requests": 1,
        }
    }
    result = _dns_path(valid_resolv, valid_probe, node_local_dns=True)
    assert result["path_valid"] is True
    assert result["resolv_matches"] is True
    assert result["probes_match"] is True

    wrong_resolv = {
        "redis-cloudpirates": {
            "pod-1": {"ok": True, "nameservers": ["10.96.0.2"]},
        }
    }
    assert (
        _dns_path(wrong_resolv, valid_probe, node_local_dns=True)["path_valid"]
        is False
    )
    zero_nodelocal = {
        "redis-cloudpirates": {
            "ok": True,
            "coredns_cache_requests": 2,
            "node_local_requests": 0,
        }
    }
    assert (
        _dns_path(valid_resolv, zero_nodelocal, node_local_dns=True)["path_valid"]
        is False
    )


def test_dns_path_plain_forbids_nodelocal_and_requires_coredns() -> None:
    resolv = {
        "redis-cloudpirates": {
            "pod-1": {"ok": True, "nameservers": ["10.96.0.2"]},
        }
    }
    probe = {
        "redis-cloudpirates": {
            "ok": True,
            "coredns_cache_requests": 1,
            "node_local_requests": None,
        }
    }
    assert _dns_path(resolv, probe, node_local_dns=False)["path_valid"] is True

    wrong = {
        "redis-cloudpirates": {
            "pod-1": {"ok": True, "nameservers": [NODELOCAL_DNS_IP]},
        }
    }
    assert _dns_path(wrong, probe, node_local_dns=False)["path_valid"] is False
    no_coredns = {
        "redis-cloudpirates": {
            "ok": True,
            "coredns_cache_requests": 0,
            "node_local_requests": None,
        }
    }
    assert _dns_path(resolv, no_coredns, node_local_dns=False)["path_valid"] is False


def test_report_mark_dns_cell_updates_validity() -> None:
    report = Report({"id": "test"})
    cell = report.add_dns_cell(
        core_dns_replicas=3,
        core_dns_zones=["zone-1"],
        node_local_dns=True,
        killed_zone="",
        outage="dns",
        valid=True,
    )

    report.mark_dns_cell(cell, valid=False)

    data = report.to_dict()
    assert data["dns_matrix"][0]["valid"] is False
