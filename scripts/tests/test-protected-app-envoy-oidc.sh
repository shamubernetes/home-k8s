#!/usr/bin/env bash
# shellcheck disable=SC2016 # Flux placeholders are intentionally literal in repository manifests.
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"

# shellcheck source=scripts/tests/lib/envoy_assertions.sh
source "$repo_root/scripts/tests/lib/envoy_assertions.sh"

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

validate_split_app() {
  local app_dir=$1
  local resource_name=$2
  local host_name=$3
  local backend_name=$4
  local backend_port=$5
  local required=$6
  local ks_path="kubernetes/apps/arrs/${app_dir}/ks.yaml"
  local app="kubernetes/apps/arrs/${app_dir}/app"
  local host="${host_name}.\${HOME_DOMAIN}"
  local oidc_item="${resource_name}-oidc"
  local oidc_secret="${resource_name}-oidc-secret"
  local browser_route="${resource_name}-envoy-browser"
  local api_route="${resource_name}-envoy-api"
  local dns_service="${resource_name}-envoy-dns"
  local work="${tmpdir}/${resource_name}"
  local rendered="${work}/rendered.yaml"
  mkdir -p "$work"

  render_envoy_app_manifests "$ks_path" "$app" "$rendered"

  local present=0
  extract_rendered_resource "$rendered" ExternalSecret "$oidc_item" "$work/es.yaml" && ((present += 1)) || true
  extract_rendered_resource "$rendered" HTTPRoute "$api_route" "$work/api.yaml" && ((present += 1)) || true
  extract_rendered_resource "$rendered" HTTPRoute "$browser_route" "$work/browser.yaml" && ((present += 1)) || true
  extract_rendered_resource "$rendered" SecurityPolicy "$oidc_item" "$work/policy.yaml" && ((present += 1)) || true

  if ((present == 0)); then
    if [[ $required == true ]]; then
      printf 'required protected-app contract is absent for %s\n' "$resource_name" >&2
      return 1
    fi
    return 0
  fi

  if ((present != 4)); then
    printf 'partial protected-app contract for %s (%d/4 resources)\n' \
      "$resource_name" "$present" >&2
    return 1
  fi

  assert_envoy_internal_httproute \
    "$work/api.yaml" \
    "$api_route" \
    "$host" \
    "/api" \
    "$backend_name" \
    "$backend_port" \
    identity

  assert_envoy_internal_httproute \
    "$work/browser.yaml" \
    "$browser_route" \
    "$host" \
    "/" \
    "$backend_name" \
    "$backend_port" \
    browser

  assert_envoy_oidc_securitypolicy \
    "$work/policy.yaml" \
    "$oidc_item" \
    "$browser_route" \
    "$oidc_secret" \
    "$host" \
    "$resource_name"

  assert_envoy_oidc_externalsecret \
    "$work/es.yaml" \
    "$oidc_item" \
    "$oidc_secret"

  local app_controller api_controller app_ingress_present api_ingress_present state
  app_controller=$(yq -r '.spec.values.ingress.app.annotations."external-dns.kubernetes.io/controller" // ""' "$app/helmrelease.yaml")
  api_controller=$(yq -r '.spec.values.ingress.api.annotations."external-dns.kubernetes.io/controller" // ""' "$app/helmrelease.yaml")
  app_ingress_present=$(yq -r '.spec.values.ingress.app != null' "$app/helmrelease.yaml")
  api_ingress_present=$(yq -r '.spec.values.ingress.api != null' "$app/helmrelease.yaml")

  if extract_rendered_resource "$rendered" Service "$dns_service" "$work/dns.yaml"; then
    assert_envoy_dns_service "$work/dns.yaml" "$resource_name" "$host"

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

assert_envoy_oidc_group_override "$tmpdir"
printf 'ok: envoy-oidc-protected custom POCKETID_GROUP override contract\n'
