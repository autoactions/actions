#!/usr/bin/env python3
"""Build the compact Markdown + referenced-image archive used by imports.

This module packages an already-exported Markdown document. It deliberately
does not own Feishu authentication or document discovery; those stay with the
existing private Skill/browser session that supplies the local export.
"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import unicodedata
from urllib.parse import unquote, urlsplit
import zipfile

IMAGE = re.compile(r"!\[(?:\\.|[^\\\]])*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+[^)]*)?\s*\)")
MAX_META_BYTES = 8192


class PackageError(ValueError):
    """Safe constant error codes; never include document or source contents."""


def _source_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise PackageError("SOURCE_INVALID")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
                parsed.password or parsed.fragment or any(ord(c) < 32 for c in value)):
            raise PackageError("SOURCE_INVALID")
    except (ValueError, UnicodeError):
        raise PackageError("SOURCE_INVALID") from None
    return value


def _title(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 512 or
            any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value) or
            unicodedata.normalize("NFC", value) != value):
        raise PackageError("TITLE_INVALID")
    return value


def _image_name(markdown_directory, raw):
    try:
        decoded = unquote(raw, errors="strict")
        parsed = urlsplit(decoded)
    except (ValueError, UnicodeError):
        raise PackageError("IMAGE_REFERENCE_INVALID") from None
    if (parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or
            decoded.startswith(("/", "\\")) or "\\" in decoded or
            any(ord(c) < 32 for c in decoded)):
        raise PackageError("IMAGE_REFERENCE_INVALID")
    components = decoded.split("/")
    if not components or any(part in ("", ".", "..") for part in components):
        raise PackageError("IMAGE_REFERENCE_INVALID")
    path = PurePosixPath(decoded)
    candidate = markdown_directory.joinpath(*path.parts)
    root = markdown_directory.resolve(strict=True)
    try:
        cursor = markdown_directory
        for component in path.parts:
            cursor = cursor / component
            if cursor.is_symlink():
                raise PackageError("IMAGE_REFERENCE_INVALID")
        resolved = candidate.resolve(strict=True)
        if os.path.commonpath((str(root), str(resolved))) != str(root):
            raise PackageError("IMAGE_REFERENCE_INVALID")
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PackageError("IMAGE_REFERENCE_INVALID")
    except (OSError, ValueError):
        raise PackageError("IMAGE_REFERENCE_INVALID") from None
    return candidate, path.as_posix()


def create_package(markdown_file, source_url, title, output_zip, *, expected_images=None):
    """Create a stable `archive.zip` containing one Markdown and used images.

    Image paths remain relative to `document.md`; unreferenced files and old
    HTML/PDF/rendered screenshot artifacts are not copied into the package.
    """
    source_url = _source_url(source_url)
    title = _title(title)
    markdown_file = Path(markdown_file)
    output_zip = Path(output_zip)
    try:
        source_stat = markdown_file.lstat()
        if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
            raise PackageError("DOCUMENT_UNVERIFIED")
        text = markdown_file.read_text(encoding="utf-8")
        if not text.strip():
            raise PackageError("DOCUMENT_UNVERIFIED")
    except (OSError, UnicodeError, ValueError):
        raise PackageError("DOCUMENT_UNVERIFIED") from None

    assets = {}
    for match in IMAGE.finditer(text):
        raw = match.group(1) or match.group(2) or ""
        file, name = _image_name(markdown_file.parent, raw)
        folded = name.casefold()
        if folded in {"document.md", "structure/meta.json"}:
            raise PackageError("IMAGE_REFERENCE_INVALID")
        prior = next((asset for asset in assets if asset.casefold() == folded), None)
        if prior is not None and prior != name:
            raise PackageError("IMAGE_REFERENCE_INVALID")
        assets.setdefault(name, file)

    if expected_images is not None and set(assets) != set(expected_images):
        raise PackageError("IMAGE_REFERENCE_INVALID")

    meta = json.dumps({"sourceUrl": source_url, "title": title},
                      ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    if len(meta) > MAX_META_BYTES:
        raise PackageError("METADATA_INVALID")

    output_zip.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".archive-", suffix=".zip",
                                         dir=output_zip.parent, delete=False) as temporary:
            temp_name = temporary.name
        os.chmod(temp_name, 0o600)
        with zipfile.ZipFile(temp_name, "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as archive:
            _write(archive, "document.md", text.encode("utf-8"))
            _write(archive, "structure/meta.json", meta)
            for name, path in sorted(assets.items()):
                _write(archive, name, path.read_bytes())
        # Reopen and verify exactly the files the package promises to contain.
        with zipfile.ZipFile(temp_name, "r") as archive:
            expected = {"document.md", "structure/meta.json", *assets}
            if set(archive.namelist()) != expected or archive.testzip() is not None:
                raise PackageError("PACKAGE_UNVERIFIED")
            if archive.read("document.md") != text.encode("utf-8") or archive.read("structure/meta.json") != meta:
                raise PackageError("PACKAGE_UNVERIFIED")
            for name, path in assets.items():
                if archive.read(name) != path.read_bytes():
                    raise PackageError("PACKAGE_UNVERIFIED")
        try:
            # Hard-link creation is atomic and fails if the caller's requested
            # output name already exists; never replace an earlier archive.
            os.link(temp_name, output_zip)
        except FileExistsError:
            raise PackageError("PACKAGE_EXISTS") from None
        os.unlink(temp_name)
        temp_name = None
    except PackageError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile):
        raise PackageError("PACKAGE_UNVERIFIED") from None
    finally:
        if temp_name:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return {"path": str(output_zip), "files": 2 + len(assets),
            "sha256": _digest(output_zip)}


def _write(archive, name, data):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o100600 << 16)
    archive.writestr(info, data)


def _digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
