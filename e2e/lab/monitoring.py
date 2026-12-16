"""Запросы к VictoriaMetrics через API vmselect.

API vmselect наружу не выводится: у него нет аутентификации, поэтому стенд
открывает его только через `kubectl port-forward`. Модуль знает про раскладку
стека (namespace vmks и метку пода vmselect) и возвращает результат
Prometheus-совместимого instant-запроса.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .cluster import Kube
from .models import LabError

MONITORING_NAMESPACE = "vmks"
VMSELECT_SELECTOR = "app.kubernetes.io/name=vmselect"
VMSELECT_PORT = 8481
QUERY_PATH = "/select/0/prometheus/api/v1/query"


def query(kube: Kube, expr: str, *, timeout: float = 30) -> list[dict[str, Any]]:
    """Выполнить instant-запрос `expr` и вернуть `data.result`."""

    vm = kube.with_namespace(MONITORING_NAMESPACE)
    pods = vm.get_pods(VMSELECT_SELECTOR)
    if not pods:
        raise LabError(
            f"в namespace {MONITORING_NAMESPACE} нет подов {VMSELECT_SELECTOR!r}: "
            "для проверки метрик нужен установленный VictoriaMetrics K8s Stack"
        )
    pod = min(pods, key=lambda item: item.name)
    params = urllib.parse.urlencode({"query": expr})
    with vm.port_forward(pod.name, VMSELECT_PORT, timeout_s=timeout) as local_port:
        request = f"http://127.0.0.1:{local_port}{QUERY_PATH}?{params}"
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise LabError(f"запрос к vmselect не удался: {exc}") from exc
    if payload.get("status") != "success":
        raise LabError(f"vmselect вернул ошибку на запросе {expr!r}: {payload}")
    return list((payload.get("data") or {}).get("result") or [])
