#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
cd "$repo_root"
tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

# These are owner-required capacity floors, not incident-tuning defaults.
check_capacity() {
  yq -e '
    (.spec.maxRunners | tag) == "!!int" and
    .spec.maxRunners >= 8 and
    .spec.minRunners == 0
  ' "$1" >/dev/null
}

check_runner_hardening() {
  yq -e '
    (.spec.template.spec.automountServiceAccountToken | tag) == "!!bool" and
    .spec.template.spec.automountServiceAccountToken == false and
    ([.spec.template.spec.initContainers[]?, .spec.template.spec.containers[]?] | length >= 3) and
    ([.spec.template.spec.initContainers[]?, .spec.template.spec.containers[]?] |
      all_c(.image | test("@sha256:[0-9a-f]{64}$"))) and
    ([.spec.template.spec.initContainers[]? | select(.name == "dind")] | length == 1) and
    ([.spec.template.spec.initContainers[]? | select(.name == "dind")][0] | (
      .restartPolicy == "Always" and
      (.image | test("^docker[.]io/library/docker:[0-9]+[.][0-9]+[.][0-9]+-dind@sha256:[0-9a-f]{64}$"))
    )) and
    ([.spec.template.spec.initContainers[]? | select(.name == "init-dind-externals")][0].image ==
      [.spec.template.spec.containers[]? | select(.name == "runner")][0].image) and
    ([.spec.template.spec.containers[]? | select(.name == "runner")][0].env[]? |
      select(.name == "DOCKER_HOST" and .value == "unix:///var/run/docker.sock") | length > 0) and
    ([.spec.template.spec.volumes[]?.name] | contains(["dind-sock", "dind-externals", "work"]))
  ' "$1" >/dev/null
}

check_runner_scheduling() {
  local runner_set_file=$1 set=$2
  SET_NAME="ghar-set-${set}" yq -e '
    (.spec.template.spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms | length > 0) and
    (.spec.template.spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms | all_c(
      ([.matchExpressions[]? |
        select(.key == "kubernetes.io/hostname" and .operator == "NotIn" and (.values | contains(["k8s-rhea"])))] | length == 1) and
      ([.matchExpressions[]? |
        select(.key == "node-role.kubernetes.io/control-plane")] | length == 0)
    )) and
    ([.spec.template.spec.topologySpreadConstraints[]? |
      select(
        .maxSkew == 1 and
        .topologyKey == "kubernetes.io/hostname" and
        .whenUnsatisfiable == "DoNotSchedule" and
        .labelSelector.matchLabels["actions.github.com/scale-set-name"] == strenv(SET_NAME)
      )] | length == 1)
  ' "$runner_set_file" >/dev/null
}

check_runner_resources() {
  local runner_set_file=$1 set=$2
  SET_KIND="$set" yq -e '
    ([.spec.template.spec.containers[]? | select(.name == "runner")] | length == 1) and
    ([.spec.template.spec.containers[]? | select(.name == "runner")][0] | (
      ((.resources.requests.cpu | tag) == "!!str" and (.resources.requests.cpu | length > 0)) and
      (.resources.limits.cpu == null) and
      (
        if strenv(SET_KIND) == "zoo" then
          .resources.requests.cpu == "1000m" and
          .resources.requests.memory == "1Gi"
        else
          true
        end
      )
    )) and
    (
      if strenv(SET_KIND) == "zoo" then
        ([.spec.template.spec.initContainers[]? | select(.name == "dind")][0] | (
          .resources.requests.cpu == "250m" and
          .resources.requests.memory == "512Mi" and
          .resources.limits.cpu == null
        ))
      else
        true
      end
    )
  ' "$runner_set_file" >/dev/null
}

check_controller_resources() {
  yq -e '
    .spec.template.spec.priorityClassName == "system-cluster-critical" and
    ([.spec.template.spec.containers[]? | select(.name == "manager")] | length == 1) and
    ([.spec.template.spec.containers[]? | select(.name == "manager")][0] | (
      .resources.requests.cpu == "50m" and
      .resources.requests.memory == "128Mi" and
      .resources.limits.memory == "512Mi" and
      .resources.limits.cpu == null
    ))
  ' "$1" >/dev/null
}

