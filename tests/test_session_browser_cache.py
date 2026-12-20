import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import session_browser_cache as cache


@unittest.skipUnless(sys.platform == "linux", "Ubuntu Session profile archive")
class BrowserCacheTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)
        self.key_value = "42" * 32
        self.key = patch.dict(os.environ, {cache.KEY_ENV: self.key_value})
        self.key.start()
        self.addCleanup(self.key.stop)
        self.profile = self.root / "profile"
        self.profile.mkdir(mode=0o700)
        self.destination = self.root / "profile.enc"
        self.scope = cache.namespace("autoactions/github-actions", "chrome")
        self.files = {
            "Local State": b"config",
            "Last Version": b"158.0.8127.36",
            "Default/Network/Cookies": b"synthetic-cookie",
            "Default/Local Storage/leveldb/marker": b"synthetic-storage",
            "Default/IndexedDB/marker": b"synthetic-indexeddb",
            "Default/Service Worker/CacheStorage/site": b"website data",
            "Default/Cache/ordinary": b"regenerable",
        }
        for name, data in self.files.items():
            path = self.profile / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def save(self):
        cache.save_closed_profile(self.profile, self.destination, self.scope, "123-1", self.key_value)

    def set_key_env(self):
        os.environ[cache.KEY_ENV] = self.key_value

    def seal_legacy(self, source, destination, scope):
        script = r"""
const fs = require('node:fs');
const { createCipheriv, createHash } = require('node:crypto');
const [source, destination, namespace] = process.argv.slice(1);
const key = Buffer.from(process.env.SESSION_CACHE_KEY, 'hex');
const nonce = Buffer.from('0102030405060708090a0b0c', 'hex');
const header = Buffer.from(JSON.stringify({
  format: 'rca-ubuntu-browser-cache-1', namespace, generation: '122-1',
  keyId: createHash('sha256').update(key).digest('hex').slice(0, 32),
  nonce: nonce.toString('hex')
}));
const length = Buffer.alloc(4);
length.writeUInt32BE(header.length);
const cipher = createCipheriv('aes-256-gcm', key, nonce);
cipher.setAAD(header);
fs.writeFileSync(destination, Buffer.concat([
  length, header, cipher.update(fs.readFileSync(source)), cipher.final(), cipher.getAuthTag()
]));
"""
        env = {"SESSION_CACHE_KEY": self.key_value, "PATH": os.defpath + ":/usr/local/bin"}
        subprocess.run(["node", "-e", script, str(source), str(destination), scope], env=env, check=True)

    def test_ubuntu_is_restore_only_and_does_not_prepare_an_archive(self):
        output = self.root / "output"
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "ubuntu", "GITHUB_REPOSITORY": "autoactions/actions",
               "ATTEMPT_ID": "11111111-1111-4111-8111-111111111111",
               "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
               "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu", "CACHE_RESTORE_OUTCOME": "success"}
        with patch.dict(os.environ, env):
            self.set_key_env()
            cache.session_cache("prepare")
            _, root, storage = cache.session_paths()
            encrypted = storage / "profile.enc"
            cache.save_closed_profile(self.profile, encrypted, self.scope, "122-1", self.key_value)
            self.set_key_env()
            with patch.object(cache, "chrome_version", return_value=(158, 0, 8127, 36)):
                cache.session_cache("restore")
            self.assertIn("restore_state=restored", output.read_text())
            self.assertFalse(encrypted.exists())
            profile = root / "browser-profile"
            self.assertEqual((profile / "Local State").read_bytes(), b"config")
            (profile / "local-consumer-write").write_text("not persisted")
            with self.assertRaises(ValueError):
                cache.session_cache("save")
            self.assertFalse(encrypted.exists())

    def test_opted_in_temporary_reader_restores_and_never_saves(self):
        output = self.root / "output"
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "ubuntu", "GITHUB_REPOSITORY": "autoactions/actions",
               "ATTEMPT_ID": "fixture", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
               "SESSION_TAILSCALE_HOSTNAME": "sa-123-a1", "CACHE_RESTORE_OUTCOME": "success",
               "SESSION_BROWSER_PROFILE_DIRECTORY": "Default"}
        with patch.dict(os.environ, env):
            self.set_key_env()
            with patch.dict(os.environ, {"SESSION_BROWSER_PROFILE_DIRECTORY": ""}):
                with self.assertRaises(ValueError):
                    cache.session_cache("prepare")
            with patch.dict(os.environ, {"SESSION_TAILSCALE_HOSTNAME": "sa-123-a2"}):
                with self.assertRaises(ValueError):
                    cache.session_cache("prepare")
            cache.session_cache("prepare")
            _, root, storage = cache.session_paths()
            encrypted = storage / "profile.enc"
            cache.save_closed_profile(self.profile, encrypted, self.scope, "122-1", self.key_value)
            self.set_key_env()
            with patch.object(cache, "chrome_version", return_value=(158, 0, 8127, 36)):
                cache.session_cache("restore")
            self.assertIn("restore_state=restored", output.read_text())
            self.assertEqual((root / "browser-profile/Local State").read_bytes(), b"config")
            with self.assertRaises(ValueError):
                cache.session_cache("save")
            self.assertFalse(encrypted.exists())

    def test_default_can_start_empty_only_after_a_confirmed_cache_miss(self):
        for state in ("download_failed", "miss"):
            with tempfile.TemporaryDirectory(dir=self.root) as local, self.subTest(state=state):
                with patch.dict(os.environ, {"RUNNER_TEMP": local,
                        "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu",
                        "SESSION_BROWSER_PROFILE_DIRECTORY": "Default",
                        "CACHE_RESTORE_STATE": state}):
                    cache.select_profile()
                    identity, root, _ = cache.session_paths()
                    self.assertEqual((identity / "browser-profile-directory").read_text(), "Default\n")
                    self.assertEqual((root / "browser-profile" / "Default").is_dir(), state == "miss")

    def test_newer_profile_is_not_published_or_overwritten(self):
        self.save()
        before = self.destination.read_bytes()
        target = self.root / "recovered"
        with patch.object(cache, "chrome_version", return_value=(157, 0, 0, 0)):
            with self.assertRaises(ValueError):
                cache.restore_profile(self.destination, target, self.scope,
                                      cache.validate_browser_version, self.key_value)
        self.assertFalse(target.exists())
        self.assertEqual(self.destination.read_bytes(), before)

    def test_failed_cache_download_never_enables_save(self):
        output = self.root / "output"
        with patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
                "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                "GITHUB_WORKFLOW": "ubuntu", "GITHUB_REPOSITORY": "autoactions/actions",
                "ATTEMPT_ID": "fixture", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu", "CACHE_RESTORE_OUTCOME": "failure"}):
            with self.assertRaises(ValueError):
                cache.session_cache("restore")
            self.assertIn("restore_state=download_failed", output.read_text())
            self.assertFalse((self.root / "session-rca").exists())

    def test_roundtrip_and_immutable_snapshot(self):
        self.save()
        before = self.destination.read_bytes()
        self.assertNotIn(b"synthetic-cookie", before)
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)
        header_length = int.from_bytes(before[:4], "big")
        header = json.loads(before[4:4 + header_length])
        self.assertEqual(header["format"], "rca-ubuntu-browser-cache-2")
        self.assertEqual(header["purpose"], "browser-profile")
        self.assertEqual(header["namespace"], self.scope)
        with self.assertRaises(FileExistsError):
            self.save()
        self.assertEqual(self.destination.read_bytes(), before)
        restored = self.root / "restored"
        self.assertEqual(cache.restore_profile(self.destination, restored, self.scope,
                                               key_material=self.key_value), "restored")
        for name, data in self.files.items():
            if name == "Default/Cache/ordinary":
                self.assertFalse((restored / name).exists())
            else:
                self.assertEqual((restored / name).read_bytes(), data)
        self.assertEqual(restored.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            cache.restore_profile(self.destination, restored, self.scope,
                                  key_material=self.key_value)

    def test_corruption_key_and_scope_do_not_publish_profile(self):
        self.save()
        restored = self.root / "restored"
        with patch.dict(os.environ, {cache.KEY_ENV: "43" * 32}):
            with self.assertRaises(subprocess.CalledProcessError):
                cache.restore_profile(self.destination, restored, self.scope,
                                      key_material="43" * 32)
        with self.assertRaises(subprocess.CalledProcessError):
            cache.restore_profile(self.destination, restored,
                                  cache.namespace("autoactions/github-actions", "edge"),
                                  key_material=self.key_value)
        data = bytearray(self.destination.read_bytes())
        data[-1] ^= 1
        self.destination.write_bytes(data)
        with self.assertRaises(subprocess.CalledProcessError):
            cache.restore_profile(self.destination, restored, self.scope,
                                  key_material=self.key_value)
        self.assertFalse(restored.exists())
        self.assertFalse(list(self.root.glob(".browser-restore-*")))

    def test_missing_cache_and_key(self):
        restored = self.root / "restored"
        self.assertEqual(cache.restore_profile(self.destination, restored, self.scope,
                                               key_material=self.key_value), "miss")
        with patch.dict(os.environ, {cache.KEY_ENV: ""}):
            with self.assertRaises(ValueError):
                cache.restore_profile(self.destination, restored, self.scope)
        self.assertFalse(restored.exists())

    def test_legacy_format_remains_readable_for_migration(self):
        raw = self.root / "legacy.tar"
        compressed = self.root / "legacy.tar.zst"
        legacy = self.root / "legacy.enc"
        with tarfile.open(raw, "w") as archive:
            root = tarfile.TarInfo("profile")
            root.type = tarfile.DIRTYPE
            archive.addfile(root)
            body = b"legacy synthetic cookie"
            item = tarfile.TarInfo("profile/Default/Cookies")
            item.size = len(body)
            archive.addfile(item, io.BytesIO(body))
        cache.zstd(raw, compressed)
        self.seal_legacy(compressed, legacy, self.scope)
        restored = self.root / "legacy-restored"
        self.assertEqual(cache.restore_profile(legacy, restored, self.scope,
                                               key_material=self.key_value), "restored")
        self.assertEqual((restored / "Default/Cookies").read_bytes(), body)

    def test_legacy_snapshot_migrates_after_normal_close_and_restores_next_run(self):
        from unittest.mock import patch

        output = self.root / "output"
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "chrome", "GITHUB_REPOSITORY": "autoactions/actions",
               "ATTEMPT_ID": "11111111-1111-4111-8111-111111111111",
               "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
               "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu", "CACHE_RESTORE_OUTCOME": "success"}
        with patch.dict(os.environ, env):
            self.set_key_env()
            cache.session_cache("prepare")
            self.assertIn("enabled=1", output.read_text())
            _, _, storage = cache.session_paths()
            encrypted = storage / "profile.enc"

            raw, compressed = self.root / "legacy-run.tar", self.root / "legacy-run.tar.zst"
            with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT, dereference=False) as archive:
                archive.add(self.profile, arcname="profile",
                            filter=lambda member: cache.profile_member(member, self.profile))
            cache.zstd(raw, compressed)
            self.seal_legacy(compressed, encrypted, self.scope)
            legacy = encrypted.read_bytes()
            legacy_header_length = int.from_bytes(legacy[:4], "big")
            self.assertEqual(json.loads(legacy[4:4 + legacy_header_length])["format"],
                             "rca-ubuntu-browser-cache-1")

            self.set_key_env()
            with patch.object(cache, "chrome_version", return_value=(158, 0, 8127, 36)):
                cache.session_cache("restore")
            self.assertFalse(encrypted.exists())
            _, root, _ = cache.session_paths()
            restored_profile = root / "browser-profile"
            for name, data in self.files.items():
                if name == "Default/Cache/ordinary":
                    self.assertFalse((restored_profile / name).exists())
                else:
                    self.assertEqual((restored_profile / name).read_bytes(), data)
            for state, closed in (("download_failed", True), ("restored", False)):
                with patch.dict(os.environ, {"CACHE_RESTORE_STATE": state}), \
                        patch("session_chrome.profile_closed", return_value=closed):
                    self.set_key_env()
                    with self.assertRaises(ValueError):
                        cache.session_cache("save")
                    self.assertFalse(encrypted.exists())

            with patch.dict(os.environ, {"CACHE_RESTORE_STATE": "restored"}), \
                    patch("session_chrome.profile_closed", return_value=True):
                self.set_key_env()
                cache.session_cache("save")
            self.assertIn("saved=1", output.read_text())
            migrated = encrypted.read_bytes()
            header_length = int.from_bytes(migrated[:4], "big")
            self.assertEqual(json.loads(migrated[4:4 + header_length])["format"],
                             "rca-ubuntu-browser-cache-2")

            # Model the next physical Runner restoring the persisted ciphertext.
            next_run = self.root / "next-run"
            next_storage = next_run / "session-browser-cache"
            next_storage.mkdir(parents=True, mode=0o700)
            (next_storage / "profile.enc").write_bytes(migrated)
            next_output = next_run / "output"
            with patch.dict(os.environ, {"RUNNER_TEMP": str(next_run),
                    "GITHUB_OUTPUT": str(next_output), "GITHUB_RUN_ID": "124",
                    "ATTEMPT_ID": "22222222-2222-4222-8222-222222222222",
                    "GITHUB_WORKFLOW": "ubuntu",
                    "CACHE_RESTORE_OUTCOME": "success"}):
                self.set_key_env()
                with patch.object(cache, "chrome_version", return_value=(158, 0, 8127, 36)):
                    cache.session_cache("restore")
            _, next_root, _ = cache.session_paths()
            next_profile = next_root / "browser-profile"
            self.assertEqual((next_profile / "Default/Network/Cookies").read_bytes(),
                             b"synthetic-cookie")
            self.assertEqual((next_profile / "Default/IndexedDB/marker").read_bytes(),
                             b"synthetic-indexeddb")

    def test_master_key_input_validation(self):
        for value in (self.key_value, self.key_value.upper()):
            with self.subTest(), patch.dict(os.environ, {cache.KEY_ENV: value}, clear=True):
                self.assertEqual(cache.key(), self.key_value)
                self.assertNotIn(cache.KEY_ENV, os.environ)
        for values in ({}, {cache.KEY_ENV: "not-a-key"}):
            with self.subTest(), patch.dict(os.environ, values, clear=True):
                with self.assertRaises(ValueError):
                    cache.key()
                self.assertNotIn(cache.KEY_ENV, os.environ)

    def test_invalid_key_disables_cache_without_blocking_session(self):
        output = self.root / "output"
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "ubuntu", "GITHUB_REPOSITORY": "autoactions/actions",
               "ATTEMPT_ID": "fixture", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
               "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu", cache.KEY_ENV: "invalid"}
        with patch.dict(os.environ, env):
            cache.session_cache("prepare")
        self.assertIn("enabled=0", output.read_text())
        self.assertFalse((self.root / "session-browser-cache").exists())

    def test_key_is_only_forwarded_to_crypto_not_compression(self):
        source, destination = self.root / "input", self.root / "output"
        source.write_bytes(b"test")
        with patch.dict(os.environ, {cache.KEY_ENV: self.key_value}):
            with patch.object(cache.subprocess, "run") as run:
                cache.crypto("seal", source, destination, self.scope, "123-1")
                crypto_env = run.call_args.kwargs["env"]
                self.assertEqual(crypto_env[cache.KEY_ENV], self.key_value)
            os.environ[cache.KEY_ENV] = self.key_value
            with patch.object(cache.subprocess, "run") as run:
                cache.zstd(source, destination)
                compression_env = run.call_args.kwargs["env"]
                self.assertNotIn(cache.KEY_ENV, compression_env)

    def test_hkdf_derivation_separates_purpose_and_namespace(self):
        module = cache.CRYPTO.resolve().as_uri()
        script = (f"import {{deriveKey}} from {json.dumps(module)}; "
                  "const master=Buffer.from('42'.repeat(32),'hex'); "
                  "console.log(JSON.stringify(["
                  "deriveKey(master,'browser-profile','repo|fixed-ubuntu|chrome').toString('hex'),"
                  "deriveKey(master,'other-purpose','repo|fixed-ubuntu|chrome').toString('hex'),"
                  "deriveKey(master,'browser-profile','repo|fixed-ubuntu|edge').toString('hex')]));")
        values = json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", script], text=True))
        self.assertEqual(len(set(values)), 3)

    def test_profile_consumers_use_single_key_and_preserve_archive_format_fallback(self):
        workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        for name, count in (("ubuntu.yml", 2), ("chrome.yml", 3)):
            workflow = (workflows / name).read_text()
            self.assertEqual(workflow.count("SESSION_CACHE_KEY: ${{ secrets.SESSION_CACHE_KEY }}"), count)
            self.assertNotIn("SESSION_CACHE_KEY: ${{ secrets.SESSION_BROWSER_CACHE_KEY }}", workflow)
        workflow = (workflows / "ubuntu.yml").read_text()
        self.assertLess(workflow.index("${{ steps.browser_cache.outputs.prefix }}"),
                        workflow.index("${{ steps.browser_cache.outputs.legacy_prefix }}"))

    def test_missing_cache_requires_authoritative_absence(self):
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.root / "output"),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "chrome", "GITHUB_REPOSITORY": "autoactions/actions",
               "GITHUB_REF": "refs/heads/main", "CACHE_RESTORE_OUTCOME": "success",
               "CACHE_RESTORE_TOKEN": "fixture",
               "ATTEMPT_ID": "fixture", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}
        with patch.dict(os.environ, env):
            self.set_key_env()
            cache.session_cache("prepare")
            self.set_key_env()
            with patch("github_action.OPENER.open", side_effect=OSError):
                with self.assertRaises(OSError):
                    cache.session_cache("restore")
            self.assertNotIn("restore_state=miss", (self.root / "output").read_text())
            self.set_key_env()
            os.environ["CACHE_RESTORE_TOKEN"] = "fixture"
            with patch("github_action.OPENER.open") as open_cache:
                open_cache.return_value.__enter__.return_value.read.return_value = b'{"total_count":0,"actions_caches":[]}'
                cache.session_cache("restore")
                self.assertEqual(open_cache.call_count, 2)
            self.assertIn("restore_state=miss", (self.root / "output").read_text())

    def test_live_lock_and_link_refused(self):
        lock = self.profile / "SingletonLock"
        lock.symlink_to("nonexistent")
        with self.assertRaises(ValueError):
            self.save()
        lock.unlink()
        (self.profile / "unsafe").symlink_to(self.root)
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.destination.exists())

    def test_authenticated_malicious_archive_is_not_extracted(self):
        for kind in ("traversal", "symlink", "hardlink", "duplicate"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir=self.root) as stage:
                raw, compressed, sealed = (Path(stage) / n for n in ("bad.tar", "bad.zst", "bad.enc"))
                with tarfile.open(raw, "w") as archive:
                    root = tarfile.TarInfo("profile")
                    root.type = tarfile.DIRTYPE
                    archive.addfile(root)
                    item = tarfile.TarInfo("profile/../escape" if kind == "traversal" else "profile/entry")
                    if kind in ("symlink", "hardlink"):
                        item.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
                        item.linkname = "../escape"
                    archive.addfile(item, io.BytesIO(b""))
                    if kind == "duplicate":
                        archive.addfile(item, io.BytesIO(b""))
                cache.zstd(raw, compressed)
                cache.crypto("seal", compressed, sealed, self.scope, "123-1", self.key_value)
                restored = self.root / "restored"
                with self.assertRaises(ValueError):
                    cache.restore_profile(sealed, restored, self.scope,
                                          key_material=self.key_value)
                self.assertFalse(restored.exists())
                self.assertFalse((self.root / "escape").exists())


if __name__ == "__main__":
    unittest.main()
