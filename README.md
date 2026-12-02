# k8s-redis-valkey-lab

В этой статье тестируются решения для запуска Redis и Valkey в Kubernetes на отказоустойчивость. Terraform поднимает управляемый кластер в Yandex Cloud, а пять вариантов разворачиваются Helm-чартами и операторами одновременно на одних и тех же трёх узлах, и дальше каждый проходит одинаковые проверки: отказ мастера, узла и зоны, плановое обслуживание.

Рассматриваются три Helm-чарта — community-чарты groundhog2k/redis 2.5.1 и CloudPirates/redis 0.42.0 плюс официальный valkey/valkey 1.0.0 — и два оператора в кластерном режиме: OT-CONTAINER-KIT для Redis и valkey-io для Valkey. Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версий, потреблению ресурсов и ограничениям при эксплуатации.

Дальше в статье — команды установки и проверок, ожидаемое поведение при отказах и результаты живого прогона: версии серверов, время переключения мастера, память подов. Замеры можно воспроизвести на своей инфраструктуре или расширить новыми сценариями.

Инфраструктура: зональный мастер Kubernetes 1.35 в `ru-central1-d`, три прерываемых узла 2 vCPU / 16 ГБ по одному в `ru-central1-d`, `ru-central1-a` и `ru-central1-e` без публичных IP, сеть `10.10.0.0/16` с NAT-шлюзом для исходящего трафика, Cilium в туннельном режиме VxLAN (он же CNI кластера).

## Что разворачивается

Пять вариантов делятся на два семейства. В первом (три Helm-чарта) данные реплицируются, а мастера выбирает Sentinel: у groundhog2k и CloudPirates он запущен сайдкаром в поде с данными, у официального чарта Valkey — отдельными подами. Во втором (два оператора) Sentinel нет вообще: это кластерный режим, где три шарда разложены по узлам, а отказоустойчивость даёт реплика внутри шарда. Поэтому «3 шарда × 1 реплика, 6 подов» у операторов означает 3 мастера и 3 реплики, а не шесть экземпляров Sentinel.

| Вариант | Способ | Режим | Поды с данными | Поды Sentinel | Всего подов | Версия |
|---|---|---|---|---|---|---|
| `redis-groundhog2k` | Helm, community-чарт groundhog2k | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3 | Redis 8.12.0 |
| `redis-cloudpirates` | Helm, community-чарт CloudPirates | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 0 отдельных, сайдкар в каждом поде | 3 | Redis 8.12.0 |
| `valkey-official` | Helm, valkey-io | репликация + Sentinel | 3 (1 мастер + 2 реплики) | 3 отдельных пода | 6 | Valkey 9.2.1 |
| `redis-operator` | Оператор, OT-CONTAINER-KIT | Redis Cluster | 6 (3 шарда × 1 реплика) | нет | 6 | Redis 8.10.1 |
| `valkey-operator` | Оператор, valkey-io | Valkey Cluster | 6 (3 шарда × 1 реплика) | нет | 6 | Valkey 9.2.1 |

Всего подов — это поды с данными и Sentinel. Поды контроллеров операторов в подсчёт не входят: `redis-operator` и `valkey-operator` добавляют по одному поду в свои namespace. Все пять вариантов вместе — 24 таких пода плюс 2 контроллера. При отказе зоны под с зональным PVC другой узел не подхватывает: диск создан в зоне пода и получил node affinity, поэтому замена висит `Pending`, пока узел не вернётся. На 16 ГБ все пять вариантов работают одновременно и держат нагрузку этого стенда — `redis-benchmark` на 20 000 ключей по 20 КБ, около 400 МБ данных на вариант; память, CPU и дисковый ввод-вывод при этом делят между собой все пять стендов.

### Состав подов

| Вариант | Поды | Контейнеры | Sentinel: экземпляры / кворум / группа | PDB |
|---|---|---|---|---|
| `redis-groundhog2k` | `redis-groundhog2k-0..2` | `redis-server` + `redis-sentinel` | 3 / 2 из 3 / `redisha` | `maxUnavailable: 1`, включается в values |
| `redis-cloudpirates` | `redis-cloudpirates-0..2` | `redis` + `sentinel` | 3 / 2 из 3 / `mymaster` | `maxUnavailable: 1`, включается в values |
| `valkey-official` | 3 пода данных + 3 отдельных пода Sentinel | `valkey` в поде данных, Sentinel — в своём поде | 3 / 2 из 3 / `mymaster` | два PDB по `maxUnavailable: 1` |
| `redis-operator` | `redis-cluster-leader-0..2` и `redis-cluster-follower-0..2` | один контейнер | нет | два PDB по `maxUnavailable: 1` |
| `valkey-operator` | свой StatefulSet на каждый узел, имя пода в `status.podName` | один контейнер | нет | создаётся оператором автоматически |

HAProxy в официальном чарте Valkey выключен: при включении он добавит отдельные поды, и «6 подов» перестанет быть верным. У Sentinel-вариантов PVC по 5 ГиБ получают только поды с данными, у кластерных операторов — все шесть подов. Класс хранения задан явно (`yc-network-ssd`): StorageClass по умолчанию в кластере — `yc-network-hdd`. У HDD-диска блок размещения 256 ГБ и около 300 IOPS на блок, у SSD — 32 ГБ и 1000 IOPS на блок, то есть HDD даёт втрое меньше операций ввода-вывода и больше задержку. Redis и Valkey с `appendfsync everysec` и перезаписью AOF упираются именно в задержку записи, поэтому на HDD диск стал бы узким местом стенда и исказил замеры failover и потери записей.

Все образы закреплены тегом или digest — плавающих `latest` нет. В стенде Redis 8.12.0 и Valkey 9.2.1. Расхождение по вине вендора одно: у оператора OT последний собранный образ `quay.io/opstree/redis:v8.10.1`, то есть на две минорные версии позже upstream 8.12.0. Чарты groundhog2k и CloudPirates по умолчанию тоже отдают 8.10.3 (`appVersion`), поэтому в стенде образ 8.12.0 задан в values явно — тегом, а у CloudPirates ещё и digest.

Bitnami-чарты в стенд сознательно не входят: их образы публикуются только как `latest`, без неизменяемых версий в основном репозитории.

### Sentinel или кластер: два решения вместо одного

Вопрос «нужен ли Sentinel» распадается на два, и отвечать на них надо по отдельности:

1. Нужно ли шардировать данные, то есть не влезают ли набор и нагрузка на запись в один узел.
2. Если шардирование не нужно, чем переключать мастера: Sentinel или вручную.

Sentinel закрывает только вторую задачу и только для схемы «один мастер плюс реплики».

**Что делает Sentinel.** Это отдельный процесс, который не хранит данные: он следит за мастером и репликами, по кворуму (в стенде 2 из 3) решает, что мастер недоступен, повышает одну реплику до мастера, переводит на неё остальные и отдаёт клиентам актуальный адрес командой `SENTINEL get-master-addr-by-name`. Без него реплики при падении мастера остаются репликами: выборов лидера в обычной репликации нет, и клиент продолжает писать в мёртвый адрес.

**Чего Sentinel не делает:**

