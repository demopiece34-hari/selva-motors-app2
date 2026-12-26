from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import shutil

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFont
import pytesseract
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from pdf2image import convert_from_bytes
from pypdf import PdfReader, PdfWriter

from ui_modules.verified_bill import (
    IST,
    VERIFIED_INVOICE_LAYOUT_VERSION,
    SealAssetMissingError,
    VerifiedBillError,
    authenticated_technician,
    build_verified_bill_pdf,
    _add_page_overlay,
    find_official_seal,
    safe_verified_bill_filename,
    seal_asset_sha256,
    validate_official_seal,
)


@pytest.fixture()
def seal_asset(tmp_path):
    source = Path(__file__).resolve().parents[1] / "assets" / "selva_motors_seal.png"
    path = tmp_path / "selva_motors_seal.png"
    shutil.copy2(source, path)
    return validate_official_seal(path)


def test_corrected_seal_asset_displays_exact_phone_number_and_not_old_number():
    seal_path = find_official_seal(Path(__file__).resolve().parents[1])
    assert seal_asset_sha256(seal_path) == "d332f17f0cfb07a2d42b42fee8d1084c5f71afbaf232f85f31a7eb3c3728c9e3"
    with Image.open(seal_path) as source:
        rgba = source.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        background.alpha_composite(rgba)
        width, height = background.size
        number_crop = background.crop((int(width * 0.22), int(height * 0.42), int(width * 0.80), int(height * 0.61)))
        number_crop = number_crop.convert("RGB").resize((1600, 500))
    recognized = pytesseract.image_to_string(number_crop, config="--psm 7 -c tessedit_char_whitelist=0123456789")
    digits = "".join(re.findall(r"\d", recognized))
    assert digits == "9842538709"
    assert digits != "9842938709"


def _font(size=34):
    for candidate in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"):
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size=size)
    return ImageFont.load_default()


def make_invoice_pdf(*pages_text):
    """Digital-text invoice pages with a lower footer strip available for overlay."""
    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=(612, 792))
    for page_text in pages_text:
        pdf.setFont("Helvetica-Bold", 16)
        if "GATE PASS" in page_text.upper():
            pdf.drawString(40, 750, "SELVA MOTORS")
            pdf.drawCentredString(306, 710, "GATE PASS")
            pdf.setFont("Helvetica", 10)
            pdf.drawString(40, 675, "Invoice No: 67381CL26V1672")
            pdf.drawString(40, 660, "Vehicle Reg No: TN51BB5056")
            pdf.drawString(40, 645, "VIN: MBLHAW478T6L06455")
            pdf.drawString(40, 620, "Received above detailed vehicle in good condition.")
        else:
            pdf.drawString(40, 750, "SELVA MOTORS")
            pdf.drawCentredString(306, 710, "TAX INVOICE")
            pdf.setFont("Helvetica", 10)
            pdf.drawString(40, 675, "Invoice No: 67381CL26V1672")
            pdf.drawString(40, 660, "Invoice Date: 26-12-2026")
            pdf.drawString(40, 645, "Customer Name: PRABASRI")
            pdf.drawString(40, 620, "Vehicle Reg No: TN51BB5056")
            pdf.drawString(40, 300, "Total Invoice Value: 895.00")
            pdf.drawString(40, 145, "Tax Payable under Reverse Charge-No")
            pdf.drawString(408, 145, "For SELVA MOTORS")
            pdf.drawString(417, 112, "Authorised Signatory")
            pdf.drawString(29, 85, "Note:")
            pdf.drawString(29, 76, "Computer generated invoice")
            pdf.drawString(424, 30, "Customer Signature")
        pdf.setFont("Helvetica", 12)
        pdf.drawString(50, 500, page_text)
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def make_invoice_image():
    image = Image.new("RGB", (1836, 2376), "white")
    draw = ImageDraw.Draw(image)
    title = _font(58)
    body = _font(34)
    draw.text((90, 90), "SELVA MOTORS", fill="black", font=title)
    draw.text((90, 190), "TAX INVOICE", fill="black", font=title)
    draw.text((90, 300), "Invoice No: 67381CL26V1672", fill="black", font=body)
    draw.text((90, 365), "Invoice Date: 26-12-2026", fill="black", font=body)
    draw.text((90, 430), "Customer Name: PRABASRI", fill="black", font=body)
    draw.text((90, 500), "Total Invoice Value: 895.00", fill="black", font=body)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_authenticated_technician_requires_login_and_full_identity():
    assert authenticated_technician({
        "logged_in": True,
        "user_id": "TECH-01",
        "employee_name": "Mohan",
        "role": "Technician",
    }) == ("TECH-01", "Mohan")
    with pytest.raises(VerifiedBillError, match="identity is unavailable"):
        authenticated_technician({"logged_in": False, "user_id": "TECH-01", "employee_name": "Mohan", "role": "Technician"})
    with pytest.raises(VerifiedBillError, match="identity is unavailable"):
        authenticated_technician({"logged_in": True, "user_id": "TECH-01", "employee_name": "", "role": "Technician"})



