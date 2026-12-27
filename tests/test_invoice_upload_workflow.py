from hashlib import sha256

from ui_modules.invoice_upload_workflow import (
    append_result_status,
    bind_uploaded_invoice,
    can_download_generated_invoice,
    can_generate_invoice,
    reset_invoice_upload_workflow,
)


def _saved_state():
    payload = b"original-invoice-bytes"
    file_key = sha256(payload).hexdigest()
    state = {}
    bind_uploaded_invoice(state, file_key, payload, "invoice.pdf")
    state["_invoice_save_status"] = "saved"
    state["_invoice_saved_entry_id"] = "E-12345678"
    state["_invoice_saved_file_key"] = file_key
    state["_invoice_saved_user_id"] = "TECH-01"
    state["_invoice_saved_technician"] = "Mohan"
    state["_invoice_saved_service_type"] = "Paid Service"
    return state, payload, file_key


def test_new_upload_resets_previous_save_and_generated_pdf_state():
    state, _, _ = _saved_state()
    state["_invoice_generated_pdf"] = b"%PDF-old"
    state["_invoice_generation_status"] = "generated"

    new_payload = b"different-invoice"
    new_key = sha256(new_payload).hexdigest()
    changed = bind_uploaded_invoice(state, new_key, new_payload, "new.pdf")

    assert changed is True
    assert state["_invoice_original_bytes"] == new_payload
    assert state["_invoice_original_filename"] == "new.pdf"
    assert state["_invoice_ocr_status"] == "pending"
    assert state["_invoice_save_status"] == "not_saved"
    assert state["_invoice_generation_status"] == "not_generated"
    assert "_invoice_saved_entry_id" not in state
    assert "_invoice_generated_pdf" not in state


def test_same_upload_rerun_does_not_reset_completed_workflow():
    state, payload, key = _saved_state()
    state["_invoice_generated_pdf"] = b"%PDF-generated"
    state["_invoice_generation_status"] = "generated"
    assert bind_uploaded_invoice(state, key, payload, "invoice.pdf") is False
    assert state["_invoice_saved_entry_id"] == "E-12345678"
    assert state["_invoice_generated_pdf"] == b"%PDF-generated"


def test_generate_is_blocked_until_successful_save_for_exact_file_user_and_service():
    state, payload, key = _saved_state()
    assert can_generate_invoice(state, key, "TECH-01", "Paid Service") is True
    assert can_generate_invoice(state, key, "TECH-02", "Paid Service") is False
    assert can_generate_invoice(state, "another-file", "TECH-01", "Paid Service") is False
    assert can_generate_invoice(state, key, "TECH-01", "FSC") is False

    state["_invoice_save_status"] = "failed"
    assert can_generate_invoice(state, key, "TECH-01", "Paid Service") is False


def test_download_is_blocked_until_generated_pdf_matches_saved_upload_and_user():
    state, _, key = _saved_state()
    assert can_download_generated_invoice(state, key, "TECH-01") is False

    state.update({
        "_invoice_generation_status": "generated",
        "_invoice_generated_pdf": b"%PDF-valid",
        "_invoice_generated_file_key": key,
        "_invoice_generated_user_id": "TECH-01",
        "_invoice_generated_entry_id": "E-12345678",
    })
    assert can_download_generated_invoice(state, key, "TECH-01") is True
    assert can_download_generated_invoice(state, key, "TECH-02") is False
    assert can_download_generated_invoice(state, "another-file", "TECH-01") is False

    state["_invoice_generated_pdf"] = b""
    assert can_download_generated_invoice(state, key, "TECH-01") is False


def test_reset_clears_ocr_save_and_generation_states_without_touching_other_session_data():
    state, _, _ = _saved_state()
    state["logged_in"] = True
    state["employee_name"] = "Mohan"
    state["_verified_bill_pdf"] = b"legacy"
    reset_invoice_upload_workflow(state)
    assert not any(key.startswith("_invoice_") or key in {"ocr_preview", "ocr_preview_file_key", "_verified_bill_pdf"} for key in state)
    assert state["logged_in"] is True
    assert state["employee_name"] == "Mohan"


def test_google_sheets_append_tuple_false_is_a_save_failure():
    assert append_result_status((False, "Google Sheets permission denied")) == (False, "Google Sheets permission denied")
    assert append_result_status((True, "invoices row appended")) == (True, "invoices row appended")
    assert append_result_status(False) == (False, "")
    assert append_result_status(True) == (True, "")
