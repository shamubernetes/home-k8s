#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

scripts/check-generated-secrets

(
  # Isolate fixture Git operations from hook-provided GIT_* variables (for example GIT_INDEX_FILE).
  unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES

  fixture_repo="${tmpdir}/repo"
  git init -q "$fixture_repo"
  git -C "$fixture_repo" config maintenance.auto false
  mkdir -p "${fixture_repo}/talos/clusterconfig"
  cp "${repo_root}/talos/clusterconfig/.gitignore" "${fixture_repo}/talos/clusterconfig/.gitignore"
  git -C "$fixture_repo" add talos/clusterconfig/.gitignore

  (cd "$fixture_repo" && "${repo_root}/scripts/check-generated-secrets" >/dev/null)

  : > "${fixture_repo}/talos/clusterconfig/fake-node.yaml"
  git -C "$fixture_repo" add -f talos/clusterconfig/fake-node.yaml

  if (cd "$fixture_repo" && "${repo_root}/scripts/check-generated-secrets" >/dev/null 2>&1); then
    echo 'generated credential guard accepted a force-tracked Talos config' >&2
    exit 1
  fi

  corrupt_index="${tmpdir}/corrupt-index"
  printf 'not a git index\n' > "$corrupt_index"
  if output=$(cd "$fixture_repo" && GIT_INDEX_FILE="$corrupt_index" "${repo_root}/scripts/check-generated-secrets" 2>&1); then
    echo 'generated credential guard accepted a corrupt Git index' >&2
    exit 1
  fi
  if grep -Fq 'ok: generated credentials' <<< "$output"; then
    echo 'generated credential guard reported success after a Git index failure' >&2
    exit 1
  fi
)

printf 'ok: generated credential guard fails closed for tracked output and Git errors\n'