check_network_policy() {
  local policy_file=$1 set=$2
  yq eval-all '. as $item ireduce ([]; . + $item)' "$policy_file" > "$tmpdir/policies.yaml"
  SET_NAME="ghar-set-${set}" SET_KIND="$set" yq -e '
    ([.[] | select(.kind == "CiliumNetworkPolicy")] as $policies | (
      ($policies | length == 2) and
      ([$policies[].spec.egress[]?.toEntities[]? |
        select(. == "all" or . == "cluster" or . == "host" or . == "remote-node" or . == "world")] | length == 0) and
      ([$policies[] | select(.metadata.name == strenv(SET_NAME) + "-deny-talos")] | length == 1) and
      ([$policies[] | select(.metadata.name == strenv(SET_NAME) + "-listener")] | length == 1) and
      (
        [$policies[] | select(.metadata.name == strenv(SET_NAME) + "-deny-talos")][0] | (
          .spec.endpointSelector.matchLabels["actions.github.com/scale-set-name"] == strenv(SET_NAME) and
          ([.spec.endpointSelector.matchExpressions[]? |
            select(.key == "app.kubernetes.io/component" and .operator == "NotIn" and (.values | contains(["runner-scale-set-listener"])))] | length == 1) and
          ([.spec.egress[]? | select(
            (.toEndpoints[]?.matchLabels["k8s:io.kubernetes.pod.namespace"] == "kube-system") and
            (.toEndpoints[]?.matchLabels["k8s-app"] == "kube-dns") and
            ([.toPorts[]?.ports[]? | select(.port == "53" and .protocol == "UDP")] | length == 1) and
            ([.toPorts[]?.ports[]? | select(.port == "53" and .protocol == "TCP")] | length == 1)
          )] | length == 1) and
          ([.spec.egress[]? | select(
            (.toCIDRSet[]?.cidr == "0.0.0.0/0") and
            (.toCIDRSet[]?.except | contains(["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]))
          )] | length == 1) and
          ([.spec.egressDeny[]? | select(
            (.toCIDR | contains(["10.96.51.110/32", "10.100.47.35/32", "10.100.47.48/32", "10.100.47.49/32", "10.100.47.50/32", "10.100.47.51/32"])) and
            ([.toPorts[]?.ports[]? | select(.port == "50000" and .protocol == "TCP")] | length == 1)
          )] | length == 1) and
          ([.spec.egressDeny[]? | select(
            (.toEntities | contains(["host", "remote-node"])) and
            ([.toPorts[]?.ports[]? | select(.port == "50000" and .protocol == "TCP")] | length == 1)
          )] | length == 1) and
          (
            if strenv(SET_KIND) == "maudecode" then
              ([.spec.egress[]? | select(has("toEntities") or has("toCIDR"))] | length == 0) and
              ([.spec.egress[]? | select(
                (.toEndpoints | length == 1) and
                (.toEndpoints[0].matchLabels | length == 3) and
                (.toEndpoints[0].matchLabels["k8s:io.kubernetes.pod.namespace"] == "services") and
                (.toEndpoints[0].matchLabels["app.kubernetes.io/instance"] == "convex") and
                (.toEndpoints[0].matchLabels["app.kubernetes.io/controller"] == "backend") and
                (.toPorts | length == 1) and
                (.toPorts[0].ports | length == 1) and
                (.toPorts[0].ports[0].port == "3210") and
                (.toPorts[0].ports[0].protocol == "TCP")
              )] | length == 1) and
              (.spec.egress | length == 3)
            else
              ([.spec.egress[]? | select(
                (.toEntities | length == 1) and
                (.toEntities[0] == "kube-apiserver") and
                (.toPorts | length == 1) and
                (.toPorts[0].ports | length == 1) and
                (.toPorts[0].ports[0].port == "6443") and
                (.toPorts[0].ports[0].protocol == "TCP")
              )] | length == 1) and
              ([.spec.egress[]? | select(
                (.toCIDR | length == 1) and
                (.toCIDR[0] == "10.100.47.10/32") and
                (.toPorts | length == 1) and
                (.toPorts[0].ports | length == 1) and
                (.toPorts[0].ports[0].port == "6443") and
                (.toPorts[0].ports[0].protocol == "TCP")
              )] | length == 1) and
              (.spec.egress | length == 4)
            end
          )
        )
      ) and
      (
        [$policies[] | select(.metadata.name == strenv(SET_NAME) + "-listener")][0] | (
          .spec.endpointSelector.matchLabels["actions.github.com/scale-set-name"] == strenv(SET_NAME) and
          .spec.endpointSelector.matchLabels["app.kubernetes.io/component"] == "runner-scale-set-listener" and
          ([.spec.egress[]? | select(
            (.toEndpoints[]?.matchLabels["k8s:io.kubernetes.pod.namespace"] == "kube-system") and
            (.toEndpoints[]?.matchLabels["k8s-app"] == "kube-dns") and
            ([.toPorts[]?.ports[]? | select(.port == "53" and .protocol == "UDP")] | length == 1) and
            ([.toPorts[]?.ports[]? | select(.port == "53" and .protocol == "TCP")] | length == 1)
          )] | length == 1) and
          ([.spec.egress[]? | select(
            (.toEntities | length == 1) and
            (.toEntities[0] == "kube-apiserver") and
            (.toPorts | length == 1) and
            (.toPorts[0].ports | length == 1) and
            (.toPorts[0].ports[0].port == "6443") and
            (.toPorts[0].ports[0].protocol == "TCP")
          )] | length == 1) and
          ([.spec.egress[]? | select(
            (.toCIDRSet[]?.cidr == "0.0.0.0/0") and
            (.toCIDRSet[]?.except | contains(["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"])) and
            (.toPorts | length == 1) and
            (.toPorts[0].ports | length == 1) and
            (.toPorts[0].ports[0].port == "443") and
            (.toPorts[0].ports[0].protocol == "TCP")
          )] | length == 1) and
          ([.spec.egressDeny[]? | select(
            (.toEntities | contains(["host", "remote-node"])) and
            ([.toPorts[]?.ports[]? | select(.port == "50000" and .protocol == "TCP")] | length == 1)
          )] | length == 1) and
          (.spec.egress | length == 3)
        )
      )
    ))
  ' "$tmpdir/policies.yaml" >/dev/null
}

failures=0

for set in zoo maudecode; do
  app="kubernetes/apps/actions-runner-system/ghar-scale-set/arc-${set}"
  yq '.spec.values' "$app/helmrelease.yaml" > "$tmpdir/values.yaml"
  chart_url=$(yq -r '.spec.url' "$app/ocirepository.yaml")
  chart_version=$(yq -r '.spec.ref.tag' "$app/ocirepository.yaml")
  scripts/helm-template-retry --output "$tmpdir/rendered.yaml" -- \
    template "ghar-set-${set}" "$chart_url" --version "$chart_version" \
    --namespace actions-runner-system -f "$tmpdir/values.yaml"
  SET_NAME="ghar-set-${set}" yq \
    'select(.kind == "AutoscalingRunnerSet" and .metadata.name == strenv(SET_NAME))' \
    "$tmpdir/rendered.yaml" > "$tmpdir/runner-set.yaml"
  if ! check_capacity "$tmpdir/runner-set.yaml"; then
    printf 'ghar-set-%s must retain maxRunners >= 8 and minRunners 0; disk saturation is not permission to throttle CI\n' "$set" >&2
    exit 1
  fi
  if ! check_runner_hardening "$tmpdir/runner-set.yaml"; then
    printf 'ghar-set-%s must disable automountServiceAccountToken and digest-pin its dind sidecar\n' "$set" >&2
    exit 1
  fi
  if ! check_runner_scheduling "$tmpdir/runner-set.yaml" "$set"; then
    printf 'ghar-set-%s must exclude k8s-rhea instead of control-plane nodes and keep maxSkew=1 topology spread\n' "$set" >&2
    failures=1
  fi
  if ! check_runner_resources "$tmpdir/runner-set.yaml" "$set"; then
    printf 'ghar-set-%s must set explicit runner/dind resource requests with no CPU limit\n' "$set" >&2
    failures=1
  fi
  if ! check_network_policy "$app/networkpolicy.yaml" "$set"; then
    printf 'ghar-set-%s CiliumNetworkPolicy must restrict egress to DNS, non-RFC1918 internet, and explicit targets while retaining Talos deny\n' "$set" >&2
    exit 1
  fi

  # Prove the guard rejects the prior caps and malformed/unset maximums.
  for cap in 0 1 2 4 7; do
    CAP="$cap" yq '.spec.maxRunners = env(CAP)' "$tmpdir/runner-set.yaml" > "$tmpdir/reduced.yaml"
    if check_capacity "$tmpdir/reduced.yaml" 2>/dev/null; then
      printf 'capacity guard accepted forbidden maximum %s\n' "$cap" >&2
      exit 1
    fi
  done
  for expression in 'del(.spec.maxRunners)' '.spec.maxRunners = "8"'; do
    yq "$expression" "$tmpdir/runner-set.yaml" > "$tmpdir/invalid.yaml"
    if check_capacity "$tmpdir/invalid.yaml" 2>/dev/null; then
      printf 'capacity guard accepted invalid maximum: %s\n' "$expression" >&2
      exit 1
    fi
  done
  yq '.spec.maxRunners = 9' "$tmpdir/runner-set.yaml" > "$tmpdir/increased.yaml"
  check_capacity "$tmpdir/increased.yaml"
done

controller_app="kubernetes/apps/actions-runner-system/ghar-controller/app"
yq '.spec.values' "$controller_app/helmrelease.yaml" > "$tmpdir/controller-values.yaml"
controller_chart_url=$(yq -r '.spec.url' "$controller_app/ocirepository.yaml")
controller_chart_version=$(yq -r '.spec.ref.tag' "$controller_app/ocirepository.yaml")
scripts/helm-template-retry --output "$tmpdir/controller-rendered.yaml" -- \
  template ghar-controller "$controller_chart_url" --version "$controller_chart_version" \
  --namespace actions-runner-system -f "$tmpdir/controller-values.yaml"
yq 'select(.kind == "Deployment" and .metadata.name == "ghar-controller")' \
  "$tmpdir/controller-rendered.yaml" > "$tmpdir/controller-deployment.yaml"
if ! check_controller_resources "$tmpdir/controller-deployment.yaml"; then
  printf 'ghar-controller must declare system-cluster-critical priorityClassName and explicit manager resources\n' >&2
  failures=1
fi

if [[ $failures -ne 0 ]]; then
  exit 1
fi
printf 'ok: Zoo and MaudeCode rendered capacity floors, scheduling, resources, dind/SA hardening, egress NetworkPolicies, and controller resources validated\n'
