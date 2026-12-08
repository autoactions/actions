"""Ubuntu hosted Session idle policy: local process evidence, no new service."""
import getpass
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import tempfile
import time
from datetime import datetime, timezone

def idle_timeout_ms():
    """Validate the Ubuntu Session idle threshold (1-300 minutes)."""
    raw = os.getenv("SESSION_IDLE_MINUTES", "30")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 3:
        raise ValueError("invalid session idle minutes")
    minutes = int(raw)
    if not 1 <= minutes <= 300:
        raise ValueError("invalid session idle minutes")
    return minutes * 60 * 1000


def reviewed_runner(workflow="ubuntu"):
    return (os.getenv("GITHUB_ACTIONS") == "true"
            and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.getenv("GITHUB_WORKFLOW") == workflow
            and os.getenv("GITHUB_REPOSITORY") == "autoactions/github-actions"
            and os.getenv("ATTEMPT_ID")
            and os.getenv("GITHUB_RUN_ID", "").isdecimal()
            and os.getenv("GITHUB_RUN_ATTEMPT", "").isdecimal())


def fixed_ubuntu_runner():
    return (reviewed_runner()
            and os.getenv("SESSION_TAILSCALE_HOSTNAME") == "session-ubuntu")


def private_object(file, kind, mode):
    try:
        st = file.lstat()
        return (st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == mode
                and ((kind == "directory" and stat.S_ISDIR(st.st_mode))
                     or (kind == "socket" and stat.S_ISSOCK(st.st_mode))
                     or (kind == "file" and stat.S_ISREG(st.st_mode) and st.st_nlink == 1)))
    except OSError:
        return False


def control_path():
    if not reviewed_runner():
        return None
    directory = Path(os.environ["RUNNER_TEMP"]) / "session-rca"
    sock = directory / "upgrade.sock"  # Existing owner-private Agent control socket.
    if not private_object(directory, "directory", 0o700):
        return None
    return sock if private_object(sock, "socket", 0o600) else None


# One short-lived request per caller-supplied ID, scoped to this physical
# Attempt. Hold alone consumes it; the requester never closes an ingress.
STOP_REQUEST_MS = 30_000


def stop_request_path(request_id):
    if (not reviewed_runner()
            or os.getenv("SESSION_TAILSCALE_HOSTNAME") != "session-ubuntu"
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id)):
        return None
    directory = Path(os.environ["RUNNER_TEMP"]) / "session-rca"
    return directory / ("normal-stop-" + request_id + ".json") if private_object(
        directory, "directory", 0o700) else None


def stop_identity():
    return {"attempt_id": os.environ["ATTEMPT_ID"],
            "github_run_id": os.environ["GITHUB_RUN_ID"],
            "github_run_attempt": os.environ["GITHUB_RUN_ATTEMPT"]}


def read_stop_request(path):
    try:
        if not path or not private_object(path, "file", 0o600) or path.stat().st_size > 1024:
            return None
        value = json.loads(path.read_text(encoding="ascii"))
        if (not isinstance(value, dict) or set(value) != {
                *stop_identity(), "requested_at_ms", "state", "reason"}
                or any(value[k] != v for k, v in stop_identity().items())
                or type(value["requested_at_ms"]) is not int
                or value["state"] not in ("pending", "checking", "blocked", "stopping")
                or value["reason"] not in ("", "expired", "rca-busy", "rca-unknown",
                                           "ssh-busy", "ssh-unknown", "gui-busy", "gui-unknown",
                                           "deadline", "freeze-unconfirmed", "recovery-unconfirmed", "receipt-unconfirmed")):
            return None
        return value
    except (OSError, ValueError, TypeError, KeyError):
        return None


def write_stop_request(path, value, *, create=False):
    # Same-directory atomic publication. A repeated ID cannot overwrite a
    # previous request or receipt, even if two callers submit concurrently.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write((json.dumps(value) + "\n").encode("ascii"))
            tmp.flush()
            if create:
                try:
                    os.link(name, path)
                except FileExistsError:
                    pass
            else:
                os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def submit_stop(request_id):
    path = stop_request_path(request_id)
    if path is None:
        raise ValueError("normal stop is available only in a reviewed fixed Ubuntu Session")
    write_stop_request(path, {**stop_identity(), "requested_at_ms": int(time.time() * 1000),
                              "state": "pending", "reason": ""}, create=True)
    result = read_stop_request(path)
    if result is None:
        raise ValueError("normal stop request outcome unknown")
    return result


