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

Он выигрывает по суммарной пропускной способности на нескольких шардах (до 2,4× по SET и 2,6× по GET в `saturation-1kb`), когда нагрузка хорошо шардируется. `saturation-1kb` — это предел пропускной способности: два клиента из разных зон одновременно нагружают мастер, поэтому замер упирается в мастер и сеть, а не в один клиент. Он проигрывает в пересчёте на один шард (на 20 % медленнее по SET и на 41 % по GET на 64 Б), при горячих ключах и мультиключевых операциях, а также по времени переключения (+170 %), возврату после `uncordon` (+88 %) и задержке `latency-1kb` p99 (+95 % к лучшему варианту). `latency-1kb`, в отличие от `saturation-1kb`, — один клиент без пайплайна: профиль меряет задержку без очереди, и его цифры определяет RTT между зонами, а не движок.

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

## Мониторинг: VictoriaMetrics, Grafana и Traefik

Установка VictoriaMetrics K8s Stack, Traefik, Grafana, скрейпов и дашборда — в [docs/monitoring.md](docs/monitoring.md).

## Сценарии сравнения

Автоматизация проверок и устройство сценариев описаны в [e2e/README.md](e2e/README.md) и [e2e/DESIGN.md](e2e/DESIGN.md). Полные команды, таблицы замеров и разбор отказов вынесены в [docs/failover.md](docs/failover.md).

### Отказоустойчивость

Отказ пода, узла, зоны и сети — разные события, и данные с кворумом переживают их по-разному. Сводная таблица ожидаемого поведения — в [docs/failover.md](docs/failover.md).

#### Отказ мастера

Проверялось, как быстро выбирается новый мастер и проходит первая подтверждённая запись при потере пода мастера. Тест (`test_failover`) удаляет под текущего мастера и непрерывно пишет с подтверждением `WAIT N` (по всем репликам варианта); по этому же потоку записей после отказа сверяется, потеряна ли какая-нибудь подтверждённая запись.

![Отказ мастера: новый мастер и первая подтверждённая запись](docs/failover-master.svg)

Полный замер e2e по вариантам: время нового мастера считается от удаления пода, время первой записи — от обнаружения мастера; `WAIT N` показывает, от скольких реплик `WAIT` получил ответ.

![Полный замер e2e: новый мастер и первая подтверждённая запись](docs/failover-master-table.svg)

