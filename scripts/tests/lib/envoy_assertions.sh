#!/usr/bin/env bash
# shellcheck shell=bash
# shellcheck disable=SC2016 # Flux placeholders are intentionally literal in repository manifests.
# Shared Envoy Gateway OIDC and internal HTTPRoute assertions for shell tests.

ENVOY_IDENTITY_HEADERS=(
  X-Auth-Request-User
  X-Auth-Request-Email
  X-Auth-Request-Groups
)

ENVOY_INTERNAL_PARENT_REF_EXPR='
  (.spec.parentRefs | length) == 1 and
  .spec.parentRefs[0].group == "gateway.networking.k8s.io" and
  .spec.parentRefs[0].kind == "Gateway" and
  .spec.parentRefs[0].name == "envoy-internal" and
  .spec.parentRefs[0].namespace == "network" and
  .spec.parentRefs[0].sectionName == "https"
'

assert_envoy_internal_httproute() {
  local file=$1
  local route_name=$2
  local host=$3
  local path_value=$4
  local backend_name=$5
  local backend_port=$6
  local strip_mode=$7
  local extra_expr=${8:-true}
  local header_expr

  case "$strip_mode" in
    identity)
      header_expr="
        (.spec.rules[0].filters[0].requestHeaderModifier.remove | length) == 3 and
        .spec.rules[0].filters[0].requestHeaderModifier.remove[0] == \"${ENVOY_IDENTITY_HEADERS[0]}\" and
        .spec.rules[0].filters[0].requestHeaderModifier.remove[1] == \"${ENVOY_IDENTITY_HEADERS[1]}\" and
        .spec.rules[0].filters[0].requestHeaderModifier.remove[2] == \"${ENVOY_IDENTITY_HEADERS[2]}\"
      "
      ;;
    browser)
      header_expr="
        (.spec.rules[0].filters[0].requestHeaderModifier.remove | length) == 4 and
        .spec.rules[0].filters[0].requestHeaderModifier.remove[0] == \"Authorization\" and
        .spec.rules[0].filters[0].requestHeaderModifier.remove[1] == \"${ENVOY_IDENTITY_HEADERS[0]}\" and
        .spec.rules[0].filters[0].requestHeaderModifier.remove[2] == \"${ENVOY_IDENTITY_HEADERS[1]}\" and
        .spec.rules[0].filters[0].requestHeaderModifier.remove[3] == \"${ENVOY_IDENTITY_HEADERS[2]}\"
      "
      ;;
    *)
      printf 'unknown strip_mode: %s\n' "$strip_mode" >&2
      return 1
      ;;
  esac

  route_name="$route_name" \
  host="$host" \
  path_value="$path_value" \
  backend_name="$backend_name" \
  backend_port="$backend_port" \
  yq -e "
    .kind == \"HTTPRoute\" and
    .metadata.name == strenv(route_name) and
    (.spec.hostnames | length) == 1 and
    .spec.hostnames[0] == strenv(host) and
    ${ENVOY_INTERNAL_PARENT_REF_EXPR} and
    (.spec.rules | length) == 1 and
    (.spec.rules[0].matches | length) == 1 and
    .spec.rules[0].matches[0].path.type == \"PathPrefix\" and
    .spec.rules[0].matches[0].path.value == strenv(path_value) and
    (.spec.rules[0].backendRefs | length) == 1 and
    .spec.rules[0].backendRefs[0].group == \"\" and
    .spec.rules[0].backendRefs[0].kind == \"Service\" and
    .spec.rules[0].backendRefs[0].name == strenv(backend_name) and
    .spec.rules[0].backendRefs[0].port == (strenv(backend_port) | tonumber) and
    (.spec.rules[0].filters | length) == 1 and
    .spec.rules[0].filters[0].type == \"RequestHeaderModifier\" and
    ${header_expr} and
    (${extra_expr})
  " "$file" >/dev/null
}

assert_envoy_oidc_securitypolicy() {
  local file=$1
  local oidc_item=$2
  local browser_route=$3
  local oidc_secret=$4
  local host=$5
  local resource_name=$6

  oidc_item="$oidc_item" \
  browser_route="$browser_route" \
  oidc_secret="$oidc_secret" \
  host="$host" \
  resource_name="$resource_name" \
  yq -e '
    .kind == "SecurityPolicy" and
    .metadata.name == strenv(oidc_item) and
    (.spec.targetRefs | length) == 1 and
    .spec.targetRefs[0].group == "gateway.networking.k8s.io" and
    .spec.targetRefs[0].kind == "HTTPRoute" and
    .spec.targetRefs[0].name == strenv(browser_route) and
    .spec.oidc.provider.issuer == "https://sso.${HOME_DOMAIN}" and
    .spec.oidc.clientIDRef.name == strenv(oidc_secret) and
    .spec.oidc.clientSecret.name == strenv(oidc_secret) and
    .spec.oidc.redirectURL == ("https://" + strenv(host) + "/oauth2/callback") and
    .spec.oidc.logoutPath == "/oauth2/logout" and
    (.spec.oidc.scopes | length) == 3 and
    .spec.oidc.scopes[0] == "openid" and
    .spec.oidc.scopes[1] == "profile" and
    .spec.oidc.scopes[2] == "email" and
    .spec.oidc.forwardAccessToken == false and
    .spec.oidc.forwardIDToken == null and
    .spec.oidc.passThroughAuthHeader == false and
    .spec.oidc.cookieConfig.sameSite == "Lax" and
    .spec.oidc.cookieNames.accessToken == (strenv(resource_name) + "-access-token") and
    .spec.oidc.cookieNames.idToken == (strenv(resource_name) + "-id-token")
  ' "$file" >/dev/null
}

assert_envoy_oidc_externalsecret() {
  local file=$1
  local oidc_item=$2
  local oidc_secret=$3

  oidc_item="$oidc_item" \
  oidc_secret="$oidc_secret" \
  yq -e '
    .kind == "ExternalSecret" and
    .metadata.name == strenv(oidc_item) and
    .spec.secretStoreRef.kind == "ClusterSecretStore" and
    .spec.secretStoreRef.name == "op-secret-store" and
    .spec.target.name == strenv(oidc_secret) and
    .spec.target.creationPolicy == "Owner" and
    .spec.target.deletionPolicy == "Retain" and
    (.spec.data | length) == 2 and
    .spec.data[0].secretKey == "client-id" and
    .spec.data[0].remoteRef.key == strenv(oidc_item) and
    .spec.data[0].remoteRef.property == "client-id" and
    .spec.data[1].secretKey == "client-secret" and
    .spec.data[1].remoteRef.key == strenv(oidc_item) and
    .spec.data[1].remoteRef.property == "client-secret"
  ' "$file" >/dev/null
}

assert_envoy_dns_service() {
  local file=$1
  local resource_name=$2
  local host=$3

  resource_name="$resource_name" \
  host="$host" \
  yq -e '
    .kind == "Service" and
    .metadata.name == (strenv(resource_name) + "-envoy-dns") and
    .metadata.annotations."external-dns.alpha.kubernetes.io/hostname" == strenv(host) and
    .metadata.annotations."external-dns.alpha.kubernetes.io/target" == "${IPAM_IP_ENVOY_INTERNAL}" and
    .spec.type == "ExternalName" and
    .spec.externalName == "envoy-internal.network.svc.cluster.local"
  ' "$file" >/dev/null
}
