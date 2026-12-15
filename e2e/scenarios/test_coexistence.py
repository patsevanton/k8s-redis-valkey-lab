"""Две копии каждого варианта в разных namespace одного кластера.

Сценарий повторяет штатную ситуацию: два приложения ставят один и тот же
чарт в общий кластер, каждое в свой namespace. Release name и values у копий
одинаковые, поэтому метки подов совпадают (`app.kubernetes.io/instance:
redis-cloudpirates`). Kubernetes выбирает поды по метке в пределах namespace,
и spread-ограничения тоже считаются по namespace, поэтому это не коллизия, а
ожидаемая работа: копии не видят друг друга, каждая раскладывается по зонам и
узлам, а замер идёт только по одной.

Сценарий ставит все восемь копий сам и держит их весь прогон: сосуществование
проверяется на живом стенде, а не на рендере. Отказ мастера `a` не должен
менять мастер `b`, рвать запись в `b` и трогать ключи `b`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from redis.crc import key_slot

from lab.cluster import Kube
from lab.report import Report, ScenarioResult
from lab.workload import key_prefix_for
from variants import COPY_LABELS, SPECS, create
from variants.base import Variant

from .helpers import ScenarioTimeout, dump_artifact, env_float, wait_for

pytestmark = [pytest.mark.cluster, pytest.mark.coexistence]

# Отказ мастера и возврат копии в строй: тот же порядок, что в failover.
RTO_TIMEOUT_S = env_float("E2E_RTO_TIMEOUT_S", 180.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 300.0)
INSTALL_TIMEOUT_S = env_float("E2E_INSTALL_TIMEOUT_S", 900.0)


def _pod_ids(variant: Variant) -> set[str]:
    """Поды копии как `namespace/имя`: у копий совпадают имена, не namespace."""

    return {f"{pod.namespace}/{pod.name}" for pod in variant.pods()}


def _marker_key(variant: Variant) -> str:
    return f"{key_prefix_for(variant.spec.copy)}marker"


def _node_for_key(variant: Variant, key: str):
    """Узел, которому принадлежит слот ключа.

    У кластера чужой ключ нужно читать с его шарда: `write_node()` выбирает
    шард по префиксу своей копии и на ключе другой копии получил бы MOVED.
    """

    if variant.spec.kind == "cluster":
        return variant.cluster_view().master_for_slot(key_slot(key.encode()))
    return variant.write_node()


def _write(variant: Variant, key: str, value: str) -> None:
    """Записать ключ через port-forward к мастеру шарда ключа."""

    import redis as redis_py

    node = _node_for_key(variant, key)
    with variant.kube.port_forward(node.pod, node.port) as local_port:
        client = redis_py.Redis(
            host="127.0.0.1", port=local_port, socket_timeout=10, decode_responses=True
        )
        try:
            client.set(key, value)
        finally:
            client.close()


def _read(variant: Variant, key: str) -> str | None:
    import redis as redis_py

    node = _node_for_key(variant, key)
    with variant.kube.port_forward(node.pod, node.port) as local_port:
        client = redis_py.Redis(
            host="127.0.0.1", port=local_port, socket_timeout=10, decode_responses=True
        )
        try:
            value = client.get(key)
        finally:
            client.close()
    return value


def _install(variant: Variant) -> None:
    variant.install()
    variant.wait_ready(timeout_s=INSTALL_TIMEOUT_S)


def _spread(variant: Variant) -> dict[str, Any]:
    """Раскладка копии: зоны и узлы подов данных и мастеров кластера."""

    pods = variant.data_pods()
    zones = variant.kube.node_zones()
    pod_zones = sorted({zones.get(pod.node, "") for pod in pods})
    hosts = sorted({pod.node for pod in pods if pod.node})
    masters = variant.masters()
    master_pods = {node.pod for node in masters}
    master_zones = sorted({zones.get(pod.node, "") for pod in pods if pod.name in master_pods})
    master_hosts = sorted({pod.node for pod in pods if pod.name in master_pods and pod.node})
    return {
        "pods": len(pods),
        "zones": pod_zones,
        "hostnames": hosts,
        "master_zones": master_zones,
        "master_hostnames": master_hosts,
    }


def _coexistence_report(
    report: Report,
    label: str,
    *,
    metrics: dict[str, Any],
    invariants: dict[str, bool],
    artifact: str,
    notes: str | None = None,
) -> bool:
    report.record(
        label,
        "coexistence",
        ScenarioResult(
            status="pass" if all(invariants.values()) else "fail",
            metrics=metrics,
            invariants=invariants,
            artifacts=[artifact],
            notes=notes,
        ),
    )
    return all(invariants.values())


def test_coexistence(
    kube: Kube, report: Report, artifacts_dir: Path, pytestconfig: pytest.Config
) -> None:
    """Две копии каждого выбранного варианта: изоляция, раскладка, отказ мастера.

    По умолчанию ставятся все восемь копий — 30 PVC по 40 ГиБ. В облаке
    квота SSD считается по зонам (400 ГиБ на зону), поэтому полный набор
    может не поместиться; тогда сценарий запускают по подмножеству через
    `--variant`.
    """

    names = pytestconfig.getoption("--variant") or list(SPECS)
    copies = COPY_LABELS
    variants: dict[tuple[str, str], Variant] = {
        (name, copy): create(name, kube, copy=copy) for name in names for copy in copies
    }

    for variant in variants.values():
        _install(variant)

    details: dict[str, Any] = {"copies": {}, "namespaces": {}, "placement": {}}
    failed: list[str] = []

    for name in names:
        first = variants[(name, copies[0])]
        second = variants[(name, copies[1])]
        expected = first.spec.pods_expected

        ids_first = _pod_ids(first)
        ids_second = _pod_ids(second)
        spread_first = _spread(first)
        spread_second = _spread(second)
        details["namespaces"][name] = [first.namespace, second.namespace]
        details["placement"][name] = {
            copies[0]: spread_first,
            copies[1]: spread_second,
        }

        variant_failures: list[str] = []
        for copy in copies:
            variant = variants[(name, copy)]
            # Первый маркер — в своей копии: он обязан быть виден только ей.
            marker = f"{copy}-{name}"
            _write(variant, _marker_key(variant), marker)
            other = variants[(name, copies[1] if copy == copies[0] else copies[0])]
            if _read(other, _marker_key(variant)) is not None:
                variant_failures.append(f"ключ копии {copy} виден в копии {other.spec.copy}")

        if key_slot(key_prefix_for(copies[0]).encode()) == key_slot(
            key_prefix_for(copies[1]).encode()
        ):
            variant_failures.append("хеш-теги копий попали в один слот")

        # Отказ мастера `a`: копия `b` должна этого не заметить.
        master_first_before = first.write_node().pod
        master_second_before = second.write_node().pod
        keys_second_before = _read(second, _marker_key(second))
        first.restart_pod(master_first_before)
        t_master_changed: float | None = None
        try:
            t_master_changed = round(
                wait_for(
                    lambda first=first, before=master_first_before: (
                        first.write_node().pod != before
                    ),
                    timeout_s=RTO_TIMEOUT_S,
                    message=f"{first.label}: мастер не сменился",
                ),
                1,
            )
            wait_for(
                lambda first=first: first.health().ready,
                timeout_s=RECOVERY_TIMEOUT_S,
                message=f"{first.label}: не восстановил здоровье",
            )
        except ScenarioTimeout as exc:
            variant_failures.append(str(exc))

        master_second_after = second.write_node().pod
        keys_second_after = _read(second, _marker_key(second))
        if master_second_after != master_second_before:
            variant_failures.append(
                f"мастер копии {second.spec.copy} сменился: "
                f"{master_second_before} → {master_second_after}"
            )
        if keys_second_after != keys_second_before:
            variant_failures.append(
                f"ключи копии {second.spec.copy} изменились: "
                f"{keys_second_before!r} → {keys_second_after!r}"
            )
        # Запись в `b` после отказа мастера `a` должна проходить.
        try:
            _write(second, _marker_key(second), f"{keys_second_before}-after")
        except Exception as exc:  # noqa: BLE001 — запись и есть проверка
            variant_failures.append(f"запись в копию {second.spec.copy} сломалась: {exc}")
        else:
            if _read(second, _marker_key(second)) != f"{keys_second_before}-after":
                variant_failures.append(
                    f"копия {second.spec.copy} не вернула только что записанный ключ"
                )

        counts_ok = len(ids_first) == expected and len(ids_second) == expected
        isolated = not (ids_first & ids_second) and first.namespace != second.namespace
        zones_ok = len(spread_first["zones"]) == 3 and len(spread_second["zones"]) == 3
        # У Sentinel-схемы подов данных ровно три, и каждый должен стоять на
        # своём узле. У кластера подов шесть, и строгого spread по hostname у
        # оператора нет: проверяем матеров и их зоны.
        hosts_ok = (
            len(spread_first["hostnames"]) == expected
            and len(spread_second["hostnames"]) == expected
            if first.spec.kind == "sentinel"
            else len(set(spread_first["master_hostnames"])) == 3
            and len(set(spread_second["master_hostnames"])) == 3
        )
        masters_ok = (
            len(spread_first["master_zones"]) == 3 and len(spread_second["master_zones"]) == 3
            if first.spec.kind == "cluster"
            else True
        )

        invariants = {
            "copies_isolated": isolated,
            "pod_counts_ok": counts_ok,
            "zone_spread": zones_ok,
            "hostname_spread": hosts_ok,
            "master_zone_spread": masters_ok,
            "keys_isolated": not any("ключ копии" in item for item in variant_failures),
            "hash_tags_differ": not any("хеш-тег" in item for item in variant_failures),
            "failover_isolated": not any(
                "мастер копии" in item or "ключи копии" in item or "запись в копию" in item
                for item in variant_failures
            ),
        }
        metrics = {
            "pods_a": len(ids_first),
            "pods_b": len(ids_second),
            "zones_a": len(spread_first["zones"]),
            "zones_b": len(spread_second["zones"]),
            "hostnames_a": len(spread_first["hostnames"]),
            "hostnames_b": len(spread_second["hostnames"]),
            "t_master_changed_a_s": t_master_changed,
        }
        notes = "; ".join(variant_failures) or None
        details["copies"][name] = {
            "invariants": invariants,
            "failures": variant_failures,
            "metrics": metrics,
        }
        artifact = dump_artifact(artifacts_dir, "coexistence", details)
        if not _coexistence_report(
            report,
            first.label,
            metrics=metrics,
            invariants=invariants,
            artifact=artifact,
            notes=notes,
        ):
            failed.append(f"{first.label}: {variant_failures or invariants}")
        # В отчёт идут обе копии: у `b` тот же результат, но её собственные
        # поды и её метрики.
        second_metrics = {
            "pods_a": len(ids_second),
            "pods_b": len(ids_first),
            "zones_a": len(spread_second["zones"]),
            "zones_b": len(spread_first["zones"]),
            "hostnames_a": len(spread_second["hostnames"]),
            "hostnames_b": len(spread_first["hostnames"]),
            "t_master_changed_a_s": t_master_changed,
        }
        if not _coexistence_report(
            report,
            second.label,
            metrics=second_metrics,
            invariants=invariants,
            artifact=artifact,
            notes=notes,
        ):
            failed.append(f"{second.label}: {variant_failures or invariants}")

    assert not failed, "; ".join(failed)
