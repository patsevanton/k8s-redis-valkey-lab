"""Адаптеры и реестр: логика варианта проверяется на фейковом kubectl.

Sentinel и CLUSTER NODES разбираются в base.py, поэтому здесь проверяется
главное: адрес из Sentinel/кластера превращается в правильный под, а
расхождение ответов Sentinel видно как split-brain.
"""

from __future__ import annotations

import pytest

from lab.models import LabError, Pod
from lab.parsing import parse_info
from variants import CLUSTER_VARIANTS, SENTINEL_VARIANTS, SPECS, create
from variants.base import Chart, SentinelVariant, Spec, helm_install_argv


class FakeKube:
    def __init__(self, pods: list[Pod], responses: dict[str, str | Exception]) -> None:
        self.pods = pods
        self.responses = responses
        self.deleted: list[tuple[str, int | None]] = []
        self.helm_calls: list[tuple[str, ...]] = []
        self.applied: list[str] = []

    def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
        return list(self.pods)

    def exec(
        self,
        pod: str,
        command,
        *,
        container: str | None = None,
        namespace: str | None = None,
        timeout: float | None = None,
    ) -> str:
        text = " ".join(command)
        for key, response in self.responses.items():
            if key == text or text.endswith(key):
                if isinstance(response, Exception):
                    raise response
                return response
        raise LabError(f"нет ответа для команды {text!r} на {pod}")

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        containers = [{"name": "redis", "image": "docker.io/redis:8.12.2"}]
        return {"spec": {"containers": containers}}

    def delete_pod(self, pod: str, *, wait: bool = False, grace: int | None = 0) -> None:
        self.deleted.append((pod, grace))

    def helm(self, *args: str) -> str:
        self.helm_calls.append(tuple(args))
        return ""

    def apply(self, path: str) -> str:
        self.applied.append(path)
        return ""

    def delete_file(self, path: str) -> str:
        return ""


def _pods(prefix: str, count: int = 3, *, node: str = "node-a") -> list[Pod]:
    return [
        Pod(
            name=f"{prefix}-{index}",
            ip=f"10.112.0.{index + 10}",
            node=node,
            phase="Running",
            ready=True,
        )
        for index in range(count)
    ]


SENTINEL_MASTER = "SENTINEL get-master-addr-by-name mymaster"
SENTINEL_CKQUORUM = "SENTINEL ckquorum mymaster"
SENTINEL_REPLICAS = "SENTINEL replicas mymaster"


def _sentinel_variant() -> SentinelVariant:
    responses = {
        SENTINEL_MASTER: "10.112.0.11\n6379",
        SENTINEL_CKQUORUM: "OK 3 usable Sentinels. Quorum and failover authorization can be reached",
        SENTINEL_REPLICAS: """\
name
10.112.0.10:6379
ip
10.112.0.10
port
6379
name
10.112.0.12:6379
ip
10.112.0.12
port
6379
""",
    }
    adapter = create("redis-cloudpirates", FakeKube(_pods("redis-cloudpirates"), responses))
    assert isinstance(adapter, SentinelVariant)
    return adapter


def test_sentinel_pods_follow_sentinel_selector() -> None:
    """У официального чарта Sentinel — отдельные поды, а не поды с данными.

    DNS-матрица строит пробы по `sentinel_pods()`: если взять `data_pods()`,
    у valkey-official пересечение с `sentinel_targets()` пустое и проба
    падает «все поды варианта на отказавшем узле».
    """

    spec = SPECS["valkey-official"]
    assert spec.sentinel_selector
    data = _pods("valkey-official", node="node-a")
    sentinels = _pods("valkey-official-sentinel", node="node-b")

    class SelectorKube(FakeKube):
        def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
            return sentinels if selector == spec.sentinel_selector else data

    variant = create("valkey-official", SelectorKube(data, {}))
    assert isinstance(variant, SentinelVariant)
    assert [pod.name for pod in variant.sentinel_pods()] == [pod.name for pod in sentinels]
    assert [target.pod for target in variant.sentinel_targets()] == [
        pod.name for pod in sentinels
    ]


def test_registry_has_all_four_variants() -> None:
    assert set(SPECS) == {
        "redis-cloudpirates",
        "redis-groundhog2k",
        "valkey-official",
        "valkey-operator",
    }
    assert set(SENTINEL_VARIANTS) == {
        "redis-cloudpirates",
        "redis-groundhog2k",
        "valkey-official",
    }
    assert set(CLUSTER_VARIANTS) == {"valkey-operator"}


