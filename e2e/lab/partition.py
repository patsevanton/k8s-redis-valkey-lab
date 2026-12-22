"""Сетевой partition и деградация: writer в поде, снимки и разбор результата.

Клиент должен жить внутри pod network: writer через `kubectl port-forward`
идёт мимо `tc`/iptables в network namespace пода и не увидит разрыв зоны.
Поэтому на каждую зону поднимается отдельный под-проба с `redis-cli`, а
непрерывная запись идёт shell-циклом внутри него.

Снимок состояния собирается через `kubectl exec` в поды данных, Sentinel и
пробы: `INFO replication`, `SENTINEL get-master-addr-by-name`/`ckquorum`,
`CLUSTER INFO`/`CLUSTER SHARDS`/`CLUSTER NODES`. Все запросы к поду идут в
его network namespace; локальный loopback при этом остаётся доступен, поэтому
снимок видит состояние даже у отрезанной зоны.
"""

from __future__ import annotations

import ipaddress
import shlex
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

from .cluster import Kube
from .models import LabError, Node, Pod
from .parsing import (
    overlapping_slots,
    parse_ckquorum,
    parse_ckquorum_usable,
    parse_cluster_info,
    parse_cluster_node_lines,
    parse_info,
    parse_sentinel_master,
)
from .rpo import Loss, measure
from .workload import key_prefix_for

STOP_FILE = "/tmp/e2e-network-partition.stop"
LOG_FILE = "/tmp/e2e-network-partition.log"
ERR_FILE = "/tmp/e2e-network-partition.err"
PID_FILE = "/tmp/e2e-network-partition.pid"


# --- Ключи и потеря ---------------------------------------------------------


def partition_run_prefix(copy: str | None, run_id: str) -> str:
    """Общий префикс ключей одного прохода: `{lab}:k:partition:<run_id>:`."""

    return f"{key_prefix_for(copy)}partition:{run_id}:"


def partition_key_prefix(
    copy: str | None, run_id: str, zone: str, mode: str
) -> str:
    """Префикс ключей зоны и режима; хеш-тег копии сохранён для слота."""

    return f"{partition_run_prefix(copy, run_id)}{zone}:{mode}:k:"


@dataclass(frozen=True)
class PartitionLoss:
    confirmed_by_zone: dict[str, int]
    present_by_zone: dict[str, int]
    lost_by_zone: dict[str, int]
    missing_seq_by_zone: dict[str, int | None]
    confirmed_total: int
    present_total: int
    lost_total: int
    max_missing_seq: int | None

    def within(self, limit: int) -> bool:
        return self.lost_total <= limit


def parse_partition_key(
    key: str, *, run_prefix: str, mode: str
) -> tuple[str, int] | None:
    """Ключ `...:<zone>:<mode>:k:<seq>` → (зона, seq)."""

    if not key.startswith(run_prefix):
        return None
    parts = key[len(run_prefix) :].split(":")
    if len(parts) < 4 or parts[1] != mode or parts[2] != "k":
        return None
    if not parts[0] or not parts[3].isdigit():
        return None
    return parts[0], int(parts[3])


def read_present_by_zone(
    kube: Kube,
    nodes: Iterable[Node],
    *,
    run_prefix: str,
    zones: Sequence[str],
    mode: str,
) -> dict[str, set[int]]:
    """Прочитать оставшиеся ключи зон со всех мастеров после восстановления."""

    import redis as redis_py

    found: dict[str, set[int]] = {zone: set() for zone in zones}
    seen_pods: set[str] = set()
    for node in nodes:
        if node.pod in seen_pods:
            continue
        seen_pods.add(node.pod)
        with kube.port_forward(node.pod, node.port) as local_port:
            client = redis_py.Redis(
                host="127.0.0.1",
                port=local_port,
                socket_timeout=10,
                decode_responses=True,
            )
            try:
                for key in client.scan_iter(match=f"{run_prefix}*", count=1000):
                    if not isinstance(key, str):
                        continue
                    parsed = parse_partition_key(key, run_prefix=run_prefix, mode=mode)
                    if parsed is None:
                        continue
                    zone, seq = parsed
                    found.setdefault(zone, set()).add(seq)
            finally:
                client.close()
    return found


def measure_partition_loss(
    confirmed: dict[str, Iterable[int]],
    present: dict[str, Iterable[int]],
) -> PartitionLoss:
    """Потеря подтверждённых записей по каждой зоне и суммарно."""

    zones = sorted(set(confirmed) | set(present))
    confirmed_limits: dict[str, int] = {}
    present_limits: dict[str, int] = {}
    lost_by_zone: dict[str, int] = {}
    missing_by_zone: dict[str, int | None] = {}
    losses: list[Loss] = []
    for zone in zones:
        confirmed_set = {seq for seq in confirmed.get(zone, ()) if seq > 0}
        confirmed_max = max(confirmed_set, default=0)
        loss = measure(confirmed_max, present.get(zone, ()))
        confirmed_limits[zone] = loss.confirmed_max
        present_limits[zone] = loss.present_max
        lost_by_zone[zone] = loss.lost
        missing_by_zone[zone] = loss.max_missing_seq
        losses.append(loss)
    missing_seqs = [loss.max_missing_seq for loss in losses if loss.max_missing_seq is not None]
    return PartitionLoss(
        confirmed_by_zone=confirmed_limits,
        present_by_zone=present_limits,
        lost_by_zone=lost_by_zone,
        missing_seq_by_zone=missing_by_zone,
        confirmed_total=sum(confirmed_limits.values()),
        present_total=sum(present_limits.values()),
        lost_total=sum(lost_by_zone.values()),
        max_missing_seq=max(missing_seqs) if missing_seqs else None,
    )


# --- Writer внутри пода -----------------------------------------------------


def sentinel_auth_tokens(variant: Any) -> list[str]:
    tokens = ["--no-auth-warning"]
    spec = variant.spec
    if spec.sentinel_user:
        tokens += ["--user", spec.sentinel_user]
    auth = variant.sentinel_password()
    if auth:
        tokens += ["-a", auth]
    return tokens