def pending_stop_requests(handled):
    path = stop_request_path("probe")
    if path is None:
        return []
    requests = []
    for candidate in sorted(path.parent.glob("normal-stop-*.json")):
        if candidate in handled or stop_request_path(candidate.name[len("normal-stop-"):-len(".json")]) != candidate:
            continue
        value = read_stop_request(candidate)
        if value and value["state"] == "pending":
            requests.append((candidate, value))
    return requests


def stop_receipt(requests, state, reason=""):
    confirmed = True
    for path, value in requests:
        try:
            write_stop_request(path, {**value, "state": state, "reason": reason})
            suffix = ""
        except OSError:
            confirmed = False
            suffix = "; local receipt write unconfirmed"
        # Never undo a confirmed freeze for a failed receipt write.
        print(f"Normal stop {path.stem}: {state}" + (f" ({reason})" if reason else "") + suffix, flush=True)
    return confirmed


def ready_stop_requests(handled, end_sec, agent, ssh, gui):
    ready = []
    for path, value in pending_stop_requests(handled):
        now_ms = int(time.time() * 1000)
        age = now_ms - value["requested_at_ms"]
        reason = ""
        if not 0 <= age < STOP_REQUEST_MS:
            reason = "rca-busy" if age >= STOP_REQUEST_MS and agent and agent["state"] == "busy" else "expired"
        elif end_sec - now_ms / 1000 <= 60:
            reason = "deadline"
        elif ssh != "clear":
            reason = "ssh-busy" if ssh == "busy" else "ssh-unknown"
        elif gui != "clear":
            reason = "gui-busy" if gui == "busy" else "gui-unknown"
        elif agent is None or agent["state"] == "unknown":
            reason = "rca-unknown"
        elif agent["state"] == "busy":
            # The requesting Shell can still be exiting. Wait only until
            # the original request expires; never refresh its timestamp.
            continue
        if reason:
            handled.add(path)
            stop_receipt([(path, value)], "blocked", reason)
        else:
            ready.append((path, value))
    return ready


def exchange(command):
    """Bounded private IPC. Invalid/absent replies never imply idle."""
    location = control_path()
    if not location or command not in ("idle-status", "idle-freeze", "snapshot-freeze", "verify-frozen", "release",
                                   "browser-open", "browser-close", "browser-status", "browser-freeze"):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2)
            conn.connect(str(location))
            if hasattr(socket, "SO_PEERCRED"):
                _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.getuid():
                    return None
            conn.sendall((command + "\n").encode("ascii"))
            raw = b""
            while not raw.endswith(b"\n") and len(raw) <= 650:
                part = conn.recv(651 - len(raw))
                if not part:
                    return None
                raw += part
            if len(raw) > 650:
                return None
            return raw[:-1].decode("ascii")
    except (OSError, UnicodeError, ValueError):
        return None


def read_agent():
    try:
        state = json.loads(exchange("idle-status"))
        keys = {"attempt_id", "github_run_id", "github_run_attempt",
                "observed_at_ms", "last_activity_ms", "state"}
        if not isinstance(state, dict) or set(state) != keys:
            return None
        now = int(time.time() * 1000)
        last = state["last_activity_ms"]
        if (state["attempt_id"] != os.environ["ATTEMPT_ID"]
                or type(state["github_run_id"]) is not int
                or state["github_run_id"] != int(os.environ["GITHUB_RUN_ID"])
                or type(state["github_run_attempt"]) is not int
                or state["github_run_attempt"] != int(os.environ["GITHUB_RUN_ATTEMPT"])
                or state["state"] not in ("idle", "busy", "unknown")
                or type(state["observed_at_ms"]) is not int
                or not now - 15000 <= state["observed_at_ms"] <= now + 3000
                or (last is not None and (type(last) is not int or last < 0 or last > now + 3000))):
            return None
        return state
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


def known_bootstrap_failure():
    """Only definitive pre-spawn failures may use SSH-only idle policy."""
    if not reviewed_runner() or os.getenv("SESSION_RCA_OUTCOME") != "failure":
        return False
    marker = Path(os.environ["RUNNER_TEMP"]) / "session-rca-known-failed"
    try:
        return private_object(marker, "file", 0o600) and marker.read_bytes() == b"failed\n"
    except OSError:
        return False


