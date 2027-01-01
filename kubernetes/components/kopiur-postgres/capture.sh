#!/bin/sh
# Native per-database PG17 archives plus config, published only as one complete set.
set -eu
umask 077
root=/config/.kopiur-postgres
[ ! -L "$root" ] || exit 1
mkdir -p "$root"
chmod 700 "$root"
[ ! -L "$root/lock" ] || exit 1
if [ -e "$root/lock" ]; then
  [ -f "$root/lock" ] && [ "$(stat -c %h "$root/lock")" = 1 ] || exit 1
fi
exec 9>>"$root/lock"
flock -n 9 || { printf 'capture already running\n' >&2; exit 1; }
capture_mode=$(printenv CAPTURE_MODE || printf legacy)
coherent=false
reject_legacy_hold=false
exclude_text_logs=false
bundle_ignore=false
retry_filetree_race=false
max_attempts=1
case "$capture_mode" in
  single-db-stable-filetree|quiesced-whisparr-stable-filetree)
    coherent=true
    ;;
  online-single-db-stable-filetree)
    coherent=true
    reject_legacy_hold=true
    exclude_text_logs=true
    retry_filetree_race=true
    max_attempts=2
    ;;
  online-per-database-stable-filetree)
    coherent=true
    reject_legacy_hold=true
    exclude_text_logs=true
    bundle_ignore=true
    retry_filetree_race=true
    max_attempts=2
    ;;
  legacy)
    ;;
  *) printf 'unknown capture contract\n' >&2; exit 1 ;;
esac
if "$reject_legacy_hold"; then
  # A pre-existing legacy hold needs separate operator diagnosis, not a backup.
  [ ! -e "$root/coordination/request" ] && [ ! -L "$root/coordination/request" ] || exit 1
  [ ! -e "$root/coordination/active" ] && [ ! -L "$root/coordination/active" ] || exit 1
fi
# Retry transient filetree/archive races in online modes with fresh dumps.
# Invoke outside a conditional so errexit remains effective inside the subshell.
attempt=0
while [ "$attempt" -lt "$max_attempts" ]; do
  attempt=$((attempt + 1))
  set +e
  (
  set -e
# Invalidate success before validation. A failed retry can never accept an old dump.
rm -f "$root/COMPLETE"
# Bare variables keep Flux postBuild substitution out of runtime credentials.
for value in "$PGHOST" "$PGUSER" "$PGPASSWORD" "$PGDATABASES" "$CONFIG_FILE"; do
  [ -n "$value" ] || exit 1
done
config=$CONFIG_FILE
[ -f "$config" ] && [ ! -L "$config" ] && [ -s "$config" ]
# These directories are solely owned by this helper, never application state.
rm -rf "$root/pending" "$root/previous" "$root/COMPLETE.tmp"
mkdir "$root/pending"
trap 'rm -rf "$root/pending" "$root/COMPLETE.tmp"' EXIT
trap 'exit 1' HUP INT TERM
export PGCONNECT_TIMEOUT=10 PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=540000'
started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
# A single PG transaction can be paired without stopping the application when
# the entire required file tree is unchanged throughout its capture interval.
# Metadata includes inode/ctime, so rewriting then restoring bytes is rejected.
case "$capture_mode" in
  single-db-stable-filetree|online-single-db-stable-filetree)
    case "$PGDATABASES" in
      ''|*[!a-z0-9_]*) printf 'coherent mode requires one database\n' >&2; exit 1 ;;
    esac
    printf 'format=2\nstarted_at=%s\nconsistency=single-db-stable-filetree\n' "$started" >"$root/pending/metadata"
    ;;
  online-per-database-stable-filetree)
    [ "$PGDATABASES" = 'whisparrv3_main whisparrv3_logs' ] || exit 1
    printf 'format=2\nstarted_at=%s\nconsistency=online-per-database-stable-filetree\n' "$started" >"$root/pending/metadata"
    ;;
  quiesced-whisparr-stable-filetree)
    [ "$PGDATABASES" = "whisparrv3_main whisparrv3_logs" ] || exit 1
    # Cross-database archives require the native writer to remain stopped.
    sh /kopiur/recurring.sh check 660
    printf 'format=2\nstarted_at=%s\nconsistency=quiesced-whisparr-stable-filetree\n' "$started" >"$root/pending/metadata"
    ;;
  legacy)
    printf 'format=1\nstarted_at=%s\nconsistency=per-database-snapshot-before-pvc\n' "$started" >"$root/pending/metadata"
    ;;
  *) printf 'unknown capture contract\n' >&2; exit 1 ;;