def test_overlay_merge_compatibility_with_pyPDF2_without_over_keyword(monkeypatch):
    """Older PyPDF2 merge_page(page2) signatures must remain supported."""
    from types import SimpleNamespace
    import ui_modules.verified_bill as verified_bill_module

    overlay_page = object()
    class OverlayReader:
        pages = [overlay_page]

    class LegacyCompatiblePage:
        def __init__(self):
            self.merged = None

        # Deliberately has no `over` keyword, matching the reported runtime.
        def merge_page(self, page2):
            self.merged = page2

    monkeypatch.setattr(verified_bill_module, "PdfReader", lambda *_args, **_kwargs: OverlayReader())
    page = LegacyCompatiblePage()
    _add_page_overlay(page, b"overlay-pdf-bytes")
    assert page.merged is overlay_page


def test_pdf_overlays_first_invoice_page_without_appending_or_rebuilding(seal_asset):
    original = make_invoice_pdf("ORIGINAL TAX INVOICE PAGE", "GATE PASS PAGE")
    original_hash = sha256(original).hexdigest()
    original_reader = PdfReader(BytesIO(original))
    original_texts = [page.extract_text() for page in original_reader.pages]
    verified_at = datetime(2026, 12, 26, 8, 0, 0, tzinfo=timezone.utc)

    generated = build_verified_bill_pdf(original, "invoice.pdf", "Mohan", seal_asset, verified_at=verified_at)
    generated_reader = PdfReader(BytesIO(generated))

    assert len(generated_reader.pages) == len(original_reader.pages) == 2
    page1_text = generated_reader.pages[0].extract_text()
    assert "TAX INVOICE" in page1_text
    assert "Invoice No: 67381CL26V1672" in page1_text
    assert "Total Invoice Value: 895.00" in page1_text
    assert "VERIFIED" in page1_text
    assert "SELVA MOTORS" in page1_text
    assert "Verified By: Mohan" in page1_text
    assert "26-12-2026" in page1_text
    # 08:00 UTC = 01:30 PM IST.
    assert "01:30 PM IST" in page1_text
    assert "VERIFIED" not in (generated_reader.pages[1].extract_text() or "")
    assert generated_reader.pages[1].extract_text() == original_texts[1]
    assert generated_reader.pages[0].mediabox == original_reader.pages[0].mediabox
    assert sha256(original).hexdigest() == original_hash

    # The seal is an image XObject on the original invoice page.
    xobjects = generated_reader.pages[0]["/Resources"]["/XObject"].get_object()
    assert any(obj.get_object().get("/Subtype") == "/Image" for obj in xobjects.values())

    # Original page 2 is pixel-identical; page 1 differs only by the new overlay.
    original_p2 = convert_from_bytes(original, dpi=90, first_page=2, last_page=2)[0].convert("RGB")
    verified_p2 = convert_from_bytes(generated, dpi=90, first_page=2, last_page=2)[0].convert("RGB")
    assert ImageChops.difference(original_p2, verified_p2).getbbox() is None


