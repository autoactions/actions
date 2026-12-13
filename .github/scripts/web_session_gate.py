"""Loopback-only web Session authentication. Nginx owns HTTP/WS transport."""
import base64
import hashlib
import hmac
import http.client
import http.server
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BROKER = "https://rca.lirtual.dpdns.org/web-session"
ORIGIN = re.compile(r"https://(?:chrome|code-server|ubuntu)\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
ATTEMPT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
RANDOM = re.compile(r"[A-Za-z0-9_-]{43}")
STATE_COOKIE = "__Host-session-state"
ACCESS_COOKIE = "__Host-session-access"
MAX_PENDING = 16
AUTH_PORT, GATE_PORT = 8082, 8081
BACKENDS = {"code-server": 8080, "chrome": 3000}


def random_value():
    return secrets.token_urlsafe(32)


def digest(value):
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode("ascii")).digest()).decode().rstrip("=")


def valid_random(value):
    return isinstance(value, str) and RANDOM.fullmatch(value) is not None


def cookie_value(name, value, seconds):
    return f"{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={max(0, int(seconds))}"


def read_cookies(raw):
    """Preserve non-gate cookies; reject ambiguous duplicated gate cookies."""
    if len(raw) > 8192 or "\r" in raw or "\n" in raw:
        raise ValueError("invalid cookies")
    auth, upstream = {}, []
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        key, sep, value = part.partition("=")
        if not sep:
            raise ValueError("invalid cookie")
        if key in (STATE_COOKIE, ACCESS_COOKIE):
            if key in auth or not valid_random(value):
                raise ValueError("invalid gate cookie")
            auth[key] = value
        else:
            upstream.append(part)
    return auth, "; ".join(upstream)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def redeem_online(payload):
    # Explicit verified HTTPS to fixed authority. Never inherit Job credentials,
    # proxies, browser Clerk tokens, or follow redirects.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    req = urllib.request.Request(BROKER + "/redeem", method="POST",
                                 data=json.dumps(payload).encode("ascii"),
                                 headers={"Content-Type": "application/json"})
    with opener.open(req, timeout=15) as response:
        raw = response.read(4097)
        if response.status != 200 or len(raw) > 4096:
            raise ValueError("invalid authority response")
        return json.loads(raw)


class Gate:
    def __init__(self, attempt, run_id, run_attempt, deadline, origin, exchange=redeem_online):
        if not ATTEMPT.fullmatch(attempt) or run_id <= 0 or run_attempt <= 0:
            raise ValueError("invalid Session identity")
        self.attempt, self.run_id, self.run_attempt = attempt, run_id, run_attempt
        self.deadline, self.origin, self.exchange = deadline, origin, exchange
        self.pending, self.sessions = {}, {}
        self.lock = threading.Lock()
        self.last_redeem_result = "not_attempted"  # Non-sensitive cleanup receipt only.

    def prune(self):
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[2] > now}
        self.sessions = {k: v for k, v in self.sessions.items() if v > now}

    def target(self, host):
        origin = self.origin()
        return origin if origin and ORIGIN.fullmatch(origin) and host == origin[8:] and time.time() < self.deadline else None

    def login(self, origin, browser=None):
        with self.lock:
            self.prune()
            now = time.time()
            existing = next(((state, record) for state, record in self.pending.items()
                             if browser and hmac.compare_digest(record[1], digest(browser))), None)
            if existing:
                state, (verifier, _, expires) = existing
            else:
                expires = min(self.deadline, now + 300)
                if len(self.pending) >= MAX_PENDING or expires <= now:
                    return None
                state, verifier, browser = random_value(), random_value(), random_value()
                self.pending[state] = (verifier, digest(browser), expires)
        query = urllib.parse.urlencode({"attempt_id": self.attempt, "session_url": origin,
                                        "state": state, "challenge": digest(verifier)})
        return BROKER + "#" + query, cookie_value(STATE_COOKIE, browser, expires - time.time())

    def login_retry_after(self):
        with self.lock:
            self.prune()
            now = time.time()
            return max(1, math.ceil(min((r[2] for r in self.pending.values()), default=now) - now))

    def redeem(self, origin, cookies, data):
        if (not isinstance(data, dict) or set(data) != {"code", "state"} or
                not all(valid_random(x) for x in data.values())):
            self.last_redeem_result = "invalid_request"
            return None
        state = data["state"]
        with self.lock:
            self.prune()
            record = self.pending.get(state)
            browser = cookies.get(STATE_COOKIE, "")
            if not record:
                self.last_redeem_result = "unknown_or_expired_state"
                return None
            if not hmac.compare_digest(record[1], digest(browser)):
                self.last_redeem_result = "preauth_cookie_mismatch"
                return None
            del self.pending[state]  # Unknown/lost exchange must not be replayed.
        try:
            result = self.exchange({"attempt_id": self.attempt, "session_url": origin,
                                    "state": state, "code": data["code"], "verifier": record[0]})
        except urllib.error.HTTPError as error:
            code = error.code
            self.last_redeem_result = f"broker_http_{code}" if 400 <= code <= 599 else "broker_unavailable"
            raise
        except Exception:
            self.last_redeem_result = "broker_unavailable"
            raise
        if (not isinstance(result, dict) or result.get("allowed") is not True or
                result.get("attempt_id") != self.attempt or result.get("session_url") != origin or
                result.get("github_run_id") != self.run_id or result.get("github_run_attempt") != self.run_attempt or
                type(result.get("expires_at")) is not int):
            self.last_redeem_result = "broker_denied_or_mismatched"
            return None
        deadline = min(self.deadline, result["expires_at"] / 1000)
        if deadline <= time.time():
            self.last_redeem_result = "deadline_expired"
            return None
        token = random_value()
        with self.lock:
            self.prune()
            if len(self.sessions) >= MAX_PENDING:
                self.last_redeem_result = "capacity"
                return None
            self.deadline = min(self.deadline, deadline)
            self.sessions[digest(token)] = deadline
            self.last_redeem_result = "success"
        return cookie_value(ACCESS_COOKIE, token, deadline - time.time())

    def allowed(self, cookies):
        token = cookies.get(ACCESS_COOKIE)
        with self.lock:
            self.prune()
            return bool(token and digest(token) in self.sessions and time.time() < self.deadline)

