# AGENTS.md

This file provides guidance to All Agents when working with code in this repository.

## Project Overview

This is a GitOps-managed home Kubernetes cluster using FluxCD and Talos Linux. Runtime application secrets normally come from 1Password via External Secrets (`op-secret-store`). SOPS is still used for Flux cluster variables, Talos/bootstrap secrets, and existing SOPS-managed resources.

## Common Commands

```bash
# List all available tasks
task

# Apply a Flux Kustomization manually
task kubernetes:apply-ks cluster=main path=<category>/<app>

# Browse a PVC interactively
task kubernetes:browse-pvc ns=<namespace> claim=<pvc-name>

# Delete failed/evicted pods
task kubernetes:delete-failed-pods

# Sync ExternalSecrets
task kubernetes:sync-secrets ns=<namespace> secret=<name>

# Validate a GitOps app without applying it
task kubernetes:validate-app app=<category>/<app>

# Run focused schema validation on YAML files or directories
task kubernetes:validate-yaml path=<path>

# Resolve a mutable image tag to an immutable digest reference
task kubernetes:pin-image image=docker.io/library/nginx:latest

# Check effective workload images for missing digest pins
task kubernetes:check-image-pins

# Resolve the image and record explicit health, storage, database, and auth decisions first
task kubernetes:preflight-new-app app=tools/example args="--image docker.io/library/nginx:latest --port 8080 --no-health-endpoint --persistence none --database none --auth internal"

# Scaffold from the pinned image and probe decision returned by the preflight
task kubernetes:new-app category=tools app=example args="--image docker.io/library/nginx:latest@sha256:<resolved-digest> --port 8080 --no-health-endpoint --internal"


# Follow updated PR heads, enforce approval gates, wrap live merges with maintenance + rollout verification
task github:deliver-pr pr=<number> args="--merge"

# Verify exact-revision Flux convergence, workloads, and pod health for a merge commit
task kubernetes:verify-rollout commit=<40-hex-merge-sha>

# Watch Flux converge a single app (pass commit=<merge-sha> after merge)
task kubernetes:reconcile-app app=tools/searxng commit=<40-hex-merge-sha>

# Start a verified, bounded Alertmanager silence. Routine app deployments and
# internal cluster work stay off the public status page.
export MAINTENANCE_KUBECONFIG="$HOME/.kube/config"
scripts/cluster-maintenance begin \
  --reason "planned cluster maintenance" --duration 4h

# Add --public-status only when user-visible service impact is expected.
# That opt-in requires STATUS_API_KEY from the TheZoo Status item in 1Password.
export STATUS_API_URL="https://status.thezoo.house"
scripts/cluster-maintenance begin \
  --reason "planned public service interruption" --duration 4h --public-status

# Admit an exact unsilenced persistent baseline while still failing closed on
# every other warning or critical alert (persistent silenced baselines live in
# kubernetes/apps/observability/silence-operator/silences/).
scripts/cluster-maintenance begin \
  --reason "planned cluster maintenance" --duration 4h \
  --allow-active-alert \
  alertname=SmartDeviceInterfaceSlow,kubernetes_node=k8s-rhea,device=sda

# Renew, inspect, or end the exact silence returned by begin
scripts/cluster-maintenance renew --id <silence-id> --duration 4h
scripts/cluster-maintenance status --id <silence-id>
scripts/cluster-maintenance end --id <silence-id>

```

## Architecture

### Directory Structure

- `kubernetes/apps/<category>/<app>/` - Application deployments organized by category (arrs, media, observability, etc.)
- `kubernetes/flux/` - Flux configuration, repositories, and cluster variables
- `kubernetes/templates/` - Reusable templates referenced by app kustomizations
- `kubernetes/bootstrap/` - Initial cluster bootstrap resources
- `talos/` - Talos Linux cluster configuration (`cluster.yaml`, `schematic.yaml`, Jinja templates, per-node configs, secrets)
- `.taskfiles/` - Task automation scripts

### Flux GitOps Flow

