# Redis и Valkey в Kubernetes: отказоустойчивость и замеры

## Введение

В этой статье тестируются решения для запуска [Redis](https://github.com/redis/redis) и [Valkey](https://github.com/valkey-io/valkey) в Kubernetes на отказоустойчивость. Рассматриваются три Helm-чарта — community-чарты [groundhog2k/redis 2.5.6](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates/redis 0.42.11](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) плюс официальный чарт [valkey/valkey 1.1.1](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — и [оператор valkey-io](https://github.com/valkey-io/valkey-operator) для Valkey в кластерном режиме. Terraform поднимает управляемый кластер в Yandex Cloud, а четыре варианта разворачиваются Helm-чартами и оператором одновременно на одних и тех же узлах, и дальше каждый проходит одинаковые проверки: отказ мастера, узла и зоны, плановое обслуживание. Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версий, потреблению ресурсов, пропускной способности и задержкам, ограничениям при эксплуатации.

## Что разворачивается

Четыре варианта делятся на два семейства. В первом (три Helm-чарта) данные реплицируются, а мастера выбирает Sentinel: у [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он запущен сайдкаром в поде с данными, у [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — отдельными подами. Во втором ([оператор Valkey](https://github.com/valkey-io/valkey-operator)) Sentinel нет вообще: это кластерный режим, где три шарда разложены по узлам, а отказоустойчивость даёт реплика внутри шарда.

На схеме ниже — режим, версия, число подов и их размещение по зонам; под оператора в подсчёт не входит. Во всех четырёх вариантах явно включены AOF (`appendonly yes`, `appendfsync everysec`), `redis_exporter` и класс хранения `yc-network-ssd`. При отказе зоны под с зональным PVC другой узел не подхватывает: замена остаётся в `Pending`, пока узел не вернётся.

![Размещение подов по зонам](docs/placement.svg)

У Helm-вариантов поды разложены 1/1/1 по зонам (`topologySpreadConstraints`), у `redis-groundhog2k` и `redis-cloudpirates` Sentinel — сайдкар в поде данных, у `valkey-official` — отдельные поды. У `valkey-operator` `scheduling.zone.pinning` раздаёт мастеров шардов по зонам a/d/f, а реплику каждого шарда — в соседнюю зону. Поды самого оператора (2 реплики в namespace `valkey-operator`) на схеме не показаны.

### Выбор между Sentinel или кластерный режим

**Sentinel нужен**, когда данные и запись помещаются на один узел, а нужна привычная семантика одного пространства ключей: `MULTI`, Lua по нескольким ключам, `SCAN` по всему набору, несколько логических баз. **Кластерный режим нужен**, когда данные или запись не влезают в один узел — взамен остаются только `db0`, мультиключевые операции по хеш-тегам в одном слоте и cluster-aware клиент.

![Сравнение схем: репликация + Sentinel и кластер](docs/compare.svg)

**Когда `valkey-operator` выигрывает, а когда нет?**

Он выигрывает по суммарной пропускной способности на нескольких шардах, когда нагрузка хорошо шардируется: в `pipeline-64b` это 2,5× по SET и 1,7× по GET к лучшему Sentinel-варианту (`redis-groundhog2k`, 322,35 против 130,13 тыс/с и 906,1 против 543,6 тыс/с), в `saturation-1kb` — 2,5× по GET (348,7 против 139,3 тыс/с). В `saturation-1kb` отношение SET 2,7× (6,42 против 2,37 тыс/с), но этот профиль не про запись: пайплайн записи там 2×2 против 6×4 у одиночного клиента, поэтому с write-профилями его не сравнивают. `saturation-1kb` — это предел пропускной способности: два клиента из разных зон одновременно нагружают мастер, поэтому замер упирается в мастер и сеть, а не в один клиент. Он проигрывает в пересчёте на один шард (на 64 Б около 107 тыс. SET и 302 тыс. GET против 130,13 и 543,6 тыс. у `redis-groundhog2k`, то есть −17 % по SET и −44 % по GET), при горячих ключах и мультиключевых операциях, а также по времени переключения (9,2 с против 3,2–6,7 с у Sentinel-схем), возврату после `uncordon` (до 9,9 с против 6,0–6,4 с) и задержке `latency-1kb` p99 в таблице (8,2 против 3,8 мс у `redis-groundhog2k`), хотя `latency-1kb`, в отличие от `saturation-1kb`, — один клиент без пайплайна: профиль меряет задержку без очереди, и его цифры определяет RTT между зонами, а не движок (в таблице сумма по трём шардам, серверная p99 — единицы-десятки микросекунд).

## Стенд

Как поднять стенд и получить kubeconfig — в [docs/stand.md](docs/stand.md).

![Стенд: сеть, зоны и точки входа](docs/stand.svg)

## Установка вариантов

Все рабочие нагрузки ставятся в namespace `redis-valkey-lab` (оператор `valkey-io` — в `valkey-operator`). Конфигурации лежат в репозитории:

- `redis-groundhog2k` — чарт [groundhog2k/redis 2.5.6](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis), values: [helm/redis-groundhog2k/values.yaml](helm/redis-groundhog2k/values.yaml)
- `redis-cloudpirates` — чарт [CloudPirates/redis 0.42.11](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis), values: [helm/redis-cloudpirates/values.yaml](helm/redis-cloudpirates/values.yaml)
- `valkey-official` — чарт [valkey/valkey 1.1.1](https://github.com/valkey-io/valkey-helm/tree/main/valkey), values: [helm/valkey-official/values.yaml](helm/valkey-official/values.yaml)
- `valkey-operator` — чарт [valkey/valkey-operator 0.10.1](https://github.com/valkey-io/valkey-operator), values: [helm/valkey-operator/values.yaml](helm/valkey-operator/values.yaml)
- CR `ValkeyCluster` — манифест: [operators/valkey/valkey-cluster.yaml](operators/valkey/valkey-cluster.yaml)
- `node-local-dns` — платформенный аддон [lablabs/node-local-dns 2.1.0](https://github.com/lablabs/k8s-nodelocaldns-helm) в `kube-system` с `config.cilium`, values: [helm/node-local-dns/values.yaml](helm/node-local-dns/values.yaml); команда установки — в [docs/stand.md](docs/stand.md#nodelocal-dnscache)

## Мониторинг: VictoriaMetrics, Grafana и Traefik

Установка VictoriaMetrics K8s Stack, Traefik, Grafana, скрейпов и дашборда — в [docs/monitoring.md](docs/monitoring.md).

## Сценарии сравнения

Автоматизация проверок и устройство сценариев описаны в [e2e/README.md](e2e/README.md) и [e2e/DESIGN.md](e2e/DESIGN.md). Полные команды, таблицы замеров и разбор отказов вынесены в [docs/failover.md](docs/failover.md).

### Отказоустойчивость

Отказ пода, узла, зоны и сети — разные события, и данные с кворумом переживают их по-разному. Сводная таблица ожидаемого поведения — в [docs/failover.md](docs/failover.md).

#### Отказ мастера

Проверялось, как быстро выбирается новый мастер и проходит первая подтверждённая запись при потере пода мастера. Тест (`test_failover`) удаляет под текущего мастера и непрерывно пишет с подтверждением `WAIT N` (по всем репликам варианта); по этому же потоку записей после отказа сверяется, потеряна ли какая-нибудь подтверждённая запись.

![Отказ мастера: новый мастер и первая подтверждённая запись](docs/failover-master.svg)

Полный замер e2e по вариантам в текущем FQDN-профиле (`20261228-final-nondestructive`, у `redis-groundhog2k` включён `haMode.useDnsNames: true`): время нового мастера считается от удаления пода, время первой записи — от обнаружения мастера; `WAIT N` показывает, от скольких реплик `WAIT` получил ответ. У Sentinel-схем `WAIT 2` подтверждает запись на всех репликах: после удаления пода мастера одна реплика остаётся, а вторая — пересозданный под, поэтому `t_first_write_s` фактически ждёт его возврата и ресинхронизации. Сумма времени нового мастера и первой подтверждённой записи — 16,5–23,0 с у всех четырёх вариантов.

![Полный замер e2e: новый мастер и первая подтверждённая запись](docs/failover-master-table.svg)

**Вывод:** все четыре варианта переживают отказ мастера — новый мастер появляется за 3,2–6,7 с у Sentinel-схем и за 9,2 с у `valkey-operator`, первая запись, подтверждённая всеми репликами через `WAIT N`, проходит за 8,6–19,8 с от обнаружения мастера (быстрее у `valkey-operator`, медленнее у `redis-cloudpirates`). Это время до подтверждения репликами, а не до первого `SET` в нового мастера; у Sentinel-схем `WAIT 2` включает возврат и ресинхронизацию пересозданного пода. Подтверждённых записей не потеряно ни у одного варианта (0 у всех четырёх, подтверждено 928–1597 записей на вариант). Подробности, таблица потерь и команды — в [docs/failover-master.md](docs/failover-master.md#отказ-мастера).

#### Отказ узла

Проверялось поведение при потере одной ВМ с узлом Kubernetes (kubelet, поды и отсоединение зональных дисков), когда второй узел в той же зоне остаётся жив. Тест останавливает ВМ через `yc compute instance stop` и отслеживает переход узла в `NotReady`, переезд подов и переключение мастеров.

![Отказ узла: поды переезжают на второй узел своей зоны](docs/node-failure.svg)

**Вывод:** в текущем FQDN-профиле двухшаговый замер по методике #257 (`20261229-issue258-node-failure-2`, зона `ru-central1-f`, без реплик CoreDNS на останавливаемых ВМ) прошли все четыре варианта. Узел становился `NotReady` через 7,7–9,1 с и возвращался в `Ready` через 236–240 с от T0, затронутые поды переезжали на второй узел своей зоны и становились `Ready` за 70,9–106,5 с (раньше возврата ВМ; задержка `Multi-Attach` 10,5–13,2 с). Мастер Sentinel-схем переключался за 8,6–9,9 с (`redis-cloudpirates` — 8,6 с, `redis-groundhog2k` — 9,9 с, `valkey-official` — 9,4 с; `+switch-master` 8,9–10,0 с), `valkey-operator` принял failover шарда 1 за 12,2 с; подтверждённые записи не потеряны ни у одного варианта (`writes_lost=0`), запись возобновилась за 61,5–97,5 с, у Sentinel кворум вернулся к `OK 3 usable`, у `valkey-operator` — `cluster_state:ok` и слоты 16384/0. У `redis-groundhog2k` в FQDN-режиме после возврата в списках Sentinel только FQDN и нет старых IP; исторический IP-профиль давал устаревшие записи Sentinel ([redis/redis#6194](https://github.com/redis/redis/issues/6194), [redis/redis#2284](https://github.com/redis/redis/issues/2284), [groundhog2k/helm-charts#1640](https://github.com/groundhog2k/helm-charts/issues/1640)). Отдельный замер issue [#253](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/253) с репликой CoreDNS на остановленной ВМ: мастер переключился за 14,2 с, под вернулся в `Ready` на втором узле зоны с новым IP, кворум восстановился, у всех трёх Sentinel только FQDN; мёртвый endpoint CoreDNS дал зависания event loop 6,0 и 2,0 с и `tilt` 30 с уже после failover. Методика, таблицы и хронология — в [docs/node-failure.md](docs/node-failure.md).

#### Отказ зоны

Проверялось, переживают ли варианты полную потерю одной зоны доступности, где не остаётся живых узлов для переезда подов с зональными PVC. Тест останавливает обе ВМ зоны (в историческом прогоне — `ru-central1-a`, два прохода с разным размещением мастеров; в отдельном FQDN-прогоне `redis-groundhog2k` — `ru-central1-f` с мастером) и фиксирует `Pending`, переключение мастеров, состояние кворума/слотов и время возврата.

При отказе зоны проявляются такие проблемы: поды с зональными PVC висят в `Pending` до возврата узлов; Sentinel-мастера переключаются; `valkey-operator` сохраняет `cluster_state:ok` при одном мастере в упавшей зоне и уходит в `cluster_state:fail` при двух; у FQDN-вариантов Sentinel блокируется на мёртвом endpoint CoreDNS; у `redis-groundhog2k` в историческом IP-профиле росли `num-other-sentinels`. Эти проблемы разобраны ниже, подробности и таблицы — в [docs/zone-failure.md](docs/zone-failure.md).

**Вывод:** мастер `redis-cloudpirates`, находившийся в упавшей зоне, переключается на живой под за 7,2–8,1 с от T0 (`+try-failover` за 6,1–6,9 с), все поды возвращаются за 234–458 с, подтверждённые записи не потеряны. Пока Kubernetes не уберёт мёртвый endpoint CoreDNS, команды Sentinel висят или падают, а `ckquorum` показывает `NOQUORUM 1 usable` или `OK 2 usable`; после удаления endpoint кворум возвращается к 3 из 3. В текущем FQDN-режиме `redis-groundhog2k` (`haMode.useDnsNames: true`, включён в values; отдельный замер — issue #240, зона F с мастером) новый мастер `redis-groundhog2k-0` в D появился за 13,5 с от T0 (`+try-failover` на 7,04 с, `+failover-end`/`+switch-master` на 13,49–13,50 с), все поды вернулись в `Ready` через 231,4 с, устаревшие записи Sentinel после одноразового `SENTINEL RESET redisha` не накапливаются, но появляется та же DNS-зависимость; с `WAIT 1` подтверждено 975 записей из 979 попыток и потеряно 4 (seq 112–115) — для RPO=0 нужен `WAIT` по всем репликам. Подробности — в [docs/groundhog2k-fqdn.md](docs/groundhog2k-fqdn.md).

#### Возврат мастера шарда valkey-operator после failover

`valkey-operator` не возвращает мастера шарда на прежний под сам: `scheduling.zone.pinning` задаёт зону поду при создании, а не текущую роль мастера. После прошлого отказа узла `rc1f-redis-udev` в зоне F мастер шарда 2 остался на реплике `2-1-0` в `ru-central1-a` вместо `2-0-0` в `ru-central1-f`. При отказе зоны A в ней оказались два мастера из трёх — раскладка 2/1/0, и кластер ушёл в `cluster_state:fail`, хотя слотов не потерял (`cluster_slots_assigned:16384`, `cluster_slots_fail:0`). Вернуть раскладку 1/1/1 можно было только вручную, через `CLUSTER FAILOVER`.

![valkey-operator: отказ зоны F — мастер шарда 2 перешёл на 2-1-0 в зоне A](docs/zone-failure-shards-origin.svg)

Пока зона F недоступна, мастер M2 в `Pending`; реплика в A стала мастером шарда 2. В зоне А мастеров стало 2.

![valkey-operator: почему два мастера шардов после восстановления зоны — раскладка 2/1/0](docs/zone-failure-shards-before.svg)

Параметр `scheduling.zone.pinning` задаёт зону поду при создании, но он НЕ перебалансирует мастера при смене мастера.

![valkey-operator: 2 мастера оказались в упавшей зоне A и недоступны](docs/zone-failure-shards-fail.svg)

Реплики 0-1-0 и 2-0-0 живы, но без большинства мастеров повыситься не могут. Во время отказа A получается статус `cluster_state:fail`. Слоты шардов 0 и 2 не обслуживаются.

Эта проблема исправлена в [#311](https://github.com/valkey-io/valkey-operator/issues/311) (закрыт в PR [#617](https://github.com/valkey-io/valkey-operator/pull/617)) и он вошёл в [v1.0.0-rc1](https://github.com/valkey-io/valkey-operator/releases/tag/v1.0.0-rc1) от 16 декабря 2026. В нём появился failback — как раз то, чего не хватало для постоянной раскладки мастеров по зонам:

- в новом API `valkey.io/v1beta1` есть блок `failover.failback`: `mode: Enabled` и `quietPeriodSeconds` (по умолчанию 300 с). По умолчанию failback выключен — включается явно ([документация v1.0.0-rc1](https://github.com/valkey-io/valkey-operator/blob/v1.0.0-rc1/docs/valkeycluster.md#failback));
- возврат делается штатным `CLUSTER FAILOVER` на `node-index=0`, когда тот `Ready`, синхронизирован с мастером и шард стабилен. В нашем стенде это вернуло бы мастера шарда 2 на `2-0-0` в зону F, а шарда 0 — на `0-0-0` в зону A, то есть восстановило бы 1/1/1 без ручного вмешательства.

Сейчас стенд ставит Helm-чарт `valkey-operator` 0.10.1 с оператором v0.10.0, где failback ещё нет; `v1.0.0-rc1` — prerelease, и 1.0 CRD пока не поставляется Helm-чартом.

#### Плановое обслуживание: drain узла

Проверялось, укладывается ли плановое обслуживание узла в бюджет PDB и возвращаются ли варианты в здоровое состояние после `uncordon`. Тест (`test_drain`) по очереди выполняет `kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` на всех шести узлах, затем `kubectl uncordon`.

**Вывод:** в историческом IP-профиле на шести узлах все drain прошли без таймаута за 8,8–63,5 с (поды переезжали на второй узел своей зоны), три варианта сохраняли здоровье на всех шести узлах, а `redis-groundhog2k` терял кворум после серии смен IP ([redis/redis#6194](https://github.com/redis/redis/issues/6194), [redis/redis#2284](https://github.com/redis/redis/issues/2284), [groundhog2k/helm-charts#1640](https://github.com/groundhog2k/helm-charts/issues/1640)) — его возвращал только `SENTINEL RESET redisha`. В текущем профиле с `haMode.useDnsNames: true` прогон `20261228-final-drain` прошёл у всех четырёх вариантов: `healthy_after_drain=true` на всех шести узлах, `restored=true`, максимальное восстановление после `uncordon` 6,0–9,9 с; один drain (`rc1d-redis-epuf`) упёрся в таймаут 120 с из-за подов vmselect и `valkey-valkey-cluster-0-1-0`, но здоровье и восстановление вариантов не пострадали. Таблицы — в [docs/drain.md](docs/drain.md).

#### Потеря сети между зонами

Для моделирования потери связи между зонами при живых узлах используется [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) 2.8.10; он запускается после замеров производительности, чтобы не влиять на них. Установка и уборка — в [chaos/README.md](chaos/README.md), значения Helm — в [chaos/values.yaml](chaos/values.yaml).

Проверялось поведение вариантов при сетевом разрыве между одной зоной и остальными, когда сами узлы и диски остаются живы. Тест (`test_network_partition` через Chaos Mesh `NetworkChaos`) в режиме `partition` даёт полный DROP в обе стороны на 60 с, записывая из подов-проб в каждой зоне.

![Потеря сети между зонами: DROP в обе стороны через Chaos Mesh NetworkChaos](docs/network-partition.svg)

**Что показал прогон (текущий профиль, `20261228-final-network-partition`):**

- 2 из 3 Sentinel в живых зонах выбирают нового мастера за 1,1 с. Потерь данных нет.

**Вывод:** в текущем прогоне подтверждённых записей не потеряно ни у одного из четырёх вариантов (`writes_lost: 0`), после снятия правил восстанавливаются репликация, здоровье, кворум у Sentinel и слоты у `valkey-operator`; у Sentinel кратковременно видны 2 мастера (split-brain в изоляции), у `valkey-operator` при изоляции большинства мастеров возникает `cluster_state:fail`. Методика запуска, таблицы и исторические прогоны в IP-профиле — в [docs/network-partition.md](docs/network-partition.md).

#### Деградация сети между зонами

Проверялось поведение вариантов при деградации канала между одной зоной и остальными, когда сами узлы и диски остаются живы. Тест (`test_network_partition` через Chaos Mesh `NetworkChaos`) в режиме `network_degradation` добавляет задержку 150 мс, джиттер 50 мс и потери 10 % на 60 с, записывая из подов-проб в каждой зоне.

![Деградация сети между зонами: netem 150 мс, джиттер 50 мс, потери 10 %](docs/network-degradation.svg)

**Что показал прогон:**

- мастер не менялся, `masters_max: 1`, split-brain не наблюдался;
- запись в окне подтверждается: первая запись через 0,1–1,1 с;
- `writes_lost: 0`; ошибки writer — в основном таймауты `redis-cli`;
- репликация восстанавливается за 1,1 с после снятия правил;

В историческом IP-профиле отдельный прогон с тем же окном 60 с и задержкой 150 мс + джиттер 50 мс, но потерями 50 % (для `valkey-official` дополнительно 80 %) проверил, что Sentinel переключает мастера, когда канал хуже порога `down-after-milliseconds 5000`: `redis-cloudpirates` и `redis-groundhog2k` переключились за 12,4–12,5 с, `valkey-official` при 50 % не переключился, а при 80 % переключился за 12,3 с. `writes_lost: 0`, `masters_max: 2` при переключении.

**Вывод:** при 150 мс и потерях 10 % мастер не менялся, split-brain не наблюдался, у `valkey-operator` `cluster_fail_seen: false` и `slots_fail_max: 0`, `writes_lost: 0` у всех четырёх вариантов; репликация восстанавливается за 1,1 с после снятия правил. В историческом прогоне порога #232 при потерях 50–80 % все три Sentinel-варианта переключали мастера за 12,3–12,5 с, что близко к верхней границе полного DROP; порог задаёт `down-after-milliseconds 5000`. Подробности — в [docs/network-partition.md](docs/network-partition.md).

### Зависший IP реплики CoreDNS в Endpoints kube-dns

Проверялось, сколько живёт неотвечающий IP пода CoreDNS в Endpoints `kube-dns` и почему окно бывает коротким и длинным. Пять повторов `zone` для `redis-cloudpirates` без NodeLocal на узле: под CoreDNS опрашивали напрямую по его IP мимо сервиса `kube-dns` из пода в `ru-central1-f` каждые 0,2 с (таймаут 0,5 с), параллельно каждые 0,5 с читали `subsets[].addresses` и `notReadyAddresses` сервиса `kube-dns`, раз в секунду — условие `Ready` и taint-и узла.

![DNS-путь пода и мёртвый endpoint CoreDNS](docs/dns-path.svg)

Короткое DNS-окно 14–43 с — случайные попадания пробы на живую реплику до удаления endpoint: между успехами остаются таймауты. В длинной ячейке `plain r2` с 16 до 306 с не проходил даже шаг Sentinel: его поток блокировался синхронным DNS-разрешением мёртвого имени. В ячейке `dns` (CoreDNS `scale 0` на 180 с) endpoint удаляется за 0,6 с, CoreDNS ready через 33,6–36,9 с, окно 215,3–216,5 с.

![Sentinel с FQDN-адресами и мёртвый endpoint CoreDNS](docs/dns-fqdn.svg)

У FQDN-вариантов `redis-cloudpirates`, `valkey-official` и `redis-groundhog2k` (в текущем профиле у всех троих анонс по FQDN: у groundhog2k включён `haMode.useDnsNames: true`) два живых Sentinel из трёх формально составляют большинство и могут собрать кворум, но при отказе зоны с репликой CoreDNS их поток блокируется в `getaddrinfo` на мёртвом IP в `Endpoints` `kube-dns`: каждый новый DNS-запрос может попасть на неотвечающий backend. У `redis-cloudpirates` `dnsConfig` (`timeout: 1`, `attempts: 2`) ограничивает один запрос примерно 2 с, у `valkey-official` без него — примерно 20 с, а у `redis-groundhog2k` без `dnsConfig` остаются опции резолвера по умолчанию (`ndots:5`); поэтому в окне отказа команды Sentinel висят или падают, `ckquorum` показывает `NOQUORUM`, а у `valkey-official` отвечают 0–1 Sentinel из 3. Причина не в числе живых Sentinel, а в DNS-зависимости: после удаления мёртвого endpoint кворум возвращается к 3 из 3 ([docs/zone-failure.md](docs/zone-failure.md)). В историческом IP-профиле `redis-groundhog2k` адреса были IP, DNS его не задевал, но кворум подводил устаревший список Sentinel; в текущем FQDN-профиле после одноразового `SENTINEL RESET redisha` при миграции старые IP не накапливаются — вместо этого появляется та же DNS-зависимость ([docs/groundhog2k-fqdn.md](docs/groundhog2k-fqdn.md)).

![Почему окно бывает и коротким, и длинным: таймлайн](docs/dns-window.svg)

**Вывод:** IP неотвечающего пода CoreDNS остаётся в готовых `addresses` `kube-dns` 148,7–297,4 с после последнего ответа (и не попадает в `notReadyAddresses`) из-за бага Kubernetes при переходе узла `Ready=False -> Unknown` ([#112733](https://github.com/kubernetes/kubernetes/issues/112733), [#109998](https://github.com/kubernetes/kubernetes/issues/109998)); узел проходит `Ready=False` через 3,5–7,8 с, `Unknown` через 63,9–66,5 с, а адрес убирается через 300 с toleration или одновременно с ранним возвратом узла. Разброс «короткое/длинное окно» вызван попаданием пробы на живую или мёртвую реплику: короткое окно — первый успех до удаления endpoint, длинное — восстановление после его удаления.

Все таблицы и разбор — в [docs/dns-coredns.md](docs/dns-coredns.md).

### NodeLocal DNS и окно недоступности Sentinel при отказе узла с репликой CoreDNS

Проверялось, сокращает ли установка NodeLocal DNSCache окно недоступности Sentinel при отказе узла с репликой CoreDNS или при полном отказе CoreDNS. Исторические замеры issue [#123](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/123), [#187](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/187) и [#243](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/243) выполнены до перевода стенда на постоянный LRP и оставлены как история: `redis-cloudpirates` проверялся в ячейках `dns` (`CoreDNS scale 0` на 180 с) и `zone` (остановка узла с репликой CoreDNS) с NodeLocal DNSCache 1.26.4 и без него, затем 20 повторов `zone`.

Сейчас NodeLocal DNSCache 1.23.0 ставится в `kube-system` постоянно Helm-чартом [lablabs/node-local-dns 2.1.0](https://github.com/lablabs/k8s-nodelocaldns-helm) с values [helm/node-local-dns/values.yaml](helm/node-local-dns/values.yaml) и `config.cilium`. CiliumLocalRedirectPolicy `node-local-dns` перехватывает трафик подов к ClusterIP `kube-dns` (`10.96.0.2:53`) и направляет его в под NodeLocal на том же узле, поэтому `resolv.conf` подов остаётся штатным (`nameserver 10.96.0.2`). Имена `cluster.local` и обратные зоны `in-addr.arpa`, `ip6.arpa` NodeLocal пересылает в созданный чартом сервис `kube-dns-upstream` с подами CoreDNS, остальные — на upstream-серверы узла. DNS-матрица (`test_dns_matrix`) измеряет только этот постоянный тракт: ячейка действительна, когда у пробных подов штатный nameserver, активный `getent` проходит, а счётчики кэша растут и у NodeLocal, и у CoreDNS. Команда установки — в [docs/stand.md](docs/stand.md#nodelocal-dnscache).

В историческом замере #243 Cilium в стенде снят только на чтение: `ya-cilium:v1.15.10-423fe2bf-ead26110`, `kube-proxy-replacement: strict` (в v1.15.10 устаревший синоним `true`), `routing-mode: tunnel`, `tunnel-protocol: vxlan`; DaemonSet `kube-proxy` отсутствует, `cilium-config` под меткой `addonmanager.kubernetes.io/mode: Reconcile`, CRD `CiliumNodeConfig` и `CiliumLocalRedirectPolicy` есть; `kubectl auth can-i` на правку отвечает `yes`. В обычном `ClusterFirst` поды ходят на `kube-dns` (`10.96.0.2`), и Cilium DNAT-ит сервис сразу в поды CoreDNS мимо NodeLocal — поэтому в замерах #123/#187 NodeLocal не участвовал. В #243 подам `redis-cloudpirates` на время ячейки задавались `dnsPolicy: None` и `dnsConfig.nameservers: [169.254.20.10]` с сохранением `searches`/`options`; перехват подтверждён `resolv.conf` (все пробные поды — `169.254.20.10`), активным `getent`, приростом счётчиков NodeLocal (49053 запроса в `dns`, 17297 в `zone`) и CoreDNS, а также сервисом `kube-dns-upstream` в карте Cilium.

**Вывод:** в исторических замерах при `dns` окно 210,8 с с NodeLocal против 213,9 с без него, кворум 3 из 3, endpoint удалён за 0,3/0,2 с, CoreDNS готов через 35,0/33,9 с — NodeLocal был в тракте, но полный отказ CoreDNS не сокращал. При `zone` один повтор на `rc1a-redis-asuk` дал 0,0 с с NodeLocal против 10,2 с без него, однако время жизни мёртвого endpoint (290,0 против 293,1 с) и готовность CoreDNS (343,2 против 341,9 с) совпадают, а разброс 5–297 с известен по #187, поэтому эффект NodeLocal не доказан. Причина долгих окон — IP мёртвой реплики CoreDNS в Endpoints `kube-dns`; NodeLocal снижает нагрузку на CoreDNS и маскирует короткие сбои в пределах TTL, но не убирает этот IP.

Все таблицы и разбор — в [docs/dns-nodelocal.md](docs/dns-nodelocal.md).

### FQDN-режим redis-groundhog2k: `haMode.useDnsNames`

Проверялось, лечит ли `haMode.useDnsNames: true` у `redis-groundhog2k` устаревшие записи Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77), upstream [#1640](https://github.com/groundhog2k/helm-charts/issues/1640)) и какую цену добавляет DNS-зависимость. Сейчас `haMode.useDnsNames: true` включён в [helm/redis-groundhog2k/values.yaml](helm/redis-groundhog2k/values.yaml) по умолчанию (PR [#252](https://github.com/patsevanton/k8s-redis-valkey-lab/pull/252)), и основные замеры сравнения в FQDN-профиле пересняты в issue [#258](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/258); прежние замеры с анонсом по IP оставлены в документации как исторические и явно помечены. Отдельные FQDN-эксперименты с `dnsConfig` и отказом зоны — в issue [#240](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/240) и [docs/groundhog2k-fqdn.md](docs/groundhog2k-fqdn.md).

В `helm template` и в подах `replica-announce-ip`, `SENTINEL announce-ip`, адрес мастера и записи `SENTINEL sentinels redisha` — FQDN. В текущем FQDN-профиле (issue #258) `test_failover` (`20261228-final-nondestructive`) дал мастеру 4,3 с, первой подтверждённой записи 12,2 с и 0 потерянных записей; `test_drain` (`20261228-final-drain`) сохранил здоровье на всех шести узлах; `partition` и `degradation` (`20261228-final-network-partition`) прошли с `writes_lost: 0`, подтверждено 1403 и 957 записей; `test_coexistence` (`20261228-final-coexistence-redis-groundhog2k`) подтвердил изоляцию двух копий, метрики 6 из 6 и нового мастера за 3,9 с. В свежем замере производительности FQDN-профиля (`20261229-issue258-performance-clean`, все 36 ячеек прошли) `redis-groundhog2k` быстрее `redis-cloudpirates` на `pipeline-64b` (130,13 против 103,20 тыс. SET и 543,6 против 478,4 тыс. GET) и `mixed-1kb` (7,26 против 4,00 тыс. SET и 137,7 против 124,6 тыс. GET), а GET p99 ниже (3,7–4,4 против 7,0–7,5 мс). После одноразового `SENTINEL RESET redisha` при переходе с IP на FQDN шесть пересозданий подов, drain, сеть, сосуществование и отдельный отказ зоны не оставили старых IP: `num-other-sentinels` остаётся 2, `ckquorum` — `OK 3 usable Sentinels`. В отдельном отказе зоны #240 с мастером в остановленной зоне 4 из 975 записей, подтверждённых через `WAIT 1`, потерялись: `WAIT 1` подтверждает запись на одной реплике, а Sentinel поднял вторую; со `WAIT 2` потерь нет.

В двухшаговом `test_node_failure` FQDN-профиля (`20261229-issue258-node-failure-2`, зона `ru-central1-f`, без реплики CoreDNS на остановленных ВМ) `redis-groundhog2k` пережил остановку узла с мастером: мастер сменился за 9,9 с, под стал `Ready` за 106,5 с, потеряно 0 подтверждённых записей, после возврата у всех трёх Sentinel только FQDN и `ckquorum` — `OK 3 usable Sentinels`.

DNS-матрица в FQDN-режиме: при полном отключении CoreDNS на 180 с окно 213,8–214,3 с без и с `dnsConfig` (`timeout: 1`, `attempts: 2`, `ndots: 2`) — его задаёт пауза и возврат CoreDNS; `dnsConfig` сокращает худший случай одного вызова Sentinel с 5,008 до 1,182 с (без него один из 59 вызовов не уложился в 5 с). При остановке узла с репликой CoreDNS без `dnsConfig` окно 195,2 с (узел вернулся через 213 с, мастер был в другой зоне), с `dnsConfig` — 25,8 с по метрике «первый отказ → первый успех», хотя отдельные отказы продолжались до 113,6 с; в прогоне с `dnsConfig` остановленный узел был ещё и мастером, поэтому мастер переключился за 12,0 с, кворум падал до 1, а к 157 с вернулся к `OK 3 usable`. `dnsConfig` не убирает зависание на мёртвом endpoint, пока Kubernetes держит его в Endpoints. Отдельный отказ узла с подом-мастером и репликой CoreDNS без `dnsConfig` (issue [#253](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/253)): мастер переключился за 14,2 с, под стал `Ready` на втором узле зоны к 104,3 с, кворум вернулся к `OK 3 usable` к 112,4 с, у всех трёх Sentinel только FQDN; мёртвый IP CoreDNS оставался в Endpoints до возврата узла (232,7 с от T0) и дал зависания event loop 6,0 и 2,0 с и `tilt` 30 с, но не задержал failover.

**Вывод:** `haMode.useDnsNames: true` (включён в values.yaml; после одноразового `SENTINEL RESET redisha` при миграции с IP-профиля) снимает проблему устаревших записей Sentinel, но добавляет DNS-зависимость Sentinel на время жизни мёртвого endpoint CoreDNS; у groundhog2k 2.5.6 нет значения `dnsConfig`, его задают патчем StatefulSet или kustomize. Подробности и таблицы — в [docs/groundhog2k-fqdn.md](docs/groundhog2k-fqdn.md).

### Две копии в разных namespace

Проверялось, не мешают ли друг другу две одинаковые копии одного чарта или кластера, установленные в разные namespace одного кластера. Тест (`test_coexistence`) ставит по две копии в `<namespace>-a` и `<namespace>-b`, проверяет изоляцию данных, метрик в VictoriaMetrics, отказ мастера копии `a` и удаление копии `b`.

**Вывод:** все инварианты выполняются у всех четырёх вариантов — копии полностью изолированы по данным, метрикам и отказу мастера, а удаление `b` (включая PVC/PV) не задевает `a`. Таблица и ограничения по квоте SSD — в [docs/coexistence.md](docs/coexistence.md).

### Пропускная способность и задержка

Проверялось, даёт ли Valkey выигрыш по производительности относительно Redis и что важнее — движок или топология (один мастер с Sentinel против кластера из трёх шардов). Тест (`test_performance`) прогоняет 9 профилей нагрузки `redis-benchmark` (от 64 Б до 120 КиБ, смешанный профиль, задержка и насыщение) на всех четырёх вариантах со снятым мониторингом.

**Вывод:** движок при одинаковой топологии не даёт устойчивого выигрыша: на 64 Б Valkey выше по SET на 16 % и по GET на 4 %, на 1 КиБ — выше по SET на 55 % и ниже по GET на 20 %, на `mixed-1kb` — выше по SET на 73 % при почти равном GET. Упаковка чарта в текущем FQDN-профиле влияет сильнее движка: `redis-groundhog2k` быстрее `redis-cloudpirates` на 14–83 % по SET и GET в разных профилях. Кратный выигрыш `valkey-operator` (в `pipeline-64b` 2,5× по SET и 1,7× по GET на 64 Б к лучшему Sentinel-варианту — `redis-groundhog2k`) объясняется тремя мастерами: на шард он уступает лучшему Sentinel-мастеру 17 % по SET и 44 % по GET; на мелких пайплайнах узел 2 vCPU нагружен на 58–76 %. Все 9 таблиц профилей и разбор — в [docs/benchmarks.md](docs/benchmarks.md).

## Какие проекты не тестируются и почему

Отсутствие PDB, standalone вместо репликации и отсутствие Sentinel к исключению не приводят: такие варианты тестируются как есть, их поведение при `drain` и отказе — результат сравнения. Список неподходящих проектов и проектов, ждущих исправления, — в [docs/untested.md](docs/untested.md).

## Удаление

Команды и нюансы удаления стенда — в [docs/uninstall.md](docs/uninstall.md).

## Заключение

Ни один из четырёх вариантов не потерял записи, подтверждённые по всем репликам (`WAIT 2`/`WAIT N`), при отказе мастера, узла, зоны и сетевом разрыве, и все восстанавливаются после возврата узлов; в текущем FQDN-профиле drain прошёл с `healthy_after_drain=true` и `restored=true` у всех четырёх вариантов (один узел упёрся в таймаут `kubectl drain`, не повлияв на здоровье). Выбор поэтому не про сохранность данных, а про топологию и эксплуатационную цену. Sentinel-схемы переключают мастера быстрее (3,0–4,0 с при отказе пода, 8,6–9,9 с при отказе узла в текущем FQDN-профиле, 7,2–16,4 с при отказе зоны), но у FQDN-вариантов переключение при отказе зоны задерживает мёртвый endpoint CoreDNS; `redis-groundhog2k` в историческом IP-профиле после серии смен IP терял кворум и возвращался только через `SENTINEL RESET redisha`, а в текущем FQDN-режиме (`haMode.useDnsNames: true` в values) устаревшие записи Sentinel после одноразового `SENTINEL RESET` не накапливаются, но добавляется та же DNS-зависимость. В двухшаговом отказе узла #258 (FQDN-профиль, без реплики CoreDNS на остановленных ВМ) все четыре варианта потеряли 0 подтверждённых записей, мастер Sentinel-схем менялся за 8,6–9,9 с (`valkey-operator` — за 12,2 с), поды стали `Ready` за 70,9–106,5 с. В отдельном отказе узла с подом-мастером и репликой CoreDNS в FQDN-режиме (issue #253) мастер переключился за 14,2 с, старых IP после переезда не осталось, а мёртвый endpoint CoreDNS дал зависания event loop 6,0 и 2,0 с и `tilt` 30 с уже после failover. В отдельном FQDN-прогоне #240 с `WAIT 1` четыре записи из 975, подтверждённые одной репликой, потерялись при повышении другой — для RPO=0 нужен `WAIT` по всем репликам. `valkey-operator` переключает мастера за 9,2 с, при двух упавших мастерах в зоне уходит в `cluster_state:fail`, а на одном шарде уступает `redis-groundhog2k` на 17 % по SET и 44 % по GET на 64 Б; зато шардирует ключи и на трёх мастерах даёт кратный суммарный выигрыш (2,5× по SET и 1,7× по GET в `pipeline-64b`, 2,5× по GET в `saturation-1kb`).

Движок сам по себе стенд не ускоряет: Redis и Valkey при одинаковой топологии дают сопоставимые цифры без устойчивого преимущества (на 64 Б разница 4–16 %, на 1 КиБ Valkey выше по SET на 55 % и ниже по GET на 20 %), а упаковка чарта в текущем FQDN-профиле меняет результат сильнее движка. NodeLocal DNSCache в исторических замерах с обычным `ClusterFirst` на стенде с Cilium DNAT-ился мимо, а с принудительным `dnsConfig` участвовал, но окно недоступности Sentinel не сокращал; причина долгого окна — зависший IP CoreDNS в Endpoints `kube-dns`. Сейчас NodeLocal включён постоянно через LRP, и DNS-матрица измеряет только этот тракт. Две копии одного варианта в разных namespace друг другу не мешают. Итог: Sentinel — когда данные и запись помещаются на один узел и нужна привычная семантика одного пространства ключей, `valkey-operator` — когда нагрузка хорошо шардируется и важна суммарная пропускная способность.

**Рекомендация:** для типовой установки с одним мастером берите Sentinel-вариант — `redis-cloudpirates` (Redis) или `valkey-official` (Valkey): движок на результат не влияет, поэтому между Redis и Valkey выбирайте по лицензии и привычкам команды. Для `redis-groundhog2k` не используйте анонс по IP: в нём после серии смен IP терялся кворум. В текущем профиле репозитория уже включён `haMode.useDnsNames: true` (рекомендуется добавить `dnsConfig` и сделать одноразовый `SENTINEL RESET redisha` при миграции) — это снимает устаревшие записи Sentinel, но добавляет DNS-зависимость. `valkey-operator` выбирайте, только когда данные или запись не помещаются на один узел и нагрузка хорошо шардируется.
