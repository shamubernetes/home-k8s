#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT
repo="${tmpdir}/repo"
mkdir -p "${repo}/scripts" "${repo}/kubernetes/apps/test/alt/app" \
  "${repo}/kubernetes/flux/repositories/helm"
cp "${repo_root}/scripts/check-helmrelease-images" "${repo}/scripts/check-helmrelease-images"
cp -R "${repo_root}/scripts/lib" "${repo}/scripts/lib"

cat > "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: alternate-filename
YAML
cat > "${repo}/kubernetes/flux/repositories/helm/kustomization.yaml" <<'YAML'
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
- example.yaml
YAML
cat > "${repo}/kubernetes/flux/repositories/helm/example.yaml" <<'YAML'
apiVersion: source.toolkit.fluxcd.io/v1
kind: HelmRepository
metadata:
  name: example
YAML
cat > "${repo}/scripts/helm-image-pin-baseline.txt" <<'TXT'
# app-directory<TAB>rendered-image
TXT
cat > "${repo}/scripts/helm-image-validation-skips.txt" <<'TXT'
# app-directory<TAB>expected diagnostic substring<TAB>reason
test/alt/app	expected external value is unavailable	test-only expected render gap
TXT
cat > "${repo}/scripts/validate-app" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "${2:-}" >> "${VALIDATE_CALLS}"
grep -Fqx 'kind: HelmRepository' "${HELM_SOURCES_FILE:?no pre-rendered HelmRepositories}"
case "${VALIDATE_MODE}" in
  expected)
    echo 'expected external value is unavailable' >&2
    exit 1
    ;;
  unrelated)
    echo 'missing required command: helm' >&2
    exit 1
    ;;
  mixed)
    echo '==> kustomize kubernetes/apps/test/alt/app' >&2
    echo 'expected external value is unavailable' >&2
    echo 'missing required command: helm' >&2
    exit 1
    ;;
  success)
    exit 0
    ;;
  slow-first)
    # The first app holds its worker until the last one starts, which a batch
    # that waits for every worker never does.
    touch "${VALIDATE_SYNC}/${2//\//_}"
    [[ $2 == test/alt/app ]] || exit 0
    for _ in {1..500}; do
      [[ -e ${VALIDATE_SYNC}/test_third_app ]] && exit 0
      sleep 0.02
    done
    echo 'the last validator never started beside the first' >&2
    exit 1
    ;;
  *)
    exit 2
    ;;
esac
SH
chmod +x "${repo}/scripts/check-helmrelease-images" "${repo}/scripts/validate-app"

git -C "$repo" init -q
git -C "$repo" config user.email test@example.invalid
git -C "$repo" config user.name test
git -C "$repo" add .
git -C "$repo" commit -qm fixture

calls="${tmpdir}/calls"
: > "$calls"
(
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=expected scripts/check-helmrelease-images >/dev/null
)
if ! grep -Fxq 'test/alt/app' "$calls"; then
  echo 'HelmRelease under an alternate filename was not discovered' >&2
  exit 1
fi

: > "$calls"
if (
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=unrelated scripts/check-helmrelease-images >/dev/null 2>&1
); then
  echo 'classified Helm render skip accepted an unrelated failure' >&2
  exit 1
fi
if (
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=mixed scripts/check-helmrelease-images >/dev/null 2>&1
); then
  echo 'classified Helm render skip hid an additional failure' >&2
  exit 1
fi

cat > "${repo}/scripts/helm-image-validation-skips.txt" <<'TXT'
# app-directory<TAB>expected diagnostic substring<TAB>reason
TXT
: > "$calls"
(
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null
)
if ! grep -Fxq 'test/alt/app' "$calls"; then
  echo 'alternate-filename HelmRelease was not enforced after removing the skip' >&2
  exit 1
fi

