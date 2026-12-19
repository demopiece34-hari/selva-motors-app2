from __future__ import annotations

import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from device_registry import FirestoreDeviceRegistry, new_device_token

IST = ZoneInfo("Asia/Kolkata")


class FakeSnapshot:
    def __init__(self, exists, data=None):
        self.exists = exists
        self._data = dict(data or {})

    def to_dict(self):
        return dict(self._data)


class FakeTransaction:
    def __init__(self, client):
        self.client = client
        self.operations = []

    def create(self, ref, data):
        self.operations.append(("create", ref, dict(data)))

    def set(self, ref, data):
        self.operations.append(("set", ref, dict(data)))

    def update(self, ref, data):
        self.operations.append(("update", ref, dict(data)))

    def commit(self):
        for op, ref, data in self.operations:
            bucket = self.client._collections.setdefault(ref.collection_name, {})
            if op == "create":
                if ref.doc_id in bucket:
                    raise RuntimeError("Already exists")
                bucket[ref.doc_id] = data
            elif op == "set":
                bucket[ref.doc_id] = data
            else:
                if ref.doc_id not in bucket:
                    raise RuntimeError("Document not found")
                bucket[ref.doc_id].update(data)


class FakeDocument:
    def __init__(self, client, collection_name, doc_id):
        self.client = client
        self.collection_name = collection_name
        self.doc_id = doc_id
        self.id = doc_id

    def get(self, transaction=None):
        data = self.client._collections.get(self.collection_name, {}).get(self.doc_id)
        return FakeSnapshot(data is not None, data)

    def create(self, data):
        with self.client._lock:
            bucket = self.client._collections.setdefault(self.collection_name, {})
            if self.doc_id in bucket:
                raise RuntimeError("Already exists")
            bucket[self.doc_id] = dict(data)

    def update(self, data):
        with self.client._lock:
            bucket = self.client._collections.setdefault(self.collection_name, {})
            if self.doc_id not in bucket:
                raise RuntimeError("Document not found")
            bucket[self.doc_id].update(dict(data))


class FakeQuery:
    def __init__(self, client, collection_name, limit_value=50):
        self.client = client
        self.collection_name = collection_name
        self.limit_value = limit_value

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def stream(self):
        data = self.client._collections.get(self.collection_name, {})
        snapshots = [FakeSnapshot(True, value) for value in data.values()]
        snapshots.sort(key=lambda item: str(item.to_dict().get("Timestamp", "")), reverse=True)
        return iter(snapshots[: self.limit_value])


class FakeCollection:
    def __init__(self, client, collection_name):
        self.client = client
        self.collection_name = collection_name

    def document(self, doc_id):
        return FakeDocument(self.client, self.collection_name, doc_id)

    def order_by(self, *args, **kwargs):
        return FakeQuery(self.client, self.collection_name)


class FakeFirestore:
    def __init__(self):
        self._collections = {}
        self._lock = threading.RLock()

    def collection(self, name):
        return FakeCollection(self, name)

    def transaction(self, max_attempts=5):
        return FakeTransaction(self)


def fake_transactional(callback):
    def run(transaction):
        # Serialize callback + commit to model Firestore transaction retry/serializability.
        with transaction.client._lock:
            result = callback(transaction)
            transaction.commit()
            return result
    return run


def make_registry(now=None):
    db = FakeFirestore()
    registry = FirestoreDeviceRegistry(
        db,
        pepper="test-pepper-that-is-longer-than-thirty-two-bytes",
        transactional=fake_transactional,
        now_func=lambda: now or datetime(2026, 11, 30, 12, 42, 0, tzinfo=IST),
    )
    return registry, db


def test_token_is_random_and_long_enough_for_device_binding():
    first = new_device_token()
    second = new_device_token()
    assert len(first) >= 32
    assert first != second


def test_one_employee_one_device_and_one_device_one_employee():
    registry, _ = make_registry()
    device_a = new_device_token()
    device_b = new_device_token()

    assert registry.register_first_device("EMP-001", device_a)["code"] == "REGISTERED"
    assert registry.validate_device("EMP-001", device_a)["ok"] is True
    assert registry.register_first_device("EMP-001", device_a)["code"] == "ALREADY_REGISTERED"
    assert registry.register_first_device("EMP-001", device_b)["code"] == "ACCOUNT_BOUND"
    assert registry.register_first_device("EMP-002", device_a)["code"] == "DEVICE_IN_USE"
    assert registry.register_first_device("EMP-002", device_b)["code"] == "REGISTERED"
    assert registry.validate_device("EMP-002", device_b)["ok"] is True


