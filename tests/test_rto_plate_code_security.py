from __future__ import annotations

from datetime import datetime
from io import BytesIO
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import google_sheet
from google_sheet import GoogleSheetsAccess, RTO_COLUMNS
from rto_plate_code import (
    RTOHMACConfigurationError,
    calculate_code_hmac,
    compare_code_hmac,
    is_stored_code_hmac,
    is_valid_verification_code,
    load_hmac_secret,
    normalize_verification_code,
)
from rto_handover import build_customer_acknowledgement_pdf, can_unlock_rc
from rto_module import (
    build_pending_plate_arrivals_excel,
    build_customer_collection_pending_pdf,
)

TEST_KEY = b"unit-test-hmac-key-which-is-at-least-32-bytes-long"
CODE = "IA0049527293"
HMAC = calculate_code_hmac(CODE, TEST_KEY)
REQUEST_HEADERS = [
    "Request ID", "Date", "Time", "Entry ID", "Technician Name",
    "User ID", "Reason", "Request Status", "Admin Action Date",
]


class FakeWorksheet:
    def __init__(self, rows, sheet_id):
        self.rows = [list(row) for row in rows]
        self.id = sheet_id
        self.get_calls = []
        self.update_calls = []
        self.batch_calls = []
        self.fail_batch = False
        self.fail_update = False

    def row_values(self, row_number):
        return list(self.rows[row_number - 1]) if row_number <= len(self.rows) else []

    def get(self, range_name):
        self.get_calls.append(range_name)
        import re

        def col_num(label):
            number = 0
            for char in label:
                number = number * 26 + ord(char.upper()) - 64
            return number

        match = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", range_name)
        if match:
            start_col, start_row, end_col, end_row = match.groups()
            sc, ec = col_num(start_col), col_num(end_col)
            sr, er = int(start_row), int(end_row)
        else:
            match = re.fullmatch(r"([A-Z]+):([A-Z]+)", range_name)
            if match:
                sc, ec = map(col_num, match.groups())
                sr, er = 1, len(self.rows)
            else:
                raise ValueError(f"Unsupported range: {range_name}")
        return [
            [row[index] if index < len(row) else "" for index in range(sc - 1, ec)]
            for row in self.rows[sr - 1:er]
        ]

    def _set_cell(self, row_number, col_number, value):
        while len(self.rows) < row_number:
            self.rows.append([])
        row = self.rows[row_number - 1]
        while len(row) < col_number:
            row.append("")
        row[col_number - 1] = value

    def update(self, range_name, values, **kwargs):
        if self.fail_update:
            raise RuntimeError("simulated Google Sheets update failure")
        self.update_calls.append(range_name)
        import re
        match = re.fullmatch(r"([A-Z]+)(\d+)", range_name)
        if not match:
            raise ValueError(f"Unsupported update range: {range_name}")
        col_label, row = match.groups()
        col = 0
        for char in col_label:
            col = col * 26 + ord(char) - 64
        self._set_cell(int(row), col, values[0][0])
        return {"updatedRange": range_name}

    def batch_update(self, data, **kwargs):
        if self.fail_batch:
            raise RuntimeError("simulated Google Sheets batch failure")
        self.batch_calls.append(data)
        for item in data:
            range_name = item["range"]
            values = item["values"]
            self.update(range_name, values)


class FakeSpreadsheet:
    def __init__(self, rto_ws, request_ws):
        self.sheets_by_id = {rto_ws.id: rto_ws, request_ws.id: request_ws}
        self.sheets = {"rto": rto_ws, "delete_requests": request_ws}
        self.batch_requests = []

    def batch_update(self, body):
        self.batch_requests.append(body)
        for request in body["requests"]:
            if "appendCells" in request:
                payload = request["appendCells"]
                worksheet = self.sheets_by_id[payload["sheetId"]]
                row = [cell.get("userEnteredValue", {}).get("stringValue", "")
                       for cell in payload["rows"][0]["values"]]
                worksheet.rows.append(row)
            elif "updateCells" in request:
                payload = request["updateCells"]
                grid = payload["range"]
                worksheet = self.sheets_by_id[grid["sheetId"]]
                row_number = grid["startRowIndex"] + 1
                start_col = grid["startColumnIndex"] + 1
                cells = payload["rows"][0]["values"]
                for offset, cell in enumerate(cells):
                    value = cell.get("userEnteredValue", {}).get("stringValue", "")
                    worksheet._set_cell(row_number, start_col + offset, value)
            else:
                raise AssertionError(f"Unexpected batchUpdate request: {request}")
        return {"replies": [{} for _ in body["requests"]]}


