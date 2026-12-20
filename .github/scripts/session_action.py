#!/usr/bin/env python3
"""GitHub Session lifecycle and signed Ready/Tunnel operations."""
import json
import urllib.error
import os
import pathlib
import re
import stat
import sys
import time
import urllib.request

import github_action as action

MAX_MINUTES = 300


def signed_status_payload(attempt, stage):
    payload = {"attemptId": attempt}
    if stage != "ready":
        return payload
    # This is the exact job-snapshotted effective duration, not a caller
    # override. The signed physical Ready is the first/only D1 freeze.
    if os.getenv("GITHUB_WORKFLOW") in ("ubuntu", "windows", "code-server", "chrome"):
        payload["durationMinutes"] = session_duration_minutes()
    if os.getenv("GITHUB_WORKFLOW") in ("ubuntu", "windows", "code-server", "chrome", "openlist"):
        payload["deadlineAt"] = session_deadline() * 1000
    # The tunnel script is the sole source; never take a caller input or
    # synthesize a public URL. Tailnet-only Sessions have no such file.
    temp = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    locator = temp / "session-tunnel-url"
    if locator.is_symlink():
        raise action.SafeProtocolError("session_locator_invalid")
    if locator.exists():
        if not locator.is_file() or locator.stat().st_size > 180:
            raise action.SafeProtocolError("session_locator_invalid")
        value = locator.read_text(encoding="ascii").strip()
        from session_tunnel import credential_origin
        if value != credential_origin(temp / "session-tunnel-credentials", os.getenv("GITHUB_WORKFLOW", "")):
            raise action.SafeProtocolError("session_locator_invalid")
        payload["sessionUrl"] = value
    return payload


def assert_ready():
    action.assert_status("ready", signed_status_payload)


