"""Redis Cluster под управлением OT-CONTAINER-KIT redis-operator.

CR ставится из репозитория, оператор — из своего чарта в отдельный namespace.
У подов один контейнер, поэтому имя контейнера не задаём: kubectl exec сам
выбирает единственный.
"""

from __future__ import annotations

from .base import REPO_ROOT, Chart, ClusterVariant, Spec

SPEC = Spec(
    name="redis-operator",
    kind="cluster",
    mode="cluster",
    release="redis-operator",
    chart=None,
    values_file=REPO_ROOT / "helm/redis-operator/values.yaml",
    operator_chart=Chart(
        ref="redis-operator",
        version="0.27.0",
        repo="https://ot-container-kit.github.io/helm-charts",
    ),
    operator_namespace="redis-operator",
    cr_file=REPO_ROOT / "operators/redis/redis-cluster.yaml",
    pod_selector="clusterId=redis-cluster",
)


class RedisOperator(ClusterVariant):
    spec = SPEC
