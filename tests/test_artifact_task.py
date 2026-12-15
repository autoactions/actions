import os
import io
import re
from contextlib import redirect_stderr
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import artifact_task as task


class ArtifactTaskTests(unittest.TestCase):
    def setUp(self):
        self.request = {"source_url": "https://example.com/media.mp4",
                        "destination_dir": "test/one", "media_kind": "video"}

    def test_public_input_and_options(self):
        self.assertFalse(task.validate("media-download", self.request)["subtitles"])
        self.assertTrue(task.validate("web-screenshot", self.request)["full_page"])
        self.assertFalse(task.validate("web-screenshot", {**self.request, "full_page": "false"})["full_page"])
        self.assertEqual(task.validate("feishu-export", {**self.request, "source_url":
                         "https://example.feishu.cn/wiki/abcdefgh"})["destination_dir"], "test/one")
        for change in ({"source_url": "http://example.com/a"},
                       {"source_url": "https://example.com/a?token=x"},
                       {"source_url": "https://127.0.0.1/a"},
                       {"source_url": "https://user:password@example.com/a"},
                       {"destination_dir": "../outside"}, {"media_kind": "all"},
                       {"subtitles": 1}, {"subtitles": "yes"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                task.validate("media-download", {**self.request, **change})
        with self.assertRaises(ValueError):
            task.validate("feishu-export", self.request)

    def test_safe_failure_codes_survive_shell_filter(self):
        script = (ROOT / ".github/scripts/artifact-task-runner.sh").read_text()
        pattern = re.search(r"grep -E '([^']+)'", script).group(1)
        for error, code in [(task.FeishuExportError("ASSET_DOWNLOAD_FAILED"), "ASSET_DOWNLOAD_FAILED"),
                            (task.FeishuExportError("ASSET_TOO_LARGE"), "ASSET_TOO_LARGE"),
                            (task.TaskError("OUTPUT_CONFLICT"), "OUTPUT_CONFLICT"),
                            (ValueError("https://example.org/?token=private"), "TASK_FAILED")]:
            with patch.object(sys, "argv", ["artifact_task.py","validate","feishu-export"]), \
                    patch.object(task,"read_event",side_effect=error), redirect_stderr(io.StringIO()) as output:
                self.assertEqual(2, task.main())
            line = output.getvalue().strip()
            self.assertEqual("ARTIFACT_TASK_FAILED:"+code, line)
            self.assertRegex(line, pattern)

    def test_prepare_reports_missing_remote_config_without_exposing_secret(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(task, "read_event", return_value=self.request), \
                patch.dict(os.environ, {
                    "DOWNLOAD_REMOTE_PATH": "koofr:Downloads",
                    "RCLONE_CONFIG_CONTENT": "",
                }, clear=False), \
                patch.object(sys, "argv", [
                    "artifact_task.py", "prepare", "media-download",
                    str(Path(tmp) / "request.json"),
                ]), redirect_stderr(io.StringIO()) as output:
            self.assertEqual(task.main(), 2)
        self.assertEqual(output.getvalue().strip(),
                         "ARTIFACT_TASK_FAILED:REMOTE_UNAVAILABLE")

    def test_media_and_screenshot_reuse_modules(self):
        root = Path("/unused")
        request = task.validate("media-download", self.request)
        with patch.object(task, "download_media") as download:
            task.produce("media-download", request, root)
            download.assert_called_once_with(request["source_url"], "video", root, False)
        request = task.validate("web-screenshot", self.request)
        with patch.object(task, "capture_screenshot") as screenshot:
            task.produce("web-screenshot", request, root)
            screenshot.assert_called_once_with(request["source_url"], root / "screenshot.png", True)

    def test_upload_only_verified_members_and_approved_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "video.mp4").write_bytes(b"media")
            (root / "video.en.vtt").write_bytes(b"subtitle")
            (root / "media-receipt.json").write_text("{}")
            with patch.object(task, "RcloneArtifactStore") as factory, patch.object(task.shutil, "which", return_value="/rclone"):
                factory.return_value.upload.return_value = "verified"
                self.assertEqual(task.upload("media-download", self.request, root, "koofr:Downloads", "/config"), 2)
                self.assertEqual([c.args[1] for c in factory.return_value.upload.call_args_list],
                                 ["koofr:Downloads/test/one/video.mp4", "koofr:Downloads/test/one/video.en.vtt"])
            (root / "unexpected.mp4").symlink_to("/etc/passwd")
            with self.assertRaises(ValueError):
                task.artifact_names("media-download", root)

    def test_fixed_artifact_excludes_intermediates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "document").mkdir()
            (root / "archive.zip").write_bytes(b"zip")
            self.assertEqual(task.artifact_names("feishu-export", root), ["archive.zip"])
            (root / "screenshot.png").symlink_to(root / "archive.zip")
            with self.assertRaises(ValueError):
                task.artifact_names("web-screenshot", root)

    def test_workflows_use_claim_before_credentials_and_fixed_kind(self):
        for kind in task.TASKS:
            yml = (ROOT / ".github/workflows" / (kind + ".yml")).read_text()
            self.assertIn('WORKFLOW_ACTION_PUBLIC: "true"', yml)
            self.assertIn('WORKFLOW_ACTION_TYPE: task', yml)
            claim = yml.index("github_action.py claim")
            validate = yml.index("artifact_task.py validate " + kind)
            secret = yml.index("secrets.RCLONE_CONFIG")
            execute = yml.index("artifact-task-runner.sh " + kind)
            self.assertLess(claim, validate)
            self.assertLess(validate, secret)
            self.assertLess(secret, execute)
            self.assertNotIn("inputs.source_url }}", yml)
            self.assertEqual(yml.count("continue-on-error: true"), 1)
            runner_section = yml.split("- name: Produce and upload verified isolated artifact", 1)[1].split(
                "- name: Submit signed Artifact Task report", 1
            )[0]
            self.assertNotIn("continue-on-error", runner_section)
            self.assertIn("if: always() && steps.validate.outcome != 'skipped'", yml)


if __name__ == "__main__":
    unittest.main()
