# Chaos Mesh на стенде

Для сетевых экспериментов из [issue #152](https://github.com/patsevanton/k8s-redis-valkey-lab/issues/152) — потери связи между зонами при живых узлах и kubelet — используется [Chaos Mesh](https://github.com/chaos-mesh/chaos-mesh) 2.8.10. Он не входит в сравнение вариантов: контроллер и `chaos-daemon` добавляют поды и память на узлах, поэтому перед чистыми замерами производительности Chaos Mesh лучше не ставить или снять.

## Установка

```bash
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update chaos-mesh
helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh \
  --version 2.8.10 \
  -n chaos-mesh \
  --create-namespace \
  -f chaos/values.yaml \
  --wait --timeout=10m
```

`chaos/values.yaml` включает namespace-scoped режим: `clusterScoped: false` и `controllerManager.targetNamespace: redis-valkey-lab`. Controller-manager видит только namespace стенда, `dashboard`, `dnsServer` и `prometheus` выключены, `chaosDaemon` настроен на containerd, а `pod-failure` использует `registry.k8s.io/pause:3.10` вместо недоступного из стенда `gcr.io`. ClusterRole чарт всё равно создаёт: заменить его на Role он не умеет. В 2.8.10 чарт сам выдаёт ClusterRole права на cluster-scoped `RemoteCluster`; в 2.8.9 их не хватало, и controller-manager падал в CrashLoop.

Проверка, что controller и daemon поднялись:

```bash
kubectl -n chaos-mesh rollout status deployment/chaos-controller-manager
kubectl -n chaos-mesh get pods -o wide
kubectl -n chaos-mesh get daemonset chaos-daemon
kubectl -n chaos-mesh get pods -l app.kubernetes.io/component=chaos-daemon -o wide
kubectl get crd networkchaos.chaos-mesh.org
```

`chaos-daemon` должен быть запущен на всех шести рабочих узлах стенда.

## Как создавать эксперименты

В namespace-scoped режиме CR-эксперименты (`NetworkChaos`, `PodChaos`, `StressChaos`) создаются в namespace `redis-valkey-lab`, а не в `chaos-mesh`. Применять их можно только на одноразовом стенде и только с чисткой после прогона.

- Для выбора подов по зоне используется `nodeSelectors: {topology.kubernetes.io/zone: <зона>}`: добавлять метку зоны в шаблон подов не нужно.
- У `NetworkChaos` с `target` в Chaos Mesh 2.8 обязателен `spec.target.mode`, а периодические эксперименты `PodChaos` задаются через `Schedule`: поля `spec.scheduler` у `PodChaos` больше нет.
- `NetworkChaos` работает через `tc` в network namespace пода. На Cilium в туннельном режиме VxLAN это надо проверить коротким экспериментом; если `tc` не видит трафик до инкапсуляции, для #152 остаётся запасной вариант с привилегированным DaemonSet.

Пример разрыва сети подов зоны `ru-central1-a` с подом в другой зоне (шаблон, не готовый сценарий #152):

```yaml
apiVersion: chaos-mesh.org/v1alpha1
kind: NetworkChaos
metadata:
  name: zone-partition-a-d
  namespace: redis-valkey-lab
spec:
  action: partition
  mode: all
  duration: 120s
  direction: both
  selector:
    namespaces: [redis-valkey-lab]
    nodeSelectors:
      topology.kubernetes.io/zone: ru-central1-a
  target:
    mode: all
    selector:
      namespaces: [redis-valkey-lab]
      nodeSelectors:
        topology.kubernetes.io/zone: ru-central1-d
```

Задержка и потери задаются так же, но с `action: delay` (`delay.latency`, `jitter`, `correlation`) или `action: loss` (`loss`, `correlation`).

## Уборка

Проверить и удалить эксперименты нужно до удаления Chaos Mesh:

```bash
kubectl -n redis-valkey-lab get podchaos,networkchaos,stresschaos,schedule
kubectl -n redis-valkey-lab delete podchaos,networkchaos,stresschaos,schedule --all
helm uninstall chaos-mesh -n chaos-mesh
kubectl delete namespace chaos-mesh 2>/dev/null
```

`Schedule` остаётся и продолжает создавать эксперименты, поэтому его тоже удаляют перед `helm uninstall`. CRD Chaos Mesh лежат в каталоге `crds/` чарта и при `helm uninstall` остаются; отдельно их удалять не нужно — при `terraform destroy` они уходят вместе с кластером.
