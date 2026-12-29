#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

# shellcheck source=scripts/tests/lib/envoy_assertions.sh
source "$repo_root/scripts/tests/lib/envoy_assertions.sh"

app=kubernetes/apps/arrs/profilarr/app
route="$app/httproute-envoy-api-hermes.yaml"
policy="$app/securitypolicy-hermes-machine.yaml"

if [[ ! -e $route && ! -e $policy ]]; then
  printf 'ok: Profilarr Hermes machine route contract (full-host-only)\n'
  exit 0
fi

if [[ ! -f $route || ! -f $policy ]]; then
  printf 'error: Profilarr Hermes machine route and authorization policy must appear together\n' >&2
  exit 1
fi

assert_envoy_internal_httproute \
  "$route" \
  "profilarr-envoy-api-hermes" \
  "profilarr.\${HOME_DOMAIN}" \
  "/api" \
  "profilarr" \
  6868 \
  identity \
  '
    .apiVersion == "gateway.networking.k8s.io/v1" and
    .metadata.namespace == "arrs" and
    (.spec.rules[0].matches[0].headers | length) == 1 and
    .spec.rules[0].matches[0].headers[0].name == "X-Api-Key" and
    .spec.rules[0].matches[0].headers[0].type == "RegularExpression" and
    .spec.rules[0].matches[0].headers[0].value == ".+"
  '

yq -e '
  .apiVersion == "gateway.envoyproxy.io/v1alpha1" and
  .kind == "SecurityPolicy" and
  .metadata.name == "profilarr-hermes-machine" and
  .metadata.namespace == "arrs" and
  (.spec.targetRefs | length) == 1 and
  .spec.targetRefs[0].kind == "HTTPRoute" and
  .spec.targetRefs[0].name == "profilarr-envoy-api-hermes" and
  .spec.authorization.defaultAction == "Deny" and
  (.spec.authorization.rules | length) == 1 and
  .spec.authorization.rules[0].name == "allow-hermes-mac" and
  .spec.authorization.rules[0].action == "Allow" and
  (.spec.authorization.rules[0].principal.clientCIDRs | length) == 1 and
  .spec.authorization.rules[0].principal.clientCIDRs[0] == "10.0.10.95/32" and
  (.spec.authorization.rules[0].principal.headers == null) and
  (.spec.oidc == null)
' "$policy" >/dev/null

for resource in httproute-envoy-api-hermes.yaml securitypolicy-hermes-machine.yaml; do
  grep -Fqx -- "- ./$resource" "$app/kustomization.yaml" || {
    printf 'error: Profilarr kustomization must include %s\n' "$resource" >&2
    exit 1
  }
done

# Ensure envoy-internal never trusts pod-CIDR X-Forwarded-For headers that could spoof 10.0.10.95/32.
envoy_config=$(kubectl kustomize kubernetes/apps/network/envoy-gateway/config)
printf '%s\n' "$envoy_config" | yq -o=json -N eval-all '[.]' - | jq -e '
  [ .[] | select(.kind == "ClientTrafficPolicy" and .metadata.name == "envoy-internal") ] |
  length == 1 and
  .[0].spec.targetSelectors == null and
  (.[0].spec.targetRefs | length) == 1 and
  .[0].spec.targetRefs[0].kind == "Gateway" and
  .[0].spec.targetRefs[0].name == "envoy-internal" and
  .[0].spec.clientIPDetection.xForwardedFor == null and
  .[0].spec.clientIPDetection.directSourceIP != null
' >/dev/null || {
  printf 'error: ClientTrafficPolicy/envoy-internal must use directSourceIP without trusting X-Forwarded-For\n' >&2
  exit 1
}

printf 'ok: Profilarr Hermes machine route contract (header-gated-mac-only)\n'