def seeds_string(seeds: Sequence[tuple[str, int]]) -> str:
    return " ".join(f"{host}:{port}" for host, port in seeds)


def _redis_function(name: str, tokens: Sequence[str]) -> str:
    quoted = " ".join(shlex.quote(token) for token in ["redis-cli", "--raw", *tokens])
    return "\n".join(
        [
            f"{name}() {{",
            "  host=$1",
            "  port=$2",
            "  timeout_s=$3",
            "  shift 3",
            f'  timeout "$timeout_s" {quoted} -h "$host" -p "$port" "$@"',
            "}",
        ]
    )


def writer_script(
    *,
    kind: str,
    zone: str,
    key_prefix: str,
    sentinel_seeds: Sequence[tuple[str, int]] = (),
    data_seeds: Sequence[tuple[str, int]] = (),
    master_group: str = "",
    sentinel_auth_tokens: Sequence[str] = (),
    wait_replicas: int = 1,
    wait_timeout_ms: int = 1000,
    write_interval_s: float = 0.2,
    discovery_timeout_s: float = 1.0,
    command_timeout_s: float = 2.0,
    stop_file: str = STOP_FILE,
    log_file: str = LOG_FILE,
) -> str:
    """POSIX sh-цикл записи внутри пода-пробы.

    Каждая итерация: найти мастера (Sentinel или любой узел кластера),
    выполнить `SET`, `WAIT` и `GET` на одном соединении, записать плоскую
    строку в лог. `seq` растёт только после подтверждённого `SET`+`WAIT`+`GET`,
    поэтому подтверждённый префикс зоны непрерывен. Файл остановки проверяется
    на каждом шаге, так что writer останавливается без `kill` по таймауту.

    `wait_replicas` по умолчанию 1, а не `variant.wait_replicas()`: при
    разрыве одной зоны у Sentinel-варианта с тремя подами данных на живой
    стороне остаются мастер и одна реплика, и `WAIT 2` не подтвердится уже
    никогда. Для сценария важно, чтобы запись на живой стороне продолжалась
    и была подтверждена хотя бы одной репликой.
    """

    if kind not in {"sentinel", "cluster"}:
        raise ValueError(f"неизвестный вид варианта: {kind!r}")
    if kind == "sentinel" and not sentinel_seeds:
        raise ValueError("для Sentinel нужны адреса Sentinel")
    if kind == "cluster" and not data_seeds:
        raise ValueError("для кластера нужны адреса подов данных")

    # Пароль Sentinel (ACL-пользователь официального чарта) передаётся только
    # discovery-клиенту. Клиент данных к порту мастера идёт без этих учётных
    # данных: у данных свой auth, и чужой пароль превращал бы каждую запись
    # в NOPERM/NOAUTH.
    sentinel_fn = _redis_function("redis_sentinel", sentinel_auth_tokens)
    data_fn = _redis_function("redis_data", ["--no-auth-warning"])
    cluster_fn = _redis_function("redis_cluster", ["--no-auth-warning", "-c"])
    lines = [
        "#!/bin/sh",
        f"STOP_FILE={shlex.quote(stop_file)}",
        f"LOG_FILE={shlex.quote(log_file)}",
        f"ZONE={shlex.quote(zone)}",
        f"KIND={shlex.quote(kind)}",
        f"KEY_PREFIX={shlex.quote(key_prefix)}",
        f"SENTINEL_SEEDS={shlex.quote(seeds_string(sentinel_seeds))}",
        f"DATA_SEEDS={shlex.quote(seeds_string(data_seeds))}",
        f"GROUP={shlex.quote(master_group)}",
        f"WAIT_REPLICAS={int(wait_replicas)}",
        f"WAIT_TIMEOUT_MS={int(wait_timeout_ms)}",
        f"WRITE_INTERVAL_S={write_interval_s}",
        f"DISCOVERY_TIMEOUT_S={discovery_timeout_s}",
        f"CMD_TIMEOUT_S={command_timeout_s}",
        sentinel_fn,
        data_fn,
        cluster_fn,
        r"""flat() {
  printf '%s' "$1" | tr -d '\r' | tr '\n|' '~/'
}
log_attempt() {
  ts=$1
  seq=$2
  master=$3
  status=$4
  set_resp=$5
  wait_resp=$6
  get_resp=$7
  rc=$8
  hint=$9
  printf 'E2E|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s\n' \
    "$ZONE" "$ts" "$seq" "$(flat "$master")" "$status" \
    "$(flat "$set_resp")" "$(flat "$wait_resp")" "$(flat "$get_resp")" "$rc" "$hint" >> "$LOG_FILE"
}
seq=1
while [ ! -f "$STOP_FILE" ]; do
  ts=$(date +%s.%N)
  master='-'
  status='error'
  set_resp='-'
  wait_resp='-'
  get_resp='-'
  rc=0
  hint='-'
  target='-'
  key="${KEY_PREFIX}${seq}"
  value="${seq}|${ZONE}|${ts}"

  if [ "$KIND" = 'sentinel' ]; then
    found=0
    mh=''
    mp=''
    for seed in $SENTINEL_SEEDS; do
      h=${seed%%:*}
      p=${seed##*:}
      out=$(redis_sentinel "$h" "$p" "$DISCOVERY_TIMEOUT_S" \
        SENTINEL get-master-addr-by-name "$GROUP" 2>/dev/null)
      drc=$?
      if [ "$drc" -ne 0 ]; then continue; fi
      mh=$(printf '%s\n' "$out" | sed -n '1p' | tr -d '\r')
      mp=$(printf '%s\n' "$out" | sed -n '2p' | tr -d '\r')
      case "$mp" in ''|*[!0-9]*) continue ;; esac
      case "$mh" in ''|' '*|*' '*) continue ;; esac
      target="$mh:$mp"
      found=1
      break
    done
    if [ "$found" -ne 1 ]; then
      hint='discovery'
      log_attempt "$ts" "$seq" '-' '-' '-' '-' 0 "$hint"
      sleep "$WRITE_INTERVAL_S"
      continue
    fi
    master="$target"
    out=$(printf 'SET %s %s\nWAIT %s %s\nGET %s\n' \
      "$key" "$value" "$WAIT_REPLICAS" "$WAIT_TIMEOUT_MS" "$key" | \
      redis_data "$mh" "$mp" "$CMD_TIMEOUT_S" 2>&1)
    rc=$?
  else
    found=0
    for seed in $DATA_SEEDS; do
      h=${seed%%:*}
      p=${seed##*:}
      out=$(printf 'SET %s %s\nWAIT %s %s\nGET %s\n' \
        "$key" "$value" "$WAIT_REPLICAS" "$WAIT_TIMEOUT_MS" "$key" | \
        redis_cluster "$h" "$p" "$CMD_TIMEOUT_S" 2>&1)
      rc=$?
      out=$(printf '%s\n' "$out" | sed '/^-> Redirected to slot /d')
      if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
        target="$h:$p"
        found=1
        break
      fi
    done
    if [ "$found" -ne 1 ]; then
      if [ "$rc" -eq 124 ]; then hint='timeout'; else hint='discovery'; fi
      log_attempt "$ts" "$seq" '-' '-' '-' '-' "$rc" "$hint"
      sleep "$WRITE_INTERVAL_S"
      continue
    fi
    master="$target"
  fi

  set_resp=$(printf '%s\n' "$out" | sed -n '1p' | tr -d '\r')
  wait_resp=$(printf '%s\n' "$out" | sed -n '2p' | tr -d '\r')
  get_resp=$(printf '%s\n' "$out" | sed -n '3p' | tr -d '\r')
  status='error'
  if [ "$rc" -eq 0 ] && [ "$set_resp" = 'OK' ]; then
    case "$wait_resp" in
      ''|*[!0-9]*) ;;
      *)
        if [ "$wait_resp" -ge "$WAIT_REPLICAS" ]; then
          if [ "$get_resp" = "$value" ]; then
            status='confirmed'
          else
            status='mismatch'
          fi
        else
          status='wait_short'
        fi
        ;;
    esac
  fi
  log_attempt "$ts" "$seq" "$master" "$status" "$set_resp" "$wait_resp" "$get_resp" "$rc" "$hint"
  if [ "$status" = 'confirmed' ]; then
    seq=$((seq + 1))
  fi
  sleep "$WRITE_INTERVAL_S"
done
""",
    ]
    return "\n".join(lines)