def ssh_state(final=False):
    """Detect authenticated OpenSSH sessions including @notty, never bare TCP.

    After ingress shutdown any unclassified sshd child is still uncertain:
    an already accepted pre-auth child could complete authentication.
    """
    try:
        rows = subprocess.run(["ps", "-eo", "user=,comm=,args="],
                              capture_output=True, text=True, check=True, timeout=4).stdout
        authenticated = re.compile(r"^sshd(?:-session)?:\s+" + re.escape(getpass.getuser()) + r"@\S+")
        ambiguous = False
        for row in rows.splitlines():
            fields = row.strip().split(None, 2)
            if len(fields) < 3 or fields[1] not in ("sshd", "sshd-session"):
                continue
            if authenticated.match(fields[2]):
                return "busy"
            if final:
                ambiguous = True
        return "unknown" if ambiguous else "clear"
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return "unknown"


class JournalEvidenceUnavailable(RuntimeError):
    """The current automatic-idle candidate could not read usable SSH evidence."""


def ssh_journal_activity(since_ms, until_ms):
    """Return the latest authenticated current-user SSH event in the current boot."""
    try:
        since = datetime.fromtimestamp(since_ms / 1000, timezone.utc).isoformat()
        until = datetime.fromtimestamp(until_ms / 1000, timezone.utc).isoformat()
        available = subprocess.run(
            ["journalctl", "--system", "--boot", "--lines=1", "--output=json", "--no-pager"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        if available.stderr.strip() or not available.stdout.strip():
            raise JournalEvidenceUnavailable("Current-boot Journal evidence is unavailable")
        probe_record = json.loads(available.stdout.splitlines()[-1])
        if not isinstance(probe_record, dict) or not probe_record.get("_BOOT_ID"):
            raise ValueError("invalid current-boot Journal record")
        result = subprocess.run(
            ["journalctl", "--system", "--boot", "--since", since, "--until", until,
             "--output=json", "--no-pager", "_COMM=sshd", "+", "_COMM=sshd-session"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        if result.stderr.strip():
            raise JournalEvidenceUnavailable("SSH activity journal returned a warning")
        username = getpass.getuser()
        latest = None
        for line in result.stdout.splitlines():
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("invalid journal record")
            if record.get("_COMM") not in ("sshd", "sshd-session"):
                continue
            message = record.get("MESSAGE", "")
            if not isinstance(message, str):
                raise ValueError("invalid SSH journal message")
            is_auth = message.startswith("Accepted ") and f" for {username} from " in message
            is_open = (f"session opened for user {username}(" in message
                       or f"session opened for user {username} by " in message)
            is_close = re.search(
                rf"session closed for user {re.escape(username)}(?:$|[ .,(])", message
            ) is not None
            if not (is_auth or is_open or is_close):
                continue
            timestamp = int(record["__REALTIME_TIMESTAMP"]) // 1000
            if since_ms <= timestamp <= until_ms:
                latest = timestamp if latest is None else max(latest, timestamp)
        return latest
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError, TypeError,
            KeyError, OverflowError, AttributeError):
        # Never leak journal messages or make a read/parse failure look like no activity.
        raise JournalEvidenceUnavailable("SSH activity journal is unavailable") from None


def systemctl(*args):
    return subprocess.run(["sudo", "-n", "systemctl", *args],
                          capture_output=True, check=True, timeout=15)


def stop_ssh_ingress():
    """Stop both service and socket, but only where SSH children survive stop."""
    try:
        mode = subprocess.run(["systemctl", "show", "ssh.service",
                               "--property=KillMode", "--value"],
                              capture_output=True, text=True, check=True, timeout=5).stdout.strip()
        if mode not in ("process", "none"):
            return False
        systemctl("stop", "ssh.socket", "ssh.service")
        listeners = subprocess.run(["ss", "-H", "-ltn", "( sport = :22 )"],
                                   capture_output=True, text=True, check=True, timeout=5).stdout
        return not listeners.strip()
    except (OSError, subprocess.SubprocessError):
        return False


class UnsafeSshIngressError(RuntimeError):
    """The SSH listener cannot be proven restricted or closed."""


def restore_ssh_ingress():
    started = True
    try:
        systemctl("start", "ssh.socket", "ssh.service")
    except (OSError, subprocess.SubprocessError):
        started = False
    # Even a failed start can leave one unit listening. Never keep an
    # unverified listener open just to preserve the Session lifetime.
    try:
        tailnet_ip = subprocess.run(["tailscale", "ip", "-4"],
                                    capture_output=True, text=True, check=True, timeout=5).stdout.strip()
        listeners = subprocess.run(["ss", "-H", "-ltn", "( sport = :22 )"],
                                   capture_output=True, text=True, check=True, timeout=5).stdout
        rows = [row.split() for row in listeners.splitlines()]
        if not rows:
            return False
        if (bool(tailnet_ip) and len(rows) == 1 and len(rows[0]) >= 4
                and rows[0][3] == tailnet_ip + ":22"):
            return started
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        pass
    if stop_ssh_ingress():  # Existing non-killing shutdown and listener readback.
        return False
    raise UnsafeSshIngressError("SSH ingress not confirmed restricted or closed")


def gui_present():
    # The private service root is created before Docker launch, only on fixed Ubuntu.
    return (os.getenv("SESSION_TAILSCALE_HOSTNAME") == "session-ubuntu"
            and (Path(os.getenv("RUNNER_TEMP", "/nonexistent")) / "session-rca" / "browser-gui").exists())


def gui_operation(command):
    if not gui_present():
        return "clear"
    try:
        import sys
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("ubuntu_browser_gui.py")), command],
                                check=True, text=True, capture_output=True, timeout=20)
        state = json.loads(result.stdout)
        if command == "stop":
            return "clear" if state == {"state": "absent"} else "unknown"
        return state if state in ("clear", "busy") else "unknown"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"


