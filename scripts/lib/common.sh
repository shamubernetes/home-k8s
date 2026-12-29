#!/usr/bin/env bash
# Shared shell helpers for cluster validation and GitOps tooling scripts.

need() {
  local cmd
  for cmd in "$@"; do
    command -v "$cmd" >/dev/null 2>&1 || {
      printf 'missing required command: %s\n' "$cmd" >&2
      exit 1
    }
  done
}

_RETRY_ATOMIC_TMP=""
_cleanup_retry_atomic_tmp() {
  if [[ -n ${_RETRY_ATOMIC_TMP:-} ]]; then
    rm -f "$_RETRY_ATOMIC_TMP"
  fi
}

retry_atomic_output() {
  local label=$1
  local output=$2
  local attempts_var=$3
  local default_attempts=$4
  local delay_var=$5
  local default_delay=$6
  local finalize_fn=${7:-}
  shift 7

  local attempts=${!attempts_var:-$default_attempts}
  local delay=${!delay_var:-$default_delay}
  [[ $attempts =~ ^[1-9][0-9]*$ ]] || {
    printf '%s must be a positive integer\n' "$attempts_var" >&2
    exit 2
  }
  [[ $delay =~ ^[0-9]+$ ]] || {
    printf '%s must be a non-negative integer\n' "$delay_var" >&2
    exit 2
  }

  output=$(cd "$(dirname "$output")" && pwd -P)/$(basename "$output")
  _RETRY_ATOMIC_TMP=$(mktemp "${output}.tmp.XXXXXX")
  trap _cleanup_retry_atomic_tmp EXIT
  rm -f "$output"

  local attempt status
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    : > "$_RETRY_ATOMIC_TMP"
    if "$@" > "$_RETRY_ATOMIC_TMP"; then
      if [[ -n $finalize_fn ]]; then
        "$finalize_fn" "$_RETRY_ATOMIC_TMP" "$output"
        rm -f "$_RETRY_ATOMIC_TMP"
      else
        mv "$_RETRY_ATOMIC_TMP" "$output"
      fi
      _RETRY_ATOMIC_TMP=""
      trap - EXIT
      return 0
    else
      status=$?
    fi
    if ((attempt == attempts)); then
      printf '%s failed after %s attempts\n' "$label" "$attempts" >&2
      exit "$status"
    fi
    printf '%s attempt %s/%s failed; retrying\n' "$label" "$attempt" "$attempts" >&2
    sleep "$delay"
  done
}

render_flux_helm_repos() {
  local repo_root=$1
  local output=$2
  kubectl kustomize "${repo_root}/kubernetes/flux/repositories/helm" > "$output"
}

resolve_flux_git_source_identity() {
  local repo_root=$1
  local settings="${repo_root}/kubernetes/flux/vars/cluster-settings.yaml"
  local name namespace
  name=$(yq -er '.data.KS_GIT_REPO_NAME' "$settings")
  namespace=$(yq -er '.data.KS_NAMESPACE' "$settings")
  printf '%s\t%s\n' "$name" "$namespace"
}

resolve_flux_helm_repo() {
  local source=$1
  local repo_name=$2
  local repo_namespace=$3
  local release_label=${4:-HelmRelease}
  local source_count url

  if [[ -f $source && $source == *.json ]]; then
    source_count=$(jq \
      --arg name "$repo_name" \
      --arg namespace "$repo_namespace" \
      '[.[] | select(.kind == "HelmRepository" and .metadata.name == $name and (.metadata.namespace // $namespace) == $namespace)] | length' \
      "$source")
    if [[ $source_count != 1 ]]; then
      printf 'expected one HelmRepository %s/%s for %s, found %s\n' \
        "$repo_namespace" "$repo_name" "$release_label" "$source_count" >&2
      return 1
    fi
    jq -r \
      --arg name "$repo_name" \
      --arg namespace "$repo_namespace" \
      '.[] | select(.kind == "HelmRepository" and .metadata.name == $name and (.metadata.namespace // $namespace) == $namespace) | .spec.url // empty' \
      "$source"
    return 0
  fi

  local yaml_source=$source
  local temp_file=""
  if [[ -d $source ]]; then
    temp_file=$(mktemp)
    if ! render_flux_helm_repos "$source" "$temp_file"; then
      rm -f "$temp_file"
      return 1
    fi
    yaml_source=$temp_file
  fi

  if ! source_count=$(
    FLUX_HELM_REPO_NAME=$repo_name FLUX_HELM_REPO_NAMESPACE=$repo_namespace \
      yq -r '[select(
        .kind == "HelmRepository" and
        .metadata.name == strenv(FLUX_HELM_REPO_NAME) and
        (.metadata.namespace // "flux-system") == strenv(FLUX_HELM_REPO_NAMESPACE)
      )] | length' "$yaml_source"
  ); then
    [[ -z $temp_file ]] || rm -f "$temp_file"
    return 1
  fi
  if [[ $source_count != 1 ]]; then
    [[ -z $temp_file ]] || rm -f "$temp_file"
    printf 'expected one HelmRepository %s/%s for %s, found %s\n' \
      "$repo_namespace" "$repo_name" "$release_label" "$source_count" >&2
    return 1
  fi
  if ! url=$(
    FLUX_HELM_REPO_NAME=$repo_name FLUX_HELM_REPO_NAMESPACE=$repo_namespace \
      yq -r 'select(
        .kind == "HelmRepository" and
        .metadata.name == strenv(FLUX_HELM_REPO_NAME) and
        (.metadata.namespace // "flux-system") == strenv(FLUX_HELM_REPO_NAMESPACE)
      ) | .spec.url // ""' "$yaml_source"
  ); then
    [[ -z $temp_file ]] || rm -f "$temp_file"
    return 1
  fi
  [[ -z $temp_file ]] || rm -f "$temp_file"
  printf '%s\n' "$url"
}
