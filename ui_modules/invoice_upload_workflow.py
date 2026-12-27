"""Session-state helpers for the Upload Invoice -> Save -> Generate workflow.

These helpers keep the original upload, successful save and generated PDF bound
by the full source-file digest and authenticated user without any Google Sheets
reads or writes of their own.
"""
from __future__ import annotations

from hashlib import sha256
from typing import Any, Mapping


_WORKFLOW_KEYS = (
    "_invoice_flow_file_key",
    "_invoice_original_bytes",
    "_invoice_original_filename",
    "_invoice_ocr_status",
    "_invoice_ocr_error",
    "_invoice_save_status",
    "_invoice_save_error",
    "_invoice_saved_entry_id",
    "_invoice_saved_file_key",
    "_invoice_saved_user_id",
    "_invoice_saved_technician",
    "_invoice_saved_service_type",
    "_invoice_generation_status",
    "_invoice_generation_error",
    "_invoice_generated_pdf",
    "_invoice_generated_filename",
    "_invoice_generated_file_key",
    "_invoice_generated_user_id",
    "_invoice_generated_technician",
    "_invoice_generated_entry_id",
    "_invoice_generated_source_sha256",
    "_invoice_generated_seal_sha256",
    "_invoice_generated_at",
    "_invoice_generated_page_count",
    "_invoice_generated_target_page",
    "_invoice_generated_selection_reason",
)

_LEGACY_VERIFIED_KEYS = (
    "_verified_bill_pdf",
    "_verified_bill_filename",
    "_verified_bill_error",
    "_verified_bill_file_key",
    "_verified_bill_user_id",
    "_verified_bill_technician",
    "_verified_bill_generated_at",
    "_verified_bill_source_sha256",
    "_verified_bill_seal_sha256",
    "_verified_bill_page_count",
    "_verified_bill_target_page",
    "_verified_bill_selection_reason",
)


def reset_invoice_upload_workflow(state: Any) -> None:
    """Remove all invoice-specific state, including outputs from older workflows."""
    for key in (*_WORKFLOW_KEYS, *_LEGACY_VERIFIED_KEYS, "ocr_preview", "ocr_preview_file_key"):
        state.pop(key, None)


def bind_uploaded_invoice(state: Any, file_key: str, original_bytes: bytes, filename: str) -> bool:
    """Bind a new upload to this session and invalidate every previous stage.

    Returns True only when the source upload changed and OCR must be run.
    """
    payload = bytes(original_bytes or b"")
    if not payload:
        raise ValueError("The uploaded invoice is empty.")
    normalized_key = str(file_key or "").strip().lower()
    actual_key = sha256(payload).hexdigest()
    if not normalized_key or normalized_key != actual_key:
        raise ValueError("The uploaded invoice fingerprint is invalid.")

    same_upload = (
        state.get("_invoice_flow_file_key") == normalized_key
        and state.get("_invoice_original_bytes") is not None
        and sha256(bytes(state.get("_invoice_original_bytes"))).hexdigest() == actual_key
    )
    if same_upload:
        return False

    reset_invoice_upload_workflow(state)
    state["_invoice_flow_file_key"] = normalized_key
    state["_invoice_original_bytes"] = payload
    state["_invoice_original_filename"] = str(filename or "invoice")
    state["_invoice_ocr_status"] = "pending"
    state["_invoice_save_status"] = "not_saved"
    state["_invoice_generation_status"] = "not_generated"
    return True


def append_result_status(result: Any) -> tuple[bool, str]:
    """Normalize the Google Sheets append response without tuple truthiness bugs."""
    if isinstance(result, tuple) and len(result) >= 2:
        return bool(result[0]), str(result[1] or "")
    return bool(result), ""


def can_generate_invoice(state: Mapping[str, Any], file_key: str, user_id: str, service_type: str) -> bool:
    """Generation is allowed only for this exact upload after its successful save."""
    return bool(
        state.get("_invoice_save_status") == "saved"
        and state.get("_invoice_flow_file_key") == file_key
        and state.get("_invoice_saved_file_key") == file_key
        and state.get("_invoice_saved_entry_id")
        and str(state.get("_invoice_saved_user_id", "")) == str(user_id or "")
        and str(state.get("_invoice_saved_service_type", "")) == str(service_type or "")
    )


def can_download_generated_invoice(state: Mapping[str, Any], file_key: str, user_id: str) -> bool:
    """Download is allowed only for a generated PDF bound to the saved source/user."""
    pdf_bytes = state.get("_invoice_generated_pdf")
    return bool(
        state.get("_invoice_generation_status") == "generated"
        and isinstance(pdf_bytes, (bytes, bytearray))
        and len(pdf_bytes) > 0
        and state.get("_invoice_generated_file_key") == file_key
        and state.get("_invoice_generated_user_id") == str(user_id or "")
        and state.get("_invoice_generated_entry_id") == state.get("_invoice_saved_entry_id")
        and state.get("_invoice_saved_file_key") == file_key
        and state.get("_invoice_saved_user_id") == str(user_id or "")
        and state.get("_invoice_save_status") == "saved"
    )


__all__ = [
    "append_result_status",
    "bind_uploaded_invoice",
    "can_generate_invoice",
    "can_download_generated_invoice",
    "reset_invoice_upload_workflow",
]
