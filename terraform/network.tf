# Yandex Cloud вместе с сетью создаёт `default-sg-<network_id>` вне Terraform,
# поэтому в state её нет. Отдельно удалять её не нужно: API отказывает в ручном
# удалении default-группы, а при `terraform destroy` она уходит вместе с сетью.
resource "yandex_vpc_network" "this" {
  name      = var.cluster_name
  folder_id = local.folder_id
  labels    = var.labels
}

locals {
  # Каждой зоне — своя /24 из network_cidr.
  node_subnets = {
    for index, zone in var.node_zones : zone => cidrsubnet(var.network_cidr, 8, index + 1)
  }

  node_subnet_ids = [for subnet in yandex_vpc_subnet.nodes : subnet.id]

  # Короткие имена зон для шаблона имени узла: ru-central1-a → rc1a.
  # Ключ — пользовательская переменная, которая в шаблоне подставляется
  # через системную {instance.zone_id}.
  node_zone_short_names = {
    for zone in var.node_zones : "zone_${zone}" => replace(zone, "ru-central1-", "rc1")
  }

  # Внутренний трафик кластера: подсети узлов, поды и сервисы.
  internal_cidrs = concat(
    [for subnet in yandex_vpc_subnet.nodes : subnet.v4_cidr_blocks[0]],
    [var.cluster_ipv4_range, var.service_ipv4_range],
  )
}

resource "yandex_vpc_subnet" "nodes" {
  for_each = local.node_subnets

  name           = "${var.cluster_name}-${each.key}"
  folder_id      = local.folder_id
  zone           = each.key
  network_id     = yandex_vpc_network.this.id
  v4_cidr_blocks = [each.value]
  route_table_id = yandex_vpc_route_table.nat.id
  labels         = var.labels
}

# NAT-шлюз для исходящего трафика узлов. Узлы не получают публичных IP:
# образы с Docker Hub и ghcr.io тянутся через общий egress-шлюз Yandex Cloud,
# а снаружи доступны только API мастера (master.public_ip = true) и
# балансировщик Traefik для Grafana (см. docs/monitoring.md).
resource "yandex_vpc_gateway" "nat" {
  name      = "${var.cluster_name}-nat-gw"
  folder_id = local.folder_id
  labels    = var.labels

  shared_egress_gateway {}
}

# Весь исходящий трафик подсетей узлов уходит в NAT-шлюз.
resource "yandex_vpc_route_table" "nat" {
  name       = "${var.cluster_name}-nat-rt"
  folder_id  = local.folder_id
  network_id = yandex_vpc_network.this.id
  labels     = var.labels

  static_route {
    destination_prefix = "0.0.0.0/0"
    gateway_id         = yandex_vpc_gateway.nat.id
  }
}

# Группа безопасности мастера: API доступен из интернета и узлам.
resource "yandex_vpc_security_group" "master" {
  name       = "${var.cluster_name}-master"
  folder_id  = local.folder_id
  network_id = yandex_vpc_network.this.id
  labels     = var.labels

  ingress {
    description       = "Network Load Balancer health checks of the regional master"
    protocol          = "TCP"
    from_port         = 0
    to_port           = 65535
    predefined_target = "loadbalancer_healthchecks"
  }

  ingress {
    description    = "Kubernetes API over TLS"
    protocol       = "TCP"
    port           = 443
    v4_cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description    = "Kubernetes API (6443)"
    protocol       = "TCP"
    port           = 6443
    v4_cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description    = "Service traffic from cluster subnets and pod/service ranges"
    protocol       = "ANY"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = local.internal_cidrs
  }

  egress {
    description    = "Allow all egress"
    protocol       = "ANY"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = ["0.0.0.0/0"]
  }
}

# Группа безопасности узлов: обмен внутри кластера, проверки балансировщика и интернет.
resource "yandex_vpc_security_group" "nodes" {
  name       = "${var.cluster_name}-nodes"
  folder_id  = local.folder_id
  network_id = yandex_vpc_network.this.id
  labels     = var.labels

  ingress {
    description    = "Node-to-node, master-to-node and pod traffic"
    protocol       = "ANY"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = local.internal_cidrs
  }

  ingress {
    description       = "Network Load Balancer health checks"
    protocol          = "TCP"
    from_port         = 0
    to_port           = 65535
    predefined_target = "loadbalancer_healthchecks"
  }

  # LoadBalancer из Traefik (Grafana) публикуется через NLB,
  # который сохраняет IP клиента и ходит на узлы в NodePort. Без этого правила
  # проверки состояния проходят, а реальный трафик до пода не доходит.
  # NodePort выдаётся из диапазона 30000–32767.
  ingress {
    description    = "NodePort services (Traefik) from the internet"
    protocol       = "TCP"
    from_port      = 30000
    to_port        = 32767
    v4_cidr_blocks = ["0.0.0.0/0"]
  }

  dynamic "ingress" {
    for_each = var.allow_ssh_from_admin ? [1] : []

    content {
      description    = "SSH from the internet"
      protocol       = "TCP"
      port           = 22
      v4_cidr_blocks = ["0.0.0.0/0"]
    }
  }

  egress {
    description    = "Allow all egress (image pulls, Yandex Cloud APIs)"
    protocol       = "ANY"
    from_port      = 0
    to_port        = 65535
    v4_cidr_blocks = ["0.0.0.0/0"]
  }
}
