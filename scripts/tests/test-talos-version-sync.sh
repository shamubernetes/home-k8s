#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -rf "${tmp}"' EXIT

cluster="${tmp}/cluster.yaml"
tuppr_talos="${tmp}/talosupgrade.yaml"
tuppr_k8s="${tmp}/kubernetesupgrade.yaml"

# Verify real repository files are synchronized.
/bin/bash "${repo_root}/scripts/check-talos-version-sync" >/dev/null

printf 'talosVersion: v1.2.3\nkubernetesVersion: v1.37.4\n' > "${cluster}"
printf 'spec:\n  talos:\n    version: v1.2.3\n' > "${tuppr_talos}"
printf 'spec:\n  kubernetes:\n    version: v1.37.4\n' > "${tuppr_k8s}"

TALOS_CLUSTER_PATH=${cluster} TUPPR_PATH=${tuppr_talos} KUBERNETES_UPGRADE_PATH=${tuppr_k8s} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" >/dev/null

printf 'talosVersion: "v1.2.3"\nkubernetesVersion: "v1.37.4"\n' > "${cluster}"
printf "spec:\n  talos:\n    version: 'v1.2.3'\n" > "${tuppr_talos}"
printf "spec:\n  kubernetes:\n    version: 'v1.37.4'\n" > "${tuppr_k8s}"
TALOS_CLUSTER_PATH=${cluster} TUPPR_PATH=${tuppr_talos} KUBERNETES_UPGRADE_PATH=${tuppr_k8s} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" >/dev/null

printf "talosVersion: 'v1.2.3'\nkubernetesVersion: 'v1.37.4'\n" > "${cluster}"
printf 'spec:\n  talos:\n    version: "v1.2.3"\n' > "${tuppr_talos}"
printf 'spec:\n  kubernetes:\n    version: "v1.37.4"\n' > "${tuppr_k8s}"
TALOS_CLUSTER_PATH=${cluster} TUPPR_PATH=${tuppr_talos} KUBERNETES_UPGRADE_PATH=${tuppr_k8s} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" >/dev/null

printf 'talosVersion: v1.2.3\nkubernetesVersion: v1.37.4\n' > "${cluster}"
printf 'spec:\n  talos:\n    version: v1.2.4\n' > "${tuppr_talos}"
printf 'spec:\n  kubernetes:\n    version: v1.37.4\n' > "${tuppr_k8s}"
if stderr=$(TALOS_CLUSTER_PATH=${cluster} TUPPR_PATH=${tuppr_talos} KUBERNETES_UPGRADE_PATH=${tuppr_k8s} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" 2>&1 >/dev/null); then
  echo 'mismatched Talos versions were accepted' >&2
  exit 1
fi
case "${stderr}" in
  *'Talos versions are not synchronized'*) ;;
  *)
    printf 'unexpected mismatch error: %s\n' "${stderr}" >&2
    exit 1
    ;;
esac

printf 'talosVersion: v1.2.3\nkubernetesVersion: v1.37.4\n' > "${cluster}"
printf 'spec:\n  talos:\n    version: v1.2.3\n' > "${tuppr_talos}"
printf 'spec:\n  kubernetes:\n    version: v1.37.5\n' > "${tuppr_k8s}"
if stderr=$(TALOS_CLUSTER_PATH=${cluster} TUPPR_PATH=${tuppr_talos} KUBERNETES_UPGRADE_PATH=${tuppr_k8s} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" 2>&1 >/dev/null); then
  echo 'mismatched Kubernetes versions were accepted' >&2
  exit 1
fi
case "${stderr}" in
  *'Kubernetes versions are not synchronized'*) ;;
  *)
    printf 'unexpected k8s mismatch error: %s\n' "${stderr}" >&2
    exit 1
    ;;
esac

printf 'spec:\n  talos:\n    version: v1.2.3\n' > "${tuppr_talos}"
printf 'spec:\n  kubernetes:\n    version: v1.37.4\n' > "${tuppr_k8s}"
printf 'talosVersion: v1.2.3\ntalosVersion: v1.2.3\nkubernetesVersion: v1.37.4\n' > "${cluster}"
if stderr=$(TALOS_CLUSTER_PATH=${cluster} TUPPR_PATH=${tuppr_talos} KUBERNETES_UPGRADE_PATH=${tuppr_k8s} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" 2>&1 >/dev/null); then
  echo 'duplicate Talos versions were accepted' >&2
  exit 1
fi
case "${stderr}" in
  *'expected exactly one nonempty'*) ;;
  *)
    printf 'unexpected duplicate cluster error: %s\n' "${stderr}" >&2
    exit 1
    ;;
esac

printf 'talosVersion: v1.2.3\nkubernetesVersion: v1.37.4\n' > "${cluster}"
printf 'spec:\n  talos:\n    version: v1.2.3\n    version: v1.2.3\n' > "${tuppr_talos}"
if stderr=$(TALOS_CLUSTER_PATH=${cluster} TUPPR_PATH=${tuppr_talos} KUBERNETES_UPGRADE_PATH=${tuppr_k8s} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" 2>&1 >/dev/null); then
  echo 'duplicate Tuppr versions were accepted' >&2
  exit 1
fi
case "${stderr}" in
  *'expected exactly one nonempty'*) ;;
  *)
    printf 'unexpected duplicate tuppr error: %s\n' "${stderr}" >&2
    exit 1
    ;;
esac

echo 'ok: Talos and Kubernetes version synchronization fails closed'