def make_customer(bike="1", month="2026-11", status="", stored="", hsrp="OK"):
    return [
        bike, "Test Customer", "09876543210", "CHASSIS-123", "VAHAN-123",
        "TN51BB2007", hsrp, stored, "Submitted", "Pending",
        f"{month}-01", month, status,
    ]


def make_gateway(rows=None):
    rto_ws = FakeWorksheet([RTO_COLUMNS, *(rows or [make_customer()])], 101)
    request_ws = FakeWorksheet([REQUEST_HEADERS], 202)
    spreadsheet = FakeSpreadsheet(rto_ws, request_ws)
    gateway = GoogleSheetsAccess(
        "fake-sheet-id",
        {"rto": RTO_COLUMNS, "delete_requests": REQUEST_HEADERS},
    )
    gateway._spreadsheet = spreadsheet
    gateway._worksheets = {"rto": rto_ws, "delete_requests": request_ws}
    gateway._rto_worksheet_ready = True
    return gateway, rto_ws, request_ws, spreadsheet


def customer_record(bike, month, row_number, name, stored="", status="Pending", hsrp="OK"):
    return {
        "Bike Sales Number": bike,
        "RTO Entry Month": month,
        "_row_number": row_number,
        "Customer Name": name,
        "Phone Number": "09876543210",
        "Chassis Number": f"CH-{name}",
        "Registration Number": f"TN51BB{bike.zfill(4)}",
        "HSRP Upload": hsrp,
        "Plate Received": stored,
        "Application Status": "Submitted",
        "Customer Received": status,
        "RC Download": "Pending",
    }


# ---- Code validation and secret handling ----

@pytest.mark.parametrize("code", [CODE, CODE.lower(), "ia0049527293"])
def test_valid_code_accepts_ascii_case_variants(code):
    assert is_valid_verification_code(code)


@pytest.mark.parametrize("code", [
    "IA004952729", "IA00495272930", "I10049527293", "1A0049527293",
    "IA00495272A3", "IA 049527293", " IA0049527293", "IA0049527293 ",
    "IA-0049527293", "İA0049527293", "ıA0049527293", "IA00495272٣",
    "", None,
])
def test_invalid_or_non_ascii_code_is_rejected(code):
    assert not is_valid_verification_code(code)


def test_normalization_uppercases_only_and_does_not_strip_spaces():
    assert normalize_verification_code("ia0049527293") == CODE
    assert normalize_verification_code(" ia0049527293 ") == " IA0049527293 "
    assert not is_valid_verification_code(" ia0049527293 ")


def test_hmac_secret_requires_persistent_32_byte_key_and_supports_openssl_hex():
    with pytest.raises(RTOHMACConfigurationError):
        load_hmac_secret(secrets_obj={}, environ={})
    with pytest.raises(RTOHMACConfigurationError):
        load_hmac_secret(secrets_obj={"RTO_PLATE_HMAC_SECRET": "too-short"}, environ={})
    hex_key = "ab" * 32
    assert load_hmac_secret(secrets_obj={}, environ={"RTO_PLATE_HMAC_SECRET": hex_key}) == bytes.fromhex(hex_key)
    assert load_hmac_secret(secrets_obj={"RTO_PLATE_HMAC_SECRET": hex_key}, environ={}) == bytes.fromhex(hex_key)


def test_hmac_is_versioned_sha256_and_never_contains_plaintext():
    fingerprint = calculate_code_hmac(CODE.lower(), TEST_KEY)
    assert fingerprint.startswith("v1:")
    assert len(fingerprint) == 67
    assert is_stored_code_hmac(fingerprint)
    assert CODE not in fingerprint
    assert fingerprint == calculate_code_hmac(CODE, TEST_KEY)
    assert fingerprint != calculate_code_hmac("IA0049527294", TEST_KEY)
    assert fingerprint != calculate_code_hmac(CODE, b"a-different-secret-key-that-is-32-bytes")
    assert compare_code_hmac(CODE, fingerprint, TEST_KEY)
    assert not compare_code_hmac("IA0049527294", fingerprint, TEST_KEY)
    assert not compare_code_hmac(CODE, "Pending", TEST_KEY)


