"""飞书色板解析与页内探针。"""

from __future__ import annotations

import json
import re
from typing import Any


class PaletteResolutionError(Exception):
    def __init__(self, domain: str, value: Any):
        super().__init__(f"页面色板无法解析 {domain} 颜色：{value}")
        self.domain = domain
        self.value = value


COLOR_SEMANTICS = (
    {"name": "red", "className": "pink", "variableName": "red"},
    {"name": "orange", "className": "orange", "variableName": "orange"},
    {"name": "yellow", "className": "yellow", "variableName": "sunflower"},
    {"name": "green", "className": "green", "variableName": "green"},
    {"name": "blue", "className": "blue", "variableName": "blue"},
    {"name": "purple", "className": "purple", "variableName": "purple"},
    {"name": "gray", "className": "gray", "variableName": "neutral"},
)

FS_DOC_EMOJI = {
    "alarm_clock": "⏰", "bulb": "💡", "fire": "🔥", "star": "⭐", "warning": "⚠️",
    "white_check_mark": "✅", "x": "❌", "question": "❓", "thumbsup": "👍", "heart": "❤️",
    "rocket": "🚀", "memo": "📝", "book": "📖", "pushpin": "📌",
}


def empty_palette() -> dict:
    return {
        "text": {"index": {}, "named": {}},
        "highlight": {"index": {}, "named": {}},
        "calloutBackground": {"index": {}, "named": {}},
        "calloutBorder": {"index": {}, "named": {}},
    }


def build_palette_probe_specs() -> dict:
    """按飞书协议生成页面探针规格（不含具体色值）。"""
    text = [
        {
            "index": offset + 1,
            "name": semantic["name"],
            "className": f"textHighlight-{semantic['className']}-text",
        }
        for offset, semantic in enumerate(COLOR_SEMANTICS)
    ]
    highlight = []
    for tone in ("light", "dark"):
        for offset, semantic in enumerate(COLOR_SEMANTICS):
            highlight.append({
                "index": offset + 1 + (len(COLOR_SEMANTICS) if tone == "dark" else 0),
                "name": semantic["name"],
                "tone": tone,
                "className": f"text-highlight-background-{semantic['className']}-{tone}-bg",
            })
    callout_background = []
    for offset, semantic in enumerate(COLOR_SEMANTICS):
        variable = (
            "--ccmtoken-doc-highlightcolor-callout-neutral-light"
            if semantic["name"] == "gray"
            else f"--ccmtoken-doc-highlightcolor-bg-{semantic['variableName']}-soft"
        )
        callout_background.append({
            "index": offset + 1,
            "name": semantic["name"],
            "variable": variable,
        })
    callout_border = []
    for offset, semantic in enumerate(COLOR_SEMANTICS):
        if semantic["name"] == "gray":
            variable = "--ccmtoken-doc-blockbackground-gray"
        elif semantic["name"] == "yellow":
            variable = "--ccmtoken-doc-calloutborder-yellow-solid"
        else:
            variable = f"--ccmtoken-doc-calloutborder-{semantic['variableName']}"
        callout_border.append({
            "index": offset + 1,
            "name": semantic["name"],
            "variable": variable,
        })
    return {
        "text": text,
        "highlight": highlight,
        "calloutBackground": callout_background,
        "calloutBorder": callout_border,
    }


# 页内执行：与 Node extractRuntimePalette 对齐（由 runtime_palette_expression 注入 specs）
_EXTRACT_RUNTIME_PALETTE_JS = r"""function extractRuntimePalette(specs) {
  const doc = document;
  const view = doc.defaultView || window;
  const getStyle = (element) => view.getComputedStyle(element);
  const compact = (value) => String(value || '').trim().replace(/\s+/g, '');
  const isVisibleColor = (value) => {
    const color = compact(value).toLowerCase();
    return Boolean(color && color !== 'transparent' && color !== 'rgba(0,0,0,0)');
  };
  const result = {
    text: { index: {}, named: {} },
    highlight: { index: {}, named: {} },
    calloutBackground: { index: {}, named: {} },
    calloutBorder: { index: {}, named: {} },
  };
  const container = doc.createElement('div');
  container.setAttribute('data-web-capture-palette-probes', '');
  container.style.cssText = 'position:fixed;left:-10000px;top:-10000px;visibility:hidden;pointer-events:none;';
  const baseline = doc.createElement('span');
  baseline.textContent = 'x';
  container.appendChild(baseline);
  doc.documentElement.appendChild(container);
  try {
    const baselineStyle = getStyle(baseline);
    const baselineColor = compact(baselineStyle.color);
    const baselineBackground = compact(baselineStyle.backgroundColor);
    for (const probe of specs.text) {
      const element = doc.createElement('span');
      element.className = 'textHighlight ' + probe.className;
      element.textContent = 'x';
      container.appendChild(element);
      const color = compact(getStyle(element).color);
      if (isVisibleColor(color) && color !== baselineColor) {
        result.text.index[String(probe.index)] = color;
        result.text.named[probe.name] = color;
        if (probe.name === 'red') result.text.named.pink = color;
      }
    }
    for (const probe of specs.highlight) {
      const element = doc.createElement('span');
      element.className = 'text-highlight-background ' + probe.className;
      element.textContent = 'x';
      container.appendChild(element);
      const color = compact(getStyle(element).backgroundColor);
      if (isVisibleColor(color) && color !== baselineBackground) {
        result.highlight.index[String(probe.index)] = color;
        result.highlight.named[probe.name + '-' + probe.tone] = color;
        if (probe.name === 'red') result.highlight.named['pink-' + probe.tone] = color;
      }
    }
    const rootStyle = getStyle(doc.documentElement);
    const readVariable = (probe, property) => {
      if (!String(rootStyle.getPropertyValue(probe.variable) || '').trim()) return undefined;
      const element = doc.createElement('span');
      element.style[property] = 'var(' + probe.variable + ')';
      if (property === 'borderColor') element.style.borderStyle = 'solid';
      container.appendChild(element);
      const color = compact(getStyle(element)[property]);
      return isVisibleColor(color) ? color : undefined;
    };
    for (const probe of specs.calloutBackground) {
      const color = readVariable(probe, 'backgroundColor');
      if (!color) continue;
      result.calloutBackground.index[String(probe.index)] = color;
      result.calloutBackground.named[probe.name] = color;
    }
    for (const probe of specs.calloutBorder) {
      const color = readVariable(probe, 'borderColor');
      if (!color) continue;
      result.calloutBorder.index[String(probe.index)] = color;
      result.calloutBorder.named[probe.name] = color;
    }
  } finally {
    container.remove();
  }
  return result;
}"""