def close_browser_access():
    reply = exchange("browser-close")
    # A normal manual close also drains GUI and physically removes its container.
    deadline = time.monotonic() + 40
    while reply in ("closing", "starting", None) and time.monotonic() < deadline:
        time.sleep(.2)
        reply = exchange("browser-status")
    # A failed ingress/close receipt alone is not evidence of normal browser shutdown.
    return reply == "closed"


class IdleRecoveryError(RuntimeError):
    """An aborted idle stop did not restore a required ingress."""


def prepare_idle_stop(ready_ms, now_ms, known_failure, *, snapshot=False):
    """Freeze RCA admissions, stop SSH ingress, then validate both again."""
    idle_ms = idle_timeout_ms()
    freeze_attempted = False
    ssh_touched = False
    gui_touched = False
    journal_checked = False
    with_gui = gui_present()
    success = False
    try:
        if not known_failure:
            # The private Session control owner is this Hold. A lost reply
            # does not prove that the freeze was never applied.
            freeze_attempted = True
            if with_gui:
                # Freeze RCA first, before changing the existing GUI admission.
                # Waiting/disconnected links are not activity. Never close an
                # ingress with an accepted or unclassified GUI connection.
                reply = exchange("browser-freeze")
                if reply == "busy":
                    freeze_attempted = False
                if reply != "ready":
                    return False
                fresh = read_agent()
                if (not fresh or fresh["state"] != "idle"
                        or (not snapshot and now_ms - max(ready_ms, fresh["last_activity_ms"] or ready_ms) < idle_ms)):
                    return False
                gui_touched = True
                if gui_operation("freeze") != "clear":
                    return False
                # Stop new SSH admission before irreversible ingress/browser
                # closure. Busy/unknown SSH preserves the existing GUI link.
                ssh_touched = True
                if not stop_ssh_ingress() or ssh_state(final=True) != "clear":
                    return False
                fresh = read_agent()
                if not fresh or fresh["state"] != "idle" or gui_operation("connection_state") != "clear":
                    return False
                if not snapshot and fixed_ubuntu_runner():
                    activity = ssh_journal_activity(ready_ms, int(time.time() * 1000))
                    journal_checked = True
                    if (activity is not None
                            and int(time.time() * 1000) - max(ready_ms, activity) < idle_ms):
                        return False
                if not close_browser_access():
                    return False
                # The GUI is frozen and the ingress is confirmed closed.
                # Reuse the original RCA clean-close and snapshot fence.
                reply = exchange("snapshot-freeze")
            else:
                reply = exchange("snapshot-freeze" if snapshot else "idle-freeze")
            if reply == "busy" and not with_gui:
                freeze_attempted = False
            if (snapshot or with_gui) and reply == "draining":
                deadline = time.monotonic() + 10
                # The native executor may be completing Browser.close while
                # a poll times out. A lost poll does not undo our freeze.
                while reply in ("draining", None) and time.monotonic() < deadline:
                    time.sleep(0.2)
                    reply = exchange("snapshot-freeze")
            if reply != "ready":
                return False
            fresh = read_agent()
            if (not fresh or fresh["state"] != "idle"
                    or (not snapshot and now_ms - max(ready_ms, fresh["last_activity_ms"] or ready_ms) < idle_ms)):
                return False
        if not ssh_touched:
            ssh_touched = True  # Restore even after a partially successful stop.
            if not stop_ssh_ingress() or ssh_state(final=True) != "clear":
                return False
        if not snapshot and not journal_checked and fixed_ubuntu_runner():
            activity = ssh_journal_activity(ready_ms, int(time.time() * 1000))
            if (activity is not None
                    and int(time.time() * 1000) - max(ready_ms, activity) < idle_ms):
                return False
        if not known_failure:
            fresh = read_agent()
            if (not fresh or fresh["state"] != "idle"
                    or (not snapshot and int(time.time() * 1000) -
                    max(ready_ms, fresh["last_activity_ms"] or ready_ms) < idle_ms)
                    or ((snapshot or with_gui) and exchange("verify-frozen") != "ready")):
                return False
        if with_gui:
            if gui_operation("connection_state") != "clear":
                return False
            # Browser and its ingress are confirmed stopped by RCA; terminate
            # display before declaring the cache-safe normal stop.
            if gui_operation("stop") != "clear":
                return False
        success = True
        return True
    finally:
        if not success:
            failed = []
            unsafe_ssh = False
            if ssh_touched:
                try:
                    if not restore_ssh_ingress():
                        failed.append("SSH")
                except Exception:
                    unsafe_ssh = True
            if gui_touched:
                if gui_operation("release") != "clear":
                    failed.append("GUI")
            if freeze_attempted:
                try:
                    if exchange("release") != "released":
                        failed.append("RCA")
                except Exception:
                    failed.append("RCA")
            if unsafe_ssh:
                suffix = "; RCA release unconfirmed" if "RCA" in failed else ""
                raise UnsafeSshIngressError("SSH ingress not confirmed restricted or closed" + suffix)
            if failed:
                raise IdleRecoveryError(" / ".join(failed))


