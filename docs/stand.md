# Стенд

Стенд поднимается Terraform в каталоге `terraform/`: шесть узлов 2 vCPU / 8 ГиБ в рабочих зонах `ru-central1-a`, `ru-central1-d` и `ru-central1-f` (по два в зоне), мастер — региональный в тех же трёх зонах, без публичных IP у узлов (`AGENTS.md`). Для регионального мастера в его группе безопасности открыто входящее правило `loadbalancer_healthchecks` (TCP): без него сетевой балансировщик не проверяет хосты мастера и кластер остаётся в `PROVISIONING`/`UNHEALTHY`. Нужны `terraform` 1.5+ и настроенный `yc`.

```bash
cd terraform
terraform init
terraform apply -auto-approve
cd ..
terraform -chdir=terraform output -raw get_credentials_command | bash
kubectl get nodes -o wide
```

Параметры стенда задаются в `terraform/terraform.tfvars` (пример — `terraform/terraform.tfvars.example`): зоны, число узлов, версия Kubernetes. После работы стенд удаляется в разделе «Удаление».

## NodeLocal DNSCache

В стенде постоянно установлен NodeLocal DNSCache 1.23.0 из Helm-чарта [lablabs/node-local-dns 2.1.0](https://github.com/lablabs/k8s-nodelocaldns-helm) с `config.cilium`: [CiliumLocalRedirectPolicy](https://docs.cilium.io/en/stable/network/kubernetes/local-redirect-policy/) `node-local-dns` перехватывает трафик подов к ClusterIP сервиса `kube-dns` (`10.96.0.2`) и направляет его в под NodeLocal на том же узле, а `resolv.conf` подов остаётся штатным. Чарт создаёт в `kube-system` DaemonSet, ConfigMap, ServiceAccount, LRP и сервис `kube-dns-upstream` для пересылки имён `cluster.local` в CoreDNS. Values — [helm/node-local-dns/values.yaml](../helm/node-local-dns/values.yaml).

```bash
helm repo add lablabs https://lablabs.github.io/k8s-nodelocaldns-helm/
helm repo update lablabs
helm upgrade --install node-local-dns lablabs/node-local-dns \
  --version 2.1.0 \
  -n kube-system \
  -f helm/node-local-dns/values.yaml \
  --wait --timeout=10m

kubectl -n kube-system get ds,svc,ciliumlocalredirectpolicies -l app.kubernetes.io/name=node-local-dns
```

Проверка, что LRP существует и поды NodeLocal готовы:

```bash
kubectl -n kube-system get ciliumlocalredirectpolicies.cilium.io node-local-dns
kubectl -n kube-system get pods -l app.kubernetes.io/name=node-local-dns,app.kubernetes.io/instance=node-local-dns
```
