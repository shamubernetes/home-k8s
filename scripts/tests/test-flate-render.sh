#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -rf "${tmp}"' EXIT

fake="${tmp}/flate"
baseline="${tmp}/baseline.tsv"

# The quoted lines are the literal body of the generated fake executable.
# shellcheck disable=SC2016
printf '%s\n' \
  '#!/usr/bin/env bash' \
  'set -euo pipefail' \
  'case "${FAKE_MODE:-expected}" in' \
  '  hang) exec sleep 60 ;;' \
  '  empty-exit-1) printf "Error: unknown flag --bogus\\n"; exit 1 ;;' \
  'esac' \
  'printf "  ✗  HelmRelease     test/example  expected offline failure\\n"' \
  'case "${FAKE_MODE:-expected}" in' \
  '  expected) exit 1 ;;' \
  '  expected-summary) printf "\\n  ✗ 1 passed · 1 failed   0.1s\\n"; exit 1 ;;' \
  '  expected-artifact) printf "  ✗  ArtifactGenerator  flux-system/cluster-apps  expected generator failure\\n  ⊘  ExternalArtifact  flux-system/tools-demo  blocked by generator\\n"; exit 1 ;;' \
  '  summary-mismatch) printf "\\n  ✗ 1 passed · 2 failed   0.1s\\n"; exit 1 ;;' \
  '  unrecognized-kind) printf "  ✗  ConfigMap       test/other  unexpected non-flux failure\\n"; exit 1 ;;' \
  '  unrecognized-blocked) printf "  ⊘  Secret          test/other  blocked by missing\\n"; exit 1 ;;' \
  '  unexpected) printf "  ✗  HelmRelease     test/new  new failure\\n"; exit 1 ;;' \
  '  success) exit 0 ;;' \
  '  secret) printf "ENC[AES256_GCM,data:must-not-leak]\\n"; exit 1 ;;' \
  '  tool-error) exit 2 ;;' \
  'esac' > "${fake}"
chmod +x "${fake}"
printf 'failed\tHelmRelease\ttest/example\texpected offline failure\n' > "${baseline}"

run_check() {
  FAKE_MODE=$1 FLATE_BIN=${fake} FLATE_BASELINE=${baseline} FLATE_PATH=${tmp} \
    "${repo_root}/scripts/check-flate-render" >/dev/null 2>&1
}

run_check expected
run_check expected-summary

printf 'failed\tHelmRelease\ttest/example\texpected offline failure\nfailed\tArtifactGenerator\tflux-system/cluster-apps\texpected generator failure\nblocked\tExternalArtifact\tflux-system/tools-demo\tblocked by generator\n' > "${baseline}"
run_check expected-artifact
printf 'failed\tHelmRelease\ttest/example\texpected offline failure\n' > "${baseline}"
if run_check expected-artifact; then
  echo 'Flate baseline check accepted unexpected ArtifactGenerator/ExternalArtifact failure' >&2
  exit 1
fi

for mode in unexpected success secret tool-error unrecognized-kind unrecognized-blocked summary-mismatch; do
  if run_check "${mode}"; then
    printf 'Flate baseline check accepted mode %s\n' "${mode}" >&2
    exit 1
  fi
done

: > "${baseline}"
if run_check empty-exit-1; then
  echo 'Flate baseline check accepted exit 1 with zero parsed failures' >&2
  exit 1
fi
printf 'failed\tHelmRelease\ttest/example\texpected offline failure\n' > "${baseline}"

printf 'failed\tHelmRelease\ttest/stale\texpected offline failure\n' > "${baseline}"
if run_check expected; then
  echo 'Flate baseline check accepted a stale baseline' >&2
  exit 1
fi

status=0
FAKE_MODE=hang FLATE_TIMEOUT=1s FLATE_BIN=${fake} FLATE_BASELINE=${baseline} FLATE_PATH=${tmp} \
  "${repo_root}/scripts/check-flate-render" >/dev/null 2>"${tmp}/hang.err" || status=$?
if [[ ${status} != 2 ]] || ! grep -Fq 'Flate timed out after 1s' "${tmp}/hang.err"; then
  echo 'Flate baseline check did not stop a hung Flate process' >&2
  exit 1
fi

# Images are read from added lines in every form the report uses: a changed
# value, a list entry and a whole document. Images that only move between
# resources, and values that merely look like references, are left out.
digest=$(printf 'a%.0s' {1..64})
cat > "${tmp}/rendered.diff" <<DIFF
@@ spec.template.spec.containers.app.image @@
# apps/v1/Deployment/tools/changed
! ± value change
- ghcr.io/example/changed:1.0.0@sha256:${digest}
+ ghcr.io/example/changed:1.1.0@sha256:${digest}

@@ spec.template.spec.containers @@
# apps/v1/Deployment/tools/sidecar
! + one list entry added:
+ - name: proxy
+   image: "registry.example:5000/proxy:2"
+   url: https://example.test/path:8080
+   mountPath: /data:ro

@@ (root level) @@
# apps/v1/Deployment/tools/moved-from
! - one document removed:
- spec:
-   containers:
-   - image: ghcr.io/example/moved:1

@@ (root level) @@
# apps/v1/Deployment/tools/moved-to
! + one document added:
+ spec:
+   containers:
+   - image: ghcr.io/example/moved:1
+   - image: busybox
DIFF
added=$("${repo_root}/scripts/flate-diff-images" < "${tmp}/rendered.diff" | jq -c .)
expected="[\"busybox\",\"ghcr.io/example/changed:1.1.0@sha256:${digest}\",\"registry.example:5000/proxy:2\"]"
if [[ ${added} != "${expected}" ]]; then
  printf 'wrong image inventory from the rendered diff:\n%s\n%s\n' "${expected}" "${added}" >&2
  exit 1
fi

echo 'ok: Flate exception baseline fails closed and rendered diffs list their added images'
