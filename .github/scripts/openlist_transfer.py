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
    def __init__(self, attempt_id: str):
        temp = pathlib.Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        self.path = temp / RESULT_FILE_NAME
        self.value: dict = {
            "attempt_id": attempt_id,
            "status": "running",
            "stage": "input_validation",
        }
        self._write(initial=True)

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

    def list_dir(self, path: str) -> list[dict]:
        data = self.call("/api/fs/list", query={"path": path, "refresh": "true", "page": 1, "per_page": 100})
        content = data.get("content") if type(data) is dict else None
        total = data.get("total") if type(data) is dict else None
        if (not isinstance(content, list) or len(content) > 100 or type(total) is not int
                or total != len(content)):
            raise TransferError("file_inspection", "listing_invalid")
        if any(type(item) is not dict or not isinstance(item.get("name"), str) for item in content):
            raise TransferError("file_inspection", "listing_invalid")
        return content

    def find_name(self, path: str, name: str) -> dict | None:
        # Inspect only as many bounded pages as needed; large destination
        # directories remain usable without assuming an absent first-page item.
        for page in range(1, 1001):
            data = self.call("/api/fs/list", query={
                "path": path, "refresh": "true", "page": page, "per_page": 100,
            })
            content = data.get("content") if type(data) is dict else None
            total = data.get("total") if type(data) is dict else None
            if (not isinstance(content, list) or len(content) > 100 or type(total) is not int
                    or total < 0 or total > 100000):
                raise TransferError("file_inspection", "listing_invalid")
            matches = [item for item in content if type(item) is dict and item.get("name") == name]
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


def stream_sha256(raw_url: str, expected_size: int, deadline: float) -> str:
    current = raw_url
    for redirects in range(6):
        parsed = urllib.parse.urlsplit(current)
        loopback = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if (parsed.username is not None or parsed.password is not None or parsed.fragment
                or (parsed.scheme != "https" and not (loopback and parsed.scheme == "http"))):
            raise TransferError("integrity_check", "download_url_invalid")
        request = urllib.request.Request(current, headers={"User-Agent": "lirtual-openlist-transfer/1.0"})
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
        if response.status != 200:
            response.close()
            raise TransferError("integrity_check", "download_http_error")
        digest = hashlib.sha256()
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
    raise TransferError("integrity_check", "too_many_redirects")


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


def verify_target_after_source_removal(destination: dict, evidence: dict,
                                       deadline: float) -> dict:
    if destination.get("size") != evidence.get("size"):
        raise TransferError("source_delete", "target_changed_after_delete", "unknown")
    algorithm = evidence.get("algorithm")
    digest = evidence.get("digest")
    if algorithm in ("sha256", "sha1") and hash_info(destination).get(algorithm) == digest:
        return evidence
    if algorithm != "sha256":
        raise TransferError("source_delete", "target_hash_unavailable_after_delete", "unknown")
    raw_url = destination.get("raw_url")
    if not isinstance(raw_url, str) or not raw_url:
        raise TransferError("source_delete", "target_unreadable_after_delete", "unknown")
    actual = stream_sha256(raw_url, destination["size"], deadline)
    if actual != digest:
        raise TransferError("source_delete", "target_changed_after_delete", "unknown")
    return evidence


def task_info(api: OpenListAPI, kind: str, task_id: str) -> dict:
    data = api.call("/api/task/" + kind + "/info", method="POST", query={"tid": task_id})
    if type(data) is not dict or data.get("id") != task_id or not isinstance(data.get("state"), str):
        raise TransferError("task_poll", "task_info_invalid", "unknown")
    return data


