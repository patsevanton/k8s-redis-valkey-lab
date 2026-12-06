# k8s-redis-valkey-lab

В этой статье тестируются решения для запуска [Redis](https://github.com/redis/redis) и [Valkey](https://github.com/valkey-io/valkey) в Kubernetes на отказоустойчивость. Terraform поднимает управляемый кластер в Yandex Cloud, а четыре варианта разворачиваются Helm-чартами и оператором одновременно на одних и тех же трёх узлах, и дальше каждый проходит одинаковые проверки: отказ мастера, узла и зоны, плановое обслуживание.

Рассматриваются три Helm-чарта — community-чарты [groundhog2k/redis 2.5.2](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates/redis 0.42.1](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) плюс официальный [valkey/valkey 1.1.0](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — и [оператор valkey-io](https://github.com/valkey-io/valkey-operator) для Valkey в кластерном режиме. Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версий, потреблению ресурсов, пропускной способности и задержкам, ограничениям при эксплуатации.

Дальше в статье — команды установки и проверок, ожидаемое поведение при отказах и результаты живого прогона: версии серверов, время переключения мастера, память подов. Замеры можно воспроизвести на своей инфраструктуре или расширить новыми сценариями.

Инфраструктура: зональный мастер Kubernetes 1.35 в `ru-central1-d`, три прерываемых узла 2 vCPU / 16 ГБ по одному в `ru-central1-d`, `ru-central1-a` и `ru-central1-e` без публичных IP, сеть `10.10.0.0/16` с NAT-шлюзом для исходящего трафика, Cilium в туннельном режиме VxLAN (он же CNI кластера). Снаружи доступны API мастера и балансировщик Traefik, через который открыта Grafana (раздел «Мониторинг»).

## Что разворачивается

Четыре варианта делятся на два семейства. В первом (три Helm-чарта) данные реплицируются, а мастера выбирает Sentinel: у [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он запущен сайдкаром в поде с данными, у [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — отдельными подами. Во втором ([оператор Valkey](https://github.com/valkey-io/valkey-operator)) Sentinel нет вообще: это кластерный режим, где три шарда разложены по узлам, а отказоустойчивость даёт реплика внутри шарда. Поэтому «3 шарда × 1 реплика, 6 подов» у оператора означает 3 мастера и 3 реплики, а не шесть экземпляров Sentinel.

| Вариант | Режим | Поды с данными | Поды Sentinel | Всего подов | Версия |
|---|---|---|---|---|---|
| [`redis-groundhog2k`](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) (Helm, community-чарт) | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3 | Redis 8.12.0 |
| [`redis-cloudpirates`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) (Helm, community-чарт) | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3 | Redis 8.12.0 |
| [`valkey-official`](https://github.com/valkey-io/valkey-helm/tree/main/valkey) (Helm, valkey-io) | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 3 отдельных пода | 6 | Valkey 9.2.1 |
| [`valkey-operator`](https://github.com/valkey-io/valkey-operator) (оператор valkey-io) | Valkey Cluster | 6 (3 шарда × 1 реплика) | нет | 6 | Valkey 9.2.1 |

Всего подов — это поды с данными и Sentinel. Поды контроллеров в подсчёт не входят: `valkey-operator` добавляет один под в свой namespace. Все четыре варианта вместе — 18 таких подов плюс контроллер. При отказе зоны под с зональным PVC другой узел не подхватывает: диск создан в зоне пода и получил node affinity, поэтому замена висит `Pending`, пока узел не вернётся. На 16 ГБ все четыре варианта работают одновременно и держат нагрузку этого стенда — `redis-benchmark` на 10 000 ключей по 20 КБ, около 200 МБ данных на вариант; память, CPU и дисковый ввод-вывод при этом делят между собой все четыре стенда. Мониторинг из раздела «Мониторинг» добавляет к этому около 1 vCPU и 2,2 ГиБ в requests и 34 ГиБ дисков.

Во всех четырёх вариантах по умолчанию включены AOF (`appendonly yes`, `appendfsync everysec`) и `redis_exporter` в каждом поде с данными. AOF нужен, чтобы сравнение Redis и Valkey шло на одинаковой durability: при отказе диска или всех копий теряется не больше секунды записей, а не всё с последнего RDB-снимка. Экспортер отдаёт лаг репликации, состояние AOF и evictions; метрики со всех подов забирает VMAgent из стека VictoriaMetrics и хранит в VMCluster, а смотреть их можно в Grafana — установка и скрейпы в разделе «Мониторинг».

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

Для каждого варианта приведён полный текст values: те же файлы лежат в `helm/` и `operators/`.

### Helm: Redis, чарт groundhog2k

Репозиторий чарта: <https://github.com/groundhog2k/helm-charts/tree/master/charts/redis>. Версия чарта — 2.5.2.

Полный текст `helm/redis-groundhog2k/values.yaml`:

```yaml
# Redis 8.12.0 через community-чарт groundhog2k: репликация + Sentinel-сайдкар.
#
# appVersion чарта — 8.12.0; тег задан явно, чтобы фиксировать образ.
# Плавающих latest здесь нет.

image:
  tag: "8.12.0@sha256:56a1737794e36c3ebe8a4544a8ab421af3ab1a6488fb2238aec228c404933fed"

# HA-режим: Sentinel запускается сайдкаром в каждом поде, masterGroupName
# должны использовать клиенты для поиска мастера.
haMode:
  enabled: true
  replicas: 3
  quorum: 2
  downAfterMilliseconds: 5000
  failoverTimeout: 60000

storage:
  # 40 ГиБ — два блока размещения network-ssd. Производительность диска в
  # Yandex Cloud считается блоками по 32 ГиБ: один блок даёт 1000 IOPS и
  # 15 МБ/с на запись, два — вдвое больше. На 10 ГиБ (один блок) запись
  # упиралась в 15,8 МБ/с, и AOF переставал успевать за нагрузкой; на 40 ГиБ
  # `dd oflag=direct` даёт 30,9 МБ/с.
  requestedSize: 40Gi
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
# Метрики забирает VMAgent из стека VictoriaMetrics: скрейпы по подам описаны
# в monitoring/redis-scrapes.yaml (раздел «Мониторинг» в README).
metrics:
  enabled: true
  exporter:
    image:
      tag: "v1.99.0@sha256:2c0cdc2452096b5af460d870e72fa6ee2ebb971780f443a616885685d2c0ebad"
  # ServiceMonitor чарта не включаем: скрейп идёт через VMPodScrape и
  # работает одинаково у всех четырёх вариантов, а ServiceMonitor дал бы
  # дубли тех же метрик.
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

Полный текст `helm/redis-cloudpirates/values.yaml`:

```yaml
# Redis 8.12.0 через community-чарт CloudPirates: репликация + Sentinel-сайдкар.
#
# Чарт 0.42.1 несёт appVersion 8.10.3, но образ задан явно: 8.12.0 с digest.
# Тег без digest может переехать, поэтому фиксируем оба.

architecture: replication
replicaCount: 3

image:
  tag: "8.12.0@sha256:56a1737794e36c3ebe8a4544a8ab421af3ab1a6488fb2238aec228c404933fed"
  pullPolicy: IfNotPresent

auth:
  enabled: false

sentinel:
  enabled: true
  image:
    tag: "8.12.0@sha256:56a1737794e36c3ebe8a4544a8ab421af3ab1a6488fb2238aec228c404933fed"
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
  # 40 ГиБ — два блока размещения network-ssd. Производительность диска в
  # Yandex Cloud считается блоками по 32 ГиБ: один блок даёт 1000 IOPS и
  # 15 МБ/с на запись, два — вдвое больше. На 10 ГиБ (один блок) запись
  # упиралась в 15,8 МБ/с, и AOF переставал успевать за нагрузкой; на 40 ГиБ
  # `dd oflag=direct` даёт 30,9 МБ/с.
  size: 40Gi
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
# Метрики забирает VMAgent из стека VictoriaMetrics: скрейпы по подам описаны
# в monitoring/redis-scrapes.yaml (раздел «Мониторинг» в README).
metrics:
  enabled: true
  image:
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

Репозиторий чарта: <https://github.com/valkey-io/valkey-helm/tree/main/valkey>. Версия чарта — 1.1.0.

Полный текст `helm/valkey-official/values.yaml`:

```yaml
# Официальный Valkey Helm-чарт (valkey-io): репликация + Sentinel + HAProxy.
#
# Отличия от Redis-чартов: Valkey и Sentinel — отдельные StatefulSet, поэтому
# подов больше. PersistentVolume создаётся на каждый под Valkey.

image:
  tag: "9.2.1@sha256:169567d6288e5f08aa141847c0c3e0864a32e727682ca6f052a20567c7103ef8"

persistence:
  enabled: true
  # 40 ГиБ — два блока размещения network-ssd. Производительность диска в
  # Yandex Cloud считается блоками по 32 ГиБ: один блок даёт 1000 IOPS и
  # 15 МБ/с на запись, два — вдвое больше. На 10 ГиБ (один блок) запись
  # упиралась в 15,8 МБ/с, и AOF переставал успевать за нагрузкой; на 40 ГиБ
  # `dd oflag=direct` даёт 30,9 МБ/с.
  size: 40Gi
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
  # отказанные соединения. Метрики забирает VMAgent из стека VictoriaMetrics:
  # скрейпы по подам описаны в monitoring/redis-scrapes.yaml (раздел
  # «Мониторинг» в README).
  enabled: true
  exporter:
    image:
      tag: "v1.99.0@sha256:2c0cdc2452096b5af460d870e72fa6ee2ebb971780f443a616885685d2c0ebad"

# HAProxy умеет ходить в мастер через Sentinel. Включите, если нужен единый
# стабильный адрес для записи вместо клиентского Sentinel-дискавери.
haproxy:
  enabled: false
```

### Оператор Valkey (valkey-io)

Репозиторий оператора: <https://github.com/valkey-io/valkey-operator>.

```bash
kubectl apply -f operators/valkey/valkey-cluster.yaml
```

Полный текст `helm/valkey-operator/values.yaml`:

```yaml
# Официальный Valkey Operator (valkey-io). Версия 0.10.1 (оператор v0.10.0), CRD v1alpha1.
#
# Оператор умеет только кластерный режим (шарды + реплики), standalone и
# Sentinel не поддерживаются. API молодой, для production не заявлен.

replicaCount: 1

manager:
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
    # 40 ГиБ — два блока размещения network-ssd, как у Helm-вариантов.
    # Один блок (до 32 ГиБ) даёт 15 МБ/с на запись, два — 30 МБ/с.
    size: 40Gi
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
  # отказанные соединения. Метрики забирает VMAgent из стека VictoriaMetrics:
  # скрейпы по подам описаны в monitoring/redis-scrapes.yaml (раздел
  # «Мониторинг» в README).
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

`redis_exporter` включён у всех четырёх вариантов, но сам по себе метрики не сохраняет: нужен скрейпер и хранилище. В стенде эту роль выполняет [VictoriaMetrics K8s Stack](https://docs.victoriametrics.com/helm/victoria-metrics-k8s-stack/) 0.99.1: оператор VictoriaMetrics, VMCluster, VMAgent, VMAlert, Alertmanager, Grafana, kube-state-metrics и node-exporter. Хранилище — VMCluster из трёх vmstorage с `replicationFactor: 3`, а не VMSingle: диск `yc-network-ssd` зональный, и единственная копия метрик умирала бы вместе со своей зоной ровно в том сценарии, который стенд и меряет. Grafana открыта через [Traefik](https://github.com/traefik/traefik-helm-chart) 43.0.1 по адресу `grafana.<IP>.sslip.io`, где `IP` — публичный адрес балансировщика Traefik, а `sslip.io` резолвит любое имя с IP внутри в этот IP без делегирования зоны.

Стек не входит в сравнение четырёх вариантов и на их конфигурацию не влияет: он только снимает метрики. Постоянных подов добавляется двадцать: две реплики оператора, три vmstorage, три vmselect, две vminsert, VMAgent, VMAlert, Alertmanager, Grafana, kube-state-metrics, node-exporter на каждом узле (3) и две реплики Traefik. В requests это около 1 vCPU и 2,2 ГиБ, а дисков — 34 ГиБ: vmstorage по 10 ГиБ на зону, по 1 ГиБ на кэш vmselect и 1 ГиБ у Grafana. На замерах производительности фоновые скрейпы, Grafana и VMAlert дают дополнительную нагрузку — для чистых замеров стек лучше снять. CRD для Prometheus-совместимых объектов ставит отдельный чарт `prometheus-operator-crds`: оператор VictoriaMetrics по умолчанию конвертирует `ServiceMonitor`, `PodMonitor` и `PrometheusRule` из `monitoring.coreos.com` и без этих CRD пишет ошибки discovery в лог.

Traefik нужен ещё и потому, что узлы без публичных IP: `LoadBalancer` получает адрес от Yandex Cloud, а группа безопасности узлов открывает диапазон NodePort (30000–32767) с адресов `admin_cidrs`. По умолчанию там весь интернет — сузьте `admin_cidrs` до своего адреса, если Grafana не должна быть публичной. Аутентификация у Grafana — только пароль администратора, а API vmselect наружу не выводится: в нём нет аутентификации, а запрос идёт по пути с номером тенанта (`/select/0/prometheus/...`), поэтому разовые запросы делаются `port-forward`'ом.

Под мониторингом стоит `PriorityClass` `vmks-critical` (`monitoring/priority-class.yaml`): без него стек вытесняется первым при нехватке памяти на узле, и метрики пропадают именно тогда, когда их читают. Обратная сторона — при нехватке памяти вытесняются поды данных; для стенда это приемлемо, потому что замеры производительности идут со снятым стеком.

Порядок установки: сначала CRD и PriorityClass, затем Traefik, затем сам стек. Скрейпы и дашборд применяются после вариантов, но могут и раньше: VMPodScrape подхватит поды, когда они появятся.

```bash
kubectl create namespace vmks

kubectl apply -f monitoring/priority-class.yaml

helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update prometheus-community
helm upgrade --install prometheus-operator-crds prometheus-community/prometheus-operator-crds \
  --version 33.0.2 \
  -n vmks

helm upgrade --install traefik oci://ghcr.io/traefik/helm/traefik \
  --version 43.0.1 \
  -n traefik \
  --create-namespace \
  -f helm/traefik/values.yaml \
  --wait --timeout=10m

kubectl -n traefik wait --for=jsonpath='{.status.loadBalancer.ingress[0].ip}' svc/traefik --timeout=5m
IP=$(kubectl -n traefik get svc traefik -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
echo "$IP"

helm upgrade --install vmks oci://ghcr.io/victoriametrics/helm-charts/victoria-metrics-k8s-stack \
  --version 0.99.1 \
  -n vmks \
  -f helm/victoriametrics/values.yaml \
  --set-string "grafana.ingress.hosts[0]=grafana.$IP.sslip.io" \
  --wait --timeout=15m

kubectl apply -f monitoring/redis-scrapes.yaml
kubectl apply -f monitoring/grafana-dashboard.yaml
```

Проверка, что метрики доходят. `redis_up` должен вернуть по одной серии на под с данными: 3 у groundhog2k, 3 у CloudPirates, 3 у официального Valkey и 6 у оператора, всего 15. Запрос идёт в vmselect по пути с номером тенанта, поэтому нужен `port-forward` (наружу API не открыт):

```bash
kubectl -n vmks get vmpodscrape
POD=$(kubectl -n vmks get pod -l app.kubernetes.io/name=vmselect -o jsonpath='{.items[0].metadata.name}')
kubectl -n vmks port-forward "pod/$POD" 8481:8481 &
curl -s "http://127.0.0.1:8481/select/0/prometheus/api/v1/query?query=redis_up" \
  | jq -r '.data.result[] | "\(.metric.instance) \(.value[1])"'
```

Вход в Grafana. Логин — `admin`, пароль чарт генерирует в Secret:

```bash
kubectl -n vmks get secret vmks-grafana -o jsonpath='{.data.admin-password}' | base64 -d && echo
echo "http://grafana.$IP.sslip.io"
```

Дашборд `Redis / Valkey lab` появляется автоматически: ConfigMap с меткой `grafana_dashboard=1` подхватывает sidecar Grafana. Панели — доступность `redis_up`, клиентские соединения, память, команды в секунду, смещение репликации, статус AOF и RDB, вытеснения и доля попаданий в keyspace. Те же метрики можно смотреть в vmselect: `redis_up`, `redis_connected_clients`, `redis_memory_used_bytes`, `redis_commands_processed_total`, `redis_master_repl_offset`, `redis_slave_repl_offset`, `redis_aof_last_write_status`, `redis_aof_last_bgrewrite_status`, `redis_rdb_last_bgsave_status`, `redis_evicted_keys_total`, `redis_keyspace_hits_total`, `redis_keyspace_misses_total`.

Скрейпы описаны одним файлом на все четыре варианта. У чартов разные имена сервисов и портов (`exporter`, `http-metrics`, `metrics`), поэтому `VMPodScrape` смотрит на контейнерный порт 9121 по номеру и выбирает поды по тем же меткам, что и e2e: `app.kubernetes.io/instance` у Helm-вариантов и `valkey.io/cluster` у оператора. Подов Sentinel в выборке нет: exporter у них отсутствует.

Полный текст `helm/traefik/values.yaml`:

```yaml
# Traefik 43.0.1 — ingress-контроллер для Grafana.
#
# ingress-nginx не используется: проект заархивирован в марте 2026 и новых
# релизов не выпускает. Чарт и образ Traefik лежат в ghcr.io — оттуда кластер
# их забирает через NAT-шлюз, без зависимости от cr.yandex.
#
# Две реплики в разных зонах: с одной репликой отказ её зоны роняет внешний
# доступ к Grafana, пока под не переедет на живой узел.

deployment:
  replicas: 2

# Жёстко разносим реплики по зонам. На трёх узлах в трёх зонах обе реплики
# попадают в разные зоны; при отказе одной зоны вторая продолжает отвечать.
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: DoNotSchedule
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: traefik
        app.kubernetes.io/instance: traefik-traefik

# При drain узла не вытесняем обе реплики сразу.
podDisruptionBudget:
  enabled: true
  minAvailable: 1

# Публичный IP балансировщика выдаёт Yandex Cloud. Адрес эфемерный: после
# пересоздания Service он меняется. Хост Grafana строится из него
# через sslip.io (см. раздел «Мониторинг» в README).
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

Полный текст `helm/victoriametrics/values.yaml`:

```yaml
# VictoriaMetrics K8s Stack 0.99.1 — сбор метрик стенда.
#
# Стек ставит оператор VictoriaMetrics, VMCluster (хранилище), VMAgent
# (скрейпы), VMAlert и Alertmanager, Grafana, kube-state-metrics и
# node-exporter. Метрики Redis и Valkey забираются с redis_exporter, который
# уже работает сайдкаром в каждом поде с данными: скрейпы описаны в
# monitoring/redis-scrapes.yaml.
#
# Хранилище — VMCluster, а не VMSingle. Диск yc-network-ssd зональный, и
# единственная копия метрик умирает вместе со своей зоной; стенд меряет как раз
# отказ зоны, поэтому окно недоступности Sentinel нужно снимать с живого
# хранилища. VMCluster продолжает отвечать, пока жива хоть одна vmstorage:
# https://docs.victoriametrics.com/victoriametrics/cluster-victoriametrics/#cluster-availability
#
# Цена решения: диска втрое больше и запись между зонами. Апстрим советует
# single-node версию для потока ниже миллиона точек в секунду (здесь пятнадцать
# exporter-целей раз в 30 с) и не меньше десяти vmstorage для кластера; три
# vmstorage в трёх зонах — осознанный выбор в пользу живучести при отказе зоны.
# При трёх vmstorage потеря зоны не даёт записать третью копию, пока зона не
# вернётся: replicationFactor для новых точек держится только на 2*3-1 = 5
# узлах. Чтение при этом остаётся полным, потому что vmselect знает про rf=3.
#
# Требуется установленный Traefik (helm/traefik/values.yaml), PriorityClass
# vmks-critical (monitoring/priority-class.yaml) и CRD Prometheus Operator из
# prometheus-community/prometheus-operator-crds: оператор VictoriaMetrics по
# умолчанию конвертирует ServiceMonitor, PodMonitor и PrometheusRule из
# monitoring.coreos.com, и без этих CRD пишет ошибки discovery в лог. Мы
# ставим CRD заранее, как в эталонном стенде.
#
# Хост Grafana задаётся при установке из IP балансировщика Traefik:
#   IP=$(kubectl -n traefik get svc traefik -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
#   helm upgrade --install vmks ... \
#     --set-string "grafana.ingress.hosts[0]=grafana.$IP.sslip.io"
#
# Наружу открыта только Grafana. У API vmselect нет аутентификации, а сам
# запрос идёт по пути с номером тенанта (/select/0/prometheus/...), поэтому
# разовые запросы делаются port-forward'ом на под vmselect (см. README).

victoria-metrics-operator:
  # Две реплики: активна одна (leader election через Lease), вторая берёт
  # управление при отказе зоны с лидером.
  replicaCount: 2
  priorityClassName: vmks-critical
  podDisruptionBudget:
    enabled: true
    minAvailable: 1
  resources:
    requests:
      cpu: 50m
      memory: 128Mi
    limits:
      cpu: 300m
      memory: 256Mi

vmsingle:
  # Взаимоисключающе с vmcluster: чарт падает, если включены оба.
  enabled: false

vmcluster:
  enabled: true
  spec:
    # Неделя метрик: стенд живёт прогонами, месяц истории на 30 ГиБ не нужен.
    retentionPeriod: "7d"
    # Три копии каждой точки — по одной на зону. Потеря зоны оставляет две,
    # поэтому запись и чтение продолжаются.
    replicationFactor: 3
    vmstorage:
      replicaCount: 3
      priorityClassName: vmks-critical
      # Тот же флаг, что у vmselect: документация советует одинаковое значение
      # на обоих уровнях, иначе результаты запроса и данные в хранилище
      # расходятся, пока идёт слияние.
      extraArgs:
        dedup.minScrapeInterval: 1ms
      # minAvailable: 2 не даёт drain унести кворум: вытесняется одна
      # vmstorage, вторая копия данных остаётся доступной.
      podDisruptionBudget:
        minAvailable: 2
      # DoNotSchedule, как у подов с данными: три vmstorage обязаны стоять в
      # разных зонах. Цена — вытесненный под висит Pending до возврата зоны;
      # кластер при этом отвечает, пока живы две vmstorage, а replicationFactor: 3
      # держит чтение полным.
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: DoNotSchedule
          labelSelector:
            matchLabels:
              app.kubernetes.io/name: vmstorage
      storage:
        volumeClaimTemplate:
          spec:
            # Класс задаём явно: в кластере по умолчанию yc-network-hdd, а для
            # скрейпов и запросов Grafana нужен SSD, как у остальных PVC.
            storageClassName: yc-network-ssd
            accessModes:
              - ReadWriteOnce
            resources:
              requests:
                storage: 10Gi
      resources:
        requests:
          cpu: 100m
          memory: 256Mi
        limits:
          cpu: 500m
          memory: 1Gi
    vmselect:
      replicaCount: 3
      priorityClassName: vmks-critical
      podDisruptionBudget:
        minAvailable: 2
      # Жёсткий spread: по одному vmselect в зоне, чтобы отказ зоны уносил
      # треть запросов, а не две трети.
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: DoNotSchedule
          labelSelector:
            matchLabels:
              app.kubernetes.io/name: vmselect
      # Репликация хранит одинаковые точки на разных vmstorage, и без
      # дедупликации vmselect отдаёт их дважды: графики двоятся.
      # Документация по репликации предписывает именно 1ms: метки времени
      # хранятся с точностью до миллисекунды, и этого достаточно, чтобы
      # схлопнуть одинаковые точки, пришедшие с разных vmstorage. Значение
      # вроде 30s (scrape interval) нужно, только когда дубли пишет пара
      # одинаково настроенных vmagent: здесь vmagent один, а слишком широкое
      # окно склеивало бы соседние точки.
      extraArgs:
        dedup.minScrapeInterval: 1ms
      # Кэш запросов на отдельном диске: у чарта по умолчанию 2 ГиБ без класса,
      # то есть HDD. Для кэша хватает 1 ГиБ на SSD, как у остальных PVC.
      storage:
        volumeClaimTemplate:
          spec:
            storageClassName: yc-network-ssd
            accessModes:
              - ReadWriteOnce
            resources:
              requests:
                storage: 1Gi
      resources:
        requests:
          cpu: 50m
          memory: 128Mi
        limits:
          cpu: 300m
          memory: 512Mi
    vminsert:
      replicaCount: 2
      priorityClassName: vmks-critical
      podDisruptionBudget:
        minAvailable: 1
      # Жёсткий spread: две реплики в разных зонах, иначе отказ зоны уносит
      # всю запись.
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: DoNotSchedule
          labelSelector:
            matchLabels:
              app.kubernetes.io/name: vminsert
      resources:
        requests:
          cpu: 50m
          memory: 128Mi
        limits:
          cpu: 200m
          memory: 256Mi

vmagent:
  spec:
    # 30s вместо дефолтных 20s: метрики Redis меняются медленно, а лишние
    # скрейпы на трёх узлах 2 vCPU только мешают замерам производительности.
    scrapeInterval: 30s
    externalLabels:
      cluster: redis-valkey-lab
    priorityClassName: vmks-critical
    resources:
      requests:
        cpu: 50m
        memory: 128Mi
      limits:
        cpu: 300m
        memory: 512Mi

vmalert:
  spec:
    priorityClassName: vmks-critical
    resources:
      requests:
        cpu: 50m
        memory: 64Mi
      limits:
        cpu: 200m
        memory: 256Mi

alertmanager:
  spec:
    priorityClassName: vmks-critical
    resources:
      requests:
        cpu: 50m
        memory: 64Mi
      limits:
        cpu: 200m
        memory: 256Mi

grafana:
  priorityClassName: vmks-critical
  # Без PVC Grafana держит настройки и импортированные дашборды в emptyDir:
  # при переезде пода они пропадают.
  persistence:
    enabled: true
    storageClassName: yc-network-ssd
    size: 1Gi
    accessModes:
      - ReadWriteOnce
  resources:
    requests:
      cpu: 50m
      memory: 128Mi
    limits:
      cpu: 300m
      memory: 512Mi
  ingress:
    enabled: true
    ingressClassName: traefik
    path: /
    pathType: Prefix
    # Хост подставляется --set при установке.
    hosts: []

kube-state-metrics:
  priorityClassName: vmks-critical
  resources:
    requests:
      cpu: 10m
      memory: 32Mi
    limits:
      cpu: 100m
      memory: 128Mi

prometheus-node-exporter:
  priorityClassName: vmks-critical
  resources:
    requests:
      cpu: 10m
      memory: 32Mi
    limits:
      cpu: 100m
      memory: 128Mi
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
С `E2E_ALLOW_DESTRUCTIVE=1` тот же набор вытесняет поды настоящим
`kubectl drain` (`test_drain`). Как запускать — в [e2e/README.md](e2e/README.md),
устройство набора — в [e2e/DESIGN.md](e2e/DESIGN.md).

Отказ пода, узла и зоны — разные события, и данные, кворум и control plane
переживают их по-разному. Что именно проверяет каждый сценарий:

| Что отказывает | Как воспроизвести | Что проверяется | Что этим не проверяется |
|---|---|---|---|
| под с данными | `kubectl delete pod`, e2e `test_failover` | выборы мастера Sentinel или кластером, переподключение клиента, RPO | потеря узла и диска |
| узел | `kubectl drain`, e2e `test_drain` с `E2E_ALLOW_DESTRUCTIVE=1` | PDB, кворум и слоты на время обслуживания, возврат после `uncordon` | длительный отказ зоны |
| зона, железо | остановка ВМ узла: `yc compute instance stop --name <узел>`; instance group пересоздаёт ВМ | уход узла, kubelet и диска зоны, `Pending` у пода с PVC, возврат зоны | потеря самого диска; отказ зоны control plane |
| зона, сеть | не воспроизводится | — | потеря связи между зонами без остановки узлов: задержки, потери пакетов, разделение сети |
| регион и control plane | не воспроизводится | — | отказ `ru-central1-d`, где живёт API server; нужны региональный мастер и бэкапы |

Control plane Kubernetes зональный в `ru-central1-d`: падение этой зоны уносит
API server, и автоматического повышения не будет ни у одного варианта. Отказ
зоны проверяется на `ru-central1-a` и `ru-central1-e`; отказ `ru-central1-d`
стенд не покрывает. Сетевого разделения в стенде нет: отказ зоны — это
остановка узла, а не потеря связи при живом kubelet.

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

3. **Отказ узла.** Остановить ВМ узла (`yc compute instance stop --name <узел>`, instance group пересоздаст её), затем проверить, что поды вернулись, а кворум Sentinel (2 из 3) сохранился. При `node_count = 3` в каждой зоне по одному узлу, поэтому отказ узла совпадает с отказом зоны.

4. **Отказ зоны.** Остановить узел одной из зон (например, `ru-central1-a`) и убедиться, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints`: в values стоит `whenUnsatisfiable: DoNotSchedule` по `topology.kubernetes.io/zone` и по `kubernetes.io/hostname`, у `valkey-operator` — `scheduling.zone.pinning.zones` и `node.spread.shard.mode: Required`. У Helm-вариантов это даёт 1/1/1: под, которому не хватило места, остаётся `Pending`, а не садится рядом с парой. У `valkey-operator` pinning раздаёт зоны по кругу `zones[(shard + node) % 3]`: при трёх шардах мастера оказываются в разных зонах, а реплика каждого шарда — в соседней. Результат отказа зоны на жёстких ограничениях — в разделе «Отказ зоны на жёстком spread».

5. **Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. Бюджет `maxUnavailable: 1` задан у всех четырёх вариантов: в чартах [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он включается в values (по умолчанию его там нет), [официальный чарт Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) тоже требует явного включения, а [valkey-operator](https://github.com/valkey-io/valkey-operator) создаёт PDB сам в режиме `Cluster`. С жёстким spread по зонам вытесненному поду некуда встать, пока узел в `cordon`, поэтому drain упирается в бюджет и заканчивается таймаутом — в e2e это метрика `drain_completed`, а не провал сценария.

Ожидаемое поведение при отказе:

| Вариант | Кто повышает мастера | Отказ пода мастера | Отказ зоны с мастером | Drain узла с мастером |
|---|---|---|---|---|
| `redis-groundhog2k` | Sentinel-сайдкар | новая реплика становится мастером, клиент переподключается по адресу из Sentinel | повышение на реплику в живой зоне, кворум 2 из 3 | PDB пропускает один под; под с PVC ждёт возврата узла |
| `redis-cloudpirates` | Sentinel-сайдкар и preStop-хук | около секунды до записи в нового мастера | то же; кворум проседает, пока DNS держит endpoint мёртвой зоны | то же |
| `valkey-official` | отдельные поды Sentinel | новая реплика становится мастером; команды Sentinel висят, пока резолвится мёртвый FQDN | то же | то же, PDB у данных и у Sentinel отдельно |
| `valkey-operator` | сам кластер | реплика шарда подхватывает слоты, `slots_fail: 0` | `cluster_state:ok`, пока у каждого шарда жива реплика | PDB создаёт оператор; под шарда ждёт возврата узла |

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

Замер `test_performance`, цифры ниже — из прогонов `stand-perf-main`,
`stand-perf-tail` и `stand-perf-fixed` (2026-12-06) на стенде из трёх узлов по
4 vCPU / 32 ГБ. Набор вырос с шести профилей до девяти: добавлены `pipeline-8kb`,
`payload-120kb` и `saturation-1kb`. Полный набор прогнан на двух вариантах —
`redis-cloudpirates` (Redis 8.12.0 + Sentinel) и `valkey-operator` (Valkey
9.2.1, три шарда); установка и failover проверены у всех четырёх.
Клиент — `redis-benchmark` с закреплённым образом Redis 8.12.0, один и тот же
для Redis и Valkey: иначе сравнивались бы не движки, а версии протокола.
Клиентские поды стоят на всех трёх узлах, а каждый мастер меряется из соседней
зоны — замер с того же узла идёт через loopback и даёт на порядок больше, так
что таблица описывала бы раскладку подов. SET и GET — отдельные вызовы; кластер
меряется по каждому шарду литеральным хеш-тегом, поэтому GET читает записанное,
а не промахивается мимо слота. В `pipeline-64b` теперь 192 клиента и 4 потока,
в `payload-20kb` и `pipeline-8kb` — по 400 МБ данных.

| Профиль | Вариант | SET, тыс/с | GET, тыс/с | GET p99, мс | CPU узла, % |
|---|---|---|---|---|---|
| `pipeline-64b` (64 Б) | `redis-cloudpirates` | 113,1 | 748,5 | 13,7 | 33 |
| `pipeline-64b` (64 Б) | `valkey-operator` | 308,3 | 1476,8 | 19,2 | 33 |
| `pipeline-1kb` (1 КиБ) | `redis-cloudpirates` | 4,73 | 230,2 | 28,7 | 16 |
| `pipeline-1kb` (1 КиБ) | `valkey-operator` | 13,3 | 641,3 | 41,4 | 34 |
| `mixed-1kb` (1 КиБ) | `redis-cloudpirates` | 4,73 | 190,2 | 12,8 | 22 |
| `mixed-1kb` (1 КиБ) | `valkey-operator` | 13,1 | 580,0 | 12,7 | 28 |
| `pipeline-8kb` (8 КиБ) | `redis-cloudpirates` | 1,43 | 33,3 | 18,8 | 23 |
| `pipeline-8kb` (8 КиБ) | `valkey-operator` | 4,06 | 101,5 | 23,4 | 39 |
| `payload-20kb` (20 КиБ) | `redis-cloudpirates` | 0,18 | 5,2 | 6,8 | 19 |
| `payload-20kb` (20 КиБ) | `valkey-operator` | 0,52 | 15,1 | 8,2 | 17 |
| `payload-100kb` (100 КиБ) | `redis-cloudpirates` | 0,12 | 1,1 | 7,2 | 16 |
| `payload-100kb` (100 КиБ) | `valkey-operator` | 0,38 | 3,3 | 8,3 | 16 |
| `payload-120kb` (120 КиБ) | `redis-cloudpirates` | 0,11 | 1,2 | 7,1 | 14 |
| `payload-120kb` (120 КиБ) | `valkey-operator` | 0,34 | 3,3 | 8,2 | 31 |
| `latency-1kb` (1 КиБ) | `redis-cloudpirates` | 0,20 | 0,19 | 6,1 | 6 |
| `latency-1kb` (1 КиБ) | `valkey-operator` | 0,56 | 0,61 | 5,9 | 14 |
| `saturation-1kb` (1 КиБ) | `redis-cloudpirates` | 1,49 | 199,9 | 17,6 | 11 |

Что видно:

- **Процессор не предел ни в одном профиле.** Пик загрузки узла — 33–39 % от
  четырёх ядер, серверный p50 — 1 мкс, p99 — 3–6 мкс на SET и GET. Даже на
  64 Б с 192 клиентами мастер занимает 0,7–0,76 ядра, а самый нагруженный под
  в `latency-1kb` — клиент `redis-benchmark`, а не сервер.
- **Кластер складывает шарды ровно втрое:** 308,3 тыс. SET и 1,48 млн GET на
  64 Б против 113,1 тыс. и 748,5 тыс. у Sentinel. На шард выходит 103 тыс. SET
  и 492 тыс. GET — столько же, сколько даёт один мастер Sentinel. Выигрыш даёт
  число мастеров, а не движок.
- **Запись упирается в число команд в полёте, а не в диск.** Для каждого
  write-профиля rps ≈ (клиенты × пайплайн) / RTT: 48×16 и 6×4 дают 113 тыс. и
  4,73 тыс. на одном и том же диске, потому что RTT между зонами — около 5 мс.
  AOF за диском успевал везде (`aof_idle` = true), то есть замерялась не
  перезапись. Поэтому «мощнее» в профилях записи растит не пайплайн, а объём
  выборки и число зон-клиентов.
- **`saturation-1kb` не про запись.** Две копии клиента бьют в один мастер
  одновременно, но с мелким пайплайном записи (2×2), поэтому SET в нём ниже,
  чем у одиночного клиента с 6×4, — сравнивать их нельзя. Профиль показывает
  предел чтения (200 тыс. GET при двух клиентах) и снимает загрузку узлов.
- **Задержка без пайплайна — это RTT, а не движок.** Одиночный клиент даёт
  184–607 запросов в секунду: 5,0–5,4 мс на запрос при RTT между зонами около
  5 мс. Разницу движков показывает серверная p99 из `INFO latencystats` —
  единицы микросекунд.

**Диск стенда.** `network-ssd` считает производительность блоками по 32 ГиБ:
один блок — 1000 IOPS и 15 МБ/с на запись, два — вдвое больше. PVC на 10 ГиБ
это ровно один блок: `dd oflag=direct` по нему даёт 15,8 МБ/с. Поэтому в
values всех четырёх вариантов диск поднят до 40 ГиБ (два блока): на нём `dd`
даёт 30,9 МБ/с. Профили записи от этого почти не изменились (8 КиБ: 1,43 →
1,20 тыс. SET, 100 КиБ: 125 → 144 запроса/с, то есть 12,5 → 14,4 МБ/с), и это
ожидаемо: при мелком пайплайне запись ограничена RTT, а не диском. Запас в
30 МБ/с нужен не этим профилям, а перезаписи AOF, RDB-снимку и загрузке
датасета — они идут на том же диске и на 10 ГиБ делят с замерами 15 МБ/с.
Смена размера PVC требует переустановки варианта: `volumeClaimTemplates` в
StatefulSet неизменяемы, и `helm upgrade` после правки values падает.

Память после профиля 20 КиБ — 468 МБ на мастер у `redis-cloudpirates` и
1,44 ГБ суммарно по трём мастерам у кластера (около 480 МБ на шард).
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
helm uninstall vmks -n vmks 2>/dev/null
helm uninstall traefik -n traefik 2>/dev/null
helm uninstall prometheus-operator-crds -n vmks 2>/dev/null
kubectl delete namespace redis-valkey-lab vmks traefik 2>/dev/null
kubectl delete priorityclass vmks-critical --ignore-not-found

cd terraform
terraform destroy
```

PVC, созданные из `volumeClaimTemplates`, переживают и удаление StatefulSet, и `helm uninstall`: при пустом `persistentVolumeClaimRetentionPolicy` Kubernetes оставляет их (по умолчанию `Retain`). Так ведут себя все три Helm-варианта: у CloudPirates 0.42.1 ключа `persistence.keepPvc` нет вообще, а `storage.keepPvc` у groundhog2k действует только в non-HA режиме. Поэтому после `helm uninstall` остаются PVC и диски CSI; удаляет их `kubectl delete namespace redis-valkey-lab` или явный `kubectl delete pvc -n redis-valkey-lab --all`. С VMCluster (три vmstorage по 10 ГиБ и три vmselect по 1 ГиБ) и Grafana (1 ГиБ) то же самое — их PVC удаляет `kubectl delete namespace vmks`. Проверьте `kubectl get pv` и `yc compute disk list` перед `terraform destroy`, иначе сеть и кластер не удалятся из-за оставшихся дисков.

CRD из `prometheus-operator-crds` и VictoriaMetrics Helm при `uninstall` не удаляет: объекты из каталога `crds/` остаются в кластере. При `terraform destroy` они уходят вместе с кластером, поэтому отдельных команд не нужно.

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
- VictoriaMetrics K8s Stack: <https://docs.victoriametrics.com/helm/victoria-metrics-k8s-stack/>
- CRD Prometheus Operator для VictoriaMetrics: <https://github.com/prometheus-community/helm-charts/tree/main/charts/prometheus-operator-crds>
- Traefik Helm chart: <https://github.com/traefik/traefik-helm-chart>
- sslip.io: <https://sslip.io/>
