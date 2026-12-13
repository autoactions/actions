#!/usr/bin/env bash
set -euo pipefail

reset_admin=false
task_runtime=false
cloud_download=false
case "${1:-}" in
  '') test "$#" -eq 0 ;;
  --reset-admin) test "$#" -eq 1; reset_admin=true ;;
  --task-runtime) test "$#" -eq 1; task_runtime=true ;;
  --cloud-download) test "$#" -eq 1; task_runtime=true; if [[ "${CLOUD_TOOL:-aria2}" == aria2 ]]; then cloud_download=true; fi ;;
  *) echo 'Unsupported OpenList startup mode' >&2; exit 1 ;;
esac

if [[ -z "${SESSION_SERVICE_PASSWORD:-}" ||
      "$SESSION_SERVICE_PASSWORD" == *$'\n'* ||
      "$SESSION_SERVICE_PASSWORD" == *$'\r'* ]]; then
  echo 'SESSION_SERVICE_PASSWORD must be a non-empty single-line password' >&2
  exit 1
fi
# Sessions and admin recovery require an existing PostgreSQL schema.
umask 077
startup_started=$SECONDS
mkdir -p "$RUNNER_TEMP/openlist-data"
config_args=("$RUNNER_TEMP/openlist-data/config.json")
if [[ "$task_runtime" == true ]]; then
  config_args+=(--task-runtime)
fi
python3 .github/scripts/openlist-db-config.py "${config_args[@]}"
python3 - "$RUNNER_TEMP/openlist-data/config.json" <<'PREFLIGHT'
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# Column/type contract observed from the pinned OpenList native PostgreSQL schema.
# Keep this in sync with the digest-pinned runtime when deliberately upgrading it.
expected = {
    "x_meta": "id:int8 path:text read_users:text read_users_sub:bool write_users:text write_users_sub:bool password:text p_sub:bool write:bool w_sub:bool hide:text h_sub:bool readme:text r_sub:bool header:text header_sub:bool",
    "x_search_nodes": "parent:text name:text is_dir:bool size:int8",
    "x_setting_items": "key:text value:text help:text type:text options:text group:int8 flag:int8 index:int8",
    "x_sharing_dbs": "id:varchar files_raw:text expires:timestamptz pwd:text accessed:int8 max_accessed:int8 creator_id:int8 disabled:bool remark:text readme:text header:text order_by:text order_direction:text extract_folder:text",
    "x_ssh_public_keys": "id:int8 user_id:int8 title:text fingerprint:text key_str:text added_time:timestamptz last_used_time:timestamptz",
    "x_storages": "id:int8 mount_path:text order:int8 driver:text cache_expiration:int8 custom_cache_policies:text status:text addition:text remark:text modified:timestamptz disabled:bool disable_index:bool enable_sign:bool order_by:text order_direction:text extract_folder:text web_proxy:bool webdav_policy:text proxy_range:bool down_proxy_url:text disable_proxy_sign:bool",
    "x_task_items": "key:text persist_data:text",
    "x_users": "id:int8 username:text pwd_hash:text pwd_ts:int8 salt:text password:text base_path:text role:int8 disabled:bool permission:int4 otp_secret:text sso_id:text authn:text allow_ldap:bool",
}
try:
    cfg = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["database"]
    env = {k: os.environ[k] for k in ("PATH", "SSL_CERT_FILE", "SSL_CERT_DIR") if k in os.environ}
    env.update(HOME=os.environ["RUNNER_TEMP"], PGHOST=cfg["host"],
               PGPORT=str(cfg["port"]), PGUSER=cfg["user"], PGDATABASE=cfg["name"],
               PGPASSWORD=cfg["password"], PGSSLMODE="verify-full", PGSSLROOTCERT="system",
               PGCHANNELBINDING="require", PGCONNECT_TIMEOUT="8",
               PGOPTIONS="-c search_path=public -c default_transaction_read_only=on -c statement_timeout=12000",
               LC_ALL="C")
    def read(sql):
        result = subprocess.run(["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                                 "-v", "VERBOSITY=verbose", "-c", sql],
                                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=20)
        if result.returncode:
            code = re.search(r"ERROR:  ([0-9A-Z]{5}):", result.stderr)
            if code:
                print("OpenList PostgreSQL SQLSTATE: " + code.group(1), file=sys.stderr)
            reason = ("tls_verification_failed" if "certificate" in result.stderr.lower() else
                      "database_client_failed")
            raise ValueError(reason)
        return result.stdout.strip()

    # Inspect the actual relations, not merely names exposed by information_schema.
    # Normal indexes/sequences must be attached to one of the application tables.
    rows = json.loads(read("""
SELECT coalesce(json_agg(row_to_json(q)), '[]'::json) FROM (
  SELECT c.relname AS name, c.relkind AS kind,
    coalesce(i.relname, seq.relname, '') AS owner,
    CASE WHEN c.relkind='r' THEN ARRAY(
      SELECT a.attname || ':' || t.typname
      FROM pg_attribute a JOIN pg_type t ON t.oid=a.atttypid
      WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
        AND t.typnamespace='pg_catalog'::regnamespace
    ) END AS columns
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
  LEFT JOIN pg_index ix ON ix.indexrelid=c.oid
  LEFT JOIN pg_class i ON i.oid=ix.indrelid AND i.relnamespace=n.oid
  LEFT JOIN pg_depend d ON c.relkind='S' AND d.classid='pg_class'::regclass
    AND d.objid=c.oid AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a','i')
  LEFT JOIN pg_class seq ON seq.oid=d.refobjid AND seq.relnamespace=n.oid
  WHERE n.nspname='public'
  ORDER BY c.relname LIMIT 257
) q
"""))
    if len(rows) > 256:
        raise ValueError("schema_object_limit")
    tables = set()
    for row in rows:
        if row["kind"] == "r" and row["name"] in expected:
            tables.add(row["name"])
        elif row["kind"] in ("i", "S") and row["owner"] in expected:
            pass
        else:
            raise ValueError("unexpected_objects")
    if tables != set(expected):
        raise ValueError("empty_or_incomplete_schema")
    for row in rows:
        if row["kind"] == "r" and set(row["columns"]) != set(expected[row["name"]].split()):
            raise ValueError("incomplete_table_columns")
    if read("SELECT count(*) FROM public.x_users WHERE username='admin' AND role=2") != "1":
        raise ValueError("missing_admin")
    if read("SELECT EXISTS (SELECT 1 FROM public.x_setting_items)") != "t":
        raise ValueError("empty_settings")
except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.TimeoutExpired) as exc:
    known = {"tls_verification_failed", "database_client_failed", "schema_object_limit",
             "unexpected_objects", "empty_or_incomplete_schema", "incomplete_table_columns",
             "missing_admin", "empty_settings"}
    reason = ("database_client_timeout" if isinstance(exc, subprocess.TimeoutExpired) else
              "database_client_os_error" if isinstance(exc, OSError) else
              str(exc) if isinstance(exc, ValueError) and str(exc) in known else
              "unexpected_preflight_state")
    print("OpenList PostgreSQL read-only preflight failed; initialization refused", file=sys.stderr)
    print("OpenList preflight reason: " + reason, file=sys.stderr)
    sys.exit(1)
