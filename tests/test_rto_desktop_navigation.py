from pathlib import Path
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import rto_module
from rto_module import (
    RTO_COLUMNS, RTO_MAIN_SECTIONS, RTO_SMART_STAGES, RTO_STAGE_ACTIONS,
    rto_first_incomplete_step, rto_workflow_progress, rto_workflow_stage,
    customer_collection_step_ready,
    _find_month_scoped_matches, _consume_manual_code_submission,
)
from rto_plate_code import calculate_code_hmac

TEST_SECRET = b"desktop-rto-workflow-test-secret-at-least-32-bytes"
TEST_HMAC = calculate_code_hmac("IA0049527293", TEST_SECRET)


def record(**updates):
    base = {
        "Bike Sales Number": "1", "Customer Name": "Customer One", "Phone Number": "9876543210",
        "Chassis Number": "CHASSIS001", "VAHAN Application Number": "VAHAN-001",
        "Registration Number": "TN51AB0001", "HSRP Upload": "OK", "Plate Received": TEST_HMAC,
        "Application Status": "Submitted", "RC Download": "Pending",
        "RTO Record Date": "2026-12-01", "RTO Entry Month": "2026-12", "Customer Received": "Pending",
        "_row_number": 2,
    }
    base.update(updates)
    return base


def test_desktop_top_level_navigation_has_exact_five_sections():
    assert RTO_MAIN_SECTIONS == (
        "RTO Overview", "RTO Workflow", "Monthly Search", "Smart RTO", "RTO Reports"
    )


def test_new_customer_starts_at_step_one_and_locks_all_future_steps():
    item = record(**{"Chassis Number": "", "VAHAN Application Number": "", "Registration Number": "", "HSRP Upload": "Pending", "Plate Received": "", "Application Status": "", "Customer Received": "", "RC Download": "Pending"})
    progress = rto_workflow_progress(item)
    assert rto_first_incomplete_step(item) == 1
    assert [row["completed"] for row in progress] == [False] * 7


def test_successfully_saved_step_one_opens_step_two():
    item = record(**{"VAHAN Application Number": "", "Registration Number": "", "HSRP Upload": "Pending", "Plate Received": "", "Application Status": "", "Customer Received": "", "RC Download": "Pending"})
    assert rto_first_incomplete_step(item) == 2
    assert rto_workflow_progress(item)[0]["completed"] is True


def test_step_two_failure_or_incomplete_data_keeps_step_two_current():
    item = record(**{"VAHAN Application Number": "", "Registration Number": "", "HSRP Upload": "Pending", "Plate Received": "", "Application Status": "", "Customer Received": "", "RC Download": "Pending"})
    assert rto_first_incomplete_step(item) == 2
    assert rto_workflow_progress(item)[1]["completed"] is False


def test_downstream_saved_values_do_not_bypass_missing_step_two():
    item = record(**{"VAHAN Application Number": "", "Registration Number": "", "HSRP Upload": "OK", "Plate Received": TEST_HMAC, "Application Status": "Submitted", "Customer Received": "Received", "RC Download": "OK"})
    progress = rto_workflow_progress(item)
    assert rto_first_incomplete_step(item) == 2
    assert progress[1]["completed"] is False
    assert all(row["needs_review"] for row in progress[2:])


def test_each_successful_stage_advances_exactly_one_step():
    values = [
        record(**{"Chassis Number": "", "VAHAN Application Number": "", "Registration Number": "", "HSRP Upload": "Pending", "Plate Received": "", "Application Status": "", "Customer Received": "", "RC Download": "Pending"}),
        record(**{"VAHAN Application Number": "", "Registration Number": "", "HSRP Upload": "Pending", "Plate Received": "", "Application Status": "", "Customer Received": "", "RC Download": "Pending"}),
        record(**{"HSRP Upload": "Pending", "Plate Received": "", "Application Status": "", "Customer Received": "", "RC Download": "Pending"}),
        record(**{"Plate Received": "", "Application Status": "", "Customer Received": "", "RC Download": "Pending"}),
        record(**{"Application Status": "", "Customer Received": "", "RC Download": "Pending"}),
        record(**{"Customer Received": "Pending", "RC Download": "Pending"}),
        record(**{"Customer Received": "Received", "RC Download": "Pending"}),
        record(**{"Customer Received": "Received", "RC Download": "OK"}),
    ]
    assert [rto_first_incomplete_step(item) for item in values] == [1, 2, 3, 4, 5, 6, 7, 8]


def test_old_received_approval_pending_does_not_unlock_next_step():
    item = record(**{"Plate Received": "", "Customer Received": "Old Received Approval Pending", "Application Status": "Submitted", "RC Download": "Pending"})
    assert rto_first_incomplete_step(item) == 4
    assert rto_workflow_stage(item) == "Number Plate Received Pending"


def test_admin_approved_old_received_completes_plate_and_collection_stages():
    item = record(**{"Plate Received": "", "Customer Received": "Old Received", "Application Status": "Submitted", "RC Download": "Pending"})
    assert rto_first_incomplete_step(item) == 7
    assert rto_workflow_progress(item)[3]["completed"]
    assert rto_workflow_progress(item)[5]["completed"]