def test_specs_reference_existing_files_and_pinned_versions() -> None:
    for name, spec in SPECS.items():
        assert spec.name == name
        assert spec.values_file is None or spec.values_file.exists(), name
        assert spec.cr_file is None or spec.cr_file.exists(), name
        chart = spec.chart or spec.operator_chart
        if chart is not None:
            assert chart.version and "latest" not in chart.version, name
            assert "latest" not in chart.ref, name


def test_unknown_variant_message() -> None:
    with pytest.raises(KeyError, match="неизвестный вариант"):
        create("redis-bitnami", FakeKube([], {}))


class NamespaceKube(FakeKube):
    """Фейковый kubectl, который различает namespace.

    Копии одного варианта различаются только namespace: поды у них называются
    одинаково. Поэтому `get_pods` обязан вернуть поды того namespace, который
    попросили, — иначе копия `b` видит поды `a`.
    """

    def __init__(self, pods: dict[str, list[Pod]]) -> None:
        super().__init__([], {})
        self.by_namespace = pods
        self.asked: list[str] = []
        self.namespace = ""

    def with_namespace(self, namespace: str) -> NamespaceKube:
        clone = NamespaceKube(self.by_namespace)
        clone.asked = self.asked
        clone.namespace = namespace
        return clone

    def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
        namespace = self.namespace if namespace is None else namespace
        self.asked.append(namespace)
        return list(self.by_namespace.get(namespace, []))


def test_copy_reads_only_its_namespace() -> None:
    """Копия `b` не должна выбрать поды копии `a`."""

    def pod(namespace: str, ip: str) -> Pod:
        return Pod(
            name="redis-cloudpirates-0",
            ip=ip,
            node="node-a",
            phase="Running",
            ready=True,
            namespace=namespace,
        )

    kube = NamespaceKube(
        {
            "redis-valkey-lab-a": [pod("redis-valkey-lab-a", "10.112.0.10")],
            "redis-valkey-lab-b": [pod("redis-valkey-lab-b", "10.112.0.11")],
        }
    )
    variant_b = create("redis-cloudpirates", kube, copy="b")
    assert variant_b.namespace == "redis-valkey-lab-b"
    assert variant_b.label == "redis-cloudpirates-b"
    pods = variant_b.pods()
    assert [item.namespace for item in pods] == ["redis-valkey-lab-b"]
    assert [item.ip for item in pods] == ["10.112.0.11"]
    assert set(kube.asked) == {"redis-valkey-lab-b"}


def test_copy_keeps_release_and_values() -> None:
    """Копии различаются только namespace: release и values те же."""

    kube = NamespaceKube({})
    first = create("redis-cloudpirates", kube, copy="a")
    second = create("redis-cloudpirates", kube, copy="b")
    assert first.spec.release == second.spec.release == SPECS["redis-cloudpirates"].release
    assert first.spec.values_file == second.spec.values_file
    assert first.namespace == "redis-valkey-lab-a"
    assert second.namespace == "redis-valkey-lab-b"
    assert create("redis-cloudpirates", kube).label == "redis-cloudpirates"


def test_unknown_copy_rejected() -> None:
    with pytest.raises(ValueError, match="неизвестная копия"):
        create("redis-cloudpirates", NamespaceKube({}), copy="c")


def test_operator_cr_gets_copy_namespace() -> None:
    """CR оператора применяется в namespace копии, а не в базовом."""

    kube = NamespaceKube({})
    variant = create("valkey-operator", kube, copy="b")
    manifest = variant.cr_manifest()
    assert "namespace: redis-valkey-lab-b" in manifest
    assert "namespace: redis-valkey-lab\n" not in manifest


def test_spec_requires_selector_and_group() -> None:
    with pytest.raises(ValueError, match="master_group"):
        Spec(name="broken", kind="sentinel", mode="replication", release="broken", pod_selector="a=b")
    with pytest.raises(ValueError, match="pod_selector"):
        Spec(name="broken", kind="cluster", mode="cluster", release="broken")


def test_helm_install_argv_uses_values_and_version() -> None:
    chart = Chart(ref="redis", version="2.5.1", repo="https://example.invalid")
    args = helm_install_argv(chart, "redis-groundhog2k", "redis-valkey-lab", values_file=None)
    assert args == [
        "upgrade",
        "--install",
        "redis-groundhog2k",
        "redis",
        "--version",
        "2.5.1",
        "-n",
        "redis-valkey-lab",
        "--create-namespace",
        "--repo",
        "https://example.invalid",
    ]
    args = helm_install_argv(chart, "r", "ns", values_file=SPECS["redis-groundhog2k"].values_file)
    assert args[-2:] == ["-f", str(SPECS["redis-groundhog2k"].values_file)]


