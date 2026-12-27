# Отказ мастера и потеря данных

## Отказ мастера

Удаление пода текущего мастера (в e2e это `test_failover`) и замер времени до появления нового:

```bash
# Sentinel: узнать, кто сейчас мастер
kubectl exec -n redis-valkey-lab redis-cloudpirates-0 -c sentinel -- \
   redis-cli -p 26379 SENTINEL get-master-addr-by-name mymaster
# Кластер: узнать лидера шарда 0
kubectl exec -n redis-valkey-lab \
   "$(kubectl get valkeynode -n redis-valkey-lab -o jsonpath='{.items[0].status.podName}')" \
   -- valkey-cli CLUSTER NODES | grep master
kubectl delete pod -n redis-valkey-lab <под-мастера> --wait=false
kubectl get pods -n redis-valkey-lab -w
```

Для Sentinel — снова опросить `SENTINEL get-master-addr-by-name`, для кластера — `CLUSTER SHARDS`/`CLUSTER INFO`.

Проверяются выборы мастера Sentinel или кластером, переподключение клиента и RPO; потеря узла и диска не проверяется.

Подтверждение записи в e2e идёт через `WAIT N`, где N — число реплик варианта (2 у Sentinel-схем, 1 у кластерной схемы). Поэтому `t_first_write` в таблице — это время до первой записи, которую подтвердили все реплики через `WAIT N`, а не до первого `SET`, принятого новым мастером. У Sentinel-схем при удалении пода мастера одна реплика остаётся, а вторая — пересозданный под; `WAIT 2` фактически ждёт его возврата и ресинхронизации, поэтому `t_first_write` у них 11,6–16,0 с. У `valkey-operator` `WAIT 1` ждёт единственную реплику шарда, и `t_first_write` — 8,8 с. Сумма `t_master_changed_s` + `t_first_write_s` — 15,6–19,0 с у всех четырёх вариантов. Оно больше ручных замеров, где запись подтверждалась одним клиентом: writer ждёт, пока запись примет каждая реплика.

| Вариант              | Новый мастер | Первая запись, подтверждённая репликами | Сумма, с |
| -------------------- | ------------ | ---------------------------- | -------: |
| `redis-cloudpirates` | 3,4 с        | 12,8 с                       | 16,2     |
| `redis-groundhog2k`  | 4,0 с        | 11,6 с                       | 15,6     |
| `valkey-official`    | 3,0 с        | 16,0 с                       | 19,0     |
| `valkey-operator`    | 8,1 с        | 8,8 с                        | 16,9     |

## Потеря данных

До отказа непрерывно писать ключи с монотонным счётчиком, после — проверить максимальный ключ. При `appendfsync everysec` допустима потеря примерно до секунды записей; сравните Redis и Valkey на одинаковой нагрузке.

Подтверждённых записей не теряет ни один вариант:

| Вариант              | Потеря подтверждённых |
| -------------------- | --------------------- |
| `redis-cloudpirates` | 0                     |
| `redis-groundhog2k`  | 0                     |
| `valkey-official`    | 0                     |
| `valkey-operator`    | 0                     |
