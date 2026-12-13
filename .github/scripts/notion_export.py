"""Export Owner-configured Notion roots through the native Chrome UI."""
import csv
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
LOCAL_REFERENCE = re.compile(r"\]\(([^)\r\n]+)\)")
RELATION = re.compile(r"([a-f0-9]{32})\.(?:md|csv)(?![a-z])")
SIGNATURES = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff",
              ".jpeg": b"\xff\xd8\xff", ".pdf": b"%PDF-"}


class BackupError(ValueError):
    """Non-sensitive reason; never include URLs, credentials or content."""


def configuration(raw):
    try:
        value = json.loads(raw)
        roots = value["roots"]
        destination = value["destination"]
        if (set(value) != {"roots", "destination"} or not isinstance(roots, list)
                or not roots or not isinstance(destination, str)):
            raise ValueError()
        names, page_ids, databases = set(), set(), set()
        for root in roots:
            if (not {"name", "id", "databases"} <= set(root)
                    or set(root) - {"name", "id", "databases", "view"}
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,39}", root["name"])
                    or not ID.fullmatch(root["id"])
                    or not isinstance(root["databases"], list)
                    or root["name"].casefold() in names or root["id"] in page_ids):
                raise ValueError()
            names.add(root["name"].casefold())
            page_ids.add(root["id"])
            for database in root["databases"]:
                if not ID.fullmatch(database) or database in databases:
                    raise ValueError()
                databases.add(database)
            if "view" in root:
                view = root["view"]
                if (set(view) != {"id", "name"} or not ID.fullmatch(view["id"])
                        or not isinstance(view["name"], str) or not view["name"]):
                    raise ValueError()
        if not databases:
            raise ValueError()
        from artifact_upload import approved_target
        approved_target(destination + "/notion-backup.tar.gpg")
        return value
    except (KeyError, TypeError, ValueError, AttributeError):
        raise BackupError("BACKUP_CONFIG_INVALID") from None


def export_one(context, root, target, timeout=240_000):
    page = context.new_page()
    try:
        url = "https://app.notion.com/p/" + root["id"]
        if "view" in root:
            url += "?v=" + root["view"]["id"]
        page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        page.get_by_role("heading", name=root["name"], exact=True).wait_for(timeout=60_000)
        current = urlsplit(page.url)
        if current.hostname != "app.notion.com" or root["id"] not in current.path:
            raise BackupError("NOTION_TARGET_UNVERIFIED")
        if "view" in root:
            if parse_qs(current.query).get("v") != [root["view"]["id"]]:
                raise BackupError("NOTION_VIEW_UNVERIFIED")
            tab = page.get_by_role("tab", name=root["view"]["name"], exact=True)
            if tab.count() != 1 or tab.get_attribute("aria-selected") != "true":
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
        switches = dialog.get_by_role("switch")
        if switches.count() != 2:
            raise BackupError("NOTION_EXPORT_SETTINGS_CHANGED")
        for n in range(2):
            if not switches.nth(n).is_checked():
                switches.nth(n).check()
        if not all(switches.nth(n).is_checked() for n in range(2)):
            raise BackupError("NOTION_EXPORT_SETTINGS_CHANGED")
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
            media = 0
            links = 0
            for name in sorted(names):
                p = PurePosixPath(name)
                if name.endswith("/"):
                    continue
                suffix = p.suffix.lower()
                if suffix in SIGNATURES:
                    with archive.open(name) as stream:
                        magic = SIGNATURES[suffix]
                        if not stream.read(len(magic)).startswith(magic):
                            raise BackupError("EXPORT_MEDIA_INVALID")
                if suffix not in (".md", ".csv"):
                    media += 1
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
                    row_ids = [m[1] for n in names
                               if (m := PAGE.search(n)) and PurePosixPath(n).parent in folders]
                    if len(row_ids) != len(rows) or len(set(row_ids)) != len(rows):
                        raise BackupError("EXPORT_DATABASE_ROWS_MISSING")
                    databases[db] = {"rows": len(rows), "columns": reader.fieldnames or [],
                                     "page_ids": sorted(row_ids)}
                    for row in rows:
                        for value in row.values():
                            if isinstance(value, str):
                                refs.update(RELATION.findall(value))
                if suffix == ".md":
                    body = archive.read(name).decode("utf-8-sig")
                    for link in LOCAL_REFERENCE.findall(body):
                        u = urlsplit(link.strip().strip("<>"))
                        if u.scheme or u.netloc or not u.path:
                            continue
                        decoded = unquote(u.path).replace("\\ ", " ")
                        ext = PurePosixPath(decoded).suffix.lower()
                        if not ext or ext in (".md", ".csv"):
                            continue
                        links += 1
                        if posixpath.normpath(posixpath.join(str(p.parent), decoded)) not in names:
                            raise BackupError("EXPORT_ATTACHMENT_MISSING")
            if (root["id"] not in pages and root["id"] not in databases
                    or not set(root["databases"]) <= set(databases)):
                raise BackupError("EXPORT_SCOPE_MISSING")
            result = {"markdown": sum(n.endswith(".md") for n in names),
                      "csv": sum(n.endswith(".csv") for n in names),
                      "assets": media, "local_asset_references": links,
                      "databases": databases, "bytes": Path(path).stat().st_size}
            with Path(path).open("rb") as stream:
                result["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            return result, pages, refs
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
