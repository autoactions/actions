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
reject empty_or_incomplete_schema --reset-admin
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
for stage in 'OpenList config and PostgreSQL preflight' 'OpenList pinned image acquisition' 'OpenList container launch' 'OpenList local HTTP readiness' 'OpenList admin login verification'; do
  grep -Eq "^$stage: [0-9]+s$" "$tmp/startup.log"
done
users="$(db 'SELECT count(*) FROM public.x_users')"
settings="$(db 'SELECT count(*) FROM public.x_setting_items')"
test "$users" -ge 2; test "$settings" -gt 0
check_migrated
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
command docker rm -f session-openlist >/dev/null
rm -f "$cfg/config.json"
export SESSION_SERVICE_PASSWORD='ci-openlist-recovered-password'
bash .github/scripts/start-openlist.sh --reset-admin
test "$(db 'SELECT count(*) FROM public.x_users')" = "$users"
test "$(count_tables)" = 8
check_migrated
command docker rm -f session-openlist >/dev/null
rm -f "$RUNNER_TEMP/openlist-data/config.json"
bash .github/scripts/start-openlist.sh --task-runtime >"$tmp/task-startup.log" 2>&1 || { cat "$tmp/task-startup.log"; exit 1; }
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
runtime_env="$(command docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' session-openlist)"
for setting in TASKS_DOWNLOAD_MAX_RETRY=0 TASKS_DOWNLOAD_TASK_PERSISTANT=false \
              TASKS_COPY_MAX_RETRY=0 TASKS_COPY_TASK_PERSISTANT=false \
              TASKS_ALLOW_RETRY_CANCELED=false; do
  [[ "$runtime_env" == *"$setting"* ]]
done
for stage in 'OpenList config and PostgreSQL preflight' 'OpenList pinned image acquisition' \
             'OpenList container launch' 'OpenList local HTTP readiness' 'OpenList admin login verification'; do
  grep -Eq "^$stage: [0-9]+s$" "$tmp/task-startup.log"
done
command docker rm -f session-openlist >/dev/null
rm -rf "$RUNNER_TEMP/openlist-data"
test "$(db 'SELECT count(*) FROM public.x_users')" = "$users"
test "$(count_tables)" = 8
check_migrated
echo 'Disposable PostgreSQL startup, persistent restart, TLS and explicit recovery passed'
