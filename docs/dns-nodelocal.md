# NodeLocal DNS и окно недоступности Sentinel при отказе узла с репликой CoreDNS

Краткое резюме — в [README.md](../README.md#nodelocal-dns-и-окно-недоступности-sentinel-при-отказе-узла-с-репликой-coredns). Поведение CoreDNS без NodeLocal — в [docs/dns-coredns.md](dns-coredns.md).

## Текущая установка: Helm-чарт с CiliumLocalRedirectPolicy

В стенде NodeLocal DNSCache 1.23.0 ставится в `kube-system` постоянно Helm-чартом [lablabs/node-local-dns 2.1.0](https://github.com/lablabs/k8s-nodelocaldns-helm) (исторические замеры ниже шли на 1.26.4) с values [helm/node-local-dns/values.yaml](../helm/node-local-dns/values.yaml). Команда установки — в [docs/stand.md](stand.md#nodelocal-dnscache). В Cilium-режиме чарт:

- включает `config.cilium` и `config.localDnsIp: 10.96.0.2` — тот же адрес, что у ClusterIP сервиса `kube-dns`;
- создаёт `CiliumLocalRedirectPolicy` `node-local-dns`: она перехватывает трафик подов к `10.96.0.2:53` (UDP и TCP) и направляет его в под NodeLocal на том же узле по меткам `app.kubernetes.io/name=node-local-dns` и `app.kubernetes.io/instance=node-local-dns`;
- запускает DaemonSet без `hostNetwork`; под NodeLocal слушает `0.0.0.0:53` и отдаёт метрики на порту 9253;
- создаёт сервис `kube-dns-upstream` с селектором `k8s-app: kube-dns` — в него NodeLocal пересылает имена `cluster.local:53` и обратные зоны `in-addr.arpa:53`, `ip6.arpa:53` (`forward . __PILLAR__CLUSTER__DNS__`), чтобы не попасть снова в перехватываемый LRP `kube-dns`; остальные имена уходят на upstream-серверы узла (`__PILLAR__UPSTREAM__SERVERS__`);
- задаёт зоны `cluster.local:53`, `in-addr.arpa:53` и `ip6.arpa:53` с кэшем 30 с и denial 5 с, `.:53` — с тем же кэшем; `errors`, `reload`, `log`, `bind 0.0.0.0`, `forward`, `prometheus` и `health` включены шаблоном чарта.

Обратные зоны нужны в CoreDNS: он отвечает на PTR подов (`pods insecure`) и сервисов и передаёт внешние адреса дальше по `fallthrough`. Без них NodeLocal отправлял PTR на upstream узла, и `getent hosts <ip>` из пода не находил имя пода. На этом падала установка `redis-groundhog2k`: её init-скрипт проверяет так адрес мастера (`No valid DNS entry found!`) и не поднимал реплики.

`resolv.conf` подов при этом штатный: `nameserver 10.96.0.2`, как и в обычном `ClusterFirst`. `dnsConfig.options` (`ndots: 2`, `timeout: 1`, `attempts: 2`) в [helm/redis-cloudpirates/values.yaml](../helm/redis-cloudpirates/values.yaml) остаются.

DNS-матрица (`e2e/scenarios/test_dns_matrix.py`) измеряет только этот постоянный тракт: ячейки `dns` и `zone` без сравнения с выключенным NodeLocal. Перед ячейкой проверяется, что поды NodeLocal готовы, а `dns_path` подтверждает тракт: у всех пробных подов `nameserver 10.96.0.2`, активный `getent hosts kubernetes.default.svc.cluster.local` прошёл, прирост счётчиков кэша положителен и у NodeLocal, и у CoreDNS (`path: "nodelocal"`). Артефакт ячейки называется `dns-{outage}[-rN].json`.

Исторические замеры ниже выполнены до перехода на эту установку: в #123 и #187 NodeLocal ставился официальным манифестом и в обычном `ClusterFirst` не получал трафик подов, а в #243 подам временно задавался `dnsConfig` с `169.254.20.10`. Они оставлены как история и не описывают текущую схему.

## Исторический замер issue #243: инвентаризация Cilium и NodeLocal через `dnsConfig`

### Инвентаризация Cilium (только чтение)

Перед замером состояние кластера снято без изменений конфигурации; поля попали в артефакт каждой ячейки (`cilium_inventory`) и в ручную сводку:

- образы: `cilium-agent` — `cr.yandex/crpsjg1coh47p81vh2lc/k8s-addons/cilium/ya-cilium:v1.15.10-423fe2bf-ead26110`, `cilium-operator` — `.../cilium/operator-generic:v1.15.10-ead26110`, `hubble-relay` — `.../cilium/hubble-relay:v1.15.10-ead26110`;
- `cilium-config` в `kube-system`: `kube-proxy-replacement: strict`, `routing-mode: tunnel`, `tunnel-protocol: vxlan`, `enable-bpf-masquerade: false`; метка `addonmanager.kubernetes.io/mode: Reconcile`;
- `cilium-dbg config get kube-proxy-replacement` в `cilium-agent` возвращает `strict`; `cilium-dbg status --verbose`: `KubeProxyReplacement: Strict`, `Cilium: Ok`, `Host Routing: Legacy`, `Masquerading: IPTables`, `Kubernetes: Ok 1.35 (v1.35.1)`;
- DaemonSet `kube-proxy` в `kube-system` отсутствует — его роль выполняет Cilium;
- CRD `ciliumnodeconfigs.cilium.io` и `ciliumlocalredirectpolicies.cilium.io` установлены (`2026-12-27T03:53:15Z`), объектов `CiliumLocalRedirectPolicy` в кластере нет;
- `kubectl auth can-i` на `patch configmaps -n kube-system`, `get configmaps -n kube-system`, `create`/`update ciliumnodeconfigs.cilium.io` и `create ciliumlocalredirectpolicies.cilium.io` отвечает `yes`, но фактические записи в `cilium-config`, `CiliumNodeConfig` и `CiliumLocalRedirectPolicy` не выполнялись.

По исходникам Cilium v1.15.10 (`daemon/cmd/kube_proxy_replacement.go`) значение `strict` — устаревший синоним `true` и разбирается в той же ветке: kube-proxy replacement включён целиком. Метка `Reconcile` у `cilium-config` означает, что аддон управляется control plane Managed K8s и ручные правки конфигурации могут быть откатаны, поэтому в сценарии она только читалась.

В снимках `cilium-dbg service list` (`cilium_before`/`cilium_after` в артефакте) сервис `kube-dns` `10.96.0.2:53` указывает на три IP подов CoreDNS. В ячейках с NodeLocal рядом появляется второй сервис `10.96.27.255:53` — это `kube-dns-upstream` из манифеста NodeLocal с теми же тремя backend-ами: именно через него NodeLocal пересылает промахи кэша в CoreDNS. Снимок фильтруется по IP подов CoreDNS на начало ячейки, поэтому в `cilium_after` после пересоздания реплик видны только строки с прежними IP и строкой сервиса; после `zone` мёртвого IP остановленной реплики в карте нет.

### Как NodeLocal попадал в тракт в замере #243

В обычном `ClusterFirst` поды ходят на `10.96.0.2:53`, и Cilium в `strict` DNAT-ит сервис BPF-картой сразу в поды CoreDNS, минуя адрес `169.254.20.10` и iptables node-cache. Поэтому в замерах `20261223` и `20261224` (issue #123 и #187) ячейки «с NodeLocal» и «без него» шли одним путём через CoreDNS. В ячейках `plain` прогона #243 это повторено: `resolv.conf` пробных подов — `10.96.0.2`, NodeLocal выключен, `coredns_cache_requests_total` растёт.

Чтобы проверить именно NodeLocal, в ячейках «включён» на время замера патчился шаблон StatefulSet `redis-cloudpirates`: `dnsPolicy: None`, `dnsConfig.nameservers: ["169.254.20.10"]`, исходные `searches` дополнялись кластерными (`redis-valkey-lab.svc.cluster.local`, `svc.cluster.local`, `cluster.local`), `options` (`ndots:2`, `timeout:1`, `attempts:2`) сохранялись. `updateStrategy` временно переводился в `OnDelete`, поды пересоздавались по одному. LRP (`CiliumLocalRedirectPolicy`) тогда не использовался: CRD есть, объектов нет, по условию issue #243 в `cilium-config`/`CiliumNodeConfig` записи не делались. В `finally` шаблон и стратегия возвращались, поды пересоздавались с исходным `dnsConfig`, и только после этого NodeLocal гасился: иначе старые поды с `169.254.20.10` оставались без DNS и следующая ячейка получала чужой `resolv.conf`.

Ячейка получала `valid: true`, когда три реплики CoreDNS готовы, состояние NodeLocal совпадает с заданным и `dns_path.path_valid`: у всех пробных подов `resolv.conf` с ожидаемым nameserver (`169.254.20.10` с NodeLocal, любой не NodeLocal без него), активный `getent hosts kubernetes.default.svc.cluster.local` прошёл, а счётчики выросли — с NodeLocal и `node_local_requests`, и `coredns_cache_requests` (промах кэша ушёл в CoreDNS), без NodeLocal только `coredns_cache_requests`. Поля `dns_probe` и `dns_path` пишутся в артефакт ячейки.

### Результаты четырёх ячеек (`20261227-issue243`)

Прогон `redis-cloudpirates`, три реплики CoreDNS, TTL NodeLocal 30 с, denial 5 с, `kube-dns-autoscaler` на время ячейки остановлен. Окно — от первого отказа пробы Sentinel до первого успеха. В колонке `getent` — прирост счётчиков на один активный запрос из пробного пода (`NodeLocal / CoreDNS`), в колонке CoreDNS — суммарный прирост `coredns_cache_requests_total` за ячейку (в скобках cache misses / hits).

| Отказ | NodeLocal | DNS-окно, с | Кворум min | Переключение, с | Endpoint удалён, с | CoreDNS ready, с | NodeLocal req / hits / misses | CoreDNS req (miss / hit) | `resolv.conf` подов | `getent` (NodeLocal / CoreDNS) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- | --- | --- |
| `dns`: CoreDNS `scale 0` на 180 с | выкл | 213,9 | 3 | — | 0,2 | 33,9 | — | 85 (28 / 57) | `10.96.0.2` | 0 / +25 |
| `dns`: CoreDNS `scale 0` на 180 с | вкл | 210,8 | 3 | — | 0,3 | 35,0 | 49053 / 636 / 98086 | 63 (57 / 6) | `169.254.20.10` | +61 / +16 |
| `zone`, `ru-central1-a`, `rc1a-redis-asuk` | выкл | 10,2 | 1 | 9,8 | 309,5 | 341,9 | — | 3350 (288 / 3062) | `10.96.0.2` | 0 / +15 |
| `zone`, `ru-central1-a`, `rc1a-redis-asuk` | вкл | 0,0 | 2 | 8,6 | 310,3 | 343,2 | 17297 / 17256 / 950 | 3842 (3171 / 671) | `169.254.20.10` | +27 / +16 |

Все четыре ячейки действительны (`valid=true`, `dns_changed=true` только в ячейках с NodeLocal, `recovered=true`). В `zone` в обеих ячейках остановлен один и тот же узел `rc1a-redis-asuk` (`ru-central1-a`) с репликой CoreDNS и мастером `redis-cloudpirates-0`; до остановки реплики CoreDNS стояли на `rc1f-redis-ajaj` (`10.112.4.131`), `rc1d-redis-otux` (`10.112.1.56`) и остановленном узле (`10.112.3.129` без NodeLocal, `10.112.3.223` с ним). Вызов `yc compute instance stop` занял 36,1 и 35,0 с; узел стал `NotReady` через 6,4 и 4,6 с, `unreachable` — через 69,6 и 75,2 с. Прямой опрос мёртвого CoreDNS по IP (интервал 0,2 с, таймаут 0,5 с): таймаутов 386 из 455 и 574 из 651, последний ответ 16,4 и 20,3 с, первый таймаут 16,6 и 20,6 с, `unresponsive_in_endpoints_s` 293,1 и 290,0 с. В `dns` проба упала на 4,8 и 12,7 с, вернулась на 218,8 и 223,5 с (окно 213,9 и 210,8 с).

### Что это показывает

- **NodeLocal действительно в тракте.** В ячейках «включён» `resolv.conf` всех пробных подов — `169.254.20.10`, `getent` проходит через NodeLocal и доходит до CoreDNS после промаха кэша, а за ячейку NodeLocal обработал 49053 запроса в `dns` и 17297 в `zone`; при этом CoreDNS в `dns` получил всего 63 запроса против 85 без NodeLocal. В карте сервисов Cilium видны `kube-dns` и `kube-dns-upstream` с одними и теми же подами CoreDNS. `misses` в отчёте — сумма cache misses и proxy misses: NodeLocal пересылает промахи на `kube-dns-upstream`, поэтому misses может быть больше requests.
- **Полный отказ CoreDNS NodeLocal не сокращает.** В `dns` окно 210,8 с с NodeLocal против 213,9 с без него, кворум 3 из 3 в обеих ячейках, endpoint удалён за 0,3 и 0,2 с, CoreDNS готов через 35,0 и 33,9 с. Кэш NodeLocal снижает нагрузку на CoreDNS и отвечает попаданиями, но после 180-секундной паузы промахи и обновления TTL уходят в погашенный CoreDNS, и окно задаёт та же пауза с возвратом реплик.
- **Один повтор `zone` эффект не доказывает.** С NodeLocal проба не падала вовсе (`dns_window_s` 0,0 с), без него окно 10,2 с — первый успех до удаления мёртвого endpoint. Мастер переключился за 8,6 и 9,8 с, кворум просел до 2 и 1. Но время жизни мёртвого endpoint (290,0 против 293,1 с), готовность CoreDNS (343,2 против 341,9 с) и прямой опрос почти совпали, а разброс 5–297 с в обеих конфигурациях уже известен по #168 и #187. Нулевое окно с NodeLocal укладывается в гипотезу, что локальный кэш на живых узлах с TTL 30 с перекрыл переключение мастера за 8,6 с; для подтверждения нужны повторы `zone` с тем же `dnsConfig`.

### Выводы по issue #243

- Кластер: Cilium v1.15.10 (`ya-cilium`), `kube-proxy-replacement: strict` (в v1.15.10 устаревший синоним `true`), `routing-mode: tunnel`, `tunnel-protocol: vxlan`, kube-proxy DaemonSet отсутствует, `cilium-config` под меткой `Reconcile`, CRD `CiliumNodeConfig` и `CiliumLocalRedirectPolicy` есть, LRP-объектов нет; права `can-i` на правку есть, но запись не выполнялась.
- При принудительном `dnsConfig` (`dnsPolicy: None`, `nameservers: [169.254.20.10]`) NodeLocal получает DNS-трафик подов и подтверждён `resolv.conf`, счётчиками NodeLocal и CoreDNS, активным `getent` и картой сервисов Cilium.
- Сокращения окна недоступности Sentinel не доказано: при полном отказе CoreDNS окно практически одинаковое (210,8 против 213,9 с), а единственный повтор `zone` (0,0 против 10,2 с) лежит в известном разбросе и не меняет ни время жизни мёртвого endpoint, ни готовность CoreDNS. Причина долгих окон — IP мёртвой реплики CoreDNS в Endpoints `kube-dns`, который Cilium в strict продолжает выбирать backend-ом; NodeLocal помогает нагрузкой и кэшем в пределах TTL, но не убирает этот IP.

## Исторические замеры (обычный `ClusterFirst`)

Замер (`20261223-adf-dns-zone` и `20261223-adf-dns-dns`): три реплики CoreDNS, `kube-dns-autoscaler` на время ячейки остановлен, ячейки `dns` и `zone` прогнаны с NodeLocal DNSCache 1.26.4 и без него только для `redis-cloudpirates`. NodeLocal ставился официальным манифестом в `kube-system`, из манифеста убраны метки `addonmanager.kubernetes.io/mode: Reconcile` и `kubernetes.io/cluster-service: "true"`: Managed K8s удаляет с ними DaemonSet через 10–20 с после старта. Окно — от первого отказа пробы Sentinel до восстановления, кворум — минимум `SENTINEL ckquorum`, endpoint удалён и CoreDNS ready — секунды от начала отказа.

| Отказ | Повтор | NodeLocal | DNS-окно, с | Кворум min | Endpoint удалён, с | CoreDNS ready, с |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 1 | выкл | 280,4 | 1 | 311,5 | 345,0 |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 1 | вкл | 287,5 | 2 | 308,1 | 340,8 |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 2 | выкл | 20,9 | 1 | 313,0 | 346,8 |
| `zone`, `ru-central1-a` (`rc1a-redis-ekaq`) | 2 | вкл | 19,8 | 1 | 304,6 | 337,3 |
| `dns`: CoreDNS `scale 0` на 180 с | — | выкл | 215,3 | 3 | 0,6 | 36,9 |
| `dns`: CoreDNS `scale 0` на 180 с | — | вкл | 216,5 | 2 | 0,6 | 33,6 |

Все шесть ячеек действительны. Для `zone` узел и зона зафиксированы (`E2E_DNS_ZONE=ru-central1-a`, `E2E_DNS_REPEATS=2`), во всех четырёх ячейках остановлен один и тот же узел `rc1a-redis-ekaq` с репликой CoreDNS. TTL кэша NodeLocal в ячейках с ним — 30 с, denial — 5 с; прирост `coredns_cache_misses_total` за окно — 8 и 0, `coredns_cache_hits_total` отсутствует. У ячеек с NodeLocal поды `k8s-app=node-local-dns` стояли в `kube-system` до и во время замера, до ячейки NodeLocal был выключен.

**В этих ячейках NodeLocal DNSCache не участвует в DNS-трафике подов.** Поды с `ClusterFirst` ходят на сервис `kube-dns` (`10.96.0.2`), а Cilium с `kube-proxy-replacement: strict` DNAT-ит его BPF-картой сразу в поды CoreDNS, минуя iptables-правила node-cache и адрес `169.254.20.10`. Проверено на этом же стенде при установленном NodeLocal: из пода `redis-cloudpirates-0` на узле `rc1d-redis-eniw` выполнены четыре `getent hosts` (два уникальных NXDOMAIN и два `kubernetes.default.svc.cluster.local`); счётчики `coredns_cache_requests_total` пода NodeLocal не изменились (1/1/10/10 по зонам), а у CoreDNS выросли с 4632 до 4919. Поэтому ячейки «с NodeLocal» в этом замере фактически мерят тот же путь через CoreDNS, что и «без него»; `resolv.conf` пробных подов — `nameserver 10.96.0.2`. В новом замере #243 подам принудительно задан `dnsConfig` с `169.254.20.10`, и перехват подтверждён (раздел выше); выводы #187 остаются в силе для обычного `ClusterFirst`.

**Повторы `zone` (issue #187).** Десять повторов каждой конфигурации (`E2E_DNS_REPEATS=10`, `E2E_DNS_ZONE=ru-central1-a`, только `redis-cloudpirates` и только ячейки `zone`, 20 артефактов `dns-zone-plain-r*.json` / `dns-zone-nodelocal-r*.json` в `20261224-issue187-zone-all`) дали разброс в обеих конфигурациях. Зона зафиксирована `ru-central1-a`; узел с репликой CoreDNS выбирался детерминированно, за 20 ячеек это `rc1a-redis-iced` и `rc1a-redis-yvan` (по 10 ячеек, в каждом режиме по 5 на узел).

| NodeLocal | Повтор | Узел | DNS-окно, с | Последний отказ, с | Успехов до удаления endpoint | Endpoint удалён, с | CoreDNS ready, с | Кворум min | valid |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| выкл | 1 | `rc1a-redis-iced` | 297,3 | 300,5 | 6 | 308,5 | 341,3 | 3 | да |
| выкл | 2 | `rc1a-redis-iced` | 286,1 | 289,8 | 7 | 306,6 | 339,5 | 3 | да |
| выкл | 3 | `rc1a-redis-yvan` | 42,9 | 301,7 | 22 | 307,2 | 341,7 | 1 | да |
| выкл | 4 | `rc1a-redis-yvan` | 11,0 | 298,5 | 21 | 308,6 | 341,6 | 1 | да |
| выкл | 5 | `rc1a-redis-iced` | 10,2 | 298,2 | 25 | 308,1 | 340,2 | 1 | да |
| выкл | 6 | `rc1a-redis-yvan` | 296,3 | 295,6 | 4 | 305,2 | 339,9 | 3 | да |
| выкл | 7 | `rc1a-redis-yvan` | 139,6 | 150,8 | 8 | 154,8 | — | 2 | да |
| выкл | 8 | `rc1a-redis-iced` | 10,9 | 1312,9 | 9 | 309,3 | 342,8 | 1 | да |
| выкл | 9 | `rc1a-redis-iced` | 10,2 | 247,6 | 15 | 260,5 | — | 1 | да |
| выкл | 10 | `rc1a-redis-yvan` | 10,9 | 295,2 | 19 | 311,2 | 344,3 | 1 | да |
| вкл | 1 | `rc1a-redis-iced` | 232,2 | 627,5 | 10 | 255,5 | — | 2 | да |
| вкл | 2 | `rc1a-redis-iced` | 11,1 | 182,0 | 16 | 192,8 | — | 1 | да |
| вкл | 3 | `rc1a-redis-yvan` | 21,9 | 145,4 | 19 | 163,7 | — | 1 | да |
| вкл | 4 | `rc1a-redis-yvan` | 21,8 | 74,6 | 23 | 169,3 | — | 1 | да |
| вкл | 5 | `rc1a-redis-iced` | 48,3 | 295,6 | 21 | 309,6 | 343,3 | 1 | да |
| вкл | 6 | `rc1a-redis-yvan` | 5,2 | 151,5 | 6 | 156,5 | — | 2 | да |
| вкл | 7 | `rc1a-redis-iced` | 11,5 | 296,8 | 20 | 305,5 | 340,1 | 1 | да |
| вкл | 8 | `rc1a-redis-yvan` | 11,8 | 295,5 | 17 | 308,3 | 342,9 | 1 | да |
| вкл | 9 | `rc1a-redis-iced` | 74,4 | 245,9 | 16 | 274,3 | — | 1 | да |
| вкл | 10 | `rc1a-redis-yvan` | 12,2 | 525,7 | 20 | 179,2 | — | 1 | да |

Все 20 ячеек действительны; `recovered=true` в 19, у `plain r8` — `recovered=false`: после отказа проба из пода `redis-cloudpirates-1` ещё долго получала `getent` с кодом 2 на имя мастера `redis-cloudpirates-2`, который стоял на остановленном узле, тогда как второй пробный под отвечал успешно. Прочерк в `CoreDNS ready` значит, что новая реплика CoreDNS не стала готова вне остановленного узла за 600 с, пока узел был выключен; в остальных 11 ячейках она была готова через 339,5–344,3 с. «Последний отказ» тоже не равен концу DNS-окна: в `nodelocal r1` одиночный таймаут `getent` случился на 627,5 с при удалённом на 255,5 с endpoint, в `nodelocal r10` два таймаута Sentinel — на 520,5 и 525,7 с при endpoint, удалённом на 179,2 с.

Распределения `dns_window_s` перекрываются: без NodeLocal min 10,2, p25 10,9, медиана 26,9, p75 249,5, max 297,3 с (коротких <60 с — 6/10, длинных ≥60 с — 4/10), с NodeLocal min 5,2, p25 11,6, медиана 17,0, p75 41,7, max 232,2 с (коротких 8/10, длинных 2/10). Отношение медиан — 1,6×, а не 7,6×; по всем 100 скрещенным парам plain/nodelocal медиана отношения 1,25, отношение ≥7,57 встречается в 27/100 пар, ≤1/7,57 — в 5/100. В парных повторах медиана отношения 1,10, ≥7,57 — в 3/10, nodelocal медленнее в 5/10. По узлам медианы меняются в противоположные стороны: на `rc1a-redis-iced` plain 10,9 против nodelocal 48,3 с, на `rc1a-redis-yvan` — 42,9 против 12,2 с. Разница 162,7 против 21,5 с (7,57×) попадает в наблюдаемый разброс, но не воспроизводится как систематический эффект NodeLocal.

Путь DNS по счётчикам и `resolv.conf` тот же, что и в замере выше: во всех 20 ячейках у пробных подов `nameserver 10.96.0.2`, CoreDNS до и после ячейки по 3 пода, прирост `coredns_cache_requests_total` — 4302–58399 без NodeLocal и 6006–24885 с ним (cache misses 274–1648 и 1793–5173). У NodeLocal прирост `node_local_requests` всего 25–31 запрос, `node_local_misses` (сумма cache и proxy misses) 50–62, hits 0 или метрики нет: это счётчики нового пода NodeLocal, поднявшегося на вернувшемся узле, старые поды NodeLocal запросов пробы не получили. В снимках Cilium `kube-dns` до отказа три backend-а, после — два.

**Уборка после возврата узла.** Серия остановок узла оставляет в API поды `ContainerStatusUnknown`: контроллеры пересоздают поды, а старые висят, пока kubelet остановленной ВМ не подтвердит удаление; в пике за 20 ячеек накопилось 1063 таких пода. На вернувшемся узле при этом остаются taint-и `node.cloudprovider.kubernetes.io/shutdown` и `node.kubernetes.io/unreachable`: без снятия на узел не садятся новые CoreDNS, NodeLocal DNSCache и поды вариантов. Сценарий теперь в начале каждой ячейки и сразу после возврата узла удаляет поды `ContainerStatusUnknown` во всех namespace (`kubectl delete pod --force --grace-period=0 --wait=false`) и снимает оставшиеся taint-и; счётчики до/после, список оставшихся подов и проверка `ok` пишутся в поле `cleanup` артефакта ячейки, а провал очистки валит ячейку после записи артефакта.

**Выводы.**

- На одном и том же узле и в одной зоне разброс первого успеха воспроизводится в обеих конфигурациях: повтор 1 — 280,4 с без NodeLocal и 287,5 с ним, повтор 2 — 20,9 с без NodeLocal и 19,8 с ним. В 20 повторах без NodeLocal окно 10,2–297,3 с (медиана 26,9 с), с NodeLocal 5,2–232,2 с (медиана 17,0 с), распределения перекрываются, а отношение 7,6× встречается лишь в 3/10 парных повторов. Время удаления мёртвого endpoint из `kube-dns` и готовности CoreDNS при этом остаётся в сотнях секунд. По сырым отсчётам короткое окно — не восстановление DNS: после него проба ещё долго падает, а устойчиво она восстанавливается после удаления мёртвого endpoint; длинное окно — когда первого успеха до удаления endpoint не случилось.
- В обычном `ClusterFirst` на этом стенде трафик подов идёт мимо NodeLocal, поэтому замеры #123 и #187 проверяли путь через CoreDNS, а не NodeLocal. В замере #243 с принудительным `dnsConfig` NodeLocal в тракте участвует, но окно полного отказа CoreDNS не сокращает (210,8 против 213,9 с), а единственный повтор `zone` (0,0 против 10,2 с) лежит в известном разбросе #168/#187 и не меняет время жизни мёртвого endpoint и готовность CoreDNS.
- При полном отказе CoreDNS окно ~215 с в обеих конфигурациях: проба восстанавливается после возврата реплик CoreDNS (`t_coredns_ready_s` 33,6–36,9 с от конца 180-секундной паузы), кворум просел до 2–3 из 3. Модель из `e2e/DESIGN.md` о падении окна до единиц секунд при 2+ репликах CoreDNS на стенде не подтвердилась.
