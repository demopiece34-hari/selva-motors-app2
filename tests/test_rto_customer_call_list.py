from __future__ import annotations

from datetime import datetime
import time
from io import BytesIO
from types import SimpleNamespace

import pandas as pd
import pdfplumber
import pytest

import rto_module
from rto_module import RTO_COLUMNS
import google_sheet
from rto_plate_code import calculate_code_hmac
from rto_handover import build_customer_acknowledgement_pdf


TEST_KEY = b"selva-motors-rto-call-list-test-key-at-least-32-bytes"
VALID_HMAC = calculate_code_hmac("IA0049527293", TEST_KEY)


def customer(
    name: str,
    registration: str,
    phone: str,
    *,
    sales_no: str = "1",
    month: str = "2026-11",
    row_number: int = 2,
    plate_received: str = VALID_HMAC,
    customer_received: str = "Pending",
) -> dict:
    return {
        "Bike Sales Number": sales_no,
        "Customer Name": name,
        "Phone Number": phone,
        "Chassis Number": f"CH-{row_number}",
        "VAHAN Application Number": f"VAHAN-{row_number}",
        "Registration Number": registration,
        "HSRP Upload": "OK",
        "Plate Received": plate_received,
        "Application Status": "Submitted",
        "RC Download": "Pending",
        "RTO Record Date": "2026-10-01",
        "RTO Entry Month": month,
        "Customer Received": customer_received,
        "_row_number": row_number,
    }


def pdf_text(pdf_bytes: bytes) -> tuple[list[str], list[tuple[float, float]]]:
    assert pdf_bytes.startswith(b"%PDF")
    with pdfplumber.open(BytesIO(pdf_bytes)) as pdf:
        texts = [page.extract_text() or "" for page in pdf.pages]
        sizes = [(page.width, page.height) for page in pdf.pages]
    return texts, sizes


def test_pending_filter_requires_real_hmac_and_normalized_explicit_pending_status():
    rows = [
        customer("Trimmed Pending", "TN51AA0001", "09876540001", customer_received="  Pending  "),
        customer("Mixed Case Pending", "TN51AA0002", "09876540002", row_number=3, customer_received="pEnDiNg"),
        customer("Already Received", "TN51AA0003", "09876540003", row_number=4, customer_received="Received"),
        customer("Old Received", "TN51AA0004", "09876540004", row_number=5, customer_received="Old Received"),
        customer("Old Approval", "TN51AA0005", "09876540005", row_number=6, customer_received="Old Received Approval Pending"),
        customer("No Status", "TN51AA0006", "09876540006", row_number=7, customer_received=""),
        customer("Unknown Status", "TN51AA0007", "09876540007", row_number=8, customer_received="Awaiting Pickup"),
        customer("No Plate Arrival", "TN51AA0008", "09876540008", row_number=9, plate_received=""),
        customer("Invalid HMAC", "TN51AA0009", "09876540009", row_number=10, plate_received="v1:not-a-valid-hmac"),
    ]

    selected = rto_module._customer_collection_pending_records(rows)
    assert [row["Customer Name"] for row in selected] == ["Trimmed Pending", "Mixed Case Pending"]
    assert all(row["Plate Received"] == VALID_HMAC for row in selected)
    assert rto_module.pending_counts(rows)["Customer Received Pending"] == 2
    assert rto_module.pending_counts(rows)["Customer Received Status Review"] == 2
    unknown_status_record = next(row for row in rows if row["Customer Name"] == "Unknown Status")
    assert "Customer Received Status Review" in rto_module.pending_fields(unknown_status_record)
    assert "Customer Received Pending" not in rto_module.pending_fields(unknown_status_record)
    assert [row["Customer Name"] for row in rto_module._select_report_records(rows, "Customer Received Pending")] == [
        "Trimmed Pending", "Mixed Case Pending"
    ]


