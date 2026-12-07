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

# Code-server and independent Chrome use the same local Clerk gate.
# Ubuntu on-demand browser retains its separately owned OTP ingress.
# OpenList handles its own native login and guest permissions.
email_gate=false
if [[ "$service" == ubuntu-browser ]]; then email_gate=true; fi
allowed_mail=''
if [[ "$email_gate" == true ]]; then
  allowed_mail="${OWNER_EMAIL:-}"
  # Match the whole mailbox: no whitespace, lists, wildcard, malformed dot
  # placement or malformed domain labels. Never normalize or choose a recipient.
  email_pattern='^[A-Za-z0-9_%+-]+(\.[A-Za-z0-9_%+-]+)*@([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$'
  if [[ ! "$allowed_mail" =~ $email_pattern ]]; then
    echo 'OWNER_EMAIL must contain exactly one explicit email address' >&2
    exit 1
  fi
fi
unset OWNER_EMAIL

# Official immutable cloudflared 2026.10.3 linux-amd64 with protected Quick Tunnel support.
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
if [[ "$email_gate" == true ]]; then
  # Consume the entire help stream: grep -q may close early and trigger SIGPIPE (141) under pipefail.
  "$binary" tunnel --help 2>&1 | grep -F -- '--allowed-mail' >/dev/null
fi

printf 'Cloudflared verification: %ds\n' "$((SECONDS - verify_started))"
if [[ "${1:-}" == prepare ]]; then
  exit 0
fi

log="$RUNNER_TEMP/session-tunnel.log"
# One budget for allocation, backoff and HTTPS readiness, not one per attempt.
deadline=$((SECONDS + 120))
if [[ "$service" != ubuntu-browser ]] && { [[ -n "${DURATION_MINUTES:-}" ]] || [[ -e "$RUNNER_TEMP/session-action-start" ]]; }; then
  # Reuse the actual Job's start and validated duration. CI fixtures have neither.
  remaining="$(PYTHONPATH="$script_dir" python3 -c 'import time; from session_action import recorded_start, session_duration_minutes; print(recorded_start() + 60 * session_duration_minutes() - int(time.time()))')"
  if (( remaining < 120 )); then
    deadline=$((SECONDS + remaining))
  fi
fi
# Ubuntu GUI is additionally bounded by the existing RCA opening deadline and
# managed process group; its private RUNNER_TEMP is not the Job's RUNNER_TEMP.
rm -f -- "$RUNNER_TEMP/session-tunnel-url" "$RUNNER_TEMP/session-tunnel-url.tmp"
if [[ "$service" == code-server || "$service" == chrome ]]; then
  python3 "$script_dir/web_session_gate.py" start
