#!/usr/bin/env bash
set -euo pipefail

reset_admin=false
case "${1:-}" in
  '') test "$#" -eq 0 ;;
  --reset-admin) test "$#" -eq 1; reset_admin=true ;;
  *) echo 'Unsupported OpenList startup mode' >&2; exit 1 ;;
esac

if [[ -z "${SESSION_SERVICE_PASSWORD:-}" ||
      "$SESSION_SERVICE_PASSWORD" == *$'\n'* ||
      "$SESSION_SERVICE_PASSWORD" == *$'\r'* ]]; then
  echo 'SESSION_SERVICE_PASSWORD must be a non-empty single-line password' >&2
  exit 1
fi
# No local SQLite fallback: OpenList requires an approved external MySQL URI.
umask 077
startup_started=$SECONDS
mkdir -p "$RUNNER_TEMP/openlist-data"
python3 .github/scripts/openlist-db-config.py "$RUNNER_TEMP/openlist-data/config.json"
# Read-only schema guard before OpenList CLI can create tables or reset admin.
# Reuse the MySQL client provided by the GitHub-hosted Ubuntu Runner.
python3 - "$RUNNER_TEMP/openlist-data/config.json" "$RUNNER_TEMP/openlist-data/database-ca.pem" "$reset_admin" <<'PY'
import json
import os
import re
import subprocess
import sys
from pathlib import Path

try:
    config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["database"]
    name = config["name"]
    if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", name):
        raise ValueError("invalid_schema_name")
    # Credentials stay in subprocess environment, never command-line arguments or logs.
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ["RUNNER_TEMP"],
        "MYSQL_PWD": config["password"],
    }
    client = [
        "mysql", "--no-defaults", "--protocol=TCP",
        "--host=" + config["host"], "--port=" + str(config["port"]),
        "--user=" + config["user"], "--connect-timeout=8",
        "--ssl-mode=VERIFY_IDENTITY", "--ssl-ca=" + sys.argv[2],
        "--database=information_schema", "--batch", "--skip-column-names",
    ]

    def read(query):
        result = subprocess.run(
            client + ["--execute=" + query], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
            check=False,
        )
        if result.returncode != 0:
            match = re.search(r"\bERROR\s+([0-9]{4})\b", result.stderr)
            code = match.group(1) if match else "unknown"
            print("OpenList MySQL client error code: " + code, file=sys.stderr)
            raise ValueError("mysql_client_failed")
        return result.stdout.strip()

    if read("SELECT COUNT(*) FROM information_schema.schemata "
            "WHERE schema_name='" + name + "'") != "1":
        raise ValueError("schema_missing")
    # Treat all views as unexpected, even if they have OpenList-like names.
    rows = read("SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema='" + name + "' ORDER BY table_name LIMIT 257").splitlines()
    if len(rows) > 256:
        raise ValueError("schema_object_limit")
    tables = []
    for row in rows:
        parts = row.split("\t")
        if len(parts) != 2 or not parts[0].startswith("x_") or parts[1] != "BASE TABLE":
            raise ValueError("unexpected_objects")
        tables.append(parts[0])
    # A lone x_users table is not proof that this is an OpenList database.
    # The pinned OpenList v4.2.6 migrates these three core models together.
    if tables and not {"x_users", "x_storages", "x_setting_items"}.issubset(tables):
        raise ValueError("incomplete_schema")
    # A recovery request must never initialize an empty or unintended database.
    if sys.argv[3] == "true" and not tables:
        raise ValueError("empty_recovery_schema")
except (OSError, ValueError, KeyError, IndexError, TypeError,
        subprocess.TimeoutExpired) as exc:
    known = {"invalid_schema_name", "schema_missing", "mysql_client_failed",
             "schema_object_limit", "unexpected_objects", "incomplete_schema",
             "empty_recovery_schema"}
    reason = ("mysql_client_timeout" if isinstance(exc, subprocess.TimeoutExpired)
              else "mysql_client_os_error" if isinstance(exc, OSError)
              else str(exc) if isinstance(exc, ValueError) and str(exc) in known
              else "unexpected_preflight_state")
    print("OpenList MySQL read-only preflight failed; initialization refused", file=sys.stderr)
    print("OpenList preflight reason: " + reason, file=sys.stderr)
    sys.exit(1)
