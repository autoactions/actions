"""Export Owner-configured Notion roots through the native Chrome UI."""
import csv
from collections import Counter
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
from urllib.parse import parse_qs, unquote, urlsplit
import zipfile


ID = re.compile(r"[a-f0-9]{32}")
PAGE = re.compile(r"([a-f0-9]{32})\.md$")
DATABASE = re.compile(r"([a-f0-9]{32})_all\.csv$")
# Notion's native local links are inline Markdown destinations; code examples
# are literal content. Its relation cells serialize complete title/path pairs.
LOCAL_REFERENCE = re.compile(r"(?<!\\)\[[^\]\r\n]*\]\(([^)\r\n]+)\)")
FENCE = re.compile(r"^[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})(.*)$")
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
RELATION = re.compile(r" \(([^()\r\n]+)\)(?=,\s*|$)")
NATIVE_DOCUMENT = re.compile(r"([a-f0-9]{32})(?:_all)?\.(?:md|csv)$")


def local_path(link):
    url = urlsplit(link.strip().strip("<>"))
    if url.scheme or url.netloc or not url.path:
        return None
    return unquote(url.path).replace("\\ ", " ")


def markdown_links(body):
    fence = None
    for line in body.splitlines():
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            continue
        yield from LOCAL_REFERENCE.findall(INLINE_CODE.sub("", line))


def relation_ids(value):
    """Recognize the observed native title (relative/path-ID.md) cell form."""
    value = value.strip()
    matches = list(RELATION.finditer(value))
    if not matches or matches[-1].end() != len(value):
        return ()
    ids, end = [], 0
    for match in matches:
        title = value[end:match.start()].strip()
        if end:
            if not title.startswith(","):
                return ()
            title = title[1:].strip()
        path = local_path(match[1])
        native = NATIVE_DOCUMENT.search(path) if path else None
        if not title or not native or "/" not in path:
            return ()
        ids.append(native[1])
        end = match.end()
    return ids


class BackupError(ValueError):
    """Non-sensitive reason; never include URLs, credentials or content."""


def notion_id(value):
    """Accept the compact or standard UUID form used by Notion links."""
    if not isinstance(value, str):
        raise ValueError()
    value = value.lower()
    if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value):
        value = value.replace("-", "")
    if not ID.fullmatch(value):
        raise ValueError()
    return value


def configuration(raw):
    try:
        value = json.loads(raw)
        roots = value["roots"]
        destination = value["destination"]
        if (set(value) != {"roots", "destination"} or not isinstance(roots, dict)
                or not roots or not isinstance(destination, str)):
            raise ValueError()
        names, page_ids, normalized = set(), set(), []
        for name, link in roots.items():
            if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,39}", name)
                    or name.casefold() in names or not isinstance(link, str)):
                raise ValueError()
            url = urlsplit(link)
            if (url.scheme != "https" or url.netloc not in
                    ("app.notion.com", "www.notion.so", "notion.so") or url.fragment):
                raise ValueError()
            slug = url.path.rstrip("/").rsplit("/", 1)[-1]
            match = re.search(r"(?:^|-)([a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$", slug, re.I)
            if not match:
                raise ValueError()
            page_id = notion_id(match[1])
            if page_id in page_ids:
                raise ValueError()
            root = {"name": name, "id": page_id}
            query = parse_qs(url.query, keep_blank_values=True)
            if "v" in query:
                if len(query["v"]) != 1:
                    raise ValueError()
                root["view_id"] = notion_id(query["v"][0])
            names.add(name.casefold())
            page_ids.add(page_id)
            normalized.append(root)
        from artifact_upload import approved_target
        approved_target(destination + "/notion-backup.tar.gpg")
        return {"roots": normalized, "destination": destination}
    except (KeyError, TypeError, ValueError, AttributeError):
        raise BackupError("BACKUP_CONFIG_INVALID") from None


def export_one(context, root, target, timeout=240_000):
    from playwright.sync_api import expect
    page = context.new_page()
    try:
        url = "https://app.notion.com/p/" + root["id"]
        if "view_id" in root:
            url += "?v=" + root["view_id"]
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.get_by_role("button", name="操作", exact=True).wait_for(timeout=60_000)
        current = urlsplit(page.url)
        slug = current.path.rstrip("/").rsplit("/", 1)[-1]
        if current.hostname != "app.notion.com" or not re.search(r"(?:^|-)" + root["id"] + "$", slug):
            raise BackupError("NOTION_TARGET_UNVERIFIED")
        if "view_id" in root:
            # The URL identifies the configured view; its display name is not
            # part of the backup contract. Require a selected native view tab.
            if parse_qs(current.query).get("v") != [root["view_id"]]:
                raise BackupError("NOTION_VIEW_UNVERIFIED")
            # Sidebar navigation has its own selected tab. Only the database
            # view in the main content region determines the export scope.
            selected_view = page.get_by_role("main").get_by_role("tablist").get_by_role("tab", selected=True)
            if selected_view.count() != 1:
                raise BackupError("NOTION_VIEW_UNVERIFIED")
        page.get_by_role("button", name="操作", exact=True).click(timeout=20_000)
        direct = page.get_by_role("option", name="导出", exact=True)
        more = page.get_by_role("option", name="更多", exact=True)
        direct.or_(more).first.wait_for(timeout=20_000)
        if direct.is_visible():
            direct.click()
        else:
            more.click()
            page.get_by_role("menuitem", name="导出", exact=True).click(timeout=20_000)
        dialog = page.get_by_role("dialog", name="导出", exact=True)
        dialog.wait_for(timeout=20_000)
        for setting in ("Markdown 和 CSV", "当前视图", "所有内容"):
            if not dialog.get_by_role("button", name=setting, exact=True).is_visible():
                raise BackupError("NOTION_EXPORT_SETTINGS_CHANGED")
        for name in ("包含子页面", "为子页面创建文件夹"):
            switch = dialog.get_by_role("switch", name=name, exact=True)
            if switch.count() == 0:
                # The native UI exposes a text label next to an unnamed switch.
                # Resolve the observed row by its text, never by ordinal position.
                switch = dialog.get_by_text(name, exact=True).locator("..").get_by_role("switch")
            if switch.count() != 1:
                raise BackupError("NOTION_EXPORT_SETTINGS_CHANGED")
            if not switch.is_checked():
                switch.click()
            try:
                expect(switch).to_be_checked(timeout=5000)
            except AssertionError:
                raise BackupError("NOTION_EXPORT_SETTINGS_CHANGED") from None
        # One submission only. A missing download is not permission to resubmit.
        with page.expect_download(timeout=timeout) as event:
            dialog.get_by_role("button", name="导出", exact=True).click()
        download = event.value
        if download.failure():
            raise BackupError("NOTION_DOWNLOAD_FAILED")
        download.save_as(target)
    finally:
        page.close()


