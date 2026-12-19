from __future__ import annotations

import sys
from pathlib import Path
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# The deployed ERP uses Streamlit; pure function tests only need its import name.
sys.modules.setdefault("streamlit", SimpleNamespace(session_state={}))

from customer_reminder import (
    COLUMNS,
    active_reminders,
    generate_customer_id,
    history_for_customer,
    latest_per_customer,
    normalize_mobile_for_match,
    records_from_frame,
    reminder_values,
    search_customer_records,
    validate_mobile,
)


def _rows():
    frame = pd.DataFrame([
        {"Customer ID": "CUST-A", "Mobile Number": "09876543210", "Reminder Date": "2026-12-22", "Month & Year": "2026-12", "Calling User ID": "EMP01"},
        {"Customer ID": "CUST-B", "Mobile Number": "9876543210", "Reminder Date": "2026-12-25", "Month & Year": "2026-12", "Calling User ID": "EMP02"},
        {"Customer ID": "CUST-A", "Mobile Number": "09876543210", "Reminder Date": "2027-01-05", "Month & Year": "2027-01", "Calling User ID": "EMP03"},
        {"Customer ID": "CUST-C", "Mobile Number": "9123456789", "Reminder Date": "", "Month & Year": "", "Calling User ID": "EMP01"},
    ], columns=COLUMNS)
    frame.attrs["worksheet_row_numbers"] = [2, 3, 4, 5]
    return frame


def test_exact_five_columns():
    assert COLUMNS == ["Customer ID", "Mobile Number", "Reminder Date", "Month & Year", "Calling User ID"]


def test_customer_id_is_permanent_format_and_unique():
    one, two = generate_customer_id(), generate_customer_id()
    assert one.startswith("CUST-") and len(one) == 37
    assert one != two


def test_month_year_derived_from_reminder_date():
    row = reminder_values("CUST-A", "09876543210", date(2026, 12, 22), "EMP01")
    assert row == {
        "Customer ID": "CUST-A", "Mobile Number": "09876543210", "Reminder Date": "2026-12-22",
        "Month & Year": "2026-12", "Calling User ID": "EMP01",
    }
    assert list(row) == COLUMNS


def test_close_without_next_reminder_is_explicit_blank_date_and_month():
    row = reminder_values("CUST-A", "9876543210", None, "EMP01", close_without_followup=True)
    assert row["Reminder Date"] == ""
    assert row["Month & Year"] == ""


def test_invalid_date_is_rejected():
    with pytest.raises(ValueError):
        reminder_values("CUST-A", "9876543210", "2026-13-40", "EMP01")


def test_missing_authenticated_user_is_rejected():
    with pytest.raises(ValueError):
        reminder_values("CUST-A", "9876543210", date(2026, 12, 22), "")


def test_invalid_mobile_is_rejected_and_original_is_not_modified():
    assert validate_mobile("1234")[0] is False
    row = reminder_values("CUST-A", "+91 98765-43210", date(2026, 12, 22), "EMP01")
    assert row["Mobile Number"] == "+91 98765-43210"


def test_mobile_search_normalizes_domestic_prefix_for_matching_only():
    assert normalize_mobile_for_match("09876543210") == "9876543210"
    assert normalize_mobile_for_match("+91 98765 43210") == "9876543210"
    assert normalize_mobile_for_match("9876543210") == "9876543210"


def test_same_mobile_matching_multiple_customer_ids_returns_all():
    records = records_from_frame(_rows())
    matches = search_customer_records(records, "Mobile Number", "9876543210")
    assert {r["Customer ID"] for r in matches} == {"CUST-A", "CUST-B"}


def test_customer_id_search_returns_only_selected_identity_latest_row():
    records = records_from_frame(_rows())
    matches = search_customer_records(records, "Customer ID", "CUST-A")
    assert len(matches) == 1
    assert matches[0]["_worksheet_row"] == 4
    assert matches[0]["Reminder Date"] == "2027-01-05"


def test_latest_active_row_is_selected_by_physical_worksheet_order():
    records = records_from_frame(_rows())
    latest = {r["Customer ID"]: r for r in latest_per_customer(records)}
    assert latest["CUST-A"]["_worksheet_row"] == 4
    assert latest["CUST-A"]["Reminder Date"] == "2027-01-05"
    assert latest["CUST-C"]["Reminder Date"] == ""