- не шардирует: все ключи живут на одном мастере, память и запись ограничены одним узлом;
- не защищает от потери записей: репликация асинхронная, при падении теряется примерно до секунды записей (сценарий 2 ниже);
- не работает прокси: клиент должен уметь спрашивать Sentinel или ходить через HAProxy;
- не отменяет ограничений Kubernetes: под с PVC в отказавшей зоне остаётся `Pending`, Sentinel лишь поднимает живую реплику;
- не переключает мгновенно: в стенде 8 с у чарта без preStop-хука и 3–5 с там, где хук есть, — это `down-after-milliseconds: 5000` плюс выборы.

**Когда Sentinel нужен:** данные помещаются на один узел, писать в несколько мастеров не нужно, нужны обычные операции над одним пространством ключей (`MULTI`, Lua по нескольким ключам, `SCAN` по всему набору, несколько логических баз), а клиент умеет Sentinel-дискавери или стоит прокси вроде HAProxy.

**Когда Sentinel не нужен:** данные не влезают в один узел или нужна запись больше одного мастера. Это кластерный режим, и переключение там делает сам кластер: gossip, выборы, `CLUSTER SHARDS`. Sentinel поверх кластера бессмысленен. Цена кластера — ограничения: только `db0`, мультиключевые операции по хеш-тегам в одном слоте, cluster-aware клиент.

| | Репликация + Sentinel (три чарта) | Кластер (два оператора) |
|---|---|---|
| Мастеров | 1 | 3, по шарду |
| Кто переключает мастера | Sentinel, кворум 2 из 3 | сам кластер |
| Память | один узел | сумма трёх шардов |
| Семантика | обычный Redis и Valkey | ограничения кластерного режима |
| Слабые места | кворум и задержка Sentinel; два сторожа в одной зоне — кворум теряется | шард без реплики в живой зоне; два мастера из трёх в отказавшей зоне — `cluster_state:fail` |

То есть две схемы в статье — не «плохая» и «хорошая», а ответ на разные вопросы. Если данных и записи хватает одному узлу и важна привычная семантика, Sentinel нужен, потому что иначе мастера переключают руками. Если нужен объём и запись больше одного узла, выбирают кластер, и Sentinel в этом выборе не участвует.

## Требования

- Авторизованный `yc` CLI и права создавать сеть, кластер Kubernetes, сервисные аккаунты и IAM-привязки в каталоге.
- Terraform 1.5+.
- `kubectl` и Helm 3.8+ (для OCI-чартов).

## Быстрый старт

```bash
export YC_TOKEN=$(yc iam create-token)
export YC_CLOUD_ID=$(yc config get cloud-id)
export YC_FOLDER_ID=$(yc config get folder-id)

cd terraform
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform plan
terraform apply
```

`terraform.tfvars` уже в `.gitignore`: там может оказаться `folder_id` и ваш домашний адрес. Перед применением сузьте `admin_cidrs` до своего IP — по умолчанию Kubernetes API открыт всему интернету.

Kubeconfig:

```bash
yc managed-kubernetes cluster get-credentials \
  --id "$(terraform -chdir=terraform output -raw cluster_id)" \
  --external --force
kubectl get nodes -o wide
```

Узлы должны распределиться по трём зонам, по одному в каждой. Мастер зональный: падение `ru-central1-d` уносит control plane, поэтому стенд проверяет отказоустойчивость данных и подов, а не мастера.

## Установка вариантов

Рабочие нагрузки кладутся в namespace `redis-valkey-lab`:

```bash
kubectl create namespace redis-valkey-lab
```

### Helm: Redis, чарт groundhog2k

```bash
helm repo add groundhog2k https://groundhog2k.github.io/helm-charts
helm repo update
helm install redis-groundhog2k groundhog2k/redis \
  --version 2.5.1 -n redis-valkey-lab \
  -f helm/redis-groundhog2k/values.yaml
```

### Helm: Redis, чарт CloudPirates

```bash
helm install redis-cloudpirates \
  oci://registry-1.docker.io/cloudpirates/redis \
  --version 0.42.0 -n redis-valkey-lab \
  -f helm/redis-cloudpirates/values.yaml
```

### Helm: официальный Valkey

```bash
helm repo add valkey https://valkey.io/valkey-helm
helm repo update
helm install valkey-official valkey/valkey \
  --version 1.0.0 -n redis-valkey-lab \
  -f helm/valkey-official/values.yaml
```

### Оператор Redis (OT-CONTAINER-KIT)

```bash
helm repo add ot-container-kit https://ot-container-kit.github.io/helm-charts
helm repo update
helm install redis-operator ot-container-kit/redis-operator \
  --version 0.27.0 -n redis-operator --create-namespace \
  -f helm/redis-operator/values.yaml

kubectl apply -f operators/redis/redis-cluster.yaml
```

### Оператор Valkey (valkey-io)

```bash
helm repo add valkey https://valkey.io/valkey-helm
helm repo update
helm install valkey-operator valkey/valkey-operator \
  --version 0.9.0 -n valkey-operator --create-namespace \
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

# Кластерный режим у операторов.
# У valkey-operator имя пода выдаёт сам оператор в status.podName ValkeyNode.
kubectl exec -n redis-valkey-lab redis-cluster-leader-0 -- redis-cli CLUSTER INFO
kubectl exec -n redis-valkey-lab \
  "$(kubectl get valkeynode -n redis-valkey-lab -o jsonpath='{.items[0].status.podName}')" \
  -- valkey-cli CLUSTER INFO
```

Имена подов и контейнеров, на которые опираются команды: `redis-groundhog2k-0` (`redis-server`, `redis-sentinel`), `redis-cloudpirates-0` (`redis`, `sentinel`), `valkey-official-0` (`valkey`), `redis-cluster-leader-0` у оператора OT. У valkey-operator каждый узел получает свой StatefulSet `valkey-<имя>-<шард>-<номер>`, поэтому имя пода смотрите в `status.podName`.

У подов valkey-operator контейнер называется `server`, а в окружение оператор кладёт `VALKEYCLI_AUTH`/`PRIMARY_AUTH`. Из-за этого каждый вызов `valkey-cli` печатает `AUTH failed: ERR AUTH <password> called without any password configured`, хотя команда выполняется и ответ приходит. Это шум, а не отказ.

У groundhog2k мастер-группа Sentinel называется `redisha`, у CloudPirates и официального чарта Valkey — `mymaster`. Это важно для клиентского дискавери.

Сравнивайте одинаковые команды на одинаковых данных: `SET/GET`, `HSET`, `XADD`, TTL, ACL, `INFO memory`, `INFO commandstats`, поведение `SCAN` и кластерных слотов.

### Отказоустойчивость

Сценарии выполняет человек: удаление подов и узлов — это изменение кластера, а не read-only операция.

