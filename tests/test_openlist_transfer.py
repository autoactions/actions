"""Deterministic OpenList Task behavior; all network and storage are synthetic."""
import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/openlist_transfer.py"
SPEC = importlib.util.spec_from_file_location("openlist_transfer", SCRIPT)
transfer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(transfer)

ATTEMPT = "11111111-1111-4111-8111-111111111111"
SOURCE_BASE = "/PikPak/Offline"
SOURCE_DIR = SOURCE_BASE + "/_openlist-transfer-" + ATTEMPT
DEST_DIR = "/Koofr/Downloads"
FILE_NAME = "rfc1149.txt"
SOURCE_FILE = SOURCE_DIR + "/" + FILE_NAME
DEST_FILE = DEST_DIR + "/" + FILE_NAME
CONTENT = b"synthetic file content\n"
SHA256 = hashlib.sha256(CONTENT).hexdigest()


class FakeAPI:
    def __init__(self, source_hash=SHA256, destination_hash=SHA256,
                 submission_error=None, target_exists=False,
                 destination_mount="/Koofr", destination_driver="WebDav"):
        self.source_hash = source_hash
        self.destination_hash = destination_hash
        self.submission_error = submission_error
        self.target_exists = target_exists
        self.destination_mount = destination_mount
        self.destination_driver = destination_driver
        self.source_present = True
        self.calls = []
        self.copy_calls = 0
        self.download_calls = 0
        self.remove_calls = 0

    def storages(self):
        return [
            {"mount_path": "/PikPak", "driver": "PikPak", "disabled": False},
            {"mount_path": self.destination_mount, "driver": self.destination_driver,
             "disabled": False},
        ]

    def list_dir(self, path):
        self.calls.append(("list", path))
        if path == SOURCE_BASE:
            return []
        if path == SOURCE_DIR:
            return ([{"name": FILE_NAME, "is_dir": False, "size": len(CONTENT)}]
                    if self.source_present else [])
        if path == DEST_DIR:
            return ([{"name": FILE_NAME, "is_dir": False, "size": len(CONTENT)}]
                    if self.target_exists else [])
        return []

    def find_name(self, path, name):
        self.calls.append(("find", path, name))
        if path == SOURCE_BASE:
            return None
        if path == DEST_DIR and name == FILE_NAME and self.target_exists:
            return {"name": FILE_NAME, "is_dir": False, "size": len(CONTENT)}
        if path == SOURCE_DIR and name == FILE_NAME and self.source_present:
            return {"name": FILE_NAME, "is_dir": False, "size": len(CONTENT)}
        return None

    def get_file(self, path):
        self.calls.append(("get", path))
        if path == SOURCE_FILE and self.source_present:
            return {"is_dir": False, "size": len(CONTENT), "hash_info": {"sha256": self.source_hash}}
        if path == DEST_FILE and self.target_exists:
            return {"is_dir": False, "size": len(CONTENT), "hash_info": {"sha256": self.destination_hash}}
        raise transfer.TransferError("file_inspection", "not_found")

    def call(self, route, method="GET", payload=None, query=None):
        self.calls.append((route, method, payload, query))
        if route == "/api/public/offline_download_tools":
            return ["PikPak"]
        if route == "/api/fs/mkdir":
            return {}
        if route == "/api/fs/add_offline_download":
            self.download_calls += 1
            if self.submission_error:
                raise self.submission_error
            return {"tasks": [{"id": "download-task-1"}]}
        if route == "/api/task/offline_download/info":
            return {"id": query["tid"], "state": "succeeded"}
        if route == "/api/fs/copy":
            self.copy_calls += 1
            self.target_exists = True
            return {"tasks": [{"id": "copy-task-1"}]}
        if route == "/api/task/copy/info":
            return {"id": query["tid"], "state": "succeeded"}
        if route == "/api/fs/remove":
            self.remove_calls += 1
            self.source_present = False
            return {}
        raise AssertionError(route)


class OpenListTransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"RUNNER_TEMP": self.temp.name}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.temp.cleanup)

    def receipt(self):
        return transfer.Receipt(ATTEMPT)

    def values(self, delete=False):
        return {
            "attempt_id": ATTEMPT,
            "url": "https://example.test/file.txt?token=private",
            "source_base": SOURCE_BASE,
            "destination_dir": DEST_DIR,
            "delete_source": delete,
        }

    def run_fake(self, api, delete=False):
        transfer.run_transfer(api, self.values(delete), self.receipt())

    def test_inputs_reject_non_https_and_path_traversal(self):
        env = {
            "ATTEMPT_ID": ATTEMPT,
            "TRANSFER_URL": "http://example.test/file",
            "SOURCE_PATH": SOURCE_BASE,
            "DESTINATION_PATH": DEST_DIR,
            "DELETE_SOURCE": "false",
        }
        with self.assertRaises(transfer.TransferError):
            transfer.validate_inputs(env)
        env["TRANSFER_URL"] = "https://example.test/file"
        env["SOURCE_PATH"] = "/PikPak/../other"
        with self.assertRaises(transfer.TransferError):
            transfer.validate_inputs(env)

    def test_driver_resolution_uses_longest_mount_prefix(self):
        storages = [
            {"mount_path": "/", "driver": "Local", "disabled": False},
            {"mount_path": "/PikPak", "driver": "PikPak", "disabled": False},
        ]
        self.assertEqual(transfer.storage_for_path(storages, SOURCE_BASE), ("/PikPak", "pikpak"))
        self.assertEqual(transfer.storage_for_path(storages, "/PikPak2/file"), ("/", "local"))

    def test_koofr_webdav_mount_is_accepted_and_other_webdav_mount_is_rejected(self):
        api = FakeAPI()
        transfer.check_mounts(api, SOURCE_BASE, DEST_DIR)

        other_webdav = FakeAPI(destination_mount="/Other")
        with self.assertRaisesRegex(transfer.TransferError, "expected_pikpak_to_koofr"):
            transfer.check_mounts(other_webdav, SOURCE_BASE, "/Other/Downloads")

    def test_delete_only_after_copy_task_and_matching_hash(self):
        api = FakeAPI()
        self.run_fake(api, delete=True)
        routes = [call[0] for call in api.calls if isinstance(call[0], str) and call[0].startswith("/api/")]
        self.assertEqual(api.download_calls, 1)
        self.assertEqual(api.copy_calls, 1)
        self.assertEqual(api.remove_calls, 1)
        self.assertLess(routes.index("/api/task/copy/info"), routes.index("/api/fs/remove"))
        result = json.loads((Path(self.temp.name) / transfer.RESULT_FILE_NAME).read_text())
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["integrity"]["digest"], SHA256)
        self.assertTrue(result["source_deleted"])
        self.assertNotIn("private", json.dumps(result))

    def test_default_preserves_source_and_never_calls_remove(self):
        api = FakeAPI()
        self.run_fake(api, delete=False)
        self.assertEqual(api.remove_calls, 0)
        self.assertTrue(api.source_present)

    def test_hash_mismatch_fails_before_source_removal(self):
        api = FakeAPI(destination_hash="0" * 64)
        with self.assertRaises(transfer.TransferError):
            self.run_fake(api, delete=True)
        self.assertEqual(api.remove_calls, 0)
        self.assertTrue(api.source_present)

    def test_existing_identical_target_skips_copy(self):
        api = FakeAPI(target_exists=True)
        self.run_fake(api, delete=False)
        self.assertEqual(api.copy_calls, 0)
        self.assertEqual(api.remove_calls, 0)

    def test_ambiguous_download_submission_is_not_replayed(self):
        api = FakeAPI(submission_error=transfer.TransferError("openlist_api", "request_unavailable"))
        with self.assertRaises(transfer.TransferError) as raised:
            self.run_fake(api, delete=True)
        self.assertEqual(raised.exception.status, "unknown")
        self.assertEqual(api.download_calls, 1)
        self.assertEqual(api.copy_calls, 0)
        self.assertEqual(api.remove_calls, 0)

    def test_stream_hashing_is_bounded_and_does_not_forward_auth(self):
        class Reply(io.BytesIO):
            status = 200
        reply = Reply(CONTENT)
        with mock.patch.object(transfer.FILE_OPENER, "open", return_value=reply) as opening:
            result = transfer.stream_sha256("https://files.example.test/object", len(CONTENT),
                                            time_monotonic() + 30)
        self.assertEqual(result, SHA256)
        self.assertNotIn("Authorization", dict(opening.call_args.args[0].header_items()))
        self.assertTrue(reply.closed)


def time_monotonic():
    import time
    return time.monotonic()


if __name__ == "__main__":
    unittest.main()
