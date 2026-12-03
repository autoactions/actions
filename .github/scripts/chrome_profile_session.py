"""Use the existing Chrome GUI container as one shared Profile writer."""
import os
from pathlib import Path
import signal
import select
import stat
import subprocess
import sys
import time

from session_browser_cache import session_paths, private_directory, validate_browser_version, chrome_version, output

CONTAINER = "session-chrome"
TUNNEL_TERM_TIMEOUT_MS = 5000
TUNNEL_KILL_TIMEOUT_MS = 3000


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, timeout=25, **kwargs)


def container_absent():
    result = docker("ps", "-aq", "--filter", "name=^/session-chrome$", capture_output=True, text=True)
    return not result.stdout.strip()


def tunnel_pid():
    path = Path(os.environ["RUNNER_TEMP"]) / "session-tunnel.pid"
    if not path.exists():
        return None
    pid = int(path.read_text(encoding="ascii"))
    if pid <= 1:
        raise ValueError("invalid tunnel pid")
    try:
        args = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return None
    if not args or not args[0]:
        return None
    if args[0] != os.fsencode(Path(os.environ["RUNNER_TEMP"]) / "cloudflared"):
        raise ValueError("tunnel identity changed")
    return pid


def tunnel_stopped():
    return tunnel_pid() is None


def finish_requested():
    marker = Path(os.environ["RUNNER_TEMP"]) / "chrome-config" / "session-finish"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size != 0):
        raise ValueError("invalid normal finish request")
    return True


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


def profile_path():
    if os.getenv("SESSION_BROWSER_PROFILE_MODE") != "shared":
        raise ValueError("shared Profile was not selected")
    identity, root, _ = session_paths()
    for path in (identity, root):
        path.mkdir(mode=0o700, exist_ok=True)
        private_directory(path)
    return root / "browser-profile"


def prepare():
    if not container_absent():
        raise ValueError("existing Chrome container")
    profile = profile_path()
    chrome_version()
    if profile.exists():
        private_directory(profile)
        validate_browser_version(profile)
    else:
        profile.mkdir(mode=0o700)
    config = Path(os.environ["RUNNER_TEMP"]) / "chrome-config"
    config.mkdir(mode=0o700)
    private_directory(config)


def menu(image):
    if os.getenv("SESSION_BROWSER_PROFILE_MODE") != "shared":
        raise ValueError("shared Profile was not selected")
    config = Path(os.environ["RUNNER_TEMP"]) / "chrome-config"
    private_directory(config)
    # Preserve the existing image's menus; only the Chrome entry changes.
    for desktop, template, command in (
        ("openbox", "/defaults/menu.xml", "/usr/bin/wrapped-chrome"),
        ("labwc", "/defaults/menu_wayland.xml",
         "/usr/bin/wrapped-chrome --enable-features=UseOzonePlatform --ozone-platform=wayland"),
    ):
        result = docker("run", "--rm", "--network", "none", "--entrypoint", "/bin/cat",
                        image, template, capture_output=True, text=True)
        original = "<command>" + command + "</command>"
        if result.stdout.count(original) != 1:
            raise ValueError("unrecognized Chrome launch menu")
        directory = config / ".config" / desktop
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        menu = result.stdout.replace(original,
            "<command>/bin/bash /config/.config/" + desktop + "/autostart</command>")
        item = ('<item label="Save and end Session"><action name="Execute">'
                '<command>/bin/bash -c "umask 077; touch /config/session-finish"</command>'
                '</action></item>')
        if menu.count("</menu>") != 1:
            raise ValueError("unrecognized menu structure")
        (directory / "menu.xml").write_text(menu.replace("</menu>", item + "\n</menu>"), encoding="utf-8")


