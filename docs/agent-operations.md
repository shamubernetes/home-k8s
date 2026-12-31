# Agent Operations Contract

This document defines the safety boundaries, cluster invariants, and mandatory
post-merge verification workflow for unattended and interactive agents working
in `home-k8s`. Every agent handling a ticket here must read this alongside
`AGENTS.md`.

## 1. Environment and Checkout Hygiene

- Verify the repository root (`git rev-parse --show-toplevel`), branch status,
  and active Kubernetes context before running any live cluster command.
- In a linked worktree, Mise points `KUBECONFIG`, `TALOSCONFIG` and
  `SOPS_AGE_KEY_FILE` at the main checkout's files and keeps any value you set
  yourself. Use a single kubeconfig file, never a colon-separated path list,
  and confirm the API server matches the cluster VIP (`10.100.47.10`). Do not
  assume `./.env.local` exists in a fresh worktree.
- Bound any command that could wait forever: `timeout 300 <command>`. A test
  container, a server or a tool that reads stdin blocks the whole run without it.
- Work in an isolated branch or worktree. Never reset, discard, or merge into
  another operator's checkout or claim/end another session's maintenance window.
- Never print kubeconfig contents, tokens, decrypted SOPS manifests, raw Secret
  YAML, or startup logs containing credentials.
- Never commit private home-domain literals to manifests, tests, commit
  messages, or PR text. Use `${HOME_DOMAIN}` in manifests, IPAM variables for
  gateways, and synthetic domains in fixtures.

## 2. Change Classification, Pre-Authorization, and Approval Gates

Merging `kubernetes/` changes to `main` immediately triggers Flux
reconciliation via the cluster GitHub webhook
(`kubernetes/apps/flux-system/webhooks/app/github/receiver.yaml`).

**All non-destructive GitOps PRs for an assigned ticket or Forge run — across
both workload and platform categories — are pre-authorized for unattended
delivery through `scripts/pr-deliver <pr> --merge`.** Do not pause to ask the
owner for merge approval on non-destructive PRs; `scripts/pr-deliver`
automatically selects the right maintenance window scope and verifies the live
rollout.

`scripts/lib/rollout_scope.py` classifies every PR into four tiers enforced by
`scripts/pr-deliver`:

