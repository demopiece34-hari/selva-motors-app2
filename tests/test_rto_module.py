from pathlib import Path
import sys
from datetime import date
import threading
from io import BytesIO
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import google_sheet
from rto_plate_code import calculate_code_hmac
TEST_HMAC = calculate_code_hmac("IA0049527293", b"test-key-for-rto-hmac-at-least-32-bytes")

from google_sheet import (GoogleSheetsAccess, RTO_COLUMNS, RTO_PRE_DATE_COLUMNS, RTO_PRE_MONTH_COLUMNS,
    RTO_V1_PRE_DATE_COLUMNS, RTO_V1_PRE_MONTH_COLUMNS, RTO_V2_COLUMNS, LEGACY_RTO_COLUMNS, RTO_INTERLEAVED_CUSTOMER_COLUMNS)
from rto_module import (
    RTO_COLUMNS as UI_RTO_COLUMNS, pending_fields, is_completed, pending_counts,
    pending_task_total, _find_matches, _find_month_scoped_matches, _normalize_search_value,
    _records_from_frame, parse_record_date,
    record_age_days, followup_priority, aging_group, next_pending_step, enrich_record,
    duplicate_records, _summary_metrics, _select_report_records, build_rto_pdf,
    monthly_records, monthly_summary, month_name, parse_month_year,
    parse_entry_month, format_entry_month, add_month_display_serials,
    next_monthly_bike_sales_number, record_identity, filter_records_by_matching_identity,
)
import pandas as pd


class WorksheetNotFound(Exception):
    pass


class FakeRtoWorksheet:
    def __init__(self, rows=None, cols=13):
        self.id = 55
        self.rows = [list(row) for row in (rows or [])]
        self.col_count = cols
        self.get_calls = []
        self.row_values_calls = 0
        self.append_calls = 0
        self.batch_calls = []
        self.batch_get_calls = []
        self.update_calls = []

    def row_values(self, row):
        self.row_values_calls += 1
        return list(self.rows[row - 1]) if row <= len(self.rows) else []

    def update(self, range_name, values, **kwargs):
        self.update_calls.append(range_name)
        if range_name in {"A1:J1", "A1:K1", "A1:L1", "A1:M1"}:
            while len(self.rows) < 1:
                self.rows.append([])
            self.rows[0] = list(values[0])
            return {"updatedData": {"values": [list(values[0])]}}
        m = __import__('re').match(r"([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?", range_name)
        letters, row_str, _end_letters, end_row_str = m.groups()
        col = 0
        for char in letters:
            col = col * 26 + ord(char) - 64
        start_row = int(row_str)
        end_row = int(end_row_str or row_str)
        for offset, row_values in enumerate(values):
            target_row = start_row + offset
            while len(self.rows) < target_row:
                self.rows.append([])
            while len(self.rows[target_row - 1]) < col:
                self.rows[target_row - 1].append("")
            self.rows[target_row - 1][col - 1] = row_values[0] if row_values else ""
        first_value = values[0][0] if values and values[0] else ""
        return {"updatedData": {"values": [[first_value]]}}

    def col_values(self, col):
        return [row[col - 1] if len(row) >= col else "" for row in self.rows]

    def get(self, range_name):
        self.get_calls.append(range_name)
        start, end = range_name.split(":") if ":" in range_name else (range_name, range_name)
        def colnum(label):
            n = 0
            for char in label:
                if char.isalpha():
                    n = n * 26 + ord(char.upper()) - 64
            return n
        import re
        start_match = re.match(r"([A-Z]+)(\d*)", start)
        end_match = re.match(r"([A-Z]+)(\d*)", end)
        start_col = colnum(start_match.group(1))
        end_col = colnum(end_match.group(1))
        start_row = int(start_match.group(2) or 1)
        end_row = int(end_match.group(2) or len(self.rows))
        return [row[start_col-1:end_col] for row in self.rows[start_row-1:end_row]]

    def batch_get(self, ranges):
        self.batch_get_calls.append(list(ranges))
        return [self.get(range_name) for range_name in ranges]

    def append_row(self, values, **kwargs):
        self.rows.append(list(values))
        self.append_calls += 1
        row_number = len(self.rows)
        return {"updates": {"updatedRange": f"rto!A{row_number}:M{row_number}"}}

    def add_cols(self, amount):
        self.col_count += amount

    def batch_update(self, data, **kwargs):
        self.batch_calls.append((data, kwargs))
        for item in data:
            m = __import__('re').match(r"([A-Z]+)(\d+)", item["range"])
            letters, row_str = m.groups()
            col = 0
            for char in letters:
                col = col * 26 + ord(char) - 64
            row_number = int(row_str)
            while len(self.rows) < row_number:
                self.rows.append([])
            while len(self.rows[row_number-1]) < col:
                self.rows[row_number-1].append("")
            self.rows[row_number-1][col-1] = item["values"][0][0]


class FakeSpreadsheet:
    def __init__(self):
        self.sheets = {}
        self.batch_requests = []

    def worksheet(self, name):
        if name not in self.sheets:
            raise WorksheetNotFound(name)
        return self.sheets[name]

    def add_worksheet(self, title, rows, cols):
        assert title == "rto"
        assert cols == 13
        ws = FakeRtoWorksheet(cols=cols)
        self.sheets[title] = ws
        return ws

    def batch_update(self, body):
        self.batch_requests.append(body)
        for item in body["requests"]:
            if "insertDimension" in item:
                request = item["insertDimension"]
                assert request["range"]["dimension"] == "COLUMNS"
                start = request["range"]["startIndex"]
                assert request["range"]["endIndex"] == start + 1
                self.sheets["rto"].insert_column(start)
            elif "moveDimension" in item:
                request = item["moveDimension"]
                source = request["source"]
                assert source["dimension"] == "COLUMNS"
                start, end = source["startIndex"], source["endIndex"]
                destination = request["destinationIndex"]
                width = end - start
                insert_at = destination - width if destination > start else destination
                for row in self.sheets["rto"].rows:
                    moved = row[start:end]
                    del row[start:end]
                    row[insert_at:insert_at] = moved
            else:
                raise AssertionError(f"Unsupported fake Sheets request: {item}")


# Add the grid insertion operation used by legacy migration.
def _insert_column(self, index):
    for row in self.rows:
        while len(row) < index:
            row.append("")
        row.insert(index, "")
    self.col_count += 1
FakeRtoWorksheet.insert_column = _insert_column


class FakeClient:
    def __init__(self):
        self.spreadsheet = FakeSpreadsheet()

    def open_by_key(self, spreadsheet_id):
        return self.spreadsheet


def make_record(bike_no="SM001"):
    return {
        "Bike Sales Number": bike_no,
        "Customer Name": "Harish",
        "Phone Number": "09876543210",
        "Chassis Number": "",
        "VAHAN Application Number": "",
        "Registration Number": "",
        "HSRP Upload": "",
        "Plate Received": "",
        "Application Status": "",
        "Customer Received": "",
        "RC Download": "Pending",
        "RTO Record Date": "",
        "RTO Entry Month": "2026-11",
    }


