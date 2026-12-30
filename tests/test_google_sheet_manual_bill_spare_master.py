from types import SimpleNamespace

import google_sheet


class FakeWorksheet:
    def __init__(self, values):
        self.values = values
        self.ranges = []
        self.write_calls = 0

    def get(self, range_name):
        self.ranges.append(range_name)
        return self.values


class FakeSpreadsheet:
    def __init__(self, worksheet=None):
        self._worksheet = worksheet
        self.requested = []
        self.created = False

    def worksheet(self, name):
        self.requested.append(name)
        if name != "Spare Master" or self._worksheet is None:
            raise KeyError(f"Worksheet {name} not found")
        return self._worksheet

    def add_worksheet(self, *args, **kwargs):
        self.created = True
        raise AssertionError("Spare Master lookup must never create a worksheet")


class FakeClient:
    def __init__(self, spreadsheet):
        self.spreadsheet = spreadsheet

    def open_by_key(self, _key):
        return self.spreadsheet


def test_read_existing_spare_master_is_bounded_read_only_and_authenticated(monkeypatch):
    worksheet = FakeWorksheet([
        ["Part Number", "Part Name", "Brand", "Compatible Model", "Selling Price"],
        ["34901KVN971S", "HERO SPROCKET ASSY", "Hero", "Splendor", "120.00"],
    ])
    spreadsheet = FakeSpreadsheet(worksheet)
    monkeypatch.setattr(
        google_sheet,
        "st",
        SimpleNamespace(session_state={"logged_in": True, "user_id": "tech1"}),
    )
    gateway = google_sheet.GoogleSheetsAccess(
        spreadsheet_id="test-id",
        schemas={},
        client=FakeClient(spreadsheet),
    )

    rows = gateway.read_spare_master()

    assert len(rows) == 1
    assert rows[0]["Part Number"] == "34901KVN971S"
    assert rows[0]["Part Name"] == "HERO SPROCKET ASSY"
    assert worksheet.ranges == ["A:Z"]
    assert spreadsheet.requested == ["Spare Master"]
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


def test_missing_spare_master_does_not_create_worksheet(monkeypatch):
    spreadsheet = FakeSpreadsheet(None)
    monkeypatch.setattr(
        google_sheet,
        "st",
        SimpleNamespace(session_state={"logged_in": True}),
    )
    gateway = google_sheet.GoogleSheetsAccess(
        spreadsheet_id="test-id",
        schemas={},
        client=FakeClient(spreadsheet),
    )
    try:
        gateway.read_spare_master()
    except KeyError:
        pass
    else:
        raise AssertionError("Missing Spare Master worksheet should fail closed.")
    assert spreadsheet.created is False
    assert spreadsheet.requested == ["Spare Master"]
