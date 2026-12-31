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
  local expected_group=${7:-protected-apps}

  oidc_item="$oidc_item" \
  browser_route="$browser_route" \
  oidc_secret="$oidc_secret" \
  host="$host" \
  resource_name="$resource_name" \
  expected_group="$expected_group" \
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
    (.spec.oidc.scopes | length) == 4 and
    .spec.oidc.scopes[0] == "openid" and
    .spec.oidc.scopes[1] == "profile" and
    .spec.oidc.scopes[2] == "email" and
    .spec.oidc.scopes[3] == "groups" and
    .spec.oidc.forwardAccessToken == false and
    .spec.oidc.forwardIDToken == null and
    .spec.oidc.passThroughAuthHeader == false and
    .spec.oidc.cookieConfig.sameSite == "Lax" and
    .spec.oidc.cookieNames.accessToken == (strenv(resource_name) + "-access-token") and
    .spec.oidc.cookieNames.idToken == (strenv(resource_name) + "-id-token") and
    (.spec.jwt.providers | length) == 1 and
    .spec.jwt.providers[0].name == "pocket-id" and
    .spec.jwt.providers[0].issuer == "https://sso.${HOME_DOMAIN}" and
    .spec.jwt.providers[0].remoteJWKS.uri == "https://sso.${HOME_DOMAIN}/.well-known/jwks.json" and
    (.spec.jwt.providers[0].extractFrom.cookies | length) == 1 and
    .spec.jwt.providers[0].extractFrom.cookies[0] == (strenv(resource_name) + "-id-token") and
    .spec.authorization.defaultAction == "Deny" and
    (.spec.authorization.rules | length) == 1 and
    .spec.authorization.rules[0].name == "allow-pocket-id-group" and
    .spec.authorization.rules[0].action == "Allow" and
    .spec.authorization.rules[0].principal.jwt.provider == "pocket-id" and
    (.spec.authorization.rules[0].principal.jwt.claims | length) == 1 and
    .spec.authorization.rules[0].principal.jwt.claims[0].name == "groups" and
    .spec.authorization.rules[0].principal.jwt.claims[0].valueType == "StringArray" and
    (.spec.authorization.rules[0].principal.jwt.claims[0].values | length) == 1 and
    .spec.authorization.rules[0].principal.jwt.claims[0].values[0] == strenv(expected_group)
  ' "$file" >/dev/null
}

assert_envoy_oidc_group_override() {
  local workdir=$1
  local policy_file="${workdir}/group-override-policy.yaml"

  APP=admin-ui \
  HOME_DOMAIN='${HOME_DOMAIN}' \
  POCKETID_GROUP=maude_admin \
  flux envsubst < kubernetes/components/envoy-oidc-protected/securitypolicy-oidc.yaml > "$policy_file"

  assert_envoy_oidc_securitypolicy \
    "$policy_file" \
    "admin-ui-oidc" \
    "admin-ui-envoy-browser" \
    "admin-ui-oidc-secret" \
    'admin-ui.${HOME_DOMAIN}' \
    "admin-ui" \
    "maude_admin"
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

assert_envoy_oidc_pocketid_client() {
  local file=$1
  local oidc_item=$2
  local client_id=$3
  local oidc_secret=$4
  local host=$5
  local expected_group=${6:-protected-apps}

  oidc_item="$oidc_item" \
  client_id="$client_id" \
  oidc_secret="$oidc_secret" \
  host="$host" \
  expected_group="$expected_group" \
  yq -e '
    .kind == "PocketIDOIDCClient" and
    .metadata.name == strenv(oidc_item) and
    .spec.clientID == strenv(client_id) and
    (.spec.callbackUrls | length) == 1 and
    .spec.callbackUrls[0] == ("https://" + strenv(host) + "/oauth2/callback") and
    (.spec.allowedUserGroups | length) == 1 and
    .spec.allowedUserGroups[0].groupName == strenv(expected_group) and
    .spec.isPublic == false and
    .spec.pkceEnabled == true and
    .spec.secret.name == strenv(oidc_secret) and
    .spec.secret.keys.clientID == "client-id" and
    .spec.secret.keys.clientSecret == "client-secret"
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
    .metadata.annotations."external-dns.kubernetes.io/hostname" == strenv(host) and
    .metadata.annotations."external-dns.kubernetes.io/target" == "${IPAM_IP_ENVOY_INTERNAL}" and
    .spec.type == "ExternalName" and
    .spec.externalName == "envoy-internal.network.svc.cluster.local"
  ' "$file" >/dev/null
}

# Render an app kustomization and apply its ks.yaml postBuild.substitute values
# while keeping cluster-level placeholders (such as ${HOME_DOMAIN}) literal.
render_envoy_app_manifests() {
  local ks_path=$1
  local app_dir=$2
  local out_file=$3
  local raw_file="${out_file}.raw"
  local subst_file="${out_file}.env"

  kubectl kustomize "$app_dir" > "$raw_file"
  APP_PATH="./${app_dir#./}" yq -r '
    select(.kind == "Kustomization" and .spec.path == strenv(APP_PATH)) |
    explode(.) |
    .spec.postBuild.substitute // {} |
    to_entries[] |
    .key + "=" + (.value | tostring)
  ' "$ks_path" > "$subst_file"

  python3 - "$subst_file" "$raw_file" "$out_file" <<'PY'
import os
from pathlib import Path
import re
import subprocess
import sys

env = os.environ.copy()
managed = []
for line in Path(sys.argv[1]).read_text().splitlines():
    if "=" in line:
        key, value = line.split("=", 1)
        env[key] = value
        managed.append(key)

def render(text: str) -> str:
    local_env = env.copy()
    for name in re.findall(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text):
        local_env.setdefault(name, "${" + name + "}")
    return subprocess.run(
        ["flux", "envsubst"],
        input=text,
        text=True,
        stdout=subprocess.PIPE,
        env=local_env,
        check=True,
    ).stdout

for _ in range(len(managed) + 1):
    changed = False
    for key in managed:
        updated = render(env[key]).rstrip("\n")
        if updated != env[key]:
            env[key] = updated
            changed = True
    if not changed:
        break

source_text = Path(sys.argv[2]).read_text()
documents = re.split(r"(?m)^---[ \t]*\n", source_text)
rendered_docs = []
for doc in documents:
    if re.search(
        r'(?m)^\s*kustomize\.toolkit\.fluxcd\.io/substitute:\s*(?:"disabled"|disabled)\s*$',
        doc,
    ):
        rendered_docs.append(doc)
    elif re.search(
        r"(?m)^kind:\s*(?:ExternalSecret|HTTPRoute|PocketIDOIDCClient|SecurityPolicy|Service)\s*$",
        doc,
    ):
        rendered_docs.append(render(doc))
    else:
        rendered_docs.append(doc)
Path(sys.argv[3]).write_text("---\n".join(rendered_docs))
PY
}

extract_rendered_resource() {
  local rendered_file=$1
  local kind=$2
  local name=$3
  local out_file=$4
  local count

  count=$(KIND="$kind" NAME="$name" yq ea -r '[.] | map(select(.kind == strenv(KIND) and .metadata.name == strenv(NAME))) | length' "$rendered_file")
  if [[ $count != 1 ]]; then
    return 1
  fi
  KIND="$kind" NAME="$name" yq -N 'select(.kind == strenv(KIND) and .metadata.name == strenv(NAME))' "$rendered_file" > "$out_file"
}
