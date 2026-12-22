"""NetworkChaos Chaos Mesh: манифесты, статус и уборка эксперимента.

Сетевой разрыв и деградация воспроизводятся в сетевом пространстве имён подов
через Chaos Mesh (`NetworkChaos`). Это не трогает kubelet, API и диск
`yc-network-ssd`: правила ставятся только на выбранные поды варианта и пробы,
а целью служат только остальные поды того же варианта и проб. Поэтому отказ
описывает именно потерю связи между зонами при живых узлах.

CR создаётся в namespace варианта: в `chaos/values.yaml` controller-manager
работает в namespace-scoped режиме с `targetNamespace: redis-valkey-lab`.
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cluster import Kube
from .models import LabError

CHAOS_CRD = "networkchaos.chaos-mesh.org"
CHAOS_SYSTEM_NAMESPACE = "chaos-mesh"
CONTROLLER_DEPLOYMENT = "chaos-controller-manager"
DAEMON_DAEMONSET = "chaos-daemon"

PARTITION = "partition"
DEGRADATION = "degradation"
MODES: tuple[str, ...] = (PARTITION, DEGRADATION)

# Параметры деградации из issue #152: задержка 100–200 мс и потери 5–10 %.
DEFAULT_DELAY_MS = 150
DEFAULT_JITTER_MS = 50
DEFAULT_LOSS_PERCENT = 10
DEFAULT_CORRELATION = "0"


def pod_selector(namespace: str, pods: Sequence[str]) -> dict[str, Any]:
    """Селектор Chaos Mesh по точным именам подов в namespace.

    Явные имена, а не метки или зоны, нужны, чтобы эксперимент одного
    варианта не задел остальные три: у всех Helm-вариантов метки релиза
    совпадают по форме, а зоны общие для всего стенда.
    """

    unique = sorted(set(pods))
    if not unique:
        raise ValueError("нужен хотя бы один под для селектора NetworkChaos")
    return {"namespaces": [namespace], "pods": {namespace: unique}}


def _duration(duration_s: float) -> str:
    if duration_s < 1:
        raise ValueError("duration NetworkChaos должна быть не меньше секунды")
    return f"{round(duration_s)}s"


def network_chaos_manifest(
    namespace: str,
    *,
    name: str,
    mode: str,
    source_pods: Sequence[str],
    target_pods: Sequence[str],
    duration_s: float,
    delay_ms: int = DEFAULT_DELAY_MS,
    jitter_ms: int = DEFAULT_JITTER_MS,
    loss_percent: int = DEFAULT_LOSS_PERCENT,
) -> dict[str, Any]:
    """Манифест `NetworkChaos` для partition или деградации между зонами.

    `source_pods` — поды отрезанной зоны (данные, Sentinel и проба),
    `target_pods` — поды остальных зон. `direction: both` рвёт/замедляет
    трафик в обе стороны. Для `partition` это DROP между наборами, для
    `degradation` — `netem` с задержкой и потерями в одном эксперименте.
    """

    if mode not in MODES:
        raise ValueError(f"неизвестный режим сетевого отказа: {mode!r}")
    spec: dict[str, Any] = {
        "action": "partition" if mode == PARTITION else "netem",
        "mode": "all",
        "duration": _duration(duration_s),
        "direction": "both",
        "selector": pod_selector(namespace, source_pods),
        "target": {
            "mode": "all",
            "selector": pod_selector(namespace, target_pods),
        },
    }
    if mode == DEGRADATION:
        spec["delay"] = {
            "latency": f"{delay_ms}ms",
            "jitter": f"{jitter_ms}ms",
            "correlation": DEFAULT_CORRELATION,
        }
        spec["loss"] = {
            "loss": str(loss_percent),
            "correlation": DEFAULT_CORRELATION,
        }
    return {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": "NetworkChaos",
        "metadata": {"name": name, "namespace": namespace},
        "spec": spec,
    }


def write_manifest(path: Path, manifest: dict[str, Any]) -> Path:
    """Записать манифест в артефакт прогона рядом с логами."""

    import yaml

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


@dataclass(frozen=True)
class ChaosRecord:
    id: str
    selector_key: str
    phase: str
    injected_count: int
    recovered_count: int


@dataclass(frozen=True)
class ChaosStatus:
    records: tuple[ChaosRecord, ...]
    failed_events: tuple[str, ...]

    @property
    def failed(self) -> bool:
        if self.failed_events:
            return True
        return any(
            record.phase in {"Failed", "Error", "NotInjected", "Not Injected"}
            or record.phase.lower().startswith("fail")
            for record in self.records
        )

    @property
    def injected(self) -> bool:
        return (
            bool(self.records)
            and not self.failed
            and all(record.phase == "Injected" for record in self.records)
            and all(record.injected_count >= 1 for record in self.records)
        )

    def describe(self) -> str:
        phases = ", ".join(
            f"{record.selector_key or record.id}: {record.phase}"
            f" (injected={record.injected_count})"
            for record in self.records
        )
        return phases or "нет containerRecords"


def parse_chaos_status(payload: dict[str, Any]) -> ChaosStatus:
    """Статус `NetworkChaos` по реальным полям CRD 2.8.

    У эксперимента нет общего `status.experiment.phase`: состояние лежит в
    `status.experiment.containerRecords[]` (`phase`, `injectedCount`,
    `recoveredCount`) и в событиях записей. Поэтому проверяем записи, а не
    выдуманное поле.
    """

    experiment = (payload.get("status") or {}).get("experiment") or {}
    records: list[ChaosRecord] = []
    failed_events: list[str] = []
    for item in experiment.get("containerRecords") or []:
        if not isinstance(item, dict):
            continue
        phase = str(item.get("phase") or "")
        record = ChaosRecord(
            id=str(item.get("id") or ""),
            selector_key=str(item.get("selectorKey") or ""),
            phase=phase,
            injected_count=int(item.get("injectedCount") or 0),
            recovered_count=int(item.get("recoveredCount") or 0),
        )
        records.append(record)
        for event in item.get("events") or []:
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type") or "")
            operation = str(event.get("operation") or "")
            message = str(event.get("message") or "")
            marker = f"{kind} {operation}".lower()
            text = f"{marker} {message}".lower()
            if (
                "fail" in text
                or "error" in text
                or record.phase in {"Failed", "Error", "NotInjected", "Not Injected"}
            ):
                failed_events.append(f"{marker.strip()}: {message}".strip(": "))
    return ChaosStatus(records=tuple(records), failed_events=tuple(failed_events))


class ChaosMesh:
    """Установленный Chaos Mesh: проверка готовности и жизненный цикл CR."""

    def __init__(
        self,
        kube: Kube,
        *,
        namespace: str | None = None,
        system_namespace: str = CHAOS_SYSTEM_NAMESPACE,
    ) -> None:
        self.kube = kube
        self.namespace = namespace or kube.namespace
        self.system_namespace = system_namespace

    def require_installed(self) -> None:
        """Проверить CRD, controller и chaos-daemon до эксперимента.

        Без этой проверки Chaos Mesh ломается уже после включения нагрузки:
        CR применится, но останется без статуса Injected, и сценарий выдаст
        не понятную причину, а таймаут ожидания.
        """

        try:
            self.kube.get_object("crd", CHAOS_CRD, namespace="")
        except LabError as exc:
            raise LabError(
                "Chaos Mesh не установлен: нет CRD networkchaos.chaos-mesh.org; "
                "установка — chaos/README.md"
            ) from exc
        try:
            controller = self.kube.get_object(
                "deployment", CONTROLLER_DEPLOYMENT, namespace=self.system_namespace
            )
        except LabError as exc:
            raise LabError(
                f"Chaos Mesh не установлен: нет deployment/{CONTROLLER_DEPLOYMENT} "
                f"в namespace {self.system_namespace}"
            ) from exc
        ready = int((controller.get("status") or {}).get("readyReplicas") or 0)
        if ready < 1:
            raise LabError(
                f"chaos-controller-manager не готов: readyReplicas={ready}; "
                "проверьте rollout status deployment/chaos-controller-manager"
            )
        try:
            daemon = self.kube.get_object(
                "daemonset", DAEMON_DAEMONSET, namespace=self.system_namespace
            )
        except LabError as exc:
            raise LabError(
                f"Chaos Mesh не установлен: нет daemonset/{DAEMON_DAEMONSET} "
                f"в namespace {self.system_namespace}"
            ) from exc
        status = daemon.get("status") or {}
        desired = int(status.get("desiredNumberScheduled") or 0)
        number_ready = int(status.get("numberReady") or 0)
        if desired == 0 or number_ready < desired:
            raise LabError(
                f"chaos-daemon не готов на всех узлах: Ready {number_ready} из {desired}"
            )

    def create(self, manifest_path: Path) -> None:
        self.kube.apply(str(manifest_path))

    def get(self, name: str) -> dict[str, Any] | None:
        try:
            return self.kube.get_object("networkchaos", name, namespace=self.namespace)
        except LabError:
            return None

    def status(self, name: str) -> ChaosStatus | None:
        payload = self.get(name)
        return parse_chaos_status(payload) if payload is not None else None

    def wait_injected(
        self,
        name: str,
        *,
        timeout_s: float = 90.0,
        interval_s: float = 0.5,
    ) -> float:
        """Дождаться `Injected` на всех записях CR; вернуть время ожидания."""

        started = time.monotonic()
        deadline = started + timeout_s
        last: str = "CR не появился"
        while time.monotonic() <= deadline:
            payload = self.get(name)
            if payload is None:
                last = "CR не найден"
            else:
                status = parse_chaos_status(payload)
                last = status.describe()
                if status.failed:
                    events = "; ".join(status.failed_events)
                    raise LabError("NetworkChaos не внедрён: " + (events or status.describe()))
                if status.injected:
                    return time.monotonic() - started
            time.sleep(interval_s)
        raise LabError(f"NetworkChaos {name} не перешёл в Injected за {timeout_s:.0f} с: {last}")

    def delete(self, name: str, *, timeout_s: float = 120.0) -> None:
        """Удалить CR и дождаться снятия правил (finalizer recovery)."""

        args = self.kube.base(self.namespace) + [
            "delete",
            "networkchaos",
            name,
            "--ignore-not-found",
            "--wait=true",
            f"--timeout={int(timeout_s)}s",
        ]
        self.kube.run(args, timeout=timeout_s + 20)

    @contextmanager
    def active(
        self,
        manifest_path: Path,
        *,
        name: str,
        inject_timeout_s: float = 90.0,
    ) -> Iterator[float]:
        """Применить эксперимент и гарантированно снять его в finally."""

        self.create(manifest_path)
        try:
            yield self.wait_injected(name, timeout_s=inject_timeout_s)
        finally:
            self.delete(name)