| Tier | Paths / Conditions | Unattended Merge? | Maintenance & Rollout Verification |
| --- | --- | --- | --- |
| **Non-live** | `docs/`, `scripts/`, `.github/`, `.taskfiles/`, `AGENTS.md`, `CLAUDE.md`, `.sops.yaml`, or `talos/`-only Git patches (Flux does not apply `talos/`) | Yes (pre-authorized) | None (no Flux rollout; apply merged `talos/` changes with [the Talos rule](#talos-config-without-a-reboot)) |
| **Workload (namespace-scoped)** | `kubernetes/apps/{arrs,games,home-assistant,iot,media,services,tools}/<app>/...` with no destructive storage/backup/pruning removal | Yes (pre-authorized), via `scripts/pr-deliver <pr> --merge` | Automatic 30m **namespace-scoped** silence (`--scope-file`) + exact-SHA `scripts/verify-rollout` + Alertmanager closure |
| **Platform / shared (cluster-wide)** | Platform categories (`database`, `network`, `rook-ceph`, `security`, `flux-system`, `kube-system`, `observability`, `cert-manager`, `external-secrets`, `kopiur-system`, `volsync-system`, `system-upgrade`, `actions-runner-system`, `kyverno`, `adguard-home`, `op`, `openebs-system`, `renovate`), `kubernetes/bootstrap/`, `kubernetes/flux/`, `kubernetes/components/`, `kubernetes/templates/`, `kubernetes/apps/kustomization.yaml`, `namespace.yaml` (without destructive removals) | Yes (pre-authorized), via `scripts/pr-deliver <pr> --merge` | Automatic 30m **cluster-wide** silence + exact-SHA `scripts/verify-rollout` + Alertmanager closure |
| **Destructive / host-mutating (owner approval required)** | Any diff removing `kustomize.toolkit.fluxcd.io/prune: disabled` or stateful/backup kinds (`PersistentVolumeClaim`, `ObjectBucketClaim`, `ReplicationSource`, `BackupPolicy`, `Database`, `MariaDB`), retiring incumbent backups/volumes before restore proof, or live host mutations other than [a Talos apply without a reboot](#talos-config-without-a-reboot) | **No** — `scripts/pr-deliver` fails closed until owner explicitly approves and `--approve-destructive` is passed | Cluster-wide (or scoped) maintenance + exact-SHA `scripts/verify-rollout` (plus `task talos:diff` / `apply` / `health` for node applies) |

### Decide these yourself

The owner has approved these actions for every assigned ticket. Take them and
record what you did in the ticket.

| Situation | Action |
| --- | --- |
| Another maintenance window is open | `scripts/pr-deliver` records every live PR's Flux Kustomizations (`--kustomization`) and lets disjoint non-exclusive windows run at the same time automatically. When windows share a Kustomization, target an exclusive component (`rook-ceph`, `cilium`, `cloudnative-pg`, `flux-operator`, `flux-instance`, or `kubernetes/flux/`), or meet a manual window with no recorded Kustomizations, `scripts/pr-deliver` waits in FIFO order under `~/.local/state/home-k8s/delivery-queue/` and re-verifies PR head, required checks, and mergeability before merging. If `--queue-timeout` expires (exit code `4`), check the blocking window with `scripts/cluster-maintenance status --id <id>` and rerun once it ends. |
| Your PR caused a regression | Fix it or revert it in a new PR now. The PR that caused a regression owns the fix. |
| Another PR's regression blocks you | Look for an open fix PR or ticket and wait for it. If there is none, file the ticket and deliver the fix. |
| Your ticket needs a small change first | Open it as its own PR, deliver it, then continue. |
| An app your rollout affected hangs | Restart that workload inside your maintenance window and verify that it recovers. |

For non-exclusive windows with recorded Flux Kustomizations, `cluster-maintenance`
opens and closes past alerts that do not belong to the PR's target Kustomizations
and reports them in its output. An alert belongs to a PR when its labels name an
object from a target Kustomization's inventory (including Helm-managed workloads,
claims, and Pods), or when it is in a target namespace and names no workload.
Exclusive windows (`rook-ceph`, `cilium`, `cloudnative-pg`, `flux-operator`,
`flux-instance`, `cluster`) and windows without recorded Kustomizations still
enforce full-cluster alert checks on both `begin` and `end`.

### Talos config without a reboot

Apply merged Talos config without asking when `task talos:diff` reports that the
node needs no reboot:

1. Open a cluster-wide maintenance window with `scripts/cluster-maintenance begin`.
2. Run `task talos:diff` for one node. If it reports a reboot, stop and ask.
3. Run `task --yes talos:apply` for that node with the default `no-reboot` mode.
   It ends with `task talos:health`. Continue only when that passes.
4. Repeat steps 2 and 3 for the next node, then end the window.

### Ask the owner

Use `awaiting-human` only for:

- data loss: anything in the destructive tier above
- node reboots, and any other node change, including `staged` and `try` applies
- a product or scope choice that the ticket, the code and this document leave open

## 3. Mandatory Unattended Delivery and Post-Merge Monitoring

A green PR or completed `gh pr merge` is **never** completion for a live
cluster change. Do not close the tracker ticket or end the merge turn until
live verification and maintenance closure succeed.

1. **Validate all changed roots before pushing:**
   - Run `scripts/validate-app <category>/<app>`
     for every changed app, plus any sibling `prereqs/`, shared-platform roots,
     and parent registration (`kubectl kustomize kubernetes/apps/<category>`).
     Use `--offline` only without cluster access: it skips the Pod dry-run that
     catches Kyverno rejections before merge.
   - Check split-PR boundaries:
     `git diff --cached --name-only | scripts/talos-image-gate-scope`. Keep
     privileged CI, verifier, policy, runner, and Talos changes in separate PRs
     from application changes.
2. **Never use async auto-merge for live Flux PRs:**
   - Do not use `gh pr merge --auto` or `scripts/pr-deliver --auto` on any PR
     touching `kubernetes/`. Merging asynchronously skips maintenance
     admission and post-merge rollout verification.
3. **Deliver live PRs through `scripts/pr-deliver <pr> --merge`:**
   - Watches required checks on the exact head SHA (discarding stale runs if
     the head moves).
   - Blocks only destructive storage/backup/prune-protection removals unless
     `--approve-destructive` is explicitly passed; non-destructive workload and
     platform PRs proceed automatically.
   - Opens an owned, bounded **30-minute** Alertmanager HA silence via
     `scripts/cluster-maintenance begin` using an isolated per-PR state file
     (`~/.local/state/home-k8s/pr-<number>-maintenance.json`), recording the
     PR's target Flux Kustomizations (`--kustomization`) while keeping silence
     matchers namespace-scoped (`--scope-file`) for ordinary workloads and
     cluster-wide for platform/shared changes. Disjoint non-exclusive PR
     windows open concurrently without `--independent-silence`. On a conflict
     (exit code `4` from `cluster-maintenance begin` due to a shared
     Kustomization, an exclusive target in `rook-ceph`/`cilium`/`cloudnative-pg`/
     `flux-operator`/`flux-instance`/`kubernetes/flux/`, or a manual window
     without recorded Kustomizations), `scripts/pr-deliver` waits in a local
     lock-backed FIFO queue under `~/.local/state/home-k8s/delivery-queue/`,
     ignores stale entries whose owning process died, re-verifies PR head,
     required checks, and mergeability before opening a window, and exits with
     code `4` if `--queue-timeout` (default `1800`s) expires before anything is
     merged. Non-conflict refusals (such as an unhealthy Alertmanager HA
     cluster) still fail immediately with exit code `1`.
   - Merges with `--squash --match-head-commit <verified-sha>` and captures the
     exact 40-character `mergeCommit.oid`.
   - Runs `scripts/verify-rollout --commit <merge-sha>` to prove:
     - `GitRepository/home-kubernetes` and every affected `Kustomization`
       report `Ready=True` at current `observedGeneration` and a
       `lastAppliedRevision` matching `<merge-sha>` (or a proven Git descendant).
     - Every `ExternalSecret`, `OCIRepository`, `HelmRelease`, `HTTPRoute`,
       `Deployment`, `StatefulSet`, `DaemonSet`, `Job`, CNPG `Cluster`/`Pooler`,
       `Dragonfly`, and `RabbitmqCluster` in the Kustomization inventory (and
       Helm-managed workloads) converged cleanly with no `CrashLoopBackOff`,
       `ImagePullBackOff`, `ErrImagePull`, or container config errors.
     - Renews the owned silence automatically if 10 minutes or less remain while
       convergence continues.
   - Closes the silence via `scripts/cluster-maintenance end --id <silence-id>`.
     For non-exclusive windows with recorded Kustomizations, `begin` records
     active warning/critical alerts in the window state and opens past alerts
     that do not belong to the PR's target Kustomization inventory (naming them
     in output), while `end` refuses only for new alerts that belong to a target
     Kustomization's inventory (including Helm-managed workloads, claims, and
     Pods) or to a target namespace without naming a workload. Alerts are
     compared by identifying labels without `severity`, so an escalation of an
     already-active alert is not counted as new; every other remaining or new
     alert is printed as a report when the window closes. Exclusive windows and
     windows without recorded Kustomizations keep full-cluster checks on both
     `begin` and `end`.
