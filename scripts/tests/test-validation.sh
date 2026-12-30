#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
fixtures="${repo_root}/scripts/tests/fixtures"
resolver="${repo_root}/scripts/resolve-helmrelease-chart"
values_resolver="${repo_root}/scripts/resolve-helmrelease-values"
image_check="${repo_root}/scripts/check-image-pins"
document_check="${repo_root}/scripts/check-kubernetes-documents"
postrender="${repo_root}/scripts/apply-helmrelease-postrenderers"
helm_template_retry="${repo_root}/scripts/helm-template-retry"
runtime_resolver="${repo_root}/scripts/resolve-helmrelease-runtime"
tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT
helmreleases="${tmpdir}/helmreleases.yaml"
source_url=$(git remote get-url origin)
SOURCE_URL="$source_url" yq '
  (select(.kind == "GitRepository" and .metadata.name == "home-kubernetes").spec.url) = strenv(SOURCE_URL)
' "$fixtures/helmreleases.yaml" > "$helmreleases"

assert_eq() {
  local expected=$1 actual=$2 label=$3
  if [[ $actual != "$expected" ]]; then
    printf 'FAIL %s\nexpected: %q\nactual:   %q\n' "$label" "$expected" "$actual" >&2
    exit 1
  fi
}

actual=$($resolver "$helmreleases" inline tools)
assert_eq 'app-template' "$(jq -r '.chart' <<< "$actual")" 'inline HelmRepository chart'
assert_eq '4.6.2' "$(jq -r '.version' <<< "$actual")" 'inline HelmRepository version'
assert_eq 'https://bjw-s-labs.github.io/helm-charts' "$(jq -r '.repository_url' <<< "$actual")" 'inline HelmRepository url'
inline_chart=$(jq -er '.chart' <<< "$actual")
inline_version=$(jq -r '.version' <<< "$actual")
inline_repo=$(jq -r '.repository_url' <<< "$actual")
$helm_template_retry --output "${tmpdir}/inline-render.yaml" -- \
  template inline-test "$inline_chart" --version "$inline_version" --repo "$inline_repo"
$document_check "${tmpdir}/inline-render.yaml"

yq 'del((select(.kind == "HelmRelease" and .metadata.name == "inline").spec.chart.spec.version))' \
  "$helmreleases" > "${tmpdir}/inline-unversioned.yaml"
actual=$($resolver "${tmpdir}/inline-unversioned.yaml" inline tools)
assert_eq 'app-template' "$(jq -r '.chart' <<< "$actual")" 'unversioned HTTP HelmRepository chart'
assert_eq '' "$(jq -r '.version' <<< "$actual")" 'unversioned HTTP HelmRepository empty version'
assert_eq 'https://bjw-s-labs.github.io/helm-charts' "$(jq -r '.repository_url' <<< "$actual")" 'unversioned HTTP HelmRepository url'

actual=$($resolver "$helmreleases" tagged tools)
assert_eq 'oci://docker.io/envoyproxy/gateway-helm' "$(jq -r '.chart' <<< "$actual")" 'tagged OCIRepository chartRef chart'
assert_eq '1.8.1' "$(jq -r '.version' <<< "$actual")" 'tagged OCIRepository chartRef version'
assert_eq '' "$(jq -r '.repository_url' <<< "$actual")" 'tagged OCIRepository chartRef url'
tagged_chart=$(jq -er '.chart' <<< "$actual")
tagged_version=$(jq -r '.version' <<< "$actual")
$helm_template_retry --output "${tmpdir}/tagged-unpinned.yaml" -- \
  template tagged-test "$tagged_chart" --version "$tagged_version"
if $image_check "${tmpdir}/tagged-unpinned.yaml" >/dev/null 2>&1; then
  echo 'FAIL Helm-rendered unpinned chart image was accepted' >&2
  exit 1
fi
$helm_template_retry --output "${tmpdir}/tagged-pinned.yaml" -- \
  template tagged-test "$tagged_chart" --version "$tagged_version" \
  --set deployment.envoyGateway.image.repository=docker.io/envoyproxy/gateway \
  --set-string 'deployment.envoyGateway.image.tag=v1.8.1@sha256:497df13b71f4e544c7e80414873041e291776c28cd788bcbee0d18421fa5db98'
$image_check "${tmpdir}/tagged-pinned.yaml"