1. `kubernetes/flux/apps.yaml` is the root Kustomization that applies everything under `kubernetes/apps/`
2. It enables SOPS decryption via `sops-age` secret
3. Variable substitution from: `cluster-settings` (ConfigMap), `cluster-secrets` (Secret), `cluster-ipam` (ConfigMap), `volsync-schedules` (ConfigMap)
4. Child Kustomizations inherit decryption and substitution unless labeled `substitution.flux.home.arpa/disabled: "true"`

### App Layout Pattern

Each app follows: `kubernetes/apps/<category>/<app>/app/`
- `kustomization.yaml` - References resources and templates
- `helmrelease.yaml` - HelmRelease with chart configuration
- `externalsecret.yaml` - Runtime app secrets from 1Password via External Secrets when needed
- `*.sops.yaml` - Only for Flux/Talos/bootstrap secrets or existing areas that intentionally use SOPS directly

### App Category Placement

- `tools` - agent/admin/operator utilities and small cluster helper UIs
- `services` - user-facing internal apps that do not fit a narrower domain
- `network` - ingress, DNS, routing, SMTP, tunnels, network controllers
- `database` - database operators, shared datastores, caches, and database cluster resources
- `observability` - monitoring, alerting, logging, dashboards, status checks
- `media` - media library, playback, download, or metadata apps
- `arrs` - Arr-stack apps and download automation
- `games` - game servers and game-specific routers
- `security` - identity, auth, policy, and security services

Intentional legacy placements (keep in place; do not relocate live workloads during routine changes):

- `volsync-system/snapshot-controller` - CSI `VolumeSnapshot` controller kept in the legacy `volsync-system` namespace after VolSync's retirement
- `adguard-home` - DNS server in its own top-level `adguard-home` namespace rather than `network` (referenced by Cilium BGP advertisement, Envoy Gateway certificate reflection, and Kopiur policies)
- `tools/reflector` - cluster-wide Secret/ConfigMap reflector controller kept in `tools`
- `tools/garage` - external Garage S3/admin `Service`/`EndpointSlice`/`HTTPRoute` proxy resources kept in `tools`

## Tooling and Python

- Use the tools declared in `.mise.toml` for this repo: `kubectl`, `sops`, `age`, `task`, `flux2`, `minijinja-cli`, `talosctl`, `krew`, Renovate, `yayamlls`, `lefthook`, and Python.
- Repo-managed Git pre-commit hooks are configured in `.lefthook.toml` and installed automatically outside CI by Mise's `postinstall` hook (`lefthook install`). Run `lefthook run pre-commit --all-files` to check the full repository manually. Hooks run fast staged-file validators non-interactively; set `LEFTHOOK=0` only when committing from an environment without the pinned Mise tools on `PATH`.
- Python is pinned through Mise for standard-library-only validation helpers. The repository does not declare third-party Python dependencies such as PyYAML.
- For YAML inspection and transformation, prefer `yq`, `kubectl kustomize`, `helm template`, and the scripts under `scripts/`.
- Use `scripts/validate-yaml <path>` for focused schema validation. It runs `yayamlls validate`; `yayamlls` without a subcommand is a language server that waits on stdin and never exits. It does not format YAML; preserve the repository's existing YAML style when editing.
- If a helper script uses Python, keep it Python standard-library only unless a Python environment and dependency file are added deliberately.
- Do not install Python packages globally/Homebrew just to inspect YAML. If a one-off Python dependency is unavoidable, use an isolated temporary environment and do not make it part of the repo workflow without adding explicit project config.

## YAML Conventions

### Schema Headers (required first line)
```yaml
# HelmRelease
# yaml-language-server: $schema=https://k8s-schemas.pages.dev/helm.toolkit.fluxcd.io/helmrelease_v2.json

# Flux Kustomization
# yaml-language-server: $schema=https://k8s-schemas.pages.dev/kustomize.toolkit.fluxcd.io/kustomization_v1.json

# Plain kustomization.yaml
# yaml-language-server: $schema=https://json.schemastore.org/kustomization
```

### HelmRelease Defaults
- `spec.interval: 10m`
- `spec.install.remediation.retries: 3`
- `spec.upgrade.cleanupOnFail: true`
- `spec.upgrade.remediation.strategy: rollback`, `retries: 3`
- Skip CRD management unless chart requires it

