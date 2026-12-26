"""Отказ мастера под нагрузкой и потеря подтверждённых записей.

Один прогон даёт два результата: RTO переключения (`failover`) и RPO по
подтверждённым записям (`data_loss`). Второй отказ ради второй таблицы не
нужен — потеря считается по тому же потоку записи.

Сценарий локальный для варианта: удаляется один под, соседние релизы стенда
не затрагиваются, поэтому четыре варианта можно гонять параллельно.
"""

from __future__ import annotations

import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from lab.models import PodReturnState
from lab.report import Report, ScenarioResult
from lab.rpo import loss_window_s, measure
from lab.workload import Writer, key_prefix_for, read_present
from variants.base import RedisFactory, Variant

from .helpers import ScenarioTimeout, dump_artifact, env_float, env_int, wait_for

pytestmark = pytest.mark.cluster

WRITER_THREADS = env_int("E2E_WRITER_THREADS", 4)
PAYLOAD_BYTES = env_int("E2E_PAYLOAD_BYTES", 20_000)
STABILIZE_S = env_float("E2E_STABILIZE_S", 30.0)
RTO_TIMEOUT_S = env_float("E2E_RTO_TIMEOUT_S", 180.0)
RECOVERY_TIMEOUT_S = env_float("E2E_RECOVERY_TIMEOUT_S", 300.0)
POD_RETURN_TIMEOUT_S = env_float("E2E_POD_RETURN_TIMEOUT_S", RECOVERY_TIMEOUT_S)
RPO_WINDOW_S = env_float("E2E_RPO_WINDOW_S", 1.0)


def _master_pod(variant: Variant) -> str:
    try:
        return variant.write_node().pod
    except Exception:  # noqa: BLE001 — во время переключения мастера может не быть
        return ""


def _pod_return_snapshot(variant: Variant, pod: str) -> PodReturnState:
    """Снимок возврата пода, не роняющий сценарий при недоступном API."""

    try:
        return variant.pod_return_state(pod)
    except Exception as exc:  # noqa: BLE001 — снимок нужен для артефакта
        return PodReturnState(
            pod=pod,
            expected_role="replica",
            returned=False,
            reason=f"снимок состояния недоступен: {exc}",
        )


