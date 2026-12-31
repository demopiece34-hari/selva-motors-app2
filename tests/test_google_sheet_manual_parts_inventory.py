from types import SimpleNamespace

import google_sheet


class FakeWorksheet:
    def __init__(self, values, title="Manual Parts Inventory"):
        self.values = [list(row) for row in values]
        self.title = title
        self.read_ranges = []
        self.append_calls = []
        self.update_calls = []
        self.range_update_calls = []
        self.fail_append = False
        self.fail_update = False

    def get(self, range_name):
        self.read_ranges.append(range_name)
        return [list(row) for row in self.values]

    def append_row(self, values, **kwargs):
        if self.fail_append:
            raise RuntimeError("offline")
        self.append_calls.append((list(values), dict(kwargs)))
        self.values.append(list(values))

    def update(self, range_name, values, **kwargs):
        self.range_update_calls.append((range_name, [list(row) for row in values], dict(kwargs)))
        if range_name == "A1:C1":
            while not self.values:
                self.values.append([])
            while len(self.values[0]) < 3:
                self.values[0].append("")
            self.values[0][:3] = list(values[0])

    def update_cell(self, row, col, value):
        if self.fail_update:
            raise RuntimeError("offline")
        self.update_calls.append((row, col, value))
        while len(self.values) < row:
            self.values.append([])
        while len(self.values[row - 1]) < col:
            self.values[row - 1].append("")
        self.values[row - 1][col - 1] = value


class WorksheetNotFound(Exception):
    pass


class FakeSpreadsheet:
    def __init__(self, worksheet=None):
        self._worksheet = worksheet
        self.requested = []
        self.created = False

    def worksheet(self, name):
        self.requested.append(name)
        if self._worksheet is None or name != self._worksheet.title:
            raise WorksheetNotFound(f"Worksheet {name} not found")
        return self._worksheet

    def add_worksheet(self, *args, **kwargs):
        self.created = True
        self._worksheet = FakeWorksheet([], title=kwargs.get("title", "Manual Parts Inventory"))
        return self._worksheet


class FakeClient:
    def __init__(self, spreadsheet):
        self.spreadsheet = spreadsheet

    def open_by_key(self, _key):
        return self.spreadsheet


def _gateway(monkeypatch, worksheet):
    monkeypatch.setattr(
        google_sheet,
        "st",
        SimpleNamespace(session_state={"logged_in": True, "user_id": "tech1"}),
    )
    spreadsheet = FakeSpreadsheet(worksheet)
    gateway = google_sheet.GoogleSheetsAccess(
        spreadsheet_id="test-id", schemas={}, client=FakeClient(spreadsheet)
    )
    return gateway, spreadsheet


def test_reads_exact_manual_parts_inventory_and_maps_existing_headers(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Description", "Price", "Part No"],
        ["FRONT BRAKE SHOE", "115.00", "34901KVN971S"],
    ])
    gateway, spreadsheet = _gateway(monkeypatch, worksheet)

    records = gateway.read_manual_parts_inventory()

    assert records == [{
        "Part Number": "34901KVN971S",
        "Part Description": "FRONT BRAKE SHOE",
        "Price": "115.00",
        "_row_number": 2,
    }]
    assert spreadsheet.requested == ["Manual Parts Inventory"]
    assert worksheet.read_ranges == ["A:Z"]
    assert spreadsheet.created is False
    assert worksheet.append_calls == []
    assert worksheet.update_calls == []


def test_first_time_scan_shows_new_part_then_saves_one_uppercase_record(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Description", "Price"],
    ])
    gateway, _ = _gateway(monkeypatch, worksheet)

    first_check = gateway.process_manual_parts_inventory_qr("34901KVN971S", "115.00")
    assert first_check["status"] == "new_part"
    assert worksheet.append_calls == []

    saved = gateway.process_manual_parts_inventory_qr(
        "34901KVN971S", "115.00", "Front brake shoe"
    )
    assert saved["status"] == "saved"
    assert saved["Part Description"] == "FRONT BRAKE SHOE"
    assert len(worksheet.append_calls) == 1
    assert worksheet.values[1] == ["34901KVN971S", "FRONT BRAKE SHOE", 115.0]

    repeated = gateway.process_manual_parts_inventory_qr(
        "34901KVN971S", "115.00", "SHOULD NOT OVERWRITE"
    )
    assert repeated["status"] == "part_already_exists"
    assert len(worksheet.values) == 2
    assert len(worksheet.append_calls) == 1
    assert worksheet.update_calls == []


def test_same_part_same_price_never_writes(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Description", "Price"],
        ["34901KVN971S", "FRONT BRAKE SHOE", "115.00"],
    ])
    gateway, _ = _gateway(monkeypatch, worksheet)

    result = gateway.process_manual_parts_inventory_qr("34901KVN971S", "115.00")

    assert result["status"] == "part_already_exists"
    assert worksheet.append_calls == []
    assert worksheet.update_calls == []


def test_higher_price_updates_only_the_existing_price_cell(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Description", "Price", "Notes"],
        ["34901KVN971S", "FRONT BRAKE SHOE", "115.00", "KEEP THIS"],
    ])
    gateway, _ = _gateway(monkeypatch, worksheet)

    result = gateway.process_manual_parts_inventory_qr("34901KVN971S", "120.00")

    assert result["status"] == "price_updated"
    assert result["Existing Price"].as_tuple().exponent == -2
    assert worksheet.update_calls == [(2, 3, 120.0)]
    assert worksheet.append_calls == []
    assert worksheet.values[1] == ["34901KVN971S", "FRONT BRAKE SHOE", 120.0, "KEEP THIS"]


