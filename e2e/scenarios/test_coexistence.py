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
менять мастер `b`, рвать запись в `b` и трогать ключи `b`. Метрики обеих копий
собираются в VictoriaMetrics по namespace и pod, по одной серии на под, без
дублей. После проверки копия `b` удаляется вместе с namespace, PVC и PV,
проверяется, что копия `a` с маркерным ключом жива, а затем удаляется и она:
лишние копии не должны оставаться на стенде и занимать квоту SSD, иначе
следующий `--variant` увидит чужие метрики в общем namespace `<namespace>-a`.
"""

from __future__ import annotations

import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from redis.crc import key_slot

from lab import monitoring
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
# Скрейп идёт раз в 30 с, поэтому первую серию после установки ждём с запасом.
METRICS_TIMEOUT_S = env_float("E2E_COEXISTENCE_METRICS_TIMEOUT_S", 180.0)
METRICS_POLL_S = 5.0
# Удаление namespace и PV после снятия копии `b`: PV ждёт, пока CSI удалит
# диск в облаке.
CLEANUP_TIMEOUT_S = env_float("E2E_COEXISTENCE_CLEANUP_TIMEOUT_S", 240.0)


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


def _metric_pairs(result: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Пары `(namespace, pod)` из ответа instant-запроса."""

    pairs: list[tuple[str, str]] = []
    for item in result:
        metric = item.get("metric", {})
        pairs.append((str(metric.get("namespace", "")), str(metric.get("pod", ""))))
    return pairs


def _metric_values(result: list[dict[str, Any]]) -> dict[tuple[str, str], int]:
    values: dict[tuple[str, str], int] = {}
    for item in result:
        metric = item.get("metric", {})
        key = (str(metric.get("namespace", "")), str(metric.get("pod", "")))
        values[key] = int(float((item.get("value") or [0, "0"])[1]))
    return values


def _metrics_snapshot(kube: Kube, expected: set[tuple[str, str]]) -> dict[str, Any]:
    """Снимок метрик redis_exporter по namespace и pod обеих копий."""

    namespaces = sorted({namespace for namespace, _ in expected})
    selector = f'namespace=~"{"|".join(namespaces)}"'
    up = monitoring.query(kube, f"redis_up{{{selector}}}")
    connected = monitoring.query(kube, f"redis_connected_clients{{{selector}}}")
    up_pairs = _metric_pairs(up)
    connected_pairs = _metric_pairs(connected)
    up_counts = _metric_values(
        monitoring.query(kube, f"count by (namespace, pod) (redis_up{{{selector}}})")
    )
    connected_counts = _metric_values(
        monitoring.query(
            kube, f"count by (namespace, pod) (redis_connected_clients{{{selector}}})"
        )
    )
    duplicates_up = sum(count - 1 for count in Counter(up_pairs).values() if count > 1)
    duplicates_connected = sum(
        count - 1 for count in Counter(connected_pairs).values() if count > 1
    )
    duplicates_by_pod = sum(max(count - 1, 0) for count in up_counts.values()) + sum(
        max(count - 1, 0) for count in connected_counts.values()
    )
    missing = sorted((expected - set(up_pairs)) | (expected - set(connected_pairs)))
    unexpected = sorted((set(up_pairs) | set(connected_pairs)) - expected)
    ok = (
        set(up_pairs) == expected
        and set(connected_pairs) == expected
        and all(up_counts.get(key) == 1 for key in expected)
        and all(connected_counts.get(key) == 1 for key in expected)
        and duplicates_up == 0
        and duplicates_connected == 0
        and duplicates_by_pod == 0
    )
    return {
        "ok": ok,
        "expected_pods": len(expected),
        "redis_up_series": len(up_pairs),
        "redis_connected_series": len(connected_pairs),
        "duplicates_up": duplicates_up,
        "duplicates_connected": duplicates_connected,
        "duplicates_by_pod": duplicates_by_pod,
        "missing": [f"{namespace}/{pod}" for namespace, pod in missing],
        "unexpected": [f"{namespace}/{pod}" for namespace, pod in unexpected],
        "up_counts": {
            f"{namespace}/{pod}": count for (namespace, pod), count in up_counts.items()
        },
        "connected_counts": {
            f"{namespace}/{pod}": count
            for (namespace, pod), count in connected_counts.items()
        },
    }


