#!/usr/bin/env bash
set -euo pipefail
# Downloads only: no Profile access, local GUI or Tunnel is started here.
# Run in the same GitHub job; children keep normal Runner tracking and
# redirect all inherited descriptors. The status file is published atomically.
state="$RUNNER_TEMP/chrome-startup"
case "${1:-}" in
  launch)
    mkdir "$state"
    for kind in image tunnel; do
      if [[ "$kind" == image ]]; then script=start-chrome.sh; else script=start-tunnel.sh; fi
      (
        status=0
        timeout --kill-after=5s 180s bash ".github/scripts/$script" prepare || status=$?
        printf '%s\n' "$status" > "$state/$kind.tmp"
        mv "$state/$kind.tmp" "$state/$kind.status"
      ) </dev/null >"$state/$kind.log" 2>&1 &
    done
    ;;
  wait)
    kind="${2:-}"
    case "$kind" in image|tunnel) ;; *) exit 2 ;; esac
    started=$SECONDS
    until [[ -f "$state/$kind.status" ]]; do
      if (( SECONDS - started >= 190 )); then
        echo "Chrome startup preparation timed out: $kind" >&2
        exit 1
      fi
      sleep 0.25
    done
    cat "$state/$kind.log"
    status="$(cat "$state/$kind.status")"
    if [[ "$status" != 0 ]]; then
      echo "Chrome startup preparation failed: $kind (status=$status)" >&2
      exit 1
    fi
    printf 'Chrome startup wait for %s: %ds\n' "$kind" "$((SECONDS - started))"
    ;;
  *) exit 2 ;;
esac
