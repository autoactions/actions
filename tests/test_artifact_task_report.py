import io
import subprocess
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import artifact_task as task
import artifact_task_report as report
import github_action as action
from artifact_upload import UploadError
from test_artifact_task import write_source


class _ResultReply:
    status = 200

    def __init__(self, result):
        self.body = io.BytesIO(json.dumps({"result": result}).encode("utf-8"))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.body.read(size)


class ArtifactTaskReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "artifact-task-result.json"

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _prepare_signed_result(self):
        report.initialize(self.path)
        report.produced(self.path, ["video.mp4"])
        report.begin_upload(self.path, "video.mp4", 0)
        report.record_upload(self.path, "video.mp4", "verified", 0)
        report.complete(self.path)
        return {
            "RUNNER_TEMP": self.temp.name,
            "TASK_RESULT_FILE": str(self.path),
        }


    def _run_upload(self, error):
        root = Path(self.temp.name) / "output"
        root.mkdir()
        for index in range(1, 4):
            (root / str(index)).mkdir()
        request = {
            "urls": [f"https://example.com/{index}" for index in range(1, 4)],
            "path": "one",
            "media": ["video", "subtitles"],
        }
        (root / task.MANIFEST).write_text(json.dumps([
            {**write_source(root / "1", [("video", "one.mp4")]), "failures": [
                {"kind": "subtitles", "code": "SUBTITLES_NOT_AVAILABLE"}]},
            {**write_source(root / "2", [("subtitles", "two.vtt")]), "failures": [
                {"kind": "video", "code": "VIDEO_NOT_AVAILABLE"}]},
            {**write_source(root / "3", [("subtitles", "three.vtt")]), "failures": [
                {"kind": "video", "code": "VIDEO_NOT_AVAILABLE"}]},
        ]), encoding="utf-8")
        request_file = Path(self.temp.name) / "request.json"
        request_file.write_text(json.dumps(request), encoding="utf-8")
        with patch.dict(os.environ, {
            "TASK_RESULT_FILE": str(self.path),
            "DOWNLOAD_REMOTE_PATH": "koofr:Downloads",
            "DOWNLOAD_RCLONE_CONFIG": "/config",
        }, clear=False), patch.object(task.shutil, "which", return_value="/rclone"), \
                patch.object(task, "RcloneArtifactStore") as factory, \
                patch.object(sys, "argv", [
                    "artifact_task.py", "upload", str(request_file), str(root),
                ]):
            task.record_produced(request, root)
            def transfer(local, target, *, before_create, expected_sha256):
                if local.name == "one.mp4":
                    before_create()
                    return "verified"
                if local.name == "two.vtt":
                    if error == "REMOTE_UNKNOWN":
                        before_create()
                    raise UploadError(error)
                return "skipped"
            factory.return_value.upload.side_effect = transfer
            self.assertEqual(task.main(), 2)
            expected_calls = 2 if error == "REMOTE_UNKNOWN" else 3
            self.assertEqual(factory.return_value.upload.call_count, expected_calls)
            self.assertEqual(factory.return_value.upload.call_args_list[0].args[1],
                             "koofr:Downloads/one/one.mp4")
        report.interrupted(self.path, "upload")
        return self.read()

    def test_untrusted_producer_does_not_receive_report_mount(self):
        runner = (ROOT / ".github/scripts/artifact-task-runner.sh").read_text()
        producer = runner.split("producer_output=", 1)[1].split("phase=upload", 1)[0]
        uploader = runner.split("phase=upload", 1)[1]
        self.assertNotIn("/report", producer)
        self.assertIn('"$report_dir:/report:rw"', uploader)
        self.assertIn('artifact_task.py" produced', producer)
        self.assertIn("artifact_task.py upload", uploader)

    def test_success_distinguishes_uploaded_and_existing_verified_files(self):
        report.initialize(self.path)
        report.produced(self.path, ["video.mp4", "video.en.vtt"])
        report.begin_upload(self.path, "video.en.vtt", 1)
        report.record_upload(self.path, "video.en.vtt", "verified", 1)
        report.begin_upload(self.path, "video.mp4", 0)
        report.record_upload(self.path, "video.mp4", "skipped", 0)
        report.complete(self.path)

        value = self.read()
        self.assertEqual(value["status"], "succeeded")
        self.assertEqual(value["outcome"], "uploaded")
        self.assertEqual(value["stage"], "complete")
        self.assertEqual(value["artifact_count"], 2)
        self.assertEqual(value["uploaded_count"], 1)
        self.assertEqual(value["skipped_count"], 1)
        self.assertEqual(value["verified_files"],
                         ["Uploaded:video.en.vtt", "Skipped:video.mp4"])
        info = self.path.stat()
        if os.name != "nt":
            self.assertEqual(info.st_mode & 0o777, 0o600)
            self.assertEqual(info.st_nlink, 1)
        self.assertLess(info.st_size, 3500)

    def test_unknown_upload_preserves_verified_and_unattempted_counts(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4", "two.vtt", "three.vtt"])
        report.begin_upload(self.path, "one.mp4", 2)
        report.record_upload(self.path, "one.mp4", "verified", 2)
        report.begin_upload(self.path, "two.vtt", 1)
        report.fail(self.path, "upload", "REMOTE_UNKNOWN", unknown=True)

        value = self.read()
        self.assertEqual(value["status"], "unknown")
        self.assertEqual(value["outcome"], "partial")
        self.assertEqual(value["uploaded_count"], 1)
        self.assertEqual(value["not_attempted_count"], 1)
        self.assertEqual(value["unknown_file"], "two.vtt")
        self.assertEqual(value["reason"], "REMOTE_UNKNOWN")
        self.assertEqual(value["resume_condition"], "reconcile_original_attempt_no_replay")
        self.assertIn("不要直接重试", value["summary"])

    def test_known_conflict_is_partial_not_unknown(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4", "two.vtt", "three.vtt"])
        report.begin_upload(self.path, "one.mp4", 2)
        report.record_upload(self.path, "one.mp4", "verified", 2)
        report.begin_upload(self.path, "two.vtt", 1)
        report.fail(self.path, "upload", "DESTINATION_CONFLICT")

        value = self.read()
        self.assertEqual(value["status"], "failed")
        self.assertEqual(value["outcome"], "partial")
        self.assertEqual(value["reason"], "DESTINATION_CONFLICT")
        self.assertEqual(value["resume_condition"], "rerun_task_after_review")
        self.assertEqual(value["uploaded_count"], 1)
        self.assertEqual(value["failed_file"], "two.vtt")
        self.assertEqual(value["unknown_file"], "")
        self.assertEqual(value["not_attempted_count"], 1)

    def test_interrupted_transfer_is_unknown_but_unstarted_files_are_not_attempted(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4", "two.vtt"])
        report.begin_upload(self.path, "one.mp4", 1)
        report.interrupted(self.path, "upload")

        value = self.read()
        self.assertEqual(value["status"], "unknown")
        self.assertEqual(value["unknown_file"], "one.mp4")
        self.assertEqual(value["not_attempted_count"], 1)
        self.assertEqual(value["outcome"], "unknown")
        self.assertEqual(value["reason"], "UPLOAD_INTERRUPTED")
        self.assertEqual(value["resume_condition"], "reconcile_original_attempt_no_replay")

    def test_partial_upload_checkpoint_is_safe_to_rerun_after_review(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4", "two.vtt"])
        report.begin_upload(self.path, "one.mp4", 1)
        report.record_upload(self.path, "one.mp4", "verified", 1)

        value = self.read()
        self.assertEqual(value["status"], "unknown")
        self.assertEqual(value["outcome"], "partial")
        self.assertEqual(value["unknown_file"], "")
        self.assertEqual(value["resume_condition"], "rerun_task_after_review")

    def test_interruption_between_files_is_partial_and_retryable_after_review(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4", "two.vtt"])
        report.begin_upload(self.path, "one.mp4", 1)
        report.record_upload(self.path, "one.mp4", "verified", 1)
        report.interrupted(self.path, "upload")

        value = self.read()
        self.assertEqual(value["status"], "failed")
        self.assertEqual(value["outcome"], "partial")
        self.assertEqual(value["uploaded_count"], 1)
        self.assertEqual(value["not_attempted_count"], 1)
        self.assertEqual(value["failed_file"], "")
        self.assertEqual(value["unknown_file"], "")
        self.assertEqual(value["reason"], "UPLOAD_INTERRUPTED")
        self.assertEqual(value["resume_condition"], "rerun_task_after_review")

    def test_verified_business_success_survives_later_runner_failure(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4"])
        report.begin_upload(self.path, "one.mp4", 0)
        report.record_upload(self.path, "one.mp4", "verified", 0)
        report.fail(self.path, "upload", "RUNNER_INTERRUPTED")

        value = self.read()
        self.assertEqual(value["status"], "succeeded")
        self.assertEqual(value["outcome"], "uploaded")
        self.assertEqual(value["reason"], "")
        self.assertEqual(value["stage"], "complete")

    def test_complete_rejects_unverified_files(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4", "two.vtt"])
        report.begin_upload(self.path, "one.mp4", 1)
        report.record_upload(self.path, "one.mp4", "verified", 1)
        with self.assertRaisesRegex(ValueError, "not fully verified"):
            report.complete(self.path)
        value = self.read()
        self.assertNotEqual(value["status"], "succeeded")
        self.assertEqual(value["uploaded_count"], 1)
        self.assertEqual(value["not_attempted_count"], 1)

    def test_interruption_after_all_files_verified_preserves_success(self):
        report.initialize(self.path)
        report.produced(self.path, ["one.mp4"])
        report.begin_upload(self.path, "one.mp4", 0)
        report.record_upload(self.path, "one.mp4", "verified", 0)
        report.interrupted(self.path, "upload")

        value = self.read()
        self.assertEqual(value["status"], "succeeded")
        self.assertEqual(value["outcome"], "uploaded")
        self.assertEqual(value["stage"], "complete")
        self.assertEqual(value["reason"], "")

    def test_upload_adapter_preserves_unknown_and_never_attempts_later_file(self):
        value = self._run_upload("REMOTE_UNKNOWN")
        self.assertEqual(value["status"], "unknown")
        self.assertEqual(value["outcome"], "unknown")
        self.assertEqual(value["reason"], "REMOTE_UNKNOWN")
        self.assertEqual(value["artifact_count"], 3)
        self.assertEqual(value["uploaded_count"], 1)
        self.assertEqual(value["not_attempted_count"], 1)
        self.assertEqual(value["unknown_file"], "two.vtt")
        self.assertEqual(value["resume_condition"], "reconcile_original_attempt_no_replay")

    def test_upload_adapter_continues_after_known_conflict(self):
        value = self._run_upload("DESTINATION_CONFLICT")
        self.assertEqual(value["status"], "failed")
        self.assertEqual(value["outcome"], "partial")
        self.assertEqual(value["reason"], "DESTINATION_CONFLICT")
        self.assertEqual(value["artifact_count"], 3)
        self.assertEqual(value["uploaded_count"], 1)
        self.assertEqual(value["skipped_count"], 1)
        self.assertEqual(value["failed_count"], 4)
        self.assertEqual(value["not_attempted_count"], 0)
        self.assertEqual(value["failed_file"], "two.vtt")
        self.assertEqual(value["unknown_file"], "")
        self.assertIn("source:2:subtitles:upload:DESTINATION_CONFLICT", value["failures"])

    def test_signed_result_submits_the_exact_bounded_business_report(self):
        report.initialize(self.path)
        report.produced(self.path, ["video.mp4"])
        report.begin_upload(self.path, "video.mp4", 0)
        report.record_upload(self.path, "video.mp4", "verified", 0)
        report.complete(self.path)
        expected = self.read()

        class Reply:
            status = 200
            def __init__(self):
                self.body = io.BytesIO(b'{"result":"recorded"}')
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size=-1):
                return self.body.read(size)

        settings = {
            "RUNNER_TEMP": self.temp.name,
            "TASK_RESULT_FILE": str(self.path),
        }
        with patch.dict(os.environ, settings, clear=False), \
                patch.object(action, "configuration", return_value=(
                    "11111111-1111-4111-8111-111111111111",
                    "workflow-github-action",
                    "https://example.test/github/action/claim")), \
                patch.object(action, "github_token", return_value="signed-jwt"), \
                patch.object(action.OPENER, "open", return_value=Reply()) as opening:
            action.submit_result()
        payload = json.loads(opening.call_args.args[0].data)
        self.assertEqual(payload["result"], expected)
        self.assertNotIn("source_url", payload["result"])
        self.assertNotIn("destination", payload["result"])
        self.assertNotIn("RCLONE_CONFIG", payload["result"])

    def test_signed_result_retries_transient_http_failure_with_same_receipt(self):
        settings = self._prepare_signed_result()
        failure = urllib.error.HTTPError(
            "https://example.test/github/action/result", 503,
            "Service unavailable", {}, io.BytesIO(b""),
        )
        with patch.dict(os.environ, settings, clear=False), \
                patch.object(action, "configuration", return_value=(
                    "11111111-1111-4111-8111-111111111111",
                    "workflow-github-action",
                    "https://example.test/github/action/claim")), \
                patch.object(action, "github_token", return_value="signed-jwt") as token, \
                patch.object(action.OPENER, "open",
                             side_effect=[failure, _ResultReply("recorded")]) as opening, \
                patch.object(action.time, "sleep") as sleep:
            action.submit_result()

        requests = [call.args[0] for call in opening.call_args_list]
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0].data, requests[1].data)
        self.assertEqual(requests[0].headers, requests[1].headers)
        self.assertEqual(requests[0].full_url, requests[1].full_url)
        token.assert_called_once_with("workflow-github-action")
        self.assertEqual([call.args for call in sleep.call_args_list], [(1,)])

    def test_signed_result_recovers_lost_ack_with_idempotent_replay(self):
        settings = self._prepare_signed_result()
        with patch.dict(os.environ, settings, clear=False), \
                patch.object(action, "configuration", return_value=(
                    "11111111-1111-4111-8111-111111111111",
                    "workflow-github-action",
                    "https://example.test/github/action/claim")), \
                patch.object(action, "github_token", return_value="signed-jwt"), \
                patch.object(action.OPENER, "open",
                             side_effect=[OSError("response lost after commit"),
                                          _ResultReply("already_recorded")]) as opening, \
                patch.object(action.time, "sleep") as sleep:
            action.submit_result()

        requests = [call.args[0] for call in opening.call_args_list]
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0].data, requests[1].data)
        self.assertEqual(requests[0].headers, requests[1].headers)
        self.assertEqual([call.args for call in sleep.call_args_list], [(1,)])

    def test_signed_result_exhausts_bounded_retries_as_unconfirmed(self):
        settings = self._prepare_signed_result()
        failures = [
            urllib.error.HTTPError(
                "https://example.test/github/action/result", 503,
                "Service unavailable", {}, io.BytesIO(b""),
            )
            for _ in range(4)
        ]
        with patch.dict(os.environ, settings, clear=False), \
                patch.object(action, "configuration", return_value=(
                    "11111111-1111-4111-8111-111111111111",
                    "workflow-github-action",
                    "https://example.test/github/action/claim")), \
                patch.object(action, "github_token", return_value="signed-jwt"), \
                patch.object(action.OPENER, "open", side_effect=failures) as opening, \
                patch.object(action.time, "sleep") as sleep:
            with self.assertRaisesRegex(action.SafeProtocolError, "result_unconfirmed"):
                action.submit_result()

        self.assertEqual(opening.call_count, 4)
        self.assertEqual([call.args for call in sleep.call_args_list],
                         [(1,), (2,), (4,)])

    def test_signed_result_does_not_retry_permanent_denial(self):
        settings = self._prepare_signed_result()
        failure = urllib.error.HTTPError(
            "https://example.test/github/action/result", 403,
            "Forbidden", {}, io.BytesIO(b""),
        )
        with patch.dict(os.environ, settings, clear=False), \
                patch.object(action, "configuration", return_value=(
                    "11111111-1111-4111-8111-111111111111",
                    "workflow-github-action",
                    "https://example.test/github/action/claim")), \
                patch.object(action, "github_token", return_value="signed-jwt"), \
                patch.object(action.OPENER, "open", side_effect=failure) as opening, \
                patch.object(action.time, "sleep") as sleep:
            with self.assertRaisesRegex(action.SafeProtocolError, "result_http_403"):
                action.submit_result()

        self.assertEqual(opening.call_count, 1)
        sleep.assert_not_called()

    def test_report_bounds_verified_file_names_and_signed_payload_size(self):
        names = [
            "媒体文件-" + str(index) + "-" + "长" * 90 + ".mp4"
            for index in range(12)
        ]
        report.initialize(self.path)
        report.produced(self.path, names)
        for index, name in enumerate(names):
            report.begin_upload(self.path, name, len(names) - index - 1)
            report.record_upload(self.path, name, "verified", len(names) - index - 1)
        report.complete(self.path)
        value = self.read()
        self.assertEqual(value["uploaded_count"], 12)
        self.assertEqual(len(value["verified_files"]), 4)
        self.assertTrue(value["verified_files_truncated"])
        self.assertEqual(len(set(value["verified_files"])), 4)
        self.assertTrue(all(len(name) <= 48 and name.endswith(".mp4")
                            for name in value["verified_files"]))
        self.assertLess(self.path.stat().st_size, 3500)

    def test_batch_report_with_long_unicode_and_failures_stays_signable(self):
        names = ["🎬" * 80 + str(index) + ".mp4" for index in range(6)]
        failures = [f"source:{i}:subtitles:produce:" + "A" * 80 for i in range(1, 6)]
        report.produced(self.path, names, failures=failures)
        for i, name in enumerate(names[:4]):
            report.begin_upload(self.path, name, len(names) - i - 1)
            report.record_upload(self.path, name, "verified", len(names) - i - 1)
        report.begin_upload(self.path, names[4], 1)
        report.record_batch_failure(self.path, names[4], "DESTINATION_CONFLICT", 1,
                                    "source:5:video:upload:DESTINATION_CONFLICT")
        report.begin_upload(self.path, names[5], 0)
        report.fail(self.path, "upload", "REMOTE_UNVERIFIED", unknown=True)
        value = self.read()
        payload = json.dumps({"attemptId": "11111111-1111-4111-8111-111111111111",
                              "result": value}, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(payload), 4096)
        self.assertEqual(value["outcome"], "unknown")
        self.assertEqual(value["uploaded_count"], 4)
        self.assertEqual(value["failed_count"], 6)
        self.assertEqual(len(set(value["verified_files"])), 4)
        self.assertTrue(value["failures_truncated"])

    def test_report_limits_match_worker_utf16_lengths(self):
        names = ["x" * 34 + "🎞.mkv", "x" * 43 + "🎬.mkv", "x" * 42 + "🎬🎬.vtt"]
        report.produced(self.path, names, failures=[])
        report.record_upload(self.path, names[0], "verified", 2)
        report.record_batch_failure(self.path, names[1], "DESTINATION_CONFLICT", 1,
                                    "source:2:video:upload:DESTINATION_CONFLICT")
        report.begin_upload(self.path, names[2], 0)
        value = self.read()
        for name in [*value["verified_files"], value["failed_file"], value["unknown_file"]]:
            self.assertLessEqual(len(name.encode("utf-16-le")) // 2, 48, name)
        self.assertTrue(value["verified_files"][0].endswith(".mkv"))
        self.assertEqual([value["uploaded_count"], value["failed_count"]], [1, 1])

    def test_media_download_output_contract_is_closed(self):
        source = (ROOT / ".github/workflows/media-download.yml").read_text()
        line = next(line for line in source.splitlines()
                    if line.startswith("  WORKFLOW_ACTION_OUTPUT_SCHEMA: "))
        schema = json.loads(line.split(": ", 1)[1].strip("'"))
        self.assertIn("WORKFLOW_ACTION_OUTPUT_KIND: structured", source)
        self.assertEqual(
            source.count("TASK_RESULT_FILE: ${{ runner.temp }}/artifact-task-result.json"), 3
        )
        self.assertIn("python3 .github/scripts/github_action.py result", source)
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), set(report._default()))
        self.assertEqual(
            schema["properties"]["status"]["enum"],
            ["succeeded", "failed", "unknown"],
        )
        self.assertEqual(schema["properties"]["verified_files"]["maxItems"], 4)
        self.assertEqual(schema["properties"]["verified_files"]["items"]["maxLength"], 48)
        self.assertEqual(schema["properties"]["summary"]["maxLength"], 120)
        self.assertEqual(schema["properties"]["reason"]["maxLength"], 80)
        self.assertEqual(schema["properties"]["resume_condition"]["maxLength"], 80)
        self.assertEqual(
            schema["properties"]["outcome"]["enum"],
            ["uploaded", "partial", "unknown", "failed"],
        )


if __name__ == "__main__":
    unittest.main()
