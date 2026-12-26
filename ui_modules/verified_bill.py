"""Separate, append-only SELVA MOTORS verified-bill PDF generation.

The uploaded invoice is never rewritten. PDF pages are copied unchanged and a
separate verification page is appended. Raster invoices are placed intact on
an A4 page, followed by the same verification page.
"""
from __future__ import annotations

from datetime import datetime
from io import BytesIO
from hashlib import sha256
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps, UnidentifiedImageError
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

try:  # pypdf is the maintained package; support legacy deployments too.
    from pypdf import PdfReader, PdfWriter
except Exception:  # pragma: no cover - legacy fallback
    try:
        from PyPDF2 import PdfReader, PdfWriter  # type: ignore
    except Exception as exc:  # pragma: no cover
        PdfReader = PdfWriter = None  # type: ignore[assignment,misc]
        _PDF_IMPORT_ERROR = exc
    else:
        _PDF_IMPORT_ERROR = None
else:
    _PDF_IMPORT_ERROR = None

IST = ZoneInfo("Asia/Kolkata")
CORRECTED_SEAL_FILENAME = "selva_motors_seal.png"
CORRECTED_SEAL_PHONE = "9842538709"
# Pin the approved asset so an old environment override, alternate file or stale
# copy cannot silently be used for a new Verified Bill.
CORRECTED_SEAL_SHA256 = "d332f17f0cfb07a2d42b42fee8d1084c5f71afbaf232f85f31a7eb3c3728c9e3"


class VerifiedBillError(RuntimeError):
    """Expected, user-displayable Verified Bill generation error."""


class SealAssetMissingError(VerifiedBillError):
    """The official SELVA MOTORS seal asset is not installed."""


def authenticated_technician(session_state: Any) -> tuple[str, str]:
    """Return (user_id, employee_name) only for a complete login identity."""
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
    """Return the digest of the seal asset currently present on disk."""
    path = Path(seal_path)
    try:
        return sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise SealAssetMissingError(f"Corrected SELVA MOTORS seal cannot be read: {path}") from exc


def validate_official_seal(seal_path: str | Path) -> Path:
    """Accept only the exact approved seal artwork carrying the corrected number."""
    path = Path(seal_path).resolve()
    if not path.is_file() or path.stat().st_size <= 0:
        raise SealAssetMissingError(f"Corrected SELVA MOTORS seal image is missing: {path}")
    actual_digest = seal_asset_sha256(path)
    if actual_digest != CORRECTED_SEAL_SHA256:
        raise SealAssetMissingError(
            "The SELVA MOTORS seal failed integrity validation. The approved seal must "
            f"display exactly {CORRECTED_SEAL_PHONE}; the Verified Bill was not generated."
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
            f"Corrected SELVA MOTORS seal image is unavailable or invalid at "
            f"'{expected.relative_to(root).as_posix()}'. It must display exactly "
            f"{CORRECTED_SEAL_PHONE}. Old seal paths and environment overrides are disabled. "
            "The Verified Bill was not generated."
        ) from exc


def _verification_page(seal_path: Path, technician_name: str, verified_at: datetime) -> bytes:
    if verified_at.tzinfo is None:
        verified_at = verified_at.replace(tzinfo=IST)
    verified_at = verified_at.astimezone(IST)
    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=A4, pageCompression=1)
    width, height = A4
    margin = 42

    # Clean Hero-inspired verification page, kept separate from invoice pages.
    pdf.setFillColor(colors.HexColor("#B5122B"))
    pdf.rect(0, height - 18, width, 18, fill=1, stroke=0)
    pdf.setFillColor(colors.HexColor("#171717"))
    pdf.setFont("Helvetica-Bold", 22)
    pdf.drawCentredString(width / 2, height - 76, "SELVA MOTORS")
    pdf.setFillColor(colors.HexColor("#555555"))
    pdf.setFont("Helvetica", 10)
    pdf.drawCentredString(width / 2, height - 96, "INVOICE VERIFICATION CERTIFICATE")

    panel_y = height - 385
    panel_h = 235
    pdf.setStrokeColor(colors.HexColor("#B5122B"))
    pdf.setLineWidth(1.8)
    pdf.roundRect(margin, panel_y, width - 2 * margin, panel_h, 14, fill=0, stroke=1)

    # The official seal is placed without changing its aspect ratio.
    with Image.open(seal_path) as seal_image:
        seal_image = ImageOps.exif_transpose(seal_image).convert("RGBA")
        seal_reader = ImageReader(seal_image)
        seal_w, seal_h = seal_image.size
    max_w, max_h = 132, 132
    scale = min(max_w / max(seal_w, 1), max_h / max(seal_h, 1))
    draw_w, draw_h = seal_w * scale, seal_h * scale
    pdf.drawImage(
        seal_reader,
        width - margin - 24 - draw_w,
        panel_y + (panel_h - draw_h) / 2,
        width=draw_w,
        height=draw_h,
        mask="auto",
    )

    # Stamp-style red/black mark, clearly separated from the seal artwork.
    stamp_cx = margin + 120
    stamp_cy = panel_y + 145
    pdf.setStrokeColor(colors.HexColor("#B5122B"))
    pdf.setLineWidth(4)
    pdf.circle(stamp_cx, stamp_cy, 73, fill=0, stroke=1)
    pdf.setLineWidth(1.2)
    pdf.circle(stamp_cx, stamp_cy, 65, fill=0, stroke=1)
    pdf.setFillColor(colors.HexColor("#B5122B"))
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawCentredString(stamp_cx, stamp_cy + 5, "VERIFIED")
    pdf.setFillColor(colors.HexColor("#171717"))
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawCentredString(stamp_cx, stamp_cy - 13, "SELVA MOTORS")

    pdf.setFillColor(colors.HexColor("#171717"))
    pdf.setFont("Helvetica-Bold", 13)
    pdf.drawString(margin + 28, panel_y + 42, "VERIFIED BY SELVA MOTORS")

    # Fit the complete authenticated employee name without truncating it.
    from reportlab.pdfbase.pdfmetrics import stringWidth
    name_line = f"Technician: {technician_name}"
    name_font_size = 11
    name_available_width = width - 2 * margin - 56
    while name_font_size > 7 and stringWidth(name_line, "Helvetica", name_font_size) > name_available_width:
        name_font_size -= 0.5
    pdf.setFont("Helvetica", name_font_size)
    pdf.drawString(margin + 28, panel_y + 21, name_line)

    pdf.setFillColor(colors.HexColor("#171717"))
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawString(margin, height - 445, "Verification Details")
    pdf.setStrokeColor(colors.HexColor("#D1D5DB"))
    pdf.line(margin, height - 454, width - margin, height - 454)
    detail_name = f"Verified By: {technician_name}"
    detail_font_size = 11
    while detail_font_size > 7 and stringWidth(detail_name, "Helvetica", detail_font_size) > width - 2 * margin:
        detail_font_size -= 0.5
    pdf.setFont("Helvetica", detail_font_size)
    pdf.drawString(margin, height - 481, detail_name)
    pdf.setFont("Helvetica", 11)
    pdf.drawString(margin, height - 505, f"Verification Date: {verified_at.strftime('%d-%m-%Y')}")
    pdf.drawString(margin, height - 529, f"Verification Time (IST): {verified_at.strftime('%I:%M:%S %p')} IST")

    pdf.setFillColor(colors.HexColor("#6B7280"))
    pdf.setFont("Helvetica", 8)
    pdf.drawCentredString(width / 2, 34, "SELVA MOTORS | VERIFIED BILL")
    pdf.setFillColor(colors.HexColor("#B5122B"))
    pdf.rect(0, 0, width, 5, fill=1, stroke=0)
    pdf.showPage()
    pdf.save()
    return output.getvalue()