CALLBACK = """<!doctype html><meta charset=utf-8><title>Open session</title>
<p id="status">Opening session…</p><script nonce="{nonce}">
const q=new URLSearchParams(location.hash.slice(1));history.replaceState(null,"","/_session/callback");
const status=document.getElementById("status");
if(!/^[A-Za-z0-9_-]{{43}}$/.test(q.get("code")||"")||!/^[A-Za-z0-9_-]{{43}}$/.test(q.get("state")||"")){{
 status.textContent="Invalid authorization. Open the original session link again.";
}}else fetch("/_session/redeem",{{method:"POST",redirect:"manual",headers:{{"Content-Type":"application/json"}},body:JSON.stringify({{code:q.get("code"),state:q.get("state")}})}}).then(r=>{{
 if(r.status===204)location.replace("/");else status.textContent="Authorization denied (HTTP "+r.status+"). Open the original session link again.";
}}).catch(()=>status.textContent="Authorization unavailable. Open the original session link again.");
</script>"""


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def log_message(self, *_):
        pass

    def reply(self, status, body=b"", headers=()):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def context(self):
        gate = self.server.gate
        origin = gate.target(self.headers.get("Host", ""))
        if not origin:
            return None
        cookies, upstream = read_cookies(self.headers.get("Cookie", ""))
        return gate, origin, cookies, upstream

    def do_GET(self):
        try:
            ctx = self.context()
            if not ctx:
                return self.reply(403)
            gate, origin, cookies, upstream = ctx
            if self.path == "/_session/auth":
                if not gate.allowed(cookies):
                    return self.reply(401)
                return self.reply(204, headers=(("X-Session-Upstream-Cookie", upstream),))
            if self.path == "/_session/login":
                if gate.allowed(cookies):
                    return self.reply(302, headers=(("Location", "/"),))
                result = gate.login(origin, cookies.get(STATE_COOKIE))
                if not result:
                    return self.reply(429, b"Login capacity reached. Retry after the indicated wait.",
                                      (("Retry-After", str(gate.login_retry_after())),
                                       ("Content-Type", "text/plain; charset=utf-8")))
                url, cookie = result
                return self.reply(302, headers=(("Location", url), ("Set-Cookie", cookie)))
            if self.path == "/_session/callback":
                nonce = random_value()
                policy = f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
                return self.reply(200, CALLBACK.format(nonce=nonce).encode("utf-8"),
                                  (("Content-Type", "text/html; charset=utf-8"), ("Content-Security-Policy", policy)))
            return self.reply(404)
        except (ValueError, UnicodeError):
            return self.reply(403)

    def do_POST(self):
        try:
            ctx = self.context()
            if not ctx:
                return self.reply(403)
            gate, origin, cookies, _ = ctx
            if (self.path != "/_session/redeem" or self.headers.get("Origin") != origin or
                    self.headers.get("Content-Type", "").split(";")[0] != "application/json"):
                return self.reply(403)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                return self.reply(400)
            data = json.loads(self.rfile.read(length))
            cookie = gate.redeem(origin, cookies, data)
            if not cookie:
                return self.reply(403)
            return self.reply(204, headers=(("Set-Cookie", cookie), ("Set-Cookie", cookie_value(STATE_COOKIE, "", 0))))
        except (ValueError, UnicodeError):
            return self.reply(403)
        except urllib.error.HTTPError as error:
            # The fixed RCA authority's 4xx is a denial, not a local outage.
            # Neither the upstream error body nor any credential reaches the browser.
            return self.reply(403 if 400 <= error.code < 500 else 503)
        except Exception:
            return self.reply(503)


