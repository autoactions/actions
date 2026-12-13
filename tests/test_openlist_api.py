"""Deterministic OpenList Task behavior; all network and storage are synthetic."""
import importlib.util
import hashlib
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/openlist_api.py"
SPEC = importlib.util.spec_from_file_location("openlist_api", SCRIPT)
transfer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(transfer)

ATTEMPT = "11111111-1111-4111-8111-111111111111"
SOURCE_BASE = "/PikPak/fixture"
DEST_DIR = "/Koofr/Downloads"
FILE_NAME = "rfc1149.txt"
DEST_FILE = DEST_DIR + "/" + FILE_NAME
CONTENT = b"synthetic file content\n"
SHA256 = hashlib.sha256(CONTENT).hexdigest()


class OpenListTransferTests(unittest.TestCase):


    def test_native_api_deadline_caps_timeout_and_prevents_late_requests(self):
        api = transfer.OpenListAPI("synthetic")
        class Response(io.BytesIO):
            status = 200
        with mock.patch.object(transfer.time, "monotonic", return_value=100), \
             mock.patch.object(transfer.API_OPENER, "open", return_value=Response(b'{"code":200,"data":{}}')) as opening:
            self.assertEqual(api.call("/api/task/fixture", deadline=103), {})
            self.assertEqual(opening.call_args.kwargs["timeout"], 3)
            with self.assertRaisesRegex(transfer.TransferError, "request_deadline_before_start"):
                api.call("/api/task/fixture", deadline=100)
            opening.assert_called_once()
        with mock.patch.object(transfer.time, "monotonic", side_effect=[100, 104]), \
             mock.patch.object(transfer.API_OPENER, "open", return_value=Response(b'{"code":200,"data":{}}')):
            with self.assertRaisesRegex(transfer.TransferError, "request_deadline"):
                api.call("/api/task/fixture", deadline=103)

    def test_move_content_requirement_does_not_trust_equal_timestamps(self):
        previous = {"size": len(CONTENT), "modified": "2026-12-11T00:00:00Z",
                    "created": "2026-12-10T00:00:00Z"}
        current = dict(previous, raw_url="https://files.example.test/target")
        evidence = {"algorithm": "sha256", "digest": SHA256, "size": len(CONTENT)}
        with mock.patch.object(transfer, "stream_hash", return_value="0" * 64) as reread, \
             mock.patch.object(transfer, "probe_readable") as probe:
            with self.assertRaises(transfer.TransferError):
                transfer.verify_target_after_source_removal(
                    current, previous, evidence, time_monotonic() + 30, require_content=True)
            reread.assert_called_once()
            probe.assert_not_called()
        current["hash_info"] = {"sha256": SHA256}
        with mock.patch.object(transfer, "stream_hash") as reread, \
             mock.patch.object(transfer, "probe_readable") as probe:
            transfer.verify_target_after_source_removal(
                current, previous, evidence, time_monotonic() + 30, require_content=True)
            reread.assert_not_called()
            probe.assert_called_once()

    def test_native_empty_listing_and_json_refresh(self):
        api = transfer.OpenListAPI("synthetic")
        with mock.patch.object(api, "call", return_value={"total": 0, "content": None}) as call:
            self.assertEqual(api.list_dir("/empty"), [])
            self.assertIsNone(api.find_name("/empty", "file.txt"))
            call.assert_called_with("/api/fs/list", method="POST", payload={
                "path": "/empty", "refresh": True, "page": 1, "per_page": 100,
            })

    def test_incomplete_listings_never_imply_absence(self):
        api = transfer.OpenListAPI("synthetic")
        for listing in ({"total": 1, "content": None}, {"total": 0},
                        {"total": 2, "content": [{"name": "other"}]}):
            with self.subTest(listing=listing), mock.patch.object(api, "call", return_value=listing):
                with self.assertRaisesRegex(transfer.TransferError, "listing_invalid"):
                    api.find_name("/target", "file.txt")


    def test_driver_resolution_uses_longest_mount_prefix(self):
        storages = [
            {"mount_path": "/", "driver": "Local", "disabled": False},
            {"mount_path": "/PikPak", "driver": "PikPak", "disabled": False},
        ]
        self.assertEqual(transfer.storage_for_path(storages, SOURCE_BASE), ("/PikPak", "pikpak"))
        self.assertEqual(transfer.storage_for_path(storages, "/PikPak2/file"), ("/", "local"))


    def test_native_numeric_task_states_are_polled_until_succeeded(self):
        class SequenceAPI:
            def __init__(self, states):
                self.states = iter(states)
                self.calls = 0
            def call(self, route, method="GET", payload=None, query=None):
                self.calls += 1
                return {"id": query["tid"], "state": next(self.states)}
        api = SequenceAPI([0, 1, 3, 5, 6, 8, 9, 2])
        with mock.patch.object(transfer.time, "sleep"):
            result = transfer.wait_task(api, "copy", "task-1", time_monotonic() + 30)
        self.assertEqual(result["state"], 2)
        self.assertEqual(api.calls, 8)

    def test_string_boolean_and_out_of_range_task_states_are_rejected(self):
        class StateAPI:
            def __init__(self, state):
                self.state = state
            def call(self, route, method="GET", payload=None, query=None):
                return {"id": query["tid"], "state": self.state}
        for state in ("succeeded", True, 10):
            with self.subTest(state=state):
                with self.assertRaisesRegex(transfer.TransferError, "task_info_invalid"):
                    transfer.task_info(StateAPI(state), "copy", "task-1")
        with mock.patch.object(transfer.time, "monotonic", return_value=100):
            with mock.patch.object(transfer.time, "sleep", side_effect=AssertionError("invalid state was retried")):
                with self.assertRaisesRegex(transfer.TransferError, "task_info_invalid"):
                    transfer.wait_task(StateAPI("succeeded"), "copy", "task-1", 200)

    def test_native_canceled_and_failed_states_are_terminal(self):
        class StateAPI:
            def __init__(self, state):
                self.state = state
            def call(self, route, method="GET", payload=None, query=None):
                return {"id": query["tid"], "state": self.state}
        for state, reason in ((4, "native_task_canceled"), (7, "native_task_failed")):
            with self.subTest(state=state):
                with self.assertRaisesRegex(transfer.TransferError, reason):
                    transfer.wait_task(StateAPI(state), "copy", "task-1", time_monotonic() + 30)

    def test_target_identity_reuses_integrity_and_probes_only_one_byte(self):
        previous = {"size": len(CONTENT), "modified": "2026-12-11T00:00:00Z",
                    "created": "2026-12-10T00:00:00Z"}
        destination = dict(previous, raw_url="https://files.example.test/target")
        evidence = {"algorithm": "sha256", "digest": SHA256, "size": len(CONTENT)}
        class RangeReply(io.BytesIO):
            status = 206
            headers = {"Content-Range": f"bytes 0-0/{len(CONTENT)}"}
        with mock.patch.object(transfer.FILE_OPENER, "open", return_value=RangeReply(CONTENT[:1])) as opening:
            with mock.patch.object(transfer, "stream_sha256") as full_read:
                result = transfer.verify_target_after_source_removal(
                    destination, previous, evidence, time_monotonic() + 30)
        self.assertEqual(result, evidence)
        full_read.assert_not_called()
        self.assertEqual(opening.call_args.args[0].get_header("Range"), "bytes=0-0")

    def test_changed_target_identity_triggers_full_integrity_recheck(self):
        previous = {"size": len(CONTENT), "modified": "2026-12-10T00:00:00Z"}
        destination = {"size": len(CONTENT), "modified": "2026-12-11T00:00:00Z",
                       "raw_url": "https://files.example.test/target"}
        evidence = {"algorithm": "sha256", "digest": SHA256, "size": len(CONTENT)}
        with mock.patch.object(transfer, "stream_hash", return_value=SHA256) as full_read:
            transfer.verify_target_after_source_removal(
                destination, previous, evidence, time_monotonic() + 30)
        full_read.assert_called_once()
        self.assertEqual(full_read.call_args.args[3], "sha256")

    def test_changed_sha1_target_identity_rechecks_with_sha1(self):
        previous = {"size": len(CONTENT), "modified": "2026-12-10T00:00:00Z"}
        destination = {"size": len(CONTENT), "modified": "2026-12-11T00:00:00Z",
                       "raw_url": "https://files.example.test/target"}
        digest = hashlib.sha1(CONTENT).hexdigest()
        evidence = {"algorithm": "sha1", "digest": digest, "size": len(CONTENT)}
        with mock.patch.object(transfer, "stream_hash", return_value=digest) as full_read:
            transfer.verify_target_after_source_removal(
                destination, previous, evidence, time_monotonic() + 30)
        full_read.assert_called_once()
        self.assertEqual(full_read.call_args.args[3], "sha1")


    def test_large_stream_reads_in_bounded_chunks(self):
        chunk = b"x" * (1024 * 1024)
        count = 64

        class Reply:
            status = 200
            remaining = count
            closed = False

            def read(self, n):
                if n != len(chunk):
                    raise AssertionError("unbounded read")
                if self.remaining == 0:
                    return b""
                self.remaining -= 1
                return chunk

            def close(self):
                self.closed = True

        expected = hashlib.sha256()
        for _ in range(count):
            expected.update(chunk)
        reply = Reply()
        with mock.patch.object(transfer.FILE_OPENER, "open", return_value=reply):
            actual = transfer.stream_sha256("https://files.example.test/object",
                                            count * len(chunk), time_monotonic() + 30)
        self.assertEqual(actual, expected.hexdigest())
        self.assertEqual(reply.remaining, 0)
        self.assertTrue(reply.closed)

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
