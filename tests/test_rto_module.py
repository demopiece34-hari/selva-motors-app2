from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from google_sheet import GoogleSheetsAccess, RTO_COLUMNS, LEGACY_RTO_COLUMNS
from rto_module import RTO_COLUMNS as UI_RTO_COLUMNS
from rto_module import pending_fields, is_completed, pending_counts, _find_matches, _records_from_frame
import pandas as pd


class WorksheetNotFound(Exception):
    pass


class FakeRtoWorksheet:
    def __init__(self, rows=None):
        self.id = 55
        self.rows = [list(row) for row in (rows or [])]
        self.col_count = 9
        self.append_calls = 0
        self.batch_calls = []

    def row_values(self, row):
        return list(self.rows[row - 1]) if row <= len(self.rows) else []

    def update(self, range_name, values, **kwargs):
        if range_name == "A1:I1":
            while not self.rows:
                self.rows.append([])
            self.rows[0] = list(values[0])
            return
        if range_name == "F1":
            while not self.rows:
                self.rows.append([])
            while len(self.rows[0]) < 6:
                self.rows[0].append("")
            self.rows[0][5] = values[0][0]
            return
        raise AssertionError(f"Unexpected range: {range_name}")

    def col_values(self, col):
        return [row[col - 1] if len(row) >= col else "" for row in self.rows]

    def append_row(self, values, **kwargs):
        self.rows.append(list(values))
        self.append_calls += 1

    def get(self, range_name):
        # Only single-cell F{row}:F{row} lookups are used by the guard.
        col_part, row_part = range_name.split(":", 1)[0][0], range_name.split(":", 1)[0][1:]
        row_number = int(row_part)
        col_number = ord(col_part.upper()) - 64
        value = self.rows[row_number - 1][col_number - 1] if row_number <= len(self.rows) and len(self.rows[row_number - 1]) >= col_number else ""
        return [[value]]

    def insert_column(self, index):
        for row in self.rows:
            while len(row) < index:
                row.append("")
            row.insert(index, "")

    def batch_update(self, data, **kwargs):
        self.batch_calls.append((data, kwargs))
        for item in data:
            col = 0
            for char in item["range"].rstrip("0123456789"):
                col = col * 26 + ord(char.upper()) - 64
            row = int("".join(ch for ch in item["range"] if ch.isdigit()))
            while len(self.rows) < row:
                self.rows.append([])
            while len(self.rows[row - 1]) < col:
                self.rows[row - 1].append("")
            self.rows[row - 1][col - 1] = item["values"][0][0]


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
        assert cols == 9
        ws = FakeRtoWorksheet()
        self.sheets[title] = ws
        return ws

    def batch_update(self, body):
        self.batch_requests.append(body)
        request = body["requests"][0]["insertDimension"]
        assert request["range"]["dimension"] == "COLUMNS"
        assert request["range"]["startIndex"] == 5
        assert request["range"]["endIndex"] == 6
        self.sheets["rto"].insert_column(5)


class FakeClient:
    def __init__(self):
        self.spreadsheet = FakeSpreadsheet()

    def open_by_key(self, spreadsheet_id):
        return self.spreadsheet


def make_record(bike_no="SM001"):
    return {
        "Bike Sales Number": bike_no,
        "Customer Name": "Harish",
        "Phone Number": "9876543210",
        "Chassis Number": "",
        "VAHAN Application Number": "",
        "Registration Number": "",
        "HSRP Upload": "",
        "Application Status": "",
        "RC Download": "",
    }


def test_rto_schema_has_exactly_nine_columns_in_requested_order():
    assert len(RTO_COLUMNS) == 9
    assert UI_RTO_COLUMNS == RTO_COLUMNS
    assert RTO_COLUMNS == [
        "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number", "HSRP Upload",
        "Application Status", "RC Download",
    ]


def test_pending_fields_include_registration_number_and_no_vehicle_data_is_not_completed():
    record = make_record()
    pending = pending_fields(record)
    assert "Chassis Number" in pending
    assert "VAHAN Application Number" in pending
    assert "Registration Number" in pending
    assert "Application Status" in pending
    assert not is_completed(record)
    record.update({
        "Chassis Number": "CH12345",
        "VAHAN Application Number": "VAHAN123",
        "Registration Number": "TN51AB1234",
        "HSRP Upload": "OK",
        "Application Status": "No Vehicle Data",
        "RC Download": "OK",
    })
    assert "Application Status (No Vehicle Data)" in pending_fields(record)
    assert not is_completed(record)