### Style
- 2-space indentation, no tabs
- Top-level key order: `apiVersion`, `kind`, `metadata`, `spec`
- Use YAML anchors for repeated values (`&probes`, `&cephBucket`)
- Variable substitution uses `${VAR_NAME}` syntax (processed by Flux postBuild)
- End files with single newline

## Secrets Management

- Runtime app secrets should use 1Password plus External Secrets by default:
  - Create or update an item in the `Kubernetes` vault.
  - Add an `ExternalSecret` using `secretStoreRef.kind: ClusterSecretStore` and `secretStoreRef.name: op-secret-store`.
  - Target the app secret as `<app>-secret` unless the chart expects a different name.
  - Consume the generated Secret with `envFrom.secretRef`, explicit env refs, or `valuesFrom` as appropriate.
- Use SOPS (`*.sops.yaml`) for Flux cluster variables, Talos/bootstrap secrets, and existing SOPS-managed resources, not as the default for new app runtime secrets.
- Never commit plaintext secrets.

## Shared Data Services

Prefer existing shared data platforms before adding embedded sidecars or app-local singleton databases.

### PostgreSQL

- Use the existing CloudNativePG/Postgres 17 service for Postgres-compatible apps.
- Default app connection host: `postgres17-pooler.database.svc.cluster.local`.
- Direct writer host is available as `postgres17-rw.database.svc.cluster.local` when an app requires direct session behavior that the pooler breaks.
- Initialize app databases/users through GitOps-owned init resources or established app patterns, not manual psql mutations.
- Store app DB credentials in 1Password and surface them with `ExternalSecret` via `op-secret-store`.
- Common env pattern:
  - `DATABASE_URL=postgresql://...@postgres17-pooler.database.svc.cluster.local:5432/<db>`
  - `INIT_POSTGRES_HOST=postgres17-pooler.database.svc.cluster.local`
  - `INIT_POSTGRES_DBNAME`, `INIT_POSTGRES_USER`, `INIT_POSTGRES_PASS`, `INIT_POSTGRES_SUPER_PASS`

### MariaDB/MySQL

- No shared MariaDB/MySQL service is deployed in `database`; prefer shared CloudNativePG/PostgreSQL 17 for relational databases whenever an app supports PostgreSQL.
- If a small app strictly requires MariaDB/MySQL and cannot use PostgreSQL, an embedded same-pod sidecar on `ceph-block` storage is an explicit exception that must be documented along with its backup contract.
- Documented legacy exception: `media/grimmory` runs an embedded `linuxserver/mariadb` sidecar on its `ceph-block` config PVC, backed up via its logical runtime capture contract (`kubernetes/apps/media/grimmory/app/backup.sh`).

### Redis-compatible cache/queue

- Use shared Dragonfly for Redis-compatible needs unless isolation requires otherwise.
- In-cluster URL pattern: `redis://dragonfly.database.svc.cluster.local:6379/<db>`.
- If a workload in another namespace uses Dragonfly and network policy is enforced, update the Dragonfly client NetworkPolicy in GitOps before rollout.

### Object storage

- Prefer existing Rook-Ceph object storage/RGW patterns for S3-compatible needs.
- Keep browser-facing presigned URLs on a hostname the browser can reach, not an in-cluster service DNS name.
- Store S3 credentials in 1Password and expose through `ExternalSecret`.

## ARC Runner Capacity

`ghar-set-zoo` and `ghar-set-maudecode` must keep `maxRunners` at least 8.
Keep `minRunners: 0`.
Never lower these maximums, serialize workflows, cancel legitimate queued jobs,
or throttle job producers as a workaround for disk saturation. Diagnose and
repair the storage, I/O path, or demonstrated workload defect instead. Only an
explicit owner instruction may change this capacity requirement.

## Talos Configuration

