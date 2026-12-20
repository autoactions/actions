#!/usr/bin/env python3
"""Acquire and verify independently usable products from one public media URL.

The Task owns batching, its isolated producer network, and cloud delivery.
"""
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_URL = 4096
MAX_RUNTIME_SECONDS = 5 * 60 * 60
BLOCK = 1024 * 1024
MEDIA_KINDS = ("video", "audio", "subtitles")
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*%#\x00-\x1f\x7f]')
_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


class MediaError(ValueError):
    """Whitelisted failure code; never include raw downloader output or a URL."""

    def __init__(self, code, *, separate_audio_unattempted=False):
        super().__init__(code)
        self.separate_audio_unattempted = separate_audio_unattempted


def validate_source_url(value, resolve=True):
    # Public input admission happens before dispatch and again in the Task.
    # This boundary checks actual URLs (including anonymous source redirects)
    # against the producer network policy; it never logs those URLs.
    if (not isinstance(value, str) or not value or len(value) > MAX_URL
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or any(0xD800 <= ord(c) <= 0xDFFF for c in value)
            or value.strip() != value or "\\" in value):
        raise MediaError("SOURCE_INVALID")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment or parsed.port not in (None, 443)):
            raise MediaError("SOURCE_INVALID")
        host = parsed.hostname.rstrip(".").lower()
        if (host in {"localhost", "localhost.localdomain"} or
                host.endswith((".local", ".localhost", ".internal", ".test", ".invalid", ".onion",
                               ".home.arpa"))):
            raise MediaError("SOURCE_INVALID")
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            addresses = ([ipaddress.ip_address(row[4][0]) for row in
                          socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)]
                         if resolve else [])
        if (resolve and not addresses) or any(not address.is_global for address in addresses):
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


def _run(argv, remaining, runner, *, download=False):
    try:
        result = runner(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE if download else subprocess.DEVNULL,
                        timeout=remaining(), check=False, env=_safe_child_env())
    except subprocess.TimeoutExpired:
        raise MediaError("TIME_BUDGET_EXHAUSTED") from None
    except OSError:
        raise MediaError("MEDIA_RUNTIME_UNAVAILABLE") from None
    if result.returncode != 0:
        if not download:
            raise MediaError("MEDIA_UNVERIFIED")
        diagnostic = (result.stderr or b"").lower()
        restricted = any(marker in diagnostic for marker in
                         (b"drm", b"log in", b"sign in", b"http error 401"))
        if restricted or b"http error 403" in diagnostic:
            # yt-dlp prints this for an asset transfer, not a denied source page.
            transfer_denied = not restricted and any(
                line.startswith(b"error: unable to download video data: http error 403:")
                for line in diagnostic.splitlines()
            )
            raise MediaError(
                "SOURCE_ACCESS_DENIED",
                separate_audio_unattempted=(transfer_denied and
                                             b"no space left on device" not in diagnostic and
                                             _separate_audio_unattempted(result.stdout or b"")),
            )
        if b"unsupported url" in diagnostic or b"only downloadable as a playlist" in diagnostic:
            raise MediaError("SOURCE_NOT_SUPPORTED")
        if b"no space left on device" in diagnostic:
            raise MediaError("DISK_BUDGET_EXHAUSTED")
        raise MediaError("MEDIA_DOWNLOAD_FAILED")
    return result.stdout


def _entry_lines(raw, label):
    prefix = (label + ":").encode()
    try:
        return [json.loads(line[len(prefix):]) for line in raw.splitlines()
                if line.startswith(prefix)]
    except (UnicodeError, ValueError):
        raise MediaError("MEDIA_UNVERIFIED") from None


def _one_meta(raw):
    values = _entry_lines(raw, "META")
    if not values:
        raise MediaError("SOURCE_NOT_SUPPORTED")
    if len(values) != 1 or not isinstance(values[0], dict):
        raise MediaError("MEDIA_UNVERIFIED")
    return values[0]