actual=$($resolver "$helmreleases" digested tools)
assert_eq 'oci://ghcr.io/maudecode/charts/cowbell@sha256:ec37f48d0b97617c4997cab64779ae9ff8f5c8af7f22eeb3d9a91998cb570fe4' \
  "$(jq -r '.chart' <<< "$actual")" 'digest OCIRepository chartRef chart'
assert_eq '' "$(jq -r '.version' <<< "$actual")" 'digest OCIRepository chartRef version'
assert_eq '' "$(jq -r '.repository_url' <<< "$actual")" 'digest OCIRepository chartRef url'

actual=$($resolver "$helmreleases" semver tools)
assert_eq 'oci://ghcr.io/rafaribe/homelab-assistant-crds' "$(jq -r '.chart' <<< "$actual")" 'semver OCIRepository chartRef chart'
assert_eq '0.2.x' "$(jq -r '.version' <<< "$actual")" 'semver OCIRepository chartRef version'
assert_eq '' "$(jq -r '.repository_url' <<< "$actual")" 'semver OCIRepository chartRef url'

actual=$($resolver "$helmreleases" local-git tools)
local_chart=$(cd -- "${repo_root}/scripts/tests/fixtures/local-chart" && pwd -P)
assert_eq "$local_chart" "$(jq -r '.chart' <<< "$actual")" 'current-checkout GitRepository chart'
assert_eq '' "$(jq -r '.version' <<< "$actual")" 'current-checkout GitRepository version'
assert_eq '' "$(jq -r '.repository_url' <<< "$actual")" 'current-checkout GitRepository url'
helm template local-git "$local_chart" --skip-tests > "${tmpdir}/local-git-render.yaml"
$document_check "${tmpdir}/local-git-render.yaml"

symlink_root="${tmpdir}/repo-symlink"
ln -s "$repo_root" "$symlink_root"
mkdir -p "${tmpdir}/symlink-git-bin"
real_git=$(command -v git)
cat > "${tmpdir}/symlink-git-bin/git" <<SH
#!/usr/bin/env bash
if [[ "\$*" == "rev-parse --show-toplevel" ]]; then
  printf '%s\n' "${symlink_root}"
  exit 0
fi
exec "${real_git}" "\$@"
SH
chmod +x "${tmpdir}/symlink-git-bin/git"
actual=$(PATH="${tmpdir}/symlink-git-bin:${PATH}" $resolver "$helmreleases" local-git tools)
assert_eq "$local_chart" "$(jq -r '.chart' <<< "$actual")" 'symlinked checkout GitRepository chart'

RELEASE_NAME=local-git yq 'select(.kind == "HelmRelease" and .metadata.name == strenv(RELEASE_NAME))' \
  "$helmreleases" > "${tmpdir}/local-git-hr.yaml"
actual=$($runtime_resolver "${tmpdir}/local-git-hr.yaml" fallback)
assert_eq $'tools\trendered-tools\ttrue' "$actual" 'release, target, and test runtime settings'
yq '(select(.kind == "GitRepository" and .metadata.name == "home-kubernetes").spec.url) = "https://example.invalid/other/repository"' \
  "$helmreleases" > "${tmpdir}/external-git.yaml"
if $resolver "${tmpdir}/external-git.yaml" local-git tools >/dev/null 2>&1; then
  echo 'FAIL external GitRepository was rendered from the current checkout' >&2
  exit 1
fi
yq 'select(.kind != "GitRepository" or .metadata.name != "home-kubernetes")' \
  "$helmreleases" > "${tmpdir}/missing-git.yaml"
if $resolver "${tmpdir}/missing-git.yaml" local-git tools >/dev/null 2>&1; then
  echo 'FAIL missing GitRepository source was accepted' >&2
  exit 1
fi
yq '
  (select(.kind == "GitRepository" and .metadata.name == "home-kubernetes").metadata.name) = "other-checkout" |
  (select(.kind == "HelmRelease" and .metadata.name == "local-git").spec.chart.spec.sourceRef.name) = "other-checkout"
' "$helmreleases" > "${tmpdir}/wrong-git-identity.yaml"
if $resolver "${tmpdir}/wrong-git-identity.yaml" local-git tools >/dev/null 2>&1; then
  echo 'FAIL noncanonical GitRepository identity was accepted as the current checkout' >&2
  exit 1
