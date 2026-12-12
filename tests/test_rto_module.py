from pathlib import Path
import sys
from datetime import date
from io import BytesIO
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import google_sheet
from google_sheet import GoogleSheetsAccess, RTO_COLUMNS, RTO_PRE_DATE_COLUMNS, LEGACY_RTO_COLUMNS
from rto_module import (
    RTO_COLUMNS as UI_RTO_COLUMNS, pending_fields, is_completed, pending_counts,
    pending_task_total, _find_matches, _records_from_frame, parse_record_date,
    record_age_days, followup_priority, aging_group, next_pending_step,
    duplicate_records, _summary_metrics, _select_report_records, build_rto_pdf,
)
import pandas as pd


class WorksheetNotFound(Exception):
    pass


class FakeRtoWorksheet:
    def __init__(self, rows=None, cols=10):
        self.id = 55
        self.rows = [list(row) for row in (rows or [])]
        self.col_count = cols
        self.get_calls = []
        self.row_values_calls = 0
        self.append_calls = 0
        self.batch_calls = []
        self.update_calls = []

    def row_values(self, row):
        self.row_values_calls += 1
        return list(self.rows[row - 1]) if row <= len(self.rows) else []

    def update(self, range_name, values, **kwargs):
        self.update_calls.append(range_name)
        if range_name == "A1:J1":
            while len(self.rows) < 1:
                self.rows.append([])
            self.rows[0] = list(values[0])
            return
        col = 0
        row_number = 1
        m = __import__('re').match(r"([A-Z]+)(\d+)", range_name)
        letters, row_str = m.groups()
        for char in letters:
            col = col * 26 + ord(char) - 64
        row_number = int(row_str)
        while len(self.rows) < row_number:
            self.rows.append([])
        while len(self.rows[row_number - 1]) < col:
            self.rows[row_number - 1].append("")
        self.rows[row_number - 1][col - 1] = values[0][0]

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
        start_col = colnum(re.match(r"([A-Z]+)", start).group(1))
        end_col = colnum(re.match(r"([A-Z]+)", end).group(1))
        return [row[start_col-1:end_col] for row in self.rows]

    def append_row(self, values, **kwargs):
        self.rows.append(list(values))
        self.append_calls += 1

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
        assert cols == 10
        ws = FakeRtoWorksheet(cols=cols)
        self.sheets[title] = ws
        return ws

    def batch_update(self, body):
        self.batch_requests.append(body)
        request = body["requests"][0]["insertDimension"]
        assert request["range"]["dimension"] == "COLUMNS"
        assert request["range"]["startIndex"] == 5
        assert request["range"]["endIndex"] == 6
        self.sheets["rto"].insert_column(5)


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
        "Application Status": "",
        "RC Download": "",
        "RTO Record Date": "",
    }


def make_completed_record(bike_no="SM100", record_date="2026-12-12"):
    row = make_record(bike_no)
    row.update({
        "Chassis Number": "CH100", "VAHAN Application Number": "VAHAN100",
        "Registration Number": "TN51AB0100", "HSRP Upload": "OK",
        "Application Status": "Submitted", "RC Download": "OK",
        "RTO Record Date": record_date,
    })
    return row


def test_rto_schema_is_exactly_ten_columns_and_same_order_in_ui_and_gateway():
    assert len(RTO_COLUMNS) == 10
    assert UI_RTO_COLUMNS == RTO_COLUMNS
    assert RTO_COLUMNS == [
        "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number", "HSRP Upload",
        "Application Status", "RC Download", "RTO Record Date",
    ]


def test_pending_workflow_and_no_vehicle_data_never_completes():
    record = make_record()
    assert next_pending_step(record) == "Initial Details Pending"
    assert "Chassis Number" in pending_fields(record)
    record.update({"Chassis Number": "CH1", "VAHAN Application Number": "V1"})
    assert next_pending_step(record) == "Registration Number Pending"
    record.update({"Registration Number": "TN01AB0001", "HSRP Upload": "OK"})
    assert next_pending_step(record) == "Application Status Pending"
    record["Application Status"] = "No Vehicle Data"
    assert next_pending_step(record) == "No Vehicle Data Follow-up"
    assert "No Vehicle Data Follow-up" in pending_fields(record)
    record["RC Download"] = "OK"
    assert not is_completed(record)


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
    assert len([key for key in records[0] if key in RTO_COLUMNS]) == 10


def test_new_worksheet_is_created_with_exact_ten_headers():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert ws.rows[0] == RTO_COLUMNS
    assert len(ws.rows[0]) == 10


