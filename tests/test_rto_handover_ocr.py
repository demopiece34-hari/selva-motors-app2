from __future__ import annotations

from datetime import datetime
from io import BytesIO

import pytest
from PIL import Image

from rto_handover import build_customer_acknowledgement_pdf, can_unlock_rc
from plate_ocr import (
    PlateImageInvalid,
    PlateModelUnavailable,
    normalize_registration_number,
    verify_plate_image,
)


def complete_record():
    return {
        "Bike Sales Number": "1",
        "Customer Name": "Test Customer",
        "Phone Number": "09876543210",
        "Registration Number": "TN51AB1234",
        "Chassis Number": "MBLHA10A0X1234567",
        "HSRP Upload": "OK",
        "Plate Received": "Verified",
        "Application Status": "Submitted",
        "Customer Received": "Success",
        "RC Download": "Pending",
    }


def _jpeg(size=(320, 100)):
    output = BytesIO()
    Image.new("RGB", size, "white").save(output, format="JPEG")
    return output.getvalue()


def test_rc_unlock_requires_hsrp_plate_application_and_customer_handover():
    record = complete_record()
    assert can_unlock_rc(record)
    for key, value in [
        ("HSRP Upload", "Pending"),
        ("Plate Received", "Mismatch"),
        ("Application Status", "No Vehicle Data"),
        ("Customer Received", "Pending"),
    ]:
        changed = dict(record)
        changed[key] = value
        assert not can_unlock_rc(changed), key


def test_acknowledgement_pdf_contains_required_data_and_does_not_confirm_handover():
    record = complete_record()
    record["Customer Received"] = "Pending"
    original = dict(record)
    generated_at = datetime.fromisoformat("2026-12-24T10:30:00+05:30")
    pdf = build_customer_acknowledgement_pdf(record, generated_at=generated_at)
    assert pdf.startswith(b"%PDF")
    assert record == original
    import pdfplumber
    with pdfplumber.open(BytesIO(pdf)) as reader:
        assert len(reader.pages) == 1
        page_text = "\n".join(page.extract_text() or "" for page in reader.pages)
        page_width = reader.pages[0].width
        page_height = reader.pages[0].height
    for expected in (
        "SELVA MOTORS", "RTO NUMBER PLATE RECEIPT ACKNOWLEDGEMENT", "24-12-2026",
        "Test Customer", "09876543210", "TN51AB1234", "MBLHA10A0X1234567",
        "YES – RECEIVED", "RTO Registration Fees: ₹400", "AUTHORIZED SIGNATURE", "CUSTOMER SIGNATURE",
    ):
        assert expected in page_text, expected
    assert page_width == pytest.approx(595.2756, abs=1.0)
    assert page_height == pytest.approx(841.8898, abs=1.0)


def test_acknowledgement_pdf_is_blocked_until_previous_rto_stages_are_complete():
    record = complete_record()
    for key, value in [
        ("HSRP Upload", "Pending"),
        ("Plate Received", "Pending"),
        ("Application Status", "No Vehicle Data"),
    ]:
        changed = dict(record)
        changed[key] = value
        with pytest.raises(ValueError):
            build_customer_acknowledgement_pdf(changed)


def test_ocr_normalization_does_not_confuse_lookalike_characters():
    assert normalize_registration_number(" tn 51-ab 1234 ") == "TN51AB1234"
    assert normalize_registration_number("TN5IAB1234") != normalize_registration_number("TN51AB1234")
    assert normalize_registration_number("TN51O81234") != normalize_registration_number("TN510B1234")


def test_invalid_and_unsupported_images_are_rejected_before_model_load(monkeypatch):
    monkeypatch.setattr("plate_ocr._load_model", lambda: pytest.fail("model must not load for invalid image"))
    monkeypatch.setattr("plate_ocr._load_detector", lambda: pytest.fail("detector must not load for invalid image"))
    with pytest.raises(PlateImageInvalid):
        verify_plate_image(b"not an image", "TN51AB1234")
    output = BytesIO()
    Image.new("RGB", (320, 100), "white").save(output, format="GIF")
    with pytest.raises(PlateImageInvalid):
        verify_plate_image(output.getvalue(), "TN51AB1234")


def test_exact_match_and_mismatch_use_actual_recognizer_output(monkeypatch):
    loaded = (object(), object(), object(), {"confidence_threshold": 0.90, "model_version": "test"})
    monkeypatch.setattr("plate_ocr._load_model", lambda: loaded)
    monkeypatch.setattr("plate_ocr._load_detector", lambda: object())
    monkeypatch.setattr("plate_ocr._extract_plate_crop", lambda image, detector: (image, 0.92, "test_detector"))
    monkeypatch.setattr("plate_ocr._recognize_crop", lambda crop, model: ("TN51AB1234", 0.98))
    exact = verify_plate_image(_jpeg(), "TN 51 AB 1234")
    mismatch = verify_plate_image(_jpeg(), "TN51AB1235")
    assert exact["status"] == "Verified"
    assert exact["prediction"] == "TN51AB1234"
    assert mismatch["status"] == "Mismatch"
    assert mismatch["prediction"] == "TN51AB1234"


def test_low_confidence_recognition_remains_pending(monkeypatch):
    loaded = (object(), object(), object(), {"confidence_threshold": 0.90, "model_version": "test"})
    monkeypatch.setattr("plate_ocr._load_model", lambda: loaded)
    monkeypatch.setattr("plate_ocr._load_detector", lambda: object())
    monkeypatch.setattr("plate_ocr._extract_plate_crop", lambda image, detector: (image, 0.92, "test_detector"))
    monkeypatch.setattr("plate_ocr._recognize_crop", lambda crop, model: ("TN51AB1234", 0.62))
    result = verify_plate_image(_jpeg(), "TN51AB1234")
    assert result["status"] == "Pending"
    assert result["prediction"] == "TN51AB1234"


def test_model_unavailable_never_changes_customer_data(monkeypatch):
    def unavailable():
        raise PlateModelUnavailable("Indian number-plate recognition model could not initialize. Contact Admin.")
    monkeypatch.setattr("plate_ocr._load_model", unavailable)
    monkeypatch.setattr("plate_ocr._load_detector", lambda: object())
    with pytest.raises(PlateModelUnavailable):
        verify_plate_image(_jpeg(), "TN51AB1234")
