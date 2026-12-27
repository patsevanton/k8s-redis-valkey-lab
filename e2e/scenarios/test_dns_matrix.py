"""DNS-окно Sentinel redis-cloudpirates: с NodeLocal DNSCache и без.

Проверяется только `redis-cloudpirates`: в issue #123 влияние NodeLocal
DNSCache на другие варианты не требуется. Два отказа:

- `dns` — гасим только поды CoreDNS на заданное время, узлы и данные живы.
  Изолирует эффект DNS: окно задаётся вручную, стенд не пересоздаётся.
- `zone` — останавливаем узел, на котором стоит реплика CoreDNS. Реалистично,
  но теряется под данных, а восстановление узла добавляет минуты.

Ячейка действительна, только если число реплик CoreDNS и состояние
NodeLocal DNSCache совпали с заданными: managed-аддон может откатить `scale`,
и тогда замер идёт не по той конфигурации.

Ячейки `zone` можно зафиксировать на одном узле или зоне через
`E2E_DNS_STOP_NODE` / `E2E_DNS_ZONE`, а повторить пару на одном стенде через
`E2E_DNS_REPEATS`. Для каждой ячейки сохраняются размещение CoreDNS, Sentinel
и проб, время удаления адреса из Endpoints `kube-dns`, время готовности новой
реплики CoreDNS, TTL и счётчики кэша NodeLocal DNSCache.

Запуск — отдельным проходом, никогда вместе с drain и отказом зоны:

    E2E_DNS_MATRIX=1 E2E_ALLOW_DESTRUCTIVE=1 pytest -m dns_matrix
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from lab.cluster import Kube
from lab.dns import (
    KUBE_SYSTEM,
    NODELOCAL_DNS_IP,
    CommandProbe,
    CoreDns,
    DirectDnsTarget,
    DirectDnsWatch,
    EndpointsWatch,
    NodeLocalDns,
    NodeWatch,
    PodDnsConfig,
    ProbeAttempt,
    ProbeCall,
    ProbeSample,
    ProbeStage,
    QuorumWatch,
    WorkloadDnsConfig,
    first_change,
    last_answer_and_first_timeout,
    outage_window,
    resolv_conf_nameservers,
    resolv_conf_options,
    select_stop_node,
)
from lab.models import LabError
from lab.parsing import parse_ckquorum_usable
from lab.report import Report
from lab.stand import (
    StandError,
    assert_destructive_allowed,
    assert_dns_matrix_allowed,
    cleanup_after_node_return,
    cleanup_node_taints,
    cleanup_stale_pods,
    start_node,
    stop_node,
)
from variants import create
from variants.base import SentinelTarget, SentinelVariant, Variant

from .helpers import dump_artifact, env_float, env_int

pytestmark = [pytest.mark.cluster, pytest.mark.destructive, pytest.mark.dns_matrix]

OUTAGE_MODES = ("dns", "zone")
NODE_LOCAL_CELLS = (False, True)


def _matrix_variants() -> tuple[str, ...]:
    """Варианты DNS-матрицы: по умолчанию только cloudpirates (issue #123).

    `E2E_DNS_MATRIX_VARIANTS` позволяет отдельным прогоном (issue #240)
    измерить другой вариант, не меняя профиль по умолчанию.
    """

    raw = os.environ.get("E2E_DNS_MATRIX_VARIANTS", "").strip()
    if not raw:
        return ("redis-cloudpirates",)
    return tuple(part.strip() for part in raw.split(",") if part.strip())


DNS_MATRIX_VARIANTS = _matrix_variants()

CORE_DNS_REPLICAS = env_int("E2E_DNS_COREDNS_REPLICAS", 3)
DNS_OUTAGE_S = env_float("E2E_DNS_OUTAGE_S", 180.0)
PROBE_INTERVAL_S = env_float("E2E_DNS_PROBE_INTERVAL_S", 0.2)
# `kubectl exec` до пода идёт через API-сервер и на стенде занимает около
# секунды (0,96–1,12 с). Таймаут 1 с превращал пробу в
# измерение задержки exec: каждый вызов «падал», и окно DNS получалось null
# без единого отказа DNS. Запас — на очередь API-сервера при отказе узла.
PROBE_TIMEOUT_S = env_float("E2E_DNS_PROBE_TIMEOUT_S", 5.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 300.0)
NODE_TIMEOUT_S = env_float("E2E_DNS_NODE_TIMEOUT_S", 900.0)
# Сколько наблюдать отказ, прежде чем признать, что DNS его пережил.
QUIET_AFTER_S = env_float("E2E_DNS_QUIET_AFTER_S", 120.0)
# Фиксация узла/зоны и повторы: иначе пары ячеек сравнивают разные узлы.
STOP_NODE = os.environ.get("E2E_DNS_STOP_NODE", "").strip() or None
STOP_ZONE = os.environ.get("E2E_DNS_ZONE", "").strip() or None
REPEATS = max(1, env_int("E2E_DNS_REPEATS", 1))
ENDPOINTS_INTERVAL_S = env_float("E2E_DNS_ENDPOINTS_INTERVAL_S", 0.5)
COREDNS_READY_TIMEOUT_S = env_float("E2E_DNS_COREDNS_READY_TIMEOUT_S", 600.0)
# Прямой опрос пода CoreDNS по его IP мимо сервиса kube-dns (issue #198).
DIRECT_DNS_TIMEOUT_S = env_float("E2E_DNS_DIRECT_TIMEOUT_S", 0.5)
DIRECT_DNS_INTERVAL_S = env_float("E2E_DNS_DIRECT_INTERVAL_S", 0.2)
NODE_WATCH_INTERVAL_S = env_float("E2E_DNS_NODE_WATCH_INTERVAL_S", 1.0)


def _measured_variants(kube: Kube) -> list[Variant]:
    return [
        variant
        for variant in (create(name, kube) for name in DNS_MATRIX_VARIANTS)
        if variant.pods()
    ]


def _restart_data_pods(variant: Variant) -> None:
    """Пересоздать поды данных: `resolv.conf` читается при старте контейнера.

    Без этого шага включение или выключение NodeLocal DNSCache не влияет на
    замер — поды продолжат ходить по старой конфигурации DNS.
    """

    names = {pod.name for pod in variant.data_pods()} | {
        pod.name for pod in variant.sentinel_pods()
    }
    for name in sorted(names):
        # Ждём, пока старый под исчезнет из API, а затем готовности варианта:
        # `restart_pod` удаляет под без ожидания, и старый Terminating-под
        # ещё числится Ready, из-за чего `wait_ready` возвращается сразу,
        # а следующие шаги видят поды без новых `resolv.conf` или пустой
        # список подов Sentinel.
        variant.kube.delete_pod(name, wait=True, grace=0)
        # Ждём вариант после каждого пода: одновременный рестарт всех Sentinel
        # оставляет их с разными мастерами, и `master_agreement` не сходится
        # за 300 с.
        variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)


def _zone(kube: Kube, node: str) -> str:
    return kube.node_zones().get(node, "") if node else ""


def _ensure_coredns_on_node(kube: Kube, coredns: CoreDns, node: str) -> None:
    """Переместить реплику CoreDNS на заданный узел, если её там нет.

    После остановки узла managed-контроллер может поставить новую реплику на
    соседний узел той же зоны; чтобы следующая ячейка остановила тот же узел,
    удаляем реплику с другого узла (сначала той же зоны) и ждём, пока
    планировщик выберет нужный. Число попыток ограничено, ошибка не маскируется.
    """

    zones = kube.node_zones()
    target_zone = zones.get(node, "")
    for _ in range(6):
        pods = coredns.pods()
        nodes = {pod.node for pod in pods if pod.node}
        if node in nodes:
            return
        if not pods:
            raise LabError("нет подов CoreDNS: переносить нечего")
        wrong = next(
            (
                pod
                for pod in pods
                if pod.node and pod.node != node and zones.get(pod.node) == target_zone
            ),
            None,
        )
        if wrong is None:
            wrong = next((pod for pod in pods if pod.node and pod.node != node), None)
        if wrong is None:
            raise LabError("у подов CoreDNS не проставлены узлы")
        kube.with_namespace(KUBE_SYSTEM).delete_pod(wrong.name, wait=False, grace=0)
        coredns.wait_replicas(CORE_DNS_REPLICAS)
    if node not in {pod.node for pod in coredns.pods()}:
        raise LabError(f"не удалось поставить реплику CoreDNS на узел {node}")


def _pod_entry(pod, zones: Mapping[str, str]) -> dict:
    return {
        "pod": pod.name,
        "node": pod.node,
        "zone": zones.get(pod.node, ""),
        "ip": pod.ip,
        "ready": pod.ready,
    }


def _placement_snapshot(
    kube: Kube,
    coredns: CoreDns,
    variants: list[Variant],
    probe_pods: Mapping[str, list[str]],
) -> dict:
    """Размещение CoreDNS, данных, Sentinel и проб на момент начала ячейки."""

    zones = kube.node_zones()
    result: dict = {
        "core_dns": [_pod_entry(pod, zones) for pod in coredns.pods()],
        "variants": {},
    }
    for variant in variants:
        entry: dict = {"probe_pods": []}
        for key, getter in (
            ("data", variant.data_pods),
            ("sentinel", variant.sentinel_pods),
        ):
            try:
                pods = getter()
            except Exception:  # noqa: BLE001 — размещение не должно ронять замер
                pods = []
            entry[key] = [_pod_entry(pod, zones) for pod in pods]
        sentinel_by_name = {pod["pod"]: pod for pod in entry["sentinel"]}
        data_by_name = {pod["pod"]: pod for pod in entry["data"]}
        try:
            master = variant.master().pod
        except LabError:
            master = None
        master_entry = data_by_name.get(master) or sentinel_by_name.get(master)
        entry["master_pod"] = master
        entry["master_node"] = master_entry["node"] if master_entry else None
        entry["master_zone"] = master_entry["zone"] if master_entry else None
        entry["probe_pods"] = [
            {
                "pod": name,
                "node": (
                    sentinel_by_name.get(name) or data_by_name.get(name) or {}
                ).get("node"),
                "zone": (
                    sentinel_by_name.get(name) or data_by_name.get(name) or {}
                ).get("zone"),
            }
            for name in probe_pods.get(variant.name, [])
        ]
        result["variants"][variant.name] = entry
    return result


def _coredns_target_ips(coredns: CoreDns, node: str | None = None) -> list[str]:
    return [
        pod.ip
        for pod in coredns.pods()
        if pod.ip and (node is None or pod.node == node)
    ]


def _wait_coredns_ready_after(
    coredns: CoreDns,
    stopped_node: str,
    replicas: int,
    *,
    since: float,
    timeout_s: float,
) -> float | None:
    """Дождаться новой реплики CoreDNS вместо остановленной, вернуть время."""

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        pods = coredns.pods()
        ready_elsewhere = [
            pod for pod in pods if pod.ready and pod.node and pod.node != stopped_node
        ]
        if len(ready_elsewhere) >= replicas:
            return round(time.monotonic() - since, 1)
        time.sleep(1)
    return None


def _metric_delta(
    before: Mapping[str, Mapping[str, float]],
    after: Mapping[str, Mapping[str, float]],
    needle: str,
) -> float | int | None:
    """Прирост счётчиков кэша по подам с учётом пересоздания пода."""

    found = False
    total = 0.0
    for pod, values in after.items():
        for metric, value in values.items():
            if needle not in metric or not metric.endswith("_total"):
                continue
            found = True
            previous = before.get(pod, {}).get(metric)
            if previous is None:
                total += value
            else:
                total += max(0.0, value - previous)
    if not found:
        return None
    return int(total) if float(total).is_integer() else round(total, 1)


def _is_ip(address: str) -> bool:
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    return True


def _error_text(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _ask(variant: Variant, targets: Mapping[str, SentinelTarget]) -> Callable[[str], str]:
    group = str(variant.spec.master_group)

    def ask(pod: str) -> str:
        target = targets[pod]
        stages: list[ProbeStage] = []
        sentinel_command = f"SENTINEL get-master-addr-by-name {group}"
        sentinel_started = time.monotonic()
        try:
            answer = variant.ask_sentinel(
                target,
                "SENTINEL",
                "get-master-addr-by-name",
                group,
                timeout=PROBE_TIMEOUT_S,
            )
        except Exception as exc:
            stages.append(
                ProbeStage(
                    at=sentinel_started,
                    stage="sentinel",
                    command=sentinel_command,
                    ok=False,
                    latency_s=round(time.monotonic() - sentinel_started, 3),
                    error=_error_text(exc),
                )
            )
            exc.stages = tuple(stages)  # type: ignore[attr-defined]
            raise
        stages.append(
            ProbeStage(
                at=sentinel_started,
                stage="sentinel",
                command=sentinel_command,
                ok=True,
                latency_s=round(time.monotonic() - sentinel_started, 3),
                answer=answer,
            )
        )
        address = answer.splitlines()[0].strip() if answer else ""
        # Sentinel отдаёт клиенту адрес мастера. Если это имя, клиент
        # разрешает его через CoreDNS на каждом подключении, и отказ DNS
        # рвёт соединение, даже когда сам Sentinel отвечает. Адрес-IP
        # разрешать не нужно. Проверка идёт в том же поде и контейнере, что
        # и запрос.
        if address and not _is_ip(address):
            resolve_started = time.monotonic()
            resolve_command = f"getent hosts {address}"
            try:
                resolved = variant.kube.exec(
                    target.pod,
                    ["getent", "hosts", address],
                    container=target.container,
                    timeout=PROBE_TIMEOUT_S,
                )
            except Exception as exc:
                stages.append(
                    ProbeStage(
                        at=resolve_started,
                        stage="getent",
                        command=resolve_command,
                        ok=False,
                        latency_s=round(time.monotonic() - resolve_started, 3),
                        error=_error_text(exc),
                    )
                )
                exc.stages = tuple(stages)  # type: ignore[attr-defined]
                raise
            stages.append(
                ProbeStage(
                    at=resolve_started,
                    stage="getent",
                    command=resolve_command,
                    ok=True,
                    latency_s=round(time.monotonic() - resolve_started, 3),
                    answer=resolved,
                )
            )
        return ProbeCall(answer, stages)

    return ask


def _sentinel_snapshot(
    variant: Variant,
    targets: Mapping[str, SentinelTarget],
    pods: list[str],
) -> dict:
    """Ответы каждого живого Sentinel: мастер и кворум."""

    group = str(variant.spec.master_group)
    result: dict = {}
    for pod in pods:
        target = targets[pod]
        entry: dict = {}
        for label, args in (
            ("get_master", ("SENTINEL", "get-master-addr-by-name", group)),
            ("ckquorum", ("SENTINEL", "ckquorum", group)),
        ):
            command = " ".join(args)
            try:
                answer = variant.ask_sentinel(target, *args, timeout=PROBE_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 — под может быть уже недоступен
                entry[label] = {"command": command, "ok": False, "error": _error_text(exc)}
            else:
                entry[label] = {"command": command, "ok": True, "answer": answer}
        result[pod] = entry
    return result


class _SentinelStateWatch:
    """Снимает состояние Sentinel во время ячейки, не блокируя пробу."""

    def __init__(
        self,
        variant: Variant,
        targets: Mapping[str, SentinelTarget],
        pods: list[str],
        *,
        interval_s: float = 10.0,
    ) -> None:
        self.variant = variant
        self.targets = targets
        self.pods = list(pods)
        self.interval_s = interval_s
        self.samples: list[dict] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="sentinel-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=PROBE_TIMEOUT_S * max(1, len(self.pods)) * 2 + 5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            at = time.monotonic()
            states = _sentinel_snapshot(self.variant, self.targets, self.pods)
            self.samples.append({"at": at, "states": states})
            self._stop.wait(self.interval_s)


def _resolv_conf(variant: Variant, targets: Mapping[str, SentinelTarget], pods: list[str]) -> dict:
    result: dict = {}
    for pod in pods:
        target = targets[pod]
        try:
            content = variant.kube.exec(
                target.pod,
                ["cat", "/etc/resolv.conf"],
                container=target.container,
                timeout=PROBE_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — снимок не должен ронять замер
            result[pod] = {"ok": False, "error": _error_text(exc)}
        else:
            result[pod] = {
                "ok": True,
                "content": content,
                "nameservers": list(resolv_conf_nameservers(content)),
                "options": resolv_conf_options(content),
            }
    return result


def _can_i(kube: Kube, *args: str) -> bool:
    """`kubectl auth can-i ...`: «no» приходит ненулевым кодом, это не ошибка."""

    try:
        output = kube.run(
            kube.base("kube-system") + ["auth", "can-i", *args],
            timeout=30,
        )
    except LabError:
        return False
    return output.strip().lower().startswith("yes")


def _cilium_inventory(kube: Kube) -> dict:
    """Версия и конфигурация Cilium в Managed K8s (только чтение)."""

    result: dict = {}
    try:
        daemonset = kube.get_object("daemonset", "cilium", namespace=KUBE_SYSTEM)
        containers = (
            (daemonset.get("spec") or {}).get("template", {}).get("spec", {}).get("containers")
            or []
        )
        result["cilium_images"] = {
            str(item.get("name")): item.get("image") for item in containers
        }
    except Exception as exc:  # noqa: BLE001
        result["cilium_images_error"] = _error_text(exc)
    for kind, name in (("deployment", "cilium-operator"), ("deployment", "hubble-relay")):
        try:
            item = kube.get_object(kind, name, namespace=KUBE_SYSTEM)
            containers = (
                (item.get("spec") or {}).get("template", {}).get("spec", {}).get("containers")
                or []
            )
            result[f"{name}_images"] = {
                str(container.get("name")): container.get("image") for container in containers
            }
        except Exception as exc:  # noqa: BLE001 — релея может не быть
            result[f"{name}_error"] = _error_text(exc)
    try:
        configmap = kube.get_object("configmap", "cilium-config", namespace=KUBE_SYSTEM)
        data = configmap.get("data") or {}
        result["cilium_config"] = {
            key: data.get(key)
            for key in (
                "kube-proxy-replacement",
                "routing-mode",
                "tunnel-protocol",
                "enable-bpf-masquerade",
            )
            if key in data
        }
        result["cilium_config_labels"] = dict(
            (configmap.get("metadata") or {}).get("labels") or {}
        )
    except Exception as exc:  # noqa: BLE001
        result["cilium_config_error"] = _error_text(exc)
    result["kube_proxy_daemonset"] = kube.object_exists(
        "daemonset", "kube-proxy", namespace=KUBE_SYSTEM
    )
    result["ciliumnodeconfig_crd"] = kube.object_exists(
        "crd", "ciliumnodeconfigs.cilium.io", namespace=""
    )
    result["ciliumlocalredirectpolicy_crd"] = kube.object_exists(
        "crd", "ciliumlocalredirectpolicies.cilium.io", namespace=""
    )
    result["can_i"] = {
        "patch_cilium_config": _can_i(kube, "patch", "configmap/cilium-config"),
        "create_ciliumnodeconfig": _can_i(
            kube, "create", "ciliumnodeconfigs.cilium.io"
        ),
        "create_ciliumlocalredirectpolicy": _can_i(
            kube, "create", "ciliumlocalredirectpolicies.cilium.io"
        ),
    }
    try:
        policies = kube.list_objects(
            "ciliumlocalredirectpolicies", namespace=KUBE_SYSTEM
        )
        result["ciliumlocalredirectpolicies"] = [
            {
                "name": (item.get("metadata") or {}).get("name"),
                "spec": item.get("spec"),
            }
            for item in policies
        ]
    except Exception as exc:  # noqa: BLE001 — CRD может отсутствовать
        result["ciliumlocalredirectpolicies_error"] = _error_text(exc)
    attempts: list[dict] = []
    for binary in ("cilium-dbg", "cilium"):
        args = kube.base(KUBE_SYSTEM) + [
            "exec",
            "ds/cilium",
            "-c",
            "cilium-agent",
            "--",
            binary,
            "config",
            "get",
            "kube-proxy-replacement",
        ]
        try:
            output = kube.run(args, timeout=30)
        except Exception as exc:  # noqa: BLE001
            attempts.append({"binary": binary, "ok": False, "error": _error_text(exc)})
            continue
        result["cilium_dbg_kube_proxy_replacement"] = {
            "binary": binary,
            "ok": True,
            "output": output.strip(),
            "attempts": attempts,
        }
        attempts = []
        try:
            status = kube.run(
                kube.base(KUBE_SYSTEM)
                + [
                    "exec",
                    "ds/cilium",
                    "-c",
                    "cilium-agent",
                    "--",
                    binary,
                    "status",
                    "--verbose",
                ],
                timeout=60,
            )
            result["cilium_status_lines"] = [
                line
                for line in status.splitlines()
                if any(
                    key in line
                    for key in (
                        "KubeProxyReplacement",
                        "Cilium:",
                        "Routing:",
                        "Tunnel:",
                        "NodeMonitor",
                    )
                )
            ]
        except Exception as exc:  # noqa: BLE001
            result["cilium_status_error"] = _error_text(exc)
        break
    if attempts:
        result["cilium_dbg_error"] = attempts
    return result


def _probe_dns_path(
    variant: Variant,
    target: SentinelTarget,
    coredns: CoreDns,
    node_local: NodeLocalDns,
    *,
    node_local_dns: bool,
) -> dict:
    """Активный DNS-запрос из пробного пода и прирост счётчиков кэша.

    В ячейке `redis-cloudpirates` Sentinel отдаёт IP мастера, поэтому проба
    окна не делает DNS-запросов. Чтобы подтвердить тракт, из того же пода и
    контейнера один раз выполняется `getent hosts`, а до и после снимаются
    счётчики NodeLocal и CoreDNS.
    """

    coredns_before = coredns.metrics_by_pod()
    nodelocal_before = node_local.metrics_by_pod() if node_local_dns else {}
    command = ["getent", "hosts", "kubernetes.default.svc.cluster.local"]
    result: dict = {
        "pod": target.pod,
        "container": target.container,
        "command": " ".join(command),
        "ok": False,
    }
    try:
        output = variant.kube.exec(
            target.pod,
            command,
            container=target.container,
            timeout=PROBE_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 — снимок не должен ронять замер
        result["error"] = _error_text(exc)
    else:
        result["ok"] = True
        result["output"] = output.strip()
    coredns_after = coredns.metrics_by_pod()
    nodelocal_after = node_local.metrics_by_pod() if node_local_dns else {}
    result["coredns_cache_requests"] = _metric_delta(
        coredns_before, coredns_after, "coredns_cache_requests_total"
    )
    result["node_local_requests"] = (
        _metric_delta(nodelocal_before, nodelocal_after, "requests_total")
        if node_local_dns
        else None
    )
    return result


def _dns_path(
    resolv_conf: Mapping[str, Mapping[str, dict]],
    dns_probe: Mapping[str, Mapping],
    *,
    node_local_dns: bool,
) -> dict:
    """Подтвердить перехват DNS: resolv.conf подов и счётчики кэша.

    Ячейка с NodeLocal действительна, только если у всех пробных подов
    `nameserver 169.254.20.10`, активный запрос прошёл через NodeLocal и
    CoreDNS. Без NodeLocal nameserver-а NodeLocal в resolv.conf быть не должно,
    а запрос обязан дойти до CoreDNS.
    """

    pods: dict[str, dict[str, dict]] = {}
    all_resolv_ok = bool(resolv_conf)
    for variant_name, entries in resolv_conf.items():
        variant_pods: dict[str, dict] = {}
        for pod, entry in (entries or {}).items():
            nameservers = list(entry.get("nameservers") or [])
            ok = bool(entry.get("ok")) and bool(nameservers)
            if node_local_dns:
                matches = nameservers == [NODELOCAL_DNS_IP]
            else:
                matches = ok and NODELOCAL_DNS_IP not in nameservers
            if not ok or not matches:
                all_resolv_ok = False
            variant_pods[pod] = {
                "ok": ok,
                "nameservers": nameservers,
                "uses_node_local": NODELOCAL_DNS_IP in nameservers,
                "matches": matches,
            }
        pods[variant_name] = variant_pods
        if not variant_pods:
            all_resolv_ok = False

    probe_results: dict[str, dict] = {}
    probes_ok = bool(dns_probe)
    for variant_name, probe in dns_probe.items():
        coredns_requests = probe.get("coredns_cache_requests")
        nodelocal_requests = probe.get("node_local_requests")
        coredns_ok = coredns_requests is not None and coredns_requests > 0
        nodelocal_ok = (
            nodelocal_requests is not None and nodelocal_requests > 0
            if node_local_dns
            else True
        )
        ok = bool(probe.get("ok")) and coredns_ok and nodelocal_ok
        if not ok:
            probes_ok = False
        probe_results[variant_name] = {
            **probe,
            "coredns_ok": coredns_ok,
            "node_local_ok": nodelocal_ok,
            "ok": ok,
        }
    return {
        "path": "nodelocal" if node_local_dns else "coredns",
        "probe_pods": pods,
        "probes": probe_results,
        "resolv_matches": all_resolv_ok,
        "probes_match": probes_ok,
        "path_valid": all_resolv_ok and probes_ok,
    }


def _cilium_snapshot(kube: Kube, needles: list[str]) -> dict:
    """Backend-адреса Cilium для kube-dns, если в кластере есть cilium-dbg."""

    attempts: list[dict] = []
    for binary in ("cilium-dbg", "cilium"):
        args = kube.base("kube-system") + [
            "exec",
            "ds/cilium",
            "-c",
            "cilium-agent",
            "--",
            binary,
            "service",
            "list",
        ]
        try:
            output = kube.run(args, timeout=30)
        except Exception as exc:  # noqa: BLE001 — утилита может отсутствовать
            attempts.append({"binary": binary, "ok": False, "error": _error_text(exc)})
            continue
        lines = [
            line
            for line in output.splitlines()
            if not needles or any(needle in line for needle in needles)
        ]
        return {"binary": binary, "ok": True, "filtered_lines": lines, "attempts": attempts}
    return {"ok": False, "attempts": attempts}


def _serialize_stage(stage: ProbeStage, triggered: float) -> dict:
    entry: dict = {
        "at": round(stage.at, 3),
        "t_s": round(stage.at - triggered, 3),
        "stage": stage.stage,
        "command": stage.command,
        "ok": stage.ok,
        "latency_s": stage.latency_s,
    }
    if stage.answer is not None:
        entry["answer"] = stage.answer
    if stage.error is not None:
        entry["error"] = stage.error
    return entry


def _serialize_attempt(attempt: ProbeAttempt, triggered: float) -> dict:
    entry: dict = {
        "at": round(attempt.at, 3),
        "t_s": round(attempt.at - triggered, 3),
        "pod": attempt.pod,
        "ok": attempt.ok,
        "latency_s": attempt.latency_s,
    }
    if attempt.value is not None:
        entry["value"] = attempt.value
    if attempt.error is not None:
        entry["error"] = attempt.error
    if attempt.stages:
        entry["stages"] = [_serialize_stage(stage, triggered) for stage in attempt.stages]
    return entry


def _serialize_sample(sample: ProbeSample, triggered: float) -> dict:
    entry: dict = {
        "at": round(sample.at, 3),
        "t_s": round(sample.at - triggered, 3),
        "ok": sample.ok,
        "latency_s": sample.latency_s,
    }
    for key in ("value", "pod", "node", "zone"):
        value = getattr(sample, key)
        if value is not None:
            entry[key] = value
    if sample.stages:
        entry["stages"] = [_serialize_stage(stage, triggered) for stage in sample.stages]
    if sample.attempts:
        entry["attempts"] = [
            _serialize_attempt(attempt, triggered) for attempt in sample.attempts
        ]
    return entry


def _serialize_direct_sample(sample, triggered: float) -> dict:
    entry: dict = {
        "at": round(sample.at, 3),
        "t_s": round(sample.at - triggered, 3),
        "t_end_s": round(sample.finished_at - triggered, 3),
        "ip": sample.ip,
        "ok": sample.ok,
        "status": sample.status,
        "latency_s": sample.latency_s,
    }
    if sample.error is not None:
        entry["error"] = sample.error
    return entry


def _serialize_node_transitions(samples, triggered: float) -> list[dict]:
    return [
        {
            "at": round(sample.at, 3),
            "t_s": round(sample.at - triggered, 3),
            "ready_status": sample.ready_status,
            "ready_reason": sample.ready_reason,
            "taints": list(sample.taints),
            "unschedulable": sample.unschedulable,
        }
        for sample in samples
    ]


def _node_transition_times(transitions: list[dict], triggered: float) -> tuple[float | None, float | None]:
    not_ready: float | None = None
    unreachable: float | None = None
    for entry in transitions:
        if entry["at"] < triggered:
            continue
        if not_ready is None and entry["ready_status"] != "True":
            not_ready = entry["t_s"]
        if unreachable is None and (
            entry.get("ready_reason") == "NodeStatusUnknown"
            or "node.kubernetes.io/unreachable" in entry.get("taints", [])
        ):
            unreachable = entry["t_s"]
        if not_ready is not None and unreachable is not None:
            break
    return not_ready, unreachable


def _failure_bounds(samples: list[ProbeSample], triggered: float) -> tuple[float | None, float | None]:
    failed = next((sample for sample in samples if not sample.ok), None)
    if failed is None:
        return None, None
    recovered = next(
        (sample for sample in samples if sample.ok and sample.at > failed.at), None
    )
    return (
        round(failed.at - triggered, 3),
        None if recovered is None else round(recovered.at - triggered, 3),
    )


def _quorum(
    variant: Variant, targets: Mapping[str, SentinelTarget], pods: list[str]
) -> Callable[[], int | None]:
    """Сколько Sentinel считают себя живыми: максимум из ответов `ckquorum`."""

    group = str(variant.spec.master_group)

    def ask() -> int | None:
        usable: int | None = None
        for pod in pods:
            try:
                answer = variant.ask_sentinel(
                    targets[pod], "SENTINEL", "ckquorum", group, timeout=PROBE_TIMEOUT_S
                )
            except Exception:  # noqa: BLE001 — под может быть уже недоступен
                answer = ""
            value = parse_ckquorum_usable(answer)
            if value is not None and (usable is None or value > usable):
                usable = value
        return usable

    return ask


def _failed_and_recovered(probe: CommandProbe) -> bool:
    """Проба уже падала и снова отвечает; до отказа это ещё не «восстановилась»."""

    samples = probe.samples
    return bool(samples) and samples[-1].ok and any(not sample.ok for sample in samples)


def _answers(probe: CommandProbe) -> bool:
    return bool(probe.samples) and probe.samples[-1].ok


def _wait_outage_and_recovery(
    probes: Mapping[str, tuple[CommandProbe, QuorumWatch]],
    *,
    timeout_s: float,
    quiet_after_s: float | None = None,
) -> bool:
    """Дождаться конца окна отказа.

    Полный цикл — все пробы увидели отказ и снова отвечают. Второй выход
    нужен, когда отказа не было вовсе: отказ зоны не обязан ломать DNS, если
    реплики CoreDNS стоят в других зонах, а Sentinel с анонсом по IP вообще
    не ходят в DNS. Тогда после `quiet_after_s` наблюдения и живых пробах
    окно равно нулю — ждать 15 минут нечего.
    """

    started = time.monotonic()
    deadline = started + timeout_s
    while time.monotonic() < deadline:
        if probes and all(_failed_and_recovered(probe) for probe, _ in probes.values()):
            return True
        if (
            quiet_after_s is not None
            and time.monotonic() - started >= quiet_after_s
            and all(_answers(probe) for probe, _ in probes.values())
        ):
            return True
        time.sleep(1)
    return False


def _wait_node_up(kube: Kube, node: str) -> None:
    deadline = time.monotonic() + NODE_TIMEOUT_S
    while not kube.node_ready(node):
        if time.monotonic() > deadline:
            raise LabError(f"узел {node} не вернулся в Ready за {NODE_TIMEOUT_S:.0f} с")
        time.sleep(2)


def _probe_pods(
    variant: SentinelVariant,
    targets: Mapping[str, SentinelTarget],
    *,
    stopped_node: str,
) -> list[str]:
    """Поды для пробы: живые и не под мастера.

    Под мастера исключается, потому что своё полное имя он разрешает из
    `/etc/hosts`, и `getent hosts` не идёт в CoreDNS: проба из него давала
    нулевое окно при выключенном CoreDNS. Если живых подов кроме мастера
    нет, мастер остаётся: лучше измерить хотя бы доступность Sentinel.
    """

    candidates = [
        pod.name
        for pod in variant.sentinel_pods()
        if pod.node != stopped_node and pod.name in targets
    ]
    try:
        master_pod = variant.master().pod
    except LabError:
        return candidates
    without_master = [name for name in candidates if name != master_pod]
    return without_master or candidates


def _run_cell(
    kube: Kube,
    report: Report,
    *,
    outage: str,
    node_local_dns: bool,
    repeat: int | None = None,
) -> dict:
    coredns = CoreDns(kube)
    node_local = NodeLocalDns(kube)
    variants = _measured_variants(kube)
    if not variants:
        names = ", ".join(DNS_MATRIX_VARIANTS)
        raise LabError(f"в namespace нет подов вариантов {names}: мерить нечего")

    original_replicas = coredns.replicas()
    node_local_before = node_local.installed()
    # Перезапуск подов нужен только когда меняется DNS-конфигурация: он
    # перечитывает `resolv.conf` при старте. В ячейке «без NodeLocal» при
    # исходном «без NodeLocal» менять нечего, и лишний рестарт всех подов
    # только добавляет риск раскола Sentinel.
    restart_needed = False
    dns_controllers: dict[str, PodDnsConfig] = {}
    dns_backups: dict[str, list[WorkloadDnsConfig]] = {}
    dns_changed = False
    dns_probe: dict[str, dict] = {}
    dns_path: dict = {}
    cilium_inventory: dict = {}
    # Автоскейлер DNS считает реплики по числу узлов и на время ячейки
    # отключается: иначе он возвращает свои две реплики поверх трёх, которые
    # ставит матрица, и часть ячеек меряет не то состояние.
    autoscaler_replicas = coredns.autoscaler_replicas()
    stopped_node = ""
    probes: dict[str, tuple[CommandProbe, QuorumWatch]] = {}
    watches: dict[str, _SentinelStateWatch] = {}
    variant_targets: dict[str, dict[str, SentinelTarget]] = {}
    resolv_conf: dict[str, dict] = {}
    sentinel_before: dict[str, dict] = {}
    sentinel_after: dict[str, dict] = {}
    cilium_before: dict = {}
    cilium_after: dict = {}
    endpoints: EndpointsWatch | None = None
    direct: DirectDnsWatch | None = None
    node_watch: NodeWatch | None = None
    endpoint_removed_s: float | None = None
    endpoint_removed_not_ready_s: float | None = None
    stop_info: dict = {}
    stopped_coredns: list[dict] = []
    direct_meta: dict = {}
    direct_result: dict = {}
    node_transitions: list[dict] = []
    t_stop_call_end: float | None = None
    stop_call_duration_s: float | None = None
    t_pod_last_answer: float | None = None
    t_pod_first_timeout: float | None = None
    unresponsive_in_endpoints_s: float | None = None
    unresponsive_error_s: float | None = None
    t_node_not_ready_s: float | None = None
    t_node_unreachable_s: float | None = None
    coredns_ready_s: float | None = None
    nodelocal_ttl = {"ttl_s": None, "denial_ttl_s": None}
    nodelocal_before: dict[str, dict[str, float]] = {}
    nodelocal_after: dict[str, dict[str, float]] = {}
    coredns_before: dict[str, dict[str, float]] = {}
    coredns_after: dict[str, dict[str, float]] = {}
    cell_result: dict = {"outage": outage, "node_local_dns": node_local_dns}
    cleanup: dict = {}
    if repeat is not None:
        cell_result["repeat"] = repeat
    try:
        cleanup["before"] = cleanup_stale_pods(kube)
        cluster = node_local._cluster_domain()
        for variant in variants:
            controller = PodDnsConfig(
                kube,
                namespace=variant.namespace,
                selector=variant.spec.pod_selector,
                cluster=cluster,
            )
            dns_controllers[variant.name] = controller
            dns_backups[variant.name] = controller.capture()
        for variant in variants:
            controller = dns_controllers[variant.name]
            backups = dns_backups[variant.name]
            # С NodeLocal поды принудительно смотрят на 169.254.20.10: в
            # Cilium strict сервис kube-dns DNAT-ится мимо NodeLocal. Без
            # NodeLocal возвращается исходный dnsPolicy/dnsConfig шаблона.
            if node_local_dns:
                if controller.force(backups):
                    dns_changed = True
            elif controller.restore(backups):
                dns_changed = True
        restart_needed = node_local_before != node_local_dns or dns_changed
        if autoscaler_replicas:
            coredns.set_autoscaler_replicas(0)
            coredns.wait_autoscaler_stopped()
        coredns.set_replicas(CORE_DNS_REPLICAS)
        state = coredns.wait_replicas(CORE_DNS_REPLICAS)
        if outage == "zone":
            stopped_node = select_stop_node(kube, coredns, node=STOP_NODE, zone=STOP_ZONE)
            cleanup["node_at_start"] = cleanup_node_taints(kube, stopped_node)
            _ensure_coredns_on_node(kube, coredns, stopped_node)
            state = coredns.wait_replicas(CORE_DNS_REPLICAS)
        node_local.set_enabled(node_local_dns)
        valid = state.matches(CORE_DNS_REPLICAS) and node_local.installed() == node_local_dns

        if restart_needed:
            for variant in variants:
                _restart_data_pods(variant)

        # Managed K8s может удалить DaemonSet NodeLocal DNSCache через 10–20 с
        # после apply. Перепроверяем после рестарта подов, чтобы не мерить
        # обычный CoreDNS под видом ячейки с NodeLocal.
        if node_local.installed() != node_local_dns:
            raise LabError(
                f"состояние NodeLocal DNSCache изменилось: ожидали {node_local_dns}, "
                f"получили {node_local.installed()}"
            )

        zones = kube.node_zones()
        probe_pods: dict[str, list[str]] = {}
        for variant in variants:
            targets = {target.pod: target for target in variant.sentinel_targets()}
            variant_targets[variant.name] = targets
            pods = _probe_pods(variant, targets, stopped_node=stopped_node)
            probe_pods[variant.name] = pods
            pod_meta = {
                pod.name: (pod.node, zones.get(pod.node, ""))
                for pod in variant.sentinel_pods()
            }
            probe = CommandProbe(
                _ask(variant, targets),
                pods,
                interval_s=PROBE_INTERVAL_S,
                timeout_s=PROBE_TIMEOUT_S,
                pod_meta=pod_meta,
            )
            quorum = QuorumWatch(_quorum(variant, targets, pods))
            probes[variant.name] = (probe, quorum)
            watches[variant.name] = _SentinelStateWatch(variant, targets, pods)
            resolv_conf[variant.name] = _resolv_conf(variant, targets, pods)
            sentinel_before[variant.name] = {
                "at": round(time.monotonic(), 3),
                "states": _sentinel_snapshot(variant, targets, pods),
            }

        for variant in variants:
            pods = probe_pods.get(variant.name) or []
            if not pods:
                continue
            targets = variant_targets[variant.name]
            dns_probe[variant.name] = _probe_dns_path(
                variant,
                targets[pods[0]],
                coredns,
                node_local,
                node_local_dns=node_local_dns,
            )
        dns_path = _dns_path(resolv_conf, dns_probe, node_local_dns=node_local_dns)
        valid = valid and bool(dns_path.get("path_valid"))

        cilium_needles = ["10.96.0.2", *[pod.ip for pod in coredns.pods() if pod.ip]]
        cilium_before = _cilium_snapshot(kube, cilium_needles)
        cilium_inventory = _cilium_inventory(kube)
        placement = _placement_snapshot(kube, coredns, variants, probe_pods)
        if outage == "zone" and stopped_node:
            entries = placement.get("core_dns") or []
            stopped_coredns = [
                dict(entry)
                for entry in entries
                if entry.get("node") == stopped_node and entry.get("ip")
            ]
            if not stopped_coredns:
                raise LabError(
                    f"на остановленном узле {stopped_node} нет пода CoreDNS с IP: "
                    "прямой опрос по IP не построить"
                )
            variant = variants[0]
            targets_for_variant = variant_targets[variant.name]
            pods_meta = {pod.name: pod for pod in variant.sentinel_pods()}
            probe_pod = next(
                (
                    name
                    for name in probe_pods[variant.name]
                    if name in targets_for_variant
                    and name in pods_meta
                    and pods_meta[name].node != stopped_node
                ),
                None,
            )
            if probe_pod is None:
                raise LabError(
                    f"нет пробного пода {variant.name} на другом узле "
                    f"для прямого опроса CoreDNS ({stopped_node})"
                )
            probe_pod_info = pods_meta[probe_pod]
            direct = DirectDnsWatch(
                variant.kube,
                pod=probe_pod,
                container=targets_for_variant[probe_pod].container,
                targets=[
                    DirectDnsTarget(
                        pod=entry["pod"],
                        ip=entry["ip"],
                        node=entry.get("node", ""),
                        zone=entry.get("zone", ""),
                    )
                    for entry in stopped_coredns
                ],
                timeout_s=DIRECT_DNS_TIMEOUT_S,
                interval_s=DIRECT_DNS_INTERVAL_S,
            )
            direct_meta = {
                "probe_pod": probe_pod,
                "probe_node": probe_pod_info.node,
                "probe_zone": zones.get(probe_pod_info.node, ""),
                "probe_container": targets_for_variant[probe_pod].container,
                "probe_resolv_conf": resolv_conf[variant.name].get(probe_pod),
                "query_name": "kubernetes.default.svc.cluster.local",
                "query_port": 53,
                "interval_s": DIRECT_DNS_INTERVAL_S,
                "timeout_s": DIRECT_DNS_TIMEOUT_S,
                "targets": [dict(entry) for entry in stopped_coredns],
            }
        coredns_before = coredns.metrics_by_pod()
        if node_local_dns:
            nodelocal_ttl = node_local.corefile_ttl()
            nodelocal_before = node_local.metrics_by_pod()
        cell = report.add_dns_cell(
            core_dns_replicas=state.replicas,
            core_dns_zones=list(state.zones),
            node_local_dns=node_local_dns,
            killed_zone=_zone(kube, stopped_node),
            killed_node=stopped_node or None,
            outage=outage,
            valid=valid,
            repeat=repeat,
            node_local_ttl_s=nodelocal_ttl["ttl_s"],
            node_local_denial_ttl_s=nodelocal_ttl["denial_ttl_s"],
            placement=placement,
        )

        for probe, quorum in probes.values():
            probe.start()
            quorum.start()
        for watch in watches.values():
            watch.start()

        endpoints = EndpointsWatch(kube, interval_s=ENDPOINTS_INTERVAL_S)
        endpoints.start()
        if outage == "zone" and stopped_node:
            node_watch = NodeWatch(kube, stopped_node, interval_s=NODE_WATCH_INTERVAL_S)
            node_watch.start()
        if direct is not None:
            direct.start()

        if outage == "dns":
            target_ips = _coredns_target_ips(coredns)
            outage_started: list[float] = []
            restore_started = 0.0
            with coredns.outage(
                seconds=DNS_OUTAGE_S,
                on_started=lambda: outage_started.append(time.monotonic()),
            ):
                # Тело выполняется после паузы, прямо перед восстановлением
                # реплик: по этой метке считается готовность CoreDNS.
                restore_started = time.monotonic()
            triggered = outage_started[0] if outage_started else restore_started
            coredns_ready_s = round(time.monotonic() - restore_started, 1)
            recovered = _wait_outage_and_recovery(
                probes, timeout_s=RECOVERY_TIMEOUT_S, quiet_after_s=QUIET_AFTER_S
            )
        else:
            target_ips = _coredns_target_ips(coredns, stopped_node)
            stop_info = stop_node(stopped_node)
            triggered = stop_info["started"]
            t_stop_call_end = round(stop_info["finished"] - triggered, 3)
            stop_call_duration_s = round(stop_info["duration_s"], 3)
            coredns_ready_s = _wait_coredns_ready_after(
                coredns,
                stopped_node,
                CORE_DNS_REPLICAS,
                since=triggered,
                timeout_s=COREDNS_READY_TIMEOUT_S,
            )
            recovered = _wait_outage_and_recovery(
                probes, timeout_s=NODE_TIMEOUT_S, quiet_after_s=QUIET_AFTER_S
            )
            if direct is not None:
                direct.stop()
            if node_watch is not None:
                node_watch.stop()
            start_node(stopped_node)
            _wait_node_up(kube, stopped_node)
            cleanup["after_return"] = cleanup_after_node_return(kube, stopped_node)
            if node_local_dns:
                node_local.wait_ready(timeout_s=NODE_TIMEOUT_S)

        endpoints.stop()
        endpoint_removed_s = endpoints.removal_after(triggered, target_ips)
        endpoint_removed_not_ready_s = endpoints.removal_after(
            triggered, target_ips, field="notReadyAddresses"
        )
        if direct is not None:
            samples = direct.snapshot()
            cutoff = (
                triggered + endpoint_removed_s
                if endpoint_removed_s is not None
                else None
            )
            last_ok, first_timeout = last_answer_and_first_timeout(
                samples, since=triggered, until=cutoff
            )
            if last_ok is not None:
                t_pod_last_answer = round(last_ok.finished_at - triggered, 3)
            if first_timeout is not None:
                t_pod_first_timeout = round(first_timeout.finished_at - triggered, 3)
            unresponsive_error_s = round(
                DIRECT_DNS_INTERVAL_S + DIRECT_DNS_TIMEOUT_S, 3
            )
            if endpoint_removed_s is not None and t_pod_last_answer is not None:
                unresponsive_in_endpoints_s = round(
                    endpoint_removed_s - t_pod_last_answer, 1
                )
            direct_result = {
                **direct_meta,
                "samples": len(samples),
                "timeouts": sum(1 for sample in samples if sample.status == "timeout"),
                "errors": sum(1 for sample in samples if sample.status == "error"),
                "t_pod_last_answer": t_pod_last_answer,
                "t_pod_first_timeout": t_pod_first_timeout,
                "unresponsive_in_endpoints_s": unresponsive_in_endpoints_s,
                "unresponsive_error_s": unresponsive_error_s,
                "raw_samples": [
                    _serialize_direct_sample(sample, triggered) for sample in samples
                ],
                "raw_output": list(direct.raw_lines),
            }
        if node_watch is not None:
            node_transitions = _serialize_node_transitions(
                node_watch.transitions(), triggered
            )
            t_node_not_ready_s, t_node_unreachable_s = _node_transition_times(
                node_transitions, triggered
            )
        if node_local_dns:
            nodelocal_after = node_local.metrics_by_pod()
        nodelocal_misses = (
            _metric_delta(nodelocal_before, nodelocal_after, "misses_total")
            if node_local_dns
            else None
        )
        nodelocal_hits = (
            _metric_delta(nodelocal_before, nodelocal_after, "hits_total")
            if node_local_dns
            else None
        )
        nodelocal_requests = (
            _metric_delta(nodelocal_before, nodelocal_after, "requests_total")
            if node_local_dns
            else None
        )
        coredns_after = coredns.metrics_by_pod()
        coredns_requests = _metric_delta(
            coredns_before, coredns_after, "coredns_cache_requests_total"
        )
        coredns_misses = _metric_delta(
            coredns_before, coredns_after, "coredns_cache_misses_total"
        )
        coredns_hits = _metric_delta(
            coredns_before, coredns_after, "coredns_cache_hits_total"
        )

        for variant in variants:
            variant.wait_ready(timeout_s=RECOVERY_TIMEOUT_S)

        for name, watch in watches.items():
            watch.stop()
            variant = next(item for item in variants if item.name == name)
            sentinel_after[name] = {
                "at": round(time.monotonic(), 3),
                "states": _sentinel_snapshot(
                    variant, variant_targets[name], probe_pods[name]
                ),
            }
        cilium_after = _cilium_snapshot(kube, cilium_needles)

        for name, (probe, quorum) in probes.items():
            probe.stop()
            quorum.stop()
            window = outage_window(probe.samples)
            quorum_min = quorum.minimum()
            switch = first_change(probe.samples)
            first_failure_s, first_recovery_s = _failure_bounds(
                probe.samples, triggered
            )
            report.record_dns(
                cell,
                name,
                dns_window_s=window,
                dns_quorum_min=quorum_min,
                t_switch_s=switch,
                t_endpoint_removed_s=endpoint_removed_s,
                t_endpoint_removed_not_ready_s=endpoint_removed_not_ready_s,
                t_coredns_ready_s=coredns_ready_s,
                t_stop_call_start=0.0 if outage == "zone" else None,
                t_stop_call_end=t_stop_call_end,
                stop_call_duration_s=stop_call_duration_s,
                t_pod_last_answer=t_pod_last_answer,
                t_pod_first_timeout=t_pod_first_timeout,
                unresponsive_in_endpoints_s=unresponsive_in_endpoints_s,
                unresponsive_error_s=unresponsive_error_s,
                t_node_not_ready_s=t_node_not_ready_s,
                t_node_unreachable_s=t_node_unreachable_s,
                node_local_misses=nodelocal_misses,
                node_local_hits=nodelocal_hits,
                samples=len(probe.samples),
            )
            watch_samples = []
            for sample in watches[name].samples:
                states = {}
                for pod, entry in sample["states"].items():
                    states[pod] = {
                        key: value
                        for key, value in entry.items()
                        if value is not None
                    }
                watch_samples.append(
                    {
                        "at": round(sample["at"], 3),
                        "t_s": round(sample["at"] - triggered, 3),
                        "states": states,
                    }
                )
            cell_result.setdefault("variants", {})[name] = {
                "dns_window_s": window,
                "dns_quorum_min": quorum_min,
                "t_switch_s": switch,
                "first_failure_s": first_failure_s,
                "first_recovery_s": first_recovery_s,
                "samples": len(probe.samples),
                "probe_pods": probe_pods[name],
                "probe_resolv_conf": resolv_conf[name],
                "sentinel_before": sentinel_before[name],
                "sentinel_during": watch_samples,
                "sentinel_after": sentinel_after[name],
                "raw_samples": [
                    _serialize_sample(sample, triggered) for sample in probe.samples
                ],
            }
        cell_result.update(
            {
                "valid": valid,
                "dns_changed": dns_changed,
                "dns_config_before": {
                    name: [backup.to_dict() for backup in backups]
                    for name, backups in dns_backups.items()
                },
                "dns_probe": dns_probe,
                "dns_path": dns_path,
                "cilium_inventory": cilium_inventory,
                "core_dns_replicas": state.replicas,
                "core_dns_zones": list(state.zones),
                "node_local_dns_before": node_local_before,
                "killed_node": stopped_node,
                "killed_zone": _zone(kube, stopped_node),
                "repeat": repeat,
                "t_stop_call_start": 0.0 if outage == "zone" else None,
                "t_stop_call_end": t_stop_call_end,
                "stop_call_duration_s": stop_call_duration_s,
                "t_stop_call": {
                    "instance_id": stop_info.get("instance_id"),
                    "status_before": stop_info.get("status_before"),
                    "called": stop_info.get("called"),
                    "duration_s": stop_info.get("duration_s"),
                }
                if stop_info
                else None,
                "t_pod_last_answer": t_pod_last_answer,
                "t_pod_first_timeout": t_pod_first_timeout,
                "direct_probe_interval_s": DIRECT_DNS_INTERVAL_S if direct else None,
                "direct_probe_timeout_s": DIRECT_DNS_TIMEOUT_S if direct else None,
                "unresponsive_in_endpoints_s": unresponsive_in_endpoints_s,
                "unresponsive_error_s": unresponsive_error_s,
                "t_endpoint_removed_s": endpoint_removed_s,
                "t_endpoint_removed_not_ready_s": endpoint_removed_not_ready_s,
                "endpoints_not_ready_seen": endpoints.not_ready_seen(target_ips),
                "t_node_not_ready_s": t_node_not_ready_s,
                "t_node_unreachable_s": t_node_unreachable_s,
                "node_transitions": node_transitions,
                "stopped_core_dns": stopped_coredns,
                "direct_probe": direct_result,
                "t_coredns_ready_s": coredns_ready_s,
                "endpoint_ips": target_ips,
                "node_local_ttl_s": nodelocal_ttl["ttl_s"],
                "node_local_denial_ttl_s": nodelocal_ttl["denial_ttl_s"],
                "node_local_misses": nodelocal_misses,
                "node_local_hits": nodelocal_hits,
                "node_local_requests": nodelocal_requests,
                "node_local_metrics": nodelocal_after if node_local_dns else {},
                "coredns_before": coredns_before,
                "coredns_after": coredns_after,
                "coredns_cache_requests": coredns_requests,
                "coredns_cache_misses": coredns_misses,
                "coredns_cache_hits": coredns_hits,
                "placement": placement,
                "endpoint_samples": len(endpoints.samples) if endpoints else 0,
                "cilium_before": cilium_before,
                "cilium_after": cilium_after,
                "recovered": recovered,
            }
        )
    finally:
        if direct is not None:
            direct.stop()
        if node_watch is not None:
            node_watch.stop()
        if endpoints is not None:
            endpoints.stop()
        for watch in watches.values():
            watch.stop()
        for probe, quorum in probes.values():
            probe.stop()
            quorum.stop()
        if stopped_node and not kube.node_ready(stopped_node):
            start_node(stopped_node)
            _wait_node_up(kube, stopped_node)
        if stopped_node and "after_return" not in cleanup:
            cleanup["after_return"] = cleanup_after_node_return(kube, stopped_node)
        coredns.set_replicas(original_replicas)
        # После возврата остановленного узла его Cilium agent и поды
        # поднимаются дольше 120 с; ждём CoreDNS с тем же запасом, что и
        # готовность реплики после отказа, чтобы finally не ронял уже
        # измеренную ячейку.
        coredns.wait_replicas(
            original_replicas, timeout_s=COREDNS_READY_TIMEOUT_S
        )
        if autoscaler_replicas:
            coredns.set_autoscaler_replicas(autoscaler_replicas)
        restored_dns = False
        for variant in variants:
            controller = dns_controllers.get(variant.name)
            backups = dns_backups.get(variant.name)
            if controller is not None and backups and controller.restore(backups):
                restored_dns = True
        # Сначала пересоздаём поды с восстановленным `dnsPolicy`, и только
        # потом гасим NodeLocal DNSCache: старые поды ещё смотрят на
        # `169.254.20.10`, и без NodeLocal их Sentinel зависает на
        # разрешении имён, `wait_ready` не сходится по кворуму, а
        # оставшиеся поды сохраняют старый `resolv.conf` в следующей ячейке.
        try:
            if restart_needed or restored_dns:
                for variant in variants:
                    _restart_data_pods(variant)
        finally:
            for variant in variants:
                controller = dns_controllers.get(variant.name)
                backups = dns_backups.get(variant.name)
                if controller is not None and backups:
                    controller.restore_update_strategy(backups)
            node_local.set_enabled(node_local_before)
    cell_result["cleanup"] = cleanup
    return cell_result


@pytest.mark.parametrize(
    "node_local_dns", NODE_LOCAL_CELLS, ids=["plain", "nodelocal"]
)
@pytest.mark.parametrize("outage", OUTAGE_MODES, ids=["dns", "zone"])
@pytest.mark.parametrize("repeat", range(REPEATS), ids=[f"r{i + 1}" for i in range(REPEATS)])
def test_dns_matrix(
    kube: Kube,
    report: Report,
    artifacts_dir: Path,
    outage: str,
    node_local_dns: bool,
    repeat: int,
) -> None:
    try:
        assert_dns_matrix_allowed()
        assert_destructive_allowed("DNS-матрица")
    except StandError as exc:
        pytest.skip(str(exc))
    if node_local_dns and not os.environ.get("E2E_NODELOCALDNS_MANIFEST", "").strip():
        pytest.skip("нет E2E_NODELOCALDNS_MANIFEST: ячейку с NodeLocal DNSCache не собрать")
    if outage == "zone" and shutil.which("yc") is None:
        pytest.skip("нет yc: узел не остановить")

    result = _run_cell(
        kube,
        report,
        outage=outage,
        node_local_dns=node_local_dns,
        repeat=repeat + 1 if REPEATS > 1 else None,
    )
    suffix = "nodelocal" if node_local_dns else "plain"
    name = f"dns-{outage}-{suffix}"
    if REPEATS > 1:
        name += f"-r{repeat + 1}"
    dump_artifact(artifacts_dir, name, result)
    cleanup = result.get("cleanup", {})
    failed = [
        step
        for step in ("before", "node_at_start", "after_return")
        if cleanup.get(step) is not None and not cleanup[step].get("ok", False)
    ]
    if failed:
        pytest.fail(
            "очистка стенда после ячейки не прошла: "
            f"{', '.join(failed)}; cleanup={cleanup}"
        )
