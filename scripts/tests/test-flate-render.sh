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

echo 'ok: Flate exception baseline fails closed'
