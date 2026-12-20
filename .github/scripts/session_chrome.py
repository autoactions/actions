"""Local lifecycle of the dedicated Chrome Session container."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

from session_browser_cache import private_directory, session_paths
from session_chrome_close import CDP

CONTAINER = "session-chrome"
SCRIPT = Path(__file__).with_name("start-chrome.sh")


def command(*args, timeout=12):
    return subprocess.run(args, check=True, capture_output=True, text=True,
                          timeout=timeout).stdout.strip()


def locations():
    identity, root, _ = session_paths()
    return identity, root, root / "browser-profile", identity / "chrome-control"


def prepare(config):
    identity, root, profile, control = locations()
    for path in (identity, root, profile, control):
        path.mkdir(mode=0o700, exist_ok=True)
        private_directory(path)
    if os.path.lexists(profile / "SingletonLock") or os.path.lexists(control / "exit"):
        raise ValueError("Chrome Profile already in use")
    wm = config / ".config" / "openbox"
    wm.mkdir(parents=True, mode=0o700, exist_ok=False)
    # Use the pinned image's existing wrapper and security settings.
    (wm / "autostart").write_text(
        "#!/bin/sh\numask 077\n"
        "/usr/bin/wrapped-chrome --user-data-dir=/profile --remote-debugging-port=0 about:blank\n"
        "result=$?\n"
        "printf '%s\\n' \"$result\" > /close-result/exit.tmp && mv /close-result/exit.tmp /close-result/exit\n",
        encoding="ascii")
    # One launcher owns the browser; use Chrome itself for Profile management.
    (wm / "menu.xml").write_text(
        '<openbox_menu xmlns="http://openbox.org/3.4/menu"><menu id="root-menu" label="Browser"/></openbox_menu>',
        encoding="ascii")


def owned_container():
    ids = command("docker", "ps", "-aq", "--no-trunc", "--filter", f"name=^/{CONTAINER}$").splitlines()
    if not ids:
        return None
    if len(ids) != 1:
        raise ValueError("Chrome Session container ambiguous")
    try:
        info, = json.loads(command("docker", "inspect", ids[0]))
    except subprocess.CalledProcessError:
        # Docker --rm may remove the confirmed container between ps and inspect.
        # Only a fresh absence observation resolves that race.
        if not command("docker", "ps", "-aq", "--no-trunc", "--filter", f"name=^/{CONTAINER}$"):
            return None
        raise
    _, _, profile, control = locations()
    mounts = {item["Destination"]: (item["Source"], item["RW"]) for item in info["Mounts"]}
    expected = {"/config": (str(Path(os.environ["RUNNER_TEMP"]) / "chrome-config"), True),
                "/profile": (str(profile), True),
                "/close-result": (str(control), True),
                "/opt/google/chrome": ("/opt/google/chrome", False)}
    if (info["Name"] != "/" + CONTAINER or info["Config"]["Image"] != command("bash", str(SCRIPT), "image")
            or info["HostConfig"]["Privileged"] or mounts != expected):
        raise ValueError("Chrome Session container ownership unconfirmed")
    return info


def clean_exit(profile):
    marker = locations()[3] / "exit"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != 2
            or marker.read_bytes() != b"0\n"):
        raise ValueError("Chrome Session exited without a normal close")
    if os.path.lexists(profile / "SingletonLock"):
        raise ValueError("Chrome Profile remains locked")
    return True


def profile_closed(profile):
    # A forced or disappeared container is not clean closure evidence.
    return profile == locations()[2] and clean_exit(profile) and owned_container() is None


def in_container(info, *args):
    return command("docker", "exec", "-u", f"{os.getuid()}:{os.getgid()}", info["Id"], *args)


def browser(info, mode):
    return in_container(info, "python3", "-c", CDP, mode)


def hold(end, idle_seconds, *, sleep=time.sleep, now=time.time):
    from web_session_gate import gate_root, stop
    _, _, profile, _ = locations()
    info = owned_container()
    if not info or not info["State"]["Running"]:
        raise ValueError("Chrome Session container unavailable")
    held_id = info["Id"]
    last_busy = now()
    while not clean_exit(profile):
        current = owned_container()
        if not current or current["Id"] != held_id or not current["State"]["Running"]:
            raise ValueError("Chrome Session container ended unexpectedly")
        if now() >= end:
            break
        try:
            # The actual Selkies backend, not HTTP or tunnel heartbeats.
            address = "( sport = :8082 )"
            if not in_container(current, "ss", "-H", "-ltn", address):
                last_busy = now()
            elif in_container(current, "ss", "-H", "-tn", "state", "established", address):
                last_busy = now()
            elif now() - last_busy >= idle_seconds:
                break
        except (OSError, subprocess.SubprocessError):
            last_busy = now()
        sleep(min(5, max(0, end - now())))
    # Stop all authorized ingress before close or sealing.
    stop(gate_root())
    print("Chrome Session ingress closed", flush=True)
    if not clean_exit(profile):
        try:
            browser(info, "close")
        except (OSError, subprocess.SubprocessError):
            # The user can choose Exit concurrently or CDP can disconnect
            # after accepting close. Reconcile once; never resend close.
            pass
        for _ in range(50):
            if clean_exit(profile):
                break
            sleep(.2)
        else:
            raise ValueError("normal Chrome close not confirmed")
    print("Chrome Session browser exit and Profile unlock confirmed", flush=True)
    current = owned_container()
    if not current or current["Id"] != held_id:
        raise ValueError("Chrome Session container identity changed")
    command("docker", "stop", "--time", "5", held_id, timeout=15)
    print("Chrome Session container stop returned", flush=True)
    # Docker --rm is asynchronous with respect to a successful stop receipt.
    for _ in range(25):
        if profile_closed(profile):
            break
        sleep(.2)
    else:
        raise ValueError("Chrome shutdown not confirmed")
    print("Chrome Session confirmed normal close; preparing Profile save")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["prepare"]:
            prepare(Path(os.environ["RUNNER_TEMP"]) / "chrome-config")
        elif sys.argv[1:] == ["verify"]:
            info = owned_container()
            if not info or not info["State"]["Running"]:
                raise ValueError("Chrome Session container unavailable")
            from session_browser_cache import chrome_version
            if browser(info, "version") != ".".join(map(str, chrome_version())):
                raise ValueError("host and Chrome Session versions differ")
        else:
            raise ValueError("invalid Chrome Session command")
    except (OSError, ValueError, subprocess.SubprocessError):
        print("Chrome Session preparation or verification not yet confirmed")
        sys.exit(1)
