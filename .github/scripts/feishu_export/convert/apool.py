"""apool / 行内节点解码与渲染。"""

from __future__ import annotations

import re
from typing import Any

from .layout import decode_link_value
from .palette import resolve_background_color, resolve_text_color


def _is_apool_background_key(key: str) -> bool:
    if not key:
        return False
    if "background" in key or "backcolor" in key or key == "bg" or "textbackground" in key:
        return True
    if "highlight" in key and "bg" in key and key != "texthighlight":
        return True
    if "highlight" in key and "texthighlight" not in key and "textcolor" not in key:
        return True
    return False


def _is_apool_text_color_key(key: str) -> bool:
    if not key or _is_apool_background_key(key):
        return False
    if key == "texthighlight":
        return True
    if "texthighlight" in key and "background" not in key:
        return True
    if any(x in key for x in ("fontcolor", "textcolor", "forecolor", "font-color")):
        return True
    if key == "color":
        return True
    if "color" in key and "back" not in key and "bg" not in key and "background" not in key:
        return True
    return False


def _looks_like_bg_value(val) -> bool:
    raw = str(val or "").strip().lower()
    if not raw:
        return False
    if re.search(r"-bg$", raw, re.I):
        return True
    return bool(re.search(r"-(light|dark)", raw, re.I))


def _make_node(text: str, attr_nums: list[int], num_to_attrib: dict, palette) -> dict:
    node: dict[str, Any] = {"text": text}
    for n in attr_nums:
        pair = num_to_attrib.get(str(n)) or num_to_attrib.get(n)
        if not pair:
            continue
        key = (pair[0] or "").lower()
        val = pair[1] if len(pair) > 1 else None
        if "bold" in key:
            node["bold"] = True
        elif "italic" in key:
            node["italic"] = True
        elif "strike" in key:
            node["strike"] = True
        elif "underline" in key or key == "u":
            node["underline"] = True
        elif ("inline" in key and "code" in key) or key == "code" or "codeinline" in key:
            node["inlineCode"] = True
        elif "equation" in key:
            node["equation"] = val
        elif _is_apool_background_key(key) or ("texthighlight" in key and _looks_like_bg_value(val)):
            color = resolve_background_color(val, palette)
            if color:
                node["background"] = color
        elif _is_apool_text_color_key(key):
            color = resolve_text_color(val, palette)
            if color:
                node["color"] = color
        elif _is_apool_link_key(key):
            link = decode_link_value(val)
            if link:
                node["link"] = link
    return node


def _is_apool_link_key(key: str) -> bool:
    """真实链接属性；排除 isAutoRecognizeUrl 等仅含 url 子串的布尔标记。"""
    if not key:
        return False
    if key in ("link", "href", "url"):
        return True
    # 允许 hyperlink / lnk 等；拒绝 *recogniz*url* / *auto*url*
    if "link" in key and "recogn" not in key and "auto" not in key:
        return True
    if key in ("href",) or key.endswith("href"):
        return True
    # 纯 url 字段（非 isAutoRecognizeUrl）
    if key == "url" or (key.endswith("url") and "recogn" not in key and "auto" not in key):
        return key not in ("isautorecognizeurl",) and "recognize" not in key
    return False


def _utf16_len(text: str) -> int:
    """Etherpad/apool 长度语义：与 JS String.length 一致的 UTF-16 code unit 数。"""
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def _slice_utf16(text: str, start: int, length: int) -> str:
    """按 UTF-16 code unit 切片，对齐 Node `text.slice(start, start+length)`。

    非 BMP（emoji 等）占 2 个 unit；若区间落在代理对中间则吞入完整码点，避免坏串。
    """
    if length <= 0 or not text:
        return ""
    end = start + length
    out: list[str] = []
    pos = 0
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        next_pos = pos + width
        if next_pos <= start:
            pos = next_pos
            continue
        if pos >= end:
            break
        out.append(ch)
        pos = next_pos
        if pos >= end:
            break
    return "".join(out)


