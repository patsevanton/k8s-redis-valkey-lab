# Мониторинг: VictoriaMetrics, Grafana и Traefik

![Мониторинг: от экспортёра до Grafana](monitoring-stack.svg)

Для сохранения метрик от `redis_exporter` используется [VictoriaMetrics K8s Stack](https://docs.victoriametrics.com/helm/victoria-metrics-k8s-stack/) 0.101.0. Хранилище — VMCluster из трёх vmstorage с `replicationFactor: 3`.

Стек не входит в сравнение вариантов и только снимает метрики: 23 постоянных пода, около 1 vCPU, 2,5 ГиБ requests и 34 ГиБ дисков; для чистых замеров его лучше снять. Детали конфигурации — выключенные скрейпы control-plane, `dedup.minScrapeInterval: 30s`, HA-пара VMAgent, kube-state-metrics без шардинга, обновление CRD VMKS — в комментариях [helm/victoriametrics/values.yaml](https://github.com/patsevanton/k8s-redis-valkey-lab/blob/main/helm/victoriametrics/values.yaml); CRD для `ServiceMonitor`, `PodMonitor` и `PrometheusRule` ставит `prometheus-operator-crds`.

Остальные `search.*` и `insert.*` оставлены дефолтными после проверки на стенде (issue #117): под параллельными запросами панелей дашборда и правил vmalert за 30 минут и неделю, а также при отказе мастера дефолтные `search.maxConcurrentRequests=2`, `search.maxQueueDuration=10s`, `search.maxQueryDuration=30s`, `search.maxLabelsAPIDuration=5s`, `search.maxWorkersPerQuery=1` и `maxConcurrentInserts=2` не дали 429, таймаутов и OOM. `search.maxUniqueTimeseries` на vmstorage считается автоматически и при `maxConcurrentRequests=2` равен 1073741; явный миллион обходил бы защиту по памяти. Лимит вставки на vminsert достигался на скрейпах, но запись вставала в дефолтную минуту очереди: `vm_concurrent_insert_limit_timeout_total` остался нулём, точки не потерялись.

В Grafana только пароль администратора; API vmselect наружу не выводится (нет аутентификации), разовые запросы — через `port-forward`. Под стеком `PriorityClass` `vmks-critical` (`monitoring/priority-class.yaml`). Порядок установки: CRD и PriorityClass, затем Traefik, затем стек; скрейпы и дашборд можно и до вариантов — VMPodScrape и PodMonitor подхватят поды.

```bash
kubectl create namespace vmks

kubectl apply -f monitoring/priority-class.yaml

helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update prometheus-community
helm upgrade --install prometheus-operator-crds prometheus-community/prometheus-operator-crds \
  --version 34.0.0 \
  -n vmks

helm repo add traefik https://traefik.github.io/charts
helm repo update traefik
helm upgrade --install traefik traefik/traefik \
  --version 43.3.1 \
  -n traefik \
  --create-namespace \
  -f helm/traefik/values.yaml \
  --wait --timeout=10m

kubectl -n traefik wait --for=jsonpath='{.status.loadBalancer.ingress[0].ip}' svc/traefik --timeout=5m
IP=$(kubectl -n traefik get svc traefik -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
echo "$IP"

helm upgrade --install vmks oci://ghcr.io/victoriametrics/helm-charts/victoria-metrics-k8s-stack \
  --version 0.101.0 \
  -n vmks \
  -f helm/victoriametrics/values.yaml \
  --set-string "grafana.ingress.hosts[0]=grafana.$IP.sslip.io" \
  --wait --timeout=15m

kubectl apply -f monitoring/redis-scrapes.yaml
kubectl apply -f monitoring/grafana-dashboard.yaml
```

Проверка, что метрики доходят. `redis_up` должен вернуть по одной серии на под с данными: 3 у groundhog2k, 3 у CloudPirates, 3 у официального чарта Valkey и 6 у оператора, всего 15. Запрос идёт в vmselect по пути с номером тенанта, поэтому нужен `port-forward` (наружу API не открыт):

```bash
kubectl get podmonitor,vmpodscrape -A
POD=$(kubectl -n vmks get pod -l app.kubernetes.io/name=vmselect -o jsonpath='{.items[0].metadata.name}')
kubectl -n vmks port-forward "pod/$POD" 8481:8481 &
curl -s "http://127.0.0.1:8481/select/0/prometheus/api/v1/query?query=redis_up" \
  | jq -r '.data.result[] | "\(.metric.namespace)/\(.metric.pod) \(.value[1])"'
```

Вход в Grafana — только через Traefik NLB. Логин — `admin`, пароль чарт генерирует в Secret:

```bash
kubectl -n vmks get secret vmks-grafana -o jsonpath='{.data.admin-password}' | base64 -d && echo
echo "http://grafana.$IP.sslip.io"
```

Дашборд `Redis / Valkey lab` появляется автоматически: ConfigMap с меткой `grafana_dashboard=1` подхватывает sidecar Grafana. Панели — доступность `redis_up`, клиентские соединения, память, команды в секунду, смещение репликации, статус AOF и RDB, вытеснения и доля попаданий в keyspace. В легендах серии подписаны `{{namespace}}/{{pod}}`, а агрегаты считаются `sum by (namespace, pod)`: копии одного варианта в разных namespace не склеиваются. Те же метрики можно смотреть в vmselect: `redis_up`, `redis_connected_clients`, `redis_memory_used_bytes`, `redis_commands_processed_total`, `redis_master_repl_offset`, `redis_slave_repl_offset`, `redis_aof_last_write_status`, `redis_aof_last_bgrewrite_status`, `redis_rdb_last_bgsave_status`, `redis_evicted_keys_total`, `redis_keyspace_hits_total`, `redis_keyspace_misses_total`.

Скрейп с подов у каждого варианта один. У groundhog2k и официального Valkey включён `metrics.podMonitor` чарта: собственных `VMPodScrape` для них в `monitoring/redis-scrapes.yaml` нет, а VM-оператор конвертирует `PodMonitor` в `VMPodScrape` в namespace релиза. У CloudPirates `metrics.podMonitor` выключен: чарт рендерит два endpoint на порт `metrics` — `/metrics` для Redis и `/scrape` с `target=localhost:26379` для Sentinel, — и каждый endpoint даёт свою серию `redis_up` на под. У valkey-operator своего `PodMonitor` нет (issue [#893](https://github.com/valkey-io/valkey-operator/issues/893)). Поэтому в `monitoring/redis-scrapes.yaml` остались только `VMPodScrape` `redis-cloudpirates` и `valkey-operator`; у обоих `namespaceSelector.any: true`, чтобы копия в `<namespace>-b` тоже скрейпилась, а серии различались лейблами `namespace` и `pod`. Подов Sentinel в выборке нет: exporter у них отсутствует.

Наши `VMPodScrape` ищут порт по номеру (`portNumber: 9121`) и выбирают поды по тем же меткам, что и e2e: `app.kubernetes.io/instance` у Helm-вариантов и `valkey.io/cluster` у оператора. Метрики собираются с подов, а не через Service: у чартов разные имена сервисов и портов (`exporter`, `http-metrics`, `metrics`), а контейнерный порт `redis_exporter` везде один — 9121. `ServiceMonitor` чартов в стенде выключены: он дал бы второй скрейп тех же подов.

В groundhog2k 2.5.6 `metrics.podMonitor` (issue [#1631](https://github.com/groundhog2k/helm-charts/issues/1631) закрыт, PR [#1632](https://github.com/groundhog2k/helm-charts/pull/1632)) включён. Чарт рендерит один `PodMonitor` с endpoint `/metrics` на порт `exporter` и селектором `app.kubernetes.io/name: redis`, `app.kubernetes.io/instance: redis-groundhog2k` — только поды данных своего релиза, без Sentinel-подов (там нет exporter). `namespaceSelector` у него нет, а `metadata.namespace` в шаблоне не задан: Helm ставит `PodMonitor` в namespace релиза, и он скрейпит только этот namespace; у копий в `<namespace>-a` и `<namespace>-b` свои `PodMonitor`. Оператор VictoriaMetrics конвертирует его в `VMPodScrape` `redis-groundhog2k` в namespace релиза. При выключении `metrics.podMonitor` Helm удаляет `PodMonitor`; без `enable_converter_ownership` сконвертированный `VMPodScrape` остаётся без `ownerReferences` и продолжает скрейпить, и его удаляют вручную. В стенде включён `victoria-metrics-operator.operator.enable_converter_ownership: true`: оператор выставляет `VM_ENABLEDPROMETHEUSCONVERTEROWNERREFERENCES=true`, ставит `ownerReferences` на сконвертированный `VMPodScrape`, и после удаления `PodMonitor` Kubernetes удаляет его сборщиком мусора.

В официальном чарте Valkey 1.1.1 включён `metrics.podMonitor`. Чарт рендерит один endpoint на порт `metrics` (путь по умолчанию `/metrics`), `interval: 30s`, селектором `app.kubernetes.io/name: valkey`, `app.kubernetes.io/instance: valkey-official` — Sentinel с `app.kubernetes.io/name: valkey-sentinel` не выбирается — и `namespaceSelector.matchNames` со своим namespace релиза. `metadata.namespace` в шаблоне нет: Helm ставит `PodMonitor` в namespace релиза, поэтому копии в `<namespace>-a` и `<namespace>-b` рендерят каждая свой `PodMonitor` со своим `matchNames`, и копия `b` тоже скрейпится. Оператор VictoriaMetrics конвертирует его в `VMPodScrape` `valkey-official` в namespace релиза; поведение при выключении и `enable_converter_ownership` то же, что у groundhog2k.

На стенде выключение `metrics.podMonitor` у копии groundhog2k в `redis-valkey-lab-b`: Helm удалил `PodMonitor` в `07:51:12 UTC`, сконвертированный `VMPodScrape` исчез сборщиком мусора через ~2 с (`07:51:14 UTC`), последняя точка `redis_up` пришла в `07:51:15 UTC`. После этого скрейп прекратился: в instant-запросе `redis_up` серии ещё были в `07:51:20 UTC` и пропали к `07:51:45 UTC`; исторические точки остаются в хранилище до истечения retention (7d) и видны в range-запросе. У valkey-official выключение в `-b` удалило `VMPodScrape` так же через ~1 с, серии в `redis-valkey-lab` при этом не затронуты.

В CloudPirates 0.42.11 есть `metrics.podMonitor` (появился в 0.42.10, issue [#2014](https://github.com/CloudPirates-io/helm-charts/issues/2014) закрыт), но в стенде он выключен. С включённым чарт рендерит `PodMonitor` с двумя endpoint на тот же порт `metrics`: `/metrics` для Redis (`scrape_target=redis`) и `/scrape` с `target=localhost:26379` для Sentinel (`scrape_target=sentinel`). Оба endpoint дают серию `redis_up` на под, то есть с одним только `PodMonitor` чарта на трёх подах было бы 6 серий и `count by (namespace, pod)` равен 2. Поэтому скрейп задаёт один `VMPodScrape` `redis-cloudpirates` из `monitoring/redis-scrapes.yaml`, а `PodMonitor` чарта выключен. Тот же скрейп можно описать объектом `PodMonitor` из `monitoring.coreos.com` — оператор VictoriaMetrics его понимает, — но выбран родной CR VictoriaMetrics.

Полный текст `helm/traefik/values.yaml`:

```yaml
deployment:
  replicas: 2

# DoNotSchedule: разносим реплики по зонам.
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: traefik
        app.kubernetes.io/instance: traefik-traefik

podDisruptionBudget:
  enabled: true
  minAvailable: 1

service:
  spec:
    type: LoadBalancer

resources:
  requests:
    cpu: 50m
    memory: 64Mi
  limits:
    cpu: 500m
    memory: 256Mi
```

Конфигурация самого стека — VMCluster, VMAgent, VMAlert, Alertmanager и Grafana — в [helm/victoriametrics/values.yaml](https://github.com/patsevanton/k8s-redis-valkey-lab/blob/main/helm/victoriametrics/values.yaml).
