"""Cloud Download contract and side-effect boundaries; no external services."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
import cloud_download as cloud

ATTEMPT = "11111111-1111-4111-8111-111111111111"
DEST = "/destination/download"
BATCH = "/source/_cloud-download-" + ATTEMPT
URLS = ["https://example.test/one", "https://example.test/two"]


class Receipt:
    def __init__(self):
        self.value = {}
        self.history = []

    def update(self, **values):
        self.value.update(values)
        self.history.append(dict(self.value))


class Native:
    """Small deterministic native storage/Task substitute, not provider E2E."""

    def __init__(self, outputs=None, target=None, reject_at=None, copy_error=False):
        self.tree = {"/source": None, "/destination": None, DEST: None}
        self.tree.update(target or {})
        self.outputs = outputs or [{"folder": None, "folder/one": b"one"}, {"two": b"two"}]
        self.calls = []
        self.downloads = []
        self.reject_at = reject_at
        self.copy_error = copy_error

    def storages(self):
        return [
            {"mount_path": "/source", "driver": "PikPak", "status": "work", "disabled": False},
            {"mount_path": "/destination", "driver": "Local", "status": "work", "disabled": False},
        ]

    def list_page(self, path, page):
        if path not in self.tree or self.tree[path] is not None:
            raise cloud.TransferError("openlist_api", "directory_unavailable")
        items = [{"name": name[len(path)+1:], "is_dir": body is None}
                 for name, body in sorted(self.tree.items())
                 if name.startswith(path + "/") and "/" not in name[len(path)+1:]]
        return items[(page-1)*100:page*100], len(items)

    def find_name(self, path, name):
        return next((i for i in self.list_page(path, 1)[0] if i["name"] == name), None)

    def get_file(self, path):
        body = self.tree.get(path)
        if body is None:
            raise cloud.TransferError("file_inspection", "file_not_found")
        return {"is_dir": False, "size": len(body),
                "hash_info": {"sha256": hashlib.sha256(body).hexdigest()}}

    def call(self, route, method="GET", payload=None, query=None):
        self.calls.append((route, payload, query))
        if route == "/api/public/offline_download_tools":
            return ["PikPak"]
        if route == "/api/fs/mkdir":
            self.tree[payload["path"]] = None
            return None
        if route == "/api/fs/add_offline_download":
            n = len(self.downloads) + 1
            assert payload["delete_policy"] == "delete_never"
            for rel, body in self.outputs[n-1].items():
                self.tree[payload["path"] + "/" + rel] = body
            task = {"id": f"download-{n}", "state": 2,
                    "name": f'download {payload["urls"][0]} to ({payload["path"]})'}
            self.downloads.append(task)
            if self.reject_at == n:
                raise cloud.TransferError("openlist_api", "request_unavailable")
            return {"tasks": [task]}
        if route == "/api/task/offline_download/undone":
            return []
        if route == "/api/task/offline_download/done":
            return self.downloads
        if route == "/api/task/offline_download/info":
            return next(t for t in self.downloads if t["id"] == query["tid"])
        if route == "/api/fs/copy":
            name, = payload["names"]
            target = payload["dst_dir"] + "/" + name
            assert payload["overwrite"] is False
            assert target not in self.tree
            self.tree[target] = self.tree[payload["src_dir"] + "/" + name]
            if self.copy_error:
                raise cloud.TransferError("openlist_api", "request_unavailable")
            return {"message": "Copy operations completed immediately"}
        if route == "/api/fs/remove":
            for name in payload["names"]:
                path = payload["dir"] + "/" + name
                assert not any(p.startswith(path + "/") for p in self.tree)
                del self.tree[path]
            return None
        raise AssertionError(route)


class CloudDownloadTests(unittest.TestCase):
    def test_dispatch_event_keeps_private_values_out_of_step_env(self):
        with tempfile.TemporaryDirectory() as temp:
            event = Path(temp) / "event.json"
            urls = json.dumps(["https://example.org/file?token=synthetic"])
            event.write_text(json.dumps({"inputs":{"attempt_id":ATTEMPT,
                "urls":urls,"path":DEST,"tool":"PikPak"}}))
            env = {"ATTEMPT_ID":ATTEMPT,"GITHUB_EVENT_PATH":str(event)}
            self.assertEqual(cloud.validate_inputs(cloud.task_inputs(env)),
                             (ATTEMPT,json.loads(urls),DEST,"PikPak"))
            event.write_text('{"inputs":{"attempt_id":"other"}}')
            with self.assertRaises(cloud.TransferError):
                cloud.task_inputs(env)

    def test_validate_declared_parameters_and_no_implicit_tool_switch(self):
        env = {"ATTEMPT_ID": ATTEMPT, "CLOUD_URLS": json.dumps(URLS), "CLOUD_PATH": DEST}
        self.assertEqual(cloud.validate_inputs(env), (ATTEMPT, URLS, DEST, "aria2"))
        for urls in [[], "https://example.test", ["ed2k://file/"], ["https://user:password@example.test/a"],
                     ["https://example.test", "bogus"], ["magnet:?dn=nohash"]]:
            with self.subTest(urls=urls), self.assertRaises(cloud.TransferError):
                cloud.validate_inputs({**env, "CLOUD_URLS": json.dumps(urls)})
        self.assertEqual(cloud.validate_inputs({**env, "CLOUD_TOOL": "115 Open"}),
                         (ATTEMPT, URLS, DEST, "115 Open"))
        for tool in ["115 Cloud", "SimpleHttp"]:
            with self.subTest(tool=tool), self.assertRaises(cloud.TransferError):
                cloud.validate_inputs({**env, "CLOUD_TOOL": tool})

    def test_115_open_routes_to_its_native_storage_not_pikpak(self):
        api = Native()
        api.storages = lambda: [
            {"mount_path": "/source", "driver": "PikPak", "status": "work", "disabled": False},
            {"mount_path": "/destination", "driver": "Local", "status": "work", "disabled": False},
            {"mount_path": "/115", "driver": "115 Open", "status": "work", "disabled": False},
        ]
        self.assertEqual(cloud.choose_source(api, DEST, "115 Open"), ("/115", "/115"))
        self.assertEqual(cloud.choose_source(api, "/115/download", "115 Open"), ("/115/download", "/115"))
        self.assertEqual(cloud.choose_source(api, DEST, "PikPak"), ("/source", "/source"))
        self.assertEqual(cloud.choose_source(api, "/115/download", "PikPak"), ("/source", "/source"))
        original = api.storages
        api.storages = lambda: [s for s in original() if s["driver"] != "115 Open"]
        with self.assertRaises(cloud.TransferError) as failure:
            cloud.choose_source(api, DEST, "115 Open")
        self.assertEqual(failure.exception.reason, "115open_source_unavailable_or_ambiguous")

    def test_115_open_native_download_verified_and_cleaned(self):
        api = Native(outputs=[{"one": b"one"}])
        api.storages = lambda: [
            {"mount_path": "/source", "driver": "115 Open", "status": "work", "disabled": False},
            {"mount_path": "/destination", "driver": "Local", "status": "work", "disabled": False},
        ]
        original = api.call
        def call(route, method="GET", payload=None, query=None):
            if route == "/api/public/offline_download_tools":
                return ["115 Open"]
            if route == "/api/fs/add_offline_download":
                self.assertEqual(payload["tool"], "115 Open")
                self.assertTrue(payload["path"].startswith(BATCH + "/"))
            return original(route, method, payload, query)
        api.call = call
        receipt = Receipt()
        with patch.object(cloud, "verify_target_after_source_removal"):
            cloud.run_download(api, (ATTEMPT, URLS[:1], DEST, "115 Open"), receipt)
        self.assertEqual(receipt.value["status"], "succeeded")
        self.assertEqual(receipt.value["verified_files"], 1)
        self.assertEqual(receipt.value["cleaned_urls"], 1)
        self.assertEqual(api.tree[DEST + "/one"], b"one")
        self.assertFalse(any(p.startswith(BATCH) for p in api.tree))

    def run_native(self, api, receipt):
        with patch.object(cloud, "verify_target_after_source_removal"):
            cloud.run_download(api, (ATTEMPT, URLS, DEST, "PikPak"), receipt)

    def test_batch_nested_and_empty_directory_verified_then_cleaned(self):
        api = Native(outputs=[{"folder": None, "folder/one": b"one", "empty": None},
                              {"two": b"two"}])
        receipt = Receipt()
        self.run_native(api, receipt)
        self.assertEqual(receipt.value["status"], "succeeded")
        self.assertEqual(receipt.value["cleaned_urls"], 2)
        self.assertEqual(api.tree[DEST + "/folder/one"], b"one")
        self.assertIn(DEST + "/empty", api.tree)
        self.assertEqual(api.tree[DEST + "/two"], b"two")
        self.assertFalse(any(p.startswith(BATCH) for p in api.tree))
        self.assertEqual(len(api.downloads), 2)

    def test_conflicting_existing_content_not_overwritten_or_cleaned(self):
        api = Native(target={DEST + "/two": b"wrong"})
        receipt = Receipt()
        with self.assertRaises(cloud.TransferError):
            self.run_native(api, receipt)
        self.assertEqual(api.tree[DEST + "/two"], b"wrong")
        self.assertEqual(receipt.value["completed_urls"], 1)
        self.assertTrue(any(p.startswith(BATCH) for p in api.tree))
        self.assertFalse(any(route == "/api/fs/remove" for route, _, _ in api.calls))

    def test_batch_conflicting_names_preserve_both_staging_outputs(self):
        api = Native(outputs=[{"same": b"one"}, {"same": b"two"}])
        receipt = Receipt()
        with self.assertRaises(cloud.TransferError) as failure:
            self.run_native(api, receipt)
        self.assertEqual(failure.exception.reason, "content_hash_mismatch")
        self.assertEqual(api.tree[DEST + "/same"], b"one")
        self.assertEqual(api.tree[BATCH + "/1/same"], b"one")
        self.assertEqual(api.tree[BATCH + "/2/same"], b"two")
        self.assertEqual(receipt.value["cleaned_urls"], 0)
        self.assertEqual(sum(route == "/api/fs/copy" for route, _, _ in api.calls), 1)

    def test_download_cancel_timeout_and_readback_error_never_cleanup(self):
        for reason, status in (("native_task_canceled", "failed"),
                               ("operation_deadline", "unknown")):
            with self.subTest(reason=reason):
                api = Native()
                receipt = Receipt()
                with patch.object(cloud, "wait_task", side_effect=cloud.TransferError("task_poll", reason, status)):
                    with self.assertRaises(cloud.TransferError) as failure:
                        self.run_native(api, receipt)
                self.assertEqual(failure.exception.status, status)
                self.assertEqual(len(api.downloads), 2)
                self.assertFalse(any(route in ("/api/fs/copy", "/api/fs/remove") for route, _, _ in api.calls))
                self.assertTrue(any(p.startswith(BATCH) for p in api.tree))
        api = Native()
        receipt = Receipt()
        with patch.object(cloud, "integrity", side_effect=cloud.TransferError("integrity_check", "download_incomplete", "unknown")):
            with self.assertRaises(cloud.TransferError):
                self.run_native(api, receipt)
        self.assertEqual(receipt.value["verified_files"], 0)
        self.assertEqual(receipt.value["cleaned_urls"], 0)
        self.assertFalse(any(route == "/api/fs/remove" for route, _, _ in api.calls))

    def test_identical_existing_file_reused(self):
        api = Native(target={DEST + "/two": b"two"})
        receipt = Receipt()
        self.run_native(api, receipt)
        copies = [payload["names"] for route, payload, _ in api.calls if route == "/api/fs/copy"]
        self.assertEqual(copies, [["one"]])

    def test_batch_second_submission_lost_reconciled_without_replay(self):
        api = Native(reject_at=2)
        receipt = Receipt()
        with self.assertRaises(cloud.TransferError) as failure:
            self.run_native(api, receipt)
        self.assertEqual(failure.exception.status, "unknown")
        self.assertEqual(receipt.value["download_task_id"], "download-2")
        self.assertEqual(receipt.value["submitted_urls"], 2)
        self.assertEqual(len(api.downloads), 2)
        self.assertFalse(any(route == "/api/fs/copy" or route == "/api/fs/remove"
                             for route, _, _ in api.calls))

    def test_unknown_copy_is_not_replayed_or_cleaned(self):
        api = Native(copy_error=True)
        receipt = Receipt()
        with self.assertRaises(cloud.TransferError):
            self.run_native(api, receipt)
        self.assertEqual(receipt.value["status"], "unknown")
        self.assertTrue(receipt.value["copy_reconciled"])
        self.assertEqual(sum(route == "/api/fs/copy" for route, _, _ in api.calls), 1)
        self.assertFalse(any(route == "/api/fs/remove" for route, _, _ in api.calls))

    def test_lost_delete_response_is_reconciled_without_replay(self):
        api = Native()
        api.tree["/source/owned"] = b"data"
        call = api.call
        def lost(*args, **kwargs):
            call(*args, **kwargs)
            raise cloud.TransferError("openlist_api", "request_unavailable")
        with patch.object(api, "call", side_effect=lost) as operation:
            cloud.remove_owned(api, "/source", "owned")
            self.assertEqual(operation.call_count, 1)
        self.assertNotIn("/source/owned", api.tree)

    def test_delete_not_observed_stops_without_replay(self):
        api = Native()
        api.tree["/source/owned"] = b"data"
        with patch.object(api, "call", side_effect=cloud.TransferError("openlist_api", "request_unavailable")) as operation:
            with self.assertRaises(cloud.TransferError) as failure:
                cloud.remove_owned(api, "/source", "owned")
            self.assertEqual(failure.exception.status, "unknown")
            self.assertEqual(operation.call_count, 1)
        self.assertIn("/source/owned", api.tree)

    def test_transfer_wait_requires_every_recursive_child(self):
        with tempfile.TemporaryDirectory() as temp:
            uid = ATTEMPT
            root = Path(temp) / "openlist-data/temp/aria2" / uid
            (root / "folder").mkdir(parents=True)
            (root / "folder/file").write_bytes(b"data")
            stage = "/destination/download/stage"
            prefix = f"transfer []({cloud.CONTAINER_TEMP}/{uid}/"
            parent = {"id": "parent", "name": prefix + "folder) to [/destination](/download/stage)",
                      "state": 2}
            child = {"id": "child", "name": prefix + "folder/file) to [/destination](/download/stage/folder)",
                     "state": 2}
            receipt = Receipt()
            with patch.dict(os.environ, {"RUNNER_TEMP": temp}), patch.object(
                cloud, "tasks", side_effect=[[parent], [parent, child]]
            ) as query, patch.object(cloud.time, "sleep"):
                found, tree, controls = cloud.wait_aria2_transfer(None, stage, "/destination",
                                                        time.monotonic() + 30, receipt)
            self.assertEqual(query.call_count, 2)
            self.assertEqual(found, root)
            self.assertEqual(tree, {"folder": True, "folder/file": False})
            self.assertEqual(controls, set())

    def test_magnet_native_transient_root_control_not_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "openlist-data/temp/aria2" / ATTEMPT
            (root / "bundle").mkdir(parents=True)
            (root / "bundle/file.aria2").write_bytes(b"legitimate nested payload")
            prefix = f"transfer []({cloud.CONTAINER_TEMP}/{ATTEMPT}/"
            suffix = " to [/destination](/download/stage"
            records = [
                {"id": "root", "name": prefix + "bundle)" + suffix + ")", "state": 2},
                {"id": "file", "name": prefix + "bundle/file.aria2)" + suffix + "/bundle)", "state": 2},
                {"id": "control", "name": prefix + "bundle.aria2)" + suffix + ")", "state": 2},
            ]
            with patch.dict(os.environ, {"RUNNER_TEMP": temp}), patch.object(cloud, "tasks", return_value=records):
                _, tree, controls = cloud.wait_aria2_transfer(None, "/destination/download/stage",
                    "/destination", time.monotonic() + 10, Receipt(), magnet=True)
                self.assertEqual(tree, {"bundle": True, "bundle/file.aria2": False})
                self.assertEqual(controls, {"bundle.aria2"})
                records.append({"id": "unexpected", "name": prefix + "missing.txt)" + suffix + ")", "state": 2})
                with self.assertRaises(cloud.TransferError):
                    cloud.wait_aria2_transfer(None, "/destination/download/stage",
                        "/destination", time.monotonic() + 10, Receipt(), magnet=True)

    def test_transfer_child_failure_prevents_success(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "openlist-data/temp/aria2" / ATTEMPT
            root.mkdir(parents=True)
            (root / "file").write_bytes(b"data")
            record = {"id": "child", "name": f"transfer []({cloud.CONTAINER_TEMP}/{ATTEMPT}/file)"
                      " to [/destination](/download/stage)", "state": 7}
            with patch.dict(os.environ, {"RUNNER_TEMP": temp}), patch.object(
                cloud, "tasks", return_value=[record]
            ), self.assertRaises(cloud.TransferError) as failure:
                cloud.wait_aria2_transfer(None, "/destination/download/stage", "/destination",
                                          time.monotonic() + 30, Receipt())
            self.assertEqual(failure.exception.reason, "native_transfer_failed")


if __name__ == "__main__":
    unittest.main()
