#!/usr/bin/env python3
"""On-demand yt-dlp media download and complete local media validation.

This is a local execution module. It does not claim public Task egress
isolation, Feishu authentication, or successful cloud upload.
"""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

YTDLP_VERSION = "2026.12.06"
MAX_URL = 4096
MAX_RUNTIME_SECONDS = 5 * 60 * 60
BLOCK = 1024 * 1024


class MediaError(ValueError):
    """Whitelisted failure code; never contain a URL or media filename."""


def validate_source_url(value, resolve=True):
    if not isinstance(value, str) or not value or len(value) > MAX_URL:
        raise MediaError("SOURCE_INVALID")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
                parsed.password or parsed.fragment or any(ord(c) < 32 for c in value)):
            raise MediaError("SOURCE_INVALID")
        host = parsed.hostname.rstrip(".").lower()
        if (host in {"localhost", "localhost.localdomain"} or
                host.endswith((".local", ".localhost", ".internal", ".test", ".invalid", ".onion"))):
            raise MediaError("SOURCE_INVALID")
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            if not resolve:
                addresses = []
            else:
                addresses = [ipaddress.ip_address(row[4][0]) for row in
                             socket.getaddrinfo(host, parsed.port or 443,
                                                type=socket.SOCK_STREAM)]
        if addresses and any(not address.is_global for address in addresses):
            raise MediaError("SOURCE_INVALID")
        if parsed.port not in (None, 443):
            raise MediaError("SOURCE_INVALID")
    except MediaError:
        raise
    except (ValueError, UnicodeError, OSError):
        raise MediaError("SOURCE_INVALID") from None
    return value


def _safe_child_env():
    env = dict(os.environ)
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
                "CLOUDFLARE_API_TOKEN", "RCLONE_CONFIG_CONTENT"):
        env.pop(key, None)
    return env


def _tool(command, runner=subprocess.run):
    try:
        result = runner([command, "-version" if Path(command).name in {"ffmpeg", "ffprobe"} else "--version"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL, timeout=10, check=False,
                        env=_safe_child_env())
        if result.returncode != 0:
            raise MediaError("MEDIA_RUNTIME_UNAVAILABLE")
    except (OSError, subprocess.TimeoutExpired):
        raise MediaError("MEDIA_RUNTIME_UNAVAILABLE") from None
    return command


def prepare_media_runtime(home=None, timeout=120, runner=subprocess.run):
    """Install only yt-dlp into a private per-user venv, when explicitly asked."""
    base = Path(home or Path.home() / ".local/share/session-actions/media")
    python = base / "venv/bin/python"
    executable = base / "venv/bin/yt-dlp"
    try:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        base.chmod(0o700)
        if executable.is_file():
            result = runner([str(executable), "--version"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=10, check=False, env=_safe_child_env())
            if result.returncode == 0 and result.stdout.decode("ascii", "ignore").strip() == YTDLP_VERSION:
                _tool(shutil.which("ffmpeg") or "", runner)
                _tool(shutil.which("ffprobe") or "", runner)
                return str(executable)
        venv = base / "venv"
        if venv.exists():
            shutil.rmtree(venv)
        subprocess.run([sys.executable, "-m", "venv", str(venv)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=timeout, check=True)
        subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                        "--no-input", "yt-dlp==" + YTDLP_VERSION],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=timeout, check=True)
        _tool(shutil.which("ffmpeg") or "", runner)
        _tool(shutil.which("ffprobe") or "", runner)
        return str(executable)
    except MediaError:
        raise
    except Exception:
        raise MediaError("MEDIA_RUNTIME_UNAVAILABLE") from None


def _run(argv, timeout, runner):
    try:
        result = runner(argv, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        timeout=timeout, check=False, env=_safe_child_env())
    except (OSError, subprocess.TimeoutExpired):
        raise MediaError("MEDIA_PROCESS_UNKNOWN") from None
    if result.returncode != 0:
        raise MediaError("MEDIA_PROCESS_FAILED")
    return result.stdout


def _probe(file, ffprobe, runner, timeout):
    raw = _run([ffprobe, "-v", "error", "-show_entries",
                "format=duration:stream=codec_type,codec_name,channels",
                "-of", "json", str(file)], timeout, runner)
    try:
        data = json.loads(raw)
        streams = data["streams"]
        duration = float(data["format"]["duration"])
        if not isinstance(streams, list) or not duration > 0:
            raise ValueError()
        return streams
    except (KeyError, TypeError, ValueError, OverflowError):
        raise MediaError("MEDIA_UNVERIFIED") from None


def _decode(file, ffmpeg, runner, timeout):
    _run([ffmpeg, "-v", "error", "-xerror", "-nostdin", "-i", str(file),
          "-f", "null", "-"], timeout, runner)


def _digest(file):
    sha256 = hashlib.sha256()
    size = 0
    try:
        with file.open("rb") as source:
            for block in iter(lambda: source.read(BLOCK), b""):
                sha256.update(block)
                size += len(block)
    except OSError:
        raise MediaError("MEDIA_UNVERIFIED") from None
    if size <= 0:
        raise MediaError("MEDIA_UNVERIFIED")
    return {"size": size, "sha256": sha256.hexdigest()}


def extract_audio(source, output, *, runner=subprocess.run, timeout=MAX_RUNTIME_SECONDS):
    """Extract extreme Opus audio from an existing local media file, without downloading it."""
    source, output = Path(source), Path(output)
    if not source.is_file() or source.is_symlink():
        raise MediaError("MEDIA_UNVERIFIED")
    if output.suffix.lower() != ".opus" or output.exists() or output.is_symlink():
        raise MediaError("OUTPUT_CONFLICT")
    if not 1 <= timeout <= MAX_RUNTIME_SECONDS:
        raise MediaError("TIME_BUDGET_INVALID")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise MediaError("MEDIA_RUNTIME_UNAVAILABLE")
    started = time.monotonic()

    def remaining():
        budget = timeout - int(time.monotonic() - started)
        if budget <= 0:
            raise MediaError("MEDIA_PROCESS_UNKNOWN")
        return budget

    try:
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".audio-", dir=output.parent) as work:
            encoded = Path(work) / "audio.opus"
            _run([ffmpeg, "-v", "error", "-xerror", "-nostdin", "-i", str(source),
                  "-map", "0:a:0", "-vn", "-ac", "1", "-c:a", "libopus",
                  "-b:a", "16k", "-vbr", "off", "-application", "audio",
                  "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact",
                  "-n", str(encoded)], remaining(), runner)
            streams = _probe(encoded, ffprobe, runner, remaining())
            if not any(s.get("codec_type") == "audio" and s.get("codec_name") == "opus"
                       and s.get("channels") == 1 for s in streams):
                raise MediaError("MEDIA_UNVERIFIED")
            _decode(encoded, ffmpeg, runner, remaining())
            attrs = _digest(encoded)
            try:
                os.link(encoded, output)
            except FileExistsError:
                raise MediaError("OUTPUT_CONFLICT") from None
            return {"path": output.name, **attrs}
    except MediaError:
        raise
    except OSError:
        raise MediaError("MEDIA_PROCESS_UNKNOWN") from None