def _wait_metrics(kube: Kube, expected: set[tuple[str, str]]) -> dict[str, Any]:
    """Дождаться, пока обе копии появятся в VictoriaMetrics без дублей."""

    deadline = time.monotonic() + METRICS_TIMEOUT_S
    last: dict[str, Any] = {}
    while True:
        try:
            last = _metrics_snapshot(kube, expected)
        except Exception as exc:  # noqa: BLE001 — стек мог ещё подниматься
            last = {"ok": False, "error": str(exc)}
            if "нет подов" in str(exc):
                return last
        if last.get("ok"):
            return last
        if time.monotonic() > deadline:
            last.setdefault("error", f"метрики не сошлись за {METRICS_TIMEOUT_S:.0f} с")
            return last
        time.sleep(METRICS_POLL_S)


def _cleanup_copy(
    kube: Kube,
    variants: dict[tuple[str, str], Variant],
    names: list[str],
    copy: str,
) -> dict[str, Any]:
    """Снять релизы/CR копии `copy`, удалить её namespace и проверить диски."""

    errors: list[str] = []
    namespaces = sorted({variants[(name, copy)].namespace for name in names})
    metrics = {
        f"pvc_{copy}_before": 0,
        f"pv_{copy}_before": 0,
        f"pvc_{copy}_removed": 0,
        f"pv_{copy}_removed": 0,
        f"remaining_pvcs_{copy}": 0,
        f"remaining_pvs_{copy}": 0,
    }
    namespaces_removed: list[bool] = []
    pvcs_removed: list[bool] = []
    pvs_removed: list[bool] = []

    for namespace in namespaces:
        if not kube.object_exists("namespace", namespace, namespace=""):
            namespaces_removed.append(True)
            pvcs_removed.append(True)
            pvs_removed.append(True)
            continue
        group = [name for name in names if variants[(name, copy)].namespace == namespace]
        pvc_items = kube.with_namespace(namespace).list_objects("pvc")
        pvc_names = sorted(
            str(item.get("metadata", {}).get("name", "")) for item in pvc_items
        )
        pv_names = sorted(
            {
                str(item.get("spec", {}).get("volumeName"))
                for item in pvc_items
                if item.get("spec", {}).get("volumeName")
            }
        )
        metrics[f"pvc_{copy}_before"] += len(pvc_names)
        metrics[f"pv_{copy}_before"] += len(pv_names)

        for name in group:
            try:
                # У valkey-operator оператор ставится один раз на все копии и
                # живёт в valkey-operator: снимать его вместе с копией
                # нельзя, иначе без оператора останется другая копия.
                variants[(name, copy)].uninstall(include_operator=False)
            except Exception as exc:  # noqa: BLE001 — namespace всё равно удалим
                errors.append(f"{name}: снятие копии {copy}: {exc}")

        try:
            kube.delete_namespace(namespace, timeout_s=CLEANUP_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — проверим фактическое состояние ниже
            errors.append(f"удаление namespace {namespace}: {exc}")

        namespace_removed = not kube.object_exists("namespace", namespace, namespace="")
        namespaces_removed.append(namespace_removed)
        remaining_pvcs = [
            str(item.get("metadata", {}).get("name"))
            for item in kube.list_objects("pvc", namespace="")
            if item.get("metadata", {}).get("namespace") == namespace
            and item.get("metadata", {}).get("name") in pvc_names
        ]
        pvcs_removed.append(not remaining_pvcs)
        metrics[f"remaining_pvcs_{copy}"] += len(remaining_pvcs)
        metrics[f"pvc_{copy}_removed"] += len(pvc_names) - len(remaining_pvcs)

        try:
            wait_for(
                lambda names_=pv_names: all(
                    not kube.object_exists("pv", pv_name, namespace="") for pv_name in names_
                ),
                timeout_s=CLEANUP_TIMEOUT_S if namespace_removed else 5.0,
                interval_s=2.0,
                message=f"PV копии {copy} не удалены: {pv_names}",
            )
            pvs_removed.append(True)
        except ScenarioTimeout:
            pvs_removed.append(False)
        remaining_pvs = [
            pv_name for pv_name in pv_names if kube.object_exists("pv", pv_name, namespace="")
        ]
        metrics[f"remaining_pvs_{copy}"] += len(remaining_pvs)
        metrics[f"pv_{copy}_removed"] += len(pv_names) - len(remaining_pvs)

    return {
        "namespace": ", ".join(namespaces),
        "namespace_removed": all(namespaces_removed),
        "pvc_removed": all(pvcs_removed),
        "pv_removed": all(pvs_removed),
        "metrics": metrics,
        "errors": errors,
    }


def _cleanup_copies(
    kube: Kube,
    variants: dict[tuple[str, str], Variant],
    names: list[str],
    expected_pods: dict[str, int],
    markers: dict[str, str],
) -> dict[str, Any]:
    """Снять копию `b`, проверить выжившую `a` и снять её тоже.

    Сначала удаляется `b`, чтобы проверить, что `a` не пострадала и её маркер
    на месте. После этой проверки снимается и `a`: иначе следующий прогон с
    `--variant` увидит в общем namespace `<namespace>-a` поды прошлого
    варианта (лишние серии метрик) и упрётся в квоту SSD.
    """

    copy_b = _cleanup_copy(kube, variants, names, "b")
    errors = list(copy_b["errors"])

    survived: dict[str, bool] = {}
    for name in names:
        first = variants[(name, "a")]
        try:
            pods = first.pods()
            marker_ok = _read(first, _marker_key(first)) == markers[name]
            survived[name] = (
                len(pods) == expected_pods[name] and first.health().ready and marker_ok
            )
        except Exception as exc:  # noqa: BLE001 — выжившая копия тоже проверка
            errors.append(f"{name}: проверка копии a: {exc}")
            survived[name] = False

    copy_a = _cleanup_copy(kube, variants, names, "a")
    errors.extend(copy_a["errors"])
    metrics = {**copy_b["metrics"], **copy_a["metrics"]}
    return {
        "namespace": copy_b["namespace"],
        "namespace_removed": copy_b["namespace_removed"],
        "pvc_removed": copy_b["pvc_removed"],
        "pv_removed": copy_b["pv_removed"],
        "survived": survived,
        "a": copy_a,
        "metrics": metrics,
        "errors": errors,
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
    """Две копии каждого выбранного варианта: изоляция, раскладка, метрики, уборка.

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

    details: dict[str, Any] = {
        "copies": {},
        "namespaces": {},
        "placement": {},
        "metrics": {},
    }
    per_name: dict[str, dict[str, Any]] = {}
    markers: dict[str, str] = {name: f"a-{name}" for name in names}
    expected_pods: dict[str, int] = {
        name: variants[(name, copies[0])].spec.pods_expected for name in names
    }
    expected_metric_keys: set[tuple[str, str]] = set()

    try:
        for variant in variants.values():
            _install(variant)
        for name in names:
            for copy in copies:
                variant = variants[(name, copy)]
                expected_metric_keys |= {
                    (variant.namespace, pod.name) for pod in variant.pods()
                }
        details["metrics"] = _wait_metrics(kube, expected_metric_keys)
        metrics_state = details["metrics"]
        metric_up_counts = metrics_state.get("up_counts", {})
        metrics_exact = bool(metrics_state.get("ok")) and not (
            metrics_state.get("duplicates_up", 0)
            or metrics_state.get("duplicates_connected", 0)
            or metrics_state.get("duplicates_by_pod", 0)
        )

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
                    variant_failures.append(
                        f"ключ копии {copy} виден в копии {other.spec.copy}"
                    )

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

            variant_metric_keys = {
                (variant.namespace, pod.name)
                for copy in copies
                for variant in [variants[(name, copy)]]
                for pod in variant.pods()
            }
            metrics_scraped = bool(variant_metric_keys) and all(
                metric_up_counts.get(f"{namespace}/{pod}") == 1
                for namespace, pod in variant_metric_keys
            )
            unexpected_metrics = set(metrics_state.get("unexpected", []))
            metrics_ok = metrics_exact and not unexpected_metrics

            invariants = {
                "copies_isolated": isolated,
                "pod_counts_ok": counts_ok,
                "zone_spread": zones_ok,
                "hostname_spread": hosts_ok,
                "master_zone_spread": masters_ok,
                "keys_isolated": not any("ключ копии" in item for item in variant_failures),
                "hash_tags_differ": not any("хеш-тег" in item for item in variant_failures),
                "failover_isolated": not any(
                    "мастер копии" in item
                    or "ключи копии" in item
                    or "запись в копию" in item
                    for item in variant_failures
                ),
                "metrics_scraped_both_copies": metrics_scraped,
                "metrics_no_duplicates": metrics_ok,
            }
            per_name[name] = {
                "invariants": invariants,
                "variant_failures": variant_failures,
                "metrics": {
                    "pods_a": len(ids_first),
                    "pods_b": len(ids_second),
                    "zones_a": len(spread_first["zones"]),
                    "zones_b": len(spread_second["zones"]),
                    "hostnames_a": len(spread_first["hostnames"]),
                    "hostnames_b": len(spread_second["hostnames"]),
                    "t_master_changed_a_s": t_master_changed,
                    "metric_pods_expected": len(variant_metric_keys),
                    "metric_pods_seen": sum(
                        1
                        for namespace, pod in variant_metric_keys
                        if f"{namespace}/{pod}" in metric_up_counts
                    ),
                },
            }
    finally:
        cleanup = _cleanup_copies(kube, variants, names, expected_pods, markers)

    details["cleanup"] = cleanup
    failed: list[str] = []
    for name in names:
        first = variants[(name, copies[0])]
        second = variants[(name, copies[1])]
        data = per_name.get(name)
        if data is None:
            continue
        variant_failures = list(data["variant_failures"]) + list(cleanup.get("errors", []))
        invariants = dict(data["invariants"])
        cleanup_a = cleanup.get("a", {})
        invariants.update(
            {
                "cleanup_b_namespace_removed": bool(cleanup.get("namespace_removed")),
                "cleanup_b_pvc_removed": bool(cleanup.get("pvc_removed")),
                "cleanup_b_pv_removed": bool(cleanup.get("pv_removed")),
                "cleanup_b_had_storage": bool(cleanup.get("metrics", {}).get("pvc_b_before")),
                "cleanup_a_survived": bool(cleanup.get("survived", {}).get(name)),
                "cleanup_a_namespace_removed": bool(cleanup_a.get("namespace_removed")),
                "cleanup_a_pvc_removed": bool(cleanup_a.get("pvc_removed")),
                "cleanup_a_pv_removed": bool(cleanup_a.get("pv_removed")),
                "cleanup_a_had_storage": bool(cleanup_a.get("metrics", {}).get("pvc_a_before")),
            }
        )
        metrics = dict(data["metrics"])
        metrics.update(cleanup.get("metrics", {}))
        details["copies"][name] = {
            "invariants": invariants,
            "failures": variant_failures,
            "metrics": metrics,
        }
        artifact = dump_artifact(artifacts_dir, "coexistence", details)
        notes = "; ".join(variant_failures) or None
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
            "pods_a": data["metrics"]["pods_b"],
            "pods_b": data["metrics"]["pods_a"],
            "zones_a": data["metrics"]["zones_b"],
            "zones_b": data["metrics"]["zones_a"],
            "hostnames_a": data["metrics"]["hostnames_b"],
            "hostnames_b": data["metrics"]["hostnames_a"],
            "t_master_changed_a_s": data["metrics"]["t_master_changed_a_s"],
            "metric_pods_expected": data["metrics"]["metric_pods_expected"],
            "metric_pods_seen": data["metrics"]["metric_pods_seen"],
        }
        second_metrics.update(cleanup.get("metrics", {}))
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
