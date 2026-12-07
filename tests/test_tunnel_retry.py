"""Exercise the real shared launch script without making external requests."""
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/start-tunnel.sh"


@unittest.skipUnless(os.name == "posix", "Bash Tunnel shell tests require a POSIX Runner")
class TunnelRetryTests(unittest.TestCase):
    def invoke(self, outcomes, service="chrome", remaining=None, cancel=False, response="valid", real_gate=False, late_ready=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            # This stand-in uses the pinned upstream error text and exit code,
            # and the production script still owns the child/PID lifecycle.
            fixture = root / "fixture"
            fixture.write_text("""#!/usr/bin/env python3
import os, sys, time
from pathlib import Path
r = Path(os.environ["RUNNER_TEMP"])
if "--version" in sys.argv:
    print("cloudflared version 2026.10.3")
elif "--help" in sys.argv:
    print("--allowed-mail")
else:
    p = r / "calls"
    n = int(p.read_text()) if p.exists() else 0
    p.write_text(str(n+1))
    with (r / "args").open("a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
    outcome = os.environ["OUTCOMES"].split(",")[n]
    if outcome == "ready":
        print("https://fixture.trycloudflare.com", flush=True)
        print("Registered tunnel connection", flush=True)
        if os.environ["SESSION_SERVICE"] == "ubuntu-browser":
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if (r / "session-tunnel-url").exists():
                    (r / "published-url").write_text((r / "session-tunnel-url").read_text())
                    break
                time.sleep(.02)
        else:
            time.sleep(1.0)
    elif outcome == "allocated":
        print("https://fixture.trycloudflare.com", flush=True)
        print("quick tunnel provisioning failed with status 429", flush=True)
        sys.exit(1)
    elif outcome == "connected":
        print("Registered tunnel connection", flush=True)
        print("quick tunnel provisioning failed with status 429", flush=True)
        sys.exit(1)
    elif outcome == "access":
        print("HTTP request failed status 429", flush=True)
        sys.exit(1)
    elif outcome == "unknown":
        print("network error: connection reset", flush=True)
        sys.exit(1)
    elif outcome == "signal":
        print("quick tunnel provisioning failed with status 429", flush=True)
        sys.exit(143)
    else:
        print("quick tunnel provisioning failed with status 429", flush=True)
        sys.exit(1)
""")
            fixture.chmod(0o755)
            stubs = {
                "curl": """#!/usr/bin/env bash
set -eu
case "${*: -1}" in
  *cloudflared-linux-amd64|*/cloudflared)
    cp "$RUNNER_TEMP/fixture" "$RUNNER_TEMP/cloudflared"
    exit 0 ;;
  */api/public/settings)
    case "$FIXTURE_RESPONSE" in
      html) printf '<html>not an API</html>'; exit 0 ;;
      error) printf '{"code":500,"data":{}}'; exit 0 ;;
      missing_data) printf '{"code":200}'; exit 0 ;;
      denied) exit 22 ;;
    esac
    printf '%s' '{"code":200,"data":{}}'
    exit 0 ;;
esac
if [[ "$LATE_READY" == 1 && " $* " == *" --dump-header "* && ! -f "$RUNNER_TEMP/late-probe" ]]; then
  touch "$RUNNER_TEMP/late-probe"
  printf 000
  printf 'Quick Tunnel probe GET: curl_exit=6 HTTP=000 elapsed=0.02s\\n' >&2
  exit 6
fi
if [[ "$SESSION_SERVICE" != openlist ]] && [[ " $* " != *" --dump-header "* ]]; then
  printf 401
  exit 0
fi
while (( $# )); do
  if [[ "$1" == --dump-header ]]; then
    if [[ "$FIXTURE_RESPONSE" == wrong_location ]]; then
      printf 'Location: https://other.example/authorize?fixture\n' > "$2"
      printf 302
      exit 0
    elif [[ "$FIXTURE_RESPONSE" == unprotected ]]; then
      : > "$2"
      printf 200
      exit 0
    fi
    if [[ "$SESSION_SERVICE" != openlist ]]; then
      printf 'Location: /_session/login\\r\\n' > "$2"
    else
      printf 'Location: https://login.trycloudflare.com/authorize?fixture\\r\\n' > "$2"
    fi
    break
  fi
  shift
done
printf 302
""",
                "python3": """#!/bin/sh
case "$1" in
  */web_session_gate.py)
    if [ "$2" = managed-serve ]; then
      if [ "$REAL_GATE" = 1 ]; then exec /usr/bin/python3 "$@"; fi
      mkdir "$RUNNER_TEMP/web-session-gate"
      printf '23456' > "$RUNNER_TEMP/web-session-gate/port"
      touch "$RUNNER_TEMP/web-session-gate/ready"
      exec /bin/sleep 60
    fi
    exit 0 ;;
esac
exec /usr/bin/python3 "$@"
""",
                "sha256sum": "#!/bin/sh\ncat >/dev/null\n",
                "sleep": """#!/bin/sh
if [ "${1%.*}" != "" ] && [ "${1%.*}" -ge 15 ]; then
  printf '%s\\n' "$1" >> "$RUNNER_TEMP/backoffs"
  if [ "$CANCEL" = 1 ]; then kill -TERM "$PPID"; exit 143; fi
fi
/bin/sleep 0.06
""",
            }
            for name, content in stubs.items():
                path = bin_dir / name
                path.write_text(content)
                path.chmod(0o755)
            # Advance only the test shell clock after an allocated locator has
            # failed its first public probe; no real 135-second wait.
            clock = root / "clock.bash"
            clock.write_text("""if [[ "$LATE_READY" == 1 && $0 == */start-tunnel.sh ]]; then
    set -T
    trap 'if [[ $BASH_SUBSHELL == 0 && -f "$RUNNER_TEMP/late-probe" && ! -f "$RUNNER_TEMP/clock-advanced" ]]; then SECONDS=135; : > "$RUNNER_TEMP/clock-advanced"; fi' DEBUG
fi
""")
            env = dict(os.environ, BASH_ENV=str(clock), LATE_READY=str(int(late_ready)), PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                       RUNNER_TEMP=tmp, GITHUB_STEP_SUMMARY=str(root / "summary"),
                       SESSION_SERVICE=service, SESSION_BROWSER_GUI_PORT="12345",
                       OUTCOMES=",".join(outcomes),
                       CANCEL=str(int(cancel)), FIXTURE_RESPONSE=response, REAL_GATE=str(int(real_gate)),
                       ATTEMPT_ID="123e4567-e89b-42d3-a456-426614174000", GITHUB_RUN_ID="42",
                       GITHUB_RUN_ATTEMPT="1", SESSION_BROWSER_PARENT_DEADLINE=str(int(time.time())+(remaining if service == "ubuntu-browser" and remaining is not None else 300)))
            env.pop("DURATION_MINUTES", None)
            if remaining is not None and service != "ubuntu-browser":
                env["DURATION_MINUTES"] = "1"
                (root / "session-action-start").write_text(str(int(time.time()) - 60 + remaining))
            # A previous launch's locator must not become Ready on a failure.
            (root / "session-tunnel-url").write_text("https://old.trycloudflare.com\n")
            proc = subprocess.Popen(["bash", str(SCRIPT)], env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, start_new_session=True)
            try:
                stdout, stderr = proc.communicate(timeout=15)
                if service == "ubuntu-browser":
                    for name in ("session-tunnel-url", "session-tunnel-url.tmp", "session-tunnel.pid"):
                        self.assertFalse((root / name).exists(), name)
                if real_gate:
                    self.assertFalse((root / "web-session-gate" / "ready").exists(),
                                     "managed Gate still Ready after launch script exited")
                    gate_port = int((root / "web-session-gate" / "port").read_text())
                    with self.assertRaises(OSError):
                        socket.create_connection(("127.0.0.1", gate_port), timeout=.5)
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                if proc.poll() is None:
                    proc.wait(timeout=3)
            def read(name):
                p = root / name
                return p.read_text() if p.exists() else ""
            return (proc.returncode, int(read("calls") or "0"),
                    [int(s) for s in read("backoffs").splitlines()],
                    read("published-url") or read("session-tunnel-url"), read("args"), stdout + stderr,
                    (root / "session-tunnel.pid").exists())

    def test_429_then_success_for_all_four_entrypoints(self):
        for service in ("chrome", "code-server", "openlist", "ubuntu-browser"):
            with self.subTest(service=service):
                code, calls, delays, url, args, output, _ = self.invoke(["429", "ready"], service)
                self.assertEqual(code, 0, output)
                self.assertEqual(calls, 2)
                self.assertEqual(len(delays), 1)
                self.assertIn(delays[0], range(15, 18))
                self.assertEqual(url, "https://fixture.trycloudflare.com\n")
                self.assertNotIn("--allowed-mail", args)
                # The manual ingress has a bounded drain coordinated with RCA's
                # dedicated service stop grace. Other entrypoints stay unchanged.
                if service == "ubuntu-browser":
                    self.assertIn("--grace-period 2s", args)
                else:
                    self.assertNotIn("--grace-period", args)
                self.assertIn("http://127.0.0.1:" + {"chrome":"8081","code-server":"8081",
                              "openlist":"5244","ubuntu-browser":"23456"}[service], args)

    def test_native_curl_diagnostics_keep_response_separate(self):
        script = SCRIPT.read_text()
        start = script.index("probe_http() {")
        end = script.index("wait_ready() {", start)
        result = subprocess.run(["bash", "-c", script[start:end] +
                                 "probe_http GET '%{http_code}' --max-time 1 file:///dev/null"],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "000")
        self.assertRegex(result.stderr, r"Quick Tunnel probe GET: curl_exit=0 HTTP=000 elapsed=[0-9.]+s")

    def test_two_429_then_late_ready_within_extended_budget(self):
        code, calls, delays, url, _, output, _ = self.invoke(
            ["429", "429", "ready"], "ubuntu-browser", late_ready=True)
        self.assertEqual(code, 0, output)
        self.assertEqual(calls, 3)
        self.assertEqual(len(delays), 2)
        self.assertEqual(url, "https://fixture.trycloudflare.com\n")
        self.assertIn("curl_exit=6", output)

    def test_ubuntu_parent_budget_prevents_retry(self):
        code, calls, delays, url, _, output, pid = self.invoke(
            ["429"], "ubuntu-browser", remaining=8)
        self.assertNotEqual(code, 0, output)
        self.assertEqual(calls, 1)
        self.assertFalse(delays or url or pid)
        self.assertIn("insufficient startup budget", output)

    def test_repeated_429_is_bounded_and_cleans_pid(self):
        code, calls, delays, url, _, output, pid = self.invoke(["429"] * 3)
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, 3)
        self.assertEqual(len(delays), 2)
        self.assertIn(delays[1], range(30, 33))
        self.assertIn("attempts exhausted", output)
        self.assertFalse(url or pid)

    @unittest.skipUnless(Path("/usr/sbin/nginx").is_file(), "Nginx required")
    def test_ubuntu_repeated_429_terminates_real_gate_before_exit(self):
        code, calls, delays, url, _, output, pid = self.invoke(["429"] * 3, "ubuntu-browser", real_gate=True)
        self.assertNotEqual(code, 0, output)
        self.assertEqual(calls, 3)
        self.assertEqual(len(delays), 2)
        self.assertFalse(url or pid)
        self.assertIn("attempts exhausted", output)
        self.assertEqual(output.count("provisioning_429"), 3)

    @unittest.skipUnless(Path("/usr/sbin/nginx").is_file(), "Nginx required")
    def test_ubuntu_cancel_during_backoff_terminates_real_gate(self):
        code, calls, delays, url, _, output, pid = self.invoke(["429"], "ubuntu-browser", cancel=True, real_gate=True)
        self.assertEqual(code, 143, output)
        self.assertEqual(calls, 1)
        self.assertEqual(len(delays), 1)
        self.assertFalse(url or pid)

    def test_only_explicit_unallocated_creation_rejection_can_retry(self):
        for outcome in ("allocated", "connected", "access", "unknown", "signal"):
            with self.subTest(outcome=outcome):
                code, calls, delays, url, _, output, pid = self.invoke([outcome])
                self.assertNotEqual(code, 0, output)
                self.assertEqual(calls, 1)
                self.assertFalse(delays or url or pid)

    def test_insufficient_job_budget_does_not_retry(self):
        code, calls, delays, url, _, output, _ = self.invoke(["429"], remaining=8)
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, 1)
        self.assertFalse(delays or url)
        self.assertIn("insufficient startup budget", output)

    def test_cancel_during_backoff_never_restarts_child(self):
        code, calls, delays, url, _, _, pid = self.invoke(["429"], cancel=True)
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, 1)
        self.assertEqual(len(delays), 1)
        self.assertFalse(url or pid)

    def test_success_does_not_retry(self):
        code, calls, delays, url, _, output, _ = self.invoke(["ready"])
        self.assertEqual(code, 0, output)
        self.assertEqual(calls, 1)
        self.assertFalse(delays)
        self.assertEqual(url, "https://fixture.trycloudflare.com\n")

    def test_invalid_public_api_never_publishes_ready(self):
        for response in ("html", "error", "missing_data", "denied"):
            with self.subTest(response=response):
                code, calls, delays, url, _, output, pid = self.invoke(
                    ["ready"], "openlist", response=response)
                self.assertNotEqual(code, 0, output)
                self.assertEqual(calls, 1)
                self.assertFalse(delays or url or pid)

    def test_protected_ready_requires_expected_auth_redirect(self):
        for service in ("chrome", "code-server"):
            for response in ("wrong_location", "unprotected"):
                with self.subTest(service=service,response=response):
                    code, calls, delays, url, _, output, pid = self.invoke(
                        ["ready"], service, response=response)
                    self.assertNotEqual(code, 0, output)
                    self.assertEqual(calls, 1)
                    self.assertFalse(delays or url or pid)