- Cluster metadata and versions: `talos/cluster.yaml`
- Image Factory schematic: `talos/schematic.yaml` (ID derived via `scripts/talos-schematic-id` / `task talos:schematic-id`)
- Native multi-document templates: `talos/cluster.yaml.j2`, `talos/controlplane.yaml.j2`, `talos/worker.yaml.j2`
- Per-node native patches: `talos/nodes/<hostname>.yaml`
- Rendered per-node configs (gitignored): `talos/clusterconfig/`
- Bootstrap Helmfile topology & template: `talos/bootstrap-releases.yaml`, `talos/helmfile.yaml.gotmpl` (chart OCI URLs, versions, and shared values derived from `kubernetes/apps/` via `scripts/talos-render-helmfile` / `task talos:render-helmfile`)
- Encrypted secrets: `talos/talsecret.sops.yaml`, `talos/patches/global/ghcr-auth.sops.yaml`

## Unattended Ticket Delivery & Safety Contract

Read `docs/agent-operations.md` before executing unattended or live-affecting tickets.
All non-destructive GitOps changes for an assigned ticket or Forge run are **pre-authorized for unattended delivery** through `scripts/pr-deliver <pr> --merge` — do not pause to ask the owner for merge permission on non-destructive workload or platform PRs. When another window, an unrelated alert, a regression or a hung app is in the way, act on the table in `docs/agent-operations.md` under "Decide these yourself" instead of asking.

- **Maintenance scoping & approval gates (`scripts/lib/rollout_scope.py`):**
  - Non-live changes (`docs/`, `scripts/`, `.github/`, `.taskfiles/`, `AGENTS.md`, or `talos/`-only Git patches not applied by Flux) need no Flux maintenance window or rollout wait.
  - Ordinary workload apps (`kubernetes/apps/{arrs,games,home-assistant,iot,media,services,tools}/<app>/...`) automatically run under a bounded 30-minute **namespace-scoped** maintenance window (`--scope-file`).
  - Platform and shared GitOps changes (`database`, `network`, `rook-ceph`, `security`, `flux-system`, `kube-system`, `observability`, `external-secrets`, `actions-runner-system`, `kubernetes/flux/`, `kubernetes/templates/`, `kubernetes/components/`, `namespace.yaml`, etc.) are pre-authorized and automatically run under a bounded 30-minute **cluster-wide** maintenance window.
  - **Only destructive data-loss or host-mutating operations require explicit owner approval:** diffs removing `kustomize.toolkit.fluxcd.io/prune: disabled` or stateful/backup resource kinds (`PersistentVolumeClaim`, `ObjectBucketClaim`, `ReplicationSource`, `BackupPolicy`, `Database`, `MariaDB`) fail closed in `scripts/pr-deliver` until the owner approves and `--approve-destructive` is passed; node reboots and other live node changes also require explicit owner approval. A `task talos:apply` whose dry run shows no reboot does not: apply it one node at a time as `docs/agent-operations.md` describes.
- **No async auto-merge on live PRs:** Never use `gh pr merge --auto` or `scripts/pr-deliver --auto` for PRs touching `kubernetes/`.
- **Merging is not completion:** Do not close a tracker ticket or end the merge turn until `scripts/pr-deliver <pr> --merge` (or `scripts/verify-rollout --commit <merge-sha>` plus `scripts/cluster-maintenance end`) proves exact-revision Flux convergence, healthy child workloads, no alert caused by the PR, and any required functional check.

## Cluster Maintenance Windows

