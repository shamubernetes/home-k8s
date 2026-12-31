terraform {
  required_version = ">= 1.10.0, < 2.0.0"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.30"
    }
  }
}

provider "cloudflare" {
  # Consumes CLOUDFLARE_API_TOKEN from the environment (injected via 1Password:
  # `op run --env-file=secrets.env.tpl -- tofu plan`).
}