def inspect_zip(path, root):
    """Validate native archive structure, complete CSV rows and local assets."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set()
            for entry in archive.infolist():
                name = entry.filename
                p = PurePosixPath(name)
                if (p.is_absolute() or ".." in p.parts or "\\" in name
                        or name in names or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise BackupError("EXPORT_ARCHIVE_INVALID")
                names.add(name)
            if archive.testzip() is not None:
                raise BackupError("EXPORT_ARCHIVE_INVALID")
            pages = {m[1] for n in names if (m := PAGE.search(n))}
            databases = {}
            refs = set()
            documents = set()
            assets = set()
            links = 0
            for name in sorted(names):
                p = PurePosixPath(name)
                if name.endswith("/"):
                    continue
                if not NATIVE_DOCUMENT.search(name):
                    assets.add(name)
                if (match := DATABASE.search(name)):
                    db = match[1]
                    if db in databases:
                        raise BackupError("EXPORT_DATABASE_DUPLICATE")
                    reader = csv.DictReader(io.StringIO(
                        archive.read(name).decode("utf-8-sig")))
                    rows = list(reader)
                    # The native export names the sibling row directory by
                    # its database title, optionally including its ID.
                    stem = p.name.removesuffix("_all.csv")
                    short = stem.removesuffix(db).rstrip()
                    folders = {p.parent / short, p.parent / stem}
                    row_files = [(m[1], n) for n in names
                                 if (m := PAGE.search(n)) and PurePosixPath(n).parent in folders]
                    row_ids = [page_id for page_id, _ in row_files]
                    if len(row_ids) != len(rows) or len(set(row_ids)) != len(rows):
                        raise BackupError("EXPORT_DATABASE_ROWS_MISSING")
                    if not reader.fieldnames:
                        raise BackupError("EXPORT_DATABASE_INVALID")
                    titles = []
                    for _, row_file in row_files:
                        first = archive.read(row_file).decode("utf-8-sig").splitlines()
                        if not first or not first[0].startswith("# "):
                            raise BackupError("EXPORT_DATABASE_ROW_IDENTITY_MISMATCH")
                        titles.append(first[0][2:])
                    if Counter(titles) != Counter(row.get(reader.fieldnames[0]) for row in rows):
                        raise BackupError("EXPORT_DATABASE_ROW_IDENTITY_MISMATCH")
                    databases[db] = {"rows": len(rows), "columns": reader.fieldnames or [],
                                     "page_ids": sorted(row_ids)}
                    for row in rows:
                        for value in row.values():
                            if isinstance(value, str):
                                refs.update(relation_ids(value))
                if (page := PAGE.search(name)):
                    body = archive.read(name).decode("utf-8-sig")
                    for link in markdown_links(body):
                        decoded = local_path(link)
                        if not decoded:
                            continue
                        target = posixpath.normpath(posixpath.join(str(p.parent), decoded))
                        native = NATIVE_DOCUMENT.search(decoded)
                        # Native page/database links carry a stable identity, and
                        # may refer to another one of the exported scopes.
                        # A file in this page's attachment folder is still an
                        # attachment even if its name happens to end in an ID.
                        folders = {p.stem, p.stem.removesuffix(page[1]).rstrip()}
                        own_folder = PurePosixPath(decoded).parts[0] in folders
                        if native and target in names:
                            continue
                        if native and not own_folder:
                            documents.add(native[1])
                            continue
                        links += 1
                        if target not in names or target.endswith("/"):
                            raise BackupError("EXPORT_ATTACHMENT_MISSING")
                        assets.add(target)
            if (root["id"] not in pages and root["id"] not in databases
                    or "view_id" in root and root["id"] not in databases):
                raise BackupError("EXPORT_SCOPE_MISSING")
            result = {"markdown": sum(n.endswith(".md") for n in names),
                      "csv": sum(n.endswith(".csv") for n in names),
                      "assets": len(assets), "local_asset_references": links,
                      "databases": databases, "bytes": Path(path).stat().st_size}
            with Path(path).open("rb") as stream:
                result["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            return result, pages, refs | documents
    except BackupError:
        raise
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile, RuntimeError):
        raise BackupError("EXPORT_ARCHIVE_INVALID") from None


def inspect_exports(directory, roots):
    manifest = {}
    pages, databases, references = set(), set(), set()
    for root in roots:
        result, ids, refs = inspect_zip(Path(directory) / (root["name"] + ".zip"), root)
        manifest[root["name"]] = result
        pages.update(ids)
        databases.update(result["databases"])
        references.update(refs)
    if not references <= pages | databases:
        raise BackupError("EXPORT_RELATION_TARGET_MISSING")
    return manifest
