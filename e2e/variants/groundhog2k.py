"""Redis 8.12.2, community-чарт groundhog2k: Sentinel — сайдкар, анонс по FQDN."""

from __future__ import annotations

from .base import REPO_ROOT, Chart, SentinelVariant, Spec

SPEC = Spec(
    name="redis-groundhog2k",
    kind="sentinel",
    mode="replication",
    release="redis-groundhog2k",
    chart=Chart(
        ref="redis",
        version="2.5.6",
        repo="https://groundhog2k.github.io/helm-charts",
    ),
    values_file=REPO_ROOT / "helm/redis-groundhog2k/values.yaml",
    pod_selector="app.kubernetes.io/instance=redis-groundhog2k",
    data_container="redis-server",
    sentinel_container="redis-sentinel",
    master_group="redisha",
    quorum=2,
    write_wait_replicas=2,
)


class Groundhog2k(SentinelVariant):
    spec = SPEC
