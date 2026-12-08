"""SVG sanitizer, server-side Mystery redactor, <text> clue extractor, and background-rect tagger."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Iterable

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)

# Allowlist sanitizer: anything not listed here is dropped (never "blocklist and hope").
ALLOWED_TAGS = {
    "svg", "g", "defs", "symbol", "use", "title", "desc",
    "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "text", "tspan",
    "lineargradient", "radialgradient", "stop", "clippath", "mask", "pattern", "marker",
    "filter", "fegaussianblur", "feoffset", "feblend", "fecolormatrix", "fecomposite",
    "feflood", "femerge", "femergenode", "fedropshadow",
}
# Containers we unwrap (keep children, drop the element itself), e.g. <a href=...>.
UNWRAP_TAGS = {"a", "switch"}
ALLOWED_ATTRS = {
    "id", "class", "style", "transform", "viewbox", "preserveaspectratio", "width", "height",
    "x", "y", "x1", "x2", "y1", "y2", "cx", "cy", "r", "rx", "ry", "dx", "dy", "d", "points",
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity",
    "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset", "stroke-miterlimit",
    "opacity", "clip-path", "clip-rule", "clippathunits", "mask", "filter", "paint-order",
    "font-family", "font-size", "font-weight", "font-style", "letter-spacing", "text-anchor",
    "dominant-baseline", "alignment-baseline", "baseline-shift", "text-decoration", "writing-mode",
    "visibility", "display", "color", "vector-effect", "shape-rendering", "text-rendering",
    "offset", "stop-color", "stop-opacity", "gradientunits", "gradienttransform", "spreadmethod",
    "fx", "fy", "patternunits", "patterncontentunits", "patterntransform", "markerwidth",
    "markerheight", "markerunits", "refx", "refy", "orient", "marker-start", "marker-mid",
    "marker-end", "stddeviation", "in", "in2", "result", "mode", "operator", "values", "type",
    "flood-color", "flood-opacity", "k1", "k2", "k3", "k4", "filterunits", "primitiveunits",
    "href", "role", "aria-label", "aria-labelledby", "aria-hidden", "version", "space", "lang",
}
_CTRL_WS_RE = re.compile(r"[\x00-\x20\x7f-\x9f\u200b-\u200f\u2028\u2029\ufeff]+")
_URL_REF_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE)


def _squash(value: str) -> str:
    """Remove whitespace/control chars and lowercase so 'java\tscript:' == 'javascript:'."""
    return _CTRL_WS_RE.sub("", value or "").lower()


def _safe_href(value: str) -> bool:
    # Only internal fragment references (e.g. <use href="#part-1">) are allowed.
    return _squash(value).startswith("#")


def _safe_css(value: str) -> bool:
    squashed = _squash(value)
    if any(bad in squashed for bad in ("javascript:", "vbscript:", "expression(", "@import", "behavior:", "-moz-binding")):
        return False
    for _q, target in _URL_REF_RE.findall(value or ""):
        if not _squash(target).startswith("#"):
            return False
    return True


METADATA_TAGS = {"title", "desc"}
WHITE_FILLS = {
    "#fff",
    "#ffffff",
    "white",
    "rgb(255,255,255)",
    "rgb(255, 255, 255)",
    "#fbf7ee",
    "#fffdf8",
    "#f7f1e3",
    "#f3eee3",
}

DATE_RE = re.compile(
    r"^(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,?\s*\d{2,4})?|\d{4}-\d{2}-\d{2}|\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?|\d{4}|\d{1,2}:\d{2}\s*(?:AM|PM|UTC|CEST|EDT|CDT)?)$",
    re.IGNORECASE,
)
NUMBER_RE = re.compile(r"^[\+\-~$€£]?\d[\d,\.\s]*(?:[KMBkmb%]|k|M|x|×)?$")


def _strip_ns(tag: str) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _classify_clue(text: str, redact_keywords: list[str]) -> tuple[str, bool]:
    cleaned = text.strip()
    lower = cleaned.lower()

    is_spoiler = False
    for kw in redact_keywords:
        kw_clean = kw.strip().lower()
        if kw_clean and kw_clean in lower:
            is_spoiler = True
            break

    if is_spoiler:
        return "entity", True
    if DATE_RE.match(cleaned):
        return "date", False
    if NUMBER_RE.match(cleaned):
        return "number", False
    return "label", False


def should_redact_in_mystery(clue_kind: str, is_spoiler: bool, asset_kind: str) -> bool:
    """Deterministic Mystery-mode redaction policy applied server-side and client-side."""
    if is_spoiler:
        return True
    if asset_kind not in ("chart", "lang_chart") and clue_kind == "label":
        return True
    return False


def _sanitize_attrs(elem: ET.Element) -> None:
    for attr_name in list(elem.attrib.keys()):
        local = _strip_ns(attr_name).lower()
        value = elem.attrib.get(attr_name) or ""
        if local.startswith("data-"):
            # data-* never executes, but still refuse anything URL-ish with a script scheme
            if "javascript:" in _squash(value):
                del elem.attrib[attr_name]
            continue
        if local not in ALLOWED_ATTRS:
            del elem.attrib[attr_name]
            continue
        if local == "href" and not _safe_href(value):
            del elem.attrib[attr_name]
            continue
        if not _safe_css(value):
            del elem.attrib[attr_name]


def _sanitize_element(parent: ET.Element, *, strip_metadata: bool = False) -> None:
    idx = 0
    while idx < len(parent):
        child = parent[idx]
        if not isinstance(child.tag, str):  # comments / processing instructions
            parent.remove(child)
            continue
        tag_lower = _strip_ns(child.tag).lower()
        if tag_lower in UNWRAP_TAGS:
            grandchildren = list(child)
            parent.remove(child)
            for offset, gc in enumerate(grandchildren):
                parent.insert(idx + offset, gc)
            continue  # re-examine the hoisted children at the same index
        if tag_lower not in ALLOWED_TAGS or (strip_metadata and tag_lower in METADATA_TAGS):
            parent.remove(child)
            continue
        _sanitize_attrs(child)
        _sanitize_element(child, strip_metadata=strip_metadata)
        idx += 1


def _extract_svg_fragment(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:svg|xml)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("<svg")
    end = text.rfind("</svg>")
    if start != -1 and end != -1:
        return text[start : end + 6]
    return text


def _num(val: str | None, default: float) -> float:
    m = re.search(r"-?[\d\.]+", str(val or ""))
    return float(m.group(0)) if m else default


def _is_background_rect(elem: ET.Element, vb_w: float, vb_h: float) -> bool:
    if elem.attrib.get("data-role") == "background":
        return True
    fill = (elem.attrib.get("fill") or "").strip().lower()
    if fill not in WHITE_FILLS:
        return False
    w_raw = (elem.attrib.get("width") or "").strip()
    h_raw = (elem.attrib.get("height") or "").strip()
    if w_raw == "100%" and h_raw == "100%":
        return True
    rw = _num(w_raw, 0.0)
    rh = _num(h_raw, 0.0)
    return vb_w > 0 and vb_h > 0 and rw >= vb_w * 0.85 and rh >= vb_h * 0.85


def _mask_text_element(elem: ET.Element, mask_len: int) -> None:
    """Replace all text content inside a <text> element and its <tspan> children with block chars."""
    blocks = "█" * max(4, min(14, mask_len))
    has_children = len(list(elem)) > 0
    if not has_children:
        elem.text = blocks
        return
    replaced_any = False
    if elem.text and elem.text.strip():
        elem.text = blocks
        replaced_any = True
    for child in elem.iter():
        if child is elem:
            continue
        if child.text and child.text.strip():
            seg_len = max(3, min(12, len(child.text.strip())))
            child.text = "█" * seg_len
            replaced_any = True
        if child.tail and child.tail.strip():
            child.tail = " "
    if not replaced_any:
        elem.text = blocks


def process_svg(
    raw_svg: str,
    redact_keywords: Iterable[str] | None = None,
    prefix: str = "clue",
    *,
    strip_metadata: bool = False,
    redact_unrevealed: bool = False,
    asset_kind: str = "chart",
    revealed_clue_ids: set[str] | None = None,
) -> dict:
    """
    Sanitize an SVG string, tag opaque canvas background rects for X-Ray blending,
    annotate every non-empty <text> element with deterministic data-clue-* attributes,
    and (when redact_unrevealed=True) physically redact unrevealed clue text SERVER-SIDE
    so DevTools / network JSON never leaks hidden labels!
    """
    keywords = [k for k in (redact_keywords or []) if k and k.strip()]
    revealed_set = revealed_clue_ids or set()
    cleaned_xml = _extract_svg_fragment(raw_svg)

    try:
        root = ET.fromstring(cleaned_xml)
    except ET.ParseError as exc:
        return {
            "valid": False,
            "error": f"Invalid SVG XML: {exc}",
            "svg": "",
            "viewBox": "0 0 1024 688",
            "width": 1024,
            "height": 688,
            "clues": [],
            "secret_clues_map": {},
            "stats": {
                "text_count": 0,
                "spoiler_count": 0,
                "path_count": 0,
                "group_count": 0,
                "size_kb": 0.0,
            },
        }

    if _strip_ns(root.tag).lower() != "svg":
        root = ET.Element(f"{{{SVG_NS}}}svg")
    _sanitize_attrs(root)
    _sanitize_element(root, strip_metadata=strip_metadata)

    view_box = root.attrib.get("viewBox")
    w_num = _num(root.attrib.get("width"), 1024.0)
    h_num = _num(root.attrib.get("height"), 688.0)

    if not view_box:
        view_box = f"0 0 {int(round(w_num))} {int(round(h_num))}"
        root.attrib["viewBox"] = view_box
    else:
        parts = [p for p in re.split(r"[\s,]+", view_box.strip()) if p]
        if len(parts) == 4:
            try:
                w_num = float(parts[2])
                h_num = float(parts[3])
            except ValueError:
                pass

    root.attrib.setdefault("preserveAspectRatio", "xMidYMid meet")

    clues: list[dict] = []
    secret_clues_map: dict[str, dict] = {}
    path_count = 0
    group_count = 0
    clue_idx = 0

    for elem in root.iter():
        tag = _strip_ns(elem.tag)
        if tag == "path":
            path_count += 1
        elif tag == "g":
            group_count += 1
        elif tag == "rect":
            if _is_background_rect(elem, w_num, h_num):
                elem.attrib["data-dd-bg"] = "true"
        elif tag == "text":
            if elem.attrib.get("data-dd-ignore") == "true":
                continue
            full_text = " ".join("".join(elem.itertext()).split()).strip()
            if not full_text:
                continue
            clue_idx += 1
            clue_id = f"{prefix}-{clue_idx}"
            kind, is_spoiler = _classify_clue(full_text, keywords)
            elem.attrib["data-clue-id"] = clue_id
            elem.attrib["data-clue-kind"] = kind
            elem.attrib["data-clue-spoiler"] = "true" if is_spoiler else "false"

            secret_clues_map[clue_id] = {
                "id": clue_id,
                "text": full_text,
                "kind": kind,
                "spoiler": is_spoiler,
            }

            is_masked = (
                redact_unrevealed
                and should_redact_in_mystery(kind, is_spoiler, asset_kind)
                and (clue_id not in revealed_set)
            )
            if is_masked:
                _mask_text_element(elem, len(full_text))
                elem.attrib["data-clue-redacted"] = "true"
                if "data-clue-text" in elem.attrib:
                    del elem.attrib["data-clue-text"]
                clues.append(
                    {
                        "id": clue_id,
                        "text": "[REDACTED]",
                        "kind": kind,
                        "spoiler": is_spoiler,
                        "redacted": True,
                    }
                )
            else:
                elem.attrib["data-clue-text"] = full_text
                elem.attrib["data-clue-redacted"] = "false"
                clues.append(
                    {
                        "id": clue_id,
                        "text": full_text,
                        "kind": kind,
                        "spoiler": is_spoiler,
                        "redacted": False,
                    }
                )

    serialized = ET.tostring(root, encoding="unicode")
    size_kb = round(len(serialized.encode("utf-8")) / 1024.0, 2)

    return {
        "valid": True,
        "error": None,
        "svg": serialized,
        "viewBox": view_box,
        "width": round(w_num, 2),
        "height": round(h_num, 2),
        "clues": clues,
        "secret_clues_map": secret_clues_map,
        "stats": {
            "text_count": len(clues),
            "spoiler_count": sum(1 for c in clues if c["spoiler"]),
            "path_count": path_count,
            "group_count": group_count,
            "size_kb": size_kb,
        },
    }