def test_hmac_comparison_uses_constant_time_digest_compare(monkeypatch):
    calls = []
    original = google_sheet.hmac.compare_digest

    def tracking_compare(left, right):
        calls.append((left, right))
        return original(left, right)

    monkeypatch.setattr(google_sheet.hmac, "compare_digest", tracking_compare)
    gateway, _rto, _req, _spreadsheet = make_gateway([make_customer(stored=HMAC)])
    assert gateway.verify_rto_collection_code("1", "2026-11", 2, HMAC)[0]
    assert len(calls) == 1


# ---- Targeted Google Sheets register / verify / handover ----

def test_valid_code_registration_stores_only_hmac_and_sets_pending_in_selected_month_row():
    october = make_customer("1", "2026-10", stored="")
    november = make_customer("1", "2026-11", stored="")
    gateway, ws, _req, _spreadsheet = make_gateway([october, november])
    ok, message = gateway.register_rto_plate_code("1", "2026-11", 3, HMAC)
    assert ok, message
    assert ws.rows[1][7] == ""
    assert ws.rows[2][7] == HMAC
    assert ws.rows[2][12] == "Pending"
    assert CODE not in repr(ws.rows)
    assert ws.batch_calls[-1] == [
        {"range": "H3", "values": [[HMAC]]},
        {"range": "M3", "values": [["Pending"]]},
    ]
    assert "A:M" not in ws.get_calls
    assert "A3:M3" in ws.get_calls


def test_registration_rejects_hsrp_not_ready_and_existing_hmac():
    gateway, ws, _req, _spreadsheet = make_gateway([make_customer(hsrp="Pending")])
    ok, message = gateway.register_rto_plate_code("1", "2026-11", 2, HMAC)
    assert not ok and "HSRP Upload" in message
    assert ws.rows[1][7] == ""
    gateway2, ws2, _req2, _spreadsheet2 = make_gateway([make_customer(stored=HMAC)])
    ok, message = gateway2.register_rto_plate_code("1", "2026-11", 2, HMAC)
    assert not ok and "already registered" in message
    assert ws2.rows[1][7] == HMAC


def test_registration_write_failure_does_not_claim_success_or_store_partial_data():
    gateway, ws, _req, _spreadsheet = make_gateway([make_customer()])
    ws.fail_batch = True
    ok, message = gateway.register_rto_plate_code("1", "2026-11", 2, HMAC)
    assert not ok
    assert "simulated Google Sheets batch failure" in message
    assert ws.rows[1][7] == ""
    assert ws.rows[1][12] == ""


def test_no_vehicle_data_application_status_saves_without_registration_number():
    row = make_customer(stored=HMAC)
    row[5] = ""
    gateway, ws, _req, _spreadsheet = make_gateway([row])

    ok, message = gateway.update_rto_record("1", "2026-11", 2, {"Application Status": "No Vehicle Data"})
    assert ok, message
    assert ws.rows[1][5] == ""
    assert ws.rows[1][7] == HMAC
    assert ws.rows[1][8] == "No Vehicle Data"
    assert ws.rows[1][12] == "Pending"


def test_normal_application_status_still_requires_registration_number_server_side():
    row = make_customer(stored=HMAC)
    row[5] = ""
    row[8] = ""
    gateway, ws, _req, _spreadsheet = make_gateway([row])

    ok, message = gateway.update_rto_record("1", "2026-11", 2, {"Application Status": "Submitted"})
    assert not ok
    assert "Registration Number is required" in message
    assert ws.rows[1][8] == ""


@pytest.mark.parametrize("application_status", ["Submitted", "Data Already Submitted"])
def test_normal_application_statuses_remain_saveable_when_registration_exists(application_status):
    row = make_customer(stored=HMAC)
    gateway, ws, _req, _spreadsheet = make_gateway([row])

    ok, message = gateway.update_rto_record(
        "1", "2026-11", 2, {"Application Status": application_status}
    )
    assert ok, message
    assert ws.rows[1][8] == application_status


def test_failed_no_vehicle_data_status_save_does_not_change_saved_status():
    row = make_customer(stored=HMAC)
    row[5] = ""
    row[8] = ""
    gateway, ws, _req, _spreadsheet = make_gateway([row])
    ws.fail_batch = True

    ok, message = gateway.update_rto_record("1", "2026-11", 2, {"Application Status": "No Vehicle Data"})
    assert not ok
    assert "simulated Google Sheets batch failure" in message
    assert ws.rows[1][8] == ""
    assert ws.rows[1][12] == ""


