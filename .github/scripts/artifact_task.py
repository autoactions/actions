"""Boundary between the isolated media producer and trusted cloud uploader."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time
from urllib.parse import unquote_plus, urlsplit

from artifact_destination import DestinationUnverified, approved_remote_path, plan_targets
from artifact_inputs import InvalidArtifactInput, _destination, _safe_text, _unique_pairs
from artifact_upload import RcloneArtifactStore, UploadError
from media_download import MediaError, download_media
import artifact_task_report as report

MEDIA = ("video", "audio", "subtitles")
MANIFEST = ".media-batch.json"
MANIFEST_BYTES = 16 * 1024 * 1024
CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}")
CREDENTIAL = re.compile(
    r"(?:.*[_-])?(?:auth(?:orization)?|api[_-]?key|cookie|credential|jwt|"
    r"key[_-]?pair[_-]?id|password|passwd|policy|secret|sig(?:nature)?|token)"
    r"|x-(?:amz|goog)-[^&=]+",
    re.I,
)
# The runner retains the hard 300-minute limit including cleanup and receipt.
MAX_TASK_SECONDS = 5 * 60 * 60
UPLOAD_RESERVE_SECONDS = 10 * 60


class TaskError(ValueError):
    """Safe task adapter failure code."""


def safe_code(error):
    code = str(error)
    return code if CODE.fullmatch(code) else "TASK_FAILED"


def _reject_credentials(source):
    # Recognizable forms only, not a promise to detect arbitrary secrets.
    try:
        url = urlsplit(source)
    except ValueError:
        return  # Producer separately classifies invalid sources.
    keys = [pair.partition("=")[0] for pair in url.query.replace(";", "&").split("&")]
    if "@" in url.netloc or any(
            re.search(r"%(?!20)[0-7][0-9a-f]", key, re.I) or CREDENTIAL.fullmatch(unquote_plus(key))
            for key in keys):
        raise TaskError("SOURCE_CREDENTIALS_NOT_SUPPORTED")


def validate(inputs):
    if not isinstance(inputs, dict) or not {"urls", "path"} <= set(inputs) <= {"urls", "media", "path"}:
        raise TaskError("INPUT_INVALID")
    urls = inputs["urls"]
    if not isinstance(urls, list) or not urls:
        raise TaskError("INPUT_INVALID")
    for source in urls:
        _safe_text(source, 2048, "INPUT_INVALID")
        _reject_credentials(source)
    media = inputs.get("media", ["video"])
    if not isinstance(media, list) or not media or any(kind not in MEDIA for kind in media):
        raise TaskError("INPUT_INVALID")
    return {"urls": urls, "media": [kind for kind in MEDIA if kind in media],
            "path": _destination(inputs["path"])}


def _load(path, maximum, code):
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise TaskError(code)
        return json.loads(raw, object_pairs_hook=_unique_pairs)
    except (OSError, ValueError):
        raise TaskError(code) from None


def read_event():
    event = _load(os.environ["GITHUB_EVENT_PATH"], 1024 * 1024, "INPUT_INVALID")
    try:
        inputs = event["inputs"]
        if not isinstance(inputs, dict):
            raise ValueError()
        authority = {"attempt_id", "dispatch_id", "capability_id"}
        decoded = {key: value for key, value in inputs.items() if key not in authority}
        for key in ("urls", "media"):
            if key in decoded:
                decoded[key] = json.loads(decoded[key])
    except (KeyError, TypeError, ValueError):
        raise TaskError("INPUT_INVALID") from None
    return validate(decoded)


def _deadline(reserve=0):
    # Convert the runner's absolute end into a monotonic local deadline once.
    configured = os.getenv("MEDIA_TASK_END")
    duration = MAX_TASK_SECONDS if configured is None else int(configured) - time.time()
    return time.monotonic() + min(duration, MAX_TASK_SECONDS) - reserve


def produce(request, root):
    sources = []
    deadline = _deadline(UPLOAD_RESERVE_SECONDS)
    blocked = None
    for index, url in enumerate(request["urls"], 1):
        directory = root / str(index)
        directory.mkdir()
        remaining = deadline - time.monotonic()
        try:
            if blocked or remaining <= 0:
                reason = ("SOURCE_NOT_ATTEMPTED_RUNTIME_UNAVAILABLE"
                          if blocked else "SOURCE_NOT_ATTEMPTED_BUDGET")
                raise MediaError(reason)
            result = download_media(url, request["media"], directory, timeout=remaining)
        except MediaError as error:
            code = safe_code(error)
            if code == "MEDIA_RUNTIME_UNAVAILABLE":
                blocked = code
            result = {"artifacts": [], "failures": [
                {"kind": kind, "code": code} for kind in request["media"]
            ]}
        sources.append(result)
    with (root / MANIFEST).open("x", encoding="utf-8") as out:
        json.dump(sources, out, ensure_ascii=True, separators=(",", ":"))


def read_manifest(request, root):
    """Only manifest members are eligible; never follow producer-controlled links."""
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise TaskError("ARTIFACT_UNVERIFIED")
    manifest = root / MANIFEST
    info = manifest.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise TaskError("ARTIFACT_UNVERIFIED")
    sources = _load(manifest, MANIFEST_BYTES, "ARTIFACT_UNVERIFIED")
    if not isinstance(sources, list) or len(sources) != len(request["urls"]):
        raise TaskError("ARTIFACT_UNVERIFIED")
    artifacts, failures = [], []
    for index, source in enumerate(sources, 1):
        folder = root / str(index)
        if (not stat.S_ISDIR(folder.lstat().st_mode) or not isinstance(source, dict)
                or set(source) != {"artifacts", "failures"}
                or not all(isinstance(v, list) for v in source.values())):
            raise TaskError("ARTIFACT_UNVERIFIED")
        seen_kinds, seen_paths = set(), set()
        for item in source["artifacts"]:
            if (not isinstance(item, dict) or set(item) != {"path", "kind", "size", "sha256"}
                    or item["kind"] not in request["media"] or type(item["size"]) is not int
                    or item["size"] <= 0 or not isinstance(item["sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
                raise TaskError("ARTIFACT_UNVERIFIED")
            name = item["path"]
            if (not isinstance(name, str) or name == "" or name.startswith(".")
                    or "/" in name or name in seen_paths or name.endswith((".part", ".ytdl"))):
                raise TaskError("ARTIFACT_UNVERIFIED")
            _destination(name)
            local = folder / name
            info = local.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != item["size"]:
                raise TaskError("ARTIFACT_UNVERIFIED")
            artifacts.append((index, item, local))
            seen_kinds.add(item["kind"])
            seen_paths.add(name)
        for item in source["failures"]:
            if (not isinstance(item, dict) or set(item) != {"kind", "code"}
                    or item["kind"] not in request["media"] or not isinstance(item["code"], str)
                    or not CODE.fullmatch(item["code"])):
                raise TaskError("ARTIFACT_UNVERIFIED")
            failures.append((index, item))
            seen_kinds.add(item["kind"])
        if seen_kinds != set(request["media"]):
            raise TaskError("ARTIFACT_UNVERIFIED")
    return sorted(artifacts, key=lambda a: (MEDIA.index(a[1]["kind"]), a[0], a[1]["path"])), failures


def _diagnostic(index, kind, stage, code):
    return f"source:{index}:{kind}:{stage}:{code}"


def record_produced(request, root):
    entries, failures = read_manifest(request, root)
    report.produced(None, entries, failures=[
        _diagnostic(index, item["kind"], "produce", item["code"])
        for index, item in failures
    ])


def upload(request, root, remote_path, config):
    remote, base = approved_remote_path(remote_path)
    entries, failures = read_manifest(request, root)
    for index, item in failures:
        print("MEDIA_" + _diagnostic(index, item["kind"], "produce", item["code"]))
    if not entries:
        return False
    targets = []
    names = {}
    for index, item, local in entries:
        target = plan_targets({"downloads": [{"destination_dir": request["path"]}]},
                              [[item["path"]]], base)[0]["remote_target"]
        identity = (target, item["sha256"])
        prior = names.setdefault(target.casefold(), identity)
        clash = prior != identity
        targets.append((index, item, local, target, clash))
    report.set_stage(None, "upload")
    deadline = _deadline()
    if time.monotonic() >= deadline:
        report.fail(None, "upload", "TRANSFER_BUDGET_EXHAUSTED")
        return False
    store = RcloneArtifactStore(shutil.which("rclone"), config, remote, deadline=deadline)
    all_verified = not failures
    for ordinal, (index, item, local, target, clash) in enumerate(targets, 1):
        name = local.name
        remaining = len(targets) - ordinal
        detail = f"source:{index}:{item['kind']}:file:{ordinal}"
        # Correlate without printing source URLs, raw failure text or long titles.
        name_marker = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
        print(f"MEDIA_ARTIFACT:{detail}:filename_marker:{name_marker}:sha256:{item['sha256']}",
              flush=True)
        if clash:
            code = "DESTINATION_CONFLICT"
            diagnostic = _diagnostic(index, item["kind"], "upload", code)
            print("MEDIA_" + diagnostic, flush=True)
            report.record_batch_failure(None, name, code, remaining, diagnostic)
            all_verified = False
            continue
        if time.monotonic() >= deadline:
            report.fail(None, "upload", "TRANSFER_BUDGET_EXHAUSTED")
            return False
        try:
            status = store.upload(
                local, remote + ":" + target, expected_sha256=item["sha256"],
                before_create=lambda: report.begin_upload(None, name, remaining),
            )
        except UploadError as error:
            code = safe_code(error)
            diagnostic = _diagnostic(index, item["kind"], "upload", code)
            print("MEDIA_" + diagnostic, flush=True)
            if code in report.UNKNOWN_CODES:
                report.fail(None, "upload", code, unknown=True)
                return False
            if code == "TRANSFER_BUDGET_EXHAUSTED":
                report.fail(None, "upload", code)
                return False
            report.record_batch_failure(None, name, code, remaining, diagnostic)
            if code == "REMOTE_PRECHECK_FAILED":
                return False
            all_verified = False
            continue
        report.record_upload(None, name, status, remaining)
        print("ARTIFACT_" + status.upper(), flush=True)
    if all_verified:
        report.complete()
    return all_verified


def main():
    phase = "validate"
    try:
        phase, *args = sys.argv[1:]
        if phase == "validate" and not args:
            report.initialize()
            read_event()
            report.set_stage(None, "prepare")
        elif phase == "prepare" and len(args) == 1:
            report.set_stage(None, "prepare")
            request = read_event()
            approved_remote_path(os.getenv("DOWNLOAD_REMOTE_PATH", ""))
            if not os.getenv("RCLONE_CONFIG_CONTENT"):
                raise TaskError("REMOTE_UNAVAILABLE")
            with open(args[0], "x", encoding="utf-8") as out:
                json.dump(request, out)
        elif phase in {"produce", "produced", "upload"} and len(args) == 2:
            request = validate(_load(args[0], 1024 * 1024, "INPUT_INVALID"))
            root = Path(args[1])
            if phase == "produce":
                produce(request, root)
            elif phase == "produced":
                record_produced(request, root)
            else:
                if not upload(request, root, os.environ["DOWNLOAD_REMOTE_PATH"],
                              os.environ["DOWNLOAD_RCLONE_CONFIG"]):
                    return 2
        else:
            raise TaskError("INPUT_INVALID")
        print("ARTIFACT_TASK_" + phase.upper() + "_OK")
        return 0
    except (MediaError, UploadError, InvalidArtifactInput, DestinationUnverified, TaskError) as error:
        code = safe_code(error)
    except Exception:
        code = "TASK_FAILED"
    unknown = phase == "upload" and report.has_current_file()
    report.fail(None, "produce" if phase == "produced" else phase, code, unknown=unknown)
    print("ARTIFACT_TASK_FAILED:" + code, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