def test_invalid_missing_or_mismatched_tokens_fail_closed():
    registry, _ = make_registry()
    token = new_device_token()
    registry.register_first_device("EMP-001", token)

    assert registry.validate_device("EMP-001", "")["code"] == "ACCOUNT_BOUND"
    assert registry.validate_device("EMP-001", "too-short") ["code"] == "INVALID_TOKEN"
    assert registry.validate_device("EMP-001", new_device_token())["code"] == "ACCOUNT_BOUND"
    assert registry.validate_device("UNKNOWN", token)["code"] in {"DEVICE_IN_USE", "NOT_REGISTERED"}


def test_admin_reset_revokes_old_token_and_allows_replacement():
    registry, db = make_registry()
    old_token = new_device_token()
    new_token = new_device_token()
    assert registry.register_first_device("EMP-001", old_token)["ok"]

    with pytest.raises(PermissionError):
        registry.reset_employee_device("EMP-001", "MGR-01", "Manager")

    reset = registry.reset_employee_device("EMP-001", "ADM-01", "Admin")
    assert reset["ok"] is True
    assert registry.validate_device("EMP-001", old_token)["ok"] is False
    assert registry.employee_status("EMP-001")["status"] == "RESET_REQUIRED"
    assert registry.register_first_device("EMP-001", new_token)["code"] == "REGISTERED"
    assert registry.validate_device("EMP-001", new_token)["ok"] is True

    device_docs = db._collections[registry.registry_collection]
    old_doc = device_docs[registry._device_doc_id(registry._token_digest(old_token))]
    assert old_doc["status"] == "REVOKED"


def test_admin_reset_is_blocked_while_attendance_save_is_in_progress():
    registry, _ = make_registry()
    token = new_device_token()
    assert registry.register_first_device("EMP-001", token)["ok"]
    claim = registry.claim_daily_attendance("EMP-001", "2026-11-30", "Kilvelur", token)
    assert claim["ok"] is True

    reset = registry.reset_employee_device("EMP-001", "ADM-01", "Admin")
    assert reset["ok"] is False
    assert reset["code"] == "ATTENDANCE_IN_PROGRESS"

    registry.mark_daily_attendance_saved("EMP-001", "2026-11-30")
    reset_after_save = registry.reset_employee_device("EMP-001", "ADM-01", "Admin")
    assert reset_after_save["ok"] is True


def test_daily_attendance_claim_revalidates_device_and_is_unique():
    registry, _ = make_registry()
    token = new_device_token()
    registry.register_first_device("EMP-001", token)

    first = registry.claim_daily_attendance("EMP-001", "2026-11-30", "Kilvelur", token)
    second = registry.claim_daily_attendance("EMP-001", "2026-11-30", "Kilvelur", token)
    assert first["ok"] is True
    assert second["ok"] is False
    assert second["code"] == "DUPLICATE"

    registry.mark_daily_attendance_saved("EMP-001", "2026-11-30")
    assert registry.claim_daily_attendance("EMP-001", "2026-11-30", "Kilvelur", token)["code"] == "DUPLICATE"


def test_claim_fails_if_admin_reset_won_before_claim_transaction():
    registry, _ = make_registry()
    token = new_device_token()
    registry.register_first_device("EMP-001", token)
    registry.reset_employee_device("EMP-001", "ADM-01", "Admin")

    result = registry.claim_daily_attendance("EMP-001", "2026-11-30", "Kilvelur", token)
    assert result["ok"] is False
    assert result["code"] == "DEVICE_REVOKED"


