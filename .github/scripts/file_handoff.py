"""R2 single-file handoff. Only trusted post-Claim code reads credentials."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from artifact_inputs import _destination, _unique_pairs
from artifact_destination import approved_remote_path, plan_targets
from artifact_upload import fingerprint, RcloneArtifactStore, UploadError
import artifact_task_report as report
import github_action
import session_rclone

BUCKET = "mcp-workers-workflow-files"
MAX_BYTES = 512 * 1024 * 1024
ATTEMPT = r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
KEY = re.compile(r"files/" + ATTEMPT + r"/([A-Za-z0-9][A-Za-z0-9._-]{0,127})")
NAMES = {"web-screenshot": "screenshot.png", "feishu-export": "archive.zip"}


class HandoffError(ValueError):
    pass


def reference(key, size, digest):
    match = KEY.fullmatch(key) if isinstance(key, str) else None
    if (not match or type(size) is not int or not 0 < size <= MAX_BYTES
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise HandoffError("FILE_REFERENCE_INVALID")
    _destination(match[1])
    return {"file_key": key, "size_bytes": size, "sha256": digest}


class R2:
    def __init__(self, values, access, run=subprocess.run, endpoint=None):
        url = values.get("R2_ENDPOINT", "")
        if endpoint is None and not re.fullmatch(r"https://[a-f0-9]{32}\.r2\.cloudflarestorage\.com", url):
            raise HandoffError("R2_CONFIGURATION_INVALID")
        self.endpoint = endpoint or url
        prefix = "R2_" + access + "_"
        key = values.get(prefix + "ACCESS_KEY_ID", "")
        secret = values.get(prefix + "SECRET_ACCESS_KEY", "")
        if not key or not secret or not isinstance(key, str) or not isinstance(secret, str):
            raise HandoffError("R2_CONFIGURATION_INVALID")
        self.env = {"PATH": os.defpath, "AWS_ACCESS_KEY_ID": key,
                    "AWS_SECRET_ACCESS_KEY": secret, "AWS_DEFAULT_REGION": "auto",
                    "AWS_MAX_ATTEMPTS": "1", "AWS_EC2_METADATA_DISABLED": "true",
                    "AWS_CONFIG_FILE": "/dev/null", "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
                    "AWS_PAGER": "", "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required",
                    "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required"}
        self.aws = shutil.which("aws")
        if not self.aws:
            raise HandoffError("R2_CLIENT_UNAVAILABLE")
        self.run = run

    def call(self, operation, key, *args):
        uncertain = "R2_OUTCOME_UNKNOWN" if operation == "put-object" else "R2_READ_UNAVAILABLE"
        try:
            response = self.run([self.aws, "s3api", operation, "--endpoint-url",
                self.endpoint, "--bucket", BUCKET, "--key", key, *args],
                env=self.env, stdin=subprocess.DEVNULL, capture_output=True,
                timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise HandoffError(uncertain) from None
        if response.returncode:
            match = re.search(rb"\(([A-Za-z0-9]+)\) when calling", response.stderr)
            code = match[1].decode() if match else ""
            if code in {"NoSuchKey", "NotFound", "404"}:
                raise HandoffError("FILE_MISSING_OR_EXPIRED")
            if code in {"AccessDenied", "SignatureDoesNotMatch", "InvalidAccessKeyId", "403"}:
                raise HandoffError("FILE_ACCESS_DENIED")
            if code in {"PreconditionFailed", "412"}:
                raise HandoffError("FILE_CONFLICT")
            raise HandoffError(uncertain)
        try:
            value = json.loads(response.stdout)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except ValueError:
            raise HandoffError(uncertain) from None

    def put(self, path, attempt):
        path = Path(path)
        if not re.fullmatch(ATTEMPT, attempt):
            raise HandoffError("FILE_REFERENCE_INVALID")
        if not 0 < path.lstat().st_size <= MAX_BYTES:
            raise HandoffError("FILE_SIZE_INVALID")
        actual = fingerprint(path, "sha256")
        ref = reference("files/" + attempt + "/" + path.name, actual["size"], actual["sha256"])
        self.call("put-object", ref["file_key"], "--body", str(path), "--if-none-match", "*")
        return ref

    def get(self, ref, directory):
        ref = reference(ref["file_key"], ref["size_bytes"], ref["sha256"])
        key = ref["file_key"]
        path = Path(directory) / key.rsplit("/", 1)[1]
        head = self.call("head-object", key)
        if head.get("ContentLength") != ref["size_bytes"] or not isinstance(head.get("ETag"), str):
            raise HandoffError("FILE_CONTENT_MISMATCH")
        self.call("get-object", key, "--if-match", head["ETag"], str(path))
        actual = fingerprint(path, "sha256")
        if actual != {"size": ref["size_bytes"], "sha256": ref["sha256"]}:
            raise HandoffError("FILE_CONTENT_MISMATCH")
        return path


def consumer_request():
    with open(os.environ["GITHUB_EVENT_PATH"], "rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise HandoffError("INPUT_INVALID")
    inputs = json.loads(raw, object_pairs_hook=_unique_pairs)["inputs"]
    size = inputs["size_bytes"]
    if isinstance(size, str) and re.fullmatch(r"[1-9][0-9]{0,9}", size):
        size = int(size)
    return reference(inputs["file_key"], size, inputs["sha256"]), _destination(inputs["destination_dir"])


def produce(kind, root, client, attempt):
    name = NAMES[kind]
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise HandoffError("ARTIFACT_UNVERIFIED")
    report.begin_upload(None, name, 0)
    ref = client.put(root / name, attempt)
    try:
        report.record_upload(None, name, "verified", 0, file_reference=ref)
    except (OSError, ValueError):
        # The PUT may already have completed; missing durable reference is
        # not a definite failure and must not cause a new producer attempt.
        raise HandoffError("R2_OUTCOME_UNKNOWN") from None
    return ref


def archive(ref, destination, client, store, remote_path, directory):
    remote, base = approved_remote_path(remote_path)
    name = ref["file_key"].rsplit("/", 1)[1]
    targets = plan_targets({"downloads": [{"destination_dir": destination}]}, [[name]], base)
    path = client.get(ref, directory)
    report.produced(None, [name])
    report.begin_upload(None, name, 0)
    status = store.upload(path, remote + ":" + targets[0]["remote_target"])
    report.record_upload(None, name, status, 0)
    report.complete()


def main():
    mode = sys.argv[1]
    try:
        if mode == "produce":
            produce(sys.argv[2], sys.argv[3], R2(github_action.task_configuration_values(), "UPLOAD"),
                    os.environ["ATTEMPT_ID"].lower())
        elif mode == "validate":
            report.initialize()
            consumer_request()
            report.set_stage(None, "prepare")
        elif mode == "archive":
            ref, dest = consumer_request()
            report.set_stage(None, "prepare")
            client = R2(github_action.task_configuration_values(), "READ")
            remote_path = os.environ["DOWNLOAD_REMOTE_PATH"]
            remote, _ = approved_remote_path(remote_path)
            with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as tmp:
                config = Path(tmp) / "rclone.conf"
                fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(os.environ.pop("RCLONE_CONFIG_CONTENT"))
                store = RcloneArtifactStore(str(session_rclone.paths()[0]), config, remote)
                download = Path(tmp) / "download"
                download.mkdir(mode=0o700)
                archive(ref, dest, client, store, remote_path, download)
        else:
            raise HandoffError("INPUT_INVALID")
        print("FILE_HANDOFF_OK")
        return 0
    except Exception as error:
        code = str(error) if isinstance(error, (HandoffError, UploadError)) else "FILE_TASK_FAILED"
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", code):
            code = "FILE_TASK_FAILED"
        unknown = code in {"R2_OUTCOME_UNKNOWN", "REMOTE_UNKNOWN", "REMOTE_UNVERIFIED"}
        report.fail(None, "upload" if mode == "produce" or report.has_current_file() else "prepare",
                    code, unknown=unknown)
        print("FILE_HANDOFF_FAILED:" + code, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
