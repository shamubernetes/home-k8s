#!/usr/bin/env bash
set -euo pipefail

schema_dir="${SCHEMA_DIR:-/home/runner/.datree/crdSchemas}"
hacks_dir="./.github/workflows/resources/schema-hacks"

if [[ ! -d $schema_dir ]]; then
  printf 'CRD schema directory not found: %s\n' "$schema_dir" >&2
  exit 1
fi

if [[ ! -d $hacks_dir ]]; then
  printf 'CRD schema hacks directory not found: %s\n' "$hacks_dir" >&2
  exit 1
fi

lowercase() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

runHack() {
  local hack="$1"
  local hackLength i hackItem hackApi hackVersion hackKind hackPath hackValue
  local apiLower kindLower versionLower schemaFile

  echo "Running hack: $(basename "$hack")"

  hackLength=$(yq '. | length' "$hack")
  if [[ ! $hackLength =~ ^[0-9]+$ ]]; then
    printf 'invalid schema hack list length in %s: %s\n' "$hack" "$hackLength" >&2
    return 1
  fi

  for ((i = 0; i < hackLength; i++)); do
    hackItem=$(yq ".[$i]" "$hack")
    hackApi=$(printf '%s\n' "$hackItem" | yq '.api')
    hackVersion=$(printf '%s\n' "$hackItem" | yq '.version')
    hackKind=$(printf '%s\n' "$hackItem" | yq '.kind')
    hackPath=$(printf '%s\n' "$hackItem" | yq '.replacePath')
    hackValue=$(printf '%s\n' "$hackItem" | yq '.value')

    if [[ -z $hackApi || $hackApi == null || -z $hackVersion || $hackVersion == null || \
          -z $hackKind || $hackKind == null || -z $hackPath || $hackPath == null || \
          -z $hackValue || $hackValue == null ]]; then
      printf 'malformed schema hack entry %s in %s\n' "$i" "$hack" >&2
      return 1
    fi

    apiLower=$(lowercase "$hackApi")
    kindLower=$(lowercase "$hackKind")
    versionLower=$(lowercase "$hackVersion")
    schemaFile="${schema_dir}/${apiLower}/${kindLower}_${versionLower}.json"

    if [[ ! -f $schemaFile ]]; then
      printf 'CRD schema file not found for %s/%s/%s: %s\n' \
        "$hackApi" "$hackKind" "$hackVersion" "$schemaFile" >&2
      return 1
    fi

    echo "Applying hack for $hackApi/$hackKind/$hackVersion at $hackPath"
    yq eval -i ".${hackPath} |= ${hackValue}" "$schemaFile"
  done
}

shopt -s nullglob
for hack in "$hacks_dir"/*.yaml; do
  runHack "$hack"
done
