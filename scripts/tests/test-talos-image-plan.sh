#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

base_sha=1111111111111111111111111111111111111111
head_sha=2222222222222222222222222222222222222222
trigger_id='pull_request_target:42:synchronize:2026-07-29T00:33:35Z'
image='ghcr.io/example/app:v2@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
printf '%s\n' '["ghcr.io/example/app:v1@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]' > "$tmpdir/base.json"
printf '["%s"]\n' "$image" > "$tmpdir/head.json"

scripts/talos-image-plan build \
  --base-inventory "$tmpdir/base.json" \
  --head-inventory "$tmpdir/head.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$head_sha" \
  --trigger-id "$trigger_id" \
  --output "$tmpdir/plan.json"

actual=$(scripts/talos-image-plan verify \
  --plan "$tmpdir/plan.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$head_sha" \
  --trigger-id "$trigger_id")
[[ $actual == "[\"${image}\"]" ]]

if scripts/talos-image-plan verify \
  --plan "$tmpdir/plan.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$head_sha" \
  --trigger-id 'pull_request_target:42:reopened:2026-07-29T00:34:00Z' \
  >/dev/null 2>&1; then
  echo 'mismatched trigger correlation was accepted' >&2
  exit 1
fi

cat > "$tmpdir/same-sha-plan.json" <<EOF
{
  "base_sha": "${base_sha}",
  "head_sha": "${base_sha}",
  "images": ["${image}"],
  "pull_request": 42,
  "repository": "shamubernetes/home-k8s",
  "schema_version": 2,
  "trigger_id": "${trigger_id}"
}
EOF
if stderr=$(scripts/talos-image-plan verify \
  --plan "$tmpdir/same-sha-plan.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$base_sha" \
  --trigger-id "$trigger_id" 2>&1 >/dev/null); then
  echo 'equal base_sha and head_sha plan was accepted by verify' >&2
  exit 1
fi
case "$stderr" in
  *'base_sha and head_sha must differ'*) ;;
  *)
    printf 'unexpected equal-sha verify error: %s\n' "$stderr" >&2
    exit 1
    ;;
esac

printf '%s\n' '["example/app:v2@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]' > "$tmpdir/head.json"
scripts/talos-image-plan build \
  --base-inventory "$tmpdir/base.json" \
  --head-inventory "$tmpdir/head.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$head_sha" \
  --trigger-id "$trigger_id" \
  --output "$tmpdir/plan.json"
grep -Fq 'docker.io/example/app' "$tmpdir/plan.json"

printf '%s\n' '["gsoci.azurecr.io/giantswarm/silence-operator:0.23.0@sha256:d4fc0f8c1b55bec5ff4367338067b20ee29e1878e9ea9649578fa19f5d0b653c"]' > "$tmpdir/head.json"
scripts/talos-image-plan build \
  --base-inventory "$tmpdir/base.json" \
  --head-inventory "$tmpdir/head.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$head_sha" \
  --trigger-id "$trigger_id" \
  --output "$tmpdir/plan.json"
grep -Fq 'gsoci.azurecr.io/giantswarm/silence-operator:0.23.0@sha256:' "$tmpdir/plan.json"

printf '%s\n' '["ghcr.io/example/app:v2"]' > "$tmpdir/head.json"
if scripts/talos-image-plan build \
  --base-inventory "$tmpdir/base.json" \
  --head-inventory "$tmpdir/head.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$head_sha" \
  --trigger-id "$trigger_id" \
  --output "$tmpdir/plan.json" >/dev/null 2>&1; then
  echo 'mutable image was accepted' >&2
  exit 1
fi

printf '%s\n' '["evil.example/app:v2@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]' > "$tmpdir/head.json"
if scripts/talos-image-plan build \
  --base-inventory "$tmpdir/base.json" \
  --head-inventory "$tmpdir/head.json" \
  --repository shamubernetes/home-k8s \
  --pull-request 42 \
  --base-sha "$base_sha" \
  --head-sha "$head_sha" \
  --trigger-id "$trigger_id" \
  --output "$tmpdir/plan.json" >/dev/null 2>&1; then
  echo 'unapproved registry was accepted' >&2
  exit 1
fi

printf 'ok: Talos image plans bind trusted metadata to immutable approved images\n'
