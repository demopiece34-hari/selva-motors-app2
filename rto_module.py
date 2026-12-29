"""SELVA MOTORS Smart RTO management, session-snapshot reports and PDF output.

RTO customer data lives only in the dedicated Google Sheets worksheet. Derived
stages, pending tasks, ages, priorities and duplicate groups are calculated in
memory and never stored as extra sheet columns.
"""
from __future__ import annotations

from datetime import date, datetime
import calendar
from io import BytesIO
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo
import re
import uuid
import time
from pathlib import Path

import pandas as pd

try:
    import streamlit as st
except Exception:  # allow pure rule tests without Streamlit installed
    st = None

RTO_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number", "HSRP Upload",
    "Plate Received", "Application Status", "RC Download",
    "RTO Record Date", "RTO Entry Month", "Customer Received",
]
HSRP_OPTIONS = ["Pending", "OK"]
APPLICATION_OPTIONS = ["Submitted", "Data Already Submitted", "No Vehicle Data"]
CUSTOMER_RECEIVED_OPTIONS = ["Pending", "Received", "Old Received Approval Pending", "Old Received"]
RC_OPTIONS = ["Pending", "OK"]
SEARCH_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number",
]
DUPLICATE_COLUMNS = [
    "Bike Sales Number", "Chassis Number", "VAHAN Application Number", "Registration Number",
]
REPORT_CATEGORIES = [
    "All RTO Records", "All Pending Records", "Initial Details Pending",
    "VAHAN Application Number Pending", "Registration Number Pending",
    "HSRP Pending", "Plate Received Pending",
    "Application Status Pending", "No Vehicle Data", "Customer Received Pending",
    "RC Download Pending", "RTO Completed", "Follow-up Aging Report", "Duplicate Records", "Month-wise RTO Report",
]
AGING_GROUPS = ["0–3 Days", "4–7 Days", "8–14 Days", "15+ Days", "Date Unavailable"]
APP_TZ = ZoneInfo("Asia/Kolkata")
RTO_SNAPSHOT_SCOPE = "rto:A:M"
# A snapshot is reused for normal navigation and filtering, but is not trusted
# indefinitely. The first page visit after this TTL performs one fresh A:M read.
RTO_SNAPSHOT_TTL_SECONDS = 300


def _is_plate_hmac(value: Any) -> bool:
    from rto_plate_code import is_stored_code_hmac
    return is_stored_code_hmac(value)


