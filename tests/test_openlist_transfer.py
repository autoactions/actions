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
                 submission_error=None, copy_submission_error=None, target_exists=False,
                 destination_mount="/Koofr", destination_driver="WebDav"):
        self.source_hash = source_hash
        self.destination_hash = destination_hash
        self.submission_error = submission_error
        self.copy_submission_error = copy_submission_error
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

    def list_page(self, path, page):
        self.calls.append(("list_page", path, page))
        items = self.list_dir(path)
        return items, len(items)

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
            return {"is_dir": False, "size": len(CONTENT), "hash_info": {"sha256": self.source_hash},
                    "raw_url": "https://files.example.test/source",
                    "modified": "2026-12-11T00:00:00Z", "created": "2026-12-10T00:00:00Z"}
        if path == DEST_FILE and self.target_exists:
            return {"is_dir": False, "size": len(CONTENT), "hash_info": {"sha256": self.destination_hash},
                    "raw_url": "https://files.example.test/target",
                    "modified": "2026-12-11T00:00:00Z", "created": "2026-12-10T00:00:00Z"}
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
            return {"id": query["tid"], "state": 2}
        if route == "/api/fs/copy":
            self.copy_calls += 1
            self.target_exists = True
            if self.copy_submission_error:
                raise self.copy_submission_error
            return {"tasks": [{"id": "copy-task-1"}]}
        if route == "/api/task/copy/info":
            return {"id": query["tid"], "state": 2}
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

    def test_unavailable_destination_stops_before_any_remote_write(self):
        receipt = self.receipt()
        for reason in ("operation_rejected", "request_unavailable", "listing_invalid"):
            with self.subTest(reason=reason):
                api = FakeAPI()
                with mock.patch.object(api, "list_page", side_effect=transfer.TransferError(
                        "openlist_api", reason)) as listing:
                    with self.assertRaisesRegex(transfer.TransferError, reason):
                        transfer.run_transfer(api, self.values(delete=True), receipt)
                listing.assert_called_once_with(DEST_DIR, 1)
                self.assertEqual(receipt.value["stage"], "destination_access_preflight")
                self.assertNotIn("source_directory_create_submitted", receipt.value)
                self.assertNotIn("download_submitted", receipt.value)
                self.assertFalse(any(call[0] == "/api/fs/mkdir" for call in api.calls))
                self.assertEqual((api.download_calls, api.copy_calls, api.remove_calls), (0, 0, 0))

    def test_destination_preflight_before_download_and_conflict_check_after_download(self):
        api = FakeAPI()
        # Large directories only need the first page for access preflight.
        def first_page(path, page):
            api.calls.append(("list_page", path, page))
            return [{"name": str(i)} for i in range(100)], 200

        with mock.patch.object(api, "list_page", side_effect=first_page):
            self.run_fake(api)
        names = [call[0] for call in api.calls]
        self.assertEqual(names.count("list_page"), 1)
        self.assertLess(api.calls.index(("list_page", DEST_DIR, 1)), names.index("/api/fs/mkdir"))
        self.assertLess(names.index("/api/fs/mkdir"), names.index("/api/fs/add_offline_download"))
        self.assertLess(names.index("/api/task/offline_download/info"),
                        api.calls.index(("find", DEST_DIR, FILE_NAME)))

    def test_delete_only_after_copy_task_and_matching_hash(self):
        api = FakeAPI()
        class RangeReply(io.BytesIO):
            status = 206
            headers = {"Content-Range": f"bytes 0-0/{len(CONTENT)}"}
        with mock.patch.object(transfer.FILE_OPENER, "open", return_value=RangeReply(CONTENT[:1])):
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

    def test_copy_submission_error_reuses_reconciled_integrity_evidence(self):
        api = FakeAPI(copy_submission_error=transfer.TransferError("openlist_api", "request_unavailable"))
        self.run_fake(api, delete=False)
        destination_reads = [call for call in api.calls if call == ("get", DEST_FILE)]
        self.assertEqual(len(destination_reads), 1)
        result = json.loads((Path(self.temp.name) / transfer.RESULT_FILE_NAME).read_text())
        self.assertTrue(result["copy_reconciled"])
        self.assertTrue(result["target_verified"])
        self.assertEqual(result["status"], "succeeded")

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
        destination_reads = [call for call in api.calls if call == ("get", DEST_FILE)]
        self.assertEqual(len(destination_reads), 1)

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

    def test_checkpoint_keeps_source_when_delete_was_not_requested(self):
        receipt = self.receipt()
        receipt.update(stage="target_verified", status="running", source_delete_requested=False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            receipt._checkpoint()
        self.assertIn('"resume_condition":"keep_source_and_finish_without_delete"', output.getvalue())

    def test_checkpoint_logs_resume_condition_without_private_values(self):
        receipt = self.receipt()
        receipt.update(stage="copy_wait", status="unknown", copy_task_id="copy-task-1",
                       source_file="/PikPak/private/file.txt",
                       url="https://example.test/file?token=private")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            receipt._checkpoint()
        line = output.getvalue()
        self.assertIn('"copy_task_id":"copy-task-1"', line)
        self.assertIn("poll_local_copy_task_only_if_original_instance_alive", line)
        self.assertIn("otherwise_reconcile_source_and_destination_content", line)
        self.assertIn("keep_unknown_if_unlinked; no_replay", line)
        self.assertNotIn("private/file.txt", line)
        self.assertNotIn("token=private", line)

    def test_download_recovery_distinguishes_original_and_destroyed_instance(self):
        receipt = self.receipt()
        for stage in ("download_submit", "download_wait"):
            with self.subTest(stage=stage):
                output = io.StringIO()
                fields = {"stage": stage, "status": "unknown", "download_submitted": True}
                if stage == "download_wait":
                    fields["download_task_id"] = "download-task-1"
                with contextlib.redirect_stdout(output):
                    receipt.update(**fields)
                checkpoint = json.loads(output.getvalue().split(": ", 1)[1])
                guidance = checkpoint["resume_condition"]
                self.assertIn("inspect_attempt_directory_and_pikpak_native_state", guidance)
                self.assertIn("keep_unknown_if_unlinked; no_replay", guidance)
                if stage == "download_wait":
                    self.assertEqual(checkpoint["download_task_id"], "download-task-1")
                    self.assertIn("poll_local_download_task_only_if_original_instance_alive", guidance)
                else:
                    self.assertNotIn("poll_local_download_task", guidance)

    def test_ambiguous_download_submission_is_not_replayed(self):
        api = FakeAPI(submission_error=transfer.TransferError("openlist_api", "request_unavailable"))
        with self.assertRaises(transfer.TransferError) as raised:
            self.run_fake(api, delete=True)
        self.assertEqual(raised.exception.status, "unknown")
        self.assertEqual(api.download_calls, 1)
        self.assertEqual(api.copy_calls, 0)
        self.assertEqual(api.remove_calls, 0)


    def test_existing_different_target_never_overwritten_or_removed(self):
        api = FakeAPI(target_exists=True, destination_hash="0" * 64)
        with self.assertRaisesRegex(transfer.TransferError, "content_hash_mismatch"):
            self.run_fake(api, delete=True)
        self.assertEqual((api.download_calls, api.copy_calls, api.remove_calls), (1, 0, 0))
        self.assertTrue(api.source_present)
        self.assertTrue(api.target_exists)

    def test_existing_target_read_error_never_allows_copy_or_delete(self):
        api = FakeAPI(target_exists=True)
        original_get = api.get_file

        def read(path):
            if path == DEST_FILE:
                raise transfer.TransferError("file_inspection", "request_unavailable")
            return original_get(path)

        with mock.patch.object(api, "get_file", side_effect=read):
            with self.assertRaisesRegex(transfer.TransferError, "request_unavailable"):
                self.run_fake(api, delete=True)
        self.assertEqual((api.copy_calls, api.remove_calls), (0, 0))
        self.assertTrue(api.source_present)

    def test_copy_failure_with_partial_target_never_replays_or_deletes(self):
        api = FakeAPI()
        original_call = api.call
        receipt = self.receipt()

        def call(route, method="GET", payload=None, query=None):
            if route == "/api/task/copy/info":
                return {"id": query["tid"], "state": 7}
            return original_call(route, method, payload, query)

        with mock.patch.object(api, "call", side_effect=call):
            with self.assertRaisesRegex(transfer.TransferError, "native_task_failed"):
                transfer.run_transfer(api, self.values(delete=True), receipt)
        self.assertTrue(api.target_exists)
        self.assertTrue(api.source_present)
        self.assertEqual((api.download_calls, api.copy_calls, api.remove_calls), (1, 1, 0))
        self.assertEqual(receipt.value["stage"], "copy_wait")
        self.assertNotIn("target_verified", receipt.value)

    def test_remove_failure_retains_source_and_never_replays(self):
        api = FakeAPI()
        original_call = api.call
        receipt = self.receipt()

        def call(route, method="GET", payload=None, query=None):
            if route == "/api/fs/remove":
                api.remove_calls += 1
                raise transfer.TransferError("openlist_api", "request_unavailable")
            return original_call(route, method, payload, query)

        with mock.patch.object(api, "call", side_effect=call):
            with self.assertRaisesRegex(transfer.TransferError, "delete_effect_unconfirmed") as failure:
                transfer.run_transfer(api, self.values(delete=True), receipt)
        self.assertEqual(failure.exception.status, "unknown")
        self.assertEqual(api.remove_calls, 1)
        self.assertTrue(api.source_present)
        self.assertTrue(receipt.value["target_verified"])
        self.assertFalse(receipt.value["source_deleted"])

    def test_download_timeout_and_interruption_preserve_checkpoint_without_replay(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                api = FakeAPI()
                original_call = api.call
                receipt = self.receipt()

                def call(route, method="GET", payload=None, query=None):
                    if route == "/api/task/offline_download/info":
                        if interrupted:
                            raise KeyboardInterrupt
                        return {"id": query["tid"], "state": 1}
                    return original_call(route, method, payload, query)

                # First clock read creates the operation deadline; the
                # native task is still Running when polling time runs out.
                clock = iter((0, 0, transfer.OPERATION_BUDGET + 1))
                with mock.patch.object(api, "call", side_effect=call):
                    with mock.patch.object(transfer.time, "monotonic", side_effect=lambda: next(clock, transfer.OPERATION_BUDGET + 1)):
                        with mock.patch.object(transfer.time, "sleep"):
                            with self.assertRaises(KeyboardInterrupt if interrupted else transfer.TransferError) as failure:
                                transfer.run_transfer(api, self.values(delete=True), receipt)
                if not interrupted:
                    self.assertEqual(failure.exception.reason, "operation_deadline")
                    self.assertEqual(failure.exception.status, "unknown")
                self.assertEqual((api.download_calls, api.copy_calls, api.remove_calls), (1, 0, 0))
                saved = json.loads((Path(self.temp.name) / transfer.RESULT_FILE_NAME).read_text())
                self.assertEqual(saved["stage"], "download_wait")
                self.assertEqual(saved["download_task_id"], "download-task-1")
                self.assertNotIn("download_completed", saved)
                # A new instance cannot safely reuse the prior local task ID.
                # An existing attempt directory is not permission to resubmit.
                # A fresh Runner has no prior local receipt file.
                (Path(self.temp.name) / transfer.RESULT_FILE_NAME).unlink()
                with mock.patch.object(api, "find_name", return_value={"is_dir": True}):
                    with self.assertRaisesRegex(transfer.TransferError, "task_directory_already_exists"):
                        transfer.run_transfer(api, self.values(delete=True), self.receipt())
                self.assertEqual((api.download_calls, api.copy_calls, api.remove_calls), (1, 0, 0))
                (Path(self.temp.name) / transfer.RESULT_FILE_NAME).unlink()

    def test_succeeded_download_without_observed_file_stops_before_copy(self):
        api = FakeAPI()
        api.source_present = False
        receipt = self.receipt()
        clock = iter((0, 0, 0, transfer.OPERATION_BUDGET + 1))
        with mock.patch.object(transfer.time, "monotonic", side_effect=lambda: next(clock, transfer.OPERATION_BUDGET + 1)):
            with mock.patch.object(transfer.time, "sleep"):
                with self.assertRaisesRegex(transfer.TransferError, "source_file_not_observed") as failure:
                    transfer.run_transfer(api, self.values(delete=True), receipt)
        self.assertEqual(failure.exception.status, "unknown")
        self.assertTrue(receipt.value["download_completed"])
        self.assertNotIn("source_file_observed", receipt.value)
        self.assertEqual((api.download_calls, api.copy_calls, api.remove_calls), (1, 0, 0))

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
