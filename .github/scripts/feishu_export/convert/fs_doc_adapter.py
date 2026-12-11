"""signed-fs-doc 数值块树 → 通用 BlockTree。"""

from __future__ import annotations

from .diagram import extract_diagram_extra
from .layout import (
    decode_link_value,
    normalize_align,
    normalize_sequence,
    normalize_text_indent,
    resolve_code_language,
)
from .palette import (
    resolve_background_color,
    resolve_callout_background_color,
    resolve_callout_border_color,
    resolve_emoji,
    resolve_text_color,
)

FS_DOC_TYPE_MAP = {
    1: "page", 2: "text", 3: "heading1", 4: "heading2", 5: "heading3",
    6: "heading4", 7: "heading5", 8: "heading6", 9: "heading7", 10: "heading8",
    11: "heading9", 12: "bullet", 13: "ordered", 14: "code", 15: "quote",
    16: "equation", 17: "todo", 19: "callout", 22: "divider", 23: "file",
    24: "grid", 25: "grid_column", 27: "image", 30: "sheet", 31: "table",
    32: "table_cell", 33: "view", 34: "quote_container", 43: "board",
}


def fs_doc_attr_bucket(block) -> dict:
    block_attr = (block or {}).get("blockAttr") or {}
    mapped = FS_DOC_TYPE_MAP.get((block or {}).get("type"))
    if mapped and block_attr.get(mapped):
        return {"typeName": mapped, "data": block_attr[mapped]}
    key = next(
        (k for k, v in block_attr.items() if isinstance(v, dict) and k != "cdnUrl"),
        None,
    )
    if key:
        if mapped:
            return {"typeName": mapped, "data": block_attr.get(mapped) or block_attr[key]}
        return {"typeName": key, "data": block_attr[key]}
    return {"typeName": mapped or "unknown", "data": {}}


def fs_doc_elements_text(elements) -> str:
    if not isinstance(elements, list):
        return ""
    parts = []
    for el in elements:
        if el.get("text_run") and el["text_run"].get("content") is not None:
            parts.append(str(el["text_run"]["content"]))
        elif el.get("mention_user", {}).get("name"):
            parts.append(f"@{el['mention_user']['name']}")
        elif el.get("mention_doc", {}).get("title"):
            parts.append(str(el["mention_doc"]["title"]))
        elif el.get("equation", {}).get("content"):
            parts.append(str(el["equation"]["content"]))
    return "".join(parts)


def _elements_to_inline(elements, palette) -> list[dict]:
    if not isinstance(elements, list):
        return []
    nodes = []
    for element in elements:
        if element.get("text_run"):
            style = element["text_run"].get("text_element_style") or {}
            color = resolve_text_color(
                style.get("text_color") or style.get("textColor") or style.get("font_color") or style.get("color"),
                palette,
            )
            background = resolve_background_color(
                style.get("background_color")
                or style.get("backgroundColor")
                or style.get("text_background_color")
                or style.get("back_color")
                or style.get("highlight"),
                palette,
            )
            link_raw = None
            if isinstance(style.get("link"), dict):
                link_raw = style["link"].get("url") or style["link"].get("link")
            link_raw = link_raw or style.get("href") or style.get("url")
            node = {
                "text": str(element["text_run"].get("content") or ""),
                "bold": bool(style.get("bold")),
                "italic": bool(style.get("italic")),
                "strike": bool(style.get("strikethrough")),
                "underline": bool(style.get("underline")),
                "inlineCode": bool(style.get("inline_code")),
            }
            link = decode_link_value(link_raw)
            if link:
                node["link"] = link
            if color:
                node["color"] = color
            if background:
                node["background"] = background
            nodes.append(node)
        elif element.get("mention_user", {}).get("name"):
            nodes.append({"text": f"@{element['mention_user']['name']}"})
        elif element.get("mention_doc", {}).get("title"):
            title = str(element["mention_doc"]["title"])
            url = decode_link_value(element["mention_doc"].get("url") or element["mention_doc"].get("link"))
            nodes.append({"text": title, "link": url} if url else {"text": title})
        elif element.get("equation", {}).get("content"):
            nodes.append({"text": "", "equation": str(element["equation"]["content"])})
    return nodes


