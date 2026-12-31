variable "unifi_api_url" {
  description = "UniFi OS controller URL (VLAN 100 gateway)."
  type        = string
  default     = "https://10.100.47.1"
}

variable "unifi_site" {
  description = "UniFi site name."
  type        = string
  default     = "default"
}

variable "unifi_allow_insecure" {
  description = "Allow self-signed TLS certificate on the local UniFi gateway."
  type        = bool
  default     = true
}

variable "iot_network_name" {
  description = "UniFi network name for the IoT VLAN."
  type        = string
  default     = "IoT"
}

variable "cluster_network_name" {
  description = "UniFi network name for the Kubernetes VLAN (VLAN 100 / 10.100.47.0/24)."
  type        = string
  default     = "Kubernetes"
}

variable "mqtt_broker_ip" {
  description = "LoadBalancer IP for Mosquitto MQTT broker (IPAM_IP_MOSQUITTO)."
  type        = string
  default     = "10.100.47.213"
}

variable "mqtt_ports" {
  description = "TCP ports exposed by Mosquitto (plaintext 1883 and TLS 8883)."
  type        = list(string)
  default     = ["1883", "8883"]
}

variable "adguard_dns_ips" {
  description = "BGP-advertised LoadBalancer IPs for AdGuard Home DNS (IPAM_IP_ADGUARD_0..2)."
  type        = list(string)
  default     = ["10.100.47.200", "10.100.47.201", "10.100.47.202"]
}

variable "enable_bgp" {
  description = "Manage UniFi FRR BGP config from unifi/bgp.conf."
  type        = bool
  default     = true
}
