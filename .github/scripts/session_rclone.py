"""Pinned optional rclone CLI and private Session config; never logs config data."""
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

VERSION = "1.75.2"
# Official rclone/rclone v1.75.2 Release asset SHA-256, pinned in source.
DIGESTS = {
    "linux": "349ac8fba6ff65d6247043f1750cdcb518ec5d500ef91463a10d37c0ccdf3702",
    "windows": "8a9db2bad1dc79a65b3348fd857069598e2aab7cf4d118b77b1df23055aff818",
}
# Executable SHA-256 extracted from the independently verified Release archives.
BINARY_DIGESTS = {
    "linux": "ed7ab1f17876bb006c3df3949a3044959671afd9112362dacaa5dd1647735bc1",
    "windows": "41eab3e118d264920b62c3327966c5ece0dc4dd715ee617d9e30450d8ead95a4",
}
MAX_BYTES = 128 * 1024 * 1024
WINDOWS = os.name == "nt"


def paths():
    home = Path.home()
    if WINDOWS:
        root = home / ".session-actions"
        return root / "rclone" / "rclone.exe", root / "auth" / "rclone.conf"
    return (home / ".local" / "session-actions" / "rclone" / "rclone",
            home / ".config" / "session-actions" / "rclone" / "rclone.conf")


def binary_matches(binary, system):
    try:
        if binary.is_symlink() or not binary.is_file() or not 0 < binary.stat().st_size <= MAX_BYTES:
            return False
        with binary.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == BINARY_DIGESTS[system]
    except OSError:
        return False


def platform_name():
    if platform.machine().lower() not in ("amd64", "x86_64"):
        raise ValueError("unsupported architecture")
    return "windows" if WINDOWS else "linux"


def verify_version(binary):
    result = subprocess.run([str(binary), "version"], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=5, check=True, text=True)
    if result.stdout.splitlines()[0] != f"rclone v{VERSION}":
        raise ValueError("binary version")


def verified_binary(archive, target, system):
    stem = f"rclone-v{VERSION}-{system}-amd64"
    name = "rclone.exe" if system == "windows" else "rclone"
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != DIGESTS[system]:
        raise ValueError("archive integrity")
    with zipfile.ZipFile(archive) as zipped:
        info = zipped.getinfo(f"{stem}/{name}")
        if not 0 < info.file_size <= MAX_BYTES:
            raise ValueError("binary size")
        # Extract only the exact expected member, never archive paths.
        with zipped.open(info) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
    target.chmod(0o700)
    if not binary_matches(target, system):
        target.unlink(missing_ok=True)
        raise ValueError("binary integrity")


def install():
    system = platform_name()
    binary, _ = paths()
    if binary_matches(binary, system):
        verify_version(binary)
        print("Verified existing rclone CLI reused")
        return
    binary.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=binary.parent) as temporary:
        folder = Path(temporary)
        archive = folder / "rclone.zip"
        stem = f"rclone-v{VERSION}-{system}-amd64"
        url = f"https://github.com/rclone/rclone/releases/download/v{VERSION}/{stem}.zip"
        deadline = time.monotonic() + 45
        with urllib.request.urlopen(url, timeout=10) as response, archive.open("xb") as output:
            size = 0
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("download budget")
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("archive size")
                output.write(chunk)
        candidate = folder / binary.name
        verified_binary(archive, candidate, system)
        verify_version(candidate)
        candidate.replace(binary)
    print("Pinned rclone CLI installed")


def activate():
    binary, config = paths()
    content = os.environ.pop("RCLONE_CONFIG_CONTENT", "")
    config.unlink(missing_ok=True)
    # A safe installer exit does not establish trusted executable bytes.
    if not content or not binary_matches(binary, platform_name()):
        print("Optional rclone configuration unavailable")
        return 1
    # Windows auth directory must already be ACL-protected by the caller.
    if not WINDOWS:
        config.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        config.parent.parent.chmod(0o700)
        config.parent.mkdir(mode=0o700, exist_ok=True)
        config.parent.chmod(0o700)
    try:
        fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(content.encode("utf-8"))
        if not WINDOWS:
            config.chmod(0o600)
        child_env = dict(os.environ)
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "CLOUDFLARE_API_TOKEN",
                    "CLOUDFLARE_ACCOUNT_ID", "RCLONE_CONFIG", "RCLONE_CONFIG_CONTENT"):
            child_env.pop(key, None)
        result = subprocess.run([str(binary), "listremotes", "--config", str(config)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=child_env,
                                timeout=5, check=True)
        if not any(line.endswith(b":") for line in result.stdout.splitlines()):
            raise ValueError("no configured remote")
    except Exception:
        config.unlink(missing_ok=True)
        raise
    print("Optional rclone configuration ready")
    return 0


def main():
    started = time.monotonic()
    try:
        if sys.argv[1:] == ["install"]:
            install()
            return 0
        if sys.argv[1:] == ["activate"]:
            return activate()
        if sys.argv[1:] == ["verify"]:
            return 0 if binary_matches(paths()[0], platform_name()) else 1
        return 2
    except Exception:
        print("Optional rclone operation unavailable")
        return 1
    finally:
        print(f"Optional rclone operation: {time.monotonic() - started:.1f}s")


if __name__ == "__main__":
    sys.exit(main())
