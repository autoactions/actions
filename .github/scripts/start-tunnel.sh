#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
service="${SESSION_SERVICE:-}"
case "$service" in
  chrome|code-server|openlist) ;;
  ubuntu-browser)
    backend_port="${SESSION_BROWSER_GUI_PORT:-}"
    [[ "$backend_port" =~ ^[1-9][0-9]{0,4}$ ]] && (( backend_port <= 65535 )) || { echo 'Invalid browser GUI loopback port' >&2; exit 1; }
    umask 077
    ;;
  *) echo 'Unknown tunnel service' >&2; exit 1 ;;
esac

if [[ "${1:-}" != prepare ]]; then
  rm -f -- "$RUNNER_TEMP/session-tunnel-url" "$RUNNER_TEMP/session-tunnel-url.tmp"
fi

# All protected GUIs use the shared Clerk gate. OpenList owns native auth.
# Ubuntu's gate remains a child of its existing RCA-managed ingress group.
# Official immutable cloudflared 2026.10.3 linux-amd64 for remotely managed Named Tunnels.
binary="$RUNNER_TEMP/cloudflared"
prepare_started=$SECONDS
if [[ "$service" != chrome || ! -f "$binary" ]]; then
  curl --fail --location --proto '=https' --retry 3 --silent --show-error --tlsv1.2 \
    'https://github.com/cloudflare/cloudflared/releases/download/2026.10.3/cloudflared-linux-amd64' \
    --output "$binary"
  printf 'Cloudflared download: %ds\n' "$((SECONDS - prepare_started))"
fi
verify_started=$SECONDS
printf '%s  %s\n' '053b80b0a23031a038fdbf3c073f59f82b8f1f152aa67971d7383ffafc0dbab0' "$binary" |
  sha256sum --check --status
chmod 0700 "$binary"
"$binary" --version | grep -Fq '2026.10.3'
printf 'Cloudflared verification: %ds\n' "$((SECONDS - verify_started))"
if [[ "${1:-}" == prepare ]]; then
  exit 0
fi

log="$RUNNER_TEMP/session-tunnel.log"
# One budget for connection and public instance readiness.
deadline=$((SECONDS + 180))
if [[ "$service" == ubuntu-browser ]]; then
  remaining=$((SESSION_BROWSER_PARENT_DEADLINE - $(date +%s)))
elif [[ -n "${DURATION_MINUTES:-}" ]] || [[ -e "$RUNNER_TEMP/session-action-start" ]]; then
  # Reuse the actual Job's start and validated duration. CI fixtures have neither.
  remaining="$(PYTHONPATH="$script_dir" python3 -c 'import time; from session_action import recorded_start, session_duration_minutes; print(recorded_start() + 60 * session_duration_minutes() - int(time.time()))')"
else
  remaining=180
fi
if (( remaining < 180 )); then
  deadline=$((SECONDS + remaining))
fi
# Ubuntu GUI is additionally bounded by the existing RCA opening deadline and
# managed process group; its private RUNNER_TEMP is not the Job's RUNNER_TEMP.
if [[ "$service" == ubuntu-browser ]]; then
  # The foreground RCA service owns both background children. Revoke the
  # locator and finish their shutdown even when startup fails before Ready.
  cleanup_managed_ingress() {
    local status=$?
    trap - EXIT
    # A repeated stop signal must not interrupt the existing shutdown.
    trap '' TERM INT
    rm -f -- "$RUNNER_TEMP/session-tunnel-url" "$RUNNER_TEMP/session-tunnel-url.tmp" "$RUNNER_TEMP/session-tunnel.pid" || true
    local child
    for child in $(jobs -pr); do
      kill -TERM "$child" 2>/dev/null || true
    done
    wait || true
    exit "$status"
  }
  trap cleanup_managed_ingress EXIT
  trap 'exit 143' TERM
  trap 'exit 130' INT
  python3 "$script_dir/web_session_gate.py" managed-serve >"$RUNNER_TEMP/web-session-gate.log" 2>&1 &
  gate_pid=$!
  for ((i=0;i<60;i++)); do
    kill -0 "$gate_pid" 2>/dev/null || exit 1
    [[ -f "$RUNNER_TEMP/web-session-gate/ready" ]] && break
    sleep .1
  done
  [[ -f "$RUNNER_TEMP/web-session-gate/ready" ]] || exit 1
  [[ "$(cat "$RUNNER_TEMP/web-session-gate/port")" == 8081 ]] || exit 1
elif [[ "$service" == code-server || "$service" == chrome ]]; then
  python3 "$script_dir/web_session_gate.py" start
