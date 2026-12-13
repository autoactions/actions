#!/usr/bin/env python3
"""OpenList native API, task polling and verified file integrity helpers."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request


BASE = "http://127.0.0.1:5244"
TOKEN_FILE = pathlib.Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "openlist-data" / "task-token"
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


def valid_path(value: str) -> bool:
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 1000
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or "\\" in value or value == "/"):
        return False
    pieces = value.split("/")
    return all(piece not in (".", "..") for piece in pieces)


class OpenListAPI:
    def __init__(self, token: str):
        self.token = token

    def call(self, route: str, method: str = "GET", payload=None, query=None, *, deadline=None):
        url = BASE + route
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        request = urllib.request.Request(
            url, data=data, method=method,
            headers={"Authorization": self.token, "Content-Type": "application/json",
                     "Accept": "application/json", "User-Agent": "lirtual-openlist-transfer/1.0"},
        )
        timeout = API_TIMEOUT
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransferError("openlist_api", "request_deadline_before_start", "unknown")
            timeout = min(timeout, remaining)
        try:
            with API_OPENER.open(request, timeout=timeout) as response:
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
        if deadline is not None and time.monotonic() >= deadline:
            raise TransferError("openlist_api", "request_deadline", "unknown")
        try:
            result = json.loads(raw)
        except Exception:
            raise TransferError("openlist_api", "response_invalid") from None
        if type(result) is not dict or result.get("code") != 200:
            failure = TransferError("openlist_api", "operation_rejected")
            failure.api_code = result.get("code") if type(result) is dict else None
            raise failure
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


def child_path(directory: str, name: str) -> str:
    if (not name or name in (".", "..") or "/" in name or "\\" in name
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise TransferError("file_inspection", "source_name_invalid")
    return directory.rstrip("/") + "/" + name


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
                                       deadline: float, *, require_content=False) -> dict:
    if destination.get("size") != evidence.get("size"):
        raise TransferError("source_delete", "target_changed_after_delete", "unknown")
    algorithm = evidence["algorithm"]
    digest = evidence["digest"]
    native = hash_info(destination).get(algorithm)
    if native is not None and native != digest:
        raise TransferError("source_delete", "target_changed_after_delete", "unknown")
    identity = file_identity(destination)
    if native == digest or (not require_content and identity is not None
                            and identity == file_identity(previous)):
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


def task_info(api: OpenListAPI, kind: str, task_id: str, *, deadline=None) -> dict:
    kwargs = {} if deadline is None else {"deadline": deadline}
    data = api.call("/api/task/" + kind + "/info", method="POST", query={"tid": task_id}, **kwargs)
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
