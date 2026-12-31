data "unifi_network" "iot" {
  name = var.iot_network_name
}

data "unifi_network" "cluster" {
  name = var.cluster_network_name
}

# Hardened FRR BGP configuration sourced directly from unifi/bgp.conf
# (ASN 65000 gateway <-> ASN 65001 Cilium, strict /32 LB pool inbound, SEND-NOTHING outbound).
resource "unifi_bgp" "cilium" {
  count = var.enable_bgp ? 1 : 0

  enabled          = true
  description      = "home-k8s Cilium BGP"
  upload_file_name = "bgp.conf"
  config           = file("${path.module}/../../unifi/bgp.conf")
}

resource "unifi_firewall_group" "mqtt_broker" {
  name    = "k8s-mosquitto-broker"
  type    = "address-group"
  members = [var.mqtt_broker_ip]
}

resource "unifi_firewall_group" "mqtt_ports" {
  name    = "k8s-mosquitto-ports"
  type    = "port-group"
  members = var.mqtt_ports
}

resource "unifi_firewall_group" "adguard_dns" {
  name    = "k8s-adguard-dns"
  type    = "address-group"
  members = var.adguard_dns_ips
}

resource "unifi_firewall_group" "dns_ports" {
  name    = "dns-ports"
  type    = "port-group"
  members = ["53"]
}

resource "unifi_firewall_rule" "allow_established_related" {
  name       = "Allow Established and Related Inter-VLAN"
  action     = "accept"
  ruleset    = "LAN_IN"
  rule_index = 2000
  protocol   = "all"
  enabled    = true

  state = {
    established = true
    related     = true
  }
}

resource "unifi_firewall_rule" "allow_iot_to_mqtt" {
  name       = "Allow IoT to Kubernetes MQTT Broker"
  action     = "accept"
  ruleset    = "LAN_IN"
  rule_index = 2010
  protocol   = "tcp"
  enabled    = true

  source = {
    network_id   = data.unifi_network.iot.id
    network_type = "NETv4"
  }

  destination = {
    firewall_group_ids = [
      unifi_firewall_group.mqtt_broker.id,
      unifi_firewall_group.mqtt_ports.id,
    ]
  }

  state = {
    new         = true
    established = true
    related     = true
  }
}

resource "unifi_firewall_rule" "allow_iot_to_adguard_dns" {
  name       = "Allow IoT to Kubernetes AdGuard DNS"
  action     = "accept"
  ruleset    = "LAN_IN"
  rule_index = 2020
  protocol   = "tcp_udp"
  enabled    = true

  source = {
    network_id   = data.unifi_network.iot.id
    network_type = "NETv4"
  }

  destination = {
    firewall_group_ids = [
      unifi_firewall_group.adguard_dns.id,
      unifi_firewall_group.dns_ports.id,
    ]
  }
}

resource "unifi_firewall_rule" "drop_iot_to_cluster" {
  name       = "Drop IoT to Kubernetes VLAN"
  action     = "drop"
  ruleset    = "LAN_IN"
  rule_index = 2900
  protocol   = "all"
  logging    = true
  enabled    = true

  source = {
    network_id   = data.unifi_network.iot.id
    network_type = "NETv4"
  }

  destination = {
    network_id   = data.unifi_network.cluster.id
    network_type = "NETv4"
  }
}