fi
yq '
  (select(.kind == "GitRepository" and .metadata.name == "home-kubernetes").spec.ref) =
    {"commit": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"}
' "$helmreleases" > "${tmpdir}/wrong-git-ref.yaml"
if $resolver "${tmpdir}/wrong-git-ref.yaml" local-git tools >/dev/null 2>&1; then
  echo 'FAIL GitRepository ref that does not track main was accepted as the current checkout' >&2
  exit 1
fi

# chartRef sources must resolve in the HelmRelease's effective namespace.
yq '(select(.kind == "OCIRepository" and .metadata.name == "tagged").metadata.namespace) = "other"' \
  "$helmreleases" > "${tmpdir}/cross-namespace.yaml"
if $resolver "${tmpdir}/cross-namespace.yaml" tagged tools >/dev/null 2>&1; then
  echo 'FAIL cross-namespace OCIRepository chartRef was accepted' >&2
  exit 1
fi

$image_check "$fixtures/images-pinned.yaml"
$image_check "$fixtures/disabled-values.yaml"
if $image_check "$fixtures/images-unpinned.yaml" >/dev/null 2>&1; then
  echo 'FAIL unpinned init-container image was accepted' >&2
  exit 1
fi

cat > "${tmpdir}/postrender-hr.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: postrender-test
spec:
  targetNamespace: rendered-tools
  postRenderers:
  - kustomize:
      patches:
      - target:
          kind: Deployment
          name: pinned
          namespace: rendered-tools
        patch: |-
          apiVersion: apps/v1
          kind: Deployment
          metadata:
            name: pinned
          spec:
            template:
              spec:
                initContainers:
                - name: injected
                  image: docker.io/example/injected:latest
YAML
yq 'select(.kind == "Deployment") | .metadata.namespace = "rendered-tools"' \
  "$fixtures/images-pinned.yaml" > "${tmpdir}/targeted-render.yaml"
$postrender "${tmpdir}/postrender-hr.yaml" "${tmpdir}/targeted-render.yaml" "${tmpdir}/postrendered.yaml"
if $image_check "${tmpdir}/postrendered.yaml" >/dev/null 2>&1; then
  echo 'FAIL target-namespace post-renderer injected image was not validated' >&2
  exit 1
fi

cat > "${tmpdir}/postrender-images-hr.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: postrender-images-test
spec:
  postRenderers:
  - kustomize:
      images:
      - name: ghcr.io/example/app
        newTag: latest
YAML
$postrender "${tmpdir}/postrender-images-hr.yaml" "$fixtures/images-pinned.yaml" "${tmpdir}/postrendered-images.yaml"
assert_eq 'ghcr.io/example/app:latest' \
  "$(yq -r 'select(.kind == "Deployment") | .spec.template.spec.containers[] | select(.name == "app") | .image' "${tmpdir}/postrendered-images.yaml")" \
  'post-renderer image transform'
if $image_check "${tmpdir}/postrendered-images.yaml" >/dev/null 2>&1; then
  echo 'FAIL post-renderer image transform bypassed digest validation' >&2
  exit 1
fi

test_chart="${tmpdir}/test-hook-chart"
mkdir -p "${test_chart}/templates"
cat > "${test_chart}/Chart.yaml" <<'YAML'
apiVersion: v2
name: test-hook-chart
version: 0.1.0
YAML
cat > "${test_chart}/templates/test.yaml" <<'YAML'
apiVersion: v1
kind: Pod
metadata:
  name: test-hook
  annotations:
    helm.sh/hook: test
spec:
  restartPolicy: Never
  containers:
  - name: test
    image: docker.io/example/test:latest
YAML
$runtime_resolver "${tmpdir}/local-git-hr.yaml" fallback > "${tmpdir}/enabled-test-runtime"
IFS=$'\t' read -r _ enabled_target enabled_tests < "${tmpdir}/enabled-test-runtime"
enabled_args=(template test-hook "$test_chart" -n "$enabled_target")
[[ $enabled_tests == true ]] || enabled_args+=(--skip-tests)
helm "${enabled_args[@]}" > "${tmpdir}/enabled-test-hook.yaml"
if $image_check "${tmpdir}/enabled-test-hook.yaml" >/dev/null 2>&1; then
  echo 'FAIL enabled Helm test hook image bypassed digest validation' >&2
  exit 1
fi
yq '.spec.test.enable = false' "${tmpdir}/local-git-hr.yaml" > "${tmpdir}/disabled-test-hr.yaml"
$runtime_resolver "${tmpdir}/disabled-test-hr.yaml" fallback > "${tmpdir}/disabled-test-runtime"
IFS=$'\t' read -r _ disabled_target disabled_tests < "${tmpdir}/disabled-test-runtime"
disabled_args=(template test-hook "$test_chart" -n "$disabled_target")
[[ $disabled_tests == true ]] || disabled_args+=(--skip-tests)
helm "${disabled_args[@]}" > "${tmpdir}/disabled-test-hook.yaml"
if grep -Fq 'docker.io/example/test:latest' "${tmpdir}/disabled-test-hook.yaml"; then
  echo 'FAIL disabled Helm test hook remained in effective workload output' >&2
  exit 1
fi

if $document_check "$fixtures/malformed-document.yaml" >/dev/null 2>&1; then
  echo 'FAIL malformed rendered Kubernetes document was accepted' >&2
  exit 1
fi

resolved_values="${tmpdir}/resolved-values.yaml"
$values_resolver --offline "$fixtures/helmrelease-values.yaml" values-test tools "$resolved_values"
assert_eq '2' "$(yq -r '.replicaCount' "$resolved_values")" 'inline values override valuesFrom'
assert_eq 'true' "$(yq -r '.nested.fromConfigMap' "$resolved_values")" 'ConfigMap valuesFrom merge'
assert_eq 'true' "$(yq -r '.nested.fromSecret' "$resolved_values")" 'Secret valuesFrom merge'
assert_eq 'target-secret' "$(yq -r '.config.token' "$resolved_values")" 'targetPath valuesFrom merge'
assert_eq 'true' "$(yq -r '.config."file.yaml".flags[0].enabled' "$resolved_values")" 'escaped and indexed targetPath merge'
assert_eq '!!bool' "$(yq -r '.config."file.yaml".flags[0].enabled | tag' "$resolved_values")" 'targetPath scalar typing'
assert_eq 'a,b=[c]' "$(yq -r '.config.literal' "$resolved_values")" 'literal targetPath merge'

mkdir -p "${tmpdir}/kubectl-notfound" "${tmpdir}/kubectl-transient"
cat > "${tmpdir}/kubectl-notfound/kubectl" <<'SH'
#!/usr/bin/env bash
printf 'Error from server (NotFound): configmaps "optional-missing" not found\n' >&2
exit 1
SH
cat > "${tmpdir}/kubectl-transient/kubectl" <<'SH'
#!/usr/bin/env bash
printf 'Unable to connect to the server\n' >&2
exit 1
SH
chmod +x "${tmpdir}/kubectl-notfound/kubectl" "${tmpdir}/kubectl-transient/kubectl"
PATH="${tmpdir}/kubectl-notfound:${PATH}" \
  $values_resolver "$fixtures/helmrelease-values.yaml" values-test tools "${tmpdir}/online-optional.yaml"
if PATH="${tmpdir}/kubectl-transient:${PATH}" \
  $values_resolver "$fixtures/helmrelease-values.yaml" values-test tools "${tmpdir}/online-transient.yaml" \
  >/dev/null 2>&1; then
  echo 'FAIL optional valuesFrom accepted a transient cluster read failure' >&2
  exit 1
fi

cat > "${tmpdir}/optional-sops-values.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: sops-optional-test
  namespace: tools
spec:
  valuesFrom:
  - kind: Secret
    name: optional-sops-secret
    optional: true
  values:
    replicaCount: 3
---
apiVersion: v1
kind: Secret
metadata:
  name: optional-sops-secret
  namespace: tools
data:
  values.yaml: ENC[AES256_GCM,data:deadbeef,type:str]
sops:
  version: 3.9.0
YAML
PATH="${tmpdir}/kubectl-notfound:${PATH}" \
  /bin/bash "$values_resolver" "${tmpdir}/optional-sops-values.yaml" sops-optional-test tools "${tmpdir}/sops-optional-out.yaml"
assert_eq '3' "$(yq -r '.replicaCount' "${tmpdir}/sops-optional-out.yaml")" 'optional SOPS secret NotFound skipped and Bash 3.2 empty target_assignments guarded'
if PATH="${tmpdir}/kubectl-transient:${PATH}" \
  /bin/bash "$values_resolver" "${tmpdir}/optional-sops-values.yaml" sops-optional-test tools "${tmpdir}/sops-transient-out.yaml" \
  >/dev/null 2>&1; then
  echo 'FAIL optional SOPS secret accepted a transient cluster read failure' >&2
  exit 1
fi

cat > "${tmpdir}/no-targetpath-values.yaml" <<'YAML'
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: no-targetpath
  namespace: tools
spec:
  values:
    replicaCount: 1
YAML
/bin/bash "$values_resolver" --offline "${tmpdir}/no-targetpath-values.yaml" no-targetpath tools "${tmpdir}/no-targetpath-out.yaml"
assert_eq '1' "$(yq -r '.replicaCount' "${tmpdir}/no-targetpath-out.yaml")" 'Bash 3.2 values resolver without targetPath'

invalid_yaml="${tmpdir}/invalid.yaml"
printf 'apiVersion: [\n' > "$invalid_yaml"
if $document_check "$invalid_yaml" >/dev/null 2>&1; then
  echo 'FAIL malformed YAML was accepted as rendered Kubernetes output' >&2
  exit 1
fi
if $document_check "${tmpdir}/missing.yaml" >/dev/null 2>&1; then
  echo 'FAIL missing rendered manifest was accepted' >&2
  exit 1
fi

find_root="${tmpdir}/find-root"
mkdir -p "${find_root}/app" "${tmpdir}/bin"
cp "$fixtures/images-pinned.yaml" "${find_root}/app/workload.yaml"
cat > "${find_root}/app/kustomization.yaml" <<'YAML'
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
- workload.yaml
YAML
real_find=$(command -v find)
cat > "${tmpdir}/bin/find" <<SH
#!/usr/bin/env bash
"${real_find}" "\$@"
exit 42
SH
chmod +x "${tmpdir}/bin/find"
if PATH="${tmpdir}/bin:${PATH}" $image_check "$find_root" >/dev/null 2>&1; then
  echo 'FAIL image-pin discovery accepted a producer failure' >&2
  exit 1
fi

cat_root="${tmpdir}/category-root"
mkdir -p "${cat_root}/demo/app"
cat > "${cat_root}/kustomization.yaml" <<'YAML'
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
- ./demo/ks.yaml
YAML
cat > "${cat_root}/demo/ks.yaml" <<'YAML'
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: demo
  namespace: flux-system
spec:
  path: ./demo/app
YAML
cp "$fixtures/images-unpinned.yaml" "${cat_root}/demo/app/workload.yaml"
cat > "${cat_root}/demo/app/kustomization.yaml" <<'YAML'
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
- workload.yaml
YAML
if $image_check "$cat_root" >/dev/null 2>&1; then
  echo 'FAIL category directory check-image-pins skipped nested unpinned app workload' >&2
  exit 1
fi

# A parent that only lists scanned directories and image-free files is not
# rendered again. Its own workload, or a leaf that cannot be read, still fails.
cp "$fixtures/images-pinned.yaml" "${cat_root}/demo/app/workload.yaml"
mkdir -p "${tmpdir}/kubectl-log"
real_kubectl=$(command -v kubectl)
cat > "${tmpdir}/kubectl-log/kubectl" <<SH
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "${tmpdir}/kubectl-log/calls"
exec "${real_kubectl}" "\$@"
SH
chmod +x "${tmpdir}/kubectl-log/kubectl"
PATH="${tmpdir}/kubectl-log:${PATH}" $image_check "$cat_root"
assert_eq "kustomize ${cat_root}/demo/app" "$(< "${tmpdir}/kubectl-log/calls")" \
  'only the leaf kustomization is rendered'

cp "$fixtures/images-unpinned.yaml" "${cat_root}/own-workload.yaml"
printf '%s\n' '- ./own-workload.yaml' >> "${cat_root}/kustomization.yaml"
if $image_check "$cat_root" >/dev/null 2>&1; then
  echo 'FAIL parent kustomization with its own unpinned workload was skipped' >&2
  exit 1
fi
cp "$fixtures/images-pinned.yaml" "${cat_root}/own-workload.yaml"
printf 'kind: [\n' > "${cat_root}/demo/app/workload.yaml"
if $image_check "$cat_root" >/dev/null 2>&1; then
  echo 'FAIL check-image-pins accepted a kustomization it could not render' >&2
  exit 1
fi
if $image_check "${cat_root}/demo/app/workload.yaml" >/dev/null 2>&1; then
  echo 'FAIL check-image-pins accepted a manifest it could not parse' >&2
  exit 1
fi

"${repo_root}/scripts/talos-render-helmfile" --output "${tmpdir}/bootstrap-helmfile.yaml" --relative-to "${repo_root}/talos"
while IFS= read -r rel_values; do
  [[ -n $rel_values ]] || continue
  values_file="${repo_root}/talos/${rel_values}"
  [[ -f $values_file ]] || {
    printf 'FAIL bootstrap helmfile values file missing: %s\n' "$values_file" >&2
    exit 1
  }
  if grep -nE '\$\{[A-Za-z_][A-Za-z0-9_]*(:?[-+?]|=|\})' "$values_file" >&2; then
    printf 'FAIL bootstrap helmfile values file contains unexpanded Flux placeholder: %s\n' "$values_file" >&2
    exit 1
  fi
done < <(yq -r '.releases[].values[]? | select(tag == "!!str")' "${tmpdir}/bootstrap-helmfile.yaml")

coredns_dir="${repo_root}/kubernetes/apps/kube-system/coredns/app"
coredns_hr_image=$(yq -r '.spec.values.image // ""' "${coredns_dir}/helmrelease.yaml")
assert_eq '' "$coredns_hr_image" 'CoreDNS HelmRelease must not duplicate image pin from helm-values.yaml'

kubectl kustomize "${coredns_dir}" > "${tmpdir}/coredns-flux-kustomize.yaml"
coredns_chart_meta=$("$resolver" "${tmpdir}/coredns-flux-kustomize.yaml" coredns kube-system)
coredns_chart=$(jq -er '.chart' <<< "$coredns_chart_meta")
coredns_version=$(jq -r '.version' <<< "$coredns_chart_meta")
coredns_repo=$(jq -r '.repository_url' <<< "$coredns_chart_meta")
coredns_helm_args=()
[[ -n $coredns_version ]] && coredns_helm_args+=(--version "$coredns_version")
[[ -n $coredns_repo ]] && coredns_helm_args+=(--repo "$coredns_repo")

$helm_template_retry --output "${tmpdir}/coredns-bootstrap.yaml" -- \
  template coredns "$coredns_chart" "${coredns_helm_args[@]}" \
  --namespace kube-system \
  -f "${coredns_dir}/helm-values.yaml"
$document_check "${tmpdir}/coredns-bootstrap.yaml"
$image_check "${tmpdir}/coredns-bootstrap.yaml"
coredns_bootstrap_corefile=$(yq -r 'select(.kind == "ConfigMap" and .metadata.name == "coredns") | .data.Corefile' "${tmpdir}/coredns-bootstrap.yaml")
# shellcheck disable=SC2016
if [[ -z $coredns_bootstrap_corefile || $coredns_bootstrap_corefile == *'${'* ]]; then
  echo 'FAIL CoreDNS bootstrap Corefile is empty or contains literal Flux placeholders' >&2
  exit 1
fi

"$values_resolver" --offline "${tmpdir}/coredns-flux-kustomize.yaml" coredns kube-system "${tmpdir}/coredns-flux-values.yaml"
$helm_template_retry --output "${tmpdir}/coredns-flux.yaml" -- \
  template coredns "$coredns_chart" "${coredns_helm_args[@]}" \
  --namespace kube-system \
  -f "${tmpdir}/coredns-flux-values.yaml"
$document_check "${tmpdir}/coredns-flux.yaml"
$image_check "${tmpdir}/coredns-flux.yaml"
coredns_flux_corefile=$(yq -r 'select(.kind == "ConfigMap" and .metadata.name == "coredns") | .data.Corefile' "${tmpdir}/coredns-flux.yaml")
# Match literal Flux postBuild placeholders before substitution.
# shellcheck disable=SC2016
grep -Fq '${IPAM_IP_ENVOY_INTERNAL} pelican.${HOME_DOMAIN}' <<< "$coredns_flux_corefile" || {
  echo 'FAIL CoreDNS Flux Corefile lost pelican hosts override' >&2
  exit 1
}
# shellcheck disable=SC2016
grep -Fq 'forward ${HOME_DOMAIN} ${IPAM_IP_GATEWAY}' <<< "$coredns_flux_corefile" || {
  echo 'FAIL CoreDNS Flux Corefile lost split-horizon forward override' >&2
  exit 1
}
coredns_flux_priority=$(yq -r 'select(.kind == "Deployment" and .metadata.name == "coredns") | .spec.template.spec.priorityClassName // ""' "${tmpdir}/coredns-flux.yaml")
assert_eq 'system-cluster-critical' "$coredns_flux_priority" 'CoreDNS Deployment must keep priorityClassName: system-cluster-critical'
for expected_directive in 'pods verified' 'autopath @kubernetes' 'prefetch 20' 'serve_stale' 'servfail 0'; do
  grep -Fq "$expected_directive" <<< "$coredns_flux_corefile" || {
    printf 'FAIL CoreDNS Flux Corefile missing required directive: %s\n' "$expected_directive" >&2
    exit 1
  }
done

printf 'ok: validation fixtures passed\n'
