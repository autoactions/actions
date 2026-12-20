"""Archive only an independent, normally closed Session browser Profile.

The Session lifecycle owner must first freeze admissions, gracefully close
Chrome and verify cleanup. A successful archive is not proof of that boundary.
Cache callers store only the final authenticated ciphertext file.
"""
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import tarfile
import tempfile
import urllib.parse
import urllib.request

KEY_ENV = "SESSION_CACHE_KEY"
CRYPTO = Path(__file__).with_name("session-browser-cache-crypto.mjs")


def namespace(repository, browser):
    if browser not in ("chrome", "edge"):
        raise ValueError("unsupported browser")
    # Cache scope stays tied to the original repository identity across physical Runs.
    return f"{repository}|fixed-ubuntu|{browser}"


def fixed_chrome_scope():
    # Preserve the authenticated namespace after the execution repository rename.
    return namespace("autoactions/github-actions", "chrome")


def fixed_chrome_cache_names(material, generation):
    epoch = hashlib.sha256(bytes.fromhex(material)).hexdigest()[:32]
    prefix = f"rca-fixed-ubuntu-chrome-aead2-{epoch}-"
    return prefix, f"rca-fixed-ubuntu-chrome-aead1-{epoch}-", prefix + generation


def private_directory(path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("untrusted profile directory")


def key():
    value = os.environ.pop(KEY_ENV, "")
    if len(value) != 64 or any(c not in "0123456789abcdefABCDEF" for c in value):
        raise ValueError("browser cache key unavailable")
    return value.lower()


def crypto(mode, source, destination, scope, generation="", key_material=None):
    # Keep the key out of argv, ordinary subprocesses and diagnostics.
    material = key() if key_material is None else key_material
    subprocess.run(["node", str(CRYPTO), mode, str(source), str(destination),
                    scope, generation], env={KEY_ENV: material, "PATH": os.defpath
                    + ":/usr/local/bin"}, check=True)


def zstd(source, destination, decompress=False):
    child_env = {k: v for k, v in os.environ.items()
                 if k != KEY_ENV}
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


def save_closed_profile(profile, destination, scope, generation, key_material=None):
    """Seal a complete Profile after trusted lifecycle cleanup."""
    profile, destination = Path(profile), Path(destination)
    material = key() if key_material is None else key_material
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
        crypto("seal", compressed, sealed, scope, generation, material)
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


def restore_profile(source, destination, scope, validate_profile=None, key_material=None):
    """Authenticate first, validate the complete tar, then publish one directory."""
    source, destination = Path(source), Path(destination)
    material = key() if key_material is None else key_material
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
        crypto("open", source, compressed, scope, key_material=material)
        zstd(compressed, raw, decompress=True)
        with tarfile.open(raw, "r:") as archive:
            validate_archive(archive)
            archive.extractall(work, filter="data")
        recovered = work / "profile"
        recovered.chmod(0o700)
        private_directory(recovered)
        if validate_profile is not None:
            validate_profile(recovered)
        if os.path.lexists(destination):
            raise FileExistsError("profile destination appeared")
        recovered.rename(destination)
    return "restored"


def output(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"{name}={value}\n")


def session_paths():
    temp = Path(os.environ["RUNNER_TEMP"])
    if not temp.is_absolute():
        raise ValueError("invalid runner directory")
    identity = temp / "session-rca"
    root = identity / "browser-data"
    storage = temp / "session-browser-cache"
    return identity, root, storage


def chrome_version():
    text = subprocess.check_output(["/usr/bin/google-chrome", "--version"], text=True, timeout=10)
    match = re.fullmatch(r"Google Chrome ([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)\s*", text)
    if not match:
        raise ValueError("unknown Chrome version")
    return tuple(map(int, match[1].split(".")))


def validate_browser_version(profile):
    version = (Path(profile) / "Last Version").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("unknown cached Chrome version")
    if chrome_version() < tuple(map(int, version.split("."))):
        raise ValueError("cached Chrome version newer than Runner")


def confirm_cache_miss(prefixes):
    """The official Action can warn and return no key on service failure."""
    from github_action import OPENER
    repository = os.environ["GITHUB_REPOSITORY"]
    ref = os.environ["GITHUB_REF"]
    token = os.environ.pop("CACHE_RESTORE_TOKEN", "")
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or not ref.startswith("refs/heads/") or not token):
        raise ValueError("Cache absence is not confirmed")
    for branch in dict.fromkeys((ref, "refs/heads/main")):
        for prefix in prefixes:
            query = urllib.parse.urlencode({"key": prefix, "ref": branch, "per_page": 1})
            request = urllib.request.Request(
                f"https://api.github.com/repos/{repository}/actions/caches?{query}",
                headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"})
            with OPENER.open(request, timeout=8) as response:
                data = json.loads(response.read(8193))
                if not isinstance(data, dict) or data.get("actions_caches") != [] or data.get("total_count") != 0:
                    raise ValueError("An existing or unconfirmed Cache cannot be treated as empty")



def ubuntu_profile_reader():
    hostname = os.getenv("SESSION_TAILSCALE_HOSTNAME", "")
    if hostname == "session-ubuntu":
        return True
    run, attempt = (os.getenv(name, "") for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    return (bool(re.fullmatch(r"[0-9]{1,20}", run) and re.fullmatch(r"[0-9]{1,6}", attempt))
            and hostname == f"sa-{run}-a{attempt}"
            and valid_profile_directory(os.getenv("SESSION_BROWSER_PROFILE_DIRECTORY", "")))



def session_cache(mode):
    if mode not in ("prepare", "restore", "save"):
        raise ValueError("invalid operation")
    from github_action import reviewed_runner
    chrome = reviewed_runner("chrome")
    ubuntu = reviewed_runner() and ubuntu_profile_reader()
    if not (chrome or ubuntu) or (mode == "save" and not chrome):
        raise ValueError("browser Cache is writable only by Chrome Session")
    if mode == "restore" and os.getenv("CACHE_RESTORE_OUTCOME") != "success":
        output("restore_state", "download_failed")
        raise ValueError("browser Cache download not confirmed")
    try:
        material = key()
    except ValueError:
        if mode == "prepare":
            print("::warning::Browser Cache unavailable: missing or invalid key")
            output("enabled", "0")
            if chrome:
                raise
            return
        raise

    identity, root, storage = session_paths()
    profile = root / "browser-profile"
    encrypted = storage / "profile.enc"
    # This repository was renamed in place; retain the authenticated namespace
    # of existing encrypted snapshots instead of treating them as a cache miss.
    scope = fixed_chrome_scope()
    generation = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
    if mode == "prepare":
        storage.mkdir(mode=0o700, exist_ok=False)
        prefix, legacy_prefix, cache_key = fixed_chrome_cache_names(material, generation)
        output("prefix", prefix)
        output("legacy_prefix", legacy_prefix)
        output("key", cache_key)
        output("enabled", "1")
    elif mode == "restore":
        for directory in (identity, root):
            directory.mkdir(mode=0o700, exist_ok=True)
            private_directory(directory)
        private_directory(storage)
        if not os.path.lexists(encrypted):
            if os.getenv("CACHE_RESTORE_MATCHED_KEY"):
                raise ValueError("Matched browser Cache did not produce an archive")
            prefix, legacy_prefix, _ = fixed_chrome_cache_names(material, generation)
            confirm_cache_miss((prefix, legacy_prefix))
        else:
            os.environ.pop("CACHE_RESTORE_TOKEN", None)
        state = restore_profile(encrypted, profile, scope, validate_browser_version, material)
        if state == "restored":
            encrypted.unlink()
        print("Browser Cache:", state)
        output("restore_state", state)
    elif mode == "save":
        from session_chrome import profile_closed
        if os.getenv("CACHE_RESTORE_STATE") not in ("miss", "restored"):
            raise ValueError("browser Cache restore not confirmed")
        if not profile_closed(profile):
            raise ValueError("Chrome Session normal close not confirmed")
        save_closed_profile(profile, encrypted, scope, generation, material)
        output("saved", "1")


def valid_profile_directory(choice):
    return re.fullmatch(r"(?:Default|Profile [1-9][0-9]{0,8})", choice) is not None


def select_profile():
    choice = os.environ.get("SESSION_BROWSER_PROFILE_DIRECTORY", "")
    if not ubuntu_profile_reader() or not valid_profile_directory(choice):
        raise ValueError("Invalid native Chrome Profile directory")
    identity, root, _ = session_paths()
    identity.mkdir(mode=0o700, exist_ok=True)
    private_directory(identity)
    if choice == "Default" and os.getenv("CACHE_RESTORE_STATE") == "miss":
        # A confirmed miss may start an empty local Default. An unavailable or
        # failed restore is never treated as proof that a chosen Profile exists.
        for directory in (root, root / "browser-profile", root / "browser-profile" / choice):
            directory.mkdir(mode=0o700, exist_ok=True)
            private_directory(directory)
    path = identity / "browser-profile-directory"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as marker:
        marker.write(choice + "\n")


if __name__ == "__main__":
    import sys
    try:
        if len(sys.argv) != 2:
            raise ValueError("invalid operation")
        if sys.argv[1] == "select":
            select_profile()
        else:
            session_cache(sys.argv[1])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError):
        # No path names, Profile contents, command arguments or keys in logs.
        if sys.argv[1:] == ["select"]:
            print("::error::Use Default or Profile N to select a Chrome Profile")
        else:
            print("::warning::Browser Cache operation failed; previous snapshot preserved")
        sys.exit(1)
