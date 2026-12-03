"""Container removal must be proven; a failed inspect alone is not absence."""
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
            display = gui.Display()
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
            display = gui.Display()
            display.root.mkdir(parents=True, mode=0o755)
            marker = display.root / "unrelated"
            marker.write_text("preserve")
            with patch.object(display, "container", return_value=None), patch.object(display, "owned_link", return_value=False):
                with self.assertRaisesRegex(ValueError, "ownership not confirmed"):
                    display.stop()
            self.assertTrue(marker.exists())
