"""Spec #162: synthetic config and post-Claim isolation contracts."""
import hashlib
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("session_rclone", ROOT / ".github/scripts/session_rclone.py")
rclone = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rclone)


class RcloneTests(unittest.TestCase):
    def test_only_approved_post_claim_steps_reference_secret(self):
        consumers = set()
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            source = path.read_text()
            if "secrets.RCLONE_CONFIG" not in source:
                continue
            consumers.add(path.stem)
            self.assertEqual(source.count("secrets.RCLONE_CONFIG"), 1)
            self.assertLess(source.index("github_action.py claim"), source.index("secrets.RCLONE_CONFIG"))
            if path.stem in {"ubuntu", "windows", "code-server"}:
                self.assertLess(source.index("session_cli_prepare.py wait"), source.index("secrets.RCLONE_CONFIG"))
                self.assertIn("steps.cli_prepare.outputs.safe_to_activate", source)
            elif path.stem == "notion-backup":
                self.assertLess(source.index("notion_backup.py collect"), source.index("secrets.RCLONE_CONFIG"))
                self.assertLess(source.index("secrets.RCLONE_CONFIG"), source.index("notion_backup.py publish"))
            elif path.stem == "file-archive":
                self.assertLess(source.index("file_handoff.py validate"), source.index("secrets.RCLONE_CONFIG"))
                self.assertLess(source.index("github_action.py configuration"), source.index("secrets.RCLONE_CONFIG"))
            else:
                self.assertIn(path.stem, {"media-download", "feishu-export", "web-screenshot"})
                self.assertLess(source.index("artifact_task.py validate"), source.index("secrets.RCLONE_CONFIG"))
        self.assertEqual(consumers, {"ubuntu", "windows", "code-server",
                                     "media-download", "feishu-export", "web-screenshot", "notion-backup", "file-archive"})
        code = (ROOT / ".github/workflows/code-server.yml").read_text()
        self.assertIn("start-rclone", code)
        self.assertNotIn("secrets.GH_TOKEN", code)
        self.assertNotIn("secrets.CLOUDFLARE_API_TOKEN", code)

    def test_archive_integrity_and_exact_member(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "archive.zip"
            (root / "out").mkdir()
            target = root / "out" / "binary"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr(f"rclone-v{rclone.VERSION}-linux-amd64/rclone", b"fixture")
                zipped.writestr("../escape", b"unsafe")
            with self.assertRaises(ValueError):
                rclone.verified_binary(archive, target, "linux")
            self.assertFalse(target.exists())
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            with patch.dict(rclone.DIGESTS, linux=digest):
                with self.assertRaises(ValueError):
                    rclone.verified_binary(archive, target, "linux")
                self.assertFalse(target.exists())
                with patch.dict(rclone.BINARY_DIGESTS, linux=hashlib.sha256(b"fixture").hexdigest()):
                    rclone.verified_binary(archive, target, "linux")
                    self.assertTrue(rclone.binary_matches(target, "linux"))
            self.assertFalse((root / "escape").exists())

    @unittest.skipUnless(os.name == "posix", "Linux config permissions")
    def test_config_permissions_and_failure_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "rclone"
            binary.write_text("#!/bin/sh\nprintf 'fixture:\\n'\n")
            binary.chmod(0o700)
            config = root / "auth" / "rclone" / "rclone.conf"
            content = "[fixture]\ntype = local\n"
            with patch.object(rclone, "paths", return_value=(binary, config)), \
                 patch.dict(rclone.BINARY_DIGESTS, linux=hashlib.sha256(binary.read_bytes()).hexdigest()):
                with patch.dict(os.environ, RCLONE_CONFIG_CONTENT=content):
                    self.assertEqual(rclone.activate(), 0)
                    self.assertNotIn("RCLONE_CONFIG_CONTENT", os.environ)
                self.assertEqual(config.read_text(), content)
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
                self.assertEqual(config.parent.stat().st_mode & 0o777, 0o700)
                with patch.dict(os.environ, RCLONE_CONFIG_CONTENT=""):
                    self.assertEqual(rclone.activate(), 1)
                self.assertFalse(config.exists())

    def test_invalid_existing_binary_never_receives_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / ("rclone.exe" if rclone.WINDOWS else "rclone")
            binary.write_bytes(b"untrusted executable")
            config = root / "auth" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("stale")
            with patch.object(rclone, "paths", return_value=(binary, config)), \
                 patch.dict(os.environ, RCLONE_CONFIG_CONTENT="synthetic-secret"), \
                 patch.object(rclone.subprocess, "run") as execute:
                self.assertEqual(rclone.activate(), 1)
                execute.assert_not_called()
            self.assertFalse(config.exists())

    def test_verified_binary_reused_without_download(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "rclone"
            binary.write_bytes(b"verified fixture")
            with patch.object(rclone, "paths", return_value=(binary, root / "config")), \
                 patch.dict(rclone.BINARY_DIGESTS, {rclone.platform_name(): hashlib.sha256(binary.read_bytes()).hexdigest()}), \
                 patch.object(rclone, "verify_version") as version, \
                 patch.object(rclone.urllib.request, "urlopen") as download:
                rclone.install()
                version.assert_called_once_with(binary)
                download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
