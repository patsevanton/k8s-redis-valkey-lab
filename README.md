# Redis и Valkey в Kubernetes: Sentinel, кластерный режим и отказоустойчивость

Четыре варианта развёртывания Redis и Valkey работали одновременно на одних узлах Managed Kubernetes в Yandex Cloud и прошли одинаковые проверки: отказ мастера, узла и зоны, сетевой разрыв, деградацию сети, `drain` и проверку производительности. В прогонах с подтверждением записи всеми репликами подтверждённые записи сохранились. Но даже `writes_lost: 0` не означает, что варианты взаимозаменяемы: различаются время переключения, поведение при потере зоны, зависимость от DNS и суммарная пропускная способность.

## Что сравнивали

| Вариант | Чарт и конфигурация | Топология | Размещение Sentinel |
| --- | --- | --- | --- |
| `redis-groundhog2k` | [groundhog2k/redis 2.5.6](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis), [values](helm/redis-groundhog2k/values.yaml) | [Redis 8.12.2](https://github.com/redis/redis), репликация | Сайдкар в поде данных |
| `redis-cloudpirates` | [CloudPirates/redis 0.42.11](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis), [values](helm/redis-cloudpirates/values.yaml) | [Redis 8.12.2](https://github.com/redis/redis), репликация | Сайдкар в поде данных |
| `valkey-official` | [valkey/valkey 1.1.1](https://github.com/valkey-io/valkey-helm/tree/main/valkey), [values](helm/valkey-official/values.yaml) | [Valkey 9.2.2](https://github.com/valkey-io/valkey), репликация | Отдельные поды |
| `valkey-operator` | [valkey/valkey-operator 0.10.1](https://github.com/valkey-io/valkey-operator), оператор v0.10.0, [values](helm/valkey-operator/values.yaml) | [Valkey 9.2.2](https://github.com/valkey-io/valkey), три шарда, у каждого мастер и реплика | Нет, мастера выбирает кластер |

Во всех вариантах включены AOF (`appendonly yes`, `appendfsync everysec`), `redis_exporter` и класс хранения `yc-network-ssd`.

![Размещение подов по зонам](docs/placement.svg)

У Helm-вариантов поды разложены 1/1/1 по зонам через `topologySpreadConstraints`. У `valkey-operator` параметр `scheduling.zone.pinning` назначает зоны при создании подов: мастера шардов оказываются в зонах a/d/f, реплика каждого шарда — в соседней зоне. Поды самого оператора на схеме не показаны.

### Sentinel или кластерный режим

Sentinel подходит, когда данные и запись помещаются на один узел и нужна семантика единого пространства ключей: `MULTI`, Lua с несколькими ключами, `SCAN` по всему набору и несколько логических баз.

Кластерный режим нужен, когда данные или запись не помещаются на один узел. Взамен остаются `db0`, мультиключевые операции только внутри одного слота по хеш-тегам и требование cluster-aware клиента.

![Сравнение схем: репликация + Sentinel и кластер](docs/compare.svg)

## Как проверяли

Сценарии и их автоматизация описаны в [e2e/README.md](e2e/README.md) и [e2e/DESIGN.md](e2e/DESIGN.md). Использовались такие проверки:

- удаление пода текущего мастера;
- остановка одной ВМ с узлом Kubernetes, когда второй узел в той же зоне остаётся жив;
- остановка обеих ВМ одной зоны;
- последовательный `kubectl drain` всех шести узлов и `uncordon`;
- полный сетевой разрыв между зонами и деградация канала через [Chaos Mesh 2.8.10](https://github.com/chaos-mesh/chaos-mesh) `NetworkChaos`;
- девять профилей `redis-benchmark` для каждого варианта.

![Стенд: сеть, зоны и точки входа](docs/stand.svg)

Сводная таблица ожидаемого поведения при разных отказах — в [docs/failover.md](docs/failover.md).

Для сопоставимого отказа узла мастера заранее переводились в целевую зону, после чего две её ВМ останавливались по очереди. В базовой серии на останавливаемых ВМ не было CoreDNS: влияние его мёртвого endpoint проверялось отдельно. Время в сценариях узла и зоны отсчитывается от начала `yc compute instance stop`, при отказе мастера — от удаления пода.

Во время отказов непрерывно шла запись с монотонным счётчиком. Клиент подтверждал её через `WAIT`, после восстановления тот же поток проверялся на потери. Для Sentinel-схем `WAIT 2` означает подтверждение обеими репликами, для кластера `WAIT 1` — единственной репликой шарда. При отказе зоны и в сетевом разделении Sentinel использовал `WAIT 1`: на живой стороне оставалась только одна реплика. Такой уровень подтверждения не гарантирует RPO=0.

Время первой подтверждённой записи не равно времени до первого `SET`, принятого новым мастером. У Sentinel после удаления пода мастера `WAIT 2` дополнительно ждёт возврата и ресинхронизации пересозданного пода. Для RPO=0 засчитывается только подтверждение всеми репликами.

Ниже приведены результаты профиля, в котором мастер и Sentinel анонсируют адреса по FQDN, а не по IP. Исторические результаты `redis-groundhog2k` с анонсом по IP явно отделены в документации.

## Отказоустойчивость

### Отказ мастера

После удаления пода мастера Sentinel-схемы выбрали нового за 3,2–6,7 с, `valkey-operator` — за 9,2 с. Первая запись, подтверждённая всеми репликами, прошла за 8,6–19,8 с от обнаружения мастера.

| Вариант | Новый мастер, с | Первая запись, подтверждённая репликами, с |
| --- | ---: | ---: |
| `redis-cloudpirates` | 3,2 | 19,8 |
| `redis-groundhog2k` | 4,3 | 12,2 |
| `valkey-official` | 6,7 | 14,2 |
| `valkey-operator` | 9,2 | 8,6 |

![Отказ мастера: новый мастер и первая подтверждённая запись](docs/failover-master.svg)

Сумма времени выбора мастера и подтверждения записи составила 16,5–23,0 с. Потерь подтверждённых записей не было ни у одного варианта: на вариант пришлось 928–1597 подтверждённых записей, потеряно 0. Подробности и таблица потерь — в [docs/failover-master.md](docs/failover-master.md#отказ-мастера).

### Отказ узла

Остановка ВМ проверяет не только выбор мастера, но и переезд подов с зональными PVC на второй узел той же зоны. В серии из двух остановок узел становился `NotReady` через 7,7–9,1 с, затронутые поды становились `Ready` на втором узле через 70,9–106,5 с, задержка `Multi-Attach` составила 10,5–13,2 с. Узел возвращался в `Ready` через 236–240 с, то есть позже переезда подов. Методика и таблицы — в [docs/node-failure.md](docs/node-failure.md).

![Отказ узла: поды переезжают на второй узел своей зоны](docs/node-failure.svg)

![Отказ узла: время смены мастера, Multi-Attach, Ready и возобновления записи](docs/node-failure-times.svg)

### Отказ зоны: Sentinel

При потере всех узлов зоны поды с зональными PVC не могут переехать в другую зону: замена остаётся в `Pending` до возврата узлов. Планировщик, кворум и хранилище здесь проверяются вместе.

В двух прогонах с мастером `redis-cloudpirates` в останавливаемой зоне новый мастер появлялся за 7,2–8,1 с, все поды возвращались в `Ready` через 233,6–458,4 с, подтверждённые записи не терялись. Пока Kubernetes держал в `kube-dns` адрес CoreDNS из упавшей зоны, команды Sentinel висели или падали, а `ckquorum` показывал `NOQUORUM` или `OK 2 usable`; после удаления адреса кворум возвращался к 3 из 3.

#### Почему DNS влияет на отказоустойчивость

У всех трёх Sentinel-вариантов адреса мастера и Sentinel в текущем профиле анонсируются по FQDN. Поэтому работоспособность Sentinel зависит не только от большинства живых экземпляров, но и от того, может ли он разрешить эти имена.

В пяти повторах остановки узла с CoreDNS под переставал отвечать через 8,6–15,2 с после начала остановки. Его IP оставался в готовых `addresses` сервиса `kube-dns` ещё 148,7–297,4 с после последнего ответа и ни разу не перешёл в `notReadyAddresses`.

Узел проходил `Ready=False` через 3,5–7,8 с и `Ready=Unknown` через 63,9–66,5 с. Адрес исчезал по истечении стандартных 300 с toleration либо одновременно с ранним возвратом узла. Такое поведение совпадает с описанным в [kubernetes#112733](https://github.com/kubernetes/kubernetes/issues/112733) и [kubernetes#109998](https://github.com/kubernetes/kubernetes/issues/109998): при переходе `Ready=False -> Unknown` поды не помечаются неготовыми, и endpoint остаётся в обслуживании.

![DNS-путь пода и мёртвый endpoint CoreDNS](docs/dns-path.svg)

Sentinel разрешает FQDN при новых подключениях. Запрос может попасть на живую реплику CoreDNS или на мёртвый backend. Во втором случае синхронный `getaddrinfo` блокирует поток Sentinel. Два живых Sentinel из трёх формально составляют большинство, но команды к ним могут висеть или падать по таймауту. У `valkey-official` без `dnsConfig` один запрос мог занимать около 20 с, у `redis-cloudpirates` настройки `timeout: 1`, `attempts: 2` ограничивают его примерно двумя секундами. После удаления мёртвого endpoint кворум возвращается к 3 из 3.

![Sentinel с FQDN-адресами и мёртвый endpoint CoreDNS](docs/dns-fqdn.svg)

Разброс окна объясняется моментом первого успешного запроса. Короткое окно означает, что одна из ранних попыток попала на живую реплику до удаления endpoint. Это ещё не устойчивое восстановление: следующие запросы снова могут попасть на мёртвый адрес. Длинное окно продолжается до удаления endpoint. Все результаты — в [docs/dns-coredns.md](docs/dns-coredns.md).

![Почему окно бывает и коротким, и длинным: таймлайн](docs/dns-window.svg)

Для `valkey-operator` важен не только отказ шарда, но и раскладка мастеров. Если в упавшей зоне был один мастер из трёх, кластер сохранял `cluster_state:ok`. Если там оказывались два мастера, оставшаяся реплика не могла получить большинство, и кластер переходил в `cluster_state:fail`: слоты оставались назначенными, но часть из них не обслуживалась.

### NodeLocal DNS и окно недоступности Sentinel при отказе узла с репликой CoreDNS

Сейчас NodeLocal DNSCache 1.23.0 установлен постоянно Helm-чартом [lablabs/node-local-dns 2.1.0](https://github.com/lablabs/k8s-nodelocaldns-helm). `CiliumLocalRedirectPolicy` направляет запросы подов к `10.96.0.2` в локальный под NodeLocal, а `resolv.conf` подов остаётся штатным.

Исторические сравнения до перехода на постоянный LRP не доказали, что NodeLocal сокращает окно. При полном отключении CoreDNS на 180 с окно составило 210,8 с с NodeLocal против 213,9 с без него. В одном повторе отказа узла получилось 0,0 с против 10,2 с, но время жизни мёртвого endpoint (290,0 против 293,1 с) и готовность CoreDNS (343,2 против 341,9 с) почти совпали, а известный разброс окон составляет 5–297 с. NodeLocal снижает нагрузку на CoreDNS и может перекрыть короткий сбой кэшем в пределах TTL, но не удаляет мёртвый IP из Endpoints. Разбор — в [docs/dns-nodelocal.md](docs/dns-nodelocal.md).

### Отказ зоны: Возврат мастера шарда valkey-operator после failover

`scheduling.zone.pinning` задаёт зону пода при создании, но не возвращает роль мастера после восстановления. В версии v0.10.0 после отказа узла в зоне F мастером шарда 2 стал под `2-1-0` в зоне A; после восстановления исходный под `2-0-0` в зоне F остался репликой. При последующем отказе зоны A там оказались два мастера из трёх, и кластер ушёл в `cluster_state:fail`. Вернуть раскладку 1/1/1 можно было только вручную через `CLUSTER FAILOVER`.

![valkey-operator: после отказа зоны F мастер шарда 2 перешёл на 2-1-0 в зоне A](docs/zone-failure-shards-origin.svg)

Пока зона F недоступна, под мастера M2 находится в `Pending`, а реплика в зоне A становится мастером шарда 2.

![valkey-operator: раскладка мастеров 2/1/0 после восстановления зоны](docs/zone-failure-shards-before.svg)

После восстановления зоны поды возвращаются, но роли сами не перераспределяются.

![valkey-operator: два мастера оказались в упавшей зоне A](docs/zone-failure-shards-fail.svg)

Реплики `0-1-0` и `2-0-0` живы, но без большинства мастеров повыситься не могут. Слоты шардов 0 и 2 не обслуживаются.

Исправление сделано в PR [#617](https://github.com/valkey-io/valkey-operator/pull/617) по issue [#311](https://github.com/valkey-io/valkey-operator/issues/311) и вошло в [v1.0.0-rc1](https://github.com/valkey-io/valkey-operator/releases/tag/v1.0.0-rc1) от 16 декабря 2026:

- в API `valkey.io/v1beta1` появился блок `failover.failback` с `mode: Enabled` и `quietPeriodSeconds` (по умолчанию 300 с). По умолчанию failback выключен и включается явно;
- возврат выполняется штатным `CLUSTER FAILOVER` на `node-index=0`, когда под `Ready`, синхронизирован с мастером и шард стабилен.

Стенд ставит чарт 0.10.1 с оператором v0.10.0, где failback ещё нет. Версия `v1.0.0-rc1` остаётся prerelease, а CRD для 1.0 пока не поставляется Helm-чартом. Подробности отказа зоны — в [docs/zone-failure.md](docs/zone-failure.md).

### Плановое обслуживание: drain узла

Сценарий по очереди выполняет `kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` на всех шести узлах, затем возвращает их через `uncordon`.

В текущем FQDN-профиле все варианты сохранили `healthy_after_drain=true` на каждом узле и `restored=true`. Максимальное время восстановления после `uncordon` заняло 6,0 с у `redis-cloudpirates`, 6,4 с у `redis-groundhog2k` и 9,9 с у `valkey-official` и `valkey-operator`.

Пять drain завершились за 8,9–73,8 с. Шестой упёрся в таймаут 120 с на подах vmselect и `valkey-valkey-cluster-0-1-0`, но после `uncordon` здоровье и восстановление вариантов не пострадали. Таблицы — в [docs/drain.md](docs/drain.md).

### Потеря сети между зонами

Chaos Mesh `NetworkChaos` в режиме `partition` на 60 с полностью разрывает трафик между одной зоной и остальными. Узлы и диски остаются живы.

Два Sentinel из трёх в живых зонах выбирали нового мастера за 1,1 с. В отчёте фиксировался split-brain с `masters_max: 2`: старый мастер оставался в изолированной зоне, новый работал в живых. После снятия правил репликация, здоровье и кворум восстанавливались, `writes_lost: 0`.

У `valkey-operator` изолировалась зона с большинством мастеров шардов. Кластер переходил в `cluster_state:fail`, до 5461 слота не обслуживались, после снятия правил возвращались `cluster_state:ok` и все 16384 слота. Подтверждённые записи не потерялись и здесь.

![Потеря сети между зонами: DROP в обе стороны через Chaos Mesh NetworkChaos](docs/network-partition.svg)

### Деградация сети между зонами

В режиме `network_degradation` на 60 с добавлялись задержка 150 мс, джиттер 50 мс и потери 10 % пакетов. Мастер не менялся ни у одного варианта, split-brain не наблюдался. Первая запись в окне подтверждалась через 0,1–1,1 с, `writes_lost: 0`, репликация восстанавливалась за 1,1 с после снятия правил. У `valkey-operator` были `cluster_fail_seen: false` и `slots_fail_max: 0`.

В отдельном историческом прогоне с потерями 50–80 % Sentinel переключал мастера за 12,3–12,5 с: `redis-cloudpirates` и `redis-groundhog2k` при 50 %, `valkey-official` только при 80 %. Порог задаёт `down-after-milliseconds 5000` плюс время выбора и повышения реплики. Методика и таблицы — в [docs/network-partition.md](docs/network-partition.md).

![Деградация сети между зонами: netem 150 мс, джиттер 50 мс, потери 10 %](docs/network-degradation.svg)

### FQDN-режим redis-groundhog2k: `haMode.useDnsNames`

В IP-профиле `redis-groundhog2k` после пересоздания подов копил устаревшие адреса Sentinel: `num-other-sentinels` рос, а `ckquorum` мог показывать `NOQUORUM`. После серии смен IP кворум возвращал только `SENTINEL RESET redisha` ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77), upstream [#1640](https://github.com/groundhog2k/helm-charts/issues/1640)); поведение Sentinel описано в [redis/redis#6194](https://github.com/redis/redis/issues/6194) и [redis/redis#2284](https://github.com/redis/redis/issues/2284).

Режим `haMode.useDnsNames: true` убирает накопление старых IP. После одноразового `SENTINEL RESET redisha` при миграции шесть пересозданий подов, `drain`, сетевые сценарии, отказ узла и отказ зоны оставили в списках Sentinel только FQDN: `num-other-sentinels` оставался равным 2, `ckquorum` — `OK 3 usable Sentinels`. Сейчас этот режим включён в [values](helm/redis-groundhog2k/values.yaml).

Цена перехода — та же DNS-зависимость, что у остальных FQDN-вариантов. При полном отключении CoreDNS на 180 с окно оставалось около 214 с независимо от `dnsConfig`. В этой проверке настройки `timeout: 1`, `attempts: 2`, `ndots: 2` сокращали худший случай одного вызова Sentinel с 5,008 до 1,182 с, но не убирали зависания на мёртвом endpoint. В `zone`-ячейках окна 195,2 и 25,8 с нельзя приписать только `dnsConfig`: различались размещение мастера и время возврата узла, а отдельные отказы с `dnsConfig` продолжались до 113,6 с.

В чарте groundhog2k 2.5.6 нет значения `dnsConfig`, поэтому его задают патчем StatefulSet или kustomize. Подробности и DNS-матрица — в [docs/groundhog2k-fqdn.md](docs/groundhog2k-fqdn.md).

## Пропускная способность и задержка

`test_performance` включает девять профилей `redis-benchmark` для каждого варианта: 36 запусков от 64 Б до 120 КиБ, смешанную нагрузку, задержку без пайплайна и насыщение. Для Redis и Valkey используется один закреплённый образ клиента. Клиент стоит в соседней зоне с мастером, мониторинг на время проверок снят: иначе на результат влияли бы версия клиента, loopback и фоновая нагрузка. Во всех запусках мастер не переключался, повторов `redis-benchmark` не было, AOF успевал за записью, вытеснений не было.

Результаты `pipeline-64b`:

| Вариант | SET, тыс/с | GET, тыс/с | GET p99, мс |
| --- | ---: | ---: | ---: |
| `redis-cloudpirates` | 103,20 | 478,4 | 7,2 |
| `redis-groundhog2k` | 130,13 | 543,6 | 3,7 |
| `valkey-official` | 119,81 | 498,6 | 5,0 |
| `valkey-operator` | 322,35 | 906,1 | 8,2 |

Что показывают профили:

- **Движок не даёт устойчивого преимущества при одинаковой топологии.** У `valkey-official` против `redis-cloudpirates` на 64 Б SET выше на 16 %, GET — на 4 %. На 1 КиБ SET выше на 55 %, а GET ниже на 20 %. В `mixed-1kb` SET выше на 73 %, GET почти равен.
- **Упаковка чарта в этом прогоне влияет сильнее движка.** `redis-groundhog2k` и `redis-cloudpirates` используют один движок и одну топологию, но на 64 Б groundhog2k даёт на 26 % больше SET и на 14 % больше GET. На 1 КиБ разница составляет +83 % по SET и +5 % по GET. Разница относится к сайдкарам и раскладке подов, а не к различию Redis и Valkey.
- **Кластер выигрывает суммарно за счёт трёх мастеров.** В `pipeline-64b` это 2,5× по SET и 1,7× по GET к лучшему Sentinel-варианту. В пересчёте на шард получается около 107 тыс. SET и 302 тыс. GET, то есть на 17 % и 44 % меньше, чем у `redis-groundhog2k`. В `saturation-1kb` кластер даёт 348,7 тыс. GET против 139,3 тыс. у лучшего Sentinel-варианта, снова 2,5×. SET в этом профиле не сравнивается с write-профилями: там другой пайплайн записи, 2×2 против 6×4.
- **Задержка без пайплайна измеряет прежде всего RTT.** В `latency-1kb` p99 составляет 8,2 мс у кластера против 3,8 мс у `redis-groundhog2k`. Это одиночный клиент без пайплайна, а пропускная способность кластера в таблице суммируется по трём шардам. Серверная p99 составляет единицы–десятки микросекунд, поэтому разница не означает более медленный движок.

На мелких пайплайнах пиковая загрузка CPU узла достигала 58–76 %. Все девять таблиц, параметры клиентов и разбор — в [docs/benchmarks.md](docs/benchmarks.md).

## Две копии в разных namespace

Две одинаковые копии каждого варианта устанавливались в `<namespace>-a` и `<namespace>-b`. Проверялись изоляция данных и метрик VictoriaMetrics, отказ мастера копии `a` и удаление копии `b` вместе с PVC/PV.

У всех четырёх вариантов копии оказались изолированы: удаление `b` не задело `a`. Таблица и ограничения по квоте SSD — в [docs/coexistence.md](docs/coexistence.md).

## Что выбрать

Ничего не выбираем: Sentinel-схемы не выбираем из-за [проблем с CoreDNS](docs/dns-coredns.md), а `valkey-operator` ждём новую версию.

У [valkey-operator](https://github.com/valkey-io/valkey-operator) в v0.10.0 после failover нужно контролировать раскладку мастеров по зонам: автоматический [failback](https://github.com/valkey-io/valkey-operator/blob/v1.0.0-rc1/docs/valkeycluster.md#failback) появился только в [v1.0.0-rc1](https://github.com/valkey-io/valkey-operator/releases/tag/v1.0.0-rc1) ([PR #617](https://github.com/valkey-io/valkey-operator/pull/617), [issue #311](https://github.com/valkey-io/valkey-operator/issues/311)). Стенд ставит [чарт 0.10.1](https://github.com/valkey-io/valkey-operator) с оператором v0.10.0 ([values](helm/valkey-operator/values.yaml)); версия [v1.0.0-rc1](https://github.com/valkey-io/valkey-operator/releases/tag/v1.0.0-rc1) остаётся prerelease, а CRD для 1.0 пока не поставляется Helm-чартом. Подробности — в [docs/zone-failure.md](docs/zone-failure.md).

## Как повторить

- [docs/stand.md](docs/stand.md) — развёртывание кластера и kubeconfig; установка [NodeLocal DNSCache](docs/stand.md#nodelocal-dnscache);
- [operators/valkey/valkey-cluster.yaml](operators/valkey/valkey-cluster.yaml) — CR `ValkeyCluster`;
- [helm/node-local-dns/values.yaml](helm/node-local-dns/values.yaml) — конфигурация NodeLocal DNS;
- [docs/monitoring.md](docs/monitoring.md) — VictoriaMetrics K8s Stack, Traefik, Grafana, скрейпы и дашборд;
- [chaos/README.md](chaos/README.md) и [chaos/values.yaml](chaos/values.yaml) — установка Chaos Mesh и сетевые эксперименты;
- [docs/untested.md](docs/untested.md) — проекты, которые не вошли в сравнение и почему;
- [docs/uninstall.md](docs/uninstall.md) — удаление стенда.