def _streams(file, ffprobe, runner, remaining, *, subtitles=False):
    entries = ("stream=codec_type,nb_read_packets" if subtitles else
               "format=duration:stream=codec_type,codec_name,channels,duration:"
               "stream_disposition=attached_pic")
    argv = [ffprobe, "-v", "error", "-protocol_whitelist", "file"]
    if subtitles:
        argv += ["-count_packets"]
    raw = _run(argv + ["-show_entries", entries, "-of", "json", str(file)], remaining, runner)
    try:
        result = json.loads(raw)
        streams = result["streams"]
        if not isinstance(streams, list) or not all(isinstance(s, dict) for s in streams):
            raise ValueError()
        return streams, result.get("format", {}).get("duration")
    except (ValueError, TypeError, KeyError, AttributeError):
        raise MediaError("MEDIA_UNVERIFIED") from None


def _duration(actual, expected=None):
    try:
        actual = float(actual)
        if not math.isfinite(actual) or actual <= 0:
            raise ValueError()
        if expected not in (None, "NA", "N/A"):
            expected = float(expected)
            # Supplementary only. Timestamps can conceal missing fragments.
            if not math.isfinite(expected) or expected <= 0 or abs(actual - expected) > 1:
                raise ValueError()
    except (ValueError, TypeError, OverflowError):
        raise MediaError("MEDIA_UNVERIFIED") from None


def _decode(file, ffmpeg, runner, remaining):
    _run([ffmpeg, "-v", "error", "-xerror", "-nostdin", "-protocol_whitelist", "file",
          "-i", str(file),
          "-map", "0:v?", "-map", "0:a?", "-f", "null", "-"], remaining, runner)


def _tool_args(ytdlp, stage, source_file):
    # Use upstream's native public sources without browser authentication,
    # challenge components, custom plugins or user-supplied downloader options.
    return [ytdlp, "--ignore-config", "--no-plugin-dirs", "--no-cookies",
            "--no-cookies-from-browser", "--no-js-runtimes",
            "--no-remote-components", "--no-allow-unplayable-formats", "--no-progress",
            "--no-playlist", "--flat-playlist", "--match-filter",
            "!playlist & !is_live & !has_drm & availability!~=?^(private|premium_only|subscriber_only|needs_auth)$",
            "--abort-on-unavailable-fragments",
            "--no-simulate", "--print",
            "before_dl:META:%(.{title,duration,vcodec,acodec,requested_subtitles})j",
            "--paths", str(stage), "--output", "source.%(ext)s", "--batch-file", str(source_file)]


def _safe_title(value, source_url):
    if not isinstance(value, str) or "://" in value or source_url in value:
        return "Media"
    value = unicodedata.normalize("NFKC", value)
    value = _UNSAFE_NAME.sub(" ", value)
    value = "".join(c for c in value if not unicodedata.category(c).startswith("C"))
    # Limit by UTF-8 bytes and preserve legal non-ASCII names. Keep room for
    # the source identifier, media label, language, and extension.
    return value.encode()[:110].decode("utf-8", errors="ignore").strip(" .") or "Media"


def _publish(file, output, stem, kind, extension, remaining):
    if not file.is_file() or file.is_symlink():
        raise MediaError("MEDIA_UNVERIFIED")
    name = f"{stem} - {kind}.{extension}"
    digest = hashlib.sha256()
    size = 0
    try:
        with file.open("rb") as reader:
            for block in iter(lambda: reader.read(BLOCK), b""):
                remaining()
                size += len(block)
                digest.update(block)
        if size <= 0:
            raise MediaError("MEDIA_UNVERIFIED")
        os.link(file, output / name)
    except FileExistsError:
        raise MediaError("OUTPUT_CONFLICT") from None
    except OSError:
        raise MediaError("OUTPUT_UNAVAILABLE") from None
    return {"path": name, "kind": kind, "size": size, "sha256": digest.hexdigest()}


def _selected_file(raw, stage):
    values = _entry_lines(raw, "FILE")
    if len(values) != 1 or not isinstance(values[0], str):
        raise MediaError("MEDIA_UNVERIFIED")
    file = Path(values[0])
    if (file.parent != stage or file.stem != "source" or not file.is_file()
            or file.is_symlink() or not _COMPONENT.fullmatch(file.suffix[1:])):
        raise MediaError("MEDIA_UNVERIFIED")
    if any(path.name.endswith((".part", ".ytdl")) for path in stage.iterdir()):
        raise MediaError("MEDIA_UNVERIFIED")
    return file


