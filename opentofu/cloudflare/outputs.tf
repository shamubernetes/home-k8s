output "dnssec_ds_records" {
  description = "DNSSEC DS records to configure at the domain registrar for enabled zones."
  value = {
    for key, r in cloudflare_zone_dnssec.this : key => {
      status = r.status
      ds     = r.ds
    }
  }
}

output "waf_ruleset_ids" {
  description = "Custom WAF ruleset IDs managed by this stack."
  value = {
    for key, r in cloudflare_ruleset.waf_custom : key => r.id
  }
}

output "rate_limit_ruleset_ids" {
  description = "Rate-limiting ruleset IDs managed by this stack."
  value = {
    for key, r in cloudflare_ruleset.rate_limiting : key => r.id
  }
}
