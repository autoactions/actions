"""Exercise password SSH authentication and PAM journal visibility on an isolated Runner."""
import json
import os
from pathlib import Path
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from unittest import mock


def run(args, *, input_text=None, check=True, timeout=15, capture=True):
    return subprocess.run(
        args, input=input_text, check=check, timeout=timeout,
        text=True, capture_output=capture,
    )


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.geteuid() == 0:
        raise SystemExit("This smoke test runs only as the unprivileged GitHub-hosted Runner user")

    unit = "spec187-sshd-" + uuid.uuid4().hex[:12]
    username = "spec187" + uuid.uuid4().hex[:10]
    password = secrets.token_urlsafe(24)
    created_user = False
    unit_started = False
    with tempfile.TemporaryDirectory(prefix="spec187-ssh-") as root:
        root = Path(root)
        key = root / "hostkey"
        config = root / "sshd_config"
        askpass = root / "askpass"
        home = root / "home"
        home.mkdir(mode=0o700)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        try:
            run(["sudo", "-n", "useradd", "--system", "--no-create-home", "--home-dir", str(home),
                 "--shell", "/bin/bash", username])
            created_user = True
            run(["sudo", "-n", "chpasswd"], input_text=f"{username}:{password}\n")
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)])

            config.write_text("\n".join((
                f"Port {port}",
                "ListenAddress 127.0.0.1",
                f"HostKey {key}",
                f"PidFile {root / 'sshd.pid'}",
                "UsePAM yes",
                "PasswordAuthentication yes",
                "KbdInteractiveAuthentication no",
                "AuthenticationMethods password",
                "PubkeyAuthentication no",
                "AuthorizedKeysFile none",
                "PermitRootLogin no",
                "StrictModes no",
                "LogLevel INFO",
                f"AllowUsers {username}",
                "",
            )), encoding="ascii")
            run(["sudo", "-n", "/usr/sbin/sshd", "-t", "-f", str(config)])
            run(["sudo", "-n", "systemd-run", "--quiet", "--no-block", "--collect",
                 "--unit=" + unit, "/usr/sbin/sshd", "-D", "-e",
                 "-f", str(config)])
            unit_started = True

            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("isolated sshd did not become ready")

            askpass.write_text("#!/bin/sh\nprintf '%s\\n' " + shlex.quote(password) + "\n", encoding="ascii")
            askpass.chmod(0o700)
            started_at = time.time() - 1
            run(["setsid", "-w", "env", "SSH_ASKPASS=" + str(askpass),
                 "SSH_ASKPASS_REQUIRE=force", "DISPLAY=:0", "ssh",
                 "-p", str(port), "-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1",
                 "-o", "PreferredAuthentications=password", "-o", "PubkeyAuthentication=no",
                 "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                 f"{username}@127.0.0.1", "true"], timeout=10)
            run(["sudo", "-n", "systemctl", "stop", unit], timeout=10)
            state = run(["sudo", "-n", "systemctl", "is-active", unit], check=False, timeout=10)
            if state.stdout.strip() not in ("inactive", "failed", "unknown", ""):
                raise RuntimeError("isolated SSH ingress did not stop before the final Journal read")
            closed_at_ms = int(time.time() * 1000)

            # Read immediately after SSH exits, as the final idle-stop check does.
            # Measure the availability probe plus bounded Hold query together.
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
            import session_idle
            query_started = time.monotonic()
            with mock.patch.object(session_idle.getpass, "getuser", return_value=username):
                activity = session_idle.ssh_journal_activity(
                    int(started_at * 1000), closed_at_ms)
            query_ms = (time.monotonic() - query_started) * 1000

            # Confirm the same immediate window contains the real auth/PAM records.
            raw = run(["journalctl", "--system", "--boot", "--since", "@" + str(started_at),
                       "--until", "@" + str(time.time() + 1), "--output=json", "--no-pager"], timeout=10)
            records = [json.loads(line) for line in raw.stdout.splitlines() if line.strip()]
            accepted = []
            opened = []
            closed = []
            for record in records:
                message = record.get("MESSAGE", "")
                source = (record.get("_COMM", "") in ("sshd", "sshd-session")
                          or record.get("SYSLOG_IDENTIFIER") == "sshd")
                if not source:
                    continue
                if f"Accepted password for {username} from 127.0.0.1 " in message:
                    accepted.append(record)
                if "session opened for user " + username in message:
                    opened.append(record)
                if "session closed for user " + username in message:
                    closed.append(record)

            if not accepted or not opened or not closed:
                raise RuntimeError(
                    "Runner-visible SSH journal did not contain password acceptance and PAM open/close events"
                )
            closed_at = max(int(record["__REALTIME_TIMESTAMP"]) // 1000 for record in closed)
            prior_activity = max(
                int(record["__REALTIME_TIMESTAMP"]) // 1000
                for record in accepted + opened
            )
            if closed_at < prior_activity or activity != closed_at:
                raise RuntimeError(
                    "Hold final Journal read did not return the latest PAM close timestamp "
                    f"(activity={activity}, close={closed_at}, query_ms={query_ms:.1f})"
                )
            print("isolated password SSH: PASS")
            print("unprivileged current-user journal read: PASS")
            print("immediate post-close Hold timestamp matches PAM close event: PASS")
            print(f"bounded Journal availability probe and SSH query: {query_ms:.1f} ms")
        finally:
            if unit_started:
                run(["sudo", "-n", "systemctl", "stop", unit], check=False, timeout=10)
                run(["sudo", "-n", "systemctl", "reset-failed", unit], check=False, timeout=10)
                state = run(["sudo", "-n", "systemctl", "is-active", unit], check=False, timeout=10)
                if state.stdout.strip() not in ("inactive", "failed", "unknown", ""):
                    raise RuntimeError("isolated sshd unit remained active after cleanup")
            if created_user:
                run(["sudo", "-n", "pkill", "-KILL", "-u", username], check=False, timeout=10)
                deleted = run(["sudo", "-n", "userdel", "--force", username],
                              check=False, timeout=10)
                if run(["getent", "passwd", username], check=False).stdout.strip():
                    reason = deleted.stderr.strip() or f"userdel exit status {deleted.returncode}"
                    raise RuntimeError(f"temporary SSH account cleanup failed ({reason})")


if __name__ == "__main__":
    main()