def test_two_page_tax_invoice_gate_pass_sample_layout(seal_asset):
    original = make_invoice_pdf("ORIGINAL TAX INVOICE PAGE", "GATE PASS PAGE")
    original_hash = sha256(original).hexdigest()
    original_reader = PdfReader(BytesIO(original))
    generated = build_verified_bill_pdf(
        original,
        "invoice.pdf",
        "Mohan",
        seal_asset,
        verified_at=datetime(2026, 12, 26, 7, 15, 0, tzinfo=timezone.utc),
    )
    result = PdfReader(BytesIO(generated))
    assert len(original_reader.pages) == len(result.pages) == 2
    first_text = result.pages[0].extract_text() or ""
    assert "VERIFIED" in first_text and "Mohan" in first_text
    assert "Invoice No: 67381CL26V1672" in first_text
    assert "Total Invoice Value: 895.00" in first_text
    assert "12:45 PM IST" in first_text
    assert "GATE PASS" in (result.pages[1].extract_text() or "")
    assert "VERIFIED" not in (result.pages[1].extract_text() or "")
    assert result.pages[1].extract_text() == original_reader.pages[1].extract_text()
    assert sha256(original).hexdigest() == original_hash

    original_p2 = convert_from_bytes(original, dpi=90, first_page=2, last_page=2)[0].convert("RGB")
    verified_p2 = convert_from_bytes(generated, dpi=90, first_page=2, last_page=2)[0].convert("RGB")
    assert ImageChops.difference(original_p2, verified_p2).getbbox() is None


def test_dense_footer_ink_markup_is_removed_but_invoice_text_is_preserved(seal_asset):
    from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject

    base = PdfReader(BytesIO(make_invoice_pdf("TAX INVOICE")))
    page = base.pages[0]
    ink_annots = ArrayObject()
    for index in range(61):
        annot = DictionaryObject()
        annot.update({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Ink"),
            NameObject("/Rect"): ArrayObject([
                FloatObject(160 + index), FloatObject(90),
                FloatObject(162 + index), FloatObject(110),
            ]),
            NameObject("/InkList"): ArrayObject([
                ArrayObject([FloatObject(160 + index), FloatObject(90), FloatObject(162 + index), FloatObject(110)])
            ]),
        })
        ink_annots.append(annot)
    page[NameObject("/Annots")] = ink_annots
    source_writer = PdfWriter()
    source_writer.add_page(page)
    source_buffer = BytesIO()
    source_writer.write(source_buffer)
    original = source_buffer.getvalue()

    generated = build_verified_bill_pdf(original, "PRABASRI.PDF", "Mohan", seal_asset)
    result_page = PdfReader(BytesIO(generated)).pages[0]
    assert "VERIFIED" in (result_page.extract_text() or "")
    assert "Total Invoice Value: 895.00" in (result_page.extract_text() or "")
    assert len(result_page.get("/Annots", [])) == 0


def test_single_legitimate_ink_signature_is_preserved_when_outside_overlay(seal_asset):
    from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject

    base = PdfReader(BytesIO(make_invoice_pdf("TAX INVOICE")))
    page = base.pages[0]
    annot = DictionaryObject()
    annot.update({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Ink"),
        NameObject("/Rect"): ArrayObject([
            FloatObject(100), FloatObject(500), FloatObject(140), FloatObject(520),
        ]),
        NameObject("/InkList"): ArrayObject([
            ArrayObject([FloatObject(100), FloatObject(500), FloatObject(140), FloatObject(520)])
        ]),
    })
    page[NameObject("/Annots")] = ArrayObject([annot])
    writer = PdfWriter()
    writer.add_page(page)
    source = BytesIO()
    writer.write(source)

    generated = build_verified_bill_pdf(source.getvalue(), "invoice.pdf", "Mohan", seal_asset)
    result_page = PdfReader(BytesIO(generated)).pages[0]
    assert len(result_page.get("/Annots", [])) == 1
    assert str(result_page["/Annots"][0].get_object().get("/Subtype")) == "/Ink"


def test_signature_annotation_inside_discovered_layout_blocks_overlay(seal_asset):
    from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject
    from ui_modules.verified_bill import _load_pdf_diagnostics, _verification_layout

    base = PdfReader(BytesIO(make_invoice_pdf("TAX INVOICE")))
    page = base.pages[0]
    source_writer = PdfWriter()
    source_writer.add_page(page)
    source = BytesIO()
    source_writer.write(source)
    original_bytes = source.getvalue()
    diagnostics = _load_pdf_diagnostics(original_bytes)
    layout = _verification_layout(diagnostics[0], original_bytes)
    x0, top, x1, bottom = layout["block"]
    page_height = float(page.mediabox.height)
    annot = DictionaryObject()
    annot.update({
        NameObject("/Type"): NameObject("/Annot"),
        NameObject("/Subtype"): NameObject("/Ink"),
        NameObject("/Rect"): ArrayObject([
            FloatObject(x0), FloatObject(page_height - bottom),
            FloatObject(x1), FloatObject(page_height - top),
        ]),
        NameObject("/InkList"): ArrayObject([
            ArrayObject([FloatObject(x0), FloatObject(page_height - bottom), FloatObject(x1), FloatObject(page_height - top)])
        ]),
    })
    page[NameObject("/Annots")] = ArrayObject([annot])
    writer = PdfWriter()
    writer.add_page(page)
    source_with_annotation = BytesIO()
    writer.write(source_with_annotation)

    with pytest.raises(VerifiedBillError, match="annotation occupies the safe"):
        build_verified_bill_pdf(source_with_annotation.getvalue(), "invoice.pdf", "Mohan", seal_asset)


