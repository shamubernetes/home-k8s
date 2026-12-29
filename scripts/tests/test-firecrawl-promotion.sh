#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/hermes-firecrawl-promotion-test.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/chart/firecrawl"

cat >"$tmp/bin/helm" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
[[ ${1:-} == pull ]]
destination=''
ref=''
shift
while (( $# )); do
  case "$1" in
    --destination) destination=$2; shift 2 ;;
    --version)
      printf 'unexpected mutable --version pull flag\n' >&2
      exit 1
      ;;
    oci://*) ref=$1; shift ;;
    *) shift ;;
  esac
done
[[ -n $ref && -n $destination ]]
printf '%s\n' "$ref" >"${PROMOTION_TEST_TMP:?}/helm-ref"
mkdir -p "${PROMOTION_TEST_TMP}/chart/firecrawl"
printf 'apiVersion: v2\nname: firecrawl\nversion: "%s"\n' "${PROMOTION_TEST_CHART_VERSION:?}" \
  >"${PROMOTION_TEST_TMP}/chart/firecrawl/Chart.yaml"
archive_digest=${PROMOTION_TEST_ACTUAL_DIGEST:?}
tar -czf "$destination/firecrawl@${archive_digest/:/-}.tgz" -C "${PROMOTION_TEST_TMP}/chart" firecrawl
printf 'Pulled: %s\n' "${ref#oci://}"
printf 'Digest: %s\n' "$archive_digest"
SH

cat >"$tmp/bin/cosign" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
[[ ${1:-} == verify ]]
identity=''
issuer=''
shift
while (( $# > 1 )); do
  case "$1" in
    --certificate-identity) identity=$2; shift 2 ;;
    --certificate-oidc-issuer) issuer=$2; shift 2 ;;
    *) shift ;;
  esac
done
[[ $identity == 'https://github.com/shamubernetes/firecrawl-helm/.github/workflows/release.yaml@refs/heads/main' ]]
[[ $issuer == 'https://token.actions.githubusercontent.com' ]]
printf '%s\n' "$1" >"${PROMOTION_TEST_TMP:?}/verified"
SH
chmod +x "$tmp/bin/helm" "$tmp/bin/cosign"

version=0.2.0-maude.2
digest=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
manifest="$tmp/ocirepository.yaml"
cat >"$manifest" <<'YAML'
apiVersion: source.toolkit.fluxcd.io/v1
kind: OCIRepository
metadata:
  name: firecrawl
spec:
  ref:
    # firecrawl-oci-digest: sha256:0000000000000000000000000000000000000000000000000000000000000000
    tag: 0.2.0-maude.1
YAML

PATH="$tmp/bin:$PATH" \
  PROMOTION_TEST_TMP="$tmp" \
  PROMOTION_TEST_CHART_VERSION="$version" \
  PROMOTION_TEST_ACTUAL_DIGEST="$digest" \
  FIRECRAWL_OCI_MANIFEST="$manifest" \
  "$root/scripts/promote-firecrawl-chart" "$version" "$digest" >/dev/null
grep -Fxq "oci://ghcr.io/shamubernetes/charts/firecrawl@$digest" "$tmp/helm-ref"
grep -Fxq "    tag: $version" "$manifest"
grep -Fxq "    digest: $digest" "$manifest"
if grep -Fq '# firecrawl-oci-digest:' "$manifest"; then
  printf 'legacy digest comment was not removed from manifest\n' >&2
  exit 1
fi
[[ $(yq -er '.spec.ref.tag' "$manifest") == "$version" ]]
[[ $(yq -er '.spec.ref.digest' "$manifest") == "$digest" ]]
grep -Fxq "ghcr.io/shamubernetes/charts/firecrawl@$digest" "$tmp/verified"

version2=0.2.0-maude.3
digest2=sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
PATH="$tmp/bin:$PATH" \
  PROMOTION_TEST_TMP="$tmp" \
  PROMOTION_TEST_CHART_VERSION="$version2" \
  PROMOTION_TEST_ACTUAL_DIGEST="$digest2" \
  FIRECRAWL_OCI_MANIFEST="$manifest" \
  "$root/scripts/promote-firecrawl-chart" "$version2" "$digest2" >/dev/null
grep -Fxq "    tag: $version2" "$manifest"
grep -Fxq "    digest: $digest2" "$manifest"
[[ $(grep -c '^[[:space:]]*digest:' "$manifest") -eq 1 ]]

bad=sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
if PATH="$tmp/bin:$PATH" \
  PROMOTION_TEST_TMP="$tmp" \
  PROMOTION_TEST_CHART_VERSION="$version2" \
  PROMOTION_TEST_ACTUAL_DIGEST="$bad" \
  FIRECRAWL_OCI_MANIFEST="$manifest" \
  "$root/scripts/promote-firecrawl-chart" "$version2" "$digest2" >/dev/null 2>&1; then
  printf 'promotion unexpectedly accepted the wrong digest\n' >&2
  exit 1
fi

if PATH="$tmp/bin:$PATH" \
  PROMOTION_TEST_TMP="$tmp" \
  PROMOTION_TEST_CHART_VERSION="0.2.0-maude.99" \
  PROMOTION_TEST_ACTUAL_DIGEST="$digest2" \
  FIRECRAWL_OCI_MANIFEST="$manifest" \
  "$root/scripts/promote-firecrawl-chart" "$version2" "$digest2" >/dev/null 2>&1; then
  printf 'promotion unexpectedly accepted a mismatched chart version\n' >&2
  exit 1
fi

printf 'Firecrawl promotion tests passed\n'
