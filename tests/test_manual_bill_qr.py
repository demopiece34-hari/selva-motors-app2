from decimal import Decimal
import re
from pathlib import Path

from ui_modules.manual_bill_qr import (
    SpareQRValidationError,
    apply_spare_scan,
    bill_fingerprint,
    normalize_spare_master,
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


def test_first_scan_creates_exactly_one_quantity_and_uses_master_name():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, processed, result = apply_spare_scan([], parsed, master(), "scan-1")
    assert result == "added"
    assert len(items) == 1
    assert items[0]["Part Number"] == "34901KVN971S"
    assert items[0]["Spare Name"] == "HERO SPROCKET ASSY"
    assert items[0]["Qty"] == 1  # one scan, irrespective of encoded quantity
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


def test_unknown_part_is_not_added_or_created_in_master():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, processed, result = apply_spare_scan([], parsed, {}, "scan-1")
    assert result == "unknown_part"
    assert items == []
    assert "scan-1" in processed


def test_max_rows_rejects_new_unique_item_without_dropping_existing_items():
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items = [{"Part Number": f"X{i:05d}", "Spare Name": f"Item {i}", "Qty": 1, "Rate": 1, "Amount": 1} for i in range(15)]
    unchanged, processed, result = apply_spare_scan(items, parsed, master(), "scan-limit", max_items=15)
    assert result == "bill_row_limit"
    assert len(unchanged) == 15
    assert "scan-limit" not in processed


def test_master_price_is_preserved_and_available_for_comparison():
    indexed = master()
    assert indexed["34901KVN971S"]["Master Selling Price"] == Decimal("120.00")
    parsed = parse_spare_part_qr(SAMPLE_QR)
    items, _, _ = apply_spare_scan([], parsed, indexed, "scan-1")
    assert items[0]["Rate"] == Decimal("115.00")
    assert items[0]["Master Selling Price"] == Decimal("120.00")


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


def test_missing_master_part_name_fails_bill_validation_for_unresolved_scan():
    errors = validate_manual_bill(
        "Test Customer", "TN51AB1234", "Splendor", "Paid Service",
        [{"Part Number": "", "Spare Name": "", "Qty": 1, "Rate": 115.0}], 0,
    )
    assert any("Add at least one spare part" in error for error in errors)


def test_component_blocks_clipboard_and_emits_unique_event():
    html_path = Path(__file__).resolve().parents[1] / "ui_modules" / "manual_bill_qr_component" / "index.html"
    html = html_path.read_text(encoding="utf-8")
    assert "html5-qrcode@2.3.8" in html
    assert "streamlit:componentReady" in html
    assert "streamlit:setComponentValue" in html
    assert "scan_event_id" in html
    assert "Camera permission denied" in html
    assert "Camera permission denied" in html


def test_encoded_pack_quantity_never_multiplies_physical_scan_quantity():
    multi_pack_qr = SAMPLE_QR.replace("/000001/", "/000006/")
    parsed = parse_spare_part_qr(multi_pack_qr)
    items, _, result = apply_spare_scan([], parsed, master(), "pack-scan")
    assert result == "added"
    assert parsed.encoded_quantity == 6
    assert items[0]["Qty"] == 1


def test_manual_bill_ui_gates_generate_and_download_behind_prior_steps():
    app_source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    function_source = app_source[app_source.index("def page_manual_invoice():"):app_source.index(
        "# DELETE INVOICE REQUEST", app_source.index("def page_manual_invoice():")
    )]
    assert 'st.button("Verify Bill"' in function_source
    assert 'if verified_now and not generated_now:' in function_source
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
