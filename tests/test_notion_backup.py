import csv
import hashlib
import io
import json
from pathlib import Path
import sys
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import notion_export as export
import notion_backup as backup
from artifact_upload import UploadError

DB = "a" * 32
P1 = "b" * 32
P2 = "c" * 32
ROOT = {"name": "Records", "id": DB, "databases": [DB],
        "view": {"id": "d" * 32, "name": "All records"}}
DEST = "koofr:Backups/Notion"


def write_zip(path, missing=None, invalid_media=False, relation=P2):
    rows = io.StringIO()
    writer = csv.writer(rows)
    writer.writerow(["Name", "Parent"])
    writer.writerow(["First", "Second (" + relation + ".md)"])
    writer.writerow(["Second", ""])
    members = {
        f"Records {DB}_all.csv": rows.getvalue(),
        f"Records/First {P1}.md": "# First\n\n![photo](First%20" + P1 + "/photo.png)\n",
        f"Records/Second {P2}.md": "# Second",
        f"Records/First {P1}/photo.png": b"invalid" if invalid_media else b"\x89PNG\r\n\x1a\nfixture",
    }
    if missing:
        del members[missing]
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in members.items():
            archive.writestr(name, body)


class NativeArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "Records.zip"

    def test_complete_native_archive(self):
        write_zip(self.path)
        result = export.inspect_exports(self.root, [ROOT])["Records"]
        self.assertEqual(result["databases"][DB]["rows"], 2)
        self.assertEqual(result["databases"][DB]["page_ids"], [P1, P2])
        self.assertEqual((result["markdown"], result["csv"], result["assets"]), (2, 1, 1))
        self.assertEqual(result["local_asset_references"], 1)

    def test_missing_record_is_rejected(self):
        write_zip(self.path, missing=f"Records/Second {P2}.md")
        with self.assertRaisesRegex(export.BackupError, "EXPORT_DATABASE_ROWS_MISSING"):
            export.inspect_exports(self.root, [ROOT])

    def test_missing_attachment_is_rejected(self):
        write_zip(self.path, missing=f"Records/First {P1}/photo.png")
        with self.assertRaisesRegex(export.BackupError, "EXPORT_ATTACHMENT_MISSING"):
            export.inspect_exports(self.root, [ROOT])

    def test_wrong_media_signature_is_rejected(self):
        write_zip(self.path, invalid_media=True)
        with self.assertRaisesRegex(export.BackupError, "EXPORT_MEDIA_INVALID"):
            export.inspect_exports(self.root, [ROOT])

    def test_missing_relation_identity_is_rejected(self):
        write_zip(self.path, relation="e" * 32)
        with self.assertRaisesRegex(export.BackupError, "EXPORT_RELATION_TARGET_MISSING"):
            export.inspect_exports(self.root, [ROOT])

    def test_wrong_scope_is_rejected(self):
        write_zip(self.path)
        with self.assertRaisesRegex(export.BackupError, "EXPORT_SCOPE_MISSING"):
            export.inspect_exports(self.root, [{**ROOT, "databases": ["e" * 32]}])

    def test_truncated_zip_is_rejected(self):
        write_zip(self.path)
        self.path.write_bytes(self.path.read_bytes()[:-30])
        with self.assertRaisesRegex(export.BackupError, "EXPORT_ARCHIVE_INVALID"):
            export.inspect_exports(self.root, [ROOT])

    def test_config_rejects_arbitrary_url_and_duplicate_roots(self):
        cfg = {"roots": [ROOT], "destination": DEST}
        self.assertEqual(export.configuration(json.dumps(cfg)), cfg)
        for roots in ([{**ROOT, "id": "https://example.com"}], [ROOT, ROOT]):
            with self.assertRaisesRegex(export.BackupError, "BACKUP_CONFIG_INVALID"):
                export.configuration(json.dumps({**cfg, "roots": roots}))

    def test_standard_archive_contains_unmodified_native_zip(self):
        folder = self.root / "exports"
        folder.mkdir()
        target = folder / self.path.name
        write_zip(target)
        manifest = export.inspect_exports(folder, [ROOT])
        backup.package(self.root, {"roots": [ROOT], "destination": DEST}, manifest)
        with tarfile.open(self.root / "notion.tar", "r:") as tar:
            self.assertEqual(tar.getnames(), ["Records.zip", "manifest.json", "README.txt"])
            self.assertEqual(tar.extractfile("Records.zip").read(), target.read_bytes())
            self.assertEqual(json.load(tar.extractfile("manifest.json"))["archives"], manifest)


