#!/bin/sh
# Shared POSIX lease-check primitives for Kopiur app-local startup holds and fences.
# Callers configure before sourcing:
#   LEASE_REJECT_MSG  - stderr message printed by reject()
#   LEASE_STATE_DIR   - lease state directory
#   LEASE_OWNER_UID   - expected numeric owner UID for state directory and files
#   LEASE_FILES       - space-separated filenames checked inside LEASE_STATE_DIR
#   LEASE_MAX_HOLD    - maximum lease duration in seconds (default 1800)

reject() {
  printf '%s\n' "${LEASE_REJECT_MSG:-Kopiur lease rejected}" >&2
  exit 1
}

lease_number() {
  case "$1" in ''|0*|*[!0-9]*|??????????????*) return 1 ;; esac
}

monotonic() {
  awk '{print int($1*1000)}' /proc/uptime
}

secure() {
  _lease_dir=${1:-$LEASE_STATE_DIR}
  _lease_uid=${2:-$LEASE_OWNER_UID}
  _lease_files=${3:-$LEASE_FILES}
  [ -d "$_lease_dir" ] && [ ! -L "$_lease_dir" ] || return 1
  [ "$(stat -c '%u:%a' "$_lease_dir")" = "${_lease_uid}:700" ] || return 1
  # shellcheck disable=SC2086
  for _lease_name in $_lease_files; do
    [ ! -L "$_lease_dir/$_lease_name" ] || return 1
    if [ -e "$_lease_dir/$_lease_name" ]; then
      [ -f "$_lease_dir/$_lease_name" ] && [ "$(stat -c '%u:%a' "$_lease_dir/$_lease_name")" = "${_lease_uid}:600" ] || return 1
    fi
  done
}

# Validate wall-clock and monotonic lease remaining budgets against minimum and max_hold.
# Pass minimum_sec=0 to require any positive remaining wall/monotonic budget (>0s / >0ms).
# Sets `remaining` (seconds) and `mono_remaining` (milliseconds) for the caller.
# Usage: lease_check_expiry <deadline_sec> <monotonic_end_ms> <minimum_sec> [max_hold_sec] [same_epoch:1|0]
lease_check_expiry() {
  _lease_deadline=$1
  _lease_end=$2
  _lease_min=$3
  _lease_max=${4:-${LEASE_MAX_HOLD:-1800}}
  _lease_same_epoch=${5:-1}
  lease_number "$_lease_deadline" && lease_number "$_lease_end" || return 1
  if [ "$_lease_min" = 0 ]; then
    _lease_min_sec=1
    _lease_min_ms=1
  else
    lease_number "$_lease_min" && [ "$_lease_min" -le "$_lease_max" ] || return 1
    _lease_min_sec=$_lease_min
    _lease_min_ms=$((_lease_min * 1000))
  fi
  remaining=$((_lease_deadline - $(date +%s)))
  [ "$remaining" -ge "$_lease_min_sec" ] && [ "$remaining" -le "$_lease_max" ] || return 1
  if [ "$_lease_same_epoch" = 1 ]; then
    # shellcheck disable=SC2034
    mono_remaining=$((_lease_end - $(monotonic)))
    [ "$mono_remaining" -ge "$_lease_min_ms" ] && [ "$mono_remaining" -le "$((_lease_max * 1000))" ] || return 1
  else
    # shellcheck disable=SC2034
    mono_remaining=$((remaining * 1000))
  fi
}