def _acquire_av(stage, source_file, selection, ytdlp, ffmpeg, ffprobe, runner,
                remaining, *, compare_audio=False):
    args = _tool_args(ytdlp, stage, source_file) + [
        "--format", selection, "--postprocessor-args", "Merger+ffmpeg_o:-fflags +bitexact",
        "--print", "after_move:FILE:%(filepath)j",
    ]
    if compare_audio:
        args += ["--print", "before_dl:AVAILABLE:%(formats.:.{acodec,vcodec})j",
                 "--print", "before_dl:SELECTED:%(requested_formats.:.{acodec,vcodec})j"]
    raw = _run(args, remaining, runner, download=True)
    meta = _one_meta(raw)
    file = _selected_file(raw, stage)
    streams, duration = _streams(file, ffprobe, runner, remaining)
    _duration(duration, meta.get("duration"))
    _decode(file, ffmpeg, runner, remaining)
    return file, streams, meta, raw


def _has_audio_only_format(raw, label):
    rows = _entry_lines(raw, label)
    formats = rows[0] if len(rows) == 1 else None
    # Same audio-only eligibility as yt-dlp's native ba selector. No
    # cross-codec bitrate comparison: yt-dlp ranks the eligible formats.
    return isinstance(formats, list) and any(
        isinstance(fmt, dict) and fmt.get("vcodec") == "none" and fmt.get("acodec") != "none"
        for fmt in formats
    )


def _separate_audio_unattempted(raw):
    # A single video-bearing selection did not request the available audio-only
    # rendition. A merged or unconfirmed selection could already have denied it.
    try:
        vcodec = _one_meta(raw).get("vcodec")
        return (isinstance(vcodec, str) and vcodec not in {"none", "NA"} and
                _entry_lines(raw, "SELECTED") == [[]] and
                _has_audio_only_format(raw, "AVAILABLE"))
    except MediaError:
        return False


def _native_audio(stage, source_file, ytdlp, ffmpeg, ffprobe, runner, remaining):
    independent = stage / "independent"
    try:
        independent.mkdir()
    except OSError:
        raise MediaError("OUTPUT_UNAVAILABLE") from None
    file, streams, meta, _ = _acquire_av(independent, source_file, "ba", ytdlp,
                                          ffmpeg, ffprobe, runner, remaining)
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise MediaError("AUDIO_UNAVAILABLE")
    if any(s.get("codec_type") == "video"
           and s.get("disposition", {}).get("attached_pic") != 1 for s in streams):
        raise MediaError("MEDIA_UNVERIFIED")
    return file, meta


def _media_products(stage, output, source_file, source_url, kinds, ytdlp, ffmpeg,
                    ffprobe, runner, remaining, artifacts, fail):
    combined = {"video", "audio"} <= kinds
    selection = "bv*+ba/b/bv*" if "video" in kinds else "ba/b"
    try:
        file, streams, meta, raw = _acquire_av(stage, source_file, selection, ytdlp, ffmpeg,
                                               ffprobe, runner, remaining, compare_audio=combined)
    except MediaError as error:
        if not combined or (str(error) not in {"MEDIA_DOWNLOAD_FAILED", "MEDIA_UNVERIFIED"}
                            and not error.separate_audio_unattempted):
            raise
        # A failed video transfer or verification cannot invalidate an
        # independent audio-only stream. Do not retry the video's format.
        fail("video", error)
        try:
            standalone, meta = _native_audio(stage, source_file, ytdlp, ffmpeg,
                                               ffprobe, runner, remaining)
            artifacts.append(_publish(standalone, output, _source_stem(source_url, meta),
                                      "audio", standalone.suffix[1:], remaining))
        except MediaError as audio_error:
            fail("audio", audio_error)
        return

    has_video = any(s.get("codec_type") == "video"
                    and s.get("disposition", {}).get("attached_pic") != 1 for s in streams)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    stem = _source_stem(source_url, meta)
    if "video" in kinds:
        try:
            if not has_video:
                raise MediaError("VIDEO_UNAVAILABLE")
            if not audio and meta.get("acodec") not in (None, "NA", "none"):
                raise MediaError("AUDIO_TRACK_MISSING")
            artifacts.append(_publish(file, output, stem, "video", file.suffix[1:], remaining))
        except MediaError as error:
            fail("video", error)
    if "audio" in kinds:
        try:
            standalone = file
            if (combined and has_video and _has_audio_only_format(raw, "AVAILABLE")
                    and not _has_audio_only_format(raw, "SELECTED")):
                # The best video may already carry audio, causing yt-dlp's
                # video policy to skip a distinct preferred audio stream.
                standalone, _ = _native_audio(stage, source_file, ytdlp, ffmpeg,
                                               ffprobe, runner, remaining)
            elif not audio:
                raise MediaError("AUDIO_UNAVAILABLE")
            elif has_video or sum(s.get("codec_type") == "audio" for s in streams) > 1:
                standalone = stage / "audio.mka"
                _run([ffmpeg, "-v", "error", "-xerror", "-nostdin", "-i", str(file),
                      "-map", "0:a:0", "-map_metadata", "0", "-c", "copy",
                      "-fflags", "+bitexact", "-n", str(standalone)], remaining, runner)
                out_streams, out_duration = _streams(standalone, ffprobe, runner, remaining)
                _duration(out_duration, audio.get("duration"))
                if (len(out_streams) != 1 or out_streams[0].get("codec_type") != "audio"
                        or any(out_streams[0].get(key) != audio.get(key)
                               for key in ("codec_name", "channels"))):
                    raise MediaError("MEDIA_UNVERIFIED")
                # Input stream was decoded above; verify the output container too.
                _decode(standalone, ffmpeg, runner, remaining)
            artifacts.append(_publish(standalone, output, stem, "audio", standalone.suffix[1:],
                                      remaining))
        except MediaError as error:
            fail("audio", error)


