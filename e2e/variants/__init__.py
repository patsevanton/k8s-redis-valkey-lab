"""Реестр вариантов: единственное место, где перечислены все пять.

`SPECS` читают pr-проверки (им нужны чарт, версия и values), `create()`
используют сценарии. Добавление варианта — новый модуль и строка здесь.
"""

from __future__ import annotations

from lab.cluster import Kube

from .base import ClusterVariant, SentinelVariant, Spec, Variant
from .cloudpirates import CloudPirates
from .groundhog2k import Groundhog2k
from .redis_operator import RedisOperator
from .valkey_official import ValkeyOfficial
from .valkey_operator import ValkeyOperator

VARIANT_CLASSES: dict[str, type[Variant]] = {
    cls.spec.name: cls
    for cls in (
        CloudPirates,
        Groundhog2k,
        ValkeyOfficial,
        RedisOperator,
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


def create(name: str, kube: Kube) -> Variant:
    try:
        return VARIANT_CLASSES[name](kube)
    except KeyError:
        raise KeyError(f"неизвестный вариант {name!r}; есть: {', '.join(VARIANT_CLASSES)}") from None
