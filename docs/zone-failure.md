# Отказ зоны

Краткое резюме — в [README.md](../README.md#отказ-зоны).

Остановка всех узлов одной зоны (например, `ru-central1-a`; при `node_count = 6` это два узла) и проверка, что вариант пережил потерю зоны. Разложение по зонам задают `topologySpreadConstraints`: в values стоит `whenUnsatisfiable: DoNotSchedule` по `topology.kubernetes.io/zone` и по `kubernetes.io/hostname`, у `valkey-operator` — `scheduling.zone.pinning.zones` и `node.spread.shard.mode: Required`. У groundhog2k в чарте 2.5.6 `topologySpreadConstraints` по-прежнему пуст ([#1611](https://github.com/groundhog2k/helm-charts/issues/1611) закрыт 2026-11-23: при `haMode.enabled` Sentinel работает сайдкаром в подах данных, а spread по зонам по умолчанию не задан, поэтому отказ зоны с двумя подами снимает кворум Sentinel), поэтому spread задан в values явно. У Helm-вариантов это даёт 1/1/1: под, которому не хватило места, остаётся `Pending`, а не садится рядом с парой. У `valkey-operator` pinning раздаёт зоны по кругу `zones[(shard + node) % 3]`: при трёх шардах мастера оказываются в разных зонах, а реплика каждого шарда — в соседней. Проверяются уход всех узлов зоны, `Pending` у подов с PVC и возврат зоны.

Все четыре варианта поставлены по командам из README, без ручных правок.

**Отличия значений Sentinel-чартов.** Сравниваются дефолты чартов с явными правками стенда, а не выровненные между чартами настройки:

- `dnsConfig` (`ndots: 2`, `timeout: 1`, `attempts: 2`) задан только в `helm/redis-cloudpirates/values.yaml`. У `helm/valkey-official/values.yaml` его нет — остаются опции резолвера кластера по умолчанию. У groundhog2k 2.5.6 такого значения нет, в FQDN-прогоне его задают патчем StatefulSet.
- `downAfterMilliseconds: 5000` и `failoverTimeout: 60000` заданы явно в обоих Redis-чартах (`sentinel` у CloudPirates, `haMode` у groundhog2k), а в `helm/valkey-official/values.yaml` не переопределены — действуют значения чарта по умолчанию.
- `redis_exporter`: у CloudPirates тег `v1.100.0-alpine@sha256:a6fbd5a676ba44e02261aec7796a8e3a8ac53868204133cbaf6d475bac73be77`, у остальных трёх — `v1.100.0@sha256:726d1dfe7f19aba7118541081a4991e367f6e6fda012756ab3cea3a3a9852ea9`. Это одна версия exporter в разных сборках; на движок Redis/Valkey она не влияет.

**Раскладка и память.** 18 подов разложились 6/6/6 по зонам, все `Running`, рестартов при установке нет.

**Функциональность.** `SET`/`GET`/`TTL`/`HSET`/`XADD` работают на всех четырёх вариантах, реплики читают запись мастера (`role:slave`, `master_link_status:up`), `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, `SENTINEL ckquorum` — 3 из 3 у всех Sentinel-вариантов, у valkey-operator `cluster_state:ok` и 16384 слота, у данных и Sentinel PDB с `maxUnavailable: 1`, у самого оператора — `minAvailable: 1`, а настоящий `kubectl drain` (сценарий `test_drain`) разбирает узел в пределах бюджета — результат в разделе «Плановое обслуживание: drain узла».

**Замер.** Две реплики CoreDNS — в `ru-central1-a` (`rc1a-redis-ohes`) и `ru-central1-f` (`rc1f-redis-yxyp`). Остановлены обе ВМ зоны `ru-central1-a` — `rc1a-redis-itin` и `rc1a-redis-ohes`. Отказ зоны A воспроизведён дважды: первый проход — при мастерах `redis-groundhog2k-2` и `valkey-official-0` в зоне A и двух мастерах шардов `valkey-operator` (`0-0-0` и `2-1-0`) в A (так сложилось после прошлых failover-тестов), второй — после возврата мастера шарда 2 в зону F через `CLUSTER FAILOVER`, когда у оператора снова было по одному мастеру на зону.

| Проход | `NotReady` обеих ВМ, с | ВМ `STOPPED`, с | ВМ `RUNNING`, с | Узлы `Ready`, с | Все 18 подов `Ready`, с | `Pending` max |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| первый | 11,6 | 35,3 | 82,7 | 161,8 | 265,2 | 6 |
| второй | 11,5 | 27,6 | 67,1 | 155,1 | 250,8 | 6 |

В обоих проходах шесть подов с зональными PVC оставались `Pending` с 11,6 с до возврата узлов — `redis-cloudpirates-2`, `redis-groundhog2k-2`, `valkey-official-0`, `valkey-official-sentinel-1`, `valkey-valkey-cluster-0-0-0` и `valkey-valkey-cluster-2-1-0`: планировщик не мог поставить их на четыре узла других зон (не совпадает node affinity тома и пода) и на два узла зоны A (непереносимые taint). После возврата узлов поды пересоздались с новыми IP, все 18 подов (данные, Sentinel и кластер оператора) стали `Ready` через 265,2 с в первом проходе и через 250,8 с во втором (около 4,2–4,4 минуты). Раскладка 1/1/1 у Helm-вариантов и по два пода на зону у оператора восстановилась.

| Вариант | Что было в `ru-central1-a` | Итог |
| --- | --- | --- |
| `redis-groundhog2k` | первый проход: мастер `redis-groundhog2k-2` и его Sentinel; второй — реплика `redis-groundhog2k-2` | В первом проходе failover на `redis-groundhog2k-0` в `ru-central1-f`: `+try-failover` на 8,0 с от T0, `+switch-master` на 16,4 с от T0; вернувшийся под с новым IP стал репликой. Во втором проходе мастер в `ru-central1-f` не менялся. После возврата отвечают 3 из 3 Sentinel, `ckquorum` — 3 из 3, но из-за смены IP пода устаревшие записи Sentinel подняли `num-other-sentinels` до 3 на двух подах ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)); `SENTINEL RESET redisha` на всех трёх подах вернул 2/2 |
| `redis-cloudpirates` | реплика `redis-cloudpirates-2` и её Sentinel | мастер `redis-cloudpirates-1` в `ru-central1-f` не менялся; в DNS-окне команды Sentinel висели или падали, `ckquorum` показывал `NOQUORUM`, после возврата 3 из 3 `OK`, под вернулся репликой |
| `valkey-official` | первый проход: мастер `valkey-official-0` и Sentinel `valkey-official-sentinel-1`; второй — реплика `valkey-official-0` | В первом проходе failover на `valkey-official-2` в `ru-central1-f`: `+try-failover` на 7,9 с от T0, `+switch-master` на 10,1 с от T0; команды Sentinel висели из-за DNS около 2,5 минуты, после возврата кворум 3 из 3, `valkey-official-0` вернулся репликой. Во втором проходе мастер не менялся, после возврата кворум 3 из 3 |
| `valkey-operator` | оба прохода: мастер шарда 0 `valkey-valkey-cluster-0-0-0` и реплика шарда 2 `valkey-valkey-cluster-2-1-0`; в первом проходе мастером шарда 2 был `2-1-0`, во втором — `2-0-0` | В первом проходе в A было два мастера из трёх (`0-0-0` и `2-1-0`), поэтому в отказе `cluster_state:fail` при `cluster_slots_assigned:16384` и `cluster_slots_fail:0`, после возврата `cluster_state:ok`, CR `Ready`/`ClusterHealthy`. После `CLUSTER FAILOVER` раскладка мастеров по зонам вернулась, во втором проходе шард 0 подхватила реплика `valkey-valkey-cluster-0-1-0` в `ru-central1-d` (форсированный failover принят на 10,1 с от T0), `cluster_state:ok` всё время, `cluster_slots_fail:0`; вернувшийся `0-0-0` стал репликой, мастера — `0-1-0` и `1-0-0` в D и `2-0-0` в F |

**DNS как причина, а не кворум.** В обоих проходах реплика CoreDNS в `ru-central1-a` (`rc1a-redis-ohes`) уходила вместе с зоной: её IP оставался в Endpoints сервиса `kube-dns` до возврата узла (в первом проходе `10.112.0.179` виден при старте (0 с) и убран к 136,0 с, новый под `10.112.0.252` добавился на 185,0 с и стал `Ready` на 213,0 с; во втором `10.112.0.252` виден при старте (0 с) и убран к 116,0 с, новый `10.112.0.209` — на 165,0 с и на 194,0 с). Sentinel у CloudPirates и официального чарта Valkey анонсирует себя и мастер по FQDN, разрешение имени шло на мёртвый адрес, и каждый вызов `getaddrinfo` блокировал поток Sentinel примерно на 20 с. Отсюда в окне висящие и падающие команды Sentinel, `ckquorum` `NOQUORUM` у CloudPirates и 0–1 из 3 отвечавших Sentinel у официального чарта Valkey, затем кворум вернулся к 3 из 3. `dnsConfig` (`timeout: 1`, `attempts: 2`, `ndots: 2`) у CloudPirates ограничивает один запрос примерно двумя секундами, но окно задаёт время удаления мёртвого endpoint. У groundhog2k адреса заданы IP, его DNS не затронул — но кворум подводит устаревший список Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)). Практический вывод: для Sentinel-вариантов с FQDN смотрите не только на кворум, но и на DNS — при отказе зоны окно недоступности Sentinel длится, пока Kubernetes не уберёт мёртвый endpoint.

**Мастер `redis-cloudpirates` в упавшей зоне (issue [#230](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/230)).** В прежних проходах мастер `redis-cloudpirates` оставался в живой зоне, и время `+switch-master` при отказе зоны с мастером не было измерено. Сделаны два полных прохода с мастером в останавливаемой зоне: `ru-central1-f` (`redis-cloudpirates-1`, пасс 2) и `ru-central1-a` (`redis-cloudpirates-2`, пасс 3; мастер переведён в A через `replica-priority` и `SENTINEL FAILOVER`). В обоих проходах остановлены обе ВМ зоны, запись шла из пода в живой зоне через `WAIT 1`, Sentinel-логи снимались потоком.

| Проход | Зона, мастер до T0 | `+try-failover`, с | `+switch-master` на живых, с | `+switch-master` лидера, с | Новый мастер | `NotReady` обеих ВМ, с | ВМ `RUNNING`, с | Узлы `Ready`, с | Все поды `Ready`, с |
| --- | --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: |
| 2 | F, `redis-cloudpirates-1` | 6,08 | 7,20 | 7,73 | `redis-cloudpirates-0` в D | 13,3 | 97,1 | 170,4 | 233,6 |
| 3 | A, `redis-cloudpirates-2` | 6,92 | 8,09 | 9,10 | `redis-cloudpirates-0` в D | 13,1 | 295,6 | 371,7 | 458,4 |

В обоих проходах `+promoted-slave` зафиксирован на 7,17 и 7,99 с, `+failover-end` — на 7,73 и 9,10 с. `max_pending: 4` (поды с зональными PVC), API `/healthz` не отказывал ни разу. Под мастера вернулся репликой, после возврата все 12 подов `Ready`, у трёх Sentinel `ckquorum` — `OK 3 usable Sentinels`, мастер `redis-cloudpirates-0` в `ru-central1-d`.

DNS-окно и кворум различались из-за времени удаления мёртвого endpoint CoreDNS из `kube-dns`:

| Проход | Мёртвый endpoint CoreDNS | Удалён из `kube-dns`, с | Первый `NOQUORUM`, с | `OK 2 usable`, с | Все три `OK 3 usable`, с |
| --- | --- | ---: | ---: | ---: | ---: |
| 2 (F) | `10.112.4.251` | 160,0 | 32,2 | 168,6–172,9 | 213,3 |
| 3 (A) | `10.112.1.253` | 306,0 | 20,5 | 327,9 | 446,2 |

Пока мёртвый endpoint был в Endpoints, команды Sentinel висели или падали по таймауту пробы, живой Sentinel показывал `NOQUORUM 1 usable Sentinels`, затем `OK 2 usable Sentinels`; после удаления адреса кворум вернулся к 3 из 3 (в пассе 3 — уже после возврата узла и подов). Записано 526 подтверждённых и 962 подтверждённых записей в пассах 2 и 3, все найдены после восстановления (`writes_lost: 0`), ошибки writer — только обрывы соединения (`connection=45` и `connection=88`). Был ещё предварительный пасс 1 в `ru-central1-a`: 693/693 записи, 0 потерь, все поды `Ready` через 270,1 с, но лог лидера `+try-failover` не попал в поток; в таблицы взяты полные пассы 2 и 3.

Отдельный FQDN-прогон `redis-groundhog2k` (`haMode.useDnsNames: true`) и сравнение DNS-матрицы без `dnsConfig` и с ним — в [docs/groundhog2k-fqdn.md](groundhog2k-fqdn.md).