def test_verification_accepts_correct_code_rejects_wrong_code_and_wrong_record_identity():
    october = make_customer("1", "2026-10", stored=HMAC)
    november = make_customer("1", "2026-11", stored=HMAC)
    gateway, ws, _req, _spreadsheet = make_gateway([october, november])
    assert gateway.verify_rto_collection_code("1", "2026-11", 3, HMAC)[0]
    wrong_hmac = calculate_code_hmac("IA0049527294", TEST_KEY)
    ok, message = gateway.verify_rto_collection_code("1", "2026-11", 3, wrong_hmac)
    assert not ok and "Invalid Number Verification Code" in message
    ok, message = gateway.verify_rto_collection_code("1", "2026-10", 3, HMAC)
    assert not ok and "identity" in message.lower()
    assert ws.rows[1][12] == ""
    assert ws.rows[2][12] == ""


def test_collection_verification_fails_when_code_missing_or_status_already_completed():
    gateway, _ws, _req, _spreadsheet = make_gateway([make_customer(stored="")])
    ok, message = gateway.verify_rto_collection_code("1", "2026-11", 2, HMAC)
    assert not ok and "not registered" in message
    gateway2, _ws2, _req2, _spreadsheet2 = make_gateway([make_customer(stored=HMAC, status="Received")])
    ok, message = gateway2.verify_rto_collection_code("1", "2026-11", 2, HMAC)
    assert not ok and "already recorded" in message


def test_handover_requires_confirmed_physical_transfer_and_updates_only_customer_received():
    gateway, ws, _req, _spreadsheet = make_gateway([make_customer(stored=HMAC)])
    ok, message = gateway.complete_rto_handover("1", "2026-11", 2, HMAC, False)
    assert not ok and "physical handover" in message
    assert ws.rows[1][12] == ""
    ok, message = gateway.complete_rto_handover("1", "2026-11", 2, HMAC, True)
    assert ok, message
    assert ws.rows[1][7] == HMAC
    assert ws.rows[1][12] == "Received"
    assert ws.update_calls[-1] == "M2"
    ok, message = gateway.complete_rto_handover("1", "2026-11", 2, HMAC, True)
    assert not ok and "already recorded" in message


def test_handover_sheets_write_failure_does_not_report_success():
    gateway, ws, _req, _spreadsheet = make_gateway([make_customer(stored=HMAC)])
    ws.fail_update = True
    ok, message = gateway.complete_rto_handover("1", "2026-11", 2, HMAC, True)
    assert not ok
    assert "simulated Google Sheets update failure" in message
    assert ws.rows[1][12] == ""


def test_handover_allows_saved_no_vehicle_data_without_bypassing_hmac_or_hsrp():
    row = make_customer(stored=HMAC)
    row[5] = ""
    row[8] = "No Vehicle Data"
    gateway, ws, _req, _spreadsheet = make_gateway([row])

    ok, message = gateway.complete_rto_handover("1", "2026-11", 2, HMAC, True)
    assert ok, message
    assert ws.rows[1][8] == "No Vehicle Data"
    assert ws.rows[1][7] == HMAC
    assert ws.rows[1][12] == "Received"
    assert ws.update_calls[-1] == "M2"


def test_handover_no_vehicle_data_still_requires_valid_hmac_hsrp_and_confirmation():
    row = make_customer(stored=HMAC)
    row[8] = "No Vehicle Data"
    row[6] = "Pending"
    gateway, ws, _req, _spreadsheet = make_gateway([row])
    ok, message = gateway.complete_rto_handover("1", "2026-11", 2, HMAC, True)
    assert not ok and "HSRP Upload" in message
    assert ws.rows[1][12] == ""

    row2 = make_customer(stored="")
    row2[8] = "No Vehicle Data"
    gateway2, ws2, _req2, _spreadsheet2 = make_gateway([row2])
    ok, message = gateway2.complete_rto_handover("1", "2026-11", 2, HMAC, True)
    assert not ok and "verification" in message.lower()
    assert ws2.rows[1][12] == ""

    row3 = make_customer(stored=HMAC)
    row3[8] = "No Vehicle Data"
    gateway3, ws3, _req3, _spreadsheet3 = make_gateway([row3])
    ok, message = gateway3.complete_rto_handover("1", "2026-11", 2, HMAC, False)
    assert not ok and "physical handover" in message.lower()
    assert ws3.rows[1][12] == ""


# ---- Existing approval worksheet: old-received request and Admin decision ----