def test_sentinel_master_resolves_to_pod() -> None:
    master = _sentinel_variant().master()
    assert (master.pod, master.ip, master.port, master.role) == (
        "redis-cloudpirates-1",
        "10.112.0.11",
        6379,
        "master",
    )


def test_sentinel_fqdn_resolves_by_pod_name() -> None:
    variant = _sentinel_variant()
    variant.kube.responses[SENTINEL_MASTER] = (
        "redis-cloudpirates-2.redis-cloudpirates-headless.redis-valkey-lab.svc.cluster.local\n6379"
    )
    assert variant.master().pod == "redis-cloudpirates-2"


def test_sentinel_replicas_and_nodes() -> None:
    variant = _sentinel_variant()
    assert [node.pod for node in variant.replicas()] == [
        "redis-cloudpirates-0",
        "redis-cloudpirates-2",
    ]
    assert {node.pod for node in variant.nodes()} == {
        "redis-cloudpirates-0",
        "redis-cloudpirates-1",
        "redis-cloudpirates-2",
    }


def test_sentinel_health_ok() -> None:
    health = _sentinel_variant().health()
    assert health.kind == "sentinel"
    assert (health.quorum, health.quorum_expected) == (3, 2)
    assert health.master_agreement is True
    assert health.ckquorum_ok is True
    assert health.ready is True


def test_sentinel_health_counts_only_responders() -> None:
    variant = _sentinel_variant()
    kube = variant.kube
    original = kube.exec

    def exec_with_failure(pod, command, **kwargs):
        if pod == "redis-cloudpirates-2":
            raise LabError("timeout")
        return original(pod, command, **kwargs)

    kube.exec = exec_with_failure  # type: ignore[method-assign]
    health = variant.health()
    assert health.quorum == 2
    assert health.ready is True


def test_sentinel_disagreement_is_split_brain() -> None:
    variant = _sentinel_variant()
    kube = variant.kube
    original = kube.exec

    def exec_conflict(pod, command, **kwargs):
        if command[-1] == "mymaster" and "get-master-addr-by-name" in command and pod.endswith("-0"):
            return "10.112.0.10\n6379"
        return original(pod, command, **kwargs)

    kube.exec = exec_conflict  # type: ignore[method-assign]
    health = variant.health()
    assert health.master_agreement is False
    assert health.ready is False


def test_sentinel_password_comes_from_values() -> None:
    adapter = create("valkey-official", FakeKube(_pods("valkey-official"), {}))
    command = adapter.sentinel_command("SENTINEL", "ckquorum", "mymaster")
    assert "--user" in command and "sentinel" in command
    assert "-a" in command
    assert command[-3:] == ["SENTINEL", "ckquorum", "mymaster"]


CLUSTER_NODES = """\
aaaa 10.112.0.20:6379@16379 myself,master - 0 0 1 connected 0-5460
bbbb 10.112.0.21:6379@16379 master - 0 0 2 connected 5461-10922
cccc 10.112.0.22:6379@16379 master - 0 0 3 connected 10923-16383
dddd 10.112.0.23:6379@16379 slave aaaa 0 0 1 connected
eeee 10.112.0.24:6379@16379 slave bbbb 0 0 2 connected
ffff 10.112.0.25:6379@16379 slave cccc 0 0 3 connected
"""

CLUSTER_INFO_OK = "cluster_state:ok\ncluster_slots_assigned:16384\ncluster_slots_fail:0\ncluster_known_nodes:6\n"


def _cluster_variant(info: str = CLUSTER_INFO_OK, nodes: str = CLUSTER_NODES):
    responses = {
        "redis-cli --no-auth-warning -p 6379 CLUSTER NODES": nodes,
        "redis-cli --no-auth-warning -p 6379 CLUSTER INFO": info,
    }
    pods = [
        Pod(f"valkey-cluster-{i}-0", f"10.112.0.2{i}", "node-a", "Running", True)
        for i in range(3)
    ]
    pods += [
        Pod(f"valkey-cluster-{i}-1", f"10.112.0.2{i + 3}", "node-b", "Running", True)
        for i in range(3)
    ]
    return create("valkey-operator", FakeKube(pods, responses))


def test_cluster_master_is_shard_with_slot_zero() -> None:
    master = _cluster_variant().master()
    assert (master.pod, master.ip) == ("valkey-cluster-0-0", "10.112.0.20")
    assert master.role == "master"


