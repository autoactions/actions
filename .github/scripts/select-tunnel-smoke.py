"""Select live Tunnel evidence only for affected, trusted main updates."""
import json
import os
import re
import subprocess
from pathlib import Path

BOTH = ("protected", "public")
# Known paths only: new/unknown files conservatively require both checks.
PROTECTED = {
    ".github/scripts/prepare-chrome-startup.sh",
    ".github/scripts/start-chrome.sh",
    ".github/scripts/start-code-server.sh",
    ".github/scripts/ubuntu_browser_gui.py",
    ".github/workflows/chrome.yml",
    ".github/workflows/code-server.yml",
    ".github/workflows/ubuntu.yml",
    "tests/test_chrome_startup_preparation.py",
    "tests/test_ubuntu_browser_gui.py",
    "tests/smoke_ubuntu_browser_gui.py",
}
PUBLIC = {
    ".github/scripts/start-openlist.sh",
    ".github/workflows/openlist.yml",
}
UNRELATED = {
# Fixed Ubuntu lifecycle, RCA bootstrap, SSH and encrypted Profile are covered by
# offline/local integration checks; the live synthetic Tunnel job does not load
# these files. Keep shared Tunnel/admission code fail-closed above.
    ".github/scripts/session_idle.py",
    ".github/scripts/session_browser_cache.py",
    ".github/scripts/session-browser-cache-crypto.mjs",
    ".github/scripts/session_rca.py",
    ".github/scripts/ubuntu-ssh.sh",
    "tests/test_session_idle.py",
    "tests/test_session_browser_cache.py",
    "tests/test_session_rca.py",
    "README.md",
    ".github/scripts/openlist-db-config.py",
    ".github/scripts/test-openlist-mysql.sh",
    ".github/scripts/test-openlist-postgres.sh",
    ".github/workflows/openlist-admin-reset.yml",
    ".github/scripts/download-network.sh",
    ".github/scripts/artifact_inputs.py",
    ".github/scripts/artifact_destination.py",
    "tests/smoke_download_dns_rebind.py",
    "tests/test_artifact_inputs.py",
    "tests/test_artifact_destination.py",
    # One-shot artifact Tasks do not participate in Session Tunnel startup.
    ".github/scripts/artifact-task-runner.sh",
    ".github/scripts/artifact_create.py",
    ".github/scripts/artifact_task.py",
    ".github/scripts/artifact_upload.py",
    ".github/scripts/cloud_download.py",
    ".github/scripts/cloud_transfer.py",
    ".github/scripts/openlist_api.py",
    ".github/scripts/media_download.py",
    ".github/scripts/web_screenshot.py",
    ".github/workflows/cloud-download.yml",
    ".github/workflows/cloud-transfer.yml",
    ".github/workflows/feishu-export.yml",
    ".github/workflows/media-download.yml",
    ".github/workflows/web-screenshot.yml",
    "tests/smoke_cloud_download_magnet.py",
    "tests/test_artifact_task.py",
    "tests/test_artifact_upload.py",
    "tests/test_cloud_download.py",
    "tests/test_cloud_native_submission.py",
    "tests/test_cloud_transfer.py",
    "tests/test_openlist_api.py",
    "tests/test_feishu_export.py",
    "tests/test_media_download.py",
    "tests/test_web_screenshot.py",
    ".github/scripts/feishu_export/__init__.py",
    ".github/scripts/feishu_export/assets.py",
    ".github/scripts/feishu_export/client_vars.py",
    ".github/scripts/feishu_export/convert/__init__.py",
    ".github/scripts/feishu_export/convert/adapter.py",
    ".github/scripts/feishu_export/convert/apool.py",
    ".github/scripts/feishu_export/convert/diagram.py",
    ".github/scripts/feishu_export/convert/fs_doc_adapter.py",
    ".github/scripts/feishu_export/convert/layout.py",
    ".github/scripts/feishu_export/convert/markdown.py",
    ".github/scripts/feishu_export/convert/palette.py",
    ".github/scripts/feishu_export/exporter.py",
    "tests/test_download_network_cleanup.py",
    ".github/scripts/windows-rdp-handoff.ps1",
    ".github/scripts/windows-rdp.ps1",
    ".github/scripts/windows-ssh.ps1",
    ".github/scripts/session-cli-windows.ps1",
    ".github/scripts/windows_cf_cache.py",
    ".github/workflows/windows.yml",
    "tests/test_windows_cf_cache.py",
    "tests/fixtures/test-ca.pem",
    ".github/workflows/verify-action.yml",
}


def select_paths(paths):
    selected = set()
    for path in paths:
        if path in PROTECTED:
            selected.add("protected")
        elif path in PUBLIC:
            selected.add("public")
        elif path not in UNRELATED:
            return BOTH
    return tuple(mode for mode in BOTH if mode in selected)


def trusted_run(response, sha, repository):
    if not isinstance(response, dict) or response.get("total_count") != 1:
        return False
    runs = response.get("workflow_runs")
    if not isinstance(runs, list) or len(runs) != 1 or not isinstance(runs[0], dict):
        return False
    run = runs[0]
    repo = run.get("repository")
    head = run.get("head_repository")
    attempt = run.get("run_attempt")
    return (run.get("head_sha") == sha and run.get("head_branch") == "main"
            and run.get("event") == "push" and run.get("path") == ".github/workflows/ci.yml"
            and isinstance(repo, dict) and repo.get("full_name") == repository
            and isinstance(head, dict) and head.get("full_name") == repository
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and type(attempt) is int and attempt > 0)


def run_command(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=20)


def select(env, run=run_command):
    if env.get("GITHUB_EVENT_NAME") != "push" or env.get("GITHUB_REF") != "refs/heads/main":
        return (), "not-main"
    before, current = env.get("BEFORE_SHA", ""), env.get("GITHUB_SHA", "")
    repo = env.get("GITHUB_REPOSITORY", "")
    try:
        if not all(re.fullmatch(r"[0-9a-f]{40}", sha) and sha != "0" * 40
                   for sha in (before, current)) or before == current:
            raise ValueError("sha")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("repository")
        if run("git", "rev-parse", "HEAD").decode().strip() != current:
            raise ValueError("checkout")
        run("git", "merge-base", "--is-ancestor", before, current)
        paths = run("git", "diff", "--no-renames", "--name-only", "-z", before, current)
        if paths and not paths.endswith(b"\0"):
            raise ValueError("diff")
        selected = select_paths(paths.decode().split("\0")[:-1])
        if selected == BOTH:
            return BOTH, "shared-or-unknown-change"
        response = json.loads(run("gh", "api", "--method", "GET",
            "repos/" + repo + "/actions/workflows/ci.yml/runs",
            "-f", "branch=main", "-f", "event=push", "-f", "head_sha=" + before,
            "-f", "per_page=100"))
        if not trusted_run(response, before, repo):
            raise ValueError("predecessor")
        return selected, "trusted-preceding-main"
    except (ValueError, OSError, subprocess.SubprocessError, TypeError):
        return BOTH, "untrusted-preceding-main"


if __name__ == "__main__":
    modes, reason = select(os.environ)
    print("Live Tunnel scope:", reason, ",".join(modes) or "none")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write("tunnel_modes=" + json.dumps(modes, separators=(",", ":")) + "\n")