def test_old_received_request_sets_pending_in_m_and_preserves_hmac_in_h():
    gateway, rto_ws, request_ws, spreadsheet = make_gateway([make_customer(stored=HMAC)])
    ok, message = gateway.request_rto_old_received("1", "2026-11", 2)
    assert ok, message
    assert rto_ws.rows[1][7] == HMAC
    assert rto_ws.rows[1][12] == "Old Received Approval Pending"
    assert request_ws.rows[1][7] == "Pending"
    assert request_ws.rows[1][6] == "RTO_OLD_RECEIVED|2026-11|1|2"
    assert len(spreadsheet.batch_requests) == 1
    ok, message = gateway.request_rto_old_received("1", "2026-11", 2)
    assert not ok and "already pending" in message


def test_admin_approval_sets_old_received_and_leaves_plate_hmac_unchanged():
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(stored=HMAC)])
    assert gateway.request_rto_old_received("1", "2026-11", 2)[0]
    approvals, error = gateway.list_rto_old_received_approvals()
    assert not error and len(approvals) == 1
    assert approvals[0]["entry_month"] == "2026-11"
    assert approvals[0]["bike_sales_number"] == "1"
    assert approvals[0]["customer_name"] == "Test Customer"
    assert approvals[0]["phone_number"] == "09876543210"
    assert approvals[0]["registration_number"] == "TN51BB2007"
    assert approvals[0]["chassis_number"] == "CHASSIS-123"
    assert approvals[0]["request_status"] == "Old Received Approval Pending"
    assert approvals[0]["approval_metadata_available"] is True
    ok, message = gateway.decide_rto_old_received_approval(2, approve=True)
    assert ok, message
    assert rto_ws.rows[1][7] == HMAC
    assert rto_ws.rows[1][12] == "Old Received"
    assert request_ws.rows[1][7] == "Approved"



def test_admin_queue_uses_persisted_rto_status_even_when_audit_join_is_unavailable():
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(stored=HMAC, status="Old Received Approval Pending")])

    def fail_audit_read(range_name):
        if range_name == "A:I":
            raise RuntimeError("simulated approval audit read failure")
        return FakeWorksheet.get(request_ws, range_name)

    request_ws.get = fail_audit_read
    approvals, error = gateway.list_rto_old_received_approvals()
    assert not error
    assert len(approvals) == 1
    assert approvals[0]["customer_row_number"] == 2
    assert approvals[0]["customer_name"] == "Test Customer"
    assert approvals[0]["approval_metadata_available"] is False
    # The request remains visible, but approval is not enabled without the audit
    # data required to enforce the existing self-approval policy.
    assert approvals[0]["request_row_number"] is None
    assert rto_ws.rows[1][7] == HMAC


def test_admin_queue_role_matching_is_case_insensitive(monkeypatch):
    from types import SimpleNamespace
    gateway, _rto_ws, _request_ws, _spreadsheet = make_gateway([make_customer(stored=HMAC, status="Old Received Approval Pending")])
    monkeypatch.setattr(google_sheet, "_has_live_streamlit_context", lambda: True)
    monkeypatch.setattr(google_sheet, "st", SimpleNamespace(session_state={
        "logged_in": True, "role": "aDmIn", "user_id": "admin-1",
        "employee_name": "Admin One", "_employee_access": {"permissions": []},
    }))
    approvals, error = gateway.list_rto_old_received_approvals()
    assert not error
    assert len(approvals) == 1


def test_admin_queue_monthly_identity_does_not_merge_same_serial_across_months():
    october = make_customer(month="2026-10", status="Old Received Approval Pending", stored=HMAC)
    november = make_customer(month="2026-11", status="Old Received Approval Pending", stored=HMAC)
    november[1] = "November Customer"
    gateway, _rto_ws, _request_ws, _spreadsheet = make_gateway([october, november])
    # Add an audit row only for November; queue must still show both distinct
    # RTO records, keyed by their month and actual physical worksheet row.
    ok, message = gateway.request_rto_old_received("1", "2026-10", 2)
    assert not ok  # Already pending in the seeded October row; no duplicate request.
    # A direct pending row without a matching audit remains visible but disabled.
    approvals, error = gateway.list_rto_old_received_approvals()
    assert not error
    identities = {(x["entry_month"], x["bike_sales_number"], x["customer_row_number"]) for x in approvals}
    assert identities == {("2026-10", "1", 2), ("2026-11", "1", 3)}


