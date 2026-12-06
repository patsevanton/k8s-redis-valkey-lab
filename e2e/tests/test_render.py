"""pr-режим: рендер чартов, схемы kubeconform, CRD и политика стенда.

Тесты этого файла требуют helm, kubeconform и сеть (чарты и CRD-схемы
скачиваются). Без утилит они пропускаются, а не падают.
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from checks.render import (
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


@pytest.mark.parametrize("name", [*HELM_VARIANTS, *OPERATOR_VARIANTS])
def test_chart_renders_and_validates(renders: dict[str, str], name: str) -> None:
    result = validate(renders[name])
    assert result.errors == []
    assert result.invalid == 0
    assert result.valid > 0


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