def runtime_palette_expression() -> str:
    """可直接 page.evaluate 的表达式字符串。"""
    specs = json.dumps(build_palette_probe_specs(), ensure_ascii=False)
    return f"({_EXTRACT_RUNTIME_PALETTE_JS})({specs})"


def normalize_palette_keys(palette: dict | None) -> dict:
    """将页内返回的 string index 键规范为 int，便于 lookup。"""
    if not palette:
        return empty_palette()
    out = empty_palette()
    for domain in out:
        src = palette.get(domain) or {}
        index = src.get("index") or {}
        named = src.get("named") or {}
        for k, v in index.items():
            try:
                out[domain]["index"][int(k)] = v
            except (TypeError, ValueError):
                out[domain]["index"][k] = v
            out[domain]["index"][str(k)] = v
        out[domain]["named"] = dict(named)
    return out


def extract_page_palette(page) -> dict:
    """从 Playwright page 提取计算色板；无样式时返回空结构（非伪造色值）。"""
    try:
        raw = page.evaluate(runtime_palette_expression())
    except Exception:
        return empty_palette()
    return normalize_palette_keys(raw if isinstance(raw, dict) else None)


def resolve_emoji(emoji_id) -> str:
    if emoji_id is None or emoji_id == "":
        return ""
    eid = str(emoji_id)
    if eid in FS_DOC_EMOJI:
        return FS_DOC_EMOJI[eid]
    return eid if any(ord(c) > 127 for c in eid) else ""


def _normalize_concrete_css_color(value) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if re.match(r"^rgba?\(", raw, re.I):
        compact = re.sub(r"\s+", "", raw)
        if re.match(r"^rgba?\(\d{1,3},\d{1,3},\d{1,3}(?:,(?:0|1|0?\.\d+))?\)$", compact, re.I):
            return compact.lower()
        return None
    if re.match(r"^#[0-9a-f]{3,8}$", raw, re.I):
        return raw.lower()
    if re.match(r"^[0-9a-f]{3}(?:[0-9a-f]{3})?$", raw, re.I):
        return f"#{raw.lower()}"
    return None


def _lookup_palette(value, palette_domain, domain: str, normalize_name) -> str | None:
    if value is None or value == "":
        return None
    concrete = _normalize_concrete_css_color(value)
    if concrete:
        return concrete
    raw = str(value).strip().lower()
    if raw == "0":
        return None
    numeric = raw.isdigit()
    if not palette_domain:
        raise PaletteResolutionError(domain, value)
    index = palette_domain.get("index") or {}
    named = palette_domain.get("named") or {}
    if numeric:
        n = int(raw)
        color = index.get(n)
        if color is None:
            color = index.get(raw) or index.get(str(n))
        if color:
            return color
        # 飞书偶发超出版本色板序号（如 background_color=15）；省略该色不阻断全文导出
        if n > 0 and index:
            return None
        raise PaletteResolutionError(domain, value)
    color = named.get(normalize_name(raw))
    if color:
        return color
    raise PaletteResolutionError(domain, value)


def resolve_text_color(value, palette) -> str | None:
    def norm(raw: str) -> str:
        raw = re.sub(r"^texthighlight-?", "", raw, flags=re.I)
        raw = re.sub(r"^text-?", "", raw, flags=re.I)
        raw = re.sub(r"-text$", "", raw, flags=re.I)
        return raw

    return _lookup_palette(value, (palette or {}).get("text"), "文字", norm)


def resolve_background_color(value, palette) -> str | None:
    def norm(raw: str) -> str:
        token = re.sub(r"^text-highlight-background-?", "", raw, flags=re.I)
        token = re.sub(r"^bg-?", "", token, flags=re.I)
        token = re.sub(r"-bg$", "", token, flags=re.I)
        if re.search(r"-(?:light|dark)$", token, re.I):
            return token
        return f"{token}-light"

    return _lookup_palette(value, (palette or {}).get("highlight"), "高亮背景", norm)


def resolve_callout_background_color(value, palette) -> str | None:
    return _lookup_palette(value, (palette or {}).get("calloutBackground"), "Callout 背景", lambda r: r)


def resolve_callout_border_color(value, palette) -> str | None:
    return _lookup_palette(value, (palette or {}).get("calloutBorder"), "Callout 边框", lambda r: r)