def _source_stem(source_url, meta):
    key = hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:20]
    return f"{_safe_title(meta.get('title'), source_url)} [{key}]"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _head(url, remaining):
    # A generic downloader may start a progressive response just to identify
    # its type, even with --skip-download. HEAD requests no media body.
    opener = build_opener(_NoRedirect())
    request = Request(url, method="HEAD")
    try:
        with opener.open(request, timeout=min(15, remaining())) as response:
            return response.status, response.headers
    except HTTPError as error:
        with error:
            return error.code, error.headers
    except (OSError, URLError, ValueError):
        raise MediaError("SOURCE_TYPE_UNCONFIRMED") from None


def _subtitle_source_type(url, remaining):
    view_or_manifest = {
        "text/html", "application/xhtml+xml", "text/xml", "application/xml",
        "application/dash+xml", "application/vnd.apple.mpegurl",
        "application/x-mpegurl", "audio/mpegurl", "audio/x-mpegurl",
        "video/vnd.mpegurl", "application/vnd.ms-sstr+xml",
    }
    for _ in range(5):
        status, headers = _head(url, remaining)
        if status in (301, 302, 303, 307, 308) and headers.get("Location"):
            try:
                url = validate_source_url(urljoin(url, headers["Location"]))
            except MediaError:
                raise MediaError("SOURCE_TYPE_UNCONFIRMED") from None
            continue
        if status in (401, 403):
            raise MediaError("SOURCE_ACCESS_DENIED")
        if not 200 <= status < 300:
            raise MediaError("SOURCE_TYPE_UNCONFIRMED")
        mime = headers.get_content_type()
        if mime in view_or_manifest:
            return
        if mime.startswith(("video/", "audio/")) or mime == "application/ogg":
            raise MediaError("SUBTITLES_UNAVAILABLE")
        # An untyped response could be the media itself. No fallback GET
        # when the request only needs separately retrievable subtitles.
        raise MediaError("SOURCE_TYPE_UNCONFIRMED")
    raise MediaError("SOURCE_TYPE_UNCONFIRMED")


