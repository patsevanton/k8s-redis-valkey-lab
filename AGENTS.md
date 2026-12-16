# AGENTS.md

## Стенд

- Мастер Kubernetes 1.35 зональный в `ru-central1-d`.
- Шесть прерываемых (preemptible) узлов 2 vCPU / 8 ГиБ: по два в `ru-central1-a`,
  `ru-central1-d` и `ru-central1-e`.
- Второй вариант стенда — три узла 4 vCPU / 16 ГиБ, по одному в зоне; прогоны
  из README сняты на нём. При трёх узлах каждый получает по поду каждого
  варианта, и 16 ГиБ — минимум; при шести подов на узел вдвое меньше и 8 ГиБ
  хватает (`terraform/variables.tf`).
- У узлов нет публичных IP.
- Сеть `10.10.0.0/16` с NAT-шлюзом для исходящего трафика.
- CNI — Cilium в туннельном режиме VxLAN.
- Снаружи доступны только API мастера и балансировщик Traefik (через него —
  Grafana).

## Хранилище

- StorageClass по умолчанию в кластере — `yc-network-hdd`; стенд задаёт
  `yc-network-ssd` явно.
- Блок размещения HDD — 256 ГиБ и около 300 IOPS на блок, SSD — 32 ГиБ и
  1000 IOPS на блок: HDD даёт втрое меньше операций и большую задержку. Redis и
  Valkey с `appendfsync everysec` и перезаписью AOF упираются в задержку
  записи, поэтому на HDD диск стал бы узким местом замеров.
- 40 ГиБ — это два блока network-ssd. Один блок (до 32 ГиБ) даёт 15 МБ/с на
  запись, два — 30,9 МБ/с (`dd oflag=direct`); на 10 ГиБ AOF не успевал за
  записью.

## Отказ зоны

- Отказ зоны в стенде — это остановка узла, а не сетевой partition.
- Отказ зоны проверяется на `ru-central1-a` и `ru-central1-e`.
- Отказ `ru-central1-d` (зоны control plane) стенд не покрывает.
- Зона `ru-central1-f` недоступна, пока не появится квота (issue #17).
- Terraform допускает только рабочие зоны `ru-central1-a`, `ru-central1-d` и
  `ru-central1-e`.
- Метод `nlb-disable` (`yc load-balancer nlb disable-zones`) для стенда почти
  бесполезен и удалён: он выключает зону только на балансировщике, узлы и
  поды остаются живы, а Redis, Sentinel, кворум и слоты не проверяются.

## Варианты

- Имена подов и контейнеров: `redis-groundhog2k-0` (`redis-server`,
  `redis-sentinel`), `redis-cloudpirates-0` (`redis`, `sentinel`),
  `valkey-official-0` (`valkey`).
- У valkey-operator каждый узел получает свой StatefulSet
  `valkey-<имя>-<шард>-<номер>`, поэтому имя пода смотрите в
  `status.podName`; контейнер называется `server`.
- В окружение подов valkey-operator оператор кладёт `VALKEYCLI_AUTH` и
  `PRIMARY_AUTH`. Из-за этого каждый вызов `valkey-cli` печатает
  `AUTH failed: ERR AUTH <password> called without any password
  configured`, хотя команда выполняется и ответ приходит. Это шум, а не
  отказ.
- У [groundhog2k](https://github.com/groundhog2k/helm-charts/tree/master/charts/redis)
  мастер-группа Sentinel называется `redisha`, у
  [CloudPirates](https://github.com/CloudPirates-io/helm-charts/tree/main/charts/redis)
  и [официального чарта Valkey](https://github.com/valkey-io/valkey-helm/tree/main/valkey) —
  `mymaster`. Это важно для клиентского дискавери.

## Правило

Факты о размещении стенда, хранилище и ограничениях зон живут только в этом
файле. Не дублировать их в README.