**Вывод:** все четыре варианта переживают отказ мастера — новый мастер появляется за 3,0–4,0 с у Sentinel-схем и за 8,1 с у `valkey-operator`, первая запись, подтверждённая всеми репликами через `WAIT N`, проходит за 8,8–16,0 с (быстрее у `valkey-operator`, медленнее у `valkey-official`). Это время до подтверждения репликами, а не до первого `SET` в нового мастера. Подтверждённых записей не потеряно ни у одного варианта (0 у всех четырёх). Подробности, таблица потерь и команды — в [docs/failover-master.md](docs/failover-master.md#отказ-мастера).

#### Отказ узла

Проверялось поведение при потере одной ВМ с узлом Kubernetes (kubelet, поды и отсоединение зональных дисков), когда второй узел в той же зоне остаётся жив. Тест останавливает ВМ через `yc compute instance stop` и отслеживает переход узла в `NotReady`, переезд подов и переключение мастеров.

![Отказ узла: поды переезжают на второй узел своей зоны](docs/node-failure.svg)

**Вывод:** поды с зональным PVC переезжают на второй узел своей зоны и возвращаются в `Ready` за 89–98 с (раньше возврата самой ВМ), а переключение мастера занимает 5,4–6,5 с; у `redis-groundhog2k` проявляются устаревшие записи Sentinel после прошлых смен IP ([redis/redis#6194](https://github.com/redis/redis/issues/6194), [redis/redis#2284](https://github.com/redis/redis/issues/2284), [groundhog2k/helm-charts#1640](https://github.com/groundhog2k/helm-charts/issues/1640)). Хронология и таблица — в [docs/node-failure.md](docs/node-failure.md).

#### Отказ зоны

Проверялось, переживают ли варианты полную потерю одной зоны доступности, где не остаётся живых узлов для переезда подов с зональными PVC. Тест останавливает обе ВМ зоны `ru-central1-a` (два прохода с разным размещением мастеров) и фиксирует `Pending`, переключение мастеров, состояние кворума/слотов и время возврата.

При отказе зоны проявляются такие проблемы: поды с зональными PVC висят в `Pending` до возврата узлов; Sentinel-мастера переключаются; `valkey-operator` сохраняет `cluster_state:ok` при одном мастере в упавшей зоне и уходит в `cluster_state:fail` при двух; у FQDN-вариантов Sentinel блокируется на мёртвом endpoint CoreDNS; у `redis-groundhog2k` растут `num-other-sentinels`. Эти проблемы разобраны ниже, подробности и таблицы — в [docs/zone-failure.md](docs/zone-failure.md).

#### Возврат мастера шарда valkey-operator после failover

`valkey-operator` не возвращает мастера шарда на прежний под сам: `scheduling.zone.pinning` задаёт зону поду при создании, а не текущую роль мастера. После прошлого отказа узла `rc1f-redis-udev` в зоне F мастер шарда 2 остался на реплике `2-1-0` в `ru-central1-a` вместо `2-0-0` в `ru-central1-f`. При отказе зоны A в ней оказались два мастера из трёх — раскладка 2/1/0, и кластер ушёл в `cluster_state:fail`, хотя слотов не потерял (`cluster_slots_assigned:16384`, `cluster_slots_fail:0`). Вернуть раскладку 1/1/1 можно было только вручную, через `CLUSTER FAILOVER`.

![valkey-operator: отказ зоны F — мастер шарда 2 перешёл на 2-1-0 в зоне A](docs/zone-failure-shards-origin.svg)

Пока зона F недоступна, мастер M2 (`2-0-0`) в `Pending`; шард 2 подхватила реплика `2-1-0` в A — мастеров стало 2/1/0. `scheduling.zone.pinning` задаёт зону поду при создании, а не роль мастера: после возврата `2-0-0` стал репликой, мастерство осталось в A. Имя пода: `valkey-valkey-cluster-<шард>-<узел>-0` · M — мастер, R — реплика.

![valkey-operator: почему два мастера шардов после восстановления зоны — раскладка 2/1/0](docs/zone-failure-shards-before.svg)

Раскладка 2/1/0: мастера M0 и M2 в A, M1 в D, в F мастеров нет; реплики R0 в D, R1 и R2 в F. Шард 0: M `0-0-0` (A) → R `0-1-0` (D) · шард 1: M `1-0-0` (D) → R `1-1-0` (F) · шард 2: M `2-1-0` (A) → R `2-0-0` (F). Имя пода: `valkey-valkey-cluster-<шард>-<узел>-0` · M — мастер, R — реплика.

![valkey-operator: 2 мастера оказались в зоне упавшей зоне А и недоступны](docs/zone-failure-shards-fail.svg)

Реплики 0-1-0 и 2-0-0 живы, но без большинства мастеров повыситься не могут. Во время отказа A: `cluster_state:fail` при `cluster_slots_assigned:16384` и `cluster_slots_fail:0`. Имя пода: `valkey-valkey-cluster-<шард>-<узел>-0` · M — мастер, R — реплика, слоты шардов 0 и 2 не обслуживаются.

[#311](https://github.com/valkey-io/valkey-operator/issues/311) закрыт (PR [#617](https://github.com/valkey-io/valkey-operator/pull/617)) и вошёл в [v1.0.0-rc1](https://github.com/valkey-io/valkey-operator/releases/tag/v1.0.0-rc1) от 16 декабря 2026. В нём появился failback — как раз то, чего не хватало для постоянной раскладки мастеров по зонам:

- в новом API `valkey.io/v1beta1` есть блок `failover.failback`: `mode: Enabled` и `quietPeriodSeconds` (по умолчанию 300 с). По умолчанию failback выключен — включается явно ([документация v1.0.0-rc1](https://github.com/valkey-io/valkey-operator/blob/v1.0.0-rc1/docs/valkeycluster.md#failback));
- возврат делается штатным `CLUSTER FAILOVER` на `node-index=0`, когда тот `Ready`, синхронизирован с мастером и шард стабилен. В нашем стенде это вернуло бы мастера шарда 2 на `2-0-0` в зону F, а шарда 0 — на `0-0-0` в зону A, то есть восстановило бы 1/1/1 без ручного вмешательства.

Стенд ставит Helm-чарт `valkey-operator` 0.10.1 с оператором v0.10.0, где failback ещё нет; `v1.0.0-rc1` — prerelease, и 1.0 CRD пока не поставляется Helm-чартом.

#### Плановое обслуживание: drain узла

Проверялось, укладывается ли плановое обслуживание узла в бюджет PDB и возвращаются ли варианты в здоровое состояние после `uncordon`. Тест (`test_drain`) по очереди выполняет `kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` на всех шести узлах, затем `kubectl uncordon`.

**Вывод:** на шести узлах все drain проходят без таймаута за 8,8–63,5 с (поды переезжают на второй узел своей зоны); три варианта сохраняют здоровье на всех шести узлах, а `redis-groundhog2k` теряет кворум после серии смен IP ([redis/redis#6194](https://github.com/redis/redis/issues/6194), [redis/redis#2284](https://github.com/redis/redis/issues/2284), [groundhog2k/helm-charts#1640](https://github.com/groundhog2k/helm-charts/issues/1640)) — его возвращает только `SENTINEL RESET redisha`. Таблицы — в [docs/drain.md](docs/drain.md).

#### Потеря сети между зонами

Для моделирования потери связи между зонами при живых узлах используется [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) 2.8.10; он запускается после замеров производительности, чтобы не влиять на них. Установка и уборка — в [chaos/README.md](chaos/README.md), значения Helm — в [chaos/values.yaml](chaos/values.yaml).

Проверялось поведение вариантов при сетевом разрыве между одной зоной и остальными, когда сами узлы и диски остаются живы. Тест (`test_network_partition` через Chaos Mesh `NetworkChaos`) в режиме `partition` даёт полный DROP в обе стороны на 60 с, записывая из подов-проб в каждой зоне.

![Потеря сети между зонами: DROP в обе стороны через Chaos Mesh NetworkChaos](docs/network-partition.svg)

**Что показал прогон:**

- 2 из 3 Sentinel в живых зонах выбирают нового мастера за 1,1–12,3 с. Потерь данных нет.

**Вывод:** подтверждённых записей не потеряно ни в одном из прогонов (0 у всех четырёх вариантов), после снятия правил восстанавливаются репликация, здоровье, кворум у Sentinel и слоты у `valkey-operator`; у Sentinel кратковременно видны 2 мастера (split-brain в изоляции), у `valkey-operator` при изоляции большинства мастеров возникает `cluster_state:fail`. Методика запуска и таблицы — в [docs/network-partition.md](docs/network-partition.md).

#### Деградация сети между зонами

Проверялось поведение вариантов при деградации канала между одной зоной и остальными, когда сами узлы и диски остаются живы. Тест (`test_network_partition` через Chaos Mesh `NetworkChaos`) в режиме `network_degradation` добавляет задержку 150 мс, джиттер 50 мс и потери 10 % на 60 с, записывая из подов-проб в каждой зоне.

![Деградация сети между зонами: netem 150 мс, джиттер 50 мс, потери 10 %](docs/network-degradation.svg)

**Что показал прогон:**

- мастер не менялся, `masters_max: 1`, split-brain не наблюдался;
- запись в окне подтверждается: первая запись через 0,2–0,5 с;
- `writes_lost: 0`; ошибки writer — в основном таймауты `redis-cli`;
- репликация восстанавливается за 1,1 с после снятия правил;

**Вывод:** мастер не менялся, split-brain не наблюдался, у `valkey-operator` `cluster_fail_seen: false` и `slots_fail_max: 0`, `writes_lost: 0` у всех четырёх вариантов; репликация восстанавливается за 1,1 с после снятия правил. Подробности — в [docs/network-partition.md](docs/network-partition.md).

### Зависший IP реплики CoreDNS в Endpoints kube-dns

Проверялось, сколько живёт неотвечающий IP пода CoreDNS в Endpoints `kube-dns` и почему окно бывает коротким и длинным. Пять повторов `zone` для `redis-cloudpirates` без NodeLocal на узле: под CoreDNS опрашивали напрямую по его IP мимо сервиса `kube-dns` из пода в `ru-central1-f` каждые 0,2 с (таймаут 0,5 с), параллельно каждые 0,5 с читали `subsets[].addresses` и `notReadyAddresses` сервиса `kube-dns`, раз в секунду — условие `Ready` и taint-и узла.

![DNS-путь пода и мёртвый endpoint CoreDNS](docs/dns-path.svg)

Короткое DNS-окно 14–43 с — случайные попадания пробы на живую реплику до удаления endpoint: между успехами остаются таймауты. В длинной ячейке `plain r2` с 16 до 306 с не проходил даже шаг Sentinel: его поток блокировался синхронным DNS-разрешением мёртвого имени. В ячейке `dns` (CoreDNS `scale 0` на 180 с) endpoint удаляется за 0,6 с, CoreDNS ready через 33,6–36,9 с, окно 215,3–216,5 с.

![Sentinel с FQDN-адресами и мёртвый endpoint CoreDNS](docs/dns-fqdn.svg)

У FQDN-вариантов `redis-cloudpirates` и `valkey-official` два живых Sentinel из трёх формально составляют большинство и могут собрать кворум, но при отказе зоны с репликой CoreDNS их поток блокируется в `getaddrinfo` на мёртвом IP в `Endpoints` `kube-dns`: каждый новый DNS-запрос может попасть на неотвечающий backend. У `redis-cloudpirates` `dnsConfig` (`timeout: 1`, `attempts: 2`) ограничивает один запрос примерно 2 с, у `valkey-official` без него — примерно 20 с; поэтому в окне отказа команды Sentinel висят или падают, `ckquorum` показывает `NOQUORUM`, а у `valkey-official` отвечают 0–1 Sentinel из 3. Причина не в числе живых Sentinel, а в DNS-зависимости: после удаления мёртвого endpoint кворум возвращается к 3 из 3 ([docs/zone-failure.md](docs/zone-failure.md)). У `redis-groundhog2k` адреса заданы IP, поэтому DNS его не задевает, но у него отдельная проблема — устаревший список Sentinel.

![Почему окно бывает и коротким, и длинным: таймлайн](docs/dns-window.svg)

**Вывод:** IP неотвечающего пода CoreDNS остаётся в готовых `addresses` `kube-dns` 148,7–297,4 с после последнего ответа (и не попадает в `notReadyAddresses`) из-за бага Kubernetes при переходе узла `Ready=False -> Unknown` ([#112733](https://github.com/kubernetes/kubernetes/issues/112733), [#109998](https://github.com/kubernetes/kubernetes/issues/109998)); узел проходит `Ready=False` через 3,5–7,8 с, `Unknown` через 63,9–66,5 с, а адрес убирается через 300 с toleration или одновременно с ранним возвратом узла. Разброс «короткое/длинное окно» вызван попаданием пробы на живую или мёртвую реплику: короткое окно — первый успех до удаления endpoint, длинное — восстановление после его удаления.

Все таблицы и разбор — в [docs/dns-coredns.md](docs/dns-coredns.md).

### NodeLocal DNS и окно недоступности Sentinel при отказе узла с репликой CoreDNS

Проверялось, сокращает ли установка NodeLocal DNSCache окно недоступности Sentinel при отказе узла с репликой CoreDNS или при полном отказе CoreDNS. Тестировали `redis-cloudpirates` в двух ячейках — остановка узла с репликой CoreDNS (`zone`) и `CoreDNS scale 0` на 180 с (`dns`) — с NodeLocal DNSCache 1.26.4 и без него, затем 20 повторов `zone` (issue [#187](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/187)).

**Вывод:** на стенде Cilium (`kube-proxy-replacement: strict`) NodeLocal DNSCache вообще не участвует в DNS-трафике подов: сервис `kube-dns` DNAT-ится BPF-картой Cilium прямо в поды CoreDNS. Установка NodeLocal DNSCache не сокращает окно недоступности Sentinel.

Все таблицы и разбор — в [docs/dns-nodelocal.md](docs/dns-nodelocal.md).

### Две копии в разных namespace

Проверялось, не мешают ли друг другу две одинаковые копии одного чарта или кластера, установленные в разные namespace одного кластера. Тест (`test_coexistence`) ставит по две копии в `<namespace>-a` и `<namespace>-b`, проверяет изоляцию данных, метрик в VictoriaMetrics, отказ мастера копии `a` и удаление копии `b`.

**Вывод:** все инварианты выполняются у всех четырёх вариантов — копии полностью изолированы по данным, метрикам и отказу мастера, а удаление `b` (включая PVC/PV) не задевает `a`. Таблица и ограничения по квоте SSD — в [docs/coexistence.md](docs/coexistence.md).

### Пропускная способность и задержка

Проверялось, даёт ли Valkey выигрыш по производительности относительно Redis и что важнее — движок или топология (один мастер с Sentinel против кластера из трёх шардов). Тест (`test_performance`) прогоняет 9 профилей нагрузки `redis-benchmark` (от 64 Б до 120 КиБ, смешанный профиль, задержка и насыщение) на всех четырёх вариантах со снятым мониторингом.

**Вывод:** движок при одинаковой топологии даёт сопоставимые цифры (разница обычно до 15–20 %), а кратный выигрыш `valkey-operator` (2,4× по SET и 1,8× по GET на 64 Б) объясняется тремя мастерами — на один шард он медленнее любого Sentinel-варианта; на мелких пайплайнах узел 2 vCPU уже близок к пределу. Все 9 таблиц профилей и разбор — в [docs/benchmarks.md](docs/benchmarks.md).

## Какие проекты не тестируются и почему

Отсутствие PDB, standalone вместо репликации и отсутствие Sentinel к исключению не приводят: такие варианты тестируются как есть, их поведение при `drain` и отказе — результат сравнения. Список неподходящих проектов и проектов, ждущих исправления, — в [docs/untested.md](docs/untested.md).

## Удаление

Команды и нюансы удаления стенда — в [docs/uninstall.md](docs/uninstall.md).

## Заключение

Ни один из четырёх вариантов не потерял подтверждённые записи при отказе мастера, узла, зоны и сетевом разрыве, и все восстанавливаются после возврата узлов; плановый drain шести узлов проходит без таймаута. Выбор поэтому не про сохранность данных, а про топологию и эксплуатационную цену. Sentinel-схемы переключают мастера быстрее (3,0–4,0 с при отказе пода, 5,4–6,5 с при отказе узла, 10,1–16,4 с при отказе зоны), но у FQDN-вариантов переключение при отказе зоны задерживает мёртвый endpoint CoreDNS, а `redis-groundhog2k` после серии смен IP теряет кворум и возвращается только через `SENTINEL RESET redisha`. `valkey-operator` переключает мастера за 8,1 с, при двух упавших мастерах в зоне уходит в `cluster_state:fail`, а на одном шарде уступает Sentinel-вариантам на 20 % по SET и на 41 % по GET на 64 Б; зато шардирует ключи и на трёх мастерах даёт кратный суммарный выигрыш (до 2,4× по SET и 2,6× по GET в `saturation-1kb`).

Движок сам по себе стенд не ускоряет: Redis и Valkey при одинаковой топологии дают сопоставимые цифры с разницей обычно до 15–20 %. NodeLocal DNSCache на стенде с Cilium в DNS-тракте подов не участвует, поэтому сократить окно недоступности Sentinel через него не удалось; причина долгого окна — зависший IP CoreDNS в Endpoints `kube-dns`. Две копии одного варианта в разных namespace друг другу не мешают. Итог: Sentinel — когда данные и запись помещаются на один узел и нужна привычная семантика одного пространства ключей, `valkey-operator` — когда нагрузка хорошо шардируется и важна суммарная пропускная способность.

**Рекомендация:** для типовой установки с одним мастером берите Sentinel-вариант — `redis-cloudpirates` (Redis) или `valkey-official` (Valkey): движок на результат не влияет, поэтому между Redis и Valkey выбирайте по лицензии и привычкам команды, а `redis-groundhog2k` избегайте из-за потери кворума после смен IP. `valkey-operator` выбирайте, только когда данные или запись не помещаются на один узел и нагрузка хорошо шардируется.
