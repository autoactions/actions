"""Small create-only asset sink for the Feishu Markdown exporter."""
import hashlib
from io import BytesIO
import xml.etree.ElementTree as ET
import os
from pathlib import Path


def sniff_image_mime(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.lstrip().startswith(b"<svg") or b"<svg " in data[:512]:
        return "image/svg+xml"
    return None


class AssetSink:
    def __init__(self, root):
        self.root = Path(root)

    def save_image(self, data, mime_type, *, token=""):
        mime = sniff_image_mime(data)
        if mime is None or (mime_type and mime_type not in (mime, "application/octet-stream")):
            raise ValueError("ASSET_UNVERIFIED")
        try:
            if mime == "image/svg+xml":
                if ET.fromstring(data).tag not in {"svg", "{http://www.w3.org/2000/svg}svg"}:
                    raise ValueError()
            else:
                from PIL import Image, ImageSequence
                with Image.open(BytesIO(data)) as image:
                    if Image.MIME.get(image.format) != mime:
                        raise ValueError()
                    image.verify()
                with Image.open(BytesIO(data)) as image:
                    for frame in ImageSequence.Iterator(image):
                        frame.load()
        except Exception:
            raise ValueError("ASSET_UNVERIFIED") from None
        extension = {"image/png": ".png", "image/jpeg": ".jpg",
                     "image/gif": ".gif", "image/webp": ".webp",
                     "image/svg+xml": ".svg"}[mime]
        key = str(token).encode("utf-8") if token else data
        name = hashlib.sha256(key).hexdigest() + extension
        directory = self.root / "images"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = directory / name
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            info = target.lstat()
            if not target.is_file() or target.is_symlink() or info.st_nlink != 1:
                raise ValueError("ASSET_CONFLICT") from None
            if target.read_bytes() != data:
                raise ValueError("ASSET_CONFLICT") from None
            return "images/" + name
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        return "images/" + name
