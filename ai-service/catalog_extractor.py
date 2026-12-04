"""
Catalog extraction for ceramic / tile / bathware PDFs.

Design principles (accuracy over recall -- no invented data):

* A product record is only created from an explicit catalog label:
    - an application label such as "Wall : Statuario Poem, Glossy, 798x1598mm"
      or "FLOOR_ CALCUT VELATO_POSH_600X1200MM" (room-scene captions), or
    - a short label printed directly above/below a standalone product image
      (swatch grids such as "Statuario Poem", "1222 - Glossy", "AQUA DECOR 1").
  Marketing sentences, headings, tables and contact pages never become products.

* A product image is only ever a *standalone* product image (tile swatch,
  sanitaryware photo) that has the product's own label next to it.  Room
  scenes, covers, QR codes, logos, certificates and text graphics are rejected.
  Pixels are taken from the embedded image itself, so text or logos drawn on
  top of the page are not baked into the product image.

* Room-scene products get their image by matching the design name to a swatch
  elsewhere in the same PDF.  If no swatch exists, the image is left empty and
  ``imageReason`` explains why.
"""

from __future__ import annotations

import difflib
import hashlib
import io
import json
import logging
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import pymupdf
from PIL import Image, ImageStat

logger = logging.getLogger("ceramic_ai.extraction")
# Tesseract is multi-threaded by default; with several pages OCR'd in
# parallel that oversubscribes the CPU and becomes dramatically slower.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

SERVICE_DIR = os.path.dirname(os.path.abspath(__file__))
OCR_ZOOM = 3
OCR_MIN_WORD_CONF = 60
OCR_MIN_LINE_CONF = 75
OCR_WORKERS = max(1, int(os.getenv("OCR_WORKERS", "0")) or min(2, os.cpu_count() or 1))
# Bump when extraction rules change so cached results are recomputed.
EXTRACTOR_VERSION = "6.3.0"


# ============================================================
# VOCABULARY
# ============================================================

SIZE_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d{2,4}(?:\.\d{1,2})?)\s*[x×X*]\s*(\d{2,4}(?:\.\d{1,2})?)"
    r"(?:\s*[x×X*]\s*(\d{1,3}(?:\.\d{1,2})?))?\s*(mm|cm)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
THICKNESS_RE = re.compile(r"(?<![\w.x×])(\d{1,2}(?:\.\d)?)\s*mm\b(?!\s*[x×X*])", re.IGNORECASE)
PAGE_NUMBER_RE = re.compile(r"^\s*\d{1,3}\s*[\\/|]\s*\d{1,3}\s*$")
CODE_RE = re.compile(
    r"^(?:[A-Z]{1,5}[- ]?)?\d{3,6}(?:[- ]?[A-Z0-9]{1,5})?$|^(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9][A-Z0-9-]{3,15}$"
)
CODE_SURFACE_RE = re.compile(r"^\s*([A-Z0-9][A-Z0-9-]{2,15})\s*[-–:]\s*([A-Za-z][A-Za-z +]{1,30})\s*$", re.IGNORECASE)
LABELED_FIELD_RE = re.compile(r"^\s*(surface|finish|size|sizes|thickness|colou?r|code|sku|item\s*code)\s*[:\-]\s*(.+)$", re.IGNORECASE)

ROLE_TERMS = {
    "wall": "Wall", "floor": "Floor", "decor": "Decor", "table": "Table", "basin": "Basin",
    "bath tub": "Bath Tub", "bathtub": "Bath Tub", "stairs": "Stairs", "stair": "Stairs",
    "steps": "Steps", "step": "Steps", "riser": "Riser", "vanity top": "Vanity Top",
    "vanity": "Vanity", "counter": "Counter", "counter top": "Counter Top",
    "countertop": "Counter Top", "kitchen top": "Kitchen Top", "kitchen platform": "Kitchen Platform",
    "bed backdrop": "Bed Backdrop", "backdrop": "Backdrop", "swimming pool": "Swimming Pool",
    "pool": "Pool", "ceiling": "Ceiling", "facade": "Facade", "elevation": "Elevation",
    "column": "Column", "shelf": "Shelf", "island": "Island", "back splash": "Backsplash",
    "backsplash": "Backsplash", "splashback": "Splashback", "niche": "Niche", "bench": "Bench",
    "ledge": "Ledge", "tv unit": "TV Unit", "tv wall": "TV Wall", "accent wall": "Accent Wall",
    "feature wall": "Feature Wall", "skirting": "Skirting", "parking": "Parking",
    "pathway": "Pathway", "terrace": "Terrace", "balcony": "Balcony", "service desk": "Service Desk",
    "billing desk": "Billing Desk", "reception": "Reception", "wash basin": "Wash Basin",
    "platform": "Platform", "staircase": "Staircase", "window seal": "Window Sill",
    "window sill": "Window Sill", "working table": "Working Table", "work table": "Working Table",
}
_ROLE_ALT = "|".join(sorted((re.escape(r).replace(r"\ ", r"\s*") for r in ROLE_TERMS), key=len, reverse=True))
ROLE_LINE_RE = re.compile(
    rf"^\W*(?P<role>{_ROLE_ALT})\s*(?P<num>\d{{1,2}})?\s*[_:.\-–]\s*(?P<rest>\S.*)$",
    re.IGNORECASE,
)
# A role printed on its own line, with the product caption on the next line:
#   "Wall 1"                      "Working Table & Window Seal"
#   "Glam White - Gres Matt"      "Glam Cocoa - Gres Matt"
STACKED_ROLE_RE = re.compile(
    rf"^\W*(?P<role>{_ROLE_ALT})\s*\d{{0,2}}(?:\s*(?:&|and|/|,)\s*(?:{_ROLE_ALT})\s*\d{{0,2}})*\W*$",
    re.IGNORECASE,
)
# OCR sometimes garbles the role word ("Kall 2." / "Viall 2." / "3,"):
WEAK_ROLE_LINE_RE = re.compile(r"^\W*(?P<role>[A-Za-z]{1,7})?\s*(?P<num>\d{1,2})?\s*[_:.,]\s+(?P<rest>[A-Z].*)$")

KNOWN_SURFACES = {
    "glossy", "gloss", "high gloss", "super gloss", "matt", "matte", "satin", "polished", "lappato",
    "semi polished", "rustic", "structured", "carving", "sugar", "rocker", "leather", "protect",
    "anti skid", "anti-skid", "antiskid", "scs matt", "posh", "posh neo", "posh+", "feather touch",
    "pebble matt", "river carving", "evermatt", "xylotech", "lithotech", "raw texture", "silk",
    "velvet", "honed", "textured", "metallic", "punch", "grip", "endless", "stone matt", "soft matt",
    "dry granule", "glazed", "unglazed", "full body", "double charge", "nano", "colorbody", "colourbody",
}
SURFACE_SUFFIX_RE = re.compile(
    r"\b(matt|matte|gloss|glossy|polished|texture|touch|carving|finish|satin|lappato|rustic|"
    r"structured|sugar|tech|grip|honed|silk|velvet)\+?$",
    re.IGNORECASE,
)
PIECE_TERMS = {"corner", "border", "base", "carpet", "skirting", "listello", "insert", "highlighter", "decor", "strip"}
STOPWORDS = {
    "of", "the", "for", "with", "and", "any", "your", "our", "is", "are", "to", "in", "by", "from",
    "an", "a", "this", "that", "offers", "available", "all", "you", "we", "it", "its", "into", "on",
    "at", "as", "be", "more", "most", "can", "will", "has", "have", "every", "each", "where", "which",
}
NON_PRODUCT_RE = re.compile(
    r"\b(surfaces?|sizes?|thickness|type|series|collection|preview|combination|scan|virtual|"
    r"application|technology|random|faces|variation|designs?|colou?rs|formats?|features?|"
    r"catalog(?:ue)?|page|www|tel|mob|e-?mail|anti[- ]?(?:bacterial|viral)|certified|certificate|"
    r"warranty|packing|packaging|box|coverage|weight|pcs|sqm|sq\.?\s*ft|mrp|price|"
    r"specifications?|characteristics?|method|standard|iso|en\s*\d|toll|free|customer|care|"
    r"view|experience|explore|discover|introducing|inspired|available)\b",
    re.IGNORECASE,
)
TECHNICAL_MARKERS = ("method of testing", "technical specification", "modulus of rupture", "water absorption", "breaking strength")
CONTACT_RE = re.compile(r"@|\b(?:mob\.?|tel\.?|tele\.?|e-mail|toll free|road|highway|pin\s*code|branch office)\b", re.IGNORECASE)


# ============================================================
# SMALL HELPERS
# ============================================================

