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

# k8s-schema-hacks.sh must honor SCHEMA_DIR, run portably on /bin/bash, handle empty hacks dirs,
# and fail closed on missing target schemas or invalid hack YAML.
hack_schemas="${tmpdir}/hack-schemas"
mkdir -p "${hack_schemas}/kustomize.toolkit.fluxcd.io"
cat > "${hack_schemas}/kustomize.toolkit.fluxcd.io/kustomization_v1.json" <<'JSON'
{
  "properties": {
    "spec": {
      "properties": {
        "retryInterval": { "pattern": "^old$" },
        "interval": { "pattern": "^old$" },
        "timeout": { "pattern": "^old$" }
      }
    }
  }
}
JSON
SCHEMA_DIR="$hack_schemas" /bin/bash "${repo_root}/.github/workflows/resources/k8s-schema-hacks.sh" >/dev/null
if ! jq -e '.properties.spec.properties.interval.pattern | contains("\\$\\{[A-Z_][A-Z0-9_]*\\}")' \
  "${hack_schemas}/kustomize.toolkit.fluxcd.io/kustomization_v1.json" >/dev/null; then
  echo 'k8s-schema-hacks.sh did not apply kustomize.toolkit.fluxcd.io hack under SCHEMA_DIR' >&2
  exit 1
fi

empty_hacks_root="${tmpdir}/empty-hacks-root"
mkdir -p "${empty_hacks_root}/.github/workflows/resources/schema-hacks"
(
  cd "$empty_hacks_root"
  SCHEMA_DIR="$hack_schemas" /bin/bash "${repo_root}/.github/workflows/resources/k8s-schema-hacks.sh" >/dev/null
)

missing_target_schemas="${tmpdir}/missing-target-schemas"
mkdir -p "$missing_target_schemas"
if SCHEMA_DIR="$missing_target_schemas" \
  /bin/bash "${repo_root}/.github/workflows/resources/k8s-schema-hacks.sh" >/dev/null 2>&1; then
  echo 'k8s-schema-hacks.sh accepted a missing target CRD schema JSON file' >&2
  exit 1
fi

bad_hacks_root="${tmpdir}/bad-hacks-root"
mkdir -p "${bad_hacks_root}/.github/workflows/resources/schema-hacks"
printf 'not: [valid: yaml\n' > "${bad_hacks_root}/.github/workflows/resources/schema-hacks/broken.yaml"
if (
  cd "$bad_hacks_root"
  SCHEMA_DIR="$hack_schemas" /bin/bash "${repo_root}/.github/workflows/resources/k8s-schema-hacks.sh" >/dev/null 2>&1
); then
  echo 'k8s-schema-hacks.sh masked a yq parse failure' >&2
  exit 1
fi
printf 'ok: k8s-schema-hacks.sh is portable and fails closed\n'

# Vendored crd-extractor.sh must convert CRDs offline using the local converter without calling curl.
crd_home="${tmpdir}/crd-home"
crd_bin="${tmpdir}/crd-bin"
mkdir -p "$crd_home" "$crd_bin"
cat > "${crd_bin}/curl" <<'SH'
#!/usr/bin/env bash
echo 'unexpected curl invocation during vendored CRD extraction' >&2
exit 99
SH
cat > "${crd_bin}/kubectl" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
if [[ $1 == get && $2 == crds ]]; then
  if [[ ${KUBECTL_FAIL_LIST:-0} == 1 ]]; then
    echo 'apiserver unreachable' >&2
    exit 1
  fi
  printf 'widgets.example.io\n'
  exit 0
fi
if [[ $1 == get && $2 == crd && $3 == widgets.example.io ]]; then
  cat <<'JSON'
{
  "apiVersion": "apiextensions.k8s.io/v1",
  "kind": "CustomResourceDefinition",
  "metadata": { "name": "widgets.example.io" },
  "spec": {
    "group": "example.io",
    "names": { "kind": "Widget" },
    "versions": [
      {
        "name": "v1",
        "schema": {
          "openAPIV3Schema": {
            "type": "object",
            "properties": {
              "spec": {
                "type": "object",
                "properties": {
                  "port": { "format": "int-or-string" }
                }
              }
            }
          }
        }
      }
    ]
  }
}
JSON
  exit 0
fi
exit 1
SH
chmod +x "${crd_bin}/curl" "${crd_bin}/kubectl"
if HOME="$crd_home" PATH="${crd_bin}:${PATH}" KUBECTL_FAIL_LIST=1 \
  "${repo_root}/.github/workflows/resources/crd-extractor.sh" >/dev/null 2>&1; then
  echo 'vendored crd-extractor accepted failed kubectl CRD listing' >&2
  exit 1
fi
HOME="$crd_home" PATH="${crd_bin}:${PATH}" \
  "${repo_root}/.github/workflows/resources/crd-extractor.sh" >/dev/null
if [[ ! -s "${crd_home}/.datree/crdSchemas/example.io/widget_v1.json" ]]; then
  echo 'vendored crd-extractor did not write group-organized schema' >&2
  exit 1
fi
if [[ ! -s "${crd_home}/.datree/crdSchemas/master-standalone/example.io-stable-widget_v1.json" ]]; then
  echo 'vendored crd-extractor did not write master-standalone schema' >&2
  exit 1
fi
if ! jq -e '.properties.spec.additionalProperties == false and .properties.spec.properties.port.oneOf[0].type == "string"' \
  "${crd_home}/.datree/crdSchemas/example.io/widget_v1.json" >/dev/null; then
  echo 'vendored crd-extractor produced unexpected JSON schema content' >&2
  exit 1
fi
printf 'ok: vendored crd-extractor converts CRDs offline without remote downloads\n'
