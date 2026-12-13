#!/usr/bin/env bash
# Тест отказа зоны на Network Load Balancer Traefik.
#
# Метод один — nlb-disable: `yc load-balancer nlb disable-zones` выключает
# зону на балансировщике. Узлы, kubelet, поды и диски остаются живы; гаснет
# только доставка внешнего трафика на NodePort. Через этот NLB в стенде
# открыта Grafana, поэтому проверяется путь внешнего доступа (две реплики
# Traefik, зональный spread, PDB), а не failover Redis: e2e ходит в поды
# через `kubectl exec` на 127.0.0.1 в обход балансировщика.
#
# Что делает:
#   1. определяет NLB по публичному IP из имени grafana.<IP>.sslip.io;
#   2. снимает состояние до отказа: узлы и поды зоны, реплики Traefik,
#      ответ Grafana;
#   3. отключает зону на --nlb-hold секунд;
#   4. проверяет, что узлы и поды зоны остались Ready/Running, а Grafana
#      отвечает;
#   5. возвращает зону в балансировку и пишет report.md и report.json
#      в artifacts/nlb-disable-<время>/.
#
# Возврат зоны записан в trap на EXIT/INT/TERM: зона не должна остаться
# выключенной ни при ошибке, ни по Ctrl-C. YC принимает изменение зон NLB
# не чаще раза в две минуты, поэтому между попытками enable-zones пауза
# 130 с. `--duration` у disable-zones принимает минуты от 1m до 72h,
# поэтому --nlb-hold округляется вверх.
#
# В этом режиме нет NotReady и переезда подов: узлы зоны живы, признак
# отказа — недоставка внешнего трафика. Внутрикластерную сеть и уровень
# Redis метод не проверяет.
#
# Требования: kubectl с контекстом стенда, yc с доступом к каталогу, jq,
# curl. Стенд должен быть одноразовым: сценарий меняет NLB.
#
# Использование:
#   ./scripts/test-zone-failure.sh --zone ru-central1-a
#   ./scripts/test-zone-failure.sh --zone ru-central1-d --nlb-hold 300 --yes
#   ./scripts/test-zone-failure.sh --zone ru-central1-a --nlb <id> --yes
#
# Переменные:
#   GRAFANA_URL               — адрес Grafana (по умолчанию из публичного IP Traefik)
#   ZONE_NLB_HOLD             — сколько секунд держать зону выключенной (180)
#   ZONE_POLL_INTERVAL        — шаг опроса, с (10)
#   ZONE_FAILURE_ARTIFACTS_DIR — каталог отчётов (artifacts)
set -euo pipefail

cd "$(dirname "$0")/.."

ZONE="${ZONE:-}"
METHOD="${ZONE_METHOD:-nlb-disable}"
NLB="${ZONE_NLB:-}"
NLB_HOLD="${ZONE_NLB_HOLD:-180}"
POLL_INTERVAL="${ZONE_POLL_INTERVAL:-10}"
ARTIFACTS_ROOT="${ZONE_FAILURE_ARTIFACTS_DIR:-artifacts}"
GRAFANA_URL="${GRAFANA_URL:-}"
ASSUME_YES=false

usage() {
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --zone) ZONE="${2:-}"; shift 2 ;;
    --method) METHOD="${2:-}"; shift 2 ;;
    --nlb) NLB="${2:-}"; shift 2 ;;
    --nlb-hold) NLB_HOLD="${2:-}"; shift 2 ;;
    --poll-interval) POLL_INTERVAL="${2:-}"; shift 2 ;;
    --artifacts-dir) ARTIFACTS_ROOT="${2:-}"; shift 2 ;;
    --yes) ASSUME_YES=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: неизвестный аргумент: $1" >&2; usage >&2; exit 2 ;;
  esac
done

log() {
  printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*"
}

die() {
  echo "ERROR: $*" >&2
  exit 1
}

need() {
  command -v "$1" >/dev/null 2>&1 || die "не найдена утилита $1"
}

