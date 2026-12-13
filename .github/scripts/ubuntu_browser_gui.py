"""Session-local manual Chrome service; RCA fences the shared Profile writers."""
import fcntl
import hashlib
import http.client
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

CHROME = Path("/opt/google/chrome")
CHROME_SCRIPT = Path(__file__).with_name("start-chrome.sh")

# Run only inside the exact owned container, using the pinned image's existing
# WebSocket client. Verify the Profile lock's process and local CDP listener
# rather than sending Browser.close to an arbitrary endpoint.
CDP = r"""
import json, os, re, socket, stat, sys
from pathlib import Path
from websockets.sync.client import connect

profile = Path("/profile")
hostname, pid = os.readlink(profile / "SingletonLock").rsplit("-", 1)
if hostname != socket.gethostname() or not pid.isdecimal():
    raise ValueError("manual Chrome lock owner not confirmed")
proc = Path("/proc") / pid
if (proc.stat().st_uid != os.getuid()
        or (proc / "exe").readlink() != Path("/opt/google/chrome/chrome")
        or b"--user-data-dir=/profile" not in (proc / "cmdline").read_bytes().replace(b"\0", b" ").split()):
    raise ValueError("manual Chrome process ownership not confirmed")
portfile = profile / "DevToolsActivePort"
info = portfile.lstat()
if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 128:
    raise ValueError("invalid manual Chrome port evidence")
port, path = portfile.read_text().splitlines()
if (not port.isdecimal() or not 0 < int(port) < 65536
        or not re.fullmatch(r"/devtools/browser/[0-9a-f-]{36}", path)):
    raise ValueError("invalid manual Chrome endpoint")
inodes = []
for filename in ("/proc/net/tcp", "/proc/net/tcp6"):
    for row in Path(filename).read_text().splitlines()[1:]:
        fields = row.split()
        address, number = fields[1].split(":")
        if fields[3] == "0A" and int(number, 16) == int(port):
            if filename != "/proc/net/tcp" or address != "0100007F" or int(fields[7]) != os.getuid():
                raise ValueError("manual Chrome listener not private")
            inodes.append(fields[9])
if len(inodes) != 1:
    raise ValueError("manual Chrome listener not unique")
owned = False
for fd in (proc / "fd").iterdir():
    try:
        owned |= fd.readlink() == Path("socket:[" + inodes[0] + "]")
    except FileNotFoundError:
        continue
if not owned:
    raise ValueError("manual Chrome listener not owned")
with connect("ws://127.0.0.1:" + port + path, open_timeout=3, close_timeout=1) as ws:
    ws.send(json.dumps({"id": 1, "method": "Browser.getVersion"}))
    response = json.loads(ws.recv(timeout=3))
    version = response["result"]["product"].removeprefix("Chrome/")
    if response["id"] != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("manual Chrome version not confirmed")
    if sys.argv[1] == "close":
        ws.send(json.dumps({"id": 2, "method": "Browser.close"}))
    print(version)
"""


def run(*args, timeout=15):
    return subprocess.run(args, check=True, text=True, capture_output=True,
                          timeout=timeout).stdout.strip()


def image():
    return run("bash", str(CHROME_SCRIPT), "image")


def private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("private browser directory ownership not confirmed")


def clean_evidence(profile):
    marker = profile.with_suffix(".clean-close")
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
            or info.st_size != 7 or marker.read_bytes() != b"closed\n"):
        raise ValueError("invalid clean-close evidence")
    return True


