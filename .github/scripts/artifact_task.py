"""Shared public-source Task adapter; source and uploader run separately."""
import json
import os
import re
from pathlib import Path
import shutil
import stat
import sys

from artifact_upload import RcloneArtifactStore, UploadError, fingerprint
from artifact_inputs import InvalidArtifactInput, _destination, _source, _unique_pairs
from artifact_destination import DestinationUnverified, approved_remote_path, plan_targets
from feishu_export.exporter import FeishuExportError, _feishu_url, export_document
from media_download import MediaError, download_media
from web_screenshot import ScreenshotError, capture_screenshot

TASKS = {"media-download", "feishu-export", "web-screenshot"}


class TaskError(ValueError):
    """Safe task adapter failure code."""


def flag(value):
    if value is True or value == "true":
        return True
    if value is False or value == "false":
        return False
    raise TaskError("INPUT_INVALID")


def validate(kind, inputs):
    if kind not in TASKS or not isinstance(inputs, dict):
        raise TaskError("INPUT_INVALID")
    source = _source(inputs.get("source_url"))
    if not source.startswith("https://"):
        raise TaskError("SOURCE_INVALID")
    dest = _destination(inputs.get("destination_dir"))
    result = {"source_url": source, "destination_dir": dest}
    if kind == "feishu-export":
        _feishu_url(source)
    if kind == "media-download":
        media_kind = inputs.get("media_kind")
        if media_kind not in ("video", "audio"):
            raise TaskError("INPUT_INVALID")
        result["media_kind"] = media_kind
        result["subtitles"] = flag(inputs.get("subtitles", "false"))
    if kind == "web-screenshot":
        result["full_page"] = flag(inputs.get("full_page", "true"))
    return result


def read_event(kind):
    with open(os.environ["GITHUB_EVENT_PATH"], "rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise TaskError("INPUT_INVALID")
    return validate(kind, json.loads(raw, object_pairs_hook=_unique_pairs)["inputs"])


def produce(kind, request, root):
    source = request["source_url"]
    if kind == "media-download":
        download_media(source, request["media_kind"], root, request["subtitles"])
    elif kind == "web-screenshot":
        capture_screenshot(source, root / "screenshot.png", request["full_page"])
    elif kind == "feishu-export":
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(accept_downloads=False)
                try:
                    export_document(context.new_page(), source, root / "document",
                                    zip_path=root / "archive.zip")
                finally:
                    context.close()
            finally:
                browser.close()


def artifact_names(kind, root):
    # Source process has exited. Never follow producer-controlled links.
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise TaskError("ARTIFACT_UNVERIFIED")
    if kind == "media-download":
        names = []
        for path in root.iterdir():
            if path.name == "media-receipt.json":
                continue
            if path.name.startswith(".") or path.name.endswith((".part", ".ytdl")):
                raise TaskError("ARTIFACT_UNVERIFIED")
            fingerprint(path)
            names.append(path.name)
    else:
        names = ["archive.zip" if kind == "feishu-export" else "screenshot.png"]
        fingerprint(root / names[0])
    if not names:
        raise TaskError("ARTIFACT_UNVERIFIED")
    return sorted(names)


def upload(kind, request, root, remote_path, config):
    remote, base = approved_remote_path(remote_path)
    names = artifact_names(kind, root)
    targets = plan_targets({"downloads": [{"destination_dir": request["destination_dir"]}]},
                           [names], base)
    store = RcloneArtifactStore(shutil.which("rclone"), config, remote)
    for target in targets:
        status = store.upload(root / target["source_file"],
                              remote + ":" + target["remote_target"])
        print("ARTIFACT_" + status.upper())
    return len(targets)


def main():
    try:
        phase, kind = sys.argv[1:3]
        if phase == "validate":
            read_event(kind)
        elif phase == "prepare":
            request = read_event(kind)
            approved_remote_path(os.environ["DOWNLOAD_REMOTE_PATH"])
            with open(sys.argv[3], "x", encoding="utf-8") as out:
                json.dump(request, out)
        elif phase in {"produce", "upload"}:
            with open(sys.argv[3], encoding="utf-8") as stream:
                request = validate(kind, json.load(stream))
            root = Path(sys.argv[4])
            if phase == "produce":
                produce(kind, request, root)
            else:
                upload(kind, request, root, os.environ["DOWNLOAD_REMOTE_PATH"],
                       os.environ["DOWNLOAD_RCLONE_CONFIG"])
        else:
            raise TaskError("INPUT_INVALID")
        print("ARTIFACT_TASK_" + phase.upper() + "_OK")
        return 0
    except (MediaError, ScreenshotError, FeishuExportError, UploadError, InvalidArtifactInput,
            DestinationUnverified, TaskError) as error:
        code = str(error)
        print("ARTIFACT_TASK_FAILED:" + (code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", code)
                                         else "TASK_FAILED"), file=sys.stderr)
        return 2
    except Exception:
        print("ARTIFACT_TASK_FAILED:TASK_FAILED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
