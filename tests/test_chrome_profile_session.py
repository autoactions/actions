import os
from pathlib import Path
import tempfile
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
