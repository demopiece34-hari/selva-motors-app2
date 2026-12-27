from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rto_module import rto_sequential_step_state, rto_step_facts, record_identity
from rto_plate_code import calculate_code_hmac

TEST_HMAC = calculate_code_hmac("IA0049527293", b"test-key-for-rto-hmac-at-least-32-bytes")


def base_record(month="2026-11", sales_no="1"):
    return {
        "Bike Sales Number": sales_no,
        "Customer Name": "Harish",
        "Phone Number": "09876543210",
        "Chassis Number": "",
        "VAHAN Application Number": "",
        "Registration Number": "",
        "HSRP Upload": "Pending",
        "Plate Received": "",
        "Application Status": "",
        "RC Download": "Pending",
        "Customer Received": "",
        "RTO Entry Month": month,
        "_row_number": 2,
    }


def complete_to(record, step):
    if step >= 1:
        record["Chassis Number"] = "CHASSIS001"
    if step >= 2:
        record["VAHAN Application Number"] = "VAHAN-001"
        record["Registration Number"] = "TN51AB0001"
    if step >= 3:
        record["HSRP Upload"] = "OK"
    if step >= 4:
        record["Plate Received"] = TEST_HMAC
        record["Customer Received"] = "Pending"
    if step >= 5:
        record["Application Status"] = "Submitted"
    if step >= 6:
        record["Customer Received"] = "Received"
    if step >= 7:
        record["RC Download"] = "OK"
    return record


def test_new_customer_has_only_step_one_unlocked():
    record = base_record()
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 1
    assert state["completed"] == [False] * 7
    assert state["locked"] == [False, True, True, True, True, True, True]


def test_saving_step_one_unlocks_only_step_two():
    record = base_record()
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 1
    record["Chassis Number"] = "CHASSIS001"
    state = rto_sequential_step_state(record)
    assert state["completed"][0] is True
    assert state["first_incomplete"] == 2
    assert state["locked"] == [False, False, True, True, True, True, True]


def test_failed_step_two_save_does_not_unlock_step_three():
    record = base_record()
    # A failed callback means there is no persisted VAHAN/registration value.
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 1
    record["Chassis Number"] = "CHASSIS001"
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 2
    assert state["locked"][2] is True


def test_sequential_unlocks_each_step_only_after_saved_data_exists():
    record = base_record()
    for next_step in range(1, 8):
        state = rto_sequential_step_state(record)
        assert state["first_incomplete"] == next_step
        record = complete_to(record, next_step)
        state = rto_sequential_step_state(record)
        if next_step < 7:
            assert state["first_incomplete"] == next_step + 1
            assert all(state["completed"][:next_step])
            assert all(state["locked"][next_step + 1:])
        else:
            assert state["all_completed"] is True
            assert state["completed"] == [True] * 7


def test_downstream_facts_do_not_bypass_incomplete_prior_step():
    record = complete_to(base_record(), 7)
    record["Chassis Number"] = ""
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 1
    assert state["completed"] == [False] * 7
    assert state["locked"] == [False, True, True, True, True, True, True]


def test_old_received_approval_pending_does_not_complete_plate_arrival():
    record = complete_to(base_record(), 3)
    record["Customer Received"] = "Old Received Approval Pending"
    record["Plate Received"] = ""
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 4
    assert state["completed"][:3] == [True, True, True]
    assert state["locked"][4] is True


def test_admin_approved_old_received_is_a_code_free_step_four_and_six_completion():
    record = complete_to(base_record(), 3)
    record.update({
        "Customer Received": "Old Received",
        "Application Status": "Submitted",
        "RC Download": "Pending",
    })
    state = rto_sequential_step_state(record)
    assert state["completed"][3] is True
    assert state["completed"][4] is True
    assert state["completed"][5] is True
    assert state["first_incomplete"] == 7


def test_invalid_or_blank_plate_value_does_not_complete_step_four():
    record = complete_to(base_record(), 3)
    record["Plate Received"] = "not-an-hmac"
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 4


def test_no_vehicle_data_is_a_saved_application_status_and_does_not_skip_receipt():
    record = complete_to(base_record(), 4)
    record["Application Status"] = "No Vehicle Data"
    state = rto_sequential_step_state(record)
    assert state["completed"][4] is True
    assert state["first_incomplete"] == 6


