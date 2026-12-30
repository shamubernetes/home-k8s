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

# Run an external command under a hard deadline that also ends the processes it
# started. At a terminal --foreground keeps Ctrl-C and credential prompts
# working, which leaves those processes to the person running the script.
run_with_timeout() {
  local limit=$1 status=0 options=(--kill-after=10)
  shift
  [[ ! -t 0 ]] || options+=(--foreground)
  timeout "${options[@]}" "$limit" "$@" || status=$?
  if (( status == 124 || status == 137 )); then
    printf '%s timed out after %s\n' "$1" "$limit" >&2
  fi
  return "$status"
}

bounded_kubectl() {
  run_with_timeout "${KUBECTL_TIMEOUT:-120s}" kubectl "$@"
}

# Block until fewer than LIMIT background jobs of this shell are running. Bash
# before 4.3 has no wait -n and drains the whole batch instead.
wait_for_job_slot() {
  local limit=$1
  while (( $(jobs -rp | wc -l) >= limit )); do
    if (( BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 3) )); then
      wait -n || true
    else
      wait
    fi
  done
}

_RETRY_ATOMIC_TMP=""
_cleanup_retry_atomic_tmp() {
  if [[ -n ${_RETRY_ATOMIC_TMP:-} ]]; then
    rm -f "$_RETRY_ATOMIC_TMP"
  fi
}

# A retried command that sets _RETRY_PERMANENT=true before failing is not run
# again.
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

  local attempt status _RETRY_PERMANENT=false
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
    if [[ $_RETRY_PERMANENT == true ]]; then
      printf '%s failed with an error that a retry cannot fix\n' "$label" >&2
      exit "$status"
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
  bounded_kubectl kustomize "${repo_root}/kubernetes/flux/repositories/helm" > "$output"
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
  local docs_file=$source
  local default_namespace=$repo_namespace
  local temp_yaml="" temp_json="" source_count url

  if [[ -d $source ]]; then
    default_namespace=flux-system
    temp_yaml=$(mktemp)
    temp_json=$(mktemp)
    if ! render_flux_helm_repos "$source" "$temp_yaml" || \
       ! yq -o=json -I=0 '.' "$temp_yaml" | jq -s '.' > "$temp_json"; then
      rm -f "$temp_yaml" "$temp_json"
      return 1
    fi
    rm -f "$temp_yaml"
    docs_file=$temp_json
  elif [[ -f $source && $source != *.json ]]; then
    default_namespace=flux-system
    temp_json=$(mktemp)
    if ! yq -o=json -I=0 '.' "$source" | jq -s '.' > "$temp_json"; then
      rm -f "$temp_json"
      return 1
    fi
    docs_file=$temp_json
  fi

  if ! source_count=$(jq \
    --arg name "$repo_name" \
    --arg namespace "$repo_namespace" \
    --arg default_ns "$default_namespace" \
    '[.[] | select(.kind == "HelmRepository" and .metadata.name == $name and (.metadata.namespace // $default_ns) == $namespace)] | length' \
    "$docs_file"); then
    [[ -z $temp_json ]] || rm -f "$temp_json"
    return 1
  fi
  if [[ $source_count != 1 ]]; then
    [[ -z $temp_json ]] || rm -f "$temp_json"
    printf 'expected one HelmRepository %s/%s for %s, found %s\n' \
      "$repo_namespace" "$repo_name" "$release_label" "$source_count" >&2
    return 1
  fi
  if ! url=$(jq -r \
    --arg name "$repo_name" \
    --arg namespace "$repo_namespace" \
    --arg default_ns "$default_namespace" \
    '.[] | select(.kind == "HelmRepository" and .metadata.name == $name and (.metadata.namespace // $default_ns) == $namespace) | .spec.url // empty' \
    "$docs_file"); then
    [[ -z $temp_json ]] || rm -f "$temp_json"
    return 1
  fi
  [[ -z $temp_json ]] || rm -f "$temp_json"
  printf '%s\n' "$url"
}

discover_helmrelease_app_dirs() {
  local repo_root=$1
  local output=$2
  local work_root=${3:-}
  local own_tmpdir=false
  local tmpdir yaml_files matches grep_rc

  need git yq
  if [[ -n $work_root ]]; then
    tmpdir=$(mktemp -d "${work_root%/}/helmrelease-discover.XXXXXX")
  else
    tmpdir=$(mktemp -d)
    own_tmpdir=true
  fi

  yaml_files="${tmpdir}/yaml-files"
  matches="${tmpdir}/matches"

  if (cd "$repo_root" && git grep -l -E \
    '^[[:space:]]*kind:[[:space:]]*HelmRelease[[:space:]]*(#.*)?$' -- \
    'kubernetes/apps/**/*.yaml' 'kubernetes/apps/**/*.yml') > "$yaml_files"; then
    :
  else
    grep_rc=$?
    if (( grep_rc != 1 )); then
      [[ $own_tmpdir == true ]] && rm -rf "$tmpdir"
      echo 'failed to discover tracked HelmRelease candidate files' >&2
      return 1
    fi
  fi
  if [[ ! -s $yaml_files ]]; then
    [[ $own_tmpdir == true ]] && rm -rf "$tmpdir"
    echo 'no tracked HelmRelease candidate files found' >&2
    return 1
  fi

  # Prefilter by an exact kind line so Helm template source containing unrelated
  # templating is not parsed as Kubernetes YAML. Candidate resources themselves
  # are then parsed by kind, independent of their filename.
  if ! (cd "$repo_root" && tr '\n' '\0' < "$yaml_files" \
    | xargs -0 yq -r -N 'select(.kind == "HelmRelease") | filename') > "$matches"; then
    [[ $own_tmpdir == true ]] && rm -rf "$tmpdir"
    echo 'failed to parse tracked Kubernetes YAML while discovering HelmReleases' >&2
    return 1
  fi

  sed -e 's#^kubernetes/apps/##' -e 's#/[^/]*$##' "$matches" | sort -u > "$output"
  [[ $own_tmpdir == true ]] && rm -rf "$tmpdir"
  if [[ ! -s $output ]]; then
    echo 'no tracked HelmRelease resources found' >&2
    return 1
  fi
}

# Print the apps from the ALL_APPS file at or below any wanted path, given as
# arguments or one per line in HELM_IMAGE_APPS_FILE. Paths may start with
# kubernetes/apps/, and those without a HelmRelease match nothing. Without
# either input every app is wanted.
select_helmrelease_apps() {
  local all_apps=$1 app path wanted=()
  shift
  wanted=("$@")
  if [[ -n ${HELM_IMAGE_APPS_FILE:-} ]]; then
    [[ -r $HELM_IMAGE_APPS_FILE ]] || {
      printf 'HELM_IMAGE_APPS_FILE is not readable: %s\n' "$HELM_IMAGE_APPS_FILE" >&2
      exit 1
    }
    while IFS= read -r path || [[ -n $path ]]; do
      [[ -z $path ]] || wanted+=("$path")
    done < "$HELM_IMAGE_APPS_FILE"
  elif (( $# == 0 )); then
    cat "$all_apps"
    return
  fi
  while IFS= read -r app; do
    for path in ${wanted[@]+"${wanted[@]}"}; do
      path=${path#./}
      path=${path#kubernetes/apps/}
      path=${path%/}
      if [[ $app == "$path" || $app == "$path"/* ]]; then
        printf '%s\n' "$app"
        break
      fi
    done
  done < "$all_apps"
}