def test_old_received_admin_approval_can_complete_without_hmac_and_keeps_h_column_blank():
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(stored="")])
    assert gateway.request_rto_old_received("1", "2026-11", 2)[0]
    ok, message = gateway.decide_rto_old_received_approval(2, approve=True)
    assert ok, message
    assert rto_ws.rows[1][7] == ""
    assert rto_ws.rows[1][12] == "Old Received"
    record = {
        "HSRP Upload": "OK", "Plate Received": "", "Application Status": "Submitted",
        "Customer Received": "Old Received", "RC Download": "Pending",
    }
    assert can_unlock_rc({**record, "RC Download": "Pending"})



def test_admin_approved_old_receipt_without_hmac_allows_application_and_rc_stage_updates():
    row = make_customer(stored="", status="Old Received")
    gateway, rto_ws, _request_ws, _spreadsheet = make_gateway([row])
    ok, message = gateway.update_rto_record("1", "2026-11", 2, {"RC Download": "OK"})
    assert ok, message
    assert rto_ws.rows[1][7] == ""
    assert rto_ws.rows[1][9] == "OK"
    assert rto_ws.rows[1][12] == "Old Received"

def test_old_received_request_requires_hsrp_upload_ok():
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(hsrp="Pending")])
    ok, message = gateway.request_rto_old_received("1", "2026-11", 2)
    assert not ok and "HSRP Upload" in message
    assert rto_ws.rows[1][12] == ""
    assert len(request_ws.rows) == 1

def test_admin_approval_rechecks_hsrp_is_still_ok():
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(stored="")])
    assert gateway.request_rto_old_received("1", "2026-11", 2)[0]
    # Simulate an external/manual HSRP downgrade after the request was created.
    rto_ws.rows[1][6] = "Pending"
    ok, message = gateway.decide_rto_old_received_approval(2, approve=True)
    assert not ok and "HSRP Upload must remain OK" in message
    assert rto_ws.rows[1][7] == ""
    assert rto_ws.rows[1][12] == "Old Received Approval Pending"
    assert request_ws.rows[1][7] == "Pending"


def test_admin_rejection_returns_customer_to_pending_and_preserves_hmac():
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(stored=HMAC)])
    assert gateway.request_rto_old_received("1", "2026-11", 2)[0]
    ok, message = gateway.decide_rto_old_received_approval(2, approve=False)
    assert ok, message
    assert rto_ws.rows[1][7] == HMAC
    assert rto_ws.rows[1][12] == "Pending"
    assert request_ws.rows[1][7] == "Rejected"


def test_admin_cannot_approve_own_request_without_explicit_permission(monkeypatch):
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(stored=HMAC)])
    assert gateway.request_rto_old_received("1", "2026-11", 2)[0]
    request_ws.rows[1][5] = "test-admin"
    ok, message = gateway.decide_rto_old_received_approval(2, approve=True)
    assert not ok and "own old-received request" in message
    assert rto_ws.rows[1][12] == "Old Received Approval Pending"
    assert rto_ws.rows[1][7] == HMAC


def test_non_admin_cannot_load_or_decide_approval_when_streamlit_context_is_live(monkeypatch):
    from types import SimpleNamespace
    gateway, rto_ws, request_ws, _spreadsheet = make_gateway([make_customer(stored=HMAC)])
    assert gateway.request_rto_old_received("1", "2026-11", 2)[0]
    monkeypatch.setattr(google_sheet, "_has_live_streamlit_context", lambda: True)
    monkeypatch.setattr(google_sheet, "st", SimpleNamespace(session_state={
        "logged_in": True, "role": "Staff", "user_id": "staff-2",
        "employee_name": "Staff Two", "_employee_access": {"permissions": []},
    }))
    items, error = gateway.list_rto_old_received_approvals()
    assert items == [] and "Only an authorized Admin" in error
    ok, message = gateway.decide_rto_old_received_approval(2, approve=True)
    assert not ok and "Only an authorized Admin" in message
    assert rto_ws.rows[1][12] == "Old Received Approval Pending"


# ---- Acknowledgement and the two distinct reports ----