def mark_closed(profile):
    with os.fdopen(os.open(profile.with_suffix(".clean-close"),
                           os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as stream:
        stream.write(b"closed\n")
        stream.flush()
        os.fsync(stream.fileno())


class ManualBrowser:
    def __init__(self):
        self.root = Path(os.environ["RUNNER_TEMP"]) / "session-rca" / "browser-gui"
        # Prepare configuration outside the only directory ever mounted by
        # Docker. A leftover staging directory cannot have had a writer.
        self.staging = self.root.with_name("browser-gui-preparing")
        self.profile = self.root.parent / "browser-data" / "browser-profile"
        # Stable across RCA restarts; isolated fixtures cannot select a live Session.
        self.name = "session-ubuntu-browser-" + hashlib.sha256(os.fsencode(self.root)).hexdigest()[:16]

    def container(self):
        # An unsuccessful Docker query is Unknown, not proof of absence.
        def listed():
            return run("docker", "ps", "-aq", "--no-trunc", "--filter", f"name=^/{self.name}$").splitlines()
        ids = listed()
        if not ids:
            return None
        if len(ids) != 1:
            raise ValueError("ambiguous manual browser container")
        try:
            info, = json.loads(run("docker", "inspect", ids[0]))
        except subprocess.CalledProcessError:
            if not listed():
                return None
            raise
        mounts = {m["Destination"]: (m["Source"], m["RW"]) for m in info["Mounts"]}
        if (info["Name"] != "/" + self.name or info["Config"]["Image"] != image()
                or info["HostConfig"]["Privileged"]
                or mounts != {"/config": (str(self.root / "config"), True),
                              "/profile": (str(self.profile), True),
                              str(CHROME): (str(CHROME), False)}):
            raise ValueError("manual browser container ownership not confirmed")
        return info

    def prepare_profile(self):
        for path in (self.root.parent, self.profile.parent, self.profile):
            private_directory(path)
        if os.path.lexists(self.profile / "SingletonLock"):
            raise ValueError("browser Profile is locked")
        if any(self.profile.iterdir()) and not clean_evidence(self.profile):
            raise ValueError("browser Profile clean-close not confirmed")
        version = run(str(CHROME / "google-chrome"), "--version")
        match = re.fullmatch(r"Google Chrome ([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)", version)
        if not match:
            raise ValueError("host Chrome version unknown")
        if any(self.profile.iterdir()):
            saved = (self.profile / "Last Version").read_text(encoding="ascii").strip()
            if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", saved):
                raise ValueError("saved Chrome version unknown")
            if tuple(map(int, saved.split("."))) > tuple(map(int, match[1].split("."))):
                raise ValueError("saved Profile newer than host Chrome")
        return match[1]

    def port(self, info):
        ports = info["NetworkSettings"]["Ports"].get("3000/tcp")
        if not ports or len(ports) != 1 or ports[0]["HostIp"] != "127.0.0.1":
            raise ValueError("display loopback port not confirmed")
        port = int(ports[0]["HostPort"])
        if not 0 < port < 65536:
            raise ValueError("invalid display port")
        return port

    @staticmethod
    def response(port, path):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", path)
            return connection.getresponse().status
        finally:
            connection.close()

    def browser(self, info, close=False):
        # CDP stays within the owned container and is accessed as the browser UID.
        return run("docker", "exec", "-u", f"{os.getuid()}:{os.getgid()}",
                   info["Id"], "python3", "-c", CDP, "close" if close else "version", timeout=10)

    def ready(self, info):
        if not info["State"]["Running"]:
            return False
        port = self.port(info)
        try:
            if self.response(port, "/") != 200 or self.response(port, "/websocket") != 426:
                return False
            version = self.browser(info)
            if version != run(str(CHROME / "google-chrome"), "--version").removeprefix("Google Chrome "):
                raise ValueError("manual Chrome version differs from host")
        except (OSError, http.client.HTTPException, subprocess.SubprocessError):
            return False
        return True

    def status(self):
        info = self.container()
        if info is None:
            if self.root.exists():
                raise ValueError("manual browser exit not reconciled")
            return {"state": "absent"}
        if not self.ready(info):
            raise ValueError("manual browser not ready or ownership unknown")
        return {"state": "ready", "port": self.port(info), "container": info["Id"]}

    def start(self):
        if self.container() is not None:
            return self.status()
        if os.path.lexists(self.root) or os.path.lexists(self.staging):
            raise ValueError("manual browser path already occupied; reconcile before start")
        self.prepare_profile()
        print("Preparing pinned browser GUI image", file=sys.stderr, flush=True)
        subprocess.run(["bash", str(CHROME_SCRIPT), "prepare"],
                       timeout=180, check=True, stdout=sys.stderr)
        private_directory(self.staging)
        wm = self.staging / "config" / ".config" / "openbox"
        wm.mkdir(parents=True)
        # Keep the pinned image's existing sandbox boundary, without its
        # wrapped-chrome lock cleanup or automatic app restarts.
        (wm / "autostart").write_text(
            "#!/bin/sh\nexec /opt/google/chrome/google-chrome --no-sandbox "
            "--password-store=basic --no-first-run --no-default-browser-check "
            "--user-data-dir=/profile --remote-debugging-port=0 "
            "--remote-debugging-address=127.0.0.1 --start-maximized about:blank "
            ">/dev/null 2>&1\n")
        (wm / "menu.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<openbox_menu xmlns="http://openbox.org/3.4/menu">'
            '<menu id="root-menu" label="Browser"/></openbox_menu>\n')
        # Resolve all fallible preparation before publishing the launch
        # intent. Once the staging tree becomes the mount root, absence
        # of a container alone cannot establish whether Chrome wrote.
        pinned_image = image()
        self.staging.rename(self.root)
        config = self.root / "config"
        # Invalidate the previous writer before any possible new writer.
        self.profile.with_suffix(".clean-close").unlink(missing_ok=True)
        print("Starting manual Chrome and Selkies", file=sys.stderr, flush=True)
        run("docker", "run", "--detach", "--rm", "--name", self.name,
            "--publish", "127.0.0.1::3000", "--shm-size", "1g",
            "--env", "START_DOCKER=false", "--env", "PIXELFLUX_WAYLAND=false",
            "--env", "RESTART_APP=false", "--env", "HARDEN_DESKTOP=true",
            "--env", "HARDEN_OPENBOX=true", "--env", "SELKIES_FILE_TRANSFERS=",
            "--env", "NO_GAMEPAD=1",
            "--env", f"PUID={os.getuid()}", "--env", f"PGID={os.getgid()}",
            "--mount", f"type=bind,source={config},target=/config",
            "--mount", f"type=bind,source={self.profile},target=/profile",
            "--mount", f"type=bind,source={CHROME},target={CHROME},readonly",
            pinned_image, timeout=30)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            info = self.container()
            if info is None:
                raise ValueError("manual browser container exited during preparation")
            if self.ready(info):
                # Verify the actual container display has rendered a Chrome
                # window, not just HTTP and DOM readiness.
                try:
                    run("docker", "exec", "-u", f"{os.getuid()}:{os.getgid()}",
                        info["Id"], "xdotool", "search", "--onlyvisible", "--class", "google-chrome", timeout=4)
                    colors = run("docker", "exec", "-u", f"{os.getuid()}:{os.getgid()}",
                        info["Id"], "python3", "-c",
                        "from PIL import ImageGrab; im=ImageGrab.grab().convert('RGB').resize((32,32)); "
                        "print(len(im.getcolors(1024)))", timeout=4)
                    if int(colors) > 10:
                        return self.status()
                except (OSError, subprocess.SubprocessError):
                    pass
            time.sleep(.25)
        # Preserve the ownership directory and missing close evidence for
        # reconciliation rather than infer no writer from a failed startup.
        raise ValueError("manual Chrome or WebSocket backend not ready")

    def connection_state(self):
        info = self.container()
        if info is None:
            if self.root.exists():
                raise ValueError("manual browser exit not reconciled")
            return "clear"
        if not info["State"]["Running"]:
            raise ValueError("display ownership or readiness unknown")
        # Only the pinned Selkies WS backend, not nginx HTTP or tunnel heartbeats.
        backend = "( sport = :8082 )"
        if not run("docker", "exec", info["Id"], "ss", "-H", "-ltn", backend, timeout=4):
            raise ValueError("GUI backend listener unavailable")
        established = run("docker", "exec", info["Id"], "ss", "-H", "-tn", "state", "established", backend, timeout=4)
        return "busy" if established else "clear"

    def workers(self, info):
        rows = run("docker", "exec", info["Id"], "ps", "-eo", "pid,args", timeout=4)
        return {int(line.split()[0]) for line in rows.splitlines()
                if "nginx: worker process" in line and "shutting down" not in line
                and line.split(None, 1)[1].startswith("nginx: worker process")}

    def reload(self, info, config, expected):
        old = self.workers(info)
        if not old:
            raise ValueError("nginx workers unavailable")
        subprocess.run(["docker", "exec", "-i", info["Id"], "sh", "-c", "cat > /etc/nginx/sites-enabled/default"],
                       input=config, text=True, capture_output=True, check=True, timeout=4)
        run("docker", "exec", info["Id"], "nginx", "-t", timeout=4)
        run("docker", "exec", info["Id"], "nginx", "-s", "reload", timeout=4)
        port = self.port(info)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = self.workers(info)
            try:
                if current and not (old & current) and self.response(port, "/websocket") == expected:
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(.1)
        raise ValueError("GUI admission reload not confirmed")

    def freeze(self):
        info = self.container()
        if info is None:
            return self.connection_state()
        backup = self.root / "nginx-before-freeze"
        original = run("docker", "exec", info["Id"], "cat", "/etc/nginx/sites-enabled/default")
        if backup.exists():
            raise ValueError("previous GUI freeze must be released")
        if original.count("location /websocket {") != 2 or original.count("http://127.0.0.1:8082;") != 2:
            raise ValueError("unexpected pinned GUI routes")
        backup.write_text(original, encoding="utf-8")
        backup.chmod(0o600)
        self.reload(info, original.replace("location /websocket {", "location /websocket { return 403;"), 403)
        # An old worker can still be servicing an already accepted request.
        # Until all old workers drain, do not assert a clear connection fence.
        rows = run("docker", "exec", info["Id"], "ps", "-eo", "args=", timeout=4)
        if any(line.startswith("nginx: worker process is shutting down") for line in rows.splitlines()):
            return "busy"
        return self.connection_state()

    def release(self):
        backup = self.root / "nginx-before-freeze"
        if not backup.exists():
            return "clear"
        info = self.container()
        if info is None:
            raise ValueError("frozen display disappeared")
        self.reload(info, backup.read_text(encoding="utf-8"), 426)
        backup.unlink()
        return "clear"

    def access(self, directory):
        # Only the RCA-owned service process invokes this after browser admission.
        # The GUI stays loopback-only; no independent Workflow or credentials.
        tools = self.root.parent / "browser-gui-tools"
        if directory.parent != self.root.parent or not directory.name.startswith("browser-access-"):
            raise ValueError("invalid browser access directory")
        private_directory(directory)
        identity = json.loads((tools / "session-identity.json").read_text(encoding="ascii"))
        if (set(identity) != {"attempt_id", "run_id", "run_attempt", "deadline"} or
                not isinstance(identity["attempt_id"], str) or
                not re.fullmatch(r"[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}", identity["attempt_id"]) or
                any(type(identity[k]) is not int or identity[k] <= 0 for k in ("run_id", "run_attempt", "deadline")) or
                not time.time() < identity["deadline"] <= time.time() + 300 * 60):
            raise ValueError("invalid parent Session identity or deadline")
        # The reviewed fixed parent has prepared this credential after SSH
        # Ready. A missing credential affects only the optional GUI.
        from session_tunnel import credential_origin
        credentials = self.root.parent.parent / "session-tunnel-credentials"
        try:
            credential_origin(credentials, "ubuntu")
        except (OSError, ValueError):
            raise ValueError("Named Tunnel credential unavailable; SSH and local browser remain available") from None
        # Keep the existing local lifecycle lock only for preparation; the
        # managed service then owns the shared Gate and Tunnel process group.
        with (self.root.parent / "browser-gui.lock").open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.container() is not None or self.root.exists():
                raise ValueError("previous manual browser must be reconciled")
            info = self.start()
        os.execve("/usr/bin/bash", ["bash", str(tools / "start-tunnel.sh")], {
            "PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(directory),
            "SESSION_SERVICE": "ubuntu-browser", "SESSION_BROWSER_GUI_PORT": str(info["port"]),
            "SESSION_TUNNEL_CREDENTIALS": str(credentials),
            "ATTEMPT_ID": identity["attempt_id"], "GITHUB_RUN_ID": str(identity["run_id"]),
            "GITHUB_RUN_ATTEMPT": str(identity["run_attempt"]),
            "SESSION_BROWSER_PARENT_DEADLINE": str(identity["deadline"]),
        })

    def remove_container(self, info):
        if info is not None:
            run("docker", "stop", "--time", "5", info["Id"], timeout=20)
            deadline = time.monotonic() + 5
            while self.container() is not None:
                if time.monotonic() >= deadline:
                    raise ValueError("manual container stop not confirmed")
                time.sleep(.1)

    def remove_root(self):
        if os.path.lexists(self.root):
            private_directory(self.root)
            shutil.rmtree(self.root)

    def remove_staging(self):
        if os.path.lexists(self.staging):
            private_directory(self.staging)
            shutil.rmtree(self.staging)

    def close(self):
        info = self.container()
        if info is None:
            if self.profile.exists() and (os.path.lexists(self.profile / "SingletonLock")
                    or (any(self.profile.iterdir()) and not clean_evidence(self.profile))):
                raise ValueError("previous Profile writer close not confirmed")
            # No Docker command ever mounts the staging directory. A mount
            # root, by contrast, is ambiguous unless the previous writer's
            # untouched clean-close evidence still exists (before invalidation).
            if os.path.lexists(self.root):
                if not clean_evidence(self.profile):
                    raise ValueError("manual browser exit not reconciled")
                self.remove_root()
            self.remove_staging()
            return self.status()
        self.profile.with_suffix(".clean-close").unlink(missing_ok=True)
        # The caller must have revoked the ingress; block new GUI connections
        # and wait for existing accepted connections to disappear.
        backup = self.root / "nginx-before-freeze"
        if not backup.exists():
            self.freeze()
        deadline = time.monotonic() + 5
        while self.connection_state() != "clear":
            if time.monotonic() >= deadline:
                raise ValueError("manual GUI connections still active")
            time.sleep(.1)
        self.browser(info, close=True)
        deadline = time.monotonic() + 5
        while True:
            processes = run("docker", "top", info["Id"], "-eo", "pid,comm").splitlines()
            if not any(line.split()[-1] in ("chrome", "chromium", "chromium-browser")
                       for line in processes[1:]) and not os.path.lexists(self.profile / "SingletonLock"):
                break
            if time.monotonic() >= deadline:
                raise ValueError("manual Chrome normal exit not confirmed")
            time.sleep(.1)
        preferences = json.loads((self.profile / "Default" / "Preferences").read_text())
        if preferences.get("profile", {}).get("exit_type") != "Normal":
            raise ValueError("manual Chrome clean exit not confirmed")
        self.remove_container(info)
        if os.path.lexists(self.profile / "SingletonLock"):
            raise ValueError("browser Profile remains locked")
        self.remove_root()
        self.remove_staging()
        mark_closed(self.profile)
        return self.status()

    def recover(self):
        directories = list(self.root.parent.glob("browser-access-*"))
        for directory in directories:
            private_directory(directory)
        # The previous supervisor normally terminates its group when its
        # control pipe closes. Check for the exact former launch or tunnel
        # process; do not kill or reuse an unverified old process.
        expected = [os.fsencode(p) for p in directories]
        for proc in Path("/proc").iterdir():
            if not proc.name.isdecimal() or int(proc.name) == os.getpid():
                continue
            try:
                if proc.stat().st_uid != os.getuid():
                    continue
                args = (proc / "cmdline").read_bytes().split(b"\0")
                if any(path in arg for path in expected for arg in args):
                    raise ValueError("previous browser ingress process still present")
                # A child may have exec'd start-tunnel without the directory
                # in argv. Its actual environment carries the private scope.
                if expected and any(arg.endswith(b"start-tunnel.sh") for arg in args):
                    environment = (proc / "environ").read_bytes().split(b"\0")
                    if any(b"RUNNER_TEMP=" + path in environment for path in expected):
                        raise ValueError("previous browser ingress process still present")
            except FileNotFoundError:
                continue
        result = self.close()
        for directory in directories:
            shutil.rmtree(directory)
        return result

    def stop(self):
        # Job final cleanup is not proof of a normal Chrome exit.
        info = self.container()
        if info is not None or os.path.lexists(self.root):
            self.profile.with_suffix(".clean-close").unlink(missing_ok=True)
            self.remove_container(info)
            self.remove_root()
        self.remove_staging()
        return self.status()


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "access":
        ManualBrowser().access(Path(sys.argv[2]))
        raise ValueError("browser access launch returned")
    if len(sys.argv) != 2 or sys.argv[1] not in ("start", "status", "close", "recover", "stop", "connection_state", "freeze", "release"):
        raise ValueError("invalid display operation")
    display = ManualBrowser()
    display.root.parent.mkdir(mode=0o700, exist_ok=True)
    lock = display.root.parent / "browser-gui.lock"
    with lock.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = getattr(display, sys.argv[1])()
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"Ubuntu browser GUI: {error}", file=sys.stderr)
        sys.exit(1)
