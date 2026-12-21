resource "yandex_kubernetes_cluster" "this" {
  name                    = var.cluster_name
  description             = "Redis vs Valkey lab: Helm charts, operators, failover"
  folder_id               = local.folder_id
  network_id              = yandex_vpc_network.this.id
  cluster_ipv4_ranges     = [var.cluster_ipv4_range]
  service_ipv4_range      = var.service_ipv4_range
  service_account_id      = yandex_iam_service_account.cluster.id
  node_service_account_id = yandex_iam_service_account.nodes.id
  release_channel         = var.release_channel
  labels                  = var.labels

  # Cilium — это CNI в туннельном режиме VxLAN, который включает Yandex Cloud.
  # Вместе с Calico его включить нельзя, а после создания кластера поменять
  # сетевую реализацию невозможно: кластер придётся пересоздавать.
  network_implementation {
    cilium {}
  }

  master {
    version = var.kubernetes_version

    # Региональный мастер — по хосту в каждой из трёх зон, подсети берутся те
    # же, что у групп узлов. Тип мастера нельзя изменить после создания:
    # переход с зонального мастера пересоздаёт кластер.
    dynamic "master_location" {
      for_each = var.node_zones

      content {
        zone      = master_location.value
        subnet_id = yandex_vpc_subnet.nodes[master_location.value].id
      }
    }

    public_ip          = var.master_public_ip
    security_group_ids = [yandex_vpc_security_group.master.id]

    maintenance_policy {
      auto_upgrade = var.master_auto_upgrade

      maintenance_window {
        start_time = var.maintenance_start_time
        duration   = var.maintenance_duration
      }
    }
  }

  depends_on = [yandex_resourcemanager_folder_iam_member.cluster]
}

resource "yandex_kubernetes_node_group" "workers" {
  cluster_id  = yandex_kubernetes_cluster.this.id
  name        = "${var.cluster_name}-workers"
  description = "Worker nodes spread across available zones"
  version     = var.kubernetes_version
  labels      = var.labels

  # Имя узла: <короткая зона>-redis-<short_id>, например rc1a-redis-abcd.
  # Зону подставляет системная переменная {instance.zone_id}, короткое имя
  # берётся из пользовательских переменных local.node_zone_short_names.
  variables = local.node_zone_short_names

  instance_template {
    name        = "{zone_{instance.zone_id}}-redis-{instance.short_id}"
    platform_id = var.node_platform_id
    labels      = var.labels

    resources {
      cores         = var.node_cores
      memory        = var.node_memory
      core_fraction = 100
    }

    boot_disk {
      type = var.node_disk_type
      size = var.node_disk_size
    }

    container_runtime {
      type = "containerd"
    }

    # Публичный IP узлам не нужен: исходящий трафик идёт через NAT-шлюз
    # (см. yandex_vpc_gateway.nat в network.tf), а снаружи доступны только
    # API мастера и балансировщик Traefik.
    network_interface {
      subnet_ids         = local.node_subnet_ids
      nat                = false
      security_group_ids = [yandex_vpc_security_group.nodes.id]
    }
  }

  scale_policy {
    fixed_scale {
      size = var.node_count
    }
  }

  # Подсети передаются только в instance_template.network_interface.subnet_ids:
  # API не принимает их одновременно в allocation_policy.location.subnet_id,
  # а сам location.subnet_id в провайдере уже устарел.
  allocation_policy {
    dynamic "location" {
      for_each = local.node_subnets

      content {
        zone = location.key
      }
    }
  }

  deploy_policy {
    max_expansion   = 1
    max_unavailable = 1
  }

  maintenance_policy {
    auto_upgrade = var.node_auto_upgrade
    auto_repair  = true

    maintenance_window {
      start_time = var.maintenance_start_time
      duration   = var.maintenance_duration
    }
  }

  depends_on = [yandex_resourcemanager_folder_iam_member.nodes]
}
