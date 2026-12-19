"""File producer/consumer share a reference, not a Runner or its credentials."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import file_handoff as handoff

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
        aws = patch.object(handoff.shutil, "which", return_value="/usr/bin/aws")
        aws.start()
        self.addCleanup(aws.stop)

    def test_upload_and_download_share_reference_without_credentials(self):
        name = "payload.bin"
        payload = b"standalone file"
        path = self.root / name
        path.write_bytes(payload)
        ref = {"file_key": f"files/{ATTEMPT}/{name}", "size_bytes": len(payload),
               "sha256": hashlib.sha256(payload).hexdigest()}

        def run(args, **kwargs):
            op = args[2]
            self.assertEqual(kwargs["env"]["AWS_MAX_ATTEMPTS"], "1")
            self.assertNotIn("RCLONE_CONFIG_CONTENT", kwargs["env"])
            if op == "put-object":
                self.assertEqual(kwargs["env"]["AWS_ACCESS_KEY_ID"], "synthetic-upload")
                self.assertEqual(args[-2:], ["--if-none-match", "*"])
                self.assertEqual(Path(args[args.index("--body") + 1]).read_bytes(), payload)
                return subprocess.CompletedProcess(args, 0, b'{"ETag":"fixture"}', b'')
            self.assertEqual(kwargs["env"]["AWS_ACCESS_KEY_ID"], "synthetic-read")
            if op == "head-object":
                return subprocess.CompletedProcess(args, 0, json.dumps(
                    {"ContentLength": len(payload), "ETag": "fixture"}).encode(), b'')
            self.assertEqual(args[-3:-1], ["--if-match", "fixture"])
            Path(args[-1]).write_bytes(payload)
            return subprocess.CompletedProcess(args, 0, b'{}', b'')

        self.assertEqual(handoff.R2(VALUES, "UPLOAD", run).put(path, ATTEMPT), ref)
        downloaded = self.root / "download"
        downloaded.mkdir()
        actual = handoff.R2(VALUES, "READ", run).get(ref, downloaded)
        self.assertEqual(actual.name, name)
        self.assertEqual(actual.read_bytes(), payload)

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

    def test_content_mismatch_rejected(self):
        ref = handoff.reference("files/" + ATTEMPT + "/archive.zip", 3, "a"*64)
        def run(args, **kwargs):
            if args[2] == "head-object":
                return subprocess.CompletedProcess(args, 0, b'{"ContentLength":3,"ETag":"fixture"}', b"")
            Path(args[-1]).write_bytes(b"bad")
            return subprocess.CompletedProcess(args, 0, b"{}", b"")
        with self.assertRaisesRegex(handoff.HandoffError, "FILE_CONTENT_MISMATCH"):
            handoff.R2(VALUES, "READ", run).get(ref, self.root)
        with patch.object(handoff.R2, "call") as call:
            call.return_value = {"ContentLength": 4, "ETag": "fixture"}
            with self.assertRaisesRegex(handoff.HandoffError, "FILE_CONTENT_MISMATCH"):
                handoff.R2(VALUES, "READ", run).get(ref, self.root)
            call.assert_called_once_with("head-object", ref["file_key"])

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

if __name__ == "__main__":
    unittest.main()
