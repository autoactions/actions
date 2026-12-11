"""飞书原生 diagram（mxGraph）→ SVG，并替换正文占位。"""

from __future__ import annotations

import html as html_lib
import re
from typing import Any

from ..assets import AssetSink

_NAMED_KEY = re.compile(r"^(?:-\d+-)?(.+)$")


def extract_diagram_extra(data: dict[str, Any] | None) -> dict[str, Any]:
    raw = data if isinstance(data, dict) else {}
    src = raw.get("diagram") if isinstance(raw.get("diagram"), dict) else {}
    if not src and (
        raw.get("mxCellMap")
        or raw.get("diagramType")
        or isinstance(raw.get("data"), dict)
    ):
        src = raw
    inner = src.get("data") if isinstance(src.get("data"), dict) else {}
    if not inner and (src.get("mxCellMap") or src.get("mxGraphModel")):
        inner = src
    extra: dict[str, Any] = {
        "diagramType": str(src.get("diagramType") or raw.get("diagramType") or ""),
        "mxCellMap": inner.get("mxCellMap") if isinstance(inner.get("mxCellMap"), dict) else {},
        "mxGraphModel": inner.get("mxGraphModel") if isinstance(inner.get("mxGraphModel"), dict) else {},
        "mxCellList": list(inner.get("mxCellList") or []),
    }
    token = src.get("token") or raw.get("token") or ""
    if token:
        extra["token"] = str(token)
    return extra


def diagram_md_mark(block_id: str) -> str:
    return f"<!--web-capture-diagram:{block_id}-->"


def render_diagram_svg(extra: dict[str, Any] | None) -> str:
    payload = extra if isinstance(extra, dict) else {}
    cells = payload.get("mxCellMap") if isinstance(payload.get("mxCellMap"), dict) else {}
    order = [str(x) for x in (payload.get("mxCellList") or [])]
    if not order:
        order = list(cells)
    primitives: list[str] = []
    xs: list[float] = []
    ys: list[float] = []

    def note(x: float, y: float) -> None:
        xs.append(x)
        ys.append(y)

    for cid in order:
        cell = cells.get(cid)
        if not isinstance(cell, dict):
            continue
        style = _parse_style(cell.get("style"))
        geom = _named(cell, "mxGeometry")
        if not isinstance(geom, dict):
            continue
        if str(cell.get("edge")) == "1" or style.get("endArrow") or style.get("curved"):
            points = _edge_points(geom)
            if len(points) < 2:
                continue
            for x, y in points:
                note(x, y)
            primitives.append(_edge_svg(points, style))
            continue
        if str(cell.get("vertex")) != "1" and not cell.get("value"):
            continue
        x, y, w, h = _box(geom)
        note(x, y)
        note(x + w, y + h)
        primitives.append(_vertex_svg(x, y, w, h, str(cell.get("value") or ""), style))

    if not primitives:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 160 64" width="160" height="64">'
            '<text x="80" y="36" text-anchor="middle" font-size="14" fill="#666">流程图</text></svg>'
        )

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    pad = 16.0
    vb_x, vb_y = min_x - pad, min_y - pad
    vb_w = max(max_x - min_x + pad * 2, 1.0)
    vb_h = max(max_y - min_y + pad * 2, 1.0)
    body = "\n".join(p for p in primitives if p)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{_n(vb_x)} {_n(vb_y)} {_n(vb_w)} {_n(vb_h)}" '
        f'width="{_n(vb_w)}" height="{_n(vb_h)}">'
        '<defs><marker id="web-capture-arrow" markerWidth="10" markerHeight="7" '
        'refX="9" refY="3.5" orient="auto">'
        '<polygon points="0 0, 10 3.5, 0 7" fill="context-stroke"/></marker></defs>'
        f"{body}</svg>"
    )


def merge_diagram_meta(*results: dict[str, Any]) -> list[dict[str, Any]]:
    meta: list[dict[str, Any]] = []
    seen: set[str] = set()
    for result in results:
        for item in (result or {}).get("diagrams") or []:
            block_id = str(item.get("blockId") or "")
            if not block_id or block_id in seen:
                continue
            seen.add(block_id)
            meta.append(item)
    return meta


def apply_diagram_svgs(
    markdown: str,
    diagrams: list[dict[str, Any]],
    *,
    sink: AssetSink,
) -> dict[str, Any]:
    """把 diagram 占位转换成引用的本地 SVG 文件。"""
    md_out = markdown
    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in diagrams or []:
        block_id = str(item.get("blockId") or "")
        if not block_id or block_id in seen:
            continue
        seen.add(block_id)
        extra = item.get("diagram") if isinstance(item.get("diagram"), dict) else {}
        rel = ""
        try:
            svg = render_diagram_svg(extra)
            data = svg.encode("utf-8")
            rel = sink.save_image(data, "image/svg+xml", token=block_id)
        except Exception:
            rel = ""
        if rel:
            md_out = md_out.replace(diagram_md_mark(block_id), f"![流程图](<{rel}>)")
            images.append({"path": rel, "token": block_id, "name": "流程图"})
            continue
        md_out = md_out.replace(diagram_md_mark(block_id), "*[流程图]*")
    return {"markdown": md_out, "images": images}


