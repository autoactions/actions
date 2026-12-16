"""File producer/consumer share a reference, not a Runner or its credentials."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import file_handoff as handoff
import artifact_task as task
import artifact_task_report as report

ATTEMPT = "11111111-1111-4111-8111-111111111111"
VALUES = {"R2_ENDPOINT": "https://" + "a" * 32 + ".r2.cloudflarestorage.com",
          "R2_UPLOAD_ACCESS_KEY_ID": "synthetic-upload",
          "R2_UPLOAD_SECRET_ACCESS_KEY": "synthetic-secret",
          "R2_READ_ACCESS_KEY_ID": "synthetic-read",
          "R2_READ_SECRET_ACCESS_KEY": "synthetic-read-secret"}


class FileHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.report = self.root / "result.json"
        env = patch.dict(os.environ, {"TASK_RESULT_FILE": str(self.report)})
        env.start()
        self.addCleanup(env.stop)
        aws = patch.object(handoff.shutil, "which", return_value="/usr/bin/aws")
        aws.start()
        self.addCleanup(aws.stop)

    def test_both_producers_use_same_consumer_and_keep_existing_direct_request(self):
        for kind, source in [("web-screenshot", "https://example.com/"),
                             ("feishu-export", "https://example.feishu.cn/wiki/abcdefgh")]:
            with self.subTest(kind=kind):
                self.assertNotIn("destination_dir", task.validate(kind, {"source_url": source}, True))
                self.assertEqual(task.validate(kind, {"source_url": source, "destination_dir": "old"})["destination_dir"], "old")
                name = handoff.NAMES[kind]
                payload = kind.encode()
                path = self.root / name
                path.write_bytes(payload)
                ref = {"file_key": "files/" + ATTEMPT + "/" + name,
                       "size_bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
                def run(args, **kwargs):
                    op = args[2]
                    self.assertEqual(kwargs["env"]["AWS_MAX_ATTEMPTS"], "1")
                    self.assertNotIn("RCLONE_CONFIG_CONTENT", kwargs["env"])
                    if op == "put-object":
                        self.assertEqual(kwargs["env"]["AWS_ACCESS_KEY_ID"], "synthetic-upload")
                        self.assertIn("--if-none-match", args)
                        self.assertEqual(Path(args[args.index("--body")+1]).read_bytes(), payload)
                        return subprocess.CompletedProcess(args, 0, b'{"ETag":"fixture"}', b'')
                    self.assertEqual(kwargs["env"]["AWS_ACCESS_KEY_ID"], "synthetic-read")
                    if op == "head-object":
                        return subprocess.CompletedProcess(args, 0, json.dumps({"ContentLength": len(payload), "ETag": "fixture"}).encode(), b'')
                    self.assertEqual(args[-2], "fixture")
                    Path(args[-1]).write_bytes(payload)
                    return subprocess.CompletedProcess(args, 0, b'{}', b'')
                report.produced(None, [name])
                produced = handoff.produce(kind, self.root, handoff.R2(VALUES, "UPLOAD", run), ATTEMPT)
                self.assertEqual(produced, ref)
                actual = json.loads(self.report.read_text())
                self.assertEqual(actual["status"], "succeeded")
                self.assertEqual({k: actual[k] for k in ref}, ref)
                self.assertLess(len(json.dumps(actual)), 3500)
                downloaded = self.root / ("download-" + kind)
                downloaded.mkdir()
                store = Mock()
                store.upload.return_value = "verified"
                handoff.archive(ref, "reports", handoff.R2(VALUES, "READ", run),
                                store, "koofr:archive", downloaded)
                store.upload.assert_called_once_with(downloaded / name, "koofr:archive/reports/" + name)
                self.assertEqual((downloaded / name).read_bytes(), payload)
                self.assertEqual(json.loads(self.report.read_text())["status"], "succeeded")

    def test_reference_and_success_are_atomic_and_survive_interruption(self):
        payload = b"fixture"
        name = "screenshot.png"
        (self.root / name).write_bytes(payload)
        ref = handoff.reference("files/" + ATTEMPT + "/" + name,
                                len(payload), hashlib.sha256(payload).hexdigest())
        client = Mock()
        client.put.return_value = ref
        report.produced(None, [name])
        writes = []
        write = report._write
        def capture(path, value):
            writes.append(dict(value))
            return write(path, value)
        with patch.object(report, "_write", side_effect=capture):
            handoff.produce("web-screenshot", self.root, client, ATTEMPT)
        successes = [value for value in writes if value["status"] == "succeeded"]
        self.assertEqual(len(successes), 1)
        self.assertEqual({key: successes[0][key] for key in ref}, ref)
        report.interrupted(None, "complete")
        actual = json.loads(self.report.read_text())
        self.assertEqual({key: actual[key] for key in ref}, ref)
        self.assertEqual(actual["status"], "succeeded")

    def test_receipt_write_failure_is_unknown_after_successful_put(self):
        name = "screenshot.png"
        (self.root / name).write_bytes(b"fixture")
        ref = handoff.reference("files/" + ATTEMPT + "/" + name, 7,
                                hashlib.sha256(b"fixture").hexdigest())
        client = Mock()
        client.put.return_value = ref
        report.produced(None, [name])
        with patch.object(report, "record_upload", side_effect=OSError):
            with self.assertRaisesRegex(handoff.HandoffError, "R2_OUTCOME_UNKNOWN"):
                handoff.produce("web-screenshot", self.root, client, ATTEMPT)
        client.put.assert_called_once()
        report.fail(None, "upload", "R2_OUTCOME_UNKNOWN", unknown=True)
        value = json.loads(self.report.read_text())
        self.assertEqual(value["status"], "unknown")
        self.assertEqual(value["reason"], "R2_OUTCOME_UNKNOWN")
        self.assertNotIn("file_key", value)

    def test_missing_denied_conflict_and_timeout_are_not_replayed(self):
        for code, expected in [("NoSuchKey", "FILE_MISSING_OR_EXPIRED"), ("403", "FILE_ACCESS_DENIED"),
                               ("PreconditionFailed", "FILE_CONFLICT"), ("Other", "R2_READ_UNAVAILABLE")]:
            run = Mock(return_value=subprocess.CompletedProcess([], 1, b"", f"error ({code}) when calling".encode()))
            with self.assertRaisesRegex(handoff.HandoffError, expected):
                handoff.R2(VALUES, "READ", run).call("head-object", "files/key")
            run.assert_called_once()
        run = Mock(side_effect=subprocess.TimeoutExpired("aws", 1))
        with self.assertRaisesRegex(handoff.HandoffError, "R2_OUTCOME_UNKNOWN"):
            handoff.R2(VALUES, "UPLOAD", run).call("put-object", "files/key")
        run.assert_called_once()

    def test_content_mismatch_never_archives(self):
        ref = handoff.reference("files/" + ATTEMPT + "/archive.zip", 3, "a"*64)
        def run(args, **kwargs):
            if args[2] == "head-object":
                return subprocess.CompletedProcess(args, 0, b'{"ContentLength":3,"ETag":"fixture"}', b"")
            Path(args[-1]).write_bytes(b"bad")
            return subprocess.CompletedProcess(args, 0, b"{}", b"")
        store = Mock()
        with self.assertRaisesRegex(handoff.HandoffError, "FILE_CONTENT_MISMATCH"):
            handoff.archive(ref, "reports", handoff.R2(VALUES, "READ", run), store, "koofr:archive", self.root)
        store.upload.assert_not_called()

    def test_untrusted_reference_and_local_file_rejected_before_io(self):
        run = Mock()
        client = handoff.R2(VALUES, "READ", run)
        for bad in ["/x", "files/" + ATTEMPT + "/../x", "https://example.com/a"]:
            with self.assertRaises(handoff.HandoffError):
                client.get({"file_key": bad, "size_bytes": 3, "sha256": "a"*64}, self.root)
        target = self.root / "target"
        target.write_bytes(b"abc")
        link = self.root / "link.png"
        link.symlink_to(target)
        with self.assertRaises(ValueError):
            client.put(link, ATTEMPT)
        run.assert_not_called()

    def test_workflow_boundaries_and_closed_reference_contract(self):
        for kind in handoff.NAMES:
            old = (ROOT / ".github/workflows" / (kind + ".yml")).read_text()
            new = (ROOT / ".github/workflows" / (kind + "-file.yml")).read_text()
            self.assertNotIn("WORKFLOW_ACTION_CONFIGURATION:", old)
            self.assertIn("R2_UPLOAD_ACCESS_KEY_ID", new)
            self.assertNotIn("RCLONE_CONFIG", new)
            self.assertLess(new.index("github_action.py claim"), new.index("github_action.py configuration"))
            self.assertIn("artifact-task-runner.sh " + kind + " handoff", new)
            schema = json.loads(next(l for l in new.splitlines() if l.startswith("  WORKFLOW_ACTION_OUTPUT_SCHEMA: ")).split(": ",1)[1].strip("'"))
            self.assertTrue({"file_key","size_bytes","sha256"} <= set(schema["properties"]))
        consumer = (ROOT / ".github/workflows/file-archive.yml").read_text()
        self.assertIn("R2_READ_ACCESS_KEY_ID", consumer)
        self.assertNotIn("R2_UPLOAD_ACCESS_KEY_ID", consumer)
        self.assertLess(consumer.index("github_action.py claim"), consumer.index("github_action.py configuration"))


if __name__ == "__main__":
    unittest.main()
