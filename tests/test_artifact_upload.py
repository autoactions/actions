"""Synthetic rclone contract tests; no network, Koofr, or credentials."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

if sys.platform == "win32":
    raise unittest.SkipTest("artifact upload runs on POSIX runners")

import fcntl

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from artifact_upload import RcloneArtifactStore, UploadError, approved_target


class FakeProcess:
    def __init__(self, data=b"", status=0):
        self.stdout = tempfile.TemporaryFile()
        self.stdout.write(data)
        self.stdout.seek(0)
        self.status = status

    def wait(self, timeout=None):
        return self.status

    def poll(self):
        return self.status


class FakeRclone:
    def __init__(self):
        self.files = {}
        self.calls = []
        self.fail_after_write = False
        self.fail_before_write = False
        self.fail_listing = False
        self.fail_after_delete = False
        self.fail_before_delete = False
        self.hashes = True
        self.concurrent_content = None

    def run(self, argv, **kwargs):
        args = argv[argv.index("--log-level") + 2:]
        self.calls.append(args)
        if args[0] == "mkdir":
            return subprocess.CompletedProcess(argv, 0)
        if args[0] == "lsjson":
            if self.fail_listing:
                return subprocess.CompletedProcess(argv, 1, b"")
            directory = args[1].split(":", 1)[1]
            rows = []
            prefix = directory + "/"
            for path, content in self.files.items():
                if path.startswith(prefix) and "/" not in path[len(prefix):]:
                    row = {"Path": path[len(prefix):], "Name": path[len(prefix):],
                           "Size": len(content), "IsDir": False}
                    if self.hashes:
                        row["Hashes"] = {"md5": hashlib.md5(content).hexdigest()}
                    rows.append(row)
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows).encode())
        if args[0] == "deletefile":
            if self.fail_before_delete:
                return subprocess.CompletedProcess(argv, 1)
            del self.files[args[1].split(":", 1)[1]]
            return subprocess.CompletedProcess(argv, int(self.fail_after_delete))
        if args[0] == "copyto":
            remote, target = args[1:]
            Path(target).write_bytes(self.files[remote.split(":", 1)[1]])
            return subprocess.CompletedProcess(argv, 0)
        raise AssertionError(args)

    def create(self, source, directory, filename):
        self.calls.append(["create", str(source), directory+"/"+filename])
        target = directory+"/"+filename
        if self.concurrent_content is not None:
            self.files[target] = self.concurrent_content
        if self.fail_before_write or any(k.casefold() == target.casefold() for k in self.files):
            raise UploadError("REMOTE_UNKNOWN")
        self.files[target] = Path(source).read_bytes()
        if self.fail_after_write:
            raise UploadError("REMOTE_UNKNOWN")

    def popen(self, argv, **kwargs):
        path = argv[-1].split(":", 1)[1]
        return FakeProcess(self.files[path])


class ArtifactUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = self.root / "rclone.conf"
        self.config.write_text("synthetic", encoding="utf-8")
        self.config.chmod(0o600)
        self.source = self.root / "archive.zip"
        self.source.write_bytes(b"first archive")
        self.backend = FakeRclone()
        self.store = RcloneArtifactStore(
            sys.executable, str(self.config), "koofr",
            run=self.backend.run, popen=self.backend.popen, create=self.backend.create)

    def tearDown(self):
        self.temp.cleanup()

    def test_first_upload_and_same_content_rerun(self):
        target = "koofr:Downloads/spec200/archive.zip"
        self.assertEqual("verified", self.store.upload(self.source, target))
        self.assertEqual("skipped", self.store.upload(self.source, target))
        self.assertEqual(b"first archive",
                         self.backend.files["Downloads/spec200/archive.zip"])

    def test_media_manifest_digest_mismatch_refuses_remote_operations(self):
        original_digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.source.write_bytes(b"other archive")
        with self.assertRaisesRegex(UploadError, "LOCAL_UNVERIFIED"):
            self.store.upload(self.source, "koofr:Downloads/media/archive.zip",
                              expected_sha256=original_digest)
        self.assertEqual(self.backend.calls, [])

    def test_media_checkpoints_only_when_about_to_create(self):
        target = "koofr:Downloads/media/archive.zip"
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        checkpoints = []
        def before_create():
            checkpoints.append([call[0] for call in self.backend.calls])
        self.backend.fail_listing = True
        with self.assertRaisesRegex(UploadError, "REMOTE_PRECHECK_FAILED"):
            self.store.upload(self.source, target, expected_sha256=digest, before_create=before_create)
        self.assertEqual(checkpoints, [])
        self.backend.fail_listing = False
        self.backend.calls.clear()
        self.assertEqual(self.store.upload(self.source, target, expected_sha256=digest,
                                           before_create=before_create), "verified")
        self.assertEqual(checkpoints, [["mkdir", "lsjson"]])
        self.assertEqual(self.store.upload(self.source, target, expected_sha256=digest,
                                           before_create=before_create), "skipped")
        self.assertEqual(checkpoints, [["mkdir", "lsjson"]])

    def test_same_size_different_content_is_conflict_without_write(self):
        target = "koofr:Downloads/spec200/archive.zip"
        self.backend.files["Downloads/spec200/archive.zip"] = b"other archive"
        self.assertEqual(len(b"other archive"), len(b"first archive"))
        with self.assertRaisesRegex(UploadError, "DESTINATION_CONFLICT"):
            self.store.upload(self.source, target)
        self.assertEqual(b"other archive",
                         self.backend.files["Downloads/spec200/archive.zip"])

    def test_inspect_reads_verified_remote_without_local_file_or_writes(self):
        target = "koofr:Downloads/spec200/archive.zip"
        self.store.upload(self.source, target)
        self.source.unlink()
        self.backend.calls.clear()
        self.assertEqual({"size": len(b"first archive"),
                          "md5": hashlib.md5(b"first archive").hexdigest()},
                         self.store.inspect(target))
        self.assertEqual(["lsjson"], [c[0] for c in self.backend.calls])
        self.assertIsNone(self.store.inspect("koofr:Downloads/spec200/missing.zip"))
        self.backend.fail_listing = True
        with self.assertRaisesRegex(UploadError, "REMOTE_UNKNOWN"):
            self.store.inspect(target)

    def test_remote_without_hash_is_read_and_hashed(self):
        target = "koofr:Downloads/spec200/archive.zip"
        self.backend.hashes = False
        self.backend.files["Downloads/spec200/archive.zip"] = b"first archive"
        self.assertEqual("skipped", self.store.upload(self.source, target))
        self.assertTrue(any(call[0] == "lsjson" for call in self.backend.calls))

    def test_upload_outcome_unknown_is_reconciled_by_actual_remote_content(self):
        target = "koofr:Downloads/spec200/archive.zip"
        self.backend.fail_after_write = True
        self.assertEqual("verified", self.store.upload(self.source, target))

    def test_transfer_uses_remaining_session_budget_not_listing_timeout(self):
        observed = []
        def run(argv, **kwargs):
            args = argv[argv.index("--log-level") + 2:]
            observed.append((args[0], kwargs["timeout"]))
            return self.backend.run(argv, **kwargs)

        self.store.run = run
        def create(source, directory, filename):
            observed.append(("create", self.store._remaining()))
            return self.backend.create(source, directory, filename)
        self.store.create = create
        self.store.deadline = time.monotonic() + 180
        self.assertEqual("verified", self.store.upload(
            self.source, "koofr:Downloads/spec200/archive.zip"))
        self.assertTrue(all(t <= 60 for verb, t in observed if verb != "create"))
        self.assertTrue(any(verb == "create" and 60 < t <= 180 for verb, t in observed))
        self.backend.calls.clear()
        self.store.deadline = time.monotonic() - 1
        with self.assertRaisesRegex(UploadError, "REMOTE_UNKNOWN"):
            self.store.inspect("koofr:Downloads/spec200/archive.zip")
        self.assertEqual([], self.backend.calls)

    def test_failed_remote_listing_never_uploads(self):
        self.backend.fail_listing = True
        with self.assertRaisesRegex(UploadError, "REMOTE_UNKNOWN"):
            self.store.upload(self.source, "koofr:Downloads/spec200/archive.zip")
        self.assertFalse(any(call[0] == "create" for call in self.backend.calls))

    def test_unconfirmed_upload_is_not_retried(self):
        self.backend.fail_before_write = True
        with self.assertRaisesRegex(UploadError, "REMOTE_UNKNOWN"):
            self.store.upload(self.source, "koofr:Downloads/spec200/archive.zip")
        self.assertEqual(1, sum(call[0] == "create" for call in self.backend.calls))
        self.assertEqual({}, self.backend.files)

    def test_same_local_target_is_locked_before_remote_operations(self):
        target = "koofr:Downloads/spec200/archive.zip"
        with patch("artifact_upload.tempfile.gettempdir", return_value=str(self.root)):
            lock_root = self.root / ("actions-upload-locks-" + str(os.getuid()))
            lock_root.mkdir(mode=0o700)
            import hashlib
            lock_path = lock_root / (hashlib.sha256(target.casefold().encode()).hexdigest() + ".lock")
            descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(UploadError, "DESTINATION_BUSY"):
                    self.store.upload(self.source, target)
            finally:
                os.close(descriptor)
        self.assertEqual([], self.backend.calls)

    def test_concurrent_creator_never_overwrites(self):
        target = "koofr:Downloads/spec200/archive.zip"
        self.backend.concurrent_content = b"concurrent winner"
        with self.assertRaisesRegex(UploadError, "DESTINATION_CONFLICT"):
            self.store.upload(self.source, target)
        self.assertEqual(b"concurrent winner", self.backend.files[target.split(":",1)[1]])

    def test_readback_uses_verified_receipt(self):
        target = "koofr:Downloads/spec200/archive.zip"
        self.store.upload(self.source, target)
        expected = self.store.inspect(target)
        output = self.root/"readback"
        self.store.download_verified(target, output, expected)
        self.assertEqual(self.source.read_bytes(), output.read_bytes())
        with self.assertRaisesRegex(UploadError, "REMOTE_UNVERIFIED"):
            self.store.download_verified(target, self.root/"bad", {**expected, "md5":"0"*32})
        self.assertFalse((self.root/"bad").exists())

    def test_list_members_filters_and_reads_missing_hash_once(self):
        self.backend.files.update({"Backups/Notion/auto.gpg": b"archive",
                                   "Backups/Notion/manual.gpg": b"manual"})
        self.backend.hashes = False
        self.assertEqual({"auto.gpg": {"size": 7, "md5": hashlib.md5(b"archive").hexdigest()}},
                         self.store.list_members("koofr:Backups/Notion", lambda name: name.startswith("auto")))
        self.assertEqual(["lsjson"], [c[0] for c in self.backend.calls])

    def test_delete_unknown_is_reconciled_without_replay(self):
        target = "koofr:Backups/Notion/archive.gpg"
        path = target.split(":", 1)[1]
        self.backend.files[path] = b"archive"
        expected = self.store.inspect(target)
        self.backend.fail_before_delete = True
        with self.assertRaisesRegex(UploadError, "RETENTION_DELETE_UNCONFIRMED"):
            self.store.delete_verified(target, expected)
        self.assertEqual(b"archive", self.backend.files[path])
        self.assertEqual(1, sum(c[0] == "deletefile" for c in self.backend.calls))
        self.backend.fail_before_delete = False
        self.backend.fail_after_delete = True
        self.backend.calls.clear()
        self.store.delete_verified(target, expected)
        self.assertIsNone(self.store.inspect(target))
        self.assertEqual(1, sum(c[0] == "deletefile" for c in self.backend.calls))

    def test_delete_changed_member_does_not_write(self):
        target = "koofr:Backups/Notion/archive.gpg"
        path = target.split(":", 1)[1]
        self.backend.files[path] = b"archive"
        expected = self.store.inspect(target)
        self.backend.files[path] = b"changed"
        with self.assertRaisesRegex(UploadError, "RETENTION_STATE_CHANGED"):
            self.store.delete_verified(target, expected)
        self.assertNotIn("deletefile", [c[0] for c in self.backend.calls])

    def test_target_validation(self):
        self.assertEqual(("koofr", "Downloads/spec200", "archive.zip"),
                         approved_target("koofr:Downloads/spec200/archive.zip"))
        for target in ("", "koofr:", "koofr:/Downloads/a", "koofr:Downloads/../a",
                       "koofr:Downloads/a:secret", "koofr:Downloads/CON"):
            with self.subTest(target=target), self.assertRaises(UploadError):
                approved_target(target)
        with self.assertRaisesRegex(UploadError, "DESTINATION_UNVERIFIED"):
            self.store.upload(self.source, "other:Downloads/a")


if __name__ == "__main__":
    unittest.main()