class MemoryStore:
    def __init__(self):
        self.objects = {}
        self.deletes = []
        self.lose_delete_response = False

    def _list(self, directory):
        base = "koofr:" + directory + "/"
        return [{"Path": key.removeprefix(base), "IsDir": False}
                for key in self.objects if key.startswith(base)]

    def inspect(self, target):
        if target not in self.objects:
            return None
        body = self.objects[target]
        return {"size": len(body), "md5": hashlib.md5(body, usedforsecurity=False).hexdigest()}

    def download_verified(self, target, output, expected):
        if self.inspect(target) != expected:
            raise UploadError("REMOTE_UNVERIFIED")
        output.write_bytes(self.objects[target])

    def _run(self, args):
        assert args[0] == "deletefile"
        self.deletes.append(args[1])
        del self.objects[args[1]]
        if self.lose_delete_response:
            raise UploadError("REMOTE_UNKNOWN")


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = MemoryStore()
        self.names = []
        self.legacy = DEST + "/notion-2026-12-13.tar.gpg"
        self.store.objects[self.legacy] = b"original owner backup"
        for i in range(1, 7):
            name = f"notion-auto-202612{i:02}T080000Z-{i}-1.tar.gpg"
            self.names.append(name)
            target = DEST + "/" + name
            body = ("ciphertext-" + str(i)).encode()
            self.store.objects[target] = body
            self.store.objects[target + backup.MARKER_SUFFIX] = json.dumps(
                {"archive": name, "bytes": len(body),
                 "md5": hashlib.md5(body, usedforsecurity=False).hexdigest(),
                 "sha256": hashlib.sha256(body).hexdigest()}).encode()

    def test_keep_four_and_never_remove_manual_or_unverified_file(self):
        extra = DEST + "/notion-auto-20261201T090000Z-9-1.tar.gpg"
        self.store.objects[extra] = b"unverified"
        self.store.lose_delete_response = True
        self.assertEqual(backup.prune(self.store, DEST, self.root, self.names[-1]), 4)
        self.assertIn(self.legacy, self.store.objects)
        self.assertIn(extra, self.store.objects)
        for name in self.names[-4:]:
            self.assertIn(DEST + "/" + name, self.store.objects)
            self.assertIn(DEST + "/" + name + backup.MARKER_SUFFIX, self.store.objects)
        self.assertEqual(len(self.store.deletes), 4)

    def test_changed_retained_object_stops_all_deletions(self):
        self.store.objects[DEST + "/" + self.names[-2]] = b"changed"
        with self.assertRaisesRegex(export.BackupError, "RETENTION_ARCHIVE_UNVERIFIED"):
            backup.prune(self.store, DEST, self.root, self.names[-1])
        self.assertEqual(self.store.deletes, [])

    def test_absent_old_archive_recovers_orphan_marker(self):
        del self.store.objects[DEST + "/" + self.names[0]]
        self.assertEqual(backup.prune(self.store, DEST, self.root, self.names[-1]), 4)
        self.assertNotIn(DEST + "/" + self.names[0] + backup.MARKER_SUFFIX, self.store.objects)
        self.assertIn(self.legacy, self.store.objects)

@unittest.skipUnless(shutil.which("gpg"), "GnuPG unavailable")
class EncryptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.owner = self.root / "owner"
        self.owner.mkdir(mode=0o700)
        self.addCleanup(lambda: subprocess.run(
            ["gpgconf", "--homedir", str(self.owner), "--kill", "gpg-agent"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False))
        self.gpg("--quick-generate-key", "Backup Fixture <backup@example.invalid>",
                 "default", "default", "1d")
        self.public = self.gpg("--armor", "--export").decode()

    def gpg(self, *args):
        return subprocess.run(["gpg", "--homedir", str(self.owner), "--batch",
                               "--pinentry-mode", "loopback", "--passphrase", "", *args],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=True, timeout=60).stdout

    def test_standard_gpg_round_trip_independent_owner_key(self):
        original = b"independent restore fixture"
        (self.root / "notion.tar").write_bytes(original)
        cipher = backup.encrypt(self.root, self.public)
        self.assertNotEqual(cipher.read_bytes(), original)
        self.assertEqual(self.gpg("--decrypt", str(cipher)), original)

    def test_runner_rejects_private_key(self):
        (self.root / "notion.tar").write_bytes(b"fixture")
        secret = self.gpg("--armor", "--export-secret-keys").decode()
        with self.assertRaisesRegex(export.BackupError, "BACKUP_PRIVATE_KEY_NOT_ALLOWED"):
            backup.encrypt(self.root, secret)
        self.assertFalse((self.root / "notion.tar.gpg").exists())


class WorkflowBoundaryTests(unittest.TestCase):
    def test_backup_restores_same_cache_after_claim_without_saving_it(self):
        root = Path(__file__).resolve().parents[1]
        task = (root / ".github/workflows/notion-backup.yml").read_text()
        session = (root / ".github/workflows/ubuntu.yml").read_text()
        claim = task.index("Claim approved physical GitHub Task")
        restore = task.index("actions/cache/restore@")
        publish = task.index("Encrypt and publish verified backup")
        self.assertLess(claim, restore)
        self.assertLess(restore, publish)
        self.assertNotIn("secrets.", task[:claim])
        self.assertNotIn("RCLONE_CONFIG", task[:publish])
        self.assertNotIn("actions/cache/save@", task)
        self.assertNotIn("schedule:", task)
        self.assertIn("path: ${{ runner.temp }}/session-browser-cache/profile.enc", task)
        self.assertIn("path: ${{ runner.temp }}/session-browser-cache/profile.enc", session)