Any planned operation that can roll, drain, reboot, reconcile, or otherwise disrupt
live cluster resources must create a bounded maintenance silence immediately before
the first live mutation. Use `scripts/cluster-maintenance begin` (or let
`scripts/pr-deliver <pr> --merge` manage the full begin/renew/end lifecycle for PR merges); do not construct
ad hoc Alertmanager payloads. For unattended and concurrent runs, use a 30-minute lease
(`--duration 30m`), an isolated per-PR `MAINTENANCE_STATE_FILE`, repeatable
`--kustomization <name>` targets (taken from `discover_kustomization_targets`), and
`--scope-file` when work is confined to ordinary workload namespaces (leaving unrelated
workload alerts visible while keeping silence matchers unchanged). Windows with
recorded Kustomizations run concurrently when they share no Kustomization and neither
targets an exclusive system (`rook-ceph`, `cilium`, `cloudnative-pg`, `flux-operator`,
`flux-instance`, or `kubernetes/flux/` — defined in `EXCLUSIVE_KUSTOMIZATIONS` in
`scripts/lib/rollout_scope.py`). Windows with no recorded Kustomizations keep the
legacy concurrency rules. Use `--recover-active-alert` + `--recovery-plan`, `repair`,
and manual `--independent-silence` (for unrecorded windows only) per
`scripts/cluster-maintenance --help`. The helper coordinates concurrent starts with a
continuously renewed Kubernetes Lease, then releases it through resource-versioned
expiration so an earlier operator cannot delete a successor's lock. Release failures
warn without hiding an already verified silence ID, and the Lease ages out safely.
`begin` exits with code `4` on a conflicting active maintenance window so callers can
queue and wait, while failing immediately with code `1` when Alertmanager HA is not
ready, a blocking warning or critical alert already exists, or both concrete
Alertmanager pods do not report the same active silence and expected alert coverage.
When non-exclusive target Kustomizations are recorded, `begin` stores active warning
and critical alerts (`activeAlertsAtBegin`, keyed without `severity`) in the window's
state and opens past alerts that do not belong to any target Kustomization's inventory
(reporting them in output); an active alert that does belong to a target Kustomization
(its inventory objects, Helm-managed workloads/claims/Pods, or a workloadless alert in
a target namespace) still blocks `begin` unless explicitly admitted with
`--allow-active-alert` or `--recover-active-alert`. Exclusive windows (`rook-ceph`,
`cilium`, `cloudnative-pg`, `flux-operator`, `flux-instance`, `cluster`) and windows
without recorded Kustomizations keep full-cluster alert checks on both `begin` and
`end`. Persistent known hardware baselines (such as
`alertname=SmartDeviceInterfaceSlow,kubernetes_node=k8s-rhea,device=sda`) are managed
declaratively in Git as `observability.giantswarm.io/v1alpha2` `Silence` CRs under
`kubernetes/apps/observability/silence-operator/silences/` via `silence-operator`. For
any unsilenced baseline that must remain visible, a repeatable exact
`--allow-active-alert` selector containing `alertname` plus at least one scoping label
may be passed as an admission-only exception that verifies the alert's identity and
continues to reject every additional blocking warning or critical alert.

A failing backup never holds up a window or a PR. Admission and `end` ignore Kopiur's
backup, repository and snapshot alerts (every `Kopiur*` alert except
`KopiurRestoreFailed`), `KubeJobFailed`/`KubeJobNotCompleted` for a Job labelled
`app.kubernetes.io/managed-by=kopiur`, and any alert labelled
`application_name=barman_cloud_backup`, such as the `LongRunningTransaction` a running
CNPG barman backup raises. Automation that must
never be blocked, such as the Renovate fast lane (`docs/renovate-fast-updates.md`),
uses `begin --force`: the window opens even while another window is open or
warning/critical alerts are active, and its `end` never waits for alerts to clear.
`--force` cannot be combined with baselines, recovery or independent windows.

The standard matcher covers normal named alerts but deliberately excludes `Watchdog`
and `InfoInhibitor`, preserving the dead-man heartbeat and null-routed helper path.
It also excludes every `Kopiur*` alert, `KubeJobFailed`, `KubeJobNotCompleted` and every
`application_name=barman_cloud_backup` alert, so a backup alert stays visible through a
window. A silence cannot tell a Kopiur Job from another Job, so no Job failure is
silenced; one that is not Kopiur's still blocks admission and `end`.
The default window is four hours and the hard maximum is 24 hours. Routine `begin`
creates only the Alertmanager silence. Do not publish internal implementation work,
new app deployments, rehearsals, or changes with no expected user-visible impact.
Add `--public-status` only when users are expected to see an outage or degraded
service; that opt-in requires `STATUS_API_KEY` and creates an identified maintenance
incident before the silence. The helper atomically persists its state under
`~/.local/state/home-k8s/cluster-maintenance.json` (override with
`MAINTENANCE_STATE_FILE`). For a public window, if either side fails, it compensates
the side that already succeeded. Renew only the returned silence ID. Call `end` only after the merged
revision, Flux/Tuppr convergence, affected workloads, cluster health, and
component-relevant routes or APIs are verified. For non-exclusive windows with recorded
Kustomizations, `end` refuses only when a new warning or critical alert (not present in
`activeAlertsAtBegin`, compared without `severity` so escalations of pre-existing alerts
are not counted as new) belongs to a target Kustomization's inventory (including
Helm-managed workloads, claims, and Pods) or to a target namespace without naming a
workload, or when a `--recover-active-alert` incident has not cleared; it reports every
other remaining or new alert in output and closes the silence. Exclusive windows and
windows without recorded Kustomizations continue to refuse `end` while any unexpected
warning or critical alert remains. It expires the silence before resolving an attached
notice. A failed rollout keeps the window
active only while a protected GitOps rollback is being executed and verified. If the
operator dies, the finite Alertmanager expiry restores alerting automatically while
the persisted state preserves any public notice for explicit resolution.

