from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from google_sheet import GoogleSheetsAccess, RTO_COLUMNS
from rto_module import pending_fields, is_completed


class WorksheetNotFound(Exception):
    pass


class FakeRtoWorksheet:
    def __init__(self):
        self.id = 55
        self.rows = []
        self.col_count = 8
        self.append_calls = 0
        self.batch_calls = []

    def row_values(self, row):
        return list(self.rows[row - 1]) if row <= len(self.rows) else []

    def update(self, range_name, values, **kwargs):
        assert range_name == "A1:H1"
        self.rows = [list(values[0])]

    def col_values(self, col):
        return [row[col - 1] if len(row) >= col else "" for row in self.rows]

    def append_row(self, values, **kwargs):
        self.rows.append(list(values))
        self.append_calls += 1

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

    def worksheet(self, name):
        if name not in self.sheets:
            raise WorksheetNotFound(name)
        return self.sheets[name]

    def add_worksheet(self, title, rows, cols):
        assert title == "rto"
        assert cols == 8
        ws = FakeRtoWorksheet()
        self.sheets[title] = ws
        return ws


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
        "HSRP Upload": "",
        "Application Status": "",
        "RC Download": "",
    }


def test_rto_schema_has_exactly_eight_columns_in_requested_order():
    assert len(RTO_COLUMNS) == 8
    assert RTO_COLUMNS == [
        "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "HSRP Upload", "Application Status", "RC Download",
    ]


def test_pending_fields_and_no_vehicle_data_are_never_completed():
    record = make_record()
    assert "Chassis Number" in pending_fields(record)
    assert "Application Status" in pending_fields(record)
    assert not is_completed(record)
    record.update({
        "Chassis Number": "CH12345",
        "VAHAN Application Number": "VAHAN123",
        "HSRP Upload": "OK",
        "Application Status": "No Vehicle Data",
        "RC Download": "OK",
    })
    assert "Application Status (No Vehicle Data)" in pending_fields(record)
    assert not is_completed(record)


def test_completed_requires_hsrp_application_status_and_rc_all_complete():
    record = make_record()
    record.update({
        "Chassis Number": "CH12345",
        "VAHAN Application Number": "VAHAN123",
        "HSRP Upload": "OK",
        "Application Status": "Submitted",
        "RC Download": "OK",
    })
    assert is_completed(record)
    record["Application Status"] = "Data Already Submitted"
    assert is_completed(record)
    record["RC Download"] = "Pending"
    assert not is_completed(record)


def test_create_and_partial_update_keep_one_row_and_reject_duplicate_id():
    client = FakeClient()
    gateway = GoogleSheetsAccess("sheet-id", {"rto": RTO_COLUMNS}, client=client)
    ok, message = gateway.create_rto_record(make_record())
    assert ok, message
    ws = client.spreadsheet.sheets["rto"]
    assert ws.rows[0] == RTO_COLUMNS
    assert len(ws.rows) == 2
    assert len(ws.rows[1]) == 8
    assert ws.rows[1][3:] == ["", "", "", "", ""]

    duplicate_ok, duplicate_message = gateway.create_rto_record(make_record())
    assert not duplicate_ok
    assert "already exists" in duplicate_message
    assert len(ws.rows) == 2

    update_ok, update_message = gateway.update_rto_record(
        "SM001", {"Chassis Number": "CH12345", "HSRP Upload": "OK"}
    )
    assert update_ok, update_message
    assert len(ws.rows) == 2
    assert ws.rows[1][3] == "CH12345"
    assert ws.rows[1][5] == "OK"
    assert ws.rows[1][4] == ""  # Unrelated blank field remains blank.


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