def make_completed_record(bike_no="SM100", record_date="2026-12-12"):
    row = make_record(bike_no)
    row.update({
        "Chassis Number": "CH100", "VAHAN Application Number": "VAHAN100",
        "Registration Number": "TN51AB0100", "HSRP Upload": "OK",
        "Plate Received": TEST_HMAC, "Application Status": "Submitted",
        "Customer Received": "Received", "RC Download": "OK",
        "RTO Record Date": record_date,
    })
    return row


def test_rto_schema_is_exactly_thirteen_columns_and_same_order_in_ui_and_gateway():
    assert len(RTO_COLUMNS) == 13
    assert UI_RTO_COLUMNS == RTO_COLUMNS
    assert RTO_COLUMNS == [
        "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number", "HSRP Upload",
        "Plate Received", "Application Status", "RC Download",
        "RTO Record Date", "RTO Entry Month", "Customer Received",
    ]


def test_pending_workflow_and_no_vehicle_data_never_completes():
    record = make_record()
    assert next_pending_step(record) == "Initial Details Pending"
    assert "Chassis Number" in pending_fields(record)
    record.update({"Chassis Number": "CH1", "VAHAN Application Number": "V1"})
    assert next_pending_step(record) == "Registration Number Pending"
    record.update({"Registration Number": "TN01AB0001", "HSRP Upload": "OK"})
    assert next_pending_step(record) == "Plate Received Pending"
    record["Plate Received"] = TEST_HMAC
    assert next_pending_step(record) == "Application Status Pending"
    record["Application Status"] = "No Vehicle Data"
    assert next_pending_step(record) == "No Vehicle Data Follow-up"
    assert "No Vehicle Data Follow-up" in pending_fields(record)
    record["RC Download"] = "OK"
    assert not is_completed(record)



def test_old_received_approval_exception_replaces_missing_hmac_without_claiming_plate_code_was_registered():
    approval_pending = make_record("1")
    approval_pending.update({"Customer Name": "A", "Phone Number": "1", "Chassis Number": "C",
                             "VAHAN Application Number": "V", "Registration Number": "TN51BB0001",
                             "HSRP Upload": "OK", "Customer Received": "Old Received Approval Pending",
                             "Application Status": "Submitted"})
    assert "Plate Received Pending" not in pending_fields(approval_pending)
    assert "Old Received Approval Pending" in pending_fields(approval_pending)
    assert next_pending_step(approval_pending) == "Old Received Approval Pending"
    approved = dict(approval_pending)
    approved["Customer Received"] = "Old Received"
    assert "Plate Received Pending" not in pending_fields(approved)
    assert "Customer Received Pending" not in pending_fields(approved)
    assert next_pending_step(approved) == "RC Download Pending"
    assert enrich_record(approved)["Plate Received"] == "Old Received Approved"

def test_completed_requires_all_fields_and_valid_application_status():
    row = make_completed_record()
    assert is_completed(row)
    row["Application Status"] = "Data Already Submitted"
    assert is_completed(row)
    row["Application Status"] = "No Vehicle Data"
    assert not is_completed(row)
    row["Application Status"] = "Submitted"
    row["Registration Number"] = ""
    assert not is_completed(row)


def test_record_date_age_priority_boundaries_and_aging_groups():
    today = date(2026, 12, 12)
    expected = [
        (0, "Normal", "0–3 Days"),
        (3, "Normal", "0–3 Days"),
        (4, "Medium", "4–7 Days"),
        (7, "Medium", "4–7 Days"),
        (8, "High", "8–14 Days"),
        (14, "High", "8–14 Days"),
        (15, "Critical", "15+ Days"),
    ]
    for age, priority, group in expected:
        row = make_record()
        row["RTO Record Date"] = (today.fromordinal(today.toordinal() - age)).isoformat()
        assert record_age_days(row, today=today) == age
        assert followup_priority(row, today=today) == priority
        assert aging_group(row, today=today) == group
    unavailable = make_record()
    assert record_age_days(unavailable, today=today) is None
    assert followup_priority(unavailable, today=today) == "Date Unavailable"
    assert aging_group(unavailable, today=today) == "Date Unavailable"


def test_date_parser_rejects_invalid_and_future_date_without_inventing_age():
    assert parse_record_date("2026-12-12") == date(2026, 12, 12)
    assert parse_record_date("12-12-2026") is None
    assert parse_record_date("2026-02-30") is None
    assert parse_record_date("2099-01-01") is None


def test_month_end_and_year_end_age_calculation():
    row = make_record()
    row["RTO Record Date"] = "2026-01-31"
    assert record_age_days(row, today=date(2026, 2, 1)) == 1
    row["RTO Record Date"] = "2025-12-31"
    assert record_age_days(row, today=date(2026, 1, 1)) == 1


def test_duplicate_detection_ignores_blanks_normalizes_case_and_keeps_all_matches():
    a = make_record("SM001")
    b = make_record("SM002")
    a["Chassis Number"] = "CH123"
    b["Chassis Number"] = " ch123 "
    a["Registration Number"] = "TN51AB0012"
    b["Registration Number"] = "tn51ab0012"
    groups = duplicate_records([a, b])
    assert {g["Field"] for g in groups} == {"Chassis Number", "Registration Number"}
    assert all(len(g["Records"]) == 2 for g in groups)


def test_search_exact_identifier_results_are_ranked_before_partials_and_keep_leading_zeroes():
    a = make_record("SM001")
    b = make_record("SM010")
    a["Phone Number"] = "09876543210"
    b["Phone Number"] = "9876500000"
    result = _find_matches([b, a], "SM001")
    assert result[0]["Bike Sales Number"] == "SM001"
    assert _find_matches([a], "09876543210") == [a]




def test_quick_search_bike_sales_number_is_month_and_year_scoped():
    october = make_record("1")
    october.update({"RTO Entry Month": "2026-10", "Customer Name": "October Customer", "_row_number": 2})
    november = make_record("1")
    november.update({"RTO Entry Month": "2026-11", "Customer Name": "November Customer", "_row_number": 3})
    december = make_record("1")
    december.update({"RTO Entry Month": "2026-12", "Customer Name": "December Customer", "_row_number": 4})
    november_2027 = make_record("1")
    november_2027.update({"RTO Entry Month": "2027-11", "Customer Name": "November 2027 Customer", "_row_number": 5})
    records = [october, november, december, november_2027]
    assert [r["Customer Name"] for r in _find_month_scoped_matches(records, "2026-10", "Bike Sales Number", "1")] == ["October Customer"]
    assert [r["Customer Name"] for r in _find_month_scoped_matches(records, "2026-11", "Bike Sales Number", "1")] == ["November Customer"]
    assert [r["Customer Name"] for r in _find_month_scoped_matches(records, "2026-12", "Bike Sales Number", "1")] == ["December Customer"]
    assert [r["Customer Name"] for r in _find_month_scoped_matches(records, "2027-11", "Bike Sales Number", "1")] == ["November 2027 Customer"]
    assert _find_month_scoped_matches(records, "2026-09", "Bike Sales Number", "1") == []


