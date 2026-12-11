#!/usr/bin/env python3
"""Capture a public HTTPS page without reusing the personal browser profile.

Playwright and Chromium are prepared only when explicitly requested. This
local Session tool is not a substitute for the network isolation required by
a public GitHub Task.
"""
import ipaddress
import os
from pathlib import Path
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import zlib
from urllib.parse import urlsplit

PLAYWRIGHT_VERSION = "1.59.0"
MAX_URL = 4096
MAX_PAGE_TIMEOUT_MS = 60_000
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 25_000_000


class ScreenshotError(ValueError):
    """Safe failure codes; never include page URL or content."""


def validate_url(value, resolve=True):
    if not isinstance(value, str) or not value or len(value) > MAX_URL:
        raise ScreenshotError("SOURCE_INVALID")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
                parsed.password or parsed.port not in (None, 443) or parsed.fragment or
                any(ord(c) < 32 for c in value)):
            raise ScreenshotError("SOURCE_INVALID")
        host = parsed.hostname.rstrip(".").lower()
        if (host in {"localhost", "localhost.localdomain"} or
                host.endswith((".local", ".localhost", ".internal", ".test", ".invalid", ".onion"))):
            raise ScreenshotError("SOURCE_INVALID")
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            addresses = ([ipaddress.ip_address(row[4][0]) for row in
                          socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
                         if resolve else [])
        if addresses and any(not address.is_global for address in addresses):
            raise ScreenshotError("SOURCE_INVALID")
    except ScreenshotError:
        raise
    except (ValueError, UnicodeError, OSError):
        raise ScreenshotError("SOURCE_INVALID") from None
    return value


def _private_request(route, request):
    """Block browser requests to non-HTTPS or private targets, including redirects."""
    try:
        validate_url(request.url)
        route.continue_()
    except ScreenshotError:
        route.abort()


def prepare_playwright(home=None, timeout=180):
    """Install the pinned Python package and browser only when explicitly called."""
    base = Path(home or Path.home() / ".local/share/session-actions/screenshot")
    venv = base / "venv"
    python = venv / "bin/python"
    browser = base / "browsers"
    try:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        base.chmod(0o700)
        version = None
        if python.is_file():
            version = subprocess.run([str(python), "-c",
                                      "import playwright; from importlib.metadata import version; print(version('playwright'))"],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, timeout=10, check=False)
        if (version is None or version.returncode != 0 or
                version.stdout.decode("ascii", "ignore").strip() != PLAYWRIGHT_VERSION):
            if venv.exists():
                shutil.rmtree(venv)
            subprocess.run([sys.executable, "-m", "venv", str(venv)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout, check=True)
            subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                            "--no-input", "playwright==" + PLAYWRIGHT_VERSION],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout, check=True)
        if not shutil.which("google-chrome-stable"):
            subprocess.run([str(python), "-m", "playwright", "install", "chromium"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout, check=True,
                           env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(browser)})
        return str(python), str(browser)
    except Exception:
        raise ScreenshotError("BROWSER_UNAVAILABLE") from None


def _verify_png(path):
    """Validate PNG chunks, CRCs and complete image data without Pillow."""
    try:
        data = Path(path).read_bytes()
        if len(data) > MAX_IMAGE_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError()
        offset = 8
        chunks = 0
        width = height = bit_depth = color_type = interlace = None
        compressed = []
        saw_iend = False
        while offset < len(data):
            if len(data) - offset < 12:
                raise ValueError()
            size = struct.unpack_from(">I", data, offset)[0]
            kind = data[offset + 4:offset + 8]
            end = offset + 12 + size
            if end > len(data):
                raise ValueError()
            payload = data[offset + 8:offset + 8 + size]
            expected_crc = struct.unpack_from(">I", data, offset + 8 + size)[0]
            if zlib.crc32(kind + payload) & 0xFFFFFFFF != expected_crc:
                raise ValueError()
            if chunks == 0:
                if kind != b"IHDR" or size != 13:
                    raise ValueError()
                width, height, bit_depth, color_type, compression, filtering, interlace = struct.unpack(
                    ">IIBBBBB", payload)
                if (not width or not height or width * height > MAX_PIXELS or
                        compression != 0 or filtering != 0 or interlace != 0):
                    raise ValueError()
            elif kind == b"IHDR":
                raise ValueError()
            if kind == b"IDAT":
                compressed.append(payload)
            if kind == b"IEND":
                if size != 0 or end != len(data):
                    raise ValueError()
                saw_iend = True
                break
            offset = end
            chunks += 1
        bit_depths = {0: {1, 2, 4, 8, 16}, 2: {8, 16}, 3: {1, 2, 4, 8},
                      4: {8, 16}, 6: {8, 16}}
        bytes_per_pixel = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
        if (not saw_iend or not compressed or color_type not in bit_depths or
                bit_depth not in bit_depths[color_type]):
            raise ValueError()
        row_size = (width * bytes_per_pixel[color_type] * bit_depth + 7) // 8
        expected_size = height * (row_size + 1)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(b"".join(compressed), expected_size + 1)
        raw += decoder.flush()
        if (not decoder.eof or decoder.unused_data or len(raw) != expected_size or
                any(raw[row * (row_size + 1)] > 4 for row in range(height))):
            raise ValueError()
        return len(data)
    except (OSError, ValueError, TypeError, struct.error, zlib.error):
        raise ScreenshotError("SCREENSHOT_UNVERIFIED") from None


