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

Он выигрывает по суммарной пропускной способности на нескольких шардах, когда нагрузка хорошо шардируется: в `pipeline-64b` это 2,4× по SET и 1,8× по GET к лучшему Sentinel-варианту (`redis-cloudpirates`), в `saturation-1kb` — 2,6× по GET. В `saturation-1kb` отношение SET 2,8× (6,96 против 2,52 тыс/с), но этот профиль не про запись: пайплайн записи там 2×2 против 6×4 у одиночного клиента, поэтому с write-профилями его не сравнивают. `saturation-1kb` — это предел пропускной способности: два клиента из разных зон одновременно нагружают мастер, поэтому замер упирается в мастер и сеть, а не в один клиент. Он проигрывает в пересчёте на один шард (на 20 % медленнее `redis-cloudpirates` по SET и на 41 % по GET на 64 Б; против `valkey-official` — −9 % и −31 %), при горячих ключах и мультиключевых операциях, а также по времени переключения (+170 %), возврату после `uncordon` (+88 %) и задержке `latency-1kb` p99 в таблице (+95 % к лучшему варианту, 8,4 против 4,3 мс), хотя `latency-1kb`, в отличие от `saturation-1kb`, — один клиент без пайплайна: профиль меряет задержку без очереди, и его цифры определяет RTT между зонами, а не движок (в таблице сумма по трём шардам, серверная p99 — единицы-десятки микросекунд).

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

Полный замер e2e по вариантам: время нового мастера считается от удаления пода, время первой записи — от обнаружения мастера; `WAIT N` показывает, от скольких реплик `WAIT` получил ответ. У Sentinel-схем `WAIT 2` подтверждает запись на всех репликах: после удаления пода мастера одна реплика остаётся, а вторая — пересозданный под, поэтому `t_first_write_s` фактически ждёт его возврата и ресинхронизации. Сумма времени нового мастера и первой подтверждённой записи — 15,6–19,0 с у всех четырёх вариантов.

![Полный замер e2e: новый мастер и первая подтверждённая запись](docs/failover-master-table.svg)