def test_quick_search_preserves_leading_zeroes_and_legacy_numeric_cells():
    padded = make_record("001")
    padded.update({"RTO Entry Month": "2026-11", "_row_number": 2})
    numeric_cell = make_record("1.0")
    numeric_cell.update({"RTO Entry Month": "2026-11", "_row_number": 3})
    records = [padded, numeric_cell]
    assert [r["Bike Sales Number"] for r in _find_month_scoped_matches(records, "2026-11", "Bike Sales Number", "001")] == ["001"]
    assert [r["Bike Sales Number"] for r in _find_month_scoped_matches(records, "2026-11", "Bike Sales Number", "1")] == ["1.0"]
    assert _normalize_search_value("Bike Sales Number", "001") == "001"


def test_quick_search_customer_name_exact_then_partial_and_only_selected_month():
    partial = make_record("2")
    partial.update({"RTO Entry Month": "2026-11", "Customer Name": "Hari Kumar", "_row_number": 2})
    exact = make_record("3")
    exact.update({"RTO Entry Month": "2026-11", "Customer Name": "Hari", "_row_number": 3})
    other_month = make_record("4")
    other_month.update({"RTO Entry Month": "2026-10", "Customer Name": "Hari Kumar", "_row_number": 4})
    matches = _find_month_scoped_matches([partial, exact, other_month], "2026-11", "Customer Name", "  HARI  ")
    assert [r["Bike Sales Number"] for r in matches] == ["3", "2"]
    assert [r["_search_match_kind"] for r in matches] == ["Exact match", "Partial match"]


def test_quick_search_phone_normalizes_only_common_formatting_and_keeps_leading_zero():
    row = make_record("1")
    row.update({"RTO Entry Month": "2026-11", "Phone Number": "+91 (09876) 543-210", "_row_number": 2})
    matches = _find_month_scoped_matches([row], "2026-11", "Phone Number", "+9109876543210")
    assert len(matches) == 1
    assert matches[0]["Phone Number"] == "+91 (09876) 543-210"
    partial = _find_month_scoped_matches([row], "2026-11", "Phone Number", "9876543210")
    assert len(partial) == 1
    assert partial[0]["_search_match_kind"] == "Partial match"


def test_quick_search_chassis_partial_is_explicit_and_other_identifiers_are_exact():
    row = make_record("1")
    row.update({"RTO Entry Month": "2026-11", "Chassis Number": "MALABC123456", "VAHAN Application Number": "VAHAN-0012", "Registration Number": "TN51AB0012", "_row_number": 2})
    assert _find_month_scoped_matches([row], "2026-11", "Chassis Number", "ABC") == []
    assert len(_find_month_scoped_matches([row], "2026-11", "Chassis Number", "ABC", allow_partial_chassis=True)) == 1
    assert _find_month_scoped_matches([row], "2026-11", "VAHAN Application Number", "0012") == []
    assert len(_find_month_scoped_matches([row], "2026-11", "VAHAN Application Number", "vahan-0012")) == 1
    assert len(_find_month_scoped_matches([row], "2026-11", "Registration Number", "tn51ab0012")) == 1


def test_quick_search_rejects_blank_invalid_period_and_unknown_search_type():
    row = make_record("1")
    row.update({"RTO Entry Month": "2026-11", "_row_number": 2})
    assert _find_month_scoped_matches([row], "2026-11", "Bike Sales Number", "   ") == []
    assert _find_month_scoped_matches([row], "November 2026", "Bike Sales Number", "1") == []
    assert _find_month_scoped_matches([row], "2026-11", "Unknown Field", "1") == []


def test_records_from_sorted_frame_use_original_physical_worksheet_row_map():
    rows = [make_record("10"), make_record("2"), make_record("1")]
    for i, row in enumerate(rows):
        row["RTO Entry Month"] = "2026-11"
    frame = pd.DataFrame(rows, columns=UI_RTO_COLUMNS)
    frame.index = [0, 1, 2]
    frame.attrs["rto_row_number_by_index"] = {0: 2, 1: 7, 2: 11}
    sorted_frame = frame.sort_values("Bike Sales Number")
    records = _records_from_frame(sorted_frame)
    assert [(r["Bike Sales Number"], r["_row_number"]) for r in records] == [("1", 11), ("10", 2), ("2", 7)]


def test_search_identity_keeps_month_and_physical_row_for_same_monthly_serial():
    october = make_record("1")
    october.update({"RTO Entry Month": "2026-10", "_row_number": 2})
    november = make_record("1")
    november.update({"RTO Entry Month": "2026-11", "_row_number": 3})
    assert record_identity(october) != record_identity(november)
    assert len(_find_month_scoped_matches([october, november], "2026-10", "Bike Sales Number", "1")) == 1


def test_pending_counts_are_customer_counts_and_task_count_is_separate():
    incomplete = make_record("SM001")
    complete = make_completed_record("SM002")
    counts = pending_counts([incomplete, complete])
    assert counts["Initial Details Pending"] == 1
    assert counts["VAHAN Application Number Pending"] == 1
    assert counts["Registration Number Pending"] == 1
    assert counts["HSRP Pending"] == 1
    assert counts["RC Download Pending"] == 1
    assert pending_task_total([incomplete, complete]) == len(pending_fields(incomplete))
    metrics = _summary_metrics([incomplete, complete], today=date(2026, 12, 12))
    assert metrics["Total RTO Records"] == 2
    assert metrics["Total Pending Customers"] == 1
    assert metrics["Completed RTO Records"] == 1


def test_reports_filters_use_same_completion_rules_and_include_no_vehicle_followup():
    incomplete = make_record("SM001")
    no_vehicle = make_record("SM002")
    no_vehicle["Application Status"] = "No Vehicle Data"
    completed = make_completed_record("SM003")
    assert [r["Bike Sales Number"] for r in _select_report_records([incomplete, no_vehicle, completed], "No Vehicle Data")] == ["SM002"]
    assert [r["Bike Sales Number"] for r in _select_report_records([incomplete, no_vehicle, completed], "RTO Completed")] == ["SM003"]


def test_frame_conversion_keeps_physical_row_mapping_and_ten_fields():
    row = make_record()
    frame = pd.DataFrame([row], index=[4])
    records = _records_from_frame(frame)
    assert records[0]["_row_number"] == 6
    assert len([key for key in records[0] if key in RTO_COLUMNS]) == 13


def test_new_worksheet_is_created_with_exact_thirteen_headers():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert ws.rows[0] == RTO_COLUMNS
    assert len(ws.rows[0]) == 13


def test_nine_column_sheet_adds_date_and_monthly_serial_headers_without_rewriting_rows():
    client = FakeClient()
    row = ["SM009", "Yogash", "09876500000", "CH009", "VAHAN009", "TN01AB0009", "OK", "Submitted", "Pending"]
    ws = FakeRtoWorksheet([RTO_V1_PRE_DATE_COLUMNS, row], cols=9)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1][0:7] == row[0:7]
    assert ws.rows[1][8] == "Submitted"  # old Application Status shifted to I
    assert ws.rows[1][9] == "Pending"   # original RC Download remains in J
    assert ws.col_count == 13