def test_closed_latest_row_removes_customer_from_active_reminder_list():
    records = records_from_frame(_rows())
    latest_ids = {r["Customer ID"] for r in latest_per_customer(records)}
    assert "CUST-C" in latest_ids
    # CUST-C's latest row is explicitly blank, so it has no active category.
    categories = active_reminders(records, "2026-12")
    all_active_ids = {r["Customer ID"] for group in categories.values() for r in group}
    assert "CUST-C" not in all_active_ids


def test_active_reminder_month_filter_uses_latest_reminder_only():
    records = records_from_frame(_rows())
    categories = active_reminders(records, "2027-01")
    all_ids = {r["Customer ID"] for group in categories.values() for r in group}
    assert all_ids == {"CUST-A"}
    dec = active_reminders(records, "2026-12")
    dec_ids = {r["Customer ID"] for group in dec.values() for r in group}
    assert dec_ids == {"CUST-B"}


def test_history_keeps_all_interactions_chronological():
    records = records_from_frame(_rows())
    history = history_for_customer(records, "CUST-A")
    assert [r["Reminder Date"] for r in history] == ["2026-12-22", "2027-01-05"]
    assert [r["_worksheet_row"] for r in history] == [2, 4]


def test_physical_worksheet_row_mapping_survives_dataframe_filtering_and_sorting():
    records = records_from_frame(_rows())
    filtered_sorted = sorted([r for r in records if r["Customer ID"] == "CUST-A"], key=lambda r: r["Reminder Date"], reverse=True)
    assert filtered_sorted[0]["_worksheet_row"] == 4
    assert filtered_sorted[1]["_worksheet_row"] == 2


def test_blank_search_is_not_matched():
    records = records_from_frame(_rows())
    assert search_customer_records(records, "Customer ID", " ") == []
    assert search_customer_records(records, "Mobile Number", "") == []


class FakeReminderWorksheet:
    def __init__(self, rows=None):
        self.id = 71
        self.rows = [list(r) for r in (rows or [])]
        self.append_args = []
        self.updated = []
        self.get_calls = []

    def row_values(self, row):
        return list(self.rows[row - 1]) if row <= len(self.rows) else []

    def update(self, range_name, values, **kwargs):
        self.updated.append((range_name, values, kwargs))
        if range_name == "A1:E1":
            while len(self.rows) < 1:
                self.rows.append([])
            self.rows[0] = list(values[0])

    def append_row(self, values, **kwargs):
        self.append_args.append((list(values), kwargs))
        self.rows.append(list(values))
        row_number = len(self.rows)
        return {"updates": {"updatedRange": f"'Customer Reminder'!A{row_number}:E{row_number}"}}

    def get(self, range_name):
        assert range_name in {"A:E", "A:P"}
        self.get_calls.append(range_name)
        return [list(r) for r in self.rows]


class FakeReminderSpreadsheet:
    def __init__(self):
        self.sheets = {}

    def worksheet(self, name):
        if name not in self.sheets:
            raise WorksheetNotFound(name)
        return self.sheets[name]

    def add_worksheet(self, title, rows, cols):
        assert title == "Customer Reminder"
        assert cols == 5
        ws = FakeReminderWorksheet()
        self.sheets[title] = ws
        return ws

    def batch_update(self, body):
        request = body["requests"][0]["appendCells"]
        ws = self.sheets["Customer Reminder"]
        for row in request["rows"]:
            ws.rows.append([cell["userEnteredValue"].get("stringValue", "") for cell in row["values"]])


class WorksheetNotFound(Exception):
    pass


class FakeReminderClient:
    def __init__(self):
        self.spreadsheet = FakeReminderSpreadsheet()

    def open_by_key(self, key):
        return self.spreadsheet


def test_gateway_creates_exact_five_column_worksheet():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    ok, message = gateway.ensure_customer_reminder_worksheet()
    assert ok, message
    assert client.spreadsheet.sheets["Customer Reminder"].rows == [COLUMNS]


def test_gateway_reuses_exact_existing_five_column_worksheet():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    client.spreadsheet.sheets["Customer Reminder"] = FakeReminderWorksheet([COLUMNS])
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    assert gateway.ensure_customer_reminder_worksheet()[0]
    assert len(client.spreadsheet.sheets) == 1


