from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import shutil

import pytest
from PIL import Image, ImageChops, ImageDraw
import pytesseract
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from pdf2image import convert_from_bytes
from pypdf import PdfReader

from ui_modules.verified_bill import (
    IST,
    SealAssetMissingError,
    VerifiedBillError,
    authenticated_technician,
    build_verified_bill_pdf,
    find_official_seal,
    seal_asset_sha256,
    validate_official_seal,
)


@pytest.fixture()
def seal_asset(tmp_path):
    """Use the exact approved, corrected seal image in PDF tests."""
    source = Path(__file__).resolve().parents[1] / "assets" / "selva_motors_seal.png"
    path = tmp_path / "selva_motors_seal.png"
    shutil.copy2(source, path)
    return validate_official_seal(path)


def test_corrected_seal_asset_displays_exact_phone_number_and_not_old_number():
    project_root = Path(__file__).resolve().parents[1]
    seal_path = find_official_seal(project_root)
    assert seal_asset_sha256(seal_path) == "d332f17f0cfb07a2d42b42fee8d1084c5f71afbaf232f85f31a7eb3c3728c9e3"
    with Image.open(seal_path) as source:
        rgba = source.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        background.alpha_composite(rgba)
        width, height = background.size
        number_crop = background.crop((int(width * 0.22), int(height * 0.42), int(width * 0.80), int(height * 0.61)))
        number_crop = number_crop.convert("RGB").resize((1600, 500))
    recognized = pytesseract.image_to_string(
        number_crop,
        config="--psm 7 -c tessedit_char_whitelist=0123456789",
    )
    digits = "".join(re.findall(r"\d", recognized))
    assert digits == "9842538709"
    assert digits != "9842938709"