Часть проверок уже автоматизирована: `e2e/` рендерит все пять чартов и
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
   kubectl exec -n redis-valkey-lab redis-cluster-leader-0 -- \
     redis-cli CLUSTER NODES | grep master
   kubectl delete pod -n redis-valkey-lab <под-мастера> --wait=false
   kubectl get pods -n redis-valkey-lab -w
   ```
   Для Sentinel — снова опросить `SENTINEL get-master-addr-by-name`, для кластера — `CLUSTER SHARDS`/`CLUSTER INFO`.

2. **Потеря данных.** До отказа непрерывно писать ключи с монотонным счётчиком, после — проверить максимальный ключ. При `appendfsync everysec` допустима потеря примерно до секунды записей; сравните Redis и Valkey на одинаковой нагрузке.

3. **Отказ узла.** Удалить один узел группы через `yc managed-kubernetes node-group delete-node` или остановить его в консоли, затем проверить, что поды вернулись, а кворум Sentinel (2 из 3) сохранился. При `node_count = 3` в каждой зоне по одному узлу, поэтому отказ узла совпадает с отказом зоны.

4. **Отказ зоны.** Остановить узел одной из зон (например, `ru-central1-a`) и убедиться, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints`: в values стоит `whenUnsatisfiable: DoNotSchedule` по `topology.kubernetes.io/zone` и по `kubernetes.io/hostname`, у `valkey-operator` — `scheduling.zone.spread.shard.mode: Required` и `node.spread.shard.mode: Required`. У Helm-вариантов это даёт 1/1/1: под, которому не хватило места, остаётся `Pending`, а не садится рядом с парой. У `valkey-operator` `Required` разводит только мастер и реплику одного шарда, но не сами шарды, поэтому 1/1/1 он не гарантирует — подробности в разделе «Исправления, новые версии и отказ зоны». Первые замеры сделаны ещё на мягком `ScheduleAnyway`: на пяти вариантах одновременно поды разложились 7/8/9 по зонам, а у `redis-groundhog2k` и `redis-cloudpirates` вышло 2/1/0. Кворум 2 из 3 в таком раскладе переживает потерю одной зоны, но не той, где стоят два пода из трёх. Кластерные варианты теряют шарды, чьи мастер и реплика оказались в одной зоне, а если в отказавшей зоне были два мастера из трёх, выборы не набирают кворум и весь кластер уходит в `cluster_state:fail`. Отказ зоны на жёстких ограничениях и на 16 ГБ — в разделе «Чистый стенд на 16 ГБ (зоны A/D/E)»: все пять вариантов пережили потерю зоны без потери слотов.

5. **Плановое обслуживание.** `kubectl drain` узла: проверьте PDB, время переезда и потерю данных. Бюджет `maxUnavailable: 1` задан у всех пяти вариантов: в чартах groundhog2k и CloudPirates и в CR оператора OT он включён в values (по умолчанию его там нет), официальный чарт Valkey тоже требует явного включения, а valkey-operator создаёт PDB сам в режиме `Cluster`.

### Замер failover мастера

Первый прогон — пять вариантов одновременно на трёх узлах; у каждого удалялся под текущего мастера. Время — от `kubectl delete pod` до появления нового мастера и до первой успешной записи в него (прочерк — запись отдельно не замерялась). Потерю записей этот прогон не проверял, для неё нужен непрерывный поток записи по сценарию 2.

| Вариант | Новый мастер | Запись | Механизм переключения |
|---|---|---|---|
| `redis-groundhog2k` | 8 с | — | нет preStop, срабатывает `down-after-milliseconds: 5000` и выборы Sentinel |
| `redis-cloudpirates` | 3–4 с | — | preStop-хук `prestop.sh` инициирует failover до остановки контейнера |
| `valkey-official` | 3 с | 5 с | preStop-хук `sentinel-prestop.sh` |
| `redis-operator` (OT) | 5 с | 5 с | preStop `cluster failover` на реплику с максимальным offset |
| `valkey-operator` | 7 с | 9 с | preStop нет; замер с `--force --grace-period=0` |

Разница объясняется не скоростью Redis или Valkey, а упаковкой. Где есть preStop-хук, роль мастера передаётся до остановки контейнера: 3–5 с. У valkey-operator своего хука нет — лидерство передаёт сам сервер, поэтому время зависит от того, успевает ли он это сделать до остановки контейнера: в первом прогоне 7–9 с, во втором 2–4 с (разбор ниже). У groundhog2k 2.4.9 хуков нет вообще, и время равно детекции Sentinel `down-after-milliseconds: 5000` плюс выборы: 8 с; в 2.5.1 добавили `failoverOnShutdown` и preStop, и переключение ускорилось до 5,3 с. У CloudPirates хук висит на обоих контейнерах (`prestop.sh` и `prestop-sentinel.sh`).

