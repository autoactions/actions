#!/usr/bin/env bash
set -euo pipefail

# Only this Runner's isolated OpenList container and private runtime data.
docker rm --force session-openlist >/dev/null 2>&1 || true
rm -rf "${RUNNER_TEMP:?}/openlist-data"
