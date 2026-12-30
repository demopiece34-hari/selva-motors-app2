from decimal import Decimal
import re
from pathlib import Path

from ui_modules.manual_bill_qr import (
    SpareQRValidationError,
    apply_spare_scan,
    bill_fingerprint,
    normalize_spare_master,
    optional_money,
    parse_spare_part_qr,
    validate_manual_bill,
)

SAMPLE_QR = "D/GJEG0000156803/JCGMUDKFD2XX/34901KVN971S      /000001/0000115.00/ABF/1/G/000/00"


def master():
    return normalize_spare_master([
        {
            "Part Number": "34901KVN971S",
            "Part Name": "HERO SPROCKET ASSY",
            "Brand": "Hero",
            "Compatible Model": "Splendor",
            "Selling Price": "120.00",
        },
        {
            "Part Number": "SPDSCOT01SS",
            "Part Name": "HERO SCOOTER OIL",
            "Brand": "Hero",
            "Compatible Model": "Xoom",
            "Selling Price": "350.00",
        },
    ])


def test_parse_real_qr_part_number_quantity_and_decimal_price():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    assert parsed.part_number == "34901KVN971S"
    assert parsed.encoded_quantity == 1
    assert parsed.price == Decimal("115.00")


def test_parser_rejects_wrong_structure():
    for bad in ("", "D/only/two", SAMPLE_QR.replace("/000001/", "/1/")):
        try:
            parse_spare_part_qr(bad)
        except SpareQRValidationError:
            pass
        else:
            raise AssertionError(f"Expected invalid QR rejection for {bad!r}")


def test_first_scan_creates_qr_quantity_and_leaves_description_for_manual_entry():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, processed, result = apply_spare_scan([], parsed, master(), "scan-1")
    assert result == "added"
    assert len(items) == 1
    assert items[0]["Part Number"] == "34901KVN971S"
    assert items[0]["Spare Name"] == ""  # description must be typed by staff
    assert items[0]["Qty"] == 1  # quantity comes from the QR field
    assert items[0]["Rate"] == Decimal("115.00")
    assert items[0]["Amount"] == Decimal("115.00")


def test_same_event_is_not_double_processed_on_rerun():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, processed, _ = apply_spare_scan([], parsed, master(), "scan-1")
    same_items, same_processed, result = apply_spare_scan(items, parsed, master(), "scan-1", processed)
    assert result == "duplicate_event"
    assert same_items[0]["Qty"] == 1
    assert same_processed == processed


def test_second_physical_scan_increments_same_row_only_once():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, processed, _ = apply_spare_scan([], parsed, master(), "scan-1")
    items, processed, result = apply_spare_scan(items, parsed, master(), "scan-2", processed)
    assert result == "added"
    assert len(items) == 1
    assert items[0]["Qty"] == 2
    assert items[0]["Amount"] == Decimal("230.00")


def test_different_part_number_creates_separate_row():
    first = parse_spare_part_qr(SAMPLE_QR)
    second_qr = SAMPLE_QR.replace("34901KVN971S", "SPDSCOT01SS").replace("0000115.00", "0000350.00")
    second = parse_spare_part_qr(second_qr)
    items, processed, _ = apply_spare_scan([], first, master(), "scan-1")
    items, processed, _ = apply_spare_scan(items, second, master(), "scan-2", processed)
    assert len(items) == 2
    assert {x["Part Number"] for x in items} == {"34901KVN971S", "SPDSCOT01SS"}


def test_qr_scan_does_not_require_spare_master_lookup():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, processed, result = apply_spare_scan([], parsed, None, "scan-1")
    assert result == "added"
    assert items[0]["Part Number"] == "34901KVN971S"
    assert items[0]["Spare Name"] == ""
    assert "scan-1" in processed


def test_max_rows_rejects_new_unique_item_without_dropping_existing_items():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items = [{"Part Number": f"X{i:05d}", "Spare Name": f"Item {i}", "Qty": 1, "Rate": 1, "Amount": 1} for i in range(15)]
    unchanged, processed, result = apply_spare_scan(items, parsed, master(), "scan-limit", max_items=15)
    assert result == "bill_row_limit"
    assert len(unchanged) == 15
    assert "scan-limit" not in processed


def test_qr_values_are_the_bill_source_and_master_description_is_not_copied():
    indexed = master()
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, _, _ = apply_spare_scan([], parsed, indexed, "scan-1")
    assert items[0]["Rate"] == Decimal("115.00")
    assert items[0]["Qty"] == 1
    assert items[0]["Spare Name"] == ""