def test_existing_rto_a_to_m_header_mapping_is_identical_and_hmac_status_columns_are_not_reversed():
    expected_columns = [
        "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number", "HSRP Upload",
        "Plate Received", "Application Status", "RC Download",
        "RTO Record Date", "RTO Entry Month", "Customer Received",
    ]
    assert RTO_COLUMNS == expected_columns
    assert google_sheet.RTO_COLUMNS == expected_columns

    values = ["1", "Column Map Customer", "09876545001", "CH-MAP", "VAHAN-MAP",
              "TN51HH0001", "OK", VALID_HMAC, "Submitted", "Pending",
              "2026-10-01", "2026-10", "Pending"]
    frame = pd.DataFrame([values], columns=RTO_COLUMNS)
    frame.attrs["rto_row_number_by_index"] = {0: 2}
    mapped = rto_module._records_from_frame(frame)
    assert mapped[0]["Plate Received"] == VALID_HMAC
    assert mapped[0]["Customer Received"] == "Pending"
    assert mapped[0]["_row_number"] == 2


def test_call_list_preserves_duplicate_names_monthly_serial_reuse_and_old_rows():
    rows = [
        customer("Same Customer", "TN51BB0001", "09876541001", sales_no="1", month="2026-10", row_number=2),
        customer("Same Customer", "TN51BB0002", "09876541002", sales_no="1", month="2026-11", row_number=3),
        customer("Older Eligible", "TN51BB0003", "09876541003", sales_no="7", month="2026-09", row_number=4),
    ]
    original = [dict(row) for row in rows]

    selected = rto_module._customer_collection_pending_records(rows)

    assert len(selected) == 3
    assert [row["Registration Number"] for row in selected] == [
        "TN51BB0001", "TN51BB0002", "TN51BB0003"
    ]
    assert rows == original


def test_pending_call_pdf_has_only_required_customer_columns_and_all_rows():
    rows = [
        customer("Same Name", "TN51CC0001", "09876542001", sales_no="1", month="2026-10", row_number=2),
        customer("Same Name", "TN51CC0002", "09876542002", sales_no="1", month="2026-11", row_number=3),
        customer("Older Record", "TN51CC0003", "09876542003", sales_no="9", month="2026-08", row_number=4),
    ]
    generated = datetime.fromisoformat("2026-12-26T10:15:00+05:30")
    pdf = rto_module.build_customer_collection_pending_pdf(rows, generated_at=generated)
    pages, sizes = pdf_text(pdf)
    text = "\n".join(pages)

    assert len(pages) == 1
    assert sizes[0][0] == pytest.approx(595.3, abs=1.0)
    assert sizes[0][1] == pytest.approx(841.9, abs=1.0)
    assert "SELVA MOTORS" in text
    assert "NUMBER PLATE COLLECTION – PENDING CUSTOMER CALL LIST" in text
    assert "26-12-2026 10:15 AM IST" in text
    assert "Total Pending Customers: 3" in text
    for header in ("S.No", "Customer Name", "Registration Number", "Phone Number"):
        assert header in text
    for value in ("Same Name", "TN51CC0001", "TN51CC0002", "09876542001", "09876542002", "Older Record"):
        assert value in text
    assert "Chassis Number" not in text
    assert "Bike Sales Number" not in text
    assert "VAHAN" not in text
    assert VALID_HMAC not in text
    assert "IA0049527293" not in text


def test_pending_call_pdf_empty_result_uses_exact_requested_message():
    rows = [
        customer("Not Arrived", "TN51DD0001", "09876543001", plate_received=""),
        customer("Already Collected", "TN51DD0002", "09876543002", row_number=3, customer_received="Received"),
        customer("Old Receipt", "TN51DD0003", "09876543003", row_number=4, customer_received="Old Received"),
    ]
    pages, _sizes = pdf_text(rto_module.build_customer_collection_pending_pdf(rows))
    text = "\n".join(pages)
    assert "No customers are currently waiting to collect their number plates." in text
    assert "Total Pending Customers: 0" in text
    assert "Not Arrived" not in text
    assert "Already Collected" not in text


def test_pending_call_pdf_paginates_every_record_and_keeps_phone_numbers_readable():
    rows = [
        customer(
            f"Pending Customer {index:03d}",
            f"TN51EE{index:04d}",
            f"098765{index:05d}",
            sales_no=str(index),
            month="2026-11" if index % 2 else "2026-10",
            row_number=index + 2,
        )
        for index in range(1, 96)
    ]
    pages, _sizes = pdf_text(rto_module.build_customer_collection_pending_pdf(rows))
    combined = "\n".join(pages)
    assert len(pages) >= 2
    assert "Total Pending Customers: 95" in pages[0]
    assert "Pending Customer 001" in combined
    assert "Pending Customer 095" in combined
    assert "TN51EE0095" in combined
    assert "09876500095" in combined
    assert all(f"Page {index}" in page for index, page in enumerate(pages, start=1))