def test_image_upload_converts_to_one_pdf_page_and_overlays_that_same_page(seal_asset):
    original_image = make_invoice_image()
    original_hash = sha256(original_image).hexdigest()
    generated = build_verified_bill_pdf(original_image, "invoice.png", "Vegadesh", seal_asset)
    reader = PdfReader(BytesIO(generated))
    assert len(reader.pages) == 1
    text = reader.pages[0].extract_text() or ""
    assert "VERIFIED" in text and "Vegadesh" in text
    assert "SELVA MOTORS" in text
    assert reader.pages[0].mediabox.width == pytest.approx(A4[0])
    assert reader.pages[0].mediabox.height == pytest.approx(A4[1])
    assert sha256(original_image).hexdigest() == original_hash


def test_missing_official_seal_blocks_generation_and_does_not_substitute_logo(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    Image.new("RGB", (40, 40), "red").save(assets / "hero_logo.png")
    Image.new("RGB", (40, 40), "white").save(assets / "selva_motors_jobcard.png.jpeg")
    with pytest.raises(SealAssetMissingError, match="Corrected SELVA MOTORS seal is unavailable or invalid"):
        find_official_seal(tmp_path)


def test_old_environment_override_cannot_select_an_alternate_seal(tmp_path, seal_asset, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    canonical = assets / "selva_motors_seal.png"
    shutil.copy2(seal_asset, canonical)
    stale = tmp_path / "old_seal.png"
    Image.new("RGB", (120, 120), "red").save(stale)
    monkeypatch.setenv("SELVA_MOTORS_SEAL_PATH", str(stale))
    assert find_official_seal(tmp_path) == canonical.resolve()
    assert seal_asset_sha256(find_official_seal(tmp_path)) == seal_asset_sha256(seal_asset)


def test_collision_in_footer_rejects_overlay_instead_of_covering_invoice(seal_asset):
    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=(612, 792))
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(40, 750, "TAX INVOICE SELVA MOTORS")
    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, 675, "Invoice No: 123")
    pdf.drawString(40, 620, "Total Invoice Value: 895.00")
    # Dense, visible lower-page content leaves no safe verification rectangle.
    pdf.setFont("Helvetica", 7)
    for y in range(450, 0, -8):
        pdf.drawString(16, y, "IMPORTANT ORIGINAL INVOICE CONTENT - DO NOT COVER " * 4)
    pdf.save()
    with pytest.raises(VerifiedBillError, match="No safe blank area"):
        build_verified_bill_pdf(output.getvalue(), "collision.pdf", "Mohan", seal_asset)


def test_damaged_pdf_is_rejected(seal_asset):
    with pytest.raises(VerifiedBillError, match="Unable to inspect invoice PDF layout|damaged or unreadable"):
        build_verified_bill_pdf(b"not a real pdf", "broken.pdf", "Mohan", seal_asset)


def test_unknown_file_type_is_rejected(seal_asset):
    with pytest.raises(VerifiedBillError, match="Unsupported invoice type"):
        build_verified_bill_pdf(b"bytes", "invoice.docx", "Mohan", seal_asset)


def test_empty_input_and_missing_technician_are_rejected(seal_asset):
    with pytest.raises(VerifiedBillError, match="empty"):
        build_verified_bill_pdf(b"", "invoice.pdf", "Mohan", seal_asset)
    with pytest.raises(VerifiedBillError, match="technician name is missing"):
        build_verified_bill_pdf(make_invoice_pdf("ORIGINAL"), "invoice.pdf", "", seal_asset)


