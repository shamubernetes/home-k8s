#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT
mkdir -p "$tmpdir/bin"

cat > "$tmpdir/bin/helm" <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
count=0
[[ ! -f $FAKE_HELM_COUNT ]] || count=$(< "$FAKE_HELM_COUNT")
count=$((count + 1))
printf '%s\n' "$count" > "$FAKE_HELM_COUNT"
printf 'attempt-%s\n' "$count"
[[ -z ${FAKE_HELM_STDERR:-} ]] || printf '%s\n' "$FAKE_HELM_STDERR" >&2
if [[ -n ${FAKE_HELM_HANG:-} ]]; then
  # A helper process holds Helm's stderr open and outlives a kill of Helm alone.
  (sleep 5; touch "$FAKE_HELM_HANG")
  exit 0
fi
if (( count < ${FAKE_HELM_SUCCEED_ON:-999} )); then
  exit "${FAKE_HELM_STATUS:-42}"
fi
SCRIPT
chmod +x "$tmpdir/bin/helm"

export PATH="$tmpdir/bin:$PATH"
export FAKE_HELM_COUNT="$tmpdir/count"
export HELM_TEMPLATE_RETRY_DELAY_SECONDS=0
export FAKE_HELM_SUCCEED_ON=3

scripts/helm-template-retry --output "$tmpdir/output.yaml" -- template test chart
[[ $(< "$tmpdir/count") == 3 ]]
[[ $(< "$tmpdir/output.yaml") == attempt-3 ]]

rm -f "$tmpdir/count"
printf 'stale\n' > "$tmpdir/failure.yaml"
export FAKE_HELM_SUCCEED_ON=999
set +e
scripts/helm-template-retry --output "$tmpdir/failure.yaml" -- template test chart >/dev/null 2>&1
status=$?
set -e
[[ $status == 42 ]]
[[ $(< "$tmpdir/count") == 3 ]]
[[ ! -e $tmpdir/failure.yaml ]]

# A chart or values error fails at once and keeps Helm's status and message.
rm -f "$tmpdir/count"
set +e
FAKE_HELM_STDERR='Error: parse error at (demo/templates/x.yaml:1): missing value for if' \
  scripts/helm-template-retry --output "$tmpdir/failure.yaml" -- template test chart \
  >/dev/null 2>"$tmpdir/permanent.err"
status=$?
set -e
[[ $status == 42 ]]
[[ $(< "$tmpdir/count") == 1 ]]
grep -Fq 'missing value for if' "$tmpdir/permanent.err"

# A download error keeps its retries.
rm -f "$tmpdir/count"
if FAKE_HELM_STDERR='Error: looks like "https://charts.example.test" is not a valid chart repository or cannot be reached' \
  scripts/helm-template-retry --output "$tmpdir/failure.yaml" -- template test chart >/dev/null 2>&1; then
  exit 1
fi
[[ $(< "$tmpdir/count") == 3 ]]

set +e
FAKE_HELM_HANG=$tmpdir/survived HELM_TEMPLATE_ATTEMPTS=1 HELM_TEMPLATE_TIMEOUT=1s \
  scripts/helm-template-retry --output "$tmpdir/failure.yaml" -- template test chart \
  </dev/null >/dev/null 2>"$tmpdir/timeout.err"
status=$?
set -e
[[ $status == 124 ]]
grep -Fq 'helm timed out after 1s' "$tmpdir/timeout.err"
[[ ! -e $tmpdir/survived ]] || {
  echo 'the timeout waited for a process that Helm had started' >&2
  exit 1
}

if HELM_TEMPLATE_ATTEMPTS=0 scripts/helm-template-retry \
  --output "$tmpdir/invalid.yaml" -- template test chart >/dev/null 2>&1; then
  echo 'invalid retry count was accepted' >&2
  exit 1
fi

grep -Fq 'scripts/helm-template-retry' scripts/validate-app
grep -Fq 'scripts/helm-template-retry' scripts/tests/test-validation.sh
grep -Fq 'scripts/helm-template-retry' scripts/tests/test-arc-capacity.sh
grep -Fq 'scripts/helm-template-retry' scripts/tests/test-tuppr-osd-alerts.py
grep -Fq 'scripts/helm-template-retry' scripts/tests/test-kopiur-prometheusrule.py
printf 'ok: Helm rendering retries producer failures and publishes atomically\n'