def hold_until(end_sec, ready_ms):
    """Never extends the absolute deadline captured by the Job's first step."""
    idle_ms = idle_timeout_ms()
    failed = known_bootstrap_failure()
    last_busy_ms = ready_ms
    snapshot_attempted = False
    previous_busy = False
    journal_unavailable = False
    handled = set()
    while time.time() < end_sec:
        now_ms = int(time.time() * 1000)
        agent = {"state": "idle", "last_activity_ms": None} if failed else read_agent()
        ssh = ssh_state()
        gui = gui_operation("connection_state")
        observed_busy = (agent is None or agent["state"] != "idle"
                         or ssh != "clear" or gui != "clear")
        if observed_busy or previous_busy:
            # Start the full quiet window at the first observation that all
            # existing activity signals have returned to clear.
            last_busy_ms = now_ms
        previous_busy = observed_busy
        # Reserve a bounded portion of the existing hard lifetime for a
        # normal close and save. Never cut short active Shell/SSH/MCP work.
        snapshot_due = (not snapshot_attempted and not failed and agent is not None and ssh == "clear" and gui == "clear"
                and os.getenv("SESSION_BROWSER_CACHE_READY") == "1"
                and os.getenv("SESSION_TAILSCALE_HOSTNAME") == "session-ubuntu"
                and 20 <= end_sec - time.time() <= 60
                and (Path(os.environ["RUNNER_TEMP"]) / "session-rca" / "browser-data" / "browser-profile").is_dir())
        idle_due = (agent is not None and agent["state"] == "idle" and ssh == "clear" and gui == "clear"
                    and now_ms - max(ready_ms, last_busy_ms, agent["last_activity_ms"] or ready_ms) >= idle_ms)
        if idle_due and fixed_ubuntu_runner():
            try:
                activity = ssh_journal_activity(max(ready_ms, last_busy_ms), now_ms)
            except JournalEvidenceUnavailable:
                idle_due = False
                if not journal_unavailable:
                    print("::warning::Session idle-stop journal evidence unavailable; retrying", flush=True)
                    journal_unavailable = True
            else:
                if journal_unavailable:
                    print("Session idle-stop journal evidence recovered", flush=True)
                    journal_unavailable = False
                if activity is not None:
                    last_busy_ms = max(last_busy_ms, activity)
                    idle_due = (now_ms - max(ready_ms, last_busy_ms,
                                              agent["last_activity_ms"] or ready_ms) >= idle_ms)
        requests = []
        try:
            requests = ready_stop_requests(handled, end_sec, agent, ssh, gui)
            if requests:
                # Consume before attempting the freeze; even a receipt write
                # failure cannot cause a later retry of this request.
                handled.update(path for path, _ in requests)
                if not stop_receipt(requests, "checking"):
                    stop_receipt(requests, "blocked", "receipt-unconfirmed")
                    requests = []
        except (OSError, ValueError):
            print("::warning::Normal stop request receipt unconfirmed; no request executed", flush=True)
            requests = []
        if requests or idle_due or snapshot_due:
            journal_deferred = False
            try:
                if requests:
                    if prepare_idle_stop(ready_ms, now_ms, failed, snapshot=True):
                        stop_receipt(requests, "stopping")
                        return "requested"
                    stop_receipt(requests, "blocked", "freeze-unconfirmed")
                elif idle_due:
                    if prepare_idle_stop(max(ready_ms, last_busy_ms), now_ms, failed):
                        return "idle"
                else:
                    snapshot_attempted = True
                    if prepare_idle_stop(ready_ms, now_ms, False, snapshot=True):
                        return "snapshot"
            except UnsafeSshIngressError as error:
                if requests:
                    stop_receipt(requests, "blocked", "recovery-unconfirmed")
                # Security boundary takes precedence over the remaining lifetime.
                print(f"::error::{error}; normal job cleanup follows", flush=True)
                raise
            except JournalEvidenceUnavailable:
                journal_deferred = True
                if not journal_unavailable:
                    print("::warning::Session idle-stop journal evidence unavailable; retrying", flush=True)
                    journal_unavailable = True
            except IdleRecoveryError as error:
                if requests:
                    stop_receipt(requests, "blocked", "recovery-unconfirmed")
                # Do not end a potentially active Session early or try further
                # idle freezes with uncertain ingress state. Surface the
                # failure now and mark the Hold failed at its original deadline.
                print(f"::error::Session idle stop recovery unconfirmed: {error}", flush=True)
                while time.time() < end_sec:
                    time.sleep(min(10, max(0, end_sec - time.time())))
                raise
            except Exception:
                if requests:
                    stop_receipt(requests, "blocked", "freeze-unconfirmed")
                # Unknown local state is not evidence for early stop.
            if not journal_deferred:
                last_busy_ms = int(time.time() * 1000)
        time.sleep(min(10, max(0, end_sec - time.time())))
    return "deadline"


if __name__ == "__main__":
    # Existing authorized RCA Shell returns only the current access status
    # and verified temporary locator. Never start a tunnel directly.
    import sys
    if len(sys.argv) == 3 and sys.argv[1] in ("request-stop", "stop-status"):
        try:
            result = (submit_stop(sys.argv[2]) if sys.argv[1] == "request-stop"
                      else read_stop_request(stop_request_path(sys.argv[2])))
        except (OSError, ValueError):
            result = None
        if result is None:
            raise SystemExit("Normal stop request/status unavailable; reconcile the same request ID")
        print(json.dumps({"request_id": sys.argv[2], "state": result["state"], "reason": result["reason"]}))
        raise SystemExit(0)
    if len(sys.argv) != 2 or sys.argv[1] not in ("browser-open", "browser-close", "browser-status"):
        raise SystemExit("expected browser-open, browser-close, browser-status, request-stop ID or stop-status ID")
    answer = exchange(sys.argv[1])
    if answer is None:
        raise SystemExit("Browser access outcome unknown; reconcile with browser-status")
    print(answer)