def clean_text(text: Any) -> str:
    text = str(text or "")
    text = text.replace(" ", " ").replace("ﬁ", "fi").replace("ﬂ", "fl")
    text = re.sub(r"[​-‍﻿\x08]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def design_key(name: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def display_name(name: str) -> str:
    name = clean_text(name).strip(" _-:,.|/")
    letters = [c for c in name if c.isalpha()]
    if letters and all(c.isupper() for c in letters) and not CODE_RE.match(name):
        name = " ".join(w if any(ch.isdigit() for ch in w) or "&" in w else w.capitalize() for w in name.split(" "))
    return name


def normalize_size(width: str, height: str, depth: Optional[str], unit: Optional[str]) -> str:
    size = f"{width}x{height}" + (f"x{depth}" if depth else "")
    return size + (unit.lower() if unit else "")


def find_sizes(text: str) -> List[Tuple[str, bool]]:
    """Returns (normalized size, is_parenthesized) tuples."""
    found = []
    for match in SIZE_RE.finditer(text):
        before = text[:match.start()].rstrip()
        parenthesized = before.endswith("(")
        size = normalize_size(match.group(1), match.group(2), match.group(3), match.group(4))
        if size not in [s for s, _ in found]:
            found.append((size, parenthesized))
    return found


def strip_sizes(text: str) -> str:
    text = re.sub(r"\(\s*" + SIZE_RE.pattern + r"\s*\)", " ", text, flags=re.IGNORECASE)
    return SIZE_RE.sub(" ", text)


def is_surface_term(value: str, learned: Optional[set] = None) -> bool:
    key = clean_text(value).lower().strip(" .:")
    if not key or len(key) > 40:
        return False
    if key in KNOWN_SURFACES or (learned and key in learned):
        return True
    words = key.split()
    return len(words) <= 4 and bool(SURFACE_SUFFIX_RE.search(key)) and not any(w in STOPWORDS for w in words)


def is_code(value: str) -> bool:
    value = clean_text(value).upper()
    if SIZE_RE.search(value) or re.fullmatch(r"\d{1,2}(?:\.\d)?MM", value):
        return False
    if re.fullmatch(r"(?:19|20)\d{2}", value):  # years
        return False
    if NON_PRODUCT_RE.search(value) or re.fullmatch(r"V\d{1,2}", value):
        return False
    return bool(CODE_RE.match(value))


def is_valid_name(value: str) -> bool:
    text = clean_text(value).strip(" _-:,.|/")
    if not (2 <= len(text) <= 48) or not re.search(r"[A-Za-z]{2}", text):
        return False
    words = text.split()
    if len(words) > 6:
        return False
    if any(w.lower().strip(",.") in STOPWORDS for w in words):
        return False
    if NON_PRODUCT_RE.search(text) or SIZE_RE.search(text) or THICKNESS_RE.search(text):
        return False
    if re.search(r"[,;!?]|\.\s|\.$", text):
        return False
    if is_surface_term(text):
        return False
    return True


def close_key(key: str, candidates: List[str], cutoff: float) -> Optional[str]:
    """Fuzzy match for OCR typos only; never merges "decor1" with "decor2"."""
    digits = re.sub(r"\D", "", key)
    pool = [c for c in candidates if re.sub(r"\D", "", c) == digits]
    match = difflib.get_close_matches(key, pool, n=1, cutoff=cutoff)
    return match[0] if match else None


def overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return max(0.0, min(a1, b1) - max(a0, b0))


def slug(value: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")[:limit] or "item"


# ============================================================
# TEXT LINES (native PDF text, with letter-spacing repair)
# ============================================================

def _line_text(spans: List[Dict[str, Any]]) -> str:
    chars = [dict(c, size=span.get("size") or 10) for span in spans for c in (span.get("chars") or [])]
    raw = "".join(c["c"] for c in chars)
    tokens = raw.strip().split()
    single = sum(1 for t in tokens if len(t) == 1)
    if len(tokens) < 4 or single / len(tokens) < 0.75:
        return raw
    # Letter-spaced ("C A L C U T  V E L A T O"): rebuild words from glyph gaps.
    out = []
    previous = None
    for char in chars:
        if previous is not None and char["bbox"][0] - previous["bbox"][2] > 0.2 * char["size"]:
            out.append(" ")
        if char["c"] != " ":
            out.append(char["c"])
        previous = char
    return "".join(out)


def native_lines(page: pymupdf.Page) -> List[Dict[str, Any]]:
    lines = []
    seen = set()
    for block in page.get_text("rawdict").get("blocks", []):
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            text = clean_text(_line_text(spans))
            if not text or PAGE_NUMBER_RE.match(text):
                continue
            bbox = tuple(line["bbox"])
            key = (text, round(bbox[0]), round(bbox[1]))
            if key in seen:  # some PDFs draw the same text several times
                continue
            seen.add(key)
            dx, dy = line.get("dir", (1, 0))
            lines.append({
                "text": text,
                "bbox": bbox,
                "size": max((s.get("size") or 0) for s in spans) if spans else 0,
                "vertical": abs(dx) < 0.5,
                "conf": None,
            })
    lines.sort(key=lambda l: (round(l["bbox"][1]), l["bbox"][0]))
    return lines


# ============================================================
# OCR (pages whose text is drawn as vector curves or raster)
# ============================================================

def ocr_available() -> bool:
    if not shutil.which("tesseract"):
        return False
    try:
        import pytesseract  # noqa: F401
        return True
    except ImportError:
        return False


def ocr_lines_from_pixmap(samples: bytes, width: int, height: int, masks: Optional[List[tuple]] = None) -> List[Dict[str, Any]]:
    import pytesseract
    from PIL import ImageDraw

    image = Image.frombytes("RGB", (width, height), samples)
    if masks:
        draw = ImageDraw.Draw(image)
        for box in masks:
            draw.rectangle(box, fill=(255, 255, 255))
    data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT, config="--psm 11")
    grouped: Dict[tuple, List[int]] = {}
    for index, word in enumerate(data["text"]):
        if word.strip() and float(data["conf"][index]) >= OCR_MIN_WORD_CONF:
            key = (data["block_num"][index], data["par_num"][index], data["line_num"][index])
            grouped.setdefault(key, []).append(index)

    lines = []
    for indexes in grouped.values():
        text = clean_text(" ".join(data["text"][i] for i in indexes))
        conf = sum(float(data["conf"][i]) for i in indexes) / len(indexes)
        if conf < OCR_MIN_LINE_CONF or not re.search(r"[A-Za-z0-9]{2}", text):
            continue
        x0 = min(data["left"][i] for i in indexes) / OCR_ZOOM
        y0 = min(data["top"][i] for i in indexes) / OCR_ZOOM
        x1 = max(data["left"][i] + data["width"][i] for i in indexes) / OCR_ZOOM
        y1 = max(data["top"][i] + data["height"][i] for i in indexes) / OCR_ZOOM
        lines.append({"text": text, "bbox": (x0, y0, x1, y1), "size": y1 - y0, "vertical": False, "conf": conf})
    return merge_stacked_lines(lines)


def ocr_label_band(page: pymupdf.Page, rect: pymupdf.Rect) -> Optional[Dict[str, Any]]:
    """OCR one short label printed just above a swatch."""
    import pytesseract
    clip = pymupdf.Rect(rect.x0 - 3, rect.y0 - 26, min(rect.x1, rect.x0 + 220), rect.y0 - 1) & page.rect
    if clip.is_empty:
        return None
    zoom = 5
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT, config="--psm 7")
    words = [(w, float(c)) for w, c in zip(data["text"], data["conf"]) if w.strip()]
    if not words or min(c for _, c in words) < 80:
        return None
    text = clean_text(" ".join(w for w, _ in words))
    if not re.fullmatch(r"[A-Za-z][A-Za-z &'-]{2,30}", text):
        return None
    conf = sum(c for _, c in words) / len(words)
    return {"text": text, "bbox": (clip.x0, clip.y0, clip.x1, clip.y1), "size": clip.height, "vertical": False, "conf": conf}


