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

### Helm: Redis, чарт groundhog2k

Репозиторий чарта: <https://github.com/groundhog2k/helm-charts/tree/master/charts/redis>.

```bash
helm repo add groundhog2k https://groundhog2k.github.io/helm-charts
helm repo update
helm install redis-groundhog2k groundhog2k/redis \
  --version 2.5.2 -n redis-valkey-lab \
  -f helm/redis-groundhog2k/values.yaml
```

### Helm: Redis, чарт CloudPirates

Репозиторий чарта: <https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis>.

```bash
helm install redis-cloudpirates \
  oci://registry-1.docker.io/cloudpirates/redis \
  --version 0.42.1 -n redis-valkey-lab \
  -f helm/redis-cloudpirates/values.yaml
```

### Helm: официальный Valkey

Репозиторий чарта: <https://github.com/valkey-io/valkey-helm/tree/main/valkey>.

```bash
helm repo add valkey https://valkey.io/valkey-helm
helm repo update
helm install valkey-official valkey/valkey \
  --version 1.0.0 -n redis-valkey-lab \
  -f helm/valkey-official/values.yaml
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

4. **Отказ зоны.** Остановить узел одной из зон (например, `ru-central1-a`) и убедиться, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints`: в values стоит `whenUnsatisfiable: DoNotSchedule` по `topology.kubernetes.io/zone` и по `kubernetes.io/hostname`, у `valkey-operator` — `scheduling.zone.pinning.zones` и `node.spread.shard.mode: Required`. У Helm-вариантов это даёт 1/1/1: под, которому не хватило места, остаётся `Pending`, а не садится рядом с парой. У `valkey-operator` pinning раздаёт зоны по кругу `zones[(shard + node) % 3]`: при трёх шардах мастера оказываются в разных зонах, а реплика каждого шарда — в соседней. Отказ зоны на жёстких ограничениях и на 16 ГБ — в разделе «Чистый стенд на 16 ГБ (зоны A/D/E)»: все четыре варианта пережили потерю зоны без потери слотов.

