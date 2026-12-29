#!/usr/bin/env bash
# shellcheck disable=SC2016 # Flux placeholders are intentionally literal in repository manifests.
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

# shellcheck source=scripts/tests/lib/envoy_assertions.sh
source "$repo_root/scripts/tests/lib/envoy_assertions.sh"

validate_split_app() {
  local app_dir=$1
  local resource_name=$2
  local host_name=$3
  local backend_name=$4
  local backend_port=$5
  local required=$6
  local app="kubernetes/apps/arrs/${app_dir}/app"
  local host="${host_name}.\${HOME_DOMAIN}"
  local oidc_item="${resource_name}-oidc"
  local oidc_secret="${resource_name}-oidc-secret"
  local browser_route="${resource_name}-envoy-browser"
  local api_route="${resource_name}-envoy-api"
  local dns_resource="${app}/service-envoy-dns.yaml"
  local resources=(
    externalsecret-oidc.yaml
    httproute-envoy-api.yaml
    httproute-envoy-browser.yaml
    securitypolicy-oidc.yaml
  )
  local present=0
  local resource

  for resource in "${resources[@]}"; do
    [[ -f "${app}/${resource}" ]] && ((present += 1))
  done

  if ((present == 0)); then
    if [[ $required == true ]]; then
      printf 'required protected-app contract is absent for %s\n' "$resource_name" >&2
      return 1
    fi
    return 0
  fi

  if ((present != ${#resources[@]})); then
    printf 'partial protected-app contract for %s (%d/%d resources)\n' \
      "$resource_name" "$present" "${#resources[@]}" >&2
    return 1
  fi

  for resource in "${resources[@]}"; do
    grep -Fqx -- "- ./${resource}" "$app/kustomization.yaml"
  done

  assert_envoy_internal_httproute \
    "$app/httproute-envoy-api.yaml" \
    "$api_route" \
    "$host" \
    "/api" \
    "$backend_name" \
    "$backend_port" \
    identity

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
      [[ $api_ingress_present == true ]]
      [[ $app_controller == ignore ]]
      [[ $api_controller == ignore ]]
      yq -e '
        .spec.values.ingress.app.annotations."nginx.ingress.kubernetes.io/auth-url" == "http://oauth2-proxy.arrs.svc.cluster.local:4180/oauth2/auth" and
        .spec.values.ingress.app.hosts[0].paths[0].path == "/" and
        .spec.values.ingress.api.hosts[0].paths[0].path == "/api"
      ' "$app/helmrelease.yaml" >/dev/null
      state=cutover-with-nginx-rollback
    else
      [[ -z $app_controller ]]
      [[ -z $api_controller ]]
      state=cutover-retired
    fi
  else
    [[ $app_ingress_present == true ]]
    [[ $api_ingress_present == true ]]
    [[ -z $app_controller ]]
    [[ -z $api_controller ]]
    if grep -Fqx -- '- ./service-envoy-dns.yaml' "$app/kustomization.yaml"; then
      printf 'DNS service is listed without a manifest for %s\n' "$resource_name" >&2
      return 1
    fi
    state=staged
  fi

  printf 'ok: %s Envoy OIDC contract (%s)\n' "$resource_name" "$state"
}

validate_split_app sonarr sonarr sonarr sonarr 80 true
validate_split_app radarr radarr radarr radarr 80 true
validate_split_app radarr-3d radarr-3d radarr-3d radarr-3d 80 true
validate_split_app prowlarr prowlarr prowlarr prowlarr 80 true
validate_split_app sabnzbd sabnzbd sab sabnzbd 80 true
validate_split_app bazarr bazarr bazarr bazarr 6767 true
validate_split_app whisparr whisparr whisparr whisparr 80 true
validate_split_app chaptarr chaptarr chaptarr chaptarr 8789 true
