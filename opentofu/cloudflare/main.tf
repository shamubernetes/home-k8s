locals {
  zones_needing_lookup = {
    for key, z in var.zones : key => z
    if try(z.zone_id, null) == null
  }

  zone_ids = {
    for key, z in var.zones : key => (
      try(z.zone_id, null) != null ? z.zone_id : data.cloudflare_zone.this[key].zone_id
    )
  }

  zone_settings_baseline = {
    ssl                      = "strict"
    min_tls_version          = var.min_tls_version
    tls_1_3                  = "on"
    always_use_https         = "on"
    automatic_https_rewrites = "on"
    browser_check            = "on"
    security_level           = var.security_level
  }

  zone_setting_pairs = merge([
    for zone_key, zone_id in local.zone_ids : {
      for setting_id, value in local.zone_settings_baseline :
      "${zone_key}:${setting_id}" => {
        zone_id    = zone_id
        setting_id = setting_id
        value      = value
      }
    }
  ]...)
}

data "cloudflare_zone" "this" {
  for_each = local.zones_needing_lookup

  filter = {
    name = each.value.domain
  }
}

resource "cloudflare_zone_dnssec" "this" {
  for_each = {
    for key, z in var.zones : key => z
    if z.enable_dnssec
  }

  zone_id = local.zone_ids[each.key]
  status  = "active"
}

resource "cloudflare_zone_setting" "baseline" {
  for_each = local.zone_setting_pairs

  zone_id    = each.value.zone_id
  setting_id = each.value.setting_id
  value      = each.value.value
}

resource "cloudflare_ruleset" "waf_custom" {
  for_each = var.zones

  zone_id     = local.zone_ids[each.key]
  name        = "home-k8s WAF baseline"
  description = "Managed by OpenTofu: block common scanner probes and optional geo-blocked countries."
  kind        = "zone"
  phase       = "http_request_firewall_custom"

  rules = concat(
    [
      {
        action      = "block"
        description = "Block common credential/CMS exploit probes"
        enabled     = true
        expression  = "(http.request.uri.path contains \"/.env\") or (http.request.uri.path contains \"/.git/\") or (http.request.uri.path in {\"/wp-login.php\" \"/xmlrpc.php\" \"/phpinfo.php\"})"
      },
      {
        action      = "managed_challenge"
        description = "Challenge requests with high threat score"
        enabled     = true
        expression  = "(cf.threat_score gt 14)"
      },
    ],
    length(each.value.blocked_countries) > 0 ? [
      {
        action      = "block"
        description = "Block traffic from disallowed countries"
        enabled     = true
        expression  = format("(ip.geoip.country in {%s})", join(" ", [for c in each.value.blocked_countries : format("%q", upper(c))]))
      }
    ] : []
  )
}

resource "cloudflare_ruleset" "rate_limiting" {
  for_each = {
    for key, z in var.zones : key => z
    if z.enable_rate_limit
  }

  zone_id     = local.zone_ids[each.key]
  name        = "home-k8s edge rate-limiting baseline"
  description = "Managed by OpenTofu: protect authentication and API endpoints from request floods."
  kind        = "zone"
  phase       = "http_ratelimit"

  rules = [
    {
      action      = "block"
      description = "Rate-limit high-frequency requests to auth and login paths"
      enabled     = true
      expression  = "(http.request.uri.path contains \"/login\") or (http.request.uri.path contains \"/api/auth\") or (http.request.uri.path contains \"/oauth\")"
      ratelimit = {
        characteristics     = ["cf.colo.id", "ip.src"]
        period              = each.value.rate_limit_period
        requests_per_period = each.value.rate_limit_requests_per_period
        mitigation_timeout  = each.value.rate_limit_mitigation_timeout
      }
    }
  ]
}