def test_cluster_health_ok() -> None:
    health = _cluster_variant().health()
    assert health.kind == "cluster"
    assert (health.cluster_state, health.slots_assigned, health.slots_fail) == ("ok", 16384, 0)
    assert health.known_nodes == 6
    assert health.ready is True


def test_cluster_slots_fail_is_not_ready() -> None:
    health = _cluster_variant(
        "cluster_state:fail\ncluster_slots_assigned:10923\ncluster_slots_fail:5461\n"
    ).health()
    assert health.ready is False


def test_cluster_overlapping_slots_detected() -> None:
    overlapping = CLUSTER_NODES.replace("5461-10922", "5000-10922")
    health = _cluster_variant(nodes=overlapping).health()
    assert health.master_agreement is False
    assert health.ready is False


def test_cluster_replicas() -> None:
    assert [node.pod for node in _cluster_variant().replicas()] == [
        "valkey-cluster-0-1",
        "valkey-cluster-1-1",
        "valkey-cluster-2-1",
    ]


def test_describe_reports_version_and_image() -> None:
    variant = _sentinel_variant()
    variant.kube.responses[
        "redis-cli --no-auth-warning -p 6379 INFO server"
    ] = "# Server\nredis_version:8.12.2\n"
    assert variant.server_version() == "8.12.2"
    described = variant.describe()
    assert described["server_version"] == "8.12.2"
    assert described["image"] == "docker.io/redis:8.12.2"
    assert described["mode"] == "replication"


def test_server_version_parses_valkey_info() -> None:
    assert parse_info("# Server\nvalkey_version:9.2.2\n")["server"]["valkey_version"] == "9.2.2"


def test_sentinel_pod_return_requires_replica_and_link_up() -> None:
    variant = _sentinel_variant()
    variant.kube.responses["INFO replication"] = (
        "# Replication\nrole:slave\nmaster_link_status:up\n"
    )
    state = variant.pod_return_state("redis-cloudpirates-0")
    assert state.exists and state.returned
    assert (state.role, state.master_link_status) == ("replica", "up")
    assert state.expected_role == "replica"

    variant.kube.responses["INFO replication"] = (
        "# Replication\nrole:master\nmaster_link_status:down\n"
    )
    state = variant.pod_return_state("redis-cloudpirates-0")
    assert not state.returned
    assert "replica" in state.reason

    variant.kube.responses["INFO replication"] = (
        "# Replication\nrole:slave\nmaster_link_status:down\n"
    )
    state = variant.pod_return_state("redis-cloudpirates-0")
    assert not state.returned
    assert "master_link_status=down" in state.reason


def test_cluster_pod_return_requires_replica_and_no_failed_slots() -> None:
    variant = _cluster_variant()
    state = variant.pod_return_state("valkey-cluster-0-1")
    assert state.exists and state.returned
    assert state.role == "replica"
    assert state.cluster_node is not None
    assert state.cluster_node["pod"] == "valkey-cluster-0-1"
    assert "CLUSTER" not in state.cluster_nodes or "slave" in state.cluster_nodes
    assert state.cluster_info["cluster_slots_fail"] == "0"

    failed = _cluster_variant(
        info="cluster_state:ok\ncluster_slots_assigned:16384\ncluster_slots_fail:2\n"
    )
    state = failed.pod_return_state("valkey-cluster-0-1")
    assert not state.returned
    assert "cluster_slots_fail=2" in state.reason


def test_cluster_pod_return_rejects_master_without_slots_and_accepts_failback() -> None:
    variant = _cluster_variant()
    lone_master = CLUSTER_NODES.replace(
        "dddd 10.112.0.23:6379@16379 slave aaaa 0 0 1 connected",
        "dddd 10.112.0.23:6379@16379 master - 0 0 1 connected",
    )
    variant.kube.responses["redis-cli --no-auth-warning -p 6379 CLUSTER NODES"] = lone_master
    state = variant.pod_return_state("valkey-cluster-0-1")
    assert not state.returned
    assert state.role == "master"
    assert "без слотов" in state.reason

    # При failback пересозданный под снова primary, но со слотами и репликой.
    state = _cluster_variant().pod_return_state("valkey-cluster-0-0")
    assert state.returned
    assert state.role == "master"
    assert "failback" in state.reason


def test_pod_return_missing_pod_is_not_returned() -> None:
    state = _sentinel_variant().pod_return_state("redis-cloudpirates-9")
    assert not state.exists and not state.returned
    assert "не найден" in state.reason
