"""Stop the owned temporary Session tunnel, not the browser."""
import os
from pathlib import Path
import signal
import select

TUNNEL_TERM_TIMEOUT_MS = 5000
TUNNEL_KILL_TIMEOUT_MS = 3000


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


