"""Synthetic Feishu exporter tests; no real document, login, or network."""
from contextlib import redirect_stderr
import json
import os
from io import BytesIO, StringIO
from pathlib import Path
import sys
import shutil
import subprocess
import tempfile
import unittest

if sys.platform == "win32":
    raise unittest.SkipTest("Feishu exporter runs on POSIX runners")

from PIL import Image
from unittest.mock import patch, Mock
import zipfile

SCRIPTS = Path(__file__).resolve().parents[1] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
import artifact_task
from feishu_export import exporter
from feishu_export.client_vars import FETCH_CLIENT_VARS_FROM_PAGE_JS
from feishu_export.convert.fs_doc_adapter import adapt_fs_doc_payload
from feishu_export.convert.markdown import render_block_tree
from feishu_export.convert.palette import empty_palette


def fixture_png():
    output = BytesIO()
    Image.new("RGB", (2, 2), "white").save(output, format="PNG")
    return output.getvalue()


PNG = fixture_png()


def _text(value):
    return {"initialAttributedTexts": {
        "text": {"0": value}, "attribs": {"0": ""}}}


def _data(include_image=False, include_diagram=False):
    children = ["heading", "paragraph"]
    blocks = {
        "root": {"data": {"type": "page"}, "children": children},
        "heading": {"data": {"type": "heading1", "text": _text("Synthetic title")},
                    "parent_id": "root"},
        "paragraph": {"data": {"type": "text", "text": _text("Synthetic body")},
                      "parent_id": "root"},
    }
    if include_image:
        children.append("image")
        blocks["image"] = {"data": {"type": "image", "image": {
            "token": "synthetic-image-token", "name": "sample"}},
            "parent_id": "root"}
    if include_diagram:
        children.append("diagram")
        blocks["diagram"] = {"data": {"type": "diagram", "diagram": {
            "data": {"mxCellMap": {
                "cell": {"vertex": "1", "value": "Box", "style": "rounded=1;fillColor=#ffffff",
                         "mxGeometry": {"x": 0, "y": 0, "width": 80, "height": 40}},
            }, "mxCellList": ["cell"]}}}, "parent_id": "root"}
    return {"ok": True, "paginationComplete": True, "gaps": [], "objToken": "synthetic-object-token",
            "host": "tenant.feishu.cn", "title": "Synthetic title",
            "data": {"block_map": blocks, "block_sequence": children}}


class FakeContext:
    class Settings:
        default_timeout = 30_000

    _timeout_settings = Settings()

    def cookies(self, urls=None):
        return []


class FakePage:
    def __init__(self, data):
        self.data = data
        self.url = "about:blank"
        self.redirect_to = None
        self.context = FakeContext()

    def goto(self, url, **kwargs):
        self.url = self.redirect_to or url

    def evaluate(self, expression):
        return self.data

    def set_default_timeout(self, timeout):
        pass

    def wait_for_timeout(self, timeout):
        pass


class FeishuExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    @unittest.skipUnless(shutil.which("node"), "requires Node.js for actual page JavaScript")
    def test_page_response_shape_controls_real_export(self):
        initial = _data()["data"]
        valid_end = {"code": 0, "data": {"block_map": {}, "has_more": False}}
        malformed = [{"code": 0}, {"code": 0, "data": None}, {"code": 0, "data": {}},
                     {"code": 0, "data": {"block_map": {}}},
                     {"code": 0, "data": {"block_map": {}, "has_more": "false"}},
                     {"code": 0, "data": {"block_map": None, "has_more": False}}]
        # Exercise both main and skipped-subtree pagination with the actual JS.
        for branch, flags in [("main", {"has_more": True, "cursor": "next"}),
                              ("subtree", {"has_more": False, "skip_blocks": ["heading"]})]:
            first = {"code": 0, "data": {**initial, **flags}}
            for index, page in enumerate(malformed + [valid_end]):
                with self.subTest(branch=branch, page=page):
                    script = (
                        'global.location={href:"https://tenant.feishu.cn/docx/abcdefgh1234"};'
                        'global.document={title:"Fixture"};'
                        f'let first={json.dumps(first)}, next={json.dumps(page)}, calls=0;'
                        'global.fetch=async()=>({ok:true,json:async()=>++calls===1?first:next});'
                        f'({FETCH_CLIENT_VARS_FROM_PAGE_JS})().then(r=>console.log(JSON.stringify(r)));'
                    )
                    run = subprocess.run(["node", "-"], input=script, encoding="utf-8", capture_output=True,
                                         check=True, timeout=10)
                    data = json.loads(run.stdout)
                    target = self.root/f"{branch}-{index}"
                    if page == valid_end:
                        self.assertIs(data["paginationComplete"], True)
                        with patch.object(exporter, "extract_page_palette", return_value={}):
                            exporter.export_document(FakePage(data),
                                "https://tenant.feishu.cn/docx/abcdefgh1234", target)
                        self.assertTrue((target/"archive.zip").is_file())
                    else:
                        self.assertIs(data["paginationComplete"], False)
                        self.assertTrue(data["gaps"])
                        with self.assertRaisesRegex(exporter.FeishuExportError, "DOCUMENT_INCOMPLETE"):
                            exporter.export_document(FakePage(data),
                                "https://tenant.feishu.cn/docx/abcdefgh1234", target)
                        self.assertFalse((target/"archive.zip").exists())

    @unittest.skipUnless(shutil.which("node"), "requires Node.js for actual page JavaScript")
    def test_completed_pagination_still_requires_explicit_root_and_nested_body(self):
        initial = _data()["data"]
        blocks = initial["block_map"]
        blocks["root"]["children"] = ["heading", "paragraph", "missing-root"]
        blocks["paragraph"]["data"]["children"] = {"body": ["missing-nested"]}
        first = {"code": 0, "data": {**initial, "has_more": True, "cursor": "next"}}
        extra = {
            "missing-root": {"data": {"type": "text", "text": _text("Recovered root body")},
                             "parent_id": "root"},
            "missing-nested": {"data": {"type": "text", "text": _text("Recovered nested body")},
                               "parent_id": "paragraph"},
        }
        for missing in ("missing-root", "missing-nested", None):
            with self.subTest(missing=missing):
                last = {"code": 0, "data": {"has_more": False,
                         "block_map": {k: v for k, v in extra.items() if k != missing}}}
                script = (
                    'global.location={href:"https://tenant.feishu.cn/docx/abcdefgh1234"};'
                    'global.document={title:"Fixture"};'
                    f'let first={json.dumps(first)}, next={json.dumps(last)}, calls=0;'
                    'global.fetch=async()=>({ok:true,json:async()=>++calls===1?first:next});'
                    f'({FETCH_CLIENT_VARS_FROM_PAGE_JS})().then(r=>console.log(JSON.stringify(r)));'
                )
                run = subprocess.run(["node", "-"], input=script, encoding="utf-8",
                                     capture_output=True, check=True, timeout=10)
                data = json.loads(run.stdout)
                self.assertIs(data["paginationComplete"], True)
                target = self.root / (missing or "complete")
                archive = target / "archive.zip"
                with patch.object(exporter, "extract_page_palette", return_value={}):
                    if missing:
                        with self.assertRaisesRegex(exporter.FeishuExportError, "DOCUMENT_INCOMPLETE"):
                            exporter.export_document(FakePage(data),
                                                     "https://tenant.feishu.cn/docx/abcdefgh1234", target)
                        self.assertFalse(archive.exists())
                        self.assertFalse((target / "document.md").exists())
                    else:
                        exporter.export_document(FakePage(data),
                                                 "https://tenant.feishu.cn/docx/abcdefgh1234", target)
                        with zipfile.ZipFile(archive) as package:
                            body = package.read("document.md").decode()
                        self.assertIn("Recovered root body", body)
                        self.assertIn("Recovered nested body", body)

    def test_structure_timeout_is_not_an_access_error(self):
        url = "https://tenant.feishu.cn/docx/abcdefgh1234"
        for abort, code in [("timeout", "DOCUMENT_STRUCTURE_TIMEOUT"),
                            ("need-login", "AUTH_REQUIRED"),
                            ("unavailable", "DOCUMENT_UNAVAILABLE")]:
            with self.subTest(abort=abort):
                target = self.root / abort
                with self.assertRaisesRegex(exporter.FeishuExportError, "^" + code + "$"):
                    exporter.export_document(FakePage({"ok": False, "abort": abort,
                                                       "message": "synthetic private page detail"}),
                                             url, target)
                self.assertFalse((target / "archive.zip").exists())

    def test_body_check_preserves_non_body_children_and_parent_order(self):
        data = _data()
        blocks = data["data"]["block_map"]
        for name in ("heading", "file", "sheet", "board"):
            if name not in blocks:
                blocks["root"]["children"].append(name)
                blocks[name] = {"data": {"type": name}, "parent_id": "root"}
            blocks[name]["children"] = ["unfetched-metadata-child"]
        blocks["root"]["children"].extend(("quote", "list"))
        blocks["quote"] = {
            "data": {"type": "quote", "text": _text("Quote as inline text")},
            "children": ["unused-quote-child"],
        }
        blocks["list"] = {
            "data": {"type": "bullet", "text": _text("List item")},
            "children": ["missing-list-text"],
        }
        blocks["appended"] = {"data": {"type": "text", "text": _text("Parent-only inserted body")},
                              "parent_id": "root"}
        data["data"]["block_sequence"].append("appended")
        url = "https://tenant.feishu.cn/docx/abcdefgh1234"
        with patch.object(exporter, "extract_page_palette", return_value={}):
            with self.assertRaisesRegex(exporter.FeishuExportError, "DOCUMENT_INCOMPLETE"):
                exporter.export_document(FakePage(data), url, self.root / "missing-list")
            self.assertFalse((self.root / "missing-list" / "archive.zip").exists())
            blocks["missing-list-text"] = {"data": {"type": "text", "text": _text("Nested item")}}
            result = exporter.export_document(FakePage(data), url, self.root / "complete")
        with zipfile.ZipFile(result["package"]["path"]) as package:
            body = package.read("document.md").decode()
        self.assertIn("> Quote as inline text", body)
        self.assertIn("Nested item", body)
        self.assertTrue(body.endswith("Parent-only inserted body\n"))

    @unittest.skipUnless(shutil.which("node"), "requires Node.js for actual page JavaScript")
    def test_browser_structure_timer_reaches_the_distinct_failure(self):
        class SlowStructurePage(FakePage):
            def evaluate(self, expression):
                script = (
                    'global.location={href:"https://tenant.feishu.cn/docx/abcdefgh1234"};'
                    'global.document={title:"Fixture"};'
                    'global.fetch=()=>new Promise(()=>{});'
                    'const realTimer=setTimeout;'
                    'global.setTimeout=(fn,ms)=>realTimer(fn,ms===180000?15:ms);'
                    f'({expression})().then(r=>console.log(JSON.stringify(r)));'
                )
                run = subprocess.run(["node", "-"], input=script, encoding="utf-8",
                                     capture_output=True, check=True, timeout=5)
                return json.loads(run.stdout)

        target = self.root / "timer"
        with self.assertRaisesRegex(exporter.FeishuExportError, "DOCUMENT_STRUCTURE_TIMEOUT"):
            exporter.export_document(SlowStructurePage(None),
                                     "https://tenant.feishu.cn/docx/abcdefgh1234", target)
        self.assertFalse((target / "archive.zip").exists())

    def test_producer_for_both_task_modes_fails_with_no_artifact(self):
        missing = _data()
        missing["data"]["block_map"]["root"]["children"].append("not-returned")
        url = "https://tenant.feishu.cn/docx/abcdefgh1234"
        for mode in ("direct", "handoff"):
            for page_data, reason in ((missing, "DOCUMENT_INCOMPLETE"),
                                      ({"ok": False, "abort": "timeout"}, "DOCUMENT_STRUCTURE_TIMEOUT")):
                with self.subTest(mode=mode, reason=reason):
                    base = self.root / mode / reason
                    base.mkdir(parents=True)
                    root = base / "output"
                    root.mkdir()
                    request = base / "request.json"
                    request.write_text(json.dumps({"source_url": url, "destination_dir": "test/export"}))
                    runtime = base / "report.json"
                    argv = ["artifact_task.py", "produce", "feishu-export", str(request), str(root)]
                    with patch("playwright.sync_api.sync_playwright") as start, \
                         patch.object(exporter, "extract_page_palette", return_value={}), \
                         patch.dict(os.environ, {"TASK_RESULT_FILE": str(runtime),
                                                 "ARTIFACT_OUTPUT_MODE": mode}), \
                         patch.object(sys, "argv", argv), redirect_stderr(StringIO()) as stderr:
                        browser = start.return_value.__enter__.return_value.chromium.launch.return_value
                        browser.new_context.return_value.new_page.return_value = FakePage(page_data)
                        artifact_task.report.initialize(runtime)
                        self.assertEqual(artifact_task.main(), 2)
                    browser.new_context.return_value.close.assert_called_once()
                    browser.close.assert_called_once()
                    self.assertEqual(stderr.getvalue(), "ARTIFACT_TASK_FAILED:" + reason + "\n")
                    report = json.loads(runtime.read_text())
                    self.assertEqual((report["status"], report["stage"], report["reason"]),
                                     ("failed", "produce", reason))
                    self.assertEqual(report["artifact_count"], 0)
                    self.assertFalse(list(root.rglob("*.zip")))
                    self.assertFalse(list(root.rglob("document.md")))

    def test_partial_pagination_never_packages_document(self):
        for index, change in enumerate([
                {"paginationComplete":False,"gaps":[{"category":"pagination"}]},
                {"paginationComplete":False,"gaps":[]},
                {"paginationComplete":True,"gaps":[{"category":"subtree-pagination"}]},
                {"paginationComplete":None}]):
            data = {**_data(), **change}
            with self.subTest(change=change), self.assertRaisesRegex(exporter.FeishuExportError,"DOCUMENT_INCOMPLETE"):
                exporter.export_document(FakePage(data),
                    "https://tenant.feishu.cn/docx/abcdefgh1234", self.root/str(index))
            self.assertFalse((self.root/str(index)/"archive.zip").exists())

    def test_real_export_preserves_escaped_image_and_strips_query(self):
        data = _data(include_image=True)
        data["data"]["block_map"]["image"]["data"]["image"]["name"] = "a]b"
        with patch.object(exporter, "extract_page_palette", return_value={}), \
                patch.object(exporter, "_download", return_value=(PNG, "image/png")):
            result = exporter.export_document(FakePage(data),
                "https://tenant.feishu.cn/docx/abcdefgh1234?token=synthetic", self.root/"doc")
        with zipfile.ZipFile(result["package"]["path"]) as z:
            images = [n for n in z.namelist() if n.startswith("images/")]
            self.assertEqual(1, len(images))
            self.assertIn(images[0], z.read("document.md").decode())
            self.assertNotIn("?", json.loads(z.read("structure/meta.json"))["sourceUrl"])

    def test_unknown_blocks_fail(self):
        for kind, code in [("unknown", "DOCUMENT_UNSUPPORTED")]:
            data = _data()
            data["data"]["block_map"]["root"]["children"].append("bad")
            data["data"]["block_map"]["bad"] = {"data":{"type":kind},"parent_id":"root"}
            with patch.object(exporter, "extract_page_palette", return_value={}):
                with self.assertRaisesRegex(exporter.FeishuExportError, code):
                    exporter.export_document(FakePage(data),
                        "https://tenant.feishu.cn/docx/abcdefgh1234", self.root/kind)
            self.assertFalse((self.root/kind/"archive.zip").exists())

    def test_native_board_is_ignored_without_asset_request(self):
        data = _data()
        for bid, attrs in [("board1", {"token": "unused-board"}), ("board2", {})]:
            data["data"]["block_map"]["root"]["children"].append(bid)
            data["data"]["block_map"][bid] = {
                "data": {"type": "board", "board": attrs}, "parent_id": "root"}
        with patch.object(exporter, "extract_page_palette", return_value={}), \
                patch.object(exporter, "_download") as download:
            result = exporter.export_document(FakePage(data),
                "https://tenant.feishu.cn/docx/abcdefgh1234", self.root/"ignored-board")
        download.assert_not_called()
        self.assertEqual([], result["unsupported_blocks"])
        with zipfile.ZipFile(result["package"]["path"]) as archive:
            self.assertEqual(2, len(archive.namelist()))
            self.assertNotIn("unused-board", archive.read("document.md").decode())

    def test_corrupt_image_rejected(self):
        with self.assertRaisesRegex(ValueError, "ASSET_UNVERIFIED"):
            exporter.AssetSink(self.root).save_image(b"\x89PNG\r\n\x1a\nfixture", "image/png")

    def test_asset_requests_use_browser_cookie_jar_and_validate_redirects(self):
        page = Mock()
        response = Mock(status=200, ok=True, headers={})
        response.body.return_value = PNG
        page.request.get.return_value = response
        exporter._download_images(page, "tenant.feishu.cn", "obj",
            [{"token":"i","url":"https://other.feishu.cn/image.png"}], exporter.AssetSink(self.root))
        page.context.cookies.assert_not_called()
        self.assertNotIn("Cookie", page.request.get.call_args.kwargs["headers"])
        self.assertEqual(0, page.request.get.call_args.kwargs["max_redirects"])
        response.dispose.assert_called_once()
        page.request.get.reset_mock()
        page.request.get.return_value = Mock(status=302, headers={"location":"https://example.org/x"})
        with self.assertRaisesRegex(exporter.FeishuExportError, "ASSET_SOURCE_INVALID"):
            exporter._download(page, ["https://tenant.feishu.cn/image.png"], {})
        self.assertEqual(1, page.request.get.call_count)

    def test_native_docx_and_wiki_export_only_markdown_package(self):
        for path in ("/docx/abcdefgh1234", "/wiki/abcdefgh1234"):
            with self.subTest(path=path):
                output = self.root / path.split("/")[1]
                page = FakePage(_data())
                with patch.object(exporter, "extract_page_palette", return_value={}):
                    result = exporter.export_document(
                        page, "https://tenant.feishu.cn" + path, output)
                with zipfile.ZipFile(result["package"]["path"]) as archive:
                    self.assertEqual({"document.md", "structure/meta.json"},
                                     set(archive.namelist()))
                    body = archive.read("document.md").decode()
                    self.assertIn("# Synthetic title", body)
                    self.assertIn("Synthetic body", body)
                    self.assertEqual("Synthetic title",
                                     json.loads(archive.read("structure/meta.json"))["title"])
                    self.assertNotIn(".pdf", " ".join(archive.namelist()))
                    self.assertNotIn(".html", " ".join(archive.namelist()))

    def test_image_token_is_downloaded_and_referenced_locally(self):
        output = self.root / "doc"
        page = FakePage(_data(include_image=True))
        with patch.object(exporter, "extract_page_palette", return_value={}), \
                patch.object(exporter, "_download", return_value=(PNG, "image/png")):
            result = exporter.export_document(
                page, "https://tenant.feishu.cn/docx/abcdefgh1234", output)
        with zipfile.ZipFile(result["package"]["path"]) as archive:
            body = archive.read("document.md").decode()
            image_name = next(name for name in archive.namelist() if name.startswith("images/"))
            self.assertIn(image_name, body)
            self.assertEqual(PNG, archive.read(image_name))

    def test_repeated_image_token_downloads_once_and_shares_asset(self):
        data = _data(include_image=True)
        data["data"]["block_map"]["root"]["children"].append("image-copy")
        data["data"]["block_map"]["image-copy"] = {
            "data": {"type": "image", "image": {"token": "synthetic-image-token"}},
            "parent_id": "root"}
        data["data"]["block_sequence"].append("image-copy")
        page = FakePage(data)
        output = self.root / "doc-repeat"
        with patch.object(exporter, "extract_page_palette", return_value={}), \
                patch.object(exporter, "_download", return_value=(PNG, "image/png")) as download:
            exporter.export_document(
                page, "https://tenant.feishu.cn/docx/abcdefgh1234", output)
        self.assertEqual(1, download.call_count)
        with zipfile.ZipFile(output / "archive.zip") as archive:
            self.assertEqual(1, sum(name.startswith("images/") for name in archive.namelist()))

    def test_diagram_is_rendered_as_referenced_svg(self):
        output = self.root / "doc-diagram"
        page = FakePage(_data(include_diagram=True))
        with patch.object(exporter, "extract_page_palette", return_value={}):
            exporter.export_document(
                page, "https://tenant.feishu.cn/docx/abcdefgh1234", output)
        with zipfile.ZipFile(output / "archive.zip") as archive:
            name = next(name for name in archive.namelist() if name.endswith(".svg"))
            body = archive.read("document.md").decode()
            self.assertIn(name, body)
            self.assertIn("<svg", archive.read(name).decode())

    def test_login_redirect_and_non_feishu_source_fail_closed(self):
        page = FakePage(_data())
        with self.assertRaisesRegex(exporter.FeishuExportError, "SOURCE_INVALID"):
            exporter.export_document(page, "https://example.com/docx/abcdefgh1234",
                                     self.root / "out")
        page.redirect_to = "https://accounts.feishu.cn/login"
        with self.assertRaisesRegex(exporter.FeishuExportError, "AUTH_REQUIRED"):
            exporter.export_document(page, "https://tenant.feishu.cn/docx/abcdefgh1234",
                                     self.root / "auth")
        page.redirect_to = "https://example.org/login"
        with self.assertRaisesRegex(exporter.FeishuExportError, "SOURCE_REDIRECTED"):
            exporter.export_document(page, "https://tenant.feishu.cn/docx/abcdefgh1234",
                                     self.root / "redirect")

    def test_signed_doc_payload_adapter_preserves_markdown_text(self):
        payload = {"blocks": {
            "blockId": "root", "type": 1,
            "blockAttr": {"page": {"elements": [{"text_run": {"content": "Signed title"}}]}},
            "childrens": [
                {"blockId": "heading", "type": 3,
                 "blockAttr": {"heading1": {"elements": [{"text_run": {"content": "Chapter"}}]}}},
                {"blockId": "body", "type": 2,
                 "blockAttr": {"text": {"elements": [{"text_run": {
                     "content": "Body", "text_element_style": {"bold": True}}}]}}},
            ],
        }}
        adapted = adapt_fs_doc_payload(payload, empty_palette())
        markdown = render_block_tree(adapted["tree"])["markdown"]
        self.assertEqual("Signed title", adapted["title"])
        self.assertIn("# Chapter", markdown)
        self.assertIn("**Body**", markdown)

    def test_signed_payload_export_packages_only_referenced_assets(self):
        payload = {"blocks": {
            "blockId": "root", "type": 1,
            "blockAttr": {"page": {"elements": [{"text_run": {"content": "Signed title"}}]}},
            "childrens": [
                {"blockId": "heading", "type": 3,
                 "blockAttr": {"heading1": {"elements": [{"text_run": {"content": "Chapter"}}]}}},
                {"blockId": "image-block", "type": 27,
                 "blockAttr": {"image": {"token": "image-token", "name": "lesson image"}}},
                {"blockId": "board-block", "type": 43,
                 "blockAttr": {"board": {"token": "board-token"}}},
            ],
        }}
        png = PNG
        output = self.root / "signed"
        result = exporter.export_signed_payload(
            payload,
            "https://yitang.top/fs-doc/acl12345/doc12345?fromAcl=lesson-founder",
            output,
            image_assets={"image-token": (png, "image/png")},
            palette=empty_palette(),
        )
        with zipfile.ZipFile(result["package"]["path"]) as archive:
            self.assertEqual(3, len(archive.namelist()))
            self.assertIn("# Chapter", archive.read("document.md").decode())
            body = archive.read("document.md").decode()
            self.assertIn("![lesson image](<images/", body)
            self.assertNotIn("画板", body)
            self.assertNotIn("board-token", body)
            meta = json.loads(archive.read("structure/meta.json"))
            self.assertEqual("https://yitang.top/fs-doc/acl12345/doc12345", meta["sourceUrl"])
            self.assertEqual("Signed title", meta["title"])
            self.assertNotIn("fromAcl", meta["sourceUrl"])

    def test_signed_shared_image_url_preserves_distinct_token_identity(self):
        import hashlib
        from markdown_package import IMAGE
        url = "https://cdn.example.org/shared.png"
        payload = {"blocks": {
            "blockId": "root", "type": 1,
            "blockAttr": {"page": {"elements": [{"text_run": {"content": "Fixture"}}]}},
            "childrens": [
                {"blockId": "a", "type": 27, "blockAttr": {"image":
                    {"token":"fixture","cdnUrl":url,"name":"first"}}},
                {"blockId": "b", "type": 27, "blockAttr": {"image":
                    {"token":"fixture-long","cdnUrl":url,"name":"second"}}},
            ],
        }}
        rendered = render_block_tree(adapt_fs_doc_payload(payload,empty_palette())["tree"])
        self.assertEqual([url,url],[x["url"] for x in rendered["images"]])
        second = BytesIO()
        Image.new("RGB",(2,2),"black").save(second,format="PNG")
        result = exporter.export_signed_payload(
            payload,"https://yitang.top/fs-doc/acl12345/doc12345",self.root/"aliases",
            image_assets={"fixture":(PNG,"image/png"),"fixture-long":(second.getvalue(),"image/png")},
            palette=empty_palette())
        with zipfile.ZipFile(result["package"]["path"]) as archive:
            refs = [m.group(1) or m.group(2) for m in IMAGE.finditer(archive.read("document.md").decode())]
            self.assertEqual(["images/"+hashlib.sha256(t.encode()).hexdigest()+".png"
                              for t in ("fixture","fixture-long")],refs)
            self.assertEqual(PNG,archive.read(refs[0]))
            self.assertEqual(second.getvalue(),archive.read(refs[1]))

    def test_image_replacement_does_not_modify_body_or_prefixes(self):
        raw = "feishu-asset://a ![first](<feishu-asset://a>) ![long](<feishu-asset://ab>)"
        self.assertEqual("feishu-asset://a ![first](<images/one.png>) ![long](<images/two.png>)",
            exporter._replace_image_references(raw,{"feishu-asset://a":"images/one.png",
                                                    "feishu-asset://ab":"images/two.png"}))

    def test_signed_payload_export_rejects_missing_referenced_image(self):
        payload = {"blocks": {
            "blockId": "root", "type": 1,
            "blockAttr": {"page": {"elements": [{"text_run": {"content": "Signed title"}}]}},
            "childrens": [{"blockId": "image-block", "type": 27,
                           "blockAttr": {"image": {"token": "missing-image"}}}],
        }}
        with self.assertRaisesRegex(exporter.FeishuExportError, "ASSET_DOWNLOAD_FAILED"):
            exporter.export_signed_payload(
                payload, "https://yitang.top/fs-doc/acl12345/doc12345",
                self.root / "missing", palette=empty_palette())


if __name__ == "__main__":
    unittest.main()
