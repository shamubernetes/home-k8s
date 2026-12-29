#!/usr/bin/env bash
# shellcheck disable=SC2016 # Flux placeholders are intentionally literal in repository manifests.
set -euo pipefail
repo_root=$(git rev-parse --show-toplevel); cd "$repo_root"
# shellcheck source=scripts/tests/lib/envoy_assertions.sh
source "$repo_root/scripts/tests/lib/envoy_assertions.sh"
validate_full_host() {
  local category=$1 app_dir=$2 resource_name=$3 host_name=$4 backend_name=$5 backend_port=$6
  local app="kubernetes/apps/${category}/${app_dir}/app"
  local host="${host_name}.\${HOME_DOMAIN}"
  local oidc_item="${resource_name}-oidc" oidc_secret="${resource_name}-oidc-secret"
  local browser_route="${resource_name}-envoy-browser" dns_resource="${app}/service-envoy-dns.yaml"
  local resources=(externalsecret-oidc.yaml httproute-envoy-browser.yaml securitypolicy-oidc.yaml)
  local present=0 resource
  for resource in "${resources[@]}"; do [[ -f "${app}/${resource}" ]] && ((present+=1)); done
  if ((present==0)); then return 0; fi
  if ((present!=${#resources[@]})); then printf 'partial full-host OIDC contract for %s\n' "$resource_name" >&2; return 1; fi
  for resource in "${resources[@]}"; do grep -Fqx -- "- ./${resource}" "$app/kustomization.yaml"; done
  [[ ! -f "$app/httproute-envoy-api.yaml" ]]
  if grep -Fqx -- '- ./httproute-envoy-api.yaml' "$app/kustomization.yaml"; then
    printf 'unsafe API bypass listed for full-host application %s\n' "$resource_name" >&2; return 1
  fi
  assert_envoy_internal_httproute \
    "$app/httproute-envoy-browser.yaml" \
    "$browser_route" \
    "$host" \
    "/" \
    "$backend_name" \
    "$backend_port" \
    browser
  assert_envoy_oidc_securitypolicy \
    "$app/securitypolicy-oidc.yaml" \
    "$oidc_item" \
    "$browser_route" \
    "$oidc_secret" \
    "$host" \
    "$resource_name"
  assert_envoy_oidc_externalsecret \
    "$app/externalsecret-oidc.yaml" \
    "$oidc_item" \
    "$oidc_secret"
  local app_controller api_controller app_ingress_present api_ingress_present state
  app_controller=$(yq -r '.spec.values.ingress.app.annotations."external-dns.alpha.kubernetes.io/controller" // ""' "$app/helmrelease.yaml")
  api_controller=$(yq -r '.spec.values.ingress.api.annotations."external-dns.alpha.kubernetes.io/controller" // ""' "$app/helmrelease.yaml")
  app_ingress_present=$(yq -r '.spec.values.ingress.app != null' "$app/helmrelease.yaml")
  api_ingress_present=$(yq -r '.spec.values.ingress.api != null' "$app/helmrelease.yaml")
  if [[ -f $dns_resource ]]; then
    grep -Fqx -- '- ./service-envoy-dns.yaml' "$app/kustomization.yaml"
    assert_envoy_dns_service "$dns_resource" "$resource_name" "$host"
    if [[ $app_ingress_present == true || $api_ingress_present == true ]]; then
      [[ $app_ingress_present == true ]]
      [[ $app_controller == ignore ]]
      if [[ $api_ingress_present == true ]]; then [[ $api_controller == ignore ]]; fi
      yq -e '.spec.values.ingress.app.annotations."nginx.ingress.kubernetes.io/auth-url" == "http://oauth2-proxy.arrs.svc.cluster.local:4180/oauth2/auth" and .spec.values.ingress.app.hosts[0].paths[0].path == "/"' "$app/helmrelease.yaml" >/dev/null
      state=cutover-with-nginx-rollback
    else
      [[ -z $app_controller ]]
      [[ -z $api_controller ]]
      state=cutover-retired
    fi
  else
    [[ $app_ingress_present == true ]]
    [[ -z $app_controller ]]
    state=staged
  fi
  printf 'ok: %s full-host Envoy OIDC contract (%s)\n' "$resource_name" "$state"
}
validate_full_host arrs listenarr listenarr listenarr listenarr 4545
validate_full_host arrs profilarr profilarr profilarr profilarr 6868
