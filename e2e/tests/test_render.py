"""pr-режим: рендер чартов, схемы kubeconform, CRD и политика стенда.

Тесты этого файла требуют helm, kubeconform и сеть (чарты и CRD-схемы
скачиваются). Без утилит они пропускаются, а не падают.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
import yaml

from checks.render import (
    NODELOCAL_CHART,
    NODELOCAL_NAMESPACE,
    NODELOCAL_RELEASE,
    NODELOCAL_VALUES,
    CheckError,
    helm_bin,
    kubeconform_bin,
    render_chart,
    repo_yaml_files,
    validate,
    yamllint,
)
from variants import SPECS
from variants.base import REPO_ROOT

pytestmark = pytest.mark.render

HELM_VARIANTS = ("redis-cloudpirates", "redis-groundhog2k", "valkey-official")
OPERATOR_VARIANTS = ("valkey-operator",)
ADDON_VARIANTS = ("node-local-dns",)


def _docs(manifests: str) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(manifests) if isinstance(doc, dict)]


def _selector_matches(selector: str, labels: dict[str, str]) -> bool:
    requirements = [part.split("=", 1) for part in selector.split(",")]
    return all(labels.get(key) == value for key, value in requirements)


@pytest.fixture(scope="session")
def renders() -> dict[str, str]:
    if not helm_bin():
        pytest.skip("helm не найден")
    if not kubeconform_bin():
        pytest.skip("kubeconform не найден")
    rendered: dict[str, str] = {}
    for name, spec in SPECS.items():
        chart = spec.chart or spec.operator_chart
        if chart is None:
            continue
        namespace = spec.namespace if spec.chart else (spec.operator_namespace or spec.namespace)
        try:
            rendered[name] = render_chart(chart, spec.release, namespace, spec.values_file)
        except CheckError as exc:
            pytest.fail(f"{name}: {exc}")
    try:
        rendered["node-local-dns"] = render_chart(
            NODELOCAL_CHART,
            NODELOCAL_RELEASE,
            NODELOCAL_NAMESPACE,
            NODELOCAL_VALUES,
        )
    except CheckError as exc:
        pytest.fail(f"node-local-dns: {exc}")
    return rendered


@pytest.fixture(scope="session")
def cr_manifests() -> dict[str, str]:
    return {
        name: spec.cr_file.read_text(encoding="utf-8")
        for name, spec in SPECS.items()
        if spec.cr_file is not None
    }


def test_yamllint_clean() -> None:
    findings = yamllint(repo_yaml_files(), config=REPO_ROOT / "e2e" / ".yamllint")
    assert findings == [], "\n".join(findings)


@pytest.mark.parametrize("name", [*HELM_VARIANTS, *OPERATOR_VARIANTS, *ADDON_VARIANTS])
def test_chart_renders_and_validates(renders: dict[str, str], name: str) -> None:
    result = validate(renders[name])
    assert result.errors == []
    assert result.invalid == 0
    assert result.valid > 0


def test_nodelocal_dns_renders_cilium_lrp_and_upstream(renders: dict[str, str]) -> None:
    """Чарт NodeLocal в Cilium-режиме: LRP на kube-dns, Service upstream и Corefile."""

    docs = _docs(renders["node-local-dns"])
    kinds = {doc.get("kind") for doc in docs}
    assert {
        "ConfigMap",
        "DaemonSet",
        "Service",
        "ServiceAccount",
        "CiliumLocalRedirectPolicy",
    } <= kinds
    assert all(
        (doc.get("metadata") or {}).get("namespace") in {None, NODELOCAL_NAMESPACE}
        for doc in docs
    )
    cluster_scoped = [doc for doc in docs if doc.get("kind") in CLUSTER_SCOPED_KINDS]
    assert cluster_scoped == []

    configmap = next(doc for doc in docs if doc.get("kind") == "ConfigMap")
    corefile = configmap["data"]["Corefile"]
    assert "cluster.local:53 {" in corefile
    assert "bind 0.0.0.0" in corefile
    assert "forward . __PILLAR__CLUSTER__DNS__" in corefile
    assert "forward . __PILLAR__UPSTREAM__SERVERS__" in corefile
    # Обратные зоны для PTR подов и сервисов идут в CoreDNS, а не на upstream
    # узла: иначе `getent hosts <ip>` не находит имя пода.
    for zone in ("in-addr.arpa", "ip6.arpa"):
        assert re.search(
            rf"{re.escape(zone)}:53 \{{.*?forward \. __PILLAR__CLUSTER__DNS__",
            corefile,
            re.DOTALL,
        ), f"{zone} должна пересылаться в CoreDNS"
    # Шаблон чарта печатает `ttl` с окружающими пробелами, поэтому в
    # Corefile между числами оказывается больше одного пробела.
    assert re.search(r"success\s+9984\s+30\b", corefile)
    assert re.search(r"denial\s+9984\s+5\b", corefile)

    daemonset = next(doc for doc in docs if doc.get("kind") == "DaemonSet")
    pod_spec = daemonset["spec"]["template"]["spec"]
    assert "hostNetwork" not in pod_spec
    container = pod_spec["containers"][0]
    assert container["image"] == "registry.k8s.io/dns/k8s-dns-node-cache:1.23.0"
    assert container["args"][container["args"].index("-localip") + 1] == "10.96.0.2"
    assert container["args"][container["args"].index("-upstreamsvc") + 1] == "kube-dns-upstream"
    assert {port["name"] for port in container["ports"]} == {"metrics", "dns", "dns-tcp"}

    service = next(doc for doc in docs if doc.get("kind") == "Service")
    assert service["metadata"]["name"] == "kube-dns-upstream"
    assert service["spec"]["selector"] == {"k8s-app": "kube-dns"}

    lrp = next(doc for doc in docs if doc.get("kind") == "CiliumLocalRedirectPolicy")
    assert lrp["metadata"]["name"] == "node-local-dns"
    frontend = lrp["spec"]["redirectFrontend"]
    assert frontend["addressMatcher"]["ip"] == "10.96.0.2"
    assert {port["protocol"] for port in frontend["addressMatcher"]["toPorts"]} == {
        "UDP",
        "TCP",
    }
    backend = lrp["spec"]["redirectBackend"]["localEndpointSelector"]["matchLabels"]
    assert backend == {
        "app.kubernetes.io/name": "node-local-dns",
        "app.kubernetes.io/instance": "node-local-dns",
    }


@pytest.mark.parametrize("name", list(OPERATOR_VARIANTS))
def test_operator_chart_installs_controller(renders: dict[str, str], name: str) -> None:
    kinds = {doc.get("kind") for doc in _docs(renders[name])}
    assert "Deployment" in kinds
    assert "CustomResourceDefinition" in kinds


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_helm_values_reach_rendered_objects(renders: dict[str, str], name: str) -> None:
    docs = _docs(renders[name])
    statefulsets = [doc for doc in docs if doc.get("kind") == "StatefulSet"]
    assert statefulsets, f"{name}: нет StatefulSet"

    data_statefulset = next(
        (doc for doc in statefulsets if doc["spec"].get("volumeClaimTemplates")), None
    )
    assert data_statefulset is not None, f"{name}: нет StatefulSet с PVC"
    assert data_statefulset["spec"]["replicas"] == 3

    pdbs = [doc for doc in docs if doc.get("kind") == "PodDisruptionBudget"]
    assert pdbs and all(doc["spec"]["maxUnavailable"] == 1 for doc in pdbs)

    storage = data_statefulset["spec"]["volumeClaimTemplates"][0]["spec"]
    assert storage["storageClassName"] == "yc-network-ssd"
    # 40 ГиБ — два блока размещения network-ssd: производительность диска в
    # Yandex Cloud считается блоками по 32 ГиБ, и на 10 ГиБ запись упиралась
    # в 15 МБ/с.
    assert storage["resources"]["requests"]["storage"] == "40Gi"

    images = [
        container["image"]
        for doc in docs
        if doc.get("kind") in {"StatefulSet", "Deployment", "Pod"}
        for container in doc["spec"]["template"]["spec"]["containers"]
    ]
    assert images
    assert all(":latest" not in image for image in images)


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_pod_selector_matches_rendered_pods(renders: dict[str, str], name: str) -> None:
    selector = SPECS[name].pod_selector
    labels = [
        doc["spec"]["template"]["metadata"]["labels"]
        for doc in _docs(renders[name])
        if doc.get("kind") in {"StatefulSet", "Deployment"}
    ]
    assert any(_selector_matches(selector, label_set) for label_set in labels), (
        f"{name}: селектор {selector!r} не совпал ни с одним pod template"
    )


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_charts_do_not_render_service_monitor(renders: dict[str, str], name: str) -> None:
    """ServiceMonitor дал бы второй скрейп тех же подов поверх PodMonitor/VMPodScrape."""

    kinds = {doc.get("kind") for doc in _docs(renders[name])}
    assert "ServiceMonitor" not in kinds


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_charts_render_at_most_one_pod_monitor(
    renders: dict[str, str], name: str
) -> None:
    """PodMonitor чарта допустим только у вариантов без собственного VMPodScrape."""

    monitors = [doc for doc in _docs(renders[name]) if doc.get("kind") == "PodMonitor"]
    if name == "redis-cloudpirates":
        assert monitors == []
    else:
        assert len(monitors) == 1


def test_groundhog2k_pod_monitor_scrapes_only_data_pods(renders: dict[str, str]) -> None:
    docs = _docs(renders["redis-groundhog2k"])
    monitor = next(doc for doc in docs if doc.get("kind") == "PodMonitor")
    spec = monitor["spec"]
    endpoints = spec["podMetricsEndpoints"]
    assert len(endpoints) == 1
    assert endpoints[0]["port"] == "exporter"
    assert endpoints[0]["path"] == "/metrics"
    # Без namespaceSelector PodMonitor выбирает поды только своего namespace,
    # поэтому у копии в <namespace>-b свой PodMonitor в своём namespace.
    assert "namespaceSelector" not in spec
    selector = spec["selector"]["matchLabels"]
    assert selector == {
        "app.kubernetes.io/name": "redis",
        "app.kubernetes.io/instance": "redis-groundhog2k",
    }


def test_valkey_official_pod_monitor_scrapes_only_data_pods(renders: dict[str, str]) -> None:
    docs = _docs(renders["valkey-official"])
    monitor = next(doc for doc in docs if doc.get("kind") == "PodMonitor")
    spec = monitor["spec"]
    endpoints = spec["podMetricsEndpoints"]
    assert len(endpoints) == 1
    assert endpoints[0]["port"] == "metrics"
    assert endpoints[0]["interval"] == "30s"
    selector = spec["selector"]["matchLabels"]
    assert selector == {
        "app.kubernetes.io/name": "valkey",
        "app.kubernetes.io/instance": "valkey-official",
    }
    assert spec["namespaceSelector"] == {"matchNames": [SPECS["valkey-official"].namespace]}


@pytest.mark.parametrize("name", list(OPERATOR_VARIANTS))
def test_operator_chart_uses_pinned_versions(renders: dict[str, str], name: str) -> None:
    images = [
        container["image"]
        for doc in _docs(renders[name])
        if doc.get("kind") == "Deployment"
        for container in doc["spec"]["template"]["spec"]["containers"]
    ]
    assert images
    assert all(":latest" not in image for image in images)


def test_cr_manifests_match_crd_schemas(cr_manifests: dict[str, str]) -> None:
    if not kubeconform_bin():
        pytest.skip("kubeconform не найден")
    assert set(cr_manifests) == set(OPERATOR_VARIANTS)
    for name, manifests in cr_manifests.items():
        result = validate(manifests)
        assert result.ok, f"{name}: {result.errors}"
        assert result.valid == 1


def test_manifests_are_multi_document(renders: dict[str, str]) -> None:
    for name, manifests in renders.items():
        docs = _docs(manifests)
        assert len(docs) > 1, f"{name}: ожидался многодокументный вывод"


# Ресурсы, которые не делятся по namespace: если чарт создаёт такой объект,
# две копии в одном кластере столкнутся именами.
CLUSTER_SCOPED_KINDS = frozenset(
    {
        "APIService",
        "ClusterRole",
        "ClusterRoleBinding",
        "CustomResourceDefinition",
        "MutatingWebhookConfiguration",
        "Namespace",
        "PersistentVolume",
        "PriorityClass",
        "StorageClass",
        "ValidatingWebhookConfiguration",
    }
)


def _names(docs: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return sorted(
        (str(doc.get("kind")), str((doc.get("metadata") or {}).get("name"))) for doc in docs
    )


def _explicit_namespaces(docs: list[dict[str, Any]]) -> set[str]:
    return {
        str(namespace)
        for doc in docs
        if (namespace := (doc.get("metadata") or {}).get("namespace")) is not None
    }


def _pod_template_labels(docs: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    """Метки pod template: у копий они должны совпадать один в один."""

    import json

    labels: list[tuple[str, str, str]] = []
    for doc in docs:
        template = ((doc.get("spec") or {}).get("template") or {}).get("metadata") or {}
        if template.get("labels"):
            labels.append(
                (
                    str(doc.get("kind")),
                    str((doc.get("metadata") or {}).get("name")),
                    json.dumps(template["labels"], sort_keys=True, ensure_ascii=False),
                )
            )
    return sorted(labels)


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_two_copies_render_into_different_namespaces(name: str) -> None:
    """Две копии одного чарта: те же имена и метки, разные namespace.

    Это pr-проверка сценария `coexistence`: два приложения ставят один чарт с
    одинаковым release name и values в разные namespace. Кластерных ресурсов у
    трёх чартов нет, поэтому копии не сталкиваются.
    """

    if not helm_bin():
        pytest.skip("helm не найден")
    spec = SPECS[name]
    chart = spec.chart
    assert chart is not None
    namespace = spec.namespace
    first_ns = f"{namespace}-a"
    second_ns = f"{namespace}-b"
    first = _docs(render_chart(chart, spec.release, first_ns, spec.values_file))
    second = _docs(render_chart(chart, spec.release, second_ns, spec.values_file))

    cluster_scoped = [doc for doc in first + second if doc.get("kind") in CLUSTER_SCOPED_KINDS]
    assert cluster_scoped == [], (
        f"{name}: чарт создаёт cluster-scoped ресурсы, две копии столкнутся: "
        f"{[doc.get('kind') for doc in cluster_scoped]}"
    )

    names_first = _names(first)
    names_second = _names(second)
    assert names_first, f"{name}: чарт ничего не отрендерил"
    assert names_first == names_second, f"{name}: имена копий разошлись"
    # Часть чартов не пишет metadata.namespace вовсе (groundhog2k): helm
    # подставляет namespace только там, где шаблон его выводит. Явно заданный
    # namespace обязан совпасть с namespace копии.
    assert _explicit_namespaces(first) <= {first_ns}, (
        f"{name}: namespace копии a не совпал: {_explicit_namespaces(first)}"
    )
    assert _explicit_namespaces(second) <= {second_ns}, (
        f"{name}: namespace копии b не совпал: {_explicit_namespaces(second)}"
    )
    assert _pod_template_labels(first) == _pod_template_labels(second), (
        f"{name}: метки pod template у копий разошлись"
    )


@pytest.mark.parametrize("name", ["redis-groundhog2k", "valkey-official"])
def test_two_copies_render_own_pod_monitor_per_namespace(name: str) -> None:
    """У каждой копии свой PodMonitor в своём namespace, иначе копия `b` теряется."""

    if not helm_bin():
        pytest.skip("helm не найден")
    spec = SPECS[name]
    chart = spec.chart
    assert chart is not None
    for copy in ("a", "b"):
        namespace = f"{spec.namespace}-{copy}"
        docs = _docs(render_chart(chart, spec.release, namespace, spec.values_file))
        monitors = [doc for doc in docs if doc.get("kind") == "PodMonitor"]
        assert len(monitors) == 1, f"{name}/{copy}: ожидался один PodMonitor"
        monitor = monitors[0]
        assert monitor["spec"]["selector"]["matchLabels"] == {
            "app.kubernetes.io/name": "valkey" if name == "valkey-official" else "redis",
            "app.kubernetes.io/instance": spec.release,
        }
        if name == "valkey-official":
            # Оба чарта не пишут metadata.namespace в PodMonitor: Helm ставит
            # его в namespace релиза. Valkey к тому же явно ограничивает
            # matchNames этим namespace, чтобы не цеплять поды других копий.
            assert monitor["spec"]["namespaceSelector"] == {"matchNames": [namespace]}
        else:
            # groundhog2k полагается на неявный namespace релиза: без
            # namespaceSelector PodMonitor скрейпит поды только своего namespace.
            assert "namespaceSelector" not in monitor["spec"]


@pytest.mark.parametrize("name", list(OPERATOR_VARIANTS))
def test_operator_cr_renders_in_two_namespaces(name: str) -> None:
    """У оператора копии — это два CR в разных namespace, а не два релиза.

    Чарт оператора создаёт CRD и ClusterRole: их ставит один релиз в
    `valkey-operator`. Копии различаются только namespace CR `ValkeyCluster`,
    у которого при этом одинаковое имя.
    """

    spec = SPECS[name]
    assert spec.cr_file is not None
    docs = _docs(spec.cr_file.read_text(encoding="utf-8"))
    assert docs
    cluster_scoped = [doc for doc in docs if doc.get("kind") in CLUSTER_SCOPED_KINDS]
    assert cluster_scoped == [], f"{name}: CR не должен быть cluster-scoped"

    names: list[list[tuple[str, str]]] = []
    for copy in ("a", "b"):
        namespace = f"{spec.namespace}-{copy}"
        copied = []
        for doc in docs:
            item = yaml.safe_load(yaml.safe_dump(doc))
            item.setdefault("metadata", {})["namespace"] = namespace
            copied.append(item)
        assert _explicit_namespaces(copied) == {namespace}
        names.append(_names(copied))
    assert names[0] == names[1], f"{name}: имена CR копий разошлись"