def test_acknowledgement_is_a4_contains_required_fields_and_excludes_secrets():
    record = {
        "Customer Name": "Test Customer", "Phone Number": "09876543210",
        "Registration Number": "TN51BB2007", "Chassis Number": "CHASSIS-123",
        "HSRP Upload": "OK", "Plate Received": HMAC,
        "Application Status": "Submitted", "Customer Received": "Pending",
    }
    original = dict(record)
    pdf = build_customer_acknowledgement_pdf(record, datetime.fromisoformat("2026-12-25T12:00:00+05:30"))
    assert pdf.startswith(b"%PDF")
    assert record == original
    import pdfplumber
    with pdfplumber.open(BytesIO(pdf)) as reader:
        assert len(reader.pages) == 1
        page = reader.pages[0]
        text = page.extract_text() or ""
        assert page.width == pytest.approx(595.3, abs=1.0)
        assert page.height == pytest.approx(841.9, abs=1.0)
    for expected in ["SELVA MOTORS", "CUSTOMER NUMBER PLATE RECEIVED ACKNOWLEDGEMENT",
                     "Test Customer", "09876543210", "TN51BB2007", "CHASSIS-123",
                     "Number Plate Received", "Date:", "CUSTOMER SIGNATURE", "AUTHORIZED SIGNATURE"]:
        assert expected in text
    for prohibited in ["RTO Registration Fee", "RTO Fee", "Registration Fee", "₹400", "Rs. 400"]:
        assert prohibited.casefold() not in text.casefold()
    assert CODE not in text and HMAC not in text


def test_acknowledgement_allows_no_vehicle_data_without_fabricating_registration():
    record = {
        "Customer Name": "Test Customer", "Phone Number": "09876543210",
        "Registration Number": "", "Chassis Number": "CHASSIS-123",
        "HSRP Upload": "OK", "Plate Received": HMAC,
        "Application Status": "No Vehicle Data", "Customer Received": "Pending",
    }
    original = dict(record)
    pdf = build_customer_acknowledgement_pdf(
        record, datetime.fromisoformat("2026-12-29T10:00:00+05:30")
    )
    assert pdf.startswith(b"%PDF")
    assert record == original
    import pdfplumber
    with pdfplumber.open(BytesIO(pdf)) as reader:
        assert len(reader.pages) == 1
        text = reader.pages[0].extract_text() or ""
    assert "Test Customer" in text
    assert "09876543210" in text
    assert "CHASSIS-123" in text
    assert "Registration Number" in text
    assert "TN51BB2007" not in text
    assert CODE not in text and HMAC not in text
    assert not can_unlock_rc(dict(record, **{"Customer Received": "Received", "RC Download": "Pending"}))


def test_acknowledgement_still_requires_registration_for_other_application_statuses():
    record = {
        "Customer Name": "Test Customer", "Phone Number": "09876543210",
        "Registration Number": "", "Chassis Number": "CHASSIS-123",
        "HSRP Upload": "OK", "Plate Received": HMAC,
        "Application Status": "Submitted", "Customer Received": "Pending",
    }
    with pytest.raises(ValueError, match="Registration Number"):
        build_customer_acknowledgement_pdf(record)
    for key, value in [("HSRP Upload", "Pending"), ("Plate Received", "Pending"),
                       ("Application Status", "Unknown")]:
        changed = dict(record, **{key: value})
        changed["Registration Number"] = "TN51BB2007"
        with pytest.raises(ValueError):
            build_customer_acknowledgement_pdf(changed)


def test_excel_report_includes_only_arrived_not_received_hmac_records_by_physical_identity():
    october = customer_record("1", "2026-10", 2, "October One")
    november = customer_record("1", "2026-11", 3, "November One")
    not_hsrp_ready = customer_record("2", "2026-11", 4, "HSRP Pending", hsrp="Pending")
    already_arrived = customer_record("3", "2026-11", 5, "Already Arrived", stored=HMAC)
    old_pending = customer_record("4", "2026-11", 6, "Old Approval Pending", status="Old Received Approval Pending")
    old_approved = customer_record("5", "2026-11", 7, "Old Received Approved", status="Old Received")
    records = [october, november, not_hsrp_ready, already_arrived, old_pending, old_approved, dict(october)]
    excel = build_pending_plate_arrivals_excel(records)
    from openpyxl import load_workbook
    workbook = load_workbook(BytesIO(excel), data_only=True)
    sheet = workbook.active
    assert [sheet.cell(row=5, column=col).value for col in range(1, 4)] == [
        "Customer Name", "Chassis Number", "Registration Number"
    ]
    names = [sheet.cell(row=row, column=1).value for row in range(6, sheet.max_row + 1)]
    assert names == ["October One", "November One"]
    all_text = " ".join(str(cell.value or "") for row in sheet.iter_rows() for cell in row)
    assert CODE not in all_text and HMAC not in all_text