def test_no_vehicle_data_completes_step_five_and_opens_step_six_without_registration_value():
    item = record(**{
        "Application Status": "No Vehicle Data", "Registration Number": "",
        "Customer Received": "Pending", "RC Download": "Pending",
    })
    progress = rto_workflow_progress(item)
    assert progress[4]["completed"] is True
    assert progress[5]["completed"] is False
    assert progress[6]["completed"] is False
    assert rto_first_incomplete_step(item) == 6
    assert customer_collection_step_ready(item) is True
    assert rto_workflow_stage(item) == "Application Status Pending"

    after_handover = dict(item, **{"Customer Received": "Received"})
    after_progress = rto_workflow_progress(after_handover)
    assert after_progress[5]["completed"] is True
    assert after_progress[6]["completed"] is False
    assert rto_first_incomplete_step(after_handover) == 7


def test_step_six_readiness_still_requires_hsrp_and_a_saved_application_choice():
    no_vehicle = record(**{"Application Status": "No Vehicle Data"})
    assert customer_collection_step_ready(no_vehicle) is True
    no_hsrp = dict(no_vehicle, **{"HSRP Upload": "Pending"})
    assert customer_collection_step_ready(no_hsrp) is False
    no_status = dict(no_vehicle, **{"Application Status": ""})
    assert customer_collection_step_ready(no_status) is False
    unknown_status = dict(no_vehicle, **{"Application Status": "Unknown"})
    assert customer_collection_step_ready(unknown_status) is False


def test_fully_completed_record_has_all_seven_stages_complete():
    item = record(**{"Customer Received": "Received", "RC Download": "OK"})
    assert rto_first_incomplete_step(item) == 8
    assert all(row["completed"] for row in rto_workflow_progress(item))
    assert rto_workflow_stage(item) == "Fully Completed"


def test_smart_rto_exposes_all_eight_real_workflow_stages_and_actions():
    assert len(RTO_SMART_STAGES) == 8
    assert set(RTO_SMART_STAGES) == set(RTO_STAGE_ACTIONS)
    assert "RC Download" in RTO_STAGE_ACTIONS["RC Download Pending"]


def test_monthly_identity_separates_same_sales_serial_in_different_months():
    rows = [record(**{"RTO Entry Month": "2026-11", "_row_number": 2}), record(**{"RTO Entry Month": "2026-12", "_row_number": 3})]
    assert rto_module.record_identity(rows[0]) != rto_module.record_identity(rows[1])


def test_monthly_search_supports_partial_name_phone_and_chassis_only_within_month():
    row = record(**{"Customer Name": "Ravichandran R", "Phone Number": "+91 98765-43210", "Chassis Number": "MBLHAW478T6L06455"})
    assert len(_find_month_scoped_matches([row], "2026-12", "Customer Name", "Ravi")) == 1
    assert len(_find_month_scoped_matches([row], "2026-12", "Phone Number", "987654")) == 1
    assert len(_find_month_scoped_matches([row], "2026-12", "Chassis Number", "HAW478", allow_partial_chassis=True)) == 1
    assert _find_month_scoped_matches([row], "2026-11", "Customer Name", "Ravi") == []


def test_manual_component_submission_consumed_once_and_does_not_persist_plaintext(monkeypatch):
    state = {}
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    event = {"submitted": True, "submission_id": "event-123", "values": ["IA0049527293", "IA0049527293"]}
    result = _consume_manual_code_submission(event, "arrival", 2)
    assert result == ["IA0049527293", "IA0049527293"]
    assert _consume_manual_code_submission(event, "arrival", 2) is None
    assert "IA0049527293" not in str(state)


def test_manual_component_rejects_bad_payloads(monkeypatch):
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state={}))
    assert _consume_manual_code_submission({"submitted": True, "submission_id": "e1", "values": ["only-one"]}, "arrival", 2) is None
    assert _consume_manual_code_submission({"submitted": True, "submission_id": "", "values": ["IA0049527293"]}, "collect", 1) is None
    assert _consume_manual_code_submission({"submitted": False, "submission_id": "e2", "values": ["IA0049527293"]}, "collect", 1) is None


def test_rto_schema_remains_exactly_existing_thirteen_columns():
    assert len(RTO_COLUMNS) == 13
    assert RTO_COLUMNS == [
        "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number", "HSRP Upload",
        "Plate Received", "Application Status", "RC Download",
        "RTO Record Date", "RTO Entry Month", "Customer Received",
    ]


def test_desktop_navigation_is_horizontal_and_renders_only_active_section():
    source = (ROOT / "rto_module.py").read_text(encoding="utf-8")
    assert 'horizontal=True' in source
    assert 'key="_rto_main_navigation"' in source
    assert 'if section == "RTO Overview"' in source
    assert 'elif section == "RTO Workflow"' in source
    assert 'elif section == "Monthly Search"' in source
    assert 'elif section == "Smart RTO"' in source
    assert 'elif section == "RTO Reports"' in source


def test_verification_code_fields_use_custom_restricted_component_only():
    source = (ROOT / "rto_module.py").read_text(encoding="utf-8")
    component_source = (ROOT / "rto_code_input_component" / "index.html").read_text(encoding="utf-8")
    assert 'mode="double"' in source
    assert 'mode="single"' in source
    assert 'components.declare_component(' in source
    assert 'input.addEventListener(name, stopClipboard, true)' in component_source
    assert 'event.shiftKey && key === "insert"' in component_source
    assert 'event.ctrlKey || event.metaKey' in component_source
