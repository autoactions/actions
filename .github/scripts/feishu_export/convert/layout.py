"""布局辅助。"""

from __future__ import annotations

import re
from urllib.parse import unquote


CODE_LANGUAGE_MAP = {
    1: "plaintext", 2: "abap", 3: "ada", 4: "apache", 5: "apex",
    6: "assembly", 7: "bash", 8: "c", 9: "csharp", 10: "cpp",
    11: "css", 12: "coffeescript", 13: "d", 14: "dart", 15: "delphi",
    16: "django", 17: "dockerfile", 18: "erlang", 19: "fortran", 20: "foxpro",
    21: "go", 22: "groovy", 23: "html", 24: "htmlbars", 25: "http",
    26: "haskell", 27: "json", 28: "java", 29: "javascript", 30: "julia",
    31: "kotlin", 32: "latex", 33: "lisp", 34: "logo", 35: "lua",
    36: "matlab", 37: "makefile", 38: "markdown", 39: "nginx", 40: "objective",
    41: "openedgeabl", 42: "php", 43: "perl", 44: "postscript", 45: "powershell",
    46: "prolog", 47: "protobuf", 48: "python", 49: "r", 50: "rpg",
    51: "ruby", 52: "rust", 53: "sas", 54: "scss", 55: "sql",
    56: "scala", 57: "scheme", 58: "scratch", 59: "shell", 60: "swift",
    61: "thrift", 62: "typescript", 63: "vbscript", 64: "visual", 65: "xml",
    66: "yaml",
}


def normalize_align(value) -> str | None:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw in ("left", "right", "center", "justify"):
        return raw
    mapping = {"1": "left", "2": "center", "3": "right"}
    return mapping.get(raw)


def normalize_sequence(value) -> int | None:
    if value is None:
        return None
    try:
        n = int(value)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def normalize_text_indent(value) -> float | None:
    if value is None:
        return None
    try:
        n = float(value)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def resolve_code_language(value) -> str:
    if value is None:
        return ""
    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
        return CODE_LANGUAGE_MAP.get(int(value), str(value))
    return str(value)


def decode_link_value(value) -> str | None:
    """链接值归一：仅接受 http(s)/mailto/tel/lark/feishu 或文档内相对路径。

    布尔标记（如 isAutoRecognizeUrl=true）与脏字符串返回 None，对齐 Node decodeLinkValue。
    """
    if value is None or value == "":
        return None
    try:
        decoded = unquote(str(value))
    except Exception:
        decoded = str(value)
    match = re.search(r'(?:https?://|mailto:|tel:|lark:|feishu:)[^\s"\'<>]+', decoded, re.I)
    if match:
        return match.group(0)
    trimmed = decoded.strip()
    if (
        trimmed
        and not re.search(r'[\s<>"]', trimmed)
        and (trimmed.startswith("/") or trimmed.startswith("#") or "/" in trimmed)
    ):
        # 排除布尔/无协议垃圾
        if trimmed.lower() in ("true", "false", "null", "undefined", "1", "0"):
            return None
        return trimmed
    return None


def caption_plain(caption, plain_fn) -> str:
    if caption is None:
        return ""
    if isinstance(caption, str):
        return caption.strip()
    if isinstance(caption, dict):
        return plain_fn(caption).strip()
    return ""
