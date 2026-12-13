#!/usr/bin/env python3
"""Shared verified OpenList file delivery and explicit existing-file transfer."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlsplit

from openlist_api import (
    OpenListAPI, TransferError, UUID, TOKEN_FILE, OPERATION_BUDGET,
    child_path, valid_path, storage_for_path, read_private_token, wait_task,
    hash_info, stream_hash, integrity, file_identity,
    verify_target_after_source_removal,
)

TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")

class CloudReceipt:
    result_file_name = "cloud-download-result.json"

    def __init__(self, attempt_id: str, result_file_name=None):
        temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        self.path = temp / (result_file_name or self.result_file_name)
        self.value: dict = {
            "attempt_id": attempt_id,
            "status": "running",
            "stage": "input_validation",
        }
        self._write(initial=True)
        self._checkpoint()

    def _write(self, initial: bool = False):
        data = json.dumps({key: value for key, value in self.value.items() if value is not None and key != "attempt_id"},
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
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

    def _checkpoint(self):
        # This receipt contains only bounded counts, stable task identities,
        # phase and fixed reason codes; never URLs or remote paths.
        print("Cloud task checkpoint: " + json.dumps(self.value, separators=(",", ":")),
              flush=True)


def finish_failure(receipt, reason, status):
    value = receipt.value
    outcome = value.get("outcome")
    if outcome not in ("partial", "unknown", "failed"):
        progressed = any(value.get(key, 0) for key in
                         ("accepted_urls", "completed_urls", "verified_files", "removed_files", "removed_dirs"))
        outcome = "partial" if progressed else "unknown" if status == "unknown" else "failed"
    summary = value.get("summary") if value.get("outcome") == outcome else None
    if not summary:
        summary = "操作未完成，部分内容已核实。" if outcome == "partial" else (
            "操作结果未确认。" if outcome == "unknown" else "操作未完成。")
        if status == "unknown":
            summary += " 请核实原任务和网盘状态，不要直接重试。"
        elif outcome == "partial":
            summary += " 请核实已交付及尚未完成的内容后再续办。"
    receipt.update(status=status, outcome=outcome, summary=summary, reason=reason,
                   resume_condition="reconcile_original_attempt_no_replay")


def list_entries(api, path):
    entries = {}
    total = None
    for page in range(1, 1001):
        items, count = api.list_page(path, page)
        if total is not None and total != count:
            raise TransferError("file_inspection", "listing_changed")
        total = count
        for item in items:
            name = item["name"]
            child_path(path, name)
            if name in entries or type(item.get("is_dir")) is not bool:
                raise TransferError("file_inspection", "listing_ambiguous")
            entries[name] = item["is_dir"]
        if len(entries) == total:
            return entries
    raise TransferError("file_inspection", "listing_page_limit")


def remote_tree(api, directory):
    tree = {}
    pending = [""]
    while pending:
        relative = pending.pop()
        parent = directory + ("/" + relative if relative else "")
        for name, is_dir in list_entries(api, parent).items():
            key = (relative + "/" if relative else "") + name
            tree[key] = is_dir
            if is_dir:
                pending.append(key)
    return tree


def task_ids(data, expected):
    items = data.get("tasks") if type(data) is dict else None
    if (type(items) is not list or len(items) != expected or
            any(type(i) is not dict or not isinstance(i.get("id"), str)
                or not TASK_ID.fullmatch(i["id"]) for i in items)):
        raise TransferError("task_submit", "task_identity_unavailable", "unknown")
    return [i["id"] for i in items]


def ensure_directory(api, directory):
    parent, name = directory.rsplit("/", 1)
    existing = api.find_name(parent or "/", name)
    if existing is None:
        api.call("/api/fs/mkdir", method="POST", payload={"path": directory})
    elif existing.get("is_dir") is not True:
        raise TransferError("destination_preflight", "destination_name_conflict")
    api.list_page(directory, 1)


def verify_evidence(meta, evidence, deadline):
    if meta.get("size") != evidence["size"]:
        raise TransferError("integrity_check", "size_mismatch")
    algorithm = evidence["algorithm"]
    digest = hash_info(meta).get(algorithm)
    if digest is None:
        url = meta.get("raw_url")
        if not isinstance(url, str) or not url:
            raise TransferError("integrity_check", "download_url_unavailable")
        digest = stream_hash(url, meta["size"], deadline, algorithm)
    if digest != evidence["digest"]:
        raise TransferError("integrity_check", "content_hash_mismatch")


def copy_file(api, source, target, evidence, deadline, receipt, source_meta=None):
    source_dir, name = source.rsplit("/", 1)
    target_dir = target.rsplit("/", 1)[0]
    src = source_meta if source_meta is not None else api.get_file(source)
    existing = api.find_name(target_dir, name)
    if existing is not None and existing.get("is_dir") is not False:
        raise TransferError("destination_preflight", "destination_name_conflict")
    if existing is None:
        receipt.update(stage="copy_submit", status="unknown", copy_task_id=None, copy_reconciled=False)
        # A lost response may still have created a copy. Read back, never replay.
        try:
            # No retry on an ambiguous response, even if the file later appears.
            data = api.call("/api/fs/copy", method="POST", payload={
                "src_dir": source_dir, "dst_dir": target_dir, "names": [name],
                "overwrite": False, "skip_existing": False, "merge": False,
            })
            if type(data) is not dict:
                raise TransferError("copy_submit", "copy_response_invalid", "unknown")
            if data.get("tasks") is not None:
                copy_id, = task_ids(data, 1)
                receipt.update(stage="copy_wait", status="running", copy_task_id=copy_id)
                wait_task(api, "copy", copy_id, deadline)
            elif data.get("message") != "Copy operations completed immediately":
                raise TransferError("copy_submit", "copy_response_invalid", "unknown")
        except TransferError as exc:
            if receipt.value["status"] == "unknown" or exc.status == "unknown":
                try:
                    observed = api.get_file(target)
                    if evidence is not None:
                        verify_evidence(observed, evidence, deadline)
                    else:
                        integrity(api, source, target, src, observed, deadline)
                    receipt.update(copy_reconciled=True)
                except Exception:
                    pass
                raise TransferError("copy_submit", "copy_outcome_unconfirmed", "unknown") from None
            raise
    dst = api.get_file(target)
    if evidence is not None:
        verify_evidence(dst, evidence, deadline)
    else:
        evidence = integrity(api, source, target, src, dst, deadline)
    receipt.update(stage="target_verified", status="running",
                   verified_files=receipt.value["verified_files"] + 1)
    return dst, evidence


def remove_owned(api, parent, name):
    # Read-only reconciliation of a lost deletion response; no retry.
    try:
        api.call("/api/fs/remove", method="POST", payload={"dir": parent, "names": [name]})
    except TransferError:
        pass
    if api.find_name(parent, name) is not None:
        raise TransferError("source_cleanup", "source_removal_unconfirmed", "unknown")


def unchanged_target(current, previous, evidence, deadline):
    if current.get("size") != evidence["size"]:
        raise TransferError("integrity_check", "size_mismatch")
    native = hash_info(current).get(evidence["algorithm"])
    if native is not None:
        if native != evidence["digest"]:
            raise TransferError("integrity_check", "content_hash_mismatch")
        return
    identity = file_identity(current)
    if identity is None or identity != file_identity(previous):
        verify_evidence(current, evidence, deadline)


def deliver_tree(api, source, destination, tree, evidence_by_rel, deadline, receipt,
                 source_snapshot=None):
    """Copy one selected tree without overwriting conflicting files."""
    receipt.update(stage="destination_preflight")
    missing_dirs = set()
    reusable = {}
    for rel, is_dir in sorted(tree.items()):
        target = destination + "/" + rel
        parent, name = target.rsplit("/", 1)
        if any(rel.startswith(d + "/") for d in missing_dirs):
            continue
        existing = api.find_name(parent, name)
        if existing is None:
            if is_dir:
                missing_dirs.add(rel)
            continue
        if existing.get("is_dir") is not is_dir:
            raise TransferError("destination_preflight", "destination_name_conflict")
        if not is_dir:
            meta = api.get_file(target)
            evidence = evidence_by_rel.get(rel)
            if evidence is not None:
                verify_evidence(meta, evidence, deadline)
            else:
                src = source_snapshot[rel] if source_snapshot is not None else api.get_file(source + "/" + rel)
                evidence = integrity(api, source + "/" + rel, target, src, meta, deadline)
            reusable[rel] = (meta, evidence)
    files = []
    for rel, is_dir in sorted(tree.items()):
        target = destination + "/" + rel
        if is_dir:
            ensure_directory(api, target)
        elif rel in reusable:
            previous, evidence = reusable[rel]
            meta = api.get_file(target)
            unchanged_target(meta, previous, evidence, deadline)
            receipt.update(stage="target_verified", status="running",
                           verified_files=receipt.value["verified_files"] + 1)
            files.append((target, meta, evidence))
        else:
            meta, evidence = copy_file(api, source + "/" + rel, target,
                evidence_by_rel.get(rel), deadline, receipt,
                source_meta=source_snapshot[rel] if source_snapshot is not None else None)
            files.append((target, meta, evidence))
    return files

def validate_inputs(inputs):
    attempt = inputs.get("attempt_id", "")
    source, destination = inputs.get("source"), inputs.get("path")
    operation = inputs.get("operation", "copy")
    if (not UUID.fullmatch(attempt) or not isinstance(source, str)
            or not isinstance(destination, str) or not valid_path(source)
            or not valid_path(destination) or source == "/"
            or "//" in source or "//" in destination
            or operation not in ("copy", "move")):
        raise TransferError("input_validation", "invalid_transfer_input")
    return attempt, source.rstrip("/"), destination.rstrip("/") or "/", operation


def namespace(storage):
    driver = re.sub(r"[^a-z0-9]", "", storage.get("driver", "").lower())
    if driver in ("pikpak", "115open"):
        return driver
    if driver == "webdav":
        try:
            addition = storage.get("addition", {})
            if isinstance(addition, str):
                addition = json.loads(addition)
            url = urlsplit(addition.get("address", ""))
            if url.scheme == "https" and url.hostname == "app.koofr.net":
                return "koofr"
        except (ValueError, TypeError, AttributeError):
            pass
    return None


def check_storage_boundary(storages, source, target, operation):
    src = storage_for_path(storages, source)
    dst = storage_for_path(storages, target)
    if operation == "move":
        if source == src[0]:
            raise TransferError("source_preflight", "mount_root_move_forbidden")
        def identity(mount):
            matches = [s for s in storages if s.get("mount_path", "").rstrip("/") == mount[0] and not s.get("disabled")]
            return namespace(matches[0]) if len(matches) == 1 else None
        a, b = identity(src), identity(dst)
        if not a or not b or (a == b and src[0] != dst[0]):
            raise TransferError("source_preflight", "storage_alias_unconfirmed")
    return src, dst


def check_source(current, previous, evidence, deadline, *, require_content=False):
    if current.get("size") != previous.get("size"):
        raise TransferError("source_verify", "source_changed")
    before, after = file_identity(previous), file_identity(current)
    if before is not None and after != before:
        raise TransferError("source_verify", "source_changed")
    if require_content:
        # Metadata is not a content identity. Only a comparable native
        # digest or a new stream hash can authorize destructive removal.
        verify_evidence(current, evidence, deadline)
    else:
        unchanged_target(current, previous, evidence, deadline)


def fresh_file(api, path):
    # FsGet can resolve from OpenList's directory cache. Refresh the
    # parent listing first, and reject an observed missing/type change.
    parent, name = path.rsplit("/", 1)
    entry = api.find_name(parent or "/", name)
    if entry is None or entry.get("is_dir") is not False:
        raise TransferError("source_verify", "file_identity_changed")
    meta = api.get_file(path)
    for key in ("size", "modified", "created", "hash_info"):
        if key in entry and entry[key] != meta.get(key):
            raise TransferError("source_verify", "file_identity_changed")
    return meta


def run_transfer(api, values, receipt):
    _, source, destination, operation = values
    parent, name = source.rsplit("/", 1)
    parent = parent or "/"
    target = child_path(destination, name)
    if (source == target or source.startswith(target + "/")
            or target.startswith(source + "/")):
        raise TransferError("source_preflight", "source_destination_overlap")
    receipt.update(stage="preflight", operation=operation, status="running",
                   verified_files=0, removed_files=0, removed_dirs=0)
    storages = api.storages()
    src_storage, dst_storage = check_storage_boundary(storages, source, target, operation)
    api.list_page(destination, 1)
    entry = api.find_name(parent, name)
    if entry is None or type(entry.get("is_dir")) is not bool:
        raise TransferError("source_preflight", "source_missing")
    is_dir = entry["is_dir"]
    def selected_tree():
        current = api.find_name(parent, name)
        if current is None or current.get("is_dir") is not is_dir:
            raise TransferError("source_verify", "source_changed")
        result = {name: is_dir}
        if is_dir:
            result.update({name + "/" + rel: kind for rel, kind in remote_tree(api, source).items()})
        return result
    tree = selected_tree()
    src_base, dst_base = parent.rstrip("/"), destination.rstrip("/")
    for rel in tree:
        if (storage_for_path(storages, src_base + "/" + rel) != src_storage
                or storage_for_path(storages, dst_base + "/" + rel) != dst_storage):
            raise TransferError("source_preflight", "nested_storage_boundary")
    snapshot = {rel: api.get_file(src_base + "/" + rel)
                for rel, kind in tree.items() if not kind}
    receipt.update(total_files=len(snapshot), total_dirs=len(tree) - len(snapshot))
    deadline = time.monotonic() + OPERATION_BUDGET
    files = deliver_tree(api, src_base, dst_base, tree, {}, deadline,
                         receipt, source_snapshot=snapshot)
    verified = {path[len(dst_base) + 1:]: (meta, evidence) for path, meta, evidence in files}
    def verify_file(rel, require_distinct=False, *, require_content=False):
        get_file = (lambda path: fresh_file(api, path)) if require_content else api.get_file
        src = get_file(src_base + "/" + rel)
        dst = get_file(dst_base + "/" + rel)
        previous, evidence = verified[rel]
        check_source(src, snapshot[rel], evidence, deadline, require_content=require_content)
        if require_distinct and src.get("raw_url") and src.get("raw_url") == dst.get("raw_url"):
            raise TransferError("source_verify", "source_target_alias")
        verify_target_after_source_removal(dst, previous, evidence, deadline,
                                          require_content=require_content)
    if selected_tree() != tree:
        raise TransferError("source_verify", "source_tree_changed")
    moving = operation == "move"
    # All selected files must pass the move admission check before any
    # deletion. Revalidate individual files again immediately before removal
    # because an external writer can change them during directory cleanup.
    for rel in verified:
        verify_file(rel, moving, require_content=moving)
    if moving:
        if selected_tree() != tree:
            raise TransferError("source_verify", "source_tree_changed")
        for rel, kind in tree.items():
            if kind:
                api.list_page(dst_base + "/" + rel, 1)
        for rel, kind in sorted(tree.items(), key=lambda x: (-x[0].count("/"), x[0])):
            src, dst = src_base + "/" + rel, dst_base + "/" + rel
            if kind:
                if list_entries(api, src):
                    raise TransferError("source_cleanup", "source_directory_not_empty")
                api.list_page(dst, 1)
            else:
                verify_file(rel, True, require_content=True)
            receipt.update(stage="source_cleanup", status="unknown")
            directory, item = src.rsplit("/", 1)
            remove_owned(api, directory or "/", item)
            count = "removed_dirs" if kind else "removed_files"
            receipt.update(**{count: receipt.value[count] + 1})
            if kind:
                api.list_page(dst, 1)
            else:
                previous, evidence = verified[rel]
                verify_target_after_source_removal(fresh_file(api, dst), previous, evidence, deadline)
            receipt.update(status="running")
    receipt.update(stage="completed", status="succeeded",
                   outcome="moved" if operation == "move" else "copied",
                   summary="移动完成，目标内容已校验，选定源已清理。" if operation == "move"
                   else "复制完成，目标内容已校验，源文件保留。")


def main():
    attempt = os.environ.get("ATTEMPT_ID", "")
    if not UUID.fullmatch(attempt):
        return 2
    receipt = CloudReceipt(attempt, "cloud-transfer-result.json")
    try:
        inputs = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["inputs"]
        values = validate_inputs(inputs)
        if values[0] != attempt:
            raise TransferError("input_validation", "attempt_identity_mismatch")
        run_transfer(OpenListAPI(read_private_token(TOKEN_FILE)), values, receipt)
        return 0
    except TransferError as exc:
        status = "unknown" if receipt.value["status"] == "unknown" or exc.status == "unknown" else "failed"
        finish_failure(receipt, exc.reason, status)
        return 1
    except Exception:
        finish_failure(receipt, "unexpected_local_error", "unknown")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
