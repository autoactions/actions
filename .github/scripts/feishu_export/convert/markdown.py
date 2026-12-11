"""BlockTree → Markdown。"""

from __future__ import annotations

from .apool import plain_text, render_inline
from .diagram import diagram_md_mark


def markdown_destination(url: str) -> str:
    """CommonMark 目标路径：始终用 <>，避免文件名中的 ) 截断链接。"""
    dest = str(url or "").replace("\r", "").replace("\n", "").replace(">", "%3E")
    return f"<{dest}>"


def markdown_image(alt: str, url: str) -> str:
    label = str(alt or "").replace("]", "\\]")
    return f"![{label}]({markdown_destination(url)})"


def render_block_tree(tree: dict) -> dict:
    ctx = {
        "tree": tree,
        "images": [],
        "boards": [],
        "diagrams": [],
        "unsupportedBlocks": [],
        "seen": set(),
        "orderedAtDepth": {},
    }
    body = _render_sequence(tree.get("order") or [], 0, ctx)
    body = __import__("re").sub(r"\n{3,}", "\n\n", body).strip()
    return {
        "markdown": f"{body}\n" if body else "",
        "images": ctx["images"],
        "boards": ctx["boards"],
        "diagrams": ctx["diagrams"],
        "unsupportedBlocks": ctx["unsupportedBlocks"],
    }


def _is_list(t: str) -> bool:
    return t in ("bullet", "ordered", "todo")


def _block_role(t: str) -> str:
    if _is_list(t):
        return "list"
    if t == "text":
        return "text"
    if t == "image":
        return "media"
    return "atomic"


def _is_tight_pair(prev_type: str, next_type: str) -> bool:
    a, b = _block_role(prev_type), _block_role(next_type)
    return a == b and a == "list"


def _render_sequence(ids, depth, ctx) -> str:
    parts = []
    for bid in ids:
        block = ctx["tree"]["map"].get(bid)
        t = block["type"] if block else "unknown"
        md = _render_block(bid, depth, ctx)
        if md and md.strip():
            parts.append({"type": t, "markdown": md})
    out = []
    for i, part in enumerate(parts):
        if i == 0:
            out.append(part["markdown"])
            continue
        prev = parts[i - 1]
        sep = "\n" if _is_tight_pair(prev["type"], part["type"]) else "\n\n"
        out.append(sep + part["markdown"])
    return "".join(out)


def _render_block(bid, depth, ctx) -> str:
    if bid in ctx["seen"]:
        return ""
    ctx["seen"].add(bid)
    block = ctx["tree"]["map"].get(bid)
    if not block:
        return ""
    t = block["type"]
    # 非图文块只保留在完整归档中。
    if t in {"file", "audio", "video", "table", "sheet"}:
        return ""
    if _is_list(t):
        return _render_list_item(block, depth, ctx)
    ctx["orderedAtDepth"][depth] = 0
    if t == "page":
        return _render_children(block, depth, ctx)
    if t.startswith("heading"):
        level = min(int((block.get("extra") or {}).get("level") or t[7:] or 1), 6)
        return f"{'#' * level} {render_inline(block.get('text'))}"
    if t == "text":
        self = render_inline(block.get("text")).strip()
        if not block.get("children"):
            return self
        kids = _render_sequence(block.get("children") or [], depth + 1, ctx)
        return "\n".join(x for x in (self, kids) if x and str(x).strip())
    if t in ("quote", "quote_container"):
        if t == "quote":
            body = render_inline(block.get("text")) or _render_children(block, depth, ctx)
        else:
            body = _render_children(block, depth, ctx) or render_inline(block.get("text"))
        return "\n".join(f"> {line}" for line in (body.splitlines() or [""]))
    if t == "code":
        lang = (block.get("extra") or {}).get("language") or ""
        return _fenced_code(plain_text(block.get("text")), lang)
    if t == "equation":
        return f"$$\n{plain_text(block.get('text'))}\n$$"
    if t == "divider":
        return "---"
    if t == "image":
        return _render_image(block, ctx)
    if t == "callout":
        kids = _render_children(block, depth, ctx) or render_inline(block.get("text"))
        return "\n".join(f"> {line}" for line in (kids.splitlines() or [""]))
    if t in ("grid", "grid_column", "view"):
        return _render_children(block, depth, ctx)
    if t == "board":
        return _render_board(block, ctx)
    if t == "diagram":
        return _render_diagram(block, ctx)
    ctx["unsupportedBlocks"].append({"id": block["id"], "type": t})
    kids = _render_children(block, depth, ctx)
    self = render_inline(block.get("text"))
    body = "\n\n".join(x for x in (self, kids) if x and str(x).strip())
    return body or f"<!-- 暂不支持的块类型: {t} -->"


