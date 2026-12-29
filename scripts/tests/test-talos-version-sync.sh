#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -rf "${tmp}"' EXIT

talconfig="${tmp}/talconfig.yaml"
tuppr="${tmp}/talosupgrade.yaml"

printf 'talosVersion: v1.2.3\n' > "${talconfig}"
printf 'spec:\n  talos:\n    version: v1.2.3\n' > "${tuppr}"

TALCONFIG_PATH=${talconfig} TUPPR_PATH=${tuppr} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" >/dev/null

printf 'talosVersion: "v1.2.3"\n' > "${talconfig}"
printf "spec:\n  talos:\n    version: 'v1.2.3'\n" > "${tuppr}"
TALCONFIG_PATH=${talconfig} TUPPR_PATH=${tuppr} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" >/dev/null

printf "talosVersion: 'v1.2.3'\n" > "${talconfig}"
printf 'spec:\n  talos:\n    version: "v1.2.3"\n' > "${tuppr}"
TALCONFIG_PATH=${talconfig} TUPPR_PATH=${tuppr} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" >/dev/null

printf 'talosVersion: v1.2.3\n' > "${talconfig}"
printf 'spec:\n  talos:\n    version: v1.2.4\n' > "${tuppr}"
if stderr=$(TALCONFIG_PATH=${talconfig} TUPPR_PATH=${tuppr} \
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

printf 'spec:\n  talos:\n    version: v1.2.3\n' > "${tuppr}"
printf 'talosVersion: v1.2.3\ntalosVersion: v1.2.3\n' > "${talconfig}"
if stderr=$(TALCONFIG_PATH=${talconfig} TUPPR_PATH=${tuppr} \
  /bin/bash "${repo_root}/scripts/check-talos-version-sync" 2>&1 >/dev/null); then
  echo 'duplicate Talos versions were accepted' >&2
  exit 1
fi
case "${stderr}" in
  *'expected exactly one nonempty'*) ;;
  *)
    printf 'unexpected duplicate talconfig error: %s\n' "${stderr}" >&2
    exit 1
    ;;
esac

printf 'talosVersion: v1.2.3\n' > "${talconfig}"
printf 'spec:\n  talos:\n    version: v1.2.3\n    version: v1.2.3\n' > "${tuppr}"
if stderr=$(TALCONFIG_PATH=${talconfig} TUPPR_PATH=${tuppr} \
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

echo 'ok: Talos version synchronization fails closed'
