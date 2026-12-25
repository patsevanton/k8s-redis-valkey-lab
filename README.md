# Redis и Valkey в Kubernetes: отказоустойчивость и замеры

## Содержание

- [Введение](#введение)
  - [Вопросы, на которые отвечает статья](#вопросы-на-которые-отвечает-статья)
- [Что разворачивается](#что-разворачивается)
  - [Выбор между Sentinel или кластерный режим](#выбор-между-sentinel-или-кластерный-режим)
- [Стенд](#стенд)
- [Установка вариантов](#установка-вариантов)
  - [Helm: Redis, чарт groundhog2k](#helm-redis-чарт-groundhog2k)
  - [Helm: Redis, чарт CloudPirates](#helm-redis-чарт-cloudpirates)
  - [Helm: официальный чарт Valkey](#helm-официальный-чарт-valkey)
  - [Установка оператора valkey-io](#установка-оператора-valkey-io)
  - [Установка CR ValkeyCluster](#установка-cr-valkeycluster)
- [Мониторинг: VictoriaMetrics, Grafana и Traefik](#мониторинг-victoriametrics-grafana-и-traefik)
- [Chaos Mesh](#chaos-mesh)
- [Сценарии сравнения](#сценарии-сравнения)
  - [Функциональность и версия](#функциональность-и-версия)
  - [Отказоустойчивость](#отказоустойчивость)
    - [Отказ мастера](#отказ-мастера)
    - [Потеря данных](#потеря-данных)
    - [Отказ узла](#отказ-узла)
    - [Отказ зоны](#отказ-зоны)
    - [Плановое обслуживание: drain узла](#плановое-обслуживание-drain-узла)
    - [Потеря сети между зонами](#потеря-сети-между-зонами)
  - [DNS-матрица: NodeLocal DNSCache](#dns-матрица-nodelocal-dnscache)
  - [Две копии в разных namespace](#две-копии-в-разных-namespace)
  - [Пропускная способность и задержка](#пропускная-способность-и-задержка)
- [Какие проекты не тестируются и почему](#какие-проекты-не-тестируются-и-почему)
- [Удаление](#удаление)
- [Заключение: ответы на вопросы](#заключение-ответы-на-вопросы)
- [Issue](#issue)

## Введение

В этой статье тестируются решения для запуска [Redis](https://github.com/redis/redis) и [Valkey](https://github.com/valkey-io/valkey) в Kubernetes на отказоустойчивость. Рассматриваются три Helm-чарта — community-чарты [groundhog2k/redis 2.5.6](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates/redis 0.42.11](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) плюс официальный чарт [valkey/valkey 1.1.1](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — и [оператор valkey-io](https://github.com/valkey-io/valkey-operator) для Valkey в кластерном режиме.  Terraform поднимает управляемый кластер в Yandex Cloud, а четыре варианта разворачиваются Helm-чартами и оператором одновременно на одних и тех же узлах, и дальше каждый проходит одинаковые проверки: отказ мастера, узла и зоны, плановое обслуживание. Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версий, потреблению ресурсов, пропускной способности и задержкам, ограничениям при эксплуатации.

### Вопросы, на которые отвечает статья

1. Переживают ли запись и чтение отказ мастера?
2. Сколько длится переключение мастера?
3. Как быстро проходит первая подтверждённая запись после обрыва?
4. Теряются ли записи, которые клиент получил подтверждёнными?
5. Что происходит при отказе зоны — с кворумом, слотами и подами на зональных дисках?
6. Что даёт плановое обслуживание узла: укладывается ли `kubectl drain` в бюджет PDB и возвращается ли вариант в норму?
7. Когда Sentinel теряет кворум при отказе зоны — виноват кворум или DNS?
8. Даёт ли Valkey выигрыш в производительности и что важнее — движок (Redis или Valkey) или топология (Sentinel или шардированный кластер)?
9. Когда `valkey-operator` выигрывает, а когда нет?

Ответы — в заключении, после разбора стенда и результатов прогона.

## Что разворачивается

Четыре варианта делятся на два семейства. В первом (три Helm-чарта) данные реплицируются, а мастера выбирает Sentinel: у [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он запущен сайдкаром в поде с данными, у [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — отдельными подами. Во втором ([оператор Valkey](https://github.com/valkey-io/valkey-operator)) Sentinel нет вообще: это кластерный режим, где три шарда разложены по узлам, а отказоустойчивость даёт реплика внутри шарда. Поэтому «3 шарда × 1 реплика, 6 подов» у оператора означает 3 мастера и 3 реплики, а не шесть экземпляров Sentinel.


| Вариант                                                                                                              | Режим                 | Версия       |
| -------------------------------------------------------------------------------------------------------------------- | --------------------- | ------------ |
| [`redis-groundhog2k`](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) (Helm, community-чарт)    | репликация + Sentinel | Redis 8.12.2 |
| [`redis-cloudpirates`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) (Helm, community-чарт) | репликация + Sentinel | Redis 8.12.2 |
| [`valkey-official`](https://github.com/valkey-io/valkey-helm/tree/main/valkey) (Helm, valkey-io)                     | репликация + Sentinel | Valkey 9.2.2 |
| [`valkey-operator`](https://github.com/valkey-io/valkey-operator) (оператор valkey-io)                               | Valkey Cluster        | Valkey 9.2.2 |

Из чего складывается число подов в каждом варианте:

| Вариант             | Поды с данными           | Поды Sentinel                      | Всего подов |
| ------------------- | ------------------------ | ---------------------------------- | ----------- |
| `redis-groundhog2k` | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3           |
| `redis-cloudpirates` | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3           |
| `valkey-official`   | 3 (1 мастер + 2 реплики) | 3 отдельных пода                   | 6           |
| `valkey-operator`   | 6 (3 шарда × 1 реплика)  | нет                                | 6           |


Столбец "Всего подов" — это поды с данными и Sentinel. Под оператора в подсчёт не входит. При отказе зоны под с зональным PVC другой узел не подхватывает: диск создан в зоне пода и получил node affinity, поэтому замена висит `Pending`, пока узел не вернётся. 

Во всех четырёх вариантах явно включены AOF (`appendonly yes`, `appendfsync everysec`) и `redis_exporter` в каждом поде с данными. AOF нужен, чтобы сравнение Redis и Valkey шло на одинаковой durability: при отказе диска или всех копий теряется не больше секунды записей, а не всё с последнего RDB-снимка.

Класс хранения задан явно (`yc-network-ssd`): StorageClass по умолчанию в кластере — `yc-network-hdd`. У HDD-диска блок размещения 256 ГиБ и около 300 IOPS на блок, у SSD — 32 ГиБ и 1000 IOPS на блок, то есть HDD даёт втрое меньше операций ввода-вывода и больше задержку. Redis и Valkey с `appendfsync everysec` и перезаписью AOF упираются именно в задержку записи, поэтому на HDD диск стал бы узким местом стенда и исказил замеры failover и потери записей.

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

Как поднять стенд и получить kubeconfig — в [docs/stand.md](docs/stand.md).

## Установка вариантов

Рабочие нагрузки кладутся в namespace `redis-valkey-lab`:

```bash
kubectl create namespace redis-valkey-lab
```

Для каждого варианта приведён полный текст values: те же файлы лежат в `helm/` и `operators/`.

### Helm: Redis, чарт groundhog2k

Репозиторий чарта: [https://github.com/groundhog2k/helm-charts/tree/master/charts/redis](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis). Версия чарта — 2.5.6.

```bash
helm repo add groundhog2k https://groundhog2k.github.io/helm-charts
helm repo update groundhog2k
helm upgrade --install redis-groundhog2k groundhog2k/redis \
  --version 2.5.6 -n redis-valkey-lab --create-namespace \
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
  # PodMonitor чарта — единственный источник скрейпа: /metrics на порт
  # exporter, только поды данных (у Sentinel нет exporter), в namespace релиза;
  # у копий <namespace>-a и -b свои PodMonitor. VM-оператор конвертирует его
  # в VMPodScrape. ServiceMonitor не включаем: он дал бы второй скрейп.
  serviceMonitor:
    enabled: false
  podMonitor:
    enabled: true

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

Репозиторий чарта: [https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis). Версия чарта — 0.42.11.

```bash
helm upgrade --install redis-cloudpirates oci://registry-1.docker.io/cloudpirates/redis \
  --version 0.42.11 -n redis-valkey-lab --create-namespace \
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
  # PodMonitor чарта (появился в 0.42.10) не включаем: он рендерит два endpoint
  # на тот же порт metrics — /metrics для Redis и /scrape для Sentinel, — и
  # каждый даёт свою серию redis_up на под. Используем VMPodScrape в
  # monitoring/redis-scrapes.yaml.
  podMonitor:
    enabled: false

# Sentinel анонсирует себя и мастер по DNS-имени headless-сервиса, а не по IP.
# Имена резолвятся при каждом подключении — к мастеру и между Sentinel, — то
# есть постоянно, а не один раз при старте.
#
# Пока IP неотвечающего пода CoreDNS числится в Endpoints сервиса kube-dns,
# Cilium в strict-режиме выбирает backend на каждый новый DNS-запрос: часть
# запросов попадает на живую реплику, часть — на мёртвую и молчит до таймаута
# резолвера.
#
# С настройками кластера по умолчанию (timeout: 5, attempts: 2) один вызов
# getaddrinfo на мёртвый адрес блокировал поток Sentinel примерно на 20 с;
# повторные разрешения снова могли попасть на мёртвую реплику, и Sentinel
# уходил в NOQUORUM.
#
# Основной наблюдавшийся случай — отказ зоны: реплика CoreDNS из остановленной
# зоны оставалась в Endpoints 162–309 с от начала вызова stop, то есть
# 149–297 с после того, как под перестал отвечать; в notReadyAddresses адрес
# не попадал. Устойчивое восстановление начиналось после удаления endpoint.
# Короткое окно бывает, когда запрос успевает попасть на живую реплику до
# удаления мёртвого endpoint; это не устойчивое восстановление DNS. Если DNS
# отвечает ошибкой, а не молчит, getaddrinfo не ждёт.
#
# timeout: 1 и attempts: 2 сокращают худший случай одного запроса до ~2 с, но
# не убирают повторные разрешения; длительность окна задаёт удаление endpoint.
# Число запросов в норме не растёт, меняется только время ожидания при отказе.
#
# ndots: 2 убирает перебор search-доменов для коротких имён из скриптов чарта
# (pod, headless-сервис): с ndots: 5 по умолчанию каждое такое имя даёт до
# пяти запросов вместо одного. Полный FQDN с пятью точками ndots не
# затрагивает.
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
  # PodMonitor чарта — единственный источник скрейпа: /metrics на порт metrics
  # (interval 30s), только поды данных (Sentinel с name: valkey-sentinel не
  # выбирается), namespaceSelector.matchNames своего namespace; у копий a и b
  # свои PodMonitor. VM-оператор конвертирует его в VMPodScrape.
  podMonitor:
    enabled: true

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
# Sentinel не поддерживаются. API молодой, для production не рекомендуется.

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

Скрейп с подов у каждого варианта один. Groundhog2k рендерит один endpoint `/metrics` на порт `exporter` и селектор только подов данных, Valkey — один endpoint на порт `metrics` (`interval: 30s`), селектор только подов данных и `namespaceSelector.matchNames` своего namespace. `metadata.namespace` в шаблонах нет, поэтому у копий в `<namespace>-a` и `<namespace>-b` свои `PodMonitor` в своих namespace и обе копии скрейпятся. В CloudPirates 0.42.11 `metrics.podMonitor` выключен: с включённым чарт рендерит два endpoint на порт `metrics` — `/metrics` для Redis и `/scrape` с `target=localhost:26379` для Sentinel, — и каждый под получает две серии `redis_up`. У valkey-operator своего `PodMonitor` нет (issue [#893](https://github.com/valkey-io/valkey-operator/issues/893)). Поэтому в `monitoring/redis-scrapes.yaml` остались только `VMPodScrape` `redis-cloudpirates` и `valkey-operator` с `namespaceSelector.any: true`; `ServiceMonitor` чартов выключен. С дефолтным VM-оператором выключение `metrics.podMonitor` оставляет сконвертированный `VMPodScrape` без `ownerReferences`, и он продолжает скрейпить; в `helm/victoriametrics/values.yaml` включён `victoria-metrics-operator.operator.enable_converter_ownership: true`, и на стенде проверено, что после удаления `PodMonitor` `VMPodScrape` исчезает сборщиком мусора через \~2 с (подробности — в [docs/monitoring.md](docs/monitoring.md)).

## Chaos Mesh

Для потери связи между зонами при живых узлах и kubelet — используется [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) 2.8.10. Он не входит в сравнение вариантов: controller-manager и `chaos-daemon` добавляют поды и память на узлах, поэтому он запускается после замеров производительности.

Установка, namespace-scoped values для `redis-valkey-lab` и правила уборки — в [chaos/README.md](chaos/README.md), значения Helm — в [chaos/values.yaml](chaos/values.yaml). Controller-manager видит только namespace стенда, dashboard/DNS-сервер/Prometheus выключены, `chaos-daemon` настроен на containerd, `pod-failure` использует `registry.k8s.io/pause:3.10`. Сценарий `test_network_partition` создаёт `NetworkChaos` с явными именами подов варианта и проб; описание режимов и ограничений — в разделе «Потеря сети между зонами».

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

Часть проверок автоматизирована через Python скрипты: как запускать — в
[e2e/README.md](e2e/README.md), как устроены сценарии — в [e2e/DESIGN.md](e2e/DESIGN.md).

Отказ пода, узла, зоны и сети — разные события, и данные и кворум
переживают их по-разному. Что именно проверяет каждый сценарий:

Ожидаемое поведение при отказе:

| Вариант              | Механизм выбора мастера        | Отказ пода мастера                                                                      | Отказ зоны с мастером                                          | Drain узла с мастером                                 | Сеть между зонами |
| -------------------- | ------------------------------ | --------------------------------------------------------------------------------------- | -------------------------------------------------------------- | ----------------------------------------------------- | ----------------- |
| `redis-groundhog2k`  | Sentinel-сайдкар               | новая реплика становится мастером, клиент переподключается по адресу из Sentinel        | Sentinel выбирает мастером реплику из живой зоны               | PDB пропускает один под; под с PVC ждёт возврата узла | Sentinel 2 из 3 в живых зонах повышают реплику; после снятия отрезанный под возвращается репликой |
| `redis-cloudpirates` | Sentinel-сайдкар и preStop-хук | около секунды до записи в нового мастера                                                | то же; кворум проседает, пока DNS держит endpoint мёртвой зоны | то же                                                 | то же; задержка и потери дают повторные попытки и таймауты writer, а не потерю подтверждённых записей сверх RPO |
| `valkey-official`    | отдельные поды Sentinel        | новая реплика становится мастером; команды Sentinel висят, пока резолвится мёртвый FQDN | то же                                                          | то же, PDB у данных и у Sentinel отдельно             | то же; отдельные поды Sentinel тоже входят в селектор эксперимента |
| `valkey-operator`    | сам кластер                    | реплика шарда подхватывает слоты, `slots_fail: 0`                                       | `cluster_state:ok`, пока живы мастера большинства шардов (2 из 3) и реплика каждого; при потере большинства `cluster_state:fail`, после возврата зоны `ok` | PDB создаёт оператор; под шарда ждёт возврата узла    | изоляция большинства мастеров шардов даёт `cluster_state:fail`; после снятия слоты и репликация возвращаются |

#### Отказ мастера

Удаление пода текущего мастера (в e2e это `test_failover`) и замер времени до появления нового:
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

Проверяются выборы мастера Sentinel или кластером, переподключение клиента и RPO; потеря узла и диска не проверяется.

**Замер (2026-12-21).** Подтверждение записи в e2e идёт через `WAIT N`, где N — число реплик варианта
(2 у Sentinel-схем, 1 у кластерной схемы). Поэтому `t_first_write` в таблице — это
время до первой подтверждённой записи после обрыва соединения, и оно больше
ручных замеров, где запись подтверждалась одним клиентом: writer ждёт, пока
запись примет каждая реплика.

| Вариант              | Новый мастер | Первая подтверждённая запись |
| -------------------- | ------------ | ---------------------------- |
| `redis-cloudpirates` | 3,4 с        | 12,8 с                       |
| `redis-groundhog2k`  | 4,0 с        | 11,6 с                       |
| `valkey-official`    | 3,0 с        | 16,0 с                       |
| `valkey-operator`    | 8,1 с        | 8,8 с                        |

#### Потеря данных

До отказа непрерывно писать ключи с монотонным счётчиком, после — проверить максимальный ключ. При `appendfsync everysec` допустима потеря примерно до секунды записей; сравните Redis и Valkey на одинаковой нагрузке.

**Замер (2026-12-21).** Подтверждённых записей не теряет ни один вариант:

| Вариант              | Потеря подтверждённых |
| -------------------- | --------------------- |
| `redis-cloudpirates` | 0                     |
| `redis-groundhog2k`  | 0                     |
| `valkey-official`    | 0                     |
| `valkey-operator`    | 0                     |

#### Отказ узла

Остановка ВМ узла (`yc compute instance stop --name <узел>`, instance group пересоздаст её) и проверка, что поды вернулись, а кворум Sentinel (2 из 3) сохранился. При `node_count = 3` в каждой зоне по одному узлу, поэтому отказ узла совпадает с отказом зоны; при `node_count = 6` в зоне два узла, и для отказа зоны нужна остановка обоих. Проверяются уход узла, kubelet и диска, `Pending` у пода с PVC, возврат узла; потеря самого диска не проверяется. В замерах ниже время отсчитывается от T0 (time zero, нулевая точка отсчёта) — момента начала остановки узла или зоны.

**Замер (2026-12-20).** Две реплики CoreDNS (`rc1a-redis-umur` и `rc1d-redis-iwys`). Остановлена ВМ `rc1f-redis-udev` (зона `ru-central1-f`), на которой стояли мастер `redis-cloudpirates-1`, мастер `valkey-official-0` и мастер шарда 2 `valkey-valkey-cluster-2-0-0`; реплик CoreDNS там не было. Узел стал `NotReady` через 10 с, ВМ остановилась через 26 с; instance group пересоздала её: `STARTING` через 302 с, `RUNNING` через 310 с и узел `Ready` через 390 с. Пока узел был недоступен, в `Pending` побывали три пода — `redis-cloudpirates-1`, `valkey-official-0` и `valkey-valkey-cluster-2-0-0`. `valkey-official-0` и `valkey-valkey-cluster-2-0-0` поднялись на втором узле зоны `ru-central1-f` (`rc1f-redis-ytet`) к 66–74 с; `redis-cloudpirates-1` дольше висел в `Pending` из-за `Multi-Attach error` (диск ещё числился за остановленной ВМ), стал `Running` к 89 с и был готов к 98 с. Все 18 подов вернулись в `Running` и `Ready` через 98 с — ещё до возврата узла.

| Вариант              | Что было на `rc1f-redis-udev`          | Итог                                                                                                                                                                                                                                                                       |
| -------------------- | -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `redis-cloudpirates` | мастер `redis-cloudpirates-1`          | failover на `redis-cloudpirates-0`: `+switch-master` на 5,4 с от T0; вернувшийся под встал на `rc1f-redis-ytet` репликой                                                                                               |
| `valkey-official`    | мастер `valkey-official-0`             | `+try-failover` на 4,2 с от T0, `+switch-master` на 6,5 с от T0 на `valkey-official-2` (2,3 с после `+try-failover`); `valkey-official-0` вернулся на `rc1f-redis-ytet` репликой                                                                                              |
| `valkey-operator`    | мастер шарда 2 `valkey-valkey-cluster-2-0-0` | шард 2 подхватила реплика `valkey-valkey-cluster-2-1-0` в `ru-central1-a`; `cluster_state:ok`, `cluster_slots_assigned:16384`, `cluster_slots_fail:0`; шарды 0 и 1 не менялись, вернувшийся `2-0-0` стал репликой                                                                  |
| `redis-groundhog2k`  | подов не было                          | мастер `redis-groundhog2k-0` в `rc1f-redis-ytet` не менялся; устаревшие записи Sentinel остались от отказа зоны ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)): все 3 Sentinel отвечают, но на одном поде `ckquorum` всё ещё `NOQUORUM 3 usable Sentinels` |

Повторный замер на `rc1a-redis-ulen` (зона `ru-central1-a`) дал то же: `NotReady` через 12 с, поды вернулись в `Running` через 89 с, ВМ поднялась в `STARTING` через 221 с и в `RUNNING` через 232 с, узел стал `Ready` через 309–320 с. В обоих замерах поды переезжают на второй узел своей зоны, потому что диск зональный; если второй узел зоны тоже недоступен, под остаётся `Pending` — это и происходит при отказе зоны.

#### Отказ зоны

Остановка всех узлов одной зоны (например, `ru-central1-a`; при `node_count = 6` это два узла) и проверка, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints`: в values стоит `whenUnsatisfiable: DoNotSchedule` по `topology.kubernetes.io/zone` и по `kubernetes.io/hostname`, у `valkey-operator` — `scheduling.zone.pinning.zones` и `node.spread.shard.mode: Required`. У Helm-вариантов это даёт 1/1/1: под, которому не хватило места, остаётся `Pending`, а не садится рядом с парой. У `valkey-operator` pinning раздаёт зоны по кругу `zones[(shard + node) % 3]`: при трёх шардах мастера оказываются в разных зонах, а реплика каждого шарда — в соседней. Проверяются уход всех узлов зоны, `Pending` у подов с PVC и возврат зоны.

Все четыре варианта поставлены по командам из README, без ручных правок.

**Раскладка и память.** 18 подов разложились 6/6/6 по зонам, все `Running`, рестартов при установке нет.

**Функциональность.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают на всех четырёх вариантах, реплики читают запись мастера (`role:slave`, `master_link_status:up`), `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, у valkey-operator `cluster_state:ok` и 16384 слота, у данных и Sentinel PDB с `maxUnavailable: 1`, у самого оператора — `minAvailable: 1`, а настоящий `kubectl drain` (сценарий `test_drain`) разбирает узел в пределах бюджета — результат в разделе «Плановое обслуживание: drain узла».

**Замер (2026-12-21).** Две реплики CoreDNS — в `ru-central1-a`
(`rc1a-redis-ohes`) и `ru-central1-f` (`rc1f-redis-yxyp`). Остановлены обе ВМ
зоны `ru-central1-a` — `rc1a-redis-itin` и `rc1a-redis-ohes`. Отказ зоны A
воспроизведён дважды: первый проход — при мастерах `redis-groundhog2k-2` и
`valkey-official-0` в зоне A и двух мастерах шардов `valkey-operator`
(`0-0-0` и `2-1-0`) в A (так сложилось после прошлых failover-тестов), второй —
после возврата мастера шарда 2 в зону F через `CLUSTER FAILOVER`, когда у
оператора снова было по одному мастеру на зону.

| Проход | `NotReady` обеих ВМ, с | ВМ `STOPPED`, с | ВМ `RUNNING`, с | Узлы `Ready`, с | Все 18 подов `Ready`, с | `Pending` max |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| первый | 11,6 | 35,3 | 82,7 | 161,8 | 265,2 | 6 |
| второй | 11,5 | 27,6 | 67,1 | 155,1 | 250,8 | 6 |

В обоих проходах шесть подов с зональными PVC оставались `Pending` с 11,6 с до
возврата узлов — `redis-cloudpirates-2`, `redis-groundhog2k-2`,
`valkey-official-0`, `valkey-official-sentinel-1`,
`valkey-valkey-cluster-0-0-0` и `valkey-valkey-cluster-2-1-0`: планировщик не
мог поставить их на четыре узла других зон (не совпадает node affinity тома и
пода) и на два узла зоны A (непереносимые taint). После возврата узлов поды
пересоздались с новыми IP, все 18 подов (данные, Sentinel и кластер оператора)
стали `Ready` через 265,2 с в первом проходе и через 250,8 с во втором (около
4,2–4,4 минуты). Раскладка 1/1/1 у Helm-вариантов и по два пода на зону у
оператора восстановилась.

| Вариант | Что было в `ru-central1-a` | Итог |
| --- | --- | --- |
| `redis-groundhog2k` | первый проход: мастер `redis-groundhog2k-2` и его Sentinel; второй — реплика `redis-groundhog2k-2` | В первом проходе failover на `redis-groundhog2k-0` в `ru-central1-f`: `+try-failover` на 8,0 с от T0, `+switch-master` на 16,4 с от T0; вернувшийся под с новым IP стал репликой. Во втором проходе мастер в `ru-central1-f` не менялся. После возврата отвечают 3 из 3 Sentinel, `ckquorum` — 3 из 3, но из-за смены IP пода устаревшие записи Sentinel подняли `num-other-sentinels` до 3 на двух подах ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)); `SENTINEL RESET redisha` на всех трёх подах вернул 2/2 |
| `redis-cloudpirates` | реплика `redis-cloudpirates-2` и её Sentinel | мастер `redis-cloudpirates-1` в `ru-central1-f` не менялся; в DNS-окне команды Sentinel висели или падали, `ckquorum` показывал `NOQUORUM`, после возврата 3 из 3 `OK`, под вернулся репликой |
| `valkey-official` | первый проход: мастер `valkey-official-0` и Sentinel `valkey-official-sentinel-1`; второй — реплика `valkey-official-0` | В первом проходе failover на `valkey-official-2` в `ru-central1-f`: `+try-failover` на 7,9 с от T0, `+switch-master` на 10,1 с от T0; команды Sentinel висели из-за DNS около 2,5 минуты, после возврата кворум 3 из 3, `valkey-official-0` вернулся репликой. Во втором проходе мастер не менялся, после возврата кворум 3 из 3 |
| `valkey-operator` | оба прохода: мастер шарда 0 `valkey-valkey-cluster-0-0-0` и реплика шарда 2 `valkey-valkey-cluster-2-1-0`; в первом проходе мастером шарда 2 был `2-1-0`, во втором — `2-0-0` | В первом проходе в A было два мастера из трёх (`0-0-0` и `2-1-0`), поэтому в отказе `cluster_state:fail` при `cluster_slots_assigned:16384` и `cluster_slots_fail:0`, после возврата `cluster_state:ok`, CR `Ready`/`ClusterHealthy`. После `CLUSTER FAILOVER` раскладка мастеров по зонам вернулась, во втором проходе шард 0 подхватила реплика `valkey-valkey-cluster-0-1-0` в `ru-central1-d` (форсированный failover принят на 10,1 с от T0), `cluster_state:ok` всё время, `cluster_slots_fail:0`; вернувшийся `0-0-0` стал репликой, мастера — `0-1-0` и `1-0-0` в D и `2-0-0` в F |

**DNS как причина, а не кворум.** В обоих проходах реплика CoreDNS в
`ru-central1-a` (`rc1a-redis-ohes`) уходила вместе с зоной: её IP оставался в
Endpoints сервиса `kube-dns` до возврата узла (в первом проходе `10.112.0.179`
виден при старте (0 с) и убран к 136,0 с, новый под `10.112.0.252` добавился
на 185,0 с и стал `Ready` на 213,0 с; во втором `10.112.0.252` виден при старте
(0 с) и убран к 116,0 с, новый `10.112.0.209` — на 165,0 с и на 194,0 с). Sentinel у
CloudPirates и официального чарта Valkey анонсирует себя и мастер по FQDN,
разрешение имени шло на мёртвый адрес, и каждый вызов `getaddrinfo` блокировал
поток Sentinel примерно на 20 с. Отсюда в окне висящие и падающие команды
Sentinel, `ckquorum` `NOQUORUM` у CloudPirates и 0–1 из 3 отвечавших Sentinel у
официального чарта Valkey, затем кворум вернулся к 3 из 3. `dnsConfig`
(`timeout: 1`, `attempts: 2`, `ndots: 2`) у CloudPirates ограничивает один
запрос примерно двумя секундами, но окно задаёт время удаления мёртвого
endpoint. У groundhog2k адреса заданы IP, его DNS не затронул — но кворум
подводит устаревший список Sentinel
([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)).
Практический вывод: для Sentinel-вариантов с FQDN смотрите не только на
кворум, но и на DNS — при отказе зоны окно недоступности Sentinel длится, пока
Kubernetes не уберёт мёртвый endpoint.

#### Плановое обслуживание: drain узла

`kubectl drain` узла (в e2e — `test_drain` с `E2E_ALLOW_DESTRUCTIVE=1`): проверьте PDB, время переезда и потерю данных, а также кворум и слоты на время обслуживания и возврат после `uncordon`; длительный отказ зоны не проверяется. У данных и Sentinel PDB с `maxUnavailable: 1`: в чартах [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он включается в values (по умолчанию его там нет), [официальный чарт Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) тоже требует явного включения, а [valkey-operator](https://github.com/valkey-io/valkey-operator) создаёт PDB данных сам в режиме `Cluster` с `maxUnavailable: 1`. Отдельный PDB самого контроллера `valkey-operator` из `helm/valkey-operator/values.yaml` использует `minAvailable: 1`, чтобы при drain оставалась хотя бы одна реплика оператора. Со строгим spread по зонам вытесненному поду на трёх узлах (по одному в зоне) некуда встать, пока узел в `cordon`, поэтому drain упирается в бюджет и заканчивается таймаутом — в e2e это метрика `drain_completed`, а не провал сценария. На шести узлах в зоне есть второй узел, и под переезжает туда, не нарушая pinning.

Сценарий `test_drain` (2026-12-21) выполняет по каждому узлу
`kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` без
`--dry-run`, а в `finally` возвращает узел через `kubectl uncordon`. У пода с
зональным PVC есть второй узел своей зоны, и под переезжает туда,
не нарушая pinning: все шесть drain завершились без таймаута. На втором узле
зоны к моменту его drain уже стоят поды с первого узла, поэтому число подов и
время drain у него больше.

| Узел              | Зона            | Подов до drain | Вытеснено | `drain_completed` | Время drain, с |
| ----------------- | --------------- | -------------- | --------- | ----------------- | -------------- |
| `rc1a-redis-itin` | `ru-central1-a` | 14             | 9         | да                | 8,8            |
| `rc1a-redis-ohes` | `ru-central1-a` | 15             | 10        | да                | 44,8           |
| `rc1d-redis-ijar` | `ru-central1-d` | 17             | 12        | да                | 17,7           |
| `rc1d-redis-osor` | `ru-central1-d` | 16             | 11        | да                | 63,5           |
| `rc1f-redis-atap` | `ru-central1-f` | 14             | 9         | да                | 22,5           |
| `rc1f-redis-yxyp` | `ru-central1-f` | 19             | 14        | да                | 58,7           |

Восстановление после `uncordon` — по каждому варианту отдельно, секунды:

| Вариант              | `rc1a-redis-itin` | `rc1a-redis-ohes` | `rc1d-redis-ijar` | `rc1d-redis-osor` | `rc1f-redis-atap` | `rc1f-redis-yxyp` | Здоровье, пока узел в `cordon` |
| -------------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- | ------------------------------ |
| `redis-cloudpirates` | 6,3               | 5,5               | 5,9               | 5,6               | 5,8               | 5,7               | да на всех шести               |
| `redis-groundhog2k`  | 5,7               | 5,1               | 5,1               | —                 | 5,1               | 5,1               | нет на `rc1d-redis-osor`       |
| `valkey-official`    | 6,0               | 5,7               | 5,5               | 5,5               | 5,6               | 5,7               | да на всех шести               |
| `valkey-operator`    | 11,0              | 9,9               | 9,8               | 9,7               | 9,7               | 9,6               | да на всех шести               |

Остальные инварианты выполняются: узлы после `uncordon` `Ready` и не
`cordoned`, поды вариантов вернулись, вытеснение не превысило бюджет PDB.
Артефакт прогона хранит по каждому узлу список подов до drain, вытесненные
поды, время, здоровье до и после и хвост вывода `kubectl drain`.

`redis-groundhog2k` на `rc1d-redis-osor` не прошёл инвариант
`healthy_after_drain` и не восстановился (`restored: false`, ожидание 300 с):
после шести drain поды пересоздавались с новыми IP, и устаревшие записи
Sentinel подняли порог кворума — это воспроизведение
[#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77) на стенде.
После прогона все три пода `Running`, но `SENTINEL master redisha` у
`redis-groundhog2k-2` показывал `num-other-sentinels: 6` (ожидается 2) и
`num-slaves: 6` (ожидается 2), `SENTINEL sentinels redisha` хранил четыре
мёртвых адреса, а `SENTINEL ckquorum redisha` вернул `NOQUORUM 3 usable
Sentinels`. У `redis-groundhog2k-1` — `num-other-sentinels: 4` и
`num-slaves: 4`, у `redis-groundhog2k-0` — 2 и 2. `SENTINEL RESET redisha` на
всех трёх подах вернул кворум: на каждом `num-other-sentinels: 2`,
`num-slaves: 2`, `OK 3 usable Sentinels. Quorum and failover authorization can
be reached`.

#### Потеря сети между зонами

Сценарий режет или замедляет трафик между одной зоной и остальными при живых узлах и дисках через `NetworkChaos`: `action: partition` (DROP в обе стороны) и `action: netem` (задержка и потери пакетов). По умолчанию сценарий `test_network_partition` отрезает зону с мастером у Sentinel или зону с большинством мастеров шардов у кластера, пишет из подов-проб в каждой зоне и снимает снимки `INFO replication`, Sentinel и `CLUSTER INFO`/`SHARDS`. Проверяются выборы мастера, кворум/слоты, запись из всех зон, split-brain, RPO. Не проверяются отказ узлов, диска и kubelet (правила только в network namespace подов варианта и проб) и недоступные DNS-endpoints CoreDNS.

Сценарий e2e `test_network_partition` проверяет другую сторону отказа, чем
остановка ВМ узла: узлы, kubelet, API и диски `yc-network-ssd` живы, а трафик
между одной зоной и остальными режется или замедляется только в network
namespace подов варианта и подов-проб. Это разрушительный сценарий с маркером
`destructive`: он запускается отдельно от ночного прогона, только с
`E2E_ALLOW_DESTRUCTIVE=1` и установленным Chaos Mesh (раздел «Chaos Mesh»,
установка — в [chaos/README.md](chaos/README.md)).

Для каждого варианта выполняются два режима:

- `network_partition` — `NetworkChaos` с `action: partition`: DROP в обе
  стороны между одной зоной и остальными на 60 с по умолчанию
  (`E2E_NETWORK_OUTAGE_S`, диапазон из issue #152 — 60–120 с);
- `network_degradation` — `NetworkChaos` с `action: netem`: задержка 150 мс
  (`E2E_NETWORK_DELAY_MS`), джиттер 50 мс (`E2E_NETWORK_JITTER_MS`) и потери
  10 % (`E2E_NETWORK_LOSS_PERCENT`) на то же окно.

Writer и пробы живут в отдельных подах-пробах с `redis-cli` в каждой зоне:
запись через `kubectl port-forward` идёт мимо правил пода и разрыва не
увидела бы. По умолчанию отрезается зона текущего мастера у Sentinel или зона
с большинством мастеров шардов у кластера (`E2E_NETWORK_ZONE` задаёт зону
явно). У Sentinel-вариантов подтверждение идёт через `WAIT 1`, а не `WAIT 2`:
после отрезания одной зоны на живой стороне остаются мастер и одна реплика,
и `WAIT 2` больше не подтвердится. В артефакт пишутся снимки `INFO
replication`, `SENTINEL get-master-addr-by-name`/`ckquorum`, `CLUSTER
INFO`/`CLUSTER NODES`/`CLUSTER SHARDS` и ответы проб из каждой зоны; отчёт
считает смену мастера, split-brain, ошибки writer, потерю подтверждённых
записей и время восстановления. Инварианты — `health_ok`, `write_resumed`,
`replication_restored`, `no_split_brain`, `rpo_ok`, а также `quorum_restored`
у Sentinel или `slots_ok` у кластера.

Ограничения: `NetworkChaos` не проверяет отказ самих узлов, kubelet и диска
`yc-network-ssd` — это отдельные сценарии; CoreDNS в `kube-system` вне
namespace-scoped Chaos Mesh стенда, поэтому мёртвые DNS-endpoints здесь не
моделируются (это DNS-матрица); флаг `--copy` пропускается, потому что
`targetNamespace` фиксирован на `redis-valkey-lab`; правила `tc` на Cilium в
туннельном режиме VxLAN требуют отдельной проверки на живом стенде.

##### Как прогнать на стенде

Автоматического запуска нет: это destructive-сценарий, а CI в репозитории не
настроен. Порядок ручного прогона:

1. Поднять стенд и получить kubeconfig (раздел «Стенд»), проверить
   `kubectl get nodes -o wide`. Если в kubeconfig несколько контекстов, задать
   текущий или передать `--context` / `E2E_KUBE_CONTEXT`.
2. Установить Chaos Mesh по [chaos/README.md](chaos/README.md) и убедиться, что
   `chaos-daemon` запущен на всех шести рабочих узлах.
3. Один раз поставить зависимости e2e:

   ```bash
   cd e2e
   python3 -m pip install -e ".[dev]"
   ```

4. Запустить сценарий. Вариант ставится сам; если в кластере уже стоят
   варианты прошлого прогона, это `helm upgrade --install`, а не чистая
   установка:

   ```bash
   E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition
   E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition \
     --variant redis-cloudpirates
   ```

   По умолчанию каждый вариант проходит оба режима: `partition` (60 с) и
   `degradation` (150 мс, джиттер 50 мс, потери 10 %). Окно и параметры
   переопределяются переменными `E2E_NETWORK_OUTAGE_S`, `E2E_NETWORK_DELAY_MS`,
   `E2E_NETWORK_JITTER_MS`, `E2E_NETWORK_LOSS_PERCENT`, зона —
   `E2E_NETWORK_ZONE`.

5. Забрать результат из `e2e/artifacts/<run-id>/`: `report.json`, `report.md`
   и манифесты `*-networkchaos.yaml`. `run-id` можно задать через
   `E2E_RUN_ID` или `--run-id`.

6. После прогона проверить, что CR экспериментов удалены
   (`kubectl -n redis-valkey-lab get podchaos,networkchaos,stresschaos,schedule`),
   и заполнить замеры в разделе ниже. Процедура уборки Chaos Mesh — в
   [chaos/README.md](chaos/README.md).

**Результаты (2026-12-22).** Прогоны: `20261222-adf-network2` — три
Sentinel-варианта, `20261222-adf-network2-vo` — `valkey-operator` после
исправления разбора `redis-cli -c` (фильтр строк `-> Redirected to slot ...`,
регрессионный тест в `e2e/tests/test_partition.py`), `20261222-adf-network2-gh`
— `redis-groundhog2k` после `SENTINEL RESET redisha` на всех трёх подах:
устаревшие записи Sentinel от прошлой смены IP ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77))
в первом прогоне не дали живым зонам выбрать мастера, и вышло ложное
«отсутствие failover». После сброса результат ниже.

В обоих режимах отрезана зона текущего мастера у Sentinel-вариантов (у
`redis-cloudpirates`, `redis-groundhog2k` и `valkey-operator` это
`ru-central1-a`, у `valkey-official` — `ru-central1-d`) или зона с
большинством мастеров шардов у кластера. Окно — 60 с; `t` после снятия
считается от удаления `NetworkChaos`. Все восемь прогонов (четыре варианта ×
два режима) прошли инварианты: подтверждённых записей не потеряно ни одной
(`writes_lost: 0`), после снятия восстанавливаются репликация, здоровье,
кворум у Sentinel и слоты у оператора.

| Вариант | Подтверждено записей | Скорость, з/с | Ошибки writer | Split-brain в окне | Смена мастера, с | Репликация, с | Health, с | Запись после снятия, с |
| --- | ---: | ---: | --- | --- | ---: | ---: | ---: | ---: |
| `redis-cloudpirates` | 1416 | 8,6 | `WAIT=52; timeout=6` | да: мастер в отрезанной зоне и новый в живой, `masters_max: 2`, кворум min 1 | 1,1 | 14,2 | 11,1 | 0,3 |
| `redis-groundhog2k` | 1384 | 8,5 | `WAIT=52; timeout=8` | да: то же, `masters_max: 2`, кворум min 1 | 12,3 | 13,8 | 10,6 | 1,2 |
| `valkey-official` | 1384 | 8,4 | `WAIT=54; timeout=8` | да: то же, `masters_max: 2`, кворум min 1 | 1,1 | 14,2 | 11,0 | 0,2 |
| `valkey-operator` | 878 | 5,3 | `CLUSTERDOWN=643; WAIT=15` | нет; `cluster_state:fail`, слотов без мастера до 5462, затем `cluster_state:ok` и 16384 слота | — | 1,1 | 13,2 | 5,0 |

В `network_partition` Sentinel-варианты теряют мастера в отрезанной зоне:
`masters_max: 2` — старый мастер остаётся в изоляции (клиенты туда не
попадают), в живых зонах Sentinel выбирают нового; кворум в окне опускается до
1 из 3, но после снятия снова 3 из 3. У `valkey-operator` при изоляции зоны с
большинством мастеров шардов кластер переходит в `cluster_state:fail` и часть
слотов не обслуживается (`slots_fail_max: 5462`), запись в окне
подтверждается только после восстановления; после снятия `slots_fail: 0`,
`cluster_state:ok`. Ошибки `WAIT`/`timeout` у Sentinel-вариантов — это
`WAIT 1` в момент выбора мастера и таймауты `redis-cli` в отрезанной зоне;
`CLUSTERDOWN` у оператора — ожидаемый отказ слотов.

`network_degradation` (150 мс задержки, 50 мс джиттера, 10 % потерь, 60 с):
мастер не менялся, `masters_max: 1`, split-brain не наблюдался, у оператора
`cluster_fail_seen: false` и `slots_fail_max: 0`. Ошибки writer — в основном
таймауты `redis-cli` на замедленном канале.

| Вариант | Подтверждено | Скорость, з/с | Ошибки writer | Во время окна: первая запись, с | Lost | Репликация, с | Health, с | Запись после снятия, с |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `redis-cloudpirates` | 954 | 6,1 | `WAIT=4; timeout=34` | 0,2 | 0 | 1,1 | 11,0 | 0,2 |
| `redis-groundhog2k` | 1142 | 6,2 | `WAIT=1; timeout=42` | 0,3 | 0 | 1,1 | 10,7 | 0,2 |
| `valkey-official` | 920 | 5,8 | `WAIT=5; timeout=46` | 0,5 | 0 | 1,1 | 11,1 | 0,2 |
| `valkey-operator` | 1041 | 6,2 | `WAIT=17` | 0,4 | 0 | 1,1 | 13,5 | 0,1 |

В первом прогоне `20261222-adf-network2` у `valkey-operator` writer ошибочно
падал на всех записях: `redis-cli -c` печатал перед `OK` строку
`-> Redirected to slot [...] located at ...`, и разбор ответа `SET/WAIT/GET`
сдвигался. Это исправлено фильтром строки редиректа и тестом; прогон
`20261222-adf-network2-vo` прошёл оба режима.

### DNS-матрица: NodeLocal DNSCache

Замер 2026-12-23 (`20261223-adf-dns-zone` и `20261223-adf-dns-dns`): три
реплики CoreDNS, `kube-dns-autoscaler` на время ячейки остановлен, ячейки
`dns` и `zone` прогнаны с NodeLocal DNSCache 1.26.4 и без него только для
`redis-cloudpirates`. NodeLocal ставился официальным манифестом
(`E2E_NODELOCALDNS_MANIFEST`) в `kube-system`, из манифеста убраны метки
`addonmanager.kubernetes.io/mode: Reconcile` и
`kubernetes.io/cluster-service: "true"`: Managed K8s удаляет с ними DaemonSet
через 10–20 с после старта. Окно — от первого отказа пробы Sentinel до
восстановления, кворум — минимум `SENTINEL ckquorum`, endpoint удалён и
CoreDNS ready — секунды от начала отказа.

| Отказ | Повтор | NodeLocal | DNS-окно, с | Кворум min | Endpoint удалён, с | CoreDNS ready, с |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 1 | выкл | 280,4 | 1 | 311,5 | 345,0 |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 1 | вкл | 287,5 | 2 | 308,1 | 340,8 |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 2 | выкл | 20,9 | 1 | 313,0 | 346,8 |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 2 | вкл | 19,8 | 1 | 304,6 | 337,3 |
| `dns`: CoreDNS `scale 0` на 180 с | — | выкл | 215,3 | 3 | 0,6 | 36,9 |
| `dns`: CoreDNS `scale 0` на 180 с | — | вкл | 216,5 | 2 | 0,6 | 33,6 |

Все шесть ячеек действительны. Для `zone` узел и зона зафиксированы
(`E2E_DNS_ZONE=ru-central1-a`, `E2E_DNS_REPEATS=2`), во всех четырёх ячейках
остановлен один и тот же узел `rc1a-redis-ekaq` с репликой CoreDNS. TTL кэша
NodeLocal в ячейках с ним — 30 с, denial — 5 с; прирост
`coredns_cache_misses_total` за окно — 8 и 0, `coredns_cache_hits_total`
отсутствует. У ячеек с NodeLocal поды `k8s-app=node-local-dns` стояли в
`kube-system` до и во время замера, до ячейки NodeLocal был выключен.

**Главное ограничение стенда: NodeLocal DNSCache не участвует в DNS-трафике
подов.** В кластере Cilium с `kube-proxy-replacement: strict`: сервисный
`kube-dns` (`10.96.0.2`) DNAT-ится BPF-картой Cilium сразу в поды CoreDNS,
минуя iptables-правила node-cache и адрес `169.254.20.10`. Проверено на этом
же стенде при установленном NodeLocal: из пода `redis-cloudpirates-0` на узле
`rc1d-redis-eniw` выполнены четыре `getent hosts` (два уникальных NXDOMAIN и
два `kubernetes.default.svc.cluster.local`); счётчики
`coredns_cache_requests_total` пода NodeLocal не изменились (1/1/10/10 по
зонам), а у CoreDNS выросли с 4632 до 4919. Поэтому ячейки «с NodeLocal» в
этом стенде фактически меряют тот же путь через CoreDNS, что и «без него», а
флаг `valid` проверяет только наличие подов NodeLocal, не перехват трафика.

**Почему окно `zone` бывает коротким и длинным (issue #168).** Повторный
замер 2026-12-23 с сырыми отсчётами каждой попытки
(`20261223-issue168-zone-ygik2`, узел `rc1a-redis-ygik`, зона
`ru-central1-a`, два повтора plain/nodelocal) показал, что короткое
`dns_window_s` — не восстановление DNS: проба продолжает падать до удаления
мёртвого endpoint. Окно здесь — от первого отказа до первого успеха, а не до
устойчивого восстановления.

| NodeLocal | Повтор | DNS-окно (первый отказ → первый успех), с | Последний отказ, с | Успешных сэмплов до удаления endpoint | Endpoint удалён, с | CoreDNS ready, с |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| вкл | 1 | 14,1 | 295,9 | 29 | 310,9 | 344,8 |
| выкл | 1 | 14,6 | 274,1 | 23 | 306,6 | 340,1 |
| вкл | 2 | 21,7 | 302,6 | 24 | 308,7 | 342,8 |
| выкл | 2 | 295,2 | 306,1 | 6 | 310,1 | 344,1 |

Во всех четырёх ячейках мёртвый адрес CoreDNS оставался в Endpoints
`kube-dns` 306,6–310,9 с, а новая реплика CoreDNS становилась готова через
340,1–344,8 с. После первого отказа проба ещё десятки раз получала успешный
ответ (23–29 сэмплов до удаления endpoint в трёх коротких ячейках), но между
успехами продолжались таймауты; последний отказ в них наступал через
274,1–302,6 с. В длинной ячейке `plain r2` первый успех пришёлся уже на
удаление endpoint (310,1 с), поэтому её окно 295,2 с почти совпало с временем
жизни мёртвого endpoint. Все ячейки шли на одном узле и в одной зоне.

Механизм по сырым этапам пробы и снимкам Sentinel/Cilium:

- Из-за `kube-proxy-replacement: strict` Cilium держит в BPF-карте сервиса
  `kube-dns` все адреса из Endpoints, включая мёртвый IP остановленной
  реплики CoreDNS, до удаления endpoint. Каждый DNS-запрос — новый поток, и
  Cilium выбирает для него backend из этого списка: попадание на живую
  реплику разрешает имя, попадание на мёртвую блокирует запрос до таймаута
  резолвера.
- Проба `_ask` делает два шага: `SENTINEL get-master-addr-by-name`, затем
  `getent hosts` по имени мастера. Sentinel возвращал FQDN (не IP), под пробы
  не менялся. Короткие успехи — это отдельные вызовы `getent`, попавшие на
  живую реплику CoreDNS; рядом те же `getent` падали по таймауту, а часть
  попыток падала уже на шаге Sentinel, потому что сам Sentinel в это время
  был занят синхронным DNS-разрешением чужого имени.
- В длинной ячейке `plain r2` с 16 до 306 с все попытки пробы падали на
  шаге Sentinel (65 таймаутов подряд), не доходя до `getent`: поток Sentinel
  не отвечал, пока мёртвый endpoint не убрали из Endpoints. После его
  удаления первая же попытка прошла оба этапа.
- Поэтому `dns_window_s` нельзя сравнивать между ячейками как время
  восстановления: короткое значение зависит от удачного попадания пробы на
  живую реплику, а устойчивое восстановление во всех ячейках начинается
  после удаления мёртвого endpoint (306–311 с). Сырые отсчёты попыток,
  этапы, снимки Sentinel, `resolv.conf` и backend-адреса Cilium сохраняются в
  артефактах ячейки (`dns-zone-*.json`), чтобы это было видно по данным, а не
  только по сводной таблице.
- Прежние пары 2026-12-18 и 2026-12-21 (162,7 → 21,5 с, 70,2 → 11,3 с,
  125,1 → 273,8 с) сняты без сырых отсчётов и разных узлов, поэтому по
  этапам их точно не разделить. По времени они укладываются в тот же
  механизм: короткие значения — первый успех при попадании на живую реплику
  до удаления мёртвого endpoint, длинные — восстановление после его удаления;
  NodeLocal к разбросу отношения не имеет, трафик подов идёт мимо него.

**Повторы `zone` 2026-12-24 (issue #187).** Десять повторов каждой
конфигурации (`E2E_DNS_REPEATS=10`, `E2E_DNS_ZONE=ru-central1-a`, только
`redis-cloudpirates` и только ячейки `zone`, 20 артефактов
`dns-zone-plain-r*.json` / `dns-zone-nodelocal-r*.json` в
`20261224-issue187-zone-all`) дали разброс в обеих конфигурациях. Зона
зафиксирована `ru-central1-a`; узел с репликой CoreDNS выбирался
детерминированно, за 20 ячеек это `rc1a-redis-iced` и `rc1a-redis-yvan`
(по 10 ячеек, в каждом режиме по 5 на узел).

| NodeLocal | Повтор | Узел | DNS-окно, с | Последний отказ, с | Успехов до удаления endpoint | Endpoint удалён, с | CoreDNS ready, с | Кворум min | valid |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| выкл | 1 | `rc1a-redis-iced` | 297,3 | 300,5 | 6 | 308,5 | 341,3 | 3 | да |
| выкл | 2 | `rc1a-redis-iced` | 286,1 | 289,8 | 7 | 306,6 | 339,5 | 3 | да |
| выкл | 3 | `rc1a-redis-yvan` | 42,9 | 301,7 | 22 | 307,2 | 341,7 | 1 | да |
| выкл | 4 | `rc1a-redis-yvan` | 11,0 | 298,5 | 21 | 308,6 | 341,6 | 1 | да |
| выкл | 5 | `rc1a-redis-iced` | 10,2 | 298,2 | 25 | 308,1 | 340,2 | 1 | да |
| выкл | 6 | `rc1a-redis-yvan` | 296,3 | 295,6 | 4 | 305,2 | 339,9 | 3 | да |
| выкл | 7 | `rc1a-redis-yvan` | 139,6 | 150,8 | 8 | 154,8 | — | 2 | да |
| выкл | 8 | `rc1a-redis-iced` | 10,9 | 1312,9 | 9 | 309,3 | 342,8 | 1 | да |
| выкл | 9 | `rc1a-redis-iced` | 10,2 | 247,6 | 15 | 260,5 | — | 1 | да |
| выкл | 10 | `rc1a-redis-yvan` | 10,9 | 295,2 | 19 | 311,2 | 344,3 | 1 | да |
| вкл | 1 | `rc1a-redis-iced` | 232,2 | 627,5 | 10 | 255,5 | — | 2 | да |
| вкл | 2 | `rc1a-redis-iced` | 11,1 | 182,0 | 16 | 192,8 | — | 1 | да |
| вкл | 3 | `rc1a-redis-yvan` | 21,9 | 145,4 | 19 | 163,7 | — | 1 | да |
| вкл | 4 | `rc1a-redis-yvan` | 21,8 | 74,6 | 23 | 169,3 | — | 1 | да |
| вкл | 5 | `rc1a-redis-iced` | 48,3 | 295,6 | 21 | 309,6 | 343,3 | 1 | да |
| вкл | 6 | `rc1a-redis-yvan` | 5,2 | 151,5 | 6 | 156,5 | — | 2 | да |
| вкл | 7 | `rc1a-redis-iced` | 11,5 | 296,8 | 20 | 305,5 | 340,1 | 1 | да |
| вкл | 8 | `rc1a-redis-yvan` | 11,8 | 295,5 | 17 | 308,3 | 342,9 | 1 | да |
| вкл | 9 | `rc1a-redis-iced` | 74,4 | 245,9 | 16 | 274,3 | — | 1 | да |
| вкл | 10 | `rc1a-redis-yvan` | 12,2 | 525,7 | 20 | 179,2 | — | 1 | да |

Все 20 ячеек действительны; `recovered=true` в 19, у `plain r8` —
`recovered=false`: после отказа проба из пода `redis-cloudpirates-1` ещё долго
получала `getent` с кодом 2 на имя мастера `redis-cloudpirates-2`, который
стоял на остановленном узле, тогда как второй пробный под отвечал успешно.
Прочерк в `CoreDNS ready` значит, что новая реплика CoreDNS не стала готова
вне остановленного узла за 600 с, пока узел был выключен; в остальных 11
ячейках она была готова через 339,5–344,3 с. «Последний отказ» тоже не равен
концу DNS-окна: в `nodelocal r1` одиночный таймаут `getent` случился на 627,5 с
при удалённом на 255,5 с endpoint, в `nodelocal r10` два таймаута Sentinel —
на 520,5 и 525,7 с при endpoint, удалённом на 179,2 с.

Распределения `dns_window_s` перекрываются: без NodeLocal min 10,2, p25 10,9,
медиана 26,9, p75 249,5, max 297,3 с (коротких <60 с — 6/10, длинных ≥60 с —
4/10), с NodeLocal min 5,2, p25 11,6, медиана 17,0, p75 41,7, max 232,2 с
(коротких 8/10, длинных 2/10). Отношение медиан — 1,6×, а не 7,6×; по всем
100 скрещенным парам plain/nodelocal медиана отношения 1,25, отношение ≥7,57
встречается в 27/100 пар, ≤1/7,57 — в 5/100. В парных повторах медиана
отношения 1,10, ≥7,57 — в 3/10, nodelocal медленнее в 5/10. По узлам медианы
меняются в противоположные стороны: на `rc1a-redis-iced` plain 10,9 против
nodelocal 48,3 с, на `rc1a-redis-yvan` — 42,9 против 12,2 с. Разница
162,7 против 21,5 с (7,57×) попадает в наблюдаемый разброс, но не
воспроизводится как систематический эффект NodeLocal.

**Прямой замер неотвечающего IP в Endpoints (issue #198, 2026-12-25).**
Пять повторов `zone` только для `redis-cloudpirates` без NodeLocal на одном
узле `rc1a-redis-ejel` (`ru-central1-a`, инстанс `fhm3tkstnc4g31ll8pub`) с
репликой CoreDNS (`E2E_DNS_STOP_NODE=rc1a-redis-ejel`, `E2E_DNS_REPEATS=5`,
артефакты `dns-zone-plain-r1..r5.json` в `20261225-issue198-zone-5`). Под
CoreDNS проверялся напрямую по его IP мимо сервиса `kube-dns`: из пода
`redis-cloudpirates-1` (`rc1f-redis-aqit`, зона `ru-central1-f`, контейнер
`sentinel`) цикл `kubectl exec -i` каждые 0,2 с слал UDP-пакет на
`kubernetes.default.svc.cluster.local:53` с таймаутом 0,5 с; в `resolv.conf`
пробного пода во всех ячейках `nameserver 10.96.0.2` и `options ndots:2
timeout:1 attempts:2`. Погрешность `unresponsive_in_endpoints_s` — интервал
плюс таймаут, 0,7 с. Параллельно `EndpointsWatch` каждые 0,5 с читал
`subsets[].addresses` и `subsets[].notReadyAddresses`, `NodeWatch` раз в
секунду — условие `Ready` и taint-и узла. Ноль времени — начало вызова
`yc compute instance stop`, его конец — `t_stop_call_end`.

| Повтор | Стоп, с | Последний ответ, с | Первый таймаут, с | Убран из `addresses`, с | Убран из `notReadyAddresses`, с | Неотвечает в Endpoints, с | Endpoint убран от остановки, с | DNS-окно, с | CoreDNS ready, с | Кворум min | valid |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | 32,8 | 15,2 | 15,4 | 309,3 | — | 294,1 | 309,3 | 286,1 | 343,5 | 3 | да |
| 2 | 33,7 | 13,1 | 13,4 | 161,8 | — | 148,7 | 161,8 | 22,8 | — | 1 | да |
| 3 | 29,5 | 9,2 | 9,4 | 304,5 | — | 295,3 | 304,5 | 296,3 | 337,9 | 3 | да |
| 4 | 28,5 | 8,6 | 9,3 | 162,5 | — | 153,9 | 162,5 | 153,3 | — | 3 | да |
| 5 | 29,6 | 8,7 | 8,9 | 306,1 | — | 297,4 | 306,1 | 11,8 | 340,2 | 1 | да |

Все пять ячеек действительны (`valid=true`, `recovered=true`), очистка
`before`/`node_at_start`/`after_return` прошла, `endpoints_not_ready_seen=false`
во всех: адрес ни разу не появлялся в `notReadyAddresses`, поэтому
`t_endpoint_removed_not_ready_s` во всех ячейках `null`. Первый неуспешный
прямой отсчёт (`t_pod_first_timeout` в артефактах) в r1–r3 и r5 — `error
read_rc=1` (UDP-сокет сразу получил ошибку доставки), в r4 — `timeout`; первый
именно таймаут наступал на 0,7–1,1 с позже, через 0,7–1,4 с после последнего
ответа. На `unresponsive_in_endpoints_s` это не влияет: он считается от
`t_pod_last_answer`.

Узел в каждом повторе прошёл одинаковую последовательность: `Ready=False`
(`KubeletNotReady`, taint `node.kubernetes.io/not-ready`) через 3,5–7,8 с,
taint `node.cloudprovider.kubernetes.io/shutdown` через 20,5–30,3 с,
`Ready=Unknown` (`NodeStatusUnknown`, taint `node.kubernetes.io/unreachable`)
через 63,9–66,5 с. В r1, r3 и r5 узел оставался выключенным, и адрес исчезал
из `addresses` через 301,8, 300,7 и 302,2 с после `Ready=False` (совпадает с
300-секундным toleration по умолчанию), то есть через 304,5–309,3 с от начала
stop. В r2 и r4 платформа вернула узел в `Ready=True` рано, на 162,2 и 160,6 с,
и адрес убрался одновременно с возвратом, на 161,8 и 162,5 с; `CoreDNS ready`
там «—», потому что под CoreDNS на вернувшемся узле снова стал готов и новая
реплика вне остановленного узла за 600 с не понадобилась. В r1, r3 и r5
реплика вне остановленного узла стала готова через 337,9–343,5 с.

Прежние 154,8–311,2 с в 20 повторах 2026-12-24 отсчитывались от `triggered` до
вызова `stop_node`, поэтому включали время, пока под ещё отвечал. В новом
замере от начала stop до удаления endpoint прошло 161,8–309,3 с, а от
последнего успешного ответа пода — 148,7–297,4 с ±0,7 с. Разница 8,6–15,2 с —
время ответа пода после начала вызова `yc compute instance stop`; сам вызов
занял 28,5–33,7 с, то есть ВМ переставала отвечать задолго до его возврата. IP
неотвечающего пода CoreDNS остаётся в готовых `addresses` сервиса `kube-dns`
148,7–297,4 с после последнего ответа и в `notReadyAddresses` не попадает.

**Связь с issue Kubernetes.**

- [#112733](https://github.com/kubernetes/kubernetes/issues/112733) — «Node
  lifecycle controller does not `markPodsNotReady` when the node `Ready` state
  changes from `false` to `unknown`»: открыт, `triage accepted`, `sig/node`,
  `good first issue`. Контроллер жизни узла запускает `markPodsNotReady` только
  при переходе `Ready` из `true` в `unknown`, а переход `false -> unknown`
  пропускает, поэтому поды остаются `Ready=True`, и трафик продолжает идти на
  узел. Воспроизведение в issue (сначала остановить containerd до `Ready=False`,
  затем kubelet или узел до `Ready=Unknown`) и отчёт из продакшена от
  2026-12-02 (узел при graceful shutdown успел поставить `Ready=False`, затем
  потерял сеть и стал `Unknown`) повторяют нашу цепочку `True -> False ->
  Unknown` и сохранение IP в `addresses`. На исправление открыты
  PR [#140197](https://github.com/kubernetes/kubernetes/pull/140197)
  (`Fixes #112733`, предложен 2026-07-02) и
  PR [#141089](https://github.com/kubernetes/kubernetes/pull/141089)
  (предложен 2026-07-31), оба на 2026-12-25 не смержены. Это наиболее прямое
  совпадение с нашим замером.
- [#109998](https://github.com/kubernetes/kubernetes/issues/109998) — «endpoint
  not update even if pod had deleted when node shutdown»: более ранний issue
  того же механизма (открыт 2022-05-12, `triage accepted`), в обсуждении
  #112733 назван исходным дубликатом. При graceful shutdown узел проходит
  `True -> False` от kubelet, затем `False -> Unknown` по таймауту
  контроллера, а `monitorNodeHealth` обрабатывает только `True -> Unknown` и не
  помечает поды `NotReady` при `False -> Unknown`; endpoint остаётся. Наши
  `node_transitions` воспроизводят ровно эту цепочку (`True -> False` через
  3,5–7,8 с, `Unknown` через 63,9–66,5 с), а IP всё это время остаётся в
  `addresses` и не появляется в `notReadyAddresses`.
- [#77650](https://github.com/kubernetes/kubernetes/issues/77650) — «No DNS
  resolve for 5 min after node failure (CoreDNS)»: тот же симптом (DNS не
  работает около 5 минут после отказа узла с подом CoreDNS). Закрыт
  2019-06-14: автор не воспроизвёл проблему при запросе отдельных подов, причина
  не установлена. Наш замер даёт механизм, совместимый с симптомом при
  300-секундном toleration по умолчанию, но сам issue не доказывает ту же
  причину.
- [#114295](https://github.com/kubernetes/kubernetes/issues/114295) — «Node
  lifecycle controller takes too long to mark pods NotReady»: последовательный
  `monitorNodeHealth` задерживал перевод подов в `NotReady` при массовом отказе
  (~50 узлов сразу). Исправлен PR
  [#114296](https://github.com/kubernetes/kubernetes/pull/114296) (смержен
  2023-01-12, параллельная обработка узлов). К нашему стенду не относится: один
  узел становится `Ready=False` через 3,5–7,8 с, а не через десятки секунд.
- [#116965](https://github.com/kubernetes/kubernetes/issues/116965) — «Graceful
  Node Shutdown does not update endpoints for terminating pods»: при штатном
  завершении узел не убирает завершающийся под из EndpointSlice до перехода пода
  в `Completed`/`Failed`. Открыт. Пересекается с ранней фазой нашего замера:
  kubelet уже сообщил `Ready=False`, под ещё отвечает 5–8 с, а endpoint остаётся
  готовым; в наших повторах под не удалялся штатно, а endpoint не переходил в
  `notReadyAddresses` и после перехода узла в `Unknown`.
- [#125618](https://github.com/kubernetes/kubernetes/issues/125618) — «Node
  Lifecycle Controller does not mark pods not ready when node becomes
  Ready=False»: живой kubelet с `Ready=False` не повод убирать все поды узла из
  трафика. Закрыт 2026-11-18 как not planned, в закрытии указано, что случай
  graceful shutdown остаётся в
  [#116965](https://github.com/kubernetes/kubernetes/issues/116965). Наш
  основной сценарий не этот: узел затем уходит в `Unknown`, но первая фаза
  (`Ready=False`, пока под ещё отвечает) описывается тем же issue.

**Почему окно периодически длинное или короткое.** Это не один и тот же
дефект, который то срабатывает, то нет, а смесь двух исходов одного процесса:
первый успех пробы до удаления мёртвого endpoint или после него.

1. До остановки узла в Endpoints `kube-dns` три адреса CoreDNS, все живые.
   `redis-cloudpirates` анонсирует мастер и Sentinel по FQDN headless-сервиса,
   поэтому Sentinel синхронно разрешает имена через CoreDNS на каждом новом
   подключении, а не один раз при старте. Проба `_ask` дополнительно делает
   `getent hosts` по имени мастера в том же поде.
2. В `t = 0` узел с одной из реплик CoreDNS остановлен, но её IP остаётся в
   Endpoints `kube-dns`, пока узел не станет `NotReady`/`unreachable` и
   endpoint-контроллер не уберёт адрес. В 20 повторах 2026-12-24 это занимало
   154,8–311,2 с (медиана 307,6 с без NodeLocal и 224,2 с с ним). Прямой замер
   2026-12-25 (5 повторов, issue #198) показал, что под перестаёт отвечать
   через 8,6–15,2 с после начала stop, а его IP остаётся в готовых `addresses`
   ещё 148,7–297,4 с ±0,7 с после последнего ответа и в `notReadyAddresses` не
   попадает; от начала stop до удаления endpoint прошло 161,8–309,3 с.
3. Пока мёртвый адрес в списке, Cilium в strict-режиме выбирает backend из
   трёх адресов для каждого нового DNS-запроса. Попадание на живую реплику
   разрешает имя за обычное время; попадание на мёртвую — молчание до
   таймаута резолвера. `dnsConfig` (`timeout: 1`, `attempts: 2`, `ndots: 2`)
   ограничивает один запрос, но не убирает повторные разрешения: если
   `getaddrinfo` внутри Sentinel застревает на мёртвом backend-е, основной
   поток Sentinel перестаёт отвечать на `SENTINEL get-master-addr-by-name`, и
   проба падает на шаге `sentinel` по своему таймауту 5 с, не доходя до
   `getent`.
4. **Короткое окно** получается, когда одна из попыток пробы до удаления
   endpoint-а попала на живую реплику CoreDNS и вернула первый успех. Это
   ещё не восстановление: мёртвый адрес остаётся в Endpoints, следующие
   запросы снова могут попасть на него, и проба опять падает. Например,
   `plain r5`: первый отказ на 66,4 с, первый успех на 76,7 с (окно 10,2 с),
   последний отказ на 298,2 с, endpoint удалён на 308,1 с. Один неудачный
   сэмпл пробы занимает до 10 с (два пода по 5 с), поэтому даже несколько
   отказов подряд дают окно в десятки секунд. Промежуточный случай —
   `nodelocal r9`: первый отказ на 14,7 с, первый успех на 89,1 с (окно
   74,4 с), последний отказ на 245,9 с, endpoint удалён на 274,3 с.
5. **Длинное окно** получается, когда до удаления мёртвого endpoint-а
   успешного сэмпла не случилось: Sentinel всё это время блокируется на
   синхронном DNS, а проба видит только таймауты. Первый успех приходит после
   удаления адреса из Endpoints, поэтому длинное окно близко ко времени жизни
   мёртвого endpoint-а за вычетом времени до первого отказа. Примеры:
   `plain r1` — первый отказ 13,4 с, первый успех 310,7 с (окно 297,3 с),
   endpoint удалён на 308,5 с; `plain r2` — 13,9 → 300,0 с (286,1 с) при
   endpoint-е 306,6 с; `nodelocal r1` — 19,9 → 252,1 с (232,2 с) при
   endpoint-е 255,5 с.
6. После удаления мёртвого адреса в Endpoints остаются две живые реплики
   CoreDNS, и DNS восстанавливается устойчиво. Новая третья реплика появляется
   позже: в 11 ячейках она была готова через 339,5–344,3 с, в 9 не успела за
   600 с до возврата узла, но DNS при этом уже работал на двух живых
   репликах. Редкие одиночные отказы после удаления endpoint-а всё же были:
   `nodelocal r1` — один таймаут `getent` на 627,5 с, `nodelocal r10` — два
   таймаута Sentinel на 520,5 и 525,7 с, `plain r8` — `recovered=false`
   из-за пробы по мастеру на остановленном узле. Они не меняют основной
   механизм, но показывают, что и «последний отказ» не является идеальной
   метрикой RTO.

Поэтому исход измерения зависит от того, попал ли хотя бы один ранний
DNS-запрос на живую реплику CoreDNS. В 20 повторах 2026-12-24 окон <60 с было
14 из 20 (6/10 plain и 8/10 nodelocal), ≥60 с — 6 (4/10 plain и 2/10
nodelocal). Доля длинных окон в plain 0,4, в nodelocal 0,2, поэтому в
независимой паре «длинное plain / короткое nodelocal» вероятность порядка
`0,4 × 0,8 ≈ 0,32`: в 100 скрещенных парах отношение ≥7,57 встретилось в
27/100, в 10 парных повторах — в 3/10. Исходные 162,7 с против 21,5 с —
отношение 7,57 — укладываются в такое сочетание длинного и короткого окна.
Это не воспроизводимость эффекта NodeLocal, а периодическое выпадение одной
из двух ветвей одного и того же DNS-механизма.

Путь DNS по счётчикам и `resolv.conf` тот же, что и 2026-12-23: во всех 20
ячейках у пробных подов `nameserver 10.96.0.2`, CoreDNS до и после ячейки по
3 пода, прирост `coredns_cache_requests_total` — 4302–58399 без NodeLocal и
6006–24885 с ним (cache misses 274–1648 и 1793–5173). У NodeLocal прирост
`node_local_requests` всего 25–31 запрос, `node_local_misses` (сумма cache и
proxy misses) 50–62, hits 0 или метрики нет: это счётчики нового пода
NodeLocal, поднявшегося на вернувшемся узле, старые поды NodeLocal запросов
пробы не получили. В снимках Cilium `kube-dns` до отказа три backend-а,
после — два.

**Уборка после возврата узла.** Серия остановок узла оставляет в API поды
`ContainerStatusUnknown`: контроллеры пересоздают поды, а старые висят, пока
kubelet остановленной ВМ не подтвердит удаление; в пике за 20 ячеек накопилось
1063 таких пода. На вернувшемся узле при этом остаются taint-и
`node.cloudprovider.kubernetes.io/shutdown` и `node.kubernetes.io/unreachable`:
без снятия на узел не садятся новые CoreDNS, NodeLocal DNSCache и поды
вариантов. Сценарий теперь в начале каждой ячейки и сразу после возврата узла
удаляет поды `ContainerStatusUnknown` во всех namespace
(`kubectl delete pod --force --grace-period=0 --wait=false`) и снимает
оставшиеся taint-и; счётчики до/после, список оставшихся подов и проверка `ok`
пишутся в поле `cleanup` артефакта ячейки, а провал очистки валит ячейку после
записи артефакта.

**Выводы.**

- На одном и том же узле и в одной зоне разброс первого успеха
  воспроизводится в обеих конфигурациях: повтор 1 — 280,4 с без NodeLocal и
  287,5 с ним, повтор 2 — 20,9 с без NodeLocal и 19,8 с ним. В 20 повторах
  2026-12-24 без NodeLocal окно 10,2–297,3 с (медиана 26,9 с), с NodeLocal
  5,2–232,2 с (медиана 17,0 с), распределения перекрываются, а отношение 7,6×
  встречается лишь в 3/10 парных повторов. Время удаления мёртвого endpoint из
  `kube-dns` и готовности CoreDNS при этом остаётся в сотнях секунд. По сырым
  отсчётам короткое окно — не восстановление DNS: после него проба ещё долго
  падает, а устойчиво она восстанавливается после удаления мёртвого endpoint;
  длинное окно — когда первого успеха до удаления endpoint не случилось.
- Влияние NodeLocal DNSCache на окно на этом стенде измерить нельзя: трафик
  подов идёт мимо него. Прежний вывод от 2026-12-21 о том, что NodeLocal не
  сокращает окно (211,6 → 217,2 с при отказе CoreDNS и 125,1 → 273,8 с при
  остановке узла), остаётся верным для CoreDNS, но не является проверкой
  NodeLocal: обе конфигурации тогда тоже шли через CoreDNS. Для проверки
  NodeLocal нужен кластер без Cilium kube-proxy replacement или настройка
  `dnsConfig.nameservers: [169.254.20.10]` у подов, это отдельная задача.
- При полном отказе CoreDNS окно ~215 с в обеих конфигурациях: проба
  восстанавливается после возврата реплик CoreDNS (`t_coredns_ready_s` 33,6–36,9
  с от конца 180-секундной паузы), кворум просел до 2–3 из 3. Модель из
  `e2e/DESIGN.md` о падении окна до единиц секунд при 2+ репликах CoreDNS на
  стенде не подтвердилась.
- `dnsConfig` в `helm/redis-cloudpirates/values.yaml` (`timeout: 1`,
  `attempts: 2`, `ndots: 2`) остаётся нужен: он ограничивает худший случай
  одного запроса и перебор search-доменов для коротких имён, а окно при отказе
  DNS всё равно определяется тем, когда Kubernetes уберёт мёртвый endpoint.
- `start_node` в сценарии теперь пропускает статус `STARTING`: Managed K8s
  сам поднимает остановленный инстанс, и повторный `yc compute instance start`
  в этом состоянии API отклоняет.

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
Затем снимается и копия `a`: стенд возвращается к исходному набору, и
следующий `--variant` не видит в общем namespace `<namespace>-a` чужие поды и
серии метрик. Общий оператор `valkey-operator` при этом остаётся. Общая
посадка копий на одни узлы записывается в отчёт, но ошибкой не считается.

Прогон 2026-12-21 по каждому варианту отдельно: все инварианты
выполняются у обеих копий. У Sentinel-вариантов по три пода на копию в трёх
зонах и на трёх узлах, у кластера — по шесть подов, мастера в трёх зонах;
в копии `a` оператора два пода данных разделили один узел (5 узлов из 6), это
не нарушает инвариант — у оператора проверяются зоны мастеров, а не
уникальность узлов всех подов. Маркеры и хеш-теги не пересекаются, отказ
мастера копии `a` не меняет копию `b`, метрики приходят по одной серии на под
без дублей. Копия `b` удаляется вместе с PVC и PV, копия `a` на момент проверки
остаётся живой, затем удаляется и она.

| Вариант              | Поды a/b | Зоны a/b | Узлы данных a/b | Новый мастер a, с | Серии метрик a+b | Удалено копии b (PVC/PV) |
| -------------------- | -------- | -------- | --------------- | ----------------- | ---------------- | ------------------------ |
| `redis-cloudpirates` | 3/3      | 3/3      | 3/3             | 2,9               | 6 из 6           | 3/3                      |
| `redis-groundhog2k`  | 3/3      | 3/3      | 3/3             | 3,8               | 6 из 6           | 3/3                      |
| `valkey-official`    | 3/3      | 3/3      | 3/3             | 2,9               | 6 из 6           | 3/3                      |
| `valkey-operator`    | 6/6      | 3/3      | 5/6             | 8,6               | 12 из 12         | 6/6                      |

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

### Пропускная способность и задержка

Замер `test_performance`. Все четыре варианта покрывают девять
профилей — 36 замеров. Все прошли без сбоев: мастер не переключался во время
замера и перезапусков не было. Замеры идут со снятым мониторингом: Grafana, VMAlert
и скрейпы дают дополнительную нагрузку и мешают сравнивать движки.
Клиент — `redis-benchmark` с закреплённым образом Redis, один и тот же
для Redis и Valkey: иначе сравнивались бы не движки, а версии протокола.
Клиентские поды стоят на всех трёх зонах, а каждый мастер меряется из соседней
зоны — замер с того же узла идёт через loopback и даёт на порядок больше, так
что таблица описывала бы раскладку подов. SET и GET — отдельные вызовы; кластер
меряется по каждому шарду литеральным хеш-тегом, поэтому GET читает записанное,
а не промахивается мимо слота. AOF за диском успевал
везде, вытеснений нет.

#### `pipeline-64b` (64 Б)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 133,03     | 519,5      | 25,1        | 74          |
| `redis-groundhog2k`  | 127,50     | 498,3      | 26,2        | 76          |
| `valkey-official`    | 117,48     | 443,1      | 31,7        | 73          |
| `valkey-operator`    | 320,87     | 921,5      | 42,8        | 76          |

#### `pipeline-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 6,51       | 138,5      | 60,1        | 35          |
| `redis-groundhog2k`  | 7,31       | 138,9      | 50,7        | 53          |
| `valkey-official`    | 7,08       | 117,2      | 78,0        | 55          |
| `valkey-operator`    | 16,67      | 331,8      | 93,4        | 70          |

#### `mixed-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 6,64       | 128,5      | 22,6        | 35          |
| `redis-groundhog2k`  | 7,30       | 128,8      | 21,8        | 46          |
| `valkey-official`    | 7,23       | 124,8      | 23,9        | 57          |
| `valkey-operator`    | 17,55      | 332,1      | 29,9        | 56          |

#### `pipeline-8kb` (8 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 1,86       | 23,4       | 32,1        | 118         |
| `redis-groundhog2k`  | 2,21       | 23,0       | 24,0        | 51          |
| `valkey-official`    | 2,21       | 22,6       | 34,7        | 55          |
| `valkey-operator`    | 5,48       | 60,5       | 35,1        | 63          |

#### `payload-20kb` (20 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,30       | 6,4        | 9,2         | 33          |
| `redis-groundhog2k`  | 0,29       | 7,1        | 8,2         | 28          |
| `valkey-official`    | 0,30       | 7,1        | 8,3         | 38          |
| `valkey-operator`    | 0,65       | 17,6       | 11,7        | 94          |

#### `payload-100kb` (100 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,20       | 1,3        | 8,4         | 31          |
| `redis-groundhog2k`  | 0,21       | 1,5        | 8,0         | 33          |
| `valkey-official`    | 0,20       | 1,4        | 8,8         | 48          |
| `valkey-operator`    | 0,57       | 3,6        | 11,5        | 39          |

#### `payload-120kb` (120 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,17       | 1,2        | 9,6         | 29          |
| `redis-groundhog2k`  | 0,21       | 1,4        | 8,2         | 40          |
| `valkey-official`    | 0,20       | 1,4        | 9,1         | 36          |
| `valkey-operator`    | 0,56       | 3,2        | 12,5        | 31          |

#### `latency-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 0,26       | 0,3        | 5,5         | 10          |
| `redis-groundhog2k`  | 0,34       | 0,4        | 4,3         | 10          |
| `valkey-official`    | 0,34       | 0,3        | 4,7         | 10          |
| `valkey-operator`    | 0,71       | 0,8        | 8,4         | 10          |

#### `saturation-1kb` (1 КиБ)

| Вариант              | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
| -------------------- | ---------- | ---------- | ----------- | ----------- |
| `redis-cloudpirates` | 2,52       | 114,1      | 23,4        | 29          |
| `redis-groundhog2k`  | 2,03       | 128,1      | 31,9        | 51          |
| `valkey-official`    | 2,01       | 118,5      | 34,3        | 23          |
| `valkey-operator`    | 6,96       | 336,1      | 39,7        | 104         |

CPU узла — пиковая загрузка одного узла за замер по kubelet summary, процент от
ёмкости узла (2 vCPU). Выше 100 % оказались два пика: 118 % у
`redis-cloudpirates` в `pipeline-8kb` (2,36 ядра) и 104 % у `valkey-operator`
в `saturation-1kb` (2,08 ядра); это единичные сэмплы, в выводы они не берутся.

Что видно:

- **Узел 2 vCPU близок к пределу на мелких пайплайнах.** Пик загрузки узла —
  23–76 % в большинстве профилей, а у `valkey-operator` на `payload-20kb` —
  94 %. Серверная задержка при этом остаётся микросекундной: p50 на 64 Б —
  1 мкс, p99 — 3–8 мкс на SET и 1 мкс на GET; на крупных значениях серверная
  p99 SET растёт до 24–32 мкс, но запись там определяет сеть, а не разбор
  команд.
- **Движок при одинаковой топологии даёт сопоставимые цифры, а не кратный
  выигрыш.** `redis-cloudpirates` (Redis 8.12.2) и `valkey-official` (Valkey
  9.2.2) — одна топология Sentinel с одним мастером. На 64 Б Valkey пишет
  117,48 против 133,03 тыс. SET (−12 %) и читает 443,1 против 519,5 тыс. GET
  (−15 %); на 1 КиБ запись выше на 9 % (7,08 против 6,51 тыс.), а чтение ниже
  на 15 % (117,2 против 138,5 тыс.); на `mixed-1kb` запись выше на 9 % (7,23
  против 6,64 тыс.), чтение ниже на 3 % (124,8 против 128,5 тыс.). На 8–120 КиБ
  разница в пределах 20 %. Устойчивого преимущества движка эти замеры не
  показывают: замена Redis на Valkey сама по себе стенд не ускоряет.
- **Упаковка чарта меняет цифры не сильнее движка.**
  `redis-cloudpirates` и `redis-groundhog2k` — один Redis и одна топология
  Sentinel, различается чарт. Groundhog2k на 64 Б даёт 127,50 против 133,03 тыс.
  SET (−4 %) и 498,3 против 519,5 тыс. GET (−4 %), на 1 КиБ — 7,31 против
  6,51 тыс. SET (+12 %) и 138,9 против 138,5 тыс. GET (+0,3 %), на `mixed-1kb`
  — +10 % по SET и +0,2 % по GET. Загрузка узла у обоих близкая (73–76 % на
  64 Б). Это разница не движка, а сайдкаров и раскладки подов по узлам, и она
  не превосходит разницу Redis против Valkey.
- **Кластер складывает шарды, но на шард выходит меньше одного мастера.**
  Три шарда `valkey-operator` дали 320,87 тыс. SET и 921,5 тыс. GET на 64 Б
  против 133,03 тыс. и 519,5 тыс. у лучшего Sentinel-варианта — 2,4× и 1,8×.
  На шард это 107 тыс. SET и 307 тыс. GET, то есть меньше любого одного мастера
  Sentinel (117–133 тыс. и 443–520 тыс.). На 1 КиБ кластер даёт 16,67 тыс. SET
  и 331,8 тыс. GET против 7,31 и 138,9 тыс. — 2,3× и 2,4×, но на шард снова
  ниже (5,6 тыс. и 110,6 тыс.). Выигрыш даёт число мастеров, а не движок, и
  цена — клиент, который раскладывает ключи по слотам.
- **Запись упирается в число команд в полёте и RTT.** Для write-профилей
  rps ≈ (клиенты × пайплайн) / RTT: у Sentinel-вариантов 48×16 и 6×4 дают
  117–133 тыс. и 6,5–7,3 тыс. на разных объёмах значения, потому что RTT между
  зонами — около 5 мс. AOF за диском успевал везде (`aof_kept_up = true`), то
  есть замерялась не перезапись. Поэтому «мощнее» в профилях записи растит
  объём выборки, а не число команд.
- **`saturation-1kb` не про запись.** Две копии клиента бьют в один мастер
  одновременно, но с мелким пайплайном записи (2×2), поэтому SET в нём ниже,
  чем у одиночного клиента с 6×4, — сравнивать их нельзя. Профиль показывает
  предел чтения: 114,1–128,1 тыс. GET у Sentinel-вариантов и 336,1 тыс. у
  кластера из трёх шардов (2,6× к лучшему Sentinel).
- **Задержка без пайплайна — это RTT, а не движок.** Одиночный клиент даёт
  346–357 запросов в секунду (2,8–2,9 мс на запрос) при RTT между зонами около
  3–5 мс. У кластера в таблице 758 запросов в секунду — это сумма по трём
  шардам, то есть примерно 253 запроса на шард. Разницу движков показывает
  серверная p99 из `INFO latencystats` — единицы-десятки микросекунд.

**Диск стенда.** `network-ssd` считает производительность блоками по 32 ГиБ:
один блок — 1000 IOPS и 15 МБ/с на запись, два — вдвое больше. В values всех
четырёх вариантов диск — 40 ГиБ (два блока), на нём `dd oflag=direct` даёт
30,9 МБ/с. Профили записи от размера диска почти не зависят: при мелком
пайплайне запись ограничена RTT, а не диском. Запас в 30 МБ/с нужен не этим
профилям, а перезаписи AOF, RDB-снимку и загрузке датасета — они идут на том
же диске и делят его пропускную способность с замерами.

Память после профиля 20 КиБ — 468–477 МБ на мастер у Sentinel-вариантов и
1438 МБ суммарно по трём мастерам у кластера (около 479 МБ на шард).
Вытеснений нет ни у кого. Методика, профили и переменные окружения — в
`e2e/README.md`, раздел «performance-режим».

## Какие проекты не тестируются и почему

Список неподходящих проектов и проектов, ждущих исправления, — в [docs/untested.md](docs/untested.md).

## Удаление

Команды и нюансы удаления стенда — в [docs/uninstall.md](docs/uninstall.md).

## Заключение: ответы на вопросы

**1. Переживают ли запись и чтение отказ мастера?**  
Да, все четыре варианта.

**2. Сколько длится переключение мастера?**  
В полном прогоне e2e минимальное время до нового мастера у `valkey-official` — 3,0 с; второй вариант `redis-cloudpirates` +13 %, третий вариант `redis-groundhog2k` +33 %, четвёртый вариант `valkey-operator` +170 %. При отказе зоны с мастером Sentinel-варианты переключались примерно за секунду. При отказе узла с мастером новый мастер появился через 5,4–6,5 с от начала остановки (`redis-cloudpirates` и `valkey-official`), а `valkey-operator` подхватил шард 2 репликой.

**3. Как быстро проходит первая подтверждённая запись после обрыва?**  
В полном прогоне e2e первая подтверждённая запись после обрыва быстрее всего у `valkey-operator` — за 8,8 с; второй вариант `redis-groundhog2k` +32 %, третий вариант `redis-cloudpirates` +45 %, четвёртый вариант `valkey-official` +82 %. Writer ждёт подтверждения от каждой реплики (`WAIT N`), поэтому это дольше ручных замеров.

**4. Теряются ли записи, которые клиент получил подтверждёнными?**  
Нет. В прогоне e2e подтверждённые записи сохранили все четыре варианта — потерь 0 из 931 у `redis-cloudpirates`, 0 из 925 у `redis-groundhog2k`, 0 из 905 у `valkey-official` и 0 из 1227 у `valkey-operator`. AOF включён везде (`appendonly yes`, `appendfsync everysec`), поэтому при отказе диска или всех копий граница потери — около секунды записей, а не всё с последнего RDB-снимка.

**5. Что происходит при отказе зоны?**  
Замер 2026-12-21 с двумя репликами CoreDNS, отказ зоны `ru-central1-a` в двух проходах: `NotReady` через 11,5–11,6 с, обе ВМ остановлены через 27,6–35,3 с и подняты instance group в `RUNNING` через 67,1–82,7 с, узлы `Ready` через 155,1–161,8 с. Шесть подов с зональными PVC висели в `Pending` до возврата узлов — планировщик не мог поставить их в чужие зоны из-за node affinity тома и пода, а в своей зоне не было `Ready`-узлов; все 18 подов вернулись в `Ready` через 250,8–265,2 с (около 4,2–4,4 минуты), раскладка 1/1/1 и по два пода оператора на зону восстановилась. В первом проходе мастера `redis-groundhog2k-2` и `valkey-official-0` были в зоне A и переключились на `redis-groundhog2k-0` за 16,4 с и на `valkey-official-2` за 10,1 с (`+switch-master`), а `redis-cloudpirates` не переключался (мастер в F), но из-за DNS-окна его Sentinel отвечали с ошибками и `NOQUORUM`; после возврата везде 3 из 3. `valkey-operator` в первом проходе потерял двух мастеров из трёх (в A было `0-0-0` и `2-1-0` после прошлых failover) и показал `cluster_state:fail` при `slots_fail:0`; после возврата зоны `cluster_state:ok`. Во втором проходе после возврата мастеров по зонам через `CLUSTER FAILOVER` шард 0 подхватила реплика `0-1-0` в D за 10,1 с при `cluster_state:ok` всё время и `slots_fail:0`, вернувшийся мастер стал репликой. У `redis-groundhog2k` после возврата снова выросли `num-other-sentinels` из-за старых IP ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)), `SENTINEL RESET redisha` вернул 2/2.

**6. Что даёт плановое обслуживание узла?**  
Замер 2026-12-21: под с зональным PVC переезжает на второй узел своей зоны, поэтому все шесть `kubectl drain` завершились за 8,8–63,5 с без таймаута и без потери бюджета PDB. Минимальное время восстановления после `uncordon` у `redis-groundhog2k` — 5,1 с; второй вариант `valkey-official` +6 % к минимуму, третий вариант `redis-cloudpirates` +8 %, четвёртый вариант `valkey-operator` +88 %. Здоровье под `cordon` сохранили `redis-cloudpirates`, `valkey-official` и `valkey-operator` на всех шести узлах, а `redis-groundhog2k` на `rc1d-redis-osor` не прошёл `healthy_after_drain` и `restored`: после шести drain устаревшие записи Sentinel подняли порог кворума до `NOQUORUM 3 usable Sentinels` при `num-other-sentinels: 6` (#77); `SENTINEL RESET redisha` на всех трёх подах вернул `num-other-sentinels: 2` и `OK 3 usable Sentinels`.

**7. Когда Sentinel теряет кворум при отказе зоны — виноват кворум или DNS?**  
DNS. В замере 2026-12-21 с двумя репликами CoreDNS после остановки зоны `ru-central1-a` мёртвый endpoint CoreDNS (`10.112.0.252` на `rc1a-redis-ohes`) оставался в `kube-dns` до возврата узла (убран к 116,0 с, узлы `Ready` на 155,1 с), новый под стал `Ready` на 194,0 с: в окне у CloudPirates команды Sentinel висели или падали, `ckquorum` показывал `NOQUORUM`, у официального чарта Valkey отвечали 0–1 из 3 Sentinel. Sentinel у CloudPirates и официального чарта Valkey анонсирует себя и мастер по FQDN: `getaddrinfo` на мёртвый адрес блокировал поток Sentinel примерно на 20 с. У `redis-groundhog2k` адреса заданы IP, DNS его не затронул; кворум у него падает по другой причине — из-за устаревших записей Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)). В values CloudPirates задан `dnsConfig` (`timeout: 1`, `attempts: 2`, `ndots: 2`), он сокращает худший случай одного запроса до ~2 с, но общий вывод — смотреть и на DNS, а не только на кворум. В замере DNS-матрицы 2026-12-23 с фиксированным узлом `rc1a-redis-ekaq` (`ru-central1-a`) и двумя повторами `zone` первый успех разошёлся на одном и том же узле: повтор 1 — 280,4 с без NodeLocal и 287,5 с ним, повтор 2 — 20,9 и 19,8 с, при стабильном удалении endpoint из `kube-dns` через 304,6–313,0 с и готовности CoreDNS через 337,3–346,8 с; при отказе `dns` окно 215,3 и 216,5 с (кворум 3 и 2 из 3). Сырые отсчёты 2026-12-23 (`20261223-issue168-zone-ygik2`) показали, что короткое окно — не восстановление DNS: проба ещё падает до удаления мёртвого endpoint, а успешные попытки до него — попадания `getent` на живую реплику CoreDNS. В 20 повторах `zone` 2026-12-24 (`ru-central1-a`, 10 plain и 10 nodelocal) разброс сохранился в обеих конфигурациях: без NodeLocal 10,2–297,3 с (медиана 26,9 с), с ним 5,2–232,2 с (медиана 17,0 с), распределения перекрываются, отношение ≥7,57× только в 3/10 парных повторов. На стенде Cilium с `kube-proxy-replacement: strict` NodeLocal DNSCache в DNS-трафик подов не попадает (проверено по неизменному счётчику запросов NodeLocal при росте счётчика CoreDNS), поэтому ячейки с ним и без него меряют один путь, а прежний вывод 2026-12-21 об отсутствии сокращения окна относится к CoreDNS, а не к проверке NodeLocal. `dnsConfig` в values CloudPirates по-прежнему нужен (подробнее — раздел «DNS-матрица: NodeLocal DNSCache»). Прямой замер 2026-12-25 (5 повторов `zone` на `rc1a-redis-ejel`, без NodeLocal) показал, сколько IP неотвечающего пода CoreDNS остаётся в готовых `addresses` `kube-dns`: 148,7–297,4 с ±0,7 с после последнего ответа пода; в `notReadyAddresses` адрес не попадает.

**8. Даёт ли Valkey выигрыш в производительности и что важнее — движок (Redis или Valkey) или топология (Sentinel или шардированный кластер)?**  
Движок здесь — Redis против Valkey, топология — один мастер с репликами и Sentinel против шардированного кластера из трёх мастеров; сам по себе движок выигрыша в разы не даёт. В замере Valkey 9.2.2 с официальным чартом против Redis 8.12.2 CloudPirates при одинаковой топологии: на 64 Б максимальная запись у `redis-cloudpirates` — 133,03 тыс. SET, у `valkey-official` −12 % от максимума (117,48 тыс.); максимальное чтение тоже у `redis-cloudpirates` — 519,5 тыс. GET, у `valkey-official` −15 % (443,1 тыс.). На 1 КиБ запись практически одинаковая: максимальная у `valkey-official` — 7,08 тыс. SET, у `redis-cloudpirates` −8 % (6,51 тыс.); максимальное чтение у `redis-cloudpirates` — 138,5 тыс. GET, у `valkey-official` −15 % (117,2 тыс.). На 8–120 КиБ разница в пределах 20 %. Выигрыш даёт топология: максимальная пропускная способность на 64 Б у `valkey-operator` — 320,87 тыс. SET и 921,5 тыс. GET; второй вариант `redis-cloudpirates` −59 % по SET и −44 % по GET от максимума (133,03 и 519,5 тыс.), третий вариант `redis-groundhog2k` −60 % и −46 % (127,50 и 498,3 тыс.), четвёртый вариант `valkey-official` −63 % и −52 % (117,48 и 443,1 тыс.). Это 2,4× и 1,8× к лучшему Sentinel-варианту. Упаковка чарта меняет цифры не сильнее движка: на 64 Б максимальная запись у `redis-cloudpirates` — 133,03 тыс. SET, у `redis-groundhog2k` −4 % (127,50 тыс.); максимальное чтение тоже у `redis-cloudpirates` — 519,5 тыс. GET, у `redis-groundhog2k` −4 % (498,3 тыс.).

**9. Когда `valkey-operator` выигрывает, а когда нет?**  
Выигрыш `valkey-operator` в 2–3 раза — это сумма трёх мастеров, а не постоянное преимущество: на один шард кластер на 20 % медленнее по SET и на 41 % по GET лучшего мастера Sentinel (107 против 133,03 тыс. SET и 307 против 519,5 тыс. GET на 64 Б), то есть ниже любого Sentinel-варианта (117–133 и 443–520 тыс.). Горячий ключ и мультиключевые операции по шардам не раскладываются, данных подов вдвое больше (6 против 3), а переключение мастера дольше на 170 %, возврат после `uncordon` — на 88 %. Пик загрузки узла 2 vCPU — 23–76 % в большинстве профилей (94 % у `valkey-operator` на `payload-20kb`, 118 % у `redis-cloudpirates` на `pipeline-8kb` и 104 % у `valkey-operator` на `saturation-1kb`), то есть на мелких пайплайнах узел уже близок к пределу. Минимальная задержка p99 на `latency-1kb` у `redis-groundhog2k` — 4,3 мс; второй вариант `valkey-official` +9 % (4,7 мс), третий вариант `redis-cloudpirates` +28 % (5,5 мс), четвёртый вариант `valkey-operator` +95 % (8,4 мс).


## Issue

Сгруппировано по проектам: сначала upstream-issue, из-за которых в стенде есть обходы, затем задачи этого репозитория. Состояние — текущее.

**OT-CONTAINER-KIT/redis-operator**

- [#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978) — после удаления пода мастера пересозданный под поднимается одиночным мастером с одним слотом, шард остаётся с `cluster_slots_fail`, а оператор зацикливается на `cluster create`. Открыт; из-за него оператор выведен из стенда.
- [#1985](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1985) — `RedisCluster` остаётся `Ready` после потери шарда: здоровье проверяется только при переходе в `Ready`, а не постоянно. Исправление в `main` (PR [#2031](https://github.com/OT-CONTAINER-KIT/redis-operator/pull/2031), смержен 2026-12-12; мейнтейнер заменил повторную проверку через `pods/exec` на прямой `CLUSTER INFO` по лидерам), issue закрыт. Исправление вошло в релиз 0.28.1 (2026-12-21). На возврат оператора в стенд это не влияет — он выведен из-за [#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978).

**DataDog/redis-cluster-kubernetes-operator**

- [#34](https://github.com/DataDog/redis-cluster-kubernetes-operator/issues/34) — `kubeVersion` в чарте исключает Kubernetes 1.34 и 1.35, установка на стенде невозможна. Открыт; вариант не тестируется.

**groundhog2k/helm-charts**

- [#1611](https://github.com/groundhog2k/helm-charts/issues/1611) — при `haMode.enabled` Sentinel работает сайдкаром в подах данных, а spread по зонам по умолчанию не задан: отказ зоны с двумя подами снимает кворум Sentinel. Закрыт 2026-11-23; в чарте 2.5.6 `topologySpreadConstraints` по-прежнему пуст, поэтому в стенде spread задан явно.
- [#1631](https://github.com/groundhog2k/helm-charts/issues/1631) — у чарта только `metrics.serviceMonitor`, опции `metrics.podMonitor` нет. Закрыт 2026-12-21, исправлено в 2.5.6 (PR [#1632](https://github.com/groundhog2k/helm-charts/pull/1632)): `metrics.podMonitor` рендерит один endpoint `/metrics` на порт `exporter` с селектором только подов данных. В стенде `metrics.podMonitor.enabled: true`, это единственный скрейп варианта; `metrics.serviceMonitor.enabled: false`. У копий в разных namespace свои `PodMonitor`, потому что `metadata.namespace` в шаблоне нет и `namespaceSelector` не задан.

**CloudPirates-io/helm-charts**

- [#1922](https://github.com/CloudPirates-io/helm-charts/issues/1922) — при заданном `pdb.maxUnavailable` чарт не обнуляет `pdb.minAvailable`, рендерит PDB с обоими полями, и `helm install` падает. Закрыт 2026-11-16, исправлено в 0.40.0; стенд ставит 0.42.11.
- [#2014](https://github.com/CloudPirates-io/helm-charts/issues/2014) — у чарта только `metrics.serviceMonitor`, опции `metrics.podMonitor` нет. Закрыт 2026-12-21, исправлено в 0.42.10: `metrics.podMonitor` рендерит два endpoint, `/metrics` для Redis и `/scrape` с `target=localhost:26379` для Sentinel (`scrape_target=sentinel`). Оба endpoint смотрят на один порт `metrics`, поэтому на каждый под приходится две серии `redis_up`. В стенде `metrics.podMonitor.enabled: false`, скрейп с подов задаёт один `VMPodScrape` `redis-cloudpirates`.

**valkey-io/valkey-operator**

- [#893](https://github.com/valkey-io/valkey-operator/issues/893) — оператор не создаёт `PodMonitor`/`ServiceMonitor` для сайдкара экспортёра при `exporter.enabled`. Открыт; в стенде скрейп с подов задан собственным `VMPodScrape`.

**patsevanton/k8s-redis-valkey-lab**

- [#78](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/78) — воспроизведение дефекта OT-оператора на стенде, заменяет [#6](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/6): после отказа мастера пересозданный под не возвращается в кластер. На 0.28.1 не исправлено (релиз 2026-12-21 #1978 не затрагивает); логи и шаги — в upstream [#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978). Вариант выведен из стенда до появления upstream-исправления, повторить можно только после opt-in для `NODE_CONF_DIR`.
- [#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77) — `redis-groundhog2k`: после смены IP пода Sentinel помнит старый адрес, порог кворума растёт, и второй вытесненный под уже не переживается (`NOQUORUM`). Заменяет [#73](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/73); на чарте 2.5.6 кворум возвращает только `SENTINEL RESET`.
