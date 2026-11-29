"""Valkey Cluster под управлением официального valkey-operator.

API v1alpha1: оператор сам создаёт ValkeyNode и StatefulSet на каждый узел,
поэтому имена подов в адаптере не кэшируются — берём их по метке кластера.
"""

from __future__ import annotations

from .base import REPO_ROOT, Chart, ClusterVariant, Spec

SPEC = Spec(
    name="valkey-operator",
    kind="cluster",
    mode="cluster",
    release="valkey-operator",
    chart=None,
    values_file=REPO_ROOT / "helm/valkey-operator/values.yaml",
    operator_chart=Chart(ref="valkey-operator", version="0.9.0", repo="https://valkey.io/valkey-helm"),
    operator_namespace="valkey-operator",
    cr_file=REPO_ROOT / "operators/valkey/valkey-cluster.yaml",
    pod_selector="app.kubernetes.io/instance=valkey-cluster",
)


class ValkeyOperator(ClusterVariant):
    spec = SPEC
