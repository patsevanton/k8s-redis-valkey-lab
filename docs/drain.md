# Плановое обслуживание: drain узла

Краткое резюме — в [README.md](../README.md#плановое-обслуживание-drain-узла).

`kubectl drain` узла (в e2e — `test_drain` с `E2E_ALLOW_DESTRUCTIVE=1`): проверьте PDB, время переезда и потерю данных, а также кворум и слоты на время обслуживания и возврат после `uncordon`; длительный отказ зоны не проверяется. У данных и Sentinel PDB с `maxUnavailable: 1`: в чартах [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis) и [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis) он включается в values (по умолчанию его там нет; в CloudPirates до 0.40.0 заданный `pdb.maxUnavailable` не обнулял `pdb.minAvailable`, PDB рендерился с обоими полями и `helm install` падал — [#1922](https://github.com/CloudPirates-io/helm-charts/issues/1922), закрыт 2026-11-16, исправлено в 0.40.0, стенд ставит 0.42.11), [официальный чарт Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) тоже требует явного включения, а [valkey-operator](https://github.com/valkey-io/valkey-operator) создаёт PDB данных сам в режиме `Cluster` с `maxUnavailable: 1`. Отдельный PDB самого контроллера `valkey-operator` из `helm/valkey-operator/values.yaml` использует `minAvailable: 1`, чтобы при drain оставалась хотя бы одна реплика оператора. Со строгим spread по зонам вытесненному поду на трёх узлах (по одному в зоне) некуда встать, пока узел в `cordon`, поэтому drain упирается в бюджет и заканчивается таймаутом — в e2e это метрика `drain_completed`, а не провал сценария. На шести узлах в зоне есть второй узел, и под переезжает туда, не нарушая pinning.

## Текущий FQDN-профиль

**Прогон `20261228-final-drain` (git_sha `c0af813`).** У `redis-groundhog2k` включён `haMode.useDnsNames: true`; остальные Sentinel-варианты также анонсируют адреса по FQDN. Все четыре варианта прошли с инвариантами `healthy_after_drain=true` на всех шести узлах и `restored=true`; максимальное время восстановления после `uncordon` — 6,0 с у `redis-cloudpirates`, 6,4 с у `redis-groundhog2k`, 9,9 с у `valkey-official` и 9,9 с у `valkey-operator`.

| Вариант | `healthy_after_drain` | `restored` | `t_restore_max_s` |
| --- | --- | --- | ---: |
| `redis-cloudpirates` | да | да | 6,0 |
| `redis-groundhog2k` | да | да | 6,4 |
| `valkey-official` | да | да | 9,9 |
| `valkey-operator` | да | да | 9,9 |

Сценарий `test_drain` выполняет по каждому узлу `kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` без `--dry-run`, а в `finally` возвращает узел через `kubectl uncordon`. Пять из шести drain завершились без таймаута за 8,9–73,8 с; на `rc1d-redis-epuf` `kubectl drain` упёрся в таймаут 120 с (`drain_completed: false`, 124,3 с) на подах vmselect и `valkey-valkey-cluster-0-1-0`, но после `uncordon` все варианты здоровы и восстановлены. У `redis-groundhog2k` в FQDN-режиме после drain здоровье сохранялось на всех шести узлах, а устаревшие записи Sentinel не накапливаются ([docs/groundhog2k-fqdn.md](groundhog2k-fqdn.md)).

| Узел              | Зона            | Подов до drain | Вытеснено | `drain_completed` | Время drain, с |
| ----------------- | --------------- | -------------- | --------- | ----------------- | ---------------: |
| `rc1a-redis-itew` | `ru-central1-a` | 16             | 9         | да                | 8,9            |
| `rc1a-redis-uquj` | `ru-central1-a` | 20             | 13        | да                | 54,1           |
| `rc1d-redis-anek` | `ru-central1-d` | 15             | 8         | да                | 17,7           |
| `rc1d-redis-epuf` | `ru-central1-d` | 19             | 11        | нет               | 124,3          |
| `rc1f-redis-avev` | `ru-central1-f` | 16             | 9         | да                | 18,8           |
| `rc1f-redis-oguf` | `ru-central1-f` | 20             | 13        | да                | 73,8           |

Восстановление после `uncordon` по каждому узлу, секунды (`t_restore_s`):

| Вариант              | `rc1a-redis-itew` | `rc1a-redis-uquj` | `rc1d-redis-anek` | `rc1d-redis-epuf` | `rc1f-redis-avev` | `rc1f-redis-oguf` |
| -------------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- |
| `redis-cloudpirates` | 5,6               | 5,8               | 6,0               | 5,9               | 5,7               | 5,8               |
| `redis-groundhog2k`  | 5,2               | 5,1               | 6,4               | 5,4               | 5,2               | 5,2               |
| `valkey-official`    | 5,7               | 5,8               | 9,9               | 5,7               | 5,7               | 5,6               |
| `valkey-operator`    | 9,9               | 9,8               | 9,9               | 9,8               | 9,7               | 9,7               |

Остальные инварианты выполняются: узлы после `uncordon` `Ready` и не `cordoned`, поды вариантов вернулись, вытеснение не превысило бюджет PDB. Артефакт прогона хранит по каждому узлу список подов до drain, вытесненные поды, время, здоровье до и после и хвост вывода `kubectl drain`.

## Исторический IP-профиль

**Исторический замер в IP-профиле.** Таблицы и абзац ниже сняты, когда `redis-groundhog2k` анонсировал адреса по IP (до включения `haMode.useDnsNames: true` в values); для этого варианта они исторические. Остальные три варианта в том прогоне уже работали по FQDN. Сценарий `test_drain` выполняет по каждому узлу `kubectl drain --ignore-daemonsets --delete-emptydir-data --timeout=120s` без `--dry-run`, а в `finally` возвращает узел через `kubectl uncordon`. У пода с зональным PVC есть второй узел своей зоны, и под переезжает туда, не нарушая pinning: все шесть drain завершились без таймаута. На втором узле зоны к моменту его drain уже стоят поды с первого узла, поэтому число подов и время drain у него больше.

| Узел              | Зона            | Подов до drain | Вытеснено | `drain_completed` | Время drain, с |
| ----------------- | --------------- | -------------- | --------- | ----------------- | ---------------: |
| `rc1a-redis-itin` | `ru-central1-a` | 14             | 9         | да                | 8,8            |
| `rc1a-redis-ohes` | `ru-central1-a` | 15             | 10        | да                | 44,8           |
| `rc1d-redis-ijar` | `ru-central1-d` | 17             | 12        | да                | 17,7           |
| `rc1d-redis-osor` | `ru-central1-d` | 16             | 11        | да                | 63,5           |
| `rc1f-redis-atap` | `ru-central1-f` | 14             | 9         | да                | 22,5           |
| `rc1f-redis-yxyp` | `ru-central1-f` | 19             | 14        | да                | 58,7           |

Восстановление после `uncordon` — по каждому варианту отдельно, секунды:

| Вариант              | `rc1a-redis-itin` | `rc1a-redis-ohes` | `rc1d-redis-ijar` | `rc1d-redis-osor` | `rc1f-redis-atap` | `rc1f-redis-yxyp` | Здоровье, пока узел в `cordon` |
| -------------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- | ----------------- | ------------------------------ |
| `redis-cloudpirates` | 6,3               | 5,5               | 5,9               | 5,6               | 5,8               | 5,7               | да на всех шести               |
| `redis-groundhog2k` (IP-профиль) | 5,7     | 5,1               | 5,1               | —                 | 5,1               | 5,1               | нет на `rc1d-redis-osor`       |
| `valkey-official`    | 6,0               | 5,7               | 5,5               | 5,5               | 5,6               | 5,7               | да на всех шести               |
| `valkey-operator`    | 11,0              | 9,9               | 9,8               | 9,7               | 9,7               | 9,6               | да на всех шести               |

В историческом IP-профиле `redis-groundhog2k` на `rc1d-redis-osor` не прошёл инвариант `healthy_after_drain` и не восстановился (`restored: false`, ожидание 300 с): после шести drain поды пересоздавались с новыми IP, и устаревшие записи Sentinel подняли порог кворума — это воспроизведение [#77](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/77) на стенде. После прогона все три пода `Running`, но `SENTINEL master redisha` у `redis-groundhog2k-2` показывал `num-other-sentinels: 6` (ожидается 2) и `num-slaves: 6` (ожидается 2), `SENTINEL sentinels redisha` хранил четыре мёртвых адреса, а `SENTINEL ckquorum redisha` вернул `NOQUORUM 3 usable Sentinels`. У `redis-groundhog2k-1` — `num-other-sentinels: 4` и `num-slaves: 4`, у `redis-groundhog2k-0` — 2 и 2. `SENTINEL RESET redisha` на всех трёх подах вернул кворум: на каждом `num-other-sentinels: 2`, `num-slaves: 2`, `OK 3 usable Sentinels. Quorum and failover authorization can be reached`.
