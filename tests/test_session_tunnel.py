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