def _existing_receipt(output_dir, source_key, kind, subtitles):
    receipt = output_dir / "media-receipt.json"
    if not receipt.exists():
        return None
    try:
        if receipt.is_symlink() or not receipt.is_file() or receipt.stat().st_size > 65536:
            raise ValueError()
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if (data.get("source_sha256") != source_key or data.get("kind") != kind
                or data.get("subtitles") is not subtitles or not data.get("artifacts")):
            raise MediaError("OUTPUT_CONFLICT")
        verified = []
        names = {"media-receipt.json"}
        for item in data["artifacts"]:
            name = item["path"]
            if (not isinstance(name, str) or not name or Path(name).name != name or
                    name in names):
                raise MediaError("OUTPUT_CONFLICT")
            names.add(name)
            path = output_dir / name
            if path.is_symlink() or not path.is_file() or _digest(path) != {
                    "size": item["size"], "sha256": item["sha256"]}:
                raise MediaError("OUTPUT_CONFLICT")
            verified.append(item)
        actual = {path.name for path in output_dir.iterdir()}
        if actual != names:
            raise MediaError("OUTPUT_CONFLICT")
        return verified
    except MediaError:
        raise
    except Exception:
        raise MediaError("OUTPUT_CONFLICT") from None


def download_media(source_url, kind, output_dir, subtitles=False,
                   ytdlp=None, runner=subprocess.run, timeout=MAX_RUNTIME_SECONDS,
                   source_identity_sha256=None):
    """Download one video/audio item, validate decode, and reuse exact receipts."""
    validate_source_url(source_url, resolve=False)
    if kind not in ("video", "audio") or type(subtitles) is not bool:
        raise MediaError("INPUT_INVALID")
    if not 1 <= timeout <= MAX_RUNTIME_SECONDS:
        raise MediaError("TIME_BUDGET_INVALID")
    output_dir = Path(output_dir)
    try:
        if output_dir.exists():
            if output_dir.is_symlink() or not output_dir.is_dir():
                raise MediaError("OUTPUT_CONFLICT")
        else:
            output_dir.mkdir(mode=0o700, parents=True)
        output_dir.chmod(0o700)
    except (OSError, ValueError):
        raise MediaError("OUTPUT_UNAVAILABLE") from None
    if source_identity_sha256 is not None:
        if (not isinstance(source_identity_sha256, str) or
                re.fullmatch(r"[0-9a-f]{64}", source_identity_sha256) is None):
            raise MediaError("INPUT_INVALID")
        source_key = source_identity_sha256
    else:
        source_key = hashlib.sha256(source_url.encode("utf-8")).hexdigest()
    reused = _existing_receipt(output_dir, source_key, kind, subtitles)
    if reused:
        return {"status": "reused", "artifacts": reused}
    if any(output_dir.iterdir()):
        raise MediaError("OUTPUT_CONFLICT")
    validate_source_url(source_url)

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise MediaError("MEDIA_RUNTIME_UNAVAILABLE")
    if ytdlp is None:
        candidate = Path.home() / ".local/share/session-actions/media/venv/bin/yt-dlp"
        ytdlp = str(candidate) if candidate.is_file() else shutil.which("yt-dlp")
    if not ytdlp or not os.path.isabs(ytdlp):
        raise MediaError("MEDIA_RUNTIME_UNAVAILABLE")

    started = time.monotonic()
    url_file = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         prefix=".media-source-", dir=output_dir,
                                         delete=False) as source:
            os.chmod(source.name, 0o600)
            source.write(source_url + "\n")
            url_file = source.name
        args = [ytdlp, "--ignore-config", "--no-progress", "--no-warnings",
                "--no-playlist", "--restrict-filenames", "--trim-filenames", "120",
                "--output", "%(id)s.%(ext)s", "--paths", str(output_dir),
                "--batch-file", url_file]
        if kind == "video":
            args += ["--format", "bv*+ba/b", "--merge-output-format", "mp4"]
        else:
            args += ["--format", "ba/b"]
        if subtitles:
            args += ["--write-subs", "--write-auto-subs", "--sub-langs", "all"]
        remaining = max(1, timeout - int(time.monotonic() - started))
        _run(args, remaining, runner)
        files = sorted(output_dir.iterdir())
        source_media = [p for p in files if p.is_file() and not p.is_symlink()
                        and p.name != Path(url_file).name
                        and p.suffix.lower() not in (".vtt", ".srt", ".ass", ".lrc")]
        if len(source_media) != 1:
            raise MediaError("MEDIA_UNVERIFIED")
        media = source_media[0]
        if kind == "audio":
            encoded = output_dir / (media.stem + ".normalized.opus")
            remaining = max(1, timeout - int(time.monotonic() - started))
            extract_audio(media, encoded, runner=runner, timeout=remaining)
            media.unlink()
            media = encoded
        else:
            streams = _probe(media, ffprobe, runner,
                             max(1, timeout - int(time.monotonic() - started)))
            kinds = {s.get("codec_type") for s in streams}
            if not {"video", "audio"} <= kinds:
                raise MediaError("MEDIA_UNVERIFIED")
            _decode(media, ffmpeg, runner,
                    max(1, timeout - int(time.monotonic() - started)))
        outputs = []
        for path in sorted(output_dir.iterdir()):
            if path.name in (Path(url_file).name, "media-receipt.json"):
                continue
            if path.is_symlink() or not path.is_file() or path.name.endswith((".part", ".ytdl")):
                raise MediaError("MEDIA_UNVERIFIED")
            attrs = _digest(path)
            outputs.append({"path": path.name, **attrs})
        if not outputs or not any(item["path"] == media.name for item in outputs):
            raise MediaError("MEDIA_UNVERIFIED")
        receipt = {"source_sha256": source_key, "kind": kind,
                   "subtitles": subtitles, "artifacts": outputs}
        target = output_dir / "media-receipt.json"
        with target.open("x", encoding="utf-8") as out:
            os.chmod(target, 0o600)
            json.dump(receipt, out, separators=(",", ":"), sort_keys=True)
        return {"status": "downloaded", "artifacts": outputs}
    except MediaError:
        raise
    except Exception:
        raise MediaError("MEDIA_PROCESS_UNKNOWN") from None
    finally:
        if url_file:
            try:
                os.unlink(url_file)
            except OSError:
                pass


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "prepare":
        try:
            path = prepare_media_runtime()
            print("MEDIA_RUNTIME_READY yt-dlp=" + YTDLP_VERSION)
            return 0
        except MediaError as error:
            print("MEDIA_RUNTIME_UNAVAILABLE:" + str(error), file=sys.stderr)
            return 2
    args = sys.argv[1:]
    source_identity = None
    if "--source-identity-sha256" in args:
        index = args.index("--source-identity-sha256")
        if index + 1 >= len(args):
            print("MEDIA_DOWNLOAD_FAILED:USAGE", file=sys.stderr)
            return 2
        source_identity = args[index + 1]
        del args[index:index + 2]
    if len(args) not in (3, 4):
        print("MEDIA_DOWNLOAD_FAILED:USAGE", file=sys.stderr)
        return 2
    source, kind, output = args[:3]
    subtitles = len(args) == 4 and args[3] == "--subtitles"
    if len(args) == 4 and not subtitles:
        print("MEDIA_DOWNLOAD_FAILED:USAGE", file=sys.stderr)
        return 2
    try:
        if source == "-":
            source = sys.stdin.readline(MAX_URL + 2).rstrip("\r\n")
            if len(source) > MAX_URL or sys.stdin.read(1):
                raise MediaError("SOURCE_INVALID")
        result = download_media(source, kind, output, subtitles=subtitles,
                                source_identity_sha256=source_identity)
        print("MEDIA_DOWNLOAD_" + result["status"].upper() +
              " artifacts=" + str(len(result["artifacts"])))
        return 0
    except MediaError as error:
        print("MEDIA_DOWNLOAD_FAILED:" + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