def test_competing_employees_cannot_register_the_same_device_token():
    registry, _ = make_registry()
    token = new_device_token()
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt(employee_id):
        barrier.wait()
        outcomes.append(registry.register_first_device(employee_id, token))

    workers = [
        threading.Thread(target=attempt, args=("EMP-001",)),
        threading.Thread(target=attempt, args=("EMP-002",)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert sum(bool(item.get("ok")) for item in outcomes) == 1
    assert {item.get("code") for item in outcomes} == {"REGISTERED", "DEVICE_IN_USE"}


def test_competing_devices_cannot_register_to_the_same_employee():
    registry, _ = make_registry()
    tokens = [new_device_token(), new_device_token()]
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt(token):
        barrier.wait()
        outcomes.append(registry.register_first_device("EMP-001", token))

    workers = [threading.Thread(target=attempt, args=(token,)) for token in tokens]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert sum(bool(item.get("ok")) for item in outcomes) == 1
    assert {item.get("code") for item in outcomes} == {"REGISTERED", "ACCOUNT_BOUND"}


def test_admin_qr_generation_stores_only_digest_and_resolves_employee_row():
    registry, db = make_registry()
    generated = registry.generate_employee_qr("EMP-QR-01", 7, "ADMIN-01", "Admin")
    assert generated["ok"] is True
    token = generated["token"]
    assert registry.resolve_employee_qr(token) == {
        "ok": True,
        "code": "VALID",
        "employee_id": "EMP-QR-01",
        "employee_sheet_row": 7,
    }
    stored = db._collections[registry.qr_collection]
    assert all(token not in repr(value) for value in stored.values())
    assert any("token_digest" in value for value in stored.values())


def test_qr_regeneration_revokes_old_token_immediately():
    registry, db = make_registry()
    first = registry.generate_employee_qr("EMP-QR-02", 8, "ADMIN-01", "Admin")
    second = registry.generate_employee_qr("EMP-QR-02", 9, "ADMIN-01", "Admin")
    assert first["ok"] and second["ok"]
    assert registry.resolve_employee_qr(first["token"])["ok"] is False
    assert registry.resolve_employee_qr(second["token"])["employee_sheet_row"] == 9
    assert registry.employee_qr_status("EMP-QR-02")["status"] == "ACTIVE"


def test_qr_revocation_immediately_blocks_old_code():
    registry, _ = make_registry()
    generated = registry.generate_employee_qr("EMP-QR-03", 10, "ADMIN-01", "Admin")
    revoked = registry.revoke_employee_qr("EMP-QR-03", "ADMIN-01", "Admin")
    assert revoked["ok"] is True
    assert registry.resolve_employee_qr(generated["token"])["code"] == "QR_REVOKED"
    assert registry.employee_qr_status("EMP-QR-03")["status"] == "REVOKED"


def test_qr_generate_and_revoke_are_admin_only():
    registry, _ = make_registry()
    with pytest.raises(PermissionError):
        registry.generate_employee_qr("EMP-QR-04", 11, "MGR-01", "Manager")
    with pytest.raises(PermissionError):
        registry.revoke_employee_qr("EMP-QR-04", "MGR-01", "Manager")


def test_qr_claim_revalidates_qr_device_and_daily_idempotency_atomically():
    registry, _ = make_registry()
    device = new_device_token()
    assert registry.register_first_device("EMP-QR-05", device)["ok"]
    qr = registry.generate_employee_qr("EMP-QR-05", 12, "ADMIN-01", "Admin")["token"]
    first = registry.claim_daily_attendance(
        "EMP-QR-05", "2026-11-30", "Kilvelur", device,
        qr_token=qr, idempotency_nonce=new_device_token(),
    )
    second = registry.claim_daily_attendance(
        "EMP-QR-05", "2026-11-30", "Kilvelur", device, qr_token=qr,
    )
    assert first["ok"] is True
    assert second["code"] == "DUPLICATE"


def test_qr_claim_rejects_wrong_employee_qr():
    registry, _ = make_registry()
    device = new_device_token()
    assert registry.register_first_device("EMP-QR-06", device)["ok"]
    other_qr = registry.generate_employee_qr("EMP-QR-OTHER", 13, "ADMIN-01", "Admin")["token"]
    result = registry.claim_daily_attendance(
        "EMP-QR-06", "2026-11-30", "Kilvelur", device, qr_token=other_qr,
    )
    assert result["ok"] is False
    assert result["code"] == "QR_REVOKED"


def test_qr_revoke_is_blocked_while_attendance_claim_is_in_progress():
    registry, _ = make_registry()
    device = new_device_token()
    assert registry.register_first_device("EMP-QR-07", device)["ok"]
    qr = registry.generate_employee_qr("EMP-QR-07", 14, "ADMIN-01", "Admin")["token"]
    claim = registry.claim_daily_attendance(
        "EMP-QR-07", "2026-11-30", "Kilvelur", device, qr_token=qr,
    )
    assert claim["ok"]
    revoked = registry.revoke_employee_qr("EMP-QR-07", "ADMIN-01", "Admin")
    assert revoked["ok"] is False
    assert revoked["code"] == "ATTENDANCE_IN_PROGRESS"


def test_security_audit_uses_ist_and_never_contains_device_tokens_or_digests():
    registry, db = make_registry()
    token = new_device_token()
    registry.register_first_device("EMP-001", token)
    registry.validate_device("EMP-002", token)
    events = registry.list_recent_audit_events(limit=50)
    assert events
    rendered = repr(events)
    assert token not in rendered
    assert registry._token_digest(token) not in rendered
    assert all(event["Date"] == "30-11-2026" for event in events)
    assert all(event["Time"] == "12:42:00 PM" for event in events)
    assert all("Result" in event and event["Result"] in {"Allowed", "Blocked"} for event in events)


def test_registry_never_writes_to_google_sheets_or_adds_attendance_fields():
    from pathlib import Path
    import ast

    root = Path(__file__).resolve().parents[1]
    source = (root / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    sheets_node = next(
        node for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "SHEETS" for target in node.targets)
    )
    schemas = ast.literal_eval(sheets_node.value)
    assert schemas["attendance"] == [
        "Date", "Time", "User ID", "Technician Name", "Role",
        "Attendance Status", "Latitude", "Longitude", "Distance Meter", "Selfie Saved",
    ]
    registry_source = (root / "device_registry.py").read_text(encoding="utf-8")
    assert "gspread" not in registry_source
    assert "append_row" not in registry_source
    assert "token_digest" in registry_source


def test_requirements_declares_private_firestore_dependency():
    from pathlib import Path
    requirements = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text(encoding="utf-8")
    assert "google-cloud-firestore>=2.16,<3" in requirements


def test_attendance_submission_enforces_server_validation_order_and_double_device_check():
    from pathlib import Path
    import ast

    root = Path(__file__).resolve().parents[1]
    source = (root / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    auto_save = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "auto_save_attendance_from_gps"
    )
    body = ast.unparse(auto_save)
    ordered_fragments = [
        "if not st.session_state.get('logged_in')",
        'get_device_registry()',
        "normalize_branch(st.session_state.get('employee_location', ''))",
        'distance_meter(',
        "attendance_record_exists_for_date(user_id, precheck_date, force_refresh=True)",
        'submission_instant = app_now()',
        'registry.claim_daily_attendance(',
        'attendance_date_time_fields(submission_instant)',
        'append_row(',
        'registry.mark_daily_attendance_saved(',
    ]
    # The fail() audit helper appears before the main validation path and also
    # calls get_device_registry(); evaluate ordering only after the login guard.
    login_position = body.index(ordered_fragments[0])
    positions = [login_position] + [body.index(fragment, login_position + len(ordered_fragments[0])) for fragment in ordered_fragments[1:]]
    assert positions == sorted(positions)

    write_guard = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_verify_attendance_write_context"
    )
    guard_source = ast.unparse(write_guard)
    assert 'get_device_registry().validate_device(employee_id, token)' in guard_source
    assert 'registry.claim_daily_attendance(user_id, submission_instant.date().isoformat(), employee_branch, device_token, qr_token=qr_token' in body
    assert 'get_employee_branch_gps_config()' in guard_source

    append_wrapper = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "append_row"
    )
    append_source = ast.unparse(append_wrapper)
    assert '_attendance_capability is not _ATTENDANCE_WRITE_CAPABILITY' in append_source