def test_legacy_eight_column_sheet_migrates_to_thirteen_without_losing_statuses():
    client = FakeClient()
    old_row = ["SM008", "Yogash", "09876500000", "CH008", "VAHAN008", "OK", "Submitted", "Pending"]
    ws = FakeRtoWorksheet([LEGACY_RTO_COLUMNS, old_row], cols=8)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1][0:7] == ["SM008", "Yogash", "09876500000", "CH008", "VAHAN008", "", "OK"]
    # Header migration does not guess status cells from a header-only read.
    # The next explicit snapshot read initializes the newly inserted fields.
    frame = gateway._read_rto_snapshot()
    assert frame.iloc[0]["HSRP Upload"] == "OK"
    assert frame.iloc[0]["Plate Received"] == ""
    assert frame.iloc[0]["Application Status"] == "Submitted"
    assert frame.iloc[0]["Customer Received"] == ""
    assert frame.iloc[0]["RC Download"] == "Pending"
    assert ws.col_count == 13
    assert len(client.spreadsheet.batch_requests) == 2


def test_twelve_column_schema_inserts_customer_received_and_preserves_plate_verification():
    client = FakeClient()
    old_row = ["SM012", "Existing", "09876500012", "CH012", "V012", "TN51AB0012", "OK", TEST_HMAC, "Submitted", "Pending", "2026-12-10", "2026-12"]
    ws = FakeRtoWorksheet([RTO_V2_COLUMNS, old_row], cols=12)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    frame = gateway._read_rto_snapshot()
    assert ws.col_count == 13
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1][7] == TEST_HMAC  # Valid HMAC remains in Plate Received.
    assert ws.rows[1][8] == "Submitted"
    assert ws.rows[1][9] == "Pending"   # Original RC Download remains in J (index 9).
    assert ws.rows[1][10] == "2026-12-10"  # Original Record Date remains in K.
    assert ws.rows[1][11] == "2026-12"
    assert len(ws.rows[1]) == 12  # Blank appended M is naturally omitted by a sparse Sheets row.
    assert frame.iloc[0]["Plate Received"] == TEST_HMAC
    assert frame.iloc[0]["Customer Received"] == ""



def test_interleaved_customer_received_column_is_moved_to_m_without_rewriting_customer_data():
    client = FakeClient()
    old_hmac = TEST_HMAC
    old_row = ["1", "Old Received", "09876543210", "CH1", "VA1", "TN51BB0001",
               "OK", old_hmac, "Submitted", "Old Received", "OK", "2026-11-01", "2026-11"]
    ws = FakeRtoWorksheet([RTO_INTERLEAVED_CUSTOMER_COLUMNS, old_row], cols=13)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1] == ["1", "Old Received", "09876543210", "CH1", "VA1", "TN51BB0001",
                          "OK", old_hmac, "Submitted", "OK", "2026-11-01", "2026-11", "Old Received"]
    move_requests = [request for batch in client.spreadsheet.batch_requests for request in batch["requests"] if "moveDimension" in request]
    assert len(move_requests) == 1
    assert move_requests[0]["moveDimension"]["source"]["startIndex"] == 9
    assert move_requests[0]["moveDimension"]["destinationIndex"] == 13

def test_one_rto_snapshot_uses_one_a_to_m_range_read_and_migrates_nine_col_header():
    client = FakeClient()
    customer = ["SM010", "Hari", "09876543210", "CH010", "V010", "TN51AB0010", "OK", "Submitted", "Pending"]
    ws = FakeRtoWorksheet([RTO_V1_PRE_DATE_COLUMNS, customer], cols=9)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    from google_sheet import reset_api_call_audit, get_api_call_audit
    reset_api_call_audit()
    old_st = google_sheet.st
    google_sheet.st = SimpleNamespace(session_state={"logged_in": True, "role": "Admin"})
    try:
        frame = gateway.read_sheet("rto", purpose="rto", columns=RTO_COLUMNS)
    finally:
        google_sheet.st = old_st
    assert ws.get_calls == ["H2:H", "A:M"]
    assert frame.iloc[0]["Registration Number"] == "TN51AB0010"
    assert frame.iloc[0]["RTO Record Date"] == ""
    reads = [event for event in get_api_call_audit() if event["sheet"] == "rto" and event["operation"] == "READ"]
    # First use performs a one-time header-only schema check and one bounded
    # A:M data snapshot; subsequent reads in this process use only A:M.
    assert len(reads) == 3
    assert [event["function"] for event in reads] == ["worksheet.row_values", "worksheet.get", "worksheet.get"]
    reset_api_call_audit()
    gateway._read_rto_snapshot()
    subsequent_reads = [event for event in get_api_call_audit() if event["sheet"] == "rto" and event["operation"] == "READ"]
    assert len(subsequent_reads) == 1
    assert subsequent_reads[0]["function"] == "worksheet.get"
    assert ws.rows[0] == RTO_COLUMNS


def test_create_generates_ist_record_date_and_saves_selected_entry_month_in_thirteen_columns():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("1")
    row.pop("RTO Record Date")  # date is server-generated, not user input
    ok, message = gateway.create_rto_record(row)
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert len(ws.rows[1]) == 13
    assert ws.rows[1][7] == ""  # Plate Received is blank until a code is registered.
    assert ws.rows[1][9] == "Pending"  # RC Download remains at J.
    assert parse_record_date(ws.rows[1][10]) is not None
    assert ws.rows[1][11] == "2026-11"
    assert ws.rows[1][12] == ""


def test_month_scoped_bike_sales_serials_allow_same_number_in_different_months():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    november_one = make_record("1")
    november_one.pop("RTO Record Date")
    assert gateway.create_rto_record(november_one)[0]
    assert november_one["Bike Sales Number"] == "1"
    assert november_one["_row_number"] == 2

    november_two = make_record("2")
    november_two["Customer Name"] = "Second Customer"
    november_two.pop("RTO Record Date")
    assert gateway.create_rto_record(november_two)[0]
    assert november_two["Bike Sales Number"] == "2"

    december_one = make_record("1")
    december_one["Customer Name"] = "December Customer"
    december_one["RTO Entry Month"] = "2026-12"
    december_one.pop("RTO Record Date")
    assert gateway.create_rto_record(december_one)[0]
    assert december_one["Bike Sales Number"] == "1"

    ws = client.spreadsheet.sheets["rto"]
    assert [row[0] for row in ws.rows[1:]] == ["1", "2", "1"]
    assert [row[11] for row in ws.rows[1:]] == ["2026-11", "2026-11", "2026-12"]
    assert ws.rows[1][2] == "09876543210"  # leading zero phone remains text


