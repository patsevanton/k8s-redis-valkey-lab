# Redis и Valkey в Kubernetes: отказоустойчивость и замеры

## Содержание

- [Введение](#введение)
  - [Вопросы, на которые отвечает статья](#вопросы-на-которые-отвечает-статья)
- [Что разворачивается](#что-разворачивается)
  - [Выбор между Sentinel или кластерный режим](#выбор-между-sentinel-или-кластерный-режим)
- [Стенд](#стенд)
- [Установка вариантов](#установка-вариантов)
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

В этой статье тестируются решения для запуска [Redis](https://github.com/redis/redis) и [Valkey](https://github.com/valkey-io/valkey) в Kubernetes на отказоустойчивость. Рассматриваются три Helm-чарта — community-чарты [groundhog2k/redis 2.5.6](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates/redis 0.42.11](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) плюс официальный чарт [valkey/valkey 1.1.1](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — и [оператор valkey-io](https://github.com/valkey-io/valkey-operator) для Valkey в кластерном режиме. Terraform поднимает управляемый кластер в Yandex Cloud, а четыре варианта разворачиваются Helm-чартами и оператором одновременно на одних и тех же узлах, и дальше каждый проходит одинаковые проверки: отказ мастера, узла и зоны, плановое обслуживание. Кроме отказоустойчивости, варианты сравниваются по функциональности и актуальности версий, потреблению ресурсов, пропускной способности и задержкам, ограничениям при эксплуатации.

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

Четыре варианта делятся на два семейства. В первом (три Helm-чарта) данные реплицируются, а мастера выбирает Sentinel: у [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он запущен сайдкаром в поде с данными, у [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) — отдельными подами. Во втором ([оператор Valkey](https://github.com/valkey-io/valkey-operator)) Sentinel нет вообще: это кластерный режим, где три шарда разложены по узлам, а отказоустойчивость даёт реплика внутри шарда.

| Вариант                                                                                                              | Режим                 | Версия       | Поды (данные + Sentinel) |
| -------------------------------------------------------------------------------------------------------------------- | --------------------- | ------------ | ------------------------ |
| [`redis-groundhog2k`](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) (Helm, community-чарт)    | репликация + Sentinel | Redis 8.12.2 | 3 (Sentinel сайдкаром)   |
| [`redis-cloudpirates`](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) (Helm, community-чарт) | репликация + Sentinel | Redis 8.12.2 | 3 (Sentinel сайдкаром)   |
| [`valkey-official`](https://github.com/valkey-io/valkey-helm/tree/main/valkey) (Helm, valkey-io)                     | репликация + Sentinel | Valkey 9.2.2 | 6 (3 данных + 3 Sentinel) |
| [`valkey-operator`](https://github.com/valkey-io/valkey-operator) (оператор valkey-io)                               | Valkey Cluster        | Valkey 9.2.2 | 6 (3 шарда × 1 реплика)  |

Под оператора в подсчёт не входит. Во всех четырёх вариантах явно включены AOF (`appendonly yes`, `appendfsync everysec`), `redis_exporter` и класс хранения `yc-network-ssd`. При отказе зоны под с зональным PVC другой узел не подхватывает: замена остаётся в `Pending`, пока узел не вернётся.

### Выбор между Sentinel или кластерный режим

**Sentinel нужен**, когда данные и запись помещаются на один узел, а нужна привычная семантика одного пространства ключей: `MULTI`, Lua по нескольким ключам, `SCAN` по всему набору, несколько логических баз. **Кластерный режим нужен**, когда данные или запись не влезают в один узел — взамен остаются только `db0`, мультиключевые операции по хеш-тегам в одном слоте и cluster-aware клиент.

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

Все рабочие нагрузки ставятся в namespace `redis-valkey-lab` (оператор `valkey-io` — в `valkey-operator`). Конфигурации лежат в репозитории:

- `redis-groundhog2k` — чарт [groundhog2k/redis 2.5.6](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis), values: [helm/redis-groundhog2k/values.yaml](helm/redis-groundhog2k/values.yaml)
- `redis-cloudpirates` — чарт [CloudPirates/redis 0.42.11](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis), values: [helm/redis-cloudpirates/values.yaml](helm/redis-cloudpirates/values.yaml)
- `valkey-official` — чарт [valkey/valkey 1.1.1](https://github.com/valkey-io/valkey-helm/tree/main/valkey), values: [helm/valkey-official/values.yaml](helm/valkey-official/values.yaml)
- `valkey-operator` — чарт [valkey/valkey-operator 0.10.1](https://github.com/valkey-io/valkey-operator), values: [helm/valkey-operator/values.yaml](helm/valkey-operator/values.yaml)
- CR `ValkeyCluster` — манифест: [operators/valkey/valkey-cluster.yaml](operators/valkey/valkey-cluster.yaml)

## Мониторинг: VictoriaMetrics, Grafana и Traefik

Установка VictoriaMetrics K8s Stack, Traefik, Grafana, скрейпов и дашборда — в [docs/monitoring.md](docs/monitoring.md).

## Chaos Mesh

Для моделирования потери связи между зонами при живых узлах используется [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) 2.8.10; он запускается после замеров производительности, чтобы не влиять на них. Установка и уборка — в [chaos/README.md](chaos/README.md), значения Helm — в [chaos/values.yaml](chaos/values.yaml).

## Сценарии сравнения

Автоматизация проверок и устройство сценариев описаны в [e2e/README.md](e2e/README.md) и [e2e/DESIGN.md](e2e/DESIGN.md). Полные команды, таблицы замеров и разбор отказов вынесены в [docs/failover.md](docs/failover.md).

### Функциональность и версия

Проверялось, совпадают ли базовые возможности и режимы работы у всех четырёх вариантов: версии серверов, `SET`/`GET`/`TTL`/`HSET`/`XADD`, `MODULE LIST`, поиск мастера через Sentinel и состояние кластера `ValkeyCluster`. Тест выполнялся прямыми командами `redis-cli`/`valkey-cli` в подах каждого варианта. **Вывод:** все четыре варианта работают штатно — `MODULE LIST` отдаёт `vectorset` у Redis и `lua` у Valkey, у Sentinel-вариантов отвечает кворум 3 из 3, у `valkey-operator` `cluster_state:ok` и 16384 слота. Команды и нюансы (мастер-группа, пароль Sentinel, имя пода у оператора) — в [docs/functionality.md](docs/functionality.md).

### Отказоустойчивость

Отказ пода, узла, зоны и сети — разные события, и данные с кворумом переживают их по-разному. Сводная таблица ожидаемого поведения — в [docs/failover.md](docs/failover.md).

#### Отказ мастера

Проверялось, как быстро выбирается новый мастер и проходит первая подтверждённая запись при потере пода мастера. Тест (`test_failover`) удаляет под текущего мастера и непрерывно пишет с подтверждением `WAIT N` (по всем репликам варианта). **Вывод:** все четыре варианта переживают отказ мастера — новый мастер появляется за 3,0–4,0 с у Sentinel-схем и за 8,1 с у `valkey-operator`, первая подтверждённая запись проходит за 8,8–16,0 с (быстрее у `valkey-operator`, медленнее у `valkey-official`). Подробности и команды — в [docs/failover-master.md](docs/failover-master.md#отказ-мастера).

#### Потеря данных

Проверялось, теряются ли записи, которые клиент уже получил как подтверждённые. Тест до отказа непрерывно пишет ключи с монотонным счётчиком (при `appendonly yes`, `appendfsync everysec`), после — сверяет максимальный сохранённый ключ. **Вывод:** потерь подтверждённых записей нет ни у одного варианта (0 у всех четырёх). Таблица — в [docs/failover-master.md](docs/failover-master.md#потеря-данных).

#### Отказ узла

Проверялось поведение при потере одной ВМ с узлом Kubernetes (kubelet, поды и отсоединение зональных дисков), когда второй узел в той же зоне остаётся жив. Тест останавливает ВМ через `yc compute instance stop` и отслеживает переход узла в `NotReady`, переезд подов и переключение мастеров. **Вывод:** поды с зональным PVC переезжают на второй узел своей зоны и возвращаются в `Ready` за 89–98 с (раньше возврата самой ВМ), а переключение мастера занимает 5,4–6,5 с; у `redis-groundhog2k` проявляются устаревшие записи Sentinel после прошлых смен IP ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)). Хронология и таблица — в [docs/node-failure.md](docs/node-failure.md).

#### Отказ зоны

Проверялось, переживают ли варианты полную потерю одной зоны доступности, где не остаётся живых узлов для переезда подов с зональными PVC. Тест останавливает обе ВМ зоны `ru-central1-a` (два прохода с разным размещением мастеров) и фиксирует `Pending`, переключение мастеров, состояние кворума/слотов и время возврата. **Вывод:** 6 подов с зональными PVC висят в `Pending` до возврата узлов, все 18 подов возвращаются в `Ready` за 250,8–265,2 с; Sentinel-мастера переключаются за 10,1–16,4 с, `valkey-operator` сохраняет `cluster_state:ok` при одном мастере в упавшей зоне и уходит в `cluster_state:fail` при двух; у FQDN-вариантов Sentinel страдает из-за мёртвого endpoint CoreDNS, а у `redis-groundhog2k` снова растут `num-other-sentinels` ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)). Подробности и таблицы — в [docs/zone-failure.md](docs/zone-failure.md).

#### Плановое обслуживание: drain узла

Проверялось, укладывается ли плановое обслуживание узла в бюджет PDB и возвращаются ли варианты в здоровое состояние после `uncordon`. Тест (`test_drain`) по очереди выполняет `kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` на всех шести узлах, затем `kubectl uncordon`. **Вывод:** на шести узлах все drain проходят без таймаута за 8,8–63,5 с (поды переезжают на второй узел своей зоны); три варианта сохраняют здоровье на всех шести узлах, а `redis-groundhog2k` теряет кворум после серии смен IP (#77) — его возвращает только `SENTINEL RESET redisha`. Таблицы — в [docs/drain.md](docs/drain.md).

#### Потеря сети между зонами

Проверялось поведение вариантов при сетевом разрыве и деградации между одной зоной и остальными, когда сами узлы и диски остаются живы. Тест (`test_network_partition` через Chaos Mesh `NetworkChaos`) запускает два режима: полный DROP на 60 с (`partition`) и задержку 150 мс с потерями 10 % (`netem`), записывая из подов-проб в каждой зоне. **Вывод:** все восемь прогонов сохраняют 0 потерь подтверждённых записей и полностью восстанавливаются после снятия правил; в `partition` у Sentinel кратковременно видны 2 мастера (split-brain в изоляции), у `valkey-operator` при изоляции большинства мастеров возникает `cluster_state:fail`; при деградации `netem` мастер не меняется. Методика запуска и таблицы — в [docs/network-partition.md](docs/network-partition.md).

### DNS-матрица: NodeLocal DNSCache

Проверялось, почему у FQDN-вариантов Sentinel при отказе зоны теряет кворум и сокращает ли окно недоступности установка NodeLocal DNSCache. Тестировали `redis-cloudpirates` на остановке узла с репликой CoreDNS и при `CoreDNS scale 0` с NodeLocal и без него, включая 20 повторов `zone` (issue #187) и прямой замер времени жизни неотвечающего IP в Endpoints `kube-dns` (issue #198). **Вывод:** IP неотвечающего пода CoreDNS остаётся в готовых `addresses` `kube-dns` 148,7–297,4 с после последнего ответа (и не попадает в `notReadyAddresses`) из-за бага Kubernetes при переходе узла `Ready=False -> Unknown` ([#112733](https://github.com/kubernetes/kubernetes/issues/112733), [#109998](https://github.com/kubernetes/kubernetes/issues/109998)); разброс «короткое/длинное окно» вызван попаданием пробы на живую или мёртвую реплику, а NodeLocal DNSCache на стенде Cilium (`kube-proxy-replacement: strict`) вообще не участвует в DNS-трафике подов. Все таблицы и разбор — в [docs/dns-matrix.md](docs/dns-matrix.md).

### Две копии в разных namespace

Проверялось, не мешают ли друг другу две одинаковые копии одного чарта или кластера, установленные в разные namespace одного кластера. Тест (`test_coexistence`) ставит по две копии в `<namespace>-a` и `<namespace>-b`, проверяет изоляцию данных, метрик в VictoriaMetrics, отказ мастера копии `a` и удаление копии `b`. **Вывод:** все инварианты выполняются у всех четырёх вариантов — копии полностью изолированы по данным, метрикам и отказу мастера, а удаление `b` (включая PVC/PV) не задевает `a`. Таблица и ограничения по квоте SSD — в [docs/coexistence.md](docs/coexistence.md).

### Пропускная способность и задержка

Проверялось, даёт ли Valkey выигрыш по производительности относительно Redis и что важнее — движок или топология (один мастер с Sentinel против кластера из трёх шардов). Тест (`test_performance`) прогоняет 9 профилей нагрузки `redis-benchmark` (от 64 Б до 120 КиБ, смешанный профиль, задержка и насыщение) на всех четырёх вариантах со снятым мониторингом. **Вывод:** движок при одинаковой топологии даёт сопоставимые цифры (разница обычно до 15–20 %), а кратный выигрыш `valkey-operator` (2,4× по SET и 1,8× по GET на 64 Б) объясняется тремя мастерами — на один шард он медленнее любого Sentinel-варианта; на мелких пайплайнах узел 2 vCPU уже близок к пределу. Все 9 таблиц профилей и разбор — в [docs/benchmarks.md](docs/benchmarks.md).

## Какие проекты не тестируются и почему

Список неподходящих проектов и проектов, ждущих исправления, — в [docs/untested.md](docs/untested.md).

## Удаление

Команды и нюансы удаления стенда — в [docs/uninstall.md](docs/uninstall.md).

## Заключение: ответы на вопросы

**1. Переживают ли запись и чтение отказ мастера?**  
Да, все четыре варианта.

**2. Сколько длится переключение мастера?**  
В полном прогоне e2e минимальное время у `valkey-official` — 3,0 с; `redis-cloudpirates` — +13 % (3,4 с), `redis-groundhog2k` — +33 % (4,0 с), `valkey-operator` — +170 % (8,1 с). При отказе узла с мастером переключение заняло 5,4–6,5 с от остановки ВМ, при отказе зоны — 10,1–16,4 с.

**3. Как быстро проходит первая подтверждённая запись после обрыва?**  
Быстрее всего у `valkey-operator` — 8,8 с; `redis-groundhog2k` — +32 % (11,6 с), `redis-cloudpirates` — +45 % (12,8 с), `valkey-official` — +82 % (16,0 с). Запись в e2e подтверждается по всем репликам (`WAIT N`).

**4. Теряются ли записи, которые клиент получил подтверждёнными?**  
Нет: потерь 0 у всех четырёх вариантов. При `appendonly yes` и `appendfsync everysec` граница потери при полном отказе диска или всех копий — около секунды.

**5. Что происходит при отказе зоны?**  
Шесть подов с зональными PVC ждут возврата узлов в `Pending`, все 18 подов возвращаются в `Ready` за 250,8–265,2 с. Sentinel-мастера переключаются за 10,1–16,4 с; `valkey-operator` сохраняет `cluster_state:ok` при потере одного мастера и переходит в `cluster_state:fail` при потере двух. Детали — в [docs/zone-failure.md](docs/zone-failure.md).

**6. Что даёт плановое обслуживание узла?**  
Все шесть `kubectl drain` завершились за 8,8–63,5 с без таймаута и нарушения PDB. Восстановление после `uncordon` быстрее у `redis-groundhog2k` (5,1 с), медленнее у `valkey-operator` (+88 %); но `redis-groundhog2k` на последнем узле потерял кворум из-за устаревших IP в Sentinel ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)) до ручного `SENTINEL RESET redisha`.

**7. Когда Sentinel теряет кворум при отказе зоны — виноват кворум или DNS?**  
DNS (для FQDN-вариантов `redis-cloudpirates` и `valkey-official`): IP мёртвого пода CoreDNS остаётся в готовых `addresses` `kube-dns` 148,7–297,4 с после последнего ответа из-за `Ready=False -> Unknown` ([#112733](https://github.com/kubernetes/kubernetes/issues/112733), [#109998](https://github.com/kubernetes/kubernetes/issues/109998)). NodeLocal DNSCache на стенде с Cilium `kube-proxy-replacement: strict` не перехватывает трафик подов; `dnsConfig` в `values.yaml` ограничивает время одного запроса, но не окно удаления endpoint. Детали — в [docs/dns-matrix.md](docs/dns-matrix.md).

**8. Даёт ли Valkey выигрыш в производительности и что важнее — движок (Redis или Valkey) или топология (Sentinel или шардированный кластер)?**  
Топология важнее: при одинаковой схеме Sentinel разница между Redis и Valkey не превышает 15–20 %, как и разница между чартами `redis-cloudpirates` и `redis-groundhog2k`. Три шарда `valkey-operator` дают 2,4× по SET и 1,8× по GET на 64 Б за счёт трёх мастеров. Детали — в [docs/benchmarks.md](docs/benchmarks.md).

**9. Когда `valkey-operator` выигрывает, а когда нет?**  
Он выигрывает по суммарной пропускной способности на нескольких шардах (до 2,4× по SET и 2,6× по GET в `saturation-1kb`), когда нагрузка хорошо шардируется. Он проигрывает на одном шарде (на 20 % медленнее по SET и на 41 % по GET на 64 Б), при горячих ключах и мультиключевых операциях, а также по времени переключения (+170 %), возврату после `uncordon` (+88 %) и задержке `latency-1kb` p99 (+95 % к лучшему варианту).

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

**kubernetes/kubernetes**

- [#112733](https://github.com/kubernetes/kubernetes/issues/112733) — `markPodsNotReady` не срабатывает при переходе узла `Ready=False -> Unknown`: поды остаются `Ready=True`, а IP неотвечающего пода CoreDNS остаётся в готовых `addresses` сервиса `kube-dns`. Открыт, `triage accepted`, `good first issue`; воспроизводит цепочку нашего замера issue [#198](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/198). На исправление открыты PR [#140197](https://github.com/kubernetes/kubernetes/pull/140197) и [#141089](https://github.com/kubernetes/kubernetes/pull/141089), оба не смержены.
- [#109998](https://github.com/kubernetes/kubernetes/issues/109998) — endpoint не обновляется после shutdown узла: та же цепочка `True -> False -> Unknown`, которую `monitorNodeHealth` не обрабатывает для `False -> Unknown`. Открыт, `triage accepted`; более ранний issue того же механизма, в обсуждении #112733 назван исходным дубликатом.

**patsevanton/k8s-redis-valkey-lab**

- [#78](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/78) — воспроизведение дефекта OT-оператора на стенде, заменяет [#6](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/6): после отказа мастера пересозданный под не возвращается в кластер. На 0.28.1 не исправлено (релиз 2026-12-21 #1978 не затрагивает); логи и шаги — в upstream [#1978](https://github.com/OT-CONTAINER-KIT/redis-operator/issues/1978). Вариант выведен из стенда до появления upstream-исправления, повторить можно только после opt-in для `NODE_CONF_DIR`.
- [#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77) — `redis-groundhog2k`: после смены IP пода Sentinel помнит старый адрес, порог кворума растёт, и второй вытесненный под уже не переживается (`NOQUORUM`). Заменяет [#73](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/73); на чарте 2.5.6 кворум возвращает только `SENTINEL RESET`.