def test_customer_identity_remains_month_scoped_when_serial_restarts():
    november = base_record("2026-11", "1")
    december = base_record("2026-12", "1")
    assert record_identity(november) != record_identity(december)


def test_customer_step_state_does_not_carry_to_another_customer():
    complete = complete_to(base_record("2026-11", "1"), 5)
    new_customer = base_record("2026-11", "2")
    assert rto_sequential_step_state(complete)["first_incomplete"] == 6
    assert rto_sequential_step_state(new_customer)["first_incomplete"] == 1


def test_rc_step_requires_existing_rc_business_gate():
    record = complete_to(base_record(), 6)
    record["RC Download"] = "OK"
    record["Application Status"] = "No Vehicle Data"
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 7
    assert state["completed"][6] is False


class FakeColumn:
    def __init__(self, owner):
        self.owner = owner

    def button(self, label, **kwargs):
        self.owner.buttons.append((label, kwargs))
        return False

    def metric(self, *args, **kwargs):
        pass

    def write(self, *args, **kwargs):
        pass

    def caption(self, *args, **kwargs):
        pass

    def text_input(self, label, value="", **kwargs):
        return value


class FakeStreamlit:
    def __init__(self, session_state):
        from contextlib import nullcontext
        self.session_state = session_state
        self.buttons = []
        self.forms = []
        self._nullcontext = nullcontext

    def markdown(self, *args, **kwargs):
        pass

    def caption(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def success(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass

    def progress(self, *args, **kwargs):
        pass

    def columns(self, count, **kwargs):
        return [FakeColumn(self) for _ in range(count)]

    def container(self, **kwargs):
        return self._nullcontext()

    def form(self, key, **kwargs):
        self.forms.append(key)
        return self._nullcontext()

    def text_input(self, label, value="", **kwargs):
        return value

    def selectbox(self, label, options, index=0, **kwargs):
        if index is None:
            return None
        return options[index]

    def checkbox(self, *args, **kwargs):
        return False

    def form_submit_button(self, *args, **kwargs):
        return False


def test_rendered_navigation_disables_all_future_steps_and_shows_only_step_one_form(monkeypatch):
    import rto_module
    record = base_record()
    fake = FakeStreamlit({"user_id": "tech-1", "role": "Technician", "_employee_access": {}})
    monkeypatch.setattr(rto_module, "st", fake)
    rto_module.render_rto_sequential_stepper(
        record, update_record=lambda *args: (True, "saved"), read_records=lambda **kwargs: None,
        key_prefix="test",
    )
    assert len(fake.buttons) == 7
    assert [button[1]["disabled"] for button in fake.buttons] == [False, True, True, True, True, True, True]
    assert len(fake.forms) == 1
    assert "step1_form" in fake.forms[0]


def test_rendered_navigation_keeps_completed_steps_clickable_and_future_steps_locked(monkeypatch):
    import rto_module
    record = complete_to(base_record(), 2)
    fake = FakeStreamlit({"user_id": "tech-1", "role": "Technician", "_employee_access": {}})
    monkeypatch.setattr(rto_module, "st", fake)
    rto_module.render_rto_sequential_stepper(
        record, update_record=lambda *args: (True, "saved"), read_records=lambda **kwargs: None,
        key_prefix="test",
    )
    assert [button[1]["disabled"] for button in fake.buttons] == [False, False, False, True, True, True, True]
    assert len(fake.forms) == 1
    assert "step3_form" in fake.forms[0]


def test_switching_customer_resets_active_step_to_new_customers_first_incomplete(monkeypatch):
    import rto_module
    first = complete_to(base_record("2026-11", "1"), 5)
    second = base_record("2026-11", "2")
    state = {
        "user_id": "tech-1", "role": "Technician", "_employee_access": {},
        "_rto_stepper_customer_identity": record_identity(first),
        "_rto_stepper_active_step": 6,
    }
    fake = FakeStreamlit(state)
    monkeypatch.setattr(rto_module, "st", fake)
    rto_module.render_rto_sequential_stepper(
        second, update_record=lambda *args: (True, "saved"), read_records=lambda **kwargs: None,
        key_prefix="test",
    )
    assert state["_rto_stepper_customer_identity"] == record_identity(second)
    assert state["_rto_stepper_active_step"] == 1
    assert "step1_form" in fake.forms[0]


def test_new_valid_snapshot_recalculates_first_incomplete_for_same_customer(monkeypatch):
    import rto_module
    record = complete_to(base_record(), 2)
    identity = record_identity(record)
    state = {
        "user_id": "tech-1", "role": "Technician", "_employee_access": {},
        "_rto_snapshot": {"snapshot_id": "new-snapshot-id", "valid": True},
        "_rto_stepper_customer_identity": identity,
        "_rto_stepper_snapshot_id": "old-snapshot-id",
        "_rto_stepper_active_step": 2,
    }
    fake = FakeStreamlit(state)
    monkeypatch.setattr(rto_module, "st", fake)
    rto_module.render_rto_sequential_stepper(
        record, update_record=lambda *args: (True, "saved"), read_records=lambda **kwargs: None,
        key_prefix="test",
    )
    assert state["_rto_stepper_active_step"] == 3
    assert state["_rto_stepper_snapshot_id"] == "new-snapshot-id"
    assert "step3_form" in fake.forms[0]


def test_only_the_customer_workflow_selected_from_one_search_area_is_rendered(monkeypatch):
    import rto_module
    record = base_record()
    fake = FakeStreamlit({
        "user_id": "tech-1", "role": "Technician", "_employee_access": {},
        "_rto_active_customer_source": "rto_quick_search",
    })
    monkeypatch.setattr(rto_module, "st", fake)
    rto_module.render_rto_sequential_stepper(
        record, update_record=lambda *args: (True, "saved"), read_records=lambda **kwargs: None,
        key_prefix="rto_month",
    )
    assert fake.buttons == []
    assert fake.forms == []


def test_confirmed_step_save_refreshes_snapshot_and_keeps_quick_search_customer(monkeypatch):
    import pytest
    import rto_module

    class RerunSignal(BaseException):
        pass

    record = base_record()
    identity = record_identity(record)
    refreshed = dict(record, **{"Chassis Number": "CHASSIS001"})
    state = {
        "user_id": "tech-1", "_rto_search_context": {"entry_month": "2026-11", "search_type": "Customer Name", "query": "Harish"},
        "_rto_search_result_ids": [identity, "2026-11|2|3"],
        "_rto_search_match_types": {identity: "Exact match", "2026-11|2|3": "Exact match"},
        "_rto_quick_search_open_id": identity,
        "_rto_active_customer_source": "rto_quick_search",
    }
    fake = FakeStreamlit(state)
    fake.rerun = lambda: (_ for _ in ()).throw(RerunSignal())
    monkeypatch.setattr(rto_module, "st", fake)
    monkeypatch.setattr(
        rto_module, "_get_or_load_records",
        lambda read_records, force=False: ([refreshed], {"snapshot_id": "snapshot-after-save", "valid": True}),
    )
    with pytest.raises(RerunSignal):
        rto_module._rto_stepper_refresh_after_write(
            lambda **kwargs: None, identity, flash_message="Step 1 saved",
        )
    assert state["_rto_stepper_customer_identity"] == identity
    assert state["_rto_stepper_snapshot_id"] == "snapshot-after-save"
    assert state["_rto_stepper_active_step"] == 2
    assert state["_rto_search_result_ids"] == [identity]
    assert state["_rto_quick_search_open_id"] == identity
    assert state["_rto_search_context"]["entry_month"] == "2026-11"


def test_failed_server_save_does_not_refresh_or_change_unlocked_step(monkeypatch):
    import rto_module
    record = base_record()
    identity = record_identity(record)
    state = {"_rto_stepper_customer_identity": identity, "_rto_stepper_active_step": 1}
    fake = FakeStreamlit(state)
    monkeypatch.setattr(rto_module, "st", fake)
    reads = []
    rto_module._rto_stepper_save_changes(
        record=record,
        changes={"Chassis Number": "CHASSIS001"},
        update_record=lambda *args: (False, "simulated sheet write failure"),
        read_records=lambda **kwargs: reads.append(kwargs),
        identity=identity,
        success_message="Step 1 completed",
    )
    assert reads == []
    assert state["_rto_stepper_active_step"] == 1


def test_rc_download_stays_visibly_locked_when_no_vehicle_data_blocks_existing_rc_gate():
    record = complete_to(base_record(), 6)
    record["Application Status"] = "No Vehicle Data"
    record["RC Download"] = "Pending"
    state = rto_sequential_step_state(record)
    assert state["first_incomplete"] == 7
    assert state["locked"][6] is True
    assert state["rc_blocked_by_business_rule"] is True
