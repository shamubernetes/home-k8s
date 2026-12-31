terraform {
  required_version = ">= 1.10.0, < 2.0.0"

  required_providers {
    unifi = {
      source  = "ubiquiti-community/unifi"
      version = "~> 0.70"
    }
  }
}

provider "unifi" {
  # Consumes UNIFI_API_KEY (or UNIFI_USERNAME / UNIFI_PASSWORD) and UNIFI_API
  # from the environment (injected via 1Password:
  # `op run --env-file=secrets.env.tpl -- tofu plan`).
  api_url        = var.unifi_api_url
  site           = var.unifi_site
  allow_insecure = var.unifi_allow_insecure
}
