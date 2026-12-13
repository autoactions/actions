#!/usr/bin/env python3
"""Native offline submission and verified aria2 file delivery."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import subprocess
import time
from urllib.parse import urlsplit, parse_qs

from openlist_api import (
    OpenListAPI, TransferError, UUID, TOKEN_FILE, OPERATION_BUDGET,
    child_path, valid_path, storage_for_path, read_private_token, wait_task, task_info,
    verify_target_after_source_removal,
)

from cloud_transfer import (CloudReceipt, list_entries, remote_tree, task_ids,
    ensure_directory, verify_evidence, copy_file, remove_owned, deliver_tree, finish_failure)

TOOLS = {"aria2": {"http", "https", "ftp", "magnet"},
         "PikPak": {"http", "https", "magnet"},
         "115 Open": {"http", "https", "magnet"}}
TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
POLL_INTERVAL = 2
CONTAINER_TEMP = PurePosixPath("/opt/openlist/data/temp/aria2")


def validate_inputs(env):
    attempt = env.get("ATTEMPT_ID", "")
    tool = env.get("CLOUD_TOOL", "aria2")
    path = env.get("CLOUD_PATH", "")
    if not UUID.fullmatch(attempt):
        raise TransferError("input_validation", "attempt_id_invalid")
    if tool not in TOOLS or not valid_path(path) or "//" in path:
        raise TransferError("input_validation", "tool_or_path_invalid")
    try:
        urls = json.loads(env.get("CLOUD_URLS", ""))
        if type(urls) is not list or not urls:
            raise ValueError
        for url in urls:
            if (type(url) is not str or not url or url != url.strip()
                    or any(ord(c) < 32 or ord(c) == 127 for c in url)):
                raise ValueError
            parsed = urlsplit(url)
            if (parsed.scheme not in TOOLS[tool] or parsed.username is not None
                    or parsed.password is not None or parsed.fragment):
                raise ValueError
            if parsed.scheme == "magnet":
                if not any(re.fullmatch(r"urn:btih:(?:[0-9a-fA-F]{40}|[A-Z2-7a-z]{32})", xt) for xt in parse_qs(parsed.query).get("xt", [])):
                    raise ValueError
            elif not parsed.hostname:
                raise ValueError
            _ = parsed.port
    except (ValueError, TypeError):
        raise TransferError("input_validation", "urls_invalid_or_protocol_unsupported") from None
    return attempt, urls, path.rstrip("/"), tool


def task_inputs(env):
    """Read dispatch values without echoing private URLs/paths in step env."""
    event_path = env.get("GITHUB_EVENT_PATH")
    if not event_path:
        return env  # Local synthetic tests.
    try:
        with open(event_path, "rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError
        inputs = json.loads(raw)["inputs"]
        if type(inputs) is not dict or inputs.get("attempt_id") != env.get("ATTEMPT_ID"):
            raise ValueError
        return {"ATTEMPT_ID": env["ATTEMPT_ID"], "CLOUD_URLS": inputs["urls"],
                "CLOUD_PATH": inputs["path"], "CLOUD_TOOL": inputs.get("tool", "aria2")}
    except (OSError, ValueError, TypeError, KeyError):
        raise TransferError("input_validation", "dispatch_inputs_invalid") from None


def local_tree(root):
    tree = {}
    pending = [root]
    while pending:
        for item in pending.pop().iterdir():
            relative = item.relative_to(root).as_posix()
            child_path("/", item.name)
            if item.is_symlink() or not (item.is_file() or item.is_dir()):
                raise TransferError("source_inspection", "local_source_invalid")
            tree[relative] = item.is_dir()
            if tree[relative]:
                pending.append(item)
    return tree


def tasks(api, kind):
    # A task may transition between the two lists. Read active first, then
    # terminal; a duplicate is replaced with the later terminal observation.
    result = {}
    for route in ("undone", "done"):
        data = api.call(f"/api/task/{kind}/{route}")
        if type(data) is not list:
            raise TransferError("task_poll", "task_listing_invalid", "unknown")
        for item in data:
            if (type(item) is not dict or not isinstance(item.get("id"), str)
                    or not TASK_ID.fullmatch(item["id"]) or type(item.get("state")) is not int
                    or not isinstance(item.get("name"), str)):
                raise TransferError("task_poll", "task_listing_invalid", "unknown")
            result[item["id"]] = item
    return list(result.values())


def mkdir_new(api, directory):
    parent, name = directory.rsplit("/", 1)
    parent = parent or "/"
    if api.find_name(parent, name) is not None:
        raise TransferError("source_preflight", "task_directory_already_exists")
    api.call("/api/fs/mkdir", method="POST", payload={"path": directory})
    if list_entries(api, directory):
        raise TransferError("source_preflight", "task_directory_not_empty", "unknown")


def wait_aria2_transfer(api, stage, mount, deadline, receipt, magnet=False):
    """Associate every native transfer child with its unique local UUID tree."""
    actual = stage[len(mount):] if mount != "/" else stage
    suffix = f") to [{mount}]({actual})"
    prefix = f"transfer []({CONTAINER_TEMP}/"
    host_base = Path(os.environ["RUNNER_TEMP"]) / "openlist-data/temp/aria2"
    while time.monotonic() < deadline:
        records = tasks(api, "offline_download_transfer")
        roots = set()
        for record in records:
            name = record["name"]
            if name.startswith(prefix) and name.endswith(suffix):
                tail = name[len(prefix):-len(suffix)]
                uid, sep, rel = tail.partition("/")
                if sep and UUID.fullmatch(uid) and "/" not in rel:
                    roots.add(uid)
        if len(roots) > 1:
            raise TransferError("transfer_wait", "transfer_ownership_ambiguous", "unknown")
        if not roots:
            time.sleep(POLL_INTERVAL)
            continue
        uid = next(iter(roots))
        local = host_base / uid
        if local.is_symlink() or not local.is_dir():
            raise TransferError("transfer_wait", "local_source_unavailable", "unknown")
        tree = local_tree(local)
        if not tree:
            raise TransferError("transfer_wait", "empty_download_output")
        expected = {}
        for rel in tree:
            p = PurePosixPath(rel)
            dst = actual if str(p.parent) == "." else actual + "/" + p.parent.as_posix()
            name = f"{prefix}{uid}/{rel}) to [{mount}]({dst})"
            expected[name] = rel
        owned = [r for r in records if r["name"].startswith(prefix + uid + "/")]
        # Native Download may become succeeded when the BT payload enters
        # seeding, just before aria2 removes its root .aria2 control file.
        # OpenList has already enqueued that sidecar by then. A torrent has
        # one payload root (nested files are under it), so only its exact
        # root sibling can be a transient control file. Wait for actual
        # disappearance; never ignore a missing payload or nested .aria2.
        controls = {}
        if magnet:
            for rel in tree:
                if "/" in rel:
                    continue
                name = rel + ".aria2"
                task_name = f"{prefix}{uid}/{name}) to [{mount}]({actual})"
                if any(r["name"] == task_name for r in owned):
                    controls[task_name] = name
            if any(name in tree for name in controls.values()):
                time.sleep(POLL_INTERVAL)
                continue
        payload = [r for r in owned if r["name"] not in controls]
        control_tasks = [r for r in owned if r["name"] in controls]
        if any(r["name"] not in expected for r in payload):
            raise TransferError("transfer_wait", "transfer_tree_mismatch", "unknown")
        if any(r["state"] in (4, 7) for r in payload):
            raise TransferError("transfer_wait", "native_transfer_failed")
        if (len(payload) == len(expected) and {r["name"] for r in payload} == set(expected)
                and all(r["state"] == 2 for r in payload)
                and all(r["state"] in (2, 4, 7) for r in control_tasks)):
            receipt.update(local_source_id=uid, native_transfer_count=len(owned),
                           transient_control_count=len(control_tasks))
            return local, tree, set(controls.values())
        time.sleep(POLL_INTERVAL)
    raise TransferError("transfer_wait", "operation_deadline", "unknown")


def local_evidence(file, deadline):
    digest = hashlib.sha256()
    size = 0
    with file.open("rb") as handle:
        while True:
            if time.monotonic() >= deadline:
                raise TransferError("integrity_check", "operation_deadline", "unknown")
            data = handle.read(1024 * 1024)
            if not data:
                break
            digest.update(data)
            size += len(data)
    return {"algorithm": "sha256", "digest": digest.hexdigest(), "size": size}


def choose_source(api, destination, tool):
    storages = api.storages()
    mount, driver = storage_for_path(storages, destination)
    if tool == "aria2":
        return destination, mount
    native_driver = {"PikPak": "pikpak", "115 Open": "115open"}[tool]
    if driver == native_driver:
        return destination, mount
    raise TransferError("storage_validation", "native_tool_destination_mismatch")


def probe_aria2(api, deadline):
    # The pinned image's supervisor may start aria2 after OpenList's initial
    # tool discovery. Read the persisted endpoint; do not call SetAria2,
    # which would write settings. Native AddURL lazily initializes the client
    # before creating a task when initial discovery missed the daemon.
    uri = api.call("/api/admin/setting/get", query={"key": "aria2_uri"})
    secret = api.call("/api/admin/setting/get", query={"key": "aria2_secret"})
    if (type(uri) is not dict or uri.get("value") not in (
            "http://localhost:6800/jsonrpc", "http://127.0.0.1:6800/jsonrpc")
            or type(secret) is not dict or secret.get("value") != ""):
        raise TransferError("download_preflight", "aria2_configuration_mismatch")
    request = json.dumps({"jsonrpc": "2.0", "id": "ready", "method": "aria2.getVersion"})
    until = min(deadline, time.monotonic() + 20)
    while time.monotonic() < until:
        try:
            result = subprocess.run([
                "docker", "exec", "session-openlist", "wget", "-qO-",
                "--header=Content-Type: application/json", "--post-data=" + request,
                "http://127.0.0.1:6800/jsonrpc",
            ], capture_output=True, timeout=3, check=True)
            data = json.loads(result.stdout)
            if data.get("id") == "ready" and data.get("result", {}).get("version") == "1.37.0":
                return
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(1)
    raise TransferError("download_preflight", "aria2_rpc_unavailable")


# OpenList v4.2.6 exposes 115 Open's phase-specific SDK status strings.
# PikPak only exposes the provider's arbitrary Message, not Phase.
# DownloadTask.Update writes that message before the task manager records
# failure, so even an empty message with Running and no error is ambiguous.
# A completed, succeeded native task is positive evidence; an ambiguous
# PikPak task is Unknown at the deadline, never accepted from a prefix.
NATIVE_ACCEPTANCE_BUDGET = 60
_115_ACCEPTED = {
    "[115 Open]: Ready to start offline download",
    "[115 Open]: Offline task downloading",
    "[115 Open]: Offline download completed",
}


def native_observation(info, tool, expected_name):
    if info.get("name") != expected_name:
        return "unknown"
    status = info.get("status")
    if not isinstance(status, str):
        return "unknown"
    if tool == "115 Open" and status == "[115 Open]: Offline download failed":
        return "rejected"
    if tool == "PikPak" and status == "[PikPak]: the task has been deleted":
        return "unknown"
    if info["state"] in (4, 7):
        # A terminal local failure may be a lost provider response, not a
        # provider rejection. Only the explicit remote-failure projection
        # produced by Update is evidence of rejection.
        if (tool == "PikPak" and info["state"] == 7
                and status.startswith("[PikPak]: ")
                and info.get("error") == f'failed to download {info.get("id")}, error: {status[len("[PikPak]: "):]}'):
            return "rejected"
        return "unknown"
    if info["state"] not in (1, 2) or info.get("error") != "":
        return None
    if tool == "115 Open" and status in _115_ACCEPTED:
        return "accepted"
    if (tool == "PikPak" and info["state"] == 2
            and status == "offline download completed, maybe transferring"):
        # Pinned Run falls through the case-sensitive "Pikpak" check and
        # writes this completion status only after Update succeeds.
        return "accepted"
    return None


def submit_native(api, urls, destination, tool, receipt):
    deadline = time.monotonic() + NATIVE_ACCEPTANCE_BUDGET
    counts = {"accepted": 0, "rejected": 0, "unknown": 0, "not_submitted": 0}
    pending = {}
    uncertain_urls = set()

    def record(index, task_id, outcome):
        counts[outcome] += 1
        receipt.update(stage="native_acceptance", status="running",
                       url_index=index, download_task_id=task_id,
                       accepted_urls=counts["accepted"],
                       rejected_urls=counts["rejected"],
                       unknown_urls=counts["unknown"],
                       not_submitted_urls=counts["not_submitted"])

    for index, url in enumerate(urls, 1):
        if time.monotonic() >= deadline:
            # The remainder has not reached AddURL. Record it once, rather
            # than spend unbounded time writing individual checkpoints.
            counts["not_submitted"] += len(urls) - index
            record(index, None, "not_submitted")
            break
        if url in uncertain_urls:
            record(index, None, "not_submitted")
            continue
        receipt.update(stage="download_submit", status="unknown",
                       url_index=index, download_task_id=None)
        try:
            data = api.call("/api/fs/add_offline_download", method="POST", payload={
                "path": destination, "urls": [url], "tool": tool,
                "delete_policy": "delete_never",
            }, deadline=deadline)
            task_id, = task_ids(data, 1)
            if task_id in pending:
                raise TransferError("task_submit", "task_identity_ambiguous", "unknown")
        except TransferError as exc:
            # The pinned handler rejects malformed/unauthorized requests
            # before AddURL. Other failures may follow an external effect.
            if exc.reason == "request_deadline_before_start":
                counts["not_submitted"] += len(urls) - index
                record(index, None, "not_submitted")
                break
            if getattr(exc, "api_code", None) in (400, 403):
                record(index, None, "rejected")
            else:
                uncertain_urls.add(url)
                record(index, None, "unknown")
            continue
        pending[task_id] = (index, f"download {url} to ({destination})")
        receipt.update(stage="native_acceptance", status="running",
                       download_task_id=task_id,
                       submitted_urls=receipt.value["submitted_urls"] + 1)

    while pending and time.monotonic() < deadline:
        for task_id, (index, name) in list(pending.items()):
            if time.monotonic() >= deadline:
                break
            try:
                info = task_info(api, "offline_download", task_id, deadline=deadline)
                if time.monotonic() >= deadline:
                    break
                outcome = native_observation(info, tool, name)
            except TransferError:
                continue  # A bounded read-only reconciliation, never AddURL again.
            if outcome is not None:
                record(index, task_id, outcome)
                del pending[task_id]
        if pending:
            time.sleep(min(POLL_INTERVAL, max(0, deadline - time.monotonic())))
    for task_id, (index, _) in pending.items():
        record(index, task_id, "unknown")
    outcome = ("submitted" if counts["accepted"] == len(urls) else
               "partial" if counts["accepted"] else
               "unknown" if counts["unknown"] else "failed")
    if outcome == "submitted":
        summary = f"已确认 {counts['accepted']} 个离线任务受理。请在网盘查看下载进度。"
    else:
        summary = (f"离线任务：已确认受理 {counts['accepted']}，明确拒绝 {counts['rejected']}，"
                   f"受理未确认 {counts['unknown']}，未提交 {counts['not_submitted']}。")
        if counts["unknown"]:
            summary += " 请在网盘核实原任务，不要重复提交。"
    receipt.update(stage="completed" if outcome == "submitted" else "native_acceptance",
                   status="succeeded" if outcome == "submitted" else
                   "unknown" if counts["unknown"] else "failed",
                   outcome=outcome, summary=summary)
    if outcome != "submitted":
        raise TransferError("native_acceptance", "native_submission_unconfirmed" if counts["unknown"]
                            else "native_submission_incomplete" if counts["not_submitted"]
                            else "native_submission_rejected",
                            "unknown" if counts["unknown"] else "failed")


def run_download(api, values, receipt):
    attempt, urls, destination, tool = values
    deadline = time.monotonic() + OPERATION_BUDGET
    receipt.update(stage="preflight", tool=tool, total_urls=len(urls),
                   submitted_urls=0, completed_urls=0, verified_files=0, cleaned_urls=0,
                   accepted_urls=0, rejected_urls=0, unknown_urls=0, not_submitted_urls=0)
    api.list_page(destination, 1)
    source, mount = choose_source(api, destination, tool)
    api.list_page(source, 1)
    available = api.call("/api/public/offline_download_tools", query={"path": source})
    if type(available) is not list:
        raise TransferError("download_preflight", "native_tool_unavailable")
    if tool == "aria2":
        probe_aria2(api, deadline)
    elif tool not in available:
        raise TransferError("download_preflight", "native_tool_unavailable")
    if tool != "aria2":
        return submit_native(api, urls, destination, tool, receipt)
    batch = child_path(source, "_cloud-download-" + attempt.lower())
    receipt.update(stage="staging_create", status="unknown")
    mkdir_new(api, batch)
    items = []
    for index, url in enumerate(urls, 1):
        stage = child_path(batch, str(index))
        mkdir_new(api, stage)
        receipt.update(stage="download_submit", status="unknown", url_index=index,
                       download_task_id=None)
        # One URL per owned directory avoids ambiguity on partial acceptance
        # of OpenList's multi-URL API, while native workers run concurrently.
        try:
            data = api.call("/api/fs/add_offline_download", method="POST", payload={
                "path": stage, "urls": [url], "tool": tool, "delete_policy": "delete_never",
            })
            task_id, = task_ids(data, 1)
        except TransferError:
            # The response may be lost after the task starts. Reconcile by
            # exact native task name (contains the private stage); never replay.
            matches = [t for t in tasks(api, "offline_download")
                       if t["name"] == f"download {url} to ({stage})"]
            if len(matches) == 1:
                receipt.update(download_task_id=matches[0]["id"],
                               submitted_urls=len(items) + 1)
            raise TransferError("download_submit", "submission_unconfirmed", "unknown") from None
        items.append((stage, task_id, urlsplit(url).scheme == "magnet"))
        receipt.update(download_task_id=task_id, submitted_urls=len(items),
                       stage="download_wait", status="running")

    verified = []
    for index, (stage, task_id, magnet) in enumerate(items, 1):
        receipt.update(url_index=index, download_task_id=task_id, stage="download_wait",
                       status="running", local_source_id=None, native_transfer_count=0, transient_control_count=0, copy_task_id=None, copy_reconciled=False)
        wait_task(api, "offline_download", task_id, deadline)
        local = None
        local_hashes = {}
        receipt.update(stage="transfer_wait")
        local, tree, controls = wait_aria2_transfer(api, stage, mount, deadline, receipt, magnet)
        # The native recursive transfer does not materialize empty
        # directories. Restore only directories present in the source tree.
        for rel, is_dir in sorted(tree.items()):
            if is_dir:
                ensure_directory(api, stage + "/" + rel)
        stage_tree = remote_tree(api, stage)
        if (any(stage_tree.get(name) is True for name in controls)
                or {name: kind for name, kind in stage_tree.items() if name not in controls} != tree):
            raise TransferError("transfer_verify", "transfer_tree_mismatch")
        for rel, is_dir in tree.items():
            if not is_dir:
                evidence = local_evidence(local / rel, deadline)
                verify_evidence(api.get_file(stage + "/" + rel), evidence, deadline)
                local_hashes[rel] = evidence
        if not tree:
            raise TransferError("source_inspection", "empty_download_output")
        if source == destination and PurePosixPath(batch).name in tree:
            raise TransferError("destination_preflight", "source_destination_overlap")
        files = deliver_tree(api, stage, destination, tree, local_hashes, deadline, receipt)
        verified.append((stage, stage_tree, files, task_id, receipt.value.get("local_source_id"), receipt.value.get("native_transfer_count"), receipt.value.get("transient_control_count")))
        receipt.update(stage="item_verified", completed_urls=index)

    # No remote source cleanup until every item and native child is verified.
    for index, (stage, tree, files, task_id, local_id, count, controls_count) in enumerate(verified, 1):
        receipt.update(stage="source_cleanup", status="unknown", url_index=index, download_task_id=task_id,
                       local_source_id=local_id, native_transfer_count=count, transient_control_count=controls_count, copy_task_id=None, copy_reconciled=False)
        if remote_tree(api, stage) != tree:
            raise TransferError("source_cleanup", "source_tree_changed", "unknown")
        for target, meta, evidence in files:
            verify_target_after_source_removal(api.get_file(target), meta, evidence, deadline)
        # Remove only the verified tree, bottom-up; never recursively remove
        # an unexpectedly nonempty directory.
        for rel, is_dir in sorted(tree.items(), key=lambda pair: (-pair[0].count("/"), pair[0])):
            parent, name = (stage + "/" + rel).rsplit("/", 1)
            if is_dir and list_entries(api, stage + "/" + rel):
                raise TransferError("source_cleanup", "source_directory_not_empty", "unknown")
            remove_owned(api, parent, name)
        if list_entries(api, stage):
            raise TransferError("source_cleanup", "source_directory_not_empty", "unknown")
        remove_owned(api, batch, str(index))
        for target, meta, evidence in files:
            verify_target_after_source_removal(api.get_file(target), meta, evidence, deadline)
        receipt.update(cleaned_urls=index)
    if list_entries(api, batch):
        raise TransferError("source_cleanup", "batch_directory_not_empty", "unknown")
    remove_owned(api, source, PurePosixPath(batch).name)
    receipt.update(stage="completed", status="succeeded", outcome="downloaded",
                   summary="下载完成，目标文件已校验。")


def main():
    attempt = os.environ.get("ATTEMPT_ID", "")
    if not UUID.fullmatch(attempt):
        return 2
    receipt = CloudReceipt(attempt)
    try:
        values = validate_inputs(task_inputs(os.environ))
        token = read_private_token(TOKEN_FILE)
        run_download(OpenListAPI(token), values, receipt)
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