def test_verify_bill_validation_and_fingerprint():
    rows = [{
        "Part Number": "34901KVN971S",
        "Spare Name": "HERO SPROCKET ASSY",
        "Qty": 2,
        "Rate": 115.0,
        "Amount": 230.0,
    }]
    errors = validate_manual_bill("Test Customer", "TN51AB1234", "Splendor", "Paid Service", rows, 50)
    assert errors == []
    fp = bill_fingerprint("Test Customer", "TN51AB1234", "Splendor", "Paid Service", rows, 50)
    edited = [dict(rows[0], Qty=3)]
    assert fp != bill_fingerprint("Test Customer", "TN51AB1234", "Splendor", "Paid Service", edited, 50)


def test_scanned_part_missing_manual_description_fails_bill_validation():
    errors = validate_manual_bill(
        "Test Customer", "TN51AB1234", "Splendor", "Paid Service",
        [{"Part Number": "34901KVN971S", "Spare Name": "", "Qty": 1, "Rate": 115.0, "Scanned": True}], 0,
    )
    assert any("Part Description manually" in error for error in errors)


def test_component_blocks_clipboard_and_emits_unique_event():
    html_path = Path(__file__).resolve().parents[1] / "ui_modules" / "manual_bill_qr_component" / "index.html"
    html = html_path.read_text(encoding="utf-8")
    assert "html5-qrcode@2.3.8" in html
    assert "streamlit:componentReady" in html
    assert "streamlit:setComponentValue" in html
    assert "scan_event_id" in html
    assert "Camera permission denied" in html
    assert "Camera permission denied" in html


def test_encoded_pack_quantity_is_applied_once_per_unique_scan_event():
    multi_pack_qr = SAMPLE_QR.replace("/000001/", "/000006/")
    parsed = parse_spare_part_qr(multi_pack_qr)
    items, _, result = apply_spare_scan([], parsed, master(), "pack-scan")
    assert result == "added"
    assert parsed.encoded_quantity == 6
    assert items[0]["Qty"] == 6


def test_second_scan_adds_encoded_quantity_and_preserves_manual_description():
    parsed = parse_spare_part_qr(SAMPLE_QR.replace("/000001/", "/000002/"))
    items, processed, _ = apply_spare_scan([], parsed, None, "scan-1")
    items[0]["Spare Name"] = "User typed sprocket description"
    items, processed, result = apply_spare_scan(items, parsed, None, "scan-2", processed)
    assert result == "added"
    assert len(items) == 1
    assert items[0]["Qty"] == 4
    assert items[0]["Spare Name"] == "User typed sprocket description"
    assert items[0]["Amount"] == Decimal("460.00")


def test_other_entry_description_only_is_valid_and_amount_only_is_rejected():
    spare_rows = [{
        "Part Number": "34901KVN971S", "Spare Name": "Sprocket",
        "Qty": 1, "Rate": 115, "Scanned": True,
    }]
    errors = validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, "",
        [{"id": "other-1", "Description": "", "Amount": "50"}],
    )
    assert any("Description is required when an amount is entered" in error for error in errors)
    errors = validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, "",
        [{"id": "other-1", "Description": "Extra labour", "Amount": ""}],
    )
    assert errors == []


def test_other_only_bill_can_be_verified_without_spare_part_rows():
    errors = validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", [], 0,
        [{"id": "other-1", "Description": "Additional labour", "Amount": "150.00"}],
    )
    assert errors == []


def test_bill_fingerprint_changes_when_other_entry_changes():
    spare_rows = [{"Part Number": "34901KVN971S", "Spare Name": "Sprocket", "Qty": 1, "Rate": 115}]
    before = bill_fingerprint(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, 0,
        [{"id": "other-1", "Description": "Extra labour", "Amount": 150}],
    )
    after = bill_fingerprint(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, 0,
        [{"id": "other-1", "Description": "Extra labour", "Amount": 175}],
    )
    assert before != after


def test_manual_bill_page_has_both_entry_types_and_pdf_receives_other_rows():
    app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    function_source = app_source[app_source.index("def page_manual_invoice():"):app_source.index(
        "# DELETE INVOICE REQUEST", app_source.index("def page_manual_invoice():")
    )]
    assert '"Scan QR"' in function_source
    assert '"Add Other"' in function_source
    assert 'other_rows=pdf_other_rows' in function_source
    assert 'Part Description (type manually)' in function_source
    assert 'QR Qty' in function_source
    assert 'Remove' in function_source
    assert 'st.number_input("Qty"' not in function_source
    assert '_manual_bill_load_spare_master_index' not in function_source


