import os
from pathlib import Path
import tempfile
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import chrome_profile_session as chrome

@unittest.skipUnless(sys.platform == "linux", "Linux Chrome container ownership")
class ChromeLifecycleTests(unittest.TestCase):
    def test_finish_marker_is_explicit_private_and_regular(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            config = Path(root) / "chrome-config"
            config.mkdir(mode=0o700)
            marker = config / "session-finish"
            self.assertFalse(chrome.finish_requested())
            marker.touch(mode=0o600)
            self.assertTrue(chrome.finish_requested())
            marker.chmod(0o644)
            with self.assertRaises(ValueError):
                chrome.finish_requested()
            marker.unlink()
            marker.symlink_to(config)
            with self.assertRaises(ValueError):
                chrome.finish_requested()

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
                    self.assertEqual(chrome.tunnel_pid(), proc.pid)
                    with patch.object(chrome, "TUNNEL_TERM_TIMEOUT_MS", 100):
                        chrome.stop_tunnel()
                    self.assertEqual(proc.wait(timeout=3), -signal.SIGKILL if stubborn else -signal.SIGTERM)
                    self.assertTrue(chrome.tunnel_stopped())
                    chrome.stop_tunnel()
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
                    proc.stdout.close()

    def test_stop_tunnel_rejects_unrelated_process(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            try:
                (Path(root) / "session-tunnel.pid").write_text(str(proc.pid))
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    chrome.stop_tunnel()
                self.assertIsNone(proc.poll())
            finally:
                proc.terminate()
                proc.wait(timeout=3)
