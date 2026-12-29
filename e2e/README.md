# e2e: как запускать

Набор проверок для четырёх вариантов, описанных в `e2e/DESIGN.md`. Делится на
три режима:

| Режим | Что делает | Нужен стенд |
|---|---|---|
| `pr` (по умолчанию) | `helm template` всех четырёх вариантов и платформенного чарта `node-local-dns`, `kubeconform -strict`, CRD-схемы, `yamllint`, юнит-тесты парсеров, `rpo.py`, `report.py`, writer-клиента | нет |
| `cluster` | установка вариантов, отказ мастера под нагрузкой, RPO | да |
| `cluster` + `destructive` | настоящий `kubectl drain` узла, сетевой `partition`/`degradation` через Chaos Mesh, DNS-матрица; drain вытесняет поды всех вариантов; только по `E2E_ALLOW_DESTRUCTIVE=1` | да |
| `performance` | пропускная способность и задержка по девяти профилям нагрузки | да |

## pr-режим

Нужны `helm` с поддержкой OCI-чартов, `kubeconform`, `yamllint`, Python 3.11+
и сеть до репозиториев чартов и каталога CRD-схем `datreeio/CRDs-catalog`.
Версии `helm` и `kubeconform` код не проверяет: `e2e/checks/render.py` только
ищет бинарь в `PATH` (или берёт путь из `HELM`/`KUBECONFORM`).

```bash
cd e2e
python3 -m pip install -e ".[dev]"
pytest
```

Тот же набор без pytest:

```bash
cd e2e
python3 -m checks.render
```

Что проверяется:

- четыре чарта вариантов и чарт `node-local-dns` 2.1.0 рендерятся с
  values-файлами из `helm/`, результат проходит `kubeconform -strict` по схемам
  Kubernetes 1.35 (CRD пропускаются: схем для них нет в
  `kubernetes-json-schema`, их наличие проверяется отдельно); для
  `node-local-dns` дополнительно проверяются CiliumLocalRedirectPolicy на
  `10.96.0.2`, сервис `kube-dns-upstream` и Corefile с зоной `cluster.local`;
- CR `operators/valkey/valkey-cluster.yaml` валидируется по CRD-схемам из
  `CRDs-catalog`;
- `yamllint` по `helm/` и `operators/`;
- политика стенда: SSD-класс, AOF (`appendonly yes` + `everysec`) и
  `redis_exporter` включены явно, PDB `maxUnavailable: 1`, строгое
  разложение по зонам (`DoNotSchedule` / `Required` / `pinning`), закреплённые
  образы;
- парсеры `SENTINEL`, `CLUSTER NODES`, `CLUSTER INFO`, `INFO` и `ckquorum` на
  образцах вывода;
- `rpo.py`: потеря по непрерывному префиксу подтверждённых записей;
- `report.py`: структура JSON и таблицы markdown;
- writer: хеш-тег `{lab}` держит все ключи в одном слоте, подтверждение только
  после `WAIT N` (N — число реплик варианта), повтор того же `seq` после
  ошибки, классификация `READONLY`/`MOVED`/`CLUSTERDOWN`/таймаутов;
- адаптеры: адрес Sentinel превращается в под (IP и FQDN), расхождение
  ответов Sentinel видно как split-brain, у кластера проверяется покрытие
  слотов.
- функция проверки раскладки: поды Sentinel-схемы и мастера кластера должны
  стоять в разных зонах; на стенде это проверяется до замера, чтобы сценарий
  падал до записи, а не мерял лотерею.

Тесты с маркером `render` требуют сеть: чарты и CRD-схемы скачиваются при
каждом прогоне.

## cluster-режим

Нужен kubeconfig на стенд из корневого `README.md` и установленные утилиты
`kubectl`, `helm`, Python-пакет `redis` (он в зависимостях проекта).

```bash
cd e2e
pytest -m cluster                       # все четыре варианта
pytest -m cluster --variant redis-cloudpirates
pytest -m "cluster and not destructive and not performance" -n 5 --dist loadgroup  # параллельно, без drain и замеров
E2E_ALLOW_DESTRUCTIVE=1 pytest -m cluster -k drain  # только drain, последовательно
E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition  # сеть, Chaos Mesh
```