def test_partial_update_keeps_original_date_and_updates_only_requested_cells():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("1")
    row.pop("RTO Record Date")
    assert gateway.create_rto_record(row)[0]
    ws = client.spreadsheet.sheets["rto"]
    original_date = ws.rows[1][10]
    ok, message = gateway.update_rto_record(row["Bike Sales Number"], row["RTO Entry Month"], row["_row_number"], {"Chassis Number": "CH123", "Registration Number": "TN51AB0012"})
    assert ok, message
    assert ws.rows[1][3] == "CH123"
    assert ws.rows[1][5] == "TN51AB0012"
    assert ws.rows[1][10] == original_date
    assert ws.rows[1][11] == "2026-11"
    assert "A2:M2" in ws.get_calls  # selected row only; never download the whole worksheet for one update
    assert "A:A" in ws.get_calls and "L:L" in ws.get_calls
    assert "D:D" in ws.get_calls and "F:F" in ws.get_calls
    assert len(ws.batch_calls[-1][0]) == 2  # only changed cells are written


def test_rto_create_uses_compact_validation_ranges_not_full_a_to_m_read():
    from google_sheet import reset_api_call_audit, get_api_call_audit
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("")
    row.pop("RTO Record Date")
    reset_api_call_audit()
    ok, message = gateway.create_rto_record(row)
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert ["A:A", "D:F", "L:L"] in ws.batch_get_calls
    assert "A:M" not in ws.get_calls
    validation_reads = [
        event for event in get_api_call_audit()
        if event["sheet"] == "rto" and event["purpose"] == "rto_create_validate"
    ]
    assert len(validation_reads) == 1
    assert validation_reads[0]["function"] == "worksheet.batch_get"


def test_rto_update_uses_targeted_row_and_needed_identifier_ranges_with_one_write():
    from google_sheet import reset_api_call_audit, get_api_call_audit
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("1")
    row.pop("RTO Record Date")
    assert gateway.create_rto_record(row)[0]
    ws = client.spreadsheet.sheets["rto"]
    reset_api_call_audit()

    ok, message = gateway.update_rto_record(
        row["Bike Sales Number"], row["RTO Entry Month"], row["_row_number"],
        {"Chassis Number": "CHANGED-ONLY"},
    )
    assert ok, message
    assert ws.rows[1][3] == "CHANGED-ONLY"
    assert ws.batch_get_calls[-2:] == [
        ["A2:M2", "A:A", "L:L", "D:D"],
        ["A2:M2", "A:A", "L:L", "D:D"],
    ]
    assert "A:M" not in ws.get_calls

    audit = [event for event in get_api_call_audit() if event["sheet"] == "rto"]
    update_reads = [event for event in audit if event["purpose"] == "rto_update_validate"]
    conflict_reads = [event for event in audit if event["purpose"] == "rto_update_conflict_check"]
    writes = [event for event in audit if event["operation"] == "WRITE"]
    assert len(update_reads) == 1 and update_reads[0]["function"] == "worksheet.batch_get"
    assert len(conflict_reads) == 1 and conflict_reads[0]["function"] == "worksheet.batch_get"
    assert len(writes) == 1 and writes[0]["purpose"] == "rto_partial_update"


def test_rto_update_rechecks_unique_identifiers_immediately_before_targeted_write():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    first = make_record("1")
    second = make_record("2")
    first.pop("RTO Record Date")
    second.pop("RTO Record Date")
    assert gateway.create_rto_record(first)[0]
    second["Customer Name"] = "Concurrent Customer"
    second["Chassis Number"] = "CHASSIS-OTHER"
    assert gateway.create_rto_record(second)[0]
    ws = client.spreadsheet.sheets["rto"]
    original_batch_get = ws.batch_get
    call_count = 0

    def batch_get_with_concurrent_change(ranges):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            # Simulate another staff member assigning the requested chassis
            # after initial validation but before this update's final check.
            ws.rows[2][3] = "CHASSIS-RACE"
        return original_batch_get(ranges)

    ws.batch_get = batch_get_with_concurrent_change
    ok, message = gateway.update_rto_record(
        first["Bike Sales Number"], first["RTO Entry Month"], first["_row_number"],
        {"Chassis Number": "CHASSIS-RACE"},
    )
    assert not ok and "appeared during the update" in message
    assert ws.rows[1][3] != "CHASSIS-RACE"
    assert ws.rows[2][3] == "CHASSIS-RACE"
    assert ws.batch_calls == []


def test_rto_update_does_not_scan_unique_identifier_columns_when_not_changed():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("1")
    row.pop("RTO Record Date")
    assert gateway.create_rto_record(row)[0]
    ws = client.spreadsheet.sheets["rto"]
    before = len(ws.batch_get_calls)
    ok, message = gateway.update_rto_record(
        row["Bike Sales Number"], row["RTO Entry Month"], row["_row_number"],
        {"HSRP Upload": "OK"},
    )
    assert ok, message
    ranges = ws.batch_get_calls[before]
    assert ranges == ["A2:M2", "A:A", "L:L"]


def test_update_duplicate_identifier_is_blocked_and_no_wrong_row_write_occurs():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    first = make_record("1"); first.pop("RTO Record Date")
    second = make_record("2"); second.pop("RTO Record Date")
    assert gateway.create_rto_record(first)[0]
    assert gateway.create_rto_record(second)[0]
    assert gateway.update_rto_record(first["Bike Sales Number"], first["RTO Entry Month"], first["_row_number"], {"Chassis Number": "CHDUP"})[0]
    ok, message = gateway.update_rto_record(second["Bike Sales Number"], second["RTO Entry Month"], second["_row_number"], {"Chassis Number": "CHDUP"})
    assert not ok and "Duplicate Chassis Number" in message


def test_manual_record_date_correction_requires_iso_date_and_is_targeted():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("1"); row.pop("RTO Record Date")
    assert gateway.create_rto_record(row)[0]
    ok, message = gateway.update_rto_record(row["Bike Sales Number"], row["RTO Entry Month"], row["_row_number"], {"RTO Record Date": "2026-12-01"})
    assert ok, message
    assert client.spreadsheet.sheets["rto"].rows[1][10] == "2026-12-01"
    ok, message = gateway.update_rto_record(row["Bike Sales Number"], row["RTO Entry Month"], row["_row_number"], {"RTO Record Date": "01-12-2026"})
    assert not ok and "YYYY-MM-DD" in message


def test_month_serials_restart_for_october_november_december_and_january():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)

    def add(period, customer):
        row = make_record("")
        row["Customer Name"] = customer
        row["RTO Entry Month"] = period
        row.pop("RTO Record Date", None)
        ok, message = gateway.create_rto_record(row)
        assert ok, message
        return row["Bike Sales Number"]

    assert add("2026-10", "October A") == "1"
    assert add("2026-10", "October B") == "2"
    assert add("2026-11", "November A") == "1"
    assert add("2026-12", "December A") == "1"
    assert add("2027-01", "January A") == "1"
    ws = client.spreadsheet.sheets["rto"]
    assert [(r[0], r[11]) for r in ws.rows[1:]] == [
        ("1", "2026-10"), ("2", "2026-10"), ("1", "2026-11"),
        ("1", "2026-12"), ("1", "2027-01"),
    ]