esac
if "$exclude_text_logs"; then
  printf 'filetree_stability_excludes=diagnostic-text-logs; all-log-bytes-archived\n' >>"$root/pending/metadata"
fi
configure_bundle_ignore() (
  ignore_config=$1
  mode=$2
  case "$mode" in install|remove) ;; *) exit 1 ;; esac
  [ -d "$ignore_config" ] && [ ! -L "$ignore_config" ] || exit 1
  ignore="$ignore_config/.kopiaignore"
  ignore_tmp=
  trap '[ -z "$ignore_tmp" ] || rm -f "$ignore_tmp"' EXIT
  trap 'exit 1' HUP INT TERM
  ignore_tmp=$(mktemp "$ignore_config/.kopiur-ignore.XXXXXX")
  printf '%s\n' '# Kopiur Whisparr paired native recovery bundle.' \
    '/*' '!/.kopiur-postgres' '/.kopiur-postgres/*' \
    '!/.kopiur-postgres/COMPLETE' '!/.kopiur-postgres/current' >"$ignore_tmp"
  if [ -e "$ignore" ] || [ -L "$ignore" ]; then
    # Never replace an unknown user file, symlink, hardlink or special file.
    if [ -f "$ignore" ] && [ ! -L "$ignore" ] && \
      [ "$(stat -c %h "$ignore")" = 1 ] && cmp -s "$ignore_tmp" "$ignore"; then
      if [ "$mode" = remove ]; then rm "$ignore"; fi
    else
      exit 1
    fi
  elif [ "$mode" = install ]; then
    mv "$ignore_tmp" "$ignore"
  fi
)
if "$bundle_ignore"; then
  # Preserve the existing owned bundle filter and its explicit rollback mode.
  case "$(printenv KOPIUR_BUNDLE_ONLY || printf true)" in
    true) configure_bundle_ignore /config install ;;
    false) configure_bundle_ignore /config remove ;;
    *) exit 1 ;;
  esac
fi
filetree_inventory() {
  # NUL field boundaries preserve paths with whitespace. Never follow links.
  if "$exclude_text_logs"; then
    # Text diagnostics are archived below, but are not transactional application
    # state. Keep config, keys, metadata and every other source inode strict.
    find /config -path "$root" -prune -o -path /config/logs -prune -o -printf '%P\0%y\0%D\0%i\0%n\0%m\0%U\0%G\0%s\0%T@\0%C@\0'
  else
    find /config -path "$root" -prune -o -printf '%P\0%y\0%D\0%i\0%n\0%m\0%U\0%G\0%s\0%T@\0%C@\0'
  fi
}
filetree_qualify() {
  if "$exclude_text_logs" && { [ -e /config/logs ] || [ -L /config/logs ]; }; then
    [ -d /config/logs ] && [ ! -L /config/logs ] || return 1
    find /config/logs -type f ! -name '*.txt' -print -quit >"$root/pending/unknown-log-state"
    [ ! -s "$root/pending/unknown-log-state" ] || return 1
    rm "$root/pending/unknown-log-state"
  fi
  # Submounts and special objects cannot be silently skipped by an archive.
  find /config -path "$root" -prune -o -printf '%D\n' >"$root/pending/devices"
  [ "$(sort -u "$root/pending/devices")" = "$(stat -c %d /config)" ]
  find /config -path "$root" -prune -o \( ! -type f ! -type d -o -type f -links +1 \) -print -quit >"$root/pending/unsupported"
  [ ! -s "$root/pending/unsupported" ]
  rm "$root/pending/devices" "$root/pending/unsupported"
}
if "$coherent"; then
  filetree_qualify
  filetree_inventory >"$root/pending/filetree.before"
