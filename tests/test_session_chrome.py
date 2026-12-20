"""Chrome shutdown verification distinguishes native exit, idle and force."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import session_chrome as chrome


@unittest.skipUnless(sys.platform == 'linux', 'Linux Chrome Session container lifecycle')
class ChromeShutdownTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"RUNNER_TEMP": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        config = Path(tmp.name) / "chrome-config"
        config.mkdir(mode=0o700)
        chrome.prepare(config)
        self.profile = chrome.locations()[2]
        self.receipt = chrome.locations()[3] / "exit"

    def test_vanishing_or_forced_container_does_not_prove_clean_shutdown(self):
        with patch.object(chrome, "owned_container", return_value=None):
            self.assertFalse(chrome.profile_closed(self.profile))
            self.receipt.write_text("1\n")
            self.receipt.chmod(0o600)
            with self.assertRaises(ValueError):
                chrome.profile_closed(self.profile)

    def test_auto_removed_container_between_listing_and_inspection(self):
        failure = subprocess.CalledProcessError(1, "inspect")
        with patch.object(chrome, "command", side_effect=["owned", failure, ""]):
            self.assertIsNone(chrome.owned_container())

    def test_inspection_failure_with_container_still_present_is_not_absence(self):
        failure = subprocess.CalledProcessError(1, "inspect")
        with patch.object(chrome, "command", side_effect=["owned", failure, "owned"]):
            with self.assertRaises(subprocess.CalledProcessError):
                chrome.owned_container()

    def test_valid_receipt_cannot_authenticate_a_still_locked_profile(self):
        self.receipt.write_text("0\n")
        self.receipt.chmod(0o600)
        (self.profile / "SingletonLock").symlink_to("test-host-123")
        with self.assertRaises(ValueError):
            chrome.clean_exit(self.profile)

    def test_normal_browser_exit_closes_gate_and_removes_container_before_save(self):
        events = []
        self.receipt.write_text("0\n")
        self.receipt.chmod(0o600)
        container = {"Id": "owned", "State": {"Running": True}}
        with patch.object(chrome, "owned_container", side_effect=[container, container, None]), \
                patch("web_session_gate.stop", side_effect=lambda _: events.append("gate")), \
                patch.object(chrome, "command", side_effect=lambda *a, **k: events.append(a[:2])), \
                patch.object(chrome, "browser") as browser:
            chrome.hold(1000, 30)
        self.assertEqual(events, ["gate", ("docker", "stop")])
        browser.assert_not_called()

    def test_unknown_close_receipt_can_be_reconciled_without_replay(self):
        active = {"Id": "owned", "State": {"Running": True}}

        def disconnect(*_):
            self.receipt.write_text("0\n")
            self.receipt.chmod(0o600)
            raise subprocess.CalledProcessError(1, "close")

        with patch.object(chrome, "owned_container", side_effect=[active, active, active, None]), \
                patch.object(chrome, "browser", side_effect=disconnect) as request, \
                patch.object(chrome, "command"), patch("web_session_gate.stop"):
            chrome.hold(0, 300)
        request.assert_called_once_with(active, "close")

    def test_websocket_activity_defers_idle_but_transport_unknown_is_not_idle(self):
        now = [0]
        active = {"Id": "owned", "State": {"Running": True}}
        events = []

        def advance(seconds):
            now[0] += seconds

        def query(*args):
            if now[0] == 10:
                raise subprocess.TimeoutExpired("ss", 1)
            return "connected" if "established" not in args or now[0] < 10 else ""

        def close(*_):
            self.receipt.write_text("0\n")
            self.receipt.chmod(0o600)
            events.append(("close", now[0]))

        def docker(*_args, **_options):
            events.append(("stop", now[0]))

        with patch.object(chrome, "owned_container", side_effect=lambda: None if events[-1:] == [("stop", now[0])] else active), \
                patch.object(chrome, "in_container", side_effect=query), \
                patch.object(chrome, "browser", side_effect=close), \
                patch("web_session_gate.stop", side_effect=lambda _: events.append(("gate", now[0]))), \
                patch.object(chrome, "command", side_effect=docker):
            chrome.hold(60, 10, sleep=advance, now=lambda: now[0])
        self.assertEqual(events, [("gate", 20), ("close", 20), ("stop", 20)])
