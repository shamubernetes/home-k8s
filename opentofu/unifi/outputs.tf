output "mqtt_firewall_rule_id" {
  description = "UniFi firewall rule ID permitting IoT VLAN access to Mosquitto MQTT."
  value       = unifi_firewall_rule.allow_iot_to_mqtt.id
}

output "adguard_dns_firewall_rule_id" {
  description = "UniFi firewall rule ID permitting IoT VLAN access to AdGuard Home DNS."
  value       = unifi_firewall_rule.allow_iot_to_adguard_dns.id
}

output "drop_iot_to_cluster_rule_id" {
  description = "UniFi firewall rule ID dropping all other IoT VLAN traffic to the Kubernetes VLAN."
  value       = unifi_firewall_rule.drop_iot_to_cluster.id
}