def _image_invoice_page(image_bytes: bytes) -> bytes:
    try:
        with Image.open(BytesIO(image_bytes)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            image.load()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise VerifiedBillError(f"Uploaded invoice image is damaged or unreadable: {exc}") from exc

    output = BytesIO()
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


def build_verified_bill_pdf(
    original_bytes: bytes,
    original_filename: str,
    technician_name: str,
    seal_path: str | Path,
    verified_at: datetime | None = None,
) -> bytes:
    """Return a separate PDF with original invoice pages preserved + seal page."""
    if not isinstance(original_bytes, (bytes, bytearray)) or not original_bytes:
        raise VerifiedBillError("The uploaded original invoice is empty.")
    technician_name = str(technician_name or "").strip()
    if not technician_name:
        raise VerifiedBillError("Authenticated technician name is missing. The Verified Bill was not generated.")
    seal = validate_official_seal(seal_path)
    if PdfReader is None or PdfWriter is None:
        raise VerifiedBillError(f"PDF support is unavailable: {_PDF_IMPORT_ERROR}")

    file_extension = Path(str(original_filename or "")).suffix.casefold()
    if file_extension == ".pdf":
        original_pdf_bytes = bytes(original_bytes)
        try:
            reader = PdfReader(BytesIO(original_pdf_bytes), strict=False)
            if getattr(reader, "is_encrypted", False):
                raise VerifiedBillError("Encrypted invoice PDFs cannot be verified. Upload an unlocked PDF.")
            if not reader.pages:
                raise VerifiedBillError("The uploaded PDF contains no pages.")
            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
        except VerifiedBillError:
            raise
        except Exception as exc:
            raise VerifiedBillError(f"Uploaded PDF is damaged or unreadable: {type(exc).__name__}: {exc}") from exc
    elif file_extension in {".jpg", ".jpeg", ".png"}:
        original_pdf_bytes = _image_invoice_page(bytes(original_bytes))
        try:
            reader = PdfReader(BytesIO(original_pdf_bytes), strict=False)
            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
        except Exception as exc:
            raise VerifiedBillError(f"Unable to convert the uploaded image into PDF: {exc}") from exc
    else:
        raise VerifiedBillError("Unsupported invoice type. Upload PDF, JPG, JPEG or PNG.")

    timestamp = verified_at or datetime.now(IST)
    try:
        verification_bytes = _verification_page(seal, technician_name, timestamp)
        verification_reader = PdfReader(BytesIO(verification_bytes), strict=False)
        if len(verification_reader.pages) != 1:
            raise VerifiedBillError("Verification page validation failed.")
        writer.add_page(verification_reader.pages[0])
        output = BytesIO()
        writer.write(output)
        generated = output.getvalue()
        # Re-open the final bytes before making them available to the UI.
        check = PdfReader(BytesIO(generated), strict=False)
        if len(check.pages) != len(reader.pages) + 1:
            raise VerifiedBillError("Generated Verified Bill failed page-count validation.")
        if not generated.startswith(b"%PDF"):
            raise VerifiedBillError("Generated Verified Bill is not a valid PDF.")
        return generated
    except VerifiedBillError:
        raise
    except Exception as exc:
        raise VerifiedBillError(f"Verified Bill PDF generation failed: {type(exc).__name__}: {exc}") from exc


def safe_verified_bill_filename(original_filename: str) -> str:
    stem = Path(str(original_filename or "invoice")).stem
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_") or "invoice"
    return f"SELVA_MOTORS_VERIFIED_BILL_{stem}.pdf"
