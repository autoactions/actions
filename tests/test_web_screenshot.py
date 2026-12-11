"""Screenshot flow tests use a fake Playwright adapter and synthetic PNG bytes."""
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest.mock import patch, Mock

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
import web_screenshot as screenshot


def png_chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload +
            struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))


PNG = (b"\x89PNG\r\n\x1a\n" +
       png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 3, 8, 6, 0, 0, 0)) +
       png_chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00" * 8) * 3)) +
       png_chunk(b"IEND", b""))


class Route:
    def __init__(self):
        self.continued = False
        self.aborted = False

    def continue_(self):
        self.continued = True

    def abort(self):
        self.aborted = True


class Request:
    def __init__(self, url):
        self.url = url


class FakePage:
    def route(self, pattern, handler):
        self.handler = handler

    def set_default_navigation_timeout(self, timeout):
        self.timeout = timeout

    def goto(self, url, **kwargs):
        self.url = url
        route = Route()
        self.handler(route, Request(url))
        if not route.continued:
            raise AssertionError("destination request blocked")
        return Mock(ok=True, status=200)

    def screenshot(self, path, **kwargs):
        Path(path).write_bytes(PNG)


class FakeContext:
    def __init__(self):
        self.page = FakePage()
        self.closed = False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.context = FakeContext()
        self.closed = False

    def new_context(self, **kwargs):
        self.context_options = kwargs
        return self.context

    def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self):
        self.browser = FakeBrowser()

    def launch(self, **kwargs):
        self.options = kwargs
        return self.browser


class FakePlaywright:
    def __init__(self):
        self.chromium = FakeChromium()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class WebScreenshotTests(unittest.TestCase):
    def test_http_error_is_not_success(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(FakePage, "goto", return_value=Mock(ok=False, status=403)):
            with self.assertRaisesRegex(screenshot.ScreenshotError, "PAGE_HTTP_ERROR"):
                screenshot.capture_screenshot("https://example.org/page", Path(tmp)/"shot.png",
                                              playwright_factory=lambda: FakePlaywright())
            self.assertFalse((Path(tmp)/"shot.png").exists())

    def test_prepare_fresh_environment_reuses_installed_chrome(self):
        with tempfile.TemporaryDirectory() as temporary:
            calls = []

            def run(argv, **kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, b"")

            with patch.object(screenshot.subprocess, "run", side_effect=run), \
                    patch.object(screenshot.shutil, "which", return_value="/usr/bin/google-chrome-stable"):
                screenshot.prepare_playwright(Path(temporary) / "fresh")
            self.assertEqual(["-m", "venv"], calls[0][1:3])
            self.assertTrue(any("playwright==" + screenshot.PLAYWRIGHT_VERSION in call for call in calls))
            self.assertFalse(any("chromium" in call for call in calls))

    def test_prepare_fresh_environment_without_chrome_installs_chromium(self):
        with tempfile.TemporaryDirectory() as temporary:
            calls = []

            def run(argv, **kwargs):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, b"")

            with patch.object(screenshot.subprocess, "run", side_effect=run), \
                    patch.object(screenshot.shutil, "which", return_value=None):
                screenshot.prepare_playwright(Path(temporary) / "fresh")
            self.assertEqual(["-m", "venv"], calls[0][1:3])
            self.assertEqual(["-m", "playwright", "install", "chromium"], calls[-1][1:])

    def test_rejects_http_and_private_targets(self):
        for url in ("http://example.org", "https://127.0.0.1", "https://localhost/a"):
            with self.subTest(url=url), self.assertRaises(screenshot.ScreenshotError):
                screenshot.validate_url(url, resolve=False)

    def test_blocks_non_https_subresource(self):
        route = Route()
        screenshot._private_request(route, Request("http://127.0.0.1/secret"))
        self.assertTrue(route.aborted)
        self.assertFalse(route.continued)

    def test_rejects_truncated_or_corrupt_png(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "broken.png"
            path.write_bytes(PNG[:-5])
            with self.assertRaisesRegex(screenshot.ScreenshotError, "SCREENSHOT_UNVERIFIED"):
                screenshot._verify_png(path)

    def test_captures_verified_png_in_disposable_profile_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "page.png"
            play = FakePlaywright()
            with patch.object(screenshot, "validate_url", side_effect=lambda value: value):
                result = screenshot.capture_screenshot(
                    "https://example.org/page", output, playwright_factory=lambda: play)
            self.assertEqual(output.stat().st_size, result["size"])
            self.assertEqual(b"\x89PNG\r\n\x1a\n", output.read_bytes()[:8])
            self.assertTrue(play.chromium.browser.closed)
            self.assertTrue(play.chromium.browser.context.closed)
            self.assertEqual({"accept_downloads": False, "ignore_https_errors": False},
                             play.chromium.browser.context_options)
            with self.assertRaisesRegex(screenshot.ScreenshotError, "OUTPUT_EXISTS"):
                with patch.object(screenshot, "validate_url", side_effect=lambda value: value):
                    screenshot.capture_screenshot(
                        "https://example.org/page", output,
                        playwright_factory=lambda: FakePlaywright())


if __name__ == "__main__":
    unittest.main()
