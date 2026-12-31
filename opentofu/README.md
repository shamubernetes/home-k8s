# OpenTofu Edge & Network Configuration

Declarative OpenTofu definitions for external edge and router settings that live outside Kubernetes:

- [`cloudflare/`](cloudflare/): DNSSEC, TLS/security baseline settings, custom WAF scanner/geo-block rulesets, and edge rate-limiting rulesets.
- [`unifi/`](unifi/): Hardened FRR BGP config (sourced from [`unifi/bgp.conf`](../unifi/bgp.conf)) and key inter-VLAN firewall rules (IoT -> Kubernetes Mosquitto MQTT and AdGuard DNS, followed by IoT -> Kubernetes default drop).

## Security & Secret Handling

- **Zero plaintext secrets or private domains in Git.** Copy `terraform.tfvars.example` to a gitignored `terraform.tfvars` locally (or pass `TF_VAR_*`).
- **1Password credential injection:** Run plans and applies through `op run` using the stack's `secrets.env.tpl` file (`op://Kubernetes/...` references only):

```bash
cd opentofu/cloudflare
op run --env-file=secrets.env.tpl -- tofu init
op run --env-file=secrets.env.tpl -- tofu plan
```

```bash
cd opentofu/unifi
op run --env-file=secrets.env.tpl -- tofu init
op run --env-file=secrets.env.tpl -- tofu plan
```

## Importing Existing Live Rules Before First Apply

Live Cloudflare WAF/DNSSEC rules and UniFi BGP/firewall rules currently exist outside OpenTofu state. **Always import existing live resources before running `tofu apply`** so existing rules are adopted rather than duplicated or overwritten:

1. Inspect live resource IDs (Cloudflare dashboard/API or UniFi Network API).
2. Copy the relevant `import {}` blocks from `imports.tf.example` into a local `imports.tf` (or run `tofu import`).
3. Run `op run --env-file=secrets.env.tpl -- tofu plan` and confirm the diff is clean and non-destructive.
4. **Owner approval required:** Never run `tofu apply` against live Cloudflare or UniFi controllers unattended. Confirm the plan with the owner before applying.

## Offline Validation (CI)

`.github/workflows/opentofu-validate.yaml` runs `tofu fmt -check -recursive opentofu` and `tofu init -backend=false && tofu validate` across every stack on pull requests touching `opentofu/` or `unifi/`, with no credentials and no live API calls.
