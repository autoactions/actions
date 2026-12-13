"""Real receipt files match the reviewed output declarations; no provider effects."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_cloud_download as download
import test_cloud_native_submission as native
import test_cloud_transfer as transfer
import cloud_transfer

ROOT = Path(__file__).resolve().parents[1]


class CloudReceiptTests(unittest.TestCase):
    def read_result(self, root, action):
        source = (ROOT / ".github/workflows" / (action + ".yml")).read_text()
        self.assertIn("WORKFLOW_ACTION_OUTPUT_KIND: structured", source)
        schema = json.loads(next(line.split(": ", 1)[1].strip("'")
                                 for line in source.splitlines()
                                 if line.startswith("  WORKFLOW_ACTION_OUTPUT_SCHEMA: ")))
        value = json.loads((Path(root) / (action + "-result.json")).read_text())
        self.assertFalse(set(value) - set(schema["properties"]))
        self.assertFalse(set(schema["required"]) - set(value))
        for key, field in value.items():
            rule = schema["properties"][key]
            self.assertIs(type(field), {"string": str, "integer": int, "boolean": bool}[rule["type"]])
            if "enum" in rule:
                self.assertIn(field, rule["enum"])
            if "minimum" in rule:
                self.assertGreaterEqual(field, rule["minimum"])
            if "maxLength" in rule:
                self.assertLessEqual(len(field), rule["maxLength"])
        self.assertNotIn("attempt_id", value)  # Already bound by the signed envelope.
        return value

    def test_native_accepted_and_unknown_keep_distinct_exit_status(self):
        for tool, observation, expected, exit_code in (
            ("115 Open", {"state": 1, "status": "[115 Open]: Ready to start offline download"}, "submitted", 0),
            ("PikPak", {"state": 1, "status": "[PikPak]: ", "progress": 0}, "unknown", 1),
        ):
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()):
                api = native.Offline(tool, [observation])
                env = {"RUNNER_TEMP": root, "ATTEMPT_ID": download.ATTEMPT,
                       "CLOUD_URLS": json.dumps(download.URLS[:1]), "CLOUD_PATH": native.DEST, "CLOUD_TOOL": tool}
                with patch.dict(os.environ, env, clear=True), patch.object(download.cloud, "read_private_token"), patch.object(download.cloud, "OpenListAPI", return_value=api), patch.object(download.cloud, "NATIVE_ACCEPTANCE_BUDGET", 0.02), patch.object(download.cloud.time, "sleep"):
                    self.assertEqual(download.cloud.main(), exit_code)
                result = self.read_result(root, "cloud-download")
                self.assertEqual(result["outcome"], expected)
                self.assertEqual(result["status"], "succeeded" if exit_code == 0 else "unknown")
                self.assertEqual(len(api.downloads), 1)
                self.assertNotIn(download.URLS[0], result["summary"])
                self.assertNotIn(native.DEST, result["summary"])
                if exit_code:
                    self.assertIn("受理未确认 1", result["summary"])
                    self.assertIn("不要重复提交", result["summary"])
                else:
                    self.assertIn("受理", result["summary"])
                    self.assertNotIn("下载完成", result["summary"])

    def test_aria2_verified_delivery_receipt(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"RUNNER_TEMP": root}), contextlib.redirect_stdout(io.StringIO()):
            receipt = cloud_transfer.CloudReceipt(download.ATTEMPT)
            download.CloudDownloadTests().run_native(download.Native(), receipt)
            result = self.read_result(root, "cloud-download")
            self.assertEqual(result["outcome"], "downloaded")
            self.assertEqual(result["cleaned_urls"], 2)
            self.assertNotIn("copy_task_id", result)

    def test_transfer_copy_move_and_uncertain_copy_receipts(self):
        for operation, copy_error, expected in (
            ("copy", False, "copied"), ("move", False, "moved"), ("move", True, "unknown")
        ):
            with self.subTest(operation=operation, copy_error=copy_error), tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()):
                api = transfer.Storage(copy_error=copy_error)
                event = Path(root) / "event.json"
                event.write_text(json.dumps({"inputs":{"attempt_id":download.ATTEMPT,
                    "source":"/source/selected", "path":download.DEST, "operation":operation}}))
                with patch.dict(os.environ, {"RUNNER_TEMP":root,"ATTEMPT_ID":download.ATTEMPT,"GITHUB_EVENT_PATH":str(event)},clear=True), patch.object(cloud_transfer,"read_private_token"), patch.object(cloud_transfer,"OpenListAPI",return_value=api), patch.object(cloud_transfer,"verify_target_after_source_removal"):
                    self.assertEqual(cloud_transfer.main(), 1 if copy_error else 0)
                result = self.read_result(root, "cloud-transfer")
                self.assertEqual(result["outcome"], expected)
                self.assertEqual(result["status"], "unknown" if copy_error else "succeeded")
                if copy_error:
                    self.assertIn("不要直接重试", result["summary"])
                    self.assertEqual(result["removed_files"], 0)
                    self.assertTrue(result["copy_reconciled"])
                elif operation == "move":
                    self.assertEqual(result["removed_files"], 1)
                else:
                    self.assertEqual(result["removed_files"], 0)


if __name__ == "__main__":
    unittest.main()