def prepare_tunnel_credentials():
    """Read only the connector credential for the current claimed Session."""
    service = os.getenv("GITHUB_WORKFLOW", "")
    if service not in ("chrome", "code-server", "openlist"):
        raise action.SafeProtocolError("tunnel_service_invalid")
    attempt, audience, claim = action.configuration()
    duration = session_duration_minutes()
    if session_deadline() <= time.time():
        raise action.SafeProtocolError("tunnel_session_expired")
    target = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / "session-tunnel-credentials"
    if os.path.lexists(target):
        raise action.SafeProtocolError("tunnel_credentials_already_prepared")
    request = urllib.request.Request(
        claim[:-len("/claim")] + "/tunnel", method="POST",
        data=json.dumps({"attemptId": attempt, "durationMinutes": duration}).encode("ascii"),
        headers={"Authorization": "Bearer " + action.github_token(audience),
                 "Content-Type": "application/json"},
    )
    try:
        with action.OPENER.open(request, timeout=25) as response:
            raw = response.read(16385)
            if response.status != 200 or len(raw) > 16384:
                raise ValueError("invalid response")
        data = json.loads(raw)
        if type(data) is not dict or set(data) != {"result", "origin", "token"} or data["result"] != "tunnel_credentials":
            raise ValueError("invalid response")
        origin, token = data["origin"], data["token"]
        from session_tunnel import valid_origin
        if (not valid_origin(origin, service) or
                not isinstance(token, str) or not 1 <= len(token) <= 8192 or
                not token.isascii() or any(ord(c) <= 32 or ord(c) >= 127 for c in token)):
            raise ValueError("invalid credential")
    except urllib.error.HTTPError as failure:
        code = failure.code
        try:
            reason = json.loads(failure.read(257)).get("result", "")
            if not isinstance(reason, str) or not re.fullmatch(
                    r"tunnel_(?:access_denied|unconfigured|physical_unconfirmed|missing|conflict|configuration_mismatch|list_(?:rate_limited|unavailable|denied|failed|invalid|incomplete)|token_(?:rate_limited|unavailable|denied|failed|invalid))", reason):
                reason = ""
        except Exception:
            reason = ""
        finally:
            failure.close()
        raise action.SafeProtocolError(reason or "tunnel_request_http_" + str(code)) from None
    except Exception:
        raise action.SafeProtocolError("tunnel_credential_unavailable") from None
    if session_deadline() <= time.time():
        raise action.SafeProtocolError("tunnel_session_expired")
    target.mkdir(mode=0o700)
    try:
        for name, value in (("token", token), ("origin", origin)):
            fd = os.open(target / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                         getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as output:
                output.write(value + "\n")
    except Exception:
        for name in ("token", "origin"):
            (target / name).unlink(missing_ok=True)
        target.rmdir()
        raise action.SafeProtocolError("tunnel_credential_file_failed") from None
    print("Named Tunnel connector credential prepared")

def start_file():
    temp = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve()
    return temp / "session-action-start"


def recorded_start():
    # The workflow's first step stamps the start BEFORE checkout and setup;
    # never allow a later step to reset or extend the Session deadline.
    location = start_file()
    if location.is_symlink() or not location.is_file():
        raise ValueError("missing job start timestamp")
    raw = location.read_text(encoding="ascii").strip()
    if not raw.isdecimal() or len(raw) > 11:
        raise ValueError("invalid job start timestamp")
    started = int(raw)
    now = int(time.time())
    if started <= 0 or started < now - 360 * 60 or started > now + 30:
        raise ValueError("session start timestamp invalid")
    return started


def session_duration_minutes():
    """Validate the job-snapshotted effective duration before opening access."""
    raw = os.getenv("DURATION_MINUTES", "")
    if not raw.isdecimal() or len(raw) > 3:
        raise ValueError("invalid session duration")
    minutes = int(raw)
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError("invalid session duration")
    return minutes


def start():
    # Validate the first-step marker and the effective duration before Claim.
    recorded_start()
    session_duration_minutes()
    if os.getenv("GITHUB_WORKFLOW") in ("ubuntu", "chrome"):
        from session_idle import idle_timeout_ms
        idle_timeout_ms()  # Reject invalid repository settings before Claim.

    if os.getenv("GITHUB_WORKFLOW") == "ubuntu":
        choice = os.getenv("SESSION_BROWSER_PROFILE_DIRECTORY", "")
        if choice:
            from session_browser_cache import valid_profile_directory
            if os.getenv("SESSION_TAILSCALE_HOSTNAME") != "session-ubuntu" or not valid_profile_directory(choice):
                raise action.SafeProtocolError("invalid_fixed_ubuntu_profile_directory")


def mark_ready():
    # Only Ubuntu's signed Ready establishes the idle clock. Windows is unchanged.
    if os.getenv("GITHUB_WORKFLOW") != "ubuntu":
        return
    marker = start_file().with_name("session-action-ready")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(marker, flags, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(str(int(time.time())) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def ready_timestamp():
    marker = start_file().with_name("session-action-ready")
    try:
        st = marker.lstat()
        if not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and
                st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o600):
            return None
        text = marker.read_text(encoding="ascii").strip()
        stamp = int(text) if text.isdecimal() and len(text) <= 11 else 0
        return stamp if recorded_start() <= stamp <= int(time.time()) + 3 else None
    except (OSError, ValueError, UnicodeError):
        return None


def session_deadline():
    return recorded_start() + 60 * session_duration_minutes()


def hold():
    end = session_deadline()
    print("Session bounded hold started; GitHub Job timeout remains authoritative")
    if os.getenv("GITHUB_WORKFLOW") == "chrome":
        if not action.reviewed_runner("chrome"):
            raise ValueError("unreviewed Chrome Session")
        from session_chrome import hold as chrome_hold
        from session_idle import idle_timeout_ms
        chrome_hold(end, idle_timeout_ms() / 1000)
        return
    if os.getenv("GITHUB_WORKFLOW") == "ubuntu":
        from session_idle import hold_until
        ready = ready_timestamp()
        if action.reviewed_runner() and ready is not None:
            outcome = hold_until(end, ready * 1000)
            if outcome in ("idle", "snapshot", "requested"):
                print(f"Ubuntu Session confirmed normal stop ({outcome}); normal cleanup follows")
                return
    while time.time() < end:
        time.sleep(min(10, max(0, end - time.time())))
    print("Session lifetime reached; shutting down")


def main():
    try:
        if len(sys.argv) != 2:
            raise ValueError("expected start, ready, hold, or tunnel")
        mode = sys.argv[1]
        if mode == "start":
            start()
        elif mode == "ready":
            assert_ready()
            mark_ready()
        elif mode == "hold":
            hold()
        elif mode == "tunnel":
            prepare_tunnel_credentials()
        else:
            raise ValueError("invalid operation")
    except action.SafeProtocolError as failure:
        # action.SafeProtocolError carries only constant stages and numeric HTTP codes.
        # Never echo the URL, JWT, credential, server body or traceback.
        print("Session Action protocol step failed: " +
              (sys.argv[1] if len(sys.argv) > 1 else "invalid") +
              " (" + str(failure) + ")", file=sys.stderr)
        raise SystemExit(1)
    except Exception:
        print("Session Action protocol step failed: " +
              (sys.argv[1] if len(sys.argv) > 1 else "invalid"), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
