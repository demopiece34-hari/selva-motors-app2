from types import SimpleNamespace

import google_sheet


class FakeWorksheet:
    def __init__(self, values, title="Spare Master"):
        self.values = values
        self.title = title
        self.ranges = []
        self.write_calls = 0

    def get(self, range_name):
        self.ranges.append(range_name)
        if range_name == "A1:Z1":
            return self.values[:1]
        if range_name == "A2:Z":
            return self.values[1:]
        return self.values


class FakeSpreadsheet:
    def __init__(self, worksheet=None, worksheets=None):
        self._worksheet = worksheet
        self._worksheets = list(worksheets or ([] if worksheet is None else [worksheet]))
        self.requested = []
        self.created = False
        self.list_calls = 0

    def worksheet(self, name):
        self.requested.append(name)
        if self._worksheet is not None and name == self._worksheet.title:
            return self._worksheet
        if name == "Spare Master" and self._worksheet is not None and self._worksheet.title == "Spare Master":
            return self._worksheet
        raise KeyError(f"Worksheet {name} not found")

    def worksheets(self):
        self.list_calls += 1
        return list(self._worksheets)

    def add_worksheet(self, *args, **kwargs):
        self.created = True
        raise AssertionError("Spare master lookup must never create a worksheet")


class FakeClient:
    def __init__(self, spreadsheet):
        self.spreadsheet = spreadsheet

    def open_by_key(self, _key):
        return self.spreadsheet


def _gateway(monkeypatch, spreadsheet):
    monkeypatch.setattr(
        google_sheet,
        "st",
        SimpleNamespace(session_state={"logged_in": True, "user_id": "tech1"}),
    )
    return google_sheet.GoogleSheetsAccess(
        spreadsheet_id="test-id",
        schemas={},
        client=FakeClient(spreadsheet),
    )


def test_read_existing_spare_master_is_bounded_read_only_and_authenticated(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Name", "Brand", "Compatible Model", "Selling Price"],
        ["34901KVN971S", "HERO SPROCKET ASSY", "Hero", "Splendor", "120.00"],
    ])
    spreadsheet = FakeSpreadsheet(worksheet)
    gateway = _gateway(monkeypatch, spreadsheet)

    rows = gateway.read_spare_master()

    assert len(rows) == 1
    assert rows[0]["Part Number"] == "34901KVN971S"
    assert rows[0]["Part Name"] == "HERO SPROCKET ASSY"
    assert worksheet.ranges == ["A:Z"]
    assert spreadsheet.requested == ["Spare Master"]
    assert spreadsheet.list_calls == 0
    assert spreadsheet.created is False
    assert worksheet.write_calls == 0


def test_read_spare_master_requires_authenticated_session(monkeypatch):
    monkeypatch.setattr(
        google_sheet,
        "st",
        SimpleNamespace(session_state={"logged_in": False}),
    )
    gateway = google_sheet.GoogleSheetsAccess(
        spreadsheet_id="test-id",
        schemas={},
        client=FakeClient(FakeSpreadsheet(FakeWorksheet([]))),
    )
    try:
        gateway.read_spare_master()
    except PermissionError as exc:
        assert "sign in" in str(exc).lower()
    else:
        raise AssertionError("Unauthenticated Spare Master read should be blocked.")


def test_missing_spare_master_discovers_existing_parts_master_by_headers(monkeypatch):
    parts_tab = FakeWorksheet([
        ["Spare Part No", "Spare Description", "Make", "Model", "MRP"],
        ["3345BAAL501S", "FRONT BRAKE CABLE", "Hero", "Splendor", "115.00"],
    ], title="Parts Master")
    unrelated = FakeWorksheet([
        ["Invoice Number", "Customer Name"],
        ["INV-1", "Example"],
    ], title="invoices")
    spreadsheet = FakeSpreadsheet(worksheet=None, worksheets=[unrelated, parts_tab])
    gateway = _gateway(monkeypatch, spreadsheet)

    rows = gateway.read_spare_master()

    assert len(rows) == 1
    assert rows[0]["Spare Part No"] == "3345BAAL501S"
    assert rows[0]["Spare Description"] == "FRONT BRAKE CABLE"
    assert parts_tab.ranges == ["A1:Z1", "A:Z"]
    assert unrelated.ranges == []
    assert spreadsheet.list_calls == 1
    assert spreadsheet.created is False


def test_discovery_supports_common_existing_tab_names_and_headers(monkeypatch):
    parts_tab = FakeWorksheet([
        ["Item Code", "Item Name", "Sale Price"],
        ["3345BAAL501S", "CABLE ASSY", "115.00"],
    ], title="Spares_Data")
    spreadsheet = FakeSpreadsheet(None, [parts_tab])
    gateway = _gateway(monkeypatch, spreadsheet)

    rows = gateway.read_spare_master()

    assert rows[0]["Item Code"] == "3345BAAL501S"
    assert spreadsheet.created is False



def test_discovery_handles_existing_tab_with_case_variant_title(monkeypatch):
    parts_tab = FakeWorksheet([
        ["Part Number", "Part Name"],
        ["3345BAAL501S", "BRAKE CABLE"],
    ], title="SPARE MASTER")
    spreadsheet = FakeSpreadsheet(None, [parts_tab])
    gateway = _gateway(monkeypatch, spreadsheet)

    rows = gateway.read_spare_master()

    assert rows[0]["Part Number"] == "3345BAAL501S"
    assert spreadsheet.created is False

def test_ambiguous_existing_master_tabs_fail_closed(monkeypatch):
    first = FakeWorksheet([
        ["Part Number", "Part Name"],
        ["111", "PART ONE"],
    ], title="Parts List")
    second = FakeWorksheet([
        ["Part No", "Spare Name"],
        ["222", "PART TWO"],
    ], title="Spare Parts")
    spreadsheet = FakeSpreadsheet(None, [first, second])
    gateway = _gateway(monkeypatch, spreadsheet)

    try:
        gateway.read_spare_master()
    except RuntimeError as exc:
        assert "More than one" in str(exc)
        assert "Parts List" in str(exc)
        assert "Spare Parts" in str(exc)
    else:
        raise AssertionError("Ambiguous spare masters must not be guessed.")
    assert spreadsheet.created is False


def test_missing_master_reports_existing_tabs_without_creating_anything(monkeypatch):
    unrelated = FakeWorksheet([["Invoice Number", "Customer Name"]], title="invoices")
    spreadsheet = FakeSpreadsheet(None, [unrelated])
    gateway = _gateway(monkeypatch, spreadsheet)
    try:
        gateway.read_spare_master()
    except RuntimeError as exc:
        message = str(exc)
        assert "No existing spare-parts master worksheet" in message
        assert "invoices" in message
    else:
        raise AssertionError("Missing spare master must fail with a useful discovery error.")
    assert spreadsheet.created is False
    assert unrelated.write_calls == 0
    assert unrelated.ranges == ["A1:Z1"]
