"""R2 single-file handoff. Only trusted post-Claim code reads credentials."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from artifact_inputs import _destination
from artifact_upload import fingerprint

BUCKET = "mcp-workers-workflow-files"
MAX_BYTES = 512 * 1024 * 1024
ATTEMPT = r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
KEY = re.compile(r"files/" + ATTEMPT + r"/([A-Za-z0-9][A-Za-z0-9._-]{0,127})")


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
