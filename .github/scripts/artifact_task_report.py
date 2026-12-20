"""Bounded business report shared by the host Runner and trusted uploader."""
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

STAGES = {"validate", "prepare", "produce", "upload", "complete"}
UNKNOWN_CODES = {"REMOTE_UNKNOWN", "REMOTE_UNVERIFIED", "R2_OUTCOME_UNKNOWN"}
MAX_REPORT_BYTES = 3500
BATCH_FIELDS = {"failed_count", "failures", "failures_truncated"}


def _default():
    return {
        "status": "unknown", "stage": "validate", "outcome": "unknown",
        "summary": "任务尚未完成，交付结果未确认。",
        "reason": "", "resume_condition": "",
        "artifact_count": 0, "uploaded_count": 0, "skipped_count": 0,
        "not_attempted_count": 0, "verified_files": [],
        "verified_files_truncated": False, "failed_file": "", "unknown_file": "",
    }


def _path(value=None):
    value = value or os.getenv("TASK_RESULT_FILE")
    return Path(value) if value else None


def _utf16_units(value):
    # Workflow validates maxLength with JavaScript String.length.
    return len(value.encode("utf-16-le")) // 2


def _clip_utf16(value, limit):
    size = 0
    for index, char in enumerate(value):
        size += 2 if ord(char) > 0xFFFF else 1
        if size > limit:
            return value[:index]
    return value


def _name(value, limit=48, byte_limit=192):
    name = Path(str(value)).name
    name = "".join("_" if ord(char) < 32 or ord(char) == 127 else char
                   for char in name).strip() or "unknown"
    # UTF-16 field length and JSON wire size are separate constraints.
    encoded_size = lambda text: len(json.dumps(text, ensure_ascii=True)) - 2
    if _utf16_units(name) > limit or encoded_size(name) > byte_limit:
        suffix = Path(name).suffix[:12]
        marker = "~" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
        tail = marker + suffix
        head = _clip_utf16(name, limit - _utf16_units(tail))
        while head and encoded_size(head + tail) > byte_limit:
            head = head[:-1]
        name = head + tail
    return name


def _read(path):
    report = _default()
    if path is None:
        return report
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            report.update({key: value[key] for key in report if key in value})
            report.update({key: value[key] for key in BATCH_FIELDS if key in value})
            if report["stage"] == "complete" and report["status"] == "succeeded":
                for key in ("file_key", "size_bytes", "sha256"):
                    if key in value:
                        report[key] = value[key]
    except (OSError, ValueError, TypeError):
        pass
    return report


