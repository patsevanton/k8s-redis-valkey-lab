# AGENTS.md

## Стенд

- Мастер Kubernetes 1.35 региональный: по хосту в каждой из трёх рабочих зон.
- Шесть узлов 2 vCPU / 8 ГиБ: по два в `ru-central1-a`,
  `ru-central1-d` и `ru-central1-f`.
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
- Отказ зоны проверяется на `ru-central1-a` и `ru-central1-f`.
- Отказ зоны с одним из хостов регионального мастера отдельно не моделируется.
- Terraform допускает рабочие зоны `ru-central1-a`, `ru-central1-d` и
  `ru-central1-f`.
- Метод `nlb-disable` (`yc load-balancer nlb disable-zones`) для стенда почти
  бесполезен и удалён: он выключает зону только на балансировщике, узлы и
  поды остаются живы, а Redis, Sentinel, кворум и слоты не проверяются.

## Отказ control plane

- Реальную потерю хоста control plane в одной зоне со стороны пользователя
  воспроизвести нельзя: мастер-хосты принадлежат Managed K8s, в каталоге их
  нет, остановить отдельный хост или задать ему свою группу безопасности
  нельзя. Это ограничение Managed K8s и зона ответственности провайдера, а не
  пропущенный сценарий стенда.
- В `yandex_kubernetes_cluster.master` одна общая
  `security_group_ids`, она применяется ко всем трём мастер-хостам сразу;
  per-zone target-ов управляемого NLB мастера в каталоге тоже нет. Через
  security group можно смоделировать недоступность API целиком или изоляцию
  рабочей зоны, но не отказ одного мастер-хоста в зоне.
- Проверяемая часть отказа control plane — остановка рабочих узлов зоны и
  проба API `/healthz`: так проверяется, что отказ рабочих узлов зоны не
  роняет API. Называть это проверкой отказа зоны control plane нельзя.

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
