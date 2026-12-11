#!/usr/bin/env python3
"""Run one bounded, authorized OpenList native offline-download transfer."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


BASE = "http://127.0.0.1:5244"
TOKEN_FILE = pathlib.Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "openlist-data" / "task-token"
RESULT_FILE_NAME = "openlist-transfer-result.json"
API_TIMEOUT = 30
OPERATION_BUDGET = 315 * 60
POLL_INTERVAL = 15
MAX_JSON_BYTES = 2 * 1024 * 1024
UUID = re.compile(r"^[a-f0-9]{8}-[a-f0-9]{4}-[1-8][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$", re.I)


class TransferError(Exception):
    def __init__(self, stage: str, reason: str, status: str = "failed"):
        self.stage = stage
        self.reason = reason
        self.status = status
        super().__init__(reason)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


API_OPENER = urllib.request.build_opener(NoRedirect())
FILE_OPENER = urllib.request.build_opener(NoRedirect())


def read_private_token(path: pathlib.Path) -> str:
    expected = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / "openlist-data" / "task-token"
    if path != expected or path.is_symlink():
        raise TransferError("runtime_auth", "token_file_invalid")
    st = path.lstat()
    current_uid = getattr(os, "getuid", None)
    owner_matches = current_uid is None or getattr(st, "st_uid", None) == current_uid()
    private_mode = os.name == "nt" or stat.S_IMODE(st.st_mode) == 0o600
    if not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and owner_matches
            and private_mode and 1 <= st.st_size <= 4096):
        raise TransferError("runtime_auth", "token_file_invalid")
    token = path.read_text(encoding="utf-8")
    if not token or any(ord(char) < 33 or ord(char) == 127 for char in token):
        raise TransferError("runtime_auth", "token_invalid")
    path.unlink()
    return token


class Receipt:
    result_file_name = RESULT_FILE_NAME

    def __init__(self, attempt_id: str):
        temp = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        self.path = temp / self.result_file_name
        self.value: dict = {
            "attempt_id": attempt_id,
            "status": "running",
            "stage": "input_validation",
        }
        self._write(initial=True)
        self._checkpoint()

    def _checkpoint(self):
        # A failed or interrupted GitHub Task may have no Workflow result.
        # Preserve only safe recovery evidence in the existing Job log:
        # never include URLs, paths, filenames, tokens or content digests.
        keys = ("attempt_id", "stage", "status", "reason",
                "source_directory_create_submitted", "source_directory_created",
                "download_submitted", "download_task_id", "download_completed",
                "source_file_observed", "copy_submitted", "copy_task_id",
                "copy_completed", "copy_reconciled", "copy_skipped_identical",
                "target_verified", "source_delete_requested", "source_delete_submitted",
                "source_deleted", "delete_reconciled", "target_readable_after_delete")
        safe = {key: self.value[key] for key in keys if key in self.value}
        resume = {
            "source_directory_create": "inspect_attempt_directory_before_download",
            "destination_access_preflight": "verify_destination_access_before_start",
            "download_submit": "inspect_attempt_directory_and_pikpak_native_state; keep_unknown_if_unlinked; no_replay",
            "download_wait": "poll_local_download_task_only_if_original_instance_alive; otherwise_inspect_attempt_directory_and_pikpak_native_state; keep_unknown_if_unlinked; no_replay",
            "source_inspection": "inspect_source_before_copy",
            "source_ready": "inspect_destination_before_copy",
            "destination_preflight": "inspect_destination_before_copy",
            "copy_submit": "reconcile_copy_submission_no_replay",
            "copy_wait": "poll_local_copy_task_only_if_original_instance_alive; otherwise_reconcile_source_and_destination_content; keep_unknown_if_unlinked; no_replay",
            "copy_verify": "verify_target_before_source_deletion",
            "target_verified": "verify_source_and_delete_option_before_deletion",
            "source_delete": "reconcile_source_deletion_no_replay",
            "completed": "none",
        }.get(self.value.get("stage"), "read_only_reconcile_before_replay")
        if (self.value.get("stage") == "target_verified"
                and not self.value.get("source_delete_requested", False)):
            resume = "keep_source_and_finish_without_delete"
        safe["resume_condition"] = resume
        try:
            print("OpenList transfer checkpoint: " + json.dumps(safe, separators=(",", ":")),
                  flush=True)
        except OSError:
            pass

    def _write(self, initial: bool = False):
        data = json.dumps(self.value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) > 3500:
            raise TransferError(self.value.get("stage", "receipt"), "receipt_too_large")
        if initial:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            return
        temp = self.path.with_name(self.path.name + ".tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temp, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            st = self.path.lstat()
            current_uid = getattr(os, "getuid", None)
            owner_matches = current_uid is None or getattr(st, "st_uid", None) == current_uid()
            private_mode = os.name == "nt" or stat.S_IMODE(st.st_mode) == 0o600
            if not (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and owner_matches
                    and private_mode):
                raise TransferError(self.value.get("stage", "receipt"), "receipt_file_invalid")
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    def update(self, **fields):
        self.value.update(fields)
        self._write()
        self._checkpoint()


def valid_path(value: str) -> bool:
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 1000
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or "\\" in value or value == "/"):
        return False
    pieces = value.split("/")
    return all(piece not in (".", "..") for piece in pieces)


def validate_inputs(env: dict[str, str]) -> dict:
    attempt = env.get("ATTEMPT_ID", "")
    if not UUID.fullmatch(attempt):
        raise TransferError("input_validation", "attempt_id_invalid")
    url = env.get("TRANSFER_URL", "")
    parsed = urllib.parse.urlsplit(url)
    if (not url or len(url) > 8192 or parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None or parsed.fragment):
        raise TransferError("input_validation", "url_must_be_public_https")
    if not valid_path(env.get("SOURCE_PATH", "")):
        raise TransferError("input_validation", "source_path_invalid")
    if not valid_path(env.get("DESTINATION_PATH", "")):
        raise TransferError("input_validation", "destination_path_invalid")
    delete = env.get("DELETE_SOURCE", "")
    if delete not in ("true", "false"):
        raise TransferError("input_validation", "delete_source_invalid")
    return {
        "attempt_id": attempt,
        "url": url,
        "source_base": env["SOURCE_PATH"].rstrip("/"),
        "destination_dir": env["DESTINATION_PATH"].rstrip("/"),
        "delete_source": delete == "true",
    }


class OpenListAPI:
    def __init__(self, token: str):
        self.token = token

    def call(self, route: str, method: str = "GET", payload=None, query=None):
        url = BASE + route
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        request = urllib.request.Request(
            url, data=data, method=method,
            headers={"Authorization": self.token, "Content-Type": "application/json",
                     "Accept": "application/json", "User-Agent": "lirtual-openlist-transfer/1.0"},
        )
        try:
            with API_OPENER.open(request, timeout=API_TIMEOUT) as response:
                raw = response.read(MAX_JSON_BYTES + 1)
                if response.status != 200 or len(raw) > MAX_JSON_BYTES:
                    raise TransferError("openlist_api", "response_invalid")
        except urllib.error.HTTPError as failure:
            code = failure.code
            failure.close()
            raise TransferError("openlist_api", "http_" + str(code)) from None
        except TransferError:
            raise
        except Exception:
            raise TransferError("openlist_api", "request_unavailable") from None
        try:
            result = json.loads(raw)
        except Exception:
            raise TransferError("openlist_api", "response_invalid") from None
        if type(result) is not dict or result.get("code") != 200:
            raise TransferError("openlist_api", "operation_rejected")
        return result.get("data")

    def list_page(self, path: str, page: int) -> tuple[list[dict], int]:
        # ListReq.Refresh is a JSON-only field in the pinned OpenList.
        data = self.call("/api/fs/list", method="POST", payload={
            "path": path, "refresh": True, "page": page, "per_page": 100,
        })
        content = data.get("content") if type(data) is dict else None
        total = data.get("total") if type(data) is dict else None
        if type(total) is not int or total < 0 or total > 100000:
            raise TransferError("file_inspection", "listing_invalid")
        expected = min(100, max(0, total - (page - 1) * 100))
        # OpenList serializes an empty Go slice as null.
        if type(data) is dict and "content" in data and content is None and expected == 0:
            content = []
        if (not isinstance(content, list) or len(content) != expected
                or any(type(item) is not dict or not isinstance(item.get("name"), str)
                       for item in content)):
            raise TransferError("file_inspection", "listing_invalid")
        return content, total

    def list_dir(self, path: str) -> list[dict]:
        content, total = self.list_page(path, 1)
        if total != len(content):
            raise TransferError("file_inspection", "listing_invalid")
        return content

    def find_name(self, path: str, name: str) -> dict | None:
        # Never infer absence from a partial listing.
        previous_total = None
        for page in range(1, 1001):
            content, total = self.list_page(path, page)
            if previous_total is not None and total != previous_total:
                raise TransferError("file_inspection", "listing_changed")
            previous_total = total
            matches = [item for item in content if item["name"] == name]
            if len(matches) > 1:
                raise TransferError("file_inspection", "listing_ambiguous")
            if matches:
                return matches[0]
            if page * 100 >= total:
                return None
        raise TransferError("file_inspection", "listing_page_limit")

    def get_file(self, path: str) -> dict:
        data = self.call("/api/fs/get", query={"path": path})
        if type(data) is not dict or data.get("is_dir") is not False:
            raise TransferError("file_inspection", "file_metadata_invalid")
        size = data.get("size")
        if type(size) is not int or size < 0:
            raise TransferError("file_inspection", "file_size_invalid")
        return data

    def storages(self) -> list[dict]:
        data = self.call("/api/admin/storage/list", query={"page": 1, "per_page": 100})
        content = data.get("content") if type(data) is dict else None
        if not isinstance(content, list):
            raise TransferError("storage_validation", "storage_listing_invalid")
        return content


def storage_for_path(storages: list[dict], path: str) -> tuple[str, str]:
    matches = []
    for storage in storages:
        if type(storage) is not dict or storage.get("disabled") is True:
            continue
        mount = storage.get("mount_path")
        driver = storage.get("driver")
        if not isinstance(mount, str) or not isinstance(driver, str):
            continue
        mount = mount.rstrip("/") or "/"
        if path == mount or path.startswith(mount.rstrip("/") + "/"):
            matches.append((len(mount), mount, re.sub(r"[^a-z0-9]", "", driver.lower())))
    if not matches:
        raise TransferError("storage_validation", "path_not_mounted")
    _, mount, driver = max(matches)
    return mount, driver


def relative_segments(path: str, mount: str) -> str:
    suffix = path[len(mount):].strip("/") if mount != "/" else path.strip("/")
    return suffix


def check_mounts(api: OpenListAPI, source_base: str, destination_dir: str):
    storages = api.storages()
    source_mount, source_driver = storage_for_path(storages, source_base)
    destination_mount, destination_driver = storage_for_path(storages, destination_dir)
    koofr_mount = destination_mount == "/Koofr" and destination_driver in ("koofr", "webdav")
    if source_driver != "pikpak" or not koofr_mount:
        raise TransferError("storage_validation", "expected_pikpak_to_koofr")
    if not relative_segments(source_base, source_mount) or not relative_segments(destination_dir, destination_mount):
        raise TransferError("storage_validation", "mount_root_not_allowed")


def task_directory(base: str, attempt: str) -> str:
    return base + "/_openlist-transfer-" + attempt.lower()


def child_path(directory: str, name: str) -> str:
    if (not name or name in (".", "..") or "/" in name or "\\" in name
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise TransferError("file_inspection", "source_name_invalid")
    return directory.rstrip("/") + "/" + name


def find_one_file(items: list[dict]) -> dict | None:
    if len(items) > 1:
        raise TransferError("file_inspection", "task_directory_not_unique")
    if not items:
        return None
    item = items[0]
    if item.get("is_dir") is not False:
        raise TransferError("file_inspection", "task_output_not_single_file")
    return item


def hash_info(meta: dict) -> dict[str, str]:
    info = meta.get("hash_info")
    if type(info) is not dict:
        return {}
    valid = {}
    widths = {"sha256": 64, "sha1": 40}
    for name, width in widths.items():
        value = info.get(name)
        if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{" + str(width) + r"}", value):
            valid[name] = value.lower()
    return valid


def open_file_response(raw_url: str, deadline: float, probe: bool = False):
    current = raw_url
    for redirects in range(6):
        parsed = urllib.parse.urlsplit(current)
        loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if (parsed.username is not None or parsed.password is not None or parsed.fragment
                or (parsed.scheme != "https" and not (loopback and parsed.scheme == "http"))):
            raise TransferError("integrity_check", "download_url_invalid")
        if time.monotonic() >= deadline:
            raise TransferError("integrity_check", "operation_deadline", "unknown")
        headers = {"User-Agent": "lirtual-openlist-transfer/1.0"}
        if probe:
            headers["Range"] = "bytes=0-0"
        request = urllib.request.Request(current, headers=headers)
        try:
            response = FILE_OPENER.open(request, timeout=API_TIMEOUT)
        except urllib.error.HTTPError as failure:
            if failure.code in (301, 302, 303, 307, 308) and redirects < 5:
                location = failure.headers.get("Location")
                failure.close()
                if not location:
                    raise TransferError("integrity_check", "download_redirect_invalid")
                current = urllib.parse.urljoin(current, location)
                continue
            failure.close()
            raise TransferError("integrity_check", "download_http_error") from None
        except Exception:
            raise TransferError("integrity_check", "download_unavailable") from None
        if response.status != 200 and not (probe and response.status == 206):
            response.close()
            raise TransferError("integrity_check", "download_http_error")
        return response
    raise TransferError("integrity_check", "too_many_redirects")


def stream_hash(raw_url: str, expected_size: int, deadline: float, algorithm: str) -> str:
    if algorithm not in ("sha256", "sha1"):
        raise TransferError("integrity_check", "hash_algorithm_invalid")
    response = open_file_response(raw_url, deadline)
    digest = hashlib.new(algorithm)
    total = 0
    try:
        while True:
            if time.monotonic() >= deadline:
                raise TransferError("integrity_check", "operation_deadline", "unknown")
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > expected_size:
                raise TransferError("integrity_check", "content_size_mismatch")
            digest.update(chunk)
    except TransferError:
        raise
    except Exception:
        raise TransferError("integrity_check", "download_incomplete", "unknown") from None
    finally:
        response.close()
    if total != expected_size:
        raise TransferError("integrity_check", "content_size_mismatch")
    return digest.hexdigest()


def stream_sha256(raw_url: str, expected_size: int, deadline: float) -> str:
    return stream_hash(raw_url, expected_size, deadline, "sha256")


def probe_readable(destination: dict, deadline: float):
    url = destination.get("raw_url")
    if not isinstance(url, str) or not url:
        raise TransferError("source_delete", "target_unreadable_after_delete", "unknown")
    # For an empty file use a normal GET: a byte range would be unsatisfiable.
    size = destination["size"]
    response = open_file_response(url, deadline, probe=size > 0)
    try:
        if response.status == 206 and response.headers.get("Content-Range") != f"bytes 0-0/{size}":
            raise TransferError("source_delete", "target_changed_after_delete", "unknown")
        if bool(response.read(1)) != (size > 0):
            raise TransferError("source_delete", "target_unreadable_after_delete", "unknown")
    except TransferError:
        raise
    except Exception:
        raise TransferError("source_delete", "target_unreadable_after_delete", "unknown") from None
    finally:
        response.close()


def integrity(api: OpenListAPI, source_path: str, destination_path: str,
              source: dict, destination: dict, deadline: float) -> dict:
    if source.get("size") != destination.get("size"):
        raise TransferError("integrity_check", "size_mismatch")
    source_hashes = hash_info(source)
    destination_hashes = hash_info(destination)
    common = next((name for name in ("sha256", "sha1")
                   if name in source_hashes and name in destination_hashes), None)
    if common:
        if source_hashes[common] != destination_hashes[common]:
            raise TransferError("integrity_check", "content_hash_mismatch")
        return {"algorithm": common, "digest": source_hashes[common], "size": source["size"]}
    source_sha = source_hashes.get("sha256")
    destination_sha = destination_hashes.get("sha256")
    if source_sha is None:
        url = source.get("raw_url")
        if not isinstance(url, str) or not url:
            raise TransferError("integrity_check", "source_hash_unavailable")
        source_sha = stream_sha256(url, source["size"], deadline)
    if destination_sha is None:
        url = destination.get("raw_url")
        if not isinstance(url, str) or not url:
            raise TransferError("integrity_check", "destination_hash_unavailable")
        destination_sha = stream_sha256(url, destination["size"], deadline)
    if source_sha != destination_sha:
        raise TransferError("integrity_check", "content_hash_mismatch")
    return {"algorithm": "sha256", "digest": source_sha, "size": source["size"]}


def file_identity(meta: dict) -> tuple | None:
    # FsGet/refresh listing exposes modified and created, but no object ID.
    # A missing or zero modification time cannot establish unchanged content.
    modified = meta.get("modified")
    if not isinstance(modified, str) or not modified or modified.startswith("0001-"):
        return None
    return (meta.get("size"), modified, meta.get("created"))


def verify_target_after_source_removal(destination: dict, previous: dict, evidence: dict,
                                       deadline: float) -> dict:
    if destination.get("size") != evidence.get("size"):
        raise TransferError("source_delete", "target_changed_after_delete", "unknown")
    algorithm = evidence["algorithm"]
    digest = evidence["digest"]
    native = hash_info(destination).get(algorithm)
    if native is not None and native != digest:
        raise TransferError("source_delete", "target_changed_after_delete", "unknown")
    identity = file_identity(destination)
    if native == digest or (identity is not None and identity == file_identity(previous)):
        probe_readable(destination, deadline)
        return evidence
    if algorithm not in ("sha256", "sha1"):
        raise TransferError("source_delete", "target_hash_unavailable_after_delete", "unknown")
    raw_url = destination.get("raw_url")
    if not isinstance(raw_url, str) or not raw_url:
        raise TransferError("source_delete", "target_unreadable_after_delete", "unknown")
    if stream_hash(raw_url, destination["size"], deadline, algorithm) != digest:
        raise TransferError("source_delete", "target_changed_after_delete", "unknown")
    return evidence


def task_info(api: OpenListAPI, kind: str, task_id: str) -> dict:
    data = api.call("/api/task/" + kind + "/info", method="POST", query={"tid": task_id})
    # Pinned OpenList v4.2.6 serializes tache v0.2.2 State as an integer.
    if (type(data) is not dict or data.get("id") != task_id
            or type(data.get("state")) is not int or not 0 <= data["state"] <= 9):
        raise TransferError("task_poll", "task_info_invalid", "unknown")
    return data


def wait_task(api: OpenListAPI, kind: str, task_id: str, deadline: float) -> dict:
    while time.monotonic() < deadline:
        try:
            info = task_info(api, kind, task_id)
        except TransferError as failure:
            if failure.reason == "task_info_invalid":
                raise
            # Polling is read-only; a transient failure never resubmits work.
            time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
            continue
        state = info["state"]
        if state == 2:  # StateSucceeded
            return info
        if state in (4, 7):  # StateCanceled, StateFailed
            reason = "native_task_canceled" if state == 4 else "native_task_failed"
            raise TransferError("task_poll", reason)
        # Pending, Running, Canceling, Errored, Failing and retry hooks
        # are not terminal; wait for the actual final state.
        time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
    raise TransferError("task_poll", "operation_deadline", "unknown")


def wait_source_file(api: OpenListAPI, directory: str, deadline: float) -> dict:
    while time.monotonic() < deadline:
        try:
            item = find_one_file(api.list_dir(directory))
            if item is not None:
                return item
        except TransferError:
            pass
        time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
    raise TransferError("source_inspection", "source_file_not_observed", "unknown")


def wait_for_target(api: OpenListAPI, path: str, deadline: float) -> dict:
    while time.monotonic() < deadline:
        try:
            data = api.get_file(path)
            return data
        except TransferError:
            time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
    raise TransferError("copy_poll", "destination_not_observed", "unknown")


def run_transfer(api: OpenListAPI, values: dict, receipt: Receipt):
    deadline = time.monotonic() + OPERATION_BUDGET
    source_dir = task_directory(values["source_base"], values["attempt_id"])
    receipt.update(stage="storage_validation", source_directory=source_dir,
                   destination_directory=values["destination_dir"],
                   source_delete_requested=values["delete_source"])
    check_mounts(api, values["source_base"], values["destination_dir"])
    receipt.update(stage="destination_access_preflight")
    # A refreshed first page establishes directory access without enumerating
    # all files or consuming a download quota. Check name conflicts again
    # after the actual source filename is known.
    api.list_page(values["destination_dir"], 1)
    receipt.update(stage="source_preflight")
    if api.find_name(values["source_base"], pathlib.PurePosixPath(source_dir).name) is not None:
        raise TransferError("source_preflight", "task_directory_already_exists")
    available = api.call("/api/public/offline_download_tools", query={"path": values["source_base"]})
    if not isinstance(available, list) or "PikPak" not in available:
        raise TransferError("download_preflight", "pikpak_tool_unavailable")
    receipt.update(stage="source_directory_create", status="unknown",
                   source_directory_create_submitted=True)
    api.call("/api/fs/mkdir", method="POST", payload={"path": source_dir})

    receipt.update(stage="download_submit", status="unknown", source_directory_created=True,
                   download_submitted=True)
    try:
        data = api.call("/api/fs/add_offline_download", method="POST", payload={
            "path": source_dir, "urls": [values["url"]], "tool": "PikPak",
            "delete_policy": "delete_never",
        })
    except TransferError as failure:
        raise TransferError("download_submit", "submission_unconfirmed", "unknown") from failure
    tasks = data.get("tasks") if type(data) is dict else None
    if not isinstance(tasks, list) or len(tasks) != 1 or type(tasks[0]) is not dict:
        raise TransferError("download_submit", "task_identity_unavailable", "unknown")
    download_id = tasks[0].get("id")
    if not isinstance(download_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", download_id):
        raise TransferError("download_submit", "task_identity_unavailable", "unknown")
    receipt.update(download_task_id=download_id, stage="download_wait", status="running")
    wait_task(api, "offline_download", download_id, deadline)
    receipt.update(stage="source_inspection", download_completed=True)
    item = wait_source_file(api, source_dir, deadline)
    name = item["name"]
    source_file = child_path(source_dir, name)
    source_meta = api.get_file(source_file)
    dest_file = values["destination_dir"] + "/" + name
    receipt.update(stage="source_ready", source_file=source_file,
                   destination_file=dest_file, source_size=source_meta["size"],
                   source_file_observed=True)

    evidence = None
    destination_meta = None
    receipt.update(stage="destination_preflight")
    existing = api.find_name(values["destination_dir"], name)
    if existing is not None and existing.get("is_dir") is not False:
        raise TransferError("destination_preflight", "destination_name_is_directory")
    if existing is None:
        receipt.update(stage="copy_submit", status="unknown", copy_submitted=True)
        try:
            copy_data = api.call("/api/fs/copy", method="POST", payload={
                "src_dir": source_dir, "dst_dir": values["destination_dir"],
                "names": [name], "overwrite": False, "skip_existing": False, "merge": False,
            })
        except TransferError as failure:
            # A transport or server error can follow an accepted copy task.
            try:
                existing_meta = api.get_file(dest_file)
            except TransferError:
                raise TransferError("copy_submit", "copy_submission_unconfirmed", "unknown") from failure
            destination_meta = existing_meta
            evidence = integrity(api, source_file, dest_file, source_meta, destination_meta, deadline)
            copy_data = {"tasks": []}
            receipt.update(copy_reconciled=True, integrity=evidence)
        tasks = copy_data.get("tasks") if type(copy_data) is dict else None
        if tasks is None:
            tasks = []
        if not isinstance(tasks, list) or len(tasks) > 1:
            raise TransferError("copy_submit", "copy_task_identity_invalid", "unknown")
        if tasks:
            copy_id = tasks[0].get("id") if type(tasks[0]) is dict else None
            if not isinstance(copy_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", copy_id):
                raise TransferError("copy_submit", "copy_task_identity_unavailable", "unknown")
            receipt.update(copy_task_id=copy_id, stage="copy_wait", status="running")
            wait_task(api, "copy", copy_id, deadline)
            receipt.update(stage="copy_verify", copy_completed=True)
        else:
            receipt.update(stage="copy_verify", status="running")
    else:
        destination_meta = api.get_file(dest_file)
        evidence = integrity(api, source_file, dest_file, source_meta, destination_meta, deadline)
        receipt.update(copy_skipped_identical=True, integrity=evidence)

    if evidence is None:
        destination_meta = wait_for_target(api, dest_file, deadline)
        evidence = integrity(api, source_file, dest_file, source_meta, destination_meta, deadline)
    receipt.update(stage="target_verified", status="running", integrity=evidence,
                   target_verified=True, destination_size=destination_meta["size"])

    if values["delete_source"]:
        receipt.update(stage="source_delete", status="unknown", source_delete_submitted=True)
        remove_unconfirmed = False
        try:
            api.call("/api/fs/remove", method="POST", payload={
                "dir": source_dir, "names": [name],
            })
        except TransferError:
            # A transport failure may follow an accepted remove. Never replay.
            remove_unconfirmed = True
        try:
            left = api.find_name(source_dir, name)
            receipt.update(source_deleted=left is None)
            if left is not None:
                raise TransferError("source_delete", "source_still_present", "unknown")
            if api.find_name(values["destination_dir"], name) is None:
                raise TransferError("source_delete", "target_not_observed", "unknown")
            confirmed_target = api.get_file(dest_file)
            evidence = verify_target_after_source_removal(
                confirmed_target, destination_meta, evidence, deadline)
        except TransferError as failure:
            raise TransferError("source_delete", "delete_effect_unconfirmed", "unknown") from failure
        receipt.update(target_readable_after_delete=True, delete_reconciled=remove_unconfirmed,
                       integrity=evidence)
    else:
        receipt.update(source_deleted=False)

    receipt.update(stage="completed", status="succeeded", completed_at=int(time.time()))


def main() -> int:
    attempt = os.environ.get("ATTEMPT_ID", "")
    if not UUID.fullmatch(attempt):
        print("OpenList transfer input rejected: attempt_id_invalid", file=sys.stderr)
        return 2
    try:
        receipt = Receipt(attempt)
    except Exception:
        print("OpenList transfer receipt unavailable", file=sys.stderr)
        return 2
    try:
        values = validate_inputs(os.environ)
        receipt.update(stage="runtime_auth")
        token = read_private_token(TOKEN_FILE)
        api = OpenListAPI(token)
        run_transfer(api, values, receipt)
        print("OpenList transfer completed; signed result receipt is ready")
        return 0
    except TransferError as failure:
        stage = receipt.value["stage"]
        status = failure.status
        if failure.stage in ("openlist_api", "task_poll", "file_inspection"):
            # Preserve the business phase when a shared helper fails.
            if receipt.value["status"] == "unknown":
                status = "unknown"
        else:
            stage = failure.stage
        try:
            receipt.update(stage=stage, status=status, reason=failure.reason,
                           failed_at=int(time.time()))
        except Exception:
            pass
        print("OpenList transfer stopped at " + stage + ": " + failure.reason, file=sys.stderr)
        return 1
    except Exception:
        try:
            receipt.update(status="unknown", reason="unexpected_local_error",
                           failed_at=int(time.time()))
        except Exception:
            pass
        print("OpenList transfer stopped with an unclassified local error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
