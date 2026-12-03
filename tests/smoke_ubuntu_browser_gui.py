"""Isolated real Docker/X11/host Chrome smoke; no external ingress or account."""
import base64
import json
import socket
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import time
import urllib.request

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/ubuntu_browser_gui.py"

def smoke_admission(gui, port):
    def connect(expected):
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            request = ("GET /websocket HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                       "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
            sock.sendall(request.encode())
            assert sock.recv(4096).startswith(f"HTTP/1.1 {expected}".encode())
            if expected == 101:
                return sock
        except BaseException:
            sock.close()
            raise
        sock.close()

    def wait_state(expected):
        end = time.monotonic() + 8
        while gui("connection_state") != expected:
            assert time.monotonic() < end, expected
            time.sleep(.2)

    assert gui("connection_state") == "clear"
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=4):
        pass
    assert gui("connection_state") == "clear"
    assert gui("freeze") == "clear"
    connect(403)
    assert gui("release") == "clear"
    with connect(101):
        wait_state("busy")
        assert gui("freeze") == "busy"
        connect(403)
        assert gui("connection_state") == "busy"
        assert gui("release") == "clear"
        assert gui("connection_state") == "busy"
    wait_state("clear")
    assert gui("freeze") == "clear"
    connect(403)
    assert gui("release") == "clear"
    with connect(101):
        pass
    print("Actual GUI connection, freeze, existing connection preservation and release verified")


def main():
    with tempfile.TemporaryDirectory(prefix="gui-smoke-", dir=os.environ["RUNNER_TEMP"]) as root:
        stage = Path(root) / "session-rca" / "browser-gui-tools"
        stage.mkdir(parents=True, mode=0o700)
        stage.parent.chmod(0o700)
        for source in (SCRIPT, SCRIPT.with_name("start-chrome.sh")):
            target = stage / source.name
            shutil.copyfile(source, target)
            target.chmod(0o600)
        helper = stage / SCRIPT.name
        # Match the fixed Session's clean managed preparation environment.
        env = {"PATH": "/usr/bin:/bin", "RUNNER_TEMP": root}
        def gui(action):
            result = subprocess.run(["/usr/bin/python3", str(helper), action], env=env,
                                    text=True, capture_output=True, timeout=300)
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)
        assert gui("status") == {"state": "absent"}
        # An existing unrelated container with the same name must not be
        # reused or stopped, even if its image is the reviewed one.
        image = subprocess.check_output(["bash", str(SCRIPT.with_name("start-chrome.sh")), "image"], text=True).strip()
        foreign = subprocess.check_output(["docker", "run", "-d", "--rm", "--network", "none",
            "--name", "session-ubuntu-browser-gui", "--entrypoint", "/bin/sleep", image, "60"], text=True).strip()
        try:
            for action in ("start", "stop", "status"):
                result = subprocess.run(["/usr/bin/python3", str(helper), action], env=env, text=True, capture_output=True)
                assert result.returncode != 0 and "ownership not confirmed" in result.stderr, result.stderr
            assert subprocess.check_output(["docker", "inspect", "-f", "{{.State.Running}}", foreign], text=True).strip() == "true"
        finally:
            subprocess.run(["docker", "rm", "-f", foreign], check=True, stdout=subprocess.DEVNULL)
        assert gui("status") == {"state": "absent"}
        browser = None
        try:
            info = gui("start")
            assert info["state"] == "ready"
            assert info == gui("start") == gui("status")
            assert info["display"] == ":71"
            container = info["container"]
            proc = subprocess.check_output(["docker", "top", container, "-eo", "pid,comm"], text=True)
            assert not any(line.split()[-1] in ("chrome", "chromium") for line in proc.splitlines())
            base = Path(root)
            profile = base / "synthetic-profile"
            home = base / "synthetic-home"
            home.mkdir()
            browser = subprocess.Popen(["google-chrome", f"--user-data-dir={profile}",
                "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
                "--no-first-run", "--no-default-browser-check", "--disable-dev-shm-usage",
                "data:text/html,<title>RCA1119-host-Chrome</title>"],
                env={"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8", "DISPLAY": info["display"]},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 25
            marker = False
            while time.monotonic() < deadline and browser.poll() is None:
                try:
                    port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as response:
                        pages = json.load(response)
                    if any(page.get("title") == "RCA1119-host-Chrome" for page in pages):
                        windows = subprocess.check_output(["docker", "exec", container,
                            "xwininfo", "-root", "-tree"], text=True)
                        if "RCA1119-host-Chrome" in windows:
                            marker = True
                            break
                except (OSError, ValueError, subprocess.CalledProcessError):
                    pass
                time.sleep(.25)
            assert marker, "host Chrome not visible on the GUI's display"
            print("Same host Chrome title visible through CDP and the container's X11 display")
            smoke_admission(gui, info["port"])
        finally:
            if browser and browser.poll() is None:
                browser.terminate()
                try:
                    browser.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    browser.kill()
                    browser.wait(timeout=5)
            assert gui("stop") == {"state": "absent"}
        assert gui("stop") == gui("status") == {"state": "absent"}
        print("GUI start/reuse/stop/absence verified")

if __name__ == "__main__":
    main()