def wait_task(api: OpenListAPI, kind: str, task_id: str, deadline: float) -> dict:
    while time.monotonic() < deadline:
        try:
            info = task_info(api, kind, task_id)
        except TransferError:
            # Polling is read-only; a transient failure never resubmits work.
            time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
            continue
        state = info["state"].lower()
        if state == "succeeded":
            return info
        if state in ("failed", "canceled", "cancelled", "errored"):
            raise TransferError("task_poll", "native_task_" + state)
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
                   destination_directory=values["destination_dir"])
    check_mounts(api, values["source_base"], values["destination_dir"])
    if api.find_name(values["source_base"], pathlib.PurePosixPath(source_dir).name) is not None:
        raise TransferError("source_preflight", "task_directory_already_exists")
    available = api.call("/api/public/offline_download_tools", query={"path": values["source_base"]})
    if not isinstance(available, list) or "PikPak" not in available:
        raise TransferError("download_preflight", "pikpak_tool_unavailable")
    receipt.update(stage="source_directory_create")
    api.call("/api/fs/mkdir", method="POST", payload={"path": source_dir})

    receipt.update(stage="download_submit", status="unknown")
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
    if not isinstance(download_id, str) or not download_id or len(download_id) > 256:
        raise TransferError("download_submit", "task_identity_unavailable", "unknown")
    receipt.update(download_task_id=download_id, stage="download_wait", status="running")
    wait_task(api, "offline_download", download_id, deadline)
    item = wait_source_file(api, source_dir, deadline)
    name = item["name"]
    source_file = child_path(source_dir, name)
    source_meta = api.get_file(source_file)
    dest_file = values["destination_dir"] + "/" + name
    receipt.update(stage="source_ready", source_file=source_file,
                   destination_file=dest_file, source_size=source_meta["size"])

    existing = api.find_name(values["destination_dir"], name)
    if existing is not None and existing.get("is_dir") is not False:
        raise TransferError("destination_preflight", "destination_name_is_directory")
    if existing is None:
        receipt.update(stage="copy_submit", status="unknown")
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
            evidence = integrity(api, source_file, dest_file, source_meta, existing_meta, deadline)
            copy_data = {"tasks": []}
            receipt.update(copy_reconciled=True, integrity=evidence)
        tasks = copy_data.get("tasks") if type(copy_data) is dict else None
        if tasks is None:
            tasks = []
        if not isinstance(tasks, list) or len(tasks) > 1:
            raise TransferError("copy_submit", "copy_task_identity_invalid", "unknown")
        if tasks:
            copy_id = tasks[0].get("id") if type(tasks[0]) is dict else None
            if not isinstance(copy_id, str) or not copy_id or len(copy_id) > 256:
                raise TransferError("copy_submit", "copy_task_identity_unavailable", "unknown")
            receipt.update(copy_task_id=copy_id, stage="copy_wait", status="running")
            wait_task(api, "copy", copy_id, deadline)
        else:
            receipt.update(stage="copy_verify", status="running")
    else:
        existing_meta = api.get_file(dest_file)
        evidence = integrity(api, source_file, dest_file, source_meta, existing_meta, deadline)
        receipt.update(copy_skipped_identical=True, integrity=evidence)

    destination_meta = wait_for_target(api, dest_file, deadline)
    evidence = integrity(api, source_file, dest_file, source_meta, destination_meta, deadline)
    receipt.update(stage="target_verified", status="running", integrity=evidence,
                   destination_size=destination_meta["size"])

    if values["delete_source"]:
        receipt.update(stage="source_delete", status="unknown")
        try:
            api.call("/api/fs/remove", method="POST", payload={
                "dir": source_dir, "names": [name],
            })
        except TransferError as failure:
            # Reconcile the exact task-owned file and already verified destination.
            try:
                left = api.find_name(source_dir, name)
                confirmed_target = api.get_file(dest_file)
                confirmed = verify_target_after_source_removal(confirmed_target, evidence, deadline)
            except TransferError:
                raise TransferError("source_delete", "delete_effect_unconfirmed", "unknown") from failure
            if left is not None:
                raise TransferError("source_delete", "source_delete_not_confirmed") from failure
            evidence = confirmed
            receipt.update(source_deleted=True, delete_reconciled=True, integrity=evidence)
        else:
            try:
                left = api.find_name(source_dir, name)
                confirmed_target = api.get_file(dest_file)
                evidence = verify_target_after_source_removal(confirmed_target, evidence, deadline)
            except TransferError as failure:
                raise TransferError("source_delete", "delete_effect_unconfirmed", "unknown") from failure
            if left is not None:
                raise TransferError("source_delete", "source_still_present", "unknown")
            receipt.update(source_deleted=True, integrity=evidence)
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
    stage = "input_validation"
    try:
        values = validate_inputs(os.environ)
        token = read_private_token(TOKEN_FILE)
        api = OpenListAPI(token)
        run_transfer(api, values, receipt)
        print("OpenList transfer completed; signed result receipt is ready")
        return 0
    except TransferError as failure:
        stage = failure.stage
        try:
            receipt.update(stage=failure.stage, status=failure.status, reason=failure.reason,
                           failed_at=int(time.time()))
        except Exception:
            pass
        print("OpenList transfer stopped at " + failure.stage + ": " + failure.reason, file=sys.stderr)
        return 1
    except Exception:
        try:
            receipt.update(stage=stage, status="unknown", reason="unexpected_local_error",
                           failed_at=int(time.time()))
        except Exception:
            pass
        print("OpenList transfer stopped with an unclassified local error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
