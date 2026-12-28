# Chaos Mesh на стенде

Для сетевых экспериментов из [issue #152](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/152) — потери связи между зонами при живых узлах и kubelet — используется [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) 2.8.10. Он не входит в сравнение вариантов: контроллер и `chaos-daemon` добавляют поды и память на узлах, поэтому перед чистыми замерами производительности Chaos Mesh лучше не ставить или снять.

## Установка

```bash
kubectl create namespace redis-valkey-lab --dry-run=client -o yaml | kubectl apply -f -
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update chaos-mesh
helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
  --version 2.8.10 \
  -n chaos-mesh \
  --create-namespace \
  -f chaos/values.yaml \
  --wait --timeout=10m
```

`chaos/values.yaml` включает namespace-scoped режим: `clusterScoped: false` и `controllerManager.targetNamespace: redis-valkey-lab`. Namespace `redis-valkey-lab` должен существовать до установки: чарт создаёт в нём RoleBinding для target namespace, и если namespace ещё нет, чарт выдаёт предупреждение `namespaces "redis-valkey-lab" not found`, а controller-manager остаётся без прав и падает в CrashLoop на синхронизации кэша. Если namespace появился позже, достаточно повторить `helm upgrade --install`. Controller-manager видит только namespace стенда, `dashboard`, `dnsServer` и `prometheus` выключены, `chaosDaemon` настроен на containerd, а `pod-failure` использует `registry.k8s.io/pause:3.10` вместо недоступного из стенда `gcr.io`. ClusterRole чарт всё равно создаёт: заменить его на Role он не умеет. В 2.8.10 чарт сам выдаёт ClusterRole права на cluster-scoped `RemoteCluster`; в 2.8.9 их не хватало, и controller-manager падал в CrashLoop.

Проверка, что controller и daemon поднялись:

```bash
kubectl -n chaos-mesh rollout status deployment/chaos-controller-manager
kubectl -n chaos-mesh get pods -o wide
kubectl -n chaos-mesh get daemonset chaos-daemon
kubectl -n chaos-mesh get pods -l app.kubernetes.io/component=chaos-daemon -o wide
kubectl -n redis-valkey-lab get rolebinding chaos-mesh-chaos-controller-manager-target-namespace
kubectl get crd networkchaos.chaos-mesh.org
```

`chaos-daemon` должен быть запущен на всех шести рабочих узлах стенда.

## Как создавать эксперименты

В namespace-scoped режиме CR-эксперименты (`NetworkChaos`, `PodChaos`, `StressChaos`) создаются в namespace `redis-valkey-lab`, а не в `chaos-mesh`. Применять их можно только на одноразовом стенде и только с чисткой после прогона.

- Сценарий `test_network_partition` выбирает поды по точным именам (`selector.pods` и `target.selector.pods`), а не по зоне: так эксперимент одного варианта не задевает остальные три, у которых те же зоны и похожие метки релизов. В селектор и цель попадают поды данных, Sentinel и пробы всех зон этого варианта.
- У `NetworkChaos` с `target` в Chaos Mesh 2.8 обязателен `spec.target.mode`, а периодические эксперименты `PodChaos` задаются через `Schedule`: поля `spec.scheduler` у `PodChaos` больше нет.
- `NetworkChaos` работает через `tc` в network namespace пода. На Cilium в туннельном режиме VXLAN это надо проверить коротким экспериментом; если `tc` не видит трафик до инкапсуляции, для #152 остаётся запасной вариант с привилегированным DaemonSet. Правила действуют только в сетевом пространстве имён выбранных подов, поэтому не затрагивают kubelet, API и I/O диска `yc-network-ssd`.
- CoreDNS живёт в `kube-system` вне namespace-scoped Chaos Mesh стенда (`controllerManager.targetNamespace: redis-valkey-lab`), поэтому недоступные DNS-endpoints здесь не моделируются — это отдельный сценарий DNS-матрицы.

### Сценарий `test_network_partition`

Сценарий разрушительный и запускается только с `E2E_ALLOW_DESTRUCTIVE=1` и установленным Chaos Mesh:

```bash
E2E_ALLOW_DESTRUCTIVE=1 pytest -m "cluster and destructive" -k network_partition
```

Параметры `network_partition` и `network_degradation` — два прогона на вариант: `partition` ставит DROP в обе стороны между одной зоной и остальными, `degradation` ставит `action: netem` с задержкой и потерями (`delay.latency`, `jitter`, `loss`). Значения по умолчанию: 60 с, задержка 150 мс, джиттер 50 мс, потери 10 %; переопределяются переменными `E2E_NETWORK_OUTAGE_S`, `E2E_NETWORK_DELAY_MS`, `E2E_NETWORK_JITTER_MS`, `E2E_NETWORK_LOSS_PERCENT`. CR удаляется в `finally` до остановки writer и уборки проб.

Флаг `--copy` для сценария не работает: `targetNamespace` у namespace-scoped Chaos Mesh один — `redis-valkey-lab`, копия в `<namespace>-b` сценарием не изолируется.

Пример разрыва сети между явными подами на время ручного опыта:

```yaml
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: partition-a-d
  namespace: redis-valkey-lab
spec:
  action: partition
  mode: all
  duration: 120s
  direction: both
  selector:
    namespaces: [redis-valkey-lab]
    pods:
      redis-valkey-lab: [redis-groundhog2k-0, e2e-netprobe-redis-groundhog2k-partition-a]
  target:
    mode: all
    selector:
      namespaces: [redis-valkey-lab]
      pods:
        redis-valkey-lab: [redis-groundhog2k-1, redis-groundhog2k-2, e2e-netprobe-redis-groundhog2k-partition-d, e2e-netprobe-redis-groundhog2k-partition-f]
```

Деградация сети задаётся одним экспериментом с `action: netem` и обоими блоками `delay` и `loss` в `spec`:

```yaml
spec:
  action: netem
  direction: both
  delay:
    latency: 150ms
    jitter: 50ms
    correlation: "0"
  loss:
    loss: "10"
    correlation: "0"
```

## Уборка

Проверить и удалить эксперименты нужно до удаления Chaos Mesh:

```bash
kubectl -n redis-valkey-lab get podchaos,networkchaos,stresschaos,schedule
kubectl -n redis-valkey-lab delete podchaos,networkchaos,stresschaos,schedule --all
helm uninstall chaos-mesh -n chaos-mesh
kubectl delete namespace chaos-mesh 2>/dev/null
```

`Schedule` остаётся и продолжает создавать эксперименты, поэтому его тоже удаляют перед `helm uninstall`. CRD Chaos Mesh лежат в каталоге `crds/` чарта и при `helm uninstall` остаются; отдельно их удалять не нужно — при `terraform destroy` они уходят вместе с кластером.
