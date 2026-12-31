variable "zones" {
  description = "Map of Cloudflare zones to enforce DNSSEC, TLS, WAF, and rate-limiting baselines on. Supply real domains via local tfvars or TF_VAR_zones (never commit private domains)."
  type = map(object({
    domain                         = string
    zone_id                        = optional(string)
    enable_dnssec                  = optional(bool, true)
    enable_rate_limit              = optional(bool, true)
    blocked_countries              = optional(list(string), [])
    rate_limit_requests_per_period = optional(number, 100)
    rate_limit_period              = optional(number, 10)
    rate_limit_mitigation_timeout  = optional(number, 10)
  }))
  default = {}
}

variable "security_level" {
  description = "Cloudflare zone security level baseline."
  type        = string
  default     = "medium"

  validation {
    condition     = contains(["off", "essentially_off", "low", "medium", "high", "under_attack"], var.security_level)
    error_message = "security_level must be a valid Cloudflare zone security level."
  }
}

variable "min_tls_version" {
  description = "Minimum TLS version accepted at Cloudflare edge."
  type        = string
  default     = "1.2"

  validation {
    condition     = contains(["1.2", "1.3"], var.min_tls_version)
    error_message = "min_tls_version must be 1.2 or 1.3."
  }
}
