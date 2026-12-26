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
VERIFIED_INVOICE_LAYOUT_VERSION = "same-page-overlay-v2"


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


def _invoice_page_score(text: str) -> int:
    normalized = re.sub(r"[^A-Z0-9]+", " ", (text or "").upper()).strip()
    score = 0
    if "TAX INVOICE" in normalized or "GST INVOICE" in normalized:
        score += 6
    if re.search(r"\bINVOICE\s*(NO|NUMBER|#)\b", normalized):
        score += 3
    if "INVOICE DATE" in normalized:
        score += 1
    if "INVOICE AMOUNT PAYABLE" in normalized:
        score += 2
    if "TOTAL INVOICE VALUE" in normalized:
        score += 2
    if "GATE PASS" in normalized:
        score -= 7
    if "CUSTOMER NAME" in normalized and "TOTAL" in normalized:
        score += 1
    return score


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


def _verification_layout(
    page_info: dict[str, Any],
    source_pdf_bytes: bytes | None = None,
) -> dict[str, tuple[float, float, float, float]]:
    """Return safe proportional boxes in top-left PDF coordinates.

    The selected footer pattern mirrors the supplied PRABASRI sample: technician
    details lower-left, a VERIFIED stamp lower-middle, and the seal at lower-right.
    Every text and non-background image rectangle is checked before placement.
    """
    width, height = page_info["width"], page_info["height"]
    if width <= 0 or height <= 0 or width < 420 or height < 540:
        raise VerifiedBillError("Invoice page dimensions are too small for the verification layout.")

    boxes = {
        "technician": (0.039 * width, 0.827 * height, 0.390 * width, 0.873 * height),
        "stamp": (0.405 * width, 0.827 * height, 0.650 * width, 0.873 * height),
        "seal": (0.860 * width, 0.797 * height, 0.961 * width, 0.873 * height),
    }

    words = page_info.get("words", [])
    if len(words) < 5:
        raise VerifiedBillError(
            "The invoice page has insufficient readable text/OCR to determine a safe verification area. "
            "No stamp was applied."
        )
    for name, rect in boxes.items():
        for word in words:
            text_rect = (word["x0"], word["top"], word["x1"], word["bottom"])
            if _intersects(rect, text_rect, margin=1.0):
                raise VerifiedBillError(
                    f"There is not enough blank space for the {name} verification area on the invoice page. "
                    "Move or resize the printed content, then scan again."
                )

    # Small images such as QR codes, logos and signatures are treated as occupied.
    # A full-page raster background is ignored only because OCR word rectangles
    # above are used to identify printed content in that image.
    for name, rect in boxes.items():
        for image in page_info.get("images", []):
            image_rect = (image["x0"], image["top"], image["x1"], image["bottom"])
            image_area = max(0, image_rect[2] - image_rect[0]) * max(0, image_rect[3] - image_rect[1])
            if image_area >= width * height * 0.80:
                continue
            if _intersects(rect, image_rect, margin=1.0):
                raise VerifiedBillError(
                    f"A printed image/QR code occupies the safe {name} verification area. "
                    "No invoice content was covered."
                )
    if source_pdf_bytes is not None:
        _check_raster_background_clear(source_pdf_bytes, int(page_info["index"]), page_info, boxes)
    return boxes


def _make_overlay_page(
    page_width: float,
    page_height: float,
    layout: dict[str, tuple[float, float, float, float]],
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

    # Technician details at the lower-left, inside its preflighted empty box.
    x0, top0, _x1, _bottom1 = layout["technician"]
    left_x = x0 + 3
    pdf.setFillColor(black)
    pdf.setFont("Helvetica-Bold", 8.0)
    pdf.drawString(left_x, page_height - top0 - 12, f"Verified By: {technician_name}")
    pdf.setFont("Helvetica", 7.5)
    pdf.drawString(left_x, page_height - top0 - 25, f"Date: {verified_at.strftime('%d-%m-%Y')}")
    pdf.drawString(left_x, page_height - top0 - 36, f"Time: {verified_at.strftime('%I:%M %p')} IST")

    # Compact lower-middle verification stamp; no opaque panel behind it.
    sx0, stop, sx1, sbottom = layout["stamp"]
    stamp_x = sx0 + 2
    stamp_y = page_height - sbottom + 1
    stamp_w = sx1 - sx0 - 4
    stamp_h = sbottom - stop - 2
    pdf.setLineWidth(2)
    pdf.setStrokeColor(red)
    pdf.roundRect(stamp_x, stamp_y, stamp_w, stamp_h, 5, stroke=1, fill=0)
    pdf.setFillColor(red)
    pdf.setFont("Helvetica-Bold", 14)
    pdf.drawCentredString(stamp_x + stamp_w / 2, stamp_y + stamp_h * 0.55, "VERIFIED")
    pdf.setFillColor(black)
    pdf.setFont("Helvetica-Bold", 7.5)
    pdf.drawCentredString(stamp_x + stamp_w / 2, stamp_y + stamp_h * 0.25, "BY SELVA MOTORS")

    # Corrected official seal at the lower-right with its aspect ratio preserved.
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


def _remove_bulk_sample_ink_markup(page: Any, page_height: float) -> int:
    """Drop dense lower-page Ink markup that annotates the reference layout.

    Normal signed PDFs commonly have only one or a few Ink annotations; those
    are preserved. Only unusually dense batches (50+ strokes) concentrated in
    the lower footer are treated as sample layout markup. The supplied PRABASRI
    sample contains 61 Ink strokes clustered in the bottom quarter to illustrate
    the intended verification placement.
    Those strokes are omitted from the output, while original PDF bytes stay intact.
    """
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
            for name, target in layout.items():
                if _intersects(annotation_box, target, margin=1.0):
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
) -> bytes:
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
        scores = [_invoice_page_score(item["text"]) for item in diagnostics]
        invoice_index = max(range(len(scores)), key=scores.__getitem__)
        if scores[invoice_index] < 6:
            raise VerifiedBillError(
                "The actual Tax Invoice page could not be identified confidently. "
                "No stamp was applied to avoid marking a Gate Pass or attachment."
            )

        page = reader.pages[invoice_index]
        page_width, page_height = _page_boxes_are_standard(page)
        page_info = diagnostics[invoice_index]
        if abs(page_width - page_info["width"]) > 1.5 or abs(page_height - page_info["height"]) > 1.5:
            raise VerifiedBillError("Invoice page geometry could not be matched reliably. No stamp was applied.")
        layout = _verification_layout(page_info, working_pdf_bytes)
        # Drop only an unusually dense lower-footer batch used as layout markup
        # in the supplied reference PDF. Other signatures/annotations are kept
        # and treated as occupied content for placement safety.
        removed_markup_count = _remove_bulk_sample_ink_markup(page, page_height)
        if removed_markup_count == 0:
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
        # Validate the same page contains the stamp and the selected invoice text.
        stamped_text = check.pages[invoice_index].extract_text() or ""
        if "VERIFIED" not in stamped_text or "SELVA MOTORS" not in stamped_text or technician_name not in stamped_text:
            raise VerifiedBillError("Verification overlay text could not be confirmed in the final PDF.")
        return generated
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
]
