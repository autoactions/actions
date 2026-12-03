import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class TunnelDiagnosticsTests(unittest.TestCase):
    def test_fixed_categories_without_raw_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session-tunnel.log"
            path.write_text("ERR failed to request quick tunnel unexpected status 429 https://secret.trycloudflare.com person@example.com\n")
            result = subprocess.run([sys.executable, str(ROOT / ".github/scripts/tunnel-diagnostics.py")],
                                    env=dict(os.environ, RUNNER_TEMP=directory), text=True,
                                    capture_output=True, check=True)
            self.assertIn("rate_limit", result.stdout)
            self.assertIn("429", result.stdout)
            self.assertNotIn("secret.trycloudflare.com", result.stdout)
            self.assertNotIn("person@example.com", result.stdout)