def _decode_line(text: str, attribs: str, num_to_attrib: dict, palette) -> list[dict]:
    if not attribs:
        return [{"text": text}] if text else []
    nodes: list[dict] = []
    # idx 为 UTF-16 code unit 偏移（与 apool +N / JS String 一致），不是 Python 码点下标
    idx = 0
    pending: list[int] = []
    for m in re.finditer(r"(\*[0-9a-z]+|\|[0-9a-z]+|\+[0-9a-z]+|=[0-9a-z]+|-[0-9a-z]+)", attribs):
        op = m.group(0)
        code, num = op[0], op[1:]
        if code == "*":
            pending.append(int(num, 36))
        elif code == "+":
            length = int(num, 36)
            chunk = _slice_utf16(text, idx, length)
            idx += length
            if chunk:
                nodes.append(_make_node(chunk, pending, num_to_attrib, palette))
            pending = []
        elif code != "|":
            pending = []
    total = _utf16_len(text)
    if idx < total:
        rest = _slice_utf16(text, idx, total - idx)
        if rest:
            nodes.append({"text": rest})
    return nodes


def _to_lines(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [v[k] or "" for k in sorted(v.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)]
    return []


def merge_adjacent(nodes: list[dict]) -> list[dict]:
    out: list[dict] = []
    for n in nodes:
        last = out[-1] if out else None
        if (
            last
            and not last.get("link")
            and not n.get("link")
            and not last.get("equation")
            and not n.get("equation")
            and last.get("bold") == n.get("bold")
            and last.get("italic") == n.get("italic")
            and last.get("strike") == n.get("strike")
            and last.get("underline") == n.get("underline")
            and last.get("inlineCode") == n.get("inlineCode")
            and last.get("color") == n.get("color")
            and last.get("background") == n.get("background")
        ):
            last["text"] = str(last.get("text", "")) + str(n.get("text", ""))
        else:
            out.append(dict(n))
    return out


def decode_text(text_data, palette) -> list[dict]:
    data = text_data or {}
    iat = data.get("initialAttributedTexts") or {}
    num_to_attrib = (data.get("apool") or {}).get("numToAttrib") or {}
    texts = _to_lines(iat.get("text"))
    attribs_arr = _to_lines(iat.get("attribs"))
    out: list[dict] = []
    for i, t in enumerate(texts):
        if i > 0:
            out.append({"text": "\n"})
        out.extend(_decode_line(t, attribs_arr[i] if i < len(attribs_arr) else "", num_to_attrib, palette))
    return merge_adjacent(out)


def plain_text(nodes) -> str:
    return "".join(str(n.get("equation") if n.get("equation") is not None else n.get("text", "")) for n in (nodes or []))


def _for_markdown_inline(nodes) -> list[dict]:
    """MD 路径剥离 color/background/underline，便于相邻同强调合并（避免 **a****b**）。"""
    out = []
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        cleaned = {
            k: v
            for k, v in node.items()
            if k not in ("color", "background", "underline")
        }
        out.append(cleaned)
    return out


def render_inline(nodes) -> str:
    """Markdown 行内渲染：合并相邻粗体/斜体，避免 **** 碎片，并确保格式化标记周围的间距安全。"""
    lst = merge_adjacent(_for_markdown_inline(nodes))
    parts = []
    for node in lst:
        if node.get("text") == "\n":
            parts.append("  \n")
            continue
        if node.get("equation"):
            parts.append(f"${str(node['equation']).strip()}$")
            continue

        import re
        raw_text = str(node.get("text", ""))
        m = re.match(r'^(\s*)(.*?)(\s*)$', raw_text, re.DOTALL)
        if m:
            l_sp, text, r_sp = m.groups()
        else:
            l_sp, text, r_sp = "", raw_text, ""

        if not text:
            if l_sp or r_sp:
                parts.append(l_sp + r_sp)
            continue

        if node.get("inlineCode"):
            text = f"`{text.replace('`', '\\`')}`"

        is_bold = node.get("bold")
        is_italic = node.get("italic")

        if is_bold and is_italic:
            text = f"***{text}***"
        elif is_bold:
            text = f"**{text}**"
        elif is_italic:
            text = f"*{text}*"

        if node.get("strike"):
            text = f"~~{text}~~"
        if node.get("link"):
            dest = str(node["link"] or "").replace("\r", "").replace("\n", "").replace(">", "%3E")
            text = f"[{text}](<{dest}>)"

        parts.append(l_sp + text + r_sp)

    out = ""
    for p in parts:
        if out and out.endswith(("*", "~", "`")):
            if p and not p[0].isspace() and p[0] not in ".,:;?!，。：；？！）)]】”\"'":
                out += " "
        elif out and not out[-1].isspace() and out[-1] not in ".,:;?!，。：；？！（([【“\"'":
            if p.startswith(("*", "~", "`")):
                out += " "
        out += p

    return out