def _refresh(report):
    verified = report["uploaded_count"] + report["skipped_count"]
    failed = report.get("failed_count", 0)
    if report["unknown_file"] or report["reason"] in UNKNOWN_CODES:
        report["status"] = "unknown"
        report["outcome"] = "partial" if verified and "failed_count" not in report else "unknown"
        report["resume_condition"] = "reconcile_original_attempt_no_replay"
    elif failed or report["failed_file"] or report["reason"]:
        report["status"] = "failed"
        report["outcome"] = "partial" if verified else "failed"
        report["resume_condition"] = (
            "rerun_task_after_review" if report["failed_file"] or verified else ""
        )
    elif report["artifact_count"] and verified == report["artifact_count"]:
        report["status"] = "succeeded"
        report["outcome"] = "uploaded"
        report["resume_condition"] = ""
    else:
        report["status"] = "unknown"
        report["outcome"] = "partial" if verified else "unknown"
        report["resume_condition"] = (
            "rerun_task_after_review" if report["stage"] == "upload" and verified else ""
        )

    if failed and report["status"] == "failed":
        report["summary"] = (
            f"已核验 {verified}/{report['artifact_count']} 个已生成文件；"
            f"{failed} 项失败或缺失，{report['not_attempted_count']} 个文件未尝试。"
        )
    elif report["status"] == "succeeded":
        report["summary"] = (
            f"已核验 {verified} 个文件（新上传 {report['uploaded_count']}，"
            f"已存在 {report['skipped_count']}）。"
        )
    elif report["status"] == "unknown" and report["unknown_file"]:
        report["summary"] = (
            f"已核验 {verified}/{report['artifact_count']} 个文件；"
            f"文件 {report['unknown_file']} 的结果未知，"
            f"{report['not_attempted_count']} 个未尝试。"
            "请先核对目标文件，不要直接重试。"
        )
    elif report["status"] == "unknown" and report["reason"] in UNKNOWN_CODES:
        report["summary"] = "远端交付结果未确认；请先核对目标目录，不要直接重试。"
    elif report["status"] == "unknown" and report["stage"] == "upload":
        report["summary"] = (
            f"已核验 {verified}/{report['artifact_count']} 个文件；"
            f"{report['not_attempted_count']} 个待处理。"
        )
    elif report["status"] == "unknown" and report["stage"] == "prepare":
        report["summary"] = "输入已校验；尚未开始文件生成或上传。"
    elif (report["status"] == "unknown" and report["stage"] == "produce"
          and report["artifact_count"]):
        report["summary"] = (
            f"已生成 {report['artifact_count']} 个文件；尚未开始远端上传。"
        )
    elif report["status"] == "unknown" and report["stage"] == "produce":
        report["summary"] = "文件生成进行中；尚未开始远端上传。"
    elif report["outcome"] == "partial" and report["failed_file"]:
        report["summary"] = (
            f"已核验 {verified}/{report['artifact_count']} 个文件；"
            f"文件 {report['failed_file']} 上传失败，"
            f"{report['not_attempted_count']} 个未尝试。"
        )
    elif report["outcome"] == "partial" and report["reason"] == "UPLOAD_INTERRUPTED":
        report["summary"] = (
            f"上传中断；已核验 {verified}/{report['artifact_count']} 个文件，"
            f"{report['not_attempted_count']} 个未尝试。"
        )
    elif report["outcome"] == "partial":
        report["summary"] = (
            f"上传未完成；已核验 {verified}/{report['artifact_count']} 个文件，"
            f"{report['not_attempted_count']} 个未尝试。"
        )
    elif report["stage"] == "validate":
        report["summary"] = "输入校验失败；未执行文件生成或上传。"
    elif report["stage"] == "produce":
        report["summary"] = "文件生成失败；未确认有文件交付。"
    elif report["stage"] == "prepare" and report["artifact_count"]:
        report["summary"] = (
            f"已生成 {report['artifact_count']} 个文件，但上传准备失败；尚未开始远端上传。"
        )
    elif report["stage"] == "prepare":
        report["summary"] = "文件准备失败；尚未开始远端上传。"
    elif report["stage"] == "upload" and report["failed_file"]:
        report["summary"] = (
            f"文件 {report['failed_file']} 上传失败；已核验 "
            f"{verified}/{report['artifact_count']} 个文件，"
            f"{report['not_attempted_count']} 个未尝试。"
        )
    else:
        report["summary"] = (
            f"文件上传失败；已核验 {verified}/{report['artifact_count']} 个文件，"
            f"{report['not_attempted_count']} 个未尝试。"
        )


def _write(path, report):
    if path is None:
        return
    report["verified_files"] = [_name(value) for value in report["verified_files"][:4]]
    report["verified_files_truncated"] = bool(
        report["verified_files_truncated"] or
        report["uploaded_count"] + report["skipped_count"] > len(report["verified_files"])
    )
    report["failed_file"] = _name(report["failed_file"]) if report["failed_file"] else ""
    report["unknown_file"] = _name(report["unknown_file"]) if report["unknown_file"] else ""
    report["summary"] = _clip_utf16(str(report["summary"]), 120)
    raw = json.dumps(report, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("artifact report exceeds the signed result budget")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".artifact-report-", dir=path.parent)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def initialize(path=None):
    _write(_path(path), _default())


def set_stage(path, stage):
    if stage not in STAGES:
        raise ValueError("invalid report stage")
    target = _path(path)
    report = _read(target)
    report["stage"] = stage
    _refresh(report)
    _write(target, report)


def produced(path, names, *, failures=None):
    report = _default()
    report["stage"] = "produce"
    report["artifact_count"] = len(names)
    report["not_attempted_count"] = len(names)
    if failures is not None:
        report.update(failed_count=len(failures), failures=failures[:4],
                      failures_truncated=len(failures) > 4)
        if failures:
            report["reason"] = "MEDIA_PRODUCTS_INCOMPLETE"
    _refresh(report)
    _write(_path(path), report)


def begin_upload(path, name, remaining):
    target = _path(path)
    report = _read(target)
    report["stage"] = "upload"
    report["unknown_file"] = _name(name)
    report["not_attempted_count"] = remaining
    _refresh(report)
    _write(target, report)


