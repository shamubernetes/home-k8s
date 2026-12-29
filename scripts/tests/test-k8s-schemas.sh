#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT
mkdir -p "${tmpdir}/bin" "${tmpdir}/output" "${tmpdir}/cache"

cat > "${tmpdir}/bin/git" <<'SH'
#!/usr/bin/env bash
exit 42
SH
cat > "${tmpdir}/bin/openapi2jsonschema2" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
printf 'run\n' >> "${GENERATOR_CALLS}"
out=''
while (( $# > 0 )); do
  if [[ $1 == -o ]]; then
    out=$2
    shift 2
  else
    shift
  fi
done
[[ -n $out ]] || exit 43
case "${GENERATOR_MODE:-empty}" in
  empty)
    exit 0
    ;;
  valid)
    mkdir -p "$out"
    printf '{"definitions":{}}\n' > "${out}/_definitions.json"
    ;;
  fail)
    exit 44
    ;;
  *)
    exit 45
    ;;
esac
SH
chmod +x "${tmpdir}/bin/git" "${tmpdir}/bin/openapi2jsonschema2"

common_env=(
  "PATH=${tmpdir}/bin:${PATH}"
  "GITHUB_WORKSPACE=${repo_root}"
  "SCHEMA_OUTPUT_DIR=${tmpdir}/output"
  "SCHEMA_CACHE_DIR=${tmpdir}/cache"
  "GENERATOR_CALLS=${tmpdir}/generator-calls"
)

if env "${common_env[@]}" \
  .github/workflows/resources/k8s-schemas.sh >/dev/null 2>&1; then
  echo 'schema generator accepted failed Kubernetes version discovery' >&2
  exit 1
fi
if [[ -e ${tmpdir}/generator-calls ]]; then
  echo 'schema generation ran after Kubernetes version discovery failed' >&2
  exit 1
fi

if env "${common_env[@]}" \
  GENERATOR_MODE=empty \
  K8S_SCHEMA_VERSIONS='v1.36.2' \
  .github/workflows/resources/k8s-schemas.sh >/dev/null 2>&1; then
  echo 'schema generator accepted missing schema output' >&2
  exit 1
fi
if [[ -e ${tmpdir}/cache/v1.36.2.complete ]]; then
  echo 'schema generator cached incomplete output' >&2
  exit 1
fi

# A stale marker without the sentinel must not suppress regeneration.
touch "${tmpdir}/cache/v1.36.2.complete"
: > "${tmpdir}/generator-calls"
env "${common_env[@]}" \
  GENERATOR_MODE=valid \
  K8S_SCHEMA_VERSIONS='v1.36.2' \
  .github/workflows/resources/k8s-schemas.sh >/dev/null
if [[ ! -s ${tmpdir}/output/v1.36.2/_definitions.json ]]; then
  echo 'schema generator did not produce the required sentinel' >&2
  exit 1
fi
if [[ ! -f ${tmpdir}/cache/v1.36.2.complete ]]; then
  echo 'schema generator did not cache complete output' >&2
  exit 1
fi
if [[ $(wc -l < "${tmpdir}/generator-calls" | tr -d ' ') != 2 ]]; then
  echo 'schema generator did not execute both generation passes' >&2
  exit 1
fi

# Complete cached output must skip regeneration.
: > "${tmpdir}/generator-calls"
env "${common_env[@]}" \
  GENERATOR_MODE=fail \
  K8S_SCHEMA_VERSIONS='v1.36.2' \
  .github/workflows/resources/k8s-schemas.sh >/dev/null
if [[ -s ${tmpdir}/generator-calls ]]; then
  echo 'schema generator ignored a valid completion cache' >&2
  exit 1
fi

# Schema hacks must contain no duplicate target paths and only target live API versions.
seen_targets_file="${tmpdir}/seen-schema-hack-targets"
: > "$seen_targets_file"
shopt -s nullglob
hack_files=("${repo_root}/.github/workflows/resources/schema-hacks/"*.yaml)
shopt -u nullglob
if (( ${#hack_files[@]} == 0 )); then
  echo 'no schema hack files found' >&2
  exit 1
fi
for hack in "${hack_files[@]}"; do
  entries=$(yq -r '.[] | .api + "\t" + .version + "\t" + .kind + "\t" + .replacePath' "$hack")
  if [[ -z $entries ]]; then
    printf 'empty schema hack file: %s\n' "$hack" >&2
    exit 1
  fi
  while IFS=$'\t' read -r api version kind replace_path; do
    [[ -n $api && -n $version && -n $kind && -n $replace_path ]] || {
      printf 'malformed schema hack entry in %s\n' "$hack" >&2
      exit 1
    }
    target="${api}/${version}/${kind}/${replace_path}"
    if grep -Fqx "$target" "$seen_targets_file"; then
      printf 'duplicate schema hack target %s in %s\n' "$target" "$hack" >&2
      exit 1
    fi
    printf '%s\n' "$target" >> "$seen_targets_file"

    escaped_api=${api//./\\.}
    escaped_version=${version//./\\.}
    if ! grep -rqE "^[[:space:]]*apiVersion:[[:space:]]*['\"]?${escaped_api}/${escaped_version}['\"]?([[:space:]]|$)" "${repo_root}/kubernetes"; then
      printf 'schema hack %s targets retired or unused apiVersion %s/%s\n' "$(basename "$hack")" "$api" "$version" >&2
      exit 1
    fi
  done <<< "$entries"
done

printf 'ok: Kubernetes schema discovery, cache, and schema hacks fail closed\n'