5. **Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. Бюджет `maxUnavailable: 1` задан у всех четырёх вариантов: в чартах [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он включается в values (по умолчанию его там нет), [официальный чарт Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) тоже требует явного включения, а [valkey-operator](https://github.com/valkey-io/valkey-operator) создаёт PDB сам в режиме `Cluster`.

### Замер failover мастера

Первый прогон — четыре варианта одновременно на трёх узлах; у каждого удалялся под текущего мастера. Время — от `kubectl delete pod` до появления нового мастера и до первой успешной записи в него (прочерк — запись отдельно не замерялась). Потерю записей этот прогон не проверял, для неё нужен непрерывный поток записи по сценарию 2.

| Вариант | Новый мастер | Запись | Механизм переключения |
|---|---|---|---|
| `redis-groundhog2k` | 8 с | — | нет preStop, срабатывает `down-after-milliseconds: 5000` и выборы Sentinel |
| `redis-cloudpirates` | 3–4 с | — | preStop-хук `prestop.sh` инициирует failover до остановки контейнера |
| `valkey-official` | 3 с | 5 с | preStop-хук `sentinel-prestop.sh` |
| `valkey-operator` | 7 с | 9 с | preStop нет; замер с `--force --grace-period=0` |

Разница объясняется не скоростью Redis или Valkey, а упаковкой. Где есть preStop-хук, роль мастера передаётся до остановки контейнера: 3–5 с. У valkey-operator своего хука нет — лидерство передаёт сам сервер, поэтому время зависит от того, успевает ли он это сделать до остановки контейнера: в первом прогоне 7–9 с, во втором 2–4 с (разбор ниже). У groundhog2k 2.4.9 хуков нет вообще, и время равно детекции Sentinel `down-after-milliseconds: 5000` плюс выборы: 8 с; в 2.5.1 добавили `failoverOnShutdown` и preStop, и переключение ускорилось до 5,3 с. У CloudPirates хук висит на обоих контейнерах (`prestop.sh` и `prestop-sentinel.sh`).

`valkey-operator` пересоздание пода переживает штатно: реплика становится primary, пересозданный под догоняет её как replica, CR возвращается в `Ready`.

### Повторный замер failover на трёхзональном стенде

Тот же сценарий на кластере с тремя зонами (`rc1a`, `rc1d`, `rc1e`) и всеми четырьмя вариантами одновременно. Время — от `kubectl delete pod` мастера до появления нового мастера и до первой успешной записи.

| Вариант | Новый мастер | Запись | Механизм переключения |
|---|---|---|---|
| `redis-groundhog2k` | 8,4 с | 10,8 с | без preStop: `down-after-milliseconds: 5000` и выборы Sentinel |
| `redis-cloudpirates` | 2,4 с | 3,7 с | preStop `prestop.sh` |
| `valkey-official` | 2,4 с | 3,7 с | preStop `sentinel-prestop.sh` |
| `valkey-operator` | 1,9–4,0 с | 3,8 с | preStop нет, но сам Valkey передаёт роль лидера |

У `valkey-operator` результат расходится с первым прогоном (7–9 с). В логах реплики видно `Forced failover primary request accepted` с адреса старого мастера, а `CONFIG GET shutdown-on-sigterm` возвращает `failover`: сервер инициирует передачу лидерства при завершении процесса, отдельный preStop для этого не нужен. Почему в первом прогоне переключение заняло 7–9 с, по сохранившимся логам установить нельзя — нужен повтор с той же версией оператора и той же последовательностью удаления.

### Замер отказа зоны на мягком spread

Замер сделан на старом стенде: пять вариантов на трёх узлах по 4 ГБ и `ScheduleAnyway` в spread. Узел `rc1e-redis-atid` остановлен через `yc compute instance stop`; через 24 с он стал `NotReady`. Узел вернулся сам через 7,5 минуты (auto_repair), и поды вернулись на него в течение полуминуты. API и две другие зоны работали всё время.

| Вариант | Поды по зонам | Мастер до отказа | Итог отказа `rc1e` |
|---|---|---|---|
| `redis-groundhog2k` | rc1a 2, rc1e 1 | rc1a | мастер не менялся, уцелели 2 сайдкара Sentinel из 3 |
| `redis-cloudpirates` | rc1d 2, rc1e 1 | rc1d | мастер не менялся, `ckquorum` 2 из 3 |
| `valkey-official` | данные и Sentinel по одному поду в каждой зоне | rc1d | мастер не менялся, `ckquorum` 3 из 3: отдельный под Sentinel-2 пересоздан в rc1a через несколько секунд |
| `valkey-operator` | 0-0 rc1e, 0-1 rc1d, 1-0 rc1a, 1-1 rc1d, 2-0 rc1d, 2-1 rc1e | мастера шардов 0 и 2 в rc1e | `cluster_state:fail` восемь минут: потеряны два мастера из трёх, выборы без кворума; собрался после возврата узла |

Два вывода из замера:

- **Под с PVC не переезжает из отказавшей зоны.** Диск создаётся CSI в зоне пода и получает node affinity, поэтому замена висит `Pending` на других узлах, пока узел не вернётся: там нет её диска. Под без PVC (отдельный Sentinel у официального чарта Valkey) пересоздаётся в живой зоне через несколько секунд. На стенде этого замера (пять вариантов, 4 ГБ на узел) к отказу по диску добавлялась нехватка памяти: свободно было 235–321 Mi, а поду с `redis-server` и Sentinel нужно 320 Mi. Поэтому сообщение планировщика перечисляло по узлам обе причины: `0/3 nodes are available: 1 Insufficient memory, 1 node(s) didn't match PersistentVolume's node affinity, 1 node(s) had untolerated taint(s)`. Фильтры идут в порядке `NodeResourcesFit` → `VolumeBinding`, поэтому узлу без запаса памяти достаётся `Insufficient memory`, а узлу, которому памяти хватило, — отказ по привязке диска. Отказавший узел закрыт taint `unreachable:NoSchedule`. На 16 ГБ памяти заведомо хватает (в разделе «Чистый стенд на 16 ГБ» занято 2,1–2,4 ГиБ из 16), и замена ждёт только диск.
- **Мягкое разложение по зонам ничего не гарантировало.** `ScheduleAnyway` разрешает нарушить раскладку, когда на узле не хватает памяти, поэтому при пяти вариантах на трёх узлах у `redis-groundhog2k` и `redis-cloudpirates` одна зона осталась без подов. У `valkey-operator` в отказавшей зоне оказались два мастера из трёх: живые реплики были, но выборы не набрали кворум, и кластер лёг целиком. Режим `mode: Preferred` у spread в CR этому не мешал. Сейчас в values стоит `DoNotSchedule` по зоне и хосту, а у `valkey-operator` — `scheduling.zone.pinning.zones`; ожидаемое поведение после этого другое: при потере зоны уцелевшие две зоны сохраняют кворум 2 из 3, а под из отказавшей зоны висит `Pending`. Замер на этом режиме — в разделе «Чистый стенд на 16 ГБ».

Отсюда практическое правило для мягкого spread: отказ зоны проверяйте на одном-двух вариантах и с запасом памяти, иначе результат определяется тем, куда случайно сели поды, а не поведением Redis или Valkey.

### Прогон на чистом стенде

Кластер пересоздан с нуля: удалены четыре Helm-релиза, CR, namespace `redis-valkey-lab` вместе с 15 PVC и 15 PV, CRD оператора и кластерные RBAC; диски CSI удалились вместе с PV. Все четыре варианта поставлены заново по командам из README, 18 подов в `Running`. Результаты проверок совпали с ожидаемыми: `SET`/`GET`/`TTL`/`HSET`/`XADD` работают, реплики читают записанное с мастера, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, `redis-cli --cluster check` — все 16384 слота, `kubectl drain --dry-run=server` по `rc1d` прошёл без блокировок PDB.

Failover мастера, время от `kubectl delete pod` до нового мастера и до первой записи:

| Вариант | Новый мастер | Первая запись |
|---|---|---|
| `redis-groundhog2k` | 6,7 с | 9,1 с |
| `redis-cloudpirates` | 2,5 с | 4,4 с |
| `valkey-official` | 2,8 с | 3,9 с |
| `valkey-operator` | 4,7 с | 6,8 с |

Потерю записей мерили отдельно: под-клиент писал монотонный счётчик через Sentinel-дискавери, мастер удалялся с `--force --grace-period=0`, затем подтверждённые записи сверяли с тем, что осталось на новом мастере. Потерь нет: groundhog2k — 654 из 654, CloudPirates — 368 из 368, Valkey — 780 ключей на мастере при 779 подтверждённых (одна запись применилась, но подтверждение до клиента не дошло). При 30–50 записях в секунду окно асинхронной репликации оказалось меньше одной записи; под высокой нагрузкой потери надо мерить отдельно.

Отказ зоны `rc1e`: узел остановлен, `NotReady` сразу, auto_repair вернул его примерно через 3 минуты, все поды поднялись к шестой.

| Вариант | Что было в `rc1e` | Итог |
|---|---|---|
| `redis-groundhog2k` | поды 1 и 2, включая мастера | Кворум упал до 1 из 3: уцелел только Sentinel-сайдкар пода 0. Failover не состоялся, запись недоступна (`NOQUORUM`), чтение с реплики с `master_link_status:down`. После возврата узла мастером стал под 0, кворум 3 из 3. |
| `redis-cloudpirates` | ничего | Не затронут. |
| `valkey-official` | мастер, под данных и Sentinel-2 | Мастер переехал на под 1, Sentinel-2 без PVC пересоздался в `rc1d`, кворум 3 из 3. Под данных с PVC висел `Pending` до возврата узла, потом догнал как реплика. |
| `valkey-operator` | реплика шарда 1 | Кластер продолжил обслуживать шард через primary, все слоты на месте. После возврата узла CR вернулся в `Ready`, реплика догнала primary. |

Вывод: мягкий `ScheduleAnyway` ничего не гарантировал — у groundhog2k два пода из трёх оказались в отказавшей зоне, и кворум 2 из 3 не спас. Сейчас в values стоят `DoNotSchedule` по зоне и хосту, а у `valkey-operator` — `scheduling.zone.pinning.zones`.

### Пересозданный стенд: проверки и отказ зоны

Кластер пересоздан с нуля в каталоге `k8s-redis-valkey-lab` (`ru-central1-d` для мастера, узлы в `a`, `d`, `e`). Проверялись: чистая установка всех четырёх вариантов, функциональность, failover мастера, отказ зоны `rc1e` и актуальность версий. Ниже — результаты.

**Функциональные проверки.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают, реплики читают запись мастера, `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, `redis-cli --cluster check` — 16384 слота у valkey-operator, `kubectl drain --dry-run=server` проходит по всем трём узлам. PDB у всех шести объектов (4 варианта, у valkey-official и valkey-operator их по два) с `maxUnavailable: 1`.

У valkey-operator `valkey-cli --cluster check` падает с `AUTH failed: ERR AUTH <password> ... without any password configured`, потому что оператор кладёт в окружение `VALKEYCLI_AUTH`/`PRIMARY_AUTH` при открытом default user. Шум в обычных командах безобиден, а `--cluster check` на нём останавливается; помогает снять переменные:

```bash
kubectl exec -n redis-valkey-lab <под> -- env -u VALKEYCLI_AUTH -u PRIMARY_AUTH \
  valkey-cli --cluster check 127.0.0.1:6379
```

**Failover мастера.** Время от `kubectl delete pod` до появления нового мастера и до первой успешной записи:

| Вариант | Версия | Новый мастер | Первая запись |
|---|---|---|---|
| `redis-groundhog2k` | чарт 2.4.9 | 8,2 с | 9,2 с |
| `redis-cloudpirates` | чарт 0.40.0 | 2,0 с | 2,6 с |
| `valkey-official` | 1.0.0 / Valkey 9.1.3 | 5,8 с | 6,2 с |
| `valkey-operator` | 0.9.0 | 2,8 с | 3,8 с |
| `redis-groundhog2k` | чарт 2.5.1 | 5,3 с | 6,3 с |

У CloudPirates первый замер дал 8,9 с — столько же, сколько у варианта без preStop. Повтор на том же мастере дал 2,0 с, и в логах Sentinel видно `+new-epoch`/`+config-update-from` от пода, который удаляли: хук сработал. То есть 8,9 с — выброс, а не регрессия 0.40.0; причину по сохранившимся логам установить нельзя.

Потерю записей проверили на CloudPirates: под-клиент писал монотонный счётчик через Sentinel-дискавери, мастер удалялся. На новом мастере оказалось 1080 ключей при 1010 подтверждённых в логе — то есть подтверждённые записи не потерялись, а часть записей успела примениться после последней прочитанной строки лога.

`groundhog2k` 2.5.1 с `failoverOnShutdown` (preStop-хук) ускорил переключение с 8,2 до 5,3 с: это уже не detection по `down-after-milliseconds`, но и не 2 с, как у CloudPirates.

**Отказ зоны `rc1e`.** Узел остановлен через `yc compute instance stop`, `NotReady` наступил быстрее 11 с, auto_repair вернул узел примерно за 3 минуты (точное время не замерялось: проверка шла с шагом 10 с и узел уже был `Ready`). Поды в отказавшей зоне остались `Pending` и вернулись после восстановления узла.

| Вариант | Что было в `rc1e` | Итог |
|---|---|---|
| `redis-groundhog2k` | под 2 | Кворум 2 из 3, мастер не менялся, запись доступна |
| `redis-cloudpirates` | под 2 | Под `Pending`, но кворум Sentinel на несколько минут упал до 1 из 3 (`NOQUORUM`), потом сам вернулся к 2 из 3 и 3 из 3 |
| `valkey-official` | под данных 2 и Sentinel-1 | Кворум 2 из 3, мастер не менялся, оба пода `Pending` |
| `valkey-operator` | ничего | Не затронут: `cluster_slots_fail: 0`, CR `Ready` |

Причина `NOQUORUM` у CloudPirates — не потеря кворума как таковая, а DNS. Sentinel в этом чарте анонсирует себя и мастер по FQDN headless-сервиса, а не по IP. Вместе с узлом `rc1e` пропал под CoreDNS, оставшийся под пересобирал ответы, и Sentinel на время потерял `redis-cloudpirates-1...svc.cluster.local`: в логах `Failed to resolve hostname` и `+tilt`. Через несколько минут имена снова разрешались, кворум восстановился. У groundhog2k и официального Valkey такой зависимости нет — они ходят по IP.

**Ограничение valkey-operator, которое не закрывал `zone.spread.shard: Required`.** `scheduling.zone.spread.shard.mode: Required` разводит по зонам поды одного шарда (в селекторе `valkey.io/shard-index`), но не разводит между собой шарды. В замере все шесть подов оказались в двух зонах (`a` и `d`), в `e` не было ни одного, а два мастера из трёх — в `a`. При отказе `a` кластер потерял бы два мастера и не собрал кворум. Теперь в CR стоит `scheduling.zone.pinning.zones` с тремя зонами: под получает зону по кругу `zones[(shardIndex + nodeIndex) % 3]`, поэтому мастера трёх шардов оказываются в разных зонах, а реплики — в соседних. `spread.primaries` вместо pinning не подходит: CEL разрешает не больше одного spread на ось, и вместе с `spread.shard` его не поставить. Замер на pinning ещё не сделан — это следующий прогон.

**Квоты.** Перед прогоном в каталоге висели 34 диска `k8s-csi-*` от предыдущего стенда, и создание новых PVC упёрлось в лимит дисков (`ResourceExhausted: The limit on maximum number of disks has exceeded`). Диски пришлось удалить вручную, как и предупреждает раздел «Удаление»: `terraform destroy` их не видит. Это не дефект стенда, но при повторных прогонах в одном каталоге чистка обязательна.

**Зоны.** В этом прогоне `ru-central1-e` работала: узел поднялся и держал поды, ограничения из заметок о зонах на ноябрь 2026 к ней уже не относятся. `rc1b` по-прежнему не используется, `rc1c` в `DOWN`.

**Перевод узлов на NAT-шлюз.** После прогона стенд переведён с `nat = true` на NAT-шлюз `yandex_vpc_gateway.nat` с таблицей маршрутов `yandex_vpc_route_table.nat`. Yandex Cloud обновляет node group на месте, но фактически пересоздаёт узлы: у всех трёх `EXTERNAL-IP` стал `<none>`, публичный адрес остался только у мастера. Проверка egress: под `busybox` на узле без публичного адреса скачал образ из Docker Hub и получил ответ от `https://registry-1.docker.io/v2/` (`401 Unauthorized` без токена — это ожидаемо и означает, что запрос дошёл).

**Грабли при пересоздании узла: устаревший адрес в `CiliumNode`.** Узел `rc1a` пересоздан под тем же именем с новым `InternalIP` (`10.10.2.29`), но Cilium на нём поднялся со старым адресом в объекте `CiliumNode` (`10.10.2.20`). Трафик до подов этого узла перестал ходить в обе стороны: `redis-cli -h <под> PING` из пода на `rc1d` уходил в таймаут, `cilium-dbg status` показывал `Cluster health: 1/4 reachable`. Лечится перезапуском агента на самом узле:

```bash
kubectl delete pod -n kube-system "$(kubectl get pods -n kube-system -o wide \
  | awk '$7=="rc1a-redis-oquz" && $1 ~ /^cilium-/ {print $1}')"
```

После рестарта `CiliumNode` обновился, `redis-cli` из соседней зоны получил `PONG`. Пока `rc1a` был изолирован (около 25 минут, всё время обновления node group), последствия такие: у `redis-groundhog2k` каждый Sentinel объявил мастером свой под (split-brain, состояние лежит в `sentinel.conf` на PVC и само не сходится), `valkey-operator` после восстановления сети остался с `cluster_state:ok` и 16384 слотами, а у официального Valkey поды перезапустились и `SENTINEL ckquorum` снова 3 из 3. Стенд после этого не восстанавливался — он удаляется, а наблюдение важнее: при любом обновлении node group проверяйте, что адрес в `CiliumNode` совпадает с `InternalIP` узла.

### Чистый стенд на 16 ГБ (зоны A/D/E)

После увеличения памяти стенд пересоздан с нуля: `node_memory = 16`, `node_preemptible = true`, три узла 2 vCPU / 16 ГБ по одному в `ru-central1-a`, `ru-central1-d` и `ru-central1-e`, Kubernetes 1.35.1, мастер в `ru-central1-d`. Все четыре варианта поставлены по командам из README, без ручных правок.

**Раскладка и память.** 18 подов разложились 6/6/6 по зонам, все `Running`, рестартов при установке нет. Нагрузочный тест — `redis-benchmark` по 20 000 ключей размером 20 КБ (около 400 МБ данных) на каждый вариант — прошли все, кроме официального Valkey: тогда у него был 1 ГиБ PVC с включённым AOF, и `BGREWRITEAOF` не поместился. Под ушёл в `MISCONF ... unable to persist to disk`, liveness probe вернул `MISCONF` и перезапустил контейнер (у `valkey-official-1` — пять раз). После `FLUSHALL`, `BGREWRITEAOF` и полной синхронизации реплик стенд вернулся в норму. Это ограничение объёма диска, а не Valkey: в том прогоне у groundhog2k и CloudPirates AOF был выключен, и те же 400 МБ они переживают. Сейчас AOF включён у всех четырёх вариантов по умолчанию (`appendonly yes`, `appendfsync everysec`), поэтому цифры этого прогона к новой конфигурации не относятся — нужен перезамер. После прогона диск данных увеличен с 1 до 5 ГиБ у всех вариантов. По узлам: 2,1–2,4 ГиБ занятой памяти, `MemoryPressure` нет, то есть 16 ГБ хватает на все четыре варианта сразу.

**Версии.** `INFO server` подтвердил Redis 8.12.0 в groundhog2k и CloudPirates (у второго образ закреплён тегом и digest), Valkey 9.2.1 в официальном чарте и в valkey-operator.

**Функциональность.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают на всех четырёх вариантах, реплики читают запись мастера (`role:slave`, `master_link_status:up`), `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, у valkey-operator `cluster_state:ok` и 16384 слота, `kubectl drain --dry-run=server` проходит по всем трём узлам, PDB — у всех объектов с `maxUnavailable: 1`.

**Failover мастера под нагрузкой** (400 МБ данных, время от `kubectl delete pod` до нового мастера и до первой записи):

| Вариант | Новый мастер | Первая запись |
|---|---|---|
| `redis-groundhog2k` | 3,4 с | 4,4 с |
| `redis-cloudpirates` | 3,6 с | 4,8 с |
| `valkey-official` | 3,5 с | 4,5 с |
| `valkey-operator` | 1,8 с | 2,8 с |

Под нагрузкой Sentinel-варианты переключаются медленнее, чем на пустом стенде (3,4–3,6 с против 2–2,7 с): сказывается синхронизация и загрузка диска. Кластерный оператор, наоборот, уложился в 2,8 с: реплика уже держала данные.

**Отказ зоны `rc1e`.** Узел остановлен в 11:15:41, `NotReady` — в 11:17:03, instance group пересоздала ВМ, `Ready` — в 11:21:46, все поды `Running` — в 11:22:47. Итого около семи минут от остановки до полного восстановления.

| Вариант | Что было в `rc1e` | Итог |
|---|---|---|
| `redis-groundhog2k` | реплика и её Sentinel | мастер в `rc1a` не менялся, кворум 2 из 3, после возврата 3 из 3 |
| `redis-cloudpirates` | мастер `redis-cloudpirates-2` и его Sentinel | failover на `redis-cloudpirates-0` за ~1 с (preStop-хук); кворум Sentinel просел до 1 из 3 на полторы минуты из-за DNS, затем 3 из 3 |
| `valkey-official` | мастер и Sentinel-0 | failover на `valkey-official-2` за ~1 с (`sentinel-prestop.sh`); команды к Sentinel висели около двух минут из-за DNS, после возврата узла кворум 3 из 3, вернувшийся под догнал как реплика |
| `valkey-operator` | мастер шарда 2 | реплика в `rc1a` подхватила шард: `slots_fail:0`, CR `Ready` |

**Почему снова всплыл DNS.** Под CoreDNS в отказавшей зоне (`10.112.0.60`) оставался в Endpoints сервиса `kube-dns` ещё около двух минут после пропажи узла. Sentinel у CloudPirates и официального Valkey анонсирует себя и мастер по FQDN, разрешение имени шло на мёртвый адрес, и каждый вызов `getaddrinfo` блокировал поток Sentinel примерно на 20 с. Отсюда `NOQUORUM` 1 из 3 у CloudPirates и неотвечающие команды у официального Valkey. У groundhog2k адреса заданы IP, его это не затронуло. Практический вывод прежний: для Sentinel-вариантов с FQDN смотрите не только на кворум, но и на DNS — при отказе зоны окно недоступности Sentinel длится, пока Kubernetes не уберёт мёртвый endpoint.

### Полный прогон e2e

Первый полный прогон набора `e2e/` на чистом стенде: зоны A/D/E, Kubernetes
1.35.1, три узла 2 vCPU / 16 ГБ. pr-режим (без кластера); cluster-режим —
установка всех четырёх вариантов и отказ мастера под нагрузкой.
Итоговый отчёт — `e2e/artifacts/e2e-2026-11-29/`.

Подтверждение записи в e2e идёт через `WAIT N`, где N — число реплик варианта
(2 у Sentinel-схем, 1 у кластерной схемы). Поэтому `t_first_write` в таблице — это
время до первой подтверждённой записи после обрыва соединения, и оно больше
ручных замеров из разделов выше, где запись подтверждалась одним клиентом:
writer ждёт, пока запись примет каждая реплика.

| Вариант | Установка | Новый мастер | Первая подтверждённая запись | Потеря подтверждённых |
|---|---|---|---|---|
| `redis-cloudpirates` | pass | 2,9 с | 15,0 с | 0 |
| `redis-groundhog2k` | pass | 2,7 с | 6,0 с | 0 |
| `valkey-official` | pass | 2,9 с | 16,0 с | 0 |
| `valkey-operator` | pass | 7,2 с | 12,6 с | 0 |

Версии компонентов на момент того прогона не менялись: Redis 8.12.0 и Valkey
9.2.1 были последними релизами, чарты groundhog2k 2.5.1, CloudPirates 0.42.0,
официальный Valkey 1.0.0, оператор 0.9.0 — тоже. DataDog #34 по-прежнему
открыта, вариант не тестируется.

Повторный полный прогон после обновления чартов — `cluster-2026-12-03d`,
12 из 12: четыре установки, четыре отказа мастера под нагрузкой и четыре
замера пропускной способности. Новый мастер подхватывал шард за 2,8 с
(CloudPirates и groundhog2k), 3,0 с (официальный Valkey) и 7,7 с (оператор);
подтверждённых записей не потеряно ни у одного варианта.

На увеличенном стенде (три узла по 4 vCPU / 32 ГБ) полный прогон
`20261204T083353Z-eb8eeb` тоже дал 12 из 12. Мастер подхватывался за 3,0–3,9 с
у Sentinel-вариантов и 7,9 с у оператора, первая подтверждённая запись — за
10,8–27,8 с, потерь подтверждённых записей нет ни у кого.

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

Стенд обновлён до Redis 8.12.0 и Valkey 9.2.1: образы подняты явно в values, потому что чарты и оператор ещё не подтянули upstream. `redis_exporter` у всех четырёх вариантов поднят до v1.99.0 и закреплён digest. После обновления заново сняты версии из `INFO server`, проверены все функциональные сценарии, failover мастера и отказ зоны (раздел «Чистый стенд на 16 ГБ»). У [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) 0.42.0 с 8.12.0 замер 2,0 с из прошлого прогона не переносится: менялся и образ, и чарт.

Отдельно про скорость вендоров: официальный Valkey выпустил 9.2.1 через четыре дня после 9.2.0, но ни официальный чарт, ни оператор версию в values по умолчанию не обновили. Чарты [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) и [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) по умолчанию всё ещё отдают 8.10.3 при апстриме 8.12.0 — в стенде образ поднят вручную. Быстрее всех обновляется сам [Redis](https://github.com/redis/redis) — но в Kubernetes его некому раздавать: официального чарта нет.

## Ограничения стенда

- **У Redis нет официального Helm-чарта.** Redis в Helm представлен только community-чартами (в стенде — [groundhog2k/helm-charts](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates-io/helm-charts](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis)), тогда как Valkey публикует официальный чарт в [valkey-io/valkey-helm](https://github.com/valkey-io/valkey-helm). В организации [redis](https://github.com/redis) Helm-чарта нет. Это тоже часть сравнения.
- **Разная цена Sentinel.** У [groundhog2k](https://github.com/groundhog2k/helm-charts/blob/master/charts/redis/templates/statefulset.yaml) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/blob/main/charts/redis/templates/statefulset.yaml) Sentinel — сайдкар в поде с данными: 3 пода, 3 контейнера Sentinel, 3 PVC. У [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/blob/main/valkey/templates/sentinel-statefulset.yaml) — три отдельных пода Sentinel: 6 подов, 3 PVC. У [valkey-operator](https://github.com/valkey-io/valkey-operator) Sentinel нет, но каждый из 6 подов получает свой диск: 6 подов, 6 PVC. Сайдкар экономит три пода и три тома, но failover не ускоряет: под нагрузкой 400 МБ мастера переключаются за 3,4 с (groundhog2k), 3,6 с (CloudPirates) и 3,5 с (официальный чарт), то есть разница между 3 и 6 подами в пределах разброса замера. Кластерный оператор укладывается в 1,8 с, потому что реплика уже держит данные, и платит за это шестью подами и шестью дисками. При отказе зоны CloudPirates и официальный Valkey переключаются примерно за 1 с — за счёт preStop-хука; у groundhog2k мастера в отказавшей зоне не было, переключение не потребовалось.
- **[Valkey Operator](https://github.com/valkey-io/valkey-operator) новый.** CRD `v1alpha1`, поддерживается только кластерный режим; standalone и Sentinel не заявлены. В production оператор пока не рекомендуют.
- **Образы закреплены тегом и digest.** Все четыре варианта и `redis_exporter` фиксируют не только тег, но и digest: тег без digest может переехать, и тогда повторный замер соберётся из другого образа. Сверяйте digest через `kubectl get pod -o jsonpath='{.spec.containers[*].image}'`.

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы Redis и Valkey из ArtifactHub и GitHub, которые ставятся на обычный Kubernetes. Отбор механический: вне охвата — Bitnami и форки на его образах, репозиторий в архиве и проекты без коммитов 12 месяцев. Блокером считаются только два случая: нельзя получить нужный образ (зашит `latest` или образ не опубликован) и нельзя установить (несовместимость с Kubernetes 1.35 или коммерческая лицензия). Отдельно из стенда выведен один оператор с неисправленным дефектом — он в таблице ниже.

| Причина | Кто | Что именно |
|---|---|---|
| Bitnami и его форки | [bitnami/containers](https://github.com/bitnami/containers), [cowboysysop/charts](https://github.com/cowboysysop/charts) и ещё около 20 форков | В репозитории Bitnami образы публикуются только как `latest`; неизменяемые версии перенесены в `bitnamilegacy`, но это те же образы |
| Репозиторий в архиве | [spotahome/redis-operator](https://github.com/spotahome/redis-operator) (1666★), [Kagiso-me/charts](https://github.com/Kagiso-me/charts) | Правки некуда отправить: автор их не принимает, проект не развивается |
| Нет коммитов 12 месяцев | [tongdun/td-redis-operator](https://github.com/tongdun/td-redis-operator) (2023-12-01), [ucloud/redis-cluster-operator](https://github.com/ucloud/redis-cluster-operator) (2023-11-02), [ucloud/redis-operator](https://github.com/ucloud/redis-operator) (2022-12-27), [AmadeusITGroup/Redis-Operator](https://github.com/AmadeusITGroup/Redis-Operator) (2021-03-25), [amaizfinance/redis-operator](https://github.com/amaizfinance/redis-operator) (2022-08-23), [PayU/redis-operator](https://github.com/PayU/redis-operator) (2023-07-07), [magefleet/helm-chart-redis](https://github.com/magefleet/helm-chart-redis) (2025-11-09) | Последний коммит старше 12 месяцев на дату замера, то есть чарт или оператор не догоняет ни версии Redis, ни версии Kubernetes |
| Не чарт и не оператор для обычного кластера | [opensuse-valkey](https://build.opensuse.org/package/show/openSUSE:Factory/valkey-image), [canonical/redis-k8s-operator](https://github.com/canonical/redis-k8s-operator) | У первого запись на ArtifactHub ведёт на OBS-пакет образа, второй — Juju-чарм; `helm install` и `kubectl apply` для них не работают |
| Не ставится: `kubeVersion` и образ | [DataDog/redis-cluster-kubernetes-operator](https://github.com/DataDog/redis-cluster-kubernetes-operator/blob/main/Chart.yaml) | В чарте `kubeVersion` разрешает только 1.33 и 1.36, кластер 1.35 не проходит проверку ещё до установки ([Issue #34](https://github.com/DataDog/redis-cluster-kubernetes-operator/issues/34)). Вторая причина не зависит от версии кластера: образ `ghcr.io/datadog/redis-cluster-kubernetes-operator:0.1.0` не публикуется, `docker pull` получает `unauthorized`, под оператора уходит в `ImagePullBackOff` |
| Дефект оператора, не исправленный upstream | [OT-CONTAINER-KIT/redis-operator](https://github.com/OT-CONTAINER-KIT/redis-operator) (0.27.0) | [Issue #1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978): сервер запускается с `cluster-config-file /node-conf/nodes.conf`, но том под `/node-conf` по умолчанию не монтируется. После пересоздания пода узел стартует одиночным мастером (`No cluster configuration found`), старые узлы видят его как `fail`, шард остаётся с `cluster_slots_fail`, а CR продолжает показывать 3/3. Обход `storage.nodeConfVolume: true` проверен и работает, но это флаг в CR, а не исправление в операторе: по умолчанию дефект остаётся, и статус CR по-прежнему не отражает реальное состояние шарда. На 2026-11-29 issue открыта, 0.27.0 (2026-10-09) — последний релиз, поэтому вариант выведен из стенда |
| Коммерческая лицензия или платформа | [KubeDB](https://kubedb.com/docs/latest/setup/), Redis Enterprise, платформенные каталоги (OpenShift OperatorHub, Nutanix, VMware VKS) | Оператор и образы требуют подписки либо ставятся только внутри своей платформы; в обычном кластере Yandex Cloud такой вариант не воспроизвести |

Ошибка в чарте проект не исключает: если автор принимает исправление, вариант попадает в стенд. Такого исправления сейчас ждут три варианта. У [start-codex/valkey-helm-chart](https://github.com/start-codex/valkey-helm-chart/blob/main/values.yaml) зашит `tag: "latest"` для образа Chainguard — нужен пин по digest или переход на `valkey/valkey` с тегом. В [SAP/redis-operator](https://github.com/SAP/redis-operator/blob/main/pkg/operator/data/charts/redis/values.yaml) и [SAP/valkey-operator](https://github.com/SAP/valkey-operator/blob/main/pkg/operator/data/charts/valkey/values.yaml) встроенные чарты несут `bitnami/redis:7.2.5` и `bitnami/valkey:8.1.2` — нужна возможность переопределить образ в CR, иначе правило «без Bitnami» не выполнить.

С оператором OT случай другой: дефект не в чарте, а в самом операторе, и обход включается флагом в CR. Пока поведение по умолчанию не исправлено, вариант не тестируется.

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