def _read_extra(block, type_name, data, palette) -> dict:
    extra: dict = {}
    if type_name.startswith("heading"):
        try:
            extra["level"] = min(int(type_name[7:]) or 1, 6)
        except ValueError:
            extra["level"] = 1
    if type_name == "ordered":
        seq = normalize_sequence((data.get("style") or {}).get("sequence") or data.get("sequence") or data.get("seq"))
        if seq is not None:
            extra["sequence"] = seq
    if type_name == "todo":
        extra["done"] = bool(data.get("done") if data.get("done") is not None else (data.get("style") or {}).get("done"))
    if type_name == "code":
        extra["language"] = resolve_code_language(data.get("language") or (data.get("style") or {}).get("language"))
    if type_name == "image":
        token = data.get("token") or data.get("file_token") or ""
        extra["image"] = {
            "token": token,
            "name": data.get("name") or token or "image",
            "url": (block.get("blockAttr") or {}).get("cdnUrl") or data.get("cdnUrl") or "",
            "mimeType": data.get("mimeType") or data.get("mime_type") or "",
            "width": data.get("width"),
            "height": data.get("height"),
            "align": normalize_align(data.get("align") or (data.get("style") or {}).get("align")),
            "mountToken": data.get("mountToken") or data.get("mount_node_token") or block.get("blockId"),
        }
    if type_name == "callout":
        emoji_id = data.get("emoji_id") or data.get("emojiId") or data.get("emoji") or ""
        extra["callout"] = {
            "background_color": resolve_callout_background_color(data.get("background_color") or data.get("backgroundColor"), palette),
            "border_color": resolve_callout_border_color(data.get("border_color") or data.get("borderColor"), palette),
            "emoji_id": str(emoji_id) if emoji_id else "",
            "emoji": resolve_emoji(emoji_id),
        }
    if type_name == "sheet":
        token = data.get("token") or data.get("sheet_token") or data.get("sheetToken") or ""
        if token:
            extra["sheetToken"] = str(token)
    if type_name == "file":
        extra["file"] = {
            "token": str(data.get("token") or ""),
            "name": str(data.get("name") or data.get("token") or "file"),
            "mountToken": data.get("mountToken") or data.get("mount_node_token") or block.get("blockId"),
            "mimeType": str(data.get("mimeType") or data.get("mime_type") or ""),
        }
    if type_name == "board":
        token = str(data.get("token") or data.get("whiteboard_id") or data.get("whiteboardId") or "")
        extra["board"] = {"token": token}
    if type_name == "diagram" or data.get("diagram"):
        extra["diagram"] = extract_diagram_extra(data)
    if type_name == "grid_column" and data.get("width_ratio") is not None:
        try:
            ratio = float(data["width_ratio"])
            if ratio > 0:
                extra["width_ratio"] = ratio
        except (TypeError, ValueError):
            pass
    style_align = normalize_align((data.get("style") or {}).get("align") or data.get("align"))
    if style_align and type_name != "image":
        extra["align"] = style_align
    indent = normalize_text_indent(
        data.get("text_indent") or data.get("textIndent") or (data.get("style") or {}).get("text_indent")
    )
    if indent is not None:
        extra["text_indent"] = indent
    return extra


def adapt_fs_doc_payload(payload, palette) -> dict:
    root = (payload or {}).get("blocks") or payload
    tree_map: dict = {}
    generated = 0

    def visit(block, parent_id=None) -> str:
        nonlocal generated
        candidate = str(block.get("blockId") or f"fs-doc-{generated}")
        generated += 1
        bid = candidate
        while bid in tree_map:
            bid = f"{candidate}-{generated}"
            generated += 1
        bucket = fs_doc_attr_bucket(block)
        type_name = bucket["typeName"]
        data = bucket["data"] or {}
        children: list[str] = []
        text = _elements_to_inline(data.get("elements"), palette)
        if type_name == "equation" and not text:
            content = data.get("content") or data.get("equation") or ""
            if content:
                text = [{"text": str(content)}]
        tree_map[bid] = {
            "id": bid,
            "type": type_name,
            "parentId": parent_id,
            "children": children,
            "text": text,
            "extra": _read_extra(block, type_name, data, palette),
        }
        for child in block.get("childrens") or []:
            children.append(visit(child, bid))
        return bid

    root_id = visit(root)
    page_data = fs_doc_attr_bucket(root)["data"] or {}
    title = (
        fs_doc_elements_text(page_data.get("elements") or ((root.get("blockAttr") or {}).get("page") or {}).get("elements"))
        or (payload or {}).get("meta", {}).get("title")
        or "fs-doc"
    ).strip()
    return {"title": title, "tree": {"map": tree_map, "order": list(tree_map[root_id]["children"])}}
