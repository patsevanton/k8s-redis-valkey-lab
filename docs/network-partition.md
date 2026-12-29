# Потеря сети между зонами

Краткое резюме — в [README.md](../README.md#потеря-сети-между-зонами).

Сценарий режет или замедляет трафик между одной зоной и остальными при живых узлах и дисках через `NetworkChaos`: `action: partition` (DROP в обе стороны) и `action: netem` (задержка и потери пакетов). По умолчанию сценарий `test_network_partition` отрезает зону с мастером у Sentinel или зону с большинством мастеров шардов у кластера, пишет из подов-проб в каждой зоне и снимает снимки `INFO replication`, Sentinel и `CLUSTER INFO`/`SHARDS`. Проверяются выборы мастера, кворум/слоты, запись из всех зон, split-brain, RPO. Не проверяются отказ узлов, диска и kubelet (правила только в network namespace подов варианта и проб) и недоступные DNS-endpoints CoreDNS.

Сценарий e2e `test_network_partition` проверяет другую сторону отказа, чем остановка ВМ узла: узлы, kubelet, API и диски `yc-network-ssd` живы, а трафик между одной зоной и остальными режется или замедляется только в network namespace подов варианта и подов-проб. Это разрушительный сценарий с маркером `destructive`: он запускается отдельно от ночного прогона, только с `E2E_ALLOW_DESTRUCTIVE=1` и установленным Chaos Mesh (раздел «Chaos Mesh», установка — в [chaos/README.md](../chaos/README.md)).

Для каждого варианта выполняются два режима:

- `network_partition` — `NetworkChaos` с `action: partition`: DROP в обе стороны между одной зоной и остальными на 60 с по умолчанию (`E2E_NETWORK_OUTAGE_S`, диапазон из issue [#152](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/152) — 60–120 с);
- `network_degradation` — `NetworkChaos` с `action: netem`: задержка 150 мс (`E2E_NETWORK_DELAY_MS`), джиттер 50 мс (`E2E_NETWORK_JITTER_MS`) и потери 10 % (`E2E_NETWORK_LOSS_PERCENT`) на то же окно.

Writer и пробы живут в отдельных подах-пробах с `redis-cli` в каждой зоне: запись через `kubectl port-forward` идёт мимо правил пода и разрыва не увидела бы. По умолчанию отрезается зона текущего мастера у Sentinel или зона с большинством мастеров шардов у кластера (`E2E_NETWORK_ZONE` задаёт зону явно). У Sentinel-вариантов подтверждение идёт через `WAIT 1`, а не `WAIT 2`: после отрезания одной зоны на живой стороне остаются мастер и одна реплика, и `WAIT 2` больше не подтвердится. В артефакт пишутся снимки `INFO replication`, `SENTINEL get-master-addr-by-name`/`ckquorum`, `CLUSTER INFO`/`CLUSTER NODES`/`CLUSTER SHARDS` и ответы проб из каждой зоны; отчёт считает смену мастера, split-brain, ошибки writer, потерю подтверждённых записей и время восстановления. Инварианты — `health_ok`, `write_resumed`, `replication_restored`, `no_split_brain`, `rpo_ok`, а также `quorum_restored` у Sentinel или `slots_ok` у кластера.

Ограничения: `NetworkChaos` не проверяет отказ самих узлов, kubelet и диска `yc-network-ssd` — это отдельные сценарии; CoreDNS в `kube-system` вне namespace-scoped Chaos Mesh стенда, поэтому мёртвые DNS-endpoints здесь не моделируются (это DNS-матрица); флаг `--copy` пропускается, потому что `targetNamespace` фиксирован на `redis-valkey-lab`; правила `tc` на Cilium в туннельном режиме VxLAN требуют отдельной проверки на живом стенде.

## Как прогнать на стенде

Автоматического запуска нет: это destructive-сценарий, а CI в репозитории не настроен. Порядок ручного прогона:

1. Поднять стенд и получить kubeconfig (раздел «Стенд»), проверить `kubectl get nodes -o wide`. Если в kubeconfig несколько контекстов, задать текущий или передать `--context` / `E2E_KUBE_CONTEXT`.
2. Установить Chaos Mesh по [chaos/README.md](../chaos/README.md) и убедиться, что `chaos-daemon` запущен на всех шести рабочих узлах.
3. Один раз поставить зависимости e2e:

   ```bash
   cd e2e
   python3 -m pip install -e ".[dev]"
   ```

4. Запустить сценарий. Вариант ставится сам; если в кластере уже стоят варианты прошлого прогона, это `helm upgrade --install`, а не чистая установка:

   ```bash
   E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition
   E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition \
     --variant redis-cloudpirates
   ```

   По умолчанию каждый вариант проходит оба режима: `partition` (60 с) и `degradation` (150 мс, джиттер 50 мс, потери 10 %). Окно и параметры переопределяются переменными `E2E_NETWORK_OUTAGE_S`, `E2E_NETWORK_DELAY_MS`, `E2E_NETWORK_JITTER_MS`, `E2E_NETWORK_LOSS_PERCENT`, зона — `E2E_NETWORK_ZONE`.

5. Забрать результат из `e2e/artifacts/<run-id>/`: `report.json`, `report.md` и манифесты `*-networkchaos.yaml`. `run-id` можно задать через `E2E_RUN_ID` или `--run-id`.

6. После прогона проверить, что CR экспериментов удалены (`kubectl -n redis-valkey-lab get podchaos,networkchaos,stresschaos,schedule`), и заполнить замеры в разделе ниже. Процедура уборки Chaos Mesh — в [chaos/README.md](../chaos/README.md).

## Текущий FQDN-профиль

**Прогон `20261228-final-network-partition` (git_sha `c0af813`).** У `redis-groundhog2k` включён `haMode.useDnsNames: true`; остальные Sentinel-варианты также анонсируют адреса по FQDN. Все восемь прогонов (четыре варианта × `partition` и `degradation`) прошли инварианты, `writes_lost: 0`. Артефакты — `e2e/artifacts/20261228-final-network-partition/`.

`network_partition` (DROP между одной зоной и остальными, 60 с; отрезана зона текущего мастера у Sentinel или зона с большинством мастеров шардов у оператора — `ru-central1-d` у `redis-cloudpirates`, `ru-central1-a` у `redis-groundhog2k`, `valkey-official` и `valkey-operator`):

| Вариант | Подтверждено записей | Скорость, з/с | Ошибки writer | Split-brain в окне | Смена мастера, с | Репликация, с | Health, с | Запись после снятия, с |
| --- | ---: | ---: | --- | --- | ---: | ---: | ---: | ---: |
| `redis-cloudpirates` | 1413 | 8,55 | `WAIT=48; timeout=8` | да: мастер в отрезанной зоне и новый в живой, `masters_max: 2`, кворум min 1 | 1,1 | 14,5 | 11,3 | 0,2 |
| `redis-groundhog2k` | 1403 | 8,64 | `WAIT=52; timeout=8` | да: то же, `masters_max: 2`, кворум min 1 | 1,1 | 13,6 | 10,4 | 0,2 |
| `valkey-official` | 1420 | 8,63 | `WAIT=53; timeout=8` | да: то же, `masters_max: 2`, кворум min 1 | 1,1 | 14,4 | 11,1 | 0,3 |
| `valkey-operator` | 942 | 5,58 | `CLUSTERDOWN=646; WAIT=18` | нет; `cluster_state:fail`, `slots_fail_max: 5461`, затем `cluster_state:ok` и 16384 слота | — | 16,7 | 13,4 | 6,2 |

В `network_partition` Sentinel-варианты теряют мастера в отрезанной зоне: `masters_max: 2` — старый мастер остаётся в изоляции (клиенты туда не попадают), в живых зонах Sentinel выбирают нового; кворум в окне опускается до 1 из 3, но после снятия снова 3 из 3. У `valkey-operator` при изоляции зоны с большинством мастеров шардов кластер переходит в `cluster_state:fail` и часть слотов не обслуживается (`slots_fail_max: 5461`), первая подтверждённая запись в окне — через 67,3 с; после снятия `slots_fail: 0`, `cluster_state:ok`. Ошибки `WAIT`/`timeout` у Sentinel-вариантов — это `WAIT 1` в момент выбора мастера и таймауты `redis-cli` в отрезанной зоне; `CLUSTERDOWN` у оператора — ожидаемый отказ слотов.

`network_degradation` (150 мс задержки, 50 мс джиттера, 10 % потерь, 60 с): мастер не менялся ни у Sentinel, ни у оператора, split-brain не наблюдался, у оператора `cluster_fail_seen: false` и `slots_fail_max: 0`. Ошибки writer — в основном таймауты `redis-cli` на замедленном канале.

| Вариант | Подтверждено | Скорость, з/с | Ошибки writer | Во время окна: первая запись, с | Lost | Репликация, с | Health, с | Запись после снятия, с |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `redis-cloudpirates` | 991 | 6,14 | `MISMATCH=1; WAIT=3; timeout=37` | 0,1 | 0 | 1,1 | 11,2 | 0,1 |
| `redis-groundhog2k` | 957 | 6,21 | `WAIT=4; timeout=29` | 0,2 | 0 | 1,1 | 10,5 | 0,2 |
| `valkey-official` | 957 | 6,09 | `WAIT=5; timeout=34` | 1,1 | 0 | 1,1 | 11,2 | 0,1 |
| `valkey-operator` | 1039 | 6,33 | `WAIT=11` | 0,6 | 0 | 1,1 | 13,3 | 0,2 |

## Исторический IP-профиль

**Исторические результаты.** Таблицы и прогоны `20261222-adf-network2`, `20261222-adf-network2-vo`, `20261222-adf-network2-gh` и порог деградации #232 (`20261226-issue232-*`) сняты в прежнем IP-профиле `redis-groundhog2k` (анонс по IP); для этого варианта они исторические. `20261222-adf-network2` — три Sentinel-варианта, `20261222-adf-network2-vo` — `valkey-operator` после исправления разбора `redis-cli -c` (фильтр строк `-> Redirected to slot ...`, регрессионный тест в `e2e/tests/test_partition.py`), `20261222-adf-network2-gh` — `redis-groundhog2k` после `SENTINEL RESET redisha` на всех трёх подах: устаревшие записи Sentinel от прошлой смены IP ([#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77)) в первом прогоне не дали живым зонам выбрать мастера, и вышло ложное «отсутствие failover». После сброса результат ниже.

В историческом прогоне в обоих режимах отрезана зона текущего мастера у Sentinel-вариантов (у `redis-cloudpirates`, `redis-groundhog2k` и `valkey-operator` это `ru-central1-a`, у `valkey-official` — `ru-central1-d`) или зона с большинством мастеров шардов у кластера. Окно — 60 с; `t` после снятия считается от удаления `NetworkChaos`. Все восемь прогонов (четыре варианта × два режима) прошли инварианты: подтверждённых записей не потеряно ни одной (`writes_lost: 0`), после снятия восстанавливаются репликация, здоровье, кворум у Sentinel и слоты у оператора.

| Вариант | Подтверждено записей | Скорость, з/с | Ошибки writer | Split-brain в окне | Смена мастера, с | Репликация, с | Health, с | Запись после снятия, с |
| --- | ---: | ---: | --- | --- | ---: | ---: | ---: | ---: |
| `redis-cloudpirates` | 1416 | 8,6 | `WAIT=52; timeout=6` | да: мастер в отрезанной зоне и новый в живой, `masters_max: 2`, кворум min 1 | 1,1 | 14,2 | 11,1 | 0,3 |
| `redis-groundhog2k` (IP-профиль) | 1384 | 8,5 | `WAIT=52; timeout=8` | да: то же, `masters_max: 2`, кворум min 1 | 12,3 | 13,8 | 10,6 | 1,2 |
| `valkey-official` | 1384 | 8,4 | `WAIT=54; timeout=8` | да: то же, `masters_max: 2`, кворум min 1 | 1,1 | 14,2 | 11,0 | 0,2 |
| `valkey-operator` | 878 | 5,3 | `CLUSTERDOWN=643; WAIT=15` | нет; `cluster_state:fail`, слотов без мастера до 5462, затем `cluster_state:ok` и 16384 слота | — | 1,1 | 13,2 | 5,0 |

В историческом `network_partition` Sentinel-варианты теряют мастера в отрезанной зоне: `masters_max: 2` — старый мастер остаётся в изоляции (клиенты туда не попадают), в живых зонах Sentinel выбирают нового; кворум в окне опускается до 1 из 3, но после снятия снова 3 из 3. У `valkey-operator` при изоляции зоны с большинством мастеров шардов кластер переходит в `cluster_state:fail` и часть слотов не обслуживается (`slots_fail_max: 5462`), запись в окне подтверждается только после восстановления; после снятия `slots_fail: 0`, `cluster_state:ok`. Ошибки `WAIT`/`timeout` у Sentinel-вариантов — это `WAIT 1` в момент выбора мастера и таймауты `redis-cli` в отрезанной зоне; `CLUSTERDOWN` у оператора — ожидаемый отказ слотов.

Исторический `network_degradation` (150 мс задержки, 50 мс джиттера, 10 % потерь, 60 с): мастер не менялся, `masters_max: 1`, split-brain не наблюдался, у оператора `cluster_fail_seen: false` и `slots_fail_max: 0`. Ошибки writer — в основном таймауты `redis-cli` на замедленном канале.

| Вариант | Подтверждено | Скорость, з/с | Ошибки writer | Во время окна: первая запись, с | Lost | Репликация, с | Health, с | Запись после снятия, с |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| `redis-cloudpirates` | 954 | 6,1 | `WAIT=4; timeout=34` | 0,2 | 0 | 1,1 | 11,0 | 0,2 |
| `redis-groundhog2k` (IP-профиль) | 1142 | 6,2 | `WAIT=1; timeout=42` | 0,3 | 0 | 1,1 | 10,7 | 0,2 |
| `valkey-official` | 920 | 5,8 | `WAIT=5; timeout=46` | 0,5 | 0 | 1,1 | 11,1 | 0,2 |
| `valkey-operator` | 1041 | 6,2 | `WAIT=17` | 0,4 | 0 | 1,1 | 13,5 | 0,1 |

В первом прогоне `20261222-adf-network2` у `valkey-operator` writer ошибочно падал на всех записях: `redis-cli -c` печатал перед `OK` строку `-> Redirected to slot [...] located at ...`, и разбор ответа `SET/WAIT/GET` сдвигался. Это исправлено фильтром строки редиректа и тестом; прогон `20261222-adf-network2-vo` прошёл оба режима.

### Порог деградации: когда Sentinel меняет мастера (issue #232)

Замер ниже снят в прежнем IP-профиле `redis-groundhog2k`; в текущем FQDN-профиле порог для него отдельно не перемерялся. Прежний `network_degradation` (150 мс, джиттер 50 мс, потери 10 %, 60 с) не менял мастера ни у одного Sentinel-варианта. Отдельный прогон с тем же окном 60 с и задержкой 150 мс + джиттер 50 мс, но потерями 50 % (для `valkey-official` дополнительно 80 %) проверил, что Sentinel вообще переключает мастера, когда канал хуже порога. У всех трёх Sentinel-вариантов `down-after-milliseconds 5000`, `quorum 2`, в норме `ckquorum` — `OK 3 usable Sentinels`. Отрезана была зона с текущим мастером: `ru-central1-d` у `redis-cloudpirates` и `redis-groundhog2k`, `ru-central1-f` у `valkey-official`.

| Вариант | Потери, % | Смена мастера, с | `masters_max` | Кворум min | Подтверждено | Ошибки writer | Lost | Репликация, с | Health, с |
| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |
| `redis-cloudpirates` | 50 | 12,4 | 2 | 2 | 1526 | `WAIT=15; timeout=52` | 0 | 1,5 | 11,8 |
| `redis-groundhog2k` (IP-профиль) | 50 | 12,5 | 2 | 1 | 1668 | `WAIT=9; timeout=48` | 0 | 14,2 | 11,0 |
| `valkey-official` | 50 | — (не переключился) | 1 | 1 | 840 | `WAIT=79; timeout=90` | 0 | 1,1 | 11,6 |
| `valkey-official` | 80 | 12,3 | 2 | 1 | 1637 | `WAIT=49; timeout=27` | 0 | 14,1 | 10,9 |

При 50 % потерь `redis-cloudpirates` и `redis-groundhog2k` переключили мастера за 12,4–12,5 с, `valkey-official` устоял: мастер остался одним, кворум в окне опускался до 1, запись подтверждалась с перебоями. При 80 % потерь `valkey-official` переключился за 12,3 с. Время смены мастера при деградации (12,3–12,5 с) близко к верхней границе полного DROP (1,1–12,3 с): порог задаёт `down-after-milliseconds 5000` плюс время выбора и повышения реплики, а не тип правила. Во всех прогонах `writes_lost: 0`, после снятия правил репликация и здоровье восстановились, `masters_max: 2` в окне — старый мастер остался в изолированной зоне, как и при `partition`.

Артефакты прогонов: `20261226-issue232-loss50-cp`, `20261226-issue232-loss50-gh`, `20261226-issue232-loss50-vo`, `20261226-issue232-loss80-vo`.

Повторяемость порога вероятностная: при 50 % потерь пакетов часть запросов Sentinel проходит, поэтому `valkey-official` мог не набрать достаточно подряд идущих пропусков для `sdown`; при 80 % потерь переключились все три варианта. Для гарантированной смены мастера в замере нужны потери, при которых канал заведомо хуже `down-after-milliseconds`, а не только задержка.