cat > "${repo}/scripts/helm-image-validation-skips.txt" <<'TXT'
# app-directory<TAB>expected diagnostic substring<TAB>reason
test/retired/app	retired release is not rendered	retired: fixture release removed after GitOps prune
TXT
(
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null
)
cat > "${repo}/scripts/helm-image-validation-skips.txt" <<'TXT'
# app-directory<TAB>expected diagnostic substring<TAB>reason
test/stale/app	stale release is not rendered	ordinary stale fixture
TXT
if (
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null 2>&1
); then
  echo 'ordinary stale Helm image validation skip was accepted' >&2
  exit 1
fi
cat > "${repo}/scripts/helm-image-validation-skips.txt" <<'TXT'
# app-directory<TAB>expected diagnostic substring<TAB>reason
TXT

mkdir -p "${repo}/kubernetes/apps/test/non-hr/app" "${tmpdir}/sync"
for name in second third; do
  mkdir -p "${repo}/kubernetes/apps/test/${name}/app"
  cp "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" \
    "${repo}/kubernetes/apps/test/${name}/app/custom-release.yaml"
done
# A ConfigMap containing a literal "kind: HelmRelease" line inside data must not
# be counted as a HelmRelease app by either check-helmrelease-images or plan-helm-image-shards.
cat > "${repo}/kubernetes/apps/test/non-hr/app/configmap.yaml" <<'YAML'
apiVersion: v1
kind: ConfigMap
metadata:
  name: example-doc
data:
  sample.yaml: |
    kind: HelmRelease
YAML
git -C "$repo" add kubernetes/apps/test
(
  cd "$repo"
  HELM_IMAGE_JOBS=2 VALIDATE_CALLS="$calls" VALIDATE_MODE=slow-first \
    VALIDATE_SYNC="${tmpdir}/sync" scripts/check-helmrelease-images >/dev/null
)

cat > "${repo}/scripts/helm-image-pin-baseline.txt" <<'TXT'
# app-directory<TAB>rendered-image
test/removed/app	docker.io/example/removed:1.0
TXT
if (
  cd "$repo"
  HELM_IMAGE_SHARD_COUNT=2 HELM_IMAGE_SHARD_INDEX=0 \
    VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null 2>&1
); then
  echo 'stale Helm image pin baseline entry was accepted' >&2
  exit 1
fi
cat > "${repo}/scripts/helm-image-pin-baseline.txt" <<'TXT'
# app-directory<TAB>rendered-image
TXT

matrix=$("${repo_root}/scripts/plan-helm-image-shards" 101)
if ! jq -e '
  .include | length == 6
  and map(.size) == [17, 17, 17, 17, 17, 16]
  and map(.count) == [6, 6, 6, 6, 6, 6]
  and map(.index) == [0, 1, 2, 3, 4, 5]
' <<< "$matrix" >/dev/null; then
  echo '101 applications were not balanced across six shards' >&2
  exit 1
fi

discovered_matrix=$(
  cd "$repo"
  "${repo_root}/scripts/plan-helm-image-shards"
)
if ! jq -e '.include | length == 1 and .[0].size == 3' \
  <<< "$discovered_matrix" >/dev/null; then
  echo 'discovery mode did not count the three fixture applications' >&2
  exit 1
fi

real_git=$(command -v git)
mkdir -p "${tmpdir}/shim"
cat > "${tmpdir}/shim/git" <<'SH'
#!/usr/bin/env bash
if [[ ${1:-} == grep ]]; then
  echo 'kubernetes/apps/test/alt/app/custom-release.yaml'
  exit 2
fi
exec "$REAL_GIT" "$@"
SH
chmod +x "${tmpdir}/shim/git"
if (
  cd "$repo"
  REAL_GIT="$real_git" PATH="${tmpdir}/shim:${PATH}" \
    "${repo_root}/scripts/plan-helm-image-shards" >/dev/null 2>&1
); then
  echo 'shard discovery accepted partial output from a failed git producer' >&2
  exit 1
fi

if (
  cd "$repo"
  HELM_IMAGE_SHARD_COUNT=0 HELM_IMAGE_SHARD_INDEX=0 \
    VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null 2>&1
); then
  echo 'zero shard count was accepted' >&2
  exit 1
