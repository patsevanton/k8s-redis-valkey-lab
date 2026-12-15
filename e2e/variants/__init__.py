"""Реестр вариантов: единственное место, где перечислены все четыре.

`SPECS` читают pr-проверки (им нужны чарт, версия и values), `create()`
используют сценарии. Добавление варианта — новый модуль и строка здесь.
"""

from __future__ import annotations

from dataclasses import replace

from lab.cluster import Kube

from .base import ClusterVariant, SentinelVariant, Spec, Variant
from .cloudpirates import CloudPirates
from .groundhog2k import Groundhog2k
from .valkey_official import ValkeyOfficial
from .valkey_operator import ValkeyOperator

# Копии варианта в одном кластере: каждая в своём namespace, с одинаковыми
# release name и values. Так ставит одно и то же приложение второй раз.
COPY_LABELS: tuple[str, ...] = ("a", "b")

VARIANT_CLASSES: dict[str, type[Variant]] = {
    cls.spec.name: cls
    for cls in (
        CloudPirates,
        Groundhog2k,
        ValkeyOfficial,
        ValkeyOperator,
    )
}

SPECS: dict[str, Spec] = {name: cls.spec for name, cls in VARIANT_CLASSES.items()}
SENTINEL_VARIANTS: tuple[str, ...] = tuple(
    name for name, cls in VARIANT_CLASSES.items() if issubclass(cls, SentinelVariant)
)
CLUSTER_VARIANTS: tuple[str, ...] = tuple(
    name for name, cls in VARIANT_CLASSES.items() if issubclass(cls, ClusterVariant)
)


def namespace_for(base: str, copy: str | None) -> str:
    """Namespace копии: `<base>-a` и `<base>-b`."""

    return base if not copy else f"{base}-{copy}"


def create(name: str, kube: Kube, copy: str | None = None) -> Variant:
    """Адаптер варианта; `copy` переносит его в namespace `<base>-<copy>`.

    Release name и values у копий одинаковые: метки подов намеренно совпадают,
    а различает копии только namespace. Поэтому `Kube` копии привязан к её
    namespace, и все команды сценария идут туда же.
    """

    try:
        cls = VARIANT_CLASSES[name]
    except KeyError:
        raise KeyError(f"неизвестный вариант {name!r}; есть: {', '.join(VARIANT_CLASSES)}") from None
    if not copy:
        return cls(kube)
    if copy not in COPY_LABELS:
        raise ValueError(f"неизвестная копия {copy!r}; есть: {', '.join(COPY_LABELS)}")
    namespace = namespace_for(cls.spec.namespace, copy)
    spec = replace(cls.spec, namespace=namespace, copy=copy)
    return cls(kube.with_namespace(namespace), spec=spec)
