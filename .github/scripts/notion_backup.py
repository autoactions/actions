"""Bounded GitHub Task for native Notion archives; no Profile Cache write-back."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

import notion_export as export
from notion_export import BackupError
import session_browser_cache as cache
from session_idle import reviewed_runner


def task_root():
    return Path(os.environ["RUNNER_TEMP"]) / "notion-backup"


def result_path():
    return Path(os.environ["RUNNER_TEMP"]) / "notion-backup-result.json"


def receipt(status, stage, summary, **extra):
    path = result_path()
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        os.chmod(temporary, 0o600)
        json.dump(dict(status=status, stage=stage, summary=summary, **extra), stream)
    temporary.replace(path)


def config():
    return export.configuration(os.environ["NOTION_BACKUP_CONFIG"])


def prepare():
    config()
    root = task_root()
    root.mkdir(mode=0o700)
    # Cache version also depends on the path; reuse the exact existing path.
    cache.session_paths()[2].mkdir(mode=0o700)
    material = cache.key()
    generation = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
    prefix, legacy_prefix, key = cache.fixed_chrome_cache_names(material, generation)
    cache.output("prefix", prefix)
    cache.output("legacy_prefix", legacy_prefix)
    cache.output("key", key)
    receipt("failed", "profile", "Chrome Profile cache not restored")


def restore():
    root = task_root()
    cache.private_directory(root)
    storage = cache.session_paths()[2]
    cache.private_directory(storage)
    encrypted = storage / "profile.enc"
    restored = cache.restore_profile(encrypted, root / "profile",
        cache.fixed_chrome_scope(), cache.validate_browser_version)
    if restored != "restored":
        raise BackupError("PROFILE_CACHE_MISSING")
    encrypted.unlink()
    receipt("failed", "export", "Notion export not completed")


def collect():
    from playwright.sync_api import sync_playwright, TimeoutError as BrowserTimeout
    root = task_root()
    cfg = config()
    profile = root / "profile"
    cache.private_directory(profile)
    downloads = root / "exports"
    downloads.mkdir(mode=0o700)
    browser_home = root / "browser-home"
    browser_home.mkdir(mode=0o700)
    browser_env = {"HOME": str(browser_home), "PATH": os.defpath + ":/usr/local/bin",
                   "LANG": os.environ.get("LANG", "C.UTF-8"), "TMPDIR": str(root)}
    try:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                str(profile), executable_path="/usr/bin/google-chrome",
                headless=True, accept_downloads=True, downloads_path=str(downloads),
                args=["--password-store=basic", "--no-first-run", "--no-default-browser-check"],
                env=browser_env)
            try:
                for item in cfg["roots"]:
                    export.export_one(context, item, downloads / (item["name"] + ".zip"))
            finally:
                context.close()
    except BrowserTimeout:
        raise BackupError("NOTION_LOGIN_OR_EXPORT_TIMEOUT") from None
    finally:
        # Only our disposable restored copy; never the fixed Session Profile.
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(browser_home, ignore_errors=True)
    receipt("failed", "validate", "Native archives not verified")
    manifest = export.inspect_exports(downloads, cfg["roots"])
    package(root, cfg, manifest)
    receipt("failed", "publish", "Archive not uploaded or verified")


def package(root, cfg, manifest):
    folder = root / "exports"
    metadata = {"format": "Notion native Markdown and CSV", "created_at":
                datetime.now(timezone.utc).isoformat(), "archives": manifest,
                "scope": cfg["roots"],
                "limitations": ["Separate native exports, not an atomic workspace snapshot.",
                    "External linked resources are not downloaded.",
                    "Columns and page IDs are preserved, not the complete native Schema or views.",
                    "Not a one-click Notion workspace restore."]}
    (folder / "manifest.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2))
    (folder / "README.txt").write_text(
        "Open the native ZIP files using standard tools. Read Markdown and CSV files "
        "with the extracted attachments. The manifest identifies databases, page IDs "
        "and archive SHA-256 hashes. Relation links contain page IDs. External URLs "
        "remain references. This archive is not a complete Notion system image.\n",
        encoding="utf-8")
    members = [item["name"] + ".zip" for item in cfg["roots"]] + ["manifest.json", "README.txt"]
    with tarfile.open(root / "notion.tar", "x") as archive:
        for name in members:
            archive.add(folder / name, arcname=name)
    with tarfile.open(root / "notion.tar", "r:") as archive:
        if archive.getnames() != members:
            raise BackupError("PACKAGE_UNVERIFIED")
        for name in members:
            with archive.extractfile(name) as actual, (folder / name).open("rb") as expected:
                if hashlib.file_digest(actual, "sha256").digest() != hashlib.file_digest(expected, "sha256").digest():
                    raise BackupError("PACKAGE_UNVERIFIED")
    return metadata


def encrypt(root, public_key):
    """Use one Owner-provisioned public key; no decryption key on the Runner."""
    if not public_key.strip():
        raise BackupError("BACKUP_PUBLIC_KEY_MISSING")
    home = root / "gnupg"
    home.mkdir(mode=0o700)
    key_file = home / "recipient.asc"
    key_file.write_text(public_key, encoding="utf-8")
    key_file.chmod(0o600)
    def gpg(*args):
        result = subprocess.run(["gpg", "--homedir", str(home), "--batch", *args],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=True, timeout=120)
        return result.stdout.decode("utf-8", "replace")
    gpg("--import", str(key_file))
    if any(line.startswith("sec:") for line in gpg("--with-colons", "--list-secret-keys").splitlines()):
        raise BackupError("BACKUP_PRIVATE_KEY_NOT_ALLOWED")
    records = gpg("--with-colons", "--fingerprint", "--list-keys").splitlines()
    primary = [i for i, line in enumerate(records) if line.startswith("pub:")]
    if len(primary) != 1:
        raise BackupError("BACKUP_RECIPIENT_INVALID")
    fingerprint = records[primary[0] + 1].split(":")[9]
    if not re.fullmatch(r"[A-F0-9]{40,64}", fingerprint):
        raise BackupError("BACKUP_RECIPIENT_INVALID")
    target = root / "notion.tar.gpg"
    gpg("--trust-model", "always", "--recipient", fingerprint,
        "--output", str(target), "--encrypt", str(root / "notion.tar"))
    if not target.is_file() or not target.stat().st_size:
        raise BackupError("BACKUP_ENCRYPTION_UNVERIFIED")
    return target


AUTO_NAME = re.compile(r"notion-auto-[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9]+\.tar\.gpg")
MARKER_SUFFIX = ".verified.json"


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def remove_member(store, target, expected):
    from artifact_upload import UploadError
    if store.inspect(target) != expected:
        raise BackupError("RETENTION_STATE_CHANGED")
    try:
        store._run(["deletefile", target])
    except UploadError:
        # A lost delete response does not prove the object still exists.
        pass
    if store.inspect(target) is not None:
        raise BackupError("RETENTION_DELETE_UNCONFIRMED")


def prune(store, destination, work, current_name):
    """Keep four verified automatic snapshots; never touch legacy/manual files."""
    directory = destination.split(":", 1)[1]
    listing = store._list(directory)
    valid, orphans = [], []
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        for row in listing:
            name = row["Path"]
            if (row["IsDir"] or not name.endswith(MARKER_SUFFIX)
                    or not AUTO_NAME.fullmatch(name.removesuffix(MARKER_SUFFIX))):
                continue
            marker = destination + "/" + name
            mark = store.inspect(marker)
            if not mark or not 0 < mark["size"] <= 4096:
                raise BackupError("RETENTION_MARKER_UNVERIFIED")
            local = Path(scratch) / name
            store.download_verified(marker, local, mark)
            try:
                record = json.loads(local.read_text())
                archive = name.removesuffix(MARKER_SUFFIX)
                if (record["archive"] != archive
                        or type(record["bytes"]) is not int or record["bytes"] <= 0
                        or not re.fullmatch(r"[a-f0-9]{32}", record["md5"])
                        or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])):
                    raise ValueError()
            except (KeyError, TypeError, ValueError):
                raise BackupError("RETENTION_MARKER_INVALID") from None
            expected = {"size": record["bytes"], "md5": record["md5"]}
            target = destination + "/" + archive
            actual = store.inspect(target)
            if actual is None:
                orphans.append((target, marker, mark))
                continue
            if actual != expected:
                raise BackupError("RETENTION_ARCHIVE_UNVERIFIED")
            valid.append((archive, target, expected, marker, mark))
    valid.sort(key=lambda row: row[0], reverse=True)
    if current_name not in {row[0] for row in valid[:4]}:
        raise BackupError("RETENTION_CURRENT_ARCHIVE_UNVERIFIED")
    # Confirm the retained set before any removal. Task concurrency serializes
    # our own writers; unrelated objects are never selected by the name rule.
    for _, target, expected, marker, mark in valid[:4]:
        if store.inspect(target) != expected or store.inspect(marker) != mark:
            raise BackupError("RETENTION_STATE_CHANGED")
    for target, marker, mark in orphans:
        if store.inspect(target) is not None:
            raise BackupError("RETENTION_STATE_CHANGED")
        remove_member(store, marker, mark)
    for _, target, expected, marker, mark in valid[4:]:
        remove_member(store, target, expected)
        remove_member(store, marker, mark)
    return min(len(valid), 4)


def publish():
    from artifact_upload import RcloneArtifactStore, fingerprint, UploadError
    import session_rclone
    root = task_root()
    cfg = config()
    receipt("failed", "encrypt", "Archive encryption not completed")
    target = encrypt(root, os.environ.pop("NOTION_BACKUP_PUBLIC_KEY", ""))
    receipt("failed", "publish_prepare", "Backup destination not prepared")
    content = os.environ.pop("RCLONE_CONFIG_CONTENT", "")
    session_rclone.install()
    binary, _ = session_rclone.paths()
    if not content:
        raise BackupError("RCLONE_CONFIG_MISSING")
    rc = root / "rclone.conf"
    rc.write_text(content, encoding="utf-8")
    rc.chmod(0o600)
    destination = cfg["destination"]
    remote = destination.split(":", 1)[0]
    store = RcloneArtifactStore(str(binary), rc, remote)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = ("notion-auto-" + stamp + "-" + os.environ["GITHUB_RUN_ID"]
            + "-" + os.environ["GITHUB_RUN_ATTEMPT"] + ".tar.gpg")
    if not AUTO_NAME.fullmatch(name):
        raise BackupError("BACKUP_NAME_INVALID")
    remote_path = destination + "/" + name
    expected = fingerprint(target)
    sha256 = digest(target)
    evidence = {"archive": name, "bytes": expected["size"],
                "sha256": sha256, "md5": expected["md5"]}
    receipt("unknown", "upload", "Remote backup result not confirmed", **evidence)
    try:
        store.upload(target, remote_path)
        readback = root / "readback.gpg"
        store.download_verified(remote_path, readback, expected)
        if digest(readback) != sha256:
            raise BackupError("BACKUP_READBACK_MISMATCH")
        readback.unlink()
        mark = root / "verified.json"
        mark.write_text(json.dumps({"archive": name, "bytes": expected["size"],
                                   "md5": expected["md5"], "sha256": sha256}))
        receipt("unknown", "receipt", "Backup bytes verified; marker not confirmed",
                backup_verified=True, **evidence)
        store.upload(mark, remote_path + MARKER_SUFFIX)
        receipt("unknown", "retention", "New backup verified; retention not confirmed",
                backup_verified=True, **evidence)
        retained = prune(store, destination, root, name)
    except UploadError as error:
        raise BackupError(str(error)) from None
    receipt("succeeded", "complete", "Notion backup uploaded and read back",
            backup_verified=True, retained=retained, **evidence)


def main():
    os.umask(0o077)
    if not reviewed_runner("notion-backup") or len(sys.argv) != 2:
        raise BackupError("UNREVIEWED_RUNNER")
    try:
        uuid.UUID(os.environ["ATTEMPT_ID"])
    except (KeyError, ValueError):
        raise BackupError("ATTEMPT_INVALID") from None
    command = sys.argv[1]
    commands = {"prepare": prepare, "restore": restore,
                "collect": collect, "publish": publish}
    if command not in commands:
        raise BackupError("COMMAND_INVALID")
    try:
        commands[command]()
    except Exception as error:
        # Do not surface Playwright, GPG, HTTP or private path diagnostics.
        reason = str(error) if isinstance(error, BackupError) else "BACKUP_" + command.upper() + "_FAILED"
        if not re.fullmatch(r"[A-Z0-9_]{1,100}", reason):
            reason = "BACKUP_OPERATION_FAILED"
        try:
            existing = json.loads(result_path().read_text())
        except (OSError, ValueError):
            existing = {"status": "failed", "stage": command, "summary": "Notion backup failed"}
        existing["reason"] = reason
        receipt(**existing)
        print("NOTION_BACKUP_FAILED:" + reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