fi
tunnel_started=$SECONDS
wait_ready() {
  while (( SECONDS < deadline )); do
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
        # reachable anonymously. An OTP redirect or generic HTTP 200 cannot pass.
        if curl --fail --silent --show-error --max-time "$probe_timeout" "$candidate/api/public/settings" 2>/dev/null |
          python3 -c 'import json,sys; r=json.load(sys.stdin); sys.exit(0 if isinstance(r,dict) and r.get("code")==200 and isinstance(r.get("data"),dict) else 1)' 2>/dev/null &&
          (( SECONDS < deadline )) && kill -0 "$pid" 2>/dev/null; then
          url="$candidate"
          return 0
        fi
      elif [[ "$service" == code-server || "$service" == chrome ]]; then
        # The actual allocated locator binds the otherwise closed local gate.
        python3 "$script_dir/web_session_gate.py" origin "$candidate" || return 1
        headers="$RUNNER_TEMP/session-tunnel-headers"
        : >"$headers" || return 1
        status="$(curl --silent --show-error --max-time "$probe_timeout" --dump-header "$headers" --output /dev/null --write-out '%{http_code}' "$candidate/" 2>/dev/null || true)"
        location="$(awk 'tolower($1) == "location:" { gsub(/\r/, "", $2); print $2 }' "$headers" 2>/dev/null | tail -n 1 || true)"
        if [[ "$status" == 302 && "$location" == /_session/login ]]; then
          probe_timeout=$((deadline - SECONDS))
          (( probe_timeout > 0 )) || break
          (( probe_timeout <= 2 )) || probe_timeout=2
          post="$(curl --silent --max-time "$probe_timeout" --request POST -H "Origin: $candidate" --output /dev/null --write-out '%{http_code}' "$candidate/" || true)"
          probe_timeout=$((deadline - SECONDS))
          (( probe_timeout > 0 )) || break
          (( probe_timeout <= 2 )) || probe_timeout=2
          ws="$(curl --silent --max-time "$probe_timeout" --http1.1 -H "Origin: $candidate" -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' --output /dev/null --write-out '%{http_code}' "$candidate/" || true)"
          if [[ "$post" == 401 && "$ws" == 401 ]] && (( SECONDS < deadline )) && kill -0 "$pid" 2>/dev/null; then
            url="$candidate"
            return 0
          fi
        fi
      else
        # Protected sessions must redirect anonymous GETs to the OTP broker.
        headers="$RUNNER_TEMP/session-tunnel-headers"
        : >"$headers" || return 1
        status="$(curl --silent --show-error --max-time "$probe_timeout" --dump-header "$headers" --output /dev/null --write-out '%{http_code}' "$candidate/" 2>/dev/null || true)"
        location="$(awk 'tolower($1) == "location:" { gsub(/\r/, "", $2); print $2 }' "$headers" 2>/dev/null | tail -n 1 || true)"
        if [[ "$status" == 302 && "$location" == https://login.trycloudflare.com/authorize\?* ]] &&
          (( SECONDS < deadline )) && kill -0 "$pid" 2>/dev/null; then
          url="$candidate"
          return 0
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
  if [[ "$email_gate" == false ]]; then
    "$binary" tunnel --no-autoupdate --url "http://127.0.0.1:$port" >"$log" 2>&1 &
  else
    drain=()
    if [[ "$service" == ubuntu-browser ]]; then
      # RCA gives this owned ingress five seconds for normal group cleanup.
      # Bound cloudflared's request drain within that budget, not its 30s default.
      drain=(--grace-period 2s)
    fi
    "$binary" tunnel --no-autoupdate --url "http://127.0.0.1:$port" --allowed-mail "$allowed_mail" "${drain[@]}" >"$log" 2>&1 &
  fi
  pid=$!
  printf '%s\n' "$pid" >"$RUNNER_TEMP/session-tunnel.pid"
  result=0
  wait_ready || result=$?
  if (( result == 0 )); then break; fi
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
  printf '%s\n' "$url" >"$RUNNER_TEMP/session-tunnel-url.tmp"
  mv -- "$RUNNER_TEMP/session-tunnel-url.tmp" "$RUNNER_TEMP/session-tunnel-url"
  # The RCA supervisor owns this foreground shell and cloudflared as a
  # single process group. Never publish this locator to a Job summary.
  wait "$pid"
  exit $?
fi
printf '%s\n' "$url" >"$RUNNER_TEMP/session-tunnel-url"
if [[ "$service" == openlist ]]; then
  printf '### %s Session\n\nTunnel: %s\n\nOpenList handles user login and guest permissions; this public URL has no Cloudflare email gate. The tunnel expires with the GitHub Job.\n' "$service" "$url" >> "$GITHUB_STEP_SUMMARY"
elif [[ "$service" == code-server || "$service" == chrome ]]; then
  printf '### %s Session\n\nTunnel: %s\n\nOwner access uses Clerk through the local Session gate. The tunnel expires with the GitHub Job.\n' "$service" "$url" >> "$GITHUB_STEP_SUMMARY"
else
  printf '### %s Session\n\nTunnel: %s\n\nThe email one-time PIN is the only access gate. The tunnel expires with the GitHub Job.\n' "$service" "$url" >> "$GITHUB_STEP_SUMMARY"
fi
echo 'Cloudflare Tunnel is ready; locator recorded in the GitHub Job summary'