def proxy_config(gate_port=GATE_PORT, auth_port=AUTH_PORT, backend_port=8080, instance=""):
    if instance and not re.fullmatch(r"[a-f0-9]{32}", instance):
        raise ValueError("invalid instance marker")
    # Variables are Nginx runtime values, not caller-provided configuration.
    # Gate and upstream listen only on loopback.
    return f"""worker_processes 1;
pid nginx.pid;
error_log /dev/null crit;
events {{ worker_connections 256; }}
http {{
 access_log off;
 client_body_temp_path body;
 proxy_temp_path proxy;
 fastcgi_temp_path fastcgi;
 uwsgi_temp_path uwsgi;
 scgi_temp_path scgi;
 map $request_method $unsafe {{ default 1; GET 0; HEAD 0; }}
 map $http_upgrade $upgraded {{ default 1; '' 0; }}
 map $http_origin $origin_present {{ default 1; '' 0; }}
 map "$unsafe$upgraded$origin_present" $needs_origin {{ default 1; "000" 0; }}
 map $http_upgrade $connection_upgrade {{ default upgrade; '' close; }}
 server {{
  listen 127.0.0.1:{gate_port};
  absolute_redirect off;
  set $expected_origin "https://$http_host";
  set $wrong_origin 0;
  if ($http_origin != $expected_origin) {{ set $wrong_origin 1; }}
  set $origin_check "$needs_origin$wrong_origin";
  if ($origin_check = "11") {{ return 403; }}
  location = /_session/auth {{
   internal;
   proxy_pass http://127.0.0.1:{auth_port};
   proxy_pass_request_body off;
   proxy_set_header Content-Length "";
   proxy_set_header Host $http_host;
   proxy_set_header Cookie $http_cookie;
  }}
  location = /_session/login {{
   limit_except GET {{ deny all; }}
   proxy_pass http://127.0.0.1:{auth_port};
   proxy_set_header Host $http_host;
  }}
  location = /_session/callback {{
   limit_except GET {{ deny all; }}
   proxy_pass http://127.0.0.1:{auth_port};
   proxy_set_header Host $http_host;
  }}
  location = /_session/redeem {{
   limit_except POST {{ deny all; }}
   client_max_body_size 4k;
   proxy_pass http://127.0.0.1:{auth_port};
   proxy_set_header Host $http_host;
   proxy_read_timeout 20s;
  }}
  location / {{
   auth_request /_session/auth;
   auth_request_set $service_cookie $upstream_http_x_session_upstream_cookie;
   error_page 401 = @unauthorized;
   proxy_pass http://127.0.0.1:{backend_port};
   proxy_http_version 1.1;
   proxy_set_header Host $http_host;
   proxy_set_header Cookie $service_cookie;
   proxy_set_header Authorization "";
   proxy_set_header Upgrade $http_upgrade;
   proxy_set_header Connection $connection_upgrade;
   proxy_set_header Forwarded "";
   proxy_set_header X-Forwarded-Host $http_host;
   proxy_set_header X-Forwarded-Proto https;
   proxy_set_header X-Forwarded-Port 443;
   proxy_set_header X-Forwarded-For $remote_addr;
   proxy_set_header X-Real-IP $remote_addr;
   proxy_read_timeout 3600s;
  }}
  location @unauthorized {{
   add_header Cache-Control no-store always;
   add_header X-Session-Instance "{instance}" always;
   if ($upgraded = 1) {{ return 401; }}
   if ($unsafe = 1) {{ return 401; }}
   return 302 /_session/login;
  }}
 }}
}}
"""