def test_next_month_serial_uses_maximum_not_record_count_and_preserves_leading_zero_data():
    client = FakeClient()
    ws = FakeRtoWorksheet([RTO_COLUMNS,
        ["1", "A", "0012345678", "", "", "", "OK", "", "", "Pending", "2026-10-01", "2026-10", ""],
        ["3", "C", "0012345679", "", "", "", "OK", "", "", "Pending", "2026-10-03", "2026-10", ""],
        ["1", "Nov", "0012345680", "", "", "", "OK", "", "", "Pending", "2026-11-01", "2026-11", ""],
    ], cols=13)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("")
    row["Customer Name"] = "October D"
    row["RTO Entry Month"] = "2026-10"
    row.pop("RTO Record Date", None)
    ok, message = gateway.create_rto_record(row)
    assert ok, message
    assert row["Bike Sales Number"] == "4"
    assert ws.rows[-1][2] == "09876543210"


def test_duplicate_detection_scopes_bike_sales_number_to_month_and_year():
    october = _month_row("1", "2026-10", row_number=2)
    november = _month_row("1", "2026-11", row_number=3)
    november_next_year = _month_row("1", "2027-11", row_number=4)
    assert not any(g["Field"].startswith("Bike Sales Number") for g in duplicate_records([october, november, november_next_year]))
    same_month_duplicate = _month_row("01", "2026-10", row_number=5)
    groups = duplicate_records([october, same_month_duplicate, november])
    bike_groups = [g for g in groups if g["Field"].startswith("Bike Sales Number")]
    assert len(bike_groups) == 1
    assert bike_groups[0]["Month"] == "2026-10"


def test_month_scoped_update_targets_exact_physical_row_when_same_serial_exists_in_another_month():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    october = make_record(""); october["Customer Name"] = "October Customer"; october["RTO Entry Month"] = "2026-10"; october.pop("RTO Record Date", None)
    november = make_record(""); november["Customer Name"] = "November Customer"; november["RTO Entry Month"] = "2026-11"; november.pop("RTO Record Date", None)
    assert gateway.create_rto_record(october)[0]
    assert gateway.create_rto_record(november)[0]
    assert october["Bike Sales Number"] == november["Bike Sales Number"] == "1"
    ok, message = gateway.update_rto_record("1", "2026-10", 2, {"Chassis Number": "CH-OCT"})
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert ws.rows[1][3] == "CH-OCT"
    assert ws.rows[2][3] == ""
    ok, message = gateway.update_rto_record("1", "2026-11", 2, {"Chassis Number": "WRONG-ROW"})
    assert not ok and "row verification failed" in message.lower()
    assert ws.rows[2][3] == ""


def test_concurrent_month_entries_share_process_lock_and_get_distinct_serials():
    from concurrent.futures import ThreadPoolExecutor
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    def create_customer(index):
        row = make_record("")
        row["Customer Name"] = f"Customer {index}"
        row["Phone Number"] = f"0987654{index:04d}"
        row.pop("RTO Record Date", None)
        return gateway.create_rto_record(row), row
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(create_customer, range(8)))
    assert all(ok for (ok, _message), _row in outcomes)
    serials = sorted(int(row["Bike Sales Number"]) for (_result, row) in outcomes)
    assert serials == list(range(1, 9))


def test_pdf_report_builds_multi_field_pdf_from_supplied_snapshot_without_gateway_reads():
    pending = make_record("SM001")
    completed = make_completed_record("SM002")
    records = [pending, completed]
    pdf = build_rto_pdf([pending], "All Pending Records", records)
    assert pdf.startswith(b"%PDF-")
    assert len(pdf) > 1200


def test_multi_page_pdf_repeats_table_heading_and_includes_last_customer():
    import pdfplumber
    rows = []
    for index in range(85):
        row = make_record(f"SM{index:04d}")
        row["Customer Name"] = f"Customer with a deliberately long display name {index:04d}"
        row["Phone Number"] = f"09{index:09d}"
        rows.append(row)
    pdf = build_rto_pdf(rows, "All Pending Records", rows)
    with pdfplumber.open(BytesIO(pdf)) as reader:
        assert len(reader.pages) >= 2
        texts = [page.extract_text() or "" for page in reader.pages]
    assert all("Bike Sales" in text for text in texts[1:])
    assert "SM0084" in "\n".join(texts)


def test_existing_ten_column_sheet_reuses_rto_record_date_without_duplicate_header():
    client = FakeClient()
    old_customer = ["SM011", "Existing", "09876500011", "CH011", "V011", "TN51AB0011", "OK", "Submitted", "OK", "2026-12-01"]
    ws = FakeRtoWorksheet([RTO_V1_PRE_MONTH_COLUMNS, old_customer], cols=10)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1][0:7] == old_customer[0:7]
    assert ws.rows[1][7] == ""
    assert ws.rows[1][8] == "Submitted"
    assert ws.rows[1][9] == "OK"
    assert ws.rows[1][10] == "2026-12-01"
    assert len(ws.rows[1]) == 11  # Blank L/M values are sparse and remain empty.
    assert ws.update_calls


# ---- Month-first data entry and dynamically displayed monthly serial tests ----

def _month_row(bike, entry_month, record_date="2026-12-15", row_number=None):
    row = make_record(bike)
    row["RTO Entry Month"] = entry_month
    row["RTO Record Date"] = record_date
    if row_number is not None:
        row["_row_number"] = row_number
    return row


def test_monthly_filter_uses_selected_entry_month_not_record_date_and_keeps_sheet_order():
    rows = [
        _month_row("NOV2", "2026-11", "2026-12-10", 4),
        _month_row("NOV25", "2025-11", "2025-11-02", 5),
        _month_row("NOV1", "2026-11", "2026-12-01", 3),
        _month_row("DEC1", "2026-12", "2026-12-01", 6),
        _month_row("BAD", "", "", 7),
    ]
    selected = monthly_records(rows, 2026, 11)
    assert [x["Bike Sales Number"] for x in selected] == ["NOV1", "NOV2"]
    assert [x["Bike Sales Number"] for x in monthly_records(rows, 2025, 11)] == ["NOV25"]
    assert monthly_summary(rows, 2026, 11, today=date(2026, 12, 12))["Total Monthly Entries"] == 2
    assert monthly_summary(rows, 2026, 11, today=date(2026, 12, 12))["Next Display Serial No"] == 1  # legacy nonnumeric Bike Sales Numbers are not sequence values
    numbered = add_month_display_serials(selected)
    assert [r["Display Serial No"] for r in numbered] == ["NOV1", "NOV2"]
    assert all("Monthly Serial No" not in record for record in numbered)


def test_month_entry_parser_and_unavailable_month_display():
    assert parse_entry_month("2026-11") == (2026, 11)
    assert parse_entry_month("2026-13") is None
    assert parse_entry_month("11-2026") is None
    assert format_entry_month("2026-11") == "November 2026"
    assert format_entry_month("") == "Month Unavailable"