print("OpenList PostgreSQL read-only preflight passed")
PREFLIGHT
printf 'OpenList config and PostgreSQL preflight: %ds\n' "$((SECONDS - startup_started))"
unset OPENLIST_DATABASE_URI
export OPENLIST_ADMIN_PASSWORD="$SESSION_SERVICE_PASSWORD"
unset SESSION_SERVICE_PASSWORD

# Pin the OpenList image for service and explicit administrator recovery.
image='openlistteam/openlist@sha256:3d6df7eac92fd35909672fb2acab1db17e8d66bcb13abfdc12ad479de2928b41'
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
# Existing persistent PostgreSQL admin passwords are never changed by a Session.
# Password recovery is explicit; the reset workflow serializes against Sessions.
if [[ "$reset_admin" == true ]]; then
  admin_started=$SECONDS
  # The official CLI bootstraps PostgreSQL; suppress all diagnostics containing Secrets.
  if ! docker run --rm --user "$(id -u):$(id -g)" \
      --mount "$mount" --env OPENLIST_ADMIN_PASSWORD \
      --entrypoint /bin/sh "$image" -c \
      './openlist admin set "$OPENLIST_ADMIN_PASSWORD" >/dev/null 2>&1' \
      >/dev/null 2>&1; then
    echo 'OpenList admin password reset failed' >&2
    exit 1
  fi
  printf 'OpenList one-time admin password reset: %ds\n' "$((SECONDS - admin_started))"
fi
service_started=$SECONDS

if [[ "$task_runtime" == true ]]; then
  export OPENLIST_TASK_TOKEN_FILE="$RUNNER_TEMP/openlist-data/task-token"
fi

docker run --detach --rm --name session-openlist \
  --user "$(id -u):$(id -g)" \
  --publish 127.0.0.1:5244:5244 \
  --mount "$mount" \
  --env OPENLIST_ADMIN_PASSWORD \
  --env "RUN_ARIA2=$cloud_download" \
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
from pathlib import Path
import time
import urllib.error
import urllib.request

password = os.environ["OPENLIST_ADMIN_PASSWORD"]
token_file = os.environ.get("OPENLIST_TASK_TOKEN_FILE")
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
        token = (result.get("data") or {}).get("token")
        if result.get("code") == 200 and isinstance(token, str) and token:
            if token_file:
                expected = Path(os.environ["RUNNER_TEMP"]).resolve() / "openlist-data" / "task-token"
                target = Path(token_file)
                if target != expected or target.exists() or target.is_symlink():
                    raise SystemExit("OpenList task token destination invalid")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(target, flags, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(token)
                    handle.flush()
                    os.fsync(handle.fileno())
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
