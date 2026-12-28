import google_sheet


def test_app_required_rto_exports_are_publicly_available():
    required = [
        "ensure_rto_worksheet",
        "read_rto_record",
        "create_rto_record",
        "update_rto_record",
        "register_rto_plate_code",
        "verify_rto_collection_code",
        "complete_rto_handover",
        "request_rto_old_received",
        "list_rto_old_received_approvals",
        "decide_rto_old_received_approval",
    ]
    assert all(callable(getattr(google_sheet, name, None)) for name in required)


def test_rto_export_wrappers_delegate_to_configured_gateway(monkeypatch):
    class FakeGateway:
        def register_rto_plate_code(self, *args):
            return (True, ("register", args))

        def verify_rto_collection_code(self, *args):
            return (True, ("verify", args))

        def complete_rto_handover(self, *args):
            return (True, ("handover", args))

        def request_rto_old_received(self, *args):
            return (True, ("request", args))

        def list_rto_old_received_approvals(self):
            return ([{"request_id": "RTO-TEST"}], "")

        def decide_rto_old_received_approval(self, request_row_number, *, approve):
            return (True, ("decide", request_row_number, approve))

    monkeypatch.setattr(google_sheet, "_DEFAULT_GATEWAY", FakeGateway())
    assert google_sheet.register_rto_plate_code("1", "2026-11", 2, "digest")[1][0] == "register"
    assert google_sheet.verify_rto_collection_code("1", "2026-11", 2, "digest")[1][0] == "verify"
    assert google_sheet.complete_rto_handover("1", "2026-11", 2, "digest", True)[1][0] == "handover"
    assert google_sheet.request_rto_old_received("1", "2026-11", 2)[1][0] == "request"
    assert google_sheet.list_rto_old_received_approvals()[0][0]["request_id"] == "RTO-TEST"
    assert google_sheet.decide_rto_old_received_approval(3, approve=True)[1] == ("decide", 3, True)
