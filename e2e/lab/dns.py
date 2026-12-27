"""CoreDNS, NodeLocal DNSCache и фоновая проба — то, чем меряется DNS-окно.

DNS-матрица меряет не вариант, а платформу: сколько длится окно, когда имена
не резолвятся. Поэтому управление аддонами и проба живут здесь, а не в
адаптерах: адаптер знает про Sentinel своего варианта, но не про CoreDNS.
Ничего специфичного для варианта в этом модуле нет — проба принимает функцию,
которая умеет спросить под.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import shlex
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from .cluster import Kube
from .models import LabError, Pod

KUBE_SYSTEM = "kube-system"
COREDNS_SELECTOR = "k8s-app=kube-dns"
NODELOCAL_SELECTOR = "k8s-app=node-local-dns"
# Аддон Managed K8s, который сам считает реплики CoreDNS по числу узлов:
# без его остановки `scale --replicas=0` откатывается за несколько секунд.
AUTOSCALER_DEPLOYMENT = "kube-dns-autoscaler"
# Адрес из официального манифеста NodeLocal DNSCache: link-local, его слушает
# под на каждом узле, а не сервис kube-dns.
NODELOCAL_DNS_IP = "169.254.20.10"
NODELOCAL_MANIFEST_ENV = "E2E_NODELOCALDNS_MANIFEST"
NODELOCAL_METRICS_PORT = 9253
COREDNS_METRICS_PORT = 9153


@dataclass(frozen=True)
class CoreDnsState:
    """Сколько реплик CoreDNS реально работает и в каких зонах они стоят."""

    replicas: int
    zones: tuple[str, ...]

    def matches(self, replicas: int, zones: Sequence[str] | None = None) -> bool:
        if self.replicas != replicas:
            return False
        return zones is None or set(self.zones) == set(zones)


def _cache_metrics_by_pod(
    kube: Kube, pods: Sequence[Pod], port: int
) -> dict[str, dict[str, float]]:
    """Снять cache-метрики CoreDNS-плагина с подов через proxy API-сервера.

    Порт у NodeLocal DNSCache (9253) и CoreDNS (9153) свой, но формат
    `/metrics` одинаковый. Разбиение по подам нужно, чтобы при пересоздании
    пода сброс счётчика не искажал разницу за ячейку.
    """

    result: dict[str, dict[str, float]] = {}
    for pod in pods:
        try:
            text = kube.pod_metrics(pod.name, port, namespace=KUBE_SYSTEM)
        except (LabError, AttributeError):
            continue
        values: dict[str, float] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            metric_part, _, raw_value = line.rpartition(" ")
            metric = metric_part.split("{", 1)[0]
            if "cache_" not in metric:
                continue
            try:
                value = float(raw_value)
            except ValueError:
                continue
            values[metric] = values.get(metric, 0.0) + value
        result[pod.name] = values
    return result


class CoreDns:
    """Реплики CoreDNS в `kube-system`: масштаб, раскладка, кратковременный отказ."""

    def __init__(self, kube: Kube, *, deployment: str = "coredns") -> None:
        self.kube = kube
        self.deployment = deployment

    def pods(self):
        return self.kube.get_pods(COREDNS_SELECTOR, namespace=KUBE_SYSTEM)

    def state(self) -> CoreDnsState:
        zones = self.kube.node_zones()
        pods = self.pods()
        return CoreDnsState(
            replicas=len(pods),
            zones=tuple(sorted({zones[pod.node] for pod in pods if pod.node in zones})),
        )

    def replicas(self) -> int:
        """Заданное число реплик из `spec`, а не фактическое: для возврата scale."""

        deployment = self.kube.get_object("deployment", self.deployment, namespace=KUBE_SYSTEM)
        return int(deployment.get("spec", {}).get("replicas", 0))

    def metrics_by_pod(self) -> dict[str, dict[str, float]]:
        """Кэш-метрики CoreDNS по подам (порт 9153)."""

        return _cache_metrics_by_pod(self.kube, self.pods(), COREDNS_METRICS_PORT)

    def set_replicas(self, replicas: int) -> None:
        self.kube.run(
            self.kube.base(KUBE_SYSTEM)
            + ["scale", "deployment", self.deployment, f"--replicas={replicas}"]
        )

    def autoscaler_replicas(self) -> int | None:
        """Реплики `kube-dns-autoscaler` или None, если аддона нет.

        Не на каждом кластере есть автоскейлер DNS: у обычного kubeadm его
        нет, у Managed K8s есть. Отсутствие — не ошибка, тогда реплики
        CoreDNS никто не откатывает.
        """

        try:
            deployment = self.kube.get_object(
                "deployment", AUTOSCALER_DEPLOYMENT, namespace=KUBE_SYSTEM
            )
        except LabError:
            return None
        return int(deployment.get("spec", {}).get("replicas", 0))

    def set_autoscaler_replicas(self, replicas: int) -> None:
        self.kube.run(
            self.kube.base(KUBE_SYSTEM)
            + ["scale", "deployment", AUTOSCALER_DEPLOYMENT, f"--replicas={replicas}"]
        )

    def wait_autoscaler_stopped(self, *, timeout_s: float = 60) -> None:
        """Дождаться, пока под автоскейлера погаснет: иначе он вернёт реплики."""

        deadline = time.monotonic() + timeout_s
        while True:
            deployment = self.kube.get_object(
                "deployment", AUTOSCALER_DEPLOYMENT, namespace=KUBE_SYSTEM
            )
            available = int((deployment.get("status") or {}).get("availableReplicas", 0))
            if available == 0:
                return
            if time.monotonic() > deadline:
                raise LabError(
                    f"{AUTOSCALER_DEPLOYMENT} не остановился за {timeout_s:.0f} с: "
                    f"доступно {available} реплик"
                )
            time.sleep(1)

    def wait_replicas(self, replicas: int, *, timeout_s: float = 120) -> CoreDnsState:
        deadline = time.monotonic() + timeout_s
        while True:
            state = self.state()
            pods = self.pods() if replicas else []
            # Для ненулевого числа реплик ждём не просто появления подов, а
            # их Ready: иначе `zone` может остановить узел с ещё не готовой
            # репликой CoreDNS, которой нет в Endpoints `kube-dns`, и отказ
            # DNS не воспроизведётся (окно 0,0 с).
            ready = len(pods) == replicas and all(pod.ready for pod in pods)
            if state.replicas == replicas and (replicas == 0 or ready):
                return state
            if time.monotonic() > deadline:
                raise LabError(
                    f"CoreDNS не вышел на {replicas} реплик за {timeout_s:.0f} с: "
                    f"фактически {state.replicas}, готово {sum(p.ready for p in pods)}, "
                    f"зоны {state.zones}"
                )
            time.sleep(1)

    @contextmanager
    def outage(
        self,
        *,
        seconds: float,
        timeout_s: float = 120,
        on_started: Callable[[], None] | None = None,
    ) -> Iterator[None]:
        """Погасить все поды CoreDNS на `seconds`, не трогая узлы и данные.

        `kube-dns-autoscaler` пересчитывает реплики CoreDNS по числу узлов и
        возвращает их через несколько секунд после `scale 0`: без остановки
        автоскейлера CoreDNS вместо нуля реплик остаётся на двух. Поэтому
        автоскейлер тоже гасится, а возвращается последним — после того как
        CoreDNS поднялся на исходное число.

        Исходное число реплик возвращается в `finally`, даже если проба упала.
        Если managed-контрол вернёт реплики раньше срока, окно окажется короче
        заданного — фактическое состояние после опыта пишется в отчёт.
        """

        original = self.replicas()
        if original == 0:
            raise LabError("у CoreDNS ноль реплик до опыта: масштаб сломан раньше сценария")
        autoscaler = self.autoscaler_replicas()
        if autoscaler:
            self.set_autoscaler_replicas(0)
            self.wait_autoscaler_stopped()
        self.set_replicas(0)
        try:
            if on_started is not None:
                on_started()
            self.wait_replicas(0, timeout_s=timeout_s)
            time.sleep(seconds)
            yield
        finally:
            self.set_replicas(original)
            self.wait_replicas(original, timeout_s=timeout_s)
            if autoscaler:
                self.set_autoscaler_replicas(autoscaler)


class NodeLocalDns:
    """NodeLocal DNSCache: включение и выключение официальным манифестом.

    Манифест не скачивается из сети: apply из интернета сделал бы результат
    зависимым от доступности GitHub, а версию аддона — от дня прогона. Путь к
    локальной копии `nodelocaldns.yaml` задаёт `E2E_NODELOCALDNS_MANIFEST`.
    """

    def __init__(self, kube: Kube) -> None:
        self.kube = kube

    def pods(self):
        return self.kube.get_pods(NODELOCAL_SELECTOR, namespace=KUBE_SYSTEM)

    def installed(self) -> bool:
        return bool(self.pods())

    def wait_ready(self, *, timeout_s: float = 180) -> None:
        self.kube.wait_pods_ready(
            NODELOCAL_SELECTOR, timeout_s=timeout_s, namespace=KUBE_SYSTEM
        )

    def corefile_ttl(self) -> dict[str, int | None]:
        """TTL кэша из Corefile NodeLocal DNSCache (success и denial)."""

        try:
            configmap = self.kube.get_object("configmap", "node-local-dns", namespace=KUBE_SYSTEM)
        except LabError:
            return {"ttl_s": None, "denial_ttl_s": None}
        corefile = str((configmap.get("data") or {}).get("Corefile", ""))
        success = re.search(r"^\s*success\s+\d+\s+(\d+)", corefile, re.MULTILINE)
        denial = re.search(r"^\s*denial\s+\d+\s+(\d+)", corefile, re.MULTILINE)
        plain = re.search(r"^\s*cache\s+(\d+)", corefile, re.MULTILINE)
        return {
            "ttl_s": int(success.group(1))
            if success
            else (int(plain.group(1)) if plain else None),
            "denial_ttl_s": int(denial.group(1)) if denial else None,
        }

    def metrics_by_pod(self) -> dict[str, dict[str, float]]:
        """Кэш-метрики NodeLocal DNSCache по подам (порт 9253)."""

        return _cache_metrics_by_pod(self.kube, self.pods(), NODELOCAL_METRICS_PORT)

    def metrics(self) -> dict[str, float]:
        """Сумма кэш-метрик по всем подам NodeLocal DNSCache."""

        totals: dict[str, float] = {}
        for values in self.metrics_by_pod().values():
            for metric, value in values.items():
                totals[metric] = totals.get(metric, 0.0) + value
        return totals

    def manifest_path(self) -> Path:
        raw = os.environ.get(NODELOCAL_MANIFEST_ENV, "").strip()
        if not raw:
            raise LabError(
                f"для ячейки с NodeLocal DNSCache нужен {NODELOCAL_MANIFEST_ENV} "
                f"с локальной копией nodelocaldns.yaml"
            )
        path = Path(raw)
        if not path.is_file():
            raise LabError(f"{NODELOCAL_MANIFEST_ENV}={raw}: файла нет")
        return path

    def _cluster_domain(self) -> str:
        return cluster_domain(self.kube)

    def _render(self, path: Path) -> str:
        service = self.kube.get_object("service", "kube-dns", namespace=KUBE_SYSTEM)
        cluster_ip = service.get("spec", {}).get("clusterIP", "")
        if not cluster_ip:
            raise LabError("у сервиса kube-dns нет clusterIP: подставлять в манифест нечего")
        text = path.read_text(encoding="utf-8")
        # Managed K8s удаляет DaemonSet NodeLocal DNSCache с метками
        # `addonmanager.kubernetes.io/mode: Reconcile` или
        # `kubernetes.io/cluster-service: "true"`: поды успевают подняться и
        # через 10–20 с гасятся. NodeLocal в стенде ставится вручную, поэтому
        # обе метки убираем.
        text = re.sub(
            r"^[ \t]*(?:addonmanager\.kubernetes\.io/mode|kubernetes\.io/cluster-service):"
            r"[^\n]*(?:\n|$)",
            "",
            text,
            flags=re.MULTILINE,
        )
        return (
            text.replace("__PILLAR__LOCAL__DNS__", NODELOCAL_DNS_IP)
            .replace("__PILLAR__DNS__SERVER__", cluster_ip)
            .replace("__PILLAR__DNS__DOMAIN__", self._cluster_domain())
        )

    def set_enabled(self, enabled: bool) -> None:
        """Привести аддон к нужному состоянию; повторный вызов ничего не делает."""

        if enabled == self.installed():
            return
        rendered = self._render(self.manifest_path())
        kube_system = self.kube.with_namespace(KUBE_SYSTEM)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".yaml", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(rendered)
            temp = Path(handle.name)
        try:
            if enabled:
                # Манифест создаёт объекты в kube-system, а Kube варианта
                # привязан к namespace стенда: `kubectl -n redis-valkey-lab
                # apply` отвергает объекты с чужим namespace.
                kube_system.apply(str(temp))
                kube_system.wait_pods_ready(NODELOCAL_SELECTOR, timeout_s=180)
            else:
                kube_system.delete_file(str(temp))
                self._wait_absent()
        finally:
            temp.unlink(missing_ok=True)

    def _wait_absent(self, *, timeout_s: float = 120) -> None:
        deadline = time.monotonic() + timeout_s
        while self.installed():
            if time.monotonic() > deadline:
                raise LabError(f"поды NodeLocal DNSCache не удалились за {timeout_s:.0f} с")
            time.sleep(1)


def cluster_domain(kube: Kube) -> str:
    """Домен кластера из Corefile CoreDNS; по умолчанию cluster.local.

    `__PILLAR__CLUSTER__DNS__` и `__PILLAR__UPSTREAM__SERVERS__` подставляет
    сам node-cache при старте, а `__PILLAR__DNS__DOMAIN__` — нет: с
    необработанным плейсхолдером Corefile невалиден и под не поднимается.
    """

    try:
        configmap = kube.get_object("configmap", "coredns", namespace=KUBE_SYSTEM)
    except LabError:
        return "cluster.local"
    corefile = str((configmap.get("data") or {}).get("Corefile", ""))
    match = re.search(r"^\s*kubernetes\s+([^\s{]+)", corefile, re.MULTILINE)
    return match.group(1) if match else "cluster.local"


def resolv_conf_nameservers(text: str) -> tuple[str, ...]:
    """Nameserver-ы из `/etc/resolv.conf` в порядке файла."""

    result: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            result.append(parts[1])
    return tuple(result)


def resolv_conf_options(text: str) -> dict[str, str | None]:
    """Опции резолвера из строк `options ...` (последняя по имени побеждает)."""

    result: dict[str, str | None] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "options":
            for option in parts[1:]:
                key, sep, value = option.partition(":")
                result[key] = value if sep else None
    return result


@dataclass(frozen=True)
class WorkloadDnsConfig:
    """Сохранённые dnsPolicy, dnsConfig и стратегия StatefulSet до правки."""

    name: str
    namespace: str
    dns_config: dict | None
    dns_policy: str | None
    update_strategy: str

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "namespace": self.namespace,
            "dns_config": self.dns_config,
            "dns_policy": self.dns_policy,
            "update_strategy": self.update_strategy,
        }


class PodDnsConfig:
    """Принудительный nameserver NodeLocal DNSCache в `dnsConfig` подов варианта.

    В Cilium с `kube-proxy-replacement: strict` сервис `kube-dns` DNAT-ится
    BPF-картой прямо в поды CoreDNS, поэтому NodeLocal DNSCache на адресе
    `169.254.20.10` в обычном тракте подов не участвует. Чтобы проверить
    именно его, подам варианта на время ячейки задаётся `dnsPolicy: None` и
    `dnsConfig.nameservers: [169.254.20.10]`: при `ClusterFirst` kubelet
    добавляет nameservers из dnsConfig в конец списка после `kube-dns`, и
    запросы всё равно уходят в CoreDNS. Поисковые домены кластера и `options`
    сохраняются, исходный шаблон возвращается в `finally`.

    Шаблон StatefulSet меняется с временным `updateStrategy: OnDelete`:
    иначе контроллер начнёт собственный rolling update, и сценарий потеряет
    контроль над порядком перезапуска подов Sentinel.
    """

    def __init__(
        self,
        kube: Kube,
        *,
        namespace: str,
        selector: str,
        cluster: str = "cluster.local",
    ) -> None:
        self.kube = kube
        self.namespace = namespace
        self.selector = selector
        self.cluster = cluster

    @staticmethod
    def _matches(selector: str, labels: Mapping[str, str]) -> bool:
        for part in selector.split(","):
            raw = part.strip()
            if not raw:
                continue
            if "=" not in raw:
                return False
            key, value = raw.split("=", 1)
            if str(labels.get(key.strip(), "")) != value.strip():
                return False
        return True

    def capture(self) -> list[WorkloadDnsConfig]:
        """Запомнить dnsConfig и стратегию подходящих StatefulSet."""

        result: list[WorkloadDnsConfig] = []
        for item in self.kube.list_objects("statefulset", namespace=self.namespace):
            metadata = item.get("metadata") or {}
            spec = item.get("spec") or {}
            template = (spec.get("template") or {}).get("metadata") or {}
            labels = template.get("labels") or {}
            if not self._matches(self.selector, labels):
                continue
            name = str(metadata.get("name") or "")
            if not name:
                continue
            pod_spec = (spec.get("template") or {}).get("spec") or {}
            dns_config = pod_spec.get("dnsConfig")
            dns_policy = pod_spec.get("dnsPolicy")
            strategy = (spec.get("updateStrategy") or {}).get("type") or "RollingUpdate"
            result.append(
                WorkloadDnsConfig(
                    name=name,
                    namespace=str(metadata.get("namespace") or self.namespace),
                    dns_config=copy.deepcopy(dns_config) if isinstance(dns_config, dict) else None,
                    dns_policy=str(dns_policy) if dns_policy else None,
                    update_strategy=str(strategy),
                )
            )
        if not result:
            raise LabError(
                f"в namespace {self.namespace} нет StatefulSet с метками "
                f"{self.selector!r}: нечем задать dnsConfig"
            )
        return result

    def _current(
        self, backup: WorkloadDnsConfig
    ) -> tuple[dict | None, str | None, str]:
        item = self.kube.get_object("statefulset", backup.name, namespace=backup.namespace)
        spec = item.get("spec") or {}
        pod_spec = (spec.get("template") or {}).get("spec") or {}
        dns_config = pod_spec.get("dnsConfig")
        dns_policy = pod_spec.get("dnsPolicy")
        strategy = (spec.get("updateStrategy") or {}).get("type") or "RollingUpdate"
        return (
            dns_config if isinstance(dns_config, dict) else None,
            str(dns_policy) if dns_policy else None,
            str(strategy),
        )

    def _patch(self, name: str, payload: Mapping) -> None:
        self.kube.run(
            self.kube.base(self.namespace)
            + [
                "patch",
                "statefulset",
                name,
                "--type=merge",
                "-p",
                json.dumps(payload, ensure_ascii=False),
            ]
        )

    def force(self, backups: Sequence[WorkloadDnsConfig]) -> bool:
        """Включить `dnsPolicy: None` и `nameservers: [169.254.20.10]`.

        `options` из исходного dnsConfig сохраняются, поисковые домены
        кластера добавляются к исходным `searches`: без них короткие имена
        сервисов в поде больше не разрешатся.
        """

        changed = False
        default_searches = [
            f"{self.namespace}.svc.{self.cluster}",
            f"svc.{self.cluster}",
            self.cluster,
        ]
        for backup in backups:
            original = copy.deepcopy(backup.dns_config) if backup.dns_config else {}
            desired = dict(original)
            searches: list[str] = []
            for item in (*default_searches, *(original.get("searches") or [])):
                if item not in searches:
                    searches.append(item)
            desired["nameservers"] = [NODELOCAL_DNS_IP]
            desired["searches"] = searches
            current_dns, current_policy, current_strategy = self._current(backup)
            if current_dns == desired and current_policy == "None":
                continue
            payload: dict = {
                "spec": {
                    "template": {
                        "spec": {
                            "dnsPolicy": "None",
                            "dnsConfig": desired,
                        }
                    },
                }
            }
            if current_strategy != "OnDelete":
                payload["spec"]["updateStrategy"] = {"type": "OnDelete"}
            self._patch(backup.name, payload)
            changed = True
        return changed

    def restore(self, backups: Sequence[WorkloadDnsConfig]) -> bool:
        """Вернуть dnsPolicy и dnsConfig шаблона к сохранённому состоянию."""

        changed = False
        for backup in backups:
            current_dns, current_policy, current_strategy = self._current(backup)
            if current_dns == backup.dns_config and current_policy == backup.dns_policy:
                continue
            # null в merge-patch удаляет поле: так возвращается и исходное
            # отсутствие dnsPolicy/dnsConfig и полей nameservers/searches,
            # которые force добавил в существующий dnsConfig.
            if backup.dns_config is None:
                restore_dns: dict | None = None
            else:
                restore_dns = copy.deepcopy(backup.dns_config)
                restore_dns.setdefault("nameservers", None)
                restore_dns.setdefault("searches", None)
            desired_spec: dict = {
                "dnsConfig": restore_dns,
                "dnsPolicy": backup.dns_policy,
            }
            payload: dict = {
                "spec": {
                    "template": {
                        "spec": desired_spec,
                    },
                }
            }
            if current_strategy != "OnDelete":
                payload["spec"]["updateStrategy"] = {"type": "OnDelete"}
            self._patch(backup.name, payload)
            changed = True
        return changed

    def restore_update_strategy(self, backups: Sequence[WorkloadDnsConfig]) -> None:
        """Вернуть прежнюю стратегию обновления StatefulSet."""

        for backup in backups:
            _, _, current_strategy = self._current(backup)
            if current_strategy == backup.update_strategy:
                continue
            self._patch(
                backup.name,
                {"spec": {"updateStrategy": {"type": backup.update_strategy}}},
            )


def select_stop_node(
    kube: Kube,
    coredns: CoreDns,
    *,
    node: str | None = None,
    zone: str | None = None,
) -> str:
    """Выбрать узел с репликой CoreDNS для остановки.

    Явный узел (`node`) или зона (`zone`) фиксируют пару ячеек plain/nodelocal
    на одних и тех же условиях: иначе первая реплика в списке меняется после
    пересоздания пода и пары сравнивают разные зоны.
    """

    zones = kube.node_zones()
    pods = coredns.pods()
    with_coredns = sorted({pod.node for pod in pods if pod.node in zones})
    if node:
        if node not in zones:
            raise LabError(f"узел {node!r} не найден в кластере; узлы: {sorted(zones)}")
        if zone and zones[node] != zone:
            raise LabError(
                f"узел {node!r} в зоне {zones[node]!r}, а запрошена зона {zone!r}"
            )
        return node
    if zone:
        known_zones = sorted(set(zones.values()))
        if zone not in known_zones:
            raise LabError(f"зона {zone!r} не найдена в кластере; зоны: {known_zones}")
        zone_nodes = sorted(name for name, value in zones.items() if value == zone)
        # Если реплика CoreDNS уже стоит в этой зоне, останавливаем её узел:
        # так не нужно угадывать, куда планировщик поставит перенесённую
        # реплику, и пара/повторы не падают из-за выбора соседнего узла.
        # Если реплики в зоне нет, берём минимальное имя и переносим её туда.
        in_zone_with_coredns = sorted(set(zone_nodes) & set(with_coredns))
        return (in_zone_with_coredns or zone_nodes)[0]
    if not with_coredns:
        raise LabError("не нашёл под CoreDNS с узлом: останавливать нечего")
    return with_coredns[0]


@dataclass(frozen=True)
class EndpointSample:
    """Снимок адресов Endpoints `kube-dns`: готовые и неготовые IP."""

    at: float
    addresses: tuple[str, ...] = ()
    not_ready_addresses: tuple[str, ...] = ()

    @property
    def ips(self) -> tuple[str, ...]:
        """Готовые адреса `subsets[].addresses` (прежнее имя поля)."""

        return self.addresses


class EndpointsWatch:
    """Фоновая запись Endpoints `kube-dns`: когда мёртвый адрес убрали.

    В ячейке `zone` окно DNS во многом определяется тем, как долго мёртвая
    реплика CoreDNS остаётся в Endpoints сервиса `kube-dns`. Снимки пишутся в
    фоне, чтобы не тормозить пробу и точно зафиксировать удаление адреса.
    `subsets[].addresses` и `subsets[].notReadyAddresses` записываются
    раздельно: endpoint-контроллер может сначала перевести под в notReady, а
    потом уже удалить адрес совсем.
    """

    def __init__(
        self,
        kube: Kube,
        *,
        name: str = "kube-dns",
        namespace: str = KUBE_SYSTEM,
        interval_s: float = 0.5,
    ) -> None:
        self.kube = kube
        self.name = name
        self.namespace = namespace
        self.interval_s = interval_s
        self.samples: list[EndpointSample] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="endpoints-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            at = time.monotonic()
            try:
                snapshot = self._read()
            except Exception:  # noqa: BLE001 — во время отказа API может не ответить
                snapshot = None
            if snapshot is not None:
                addresses, not_ready = snapshot
                with self._lock:
                    self.samples.append(
                        EndpointSample(
                            at=at,
                            addresses=addresses,
                            not_ready_addresses=not_ready,
                        )
                    )
            self._stop.wait(self.interval_s)

    def _read(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        item = self.kube.get_object("endpoints", self.name, namespace=self.namespace)
        ready: set[str] = set()
        not_ready: set[str] = set()
        for subset in item.get("subsets") or []:
            for address in subset.get("addresses") or []:
                ip = address.get("ip")
                if ip:
                    ready.add(str(ip))
            for address in subset.get("notReadyAddresses") or []:
                ip = address.get("ip")
                if ip:
                    not_ready.add(str(ip))
        return tuple(sorted(ready)), tuple(sorted(not_ready))

    def removal_after(
        self,
        since: float,
        targets: Sequence[str],
        *,
        field: str = "addresses",
    ) -> float | None:
        """Через сколько после `since` ни одного адреса из `targets` нет в поле.

        `field` — `addresses` или `notReadyAddresses`. Для `notReadyAddresses`
        адрес сначала должен там появиться, а потом исчезнуть: если endpoint
        туда не переводился, время удаления неизвестно (None), а не «почти
        сразу после since».
        """

        if field not in {"addresses", "notReadyAddresses"}:
            raise ValueError(f"неизвестное поле Endpoints: {field!r}")
        wanted = set(targets)
        if not wanted:
            return None
        with self._lock:
            samples = list(self.samples)
        seen = field != "notReadyAddresses"
        for sample in samples:
            if sample.at < since:
                continue
            values = (
                sample.not_ready_addresses
                if field == "notReadyAddresses"
                else sample.addresses
            )
            if wanted & set(values):
                if field == "notReadyAddresses":
                    seen = True
                continue
            if seen:
                return round(sample.at - since, 1)
        return None

    def not_ready_seen(self, targets: Sequence[str]) -> bool:
        wanted = set(targets)
        with self._lock:
            return any(wanted & set(sample.not_ready_addresses) for sample in self.samples)


DIRECT_DNS_NAME = "kubernetes.default.svc.cluster.local"
DIRECT_DNS_TIMEOUT_S = 0.5
DIRECT_DNS_INTERVAL_S = 0.2


@dataclass(frozen=True)
class DirectDnsTarget:
    """Под CoreDNS, который опрашивается напрямую по подовому IP."""

    pod: str
    ip: str
    node: str = ""
    zone: str = ""


@dataclass(frozen=True)
class DirectDnsSample:
    """Один прямой DNS-запрос к поду CoreDNS мимо сервиса `kube-dns`."""

    at: float
    finished_at: float
    ip: str
    ok: bool
    status: str
    latency_s: float
    error: str | None = None


def dns_query_packet(
    name: str = DIRECT_DNS_NAME,
    *,
    qtype: int = 1,
    qid: int = 0x4C41,
) -> bytes:
    """Собрать DNS-запрос A/IN без внешних утилит: он шлётся через /dev/udp."""

    header = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    labels = name.rstrip(".").split(".")
    qname = b"".join(bytes([len(label)]) + label.encode("ascii") for label in labels)
    return header + qname + b"\x00" + struct.pack("!HH", qtype, 1)


def direct_probe_script(
    ips: Sequence[str],
    *,
    timeout_s: float = DIRECT_DNS_TIMEOUT_S,
    interval_s: float = DIRECT_DNS_INTERVAL_S,
    max_duration_s: float = 1800.0,
    name: str = DIRECT_DNS_NAME,
) -> str:
    """Bash-скрипт прямого опроса подов CoreDNS по IP с порта 53.

    Запускается один раз через `kubectl exec -i` и пишет строку на каждый
    запрос: `ip status latency_ms error`. `/dev/udp` и `read -t` — встроенные
    средства bash, поэтому в образе пода не нужны `dig`/`nslookup`. Таймаут
    запроса и пауза между ними задаются в секундах; `stop` на stdin
    останавливает цикл.
    """

    checked: list[str] = []
    for value in ips:
        ipaddress.ip_address(value)
        checked.append(value)
    if not checked:
        raise LabError("прямой DNS-опрос без IP подов CoreDNS")
    packet = "".join(f"\\x{byte:02x}" for byte in dns_query_packet(name))
    ip_list = " ".join(shlex.quote(value) for value in checked)
    max_seconds = max(1, int(max_duration_s))
    poll_s = min(0.05, interval_s)
    sleep_s = round(max(0.0, interval_s - poll_s), 3)
    return "\n".join(
        [
            "set -u",
            f"Q='{packet}'",
            f"END=$(( $(date +%s) + {max_seconds} ))",
            'while [ "$(date +%s)" -le "$END" ]; do',
            "  stop_line=",
            f"  IFS= read -r -t {poll_s} stop_line",
            "  stop_rc=$?",
            '  if [ "$stop_rc" -eq 0 ] && [ "$stop_line" = stop ]; then break; fi',
            '  if [ "$stop_rc" -ne 0 ] && [ "$stop_rc" -le 128 ]; then break; fi',
            f"  for ip in {ip_list}; do",
            '    t0=$(date +%s%N)',
            '    if exec 3<>"/dev/udp/$ip/53"; then',
            '      if printf "$Q" >&3; then',
            f'        IFS= read -r -n 1 -t {timeout_s} _ <&3',
            "        rc=$?",
            '        if [ "$rc" -eq 0 ]; then',
            "          status=ok; err=",
            '        elif [ "$rc" -gt 128 ]; then',
            "          status=timeout; err=timeout",
            "        else",
            '          status=error; err="read_rc=$rc"',
            "        fi",
            "      else",
            "        status=error; err=write_failed",
            "      fi",
            "      { exec 3<&-; } 2>/dev/null || true",
            "      { exec 3>&-; } 2>/dev/null || true",
            "    else",
            "      status=error; err=open_failed",
            "    fi",
            "    t1=$(date +%s%N)",
            '    lat_ms=$(( (t1 - t0) / 1000000 ))',
            '    echo "$ip $status $lat_ms $err"',
            "  done",
            f"  sleep {sleep_s}",
            "done",
        ]
    )


def parse_direct_probe_line(line: str) -> tuple[str, str, int, str | None] | None:
    """Разобрать строку скрипта прямого опроса; чужие строки вернуть как None."""

    parts = line.strip().split(" ", 3)
    if len(parts) < 3:
        return None
    ip, status, raw_ms = parts[0], parts[1], parts[2]
    if status not in {"ok", "timeout", "error"}:
        return None
    try:
        ipaddress.ip_address(ip)
        latency_ms = int(raw_ms)
    except ValueError:
        return None
    error = parts[3].strip() if len(parts) > 3 and parts[3].strip() else None
    if status != "ok" and error is None:
        error = status
    return ip, status, latency_ms, error


def direct_probe_argv(
    kube: Kube,
    pod: str,
    container: str | None,
    script: str,
) -> list[str]:
    args = list(kube.base()) + ["exec", "-i", pod]
    if container:
        args += ["-c", container]
    args += ["--", "bash", "-c", script]
    return args


class DirectDnsWatch:
    """Фоновая прямая проверка неотвечающего пода CoreDNS по его IP.

    Поток `kubectl exec -i` держит один bash-цикл в поде на другом узле:
    запросы к порту 53 подового IP идут каждые `interval_s` с таймаутом
    `timeout_s`, каждая строка ответа сразу разбирается на стороне теста.
    Так интервал не зависит от задержки отдельного `kubectl exec`.
    """

    def __init__(
        self,
        kube: Kube,
        *,
        pod: str,
        container: str | None,
        targets: Sequence[DirectDnsTarget],
        timeout_s: float = DIRECT_DNS_TIMEOUT_S,
        interval_s: float = DIRECT_DNS_INTERVAL_S,
        max_duration_s: float = 1800.0,
        query_name: str = DIRECT_DNS_NAME,
    ) -> None:
        self.kube = kube
        self.pod = pod
        self.container = container
        self.targets = list(targets)
        self.timeout_s = timeout_s
        self.interval_s = interval_s
        self.max_duration_s = max_duration_s
        self.query_name = query_name
        self.samples: list[DirectDnsSample] = []
        self.raw_lines: list[str] = []
        self._lock = threading.Lock()
        self._first = threading.Event()
        self._stop = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None

    def script(self) -> str:
        return direct_probe_script(
            [target.ip for target in self.targets],
            timeout_s=self.timeout_s,
            interval_s=self.interval_s,
            max_duration_s=self.max_duration_s,
            name=self.query_name,
        )

    def start(self) -> None:
        script = self.script()
        argv = direct_probe_argv(self.kube, self.pod, self.container, script)
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self._thread = threading.Thread(target=self._read_loop, name="direct-dns-watch", daemon=True)
        self._thread.start()
        if not self._first.wait(timeout=20):
            error = "; ".join(self.raw_lines[-5:])
            self.stop()
            raise LabError(f"прямой DNS-опрос не дал первого отсчёта: {error or 'нет вывода'}")
        if self._proc.poll() is not None and not self.samples:
            error = "; ".join(self.raw_lines[-5:])
            raise LabError(f"прямой DNS-опрос завершился без ответа: {error or 'нет вывода'}")

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for raw in proc.stdout:
            if self._stop.is_set() and not raw.strip():
                break
            now = time.monotonic()
            parsed = parse_direct_probe_line(raw)
            if parsed is None:
                text = raw.strip()
                if text:
                    with self._lock:
                        self.raw_lines.append(text)
                continue
            ip, status, latency_ms, error = parsed
            latency_s = round(latency_ms / 1000.0, 3)
            sample = DirectDnsSample(
                at=now - latency_s,
                finished_at=now,
                ip=ip,
                ok=status == "ok",
                status=status,
                latency_s=latency_s,
                error=error,
            )
            with self._lock:
                self.samples.append(sample)
            self._first.set()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                if proc.stdin is not None:
                    try:
                        proc.stdin.write("stop\n")
                        proc.stdin.flush()
                    finally:
                        proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        if self._thread is not None:
            self._thread.join(timeout=5)

    def snapshot(self) -> list[DirectDnsSample]:
        with self._lock:
            return list(self.samples)


def last_answer_and_first_timeout(
    samples: Sequence[DirectDnsSample],
    *,
    since: float,
    until: float | None = None,
) -> tuple[DirectDnsSample | None, DirectDnsSample | None]:
    """Последний успешный прямой ответ и первый таймаут после него.

    Учитываются отсчёты от `since` (или немного раньше, чтобы найти последний
    ответ до отказа) и не позже `until`: возврат узла после ячейки не должен
    превращать восстановившийся ответ в «последний успешный».
    """

    cutoff = [
        sample
        for sample in samples
        if until is None or sample.finished_at <= until
    ]
    last_ok_index: int | None = None
    for index, sample in enumerate(cutoff):
        if sample.ok:
            last_ok_index = index
    if last_ok_index is None:
        return None, None
    last_ok = cutoff[last_ok_index]
    first_timeout = next(
        (
            sample
            for sample in samples
            if sample.finished_at > last_ok.finished_at
            and sample.finished_at >= since
            and not sample.ok
            and (until is None or sample.finished_at <= until)
        ),
        None,
    )
    return last_ok, first_timeout


@dataclass(frozen=True)
class NodeSample:
    """Снимок условия Ready узла и его taint-ов."""

    at: float
    ready_status: str
    ready_reason: str | None
    taints: tuple[str, ...]
    unschedulable: bool


class NodeWatch:
    """Фоновая запись перехода узла в NotReady/unreachable."""

    def __init__(self, kube: Kube, node: str, *, interval_s: float = 1.0) -> None:
        self.kube = kube
        self.node = node
        self.interval_s = interval_s
        self.samples: list[NodeSample] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="node-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            at = time.monotonic()
            try:
                sample = self._read(at)
            except Exception:  # noqa: BLE001 — API может быть занят во время отказа
                sample = None
            if sample is not None:
                with self._lock:
                    self.samples.append(sample)
            self._stop.wait(self.interval_s)

    def _read(self, at: float) -> NodeSample:
        item = self.kube.get_object("node", self.node)
        conditions = item.get("status", {}).get("conditions") or []
        ready = next((c for c in conditions if c.get("type") == "Ready"), {})
        taints = tuple(
            sorted(
                str(taint["key"])
                for taint in (item.get("spec", {}).get("taints") or [])
                if taint.get("key")
            )
        )
        return NodeSample(
            at=at,
            ready_status=str(ready.get("status", "")),
            ready_reason=ready.get("reason"),
            taints=taints,
            unschedulable=bool(item.get("spec", {}).get("unschedulable", False)),
        )

    def transitions(self) -> list[NodeSample]:
        with self._lock:
            samples = list(self.samples)
        result: list[NodeSample] = []
        previous: tuple[str, str | None, tuple[str, ...], bool] | None = None
        for sample in samples:
            key = (
                sample.ready_status,
                sample.ready_reason,
                sample.taints,
                sample.unschedulable,
            )
            if key != previous:
                result.append(sample)
                previous = key
        return result


@dataclass(frozen=True)
class ProbeStage:
    """Один шаг пробы: команда, её результат, ответ и ошибка."""

    at: float
    stage: str
    command: str
    ok: bool
    latency_s: float
    answer: str | None = None
    error: str | None = None


class ProbeCall(str):
    """Строковый результат `_ask` с трассировкой этапов для issue #168."""

    stages: tuple[ProbeStage, ...]

    def __new__(cls, value: str, stages: Sequence[ProbeStage] = ()) -> Self:
        instance = super().__new__(cls, value)
        instance.stages = tuple(stages)
        return instance


