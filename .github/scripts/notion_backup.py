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
import uuid

import notion_export as export
from notion_export import BackupError
import session_browser_cache as cache
from github_action import (SafeProtocolError, fetch_task_configuration, reviewed_runner,
                           task_configuration_values)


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
    return export.configuration(task_configuration_values()["NOTION_BACKUP_CONFIG"])


def initialize():
    receipt("failed", "configuration", "Backup configuration not read")


def read_configuration():
    try:
        fetch_task_configuration()
        config()
        password = task_configuration_values().get("NOTION_BACKUP_PASSWORD")
        if not isinstance(password, str) or not password:
            raise BackupError("CONFIGURATION_PASSWORD_MISSING")
    except SafeProtocolError as error:
        raise BackupError(str(error).upper()) from None
    receipt("failed", "dependencies", "Backup dependencies not prepared")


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


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def encrypt(root, password):
    """Use standard symmetric GPG and verify a fresh decryption before upload."""
    if not password or any(c in password for c in "\r\n\x00"):
        raise BackupError("BACKUP_PASSWORD_INVALID")
    home = root / "gnupg"
    home.mkdir(mode=0o700)
    source = root / "notion.tar"
    target = root / "notion.tar.gpg"
    recovered = root / "recovered.tar"
    def gpg(*args):
        subprocess.run(["gpg", "--homedir", str(home), "--batch",
                        "--pinentry-mode", "loopback", "--no-symkey-cache",
                        "--passphrase-fd", "0", *args],
                       input=(password + "\n").encode(), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=600)
    try:
        gpg("--cipher-algo", "AES256", "--output", str(target), "--symmetric", str(source))
        gpg("--output", str(recovered), "--decrypt", str(target))
        if digest(recovered) != digest(source):
            raise BackupError("BACKUP_ENCRYPTION_UNVERIFIED")
        return target
    finally:
        recovered.unlink(missing_ok=True)
        subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


AUTO_NAME = re.compile(r"notion-auto-[0-9]{8}T[0-9]{6}Z-[0-9]+-[0-9]+-([a-f0-9]{32})\.tar\.gpg")


def prune(store, destination, current_name):
    """Keep the newest two content-verified automatic archives."""
    members = store.list_members(destination, AUTO_NAME.fullmatch)
    valid = []
    invalid = 0
    for name, actual in members.items():
        match = AUTO_NAME.fullmatch(name)
        if match and actual["size"] > 0 and actual["md5"] == match[1]:
            valid.append((name, actual))
        else:
            invalid += 1
    valid.sort(reverse=True)
    retained = valid[:2]
    if current_name not in {name for name, _ in retained}:
        raise BackupError("RETENTION_CURRENT_ARCHIVE_UNVERIFIED")
    if len(retained) < 2:
        return len(retained), invalid
    for name, expected in retained:
        if store.inspect(destination + "/" + name) != expected:
            raise BackupError("RETENTION_STATE_CHANGED")
    for name, expected in valid[2:]:
        store.delete_verified(destination + "/" + name, expected)
    return len(retained), invalid


def publish():
    from artifact_upload import RcloneArtifactStore, fingerprint, UploadError
    import session_rclone
    root = task_root()
    cfg = config()
    receipt("failed", "encrypt", "Archive encryption not completed")
    target = encrypt(root, task_configuration_values()["NOTION_BACKUP_PASSWORD"])
    receipt("failed", "publish_prepare", "Backup destination not prepared")
    content = os.environ.pop("RCLONE_CONFIG_CONTENT", "")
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
    expected = fingerprint(target)
    name = ("notion-auto-" + stamp + "-" + os.environ["GITHUB_RUN_ID"]
            + "-" + os.environ["GITHUB_RUN_ATTEMPT"] + "-" + expected["md5"] + ".tar.gpg")
    if not AUTO_NAME.fullmatch(name):
        raise BackupError("BACKUP_NAME_INVALID")
    remote_path = destination + "/" + name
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
        receipt("unknown", "retention", "New backup verified; retention not confirmed",
                backup_verified=True, **evidence)
        retained, invalid = prune(store, destination, name)
    except UploadError as error:
        raise BackupError(str(error)) from None
    if invalid:
        receipt("failed", "retention",
                f"New backup verified; {invalid} historical automatic archive(s) failed integrity checks",
                backup_verified=True, retained=retained, reason="RETENTION_HISTORY_INVALID", **evidence)
        raise BackupError("RETENTION_HISTORY_INVALID")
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
    commands = {"initialize": initialize, "configuration": read_configuration,
                "prepare": prepare, "restore": restore,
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