# Executed inside the pinned container: only its own loopback CDP and Profile.
# websockets is provided by the existing Selkies image.
CONTAINER_PROBE = r'''
import asyncio, json, os, pathlib, sys, time, urllib.request
import websockets

profile = pathlib.Path("/shared-profile")
mode = sys.argv[1]
version = sys.argv[2]

def browsers():
    found = []
    for p in pathlib.Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            args = p.joinpath("cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"--user-data-dir=/shared-profile" in args and not any(a.startswith(b"--type=") for a in args):
            # Wrapper argv includes a bare --user-data-dir but not the actual
            # executable argv's exact CDP + password-store flags.
            if b"--password-store=basic" in args:
                found.append(args)
    return found

def info():
    port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
    result = json.load(urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=3))
    from urllib.parse import urlsplit
    address = urlsplit(result["webSocketDebuggerUrl"])
    if address.scheme != "ws" or address.hostname != "127.0.0.1" or address.port != port:
        raise ValueError("invalid private browser endpoint")
    if result.get("Browser") != "Chrome/" + version:
        raise ValueError("browser version mismatch")
    return result

def verified_browser():
    current = browsers()
    if len(current) != 1:
        raise ValueError("ambiguous browser process")
    args = current[0]
    if b"--remote-debugging-address=127.0.0.1" not in args or b"--remote-debugging-port=0" not in args:
        raise ValueError("invalid private browser launch")
    return info()

if mode == "ready":
    verified_browser()
    sys.exit(0)

async def close(address):
    async with websockets.connect(address, open_timeout=3, close_timeout=2) as ws:
        await ws.send(json.dumps({"id":1,"method":"Browser.close"}))
        while True:
            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            if reply.get("id") == 1:
                if "result" not in reply:
                    raise ValueError("browser close rejected")
                return

if browsers():
    asyncio.run(close(verified_browser()["webSocketDebuggerUrl"]))
deadline = time.monotonic() + 8
while time.monotonic() < deadline:
    if not browsers() and not os.path.lexists(profile / "SingletonLock"):
        break
    time.sleep(.2)
if browsers() or os.path.lexists(profile / "SingletonLock"):
    raise ValueError("browser not closed")
prefs = json.loads((profile / "Default" / "Preferences").read_text())
if prefs.get("profile", {}).get("exit_type") != "Normal":
    raise ValueError("browser close not normal")
# No new browser writer may appear before container termination.
time.sleep(.5)
if browsers() or os.path.lexists(profile / "SingletonLock"):
    raise ValueError("browser restarted")
'''


def probe(mode):
    if os.getenv("SESSION_BROWSER_PROFILE_MODE") != "shared":
        raise ValueError("shared Profile was not selected")
    version = ".".join(map(str, chrome_version()))
    docker("exec", "-i", CONTAINER, "/lsiopy/bin/python3", "-", mode, version,
           input=CONTAINER_PROBE, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def ready():
    # HTTP readiness can precede actual browser startup.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            probe("ready")
            return
        except subprocess.CalledProcessError:
            time.sleep(1)
    raise ValueError("shared Chrome not ready")


def close():
    if os.getenv("SESSION_BROWSER_PROFILE_MODE") != "shared":
        raise ValueError("shared Profile was not selected")
    print("Chrome Session: closing GUI ingress", flush=True)
    stop_tunnel()
    if container_absent():
        raise ValueError("browser container already missing")
    print("Chrome Session: normal browser close", flush=True)
    probe("close")
    print("Chrome Session: stopping desktop container", flush=True)
    # --rm removal is asynchronous even after a successful Docker stop.
    docker("stop", "-t", "15", CONTAINER, stdout=subprocess.DEVNULL)
    deadline = time.monotonic() + 5
    while not container_absent() and time.monotonic() < deadline:
        time.sleep(.1)
    if not container_absent() or not tunnel_stopped():
        raise ValueError("GUI stop not confirmed")
    print("Chrome Session: verifying closed Profile", flush=True)
    profile = profile_path()
    private_directory(profile)
    if os.path.lexists(profile / "SingletonLock"):
        raise ValueError("profile still locked")
    validate_browser_version(profile)
    marker = profile.with_suffix(".clean-close")
    with os.fdopen(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(b"closed\n")
    output("closed", "1")


if __name__ == "__main__":
    try:
        mode = sys.argv[1]
        if mode == "menu" and len(sys.argv) == 3:
            menu(sys.argv[2])
        elif mode in ("prepare", "ready", "close") and len(sys.argv) == 2:
            {"prepare": prepare, "ready": ready, "close": close}[mode]()
        else:
            raise ValueError("unknown operation")
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        print("::error::Shared Chrome lifecycle operation failed; prior snapshot preserved", file=sys.stderr)
        sys.exit(1)
