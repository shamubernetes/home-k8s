#!/usr/bin/env bash
# shellcheck disable=SC2016 # Flux placeholders are intentionally literal in repository manifests.
set -euo pipefail
repo_root=$(git rev-parse --show-toplevel); cd "$repo_root"
# shellcheck source=scripts/tests/lib/envoy_assertions.sh
source "$repo_root/scripts/tests/lib/envoy_assertions.sh"

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

validate_full_host() {
  local category=$1 app_dir=$2 resource_name=$3 host_name=$4 backend_name=$5 backend_port=$6
  local cred_source=${7:-externalsecret} client_id=${8:-}
  local ks_path="kubernetes/apps/${category}/${app_dir}/ks.yaml"
  local app="kubernetes/apps/${category}/${app_dir}/app"
  local host="${host_name}.\${HOME_DOMAIN}"
  local oidc_item="${resource_name}-oidc"
  local oidc_secret="${resource_name}-oidc-secret"
  local browser_route="${resource_name}-envoy-browser" api_route="${resource_name}-envoy-api"
  local dns_service="${resource_name}-envoy-dns"
  local work="${tmpdir}/${resource_name}"
  local rendered="${work}/rendered.yaml"
  mkdir -p "$work"

  if [[ $cred_source == operator ]]; then
    oidc_secret="${resource_name}-oidc-credentials"
  fi

  render_envoy_app_manifests "$ks_path" "$app" "$rendered"

  local present=0
  if [[ $cred_source == operator ]]; then
    extract_rendered_resource "$rendered" PocketIDOIDCClient "$oidc_item" "$work/client.yaml" && ((present += 1)) || true
    if extract_rendered_resource "$rendered" ExternalSecret "$oidc_item" "$work/es.yaml"; then
      printf 'unexpected legacy ExternalSecret %s rendered alongside PocketIDOIDCClient for %s\n' "$oidc_item" "$resource_name" >&2
      return 1
    fi
  else
    extract_rendered_resource "$rendered" ExternalSecret "$oidc_item" "$work/es.yaml" && ((present += 1)) || true
  fi
  extract_rendered_resource "$rendered" HTTPRoute "$browser_route" "$work/browser.yaml" && ((present += 1)) || true
  extract_rendered_resource "$rendered" SecurityPolicy "$oidc_item" "$work/policy.yaml" && ((present += 1)) || true
  if ((present == 0)); then return 0; fi
  if ((present != 3)); then printf 'partial full-host OIDC contract for %s\n' "$resource_name" >&2; return 1; fi

  if [[ -f "$app/httproute-envoy-api.yaml" ]] ||
     grep -Fq -- 'envoy-oidc-api-route' "$app/kustomization.yaml" ||
     extract_rendered_resource "$rendered" HTTPRoute "$api_route" "$work/api.yaml"; then
    printf 'unsafe API bypass rendered or listed for full-host application %s\n' "$resource_name" >&2
    return 1
  fi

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
  if [[ $cred_source == operator ]]; then
    assert_envoy_oidc_pocketid_client \
      "$work/client.yaml" \
      "$oidc_item" \
      "$client_id" \
      "$oidc_secret" \
      "$host"
  else
    assert_envoy_oidc_externalsecret \
      "$work/es.yaml" \
      "$oidc_item" \
      "$oidc_secret"
  fi

  local app_controller api_controller app_ingress_present api_ingress_present state
  app_controller=$(yq -r '.spec.values.ingress.app.annotations."external-dns.kubernetes.io/controller" // ""' "$app/helmrelease.yaml")
  api_controller=$(yq -r '.spec.values.ingress.api.annotations."external-dns.kubernetes.io/controller" // ""' "$app/helmrelease.yaml")
  app_ingress_present=$(yq -r '.spec.values.ingress.app != null' "$app/helmrelease.yaml")
  api_ingress_present=$(yq -r '.spec.values.ingress.api != null' "$app/helmrelease.yaml")
  if extract_rendered_resource "$rendered" Service "$dns_service" "$work/dns.yaml"; then
    assert_envoy_dns_service "$work/dns.yaml" "$resource_name" "$host"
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
validate_full_host arrs listenarr listenarr listenarr listenarr 4545 operator listenarr-envoy
validate_full_host arrs profilarr profilarr profilarr profilarr 6868