Отдельный результат — **реанимация пода у оператора OT**. Переключение на реплику проходит за 5 с, но пересозданный под не возвращается в кластер. Причина в том, что оператор запускает сервер с `cluster-config-file /node-conf/nodes.conf`, а `storage.nodeConfVolume` в CR выключен: `/node-conf` — не том, а каталог в образе, поэтому после пересоздания пода он пустой. В логах видно `No cluster configuration found, I'm …` и `sed: /node-conf/nodes.conf: No such file or directory`: узел стартует одиночным мастером (`cluster_known_nodes:1`) с нулём или одним слотом из прежней карты. Остальные узлы видят старую запись этого пода как `fail`, а новый под в кластер не попадает, и оператор раз в минуту безуспешно пытается выполнить `redis-cli --cluster create`, логируя `Node ... is not empty` (подробности — в [OT-CONTAINER-KIT/redis-operator#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978)). Итог: шард деградирует — живёт без реплики или теряет мастера — и сам не восстанавливается.

Удаление PVC не помогает: `nodes.conf` лежит не на нём, а в локальном каталоге контейнера. Штатный путь — включить `storage.nodeConfVolume: true`, чтобы конфигурация кластера переживала пересоздание пода (объяснение флага — в [обсуждении #871](https://github.com/OT-CONTAINER-KIT/redis-operator/discussions/871)). В CR стенда флаг был выключен, и лечение не проверялось; на чистом стенде на 16 ГБ оно проверено и включено — см. ниже.

`valkey-operator` ту же ситуацию переживает штатно: реплика становится primary, пересозданный под догоняет её как replica, CR возвращается в `Ready`.

### Повторный замер failover на трёхзональном стенде

Тот же сценарий на кластере с тремя зонами (`rc1a`, `rc1d`, `rc1e`) и всеми пятью вариантами одновременно. Время — от `kubectl delete pod` мастера до появления нового мастера и до первой успешной записи.

| Вариант | Новый мастер | Запись | Механизм переключения |
|---|---|---|---|
| `redis-groundhog2k` | 8,4 с | 10,8 с | без preStop: `down-after-milliseconds: 5000` и выборы Sentinel |
| `redis-cloudpirates` | 2,4 с | 3,7 с | preStop `prestop.sh` |
| `valkey-official` | 2,4 с | 3,7 с | preStop `sentinel-prestop.sh` |
| `redis-operator` (OT) | 2,3 с | 4,6 с | preStop `cluster failover` на реплику с максимальным offset |
| `valkey-operator` | 1,9–4,0 с | 3,8 с | preStop нет, но сам Valkey передаёт роль лидера |

У `valkey-operator` результат расходится с первым прогоном (7–9 с). В логах реплики видно `Forced failover primary request accepted` с адреса старого мастера, а `CONFIG GET shutdown-on-sigterm` возвращает `failover`: сервер инициирует передачу лидерства при завершении процесса, отдельный preStop для этого не нужен. Почему в первом прогоне переключение заняло 7–9 с, по сохранившимся логам установить нельзя — нужен повтор с той же версией оператора и той же последовательностью удаления.

### Замер отказа зоны

Узел `rc1e-redis-atid` остановлен через `yc compute instance stop`; через 24 с он стал `NotReady`. Узел вернулся сам через 7,5 минуты (auto_repair), и поды вернулись на него в течение полуминуты: к 15:46:03 на узле стояли 7 подов из 8. API и две другие зоны работали всё время.

| Вариант | Поды по зонам | Мастер до отказа | Итог отказа `rc1e` |
|---|---|---|---|
| `redis-groundhog2k` | rc1a 2, rc1e 1 | rc1a | мастер не менялся, уцелели 2 сайдкара Sentinel из 3 |
| `redis-cloudpirates` | rc1d 2, rc1e 1 | rc1d | мастер не менялся, `ckquorum` 2 из 3 |
| `valkey-official` | данные и Sentinel по одному поду в каждой зоне | rc1d | мастер не менялся, `ckquorum` 3 из 3: отдельный под Sentinel-2 пересоздан в rc1a через несколько секунд |
| `redis-operator` | лидеры rc1e/rc1a/rc1d, реплики rc1e/rc1a/rc1e | шард 0 в rc1e, реплика тоже | `cluster_slots_fail: 5461`, шард 0 недоступен; после возврата узла лидер шарда 0 и реплика шарда 2 поднялись одиночными, кластер не восстановился |
| `valkey-operator` | 0-0 rc1e, 0-1 rc1d, 1-0 rc1a, 1-1 rc1d, 2-0 rc1d, 2-1 rc1e | мастера шардов 0 и 2 в rc1e | `cluster_state:fail` восемь минут: потеряны два мастера из трёх, выборы без кворума; собрался после возврата узла |

Три вывода из замера:

- **Под с PVC не переезжает из отказавшей зоны.** Диски создаются CSI в зоне пода и получают node affinity. Замены таких подов висят `Pending`, пока узел не вернётся: на других узлах нет ни их дисков, ни запаса памяти. Сообщение планировщика перечисляет причины по узлам: `0/3 nodes are available: 1 Insufficient memory, 1 node(s) didn't match PersistentVolume's node affinity, 1 node(s) had untolerated taint(s)`. Фильтры идут в порядке `NodeResourcesFit` → `VolumeBinding`, поэтому узлу без запаса памяти достаётся `Insufficient memory`, а узлу, которому памяти хватило, — отказ по привязке диска. Отказавший узел закрыт taint `unreachable:NoSchedule`. Под без PVC (отдельный Sentinel у официального чарта Valkey) пересоздаётся в живой зоне через несколько секунд.
- **Мягкое разложение по зонам ничего не гарантировало.** На замере стоял `ScheduleAnyway`, который разрешает нарушить раскладку, когда на узле не хватает памяти, поэтому при пяти вариантах на трёх узлах у `redis-groundhog2k` и `redis-cloudpirates` одна зона осталась без подов. У `valkey-operator` в отказавшей зоне оказались два мастера из трёх: живые реплики были, но выборы не набрали кворум, и кластер лёг целиком. Режим `mode: Preferred` у spread в CR этому не мешал. Сейчас в values стоит `DoNotSchedule` по зоне и хосту, а у `valkey-operator` — `mode: Required`; ожидаемое поведение после этого другое: при потере зоны уцелевшие две зоны сохраняют кворум 2 из 3, а под из отказавшей зоны висит `Pending`. Замер на этом режиме — в разделе «Чистый стенд на 16 ГБ».
- **Кластерные операторы переживают отказ зоны по-разному.** `valkey-operator` собрался, как только под приехал обратно со своим PVC. `redis-operator` — нет: лидер шарда 0 и реплика шарда 2 поднялись одиночными узлами (`cluster_known_nodes: 1`), CR остаётся в `Bootstrap`, шард 0 остался `fail` с 5461 слотом, оператор пишет `Node ... is not empty` — та же проблема, что описана выше.

Отсюда практическое правило: отказ зоны проверяйте на одном-двух вариантах и с запасом памяти, иначе результат определяется тем, куда случайно сели поды, а не поведением Redis или Valkey.

### Прогон на чистом стенде

Кластер пересоздан с нуля: удалены пять Helm-релизов, оба CR, namespace `redis-valkey-lab` вместе с 21 PVC и 21 PV, шесть CRD и кластерные RBAC; диски CSI удалились вместе с PV. Все пять вариантов поставлены заново по командам из README, 24 пода в `Running`. Результаты проверок совпали с ожидаемыми: `SET`/`GET`/`TTL`/`HSET`/`XADD` работают, реплики читают записанное с мастера, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, `redis-cli --cluster check` — все 16384 слота, `kubectl drain --dry-run=server` по `rc1d` прошёл без блокировок PDB.

Failover мастера, время от `kubectl delete pod` до нового мастера и до первой записи:

| Вариант | Новый мастер | Первая запись |
|---|---|---|
| `redis-groundhog2k` | 6,7 с | 9,1 с |
| `redis-cloudpirates` | 2,5 с | 4,4 с |
| `valkey-official` | 2,8 с | 3,9 с |
| `redis-operator` (OT) | 2,4 с | 3,6 с |
| `valkey-operator` | 4,7 с | 6,8 с |

Потерю записей мерили отдельно: под-клиент писал монотонный счётчик через Sentinel-дискавери, мастер удалялся с `--force --grace-period=0`, затем подтверждённые записи сверяли с тем, что осталось на новом мастере. Потерь нет: groundhog2k — 654 из 654, CloudPirates — 368 из 368, Valkey — 780 ключей на мастере при 779 подтверждённых (одна запись применилась, но подтверждение до клиента не дошло). При 30–50 записях в секунду окно асинхронной репликации оказалось меньше одной записи; под высокой нагрузкой потери надо мерить отдельно.

Отказ зоны `rc1e`: узел остановлен, `NotReady` сразу, auto_repair вернул его примерно через 3 минуты, все поды поднялись к шестой.

| Вариант | Что было в `rc1e` | Итог |
|---|---|---|
| `redis-groundhog2k` | поды 1 и 2, включая мастера | Кворум упал до 1 из 3: уцелел только Sentinel-сайдкар пода 0. Failover не состоялся, запись недоступна (`NOQUORUM`), чтение с реплики с `master_link_status:down`. После возврата узла мастером стал под 0, кворум 3 из 3. |
| `redis-cloudpirates` | ничего | Не затронут. |
| `valkey-official` | мастер, под данных и Sentinel-2 | Мастер переехал на под 1, Sentinel-2 без PVC пересоздался в `rc1d`, кворум 3 из 3. Под данных с PVC висел `Pending` до возврата узла, потом догнал как реплика. |
| `redis-operator` (OT) | лидер и реплика шарда 1 | Шард 1 недоступен: `cluster_slots_fail: 5462`. После возврата узла лидер и реплика поднялись одиночными, кластер не собрался — та же проблема с `nodes.conf`. CR при этом показывал 3/3 лидеров и реплик. |
| `valkey-operator` | реплика шарда 1 | Кластер продолжил обслуживать шард через primary, все слоты на месте. После возврата узла CR вернулся в `Ready`, реплика догнала primary. |

Два вывода. Прогон шёл на мягком `ScheduleAnyway`, и он ничего не гарантировал: у groundhog2k два пода из трёх оказались в отказавшей зоне, и кворум 2 из 3 не спас. В values это исправлено — `DoNotSchedule` по зоне и хосту, у `valkey-operator` `mode: Required` — но первый вариант фикса держал не тот селектор и раскладывал 2/1/0 при полном наборе релизов; повторный замер на исправленном селекторе — в разделе «Исправления, новые версии и отказ зоны». У `redis-operator` пересозданный под стартует одиночным мастером, а статус CR этого не отражает: оператор раз в минуту пишет `Node ... is not empty`, но продолжает показывать 3/3.

### Исправления, новые версии и отказ зоны

Кластер пересоздан с нуля в каталоге `k8s-redis-valkey-lab` (`ru-central1-d` для мастера, узлы в `a`, `d`, `e`). Проверялись: чистая установка всех пяти вариантов, функциональность, failover мастера, отказ зоны `rc1e` и актуальность версий. Ниже — что получилось и что пришлось исправить.

**Функциональные проверки.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают, реплики читают запись мастера, `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, `redis-cli --cluster check` — 16384 слота у обоих операторов, `kubectl drain --dry-run=server` проходит по всем трём узлам. PDB у всех семи объектов (5 вариантов плюс отдельные PDB для Sentinel и узлов valkey-operator) с `maxUnavailable: 1`.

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
| `redis-operator` (OT) | 0.27.0 | 4,3 с | 5,3 с |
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
| `redis-operator` (OT) | лидер и реплика шарда 2 | `cluster_slots_fail: 5461`; после возврата узла шард не собрался, CR продолжал показывать 3/3/3 |
| `valkey-operator` | ничего | Не затронут: `cluster_slots_fail: 0`, CR `Ready` |

Причина `NOQUORUM` у CloudPirates — не потеря кворума как таковая, а DNS. Sentinel в этом чарте анонсирует себя и мастер по FQDN headless-сервиса, а не по IP. Вместе с узлом `rc1e` пропал под CoreDNS, оставшийся под пересобирал ответы, и Sentinel на время потерял `redis-cloudpirates-1...svc.cluster.local`: в логах `Failed to resolve hostname` и `+tilt`. Через несколько минут имена снова разрешались, кворум восстановился. У groundhog2k и официального Valkey такой зависимости нет — они ходят по IP.

**Найденная ошибка: общий label в topologySpreadConstraints.** В первой версии фикса селектор spread был `app.kubernetes.io/name: redis`, а этот label стоит у обоих Redis-чартов. Планировщик считает поды обоих релизов одним пулом, поэтому `DoNotSchedule` держал раскладку 1/1/1 для суммы, а не для каждого варианта: получилось `redis-groundhog2k` 2/1/0, `redis-cloudpirates` 0/1/2 — ровно тот отказ зоны, от которого защищались. Исправлено добавлением `app.kubernetes.io/instance` в `matchLabels`; после этого оба варианта разложились 1/1/1. Это же ограничение касается hostname-ограничения.

**Ограничение valkey-operator, которое не закрывает `mode: Required`.** `scheduling.zone.spread.shard.mode: Required` разводит по зонам поды одного шарда (в селекторе `valkey.io/shard-index`), но не разводит между собой шарды. В замере все шесть подов оказались в двух зонах (`a` и `d`), в `e` не было ни одного, а два мастера из трёх — в `a`. При отказе `a` кластер потерял бы два мастера и не собрал кворум. Прежний текст в README, где `Required` подан как защита от такого расклада, был неверен: защищает он только от совпадения мастера и реплики одного шарда в одной зоне.

**Redis-operator (OT): issue не исправлена.** [OT-CONTAINER-KIT/redis-operator#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978) на 2026-11-29 открыт, комментариев нет, релиз 0.27.0 — последний (2026-10-09). Сбой воспроизвёлся дважды: удаление мастера и отказ зоны переводят пересозданный под в одиночный мастер (`No cluster configuration found`), старые узлы видят его как `fail`, шард остаётся с `cluster_slots_fail`, а CR показывает 3/3/3. Лечение — `storage.nodeConfVolume: true` — в этом прогоне ещё не было проверено; проверено на чистом стенде на 16 ГБ, см. «Чистый стенд на 16 ГБ».

**[CloudPirates #1922](https://github.com/CloudPirates-io/helm-charts/issues/1922) исправлена.** Закрыт 2026-11-16; в 0.40.0 и 0.42.0 PDB рендерится только с `maxUnavailable: 1`, `minAvailable` в объект не попадает. Проверено `helm template` и живым объектом в кластере.

**Квоты.** Перед прогоном в каталоге висели 34 диска `k8s-csi-*` от предыдущего стенда, и создание новых PVC упёрлось в лимит дисков (`ResourceExhausted: The limit on maximum number of disks has exceeded`). Диски пришлось удалить вручную, как и предупреждает раздел «Удаление»: `terraform destroy` их не видит. Это не дефект стенда, но при повторных прогонах в одном каталоге чистка обязательна.

**Зоны.** В этом прогоне `ru-central1-e` работала: узел поднялся и держал поды, ограничения из заметок о зонах на ноябрь 2026 к ней уже не относятся. `rc1b` по-прежнему не используется, `rc1c` в `DOWN`.

**Перевод узлов на NAT-шлюз.** После прогона стенд переведён с `nat = true` на NAT-шлюз `yandex_vpc_gateway.nat` с таблицей маршрутов `yandex_vpc_route_table.nat`. Yandex Cloud обновляет node group на месте, но фактически пересоздаёт узлы: у всех трёх `EXTERNAL-IP` стал `<none>`, публичный адрес остался только у мастера. Проверка egress: под `busybox` на узле без публичного адреса скачал образ из Docker Hub и получил ответ от `https://registry-1.docker.io/v2/` (`401 Unauthorized` без токена — это ожидаемо и означает, что запрос дошёл).

**Грабли при пересоздании узла: устаревший адрес в `CiliumNode`.** Узел `rc1a` пересоздан под тем же именем с новым `InternalIP` (`10.10.2.29`), но Cilium на нём поднялся со старым адресом в объекте `CiliumNode` (`10.10.2.20`). Трафик до подов этого узла перестал ходить в обе стороны: `redis-cli -h <под> PING` из пода на `rc1d` уходил в таймаут, `cilium-dbg status` показывал `Cluster health: 1/4 reachable`. Лечится перезапуском агента на самом узле:

```bash
kubectl delete pod -n kube-system "$(kubectl get pods -n kube-system -o wide \
  | awk '$7=="rc1a-redis-oquz" && $1 ~ /^cilium-/ {print $1}')"
```

После рестарта `CiliumNode` обновился, `redis-cli` из соседней зоны получил `PONG`. Пока `rc1a` был изолирован (около 25 минут, всё время обновления node group), последствия такие: у `redis-groundhog2k` каждый Sentinel объявил мастером свой под (split-brain, состояние лежит в `sentinel.conf` на PVC и само не сходится), у `redis-operator` кластер развалился на одиночные узлы — тот же дефект `nodes.conf`, что и в замере failover. `valkey-operator` после восстановления сети остался с `cluster_state:ok` и 16384 слотами, а у официального Valkey поды перезапустились и `SENTINEL ckquorum` снова 3 из 3. Стенд после этого не восстанавливался — он удаляется, а наблюдение важнее: при любом обновлении node group проверяйте, что адрес в `CiliumNode` совпадает с `InternalIP` узла.

### Чистый стенд на 16 ГБ (зоны A/D/E)

После увеличения памяти стенд пересоздан с нуля: `node_memory = 16`, `node_preemptible = true`, три узла 2 vCPU / 16 ГБ по одному в `ru-central1-a`, `ru-central1-d` и `ru-central1-e`, Kubernetes 1.35.1, мастер в `ru-central1-d`. Все пять вариантов поставлены по командам из README, без ручных правок.

**Раскладка и память.** 24 пода разложились 8/8/8 по зонам, все `Running`, рестартов при установке нет. Нагрузочный тест — `redis-benchmark` по 20 000 ключей размером 20 КБ (около 400 МБ данных) на каждый вариант — прошли все, кроме официального Valkey: тогда у него был 1 ГиБ PVC с включённым AOF, и `BGREWRITEAOF` не поместился. Под ушёл в `MISCONF ... unable to persist to disk`, liveness probe вернул `MISCONF` и перезапустил контейнер (у `valkey-official-1` — пять раз). После `FLUSHALL`, `BGREWRITEAOF` и полной синхронизации реплик стенд вернулся в норму. Это ограничение объёма диска, а не Valkey: у groundhog2k и CloudPirates AOF выключен, и те же 400 МБ они переживают. После прогона диск данных увеличен с 1 до 5 ГиБ у всех вариантов. По узлам: 2,1–2,4 ГиБ занятой памяти, `MemoryPressure` нет, то есть 16 ГБ хватает на все пять вариантов сразу.

**Версии.** `INFO server` подтвердил Redis 8.12.0 в groundhog2k и CloudPirates (у второго образ закреплён тегом и digest), Valkey 9.2.1 в официальном чарте и в valkey-operator, OT остался на `quay.io/opstree/redis:v8.10.1` — более нового образа оператор не собрал.

**Функциональность.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают на всех пяти вариантах, реплики читают запись мастера (`role:slave`, `master_link_status:up`), `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, у обоих операторов `cluster_state:ok` и 16384 слота, `kubectl drain --dry-run=server` проходит по всем трём узлам, PDB — 8 объектов с `maxUnavailable: 1`.

**Failover мастера под нагрузкой** (400 МБ данных, время от `kubectl delete pod` до нового мастера и до первой записи):

| Вариант | Новый мастер | Первая запись |
|---|---|---|
| `redis-groundhog2k` | 3,4 с | 4,4 с |
| `redis-cloudpirates` | 3,6 с | 4,8 с |
| `valkey-official` | 3,5 с | 4,5 с |
| `redis-operator` (OT) | 1,8 с | 2,8 с |
| `valkey-operator` | 1,8 с | 2,8 с |

Под нагрузкой Sentinel-варианты переключаются медленнее, чем на пустом стенде (3,4–3,6 с против 2–2,7 с): сказывается синхронизация и загрузка диска. Кластерные операторы, наоборот, уложились в 2,8 с: реплика уже держала данные.

**[Issue #1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978) у OT: лечение проверено.** CR пересоздан с `storage.nodeConfVolume: true` и отдельным PVC под `/node-conf` (1 ГиБ, `yc-network-ssd`). После `kubectl delete pod redis-cluster-leader-0` под вернулся репликой (`role:slave`, `master_link_status:up`), `nodes.conf` лежал на `/node-conf`, `cluster_state:ok`, CR показывал 3/3 лидеров и 3/3 реплик. До фикса тот же сценарий оставлял шард без реплики. Флаг теперь включён в `operators/redis/redis-cluster.yaml`; `keepAfterDelete` сознательно не включён, чтобы том не оставался после удаления CR.

**Остаточная ошибка оператора OT.** Раз в цикл сверки оператор пишет `failed to repair stale replication links` с `failed to extract host from host and address string, unexpected number of elements: 1` — 40 повторов на 200 строк лога. Кластер при этом здоров и переживает отказ пода; ошибка косметическая, но шумит в логах и мешает заметить настоящие проблемы.

**Отказ зоны `rc1e`.** Узел остановлен в 11:15:41, `NotReady` — в 11:17:03, instance group пересоздала ВМ, `Ready` — в 11:21:46, все поды `Running` — в 11:22:47. Итого около семи минут от остановки до полного восстановления.

| Вариант | Что было в `rc1e` | Итог |
|---|---|---|
| `redis-groundhog2k` | реплика и её Sentinel | мастер в `rc1a` не менялся, кворум 2 из 3, после возврата 3 из 3 |
| `redis-cloudpirates` | мастер `redis-cloudpirates-2` и его Sentinel | failover на `redis-cloudpirates-0` за ~1 с (preStop-хук); кворум Sentinel просел до 1 из 3 на полторы минуты из-за DNS, затем 3 из 3 |
| `valkey-official` | мастер и Sentinel-0 | failover на `valkey-official-2` за ~1 с (`sentinel-prestop.sh`); команды к Sentinel висели около двух минут из-за DNS, после возврата узла кворум 3 из 3, вернувшийся под догнал как реплика |
| `redis-operator` (OT) | мастер шарда 0 | реплика в `rc1d` подхватила шард: `cluster_state:ok`, `cluster_slots_fail:0` всё время, CR 3/3; вернувшийся под вошёл репликой — новый `nodeConfVolume` работает и при отказе зоны |
| `valkey-operator` | мастер шарда 2 | реплика в `rc1a` подхватила шард: `slots_fail:0`, CR `Ready` |

**Почему снова всплыл DNS.** Под CoreDNS в отказавшей зоне (`10.112.0.60`) оставался в Endpoints сервиса `kube-dns` ещё около двух минут после пропажи узла. Sentinel у CloudPirates и официального Valkey анонсирует себя и мастер по FQDN, разрешение имени шло на мёртвый адрес, и каждый вызов `getaddrinfo` блокировал поток Sentinel примерно на 20 с. Отсюда `NOQUORUM` 1 из 3 у CloudPirates и неотвечающие команды у официального Valkey. У groundhog2k адреса заданы IP, его это не затронуло. Практический вывод прежний: для Sentinel-вариантов с FQDN смотрите не только на кворум, но и на DNS — при отказе зоны окно недоступности Sentinel длится, пока Kubernetes не уберёт мёртвый endpoint.

### Полный прогон e2e

Первый полный прогон набора `e2e/` на чистом стенде: зоны A/D/E, Kubernetes
1.35.1, три узла 2 vCPU / 16 ГБ. pr-режим (без кластера) — 102 теста;
cluster-режим — установка всех пяти вариантов и отказ мастера под нагрузкой.
Итоговый отчёт — `e2e/artifacts/e2e-2026-11-29/`.

Подтверждение записи в e2e идёт через `WAIT N`, где N — число реплик варианта
(2 у Sentinel-схем, 1 у кластерных). Поэтому `t_first_write` в таблице — это
время до первой подтверждённой записи после обрыва соединения, и оно больше
ручных замеров из разделов выше, где запись подтверждалась одним клиентом:
writer ждёт, пока запись примет каждая реплика.

| Вариант | Установка | Новый мастер | Первая подтверждённая запись | Потеря подтверждённых |
|---|---|---|---|---|
| `redis-cloudpirates` | pass | 2,9 с | 15,0 с | 0 |
| `redis-groundhog2k` | pass | 2,7 с | 6,0 с | 0 |
| `valkey-official` | pass | 2,9 с | 16,0 с | 0 |
| `redis-operator` (OT) | pass | 7,5 с | 6,8 с | 0 |
| `valkey-operator` | pass | 7,2 с | 12,6 с | 0 |

**Найденная ошибка: антиаффинность OT делает установку неразрешимой.** В CR
стояла аннотация `role-anti-affinity`, по которой webhook оператора добавляет
поду required-правило «`follower-N` не на узле с `leader-N`». Вместе с жёсткими
spread по зонам и узлам на трёх узлах это тупик: лидеры занимают по узлу в
каждой зоне, `follower-0` и `follower-1` садятся в две зоны, а `follower-2`
остаётся единственная зона, где уже стоит `leader-2`. Под висит `Pending`,
кластер не собирается, и CR показывает 2/3. Аннотация убрана: раскладка
1/1/1 для лидеров и реплик остаётся, но какая реплика какому шарду достанется,
решает оператор. Урок общий: required-антиаффинность по индексу пода и
required-spread по трём зонам на трёх узлах несовместимы.

**Issue #1978 у OT: лечение работает.** После отказа мастера пересозданный под
вернулся репликой (`role:slave`, `master_link_status:up`), `nodes.conf` лежит
на `/node-conf`, `cluster_state:ok` и 16384 слота. Сама issue на 2026-11-29
всё ещё открыта, релиз 0.27.0 остаётся последним.

**Найденные ошибки в e2e-наборе** (исправлены в этом же прогоне):

- values-файлы не попадали в `helm install` — четвёртый аргумент передавался
  позиционно в функцию с keyword-only параметром, установка падала на первом
  же варианте;
- обращение к `Pod.pod` вместо `Pod.name` ломало `sentinel_targets()` у
  официального чарта Valkey;
- у `valkey-operator` селектор подов искал `app.kubernetes.io/instance=valkey-cluster`,
  а оператор ставит этот label на каждый узел (`valkey-cluster-0-0`); общий
  label — `valkey.io/cluster`;
- writer писал ключи `k:<seq>` без хеш-тега, и кластерные варианты отвечали
  `MOVED` почти на каждую запись; теперь ключ `{lab}:k:<seq>`, а мастер
  выбирается по слоту этого тега, а не по слоту 0;
- версия Valkey читалась из совместимого `redis_version` (7.2.4) вместо
  `valkey_version` (9.2.1);
- кворум Sentinel сравнивался с минимумом (`== 2`), хотя после восстановления
  отвечают все три; теперь `>=`;
- `t_first_write` считался по времени последнего подтверждения до отказа и
  давал 0,0 с; теперь writer считает возобновления после ошибки;
- `WAIT 1` на двух репликах подтверждал запись только на одной: если Sentinel
  поднимал вторую, терялся хвост (в прогоне — 28 записей, 1,4 с). Подтверждение
  переведено на `WAIT` по числу реплик, после этого потеря на всех пяти
  вариантах нулевая.

Версии компонентов не менялись: Redis 8.12.0 и Valkey 9.2.1 — последние
релизы, чарты groundhog2k 2.5.1, CloudPirates 0.42.0, официальный Valkey 1.0.0,
операторы 0.27.0 и 0.9.0 тоже последние. CloudPirates #1922 закрыта, PDB во
всех вариантах рендерится с `maxUnavailable: 1` (проверено `helm template` и
живыми объектами). DataDog #34 по-прежнему открыта, вариант не тестируется.

### Актуальность версий

Фиксируйте в таблице: версию сервера из `INFO server`, версию чарта (`helm list`), дату релиза образа и дату последнего коммита оператора. Отдельно отметьте, как быстро вендор подтягивает CVE и новые мажорные версии.

| Компонент | В стенде | Актуально | Что изменилось |
|---|---|---|---|
| Redis | 8.12.0 | 8.12.0 | релиз 2026-11-22; образ задан явно в обоих Redis-чартах |
| Valkey | 9.2.1 | 9.2.1 | релиз 2026-11-26; поднят в официальном чарте и в операторе |
| `groundhog2k/redis` | 2.5.1 | 2.5.1 | appVersion чарта 8.10.3, образ переопределён на 8.12.0 тегом |
| CloudPirates `redis` | 0.42.0 | 0.42.0 | appVersion чарта 8.10.3, образ переопределён на 8.12.0 тегом и digest |
| `valkey/valkey` | 1.0.0 | 1.0.0 | образ 9.2.1 |
| `redis-operator` (OT) | 0.27.0 | 0.27.0 | последний релиз 2026-10-09; образ оператора `quay.io/opstree/redis:v8.10.1` |
| `valkey-operator` | 0.9.0 | 0.9.0 | `defaultImages.valkey` поднят до 9.2.1 |

Стенд обновлён до Redis 8.12.0 и Valkey 9.2.1: образы подняты явно в values, потому что чарты и оператор ещё не подтянули upstream. После обновления заново сняты версии из `INFO server`, проверены все функциональные сценарии, failover мастера и отказ зоны (раздел «Чистый стенд на 16 ГБ»). У CloudPirates 0.42.0 с 8.12.0 замер 2,0 с из прошлого прогона не переносится: менялся и образ, и чарт.

Отдельно про скорость вендоров: официальный Valkey выпустил 9.2.1 через четыре дня после 9.2.0, но ни официальный чарт, ни оператор версию в values по умолчанию не обновили. Чарты CloudPirates и groundhog2k по умолчанию всё ещё отдают 8.10.3 при апстриме 8.12.0 — в стенде образ поднят вручную. Быстрее всех обновляется сам Redis — но в Kubernetes его некому раздавать: официального чарта нет.

## Ограничения стенда

- **У Redis нет официального Helm-чарта.** Redis в Helm представлен только community-чартами (в стенде — groundhog2k и CloudPirates), тогда как Valkey публикует официальный чарт. Это тоже часть сравнения.
- **Разная цена Sentinel.** У groundhog2k и CloudPirates Sentinel — сайдкар в поде с данными: 3 пода, 3 контейнера Sentinel, 3 PVC. У официального чарта Valkey — три отдельных пода Sentinel: 6 подов, 3 PVC. У операторов Sentinel нет, но каждый из 6 подов получает свой диск: 6 подов, 6 PVC. Сайдкар экономит три пода и три тома, но failover не ускоряет: под нагрузкой 400 МБ мастера переключаются за 3,4 с (groundhog2k), 3,6 с (CloudPirates) и 3,5 с (официальный чарт), то есть разница между 3 и 6 подами в пределах разброса замера. Операторы укладываются в 1,8 с, потому что реплика уже держит данные, и платят за это шестью подами и шестью дисками. При отказе зоны CloudPirates и официальный Valkey переключаются примерно за 1 с — за счёт preStop-хука; у groundhog2k мастера в отказавшей зоне не было, переключение не потребовалось.
- **Valkey Operator новый.** CRD `v1alpha1`, поддерживается только кластерный режим; standalone и Sentinel не заявлены. В production оператор пока не рекомендуют.
- **Расхождение версий у вендоров.** Образ OT-оператора `quay.io/opstree/redis:v8.10.1` отстаёт от upstream 8.12.0 на две минорные версии: оператор не пересобирает образ под каждый релиз Redis. Так выглядит реальная скорость обновления упаковки, и это тоже результат замера.
- **Digest-фиксация только у CloudPirates.** groundhog2k и официальный чарт Valkey фиксируют версию тегом, CloudPirates — тегом и digest. Для воспроизводимых замеров сверяйте digest через `kubectl get pod -o jsonpath='{.spec.containers[*].image}'`.

## Какие проекты не тестируются и почему

Просмотрены чарты и операторы Redis и Valkey из ArtifactHub и GitHub, которые ставятся на обычный Kubernetes. Отбор механический: вне охвата — Bitnami и форки на его образах, репозиторий в архиве и проекты без коммитов 12 месяцев. Блокером считаются только два случая: нельзя получить нужный образ (зашит `latest` или образ не опубликован) и нельзя установить (несовместимость с Kubernetes 1.35 или коммерческая лицензия).

| Причина | Кто | Что именно |
|---|---|---|
| Bitnami и его форки | [bitnami/containers](https://github.com/bitnami/containers), [cowboysysop/charts](https://github.com/cowboysysop/charts) и ещё около 20 форков | В репозитории Bitnami образы публикуются только как `latest`; неизменяемые версии перенесены в `bitnamilegacy`, но это те же образы |
| Репозиторий в архиве | [spotahome/redis-operator](https://github.com/spotahome/redis-operator) (1666★), [Kagiso-me/charts](https://github.com/Kagiso-me/charts) | Правки некуда отправить: автор их не принимает, проект не развивается |
| Нет коммитов 12 месяцев | [tongdun/td-redis-operator](https://github.com/tongdun/td-redis-operator) (2023-12-01), [ucloud/redis-cluster-operator](https://github.com/ucloud/redis-cluster-operator) (2023-11-02), `ucloud/redis-operator` (2022-12-27), [AmadeusITGroup/Redis-Operator](https://github.com/AmadeusITGroup/Redis-Operator) (2021-03-25), `amaizfinance/redis-operator` (2022-08-23), `PayU/redis-operator` (2023-07-07), [magefleet/helm-chart-redis](https://github.com/magefleet/helm-chart-redis) (2025-11-09) | Последний коммит старше 12 месяцев на дату замера, то есть чарт или оператор не догоняет ни версии Redis, ни версии Kubernetes |
| Не чарт и не оператор для обычного кластера | [opensuse-valkey](https://build.opensuse.org/package/show/openSUSE:Factory/valkey-image), [canonical/redis-k8s-operator](https://github.com/canonical/redis-k8s-operator) | У первого запись на ArtifactHub ведёт на OBS-пакет образа, второй — Juju-чарм; `helm install` и `kubectl apply` для них не работают |
| Не ставится: `kubeVersion` и образ | [DataDog/redis-cluster-kubernetes-operator](https://github.com/DataDog/redis-cluster-kubernetes-operator/blob/main/Chart.yaml) | В чарте `kubeVersion` разрешает только 1.33 и 1.36, кластер 1.35 не проходит проверку ещё до установки ([Issue #34](https://github.com/DataDog/redis-cluster-kubernetes-operator/issues/34)). Вторая причина не зависит от версии кластера: образ `ghcr.io/datadog/redis-cluster-kubernetes-operator:0.1.0` не публикуется, `docker pull` получает `unauthorized`, под оператора уходит в `ImagePullBackOff` |
| Коммерческая лицензия или платформа | [KubeDB](https://kubedb.com/docs/latest/setup/), Redis Enterprise, платформенные каталоги (OpenShift OperatorHub, Nutanix, VMware VKS) | Оператор и образы требуют подписки либо ставятся только внутри своей платформы; в обычном кластере Yandex Cloud такой вариант не воспроизвести |

Ошибка в чарте проект не исключает: если автор принимает исправление, вариант попадает в стенд. Такого исправления сейчас ждут три варианта. У [start-codex/valkey-helm-chart](https://github.com/start-codex/valkey-helm-chart/blob/main/values.yaml) зашит `tag: "latest"` для образа Chainguard — нужен пин по digest или переход на `valkey/valkey` с тегом. В [SAP/redis-operator](https://github.com/SAP/redis-operator/blob/main/pkg/operator/data/charts/redis/values.yaml) и [SAP/valkey-operator](https://github.com/SAP/valkey-operator/blob/main/pkg/operator/data/charts/valkey/values.yaml) встроенные чарты несут `bitnami/redis:7.2.5` и `bitnami/valkey:8.1.2` — нужна возможность переопределить образ в CR, иначе правило «без Bitnami» не выполнить.

Остальные дефекты — отсутствие PDB, standalone вместо репликации, отсутствие Sentinel — к исключению не приводят. Такие варианты тестируются как есть: их поведение при `drain` и отказе и есть результат сравнения, а не причина вычеркнуть проект.

Граница проходит по коммитам, а не по релизам. [hyperspike/valkey-operator](https://github.com/hyperspike/valkey-operator) не выпускал релиз с 2025-10-12, но коммиты свежие (2026-04-16) — он в охвате. `magefleet/helm-chart-redis` с последним коммитом 2025-11-09 — уже нет. [alauda/redis-operator](https://github.com/alauda/redis-operator) релизов не публикует вообще, но коммиты свежие, поэтому он в охвате и ставится из репозитория.

Из 32 вариантов отбора (20 чартов и 12 операторов) 29 тестируются сразу, 3 ждут исправления. В репозитории пока собраны пять вариантов: остальные добавляются по мере подготовки манифестов, по одному-два за прогон.

## Удаление

```bash
helm uninstall redis-groundhog2k redis-cloudpirates valkey-official -n redis-valkey-lab 2>/dev/null
helm uninstall redis-operator -n redis-operator 2>/dev/null
helm uninstall valkey-operator -n valkey-operator 2>/dev/null
kubectl delete namespace redis-valkey-lab

cd terraform
terraform destroy
```

PVC, созданные из `volumeClaimTemplates`, переживают и удаление StatefulSet, и `helm uninstall`: при пустом `persistentVolumeClaimRetentionPolicy` Kubernetes оставляет их (по умолчанию `Retain`). Так ведут себя все три Helm-варианта: у CloudPirates 0.42.0 ключа `persistence.keepPvc` нет вообще, а `storage.keepPvc` у groundhog2k действует только в non-HA режиме. Поэтому после `helm uninstall` остаются PVC и диски CSI; удаляет их `kubectl delete namespace redis-valkey-lab` или явный `kubectl delete pvc -n redis-valkey-lab --all`. Проверьте `kubectl get pv` и `yc compute disk list` перед `terraform destroy`, иначе сеть и кластер не удалятся из-за оставшихся дисков.

Yandex Cloud вместе с сетью создаёт неуправляемую группу безопасности по умолчанию (`default-sg-<network_id>`, флаг `default_for_network: true`) с открытым в обе стороны доступом. В state её нет, поэтому `terraform destroy` её не удалит, а сеть с висящей на ней группой не удалится. Перед `terraform destroy` удалите её вручную — в коде это отмечено TODO в `terraform/network.tf`:

```bash
yc vpc security-group delete --id "$(yc vpc security-group list --format json \
  | jq -r '.[] | select(.name | startswith("default-sg-")) | .id')"
```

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
- Redis Operator OT-CONTAINER-KIT: <https://github.com/OT-CONTAINER-KIT/redis-operator>
- Официальный образ Redis: <https://hub.docker.com/_/redis>
