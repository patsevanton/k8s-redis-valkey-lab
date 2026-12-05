# k8s-redis-valkey-lab

В этой статье тестируются решения для запуска [Redis](https://github.com/redis/redis) и [Valkey](https://github.com/valkey-io/valkey) в Kubernetes на отказоустойчивость. Terraform поднимает управляемый кластер в Yandex Cloud, а четыре варианта разворачиваются Helm-чартами и оператором одновременно на одних и тех же трёх узлах, и дальше каждый проходит одинаковые проверки: отказ мастера, узла и зоны, плановое обслуживание.

Рассматриваются три Helm-чарта — community-чарты [groundhog2k/redis 2.5.2](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates/redis 0.42.1](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) плюс официальный [valkey/valkey 1.1.0](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — и [оператор valkey-io](https://github.com/valkey-io/valkey-operator) для Valkey в кластерном режиме. Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версий, потреблению ресурсов, пропускной способности и задержкам, ограничениям при эксплуатации.

Дальше в статье — команды установки и проверок, ожидаемое поведение при отказах и результаты живого прогона: версии серверов, время переключения мастера, память подов. Замеры можно воспроизвести на своей инфраструктуре или расширить новыми сценариями.

Инфраструктура: зональный мастер Kubernetes 1.35 в `ru-central1-d`, три прерываемых узла 2 vCPU / 16 ГБ по одному в `ru-central1-d`, `ru-central1-a` и `ru-central1-e` без публичных IP, сеть `10.10.0.0/16` с NAT-шлюзом для исходящего трафика, Cilium в туннельном режиме VxLAN (он же CNI кластера).

## Что разворачивается

Четыре варианта делятся на два семейства. В первом (три Helm-чарта) данные реплицируются, а мастера выбирает Sentinel: у [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он запущен сайдкаром в поде с данными, у [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — отдельными подами. Во втором ([оператор Valkey](https://github.com/valkey-io/valkey-operator)) Sentinel нет вообще: это кластерный режим, где три шарда разложены по узлам, а отказоустойчивость даёт реплика внутри шарда. Поэтому «3 шарда × 1 реплика, 6 подов» у оператора означает 3 мастера и 3 реплики, а не шесть экземпляров Sentinel.

| Вариант | Режим | Поды с данными | Поды Sentinel | Всего подов | Версия |
|---|---|---|---|---|---|
| [`redis-groundhog2k`](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) (Helm, community-чарт) | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3 | Redis 8.12.0 |
| [`redis-cloudpirates`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) (Helm, community-чарт) | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3 | Redis 8.12.0 |
| [`valkey-official`](https://github.com/valkey-io/valkey-helm/tree/main/valkey) (Helm, valkey-io) | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 3 отдельных пода | 6 | Valkey 9.2.1 |
| [`valkey-operator`](https://github.com/valkey-io/valkey-operator) (оператор valkey-io) | Valkey Cluster | 6 (3 шарда × 1 реплика) | нет | 6 | Valkey 9.2.1 |

Всего подов — это поды с данными и Sentinel. Поды контроллеров в подсчёт не входят: `valkey-operator` добавляет один под в свой namespace. Все четыре варианта вместе — 18 таких подов плюс контроллер. При отказе зоны под с зональным PVC другой узел не подхватывает: диск создан в зоне пода и получил node affinity, поэтому замена висит `Pending`, пока узел не вернётся. На 16 ГБ все четыре варианта работают одновременно и держат нагрузку этого стенда — `redis-benchmark` на 10 000 ключей по 20 КБ, около 200 МБ данных на вариант; память, CPU и дисковый ввод-вывод при этом делят между собой все четыре стенда.

Во всех четырёх вариантах по умолчанию включены AOF (`appendonly yes`, `appendfsync everysec`) и `redis_exporter` в каждом поде с данными. AOF нужен, чтобы сравнение Redis и Valkey шло на одинаковой durability: при отказе диска или всех копий теряется не больше секунды записей, а не всё с последнего RDB-снимка. Экспортер отдаёт лаг репликации, состояние AOF и evictions; Prometheus в стенд не входит, метрики снимаются через port-forward или e2e.

### Состав подов

| Вариант | Поды | Контейнеры | Sentinel: экземпляры / кворум / группа | PDB |
|---|---|---|---|---|
| `redis-groundhog2k` | `redis-groundhog2k-0..2` | `redis-server` + `redis-sentinel` | 3 / 2 из 3 / `redisha` | `maxUnavailable: 1`, включается в values |
| `redis-cloudpirates` | `redis-cloudpirates-0..2` | `redis` + `sentinel` | 3 / 2 из 3 / `mymaster` | `maxUnavailable: 1`, включается в values |
| `valkey-official` | 3 пода данных + 3 отдельных пода Sentinel | `valkey` в поде данных, Sentinel — в своём поде | 3 / 2 из 3 / `mymaster` | два PDB по `maxUnavailable: 1` |
| `valkey-operator` | свой StatefulSet на каждый узел, имя пода в `status.podName` | один контейнер | нет | создаётся оператором автоматически |

Класс хранения задан явно (`yc-network-ssd`): StorageClass по умолчанию в кластере — `yc-network-hdd`. У HDD-диска блок размещения 256 ГБ и около 300 IOPS на блок, у SSD — 32 ГБ и 1000 IOPS на блок, то есть HDD даёт втрое меньше операций ввода-вывода и больше задержку. Redis и Valkey с `appendfsync everysec` и перезаписью AOF упираются именно в задержку записи, поэтому на HDD диск стал бы узким местом стенда и исказил замеры failover и потери записей.

### Sentinel или кластерный режим

**Sentinel нужен**, когда данные и запись помещаются на один узел, а нужна привычная семантика одного пространства ключей: `MULTI`, Lua по нескольким ключам, `SCAN` по всему набору, несколько логических баз. Sentinel — отдельный процесс без данных: по кворуму 2 из 3 он поднимает реплику до мастера и отдаёт клиентам новый адрес. Шардировать он не умеет, от потери последних записей не защищает (репликация асинхронная), прокси не заменяет и ограничений Kubernetes не отменяет: под с PVC в отказавшей зоне останется `Pending`.

**Кластерный режим нужен**, когда данные или запись не влезают в один узел. Мастера там переключает сам кластер, Sentinel в этом не участвует. Взамен — ограничения: только `db0`, мультиключевые операции по хеш-тегам в одном слоте, cluster-aware клиент.

| | Репликация + Sentinel (три чарта) | Кластер (valkey-operator) |
|---|---|---|
| Мастеров | 1 | 3, по шарду |
| Кто переключает мастера | Sentinel, кворум 2 из 3 | сам кластер |
| Память | один узел | сумма трёх шардов |
| Семантика | обычный Redis и Valkey | ограничения кластерного режима |
| Слабые места | кворум и задержка Sentinel; два сторожа в одной зоне — кворум теряется | шард без реплики в живой зоне; два мастера из трёх в отказавшей зоне — `cluster_state:fail` |

## Установка вариантов

Рабочие нагрузки кладутся в namespace `redis-valkey-lab`:

```bash
kubectl create namespace redis-valkey-lab
```

Под каждой командой установки приведён полный текст её values: те же файлы лежат в `helm/` и `operators/`.

### Helm: Redis, чарт groundhog2k

Репозиторий чарта: <https://github.com/groundhog2k/helm-charts/tree/master/charts/redis>.

```bash
helm repo add groundhog2k https://groundhog2k.github.io/helm-charts
helm repo update
helm install redis-groundhog2k groundhog2k/redis \
  --version 2.5.2 -n redis-valkey-lab \
  -f helm/redis-groundhog2k/values.yaml
```

Полный текст `helm/redis-groundhog2k/values.yaml`:

```yaml
# Redis 8.12.0 через community-чарт groundhog2k: репликация + Sentinel-сайдкар.
#
# Установка:
#   helm repo add groundhog2k https://groundhog2k.github.io/helm-charts
#   helm repo update
#   helm install redis-groundhog2k groundhog2k/redis \
#     --version 2.5.2 -n redis-valkey-lab \
#     -f helm/redis-groundhog2k/values.yaml
#
# appVersion чарта — 8.12.0; тег задан явно, чтобы фиксировать образ.
# Плавающих latest здесь нет.

image:
  registry: docker.io
  repository: redis
  tag: "8.12.0@sha256:56a1737794e36c3ebe8a4544a8ab421af3ab1a6488fb2238aec228c404933fed"
  pullPolicy: IfNotPresent

# HA-режим: Sentinel запускается сайдкаром в каждом поде, masterGroupName
# должны использовать клиенты для поиска мастера.
haMode:
  enabled: true
  replicas: 3
  masterGroupName: redisha
  quorum: 2
  downAfterMilliseconds: 5000
  failoverTimeout: 60000
  parallelSyncs: 1

storage:
  # 5 ГиБ, как у остальных вариантов: запас под AOF, его перезапись (старый и
  # новый файл одновременно) и RDB-снимок на 400 МБ данных.
  requestedSize: 5Gi
  # Класс задаём явно: в кластере по умолчанию yc-network-hdd,
  # а для сравнения Redis и Valkey нужен SSD, как у загрузочных дисков узлов.
  className: yc-network-ssd

resources:
  requests:
    cpu: 100m
    memory: 256Mi
  limits:
    cpu: "2"
    memory: 2Gi

# AOF включён по умолчанию: без него потеря при отказе диска или всех копий
# ограничена последним RDB-снимком, а не секундой. everysec — тот же режим,
# что у Valkey, чтобы сравнение шло на одинаковой durability.
redisConfig: |
  appendonly yes
  appendfsync everysec

# redis_exporter в каждом поде: лаг репликации, статус AOF, evictions и
# отказанные соединения нужны, чтобы разбирать потери и деградацию.
# Prometheus в стенд не входит, метрики снимаются через port-forward или e2e.
metrics:
  enabled: true
  exporter:
    image:
      registry: docker.io
      repository: oliver006/redis_exporter
      tag: "v1.99.0@sha256:2c0cdc2452096b5af460d870e72fa6ee2ebb971780f443a616885685d2c0ebad"
      pullPolicy: IfNotPresent
  # Чарт рендерит ServiceMonitor, как только включён exporter, а его CRD
  # (monitoring.coreos.com) ставит Prometheus Operator, которого в стенде нет:
  # helm install падал с "no matches for kind ServiceMonitor". У CloudPirates и
  # официального Valkey этот объект по умолчанию выключен, у groundhog2k — нет.
  serviceMonitor:
    enabled: false

sentinelResources:
  requests:
    cpu: 50m
    memory: 64Mi
  limits:
    cpu: 200m
    memory: 128Mi

# Жёстко разносим поды по зонам и узлам. Роли у Sentinel-схемы динамические,
# поэтому мастер и реплики не помечаются отдельно: при трёх подах в трёх зонах
# раскладка 1/1/1 гарантирует, что мастер и обе реплики в разных зонах, а
# падение зоны не уносит кворум 2 из 3.
# ScheduleAnyway этого не гарантирует: при нехватке памяти два пода из трёх
# садятся в одну зону, и кворум теряется (см. замер отказа зоны в README). Цена
# жёсткого варианта — под, которому не хватило места в своей зоне, остаётся
# Pending, а не переезжает в чужую.
# В селекторе обязателен instance: `app.kubernetes.io/name: redis` стоит у обоих
# Redis-чартов, и планировщик считает их поды общим пулом. С одним name
# раскладка 1/1/1 держится для суммы двух релизов, а не для каждого: на
# замере groundhog2k разложился 2/1/0, CloudPirates — 0/1/2.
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

# В чарте PDB выключен, пока не задан бюджет. Включаем для сопоставимого drain.
podDisruptionBudget:
  maxUnavailable: 1
```

### Helm: Redis, чарт CloudPirates

Репозиторий чарта: <https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis>.

```bash
helm install redis-cloudpirates \
  oci://registry-1.docker.io/cloudpirates/redis \
  --version 0.42.1 -n redis-valkey-lab \
  -f helm/redis-cloudpirates/values.yaml
```

Полный текст `helm/redis-cloudpirates/values.yaml`:

```yaml
# Redis 8.12.0 через community-чарт CloudPirates: репликация + Sentinel-сайдкар.
#
# Установка (чарт распространяется только по OCI):
#   helm install redis-cloudpirates \
#     oci://registry-1.docker.io/cloudpirates/redis \
#     --version 0.42.1 -n redis-valkey-lab \
#     -f helm/redis-cloudpirates/values.yaml
#
# Чарт 0.42.1 несёт appVersion 8.10.3, но образ задан явно: 8.12.0 с digest.
# Тег без digest может переехать, поэтому фиксируем оба.

architecture: replication
replicaCount: 3

image:
  registry: docker.io
  repository: redis
  tag: "8.12.0@sha256:56a1737794e36c3ebe8a4544a8ab421af3ab1a6488fb2238aec228c404933fed"
  pullPolicy: IfNotPresent

auth:
  enabled: false

sentinel:
  enabled: true
  image:
    registry: docker.io
    repository: redis
    tag: "8.12.0@sha256:56a1737794e36c3ebe8a4544a8ab421af3ab1a6488fb2238aec228c404933fed"
    pullPolicy: IfNotPresent
  resources:
    requests:
      cpu: 50m
      memory: 64Mi
    limits:
      cpu: 200m
      memory: 128Mi
  masterName: mymaster
  quorum: 2
  downAfterMilliseconds: 5000
  failoverTimeout: 60000
  parallelSyncs: 1

persistence:
  enabled: true
  # 5 ГиБ, как у остальных вариантов: запас под AOF, его перезапись (старый и
  # новый файл одновременно) и RDB-снимок на 400 МБ данных.
  size: 5Gi
  # Класс задаём явно: в кластере по умолчанию yc-network-hdd,
  # а для сравнения Redis и Valkey нужен SSD, как у загрузочных дисков узлов.
  storageClass: yc-network-ssd

resources:
  requests:
    cpu: 100m
    memory: 256Mi
  limits:
    cpu: "2"
    memory: 2Gi

# AOF включён по умолчанию: без него потеря при отказе диска или всех копий
# ограничена последним RDB-снимком, а не секундой. everysec — тот же режим,
# что у Valkey, чтобы сравнение шло на одинаковой durability.
extraConfig: |
  appendonly yes
  appendfsync everysec

# redis_exporter в каждом поде: лаг репликации, статус AOF, evictions и
# отказанные соединения нужны, чтобы разбирать потери и деградацию.
# Prometheus в стенд не входит, метрики снимаются через port-forward или e2e.
metrics:
  enabled: true
  image:
    registry: docker.io
    repository: oliver006/redis_exporter
    tag: "v1.99.0-alpine@sha256:7c3fbd30b73ffa151654f092713ff7b39a98dcbf35266439c4e8f08ad93b005e"
    pullPolicy: IfNotPresent

# Sentinel здесь анонсирует себя и мастер по FQDN headless-сервиса, поэтому
# резолв стоит в горячем пути. С настройками кластера по умолчанию
# (timeout: 5, attempts: 2) один вызов getaddrinfo на мёртвый адрес CoreDNS
# блокировал поток Sentinel примерно на 20 с — при отказе зоны это давало
# NOQUORUM на минуты.
# timeout: 1 и attempts: 2 сокращают худший случай одного запроса до ~2 с.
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

# Жёстко разносим поды по зонам и узлам. Sentinel здесь сайдкар в поде с
# данными, поэтому три пода в трёх зонах раскладываются 1/1/1 и мастер с
# репликами гарантированно оказываются в разных зонах. ScheduleAnyway этого не
# гарантирует: при нехватке памяти два пода могут сесть в одну зону.
# Цена — под, которому не хватило места в своей зоне, остаётся Pending.
# В селекторе обязателен instance: `app.kubernetes.io/name: redis` стоит у обоих
# Redis-чартов, и планировщик считает их поды общим пулом. С одним name
# раскладка 1/1/1 держится для суммы двух релизов, а не для каждого: на
# замере CloudPirates разложился 0/1/2, groundhog2k — 2/1/0.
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
  # С 0.40.0 maxUnavailable приоритетнее minAvailable: PDB рендерится только
  # с maxUnavailable, обнулять minAvailable больше не нужно.
  maxUnavailable: 1
```

### Helm: официальный Valkey

Репозиторий чарта: <https://github.com/valkey-io/valkey-helm/tree/main/valkey>.

```bash
helm repo add valkey https://valkey.io/valkey-helm
helm repo update
helm install valkey-official valkey/valkey \
  --version 1.1.0 -n redis-valkey-lab \
  -f helm/valkey-official/values.yaml
```

Полный текст `helm/valkey-official/values.yaml`:

```yaml
# Официальный Valkey Helm-чарт (valkey-io): репликация + Sentinel + HAProxy.
#
# Установка:
#   helm repo add valkey https://valkey.io/valkey-helm
#   helm repo update
#   helm install valkey-official valkey/valkey \
#     --version 1.1.0 -n redis-valkey-lab \
#     -f helm/valkey-official/values.yaml
#
# Отличия от Redis-чартов: Valkey и Sentinel — отдельные StatefulSet, поэтому
# подов больше. PersistentVolume создаётся на каждый под Valkey.

image:
  registry: docker.io
  repository: valkey/valkey
  tag: "9.2.1@sha256:169567d6288e5f08aa141847c0c3e0864a32e727682ca6f052a20567c7103ef8"
  pullPolicy: IfNotPresent

persistence:
  enabled: true
  # 5 ГиБ вместо 1 ГиБ: при включённом AOF перезапись держит на диске старый
  # файл и новый, и набор 400 МБ упирался в 1 ГиБ (MISCONF ... unable to
  # persist to disk). Тот же размер у остальных вариантов — сравнение на
  # одинаковой конфигурации.
  size: 5Gi
  storageClass: yc-network-ssd

replica:
  enabled: true
  replicas: 3

# Ресурсы подов данных. Чарт читает только корневой resources;
# вложенный replica.resources он игнорирует, и поды остаются BestEffort.
resources:
  requests:
    cpu: 100m
    memory: 256Mi
  limits:
    cpu: "2"
    memory: 2Gi

# AOF у всех вариантов: сравнение по одинаковой durability. everysec даёт
# потерю не больше секунды при отказе диска или всех копий; без AOF граница —
# последний RDB-снимок.
extraConfig: |-
  appendonly yes
  appendfsync everysec

sentinel:
  enabled: true
  replicas: 3
  quorum: 2
  # Sentinel всегда требует собственный пароль, даже при выключенном auth.
  password: "lab-sentinel-change-me"
  downAfterMilliseconds: 5000
  failoverTimeout: 60000
  parallelSyncs: 1

  resources:
    requests:
      cpu: 50m
      memory: 64Mi
    limits:
      cpu: 200m
      memory: 128Mi

  # Жёстко разносим Sentinel по зонам и узлам — по одному в каждой зоне.
  # Цена: если зона недоступна, третий Sentinel остаётся Pending и кворум
  # держится на 2 из 3, а не восстанавливается переездом в живую зону. Это
  # осознанный выбор в пользу гарантии, что два Sentinel не окажутся в одной
  # зоне. Нужен самовосстановившийся кворум 3 из 3 — верните здесь
  # ScheduleAnyway, оставив жёсткие ограничения у подов данных.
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

# Жёстко разносим поды данных по зонам и узлам: три пода в трёх зонах дают
# раскладку 1/1/1, то есть мастер и обе реплики в разных зонах, даже если
# роли поменяются после failover. ScheduleAnyway при нехватке памяти сажает два
# пода в одну зону и обесценивает кворум 2 из 3.
# Цена — под с зональным PVC, которому не хватило места, остаётся Pending.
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

# В чарте PDB выключен по умолчанию. Включаем, чтобы drain узла вёл себя
# так же, как в Redis-чартах, и замеры были сопоставимы.
podDisruptionBudget:
  enabled: true
  maxUnavailable: 1

metrics:
  # redis_exporter в каждом поде: лаг репликации, статус AOF, evictions и
  # отказанные соединения. Prometheus в стенд не входит, метрики снимаются
  # через port-forward или e2e.
  enabled: true
  exporter:
    image:
      registry: ghcr.io
      repository: oliver006/redis_exporter
      tag: "v1.99.0@sha256:2c0cdc2452096b5af460d870e72fa6ee2ebb971780f443a616885685d2c0ebad"
      pullPolicy: IfNotPresent

# HAProxy умеет ходить в мастер через Sentinel. Включите, если нужен единый
# стабильный адрес для записи вместо клиентского Sentinel-дискавери.
haproxy:
  enabled: false
```

### Оператор Valkey (valkey-io)

Репозиторий оператора: <https://github.com/valkey-io/valkey-operator>.

```bash
helm repo add valkey https://valkey.io/valkey-helm
helm repo update
helm install valkey-operator valkey/valkey-operator \
  --version 0.10.1 -n valkey-operator --create-namespace \
  -f helm/valkey-operator/values.yaml

kubectl apply -f operators/valkey/valkey-cluster.yaml
```

Полный текст `helm/valkey-operator/values.yaml`:

```yaml
# Официальный Valkey Operator (valkey-io). Версия 0.10.1 (оператор v0.10.0), CRD v1alpha1.
#
# Установка:
#   helm repo add valkey https://valkey.io/valkey-helm
#   helm repo update
#   helm install valkey-operator valkey/valkey-operator \
#     --version 0.10.1 -n valkey-operator --create-namespace \
#     -f helm/valkey-operator/values.yaml
#
# Оператор умеет только кластерный режим (шарды + реплики), standalone и
# Sentinel не поддерживаются. API молодой, для production не заявлен.

image:
  registry: ghcr.io
  repository: valkey-io/valkey-operator
  pullPolicy: IfNotPresent

replicaCount: 1

manager:
  leaderElection:
    enabled: true

  # Следим за всеми namespace, чтобы CR можно было класть в valkey-lab.
  watchNamespaces: []

  # Образы по умолчанию для ValkeyCluster без spec.image.
  defaultImages:
    valkey: docker.io/valkey/valkey:9.2.1
    exporter: docker.io/oliver006/redis_exporter:v1.99.0@sha256:2c0cdc2452096b5af460d870e72fa6ee2ebb971780f443a616885685d2c0ebad

resources:
  requests:
    cpu: 50m
    memory: 128Mi
  limits:
    cpu: 300m
    memory: 256Mi
```

Полный текст `operators/valkey/valkey-cluster.yaml`:

```yaml
# Valkey Cluster под управлением официального valkey-operator.
#
#   kubectl create namespace redis-valkey-lab
#   kubectl apply -f operators/valkey/valkey-cluster.yaml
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
  image: docker.io/valkey/valkey:9.2.1

  persistence:
    # 5 ГиБ, как у Helm-вариантов: под 400 МБ данных с AOF и одинаковые
    # условия сравнения.
    size: 5Gi
    # Класс задаём явно: StorageClass по умолчанию в кластере — yc-network-hdd.
    storageClassName: yc-network-ssd
    reclaimPolicy: Delete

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

  # Раскладка по зонам и узлам. Нужны две гарантии сразу: мастер и реплика
  # одного шарда в разных зонах и мастера разных шардов в разных зонах.
  # spread.shard даёт только первую, spread.primaries — только вторую, а
  # совместить их нельзя: CEL разрешает не больше одного spread на ось
  # (shard/primaries/pods). Поэтому зоны задаются pinning: под получает
  # zones[(shardIndex + nodeIndex) % 3]. При 3 шардах и 3 зонах это
  # shard0: a/d, shard1: d/e, shard2: e/a — мастера в a/d/e, реплики в
  # соседних зонах.
  # Цена: список зон зашит и меняется только через снятие pinning; при
  # недоступной зоне её под остаётся Pending, а не переезжает.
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
          - ru-central1-e

  # redis_exporter в каждом поде: лаг репликации, статус AOF, evictions и
  # отказанные соединения. Prometheus в стенд не входит, метрики снимаются
  # через port-forward или e2e.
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

Имена подов и контейнеров, на которые опираются команды: `redis-groundhog2k-0` (`redis-server`, `redis-sentinel`), `redis-cloudpirates-0` (`redis`, `sentinel`), `valkey-official-0` (`valkey`). У valkey-operator каждый узел получает свой StatefulSet `valkey-<имя>-<шард>-<номер>`, поэтому имя пода смотрите в `status.podName`.

У подов valkey-operator контейнер называется `server`, а в окружение оператор кладёт `VALKEYCLI_AUTH`/`PRIMARY_AUTH`. Из-за этого каждый вызов `valkey-cli` печатает `AUTH failed: ERR AUTH <password> called without any password configured`, хотя команда выполняется и ответ приходит. Это шум, а не отказ.

У [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) мастер-группа Sentinel называется `redisha`, у [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) и [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — `mymaster`. Это важно для клиентского дискавери.

Сравнивайте одинаковые команды на одинаковых данных: `SET/GET`, `HSET`, `XADD`, TTL, ACL, `INFO memory`, `INFO commandstats`, поведение `SCAN` и кластерных слотов.

### Отказоустойчивость

Сценарии выполняет человек: удаление подов и узлов — это изменение кластера, а не read-only операция.

Часть проверок уже автоматизирована: `e2e/` рендерит все четыре варианта и
проверяет их по схемам Kubernetes и CRD без стенда (`pr`-режим), а с маркером
`cluster` ставит варианты и замеряет отказ мастера под нагрузкой с RTO и RPO.
Как запускать — в [e2e/README.md](e2e/README.md), устройство набора — в
[e2e/DESIGN.md](e2e/DESIGN.md).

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

3. **Отказ узла.** Удалить один узел группы через `yc managed-kubernetes node-group delete-node` или остановить его в консоли, затем проверить, что поды вернулись, а кворум Sentinel (2 из 3) сохранился. При `node_count = 3` в каждой зоне по одному узлу, поэтому отказ узла совпадает с отказом зоны.

4. **Отказ зоны.** Остановить узел одной из зон (например, `ru-central1-a`) и убедиться, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints`: в values стоит `whenUnsatisfiable: DoNotSchedule` по `topology.kubernetes.io/zone` и по `kubernetes.io/hostname`, у `valkey-operator` — `scheduling.zone.pinning.zones` и `node.spread.shard.mode: Required`. У Helm-вариантов это даёт 1/1/1: под, которому не хватило места, остаётся `Pending`, а не садится рядом с парой. У `valkey-operator` pinning раздаёт зоны по кругу `zones[(shard + node) % 3]`: при трёх шардах мастера оказываются в разных зонах, а реплика каждого шарда — в соседней. Результат отказа зоны на жёстких ограничениях — в разделе «Отказ зоны на жёстком spread».

5. **Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. Бюджет `maxUnavailable: 1` задан у всех четырёх вариантов: в чартах [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он включается в values (по умолчанию его там нет), [официальный чарт Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) тоже требует явного включения, а [valkey-operator](https://github.com/valkey-io/valkey-operator) создаёт PDB сам в режиме `Cluster`.

### Отказ зоны на жёстком spread

Все четыре варианта поставлены по командам из README, без ручных правок.

**Раскладка и память.** 18 подов разложились 6/6/6 по зонам, все `Running`, рестартов при установке нет. По узлам — 2,1–2,4 ГиБ занятой памяти, `MemoryPressure` нет: 16 ГБ хватает на все четыре варианта сразу.

**Функциональность.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают на всех четырёх вариантах, реплики читают запись мастера (`role:slave`, `master_link_status:up`), `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, у valkey-operator `cluster_state:ok` и 16384 слота, `kubectl drain --dry-run=server` проходит по всем трём узлам, PDB — у всех объектов с `maxUnavailable: 1`.

**Отказ зоны `rc1e`.** Узел остановлен в 11:15:41, `NotReady` — в 11:17:03, instance group пересоздала ВМ, `Ready` — в 11:21:46, все поды `Running` — в 11:22:47. Итого около семи минут от остановки до полного восстановления.

| Вариант | Что было в `rc1e` | Итог |
|---|---|---|
| `redis-groundhog2k` | реплика и её Sentinel | мастер в `rc1a` не менялся, кворум 2 из 3, после возврата 3 из 3 |
| `redis-cloudpirates` | мастер `redis-cloudpirates-2` и его Sentinel | failover на `redis-cloudpirates-0` за ~1 с (preStop-хук); кворум Sentinel просел до 1 из 3 на полторы минуты из-за DNS, затем 3 из 3 |
| `valkey-official` | мастер и Sentinel-0 | failover на `valkey-official-2` за ~1 с (`sentinel-prestop.sh`); команды к Sentinel висели около двух минут из-за DNS, после возврата узла кворум 3 из 3, вернувшийся под догнал как реплика |
| `valkey-operator` | мастер шарда 2 | реплика в `rc1a` подхватила шард: `slots_fail:0`, CR `Ready` |

**DNS как причина, а не кворум.** Под CoreDNS в отказавшей зоне (`10.112.0.60`) оставался в Endpoints сервиса `kube-dns` ещё около двух минут после пропажи узла. Sentinel у CloudPirates и официального Valkey анонсирует себя и мастер по FQDN, разрешение имени шло на мёртвый адрес, и каждый вызов `getaddrinfo` блокировал поток Sentinel примерно на 20 с. Отсюда `NOQUORUM` 1 из 3 у CloudPirates и неотвечающие команды у официального Valkey. У groundhog2k адреса заданы IP, его это не затронуло. Практический вывод: для Sentinel-вариантов с FQDN смотрите не только на кворум, но и на DNS — при отказе зоны окно недоступности Sentinel длится, пока Kubernetes не уберёт мёртвый endpoint.

### Полный прогон e2e

Полный прогон набора на стенде из трёх узлов 4 vCPU / 32 ГБ (зоны A/D/E,
Kubernetes 1.35) — `20261204T050248Z-bdfc03`: четыре установки, четыре отказа
мастера под нагрузкой и проверка потери записей, 12 из 12. Отчёт —
`e2e/artifacts/20261204T050248Z-bdfc03/` (каталог в `.gitignore`, в репозиторий
отчёты не попадают).

Подтверждение записи в e2e идёт через `WAIT N`, где N — число реплик варианта
(2 у Sentinel-схем, 1 у кластерной схемы). Поэтому `t_first_write` в таблице — это
время до первой подтверждённой записи после обрыва соединения, и оно больше
ручных замеров, где запись подтверждалась одним клиентом: writer ждёт, пока
запись примет каждая реплика.

| Вариант | Установка | Новый мастер | Первая подтверждённая запись | Потеря подтверждённых |
|---|---|---|---|---|
| `redis-cloudpirates` | pass | 3,1 с | 27,8 с | 0 |
| `redis-groundhog2k` | pass | 3,9 с | 18,2 с | 0 |
| `valkey-official` | pass | 3,0 с | 10,8 с | 0 |
| `valkey-operator` | pass | 7,9 с | 22,8 с | 0 |

В прогоне те же версии, что и в разделе «Актуальность версий»: Redis 8.12.0,
Valkey 9.2.1, чарты groundhog2k 2.5.2, CloudPirates 0.42.1, официальный Valkey
1.1.0, оператор 0.10.1. Подтверждённых записей не потерял ни один вариант.

### Пропускная способность и задержка

Замер `test_performance`, цифры ниже — из прогонов
`20261204T120119Z-3875e3` (CloudPirates и оператор) и `20261204T150511Z-f79c61`
(groundhog2k и официальный Valkey) на стенде из трёх узлов по 4 vCPU / 32 ГБ,
все 24 профиля без повторов. В репозитории стенд по умолчанию меньше — 2 vCPU /
16 ГБ на узел, — поэтому цифры описывают увеличенную конфигурацию, а не
минимальную.
Клиент — `redis-benchmark` с закреплённым образом Redis 8.12.0, один и тот же
для Redis и Valkey: иначе сравнивались бы не движки, а версии протокола.
Клиентские поды стоят на всех трёх узлах, а каждый мастер меряется из соседней
зоны — замер с того же узла идёт через loopback и даёт на порядок больше, так
что таблица описывала бы раскладку подов. SET и GET — отдельные вызовы; кластер
меряется по каждому шарду литеральным хеш-тегом, поэтому GET читает записанное,
а не промахивается мимо слота.

| Профиль | Вариант | SET, тыс/с | GET, тыс/с | GET p99, мс |
|---|---|---|---|---|
| `pipeline-64b` (64 Б) | `redis-cloudpirates` | 93,96 | 570,6 | 12,1 |
| `pipeline-64b` (64 Б) | `redis-groundhog2k` | 88,79 | 614,6 | 12,1 |
| `pipeline-64b` (64 Б) | `valkey-official` | 88,78 | 532,6 | 12,5 |
| `pipeline-64b` (64 Б) | `valkey-operator` | 245,55 | 1112,2 | 20,3 |
| `pipeline-1kb` (1 КиБ) | `redis-cloudpirates` | 4,70 | 190,2 | 22,3 |
| `pipeline-1kb` (1 КиБ) | `redis-groundhog2k` | 4,31 | 199,6 | 28,6 |
| `pipeline-1kb` (1 КиБ) | `valkey-official` | 4,04 | 190,0 | 29,8 |
| `pipeline-1kb` (1 КиБ) | `valkey-operator` | 11,87 | 527,6 | 39,4 |
| `mixed-1kb` (1 КиБ) | `redis-cloudpirates` | 4,65 | 142,7 | 11,1 |
| `mixed-1kb` (1 КиБ) | `redis-groundhog2k` | 4,16 | 142,8 | 10,4 |
| `mixed-1kb` (1 КиБ) | `valkey-official` | 4,28 | 142,7 | 11,7 |
| `mixed-1kb` (1 КиБ) | `valkey-operator` | 11,93 | 408,9 | 12,6 |
| `payload-20kb` (20 КиБ) | `redis-cloudpirates` | 0,18 | 5,4 | 7,6 |
| `payload-20kb` (20 КиБ) | `redis-groundhog2k` | 0,17 | 5,1 | 8,0 |
| `payload-20kb` (20 КиБ) | `valkey-official` | 0,17 | 5,1 | 7,9 |
| `payload-20kb` (20 КиБ) | `valkey-operator` | 0,47 | 14,7 | 8,6 |
| `payload-100kb` (100 КиБ) | `redis-cloudpirates` | 0,14 | 1,1 | 7,7 |
| `payload-100kb` (100 КиБ) | `redis-groundhog2k` | 0,14 | 1,1 | 7,9 |
| `payload-100kb` (100 КиБ) | `valkey-official` | 0,14 | 1,1 | 8,5 |
| `payload-100kb` (100 КиБ) | `valkey-operator` | 0,38 | 3,1 | 8,9 |
| `latency-1kb` (1 КиБ) | `redis-cloudpirates` | 0,20 | 0,2 | 5,7 |
| `latency-1kb` (1 КиБ) | `redis-groundhog2k` | 0,19 | 0,2 | 6,1 |
| `latency-1kb` (1 КиБ) | `valkey-official` | 0,19 | 0,2 | 6,0 |
| `latency-1kb` (1 КиБ) | `valkey-operator` | 0,54 | 0,6 | 6,6 |

Что видно:

- Sentinel-варианты близки. На 64 Б это 88,8–94,0 тыс. SET и 532,6–614,6 тыс.
  GET в секунду, на 1 КиБ с пайплайном 32 — 4,04–4,70 тыс. SET и
  190,0–199,6 тыс. GET, на 1 КиБ с пайплайном 16 — 4,16–4,65 тыс. и
  142,7–142,8 тыс. Разброс между тремя вариантами доходит до 20 %, и это
  разброс одного замера на общих узлах, а не свойство движка: в соседнем
  прогоне первым оказывался другой вариант.
- Кластер складывает три шарда: 245,6 тыс. SET и 1,11 млн GET на 64 Б. На шард
  выходит 81,9 тыс. SET и 370,7 тыс. GET — по записи почти столько же, сколько
  даёт один мастер Sentinel; выигрыш линейный по числу мастеров, а не более
  быстрый движок.
- Запись крупного значения упирается в диск стенда. Профиль 20 КиБ даёт
  0,17–0,18 тыс. SET в секунду, то есть 3,5–3,7 МБ/с AOF, а 100 КиБ —
  0,14 тыс. SET, то есть 13,9 МБ/с: это уже почти паспортные 15,8 МБ/с у
  network-ssd, измеренные `dd oflag=direct`. Поэтому профили 20 и 100 КиБ
  сравнивают варианты между собой, но показывают потолок диска стенда, а не
  движка. Чтение того же набора идёт быстрее записи в 29–31 раз на 20 КиБ и в
  8,1–8,4 раза на 100 КиБ — на крупном значении в секунду упирается уже не
  число команд, а байты.
- Клиентский p99 под пайплайном (10,4–39,4 мс) — это RTT между зонами плюс
  очередь из нескольких сотен команд; на 1 КиБ очередь длиннее, поэтому p99
  выше. Серверный p99 при этом остаётся единицами микросекунд.

| Вариант | Клиент p50, мс | Клиент p99, мс | SET, сервер p50 | SET, сервер p99 | GET, сервер p50 | GET, сервер p99 |
|---|---|---|---|---|---|---|
| `redis-cloudpirates` | 4,84 | 5,74 | 5,0 | 14,0 | 3,0 | 7,0 |
| `redis-groundhog2k` | 5,14 | 6,18 | 5,0 | 11,0 | 3,0 | 8,0 |
| `valkey-official` | 5,18 | 6,16 | 7,0 | 15,0 | 4,0 | 8,0 |
| `valkey-operator` | 5,82 | 6,88 | 7,0 | 16,1 | 4,0 | 8,0 |

Без пайплайна клиент упирается в сеть: p50 4,8–5,8 мс у всех вариантов — это
RTT между зонами, а не обработка команды. Разницу движков показывает серверная
задержка из `INFO latencystats`: p50 5–7 мкс на SET и 3–4 мкс на GET, p99 —
11–16 и 7–8 мкс. На этом стенде разброс в единицы микросекунд меньше вклада
сети, поэтому по одному прогону нельзя утверждать, что один движок быстрее
другого.

Память после профиля 20 КиБ — 237–246 МБ на мастер у Sentinel-вариантов; у
кластера это 743 МБ суммарно по трём мастерам, то есть около 248 МБ на шард.
Вытеснений нет ни у кого. Методика, профили и переменные окружения — в
`e2e/README.md`, раздел «performance-режим».

### Актуальность версий

Фиксируйте в таблице: версию сервера из `INFO server`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что изменилось |
|---|---|---|---|
| [Redis](https://github.com/redis/redis) | 8.12.0 | 8.12.0 | релиз 2026-11-22; образ задан явно в обоих Redis-чартах |
| [Valkey](https://github.com/valkey-io/valkey) | 9.2.1 | 9.2.1 | релиз 2026-11-26; поднят в официальном чарте и в операторе |
| [`groundhog2k/redis`](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) | 2.5.2 | 2.5.2 | appVersion чарта 8.12.0, образ закреплён тегом и digest |
| [CloudPirates `redis`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) | 0.42.1 | 0.42.1 | appVersion чарта 8.10.3, образ переопределён на 8.12.0 тегом и digest |
| [`valkey/valkey`](https://github.com/valkey-io/valkey-helm/tree/main/valkey) | 1.1.0 | 1.1.0 | appVersion 9.2.1, образ закреплён тегом и digest |
| [`valkey-operator`](https://github.com/valkey-io/valkey-operator) | 0.10.1 / оператор v0.10.0 | 0.10.1 / v0.10.0 | `defaultImages.valkey` поднят до 9.2.1 |
| [`redis_exporter`](https://github.com/oliver006/redis_exporter) | v1.99.0 | v1.99.0 | образ закреплён тегом и digest у всех четырёх вариантов |

Стенд обновлён до Redis 8.12.0 и Valkey 9.2.1: образы закреплены явно в values; у CloudPirates и оператора версия по умолчанию старше апстрима, у groundhog2k 2.5.2 и официального Valkey 1.1.0 appVersion уже совпадает с апстримом. `redis_exporter` у всех четырёх вариантов поднят до v1.99.0 и закреплён digest. После обновления сняты версии из `INFO server`, проверены все функциональные сценарии, failover мастера и отказ зоны (раздел «Отказ зоны на жёстком spread»).

Отдельно про скорость вендоров: официальный Valkey выпустил 9.2.1 через четыре дня после 9.2.0, и официальный чарт 1.1.0 уже несёт эту версию; оператор по умолчанию всё ещё отдаёт 9.0.0 — в стенде `defaultImages.valkey` поднят вручную. Чарт [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) по умолчанию всё ещё отдаёт 8.10.3 при апстриме 8.12.0 — в стенде образ поднят вручную; [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) 2.5.2 уже несёт appVersion 8.12.0. Быстрее всех обновляется сам [Redis](https://github.com/redis/redis) — но в Kubernetes его некому раздавать: официального чарта нет.

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы Redis и Valkey из ArtifactHub и GitHub, которые ставятся на обычный Kubernetes. Отбор механический: вне охвата — Bitnami и форки на его образах, репозиторий в архиве и проекты без коммитов 12 месяцев. Блокером считаются только два случая: нельзя получить нужный образ (зашит `latest` или образ не опубликован) и нельзя установить (несовместимость с Kubernetes 1.35 или коммерческая лицензия). Отдельно из стенда выведен один оператор с неисправленным дефектом — он описан ниже.

Не подходят для обычного кластера [opensuse-valkey](https://build.opensuse.org/package/show/openSUSE:Factory/valkey-image) и [canonical/redis-k8s-operator](https://github.com/canonical/redis-k8s-operator): у первого запись на ArtifactHub ведёт на OBS-пакет образа, второй — Juju-чарм, поэтому `helm install` и `kubectl apply` для них не работают. Иначе обстоит дело с [OT-CONTAINER-KIT/redis-operator](https://github.com/OT-CONTAINER-KIT/redis-operator) 0.27.0: он выведен из стенда из-за не исправленного upstream дефекта ([issue #1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978)) — том под `/node-conf` по умолчанию не монтируется, после пересоздания пода узел стартует одиночным мастером, шард остаётся с `cluster_slots_fail`, а CR продолжает показывать 3/3. Обход `storage.nodeConfVolume: true` работает, но это флаг в CR, а не исправление: 0.27.0 (2026-10-09) — последний релиз, issue открыта (проверено 2026-12-05).

Ошибка в чарте проект не исключает: если автор принимает исправление, вариант попадает в стенд. Такого исправления сейчас ждут три варианта. У [start-codex/valkey-helm-chart](https://github.com/start-codex/valkey-helm-chart/blob/main/values.yaml) зашит `tag: "latest"` для образа Chainguard — нужен пин по digest или переход на `valkey/valkey` с тегом. В [SAP/redis-operator](https://github.com/SAP/redis-operator/blob/main/pkg/operator/data/charts/redis/values.yaml) и [SAP/valkey-operator](https://github.com/SAP/valkey-operator/blob/main/pkg/operator/data/charts/valkey/values.yaml) встроенные чарты несут `bitnami/redis:7.2.5` и `bitnami/valkey:8.1.2` — нужна возможность переопределить образ в CR, иначе правило «без Bitnami» не выполнить.

Остальные дефекты — отсутствие PDB, standalone вместо репликации, отсутствие Sentinel — к исключению не приводят. Такие варианты тестируются как есть: их поведение при `drain` и отказе и есть результат сравнения, а не причина вычеркнуть проект.

Граница проходит по коммитам, а не по релизам. [hyperspike/valkey-operator](https://github.com/hyperspike/valkey-operator) не выпускал релиз с 2025-10-12, но коммиты свежие (2026-04-16) — он в охвате. [magefleet/helm-chart-redis](https://github.com/magefleet/helm-chart-redis) с последним коммитом 2025-11-09 — уже нет. [alauda/redis-operator](https://github.com/alauda/redis-operator) релизов не публикует вообще, но коммиты свежие, поэтому он в охвате и ставится из репозитория.

Из 32 вариантов отбора (20 чартов и 12 операторов) 28 тестируются сразу, 3 ждут исправления, 1 выведен из-за дефекта оператора. В репозитории пока собраны четыре варианта: остальные добавляются по мере подготовки манифестов, по одному-два за прогон.

## Удаление

```bash
helm uninstall redis-groundhog2k redis-cloudpirates valkey-official -n redis-valkey-lab 2>/dev/null
helm uninstall valkey-operator -n valkey-operator 2>/dev/null
kubectl delete namespace redis-valkey-lab

cd terraform
terraform destroy
```

PVC, созданные из `volumeClaimTemplates`, переживают и удаление StatefulSet, и `helm uninstall`: при пустом `persistentVolumeClaimRetentionPolicy` Kubernetes оставляет их (по умолчанию `Retain`). Так ведут себя все три Helm-варианта: у CloudPirates 0.42.1 ключа `persistence.keepPvc` нет вообще, а `storage.keepPvc` у groundhog2k действует только в non-HA режиме. Поэтому после `helm uninstall` остаются PVC и диски CSI; удаляет их `kubectl delete namespace redis-valkey-lab` или явный `kubectl delete pvc -n redis-valkey-lab --all`. Проверьте `kubectl get pv` и `yc compute disk list` перед `terraform destroy`, иначе сеть и кластер не удалятся из-за оставшихся дисков.

Yandex Cloud вместе с сетью создаёт группу безопасности по умолчанию (`default-sg-<network_id>`, флаг `default_for_network: true`) с открытым в обе стороны доступом. В state её нет, но отдельно удалять её не нужно: API отказывает в ручном удалении («Can't delete default security group ... manually»), а `terraform destroy` удаляет сеть вместе с этой группой. После destroy проверяйте только диски: `yc compute disk list`.

## Источники

- Поддерживаемые версии Kubernetes в Yandex Cloud: <https://yandex.cloud/ru/docs/managed-kubernetes/concepts/k8s-supported-versions>
- Сетевые политики и Cilium в Managed Service for Kubernetes: <https://yandex.cloud/ru/docs/managed-kubernetes/concepts/network-policy>
- Настройка Cilium и Hubble UI: <https://yandex.cloud/ru/docs/managed-kubernetes/operations/cilium>
- Рекомендации по группам безопасности кластера: <https://yandex.cloud/ru/docs/managed-kubernetes/operations/connect/security-groups>
- Создание кластера и сервисных аккаунтов: <https://yandex.cloud/ru/docs/managed-kubernetes/operations/kubernetes-cluster/kubernetes-cluster-create>
- Релизы Redis: <https://github.com/redis/redis/releases>
- Релизы Valkey: <https://github.com/valkey-io/valkey/releases>
- Чарт groundhog2k: <https://github.com/groundhog2k/helm-charts>
- Чарт CloudPirates: <https://github.com/CloudPirates-io/helm-charts>
- Официальные чарты Valkey: <https://github.com/valkey-io/valkey-helm>
- Valkey Operator: <https://github.com/valkey-io/valkey-operator>
- Официальный образ Redis: <https://hub.docker.com/_/redis>