def test_lower_price_never_overwrites_existing_price(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Description", "Price"],
        ["34901KVN971S", "FRONT BRAKE SHOE", "120.00"],
    ])
    gateway, _ = _gateway(monkeypatch, worksheet)

    result = gateway.process_manual_parts_inventory_qr("34901KVN971S", "115.00")

    assert result["status"] == "lower_price"
    assert worksheet.values[1][2] == "120.00"
    assert worksheet.append_calls == []
    assert worksheet.update_calls == []


def test_part_number_comparison_ignores_case_and_padding_spaces(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Description", "Price"],
        [" 34901KVN971S ", "FRONT BRAKE SHOE", "115.00"],
    ])
    gateway, _ = _gateway(monkeypatch, worksheet)

    result = gateway.process_manual_parts_inventory_qr("34901KVN971S", "115.00")

    assert result["status"] == "part_already_exists"
    assert worksheet.append_calls == []
    assert worksheet.update_calls == []


def test_failed_append_is_reported_and_no_success_is_returned(monkeypatch):
    worksheet = FakeWorksheet([["Part Number", "Part Description", "Price"]])
    worksheet.fail_append = True
    gateway, _ = _gateway(monkeypatch, worksheet)

    try:
        gateway.process_manual_parts_inventory_qr("34901KVN971S", "115.00", "BRAKE SHOE")
    except RuntimeError as exc:
        assert "could not save" in str(exc).lower()
    else:
        raise AssertionError("A failed Google Sheets append must not be reported as saved.")


def test_failed_price_update_is_reported_and_no_success_is_returned(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Description", "Price"],
        ["34901KVN971S", "FRONT BRAKE SHOE", "115.00"],
    ])
    worksheet.fail_update = True
    gateway, _ = _gateway(monkeypatch, worksheet)

    try:
        gateway.process_manual_parts_inventory_qr("34901KVN971S", "120.00")
    except RuntimeError as exc:
        assert "could not update" in str(exc).lower()
    else:
        raise AssertionError("A failed price update must not be reported as successful.")


def test_inventory_read_requires_authenticated_session(monkeypatch):
    worksheet = FakeWorksheet([["Part Number", "Part Description", "Price"]])
    monkeypatch.setattr(
        google_sheet,
        "st",
        SimpleNamespace(session_state={"logged_in": False}),
    )
    gateway = google_sheet.GoogleSheetsAccess(
        spreadsheet_id="test-id", schemas={}, client=FakeClient(FakeSpreadsheet(worksheet))
    )

    try:
        gateway.read_manual_parts_inventory()
    except PermissionError as exc:
        assert "sign in" in str(exc).lower()
    else:
        raise AssertionError("Unauthenticated inventory access must be blocked.")


def test_duplicate_existing_part_rows_fail_closed_without_writing(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Description", "Price"],
        ["34901KVN971S", "FRONT BRAKE SHOE", "115.00"],
        [" 34901KVN971S ", "OLD DUPLICATE", "110.00"],
    ])
    gateway, _ = _gateway(monkeypatch, worksheet)

    try:
        gateway.process_manual_parts_inventory_qr("34901KVN971S", "120.00")
    except RuntimeError as exc:
        assert "more than once" in str(exc).lower()
    else:
        raise AssertionError("Ambiguous duplicate inventory rows must fail closed.")
    assert worksheet.append_calls == []
    assert worksheet.update_calls == []


def test_combined_header_in_one_cell_is_repaired_without_touching_inventory_rows(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number Part Description Price"],
        ["34901KVN971S", "FRONT BRAKE SHOE", "115.00"],
    ])
    gateway, _ = _gateway(monkeypatch, worksheet)

    records = gateway.read_manual_parts_inventory()

    assert records == [{
        "Part Number": "34901KVN971S",
        "Part Description": "FRONT BRAKE SHOE",
        "Price": "115.00",
        "_row_number": 2,
    }]
    assert worksheet.range_update_calls == [(
        "A1:C1", [["Part Number", "Part Description", "Price"]], {"value_input_option": "RAW"}
    )]
    assert worksheet.values[0] == ["Part Number", "Part Description", "Price"]
    assert worksheet.values[1] == ["34901KVN971S", "FRONT BRAKE SHOE", "115.00"]


def test_empty_existing_inventory_tab_gets_headers_only(monkeypatch):
    worksheet = FakeWorksheet([])
    gateway, _ = _gateway(monkeypatch, worksheet)

    assert gateway.read_manual_parts_inventory() == []
    assert worksheet.range_update_calls == [(
        "A1:C1", [["Part Number", "Part Description", "Price"]], {"value_input_option": "RAW"}
    )]


def test_missing_exact_inventory_tab_is_created_once_with_three_headers(monkeypatch):
    monkeypatch.setattr(
        google_sheet,
        "st",
        SimpleNamespace(session_state={"logged_in": True, "user_id": "tech1"}),
    )
    spreadsheet = FakeSpreadsheet(None)
    gateway = google_sheet.GoogleSheetsAccess(
        spreadsheet_id="test-id", schemas={}, client=FakeClient(spreadsheet)
    )

    assert gateway.read_manual_parts_inventory() == []
    assert spreadsheet.created is True
    assert spreadsheet.requested == ["Manual Parts Inventory"]
    assert spreadsheet._worksheet.values == [["Part Number", "Part Description", "Price"]]
    assert spreadsheet._worksheet.range_update_calls == [(
        "A1:C1", [["Part Number", "Part Description", "Price"]], {"value_input_option": "RAW"}
    )]