def _subtitle_products(stage, output, source_file, source_url, ytdlp, ffprobe,
                       runner, remaining, artifacts, fail):
    _subtitle_source_type(source_url, remaining)
    raw = _run(_tool_args(ytdlp, stage, source_file) +
               ["--skip-download", "--ignore-errors", "--write-subs", "--write-auto-subs",
                "--sub-langs", "all,-live_chat", "--sub-format", "vtt/srt/ass/best"],
               remaining, runner, download=True)
    meta = _one_meta(raw)
    selected = meta.get("requested_subtitles")
    if not selected or selected == "NA":
        raise MediaError("SUBTITLES_UNAVAILABLE")
    if not isinstance(selected, dict):
        raise MediaError("SUBTITLES_UNVERIFIED")
    stem = _source_stem(source_url, meta)
    incomplete = False
    for language, item in sorted(selected.items()):
        suffix = item.get("ext", "") if isinstance(item, dict) else ""
        if (not isinstance(suffix, str) or not _COMPONENT.fullmatch(suffix)
                or not _COMPONENT.fullmatch(language)):
            incomplete = True
            continue
        file = stage / f"source.{language}.{suffix}"
        try:
            if (not file.is_file() or file.is_symlink()
                    or file.with_name(file.name + ".part").exists()
                    or file.with_name(file.name + ".ytdl").exists()):
                raise MediaError("SUBTITLES_UNVERIFIED")
            streams, _ = _streams(file, ffprobe, runner, remaining, subtitles=True)
            if not any(s.get("codec_type") == "subtitle" and
                       str(s.get("nb_read_packets", "")).isdigit() and
                       int(s["nb_read_packets"]) > 0 for s in streams):
                raise MediaError("SUBTITLES_UNVERIFIED")
            # yt-dlp selects one per language and prefers a manual track.
            artifacts.append(_publish(file, output, stem, "subtitles",
                                      f"{language}.{suffix}", remaining))
        except MediaError as error:
            if str(error) == "TIME_BUDGET_EXHAUSTED":
                raise
            incomplete = True
    if incomplete:
        fail("subtitles", MediaError("SUBTITLES_INCOMPLETE"))


def download_media(source_url, media, output_dir, *, ytdlp=None, runner=subprocess.run,
                   timeout=MAX_RUNTIME_SECONDS):
    """Return verified local artifacts and safe reasons for missing products."""
    started = time.monotonic()
    if (not isinstance(media, (list, tuple)) or not media
            or not all(isinstance(kind, str) and kind in MEDIA_KINDS for kind in media)):
        raise MediaError("INPUT_INVALID")
    if type(timeout) not in (float, int) or not 0 < timeout <= MAX_RUNTIME_SECONDS:
        raise MediaError("TIME_BUDGET_INVALID")
    deadline = started + timeout
    validate_source_url(source_url)
    kinds = set(media)
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    ytdlp = ytdlp or shutil.which("yt-dlp")
    if not ffprobe or not ytdlp or not os.path.isabs(ytdlp) or (kinds - {"subtitles"} and not ffmpeg):
        raise MediaError("MEDIA_RUNTIME_UNAVAILABLE")
    output = Path(output_dir).absolute()
    try:
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        if output.is_symlink() or any(output.iterdir()):
            raise MediaError("OUTPUT_CONFLICT")
    except OSError:
        raise MediaError("OUTPUT_UNAVAILABLE") from None

    def remaining():
        available = deadline - time.monotonic()
        if available <= 0:
            raise MediaError("TIME_BUDGET_EXHAUSTED")
        return available

    artifacts, failures = [], []

    def fail(kind, error):
        failures.append({"kind": kind, "code": str(error)})

    try:
        with tempfile.TemporaryDirectory(prefix=".media-", dir=output) as temporary:
            stage = Path(temporary)
            source_file = stage / "_source"
            source_file.write_text(source_url + "\n", encoding="utf-8")
            source_file.chmod(0o600)
            av = kinds - {"subtitles"}
            if av:
                av_stage = stage / "av"
                av_stage.mkdir()
                try:
                    _media_products(av_stage, output, source_file, source_url, av, ytdlp,
                                    ffmpeg, ffprobe, runner, remaining, artifacts, fail)
                except MediaError as error:
                    for kind in MEDIA_KINDS:
                        if kind in av:
                            fail(kind, error)
            if "subtitles" in kinds:
                sub_stage = stage / "sub"
                sub_stage.mkdir()
                try:
                    _subtitle_products(sub_stage, output, source_file, source_url, ytdlp, ffprobe,
                                       runner, remaining, artifacts, fail)
                except MediaError as error:
                    fail("subtitles", error)
    except OSError:
        raise MediaError("OUTPUT_UNAVAILABLE") from None
    return {"artifacts": artifacts, "failures": failures}
