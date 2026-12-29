#!/bin/sh
# Compatibility for existing PodTemplates. Backup hooks never own app lifecycle.
set -eu
[ "$#" -gt 0 ] || exit 2
case "$1" in
  supervise)
    shift
    [ "$#" -gt 0 ]
    exec "$@"
    ;;
  liveness)
    liveness_cmd=$(printenv KOPIUR_LIVENESS_CMD || true)
    case "$liveness_cmd" in
      ''|'curl -fsS --max-time 2 http://127.0.0.1:80/ping')
        exec curl -fsS --max-time 2 http://127.0.0.1:80/ping
        ;;
      'node /kopiur/capture.cjs liveness')
        exec node /kopiur/capture.cjs liveness
        ;;
      *) exit 2 ;;
    esac
    ;;
  # Fail closed for stale callers instead of authoring any writer-hold marker.
  *) exit 2 ;;
esac
