#!/usr/bin/env bash
set -euo pipefail

runner="$(git rev-parse --show-toplevel)/scripts/run-parallel"

if output=$(printf '%s\n' '# skipped' 'echo first-output; exit 3' '' 'echo second-output' | "$runner" 2>&1); then
  echo 'FAIL: a failing command did not fail the run' >&2
  exit 1
fi
for expected in 'first-output' 'second-output' 'FAILED: echo first-output; exit 3'; do
  grep -Fq "$expected" <<< "$output" || {
    printf 'FAIL: missing %s in:\n%s\n' "$expected" "$output" >&2
    exit 1
  }
done
"$runner" <<< 'true' >/dev/null
echo 'ok: parallel test runner reports every command and fails closed'