`--dist loadgroup` обязателен: сценарии одного варианта помечены группой
`xdist_group`, и только loadgroup держит их в одном воркере. Иначе install,
failover и performance одного варианта идут в разных процессах, каждый ставит
тот же релиз, и `helm upgrade --install` падает с `release: already exists`.
Performance в параллельный прогон не входит: замеры четырёх вариантов на общих
узлах сравнивали бы расписание, а не движки.

Основные сценарии ставят вариант сами (`helm upgrade --install` или CR
оператора) через фикстуру `installed`: `test_install`, `test_failover`,
`test_performance` и `test_network_partition`. Исключения: `test_dns_matrix`
вариант не ставит и требует уже установленный `redis-cloudpirates` — без его
подов ячейка падает; `test_drain` работает только с уже установленными
вариантами и пропускает прогон, если подов вариантов в namespace нет;
`test_coexistence` сам ставит две свои копии в `<namespace>-a` и
`<namespace>-b`. Затем сценарии пишут в `artifacts/<run-id>/report.json` и
`report.md`. Каталог в `.gitignore`.
При параллельном прогоне каждый воркер пишет свою часть `report-<worker>.json`,
а контроллер сливает их в общий отчёт после завершения: иначе в `report.json`
остались бы сценарии только последнего воркера.

Параметры окружения:

| Переменная | По умолчанию | Что задаёт |
|---|---|---|
| `E2E_KUBE_CONTEXT` | не задана | контекст kubeconfig для `kubectl` (по умолчанию текущий) |
| `E2E_RUN_ID` | генерируется | идентификатор прогона для каталога `artifacts/` |
| `E2E_WRITER_THREADS` | `4` | потоков writer-клиента на вариант |
| `E2E_PAYLOAD_BYTES` | `20000` | размер значения |
| `E2E_STABILIZE_S` | `30` | сколько писать до отказа |
| `E2E_RTO_TIMEOUT_S` | `180` | предел ожидания нового мастера и записи |
| `E2E_RECOVERY_TIMEOUT_S` | `300` | предел восстановления здоровья варианта |
| `E2E_POD_RETURN_TIMEOUT_S` | `E2E_RECOVERY_TIMEOUT_S` | предел ожидания возврата пересозданного пода в роль реплики в `test_failover` |
| `E2E_INSTALL_TIMEOUT_S` | `900` | таймаут установки копии в `test_coexistence` |
| `E2E_COEXISTENCE_METRICS_TIMEOUT_S` | `180` | ожидание метрик обеих копий в `test_coexistence` |
| `E2E_COEXISTENCE_CLEANUP_TIMEOUT_S` | `240` | ожидание удаления namespace и PV копии (`b`, затем `a`) |
| `E2E_RPO_WINDOW_S` | `1` | окно RPO; предел в записях = скорость × окно |
| `E2E_PERF_PROFILES` | все девять | профили нагрузки через запятую: `pipeline-64b,pipeline-1kb,mixed-1kb,pipeline-8kb,payload-20kb,payload-100kb,payload-120kb,latency-1kb,saturation-1kb` |
| `E2E_PERF_LATENCY_REQUESTS` | `20000` | запросов в отдельном замере задержки (один клиент, без пайплайна) |
| `E2E_DRAIN_TIMEOUT_S` | `120` | таймаут одного `kubectl drain` |
| `E2E_DRAIN_HEALTH_SETTLE_S` | `60` | сколько держать проверку здоровья, пока узел в `cordon` |
| `E2E_ALLOW_DESTRUCTIVE` | не задана | `1` разрешает `drain`, сетевой `partition`/`degradation`, `test_node_failure` и DNS-матрицу; без неё сценарии пропускаются |
| `E2E_NODE_FAILURE_ZONE` | не задана | зона для двух последовательных остановок ВМ в `test_node_failure`; по умолчанию выбирается зона с двумя узлами, а реплики CoreDNS перед остановкой уводятся с целевого узла |
| `E2E_NODE_RETURN_TIMEOUT_S` | `600` | ожидание возврата остановленной ВМ и узла в `Ready` в `test_node_failure` |
| `E2E_NODE_POD_TIMEOUT_S` | `600` | ожидание переезда и готовности подов после остановки узла |
| `E2E_NODE_COREDNS_TIMEOUT_S` | `600` | ожидание возврата CoreDNS после шага `test_node_failure` |
| `E2E_NODE_LOCAL_TIMEOUT_S` | `300` | ожидание готовности NodeLocal DNSCache после возврата узла |
| `E2E_NODE_POLL_S` | `1` | интервал опроса подов, мастера, кворума и здоровья в фоновом наблюдателе `test_node_failure` |
| `E2E_DNS_MATRIX` | не задана | `1` разрешает `test_dns_matrix` (долгий прогон, отдельно от ночного) |
| `E2E_DNS_MATRIX_VARIANTS` | `redis-cloudpirates` | варианты DNS-матрицы через запятую; например, `redis-groundhog2k` — в прогоне #240 |
| `E2E_DNS_COREDNS_REPLICAS` | `3` | сколько реплик CoreDNS ставить на время ячейки |
| `E2E_DNS_OUTAGE_S` | `180` | сколько секунд держать CoreDNS выключенным в ячейке `dns` |
| `E2E_DNS_PROBE_TIMEOUT_S` | `5` | таймаут одного `kubectl exec` пробы: `exec` идёт через API-сервер и занимает около секунды |
| `E2E_DNS_QUIET_AFTER_S` | `120` | сколько наблюдать отказ, прежде чем признать, что DNS его пережил |
| `E2E_DNS_PROBE_INTERVAL_S` | `0.2` | интервал пробы Sentinel в DNS-матрице |
| `E2E_DNS_NODE_TIMEOUT_S` | `900` | таймаут ожидания узла после остановки/возврата в DNS-матрице |
| `E2E_DNS_STOP_NODE` | не задана | фиксированный узел для ячейки `zone` DNS-матрицы (должен быть в кластере; реплика CoreDNS перед остановкой переносится на него) |
| `E2E_DNS_ZONE` | не задана | фиксированная зона для ячейки `zone`: предпочитается узел с репликой CoreDNS в этой зоне (минимальное имя среди них), иначе минимальное имя узла зоны с переносом реплики |
| `E2E_DNS_REPEATS` | `1` | сколько раз повторить каждую ячейку DNS-матрицы на одном стенде |
| `E2E_DNS_ENDPOINTS_INTERVAL_S` | `0.5` | интервал опроса Endpoints `kube-dns` при записи времени удаления адреса |
| `E2E_DNS_COREDNS_READY_TIMEOUT_S` | `600` | таймаут ожидания новой реплики CoreDNS после остановки узла |
| `E2E_NETWORK_OUTAGE_S` | `60` | длительность сетевого разрыва или деградации, с (диапазон из issue #152 — 60–120) |
| `E2E_NETWORK_DELAY_MS` | `150` | задержка `tc netem` в режиме `degradation`, мс |
| `E2E_NETWORK_JITTER_MS` | `50` | джиттер `tc netem`, мс |
| `E2E_NETWORK_LOSS_PERCENT` | `10` | потери пакетов в режиме `degradation`, % |
| `E2E_NETWORK_ZONE` | не задана | какую зону отрезать (`a` или `ru-central1-a`); по умолчанию зона мастера/большинства мастеров |
| `E2E_NETWORK_WAIT_REPLICAS` | `1` | число реплик для `WAIT` в writer сетевого сценария |
| `E2E_NETWORK_WAIT_TIMEOUT_MS` | `1000` | таймаут `WAIT`, мс |
| `E2E_NETWORK_WRITE_INTERVAL_S` | `0.2` | пауза между попытками записи writer, с |
| `E2E_NETWORK_STABILIZE_S` | `5` | сколько писать до включения эксперимента, с |
| `E2E_NETWORK_SAMPLE_INTERVAL_S` | `5` | интервал снимков примерно во время отказа, с |
| `E2E_NETWORK_INJECT_TIMEOUT_S` | `90` | ожидание статуса `Injected` у `NetworkChaos`, с |
| `E2E_NETWORK_DELETE_TIMEOUT_S` | `120` | ожидание удаления CR и снятия правил, с |
| `E2E_NETWORK_RECOVERY_TIMEOUT_S` | `300` | ожидание восстановления после снятия эксперимента, с |
| `E2E_NETWORK_RECOVERY_POLL_S` | `2` | интервал опроса восстановления, с |
| `E2E_NETWORK_RECOVERY_SETTLE_S` | `3` | пауза перед финальным снимком после восстановления, с |
| `E2E_NETWORK_WRITER_WAIT_S` | `90` | ожидание первой подтверждённой записи во всех зонах, с |
| `E2E_NETWORK_RPO_WINDOW_S` | `1` | окно RPO для сетевого сценария, с |
| `YC_FOLDER_ID` | из профиля `yc` | каталог стенда для `yc compute` при отказе зоны |

Флаги pytest: `--variant NAME` (можно несколько), `--copy LABEL` (можно
несколько), `--context`, `--namespace`, `--run-id`, `--artifacts-dir`.

### drain

`test_drain` идёт по каждому узлу: снимает список подов, выполняет
`kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=N`, снимает
здоровье вариантов, пока узел ещё в `cordon`, и в `finally` делает `uncordon`.
После этого ждёт `Ready` узла и готовности вариантов.

Со строгим spread по зонам поду некуда встать, пока узел в `cordon`: drain
останавливается на втором поде и заканчивается таймаутом. Поэтому
`drain_completed` — метрика, а инварианты — `healthy_after_drain` (кворум или
слоты сохранились, пока узел разбирали) и `restored` (узел и варианты вернулись
в строй). Сценарий вытесняет поды всех четырёх вариантов, поэтому не
запускается параллельно с остальными: `pytest -m "cluster and not destructive"`
для прогона без него.

### Сетевой partition и деградация

`test_network_partition` — разрушительный сценарий, отдельный от ночного прогона:
нужен установленный Chaos Mesh (`chaos/README.md`) и `E2E_ALLOW_DESTRUCTIVE=1`. Для каждого варианта он гоняет два
режима: DROP между одной зоной и остальными (`network_partition`) и `tc netem` с
задержкой и потерями (`network_degradation`). Поды данных и Sentinel, kubelet, API и
диск `yc-network-ssd` остаются живы: `NetworkChaos` действует только в network
namespace выбранных подов варианта и подов-проб.

```bash
E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition
E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition \
  --variant redis-cloudpirates
```

Writer и пробы живут в отдельных подах-пробах с `redis-cli` в каждой зоне: запись
через `kubectl port-forward` идёт мимо правил пода и разрыва не увидела бы. По
умолчанию отрезается зона с мастером у Sentinel или зона с большинством мастеров
шардов у кластера; `E2E_NETWORK_ZONE` (например, `a` или `ru-central1-a`) задаёт
зону явно. У Sentinel-вариантов `WAIT` по умолчанию `1`, а не `2`: после отрезания
одной зоны на живой стороне остаются мастер и одна реплика, и `WAIT 2` не
подтвердится уже никогда. Окно отказа, задержка, джиттер и потери задаются
переменными `E2E_NETWORK_*`.

Что пишется в отчёт: смены мастера, `master_link_status`, `SENTINEL
get-master-addr-by-name`/`ckquorum`, `CLUSTER INFO`/`CLUSTER SHARDS`/`CLUSTER NODES`,
ответы проб из каждой зоны, ошибки writer, split-brain, потеря подтверждённых записей
и времена восстановления. Инварианты: `health_ok`, `write_resumed`,
`replication_restored`, `no_split_brain`, `rpo_ok`, плюс `quorum_restored` у Sentinel
или `slots_ok` у кластера.

Ограничения: CoreDNS в `kube-system` вне namespace-scoped Chaos Mesh, поэтому
недоступные DNS-endpoints здесь не моделируются (это DNS-матрица); `--copy`
пропускается, потому что `targetNamespace` фиксирован на `redis-valkey-lab`; правила
`tc` на Cilium в туннельном режиме VxLAN требуют отдельной проверки на стенде.

### Две копии в разных namespace

Сценарий `test_coexistence` (`pytest -m coexistence`) ставит один и тот же
чарт дважды — в namespace `<namespace>-a` и `<namespace>-b` — с одинаковыми
release name и values. Метки подов у копий совпадают, как у двух приложений в
одном кластере: Kubernetes выбирает поды по метке в пределах namespace, и
spread-ограничения тоже считаются по namespace, поэтому это штатная ситуация,
а не коллизия.

Что проверяется:

- поды копий не пересекаются (сравниваются `namespace/имя`) и число подов
  каждой копии равно ожидаемому;
- внутри копии поды данных стоят в трёх зонах и на трёх узлах, у кластера — в
  трёх зонах мастера. Общая посадка копий на одни узлы пишется в отчёт, но
  ошибкой не считается: spread считается по namespace;
- ключи копий не смешиваются: маркер из `a` не виден в `b`, а хеш-теги копий
  (`{lab-a}`, `{lab-b}`) попадают в разные слоты;
- отказ мастера `a` не меняет мастер `b`, не рвёт запись в `b` и не трогает
  ключи `b`;
- метрики обеих копий приходят в VictoriaMetrics по одной серии на под:
  `redis_up` и `redis_connected_clients` сверяются по `namespace/pod`,
  `count by (namespace, pod)` равен единице, дублей и лишних серий нет;
- после проверки копия `b` удаляется: её релизы и CR снимаются, namespace
  `<namespace>-b` удаляется, PVC и PV исчезают, а копия `a` остаётся живой с
  маркерным ключом. Затем снимается и копия `a` вместе с namespace, PVC и PV:
  стенд возвращается к исходному набору, поэтому варианты можно прогонять по
  одному через `--variant` без чужих подов и метрик в общем namespace
  `<namespace>-a`. Общий оператор `valkey-operator` не трогается.

```bash
pytest -m coexistence                                   # все четыре варианта
pytest -m coexistence --variant redis-cloudpirates      # одна пара копий
```

Восемь копий — это 30 PVC по 40 ГиБ, около 1,2 ТиБ. Квота SSD в Yandex Cloud
считается по зонам (400 ГиБ на зону), и вместе с загрузочными дисками узлов
полный набор в неё не влезает. Поэтому сценарий запускают по подмножеству
вариантов через `--variant`: на одном варианте это две копии и 6–12 PVC.

Остальные сценарии идут по копиям флагом `--copy a` (можно несколько): у
копии свой namespace, а отчёт и артефакты получают суффикс
(`redis-cloudpirates-a`). Замер выполняется по копии `a`, копия `b` стоит
контролем: `test_performance` проверяет, что в `b` не появилось ключей
профиля, мастер не менялся, evictions и AOF не двигались, и пишет это
инвариантом `idle_copy_untouched`.

```bash
pytest -m "cluster and not performance and not destructive" --copy a --copy b
pytest -m performance --copy a --copy b
```

Drain перечисляет поды всех namespace (`kubectl get pods -A`), поэтому видит
обе копии и считает восстановление по каждой отдельно.

### DNS-матрица

Отдельный маркер: `E2E_DNS_MATRIX=1 E2E_ALLOW_DESTRUCTIVE=1 pytest -m dns_matrix`.
Меряется `redis-cloudpirates`: сколько длится окно, когда его Sentinel не может
разрешить имя мастера. Две ячейки — отказ только CoreDNS (`dns`) и отказ узла с
репликой CoreDNS (`zone`), обе с постоянно установленным NodeLocal DNSCache.
Вариант переопределяется `E2E_DNS_MATRIX_VARIANTS` (например, `redis-groundhog2k`
в прогоне issue #240); остальные варианты в матрице по умолчанию не измеряются.

Что важно знать при запуске:

- `kube-dns-autoscaler` в Managed K8s сам считает реплики CoreDNS по числу
  узлов и возвращает их через несколько секунд после `scale 0`. На время
  ячейки он выключается, иначе отказ DNS не воспроизводится: без остановки
  автоскейлера CoreDNS вместо нуля реплик остаётся на двух.
- Матрица не ставит и не выключает NodeLocal DNSCache: он установлен в
  `kube-system` постоянно Helm-чартом
  [node-local-dns 2.1.0](../helm/node-local-dns/values.yaml), команда установки —
  в [docs/stand.md](../docs/stand.md#nodelocal-dnscache). В `config.cilium`
  чарт создаёт `CiliumLocalRedirectPolicy` `node-local-dns`: трафик подов к
  ClusterIP `kube-dns` (`10.96.0.2:53`) перехватывается и направляется в под
  NodeLocal на том же узле, поэтому `resolv.conf` подов остаётся штатным
  (`nameserver 10.96.0.2`). Имена `cluster.local` и обратные зоны
  `in-addr.arpa`, `ip6.arpa` NodeLocal пересылает в созданный чартом сервис
  `kube-dns-upstream` с подами CoreDNS, остальные — на
  upstream-серверы узла. Перед ячейкой ждётся готовность подов NodeLocal на
  всех узлах кластера: число подов берётся из `status.desiredNumberScheduled`
  DaemonSet `node-local-dns` (запасной вариант — число узлов), а набор узлов
  подов сверяется с набором узлов кластера, чтобы поймать пропуск и дубль; если
  подов нет, ячейка получает `valid: false`.
- Узел Managed K8s нельзя погасить через Instance Group: API отвечает «entity
  management is only allowed to managed-kubernetes.nodeGroup». `yc compute
  instance stop` работает, но группа возвращает инстанс в RUNNING через
  несколько минут, поэтому ячейка `zone` меряет не заданное окно, а поведение
  платформы. Каталог для `yc` берётся из `YC_FOLDER_ID`, потому что профиль
  может указывать на другой.
- Отказ зоны не обязан ломать DNS: реплики CoreDNS и поды могут стоять в
  разных зонах. Прогон ждёт окно отказа `E2E_DNS_QUIET_AFTER_S` (по умолчанию
  120 с); если пробы всё это время отвечают, окно записывается нулевым, а не
  выдумывается.
- Проба не только спрашивает Sentinel, но и разрешает имя из его ответа
  (`getent hosts` в том же поде): клиент резолвит это имя на каждом
  подключении, поэтому отказ CoreDNS рвёт соединение, даже когда Sentinel
  отвечает. Ответ-IP не разрешается.
- Под мастера из пробы исключается: своё полное имя он разрешает из
  `/etc/hosts`, и `getent` не идёт в CoreDNS, поэтому с ним окно выходило
  нулевым даже при погашенном CoreDNS.
- Ячейка действительна (`valid`), только если число реплик CoreDNS совпадает
  с заданным, поды NodeLocal готовы и `dns_path.path_valid`: у всех пробных
  подов `resolv.conf` — `nameserver 10.96.0.2`, активный
  `getent hosts kubernetes.default.svc.cluster.local` прошёл, прирост счётчиков
  NodeLocal и CoreDNS положителен. В артефакт `dns-{outage}[-rN].json` пишутся `dns_probe`
  (запрос и прирост счётчиков), `dns_path` (`path: "nodelocal"`, `probe_pods`,
  `probes`, `resolv_matches`, `probes_match`, `path_valid`), снимки
  `cilium_before`/`cilium_after` (`cilium-dbg service list`, backend-адреса
  `kube-dns` и `kube-dns-upstream`; в фильтр явно входят `10.96.0.2`, IP подов
  CoreDNS и ClusterIP сервиса `kube-dns-upstream`, если он есть),
  `cilium_inventory`, `node_local_ttl_s` /
  `node_local_denial_ttl_s` и счётчики
  `node_local_requests`/`node_local_hits`/`node_local_misses` (misses — сумма
  cache и proxy misses).
- Инвентаризация Cilium (`cilium_inventory`) только читает кластер: образы
  `cilium-agent`, `cilium-operator` и `hubble-relay`, поля `cilium-config`
  (`kube-proxy-replacement`, `routing-mode`, `tunnel-protocol`,
  `enable-bpf-masquerade`, `enable-local-redirect-policy`) и его метки,
  наличие DaemonSet `kube-proxy`, CRD
  `ciliumnodeconfigs.cilium.io` и `ciliumlocalredirectpolicies.cilium.io`,
  существующие LRP, вывод `cilium-dbg config get kube-proxy-replacement` и
  `cilium-dbg status --verbose`, а также `kubectl auth can-i` на patch
  `cilium-config`, create `CiliumNodeConfig` и `CiliumLocalRedirectPolicy`.
  Сценарий эти поля не меняет: LRP создаёт Helm-чарт, а записи в
  `cilium-config` и `CiliumNodeConfig` матрица не делает.
- `kubectl exec` идёт через API-сервер и занимает около секунды, поэтому
  таймаут пробы — `E2E_DNS_PROBE_TIMEOUT_S` (по умолчанию 5 с), а не 1 с:
  на секунде пробы падали по накладным расходам `exec`, а не по DNS.
- Остановка узла оставляет в API сотни подов `ContainerStatusUnknown`
  (kubelet остановленной ВМ не подтверждает их удаление), а на вернувшемся
  узле — taint-и `node.cloudprovider.kubernetes.io/shutdown` и
  `node.kubernetes.io/unreachable`. В начале каждой ячейки и сразу после
  возврата узла сценарий удаляет такие поды во всех namespace через
  `kubectl delete pod --force --grace-period=0` и снимает эти taint-и; счётчики
  до/после и проверка `ok` пишутся в поле `cleanup` артефакта ячейки, провал
  проверки валит ячейку.

В отчёт по каждому варианту идут `dns_window_s` (сколько проба не отвечала),
`t_switch_s` (когда сменился адрес мастера) и `dns_quorum_min` (минимум
живых Sentinel по `ckquorum`).

## Результат полного прогона

Полный набор e2e проходит четыре установки, четыре отказа мастера
под нагрузкой и проверку потери записей — 12 из 12; установка прошла у всех
четырёх вариантов (`pass`). Отчёт складывается в
`e2e/artifacts/<run-id>/` (каталог в `.gitignore`, в репозиторий отчёты не
попадают); как запускать — в разделе «cluster-режим» выше.

Замеры отказа мастера и потери записей — в подразделе «Отказ мастера»
([README.md](../README.md#отказоустойчивость)).

Версии стенда: Redis 8.12.2, Valkey 9.2.2, чарты groundhog2k 2.5.6,
CloudPirates 0.42.11, официальный чарт Valkey 1.1.1, оператор 0.10.1.

## performance-режим

Отдельный маркер: `pytest -m performance`. Сценарий ставит в namespace по поду
`redis-benchmark` на каждый узел с закреплённым образом `redis:8.12.2` (тот же
digest, что у CloudPirates), чтобы клиент был одинаковым для Redis и для Valkey
и не делил CPU-лимит с сервером. Мастер меряется клиентом из соседней зоны:
замер с того же узла идёт через loopback и даёт на порядок больше. Дальше по
каждому профилю идёт preload набора ключей, замер задержки одним клиентом без
пайплайна, SET и GET.

Чтение и запись разведены по глубине пайплайна: читать можно глубоко, а писать
надо так, чтобы AOF успевал за диском стенда (network-ssd; на 5 ГиБ
замер давал около 16 МБ/с). Иначе мастер перестаёт отвечать Sentinel, и
вместо замера движка получается замер failover.

Профиль `saturation-1kb` запускает по клиенту из каждой свободной зоны одновременно:
один `redis-benchmark` ограничен тремя ядрами своего пода, и без копий замер
описывал бы клиент, а не мастер. Пропускная способность копий складывается,
задержка берётся худшая. Остальные профили идут одним клиентом, чтобы цифры
оставались сопоставимы между вариантами и замерами.

Во время каждого профиля фоновый сэмплер снимает загрузку узлов через kubelet
summary API (`metrics-server` в Managed Kubernetes нет). В отчёт попадают пик
CPU узла, процент памяти, самый нагруженный под и его ядра. По ним видно, во
что упёрся прогон: в клиент, сервер, узел или диск стенда.

| Профиль | Значение | Чтение, клиенты×пайплайн | Запись, клиенты×пайплайн | Запросов | Что проверяет |
|---|---|---|---|---|---|
| `pipeline-64b` | 64 Б | 192×32 | 48×16 | 3 000 000 | предел пропускной способности |
| `pipeline-1kb` | 1 КиБ | 192×32 | 6×4 | 1 500 000 | предел сети на среднем размере |
| `mixed-1kb` | 1 КиБ | 96×16 | 6×4 | 1 000 000 | кэш-нагрузка |
| `pipeline-8kb` | 8 КиБ | 48×16 | 4×2 | 300 000 | сеть на крупном значении с пайплайном |
| `payload-20kb` | 20 КиБ | 8×4 | 1×1 | 75 000 | память, диск, перезапись AOF |
| `payload-100kb` | 100 КиБ | 4×2 | 1×1 | 15 000 | крупные объекты и сеть |
| `payload-120kb` | 120 КиБ | 4×2 | 1×1 | 9 000 | очень крупные объекты, память |
| `latency-1kb` | 1 КиБ | 1×1 | 1×1 | 20 000 | задержка без очереди |
| `saturation-1kb` | 1 КиБ | 64×16 ×2 копии | 2×2 ×2 копии | 400 000 (2 копии по 200 000) | предел мастера и сети, а не клиента |

Отдельный замер задержки в каждом профиле идёт одним клиентом без пайплайна:
`E2E_PERF_LATENCY_REQUESTS` (по умолчанию 20 000). Объём взят не из профиля,
потому что сотни тысяч запросов без пайплайна — это десятки минут и таймаут
`kubectl exec`.

Если мастер не выдержал пайплайн и Sentinel успел переключить вариант прямо
во время замера, клиент получает обрыв. Такой профиль повторяется один раз на
новом мастере, а факт повтора и текст ошибки попадают в отчёт и в инвариант
`no_failover_during_benchmark`.

У Sentinel-вариантов один мастер, у кластера — три шарда: замер идёт по
каждому мастеру с литеральным хеш-тегом `{tag}`, чтобы ключи не разъезжались
по слотам, а клиент берётся из соседней зоны (мастер в `a` меряется из `d`,
в `d` — из `f`, в `f` — из `a`). В отчёте пропускная способность шардов складывается, задержка
берётся худшая. Кроме клиентских цифр пишутся серверные: занятая память, число
ключей, `evicted_keys` и идёт ли перезапись AOF.

Профили запускаются последовательно: параллельный прогон поделил бы CPU и
диск узлов и сравнивал бы не движки, а расписание.

## Что уже есть и чего нет

Реализовано: каркас `lab/`, четыре адаптера, `test_install`,
`test_failover` + RPO и возврат пересозданного пода в роль реплики
(инвариант `pod_returned`), `test_performance` (девять профилей нагрузки, включая
насыщение двумя клиентами и сэмплер загрузки узлов), `test_drain` за флагом
`E2E_ALLOW_DESTRUCTIVE=1`, `test_dns_matrix` (`lab/dns.py`, за флагами
`E2E_DNS_MATRIX=1` и `E2E_ALLOW_DESTRUCTIVE=1`), `test_network_partition`
(`lab/chaos.py`, `lab/partition.py`, за `E2E_ALLOW_DESTRUCTIVE=1` и установленным
Chaos Mesh), `test_coexistence` (две копии каждого варианта в разных namespace),
`test_node_failure` (две последовательные остановки ВМ в одной зоне по методике
#257, за `E2E_ALLOW_DESTRUCTIVE=1`), разрешение разрушительных сценариев в
`lab/stand.py`, pr-режим.

Пока нет (по вехам из `e2e/DESIGN.md`):

- создание и удаление стенда в `lab/stand.py`, `test_zone_failure`;
- ночной прогон и сравнение с прошлым запуском.

Проверка возврата пода в кластер вошла в `test_failover`: отдельного сценария
`test_pod_return` нет.

Все четыре адаптера проверены живьём на стенде: установка,
подъём кластера и отказ мастера проходят. У `valkey-operator` селектор подов —
`valkey.io/cluster`, потому что `app.kubernetes.io/instance` оператор ставит
на каждый узел (`valkey-cluster-0-0`), а не на кластер целиком.