class PodWriter:
    """Фоновый writer внутри отдельного пода-пробы."""

    def __init__(
        self,
        kube: Kube,
        *,
        pod: str,
        zone: str,
        script: str,
    ) -> None:
        self.kube = kube
        self.pod = pod
        self.zone = zone
        self.script = script

    def start(self) -> None:
        command = (
            f"rm -f {shlex.quote(STOP_FILE)} {shlex.quote(LOG_FILE)} "
            f"{shlex.quote(ERR_FILE)} {shlex.quote(PID_FILE)}; "
            f"nohup sh -c {shlex.quote(self.script)} > {shlex.quote(ERR_FILE)} 2>&1 & "
            f"echo $! > {shlex.quote(PID_FILE)}"
        )
        self.kube.exec(self.pod, ["sh", "-c", command], timeout=30)

    def wait_started(self, *, timeout_s: float = 30.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() <= deadline:
            try:
                if self.read_log().strip():
                    return
            except LabError:
                pass
            time.sleep(0.5)
        detail = ""
        try:
            detail = self.kube.exec(
                self.pod,
                ["sh", "-c", f"cat {shlex.quote(ERR_FILE)} 2>/dev/null || true"],
                timeout=15,
            )
        except LabError:
            pass
        suffix = f": {detail[-300:]}" if detail else ""
        raise LabError(
            f"writer в поде {self.pod} не начал писать за {timeout_s:.0f} с{suffix}"
        )

    def read_log(self) -> str:
        return self.kube.exec(
            self.pod,
            ["sh", "-c", f"cat {shlex.quote(LOG_FILE)} 2>/dev/null || true"],
            timeout=15,
        )

    def attempts(self) -> list[Attempt]:
        return parse_writer_log(self.read_log())

    def stop_and_read(self, *, timeout_s: float = 20.0) -> str:
        """Остановить цикл, дождаться выхода и вернуть лог."""

        stop = shlex.quote(STOP_FILE)
        log = shlex.quote(LOG_FILE)
        pid = shlex.quote(PID_FILE)
        command = (
            f"touch {stop}; "
            "i=0; "
            "while [ $i -lt 100 ]; do "
            f"pid=$(cat {pid} 2>/dev/null); "
            "if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then "
            "sleep 0.2; i=$((i + 1)); "
            "else break; fi; "
            "done; "
            f"cat {log} 2>/dev/null || true"
        )
        return self.kube.exec(
            self.pod, ["sh", "-c", command], timeout=timeout_s + 15
        )


@dataclass(frozen=True)
class Attempt:
    zone: str
    ts: float
    seq: int
    master: str
    status: str
    set_resp: str
    wait_resp: str
    get_resp: str
    rc: int
    error_hint: str
    error: str | None

    @property
    def confirmed(self) -> bool:
        return self.status == "confirmed"


def classify_attempt_error(
    *,
    status: str,
    set_resp: str,
    wait_resp: str,
    get_resp: str,
    rc: int,
    error_hint: str,
) -> str | None:
    """Ошибка writer → короткая метка для отчёта."""

    if status == "confirmed":
        return None
    if error_hint and error_hint != "-":
        return error_hint
    if status == "wait_short":
        return "WAIT"
    if status == "mismatch":
        return "MISMATCH"
    text = f"{set_resp} {wait_resp} {get_resp}".upper()
    for marker in (
        "READONLY",
        "CLUSTERDOWN",
        "MOVED",
        "ASK",
        "TRYAGAIN",
        "LOADING",
        "NOAUTH",
        "NOPERM",
    ):
        if marker in text:
            return marker
    if rc == 124 or "TIMED OUT" in text or "TIMEOUT" in text:
        return "timeout"
    if (
        rc != 0
        or "COULD NOT CONNECT" in text
        or "CONNECTION" in text
        or "BROKEN PIPE" in text
        or "ECONNREFUSED" in text
    ):
        return "connection"
    if status == "error":
        return "other"
    return None


def parse_writer_log(text: str) -> list[Attempt]:
    """Разобрать лог writer-цикла. Битые строки пропускаются."""

    attempts: list[Attempt] = []
    for line in text.splitlines():
        if not line.startswith("E2E|"):
            continue
        parts = line.split("|")
        if len(parts) != 11 or parts[0] != "E2E":
            continue
        _, zone, ts_s, seq_s, master, status, set_resp, wait_resp, get_resp, rc_s, hint = parts
        try:
            ts = float(ts_s)
            seq = int(seq_s)
            rc = int(rc_s)
        except ValueError:
            continue
        error = classify_attempt_error(
            status=status,
            set_resp=set_resp,
            wait_resp=wait_resp,
            get_resp=get_resp,
            rc=rc,
            error_hint=hint,
        )
        attempts.append(
            Attempt(
                zone=zone,
                ts=ts,
                seq=seq,
                master=master,
                status=status,
                set_resp=set_resp,
                wait_resp=wait_resp,
                get_resp=get_resp,
                rc=rc,
                error_hint=hint,
                error=error,
            )
        )
    return attempts


def summarize_writer_attempts(attempts: Sequence[Attempt]) -> dict[str, Any]:
    """Свод writer по зонам: подтверждения, ошибки, SET/GET."""

    by_zone: dict[str, list[Attempt]] = {}
    for attempt in attempts:
        by_zone.setdefault(attempt.zone, []).append(attempt)

    def zone_stats(items: list[Attempt]) -> dict[str, Any]:
        confirmed = [item for item in items if item.confirmed]
        errors = Counter(item.error for item in items if item.error)
        confirmed_seqs = {item.seq for item in confirmed}
        first_ts = min((item.ts for item in items), default=None)
        last_ts = max((item.ts for item in items), default=None)
        duration = (last_ts - first_ts) if first_ts is not None and last_ts is not None else 0.0
        return {
            "attempts": len(items),
            "set_ok": sum(1 for item in items if item.set_resp == "OK"),
            "confirmed": len(confirmed),
            "confirmed_max": max(confirmed_seqs, default=0),
            "confirm_rate_per_s": round(len(confirmed) / duration, 2) if duration > 0 else 0.0,
            "gets_ok": len(confirmed),
            "gets_mismatch": sum(1 for item in items if item.status == "mismatch"),
            "errors": dict(sorted(errors.items())),
            "first_ts": first_ts,
            "last_ts": last_ts,
            "duration_s": round(duration, 3),
        }

    per_zone = {zone: zone_stats(by_zone.get(zone, [])) for zone in sorted(by_zone)}
    confirmed_by_zone = {
        zone: {item.seq for item in items if item.confirmed}
        for zone, items in by_zone.items()
    }
    errors = Counter(item.error for item in attempts if item.error)
    if attempts:
        first_ts = min(item.ts for item in attempts)
        last_ts = max(item.ts for item in attempts)
        duration = max(0.0, last_ts - first_ts)
    else:
        duration = 0.0
    confirmed_total = sum(1 for item in attempts if item.confirmed)
    return {
        "attempts": len(attempts),
        "writes_set_ok": sum(1 for item in attempts if item.set_resp == "OK"),
        "writes_confirmed": confirmed_total,
        "write_rate_per_s": round(confirmed_total / duration, 2) if duration > 0 else 0.0,
        "gets_ok": sum(1 for item in attempts if item.confirmed),
        "gets_mismatch": sum(1 for item in attempts if item.status == "mismatch"),
        "errors": dict(sorted(errors.items())),
        "duration_s": round(duration, 3),
        "zones": per_zone,
        "confirmed_by_zone": confirmed_by_zone,
    }


def first_confirmed_after(
    attempts: Iterable[Attempt], *, timestamp: float
) -> dict[str, float]:
    """Для каждой зоны — первое подтверждение записи после момента выпуска."""

    first: dict[str, float] = {}
    for attempt in attempts:
        if not attempt.confirmed or attempt.ts < timestamp:
            continue
        current = first.get(attempt.zone)
        if current is None or attempt.ts < current:
            first[attempt.zone] = attempt.ts
    return first


# --- Снимки состояния -------------------------------------------------------


@dataclass(frozen=True)
class InfoObservation:
    pod: str
    zone: str
    role: str = "unknown"
    master_link_status: str | None = None
    master_host: str | None = None
    master_port: int | None = None
    connected_slaves: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class SentinelObservation:
    pod: str
    zone: str
    master_address: str | None = None
    usable: int | None = None
    ckquorum_ok: bool | None = None
    error: str | None = None


@dataclass(frozen=True)
class ClusterObservation:
    pod: str
    zone: str
    cluster_state: str | None = None
    slots_assigned: int | None = None
    slots_fail: int | None = None
    known_nodes: int | None = None
    masters: tuple[str, ...] = ()
    conflicts: int = 0
    shards: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ProbeObservation:
    zone: str
    pod: str
    sentinel_answers: dict[str, str | None] = field(default_factory=dict)
    cluster_masters: tuple[str, ...] = ()
    cluster_conflicts: int = 0
    error: str | None = None


@dataclass(frozen=True)
class NetworkSnapshot:
    ts: float
    phase: str
    kind: str
    info: tuple[InfoObservation, ...] = ()
    sentinels: tuple[SentinelObservation, ...] = ()
    cluster: tuple[ClusterObservation, ...] = ()
    probes: tuple[ProbeObservation, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _zone_of(zones: dict[str, str], pod: Pod) -> str:
    return zones.get(pod.node, "")


def _split_marked(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("__") and stripped.endswith("__") and len(stripped) > 4:
            name = stripped[2:-2]
            if name.isupper():
                current = name
                sections.setdefault(current, [])
                continue
        if current is not None:
            sections.setdefault(current, []).append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def _marked_shell(commands: Sequence[tuple[str, Sequence[str]]]) -> list[str]:
    parts: list[str] = []
    for marker, argv in commands:
        parts.append(f"printf '\\n__{marker}__\\n'")
        parts.append(shlex.join(argv) + " 2>&1")
    parts.append("printf '\\n__END__\\n'")
    return ["sh", "-c", "; ".join(parts)]


def _int(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _data_cli(port: int, *args: str) -> list[str]:
    return ["redis-cli", "--no-auth-warning", "-p", str(port), *args]


def _collect_data(
    variant: Any,
    pod: Pod,
    zone: str,
    timeout: float,
) -> tuple[InfoObservation, ClusterObservation | None]:
    spec = variant.spec
    commands: list[tuple[str, Sequence[str]]] = [
        ("INFO", _data_cli(spec.data_port, "INFO", "replication"))
    ]
    if spec.kind == "cluster":
        commands += [
            ("CINFO", _data_cli(spec.data_port, "CLUSTER", "INFO")),
            ("CNODES", _data_cli(spec.data_port, "CLUSTER", "NODES")),
            ("CSHARDS", _data_cli(spec.data_port, "CLUSTER", "SHARDS")),
        ]
    try:
        output = variant.kube.exec(
            pod.name,
            _marked_shell(commands),
            container=spec.data_container,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 — под может быть недоступен
        info = InfoObservation(pod=pod.name, zone=zone, error=str(exc))
        cluster = (
            ClusterObservation(pod=pod.name, zone=zone, error=str(exc))
            if spec.kind == "cluster"
            else None
        )
        return info, cluster

    sections = _split_marked(output)
    replication = parse_info(sections.get("INFO", "")).get("replication", {})
    error = None
    if not replication:
        error = (sections.get("INFO") or "пустой INFO replication")[:300]
    raw_role = str(replication.get("role") or "").lower()
    role = "master" if raw_role == "master" else "replica" if raw_role in {
        "slave",
        "replica",
    } else "unknown"
    info = InfoObservation(
        pod=pod.name,
        zone=zone,
        role=role,
        master_link_status=replication.get("master_link_status"),
        master_host=replication.get("master_host"),
        master_port=_int(replication.get("master_port")),
        connected_slaves=_int(replication.get("connected_slaves")),
        error=error,
    )
    if spec.kind != "cluster":
        return info, None
    cinfo_text = sections.get("CINFO", "")
    cinfo = parse_cluster_info(cinfo_text)
    cnodes_text = sections.get("CNODES", "")
    try:
        lines = parse_cluster_node_lines(cnodes_text)
        conflicts = len(
            overlapping_slots((node.node_id, slots) for node, slots in lines)
        )
        masters = tuple(
            sorted(
                f"{node.ip}:{node.port}"
                for node, _ in lines
                if node.role == "master"
            )
        )
    except Exception:  # noqa: BLE001 — частичный вывод во время отказа
        conflicts = 0
        masters = ()
    cluster_error = None
    if not cinfo:
        cluster_error = (cinfo_text or "пустой CLUSTER INFO")[:300]
    elif error is None and not cnodes_text:
        cluster_error = "пустой CLUSTER NODES"
    shards = sections.get("CSHARDS")
    if shards and len(shards) > 8000:
        shards = shards[:8000] + "\n...обрезано"
    cluster = ClusterObservation(
        pod=pod.name,
        zone=zone,
        cluster_state=cinfo.get("cluster_state"),
        slots_assigned=_int(cinfo.get("cluster_slots_assigned")),
        slots_fail=_int(cinfo.get("cluster_slots_fail")),
        known_nodes=_int(cinfo.get("cluster_known_nodes")),
        masters=masters,
        conflicts=conflicts,
        shards=shards,
        error=cluster_error,
    )
    return info, cluster


def _collect_sentinel(
    variant: Any,
    target: Any,
    zone: str,
    timeout: float,
) -> SentinelObservation:
    group = str(variant.spec.master_group)
    commands = [
        (
            "MASTER",
            variant.sentinel_command(
                "SENTINEL", "get-master-addr-by-name", group
            ),
        ),
        ("CKQUORUM", variant.sentinel_command("SENTINEL", "ckquorum", group)),
    ]
    try:
        output = variant.kube.exec(
            target.pod,
            _marked_shell(commands),
            container=target.container,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        return SentinelObservation(pod=target.pod, zone=zone, error=str(exc))
    sections = _split_marked(output)
    address: str | None = None
    error: str | None = None
    try:
        host, port = parse_sentinel_master(sections.get("MASTER", ""))
        address = f"{host}:{port}"
    except ValueError as exc:
        error = str(exc)
    ckq = sections.get("CKQUORUM", "")
    return SentinelObservation(
        pod=target.pod,
        zone=zone,
        master_address=address,
        usable=parse_ckquorum_usable(ckq),
        ckquorum_ok=parse_ckquorum(ckq) if ckq else False,
        error=error,
    )


def local_first(
    seeds: Sequence[tuple[str, str, int]], zone: str
) -> list[tuple[str, int]]:
    ordered = sorted(seeds, key=lambda item: (0 if item[1] == zone else 1, item[0], item[2]))
    return [(host, port) for host, _, port in ordered]


def _probe_sentinel(
    variant: Any,
    pod: str,
    zone: str,
    seeds: Sequence[tuple[str, int]],
    timeout: float,
) -> ProbeObservation:
    group = str(variant.spec.master_group)
    auth = " ".join(
        shlex.quote(token) for token in sentinel_auth_tokens(variant)
    )
    script = f"""
SEEDS={shlex.quote(seeds_string(seeds))}
for seed in $SEEDS; do
  h=${{seed%%:*}}
  p=${{seed##*:}}
  out=$(timeout 1 redis-cli --raw {auth} -h "$h" -p "$p" \
    SENTINEL get-master-addr-by-name {shlex.quote(group)} 2>&1)
  rc=$?
  host=$(printf '%s\\n' "$out" | sed -n '1p' | tr -d '\\r|')
  port=$(printf '%s\\n' "$out" | sed -n '2p' | tr -d '\\r|')
  msg=$(printf '%s' "$out" | tr -d '\\r' | tr '\\n|' '~/')
  printf 'E2EVIEW|%s|%s|%s|%s|%s\\n' "$seed" "$rc" "$host" "$port" "$msg"
done
"""
    try:
        output = variant.kube.exec(pod, ["sh", "-c", script], timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return ProbeObservation(zone=zone, pod=pod, error=str(exc))
    answers: dict[str, str | None] = {}
    errors: list[str] = []
    for line in output.splitlines():
        if not line.startswith("E2EVIEW|"):
            continue
        parts = line.split("|", 5)
        if len(parts) < 6:
            continue
        _, seed, rc_s, host, port, msg = parts
        valid = (
            rc_s == "0"
            and port.isdigit()
            and host
            and host.lower() not in {"nil", "(nil)", "null"}
        )
        answers[seed] = f"{host}:{port}" if valid else None
        if not valid:
            errors.append(f"{seed}: {msg[:120]}")
    return ProbeObservation(
        zone=zone,
        pod=pod,
        sentinel_answers=answers,
        error="; ".join(errors) or None,
    )


def _probe_cluster(
    variant: Any,
    pod: str,
    zone: str,
    seeds: Sequence[tuple[str, int]],
    timeout: float,
) -> ProbeObservation:
    script = f"""
SEEDS={shlex.quote(seeds_string(seeds))}
last='-'
for seed in $SEEDS; do
  h=${{seed%%:*}}
  p=${{seed##*:}}
  out=$(timeout 1 redis-cli --raw -h "$h" -p "$p" CLUSTER NODES 2>&1)
  rc=$?
  if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
    printf 'E2EVIEW|%s|ok\\n' "$seed"
    printf '%s\\n' "$out"
    exit 0
  fi
  last=$(printf '%s' "$out" | tr -d '\\r' | tr '\\n|' '~/')
done
printf 'E2EVIEW|-|error|%s\\n' "$last"
"""
    try:
        output = variant.kube.exec(pod, ["sh", "-c", script], timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return ProbeObservation(zone=zone, pod=pod, error=str(exc))
    lines = output.splitlines()
    if not lines or not lines[0].startswith("E2EVIEW|"):
        return ProbeObservation(zone=zone, pod=pod, error=output[:200])
    header = lines[0].split("|")
    if len(header) < 3 or header[2] != "ok":
        return ProbeObservation(
            zone=zone,
            pod=pod,
            error=(header[3] if len(header) > 3 else "нет ответа CLUSTER NODES")[:200],
        )
    try:
        parsed = parse_cluster_node_lines("\n".join(lines[1:]))
        conflicts = len(overlapping_slots((node.node_id, slots) for node, slots in parsed))
        masters = tuple(
            sorted(
                f"{node.ip}:{node.port}"
                for node, _ in parsed
                if node.role == "master"
            )
        )
    except Exception as exc:  # noqa: BLE001
        return ProbeObservation(zone=zone, pod=pod, error=str(exc))
    return ProbeObservation(
        zone=zone,
        pod=pod,
        cluster_masters=masters,
        cluster_conflicts=conflicts,
    )


def collect_snapshot(
    variant: Any,
    zones: dict[str, str],
    probe_pods: dict[str, str],
    *,
    phase: str,
    timeout: float = 8.0,
) -> NetworkSnapshot:
    """Собрать снимок состояния всех подов варианта и зон-проб."""

    started = time.time()
    spec = variant.spec
    data_pods = variant.data_pods()
    sentinel_targets = (
        list(variant.sentinel_targets())
        if spec.kind == "sentinel" and hasattr(variant, "sentinel_targets")
        else []
    )
    sentinel_pods_list = (
        list(variant.sentinel_pods())
        if spec.kind == "sentinel" and hasattr(variant, "sentinel_pods")
        else []
    )
    sentinel_pods_by_name = {pod.name: pod for pod in sentinel_pods_list}
    pods_by_name = {pod.name: pod for pod in [*data_pods, *sentinel_pods_list]}

    data_jobs = [(pod, _zone_of(zones, pod)) for pod in data_pods]
    sentinel_jobs = [
        (target, _zone_of(zones, pods_by_name[target.pod]) if target.pod in pods_by_name else "")
        for target in sentinel_targets
    ]

    sentinel_seeds: list[tuple[str, str, int]] = []
    for target in sentinel_targets:
        pod = sentinel_pods_by_name.get(target.pod)
        if pod is not None and pod.ip:
            sentinel_seeds.append((pod.ip, _zone_of(zones, pod), spec.sentinel_port))
    data_seeds: list[tuple[str, str, int]] = [
        (pod.ip, _zone_of(zones, pod), spec.data_port) for pod in data_pods if pod.ip
    ]
    probe_jobs = [(zone, pod) for zone, pod in sorted(probe_pods.items())]

    info_list: list[InfoObservation] = []
    cluster_list: list[ClusterObservation] = []
    sentinel_list: list[SentinelObservation] = []
    probe_list: list[ProbeObservation] = []

    def run_data(pod: Pod, zone: str) -> tuple[InfoObservation, ClusterObservation | None]:
        return _collect_data(variant, pod, zone, timeout)

    def run_sentinel(target: Any, zone: str) -> SentinelObservation:
        return _collect_sentinel(variant, target, zone, timeout)

    def run_probe(zone: str, pod: str) -> ProbeObservation:
        if spec.kind == "sentinel":
            return _probe_sentinel(
                variant,
                pod,
                zone,
                local_first(sentinel_seeds, zone),
                timeout,
            )
        return _probe_cluster(
            variant,
            pod,
            zone,
            local_first(data_seeds, zone),
            timeout,
        )

    with ThreadPoolExecutor(max_workers=max(4, len(data_jobs) + len(sentinel_jobs) + len(probe_jobs))) as pool:
        data_futures = [pool.submit(run_data, pod, zone) for pod, zone in data_jobs]
        sentinel_futures = [
            pool.submit(run_sentinel, target, zone) for target, zone in sentinel_jobs
        ]
        probe_futures = [
            pool.submit(run_probe, zone, pod) for zone, pod in probe_jobs
        ]
        for future in data_futures:
            info, cluster = future.result()
            info_list.append(info)
            if cluster is not None:
                cluster_list.append(cluster)
        for future in sentinel_futures:
            sentinel_list.append(future.result())
        for future in probe_futures:
            probe_list.append(future.result())

    info_list.sort(key=lambda item: (item.zone, item.pod))
    cluster_list.sort(key=lambda item: (item.zone, item.pod))
    sentinel_list.sort(key=lambda item: (item.zone, item.pod))
    probe_list.sort(key=lambda item: (item.zone, item.pod))
    return NetworkSnapshot(
        ts=started,
        phase=phase,
        kind=spec.kind,
        info=tuple(info_list),
        sentinels=tuple(sentinel_list),
        cluster=tuple(cluster_list),
        probes=tuple(probe_list),
    )


def summarize_snapshot(snapshot: NetworkSnapshot) -> dict[str, Any]:
    """Производные признаки снимка: мастера, репликация, split-brain."""

    masters = sorted({item.pod for item in snapshot.info if item.role == "master"})
    replicas = [item for item in snapshot.info if item.role == "replica"]
    replicas_up = sum(1 for item in replicas if item.master_link_status == "up")

    info_errors = [item for item in snapshot.info if item.error]
    sentinel_errors = [item for item in snapshot.sentinels if item.error]
    cluster_errors = [item for item in snapshot.cluster if item.error]
    sentinel_answers = sorted(
        {
            item.master_address
            for item in snapshot.sentinels
            if item.master_address is not None
        }
    )
    usable = [item.usable for item in snapshot.sentinels if item.usable is not None]
    quorum_min = min(usable) if usable else None
    sentinel_disagree = len(sentinel_answers) > 1
    ckquorum_ok_count = sum(
        1 for item in snapshot.sentinels if item.ckquorum_ok is True
    )

    cluster_states = {
        item.pod: item.cluster_state for item in snapshot.cluster if item.cluster_state
    }
    cluster_fail = any(state != "ok" for state in cluster_states.values())
    slots_fail_values = [
        item.slots_fail for item in snapshot.cluster if item.slots_fail is not None
    ]
    slots_assigned_values = [
        item.slots_assigned
        for item in snapshot.cluster
        if item.slots_assigned is not None
    ]
    conflicts_total = sum(item.conflicts for item in snapshot.cluster)
    cluster_master_sets = [
        item.masters for item in snapshot.cluster if item.masters
    ]
    cluster_view_disagree = len(set(cluster_master_sets)) > 1

    probe_views: dict[str, list[str]] = {}
    probe_errors: dict[str, str] = {}
    for probe in snapshot.probes:
        if snapshot.kind == "sentinel":
            answers = sorted(
                {
                    answer
                    for answer in probe.sentinel_answers.values()
                    if answer is not None
                }
            )
            probe_views[probe.zone] = answers
        else:
            probe_views[probe.zone] = sorted(probe.cluster_masters)
        if probe.error:
            probe_errors[probe.zone] = probe.error

    if snapshot.kind == "sentinel":
        split_brain = len(masters) > 1 or sentinel_disagree
    else:
        split_brain = conflicts_total > 0 or cluster_view_disagree
    distinct_probe_views = {
        tuple(view) for view in probe_views.values() if view
    }
    probe_multi_view = len(distinct_probe_views) > 1

    return {
        "ts": snapshot.ts,
        "phase": snapshot.phase,
        "info_total": len(snapshot.info),
        "info_error_count": len(info_errors),
        "sentinel_error_count": len(sentinel_errors),
        "cluster_error_count": len(cluster_errors),
        "probe_error_count": len(probe_errors),
        "masters": masters,
        "masters_count": len(masters),
        "replicas": len(replicas),
        "replicas_up": replicas_up,
        "sentinel_answers": sentinel_answers,
        "sentinel_disagree": sentinel_disagree,
        "sentinel_ckquorum_ok_count": ckquorum_ok_count,
        "quorum_min": quorum_min,
        "cluster_fail": cluster_fail,
        "cluster_states": cluster_states,
        "slots_fail_max": max(slots_fail_values) if slots_fail_values else None,
        "slots_assigned_min": min(slots_assigned_values)
        if slots_assigned_values
        else None,
        "conflicts_total": conflicts_total,
        "cluster_view_disagree": cluster_view_disagree,
        "split_brain": split_brain,
        "probe_views": probe_views,
        "probe_errors": probe_errors,
        "probe_multi_view": probe_multi_view,
    }


def replication_restored(
    summary: dict[str, Any],
    *,
    kind: str,
    expected_pods: int | None = None,
) -> bool:
    """Все поды на месте, роли известны, реплики догнали мастеров."""

    if summary.get("info_error_count", 0) > 0:
        return False
    total = int(summary.get("info_total") or 0)
    masters_count = int(summary.get("masters_count") or 0)
    replicas = int(summary.get("replicas") or 0)
    replicas_up = int(summary.get("replicas_up") or 0)
    if replicas < 1 or replicas_up != replicas:
        return False
    if expected_pods is not None and total != expected_pods:
        return False
    if total != masters_count + replicas:
        return False
    if kind == "sentinel":
        return masters_count == 1
    if expected_pods is not None and expected_pods % 2 == 0:
        return masters_count == expected_pods // 2
    return masters_count >= 1


def analyze_snapshots(snapshots: Sequence[NetworkSnapshot]) -> dict[str, Any]:
    """Свод по всем снимкам: максимумы, split-brain, восстановление."""

    if not snapshots:
        return {}
    summaries = [summarize_snapshot(snapshot) for snapshot in snapshots]
    quorums = [
        item["quorum_min"] for item in summaries if item["quorum_min"] is not None
    ]
    slot_fails = [
        item["slots_fail_max"]
        for item in summaries
        if item["slots_fail_max"] is not None
    ]
    assigned = [
        item["slots_assigned_min"]
        for item in summaries
        if item["slots_assigned_min"] is not None
    ]
    return {
        "summaries": summaries,
        "masters_max": max(item["masters_count"] for item in summaries),
        "split_brain_seen": any(item["split_brain"] for item in summaries),
        "sentinel_disagree_seen": any(
            item["sentinel_disagree"] for item in summaries
        ),
        "quorum_min": min(quorums) if quorums else None,
        "cluster_fail_seen": any(item["cluster_fail"] for item in summaries),
        "slots_fail_max": max(slot_fails) if slot_fails else None,
        "slots_assigned_min": min(assigned) if assigned else None,
        "conflicts_max": max(item["conflicts_total"] for item in summaries),
        "info_errors_max": max(item["info_error_count"] for item in summaries),
        "sentinel_errors_max": max(
            item["sentinel_error_count"] for item in summaries
        ),
        "cluster_errors_max": max(item["cluster_error_count"] for item in summaries),
        "probe_errors_max": max(item["probe_error_count"] for item in summaries),
        "probe_multi_view_seen": any(item["probe_multi_view"] for item in summaries),
        "final": summaries[-1],
        "baseline": summaries[0],
    }


def master_change_time(
    snapshots: Sequence[NetworkSnapshot],
    *,
    baseline: NetworkSnapshot | None = None,
    since: float | None = None,
) -> float | None:
    """Первый снимок, где набор мастеров или split-brain отличается от baseline.

    `baseline` передаётся явно, чтобы сравнивать не с первым снимком списка,
    если он снят уже во время отказа. `since` отсекает снимки до начала
    эксперимента.
    """

    if not snapshots:
        return None
    base = baseline if baseline is not None else snapshots[0]
    base_summary = summarize_snapshot(base)
    for snapshot in snapshots:
        if snapshot.ts <= base.ts:
            continue
        if since is not None and snapshot.ts < since:
            continue
        current = summarize_snapshot(snapshot)
        changed = current["masters"] != base_summary["masters"]
        if snapshot.kind == "sentinel":
            changed = changed or current["sentinel_disagree"] != base_summary[
                "sentinel_disagree"
            ]
        else:
            changed = changed or current["conflicts_total"] > base_summary[
                "conflicts_total"
            ]
            changed = changed or current["cluster_view_disagree"] != base_summary[
                "cluster_view_disagree"
            ]
        if changed:
            return snapshot.ts
    return None


def choose_isolated_zone(
    variant: Any,
    zones: dict[str, str],
    *,
    requested: str | None = None,
) -> str:
    """Зона, которую отрезаем от остальных.

    По умолчанию у Sentinel — зона текущего мастера (тогда возможен старый
    мастер в отрезанной зоне), у кластера — зона с большинством мастеров
    шардов, при равенстве — зона мастера шарда writer-ключа: именно так
    проверяется потеря кворума мастеров.
    """

    pods_by_name = {pod.name: pod for pod in variant.data_pods()}
    available = sorted({zone for zone in zones.values() if zone})
    if requested:
        if requested in available:
            return requested
        matches = [zone for zone in available if zone.endswith(f"-{requested}")]
        if len(matches) == 1:
            return matches[0]
        raise LabError(
            f"зона {requested!r} не найдена; доступные: {', '.join(available) or '—'}"
        )

    master_pods: list[str] = []
    try:
        master_pods = [node.pod for node in variant.masters()]
    except Exception:  # noqa: BLE001 — до установки топологии может не быть
        master_pods = []
    counts: Counter[str] = Counter()
    for pod_name in master_pods:
        pod = pods_by_name.get(pod_name)
        zone = zones.get(pod.node, "") if pod else ""
        if zone:
            counts[zone] += 1
    if counts:
        write_zone = ""
        try:
            write_pod = pods_by_name.get(variant.write_node().pod)
            write_zone = zones.get(write_pod.node, "") if write_pod else ""
        except Exception:  # noqa: BLE001
            write_zone = ""
        best = max(counts.values())
        candidates = [zone for zone, count in counts.items() if count == best]
        if write_zone in candidates:
            return write_zone
        return min(candidates)
    data_zones = sorted(
        {zones.get(pod.node, "") for pod in variant.data_pods()} - {""}
    )
    if not data_zones:
        raise LabError("не удалось определить зону подов варианта")
    return data_zones[0]


def zone_pods(
    variant: Any,
    zones: dict[str, str],
    probe_pods: dict[str, str],
    *,
    isolated_zone: str,
) -> tuple[list[str], list[str]]:
    """Имена подов отрезанной зоны и остальных зон для NetworkChaos."""

    all_pods: list[Pod] = list(variant.data_pods())
    if variant.spec.kind == "sentinel" and hasattr(variant, "sentinel_pods"):
        all_pods += list(variant.sentinel_pods())
    by_name = {pod.name: pod for pod in all_pods}
    source: list[str] = []
    target: list[str] = []
    for name, pod in by_name.items():
        zone = zones.get(pod.node, "")
        (source if zone == isolated_zone else target).append(name)
    for zone, name in probe_pods.items():
        (source if zone == isolated_zone else target).append(name)
    if not source or not target:
        raise LabError(
            f"для зоны {isolated_zone} нужны поды варианта и пробы по обе стороны: "
            f"source={source}, target={target}"
        )
    return sorted(set(source)), sorted(set(target))


def seeds_from_pods(
    pods: Sequence[Pod], zones: dict[str, str], port: int
) -> list[tuple[str, str, int]]:
    seeds: list[tuple[str, str, int]] = []
    for pod in pods:
        if not pod.ip:
            continue
        try:
            ipaddress.IPv4Address(pod.ip)
        except ValueError:
            continue
        seeds.append((pod.ip, zones.get(pod.node, ""), port))
    return seeds
