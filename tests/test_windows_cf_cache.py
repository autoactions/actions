"""Cache content is only executable after an independent digest and version check."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("windows_cf_cache", ROOT / ".github/scripts/windows_cf_cache.py")
cache = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cache)


class WindowsCfCache(unittest.TestCase):
    def fixture(self, root):
        package = root / "node_modules/cf"
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"version":"1.0.0-rc.1"}', encoding="utf-8")
        (root / "cf.cmd").write_text("test-fixture", encoding="utf-8")
        return cache.content_digest(root)

    def test_verified_stage_is_adopted_only_once(self):
        with tempfile.TemporaryDirectory() as temp:
            prefix = Path(temp) / "npm"
            stage = Path(temp) / "cf-cache"
            expected = self.fixture(prefix)
            with patch.object(cache, "EXPECTED_DIGEST", expected), patch.object(cache, "output") as out:
                cache.stage_cache(prefix, stage)
                out.assert_called_once_with("ready", "1")
                self.assertFalse(cache.use(prefix, stage, "1.0.0-rc.1"))  # no overwrite
                prefix.rename(Path(temp) / "old")
                self.assertFalse(cache.use(prefix, stage, "wrong-version"))
                self.assertTrue(cache.use(prefix, stage, "1.0.0-rc.1"))
                self.assertTrue((prefix / "cf.cmd").is_file())
                self.assertFalse(stage.exists())

    def test_tampered_or_extra_file_never_adopted_or_saved(self):
        with tempfile.TemporaryDirectory() as temp:
            prefix = Path(temp) / "npm"
            stage = Path(temp) / "cf-cache"
            expected = self.fixture(stage)
            (stage / "cf.cmd").write_text("modified", encoding="utf-8")
            with patch.object(cache, "EXPECTED_DIGEST", expected):
                self.assertFalse(cache.use(prefix, stage, "1.0.0-rc.1"))
                self.assertFalse(prefix.exists())
                (stage / "cf.cmd").write_text("test-fixture", encoding="utf-8")
                (stage / "extra.cmd").write_text("unexpected", encoding="utf-8")
                self.assertFalse(cache.use(prefix, stage, "1.0.0-rc.1"))
                stage.rename(prefix)
                with patch.object(cache, "output") as out:
                    cache.stage_cache(prefix, stage)
                    out.assert_not_called()
                self.assertFalse(stage.exists())

    def test_workflow_cache_scope_and_order(self):
        workflow = (ROOT / ".github/workflows/windows.yml").read_text()
        claim = workflow.index("session_action.py claim")
        restore = workflow.index("actions/cache/restore")
        launch = workflow.index("session_cli_prepare.py start")
        wait = workflow.index("session_cli_prepare.py wait")
        save = workflow.index("actions/cache/save")
        auth = workflow.index("secrets.GH_TOKEN")
        self.assertTrue(claim < restore < launch < wait < save < auth)
        self.assertEqual(workflow.count("path: ~/.session-actions/cf-cache"), 2)
        self.assertNotIn("restore-keys:", workflow)
        self.assertIn("steps.cli_prepare.outputs.safe_to_activate", workflow[wait:save])
