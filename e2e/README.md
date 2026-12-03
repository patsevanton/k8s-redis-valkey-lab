# e2e: как запускать

Набор проверок для четырёх вариантов, описанных в `e2e/DESIGN.md`. Делится на
два режима:

| Режим | Что делает | Нужен стенд |
|---|---|---|
| `pr` (по умолчанию) | `helm template` всех четырёх чартов, `kubeconform -strict`, CRD-схемы, `yamllint`, юнит-тесты парсеров, `rpo.py`, `report.py`, writer-клиента | нет |
| `cluster` | установка вариантов, отказ мастера под нагрузкой, RPO | да |

## pr-режим

Нужны `helm` 3.8+, `kubeconform` 0.7+, `yamllint`, Python 3.11+ и сеть до
репозиториев чартов и каталога CRD-схем `datreeio/CRDs-catalog`.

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

- четыре чарта рендерятся с values-файлами из `helm/`, результат проходит
  `kubeconform -strict` по схемам Kubernetes 1.35 (CRD пропускаются: схем для
  них нет в `kubernetes-json-schema`, их наличие проверяется отдельно);
- CR `operators/valkey/valkey-cluster.yaml` валидируется по CRD-схемам из
  `CRDs-catalog`;
- `yamllint` по `helm/` и `operators/`;
- политика стенда: SSD-класс, AOF (`appendonly yes` + `everysec`) и
  `redis_exporter` включены по умолчанию, PDB `maxUnavailable: 1`, жёсткое
  разложение по зонам (`DoNotSchedule` / `Required` / `pinning`), закреплённые
  образы;
- раскладка перед замером: поды Sentinel-схемы и мастера кластера стоят в
  разных зонах, иначе сценарий падает до записи, а не меряет лотерею;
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

Тесты с маркером `render` требуют сеть: чарты и CRD-схемы скачиваются при
каждом прогоне.

## cluster-режим

Нужен kubeconfig на стенд из корневого `README.md` и установленные утилиты
`kubectl`, `helm`, Python-пакет `redis` (он в зависимостях проекта).

```bash
cd e2e
pytest -m cluster                       # все четыре варианта
pytest -m cluster --variant redis-cloudpirates
pytest -m cluster -n 5                  # сценарии локальны для варианта
```

Сценарии ставят вариант сами (`helm upgrade --install` или CR оператора), затем
пишут в `artifacts/<run-id>/report.json` и `report.md`. Каталог в `.gitignore`.

Параметры окружения:

| Переменная | По умолчанию | Что задаёт |
|---|---|---|
| `E2E_WRITER_THREADS` | `4` | потоков writer-клиента на вариант |
| `E2E_PAYLOAD_BYTES` | `20000` | размер значения |
| `E2E_STABILIZE_S` | `30` | сколько писать до отказа |
| `E2E_RTO_TIMEOUT_S` | `180` | предел ожидания нового мастера и записи |
| `E2E_RECOVERY_TIMEOUT_S` | `300` | предел восстановления здоровья варианта |
| `E2E_RPO_WINDOW_S` | `1` | окно RPO; предел в записях = скорость × окно |

Флаги pytest: `--variant NAME` (можно несколько), `--context`, `--namespace`,
`--run-id`, `--artifacts-dir`.

## Что уже есть и чего нет

Реализовано: каркас `lab/`, четыре адаптера, `test_install`,
`test_failover` + RPO, pr-режим.

Пока нет (по вехам из `e2e/DESIGN.md`):

- `test_drain`, `test_pod_return`;
- `lab/stand.py` и `test_node_failure` / `test_zone_failure`;
- `lab/dns.py` и `test_dns_matrix`;
- ночной прогон и сравнение с прошлым запуском.

Все четыре адаптера проверены живьём на стенде: установка,
подъём кластера и отказ мастера проходят. У `valkey-operator` селектор подов —
`valkey.io/cluster`, потому что `app.kubernetes.io/instance` оператор ставит
на каждый узел (`valkey-cluster-0-0`), а не на кластер целиком.