def test_page_without_confident_invoice_detection_is_rejected(seal_asset):
    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=(612, 792))
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(40, 750, "GATE PASS")
    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, 710, "Invoice No: 123")
    pdf.drawString(40, 680, "Vehicle Reg No: TN51BB5056")
    pdf.showPage()
    pdf.save()
    with pytest.raises(VerifiedBillError, match="could not be identified confidently"):
        build_verified_bill_pdf(output.getvalue(), "gate_pass.pdf", "Mohan", seal_asset)



def make_three_page_continuation_invoice(page_size=(612, 792)):
    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=page_size)
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(40, page_size[1] - 42, "SELVA MOTORS TAX INVOICE")
    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, page_size[1] - 70, "Invoice No: DYNAMIC-100")
    pdf.drawString(40, page_size[1] - 92, "Genuine Parts Details")
    pdf.drawString(40, page_size[1] - 112, "1 ABCDEF-PART FIRST PAGE 100.00")
    pdf.showPage()

    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, page_size[1] - 42, "Genuine Parts Details - continuation")
    pdf.drawString(40, page_size[1] - 65, "25 ABCDEF-PART TWENTY FIVE 250.00")
    pdf.drawString(40, page_size[1] - 88, "26 ABCDEF-PART TWENTY SIX 260.00")
    pdf.drawString(40, page_size[1] - 110, "Labour Details")
    pdf.drawString(40, page_size[1] - 132, "1 REGULAR SERVICE 310.00")
    pdf.showPage()

    pdf.setFont("Helvetica", 10)
    pdf.drawString(40, page_size[1] - 42, "CGST Parts 45.00 SGST Parts 45.00")
    pdf.drawString(40, page_size[1] - 64, "Net Amount 800.00")
    pdf.drawString(40, page_size[1] - 86, "Invoice Amount Payable 800.00")
    pdf.drawString(40, page_size[1] - 108, "Total Invoice Value 800.00")
    pdf.drawString(40, page_size[1] - 130, "Gate Pass")
    pdf.drawString(40, page_size[1] - 150, "GatePass No GP-100 Reg No TN51AA0001 VIN ABC123")
    pdf.drawString(40, page_size[1] - 172, "Invoice Amt 800.00")
    pdf.drawString(40, page_size[1] - 194, "Customer Signature")
    pdf.showPage()
    pdf.save()
    return output.getvalue()


def test_three_page_invoice_uses_final_tax_invoice_continuation_page(seal_asset):
    original = make_three_page_continuation_invoice()
    original_reader = PdfReader(BytesIO(original))
    original_texts = [page.extract_text() or "" for page in original_reader.pages]
    generated, metadata = build_verified_bill_pdf(
        original, "three-page-invoice.pdf", "Mohan", seal_asset, return_metadata=True
    )
    result = PdfReader(BytesIO(generated))
    assert len(result.pages) == len(original_reader.pages) == 3
    assert metadata["page_count"] == 3
    assert metadata["target_page"] == 3
    assert "VERIFIED" not in (result.pages[0].extract_text() or "")
    assert "VERIFIED" not in (result.pages[1].extract_text() or "")
    assert "VERIFIED" in (result.pages[2].extract_text() or "")
    assert result.pages[0].extract_text() == original_texts[0]
    assert result.pages[1].extract_text() == original_texts[1]


def test_different_page_dimensions_are_supported_dynamically(seal_asset):
    original = make_three_page_continuation_invoice(page_size=(700, 900))
    generated, metadata = build_verified_bill_pdf(
        original, "large-page-invoice.pdf", "Vegadesh", seal_asset, return_metadata=True
    )
    reader = PdfReader(BytesIO(generated))
    assert len(reader.pages) == 3
    assert metadata["target_page"] == 3
    assert float(reader.pages[2].mediabox.width) == pytest.approx(700)
    assert float(reader.pages[2].mediabox.height) == pytest.approx(900)
    assert "VERIFIED" in (reader.pages[2].extract_text() or "")

def test_filename_and_layout_version_are_updated():
    assert safe_verified_bill_filename("PRABASRI.PDF") == "SELVA_MOTORS_VERIFIED_INVOICE_PRABASRI.pdf"
    assert VERIFIED_INVOICE_LAYOUT_VERSION == "dynamic-safe-area-overlay-v3"
