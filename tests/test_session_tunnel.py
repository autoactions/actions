import os
from pathlib import Path
import tempfile
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import session_tunnel as tunnel

@unittest.skipUnless(sys.platform == "linux", "Linux Chrome container ownership")
class SessionTunnelTests(unittest.TestCase):
    def test_tunnel_pid_handles_process_exit_during_cmdline_read(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            (Path(root) / "session-tunnel.pid").write_text("1234")
            with patch.object(Path, "read_bytes", side_effect=ProcessLookupError(3, "No such process")):
                self.assertIsNone(tunnel.tunnel_pid())
                self.assertTrue(tunnel.tunnel_stopped())
                tunnel.stop_tunnel()
            with patch.object(Path, "read_bytes", side_effect=PermissionError(13, "Permission denied")):
                with self.assertRaises(PermissionError):
                    tunnel.tunnel_pid()

    def test_stop_tunnel_graceful_and_stubborn_real_process(self):
        for stubborn in (False, True):
            with self.subTest(stubborn=stubborn), tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
                binary = Path(root) / "cloudflared"
                binary.symlink_to(sys.executable)
                behavior = "signal.SIG_IGN" if stubborn else "signal.SIG_DFL"
                script = f"import signal,time; signal.signal(signal.SIGTERM,{behavior}); print('ready',flush=True); time.sleep(60)"
                proc = subprocess.Popen([str(binary), "-c", script], stdout=subprocess.PIPE, text=True)
                try:
                    self.assertEqual(proc.stdout.readline().strip(), "ready")
                    (Path(root) / "session-tunnel.pid").write_text(str(proc.pid))
                    self.assertEqual(tunnel.tunnel_pid(), proc.pid)
                    with patch.object(tunnel, "TUNNEL_TERM_TIMEOUT_MS", 100):
                        tunnel.stop_tunnel()
                    self.assertEqual(proc.wait(timeout=3), -signal.SIGKILL if stubborn else -signal.SIGTERM)
                    self.assertTrue(tunnel.tunnel_stopped())
                    tunnel.stop_tunnel()
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    proc.stdout.close()

    def test_stop_tunnel_rejects_unrelated_process(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            proc = subprocess.Popen([sys.executable, "-c",
                "import time; print('ready',flush=True); time.sleep(60)"],
                stdout=subprocess.PIPE, text=True)
            try:
                # Popen completion is not Python application readiness; do not
                # race /proc/<pid>/cmdline with process initialization.
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                (Path(root) / "session-tunnel.pid").write_text(str(proc.pid))
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    tunnel.stop_tunnel()
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                proc.wait(timeout=3)
                proc.stdout.close()


class NativeOpenListProofTests(unittest.TestCase):
    def test_current_native_container_must_observe_the_exact_unique_request(self):
        from unittest.mock import Mock
        import json
        origin="https://openlist.sessions.example.invalid"
        connection=Mock()
        response=connection.getresponse.return_value
        response.status=200
        response.read.return_value=json.dumps({"code":200,"data":{}}).encode()
        marker="a"*32
        path="/api/public/settings?session_probe="+marker
        logs=lambda value: subprocess.CompletedProcess([],0,stdout=value,stderr=b"")
        with patch.object(tunnel.http.client,"HTTPSConnection",return_value=connection), \
             patch.object(tunnel.secrets,"token_hex",return_value=marker), \
             patch.object(tunnel.time,"sleep"), \
             patch.object(tunnel.subprocess,"run") as docker:
            docker.return_value=logs(('GET "'+path+'"').encode())
            self.assertTrue(tunnel.openlist_instance_ready(origin))
            connection.request.assert_called_with("GET",path,headers={"Cache-Control":"no-cache"})
            docker.assert_called_with(["docker","logs","--tail","200","session-openlist"],capture_output=True,timeout=2)
            docker.return_value=logs(b'GET "/api/public/settings?session_probe=previous"')
            self.assertFalse(tunnel.openlist_instance_ready(origin))
            docker.reset_mock()
            response.read.return_value=b'{"code":500,"data":{}}'
            self.assertFalse(tunnel.openlist_instance_ready(origin))
            docker.assert_not_called()

    @unittest.skipUnless(os.name=="posix","private Linux credentials")
    def test_credential_origin_denies_foreign_service_and_unowned_files(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/"credentials"
            root.mkdir(mode=0o700)
            origin="https://ubuntu.sessions.example.invalid"
            for name,value in (("origin",origin),("token","fixture")):
                path=root/name;path.write_text(value+"\n");path.chmod(0o600)
            self.assertEqual(tunnel.credential_origin(root,"ubuntu-browser"),origin)
            with self.assertRaises(ValueError):tunnel.credential_origin(root,"chrome")
            (root/"token").chmod(0o644)
            with self.assertRaises(ValueError):tunnel.credential_origin(root,"ubuntu")