def _render_children(block, depth, ctx) -> str:
    return _render_sequence(block.get("children") or [], depth, ctx)


def _render_list_item(block, depth, ctx) -> str:
    indent = "  " * depth
    if block["type"] == "ordered":
        explicit = (block.get("extra") or {}).get("sequence")
        try:
            number = int(explicit) if explicit is not None and int(explicit) > 0 else (ctx["orderedAtDepth"].get(depth) or 0) + 1
        except (TypeError, ValueError):
            number = (ctx["orderedAtDepth"].get(depth) or 0) + 1
        ctx["orderedAtDepth"][depth] = number
        marker = f"{number}."
    elif block["type"] == "todo":
        ctx["orderedAtDepth"][depth] = 0
        marker = "- [x]" if (block.get("extra") or {}).get("done") else "- [ ]"
    else:
        ctx["orderedAtDepth"][depth] = 0
        marker = "-"
    lines = [f"{indent}{marker} {render_inline(block.get('text'))}".rstrip()]
    for child_id in block.get("children") or []:
        child = ctx["tree"]["map"].get(child_id)
        if not child:
            continue
        if _is_list(child["type"]):
            lines.append(_render_list_item(child, depth + 1, ctx))
            ctx["seen"].add(child_id)
            continue
        md = _render_block(child_id, depth + 1, ctx)
        if md.strip():
            nested_indent = "  " * (depth + 1)
            lines.append("\n".join(f"{nested_indent}{line}" for line in md.splitlines()))
    return "\n".join(lines)


def _render_image(block, ctx) -> str:
    image = (block.get("extra") or {}).get("image") or {}
    token = image.get("token") or ""
    real_url = str(image.get("url") or "")
    name = image.get("name") or token or "image"
    local = real_url.startswith("http") or real_url.startswith("images/")
    if token:
        ctx["images"].append({
            "token": token,
            "url": real_url if local else None,
            "name": name,
            "mountToken": image.get("mountToken") or image.get("mount_node_token"),
            "width": image.get("width"),
            "height": image.get("height"),
            "mimeType": image.get("mimeType") or image.get("mime_type"),
        })
        # Token identity is authoritative even when distinct images share a URL.
        src = f"feishu-asset://{token}"
        return markdown_image(name, src)
    if real_url:
        ctx["images"].append({"token": "", "url": real_url, "name": name})
        return markdown_image(name, real_url)
    ctx["unsupportedBlocks"].append({"id": block["id"], "type": "image"})
    return ""


def _render_board(block, ctx) -> str:
    token = str(((block.get("extra") or {}).get("board") or {}).get("token") or "")
    ctx["boards"].append({"blockId": block["id"], "token": token})
    if token:
        return f"<!--web-capture-board:{token}-->"
    return "*[画板]*"


def _render_diagram(block, ctx) -> str:
    extra = (block.get("extra") or {}).get("diagram") or {}
    ctx["diagrams"].append({"blockId": block["id"], "diagram": extra})
    return diagram_md_mark(block["id"])


def _fenced_code(body: str, language: str = "") -> str:
    text = "" if body is None else str(body)
    runs = __import__("re").findall(r"`+", text)
    longest = max((len(r) for r in runs), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language or ''}\n{text}\n{fence}"
