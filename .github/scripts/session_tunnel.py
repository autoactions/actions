"""Stop the owned temporary Session tunnel, not the browser."""
import os
import http.client
import json
import re
import secrets
import ssl
import stat
import subprocess
import time
from pathlib import Path
import signal
import select

TUNNEL_TERM_TIMEOUT_MS = 5000
TUNNEL_KILL_TIMEOUT_MS = 3000



def valid_origin(origin, service):
    name = "ubuntu" if service == "ubuntu-browser" else service
    return (name in ("ubuntu", "chrome", "code-server", "openlist") and
            isinstance(origin, str) and len(origin) <= 180 and
            re.fullmatch(r"https://" + re.escape(name) +
                         r"\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", origin) is not None
            and not origin.endswith(".trycloudflare.com"))


def credential_origin(directory, service):
    """Use only the exact origin returned by the signed Workflow request."""
    directory = Path(directory)
    st = directory.lstat()
    if not (stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and stat.S_IMODE(st.st_mode) == 0o700):
        raise ValueError("invalid credential directory")
    for name, limit in (("origin", 181), ("token", 8193)):
        p = directory / name
        st = p.lstat()
        if not (stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                and st.st_nlink == 1 and stat.S_IMODE(st.st_mode) == 0o600
                and 1 <= st.st_size <= limit):
            raise ValueError("invalid credential file")
    origin = (directory / "origin").read_text(encoding="ascii").strip()
    if not valid_origin(origin, service):
        raise ValueError("invalid credential origin")
    return origin


def openlist_instance_ready(origin, timeout=4):
    """A unique public read must reach the *current* native container.
    The pinned OpenList writes request paths to its existing stdout/stderr
    access log, including the query string. Do not send login credentials.
    """
    if not valid_origin(origin, "openlist"):
        return False
    path = "/api/public/settings?session_probe=" + secrets.token_hex(16)
    connection = http.client.HTTPSConnection(origin[8:], timeout=timeout,
                                             context=ssl.create_default_context())
    try:
        connection.request("GET", path, headers={"Cache-Control": "no-cache"})
        response = connection.getresponse()
        raw = response.read(262145)
        if response.status != 200 or len(raw) > 262144:
            return False
        data = json.loads(raw)
        if not (isinstance(data, dict) and data.get("code") == 200 and isinstance(data.get("data"), dict)):
            return False
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()
    # The native request logger finishes after the handler. Bound the
    # readback and never print Docker logs or raw response data.
    for _ in range(3):
        try:
            result = subprocess.run(["docker", "logs", "--tail", "200", "session-openlist"],
                                    capture_output=True, timeout=2)
            if result.returncode == 0 and any(
                    (b'GET' in line and b'"'+path.encode("ascii")+b'"' in line)
                    for line in (result.stdout + result.stderr).splitlines()):
                return True
        except (OSError, subprocess.TimeoutExpired):
            return False
        time.sleep(.1)
    return False

def tunnel_pid():
    path = Path(os.environ["RUNNER_TEMP"]) / "session-tunnel.pid"
    if not path.exists():
        return None
    pid = int(path.read_text(encoding="ascii"))
    if pid <= 1:
        raise ValueError("invalid tunnel pid")
    try:
        args = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError):
        return None
    if not args or not args[0]:
        return None
    if args[0] != os.fsencode(Path(os.environ["RUNNER_TEMP"]) / "cloudflared"):
        raise ValueError("tunnel identity changed")
    return pid


def tunnel_stopped():
    return tunnel_pid() is None


def stop_tunnel():
    pid = tunnel_pid()
    if pid is None:
        return
    # Disconnecting the temporary ingress must not depend on a live GUI
    # WebSocket completing cloudflared's graceful drain. Only the tunnel
    # process may be killed; Chrome must still close and flush normally.
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        if tunnel_pid() != pid:
            if tunnel_stopped():
                return
            raise ValueError("tunnel identity changed")
        poll = select.poll()
        poll.register(fd, select.POLLIN)
        for sig, timeout in ((signal.SIGTERM, TUNNEL_TERM_TIMEOUT_MS),
                             (signal.SIGKILL, TUNNEL_KILL_TIMEOUT_MS)):
            try:
                signal.pidfd_send_signal(fd, sig)
            except ProcessLookupError:
                return
            if poll.poll(timeout):
                return
            if sig == signal.SIGTERM:
                print("Chrome Session: tunnel drain exceeded grace; stopping ingress process", flush=True)
        raise ValueError("GUI ingress still active")
    finally:
        os.close(fd)




if __name__ == "__main__":
    import sys
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "origin":
            print(credential_origin(sys.argv[2], sys.argv[3]))
        elif len(sys.argv) == 3 and sys.argv[1] == "check-openlist":
            if not openlist_instance_ready(sys.argv[2]):
                raise ValueError("OpenList current instance unconfirmed")
        else:
            raise ValueError("invalid tunnel operation")
    except Exception:
        print("Session Tunnel check failed", file=sys.stderr)
        sys.exit(1)