4. **Confirm functional health beyond Ready:**
   - After `scripts/pr-deliver --merge` succeeds, run the ticket's concrete
     functional check (HTTP/API response identity, DB/cache/MQ connectivity,
     DNS, or route check). An HTTP 200 after an SSO redirect proves auth
     redirection, not application health.
5. **Failure and rollback behavior:**
   - If `scripts/verify-rollout` fails or times out, or if
     `scripts/cluster-maintenance end` refuses because of an alert raised by
     the PR (or a cluster-wide alert on an exclusive window):
     - **Do not** force-delete the silence, edit the state file, or mark the
       ticket done.
     - Keep the bounded 30-minute silence active only while executing a
       verified GitOps rollback, or stop renewals so it expires cleanly and
       alerts return.
     - Report the exact failing stage, merge SHA, silence ID, expiry, and state
       file path.

## 4. Cluster Topology and Critical Invariants

Confirm live state before mutating, as manifests are the source of truth:

- **Platform:** Talos Linux, FluxCD, Cilium CNI (L2 announcements + BGP for
  AdGuard: cluster ASN `65001`, gateway ASN `65000`, peer `10.100.47.1`),
  Rook-Ceph and OpenEBS storage, Envoy Gateway (`envoy-internal` /
  `envoy-external`), Pocket ID OIDC.
