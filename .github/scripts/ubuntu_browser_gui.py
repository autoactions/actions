"""Session-local display service; the host RCA owns Chrome and its Profile."""
import fcntl
import http.client
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

NAME = "session-ubuntu-browser-gui"
DISPLAY = ":71"
HOST_SOCKET = Path("/tmp/.X11-unix/X71")
CHROME_SCRIPT = Path(__file__).with_name("start-chrome.sh")


def run(*args, timeout=15):
    return subprocess.run(args, check=True, text=True, capture_output=True,
                          timeout=timeout).stdout.strip()


def image():
    return run("bash", str(CHROME_SCRIPT), "image")


class Display:
    def __init__(self):
        self.root = Path(os.environ["RUNNER_TEMP"]) / "session-rca" / "browser-gui"
        self.socket = self.root / "x11" / "X71"

    def container(self):
        # An unsuccessful Docker query is Unknown, not proof of absence.
        def listed():
            return run("docker", "ps", "-aq", "--no-trunc", "--filter", f"name=^/{NAME}$").splitlines()
        ids = listed()
        if not ids:
            return None
        if len(ids) != 1:
            raise ValueError("ambiguous display container")
        try:
            info, = json.loads(run("docker", "inspect", ids[0]))
        except subprocess.CalledProcessError:
            # --rm can remove the exact container between list and inspect.
            # Only a successful fresh empty inventory proves absence.
            if not listed():
                return None
            raise
        mounts = {m["Destination"]: m["Source"] for m in info["Mounts"]}
        if (info["Name"] != "/" + NAME or info["Config"]["Image"] != image()
                or mounts != {"/config": str(self.root / "config"),
                              "/tmp/.X11-unix": str(self.root / "x11")}):
            raise ValueError("display container ownership not confirmed")
        return info

    def owned_link(self):
        return HOST_SOCKET.is_symlink() and HOST_SOCKET.readlink() == self.socket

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

    def ready(self, info):
        if not info["State"]["Running"] or not self.socket.is_socket():
            return False
        port = self.port(info)
        try:
            # A successful HTTP page alone can precede the Selkies WS backend.
            if self.response(port, "/") != 200 or self.response(port, "/websocket") != 426:
                return False
        except (OSError, http.client.HTTPException):
            return False
        processes = run("docker", "top", info["Id"], "-eo", "pid,comm").splitlines()
        if any(line.split()[-1] in ("chrome", "chromium", "chromium-browser")
               for line in processes[1:]):
            raise ValueError("unexpected browser in display container")
        return True

    def status(self):
        info = self.container()
        if info is None:
            if self.owned_link():
                raise ValueError("display socket remains after container exit")
            return {"state": "absent"}
        if not self.ready(info) or not self.owned_link():
            raise ValueError("display not ready or ownership unknown")
        return {"state": "ready", "display": DISPLAY, "port": self.port(info), "container": info["Id"]}

    def start(self):
        if self.container() is not None:
            return self.status()
        if os.path.lexists(HOST_SOCKET) or self.root.exists():
            raise ValueError("display path already occupied; reconcile before start")
        print("Preparing pinned browser GUI image", file=sys.stderr, flush=True)
        subprocess.run(["bash", str(CHROME_SCRIPT), "prepare"],
                       timeout=180, check=True, stdout=sys.stderr)
        self.root.mkdir(mode=0o700)
        try:
            config = self.root / "config"
            wm = config / ".config" / "openbox"
            wm.mkdir(parents=True)
            (wm / "autostart").write_text("#!/bin/sh\nexit 0\n")
            (wm / "menu.xml").write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<openbox_menu xmlns="http://openbox.org/3.4/menu">'
                '<menu id="root-menu" label="Browser"/></openbox_menu>\n')
            (self.root / "x11").mkdir()
            print("Starting isolated display and Selkies", file=sys.stderr, flush=True)
            run("docker", "run", "--detach", "--rm", "--name", NAME,
                "--publish", "127.0.0.1::3000", "--shm-size", "1g",
                "--env", "START_DOCKER=false", "--env", "PIXELFLUX_WAYLAND=false",
                "--env", f"DISPLAY={DISPLAY}", "--env", "RESTART_APP=false",
                "--env", "HARDEN_DESKTOP=true", "--env", "HARDEN_OPENBOX=true",
                "--env", "SELKIES_FILE_TRANSFERS=", "--env", "NO_GAMEPAD=1",
                "--env", f"PUID={os.getuid()}", "--env", f"PGID={os.getgid()}",
                "--mount", f"type=bind,source={config},target=/config",
                "--mount", f"type=bind,source={self.root / 'x11'},target=/tmp/.X11-unix",
                image(), timeout=30)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                info = self.container()
                if info is None:
                    raise ValueError("display container exited during preparation")
                if self.ready(info):
                    HOST_SOCKET.symlink_to(self.socket)
                    return self.status()
                time.sleep(.25)
            raise ValueError("display or WebSocket backend not ready")
        except BaseException:
            # Never remove an unrelated or unverified container or socket.
            self.stop()
            raise

    def connection_state(self):
        info = self.container()
        if info is None:
            if self.owned_link():
                raise ValueError("display socket remains")
            return "clear"
        if not info["State"]["Running"] or not self.owned_link():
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
        info = self.status()
        if info["state"] != "ready":
            raise ValueError("browser display not ready")
        tools = self.root.parent / "browser-gui-tools"
        if directory.parent != self.root.parent or not directory.name.startswith("browser-access-"):
            raise ValueError("invalid browser access directory")
        owner = (tools / "owner-email").read_text(encoding="utf-8")
        os.execve("/usr/bin/bash", ["bash", str(tools / "start-tunnel.sh")], {
            "PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(directory),
            "SESSION_SERVICE": "ubuntu-browser", "SESSION_BROWSER_GUI_PORT": str(info["port"]),
            "OWNER_EMAIL": owner,
        })

    def stop(self):
        info = self.container()
        if info is not None:
            run("docker", "stop", "--time", "5", info["Id"], timeout=20)
            deadline = time.monotonic() + 5
            while self.container() is not None:
                if time.monotonic() >= deadline:
                    raise ValueError("display container stop not confirmed")
                time.sleep(.1)
        if self.owned_link():
            HOST_SOCKET.unlink()
        if os.path.lexists(self.root):
            info = self.root.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("display directory ownership not confirmed")
            shutil.rmtree(self.root)
        return self.status()


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "access":
        Display().access(Path(sys.argv[2]))
        raise ValueError("browser access launch returned")
    if len(sys.argv) != 2 or sys.argv[1] not in ("start", "status", "stop", "connection_state", "freeze", "release"):
        raise ValueError("invalid display operation")
    display = Display()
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