def test_acknowledgement_pdf_contains_no_rto_fee_text_or_amount():
    record = {
        "Customer Name": "Ack Test Customer",
        "Phone Number": "09876549999",
        "Registration Number": "TN51FF9999",
        "Chassis Number": "ACK-CHASSIS-999",
        "HSRP Upload": "OK",
        "Plate Received": VALID_HMAC,
        "Application Status": "Submitted",
        "Customer Received": "Pending",
    }
    pdf = build_customer_acknowledgement_pdf(
        record, datetime.fromisoformat("2026-12-26T11:30:00+05:30")
    )
    pages, sizes = pdf_text(pdf)
    text = "\n".join(pages)

    assert len(pages) == 1
    assert sizes[0][0] == pytest.approx(595.3, abs=1.0)
    assert sizes[0][1] == pytest.approx(841.9, abs=1.0)
    for expected in (
        "SELVA MOTORS", "CUSTOMER NUMBER PLATE RECEIVED ACKNOWLEDGEMENT",
        "Ack Test Customer", "09876549999", "TN51FF9999", "ACK-CHASSIS-999",
        "Number Plate Received", "YES – RECEIVED", "CUSTOMER SIGNATURE",
        "AUTHORIZED SIGNATURE", "Date:",
    ):
        assert expected in text
    lowered = text.casefold()
    for prohibited in ("rto registration fee", "rto fee", "registration fee", "₹400", "rs. 400"):
        assert prohibited.casefold() not in lowered
    assert VALID_HMAC not in text


def test_call_pdf_requires_valid_same_user_snapshot_and_never_reads_a_sheet(monkeypatch):
    row = customer("Current Snapshot Customer", "TN51GG0001", "09876544001")
    frame = pd.DataFrame([{column: row.get(column, "") for column in RTO_COLUMNS}], columns=RTO_COLUMNS)
    frame.attrs["rto_row_number_by_index"] = {0: 2}
    frame.attrs["rto_snapshot_id"] = "snapshot-current"
    frame.attrs["rto_snapshot_scope"] = rto_module.RTO_SNAPSHOT_SCOPE
    snapshot = {
        "frame": frame,
        "snapshot_id": "snapshot-current",
        "owner_user_id": "employee-1",
        "scope": rto_module.RTO_SNAPSHOT_SCOPE,
        "fetched_at_epoch": time.time(),
        "status": "Fresh",
        "valid": True,
    }
    state = {"user_id": "employee-1", "_rto_snapshot": snapshot}
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))

    records, returned_snapshot = rto_module._records_from_valid_rto_snapshot()

    assert records[0]["Plate Received"] == VALID_HMAC
    assert records[0]["Customer Received"] == "Pending"
    assert returned_snapshot["snapshot_id"] == "snapshot-current"
    assert state["_rto_snapshot"]["valid"] is True


def test_call_pdf_rejects_invalid_or_other_users_snapshot_without_stale_fallback(monkeypatch):
    frame = pd.DataFrame([{column: "" for column in RTO_COLUMNS}], columns=RTO_COLUMNS)
    frame.attrs["rto_snapshot_id"] = "snapshot-other"
    frame.attrs["rto_snapshot_scope"] = rto_module.RTO_SNAPSHOT_SCOPE
    snapshot = {
        "frame": frame,
        "snapshot_id": "snapshot-other",
        "owner_user_id": "different-employee",
        "scope": rto_module.RTO_SNAPSHOT_SCOPE,
        "status": "Fresh",
        "valid": True,
    }
    state = {
        "user_id": "employee-1",
        "_rto_snapshot": snapshot,
        "_rto_pending_collection_pdf": b"stale-pdf",
        "_rto_pending_collection_pdf_name": "stale.pdf",
        "_rto_pending_collection_pdf_snapshot_token": "old-token",
    }
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))

    with pytest.raises(RuntimeError, match="Refresh Search Data"):
        rto_module._records_from_valid_rto_snapshot()
    assert state["_rto_snapshot"]["valid"] is False
    assert state["_rto_snapshot"]["status"] == "Needs Refresh"
    assert "_rto_pending_collection_pdf" not in state
    assert "_rto_pending_collection_pdf_name" not in state
    assert "_rto_pending_collection_pdf_snapshot_token" not in state