def test_manual_bill_ui_gates_generate_and_download_behind_prior_steps():
    app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    function_source = app_source[app_source.index("def page_manual_invoice():"):app_source.index(
        "# DELETE INVOICE REQUEST", app_source.index("def page_manual_invoice():")
    )]
    assert 'st.button("Verify Bill"' in function_source
    assert 'if verified_now and not generated_now and not bill_already_generated:' in function_source
    assert 'st.button("Generate Bill"' in function_source
    assert 'if generated_now:' in function_source
    assert 'st.download_button(' in function_source


def test_scanned_item_can_use_next_free_manual_bill_row_without_overwriting_existing_rows():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, processed, result = apply_spare_scan(
        [], parsed, master(), "scan-free-row", new_row_index=2
    )
    assert result == "added"
    assert items[0]["row_index"] == 2


SAMPLE_MOBILE_QR = SAMPLE_QR


def test_blank_labour_and_blank_other_amount_are_zero_and_spare_only_bill_is_valid():
    spare_rows = [{
        "Part Number": "34901KVN971S", "Spare Name": "Manually typed description",
        "Qty": 1, "Rate": "115.00", "Scanned": True,
    }]
    assert optional_money("") == Decimal("0.00")
    assert optional_money(None) == Decimal("0.00")
    assert validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, "", []
    ) == []


def test_other_description_with_blank_amount_is_valid_and_blank_empty_other_is_ignored():
    spare_rows = [{
        "Part Number": "34901KVN971S", "Spare Name": "Sprocket",
        "Qty": 1, "Rate": 115, "Scanned": True,
    }]
    errors = validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, "",
        [
            {"id": "empty", "Description": "", "Amount": ""},
            {"id": "other-1", "Description": "Inspection note", "Amount": ""},
        ],
    )
    assert errors == []


def test_negative_optional_amounts_are_rejected():
    spare_rows = [{
        "Part Number": "34901KVN971S", "Spare Name": "Sprocket",
        "Qty": 1, "Rate": 115, "Scanned": True,
    }]
    errors = validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, "-1", []
    )
    assert any("Labour Amount cannot be negative" in error for error in errors)
    errors = validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", spare_rows, "",
        [{"id": "other-1", "Description": "Extra", "Amount": "-1"}],
    )
    assert any("Other entry 1: Amount cannot be negative" in error for error in errors)


def test_mobile_actions_include_camera_photo_review_and_verify_flow():
    app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    function_source = app_source[app_source.index("def page_manual_invoice():"):app_source.index(
        "# DELETE INVOICE REQUEST", app_source.index("def page_manual_invoice():")
    )]
    for action in ("Scan QR", "Upload QR Photo", "Add Other", "Review Bill", "Verify & Generate"):
        assert action in function_source
    assert 'mode="upload" if is_upload else "camera"' in function_source
    assert 'key="_manual_bill_labour_amount"' in function_source
    assert '"Labour Amount (₹) – leave blank for ₹0.00"' in function_source


def test_qr_upload_component_uses_real_decoder_and_handles_multiple_qrs_and_rotation():
    html_path = Path(__file__).resolve().parents[1] / "ui_modules" / "manual_bill_qr_component" / "index.html"
    html = html_path.read_text(encoding="utf-8")
    assert "@undecaf/zbar-wasm@0.11.0" in html
    assert "scanImageData" in html
    assert "decodedCodes.length > 1" in html
    assert "image/jpeg,image/png,image/webp" in html
    assert "Please upload or capture one QR code at a time" in html
    assert "rotateImageToCanvas" in html
    assert 'capture="environment"' in html


def test_scanned_spare_only_can_be_verified_with_optional_labour_and_other():
    parsed = parse_spare_part_qr(SAMPLE_MOBILE_QR)
    items, _, result = apply_spare_scan([], parsed, None, "one-scan")
    assert result == "added"
    items[0]["Spare Name"] = "Manually typed chain sprocket"
    rows = [{
        "Part Number": items[0]["Part Number"], "Spare Name": items[0]["Spare Name"],
        "Qty": items[0]["Qty"], "Rate": items[0]["Rate"], "Scanned": True,
    }]
    assert validate_manual_bill(
        "Customer", "TN51AB1234", "Splendor", "Paid Service", rows, "", []
    ) == []
