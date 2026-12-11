"""Media pipeline tests use a fake downloader/ffmpeg, with no network."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
import media_download as media


class FakeRunner:
    def __init__(self, kind):
        self.kind = kind
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[0].endswith("fake-yt-dlp"):
            batch = Path(argv[argv.index("--batch-file") + 1])
            self.asserted_url = batch.read_text(encoding="utf-8").strip()
            output = Path(argv[argv.index("--paths") + 1])
            (output / ("source.webm" if self.kind == "audio" else "source.mp4")).write_bytes(b"source")
        elif argv[0].endswith("ffmpeg"):
            if "-map" in argv:
                Path(argv[-1]).write_bytes(b"opus fixture")
        elif argv[0].endswith("ffprobe"):
            streams = ([{"codec_type": "audio", "codec_name": "opus", "channels": 1}]
                       if self.kind == "audio" else
                       [{"codec_type": "video", "codec_name": "h264"},
                        {"codec_type": "audio", "codec_name": "aac", "channels": 2}])
            return subprocess.CompletedProcess(argv, 0,
                                               json.dumps({"format": {"duration": "4.0"},
                                                           "streams": streams}).encode())
        return subprocess.CompletedProcess(argv, 0, b"")


class MediaDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.ytdlp = self.root / "fake-yt-dlp"
        self.ytdlp.write_text("fixture", encoding="ascii")

    def tearDown(self):
        self.temp.cleanup()

    @unittest.skipUnless(media.shutil.which("ffmpeg") and media.shutil.which("ffprobe"), "requires FFmpeg")
    def test_real_opus_is_byte_identical_for_same_source(self):
        source = self.root/"source.wav"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","sine=frequency=440:duration=1",
                        "-c:a","pcm_s16le",str(source)],check=True)
        first = media.extract_audio(source,self.root/"first.opus")
        second = media.extract_audio(source,self.root/"second.opus")
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual((self.root/"first.opus").read_bytes(),(self.root/"second.opus").read_bytes())

    def test_runtime_uses_native_version_flag_for_ffmpeg_and_ffprobe(self):
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, b"")
        for command in ("/usr/bin/ffmpeg", "/usr/bin/ffprobe", "/usr/bin/yt-dlp"):
            self.assertEqual(command, media._tool(command, runner=run))
        self.assertEqual([
            ["/usr/bin/ffmpeg", "-version"],
            ["/usr/bin/ffprobe", "-version"],
            ["/usr/bin/yt-dlp", "--version"],
        ], calls)

    def test_source_validation_allows_signed_https_but_rejects_private_targets(self):
        value = "https://media.example.org/stream.m3u8?sig=synthetic"
        self.assertEqual(value, media.validate_source_url(value, resolve=False))
        for value in ("http://media.example.org/a", "https://user@example.org/a",
                      "https://127.0.0.1/a", "https://localhost/a",
                      "https://media.example.org:8443/a"):
            with self.subTest(value=value), self.assertRaises(media.MediaError):
                media.validate_source_url(value, resolve=False)

    def test_video_download_hides_signed_source_and_writes_verified_receipt(self):
        runner = FakeRunner("video")
        output = self.root / "video"
        url = "https://media.example.org/watch?id=private-token"
        with patch.object(media, "validate_source_url", side_effect=lambda value, **kwargs: value), \
                patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            first = media.download_media(url, "video", output, ytdlp=str(self.ytdlp),
                                         runner=runner)
            second = media.download_media(url, "video", output, ytdlp=str(self.ytdlp),
                                          runner=runner)
        self.assertEqual("downloaded", first["status"])
        self.assertEqual("reused", second["status"])
        self.assertEqual(url, runner.asserted_url)
        self.assertNotIn(url, (output / "media-receipt.json").read_text())
        self.assertEqual(1, sum(call[0].endswith("fake-yt-dlp") for call in runner.calls))
        self.assertIn("--format", runner.calls[0])
        self.assertIn("--merge-output-format", runner.calls[0])

    def test_audio_is_reencoded_to_opus_mono_and_decoded(self):
        runner = FakeRunner("audio")
        output = self.root / "audio"
        with patch.object(media, "validate_source_url", side_effect=lambda value, **kwargs: value), \
                patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            result = media.download_media("https://media.example.org/a", "audio", output,
                                          ytdlp=str(self.ytdlp), runner=runner)
        self.assertEqual("downloaded", result["status"])
        self.assertEqual(["source.normalized.opus"],
                         [item["path"] for item in result["artifacts"]])
        convert = next(call for call in runner.calls if call[0].endswith("ffmpeg") and "-map" in call)
        self.assertEqual("1", convert[convert.index("-ac") + 1])
        self.assertEqual("16k", convert[convert.index("-b:a") + 1])
        self.assertTrue(any(call[0].endswith("ffmpeg") and "-f" in call and "null" in call
                            for call in runner.calls))

    def test_extract_audio_from_existing_video_without_downloader(self):
        source = self.root / "video.mp4"
        source.write_bytes(b"verified video")
        target = self.root / "audio.opus"
        runner = FakeRunner("audio")
        with patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            result = media.extract_audio(source, target, runner=runner)
            self.assertEqual("audio.opus", result["path"])
            self.assertEqual(b"opus fixture", target.read_bytes())
            self.assertEqual(b"verified video", source.read_bytes())
            self.assertFalse(any("yt-dlp" in call[0] for call in runner.calls))
            with self.assertRaisesRegex(media.MediaError, "OUTPUT_CONFLICT"):
                media.extract_audio(source, target, runner=runner)
        self.assertEqual(1, sum("-map" in call for call in runner.calls))

    def test_receipt_reuse_requires_same_media_kind_and_subtitle_selection(self):
        runner = FakeRunner("video")
        output = self.root / "video"
        url = "https://media.example.org/watch?id=sample"
        with patch.object(media, "validate_source_url", side_effect=lambda value, **kwargs: value), \
                patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            media.download_media(url, "video", output, ytdlp=str(self.ytdlp), runner=runner)
            for kind, subtitles in (("audio", False), ("video", True)):
                with self.subTest(kind=kind, subtitles=subtitles):
                    with self.assertRaisesRegex(media.MediaError, "OUTPUT_CONFLICT"):
                        media.download_media(url, kind, output, subtitles=subtitles,
                                             ytdlp=str(self.ytdlp), runner=runner)
        self.assertEqual(1, sum(call[0].endswith("fake-yt-dlp") for call in runner.calls))

    def test_incomplete_or_different_receipt_is_not_reused(self):
        runner = FakeRunner("video")
        output = self.root / "video"
        with patch.object(media, "validate_source_url", side_effect=lambda value, **kwargs: value), \
                patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            media.download_media("https://media.example.org/a", "video", output,
                                 ytdlp=str(self.ytdlp), runner=runner)
            (output / "source.mp4").write_bytes(b"changed")
            with self.assertRaisesRegex(media.MediaError, "OUTPUT_CONFLICT"):
                media.download_media("https://media.example.org/a", "video", output,
                                     ytdlp=str(self.ytdlp), runner=runner)

    def test_receipt_reuse_rejects_untracked_files(self):
        runner = FakeRunner("video")
        output = self.root / "video"
        with patch.object(media, "validate_source_url", side_effect=lambda value, **kwargs: value), \
                patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            media.download_media("https://media.example.org/a", "video", output,
                                 ytdlp=str(self.ytdlp), runner=runner)
            (output / "untracked.bin").write_bytes(b"untracked")
            with self.assertRaisesRegex(media.MediaError, "OUTPUT_CONFLICT"):
                media.download_media("https://media.example.org/a", "video", output,
                                     ytdlp=str(self.ytdlp), runner=runner)

    def test_opus_source_uses_distinct_encoded_path(self):
        class OpusSourceRunner(FakeRunner):
            def __call__(self, argv, **kwargs):
                if argv[0].endswith("fake-yt-dlp"):
                    output = Path(argv[argv.index("--paths") + 1])
                    (output / "source.opus").write_bytes(b"source opus")
                    return subprocess.CompletedProcess(argv, 0, b"")
                return super().__call__(argv, **kwargs)

        runner = OpusSourceRunner("audio")
        output = self.root / "audio"
        with patch.object(media, "validate_source_url", side_effect=lambda value, **kwargs: value), \
                patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            result = media.download_media("https://media.example.org/a", "audio", output,
                                          ytdlp=str(self.ytdlp), runner=runner)
        self.assertEqual(["source.normalized.opus"],
                         [item["path"] for item in result["artifacts"]])
        self.assertFalse((output / "source.opus").exists())

    def test_stable_source_identity_reuses_verified_artifacts_across_signed_url_changes(self):
        runner = FakeRunner("video")
        output = self.root / "video"
        identity = "a" * 64
        with patch.object(media, "validate_source_url", side_effect=lambda value, **kwargs: value), \
                patch.object(media.shutil, "which", side_effect=lambda name: "/usr/bin/" + name):
            first = media.download_media(
                "https://media.example.org/watch?id=1&sig=old", "video", output,
                ytdlp=str(self.ytdlp), runner=runner, source_identity_sha256=identity)
            second = media.download_media(
                "https://media.example.org/watch?id=1&sig=new", "video", output,
                ytdlp=str(self.ytdlp), runner=runner, source_identity_sha256=identity)
        self.assertEqual("downloaded", first["status"])
        self.assertEqual("reused", second["status"])
        self.assertEqual(1, sum(call[0].endswith("fake-yt-dlp") for call in runner.calls))


if __name__ == "__main__":
    unittest.main()
