#!/usr/bin/env bash
# Vendored and hardened from datreeio/CRDs-catalog@43e4407642d4c37683c88711f37caa6c9c20ca40
# (Utilities/crd-extractor.sh). Uses the local vendored openapi2jsonschema.py with
# JSON CRD exports so no remote code is downloaded or executed with KUBECONFIG.
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
converter="${script_dir}/openapi2jsonschema.py"

need() {
  command -v "$1" >/dev/null 2>&1 || {
    printf 'missing required command: %s\n' "$1" >&2
    exit 1
  }
}

need python3
need kubectl

if [[ ! -f $converter ]]; then
  printf 'missing vendored converter script: %s\n' "$converter" >&2
  exit 1
fi

tmp_crd_dir=$(mktemp -d)
trap 'rm -rf "$tmp_crd_dir"' EXIT

schemas_dir="${HOME}/.datree/crdSchemas"
mkdir -p "$schemas_dir"
cd "$schemas_dir"

printf 'Fetching list of CRDs...\n'
crd_output=$(kubectl get crds -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
if [[ -z $crd_output ]]; then
  printf 'No CRDs found in the cluster, exiting...\n'
  exit 0
fi
mapfile -t crd_list <<< "$crd_output"

fetch_crd() {
  local crd_name=$1
  kubectl get crd "$crd_name" -o json > "${tmp_crd_dir}/${crd_name}.json"
}

parallelism=10
fetched_crds=0
pids=()
for crd in "${crd_list[@]}"; do
  [[ -n $crd ]] || continue
  ((fetched_crds += 1))
  printf 'Fetching CRD %s/%s: %s\n' "$fetched_crds" "${#crd_list[@]}" "$crd"
  fetch_crd "$crd" &
  pids+=("$!")
  if (( ${#pids[@]} >= parallelism )); then
    wait "${pids[0]}"
    pids=("${pids[@]:1}")
  fi
done

for pid in "${pids[@]}"; do
  wait "$pid"
done

shopt -s nullglob
crd_files=("${tmp_crd_dir}"/*.json)
if (( ${#crd_files[@]} == 0 )); then
  printf 'No CRD manifests were fetched\n' >&2
  exit 1
fi

FILENAME_FORMAT="{fullgroup}_{kind}_{version}" python3 "$converter" "${crd_files[@]}"

json_schemas=("${schemas_dir}"/*.json)
rm -rf "${schemas_dir}/master-standalone"
mkdir -p "${schemas_dir}/master-standalone"

for schema in "${json_schemas[@]}"; do
  crd_file_name=$(basename "$schema")
  cp "$schema" "${schemas_dir}/master-standalone/${crd_file_name/_/-stable-}"
  crd_group=${crd_file_name%%_*}
  out_name=${crd_file_name#*_}
  mkdir -p "${schemas_dir}/${crd_group}"
  mv "$schema" "${schemas_dir}/${crd_group}/${out_name}"
done

printf 'Successfully converted %s CRDs to JSON schema\n' "$fetched_crds"
