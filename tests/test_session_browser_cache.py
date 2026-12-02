import io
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
        self.key = patch.dict(os.environ, {cache.KEY_ENV: "42" * 32})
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
        cache.save_closed_profile(self.profile, self.destination, self.scope, "123-1")

    def test_fixed_session_restore_then_save_requires_current_stop_and_clean_marker(self):
        from unittest.mock import patch
        output = self.root / "output"
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "ubuntu", "GITHUB_REPOSITORY": "autoactions/github-actions",
               "ATTEMPT_ID": "11111111-1111-4111-8111-111111111111",
               "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
               "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu", "CACHE_RESTORE_OUTCOME": "success"}
        with patch.dict(os.environ, env):
            cache.session_cache("prepare")
            self.assertIn("enabled=1", output.read_text())
            _, root, storage = cache.session_paths()
            encrypted = storage / "profile.enc"
            cache.save_closed_profile(self.profile, encrypted, self.scope, "122-1")
            with patch.object(cache, "chrome_version", return_value=(158, 0, 8127, 36)):
                cache.session_cache("restore")
            self.assertIn("can_save=1", output.read_text())
            profile = root / "browser-profile"
            self.assertFalse(encrypted.exists())
            self.assertEqual((profile / "Local State").read_bytes(), b"config")
            with patch("session_idle.read_agent", return_value={"state":"idle"}), \
                 patch("session_idle.ssh_state", return_value="clear"), \
                 patch("session_idle.exchange", return_value="busy"):
                cache.session_cache("save")
                self.assertFalse(encrypted.exists())
            with patch("session_idle.read_agent", return_value={"state":"idle"}), \
                 patch("session_idle.ssh_state", return_value="clear"), \
                 patch("session_idle.exchange", return_value="ready"):
                cache.session_cache("save")
                self.assertFalse(encrypted.exists())
                marker = profile.with_suffix(".clean-close")
                marker.write_bytes(b"closed\n")
                marker.chmod(0o600)
                cache.session_cache("save")
                self.assertTrue(encrypted.exists())
                self.assertIn("saved=1", output.read_text())

    def test_independent_chrome_cannot_access_shared_cache(self):
        from unittest.mock import patch
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.root / "output"),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "chrome", "GITHUB_REPOSITORY": "autoactions/github-actions",
               "ATTEMPT_ID": "fixture", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}
        with patch.dict(os.environ, env):
            for mode in ("independent", "unknown", ""):
                with patch.dict(os.environ, {"SESSION_BROWSER_PROFILE_MODE": mode}):
                    for operation in ("prepare", "restore", "save"):
                        with self.assertRaises(ValueError):
                            cache.session_cache(operation)
            self.assertFalse((self.root / "session-browser-cache").exists())
            self.assertFalse((self.root / "session-rca").exists())

    def test_chrome_uses_same_namespace_and_requires_actual_stop(self):
        from unittest.mock import patch
        output = self.root / "output"
        env = {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
               "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
               "GITHUB_WORKFLOW": "chrome", "SESSION_BROWSER_PROFILE_MODE": "shared", "GITHUB_REPOSITORY": "autoactions/github-actions",
               "ATTEMPT_ID": "fixture", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
               "CACHE_RESTORE_OUTCOME": "success"}
        with patch.dict(os.environ, env), patch.object(cache, "chrome_version", return_value=(158, 0, 8127, 36)):
            cache.session_cache("prepare")
            self.assertIn("prefix=rca-fixed-ubuntu-chrome-aead1-", output.read_text())
            _, root, storage = cache.session_paths()
            encrypted = storage / "profile.enc"
            cache.save_closed_profile(self.profile, encrypted, self.scope, "122-1")
            cache.session_cache("restore")
            self.assertEqual((root / "browser-profile/Local State").read_bytes(), b"config")
            marker = root / "browser-profile.clean-close"
            marker.write_bytes(b"closed\n")
            marker.chmod(0o600)
            for container_absent,tunnel_stopped in ((False,True),(True,False)):
                with patch("chrome_profile_session.container_absent", return_value=container_absent), \
                     patch("chrome_profile_session.tunnel_stopped", return_value=tunnel_stopped):
                    cache.session_cache("save")
                    self.assertFalse(encrypted.exists())
            with patch("chrome_profile_session.container_absent", return_value=True), \
                 patch("chrome_profile_session.tunnel_stopped", return_value=True):
                cache.session_cache("save")
                self.assertTrue(encrypted.exists())
                self.assertIn("saved=1", output.read_text())

    def test_newer_profile_is_not_published_or_overwritten(self):
        self.save()
        before = self.destination.read_bytes()
        target = self.root / "recovered"
        with patch.object(cache, "chrome_version", return_value=(157, 0, 0, 0)):
            with self.assertRaises(ValueError):
                cache.restore_profile(self.destination, target, self.scope, cache.validate_browser_version)
        self.assertFalse(target.exists())
        self.assertEqual(self.destination.read_bytes(), before)

    def test_failed_cache_download_never_enables_save(self):
        output = self.root / "output"
        with patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(output),
                "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                "GITHUB_WORKFLOW": "ubuntu", "GITHUB_REPOSITORY": "autoactions/github-actions",
                "ATTEMPT_ID": "fixture", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                "SESSION_TAILSCALE_HOSTNAME": "session-ubuntu", "CACHE_RESTORE_OUTCOME": "failure"}):
            cache.session_cache("restore")
            self.assertFalse(output.exists())
            self.assertFalse((self.root / "session-rca").exists())

    def test_roundtrip_and_immutable_snapshot(self):
        self.save()
        before = self.destination.read_bytes()
        self.assertNotIn(b"synthetic-cookie", before)
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            self.save()
        self.assertEqual(self.destination.read_bytes(), before)
        restored = self.root / "restored"
        self.assertEqual(cache.restore_profile(self.destination, restored, self.scope), "restored")
        for name, data in self.files.items():
            if name == "Default/Cache/ordinary":
                self.assertFalse((restored / name).exists())
            else:
                self.assertEqual((restored / name).read_bytes(), data)
        self.assertEqual(restored.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(FileExistsError):
            cache.restore_profile(self.destination, restored, self.scope)

    def test_corruption_key_and_scope_do_not_publish_profile(self):
        self.save()
        restored = self.root / "restored"
        with patch.dict(os.environ, {cache.KEY_ENV: "43" * 32}):
            with self.assertRaises(subprocess.CalledProcessError):
                cache.restore_profile(self.destination, restored, self.scope)
        with self.assertRaises(subprocess.CalledProcessError):
            cache.restore_profile(self.destination, restored, cache.namespace("autoactions/github-actions", "edge"))
        data = bytearray(self.destination.read_bytes())
        data[-1] ^= 1
        self.destination.write_bytes(data)
        with self.assertRaises(subprocess.CalledProcessError):
            cache.restore_profile(self.destination, restored, self.scope)
        self.assertFalse(restored.exists())
        self.assertFalse(list(self.root.glob(".browser-restore-*")))

    def test_missing_cache_and_key(self):
        restored = self.root / "restored"
        self.assertEqual(cache.restore_profile(self.destination, restored, self.scope), "miss")
        with patch.dict(os.environ, {cache.KEY_ENV: ""}):
            with self.assertRaises(ValueError):
                cache.restore_profile(self.destination, restored, self.scope)
        self.assertFalse(restored.exists())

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
                cache.crypto("seal", compressed, sealed, self.scope, "123-1")
                restored = self.root / "restored"
                with self.assertRaises(ValueError):
                    cache.restore_profile(sealed, restored, self.scope)
                self.assertFalse(restored.exists())
                self.assertFalse((self.root / "escape").exists())


if __name__ == "__main__":
    unittest.main()