def merge_stacked_lines(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sparse OCR returns "Alchimia" / "Peach" and "1198x" / "2398mm" as
    separate lines; join vertically stacked fragments of the same text item."""
    lines = sorted(lines, key=lambda l: (l["bbox"][1], l["bbox"][0]))
    merged: List[Dict[str, Any]] = []
    for line in lines:
        target = None
        for existing in reversed(merged[-12:]):
            eb, lb = existing["bbox"], line["bbox"]
            height = max(existing["size"], 1)
            same_left = abs(eb[0] - lb[0]) <= 4
            similar_height = abs(existing["size"] - line["size"]) <= 0.35 * height
            gap = lb[1] - eb[3]
            dangling_size = existing["text"].rstrip().lower().endswith("x") and gap <= 1.2 * height
            if same_left and similar_height and (0 <= gap <= 0.9 * height or dangling_size):
                target = existing
                break
        if target is None:
            merged.append(dict(line, parts=[line["text"]]))
            continue
        tb, lb = target["bbox"], line["bbox"]
        target["text"] = clean_text(f"{target['text']} {line['text']}")
        target["parts"] = target.get("parts", [target["text"]]) + [line["text"]]
        target["bbox"] = (min(tb[0], lb[0]), min(tb[1], lb[1]), max(tb[2], lb[2]), max(tb[3], lb[3]))
        target["conf"] = min(target["conf"], line["conf"])
    return merged


# ============================================================
# PRODUCT IMAGE SELECTION & EXPORT
# ============================================================

def image_looks_like_product(image: Image.Image) -> Tuple[bool, str]:
    """Plain tiles can be perfectly flat and marble can be almost white, so
    only reject graphics made of dark strokes on a light ground: text blocks,
    QR codes, logos, certificates and line drawings."""
    thumb = image.convert("L").resize((128, 128))
    histogram = thumb.histogram()
    total = 128 * 128
    white = sum(histogram[225:]) / total
    dark = sum(histogram[:90]) / total
    mid = sum(histogram[90:225]) / total
    if white > 0.35 and dark > 0.004 and mid < 0.45:
        return False, "text, QR code, logo or line-art graphic"
    return True, ""


def image_candidates(page: pymupdf.Page, split_large_groups: bool = False) -> List[Dict[str, Any]]:
    page_rect = page.rect
    page_area = page_rect.width * page_rect.height
    placed = []
    for order, info in enumerate(page.get_image_info(xrefs=True)):
        bbox = pymupdf.Rect(info.get("bbox"))
        visible = bbox & page_rect
        if visible.is_empty or min(visible.width, visible.height) < 6:
            continue
        placed.append({**info, "rect": visible, "full_rect": bbox, "order": order})

    # Drop images hidden under another image at the same spot (e.g. drop shadows).
    kept = []
    for candidate in placed:
        covered = False
        for other in placed:
            if other is candidate or other["order"] < candidate["order"]:
                continue
            inter = candidate["rect"] & other["rect"]
            if not inter.is_empty and inter.get_area() >= 0.7 * min(candidate["rect"].get_area(), other["rect"].get_area()):
                covered = True
                break
        if not covered:
            kept.append(candidate)

    # Pieces that touch each other (mosaic strips, carpets, tiled previews)
    # are one product picture; they are rendered together.
    def grid_neighbours(a: pymupdf.Rect, b: pymupdf.Rect) -> bool:
        # Tiles of one laid-out panel, separated only by thin grout lines.
        same_column = abs(a.x0 - b.x0) <= 1.5 and abs(a.x1 - b.x1) <= 1.5 and -1 <= max(b.y0 - a.y1, a.y0 - b.y1) <= 4
        same_row = abs(a.y0 - b.y0) <= 1.5 and abs(a.y1 - b.y1) <= 1.5 and -1 <= max(b.x0 - a.x1, a.x0 - b.x1) <= 4
        small = max(a.width, a.height, b.width, b.height) <= 80
        return small and (same_column or same_row)

    groups: List[List[Dict[str, Any]]] = []
    for candidate in kept:
        near = [g for g in groups if any(
            (pymupdf.Rect(m["rect"]) + (-2, -2, 2, 2)).intersects(candidate["rect"])
            or grid_neighbours(pymupdf.Rect(m["rect"]), candidate["rect"]) for m in g)]
        merged = [candidate] + [m for g in near for m in g]
        groups = [g for g in groups if g not in near] + [merged]

    if split_large_groups:
        # Overlapping slabs ("standing tiles" shots) form a group too large to
        # be one product picture; their members are judged on their own.
        page_limit = page_area * 0.22
        split = []
        for group in groups:
            union = pymupdf.Rect(group[0]["rect"])
            for member in group[1:]:
                union |= member["rect"]
            split.extend([[m] for m in group] if len(group) > 1 and union.get_area() > page_limit else [group])
        groups = split

    candidates = []
    for group in groups:
        if len(group) == 1:
            candidate = group[0]
        else:
            rect = pymupdf.Rect(group[0]["rect"])
            for member in group[1:]:
                rect |= member["rect"]
            candidate = {"xref": 0, "rect": rect, "full_rect": rect, "order": max(m["order"] for m in group),
                         "width": max(m.get("width", 0) for m in group) * 2, "height": max(m.get("height", 0) for m in group) * 2,
                         "transform": (1, 0, 0, 1, 0, 0), "composite": True}
            if any(grid_neighbours(pymupdf.Rect(a["rect"]), pymupdf.Rect(b["rect"])) for a in group for b in group if a is not b):
                # Tile grids are rendered at the pixel density of their pieces.
                candidate["zoom"] = max(1.0, min(4.0, max(m.get("width", 0) / max(m["rect"].width, 1) for m in group)))
        rect = candidate["rect"]
        width, height = rect.width, rect.height
        if min(width, height) < 12 or width * height < 900:
            continue
        if width * height > page_area * 0.22:  # room scenes / backgrounds / covers
            continue
        if not 0.15 <= width / height <= 6.5:
            continue
        if not candidate.get("composite") and min(candidate.get("width", 0), candidate.get("height", 0)) < 30:
            continue
        candidates.append(candidate)
    return candidates


def load_candidate_image(doc: pymupdf.Document, page: pymupdf.Page, candidate: Dict[str, Any]) -> Optional[Image.Image]:
    transform = candidate.get("transform") or (1, 0, 0, 1, 0, 0)
    a, b, c, d = transform[:4]
    upright = abs(b) < 1e-3 and abs(c) < 1e-3
    try:
        if upright and candidate.get("xref"):
            pix = pymupdf.Pixmap(doc, candidate["xref"])
            if pix.colorspace and pix.colorspace.n >= 3:
                if pix.colorspace.n == 4:
                    pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                if pix.alpha:
                    pix = pymupdf.Pixmap(pix, 0)
                image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                if a < 0:
                    image = image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
                if d < 0:
                    image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
                full, visible = candidate["full_rect"], candidate["rect"]
                if full != visible and full.width > 0 and full.height > 0:
                    sx, sy = image.width / full.width, image.height / full.height
                    image = image.crop((
                        int((visible.x0 - full.x0) * sx), int((visible.y0 - full.y0) * sy),
                        int((visible.x1 - full.x0) * sx), int((visible.y1 - full.y0) * sy),
                    ))
                return image
    except Exception as error:  # fall back to rendering the placement
        logger.debug("raw image export failed for xref %s: %s", candidate.get("xref"), error)

    # Gray/stencil/rotated images: render just the placement area.
    rect = candidate["rect"]
    zoom = candidate.get("zoom") or max(1.0, min(4.0, (candidate.get("width") or rect.width) / max(rect.width, 1)))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=rect, alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


# ============================================================
# LABEL PARSING
# ============================================================

def parse_spec_text(text: str, learned_surfaces: set) -> Dict[str, Any]:
    """Split a caption like "CALCUT VELATO_POSH NEO_1200X2400MM" or
    "Statuario Poem, Glossy, 798x1598mm" into name / code / surfaces / sizes."""
    sizes = find_sizes(text)
    size = next((s for s, paren in sizes if not paren), None) or (sizes[0][0] if sizes else None)
    actual = next((s for s, paren in sizes if paren and s != size), None)
    remainder = strip_sizes(text)
    remainder = THICKNESS_RE.sub(" ", remainder)
    segments = [clean_text(s).strip(" _-:,.|/()") for s in re.split(r"\s*[_,/|]\s*|\s+[-–]\s+", remainder)]
    segments = [s for s in segments if s and re.search(r"[A-Za-z0-9]", s)]

    name = code = None
    surfaces: List[str] = []
    for segment in segments:
        labeled = LABELED_FIELD_RE.match(segment)
        if labeled:
            field, value = labeled.group(1).lower(), clean_text(labeled.group(2))
            if field in {"surface", "finish"}:
                surfaces.append(value)
            elif field in {"code", "sku", "item code"} and is_code(value):
                code = value.upper()
            continue
        if name is None and code is None and is_code(segment):
            code = segment.upper()
        elif is_surface_term(segment, learned_surfaces) and (name or code):
            surfaces.append(segment)
        elif name is None and is_valid_name(segment):
            name = segment
        elif (name or code) and len(segment.split()) <= 5 and not NON_PRODUCT_RE.search(segment):
            surfaces.append(segment)  # positional: "<name>, <surface>, <size>"
    if name:
        for term in sorted(KNOWN_SURFACES | learned_surfaces, key=len, reverse=True):
            if name.lower().endswith(" " + term) and len(name) > len(term) + 3:
                surfaces.insert(0, name[-len(term):])
                name = name[:-len(term)].strip()
                break
    return {
        "name": name,
        "code": code,
        "surfaces": [display_name(s) for s in surfaces],
        "size": size,
        "actual_size": actual,
    }


def surface_size_pairs(text: str, learned_surfaces: set) -> List[Tuple[str, str]]:
    """"Polished / 1198x2398mm, Posh+ / 1198x2398mm" -> one variant per pair."""
    pairs = []
    pending = None
    for segment in re.split(r"\s*[_,/|]\s*", text):
        segment = clean_text(segment)
        sizes = find_sizes(segment)
        if sizes and pending:
            pairs.append((display_name(pending), sizes[0][0]))
            pending = None
            rest = clean_text(strip_sizes(segment))
            if rest and is_surface_term(rest, learned_surfaces):
                pending = rest
        elif not sizes and is_surface_term(segment, learned_surfaces):
            pending = segment
    return pairs if len(pairs) >= 2 else []


def continuation_lines(lines: List[Dict[str, Any]], start: Dict[str, Any], limit: int = 2) -> List[Dict[str, Any]]:
    follow = []
    current = start
    for line in lines:
        if len(follow) >= limit or any(not paren for _, paren in find_sizes(current["text"])):
            break
        if line is start or line["vertical"] or line["bbox"][1] < current["bbox"][1] + 1:
            continue
        cb, lb = current["bbox"], line["bbox"]
        height = max(cb[3] - cb[1], 4)
        gap = lb[1] - cb[3]
        horizontal = overlap(cb[0], cb[2], lb[0], lb[2]) >= 0.4 * min(cb[2] - cb[0], lb[2] - lb[0])
        if not horizontal or gap > 1.2 * height or gap < -2:
            continue
        if ROLE_LINE_RE.match(line["text"]) or line["text"].strip(" :_-").lower() in ROLE_TERMS:
            break
        if line["conf"] is not None and WEAK_ROLE_LINE_RE.match(line["text"]):
            break
        if len(line["text"].split()) > 8:
            break
        follow.append(line)
        current = line
    return follow


def fuzzy_role(word: Optional[str]) -> Optional[str]:
    if not word:
        return None
    word = word.lower()
    if word in ROLE_TERMS:
        return ROLE_TERMS[word]
    best = difflib.get_close_matches(word, [r for r in ROLE_TERMS if " " not in r], n=1, cutoff=0.75)
    return ROLE_TERMS[best[0]] if best else None


# ============================================================
# PAGE ANALYSIS
# ============================================================

def page_kind(text: str) -> Optional[str]:
    lowered = text.lower()
    if sum(marker in lowered for marker in TECHNICAL_MARKERS) >= 2:
        return "technical"
    if len(CONTACT_RE.findall(text)) >= 4:
        return "contact"
    return None


def page_heading(lines: List[Dict[str, Any]]) -> Optional[str]:
    horizontal = [l for l in lines if not l["vertical"] and l["size"]]
    if not horizontal:
        return None
    sizes = sorted(l["size"] for l in horizontal)
    median = sizes[len(sizes) // 2]
    for line in sorted(horizontal, key=lambda l: -l["size"]):
        if line["size"] < max(median * 1.6, 12):
            break
        if is_valid_name(line["text"]):
            return line["text"]
    return None


def stacked_heading(lines: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A product title set large over two or three lines ("GLAM" / "COCOA").
    Returns the joined name and its box."""
    horizontal = [l for l in lines if not l["vertical"] and l["size"] and l["conf"] is None]
    if not horizontal:
        return None
    sizes = sorted(l["size"] for l in horizontal)
    median = sizes[len(sizes) // 2]
    big = max(l["size"] for l in horizontal)
    if big < max(median * 1.6, 18):
        return None
    top = sorted((l for l in horizontal if abs(l["size"] - big) < 0.5), key=lambda l: l["bbox"][1])
    stack = [top[0]]
    for line in top[1:]:
        prev = stack[-1]["bbox"]
        lb = line["bbox"]
        height = max(prev[3] - prev[1], 4)
        centred = abs((lb[0] + lb[2]) / 2 - (prev[0] + prev[2]) / 2) < 0.5 * max(lb[2] - lb[0], prev[2] - prev[0])
        if 0 <= lb[1] - prev[3] + 2 <= 0.5 * height and centred and len(stack) < 3:
            stack.append(line)
        else:
            break
    if len(stack) != len(top):  # several big titles on the page: not one product title
        return None
    name = clean_text(" ".join(l["text"] for l in stack))
    if not is_valid_name(name) or len(name.split()) > 4:
        return None
    box = pymupdf.Rect(stack[0]["bbox"])
    for line in stack[1:]:
        box |= pymupdf.Rect(line["bbox"])
    return {"name": display_name(name), "rect": box}


def text_rows(lines: List[Dict[str, Any]]) -> List[str]:
    """Join text pieces that sit on the same baseline ("CORTEN" + "SERIES")."""
    rows: List[List[Dict[str, Any]]] = []
    for line in sorted((l for l in lines if not l["vertical"]), key=lambda l: (l["bbox"][1], l["bbox"][0])):
        for row in rows:
            ref = row[-1]["bbox"]
            lb = line["bbox"]
            height = max(ref[3] - ref[1], 4)
            if abs(ref[1] - lb[1]) <= 0.3 * height and 0 <= lb[0] - ref[2] <= 3 * height:
                row.append(line)
                break
        else:
            rows.append([line])
    return [clean_text(" ".join(l["text"] for l in row)) for row in rows]


def page_series(lines: List[Dict[str, Any]]) -> Optional[str]:
    for row in text_rows(lines):
        match = re.fullmatch(r"([A-Za-z][A-Za-z ]{1,28}?)\s+series", row.strip(), re.IGNORECASE)
        if match and is_valid_name(match.group(1)):
            return display_name(match.group(1))
    return None


def assign_labels_to_images(lines: List[Dict[str, Any]], images: List[Dict[str, Any]]) -> Dict[int, Dict[str, List[Dict[str, Any]]]]:
    """Each label line belongs to at most one image: the nearest one directly
    above or below it (labels sit in the gutter of swatch grids)."""
    blocks: Dict[int, Dict[str, List[Dict[str, Any]]]] = {i: {"above": [], "below": []} for i in range(len(images))}
    for line in lines:
        if line["vertical"]:
            continue
        lb = line["bbox"]
        line_width = max(lb[2] - lb[0], 1)
        best = None
        for index, image in enumerate(images):
            rect = image["rect"]
            if overlap(lb[0], lb[2], rect.x0, rect.x1) < 0.5 * min(line_width, rect.width):
                continue
            if lb[0] < rect.x0 - 15:  # labels are left-aligned or centred on their image
                continue
            # OCR boxes of a label sometimes reach into the picture below it.
            ocr_overreach = line["conf"] is not None and lb[1] < rect.y0 - 4 and lb[3] <= rect.y0 + 0.6 * (lb[3] - lb[1])
            if lb[3] <= rect.y0 + 2 or ocr_overreach:
                gap, side = max(0.0, rect.y0 - lb[3]), "above"
            elif lb[1] >= rect.y1 - 2:
                gap, side = lb[1] - rect.y1, "below"
            else:
                continue
            if gap > 40:
                continue
            if best is None or gap < best[0]:
                best = (gap, index, side)
        if best:
            blocks[best[1]][best[2]].append(line)

    # Keep only the contiguous stack of lines nearest to each image.
    for index, block in blocks.items():
        rect = images[index]["rect"]
        above = sorted(block["above"], key=lambda l: -l["bbox"][3])
        stack, edge = [], rect.y0
        for line in above:
            height = max(line["bbox"][3] - line["bbox"][1], 4)
            if edge - line["bbox"][3] > (25 if not stack else 1.0 * height):
                break
            stack.append(line)
            edge = line["bbox"][1]
        block["above"] = list(reversed(stack))
        below = sorted(block["below"], key=lambda l: l["bbox"][1])
        stack, edge = [], rect.y1
        for line in below:
            height = max(line["bbox"][3] - line["bbox"][1], 4)
            if line["bbox"][1] - edge > (40 if not stack else 1.0 * height):
                break
            stack.append(line)
            edge = line["bbox"][3]
        block["below"] = stack[:4]
    return blocks


def page_surface(lines: List[Dict[str, Any]], learned: set) -> Optional[str]:
    """A spec header "Surface" with exactly one value printed under it."""
    for line in lines:
        if line["vertical"] or line["text"].strip(" :").lower() not in {"surface", "surfaces", "finish"}:
            continue
        below = [l for l in lines if not l["vertical"] and abs(l["bbox"][0] - line["bbox"][0]) <= 4
                 and 0 <= l["bbox"][1] - line["bbox"][3] <= 2.5 * max(line["bbox"][3] - line["bbox"][1], 4)]
        below.sort(key=lambda l: l["bbox"][1])
        values = []
        for l in below:
            if values and l["bbox"][1] - values[-1]["bbox"][3] > 0.8 * max(l["bbox"][3] - l["bbox"][1], 4):
                break
            values.append(l)
        surfaces = [l["text"] for l in values if is_surface_term(l["text"], learned)]
        if len(values) >= 1 and len(surfaces) == 1 and is_surface_term(values[0]["text"], learned):
            return display_name(surfaces[0])
    return None


PANEL_SIZES_RE = re.compile(r"\bsizes?\s*:\s*(.+?)(?=\bsurfaces?\s*:|$)", re.IGNORECASE)
PANEL_SURFACE_RE = re.compile(r"\bsurfaces?\s*:\s*(.+?)(?=\bsizes?\s*:|$)", re.IGNORECASE)


def panel_spec(lines: List[Dict[str, Any]], rect: pymupdf.Rect) -> Dict[str, Any]:
    """"SIZES: ..." / "SURFACES: ..." printed at the top of the column a swatch
    sits in (indoor and outdoor ranges side by side on one spread)."""
    result: Dict[str, Any] = {"sizes": [], "surface": None}
    for field, regex in (("sizes", PANEL_SIZES_RE), ("surface", PANEL_SURFACE_RE)):
        best = None
        for line in lines:
            if line["vertical"]:
                continue
            lb = line["bbox"]
            if lb[3] > rect.y0 + 1 or lb[0] > rect.x0 + 8:
                continue
            match = regex.search(line["text"])
            if not match:
                continue
            score = (round(lb[0] / 20), lb[3])
            if best is None or score > best[0]:
                best = (score, match.group(1))
        if not best:
            continue
        value = best[1]
        if field == "sizes":
            result["sizes"] = [s for s, paren in find_sizes(value) if not paren]
        else:
            value = clean_text(re.sub(r"[^A-Za-z0-9+ ]+", " ", value))
            if value and len(value.split()) <= 5:
                result["surface"] = display_name(value)
    return result


def page_thicknesses(text: str) -> set:
    return {f"{float(m.group(1)):g}mm" for m in THICKNESS_RE.finditer(text) if 3 <= float(m.group(1)) <= 30}


# ============================================================
# MAIN ENTRY
# ============================================================

def _cache_path(filename: str) -> str:
    safe_doc = re.sub(r"[^a-zA-Z0-9_-]", "_", os.path.splitext(os.path.basename(filename))[0])
    return os.path.join(SERVICE_DIR, "extracted_images", safe_doc, "products", "_result.json")


def extract_catalog(pdf_bytes: bytes, filename: str) -> Dict[str, Any]:
    """Results are cached next to the images, keyed by file content and
    extractor version, so re-uploading the same catalog is instant."""
    digest = hashlib.sha256(pdf_bytes).hexdigest()
    cache_file = _cache_path(filename)
    try:
        with open(cache_file, encoding="utf-8") as handle:
            cached = json.load(handle)
        if (cached.get("sha256") == digest and cached.get("version") == EXTRACTOR_VERSION
                and all(os.path.isfile(os.path.join(SERVICE_DIR, p["image"])) for p in cached["result"]["products"] if p.get("image"))):
            logger.info("%s: served from cache", filename)
            return cached["result"]
    except (OSError, ValueError, KeyError, TypeError):
        pass

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        result = _extract(doc, filename)
    finally:
        doc.close()
    try:
        with open(cache_file, "w", encoding="utf-8") as handle:
            json.dump({"sha256": digest, "version": EXTRACTOR_VERSION, "result": result}, handle)
    except OSError as error:
        logger.warning("could not write extraction cache: %s", error)
    return result


def _extract(doc: pymupdf.Document, filename: str) -> Dict[str, Any]:
    source_pdf = os.path.basename(filename)
    safe_doc = re.sub(r"[^a-zA-Z0-9_-]", "_", os.path.splitext(source_pdf)[0])
    relative_dir = f"extracted_images/{safe_doc}/products"
    output_dir = os.path.join(SERVICE_DIR, relative_dir)
    shutil.rmtree(output_dir, ignore_errors=True)
    os.makedirs(output_dir, exist_ok=True)

    page_warnings: List[Dict[str, Any]] = []
    failed_pages: List[int] = []

    # ---------- 1. text for every page (OCR where text is not extractable) ----------
    pages_lines: List[List[Dict[str, Any]]] = []
    ocr_jobs = {}
    can_ocr = ocr_available()
    for index, page in enumerate(doc):
        lines = native_lines(page)
        letters = sum(c.isalpha() for l in lines for c in l["text"])
        pages_lines.append(lines)
        needs_ocr = letters < 20 and (letters == 0 or len(page.get_drawings()) > 20)
        if needs_ocr:
            if can_ocr:
                pix = page.get_pixmap(matrix=pymupdf.Matrix(OCR_ZOOM, OCR_ZOOM), alpha=False)
                # Large photos are blanked before OCR: Tesseract otherwise spends
                # most of its time hunting for "text" in room scenes, while
                # captions and swatch labels sit outside them.
                page_area = page.rect.width * page.rect.height
                masks = []
                for info in page.get_image_info():
                    rect = pymupdf.Rect(info["bbox"]) & page.rect
                    if rect.get_area() > 0.22 * page_area:
                        masks.append(tuple(int(v * OCR_ZOOM) for v in (rect.x0 + 2, rect.y0 + 2, rect.x1 - 2, rect.y1 - 2)))
                ocr_jobs[index] = (pix.samples, pix.width, pix.height, masks)
            else:
                page_warnings.append({"page": index + 1, "warning": "Text on this page is an image; install Tesseract OCR to read it."})
    if ocr_jobs:
        with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
            futures = {index: pool.submit(ocr_lines_from_pixmap, *job) for index, job in ocr_jobs.items()}
            for index, future in futures.items():
                try:
                    native = pages_lines[index]
                    ocr = [l for l in future.result() if not any(
                        overlap(l["bbox"][0], l["bbox"][2], n["bbox"][0], n["bbox"][2]) > 0
                        and overlap(l["bbox"][1], l["bbox"][3], n["bbox"][1], n["bbox"][3]) > 0 for n in native)]
                    pages_lines[index] = native + ocr
                except Exception as error:
                    logger.warning("OCR failed on page %s: %s", index + 1, error)
                    page_warnings.append({"page": index + 1, "warning": f"OCR failed: {error}"})

    # Bare page numbers ("115") in the top/bottom margin are not product codes.
    for index, page in enumerate(doc):
        height = page.rect.height
        pages_lines[index] = [
            l for l in pages_lines[index]
            if not (re.fullmatch(r"\d{1,3}", l["text"].strip())
                    and (l["bbox"][1] > 0.92 * height or l["bbox"][3] < 0.08 * height))
        ]

    doc_text = "\n".join(l["text"] for lines in pages_lines for l in lines)

    # ---------- 2. collection (cover title) & category ----------
    collection = None
    if pages_lines:
        cover = [l for l in pages_lines[0] if not l["vertical"] and l["size"]]
        file_key = design_key(os.path.splitext(source_pdf)[0])
        in_file_name = lambda l: len(design_key(l["text"])) >= 4 and design_key(re.sub(r"\s+(?:TM|®|™)$", "", l["text"])) in file_key
        for line in sorted(cover, key=lambda l: (not in_file_name(l), -l["size"])):
            text = re.sub(r"\s+(?:TM|®|™)$", "", line["text"]).strip()
            if len(design_key(text)) < 4 or (line["conf"] is not None and line["conf"] < 85):
                continue
            if is_valid_name(text) or re.fullmatch(r"[A-Za-z][A-Za-z ]{2,30}\s+\d(?:\.\d)?", text):
                collection = display_name(re.sub(r"([A-Za-z])(\d)", r"\1 \2", text))
                break
    if not collection:
        counts: Dict[str, int] = {}
        for lines in pages_lines:
            for row in set(text_rows(lines)) | {part for l in lines for part in l.get("parts", [])[:1]}:
                match = re.fullmatch(r"([A-Za-z][A-Za-z0-9 .&]{2,30}?)\s+collection", row.strip(), re.IGNORECASE)
                if match and is_valid_name(match.group(1)):
                    counts[display_name(match.group(1))] = counts.get(display_name(match.group(1)), 0) + 1
        if counts:
            collection = max(counts, key=counts.get)
    lowered = doc_text.lower()
    category = None
    if len(re.findall(r"\b(?:wc|water closet|wash basin|urinal|cistern|sanitaryware)\b", lowered)) >= 3:
        category = "Sanitaryware"
    elif len(re.findall(r"\b(?:faucet|mixer|bib tap|pillar tap|angle valve|spout|shower)\b", lowered)) >= 5:
        category = "Faucets & Fittings"
    elif re.search(r"\b(?:tiles?|vitrified|porcelain|ceramic|slab)\b", lowered) or SIZE_RE.search(doc_text):
        category = "Tiles"
    doc_thickness = page_thicknesses(doc_text)

    # ---------- 3. room-scene / application captions ----------
    scene_labels: List[Dict[str, Any]] = []
    weak_labels: List[Dict[str, Any]] = []
    page_meta: Dict[int, Dict[str, Any]] = {}
    for index, lines in enumerate(pages_lines):
        page_num = index + 1
        text = "\n".join(l["text"] for l in lines)
        kind = page_kind(text)
        page_meta[page_num] = {
            "kind": kind,
            "series": page_series(lines),
            "heading": page_heading(lines),
            "title": stacked_heading(lines),
            "sizes": [s for s, paren in find_sizes(text) if not paren],
            "actual_sizes": [s for s, paren in find_sizes(text) if paren],
            "thickness": page_thicknesses(text),
        }
        if kind:
            continue
        for line in lines:
            if line["vertical"]:
                continue
            match = ROLE_LINE_RE.match(line["text"])
            weak = None
            if not match and line["conf"] is None:
                stacked = STACKED_ROLE_RE.match(line["text"])
                if stacked:
                    follow = continuation_lines(lines, line, limit=1)
                    if follow and not STACKED_ROLE_RE.match(follow[0]["text"]):
                        scene_labels.append({
                            "page": page_num,
                            "role": ROLE_TERMS.get(re.sub(r"\s+", " ", stacked.group("role").lower())),
                            "spec_text": follow[0]["text"],
                            "conf": None,
                        })
                    continue
            if not match and line["conf"] is not None:
                weak = WEAK_ROLE_LINE_RE.match(line["text"])
            if not match and not weak:
                continue
            found = match or weak
            follow = continuation_lines(lines, line)
            spec_text = " / ".join([found.group("rest")] + [f["text"] for f in follow])
            entry = {
                "page": page_num,
                "role": ROLE_TERMS.get(re.sub(r"\s+", " ", found.group("role").lower())) if match else fuzzy_role(found.group("role")),
                "spec_text": spec_text,
                "conf": min([l["conf"] for l in [line, *follow] if l["conf"] is not None], default=None),
            }
            (scene_labels if match else weak_labels).append(entry)

    # Surface vocabulary used by this catalog (from positional captions).
    learned_surfaces: set = set()
    for entry in scene_labels:
        parsed = parse_spec_text(entry["spec_text"], learned_surfaces)
        for surface in parsed["surfaces"]:
            learned_surfaces.add(surface.lower())

    # ---------- 4. swatch images with their own labels ----------
    swatches: List[Dict[str, Any]] = []
    image_files: Dict[str, str] = {}
    for index, page in enumerate(doc):
        page_num = index + 1
        meta = page_meta[page_num]
        if meta["kind"]:
            continue
        try:
            candidates = image_candidates(page)
            if not candidates:
                continue
            blocks = assign_labels_to_images(pages_lines[index], candidates)
            # Range sheets print the design name once over the first colour
            # ("PORFIDO" / "CREAM") and only the colour over the others
            # ("BEIGE", "BRICK"): the design name belongs to every swatch.
            def single_word(line: Dict[str, Any]) -> bool:
                return bool(re.fullmatch(r"[A-Za-z&]{3,20}", line["text"].strip())) and is_valid_name(line["text"]) \
                    and not is_surface_term(line["text"], learned_surfaces)

            headings = []
            colour_labels = 0
            for image_index in range(len(candidates)):
                above = blocks[image_index]["above"]
                if above and single_word(above[-1]):
                    colour_labels += 1
                if len(above) >= 2 and single_word(above[0]) and single_word(above[-1]):
                    headings.append((image_index, above[0]["text"]))
                for line in above:
                    parts = line.get("parts") or []
                    if len(parts) == 2 and all(re.fullmatch(r"[A-Za-z&]{3,20}", part) for part in parts) \
                            and is_valid_name(parts[0]) and not is_surface_term(parts[0], learned_surfaces):
                        headings.append((image_index, parts[0]))
            prefix = None
            if len({design_key(h) for _, h in headings}) == 1 and colour_labels >= 3:
                prefix = display_name(headings[0][1])
                for image_index, heading in headings:
                    above = blocks[image_index]["above"]
                    if len(above) >= 2 and above[0]["text"] == heading:
                        blocks[image_index]["above"] = above[1:]
                    else:
                        blocks[image_index]["above"] = [
                            dict(l, text=clean_text(" ".join(l["parts"][1:])), parts=l["parts"][1:]) if (l.get("parts") or [None])[0] == heading else l
                            for l in above
                        ]
                # Colour names OCR missed on the full page are read again from
                # the strip right above their own picture.
                if index in ocr_jobs:
                    for image_index, candidate in enumerate(candidates):
                        if not blocks[image_index]["above"]:
                            line = ocr_label_band(page, candidate["rect"])
                            if line:
                                blocks[image_index]["above"] = [line]

            labelled = []
            for image_index, candidate in enumerate(candidates):
                block = blocks[image_index]
                label_lines = block["above"] + block["below"]
                if not label_lines:
                    continue
                variants = interpret_swatch_label(label_lines, learned_surfaces)
                if variants:
                    labelled.append((candidate, label_lines, variants))

            for candidate, label_lines, variants in labelled:
                spec = panel_spec(pages_lines[index], candidate["rect"]) if prefix else {"sizes": [], "surface": None}
                for variant in variants:
                    if prefix and variant.get("name") and not design_key(variant["name"]).startswith(design_key(prefix)):
                        variant["name"] = f"{prefix} {display_name(variant['name'])}"
                    if prefix and variant.get("name"):
                        variant["complete_label"] = True
                    if spec["sizes"] and not variant.get("size"):
                        variant["size"] = ", ".join(spec["sizes"])
                    if spec["surface"] and not variant.get("surface"):
                        variant["surface"] = spec["surface"]

            for candidate, label_lines, variants in labelled:
                image = load_candidate_image(doc, page, candidate)
                if image is None:
                    continue
                ok, reason = image_looks_like_product(image)
                if not ok:
                    logger.debug("page %s image %s rejected: %s", page_num, candidate.get("xref"), reason)
                    continue
                digest = hashlib.sha1(image.tobytes()).hexdigest()[:12]
                if digest not in image_files:
                    first = variants[0]
                    file_name = f"p{page_num:02d}_{slug(first.get('name') or first.get('code') or 'product')}_{digest}.jpg"
                    image.convert("RGB").save(os.path.join(output_dir, file_name), "JPEG", quality=92)
                    image_files[digest] = f"{relative_dir}/{file_name}"
                area = candidate["rect"].get_area()
                for variant in variants:
                    swatches.append({
                        **variant,
                        "page": page_num,
                        "image": image_files[digest],
                        "image_area": area,
                        "row": (candidate["rect"].y0, candidate["rect"].y1),
                        "series": meta["series"],
                        "heading": meta["heading"],
                        "page_sizes": meta["sizes"],
                        "page_actual_sizes": meta["actual_sizes"],
                        "page_thickness": meta["thickness"],
                        "page_surface": page_surface(pages_lines[index], learned_surfaces),
                    })
        except Exception as error:
            logger.warning("%s page %s failed: %s", source_pdf, page_num, error)
            failed_pages.append(page_num)
            page_warnings.append({"page": page_num, "warning": f"Page processing failed: {error}"})

    # ---------- 5. build product records ----------
    records: Dict[tuple, Dict[str, Any]] = {}
    name_display: Dict[str, str] = {}
    name_counts: Dict[str, int] = {}

    def note_name(name: Optional[str]) -> Optional[str]:
        if not name:
            return None
        key = design_key(name)
        name_counts[key] = name_counts.get(key, 0) + 1
        name_display.setdefault(key, display_name(name))
        return key

    def add_record(key: Optional[str], code: Optional[str], surface: Optional[str], size: Optional[str], **extra) -> Dict[str, Any]:
        record_key = (key or "", (code or "").upper(), (surface or "").lower(), (size or "").lower())
        record = records.get(record_key)
        if record is None:
            record = {
                "key": key, "code": code, "surface": surface, "size": size,
                "actual_size": None, "applications": [], "pages": set(), "series": None,
                "image": None, "image_area": 0, "conf": [], "origin": set(),
            }
            records[record_key] = record
        record["pages"].add(extra["page"])
        if extra.get("role") and extra["role"] not in record["applications"]:
            record["applications"].append(extra["role"])
        if extra.get("actual_size") and not record["actual_size"]:
            record["actual_size"] = extra["actual_size"]
        if extra.get("series") and not record["series"]:
            record["series"] = extra["series"]
        if extra.get("conf") is not None:
            record["conf"].append(extra["conf"])
        record["origin"].add(extra.get("origin", "label"))
        return record

    for entry in scene_labels:
        parsed = parse_spec_text(entry["spec_text"], learned_surfaces)
        if not parsed["name"] and not parsed["code"]:
            continue
        key = note_name(parsed["name"])
        variants = surface_size_pairs(entry["spec_text"], learned_surfaces) or [(", ".join(parsed["surfaces"]) or None, parsed["size"])]
        for surface, size in variants:
            add_record(
                key, parsed["code"], surface, size,
                page=entry["page"], role=entry["role"], actual_size=parsed["actual_size"],
                series=page_meta[entry["page"]]["series"], conf=entry["conf"], origin="scene",
            )

    known_keys = set(name_counts)
    for swatch in swatches:
        if swatch.get("name"):
            known_keys.add(design_key(swatch["name"]))

    # OCR captions with a garbled role are only trusted when they name a design
    # that is confirmed elsewhere in this catalog.
    for entry in weak_labels:
        parsed = parse_spec_text(entry["spec_text"], learned_surfaces)
        key = design_key(parsed["name"])
        if not key:
            continue
        canonical = key if key in known_keys else close_key(key, list(known_keys), 0.85)
        if not canonical:
            continue
        note_name(name_display.get(canonical, parsed["name"]))
        add_record(
            canonical, parsed["code"], ", ".join(parsed["surfaces"]) or None, parsed["size"],
            page=entry["page"], role=entry["role"], actual_size=parsed["actual_size"],
            series=page_meta[entry["page"]]["series"], conf=entry["conf"], origin="scene",
        )

    # Product pages without a labelled swatch: a large title ("GLAM" / "COCOA"),
    # the sizes, and the slab picture.  Used only when the title names a design
    # captioned elsewhere in the catalog or repeated as a title on other pages.
    title_pages: Dict[str, int] = {}
    for meta in page_meta.values():
        if meta["title"]:
            key = design_key(meta["title"]["name"])
            title_pages[key] = title_pages.get(key, 0) + 1
    swatch_pages = {s["page"] for s in swatches}
    collection_key_early = design_key(collection)
    for index, page in enumerate(doc):
        page_num = index + 1
        meta = page_meta[page_num]
        title = meta["title"]
        if meta["kind"] or not title or not meta["sizes"] or page_num in swatch_pages:
            continue
        key = design_key(title["name"])
        if key == collection_key_early or not (key in known_keys or title_pages.get(key, 0) >= 2):
            continue
        # A heading over a table/list of other designs is a group title, not a product.
        page_key = design_key(" ".join(l["text"] for l in pages_lines[index]))
        if any(len(k) >= 5 and k != key and k in page_key for k in known_keys):
            continue
        try:
            best = None
            for candidate in image_candidates(page, split_large_groups=True):
                if candidate["rect"].intersects(title["rect"]):
                    continue
                if best is None or candidate["rect"].get_area() > best[0]["rect"].get_area():
                    image = load_candidate_image(doc, page, candidate)
                    if image is None or not image_looks_like_product(image)[0]:
                        continue
                    best = (candidate, image)
            if not best:
                continue
            candidate, image = best
            digest = hashlib.sha1(image.tobytes()).hexdigest()[:12]
            if digest not in image_files:
                file_name = f"p{page_num:02d}_{slug(title['name'])}_{digest}.jpg"
                image.convert("RGB").save(os.path.join(output_dir, file_name), "JPEG", quality=92)
                image_files[digest] = f"{relative_dir}/{file_name}"
            swatches.append({
                "name": title["name"], "code": None, "surface": None,
                "size": ", ".join(meta["sizes"]), "actual_size": None, "conf": None,
                "page": page_num, "image": image_files[digest], "image_area": candidate["rect"].get_area(),
                "row": (candidate["rect"].y0, candidate["rect"].y1), "series": meta["series"],
                "heading": title["name"], "page_sizes": meta["sizes"], "page_actual_sizes": meta["actual_sizes"],
                "page_thickness": meta["thickness"], "page_surface": None, "hero": True,
            })
            known_keys.add(key)
        except Exception as error:
            logger.warning("%s page %s product page failed: %s", source_pdf, page_num, error)

    # A caption typo ("Glam Cocaa" once, next to "Glam Cocoa" everywhere else)
    # is folded into the design confirmed by a product page.
    hero_keys = {design_key(s["name"]) for s in swatches if s.get("hero")}
    if hero_keys:
        for record_key, record in list(records.items()):
            key = record["key"]
            if not key or key in hero_keys or name_counts.get(key, 0) != 1:
                continue
            twin = [h for h in hero_keys if len(h) == len(key) >= 6
                    and sum(a != b for a, b in zip(h, key)) == 1
                    and all(a.isalpha() and b.isalpha() for a, b in zip(h, key) if a != b)]
            if len(twin) != 1:
                continue
            del records[record_key]
            new_key = (twin[0],) + record_key[1:]
            target = records.get(new_key)
            if target is None:
                record["key"] = twin[0]
                records[new_key] = record
            else:
                target["pages"] |= record["pages"]
                for role in record["applications"]:
                    if role not in target["applications"]:
                        target["applications"].append(role)
            name_counts.pop(key, None)
            name_counts[twin[0]] = name_counts.get(twin[0], 0) + 1
            name_display.setdefault(twin[0], next(s["name"] for s in swatches if s.get("hero") and design_key(s["name"]) == twin[0]))

    # A series prefix ("CORTEN SERIES" + "AQUA" -> "Corten Aqua") is applied to a
    # series only when it reproduces design names captioned elsewhere.
    scene_keys = set(name_counts)
    prefixed_series = {
        swatch["series"] for swatch in swatches
        if swatch.get("series") and swatch.get("name")
        and design_key(swatch["name"]) not in scene_keys
        and design_key(f"{swatch['series']} {swatch['name']}") in scene_keys
    }

    # A row of images labelled only with different surfaces ("Polished",
    # "Posh+", "Raw Texture") shows the surface variants of the page's design.
    def in_surface_row(swatch: Dict[str, Any]) -> bool:
        y0, y1 = swatch["row"]
        row = {
            (s.get("surface") or "").lower() for s in swatches
            if s["page"] == swatch["page"] and not s.get("code") and s.get("surface")
            and overlap(y0, y1, *s["row"]) > 0.5 * (y1 - y0)
        }
        return len(row) >= 2

    # Resolve each swatch to a design name.
    collection_key = design_key(collection)
    for swatch in swatches:
        swatch["key"] = None
        swatch["drop"] = False
        name = swatch.get("name")
        if name and design_key(name) == collection_key:
            name = None  # the collection title printed above a grid is not a design
        heading = swatch.get("heading")
        if name and heading and design_key(name) != design_key(heading):
            heading_words = set(design_key(w) for w in heading.split())
            name_words = set(design_key(w) for w in name.split())
            if name_words <= heading_words:
                name = heading  # "Peach" under the heading "Alchimia Peach"
            elif name.lower() in PIECE_TERMS and design_key(heading) in known_keys:
                name = f"{display_name(heading)} {display_name(name)}"
        if not name and not swatch.get("code"):
            # Only a surface label ("Polished") -> design is the page heading,
            # trusted only if that design is named elsewhere in the catalog.
            if (heading and design_key(heading) in known_keys and design_key(heading) != collection_key
                    and in_surface_row(swatch)):
                name = heading
            else:
                swatch["drop"] = True
                continue
        key = design_key(name) if name else None
        if (key and key not in scene_keys and swatch.get("series") in prefixed_series
                and not key.startswith(design_key(swatch["series"]))):
            name = f"{display_name(swatch['series'])} {display_name(name)}"
            key = design_key(name)
        if key and key not in name_counts and swatch.get("conf") is not None:
            key = close_key(key, list(name_counts), 0.85) or key
            if key not in name_counts and len((name or "").split()) < 2:
                swatch["drop"] = True  # single OCR word ("Bord") is not trusted
                continue
        swatch["key"] = key
        swatch["name"] = name

    # Truncated labels ("Calacatta" for "Calacatta Glacier", "Grey" in a table
    # cell) are dropped when a fuller design name exists.  "Cobalt" next to
    # "Cobalt Decor 1" is a real base design and is kept.
    all_names = {design_key(n): n for n in [*(name_display.get(k, k) for k in scene_keys), *(s["name"] for s in swatches if s.get("name"))]}
    for swatch in swatches:
        if swatch["drop"] or not swatch.get("name") or swatch["key"] in scene_keys or swatch.get("complete_label"):
            continue
        words = set(swatch["name"].lower().split())
        for other in all_names.values():
            other_words = set(other.lower().split())
            extra = other_words - words
            if words < other_words and not all(w in PIECE_TERMS or w.isdigit() for w in extra):
                swatch["drop"] = True
                break
    swatches = [s for s in swatches if not s["drop"]]
    for swatch in swatches:
        if swatch["key"]:
            name_counts[swatch["key"]] = name_counts.get(swatch["key"], 0) + 1
            name_display.setdefault(swatch["key"], display_name(swatch["name"]))

    # Attach swatch images to captioned products; swatches whose design/surface
    # was never captioned become products of their own.
    def design_of(item: Dict[str, Any]) -> str:
        return item.get("key") or (item.get("code") or "").upper()

    def compatible(a: Optional[str], b: Optional[str]) -> bool:
        return not a or not b or a.lower() in b.lower() or b.lower() in a.lower()

    def attach(record: Dict[str, Any], swatch: Dict[str, Any]) -> None:
        exact = bool(swatch.get("surface") and record["surface"] and swatch["surface"].lower() in record["surface"].lower())
        score = (exact, swatch["image_area"])
        if score > record.get("image_score", (False, 0)):
            record["image"] = swatch["image"]
            record["image_score"] = score
            record["image_area"] = swatch["image_area"]
        if not record["series"]:
            record["series"] = swatch.get("series")
        if swatch.get("actual_size") and not record["actual_size"]:
            record["actual_size"] = swatch["actual_size"]
        if swatch.get("hero"):
            if swatch.get("size") and not record["size"]:
                record["size"] = swatch["size"]
            if len(swatch["page_thickness"]) == 1 and not record.get("thickness"):
                record["thickness"] = next(iter(swatch["page_thickness"]))

    captioned = list(records.values())
    ordered = sorted(swatches, key=lambda s: (bool(s.get("surface")), bool(s.get("size")), s["image_area"]), reverse=True)
    for swatch in ordered:
        design = design_of(swatch)
        if not design:
            continue
        targets = [r for r in captioned if design_of(r) == design and compatible(r["surface"], swatch.get("surface"))]
        if not targets and not swatch.get("surface"):
            targets = [r for r in records.values() if design_of(r) == design]
        if targets:
            for record in targets:
                attach(record, swatch)
                if record not in captioned:
                    record["pages"].add(swatch["page"])
            continue
        size = swatch.get("size")
        if not size and swatch["page_sizes"]:
            size = ", ".join(swatch["page_sizes"])
        record = add_record(
            swatch.get("key"), swatch.get("code"), swatch.get("surface") or swatch.get("page_surface"), size,
            page=swatch["page"], series=swatch.get("series"), conf=swatch.get("conf"), origin="swatch",
        )
        attach(record, swatch)
        if not record["actual_size"] and len(swatch["page_actual_sizes"]) == 1 and size and "," not in size:
            record["actual_size"] = swatch["page_actual_sizes"][0]
        if len(swatch["page_thickness"]) == 1:
            record["thickness"] = next(iter(swatch["page_thickness"]))

    # A caption whose size could not be read duplicates a sized record of the
    # same design and surface; fold it into that record.
    for record_key, record in list(records.items()):
        if record["size"]:
            continue
        sized = [r for r in records.values() if r is not record and r["size"]
                 and r["key"] == record["key"] and (r["code"] or "") == (record["code"] or "")
                 and (r["surface"] or "").lower() == (record["surface"] or "").lower()]
        if sized:
            sized[0]["pages"] |= record["pages"]
            for role in record["applications"]:
                if role not in sized[0]["applications"]:
                    sized[0]["applications"].append(role)
            del records[record_key]

    # Products shown only inside a room scene get that whole room photo (the
    # photo printed with their caption), since the PDF has no tile picture.
    scene_photo_cache: Dict[int, Optional[str]] = {}

    def scene_photo(page_num: int) -> Optional[str]:
        if page_num in scene_photo_cache:
            return scene_photo_cache[page_num]
        result = None
        try:
            page = doc[page_num - 1]
            page_area = page.rect.width * page.rect.height
            best = None
            for info in page.get_image_info(xrefs=True):
                full = pymupdf.Rect(info["bbox"])
                rect = full & page.rect
                if rect.is_empty or rect.get_area() < 0.2 * page_area:
                    continue
                if best is None or rect.get_area() > best["rect"].get_area():
                    best = {**info, "rect": rect, "full_rect": full}
            if best:
                image = load_candidate_image(doc, page, best)
                if image is not None:
                    digest = hashlib.sha1(image.tobytes()).hexdigest()[:12]
                    if digest not in image_files:
                        file_name = f"p{page_num:02d}_room-scene_{digest}.jpg"
                        image.convert("RGB").save(os.path.join(output_dir, file_name), "JPEG", quality=90)
                        image_files[digest] = f"{relative_dir}/{file_name}"
                    result = image_files[digest]
        except Exception as error:
            logger.warning("%s page %s room photo failed: %s", source_pdf, page_num, error)
        scene_photo_cache[page_num] = result
        return result

    for record in records.values():
        if record["image"]:
            continue
        for page_num in sorted(record["pages"]):
            photo = scene_photo(page_num)
            if photo:
                record["image"] = photo
                record["room_scene"] = True
                break

    # ---------- 6. output ----------
    products = []
    for record in records.values():
        name = name_display.get(record["key"]) if record["key"] else None
        if not name and not record["code"]:
            continue
        pages = sorted(record["pages"])
        confs = [c for c in record["conf"] if c is not None]
        confidence = round(min(confs) / 100, 2) if confs else 0.95
        thickness = record.get("thickness") or (next(iter(doc_thickness)) if len(doc_thickness) == 1 else None)
        image = record["image"]
        image_reason = None
        if not image:
            image_reason = (
                "This PDF shows this design only inside room-scene photos; no standalone product image "
                "with this product's label was found, so no image was assigned."
            )
        products.append({
            "product_name": name,
            "productName": name,
            "sku": record["code"],
            "productCode": record["code"],
            "collection": collection,
            "series": record["series"],
            "category": category,
            "application": ", ".join(record["applications"]) or None,
            "size": record["size"],
            "actual_size": record["actual_size"],
            "finish": record["surface"],
            "surface": record["surface"],
            "texture": None,
            "colour": None,
            "color": None,
            "design": None,
            "thickness": thickness,
            "water_absorption": None,
            "price": None,
            "product_image": image,
            "image": image,
            "additional_images": [],
            "imageReason": image_reason,
            "source_pdf": source_pdf,
            "sourceFile": source_pdf,
            "source_page": pages[0],
            "sourcePage": pages[0],
            "pages": pages,
            "source_files": [{"pdf": source_pdf, "page": page} for page in pages],
            "confidence": confidence,
            "extraction_method": "ocr" if confs else "text",
            "image_extraction_method": ("room_scene" if record.get("room_scene") else "embedded") if image else None,
            "image_type": ("room_scene" if record.get("room_scene") else "tile") if image else None,
            "low_confidence": confidence < 0.8,
        })

    products.sort(key=lambda p: (p["source_page"], p["product_name"] or "", p["sku"] or "", p["surface"] or "", p["size"] or ""))
    used_images = {p["image"] for p in products if p["image"]}
    for relative_path in image_files.values():
        if relative_path not in used_images:
            try:
                os.remove(os.path.join(SERVICE_DIR, relative_path))
            except OSError:
                pass
    pages_with_products = {p for product in products for p in product["pages"]}
    for page_num, meta in page_meta.items():
        if meta["kind"] == "technical":
            page_warnings.append({"page": page_num, "warning": "Technical specification table; no products were taken from it."})
    logger.info("%s: %s products, %s swatch images, %s pages with products", source_pdf, len(products), len(image_files), len(pages_with_products))
    return {
        "products": products,
        "page_warnings": sorted(page_warnings, key=lambda w: w["page"]),
        "failed_pages": failed_pages,
        "pages": len(doc),
    }


def interpret_swatch_label(lines: List[Dict[str, Any]], learned_surfaces: set) -> List[Dict[str, Any]]:
    """Turn the label stack next to one image into product variants."""
    names: List[str] = []
    codes: List[Tuple[str, Optional[str]]] = []
    surfaces: List[str] = []
    sizes: List[Tuple[str, bool]] = []
    confs = [l["conf"] for l in lines if l["conf"] is not None]

    for line in lines:
        text = line["text"]
        if line["conf"] is not None and line["conf"] < 80:
            continue
        labeled = LABELED_FIELD_RE.match(text)
        if labeled:
            field, value = labeled.group(1).lower(), clean_text(labeled.group(2))
            if field in {"surface", "finish"}:
                surfaces.append(display_name(value))
            elif field in {"size", "sizes"}:
                sizes.extend(find_sizes(value))
            elif field in {"code", "sku", "item code"} and is_code(value):
                codes.append((value.upper(), None))
            continue
        pair = CODE_SURFACE_RE.match(text)
        if pair and is_code(pair.group(1)) and is_surface_term(pair.group(2), learned_surfaces):
            codes.append((pair.group(1).upper(), display_name(pair.group(2))))
            continue
        if find_sizes(text):
            sizes.extend(find_sizes(text))
            continue
        if is_surface_term(text, learned_surfaces):
            surfaces.append(display_name(text))
            continue
        if is_code(text):
            codes.append((text.upper(), None))
            continue
        if is_valid_name(text):
            names.append(text)

    conf = min(confs) if confs else None
    size = next((s for s, paren in sizes if not paren), None)
    actual = next((s for s, paren in sizes if paren), None)
    base = {"size": size, "actual_size": actual, "conf": conf}
    if len(names) > 1:
        return []  # ambiguous label stack, do not guess
    name = names[0] if names else None
    if codes:
        return [{**base, "name": name, "code": code, "surface": surface or (surfaces[0] if len(surfaces) == 1 else None)} for code, surface in codes]
    if name:
        return [{**base, "name": name, "code": None, "surface": surfaces[0] if len(surfaces) == 1 else None}]
    if len(surfaces) == 1:
        return [{**base, "name": None, "code": None, "surface": surfaces[0]}]
    return []
