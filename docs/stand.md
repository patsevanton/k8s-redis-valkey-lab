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
