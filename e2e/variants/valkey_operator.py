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
    operator_chart=Chart(ref="valkey-operator", version="0.10.1", repo="https://valkey.io/valkey-helm"),
    operator_namespace="valkey-operator",
    cr_file=REPO_ROOT / "operators/valkey/valkey-cluster.yaml",
    # Оператор ставит app.kubernetes.io/instance на каждый узел
    # (valkey-cluster-0-0), а общий кластер метит valkey.io/cluster.
    pod_selector="valkey.io/cluster=valkey-cluster",
    # Три шарда по мастеру и реплике.
    pods_expected=6,
)


class ValkeyOperator(ClusterVariant):
    spec = SPEC
