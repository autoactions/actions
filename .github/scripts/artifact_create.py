"""Create-only transfer for Koofr; rclone remains responsible for listing/readback.
The local backend is used by isolated tests. No credentials are printed or passed
as subprocess arguments, and no authenticated request follows redirects.
"""
import base64
from configparser import ConfigParser
import http.client
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.parse import quote, urlencode
import uuid


def _koofr_create(settings, source, directory, filename):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    # rclone fs/config/obscure/obscure.go: reversible configuration obfuscation.
    key = bytes.fromhex("9c935b48730a554d6bfd7c63c886a92bd390198eb8128afbf4de162b8b95f638")
    encoded = settings["password"]
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    if len(raw) <= 16:
        raise ValueError()
    decrypt = Cipher(algorithms.AES(key), modes.CTR(raw[:16])).decryptor()
    password = decrypt.update(raw[16:]) + decrypt.finalize()
    auth = base64.b64encode(settings["user"].encode() + b":" + password).decode("ascii")
    if settings.get("provider", "koofr") != "koofr" or settings.get("endpoint", "").rstrip("/") not in ("", "https://app.koofr.net"):
        raise ValueError()

    def connection():
        return http.client.HTTPSConnection("app.koofr.net", timeout=60)

    headers = {"Authorization": "Basic " + auth, "Accept": "application/json"}
    conn = connection()
    try:
        conn.request("GET", "/api/v2/mounts", headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError()
        data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError()
        mounts = json.loads(data)["mounts"]
    finally:
        conn.close()
    mount_id = settings.get("mountid")
    matches = [m["id"] for m in mounts if (m["id"] == mount_id if mount_id else m.get("isPrimary"))]
    if len(matches) != 1:
        raise ValueError()
    query = urlencode({"path": "/" + directory, "filename": filename,
                       "info": "true", "autorename": "false"})
    path = "/content/api/v2/mounts/" + quote(matches[0], safe="") + "/files/put?" + query
    boundary = uuid.uuid4().hex
    prefix = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"dummy\"\r\n"
              "Content-Type: application/octet-stream\r\n\r\n").encode("ascii")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
    conn = connection()
    try:
        with Path(source).open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            def body():
                yield prefix
                yield from iter(lambda: stream.read(1024 * 1024), b"")
                yield suffix
            conn.request("POST", path, body=body(), headers={
                **headers, "Content-Type": "multipart/form-data; boundary=" + boundary,
                "Content-Length": str(len(prefix) + size + len(suffix))})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError()
    finally:
        conn.close()


def create(config, remote, source, directory, filename):
    settings = ConfigParser(interpolation=None)
    if not settings.read(config):
        raise ValueError()
    section = settings[remote]
    if section.get("type") == "koofr":
        _koofr_create(section, source, directory, filename)
    elif section.get("type") == "local":
        # Stage beside target, then atomic no-replace publication.
        target = Path(directory) / filename
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".create-") as stream:
            with Path(source).open("rb") as input_stream:
                shutil.copyfileobj(input_stream, stream)
            stream.flush()
            os.link(stream.name, target)
    else:
        raise ValueError()


if __name__ == "__main__":
    try:
        create(*sys.argv[1:])
    except Exception:
        # Parent reconciles actual remote state even when the response is lost.
        raise SystemExit(1) from None