Run `scripts/cluster-maintenance probe` to exercise Alertmanager's create/read/delete
lifecycle with a unique, preflighted alert name. The probe rejects any collision,
verifies both members, and expires itself in cleanup even when verification fails.

## Network Policies (Cilium)

Do not enable cluster-wide `policyAuditMode: true` on Cilium; it disables
enforcement for existing network policies across the cluster.

### Opt-in cluster-wide egress labels

`kubernetes/apps/kube-system/cilium/config/` defines opt-in
`CiliumClusterwideNetworkPolicy` rules selected by pod labels under
`egress.policy.home.arpa/*`. Existing workloads are unaffected until labeled.
Each label enables egress default-deny (`enableDefaultDeny.egress: true`,
`ingress: false`) and composes additively with other labels and app-local
`CiliumNetworkPolicy` rules:

- `egress.policy.home.arpa/dns: "true"` (`allow-dns-egress`) — allow UDP/TCP 53 to `kube-system` CoreDNS (`k8s-app: kube-dns`).
- `egress.policy.home.arpa/internet: "true"` (`allow-internet-egress`) — allow public WAN egress (`0.0.0.0/0` excluding `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, and `169.254.0.0/16`).
- `egress.policy.home.arpa/kube-api: "true"` (`allow-kube-api-egress`) — allow TCP 6443 to entity `kube-apiserver`.
- `egress.policy.home.arpa/block-all: "true"` (`block-all-egress`) — enable egress default-deny with no egress allow rules so only explicitly permitted additive egress (or none) leaves the pod.

### Opt-in namespace default-deny component

`kubernetes/components/network-policy/` is a reusable Kustomize `Component`
that installs four namespace-scoped `CiliumNetworkPolicy` resources:

- `namespace-default-deny` — default-deny all ingress and egress for every pod in the namespace (`endpointSelector: {}`).
- `allow-coredns-egress` — allow UDP/TCP 53 to CoreDNS for all pods in the namespace.
- `allow-observability-scrape` — allow metrics scraping from `observability` Prometheus (`kube-prometheus-stack`) and VictoriaMetrics (`victoria-metrics-ha`).
- `allow-kopiur-mover` — allow Kopiur jobs (`app.kubernetes.io/managed-by: kopiur`) to reach `kube-apiserver` (TCP/6443), the NAS SMB repository (`${IPAM_IP_NFS}/32` TCP/445), and Cloudflare R2 over public HTTPS (TCP/443).

Include `../../../../components/network-policy` at most once per namespace (in
the primary app Kustomization for a single-app namespace such as
`external-secrets`, or in a dedicated namespace-level Kustomization for
multi-app namespaces only after every workload in that namespace has its
explicit allow policies in place). Pair it with app-specific
`CiliumNetworkPolicy` manifests (or `egress.policy.home.arpa/*` pod labels)
for workload ingress and egress.

## App-Template (bjw-s) Pattern

When using `app-template` charts:
- Use `controllers` with per-controller containers, probes (anchor `&probes`), and restrictive `securityContext`
- `defaultPodOptions.securityContext`: `runAsNonRoot`, `runAsUser`, `runAsGroup`, `fsGroup`, `seccompProfile: RuntimeDefault`
- Routing: Expose HTTP apps with Envoy Gateway `HTTPRoute` manifests (`gateway.networking.k8s.io/v1`, never `networking.k8s.io/v1` `Ingress`) targeting `envoy-internal` or `envoy-external` in the `network` namespace (`sectionName: https`)
- LoadBalancers: Use Cilium annotation `lbipam.cilium.io/ips: "${IPAM_IP_*}"`

## OCI Helm Chart Sources

Use an app-local `OCIRepository` plus same-namespace
`HelmRelease.spec.chartRef` whenever upstream publishes the exact chart through
a reliable public OCI registry. The source and release use the app name, and
the OCI source must select the Helm chart content layer:

```yaml
spec:
  layerSelector:
    mediaType: application/vnd.cncf.helm.chart.content.v1.tar+gzip
    operation: copy
  ref:
    tag: 1.2.3
  url: oci://registry.example/charts/example
```

Treat HTTP HelmRepository-to-OCIRepository conversion as a source-only
handoff, never as a chart upgrade:

- Add and reconcile the OCIRepository before changing the HelmRelease.
- Preserve the exact chart version, release identity, values, strategies,
  hooks, post-renderers, target namespace, and every non-source field.
- Keep the shared HelmRepository through the observation and rollback window.
- Run `scripts/check-oci-source-handoffs <base-git-revision>` before commit.
  The guard requires matching source versions, no non-source HelmRelease
  changes, the app-local OCI house pattern, and byte-identical HTTP and OCI
  chart packages by default. For an explicitly approved rollout-bearing
  migration, annotate the OCIRepository with
  `oci.home.arpa/allow-rollout: "true"`; this is required for OCI-backed
  HelmRepository conversions and exact-version package mismatches.
- Unless a rollout is explicitly approved, require no rendered workload
  change, pod restart, resource replacement, delete/prune operation, or
  application downtime. An approved rollout still preserves chart versions,
  release identity, Services, PVCs, data, and every non-source HelmRelease
  field.
- Keep HTTP HelmRepository sources when upstream has no reliable exact OCI
  publication, and document that exception rather than creating a mirror by
  default.
- Do not treat an OCI-backed `HelmRepository` to `OCIRepository` conversion as
  source-only. Flux decorates OCIRepository chart versions with OCI digest build
  metadata, which can change templates that reference `.Chart.Version` and roll
  workloads even when the chart archive is identical. Leave these releases on
  the OCI HelmRepository abstraction unless a separately approved rollout is
  intended and validated.

Firecrawl chart promotion is intentionally separate from Renovate. The private,
signed downstream publisher dispatches `.github/workflows/firecrawl-chart-promotion.yaml`
with an immutable version and digest. That workflow verifies the package and exact
OIDC identity, updates only the OCI tag plus its digest comment, opens a ShamuBot
pull request, and enables automatic merge behind the protected Static Analysis and
Flate checks. A GitHub push webhook then asks Hermes to run
`scripts/verify-firecrawl-live <main-commit>` and close the matching
`firecrawl-promotion` issue only after Flux, Helm, all workloads, the public route,
and shared Dragonfly, PostgreSQL, and RabbitMQ connections pass.

## New App Validation

Before committing a new or changed app, run:

```bash
scripts/validate-app <category>/<app>
# or
task kubernetes:validate-app app=<category>/<app>
```

This renders the app kustomization, derives its effective namespace from the owning Flux Kustomization, server-dry-runs non-Secret manifests, resolves declared HelmRepository, OCI-backed HelmRepository, GitRepository, and same-namespace OCIRepository `chartRef` sources, merges ConfigMap and Secret `valuesFrom` inputs in Flux order, renders HelmReleases with common Flux substitutions, rejects malformed chart documents, checks effective PodSpec images for immutable digests and approved registries, and server-dry-runs the rendered chart output plus one Pod per workload. The Pod dry-run is the only check before merge that applies the live Kyverno policies, so run `scripts/validate-app` without `--offline` before opening a PR that changes a workload. A policy changed in the same PR is not live yet, so it is not covered. Raw Secret manifests are skipped during local dry-run because SOPS material may only be available to Flux. Use `scripts/validate-app --offline <category>/<app>` for credential-free rendering; required `valuesFrom` resources must then be present in the rendered app context.

Repository-wide image validation uses both `scripts/check-image-pins kubernetes/apps` for rendered Kustomize workloads and `scripts/check-helmrelease-images` for Helm-rendered workloads. The Helm check freezes existing legacy tag-only chart defaults in `scripts/helm-image-pin-baseline.txt`; new entries should be digest-pinned rather than added to the baseline. Offline render gaps must be explicit and reasoned in `scripts/helm-image-validation-skips.txt`.

For public images, pin mutable tags before committing:

```bash
scripts/pin-image docker.io/searxng/searxng:latest
# or
task kubernetes:pin-image image=docker.io/searxng/searxng:latest
```

Before scaffolding a new standard app-template app, make the runtime contract explicit and resolve the mutable image to an immutable digest:

```bash
scripts/preflight-new-app tools/example \
  --image docker.io/library/nginx:latest \
  --port 8080 \
  --no-health-endpoint \
  --persistence none \
  --database none \
  --auth internal
```

When upstream source is available, pass `--source <checkout> --strict-evidence` to require source evidence for the declared port, health endpoint, persistence paths, and database choice. The report includes image platforms, entrypoint, command, exposed ports, declared volumes, and environment variable names when `crane` is available. Unknowns are warnings rather than guessed values.

Then scaffold the app with the pinned image returned by the preflight:

```bash
scripts/new-app tools example --image docker.io/library/nginx:latest@sha256:<resolved-digest> --port 8080 --health-path / --internal
# or
task kubernetes:new-app category=tools app=example args="--image docker.io/library/nginx:latest@sha256:<resolved-digest> --port 8080 --health-path / --internal"
```

For focused YAML validation, `scripts/validate-yaml` automatically recognizes a single `kubernetes/apps/<category>/<app>` root and runs the canonical `scripts/validate-app --offline` workflow. This avoids reading whichever Kubernetes context happens to be active. Set `VALIDATE_YAML_APP_MODE=online` only when cluster-backed substitution and server-side dry-run are intentional. Exit code `201` from yayamlls is explained as a schema failure or unsupported schema instead of being returned without context.


For PR delivery, use `scripts/pr-deliver <pr> [--repo owner/name] [--merge]`. It keeps one watcher per repository/PR, follows a changed head SHA instead of reporting stale checks, gates destructive storage/backup/prune-protection removals (`--approve-destructive`), refuses `--auto` on live Flux PRs, and for live `--merge` automatically opens a bounded 30-minute `cluster-maintenance` window recording target Flux Kustomizations via `--kustomization` (with `--scope-file` for ordinary workload apps and cluster-wide matchers for platform/shared changes, always with an isolated per-PR `MAINTENANCE_STATE_FILE`). Disjoint non-exclusive PRs hold concurrent windows automatically; overlapping or exclusive PRs (`rook-ceph`, `cilium`, `cloudnative-pg`, `flux-operator`, `flux-instance`, `kubernetes/flux/`) wait in FIFO order via lock-backed files under `~/.local/state/home-k8s/delivery-queue/` (ignoring dead processes, re-checking PR head, required checks, and mergeability after waiting, and exiting `4` on `--queue-timeout` before merging while failing immediately with `1` on non-conflict refusals like an unhealthy Alertmanager). After opening the window, it merges with `--match-head-commit`, verifies exact-revision Flux convergence and child workload health via `scripts/verify-rollout --commit <merge-sha>`, and closes the silence through `scripts/cluster-maintenance end` (blocking only on new target-owned or workloadless target-namespace alerts for non-exclusive Kustomization windows while reporting unrelated alerts, and keeping full-cluster alert checks for exclusive or unrecorded windows).

To verify a merged commit directly without forcing Flux reconciliation:

```bash
scripts/verify-rollout --commit <40-hex-merge-sha>
# or
task kubernetes:verify-rollout commit=<40-hex-merge-sha>
# or for a single app:
scripts/reconcile-app --commit <40-hex-merge-sha> tools/searxng
# or
task kubernetes:reconcile-app app=tools/searxng commit=<40-hex-merge-sha>
```

Do not force Flux reconciliation as the default agent workflow. Push Git changes, then watch the existing Flux controllers converge to the exact merge SHA. Manual `flux reconcile ...` is for explicit break-glass/debug use, not normal app rollout.