- **Network:** API VIP `10.100.47.10`, VLAN 100 `10.100.47.0/24`, pod CIDR
  `10.69.0.0/16`, LoadBalancer pool `10.100.47.200-250`. Control-plane nodes:
  `k8s-oceanus` (`.35`), `k8s-tethys` (`.48`), `k8s-coeus` (`.49`).
- **Stateful, storage, and backup safety:**
  - Preserve Kopiur's no-interruption backup contract: never stop, freeze,
    scale down, restart, or hold application writers merely to scaffold or
    capture backups. Default to daily captures.
  - Keep incumbent VolSync resources, old PVCs, old buckets, and old databases
    through the approved rollback window. Destructive retirement is a separate,
    explicitly approved step after independent native restore acceptance.
  - Migrate one deployable application at a time.
  - Protect data-bearing `ObjectBucketClaim` / storage resources from accidental
    Flux pruning with `kustomize.toolkit.fluxcd.io/prune: disabled` where
    established.
- **Flux and Helm footguns:**
  - Any app with an `ExternalSecret` must include
    `external-secrets-secret-store` in its wrapper `ks.yaml` `spec.dependsOn`.
  - Flux substitutes `${name}` across rendered manifests, including embedded
    scripts in ConfigMaps. Escape runtime interpolation (such as JS template
    literals) as `$${name}` and syntax-check the post-substitution output.
  - Completed `Job` `PodTemplate`s are immutable. Use the reviewed Job-only
    annotation `kustomize.toolkit.fluxcd.io/force: enabled` (never
    Kustomization-wide force) or a reviewed Job rename.
  - Single-file ConfigMap `subPath` mounts do not receive live updates. Use
    `generatorOptions.disableNameSuffixHash: true` or explicit reloader wiring
    when Helm values reference generated ConfigMaps.
  - A retained `image.digest` overrides or masks a changed `image.tag`; always
    verify the rendered effective image reference.
- **Component-specific cautions:**
  - **Descheduler:** `descheduler.alpha.kubernetes.io/evict` is presence-based
    (even `"false"` opts in). Omit the key and use PDBs/priority classes to
    protect workloads.
  - **Pocket ID:** Holds a single-replica database lock. Keep `replicas: 1`,
    `maxUnavailable: 1`, `maxSurge: 0`. In-cluster OIDC clients must resolve
    `https://sso.${HOME_DOMAIN}` via `${IPAM_IP_ENVOY_INTERNAL}` rather than
    Service DNS. Protected routes use Envoy native OIDC with `Accepted=True`.
  - **ARC runners:** `ghar-set-zoo` and `ghar-set-maudecode` must keep
    `maxRunners >= 8` and `minRunners: 0`. Never throttle or lower capacity to
    work around disk or I/O issues.