def capture_screenshot(url, output_file, full_page=True, timeout_ms=30_000,
                       playwright_factory=None):
    """Save one PNG using a disposable anonymous browser context."""
    validate_url(url)
    if type(full_page) is not bool or type(timeout_ms) is not int or not 1000 <= timeout_ms <= MAX_PAGE_TIMEOUT_MS:
        raise ScreenshotError("INPUT_INVALID")
    output_file = Path(output_file)
    try:
        output_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if output_file.exists() or output_file.is_symlink():
            raise ScreenshotError("OUTPUT_EXISTS")
        temp = tempfile.NamedTemporaryFile(prefix=".screenshot-", suffix=".png",
                                           dir=output_file.parent, delete=False)
        temp_path = Path(temp.name)
        temp.close()
        os.chmod(temp_path, 0o600)
        launch_options = {"headless": True}
        if playwright_factory is None:
            base = Path.home() / ".local/share/session-actions/screenshot"
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(base / "browsers"))
            for site_packages in (base / "venv/lib").glob("python*/site-packages"):
                sys.path.insert(0, str(site_packages))
            from playwright.sync_api import sync_playwright
            playwright_factory = sync_playwright
            if shutil.which("google-chrome-stable"):
                launch_options["channel"] = "chrome"
        with playwright_factory() as playwright:
            browser = playwright.chromium.launch(**launch_options)
            try:
                context = browser.new_context(accept_downloads=False,
                                              ignore_https_errors=False)
                try:
                    page = context.new_page()
                    page.route("**/*", _private_request)
                    page.set_default_navigation_timeout(timeout_ms)
                    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    if response is None or not response.ok:
                        raise ScreenshotError("PAGE_HTTP_ERROR")
                    page.screenshot(path=str(temp_path), full_page=full_page,
                                    animations="disabled", timeout=timeout_ms)
                finally:
                    context.close()
            finally:
                browser.close()
        info = temp_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ScreenshotError("SCREENSHOT_UNVERIFIED")
        size = _verify_png(temp_path)
        try:
            # Atomic create-only placement; don't replace an earlier screenshot.
            os.link(temp_path, output_file)
        except FileExistsError:
            raise ScreenshotError("OUTPUT_EXISTS") from None
        return {"path": str(output_file), "size": size}
    except ScreenshotError:
        raise
    except Exception:
        raise ScreenshotError("SCREENSHOT_FAILED") from None
    finally:
        try:
            if "temp_path" in locals():
                temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "prepare":
        try:
            python, _ = prepare_playwright()
            print("SCREENSHOT_RUNTIME_READY playwright=" + PLAYWRIGHT_VERSION)
            return 0
        except ScreenshotError as error:
            print("SCREENSHOT_RUNTIME_UNAVAILABLE:" + str(error), file=sys.stderr)
            return 2
    if len(sys.argv) not in (3, 4):
        print("SCREENSHOT_FAILED:USAGE", file=sys.stderr)
        return 2
    url, output = sys.argv[1:3]
    if len(sys.argv) == 4 and sys.argv[3] != "--viewport":
        print("SCREENSHOT_FAILED:USAGE", file=sys.stderr)
        return 2
    full_page = len(sys.argv) == 3
    try:
        if url == "-":
            url = sys.stdin.readline(MAX_URL + 2).rstrip("\r\n")
            if len(url) > MAX_URL or sys.stdin.read(1):
                raise ScreenshotError("SOURCE_INVALID")
        result = capture_screenshot(url, output, full_page=full_page)
        print("SCREENSHOT_VERIFIED bytes=" + str(result["size"]))
        return 0
    except ScreenshotError as error:
        print("SCREENSHOT_FAILED:" + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