print("OpenList MySQL read-only preflight passed")
PY
printf 'OpenList config and MySQL preflight: %ds\n' "$((SECONDS - startup_started))"
unset OPENLIST_DATABASE_URI OPENLIST_DATABASE_CA
export OPENLIST_ADMIN_PASSWORD="$SESSION_SERVICE_PASSWORD"
unset SESSION_SERVICE_PASSWORD

# Pin the same OpenList runtime image for initialization and service.
image='openlistteam/openlist@sha256:c555c6e1c8af2aead38ed12ec761ac077fdf046d19cf033414be8e056aec6b64'
mount="type=bind,source=$RUNNER_TEMP/openlist-data,target=/opt/openlist/data"
# Explicit acquisition separates image cold-pull time from database bootstrap.
# Reuse an already cached, digest-pinned image without a registry round trip.
image_started=$SECONDS
if ! docker image inspect "$image" >/dev/null 2>&1; then
  if ! docker pull --quiet "$image" >/dev/null 2>&1; then
    echo 'OpenList pinned image unavailable' >&2
    exit 1
  fi
fi
printf 'OpenList pinned image acquisition: %ds\n' "$((SECONDS - image_started))"
# Existing persistent MySQL admin passwords are never changed by a Session.
# Password recovery is explicit; the reset workflow serializes against Sessions.
if [[ "$reset_admin" == true ]]; then
  admin_started=$SECONDS
  # The official CLI bootstraps MySQL; suppress all diagnostics containing Secrets.
  if ! docker run --rm --user "$(id -u):$(id -g)" \
      --mount "$mount" --env OPENLIST_ADMIN_PASSWORD \
      --env 'SSL_CERT_FILE=/opt/openlist/data/database-ca.pem' \
      --entrypoint /bin/sh "$image" -c \
      './openlist admin set "$OPENLIST_ADMIN_PASSWORD" >/dev/null 2>&1' \
      >/dev/null 2>&1; then
    echo 'OpenList admin password reset failed' >&2
    exit 1
  fi
  printf 'OpenList one-time admin password reset: %ds\n' "$((SECONDS - admin_started))"
fi
service_started=$SECONDS

docker run --detach --rm --name session-openlist \
  --user "$(id -u):$(id -g)" \
  --publish 127.0.0.1:5244:5244 \
  --mount "$mount" \
  --env OPENLIST_ADMIN_PASSWORD \
  --env 'SSL_CERT_FILE=/opt/openlist/data/database-ca.pem' \
  "$image" >/dev/null
printf 'OpenList container launch: %ds\n' "$((SECONDS - service_started))"
http_started=$SECONDS
ready=false
for _ in $(seq 1 45); do
  if curl --fail --silent --max-time 2 http://127.0.0.1:5244/ >/dev/null; then
    ready=true
    break
  fi
  sleep 2
done
if [[ "$ready" != true ]]; then
  printf 'OpenList local HTTP readiness failed: %ds\n' "$((SECONDS - http_started))" >&2
  exit 1
fi
printf 'OpenList local HTTP readiness: %ds\n' "$((SECONDS - http_started))"
login_started=$SECONDS
# Ready must mean the configured ephemeral admin can actually log in.
python3 - <<'PY'
import json
import os
import time
import urllib.error
import urllib.request

password = os.environ["OPENLIST_ADMIN_PASSWORD"]
url = "http://127.0.0.1:5244/api/auth/login"
payload = json.dumps({"username": "admin", "password": password}).encode()
for attempt in range(10):
    try:
        request = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=4) as response:
            result = json.load(response)
        if result.get("code") == 200 and (result.get("data") or {}).get("token"):
            print("OpenList admin login validated")
            break
    except (OSError, ValueError, TypeError):
        pass
    if attempt != 9:
        time.sleep(2)
else:
    raise SystemExit("OpenList admin login verification failed")
PY
printf 'OpenList admin login verification: %ds\n' "$((SECONDS - login_started))"
printf 'OpenList service and admin login: %ds\n' "$((SECONDS - service_started))"
printf 'OpenList total local startup: %ds\n' "$((SECONDS - startup_started))"
