#!/usr/bin/env bash
set -euo pipefail
umask 077
kind="${1:-}"
case "$kind" in media-download|feishu-export|web-screenshot) ;; *) exit 2;; esac
[[ "${ATTEMPT_ID:-}" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$ ]]
[[ "${RUNNER_TEMP:-}" == /* && -d "$RUNNER_TEMP" ]]
[[ -n "${DOWNLOAD_REMOTE_PATH:-}" && -n "${RCLONE_CONFIG_CONTENT:-}" ]]
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
task_dir="$(mktemp -d "$RUNNER_TEMP/artifact-task.XXXXXXXX")"
suffix="$(printf '%s' "$ATTEMPT_ID" | cut -c1-8 | tr '[:upper:]' '[:lower:]')"
network="sa51-$suffix"
source_image="artifact-source-$suffix"
upload_image="artifact-upload-$suffix"
armed=0
cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if ((armed)); then
    bash "$repo/.github/scripts/download-network.sh" cleanup || status=1
  fi
  docker image rm "$source_image" "$upload_image" >/dev/null 2>&1 || true
  rm -rf -- "$task_dir" || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir -m 700 "$task_dir/output" "$task_dir/secret"
python3 "$repo/.github/scripts/artifact_task.py" prepare "$kind" "$task_dir/request.json"
printf '%s' "$RCLONE_CONFIG_CONTENT" > "$task_dir/secret/rclone.conf"
unset RCLONE_CONFIG_CONTENT
# Builds receive neither source input nor runtime credentials.
if [[ "$kind" == media-download ]]; then
  docker build --quiet -t "$source_image" - <<'DOCKER'
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir yt-dlp==2026.12.06
DOCKER
else
  docker build --quiet -t "$source_image" - <<'DOCKER'
FROM mcr.microsoft.com/playwright/python:v1.59.0-noble@sha256:d8d9811a0e7cfac967f0c2f55d12b739087ae4b0808577b794c2a29ed5124938
RUN pip install --no-cache-dir playwright==1.59.0 Pillow==13.0.0
DOCKER
fi
docker build --quiet -t "$upload_image" - <<'DOCKER'
FROM python:3.12-alpine@sha256:b658b05ce9c4eb97ec6fc19424818a1f31993659c2b505a532f470e83807815d
RUN apk add --no-cache "rclone=1.75.2-r0"
RUN pip install --no-cache-dir cryptography==46.0.3
DOCKER
docker run --rm --network none --entrypoint sh "$upload_image" -c 'echo "aa4d25a07f6e18bc04556062e34cc2a8c7e361381a857bd0f5a3f766152a214f  /usr/bin/rclone" | sha256sum -c -s'
bash "$repo/.github/scripts/download-network.sh" setup
armed=1
common=(--rm --network "$network" --dns 1.1.1.1
  --sysctl net.ipv6.conf.all.disable_ipv6=1
  --cap-drop ALL --security-opt no-new-privileges:true
  --read-only --user "$(id -u):$(id -g)" --env HOME=/tmp --workdir /tmp
  --volume "$repo/.github/scripts:/app:ro"
  --volume "$task_dir/request.json:/request.json:ro")
# No GitHub metadata, personal Profile, or cloud credentials in producer.
if ! docker run "${common[@]}" --tmpfs /tmp:rw,nosuid,nodev,size=512m --shm-size=512m \
  --volume "$task_dir/output:/output:rw" "$source_image" \
  python /app/artifact_task.py produce "$kind" /request.json /output 2>&1 |
  grep -E '^ARTIFACT_TASK_(PRODUCE_OK|FAILED:[A-Z][A-Z0-9_]{0,79})$'; then
  echo "ARTIFACT_TASK_SOURCE_FAILED" >&2
  exit 2
fi
# The producer has exited. Only the uploader receives the config.
docker run "${common[@]}" --tmpfs /tmp:rw,nosuid,nodev,size=32m \
  --volume "$task_dir/output:/output:ro" \
  --volume "$task_dir/secret:/secret:rw" \
  --env DOWNLOAD_REMOTE_PATH --env DOWNLOAD_RCLONE_CONFIG=/secret/rclone.conf \
  "$upload_image" python /app/artifact_task.py upload "$kind" /request.json /output
echo 'ARTIFACT_TASK_FULLY_VERIFIED'
