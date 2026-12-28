from pathlib import Path
from datetime import datetime
from io import BytesIO
import re
import sys
from types import SimpleNamespace
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import rto_module
from rto_module import (
    _customer_acknowledgement_download_payload,
    record_identity,
    render_record_editor,
)
from rto_plate_code import calculate_code_hmac

TEST_HMAC = calculate_code_hmac(
    "IA0049527293", b"rto-ack-download-test-secret-at-least-32-bytes"
)
def received_record(**updates):
    record = {
        "Bike Sales Number": "1",
        "Customer Name": "Customer One",
        "Phone Number": "9876543210",
        "Chassis Number": "CHASSIS001",
        "VAHAN Application Number": "VAHAN-001",
        "Registration Number": "TN51AB0001",
        "HSRP Upload": "OK",
        "Plate Received": TEST_HMAC,
        "Application Status": "Submitted",
        "RC Download": "Pending",
        "RTO Record Date": "2026-12-01",
        "RTO Entry Month": "2026-12",
        "Customer Received": "Received",
        "_row_number": 2,
    }
    record.update(updates)
    return record


def test_acknowledgement_download_payload_is_bound_to_saved_selected_customer():
    from rto_handover import build_customer_acknowledgement_pdf

    record = received_record()
    pdf_bytes = build_customer_acknowledgement_pdf(
        record, datetime.fromisoformat("2026-12-28T10:00:00+05:30")
    )
    identity = record_identity(record)
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
    state = {f"_rto_handover_pdf_{token}": {"identity": identity, "pdf": pdf_bytes}}

    payload = _customer_acknowledgement_download_payload(state, record)

    assert payload == {
        "pdf": pdf_bytes,
        "file_name": "SELVA_MOTORS_Number_Plate_Receipt_1_2026-12.pdf",
        "key": f"rto_ack_pdf_download_{token}",
    }


def test_acknowledgement_download_rejects_another_customer_or_non_received_status():
    record = received_record()
    identity = record_identity(record)
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
    state = {f"_rto_handover_pdf_{token}": {"identity": identity, "pdf": b"%PDF-1.4\n%%EOF"}}

    other_customer = received_record(**{"Bike Sales Number": "2"})
    not_received = received_record(**{"Customer Received": "Pending"})

    assert _customer_acknowledgement_download_payload(state, other_customer) is None
    assert _customer_acknowledgement_download_payload(state, not_received) is None


def test_acknowledgement_download_rejects_empty_or_invalid_pdf_bytes():
    record = received_record()
    identity = record_identity(record)
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)

    for invalid in (b"", b"not a pdf", None, "pdf text"):
        state = {f"_rto_handover_pdf_{token}": {"identity": identity, "pdf": invalid}}
        assert _customer_acknowledgement_download_payload(state, record) is None


@pytest.mark.parametrize(
    ("selected_step", "rc_status"),
    [(6, "Pending"), (7, "OK")],
    ids=["reopen-completed-step-6", "post-handover-rerun-at-step-7"],
)
def test_download_button_remains_visible_after_success_rerun_and_completed_step_revisit(
    monkeypatch, selected_step, rc_status
):
    record = received_record(**{"RC Download": rc_status})
    identity = record_identity(record)
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
    from rto_handover import build_customer_acknowledgement_pdf

    pdf_bytes = build_customer_acknowledgement_pdf(
        record, datetime.fromisoformat("2026-12-28T10:00:00+05:30")
    )
    state = {
        f"_rto_workflow_view_step_{token}": selected_step,
        f"_rto_handover_pdf_{token}": {"identity": identity, "pdf": pdf_bytes},
    }

    class FakeColumn:
        def caption(self, *_args, **_kwargs):
            pass

        def write(self, *_args, **_kwargs):
            pass

        def button(self, *_args, **_kwargs):
            return False

    class FakeStreamlit:
        def __init__(self):
            self.session_state = state
            self.downloads = []

        def markdown(self, *_args, **_kwargs):
            pass

        def columns(self, count, **_kwargs):
            return [FakeColumn() for _ in range(count)]

        def info(self, *_args, **_kwargs):
            pass

        def success(self, *_args, **_kwargs):
            pass

        def write(self, *_args, **_kwargs):
            pass

        def button(self, *_args, **_kwargs):
            return False

        def download_button(self, *args, **kwargs):
            self.downloads.append((args, kwargs))
            return False

    fake_st = FakeStreamlit()
    monkeypatch.setattr(rto_module, "st", fake_st)
    monkeypatch.setattr(rto_module, "_render_rto_stepper", lambda *_args, **_kwargs: None)

    render_record_editor(
        record,
        update_record=lambda *_args, **_kwargs: (False, "unused"),
        key_prefix="test_rto",
    )

    assert len(fake_st.downloads) == 1
    args, kwargs = fake_st.downloads[0]
    assert args[0] == "DOWNLOAD CUSTOMER RECEIVED ACKNOWLEDGEMENT PDF"
    assert kwargs["data"] == pdf_bytes
    assert kwargs["data"].startswith(b"%PDF")
    assert kwargs["file_name"] == "SELVA_MOTORS_Number_Plate_Receipt_1_2026-12.pdf"
    assert kwargs["mime"] == "application/pdf"
    import pdfplumber
    with pdfplumber.open(BytesIO(kwargs["data"])) as pdf_reader:
        assert len(pdf_reader.pages) == 1
        pdf_text = pdf_reader.pages[0].extract_text() or ""
    assert "Customer One" in pdf_text
    assert "TN51AB0001" in pdf_text


def test_old_received_exception_never_exposes_normal_handover_acknowledgement():
    record = received_record(**{"Customer Received": "Old Received"})
    identity = record_identity(record)
    token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
    state = {f"_rto_handover_pdf_{token}": {"identity": identity, "pdf": b"%PDF-1.4\n%%EOF"}}

    assert _customer_acknowledgement_download_payload(state, record) is None
