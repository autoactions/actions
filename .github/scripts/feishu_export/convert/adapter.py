"""client_vars block_map → Block 树。"""

from __future__ import annotations

from .apool import decode_text, plain_text
from .diagram import extract_diagram_extra
from .layout import (
    caption_plain,
    normalize_align,
    normalize_sequence,
    normalize_text_indent,
    resolve_code_language,
)
from .palette import (
    resolve_callout_background_color,
    resolve_callout_border_color,
    resolve_emoji,
)


def _normalize_children(entry) -> list[str]:
    raw = entry.get("children")
    if raw is None and isinstance(entry.get("data"), dict):
        raw = entry["data"].get("children")
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, dict):
        out = []
        for v in raw.values():
            if isinstance(v, list):
                out.extend(str(x) for x in v)
        return out
    return []


def _read_type(entry) -> str:
    data = entry.get("data") or {}
    return str(data.get("type") or entry.get("type") or "unknown")


def _read_parent(entry):
    p = entry.get("parent_id")
    if p is None and isinstance(entry.get("data"), dict):
        p = entry["data"].get("parent_id")
    return str(p) if p else None


def _normalize_callout(raw, palette) -> dict:
    src = raw if isinstance(raw, dict) else {}
    emoji_id = src.get("emoji_id") or src.get("emojiId") or src.get("emoji") or ""
    return {
        "background_color": resolve_callout_background_color(
            src.get("background_color") or src.get("backgroundColor") or src.get("bg_color"), palette
        ),
        "border_color": resolve_callout_border_color(src.get("border_color") or src.get("borderColor"), palette),
        "emoji_id": str(emoji_id) if emoji_id else "",
        "emoji": resolve_emoji(emoji_id),
    }


def _read_extra(entry, type_name: str, palette) -> dict:
    data = entry.get("data") or {}
    extra: dict = {}
    if type_name == "image" or data.get("image"):
        src = data.get("image") if isinstance(data.get("image"), dict) else {}
        token = str(src.get("token") or "")
        caption = caption_plain(src.get("caption"), lambda td: plain_text(decode_text(td, palette)))
        image = {
            "token": token,
            "name": str(src.get("name") or token or "image"),
            "url": str(src["url"]) if src.get("url") else None,
            "mimeType": str(src.get("mimeType") or src.get("mime_type") or ""),
            "width": src.get("width"),
            "height": src.get("height"),
            "scale": src.get("scale"),
            "mountToken": src.get("mountToken") or src.get("mount_node_token"),
            "align": normalize_align(data.get("align") or src.get("align")),
        }
        if caption:
            image["caption"] = caption
        extra["image"] = image
    if type_name.startswith("code") or data.get("language") is not None:
        extra["language"] = resolve_code_language(data.get("language") or (data.get("code") or {}).get("language"))
    if type_name == "callout" or data.get("callout"):
        extra["callout"] = _normalize_callout(data.get("callout") or data, palette)
    if type_name.startswith("heading"):
        m = __import__("re").match(r"heading(\d)", type_name)
        extra["level"] = min(int(m.group(1)) if m else 1, 6)
    if type_name == "todo" or data.get("done") is not None:
        extra["done"] = bool(data.get("done"))
    if type_name == "ordered" or data.get("seq") is not None or data.get("sequence") is not None:
        seq = normalize_sequence(data.get("seq") if data.get("seq") is not None else data.get("sequence"))
        if seq is not None:
            extra["sequence"] = seq
    if type_name == "board" or data.get("board"):
        src = data.get("board") if isinstance(data.get("board"), dict) else {}
        token = str(src.get("token") or data.get("token") or src.get("whiteboard_id") or "")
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
    align = normalize_align(data.get("align"))
    if align and type_name != "image":
        extra["align"] = align
    indent = normalize_text_indent(data.get("text_indent") or data.get("textIndent"))
    if indent is not None:
        extra["text_indent"] = indent
    return extra


def _is_textual(type_name: str) -> bool:
    return type_name in ("text", "bullet", "ordered", "todo", "quote", "code", "equation") or type_name.startswith("heading")


def build_block_tree(client_vars_data, obj_token, palette) -> dict:
    block_map = client_vars_data.get("block_map") or {}
    sequence = client_vars_data.get("block_sequence") or []
    tree_map = {}
    for bid, entry in block_map.items():
        type_name = _read_type(entry)
        tree_map[bid] = {
            "id": bid,
            "type": type_name,
            "parentId": _read_parent(entry),
            "children": _normalize_children(entry),
            "text": decode_text((entry.get("data") or {}).get("text") or (entry.get("data") or {}), palette)
            if _is_textual(type_name)
            else [],
            "extra": _read_extra(entry, type_name, palette),
        }

    root_id = next((i for i, b in tree_map.items() if b["type"] == "page"), None)
    if root_id is None and obj_token in tree_map:
        root_id = obj_token
    if root_id is None:
        root_id = next((i for i, b in tree_map.items() if not b["parentId"]), None)

    order = []
    if root_id and tree_map.get(root_id, {}).get("children"):
        order = [i for i in tree_map[root_id]["children"] if i in tree_map]
        in_order = set(order)
        for bid in sequence or list(tree_map.keys()):
            if bid not in in_order and bid in tree_map and tree_map[bid]["parentId"] == root_id:
                in_order.add(bid)
                order.append(bid)
    elif sequence:
        order = [i for i in sequence if i in tree_map and i != root_id]
    else:
        order = [i for i in tree_map if i != root_id]
    return {"map": tree_map, "order": order}
