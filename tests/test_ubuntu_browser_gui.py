"""Manual Chrome ownership and clean Profile handoff contracts."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
if sys.platform == "linux":
    import ubuntu_browser_gui as gui


@unittest.skipUnless(sys.platform == "linux", "Linux display lifecycle")
class DisplayTests(unittest.TestCase):
    def test_inspect_failure_requires_fresh_empty_inventory(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            display = gui.ManualBrowser()
            error = subprocess.CalledProcessError(1, "docker inspect")
            for inventory in ("", "same-container", "different-container", error):
                with self.subTest(inventory=inventory), patch.object(gui, "run", side_effect=["same-container", error, inventory]):
                    if inventory == "":
                        self.assertIsNone(display.container())
                    else:
                        with self.assertRaises(subprocess.CalledProcessError):
                            display.container()

    def test_stop_does_not_delete_unverified_directory(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            display = gui.ManualBrowser()
            display.root.mkdir(parents=True, mode=0o755)
            marker = display.root / "unrelated"
            marker.write_text("preserve")
            with patch.object(display, "container", return_value=None):
                with self.assertRaisesRegex(ValueError, "ownership not confirmed"):
                    display.stop()
            self.assertTrue(marker.exists())

    def test_manual_start_refuses_unconfirmed_nonempty_profile(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            display = gui.ManualBrowser()
            profile = Path(root) / "session-rca/browser-data/browser-profile"
            profile.mkdir(parents=True, mode=0o700)
            profile.parent.chmod(0o700)
            profile.parent.parent.chmod(0o700)
            (profile / "Last Version").write_text("158.0.8127.36")
            with patch.object(display, "container", return_value=None), patch.object(gui, "run") as run:
                with self.assertRaisesRegex(ValueError, "clean-close"):
                    display.start()
            run.assert_not_called()

    def test_manual_start_refuses_existing_profile_lock(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            display = gui.ManualBrowser()
            profile = Path(root) / "session-rca/browser-data/browser-profile"
            profile.mkdir(parents=True, mode=0o700)
            profile.parent.chmod(0o700)
            profile.parent.parent.chmod(0o700)
            profile.joinpath("SingletonLock").symlink_to("stale-123")
            with patch.object(display, "container", return_value=None), patch.object(gui, "run") as run:
                with self.assertRaisesRegex(ValueError, "locked"):
                    display.start()
            run.assert_not_called()
            self.assertTrue(os.path.lexists(profile / "SingletonLock"))

    def test_close_absent_container_does_not_prove_profile_exit(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            display = gui.ManualBrowser()
            display.profile.mkdir(parents=True, mode=0o700)
            (display.profile / "Last Version").write_text("158.0.8127.36")
            with patch.object(display, "container", return_value=None):
                with self.assertRaisesRegex(ValueError, "writer close not confirmed"):
                    display.close()
            self.assertFalse(display.profile.with_suffix(".clean-close").exists())

    def test_recovery_refuses_live_former_ingress(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}):
            display = gui.ManualBrowser()
            access = display.root.parent / "browser-access-test"
            access.mkdir(parents=True, mode=0o700)
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(access)])
            try:
                with patch.object(display, "close") as close:
                    with self.assertRaisesRegex(ValueError, "ingress process still present"):
                        display.recover()
                    close.assert_not_called()
                self.assertTrue(access.exists())
            finally:
                child.terminate()
                child.wait(timeout=5)