def test_attendance_page_checks_device_registration_before_gps_controls():
    from pathlib import Path
    import ast

    source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    page = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "page_attendance"
    )
    body = ast.unparse(page)
    assert body.index("ensure_attendance_device_registration()") < body.index("get_geolocation()")
    assert "normalize_branch(st.session_state.get('employee_location', ''))" in body


def test_admin_device_management_is_inside_admin_only_page():
    from pathlib import Path
    import ast

    source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    page = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "page_admin_panel"
    )
    body = ast.unparse(page)
    assert 'if not is_admin()' in body
    assert 'reset_employee_device(' in body
    assert "admin_id=str(st.session_state.get('user_id', ''))" in body
    assert "admin_role=str(st.session_state.get('role', ''))" in body


def test_raw_device_token_is_not_persisted_in_firestore_documents():
    registry, db = make_registry()
    token = new_device_token()
    assert registry.register_first_device("EMP-001", token)["ok"]
    serialized = repr(db._collections)
    assert token not in serialized
    assert registry._token_digest(token) in serialized  # only the keyed digest, not the token


def test_firestore_outage_fails_closed_for_validation_registration_and_claim():
    class BrokenFirestore:
        def collection(self, name):
            raise ConnectionError("offline")

        def transaction(self, max_attempts=5):
            raise ConnectionError("offline")

    registry = FirestoreDeviceRegistry(
        BrokenFirestore(),
        pepper="test-pepper-that-is-longer-than-thirty-two-bytes",
        transactional=fake_transactional,
    )
    token = new_device_token()
    assert registry.validate_device("EMP-001", token)["code"] == "SERVICE_UNAVAILABLE"
    assert registry.register_first_device("EMP-001", token)["code"] == "SERVICE_UNAVAILABLE"
    assert registry.claim_daily_attendance("EMP-001", "2026-11-30", "Kilvelur", token)["code"] == "SERVICE_UNAVAILABLE"


