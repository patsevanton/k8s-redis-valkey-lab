# e2e: дизайн

Документ описывает набор e2e-проверок для четырёх вариантов поставки Redis/Valkey в этом репозитории: один набор сценариев, тонкий адаптер на вариант, общие инварианты, время как метрика отчёта, а не как pass/fail.

## 1. Цель

Заменить ручные сценарии из `README.md` («Отказоустойчивость») на воспроизводимый прогон, который:

- проверяет одни и те же инварианты у всех четырёх вариантов;
- измеряет RTO и потерю подтверждённых записей (RPO) на одинаковой нагрузке;
- пишет отчёт, из которого таблицы для статьи собираются без ручного копирования имён подов и секунд;
- ловит регрессии при обновлении чартов, образов и операторов.

Не входит в задачу: проверка auth/TLS и проверка миграции данных между вариантами. Пропускная способность и задержка входят: `test_performance` меряет их одинаковым клиентом на одинаковых профилях (5.8).

## 2. Режимы запуска

| Режим | Где | Что прогоняется | Когда |
|---|---|---|---|
| `pr` (по умолчанию) | без кластера | `helm template` чартов четырёх вариантов и `node-local-dns`, `kubeconform`, `yamllint`, проверка CR по CRD, юнит-тесты | каждый pull request |
| `cluster` | существующий стенд | установка, отказ мастера, RPO | при отладке |
| `performance` | существующий стенд | профили пропускной способности и задержки | отдельным маркером |
| `destructive` | существующий стенд | `kubectl drain` узла, сетевой `partition`/`degradation` через Chaos Mesh | только с `E2E_ALLOW_DESTRUCTIVE=1` на эфемерном стенде |
| `dns_matrix` | существующий стенд | отказ CoreDNS и узла с постоянным NodeLocal DNSCache | с `E2E_DNS_MATRIX=1` и `E2E_ALLOW_DESTRUCTIVE=1`, отдельно |
| `coexistence` | существующий стенд | две копии каждого варианта в разных namespace | отдельным маркером |
| `nightly` (план) | эфемерный стенд | обычный набор без `destructive`; сеть, drain, DNS и отказ узла/зоны — отдельными проходами | по расписанию |

Сценарии делятся на две группы по разрушительности, и это деление — главное ограничение дизайна:

- **локальные для варианта**: отказ мастера, потеря данных, возврат пода. Четыре варианта можно гонять параллельно: удаление пода одного релиза не затрагивает остальные.
- **общие для стенда**: drain, отказ узла, отказ зоны. Роняют все четыре варианта сразу, поэтому идут отдельной фазой и только на эфемерном стенде. Drain дополнительно требует явного `E2E_ALLOW_DESTRUCTIVE=1`.

![e2e: режимы, сценарии и отчёт](e2e-flow.svg)

## 3. Структура

```
e2e/
  DESIGN.md                 # этот файл
  README.md                 # как запускать
  pyproject.toml            # зависимости и настройки pytest
  conftest.py               # kubeconfig, выбор вариантов, артефакты, cleanup
  checks/
    render.py               # pr-проверки без pytest
  lab/
    cluster.py              # обёртка над kubeconfig, exec, watch, port-forward
    models.py               # Node, Health, LabError
    workload.py             # writer: монотонный счётчик, подтверждённые ключи
    perf.py                 # redis-benchmark: профили, хеш-теги, разбор CSV
    parsing.py              # разбор SENTINEL, CLUSTER NODES, INFO
    rpo.py                  # расчёт потери по подтверждённым записям
    report.py               # JSON + markdown
    stand.py                # флаги разрушительных сценариев, stop_node/start_node
    dns.py                  # CoreDNS: реплики, NodeLocal DNSCache, проба
    chaos.py                # Chaos Mesh: NetworkChaos, статус Injected и уборка CR
    partition.py            # writer в поде, снимки, split-brain, потеря ключей
  variants/
    base.py                 # интерфейс Variant + общие проверки
    cloudpirates.py
    groundhog2k.py
    valkey_official.py
    valkey_operator.py
  scenarios/
    conftest.py            # фикстуры варианта, отчёта и артефактов
    helpers.py             # общие ожидания и повторы
    test_install.py
    test_failover.py        # включает проверку RPO (5.2) и возврата пода (5.6)
    test_performance.py
    test_node_failure.py    # две остановки ВМ в одной зоне, NodeLocal DNSCache, RPO
    test_zone_failure.py    # план
    test_dns_matrix.py      # отказ CoreDNS и узла с постоянным NodeLocal DNSCache
    test_network_partition.py  # сетевой partition и деградация через Chaos Mesh
    test_drain.py           # настоящий kubectl drain, за E2E_ALLOW_DESTRUCTIVE=1
    test_coexistence.py     # две копии каждого варианта в разных namespace
  tests/                    # юнит-тесты парсеров, отчёта и нагрузки
  artifacts/                # .gitignore
```

Файлы с пометкой «план» в репозитории ещё не реализованы; что уже есть — в `e2e/README.md`, раздел «Что уже есть и чего нет».

`lab/` — то, что не знает про конкретный вариант. `variants/` — то, что знает только про один вариант. `scenarios/` — то, что знает только про инварианты.

## 4. Интерфейс Variant

Адаптер отвечает на вопросы «кто мастер», «как записать», «здоров ли вариант». Сценарии ничего не знают про Sentinel, `CLUSTER NODES` и имена контейнеров.

```python
class Variant(Protocol):
    name: str                      # redis-cloudpirates, valkey-official, ...
    kind: Literal["sentinel", "cluster"]
    namespace: str

    def install(self) -> None: ...                    # helm install / kubectl apply
    def uninstall(self) -> None: ...                  # helm uninstall, PVC не трогаем
    def wait_ready(self, timeout: str) -> None: ...

    def master(self) -> Node: ...                     # pod, ip, port, role
    def replicas(self) -> list[Node]: ...
    def nodes(self) -> list[Node]: ...                # все поды данных

    def health(self) -> Health: ...                   # кворум Sentinel / состояние слотов
    def redis(self, node: Node | None = None) -> Redis: ...   # клиент к мастеру
    def restart_pod(self, pod: str, force: bool = False) -> None: ...

    def describe(self) -> dict: ...                   # версии, чарт, образ — в отчёт
```

Правила, которые держат адаптер тонким:

- `master()` — единственное место, где живёт знание про Sentinel и про кластер. У Sentinel-вариантов это `SENTINEL get-master-addr-by-name <masterGroup>`, у кластерных — `CLUSTER NODES` и покрытие слотов. Возвращается всегда `Node`, а не «сырой» адрес.
- `health()` возвращает структуру, а не строку: `quorum` (сколько Sentinel отвечает), `slots_assigned`, `slots_fail`, `cluster_state`, `ready`. Сценарии сравнивают поля, а не парсят вывод CLI.
- Клиент к Redis берётся через `port-forward` на конкретный под, а не через сервис: сервис у разных вариантов указывает то на мастера, то на любой под, а для записи нужен именно мастер.
- Всё, что различается (имя контейнера, пароль, ACL-пользователь, порт Sentinel, имя master-группы), — поля класса, а не ветвления в сценариях.

Четыре реализации: `redis-cloudpirates`, `redis-groundhog2k` (Sentinel, сайдкар), `valkey-official` (Sentinel, отдельные поды), `valkey-operator` (кластер, шард = свой StatefulSet, имя пода в `status.podName`).

## 5. Сценарии

Общая схема каждого: предусловие → действие → ожидание → инварианты → метрики. Время пишется в отчёт и не является условием прохождения.

### 5.1 Отказ мастера под нагрузкой (`test_failover`)

