#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
service="${SESSION_SERVICE:-}"
case "$service" in
  chrome|code-server) port=8081 ;;
  openlist) port=5244 ;;
  ubuntu-browser)
    port="${SESSION_BROWSER_GUI_PORT:-}"
    [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] && (( port <= 65535 )) || { echo 'Invalid browser GUI loopback port' >&2; exit 1; }
    umask 077
    ;;
  *) echo 'Unknown tunnel service' >&2; exit 1 ;;
esac

# All protected GUIs use the shared Clerk gate. OpenList owns native auth.
# Ubuntu's gate remains a child of its existing RCA-managed ingress group.
# Official immutable cloudflared 2026.10.3 linux-amd64 for Quick Tunnels.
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
# One budget for allocation, backoff and HTTPS readiness, not one per attempt.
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
rm -f -- "$RUNNER_TEMP/session-tunnel-url" "$RUNNER_TEMP/session-tunnel-url.tmp"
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
  port="$(cat "$RUNNER_TEMP/web-session-gate/port")"
  [[ "$port" =~ ^[1-9][0-9]{0,4}$ ]] && (( port <= 65535 )) || exit 1
elif [[ "$service" == code-server || "$service" == chrome ]]; then
  python3 "$script_dir/web_session_gate.py" start
fi
tunnel_started=$SECONDS
probe_http() {
  local stage=$1 output=$2
  shift 2
  # Keep response data on stdout; emit only safe numeric diagnostics on stderr.
  curl --silent --write-out "${output}%{stderr}Quick Tunnel probe $stage: curl_exit=%{exitcode} HTTP=%{http_code} elapsed=%{time_total}s\n" "$@"
}
wait_ready() {
  while (( SECONDS < deadline )); do
    if [[ "$service" == ubuntu-browser ]] && ! kill -0 "$gate_pid" 2>/dev/null; then return 1; fi
    if ! kill -0 "$pid" 2>/dev/null; then
      local exit_status=0
      wait "$pid" || exit_status=$?
      rm -f -- "$RUNNER_TEMP/session-tunnel.pid" || return 1
      python3 "$script_dir/tunnel-diagnostics.py" >&2 || true
      # Match the pinned cloudflared's explicit provisioning rejection, not a
      # generic 429, DNS/network error, or an already allocated tunnel.
      if [[ "$exit_status" == 1 && "$locator_seen" == false && "$connection_seen" == false ]] &&
        ! grep -Eq 'https://[a-z0-9-]+\.trycloudflare\.com|Registered tunnel connection' "$log" &&
        grep -Eq '(^|[[:space:]])quick tunnel provisioning failed with status 429(:|[[:space:]]*$)' "$log"; then
        return 42
      fi
      echo 'Cloudflare Tunnel exited before Ready' >&2
      return 1
    fi
    local probe_timeout=$((deadline - SECONDS))
    (( probe_timeout <= 4 )) || probe_timeout=4
    (( probe_timeout > 0 )) || break
    if [[ "$connection_seen" == false ]] && grep -Fq 'Registered tunnel connection' "$log"; then
      connection_seen=true
      printf 'Quick Tunnel connection registered (observed): %ds\n' "$((SECONDS - tunnel_started))"
    fi
    candidate="$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$log" | head -n 1 || true)"
    if [[ -n "$candidate" ]]; then
      if [[ "$locator_seen" == false ]]; then
        locator_seen=true
        locator_elapsed=$((SECONDS - tunnel_started))
        printf 'Quick Tunnel locator available: %ds\n' "$locator_elapsed"
      fi
      if [[ "$service" == openlist ]]; then
        # A public Tunnel is Ready only when the actual OpenList public API is
        # reachable anonymously. An authentication redirect or generic HTTP 200 cannot pass.
        if probe_http public '' --fail --max-time "$probe_timeout" "$candidate/api/public/settings" |
          python3 -c 'import json,sys; r=json.load(sys.stdin); sys.exit(0 if isinstance(r,dict) and r.get("code")==200 and isinstance(r.get("data"),dict) else 1)' 2>/dev/null &&
          (( SECONDS < deadline )) && kill -0 "$pid" 2>/dev/null; then
          url="$candidate"
          return 0
        fi
      else
        # The actual allocated locator binds the otherwise closed local gate.
        python3 "$script_dir/web_session_gate.py" origin "$candidate" || return 1
        headers="$RUNNER_TEMP/session-tunnel-headers"
        : >"$headers" || return 1
        get_rc=0
        status="$(probe_http GET '%{http_code}' --max-time "$probe_timeout" --dump-header "$headers" --output /dev/null "$candidate/")" || get_rc=$?
        location="$(awk 'tolower($1) == "location:" { gsub(/\r/, "", $2); print $2 }' "$headers" 2>/dev/null | tail -n 1 || true)"
        if (( get_rc == 0 )) && [[ "$status" == 302 && "$location" == /_session/login ]]; then
          probe_timeout=$((deadline - SECONDS))
          (( probe_timeout > 0 )) || break
          (( probe_timeout <= 2 )) || probe_timeout=2
          post_rc=0
          post="$(probe_http POST '%{http_code}' --max-time "$probe_timeout" --request POST -H "Origin: $candidate" --output /dev/null "$candidate/")" || post_rc=$?
          probe_timeout=$((deadline - SECONDS))
          (( probe_timeout > 0 )) || break
          (( probe_timeout <= 2 )) || probe_timeout=2
          ws_rc=0
          ws="$(probe_http WS '%{http_code}' --max-time "$probe_timeout" --http1.1 -H "Origin: $candidate" -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' --output /dev/null "$candidate/")" || ws_rc=$?
          if [[ "$post" == 401 && "$ws" == 401 ]] && (( post_rc == 0 && ws_rc == 0 && SECONDS < deadline )) && kill -0 "$pid" 2>/dev/null; then
            url="$candidate"
            return 0
          fi
        fi
      fi
    fi
    local pause=$((deadline - SECONDS))
    (( pause <= 2 )) || pause=2
    if (( pause > 0 )); then sleep "$pause"; fi
  done
  printf 'Quick Tunnel readiness failed: elapsed=%ds locator_seen=%s\n' "$((SECONDS - tunnel_started))" "$locator_seen" >&2
  python3 "$script_dir/tunnel-diagnostics.py" >&2 || true
  echo 'Cloudflare Tunnel access check never became reachable' >&2
  return 1
}

