from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from PIL import Image
import pymupdf
import os
import io
import sys
import re
import hashlib
import logging
import shutil
import time
import uuid
from typing import Any, Dict, List, Optional

# Ensure UTF-8 output on Windows consoles
try:
    if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if sys.stderr and hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass


# ============================================================
# APP
# ============================================================

app = FastAPI(
    title="Ceramic AI Service",
    version="5.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# ROOT & HEALTH
# ============================================================

@app.get("/")
def root():
    return {
        "success": True,
        "message": "Ceramic AI Python service is running",
        "version": "5.0.0"
    }


@app.get("/health")
def health():
    return {
        "success": True,
        "service": "ai-service",
        "status": "healthy",
        "version": "5.0.0"
    }


# ============================================================
# TEXT & FORMATTING UTILITIES
# ============================================================

def normalize_text(text: Any) -> str:
    if text is None:
        return ""
    text = str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = text.replace("ﬁ", "fi").replace("ﬂ", "fl")
    text = re.sub(r"[\u200b-\u200d\uFEFF\x08]", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def unique_list(values: Any) -> List[Any]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    seen = set()
    result = []
    for item in values:
        if item is not None and str(item).strip():
            clean_item = str(item).strip()
            if clean_item.lower() not in seen:
                seen.add(clean_item.lower())
                result.append(clean_item)
    return result


def clean_doc_name(filename: str) -> str:
    base = os.path.splitext(filename or "document")[0]
    return re.sub(r"[^a-zA-Z0-9_-]", "_", base)


# CONSTANTS & REGEXES
# ============================================================

CODE_REGEX = re.compile(r"\b[A-Z0-9][A-Z0-9._/-]{2,}\b", re.IGNORECASE)
LABELED_CODE_REGEX = re.compile(
    r"\b(?:sku|item\s*(?:code|no\.?|number)|product\s*(?:code|no\.?|number)|model\s*(?:no\.?|number)|code)\s*[:#-]?\s*([A-Z0-9][A-Z0-9._/-]{1,})\b",
    re.IGNORECASE,
)
CERTIFICATION_REGEX = re.compile(r"^(?:ISO|EN|ANSI|ASTM|BIS|IS|DIN|CE)[\s-]*\d", re.IGNORECASE)
SIZE_REGEX = re.compile(
    r"(?<![A-Z0-9])\d{1,4}(?:\.\d{1,3})?\s*[x×X*«]\s*\d{1,4}(?:\.\d{1,3})?(?:\s*[x×X*«]\s*\d{1,4}(?:\.\d{1,3})?)?\s*(?:mm|cm)?",
    re.IGNORECASE
)
PRODUCT_ROW_REGEX = re.compile(r"^(?:wall|floor)(?:\s*[-–]\s*\d+)?\s*(.*)$", re.IGNORECASE)
PRODUCT_ROLE_PREFIX_REGEX = re.compile(
    r"^\s*(?:(?:wall|floor|column|steps?|table|counter|tile)(?:\s*[-–]?\s*\d+)?|(?:billing|service)\s+desk|service\s+counter|accent\s+wall|shower\s+panel|kitchen\s+island|back\s*splash|countertop|tabletop)[.:]?\s+",
    re.IGNORECASE,
)
TECHNICAL_TABLE_MARKERS = (
    "method of testing",
    "standard as per",
    "mean value of",
    "deviation in length",
    "modulus of rupture",
)

FINISH_MAP = {
    "chrome": "Chrome",
    "gun metal": "Gun Metal",
    "gunmetal": "Gun Metal",
    "rose gold": "Rose Gold",
    "rosegold": "Rose Gold",
    "matt black": "Matt Black",
    "matte black": "Matt Black",
    "french gold": "French Gold",
    "polished": "Polished",
    "matt": "Matt",
    "matte": "Matt",
    "glossy": "Glossy",
    "high gloss": "High Gloss",
    "satin": "Satin",
    "carving": "Carving",
    "rocker": "Rocker",
    "protect": "Protect",
    "sugar": "Sugar",
    "leather": "Leather",
    "lappato": "Lappato",
    "anti-skid": "Anti-Skid",
    "antiskid": "Anti-Skid",
    "rustic": "Rustic",
    "structured": "Structured",
    "scs matt": "SCS Matt",
}

SURFACE_TERMS = {
    "protect": "Protect",
    "polished": "Polished",
    "matt": "Matt",
    "matte": "Matt",
    "glossy": "Glossy",
    "high gloss": "High Gloss",
    "scs matt": "SCS Matt",
    "sugar": "Sugar",
    "carving": "Carving",
    "lappato": "Lappato",
    "leather": "Leather",
    "satin": "Satin",
    "rocker": "Rocker",
    "structured": "Structured",
    "anti-skid": "Anti-Skid",
    "rustic": "Rustic",
}

TEXTURE_TERMS = {
    "grid": "Grid",
    "dune": "Dune",
    "brick": "Brick",
    "soil": "Soil",
    "marble": "Marble",
    "stone": "Stone",
    "concrete": "Concrete",
    "wood": "Wood",
    "floral": "Floral",
    "geometric": "Geometric",
    "terrazzo": "Terrazzo",
}

APPLICATION_PATTERNS = (
    (r"\bfloor\s*(?:&|and)\s*wall\b", "Floor & Wall"),
    (r"\bwall\s*(?:&|and)\s*floor\b", "Floor & Wall"),
    (r"\btiles?\s+intended\s+for\s+use\s+on\s+floors?\b", "Floor"),
    (r"\btiles?\s+intended\s+for\s+use\s+on\s+walls?\b", "Wall"),
    (r"\bfloor\s+tiles?\b", "Floor"),
    (r"\bwall\s+tiles?\b", "Wall"),
    (r"\boutdoor\b", "Outdoor"),
    (r"\bparking\b", "Parking"),
    (r"\bslabs?\b", "Slab"),
    (r"\b(?:step|riser)s?\b", "Step/Riser"),
)

THICKNESS_REGEX = re.compile(r"\bthickness\s*[:\-]?\s*(\d+(?:\.\d+)?\s*mm)\b", re.IGNORECASE)
WATER_ABSORPTION_REGEX = re.compile(
    r"\bwater\s*absorption\s*[:\-]?\s*([^\n,;]{1,40})",
    re.IGNORECASE,
)
PRICE_REGEX = re.compile(
    r"(?:(?:mrp|price)\s*[:\-]?\s*)?(?:₹|rs\.?|inr)\s*[:\-]?\s*[\d,]+(?:\.\d{2})?|(?:mrp|price)\s*[:\-]\s*[\d,]+(?:\.\d{2})?",
    re.IGNORECASE,
)
ACTUAL_SIZE_REGEX = re.compile(
    r"\bactual\s*size\s*[:\-]?\s*(\d{1,4}(?:\.\d{1,3})?\s*[x×X*]\s*\d{1,4}(?:\.\d{1,3})?(?:\s*[x×X*]\s*\d{1,4}(?:\.\d{1,3})?)?\s*(?:mm|cm)?)",
    re.IGNORECASE,
)
LAYOUT_SKU_REGEX = re.compile(
    r"^(?:CRV\s*)?\d{3,6}(?:\s*DECOR)?$",
    re.IGNORECASE,
)
LABELED_SPEC_REGEX = re.compile(
    r"\b(surface|texture|finish|colou?r|design|thickness|application|usage)\b\s*[-:]?\s*([A-Za-z0-9][A-Za-z0-9 ./-]{0,40})",
    re.IGNORECASE,
)

OCR_PAGE_TIMEOUT_SECONDS = 5


# ============================================================
# IMAGE EXTRACTION & STORAGE
# ============================================================

def get_images_output_dir(safe_doc_name: str) -> str:
    service_dir = os.path.dirname(os.path.abspath(__file__))
    dir_path = os.path.join(service_dir, "extracted_images", safe_doc_name, "product_crops")
    os.makedirs(dir_path, exist_ok=True)
    return dir_path


def save_unique_image(image_bytes: bytes, output_dir: str, safe_doc_name: str, prefix: str, extension: str) -> str:
    extension = extension.lstrip(".")
    suffix = 0
    while True:
        image_name = f"{prefix}.{extension}" if suffix == 0 else f"{prefix}_{suffix}.{extension}"
        image_path = os.path.join(output_dir, image_name)
        try:
            descriptor = os.open(image_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            suffix += 1
            continue
        try:
            with os.fdopen(descriptor, "wb") as image_file:
                image_file.write(image_bytes)
        except Exception:
            try:
                os.remove(image_path)
            except OSError:
                pass
            raise
        return f"extracted_images/{safe_doc_name}/product_crops/{image_name}"


def save_image_from_xref(doc: pymupdf.Document, xref: int, output_dir: str, safe_doc_name: str, prefix: str) -> Optional[str]:
    try:
        base_img = doc.extract_image(xref)
        if not base_img:
            return None
        image_bytes = base_img.get("image")
        image_ext = base_img.get("ext", "png")
        if not image_bytes or len(image_bytes) < 300:
            return None

        # Verify image dimensions
        img = Image.open(io.BytesIO(image_bytes))   
        width, height = img.size
        if width < 25 or height < 25:
            return None

        return save_unique_image(image_bytes, output_dir, safe_doc_name, prefix, image_ext)
    except Exception as e:
        return None


def crop_image_from_bbox(page: pymupdf.Page, bbox: List[float], output_dir: str, safe_doc_name: str, prefix: str, padding: float = 5.0) -> Optional[str]:
    try:
        crop_rect = pymupdf.Rect(bbox[0] - padding, bbox[1] - padding, bbox[2] + padding, bbox[3] + padding)
        if crop_rect.width < 25 or crop_rect.height < 25:
            return None

        pix = page.get_pixmap(
            matrix=pymupdf.Matrix(2.5, 2.5),
            clip=crop_rect,
            alpha=False
        )

        return save_unique_image(pix.tobytes("png"), output_dir, safe_doc_name, prefix, "png")
    except Exception as e:
        return None


def crop_image_from_xref(doc: pymupdf.Document, image: Dict[str, Any], bbox: tuple, output_dir: str, safe_doc_name: str, prefix: str) -> Optional[str]:
    try:
        transform = image.get("transform")
        if transform and (abs(transform[1]) > 0.001 or abs(transform[2]) > 0.001):
            return None
        source = doc.extract_image(image["xref"])
        source_image = Image.open(io.BytesIO(source["image"]))
        source_width, source_height = source_image.size
        image_bbox = image["bbox"]
        scale_x = source_width / (image_bbox[2] - image_bbox[0])
        scale_y = source_height / (image_bbox[3] - image_bbox[1])
        crop = (
            max(0, int((bbox[0] - image_bbox[0]) * scale_x)),
            max(0, int((bbox[1] - image_bbox[1]) * scale_y)),
            min(source_width, int((bbox[2] - image_bbox[0]) * scale_x)),
            min(source_height, int((bbox[3] - image_bbox[1]) * scale_y)),
        )
        if crop[2] - crop[0] < 25 or crop[3] - crop[1] < 25:
            return None
        isolated = source_image.crop(crop).convert("RGB")
        return save_unique_image(isolated.tobytes("png"), output_dir, safe_doc_name, prefix, "png")
    except Exception:
        return None


def crop_visual_above_labels(
    page: pymupdf.Page,
    candidate: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    output_dir: str,
    safe_doc_name: str,
    prefix: str,
) -> Optional[str]:
    page_rect = page.rect
    label_top = min(item["bbox"][1] for item in candidates)
    visual_bottom = min(candidate["bbox"][1] - 8, label_top - 8)
    if visual_bottom <= page_rect.y0 + 40:
        return None

    siblings = sorted(candidates, key=lambda item: item["bbox"][0])
    if len(siblings) == 1:
        visual_left = page_rect.x0 + page_rect.width * 0.04
        visual_right = page_rect.x1 - page_rect.width * 0.04
    else:
        index = siblings.index(candidate) if candidate in siblings else 0
        prev_x = siblings[index - 1]["bbox"][0] if index > 0 else page_rect.x0
        next_x = siblings[index + 1]["bbox"][0] if index < len(siblings) - 1 else page_rect.x1
        center = (candidate["bbox"][0] + candidate["bbox"][2]) / 2
        visual_left = max(page_rect.x0 + 8, (prev_x + center) / 2 if index > 0 else page_rect.x0 + page_rect.width * 0.04)
        visual_right = min(page_rect.x1 - 8, (next_x + center) / 2 if index < len(siblings) - 1 else page_rect.x1 - page_rect.width * 0.04)

    crop = [visual_left, page_rect.y0 + page_rect.height * 0.08, visual_right, visual_bottom]
    crop_width = crop[2] - crop[0]
    crop_height = crop[3] - crop[1]
    page_area = page_rect.width * page_rect.height
    if crop_width < 40 or crop_height < 40:
        return None
    if crop_width * crop_height >= page_area * 0.92:
        return None
    return crop_image_from_bbox(page, crop, output_dir, safe_doc_name, prefix, padding=0)


def image_distance_to_candidate(image_bbox: List[float], candidate_bbox: tuple) -> Optional[float]:
    horizontal_overlap = min(image_bbox[2], candidate_bbox[2]) - max(image_bbox[0], candidate_bbox[0])
    if horizontal_overlap <= 0:
        return None
    vertical_gap = max(
        0,
        image_bbox[1] - candidate_bbox[3],
        candidate_bbox[1] - image_bbox[3],
    )
    if vertical_gap > 80:
        return None
    return vertical_gap


def eligible_image_placements(page: pymupdf.Page, candidates: List[Dict[str, Any]], layout_lines: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    images = []
    page_area = page.rect.width * page.rect.height
    candidate_positions = {
        (round(candidate["bbox"][0] / 4), round(candidate["bbox"][1] / 4))
        for candidate in candidates
    }
    for image in page.get_image_info(xrefs=True):
        bbox = image.get("bbox")
        if not bbox:
            continue
        width = bbox[2] - bbox[0]
        height = bbox[3] - bbox[1]
        if width < 25 or height < 25:
            continue

        image_area = width * height
        aspect_ratio = width / height
        overlaps_product_text = any(
            min(bbox[2], candidate["bbox"][2]) > max(bbox[0], candidate["bbox"][0])
            and min(bbox[3], candidate["bbox"][3]) > max(bbox[1], candidate["bbox"][1])
            for candidate in candidates
        )
        if aspect_ratio >= 2.8 and overlaps_product_text and image_area < page_area * 0.02:
            continue

        broad = width >= page.rect.width * 0.9 or height >= page.rect.height * 0.9
        if broad:
            related_candidates = [
                candidate for candidate in candidates
                if image_distance_to_candidate(bbox, candidate["bbox"]) is not None
            ]
            if not related_candidates:
                continue

            fills_page = (
                image_area >= page_area * 0.85
                and bbox[0] <= page.rect.x0 + page.rect.width * 0.03
                and bbox[1] <= page.rect.y0 + page.rect.height * 0.03
                and bbox[2] >= page.rect.x1 - page.rect.width * 0.03
                and bbox[3] >= page.rect.y1 - page.rect.height * 0.03
            )
            if fills_page or (overlaps_product_text and image_area >= page_area * 0.5 and len(candidate_positions) < 2):
                continue
        images.append(image)
    return images


def aligned_image_cells(
    candidates: List[Dict[str, Any]],
    selected_images: List[Optional[int]],
    page_images: List[Dict[str, Any]],
    layout_lines: Optional[List[Dict[str, Any]]] = None,
) -> Dict[int, tuple]:
    cells = {}
    shared_indexes = {index for index in selected_images if index is not None}
    layout_anchors = []
    for line in layout_lines or []:
        if not re.match(r"^\s*(?:wall|floor|counter|table)\b", line["text"], re.IGNORECASE):
            continue
        anchor = {"bbox": tuple(line["bbox"]), "text": line["text"]}
        if not any(
            abs(anchor["bbox"][0] - existing["bbox"][0]) < 3
            and abs(anchor["bbox"][1] - existing["bbox"][1]) < 3
            for existing in layout_anchors
        ):
            layout_anchors.append(anchor)

    for image_index in shared_indexes:
        sibling_indexes = [index for index, selected in enumerate(selected_images) if selected == image_index]
        siblings = sorted(sibling_indexes, key=lambda index: candidates[index]["bbox"][0])
        image_bbox = page_images[image_index]["bbox"]
        relevant_anchors = []
        for anchor in layout_anchors:
            anchor_bbox = anchor["bbox"]
            if not (image_bbox[0] - 25 <= anchor_bbox[0] <= image_bbox[2] + 25):
                continue
            if not any(abs(anchor_bbox[1] - candidates[index]["bbox"][1]) <= 60 for index in siblings):
                continue
            associated = [
                index for index in range(len(candidates))
                if abs(candidates[index]["bbox"][0] - anchor_bbox[0]) <= 12
                and abs(candidates[index]["bbox"][1] - anchor_bbox[1]) <= 20
            ]
            if associated and not any(selected_images[index] == image_index for index in associated):
                continue
            relevant_anchors.append(anchor)

        if not relevant_anchors:
            relevant_anchors = [
                {"bbox": tuple(candidates[index]["bbox"]), "text": candidates[index].get("name") or ""}
                for index in siblings
            ]

        rows = []
        for anchor in sorted(relevant_anchors, key=lambda item: item["bbox"][1]):
            row = next((row for row in rows if abs(row[0]["bbox"][1] - anchor["bbox"][1]) <= 12), None)
            if row is None:
                rows.append([anchor])
            else:
                if not any(abs(anchor["bbox"][0] - item["bbox"][0]) < 3 for item in row):
                    row.append(anchor)

        for row in rows:
            row.sort(key=lambda item: item["bbox"][0])
            positions = [item["bbox"][0] for item in row]
            gaps = [right - left for left, right in zip(positions, positions[1:]) if right - left >= 25]
            typical_pitch = sorted(gaps)[len(gaps) // 2] if gaps else None
            for position, anchor in enumerate(row):
                anchor_x = anchor["bbox"][0]
                next_x = positions[position + 1] if position < len(positions) - 1 else None
                if next_x is not None:
                    left = image_bbox[0] if position == 0 and anchor_x - image_bbox[0] <= 45 else anchor_x
                    right = next_x
                else:
                    matching_candidate = min(
                        siblings,
                        key=lambda index: abs(candidates[index]["bbox"][0] - anchor_x)
                        + abs(candidates[index]["bbox"][1] - anchor["bbox"][1]),
                    )
                    candidate_bbox = candidates[matching_candidate]["bbox"]
                    estimated_width = min(180, max(80, candidate_bbox[2] - candidate_bbox[0] + 8))
                    pitch = typical_pitch or estimated_width
                    left = image_bbox[0] if position == 0 and anchor_x - image_bbox[0] <= 45 else anchor_x
                    right = min(image_bbox[2], anchor_x + max(estimated_width, pitch))
                left = max(left, image_bbox[0])
                right = min(right, image_bbox[2])
                if right - left < 25:
                    continue

                matching_indexes = [
                    index for index in siblings
                    if abs(candidates[index]["bbox"][0] - anchor_x) <= 12
                    and abs(candidates[index]["bbox"][1] - anchor["bbox"][1]) <= 20
                ]
                if not matching_indexes:
                    continue

                for candidate_index in matching_indexes:
                    size = normalize_size(candidates[candidate_index].get("size") or "")
                    dimensions = re.match(r"(\d{2,4})x(\d{2,4})", size or "")
                    aspect = int(dimensions.group(1)) / int(dimensions.group(2)) if dimensions else 1.0
                    crop_width = right - left
                    crop_height = crop_width / aspect if aspect > 0 else crop_width
                    candidate_bbox = candidates[candidate_index]["bbox"]
                    crop_bottom = min(image_bbox[3], candidate_bbox[1] - 8)
                    if crop_bottom - crop_height < image_bbox[1]:
                        crop_bottom = image_bbox[3]
                    crop_top = max(image_bbox[1], crop_bottom - crop_height)
                    actual_height = crop_bottom - crop_top
                    actual_width = min(crop_width, actual_height * aspect)
                    center_x = (left + right) / 2
                    crop_left = max(left, center_x - actual_width / 2)
                    crop_right = min(right, crop_left + actual_width)
                    if crop_right - crop_left >= 25 and actual_height >= 25:
                        cells[candidate_index] = (crop_left, crop_top, crop_right, crop_bottom)
    return cells


# ============================================================
# SPATIAL CATALOG PARSER
# ============================================================

logger = logging.getLogger("ceramic_ai.extraction")
if os.getenv("CERAMIC_AI_DEBUG", "").lower() in {"1", "true", "yes"}:
    logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(name)s %(message)s")


def collapse_spaced_tokens(text: str) -> str:
    if not text:
        return ""
    def collapse(match: re.Match) -> str:
        return re.sub(r"\s+", "", match.group(0))
    return re.sub(r"(?:\b[A-Za-z0-9]\s){2,}[A-Za-z0-9]\b", collapse, text)


def display_term(value: str) -> str:
    cleaned = normalize_text(collapse_spaced_tokens(value)).strip(" -:|")
    mapped = FINISH_MAP.get(cleaned.lower()) or SURFACE_TERMS.get(cleaned.lower()) or TEXTURE_TERMS.get(cleaned.lower())
    if mapped:
        return mapped
    if cleaned.isupper() and 2 <= len(cleaned) <= 40:
        return cleaned.title()
    return cleaned


def extract_original_size(value: str) -> Optional[str]:
    match = SIZE_REGEX.search(collapse_spaced_tokens(value.replace("\n", " ")))
    if not match:
        return None
    raw = re.sub(r"\s+", "", match.group(0))
    raw = raw.replace("×", "x").replace("X", "x").replace("*", "x").replace("«", "x")
    if re.search(r"\d$", raw):
        return raw
    return raw


def normalize_size(value: str) -> Optional[str]:
    size = extract_original_size(value)
    if not size:
        return None
    return size.lower()


def extract_all_sizes(value: str) -> List[str]:
    sizes = []
    for match in SIZE_REGEX.finditer(collapse_spaced_tokens(value.replace("\n", " "))):
        size = extract_original_size(match.group(0))
        if size and size.lower() not in {item.lower() for item in sizes}:
            sizes.append(size)
    return sizes


def layout_sku(value: str) -> Optional[str]:
    text = normalize_text(collapse_spaced_tokens(value)).strip("_ -:|.")
    if LAYOUT_SKU_REGEX.fullmatch(text):
        return re.sub(r"\s+", " ", text).upper()
    if is_product_code(text):
        return text.upper()
    return None


def detect_application_from_text(text: str, allow_generic: bool = False) -> Optional[str]:
    collapsed = collapse_spaced_tokens(text)
    role_match = PRODUCT_ROLE_PREFIX_REGEX.match(collapsed) or PRODUCT_ROW_REGEX.match(collapsed)
    if role_match:
        role = re.split(r"[\s-]+", collapsed.strip(), maxsplit=1)[0].lower()
        if role.startswith("wall"):
            return "Wall"
        if role.startswith("floor"):
            return "Floor"
        if role.startswith("step") or role.startswith("riser"):
            return "Step/Riser"
    if not allow_generic:
        return None
    for pattern, label in APPLICATION_PATTERNS:
        if re.search(pattern, collapsed, re.IGNORECASE):
            return label
    return None


def extract_spec_fields(text: str) -> Dict[str, Optional[str]]:
    collapsed = collapse_spaced_tokens(text)
    fields: Dict[str, Optional[str]] = {
        "surface": None,
        "finish": None,
        "texture": None,
        "colour": None,
        "design": None,
        "thickness": None,
        "water_absorption": None,
        "price": None,
        "actual_size": None,
    }
    thickness = THICKNESS_REGEX.search(collapsed)
    if thickness:
        fields["thickness"] = normalize_text(thickness.group(1))
    water = WATER_ABSORPTION_REGEX.search(collapsed)
    if water:
        value = normalize_text(water.group(1)).strip(" .;:")
        if value and "standard" not in value.lower():
            fields["water_absorption"] = value
    price = PRICE_REGEX.search(collapsed)
    if price:
        fields["price"] = normalize_text(price.group(0))
    actual = ACTUAL_SIZE_REGEX.search(collapsed)
    if actual:
        fields["actual_size"] = extract_original_size(actual.group(1))
    for match in LABELED_SPEC_REGEX.finditer(collapsed):
        label = match.group(1).lower()
        value = display_term(match.group(2))
        if not value or value.lower() in {"size", "mm", "cm", "tiles"}:
            continue
        if label == "surface":
            fields["surface"] = value
            if value.lower() in FINISH_MAP:
                fields["finish"] = FINISH_MAP[value.lower()]
        elif label == "texture":
            fields["texture"] = value
        elif label == "finish":
            fields["finish"] = FINISH_MAP.get(value.lower(), value)
        elif label in {"color", "colour"}:
            fields["colour"] = value
        elif label == "design":
            fields["design"] = value
        elif label == "thickness" and not fields["thickness"]:
            fields["thickness"] = value
    return fields


def empty_record(bbox: tuple, **overrides: Any) -> Dict[str, Any]:
    record = {
        "name": None,
        "code": None,
        "size": None,
        "actual_size": None,
        "surface": None,
        "finish": None,
        "texture": None,
        "colour": None,
        "design": None,
        "thickness": None,
        "water_absorption": None,
        "price": None,
        "application": None,
        "bbox": bbox,
        "confidence": None,
    }
    record.update(overrides)
    return record


def is_product_code(value: str) -> bool:
    code = value.strip().upper().strip(":,.;")
    if not CODE_REGEX.fullmatch(code) or CERTIFICATION_REGEX.match(code):
        return False
    if re.fullmatch(r"\d{2,4}X", code):
        return False
    if re.fullmatch(r"\d+(?:\.\d+)?(?:MM|CM|M|IN|KG|G|W|V)", code):
        return False
    if re.fullmatch(r"(?:RANDOM|COLOR|COLOUR)[-/]?\d+", code):
        return False
    if normalize_size(code) or re.fullmatch(r"\d{1,4}", code):
        return False
    return any(char.isalpha() for char in code) and any(char.isdigit() for char in code)


def text_lines_from_page(page: pymupdf.Page) -> List[Dict[str, Any]]:
    lines = []
    for block_index, block in enumerate(page.get_text("dict").get("blocks", [])):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            text = normalize_text("".join(span.get("text", "") for span in spans))
            if not text:
                continue
            bbox = line.get("bbox", block.get("bbox", (0, 0, 0, 0)))
            lines.append({"text": text, "bbox": tuple(bbox), "block": block_index})
    return sorted(lines, key=lambda line: (round(line["bbox"][1], 1), line["bbox"][0]))


def ocr_page_lines(page: pymupdf.Page) -> List[Dict[str, Any]]:
    if not shutil.which("tesseract"):
        logger.warning("OCR skipped: Tesseract executable is unavailable")
        return []
    try:
        import importlib
        import numpy as np
        import pytesseract

        cv2 = importlib.import_module("cv2")
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        pixels = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, pixmap.n)
        gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
        binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
        horizontal = cv2.morphologyEx(
            binary,
            cv2.MORPH_OPEN,
            cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1)),
        )
        text_bands = cv2.morphologyEx(
            horizontal,
            cv2.MORPH_CLOSE,
            cv2.getStructuringElement(cv2.MORPH_RECT, (15, 2)),
        )
        component_count, _, stats, _ = cv2.connectedComponentsWithStats(text_bands, 8)
        bands = []
        for x, y, width, height, area in stats[1:component_count]:
            if width >= 25 and 3 <= height <= 40 and width / height >= 2 and area >= 45:
                bands.append((int(y), int(x), int(width), int(height), int(area)))
        text_groups = []
        for band in sorted(bands, key=lambda item: item[0]):
            y, x, width, height, area = band
            matching_groups = []
            for group in text_groups:
                group_x, group_y, group_width, group_height = group["bbox"]
                horizontal_overlap = max(0, min(x + width, group_x + group_width) - max(x, group_x))
                overlap_ratio = horizontal_overlap / max(1, min(width, group_width))
                vertical_gap = max(0, y - (group_y + group_height), group_y - (y + height))
                if overlap_ratio >= 0.35 and vertical_gap <= 28:
                    matching_groups.append((vertical_gap, group))
            if matching_groups:
                group = min(matching_groups, key=lambda item: item[0])[1]
                group_x, group_y, group_width, group_height = group["bbox"]
                left = min(group_x, x)
                top = min(group_y, y)
                group["bbox"] = (
                    left,
                    top,
                    max(group_x + group_width, x + width) - left,
                    max(group_y + group_height, y + height) - top,
                )
                group["area"] += area
                group["bandCount"] += 1
            else:
                text_groups.append({"bbox": (x, y, width, height), "area": area, "bandCount": 1})

        lines = []
        deadline = time.monotonic() + OCR_PAGE_TIMEOUT_SECONDS
        text_groups = sorted(
            (group for group in text_groups if group["bandCount"] >= 2 and group["bbox"][2] >= 60),
            key=lambda group: (-group["area"], group["bbox"][1], group["bbox"][0]),
        )
        for group_index, group in enumerate(text_groups):
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                logger.warning("OCR page budget exhausted after %s text regions", group_index)
                break
            x, y, width, height = group["bbox"]
            crop_x0 = max(0, x - 12)
            crop_y0 = max(0, y - 12)
            crop_x1 = min(pixmap.width, x + width + 12)
            crop_y1 = min(pixmap.height, y + height + 12)
            crop = Image.fromarray(pixels[crop_y0:crop_y1, crop_x0:crop_x1]).convert("RGB")
            crop = crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.LANCZOS)
            try:
                data = pytesseract.image_to_data(
                    crop,
                    output_type=pytesseract.Output.DICT,
                    config="--psm 6",
                    timeout=min(4.5, remaining),
                )
            except RuntimeError as error:
                logger.warning("OCR text region %s skipped: %s", group_index, error)
                continue

            grouped: Dict[tuple, List[int]] = {}
            for word_index, text in enumerate(data["text"]):
                if text.strip():
                    key = (data["block_num"][word_index], data["par_num"][word_index], data["line_num"][word_index])
                    grouped.setdefault(key, []).append(word_index)
            for indexes in grouped.values():
                text = normalize_text(" ".join(data["text"][word_index] for word_index in indexes))
                average_confidence = sum(int(data["conf"][word_index]) for word_index in indexes) / len(indexes)
                if not text or (
                    average_confidence < 15
                    and not SIZE_REGEX.search(text)
                    and not LABELED_CODE_REGEX.search(text)
                ):
                    continue
                x0 = crop_x0 + min(data["left"][word_index] for word_index in indexes) / 3
                y0 = crop_y0 + min(data["top"][word_index] for word_index in indexes) / 3
                x1 = crop_x0 + max(data["left"][word_index] + data["width"][word_index] for word_index in indexes) / 3
                y1 = crop_y0 + max(data["top"][word_index] + data["height"][word_index] for word_index in indexes) / 3
                lines.append({"text": text, "bbox": (x0, y0, x1, y1), "block": -1, "confidence": average_confidence})
        lines.sort(key=lambda line: (round(line["bbox"][1], 1), line["bbox"][0]))
        columns = []
        for line in lines:
            center_x = (line["bbox"][0] + line["bbox"][2]) / 2
            matching_column = next((column for column in columns if abs(column["center_x"] - center_x) < 60 and 0 <= line["bbox"][1] - column["bottom"] <= 80), None)
            if matching_column:
                line["block"] = matching_column["id"]
                matching_column["bottom"] = line["bbox"][3]
            else:
                line["block"] = len(columns)
                columns.append({"id": line["block"], "center_x": center_x, "bottom": line["bbox"][3]})
        return lines
    except Exception as error:
        logger.warning("OCR failed for page: %s", error)
        return []


def detect_page_context(lines: List[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    text = collapse_spaced_tokens("\n".join(line["text"] for line in lines))
    collection = None
    series = None
    for line in lines:
        collapsed = collapse_spaced_tokens(line["text"])
        match = re.search(r"\b([A-Z][A-Z0-9 &'/-]{1,50}?)\s+COLLECTION\b", collapsed, re.IGNORECASE)
        if match:
            candidate = normalize_text(match.group(1)).strip(" -")
            if candidate and len(candidate) <= 45:
                collection = candidate.title()
                break
        match = re.search(r"\bCOLLECTION\s+([A-Z][A-Z0-9 &'/-]{1,50})", collapsed, re.IGNORECASE)
        if match and not collection:
            candidate = normalize_text(match.group(1)).strip(" -")
            if candidate and len(candidate) <= 45 and candidate.lower() not in {"2020", "2021", "2022", "2023", "2024", "2025"}:
                collection = candidate.title()
    for line in lines:
        collapsed = collapse_spaced_tokens(line["text"])
        match = re.search(r"\b([A-Z][A-Z0-9 &'/-]{1,40}?)\s+SERIES\b", collapsed, re.IGNORECASE)
        if match:
            candidate = normalize_text(match.group(1)).strip(" -")
            if candidate and len(candidate) <= 40:
                series = candidate.title()
                break

    category = None
    for pattern, label in (
        (r"\bSANITARYWARE\b", "Sanitaryware"),
        (r"\b(?:CERAMIC|VITRIFIED|PORCELAIN|GLAZED VITRIFIED|FULLBODY VITRIFIED)\s+TILES?\b", "Ceramic & Vitrified Tiles"),
        (r"\b(?:FAUCET|MIXER|BIB TAP|PILLAR TAP|ANGLE VALVE|BATH SPOUT)S?\b", "Faucets & Fittings"),
    ):
        if re.search(pattern, text, re.IGNORECASE):
            category = label
            break

    header_text = collapse_spaced_tokens(" ".join(line["text"] for line in lines[:12]))
    page_specs = extract_spec_fields(header_text)
    page_application = detect_application_from_text(text, allow_generic=True) if not any(
        detect_application_from_text(line["text"]) for line in lines
    ) else None
    return {
        "collection": collection,
        "series": series,
        "category": category,
        "application": page_application,
        "surface": page_specs.get("surface"),
        "finish": page_specs.get("finish"),
        "texture": page_specs.get("texture"),
        "thickness": page_specs.get("thickness"),
        "size": extract_original_size(header_text),
    }


def is_likely_product_name(value: str) -> bool:
    text = normalize_text(collapse_spaced_tokens(value)).strip(" |:-")
    text = re.sub(r"^\d+\s*[.)]\s*", "", text).strip(" .")
    if not 3 <= len(text) <= 80 or not re.search(r"[A-Za-z]", text):
        return False
    if SIZE_REGEX.search(text) or any(is_product_code(match.group(0)) for match in CODE_REGEX.finditer(text)) or PRICE_REGEX.search(text):
        return False
    rejected = ("collection", "series", "catalog", "catalogue", "page", "list", "surface", "texture", "size", "finish", "iso", "standard", "specification", "thickness", "scan for", "colors", "colour", "as per manufacturer", "glazed vitrified", "fullbody")
    if any(term in text.lower() for term in rejected):
        return False
    return text.lower() not in FINISH_MAP and text.lower() not in SURFACE_TERMS and text.lower() not in TEXTURE_TERMS


def product_name_fragment(value: str) -> Optional[str]:
    text = collapse_spaced_tokens(value)
    text = SIZE_REGEX.sub(" ", text)
    text = LABELED_CODE_REGEX.sub(" ", text)
    text = CODE_REGEX.sub(lambda match: " " if is_product_code(match.group(0)) else match.group(0), text)
    text = re.sub(r"^[^A-Za-z0-9]+", "", text)
    text = re.sub(r"^\d+\s*[.)]?\s+", "", text)
    role_match = PRODUCT_ROLE_PREFIX_REGEX.match(text)
    if role_match:
        text = text[role_match.end():]
    row_match = PRODUCT_ROW_REGEX.match(normalize_text(text))
    if row_match:
        text = row_match.group(1)
    if "/" in text:
        text = text.split("/", 1)[0]
    text = normalize_text(re.sub(r"\b(?:sku|item\s*code|product\s*code|model\s*(?:no\.?|number))\b", " ", text, flags=re.IGNORECASE))
    text = re.sub(r"^\s*\d+\s*[.)]\s*", "", text).strip(" |:-,;.")
    if text.casefold() in {"wall", "floor", "counter", "table", "soil", "glazed vitrified tiles"}:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?\s*(?:mm|cm)", text, re.IGNORECASE):
        return None
    if layout_sku(text):
        return None
    return text if is_likely_product_name(text) else None


def apply_specs(record: Dict[str, Any], text: str) -> None:
    specs = extract_spec_fields(text)
    for key, value in specs.items():
        if value and not record.get(key):
            record[key] = value
    sizes = extract_all_sizes(text)
    if sizes and not record.get("size"):
        record["size"] = sizes[0]
    if not record.get("application"):
        record["application"] = detect_application_from_text(text)


def extract_product_records(lines: List[Dict[str, Any]], page_text: str, filename: str, page_num: int) -> List[Dict[str, Any]]:
    records = []
    handled = set()

    def already_has(name: Optional[str], size: Optional[str], code: Optional[str], application: Optional[str]) -> bool:
        for record in records:
            if code and record.get("code") and record["code"].casefold() == code.casefold() and (not size or record.get("size") == size):
                return True
            if name and record.get("name") and record["name"].casefold() == name.casefold() and record.get("size") == size and record.get("application") == application:
                return True
        return False

    # Explicit table rows are the strongest signal and keep each variant separate.
    for line in lines:
        if "|" not in line["text"]:
            continue
        cells = [normalize_text(cell) for cell in line["text"].split("|")]
        if len(cells) < 3 or not PRODUCT_ROW_REGEX.match(cells[0]):
            continue
        size = next((extract_original_size(cell) for cell in cells if extract_original_size(cell)), None)
        name = next((product_name_fragment(cell) for cell in cells[1:] if product_name_fragment(cell)), None)
        code = next((layout_sku(cell) for cell in cells[1:] if layout_sku(cell)), None)
        if not size or not (name or code):
            continue
        record = empty_record(line["bbox"], name=name, size=size, code=code, confidence=line.get("confidence"), application=detect_application_from_text(cells[0]))
        apply_specs(record, " ".join(cells))
        records.append(record)
        handled.add((line["block"], line["text"]))

    # Catalog labels commonly place a role, product name, dimensions and surface
    # on separate PDF lines. Keep the association within the same text block.
    by_block: Dict[int, List[Dict[str, Any]]] = {}
    for line in lines:
        by_block.setdefault(line["block"], []).append(line)
    for block_lines in by_block.values():
        for index, line in enumerate(block_lines):
            collapsed_line = collapse_spaced_tokens(line["text"])
            row_match = PRODUCT_ROW_REGEX.match(collapsed_line)
            if not row_match:
                continue
            tail = row_match.group(1).strip(" |:-")
            segment = [line]
            for following in block_lines[index + 1:index + 8]:
                if PRODUCT_ROW_REGEX.match(collapse_spaced_tokens(following["text"])):
                    break
                segment.append(following)
            segment_text = collapse_spaced_tokens(" ".join(part["text"] for part in segment))
            name = product_name_fragment(tail)
            code = layout_sku(tail)
            if not name:
                name = next((product_name_fragment(part["text"]) for part in segment[1:] if product_name_fragment(part["text"])), None)
            if not code:
                code = next((layout_sku(part["text"]) for part in segment[1:] if layout_sku(part["text"])), None)
            size = extract_original_size(segment_text)
            if not (name or code):
                continue
            if not size and not code:
                continue
            if any((part["block"], part["text"]) in handled for part in segment):
                continue
            bbox = (line["bbox"][0], line["bbox"][1], max(part["bbox"][2] for part in segment), max(part["bbox"][3] for part in segment))
            confidence_values = [part["confidence"] for part in segment if part.get("confidence") is not None]
            record = empty_record(
                bbox,
                name=name,
                code=code,
                size=size,
                application=detect_application_from_text(collapsed_line),
                confidence=min(confidence_values) if confidence_values else None,
            )
            apply_specs(record, segment_text)
            if already_has(record["name"], record["size"], record["code"], record["application"]):
                continue
            records.append(record)

    # Pair dimensions with nearby text by page geometry, not extractor block IDs.
    for line in lines:
        size = extract_original_size(line["text"])
        if not size:
            continue
        line_text = re.sub(r"^[^A-Za-z0-9]+", "", collapse_spaced_tokens(line["text"]))
        has_product_role = bool(PRODUCT_ROLE_PREFIX_REGEX.match(line_text))
        if len(re.findall(r"[A-Za-z]+", line["text"])) > 6 and not has_product_role:
            continue
        name_options = []
        nearby_lines = []
        own_fragment = product_name_fragment(line_text) if has_product_role else None
        size_center_y = (line["bbox"][1] + line["bbox"][3]) / 2
        for nearby in lines:
            name_center_y = (nearby["bbox"][1] + nearby["bbox"][3]) / 2
            vertical_gap = abs(name_center_y - size_center_y)
            horizontal_gap = max(0, nearby["bbox"][0] - line["bbox"][2], line["bbox"][0] - nearby["bbox"][2])
            if vertical_gap > 32 or name_center_y > size_center_y + 4 or horizontal_gap > 60:
                continue
            nearby_lines.append(nearby)
            fragment = own_fragment if own_fragment else product_name_fragment(nearby["text"])
            if not fragment:
                continue
            nearby_text = re.sub(r"^[^A-Za-z0-9]+", "", collapse_spaced_tokens(nearby["text"]))
            role_labeled = bool(PRODUCT_ROLE_PREFIX_REGEX.match(nearby_text))
            word_count = len(re.findall(r"[A-Za-z0-9]+", fragment))
            if word_count < 2 and not role_labeled:
                continue
            capitalized_words = sum(
                1 for word in re.findall(r"[A-Za-z][A-Za-z0-9&+.-]*", fragment)
                if word.isupper() or word[0].isupper()
            )
            if not role_labeled and capitalized_words < 2:
                continue
            distance = vertical_gap + horizontal_gap * 0.25
            name_options.append(((int(role_labeled), word_count, -distance), fragment, nearby))
        if not name_options:
            continue
        _, name, name_line = max(name_options, key=lambda option: option[0])
        all_text = collapse_spaced_tokens(" ".join(nearby["text"] for nearby in nearby_lines + [line]))
        code_match = LABELED_CODE_REGEX.search(all_text)
        code = code_match.group(1).upper() if code_match else layout_sku(line_text)
        application = detect_application_from_text(all_text)
        if already_has(name, size, code, application):
            continue
        bbox = (
            min(line["bbox"][0], name_line["bbox"][0]),
            min(line["bbox"][1], name_line["bbox"][1]),
            max(line["bbox"][2], name_line["bbox"][2]),
            max(line["bbox"][3], name_line["bbox"][3]),
        )
        confidence_values = [part["confidence"] for part in (line, name_line) if part.get("confidence") is not None]
        record = empty_record(bbox, name=name, size=size, code=code, application=application, confidence=min(confidence_values) if confidence_values else None)
        apply_specs(record, all_text)
        records.append(record)

    # Product-code records require nearby descriptive text or a product image;
    # standards, dimensions, prices and page numbers are rejected before matching.
    for line in lines:
        collapsed = collapse_spaced_tokens(line["text"])
        code_matches = [(match.group(1), True) for match in LABELED_CODE_REGEX.finditer(collapsed)]
        standalone = normalize_text(collapsed).strip(" :#-/")
        if layout_sku(standalone):
            code_matches.append((layout_sku(standalone), True))
        code_matches.extend((match.group(0), False) for match in CODE_REGEX.finditer(collapsed))
        seen_codes = set()
        for code_value, explicitly_labeled in code_matches:
            code = code_value.upper()
            if code in seen_codes:
                continue
            seen_codes.add(code)
            if not explicitly_labeled and normalize_text(collapsed).strip(" :#-/").upper() != code:
                logger.debug("%s page %s rejected code %s: code token is embedded in other text", filename, page_num, code)
                continue
            if normalize_size(code) or (not explicitly_labeled and not is_product_code(code) and not layout_sku(code)):
                logger.debug("%s page %s rejected code %s: invalid code pattern, dimension, or page number", filename, page_num, code)
                continue
            if re.search(r"\b(?:ISO|EN|ANSI|ASTM|BIS|IS|DIN)\b", collapsed, re.IGNORECASE):
                logger.debug("%s page %s rejected code %s: certification context", filename, page_num, code)
                continue
            center_x = (line["bbox"][0] + line["bbox"][2]) / 2
            center_y = (line["bbox"][1] + line["bbox"][3]) / 2
            nearby = [
                candidate
                for candidate in lines
                if candidate is not line
                and abs((candidate["bbox"][0] + candidate["bbox"][2]) / 2 - center_x) < 140
                and 0 <= center_y - (candidate["bbox"][1] + candidate["bbox"][3]) / 2 < 120
            ]
            local_text = collapse_spaced_tokens(" ".join([line["text"]] + [candidate["text"] for candidate in nearby]))
            if re.search(r"@|\b(?:address|telephone|tel\.?|e-mail|email|mob\.?|sector|road|highway|pin code|toll free)\b", local_text, re.IGNORECASE):
                logger.debug("%s page %s rejected code %s: contact/address context", filename, page_num, code)
                continue
            name_options = [
                candidate
                for candidate in nearby
                if product_name_fragment(candidate["text"])
            ]
            name_candidate_line = max(
                name_options,
                key=lambda candidate: (
                    len(re.findall(r"[A-Za-z]+", candidate["text"])),
                    -abs((candidate["bbox"][1] + candidate["bbox"][3]) / 2 - center_y),
                ),
                default=None,
            )
            name_candidate = product_name_fragment(name_candidate_line["text"]) if name_candidate_line else None
            if not name_candidate:
                name_candidate = product_name_fragment(line["text"])
            role_present = bool(detect_application_from_text(local_text) or PRODUCT_ROW_REGEX.match(collapsed))
            if not name_candidate and not role_present and not re.search(r"\b(?:tap|mixer|basin|shower|toilet|faucet|valve|sanitaryware)\b", local_text, re.IGNORECASE):
                logger.debug("%s page %s rejected code %s: no nearby product name or type", filename, page_num, code)
                continue
            application = detect_application_from_text(local_text)
            if already_has(name_candidate, extract_original_size(local_text), code, application):
                continue
            confidence_values = [part["confidence"] for part in (line, name_candidate_line) if part and part.get("confidence") is not None]
            record = empty_record(
                line["bbox"],
                name=name_candidate,
                code=code,
                application=application,
                confidence=min(confidence_values) if confidence_values else None,
            )
            apply_specs(record, local_text)
            records.append(record)
    return records


def score_confidence(candidate: Dict[str, Any], extraction_method: str) -> float:
    ocr_score = candidate.get("confidence")
    if ocr_score is not None:
        base = max(0.0, min(float(ocr_score) / 100.0, 1.0))
    else:
        base = 0.92 if extraction_method == "text" else 0.78 if extraction_method == "mixed" else 0.7
    evidence = 0
    if candidate.get("name"):
        evidence += 1
    if candidate.get("code"):
        evidence += 1
    if candidate.get("size"):
        evidence += 1
    if candidate.get("application"):
        evidence += 0.5
    if candidate.get("surface") or candidate.get("finish") or candidate.get("texture"):
        evidence += 0.5
    return round(min(1.0, base * (0.7 + 0.08 * evidence)), 2)


def image_file_exists(image_path: Optional[str]) -> bool:
    if not image_path:
        return False
    service_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.isfile(os.path.join(service_dir, image_path))


def parse_catalog_document(
    doc: pymupdf.Document,
    filename: str,
    page_warnings: Optional[List[Dict[str, Any]]] = None,
    failed_pages: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    safe_doc = clean_doc_name(os.path.splitext(os.path.basename(filename))[0])
    output_dir = get_images_output_dir(safe_doc)
    products = []
    page_warnings = page_warnings if page_warnings is not None else []
    failed_pages = failed_pages if failed_pages is not None else []
    used_image_names = set()

    for page_index, page in enumerate(doc):
        page_num = page_index + 1
        try:
            lines = text_lines_from_page(page)
            native_text = " ".join(line["text"] for line in lines)
            alpha_count = sum(char.isalpha() for char in native_text)
            has_images = bool(page.get_image_info(xrefs=False))
            ocr_attempted = False
            extraction_method = "text"
            if alpha_count < 40 and has_images:
                ocr_lines = ocr_page_lines(page)
                ocr_attempted = True
                if len(" ".join(line["text"] for line in ocr_lines)) > len(native_text):
                    lines = ocr_lines
                    native_text = " ".join(line["text"] for line in lines)
                    extraction_method = "ocr" if alpha_count < 8 else "mixed"

            page_context = detect_page_context(lines)
            collection = page_context.get("collection")
            category = page_context.get("category")
            candidates = extract_product_records(lines, native_text, filename, page_num)
            lowered_page_text = native_text.casefold()
            is_technical_table = sum(marker in lowered_page_text for marker in TECHNICAL_TABLE_MARKERS) >= 2
            if is_technical_table:
                candidates = []
                page_warnings.append({
                    "page": page_num,
                    "warning": "A technical specification table was detected; no product records were inferred from it.",
                })
            if not candidates and has_images and alpha_count < 180 and not ocr_attempted:
                ocr_lines = ocr_page_lines(page)
                ocr_text = " ".join(line["text"] for line in ocr_lines)
                if ocr_text and ocr_text != native_text:
                    ocr_context = detect_page_context(ocr_lines)
                    ocr_candidates = extract_product_records(ocr_lines, ocr_text, filename, page_num)
                    if ocr_candidates:
                        lines = ocr_lines
                        native_text = ocr_text
                        collection = ocr_context.get("collection") or collection
                        category = ocr_context.get("category") or category
                        page_context = {**page_context, **{key: value for key, value in ocr_context.items() if value}}
                        candidates = ocr_candidates
                        extraction_method = "mixed" if alpha_count >= 8 else "ocr"
            if not candidates and not is_technical_table:
                has_product_text = bool(
                    SIZE_REGEX.search(native_text)
                    or LABELED_CODE_REGEX.search(native_text)
                    or any(PRODUCT_ROLE_PREFIX_REGEX.match(collapse_spaced_tokens(line["text"])) for line in lines)
                )
                if has_images and alpha_count < 40:
                    page_warnings.append({
                        "page": page_num,
                        "warning": "OCR did not identify reliable product records on this image-based page.",
                    })
                elif has_product_text:
                    page_warnings.append({
                        "page": page_num,
                        "warning": "Product-like text was found, but it could not be grouped into a reliable product record.",
                    })
            page_images = eligible_image_placements(page, candidates, lines)

            selected_images = []
            for candidate in candidates:
                matches = [
                    (image_distance_to_candidate(image["bbox"], candidate["bbox"]), image_index)
                    for image_index, image in enumerate(page_images)
                ]
                matches = [(distance, image_index) for distance, image_index in matches if distance is not None]
                selected_images.append(min(matches, key=lambda match: match[0])[1] if matches else None)
            image_usage = {}
            for image_index in selected_images:
                if image_index is not None:
                    image_usage[image_index] = image_usage.get(image_index, 0) + 1
            image_cells = aligned_image_cells(candidates, selected_images, page_images, lines)

            accepted = 0
            low_confidence_candidates = 0
            for candidate_index, candidate in enumerate(candidates):
                name = candidate["name"]
                code = candidate["code"]
                ocr_confidence = candidate.get("confidence")
                if ocr_confidence is not None and ocr_confidence < 35:
                    low_confidence_candidates += 1
                    continue
                if not name and not code:
                    logger.debug("%s page %s rejected candidate %s: no product name or code", filename, page_num, candidate)
                    continue
                image_index = selected_images[candidate_index]
                nearest_image = page_images[image_index] if image_index is not None and image_usage.get(image_index) == 1 else None
                image_path = None
                image_method = None
                prefix = f"{safe_doc}_p{page_num:02d}_product{candidate_index + 1:02d}"
                if nearest_image:
                    if nearest_image.get("xref"):
                        image_path = save_image_from_xref(doc, nearest_image["xref"], output_dir, safe_doc, prefix)
                        if image_path:
                            image_method = "embedded"
                    if not image_path:
                        image_path = crop_image_from_bbox(page, nearest_image["bbox"], output_dir, safe_doc, prefix)
                        if image_path:
                            image_method = "page_crop"
                elif candidate_index in image_cells and image_index is not None:
                    image_path = crop_image_from_xref(doc, page_images[image_index], image_cells[candidate_index], output_dir, safe_doc, prefix)
                    if not image_path:
                        image_path = crop_image_from_bbox(page, image_cells[candidate_index], output_dir, safe_doc, prefix, padding=0)
                    if image_path:
                        image_method = "page_crop"
                elif len(candidates) <= 6:
                    image_path = crop_visual_above_labels(page, candidate, candidates, output_dir, safe_doc, prefix)
                    if image_path:
                        image_method = "page_crop"

                if image_path:
                    if image_path in used_image_names or not image_file_exists(image_path):
                        image_path = None
                        image_method = None
                    else:
                        used_image_names.add(image_path)

                image_reason = None
                if not image_path:
                    if not page.get_image_info(xrefs=False):
                        image_reason = "No embedded product image is present on this page."
                    elif image_index is None:
                        image_reason = "No image placement can be reliably matched to this product label."
                    elif image_usage.get(image_index, 0) > 1 and candidate_index not in image_cells:
                        image_reason = "The nearest image is shared by multiple products, so its association is ambiguous."
                    else:
                        image_reason = "A matching image placement was found but could not be extracted as a valid image."

                for key in ("surface", "finish", "texture", "thickness", "design"):
                    if not candidate.get(key) and page_context.get(key):
                        candidate[key] = page_context[key]
                if not candidate.get("size") and page_context.get("size"):
                    candidate["size"] = page_context["size"]
                if not candidate.get("application") and page_context.get("application"):
                    candidate["application"] = page_context["application"]
                if not collection and page_context.get("series"):
                    collection = page_context.get("series")
                elif not candidate.get("design") and page_context.get("series") and collection:
                    candidate["design"] = page_context["series"]

                confidence = score_confidence(candidate, extraction_method)
                product = {
                    "product_name": name,
                    "productName": name,
                    "sku": code,
                    "productCode": code,
                    "collection": collection,
                    "category": category,
                    "application": candidate.get("application"),
                    "size": candidate.get("size"),
                    "actual_size": candidate.get("actual_size"),
                    "finish": candidate.get("finish"),
                    "surface": candidate.get("surface"),
                    "texture": candidate.get("texture"),
                    "colour": candidate.get("colour"),
                    "color": candidate.get("colour"),
                    "design": candidate.get("design"),
                    "thickness": candidate.get("thickness"),
                    "water_absorption": candidate.get("water_absorption"),
                    "price": candidate.get("price"),
                    "product_image": image_path,
                    "image": image_path,
                    "additional_images": [],
                    "imageReason": image_reason,
                    "source_pdf": os.path.basename(filename),
                    "sourceFile": os.path.basename(filename),
                    "source_page": page_num,
                    "sourcePage": page_num,
                    "pages": [page_num],
                    "source_files": [{"pdf": os.path.basename(filename), "page": page_num}],
                    "confidence": confidence,
                    "extraction_method": extraction_method,
                    "image_extraction_method": image_method,
                    "low_confidence": confidence < 0.6,
                }
                products.append(product)
                accepted += 1
                logger.debug("%s page %s accepted product code=%s name=%s size=%s surface=%s", filename, page_num, code, name, candidate.get("size"), candidate.get("surface"))

            if low_confidence_candidates:
                page_warnings.append({
                    "page": page_num,
                    "warning": f"{low_confidence_candidates} OCR candidate(s) were omitted because their text confidence was too low.",
                })
            logger.debug("%s page %s text=%s blocks=%s candidates=%s accepted=%s rejected=%s", filename, page_num, len(native_text), len(page.get_text("blocks")), len(candidates), accepted, len(candidates) - accepted)
        except Exception as error:
            logger.warning("%s page %s failed: %s", filename, page_num, error)
            failed_pages.append(page_num)
            page_warnings.append({
                "page": page_num,
                "warning": f"Page processing failed: {error}",
            })

    # Merge exact repeated catalog records across pages while retaining provenance.
    deduped = {}
    duplicate_records = 0
    for product in products:
        identity_fields = ("sourceFile", "sku", "product_name", "size", "surface", "finish", "texture", "application", "collection")
        identity = tuple(str(product.get(field) or "").strip().lower() for field in identity_fields)
        if not (product.get("product_name") or product.get("sku")):
            logger.debug("%s page %s duplicateKey=%s accepted=false reason=no product identity", filename, product.get("sourcePage"), identity)
            continue
        if identity in deduped:
            duplicate_records += 1
            existing = deduped[identity]
            existing["pages"] = sorted(set(existing.get("pages", []) + product.get("pages", [])))
            existing_sources = {(item.get("pdf"), item.get("page")) for item in existing.get("source_files", [])}
            for source in product.get("source_files", []):
                if (source.get("pdf"), source.get("page")) not in existing_sources:
                    existing.setdefault("source_files", []).append(source)
            if not existing.get("image") and product.get("image"):
                existing["image"] = product["image"]
                existing["product_image"] = product.get("product_image")
                existing["imageReason"] = product.get("imageReason")
                existing["image_extraction_method"] = product.get("image_extraction_method")
            continue
        deduped[identity] = product
    logger.info("%s: %s candidates, %s unique variants, %s duplicate records consolidated", filename, len(products), len(deduped), duplicate_records)
    return list(deduped.values())


# ============================================================
# EXTRACT ENDPOINT (SYNCHRONOUS FOR FASTAPI WORKER THREADPOOL)
# ============================================================

def validate_products(products: List[Dict[str, Any]], filename: str) -> List[Dict[str, Any]]:
    validated = []
    seen_images = set()
    for product in products:
        name = product.get("product_name") or product.get("productName")
        sku = product.get("sku") or product.get("productCode")
        source_pdf = product.get("source_pdf") or product.get("sourceFile") or os.path.basename(filename)
        source_page = product.get("source_page") or product.get("sourcePage")
        if not name and not sku:
            continue
        if not source_pdf or source_page is None:
            continue
        image = product.get("product_image") or product.get("image")
        if image:
            if image in seen_images or not image_file_exists(image):
                product["product_image"] = None
                product["image"] = None
                product["image_extraction_method"] = None
                product["imageReason"] = "Image path was missing, duplicated, or did not point to an extracted file."
            else:
                seen_images.add(image)
                product["product_image"] = image
                product["image"] = image
        else:
            product["product_image"] = None
            product["image"] = None
            product["image_extraction_method"] = None
        product["source_pdf"] = os.path.basename(source_pdf)
        product["sourceFile"] = product["source_pdf"]
        product["source_page"] = int(source_page)
        product["sourcePage"] = int(source_page)
        validated.append(product)
    return validated


@app.post("/extract")
def extract_pdf(
    file: UploadFile = File(...),
    original_filename: Optional[str] = Form(None),
):
    uploaded_name = file.filename or "document.pdf"
    filename = os.path.basename(original_filename or uploaded_name)

    if not filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are allowed"
        )

    try:
        pdf_bytes = file.file.read()
        if not pdf_bytes or len(pdf_bytes) < 50:
            raise HTTPException(
                status_code=400,
                detail="Uploaded PDF is empty or invalid"
            )
        if b"%PDF-" not in pdf_bytes[:1024]:
            raise HTTPException(
                status_code=400,
                detail="Uploaded file does not have a valid PDF signature"
            )

        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        pages = len(doc)
        if pages <= 0:
            raise HTTPException(
                status_code=400,
                detail="PDF contains no pages"
            )

        page_warnings = []
        failed_pages = []
        products = validate_products(parse_catalog_document(doc, filename, page_warnings, failed_pages), filename)
        doc.close()

        print(f"[AI SERVICE] Successfully extracted {len(products)} products from {filename} ({pages} pages)")

        if not products:
            return {
                "success": False,
                "status": "failed",
                "message": "No reliable product records were extracted from this PDF.",
                "version": "5.0.0",
                "filename": filename,
                "pages": pages,
                "totalProducts": 0,
                "product_count": 0,
                "products": [],
                "pageWarnings": page_warnings,
                "failed_pages": failed_pages,
                "errors": ["No reliable product records were extracted from this PDF."],
                "error": "No reliable product records were extracted from this PDF.",
            }

        return {
            "success": True,
            "status": "success",
            "message": "PDF processed successfully",
            "version": "5.0.0",
            "filename": filename,
            "pages": pages,
            "totalProducts": len(products),
            "product_count": len(products),
            "products": products,
            "pageWarnings": page_warnings,
            "failed_pages": failed_pages,
        }

    except HTTPException:
        raise
    except Exception as error:
        print(f"[AI SERVICE] PDF extraction error for {filename}: {error}")
        raise HTTPException(
            status_code=500,
            detail=f"PDF extraction failed: {str(error)}"
        )