def test_audit_records_admin_reset_event_and_does_not_change_attendance_records():
    registry, db = make_registry()
    token = new_device_token()
    registry.register_first_device("EMP-001", token)
    reset = registry.reset_employee_device("EMP-001", "ADMIN-77", "Admin")
    assert reset["ok"] is True

    events = registry.list_recent_audit_events()
    reset_events = [event for event in events if event.get("Event Type") == "ADMIN_DEVICE_RESET"]
    assert reset_events
    assert reset_events[0]["Admin ID"] == "ADMIN-77"
    assert reset_events[0]["Result"] == "Allowed"
    assert "attendance" not in db._collections


def test_browser_token_bridge_does_not_log_token_or_place_it_in_urls():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    bridge = (root / "device_token_bridge" / "index.html").read_text(encoding="utf-8")
    assert "console.log" not in bridge
    assert "window.location.href" not in bridge
    assert "window.localStorage" in bridge
    assert "event.source !== window.parent" in bridge
    assert "event.origin !== expectedParentOrigin" in bridge


def test_google_sheets_gateway_denies_direct_and_atomic_attendance_appends():
    from google_sheet import GoogleSheetsAccess

    class Worksheet:
        def __init__(self):
            self.append_calls = 0

        def append_row(self, values, **kwargs):
            self.append_calls += 1

    class Spreadsheet:
        def __init__(self):
            self.ws = Worksheet()

        def worksheet(self, name):
            assert name == "attendance"
            return self.ws

    class Client:
        def __init__(self, spreadsheet):
            self.spreadsheet = spreadsheet

        def open_by_key(self, sheet_id):
            return self.spreadsheet

    schema = [
        "Date", "Time", "User ID", "Technician Name", "Role",
        "Attendance Status", "Latitude", "Longitude", "Distance Meter", "Selfie Saved",
    ]
    spreadsheet = Spreadsheet()
    gateway = GoogleSheetsAccess(
        spreadsheet_id="private-test-sheet",
        schemas={"attendance": schema},
        client=Client(spreadsheet),
    )
    row = {column: "test" for column in schema}

    ok, message = gateway.append_row("attendance", row, columns=schema)
    assert ok is False
    assert "Direct attendance append is blocked" in message
    assert spreadsheet.ws.append_calls == 0

    batch_ok, batch_message = gateway.append_rows_atomic([("attendance", row)])
    assert batch_ok is False
    assert "cannot use atomic batch append" in batch_message
    assert spreadsheet.ws.append_calls == 0


def test_app_installs_private_capability_and_passes_it_only_for_validated_attendance():
    from pathlib import Path
    import ast

    root = Path(__file__).resolve().parents[1]
    app_source = (root / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(app_source)
    assert "configure_attendance_append_capability(_ATTENDANCE_WRITE_CAPABILITY)" in app_source
    assert "_ATTENDANCE_WRITE_CAPABILITY = configure_attendance_append_capability" in app_source

    append_wrapper = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "append_row"
    )
    body = ast.unparse(append_wrapper)
    assert "_attendance_capability=_ATTENDANCE_WRITE_CAPABILITY if sheet_name == 'attendance' else None" in body
    assert "_verify_attendance_write_context(row_dict)" in body


def test_google_sheet_attendance_capability_is_stable_across_reruns():
    from google_sheet import configure_attendance_append_capability

    first = configure_attendance_append_capability(object())
    second = configure_attendance_append_capability(object())
    assert first is second


def test_simultaneous_qr_attendance_claims_allow_only_one_daily_claim():
    registry, _ = make_registry()
    device = new_device_token()
    assert registry.register_first_device("EMP-QR-CONCURRENT", device)["ok"]
    qr = registry.generate_employee_qr(
        "EMP-QR-CONCURRENT", 22, "ADMIN-01", "Admin"
    )["token"]
    barrier = threading.Barrier(2)
    outcomes = []

    def attempt():
        barrier.wait()
        outcomes.append(registry.claim_daily_attendance(
            "EMP-QR-CONCURRENT", "2026-12-17", "Kilvelur", device,
            qr_token=qr, idempotency_nonce=new_device_token(),
        ))

    workers = [threading.Thread(target=attempt) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert sum(bool(item.get("ok")) for item in outcomes) == 1
    assert {item.get("code") for item in outcomes} == {"CLAIMED", "DUPLICATE"}
