"""Exercise the actual Named Tunnel launch and failure cleanup offline."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/start-tunnel.sh"


@unittest.skipUnless(os.name == "posix", "Bash Session launch requires POSIX")
class TunnelStartTests(unittest.TestCase):
    def invoke(self, service, mode="ready"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            creds = root / "session-tunnel-credentials"
            creds.mkdir(mode=0o700)
            origin = "https://" + ("ubuntu" if service == "ubuntu-browser" else service) + ".sessions.example.invalid"
            for name, value in (("origin", origin), ("token", "fixture-connector-token")):
                path = creds / name
                path.write_text(value + "\n")
                path.chmod(0o600)
            if mode == "missing":
                (creds / "token").unlink()
            bindir = root / "bin"
            bindir.mkdir()
            fixture = root / "fixture"
            fixture.write_text("""#!/usr/bin/env python3
import os,sys,time
from pathlib import Path
r=Path(os.environ["RUNNER_TEMP"])
if "--version" in sys.argv:
    print("cloudflared version 2026.10.3")
    raise SystemExit(0)
with (r/"args").open("a") as out: out.write(" ".join(sys.argv[1:])+"\\n")
assert "run" in sys.argv and "--token-file" in sys.argv
assert Path(sys.argv[sys.argv.index("--token-file")+1]).read_text().strip()=="fixture-connector-token"
assert "--url" not in sys.argv and "--token" not in sys.argv
mode=os.environ["MODE"]
if mode=="exit":
    print("ERR connection reset",flush=True);raise SystemExit(1)
if mode!="unregistered":
    print("Registered tunnel connection",flush=True)
if os.environ["SESSION_SERVICE"]=="ubuntu-browser":
    end=time.monotonic()+2
    while time.monotonic()<end:
        if (r/"session-tunnel-url").exists():
            (r/"published").write_text((r/"session-tunnel-url").read_text());break
        time.sleep(.02)
else:
    time.sleep(2)
""")
            fixture.chmod(0o755)
            stubs = {
                "curl": """#!/usr/bin/env bash
case "${*: -1}" in
  *cloudflared-linux-amd64|*/cloudflared) cp "$RUNNER_TEMP/fixture" "$RUNNER_TEMP/cloudflared"; exit ;;
esac
if [[ "$MODE" == wrong_auth ]]; then printf 200; else printf 401; fi
""",
                "sha256sum": "#!/bin/sh\ncat >/dev/null\n",
                "sleep": "#!/bin/sh\n/bin/sleep .06\n",
                "python3": """#!/bin/sh
case "$1:$2" in
  */web_session_gate.py:managed-serve)
    mkdir "$RUNNER_TEMP/web-session-gate"
    printf '8081' > "$RUNNER_TEMP/web-session-gate/port"
    touch "$RUNNER_TEMP/web-session-gate/ready"
    exec /bin/sleep 30 ;;
  */web_session_gate.py:check-public|*/session_tunnel.py:check-openlist)
    if [ "$MODE" = wrong_instance ]; then exit 1; fi
    exit 0 ;;
  */web_session_gate.py:*) exit 0 ;;
esac
exec /usr/bin/python3 "$@"
""",
            }
            for name, script in stubs.items():
                path = bindir / name
                path.write_text(script)
                path.chmod(0o755)
            env = dict(os.environ, PATH=str(bindir)+os.pathsep+os.environ["PATH"],
                       RUNNER_TEMP=tmp, SESSION_SERVICE=service, MODE=mode,
                       GITHUB_STEP_SUMMARY=str(root/"summary"), SESSION_BROWSER_GUI_PORT="12345",
                       SESSION_BROWSER_PARENT_DEADLINE=str(int(time.time())+12))
            env.pop("DURATION_MINUTES",None)
            env.pop("SESSION_TUNNEL_CREDENTIALS",None)
            (root/"session-tunnel-url").write_text("https://old.sessions.example.invalid\n")
            proc = subprocess.Popen(["bash",str(SCRIPT)], env=env,
                        stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True,text=True)
            try:
                stdout,stderr=proc.communicate(timeout=10)
                def read(name):
                    path=root/name
                    return path.read_text() if path.exists() else ""
                output=stdout+stderr
                self.assertNotIn("fixture-connector-token",output)
                self.assertNotIn("fixture-connector-token",read("args"))
                if service=="ubuntu-browser" or proc.returncode:
                    self.assertFalse((root/"session-tunnel.pid").exists())
                    self.assertFalse((root/"session-tunnel-url").exists())
                return proc.returncode,read("published") or read("session-tunnel-url"),read("args"),output,origin
            finally:
                try:os.killpg(proc.pid,signal.SIGTERM)
                except ProcessLookupError:pass
                if proc.poll() is None:proc.wait(timeout=3)

    def test_all_services_use_named_connector_and_only_the_reviewed_origin(self):
        for service in ("chrome","code-server","openlist","ubuntu-browser"):
            with self.subTest(service=service):
                code,url,args,output,origin=self.invoke(service)
                self.assertEqual(code,0,output)
                self.assertEqual(url.strip(),origin)
                self.assertEqual(len(args.splitlines()),1)
                self.assertIn("run --token-file",args)
                self.assertNotIn("--url",args)
                self.assertEqual("--grace-period 2s" in args,service=="ubuntu-browser")

    def test_missing_credential_never_launches(self):
        code,url,args,output,_=self.invoke("chrome","missing")
        self.assertNotEqual(code,0,output)
        self.assertFalse(args or url)

    def test_wrong_instance_or_unregistered_connector_never_ready(self):
        for service in ("chrome","openlist","ubuntu-browser"):
            for mode in ("exit","unregistered","wrong_instance"):
                with self.subTest(service=service,mode=mode):
                    code,url,args,output,_=self.invoke(service,mode)
                    self.assertNotEqual(code,0,output)
                    self.assertFalse(url)
                    self.assertEqual(len(args.splitlines()),1)

    def test_anonymous_http_or_websocket_must_still_be_denied(self):
        code,url,args,output,_=self.invoke("code-server","wrong_auth")
        self.assertNotEqual(code,0,output)
        self.assertFalse(url)