def test_monthly_serial_display_uses_existing_bike_sales_number_without_extra_column():
    rows = [_month_row("2", "2026-12", row_number=3), _month_row("1", "2026-12", row_number=2)]
    selected = monthly_records(rows, 2026, 12)
    display = add_month_display_serials(selected)
    assert [(r["Bike Sales Number"], r["Display Serial No"]) for r in display] == [("1", "1"), ("2", "2")]
    assert all("Monthly Serial No" not in record for record in display)
    assert "Display Serial No" not in rows[0] and "Display Serial No" not in rows[1]


def test_month_first_create_saves_user_selected_month_and_actual_ist_record_date():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    old_now = google_sheet.datetime
    class FixedDateTime:
        @staticmethod
        def now(tz=None):
            return old_now(2026, 12, 15, 10, 0, tzinfo=tz)
    google_sheet.datetime = FixedDateTime
    try:
        row = make_record("1")
        row["RTO Entry Month"] = "2026-11"
        ok, message = gateway.create_rto_record(row)
        assert ok, message
        saved = client.spreadsheet.sheets["rto"].rows[1]
        assert saved[10] == "2026-12-15"  # actual server IST creation date
        assert saved[11] == "2026-11"   # selected reporting month
        assert "November 2026" in message
        assert "Monthly Serial No" not in client.spreadsheet.sheets["rto"].rows[0]
    finally:
        google_sheet.datetime = old_now


def test_create_rejects_missing_or_invalid_selected_month():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("1")
    row["RTO Entry Month"] = ""
    ok, message = gateway.create_rto_record(row)
    assert not ok and "YYYY-MM" in message
    row["RTO Entry Month"] = "2026-13"
    ok, message = gateway.create_rto_record(row)
    assert not ok and "YYYY-MM" in message


def test_existing_customer_updates_preserve_original_record_date_and_entry_month():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("1")
    assert gateway.create_rto_record(row)[0]
    ws = client.spreadsheet.sheets["rto"]
    before = (ws.rows[1][10], ws.rows[1][11])
    assert gateway.update_rto_record(row["Bike Sales Number"], row["RTO Entry Month"], row["_row_number"], {"Chassis Number": "CH001"})[0]
    assert (ws.rows[1][10], ws.rows[1][11]) == before
    assert not gateway.update_rto_record(row["Bike Sales Number"], row["RTO Entry Month"], row["_row_number"], {"RTO Entry Month": "2026-12"})[0]


def test_ten_column_existing_sheet_adds_only_rto_entry_month_header_and_leaves_old_month_unknown():
    client = FakeClient()
    old_header = RTO_V1_PRE_MONTH_COLUMNS[:]
    old_row = ["OLD", "Old customer", "09870000000", "CHOLD", "VAHOLD", "TN01AA0001", "OK", "Submitted", "Pending", "2026-11-03"]
    ws = FakeRtoWorksheet([old_header, old_row], cols=10)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1][0:7] == old_row[0:7]
    assert ws.rows[1][8] == "Submitted"  # old Application Status moved to I
    assert ws.rows[1][9] == "Pending"  # original RC Download remains in J
    assert ws.rows[1][10] == "2026-11-03"  # original record date preserved at K
    assert (ws.rows[1][11] if len(ws.rows[1]) > 11 else "") == ""  # unknown historical entry month remains blank
    assert ws.col_count == 13


def test_previous_monthly_serial_schema_migrates_k_to_entry_month_using_known_old_grouping():
    client = FakeClient()
    old_header = RTO_V1_PRE_MONTH_COLUMNS + ["Monthly Serial No"]
    row_a = ["OLD_A", "Old A", "09870000001", "CHA", "VA", "TNA", "OK", "Submitted", "OK", "2026-11-03", "1"]
    row_b = ["OLD_B", "Old B", "09870000002", "CHB", "VB", "TNB", "Pending", "Submitted", "Pending", "", "2"]
    ws = FakeRtoWorksheet([old_header, row_a, row_b], cols=11)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1][0:7] == row_a[0:7]
    assert ws.rows[1][8] == "Submitted"
    assert ws.rows[1][9] == "OK"
    assert ws.rows[1][10] == "2026-11-03"
    assert ws.rows[1][11] == "2026-11"
    assert ws.rows[2][0:7] == row_b[0:7]
    assert ws.rows[2][8] == "Submitted"
    assert ws.rows[2][9] == "Pending"
    assert ws.rows[2][10] == ""
    assert ws.rows[2][11] == ""  # no trustworthy record date; do not invent month
    assert "Monthly Serial No" not in ws.rows[0]


def test_entry_month_migration_from_monthly_serial_is_year_aware():
    client = FakeClient()
    old_header = RTO_V1_PRE_MONTH_COLUMNS + ["Monthly Serial No"]
    rows = [old_header]
    for bike, record_date, serial in (("A", "2026-11-01", "1"), ("B", "2025-11-01", "1"), ("C", "2026-12-01", "1")):
        rows.append([bike, bike, "0900", "CH", "VA", "REG", "OK", "Submitted", "OK", record_date, serial])
    ws = FakeRtoWorksheet(rows, cols=11)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    frame = gateway._read_rto_snapshot()
    assert list(frame.columns) == RTO_COLUMNS
    records = _records_from_frame(frame)
    assert [r["Bike Sales Number"] for r in monthly_records(records, 2026, 11)] == ["A"]
    assert [r["Bike Sales Number"] for r in monthly_records(records, 2025, 11)] == ["B"]
    assert [r["Bike Sales Number"] for r in monthly_records(records, 2026, 12)] == ["C"]


def test_duplicate_detection_no_longer_treats_display_serials_as_persisted_identifiers():
    a = _month_row("A", "2026-11")
    b = _month_row("B", "2026-11")
    groups = duplicate_records([a, b])
    assert all(group["Field"] != "Monthly Serial No" for group in groups)


def test_monthwise_pdf_contains_dynamic_display_serial_and_selected_period_totals():
    import pdfplumber
    rows = add_month_display_serials([
        _month_row("NOV001", "2026-11", "2026-12-02"),
        _month_row("NOV002", "2026-11", "2026-12-03"),
    ])
    pdf = build_rto_pdf(rows, "Month-wise RTO Report · November 2026", rows)
    with pdfplumber.open(BytesIO(pdf)) as reader:
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "November 2026" in text
    assert "Display Serial" in text
    assert "NOV001" in text and "NOV002" in text
    assert "Total RTO Records" in text


def test_monthly_display_serials_reset_for_each_month_and_year():
    records = [
        _month_row("NOV2026_A", "2026-11", row_number=2),
        _month_row("NOV2026_B", "2026-11", row_number=3),
        _month_row("DEC2026_A", "2026-12", row_number=4),
        _month_row("NOV2027_A", "2027-11", row_number=5),
        _month_row("JAN2027_A", "2027-01", row_number=6),
    ]
    assert [r["Display Serial No"] for r in add_month_display_serials(monthly_records(records, 2026, 11))] == ["NOV2026_A", "NOV2026_B"]
    assert [r["Display Serial No"] for r in add_month_display_serials(monthly_records(records, 2026, 12))] == ["DEC2026_A"]
    assert [r["Display Serial No"] for r in add_month_display_serials(monthly_records(records, 2027, 11))] == ["NOV2027_A"]
    assert [r["Display Serial No"] for r in add_month_display_serials(monthly_records(records, 2027, 1))] == ["JAN2027_A"]



