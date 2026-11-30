"""Valkey 9.2.1, официальный чарт valkey-io: Sentinel — отдельные поды.

Sentinel закрыт ACL-пользователем `sentinel` и паролем из values
(ключ `sentinel.password`), поэтому пароль не дублируется в адаптере.
"""

from __future__ import annotations

from .base import REPO_ROOT, Chart, SentinelVariant, Spec

SPEC = Spec(
    name="valkey-official",
    kind="sentinel",
    mode="replication",
    release="valkey-official",
    chart=Chart(ref="valkey", version="1.0.0", repo="https://valkey.io/valkey-helm"),
    values_file=REPO_ROOT / "helm/valkey-official/values.yaml",
    pod_selector="app.kubernetes.io/name=valkey,app.kubernetes.io/instance=valkey-official",
    sentinel_selector=(
        "app.kubernetes.io/name=valkey-sentinel,app.kubernetes.io/instance=valkey-official"
    ),
    data_container="valkey",
    sentinel_container="sentinel",
    master_group="mymaster",
    sentinel_user="sentinel",
    sentinel_password_key="sentinel.password",
    quorum=2,
    write_wait_replicas=2,
)


class ValkeyOfficial(SentinelVariant):
    spec = SPEC
