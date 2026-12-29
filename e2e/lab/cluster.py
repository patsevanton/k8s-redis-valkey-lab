"""Обёртка над kubectl и helm.

Слой ничего не знает про варианты: он умеет запускать exec в поде, читать
поды по селектору, удалять их и поднимать port-forward. Команды собираются
отдельно от запуска, поэтому в pr-режиме их можно проверять без кластера.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from .models import LabError, Pod

# Второй аргумент — таймаут конкретной команды: `kubectl drain` живёт дольше
# общего лимита в 60 с, а поднимать лимит для всех вызовов незачем.
Runner = Callable[[Sequence[str], float | None], str]


def run_command(args: Sequence[str], *, timeout: float = 60) -> str:
    """Запустить команду и вернуть stdout; stderr попадает в текст ошибки.

    Причина ошибки может быть в любом из потоков: `kubectl exec` пишет в
    stderr только «command terminated with exit code 1», а сама команда
    (`redis-benchmark`) печатает `Error: ...` в stdout. Поэтому в текст
    ошибки идут оба, без повторов.
    """

    if shutil.which(args[0]) is None:
        raise LabError(f"нет команды {args[0]!r} в PATH")
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        # Сценарии ловят LabError, а не TimeoutExpired: иначе зависший
        # `kubectl exec` (мастер перестал отвечать, команда ждёт ответа)
        # вылетает из обработки повторов и роняет весь прогон.
        raise LabError(
            f"команда {' '.join(args)} не уложилась в {timeout:.0f} с"
        ) from exc
    if proc.returncode != 0:
        parts = [field for field in (proc.stderr.strip(), _last_line(proc.stdout)) if field]
        detail = "; ".join(dict.fromkeys(parts))
        raise LabError(f"команда {' '.join(args)} завершилась с {proc.returncode}: {detail}")
    return proc.stdout


def _last_line(output: str, *, limit: int = 300) -> str:
    """Последняя непустая строка вывода — обычно там причина ошибки."""

    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1][:limit] if lines else ""


def kubectl_base(namespace: str | None, context: str | None) -> list[str]:
    args = ["kubectl"]
    if context:
        args += ["--context", context]
    if namespace:
        args += ["-n", namespace]
    return args


def exec_argv(
    *,
    namespace: str | None,
    context: str | None,
    pod: str,
    command: Sequence[str],
    container: str | None = None,
) -> list[str]:
    args = kubectl_base(namespace, context) + ["exec", pod]
    if container:
        args += ["-c", container]
    args += ["--", *command]
    return args


def pod_json_to_pod(item: dict) -> Pod:
    metadata = item.get("metadata", {})
    status = item.get("status", {})
    conditions = status.get("conditions") or []
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
    return Pod(
        name=metadata.get("name", ""),
        ip=status.get("podIP") or "",
        node=item.get("spec", {}).get("nodeName", ""),
        phase=status.get("phase", ""),
        ready=ready,
        labels=dict(metadata.get("labels") or {}),
        namespace=metadata.get("namespace", ""),
        uid=str(metadata.get("uid") or ""),
    )


def _container_status_unknown(item: dict) -> bool:
    """Повторить колонку STATUS `kubectl get pods`: контейнер в неизвестном состоянии.

    `ContainerStatusUnknown` kubectl печатает из `status.reason`, состояния
    init-контейнера (`Init:ContainerStatusUnknown`) или обычного контейнера.
    После остановки узла старые поды, которые контроллеры заменили новыми,
    остаются в API с этим статусом: kubelet мёртвой ВМ удаление не подтвердил.
    """

    status = item.get("status") or {}
    if status.get("reason") == "ContainerStatusUnknown":
        return True
    for field in ("initContainerStatuses", "containerStatuses"):
        for container in status.get(field) or []:
            state = container.get("state") or {}
            for phase in ("waiting", "terminated"):
                if (state.get(phase) or {}).get("reason") == "ContainerStatusUnknown":
                    return True
    return False


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class PortForward:
    pod: str
    local_port: int
    remote_port: int
    process: subprocess.Popen[str]

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()


class Kube:
    def __init__(
        self,
        namespace: str = "redis-valkey-lab",
        *,
        context: str | None = None,
        kubectl: str = "kubectl",
        helm: str = "helm",
        runner: Runner | None = None,
        timeout: float = 60,
    ) -> None:
        self.namespace = namespace
        self.context = context
        self.kubectl = kubectl
        self.helm_bin = helm
        self.timeout = timeout
        self._runner = runner or (
            lambda args, timeout=None: run_command(args, timeout=timeout or self.timeout)
        )

    def with_namespace(self, namespace: str) -> Kube:
        """Тот же кластер и runner, другой namespace.

        Копии варианта различаются только namespace, поэтому вариант получает
        `Kube` со своим namespace и не передаёт его в каждый вызов: `pods()`,
        `exec`, `port-forward` и `wait_pods_ready` берут namespace из обёртки.
        """

        return Kube(
            namespace,
            context=self.context,
            kubectl=self.kubectl,
            helm=self.helm_bin,
            runner=self._runner,
            timeout=self.timeout,
        )

    def _run(self, args: Sequence[str], *, timeout: float | None = None) -> str:
        return self._runner(args, timeout)

    def base(self, namespace: str | None = None) -> list[str]:
        namespace = self.namespace if namespace is None else namespace
        return [self.kubectl] + (["--context", self.context] if self.context else []) + (
            ["-n", namespace] if namespace else []
        )

    def run(self, args: Sequence[str], *, timeout: float | None = None) -> str:
        """Произвольная команда тем же runner: `scale`, `patch`, `top`.

        Отдельный метод, а не прямой `_run`, чтобы сценарии не зависели от
        внутренней сигнатуры обёртки.
        """

        return self._run(args, timeout=timeout)

    def exec(
        self,
        pod: str,
        command: Sequence[str],
        *,
        container: str | None = None,
        namespace: str | None = None,
        timeout: float | None = None,
    ) -> str:
        return self._run(
            exec_argv(
                namespace=self.namespace if namespace is None else namespace,
                context=self.context,
                pod=pod,
                command=command,
                container=container,
            ),
            timeout=timeout,
        ).strip()

    def get_pods(self, selector: str, *, namespace: str | None = None) -> list[Pod]:
        args = self.base(namespace) + ["get", "pods", "-l", selector, "-o", "json"]
        payload = json.loads(self._run(args) or '{"items": []}')
        return [pod_json_to_pod(item) for item in payload.get("items", [])]

    def _all_pods_items(self, selector: str = "") -> list[dict]:
        args = [self.kubectl]
        if self.context:
            args += ["--context", self.context]
        args += ["get", "pods", "-A", "-o", "json"]
        if selector:
            args += ["-l", selector]
        payload = json.loads(self._run(args) or '{"items": []}')
        return list(payload.get("items") or [])

    def get_pods_all_namespaces(self, selector: str = "") -> list[Pod]:
        """Поды всех namespace: drain и раскладка считают копии вместе.

        `-n` здесь не годится: копии варианта живут в разных namespace, а
        поды с одинаковым именем у них совпадают.
        """

        return [pod_json_to_pod(item) for item in self._all_pods_items(selector)]

    def stale_unknown_pods(self) -> list[Pod]:
        """Поды в состоянии `ContainerStatusUnknown` во всех namespace.

        Их оставляет остановка узла: контроллеры пересоздают поды, а старые
        висят в API, потому что kubelet остановленной ВМ не подтвердил
        удаление. За серию ячеек DNS-матрицы набрались сотни таких подов,
        поэтому чистка идёт по всем namespace, а не только по namespace
        стенда: в `kube-system` так же копятся старые поды Cilium и CoreDNS.
        """

        return [
            pod_json_to_pod(item)
            for item in self._all_pods_items()
            if _container_status_unknown(item)
        ]

    def node_zones(self) -> dict[str, str]:
        """Имя узла → зона. Нужно для проверки раскладки перед замером."""

        payload = json.loads(self._run(self.base() + ["get", "nodes", "-o", "json"]) or "{}")
        zones: dict[str, str] = {}
        for item in payload.get("items", []):
            name = item.get("metadata", {}).get("name", "")
            zone = (item.get("metadata", {}).get("labels") or {}).get(
                "topology.kubernetes.io/zone"
            )
            if name and zone:
                zones[name] = zone
        return zones

    def get_object(self, kind: str, name: str, *, namespace: str | None = None) -> dict:
        args = self.base(namespace) + ["get", kind, name, "-o", "json"]
        return json.loads(self._run(args))

    def list_objects(self, kind: str, *, namespace: str | None = None) -> list[dict]:
        """Список объектов вида `kind` в namespace или во всём кластере.

        `namespace=""` снимает `-n`: так ищутся cluster-scoped объекты (PV) или
        ресурсы всех namespace (PVC при проверке очистки копии).
        """

        args = self.base(namespace) + ["get", kind, "-o", "json"]
        payload = json.loads(self._run(args) or '{"items": []}')
        return list(payload.get("items") or [])

    def object_exists(self, kind: str, name: str, *, namespace: str | None = None) -> bool:
        try:
            self.get_object(kind, name, namespace=namespace)
        except LabError:
            return False
        return True

    def ensure_namespace(self, name: str) -> None:
        """Создать namespace, если его ещё нет.

        Helm-варианты создают namespace сами (`--create-namespace`), а CR
        valkey-operator применяется в namespace копии, который чарт оператора
        не создаёт: без этого `kubectl apply -n <namespace>-a` падает.
        """

        if self.object_exists("namespace", name, namespace=""):
            return
        args = kubectl_base(None, self.context) + ["create", "namespace", name]
        self._run(args)

    def delete_namespace(self, name: str, *, timeout_s: float = 180) -> None:
        """Удалить namespace и дождаться, пока он исчезнет из API."""

        args = kubectl_base(None, self.context) + [
            "delete",
            "namespace",
            name,
            "--ignore-not-found",
            f"--timeout={int(timeout_s)}s",
        ]
        self._run(args, timeout=timeout_s + 30)

    def ready(self) -> bool:
        """Отвечает ли API кластера: дешёвая проверка доступа перед сценарием."""

        try:
            self._run(self.base() + ["get", "--raw", "/readyz"])
            return True
        except LabError:
            return False

    def get_raw(self, path: str) -> str:
        """Прочитать путь API-сервера через `kubectl get --raw`."""

        return self._run(kubectl_base(None, self.context) + ["get", "--raw", path])

    def pod_metrics(
        self,
        pod: str,
        port: int,
        *,
        namespace: str | None = None,
        path: str = "metrics",
    ) -> str:
        """Снять `/metrics` с порта пода через proxy API-сервера.

        Не требует port-forward и работает, даже когда поды на других узлах;
        проксирует запрос сам API-сервер.
        """

        ns = self.namespace if namespace is None else namespace
        return self.get_raw(f"/api/v1/namespaces/{ns}/pods/{pod}:{port}/proxy/{path.lstrip('/')}")

    def delete_pods(
        self,
        pods: Sequence[str],
        *,
        wait: bool = False,
        grace: int | None = 0,
        force: bool = False,
        ignore_not_found: bool = False,
    ) -> None:
        if not pods:
            return
        args = self.base() + ["delete", "pod", *pods, f"--wait={'true' if wait else 'false'}"]
        if grace is not None:
            args.append(f"--grace-period={grace}")
        if force:
            args.append("--force")
        if ignore_not_found:
            args.append("--ignore-not-found")
        self._run(args)

    def delete_pod(
        self,
        pod: str,
        *,
        wait: bool = False,
        grace: int | None = 0,
        force: bool = False,
        ignore_not_found: bool = False,
    ) -> None:
        self.delete_pods(
            [pod],
            wait=wait,
            grace=grace,
            force=force,
            ignore_not_found=ignore_not_found,
        )

    def apply(self, path: str) -> str:
        return self._run(self.base() + ["apply", "-f", str(path)])

    def delete_file(self, path: str) -> str:
        return self._run(self.base() + ["delete", "-f", str(path), "--ignore-not-found"])

    def node_ready(self, node: str) -> bool:
        item = self.get_object("node", node)
        conditions = item.get("status", {}).get("conditions") or []
        return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)

    def drain(self, node: str, *, timeout_s: float = 120) -> tuple[bool, str]:
        """Вытеснить поды с узла и вернуть (получилось, вывод).

        Узел остаётся в `cordon` при любом исходе: снимает `uncordon`, а
        сценарий делает это в `finally`. Ненулевой код kubectl — не исключение,
        потому что остановка на PDB или таймауте здесь ожидаемый результат.
        """

        args = kubectl_base(None, self.context) + [
            "drain",
            node,
            "--ignore-daemonsets",
            "--delete-emptydir-data",
            f"--timeout={int(timeout_s)}s",
        ]
        try:
            output = self._run(args, timeout=timeout_s + 30)
        except (LabError, subprocess.TimeoutExpired) as exc:
            return False, str(exc)
        return True, output.strip()

    def uncordon(self, node: str) -> None:
        self._run(kubectl_base(None, self.context) + ["uncordon", node])

    def cordon(self, node: str) -> None:
        self._run(kubectl_base(None, self.context) + ["cordon", node])

    def logs(
        self,
        pod: str,
        *,
        container: str | None = None,
        namespace: str | None = None,
        timestamps: bool = True,
        since_time: str | None = None,
        tail_lines: int | None = None,
        timeout: float | None = None,
    ) -> str:
        """Логи контейнера пода: нужны метки Sentinel +try-failover/+switch-master."""

        args = self.base(namespace) + ["logs", pod]
        if container:
            args += ["-c", container]
        if timestamps:
            args += ["--timestamps=true"]
        if since_time:
            args += [f"--since-time={since_time}"]
        if tail_lines:
            args += [f"--tail={tail_lines}"]
        return self._run(args, timeout=timeout)

    def node_taints(self, node: str) -> list[str]:
        """Ключи taint-ов узла: по ним видно, вернулся ли узел в рабочее состояние."""

        item = self.get_object("node", node)
        taints = item.get("spec", {}).get("taints") or []
        return sorted(str(taint["key"]) for taint in taints if taint.get("key"))

    def remove_node_taints(self, node: str, keys: Sequence[str]) -> list[str]:
        """Снять перечисленные taint-и узла и вернуть реально снятые ключи.

        `kubectl taint nodes <node> <key>-` снимает taint по ключу, но на
        отсутствующем ключе завершается ошибкой. Поэтому сначала читается
        список taint-ов узла, и команда идёт только по тем, что есть.
        """

        present = set(self.node_taints(node))
        removed: list[str] = []
        for key in dict.fromkeys(keys):
            if key not in present:
                continue
            self._run(kubectl_base(None, self.context) + ["taint", "nodes", node, f"{key}-"])
            removed.append(key)
        return removed

    def helm(self, *args: str) -> str:
        return self._run([self.helm_bin, *args])

    def wait_pods_ready(
        self,
        selector: str,
        *,
        timeout_s: float = 300,
        expected: int | None = None,
        namespace: str | None = None,
    ) -> list[Pod]:
        """Дождаться Ready всех подов; `expected` — сколько их должно быть.

        Проверять только «все существующие поды Ready» мало: StatefulSet
        создаёт поды по одному, и первый же Ready под проходит проверку,
        пока остальные ещё не появились. Установка тогда фиксирует половину
        варианта как готовый стенд. `namespace` нужен аддонам в `kube-system`.
        """

        deadline = time.monotonic() + timeout_s
        while True:
            pods = self.get_pods(selector, namespace=namespace)
            enough = expected is None or len(pods) >= expected
            if pods and enough and all(p.ready for p in pods):
                return pods
            if time.monotonic() > deadline:
                state = ", ".join(f"{p.name}={p.phase}/{p.ready}" for p in pods)
                raise LabError(f"поды {selector!r} не стали Ready за {timeout_s:.0f} с: {state}")
            time.sleep(2)

    def port_forward_argv(
        self, pod: str, local_port: int, remote_port: int, *, namespace: str | None = None
    ) -> list[str]:
        return self.base(namespace) + [
            "port-forward",
            f"pod/{pod}",
            f"{local_port}:{remote_port}",
        ]

    @contextmanager
    def port_forward(self, pod: str, remote_port: int, *, timeout_s: float = 30) -> Iterator[int]:
        """Локальный порт к поду.

        Живёт до выхода из контекста; при удалении пода туннель рвётся, и это
        ожидаемо — сценарий поднимает новый туннель к новому мастеру.
        """

        forward = self.open_port_forward(pod, remote_port, timeout_s=timeout_s)
        try:
            yield forward.local_port
        finally:
            forward.close()

    def open_port_forward(
        self, pod: str, remote_port: int, *, timeout_s: float = 30
    ) -> PortForward:
        """То же, но без контекста: владелец закрывает сам (`RedisFactory`)."""

        local_port = free_port()
        process = subprocess.Popen(
            self.port_forward_argv(pod, local_port, remote_port),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        forward = PortForward(pod=pod, local_port=local_port, remote_port=remote_port, process=process)
        try:
            _wait_port(local_port, timeout_s)
        except LabError:
            forward.close()
            raise
        return forward

    def wait_pod_ready(self, name: str, *, timeout_s: float = 300) -> Pod:
        deadline = time.monotonic() + timeout_s
        while True:
            pod = pod_json_to_pod(self.get_object("pod", name))
            if pod.ready:
                return pod
            if time.monotonic() > deadline:
                raise LabError(f"под {name} не стал Ready за {timeout_s:.0f} с ({pod.phase})")
            time.sleep(2)


def _wait_port(port: int, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(1)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise LabError(f"port-forward не поднялся на порту {port} за {timeout_s:.0f} с")