[[ "${METHOD}" == "nlb-disable" ]] ||
  die "неизвестный --method ${METHOD}: в этом репозитории поддерживается только nlb-disable"
[[ "${NLB_HOLD}" =~ ^[0-9]+$ ]] || die "--nlb-hold должен быть целым числом секунд"
[[ "${POLL_INTERVAL}" =~ ^[0-9]+$ ]] || die "--poll-interval должен быть целым числом секунд"
(( POLL_INTERVAL >= 1 )) || die "--poll-interval не меньше 1 с"
NLB_HOLD=$(( 10#${NLB_HOLD} ))
# Минимум 1m — нижняя граница --duration у disable-zones; 72h — верхняя.
(( NLB_HOLD >= 60 )) || die "--nlb-hold не меньше 60 с: yc --duration принимает минуты"
(( NLB_HOLD <= 259200 )) || die "--nlb-hold не больше 259200 с (72h): предел --duration"

need kubectl
need jq
need curl
need yc

kubectl cluster-info >/dev/null 2>&1 ||
  die "kubectl не видит кластер (проверьте KUBECONFIG и доступность мастера)"

# --- зона и узлы ------------------------------------------------------------

mapfile -t zones < <(
  kubectl get nodes -o json |
    jq -r '[.items[].metadata.labels["topology.kubernetes.io/zone"]] | unique | .[]'
)
if [[ ${#zones[@]} -eq 0 ]]; then
  die "у узлов нет метки topology.kubernetes.io/zone"
fi

if [[ -z "${ZONE}" ]]; then
  die "не задана зона. Доступны: ${zones[*]}; укажите --zone"
fi

found=false
for zone in "${zones[@]}"; do
  [[ "${zone}" == "${ZONE}" ]] && found=true
done
if [[ "${found}" != true ]]; then
  die "зоны ${ZONE} нет среди зон узлов: ${zones[*]}"
fi

mapfile -t zone_nodes < <(
  kubectl get nodes -l "topology.kubernetes.io/zone=${ZONE}" -o json |
    jq -r '.items[].metadata.name'
)
if [[ ${#zone_nodes[@]} -eq 0 ]]; then
  die "в зоне ${ZONE} нет узлов"
fi

zone_node_states() {
  kubectl get nodes -l "topology.kubernetes.io/zone=${ZONE}" -o json 2>/dev/null |
    jq -r '.items[]
      | "\(.metadata.name)=\(([.status.conditions[]? | select(.type == "Ready")][0].status // "?"))"' 2>/dev/null ||
    true
}

zone_ready_nodes() {
  kubectl get nodes -l "topology.kubernetes.io/zone=${ZONE}" -o json 2>/dev/null |
    jq '[.items[] | select(any(.status.conditions[]?; .type == "Ready" and .status == "True"))] | length' 2>/dev/null ||
    echo 0
}

# --- Grafana и NLB ----------------------------------------------------------

grafana_url() {
  local url="${GRAFANA_URL}" ip
  if [[ -z "${url}" ]]; then
    ip="$(kubectl -n traefik get svc traefik \
      -o jsonpath='{.status.loadBalancer.ingress[0].ip}' 2>/dev/null || true)"
    [[ -n "${ip}" ]] && url="http://grafana.${ip}.sslip.io"
  fi
  printf '%s' "${url}"
}

GRAFANA_URL_RESOLVED="$(grafana_url)"

NLB_DISABLED=false
NLB_DISABLED_UNTIL=""
restore_action=""

nlb_detect() {
  local host ip
  if [[ -n "${NLB}" ]]; then
    return 0
  fi
  [[ -n "${GRAFANA_URL_RESOLVED}" ]] ||
    die "для --method nlb-disable нужен адрес Grafana (GRAFANA_URL) или --nlb"
  host="${GRAFANA_URL_RESOLVED#http://}"
  host="${host#https://}"
  host="${host%%/*}"
  ip="${host#*.}"
  ip="${ip%%.sslip.io*}"
  [[ "${ip}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] ||
    die "не удалось извлечь публичный IP из ${host}: укажите --nlb <id>"
  NLB="$(yc load-balancer nlb list --format json 2>/dev/null |
    jq -r --arg ip "${ip}" '
      .[] as $n
      | ($n.listeners // [])[]
      # В ответе API адрес лежит в listener.address; в некоторых версиях
      # yc — в listener.external_address_spec (объект или массив).
      | (if has("external_address_spec") then .external_address_spec else . end)
      | (if type == "array" then .[] else . end)
      | select((.address // "") == $ip)
      | $n.id' 2>/dev/null | head -1)"
  [[ -n "${NLB}" ]] || die "не нашёл NLB с внешним адресом ${ip}: укажите --nlb <id>"
  log "NLB для ${ip}: ${NLB}"
}

nlb_disabled_until() {
  yc load-balancer nlb get "${NLB}" --format json 2>/dev/null |
    jq -r --arg zone "${ZONE}" '
      [(.disable_zone_statuses // [])[]
       | select((.zone_id // .zoneId // .zone) == $zone)
       | (.disabled_until // .disabledUntil // empty)][0] // ""' 2>/dev/null || true
}

# Сколько записей с этой зоной в disable_zone_statuses: 0 — зона в балансировке.
nlb_zone_disabled() {
  yc load-balancer nlb get "${NLB}" --format json 2>/dev/null |
    jq -r --arg zone "${ZONE}" '
      [(.disable_zone_statuses // [])
       | .[]
       | select((.zone_id // .zoneId // .zone) == $zone)] | length' 2>/dev/null || echo "?"
}

nlb_disable_zone() {
  local minutes
  minutes=$(( (NLB_HOLD + 59) / 60 ))
  log "Отключаю зону ${ZONE} на NLB ${NLB} на ${minutes} мин"
  yc load-balancer nlb disable-zones "${NLB}" --zones="${ZONE}" \
    --duration="${minutes}m" >/dev/null 2>&1 ||
    die "yc load-balancer nlb disable-zones завершился ошибкой"
  NLB_DISABLED=true
  NLB_DISABLED_UNTIL="$(nlb_disabled_until)"
}

nlb_enable_zone() {
  [[ "${NLB_DISABLED}" == true ]] || return 0
  log "Возвращаю зону ${ZONE} в балансировку NLB ${NLB}"
  local attempt disabled
  for attempt in 1 2 3; do
    if yc load-balancer nlb enable-zones "${NLB}" --zones="${ZONE}" >/dev/null 2>&1; then
      NLB_DISABLED=false
      restore_action="nlb_enabled"
      return 0
    fi
    # YC ограничивает изменение зон NLB одним вызовом в две минуты. Если
    # enable-zones не прошёл, но зона уже не в disable_zone_statuses, она
    # вернулась сама по --duration — это успех, а не ошибка восстановления.
    disabled="$(nlb_zone_disabled)"
    if [[ "${disabled}" == "0" ]]; then
      log "Зона уже в балансировке (истёк --duration или запрос применился)"
      NLB_DISABLED=false
      restore_action="nlb_enabled"
      return 0
    fi
    if [[ "${attempt}" -lt 3 ]]; then
      log "WARN: enable-zones не прошёл (зон в блокировке: ${disabled}), повтор через 130 с — лимит одно изменение зон в две минуты"
      sleep 130
    fi
  done
  log "WARN: не удалось вернуть зону ${ZONE} в балансировку — верните вручную: yc load-balancer nlb enable-zones ${NLB} --zones=${ZONE}"
  restore_action="nlb_enable_failed"
  return 1
}

nlb_wait_enabled() {
  local deadline
  deadline=$(( $(date +%s) + 180 ))
  while [[ $(date +%s) -lt ${deadline} ]]; do
    [[ "$(nlb_zone_disabled)" == "0" ]] && return 0
    sleep 5
  done
  return 1
}

# trap: зона не должна остаться выключенной ни при ошибке, ни по Ctrl-C.
cleanup_on_exit() {
  nlb_enable_zone || true
}
trap cleanup_on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

nlb_detect

# --- состояние стенда -------------------------------------------------------

# Поды с зоной узла: namespace, под, узел, зона, фаза.
pod_table() {
  local nodes_file
  nodes_file="$(mktemp)"
  kubectl get nodes -o json >"${nodes_file}"
  kubectl get pods -A -o json | jq -r --slurpfile nodes "${nodes_file}" '
    ($nodes[0].items | INDEX(.metadata.name)
     | map_values(.metadata.labels["topology.kubernetes.io/zone"])) as $zones
    | .items[]
    | select(.metadata.deletionTimestamp == null)
    | [.metadata.namespace, .metadata.name, (.spec.nodeName // "-"),
       ($zones[.spec.nodeName // ""] // "-"), .status.phase] | @tsv'
  rm -f "${nodes_file}"
}

zone_pods_running() {
  pod_table | awk -F'\t' -v zone="${ZONE}" \
    '$4 == zone && ($5 == "Running" || $5 == "Succeeded") {c++} END {print c+0}'
}

zone_pods_not_running() {
  pod_table | awk -F'\t' -v zone="${ZONE}" \
    '$4 == zone && $5 != "Running" && $5 != "Succeeded" {printf "- %s/%s %s\n", $1, $2, $5}'
}

zone_pods_not_running_count() {
  pod_table | awk -F'\t' -v zone="${ZONE}" \
    '$4 == zone && $5 != "Running" && $5 != "Succeeded" {c++} END {print c+0}'
}

# Раскладка подов по зонам: "ru-central1-a=1 ru-central1-d=1".
spread_counts() {
  local namespace="$1" selector="$2" nodes_file
  nodes_file="$(mktemp)"
  kubectl get nodes -o json >"${nodes_file}"
  kubectl -n "${namespace}" get pods -l "${selector}" -o json 2>/dev/null |
    jq -r --slurpfile nodes "${nodes_file}" '
      ($nodes[0].items | INDEX(.metadata.name)
       | map_values(.metadata.labels["topology.kubernetes.io/zone"])) as $zones
      | [.items[]
         | select(.metadata.deletionTimestamp == null)
         | ($zones[.spec.nodeName // ""] // "?")]
      | group_by(.) | map("\(.[0])=\(length)") | join(" ")' 2>/dev/null || true
  rm -f "${nodes_file}"
}

# Готовые поды Traefik вне отключаемой зоны — то, что продолжит отдавать
# внешний трафик, пока зона выключена на балансировщике.
traefik_ready_outside_zone() {
  local nodes_file
  nodes_file="$(mktemp)"
  kubectl get nodes -o json >"${nodes_file}" 2>/dev/null
  kubectl -n traefik get pods -l app.kubernetes.io/name=traefik -o json 2>/dev/null |
    jq -r --slurpfile nodes "${nodes_file}" --arg zone "${ZONE}" '
      ($nodes[0].items | INDEX(.metadata.name)
       | map_values(.metadata.labels["topology.kubernetes.io/zone"])) as $zones
      | [.items[]
         | select(.metadata.deletionTimestamp == null)
         | select(.spec.nodeName != null)
         | select(($zones[.spec.nodeName] // "") != $zone)
         | select(any(.status.conditions[]?; .type == "Ready" and .status == "True"))
         | .metadata.name] | length' 2>/dev/null || echo 0
  rm -f "${nodes_file}"
}

grafana_code() {
  local code
  [[ -n "${GRAFANA_URL_RESOLVED}" ]] || { printf 'skip'; return 0; }
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
    "${GRAFANA_URL_RESOLVED}/" 2>/dev/null)" || true
  printf '%s' "${code:-000}"
}

grafana_code_ok() {
  [[ "$1" == "200" || "$1" == "301" || "$1" == "302" ]]
}

# Если Grafana не отвечает ещё до опыта, ждать её восстановления бессмысленно:
# проверка помечается skip, чтобы прогон не висел и не выдавал базу за отказ.
GRAFANA_BASELINE_OK=false
if [[ -n "${GRAFANA_URL_RESOLVED}" ]]; then
  if grafana_code_ok "$(grafana_code)"; then
    GRAFANA_BASELINE_OK=true
  else
    log "WARN: Grafana ${GRAFANA_URL_RESOLVED} не отвечает до теста — HTTP-проверка пропускается"
  fi
else
  log "WARN: адрес Grafana не определён, HTTP-проверка будет пропущена"
fi

if [[ "${ASSUME_YES}" != true ]]; then
  cat >&2 <<EOF
Зона ${ZONE} будет выключена на NLB ${NLB} на ${NLB_HOLD} с:
  yc load-balancer nlb disable-zones ${NLB} --zones=${ZONE}

Узлы и поды остаются живы — гаснет только доставка внешнего трафика на этом
балансировщике. Зона вернётся в балансировку по trap и в конце прогона.
EOF
  if [[ -t 0 ]]; then
    read -r -p "Продолжить? [y/N] " answer
    [[ "${answer}" == "y" || "${answer}" == "Y" ]] || die "отменено"
  else
    die "нужен флаг --yes (нет TTY для подтверждения)"
  fi
fi

# --- отчёт ------------------------------------------------------------------

RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
REPORT_DIR="${ARTIFACTS_ROOT}/nlb-disable-${RUN_ID}"
mkdir -p "${REPORT_DIR}"
REPORT_MD="${REPORT_DIR}/report.md"
REPORT_JSON="${REPORT_DIR}/report.json"
LOG="${REPORT_DIR}/snapshot.log"
CHECKS_TSV="${REPORT_DIR}/checks.tsv"

: >"${LOG}"
printf 'timestamp\telapsed_s\tzone_ready_nodes\tzone_pods_not_running\ttraefik_ready_outside_zone\tgrafana_http\n' >"${CHECKS_TSV}"
STARTED_AT="$(date -u +%FT%TZ)"
START_EPOCH="$(date +%s)"
elapsed() {
  echo "$(( $(date +%s) - START_EPOCH ))"
}

# Каждая проверка отдельной строкой: по checks.tsv видно, что происходило
# между снимками «до» и «после», а не только их крайние точки.
checks_log() {
  local ready="$1" not_running="$2" outside="$3" code="$4"
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$(date -u +%FT%TZ)" "$(elapsed)" "${ready}" "${not_running}" "${outside}" "${code}" \
    >>"${CHECKS_TSV}"
}

snapshot() {
  local file="$1"
  {
    echo "### $(date -u +%FT%TZ)"
    echo
    echo "Grafana: ${GRAFANA_URL_RESOLVED:-n/a} -> HTTP $(grafana_code)"
    echo "NLB: ${NLB}, зона ${ZONE} в блокировке: $(nlb_zone_disabled)"
    echo "Готовых подов Traefik вне ${ZONE}: $(traefik_ready_outside_zone)"
    echo
    echo "Узлы зоны ${ZONE}: $(zone_node_states | tr '\n' ' ')"
    echo
    echo "Поды зоны ${ZONE} не в Running:"
    local not_running
    not_running="$(zone_pods_not_running)"
    [[ -n "${not_running}" ]] && echo "${not_running}" || echo "- нет"
    echo
    echo "Раскладка Traefik по зонам: $(spread_counts traefik 'app.kubernetes.io/name=traefik')"
    echo "Раскладка Grafana по зонам: $(spread_counts vmks 'app.kubernetes.io/name=grafana')"
    echo
  } >>"${file}"
}

log "Отчёт: ${REPORT_DIR}"
log "Снимаю состояние до отказа"
snapshot "${LOG}"

zone_nodes_before="$(zone_node_states | tr '\n' ' ')"
zone_ready_before="$(zone_ready_nodes)"
zone_running_before="$(zone_pods_running)"
zone_not_running_before="$(zone_pods_not_running_count)"
traefik_spread_before="$(spread_counts traefik 'app.kubernetes.io/name=traefik')"
grafana_spread_before="$(spread_counts vmks 'app.kubernetes.io/name=grafana')"
traefik_outside_before="$(traefik_ready_outside_zone)"
grafana_code_before="$(grafana_code)"
checks_log "${zone_ready_before}" "${zone_not_running_before}" \
  "${traefik_outside_before}" "${grafana_code_before}"

if [[ "${traefik_outside_before:-0}" -lt 1 ]]; then
  log "WARN: готовых подов Traefik вне ${ZONE} нет: внешний трафик отдавать некому"
fi

# --- отказ ------------------------------------------------------------------

nlb_disable_zone
t_isolated="$(elapsed)"
nlb_deadline=$(( $(date +%s) + NLB_HOLD ))

t_grafana_fail=""
t_grafana_back=""
t_nodes_lost=""
t_pods_lost=""
grafana_codes=""
grafana_obs_ok=0
grafana_obs_fail=0
zone_not_running_peak=0

log "Зона ${ZONE} выключена на NLB ${NLB}, держу ${NLB_HOLD} с"
while [[ $(date +%s) -lt ${nlb_deadline} ]]; do
  now="$(elapsed)"

  ready_now="$(zone_ready_nodes)"
  if [[ "${ready_now}" -lt "${zone_ready_before}" && -z "${t_nodes_lost}" ]]; then
    t_nodes_lost="${now}"
    log "WARN: Ready-узлов зоны ${ready_now} из ${zone_ready_before}"
  fi

  not_running_now="$(zone_pods_not_running_count)"
  if [[ "${not_running_now}" -gt "${zone_not_running_peak}" ]]; then
    zone_not_running_peak="${not_running_now}"
  fi
  if [[ "${not_running_now}" -gt "${zone_not_running_before}" && -z "${t_pods_lost}" ]]; then
    t_pods_lost="${now}"
    log "WARN: подов зоны не в Running: ${not_running_now}"
  fi

  code="skip"
  if [[ "${GRAFANA_BASELINE_OK}" == true ]]; then
    code="$(grafana_code)"
    grafana_codes="${grafana_codes}${code} "
    if grafana_code_ok "${code}"; then
      grafana_obs_ok=$(( grafana_obs_ok + 1 ))
      if [[ -n "${t_grafana_fail}" && -z "${t_grafana_back}" ]]; then
        t_grafana_back="${now}"
      fi
    else
      grafana_obs_fail=$(( grafana_obs_fail + 1 ))
      if [[ -z "${t_grafana_fail}" ]]; then
        t_grafana_fail="${now}"
        log "WARN: Grafana ответила ${code} при выключенной зоне"
      fi
    fi
  fi

  checks_log "${ready_now}" "${not_running_now}" \
    "$(traefik_ready_outside_zone)" "${code}"

  # Не sleep(1) в цикле: шаг опроса задан --poll-interval.
  remaining=$(( nlb_deadline - $(date +%s) ))
  if (( remaining > 0 )); then
    sleep "$(( remaining < POLL_INTERVAL ? remaining : POLL_INTERVAL ))"
  fi
done

log "Возвращаю зону ${ZONE} в балансировку"
nlb_enable_zone || true
t_enabled="$(elapsed)"

if [[ "${NLB_DISABLED}" == true ]]; then
  # enable-zones не прошёл после трёх попыток: зона вернётся сама по
  # --duration, но сказать об этом в отчёте нужно явно.
  restore_action="nlb_enable_failed"
elif nlb_wait_enabled; then
  restore_action="nlb_enabled"
else
  log "WARN: зона всё ещё в disable_zone_statuses после enable-zones — проверьте NLB ${NLB}"
  restore_action="nlb_enable_unconfirmed"
fi

log "Снимаю состояние после отказа"
snapshot "${LOG}"

zone_nodes_after="$(zone_node_states | tr '\n' ' ')"
zone_ready_after="$(zone_ready_nodes)"
zone_running_after="$(zone_pods_running)"
zone_not_running_after="$(zone_pods_not_running_count)"
traefik_spread_after="$(spread_counts traefik 'app.kubernetes.io/name=traefik')"
grafana_spread_after="$(spread_counts vmks 'app.kubernetes.io/name=grafana')"
traefik_outside_after="$(traefik_ready_outside_zone)"
grafana_code_after="$(grafana_code)"
checks_log "${zone_ready_after}" "${zone_not_running_after}" \
  "${traefik_outside_after}" "${grafana_code_after}"
unique_codes="$(tr ' ' '\n' <<<"${grafana_codes}" | grep -v '^$' | sort -u | paste -sd, - || true)"
finished_at="$(date -u +%FT%TZ)"
duration="$(elapsed)"

cat >"${REPORT_JSON}" <<EOF
{
  "run": {
    "started_at": "${STARTED_AT}",
    "finished_at": "${finished_at}",
    "zone": "${ZONE}",
    "method": "${METHOD}",
    "nlb_id": "${NLB}",
    "nlb_hold_s": ${NLB_HOLD},
    "disabled_until": "${NLB_DISABLED_UNTIL}",
    "restore_action": "${restore_action}",
    "grafana_url": "${GRAFANA_URL_RESOLVED}",
    "grafana_baseline_ok": ${GRAFANA_BASELINE_OK}
  },
  "before": {
    "zone_nodes": "${zone_nodes_before}",
    "zone_ready_nodes": ${zone_ready_before:-0},
    "zone_pods_running": ${zone_running_before:-0},
    "zone_pods_not_running": ${zone_not_running_before:-0},
    "traefik_by_zone": "${traefik_spread_before}",
    "grafana_by_zone": "${grafana_spread_before}",
    "traefik_ready_outside_zone": ${traefik_outside_before:-0},
    "grafana_http": "${grafana_code_before}"
  },
  "during": {
    "grafana_http_codes": "${unique_codes}",
    "grafana_observations_ok": ${grafana_obs_ok},
    "grafana_observations_fail": ${grafana_obs_fail},
    "zone_pods_not_running_peak": ${zone_not_running_peak}
  },
  "after": {
    "zone_nodes": "${zone_nodes_after}",
    "zone_ready_nodes": ${zone_ready_after:-0},
    "zone_pods_running": ${zone_running_after:-0},
    "zone_pods_not_running": ${zone_not_running_after:-0},
    "traefik_by_zone": "${traefik_spread_after}",
    "grafana_by_zone": "${grafana_spread_after}",
    "traefik_ready_outside_zone": ${traefik_outside_after:-0},
    "grafana_http": "${grafana_code_after}"
  },
  "timings_s": {
    "zone_disabled": ${t_isolated:-null},
    "zone_enabled": ${t_enabled:-null},
    "nodes_not_ready": ${t_nodes_lost:-null},
    "pods_not_running": ${t_pods_lost:-null},
    "grafana_unavailable": ${t_grafana_fail:-null},
    "grafana_back": ${t_grafana_back:-null},
    "duration": ${duration}
  }
}
EOF

fmt() {
  [[ -z "${1:-}" ]] && printf '—' || printf '%s' "$1"
}

grafana_during_md="HTTP-проверка пропущена"
if [[ "${GRAFANA_BASELINE_OK}" == true ]]; then
  grafana_during_md="коды: ${unique_codes:-нет}; ok ${grafana_obs_ok}, ошибок ${grafana_obs_fail}"
fi

cat >"${REPORT_MD}" <<EOF
# Отказ зоны ${ZONE} на NLB Traefik

- Начало: ${STARTED_AT}, конец: ${finished_at}
- Способ отказа: зона выключена на NLB \`${NLB}\` на ${NLB_HOLD} с
  (disabled_until: ${NLB_DISABLED_UNTIL:-n/a})
- Узлы зоны: ${zone_nodes[*]}
- Возврат зоны: ${restore_action}
- Grafana: ${GRAFANA_URL_RESOLVED:-n/a}$([[ "${GRAFANA_BASELINE_OK}" == true ]] || echo ' (HTTP-проверка пропущена)')

## Тайминги

| Событие | С, от старта |
|---|---|
| Зона выключена на NLB | $(fmt "${t_isolated}") |
| Ready-узлов зоны стало меньше | $(fmt "${t_nodes_lost}") |
| Поды зоны перестали быть Running | $(fmt "${t_pods_lost}") |
| Grafana перестала отвечать | $(fmt "${t_grafana_fail}") |
| Grafana снова отвечает | $(fmt "${t_grafana_back}") |
| Зона возвращена в балансировку | $(fmt "${t_enabled}") |

## Состояние

| Показатель | До | После |
|---|---|---|
| Ready-узлов зоны | ${zone_ready_before} | ${zone_ready_after} |
| Подов зоны Running | ${zone_running_before} | ${zone_running_after} |
| Подов зоны не в Running | ${zone_not_running_before} | ${zone_not_running_after} |
| Готовых подов Traefik вне зоны | ${traefik_outside_before} | ${traefik_outside_after} |
| Traefik по зонам | ${traefik_spread_before:-n/a} | ${traefik_spread_after:-n/a} |
| Grafana по зонам | ${grafana_spread_before:-n/a} | ${grafana_spread_after:-n/a} |
| Grafana HTTP | ${grafana_code_before} | ${grafana_code_after} |

Во время окна отказа: ${grafana_during_md}.

Сырые снимки состояния — в [snapshot.log](snapshot.log), проверки по шагам — в [checks.tsv](checks.tsv).

## Вывод

$(if [[ "${restore_action}" == "nlb_enabled" && -z "${t_nodes_lost}" && -z "${t_pods_lost}" &&
        "${zone_ready_after}" -ge "${zone_ready_before}" &&
        "${zone_not_running_after}" -le "${zone_not_running_before}" ]]; then
  if [[ "${GRAFANA_BASELINE_OK}" != true ]]; then
    echo "Зона ${ZONE} выключена на NLB и возвращена в балансировку; узлы и поды зоны остались Ready/Running. Grafana до теста не отвечала, поэтому путь внешнего доступа не проверен."
  elif [[ -z "${t_grafana_fail}" ]]; then
    echo "Зона ${ZONE} выключена на NLB и возвращена в балансировку. Узлы и поды зоны остались Ready/Running, Grafana отвечала всё окно отказа: внешний трафик шёл через реплику Traefik вне отключённой зоны."
  else
    echo "Зона ${ZONE} выключена на NLB и возвращена; узлы и поды зоны остались Ready/Running, но Grafana переставала отвечать (${t_grafana_fail} с от старта). Смотрите snapshot.log и раскладку Traefik."
  fi
elif [[ "${restore_action}" != "nlb_enabled" ]]; then
  echo "Зону ${ZONE} не удалось подтверждённо вернуть в балансировку (${restore_action}). Проверьте NLB ${NLB}: yc load-balancer nlb enable-zones ${NLB} --zones=${ZONE}."
elif [[ "${zone_ready_after}" -ge "${zone_ready_before}" &&
        "${zone_not_running_after}" -le "${zone_not_running_before}" ]]; then
  echo "Зона ${ZONE} возвращена в балансировку, после прогона узлы и поды зоны в исходном состоянии. Во время окна отказа наблюдались отклонения (NotReady: $(fmt "${t_nodes_lost}"), поды не в Running: $(fmt "${t_pods_lost}")) — смотрите checks.tsv и snapshot.log."
else
  echo "Состояние после прогона не совпало с ожидаемым: узлы и поды зоны не вернулись в исходное состояние. Смотрите snapshot.log."
fi)
EOF

cat "${REPORT_MD}"
echo
log "Отчёт: ${REPORT_MD}"