def record_upload(path, name, status, remaining, *, file_reference=None):
    target = _path(path)
    report = _read(target)
    report["unknown_file"] = ""
    report["not_attempted_count"] = remaining
    if status == "verified":
        report["uploaded_count"] += 1
        entry = "Uploaded:" + _name(name, 39, 183)
    elif status == "skipped":
        report["skipped_count"] += 1
        entry = "Skipped:" + _name(name, 40, 184)
    else:
        raise ValueError("invalid artifact upload status")
    if len(report["verified_files"]) < 4:
        report["verified_files"].append(entry)
    else:
        report["verified_files_truncated"] = True
    if file_reference is not None:
        if (report["artifact_count"] != 1 or status != "verified" or remaining != 0
                or report["uploaded_count"] != 1 or report["skipped_count"]
                or report["failed_file"] or report["reason"]
                or set(file_reference) != {"file_key", "size_bytes", "sha256"}):
            raise ValueError("invalid file handoff receipt")
        report.update(file_reference)
        report["stage"] = "complete"
    _refresh(report)
    if file_reference is not None and report["status"] != "succeeded":
        raise ValueError("file handoff not verified")
    _write(target, report)


def record_batch_failure(path, name, reason, remaining, diagnostic):
    target = _path(path)
    report = _read(target)
    report["stage"] = "upload"
    report["unknown_file"] = ""
    report["failed_file"] = _name(name)
    report["not_attempted_count"] = remaining
    report["reason"] = reason
    report["failed_count"] = report.get("failed_count", 0) + 1
    entries = report.setdefault("failures", [])
    if len(entries) < 4:
        entries.append(diagnostic)
    else:
        report["failures_truncated"] = True
    _refresh(report)
    _write(target, report)


def has_current_file(path=None):
    return bool(_read(_path(path))["unknown_file"])


def fail(path, stage, reason, unknown=False):
    target = _path(path)
    report = _read(target)
    verified = report["uploaded_count"] + report["skipped_count"]
    if (not unknown and report["artifact_count"] and
            verified == report["artifact_count"] and not report.get("failed_count")
            and not report["failed_file"]
            and not report["unknown_file"]):
        complete(target)
        return
    report["stage"] = stage if stage in STAGES else "prepare"
    reason = str(reason or "")
    report["reason"] = (
        reason if re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", reason) else "TASK_FAILED"
    )
    if report["unknown_file"] and not unknown:
        report["failed_file"] = report["unknown_file"]
        report["unknown_file"] = ""
    _refresh(report)
    _write(target, report)


def complete(path=None):
    target = _path(path)
    if target is None:
        return
    report = _read(target)
    verified = report["uploaded_count"] + report["skipped_count"]
    if (not report["artifact_count"] or verified != report["artifact_count"]
            or report.get("failed_count") or report["failed_file"] or report["unknown_file"]):
        raise ValueError("artifact delivery is not fully verified")
    report["stage"] = "complete"
    report["reason"] = ""
    report["resume_condition"] = ""
    _refresh(report)
    if report["status"] != "succeeded":
        raise ValueError("artifact delivery is not fully verified")
    _write(target, report)


def interrupted(path, phase):
    target = _path(path)
    report = _read(target)
    if report["stage"] == "complete" or report["reason"]:
        _refresh(report)
        _write(target, report)
        return
    verified = report["uploaded_count"] + report["skipped_count"]
    if (report["artifact_count"] and verified == report["artifact_count"]
            and not report["failed_file"] and not report["unknown_file"]):
        complete(target)
    elif phase in {"upload", "complete"}:
        fail(target, "upload", "UPLOAD_INTERRUPTED", unknown=bool(report["unknown_file"]))
    elif phase == "produce":
        fail(target, "produce", "PRODUCE_INTERRUPTED")
    else:
        fail(target, "prepare", "RUNNER_INTERRUPTED")


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "stage":
        set_stage(sys.argv[2], sys.argv[3])
        return 0
    if len(sys.argv) == 4 and sys.argv[1] == "interrupted":
        interrupted(sys.argv[2], sys.argv[3])
        return 0
    if len(sys.argv) == 5 and sys.argv[1] == "fail":
        fail(sys.argv[2], sys.argv[3], sys.argv[4])
        return 0
    print("ARTIFACT_REPORT_FAILED:USAGE", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