1. Запустить writer: `SET {lab}:k:<seq> <payload>` с монотонным `seq`; общий хеш-тег держит ключи в одном слоте, чтобы у кластерных вариантов запись не получала `MOVED`. Запись подтверждается только после `WAIT N <ms>`, где N — число реплик варианта. Префилл до 400 МБ не выполняется: writer пишет с начала сценария, объём задаёт `E2E_PAYLOAD_BYTES`.
2. Дождаться устойчивой записи (`E2E_STABILIZE_S`, по умолчанию 30 с).
3. Удалить под мастера: `restart_pod(master)`.
4. Ждать: новый мастер (`master()` меняется), первая успешная запись, восстановление здоровья варианта, затем возврат пересозданного пода в роль реплики (5.6).
5. Остановить writer, собрать метрики, проверить инварианты. Смену мастера проверяем по `t_master_changed_s`, а не по имени пода в конце: у `valkey-operator` роль primary закреплена за именем ValkeyNode, и оператор после пересоздания пода возвращает её на прежнее имя (failback), поэтому имя в конце зависит от того, успел ли failback до снятия метрик.

Метрики: `t_master_changed_s`, `t_first_write_s`, `t_recovery_s`, `t_pod_return_s`, `writes_sent`, `writes_confirmed`, `write_rate_per_s`, `errors` (по типам: `READONLY`, `MOVED`, `CLUSTERDOWN`, таймаут и др.). В отчёт попадают два сценария: `failover` (RTO, `pod_returned` и остальные инварианты) и `data_loss` (RPO).

### 5.2 Потеря подтверждённых записей (проверка RPO в `test_failover`)

Тот же прогон, что 5.1, с проверкой RPO: непрерывный префикс подтверждённых записей сравнивается с тем, что реально есть на узлах после отказа; считается максимальный пропущенный `seq`. Предел в записях — `max(1, скорость × окно RPO)` (окно по умолчанию 1 с, `E2E_RPO_WINDOW_S`); потеря в пределах предела — инвариант `rpo_ok`, больше — провал сценария `data_loss`. Метрики: `confirmed_max`, `present_max`, `writes_lost`, `max_missing_seq`, `loss_window_s`, `rpo_limit`.

### 5.3 Отказ узла (`test_node_failure`)

Две последовательные остановки ВМ (`yc compute instance stop`) в одной целевой зоне, чтобы гарантированно задеть мастера всех четырёх вариантов без сведения их на одну ВМ:

- **Подготовка:** перевести мастеров всех четырёх вариантов на поды целевой зоны (у `valkey-operator` сохранить раскладку мастеров 1/1/1 по зонам).
- **Изоляция CoreDNS:** на останавливаемой ВМ не должно быть реплики CoreDNS (влияние мёртвого endpoint CoreDNS проверяется только отдельной серией, см. 5.7 и issue #253).
- **Предусловия перед каждой остановкой:** отсутствие реплики CoreDNS на целевой ВМ; у Sentinel-вариантов, проверяемых на этом шаге, целевой под — текущий мастер (`role:master`), `ckquorum` — `OK 3 usable`, в списках Sentinel нет старых IP; у `valkey-operator` на шаге, где проверяется его мастер, — раскладка мастеров 1/1/1 и `cluster_state:ok` (на другом шаге достаточно `cluster_state:ok` и `cluster_slots_fail:0`).
- **Метрики от единого `T0`** (начало вызова `yc compute instance stop`): `t_not_ready_s`, `t_stop_call_end_s`, `+try-failover` / `+switch-master` (или время принятия failover у `valkey-operator`), `t_pod_running_s`, `t_pod_ready_s`, задержка `Multi-Attach`, время возврата кворума (`OK 3 usable`) или `cluster_state:ok`, `writes_lost` через `WAIT`.
- **Инварианты:** мастер сменился, кворум/слоты восстановились, writer продолжил запись без потерь сверх RPO.
- **Возврат и очистка перед второй остановкой:** дождаться `Ready` узла и подов, удалить `ContainerStatusUnknown`, снять taint-и `node.cloudprovider.kubernetes.io/shutdown`, `node.kubernetes.io/unreachable`, `node.kubernetes.io/not-ready`, повторно проверить мастера и кворум/слоты.

Только на эфемерном стенде. Подробная методика — в `docs/node-failure.md`.

Сценарий запускается маркером `cluster` с `E2E_ALLOW_DESTRUCTIVE=1` и проверяет уже установленные варианты (установка — `test_install`). Артефакты — `node-failure-step-1.json` и `node-failure-step-2.json` в каталоге прогона: для каждого шага пишутся цель, предусловия, метрики от единого `T0`, детали по вариантам, возврат узла и очистка; инварианты по шагу с отказом мастера каждого варианта пишутся в `report.json`. После обоих шагов восстанавливается `kube-dns-autoscaler`.

### 5.4 Отказ зоны (`test_zone_failure`)

Остановка всех узлов одной зоны (при `node_count = 3`, по одному узлу в зоне, это один узел; при шести узлах — оба). Инварианты: вариант сохранил кворум/слоты, запись возобновилась, под из отказавшей зоны `Pending` (для PVC) — это ожидаемо, а не провал. Отдельно фиксируется DNS-окно: время, в которое Sentinel не отвечает на команды, и что при этом происходит с кворумом. Только на эфемерном стенде.

### 5.5 Drain (`test_drain`)

`kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=...` узла, затем `uncordon` в `finally`. Сценарий общий для стенда: на каждом узле стоят поды всех четырёх вариантов.

Инварианты: `healthy_after_drain` — вариант сохранил кворум или слоты, пока узел был в `cordon`; `restored` — узел вернулся в `Ready`, а варианты — в готовность. Метрика `drain_completed` — это не инвариант: при строгом spread поду некуда встать, пока узел в `cordon`, и drain заканчивается таймаутом. Артефакт хранит по каждому узлу вытесненные поды, время и хвост вывода kubectl.

### 5.6 Возврат пода в кластер (входит в `test_failover`)

Отдельного сценария и файла `test_pod_return.py` нет: проверка выполняется в `test_failover` после восстановления здоровья варианта. Ждём возврата пересозданного пода в роль реплики: у Sentinel — `role:slave` и `master_link_status:up` в `INFO replication` пода; у кластера — `CLUSTER NODES` знает под как replica и `cluster_slots_fail:0`. Инвариант — `pod_returned`, время возврата — метрика `t_pod_return_s`; таймаут задаёт `E2E_POD_RETURN_TIMEOUT_S` (по умолчанию равен `E2E_RECOVERY_TIMEOUT_S`). У `valkey-operator` учитывается failback: после возврата под может снова стать primary, и это отличается от одиночного мастера без слотов — primary без слотов возвратом не считается. Имя пода и роль primary не кэшируются, а определяются по статусу. В артефакт `*-failover.json` в секцию `pod_return` на момент проверки или таймаута пишутся ожидаемая роль, фактическое состояние пода (`phase`, `ready`, IP, узел), `INFO replication`, `CLUSTER NODES`/`CLUSTER INFO` и причина `reason`: так видно, не вернул оператор под или тест не дождался его готовности.

### 5.7 DNS-матрица: окно Sentinel при отказе CoreDNS или узла (`test_dns_matrix`)

Отдельный сценарий: сколько длится окно, когда DNS не отвечает, у `redis-cloudpirates` с постоянно установленным NodeLocal DNSCache. Проверяется только `redis-cloudpirates` — по условию issue #123 влияние кэша на остальные Redis/Valkey-варианты не требуется.

Ячейки матрицы (2 штуки):

| Параметр | Значения |
|---|---|
| `outage` | `dns` — погасить поды CoreDNS на `E2E_DNS_OUTAGE_S` (по умолчанию 180 с), узлы и данные живы; `zone` — остановить узел с репликой CoreDNS через `yc compute instance stop` |

NodeLocal DNSCache 1.23.0 установлен в `kube-system` постоянно Helm-чартом `lablabs/node-local-dns` 2.1.0 (`helm/node-local-dns/values.yaml`) с `config.cilium`; матрица его не ставит и не выключает. CiliumLocalRedirectPolicy `node-local-dns` перехватывает трафик подов к ClusterIP `kube-dns` (`10.96.0.2:53`) и направляет его в под NodeLocal на том же узле, поэтому `resolv.conf` подов остаётся штатным (`nameserver 10.96.0.2`). Имена `cluster.local` NodeLocal пересылает в сервис `kube-dns-upstream` с подами CoreDNS, остальные — на upstream-серверы узла.

Число реплик CoreDNS задаёт `E2E_DNS_COREDNS_REPLICAS` (по умолчанию 3); patch `topologySpreadConstraints`/`nodeSelector` не делается.

Чтобы пары ячеек и повторы сравнивали один и тот же узел и зону, узел для отказа `zone` фиксируется: `E2E_DNS_STOP_NODE` задаёт узел напрямую, `E2E_DNS_ZONE` — зону, в которой узел выбирается детерминированно: сначала предпочитается узел с репликой CoreDNS в этой зоне (минимальное имя среди них), чтобы не зависеть от того, куда планировщик поставит перенесённую реплику; если реплики в зоне нет, берётся минимальное имя узла зоны. Если на выбранном узле нет реплики CoreDNS, сценарий переносит её туда удалением реплики с другого узла (сначала той же зоны) и не больше чем за 6 попыток. `E2E_DNS_REPEATS` повторяет каждую ячейку на одном стенде; артефакт и ячейка отчёта получают номер повтора.

Порядок внутри ячейки:

1. Если есть `kube-dns-autoscaler`, остановить его: в Managed K8s он сам возвращает реплики CoreDNS через несколько секунд после `scale 0`. Затем `kubectl -n kube-system scale deploy coredns --replicas=N` и дождаться нужного числа готовых (`Ready`) реплик: не готовая реплика ещё не попала в Endpoints `kube-dns`, и остановка её узла не даёт окна отказа. Для `zone` выбрать узел (при `E2E_DNS_STOP_NODE`/`E2E_DNS_ZONE` — зафиксированный) и перенести на него реплику CoreDNS, если её там нет. Фактическое число реплик, их зоны, имя остановленного узла и снимок размещения CoreDNS, данных, Sentinel, проб и мастера перед ячейкой пишутся в отчёт (`core_dns_replicas`, `core_dns_zones`, `killed_node`, `placement`).
2. Дождаться готовности подов NodeLocal DNSCache (`app.kubernetes.io/name=node-local-dns,app.kubernetes.io/instance=node-local-dns` в `kube-system`) с таймаутом `E2E_DNS_NODE_TIMEOUT_S`: LRP направляет запросы в под на узле, поэтому проверка требует готовый под на каждом узле: ожидаемое число берётся из `status.desiredNumberScheduled` DaemonSet `node-local-dns` (запасной вариант — число узлов), а набор узлов подов сверяется с набором узлов кластера, чтобы поймать пропуск и дубль. Если подов NodeLocal нет, ячейка получает `valid: false`, а `dns_path.path_valid` также будет ложным. Матрица не меняет `dnsConfig` и `updateStrategy` StatefulSet варианта и не пересоздаёт его поды.
3. Дождаться `wait_ready` и кворума.
4. Запустить пробу: каждые 200 мс из подов Sentinel (кроме пода мастера и подов на остановленном узле) `SENTINEL get-master-addr-by-name <masterGroup>` с таймаутом `E2E_DNS_PROBE_TIMEOUT_S` (по умолчанию 5 с: `kubectl exec` идёт через API-сервер и сам занимает около секунды). Если Sentinel вернул имя, а не IP, в том же поде и контейнере оно разрешается через `getent hosts` — клиент резолвит FQDN на каждом подключении. Раз в секунду — `SENTINEL ckquorum` на уцелевших подах. Обе пробы пишут время и результат.
5. Отказ: для `dns` — `scale 0` на `E2E_DNS_OUTAGE_S`; для `zone` — `stop_node` выбранного узла с репликой CoreDNS. `stop_node` возвращает начало и конец вызова `yc compute instance stop`; `t = 0` — начало вызова, длительность вызова пишется в `stop_call_duration_s` и `t_stop_call_end`. Параллельно опрашиваются Endpoints `kube-dns` (`E2E_DNS_ENDPOINTS_INTERVAL_S`, по умолчанию 0,5 с), чтобы получить `t_endpoint_removed_s` — когда адрес остановленного или погашенного пода CoreDNS исчез из `subsets[].addresses`, и `t_endpoint_removed_not_ready_s` — когда он исчез из `subsets[].notReadyAddresses` (плюс `endpoints_not_ready_seen`: появлялся ли адрес в `notReadyAddresses`). Для `zone` дополнительно работают прямой опрос пода CoreDNS по его IP мимо сервиса `kube-dns` и `NodeWatch`. Прямой опрос — один длинный цикл `kubectl exec -i` в контейнере Sentinel на другом узле: каждые `E2E_DNS_DIRECT_INTERVAL_S` (0,2 с) UDP-пакет на `kubernetes.default.svc.cluster.local:53` с таймаутом `E2E_DNS_DIRECT_TIMEOUT_S` (0,5 с), записываются время, результат, задержка и ошибка (`ok`, `timeout` или `error read_rc=1`). `NodeWatch` (`E2E_DNS_NODE_WATCH_INTERVAL_S`, 1 с) пишет переходы условия `Ready`, причины, taint-и и `unschedulable` в `node_transitions`, по ним считаются `t_node_not_ready_s` и `t_node_unreachable_s`. Ждём, пока все пробы упадут и восстановятся, или `E2E_DNS_QUIET_AFTER_S` (120 с) при живых пробах: отказ зоны не обязан ломать DNS.
6. Метрики по варианту: `dns_window_s` (первый неуспешный ответ пробы → первый успешный; это не время устойчивого восстановления, подробнее ниже), `t_switch_s` (смена адреса мастера), `dns_quorum_min` (минимум по `ckquorum`), `t_coredns_ready_s` (для `dns` — от конца паузы до восстановления реплик, для `zone` — от остановки узла до появления `E2E_DNS_COREDNS_REPLICAS` готовых реплик вне остановленного узла). Для прямого опроса считаются `t_pod_last_answer` (конец последнего успешного ответа до удаления endpoint), `t_pod_first_timeout` (первый неуспешный прямой отсчёт после него, таймаут или `error read_rc=1`), `unresponsive_in_endpoints_s = t_endpoint_removed_s - t_pod_last_answer` и `unresponsive_error_s = интервал + таймаут` (0,7 с). В артефакт ячейки (`dns-{outage}[-rN].json`: например, `dns-dns.json` или `dns-zone-r2.json`) пишутся сырые отсчёты каждой попытки пробы (`raw_samples`): время, под, этапы `sentinel`/`getent`, команда, ответ, латентность и ошибка, а также снимки Sentinel во время ячейки, `resolv.conf`, размещение и backend-адреса Cilium. Для `zone` в артефакт дополнительно пишутся `stopped_core_dns` (под, IP, узел и зона остановленной реплики), `direct_probe` (под, узел, зона и контейнер откуда шёл опрос, его `resolv.conf`, цель, интервал, таймаут, счётчики `samples`/`timeouts`/`errors`, `raw_samples` и `raw_output`), времена `t_stop_call_start`/`t_stop_call_end`, `t_pod_last_answer`, `t_pod_first_timeout`, `t_endpoint_removed_s`, `t_endpoint_removed_not_ready_s`, `unresponsive_in_endpoints_s`, `t_node_not_ready_s`, `t_node_unreachable_s` и `node_transitions`. Для NodeLocal DNSCache через API proxy снимаются метрики порта 9253: TTL из Corefile (`node_local_ttl_s`, `node_local_denial_ttl_s` в ячейке) и прирост `coredns_cache_requests_total` / `coredns_cache_misses_total` / `coredns_cache_hits_total` за окно с учётом пересоздания подов (`node_local_requests` в артефакте, `node_local_misses`, `node_local_hits` у варианта). Аналогично снимаются cache-метрики CoreDNS с порта 9153 по подам до и после ячейки (`coredns_before`/`coredns_after`, `coredns_cache_requests`, `coredns_cache_misses`, `coredns_cache_hits` в артефакте): по ним видно, какой путь DNS реально обслужил пробы. В артефакт также пишутся `dns_probe` и `dns_path`: `resolv.conf` пробных подов, активный `getent hosts kubernetes.default.svc.cluster.local` из пробного пода до окна и прирост счётчиков NodeLocal и CoreDNS на этот запрос; `path_valid` требует `nameserver 10.96.0.2` у всех пробных подов, успешного `getent` и положительного прироста счётчиков обоих кэшей, `dns_path.path` всегда `"nodelocal"`. `valid` ячейки включает совпадение числа реплик CoreDNS с заданным, наличие готовых подов NodeLocal и `dns_path.path_valid`. Снимки `cilium_before`/`cilium_after` содержат отфильтрованные строки `cilium-dbg service list` с backend-адресами `kube-dns` и `kube-dns-upstream` (фильтр включает `10.96.0.2`, IP подов CoreDNS и ClusterIP сервиса `kube-dns-upstream`, если сервис есть), а `cilium_inventory` — прочитанные без записи образы Cilium, поля и метки `cilium-config` (включая `enable-local-redirect-policy`), наличие DaemonSet `kube-proxy`, CRD `CiliumNodeConfig`/`CiliumLocalRedirectPolicy`, существующие LRP, вывод `cilium-dbg config get kube-proxy-replacement` и `status --verbose` и `kubectl auth can-i`. Сценарий эти поля не меняет: LRP создаёт Helm-чарт, а записей в `cilium-config` и `CiliumNodeConfig` матрица не делает. Поле `t_first_write_s` остаётся в схеме и markdown-таблице и не заполняется (в отчёте `null` / «—»).
7. Восстановить и очистить стенд: поднять узел, дождаться `Ready`, удалить поды `ContainerStatusUnknown` во всех namespace и снять оставшиеся на узле taint-и (`node.cloudprovider.kubernetes.io/shutdown`, `node.kubernetes.io/unreachable`, `node.kubernetes.io/not-ready`), затем дождаться готовности NodeLocal и вариантов, вернуть CoreDNS к исходному числу реплик и автоскейлеру. Счётчики подов и taint-ов до/после, список оставшихся подов и проверка `ok` пишутся в поле `cleanup` артефакта (`before`, `node_at_start`, `after_return`); та же очистка подов и taint-ов выбранного узла выполняется в начале каждой ячейки. Без этого за серию остановок в API накопилось до 1063 подов `ContainerStatusUnknown`, а оставшиеся на вернувшемся узле taint-и не давали подняться CoreDNS, NodeLocal и подам вариантов; провал проверки `ok` валит ячейку после записи артефакта. Готовность реплик CoreDNS после возврата узла ждётся с тем же `E2E_DNS_COREDNS_READY_TIMEOUT_S` (600 с): Cilium agent на вернувшемся узле поднимается дольше минуты, и старый таймаут 120 с ронял уже измеренную ячейку в `finally`.

Сценарий долгий, поэтому идёт отдельным проходом с `E2E_DNS_MATRIX=1` и `E2E_ALLOW_DESTRUCTIVE=1`, только вручную или в nightly, и никогда не смешивается с другими разрушительными сценариями.

Ожидаемый результат (модель, её и проверяем): без NodeLocal окно 1–4 минуты и слабо зависит от числа реплик CoreDNS, потому что цена одного попадания на мёртвый адрес ~20 с; с NodeLocal окно определяется только промахами кэша и при 2+ разнесённых репликах падает до единиц секунд.

Проверка на стенде A/D/F модель не подтвердила: при полном отказе CoreDNS окно не сократилось (`redis-cloudpirates` 211,6 с без NodeLocal и 217,2 с с ним, кворум 3 и 2 из 3), при остановке узла с репликой CoreDNS — 125,1 с без кэша и 273,8 с с кэшем на разных узлах и зонах. На стенде Cilium с `kube-proxy-replacement: strict` сервисный `kube-dns` (`10.96.0.2`) DNAT-ится BPF-картой Cilium сразу в поды CoreDNS, поэтому в обычном `ClusterFirst` NodeLocal DNSCache (`169.254.20.10`) в DNS-трафик подов не попадает. Проверено при установленном NodeLocal: четыре `getent hosts` из пода не изменили `coredns_cache_requests_total` пода NodeLocal (1/1/10/10), а у CoreDNS счётчик вырос с 4632 до 4919. Значит, в том замере ячейки с NodeLocal и без него мерили один и тот же путь через CoreDNS, а `valid` проверял только наличие подов NodeLocal, не перехват трафика.

Замер issue #243 (`20261227-issue243`, четыре ячейки `dns`/`zone` × plain/NodeLocal, узел `rc1a-redis-asuk` в `ru-central1-a`) снял инвентаризацию Cilium (`ya-cilium:v1.15.10`, `kube-proxy-replacement: strict`, tunnel/VXLAN, DaemonSet `kube-proxy` отсутствует, `cilium-config` под `Reconcile`, CRD `CiliumNodeConfig` и `CiliumLocalRedirectPolicy` есть, LRP-объектов нет, `can-i` — `yes`, записей в конфигурацию не было) и включил NodeLocal через `dnsConfig` подов. Перехват подтверждён: `resolv.conf` пробных подов — `169.254.20.10`, активный `getent` прошёл через NodeLocal и CoreDNS, за ячейку NodeLocal обработал 49053 запроса в `dns` и 17297 в `zone`, CoreDNS в `dns` — 63 против 85 без NodeLocal. При `dns` окно 210,8 с с NodeLocal против 213,9 с без него, кворум 3 из 3, endpoint удалён за 0,3/0,2 с, CoreDNS готов через 35,0/33,9 с. В `zone` один повтор дал 0,0 с с NodeLocal против 10,2 с без него, переключение 8,6/9,8 с, кворум 2/1, но `unresponsive_in_endpoints_s` 290,0/293,1 с и CoreDNS ready 343,2/341,9 с совпали, поэтому на фоне разброса #168/#187 эффект NodeLocal не доказан; причина долгих окон — мёртвый IP реплики CoreDNS в Endpoints `kube-dns`. Подробности — в [docs/dns-nodelocal.md](../docs/dns-nodelocal.md).

Повторный замер (`20261223-adf-dns-zone` и `20261223-adf-dns-dns`) с фиксированным узлом `rc1a-redis-ekaq` и двумя повторами (`E2E_DNS_ZONE=ru-central1-a`, `E2E_DNS_REPEATS=2`) показал, что разброс окна `zone` не связан с узлом и зоной: повтор 1 дал 280,4 с без NodeLocal и 287,5 с с ним, повтор 2 — 20,9 и 19,8 с. Время удаления endpoint из `kube-dns` (304,6–313,0 с) и готовности CoreDNS (337,3–346,8 с) при этом стабильно. Для `dns` окно 215,3 с без NodeLocal и 216,5 с с ним (кворум 3 и 2 из 3).

Отдельный прогон с сырыми отсчётами (`20261223-issue168-zone-ygik2`, узел `rc1a-redis-ygik`, `ru-central1-a`, два повтора plain/nodelocal; это другой узел и другое окно, не повторы `rc1a-redis-ekaq` выше) объяснил короткое и длинное окно `zone`. Короткое `dns_window_s` (14,1–21,7 с) — не восстановление DNS, а первый удачный `getent` после отказа: мёртвый endpoint CoreDNS остаётся в `kube-dns` 306,6–310,9 с, Cilium в strict-режиме продолжает выбирать его backend-ом наравне с живыми, поэтому попытки пробы чередуют успех на живой реплике и таймаут на мёртвой; последний отказ в коротких ячейках наступал через 274,1–302,6 с. В длинной ячейке `plain r2` (295,2 с) первый успех пришёлся на удаление endpoint (310,1 с): с 16 до 306 с все попытки падали на шаге `SENTINEL get-master-addr-by-name` (65 таймаутов), не доходя до `getent`, потому что сам Sentinel был занят синхронным DNS-разрешением. После удаления мёртвого endpoint проба восстанавливается сразу; новая реплика CoreDNS становится готова через 340,1–344,8 с. Прежние пары сняты без сырых отсчётов, поэтому по этапам их не разделить, но по времени они укладываются в тот же механизм. Подробности — в [docs/dns-coredns.md](../docs/dns-coredns.md).

Повторы issue #187 (`E2E_DNS_ZONE=ru-central1-a`, `E2E_DNS_REPEATS=10`, 20 артефактов в `20261224-issue187-zone-all`) показали тот же разброс в обеих конфигурациях. Без NodeLocal `dns_window_s` 10,2–297,3 с (медиана 26,9, p25 10,9, p75 249,5; коротких <60 с — 6/10), с NodeLocal 5,2–232,2 с (медиана 17,0, p25 11,6, p75 41,7; коротких — 8/10). По всем 100 скрещенным парам plain/nodelocal медиана отношения 1,25, ≥7,57 — в 27/100; в парных повторах медиана 1,10, ≥7,57 — в 3/10, обратное превышение — в 5/10. По узлам медианы расходятся в разные стороны: на `rc1a-redis-iced` plain 10,9 против nodelocal 48,3 с, на `rc1a-redis-yvan` — 42,9 против 12,2 с. Все 20 ячеек действительны; в 19 `recovered=true`, у `plain r8` проба из одного пода продолжала получать `getent` с кодом 2 на имя мастера на остановленном узле. Endpoint удалялся через 154,8–311,2 с, новая реплика CoreDNS была готова через 339,5–344,3 с в 11 ячейках, в 9 не успела за 600 с до возврата узла. `resolv.conf` во всех ячейках — `nameserver 10.96.0.2`; CoreDNS обслужил 4302–58399 запросов без NodeLocal и 6006–24885 с ним, прирост NodeLocal — лишь 25–31 запрос (hits 0 или метрики нет) от нового пода на вернувшемся узле. Значит, разница 162,7 против 21,5 с (7,57×) не воспроизводится как эффект NodeLocal: оба режима меряют путь через CoreDNS и дают перекрывающиеся распределения. Полная таблица повторов — в [docs/dns-nodelocal.md](../docs/dns-nodelocal.md). За эти 20 остановок в API накопилось до 1063 подов `ContainerStatusUnknown`, а на вернувшихся узлах оставались `node.cloudprovider.kubernetes.io/shutdown` и `node.kubernetes.io/unreachable`; сценарий теперь проверяет и убирает их сам (шаг 8), чтобы следующие ячейки не зависели от ручной чистки.

Прямой замер issue #198 (`E2E_DNS_STOP_NODE=rc1a-redis-ejel`, `E2E_DNS_REPEATS=5`, только `zone` plain для `redis-cloudpirates`, 5 артефактов в `20261225-issue198-zone-5`) измерил жизнь неотвечающего IP в Endpoints. Под CoreDNS на `rc1a-redis-ejel` опрашивался напрямую по IP каждые 0,2 с с таймаутом 0,5 с из пода `redis-cloudpirates-1` на `rc1f-redis-aqit` («погрешность 0,7 с»); `resolv.conf` во всех ячейках — `nameserver 10.96.0.2`. Под перестал отвечать через 8,6–15,2 с после начала вызова stop, а IP исчез из `addresses` через 161,8–309,3 с от начала stop: `unresponsive_in_endpoints_s` (`t_endpoint_removed_s - t_pod_last_answer`) 148,7–297,4 с, в `notReadyAddresses` адрес не появлялся ни разу (`endpoints_not_ready_seen=false`, `t_endpoint_removed_not_ready_s=null`). Вызов `yc compute instance stop` занял 28,5–33,7 с, поэтому прежние 154,8–311,2 с от `triggered` включали 8,6–15,2 с ответа пода и не были временем жизни неотвечающего IP. Узел проходил `Ready=False`/`KubeletNotReady` через 3,5–7,8 с, taint `node.cloudprovider.kubernetes.io/shutdown` через 20,5–30,3 с и `Ready=Unknown`/`NodeStatusUnknown` через 63,9–66,5 с; в r1, r3 и r5 адрес убирался через 300,7–302,2 с после `Ready=False` (около 300 с toleration по умолчанию), в r2 и r4 — на 161,8 и 162,5 с, одновременно с ранним возвратом узла в `Ready`; `t_coredns_ready_s` определён в r1, r3, r5 (337,9–343,5 с), в r2 и r4 реплика на вернувшемся узле снова стала готовой. Эта цепочка `True -> False -> Unknown` при сохранении IP в `addresses` прямо совпадает с kubernetes/kubernetes#112733 (открыт, `triage accepted`) и более ранним #109998 того же механизма, упомянутым в обсуждении #112733; на исправление #112733 открыты PR #140197 и #141089, оба не смержены. Полная таблица пяти повторов и разбор issue — в [docs/dns-coredns.md](../docs/dns-coredns.md).

**Почему окно `zone` периодически длинное или короткое.** Это не воспроизводимый эффект NodeLocal, а смесь двух исходов одного механизма. Остановленный узел уносит одну из трёх реплик CoreDNS, но её IP остаётся в Endpoints `kube-dns` до `NotReady`/`unreachable` и удаления endpoint-а (154,8–311,2 с в 20 повторах). Пока мёртвый адрес в списке, Cilium в strict-режиме выбирает backend из трёх адресов для каждого нового DNS-запроса: живая реплика отвечает, мёртвая молчит до таймаута. Sentinel `redis-cloudpirates` синхронно разрешает FQDN мастера и других Sentinel на каждом подключении; если `getaddrinfo` попал на мёртвый адрес, основной поток Sentinel занят и не отвечает на команду пробы, поэтому проба падает на шаге `sentinel` по таймауту 5 с ещё до `getent`.

- **Короткое окно** (`dns_window_s` 5–48 с в большинстве ячеек) — первый успех случайно попал на живую реплику до удаления мёртвого endpoint-а. Это не восстановление: endpoint ещё в списке, следующие запросы снова падают; например, `plain r5` — первый отказ 66,4 с, первый успех 76,7 с (окно 10,2 с), последний отказ 298,2 с, endpoint удалён на 308,1 с. Один неудачный сэмпл занимает до 10 с (два пода по 5 с), поэтому короткое окно измеряется десятками секунд. Промежуточные значения (`nodelocal r9` — 74,4 с) — та же ветвь с более поздним первым успехом, после которого отказы продолжаются до удаления endpoint-а.
- **Длинное окно** (140–300 с) — до удаления endpoint-а успешных сэмплов не было; первый успех приходит после его удаления и близок ко времени жизни мёртвого адреса. Примеры: `plain r1` — первый отказ 13,4 с, первый успех 310,7 с (297,3 с) при endpoint-е 308,5 с; `plain r2` — 13,9 → 300,0 с (286,1 с) при endpoint-е 306,6 с; `nodelocal r1` — 19,9 → 252,1 с (232,2 с) при endpoint-е 255,5 с.
- **После удаления endpoint-а** остаются две живые реплики CoreDNS, и DNS восстанавливается устойчиво. Новая реплика CoreDNS не обязательна для восстановления DNS: в 11 ячейках она была готова через 339,5–344,3 с, в 9 не успела за 600 с до возврата узла, но endpoint уже был удалён. Редкие одиночные отказы после удаления endpoint-а (`nodelocal r1` на 627,5 с, `nodelocal r10` на 520,5 и 525,7 с, `plain r8` с мастером на остановленном узле) показывают, что и «последний отказ» не идеален как метрика RTO.

Отсюда вывод для методики: `dns_window_s` — это время до первого успеха, а не RTO; его нельзя сравнивать между ячейками как время восстановления. Для устойчивого восстановления DNS следует смотреть на `t_endpoint_removed_s` (когда мёртвый адрес ушёл из Endpoints `kube-dns`), а для готовности заменяющей реплики — на `t_coredns_ready_s`. В 20 повторах длинных окон ≥60 с было 6 (4/10 plain, 2/10 nodelocal), коротких — 14; поэтому сочетание «длинное plain / короткое nodelocal» даёт отношение ≥7,57 примерно в трети независимых пар (27/100 скрещенных, 3/10 парных), и 162,7 против 21,5 с — одно из таких сочетаний, а не эффект NodeLocal.

В отчёт ячейка попадает элементом списка `dns_matrix`:

```json
"dns_matrix": [
  {
    "core_dns_replicas": 3, "core_dns_zones": ["a", "d", "f"],
    "killed_zone": "a", "killed_node": "node-a-1",
    "outage": "zone", "repeat": 1, "valid": true,
    "dns_path": {"path": "nodelocal", "resolv_matches": true,
                 "probes_match": true, "path_valid": true},
    "cilium_before": {"ok": true}, "cilium_after": {"ok": true},
    "node_local_ttl_s": 30, "node_local_denial_ttl_s": 5,
    "node_local_requests": 4,
    "t_stop_call_start": 0.0, "t_stop_call_end": 30.0,
    "stop_call_duration_s": 30.0,
    "t_pod_last_answer": 5.0, "t_pod_first_timeout": 5.7,
    "unresponsive_in_endpoints_s": 37.5, "unresponsive_error_s": 0.7,
    "t_endpoint_removed_s": 42.5,
    "t_endpoint_removed_not_ready_s": null,
    "endpoints_not_ready_seen": false,
    "t_node_not_ready_s": 7.5, "t_node_unreachable_s": 64.0,
    "node_transitions": [], "stopped_core_dns": [], "direct_probe": {},
    "placement": {"core_dns": [], "variants": {}},
    "variants": {
      "redis-cloudpirates": {"dns_window_s": 95, "dns_quorum_min": 1,
                             "t_switch_s": 1.0, "t_first_write_s": null,
                             "t_endpoint_removed_s": 42.5,
                             "t_endpoint_removed_not_ready_s": null,
                             "t_coredns_ready_s": 63.0,
                             "node_local_misses": 12,
                             "node_local_hits": 480}
    }
  }
]
```

### 5.8 Пропускная способность и задержка (`test_performance`)

Отдельный маркер `performance`, потому что сценарий не разрушительный, но требует стенда без параллельной нагрузки. Клиент — поды `redis-benchmark` с закреплённым образом и привязкой к узлам, а не `kubectl exec` в под данных: иначе клиент и сервер делят один CPU-лимит и меряется конкуренция за ядро. Каждый мастер меряется клиентом из соседней зоны: замер с того же узла идёт через loopback и даёт на порядок больше, так что таблица сравнивала бы раскладку подов, а не движки. Один и тот же клиентский образ для Redis и Valkey делает цифры сопоставимыми.

Профили: `pipeline-64b` (3 млн запросов, 192 клиента, пайплайн 32, 4 потока), `pipeline-1kb` (1,5 млн запросов, чтение 192×32, запись 6×4), `mixed-1kb` (чтение 96×16, запись 6×4), `pipeline-8kb` (8 КиБ, чтение 48×16, запись 4×2), `payload-20kb` (около 400 МБ данных при 20 000 ключей; чтение 8×4, запись 1×1), `payload-100kb` (4000 ключей по 100 КиБ — сеть и крупные объекты), `payload-120kb` (3000 ключей по 120 КиБ — около 360 МБ; крупнее литеральное значение не передать: Linux ограничивает аргумент 128 КиБ), `latency-1kb` (один клиент без пайплайна — задержка без очереди) и `saturation-1kb` (по клиенту из каждой свободной зоны одновременно; один клиент ограничен ядрами своего пода и описывал бы себя, а не мастер). В каждом профиле сначала preload, затем замер задержки, SET и GET. Чтение и запись разведены по глубине пайплайна: писать быстрее диска стенда нельзя, иначе мастер не успевает отвечать Sentinel.

Во время профиля фоновый сэмплер снимает загрузку узлов через kubelet summary API: `metrics-server` в Managed Kubernetes нет, а summary есть у kubelet. В отчёт идут пик CPU узла, процент памяти, самый нагруженный под и его ядра — по ним видно, упёрся прогон в клиент, сервер, узел или диск.

Ключи профиля живут в одном слоте. У Sentinel-вариантов это просто префикс, у кластера — литеральный хеш-тег `{tag}`, который подбирается под первый слот диапазона каждого мастера. Замер идёт по шардам отдельными вызовами: так GET читает записанное, а не промахивается мимо слота. В отчёт пропускная способность попадает суммой по шардам, задержка — худшей по шардам.

Серверные метрики после профиля: `used_memory`, число ключей, `evicted_keys`, идёт ли `aof_rewrite_in_progress`. Они объясняют, во что упёрся вариант — память, диск или CPU. Порядок и изоляция: последовательно по вариантам, после установки, failover и coexistence и до разрушительных сценариев.

Если мастер с лимитом 2 CPU не ответил Sentinel за `down-after-milliseconds`, вариант уходит в failover прямо во время профиля, и клиент получает обрыв. Профиль повторяется один раз на новом мастере, а факт повтора пишется в отчёт (`no_failover_during_benchmark`): иначе таблица сравнивала бы движки с разной топологией. Глубина пайплайна подобрана так, чтобы замер не срывался: 100 клиентов × пайплайн 32 переключали Sentinel-вариант посреди прогона.

### 5.9 Сетевой partition и деградация (`test_network_partition`)

Разрушительный сценарий с маркером `destructive`, отдельно от ночного прогона: узлы, kubelet, API и диски живы, а между зонами режется или замедляется только трафик подов варианта и проб. Для каждого варианта выполняются два режима:

| Режим | Что делает | Параметры по умолчанию |
|---|---|---|
| `partition` (`network_partition`) | `NetworkChaos` с `action: partition`: DROP в обе стороны между одной зоной и остальными | окно 60 с (`E2E_NETWORK_OUTAGE_S`) |
| `degradation` (`network_degradation`) | `NetworkChaos` с `action: netem`: задержка и потери в одном эксперименте | 60 с, задержка 150 мс (`E2E_NETWORK_DELAY_MS`), джиттер 50 мс (`E2E_NETWORK_JITTER_MS`), потери 10 % (`E2E_NETWORK_LOSS_PERCENT`) |

Порядок внутри прогона:

1. Проверить, что Chaos Mesh установлен (CRD `networkchaos.chaos-mesh.org`, controller и `chaos-daemon` на всех узлах), вариант здоров, а для Sentinel-варианта раскладка подов по зонам корректна. Без `E2E_ALLOW_DESTRUCTIVE=1` сценарий пропускается, без Chaos Mesh — тоже.
2. Поднять по поду-пробе с `redis-cli` в каждой зоне через `ensure_bench_pods`. Writer и пробы должны жить в pod network: запись через `kubectl port-forward` идёт мимо `tc`/iptables пода и разрыва не увидела бы.
3. Отрезать одну зону от остальных. По умолчанию у Sentinel это зона текущего мастера, у кластера — зона с большинством мастеров шардов (при равенстве зона мастера шарда writer-ключа); `E2E_NETWORK_ZONE` задаёт зону явно. В `selector` попадают поды данных, Sentinel и проба отрезанной зоны, в `target` — поды и пробы остальных зон. Явные имена подов, а не метки и зоны, нужны, чтобы эксперимент одного варианта не задел остальные три.
4. Writer в каждой пробе пишет `SET`/`WAIT`/`GET` на одном соединении. У Sentinel-вариантов `WAIT` по умолчанию `1`, а не `2`: после отрезания зоны с мастером на живой стороне остаётся мастер и одна реплика, и `WAIT 2` не подтвердится никогда. Ключи зоны и режима — с общим хеш-тегом копии, `seq` растёт только после `SET OK`, `WAIT >= 1` и совпадения `GET`; ошибки классифицируются (`READONLY`, `MOVED`, `CLUSTERDOWN`, `WAIT`, `MISMATCH`, `timeout`, `connection`, `discovery` и др.).
5. До включения эксперимента, во время окна отказа и после снятия снимаются снимки: `INFO replication` по каждому поду данных, `SENTINEL get-master-addr-by-name`/`ckquorum` по каждому Sentinel, `CLUSTER INFO`/`CLUSTER NODES`/`CLUSTER SHARDS` у кластера, а из проб — ответы Sentinel или `CLUSTER NODES` с точки зрения каждой зоны.
6. CR удаляется в `finally` с `--wait=true`, чтобы дождаться finalizer recovery; восстановление измеряется от опорных меток времени проб после удаления CR, смена мастера — от момента `Injected`. Пробы и writer убираются в `finally`.

Снимки дают `masters_max`, `split_brain_seen`, `sentinel_disagree_seen`, `quorum_min`, `cluster_fail_seen`, `slots_fail_max`, `slots_assigned_min`, `conflicts_max`, `probe_multi_view_seen`; writer — подтверждённые записи, ошибки и потерю подтверждённых ключей. Инварианты: `health_ok`, `write_resumed`, `replication_restored` (все реплики на месте и `master_link_status:up`, у Sentinel один мастер, у кластера — половина подов мастера), `no_split_brain` (по финальному снимку и `master_agreement`), `rpo_ok`, плюс `quorum_restored` у Sentinel и `slots_ok` у кластера. Время пишется метриками: `t_master_changed_s`, `t_first_write_after_fault_s`, `t_isolated_zone_write_s`, `t_write_resumed_s`, `t_replication_restored_s`, `t_health_restored_s`, `t_chaos_inject_s`, `t_chaos_delete_s`.

Ограничения методики:

- `NetworkChaos` действует в network namespace подов, поэтому не проверяет потерю диска `yc-network-ssd`, связь kubelet→API и отказ самих узлов: это отдельные сценарии отказа узла и зоны;
- namespace-scoped Chaos Mesh (`targetNamespace: redis-valkey-lab`) не видит поды CoreDNS в `kube-system`, поэтому недоступные DNS-endpoints здесь не моделируются — это DNS-матрица (5.7);
- `--copy` для сценария пропускается: `targetNamespace` фиксирован на `redis-valkey-lab`, и копия в `<namespace>-b` не изолируется;
- на Cilium в туннельном режиме VXLAN `tc` в network namespace пода надо проверить коротким живым экспериментом; если он не видит трафик до инкапсуляции, остаётся запасной вариант с привилегированным DaemonSet;
- writer в поде — shell-цикл с паузой `E2E_NETWORK_WRITE_INTERVAL_S` (0.2 с), он проверяет непрерывность записи и RPO, а не пропускную способность.

## 6. Инварианты

Общие для всех вариантов и всех сценариев:

| Инвариант | Как проверяется |
|---|---|
| Запись возобновилась | первый успешный `SET` после события; время — метрика |
| Нет split-brain | у Sentinel — `get-master-addr-by-name` одинаков на всех отвечающих Sentinel (`master_agreement`); у кластера — ровно один primary на диапазон слотов, расхождений в `CLUSTER NODES` нет |
| Кворум восстановился | `health().quorum >= health().quorum_expected` (2 из 3 у Sentinel), либо `cluster_state:ok` и `slots_fail == 0` |
| Слоты целы | `slots_assigned == 16384`, `slots_fail == 0` |
| Потеря ≤ RPO | `rpo.py`: максимальный пропущенный подтверждённый `seq` |
| Вернувшийся под в строю | `pod_returned` в `test_failover`: роль replica и `master_link_status:up`, у кластера — replica в `CLUSTER NODES` и `cluster_slots_fail:0` |

Split-brain определяется по расхождению ответов Sentinel (`master_agreement`) или конфликту покрытия слотов в `CLUSTER NODES`, а не по логам. Запись одновременно в два узла сценарий не провоцирует.

## 7. Нагрузка и подтверждённые записи

Writer — один процесс на вариант, N потоков (по умолчанию 4), полезная нагрузка 20 КБ, чтобы попадать в профиль из README. Ключи `{lab}:k:<seq>`, значение — `seq`, `pod`, `timestamp`. Хеш-тег `{lab}` обязателен: без него кластер отвечает `MOVED` на каждый ключ, попавший в чужой шард. Подтверждение идёт через `WAIT N <ms>`, где N — число реплик варианта: у Sentinel-схем их две, у кластерных — одна. `WAIT 1` на двух репликах подтверждает запись только на одной, и если Sentinel поднимет вторую, хвост записей теряется — это уже потеря подтверждённых, а не измеряемый RPO.

Из этого следуют два числа: максимальная подтверждённая запись до аварии и максимальная присутствующая после. Разница — потеря; она сравнивается с RPO. `WAIT` используется всегда: у всех вариантов число реплик для подтверждения больше нуля (2 у Sentinel-схем, 1 у кластера), отдельного режима подтверждения по одному `OK` в writer нет.

## 8. Отчёт

`artifacts/<run-id>/report.json` + `report.md`. В JSON (числовые метрики схематичные, `chart`, `image` и имена артефактов — фактические):

```json
{
  "run": {"id": "...", "started": "...", "git_sha": "..."},
  "variants": {
    "redis-cloudpirates": {
      "chart": "oci://registry-1.docker.io/cloudpirates/redis:0.42.11",
      "image": "docker.io/redis:8.12.2@sha256:ff2d5c1a874e9405c678240a9ba675906e78947d50cd564d34bcf6ba4c6125da",
      "server_version": "8.12.2", "mode": "replication",
      "scenarios": {
        "failover": {
          "status": "pass",
          "metrics": {"t_master_changed_s": 3.4, "t_first_write_s": 4.4,
                      "t_recovery_s": 5.0, "t_pod_return_s": 12.0,
                      "writes_sent": 121157,
                      "writes_confirmed": 120345, "write_rate_per_s": 1250.0,
                      "errors": {"READONLY": 12}},
          "invariants": {"master_changed": true, "write_resumed": true,
                         "health_ok": true, "no_split_brain": true,
                         "pod_returned": true},
          "artifacts": ["redis-cloudpirates-failover.json"]
        },
        "data_loss": {
          "status": "pass",
          "metrics": {"confirmed_max": 120345, "present_max": 120345,
                      "writes_lost": 0, "max_missing_seq": null,
                      "loss_window_s": 0.0, "rpo_limit": 1250},
          "invariants": {"rpo_ok": true, "quorum_restored": true},
          "artifacts": ["redis-cloudpirates-failover.json"]
        }
      }
    }
  },
  "dns_matrix": [...]
}
```

Markdown-генератор собирает из этого таблицы по сценариям и DNS-ячейкам (`variants` и `dns_matrix` раздельно). Ручного копирования цифр в статью не остаётся.

При прогоне в несколько воркеров (`pytest -n ... --dist loadgroup`) отчёт собирается из частей: воркер пишет `report-<worker>.json`, контроллер сливает их в `report.json` и `report.md` после завершения. Иначе сценарии одного варианта, разложенные по разным процессам, затирали бы общий файл.

## 9. Изоляция и порядок

Порядок фаз в ночном прогоне:

1. `pr`-проверки (без кластера) — быстро, до создания стенда.
2. Создание стенда, установка четырёх вариантов, `wait_ready`.
3. По вариантам: install, затем failover и data loss (порядок задан в `conftest.py`, а не алфавитом файлов), затем coexistence.
4. Последовательно по вариантам: замер пропускной способности и задержки (`test_performance`), без параллельной нагрузки на узлы.
5. Последовательно (план): отказ узла, затем отказ зоны (каждый — на свежем стенде или с полным восстановлением между ними).
6. DNS-матрица (5.7) — отдельный проход по двум ячейкам (`dns` и `zone`) с постоянным NodeLocal DNSCache; состояние стенда возвращается в `finally` каждой ячейки.
7. Сетевой `partition`/`degradation` (5.9) — отдельный проход вне ночного прогона, только с установленным Chaos Mesh и `E2E_ALLOW_DESTRUCTIVE=1`; CR и пробы снимаются в `finally`, состояние стенда возвращается к исходному.
8. Сбор артефактов, удаление стенда, чистка дисков (план: стенд удаляется вручную или Terraform-пайплайном).

Правила:

- `install` идёт первым: он проверяет раскладку мастеров по зонам, а после `failover` мастером шарда становится реплика из соседней зоны, и два шарда могут законно оказаться в одной зоне (у valkey-operator pinning задаёт зону узла, а не мастера после переключения);
- сценарии 5.1 (с проверкой RPO) и 5.6 могут идти параллельно (`pytest -n 5 --dist loadgroup`: сценарии одного варианта в одной группе); performance и coexistence идут отдельными маркерами, 5.3 и 5.4 — только последовательно и только на эфемерном стенде, 5.5 — последовательно и с флагом `E2E_ALLOW_DESTRUCTIVE=1`;
- DNS-матрица запускается только с `E2E_DNS_MATRIX=1`, никогда не смешивается с 5.4/5.5 и по умолчанию измеряет только `redis-cloudpirates`; отдельный прогон может выбрать другой вариант через `E2E_DNS_MATRIX_VARIANTS` (issue #240);
- сетевой `partition`/`degradation` идёт отдельным проходом после performance и coexistence, вне ночного прогона: он не вытесняет поды, но режет связь между зонами на время опыта; CR снимается в `finally` до уборки проб, перед `helm uninstall` Chaos Mesh эксперименты должны быть удалены;
- перед разрушительной фазой проверяется, что стенд «свой»: нужен явный `E2E_ALLOW_DESTRUCTIVE=1`, иначе сценарий пропускается. Проверка по имени кластера не годится: стенд пересоздаётся с тем же именем, и суффикс в имени ничего не гарантирует;

## 10. Стенд и уборка

`lab/stand.py` — разрешение разрушительных сценариев: `E2E_ALLOW_DESTRUCTIVE=1`, `E2E_DNS_MATRIX=1`, а также `stop_node()`/`start_node()` через `yc compute instance stop/start` по id (`YC_FOLDER_ID`). Остальное — план:

- `create()` — `terraform apply` с `-var node_count=... -var node_zones=...`, затем `yc managed-kubernetes cluster get-credentials --external --force`;
- `destroy()` — в `finally`, даже если сценарии упали;
- `cleanup_disks()` — после destroy список `yc compute disk list --format json` фильтруется по имени `k8s-csi-*` и пустому `instance_ids`, такие диски удаляются. Без этого прогон останавливает квота дисков, поэтому шаг обязательный и идемпотентный;
- `cleanup_addresses()` — освобождение статических адресов, если они создавались.

State: локальный `terraform.tfstate` для ручных прогонов, remote bucket для nightly. Секреты: сервисный аккаунт YC в CI-переменных, `folder_id` — тоже.

## 11. CI (план)

Конфигурации CI в репозитории сейчас нет; ниже — что должен запускать пайплайн.

`pr`:

- `helm template` для чартов четырёх вариантов и `node-local-dns` с их values-файлами, `kubeconform -strict`, `yamllint`, `kubeconform` по CR через CRD-схемы;
- `pytest -m "not cluster"` — юнит-тесты `rpo.py`, `report.py`, парсеров `CLUSTER NODES` и `SENTINEL`.

`nightly`:

- полный прогон, артефакты в CI, отчёт в job summary;
- отдельный job «сравнить с прошлым прогоном»: падение скорости переключения больше чем на 50% — предупреждение, а не падение сборки.

## 12. Риски и открытые вопросы

- **Четыре варианта на трёх узлах** — на грани по памяти (16 ГиБ на узел, 2,1–2,4 ГиБ занято; на шести узлах по 8 ГиБ подов на узел вдвое меньше). Параллельный прогон с нагрузкой 400 МБ может упереться в память; нужен отдельный флаг объёма данных (`--data-size` пока не реализован) и последовательный запуск.
- **Возврат пода** различается по артефакту `pod_return`: причина таймаута (`reason`) отделяет «под не вернулся в роль реплики» от «под ещё не готов», а у `valkey-operator` имя пода и роль primary определяются по статусу без кэширования — с учётом failback.
- **DNS-окно** при отказе зоны — не дефект варианта, а свойство стенда. Отчёт фиксирует его в `dns_matrix` отдельно от RTO переключения.
- **CoreDNS в managed-кластере** — аддон control plane: `scale` могут откатить (поэтому `kube-dns-autoscaler` на время ячейки выключается), а состояние аддона — вернуться к исходному. Перед замером ячейки фактическое число реплик, их зоны и готовность NodeLocal DNSCache перечитываются и пишутся в отчёт; если число реплик не совпало с заданным, подов NodeLocal нет или `dns_path.path_valid` ложен, ячейка получает `valid: false`, а не считается измеренной.
- **Сетевой эксперимент на Cilium VXLAN** — достоверность `tc` в network namespace пода нужно подтвердить на живом стенде; dead DNS-endpoints namespace-scoped Chaos Mesh не моделирует, поэтому сетевой сценарий отвечает за связь Redis/Valkey между зонами, а не за DNS.
- **NodeLocal DNSCache обязателен** — матрица не ставит и не выключает его: аддон ставится в `kube-system` постоянно Helm-чартом с `config.cilium`, а ячейка только проверяет готовность его подов. Если чарта нет или поды не готовы, ячейка получает `valid: false`; поды варианта не пересоздаются, потому что `resolv.conf` остаётся штатным (`nameserver 10.96.0.2`).

## 13. Вехи

1. Каркас: `lab/cluster.py`, `variants/base.py`, два адаптера (CloudPirates, valkey-official), `test_failover`, отчёт в JSON. Проверка — на живом стенде.
2. Остальные два адаптера, проверка RPO + `rpo.py`, `test_drain`; возврат пода вошёл в `test_failover`.
3. `lab/stand.py`: создание/удаление стенда, чистка дисков, `test_node_failure`.
4. `test_zone_failure`, поля про DNS-окно, markdown-отчёт.
5. `lab/dns.py` + `test_dns_matrix`: две ячейки (отказ CoreDNS и узла с постоянным NodeLocal DNSCache), `redis-cloudpirates`, отчёт с `dns_window_s`/`dns_quorum_min`/`t_switch_s`.
6. CI: `pr`-проверки, ночной прогон, сравнение с прошлым запуском.
7. `e2e/README.md`: раздел «Как воспроизвести замеры» со ссылкой на отчёт.
8. `test_network_partition`: Chaos Mesh `NetworkChaos` (DROP и `netem`), writer и пробы в подах, снимки и разбор split-brain/потери для сети.
