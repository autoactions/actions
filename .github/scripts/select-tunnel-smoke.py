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
    ".github/scripts/session_idle.py",
    ".github/scripts/session_browser_cache.py",
    ".github/scripts/session-browser-cache-crypto.mjs",
    ".github/scripts/session_rca.py",
    ".github/scripts/ubuntu-ssh.sh",
    ".github/workflows/chrome.yml",
    ".github/workflows/code-server.yml",
    ".github/workflows/ubuntu.yml",
    "tests/test_chrome_startup_preparation.py",
    "tests/test_ubuntu_browser_gui.py",
    "tests/smoke_ubuntu_browser_gui.py",
    "tests/test_session_idle.py",
    "tests/test_session_browser_cache.py",
    "tests/test_session_rca.py",
}
PUBLIC = {
    ".github/scripts/start-openlist.sh",
    ".github/workflows/openlist.yml",
}
UNRELATED = {
    "README.md",
    ".github/scripts/openlist-db-config.py",
    ".github/scripts/test-openlist-mysql.sh",
    ".github/scripts/test-openlist-postgres.sh",
    ".github/workflows/openlist-admin-reset.yml",
    ".github/scripts/download-network.sh",
    ".github/scripts/download-runner.sh",
    ".github/scripts/download_aria2_readonly.py",
    ".github/scripts/download_batch.py",
    ".github/scripts/download_destination.py",
    ".github/scripts/download_manifest.py",
    ".github/scripts/download_receive.py",
    ".github/scripts/download_source.py",
    ".github/scripts/download_upload.py",
    ".github/workflows/download.yml",
    "tests/smoke_download_aria2_network.py",
    "tests/smoke_download_dns_rebind.py",
    "tests/test_download_aria2_readonly.py",
    "tests/test_download_batch.py",
    "tests/test_download_destination.py",
    "tests/test_download_manifest.py",
    "tests/test_download_network_cleanup.py",
    "tests/test_download_receive.py",
    "tests/test_download_runner.py",
    "tests/test_download_source.py",
    "tests/test_download_upload.py",
    "tests/test_download_workflow.py",
    ".github/scripts/drop_envelope.mjs",
    ".github/scripts/drop_receipt.mjs",
    ".github/scripts/drop_result.py",
    ".github/scripts/drop_runner.mjs",
    ".github/scripts/drop_static.py",
    ".github/workflows/drop.yml",
    "tests/drop_envelope.test.mjs",
    "tests/drop_receipt.test.mjs",
    "tests/drop_runner.test.mjs",
    "tests/test_drop_result.py",
    "tests/test_drop_static.py",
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
