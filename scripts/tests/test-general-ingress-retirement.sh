#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

check_no_ingress_manifests() {
  local root=$1
  local file output rc matches
  local -a files=()

  if output=$(grep -R -l -F --include='*.yaml' --include='*.yml' 'Ingress' "$root"); then
    while IFS= read -r file; do
      [[ -n $file ]] && files+=("$file")
    done <<< "$output"
  else
    rc=$?
    (( rc == 1 )) || return 2
  fi

  if ((${#files[@]} > 0)); then
    matches=$(yq -N 'select(.apiVersion == "networking.k8s.io/v1" and .kind == "Ingress") | filename' "${files[@]}") || return 2
    if [[ -n $matches ]]; then
      printf '%s\n' "$matches" | sort -u
      return 1
    fi
  fi
  return 0
}

[[ ! -d kubernetes/apps/network/ingress-nginx ]] || fail 'legacy ingress-nginx app directory still exists'

if ! check_no_ingress_manifests kubernetes; then
  fail 'Kubernetes Ingress manifests are forbidden after Envoy cutover'
fi

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT
mkdir -p "$tmpdir/multi" "$tmpdir/clean"
cat > "$tmpdir/multi/two-ingresses.yaml" <<'YAML'
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: first
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: second
YAML
cat > "$tmpdir/clean/networkpolicy.yaml" <<'YAML'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-ingress-policy
spec:
  policyTypes:
  - Ingress
YAML

multi_rc=0
multi_output=$(check_no_ingress_manifests "$tmpdir/multi") || multi_rc=$?
if (( multi_rc != 1 )) || [[ $multi_output != "$tmpdir/multi/two-ingresses.yaml" ]]; then
  fail "multi-document Ingress regression guard did not reject two-Ingress fixture (rc=$multi_rc, output=$multi_output)"
fi
if ! check_no_ingress_manifests "$tmpdir/clean"; then
  fail 'Ingress guard falsely rejected a non-Ingress manifest mentioning Ingress'
fi

if grep -R -n -E --include='*.yaml' --include='*.yml' 'nginx\.ingress\.kubernetes\.io|kubernetes\.io/ingress\.class|ingress-nginx-(internal|external)' kubernetes; then
  fail 'legacy ingress-nginx annotations or controller dependencies remain'
fi

if grep -R -n 'ingress-nginx-external-controller' kubernetes/apps/network/cloudflared; then
  fail 'Cloudflared still points at ingress-nginx'
fi

if ! grep -R -q 'path: ./kubernetes/apps/network/envoy-gateway/certificates' kubernetes/apps/network/envoy-gateway; then
  fail 'wildcard certificate ownership is not under Envoy Gateway'
fi

printf 'ok: general Ingress and ingress-nginx retirement contract\n'
