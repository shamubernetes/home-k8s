# Talos SOPS Patches

`global/ghcr-auth.sops.yaml` remains under `talos/patches/global/` so `.sops.yaml` continues matching its field-level encryption rule (`username` and `password`).

Native Talos machine config templates and per-node documents live in:

- `talos/cluster.yaml` (cluster metadata, versions, and node inventory)
- `talos/schematic.yaml` (Talos Image Factory schematic; ID derived by `scripts/talos-schematic-id`)
- `talos/cluster.yaml.j2`, `talos/controlplane.yaml.j2`, `talos/worker.yaml.j2`
- `talos/nodes/<hostname>.yaml`