for attempt in 1 2 3; do
  if (( SECONDS >= deadline )); then
    echo 'Quick Tunnel startup budget exhausted' >&2
    exit 1
  fi
  url=''
  locator_seen=false
  locator_elapsed=0
  connection_seen=false
  drain=()
  if [[ "$service" == ubuntu-browser ]]; then
    drain=(--grace-period 2s)
  fi
  printf 'Quick Tunnel allocation attempt %d/3 at %s\n' "$attempt" "$(date -u +%FT%TZ)"
  "$binary" tunnel --no-autoupdate --url "http://127.0.0.1:$port" "${drain[@]}" >"$log" 2>&1 &
  pid=$!
  printf '%s\n' "$pid" >"$RUNNER_TEMP/session-tunnel.pid"
  result=0
  wait_ready || result=$?
  case "$result" in
    0) echo "Quick Tunnel attempt $attempt/3: ready"; break ;;
    42) echo "Quick Tunnel attempt $attempt/3: provisioning_429" >&2 ;;
    *) echo "Quick Tunnel attempt $attempt/3: failed" >&2 ;;
  esac
  if (( result != 42 )); then exit 1; fi
  if (( attempt == 3 )); then
    echo 'Quick Tunnel provisioning rate limited; attempts exhausted' >&2
    exit 1
  fi
  delay=$((15 * attempt + RANDOM % 3))
  if (( SECONDS + delay >= deadline )); then
    echo 'Quick Tunnel provisioning rate limited; insufficient startup budget' >&2
    exit 1
  fi
  printf 'Quick Tunnel provisioning rate limited; retry %d/2 after %ds\n' "$attempt" "$delay" >&2
  sleep "$delay"
done
printf 'Quick Tunnel HTTPS readiness after locator: %ds\n' "$((SECONDS - tunnel_started - locator_elapsed))"
if [[ "$connection_seen" == false ]]; then
  echo 'Quick Tunnel connection registration marker not observed before Ready'
fi
if [[ "$service" == ubuntu-browser ]]; then
  python3 "$script_dir/web_session_gate.py" check-local
  kill -0 "$gate_pid" 2>/dev/null && kill -0 "$pid" 2>/dev/null || exit 1
  printf '%s\n' "$url" >"$RUNNER_TEMP/session-tunnel-url.tmp"
  mv -- "$RUNNER_TEMP/session-tunnel-url.tmp" "$RUNNER_TEMP/session-tunnel-url"
  # The RCA supervisor owns the shell, Gate and tunnel as one group.
  # Either dependency exiting ends the ingress; supervisor cleans up.
  wait -n "$pid" "$gate_pid"
  exit $?
fi
printf '%s\n' "$url" >"$RUNNER_TEMP/session-tunnel-url"
if [[ "$service" == openlist ]]; then
  printf '### %s Session\n\nTunnel: %s\n\nOpenList handles user login and guest permissions; this public URL has no Cloudflare email gate. The tunnel expires with the GitHub Job.\n' "$service" "$url" >> "$GITHUB_STEP_SUMMARY"
elif [[ "$service" == code-server || "$service" == chrome ]]; then
  printf '### %s Session\n\nTunnel: %s\n\nOwner access uses Clerk through the local Session gate. The tunnel expires with the GitHub Job.\n' "$service" "$url" >> "$GITHUB_STEP_SUMMARY"
fi
echo 'Cloudflare Tunnel is ready; locator recorded in the GitHub Job summary'