def test_nine_column_sheet_gets_only_j1_record_date_header_without_rewriting_rows():
    client = FakeClient()
    row = ["SM009", "Yogash", "09876500000", "CH009", "VAHAN009", "TN01AB0009", "OK", "Submitted", "Pending"]
    ws = FakeRtoWorksheet([RTO_PRE_DATE_COLUMNS, row], cols=9)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1] == row  # trailing blank J cells are omitted by Sheets values API
    assert ws.col_count == 10
    assert ws.update_calls == ["J1"]


def test_legacy_eight_column_sheet_migrates_to_ten_without_losing_statuses():
    client = FakeClient()
    old_row = ["SM008", "Yogash", "09876500000", "CH008", "VAHAN008", "OK", "Submitted", "Pending"]
    ws = FakeRtoWorksheet([LEGACY_RTO_COLUMNS, old_row], cols=8)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1] == ["SM008", "Yogash", "09876500000", "CH008", "VAHAN008", "", "OK", "Submitted", "Pending"]
    assert ws.col_count == 10
    assert len(client.spreadsheet.batch_requests) == 1


def test_one_rto_snapshot_uses_one_a_to_j_range_read_and_migrates_nine_col_header():
    client = FakeClient()
    customer = ["SM010", "Hari", "09876543210", "CH010", "V010", "TN51AB0010", "OK", "Submitted", "Pending"]
    ws = FakeRtoWorksheet([RTO_PRE_DATE_COLUMNS, customer], cols=9)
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
    assert ws.get_calls == ["A:J"]
    assert frame.iloc[0]["Registration Number"] == "TN51AB0010"
    assert frame.iloc[0]["RTO Record Date"] == ""
    reads = [event for event in get_api_call_audit() if event["sheet"] == "rto" and event["operation"] == "READ"]
    assert len(reads) == 1
    assert ws.rows[0] == RTO_COLUMNS


def test_create_generates_ist_record_date_and_keeps_ten_columns():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record()
    row.pop("RTO Record Date")  # date is server-generated, not user input
    ok, message = gateway.create_rto_record(row)
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert len(ws.rows[1]) == 10
    assert parse_record_date(ws.rows[1][9]) is not None


def test_duplicate_bike_sales_number_is_rejected_and_unique_values_preserve_zeroes():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record("SM001")
    row.pop("RTO Record Date")
    assert gateway.create_rto_record(row)[0]
    ok, message = gateway.create_rto_record(row)
    assert not ok and "already exists" in message
    assert len(client.spreadsheet.sheets["rto"].rows) == 2
    assert client.spreadsheet.sheets["rto"].rows[1][2] == "09876543210"


def test_partial_update_keeps_original_date_and_updates_only_requested_cells():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record()
    row.pop("RTO Record Date")
    assert gateway.create_rto_record(row)[0]
    ws = client.spreadsheet.sheets["rto"]
    original_date = ws.rows[1][9]
    ok, message = gateway.update_rto_record("SM001", {"Chassis Number": "CH123", "Registration Number": "TN51AB0012"})
    assert ok, message
    assert ws.rows[1][3] == "CH123"
    assert ws.rows[1][5] == "TN51AB0012"
    assert ws.rows[1][9] == original_date
    assert ws.get_calls[-1] == "A:F"  # one bounded validation/row-map read
    assert len(ws.batch_calls[-1][0]) == 2  # only changed cells are written


def test_update_duplicate_identifier_is_blocked_and_no_wrong_row_write_occurs():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    first = make_record("SM001"); first.pop("RTO Record Date")
    second = make_record("SM002"); second.pop("RTO Record Date")
    assert gateway.create_rto_record(first)[0]
    assert gateway.create_rto_record(second)[0]
    assert gateway.update_rto_record("SM001", {"Chassis Number": "CHDUP"})[0]
    ok, message = gateway.update_rto_record("SM002", {"Chassis Number": "CHDUP"})
    assert not ok and "Duplicate Chassis Number" in message


def test_manual_record_date_correction_requires_iso_date_and_is_targeted():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    row = make_record(); row.pop("RTO Record Date")
    assert gateway.create_rto_record(row)[0]
    ok, message = gateway.update_rto_record("SM001", {"RTO Record Date": "2026-12-01"})
    assert ok, message
    assert client.spreadsheet.sheets["rto"].rows[1][9] == "2026-12-01"
    ok, message = gateway.update_rto_record("SM001", {"RTO Record Date": "01-12-2026"})
    assert not ok and "YYYY-MM-DD" in message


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
    ws = FakeRtoWorksheet([RTO_COLUMNS, old_customer], cols=10)
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1] == old_customer
    assert ws.update_calls == []
