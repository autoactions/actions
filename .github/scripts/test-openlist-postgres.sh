#!/usr/bin/env bash
# Disposable PostgreSQL TLS and migrated-state fixture; no production credentials.
set -euo pipefail
tmp="$RUNNER_TEMP/openlist-postgres-ci"
mkdir -m 700 -p "$tmp/certs" "$RUNNER_TEMP/openlist-data"
export SESSION_SERVICE_PASSWORD='ci-openlist-isolated-password'
db_password='ci-openlist-isolated-db'
gateway="$(command docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')"
[[ "$gateway" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
image='openlistteam/openlist@sha256:c555c6e1c8af2aead38ed12ec761ac077fdf046d19cf033414be8e056aec6b64'
fixture=sa-openlist-postgres-ci
cleanup() {
  command docker rm -fv session-openlist "$fixture" >/dev/null 2>&1 || true
  rm -rf "$RUNNER_TEMP/openlist-data" "$tmp"
}
trap cleanup EXIT
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
  -keyout "$tmp/ca-key.pem" -out "$tmp/certs/ca.pem" -subj '/CN=OpenList disposable CI root' >/dev/null 2>&1
openssl req -new -newkey rsa:2048 -nodes \
  -keyout "$tmp/certs/server.key" -out "$tmp/server.csr" -subj '/CN=OpenList disposable CI server' >/dev/null 2>&1
printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\n' "$gateway" > "$tmp/san.ext"
openssl x509 -req -in "$tmp/server.csr" -days 1 -CA "$tmp/certs/ca.pem" \
  -CAkey "$tmp/ca-key.pem" -CAcreateserial -extfile "$tmp/san.ext" -out "$tmp/certs/server.pem" >/dev/null 2>&1
chmod 755 "$tmp/certs"
chmod 644 "$tmp/certs/"*
command docker run -d --rm --name "$fixture" --publish "$gateway:5437:5432" --publish "127.0.0.1:5437:5432" \
  --mount "type=bind,source=$tmp/certs,target=/certs,readonly" \
  -e POSTGRES_DB=openlist -e POSTGRES_USER=openlist -e "POSTGRES_PASSWORD=$db_password" \
  postgres:17-alpine sh -c 'mkdir -p /tmp/test-tls; cp /certs/server.key /certs/server.pem /tmp/test-tls/; chown -R postgres:postgres /tmp/test-tls; chmod 600 /tmp/test-tls/server.key; exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/test-tls/server.pem -c ssl_key_file=/tmp/test-tls/server.key' >/dev/null
export SSL_CERT_FILE="$tmp/certs/ca.pem"
export OPENLIST_DATABASE_URI="postgresql://openlist:$db_password@$gateway:5437/openlist?sslmode=require&channel_binding=require"
# The production script uses system trust only. Inject the disposable CI CA
# into the pinned image's system trust via the test harness, not a runtime option.
docker() {
  if [[ "${1:-}" == run ]]; then
    shift
    command docker run --mount "type=bind,source=$SSL_CERT_FILE,target=/ci-root.pem,readonly" \
      --env SSL_CERT_FILE=/ci-root.pem "$@"
  else
    command docker "$@"
  fi
}
export -f docker
db() { command docker exec "$fixture" psql -X -qAt -v ON_ERROR_STOP=1 -U openlist -d openlist -c "$1"; }
ready=false
for _ in $(seq 1 40); do
  if PGPASSWORD="$db_password" PGHOST="$gateway" PGPORT=5437 PGUSER=openlist PGDATABASE=openlist \
    PGSSLMODE=verify-full PGSSLROOTCERT=system PGCHANNELBINDING=require PGCONNECT_TIMEOUT=2 \
    psql -X -w -qAt -c 'SELECT 1' >/dev/null 2>&1; then ready=true; break; fi
  sleep 1
done
test "$ready" = true
reject() {
  local reason="$1"; shift
  if bash .github/scripts/start-openlist.sh "$@" >"$tmp/rejected.log" 2>&1; then
    echo "Unexpected startup success: $reason" >&2; exit 1
  fi
  grep -F "OpenList preflight reason: $reason" "$tmp/rejected.log"
  if command docker ps -a --format '{{.Names}}' | grep -Fxq session-openlist; then
    echo 'Rejected preflight started a container' >&2; exit 1
  fi
  rm -f "$RUNNER_TEMP/openlist-data/config.json"
}
count_tables() { db "SELECT count(*) FROM pg_tables WHERE schemaname='public'"; }
reject empty_or_incomplete_schema
test "$(count_tables)" = 0
db 'CREATE TABLE public.unrelated_ci_guard (id int)'
reject unexpected_objects
test "$(count_tables)" = 1
db 'DROP TABLE public.unrelated_ci_guard'
db 'CREATE VIEW public.x_users AS SELECT 1 AS id'
reject unexpected_objects
db 'DROP VIEW public.x_users'
db 'CREATE TABLE public.x_users (id int)'
reject empty_or_incomplete_schema
test "$(count_tables)" = 1
db 'DROP TABLE public.x_users'
db 'CREATE SEQUENCE public.unrelated_sequence'
reject unexpected_objects
db 'DROP SEQUENCE public.unrelated_sequence'
# Only a disposable CI fixture can bootstrap a database; the runtime cannot.
python3 .github/scripts/openlist-db-config.py "$RUNNER_TEMP/openlist-data/config.json"
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$RUNNER_TEMP/openlist-data,target=/opt/openlist/data" \
  --env "OPENLIST_ADMIN_PASSWORD=$SESSION_SERVICE_PASSWORD" --entrypoint /bin/sh "$image" \
  -c './openlist admin set "$OPENLIST_ADMIN_PASSWORD"' >"$tmp/bootstrap.log" 2>&1
test "$(count_tables)" = 8
rm -f "$RUNNER_TEMP/openlist-data/config.json"
# A table with a missing column is partial even if all eight names exist.
db 'ALTER TABLE public.x_meta DROP COLUMN header'
reject incomplete_table_columns
test "$(db "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='x_meta' AND column_name='header'")" = 0
db 'ALTER TABLE public.x_meta ADD COLUMN header text'
db 'ALTER TABLE public.x_meta ALTER COLUMN header TYPE bigint USING NULL::bigint'
reject incomplete_table_columns
test "$(db "SELECT data_type FROM information_schema.columns WHERE table_schema='public' AND table_name='x_meta' AND column_name='header'")" = bigint
db 'ALTER TABLE public.x_meta ALTER COLUMN header TYPE text USING header::text'
db "UPDATE public.x_users SET role=0 WHERE username='admin'"
reject missing_admin
db "UPDATE public.x_users SET role=2 WHERE username='admin'"
db "INSERT INTO public.x_meta (path,readme) VALUES ('/ci-migrated-fixture','persisted synthetic metadata')"
check_migrated() {
  test "$(db "SELECT readme FROM public.x_meta WHERE path='/ci-migrated-fixture'")" = 'persisted synthetic metadata'
}
# Preserve migrated nonempty records and reject an untrusted root before DDL.
db 'CREATE TABLE public.unrelated_ci_guard (id int)'
reject unexpected_objects
db 'DROP TABLE public.unrelated_ci_guard'
saved_ca="$SSL_CERT_FILE"
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
reject tls_verification_failed
export SSL_CERT_FILE="$saved_ca"
saved_uri="$OPENLIST_DATABASE_URI"
export OPENLIST_DATABASE_URI="postgresql://openlist:$db_password@127.0.0.1:5437/openlist?sslmode=require"
reject tls_verification_failed
export OPENLIST_DATABASE_URI="$saved_uri"
bash .github/scripts/start-openlist.sh >"$tmp/startup.log" 2>&1 || { cat "$tmp/startup.log"; exit 1; }
cat "$tmp/startup.log"
# The pinned native container must observe the exact unique public-read
# probe; no live tunnel or real account credential is needed in CI.
PYTHONPATH=.github/scripts python3 - <<'PROBE'
import http.client
from unittest.mock import patch
from session_tunnel import openlist_instance_ready
with patch("http.client.HTTPSConnection", side_effect=lambda *a, **kw:
           http.client.HTTPConnection("127.0.0.1",5244,timeout=4)):
    assert openlist_instance_ready("https://openlist.sessions.example.invalid")
print("OpenList current native instance proof passed")
PROBE
for stage in 'OpenList config and PostgreSQL preflight' 'OpenList pinned image acquisition' 'OpenList container launch' 'OpenList local HTTP readiness' 'OpenList admin login verification'; do
  grep -Eq "^$stage: [0-9]+s$" "$tmp/startup.log"
done
users="$(db 'SELECT count(*) FROM public.x_users')"
settings="$(db 'SELECT count(*) FROM public.x_setting_items')"
test "$users" -ge 2; test "$settings" -gt 0
check_migrated
python3 - "$RUNNER_TEMP/openlist-data/config.json" <<'PYCONFIG'
import json,sys
from pathlib import Path
tasks=json.loads(Path(sys.argv[1]).read_text())["tasks"]
assert tasks["download"]["max_retry"] == 1
assert tasks["copy"]["max_retry"] == 2
PYCONFIG
command docker rm -f session-openlist >/dev/null
# Real runtime TLS negative cases, without the production preflight or secrets.
cfg="$RUNNER_TEMP/openlist-data"
if command docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$cfg,target=/opt/openlist/data" --entrypoint /bin/sh "$image" \
  -c './openlist admin' >"$tmp/bad-ca.log" 2>&1; then
  echo 'OpenList trusted an unknown CA' >&2; exit 1
fi
python3 - "$cfg/config.json" "$gateway" <<'PY'
import json,sys
from pathlib import Path
p=Path(sys.argv[1]);c=json.loads(p.read_text());c["database"]["dsn"]=c["database"]["dsn"].replace("@"+sys.argv[2]+":","@wrong-host.invalid:");p.write_text(json.dumps(c))
PY
if docker run --rm --user "$(id -u):$(id -g)" --add-host "wrong-host.invalid:$gateway" \
  --mount "type=bind,source=$cfg,target=/opt/openlist/data" --entrypoint /bin/sh "$image" \
  -c './openlist admin' >"$tmp/bad-host.log" 2>&1; then
  echo 'OpenList trusted a wrong hostname' >&2; exit 1
fi
rm -f "$cfg/config.json"
bash .github/scripts/start-openlist.sh
test "$(count_tables)" = 8
test "$(db 'SELECT count(*) FROM public.x_users')" = "$users"
test "$(db 'SELECT count(*) FROM public.x_setting_items')" = "$settings"
check_migrated
runtime_image="$(command docker inspect --format '{{.Config.Image}}' session-openlist)"
command docker rm -f session-openlist >/dev/null
rm -f "$cfg/config.json"
# Native CLI recovery is deliberately outside normal startup. Use the actual
# current runtime image, not the older image that bootstrapped the fixture.
export SESSION_SERVICE_PASSWORD='ci-openlist-recovered-password'
python3 .github/scripts/openlist-db-config.py "$cfg/config.json"
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$cfg,target=/opt/openlist/data" \
  --env "OPENLIST_ADMIN_PASSWORD=$SESSION_SERVICE_PASSWORD" --entrypoint /bin/sh "$runtime_image" \
  -c './openlist admin set "$OPENLIST_ADMIN_PASSWORD"' >"$tmp/recovery.log" 2>&1
rm -f "$cfg/config.json"
bash .github/scripts/start-openlist.sh
test "$(db 'SELECT count(*) FROM public.x_users')" = "$users"
test "$(count_tables)" = 8
check_migrated
command docker rm -f session-openlist >/dev/null
rm -f "$RUNNER_TEMP/openlist-data/config.json"
CLOUD_TOOL=PikPak bash .github/scripts/start-openlist.sh --cloud-download >"$tmp/task-startup.log" 2>&1 || { cat "$tmp/task-startup.log"; exit 1; }
cat "$tmp/task-startup.log"
test "$(stat -c '%a' "$RUNNER_TEMP/openlist-data/task-token")" = 600
python3 - "$RUNNER_TEMP/openlist-data/task-token" <<'PY'
import os,stat,sys
from pathlib import Path
p=Path(sys.argv[1]);st=p.stat()
assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode)==0o600
assert st.st_uid==os.getuid() and 1<=st.st_size<=4096
assert p.read_text(encoding='utf-8')
PY
# OpenList rewrites config.json from its loaded configuration before starting
# its managers (force=true). Defaults populated by the native runtime prove
# this is readback after parsing, not merely our input fixture.
python3 - "$RUNNER_TEMP/openlist-data/config.json" <<'PYCONFIG'
import json,sys
from pathlib import Path
cfg=json.loads(Path(sys.argv[1]).read_text())
assert cfg["force"] is True
tasks=cfg["tasks"]
for kind in ("download","copy","transfer"):
    assert tasks[kind]["workers"] == 5
    assert tasks[kind]["max_retry"] == 0
    assert tasks[kind]["task_persistant"] is False
assert tasks["allow_retry_canceled"] is False
assert tasks["transfer"]["workers"] == 5
print("OpenList loaded task-specific retry and persistence config: verified")
PYCONFIG
for stage in 'OpenList config and PostgreSQL preflight' 'OpenList pinned image acquisition' \
             'OpenList container launch' 'OpenList local HTTP readiness' 'OpenList admin login verification'; do
  grep -Eq "^$stage: [0-9]+s$" "$tmp/task-startup.log"
done
# Exercise the real pinned API against disposable Local mounts, without
# cloud accounts or consuming any offline-download quota.
mkdir -p "$RUNNER_TEMP/openlist-data/ci-source" "$RUNNER_TEMP/openlist-data/ci-target"
printf 'synthetic transfer content\n' > "$RUNNER_TEMP/openlist-data/ci-source/fixture.txt"
python3 - "$RUNNER_TEMP/openlist-data/task-token" <<'PYNATIVE'
import importlib.util,json,sys,time
from pathlib import Path
spec=importlib.util.spec_from_file_location("transfer", ".github/scripts/openlist_api.py")
transfer=importlib.util.module_from_spec(spec)
spec.loader.exec_module(transfer)
api=transfer.OpenListAPI(Path(sys.argv[1]).read_text())
for name in ("source","target"):
    api.call("/api/admin/storage/create",method="POST",payload={
        "mount_path":"/ci-"+name,"driver":"Local","web_proxy":True,
        "addition":json.dumps({"root_folder_path":"/opt/openlist/data/ci-"+name,
                               "thumbnail":False,"show_hidden":True,"mkdir_perm":"777"}),
    })
assert api.list_dir("/ci-target") == []
assert api.find_name("/ci-target","fixture.txt") is None
source=api.get_file("/ci-source/fixture.txt")
result=api.call("/api/fs/copy",method="POST",payload={
    "src_dir":"/ci-source","dst_dir":"/ci-target","names":["fixture.txt"],
    "overwrite":False,"skip_existing":False,"merge":False,
})
task_id=result["tasks"][0]["id"]
deadline=time.monotonic()+60
transfer.POLL_INTERVAL=1
assert transfer.wait_task(api,"copy",task_id,deadline)["state"] == 2
target=api.get_file("/ci-target/fixture.txt")
evidence=transfer.integrity(api,"/ci-source/fixture.txt","/ci-target/fixture.txt",source,target,deadline)
api.call("/api/fs/remove",method="POST",payload={"dir":"/ci-source","names":["fixture.txt"]})
assert api.find_name("/ci-source","fixture.txt") is None
assert api.find_name("/ci-target","fixture.txt") is not None
transfer.verify_target_after_source_removal(api.get_file("/ci-target/fixture.txt"),target,evidence,deadline)
print("Native numeric Copy state, empty listing, content verification and source removal: verified")
PYNATIVE
# A persisted historical record must remain unchanged, not be restored or
# rewritten by the new Task managers.
for kind in download transfer copy; do
  db "DELETE FROM public.x_task_items WHERE key='$kind'"
  db "INSERT INTO public.x_task_items (key,persist_data) VALUES ('$kind','[{\"id\":\"historical-fixture-$kind\"}]')"
done
historical_tasks="$(db "SELECT key||':'||persist_data FROM public.x_task_items WHERE key IN ('download','transfer','copy') ORDER BY key")"
# Restart with the integrated aria2 daemon, preserving the same disposable DB.
command docker rm -f session-openlist >/dev/null
rm -f "$RUNNER_TEMP/openlist-data/config.json" "$RUNNER_TEMP/openlist-data/task-token"
bash .github/scripts/start-openlist.sh --cloud-download
mkdir -p "$tmp/http-fixture"
printf 'cloud download fixture one\n' > "$tmp/http-fixture/one.txt"
printf 'cloud download fixture two\n' > "$tmp/http-fixture/two.txt"
python3 -m http.server 18097 --bind "$gateway" --directory "$tmp/http-fixture" >"$tmp/http.log" 2>&1 &
fixture_pid=$!
trap 'kill "$fixture_pid" 2>/dev/null || true; cleanup' EXIT
for _ in $(seq 1 20); do
  if curl -fsS "http://$gateway:18097/one.txt" >/dev/null; then break; fi
  sleep 1
done
export ATTEMPT_ID=12345678-1234-4234-8234-123456789abc CLOUD_PATH=/ci-target CLOUD_TOOL=aria2
export CLOUD_URLS="[\"http://$gateway:18097/one.txt\",\"http://$gateway:18097/two.txt\"]"
# Bound test runtime; production uses its ordinary Task deadline.
python3 - "$tmp/cloud-event.json" <<'PYEVENT'
import json,os,sys
from pathlib import Path
Path(sys.argv[1]).write_text(json.dumps({"inputs": {
    "attempt_id":os.environ["ATTEMPT_ID"], "urls":os.environ["CLOUD_URLS"],
    "path":os.environ["CLOUD_PATH"], "tool":os.environ["CLOUD_TOOL"]}}))
PYEVENT
GITHUB_EVENT_PATH="$tmp/cloud-event.json" timeout 150 python3 .github/scripts/cloud_download.py
cmp "$tmp/http-fixture/one.txt" "$RUNNER_TEMP/openlist-data/ci-target/one.txt"
cmp "$tmp/http-fixture/two.txt" "$RUNNER_TEMP/openlist-data/ci-target/two.txt"
test ! -e "$RUNNER_TEMP/openlist-data/ci-target/_cloud-download-$ATTEMPT_ID"
echo 'Cloud Download real native batch HTTP and independent readback: verified'
CI_HTTP_GATEWAY="$gateway" python3 tests/smoke_cloud_download_magnet.py
test "$(db "SELECT key||':'||persist_data FROM public.x_task_items WHERE key IN ('download','transfer','copy') ORDER BY key")" = "$historical_tasks"
echo 'Historical task records retained without replay: verified'
bash .github/scripts/stop-openlist.sh
test ! -e "$RUNNER_TEMP/openlist-data"
if command docker ps -a --format '{{.Names}}' | grep -Fxq session-openlist; then
  echo 'Shared cleanup left the service running' >&2; exit 1
fi
test "$(db 'SELECT count(*) FROM public.x_users')" = "$users"
test "$(count_tables)" = 8
check_migrated
echo 'Disposable PostgreSQL startup, persistent restart, TLS and explicit recovery passed'