def _clean(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    return str(value).strip()


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", _clean(value)).casefold()


def _is_customer_collection_pending(record: Mapping[str, Any]) -> bool:
    """One shared rule for the RTO pending stage and the customer call PDF.

    A plate is considered to have arrived only when the existing stored HMAC
    passes the application's format validator. Collection is pending only for
    the explicit Pending status; blank and unknown statuses are not promoted.
    """
    return (
        _is_plate_hmac(record.get("Plate Received"))
        and _norm(record.get("Customer Received")) == "pending"
    )


def ist_now() -> datetime:
    return datetime.now(APP_TZ)


def parse_record_date(value: Any) -> date | None:
    """Accept only a real ISO date from the RTO Record Date column."""
    raw = _clean(value)
    if not raw:
        return None
    try:
        parsed = date.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if parsed.isoformat() != raw or parsed > ist_now().date():
        return None
    return parsed


def record_age_days(record: Mapping[str, Any], today: date | None = None) -> int | None:
    created = parse_record_date(record.get("RTO Record Date"))
    if created is None:
        return None
    current = today or ist_now().date()
    age = (current - created).days
    return age if age >= 0 else None


def followup_priority(record: Mapping[str, Any], today: date | None = None) -> str:
    if is_completed(record):
        return "Completed"
    age = record_age_days(record, today=today)
    if age is None:
        return "Date Unavailable"
    if age <= 3:
        return "Normal"
    if age <= 7:
        return "Medium"
    if age <= 14:
        return "High"
    return "Critical"


def pending_fields(record: Mapping[str, Any]) -> list[str]:
    pending: list[str] = []
    for column in ("Customer Name", "Phone Number", "Chassis Number"):
        if not _clean(record.get(column)):
            pending.append(column)
    if not _clean(record.get("VAHAN Application Number")):
        pending.append("VAHAN Application Number")
    if not _clean(record.get("Registration Number")):
        pending.append("Registration Number")
    if _norm(record.get("HSRP Upload")) != "ok":
        pending.append("HSRP Upload")
    from rto_plate_code import is_stored_code_hmac
    plate_code_registered = is_stored_code_hmac(record.get("Plate Received"))
    customer_received = _norm(record.get("Customer Received"))
    old_receipt_exception = customer_received in {"old received approval pending", "old received"}
    if _norm(record.get("HSRP Upload")) == "ok" and not plate_code_registered and not old_receipt_exception:
        pending.append("Plate Received Pending")
    if customer_received == "old received approval pending":
        pending.append("Old Received Approval Pending")
    elif plate_code_registered and customer_received not in {"pending", "received", "old received"}:
        # Unknown/blank values must remain visible for correction, but must not
        # be silently treated as a customer-call Pending status.
        pending.append("Customer Received Status Review")
    application = _clean(record.get("Application Status"))
    if not application:
        pending.append("Application Status")
    elif application == "No Vehicle Data":
        pending.append("No Vehicle Data Follow-up")
    elif application not in {"Submitted", "Data Already Submitted"}:
        pending.append("Application Status")
    if _is_customer_collection_pending(record):
        pending.append("Customer Received Pending")
    if _norm(record.get("RC Download")) != "ok":
        pending.append("RC Download")
    return pending


def is_completed(record: Mapping[str, Any]) -> bool:
    return not pending_fields(record) and _clean(record.get("Application Status")) in {
        "Submitted", "Data Already Submitted"
    }


def next_pending_step(record: Mapping[str, Any]) -> str:
    for field in ("Customer Name", "Phone Number", "Chassis Number"):
        if not _clean(record.get(field)):
            return "Initial Details Pending"
    if not _clean(record.get("VAHAN Application Number")):
        return "VAHAN Application Number Pending"
    if not _clean(record.get("Registration Number")):
        return "Registration Number Pending"
    if _norm(record.get("HSRP Upload")) != "ok":
        return "HSRP Pending"
    from rto_plate_code import is_stored_code_hmac
    customer_received = _norm(record.get("Customer Received"))
    plate_code_registered = is_stored_code_hmac(record.get("Plate Received"))
    old_receipt_exception = customer_received in {"old received approval pending", "old received"}
    if _norm(record.get("HSRP Upload")) == "ok" and not plate_code_registered and not old_receipt_exception:
        return "Plate Received Pending"
    if customer_received == "old received approval pending":
        return "Old Received Approval Pending"
    application = _clean(record.get("Application Status"))
    if not application:
        return "Application Status Pending"
    if application == "No Vehicle Data":
        return "No Vehicle Data Follow-up"
    if application not in {"Submitted", "Data Already Submitted"}:
        return "Application Status Pending"
    if _is_customer_collection_pending(record):
        return "Customer Received Pending"
    if plate_code_registered and customer_received not in {"received", "old received"}:
        return "Customer Received Status Review"
    if _norm(record.get("RC Download")) != "ok":
        return "RC Download Pending"
    return "RTO Completed"

def current_stage(record: Mapping[str, Any]) -> str:
    next_step = next_pending_step(record)
    return "RTO Completed" if next_step == "RTO Completed" else next_step


def aging_group(record: Mapping[str, Any], today: date | None = None) -> str:
    age = record_age_days(record, today=today)
    if age is None:
        return "Date Unavailable"
    if age <= 3:
        return "0–3 Days"
    if age <= 7:
        return "4–7 Days"
    if age <= 14:
        return "8–14 Days"
    return "15+ Days"


def pending_counts(records: list[Mapping[str, Any]]) -> dict[str, int]:
    active = [row for row in records if not is_completed(row)]
    return {
        "Initial Details Pending": sum(any(not _clean(row.get(f)) for f in ("Customer Name", "Phone Number", "Chassis Number")) for row in active),
        "VAHAN Application Number Pending": sum(not _clean(row.get("VAHAN Application Number")) for row in active),
        "Registration Number Pending": sum(not _clean(row.get("Registration Number")) for row in active),
        "HSRP Pending": sum(_norm(row.get("HSRP Upload")) != "ok" for row in active),
        "Plate Received Pending": sum(_norm(row.get("HSRP Upload")) == "ok" and not _is_plate_hmac(row.get("Plate Received")) and _clean(row.get("Customer Received")) not in {"Old Received Approval Pending", "Old Received"} for row in active),
        "Application Status Pending": sum(not _clean(row.get("Application Status")) or _clean(row.get("Application Status")) not in {"Submitted", "Data Already Submitted", "No Vehicle Data"} for row in active),
        "No Vehicle Data Follow-up": sum(_clean(row.get("Application Status")) == "No Vehicle Data" for row in records),
        "Customer Received Pending": sum(_is_customer_collection_pending(row) for row in active),
        "Customer Received Status Review": sum(
            _is_plate_hmac(row.get("Plate Received"))
            and _norm(row.get("Customer Received")) not in {
                "pending", "received", "old received", "old received approval pending"
            }
            for row in active
        ),
        "RC Download Pending": sum(_norm(row.get("RC Download")) != "ok" for row in active),
    }


def _monthly_serial_identity(value: Any) -> str:
    """Normalize numeric monthly Bike Sales Numbers without mutating stored text."""
    raw = _clean(value)
    numeric_match = re.fullmatch(r"(\d+)(?:\.0+)?", raw)
    if numeric_match:
        try:
            return str(int(numeric_match.group(1)))
        except ValueError:
            return raw
    return _norm(raw)


def record_identity(record: Mapping[str, Any]) -> str:
    """Stable per-customer identity: month + existing Bike Sales Number + source row."""
    return "|".join((
        _clean(record.get("RTO Entry Month")),
        _clean(record.get("Bike Sales Number")).casefold(),
        str(record.get("_row_number") or ""),
    ))


def _customer_acknowledgement_download_payload(
    session_state: Mapping[str, Any], record: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Return a retained normal-handover PDF only for this saved customer.

    The acknowledgement is stored after the HMAC-gated handover write succeeds.
    It must be rendered outside the Step 6 form because that successful write
    advances the workflow to Step 7 and triggers an immediate Streamlit rerun.
    """
    if _norm(record.get("Customer Received")) != "received":
        return None
    record_id = _clean(record.get("Bike Sales Number"))
    entry_month = _clean(record.get("RTO Entry Month"))
    identity = record_identity(record)
    record_token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
    state = session_state.get(f"_rto_handover_pdf_{record_token}") or {}
    if not isinstance(state, Mapping) or state.get("identity") != identity:
        return None
    pdf_bytes = state.get("pdf")
    if not isinstance(pdf_bytes, (bytes, bytearray)) or not bytes(pdf_bytes).startswith(b"%PDF"):
        return None
    safe_record_id = re.sub(r"[^A-Za-z0-9_-]+", "_", record_id) or "RTO"
    safe_month = re.sub(r"[^A-Za-z0-9_-]+", "_", entry_month) or "month"
    return {
        "pdf": bytes(pdf_bytes),
        "file_name": f"SELVA_MOTORS_Number_Plate_Receipt_{safe_record_id}_{safe_month}.pdf",
        "key": f"rto_ack_pdf_download_{record_token}",
    }


def next_monthly_bike_sales_number(records: list[dict[str, Any]], year: int, month: int) -> int:
    """Return max numeric Bike Sales Number + 1 for exactly one RTO Entry Month."""
    selected = monthly_records(records, year, month)
    valid = []
    for record in selected:
        raw = _clean(record.get("Bike Sales Number"))
        numeric_match = re.fullmatch(r"(\d+)(?:\.0+)?", raw)
        if numeric_match:
            try:
                number = int(numeric_match.group(1))
            except ValueError:
                continue
            if number > 0:
                valid.append(number)
    return max(valid, default=0) + 1


def duplicate_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find month-scoped Bike Sales Number collisions and global other-ID collisions."""
    groups: list[dict[str, Any]] = []
    # Bike Sales Number is a monthly serial: only the same value in the same
    # RTO Entry Month is a duplicate. Reuse of 1 in another month is valid.
    indexed_monthly: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for record in records:
        value = _monthly_serial_identity(record.get("Bike Sales Number"))
        month = _clean(record.get("RTO Entry Month"))
        if value and month:
            indexed_monthly.setdefault((month, value), []).append(record)
    for (month, _normalized), matches in indexed_monthly.items():
        if len(matches) > 1:
            groups.append({
                "Field": "Bike Sales Number (within RTO Entry Month)",
                "Matched Value": _clean(matches[0].get("Bike Sales Number")),
                "Month": month,
                "Bike Sales Numbers": [_clean(x.get("Bike Sales Number")) for x in matches],
                "Records": matches,
            })

    # Chassis, VAHAN application and registration identifiers remain global.
    for field in ("Chassis Number", "VAHAN Application Number", "Registration Number"):
        indexed: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            value = _norm(record.get(field))
            if value:
                indexed.setdefault(value, []).append(record)
        for _normalized, matches in indexed.items():
            if len(matches) > 1:
                groups.append({
                    "Field": field,
                    "Matched Value": _clean(matches[0].get(field)),
                    "Month": "",
                    "Bike Sales Numbers": [_clean(x.get("Bike Sales Number")) for x in matches],
                    "Records": matches,
                })
    return groups


def records_with_duplicate_fields(records: list[dict[str, Any]]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for group in duplicate_records(records):
        for record in group["Records"]:
            key = record_identity(record)
            result.setdefault(key, []).append(group["Field"])
    return result

def pending_task_total(records: list[Mapping[str, Any]]) -> int:
    return sum(len(pending_fields(row)) for row in records if not is_completed(row))


def _records_from_frame(frame: pd.DataFrame) -> list[dict[str, Any]]:
    if frame is None or frame.empty:
        return []
    out: list[dict[str, Any]] = []
    row_mapping = frame.attrs.get("rto_row_number_by_index", {}) if hasattr(frame, "attrs") else {}
    row_start = frame.attrs.get("rto_row_start", 2) if hasattr(frame, "attrs") else 2
    for frame_position, (frame_index, row) in enumerate(frame.iterrows()):
        item = {column: _clean(row.get(column, "")) for column in RTO_COLUMNS}
        if item["Bike Sales Number"]:
            try:
                # Prefer the explicit source-row map. It survives sorting/filtering
                # because the original DataFrame index remains attached to rows.
                source_row = row_mapping.get(frame_index)
                item["_row_number"] = int(source_row) if source_row is not None else int(frame_index) + int(row_start)
            except Exception:
                item["_row_number"] = None
            out.append(item)
    return out


def _normalize_search_value(field: str, value: Any) -> str:
    """Normalize one identifier safely for comparison without changing stored data.

    Bike Sales Numbers retain leading zeroes. Legacy Google Sheets numeric cells
    such as 1.0 are normalized to the displayed integer string 1. Phone numbers
    ignore only common presentation separators; all digits and a leading + stay.
    Other identifiers keep meaningful punctuation and only normalize case and
    repeated whitespace.
    """
    raw = _clean(value)
    if not raw:
        return ""
    if field == "Bike Sales Number":
        match = re.fullmatch(r"(\d+)(?:\.0+)?", raw)
        return match.group(1) if match else raw.casefold()
    if field == "Phone Number":
        return re.sub(r"[\s().-]+", "", raw).casefold()
    return re.sub(r"\s+", " ", raw).strip().casefold()


def _find_month_scoped_matches(
    records: list[dict[str, Any]], entry_month: str, search_type: str, query: str,
    *, allow_partial_chassis: bool = False,
) -> list[dict[str, Any]]:
    """Search only inside the selected YYYY-MM period; exact matches rank first.

    Customer Name supports exact and partial matching. Chassis partial matching
    is opt-in. All other fields, including monthly Bike Sales Number, require an
    exact normalized match. Every returned item retains its original row ref.
    """
    selected = parse_entry_month(entry_month)
    if selected is None:
        return []
    if search_type not in SEARCH_COLUMNS:
        return []
    needle = _normalize_search_value(search_type, query)
    if not needle:
        return []
    period_records = monthly_records(records, selected[0], selected[1])
    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    partial_allowed = search_type in {"Customer Name", "Phone Number"} or (search_type == "Chassis Number" and allow_partial_chassis)
    for record in period_records:
        value = _normalize_search_value(search_type, record.get(search_type))
        if not value:
            continue
        if value == needle:
            exact.append(dict(record, _search_match_kind="Exact match"))
        elif partial_allowed and needle in value:
            partial.append(dict(record, _search_match_kind="Partial match"))
    return exact + partial


def _find_matches(records: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Backward-compatible broad matcher for report filtering only.

    Quick Search must call _find_month_scoped_matches and may never use this
    global helper as a fallback.
    """
    needle = _norm(query)
    if not needle:
        return []
    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for record in records:
        values = [_norm(record.get(column)) for column in SEARCH_COLUMNS]
        if any(value == needle for value in values if value):
            exact.append(record)
        elif any(needle in value for value in values if value):
            partial.append(record)
    return exact + partial


def _month_display_serial_map(records: list[dict[str, Any]], year: int, month: int) -> dict[str, int]:
    """Compute display indexes from full selected-month worksheet order."""
    ordered = monthly_records(records, year, month)
    return {record_identity(record): index for index, record in enumerate(ordered, start=1)}


def filter_records_by_matching_identity(
    candidate_records: list[dict[str, Any]], matching_records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Filter report candidates by composite month + serial + physical row identity."""
    match_keys = {record_identity(record) for record in matching_records}
    return [record for record in candidate_records if record_identity(record) in match_keys]


def enrich_record(record: Mapping[str, Any], today: date | None = None) -> dict[str, Any]:
    result = {column: _clean(record.get(column)) for column in RTO_COLUMNS}
    plate_code_registered = _is_plate_hmac(record.get("Plate Received"))
    if record.get("_row_number") is not None:
        result["_row_number"] = record.get("_row_number")
    if record.get("Display Serial No") is not None:
        result["Display Serial No"] = record.get("Display Serial No")
    pending = pending_fields(record)
    age = record_age_days(result, today=today)
    completed = []
    for field in ("Customer Name", "Phone Number", "Chassis Number", "VAHAN Application Number", "Registration Number",
                  "HSRP Upload", "Plate Received", "Application Status", "Customer Received", "RC Download"):
        value = _clean(record.get(field))
        ok = bool(value)
        if field == "HSRP Upload" or field == "RC Download":
            ok = _norm(value) == "ok"
        elif field == "Plate Received":
            ok = plate_code_registered or _norm(record.get("Customer Received")) == "old received"
        elif field == "Application Status":
            ok = value in {"Submitted", "Data Already Submitted"}
        elif field == "Customer Received":
            ok = _norm(value) in {"received", "old received"}
        if ok:
            completed.append(field)
    # Do not expose the HMAC digest in dashboards, tables, or reports.
    result["Plate Received"] = (
        "Code Registered" if plate_code_registered else
        ("Old Received Approved" if _norm(record.get("Customer Received")) == "old received" else "")
    )
    result.update({
        "Current RTO Stage": current_stage(record),
        "Next Pending Step": next_pending_step(record),
        "Pending Fields": ", ".join(pending) if pending else "—",
        "Completed Fields": ", ".join(completed) if completed else "—",
        "Record Age in Days": age if age is not None else "Date Unavailable",
        "Follow-up Priority": followup_priority(record, today=today),
        "Aging Group": aging_group(record, today=today),
        "RTO Entry Month Display": format_entry_month(result.get("RTO Entry Month")),
    })
    return result


def parse_entry_month(value: Any) -> tuple[int, int] | None:
    """Parse a stored RTO Entry Month in the canonical YYYY-MM format."""
    raw = _clean(value)
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", raw):
        return None
    return int(raw[:4]), int(raw[5:7])


def format_entry_month(value: Any) -> str:
    parsed = parse_entry_month(value)
    return f"{calendar.month_name[parsed[1]]} {parsed[0]}" if parsed else "Month Unavailable"


def parse_month_year(value: Any) -> tuple[int, int] | None:
    """Backward-compatible alias for RTO Entry Month parsing."""
    return parse_entry_month(value)


def monthly_records(records: list[dict[str, Any]], year: int, month: int) -> list[dict[str, Any]]:
    """Filter by selected RTO Entry Month, retaining original worksheet order."""
    key = f"{int(year):04d}-{int(month):02d}"
    selected = [record for record in records if _clean(record.get("RTO Entry Month")) == key]
    # Python's stable sort preserves input order; `_row_number` is authoritative
    # when records came from the Google Sheets snapshot.
    indexed = list(enumerate(selected))
    indexed.sort(key=lambda pair: (
        pair[1].get("_row_number") is None,
        pair[1].get("_row_number") if pair[1].get("_row_number") is not None else pair[0],
        pair[0],
    ))
    return [record for _, record in indexed]


def add_month_display_serials(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expose the stored month-scoped Bike Sales Number as display serial.

    No separate serial is calculated from a filtered DataFrame index; this
    preserves gaps when historical records were removed and matches the saved
    monthly serial allocated by the write gateway.
    """
    result: list[dict[str, Any]] = []
    for record in records:
        item = dict(record)
        stored_serial = _clean(record.get("Bike Sales Number"))
        integral_float = re.fullmatch(r"(\d+)\.0+", stored_serial)
        item["Display Serial No"] = integral_float.group(1) if integral_float else stored_serial
        result.append(item)
    return result


def monthly_summary(records: list[dict[str, Any]], year: int, month: int, today: date | None = None) -> dict[str, int]:
    selected = monthly_records(records, year, month)
    pending = [record for record in selected if not is_completed(record)]
    completed = [record for record in selected if is_completed(record)]
    priorities = [followup_priority(record, today=today) for record in pending]
    return {
        "Total Monthly Entries": len(selected),
        "Completed Customers": len(completed),
        "Pending Customers": len(pending),
        "Pending Tasks": pending_task_total(selected),
        "No Vehicle Data": sum(_clean(record.get("Application Status")) == "No Vehicle Data" for record in selected),
        "Normal Priority": priorities.count("Normal"),
        "Medium Priority": priorities.count("Medium"),
        "High Priority": priorities.count("High"),
        "Critical Priority": priorities.count("Critical"),
        "Date Unavailable Records": sum(parse_record_date(record.get("RTO Record Date")) is None for record in selected),
        "Next Display Serial No": next_monthly_bike_sales_number(records, year, month),
    }


def month_name(month: int) -> str:
    return calendar.month_name[int(month)]


def month_year_options(records: list[dict[str, Any]] | None = None) -> list[int]:
    current_year = ist_now().year
    years = set(range(1990, current_year + 2))
    for record in records or []:
        parsed = parse_entry_month(record.get("RTO Entry Month"))
        if parsed:
            years.add(parsed[0])
    return sorted(years, reverse=True)


def _record_label(record: Mapping[str, Any]) -> str:
    return " · ".join(part for part in [
        _clean(record.get("Bike Sales Number")), _clean(record.get("Customer Name")),
        _clean(record.get("Phone Number")), _clean(record.get("RTO Entry Month")),
        (f"row {record.get('_row_number')}" if record.get("_row_number") is not None else ""),
    ] if part)


def _can_correct_registration() -> bool:
    if st is None:
        return False
    role = str(st.session_state.get("role", ""))
    access = st.session_state.get("_employee_access", {}) or {}
    permissions = set(access.get("permissions", []))
    return role in {"Admin", "Manager", "Super Admin"} or "rto_registration_correction" in permissions


def _can_correct_date() -> bool:
    if st is None:
        return False
    role = str(st.session_state.get("role", ""))
    access = st.session_state.get("_employee_access", {}) or {}
    permissions = set(access.get("permissions", []))
    return role in {"Admin", "Manager", "Super Admin"} or "rto_record_date_correction" in permissions


def _snapshot_is_current(snapshot: Any, session_state: Mapping[str, Any]) -> bool:
    """Validate snapshot ownership, schema and frame/version binding."""
    if not isinstance(snapshot, Mapping) or snapshot.get("valid") is not True:
        return False
    if _norm(snapshot.get("status")) == "needs refresh":
        return False
    frame = snapshot.get("frame")
    if not isinstance(frame, pd.DataFrame) or list(frame.columns) != RTO_COLUMNS:
        return False
    expected_owner = _clean(session_state.get("user_id"))
    if not expected_owner or _clean(snapshot.get("owner_user_id")) != expected_owner:
        return False
    if _clean(snapshot.get("scope")) != RTO_SNAPSHOT_SCOPE:
        return False
    snapshot_id = _clean(snapshot.get("snapshot_id"))
    if not snapshot_id:
        return False
    try:
        fetched_at_epoch = float(snapshot.get("fetched_at_epoch"))
    except (TypeError, ValueError):
        return False
    snapshot_age = time.time() - fetched_at_epoch
    if snapshot_age < 0 or snapshot_age > RTO_SNAPSHOT_TTL_SECONDS:
        return False
    attrs = frame.attrs if hasattr(frame, "attrs") else {}
    if _clean(attrs.get("rto_snapshot_id")) != snapshot_id:
        return False
    if _clean(attrs.get("rto_snapshot_scope")) != RTO_SNAPSHOT_SCOPE:
        return False
    return True


def _clear_rto_snapshot_dependents(session_state: Any) -> None:
    """Remove derived UI state whenever the source snapshot is replaced/invalid."""
    for key in (
        "_rto_search_result_ids", "_rto_search_context", "_rto_search_match_types",
        "rto_quick_search_selected_id", "_rto_quick_search_open_id",
        "_rto_monthly_search_context", "_rto_monthly_search_result_ids",
        "_rto_generated_report", "_rto_pending_arrivals_excel", "_rto_pending_arrivals_excel_name",
        "_rto_pending_collection_pdf", "_rto_pending_collection_pdf_name",
        "_rto_pending_collection_pdf_snapshot_token",
    ):
        session_state.pop(key, None)


def _get_snapshot(read_records: Callable[..., pd.DataFrame], *, force: bool = False) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Return only a validated per-user A:M snapshot; refresh explicitly if needed.

    Invalid, mismatched, or forced snapshots are removed before the read. A failed
    refresh never falls back to the old frame or another user's session data.
    """
    session_state = st.session_state
    snapshot = session_state.get("_rto_snapshot")
    if not force and _snapshot_is_current(snapshot, session_state):
        return snapshot["frame"].copy(), dict(snapshot)

    session_state.pop("_rto_snapshot", None)
    _clear_rto_snapshot_dependents(session_state)
    try:
        frame = read_records(force_refresh=True)
    except Exception:
        session_state.pop("_rto_snapshot", None)
        raise
    if not isinstance(frame, pd.DataFrame) or list(frame.columns) != RTO_COLUMNS:
        session_state.pop("_rto_snapshot", None)
        raise RuntimeError(
            "RTO refresh did not return a valid A:M customer data snapshot. "
            "Check the Google Sheets connection and try again."
        )

    # The refreshed A:M frame is authoritative. Bind it to this session owner
    # and one immutable snapshot identifier before any report can consume it.
    frame = frame.copy()
    current_scope = _clean(frame.attrs.get("rto_snapshot_scope"))
    if current_scope and current_scope != RTO_SNAPSHOT_SCOPE:
        session_state.pop("_rto_snapshot", None)
        raise RuntimeError(
            "RTO refresh returned an unexpected worksheet scope. "
            "Please refresh Search Data again."
        )
    snapshot_id = _clean(frame.attrs.get("rto_snapshot_id")) or uuid.uuid4().hex
    frame.attrs["rto_snapshot_id"] = snapshot_id
    frame.attrs["rto_snapshot_scope"] = RTO_SNAPSHOT_SCOPE
    owner_user_id = _clean(session_state.get("user_id"))
    if not owner_user_id:
        session_state.pop("_rto_snapshot", None)
        raise RuntimeError("RTO snapshot owner could not be validated. Please sign in again and refresh Search Data.")

    refreshed = {
        "frame": frame.copy(),
        "snapshot_id": snapshot_id,
        "owner_user_id": owner_user_id,
        "scope": RTO_SNAPSHOT_SCOPE,
        "fetched_at": str(frame.attrs.get("sheets_fetched_at") or ist_now().strftime("%d-%m-%Y %I:%M:%S %p IST")),
        "fetched_at_epoch": time.time(),
        "status": "Fresh",
        "valid": True,
    }
    session_state["_rto_snapshot"] = refreshed
    return frame.copy(), refreshed


def _snapshot_caption(snapshot: Mapping[str, Any]) -> None:
    st.caption(
        f"Snapshot: {snapshot.get('status', 'Needs Refresh')}  ·  "
        f"Last refreshed: {snapshot.get('fetched_at', 'Not loaded')}"
    )


def _is_rto_admin() -> bool:
    """Only Admin/Super Admin may force a shared operational-data refresh."""
    if st is None:
        return False
    role = _norm(st.session_state.get("role", ""))
    access = st.session_state.get("_employee_access", {}) or {}
    permissions = set(access.get("permissions", []) or [])
    return role in {"admin", "super admin"} or bool(access.get("is_admin")) or "rto_data_refresh" in permissions


def _select_report_records(records: list[dict[str, Any]], category: str, today: date | None = None) -> list[dict[str, Any]]:
    pending = [row for row in records if not is_completed(row)]
    if category == "All RTO Records":
        selected = records
    elif category in {"All Pending Records", "Follow-up Aging Report"}:
        selected = pending
    elif category == "Initial Details Pending":
        selected = [r for r in pending if any(not _clean(r.get(f)) for f in ("Customer Name", "Phone Number", "Chassis Number"))]
    elif category == "VAHAN Application Number Pending":
        selected = [r for r in pending if not _clean(r.get("VAHAN Application Number"))]
    elif category == "Registration Number Pending":
        selected = [r for r in pending if not _clean(r.get("Registration Number"))]
    elif category == "HSRP Pending":
        selected = [r for r in pending if _norm(r.get("HSRP Upload")) != "ok"]
    elif category == "Plate Received Pending":
        selected = [r for r in pending if _norm(r.get("HSRP Upload")) == "ok" and not _is_plate_hmac(r.get("Plate Received"))]
    elif category == "Application Status Pending":
        selected = [r for r in pending if not _clean(r.get("Application Status")) or _clean(r.get("Application Status")) not in {"Submitted", "Data Already Submitted", "No Vehicle Data"}]
    elif category == "No Vehicle Data":
        selected = [r for r in pending if _clean(r.get("Application Status")) == "No Vehicle Data"]
    elif category == "Customer Received Pending":
        selected = [r for r in pending if _is_customer_collection_pending(r)]
    elif category == "RC Download Pending":
        selected = [r for r in pending if _norm(r.get("RC Download")) != "ok"]
    elif category == "RTO Completed":
        selected = [r for r in records if is_completed(r)]
    elif category == "Duplicate Records":
        keys = {record_identity(record) for group in duplicate_records(records) for record in group["Records"]}
        selected = [r for r in records if record_identity(r) in keys]
    else:
        selected = records
    return [enrich_record(row, today=today) for row in selected]


def _summary_metrics(records: list[dict[str, Any]], today: date | None = None) -> dict[str, int]:
    pending = [r for r in records if not is_completed(r)]
    completed = [r for r in records if is_completed(r)]
    counts = pending_counts(records)
    priorities = [followup_priority(r, today=today) for r in pending]
    aging = [aging_group(r, today=today) for r in pending]
    return {
        "Total RTO Records": len(records),
        "Completed RTO Records": len(completed),
        "Total Pending Customers": len(pending),
        "Total Pending Tasks": pending_task_total(records),
        **counts,
        "Normal Priority Customers": priorities.count("Normal"),
        "Medium Priority Customers": priorities.count("Medium"),
        "High Priority Customers": priorities.count("High"),
        "Critical Priority Customers": priorities.count("Critical"),
        "Date Unavailable Records": sum(aging_group(r, today=today) == "Date Unavailable" for r in records),
        **{f"Aging {group}": aging.count(group) for group in AGING_GROUPS},
    }


def build_rto_pdf(records: list[dict[str, Any]], category: str, all_records: list[dict[str, Any]], *, generated_at: datetime | None = None) -> bytes:
    """Build a multi-page landscape PDF from a caller-supplied session snapshot."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, LongTable, KeepTogether

    generated_at = generated_at or ist_now()
    today = generated_at.date()
    buffer = BytesIO()
    page_size = landscape(A4)
    doc = SimpleDocTemplate(buffer, pagesize=page_size, rightMargin=8*mm, leftMargin=8*mm, topMargin=23*mm, bottomMargin=16*mm, title=f"SELVA MOTORS RTO - {category}", author="SELVA MOTORS")
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="RtoCell", parent=styles["BodyText"], fontName="Helvetica", fontSize=5.4, leading=6.2, spaceAfter=0, spaceBefore=0, wordWrap="CJK"))
    styles.add(ParagraphStyle(name="RtoHeader", parent=styles["BodyText"], fontName="Helvetica-Bold", fontSize=5.5, leading=6, textColor=colors.white, alignment=TA_CENTER))
    styles.add(ParagraphStyle(name="RtoSmall", parent=styles["BodyText"], fontSize=7.5, leading=9))
    story = [Paragraph("<b>SELVA MOTORS</b>", styles["Title"]),
             Paragraph(f"RTO Report · {category}", styles["Heading2"]),
             Paragraph(f"Report Generated: {generated_at.strftime('%d-%m-%Y %I:%M:%S %p')} IST", styles["RtoSmall"]),
             Spacer(1, 5)]
    metrics = _summary_metrics(all_records, today=today)
    summary_items = [
        ("Total RTO Records", "Total RTO Records"), ("Completed Customers", "Completed RTO Records"),
        ("Pending Customers", "Total Pending Customers"), ("Pending Tasks", "Total Pending Tasks"),
        ("Normal", "Normal Priority Customers"), ("Medium", "Medium Priority Customers"),
        ("High", "High Priority Customers"), ("Critical", "Critical Priority Customers"),
        ("Date Unavailable", "Date Unavailable Records"),
        ("No Vehicle Data Follow-up", "No Vehicle Data Follow-up"),
    ]
    summary_rows = [[Paragraph(f"<b>{label}</b>", styles["RtoSmall"]), Paragraph(str(metrics[key]), styles["RtoSmall"])] for label, key in summary_items]
    aging_text = " · ".join(f"{group}: {metrics['Aging ' + group]}" for group in AGING_GROUPS)
    summary_rows.append([Paragraph("<b>Aging Summary</b>", styles["RtoSmall"]), Paragraph(aging_text, styles["RtoSmall"])])
    summary_table = Table(summary_rows, colWidths=[45*mm, 195*mm])
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (0,-1), colors.HexColor("#f2f3f5")),
        ("GRID", (0,0), (-1,-1), 0.35, colors.HexColor("#c8cbd0")),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 4), ("RIGHTPADDING", (0,0), (-1,-1), 4),
        ("TOPPADDING", (0,0), (-1,-1), 3), ("BOTTOMPADDING", (0,0), (-1,-1), 3),
    ]))
    story += [summary_table, Spacer(1, 8)]

    columns = [
        "Display Serial No", "RTO Entry Month", "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number", "HSRP Upload",
        "Plate Received", "Application Status", "Customer Received", "RC Download", "RTO Record Date", "Record Age in Days",
        "Pending Fields", "Next Pending Step", "Follow-up Priority",
    ]
    widths = [42, 42, 40, 48, 40, 48, 55, 50, 30, 55, 30, 48, 30, 90, 72, 45]
    header = [Paragraph(col, styles["RtoHeader"]) for col in columns]

    def make_report_table(rows_for_table: list[dict[str, Any]]) -> LongTable:
        data = [header]
        for record in rows_for_table:
            enriched = record if "Next Pending Step" in record else enrich_record(record, today=today)
            values = [
                enriched.get("Display Serial No", "—"),
                enriched.get("RTO Entry Month", "") or "Month Unavailable",
                enriched.get("Bike Sales Number", ""), enriched.get("Customer Name", ""),
                enriched.get("Phone Number", ""), enriched.get("Chassis Number", ""),
                enriched.get("VAHAN Application Number", ""), enriched.get("Registration Number", ""),
                enriched.get("HSRP Upload", ""), enriched.get("Plate Received", "Pending"),
                enriched.get("Application Status", ""), enriched.get("Customer Received", "Pending"),
                enriched.get("RC Download", ""), enriched.get("RTO Record Date", "") or "Date Unavailable",
                enriched.get("Record Age in Days", "Date Unavailable"), enriched.get("Pending Fields", "—"),
                enriched.get("Next Pending Step", ""), enriched.get("Follow-up Priority", ""),
            ]
            data.append([Paragraph(_clean(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"), styles["RtoCell"]) for value in values])
        if len(data) == 1:
            data.append([Paragraph("No matching RTO records", styles["RtoCell"])] + [Paragraph("", styles["RtoCell"]) for _ in range(len(columns)-1)])
        result = LongTable(data, colWidths=widths, repeatRows=1, splitByRow=1, hAlign="LEFT")
        result.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#22252b")),
            ("TEXTCOLOR", (0,0), (-1,0), colors.white),
            ("GRID", (0,0), (-1,-1), 0.25, colors.HexColor("#c8cbd0")),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#f7f7f8")]),
            ("VALIGN", (0,0), (-1,-1), "TOP"),
            ("LEFTPADDING", (0,0), (-1,-1), 2), ("RIGHTPADDING", (0,0), (-1,-1), 2),
            ("TOPPADDING", (0,0), (-1,-1), 3), ("BOTTOMPADDING", (0,0), (-1,-1), 3),
        ]))
        return result

    if category == "Follow-up Aging Report":
        enriched_records = [r if "Aging Group" in r else enrich_record(r, today=today) for r in records]
        for group in AGING_GROUPS:
            group_rows = [r for r in enriched_records if r.get("Aging Group") == group]
            group_heading = Paragraph(f"<b>{group} · {len(group_rows)} customers</b>", styles["Heading3"])
            story.append(KeepTogether([group_heading, make_report_table(group_rows), Spacer(1, 5)]))
    else:
        story.append(make_report_table(records))

    if category == "Duplicate Records":
        duplicate_groups = duplicate_records(all_records)
        story.append(Spacer(1, 8))
        story.append(Paragraph("<b>Duplicate Identifier Groups</b>", styles["Heading3"]))
        duplicate_data = [[Paragraph(x, styles["RtoHeader"]) for x in ("Duplicate Field", "RTO Entry Month", "Matched Value", "Matching Bike Sales Numbers")]]
        for group in duplicate_groups:
            duplicate_data.append([
                Paragraph(_clean(group["Field"]), styles["RtoCell"]),
                Paragraph(_clean(group.get("Month", "") or "All months"), styles["RtoCell"]),
                Paragraph(_clean(group["Matched Value"]), styles["RtoCell"]),
                Paragraph(", ".join(group["Bike Sales Numbers"]), styles["RtoCell"]),
            ])
        if len(duplicate_data) == 1:
            duplicate_data.append([Paragraph("No duplicate identifiers", styles["RtoCell"]), Paragraph("", styles["RtoCell"]), Paragraph("", styles["RtoCell"])])
        duplicate_table = LongTable(duplicate_data, colWidths=[48*mm, 42*mm, 55*mm, 100*mm], repeatRows=1)
        duplicate_table.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#22252b")),
            ("GRID", (0,0), (-1,-1), 0.25, colors.HexColor("#c8cbd0")),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#f7f7f8")]),
            ("VALIGN", (0,0), (-1,-1), "TOP"),
        ]))
        story.append(duplicate_table)

    def draw_page(canvas, doc_obj):
        canvas.saveState()
        width, height = page_size
        canvas.setFillColor(colors.HexColor("#e31837"))
        canvas.rect(0, height-5*mm, width, 5*mm, fill=1, stroke=0)
        canvas.setFont("Helvetica-Bold", 8)
        canvas.setFillColor(colors.HexColor("#22252b"))
        canvas.drawString(8*mm, height-13*mm, "SELVA MOTORS · RTO FOLLOW-UP")
        canvas.setFont("Helvetica", 7)
        canvas.drawRightString(width-8*mm, 8*mm, f"Page {doc_obj.page}")
        canvas.restoreState()
    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    return buffer.getvalue()


def _render_customer_history(record: Mapping[str, Any]) -> None:
    enriched = enrich_record(record)
    st.markdown(f"### Customer RTO History · {_record_label(record)}")
    c1, c2, c3 = st.columns(3)
    c1.metric("Current RTO Stage", enriched["Current RTO Stage"])
    c2.metric("Record Age", enriched["Record Age in Days"] if enriched["Record Age in Days"] == "Date Unavailable" else f"{enriched['Record Age in Days']} days")
    c3.metric("Follow-up Priority", enriched["Follow-up Priority"])
    left, right = st.columns(2)
    left.write(f"**RTO Entry Month:** {enriched['RTO Entry Month'] or 'Month Unavailable'}")
    left.write(f"**Display Serial Number:** {enriched.get('Display Serial No', '—')}")
    for column in ("Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number", "VAHAN Application Number"):
        left.write(f"**{column}:** {enriched[column] or 'Pending'}")
    for column in ("Registration Number", "HSRP Upload", "Plate Received", "Application Status", "Customer Received", "RC Download", "RTO Record Date", "RTO Entry Month"):
        right.write(f"**{column}:** {enriched[column] or ('Month Unavailable' if column == 'RTO Entry Month' else 'Pending')}")
    st.write(f"**Next Pending Step:** {enriched['Next Pending Step']}")
    st.write(f"**Completed Fields:** {enriched['Completed Fields']}")
    st.write(f"**Pending Fields:** {enriched['Pending Fields']}")
    stages = [
        ("Initial Customer Details", all(_clean(record.get(f)) for f in ("Customer Name", "Phone Number", "Chassis Number"))),
        ("VAHAN Application Number", bool(_clean(record.get("VAHAN Application Number")))),
        ("Registration Number", bool(_clean(record.get("Registration Number")))),
        ("HSRP Upload", _norm(record.get("HSRP Upload")) == "ok"),
        ("Plate Arrival / Old Receipt Approval", _is_plate_hmac(record.get("Plate Received")) or _clean(record.get("Customer Received")) == "Old Received"),
        ("Application Status", _clean(record.get("Application Status")) in {"Submitted", "Data Already Submitted"}),
        ("Customer Physical Handover", _clean(record.get("Customer Received")) in {"Received", "Old Received"}),
        ("RC Download", _norm(record.get("RC Download")) == "ok"),
    ]
    st.markdown("**RTO Workflow Timeline**")
    st.write(" → ".join(("✅ " if done else "⏳ ") + label for label, done in stages))


# The seven workflow stages are derived from the existing A:M RTO record.
RTO_WORKFLOW_STEPS = (
    "RTO Customer Entry",
    "VAHAN Application",
    "HSRP Upload",
    "Number Plate Received at SELVA MOTORS",
    "Application Status",
    "Customer Received Number Plate",
    "RC Download",
)

RTO_MAIN_SECTIONS = (
    "RTO Overview",
    "RTO Workflow",
    "Monthly Search",
    "Smart RTO",
    "RTO Reports",
)

RTO_SMART_STAGES = (
    "RTO Entry Pending",
    "VAHAN Application Pending",
    "HSRP Upload Pending",
    "Number Plate Received Pending",
    "Application Status Pending",
    "Customer Received Pending",
    "RC Download Pending",
    "Fully Completed",
)

RTO_STAGE_ACTIONS = {
    "RTO Entry Pending": "Complete customer name, phone number and chassis number.",
    "VAHAN Application Pending": "Enter the VAHAN Application Number and Registration Number.",
    "HSRP Upload Pending": "Complete HSRP upload and confirm its status as OK.",
    "Number Plate Received Pending": "Complete number-plate arrival verification or the existing Old Received Admin approval.",
    "Application Status Pending": "Update the application status or follow up on No Vehicle Data.",
    "Customer Received Pending": "Verify the customer's code and confirm physical handover.",
    "RC Download Pending": "Complete the RC Download status after existing eligibility checks.",
    "Fully Completed": "No further RTO follow-up action is required.",
}


def rto_workflow_progress(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return server-data-derived, strictly sequential completion state."""
    from rto_handover import can_unlock_rc
    app_status = _clean(record.get("Application Status"))
    customer_status = _norm(record.get("Customer Received"))
    raw = [
        all(_clean(record.get(field)) for field in ("Customer Name", "Phone Number", "Chassis Number")),
        bool(_clean(record.get("VAHAN Application Number"))),
        _norm(record.get("HSRP Upload")) == "ok",
        _is_plate_hmac(record.get("Plate Received")) or customer_status == "old received",
        app_status in APPLICATION_OPTIONS,
        customer_status in {"received", "old received"},
        _norm(record.get("RC Download")) == "ok" and can_unlock_rc(record),
    ]
    progress: list[dict[str, Any]] = []
    previous_complete = True
    for index, (label, stored_complete) in enumerate(zip(RTO_WORKFLOW_STEPS, raw), start=1):
        complete = bool(stored_complete and previous_complete)
        progress.append({
            "step": index,
            "label": label,
            "completed": complete,
            "needs_review": bool(stored_complete and not previous_complete),
            "stored_complete": bool(stored_complete),
        })
        previous_complete = complete
    return progress


def rto_first_incomplete_step(record: Mapping[str, Any]) -> int:
    """Return 1-7 for the first unmet sequential stage, or 8 when completed."""
    for item in rto_workflow_progress(record):
        if not item["completed"]:
            return int(item["step"])
    return 8


def customer_collection_step_ready(record: Mapping[str, Any]) -> bool:
    """Step 6 requires HSRP and a valid saved Application Status choice.

    No Vehicle Data is a valid Step 5 outcome and must not itself block
    customer collection; the secure HMAC and physical handover checks remain
    enforced separately in the Step 6 UI and server-side write gateway.
    """
    application_status = _clean(record.get("Application Status"))
    if _norm(record.get("HSRP Upload")) != "ok" or application_status not in APPLICATION_OPTIONS:
        return False
    if application_status == "No Vehicle Data":
        return True
    return bool(_clean(record.get("Registration Number")))


def rto_workflow_stage(record: Mapping[str, Any]) -> str:
    """Resolve the first follow-up stage using actual saved data and dependencies."""
    progress = rto_workflow_progress(record)
    if not progress[0]["completed"]:
        return "RTO Entry Pending"
    if not progress[1]["completed"]:
        return "VAHAN Application Pending"
    if not progress[2]["completed"]:
        return "HSRP Upload Pending"
    if not progress[3]["completed"]:
        return "Number Plate Received Pending"
    # No Vehicle Data is a saved choice, but it remains an active application
    # follow-up stage and must not be represented as a fully completed RTO case.
    if not progress[4]["completed"] or _clean(record.get("Application Status")) == "No Vehicle Data":
        return "Application Status Pending"
    if not progress[5]["completed"]:
        return "Customer Received Pending"
    if not progress[6]["completed"]:
        return "RC Download Pending"
    return "Fully Completed"


def _get_code_input_component():
    """Lazily load the narrowly scoped manual-typing-only verification component."""
    global _RTO_CODE_INPUT_COMPONENT
    if _RTO_CODE_INPUT_COMPONENT is not None:
        return _RTO_CODE_INPUT_COMPONENT
    if st is None:
        return None
    try:
        import streamlit.components.v1 as components
        component_path = Path(__file__).resolve().parent / "rto_code_input_component"
        _RTO_CODE_INPUT_COMPONENT = components.declare_component(
            "selva_rto_manual_verification_code", path=str(component_path)
        )
    except Exception:
        return None
    return _RTO_CODE_INPUT_COMPONENT


_RTO_CODE_INPUT_COMPONENT = None


def _consume_manual_code_submission(event: Any, namespace: str, expected_values: int) -> list[str] | None:
    """Consume a component submission once; session state stores only its event ID."""
    if st is None or not isinstance(event, Mapping) or event.get("submitted") is not True:
        return None
    submission_id = _clean(event.get("submission_id"))
    values = event.get("values")
    if (not submission_id or len(submission_id) > 128 or not isinstance(values, list)
            or len(values) != int(expected_values)
            or not all(isinstance(value, str) and 0 < len(value) <= 12 for value in values)):
        return None
    consumed = st.session_state.get("_rto_consumed_manual_code_events", {})
    if not isinstance(consumed, dict):
        consumed = {}
    if consumed.get(str(namespace)) == submission_id:
        return None
    consumed = dict(consumed)
    consumed[str(namespace)] = submission_id
    st.session_state["_rto_consumed_manual_code_events"] = consumed
    # Do not copy code values into session state. They are returned to the
    # immediate server-side verifier and then discarded by the caller.
    return list(values)


def _manual_code_entry(*, mode: str, labels: list[str], key: str, submit_label: str) -> list[str] | None:
    component = _get_code_input_component()
    if component is None:
        st.error("The secure manual verification-code component is unavailable. Contact Admin.")
        return None
    payload = component(
        mode=mode,
        labels=labels,
        submit_label=submit_label,
        reset_token=key,
        key=f"_rto_manual_component_{key}",
        default=None,
    )
    expected = 2 if mode == "double" else 1
    values = _consume_manual_code_submission(payload, key, expected)
    return values


def _rto_completed_step_fields(record: Mapping[str, Any], step: int) -> list[tuple[str, str]]:
    fields_by_step = {
        1: ("Customer Name", "Phone Number", "Chassis Number"),
        2: ("VAHAN Application Number", "Registration Number"),
        3: ("HSRP Upload",),
        4: ("Plate Received", "Customer Received"),
        5: ("Application Status",),
        6: ("Customer Received",),
        7: ("RC Download",),
    }
    result: list[tuple[str, str]] = []
    for field in fields_by_step.get(step, ()):
        value = _clean(record.get(field))
        if field == "Plate Received":
            value = "Verified HMAC stored" if _is_plate_hmac(value) else ("Old Received – Admin Approved" if _norm(record.get("Customer Received")) == "old received" else "Not registered")
        result.append((field, value or "—"))
    return result


def _can_edit_completed_rto_step() -> bool:
    """Preserve the existing logged-in staff edit rights for ordinary fields.

    Sensitive Plate Received / Customer Received writes remain outside this
    editor and continue through their HMAC/Admin-gated callbacks. Registration
    Number and record-date corrections retain their existing permission gates.
    """
    if st is None:
        return False
    return bool(st.session_state.get("logged_in") and st.session_state.get("user_id"))


def _render_rto_stepper(progress: list[dict[str, Any]], current_step: int, selected_step: int, state_key: str) -> None:
    """Desktop-first seven-column stepper; locked buttons are disabled server-side."""
    st.markdown(
        "<style>"
        ".rto-step-caption{font-size:11px;color:#5b606b;line-height:1.2;margin-top:3px;}"
        "div[data-testid='stHorizontalBlock'] button[kind='secondary']{border:1px solid #d8dbe2;}"
        "div[data-testid='stHorizontalBlock'] button[kind='primary']{border:1px solid #e31837;background:#e31837;color:white;}"
        ".rto-section-title{font-weight:800;letter-spacing:.02em;color:#17191f;}"
        "</style>", unsafe_allow_html=True,
    )
    columns = st.columns(7, gap="small")
    for column, item in zip(columns, progress):
        step = int(item["step"])
        completed = bool(item["completed"])
        locked = step > current_step
        if completed:
            mark = "✓"
        elif item.get("needs_review"):
            mark = "!"
        elif locked:
            mark = "🔒"
        else:
            mark = "●"
        short_labels = ("RTO Entry", "VAHAN", "HSRP", "Plate Received", "Application", "Customer Received", "RC Download")
        label = f"{mark} {step}. {short_labels[step - 1]}"
        if column.button(
            label,
            key=f"rto_step_nav_{re.sub(r'[^A-Za-z0-9_-]+', '_', state_key)}_{step}",
            type="primary" if step == selected_step and not completed else "secondary",
            disabled=locked,
            use_container_width=True,
        ):
            st.session_state[state_key] = step
        column.caption("Completed" if completed else ("Needs review" if item.get("needs_review") else ("Locked" if locked else "Current step")))


def render_record_editor(
    record: Mapping[str, Any], *,
    update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]],
    key_prefix: str,
    register_plate_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None,
    verify_collection_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None,
    complete_handover: Callable[[str, str, int, str, bool], tuple[bool, str]] | None = None,
    request_old_received: Callable[[str, str, int], tuple[bool, str]] | None = None,
) -> None:
    """Render one active stage only; progress comes exclusively from saved A:M data."""
    from rto_handover import build_customer_acknowledgement_pdf, can_unlock_rc
    from rto_plate_code import (
        FORMAT_EXAMPLE, RTOHMACConfigurationError, calculate_code_hmac,
        is_valid_verification_code, is_stored_code_hmac, load_hmac_secret,
        normalize_verification_code,
    )

    record_id = _clean(record.get("Bike Sales Number"))
    entry_month = _clean(record.get("RTO Entry Month"))
    row_number = record.get("_row_number")
    if not record_id or not parse_entry_month(entry_month) or row_number is None:
        st.error("RTO customer identity is incomplete (month / Bike Sales Number / worksheet row). Search the customer again; no update is allowed.")
        return

    identity = record_identity(record)
    record_token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
    view_key = f"_rto_workflow_view_step_{record_token}"
    progress = rto_workflow_progress(record)
    current_step = rto_first_incomplete_step(record)
    if st.session_state.pop("_rto_workflow_open_pending", None) == identity:
        st.session_state[view_key] = current_step if current_step <= 7 else 7
    selected_step = st.session_state.get(view_key, current_step if current_step <= 7 else 7)
    try:
        selected_step = int(selected_step)
    except Exception:
        selected_step = current_step if current_step <= 7 else 7
    if current_step <= 7 and selected_step > current_step:
        selected_step = current_step
    selected_step = min(7, max(1, selected_step))
    st.session_state[view_key] = selected_step

    st.markdown(f"### RTO Workflow · {_record_label(record)}")
    identity_cols = st.columns(5)
    for col, label, value in zip(
        identity_cols,
        ("RTO Entry Month", "Bike Sales Number", "Customer Name", "Phone Number", "Registration Number"),
        (entry_month, record_id, _clean(record.get("Customer Name")), _clean(record.get("Phone Number")), _clean(record.get("Registration Number"))),
    ):
        col.caption(label)
        col.write(value or "—")

    if current_step == 8:
        st.success("RTO PROCESS COMPLETED · All seven workflow steps are confirmed in saved customer data.")
    else:
        st.info(f"Current pending step: **{current_step}. {RTO_WORKFLOW_STEPS[current_step - 1]}**")
    _render_rto_stepper(progress, current_step, selected_step, view_key)

    # Keep the acknowledgement download visible after the successful handover
    # rerun advances the customer from Step 6 to Step 7. Rendering it here also
    # makes it available when staff revisit completed Step 6 in read-only mode.
    ack_download = _customer_acknowledgement_download_payload(st.session_state, record)
    if ack_download:
        st.download_button(
            "DOWNLOAD CUSTOMER RECEIVED ACKNOWLEDGEMENT PDF",
            data=ack_download["pdf"],
            file_name=ack_download["file_name"],
            mime="application/pdf",
            key=ack_download["key"],
        )

    # A completed stage opens read-only by default. Authorized users may edit
    # ordinary customer/status fields; secure HMAC/handover stages stay gated.
    is_completed_step = bool(progress[selected_step - 1]["completed"])
    editable_completed = False
    editable_step_allowed = selected_step in {1, 2, 3, 5, 7} and _can_edit_completed_rto_step()
    if is_completed_step:
        st.markdown(f"#### Step {selected_step} – Saved Details")
        for label, value in _rto_completed_step_fields(record, selected_step):
            st.write(f"**{label}:** {value}")
        if editable_step_allowed:
            editable_completed = st.checkbox("Edit this completed step (authorized user)", key=f"rto_edit_completed_{record_token}_{selected_step}")
        if not editable_completed:
            if current_step <= 7:
                if st.button("RETURN TO CURRENT PENDING STEP", key=f"rto_return_pending_{record_token}", type="primary"):
                    st.session_state[view_key] = current_step
                    st.rerun()
            else:
                st.success("There are no pending steps for this customer.")
            return
    elif selected_step != current_step:
        st.warning("This step is not currently available. Select the current unlocked step.")
        st.session_state[view_key] = current_step if current_step <= 7 else 7
        return

    st.divider()
    if selected_step == 1:
        st.markdown("#### 1 · RTO Customer Entry")
        with st.form(f"{key_prefix}_step1_{record_token}"):
            c1, c2 = st.columns(2)
            name = c1.text_input("Customer Name", value=_clean(record.get("Customer Name")), key=f"{key_prefix}_s1_name_{record_token}")
            phone = c2.text_input("Phone Number", value=_clean(record.get("Phone Number")), key=f"{key_prefix}_s1_phone_{record_token}")
            chassis = st.text_input("Chassis Number", value=_clean(record.get("Chassis Number")), key=f"{key_prefix}_s1_chassis_{record_token}")
            submitted = st.form_submit_button("SAVE RTO CUSTOMER ENTRY", type="primary", use_container_width=True)
        if submitted:
            changes = {field: _clean(value) for field, value in {
                "Customer Name": name, "Phone Number": phone, "Chassis Number": chassis,
            }.items() if _clean(value) and _clean(value) != _clean(record.get(field))}
            missing = [field for field, value in (("Customer Name", name), ("Phone Number", phone), ("Chassis Number", chassis)) if not _clean(value)]
            if missing:
                st.error("Complete required customer entry fields: " + ", ".join(missing))
            elif not changes:
                st.info("No changes detected. Refresh the customer record if the saved values are not current.")
            else:
                ok, message = update_record(record_id, entry_month, int(row_number), changes)
                if ok:
                    st.session_state[view_key] = 2
                    st.success("RTO Customer Entry saved. Opening VAHAN Application.")
                    st.rerun()
                else:
                    st.error(f"RTO Customer Entry was not saved: {message}")
        if parse_record_date(record.get("RTO Record Date")) is None and _can_correct_date():
            with st.expander("Admin – Correct original RTO Record Date"):
                corrected_date = st.date_input("Original RTO Record Date", value=None, key=f"rto_record_date_{record_token}")
                confirmed_date = st.checkbox("I confirm this is the original RTO record date", key=f"rto_record_date_confirm_{record_token}")
                if st.button("SAVE CONFIRMED ORIGINAL DATE", key=f"rto_record_date_save_{record_token}", disabled=not confirmed_date or corrected_date is None):
                    ok, message = update_record(record_id, entry_month, int(row_number), {"RTO Record Date": corrected_date.isoformat()})
                    if ok:
                        st.success(message)
                        st.rerun()
                    else:
                        st.error(message)

    elif selected_step == 2:
        st.markdown("#### 2 · VAHAN Application")
        with st.form(f"{key_prefix}_step2_{record_token}"):
            application_number = st.text_input("VAHAN Application Number", value=_clean(record.get("VAHAN Application Number")), key=f"{key_prefix}_s2_appno_{record_token}")
            existing_registration = _clean(record.get("Registration Number"))
            registration_disabled = bool(existing_registration) and not _can_correct_registration()
            registration_number = st.text_input("Registration Number", value=existing_registration, disabled=registration_disabled, placeholder="Enter when received from VAHAN / RTO", key=f"{key_prefix}_s2_regno_{record_token}")
            if registration_disabled:
                st.caption("An existing Registration Number can only be corrected by an authorized Admin/Manager.")
            else:
                st.caption("Registration Number may remain blank when VAHAN has no vehicle record. In Step 5, select No Vehicle Data; the other application statuses require a Registration Number.")
            submitted = st.form_submit_button("SAVE VAHAN APPLICATION", type="primary", use_container_width=True)
        if submitted:
            missing = [field for field, value in (("VAHAN Application Number", application_number),) if not _clean(value)]
            if missing:
                st.error("Complete required VAHAN fields: " + ", ".join(missing))
            elif bool(existing_registration) and not _can_correct_registration() and _clean(registration_number) != existing_registration:
                st.error("Registration Number cannot be changed without the required permission.")
            else:
                changes = {field: _clean(value) for field, value in {
                    "VAHAN Application Number": application_number, "Registration Number": registration_number,
                }.items() if _clean(value) != _clean(record.get(field))}
                if not changes:
                    st.info("No changes detected in VAHAN Application details.")
                else:
                    ok, message = update_record(record_id, entry_month, int(row_number), changes)
                    if ok:
                        st.session_state[view_key] = 3
                        st.success("VAHAN Application saved. Opening HSRP Upload.")
                        st.rerun()
                    else:
                        st.error(f"VAHAN Application was not saved: {message}")

    elif selected_step == 3:
        st.markdown("#### 3 · HSRP Upload")
        current_hsrp = _clean(record.get("HSRP Upload")) or "Pending"
        with st.form(f"{key_prefix}_step3_{record_token}"):
            hsrp_choice = st.selectbox("HSRP Upload Status", HSRP_OPTIONS, index=HSRP_OPTIONS.index(current_hsrp) if current_hsrp in HSRP_OPTIONS else 0, key=f"{key_prefix}_s3_hsrp_{record_token}")
            submitted = st.form_submit_button("SAVE HSRP STATUS", type="primary", use_container_width=True)
        if submitted:
            if hsrp_choice != "OK":
                st.error("HSRP Upload must be confirmed as OK before the next step can unlock.")
            elif hsrp_choice == current_hsrp:
                st.info("HSRP Upload is already saved as OK.")
            else:
                ok, message = update_record(record_id, entry_month, int(row_number), {"HSRP Upload": hsrp_choice})
                if ok:
                    st.session_state[view_key] = 4
                    st.success("HSRP Upload saved. Opening Number Plate Received.")
                    st.rerun()
                else:
                    st.error(f"HSRP Upload was not saved: {message}")

    elif selected_step == 4:
        st.markdown("#### 4 · Number Plate Received at SELVA MOTORS")
        plate_value = _clean(record.get("Plate Received"))
        plate_registered = is_stored_code_hmac(plate_value)
        customer_status = _norm(record.get("Customer Received"))
        if plate_registered:
            st.success("Number Plate arrival is confirmed. A secure HMAC fingerprint is saved; the original code cannot be displayed.")
        elif customer_status == "old received approval pending":
            st.warning("Old Received approval is pending. This separate historical exception does not require verification-code entry.")
        elif customer_status == "old received":
            st.success("Old Received exception has been approved by Admin.")
        elif _norm(record.get("HSRP Upload")) != "ok":
            st.warning("Complete HSRP Upload = OK before number plate verification.")
        else:
            old_mode = st.checkbox("Old Number Plate / Already Received – request Admin approval", key=f"{key_prefix}_old_received_checkbox_{record_token}")
            if old_mode:
                st.info("Historical exception only: no verification code is required. Admin approval is mandatory.")
                if request_old_received is None:
                    st.error("Old Received Admin approval is not connected. Contact Admin.")
                elif st.button("SEND OLD RECEIVED ADMIN APPROVAL REQUEST", key=f"{key_prefix}_old_received_request_{record_token}", type="primary"):
                    ok, message = request_old_received(record_id, entry_month, int(row_number))
                    if ok:
                        st.success("Old Received approval request submitted. Waiting for Admin decision.")
                        st.rerun()
                    else:
                        st.error(message)
            else:
                st.caption("Enter the same 12-character verification code twice. Manual typing only; paste/copy/cut/drag are disabled in these two fields.")
                values = _manual_code_entry(
                    mode="double",
                    labels=["Enter Number Verification Code", "Re-enter Number Verification Code"],
                    key=f"plate_arrival_{record_token}",
                    submit_label="REGISTER NUMBER PLATE RECEIVED",
                )
                if values:
                    first, second = values
                    try:
                        if not is_valid_verification_code(first) or not is_valid_verification_code(second):
                            st.error(f"Invalid Verification Code Format. Use exactly 2 uppercase English letters + 10 digits. Example: {FORMAT_EXAMPLE}")
                        elif normalize_verification_code(first) != normalize_verification_code(second):
                            st.error("Verification Codes Do Not Match.")
                        elif register_plate_code is None:
                            st.error("Secure number-code registration is not connected. Contact Admin.")
                        else:
                            fingerprint = calculate_code_hmac(first, load_hmac_secret())
                            ok, message = register_plate_code(record_id, entry_month, int(row_number), fingerprint)
                            fingerprint = ""
                            if ok:
                                values = []
                                st.session_state[view_key] = 5
                                st.success("Number Plate Received successfully. Opening Application Status.")
                                st.rerun()
                            else:
                                st.error(message)
                    except (RTOHMACConfigurationError, ValueError) as exc:
                        st.error(str(exc))
                    except Exception:
                        st.error("Secure code registration failed. No success was recorded. Contact Admin.")
                    finally:
                        first = second = ""
                        values = []

    elif selected_step == 5:
        st.markdown("#### 5 · Application Status")
        current_status = _clean(record.get("Application Status"))
        app_ready = _norm(record.get("HSRP Upload")) == "ok" and (
            is_stored_code_hmac(record.get("Plate Received")) or _norm(record.get("Customer Received")) == "old received"
        )
        if not app_ready:
            st.warning("Application Status remains locked by the existing rule until HSRP is OK and number-plate arrival or approved Old Received is confirmed.")
        else:
            with st.form(f"{key_prefix}_step5_{record_token}"):
                app_choice = st.selectbox("Application Status", APPLICATION_OPTIONS, index=APPLICATION_OPTIONS.index(current_status) if current_status in APPLICATION_OPTIONS else None, placeholder="Select application status", key=f"{key_prefix}_s5_application_{record_token}")
                submitted = st.form_submit_button("SAVE APPLICATION STATUS", type="primary", use_container_width=True)
            if submitted:
                if app_choice not in APPLICATION_OPTIONS:
                    st.error("Select a valid Application Status.")
                elif app_choice in {"Submitted", "Data Already Submitted"} and not _clean(record.get("Registration Number")):
                    st.error("Registration Number is required for Submitted or Data Already Submitted. Select No Vehicle Data only when VAHAN has no vehicle record.")
                elif app_choice == current_status:
                    st.info("Application Status is already saved.")
                else:
                    ok, message = update_record(record_id, entry_month, int(row_number), {"Application Status": app_choice})
                    if ok:
                        st.session_state[view_key] = 6
                        if app_choice == "No Vehicle Data":
                            st.success("Application Status saved as No Vehicle Data. Opening Customer Received Number Plate. RC Download remains locked by its existing eligibility rules.")
                        else:
                            st.success("Application Status saved. Opening Customer Received Number Plate.")
                        st.rerun()
                    else:
                        st.error(f"Application Status was not saved: {message}")

    elif selected_step == 6:
        st.markdown("#### 6 · Customer Received Number Plate")
        customer_status = _norm(record.get("Customer Received"))
        verify_key = f"_rto_collection_verified_{record_token}"
        verified_state = st.session_state.get(verify_key) or {}
        verified_matches = verified_state.get("identity") == identity and bool(verified_state.get("candidate_hmac"))
        if customer_status == "old received approval pending":
            st.warning("Old Received approval is pending. No verification-code entry is required for this historical exception.")
        elif customer_status == "old received":
            st.success("Customer Received is complete under Admin-approved Old Received exception.")
        elif not is_stored_code_hmac(record.get("Plate Received")):
            st.warning("A valid number-plate arrival HMAC is required before customer collection.")
        elif not customer_collection_step_ready(record):
            st.warning("Customer collection requires HSRP Upload = OK and a saved Application Status (Submitted, Data Already Submitted or No Vehicle Data). Number-plate HMAC verification and physical handover confirmation are still required.")
        elif verify_collection_code is None or complete_handover is None:
            st.error("Secure customer collection verification is not connected. Contact Admin.")
        else:
            if not verified_matches:
                values = _manual_code_entry(
                    mode="single",
                    labels=["Enter Number Verification Code"],
                    key=f"customer_collection_{record_token}",
                    submit_label="VERIFY CUSTOMER CODE",
                )
                if values:
                    customer_code = values[0]
                    try:
                        if not is_valid_verification_code(customer_code):
                            st.session_state.pop(verify_key, None)
                            st.error(f"Invalid Verification Code Format. Example: {FORMAT_EXAMPLE}")
                        else:
                            candidate_hmac = calculate_code_hmac(customer_code, load_hmac_secret())
                            ok, message = verify_collection_code(record_id, entry_month, int(row_number), candidate_hmac)
                            if ok:
                                st.session_state[verify_key] = {"identity": identity, "candidate_hmac": candidate_hmac}
                                verified_matches = True
                                st.success("Number Verification Code Verified Successfully.")
                            else:
                                st.session_state.pop(verify_key, None)
                                st.error("Invalid Number Verification Code" if "Invalid Number Verification Code" in message else message)
                            candidate_hmac = ""
                    except RTOHMACConfigurationError as exc:
                        st.error(str(exc))
                    except Exception:
                        st.error("Number verification could not be completed. Contact Admin.")
                    finally:
                        customer_code = ""
                        values = []
            if verified_matches:
                st.success("Number Verification Code Verified Successfully.")
                confirmed = st.checkbox("Confirm customer physically received the number plate", key=f"{key_prefix}_handover_confirm_{record_token}")
                if st.button("CONFIRM HANDOVER & GENERATE ACKNOWLEDGEMENT", key=f"{key_prefix}_handover_complete_{record_token}", type="primary", disabled=not confirmed):
                    try:
                        pdf_bytes = build_customer_acknowledgement_pdf(record)
                        candidate = str(verified_state.get("candidate_hmac") or st.session_state.get(verify_key, {}).get("candidate_hmac") or "")
                        ok, message = complete_handover(record_id, entry_month, int(row_number), candidate, True)
                        if ok:
                            st.session_state.pop(verify_key, None)
                            st.session_state.pop(f"{key_prefix}_handover_confirm_{record_token}", None)
                            st.session_state[f"_rto_handover_pdf_{record_token}"] = {"identity": identity, "pdf": pdf_bytes}
                            st.session_state[view_key] = 7
                            st.success("Customer Number Plate Handover saved. Opening RC Download.")
                            st.rerun()
                        else:
                            st.error(f"Customer handover was not saved. Google Sheets did not confirm the update: {message}")
                    except Exception as exc:
                        st.error(f"Acknowledgement could not be generated or handover failed: {exc}")
    elif selected_step == 7:
        st.markdown("#### 7 · RC Download")
        rc_ready = can_unlock_rc(record)
        if not rc_ready:
            st.warning("RC Download is locked by the existing eligibility rules. Complete HSRP, secure number arrival, valid application status and customer handover first.")
        else:
            current_rc = _clean(record.get("RC Download")) or "Pending"
            with st.form(f"{key_prefix}_step7_{record_token}"):
                rc_choice = st.selectbox("RC Download Status", RC_OPTIONS, index=RC_OPTIONS.index(current_rc) if current_rc in RC_OPTIONS else 0, key=f"{key_prefix}_s7_rc_{record_token}")
                submitted = st.form_submit_button("SAVE RC DOWNLOAD STATUS", type="primary", use_container_width=True)
            if submitted:
                if rc_choice != "OK":
                    st.warning("RC Download must be confirmed as OK to complete the RTO process.")
                elif current_rc == "OK":
                    st.info("RC Download is already saved as OK.")
                else:
                    ok, message = update_record(record_id, entry_month, int(row_number), {"RC Download": "OK"})
                    if ok:
                        st.session_state[view_key] = 7
                        st.success("RC Download saved. RTO Process Completed.")
                        st.rerun()
                    else:
                        st.error(f"RC Download was not saved: {message}")

def _get_or_load_records(read_records: Callable[..., pd.DataFrame], *, force: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    frame, snapshot = _get_snapshot(read_records, force=force)
    return _records_from_frame(frame), snapshot


def _dashboard(records: list[dict[str, Any]], snapshot: Mapping[str, Any], read_records: Callable[..., pd.DataFrame]) -> None:
    st.subheader("Smart RTO Dashboard")
    _snapshot_caption(snapshot)
    metrics = _summary_metrics(records)
    metric_order = [
        "Total RTO Records", "Completed RTO Records", "Total Pending Customers", "Total Pending Tasks",
        "Initial Details Pending", "VAHAN Application Number Pending", "Registration Number Pending",
        "HSRP Pending", "Plate Received Pending",
        "Application Status Pending", "No Vehicle Data Follow-up", "Customer Received Pending",
        "Customer Received Status Review", "RC Download Pending",
        "Normal Priority Customers", "Medium Priority Customers", "High Priority Customers",
        "Critical Priority Customers", "Date Unavailable Records",
    ]
    for start in range(0, len(metric_order), 4):
        cols = st.columns(4)
        for col, name in zip(cols, metric_order[start:start+4]):
            col.metric(name, metrics.get(name, 0))
    st.markdown("#### Follow-up Aging Summary")
    aging_cols = st.columns(5)
    for col, group in zip(aging_cols, AGING_GROUPS):
        col.metric(group, metrics.get("Aging " + group, 0))

    st.markdown("#### Month-wise Dashboard")
    valid_months = month_year_options(records)
    month_cols = st.columns(2)
    selected_month_name = month_cols[0].selectbox("Dashboard Month", [calendar.month_name[m] for m in range(1, 13)], index=ist_now().month - 1, key="rto_dashboard_month")
    selected_month = list(calendar.month_name).index(selected_month_name)
    selected_year = month_cols[1].selectbox("Dashboard Year", valid_months, index=valid_months.index(ist_now().year) if ist_now().year in valid_months else 0, key="rto_dashboard_year")
    month_metrics = monthly_summary(records, selected_year, selected_month)
    month_metric_cols = st.columns(4)
    for col, label in zip(month_metric_cols, ("Total Monthly Entries", "Pending Customers", "Completed Customers", "Pending Tasks")):
        col.metric(label, month_metrics[label])
    st.caption(f"{month_name(selected_month)} {selected_year} · Next display serial (not stored): {month_metrics['Next Display Serial No']}")
    priority_cols = st.columns(4)
    for col, label in zip(priority_cols, ("Normal Priority", "Medium Priority", "High Priority", "Critical Priority")):
        col.metric(f"Monthly {label}", month_metrics[label])

    st.markdown("#### Priority Follow-up Customers")
    pending = [enrich_record(r) for r in records if not is_completed(r)]
    priority_rank = {"Critical": 0, "High": 1, "Medium": 2, "Normal": 3, "Date Unavailable": 4}
    pending.sort(key=lambda r: (priority_rank.get(r["Follow-up Priority"], 5), -(r["Record Age in Days"] if isinstance(r["Record Age in Days"], int) else -1)))
    if pending:
        st.dataframe(pd.DataFrame([{k: r[k] for k in ("RTO Entry Month Display", "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number", "Current RTO Stage", "Next Pending Step", "Pending Fields", "Follow-up Priority", "RTO Record Date", "Record Age in Days")} for r in pending]), use_container_width=True, hide_index=True)
        options = {record_identity(r): r for r in records}
        for start in range(0, len(pending), 3):
            cols = st.columns(3)
            for col, item in zip(cols, pending[start:start+3]):
                if col.button(f"Continue Next Pending Step · {item['Bike Sales Number']}", key=f"rto_next_{re.sub(r'[^A-Za-z0-9_-]+', '_', record_identity(item))}", use_container_width=True):
                    st.session_state["_rto_dashboard_selected_id"] = record_identity(item)
        selected_id = st.session_state.get("_rto_dashboard_selected_id", "")
        if selected_id in options:
            with st.expander(f"Continue customer – {_record_label(options[selected_id])}", expanded=True):
                render_record_editor(options[selected_id], update_record=st.session_state["_rto_update_callback"], key_prefix="rto_dashboard", register_plate_code=register_plate_code, verify_collection_code=verify_collection_code, complete_handover=complete_handover, request_old_received=request_old_received)
    else:
        st.success("All RTO customers are completed.")

    st.markdown("#### Duplicate Records")
    duplicates = duplicate_records(records)
    if duplicates:
        st.dataframe(pd.DataFrame([{
            "Duplicate Field": g["Field"], "Matched Value": g["Matched Value"],
            "RTO Entry Month": g.get("Month", "") or "All months",
            "Matching Bike Sales Numbers": ", ".join(g["Bike Sales Numbers"]),
        } for g in duplicates]), use_container_width=True, hide_index=True)
    else:
        st.success("No duplicate identifiers detected in this snapshot.")

    st.markdown("#### Snapshot Controls")
    c1, c2 = st.columns(2)
    if _is_rto_admin():
        if c1.button("ADMIN REFRESH RTO DATA", key="rto_dashboard_refresh", type="primary"):
            try:
                new_records, _new_snapshot = _get_or_load_records(read_records, force=True)
                st.session_state["_rto_dashboard_last_records"] = new_records
                st.session_state["_rto_dashboard_open"] = True
                st.rerun()
            except Exception as exc:
                st.error(f"Dashboard refresh failed: {type(exc).__name__}: {exc}")
    else:
        c1.caption("Snapshot refresh is controlled automatically; ask an Admin for an immediate refresh.")
    if c2.button("Close Dashboard", key="rto_dashboard_close"):
        st.session_state["_rto_dashboard_open"] = False
        st.session_state.pop("_rto_dashboard_last_records", None)
        st.rerun()


def _rto_request_workflow(identity: str) -> None:
    st.session_state["_rto_nav_request"] = "RTO Workflow"
    st.session_state["_rto_workflow_selection_request"] = str(identity)
    st.session_state["_rto_workflow_open_pending"] = str(identity)


def _render_rto_summary_header(records: list[dict[str, Any]]) -> dict[str, int]:
    metrics = _summary_metrics(records)
    labels = [
        ("RTO Customers", "Total RTO Records", None),
        ("HSRP Pending", "HSRP Pending", "HSRP Upload Pending"),
        ("Plate Received Pending", "Plate Received Pending", "Number Plate Received Pending"),
        ("Application Pending", "Application Status Pending", "Application Status Pending"),
        ("Customer Receipt Pending", "Customer Received Pending", "Customer Received Pending"),
        ("RC Download Pending", "RC Download Pending", "RC Download Pending"),
        ("Completed", "Completed RTO Records", "Fully Completed"),
    ]
    st.markdown("<div class='rto-section-title'>RTO LIVE SUMMARY</div>", unsafe_allow_html=True)
    cols = st.columns(7)
    stage_filter = {
        "HSRP Upload Pending": "HSRP Upload Pending",
        "Number Plate Received Pending": "Number Plate Received Pending",
        "Application Status Pending": "Application Status Pending",
        "Customer Received Pending": "Customer Received Pending",
        "RC Download Pending": "RC Download Pending",
        "Fully Completed": "Fully Completed",
    }
    for col, (label, key, target_stage) in zip(cols, labels):
        col.metric(label, metrics.get(key, 0))
        if target_stage and col.button("View", key=f"rto_summary_view_{key}", use_container_width=True):
            st.session_state["_rto_smart_stage_filter"] = stage_filter[target_stage]
            st.session_state["_rto_nav_request"] = "Smart RTO"
            st.rerun()
    return metrics


def _render_rto_overview(records: list[dict[str, Any]], snapshot: Mapping[str, Any]) -> None:
    st.subheader("RTO Overview")
    _snapshot_caption(snapshot)
    pending = [enrich_record(record) for record in records if not is_completed(record)]
    if pending:
        st.markdown("#### Customers Requiring Follow-up")
        st.dataframe(pd.DataFrame([{
            "RTO Entry Month": row.get("RTO Entry Month"),
            "Bike Sales Number": row.get("Bike Sales Number"),
            "Customer Name": row.get("Customer Name"),
            "Phone Number": row.get("Phone Number"),
            "Registration Number": row.get("Registration Number"),
            "Current Stage": rto_workflow_stage(row),
            "Next Action": RTO_STAGE_ACTIONS[rto_workflow_stage(row)],
            "Priority": row.get("Follow-up Priority"),
        } for row in pending[:25]]), use_container_width=True, hide_index=True)
        st.caption(f"Showing the first {min(25, len(pending))} pending customers from the current validated snapshot ({len(pending)} total pending).")
    else:
        st.success("All RTO customers are fully completed.")


def _render_rto_workflow_section(
    records: list[dict[str, Any]], read_records: Callable[..., pd.DataFrame],
    create_record: Callable[[Mapping[str, Any]], tuple[bool, str]],
    update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]],
    register_plate_code: Callable[[str, str, int, str], tuple[bool, str]] | None,
    verify_collection_code: Callable[[str, str, int, str], tuple[bool, str]] | None,
    complete_handover: Callable[[str, str, int, str, bool], tuple[bool, str]] | None,
    request_old_received: Callable[[str, str, int], tuple[bool, str]] | None,
    list_old_received_approvals: Callable[[], tuple[list[dict[str, Any]], str]] | None,
    decide_old_received_approval: Callable[[str, bool], tuple[bool, str]] | None,
) -> None:
    st.subheader("RTO Workflow")
    st.caption("Create or select a month-scoped RTO customer. Each stage opens only after the previous stage is confirmed in saved data.")
    now = ist_now()
    years = month_year_options(records)
    with st.form("rto_desktop_entry_period_form"):
        period_cols = st.columns([2, 1, 1])
        month_name_value = period_cols[0].selectbox("RTO Entry Month", [calendar.month_name[m] for m in range(1, 13)], index=now.month - 1, key="rto_desktop_entry_month")
        year_value = period_cols[1].selectbox("Year", years, index=years.index(now.year) if now.year in years else 0, key="rto_desktop_entry_year")
        confirm_period = period_cols[2].form_submit_button("CONFIRM MONTH", type="primary", use_container_width=True)
    if confirm_period:
        month_number = list(calendar.month_name).index(month_name_value)
        st.session_state["_rto_entry_period"] = f"{int(year_value):04d}-{month_number:02d}"
        st.session_state["_rto_entry_period_confirmed"] = True
        st.rerun()

    selected_period = _clean(st.session_state.get("_rto_entry_period"))
    parsed = parse_entry_month(selected_period)
    if st.session_state.get("_rto_entry_period_confirmed") and parsed:
        year, month = parsed
        monthly = monthly_records(records, year, month)
        next_serial = next_monthly_bike_sales_number(records, year, month)
        count_col, serial_col = st.columns(2)
        count_col.metric("Customers in Selected Month", len(monthly))
        serial_col.metric("Next Bike Sales Number", next_serial)
        with st.form("rto_desktop_new_customer_form", clear_on_submit=True):
            st.markdown("#### New RTO Customer Entry")
            c1, c2 = st.columns(2)
            customer = c1.text_input("Customer Name")
            phone = c2.text_input("Phone Number", placeholder="10-digit mobile number")
            create_clicked = st.form_submit_button("CREATE RTO CUSTOMER", type="primary", use_container_width=True)
        if create_clicked:
            missing = [field for field, value in (("Customer Name", customer), ("Phone Number", phone)) if not _clean(value)]
            if missing:
                st.error("Complete required fields: " + ", ".join(missing))
            else:
                new_record = {
                    "Bike Sales Number": str(next_serial), "Customer Name": _clean(customer),
                    "Phone Number": _clean(phone), "Chassis Number": "",
                    "VAHAN Application Number": "", "Registration Number": "",
                    "HSRP Upload": "", "Plate Received": "", "Application Status": "",
                    "Customer Received": "", "RC Download": "Pending",
                    "RTO Entry Month": selected_period,
                }
                ok, message = create_record(new_record)
                if ok:
                    # The app wrapper reconciles the new row into this session snapshot.
                    updated_records, _updated_snapshot = _get_or_load_records(read_records, force=False)
                    matched = next((row for row in updated_records if _clean(row.get("RTO Entry Month")) == selected_period and _monthly_serial_identity(row.get("Bike Sales Number")) == _monthly_serial_identity(next_serial)), None)
                    if matched:
                        _rto_request_workflow(record_identity(matched))
                        st.success(message)
                        st.rerun()
                    else:
                        st.session_state["_rto_new_customer_selection"] = (selected_period, str(next_serial))
                        st.success(message)
                        st.rerun()
                else:
                    st.error(message)
    else:
        st.info("Select the month and year, then confirm to create a new month-scoped customer record.")

    # Resolve a just-created customer by the composite month + serial identity.
    new_target = st.session_state.pop("_rto_new_customer_selection", None)
    if new_target:
        target_month, target_serial = new_target
        matched = next((row for row in records if _clean(row.get("RTO Entry Month")) == target_month and _monthly_serial_identity(row.get("Bike Sales Number")) == _monthly_serial_identity(target_serial)), None)
        if matched:
            st.session_state["_rto_workflow_selected_id"] = record_identity(matched)
            st.session_state["_rto_workflow_open_pending"] = record_identity(matched)

    st.divider()
    st.markdown("#### Select Existing RTO Customer")
    options = sorted(records, key=lambda row: (_clean(row.get("RTO Entry Month")), int(_monthly_serial_identity(row.get("Bike Sales Number"))) if _monthly_serial_identity(row.get("Bike Sales Number")).isdigit() else 0), reverse=True)
    if not options:
        st.info("No RTO customer records are present in the current snapshot.")
    else:
        lookup = {record_identity(row): row for row in options}
        identities = list(lookup)
        selected_request = st.session_state.pop("_rto_workflow_selection_request", None)
        if selected_request in lookup:
            st.session_state["_rto_workflow_selected_id"] = selected_request
        current_selection = st.session_state.get("_rto_workflow_selected_id")
        if current_selection not in lookup:
            current_selection = identities[0]
            st.session_state["_rto_workflow_selected_id"] = current_selection
        st.selectbox(
            "Customer (RTO Entry Month + Bike Sales Number)", identities,
            format_func=lambda key: _record_label(lookup[key]),
            key="_rto_workflow_selected_id",
        )
        selected_identity = st.session_state.get("_rto_workflow_selected_id")
        previous_identity = st.session_state.get("_rto_workflow_last_identity")
        selected_record = lookup.get(selected_identity)
        if selected_record and previous_identity != selected_identity:
            selected_token = re.sub(r"[^A-Za-z0-9_-]+", "_", selected_identity)
            st.session_state[f"_rto_workflow_view_step_{selected_token}"] = rto_first_incomplete_step(selected_record)
            st.session_state["_rto_workflow_last_identity"] = selected_identity
        if selected_record:
            progress = rto_workflow_progress(selected_record)
            current_step = rto_first_incomplete_step(selected_record)
            status_cols = st.columns(4)
            status_cols[0].metric("Completed Steps", sum(1 for item in progress if item["completed"]))
            status_cols[1].metric("Current Step", "Completed" if current_step == 8 else f"{current_step}/7")
            status_cols[2].metric("Pending Stage", "None" if current_step == 8 else RTO_WORKFLOW_STEPS[current_step - 1])
            status_cols[3].metric("Follow-up Priority", followup_priority(selected_record))
            render_record_editor(
                selected_record, update_record=update_record,
                key_prefix="rto_workflow",
                register_plate_code=register_plate_code,
                verify_collection_code=verify_collection_code,
                complete_handover=complete_handover,
                request_old_received=request_old_received,
            )
    st.divider()
    render_rto_old_received_admin_approvals(list_old_received_approvals, decide_old_received_approval)


def _render_rto_monthly_search(records: list[dict[str, Any]], read_records: Callable[..., pd.DataFrame]) -> None:
    st.subheader("Monthly Search")
    st.caption("Every search is restricted to the selected RTO Entry Month. Bike Sales Number is never searched across months.")
    years = month_year_options(records)
    with st.form("rto_desktop_monthly_search_form"):
        cols = st.columns([2, 1, 2, 3, 1])
        month_name_value = cols[0].selectbox("Month", [calendar.month_name[m] for m in range(1, 13)], index=ist_now().month - 1, key="rto_monthly_search_month")
        year_value = cols[1].selectbox("Year", years, index=years.index(ist_now().year) if ist_now().year in years else 0, key="rto_monthly_search_year")
        search_type = cols[2].selectbox("Search By", SEARCH_COLUMNS, key="rto_monthly_search_type")
        query = cols[3].text_input("Search Value", key="rto_monthly_search_query")
        partial_chassis = cols[4].checkbox("Partial chassis", value=True, key="rto_monthly_search_partial_chassis")
        clicked = st.form_submit_button("SEARCH MONTHLY CUSTOMERS", type="primary", use_container_width=True)
    if st.button("CLEAR SEARCH", key="rto_monthly_search_clear"):
        for key in ("_rto_monthly_search_context", "_rto_monthly_search_result_ids", "rto_monthly_search_selected_id"):
            st.session_state.pop(key, None)
        st.rerun()
    if clicked:
        if not _clean(query):
            st.warning("Enter a search value.")
        else:
            month_num = list(calendar.month_name).index(month_name_value)
            period = f"{int(year_value):04d}-{month_num:02d}"
            try:
                # The complete A:M snapshot already contains all months. Search
                # must filter it in memory rather than reading the sheet again.
                search_records, search_snapshot = _get_or_load_records(read_records, force=False)
                if not search_snapshot.get("valid"):
                    raise RuntimeError("RTO Search Data is not valid. Refresh and try again.")
                matches = _find_month_scoped_matches(
                    search_records, period, search_type, query,
                    allow_partial_chassis=bool(partial_chassis),
                )
                st.session_state["_rto_monthly_search_context"] = {
                    "entry_month": period, "search_type": search_type,
                    "query": _clean(query), "snapshot_id": search_snapshot.get("snapshot_id"),
                }
                st.session_state["_rto_monthly_search_result_ids"] = [record_identity(row) for row in matches]
                if not matches:
                    st.info(f"No matching customer found in {month_name(month_num)} {year_value}. Other months were not searched.")
            except Exception as exc:
                st.session_state.pop("_rto_monthly_search_context", None)
                st.session_state.pop("_rto_monthly_search_result_ids", None)
                st.error(f"Monthly Search failed: {type(exc).__name__}: {exc}")
    context = st.session_state.get("_rto_monthly_search_context") or {}
    result_ids = st.session_state.get("_rto_monthly_search_result_ids", [])
    snapshot = st.session_state.get("_rto_snapshot") or {}
    if context and result_ids and _snapshot_is_current(snapshot, st.session_state) and context.get("snapshot_id") == snapshot.get("snapshot_id"):
        current_records = _records_from_frame(snapshot["frame"])
        period = parse_entry_month(context.get("entry_month"))
        if period:
            rows = monthly_records(current_records, period[0], period[1])
            by_identity = {record_identity(row): row for row in rows}
            matches = [by_identity[key] for key in result_ids if key in by_identity]
            if matches:
                monthly_match_ids = [record_identity(row) for row in matches]
                if st.session_state.get("rto_monthly_search_selected_id") not in monthly_match_ids:
                    st.session_state["rto_monthly_search_selected_id"] = monthly_match_ids[0]
                st.dataframe(pd.DataFrame([{
                    "RTO Entry Month": row.get("RTO Entry Month"),
                    "Bike Sales Number": row.get("Bike Sales Number"),
                    "Customer Name": row.get("Customer Name"),
                    "Phone Number": row.get("Phone Number"),
                    "Chassis Number": row.get("Chassis Number"),
                    "VAHAN Application Number": row.get("VAHAN Application Number"),
                    "Registration Number": row.get("Registration Number"),
                    "Current Stage": rto_workflow_stage(row),
                    "Next Action": RTO_STAGE_ACTIONS[rto_workflow_stage(row)],
                } for row in matches]), use_container_width=True, hide_index=True)
                serials = _month_display_serial_map(current_records, period[0], period[1])
                chosen = st.selectbox(
                    "Select matching customer", [record_identity(row) for row in matches],
                    format_func=lambda key: f"{_record_label(by_identity[key])} · Display serial {serials.get(key, '—')}",
                    key="rto_monthly_search_selected_id",
                )
                if st.button("OPEN SELECTED CUSTOMER IN RTO WORKFLOW", key="rto_monthly_search_open", type="primary"):
                    _rto_request_workflow(chosen)
                    st.rerun()
    elif context and result_ids:
        st.warning("The saved search snapshot is no longer current. Run the search again.")


def _render_smart_rto(records: list[dict[str, Any]]) -> None:
    st.subheader("Smart RTO")
    st.caption("Pending stage and next action are calculated from the selected customer's saved RTO A:M data.")
    month_options = ["All Months"] + sorted({_clean(row.get("RTO Entry Month")) for row in records if parse_entry_month(row.get("RTO Entry Month"))}, reverse=True)
    if st.session_state.get("rto_smart_month_filter") not in month_options:
        st.session_state["rto_smart_month_filter"] = "All Months"
    filter_cols = st.columns([2, 2, 2, 3])
    selected_month = filter_cols[0].selectbox("RTO Entry Month", month_options, key="rto_smart_month_filter")
    completion_filter = filter_cols[1].selectbox("Completion", ["All", "Pending Only", "Completed Only"], key="rto_smart_completion_filter")
    stage_options = ["All Stages"] + list(RTO_SMART_STAGES)
    if st.session_state.get("_rto_smart_stage_filter") not in stage_options:
        st.session_state["_rto_smart_stage_filter"] = "All Stages"
    selected_stage = filter_cols[2].selectbox("Workflow Stage", stage_options, key="_rto_smart_stage_filter")
    search = filter_cols[3].text_input("Customer Search", key="rto_smart_customer_search")

    filtered: list[dict[str, Any]] = []
    for source in records:
        row = dict(source)
        stage = rto_workflow_stage(row)
        completed = stage == "Fully Completed"
        if selected_month != "All Months" and _clean(row.get("RTO Entry Month")) != selected_month:
            continue
        if completion_filter == "Pending Only" and completed:
            continue
        if completion_filter == "Completed Only" and not completed:
            continue
        if selected_stage != "All Stages" and stage != selected_stage:
            continue
        if _clean(search):
            needle = _norm(search)
            searchable = [_norm(row.get(field)) for field in SEARCH_COLUMNS]
            if not any(needle in value for value in searchable if value):
                continue
        row["Current Workflow Stage"] = stage
        row["Next Action Required"] = RTO_STAGE_ACTIONS[stage]
        row["Completion Status"] = "Completed" if completed else "Pending"
        filtered.append(row)

    st.caption(f"Matching customers: {len(filtered)}")
    for stage in RTO_SMART_STAGES:
        stage_rows = [row for row in filtered if row["Current Workflow Stage"] == stage]
        if not stage_rows:
            continue
        with st.expander(f"{stage} · {len(stage_rows)} customers", expanded=(selected_stage == stage)):
            st.dataframe(pd.DataFrame([{
                "Customer Name": row.get("Customer Name"),
                "Bike Sales Number": row.get("Bike Sales Number"),
                "RTO Entry Month": row.get("RTO Entry Month"),
                "Phone Number": row.get("Phone Number"),
                "Registration Number": row.get("Registration Number"),
                "Current Workflow Stage": row.get("Current Workflow Stage"),
                "Next Action Required": row.get("Next Action Required"),
                "Completion Status": row.get("Completion Status"),
            } for row in stage_rows]), use_container_width=True, hide_index=True)
    if filtered:
        lookup = {record_identity(row): row for row in filtered}
        if st.session_state.get("rto_smart_open_customer") not in lookup:
            st.session_state["rto_smart_open_customer"] = next(iter(lookup))
        chosen = st.selectbox("Open customer workflow", list(lookup), format_func=lambda key: _record_label(lookup[key]), key="rto_smart_open_customer")
        if st.button("OPEN FIRST INCOMPLETE STEP", key="rto_smart_open_workflow", type="primary"):
            _rto_request_workflow(chosen)
            st.rerun()
    else:
        st.info("No customers match the selected Smart RTO filters.")


def render_rto_page(*, ensure_worksheet: Callable[[], tuple[bool, str]], read_records: Callable[..., pd.DataFrame], create_record: Callable[[Mapping[str, Any]], tuple[bool, str]], update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]], register_plate_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None, verify_collection_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None, complete_handover: Callable[[str, str, int, str, bool], tuple[bool, str]] | None = None, request_old_received: Callable[[str, str, int], tuple[bool, str]] | None = None, list_old_received_approvals: Callable[[], tuple[list[dict[str, Any]], str]] | None = None, decide_old_received_approval: Callable[[str, bool], tuple[bool, str]] | None = None) -> None:
    """Desktop-first RTO page with five sections and the saved-data stepper."""
    st.session_state["_rto_update_callback"] = update_record

    nav_request = st.session_state.pop("_rto_nav_request", None)
    if nav_request in RTO_MAIN_SECTIONS:
        st.session_state["_rto_main_navigation"] = nav_request
    selection_request = st.session_state.pop("_rto_workflow_selection_request", None)
    if selection_request:
        st.session_state["_rto_workflow_selected_id"] = selection_request
    if st.session_state.get("_rto_main_navigation") not in RTO_MAIN_SECTIONS:
        st.session_state["_rto_main_navigation"] = "RTO Overview"

    st.markdown(
        "<div style='padding:16px 20px;border-radius:12px;background:linear-gradient(110deg,#17191f,#343840);border-left:6px solid #e31837;color:#fff;margin-bottom:12px;'>"
        "<div style='font-size:24px;font-weight:900;letter-spacing:.02em;'>SELVA MOTORS – RTO FOLLOW-UP</div>"
        "<div style='color:#e5e7eb;font-size:13px;'>Desktop Registration Management · Month-scoped customer tracking through RC Download</div></div>"
        "<style>"
        "div[data-testid='stRadio'] div[role='radiogroup']{display:flex;flex-wrap:nowrap;gap:8px;align-items:center;width:100%;}"
        "div[data-testid='stRadio'] div[role='radiogroup'] label{border:1px solid #d4d7df;border-radius:8px;padding:7px 13px;background:#fff;font-weight:700;white-space:nowrap;}"
        "div[data-testid='stRadio'] div[role='radiogroup'] label:has(input:checked){border:1px solid #e31837;background:#fff1f3;color:#17191f;}"
        "div[data-testid='stMetric']{background:#fff;border:1px solid #e1e3e8;border-radius:9px;padding:8px 10px;}"
        "</style>",
        unsafe_allow_html=True,
    )

    # One validated per-session snapshot is reused across all five sections.
    try:
        records, snapshot = _get_or_load_records(read_records, force=False)
    except Exception as exc:
        st.error(f"RTO data snapshot unavailable: {type(exc).__name__}: {exc}")
        if _is_rto_admin() and st.button("ADMIN REFRESH RTO DATA", key="rto_page_initial_refresh", type="primary"):
            try:
                _get_or_load_records(read_records, force=True)
                st.rerun()
            except Exception as refresh_exc:
                st.error(f"RTO refresh failed: {type(refresh_exc).__name__}: {refresh_exc}")
        elif not _is_rto_admin():
            st.info("The RTO snapshot needs refresh. Please ask an authorized Admin to refresh it.")
        return

    _render_rto_summary_header(records)
    refresh_cols = st.columns([1, 5])
    if _is_rto_admin():
        if refresh_cols[0].button("ADMIN REFRESH RTO DATA", key="rto_global_snapshot_refresh"):
            try:
                _get_or_load_records(read_records, force=True)
                st.success("RTO customer snapshot refreshed successfully.")
                st.rerun()
            except Exception as exc:
                st.error(f"RTO data refresh failed: {type(exc).__name__}: {exc}")
    else:
        refresh_cols[0].caption("Auto-refresh: 5 minutes")
    refresh_cols[1].caption(f"Snapshot: {snapshot.get('status', 'Fresh')} · Last refreshed: {snapshot.get('fetched_at', 'Not available')}")
    section = st.radio(
        "RTO Main Navigation", list(RTO_MAIN_SECTIONS), horizontal=True,
        key="_rto_main_navigation", label_visibility="collapsed",
    )
    st.divider()

    if section == "RTO Overview":
        _render_rto_overview(records, snapshot)
    elif section == "RTO Workflow":
        _render_rto_workflow_section(
            records, read_records, create_record, update_record,
            register_plate_code, verify_collection_code, complete_handover,
            request_old_received, list_old_received_approvals, decide_old_received_approval,
        )
    elif section == "Monthly Search":
        _render_rto_monthly_search(records, read_records)
    elif section == "Smart RTO":
        _render_smart_rto(records)
    elif section == "RTO Reports":
        render_rto_reports(ensure_worksheet=ensure_worksheet, read_records=read_records, update_record=update_record)
        render_plate_receipt_reports(read_records)

