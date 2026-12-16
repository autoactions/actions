import csv
import hashlib
import io
import json
import os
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
from unittest.mock import patch

DB = "a" * 32
P1 = "b" * 32
P2 = "c" * 32
VIEW = "d" * 32
DEST = "koofr:Backups/Notion"
ROOT_URL = f"https://app.notion.com/p/{DB}?v={VIEW}"
CONFIG = {"roots": {"Records": ROOT_URL}, "destination": DEST}
ROOT = export.configuration(json.dumps(CONFIG))["roots"][0]


def write_zip(path, missing=None, invalid_media=False, relation=P2, second_title="Second"):
    rows = io.StringIO()
    writer = csv.writer(rows)
    writer.writerow(["Name", "Parent"])
    writer.writerow(["First", "Second (Records/Second%20" + relation + ".md)"])
    writer.writerow(["Second", ""])
    members = {
        f"Records {DB}_all.csv": rows.getvalue(),
        f"Records/First {P1}.md": "# First\n\n![photo](First%20" + P1 + "/photo.png)\n",
        f"Records/Second {P2}.md": "# " + second_title,
        f"Records/First {P1}/photo.png": b"invalid" if invalid_media else b"\x89PNG\r\n\x1a\nfixture",
    }
    if missing:
        del members[missing]
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in members.items():
            archive.writestr(name, body)


