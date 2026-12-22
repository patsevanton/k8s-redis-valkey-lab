"""Redis 8.12.2, community-чарт CloudPirates: Sentinel — сайдкар."""

from __future__ import annotations

from .base import REPO_ROOT, Chart, SentinelVariant, Spec

SPEC = Spec(
    name="redis-cloudpirates",
    kind="sentinel",
    mode="replication",
    release="redis-cloudpirates",
    chart=Chart(ref="oci://registry-1.docker.io/cloudpirates/redis", version="0.42.10"),
    values_file=REPO_ROOT / "helm/redis-cloudpirates/values.yaml",
    pod_selector="app.kubernetes.io/instance=redis-cloudpirates",
    data_container="redis",
    sentinel_container="sentinel",
    master_group="mymaster",
    quorum=2,
    write_wait_replicas=2,
)


class CloudPirates(SentinelVariant):
    spec = SPEC