def gate_root():
    return Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / "web-session-gate"


def stored_origin(root):
    try:
        origin = (root / "origin").read_text(encoding="ascii").strip()
        from session_tunnel import valid_origin
        return origin if valid_origin(origin,(root / "service").read_text(encoding="ascii").strip()) else None
    except (OSError, UnicodeError):
        return None


def publish_origin(root, origin):
    from session_tunnel import valid_origin
    if not valid_origin(origin,(root / "service").read_text(encoding="ascii").strip()):
        raise ValueError("invalid tunnel locator")
    path = root / "origin"
    try:
        with path.open("x", encoding="ascii") as output:
            output.write(origin + "\n")
    except FileExistsError:
        if stored_origin(root) != origin:
            raise ValueError("gate origin changed") from None


def probe_local(port, host):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/", headers={"Host": host})
        response = connection.getresponse()
        return response.status, response.getheader("Location")
    finally:
        connection.close()


def private_port(root, name):
    raw = (root / name).read_text(encoding="ascii").strip()
    if not raw.isdecimal() or not 1 <= int(raw) <= 65535:
        raise ValueError("invalid private port")
    return int(raw)


def gate_port(root):
    return private_port(root, "port") if (root / "service").read_text(encoding="ascii").strip() == "ubuntu-browser" else GATE_PORT


def backend_port(root):
    service = (root / "service").read_text(encoding="ascii").strip()
    if service == "ubuntu-browser":
        return private_port(root, "backend-port")
    if service not in BACKENDS:
        raise ValueError("unknown gate service")
    return BACKENDS[service]

def check_local(root):
    origin = stored_origin(root)
    if not origin or not (root / "ready").is_file() or probe_local(gate_port(root), origin[8:]) != (302, "/_session/login"):
        raise ValueError("gate not ready")
    port = backend_port(root)
    if probe_local(port, f"127.0.0.1:{port}")[0] != 200:
        raise ValueError("upstream not ready")
    return origin


def probe_public(origin, instance):
    if not ORIGIN.fullmatch(origin):
        raise ValueError("invalid origin")
    connection = http.client.HTTPSConnection(origin[8:], timeout=3, context=ssl.create_default_context())
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        return (response.status, response.getheader("Location"),
                response.getheader("X-Session-Instance")) == (302, "/_session/login", instance)
    finally:
        connection.close()


def check_public(root):
    origin = check_local(root)
    instance = (root / "instance").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-f0-9]{32}", instance) or not probe_public(origin, instance):
        raise ValueError("public gate instance unconfirmed")
    return origin


def check(root):
    from session_tunnel import tunnel_pid
    origin = check_local(root)
    locator = (root.parent / "session-tunnel-url").read_text(encoding="ascii").strip()
    if origin != locator or tunnel_pid() is None:
        raise ValueError("tunnel not ready")
    if check_public(root) != origin:
        raise ValueError("public gate not ready")
    # Recheck both local dependencies after the network probe.
    if check_local(root) != origin or tunnel_pid() is None:
        raise ValueError("session changed before Ready")