def _unique_rto_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate only identical physical RTO records, never monthly serials alone."""
    seen: set[str] = set()
    output: list[dict[str, Any]] = []
    for record in records:
        identity = record_identity(record)
        if identity in seen:
            continue
        seen.add(identity)
        output.append(dict(record))
    return output


def _pending_plate_arrival_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in _unique_rto_rows(records)
            if _clean(row.get("HSRP Upload")) == "OK"
            and not _is_plate_hmac(row.get("Plate Received"))
            and _clean(row.get("Customer Received")) not in {"Old Received Approval Pending", "Old Received"}]


def _customer_collection_pending_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return every physical RTO row that arrived and is awaiting customer collection.

    A valid stored HMAC is the arrival marker. Customer Received must normalize
    to ``pending`` after trimming/case folding. Deduplicate only a repeated
    representation of the *same physical worksheet row*; never collapse two
    actual rows merely because their month/serial values are repeated.
    """
    selected: list[dict[str, Any]] = []
    seen_physical_rows: set[str] = set()
    for source in records or []:
        if not isinstance(source, Mapping):
            continue
        if not _is_customer_collection_pending(source):
            continue

        row = dict(source)
        # Snapshot-derived records carry the original worksheet row number.
        # When it exists, suppress only duplicate copies of that same row.
        # Without it, preserve each input record rather than risk dropping a
        # genuine customer from the call list.
        source_row = _clean(row.get("_row_number"))
        if source_row:
            physical_identity = f"{_clean(row.get('RTO Entry Month'))}|{_clean(row.get('Bike Sales Number')).casefold()}|{source_row}"
            if physical_identity in seen_physical_rows:
                continue
            seen_physical_rows.add(physical_identity)
        selected.append(row)
    return selected


