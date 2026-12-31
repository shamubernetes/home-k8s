# Sandboxed Container RuntimeClasses (gVisor & Kata Containers)

This runbook documents the Talos system extensions, Kubernetes `RuntimeClass`
resources, automation workload opt-in contract, and live node activation
procedure introduced in K8S-272.

## Talos Schematic & Hardware Verification

`talos/schematic.yaml` includes both official Sidero Labs sandbox extensions
alongside the cluster's Intel hardware firmware extensions:

- `siderolabs/gvisor` (`runsc` and `runsc-kvm` containerd runtime handlers)
- `siderolabs/kata-containers` (`kata` Cloud Hypervisor and `kata-qemu` handlers)

Derived Image Factory schematic ID (`scripts/talos-schematic-id`):

- Active schematic with gVisor + Kata: `78b7c26f8b6144065d77e1f6eac22094a41d5bf4d3d2358550334cb1a1509fca`
- Prior hardware-only schematic (rollback target): `5b3717ebb1bc80ddea39bb8ae3cfd3294bfcfb13e05dcd6f1aa54b8e8f9dbcc1`

All five bare-metal cluster nodes (`k8s-oceanus`, `k8s-tethys`, `k8s-coeus`,
`k8s-chronos`, `k8s-rhea`) expose Intel VT-x (`vmx`) and `/dev/kvm`, so both
`gvisor` (`runsc` / `runsc-kvm`) and `kata` (`kata` / `kata-qemu`) are
supported across the entire fleet.

`talos/cluster.yaml.j2` sets `user.max_user_namespaces: "11255"` under
`machine.sysctls`, which Sidero Labs documents as required for `siderolabs/gvisor`.

## Kubernetes RuntimeClasses

`kubernetes/apps/kube-system/runtimes/app/runtimeclass.yaml` deploys four
`RuntimeClass` resources:

| `RuntimeClass` | containerd handler | Pod overhead (`podFixed`) | Intended use |
| --- | --- | --- | --- |
| `gvisor` | `runsc` | none | Lightweight userspace-kernel sandboxing for automation and agent workloads (Renovate, non-DinD CI jobs, untrusted CLI tools) |
| `gvisor-kvm` | `runsc-kvm` | none | gVisor using the bare-metal KVM platform for lower syscall overhead |
| `kata` | `kata` | `250m` CPU, `130Mi` RAM | Cloud Hypervisor microVM isolation for untrusted workloads needing stronger kernel isolation |
| `kata-qemu` | `kata-qemu` | `250m` CPU, `160Mi` RAM | QEMU microVM isolation exposing `vmx` to the guest when nested virtualization is required |

## Sandboxed Non-DinD ARC Runner Profile

`ghar-set-zoo` and `ghar-set-maudecode` currently run privileged `docker:dind`
sidecars (tracked in K8S-236). Privileged `docker:dind` cannot run inside
gVisor because `dockerd` requires host-kernel overlayfs/cgroup privileges.

For non-DinD workflows (linting, unit tests, static analysis, and rootless or
remote-BuildKit jobs), `docs/runbooks/arc-sandboxed-non-dind-values.yaml`
provides the verified reference `gha-runner-scale-set` Helm values profile:

- Sets `template.spec.runtimeClassName: gvisor`
- Sets `template.spec.automountServiceAccountToken: false`
- Removes the privileged `dind` and `init-dind-externals` initContainers
- Enforces `allowPrivilegeEscalation: false` and `capabilities.drop: [ALL]` on the `runner` container with a digest-pinned image
- Preserves the `AGENTS.md` capacity invariants (`maxRunners: 8`, `minRunners: 0`), `NotIn [k8s-rhea]` scheduling, and `maxSkew: 1` hostname topology spread

`scripts/tests/test-sandbox-runtimes-and-flux-mcp.py` renders this profile
against the exact pinned `gha-runner-scale-set` OCI chart version to guarantee
it stays valid as ARC upgrades.

## Activating the New Schematic on Live Nodes (Owner Approval Required)

Merging `talos/schematic.yaml` and `kubernetes/apps/kube-system/runtimes/` does
not reboot nodes. Do **not** attach `runtimeClassName: gvisor` or `kata` to a
live workload until all target nodes are running the new schematic and have
`user.max_user_namespaces` applied; otherwise kubelet fails pod creation with
`runtime handler "runsc" not found`.

Once the owner authorizes the rolling node upgrade:

1. Open a cluster-wide maintenance window:
   `scripts/cluster-maintenance begin --reason "K8S-272 Talos gVisor/Kata schematic upgrade" --duration 2h`
2. Render the updated machine configs locally (`task talos:render`).
3. For one node at a time (workers first: `k8s-rhea`, `k8s-chronos`; then
   control planes: `k8s-coeus`, `k8s-tethys`, `k8s-oceanus`):
   - Preview the config diff: `task talos:diff node=<ip> config=talos/clusterconfig/titans-<host>.yaml`
   - Upgrade to the new installer image (reboots the node):
     `talosctl upgrade --nodes <ip> --image factory.talos.dev/installer/78b7c26f8b6144065d77e1f6eac22094a41d5bf4d3d2358550334cb1a1509fca:$(yq -r .talosVersion talos/cluster.yaml) --preserve --wait`
   - Apply the rendered machine config (sets `user.max_user_namespaces: "11255"` and persists the installer image):
     `task --yes talos:apply node=<ip> config=talos/clusterconfig/titans-<host>.yaml`
   - Verify `talosctl -n <ip> get extensions` lists `gvisor` and `kata-containers`,
     and confirm `task talos:health node=<ip>` passes (`HEALTH_OK` Ceph, healthy Cilium, all nodes `Ready`).
4. Close the maintenance window with `scripts/cluster-maintenance end --id <silence-id>`.

### Rollback

To revert a node to the prior hardware-only schematic:

```bash
talosctl upgrade --nodes <ip> \
  --image "factory.talos.dev/installer/5b3717ebb1bc80ddea39bb8ae3cfd3294bfcfb13e05dcd6f1aa54b8e8f9dbcc1:$(yq -r .talosVersion talos/cluster.yaml)" \
  --preserve --wait
```
