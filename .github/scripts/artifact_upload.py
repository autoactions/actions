#!/usr/bin/env python3
"""Upload one local artifact without intentionally replacing a Koofr object.

The remote is checked before writing and verified afterward. Native Koofr
create-only upload rejects existing names across clients; rclone is used for
listing, directory creation and readback. The local lock avoids duplicate
work in one Session. Other backends without create-only support fail closed.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import tempfile
import time

from artifact_destination import approved_remote_path

REMOTE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z")
BLOCK = 1024 * 1024
MAX_LISTING = 8 * 1024 * 1024
MAX_TRANSFER_SECONDS = 5 * 60 * 60  # fixed Ubuntu Session lifetime


class UploadError(ValueError):
    """Safe constant outcome codes; never contain paths or remote details."""


def fingerprint(path, algorithm="md5", *, expected_sha256=None):
    """Return size and the requested digest for a quiescent regular file."""
    if not isinstance(path, (str, os.PathLike)):
        raise UploadError("LOCAL_UNVERIFIED")
    path = Path(path)
    try:
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or
                before.st_size < 0):
            raise UploadError("LOCAL_UNVERIFIED")
        digest = hashlib.new(algorithm, usedforsecurity=False)
        verification = digest if algorithm == "sha256" else (
            hashlib.sha256() if expected_sha256 is not None else None)
        size = 0
        with path.open("rb") as source:
            opened = os.fstat(source.fileno())
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or
                    (before.st_dev, before.st_ino, before.st_size) !=
                    (opened.st_dev, opened.st_ino, opened.st_size)):
                raise UploadError("LOCAL_UNVERIFIED")
            while True:
                block = source.read(BLOCK)
                if not block:
                    break
                digest.update(block)
                if verification is not None and verification is not digest:
                    verification.update(block)
                size += len(block)
            after = os.fstat(source.fileno())
        current = path.lstat()
        fields = lambda x: (x.st_dev, x.st_ino, x.st_mode, x.st_size,
                            x.st_mtime_ns, x.st_ctime_ns, x.st_nlink)
        if fields(opened) != fields(after) or fields(before) != fields(current) or size != after.st_size:
            raise UploadError("LOCAL_UNVERIFIED")
        if expected_sha256 is not None and verification.hexdigest() != expected_sha256:
            raise UploadError("LOCAL_UNVERIFIED")
        return {"size": size, algorithm: digest.hexdigest()}
    except (OSError, ValueError, TypeError):
        raise UploadError("LOCAL_UNVERIFIED") from None


def approved_target(remote_path):
    """Validate the explicit `remote:directory/file` destination."""
    if not isinstance(remote_path, str) or remote_path.count(":") != 1:
        raise UploadError("DESTINATION_UNVERIFIED")
    remote, relative = remote_path.split(":", 1)
    if REMOTE.fullmatch(remote) is None:
        raise UploadError("DESTINATION_UNVERIFIED")
    try:
        base, filename = relative.rsplit("/", 1)
        _, base = approved_remote_path(remote + ":" + base)
        # Reuse the exact component rules used by the existing Download Task.
        approved_remote_path(remote + ":" + base + "/" + filename)
    except (ValueError, TypeError):
        raise UploadError("DESTINATION_UNVERIFIED") from None
    return remote, base, filename


class RcloneArtifactStore:
    def __init__(self, executable, config, remote, run=subprocess.run,
                 popen=subprocess.Popen, deadline=None, create=None):
        if (not isinstance(executable, str) or not os.path.isabs(executable) or
                not os.path.isfile(executable) or
                not isinstance(remote, str) or REMOTE.fullmatch(remote) is None):
            raise UploadError("REMOTE_UNAVAILABLE")
        try:
            info = os.lstat(config)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                raise UploadError("REMOTE_UNAVAILABLE")
        except (OSError, TypeError):
            raise UploadError("REMOTE_UNAVAILABLE") from None
        self.executable = executable
        self.config = str(config)
        self.remote = remote
        self.run = run
        self.popen = popen
        self.create = create or self._create
        self.deadline = (time.monotonic() + MAX_TRANSFER_SECONDS
                         if deadline is None else min(deadline, time.monotonic() + MAX_TRANSFER_SECONDS))

    def _remaining(self, limit=MAX_TRANSFER_SECONDS):
        remaining = min(limit, self.deadline - time.monotonic())
        if remaining <= 0:
            raise UploadError("REMOTE_UNKNOWN")
        return remaining

    def _run(self, args, output=False, limit=60):
        try:
            result = self.run(
                [self.executable, "--config", self.config, "--retries", "1",
                 "--low-level-retries", "1", "--log-level", "ERROR", *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if output else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=self._remaining(limit), check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise UploadError("REMOTE_UNKNOWN") from None
        if result.returncode != 0:
            raise UploadError("REMOTE_UNKNOWN")
        if output:
            if len(result.stdout) > MAX_LISTING:
                raise UploadError("REMOTE_UNVERIFIED")
            return result.stdout
        return b""

    def _list(self, directory):
        raw = self._run(["lsjson", self.remote + ":" + directory,
                         "--max-depth", "1", "--hash"], output=True)
        try:
            rows = json.loads(raw)
        except (TypeError, ValueError):
            raise UploadError("REMOTE_UNVERIFIED") from None
        if (not isinstance(rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("Path"), str)
                or not isinstance(row.get("IsDir"), bool) for row in rows)):
            raise UploadError("REMOTE_UNVERIFIED")
        return rows

    def _remote_fingerprint(self, remote_path, row):
        if row.get("IsDir") is not False or type(row.get("Size")) is not int or row["Size"] < 0:
            raise UploadError("REMOTE_UNVERIFIED")
        hashes = row.get("Hashes")
        if isinstance(hashes, dict):
            md5 = hashes.get("md5")
            if isinstance(md5, str) and re.fullmatch(r"[0-9a-fA-F]{32}", md5):
                return {"size": row["Size"], "md5": md5.lower()}
        # A missing provider hash is not evidence of absence or equality.
        process = None
        try:
            self._remaining()
            process = self.popen(
                [self.executable, "--config", self.config, "--retries", "1",
                 "--low-level-retries", "1", "--log-level", "ERROR", "cat",
                 self.remote + ":" + remote_path],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
            digest = hashlib.md5(usedforsecurity=False)
            size = 0
            while True:
                if not select.select([process.stdout], [], [], self._remaining())[0]:
                    raise UploadError("REMOTE_UNKNOWN")
                block = os.read(process.stdout.fileno(), BLOCK)
                if not block:
                    break
                digest.update(block)
                size += len(block)
            status = process.wait(timeout=self._remaining())
        except (OSError, subprocess.TimeoutExpired):
            raise UploadError("REMOTE_UNKNOWN") from None
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdout.close()
        if status != 0:
            raise UploadError("REMOTE_UNKNOWN")
        return {"size": size, "md5": digest.hexdigest()}

    def inspect(self, remote_path):
        """Read the actual remote fingerprint; return None only after a successful listing."""
        remote, directory, filename = approved_target(remote_path)
        if remote != self.remote:
            raise UploadError("DESTINATION_UNVERIFIED")
        aliases = [r for r in self._list(directory) if r["Path"].casefold() == filename.casefold()]
        if len(aliases) > 1:
            raise UploadError("REMOTE_UNVERIFIED")
        if not aliases:
            return None
        if aliases[0]["Path"] != filename:
            raise UploadError("DESTINATION_CONFLICT")
        return self._remote_fingerprint(directory + "/" + filename, aliases[0])

    def list_members(self, destination, matches):
        """Fingerprint selected direct members using one directory listing."""
        remote, directory, _ = approved_target(destination + "/member")
        if remote != self.remote:
            raise UploadError("DESTINATION_UNVERIFIED")
        rows = self._list(directory)
        result = {}
        for row in rows:
            name = row["Path"]
            if row["IsDir"] or not matches(name):
                continue
            if sum(r["Path"].casefold() == name.casefold() for r in rows) != 1:
                raise UploadError("REMOTE_UNVERIFIED")
            result[name] = self._remote_fingerprint(directory + "/" + name, row)
        return result

    def delete_verified(self, remote_path, expected):
        """Check the exact object, delete once, then reconcile actual absence."""
        if self.inspect(remote_path) != expected:
            raise UploadError("RETENTION_STATE_CHANGED")
        try:
            self._run(["deletefile", remote_path])
        except UploadError:
            pass
        if self.inspect(remote_path) is not None:
            raise UploadError("RETENTION_DELETE_UNCONFIRMED")

    def _create(self, local_file, directory, filename):
        try:
            result = subprocess.run([sys.executable, str(Path(__file__).with_name("artifact_create.py")),
                                     self.config, self.remote, str(local_file), directory, filename],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=self._remaining(), check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise UploadError("REMOTE_UNKNOWN") from None
        if result.returncode:
            raise UploadError("REMOTE_UNKNOWN")

    def download_verified(self, remote_path, output, expected):
        """Read back a known remote member, verifying local bytes before reuse."""
        if self.inspect(remote_path) != expected:
            raise UploadError("REMOTE_UNVERIFIED")
        output = Path(output)
        if output.exists() or output.is_symlink():
            raise UploadError("LOCAL_UNVERIFIED")
        with tempfile.TemporaryDirectory(prefix=".readback-", dir=output.parent) as work:
            temporary = Path(work) / "member"
            self._run(["copyto", remote_path, str(temporary)], limit=MAX_TRANSFER_SECONDS)
            if fingerprint(temporary) != expected or self.inspect(remote_path) != expected:
                raise UploadError("REMOTE_UNVERIFIED")
            try:
                os.link(temporary, output)
            except OSError:
                raise UploadError("LOCAL_UNVERIFIED") from None
        return output

    def upload(self, local_file, remote_path, *, expected_sha256=None, before_create=None):
        """Create the target when absent, skip exact matches, reject conflicts.

        An interrupted upload is reconciled by reading the target. It is never
        blindly retried: an exact remote match is accepted, a different object
        is a conflict, and an unreadable or absent outcome remains unknown.
        """
        remote, directory, filename = approved_target(remote_path)
        if remote != self.remote:
            raise UploadError("DESTINATION_UNVERIFIED")
        expected = (fingerprint(local_file) if expected_sha256 is None else
                    fingerprint(local_file, expected_sha256=expected_sha256))
        lock_root = Path(tempfile.gettempdir()) / ("actions-upload-locks-" + str(os.getuid()))
        try:
            lock_root.mkdir(mode=0o700, exist_ok=True)
            lock_root.chmod(0o700)
            lock_name = hashlib.sha256(remote_path.casefold().encode("utf-8")).hexdigest() + ".lock"
            lock_path = lock_root / lock_name
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            lock_info = os.fstat(lock_fd)
            if (not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.getuid()
                    or lock_info.st_mode & 0o077):
                os.close(lock_fd)
                raise UploadError("DESTINATION_BUSY")
            import fcntl
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(lock_fd)
                raise UploadError("DESTINATION_BUSY") from None
        except UploadError:
            raise
        except (OSError, ImportError):
            raise UploadError("DESTINATION_BUSY") from None
        try:
            # Idempotent directory creation is safe and lets the target parent be
            # checked from the same explicit destination input.
            try:
                self._run(["mkdir", self.remote + ":" + directory])
                actual = self.inspect(remote_path)
            except UploadError as error:
                if before_create is not None and str(error) in {"REMOTE_UNKNOWN", "REMOTE_UNVERIFIED"}:
                    code = ("TRANSFER_BUDGET_EXHAUSTED" if time.monotonic() >= self.deadline
                            else "REMOTE_PRECHECK_FAILED")
                    raise UploadError(code) from None
                raise
            if actual is not None:
                if actual == expected:
                    return "skipped"
                raise UploadError("DESTINATION_CONFLICT")

            if before_create is not None:
                try:
                    self._remaining()
                except UploadError:
                    raise UploadError("TRANSFER_BUDGET_EXHAUSTED") from None
                before_create()
            transfer_error = None
            try:
                self.create(local_file, directory, filename)
            except UploadError as error:
                transfer_error = error

            # Re-read after every transfer result, including an apparent success.
            # If the response was lost after the write, actual content decides.
            try:
                actual = self.inspect(remote_path)
                if actual is None:
                    raise UploadError("REMOTE_UNKNOWN")
            except UploadError:
                raise UploadError("REMOTE_UNKNOWN") from None
            if actual != expected:
                raise UploadError("DESTINATION_CONFLICT" if transfer_error else "REMOTE_UNVERIFIED")
            return "verified"
        finally:
            os.close(lock_fd)


def main():
    """Local Session entry point; caller supplies a target under the approved remote."""
    if len(sys.argv) != 3:
        print("ARTIFACT_UPLOAD_FAILED:USAGE", file=sys.stderr)
        return 2
    local_file, remote_path = sys.argv[1:]
    try:
        from session_rclone import paths
        binary, config = paths()
        if not os.path.exists(binary) or not os.path.exists(config):
            raise UploadError("REMOTE_UNAVAILABLE")
        # The local CLI intentionally does not choose or infer a destination.
        remote, _, _ = approved_target(remote_path)
        store = RcloneArtifactStore(str(binary), str(config), remote)
        result = store.upload(local_file, remote_path)
        print("ARTIFACT_UPLOAD_" + result.upper())
        return 0
    except UploadError as error:
        print("ARTIFACT_UPLOAD_FAILED:" + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