fi
# Refuse connection-string syntax and unsafe artifact names in database arguments.
# shellcheck disable=SC2086
for database in $PGDATABASES; do
  case "$database" in ''|*[!a-z0-9_]*) exit 1 ;; esac
  flags=$(psql -X -A -t -w -v ON_ERROR_STOP=1 -d "$database" -c \
    "SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
  [ "$flags" = f ] || { printf 'refusing elevated capture identity\n' >&2; exit 1; }
  version=$(psql -X -A -t -w -v ON_ERROR_STOP=1 -d "$database" -c 'SHOW server_version_num')
  [ "$version" -ge 170000 ] && [ "$version" -lt 180000 ]
  tables=$(psql -X -A -t -w -v ON_ERROR_STOP=1 -d "$database" -c \
    "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema')")
  [ "$tables" -gt 0 ] || { printf 'refusing empty schema\n' >&2; exit 1; }
  pg_dump -w --format=custom --no-owner --no-privileges --lock-wait-timeout=30s \
    --file="$root/pending/$database.dump" --dbname="$database"
  pg_restore --list "$root/pending/$database.dump" >"$root/pending/$database.toc"
  [ -s "$root/pending/$database.dump" ] && [ -s "$root/pending/$database.toc" ]
  printf 'database=%s server_version=%s tables=%s\n' "$database" "$version" "$tables" >>"$root/pending/metadata"
done
cp "$config" "$root/pending/application-config"
if "$coherent"; then
  # Diagnostic text logs can grow while tar reads them in online modes. Accept
  # only GNU tar's exact changed-file warning for those logs, never read errors.
  archive_result=0
  LC_ALL=C tar --create --one-file-system --numeric-owner --file="$root/pending/application-state.tar" \
    --exclude='./.kopiur-postgres' --directory=/config . 2>"$root/pending/archive.stderr" || archive_result=$?
  if [ "$archive_result" -ne 0 ]; then
    if "$exclude_text_logs"; then
      log_changes=0
      state_changes=0
      unexpected=0
      while IFS= read -r warning || [ -n "$warning" ]; do
        case "$warning" in
          'tar: ./logs/'*'.txt: file changed as we read it') log_changes=$((log_changes + 1)) ;;
          'tar: ./'*': file changed as we read it')
            if "$retry_filetree_race"; then
              state_changes=$((state_changes + 1))
            else
              unexpected=1
            fi
            ;;
          *) unexpected=1 ;;
        esac
      done <"$root/pending/archive.stderr"
      if "$retry_filetree_race" && [ "$archive_result" -eq 1 ] && [ "$state_changes" -gt 0 ] && [ "$unexpected" -eq 0 ]; then
        printf 'application file state changed during archive\n' >&2
        exit 75
      fi
      if [ "$archive_result" -ne 1 ] || [ "$log_changes" -eq 0 ] || [ "$unexpected" -ne 0 ]; then
        cat "$root/pending/archive.stderr" >&2
        printf 'application file archive failed\n' >&2
        exit 1
      fi
      printf 'diagnostic_log_growth_during_archive=%s\n' "$log_changes" >>"$root/pending/metadata"
    else
      printf 'application file archive failed\n' >&2
      exit 1
    fi
  fi
  rm "$root/pending/archive.stderr"
  filetree_inventory >"$root/pending/filetree.after"
  cmp -s "$root/pending/filetree.before" "$root/pending/filetree.after" || {
    printf 'application file state changed during database capture\n' >&2
    if "$retry_filetree_race"; then exit 75; else exit 1; fi
  }
  filetree_qualify
  sha256sum "$root/pending/filetree.before" >"$root/pending/inventory.checksum"
  cut -d ' ' -f 1 "$root/pending/inventory.checksum" >"$root/pending/filetree.sha256"
  rm "$root/pending/inventory.checksum"
  rm "$root/pending/filetree.before" "$root/pending/filetree.after"
fi
printf 'completed_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >>"$root/pending/metadata"
if "$coherent"; then
  (cd "$root/pending" && sha256sum ./*.dump ./*.toc application-config application-state.tar filetree.sha256 metadata >SHA256SUMS && sha256sum -c SHA256SUMS >/dev/null)
else
  (cd "$root/pending" && sha256sum ./*.dump ./*.toc application-config metadata >SHA256SUMS && sha256sum -c SHA256SUMS >/dev/null)
fi
if [ "$capture_mode" = quiesced-whisparr-stable-filetree ]; then
  sh /kopiur/recurring.sh check 1
fi
sync -f "$root/pending"
if [ -d "$root/current" ]; then mv "$root/current" "$root/previous"; fi
mv "$root/pending" "$root/current"
sync -f "$root"
printf 'complete\n' >"$root/COMPLETE.tmp"
sync -f "$root/COMPLETE.tmp"
mv "$root/COMPLETE.tmp" "$root/COMPLETE"
sync -f "$root"
rm -rf "$root/previous"
sync -f "$root"
printf 'native PostgreSQL recovery bundle complete\n'
  )
  capture_result=$?
  set -e
  [ "$capture_result" -ne 0 ] || exit 0
  if "$retry_filetree_race" && [ "$capture_result" -eq 75 ]; then
    continue
  fi
  exit "$capture_result"
done
exit 75
