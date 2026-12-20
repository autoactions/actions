"""Public media producer tests; network fixtures are local and isolated."""
import hashlib
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
import media_download as media

PUBLIC = "https://media.example.org/watch?id=fixture"


class FakeRunner:
    def __init__(self, streams=("video", "audio"), subtitles=(), *, broken=False,
                 duration=4, media_error=None, subtitle_error=False):
        self.streams = streams
        self.subtitles = subtitles
        self.broken = broken
        self.duration = duration
        self.media_error = media_error
        self.subtitle_error = subtitle_error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        rc, out, err = 0, b"", b""
        if argv[0] == "/tools/yt-dlp":
            output = Path(argv[argv.index("--paths") + 1])
            self.source = Path(argv[argv.index("--batch-file") + 1]).read_text().strip()
            wants_subtitles = "--skip-download" in argv
            if wants_subtitles:
                expected = {language: {"ext": "vtt"} for language in self.subtitles}
                for language in self.subtitles:
                    if not self.subtitle_error or language == self.subtitles[0]:
                        (output / f"source.{language}.vtt").write_bytes(b"WEBVTT sample")
                out = self.line("META", {"title": "測試:標題", "requested_subtitles": expected})
            elif self.media_error:
                # The downloader may have left a seemingly complete file.
                (output / "source.mp4").write_bytes(b"untrusted")
                rc, err = 1, self.media_error
            else:
                path = output / "source.mp4"
                path.write_bytes(b"source")
                out = self.line("META", {"title": "測試:標題", "duration": self.duration,
                                          "acodec": "aac" if "audio" in self.streams else "none"})
                out += self.line("FILE", str(path))
        elif argv[0] == "/tools/ffprobe":
            path = Path(argv[-1])
            if path.suffix == ".vtt":
                streams = [{"codec_type": "subtitle", "nb_read_packets": "1"}]
            else:
                kinds = ("audio",) if path.suffix == ".mka" else self.streams
                streams = [{"codec_type": k, "codec_name": "aac" if k == "audio" else "h264",
                            "channels": 2 if k == "audio" else None} for k in kinds]
            out = json.dumps({"format": {"duration": "4.0"}, "streams": streams}).encode()
        elif argv[0] == "/tools/ffmpeg":
            if self.broken:
                rc = 1
            elif str(argv[-1]).endswith(".mka"):
                Path(argv[-1]).write_bytes(b"lossless remux")
        return subprocess.CompletedProcess(argv, rc, out, err)

    @staticmethod
    def line(prefix, value):
        return (prefix + ":" + json.dumps(value) + "\n").encode()


class MediaDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def download(self, kinds, runner, *, name="output", url=PUBLIC):
        with patch.object(media.socket, "getaddrinfo",
                          return_value=[(None, None, None, None, ("1.1.1.1", 443))]), \
                patch.object(media.shutil, "which", side_effect=lambda command: "/tools/" + command), \
                patch.object(media, "_subtitle_source_type"):
            return media.download_media(url, kinds, self.root / name, runner=runner)

    def test_combined_video_and_audio_share_download_and_keep_stereo_codec(self):
        runner = FakeRunner()
        result = self.download(["audio", "video", "audio"], runner)
        self.assertEqual([], result["failures"])
        self.assertEqual(["video", "audio"], [item["kind"] for item in result["artifacts"]])
        self.assertEqual(1, sum(call[0] == "/tools/yt-dlp" for call in runner.calls))
        remux = next(call for call in runner.calls if call[-1].endswith(".mka"))
        self.assertIn("copy", remux)
        self.assertNotIn("-ac", remux)
        for item in result["artifacts"]:
            path = self.root / "output" / item["path"]
            self.assertIn("測試", path.name)
            self.assertNotIn(":", path.name)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), item["sha256"])

    def test_silent_video_is_deliverable_but_requested_audio_is_missing(self):
        result = self.download(["video", "audio"], FakeRunner(("video",)))
        self.assertEqual(["video"], [item["kind"] for item in result["artifacts"]])
        self.assertEqual([{"kind": "audio", "code": "AUDIO_UNAVAILABLE"}], result["failures"])

    def test_audio_only_does_not_reencode_native_stream(self):
        runner = FakeRunner(("audio",))
        result = self.download(["audio"], runner)
        self.assertEqual([], result["failures"])
        self.assertEqual(1, len(result["artifacts"]))
        self.assertEqual(b"source", (self.root / "output" / result["artifacts"][0]["path"]).read_bytes())

    def test_subtitle_only_uses_skip_download_and_preserves_individual_success(self):
        runner = FakeRunner(subtitles=("zh-TW", "en"), subtitle_error=True)
        result = self.download(["subtitles"], runner)
        calls = [call for call in runner.calls if call[0] == "/tools/yt-dlp"]
        self.assertEqual(1, len(calls))
        self.assertIn("--skip-download", calls[0])
        self.assertEqual(["subtitles"], [item["kind"] for item in result["artifacts"]])
        self.assertEqual([{"kind": "subtitles", "code": "SUBTITLES_INCOMPLETE"}], result["failures"])

    def test_no_subtitles_is_distinct_from_success_and_does_not_erase_video(self):
        result = self.download(["video", "subtitles"], FakeRunner())
        self.assertEqual(["video"], [item["kind"] for item in result["artifacts"]])
        self.assertEqual([{"kind": "subtitles", "code": "SUBTITLES_UNAVAILABLE"}], result["failures"])

    def test_incomplete_download_is_never_delivered_even_if_file_exists(self):
        runner = FakeRunner(media_error=b"ERROR: fragment 2 not found")
        result = self.download(["video"], runner)
        self.assertEqual([], result["artifacts"])
        self.assertTrue(result["failures"])
        self.assertIn("--abort-on-unavailable-fragments", runner.calls[0])
        self.assertEqual([], list((self.root / "output").iterdir()))

    def test_known_duration_mismatch_and_decode_error_are_not_success(self):
        for name, runner in (("short", FakeRunner(duration=10)), ("broken", FakeRunner(broken=True))):
            with self.subTest(name=name):
                result = self.download(["video"], runner, name=name)
                self.assertFalse(result["artifacts"])
                self.assertEqual([{"kind": "video", "code": "MEDIA_UNVERIFIED"}], result["failures"])

    def test_distinct_sources_with_same_title_do_not_share_target(self):
        first = self.download(["video"], FakeRunner(), name="one")
        second = self.download(["video"], FakeRunner(), name="two",
                               url="https://different.example.org/watch?id=fixture")
        self.assertNotEqual(first["artifacts"][0]["path"], second["artifacts"][0]["path"])

    def test_producer_url_network_boundary_preserves_public_queries(self):
        self.assertEqual(PUBLIC, media.validate_source_url(PUBLIC, resolve=False))
        for url in ("http://media.example.org/a", "https://user@example.org/a",
                    "https://127.0.0.1/a", "https://localhost/a",
                    "https://media.example.org:8443/a",
                    "https://media.example.org/a#fragment"):
            with self.subTest(url=url), self.assertRaises(media.MediaError):
                media.validate_source_url(url, resolve=False)

    def test_access_denied_has_bounded_safe_diagnostic(self):
        runner = FakeRunner(media_error=b"ERROR: HTTP Error 403: https://hidden.example/?token=a")
        result = self.download(["video"], runner)
        self.assertEqual([{"kind": "video", "code": "SOURCE_ACCESS_DENIED"}], result["failures"])



@unittest.skipUnless(all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "yt-dlp", "openssl")),
                     "requires native media tools for isolated fixtures")
class NativeMediaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.www = self.root / "www"
        self.www.mkdir()
        self.requests = []
        self.denied = set()
        requests = self.requests
        denied = self.denied

        class Handler(SimpleHTTPRequestHandler):
            def send_head(self):
                if self.path in denied:
                    self.send_error(403)
                    return None
                return super().send_head()

            def log_request(self, code="-", size="-"):
                requests.append((self.command, self.path, code))

            def log_message(self, fmt, *args):
                pass

        ca, cert, key, csr = [self.root / name for name in ("ca.pem", "cert.pem", "key.pem", "req.pem")]
        ca_key = self.root / "ca.key"
        ext = self.root / "cert.conf"
        ext.write_text("subjectAltName=IP:127.0.0.1\n", encoding="ascii")
        self._tool(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=MediaFixtureCA", "-keyout", str(ca_key), "-out", str(ca)])
        self._tool(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                    "-subj", "/CN=127.0.0.1", "-keyout", str(key), "-out", str(csr)])
        self._tool(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey",
                    str(ca_key), "-CAcreateserial", "-days", "1", "-extfile", str(ext),
                    "-out", str(cert)])
        self.ca = str(ca)
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=self.www))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            thread.join()
            server.server_close()

        self.addCleanup(stop)
        self.loopback = f"https://127.0.0.1:{server.server_port}"
        self.ytdlp = shutil.which("yt-dlp")

    @staticmethod
    def _tool(argv):
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout

    def _run_fixture(self, file, kinds, *, name="output"):
        source = "https://media.example.org/" + file

        def local_fixture_only(argv, **kwargs):
            if argv[0] == self.ytdlp:
                input_file = Path(argv[argv.index("--batch-file") + 1])
                assert input_file.read_text() == source + "\n"
                input_file.write_text(self.loopback + "/" + file + "\n")
                env = kwargs["env"]
                env["SSL_CERT_FILE"] = self.ca
                env["REQUESTS_CA_BUNDLE"] = self.ca
                env["CURL_CA_BUNDLE"] = self.ca
                try:
                    return subprocess.run(argv, **kwargs)
                finally:
                    input_file.write_text(source + "\n")
            return subprocess.run(argv, **kwargs)

        # Validate the production URL normally apart from the synthetic DNS
        # response. Only the child invocation is routed to the fixture.
        head = media._head
        real_resolver = media.socket.getaddrinfo

        def fixture_head(url, remaining):
            if not url.startswith("https://media.example.org/"):
                raise AssertionError("fixture received unexpected target")
            with patch.dict(os.environ, {"SSL_CERT_FILE": self.ca}), \
                    patch.object(media.socket, "getaddrinfo", side_effect=real_resolver):
                return head(self.loopback + "/" + url.split("/", 3)[3], remaining)

        with patch.object(media.socket, "getaddrinfo",
                          return_value=[(None, None, None, None, ("1.1.1.1", 443))]), \
                patch.object(media, "_head", side_effect=fixture_head):
            return media.download_media(source, kinds, self.root / name, ytdlp=self.ytdlp,
                                        runner=local_fixture_only)

    def _make_mp4(self, *, audio=True, video=True, name="av.mp4"):
        argv = ["ffmpeg", "-hide_banner", "-v", "error"]
        if video:
            argv += ["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=2"]
        if audio:
            argv += ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
        if video:
            argv += ["-c:v", "mpeg4"]
        if audio:
            argv += ["-c:a", "aac", "-ac", "2"]
        self._tool(argv + [str(self.www / name)])

    def test_real_combined_remux_keeps_original_video_and_audio_codecs(self):
        self._make_mp4()
        result = self._run_fixture("av.mp4?item=42", ["video", "audio"])
        self.assertEqual([], result["failures"])
        self.assertEqual(2, len(result["artifacts"]))
        combined_requests = list(self.requests)
        self.assertTrue(any(method == "GET" and path == "/av.mp4?item=42" and code == 200
                            for method, path, code in combined_requests))
        self.requests.clear()
        self.assertEqual([], self._run_fixture("av.mp4?item=42", ["video"],
                                               name="control")["failures"])
        # The extractor performs an initial GET to detect a direct link.
        # A requested audio product must not cause another media GET.
        self.assertEqual(combined_requests, self.requests)
        for item in result["artifacts"]:
            file = self.root / "output" / item["path"]
            streams = json.loads(self._tool(["ffprobe", "-v", "error", "-show_entries",
                                            "stream=codec_type,codec_name,channels", "-of", "json",
                                            str(file)]))["streams"]
            audio = [s for s in streams if s["codec_type"] == "audio"]
            self.assertEqual([{"codec_type": "audio", "codec_name": "aac", "channels": 2}], audio)
            if item["kind"] == "video":
                self.assertEqual(2, len(streams))
                self.assertEqual((self.www / "av.mp4").read_bytes(), file.read_bytes())
            else:
                self.assertEqual(1, len(streams))

    def test_real_standalone_stream_copy_is_repeatable_and_keeps_metadata(self):
        self._tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=10:duration=2", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-c:a", "aac",
                    "-ac", "2", "-metadata", "title=Fixture metadata", str(self.www / "av.mp4")])
        files = []
        for name in ("first", "second"):
            result = self._run_fixture("av.mp4", ["video", "audio"], name=name)
            self.assertEqual([], result["failures"])
            audio = next(artifact for artifact in result["artifacts"] if artifact["kind"] == "audio")
            files.append(self.root / name / audio["path"])
        self.assertEqual(files[0].read_bytes(), files[1].read_bytes())
        observed = json.loads(self._tool(["ffprobe", "-v", "error", "-show_entries",
                                          "stream=codec_name,channels:format_tags=title",
                                          "-of", "json", str(files[0])]))
        self.assertEqual([{"codec_name": "aac", "channels": 2}], observed["streams"])
        self.assertEqual("Fixture metadata", observed["format"]["tags"]["title"])

    def test_native_separate_stream_webm_merge_is_repeatable(self):
        self._tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=10:duration=2", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=2", "-c:v", "libvpx-vp9", "-c:a", "libopus",
                    "-f", "dash", "-seg_duration", "1", "-adaptation_sets",
                    "id=0,streams=v id=1,streams=a", str(self.www / "streams.mpd")])
        checksums = []
        for name in ("first", "second"):
            self.requests.clear()
            result = self._run_fixture("streams.mpd", ["video", "audio"], name=name)
            self.assertEqual([], result["failures"])
            self.assertEqual(["video", "audio"], [item["kind"] for item in result["artifacts"]])
            item = result["artifacts"][0]
            segments = [path for method, path, status in self.requests
                        if method == "GET" and status == 200 and path != "/streams.mpd"]
            self.assertTrue(segments)
            self.assertEqual(len(segments), len(set(segments)))
            checksums.append(item["sha256"])
            streams = json.loads(self._tool(["ffprobe", "-v", "error", "-show_entries",
                                            "stream=codec_name", "-of", "json",
                                            str(self.root / name / item["path"])]))["streams"]
            self.assertCountEqual([{"codec_name": "vp9"}, {"codec_name": "opus"}], streams)
        self.assertEqual(checksums[0], checksums[1])

    def _make_mux_with_preferred_standalone(self, *, mux_audio=True):
        self._make_mp4(name="mux.mp4", audio=mux_audio)
        self._tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=880:duration=2", "-c:a", "libopus", "-b:a", "256k",
                    "-ac", "2", str(self.www / "preferred.webm")])
        launcher = self.root / "yt-dlp-fixture"
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import yt_dlp\n"
            "from yt_dlp.extractor.generic import GenericIE\n"
            "def extract(self, url):\n"
            "    base = url.rsplit('/', 1)[0]\n"
            "    return {'id':'stream-options','title':'Fixture','formats':[\n"
            "        {'format_id':'mux','url':f'{base}/mux.mp4','ext':'mp4','height':1080,\n"
            f"         'vcodec':'mp4v','acodec':{'mp4a' if mux_audio else 'none'!r},'abr':64}},\n"
            "        {'format_id':'preferred','url':f'{base}/preferred.webm','ext':'webm',\n"
            "         'vcodec':'none','acodec':'opus','abr':256}]}\n"
            "GenericIE._real_extract = extract\n"
            "yt_dlp.main()\n", encoding="utf-8")
        launcher.chmod(0o700)
        self.ytdlp = str(launcher)

    def test_native_combined_keeps_mux_video_and_prefers_independent_audio(self):
        self._make_mux_with_preferred_standalone()
        result = self._run_fixture("streams.html", ["video", "audio"])
        self.assertEqual([], result["failures"])
        products = {item["kind"]: self.root / "output" / item["path"] for item in result["artifacts"]}
        self.assertEqual((self.www / "mux.mp4").read_bytes(), products["video"].read_bytes())
        self.assertEqual((self.www / "preferred.webm").read_bytes(), products["audio"].read_bytes())
        self.assertCountEqual([("GET", "/mux.mp4", 200), ("GET", "/preferred.webm", 200)],
                              self.requests)

    def test_native_combined_keeps_video_if_preferred_audio_fails(self):
        self._make_mux_with_preferred_standalone()
        (self.www / "preferred.webm").unlink()
        result = self._run_fixture("streams.html", ["video", "audio"])
        self.assertEqual(["audio"], [item["kind"] for item in result["failures"]])
        self.assertEqual(["video"], [item["kind"] for item in result["artifacts"]])
        actual = self.root / "output" / result["artifacts"][0]["path"]
        self.assertEqual((self.www / "mux.mp4").read_bytes(), actual.read_bytes())

    def test_native_combined_keeps_audio_when_video_download_fails(self):
        self._make_mux_with_preferred_standalone()
        (self.www / "mux.mp4").unlink()
        result = self._run_fixture("streams.html", ["video", "audio"])
        self.assertEqual(["video"], [item["kind"] for item in result["failures"]])
        self.assertEqual(["audio"], [item["kind"] for item in result["artifacts"]])
        actual = self.root / "output" / result["artifacts"][0]["path"]
        self.assertEqual((self.www / "preferred.webm").read_bytes(), actual.read_bytes())

    def test_native_video_asset_denied_keeps_separate_public_audio(self):
        self._make_mux_with_preferred_standalone()
        self.denied.add("/mux.mp4")
        result = self._run_fixture("streams.html", ["video", "audio"])
        self.assertEqual([{"kind": "video", "code": "SOURCE_ACCESS_DENIED"}], result["failures"])
        self.assertEqual(["audio"], [item["kind"] for item in result["artifacts"]])
        actual = self.root / "output" / result["artifacts"][0]["path"]
        self.assertEqual((self.www / "preferred.webm").read_bytes(), actual.read_bytes())
        self.assertEqual([("GET", "/mux.mp4", 403), ("GET", "/preferred.webm", 200)],
                         self.requests)

    def test_native_source_access_denied_does_not_start_second_acquisition(self):
        self.denied.add("/streams.html")
        result = self._run_fixture("streams.html", ["video", "audio"])
        self.assertEqual([], result["artifacts"])
        self.assertEqual([{"kind": kind, "code": "SOURCE_ACCESS_DENIED"}
                          for kind in ("video", "audio")], result["failures"])
        self.assertEqual([("GET", "/streams.html", 403)], self.requests)

    def test_native_denied_selected_audio_is_not_retried(self):
        self._make_mux_with_preferred_standalone(mux_audio=False)
        self.denied.add("/preferred.webm")
        result = self._run_fixture("streams.html", ["video", "audio"])
        self.assertEqual([], result["artifacts"])
        self.assertEqual([{"kind": kind, "code": "SOURCE_ACCESS_DENIED"}
                          for kind in ("video", "audio")], result["failures"])
        self.assertEqual([("GET", "/mux.mp4", 200), ("GET", "/preferred.webm", 403)],
                         self.requests)

    def test_real_silent_video_and_native_audio_are_deliverable(self):
        self._make_mp4(audio=False, name="silent.mp4")
        self._make_mp4(video=False, name="sound.m4a")
        silent = self._run_fixture("silent.mp4", ["video", "audio"], name="silent")
        self.assertEqual(["video"], [artifact["kind"] for artifact in silent["artifacts"]])
        self.assertEqual([{"kind": "audio", "code": "AUDIO_UNAVAILABLE"}], silent["failures"])
        sound = self._run_fixture("sound.m4a", ["audio"], name="sound")
        self.assertEqual([], sound["failures"])
        self.assertEqual(1, len(sound["artifacts"]))
        self.assertEqual((self.www / "sound.m4a").read_bytes(),
                         (self.root / "sound" / sound["artifacts"][0]["path"]).read_bytes())

    def test_real_caption_only_downloads_no_video_bytes(self):
        self._make_mp4()
        (self.www / "page.html").write_text(
            '<title>公開字幕</title><video controls src="av.mp4">'
            '<track kind="subtitles" src="caption.vtt" srclang="zh-TW"></video>', encoding="utf-8")
        captions = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nFixture text.\n"
        (self.www / "caption.vtt").write_bytes(captions)
        result = self._run_fixture("page.html", ["subtitles"])
        self.assertEqual([], result["failures"])
        self.assertEqual(["subtitles"], [artifact["kind"] for artifact in result["artifacts"]])
        self.assertEqual(captions,
                         (self.root / "output" / result["artifacts"][0]["path"]).read_bytes())
        self.assertFalse(any(method == "GET" and path.startswith("/av.mp4")
                             for method, path, _ in self.requests))

    def test_native_subtitle_selection_prefers_manual_and_keeps_auto_only_language(self):
        # Supply synthetic extractor metadata, then use real yt-dlp selection,
        # transfer, and native subtitle verification. No provider is contacted.
        launcher = self.root / "yt-dlp-fixture"
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import yt_dlp\n"
            "from yt_dlp.extractor.generic import GenericIE\n"
            "def extract(self, url):\n"
            "    base = url.rsplit('/', 1)[0]\n"
            "    def track(name): return {'url': f'{base}/{name}.vtt', 'ext': 'vtt'}\n"
            "    return {'id':'captions', 'title':'Captions', 'formats': [\n"
            "        {'url':f'{base}/av.mp4','ext':'mp4','format_id':'video'}],\n"
            "        'subtitles':{'zh-TW':[track('manual-zh')]},\n"
            "        'automatic_captions':{'zh-TW':[track('auto-zh')], 'en':[track('auto-en')]}}\n"
            "GenericIE._real_extract = extract\n"
            "yt_dlp.main()\n", encoding="utf-8")
        launcher.chmod(0o700)
        self.ytdlp = str(launcher)
        (self.www / "synthetic.html").write_text("<title>Fixture</title>", encoding="utf-8")
        for name in ("manual-zh", "auto-zh", "auto-en"):
            (self.www / f"{name}.vtt").write_text(
                f"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n{name}\n", encoding="utf-8")
        result = self._run_fixture("synthetic.html", ["subtitles"])
        self.assertEqual([], result["failures"])
        self.assertEqual(2, len(result["artifacts"]))
        payloads = {(self.root / "output" / item["path"]).read_text().splitlines()[-1]
                    for item in result["artifacts"]}
        self.assertEqual({"manual-zh", "auto-en"}, payloads)
        self.assertCountEqual([("/manual-zh.vtt", 200), ("/auto-en.vtt", 200)],
                              [(path, code) for method, path, code in self.requests
                               if method == "GET"])

    def test_real_one_missing_caption_does_not_erase_other_caption(self):
        self._make_mp4()
        (self.www / "captions.html").write_text(
            '<title>Two captions</title><video src="av.mp4"><track kind="captions" '
            'src="missing.vtt" srclang="en"><track kind="captions" '
            'src="caption.vtt" srclang="zh-TW"></video>', encoding="utf-8")
        captions = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nFixture text.\n"
        (self.www / "caption.vtt").write_bytes(captions)
        result = self._run_fixture("captions.html", ["subtitles"])
        self.assertIn(("GET", "/missing.vtt", 404), self.requests)
        self.assertEqual([{"kind": "subtitles", "code": "SUBTITLES_INCOMPLETE"}], result["failures"])
        self.assertEqual(["subtitles"], [artifact["kind"] for artifact in result["artifacts"]])
        self.assertEqual(captions,
                         (self.root / "output" / result["artifacts"][0]["path"]).read_bytes())

    def test_real_multi_item_html_does_not_download_first_entry(self):
        self._make_mp4()
        (self.www / "collection.html").write_text(
            '<title>Collection</title><video src="av.mp4"></video>'
            '<video src="second.mp4"></video>', encoding="utf-8")
        result = self._run_fixture("collection.html", ["video"])
        self.assertFalse(result["artifacts"])
        self.assertEqual([{"kind": "video", "code": "SOURCE_NOT_SUPPORTED"}], result["failures"])
        self.assertFalse(any(method == "GET" and path.endswith(".mp4")
                             for method, path, _ in self.requests))

    def test_subtitle_only_direct_progressive_never_requests_media_body(self):
        self._tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000:duration=80",
                    "-c:a", "pcm_s16le", "-ac", "2", str(self.www / "direct.wav")])
        self.assertGreater((self.www / "direct.wav").stat().st_size, 15_000_000)
        result = self._run_fixture("direct.wav", ["subtitles"])
        self.assertEqual([], result["artifacts"])
        self.assertEqual([{"kind": "subtitles", "code": "SUBTITLES_UNAVAILABLE"}], result["failures"])
        self.assertEqual([("HEAD", "/direct.wav", 200)], self.requests)

    def test_real_hls_missing_middle_fragment_does_not_deliver_partial_file(self):
        self._tool(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=10:duration=3", "-c:v", "libx264", "-g", "10",
                    "-sc_threshold", "0", "-hls_time", "1", "-hls_list_size", "0",
                    "-hls_segment_filename", str(self.www / "segment%03d.ts"),
                    str(self.www / "stream.m3u8")])
        (self.www / "segment001.ts").unlink()
        result = self._run_fixture("stream.m3u8", ["video"])
        self.assertEqual([], result["artifacts"])
        self.assertTrue(result["failures"])
        self.assertIn(("GET", "/segment001.ts", 404), self.requests)
        self.assertEqual([], list((self.root / "output").iterdir()))


if __name__ == "__main__":
    unittest.main()