@dataclass(frozen=True)
class ProbeAttempt:
    """Попытка пробы в одном поде: какие этапы прошли и чем закончилась."""

    at: float
    pod: str
    ok: bool
    latency_s: float
    value: str | None = None
    stages: tuple[ProbeStage, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class ProbeSample:
    """Один вызов пробы: когда, получилось ли, сколько занял и что ответили."""

    at: float
    ok: bool
    latency_s: float
    value: str | None = None
    pod: str | None = None
    node: str | None = None
    zone: str | None = None
    stages: tuple[ProbeStage, ...] = ()
    attempts: tuple[ProbeAttempt, ...] = ()


class CommandProbe:
    """Фоновая проба: каждые `interval_s` спрашивает под, пока не остановят.

    Поды, ушедшие вместе с зоной, из пробы исключаются снаружи: их отказ —
    это отказ варианта, а не DNS. Таймаут одного вызова задаёт вызывающая
    сторона (в `Kube.exec`), здесь он только для текста ошибки.
    """

    def __init__(
        self,
        ask: Callable[[str], str],
        pods: Sequence[str],
        *,
        interval_s: float = 0.2,
        timeout_s: float = 1.0,
        pod_meta: Mapping[str, tuple[str, str]] | None = None,
    ) -> None:
        self.ask = ask
        self.pods = list(pods)
        self.interval_s = interval_s
        self.timeout_s = timeout_s
        self.pod_meta = dict(pod_meta or {})
        self.samples: list[ProbeSample] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="dns-probe", daemon=True)

    def start(self) -> None:
        if not self.pods:
            raise LabError("проба без подов: все поды варианта на отказавшем узле")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self.timeout_s + 5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.samples.append(self._sample_once())
            self._stop.wait(self.interval_s)

    def _sample_once(self) -> ProbeSample:
        started = time.monotonic()
        value: str | None = None
        used_pod: str | None = None
        stages: tuple[ProbeStage, ...] = ()
        errors: list[str] = []
        attempts: list[ProbeAttempt] = []
        for pod in self.pods:
            attempt_started = time.monotonic()
            try:
                result = self.ask(pod)
            except Exception as exc:  # noqa: BLE001 — проба считает любой отказ падением
                value = None
                used_pod = pod
                stages = tuple(getattr(exc, "stages", ()))
                error = f"{pod}: {type(exc).__name__}: {exc}"
                attempts.append(
                    ProbeAttempt(
                        at=attempt_started,
                        pod=pod,
                        ok=False,
                        latency_s=round(time.monotonic() - attempt_started, 3),
                        stages=stages,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
                errors.append(error)
                continue
            value = str(result)
            used_pod = pod
            stages = tuple(getattr(result, "stages", ()))
            attempts.append(
                ProbeAttempt(
                    at=attempt_started,
                    pod=pod,
                    ok=True,
                    latency_s=round(time.monotonic() - attempt_started, 3),
                    value=value,
                    stages=stages,
                )
            )
            errors.clear()
            break
        node, zone = self.pod_meta.get(used_pod or "", ("", ""))
        return ProbeSample(
            at=started,
            ok=value is not None,
            latency_s=round(time.monotonic() - started, 3),
            value=value if value is not None else ("; ".join(errors) or None),
            pod=used_pod,
            node=node or None,
            zone=zone or None,
            stages=stages,
            attempts=tuple(attempts),
        )


class QuorumWatch:
    """Раз в секунду снимает число ответивших Sentinel: минимум за время отказа.

    Отдельный класс, а не подкласс `CommandProbe`: здесь нет выбора пода,
    вопрос один и тот же — сколько Sentinel договорились прямо сейчас.
    """

    def __init__(
        self,
        ask: Callable[[], int | None],
        *,
        interval_s: float = 1.0,
        timeout_s: float = 5.0,
    ) -> None:
        self.ask = ask
        self.interval_s = interval_s
        self.timeout_s = timeout_s
        self.samples: list[ProbeSample] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="quorum-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self.timeout_s + 5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.samples.append(self._sample_once())
            self._stop.wait(self.interval_s)

    def _sample_once(self) -> ProbeSample:
        started = time.monotonic()
        value: int | None = None
        try:
            value = self.ask()
        except Exception:  # noqa: BLE001 — во время отказа health() законно падает
            value = None
        return ProbeSample(
            at=started,
            ok=value is not None,
            latency_s=round(time.monotonic() - started, 3),
            value=None if value is None else str(value),
        )

    def minimum(self) -> int | None:
        values = [int(sample.value) for sample in self.samples if sample.ok and sample.value]
        return min(values) if values else None


def outage_window(samples: Sequence[ProbeSample]) -> float | None:
    """Первое падение → первый успех после него.

    `0.0` — проба не падала ни разу, `None` — падала до конца измерения.
    """

    failed = next((sample for sample in samples if not sample.ok), None)
    if failed is None:
        return 0.0
    for sample in samples:
        if sample.ok and sample.at > failed.at:
            return round(sample.at - failed.at, 1)
    return None


def first_change(samples: Sequence[ProbeSample]) -> float | None:
    """Сколько прошло от первого успешного ответа до первого другого адреса."""

    initial = next((sample.value for sample in samples if sample.ok), None)
    if initial is None:
        return None
    started = next(sample.at for sample in samples if sample.ok)
    for sample in samples:
        if sample.ok and sample.value and sample.value != initial and sample.at > started:
            return round(sample.at - started, 1)
    return None