def test_pdf_filter_requires_valid_hmac_and_normalized_pending_status_preserving_each_physical_record():
    from rto_module import _customer_collection_pending_records
    october = customer_record("1", "2026-10", 2, "October Pending", stored=HMAC, status=" pending ")
    november = customer_record("1", "2026-11", 3, "November Pending", stored=HMAC, status="Pending")
    no_hmac = customer_record("2", "2026-11", 4, "Blank Fingerprint", stored="", status="Pending")
    invalid_hmac = customer_record("3", "2026-11", 5, "Invalid Fingerprint", stored="v1:not-a-real-digest", status="Pending")
    duplicate_a = customer_record("4", "2026-11", 6, "Duplicate Identity A", stored=HMAC, status="Pending")
    duplicate_b = customer_record("4", "2026-11", 7, "Duplicate Identity B", stored=HMAC, status="Pending")
    wrong_status = customer_record("5", "2026-11", 8, "Approval Queue", stored=HMAC, status="Old Received Approval Pending")
    results = _customer_collection_pending_records([
        october, november, no_hmac, invalid_hmac, duplicate_a, duplicate_b, wrong_status,
    ])
    assert [row["Customer Name"] for row in results] == [
        "October Pending", "November Pending", "Duplicate Identity A", "Duplicate Identity B",
    ]


def test_pending_pdf_empty_state_is_explicit_and_does_not_leak_hmac():
    import pdfplumber
    rows = [
        customer_record("1", "2026-11", 2, "Not Arrived", stored="", status="Pending"),
        customer_record("2", "2026-11", 3, "Already Received", stored=HMAC, status="Received"),
    ]
    pdf = build_customer_collection_pending_pdf(rows)
    with pdfplumber.open(BytesIO(pdf)) as reader:
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert " ".join(text.split()).find(
        "No customers are currently waiting to collect their number plates."
    ) >= 0
    assert "Pending Collection" not in text
    assert CODE not in text and HMAC not in text



def test_pending_pdf_escapes_customer_text_without_changing_report_filter():
    import pdfplumber
    customer = customer_record("10", "2026-11", 11, "A&B Motors <Customer>", stored=HMAC, status="Pending")
    pdf = build_customer_collection_pending_pdf([customer])
    with pdfplumber.open(BytesIO(pdf)) as reader:
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "A&B Motors <Customer>" in text
    assert "Registration Number" in text and "Phone Number" in text
    assert HMAC not in text and CODE not in text

def test_pending_pdf_paginates_and_keeps_monthly_serial_reuse_separate():
    import pdfplumber
    rows = []
    for i in range(65):
        rows.append(customer_record(str(i + 1), "2026-11", i + 2, f"Pending Customer {i + 1:02d}", stored=HMAC, status="Pending"))
    # Same serial is valid once again in another month and must not be removed.
    rows.append(customer_record("1", "2026-10", 90, "October Serial One", stored=HMAC, status="Pending"))
    pdf = build_customer_collection_pending_pdf(rows)
    with pdfplumber.open(BytesIO(pdf)) as reader:
        pages = [page.extract_text() or "" for page in reader.pages]
    combined = "\n".join(pages)
    assert len(pages) >= 2
    assert "Pending Customer 65" in combined
    assert "October Serial One" in combined
    assert all(f"Page {index}" in page for index, page in enumerate(pages, start=1))
    assert CODE not in combined and HMAC not in combined


def test_pdf_report_includes_only_arrived_and_customer_pending_records():
    pending = customer_record("1", "2026-11", 2, "Pending Collection", stored=HMAC, status="Pending")
    received = customer_record("2", "2026-11", 3, "Already Received", stored=HMAC, status="Received")
    old_received = customer_record("3", "2026-11", 4, "Old Received", stored=HMAC, status="Old Received")
    approval_pending = customer_record("4", "2026-11", 5, "Approval Pending", stored=HMAC, status="Old Received Approval Pending")
    no_code = customer_record("5", "2026-11", 6, "No HMAC", stored="", status="Pending")
    records = [pending, received, old_received, approval_pending, no_code, dict(pending)]
    pdf = build_customer_collection_pending_pdf(records)
    import pdfplumber
    with pdfplumber.open(BytesIO(pdf)) as reader:
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Pending Collection" in text
    for excluded in ["Already Received", "Old Received", "Approval Pending", "No HMAC"]:
        assert excluded not in text
    assert CODE not in text and HMAC not in text
    assert "Registration Number" in text and "Phone Number" in text
