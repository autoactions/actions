"""Exercise native download interaction using a real Chrome and offline fixture."""
import base64
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import notion_export as export
from test_notion_backup import ROOT, write_zip


@unittest.skipUnless(importlib.util.find_spec("playwright") and shutil.which("google-chrome"),
                     "Pinned Playwright and Chrome required for offline browser interaction")
class NativeBrowserTests(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        fixture = self.folder / "fixture.zip"
        write_zip(fixture)
        self.expected = fixture.read_bytes()
        self.pw = sync_playwright().start()
        self.addCleanup(self.pw.stop)
        self.browser = self.pw.chromium.launch(executable_path=shutil.which("google-chrome"),
                                               headless=True)
        self.addCleanup(self.browser.close)

    def context(self, nested=False, selected=True, format_name="Markdown 和 CSV",
                download=True, rename=False, unnamed=False, slug=False,
                view_name="Renamed view", wrong_view=False):
        sub_label = 'Different control' if rename else '包含子页面'
        if unnamed:
            switches = f'<div><div>{sub_label}</div><input type="checkbox" id="sub" role="switch"></div><div><div>为子页面创建文件夹</div><input type="checkbox" id="folders" role="switch" checked disabled></div>'
        else:
            switches = f'<label>{sub_label}<input type="checkbox" id="sub" role="switch"></label><label>为子页面创建文件夹<input type="checkbox" id="folders" role="switch" checked disabled></label>'
        view_id = "e" * 32 if wrong_view else ROOT["view_id"]
        slug_url = '/p/workspace/Actual-page-' + ROOT['id'] + '?v=' + view_id if slug or wrong_view else ''
        html = f"""<!doctype html><html><head><meta charset="utf-8"></head>
        <body><nav><div role="tablist" aria-label="Sidebar navigation"><div role="tab" aria-selected="true">Home</div></div></nav><main><h1>Actual page title</h1><div role="tablist"><div role="tab" aria-selected="{str(selected).lower()}">{view_name}</div></div></main>
        <button id="actions">操作</button>
        <div id="menu" role="listbox" hidden>
          <div role="option" id="choice">{'更多' if nested else '导出'}</div>
        </div>
        <div id="submenu" role="menu" hidden><div role="menuitem" id="subchoice">导出</div></div>
        <div id="dialog" role="dialog" aria-label="导出" hidden>
          <button>{format_name}</button><button>当前视图</button><button>所有内容</button>
          {switches}
          <button id="submit">导出</button>
        </div>
        <script>
        if ({str(slug or wrong_view).lower()}) history.replaceState(null, '', '{slug_url}');
        const get = id => document.getElementById(id);
        get('actions').onclick = () => setTimeout(() => get('menu').hidden=false, 150);
        function open() {{ get('menu').hidden=true; get('submenu').hidden=true; get('dialog').hidden=false; }}
        get('choice').onclick = () => {{ if ({str(nested).lower()}) get('submenu').hidden=false; else open(); }};
        get('subchoice').onclick = open;
        get('sub').onchange = () => get('folders').disabled=!get('sub').checked;
        get('submit').onclick = () => {{
            if (!{str(download).lower()} || !get('sub').checked || !get('folders').checked) return;
            const bytes = Uint8Array.from(atob('{base64.b64encode(self.expected).decode()}'), c=>c.charCodeAt(0));
            setTimeout(() => {{
                const a=document.createElement('a'); a.download='fixture.zip';
                a.href=URL.createObjectURL(new Blob([bytes], {{type:'application/zip'}}));
                document.body.appendChild(a); a.click();
            }}, 100);
        }};
        </script></body></html>"""
        context = self.browser.new_context(accept_downloads=True)
        self.addCleanup(context.close)
        def route(request):
            if request.request.url.startswith("https://app.notion.com/p/" + ROOT["id"]):
                request.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
            else:
                request.abort()
        context.route("**/*", route)
        return context

    def test_direct_and_nested_menu_download_exact_bytes(self):
        for nested in (False, True):
            with self.subTest(nested=nested):
                dest = self.folder / ("nested.zip" if nested else "direct.zip")
                export.export_one(self.context(nested, unnamed=nested, slug=nested), ROOT, dest, timeout=5000)
                self.assertEqual(dest.read_bytes(), self.expected)

    def test_wrong_selected_view_and_export_format_refused(self):
        dest = self.folder / "not-written.zip"
        with self.assertRaisesRegex(export.BackupError, "NOTION_VIEW_UNVERIFIED"):
            export.export_one(self.context(selected=False), ROOT, dest, timeout=1000)
        with self.assertRaisesRegex(export.BackupError, "NOTION_VIEW_UNVERIFIED"):
            export.export_one(self.context(wrong_view=True), ROOT, dest, timeout=1000)
        with self.assertRaisesRegex(export.BackupError, "NOTION_EXPORT_SETTINGS_CHANGED"):
            export.export_one(self.context(format_name="HTML"), ROOT, dest, timeout=1000)
        self.assertFalse(dest.exists())


    def test_changed_switch_and_missing_download_do_not_publish(self):
        from playwright.sync_api import TimeoutError
        dest = self.folder / "not-written.zip"
        with self.assertRaisesRegex(export.BackupError, "NOTION_EXPORT_SETTINGS_CHANGED"):
            export.export_one(self.context(rename=True), ROOT, dest, timeout=1000)
        with self.assertRaises(TimeoutError):
            export.export_one(self.context(download=False), ROOT, dest, timeout=500)
        self.assertFalse(dest.exists())
