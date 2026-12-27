"""Политика стенда в values и CR — без сети и без кластера.

Эти проверки не про Kubernetes, а про наши решения: SSD-класс диска, PDB,
строгое разложение по зонам, закреплённые образы. Они ловят откат правки,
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
OPERATOR_VARIANTS = ("valkey-operator",)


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


def _image_refs(value: Any) -> list[str]:
    """Строки образов из values: `tag` у image-блоков и `defaultImages`."""

    refs: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "tag" and isinstance(item, str):
                refs.append(item)
            elif key == "defaultImages" and isinstance(item, dict):
                refs.extend(ref for ref in item.values() if isinstance(ref, str))
            else:
                refs.extend(_image_refs(item))
    elif isinstance(value, list):
        for item in value:
            refs.extend(_image_refs(item))
    return refs


@pytest.mark.parametrize("name", [*HELM_VARIANTS, *OPERATOR_VARIANTS])
def test_images_are_pinned(name: str) -> None:
    text, values = _values(name)
    assert ":latest" not in text
    assert "latest" not in SPECS[name].release
    refs = _image_refs(values)
    assert refs, f"{name}: в values не найдено ни одного образа"
    for ref in refs:
        assert "@sha256:" in ref, f"{name}: образ без digest: {ref}"


@pytest.mark.parametrize("name", list(OPERATOR_VARIANTS))
def test_operator_cr_images_are_pinned(name: str) -> None:
    cr_file = SPECS[name].cr_file
    assert cr_file is not None
    text = cr_file.read_text(encoding="utf-8")
    assert ":latest" not in text
    image = _load(cr_file)["spec"]["image"]
    assert "@sha256:" in image, f"{name}: образ CR без digest: {image}"


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_helm_values_keep_storage_and_spread(name: str) -> None:
    text, values = _values(name)
    assert "yc-network-ssd" in text
    starts = _walk(values, "whenUnsatisfiable")
    assert starts and set(starts) == {"DoNotSchedule"}, (
        f"{name}: разложение по зонам должно быть строгим, получено {starts}"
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


def test_cloudpirates_uses_own_pod_scrape() -> None:
    """PodMonitor чарта 0.42.11 не включаем: два endpoint дают две серии на под."""

    _, values = _values("redis-cloudpirates")
    assert values["metrics"]["podMonitor"]["enabled"] is False


def test_groundhog2k_uses_chart_pod_monitor() -> None:
    """PodMonitor чарта 2.5.6 — один endpoint; ServiceMonitor выключен."""

    _, values = _values("redis-groundhog2k")
    assert values["metrics"]["podMonitor"]["enabled"] is True
    assert values["metrics"]["serviceMonitor"]["enabled"] is False


def test_valkey_official_uses_chart_pod_monitor() -> None:
    """PodMonitor чарта 1.1.1 — один endpoint; Sentinel не выбирается."""

    _, values = _values("valkey-official")
    assert values["metrics"]["podMonitor"]["enabled"] is True


def test_valkey_official_sentinel_has_password() -> None:
    _, values = _values("valkey-official")
    assert values["sentinel"]["password"]
    assert values["sentinel"]["podDisruptionBudget"]["maxUnavailable"] == 1


def test_valkey_operator_cr_pins_zone_per_shard() -> None:
    cr = _load(SPECS["valkey-operator"].cr_file)
    spec = cr["spec"]
    assert (spec["shards"], spec["replicasPerShard"]) == (3, 1)
    assert spec["persistence"]["storageClassName"] == "yc-network-ssd"
    assert spec["scheduling"]["node"]["spread"]["shard"]["mode"] == "Required"
    # Зоны заданы pinning: spread.shard разводит только мастер и реплику
    # одного шарда, а мастера разных шардов может свести в одну зону.
    # spread.primaries с spread.shard на одной оси CEL не разрешает.
    assert "spread" not in spec["scheduling"]["zone"]
    zones = spec["scheduling"]["zone"]["pinning"]["zones"]
    assert len(zones) == 3
    assert len(set(zones)) == 3


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_aof_is_enabled(name: str) -> None:
    _, values = _values(name)
    config = f"{values.get('redisConfig', '')}{values.get('extraConfig', '')}"
    assert "appendonly yes" in config, f"{name}: AOF выключен"
    assert "appendfsync everysec" in config, f"{name}: нет appendfsync everysec"


def test_operator_cr_enables_aof() -> None:
    vk = _load(SPECS["valkey-operator"].cr_file)["spec"]
    assert vk["config"]["appendonly"] == "yes"
    assert vk["config"]["appendfsync"] == "everysec"


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_exporter_is_enabled_by_default(name: str) -> None:
    _, values = _values(name)
    assert values["metrics"]["enabled"] is True, f"{name}: redis_exporter выключен"


def test_operator_exporter_is_enabled() -> None:
    vk = _load(SPECS["valkey-operator"].cr_file)["spec"]["exporter"]
    assert vk["enabled"] is True


def test_values_files_live_under_helm() -> None:
    for name in [*HELM_VARIANTS, *OPERATOR_VARIANTS]:
        path = SPECS[name].values_file
        assert path is not None and path.is_relative_to(REPO_ROOT / "helm")


class _HelmRecorder:
    """Заглушка Kube: запоминает argv, который адаптер отдал в helm."""

    def __init__(self) -> None:
        self.helm_calls: list[tuple[str, ...]] = []
        self.ensured_namespaces: list[str] = []

    def helm(self, *argv: str) -> None:
        self.helm_calls.append(argv)

    def ensure_namespace(self, namespace: str) -> None:
        self.ensured_namespaces.append(namespace)

    def apply(self, _path: str) -> None:
        pass

    def delete_file(self, _path: str) -> None:
        pass


@pytest.mark.parametrize("name", list(SPECS))
def test_install_passes_values_file_to_helm(name: str) -> None:
    """values из helm/ должны попадать в helm install, а не теряться по пути."""

    from variants import VARIANT_CLASSES

    kube = _HelmRecorder()
    VARIANT_CLASSES[name](kube).install()

    assert kube.helm_calls, f"{name}: helm install не вызван"
    for argv in kube.helm_calls:
        assert argv[:4] == ("upgrade", "--install", SPECS[name].release, argv[3])
        assert "-f" in argv, f"{name}: в helm install нет -f"
        assert argv[argv.index("-f") + 1].endswith("values.yaml"), f"{name}: {argv}"
    if SPECS[name].cr_file is not None:
        # Чарт оператора ставится в общий namespace, а CR — в namespace
        # копии; для копий b его никто, кроме адаптера, не создаёт.
        assert kube.ensured_namespaces == [SPECS[name].namespace], name


def test_redis_scrapes_cover_copies_in_any_namespace() -> None:
    """Вторая копия в <namespace>-b тоже скрейпится: серии различает namespace.

    Собственные VMPodScrape остаются только у вариантов без пригодного
    PodMonitor чарта: CloudPirates (два endpoint дают две серии на под) и
    valkey-operator (PodMonitor нет). any: true выбирает поды по меткам в
    любом namespace, а дублей одной серии нет: лейблы namespace и pod входят в
    набор лейблов серии.
    """

    docs = [
        doc
        for doc in yaml.safe_load_all(
            (REPO_ROOT / "monitoring" / "redis-scrapes.yaml").read_text(encoding="utf-8")
        )
        if isinstance(doc, dict)
    ]
    names = {doc["metadata"]["name"] for doc in docs}
    assert names == {"redis-cloudpirates", "valkey-operator"}
    for doc in docs:
        selector = doc["spec"]["namespaceSelector"]
        assert selector == {"any": True}, f"{doc['metadata']['name']}: {selector}"


@pytest.mark.parametrize("name", list(HELM_VARIANTS))
def test_one_scrape_source_per_helm_variant(name: str) -> None:
    """Нельзя одновременно держать PodMonitor чарта и собственный VMPodScrape."""

    _, values = _values(name)
    monitor = values["metrics"]["podMonitor"]["enabled"]
    docs = [
        doc
        for doc in yaml.safe_load_all(
            (REPO_ROOT / "monitoring" / "redis-scrapes.yaml").read_text(encoding="utf-8")
        )
        if isinstance(doc, dict)
    ]
    names = {doc["metadata"]["name"] for doc in docs}
    assert (name in names) is not monitor, (
        f"{name}: PodMonitor.enabled={monitor}, собственный VMPodScrape={name in names}"
    )


def test_vmks_converter_ownership_enabled() -> None:
    """Выключение PodMonitor не должно оставлять сконвертированный VMPodScrape."""

    values = _load(REPO_ROOT / "helm" / "victoriametrics" / "values.yaml")
    operator = values["victoria-metrics-operator"]["operator"]
    assert operator["enable_converter_ownership"] is True


def test_dashboard_distinguishes_namespaces() -> None:
    """Панели дашборда не склеивают копии из разных namespace в одну серию."""

    import json

    docs = list(
        yaml.safe_load_all(
            (REPO_ROOT / "monitoring" / "grafana-dashboard.yaml").read_text(encoding="utf-8")
        )
    )
    dashboard = json.loads(docs[0]["data"]["redis-valkey.json"])
    targets = [
        target
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    ]
    assert targets
    for target in targets:
        legend = target.get("legendFormat", "")
        assert "{{namespace}}" in legend and "{{pod}}" in legend, legend
        assert "by (instance)" not in target.get("expr", ""), target["expr"]
