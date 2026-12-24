from __future__ import annotations

from datetime import datetime
from io import BytesIO
from pathlib import Path
import json

import pytest
from PIL import Image

from rto_handover import build_customer_acknowledgement_pdf, can_unlock_rc
from plate_ocr import (
    PlateImageInvalid,
    PlateModelUnavailable,
    normalize_registration_number,
    verify_plate_image,
)
from ocr_training.validate_dataset import validate_dataset


ROOT = Path(__file__).resolve().parents[1]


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
    assert record == original  # PDF creation must not write or mutate handover status.
    import pdfplumber
    with pdfplumber.open(BytesIO(pdf)) as reader:
        assert len(reader.pages) == 1
        page_text = "\n".join(page.extract_text() or "" for page in reader.pages)
        page_width = reader.pages[0].width
        page_height = reader.pages[0].height
    for expected in (
        "SELVA MOTORS",
        "RTO NUMBER PLATE RECEIPT ACKNOWLEDGEMENT",
        "24-12-2026",
        "Test Customer",
        "09876543210",
        "TN51AB1234",
        "MBLHA10A0X1234567",
        "YES – RECEIVED",
        "RTO Registration Fees: ₹400",
        "AUTHORIZED SIGNATURE",
        "CUSTOMER SIGNATURE",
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


def test_ocr_fails_closed_when_trained_model_is_missing(monkeypatch):
    monkeypatch.setattr("plate_ocr.RECOGNIZER_PATH", ROOT / "missing-model.onnx")
    monkeypatch.setattr("plate_ocr.RECOGNIZER_INFO_PATH", ROOT / "missing-model-info.json")
    output = BytesIO()
    Image.new("RGB", (320, 100), "white").save(output, format="JPEG")
    with pytest.raises(PlateModelUnavailable):
        verify_plate_image(output.getvalue(), "TN51AB1234")


def test_ocr_rejects_invalid_and_unsupported_image_formats(monkeypatch):
    monkeypatch.setattr("plate_ocr.RECOGNIZER_PATH", ROOT / "missing-model.onnx")
    monkeypatch.setattr("plate_ocr.RECOGNIZER_INFO_PATH", ROOT / "missing-model-info.json")
    with pytest.raises(PlateImageInvalid):
        verify_plate_image(b"not an image", "TN51AB1234")
    output = BytesIO()
    Image.new("RGB", (320, 100), "white").save(output, format="GIF")
    with pytest.raises(PlateImageInvalid):
        verify_plate_image(output.getvalue(), "TN51AB1234")


def test_uploaded_ten_image_dataset_is_not_authorized_for_training_yet():
    report = validate_dataset(ROOT / "ocr_training" / "data" / "labels.csv", min_unique_vehicles=30)
    assert report["total_rows"] == 10
    assert report["valid_images"] == 10
    assert report["verified_labels"] == 0
    assert report["unverified_labels"] == 10
    assert len(report["unverified_label_files"]) == 10
    assert report["unique_physical_vehicles"] == 10
    assert report["training_allowed"] is False
    assert any("manually verified" in reason for reason in report["blocking_reasons"])
    assert any("at least 30" in reason for reason in report["blocking_reasons"])


def _mock_ctc_logits(torch, label: str, alphabet: str, *, weak_character: str | None = None):
    from ocr_training.model import CHAR_TO_INDEX, NUM_CLASSES, BLANK_INDEX
    indices = []
    for char in label:
        indices.extend([CHAR_TO_INDEX[char], BLANK_INDEX])
    logits = torch.full((1, len(indices), NUM_CLASSES), -15.0)
    for position, class_index in enumerate(indices):
        if class_index == BLANK_INDEX or alphabet[class_index - 1] != weak_character:
            logits[0, position, class_index] = 0.0
        else:
            # A valid top character with low confidence must remain Pending.
            logits[0, position, class_index] = float(__import__("math").log(0.40))
            other_log = float(__import__("math").log(0.60 / (NUM_CLASSES - 1)))
            for other in range(NUM_CLASSES):
                if other != class_index:
                    logits[0, position, other] = other_log
    return logits


def test_ocr_exact_full_number_match_and_mismatch_use_same_customer_number(monkeypatch):
    import torch
    from ocr_training.model import ALPHABET, BLANK_INDEX
    from plate_ocr import verify_plate_image
    label = "TN51AB1234"
    logits = _mock_ctc_logits(torch, label, ALPHABET)

    class FakeSession:
        def run(self, _outputs, _inputs):
            return [logits.numpy()]

    monkeypatch.setattr("plate_ocr._load_model", lambda: (FakeSession(), {"confidence_threshold": 0.95, "model_version": "test-only"}, "images", "log_probs", ALPHABET, BLANK_INDEX))
    monkeypatch.setattr("plate_ocr._load_detector", lambda: object())
    monkeypatch.setattr("plate_ocr._extract_plate_crop", lambda image, detector: (image, 0.92, "test"))
    output = BytesIO(); Image.new("RGB", (320, 100), "white").save(output, format="JPEG")
    exact = verify_plate_image(output.getvalue(), label)
    mismatch = verify_plate_image(output.getvalue(), "TN51AB1235")
    assert exact["status"] == "Verified"
    assert exact["prediction"] == label
    assert mismatch["status"] == "Mismatch"
    assert mismatch["prediction"] == label


def test_ocr_low_confidence_emitted_character_remains_pending(monkeypatch):
    import torch
    from ocr_training.model import ALPHABET, BLANK_INDEX
    from plate_ocr import verify_plate_image
    label = "TN51AB1234"
    weak = "A"
    logits = _mock_ctc_logits(torch, label, ALPHABET, weak_character=weak)

    class FakeSession:
        def run(self, _outputs, _inputs):
            return [logits.numpy()]

    monkeypatch.setattr("plate_ocr._load_model", lambda: (FakeSession(), {"confidence_threshold": 0.95, "model_version": "test-only"}, "images", "log_probs", ALPHABET, BLANK_INDEX))
    monkeypatch.setattr("plate_ocr._load_detector", lambda: object())
    monkeypatch.setattr("plate_ocr._extract_plate_crop", lambda image, detector: (image, 0.92, "test"))
    output = BytesIO(); Image.new("RGB", (320, 100), "white").save(output, format="JPEG")
    result = verify_plate_image(output.getvalue(), label)
    assert result["status"] == "Pending"
    assert result["prediction"] == label
    assert result["confidence"] < 0.95