def make_pdf(*pages_text):
    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=A4)
    for page_text in pages_text:
        pdf.setFont("Helvetica", 12)
        pdf.drawString(50, 760, page_text)
        pdf.drawString(50, 730, "Invoice Total: Rs. 15750.00")
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def make_png():
    image = Image.new("RGB", (480, 320), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((20, 20, 460, 300), outline=(180, 0, 0), width=6)
    draw.text((40, 60), "Original invoice image", fill=(0, 0, 0))
    image_bytes = BytesIO()
    image.save(image_bytes, format="PNG")
    return image_bytes.getvalue()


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


def test_pdf_original_pages_unchanged_and_verified_details_appended(seal_asset):
    original = make_pdf("INVOICE PAGE ONE", "INVOICE PAGE TWO")
    original_hash = sha256(original).hexdigest()
    original_reader = PdfReader(BytesIO(original))
    original_texts = [page.extract_text() for page in original_reader.pages]

    verified_at = datetime(2026, 12, 26, 8, 0, 0, tzinfo=timezone.utc)
    generated = build_verified_bill_pdf(
        original, "invoice.pdf", "Mohan", seal_asset, verified_at=verified_at
    )
    generated_reader = PdfReader(BytesIO(generated))

    assert len(generated_reader.pages) == 3
    assert [page.extract_text() for page in generated_reader.pages[:2]] == original_texts
    verification_text = generated_reader.pages[2].extract_text()
    assert "VERIFIED BY SELVA MOTORS" in verification_text
    assert "Mohan" in verification_text
    assert "26-12-2026" in verification_text
    # 08:00 UTC = 01:30 PM IST.
    assert "01:30:00 PM IST" in verification_text
    xobjects = generated_reader.pages[2]["/Resources"]["/XObject"].get_object()
    assert any(obj.get_object().get("/Subtype") == "/Image" for obj in xobjects.values())
    assert sha256(original).hexdigest() == original_hash
    assert generated.startswith(b"%PDF")
    # Render comparison: the first uploaded invoice page is pixel-identical
    # before and after appending the verification page.
    original_render = convert_from_bytes(original, dpi=90, first_page=1, last_page=1)[0].convert("RGB")
    generated_render = convert_from_bytes(generated, dpi=90, first_page=1, last_page=1)[0].convert("RGB")
    assert original_render.size == generated_render.size
    assert ImageChops.difference(original_render, generated_render).getbbox() is None


def test_single_page_pdf_is_appended_not_overlaid(seal_asset):
    original = make_pdf("SINGLE PAGE ORIGINAL")
    generated = build_verified_bill_pdf(original, "single.pdf", "Ajay", seal_asset)
    reader = PdfReader(BytesIO(generated))
    assert len(reader.pages) == 2
    assert "SINGLE PAGE ORIGINAL" in reader.pages[0].extract_text()
    assert "VERIFIED" in reader.pages[1].extract_text()


@pytest.mark.parametrize("extension,format_name", [
    (".png", "PNG"), (".jpg", "JPEG"), (".jpeg", "JPEG"),
])
def test_image_uploads_convert_to_pdf_and_keep_image_page(extension, format_name, seal_asset):
    image_bytes = make_png()
    if format_name == "JPEG":
        with Image.open(BytesIO(image_bytes)) as image:
            temp = BytesIO()
            image.save(temp, format="JPEG", quality=95)
            image_bytes = temp.getvalue()
    generated = build_verified_bill_pdf(image_bytes, f"invoice{extension}", "Vegadesh", seal_asset)
    reader = PdfReader(BytesIO(generated))
    assert len(reader.pages) == 2
    assert reader.pages[0].mediabox.width == pytest.approx(A4[0])
    assert reader.pages[0].mediabox.height == pytest.approx(A4[1])
    assert "VERIFIED BY SELVA MOTORS" in reader.pages[1].extract_text()


def test_missing_official_seal_blocks_generation_and_does_not_substitute_logo(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    Image.new("RGB", (40, 40), "red").save(assets / "hero_logo.png")
    Image.new("RGB", (40, 40), "white").save(assets / "selva_motors_jobcard.png.jpeg")
    with pytest.raises(SealAssetMissingError, match="Corrected SELVA MOTORS seal image is unavailable or invalid"):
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


def test_downloaded_pdf_render_displays_corrected_seal_number(seal_asset):
    original = make_pdf("INVOICE PAGE - CONTROLLED FIXTURE")
    generated = build_verified_bill_pdf(original, "fixture.pdf", "Mohan", seal_asset)
    rendered_pages = convert_from_bytes(generated, dpi=120, first_page=2, last_page=2)
    assert len(rendered_pages) == 1
    page = rendered_pages[0]
    phone_crop = page.crop((650, 420, 890, 480)).resize((1200, 300))
    recognized = pytesseract.image_to_string(
        phone_crop,
        config="--psm 6 -c tessedit_char_whitelist=0123456789",
    )
    digits = "".join(re.findall(r"\d", recognized))
    assert digits == "9842538709"
    assert digits != "9842938709"


def test_damaged_pdf_is_rejected(seal_asset):
    with pytest.raises(VerifiedBillError, match="damaged or unreadable"):
        build_verified_bill_pdf(b"not a real pdf", "broken.pdf", "Mohan", seal_asset)


def test_unknown_file_type_is_rejected(seal_asset):
    with pytest.raises(VerifiedBillError, match="Unsupported invoice type"):
        build_verified_bill_pdf(b"bytes", "invoice.docx", "Mohan", seal_asset)


def test_empty_input_and_missing_technician_are_rejected(seal_asset):
    with pytest.raises(VerifiedBillError, match="empty"):
        build_verified_bill_pdf(b"", "invoice.pdf", "Mohan", seal_asset)
    with pytest.raises(VerifiedBillError, match="technician name is missing"):
        build_verified_bill_pdf(make_pdf("PAGE"), "invoice.pdf", "", seal_asset)


def test_output_reopens_and_has_exactly_one_verification_page(seal_asset):
    source = make_pdf("A", "B", "C")
    result = build_verified_bill_pdf(source, "multi.pdf", "Prathisha", seal_asset)
    reader = PdfReader(BytesIO(result), strict=True)
    assert len(reader.pages) == 4
    assert all("VERIFIED" not in (reader.pages[i].extract_text() or "") for i in range(3))
    assert "VERIFIED" in reader.pages[3].extract_text()