**Вывод:** все четыре варианта переживают отказ мастера — новый мастер появляется за 3,0–4,0 с у Sentinel-схем и за 8,1 с у `valkey-operator`, первая запись, подтверждённая всеми репликами через `WAIT N`, проходит за 8,8–16,0 с от обнаружения мастера (быстрее у `valkey-operator`, медленнее у `valkey-official`). Это время до подтверждения репликами, а не до первого `SET` в нового мастера; у Sentinel-схем `WAIT 2` включает возврат и ресинхронизацию пересозданного пода. Подтверждённых записей не потеряно ни у одного варианта (0 у всех четырёх). Подробности, таблица потерь и команды — в [docs/failover-master.md](docs/failover-master.md#отказ-мастера).

#### Отказ узла

Проверялось поведение при потере одной ВМ с узлом Kubernetes (kubelet, поды и отсоединение зональных дисков), когда второй узел в той же зоне остаётся жив. Тест останавливает ВМ через `yc compute instance stop` и отслеживает переход узла в `NotReady`, переезд подов и переключение мастеров.

![Отказ узла: поды переезжают на второй узел своей зоны](docs/node-failure.svg)

**Вывод:** поды с зональным PVC переезжают на второй узел своей зоны и возвращаются в `Ready` за 89–98 с (раньше возврата самой ВМ), а переключение мастера занимает 5,4–6,5 с; у `redis-groundhog2k` в историческом профиле с IP проявлялись устаревшие записи Sentinel после прошлых смен IP ([redis/redis#6194](https://github.com/redis/redis/issues/6194), [redis/redis#2284](https://github.com/redis/redis/issues/2284), [groundhog2k/helm-charts#1640](https://github.com/groundhog2k/helm-charts/issues/1640)). Отдельный FQDN-замер с подом-мастером и репликой CoreDNS на остановленной ВМ (issue [#253](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/253)): мастер переключился за 14,2 с, под вернулся в `Ready` на втором узле зоны с новым IP, кворум восстановился, у всех трёх Sentinel только FQDN и нет старых IP; мёртвый endpoint CoreDNS дал зависания event loop 6,0 и 2,0 с и `tilt` 30 с уже после failover. Поскольку одиночная остановка ВМ не задевает все четыре варианта разом, для сопоставимых повторных замеров зафиксирована методика из двух последовательных остановок ВМ в одной зоне без реплики CoreDNS — с проверкой предусловий, единым `T0`, одинаковым набором метрик и полной очисткой между шагами. Методика, хронология и таблица — в [docs/node-failure.md](docs/node-failure.md).

#### Отказ зоны

Проверялось, переживают ли варианты полную потерю одной зоны доступности, где не остаётся живых узлов для переезда подов с зональными PVC. Тест останавливает обе ВМ зоны `ru-central1-a` (два прохода с разным размещением мастеров) и фиксирует `Pending`, переключение мастеров, состояние кворума/слотов и время возврата.

При отказе зоны проявляются такие проблемы: поды с зональными PVC висят в `Pending` до возврата узлов; Sentinel-мастера переключаются; `valkey-operator` сохраняет `cluster_state:ok` при одном мастере в упавшей зоне и уходит в `cluster_state:fail` при двух; у FQDN-вариантов Sentinel блокируется на мёртвом endpoint CoreDNS; у `redis-groundhog2k` в историческом IP-профиле росли `num-other-sentinels`. Эти проблемы разобраны ниже, подробности и таблицы — в [docs/zone-failure.md](docs/zone-failure.md).

**Вывод:** мастер `redis-cloudpirates`, находившийся в упавшей зоне, переключается на живой под за 7,2–8,1 с от T0 (`+try-failover` за 6,1–6,9 с), все поды возвращаются за 234–458 с, подтверждённые записи не потеряны. Пока Kubernetes не уберёт мёртвый endpoint CoreDNS, команды Sentinel висят или падают, а `ckquorum` показывает `NOQUORUM 1 usable` или `OK 2 usable`; после удаления endpoint кворум возвращается к 3 из 3. В текущем FQDN-режиме `redis-groundhog2k` (`haMode.useDnsNames: true`, включён в values; отдельный замер — issue #240) устаревшие записи Sentinel после одноразового `SENTINEL RESET redisha` не накапливаются, но появляется та же DNS-зависимость; подробности — в [docs/groundhog2k-fqdn.md](docs/groundhog2k-fqdn.md).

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

Проверялось, лечит ли `haMode.useDnsNames: true` у `redis-groundhog2k` устаревшие записи Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77), upstream [#1640](https://github.com/groundhog2k/helm-charts/issues/1640)) и какую цену добавляет DNS-зависимость. Это отдельный прогон (issue [#240](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/240)); сейчас `haMode.useDnsNames: true` включён в [helm/redis-groundhog2k/values.yaml](helm/redis-groundhog2k/values.yaml) по умолчанию (PR [#252](https://github.com/patsevanton/k8s-redis-valkey-lab/pull/252)), а замеры в IP-профиле ниже и в [docs/node-failure.md](docs/node-failure.md) — исторические.

В `helm template` и в подах `replica-announce-ip`, `SENTINEL announce-ip`, адрес мастера и записи `SENTINEL sentinels redisha` — FQDN. После одноразового `SENTINEL RESET redisha` при переходе с IP на FQDN шесть пересозданий подов, drain и отказ зоны не оставили старых IP: `num-other-sentinels` остаётся 2, `ckquorum` — `OK 3 usable Sentinels`. `test_failover`, `test_drain`, `partition` и `degradation` в FQDN-режиме прошли, `writes_lost: 0`; поды переезжают при drain на всех шести узлах. В отказе зоны с мастером в остановленной зоне 4 из 975 записей, подтверждённых через `WAIT 1`, потерялись: `WAIT 1` подтверждает запись на одной реплике, а Sentinel поднял вторую; со `WAIT 2` потерь нет.

DNS-матрица в FQDN-режиме: при полном отключении CoreDNS на 180 с окно 213,8–214,3 с без и с `dnsConfig` (`timeout: 1`, `attempts: 2`, `ndots: 2`) — его задаёт пауза и возврат CoreDNS; `dnsConfig` сокращает худший случай одного вызова Sentinel с 5,008 до 1,182 с (без него один из 59 вызовов не уложился в 5 с). При остановке узла с репликой CoreDNS без `dnsConfig` окно 195,2 с (узел вернулся через 213 с, мастер был в другой зоне), с `dnsConfig` — 25,8 с по метрике «первый отказ → первый успех», хотя отдельные отказы продолжались до 113,6 с; в прогоне с `dnsConfig` остановленный узел был ещё и мастером, поэтому мастер переключился за 12,0 с, кворум падал до 1, а к 157 с вернулся к `OK 3 usable`. `dnsConfig` не убирает зависание на мёртвом endpoint, пока Kubernetes держит его в Endpoints. Отдельный отказ узла с подом-мастером и репликой CoreDNS без `dnsConfig` (issue [#253](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/253)): мастер переключился за 14,2 с, под стал `Ready` на втором узле зоны к 104,3 с, кворум вернулся к `OK 3 usable` к 112,4 с, у всех трёх Sentinel только FQDN; мёртвый IP CoreDNS оставался в Endpoints до возврата узла (232,7 с от T0) и дал зависания event loop 6,0 и 2,0 с и `tilt` 30 с, но не задержал failover.

**Вывод:** `haMode.useDnsNames: true` (включён в values.yaml; после одноразового `SENTINEL RESET redisha` при миграции с IP-профиля) снимает проблему устаревших записей Sentinel, но добавляет DNS-зависимость Sentinel на время жизни мёртвого endpoint CoreDNS; у groundhog2k 2.5.6 нет значения `dnsConfig`, его задают патчем StatefulSet или kustomize. Подробности и таблицы — в [docs/groundhog2k-fqdn.md](docs/groundhog2k-fqdn.md).

### Две копии в разных namespace

Проверялось, не мешают ли друг другу две одинаковые копии одного чарта или кластера, установленные в разные namespace одного кластера. Тест (`test_coexistence`) ставит по две копии в `<namespace>-a` и `<namespace>-b`, проверяет изоляцию данных, метрик в VictoriaMetrics, отказ мастера копии `a` и удаление копии `b`.

**Вывод:** все инварианты выполняются у всех четырёх вариантов — копии полностью изолированы по данным, метрикам и отказу мастера, а удаление `b` (включая PVC/PV) не задевает `a`. Таблица и ограничения по квоте SSD — в [docs/coexistence.md](docs/coexistence.md).

### Пропускная способность и задержка

Проверялось, даёт ли Valkey выигрыш по производительности относительно Redis и что важнее — движок или топология (один мастер с Sentinel против кластера из трёх шардов). Тест (`test_performance`) прогоняет 9 профилей нагрузки `redis-benchmark` (от 64 Б до 120 КиБ, смешанный профиль, задержка и насыщение) на всех четырёх вариантах со снятым мониторингом.

**Вывод:** движок при одинаковой топологии даёт сопоставимые цифры (разница обычно до 15–20 %), а кратный выигрыш `valkey-operator` (в `pipeline-64b` 2,4× по SET и 1,8× по GET на 64 Б к лучшему Sentinel-варианту — `redis-cloudpirates`) объясняется тремя мастерами — на один шард он медленнее любого Sentinel-варианта; на мелких пайплайнах узел 2 vCPU уже близок к пределу. Все 9 таблиц профилей и разбор — в [docs/benchmarks.md](docs/benchmarks.md).

## Какие проекты не тестируются и почему

Отсутствие PDB, standalone вместо репликации и отсутствие Sentinel к исключению не приводят: такие варианты тестируются как есть, их поведение при `drain` и отказе — результат сравнения. Список неподходящих проектов и проектов, ждущих исправления, — в [docs/untested.md](docs/untested.md).

## Удаление

Команды и нюансы удаления стенда — в [docs/uninstall.md](docs/uninstall.md).

## Заключение

Ни один из четырёх вариантов не потерял записи, подтверждённые по всем репликам (`WAIT 2`/`WAIT N`), при отказе мастера, узла, зоны и сетевом разрыве, и все восстанавливаются после возврата узлов; в текущем FQDN-профиле drain прошёл с `healthy_after_drain=true` и `restored=true` у всех четырёх вариантов (один узел упёрся в таймаут `kubectl drain`, не повлияв на здоровье). Выбор поэтому не про сохранность данных, а про топологию и эксплуатационную цену. Sentinel-схемы переключают мастера быстрее (3,0–4,0 с при отказе пода, 5,4–14,2 с при отказе узла, 7,2–16,4 с при отказе зоны), но у FQDN-вариантов переключение при отказе зоны задерживает мёртвый endpoint CoreDNS; `redis-groundhog2k` в историческом IP-профиле после серии смен IP терял кворум и возвращался только через `SENTINEL RESET redisha`, а в текущем FQDN-режиме (`haMode.useDnsNames: true` в values) устаревшие записи Sentinel после одноразового `SENTINEL RESET` не накапливаются, но добавляется та же DNS-зависимость. В отказе узла с подом-мастером и репликой CoreDNS в FQDN-режиме (issue #253) мастер переключился за 14,2 с, старых IP после переезда не осталось, а мёртвый endpoint CoreDNS дал зависания event loop 6,0 и 2,0 с и `tilt` 30 с уже после failover. В отдельном FQDN-прогоне #240 с `WAIT 1` четыре записи из 975, подтверждённые одной репликой, потерялись при повышении другой — для RPO=0 нужен `WAIT` по всем репликам. `valkey-operator` переключает мастера за 8,1 с, при двух упавших мастерах в зоне уходит в `cluster_state:fail`, а на одном шарде уступает `redis-cloudpirates` на 20 % по SET и на 41 % по GET на 64 Б; зато шардирует ключи и на трёх мастерах даёт кратный суммарный выигрыш (2,4× по SET и 1,8× по GET в `pipeline-64b`, 2,6× по GET в `saturation-1kb`).

Движок сам по себе стенд не ускоряет: Redis и Valkey при одинаковой топологии дают сопоставимые цифры с разницей обычно до 15–20 %. NodeLocal DNSCache в исторических замерах с обычным `ClusterFirst` на стенде с Cilium DNAT-ился мимо, а с принудительным `dnsConfig` участвовал, но окно недоступности Sentinel не сокращал; причина долгого окна — зависший IP CoreDNS в Endpoints `kube-dns`. Сейчас NodeLocal включён постоянно через LRP, и DNS-матрица измеряет только этот тракт. Две копии одного варианта в разных namespace друг другу не мешают. Итог: Sentinel — когда данные и запись помещаются на один узел и нужна привычная семантика одного пространства ключей, `valkey-operator` — когда нагрузка хорошо шардируется и важна суммарная пропускная способность.

**Рекомендация:** для типовой установки с одним мастером берите Sentinel-вариант — `redis-cloudpirates` (Redis) или `valkey-official` (Valkey): движок на результат не влияет, поэтому между Redis и Valkey выбирайте по лицензии и привычкам команды. Для `redis-groundhog2k` не используйте анонс по IP: в нём после серии смен IP терялся кворум. В текущем профиле репозитория уже включён `haMode.useDnsNames: true` (рекомендуется добавить `dnsConfig` и сделать одноразовый `SENTINEL RESET redisha` при миграции) — это снимает устаревшие записи Sentinel, но добавляет DNS-зависимость. `valkey-operator` выбирайте, только когда данные или запись не помещаются на один узел и нагрузка хорошо шардируется.
