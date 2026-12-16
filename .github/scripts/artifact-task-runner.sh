#!/usr/bin/env bash
set -euo pipefail
umask 077
kind="${1:-}"
mode="${2:-direct}"
case "$mode" in direct) ;; handoff) [[ "$kind" != media-download ]] ;; *) exit 2;; esac
export ARTIFACT_OUTPUT_MODE="$mode"
case "$kind" in media-download|feishu-export|web-screenshot) ;; *) exit 2;; esac
[[ "${ATTEMPT_ID:-}" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$ ]]
[[ "${RUNNER_TEMP:-}" == /* && -d "$RUNNER_TEMP" ]]
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
[[ -n "${TASK_RESULT_FILE:-}" && "$TASK_RESULT_FILE" == "$RUNNER_TEMP/artifact-task-result.json" ]]
task_dir="$(mktemp -d "$RUNNER_TEMP/artifact-task.XXXXXXXX")"
report_dir="$task_dir/report"
report_file="$report_dir/result.json"
phase=prepare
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
  if [[ -f "$report_file" && ! -L "$report_file" ]]; then
    if ((status != 0)); then
      python3 "$repo/.github/scripts/artifact_task_report.py" interrupted "$report_file" "$phase" || true
    fi
    rm -f -- "$TASK_RESULT_FILE.tmp" || true
    if install -m 600 "$report_file" "$TASK_RESULT_FILE.tmp" &&
       mv -f -- "$TASK_RESULT_FILE.tmp" "$TASK_RESULT_FILE"; then
      :
    else
      status=1
    fi
  fi
  docker image rm "$source_image" "$upload_image" >/dev/null 2>&1 || true
  rm -rf -- "$task_dir" || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir -m 700 "$task_dir/output" "$task_dir/secret" "$report_dir"
install -m 600 "$TASK_RESULT_FILE" "$report_file"
TASK_RESULT_FILE="$report_file" python3 "$repo/.github/scripts/artifact_task.py" prepare "$kind" "$task_dir/request.json"
if [[ "$mode" == direct ]]; then
  printf '%s' "$RCLONE_CONFIG_CONTENT" > "$task_dir/secret/rclone.conf"
  unset RCLONE_CONFIG_CONTENT
fi
# Builds receive neither source input nor runtime credentials.
phase=build_source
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
if [[ "$mode" == direct ]]; then
phase=build_uploader
docker build --quiet -t "$upload_image" - <<'DOCKER'
FROM python:3.12-alpine@sha256:b658b05ce9c4eb97ec6fc19424818a1f31993659c2b505a532f470e83807815d
RUN apk add --no-cache "rclone=1.75.2-r0"
RUN pip install --no-cache-dir cryptography==46.0.3
DOCKER
docker run --rm --network none --entrypoint sh "$upload_image" -c 'echo "aa4d25a07f6e18bc04556062e34cc2a8c7e361381a857bd0f5a3f766152a214f  /usr/bin/rclone" | sha256sum -c -s'
fi
phase=network
bash "$repo/.github/scripts/download-network.sh" setup
armed=1
common=(--rm --network "$network" --dns 1.1.1.1
  --sysctl net.ipv6.conf.all.disable_ipv6=1
  --cap-drop ALL --security-opt no-new-privileges:true
  --read-only --user "$(id -u):$(id -g)" --env HOME=/tmp --workdir /tmp
  --volume "$repo/.github/scripts:/app:ro"
  --volume "$task_dir/request.json:/request.json:ro")
# The producer receives neither the signed report nor cloud credentials.
phase=produce
python3 "$repo/.github/scripts/artifact_task_report.py" stage "$report_file" produce
set +e
producer_output="$(docker run "${common[@]}" --tmpfs /tmp:rw,nosuid,nodev,size=512m --shm-size=512m \
  --env ARTIFACT_OUTPUT_MODE="$mode" --volume "$task_dir/output:/output:rw" "$source_image" \
  python /app/artifact_task.py produce "$kind" /request.json /output 2>&1 |
  grep -E '^ARTIFACT_TASK_(PRODUCE_OK|FAILED:[A-Z][A-Z0-9_]{0,79})$')"
producer_status=$?
set -e
if ((producer_status != 0)); then
  producer_code="$(printf '%s\n' "$producer_output" | sed -nE 's/^ARTIFACT_TASK_FAILED:([A-Z][A-Z0-9_]{0,79})$/\1/p' | tail -1)"
  python3 "$repo/.github/scripts/artifact_task_report.py" fail "$report_file" produce "${producer_code:-PRODUCER_FAILED}"
  echo "ARTIFACT_TASK_SOURCE_FAILED" >&2
  exit 2
fi
printf '%s\n' "$producer_output"
case "$kind" in
  media-download)
    artifact_count="$(find "$task_dir/output" -maxdepth 1 -type f ! -name "media-receipt.json" ! -name ".*" ! -name "*.part" ! -name "*.ytdl" -print0 | python3 -c 'import sys; print(sys.stdin.buffer.read().count(b"\0"))')"
    ;;
  feishu-export)
    [[ -f "$task_dir/output/archive.zip" && ! -L "$task_dir/output/archive.zip" ]] && artifact_count=1 || artifact_count=0
    ;;
  web-screenshot)
    [[ -f "$task_dir/output/screenshot.png" && ! -L "$task_dir/output/screenshot.png" ]] && artifact_count=1 || artifact_count=0
    ;;
esac
python3 "$repo/.github/scripts/artifact_task_report.py" produced "$report_file" "$artifact_count"
# Only the trusted uploader receives the report and cloud credentials.
phase=upload
if [[ "$mode" == handoff ]]; then
  TASK_RESULT_FILE="$report_file" python3 "$repo/.github/scripts/file_handoff.py" produce "$kind" "$task_dir/output"
  phase=complete
  exit 0
fi
python3 "$repo/.github/scripts/artifact_task_report.py" stage "$report_file" upload
docker run "${common[@]}" --tmpfs /tmp:rw,nosuid,nodev,size=32m \
  --volume "$task_dir/output:/output:ro" \
  --volume "$task_dir/secret:/secret:rw" \
  --volume "$report_dir:/report:rw" --env TASK_RESULT_FILE=/report/result.json \
  --env DOWNLOAD_REMOTE_PATH --env DOWNLOAD_RCLONE_CONFIG=/secret/rclone.conf \
  "$upload_image" python /app/artifact_task.py upload "$kind" /request.json /output
phase=complete
echo 'ARTIFACT_TASK_FULLY_VERIFIED'
