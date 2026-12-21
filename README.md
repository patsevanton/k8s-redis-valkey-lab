# Redis и Valkey в Kubernetes: отказоустойчивость и замеры

## Введение

В этой статье тестируются решения для запуска [Redis](https://github.com/redis/redis) и [Valkey](https://github.com/valkey-io/valkey) в Kubernetes на отказоустойчивость. Рассматриваются три Helm-чарта — community-чарты [groundhog2k/redis 2.5.5](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates/redis 0.42.8](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) плюс официальный чарт [valkey/valkey 1.1.1](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — и [оператор valkey-io](https://github.com/valkey-io/valkey-operator) для Valkey в кластерном режиме.  Terraform поднимает управляемый кластер в Yandex Cloud, а четыре варианта разворачиваются Helm-чартами и оператором одновременно на одних и тех же узлах, и дальше каждый проходит одинаковые проверки: отказ мастера, узла и зоны, плановое обслуживание. Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версий, потреблению ресурсов, пропускной способности и задержкам, ограничениям при эксплуатации.

Дальше в статье — команды установки и проверок, ожидаемое поведение при отказах и результаты замеров на стенде: версии серверов, время переключения мастера, память подов. Замеры можно воспроизвести на своей инфраструктуре или расширить новыми сценариями.

### Вопросы, на которые отвечает статья

1. Переживают ли запись и чтение отказ мастера?
2. Сколько длится переключение мастера?
3. Как быстро проходит первая подтверждённая запись после обрыва?
4. Теряются ли записи, которые клиент получил подтверждёнными?
5. Что происходит при отказе зоны — с кворумом, слотами и подами на зональных дисках?
6. Что даёт плановое обслуживание узла: укладывается ли `kubectl drain` в бюджет PDB и возвращается ли вариант в норму?
7. Когда Sentinel теряет кворум при отказе зоны — виноват кворум или DNS?
8. Даёт ли Valkey выигрыш в производительности, что важнее — движок (Redis или Valkey) или топология (Sentinel или шардированный кластер), и когда `valkey-operator` выигрывает, а когда нет?
9. Какие версии актуальны и какие проекты не попали в стенд?

Ответы — в заключении, после разбора стенда и результатов прогона.

## Что разворачивается

Четыре варианта делятся на два семейства. В первом (три Helm-чарта) данные реплицируются, а мастера выбирает Sentinel: у [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он запущен сайдкаром в поде с данными, у [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — отдельными подами. Во втором ([оператор Valkey](https://github.com/valkey-io/valkey-operator)) Sentinel нет вообще: это кластерный режим, где три шарда разложены по узлам, а отказоустойчивость даёт реплика внутри шарда. Поэтому «3 шарда × 1 реплика, 6 подов» у оператора означает 3 мастера и 3 реплики, а не шесть экземпляров Sentinel.


| Вариант                                                                                                              | Режим                 | Поды с данными           | Поды Sentinel                      | Всего подов | Версия       |
| -------------------------------------------------------------------------------------------------------------------- | --------------------- | ------------------------ | ---------------------------------- | ----------- | ------------ |
| [`redis-groundhog2k`](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) (Helm, community-чарт)    | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3           | Redis 8.12.2 |
| [`redis-cloudpirates`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) (Helm, community-чарт) | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3           | Redis 8.12.2 |
| [`valkey-official`](https://github.com/valkey-io/valkey-helm/tree/main/valkey) (Helm, valkey-io)                     | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 3 отдельных пода                   | 6           | Valkey 9.2.2 |
| [`valkey-operator`](https://github.com/valkey-io/valkey-operator) (оператор valkey-io)                               | Valkey Cluster        | 6 (3 шарда × 1 реплика)  | нет                                | 6           | Valkey 9.2.2 |


Столбец "Всего подов" — это поды с данными и Sentinel. Под оператора в подсчёт не входит. При отказе зоны под с зональным PVC другой узел не подхватывает: диск создан в зоне пода и получил node affinity, поэтому замена висит `Pending`, пока узел не вернётся. 

Во всех четырёх вариантах явно включены AOF (`appendonly yes`, `appendfsync everysec`) и `redis_exporter` в каждом поде с данными. AOF нужен, чтобы сравнение Redis и Valkey шло на одинаковой durability: при отказе диска или всех копий теряется не больше секунды записей, а не всё с последнего RDB-снимка.

Класс хранения задан явно (`yc-network-ssd`): StorageClass по умолчанию в кластере — `yc-network-hdd`. У HDD-диска блок размещения 256 ГБ и около 300 IOPS на блок, у SSD — 32 ГБ и 1000 IOPS на блок, то есть HDD даёт втрое меньше операций ввода-вывода и больше задержку. Redis и Valkey с `appendfsync everysec` и перезаписью AOF упираются именно в задержку записи, поэтому на HDD диск стал бы узким местом стенда и исказил замеры failover и потери записей.

### Выбор между Sentinel или кластерный режим

**Sentinel нужен**, когда данные и запись помещаются на один узел, а нужна привычная семантика одного пространства ключей: `MULTI`, Lua по нескольким ключам, `SCAN` по всему набору, несколько логических баз. Sentinel — отдельный процесс без данных: по кворуму 2 из 3 он поднимает реплику до мастера и отдаёт клиентам новый адрес. Шардировать он не умеет, от потери последних записей не защищает (репликация асинхронная), прокси не заменяет и ограничений Kubernetes не отменяет: под с PVC в отказавшей зоне останется `Pending`.

**Кластерный режим нужен**, когда данные или запись не влезают в один узел. Мастера там переключает сам кластер, Sentinel в этом не участвует. Взамен — ограничения: только `db0`, мультиключевые операции по хеш-тегам в одном слоте, cluster-aware клиент.


|                         | Репликация + Sentinel (три чарта)                                      | Кластер (valkey-operator)                                                                   |
| ----------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| Мастеров                | 1                                                                      | 3, по шарду                                                                                 |
| Кто переключает мастера | Sentinel, кворум 2 из 3                                                | сам кластер                                                                                 |
| Память                  | один узел                                                              | сумма трёх шардов                                                                           |
| Семантика               | обычный Redis и Valkey                                                 | ограничения кластерного режима                                                              |
| Слабые места            | кворум и задержка Sentinel; два сторожа в одной зоне — кворум теряется | шард без реплики в живой зоне; два мастера из трёх в отказавшей зоне — `cluster_state:fail` |


## Стенд

Стенд поднимается Terraform в каталоге `terraform/`: шесть узлов 2 vCPU / 8 ГиБ в рабочих зонах `ru-central1-a`, `ru-central1-d` и `ru-central1-f` (по два в зоне), мастер — в `ru-central1-d`, без публичных IP у узлов (`AGENTS.md`). Нужны `terraform` 1.5+ и настроенный `yc`.

```bash
cd terraform
terraform init
terraform apply -auto-approve
cd ..
terraform -chdir=terraform output -raw get_credentials_command | bash
kubectl get nodes -o wide
```

Параметры стенда задаются в `terraform/terraform.tfvars` (пример — `terraform/terraform.tfvars.example`): зоны, число узлов, версия Kubernetes, `node_preemptible = false`. После работы стенд удаляется в разделе «Удаление».

## Установка вариантов

Рабочие нагрузки кладутся в namespace `redis-valkey-lab`:

```bash
kubectl create namespace redis-valkey-lab
```

Для каждого варианта приведён полный текст values: те же файлы лежат в `helm/` и `operators/`.

### Helm: Redis, чарт groundhog2k

Репозиторий чарта: [https://github.com/groundhog2k/helm-charts/tree/master/charts/redis](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis). Версия чарта — 2.5.5.

```bash
helm repo add groundhog2k https://groundhog2k.github.io/helm-charts
helm repo update groundhog2k
helm upgrade --install redis-groundhog2k groundhog2k/redis \
  --version 2.5.5 -n redis-valkey-lab --create-namespace \
  -f helm/redis-groundhog2k/values.yaml
```

Полный текст `helm/redis-groundhog2k/values.yaml`:

```yaml
image:
  tag: "8.12.2@sha256:ff2d5c1a874e9405c678240a9ba675906e78947d50cd564d34bcf6ba4c6125da"

# HA-режим: Sentinel запускается сайдкаром в каждом поде, masterGroupName
# должны использовать клиенты для поиска мастера.
haMode:
  enabled: true
  replicas: 3
  quorum: 2
  downAfterMilliseconds: 5000
  failoverTimeout: 60000

storage:
  requestedSize: 40Gi
  className: yc-network-ssd

resources:
  requests:
    cpu: 100m
    memory: 256Mi
  limits:
    cpu: "2"
    memory: 2Gi

redisConfig: |
  appendonly yes
  appendfsync everysec

metrics:
  enabled: true
  exporter:
    image:
      tag: "v1.100.0@sha256:726d1dfe7f19aba7118541081a4991e367f6e6fda012756ab3cea3a3a9852ea9"
  # ServiceMonitor чарта не включаем: скрейп с подов идёт через наш
  # VMPodScrape (monitoring/redis-scrapes.yaml), одинаково у всех четырёх
  # вариантов, а ServiceMonitor дал бы дубли тех же метрик.
  serviceMonitor:
    enabled: false

sentinelResources:
  requests:
    cpu: 50m
    memory: 64Mi
  limits:
    cpu: 200m
    memory: 128Mi

# DoNotSchedule: три пода в трёх зонах — 1/1/1
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: redis
        app.kubernetes.io/instance: redis-groundhog2k
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: redis
        app.kubernetes.io/instance: redis-groundhog2k

# Включаем для сопоставимого drain.
podDisruptionBudget:
  maxUnavailable: 1
```

### Helm: Redis, чарт CloudPirates

Репозиторий чарта: [https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis). Версия чарта — 0.42.8.

```bash
helm upgrade --install redis-cloudpirates oci://registry-1.docker.io/cloudpirates/redis \
  --version 0.42.8 -n redis-valkey-lab --create-namespace \
  -f helm/redis-cloudpirates/values.yaml
```

Полный текст `helm/redis-cloudpirates/values.yaml`:

```yaml
architecture: replication
replicaCount: 3

image:
  tag: "8.12.2@sha256:ff2d5c1a874e9405c678240a9ba675906e78947d50cd564d34bcf6ba4c6125da"
  pullPolicy: IfNotPresent

auth:
  enabled: false

sentinel:
  enabled: true
  image:
    tag: "8.12.2@sha256:ff2d5c1a874e9405c678240a9ba675906e78947d50cd564d34bcf6ba4c6125da"
    pullPolicy: IfNotPresent
  resources:
    requests:
      cpu: 50m
      memory: 64Mi
    limits:
      cpu: 200m
      memory: 128Mi
  quorum: 2
  downAfterMilliseconds: 5000
  failoverTimeout: 60000

persistence:
  size: 40Gi
  storageClass: yc-network-ssd

resources:
  requests:
    cpu: 100m
    memory: 256Mi
  limits:
    cpu: "2"
    memory: 2Gi

extraConfig: |
  appendonly yes
  appendfsync everysec

metrics:
  enabled: true
  image:
    tag: "v1.100.0-alpine@sha256:a6fbd5a676ba44e02261aec7796a8e3a8ac53868204133cbaf6d475bac73be77"
    pullPolicy: IfNotPresent

# Sentinel анонсирует себя и мастер по DNS-имени headless-сервиса, а не по IP.
# Имена резолвятся при каждом подключении — к мастеру и между Sentinel, — то
# есть постоянно, а не один раз при старте. С настройками кластера по
# умолчанию (timeout: 5, attempts: 2) один вызов getaddrinfo на мёртвый адрес
# CoreDNS блокировал поток Sentinel примерно на 20 с. Так бывает, когда запрос
# DNS попадает на реплику CoreDNS, которая не отвечает — IP мёртв или пакеты
# не доходят, — но ещё числится в Endpoints сервиса kube-dns. Основной
# наблюдавшийся случай — отказ зоны: реплика CoreDNS из остановленной зоны
# оставалась в Endpoints около двух минут, и Sentinel уходил в NOQUORUM —
# кворум падал до 1 из 3 примерно на полторы минуты.
# Короткое окно того же рода возможно при падении, перезапуске или
# сетевой недоступности пода CoreDNS, пока старый IP не убран из Endpoints.
# Если DNS отвечает ошибкой, а не молчит, getaddrinfo не ждёт.
# timeout: 1 и attempts: 2 сокращают худший случай одного запроса до ~2 с.
# Число запросов в норме не растёт, меняется только время ожидания при отказе.
# ndots: 2 убирает перебор search-доменов для коротких имён из скриптов чарта
# (pod, headless-сервис): с ndots: 5 по умолчанию каждое такое имя даёт до пяти
# запросов вместо одного. Полный FQDN с пятью точками ndots не затрагивает.
dnsConfig:
  # search/nameservers наследуются от DNSPolicy, здесь задаются только options:
  # они мержатся с базовыми по имени записи.
  options:
    - name: ndots
      value: "2"
    - name: timeout
      value: "1"
    - name: attempts
      value: "2"

# Sentinel здесь сайдкар в поде с данными, поэтому DoNotSchedule на зону и узел
# даёт 1/1/1
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: redis
        app.kubernetes.io/instance: redis-cloudpirates
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: redis
        app.kubernetes.io/instance: redis-cloudpirates

pdb:
  enabled: true
  maxUnavailable: 1
```

### Helm: официальный чарт Valkey

Репозиторий чарта: [https://github.com/valkey-io/valkey-helm/tree/main/valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey). Версия чарта — 1.1.1.

```bash
helm repo add valkey https://valkey.io/valkey-helm
helm repo update valkey
helm upgrade --install valkey-official valkey/valkey \
  --version 1.1.1 -n redis-valkey-lab --create-namespace \
  -f helm/valkey-official/values.yaml
```

Полный текст `helm/valkey-official/values.yaml`:

```yaml
# Официальный Valkey Helm-чарт (valkey-io): репликация + Sentinel + HAProxy.
#
# Отличия от Redis-чартов: Valkey и Sentinel — отдельные StatefulSet, поэтому
# подов больше. PersistentVolume создаётся на каждый под Valkey.

image:
  tag: "9.2.2@sha256:1789cb9924bde095461d6d1f4543deefa5929aaff7808a86f4b8f0f275a60b91"

persistence:
  enabled: true
  size: 40Gi
  storageClass: yc-network-ssd

replica:
  enabled: true
  replicas: 3

resources:
  requests:
    cpu: 100m
    memory: 256Mi
  limits:
    cpu: "2"
    memory: 2Gi

extraConfig: |-
  appendonly yes
  appendfsync everysec

sentinel:
  enabled: true
  replicas: 3
  quorum: 2
  # Sentinel всегда требует собственный пароль, даже при выключенном auth.
  password: "lab-sentinel-change-me"

  resources:
    requests:
      cpu: 50m
      memory: 64Mi
    limits:
      cpu: 200m
      memory: 128Mi

  # DoNotSchedule: разносим Sentinel по зонам и узлам — по одному в каждой зоне.
  topologySpreadConstraints:
    - maxSkew: 1
      topologyKey: topology.kubernetes.io/zone
      whenUnsatisfiable: DoNotSchedule
      labelSelector:
        matchLabels:
          app.kubernetes.io/name: valkey-sentinel
          app.kubernetes.io/component: sentinel
    - maxSkew: 1
      topologyKey: kubernetes.io/hostname
      whenUnsatisfiable: DoNotSchedule
      labelSelector:
        matchLabels:
          app.kubernetes.io/name: valkey-sentinel
          app.kubernetes.io/component: sentinel

  # Кворум 2 из 3: разрешаем вытеснить только один Sentinel за раз,
  # иначе drain узла может уронить кворум.
  podDisruptionBudget:
    enabled: true
    maxUnavailable: 1

# DoNotSchedule: разносим поды данных по зонам и узлам
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: valkey
        app.kubernetes.io/component: valkey
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: valkey
        app.kubernetes.io/component: valkey

podDisruptionBudget:
  enabled: true
  maxUnavailable: 1

metrics:
  enabled: true
  exporter:
    image:
      tag: "v1.100.0@sha256:726d1dfe7f19aba7118541081a4991e367f6e6fda012756ab3cea3a3a9852ea9"

# HAProxy умеет ходить в мастер через Sentinel. Включите, если нужен единый
# стабильный адрес для записи вместо клиентского Sentinel-дискавери.
haproxy:
  enabled: false
```

### Установка оператора valkey-io

```bash
helm repo add valkey https://valkey.io/valkey-helm
helm repo update
helm install valkey-operator valkey/valkey-operator \
  --version 0.10.1 -n valkey-operator --create-namespace \
  -f helm/valkey-operator/values.yaml
```

Полный текст `helm/valkey-operator/values.yaml`:

```yaml
# Оператор умеет только кластерный режим (шарды + реплики), standalone и
# Sentinel не поддерживаются. API молодой, для production не заявлен.

replicaCount: 2

# DoNotSchedule: реплики оператора в разных зонах, чтобы отказ зоны оставлял
# вторую реплику, а лидер перевыбирался.
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: valkey-operator
        app.kubernetes.io/instance: valkey-operator

podDisruptionBudget:
  enabled: true
  minAvailable: 1

manager:
  defaultImages:
    valkey: docker.io/valkey/valkey:9.2.2
    exporter: docker.io/oliver006/redis_exporter:v1.100.0@sha256:726d1dfe7f19aba7118541081a4991e367f6e6fda012756ab3cea3a3a9852ea9

resources:
  requests:
    cpu: 50m
    memory: 128Mi
  limits:
    cpu: 300m
    memory: 256Mi
```

### Установка CR ValkeyCluster

```bash
kubectl apply -f operators/valkey/valkey-cluster.yaml
```

Полный текст `operators/valkey/valkey-cluster.yaml`:

```yaml
# Valkey Cluster под управлением официального valkey-operator.
#
# shards: 3, replicasPerShard: 1 — три мастера и три реплики, всего 6 подов.
# API v1alpha1, оператор помечен как early development.

apiVersion: valkey.io/v1alpha1
kind: ValkeyCluster
metadata:
  name: valkey-cluster
  namespace: redis-valkey-lab
  labels:
    app.kubernetes.io/part-of: redis-valkey-lab
spec:
  shards: 3
  replicasPerShard: 1
  workloadType: StatefulSet
  image: docker.io/valkey/valkey:9.2.2

  persistence:
    size: 40Gi
    storageClassName: yc-network-ssd

  config:
    appendonly: "yes"
    # Как у остальных вариантов: потеря при отказе диска/всех копий не больше
    # секунды, а не до последнего RDB-снимка.
    appendfsync: "everysec"

  resources:
    requests:
      cpu: 100m
      memory: 256Mi
    limits:
      cpu: "2"
      memory: 2Gi

  # Нужны две гарантии: мастер и реплика шарда в разных зонах и мастера шардов
  # в разных зонах. spread.shard даёт первую, spread.primaries — вторую, а
  # совместить нельзя: CEL разрешает один spread на ось (shard/primaries/pods).
  # Зоны задаёт pinning: zones[(shardIndex + nodeIndex) % 3], при 3 шардах и
  # 3 зонах shard0: a/d, shard1: d/f, shard2: f/a.
  # Цена: список зон зашит и снимается только вместе с pinning; под в мёртвой
  # зоне остаётся Pending.
  scheduling:
    node:
      spread:
        shard:
          mode: Required
    zone:
      pinning:
        zones:
          - ru-central1-a
          - ru-central1-d
          - ru-central1-f

  exporter:
    enabled: true

  # Открытый default user, чтобы valkey-cli работал без пароля.
  # Для стенда допустимо; в production так делать нельзя.
  acl:
    users:
      - name: default
        password:
          type: Any
        permissions: "~* &* +@all"
```

## Мониторинг: VictoriaMetrics, Grafana и Traefik

Установка VictoriaMetrics K8s Stack, Traefik, Grafana, скрейпов и дашборда — в [docs/monitoring.md](docs/monitoring.md).

Открыл issue про отсутствие `PodMonitor` для чартов groundhog2k и CloudPirates и для сайдкара экспортёра в `valkey-operator`. `PodMonitor` нужен, чтобы скрейпить поды напрямую по порту 9121, независимо от `Service`, готовности пода и имён сервисов и портов. Пока поддержки нет, в стенде выставлены `serviceMonitor.enabled: false` и используются собственные `VMPodScrape` в `monitoring/redis-scrapes.yaml`.

## Сценарии сравнения

### Функциональность и версия

```bash
# Версия сервера
kubectl exec -n redis-valkey-lab redis-groundhog2k-0 -c redis-server -- redis-server --version
kubectl exec -n redis-valkey-lab redis-cloudpirates-0 -c redis -- redis-server --version
kubectl exec -n redis-valkey-lab valkey-official-0 -c valkey -- valkey-server --version

# Базовые команды и TTL
kubectl exec -n redis-valkey-lab redis-cloudpirates-0 -c redis -- \
  redis-cli SET lab:key value EX 60
kubectl exec -n redis-valkey-lab redis-cloudpirates-0 -c redis -- redis-cli TTL lab:key

# Модули. В образе `redis` 8.x лежат Bloom, Search, TimeSeries, JSON (ReJSON)
# и встроенный vectorset: отдельный redis-stack не нужен. Но грузит их
# docker-entrypoint через --loadmodule, а чарты запускают redis-server напрямую
# со своим конфигом, поэтому в этом стенде виден только vectorset. Остальные
# подключаются строкой loadmodule в конфиге. У Valkey в образе модуль lua.
kubectl exec -n redis-valkey-lab redis-cloudpirates-0 -c redis -- redis-cli MODULE LIST
kubectl exec -n redis-valkey-lab valkey-official-0 -c valkey -- valkey-cli MODULE LIST

# Sentinel
kubectl exec -n redis-valkey-lab redis-groundhog2k-0 -c redis-sentinel -- \
  redis-cli -p 26379 SENTINEL get-master-addr-by-name redisha
kubectl exec -n redis-valkey-lab redis-cloudpirates-0 -c sentinel -- \
  redis-cli -p 26379 SENTINEL get-master-addr-by-name mymaster
# У официального чарта Valkey Sentinel всегда закрыт отдельным паролем
# (sentinel.password в values), и запросы идут под ACL-пользователем sentinel.
kubectl exec -n redis-valkey-lab valkey-official-sentinel-0 -- \
  sh -c 'REDISCLI_AUTH=lab-sentinel-change-me valkey-cli --user sentinel -p 26379 \
    SENTINEL get-master-addr-by-name mymaster'

# Кластерный режим у valkey-operator: имя пода выдаёт сам оператор
# в status.podName ValkeyNode.
kubectl exec -n redis-valkey-lab \
  "$(kubectl get valkeynode -n redis-valkey-lab -o jsonpath='{.items[0].status.podName}')" \
  -- valkey-cli CLUSTER INFO
```

Сравнивайте одинаковые команды на одинаковых данных: `SET/GET`, `HSET`, `XADD`, TTL, ACL, `INFO memory`, `INFO commandstats`, поведение `SCAN` и кластерных слотов.

### Отказоустойчивость

Сценарии выполняет человек: удаление подов и узлов — это изменение кластера, а не read-only операция.

Часть проверок уже автоматизирована: `e2e/` рендерит все четыре варианта и
проверяет их по схемам Kubernetes и CRD без стенда (`pr`-режим), а с маркером
`cluster` ставит варианты и замеряет отказ мастера под нагрузкой с RTO и RPO.
С `E2E_ALLOW_DESTRUCTIVE=1` тот же набор вытесняет поды настоящим
`kubectl drain` (`test_drain`). Как запускать — в [e2e/README.md](e2e/README.md),
устройство набора — в [e2e/DESIGN.md](e2e/DESIGN.md).

Отказ пода, узла и зоны — разные события, и данные, кворум и control plane
переживают их по-разному. Что именно проверяет каждый сценарий:


| Что отказывает         | Как воспроизвести                                                                          | Что проверяется                                                       | Что этим не проверяется                                                                  |
| ---------------------- | ------------------------------------------------------------------------------------------ | --------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| под с данными          | `kubectl delete pod`, e2e `test_failover`                                                  | выборы мастера Sentinel или кластером, переподключение клиента, RPO   | потеря узла и диска                                                                      |
| узел                   | `kubectl drain`, e2e `test_drain` с `E2E_ALLOW_DESTRUCTIVE=1`                              | PDB, кворум и слоты на время обслуживания, возврат после `uncordon`   | длительный отказ зоны                                                                    |
| зона, железо           | остановка ВМ узла: `yc compute instance stop --name <узел>`; instance group пересоздаёт ВМ | уход узла, kubelet и диска зоны, `Pending` у пода с PVC, возврат зоны | потеря самого диска; отказ зоны control plane                                            |
| зона, сеть             | не воспроизводится                                                                         | —                                                                     | потеря связи между зонами без остановки узлов: задержки, потери пакетов, разделение сети |
| регион и control plane | не воспроизводится                                                                         | —                                                                     | отказ зоны, где живёт API server; нужны региональный мастер и бэкапы                     |


1. **Отказ мастера.** Удалить под текущего мастера и замерить время до появления нового:
   ```bash
    # Sentinel: узнать, кто сейчас мастер
    kubectl exec -n redis-valkey-lab redis-cloudpirates-0 -c sentinel -- \
      redis-cli -p 26379 SENTINEL get-master-addr-by-name mymaster
    # Кластер: узнать лидера шарда 0
    kubectl exec -n redis-valkey-lab \
      "$(kubectl get valkeynode -n redis-valkey-lab -o jsonpath='{.items[0].status.podName}')" \
      -- valkey-cli CLUSTER NODES | grep master
    kubectl delete pod -n redis-valkey-lab <под-мастера> --wait=false
    kubectl get pods -n redis-valkey-lab -w
   ```

    Для Sentinel — снова опросить `SENTINEL get-master-addr-by-name`, для кластера — `CLUSTER SHARDS`/`CLUSTER INFO`.
2. **Потеря данных.** До отказа непрерывно писать ключи с монотонным счётчиком, после — проверить максимальный ключ. При `appendfsync everysec` допустима потеря примерно до секунды записей; сравните Redis и Valkey на одинаковой нагрузке.
3. **Отказ узла.** Остановить ВМ узла (`yc compute instance stop --name <узел>`, instance group пересоздаст её), затем проверить, что поды вернулись, а кворум Sentinel (2 из 3) сохранился. При `node_count = 3` в каждой зоне по одному узлу, поэтому отказ узла совпадает с отказом зоны; при `node_count = 6` в зоне два узла, и для отказа зоны останавливать нужно оба.
4. **Отказ зоны.** Остановить все узлы одной зоны (например, `ru-central1-a`; при `node_count = 6` это два узла) и убедиться, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints`: в values стоит `whenUnsatisfiable: DoNotSchedule` по `topology.kubernetes.io/zone` и по `kubernetes.io/hostname`, у `valkey-operator` — `scheduling.zone.pinning.zones` и `node.spread.shard.mode: Required`. У Helm-вариантов это даёт 1/1/1: под, которому не хватило места, остаётся `Pending`, а не садится рядом с парой. У `valkey-operator` pinning раздаёт зоны по кругу `zones[(shard + node) % 3]`: при трёх шардах мастера оказываются в разных зонах, а реплика каждого шарда — в соседней. Результат — в разделе «Отказ зоны».
5. **Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. У данных и Sentinel PDB с `maxUnavailable: 1`: в чартах [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он включается в values (по умолчанию его там нет), [официальный чарт Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) тоже требует явного включения, а [valkey-operator](https://github.com/valkey-io/valkey-operator) создаёт PDB данных сам в режиме `Cluster` с `maxUnavailable: 1`. Отдельный PDB самого контроллера `valkey-operator` из `helm/valkey-operator/values.yaml` использует `minAvailable: 1`, чтобы при drain оставалась хотя бы одна реплика оператора. Со строгим spread по зонам вытесненному поду на трёх узлах (по одному в зоне) некуда встать, пока узел в `cordon`, поэтому drain упирается в бюджет и заканчивается таймаутом — в e2e это метрика `drain_completed`, а не провал сценария. На шести узлах в зоне есть второй узел, и под переезжает туда, не нарушая pinning.

Ожидаемое поведение при отказе:


| Вариант              | Кто повышает мастера           | Отказ пода мастера                                                                      | Отказ зоны с мастером                                          | Drain узла с мастером                                 |
| -------------------- | ------------------------------ | --------------------------------------------------------------------------------------- | -------------------------------------------------------------- | ----------------------------------------------------- |
| `redis-groundhog2k`  | Sentinel-сайдкар               | новая реплика становится мастером, клиент переподключается по адресу из Sentinel        | повышение на реплику в живой зоне, кворум 2 из 3               | PDB пропускает один под; под с PVC ждёт возврата узла |
| `redis-cloudpirates` | Sentinel-сайдкар и preStop-хук | около секунды до записи в нового мастера                                                | то же; кворум проседает, пока DNS держит endpoint мёртвой зоны | то же                                                 |
| `valkey-official`    | отдельные поды Sentinel        | новая реплика становится мастером; команды Sentinel висят, пока резолвится мёртвый FQDN | то же                                                          | то же, PDB у данных и у Sentinel отдельно             |
| `valkey-operator`    | сам кластер                    | реплика шарда подхватывает слоты, `slots_fail: 0`                                       | `cluster_state:ok`, пока у каждого шарда жива реплика          | PDB создаёт оператор; под шарда ждёт возврата узла    |


### Отказ узла

**Замер на неперерываемом стенде A/D/F (2026-12-20).** Шесть узлов 2 vCPU / 8 ГиБ, по два в зоне, Kubernetes 1.35.1, `node_preemptible = false`, две реплики CoreDNS (`rc1a-redis-umur` и `rc1d-redis-iwys`). Остановлена ВМ `rc1f-redis-udev` (зона `ru-central1-f`), на которой стояли мастер `redis-cloudpirates-1`, мастер `valkey-official-0` и мастер шарда 2 `valkey-valkey-cluster-2-0-0`; реплик CoreDNS там не было. Узел стал `NotReady` через 10 с, ВМ остановилась через 26 с; instance group пересоздала её: `STARTING` через 302 с, `RUNNING` через 310 с и узел `Ready` через 390 с. Пока узел был недоступен, в `Pending` побывали три пода — `redis-cloudpirates-1`, `valkey-official-0` и `valkey-valkey-cluster-2-0-0`. `valkey-official-0` и `valkey-valkey-cluster-2-0-0` поднялись на втором узле зоны `ru-central1-f` (`rc1f-redis-ytet`) к 66–74 с; `redis-cloudpirates-1` дольше висел в `Pending` из-за `Multi-Attach error` (диск ещё числился за остановленной ВМ), стал `Running` к 89 с и был готов к 98 с. Все 18 подов вернулись в `Running` и `Ready` через 98 с — ещё до возврата узла.

| Вариант              | Что было на `rc1f-redis-udev`          | Итог                                                                                                                                                                                                                                                                       |
| -------------------- | -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `redis-cloudpirates` | мастер `redis-cloudpirates-1`          | failover на `redis-cloudpirates-0`: `+switch-master` в 05:17:48.625 (5,4 с от T0); вернувшийся под встал на `rc1f-redis-ytet` репликой                                                                                               |
| `valkey-official`    | мастер `valkey-official-0`             | `+try-failover` в 05:17:47.417, `+switch-master` в 05:17:49.726 на `valkey-official-2` (2,3 с после `+try-failover`, 6,5 с от T0); `valkey-official-0` вернулся на `rc1f-redis-ytet` репликой                                                                                              |
| `valkey-operator`    | мастер шарда 2 `valkey-valkey-cluster-2-0-0` | шард 2 подхватила реплика `valkey-valkey-cluster-2-1-0` в `ru-central1-a`; `cluster_state:ok`, `cluster_slots_assigned:16384`, `cluster_slots_fail:0`; шарды 0 и 1 не менялись, вернувшийся `2-0-0` стал репликой                                                                  |
| `redis-groundhog2k`  | подов не было                          | мастер `redis-groundhog2k-0` в `rc1f-redis-ytet` не менялся; устаревшие записи Sentinel остались от отказа зоны ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)): все 3 Sentinel отвечают, но на одном поде `ckquorum` всё ещё `NOQUORUM 3 usable Sentinels` |

Повторный замер на `rc1a-redis-ulen` (зона `ru-central1-a`) дал то же: `NotReady` через 12 с, поды вернулись в `Running` через 89 с, ВМ поднялась в `STARTING` через 221 с и в `RUNNING` через 232 с, узел стал `Ready` через 309–320 с. В обоих замерах поды переезжают на второй узел своей зоны, потому что диск зональный; если второй узел зоны тоже недоступен, под остаётся `Pending` — это и происходит при отказе зоны.

### Отказ зоны

Все четыре варианта поставлены по командам из README, без ручных правок.

**Раскладка и память.** На шестиузловом стенде A/D/F (2 vCPU / 8 ГиБ на узел) 18 подов разложились 6/6/6 по зонам, все `Running`, рестартов при установке нет.

**Функциональность.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают на всех четырёх вариантах, реплики читают запись мастера (`role:slave`, `master_link_status:up`), `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, у valkey-operator `cluster_state:ok` и 16384 слота, у данных и Sentinel PDB с `maxUnavailable: 1`, у самого оператора — `minAvailable: 1`, а настоящий `kubectl drain` (сценарий `test_drain`) разбирает узел в пределах бюджета — результат в разделе «Плановое обслуживание: drain узла».

**Замер на неперерываемом стенде A/D/F (2026-12-20).** Шесть узлов 2 vCPU / 8 ГиБ, по два в зоне `ru-central1-a`, `ru-central1-d` и `ru-central1-f`, Kubernetes 1.35.1, `node_preemptible = false`, две реплики CoreDNS в `ru-central1-a` и `ru-central1-d`. Остановлены обе ВМ зоны `ru-central1-a` — `rc1a-redis-ulen` и `rc1a-redis-umur`: `NotReady` наступил через 3 и 9 с; `rc1a-redis-ulen` остановилась на 11 с, поднялась в `STARTING` на 44 с и в `RUNNING` на 53 с, `rc1a-redis-umur` остановилась на 44 с, поднялась в `STARTING` на 77 с и в `RUNNING` на 94 с; узлы стали `Ready` через 132 и 173 с. Шесть подов с зональными PVC висели в `Pending` с 11 по 189 с — `redis-cloudpirates-2`, `redis-groundhog2k-2`, `valkey-official-2`, `valkey-official-sentinel-1`, `valkey-valkey-cluster-0-0-0` и `valkey-valkey-cluster-2-1-0`: планировщик не мог поставить их на четыре узла других зон (не совпадает node affinity тома и пода) и на два узла зоны A (непереносимые taint). Все 18 подов (данные, Sentinel и кластер оператора) вернулись в `Running` через 213 с (устойчиво через 229 с, около 3,5 минуты); раскладка 1/1/1 у Helm-вариантов и по два пода на зону у оператора восстановилась, поды встали на `rc1a-redis-ulen`.


| Вариант              | Что было в `ru-central1-a`                         | Итог                                                                                                                                                                                                                                                                             |
| -------------------- | -------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `redis-groundhog2k`  | реплика `redis-groundhog2k-2` и её Sentinel        | мастер `redis-groundhog2k-0` в `ru-central1-f` не менялся; 2 из 3 живых Sentinel отвечали, но `SENTINEL ckquorum` возвращал `NOQUORUM 2 usable Sentinels`: после прошлого отказа узла Sentinel помнит старые IP подов ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)), порог большинства вырос. После возврата отвечают 3 из 3, но `num-other-sentinels` остаётся завышенным (4, 5 и 2), на одном поде `ckquorum` всё ещё `NOQUORUM 3 usable Sentinels` |
| `redis-cloudpirates` | реплика `redis-cloudpirates-2`                     | мастер `redis-cloudpirates-1` в `ru-central1-f` не менялся; во время DNS-окна отвечал 1 из 3 Sentinel, после возврата 3 из 3, под вернулся репликой                                                                                                                              |
| `valkey-official`    | мастер `valkey-official-2` и `valkey-official-sentinel-1` | failover на `valkey-official-0` в `ru-central1-f`: `+try-failover` 05:11:50.061, `+switch-master` 05:11:51.436 (1,4 с; около 9 с от остановки); команды Sentinel висели из-за DNS около 2,5 минуты, после возврата кворум 3 из 3, `valkey-official-2` вернулся репликой                                                                 |
| `valkey-operator`    | мастер шарда 0 `valkey-valkey-cluster-0-0-0` и реплика шарда 2 `valkey-valkey-cluster-2-1-0` | шард 0 подхватила реплика `valkey-valkey-cluster-0-1-0` в `ru-central1-d`; мастера шардов 1 и 2 в `ru-central1-f` не менялись; `cluster_state:ok`, `cluster_slots_assigned:16384`, `cluster_slots_fail:0`; во время отказа 4 пода Running и 2 Pending, после возврата 6 Running и 3 мастера, конфликтов слотов нет |


**DNS как причина, а не кворум.** На стенде A/D/F работали две реплики CoreDNS — в `ru-central1-a` (`rc1a-redis-umur`) и `ru-central1-d`; после остановки зоны A мёртвый endpoint оставался в сервисе `kube-dns` с 05:12:09 до 05:14:44 (около 2,5 минуты), пока узел не стал `Ready`. Sentinel у CloudPirates и официального чарта Valkey анонсирует себя и мастер по FQDN, разрешение имени шло на мёртвый адрес, и каждый вызов `getaddrinfo` блокировал поток Sentinel примерно на 20 с. Отсюда минимум 1 из 3 отвечавших Sentinel у CloudPirates, неотвечающие команды и 0 из 3 у официального чарта Valkey в окне, затем кворум вернулся к 3 из 3. `dnsConfig` (`timeout: 1`, `attempts: 2`, `ndots: 2`) у CloudPirates ограничивает один запрос примерно двумя секундами, но окно задаёт время удаления мёртвого endpoint. У groundhog2k адреса заданы IP, его DNS не затронул — но кворум подводит устаревший список Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)). Практический вывод: для Sentinel-вариантов с FQDN смотрите не только на кворум, но и на DNS — при отказе зоны окно недоступности Sentinel длится, пока Kubernetes не уберёт мёртвый endpoint.

### DNS-матрица: NodeLocal DNSCache

Повторный замер 2026-12-18 на `main` (`eba8c28`), стенд A/D/F: шесть узлов 2 vCPU / 8 ГиБ, Kubernetes 1.35.1, CoreDNS три реплики в зонах `ru-central1-a`, `ru-central1-d`, `ru-central1-f`, `kube-dns-autoscaler` на время ячейки остановлен. NodeLocal DNSCache 1.26.4 ставился официальным манифестом (`E2E_NODELOCALDNS_MANIFEST`) в `kube-system`, из манифеста убраны метки `addonmanager.kubernetes.io/mode: Reconcile` и `kubernetes.io/cluster-service: "true"`: Managed K8s удаляет с ними DaemonSet через 10–20 с после старта. Ячейки `dns` и `zone` прогнаны с NodeLocal и без него только для `redis-cloudpirates`. Окно — от первого отказа пробы Sentinel до восстановления, кворум — минимум `SENTINEL ckquorum`.

| Отказ | NodeLocal | DNS-окно, с | Кворум min |
| --- | --- | ---: | ---: |
| `dns`: CoreDNS `scale 0` на 180 с | выкл | 213,1 | 3 |
| `dns`: CoreDNS `scale 0` на 180 с | вкл | 212,5 | 3 |
| `zone`: остановлен узел с репликой CoreDNS | выкл | 70,2 | 1 |
| `zone`: остановлен узел с репликой CoreDNS | вкл | 11,3 | 1 |

Все четыре ячейки действительны: по три готовые реплики CoreDNS в трёх зонах, у ячеек с NodeLocal поды `k8s-app=node-local-dns` стояли в `kube-system` до и во время замера, до ячейки NodeLocal был выключен. В ячейке `zone` без NodeLocal остановлен узел `rc1a-redis-icod`, с NodeLocal — `rc1f-redis-igik`. Перед остановкой узла сценарий ждёт `Ready` всех реплик CoreDNS: без этого новая реплика не успевала попасть в Endpoints сервиса `kube-dns`, и окно получалось нулевым.

**Выводы.**

- При полном отказе CoreDNS NodeLocal DNSCache окно не сокращает: 213,1 → 212,5 с у `redis-cloudpirates`, кворум 3 из 3 в обеих ячейках. NodeLocal — кэш перед тем же `kube-dns`: пока запись в кэше жива, ответ берётся локально, но на промахе или после истечения TTL запрос уходит в CoreDNS, который в этой ячейке погашен, и снова висит на мёртвом адресе. Модель из `e2e/DESIGN.md` о падении окна до единиц секунд при 2+ репликах CoreDNS на стенде не подтвердилась.
- При остановке узла с репликой CoreDNS единичный замер с NodeLocal дал меньшее окно у `redis-cloudpirates` (70,2 → 11,3 с), но узлы и зоны разные, а кворум в обеих ячейках просел до 1 из 3. В прошлом прогоне было 162,7 → 21,5 с, в повторном — 70,2 → 11,3 с: цифры зависят от узла и зоны, стабильного сокращения до единичных секунд и сохранения кворума включение кэша не гарантирует.
- `dnsConfig` в `helm/redis-cloudpirates/values.yaml` (`timeout: 1`, `attempts: 2`, `ndots: 2`) при включённом NodeLocal остаётся нужен: кэш не убирает зависание `getaddrinfo` на мёртвом адресе и перебор search-доменов для коротких имён. Он ограничивает худший случай одного запроса, а окно при отказе DNS всё равно определяется тем, когда Kubernetes уберёт мёртвый endpoint.

### Полный набор e2e

Полный набор e2e на стенде A/D/F (шесть узлов 2 vCPU / 8 ГиБ, зоны A/D/F,
Kubernetes 1.35.1, 2026-12-20) проходит четыре установки, четыре отказа мастера
под нагрузкой и проверку потери записей — 12 из 12. Отчёт складывается в
`e2e/artifacts/<run-id>/` (каталог в `.gitignore`, в репозиторий отчёты не
попадают); как запускать — в `e2e/README.md`.

Подтверждение записи в e2e идёт через `WAIT N`, где N — число реплик варианта
(2 у Sentinel-схем, 1 у кластерной схемы). Поэтому `t_first_write` в таблице — это
время до первой подтверждённой записи после обрыва соединения, и оно больше
ручных замеров, где запись подтверждалась одним клиентом: writer ждёт, пока
запись примет каждая реплика.

| Вариант              | Установка | Новый мастер | Первая подтверждённая запись | Потеря подтверждённых |
| -------------------- | --------- | ------------ | ---------------------------- | --------------------- |
| `redis-cloudpirates` | pass      | 3,2 с        | 15,6 с                       | 0                     |
| `redis-groundhog2k`  | pass      | 3,7 с        | 14,2 с                       | 0                     |
| `valkey-official`    | pass      | 2,9 с        | 37,0 с                       | 0                     |
| `valkey-operator`    | pass      | 7,1 с        | 7,8 с                        | 0                     |

Версии стенда: Redis 8.12.2, Valkey 9.2.2, чарты groundhog2k 2.5.5,
CloudPirates 0.42.8, официальный чарт Valkey 1.1.1, оператор 0.10.1. Подтверждённых
записей не теряет ни один вариант.

### Две копии в разных namespace

Отдельная проверка — штатная ситуация, когда два приложения ставят один и тот
же чарт в общий кластер, каждое в свой namespace. Release name и values у
копий одинаковые, поэтому метки подов совпадают (`app.kubernetes.io/instance: redis-cloudpirates`). Kubernetes выбирает поды по метке в пределах namespace,
и spread-ограничения тоже считаются по namespace, так что это не коллизия:
копии не видят друг друга, каждая раскладывается по зонам и узлам, а замер
идёт только по одной.

Сценарий `test_coexistence` (`pytest -m coexistence`) ставит по две копии
каждого варианта в namespace `<namespace>-a` и `<namespace>-b` и проверяет,
что поды копий не пересекаются, число подов каждой копии равно ожидаемому,
поды данных стоят в трёх зонах (у кластера — мастера), маркерный ключ из `a`
не виден в `b`, хеш-теги копий (`{lab-a}`, `{lab-b}`) попадают в разные слоты,
а отказ мастера `a` не меняет мастер `b`, не рвёт запись в `b` и не трогает
ключи `b`. Метрики обеих копий приходят в VictoriaMetrics по одной серии на
под (`redis_up`, `redis_connected_clients`, `count by (namespace, pod)`) без
дублей и лишних серий. После проверки копия `b` удаляется автоматически:
Helm-релизы и CR снимаются, namespace `<namespace>-b` удаляется, после чего
сценарий ждёт исчезновения PVC и PV и проверяет, что копия `a` с маркером жива.
Общий оператор `valkey-operator` при этом остаётся. Общая посадка копий на
одни узлы записывается в отчёт, но ошибкой не считается.

Прогон A/D/F 2026-12-20 по каждому варианту отдельно: все инварианты
выполняются у обеих копий. У Sentinel-вариантов по три пода на копию в трёх
зонах и на трёх узлах, у кластера — по шесть подов, мастера в трёх зонах;
маркеры и хеш-теги не пересекаются, отказ мастера копии `a` не меняет копию
`b`, метрики приходят по одной серии на под без дублей. Копия `b` удаляется
вместе с PVC и PV, копия `a` остаётся живой.

| Вариант              | Поды a/b | Зоны a/b | Узлы данных a/b | Новый мастер a, с | Серии метрик a+b | Удалено копии b (PVC/PV) |
| -------------------- | -------- | -------- | --------------- | ----------------- | ---------------- | ------------------------ |
| `redis-cloudpirates` | 3/3      | 3/3      | 3/3             | 2,9               | 6 из 6           | 3/3                      |
| `redis-groundhog2k`  | 3/3      | 3/3      | 3/3             | 4,4               | 6 из 6           | 3/3                      |
| `valkey-official`    | 3/3      | 3/3      | 3/3             | 3,0               | 6 из 6           | 3/3                      |
| `valkey-operator`    | 6/6      | 3/3      | 6/6             | 7,9               | 12 из 12         | 6/6                      |

Ёмкость здесь упирается в квоту: восемь копий — это 30 PVC по 40 ГиБ, около
1,2 ТиБ. Квота SSD в Yandex Cloud считается по зонам (400 ГиБ на зону), и
вместе с загрузочными дисками узлов полный набор в неё не влезает, поэтому
сценарий запускается по подмножеству вариантов через `--variant`. Остальные
сценарии работают по копиям флагом `--copy`: у копии свой namespace и суффикс
в отчёте (`redis-cloudpirates-a`). Замер выполняется по копии `a`, копия `b`
стоит контролем — `test_performance` подтверждает инвариантом
`idle_copy_untouched`, что в `b` не появилось ключей профиля, мастер не
менялся, evictions и AOF не двигались. Подробности запуска — в
`e2e/README.md`, раздел «Две копии в разных namespace».

### Плановое обслуживание: drain узла

Сценарий `test_drain` на стенде A/D/F (шесть узлов 2 vCPU / 8 ГиБ, по два в
зоне, 2026-12-20) выполняет по каждому узлу
`kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` без
`--dry-run`, а в `finally` возвращает узел через `kubectl uncordon`. На шести
узлах у пода с зональным PVC есть второй узел своей зоны, и под переезжает туда,
не нарушая pinning: все шесть drain завершились без таймаута. На втором узле
зоны к моменту его drain уже стоят поды с первого узла, поэтому число подов и
время drain у него больше.

| Узел              | Зона            | Подов до drain | Вытеснено | `drain_completed` | Время drain, с |
| ----------------- | --------------- | -------------- | --------- | ----------------- | -------------- |
| `rc1a-redis-acej` | `ru-central1-a` | 8              | 4         | да                | 5,7            |
| `rc1a-redis-ynyt` | `ru-central1-a` | 16             | 12        | да                | 64,8           |
| `rc1d-redis-oxep` | `ru-central1-d` | 9              | 5         | да                | 4,7            |
| `rc1d-redis-oxur` | `ru-central1-d` | 11             | 7         | да                | 54,2           |
| `rc1f-redis-ivez` | `ru-central1-f` | 8              | 4         | да                | 3,7            |
| `rc1f-redis-ohyv` | `ru-central1-f` | 12             | 8         | да                | 38,9           |

Восстановление после `uncordon` — по каждому варианту отдельно, секунды:

| Вариант              | `rc1a-redis-acej` | `rc1a-redis-ynyt` | `rc1d-redis-oxep` | `rc1d-redis-oxur` | `rc1f-redis-ivez` | `rc1f-redis-ohyv` | Здоровье, пока узел в `cordon` |
| -------------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- | ------------------------------ |
| `redis-cloudpirates` | 5,6               | 6,0               | 5,9               | 6,0               | 5,7               | 5,7               | да на всех шести               |
| `redis-groundhog2k`  | 5,3               | 5,3               | 5,2               | 5,3               | 5,3               | 5,2               | да на всех шести               |
| `valkey-official`    | 5,6               | 5,5               | 5,6               | 5,5               | 5,9               | 5,6               | да на всех шести               |
| `valkey-operator`    | 9,4               | 9,7               | 9,5               | 9,5               | 9,7               | 9,4               | да на всех шести               |

Остальные инварианты выполняются: узлы после `uncordon` `Ready` и не
`cordoned`, поды вариантов вернулись, вытеснение не превысило бюджет PDB.
Артефакт прогона хранит по каждому узлу список подов до drain, вытесненные
поды, время, здоровье до и после и хвост вывода `kubectl drain`. Известное
ограничение `redis-groundhog2k` с устаревшими IP в Sentinel
([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)) в этом
прогоне drain не проявилось: `healthy_after_drain` — да на всех узлах.

### Пропускная способность и задержка

Замер `test_performance` шёл на стенде A/D/F: шесть узлов 2 vCPU / 8 ГиБ, по два
в зоне `ru-central1-a`, `ru-central1-d` и `ru-central1-f`, 2026-12-20.
Набор из девяти профилей: `pipeline-64b`, `pipeline-1kb`, `mixed-1kb`,
`pipeline-8kb`, `payload-20kb`, `payload-100kb`, `payload-120kb`,
`latency-1kb` и `saturation-1kb`. Все четыре варианта покрывают все девять
профилей — 36 замеров, у каждого `no_failover_during_benchmark = true` и
`benchmark_retries = 0`. Замеры идут со снятым мониторингом: Grafana, VMAlert
и скрейпы дают дополнительную нагрузку и мешают сравнивать движки.
Клиент — `redis-benchmark` с закреплённым образом Redis 8.12.2, один и тот же
для Redis и Valkey: иначе сравнивались бы не движки, а версии протокола.
Клиентские поды стоят на всех трёх зонах, а каждый мастер меряется из соседней
зоны — замер с того же узла идёт через loopback и даёт на порядок больше, так
что таблица описывала бы раскладку подов. SET и GET — отдельные вызовы; кластер
меряется по каждому шарду литеральным хеш-тегом, поэтому GET читает записанное,
а не промахивается мимо слота. В `pipeline-64b` 192 клиента и 4 потока,
в `payload-20kb` и `pipeline-8kb` — по 400 МБ данных. AOF за диском успевал
везде (`aof_kept_up = true`), вытеснений нет (`evicted_keys = 0`).

#### `pipeline-64b` (64 Б)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 122,1      | 519,8      | 20,3        | 71          |
| `redis-groundhog2k`  | 162,0      | 629,9      | 18,6        | 70          |
| `valkey-official`    | 136,1      | 570,2      | 20,7        | 71          |
| `valkey-operator`    | 333,7      | 943,5      | 46,8        | 72          |

#### `pipeline-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 6,69       | 127,1      | 66,8        | 78          |
| `redis-groundhog2k`  | 7,05       | 142,6      | 40,8        | 50          |
| `valkey-official`    | 6,47       | 135,8      | 34,0        | 52          |
| `valkey-operator`    | 17,8       | 350,8      | 75,6        | 201         |

#### `mixed-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 7,00       | 128,7      | 22,0        | 48          |
| `redis-groundhog2k`  | 7,49       | 137,5      | 17,2        | 32          |
| `valkey-official`    | 7,22       | 132,9      | 18,4        | 43          |
| `valkey-operator`    | 17,6       | 365,9      | 30,9        | 53          |

#### `pipeline-8kb` (8 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 2,06       | 21,8       | 27,4        | 57          |
| `redis-groundhog2k`  | 2,29       | 27,9       | 20,0        | 50          |
| `valkey-official`    | 2,23       | 22,6       | 21,1        | 48          |
| `valkey-operator`    | 5,70       | 67,9       | 34,4        | 62          |

#### `payload-20kb` (20 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,28       | 6,80       | 8,9        | 38          |
| `redis-groundhog2k`  | 0,28       | 7,13       | 7,3        | 35          |
| `valkey-official`    | 0,31       | 6,97       | 7,0        | 33          |
| `valkey-operator`    | 0,72       | 18,4       | 10,8        | 96          |

#### `payload-100kb` (100 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,18       | 1,43       | 7,1        | 39          |
| `redis-groundhog2k`  | 0,21       | 1,58       | 6,6        | 23          |
| `valkey-official`    | 0,21       | 1,54       | 7,4        | 28          |
| `valkey-operator`    | 0,56       | 3,75       | 10,1        | 33          |

#### `payload-120kb` (120 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,18       | 1,33       | 9,0        | 32          |
| `redis-groundhog2k`  | 0,21       | 1,44       | 7,5        | 30          |
| `valkey-official`    | 0,21       | 1,50       | 7,9        | 33          |
| `valkey-operator`    | 0,55       | 3,64       | 11,3        | 34          |

#### `latency-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,33       | 0,34       | 4,2        | 7           |
| `redis-groundhog2k`  | 0,36       | 0,31       | 3,8        | 6           |
| `valkey-official`    | 0,35       | 0,36       | 4,1        | 8           |
| `valkey-operator`    | 0,87       | 0,83       | 7,5        | 30          |

#### `saturation-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 2,04       | 118,6      | 24,0        | 23          |
| `redis-groundhog2k`  | 2,48       | 133,3      | 23,0        | 18          |
| `valkey-official`    | 2,61       | 133,2      | 21,2        | 28          |
| `valkey-operator`    | 6,43       | 352,5      | 40,4        | 27          |

CPU узла — пиковая загрузка одного узла за замер по kubelet summary, процент от
ёмкости узла (2 vCPU). Единственный показатель выше 100 % — 201 % у
`valkey-operator` в `pipeline-1kb` (4,03 ядра при ёмкости 2): это единичный
пиковый сэмпл, в выводы он не берётся.

Что видно:

- **Узел 2 vCPU близок к пределу на мелких пайплайнах.** Пик загрузки узла —
32–78 % в большинстве профилей, а у `valkey-operator` на
`payload-20kb` — 96 %. Серверная задержка при этом остаётся микросекундной:
p50 на 64 Б — 1 мкс, p99 — 1–5 мкс на GET и SET; на крупных значениях
серверная p99 SET растёт до 19–44 мкс, но запись там определяет сеть, а не
разбор команд.
- **Движок при одинаковой топологии даёт сопоставимые цифры, а не кратный
выигрыш.** `redis-cloudpirates` (Redis 8.12.2) и `valkey-official` (Valkey
9.2.2) — одна топология Sentinel с одним мастером. На 64 Б Valkey пишет
136,1 против 122,1 тыс. SET (+11 %) и читает 570,2 против 519,8 тыс. GET
(+10 %); на 1 КиБ запись практически одинаковая (6,47 против 6,69 тыс.), а
чтение выше на 7 % (135,8 против 127,1 тыс.). На 8–120 КиБ разница в пределах
10–20 %, на `mixed-1kb` — 3–7 %. Устойчивого преимущества движка эти замеры
не показывают: замена Redis на Valkey сама по себе стенд не ускоряет.
- **Упаковка чарта меняет цифры сильнее, чем движок.**
`redis-cloudpirates` и `redis-groundhog2k` — один Redis и одна топология
Sentinel, различается чарт. Groundhog2k на 64 Б даёт 162,0 против 122,1 тыс.
SET (+33 %) и 629,9 против 519,8 тыс. GET (+21 %), на 1 КиБ — 7,05 против
6,69 тыс. SET и 142,6 против 127,1 тыс. GET (+12 %), на `mixed-1kb` — +7 % по
обоим запросам. Загрузка узла у обоих близкая (70–71 % на 64 Б). Это разница
не движка, а сайдкаров и раскладки подов по узлам, и в этом прогоне она
заметно больше разницы Redis против Valkey.
- **Кластер складывает шарды, но на шард выходит меньше одного мастера.**
Три шарда `valkey-operator` дали 333,7 тыс. SET и 943,5 тыс. GET на 64 Б
против 162,0 тыс. и 629,9 тыс. у лучшего Sentinel-варианта — 2,1× и 1,5×.
На шард это 111 тыс. SET и 315 тыс. GET, то есть меньше, чем даёт один мастер
Sentinel (122–162 тыс. и 520–630 тыс.). На 1 КиБ кластер даёт 17,76 тыс. SET
и 350,8 тыс. GET против 7,05 и 142,6 тыс. — 2,5×, но на шард снова ниже.
Выигрыш даёт число мастеров, а не движок, и цена — клиент, который раскладывает
ключи по слотам.
- **Запись упирается в число команд в полёте и RTT.** Для write-профилей
rps ≈ (клиенты × пайплайн) / RTT: 48×16 и 6×4 дают 122–162 тыс. и
6,5–7,5 тыс. на разных объёмах значения, потому что RTT между зонами —
около 5 мс. AOF за диском успевал везде (`aof_kept_up = true`), то есть
замерялась не перезапись. Поэтому «мощнее» в профилях записи растит объём
выборки, а не число команд.
- **`saturation-1kb` не про запись.** Две копии клиента бьют в один мастер
одновременно, но с мелким пайплайном записи (2×2), поэтому SET в нём ниже,
чем у одиночного клиента с 6×4, — сравнивать их нельзя. Профиль показывает
предел чтения: 118,6–133,3 тыс. GET у Sentinel-вариантов и 352,5 тыс. у
кластера из трёх шардов (2,6× к лучшему Sentinel).
- **Задержка без пайплайна — это RTT, а не движок.** Одиночный клиент даёт
312–359 запросов в секунду (2,8–3,2 мс на запрос) при RTT между зонами около
3–5 мс. У кластера в таблице 829–875 запросов в секунду — это сумма по трём
шардам, то есть примерно 280 запросов на шард. Разницу движков показывает
серверная p99 из `INFO latencystats` — единицы микросекунд.

**Диск стенда.** `network-ssd` считает производительность блоками по 32 ГиБ:
один блок — 1000 IOPS и 15 МБ/с на запись, два — вдвое больше. В values всех
четырёх вариантов диск — 40 ГиБ (два блока), на нём `dd oflag=direct` даёт
30,9 МБ/с. Профили записи от размера диска почти не зависят: при мелком
пайплайне запись ограничена RTT, а не диском. Запас в 30 МБ/с нужен не этим
профилям, а перезаписи AOF, RDB-снимку и загрузке датасета — они идут на том
же диске и делят его пропускную способность с замерами.

Память после профиля 20 КиБ — 468–478 МБ на мастер у Sentinel-вариантов и
1437 МБ суммарно по трём мастерам у кластера (около 479 МБ на шард).
Вытеснений нет ни у кого. Методика, профили и переменные окружения — в
`e2e/README.md`, раздел «performance-режим».

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы Redis и Valkey из ArtifactHub и GitHub для обычного Kubernetes. Отбор механический: вне охвата — Bitnami и форки на его образах, архивные репозитории и проекты без коммитов 12 месяцев. Блокером считаются только неполучение образа (зашит `latest` или образ не опубликован) и невозможность установки (несовместимость с Kubernetes 1.35 или коммерческая лицензия).

Не подходят для обычного кластера [opensuse-valkey](https://build.opensuse.org/package/show/openSUSE:Factory/valkey-image) (OBS-пакет образа вместо чарта) и [canonical/redis-k8s-operator](https://github.com/canonical/redis-k8s-operator) (Juju-чарм): `helm install` и `kubectl apply` для них не работают. [OT-CONTAINER-KIT/redis-operator](https://github.com/OT-CONTAINER-KIT/redis-operator) 0.28.0 выведен из-за неисправленного upstream-дефекта ([#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978)): том под `/node-conf` не монтируется, после пересоздания пода узел стартует одиночным мастером, шард остаётся с `cluster_slots_fail`, а CR показывает 3/3. Обход `storage.nodeConfVolume: true` — флаг в CR, а не исправление; 0.28.0 (2026-12-07) — последний релиз, #1978 открыт.

Ошибка в чарте проект не исключает: три варианта ждут исправления. У [start-codex/valkey-helm-chart](https://github.com/start-codex/valkey-helm-chart/blob/main/values.yaml) зашит `tag: "latest"` для образа Chainguard — нужен пин по digest или `valkey/valkey` с тегом. Встроенные чарты [SAP/redis-operator](https://github.com/SAP/redis-operator/blob/main/pkg/operator/data/charts/redis/values.yaml) и [SAP/valkey-operator](https://github.com/SAP/valkey-operator/blob/main/pkg/operator/data/charts/valkey/values.yaml) несут `bitnami/redis:7.2.5` и `bitnami/valkey:8.1.2` — нужна возможность переопределить образ в CR.

Отсутствие PDB, standalone вместо репликации и отсутствие Sentinel к исключению не приводят: такие варианты тестируются как есть, их поведение при `drain` и отказе — результат сравнения.

Граница проходит по коммитам, а не релизам: [hyperspike/valkey-operator](https://github.com/hyperspike/valkey-operator) с релизом [v0.5.4 от 2026-12-18](https://github.com/hyperspike/valkey-operator/releases/tag/v0.5.4) и последним коммитом 2026-12-18 в охвате; [magefleet/helm-chart-redis](https://github.com/magefleet/helm-chart-redis) с последним коммитом 2025-11-09 — нет; [alauda/redis-operator](https://github.com/alauda/redis-operator) без релизов, но со свежими коммитами, в охвате и ставится из репозитория.

Из 32 вариантов (20 чартов и 12 операторов) 28 тестируются сразу, 3 ждут исправления, 1 выведен из-за дефекта оператора. В репозитории собраны четыре варианта, остальные добавляются по одному-два за прогон.

## Удаление

```bash
helm uninstall redis-groundhog2k redis-cloudpirates valkey-official -n redis-valkey-lab 2>/dev/null
helm uninstall valkey-operator -n valkey-operator 2>/dev/null
helm uninstall vmks -n vmks 2>/dev/null
helm uninstall traefik -n traefik 2>/dev/null
helm uninstall prometheus-operator-crds -n vmks 2>/dev/null
kubectl delete namespace redis-valkey-lab vmks traefik 2>/dev/null
kubectl delete priorityclass vmks-critical --ignore-not-found

cd terraform
terraform destroy
```

PVC, созданные из `volumeClaimTemplates`, переживают и удаление StatefulSet, и `helm uninstall`: при пустом `persistentVolumeClaimRetentionPolicy` Kubernetes оставляет их (по умолчанию `Retain`). Так ведут себя все три Helm-варианта: у CloudPirates 0.42.8 ключа `persistence.keepPvc` нет вообще, а `storage.keepPvc` у groundhog2k действует только в non-HA режиме. Поэтому после `helm uninstall` остаются PVC и диски CSI; удаляет их `kubectl delete namespace redis-valkey-lab` или явный `kubectl delete pvc -n redis-valkey-lab --all`. С VMCluster (три vmstorage по 10 ГиБ и три vmselect по 1 ГиБ) и Grafana (1 ГиБ) то же самое — их PVC удаляет `kubectl delete namespace vmks`. Проверьте `kubectl get pv` и `yc compute disk list` перед `terraform destroy`, иначе сеть и кластер не удалятся из-за оставшихся дисков.

CRD из VictoriaMetrics Helm при `uninstall` не удаляет: объекты из каталога `crds/` остаются в кластере. У `prometheus-operator-crds` CRD рендерятся шаблонами, поэтому `helm uninstall prometheus-operator-crds` их удаляет. При `terraform destroy` оставшиеся CRD уходят вместе с кластером, поэтому отдельных команд не нужно.

Yandex Cloud вместе с сетью создаёт группу безопасности по умолчанию (`default-sg-<network_id>`, флаг `default_for_network: true`) с открытым в обе стороны доступом. В state её нет, но отдельно удалять её не нужно: API отказывает в ручном удалении («Can't delete default security group ... manually»), а `terraform destroy` удаляет сеть вместе с этой группой. После destroy проверяйте только диски: `yc compute disk list`.

## Заключение: ответы на вопросы

**1. Переживают ли запись и чтение отказ мастера?**  
Да, все четыре варианта.

**2. Сколько длится переключение мастера?**  
В полном прогоне e2e на стенде A/D/F минимальное время до нового мастера у `valkey-official` — 2,9 с; второй вариант `redis-cloudpirates` +10 %, третий вариант `redis-groundhog2k` +28 %, четвёртый вариант `valkey-operator` +145 %. При отказе зоны с мастером Sentinel-варианты переключались примерно за секунду. При отказе узла с мастером на неперерываемом стенде A/D/F новый мастер появился через 5,4–6,5 с от начала остановки (`redis-cloudpirates` и `valkey-official`), а `valkey-operator` подхватил шард 2 репликой.

**3. Как быстро проходит первая подтверждённая запись после обрыва?**  
В полном прогоне e2e на стенде A/D/F первая подтверждённая запись после обрыва быстрее всего у `valkey-operator` — за 7,8 с; второй вариант `redis-groundhog2k` +82 %, третий вариант `redis-cloudpirates` +100 %, четвёртый вариант `valkey-official` +374 %. Writer ждёт подтверждения от каждой реплики (`WAIT N`), поэтому это дольше ручных замеров.

**4. Теряются ли записи, которые клиент получил подтверждёнными?**  
Нет. В прогоне e2e на стенде A/D/F подтверждённые записи сохранили все четыре варианта — потерь 0 из 810 у `redis-cloudpirates`, 0 из 723 у `redis-groundhog2k`, 0 из 767 у `valkey-official` и 0 из 978 у `valkey-operator`. AOF включён везде (`appendonly yes`, `appendfsync everysec`), поэтому при отказе диска или всех копий граница потери — около секунды записей, а не всё с последнего RDB-снимка.

**5. Что происходит при отказе зоны?**  
Замер на неперерываемом стенде A/D/F (шесть узлов 2 vCPU / 8 ГиБ, по два в зоне, Kubernetes 1.35.1, две реплики CoreDNS), отказ зоны `ru-central1-a`: `NotReady` через 3–9 с, обе ВМ перезапущены instance group и в `RUNNING` через 94 с, узлы `Ready` через 132 и 173 с. Шесть подов с зональными PVC оставались `Pending` с 11 по 189 с — планировщик не мог поставить их в чужие зоны из-за node affinity тома и пода, а в своей зоне не было `Ready`-узлов; все 18 подов вернулись в `Running` через 213 с (около 3,5 минуты), раскладка 1/1/1 и по два пода оператора на зону восстановилась. Кворум и слоты пережили отказ. Единственное переключение мастера — у `valkey-official`: на `valkey-official-0` за 1,4 с (`+switch-master`, около 9 с от остановки). `redis-cloudpirates` не переключался (мастер в `ru-central1-f`), но из-за DNS-окна отвечал 1 из 3 Sentinel. `redis-groundhog2k` мастер не менялся, но из-за устаревших записей Sentinel после прошлого отказа узла `ckquorum` показывал `NOQUORUM 2 usable Sentinels` ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)). `valkey-operator` подхватил шард 0 репликой в `ru-central1-d` при `cluster_state:ok` и `slots_fail:0`.

**6. Что даёт плановое обслуживание узла?**  
Замер на стенде A/D/F (шесть узлов 2 vCPU / 8 ГиБ, по два в зоне): на шести узлах под с зональным PVC переезжает на второй узел своей зоны, поэтому все шесть `kubectl drain` завершились за 3,7–64,8 с без таймаута и без потери бюджета PDB. Минимальное время восстановления после `uncordon` у `redis-groundhog2k` — 5,2–5,3 с; второй вариант `valkey-official` +6 % к минимуму, третий вариант `redis-cloudpirates` +8 %, четвёртый вариант `valkey-operator` +81 %. Здоровье под `cordon` сохранили все четыре варианта на всех шести узлах; известное ограничение `redis-groundhog2k` с устаревшими IP в Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)) в этом прогоне drain не проявилось.

**7. Когда Sentinel теряет кворум при отказе зоны — виноват кворум или DNS?**  
DNS. На неперерываемом стенде A/D/F с двумя репликами CoreDNS окно длилось с 05:12:09 до 05:14:44 (около 2,5 минуты), пока мёртвый endpoint не убрали из `kube-dns`: в окне отвечал минимум 1 из 3 Sentinel у CloudPirates и 0 из 3 у официального чарта Valkey. Sentinel у CloudPirates и официального чарта Valkey анонсирует себя и мастер по FQDN: `getaddrinfo` на мёртвый адрес блокировал поток Sentinel примерно на 20 с. У `redis-groundhog2k` адреса заданы IP, DNS его не затронул; кворум у него падает по другой причине — из-за устаревших записей Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)). В values CloudPirates задан `dnsConfig` (`timeout: 1`, `attempts: 2`, `ndots: 2`), он сокращает худший случай одного запроса до ~2 с, но общий вывод — смотреть и на DNS, а не только на кворум. NodeLocal DNSCache по замерам DNS-матрицы окно не сокращает: при полном отказе CoreDNS минимальное окно 212,5 с с кэшем, без кэша +0,3 %, кворум 3 из 3 в обеих ячейках; при остановке узла с репликой CoreDNS единичный замер с кэшем — 11,3 с, без кэша +521 %, в прошлом прогоне 21,5 против 162,7 с (+657 %), но узлы и зоны разные, а кворум в обеих ячейках просел до 1 из 3. `dnsConfig` в values CloudPirates по-прежнему нужен (подробнее — раздел «DNS-матрица: NodeLocal DNSCache»).

**8. Даёт ли Valkey выигрыш в производительности, что важнее — движок (Redis или Valkey) или топология (Sentinel или шардированный кластер), и когда `valkey-operator` выигрывает, а когда нет?**  
Движок здесь — Redis против Valkey, топология — один мастер с репликами и Sentinel против шардированного кластера из трёх мастеров; сам по себе движок выигрыша в разы не даёт. В замере на стенде A/D/F Valkey 9.2.2 с официальным чартом против Redis 8.12.2 CloudPirates при одинаковой топологии: на 64 Б максимальная запись у `valkey-official` — 136,1 тыс. SET, у `redis-cloudpirates` −10 % от максимума (122,1 тыс.); максимальное чтение тоже у `valkey-official` — 570,2 тыс. GET, у `redis-cloudpirates` −9 % (519,8 тыс.). На 1 КиБ запись практически одинаковая: максимальная у `redis-cloudpirates` — 6,69 тыс. SET, у `valkey-official` −3 % (6,47 тыс.); максимальное чтение у `valkey-official` — 135,8 тыс. GET, у `redis-cloudpirates` −6 % (127,1 тыс.). На 8–120 КиБ разница в пределах 10–20 %. Выигрыш даёт топология: максимальная пропускная способность на 64 Б у `valkey-operator` — 333,7 тыс. SET и 943,5 тыс. GET; второй вариант `redis-groundhog2k` −51 % по SET и −33 % по GET от максимума (162,0 и 629,9 тыс.), третий вариант `valkey-official` −59 % и −40 % (136,1 и 570,2 тыс.), четвёртый вариант `redis-cloudpirates` −63 % и −45 % (122,1 и 519,8 тыс.). Это 2,1× и 1,5× к лучшему Sentinel-варианту, но на один шард кластер медленнее лучшего мастера Sentinel: у него 111 тыс. SET (−31 % к 162,0 тыс.) и 315 тыс. GET (−50 % к 629,9 тыс.), то есть ниже любого Sentinel-варианта (122–162 и 520–630 тыс.). Упаковка чарта меняет цифры сильнее движка: на 64 Б максимальная запись у `redis-groundhog2k` — 162,0 тыс. SET, у `redis-cloudpirates` −25 % (122,1 тыс.); максимальное чтение тоже у `redis-groundhog2k` — 629,9 тыс. GET, у `redis-cloudpirates` −17 % (519,8 тыс.). Пик загрузки узла 2 vCPU — 32–78 % (96 % у `valkey-operator` на `payload-20kb`), то есть на мелких пайплайнах узел уже близок к пределу. Выигрыш `valkey-operator` в 2–3 раза — это сумма трёх мастеров, а не постоянное преимущество: на один шард кластер на 31 % медленнее по SET и на 50 % по GET лучшего мастера Sentinel (111 против 162,0 тыс. SET и 315 против 629,9 тыс. GET на 64 Б), горячий ключ и мультиключевые операции по шардам не раскладываются, данных подов вдвое больше (6 против 3), а переключение мастера дольше на 145 %, возврат после `uncordon` — на 81 %. Минимальная задержка p99 на `latency-1kb` у `redis-groundhog2k` — 3,8 мс; второй вариант `valkey-official` +8 % (4,1 мс), третий вариант `redis-cloudpirates` +11 % (4,2 мс), четвёртый вариант `valkey-operator` +97 % (7,5 мс).

**9. Какие версии актуальны и какие проекты не попали в стенд?**  
В стенде Redis 8.12.2 и Valkey 9.2.2, и это же актуально у вендоров; чарты groundhog2k 2.5.5, CloudPirates 0.42.8 и официальный чарт Valkey 1.1.1 несут те же версии, `redis_exporter` — v1.100.0. У `valkey-operator` 0.10.1 версия образа по умолчанию старше (9.0.0), в стенде `defaultImages.valkey` поднят вручную. Вне стенда остались проекты, которые нельзя поставить на обычный Kubernetes (opensuse-valkey, Juju-чарт canonical, DataDog с `kubeVersion` без 1.34 и 1.35), выведенный из-за неисправленного дефекта OT-CONTAINER-KIT/redis-operator и три варианта, ждущих исправления в чарте (start-codex с `latest`, SAP с образами Bitnami). Остальные дефекты — отсутствие PDB, standalone, отсутствие Sentinel — проект не исключают: такое поведение и есть результат сравнения.

## Issue

Сгруппировано по проектам: сначала upstream-issue, из-за которых в стенде есть обходы, затем задачи этого репозитория. Состояние — текущее.

**OT-CONTAINER-KIT/redis-operator**

- [#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978) — после удаления пода мастера пересозданный под поднимается одиночным мастером с одним слотом, шард остаётся с `cluster_slots_fail`, а оператор зацикливается на `cluster create`. Открыт; из-за него оператор выведен из стенда.
- [#1985](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1985) — `RedisCluster` остаётся `Ready` после потери шарда: здоровье проверяется только при переходе в `Ready`, а не постоянно. Исправление в `main` (PR [#2031](https://github.com/OT-CONTAINER-KIT/redis-operator/pull/2031), смержен 2026-12-12; мейнтейнер заменил повторную проверку через `pods/exec` на прямой `CLUSTER INFO` по лидерам), issue закрыт. В релиз исправление не попало: 0.28.0 (2026-12-07) — последний, вышел до мержа, поэтому доступно только сборкой из `main`. На возврат оператора в стенд это не влияет — он выведен из-за [#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978).

**DataDog/redis-cluster-kubernetes-operator**

- [#34](https://github.com/DataDog/redis-cluster-kubernetes-operator/issues/34) — `kubeVersion` в чарте исключает Kubernetes 1.34 и 1.35, установка на стенде невозможна. Открыт; вариант не тестируется.

**groundhog2k/helm-charts**

- [#1611](https://github.com/groundhog2k/helm-charts/issues/1611) — при `haMode.enabled` Sentinel работает сайдкаром в подах данных, а spread по зонам по умолчанию не задан: отказ зоны с двумя подами снимает кворум Sentinel. Закрыт 2026-11-23; в чарте 2.5.5 `topologySpreadConstraints` по-прежнему пуст, поэтому в стенде spread задан явно.
- [#1631](https://github.com/groundhog2k/helm-charts/issues/1631) — у чарта только `metrics.serviceMonitor`, опции `metrics.podMonitor` нет. Открыт; в стенде скрейп с подов задан собственным `VMPodScrape`.

**CloudPirates-io/helm-charts**

- [#1922](https://github.com/CloudPirates-io/helm-charts/issues/1922) — при заданном `pdb.maxUnavailable` чарт не обнуляет `pdb.minAvailable`, рендерит PDB с обоими полями, и `helm install` падает. Закрыт 2026-11-16, исправлено в 0.40.0; стенд ставит 0.42.8.
- [#2014](https://github.com/CloudPirates-io/helm-charts/issues/2014) — у чарта только `metrics.serviceMonitor`, опции `metrics.podMonitor` нет. Открыт; в стенде скрейп с подов задан собственным `VMPodScrape`.

**valkey-io/valkey-operator**

- [#893](https://github.com/valkey-io/valkey-operator/issues/893) — оператор не создаёт `PodMonitor`/`ServiceMonitor` для сайдкара экспортёра при `exporter.enabled`. Открыт; в стенде скрейп с подов задан собственным `VMPodScrape`.

**patsevanton/k8s-redis-valkey-lab**

- [#78](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/78) — воспроизведение дефекта OT-оператора на стенде, заменяет [#6](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/6): после отказа мастера пересозданный под не возвращается в кластер. На 0.28.0 не исправлено; логи и шаги — в upstream [#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978). Вариант выведен из стенда до появления upstream-исправления, повторить можно только после opt-in для `NODE_CONF_DIR`.
- [#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77) — `redis-groundhog2k`: после смены IP пода Sentinel помнит старый адрес, порог кворума растёт, и второй вытесненный под уже не переживается (`NOQUORUM`). Заменяет [#73](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/73); на чарте 2.5.5 кворум возвращает только `SENTINEL RESET`.