def test_gateway_blocks_same_month_same_bike_sales_serial_but_allows_other_month():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)

    october = make_record("1")
    october["RTO Entry Month"] = "2026-10"
    october.pop("RTO Record Date", None)
    ok, message = gateway.create_rto_record(october)
    assert ok, message

    november = make_record("1")
    november["RTO Entry Month"] = "2026-11"
    november.pop("RTO Record Date", None)
    ok, message = gateway.create_rto_record(november)
    assert ok, message

    duplicate_october = make_record("1")
    duplicate_october["RTO Entry Month"] = "2026-10"
    duplicate_october.pop("RTO Record Date", None)
    ok, message = gateway.create_rto_record(duplicate_october)
    assert not ok
    assert "Duplicate Bike Sales Number 1 already exists in 2026-10" in message
    assert len(client.spreadsheet.sheets["rto"].rows) == 3


def test_update_refuses_ambiguous_duplicate_composite_identity():
    client = FakeClient()
    duplicate_rows = [
        RTO_COLUMNS,
        ["1", "Hari A", "09876543210", "", "", "", "OK", TEST_HMAC, "Submitted", "Pending", "2026-10-01", "2026-10", "Received"],
        ["1", "Hari B", "09876543211", "", "", "", "OK", TEST_HMAC, "Submitted", "Pending", "2026-10-02", "2026-10", "Received"],
    ]
    client.spreadsheet.sheets["rto"] = FakeRtoWorksheet(duplicate_rows, cols=13)
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.update_rto_record("1", "2026-10", 2, {"Chassis Number": "CH-SHOULD-NOT-WRITE"})
    assert not ok
    assert "Duplicate 2026-10 + Bike Sales Number 1" in message
    assert client.spreadsheet.sheets["rto"].rows[1][3] == ""
    assert client.spreadsheet.sheets["rto"].rows[2][3] == ""


def test_report_search_filters_by_month_scoped_identity_not_serial_alone():
    october = _month_row("1", "2026-10", row_number=2)
    november = _month_row("1", "2026-11", row_number=3)
    november_next_year = _month_row("1", "2027-11", row_number=4)
    matches = _find_matches([october, november, november_next_year], "1")
    selected_month_records = filter_records_by_matching_identity([october], matches)
    assert selected_month_records == [october]
    assert len({record_identity(item) for item in [october, november, november_next_year]}) == 3


def test_legacy_integral_float_serial_is_compared_as_same_numeric_month_serial():
    october_text = _month_row("1", "2026-10", row_number=2)
    october_float = _month_row("1.0", "2026-10", row_number=3)
    november = _month_row("1.0", "2026-11", row_number=4)
    groups = [group for group in duplicate_records([october_text, october_float, november])
              if group["Field"].startswith("Bike Sales Number")]
    assert len(groups) == 1
    assert groups[0]["Month"] == "2026-10"


def test_same_month_name_different_year_month_serials_are_both_allowed_by_gateway():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    november_2026 = make_record("1")
    november_2026["RTO Entry Month"] = "2026-11"
    november_2026.pop("RTO Record Date", None)
    assert gateway.create_rto_record(november_2026)[0]
    november_2027 = make_record("1")
    november_2027["RTO Entry Month"] = "2027-11"
    november_2027.pop("RTO Record Date", None)
    ok, message = gateway.create_rto_record(november_2027)
    assert ok, message
    assert [r[0] for r in client.spreadsheet.sheets["rto"].rows[1:]] == ["1", "1"]
    assert [r[11] for r in client.spreadsheet.sheets["rto"].rows[1:]] == ["2026-11", "2027-11"]


def test_update_refuses_numeric_alias_collision_such_as_001_and_1_in_same_month():
    client = FakeClient()
    rows = [
        RTO_COLUMNS,
        ["001", "Hari A", "09876543210", "", "", "", "OK", TEST_HMAC, "Submitted", "Pending", "2026-10-01", "2026-10", "Received"],
        ["1", "Hari B", "09876543211", "", "", "", "OK", TEST_HMAC, "Submitted", "Pending", "2026-10-02", "2026-10", "Received"],
    ]
    client.spreadsheet.sheets["rto"] = FakeRtoWorksheet(rows, cols=13)
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.update_rto_record("001", "2026-10", 2, {"Chassis Number": "CH-AMBIGUOUS"})
    assert not ok
    assert "Duplicate 2026-10 + Bike Sales Number 001" in message
    assert client.spreadsheet.sheets["rto"].rows[1][3] == ""
    assert client.spreadsheet.sheets["rto"].rows[2][3] == ""


def test_monthly_next_serial_accepts_integral_numeric_cells_from_sheets():
    rows = [
        _month_row("1.0", "2026-10", row_number=2),
        _month_row("3.0", "2026-10", row_number=3),
        _month_row("1.0", "2026-11", row_number=4),
    ]
    assert next_monthly_bike_sales_number(rows, 2026, 10) == 4
    display = add_month_display_serials(monthly_records(rows, 2026, 10))
    assert [row["Display Serial No"] for row in display] == ["1", "3"]


def test_registration_number_correction_invalidates_plate_handover_and_rc_statuses():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_completed_record("1")
    row.pop("RTO Record Date", None)
    assert gateway.create_rto_record(row)[0]
    ws = client.spreadsheet.sheets["rto"]
    # Simulate a previously completed workflow in the existing row.
    ws.rows[1][7] = TEST_HMAC
    ws.rows[1][8] = "Submitted"
    ws.rows[1][12] = "Received"
    ws.rows[1][9] = "OK"
    ok, message = gateway.update_rto_record("1", "2026-11", row["_row_number"], {"Registration Number": "TN51AB9999"})
    assert ok, message
    assert ws.rows[1][5] == "TN51AB9999"
    assert ws.rows[1][7] == ""
    assert ws.rows[1][8] == ""
    assert ws.rows[1][9] == "Pending"
    assert ws.rows[1][12] == "Pending"


def test_hsrp_downgrade_invalidates_plate_verification_handover_and_rc():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_completed_record("1")
    row.pop("RTO Record Date", None)
    assert gateway.create_rto_record(row)[0]
    ws = client.spreadsheet.sheets["rto"]
    ws.rows[1][7] = TEST_HMAC
    ws.rows[1][8] = "Submitted"
    ws.rows[1][12] = "Received"
    ws.rows[1][9] = "OK"
    ok, message = gateway.update_rto_record("1", "2026-11", row["_row_number"], {"HSRP Upload": "Pending"})
    assert ok, message
    assert ws.rows[1][6] == "Pending"
    assert ws.rows[1][7] == ""
    assert ws.rows[1][8] == ""
    assert ws.rows[1][9] == "Pending"
    assert ws.rows[1][12] == "Pending"
