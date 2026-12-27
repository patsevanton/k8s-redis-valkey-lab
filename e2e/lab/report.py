"""Отчёт прогона: JSON для машин и markdown для статьи.

Отчёт — единственный источник цифр для README: имена подов и секунды не
переносятся руками. Поэтому структура фиксирована тестами.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

Status = Literal["pass", "fail", "invalid", "skipped", "error"]
STATUSES: frozenset[str] = frozenset({"pass", "fail", "invalid", "skipped", "error"})


@dataclass(frozen=True)
class ScenarioResult:
    """Результат одного сценария у одного варианта."""

    status: Status
    metrics: Mapping[str, float | int | str | bool | None] = field(default_factory=dict)
    invariants: Mapping[str, bool] = field(default_factory=dict)
    artifacts: Sequence[str] = ()
    notes: str | None = None

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"неизвестный статус: {self.status!r}")


class Report:
    """Копилка результатов прогона с выгрузкой в JSON и markdown."""

    def __init__(self, run: Mapping[str, Any] | None = None) -> None:
        self._run: dict[str, Any] = dict(run or {})
        self._variants: dict[str, dict[str, Any]] = {}
        self._dns_cells: list[dict[str, Any]] = []

    def set_run_field(self, key: str, value: Any) -> None:
        self._run[key] = value

    def add_variant(
        self,
        name: str,
        *,
        chart: str | None = None,
        image: str | None = None,
        server_version: str | None = None,
        mode: str | None = None,
    ) -> None:
        entry = self._variants.setdefault(name, {})
        entry.update(
            {
                "chart": chart,
                "image": image,
                "server_version": server_version,
                "mode": mode,
            }
        )
        # Уже записанные сценарии не трогаем: вариант могут описать повторно
        # (например, фикстура установки создаётся заново на каждый модуль).
        entry.setdefault("scenarios", {})

    def record(self, variant: str, scenario: str, result: ScenarioResult) -> None:
        entry = self._variants.setdefault(variant, {"scenarios": {}})
        entry.setdefault("scenarios", {})[scenario] = {
            "status": result.status,
            "metrics": dict(result.metrics),
            "invariants": dict(result.invariants),
            "artifacts": list(result.artifacts),
            **({"notes": result.notes} if result.notes else {}),
        }

    def add_dns_cell(
        self,
        *,
        core_dns_replicas: int,
        core_dns_zones: Sequence[str],
        node_local_dns: bool,
        killed_zone: str,
        killed_node: str | None = None,
        outage: str = "zone",
        valid: bool = True,
        repeat: int | None = None,
        node_local_ttl_s: int | None = None,
        node_local_denial_ttl_s: int | None = None,
        placement: Mapping[str, Any] | None = None,
    ) -> int:
        cell: dict[str, Any] = {
            "core_dns_replicas": core_dns_replicas,
            "core_dns_zones": list(core_dns_zones),
            "node_local_dns": node_local_dns,
            "killed_zone": killed_zone,
            "outage": outage,
            "valid": valid,
            "variants": {},
        }
        if killed_node:
            cell["killed_node"] = killed_node
        if repeat is not None:
            cell["repeat"] = repeat
        if node_local_ttl_s is not None:
            cell["node_local_ttl_s"] = node_local_ttl_s
        if node_local_denial_ttl_s is not None:
            cell["node_local_denial_ttl_s"] = node_local_denial_ttl_s
        if placement:
            cell["placement"] = dict(placement)
        self._dns_cells.append(cell)
        return len(self._dns_cells) - 1

    def mark_dns_cell(self, cell: int, *, valid: bool) -> None:
        """Обновить действительность ячейки после проверки тракта DNS."""

        self._dns_cells[cell]["valid"] = valid

    def record_dns(
        self,
        cell: int,
        variant: str,
        *,
        dns_window_s: float | None,
        dns_quorum_min: int | None,
        t_switch_s: float | None = None,
        t_first_write_s: float | None = None,
        t_endpoint_removed_s: float | None = None,
        t_endpoint_removed_not_ready_s: float | None = None,
        t_coredns_ready_s: float | None = None,
        t_stop_call_start: float | None = None,
        t_stop_call_end: float | None = None,
        stop_call_duration_s: float | None = None,
        t_pod_last_answer: float | None = None,
        t_pod_first_timeout: float | None = None,
        unresponsive_in_endpoints_s: float | None = None,
        unresponsive_error_s: float | None = None,
        t_node_not_ready_s: float | None = None,
        t_node_unreachable_s: float | None = None,
        node_local_misses: float | None = None,
        node_local_hits: float | None = None,
        samples: int | None = None,
    ) -> None:
        self._dns_cells[cell]["variants"][variant] = {
            "dns_window_s": dns_window_s,
            "dns_quorum_min": dns_quorum_min,
            "t_switch_s": t_switch_s,
            "t_first_write_s": t_first_write_s,
            "t_stop_call_start": t_stop_call_start,
            "t_stop_call_end": t_stop_call_end,
            "stop_call_duration_s": stop_call_duration_s,
            "t_pod_last_answer": t_pod_last_answer,
            "t_pod_first_timeout": t_pod_first_timeout,
            "t_endpoint_removed_s": t_endpoint_removed_s,
            "t_endpoint_removed_not_ready_s": t_endpoint_removed_not_ready_s,
            "unresponsive_in_endpoints_s": unresponsive_in_endpoints_s,
            "unresponsive_error_s": unresponsive_error_s,
            "t_node_not_ready_s": t_node_not_ready_s,
            "t_node_unreachable_s": t_node_unreachable_s,
            "t_coredns_ready_s": t_coredns_ready_s,
            "node_local_misses": node_local_misses,
            "node_local_hits": node_local_hits,
            "samples": samples,
        }

    def variants(self) -> dict[str, dict[str, Any]]:
        return self._variants

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Report:
        """Восстановить отчёт из JSON: так воркеры xdist отдают свою часть."""

        report = cls(data.get("run") or {})
        report._absorb(data.get("variants") or {}, data.get("dns_matrix") or [])
        return report

    def merge(self, other: Report) -> None:
        """Слить часть другого воркера: сценарии и DNS-ячейки дополняются."""

        self._absorb(other._variants, other._dns_cells)

    def _absorb(
        self, variants: Mapping[str, Mapping[str, Any]], dns_cells: Sequence[Mapping[str, Any]]
    ) -> None:
        for name, info in variants.items():
            entry = self._variants.setdefault(name, {"scenarios": {}})
            # Пустое описание не должно затирать уже известное: чарт и образ
            # пишет тот воркер, который ставил вариант, а другие про него
            # знают только имя.
            entry.update(
                {
                    key: value
                    for key, value in info.items()
                    if value is not None and key != "scenarios"
                }
            )
            entry.setdefault("scenarios", {}).update(info.get("scenarios") or {})
        self._dns_cells.extend(dns_cells)

    def write_shard(self, outdir: str | Path, worker: str) -> Path:
        """Записать часть отчёта воркера: контроллер сольёт её в общий отчёт."""

        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"report-{worker}.json"
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return path

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"run": dict(self._run), "variants": dict(self._variants)}
        if self._dns_cells:
            result["dns_matrix"] = list(self._dns_cells)
        return result

    def write(self, outdir: str | Path) -> tuple[Path, Path]:
        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        json_path = out / "report.json"
        md_path = out / "report.md"
        json_path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        md_path.write_text(self.to_markdown(), encoding="utf-8")
        return json_path, md_path

    def to_markdown(self) -> str:
        lines: list[str] = ["# e2e: отчёт прогона", ""]
        if self._run:
            lines += ["## Стенд", "", "| Параметр | Значение |", "|---|---|"]
            for key, value in self._run.items():
                lines.append(f"| `{key}` | {_cell(value)} |")
            lines.append("")

        if self._variants:
            lines += [
                "## Варианты",
                "",
                "| Вариант | Чарт | Образ | Сервер | Режим |",
                "|---|---|---|---|---|",
            ]
            for name, info in self._variants.items():
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            f"`{name}`",
                            _cell(info.get("chart")),
                            _cell(info.get("image")),
                            _cell(info.get("server_version")),
                            _cell(info.get("mode")),
                        ]
                    )
                    + " |"
                )
            lines.append("")

        scenarios = sorted(
            {
                scenario
                for info in self._variants.values()
                for scenario in info.get("scenarios", {})
            }
        )
        for scenario in scenarios:
            lines += [f"## {scenario}", "", *self._scenario_table(scenario), ""]

        if self._dns_cells:
            lines += ["## DNS-матрица", "", *self._dns_tables(), ""]

        return "\n".join(lines).rstrip() + "\n"

    def _scenario_table(self, scenario: str) -> list[str]:
        rows = [
            (name, info["scenarios"][scenario])
            for name, info in self._variants.items()
            if scenario in info.get("scenarios", {})
        ]
        metric_keys = _ordered_keys(result.get("metrics", {}) for _, result in rows)
        invariant_keys = _ordered_keys(result.get("invariants", {}) for _, result in rows)
        header = ["Вариант", "Статус", *metric_keys, *invariant_keys]
        lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
        for name, result in rows:
            values = [f"`{name}`", str(result.get("status", ""))]
            values += [_cell(result.get("metrics", {}).get(key)) for key in metric_keys]
            values += [_bool(result.get("invariants", {}).get(key)) for key in invariant_keys]
            lines.append("| " + " | ".join(values) + " |")
        return lines

    def _dns_tables(self) -> list[str]:
        lines: list[str] = []
        for cell in self._dns_cells:
            state = "измерена" if cell.get("valid", True) else "недействительна"
            outage = "отказ зоны" if cell.get("outage", "zone") == "zone" else "отказ CoreDNS"
            title = (
                f"### CoreDNS ×{cell['core_dns_replicas']}, "
                f"{outage}, "
                f"зоны {', '.join(cell['core_dns_zones'])}, "
                f"NodeLocal DNSCache: {'вкл' if cell['node_local_dns'] else 'выкл'} "
                f"({state})"
            )
            details: list[str] = []
            if cell.get("repeat") is not None:
                details.append(f"повтор {cell['repeat']}")
            if cell.get("killed_node"):
                details.append(f"узел `{cell['killed_node']}`")
            if cell.get("killed_zone"):
                details.append(f"зона `{cell['killed_zone']}`")
            if cell.get("node_local_ttl_s") is not None:
                details.append(f"TTL NodeLocal {cell['node_local_ttl_s']} с")
            if details:
                title += " — " + ", ".join(details)
            lines += [
                title,
                "",
                (
                    "| Вариант | DNS-окно, с | Кворум min | Переключение, с | "
                    "Первая запись, с | Стоп, с | Последний ответ, с | "
                    "Первый таймаут, с | Endpoint убран, с | "
                    "Endpoint notReady убран, с | Неотвечает в Endpoints, с | "
                    "CoreDNS готов, с | Промахи NodeLocal | Сэмплов |"
                ),
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
            ]
            for name, data in cell["variants"].items():
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            f"`{name}`",
                            _cell(data.get("dns_window_s")),
                            _cell(data.get("dns_quorum_min")),
                            _cell(data.get("t_switch_s")),
                            _cell(data.get("t_first_write_s")),
                            _cell(data.get("stop_call_duration_s")),
                            _cell(data.get("t_pod_last_answer")),
                            _cell(data.get("t_pod_first_timeout")),
                            _cell(data.get("t_endpoint_removed_s")),
                            _cell(data.get("t_endpoint_removed_not_ready_s")),
                            _cell(data.get("unresponsive_in_endpoints_s")),
                            _cell(data.get("t_coredns_ready_s")),
                            _cell(data.get("node_local_misses")),
                            _cell(data.get("samples")),
                        ]
                    )
                    + " |"
                )
            lines.append("")
        return lines


def _ordered_keys(mappings: Sequence[Mapping[str, Any]]) -> list[str]:
    keys: dict[str, None] = {}
    for mapping in mappings:
        for key in mapping:
            keys.setdefault(key, None)
    return list(keys)


def _cell(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def _bool(value: Any) -> str:
    if value is None:
        return "—"
    return "да" if value else "нет"
