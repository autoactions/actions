"""Check ordering, credential separation and cross-process completion receipts."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/session_cli_prepare.py"


class PreparationTests(unittest.TestCase):
    def test_workflow_order(self):
        for name in ("ubuntu", "windows"):
            with self.subTest(name=name):
                workflow = (ROOT / ".github/workflows" / f"{name}.yml").read_text()
                claim = workflow.index("session_action.py claim")
                launch = workflow.index("session_cli_prepare.py start")
                wait = workflow.index("session_cli_prepare.py wait")
                ready = workflow.index("session_action.py ready")
                self.assertTrue(claim < launch < wait < ready)
                self.assertNotIn("secrets.", workflow[workflow.rindex("      - name:", 0, launch):launch])
                auth = workflow.index("Activate optional interactive Session CLI authentication")
                if name == "ubuntu":
                    self.assertTrue(launch < workflow.index("Restore encrypted browser Cache") <
                                    workflow.index("Join private Tailnet") < wait < auth)
                else:
                    self.assertTrue(launch < workflow.index("Join ephemeral Tailnet") < wait < auth)
                self.assertIn("steps.cli_prepare.outputs.safe_to_activate", workflow[auth:ready])
                self.assertLess(wait, workflow.index("secrets.GH_TOKEN"))

    def test_worker_receipt_and_credential_absence(self):
        for code in (0, 23):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                script = root / SCRIPT.name
                shutil.copyfile(SCRIPT, script)
                (root / "session_rclone.py").write_text(
                    "import os, sys\n"
                    "assert not os.getenv('RCLONE_CONFIG_CONTENT')\n"
                    "assert not os.getenv('RCLONE_CONFIG')\n"
                    "assert sys.argv[1:] == ['install']\n"
                    "print('rclone fixture complete')\n"
                )
                if os.name == "nt":
                    (root / "session-cli-windows.ps1").write_text(
                        "param([string]$Mode)\n"
                        "if ($env:GH_TOKEN -or $env:CLOUDFLARE_API_TOKEN) { exit 99 }\n"
                        "if ($Mode -ne 'Install') { exit 98 }\n"
                        f"Write-Output 'fixture complete'\nexit {code}\n")
                else:
                    (root / "session-cli-ubuntu.sh").write_text(
                        'test -z "$GH_TOKEN" && test -z "$CLOUDFLARE_API_TOKEN" || exit 99\n'
                        'test "$1" = install || exit 98\n'
                        f'echo fixture complete\nexit {code}\n')
                env = dict(os.environ, RUNNER_TEMP=directory, GH_TOKEN="synthetic",
                           CLOUDFLARE_API_TOKEN="synthetic", RCLONE_CONFIG_CONTENT="synthetic",
                           RCLONE_CONFIG="synthetic", GITHUB_OUTPUT=str(root / "outputs"))
                def run(mode):
                    return subprocess.run([sys.executable, str(script), mode], env=env,
                                          capture_output=True, text=True, timeout=20)
                self.assertEqual(run("start").returncode, 0)
                receipt = run("wait")
                self.assertEqual(receipt.returncode, int(code != 0), receipt.stderr)
                self.assertIn("fixture complete", receipt.stdout)
                self.assertIn("rclone fixture complete", receipt.stdout)
                self.assertNotIn("synthetic", receipt.stdout)
                self.assertEqual((root / "outputs").read_text(), "safe_to_activate=1\n")

    def test_rclone_spawn_failure_does_not_prevent_existing_cli(self):
        spec = importlib.util.spec_from_file_location("session_cli_prepare", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for windows in (False, True):
            with self.subTest(windows=windows):
                existing = Mock()
                existing.wait.return_value = 0
                with patch.object(module, "WINDOWS", windows), \
                     patch.object(module.subprocess, "Popen", side_effect=[OSError("fixture"), existing]) as launch:
                    self.assertEqual(module.install(), 1)
                    self.assertEqual(launch.call_count, 2)
                    command = launch.call_args_list[1].args[0]
                    self.assertEqual(command[0], "pwsh" if windows else "bash")
                    existing.wait.assert_called_once_with()
        with patch.object(module.subprocess, "Popen", side_effect=OSError("fixture")) as launch:
            self.assertEqual(module.install(rclone_only=True), 1)
            launch.assert_called_once()

    def test_unknown_installer_does_not_authorize_credentials(self):
        spec = importlib.util.spec_from_file_location("session_cli_prepare", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "session-cli-prepare").mkdir()
            output = root / "outputs"
            with patch.dict(os.environ, RUNNER_TEMP=directory, GITHUB_OUTPUT=str(output)), \
                 patch.object(sys, "argv", [str(SCRIPT), "wait"]), \
                 patch.object(module, "BUDGET", -13):
                self.assertEqual(module.main(), 1)
                self.assertFalse(output.exists())
