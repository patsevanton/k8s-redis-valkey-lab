"""Политика стенда в values и CR — без сети и без кластера.

Эти проверки не про Kubernetes, а про наши решения: SSD-класс диска, PDB,
жёсткое разложение по зонам, закреплённые образы. Они ловят откат правки,
из-за которого замеры перестанут быть сопоставимыми.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from variants import SPECS
from variants.base import REPO_ROOT

HELM_VARIANTS = ("redis-cloudpirates", "redis-groundhog2k", "valkey-official")
OPERATOR_VARIANTS = ("redis-operator", "valkey-operator")


def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _values(name: str) -> tuple[str, dict[str, Any]]:
    path = SPECS[name].values_file
    assert path is not None
    return path.read_text(encoding="utf-8"), _load(path)


def _walk(value: Any, key: str) -> list[Any]:
    found: list[Any] = []
    if isinstance(value, dict):
        for name, item in value.items():
            if name == key:
                found.append(item)
            found.extend(_walk(item, key))
    elif isinstance(value, list):
        for item in value:
            found.extend(_walk(item, key))
    return found


@pytest.mark.parametrize("name", [*HELM_VARIANTS, *OPERATOR_VARIANTS])
def test_images_are_pinned(name: str) -> None:
    text, _ = _values(name)
    assert ":latest" not in text
    assert "latest" not in SPECS[name].release


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_helm_values_keep_storage_and_spread(name: str) -> None:
    text, values = _values(name)
    assert "yc-network-ssd" in text
    starts = _walk(values, "whenUnsatisfiable")
    assert starts and set(starts) == {"DoNotSchedule"}, (
        f"{name}: разложение по зонам должно быть жёстким, получено {starts}"
    )


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_helm_values_enable_pdb(name: str) -> None:
    _, values = _values(name)
    budgets = _walk(values, "maxUnavailable")
    assert budgets and all(budget == 1 for budget in budgets), (
        f"{name}: ожидался PDB maxUnavailable: 1, получено {budgets}"
    )


def test_cloudpirates_keeps_dns_tuning() -> None:
    _, values = _values("redis-cloudpirates")
    options = {item["name"]: item["value"] for item in values["dnsConfig"]["options"]}
    assert options == {"ndots": "2", "timeout": "1", "attempts": "2"}


def test_valkey_official_sentinel_has_password() -> None:
    _, values = _values("valkey-official")
    assert values["sentinel"]["password"]
    assert values["sentinel"]["podDisruptionBudget"]["maxUnavailable"] == 1


def test_redis_operator_cr_keeps_node_conf_volume() -> None:
    cr = _load(SPECS["redis-operator"].cr_file)
    storage = cr["spec"]["storage"]
    assert storage["nodeConfVolume"] is True
    assert storage["nodeConfVolumeClaimTemplate"]["spec"]["storageClassName"] == "yc-network-ssd"
    assert storage["volumeClaimTemplate"]["spec"]["resources"]["requests"]["storage"] == "5Gi"


def test_redis_operator_cr_keeps_anti_affinity_and_pdb() -> None:
    cr = _load(SPECS["redis-operator"].cr_file)
    annotations = cr["metadata"]["annotations"]
    assert annotations["redisclusters.redis.redis.opstreelabs.in/role-anti-affinity"] == "true"
    for role in ("redisLeader", "redisFollower"):
        section = cr["spec"][role]
        assert section["pdb"] == {"enabled": True, "maxUnavailable": 1}
        assert {item["whenUnsatisfiable"] for item in section["topologySpreadConstraints"]} == {
            "DoNotSchedule"
        }


def test_valkey_operator_cr_keeps_required_shard_spread() -> None:
    cr = _load(SPECS["valkey-operator"].cr_file)
    spec = cr["spec"]
    assert (spec["shards"], spec["replicasPerShard"]) == (3, 1)
    assert spec["persistence"]["storageClassName"] == "yc-network-ssd"
    assert spec["scheduling"]["node"]["spread"]["shard"]["mode"] == "Required"
    assert spec["scheduling"]["zone"]["spread"]["shard"]["mode"] == "Required"


def test_values_files_live_under_helm() -> None:
    for name in [*HELM_VARIANTS, *OPERATOR_VARIANTS]:
        path = SPECS[name].values_file
        assert path is not None and path.is_relative_to(REPO_ROOT / "helm")