def test_failover_and_data_loss(
    installed: Variant,
    report: Report,
    artifacts_dir: Path,
    copies: tuple[str | None, ...],
) -> None:
    variant = installed
    # Отказ идёт на копии `a`: копия `b` стоит контролем и не должна терять
    # мастер под тем же вариантом. Если запрошена только `b`, она и становится
    # измеряемой.
    if variant.spec.copy == "b" and "a" in copies:
        pytest.skip("отказ измеряется на копии a, копия b стоит контролем")
    # Любой замер имеет смысл только при валидной раскладке: иначе отчёт
    # описывает не вариант, а то, куда случайно сели поды.
    placement_errors = variant.placement_errors()
    if placement_errors:
        pytest.fail("раскладка не годится для замера: " + "; ".join(placement_errors))
    placement = variant.placement()
    # Для кластера — мастер шарда, в котором живут ключи writer-клиента (хеш-тег
    # KEY_PREFIX), а не всегда шард со слотом 0.
    master_before = variant.write_node()
    prefix = key_prefix_for(variant.spec.copy)
    factory = RedisFactory(variant)
    writer = Writer(
        factory,
        threads=WRITER_THREADS,
        payload_bytes=PAYLOAD_BYTES,
        wait_replicas=variant.wait_replicas(),
        key_prefix=prefix,
    )
    worker = threading.Thread(target=lambda: writer.run(3600), name="writer", daemon=True)
    worker.start()

    metrics: dict[str, Any] = {}
    notes: list[str] = []
    resumes_before = 0
    pod_return = None
    try:
        wait_for(lambda: writer.stats.sent > 0, timeout_s=120, message="writer не начал писать")
        time.sleep(STABILIZE_S)

        resumes_before = writer.stats.resumes
        fault_started = time.monotonic()
        variant.restart_pod(master_before.pod)
        metrics["t_master_changed_s"] = round(
            wait_for(
                lambda: _master_pod(variant) not in {"", master_before.pod},
                timeout_s=RTO_TIMEOUT_S,
                message="мастер не сменился",
            ),
            1,
        )
        metrics["t_first_write_s"] = round(
            wait_for(
                lambda: writer.stats.resumes > resumes_before,
                timeout_s=RTO_TIMEOUT_S,
                message="запись не возобновилась",
            ),
            1,
        )
        metrics["t_recovery_s"] = round(
            wait_for(
                lambda: variant.health().ready,
                timeout_s=RECOVERY_TIMEOUT_S,
                message="вариант не восстановил здоровье",
            ),
            1,
        )
        wait_for(
            lambda: variant.pod_return_state(master_before.pod).returned,
            timeout_s=POD_RETURN_TIMEOUT_S,
            interval_s=1.0,
            message=f"пересозданный под {master_before.pod} не вернулся в роль реплики",
        )
        metrics["t_pod_return_s"] = round(time.monotonic() - fault_started, 1)
        pod_return = _pod_return_snapshot(variant, master_before.pod)
    except ScenarioTimeout as exc:
        notes.append(str(exc))
        # Снимок именно на момент таймаута: по нему видно, не вернулся под
        # из-за роли/репликации или тест не дождался его готовности.
        pod_return = _pod_return_snapshot(variant, master_before.pod)
        notes.append(f"под {master_before.pod} на момент таймаута: {pod_return.reason}")
    finally:
        writer.stop()
        worker.join(timeout=60)
        factory.close()

    if pod_return is None:
        pod_return = _pod_return_snapshot(variant, master_before.pod)
    stats = writer.stats
    metrics.update(stats.summary())
    health = variant.health()
    master_after = _master_pod(variant)
    if "t_master_changed_s" in metrics and master_after == master_before.pod:
        notes.append(f"мастер вернулся на {master_before.pod}: оператор сделал failback")
    if "t_pod_return_s" in metrics and pod_return.role == "master":
        notes.append(f"под {master_before.pod} вернулся primary после failback")

    invariants: dict[str, bool] = {
        # Смену мастера проверяем по факту отказа, а не по имени пода в конце:
        # у valkey-operator роль primary привязана к имени ValkeyNode, и после
        # пересоздания пода оператор возвращает её на прежнее имя (failback).
        # Сравнение имён в конце тогда зависело бы от того, успел ли failback
        # до снятия метрик, и здоровый прогон падал бы через раз.
        "master_changed": "t_master_changed_s" in metrics,
        "write_resumed": stats.resumes > resumes_before,
        "health_ok": health.ready,
        "no_split_brain": health.master_agreement is not False,
        "pod_returned": "t_pod_return_s" in metrics and pod_return.returned,
    }
    if health.kind == "sentinel":
        # quorum_expected — минимум для кворума (2 из 3), а не потолок:
        # после восстановления отвечают все три Sentinel.
        invariants["quorum_restored"] = health.quorum >= health.quorum_expected
    else:
        invariants["slots_ok"] = health.slots_assigned == 16384 and health.slots_fail == 0

    present = read_present(variant.kube, variant.read_nodes(), prefix=prefix)
    loss = measure(stats.confirmed, present)
    limit = max(1, int(stats.rate_per_s * RPO_WINDOW_S))
    invariants["rpo_ok"] = loss.within(limit)

    metrics.update(
        {
            "confirmed_max": loss.confirmed_max,
            "present_max": loss.present_max,
            "writes_lost": loss.lost,
            "max_missing_seq": loss.max_missing_seq,
            "loss_window_s": loss_window_s(loss.lost, stats.rate_per_s),
            "rpo_limit": limit,
        }
    )

    artifact = dump_artifact(
        artifacts_dir,
        f"{variant.label}-failover",
        {
            "master_before": master_before.__dict__,
            "master_after": master_after,
            "health": health.__dict__,
            "pod_return": {
                **asdict(pod_return),
                "timed_out": "t_pod_return_s" not in metrics,
                "timeout_s": POD_RETURN_TIMEOUT_S,
            },
            "placement": [item.__dict__ for item in placement],
            "writer": stats.summary(),
            "loss": loss.__dict__,
        },
    )
    status = "pass" if all(invariants.values()) else "fail"
    report.record(
        variant.label,
        "failover",
        ScenarioResult(
            status=status,
            metrics={
                key: metric
                for key, metric in metrics.items()
                if key
                in {
                    "t_master_changed_s",
                    "t_first_write_s",
                    "t_recovery_s",
                    "t_pod_return_s",
                }
                or key in stats.summary()
            },
            invariants={
                key: invariants[key]
                for key in (
                    "master_changed",
                    "write_resumed",
                    "health_ok",
                    "no_split_brain",
                    "pod_returned",
                )
                if key in invariants
            },
            artifacts=[artifact],
            notes="; ".join(notes) or None,
        ),
    )
    report.record(
        variant.label,
        "data_loss",
        ScenarioResult(
            status="pass" if invariants["rpo_ok"] else "fail",
            metrics={
                key: metrics[key]
                for key in ("confirmed_max", "present_max", "writes_lost", "max_missing_seq")
            }
            | {
                "loss_window_s": metrics["loss_window_s"],
                "rpo_limit": limit,
            },
            invariants={
                "rpo_ok": invariants["rpo_ok"],
                **{
                    key: invariants[key]
                    for key in ("quorum_restored", "slots_ok")
                    if key in invariants
                },
            },
            artifacts=[artifact],
            notes=f"предел RPO: {limit} записей за {RPO_WINDOW_S:.1f} с",
        ),
    )

    assert all(invariants.values()), f"{variant.label}: {invariants}"
