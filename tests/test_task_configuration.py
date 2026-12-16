import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import github_action as action


class TaskConfigurationTests(unittest.TestCase):
    def test_snapshot_is_private_and_not_replaced(self):
        values = {"CONFIG": "line 1\nline 2", "API_KEY": "fixture", "PASSWORD": "fixture", "EMPTY_VARIABLE": ""}
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"RUNNER_TEMP": temp}), patch.object(action, "configuration", return_value=("attempt", "aud", "https://example.invalid/github/action/claim")), patch.object(action, "github_token", return_value="fixture-jwt"), patch.object(action.OPENER, "open") as transport:
            response = MagicMock(status=200)
            response.read.return_value = json.dumps({"result": "configuration", "values": values}).encode()
            transport.return_value.__enter__.return_value = response
            action.fetch_task_configuration()
            req = transport.call_args.args[0]
            self.assertEqual(json.loads(req.data), {"attemptId": "attempt"})
            self.assertEqual(req.full_url, "https://example.invalid/github/action/configuration")
            # POSIX mode bits are not a Windows ACL assertion.
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(action.task_configuration_path().stat().st_mode), 0o600)
            self.assertEqual(action.task_configuration_values(), values)
            with self.assertRaisesRegex(action.SafeProtocolError, "snapshot_exists"):
                action.fetch_task_configuration()
            transport.assert_called_once()
            self.assertEqual(action.task_configuration_values(), values)

    def test_missing_or_invalid_snapshot_fails(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"RUNNER_TEMP": temp}), patch.object(action, "configuration", return_value=("attempt", "aud", "https://example.invalid/github/action/claim")), patch.object(action, "github_token", return_value="fixture-jwt"), patch.object(action.OPENER, "open") as transport:
            with self.assertRaisesRegex(action.SafeProtocolError, "snapshot_unavailable"):
                action.task_configuration_values()
            response = MagicMock(status=200)
            for values in ({"PASSWORD": 123}, {"lowercase": "fixture"}, {}, {"A" * 81: "fixture"}):
                with self.subTest(values=tuple(values)):
                    response.read.return_value = json.dumps({"result": "configuration", "values": values}).encode()
                    transport.return_value.__enter__.return_value = response
                    with self.assertRaisesRegex(action.SafeProtocolError, "configuration_unavailable"):
                        action.fetch_task_configuration()
                    self.assertFalse(action.task_configuration_path().exists())
