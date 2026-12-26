"""In-place SELVA MOTORS invoice verification overlay.

The original invoice PDF pages remain in their original order and dimensions.
Only the identified invoice page receives a transparent PDF overlay. No extra
verification page is appended and no OCR-derived invoice fields are rewritten.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps, UnidentifiedImageError
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

try:  # pypdf is preferred; preserve compatibility with PyPDF2 deployments.
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, NameObject
except Exception:  # pragma: no cover - legacy deployment fallback
    try:
        from PyPDF2 import PdfReader, PdfWriter  # type: ignore
        from PyPDF2.generic import ArrayObject, NameObject  # type: ignore
    except Exception as exc:  # pragma: no cover
        PdfReader = PdfWriter = ArrayObject = NameObject = None  # type: ignore[assignment,misc]
        _PDF_IMPORT_ERROR = exc
    else:
        _PDF_IMPORT_ERROR = None
else:
    _PDF_IMPORT_ERROR = None

IST = ZoneInfo("Asia/Kolkata")
CORRECTED_SEAL_FILENAME = "selva_motors_seal.png"
CORRECTED_SEAL_PHONE = "9842538709"
CORRECTED_SEAL_SHA256 = "d332f17f0cfb07a2d42b42fee8d1084c5f71afbaf232f85f31a7eb3c3728c9e3"
VERIFIED_INVOICE_LAYOUT_VERSION = "dynamic-safe-area-overlay-v3"


class VerifiedBillError(RuntimeError):
    """Expected, user-displayable invoice-verification error."""


class SealAssetMissingError(VerifiedBillError):
    """The official corrected SELVA MOTORS seal asset is unavailable."""


def authenticated_technician(session_state: Any) -> tuple[str, str]:
    """Return authenticated (user_id, employee_name), never a typed identity."""
    try:
        is_logged_in = bool(session_state.get("logged_in"))
        user_id = str(session_state.get("user_id", "") or "").strip()
        employee_name = str(session_state.get("employee_name", "") or "").strip()
        role = str(session_state.get("role", "") or "").strip()
    except Exception as exc:
        raise VerifiedBillError("Authenticated technician identity is unavailable. Please sign in again.") from exc
    if not is_logged_in or not user_id or not employee_name or not role:
        raise VerifiedBillError("Authenticated technician identity is unavailable. Please sign in again.")
    if role.casefold() not in {"technician", "system staff", "admin", "super admin", "manager"}:
        raise VerifiedBillError("The current ERP account is not authorized to verify uploaded invoices.")
    return user_id, employee_name


def seal_asset_sha256(seal_path: str | Path) -> str:
    path = Path(seal_path)
    try:
        return sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise SealAssetMissingError(f"Corrected SELVA MOTORS seal cannot be read: {path}") from exc


def validate_official_seal(seal_path: str | Path) -> Path:
    """Accept only the pinned official seal image with the corrected phone number."""
    path = Path(seal_path).resolve()
    if not path.is_file() or path.stat().st_size <= 0:
        raise SealAssetMissingError(f"Corrected SELVA MOTORS seal image is missing: {path}")
    if seal_asset_sha256(path) != CORRECTED_SEAL_SHA256:
        raise SealAssetMissingError(
            "The SELVA MOTORS seal failed integrity validation. The approved image must "
            f"display exactly {CORRECTED_SEAL_PHONE}; verification was stopped."
        )
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            if image.format != "PNG" or image.mode not in {"RGBA", "LA"}:
                raise ValueError("approved seal must be a transparent PNG")
            if image.width < 1000 or image.height < 1000:
                raise ValueError("approved seal resolution is too small")
    except Exception as exc:
        raise SealAssetMissingError(f"Corrected SELVA MOTORS seal image is invalid: {exc}") from exc
    return path


def find_official_seal(project_root: str | Path) -> Path:
    """Load only the single pinned corrected seal shipped in this project."""
    root = Path(project_root).resolve()
    expected = root / "assets" / CORRECTED_SEAL_FILENAME
    try:
        return validate_official_seal(expected)
    except SealAssetMissingError as exc:
        raise SealAssetMissingError(
            f"Corrected SELVA MOTORS seal is unavailable or invalid at "
            f"'{expected.relative_to(root).as_posix()}'. It must display exactly "
            f"{CORRECTED_SEAL_PHONE}. Old seal paths and environment overrides are disabled."
        ) from exc


def _load_pdf_diagnostics(pdf_bytes: bytes) -> list[dict[str, Any]]:
    """Extract page text/word rectangles; OCR scanned pages for safe placement."""
    try:
        import pdfplumber
        pdf = pdfplumber.open(BytesIO(pdf_bytes))
    except Exception as exc:
        raise VerifiedBillError(f"Unable to inspect invoice PDF layout: {type(exc).__name__}: {exc}") from exc

    diagnostics: list[dict[str, Any]] = []
    try:
        for index, page in enumerate(pdf.pages):
            text = (page.extract_text() or "").strip()
            words: list[dict[str, Any]] = []
            try:
                words = [
                    {
                        "text": str(word.get("text", "")),
                        "x0": float(word["x0"]),
                        "top": float(word["top"]),
                        "x1": float(word["x1"]),
                        "bottom": float(word["bottom"]),
                    }
                    for word in page.extract_words()
                    if str(word.get("text", "")).strip()
                ]
            except Exception:
                words = []

            # Use OCR geometry if selectable text is absent/sparse. This also
            # supports page images and scanned PDFs while failing closed if OCR
            # cannot establish a safe footer.
            if len(words) < 8:
                try:
                    from pdf2image import convert_from_bytes
                    import pytesseract
                    from pytesseract import Output

                    rendered = convert_from_bytes(
                        pdf_bytes,
                        dpi=180,
                        first_page=index + 1,
                        last_page=index + 1,
                        fmt="png",
                    )
                    if rendered:
                        image = rendered[0].convert("RGB")
                        data = pytesseract.image_to_data(
                            image,
                            output_type=Output.DICT,
                            config="--oem 3 --psm 6",
                        )
                        scale_x = float(page.width) / max(image.width, 1)
                        scale_y = float(page.height) / max(image.height, 1)
                        ocr_words = []
                        for j, value in enumerate(data.get("text", [])):
                            token = str(value or "").strip()
                            try:
                                confidence = float(data.get("conf", ["-1"])[j])
                            except Exception:
                                confidence = -1
                            if not token or confidence < 25:
                                continue
                            x0 = float(data["left"][j]) * scale_x
                            top = float(data["top"][j]) * scale_y
                            x1 = x0 + float(data["width"][j]) * scale_x
                            bottom = top + float(data["height"][j]) * scale_y
                            ocr_words.append({"text": token, "x0": x0, "top": top, "x1": x1, "bottom": bottom})
                        if len(ocr_words) > len(words):
                            words = ocr_words
                            text = " ".join(word["text"] for word in words)
                except Exception:
                    # The page will be rejected below if it cannot be identified
                    # or if a text-safe placement cannot be established.
                    pass

            images = []
            try:
                for item in page.images or []:
                    images.append({
                        "x0": float(item.get("x0", 0)),
                        "top": float(item.get("top", 0)),
                        "x1": float(item.get("x1", 0)),
                        "bottom": float(item.get("bottom", 0)),
                    })
            except Exception:
                images = []

            page_area = max(float(page.width) * float(page.height), 1.0)
            has_large_raster_background = any(
                max(0.0, item["x1"] - item["x0"]) * max(0.0, item["bottom"] - item["top"])
                >= page_area * 0.80
                for item in images
            )
            diagnostics.append({
                "index": index,
                "width": float(page.width),
                "height": float(page.height),
                "text": text,
                "words": words,
                "images": images,
                "has_large_raster_background": has_large_raster_background,
            })
    finally:
        pdf.close()
    return diagnostics


def _normalize_page_text(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", (text or "").upper()).strip()


def _invoice_page_score(text: str) -> int:
    """Score a page as the start or continuation of a Tax Invoice."""
    normalized = _normalize_page_text(text)
    score = 0
    if "TAX INVOICE" in normalized or "GST INVOICE" in normalized:
        score += 8
    if re.search(r"\bINVOICE\s*(NO|NUMBER|#)\b", normalized):
        score += 2
    if "INVOICE DATE" in normalized:
        score += 1
    if "INVOICE AMOUNT PAYABLE" in normalized:
        score += 4
    if "TOTAL INVOICE VALUE" in normalized:
        score += 4
    if "NET AMOUNT" in normalized:
        score += 2
    if "CGST" in normalized or "SGST" in normalized:
        score += 2
    if "GENUINE PARTS DETAILS" in normalized or "LABOUR DETAILS" in normalized:
        score += 2
    if "GATE PASS" in normalized and score < 4:
        score -= 8
    return score


def _has_invoice_continuation_content(text: str) -> bool:
    """Recognize continuation pages, including pages that also contain Gate Pass."""
    normalized = _normalize_page_text(text)
    markers = (
        "GENUINE PARTS DETAILS", "OTHER PARTS DETAILS", "LABOUR DETAILS",
        "OTHER LABOUR DETAILS", "INVOICE AMOUNT PAYABLE", "TOTAL INVOICE VALUE",
        "NET AMOUNT", "CGST", "SGST", "TAX PAYABLE UNDER REVERSE CHARGE",
    )
    if any(marker in normalized for marker in markers):
        return True
    # Spare-part continuation rows are often split across pages without repeating
    # the invoice title or table headings.
    if re.search(r"\b\d{1,3}\s+[A-Z0-9]{5,}[-][A-Z0-9]", normalized):
        return True
    return False


def _select_final_invoice_page(diagnostics: list[dict[str, Any]]) -> tuple[int, str]:
    """Find the final Tax Invoice page, excluding Gate-Pass-only pages/attachments.

    A page that includes invoice totals/parts/labour AND a Gate Pass is still an
    invoice continuation page. A Gate-Pass-only page (such as PRABASRI's page 2)
    is not. This is deliberately semantic rather than ``last_page`` selection.
    """
    if not diagnostics:
        raise VerifiedBillError("The uploaded PDF contains no inspectable pages.")
    scores = [_invoice_page_score(item.get("text", "")) for item in diagnostics]
    starts = [
        index for index, item in enumerate(diagnostics)
        if "TAX INVOICE" in _normalize_page_text(item.get("text", ""))
        or "GST INVOICE" in _normalize_page_text(item.get("text", ""))
    ]
    if not starts:
        raise VerifiedBillError(
            "The actual Tax Invoice page could not be identified confidently. "
            "No stamp was applied to avoid marking a Gate Pass or attachment."
        )
    start_index = starts[0]
    if scores[start_index] < 8:
        raise VerifiedBillError(
            "The actual Tax Invoice page could not be identified confidently. "
            "No stamp was applied to avoid marking a Gate Pass or attachment."
        )

    final_index = start_index
    for index in range(start_index + 1, len(diagnostics)):
        text = diagnostics[index].get("text", "")
        normalized = _normalize_page_text(text)
        has_gate_pass = "GATE PASS" in normalized
        has_invoice_payload = _has_invoice_continuation_content(text)
        if has_gate_pass and not has_invoice_payload:
            break
        if has_invoice_payload:
            final_index = index
            continue
        # Stop at unrelated pages rather than stamping an attachment.
        break

    if final_index == start_index:
        reason = "The Tax Invoice is on the first page; subsequent page(s) are Gate Pass-only or unrelated."
    elif "GATE PASS" in _normalize_page_text(diagnostics[final_index].get("text", "")):
        reason = "The final Tax Invoice continuation shares its page with Gate Pass content."
    else:
        reason = "The final Tax Invoice continuation page was identified from its invoice content."
    return final_index, reason

def _intersects(a: tuple[float, float, float, float], b: tuple[float, float, float, float], margin: float = 1.5) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (
        ax1 + margin <= bx0 or bx1 + margin <= ax0
        or ay1 + margin <= by0 or by1 + margin <= ay0
    )


def _check_raster_background_clear(
    pdf_bytes: bytes,
    page_index: int,
    page_info: dict[str, Any],
    boxes: dict[str, tuple[float, float, float, float]],
) -> None:
    """Reject a raster invoice when pixels indicate content in proposed boxes."""
    if not page_info.get("has_large_raster_background"):
        return
    try:
        from pdf2image import convert_from_bytes
        from PIL import ImageStat
        rendered = convert_from_bytes(
            pdf_bytes,
            dpi=110,
            first_page=page_index + 1,
            last_page=page_index + 1,
            fmt="png",
        )
        if not rendered:
            raise ValueError("page render returned no image")
        image = rendered[0].convert("RGB")
        scale_x = image.width / max(page_info["width"], 1)
        scale_y = image.height / max(page_info["height"], 1)
        for name, (x0, top, x1, bottom) in boxes.items():
            crop = image.crop((
                max(0, int(x0 * scale_x)),
                max(0, int(top * scale_y)),
                min(image.width, int(x1 * scale_x)),
                min(image.height, int(bottom * scale_y)),
            ))
            if crop.width <= 0 or crop.height <= 0:
                raise ValueError("verification region is outside the rendered invoice")
            raw_pixels = crop.tobytes()
            # Invoices are generally white or near-white in the reserved footer.
            # Ignore faint paper texture; real printed or handwritten marks exceed
            # this threshold. A false positive is safer than covering signatures.
            occupied = 0
            for offset in range(0, len(raw_pixels), 3):
                red, green, blue = raw_pixels[offset:offset + 3]
                if min(red, green, blue) < 228 or max(red, green, blue) - min(red, green, blue) > 32:
                    occupied += 1
            pixel_count = crop.width * crop.height
            if occupied / max(pixel_count, 1) > 0.035:
                raise VerifiedBillError(
                    f"The raster invoice has visible marks in the proposed {name} area. "
                    "No verification overlay was applied."
                )
    except VerifiedBillError:
        raise
    except Exception as exc:
        raise VerifiedBillError(
            f"The blank verification area could not be confirmed on the scanned invoice: {exc}"
        ) from exc


def _render_page_occupancy(
    source_pdf_bytes: bytes,
    page_index: int,
    page_info: dict[str, Any],
) -> tuple[Any, float, float]:
    """Render a page without PDF annotations and return a conservative ink mask.

    Rendering captures visible vector lines, logos, QR codes and scanned content;
    the extracted word boxes and annotation rectangles are checked separately.
    """
    try:
        import numpy as np
        from pdf2image import convert_from_bytes
        from PIL import ImageFilter

        rendered = convert_from_bytes(
            source_pdf_bytes,
            dpi=72,
            first_page=page_index + 1,
            last_page=page_index + 1,
            fmt="png",
            hide_annotations=True,
        )
        if not rendered:
            raise ValueError("page renderer returned no image")
        image = rendered[0].convert("RGB")
        array = np.asarray(image)
        minimum = array.min(axis=2)
        maximum = array.max(axis=2)
        # Ignore faint paper texture; retain text, rules, handwriting, graphics,
        # QR modules and colored marks. Dilate by one pixel for a safety margin.
        occupied = (minimum < 235) | ((maximum - minimum) > 28)
        mask_image = Image.fromarray((occupied.astype("uint8") * 255), mode="L")
        mask_image = mask_image.filter(ImageFilter.MaxFilter(5))
        mask = np.asarray(mask_image) > 0
        scale_x = float(image.width) / max(float(page_info["width"]), 1.0)
        scale_y = float(image.height) / max(float(page_info["height"]), 1.0)
        return mask, scale_x, scale_y
    except Exception as exc:
        raise VerifiedBillError(
            f"A safe blank verification area could not be analysed on the selected invoice page: {exc}"
        ) from exc


def _verification_layout(
    page_info: dict[str, Any],
    source_pdf_bytes: bytes,
) -> dict[str, Any]:
    """Find a truly blank lower-page rectangle and size the block to that space.

    Unlike the old template, this scans the rendered page from the bottom upward.
    No X/Y anchor is assumed. Text boxes are a second independent collision check.
    """
    import numpy as np

    width, height = float(page_info["width"]), float(page_info["height"])
    if width <= 0 or height <= 0 or width < 420 or height < 540:
        raise VerifiedBillError("Invoice page dimensions are too small for the verification layout.")

    page_index = int(page_info["index"])
    mask, scale_x, scale_y = _render_page_occupancy(source_pdf_bytes, page_index, page_info)
    image_h, image_w = mask.shape
    integral = np.pad(mask.astype("int32"), ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)

    # The block is horizontal, with technician details, VERIFIED stamp and seal
    # arranged side-by-side. Sizes are physical PDF points, scaled for non-A4 pages.
    page_scale = min(width / 612.0, height / 792.0)
    page_scale = min(max(page_scale, 0.72), 1.20)
    profiles = [
        {"name": "standard", "width": 300.0 * page_scale, "height": 60.0 * page_scale},
        {"name": "compact", "width": 270.0 * page_scale, "height": 54.0 * page_scale},
        {"name": "small", "width": 238.0 * page_scale, "height": 48.0 * page_scale},
        {"name": "micro", "width": 212.0 * page_scale, "height": 42.0 * page_scale},
    ]
    margin = max(8.0, 8.0 * page_scale)
    lower_search_start = height * 0.42
    words = page_info.get("words", [])

    for profile in profiles:
        block_w = profile["width"]
        block_h = profile["height"]
        if block_w > width - 2 * margin or block_h > height - 2 * margin:
            continue
        pixel_w = max(1, int(round(block_w * scale_x)))
        pixel_h = max(1, int(round(block_h * scale_y)))
        if pixel_w > image_w or pixel_h > image_h:
            continue

        min_y = max(margin, int(round(lower_search_start * scale_y)))
        max_y = min(image_h - pixel_h - int(round(margin * scale_y)), int(round((height - block_h - margin) * scale_y)))
        if max_y < min_y:
            continue
        # Center first, then scan horizontally. Search bottom-to-top so the block
        # naturally sits below content when a footer strip is available.
        x_step = max(4, int(round(5.0 * scale_x)))
        y_step = max(2, int(round(3.0 * scale_y)))
        x_positions = list(range(int(round(margin * scale_x)), image_w - pixel_w - int(round(margin * scale_x)) + 1, x_step))
        x_positions.sort(key=lambda x: (abs((x + pixel_w / 2) - image_w / 2), x))
        for y in range(max_y, min_y - 1, -y_step):
            for x in x_positions:
                occupied_count = (
                    integral[y + pixel_h, x + pixel_w]
                    - integral[y, x + pixel_w]
                    - integral[y + pixel_h, x]
                    + integral[y, x]
                )
                if occupied_count:
                    continue
                x0 = x / scale_x
                top = y / scale_y
                rect = (x0, top, x0 + block_w, top + block_h)
                # Text extraction catches searchable/invisible text layers that a
                # raster-only scan might not render. It is intentionally stricter.
                collision = False
                for word in words:
                    word_rect = (word["x0"], word["top"], word["x1"], word["bottom"])
                    if _intersects(rect, word_rect, margin=4.0):
                        collision = True
                        break
                if collision:
                    continue
                for image in page_info.get("images", []):
                    image_rect = (image["x0"], image["top"], image["x1"], image["bottom"])
                    image_area = max(0.0, image_rect[2] - image_rect[0]) * max(0.0, image_rect[3] - image_rect[1])
                    if image_area >= width * height * 0.80:
                        continue
                    if _intersects(rect, image_rect, margin=4.0):
                        collision = True
                        break
                if collision:
                    continue

                pad = max(4.0, 4.5 * page_scale)
                seal_side = min(block_h - 2 * pad, block_w * 0.18)
                stamp_w = block_w * 0.31
                gap = max(4.0, 5.0 * page_scale)
                tech_w = block_w - 2 * pad - seal_side - stamp_w - 2 * gap
                if tech_w < 78.0 * page_scale or seal_side < 36.0 * page_scale:
                    continue
                technician_box = (x0 + pad, top + pad, x0 + pad + tech_w, top + block_h - pad)
                stamp_x0 = technician_box[2] + gap
                stamp_box = (stamp_x0, top + pad, stamp_x0 + stamp_w, top + block_h - pad)
                seal_x0 = stamp_box[2] + gap
                seal_box = (seal_x0, top + (block_h - seal_side) / 2, seal_x0 + seal_side, top + (block_h + seal_side) / 2)
                return {
                    "block": rect,
                    "technician": technician_box,
                    "stamp": stamp_box,
                    "seal": seal_box,
                    "profile": profile["name"],
                    "width": block_w,
                    "height": block_h,
                }

    raise VerifiedBillError(
        "No safe blank area large enough for the complete verification block was found on the final Tax Invoice page. "
        "The invoice totals, notes, signatures and Gate Pass were left untouched; no PDF was generated."
    )


def _make_overlay_page(
    page_width: float,
    page_height: float,
    layout: dict[str, Any],
    seal_path: Path,
    technician_name: str,
    verified_at: datetime,
) -> bytes:
    if verified_at.tzinfo is None:
        verified_at = verified_at.replace(tzinfo=IST)
    verified_at = verified_at.astimezone(IST)

    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=(page_width, page_height), pageCompression=1)
    red = colors.HexColor("#B5122B")
    black = colors.HexColor("#171717")
    pale = colors.HexColor("#FFFFFF")

    block_x0, block_top, block_x1, block_bottom = layout["block"]
    base_y = page_height - block_bottom
    block_w = block_x1 - block_x0
    block_h = block_bottom - block_top
    # A white backing is drawn only after pixel analysis confirmed that this
    # complete rectangle is blank. It improves stamp legibility on faint scans.
    pdf.setFillColor(pale)
    pdf.setStrokeColor(colors.HexColor("#D6D6D6"))
    pdf.setLineWidth(0.45)
    pdf.roundRect(block_x0, base_y, block_w, block_h, 3, stroke=1, fill=1)

    # Technician details - font is reduced only as needed to fit the available
    # column, never by shrinking the original invoice page.
    tx0, _tt, tx1, _tb = layout["technician"]
    tech_x = tx0 + 1.5
    tech_w = max(1.0, tx1 - tx0 - 3.0)
    from reportlab.pdfbase.pdfmetrics import stringWidth

    tech_lines = [
        f"Verified By: {technician_name}",
        f"Date: {verified_at.strftime('%d-%m-%Y')}",
        f"Time: {verified_at.strftime('%I:%M %p')} IST",
    ]
    tech_font = min(7.0, max(5.0, block_h * 0.115))
    while tech_font > 4.6 and any(stringWidth(line, "Helvetica-Bold" if i == 0 else "Helvetica", tech_font) > tech_w for i, line in enumerate(tech_lines)):
        tech_font -= 0.2
    if any(stringWidth(line, "Helvetica-Bold" if i == 0 else "Helvetica", tech_font) > tech_w for i, line in enumerate(tech_lines)):
        raise VerifiedBillError("Technician details do not fit the available verification area. No stamp was applied.")
    line_gap = min(12.0, max(8.0, block_h * 0.20))
    start_y = base_y + block_h / 2 + line_gap
    pdf.setFillColor(black)
    for i, line in enumerate(tech_lines):
        pdf.setFont("Helvetica-Bold" if i == 0 else "Helvetica", tech_font)
        pdf.drawString(tech_x, start_y - i * line_gap, line)

    # VERIFIED stamp - the text and red outline remain legible at normal print size.
    sx0, stop, sx1, sbottom = layout["stamp"]
    stamp_x = sx0 + 1
    stamp_y = page_height - sbottom + 1
    stamp_w = sx1 - sx0 - 2
    stamp_h = sbottom - stop - 2
    pdf.setLineWidth(1.4 if block_h >= 52 else 1.0)
    pdf.setStrokeColor(red)
    pdf.roundRect(stamp_x, stamp_y, stamp_w, stamp_h, 4, stroke=1, fill=0)
    pdf.setFillColor(red)
    verified_font = min(10.5, max(7.5, stamp_h * 0.29))
    pdf.setFont("Helvetica-Bold", verified_font)
    pdf.drawCentredString(stamp_x + stamp_w / 2, stamp_y + stamp_h * 0.55, "VERIFIED")
    pdf.setFillColor(black)
    by_font = min(6.4, max(4.8, stamp_h * 0.17))
    pdf.setFont("Helvetica-Bold", by_font)
    pdf.drawCentredString(stamp_x + stamp_w / 2, stamp_y + stamp_h * 0.23, "SELVA MOTORS")

    # Corrected official seal, preserving aspect ratio.
    seal_x0, seal_top, seal_x1, seal_bottom = layout["seal"]
    with Image.open(seal_path) as source:
        seal_image = ImageOps.exif_transpose(source).convert("RGBA")
        seal_reader = ImageReader(seal_image)
        seal_w, seal_h = seal_image.size
    box_w, box_h = seal_x1 - seal_x0, seal_bottom - seal_top
    scale = min(box_w / max(seal_w, 1), box_h / max(seal_h, 1))
    draw_w, draw_h = seal_w * scale, seal_h * scale
    draw_x = seal_x0 + (box_w - draw_w) / 2
    draw_y = page_height - seal_bottom + (box_h - draw_h) / 2
    pdf.drawImage(seal_reader, draw_x, draw_y, width=draw_w, height=draw_h, mask="auto")

    pdf.save()
    return output.getvalue()

def _remove_bulk_sample_ink_markup(
    page: Any,
    page_height: float,
    *,
    is_known_layout_demo: bool = False,
) -> int:
    """Remove only known PRABASRI reference Ink markup, never ordinary signatures.

    The supplied PRABASRI reference contains 61 blue Ink annotations used to
    draw sample placement guides across the footer. Removal is allowed only when
    the caller matches the known reference filename AND invoice number. All
    annotations on ordinary uploads remain untouched and collision-checked.
    """
    if not is_known_layout_demo:
        return 0
    if NameObject is None or ArrayObject is None:
        return 0
    annots = page.get("/Annots")
    if not annots:
        return 0
    entries = list(annots.get_object() if hasattr(annots, "get_object") else annots)
    ink_entries = []
    lower_ink_entries = []
    for ref in entries:
        try:
            annot = ref.get_object() if hasattr(ref, "get_object") else ref
            if str(annot.get("/Subtype", "")) != "/Ink":
                continue
            ink_entries.append(ref)
            rect = annot.get("/Rect")
            if rect and len(rect) == 4:
                # PDF coordinates have a bottom-left origin.
                top_y = page_height - float(rect[3])
                if top_y >= page_height * 0.75:
                    lower_ink_entries.append(ref)
        except Exception:
            continue
    if len(ink_entries) < 50 or len(lower_ink_entries) / max(len(ink_entries), 1) < 0.80:
        return 0
    keep = []
    removed = 0
    for ref in entries:
        try:
            annot = ref.get_object() if hasattr(ref, "get_object") else ref
            subtype = str(annot.get("/Subtype", ""))
            parent = annot.get("/Parent")
            parent_obj = parent.get_object() if hasattr(parent, "get_object") else parent
            is_popup_for_removed_ink = (
                subtype == "/Popup"
                and parent_obj is not None
                and str(parent_obj.get("/Subtype", "")) == "/Ink"
            )
            if subtype == "/Ink" or is_popup_for_removed_ink:
                removed += 1
                continue
        except Exception:
            pass
        keep.append(ref)
    page[NameObject("/Annots")] = ArrayObject(keep)
    return removed


def _check_annotation_collisions(
    page: Any,
    page_height: float,
    layout: dict[str, tuple[float, float, float, float]],
) -> None:
    """Do not cover a legitimate signature/annotation in a proposed region."""
    annots = page.get("/Annots")
    if not annots:
        return
    entries = annots.get_object() if hasattr(annots, "get_object") else annots
    for ref in entries:
        try:
            annot = ref.get_object() if hasattr(ref, "get_object") else ref
            rect = annot.get("/Rect")
            if not rect or len(rect) != 4:
                continue
            x0, y0, x1, y1 = map(float, rect)
            annotation_box = (x0, page_height - y1, x1, page_height - y0)
            for name in ("block", "technician", "stamp", "seal"):
                target = layout.get(name)
                if target and _intersects(annotation_box, target, margin=1.0):
                    raise VerifiedBillError(
                        f"A handwritten mark/signature or PDF annotation occupies the safe {name} area. "
                        "No invoice content was covered."
                    )
        except VerifiedBillError:
            raise
        except Exception:
            continue


def _image_invoice_page(image_bytes: bytes) -> bytes:
    """Convert a source image into an A4 PDF page without cropping its image."""
    try:
        with Image.open(BytesIO(image_bytes)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.load()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise VerifiedBillError(f"Uploaded invoice image is damaged or unreadable: {exc}") from exc

    output = BytesIO()
    from reportlab.lib.pagesizes import A4
    page_w, page_h = A4
    pdf = canvas.Canvas(output, pagesize=A4, pageCompression=1)
    image_reader = ImageReader(image)
    img_w, img_h = image.size
    available_w, available_h = page_w - 32, page_h - 32
    scale = min(available_w / max(img_w, 1), available_h / max(img_h, 1))
    draw_w, draw_h = img_w * scale, img_h * scale
    pdf.drawImage(
        image_reader,
        (page_w - draw_w) / 2,
        (page_h - draw_h) / 2,
        width=draw_w,
        height=draw_h,
        preserveAspectRatio=True,
        anchor="c",
    )
    pdf.showPage()
    pdf.save()
    return output.getvalue()


def _page_boxes_are_standard(page: Any) -> tuple[float, float]:
    """Return page width/height; reject rotations and shifted crop boxes."""
    rotation = int(page.get("/Rotate", 0) or 0) % 360
    if rotation != 0:
        raise VerifiedBillError("Rotated invoice pages cannot be stamped safely. Save the PDF upright and upload again.")
    media = page.mediabox
    crop = page.cropbox
    if any(abs(float(a) - float(b)) > 0.5 for a, b in zip(media, crop)):
        raise VerifiedBillError("The invoice page has a shifted CropBox. No stamp was applied to avoid misalignment.")
    left, bottom = float(media.left), float(media.bottom)
    if abs(left) > 0.5 or abs(bottom) > 0.5:
        raise VerifiedBillError("The invoice page has a non-standard origin. No stamp was applied.")
    return float(media.width), float(media.height)


def _add_page_overlay(page: Any, overlay_bytes: bytes) -> None:
    overlay_reader = PdfReader(BytesIO(overlay_bytes), strict=False)
    if len(overlay_reader.pages) != 1:
        raise VerifiedBillError("Internal verification overlay is invalid.")
    # Use the positional-only call for compatibility with the project's
    # declared PyPDF2 dependency. Older PyPDF2 releases expose merge_page()
    # without the newer pypdf ``over`` keyword. Both PyPDF2 and pypdf default
    # to placing page2 over the original page, which is the required behavior.
    merge_method = getattr(page, "merge_page", None)
    if callable(merge_method):
        merge_method(overlay_reader.pages[0])
        return

    # Compatibility for very old PyPDF2 versions that only expose mergePage.
    legacy_merge_method = getattr(page, "mergePage", None)
    if callable(legacy_merge_method):  # pragma: no cover - old PyPDF2 only
        legacy_merge_method(overlay_reader.pages[0])
        return

    raise VerifiedBillError("The installed PDF library cannot merge verification overlays.")


def build_verified_bill_pdf(
    original_bytes: bytes,
    original_filename: str,
    technician_name: str,
    seal_path: str | Path,
    verified_at: datetime | None = None,
    return_metadata: bool = False,
) -> bytes | tuple[bytes, dict[str, Any]]:
    """Return the same invoice PDF with verification overlaid on its invoice page.

    All original pages and their order are retained. One invoice page is overlaid;
    unrelated Gate Pass/attachment pages are not stamped. No verification page is
    appended and no invoice data is reconstructed from OCR fields.
    """
    if not isinstance(original_bytes, (bytes, bytearray)) or not original_bytes:
        raise VerifiedBillError("The uploaded original invoice is empty.")
    technician_name = str(technician_name or "").strip()
    if not technician_name:
        raise VerifiedBillError("Authenticated technician name is missing. Verification was stopped.")
    seal = validate_official_seal(seal_path)
    if PdfReader is None or PdfWriter is None:
        raise VerifiedBillError(f"PDF support is unavailable: {_PDF_IMPORT_ERROR}")

    extension = Path(str(original_filename or "")).suffix.casefold()
    if extension == ".pdf":
        working_pdf_bytes = bytes(original_bytes)
    elif extension in {".jpg", ".jpeg", ".png"}:
        working_pdf_bytes = _image_invoice_page(bytes(original_bytes))
    else:
        raise VerifiedBillError("Unsupported invoice type. Upload PDF, JPG, JPEG or PNG.")

    try:
        try:
            reader = PdfReader(BytesIO(working_pdf_bytes), strict=False)
        except Exception as exc:
            raise VerifiedBillError(
                f"Uploaded PDF is damaged or unreadable: {type(exc).__name__}: {exc}"
            ) from exc
        if getattr(reader, "is_encrypted", False):
            raise VerifiedBillError("Encrypted invoice PDFs cannot be verified. Upload an unlocked PDF.")
        if not reader.pages:
            raise VerifiedBillError("The uploaded PDF contains no pages.")
        diagnostics = _load_pdf_diagnostics(working_pdf_bytes)
        if len(diagnostics) != len(reader.pages):
            raise VerifiedBillError("Invoice page inspection was incomplete. No stamp was applied.")
        invoice_index, selection_reason = _select_final_invoice_page(diagnostics)
        page = reader.pages[invoice_index]
        page_width, page_height = _page_boxes_are_standard(page)
        page_info = diagnostics[invoice_index]
        if abs(page_width - page_info["width"]) > 1.5 or abs(page_height - page_info["height"]) > 1.5:
            raise VerifiedBillError("Invoice page geometry could not be matched reliably. No stamp was applied.")
        # The PRABASRI reference carries 61 blue Ink annotations drawn as sample
        # placement guides. Remove them only for that known filename and exact
        # invoice number; ordinary technician/customer annotations stay intact.
        normalized_filename = re.sub(r"[^A-Z0-9]+", " ", Path(str(original_filename or "")).stem.upper()).strip()
        normalized_invoice_text = _normalize_page_text(page_info.get("text", ""))
        is_known_layout_demo = (
            normalized_filename in {"PRABASRI", "PRABASRI 1"}
            and "67381CL26V1672" in normalized_invoice_text
        )
        _remove_bulk_sample_ink_markup(page, page_height, is_known_layout_demo=is_known_layout_demo)
        layout = _verification_layout(page_info, working_pdf_bytes)
        # After the sample-only dense Ink set is removed, all remaining
        # annotations (including any non-Ink annotations) still block overlap.
        _check_annotation_collisions(page, page_height, layout)
        timestamp = verified_at or datetime.now(IST)
        overlay_bytes = _make_overlay_page(
            page_width,
            page_height,
            layout,
            seal,
            technician_name,
            timestamp,
        )

        _add_page_overlay(page, overlay_bytes)

        writer = PdfWriter()
        for source_page in reader.pages:
            writer.add_page(source_page)
        output = BytesIO()
        writer.write(output)
        generated = output.getvalue()
        check = PdfReader(BytesIO(generated), strict=False)
        if len(check.pages) != len(reader.pages):
            raise VerifiedBillError("Verified invoice page count changed unexpectedly.")
        if not generated.startswith(b"%PDF"):
            raise VerifiedBillError("Generated verified invoice is not a valid PDF.")
        # Validate the selected page contains the stamp while the document page
        # count remains exactly the same. The untouched pages are not reselected.
        stamped_text = check.pages[invoice_index].extract_text() or ""
        if "VERIFIED" not in stamped_text or "SELVA MOTORS" not in stamped_text or technician_name not in stamped_text:
            raise VerifiedBillError("Verification overlay text could not be confirmed on the selected final PDF page.")
        metadata = {
            "page_count": len(reader.pages),
            "target_page": invoice_index + 1,
            "target_page_index": invoice_index,
            "layout_profile": layout.get("profile", "unknown"),
            "layout_rect": layout.get("block"),
            "technician_rect": layout.get("technician"),
            "stamp_rect": layout.get("stamp"),
            "seal_rect": layout.get("seal"),
            "selection_reason": selection_reason,
        }
        return (generated, metadata) if return_metadata else generated
    except VerifiedBillError:
        raise
    except Exception as exc:
        raise VerifiedBillError(f"Verified invoice PDF generation failed: {type(exc).__name__}: {exc}") from exc


def safe_verified_bill_filename(original_filename: str) -> str:
    stem = Path(str(original_filename or "invoice")).stem
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_") or "invoice"
    return f"SELVA_MOTORS_VERIFIED_INVOICE_{stem}.pdf"


__all__ = [
    "IST",
    "CORRECTED_SEAL_PHONE",
    "VERIFIED_INVOICE_LAYOUT_VERSION",
    "VerifiedBillError",
    "SealAssetMissingError",
    "authenticated_technician",
    "seal_asset_sha256",
    "validate_official_seal",
    "find_official_seal",
    "build_verified_bill_pdf",
    "safe_verified_bill_filename",
    "_select_final_invoice_page",
]
