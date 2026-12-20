import hashlib
import json
import os
import io
import re
from contextlib import redirect_stderr
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import artifact_task as task
from artifact_upload import RcloneArtifactStore
if sys.platform != "win32":
    from test_artifact_upload import FakeRclone


def write_source(folder, products):
    artifacts = []
    for kind, name in products:
        data = name.encode()
        (folder / name).write_bytes(data)
        artifacts.append({"path": name, "kind": kind, "size": len(data),
                          "sha256": hashlib.sha256(data).hexdigest()})
    return {"artifacts": artifacts, "failures": []}


class ArtifactTaskTests(unittest.TestCase):
    def setUp(self):
        declaration = (ROOT / ".github/workflows/media-download.yml").read_text()
        rules = next(line for line in declaration.splitlines()
                     if line.startswith("  WORKFLOW_ACTION_INPUT_RULES: "))
        rules = rules.split(": ", 1)[1][1:-1]
        self.enterContext(patch.dict(os.environ, {"WORKFLOW_ACTION_INPUT_RULES": rules}))
        self.request = {"urls": ["https://example.com/media.mp4?v=7"],
                        "path": "test/one", "media": ["video"]}

    def test_public_input_and_options(self):
        self.assertEqual(task.validate(self.request), self.request)
        public = {**self.request, "urls": ["https://example.com/media?%E8%AA%9E=zh"]}
        self.assertEqual(task.validate(public), public)
        self.assertEqual(task.validate({**self.request, "media": ["audio", "video", "audio"]})["media"],
                         ["video", "audio"])
        self.assertEqual(task.validate({"urls": self.request["urls"], "path": "one"})["media"], ["video"])
        for change in ({"urls": []}, {"urls": [""]}, {"urls": "https://example.com/a"},
                       {"path": "../outside"}, {"media": ["all"]},
                       {"media": []}, {"media": "video"}, {"extra": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                task.validate({**self.request, **change})

    def read_dispatch(self, request):
        fields = {**request, "urls": json.dumps(request["urls"]),
                  "media": json.dumps(request["media"])}
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp) / "event.json"
            event.write_text(json.dumps({"inputs": fields}), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(event)}):
                return task.read_event()

    def test_reviewed_url_rule_handles_public_queries_without_runtime_drift(self):
        for url in (
            "https://example.com/clip?format%2Etype=mp4",
            "https://example.com/clip?%E8%AA%9E=zh&language_policy=public",
            "https://example.com/clip?caption=author%2Dmetadata&time=30",
        ):
            with self.subTest(url=url):
                public = {**self.request, "urls": [url]}
                self.assertEqual(self.read_dispatch(public), public)
        for key in ("session_id", "access_token", "X-Amz-Signature",
                    "%74oken", "format%26quality"):
            with self.subTest(key=key), self.assertRaisesRegex(
                    task.TaskError, "^SOURCE_URL_NOT_ADMITTED$"):
                self.read_dispatch({**self.request, "urls": [
                    f"https://example.com/clip?{key}=TEST_ONLY"]})
        with self.assertRaisesRegex(task.TaskError, "^SOURCE_URL_NOT_ADMITTED$"):
            self.read_dispatch({**self.request, "urls": [
                "https://fixture:fixture@example.com/clip"]})

    def test_url_rule_is_required_from_trusted_declaration(self):
        with patch.dict(os.environ, {"WORKFLOW_ACTION_INPUT_RULES": "{}"}):
            with self.assertRaisesRegex(task.TaskError, "^SOURCE_RULE_UNAVAILABLE$"):
                self.read_dispatch(self.request)
        runner = (ROOT / ".github/scripts/artifact-task-runner.sh").read_text()
        self.assertLess(runner.index('artifact_task.py" prepare'),
                        runner.index("docker build"))
        self.assertIn("$task_dir/request.json:/request.json:ro", runner)

    def test_retired_workflows_are_no_longer_registered_sources(self):
        workflows = ROOT / ".github/workflows"
        for name in ["web-screenshot", "web-screenshot-file", "feishu-export",
                     "feishu-export-file", "notion-backup", "file-archive"]:
            with self.subTest(name=name):
                self.assertFalse((workflows / f"{name}.yml").exists())
        self.assertTrue((workflows / "media-download.yml").exists())

    def test_safe_failure_codes_survive_shell_filter(self):
        script = (ROOT / ".github/scripts/artifact-task-runner.sh").read_text()
        pattern = re.search(r"grep -E '([^']+)'", script).group(1)
        for error, code in [(task.TaskError("OUTPUT_CONFLICT"), "OUTPUT_CONFLICT"),
                            (ValueError("https://example.org/?token=private"), "TASK_FAILED")]:
            with patch.object(sys, "argv", ["artifact_task.py","validate"]), \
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
                    "artifact_task.py", "prepare",
                    str(Path(tmp) / "request.json"),
                ]), redirect_stderr(io.StringIO()) as output:
            self.assertEqual(task.main(), 2)
        self.assertEqual(output.getvalue().strip(),
                         "ARTIFACT_TASK_FAILED:REMOTE_UNAVAILABLE")

    def test_raw_github_event_decodes_arrays_but_not_server_identity(self):
        dispatch = {
            "attempt_id": "internal-attempt",
            "dispatch_id": "internal-dispatch",
            "capability_id": "internal-capability",
            "urls": json.dumps(self.request["urls"]),
            "path": self.request["path"],
            "media": json.dumps(["video", "audio"]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp) / "event.json"
            event.write_text(json.dumps({"inputs": dispatch}), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(event)}):
                self.assertEqual(task.read_event(), {**self.request, "media": ["video", "audio"]})
                dispatch["source_url"] = "unexpected"
                event.write_text(json.dumps({"inputs": dispatch}), encoding="utf-8")
                with self.assertRaisesRegex(task.TaskError, "INPUT_INVALID"):
                    task.read_event()

    def test_invalid_source_then_independent_good_source_yields_partial(self):
        request = {**self.request, "urls": ["unsupported", *self.request["urls"]]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def fetch(url, media, output, *, timeout):
                if url == "unsupported":
                    raise task.MediaError("SOURCE_INVALID")
                return write_source(output, [("video", "媒体.mp4")])
            with patch.dict(os.environ, {"TASK_RESULT_FILE": str(root / "report.json")}), \
                    patch.object(task, "download_media", side_effect=fetch), \
                    patch.object(task, "RcloneArtifactStore") as factory:
                factory.return_value.upload.return_value = "verified"
                task.produce(request, root)
                task.record_produced(request, root)
                self.assertFalse(task.upload(request, root, "koofr:Downloads", "/config"))
            value = json.loads((root / "report.json").read_text())
            self.assertEqual(value["outcome"], "partial")
            self.assertEqual(value["failed_count"], 1)
            self.assertEqual(value["uploaded_count"], 1)
            self.assertEqual(value["failures"], ["source:1:video:produce:SOURCE_INVALID"])
            self.assertEqual(factory.return_value.upload.call_args.args[1], "koofr:Downloads/test/one/媒体.mp4")

    def test_manifest_rejects_unrequested_product_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "1"
            source.mkdir()
            manifest = root / task.MANIFEST
            item = write_source(source, [("audio", "track.opus")])
            manifest.write_text(json.dumps([item]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ARTIFACT_UNVERIFIED"):
                task.read_manifest(self.request, root)
            item["artifacts"][0]["kind"] = "video"
            manifest.write_text(json.dumps([item]), encoding="utf-8")
            member = source / "track.opus"
            member.unlink()
            try:
                member.symlink_to(manifest)
            except OSError:
                self.skipTest("symlinks unavailable")
            with self.assertRaisesRegex(ValueError, "ARTIFACT_UNVERIFIED"):
                task.read_manifest(self.request, root)

    def test_only_subtitles_with_no_subtitle_result_fails_without_uploader(self):
        request = {**self.request, "media": ["subtitles"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = {"artifacts": [], "failures": [{"kind": "subtitles", "code": "SUBTITLES_NOT_AVAILABLE"}]}
            with patch.dict(os.environ, {"TASK_RESULT_FILE": str(root / "report.json")}), \
                    patch.object(task, "download_media", return_value=result), \
                    patch.object(task, "RcloneArtifactStore") as factory:
                task.produce(request, root)
                task.record_produced(request, root)
                self.assertFalse(task.upload(request, root, "koofr:Downloads", "/config"))
                factory.assert_not_called()
            value = json.loads((root / "report.json").read_text())
            self.assertEqual(value["status"], "failed")
            self.assertEqual(value["failures"], ["source:1:subtitles:produce:SUBTITLES_NOT_AVAILABLE"])

    @unittest.skipIf(sys.platform == "win32", "POSIX uploader")
    def test_equal_batch_content_skips_with_one_actual_create(self):
        request = {**self.request, "urls": self.request["urls"] * 2}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "rclone.conf"
            config.write_text("synthetic")
            config.chmod(0o600)
            backend = FakeRclone()
            store = RcloneArtifactStore(sys.executable, config, "koofr",
                                         run=backend.run, create=backend.create)
            with patch.dict(os.environ, {"TASK_RESULT_FILE": str(root / "report.json")}), \
                    patch.object(task, "download_media", side_effect=lambda *a, **_: write_source(
                        a[2], [("video", "same.mp4")])), \
                    patch.object(task, "RcloneArtifactStore", return_value=store):
                task.produce(request, root)
                task.record_produced(request, root)
                self.assertTrue(task.upload(request, root, "koofr:Downloads", config))
            value = json.loads((root / "report.json").read_text())
            self.assertEqual([value["uploaded_count"], value["skipped_count"]], [1, 1])
            self.assertEqual([call[0] for call in backend.calls].count("create"), 1)

    def test_producer_budget_preserves_prior_artifact_and_skips_new_download(self):
        request = {**self.request, "urls": self.request["urls"] * 2}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(task, "_deadline", return_value=100), \
                    patch.object(task.time, "monotonic", side_effect=[30, 101]), \
                    patch.object(task, "download_media", side_effect=lambda *a, **_: write_source(
                        a[2], [("video", "first.mp4")])) as downloader:
                task.produce(request, root)
                self.assertEqual(downloader.call_count, 1)
                self.assertEqual(downloader.call_args.kwargs["timeout"], 70)
            entries, failures = task.read_manifest(request, root)
            self.assertEqual(len(entries), 1)
            self.assertEqual(failures, [(2, {"kind": "video", "code": "SOURCE_NOT_ATTEMPTED_BUDGET"})])

    def test_elapsed_upload_budget_never_starts_a_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"TASK_RESULT_FILE": str(root / "report.json"),
                                         "MEDIA_TASK_END": str(int(time.time()) - 1)}), \
                    patch.object(task, "download_media", side_effect=lambda *a, **_: write_source(
                        a[2], [("video", "first.mp4")])), \
                    patch.object(task, "_deadline", return_value=time.monotonic() + 10):
                task.produce(self.request, root)
                task.record_produced(self.request, root)
                with patch.object(task, "RcloneArtifactStore") as factory, \
                        patch.object(task, "_deadline", return_value=time.monotonic() - 1):
                    self.assertFalse(task.upload(self.request, root, "koofr:Downloads", "/config"))
                    factory.return_value.upload.assert_not_called()
            value = json.loads((root / "report.json").read_text())
            self.assertEqual(value["reason"], "TRANSFER_BUDGET_EXHAUSTED")
            self.assertEqual(value["not_attempted_count"], 1)
            self.assertEqual(value["unknown_file"], "")

    def test_workflows_use_claim_before_credentials(self):
        for kind in ("media-download",):
            yml = (ROOT / ".github/workflows" / (kind + ".yml")).read_text()
            self.assertIn('WORKFLOW_ACTION_PUBLIC: "true"', yml)
            self.assertIn('WORKFLOW_ACTION_TYPE: task', yml)
            claim = yml.index("github_action.py claim")
            validate = yml.index("artifact_task.py validate")
            secret = yml.index("secrets.RCLONE_CONFIG")
            execute = yml.index("artifact-task-runner.sh")
            self.assertLess(claim, validate)
            self.assertLess(validate, secret)
            self.assertLess(secret, execute)
            self.assertNotIn("inputs.urls }}", yml)
            self.assertEqual(yml.count("continue-on-error: true"), 1)
            runner_section = yml.split("- name: Produce and deliver verified media", 1)[1].split(
                "- name: Submit signed Artifact Task report", 1
            )[0]
            self.assertNotIn("continue-on-error", runner_section)
            self.assertIn("if: always() && steps.validate.outcome != 'skipped'", yml)


if __name__ == "__main__":
    unittest.main()
