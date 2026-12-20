"""Offline checks for cross-step Chrome preparation receipts."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/prepare-chrome-startup.sh"

@unittest.skipUnless(os.name == "posix", "Bash preparation requires a POSIX Runner")
class ChromeStartupPreparationTests(unittest.TestCase):
    def test_success_and_failure_receipts_are_independent(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            scripts = directory / ".github/scripts"
            scripts.mkdir(parents=True)
            (scripts / "start-chrome.sh").write_text('test "$1" = prepare\necho image-ready\n')
            (scripts / "start-tunnel.sh").write_text('test "$1" = prepare\necho tunnel-failed\nexit 23\n')
            env = dict(os.environ, RUNNER_TEMP=root)
            def invoke(*args):
                return subprocess.run(["bash", str(SCRIPT), *args], cwd=root, env=env,
                                      capture_output=True, text=True, timeout=10)
            self.assertEqual(invoke("launch").returncode, 0)
            image = invoke("wait", "image")
            self.assertEqual(image.returncode, 0, image.stderr)
            self.assertIn("image-ready", image.stdout)
            tunnel = invoke("wait", "tunnel")
            self.assertNotEqual(tunnel.returncode, 0)
            self.assertIn("status=23", tunnel.stderr)
            self.assertFalse((directory / "session-tunnel-url").exists())

    def test_workers_start_concurrently_without_waiting_for_each_other(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            scripts = directory / ".github/scripts"
            scripts.mkdir(parents=True)
            # Both preparations must be admitted before either can finish.
            for script, own, other in (("start-chrome.sh", "image", "tunnel"),
                                       ("start-tunnel.sh", "tunnel", "image")):
                (scripts / script).write_text(
                    f'touch "$RUNNER_TEMP/{own}"\n'
                    f'for i in $(seq 1 50); do test -f "$RUNNER_TEMP/{other}" && exit 0; sleep 0.1; done\nexit 1\n')
            env = dict(os.environ, RUNNER_TEMP=root)
            for args in (("launch",), ("wait", "image"), ("wait", "tunnel")):
                result = subprocess.run(["bash", str(SCRIPT), *args], cwd=root, env=env,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_workflow_preserves_claim_and_ready_order(self):
        workflow = (SCRIPT.parents[1] / "workflows/chrome.yml").read_text()
        markers = ["github_action.py claim", "prepare-chrome-startup.sh launch",
                   "session_browser_cache.py restore", "prepare-chrome-startup.sh wait image", "bash .github/scripts/start-chrome.sh",
                   "prepare-chrome-startup.sh wait tunnel", "bash .github/scripts/start-tunnel.sh",
                   "session_action.py ready"]
        for retired in ("profile_mode", "SESSION_BROWSER_CACHE", "ubuntu_browser_gui"):
            self.assertNotIn(retired, workflow)
        positions = [workflow.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))

