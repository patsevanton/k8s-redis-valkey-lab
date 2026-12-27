"""pr-проверки без кластера: helm template, kubeconform, yamllint.

Здесь нет ни одного вызова kubectl. Всё, что делается, — рендер чарта с
values из репозитория и проверка результата по схемам Kubernetes и CRD.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from variants.base import REPO_ROOT, Chart

# Аддон DNS в kube-system: не вариант приложения из SPECS, а платформенный
# чарт, который ставится в стенде постоянно.
NODELOCAL_CHART = Chart(
    ref="node-local-dns",
    version="2.1.0",
    repo="https://lablabs.github.io/k8s-nodelocaldns-helm/",
)
NODELOCAL_RELEASE = "node-local-dns"
NODELOCAL_NAMESPACE = "kube-system"
NODELOCAL_VALUES = REPO_ROOT / "helm/node-local-dns/values.yaml"

SCHEMA_LOCATIONS = (
    "default",
    (
        "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/"
        "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
    ),
)


class CheckError(RuntimeError):
    """Проверка не смогла выполниться (нет утилиты, не скачался чарт)."""


@dataclass
class Validation:
    valid: int = 0
    invalid: int = 0
    errors: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.invalid == 0 and not self.errors


def kubeconform_bin() -> str | None:
    return os.environ.get("KUBECONFORM") or shutil.which("kubeconform")


def helm_bin() -> str | None:
    return os.environ.get("HELM") or shutil.which("helm")


def yamllint_bin() -> str | None:
    return os.environ.get("YAMLLINT") or shutil.which("yamllint")


def helm_template_argv(
    chart: Chart,
    release: str,
    namespace: str,
    values_file: Path | None = None,
    *,
    include_crds: bool = True,
) -> list[str]:
    """`helm template` с версией и values — без обращения к кластеру."""

    args = ["helm", "template", release, chart.ref, "--version", chart.version, "-n", namespace]
    if chart.repo:
        args += ["--repo", chart.repo]
    if values_file:
        args += ["-f", str(values_file)]
    if include_crds:
        args.append("--include-crds")
    return args


def render_chart(
    chart: Chart,
    release: str,
    namespace: str,
    values_file: Path | None = None,
) -> str:
    binary = helm_bin()
    if not binary:
        raise CheckError("helm не найден в PATH")
    args = helm_template_argv(chart, release, namespace, values_file)
    args[0] = binary
    proc = subprocess.run(args, capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode != 0:
        raise CheckError(f"helm template {chart.ref}@{chart.version} упал: {proc.stderr.strip()}")
    return proc.stdout


def kubeconform_argv(*, kubernetes_version: str = "1.35.0", strict: bool = True) -> list[str]:
    binary = kubeconform_bin()
    if not binary:
        raise CheckError("kubeconform не найден в PATH (или задайте KUBECONFORM)")
    args = [
        binary,
        "-output",
        "json",
        "-summary",
        "-kubernetes-version",
        kubernetes_version,
        # Схемы для CRD в kubernetes-json-schema не публикуются, а сами CRD
        # приходят из чартов операторов: их проверяет отдельный тест.
        "-skip",
        "CustomResourceDefinition",
    ]
    if strict:
        args.append("-strict")
    for location in SCHEMA_LOCATIONS:
        args += ["-schema-location", location]
    args.append("-")
    return args


def validate(manifests: str, *, kubernetes_version: str = "1.35.0") -> Validation:
    """Прогнать многодокументный YAML через kubeconform и разобрать JSON.

    kubeconform с `-summary` печатает один объект: `resources` (только
    проблемные) и `summary` со счётчиками. Ненулевой код возврата при
    `invalid > 0` — ожидаемый результат проверки, а не сбой утилиты.
    """

    proc = subprocess.run(
        kubeconform_argv(kubernetes_version=kubernetes_version),
        input=manifests,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if not proc.stdout.strip():
        raise CheckError(f"kubeconform ничего не ответил: {proc.stderr.strip()}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CheckError(f"kubeconform вернул не JSON: {proc.stdout[:200]!r}") from exc

    summary = payload.get("summary") or {}
    result = Validation(
        valid=int(summary.get("valid", 0) or 0),
        invalid=int(summary.get("invalid", 0) or 0),
        skipped=[f"{summary.get('skipped', 0)} ресурсов без схемы"],
    )
    for resource in payload.get("resources", []):
        if resource.get("status") in {"statusInvalid", "statusError"}:
            result.errors.append(
                f"{resource.get('kind')}/{resource.get('name')}: {resource.get('msg')}"
            )
        else:
            result.skipped.append(str(resource.get("msg") or resource))
    if result.valid + result.invalid == 0:
        raise CheckError(f"kubeconform не нашёл ни одной схемы: {proc.stdout[:300]!r}")
    return result


def yamllint(paths: list[Path], *, config: Path | None = None) -> list[str]:
    """Запустить yamllint и вернуть строки с ошибками."""

    binary = yamllint_bin()
    if not binary:
        raise CheckError("yamllint не найден в PATH")
    args = [binary, "-f", "parsable"]
    if config:
        args += ["-c", str(config)]
    args += [str(path) for path in paths]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=120, check=False)
    if proc.returncode not in (0, 1):
        raise CheckError(f"yamllint упал: {proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def repo_yaml_files() -> list[Path]:
    roots = [REPO_ROOT / "helm", REPO_ROOT / "operators", REPO_ROOT / ".github"]
    return sorted(path for root in roots if root.exists() for path in root.rglob("*.y*ml"))


def main() -> int:
    """`python -m checks.render` — тот же набор, что запускает CI."""

    from variants import SPECS

    failures = 0
    lint_errors = yamllint(repo_yaml_files(), config=REPO_ROOT / "e2e" / ".yamllint")
    for line in lint_errors:
        print(f"yamllint: {line}", file=sys.stderr)
    failures += len(lint_errors)

    for spec in SPECS.values():
        chart = spec.chart or spec.operator_chart
        if chart is None:
            continue
        namespace = spec.namespace if spec.chart else (spec.operator_namespace or spec.namespace)
        try:
            manifests = render_chart(chart, spec.release, namespace, spec.values_file)
        except CheckError as exc:
            print(f"{spec.name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        result = validate(manifests)
        print(f"{spec.name}: valid={result.valid} invalid={result.invalid}")
        failures += result.invalid

    try:
        manifests = render_chart(
            NODELOCAL_CHART,
            NODELOCAL_RELEASE,
            NODELOCAL_NAMESPACE,
            NODELOCAL_VALUES,
        )
    except CheckError as exc:
        print(f"node-local-dns: {exc}", file=sys.stderr)
        failures += 1
    else:
        result = validate(manifests)
        print(f"node-local-dns: valid={result.valid} invalid={result.invalid}")
        failures += result.invalid

    for spec in SPECS.values():
        if spec.cr_file is None:
            continue
        result = validate(spec.cr_file.read_text(encoding="utf-8"))
        print(f"{spec.name} CR: valid={result.valid} invalid={result.invalid}")
        failures += result.invalid
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