def serve(root, attempt, run_id, run_attempt, deadline):
    if not time.time() < deadline <= time.time() + 300 * 60:
        raise ValueError("invalid gate deadline")
    gate = Gate(attempt, run_id, run_attempt, deadline, lambda: stored_origin(root))
    managed = (root / "service").read_text(encoding="ascii").strip() == "ubuntu-browser"
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0 if managed else AUTH_PORT), Handler)
    server.daemon_threads = True
    server.gate = gate
    process = None
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Named Tunnel maps the outer gate to one fixed loopback port. Only
        # Ubuntu backend and private auth listener remain dynamically allocated.
        port = GATE_PORT
        instance = secrets.token_hex(16)
        (root / "instance").write_text(instance, encoding="ascii")
        config = (proxy_config(port, server.server_port, backend_port(root), instance) if managed
                  else proxy_config(backend_port=backend_port(root), instance=instance))
        (root / "nginx.conf").write_text(config, encoding="ascii")
        command = ["/usr/sbin/nginx", "-p", str(root) + "/", "-c", "nginx.conf"]
        subprocess.run(command + ["-t"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        process = subprocess.Popen(command + ["-g", "daemon off;"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            if stop.is_set() or process.poll() is not None:
                raise ValueError("proxy exited before ready")
            try:
                if int((root / "nginx.pid").read_text()) == process.pid and probe_local(port, "localhost")[0] == 403:
                    break
            except (OSError, ValueError, http.client.HTTPException):
                pass
            time.sleep(.1)
        else:
            raise ValueError("proxy readiness failed")
        if managed:
            (root / "port").write_text(str(port), encoding="ascii")
        (root / "ready").touch(mode=0o600)
        while time.time() < gate.deadline and not stop.wait(.25):
            if process.poll() is not None:
                raise ValueError("proxy exited")
    finally:
        # Nginx must close all upgraded sockets before local auth state exits.
        (root / "ready").unlink(missing_ok=True)
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        server.shutdown()
        server.server_close()
        print("Web Session redeem outcome: " + gate.last_redeem_result, flush=True)


def managed_serve(root):
    # RCA owns this child in the same process group as the Tunnel.
    if os.environ.get("SESSION_SERVICE") != "ubuntu-browser":
        raise ValueError("invalid managed gate service")
    attempt = os.environ["ATTEMPT_ID"]
    run_id = int(os.environ["GITHUB_RUN_ID"])
    run_attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    deadline = int(os.environ["SESSION_BROWSER_PARENT_DEADLINE"])
    port = int(os.environ["SESSION_BROWSER_GUI_PORT"])
    if not 1 <= port <= 65535 or not ATTEMPT.fullmatch(attempt) or min(run_id, run_attempt) <= 0:
        raise ValueError("invalid managed gate identity")
    if not time.time() < deadline <= time.time() + 300 * 60:
        raise ValueError("invalid managed gate deadline")
    os.umask(0o077)
    root.mkdir(mode=0o700)
    (root / "service").write_text("ubuntu-browser", encoding="ascii")
    (root / "backend-port").write_text(str(port), encoding="ascii")
    serve(root, attempt, run_id, run_attempt, deadline)


def start(root):
    from session_action import recorded_start, session_duration_minutes
    service = os.environ.get("SESSION_SERVICE", "")
    if service not in BACKENDS:
        raise ValueError("unknown gate service")
    deadline = recorded_start() + session_duration_minutes() * 60
    identity = [os.environ["ATTEMPT_ID"], os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]]
    if not ATTEMPT.fullmatch(identity[0]) or not all(v.isdecimal() and int(v)>0 for v in identity[1:]):
        raise ValueError("invalid gate identity")
    root.mkdir(mode=0o700)
    (root / "service").write_text(service, encoding="ascii")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(root), "LANG": "C.UTF-8"}
    with (root / "service.log").open("wb") as log:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "serve", str(root),
                                  *identity, str(deadline)], env=env, stdout=log, stderr=subprocess.STDOUT,
                                 start_new_session=True)
    (root / "pid").write_text(str(child.pid), encoding="ascii")
    try:
        for _ in range(60):
            if child.poll() is not None:
                break
            if (root / "ready").is_file():
                print("Web Session gate ready; anonymous access denied", flush=True)
                return
            time.sleep(.1)
        raise ValueError("web Session gate failed to start")
    except BaseException:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
        raise