class ConfigurationReceiptTests(unittest.TestCase):
    def run_command(self, command):
        previous_umask = os.umask(0o077)
        try:
            with patch.object(backup, "reviewed_runner", return_value=True), patch.object(sys, "argv", ["notion_backup.py", command]):
                return backup.main()
        finally:
            os.umask(previous_umask)

    def test_configuration_failures_do_not_report_dependencies(self):
        for reason in ("configuration_request_http_404", "configuration_request_http_403", "configuration_request_http_503", "configuration_unavailable", "configuration_snapshot_write_failed"):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"RUNNER_TEMP": tmp, "ATTEMPT_ID": "123e4567-e89b-42d3-a456-426614174000"}):
                self.assertEqual(self.run_command("initialize"), 0)
                self.assertEqual(json.loads(backup.result_path().read_text())["stage"], "configuration")
                with patch.object(backup, "fetch_task_configuration", side_effect=backup.SafeProtocolError(reason)):
                    self.assertEqual(self.run_command("configuration"), 1)
                self.assertEqual(json.loads(backup.result_path().read_text()), {"status": "failed", "stage": "configuration", "summary": "Backup configuration not read", "reason": reason.upper()})

    def test_dependencies_stage_only_after_configuration_is_read_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"RUNNER_TEMP": tmp, "ATTEMPT_ID": "123e4567-e89b-42d3-a456-426614174000"}):
            self.assertEqual(self.run_command("initialize"), 0)
            values = {"NOTION_BACKUP_CONFIG": json.dumps(CONFIG), "NOTION_BACKUP_PASSWORD": "synthetic-password"}
            with patch.object(backup, "fetch_task_configuration"), patch.object(backup, "task_configuration_values", return_value=values):
                self.assertEqual(self.run_command("configuration"), 0)
            self.assertEqual(json.loads(backup.result_path().read_text()), {"status": "failed", "stage": "dependencies", "summary": "Backup dependencies not prepared"})
            self.assertEqual(self.run_command("initialize"), 0)
            with patch.object(backup, "fetch_task_configuration"), patch.object(backup, "task_configuration_values", return_value={**values, "NOTION_BACKUP_PASSWORD": ""}):
                self.assertEqual(self.run_command("configuration"), 1)
            self.assertEqual(json.loads(backup.result_path().read_text())["reason"], "CONFIGURATION_PASSWORD_MISSING")
            self.assertEqual(json.loads(backup.result_path().read_text())["stage"], "configuration")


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

    def test_wrong_record_with_same_count_is_rejected(self):
        write_zip(self.path, second_title="Unrelated")
        with self.assertRaisesRegex(export.BackupError, "EXPORT_DATABASE_ROW_IDENTITY_MISMATCH"):
            export.inspect_exports(self.root, [ROOT])

    def test_missing_attachment_is_rejected(self):
        write_zip(self.path, missing=f"Records/First {P1}/photo.png")
        with self.assertRaisesRegex(export.BackupError, "EXPORT_ATTACHMENT_MISSING"):
            export.inspect_exports(self.root, [ROOT])

    def rewrite_member(self, name, change):
        with zipfile.ZipFile(self.path) as archive:
            members = {n: archive.read(n) for n in archive.namelist()}
        members[name] = change(members[name])
        with zipfile.ZipFile(self.path, "w") as archive:
            for n, value in members.items():
                archive.writestr(n, value)

    def test_missing_csv_markdown_and_extensionless_attachment_is_rejected(self):
        for filename in ("data.csv", "notes.md", "LICENSE"):
            with self.subTest(filename=filename):
                write_zip(self.path)
                self.rewrite_member(f"Records/First {P1}.md", lambda body: body +
                    f"\n[{filename}](First%20{P1}/{filename})\n".encode())
                with self.assertRaisesRegex(export.BackupError, "EXPORT_ATTACHMENT_MISSING"):
                    export.inspect_exports(self.root, [ROOT])

    def test_present_attachments_without_media_extensions_are_counted(self):
        write_zip(self.path)
        with zipfile.ZipFile(self.path, "a") as archive:
            for filename in ("data.csv", "notes.md", "LICENSE"):
                archive.writestr(f"Records/First {P1}/{filename}", b"\xff\x00opaque")
        self.rewrite_member(f"Records/First {P1}.md", lambda body: body + "".join(
            f"\n[{filename}](First%20{P1}/{filename})" for filename in ("data.csv", "notes.md", "LICENSE")).encode())
        result = export.inspect_exports(self.root, [ROOT])["Records"]
        self.assertEqual(result["assets"], 4)
        self.assertEqual(result["local_asset_references"], 4)

    def test_existing_child_documents_are_not_counted_as_attachments(self):
        write_zip(self.path)
        self.rewrite_member(f"Records/First {P1}.md", lambda body: body +
            f"\n[Second](Second%20{P2}.md)\n".encode())
        result = export.inspect_exports(self.root, [ROOT])["Records"]
        self.assertEqual(result["assets"], 1)
        self.assertEqual(result["local_asset_references"], 1)

    def test_code_examples_are_not_attachment_references(self):
        write_zip(self.path)
        self.rewrite_member(f"Records/First {P1}.md", lambda body: body +
            b"\n```markdown\n[example](missing.png)\n```\nInline `[example](missing.jpg)`.\n")
        result = export.inspect_exports(self.root, [ROOT])["Records"]
        self.assertEqual(result["local_asset_references"], 1)

    def test_csv_prose_is_not_a_relation(self):
        write_zip(self.path)
        self.rewrite_member(f"Records {DB}_all.csv", lambda body: body.replace(
            b"Name,Parent", b"Name,Parent,Notes").replace(
            b"First,Second (Records/Second%20" + P2.encode() + b".md)",
            b"First,Second (Records/Second%20" + P2.encode() + b".md),Example (" + b"e"*32 + b".md) is text").replace(
            b"Second,\r\n", b"Second,,\r\n"))
        export.inspect_exports(self.root, [ROOT])

    def test_native_attachment_bytes_are_preserved_without_signature_policy(self):
        write_zip(self.path, invalid_media=True)
        self.assertEqual(export.inspect_exports(self.root, [ROOT])["Records"]["assets"], 1)

    def test_native_multiple_relations_and_literal_filename(self):
        self.assertEqual(export.relation_ids(
            f"First (Records/First%20{P1}.md), Second (Records/Second%20{P2}.md)"), [P1, P2])
        self.assertFalse(export.relation_ids(f"Example ({P1}.md)"))
        self.assertFalse(export.relation_ids(f"Example (Records/First%20{P1}.md) is text"))

    def test_missing_relation_identity_is_rejected(self):
        write_zip(self.path, relation="e" * 32)
        with self.assertRaisesRegex(export.BackupError, "EXPORT_RELATION_TARGET_MISSING"):
            export.inspect_exports(self.root, [ROOT])

    def test_wrong_scope_is_rejected(self):
        write_zip(self.path)
        with self.assertRaisesRegex(export.BackupError, "EXPORT_SCOPE_MISSING"):
            export.inspect_exports(self.root, [{**ROOT, "id": "e" * 32}])

    def test_database_view_requires_root_csv_not_just_a_page(self):
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr(f"Records {DB}.md", "# Records")
        with self.assertRaisesRegex(export.BackupError, "EXPORT_SCOPE_MISSING"):
            export.inspect_exports(self.root, [ROOT])
        page_root = {"name": "Records", "id": DB}
        result = export.inspect_exports(self.root, [page_root])["Records"]
        self.assertEqual(result["markdown"], 1)
        self.assertEqual(result["databases"], {})

    def test_truncated_zip_is_rejected(self):
        write_zip(self.path)
        self.path.write_bytes(self.path.read_bytes()[:-30])
        with self.assertRaisesRegex(export.BackupError, "EXPORT_ARCHIVE_INVALID"):
            export.inspect_exports(self.root, [ROOT])

    def test_config_derives_root_and_view_identity_from_links(self):
        wiki_id = "e" * 32
        cfg = {"roots": {
            "Wiki": f"https://www.notion.so/Workspace-Wiki-{wiki_id}?source=copy_link",
            "Records": ROOT_URL,
            "Memories": f"https://notion.so/{P1}?v={P2}",
        }, "destination": DEST}
        self.assertEqual(export.configuration(json.dumps(cfg)), {
            "roots": [{"name": "Wiki", "id": wiki_id},
                      {"name": "Records", "id": DB, "view_id": VIEW},
                      {"name": "Memories", "id": P1, "view_id": P2}],
            "destination": DEST,
        })
        self.assertEqual(ROOT, {"name": "Records", "id": DB, "view_id": VIEW})

    def test_config_rejects_arbitrary_url_and_duplicate_roots(self):
        for roots in (
            [ROOT], {},
            {"Records": f"https://example.com/{DB}"},
            {"Records": f"https://app.notion.com@evil.example/{DB}"},
            {"Records": f"http://app.notion.com/p/{DB}"},
            {"Records": "https://app.notion.com/p/invalid"},
            {"Records": f"https://app.notion.com/p/{DB}?v="},
            {"Records": ROOT_URL + "&v=" + P1},
            {"Records": ROOT_URL, "Other": ROOT_URL},
            {"Records": ROOT_URL, "records": f"https://app.notion.com/p/{P1}"},
            {"Records": {"url": ROOT_URL, "databases": [DB]}},
        ):
            with self.subTest(roots=roots):
                with self.assertRaisesRegex(export.BackupError, "BACKUP_CONFIG_INVALID"):
                    export.configuration(json.dumps({"roots": roots, "destination": DEST}))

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

    def list_members(self, destination, matches):
        base = destination + "/"
        return {key.removeprefix(base): self.inspect(key) for key in self.objects
                if key.startswith(base) and matches(key.removeprefix(base))}

    def inspect(self, target):
        if target not in self.objects:
            return None
        body = self.objects[target]
        return {"size": len(body), "md5": hashlib.md5(body, usedforsecurity=False).hexdigest()}

    def delete_verified(self, target, expected):
        if self.inspect(target) != expected:
            raise UploadError("RETENTION_STATE_CHANGED")
        self.deletes.append(target)
        del self.objects[target]


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.names = []
        self.legacy = DEST + "/notion-2026-12-13.tar.gpg"
        self.store.objects[self.legacy] = b"original owner backup"
        for i in range(1, 7):
            body = ("ciphertext-" + str(i)).encode()
            md5 = hashlib.md5(body, usedforsecurity=False).hexdigest()
            name = f"notion-auto-202612{i:02}T080000Z-{i}-1-{md5}.tar.gpg"
            self.names.append(name)
            self.store.objects[DEST + "/" + name] = body

    def test_keep_two_and_never_remove_manual_or_unverified_file(self):
        extra = DEST + "/notion-auto-20261201T090000Z-9-1-" + "a"*32 + ".tar.gpg"
        self.store.objects[extra] = b"unverified"
        self.assertEqual(backup.prune(self.store, DEST, self.names[-1]), (2, 1))
        self.assertIn(self.legacy, self.store.objects)
        self.assertIn(extra, self.store.objects)
        self.assertEqual(set(self.store.deletes), {DEST + "/" + n for n in self.names[:-2]})
        self.assertTrue(all(DEST + "/" + n in self.store.objects for n in self.names[-2:]))

    def test_corrupt_history_is_reported_after_verified_current(self):
        bad = DEST + "/" + self.names[-2]
        self.store.objects[bad] = b"changed"
        self.assertEqual(backup.prune(self.store, DEST, self.names[-1]), (2, 1))
        self.assertIn(bad, self.store.objects)
        self.assertIn(DEST + "/" + self.names[-1], self.store.objects)

    def test_publish_reports_verified_new_backup_and_corrupt_history(self):
        from artifact_upload import fingerprint
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cipher = root / "notion.tar.gpg"
            cipher.write_bytes(b"new verified ciphertext")
            self.store.objects[DEST + "/" + self.names[-1]] = b"changed"
            def upload(source, target):
                self.store.objects[target] = source.read_bytes()
            def readback(target, output, expected):
                self.assertEqual(self.store.inspect(target), expected)
                output.write_bytes(self.store.objects[target])
            self.store.upload = upload
            self.store.download_verified = readback
            env = {"RUNNER_TEMP": tmp, "GITHUB_RUN_ID": "9",
                   "GITHUB_RUN_ATTEMPT": "1",
                   "RCLONE_CONFIG_CONTENT": "fixture"}
            with patch.dict("os.environ", env), patch.object(backup, "task_root", return_value=root), \
                 patch.object(backup, "config", return_value={"destination": DEST}), \
                 patch.object(backup, "task_configuration_values", return_value={"NOTION_BACKUP_PASSWORD": "fixture"}), \
                 patch.object(backup, "encrypt", return_value=cipher), \
                 patch("artifact_upload.RcloneArtifactStore", return_value=self.store):
                with self.assertRaisesRegex(export.BackupError, "RETENTION_HISTORY_INVALID"):
                    backup.publish()
                result = json.loads(backup.result_path().read_text())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["stage"], "retention")
            self.assertEqual(result["reason"], "RETENTION_HISTORY_INVALID")
            self.assertTrue(result["backup_verified"])
            self.assertEqual(result["retained"], 2)
            self.assertEqual(result["sha256"], hashlib.sha256(cipher.read_bytes()).hexdigest())
            self.assertIn("1 historical", result["summary"])
            self.assertEqual(self.store.inspect(DEST + "/" + result["archive"]), fingerprint(cipher))
            self.assertIn(DEST + "/" + self.names[-1], self.store.objects)

    def test_corrupt_current_stops_all_deletions(self):
        self.store.objects[DEST + "/" + self.names[-1]] = b"changed"
        with self.assertRaisesRegex(export.BackupError, "RETENTION_CURRENT_ARCHIVE_UNVERIFIED"):
            backup.prune(self.store, DEST, self.names[-1])
        self.assertEqual(self.store.deletes, [])

    def test_fewer_than_two_valid_members_no_delete(self):
        for name in self.names[:-1]:
            self.store.objects[DEST + "/" + name] = b"changed"
        self.assertEqual(backup.prune(self.store, DEST, self.names[-1]), (1, 5))
        self.assertEqual(self.store.deletes, [])

    def test_retained_member_changed_after_listing_stops_deletion(self):
        original = self.store.list_members
        def changed(*args):
            result = original(*args)
            self.store.objects[DEST + "/" + self.names[-2]] = b"changed"
            return result
        self.store.list_members = changed
        with self.assertRaisesRegex(export.BackupError, "RETENTION_STATE_CHANGED"):
            backup.prune(self.store, DEST, self.names[-1])
        self.assertEqual(self.store.deletes, [])


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("gpg"), "Linux GnuPG required")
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

    def gpg(self, password, *args):
        return subprocess.run(["gpg", "--homedir", str(self.owner), "--batch",
                               "--pinentry-mode", "loopback", "--no-symkey-cache",
                               "--passphrase-fd", "0", *args],
                              input=(password + "\n").encode(),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=True, timeout=60).stdout

    def test_standard_gpg_round_trip_and_wrong_password(self):
        original = b"independent restore fixture"
        (self.root / "notion.tar").write_bytes(original)
        cipher = backup.encrypt(self.root, "fixture password")
        self.assertNotEqual(cipher.read_bytes(), original)
        self.assertEqual(self.gpg("fixture password", "--decrypt", str(cipher)), original)
        with self.assertRaises(subprocess.CalledProcessError):
            self.gpg("wrong password", "--decrypt", str(cipher))
        self.assertFalse((self.root / "recovered.tar").exists())

    def test_missing_password_rejected(self):
        with self.assertRaisesRegex(export.BackupError, "BACKUP_PASSWORD_INVALID"):
            backup.encrypt(self.root, "")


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
