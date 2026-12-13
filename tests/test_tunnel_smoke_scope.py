"""Behavior of the real CI scope decision, including conservative recovery."""
import importlib.util
import json
import subprocess
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/select-tunnel-smoke.py"
spec = importlib.util.spec_from_file_location("tunnel_scope", SCRIPT)
scope = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scope)
BEFORE, HEAD = "a" * 40, "b" * 40
REPO = "owner/repo"
ENV = {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
       "BEFORE_SHA": BEFORE, "GITHUB_SHA": HEAD, "GITHUB_REPOSITORY": REPO}


def receipt(**changes):
    run = dict(head_sha=BEFORE, head_branch="main", event="push",
               path=".github/workflows/ci.yml", status="completed", conclusion="success",
               repository={"full_name": REPO}, head_repository={"full_name": REPO},
               run_attempt=1)
    run.update(changes)
    return {"total_count": 1, "workflow_runs": [run]}


class ScopeTests(unittest.TestCase):
    def choose(self, paths, response=None, fail=None, env=None):
        def run(*args):
            if args[:2] == fail:
                raise subprocess.CalledProcessError(1, args)
            if args[:2] == ("git", "rev-parse"):
                return (HEAD + "\n").encode()
            if args[:2] == ("git", "merge-base"):
                return b""
            if args[:2] == ("git", "diff"):
                self.assertIn("--no-renames", args)
                return b"".join(p.encode() + b"\0" for p in paths)
            self.assertEqual(args[:3], ("gh", "api", "--method"))
            self.assertIn("head_sha=" + BEFORE, args)
            return json.dumps(receipt() if response is None else response).encode()
        return scope.select(ENV if env is None else env, run)[0]

    def test_pr_never_calls_provider_or_git(self):
        def unexpected(*args):
            self.fail("PR contacted scope dependencies")
        self.assertEqual(scope.select(dict(ENV, GITHUB_EVENT_NAME="pull_request"), unexpected)[0], ())

    def test_known_unrelated_and_affected_paths(self):
        self.assertEqual(self.choose(["README.md", ".github/scripts/artifact_inputs.py"]), ())
        self.assertEqual(self.choose([".github/workflows/chrome.yml"]), ("protected",))
        self.assertEqual(self.choose([".github/workflows/openlist.yml"]), ("public",))
        self.assertEqual(self.choose([".github/workflows/chrome.yml", ".github/workflows/openlist.yml"]), scope.BOTH)
        self.assertEqual(self.choose([".github/scripts/openlist-db-config.py"]), ())

    def test_fixed_ubuntu_lifecycle_and_profile_do_not_start_live_tunnel(self):
        # These paths are exercised offline/by local service smoke, not by the
        # synthetic public or protected Cloudflare provisioning tests.
        lifecycle = (
            ".github/scripts/session_idle.py",
            ".github/scripts/session_browser_cache.py",
            ".github/scripts/session-browser-cache-crypto.mjs",
            ".github/scripts/session_rca.py",
            ".github/scripts/ubuntu-ssh.sh",
            "tests/test_session_idle.py",
            "tests/test_session_browser_cache.py",
            "tests/test_session_rca.py",
        )
        self.assertEqual(self.choose(lifecycle), ())
        self.assertEqual(self.choose([lifecycle[0], ".github/workflows/chrome.yml"]),
                         ("protected",))
        self.assertEqual(self.choose([lifecycle[1], ".github/workflows/openlist.yml"]),
                         ("public",))
        # A genuinely shared startup/admission change still demands both modes.
        self.assertEqual(self.choose([lifecycle[0], ".github/scripts/session_action.py"]),
                         scope.BOTH)

    def test_artifact_tasks_do_not_trigger_session_tunnel(self):
        # Replay the actual Feishu-only change, and representative other Tasks.
        feishu = [
            ".github/scripts/feishu_export/convert/adapter.py",
            ".github/scripts/feishu_export/convert/fs_doc_adapter.py",
            ".github/scripts/feishu_export/convert/markdown.py",
            ".github/scripts/feishu_export/exporter.py",
            "tests/test_feishu_export.py",
        ]
        tasks = feishu + [
            ".github/workflows/feishu-export.yml",
            ".github/scripts/artifact-task-runner.sh",
            ".github/scripts/artifact_task.py",
            ".github/scripts/artifact_upload.py",
            ".github/scripts/media_download.py",
            ".github/scripts/web_screenshot.py",
            ".github/scripts/cloud_download.py",
            ".github/scripts/cloud_transfer.py",
            ".github/scripts/openlist_api.py",
            ".github/workflows/cloud-download.yml",
            ".github/workflows/cloud-transfer.yml",
            "tests/test_cloud_download.py",
            "tests/test_cloud_native_submission.py",
            "tests/test_cloud_transfer.py",
        ]
        self.assertEqual(self.choose(feishu), ())
        for path in tasks:
            with self.subTest(path=path):
                self.assertEqual(self.choose([path]), ())
        self.assertEqual(self.choose(tasks + [".github/scripts/start-openlist.sh"]), ("public",))
        self.assertEqual(self.choose(tasks + [".github/workflows/chrome.yml"]), ("protected",))
        self.assertEqual(self.choose(tasks + [".github/scripts/session_action.py"]), scope.BOTH)
        self.assertEqual(self.choose(tasks + [".github/scripts/feishu_export/future.py"]), scope.BOTH)
        self.assertEqual(self.choose(tasks, receipt(conclusion="failure")), scope.BOTH)

    def test_shared_first_contract_and_unknown_paths(self):
        for path in (".github/workflows/ci.yml", ".github/scripts/select-tunnel-smoke.py",
                     ".github/scripts/start-tunnel.sh", ".github/scripts/session_action.py",
                     ".github/scripts/tunnel-diagnostics.py", "tests/test_tunnel_retry.py",
                     ".github/scripts/future.py"):
            with self.subTest(path=path):
                self.assertEqual(self.choose([path]), scope.BOTH)

    def test_untrusted_predecessor_never_skips(self):
        for change in ({"conclusion": "failure"}, {"conclusion": "cancelled"},
                       {"status": "in_progress"}, {"head_sha": HEAD},
                       {"event": "pull_request"}, {"head_branch": "other"},
                       {"path": ".github/workflows/other.yml"},
                       {"repository": {"full_name": "other/repo"}},
                       {"head_repository": {"full_name": "other/repo"}},
                       {"run_attempt": 0}):
            with self.subTest(change=change):
                self.assertEqual(self.choose(["README.md"], receipt(**change)), scope.BOTH)
        for response in ({}, {"total_count": 0, "workflow_runs": []},
                         {"total_count": 2, "workflow_runs": receipt()["workflow_runs"]},
                         {"total_count": 1, "workflow_runs": []}, "invalid"):
            self.assertEqual(self.choose(["README.md"], response), scope.BOTH)
        for step in (("git", "rev-parse"), ("git", "merge-base"), ("git", "diff"), ("gh", "api")):
            self.assertEqual(self.choose(["README.md"], fail=step), scope.BOTH)
        for before in ("", "0"*40, HEAD, "invalid"):
            self.assertEqual(self.choose(["README.md"], env=dict(ENV, BEFORE_SHA=before)), scope.BOTH)

    def test_real_git_rename_and_deletion_cover_old_and_new_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", "-C", tmp, *args], stderr=subprocess.DEVNULL)
            git("init")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "user.name", "fixture")
            for path in (".github/workflows/chrome.yml", ".github/workflows/openlist.yml"):
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(path)
            git("add", ".")
            git("commit", "-m", "before")
            before = git("rev-parse", "HEAD").decode().strip()
            git("mv", ".github/workflows/chrome.yml", "README.md")
            git("rm", ".github/workflows/openlist.yml")
            git("commit", "-m", "after")
            head = git("rev-parse", "HEAD").decode().strip()
            def run(*args):
                self.assertEqual(args[0], "git")  # both selected, no API query
                return git(*args[1:])
            self.assertEqual(scope.select(dict(ENV, BEFORE_SHA=before, GITHUB_SHA=head), run)[0], scope.BOTH)
