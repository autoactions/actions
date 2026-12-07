"""Overlap optional CLI installation with independent Session startup steps."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

SCRIPT = Path(__file__).resolve()
WINDOWS = os.name == "nt"
BUDGET = 110 if WINDOWS else 170


def install(rclone_only=False):
    # Both installers are children of the same bounded preparation process.
    rclone = None
    try:
        rclone = subprocess.Popen([sys.executable, str(SCRIPT.with_name("session_rclone.py")), "install"],
                                  stdin=subprocess.DEVNULL)
    except OSError:
        print("Optional rclone preparation unavailable", flush=True)
    if rclone_only:
        return rclone.wait() if rclone is not None else 1
    command = (["pwsh", "-NoProfile", "-NonInteractive", "-File",
                str(SCRIPT.with_name("session-cli-windows.ps1")), "-Mode", "Install"]
               if WINDOWS else ["bash", str(SCRIPT.with_name("session-cli-ubuntu.sh")), "install"])
    existing_status = 1
    try:
        existing = subprocess.Popen(command, stdin=subprocess.DEVNULL)
        existing_status = existing.wait()
    except OSError:
        print("Optional existing CLI preparation unavailable", flush=True)
    finally:
        # Never publish a completion receipt while a sibling installer survives.
        rclone_status = rclone.wait() if rclone is not None else 1
    return existing_status or rclone_status


def worker(state, rclone_only=False):
    command = [sys.executable, str(SCRIPT), "install-rclone" if rclone_only else "install"]
    started = time.monotonic()
    status = 1
    process = None
    termination_confirmed = True
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL,
            start_new_session=not WINDOWS,
            creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0,
        )
        try:
            status = process.wait(timeout=BUDGET)
        except subprocess.TimeoutExpired:
            print("Optional CLI preparation timed out", flush=True)
            termination_confirmed = False
            if WINDOWS:
                killed = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        timeout=5, check=False)
                termination_confirmed = killed.returncode == 0
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                    termination_confirmed = True
                except ProcessLookupError:
                    pass
            process.wait(timeout=5)
    finally:
        print(f"Optional CLI preparation: {time.monotonic() - started:.1f}s", flush=True)
        # A missing completion receipt is intentionally different from a known
        # failure: do not activate credentials while installation may still run.
        if process is None or (termination_confirmed and process.poll() is not None):
            temporary = state / "status.tmp"
            temporary.write_text(str(status), encoding="ascii")
            temporary.replace(state / "status")


def mark_safe():
    output = os.getenv("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            stream.write("safe_to_activate=1\n")


def main():
    state = Path(os.environ["RUNNER_TEMP"]) / "session-cli-prepare"
    mode = sys.argv[1] if len(sys.argv) == 2 else ""
    if mode in ("start", "start-rclone"):
        state.mkdir()
        # Do not inherit CLI credentials even in an accidentally populated step.
        env = dict(os.environ)
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "CLOUDFLARE_API_TOKEN",
                    "CLOUDFLARE_ACCOUNT_ID", "BASH_ENV", "SESSION_ACTION_RCA",
                    "RCLONE_CONFIG_CONTENT", "DOWNLOAD_RCLONE_CONFIG_CONTENT", "RCLONE_CONFIG"):
            env.pop(key, None)
        try:
            with (state / "install.log").open("wb") as log:
                subprocess.Popen([sys.executable, str(SCRIPT), "worker-rclone" if mode == "start-rclone" else "worker"],
                                 stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, env=env,
                                 creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0)
        except OSError:
            (state / "status").write_text("1", encoding="ascii")
            return 1
        return 0
    if mode in ("worker", "worker-rclone"):
        worker(state, mode == "worker-rclone")
        return 0
    if mode in ("install", "install-rclone"):
        return install(mode == "install-rclone")
    if mode == "wait":
        if not state.is_dir():
            print("Optional CLI preparation was not started")
            mark_safe()
            return 1
        started = time.monotonic()
        while not (state / "status").exists():
            if time.monotonic() - started > BUDGET + 12:
                print("Optional CLI preparation receipt missing")
                return 1
            time.sleep(0.2)
        mark_safe()
        log = state / "install.log"
        if log.is_file():
            print(log.read_text(encoding="utf-8", errors="replace"), end="")
        print(f"Optional CLI preparation remaining wait: {time.monotonic() - started:.1f}s")
        return 0 if (state / "status").read_text(encoding="ascii") == "0" else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