fi
if (
  cd "$repo"
  HELM_IMAGE_SHARD_COUNT=2 HELM_IMAGE_SHARD_INDEX=2 \
    VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null 2>&1
); then
  echo 'out-of-range shard index was accepted' >&2
  exit 1
fi

: > "$calls"
for shard in 0 1; do
  (
    cd "$repo"
    HELM_IMAGE_SHARD_COUNT=2 HELM_IMAGE_SHARD_INDEX=$shard \
      VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null
  )
done
sort -u "$calls" > "${tmpdir}/sharded-calls"
printf '%s\n' test/alt/app test/second/app test/third/app > "${tmpdir}/expected-sharded-calls"
diff -u "${tmpdir}/expected-sharded-calls" "${tmpdir}/sharded-calls"

# Changed-app lists select HelmReleases at or below each path from both inputs
# and skip paths without one.
printf '%s\n' kubernetes/apps/test/third/ test/sec test/non-hr > "${tmpdir}/changed-apps"
: > "$calls"
(
  cd "$repo"
  HELM_IMAGE_APPS_FILE="${tmpdir}/changed-apps" VALIDATE_CALLS="$calls" VALIDATE_MODE=success \
    scripts/check-helmrelease-images test/alt/app >/dev/null
)
sort "$calls" > "${tmpdir}/filtered-calls"
printf '%s\n' test/alt/app test/third/app > "${tmpdir}/expected-filtered-calls"
diff -u "${tmpdir}/expected-filtered-calls" "${tmpdir}/filtered-calls"

: > "$calls"
(
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=unrelated scripts/check-helmrelease-images test/non-hr >/dev/null
)
[[ ! -s $calls ]] || {
  echo 'an app list without a HelmRelease still rendered applications' >&2
  exit 1
}

# A pull request that deletes an app selects nothing to render, and must still
# report the policy entry the app leaves behind.
printf '%s\n' $'test/removed/app\tdocker.io/example/removed:1.0' \
  >> "${repo}/scripts/helm-image-pin-baseline.txt"
if (
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images test/removed >/dev/null 2>&1
); then
  echo 'a stale baseline entry was accepted because no app was selected' >&2
  exit 1
fi
printf '# app-directory<TAB>rendered-image\n' > "${repo}/scripts/helm-image-pin-baseline.txt"

# The shard plan covers the selected apps, and one empty shard when there are none.
for scope in 'test/alt test/third=2' 'test/non-hr=0' 'none=0'; do
  tr ' ' '\n' <<< "${scope%=*}" > "${tmpdir}/changed-apps"
  planned=$(
    cd "$repo"
    HELM_IMAGE_APPS_FILE="${tmpdir}/changed-apps" "${repo_root}/scripts/plan-helm-image-shards"
  )
  if ! jq -e --argjson size "${scope#*=}" '.include | length == 1 and .[0].size == $size' \
    <<< "$planned" >/dev/null; then
    printf 'wrong shard plan for %s: %s\n' "$scope" "$planned" >&2
    exit 1
  fi
done

# Only changes inside single apps narrow the check. Any other path means all apps.
assert_scope() {
  local expected=$1 actual
  shift
  actual=$(printf '%s\n' "$@" | "${repo_root}/scripts/helm-image-app-scope" | paste -sd ' ' -)
  if [[ $actual != "$expected" ]]; then
    printf 'app scope of %s: expected %s, got %s\n' "$*" "${expected:-all apps}" "${actual:-all apps}" >&2
    exit 1
  fi
}
app_file=kubernetes/apps/media/plex/app/helmrelease.yaml
assert_scope 'media/plex tools/searxng' \
  "$app_file" kubernetes/apps/media/plex/ks.yaml kubernetes/apps/tools/searxng/app/helmrelease.yaml
for shared in \
  kubernetes/apps/media/kustomization.yaml \
  kubernetes/flux/vars/cluster-settings.yaml \
  kubernetes/templates/example.yaml \
  scripts/validate-app \
  scripts/lib/common.sh \
  .mise.toml \
  .github/workflows/meta-static-analysis.yaml; do
  assert_scope '' "$app_file" "$shared"