def test_completed_requires_registration_hsrp_valid_application_and_rc():
    record = make_record()
    record.update({
        "Chassis Number": "CH12345",
        "VAHAN Application Number": "VAHAN123",
        "Registration Number": "TN51AB1234",
        "HSRP Upload": "OK",
        "Application Status": "Submitted",
        "RC Download": "OK",
    })
    assert is_completed(record)
    record["Application Status"] = "Data Already Submitted"
    assert is_completed(record)
    record["Registration Number"] = ""
    assert not is_completed(record)


def test_create_and_partial_update_keep_one_row_and_reject_duplicate_id():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.create_rto_record(make_record())
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert ws.rows[0] == RTO_COLUMNS
    assert len(ws.rows) == 2
    assert len(ws.rows[1]) == 9
    assert ws.rows[1][3:] == ["", "", "", "", "", ""]

    duplicate_ok, duplicate_message = gateway.create_rto_record(make_record())
    assert not duplicate_ok
    assert "already exists" in duplicate_message
    assert len(ws.rows) == 2

    update_ok, update_message = gateway.update_rto_record("SM001", {
        "Chassis Number": "CH12345", "VAHAN Application Number": "VAHAN123",
        "Registration Number": "TN51AB1234", "HSRP Upload": "OK",
    })
    assert update_ok, update_message
    assert len(ws.rows) == 2
    assert ws.rows[1][3] == "CH12345"
    assert ws.rows[1][4] == "VAHAN123"
    assert ws.rows[1][5] == "TN51AB1234"
    assert ws.rows[1][6] == "OK"
    assert ws.rows[1][7] == ""
    assert ws.rows[1][8] == ""


def test_blank_partial_update_is_ignored_and_duplicate_rows_fail_closed():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    assert gateway.create_rto_record(make_record())[0]
    ws = client.spreadsheet.sheets["rto"]
    assert gateway.update_rto_record("SM001", {"Chassis Number": "CH123"})[0]
    before = list(ws.rows[1])
    ok, _ = gateway.update_rto_record("SM001", {"Chassis Number": ""})
    assert not ok
    assert ws.rows[1] == before

    ws.rows.append(list(ws.rows[1]))
    ok, message = gateway.update_rto_record("SM001", {"RC Download": "OK"})
    assert not ok
    assert "Duplicate" in message


def test_legacy_eight_column_sheet_migrates_without_losing_existing_statuses():
    client = FakeClient()
    legacy_header = list(LEGACY_RTO_COLUMNS)
    legacy_row = ["SM009", "Yogash", "9876500000", "CH009", "VAHAN009", "OK", "Submitted", "Pending"]
    ws = FakeRtoWorksheet([legacy_header, legacy_row])
    client.spreadsheet.sheets["rto"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)

    ok, message = gateway.ensure_rto_worksheet()
    assert ok, message
    assert ws.rows[0] == RTO_COLUMNS
    assert ws.rows[1] == ["SM009", "Yogash", "9876500000", "CH009", "VAHAN009", "", "OK", "Submitted", "Pending"]
    assert len(client.spreadsheet.batch_requests) == 1


def test_search_includes_registration_number_and_partial_fields():
    row = make_record()
    row["Registration Number"] = "TN51AB1234"
    frame = pd.DataFrame([row])
    records = _records_from_frame(frame)
    assert _find_matches(records, "TN51AB") == records
    assert _find_matches(records, "har") == records
    assert _find_matches(records, "SM001") == records


def test_report_pending_counts_include_registration_and_no_vehicle_data():
    first = make_record("SM101")
    first["Application Status"] = "No Vehicle Data"
    second = make_record("SM102")
    second.update({
        "Chassis Number": "CH102",
        "VAHAN Application Number": "VAHAN102",
        "Registration Number": "TN51AB0102",
        "HSRP Upload": "OK",
        "Application Status": "Submitted",
        "RC Download": "OK",
    })
    counts = pending_counts([first, second])
    assert counts["Registration Number Pending"] == 1
    assert counts["Application Status Pending"] == 1
    assert counts["Chassis Pending"] == 1
    assert counts["Application Number Pending"] == 1
    assert counts["HSRP Pending"] == 1
    assert counts["RC Download Pending"] == 1


def test_concurrent_same_id_creates_are_serialized_and_one_row_is_written():
    from concurrent.futures import ThreadPoolExecutor

    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: gateway.create_rto_record(make_record("SM777")), range(2)))
    assert sum(1 for ok, _ in results if ok) == 1
    worksheet = client.spreadsheet.sheets["rto"]
    assert len(worksheet.rows) == 2
    assert worksheet.append_calls == 1