def build_pending_plate_arrivals_excel(records: list[dict[str, Any]], generated_at: datetime | None = None) -> bytes:
    """Excel report for number plates not yet registered as arrived at Selva Motors."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.page import PageMargins

    generated_at = generated_at or ist_now()
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=APP_TZ)
    else:
        generated_at = generated_at.astimezone(APP_TZ)
    rows = _pending_plate_arrival_records(records)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Pending Plate Arrivals"
    sheet.merge_cells("A1:C1")
    sheet["A1"] = "SELVA MOTORS"
    sheet["A1"].font = Font(name="Aptos Display", size=18, bold=True, color="FFFFFF")
    sheet["A1"].fill = PatternFill("solid", fgColor="E31837")
    sheet["A1"].alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 30
    sheet.merge_cells("A2:C2")
    sheet["A2"] = "PENDING NUMBER PLATES – NOT YET RECEIVED AT SELVA MOTORS"
    sheet["A2"].font = Font(name="Aptos", size=12, bold=True, color="17191F")
    sheet["A2"].alignment = Alignment(horizontal="center")
    sheet.merge_cells("A3:C3")
    sheet["A3"] = f"Report Generated: {generated_at.strftime('%d-%m-%Y %I:%M %p IST')}"
    sheet["A3"].font = Font(name="Aptos", size=9, italic=True, color="555555")
    sheet["A3"].alignment = Alignment(horizontal="center")
    headers = ["Customer Name", "Chassis Number", "Registration Number"]
    for col, header in enumerate(headers, start=1):
        cell = sheet.cell(row=5, column=col, value=header)
        cell.font = Font(name="Aptos", bold=True, color="FFFFFF", size=10)
        cell.fill = PatternFill("solid", fgColor="17191F")
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for row_number, record in enumerate(rows, start=6):
        values = [record.get("Customer Name", ""), record.get("Chassis Number", ""), record.get("Registration Number", "")]
        for col, value in enumerate(values, start=1):
            cell = sheet.cell(row=row_number, column=col, value=str(value or ""))
            cell.font = Font(name="Aptos", size=10, color="17191F")
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = Border(bottom=Side(style="hair", color="D1D5DB"))
    if not rows:
        sheet.merge_cells("A6:C6")
        sheet["A6"] = "No pending number plate arrivals."
        sheet["A6"].alignment = Alignment(horizontal="center")
        sheet["A6"].font = Font(italic=True, color="666666")
    for col, width in {"A": 30, "B": 27, "C": 22}.items():
        sheet.column_dimensions[col].width = width
    sheet.freeze_panes = "A6"
    sheet.auto_filter.ref = f"A5:C{max(5, 5 + len(rows))}"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_margins = PageMargins(left=0.25, right=0.25, top=0.5, bottom=0.5, header=0.2, footer=0.2)
    sheet.print_title_rows = "1:5"
    sheet.print_area = f"A1:C{max(6, 5 + len(rows))}"
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def build_customer_collection_pending_pdf(records: list[dict[str, Any]], generated_at: datetime | None = None) -> bytes:
    """Build the A4 pending-customer calling list from already-filtered RTO rows."""
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage
    from pathlib import Path

    generated_at = generated_at or ist_now()
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=APP_TZ)
    else:
        generated_at = generated_at.astimezone(APP_TZ)
    rows = _customer_collection_pending_records(records)

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=14 * mm,
        leftMargin=14 * mm,
        topMargin=13 * mm,
        bottomMargin=15 * mm,
        title="SELVA MOTORS Number Plate Collection Pending Customer Call List",
        author="SELVA MOTORS",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="SelvaCallListBrand",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=18,
        leading=22,
        textColor=colors.HexColor("#e31837"),
        alignment=1,
        spaceAfter=2 * mm,
    ))
    styles.add(ParagraphStyle(
        name="SelvaCallListTitle",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12,
        leading=16,
        textColor=colors.HexColor("#17191f"),
        alignment=1,
        spaceAfter=3 * mm,
    ))
    styles.add(ParagraphStyle(
        name="SelvaCallListMeta",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#555555"),
        alignment=1,
    ))
    styles.add(ParagraphStyle(
        name="SelvaCallListCell",
        parent=styles["BodyText"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#17191f"),
        wordWrap="CJK",
    ))
    styles.add(ParagraphStyle(
        name="SelvaCallListEmpty",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=15,
        textColor=colors.HexColor("#555555"),
        alignment=1,
    ))

    story = []
    logo_path = Path(__file__).resolve().parent / "assets" / "hero_logo.png"
    if logo_path.is_file():
        try:
            logo = RLImage(str(logo_path), width=36 * mm, height=14 * mm, kind="proportional")
            logo.hAlign = "CENTER"
            story.extend([logo, Spacer(1, 2 * mm)])
        except Exception:
            pass

    story.extend([
        Paragraph("SELVA MOTORS", styles["SelvaCallListBrand"]),
        Paragraph("NUMBER PLATE COLLECTION – PENDING CUSTOMER CALL LIST", styles["SelvaCallListTitle"]),
        Paragraph(
            f"Report Generated: {generated_at.strftime('%d-%m-%Y %I:%M %p IST')} &nbsp; | &nbsp; "
            f"Total Pending Customers: {len(rows)}",
            styles["SelvaCallListMeta"],
        ),
        Spacer(1, 7 * mm),
    ])

    if rows:
        table_data = [[
            Paragraph("<b>S.No</b>", styles["SelvaCallListCell"]),
            Paragraph("<b>Customer Name</b>", styles["SelvaCallListCell"]),
            Paragraph("<b>Registration Number</b>", styles["SelvaCallListCell"]),
            Paragraph("<b>Phone Number</b>", styles["SelvaCallListCell"]),
        ]]
        for serial, record in enumerate(rows, start=1):
            table_data.append([
                Paragraph(str(serial), styles["SelvaCallListCell"]),
                Paragraph(escape(str(record.get("Customer Name", "") or "")), styles["SelvaCallListCell"]),
                Paragraph(escape(str(record.get("Registration Number", "") or "")), styles["SelvaCallListCell"]),
                Paragraph(escape(str(record.get("Phone Number", "") or "")), styles["SelvaCallListCell"]),
            ])
        table = Table(
            table_data,
            colWidths=[12 * mm, 64 * mm, 54 * mm, 52 * mm],
            repeatRows=1,
            hAlign="LEFT",
        )
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#17191f")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 8.5),
            ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#9ca3af")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f4f6")]),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (0, 0), (0, -1), "CENTER"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ]))
        story.append(table)
    else:
        story.append(Paragraph(
            "No customers are currently waiting to collect their number plates.",
            styles["SelvaCallListEmpty"],
        ))

    def footer(canvas, _doc):
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor("#e31837"))
        canvas.setLineWidth(1.7)
        canvas.line(14 * mm, 10 * mm, A4[0] - 14 * mm, 10 * mm)
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#555555"))
        canvas.drawString(14 * mm, 6 * mm, "SELVA MOTORS")
        canvas.drawRightString(A4[0] - 14 * mm, 6 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def _records_from_valid_rto_snapshot() -> tuple[list[dict[str, Any]], Mapping[str, Any]]:
    """Return report rows only from this session's current validated RTO snapshot.

    The Customer Collection PDF is read-only and must not trigger a hidden
    worksheet read or reuse an invalid snapshot. Staff must use the existing
    Refresh Search Data action before generating the report when this fails.
    """
    if st is None:
        raise RuntimeError("Search Data Is Outdated. Please Refresh Search Data.")
    session_state = st.session_state
    snapshot = session_state.get("_rto_snapshot")
    if not _snapshot_is_current(snapshot, session_state):
        if isinstance(snapshot, dict):
            snapshot["valid"] = False
            snapshot["status"] = "Needs Refresh"
            session_state["_rto_snapshot"] = snapshot
        _clear_rto_snapshot_dependents(session_state)
        raise RuntimeError("Search Data Is Outdated. Please Refresh Search Data.")
    frame = snapshot["frame"]
    return _records_from_frame(frame.copy()), dict(snapshot)


def _rto_snapshot_report_token(snapshot: Mapping[str, Any] | None) -> str:
    """Fingerprint a session snapshot so an old PDF cannot outlive its source."""
    if not isinstance(snapshot, Mapping):
        return ""
    frame = snapshot.get("frame")
    return "|".join((
        str(snapshot.get("snapshot_id", "")),
        str(snapshot.get("owner_user_id", "")),
        str(snapshot.get("scope", "")),
        str(snapshot.get("fetched_at", "")),
        str(snapshot.get("updated_at", "")),
        str(id(frame)) if isinstance(frame, pd.DataFrame) else "",
    ))


def render_plate_receipt_reports(read_records: Callable[..., pd.DataFrame]) -> None:
    """Two independent on-click reports; sheet reads occur only on explicit actions."""
    st.divider()
    st.subheader("Number Plate Receipt Reports")
    st.caption("The Excel report uses its explicit refresh action. The Customer Collection PDF uses the current valid RTO snapshot; refresh search data first if it is outdated.")
    c1, c2 = st.columns(2)
    if c1.button("PENDING NUMBER PLATES – EXCEL", key="rto_pending_arrivals_excel_generate"):
        try:
            records, _snapshot = _get_or_load_records(read_records, force=False)
            st.session_state["_rto_pending_arrivals_excel"] = build_pending_plate_arrivals_excel(records)
            st.session_state["_rto_pending_arrivals_excel_name"] = f"SELVA_MOTORS_Pending_Number_Plates_{ist_now().strftime('%Y%m%d_%H%M')}.xlsx"
            st.success("Pending number plates Excel report generated.")
        except Exception as exc:
            st.error(f"Excel report generation failed: {type(exc).__name__}: {exc}")
    if c2.button("PENDING CUSTOMER CALL LIST – PDF", key="rto_pending_collection_pdf_generate"):
        # Remove any previous download first: a failed/invalid snapshot must never
        # leave an older PDF available as though it reflected current RTO data.
        st.session_state.pop("_rto_pending_collection_pdf", None)
        st.session_state.pop("_rto_pending_collection_pdf_name", None)
        st.session_state.pop("_rto_pending_collection_pdf_snapshot_token", None)
        try:
            records, report_snapshot = _records_from_valid_rto_snapshot()
            report_time = ist_now()
            report_rows = _customer_collection_pending_records(records)
            st.session_state["_rto_pending_collection_pdf"] = build_customer_collection_pending_pdf(
                report_rows, generated_at=report_time
            )
            st.session_state["_rto_pending_collection_pdf_name"] = (
                f"SELVA_MOTORS_Number_Plate_Pending_Customer_Call_List_{report_time.strftime('%Y%m%d_%H%M')}.pdf"
            )
            st.session_state["_rto_pending_collection_pdf_snapshot_token"] = _rto_snapshot_report_token(report_snapshot)
            if report_rows:
                st.success("Pending Customer Call List PDF generated successfully.")
            else:
                st.info("No customers are currently waiting to collect their number plates.")
        except RuntimeError as exc:
            st.error(str(exc))
        except Exception as exc:
            st.error(f"PDF report generation failed: {type(exc).__name__}. Please refresh search data and try again.")
    if st.session_state.get("_rto_pending_arrivals_excel"):
        st.download_button("DOWNLOAD PENDING NUMBER PLATES EXCEL", data=st.session_state["_rto_pending_arrivals_excel"],
                           file_name=st.session_state.get("_rto_pending_arrivals_excel_name", "SELVA_MOTORS_Pending_Number_Plates.xlsx"),
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="rto_pending_arrivals_excel_download")
    if st.session_state.get("_rto_pending_collection_pdf"):
        current_snapshot = st.session_state.get("_rto_snapshot") or {}
        stored_token = st.session_state.get("_rto_pending_collection_pdf_snapshot_token", "")
        current_token = _rto_snapshot_report_token(current_snapshot)
        if (not _snapshot_is_current(current_snapshot, st.session_state)
                or not stored_token or stored_token != current_token):
            st.session_state.pop("_rto_pending_collection_pdf", None)
            st.session_state.pop("_rto_pending_collection_pdf_name", None)
            st.session_state.pop("_rto_pending_collection_pdf_snapshot_token", None)
            st.info("Search Data Is Outdated. Please Refresh Search Data, then generate the call list again.")
        else:
            st.download_button("DOWNLOAD PENDING CUSTOMER CALL LIST PDF", data=st.session_state["_rto_pending_collection_pdf"],
                               file_name=st.session_state.get("_rto_pending_collection_pdf_name", "SELVA_MOTORS_Number_Plate_Pending_Customer_Call_List.pdf"),
                               mime="application/pdf", key="rto_pending_collection_pdf_download")


def render_rto_old_received_admin_approvals(
    list_approvals: Callable[[], tuple[list[dict[str, Any]], str]] | None,
    decide_approval: Callable[[str, bool], tuple[bool, str]] | None,
) -> None:
    """Admin-only approval UI backed by the dedicated persistent Google Sheets queue."""
    role = str(st.session_state.get("role", "")).strip().casefold()
    access = st.session_state.get("_employee_access", {}) or {}
    authorized_admin = role in {"admin", "super admin"} or bool(access.get("is_admin"))
    if not authorized_admin:
        return
    st.divider()
    st.subheader("Admin – Old Received Approval Requests")
    st.caption("Historical number-plate receipts use a separate persistent approval queue. No verification code or HMAC is required.")
    if list_approvals is None or decide_approval is None:
        st.info("Admin approval workflow is not connected.")
        return
    if st.button("REFRESH OLD RECEIVED APPROVAL QUEUE", key="rto_load_old_received_approvals"):
        requests, error = list_approvals()
        if error:
            st.error(error)
            st.session_state.pop("_rto_old_received_approvals", None)
        else:
            st.session_state["_rto_old_received_approvals"] = requests
    pending = st.session_state.get("_rto_old_received_approvals")
    if pending is None:
        st.caption("Click Refresh to explicitly load persisted requests from Google Sheets.")
        return
    if not pending:
        st.success("No pending old-received approval requests.")
        return
    for item in pending:
        label = (
            f"{item.get('entry_month')} · Bike Sales Number {item.get('bike_sales_number')} "
            f"· {item.get('customer_name') or 'Customer name unavailable'}"
        )
        with st.expander(label):
            left, right = st.columns(2)
            left.write(f"**Customer Name:** {item.get('customer_name') or '—'}")
            left.write(f"**Phone Number:** {item.get('phone_number') or '—'}")
            left.write(f"**Registration Number:** {item.get('registration_number') or '—'}")
            left.write(f"**Chassis Number:** {item.get('chassis_number') or '—'}")
            right.write(f"**Bike Sales Number:** {item.get('bike_sales_number') or '—'}")
            right.write(f"**RTO Entry Month:** {item.get('entry_month') or '—'}")
            right.write(f"**Request Date:** {item.get('date') or '—'}")
            right.write(f"**Requested By:** {item.get('requester_user_id') or '—'}")
            right.write(f"**Request Status:** {item.get('request_status') or 'Pending'}")
            approve_col, reject_col = st.columns(2)
            request_id = str(item.get("request_id") or "")
            if approve_col.button("APPROVE", key=f"rto_old_approve_{request_id}", type="primary"):
                ok, message = decide_approval(request_id, True)
                if ok:
                    st.success("Old Number Plate Receipt Approved Successfully")
                    st.session_state.pop("_rto_old_received_approvals", None)
                    st.rerun()
                else:
                    st.error(message)
            if reject_col.button("REJECT", key=f"rto_old_reject_{request_id}"):
                ok, message = decide_approval(request_id, False)
                if ok:
                    st.success("Old Number Plate Receipt Request Rejected")
                    st.session_state.pop("_rto_old_received_approvals", None)
                    st.rerun()
                else:
                    st.error(message)


def render_rto_reports(*, ensure_worksheet: Callable[[], tuple[bool, str]], read_records: Callable[..., pd.DataFrame], update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]]) -> None:
    """Existing Reports-page RTO section. No RTO read until Generate Report."""
    st.subheader("RTO Reports")
    st.caption("Dashboard, month filters, aging and PDF use one per-session A:M snapshot; month grouping uses RTO Entry Month and aging uses RTO Record Date.")
    st.session_state["_rto_update_callback"] = update_record
    c1, c2 = st.columns([2, 3])
    category = c1.selectbox("RTO Report Category", REPORT_CATEGORIES, key="rto_smart_report_category")
    search = c2.text_input("Optional customer search", key="rto_smart_report_search")
    report_month = report_year = None
    if category == "Month-wise RTO Report":
        month_col, year_col = st.columns(2)
        report_month_name = month_col.selectbox("Report Month", [calendar.month_name[m] for m in range(1, 13)], index=ist_now().month - 1, key="rto_month_report_month")
        years = month_year_options(None)
        report_year = year_col.selectbox("Report Year", years, index=years.index(ist_now().year) if ist_now().year in years else 0, key="rto_month_report_year")
        report_month = list(calendar.month_name).index(report_month_name)
    generate = st.button("Generate Report", key="rto_smart_generate_report", type="primary")
    if generate:
        st.session_state.pop("_rto_report_selected_id", None)
        try:
            records, snapshot = _get_or_load_records(read_records, force=False)
            if category == "Month-wise RTO Report":
                period_records = monthly_records(records, int(report_year), int(report_month))
                period_records = add_month_display_serials(period_records)
                selected = [enrich_record(r) for r in period_records]
                category_label = f"Month-wise RTO Report · {month_name(int(report_month))} {int(report_year)}"
            else:
                period_records = records
                selected = _select_report_records(records, category)
                category_label = category
            if _clean(search):
                selected = filter_records_by_matching_identity(selected, _find_matches(records, search))
            st.session_state["_rto_generated_report"] = {
                "category": category_label,
                "search": search,
                "month": report_month,
                "year": report_year,
                "records": selected,
                "all_records": records,
                "summary_records": period_records,
                "generated_at": ist_now().isoformat(),
                "snapshot_fetched_at": snapshot.get("fetched_at", ""),
            }
        except Exception as exc:
            st.error(f"RTO report generation failed: {type(exc).__name__}: {exc}")
            st.session_state.pop("_rto_generated_report", None)
    generated = st.session_state.get("_rto_generated_report")
    if generated:
        report_records = generated["records"]
        all_records = generated["all_records"]
        st.caption(f"Generated: {generated['generated_at']} · Snapshot: {generated.get('snapshot_fetched_at')}")
        st.write(f"**{generated['category']}** · {len(report_records)} customers")
        today = ist_now().date()
        enriched = [enrich_record(r, today=today) for r in report_records]
        if enriched:
            if generated["category"] == "Follow-up Aging Report":
                for group in AGING_GROUPS:
                    group_rows = [row for row in enriched if row.get("Aging Group") == group]
                    with st.expander(f"{group} · {len(group_rows)} customers", expanded=(group == "Date Unavailable")):
                        if group_rows:
                            st.dataframe(pd.DataFrame(group_rows), use_container_width=True, hide_index=True)
                        else:
                            st.caption("No customers in this aging group.")
            else:
                st.dataframe(pd.DataFrame(enriched), use_container_width=True, hide_index=True)
            if generated["category"] == "Duplicate Records":
                all_groups = duplicate_records(all_records)
                st.markdown("**Duplicate identifier groups**")
                st.dataframe(pd.DataFrame([{
                    "Duplicate Field": group["Field"],
                    "Matched Value": group["Matched Value"],
                    "Bike Sales Numbers": ", ".join(group["Bike Sales Numbers"]),
                } for group in all_groups]), use_container_width=True, hide_index=True)
            for idx, record in enumerate(report_records):
                if st.button(f"Open in RTO Workflow · {_record_label(record)}", key=f"rto_report_continue_{idx}_{record['Bike Sales Number']}"):
                    _rto_request_workflow(record_identity(record))
                    st.rerun()
        else:
            st.info("No records match this report category.")
        try:
            generated_at = datetime.fromisoformat(generated["generated_at"]).astimezone(APP_TZ)
            pdf_bytes = build_rto_pdf(report_records, generated["category"], generated.get("summary_records", all_records), generated_at=generated_at)
            filename = re.sub(r"[^A-Za-z0-9_-]+", "_", generated["category"]).strip("_") or "RTO_Report"
            st.download_button(
                "Download PDF Report", data=pdf_bytes,
                file_name=f"SELVA_MOTORS_RTO_{filename}_{generated_at.strftime('%Y%m%d_%H%M')}.pdf",
                mime="application/pdf", key="rto_smart_report_pdf",
            )
        except Exception as exc:
            st.error(f"RTO PDF generation failed: {type(exc).__name__}: {exc}")