done
# Files that cannot change a render neither widen the check nor select an app.
unrelated=(AGENTS.md docs/agent-operations.md scripts/tests/test-validation.sh scripts/pr-deliver)
assert_scope 'media/plex' "$app_file" "${unrelated[@]}"
assert_scope 'none' "${unrelated[@]}"

if (
  cd "$repo"
  HELM_IMAGE_APPS_FILE="${tmpdir}/absent" VALIDATE_CALLS="$calls" VALIDATE_MODE=success \
    scripts/check-helmrelease-images >/dev/null 2>&1
); then
  echo 'a missing HELM_IMAGE_APPS_FILE was accepted' >&2
  exit 1
fi

override_err="${tmpdir}/override.err"
assert_override_rejected() {
  local rel_path=$1 expected_pattern=$2 description=$3
  git -C "$repo" add "$rel_path"
  if (
    cd "$repo"
    VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images \
      >/dev/null 2>"$override_err"
  ); then
    printf 'FAIL: %s was accepted\n' "$description" >&2
    exit 1
  fi
  if ! grep -Fq "$expected_pattern" "$override_err"; then
    printf 'FAIL: %s exited non-zero without expected diagnostic (%s):\n' \
      "$description" "$expected_pattern" >&2
    cat "$override_err" >&2
    exit 1
  fi
}

# Valid image override shapes must be accepted.
cat > "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: alternate-filename
spec:
  postRenderers:
  - kustomize:
      images:
      - name: docker.io/example/combined
        newName: docker.io/example/combined
        newTag: 1.8.5@sha256:1111111111111111111111111111111111111111111111111111111111111111
      - name: registry.k8s.io/example/separate
        newName: registry.k8s.io/example/separate
        newTag: v3
        digest: sha256:2222222222222222222222222222222222222222222222222222222222222222
  values:
    baseImage: &base_image
      repository: ghcr.io/example/anchored
    anchored:
      <<: *base_image
      tag: v1.0.0@sha256:3333333333333333333333333333333333333333333333333333333333333333
    image:
      repository: ghcr.io/example/pinned
      tag: v1.4.25@sha256:4444444444444444444444444444444444444444444444444444444444444444
      digest: ""
      sha: null
    tagWithSha:
      repository: quay.io/example/prometheus
      tag: v3.13.2-distroless
      sha: 5555555555555555555555555555555555555555555555555555555555555555
    digestOnly:
      repository: ghcr.io/example/digest-only
      digest: sha256:6666666666666666666666666666666666666666666666666666666666666666
YAML
git -C "$repo" add kubernetes/apps/test/alt/app/custom-release.yaml
(
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=success scripts/check-helmrelease-images >/dev/null
)

# Reject digest-pinned tag combined with a separate digest override.
cat > "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: alternate-filename
spec:
  values:
    operatorConfig:
      image:
        repository: ghcr.io/example/operator
        tag: v1.106.6@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
        digest: sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
YAML
assert_override_rejected \
  kubernetes/apps/test/alt/app/custom-release.yaml \
  'spec.values.operatorConfig.image sets both digest-pinned tag' \
  'conflicting digest override with digest-pinned tag'

# Reject digest-pinned tag combined with a separate sha override (including via anchor).
cat > "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: alternate-filename
spec:
  values:
    defaults: &image_defaults
      sha: cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
    sidecars:
    - image:
        <<: *image_defaults
        repository: ghcr.io/example/sidecar
        tag: v2.0.0@sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd
YAML
assert_override_rejected \
  kubernetes/apps/test/alt/app/custom-release.yaml \
  'spec.values.sidecars[0].image sets both digest-pinned tag' \
  'conflicting sha override with digest-pinned tag'

# Reject postRenderers kustomize image entry setting digest without newTag.
cat > "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: alternate-filename
spec:
  postRenderers:
  - kustomize:
      images:
      - name: docker.io/1password/connect-api
        digest: sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee
YAML
assert_override_rejected \
  kubernetes/apps/test/alt/app/custom-release.yaml \
  'sets digest' \
  'postRenderers digest-only image entry without newTag'
grep -Fq 'without newTag' "$override_err" || {
  echo 'FAIL: postRenderers digest-only diagnostic did not mention without newTag' >&2
  cat "$override_err" >&2
  exit 1
}

# Reject postRenderers kustomize image entry setting empty newTag with digest.
cat > "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: alternate-filename
spec:
  postRenderers:
  - kustomize:
      images:
      - name: docker.io/1password/connect-sync
        newTag: ""
        digest: sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee
YAML
assert_override_rejected \
  kubernetes/apps/test/alt/app/custom-release.yaml \
  'without newTag' \
  'postRenderers image entry with empty newTag and digest'

# Reject postRenderers kustomize image entry combining digest-pinned newTag and digest.
cat > "${repo}/kubernetes/apps/test/alt/app/custom-release.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: alternate-filename
spec:
  postRenderers:
  - kustomize:
      images:
      - name: docker.io/example/double-pin
        newTag: 1.8.5@sha256:1111111111111111111111111111111111111111111111111111111111111111
        digest: sha256:2222222222222222222222222222222222222222222222222222222222222222
YAML
assert_override_rejected \
  kubernetes/apps/test/alt/app/custom-release.yaml \
  'sets both digest-pinned newTag' \
  'postRenderers digest-pinned newTag combined with digest'

# A render skip must not mask a static override violation.
cat > "${repo}/scripts/helm-image-validation-skips.txt" <<'TXT'
# app-directory<TAB>expected diagnostic substring<TAB>reason
test/alt/app	expected external value is unavailable	test-only expected render gap
TXT
if (
  cd "$repo"
  VALIDATE_CALLS="$calls" VALIDATE_MODE=expected scripts/check-helmrelease-images \
    >/dev/null 2>"$override_err"
); then
  echo 'FAIL: render skip masked a static HelmRelease image override violation' >&2
  exit 1
fi
grep -Fq 'sets both digest-pinned newTag' "$override_err" || {
  echo 'FAIL: skipped-app static override violation missing expected diagnostic' >&2
  cat "$override_err" >&2
  exit 1
}

# Merged valuesFrom + spec.values check (validate-app mode) rejects cross-source conflicts.
cat > "${tmpdir}/valuesfrom-hr.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: valuesfrom-demo
spec:
  values:
    image:
      digest: sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
YAML
cat > "${tmpdir}/merged-values-bad.yaml" <<'YAML'
image:
  repository: ghcr.io/example/valuesfrom
  tag: v1.0.0@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  digest: sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
YAML
cat > "${tmpdir}/merged-values-ok.yaml" <<'YAML'
image:
  repository: ghcr.io/example/valuesfrom
  tag: v1.0.0@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
YAML
if python3 "${repo_root}/scripts/lib/check_helmrelease_image_overrides.py" \
  --helmrelease "${tmpdir}/valuesfrom-hr.yaml" \
  --values "${tmpdir}/merged-values-bad.yaml" \
  --label "test/valuesfrom (valuesfrom-demo)" >/dev/null 2>"$override_err"; then
  echo 'FAIL: validate-app merged values conflict was accepted' >&2
  exit 1
fi
grep -Fq 'values.image sets both digest-pinned tag' "$override_err" || {
  echo 'FAIL: validate-app merged values conflict missing expected diagnostic' >&2
  cat "$override_err" >&2
  exit 1
}
python3 "${repo_root}/scripts/lib/check_helmrelease_image_overrides.py" \
  --helmrelease "${tmpdir}/valuesfrom-hr.yaml" \
  --values "${tmpdir}/merged-values-ok.yaml" \
  --label "test/valuesfrom (valuesfrom-demo)"

printf 'ok: HelmRelease discovery, classified skips, concurrency, balanced dynamic sharding, and static image override guards validated\n'