def test_gateway_refuses_legacy_sixteen_column_schema_without_deleting_data():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    legacy_headers = ["Follow-up ID", "Customer Name", "Mobile Number", "Bike Registration Number", "Bike Model", "Call Purpose", "Call Date", "Call Time", "Call Result", "Customer Remarks", "Next Visit / Follow-up Date", "Reminder Status", "Follow-up Owner", "Previous Follow-up ID", "Last Updated Date", "Last Updated Time"]
    legacy_row = ["FU1", "Name", "9876543210"] + [""] * 13
    client.spreadsheet.sheets["Customer Reminder"] = FakeReminderWorksheet([legacy_headers, legacy_row])
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    ok, message = gateway.ensure_customer_reminder_worksheet()
    assert not ok
    assert "No existing data was changed" in message
    assert client.spreadsheet.sheets["Customer Reminder"].rows == [legacy_headers, legacy_row]


def test_gateway_append_uses_exact_five_columns_and_raw_phone_text():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    ws = FakeReminderWorksheet([COLUMNS])
    client.spreadsheet.sheets["Customer Reminder"] = ws
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    row = reminder_values("CUST-A", "09876543210", date(2026, 12, 22), "EMP01")
    ok, message = gateway.append_row("Customer Reminder", row, columns=COLUMNS)
    assert ok, message
    values, kwargs = ws.append_args[0]
    assert len(values) == 5
    assert values == ["CUST-A", "09876543210", "2026-12-22", "2026-12", "EMP01"]
    assert kwargs["value_input_option"] == "RAW"
    assert "worksheet row 2" in message


def test_gateway_read_keeps_physical_worksheet_rows():
    from google_sheet import GoogleSheetsAccess
    import google_sheet
    client = FakeReminderClient()
    client.spreadsheet.sheets["Customer Reminder"] = FakeReminderWorksheet([
        COLUMNS,
        ["CUST-A", "09876543210", "2026-12-22", "2026-12", "EMP01"],
        ["CUST-B", "9876543210", "2026-12-23", "2026-12", "EMP02"],
    ])
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    if hasattr(google_sheet.st, "session_state"):
        google_sheet.st.session_state["logged_in"] = True
    frame = gateway.read_sheet("Customer Reminder", purpose="customer_reminder", columns=COLUMNS)
    assert frame.attrs["worksheet_row_numbers"] == [2, 3]
    assert frame.iloc[0]["Customer ID"] == "CUST-A"


def _legacy_16_headers():
    from google_sheet import LEGACY_CUSTOMER_CALL_COLUMNS
    return LEGACY_CUSTOMER_CALL_COLUMNS[:]


def test_legacy_16_column_history_migrates_to_five_columns_using_previous_id_chain():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    h = _legacy_16_headers()
    first = ["FU-1", "", "09876543210", "TN01AA0001", "", "", "18-12-2026", "10:00 AM", "Connected", "", "22-12-2026", "Reminder Scheduled", "EMP01", "", "", ""]
    second = ["FU-2", "", "09876543210", "TN01AA0001", "", "", "22-12-2026", "11:00 AM", "No Answer", "", "27-12-2026", "Reminder Scheduled", "EMP02", "FU-1", "", ""]
    legacy = FakeReminderWorksheet([h, first, second])
    client.spreadsheet.sheets["Customer Call Follow-up"] = legacy
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    ok, message = gateway.ensure_customer_reminder_worksheet()
    assert ok, message
    target = client.spreadsheet.sheets["Customer Reminder"]
    assert target.rows[0] == COLUMNS
    assert len(target.rows[1]) == 5 and len(target.rows[2]) == 5
    assert target.rows[1][0] == target.rows[2][0]  # same previous-follow-up chain
    assert target.rows[1][1] == "09876543210"
    assert target.rows[1][2:4] == ["2026-12-22", "2026-12"]
    assert target.rows[2][2:4] == ["2026-12-27", "2026-12"]
    assert target.rows[1][4] == "EMP01"
    assert legacy.rows == [h, first, second]  # legacy source is untouched backup


def test_legacy_rows_with_shared_mobile_but_no_link_are_not_merged():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    h = _legacy_16_headers()
    first = ["FU-1", "", "9876543210", "", "", "", "", "", "", "", "22-12-2026", "Reminder Scheduled", "EMP01", "", "", ""]
    second = ["FU-2", "", "9876543210", "", "", "", "", "", "", "", "27-12-2026", "Reminder Scheduled", "EMP02", "", "", ""]
    client.spreadsheet.sheets["Customer Call Follow-up"] = FakeReminderWorksheet([h, first, second])
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    ok, message = gateway.ensure_customer_reminder_worksheet()
    assert ok, message
    target = client.spreadsheet.sheets["Customer Reminder"]
    assert target.rows[1][0] != target.rows[2][0]


