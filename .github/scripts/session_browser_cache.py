"""Archive only an independent, normally closed Session browser Profile.

The Session lifecycle owner must first freeze admissions, gracefully close
Chrome and verify cleanup. A successful archive is not proof of that boundary.
Cache callers store only the final authenticated ciphertext file.
"""
import os
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile

KEY_ENV = "SESSION_BROWSER_CACHE_KEY"
CRYPTO = Path(__file__).with_name("session-browser-cache-crypto.mjs")


def namespace(repository, browser):
    if browser not in ("chrome", "edge"):
        raise ValueError("unsupported browser")
    # Actual execution repository, not the source or current physical Run.
    return f"{repository}|fixed-ubuntu|{browser}"


def private_directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("untrusted profile directory")


def key():
    value = os.environ.get(KEY_ENV, "")
    if len(value) != 64 or any(c not in "0123456789abcdefABCDEF" for c in value):
        raise ValueError("browser cache key unavailable")
    return value


def crypto(mode, source, destination, scope, generation=""):
    # Keep the key out of argv, ordinary subprocesses and diagnostics.
    subprocess.run(["node", str(CRYPTO), mode, str(source), str(destination),
                    scope, generation], env={KEY_ENV: key(), "PATH": os.defpath
                    + ":/usr/local/bin"}, check=True)


def zstd(source, destination, decompress=False):
    child_env = {k: v for k, v in os.environ.items() if k != KEY_ENV}
    args = ["zstd", "-q", "-d" if decompress else "-3",
            str(source), "-o", str(destination)]
    subprocess.run(args, env=child_env, check=True)


def profile_member(member, profile):
    parts = member.name.split("/")
    # Only known regenerated browser data. Do not exclude website CacheStorage
    # or arbitrary nested directories named Cache.
    if len(parts) == 2 and parts[1] in (
            "SingletonCookie", "SingletonSocket", "DevToolsActivePort"):
        return None
    if (len(parts) == 3 and (parts[1] == "Default" or parts[1].startswith("Profile "))
            and parts[2] in ("Cache", "Code Cache", "GPUCache")):
        return None
    path = profile.joinpath(*parts[1:])
    info = path.lstat()
    if (info.st_uid != os.getuid() or not (member.isdir() or member.isreg())
            or (member.isreg() and info.st_nlink != 1)):
        raise ValueError("unsupported profile member")
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    member.mode = 0o700 if member.isdir() else 0o600
    return member


def save_closed_profile(profile, destination, scope, generation):
    """Seal a complete Profile after trusted lifecycle cleanup."""
    profile, destination = Path(profile), Path(destination)
    key()
    private_directory(profile.parent)
    private_directory(profile)
    private_directory(destination.parent)
    if os.path.lexists(profile / "SingletonLock"):
        raise ValueError("browser profile still locked")
    if os.path.lexists(destination):
        raise FileExistsError("snapshot destination exists")
    # Plaintext staging is outside the Cache path; never publish a partial
    # archive or overwrite a prior successful encrypted snapshot.
    with tempfile.TemporaryDirectory(prefix=".browser-snapshot-", dir=profile.parent) as work:
        work = Path(work)
        raw, compressed, sealed = (work / name for name in ("profile.tar", "profile.tar.zst", "profile.enc"))
        with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT, dereference=False) as archive:
            archive.add(profile, arcname="profile", filter=lambda m: profile_member(m, profile))
        zstd(raw, compressed)
        crypto("seal", compressed, sealed, scope, generation)
        os.link(sealed, destination)


def validate_archive(archive):
    seen = set()
    root = False
    for member in archive.getmembers():
        parts = member.name.split("/")
        if (not parts or parts[0] != "profile" or
                any(part in ("", ".", "..") for part in parts) or
                member.name in seen or not (member.isdir() or member.isreg())):
            raise ValueError("invalid profile archive member")
        if len(parts) == 1:
            if not member.isdir():
                raise ValueError("invalid profile archive root")
            root = True
        if len(parts) == 2 and parts[1] in (
                "SingletonLock", "SingletonCookie", "SingletonSocket", "DevToolsActivePort"):
            raise ValueError("invalid profile archive runtime state")
        seen.add(member.name)
    if not root:
        raise ValueError("missing profile archive root")


def restore_profile(source, destination, scope):
    """Authenticate first, validate the complete tar, then publish one directory."""
    source, destination = Path(source), Path(destination)
    key()
    private_directory(destination.parent)
    if os.path.lexists(destination):
        raise FileExistsError("profile destination exists")
    if not os.path.lexists(source):
        return "miss"
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise ValueError("untrusted browser cache input")
    with tempfile.TemporaryDirectory(prefix=".browser-restore-", dir=destination.parent) as work:
        work = Path(work)
        compressed, raw = work / "profile.tar.zst", work / "profile.tar"
        crypto("open", source, compressed, scope)
        zstd(compressed, raw, decompress=True)
        with tarfile.open(raw, "r:") as archive:
            validate_archive(archive)
            archive.extractall(work, filter="data")
        recovered = work / "profile"
        recovered.chmod(0o700)
        private_directory(recovered)
        if os.path.lexists(destination):
            raise FileExistsError("profile destination appeared")
        recovered.rename(destination)
    return "restored"
