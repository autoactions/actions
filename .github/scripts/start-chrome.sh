#!/usr/bin/env bash
set -euo pipefail
# The Chrome GUI is bound to loopback; the OTP-protected Quick Tunnel is
# its only externally accessible authentication boundary.
# Reuse the original tsvc web-accessible Chrome image, pinned by immutable digest.
startup_started=$SECONDS
config="$RUNNER_TEMP/chrome-config"
mode="${SESSION_BROWSER_PROFILE_MODE:-independent}"
if [[ "${1:-}" != prepare ]]; then
  case "$mode" in
    independent) mkdir -p "$config" ;;
    shared) python3 .github/scripts/chrome_profile_session.py prepare ;;
    *) echo 'Invalid Chrome Profile mode' >&2; exit 1 ;;
  esac
fi

image='lscr.io/linuxserver/chrome@sha256:49a019a04b8d38422609d3c586636293417f61886704d516b7d5233cb4bd0b12'
image_started=$SECONDS
# Respect the digest-pinned local image; do not contact the registry if cached.
if ! docker image inspect "$image" >/dev/null 2>&1; then
  # The upstream registry may briefly rate-limit anonymous GitHub Runners.
  for attempt in 1 2 3; do
    if docker pull "$image" >/dev/null 2>&1; then
      break
    fi
    if [[ "$attempt" == 3 ]]; then
      echo 'Pinned Chrome image could not be fetched' >&2
      exit 1
    fi
    sleep 5
  done
fi
printf 'Chrome pinned image acquisition: %ds
' "$((SECONDS - image_started))"
if [[ "${1:-}" == prepare ]]; then
  exit 0
fi
shared_args=()
if [[ "$mode" == shared ]]; then
  # Shared startup uses the existing verified menu, host Chrome and private CDP.
  python3 .github/scripts/chrome_profile_session.py menu "$image"
  profile="$RUNNER_TEMP/session-rca/browser-data/browser-profile"
  shared_args=(
    --env 'RESTART_APP=false'
    --env "PUID=$(id -u)" --env "PGID=$(id -g)"
    --env 'CHROME_CLI=--user-data-dir=/shared-profile --remote-debugging-port=0 --remote-debugging-address=127.0.0.1 about:blank'
    --mount "type=bind,source=$profile,target=/shared-profile"
    --mount 'type=bind,source=/opt/google/chrome,target=/opt/google/chrome,readonly'
  )
fi
gui_started=$SECONDS
docker run --detach --rm --name session-chrome \
  --publish 127.0.0.1:3000:3000 \
  --shm-size 1g \
  --env 'START_DOCKER=false' \
  --mount "type=bind,source=$config,target=/config" \
  "${shared_args[@]}" \
  "$image" >/dev/null

# Confirm the local GUI is reachable. No remote access exists until the
# *separately verified* email-OTP Cloudflare Tunnel is started.
ready=false
for _ in $(seq 1 90); do
  status="$(curl --silent --output /dev/null --write-out '%{http_code}' --max-time 3 http://127.0.0.1:3000/ || true)"
  if [[ "$status" == 200 ]]; then
    ready=true
    break
  fi
  sleep 2
done
test "$ready" = true
if [[ "$mode" == shared ]]; then
  python3 .github/scripts/chrome_profile_session.py ready
fi
printf 'Chrome GUI and local HTTP readiness: %ds
' "$((SECONDS - gui_started))"
printf 'Chrome total local startup: %ds
' "$((SECONDS - startup_started))"
