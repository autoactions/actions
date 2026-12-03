"""Optional Windows cf cache, verified against independently reproduced bytes."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

# Actual seed and two independent cold installs: 47025857364 / 47027889109.
# This is a source-controlled expectation, not a manifest supplied by the cache.
EXPECTED_DIGEST = "2be0d04c545553ee6bc59dcd23847d4cec0ca69c8022c236e4d92be33d34822b"


def exists(path):
    return os.path.lexists(path)


def content_digest(root):
    if not root.is_dir():
        raise ValueError("missing cache directory")
    digest = hashlib.sha256()
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            raise ValueError("cache contains a link")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("cache contains a non-regular file")
        digest.update(path.relative_to(root).as_posix().encode())
        # Preserve the digest encoding of the independently measured manifest.
        digest.update(b"\\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def verified(path):
    try:
        return content_digest(path) == EXPECTED_DIGEST
    except (OSError, ValueError):
        return False


def output(key, value):
    if target := os.environ.get("GITHUB_OUTPUT"):
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(f"{key}={value}\n")


def prepare(prefix, stage):
    if (os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("RUNNER_ARCH") != "X64" or exists(prefix) or exists(stage)
            or shutil.which("cf")):
        return
    try:
        node = subprocess.check_output(["node.exe", "--version"], text=True, timeout=5).strip()
        if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", node):
            output("enabled", "1")
            output("key", f"cf-installed-windows-x64-{node}-{EXPECTED_DIGEST}")
    except (OSError, subprocess.SubprocessError):
        print("Optional cf cache identity unavailable")


def use(prefix, stage, version):
    if exists(prefix) or not verified(stage):
        print("Optional cf cache miss or digest mismatch; using cold install")
        return False
    try:
        package = json.loads((stage / "node_modules/cf/package.json").read_text(encoding="utf-8"))
        if package.get("version") != version:
            return False
        # Same parent/volume; no executable is made available until validated.
        stage.rename(prefix)
        return True
    except (OSError, ValueError):
        print("Optional cf cache could not be adopted; using cold install")
        return False


def stage_cache(prefix, stage):
    if exists(stage) or not verified(prefix):
        print("Optional cf cache not saved: absent or different installed bytes")
        return
    try:
        shutil.copytree(prefix, stage)
    except OSError:
        print("Optional cf cache staging unavailable")
        return
    output("ready", "1")


def main():
    root = Path.home() / ".session-actions"
    prefix, stage = root / "npm", root / "cf-cache"
    if sys.argv[1:] == ["prepare"]:
        prepare(prefix, stage)
    elif len(sys.argv) == 3 and sys.argv[1] == "use":
        return 0 if use(prefix, stage, sys.argv[2]) else 1
    elif sys.argv[1:] == ["stage"]:
        stage_cache(prefix, stage)
    else:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
