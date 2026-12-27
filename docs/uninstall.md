# Удаление стенда

```bash
helm uninstall redis-groundhog2k redis-cloudpirates valkey-official -n redis-valkey-lab 2>/dev/null
helm uninstall valkey-operator -n valkey-operator 2>/dev/null
helm uninstall node-local-dns -n kube-system 2>/dev/null
# Сначала эксперименты Chaos Mesh, пока жив controller-manager, и только потом чарт.
kubectl delete podchaos,networkchaos,stresschaos,schedule --all -n redis-valkey-lab 2>/dev/null
helm uninstall chaos-mesh -n chaos-mesh 2>/dev/null
helm uninstall vmks -n vmks 2>/dev/null
helm uninstall traefik -n traefik 2>/dev/null
helm uninstall prometheus-operator-crds -n vmks 2>/dev/null
kubectl delete namespace redis-valkey-lab vmks traefik chaos-mesh 2>/dev/null
kubectl delete priorityclass vmks-critical --ignore-not-found

cd terraform
terraform destroy
```

PVC, созданные из `volumeClaimTemplates`, переживают и удаление StatefulSet, и `helm uninstall`: при пустом `persistentVolumeClaimRetentionPolicy` Kubernetes оставляет их (по умолчанию `Retain`). Так ведут себя все три Helm-варианта: у CloudPirates 0.42.11 ключа `persistence.keepPvc` нет вообще, а `storage.keepPvc` у groundhog2k действует только в non-HA режиме. Поэтому после `helm uninstall` остаются PVC и диски CSI; удаляет их `kubectl delete namespace redis-valkey-lab` или явный `kubectl delete pvc -n redis-valkey-lab --all`. С VMCluster (три vmstorage по 10 ГиБ и три vmselect по 1 ГиБ) и Grafana (1 ГиБ) то же самое — их PVC удаляет `kubectl delete namespace vmks`. Проверьте `kubectl get pv` и `yc compute disk list` перед `terraform destroy`, иначе сеть и кластер не удалятся из-за оставшихся дисков.

`helm uninstall node-local-dns -n kube-system` удаляет DaemonSet, ConfigMap, ServiceAccount, сервис `kube-dns-upstream` и `CiliumLocalRedirectPolicy` `node-local-dns`; namespace `kube-system` и CoreDNS остаются. Без LRP поды снова ходят в `kube-dns` напрямую. Если Helm-релиз не найден, удалите оставшийся LRP вручную: `kubectl delete ciliumlocalredirectpolicies.cilium.io node-local-dns -n kube-system --ignore-not-found`.

CRD из VictoriaMetrics Helm при `uninstall` не удаляет: объекты из каталога `crds/` остаются в кластере. У `prometheus-operator-crds` CRD рендерятся шаблонами, поэтому `helm uninstall prometheus-operator-crds` их удаляет. При `terraform destroy` оставшиеся CRD уходят вместе с кластером, поэтому отдельных команд не нужно.

Chaos Mesh ставится на время разрушительных экспериментов. Объекты экспериментов (`PodChaos`, `NetworkChaos`, `StressChaos`, `Schedule`) переживают `helm uninstall chaos-mesh`, поэтому сначала удаляются они, пока controller-manager и `chaos-daemon` живы, и только потом чарт. CRD Chaos Mesh лежат в каталоге `crds/` чарта и при `helm uninstall` остаются; отдельно их удалять не нужно — уходят вместе с кластером при `terraform destroy`.

Yandex Cloud вместе с сетью создаёт группу безопасности по умолчанию (`default-sg-<network_id>`, флаг `default_for_network: true`) с открытым в обе стороны доступом. В state её нет, но отдельно удалять её не нужно: API отказывает в ручном удалении («Can't delete default security group ... manually»), а `terraform destroy` удаляет сеть вместе с этой группой. После destroy проверяйте только диски: `yc compute disk list`.