def _named(obj: dict[str, Any], name: str) -> Any:
    if name in obj:
        return obj[name]
    for key, value in obj.items():
        match = _NAMED_KEY.match(str(key))
        if match and match.group(1) == name:
            return value
    return None


def _parse_style(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in str(raw or "").split(";"):
        piece = part.strip()
        if not piece:
            continue
        if "=" not in piece:
            out[piece] = "1"
            continue
        key, _, value = piece.partition("=")
        out[key.strip()] = value.strip()
    return out


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _n(value: float) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _box(geom: dict[str, Any]) -> tuple[float, float, float, float]:
    return (
        _num(geom.get("x")),
        _num(geom.get("y")),
        max(_num(geom.get("width"), 0.0), 0.0),
        max(_num(geom.get("height"), 0.0), 0.0),
    )


def _point(obj: Any) -> tuple[float, float] | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("x") is None or obj.get("y") is None:
        return None
    return (_num(obj.get("x")), _num(obj.get("y")))


def _edge_points(geom: dict[str, Any]) -> list[tuple[float, float]]:
    source: tuple[float, float] | None = None
    target: tuple[float, float] | None = None
    waypoints: list[tuple[float, float]] = []
    for key, value in geom.items():
        label = _NAMED_KEY.match(str(key))
        name = label.group(1) if label else str(key)
        if name == "mxPoint" and isinstance(value, dict):
            pt = _point(value)
            if pt is None:
                continue
            role = str(value.get("as") or "")
            if role == "sourcePoint":
                source = pt
            elif role == "targetPoint":
                target = pt
            else:
                waypoints.append(pt)
        elif name == "Array" and isinstance(value, dict):
            for _akey, inner in sorted(value.items(), key=lambda item: str(item[0])):
                pt = _point(inner)
                if pt is not None:
                    waypoints.append(pt)
    points: list[tuple[float, float]] = []
    if source:
        points.append(source)
    points.extend(waypoints)
    if target:
        points.append(target)
    return points


def _stroke(style: dict[str, str]) -> tuple[str, float]:
    color = style.get("strokeColor") or "#111111"
    if color.lower() in ("none", "transparent"):
        color = "#111111"
    width = _num(style.get("strokeWidth"), 1.5) or 1.5
    return color, width


def _edge_svg(points: list[tuple[float, float]], style: dict[str, str]) -> str:
    color, width = _stroke(style)
    pts = " ".join(f"{_n(x)},{_n(y)}" for x, y in points)
    marker = ""
    end_arrow = (style.get("endArrow") or "").lower()
    if end_arrow and end_arrow not in ("none", "0"):
        marker = ' marker-end="url(#web-capture-arrow)"'
    if style.get("curved") == "1" and len(points) >= 3:
        d = [f"M {_n(points[0][0])} {_n(points[0][1])}"]
        for x, y in points[1:]:
            d.append(f"L {_n(x)} {_n(y)}")
        return (
            f'<path d="{" ".join(d)}" fill="none" stroke="{html_lib.escape(color, quote=True)}" '
            f'stroke-width="{_n(width)}" stroke-linecap="round" stroke-linejoin="round"{marker}/>'
        )
    return (
        f'<polyline points="{pts}" fill="none" stroke="{html_lib.escape(color, quote=True)}" '
        f'stroke-width="{_n(width)}" stroke-linecap="round" stroke-linejoin="round"{marker}/>'
    )


def _vertex_svg(x: float, y: float, w: float, h: float, value: str, style: dict[str, str]) -> str:
    text = _plain_label(value)
    is_text = "text" in style or style.get("strokeColor", "").lower() == "none"
    fill = style.get("fillColor") or ("none" if is_text else "#ffffff")
    stroke = style.get("strokeColor") or ("none" if is_text else "#111111")
    font_size = _num(style.get("fontSize"), 14.0) or 14.0
    parts: list[str] = []
    if not is_text:
        rx = 6 if style.get("rounded") not in ("0", "false") else 0
        parts.append(
            f'<rect x="{_n(x)}" y="{_n(y)}" width="{_n(max(w, 1))}" height="{_n(max(h, 1))}" '
            f'rx="{rx}" fill="{html_lib.escape(fill, quote=True)}" stroke="{html_lib.escape(stroke, quote=True)}"/>'
        )
    if text:
        tx = x + (w / 2 if w else 0)
        ty = y + (h / 2 if h else font_size)
        parts.append(
            f'<text x="{_n(tx)}" y="{_n(ty)}" text-anchor="middle" dominant-baseline="middle" '
            f'font-size="{_n(font_size)}" fill="#111111">{html_lib.escape(text)}</text>'
        )
    return "".join(parts)


def _plain_label(value: str) -> str:
    text = re.sub(r"<[^>]+>", "", str(value or ""))
    return html_lib.unescape(text).strip()