def test_legacy_broken_previous_id_chain_stops_without_migrating_rows():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    h = _legacy_16_headers()
    broken = ["FU-2", "", "9876543210", "", "", "", "", "", "", "", "22-12-2026", "Reminder Scheduled", "EMP02", "MISSING-FU", "", ""]
    legacy = FakeReminderWorksheet([h, broken])
    client.spreadsheet.sheets["Customer Call Follow-up"] = legacy
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    ok, message = gateway.ensure_customer_reminder_worksheet()
    assert not ok
    assert "stopped safely" in message.casefold() or "migration stopped" in message.casefold()
    assert client.spreadsheet.sheets["Customer Reminder"].rows == [COLUMNS]
    assert legacy.rows == [h, broken]


def test_existing_five_column_target_is_reused_without_scanning_its_body_or_replaying_legacy():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    h = _legacy_16_headers()
    legacy_row = ["FU-1", "", "9876543210", "", "", "", "", "", "", "", "05-01-2027", "Reminder Scheduled", "EMP01", "", "", ""]
    target = FakeReminderWorksheet([COLUMNS, ["CUST-EXISTING", "9876543210", "2026-12-22", "2026-12", "EMP01"]])
    client.spreadsheet.sheets["Customer Reminder"] = target
    client.spreadsheet.sheets["Customer Call Follow-up"] = FakeReminderWorksheet([h, legacy_row])
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    ok, message = gateway.ensure_customer_reminder_worksheet()
    assert ok, message
    assert target.rows == [COLUMNS, ["CUST-EXISTING", "9876543210", "2026-12-22", "2026-12", "EMP01"]]
    assert target.get_calls == []  # header-only metadata check; no data-body read


def test_customer_reminder_read_uses_one_contiguous_range_and_returns_physical_rows():
    from google_sheet import GoogleSheetsAccess
    import google_sheet
    client = FakeReminderClient()
    worksheet = FakeReminderWorksheet([COLUMNS, ["CUST-X", "09876543210", "2026-12-22", "2026-12", "EMP01"]])
    client.spreadsheet.sheets["Customer Reminder"] = worksheet
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    google_sheet.st.session_state["logged_in"] = True
    frame = gateway.read_sheet("Customer Reminder", purpose="customer_reminder", columns=COLUMNS)
    assert worksheet.get_calls == ["A:E"]
    assert frame.attrs["worksheet_row_numbers"] == [2]
    assert frame.iloc[0]["Mobile Number"] == "09876543210"


def test_mobile_search_on_historical_number_returns_customers_latest_current_row():
    frame = pd.DataFrame([
        {"Customer ID": "CUST-A", "Mobile Number": "9876543210", "Reminder Date": "2026-12-22", "Month & Year": "2026-12", "Calling User ID": "EMP01"},
        {"Customer ID": "CUST-A", "Mobile Number": "9123456789", "Reminder Date": "2027-01-05", "Month & Year": "2027-01", "Calling User ID": "EMP02"},
    ], columns=COLUMNS)
    frame.attrs["worksheet_row_numbers"] = [2, 3]
    records = records_from_frame(frame)
    match = search_customer_records(records, "Mobile Number", "9876543210")
    assert len(match) == 1
    assert match[0]["Customer ID"] == "CUST-A"
    assert match[0]["Mobile Number"] == "9123456789"
    assert match[0]["_worksheet_row"] == 3


def test_ambiguous_legacy_migration_remains_fail_closed_on_retry():
    from google_sheet import GoogleSheetsAccess
    client = FakeReminderClient()
    h = _legacy_16_headers()
    broken = ["FU-1", "", "9876543210", "", "", "", "", "", "", "", "22-12-2026", "Reminder Scheduled", "EMP01", "MISSING", "", ""]
    client.spreadsheet.sheets["Customer Call Follow-up"] = FakeReminderWorksheet([h, broken])
    gateway = GoogleSheetsAccess("sheet-id", {"Customer Reminder": COLUMNS}, client=client)
    first_ok, first_message = gateway.ensure_customer_reminder_worksheet()
    second_ok, second_message = gateway.ensure_customer_reminder_worksheet()
    assert not first_ok and not second_ok
    assert first_message == second_message