fi
tunnel_started=$SECONDS
# The service-specific origin and connector credential come only from the
# signed Workflow response. RCA supplies the existing parent-private path.
credentials="${SESSION_TUNNEL_CREDENTIALS:-$RUNNER_TEMP/session-tunnel-credentials}"
candidate="$(python3 "$script_dir/session_tunnel.py" origin "$credentials" "$service")"
if [[ "$service" != openlist ]]; then
  python3 "$script_dir/web_session_gate.py" origin "$candidate"
fi
drain=()
if [[ "$service" == ubuntu-browser ]]; then
  drain=(--grace-period 2s)
fi
if (( SECONDS >= deadline )); then
  echo 'Named Tunnel startup budget exhausted' >&2
  exit 1
fi
umask 077
"$binary" tunnel --no-autoupdate "${drain[@]}" run --token-file "$credentials/token" >"$log" 2>&1 &
pid=$!
printf '%s\n' "$pid" >"$RUNNER_TEMP/session-tunnel.pid"
if [[ "$service" != ubuntu-browser ]]; then
  cleanup_failed_launch() {
    local status=$?
    trap - EXIT
    if (( status != 0 )); then
      kill -TERM "$pid" 2>/dev/null || true
      wait "$pid" || true
      rm -f -- "$RUNNER_TEMP/session-tunnel.pid" "$RUNNER_TEMP/session-tunnel-url"
    fi
    exit "$status"
  }
  trap cleanup_failed_launch EXIT
  trap 'exit 143' TERM
  trap 'exit 130' INT
fi
connection_seen=false
ready=false
stage=connection_registration
while (( SECONDS < deadline )); do
  if [[ "$service" == ubuntu-browser ]] && ! kill -0 "$gate_pid" 2>/dev/null; then
    echo 'Session Gate exited before Ready' >&2
    exit 1
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    wait "$pid" || true
    python3 "$script_dir/tunnel-diagnostics.py" >&2 || true
    echo 'Cloudflare Tunnel exited before Ready' >&2
    exit 1
  fi
  if grep -Fq 'Registered tunnel connection' "$log"; then
    if [[ "$connection_seen" == false ]]; then
      connection_seen=true
      printf 'Named Tunnel connection registered: %ds\n' "$((SECONDS - tunnel_started))"
    fi
    stage=instance_proof
    if [[ "$service" == openlist ]]; then
      python3 "$script_dir/session_tunnel.py" check-openlist "$candidate" 2>/dev/null && ready=true
    else
      # The current Gate marker must match the public anonymous redirect.
      # Also retain the existing unauthenticated HTTP/WS denial checks.
      if python3 "$script_dir/web_session_gate.py" check-public 2>/dev/null; then
        stage=anonymous_access
        post="$(curl --silent --max-time 2 --request POST -H "Origin: $candidate" --output /dev/null --write-out '%{http_code}' "$candidate/")" || post=''
        ws="$(curl --silent --max-time 2 --http1.1 -H "Origin: $candidate" -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' --output /dev/null --write-out '%{http_code}' "$candidate/")" || ws=''
        [[ "$post" == 401 && "$ws" == 401 ]] && ready=true
      fi
    fi
    if [[ "$ready" == true ]] && (( SECONDS < deadline )) && kill -0 "$pid" 2>/dev/null; then
      break
    fi
    ready=false
  fi
  if (( SECONDS < deadline )); then sleep 1; fi
done
if [[ "$ready" != true ]]; then
  printf 'Named Tunnel readiness unconfirmed: stage=%s elapsed=%ds\n' "$stage" "$((SECONDS - tunnel_started))" >&2
  python3 "$script_dir/tunnel-diagnostics.py" >&2 || true
  exit 1
fi
url="$candidate"
if [[ "$service" == ubuntu-browser ]]; then
  python3 "$script_dir/web_session_gate.py" check-local
  kill -0 "$gate_pid" 2>/dev/null && kill -0 "$pid" 2>/dev/null || exit 1
  printf '%s\n' "$url" >"$RUNNER_TEMP/session-tunnel-url.tmp"
  mv -- "$RUNNER_TEMP/session-tunnel-url.tmp" "$RUNNER_TEMP/session-tunnel-url"
  # The RCA supervisor owns the shell, Gate and tunnel as one group.
  wait -n "$pid" "$gate_pid"
  exit $?
fi
printf '%s\n' "$url" >"$RUNNER_TEMP/session-tunnel-url"
if [[ "$service" == openlist ]]; then
  printf '### %s Session\n\nTunnel: %s\n\nOpenList handles user login and guest permissions. The fixed address is available while the Session runs.\n' "$service" "$url" >> "$GITHUB_STEP_SUMMARY"
elif [[ "$service" == code-server || "$service" == chrome ]]; then
  printf '### %s Session\n\nTunnel: %s\n\nOwner access uses Clerk through the local Session gate. The fixed address is available while the Session runs.\n' "$service" "$url" >> "$GITHUB_STEP_SUMMARY"
fi
echo 'Named Tunnel current instance verified; locator recorded in the GitHub Job summary'