def owned_processes(root, leader):
    """Snapshot the dedicated Session's live supervisor and Nginx processes.

    A PID alone is not ownership. The exact private Nginx prefix or supervisor
    command anchors the process group, and pidfds prevent PID-reuse signals.
    """
    owned = []
    anchored = False
    supervisor = [os.fsencode(Path(__file__).resolve()), b"serve", os.fsencode(root)]
    nginx = os.fsencode(f"nginx: master process /usr/sbin/nginx -p {root}/ -c nginx.conf -g daemon off;")
    nginx_args = [b"/usr/sbin/nginx", b"-p", os.fsencode(str(root) + "/"), b"-c", b"nginx.conf"]
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            pid = int(entry.name)
            fd = None
            try:
                if os.getsid(pid) != leader or os.getpgid(pid) != leader:
                    continue
                fd = os.pidfd_open(pid)
                raw = (entry / "cmdline").read_bytes().rstrip(b"\0 ")
                if not raw:
                    continue  # exited/zombie
                if os.getsid(pid) != leader or os.getpgid(pid) != leader:
                    continue
                argv = raw.split(b"\0")
                worker = pid != leader and raw == b"nginx: worker process"
                if pid == leader and argv[1:4] == supervisor:
                    anchored = True
                elif raw == nginx or argv[:5] == nginx_args:
                    anchored = True
                elif not worker:
                    raise ValueError("gate process group ownership unconfirmed")
                owned.append((fd, worker))
                fd = None
            except (ProcessLookupError, FileNotFoundError):
                continue
            finally:
                if fd is not None:
                    os.close(fd)
        if owned and not anchored:
            raise ValueError("gate process group anchor unavailable")
        return owned
    except BaseException:
        for fd, _ in owned:
            os.close(fd)
        raise


def stop(root):
    marker = root / "pid"
    if not marker.exists():
        return
    pid = int(marker.read_text(encoding="ascii"))
    if pid <= 1:
        raise ValueError("invalid gate process")
    # Close new admission even when cleanup is incomplete. Retain the PID
    # receipt until the exact owned ingress group is confirmed stopped.
    (root / "origin").unlink(missing_ok=True)
    (root / "ready").unlink(missing_ok=True)
    fds = owned_processes(root, pid)
    try:
        for sig, timeout in ((signal.SIGTERM, 9000), (signal.SIGKILL, 3000)):
            poll = select.poll()
            pending = set()
            for fd, worker in fds:
                # Let the master stop its own workers before force-kill;
                # killing a worker first could make a live master respawn it.
                try:
                    if not worker or sig == signal.SIGKILL:
                        signal.pidfd_send_signal(fd, sig)
                except ProcessLookupError:
                    continue
                poll.register(fd, select.POLLIN)
                pending.add(fd)
            deadline = time.monotonic() + timeout / 1000
            while pending:
                left = max(0, math.ceil((deadline - time.monotonic()) * 1000))
                events = poll.poll(left)
                for fd, _ in events:
                    poll.unregister(fd)
                    pending.discard(fd)
                if not pending or time.monotonic() >= deadline:
                    break
            if not pending:
                break
        else:
            raise ValueError("gate termination unconfirmed")
    finally:
        for fd, _ in fds:
            os.close(fd)
    # A newly spawned worker must not escape the initial snapshot.
    remaining = owned_processes(root, pid)
    try:
        if remaining:
            raise ValueError("gate process group still active")
    finally:
        for fd, _ in remaining:
            os.close(fd)
    marker.unlink(missing_ok=True)
    report_redeem_result(root)


def report_redeem_result(root):
    # Only a fixed-form outcome is allowed into GitHub Run logs. Do not
    # propagate user-controlled paths, headers, tokens or raw service logs.
    try:
        with (root / "service.log").open("rb") as output:
            output.seek(0, 2)
            output.seek(max(0, output.tell() - 4096))
            lines = output.read(4096).splitlines()
    except OSError:
        return
    pattern = re.compile(rb"Web Session redeem outcome: (?:not_attempted|invalid_request|unknown_or_expired_state|preauth_cookie_mismatch|broker_http_[45][0-9]{2}|broker_unavailable|broker_denied_or_mismatched|deadline_expired|capacity|success)")
    for line in reversed(lines):
        if pattern.fullmatch(line):
            print(line.decode("ascii"), flush=True)
            break



def main():
    command = sys.argv[1:]
    if len(command) == 6 and command[0] == "serve":
        serve(Path(command[1]), command[2], int(command[3]), int(command[4]), int(command[5]))
        return
    root = gate_root()
    if command == ["start"]:
        start(root)
    elif command == ["managed-serve"]:
        managed_serve(root)
    elif command == ["check-local"]:
        check_local(root)
    elif command == ["check-public"]:
        check_public(root)
    elif command == ["stop"]:
        stop(root)
    elif command == ["check"]:
        check(root)
    elif len(command) == 2 and command[0] == "origin":
        publish_origin(root, command[1])
    else:
        raise ValueError("invalid gate operation")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Do not log raw HTTP errors, credentials, paths or response bodies.
        print("Web Session gate operation failed; access remains closed", file=sys.stderr)
        sys.exit(1)
