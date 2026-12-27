"""SELVA MOTORS Smart RTO management, session-snapshot reports and PDF output.

RTO customer data lives only in the dedicated Google Sheets worksheet. Derived
stages, pending tasks, ages, priorities and duplicate groups are calculated in
memory and never stored as extra sheet columns.
"""
from __future__ import annotations

from datetime import date, datetime
from html import escape as html_escape
import calendar
from io import BytesIO
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo
import re
import uuid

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
    partial_allowed = search_type == "Customer Name" or (search_type == "Chassis Number" and allow_partial_chassis)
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


def render_record_editor(
    record: Mapping[str, Any], *,
    update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]],
    key_prefix: str,
    register_plate_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None,
    verify_collection_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None,
    complete_handover: Callable[[str, str, int, str, bool], tuple[bool, str]] | None = None,
    request_old_received: Callable[[str, str, int], tuple[bool, str]] | None = None,
) -> None:
    """Edit a selected RTO customer and operate the secure code/receipt workflow."""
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
    record_token = re.sub(r"[^A-Za-z0-9_-]+", "_", record_identity(record))
    identity = record_identity(record)
    _render_customer_history(record)
    pending = pending_fields(record)
    st.info(f"Continue Next Pending Step: **{next_pending_step(record)}**")
    if is_completed(record):
        st.success("RTO Registration Completed · Customer Receipt Confirmed · RC Download OK")
    else:
        st.warning("Pending: " + (", ".join(pending) if pending else "—"))

    raw_plate_value = _clean(record.get("Plate Received"))
    plate_code_registered = is_stored_code_hmac(raw_plate_value)
    plate_display = "Code Registered" if plate_code_registered else "Not Yet Received"
    customer_received = _clean(record.get("Customer Received"))
    app_status = _clean(record.get("Application Status"))
    hsrp_status = _clean(record.get("HSRP Upload"))
    registration = _clean(record.get("Registration Number"))
    app_ready = hsrp_status == "OK" and (plate_code_registered or customer_received == "Old Received")
    rc_ready = can_unlock_rc(record)

    st.markdown("#### Existing Customer Details and Editable Fields")
    detail_cols = st.columns(5)
    for col, label, value in zip(
        detail_cols,
        ("Bike Sales Number", "Customer Name", "Phone Number", "Registration Number", "Chassis Number"),
        (record_id, _clean(record.get("Customer Name")), _clean(record.get("Phone Number")), registration, _clean(record.get("Chassis Number"))),
    ):
        col.caption(label)
        col.write(value or "—")

    existing_registration = registration
    registration_disabled = bool(existing_registration) and not _can_correct_registration()
    with st.form(f"{key_prefix}_edit_{record_token}"):
        c1, c2 = st.columns(2)
        name = c1.text_input("Customer Name", value=_clean(record.get("Customer Name")), key=f"{key_prefix}_name_{record_token}")
        phone = c2.text_input("Phone Number", value=_clean(record.get("Phone Number")), key=f"{key_prefix}_phone_{record_token}")
        chassis = st.text_input("Chassis Number", value=_clean(record.get("Chassis Number")), key=f"{key_prefix}_chassis_{record_token}")
        application_number = st.text_input("VAHAN Application Number", value=_clean(record.get("VAHAN Application Number")), key=f"{key_prefix}_appno_{record_token}")
        registration_number = st.text_input(
            "Registration Number", value=existing_registration, disabled=registration_disabled,
            placeholder="Enter when received from VAHAN / RTO", key=f"{key_prefix}_regno_{record_token}",
        )
        s1, s2, s3 = st.columns(3)
        hsrp_choice = s1.selectbox("HSRP Upload", HSRP_OPTIONS,
            index=(HSRP_OPTIONS.index(hsrp_status) if hsrp_status in HSRP_OPTIONS else 0), key=f"{key_prefix}_hsrp_{record_token}")
        app_index = APPLICATION_OPTIONS.index(app_status) if app_status in APPLICATION_OPTIONS else None
        app_choice = s2.selectbox("Application Status", APPLICATION_OPTIONS, index=app_index,
            placeholder="Select after a secure number code is registered", disabled=not app_ready,
            key=f"{key_prefix}_appstatus_{record_token}")
        rc_status = _clean(record.get("RC Download")) or "Pending"
        rc_choice = s3.selectbox("RC Download", RC_OPTIONS, index=(RC_OPTIONS.index(rc_status) if rc_status in RC_OPTIONS else 0),
            disabled=not rc_ready, key=f"{key_prefix}_rc_{record_token}")
        if not app_ready:
            st.caption("Application Status is locked until HSRP Upload = OK and a secure number verification code is registered.")
        if not rc_ready:
            st.caption("RC Download is locked until HSRP, secure code registration, Application Status and customer receipt are complete.")
        saved = st.form_submit_button("UPDATE SAME CUSTOMER RECORD", type="primary", use_container_width=True)
    if saved:
        changes: dict[str, str] = {}
        for column, value in {
            "Customer Name": name, "Phone Number": phone, "Chassis Number": chassis,
            "VAHAN Application Number": application_number, "Registration Number": registration_number,
        }.items():
            clean_value = _clean(value)
            if clean_value and clean_value != _clean(record.get(column)):
                changes[column] = clean_value
        if hsrp_choice != hsrp_status:
            changes["HSRP Upload"] = hsrp_choice
        if app_ready and app_choice is not None and app_choice != app_status:
            changes["Application Status"] = app_choice
        if rc_ready and rc_choice != rc_status:
            changes["RC Download"] = rc_choice
        if not changes:
            st.info("No changes detected. Secure code and receipt statuses use their dedicated workflows below.")
        else:
            ok, message = update_record(record_id, entry_month, int(row_number), changes)
            if ok:
                st.session_state.pop("_rto_generated_report", None)
                st.session_state.pop(f"_rto_collection_verified_{record_token}", None)
                st.success(message)
                st.rerun()
            else:
                st.error(f"Update failed: {message}")

    # 1. Historical old-received exception is a separate, code-free workflow.
    # Checking the box immediately hides every verification-code field so staff
    # cannot accidentally enter a code for this exception.
    st.divider()
    st.markdown("#### 1. Customer Already Received – Admin Approval")
    old_received_checkbox_key = f"{key_prefix}_old_received_checkbox_{record_token}"
    old_received_mode = False
    if customer_received == "Old Received Approval Pending":
        st.warning("Old Received Approval Pending. No verification code is required for this exception.")
    elif customer_received == "Old Received":
        st.success("Old Number Plate Receipt Approved. No verification code or new acknowledgement is required.")
    elif customer_received == "Received":
        st.info("Customer collection is already recorded as Received.")
    elif request_old_received is not None:
        old_received_mode = st.checkbox(
            "Customer Already Received Number Plate",
            key=old_received_checkbox_key,
        )
        if old_received_mode:
            st.info(
                "This is a separate historical receipt exception. No verification code, "
                "HMAC verification or new acknowledgement form is required. Admin approval is mandatory."
            )
            if st.button(
                "Send Admin Approval Request",
                key=f"{key_prefix}_send_old_received_approval_{record_token}",
                type="primary",
            ):
                ok, message = request_old_received(record_id, entry_month, int(row_number))
                if ok:
                    customer_received = "Old Received Approval Pending"
                    st.success("Old Received Approval Request Submitted Successfully")
                else:
                    st.error(message)
    else:
        st.info("Old Received Admin approval is not connected. Contact Admin.")

    # Normal number-plate arrival and collection remain unchanged. They are not
    # rendered at all while staff has selected the historical exception.
    if not old_received_mode and customer_received not in {
        "Old Received Approval Pending", "Old Received", "Received"
    }:
        # 2. Number plate arrived: enter the same 12-character code twice.
        st.divider()
        st.markdown("#### 2. Number Plate Arrived – Enter Code Twice")
        st.write(f"**Plate Received:** {plate_display}  |  **Customer Received:** {customer_received or 'Not Started'}")
        if plate_code_registered:
            st.success("A secure verification code is already registered. The original code is never displayed or recoverable.")
        elif hsrp_status != "OK":
            st.info("Complete HSRP Upload = OK before registering the number verification code.")
        elif register_plate_code is None:
            st.error("Secure number-code registration is not connected. Contact Admin.")
        else:
            with st.form(f"{key_prefix}_register_code_form_{record_token}", clear_on_submit=True):
                code_first = st.text_input("Enter Number Verification Code", type="password", key=f"{key_prefix}_code_first_{record_token}")
                code_again = st.text_input("Re-enter Number Verification Code", type="password", key=f"{key_prefix}_code_again_{record_token}")
                save_code = st.form_submit_button("REGISTER NUMBER VERIFICATION CODE", type="primary")
            if save_code:
                normalized_first = normalize_verification_code(code_first)
                normalized_again = normalize_verification_code(code_again)
                if not is_valid_verification_code(code_first) or not is_valid_verification_code(code_again):
                    st.error(f"Invalid Verification Code Format. Use exactly 2 English letters + 10 digits. Example: {FORMAT_EXAMPLE}")
                elif normalized_first != normalized_again:
                    st.error("Verification Codes Do Not Match")
                else:
                    try:
                        hmac_secret = load_hmac_secret()
                        fingerprint = calculate_code_hmac(normalized_first, hmac_secret)
                        ok, message = register_plate_code(record_id, entry_month, int(row_number), fingerprint)
                        if ok:
                            plate_code_registered = True
                            customer_received = "Pending"
                            st.success(f"Number Plate Received Successfully. Share this one-time code with the customer: {normalized_first}")
                            fingerprint = ""
                            normalized_first = ""
                            normalized_again = ""
                        else:
                            st.error(message)
                    except (RTOHMACConfigurationError, ValueError) as exc:
                        st.error(str(exc))
                    except Exception:
                        st.error("Secure code registration failed. No success was recorded. Contact Admin.")
                code_first = ""
                code_again = ""

        # 3. Customer collection: one code entry, constant-time HMAC verification.
        st.divider()
        st.markdown("#### 3. Customer Number Plate Collection – Verify Code")
        verify_key = f"_rto_collection_verified_{record_token}"
        verified_state = st.session_state.get(verify_key) or {}
        verified_state_matches = verified_state.get("identity") == identity and bool(verified_state.get("candidate_hmac"))
        if not plate_code_registered:
            st.info("No secure verification code is registered for this customer. Use the separate Admin-approved historical receipt exception only when applicable.")
        elif hsrp_status != "OK" or app_status not in {"Submitted", "Data Already Submitted"}:
            st.info("Customer collection is available after HSRP Upload and Application Status are completed.")
        elif verify_collection_code is None or complete_handover is None:
            st.error("Secure collection verification is not connected. Contact Admin.")
        else:
            with st.form(f"{key_prefix}_verify_collection_form_{record_token}", clear_on_submit=True):
                customer_code = st.text_input("Enter Number Verification Code", type="password", key=f"{key_prefix}_customer_code_{record_token}")
                verify_clicked = st.form_submit_button("VERIFY CUSTOMER CODE", type="primary")
            if verify_clicked:
                normalized_code = normalize_verification_code(customer_code)
                if not is_valid_verification_code(customer_code):
                    st.session_state.pop(verify_key, None)
                    st.error(f"Invalid Verification Code Format. Example: {FORMAT_EXAMPLE}")
                else:
                    try:
                        candidate_hmac = calculate_code_hmac(normalized_code, load_hmac_secret())
                        ok, message = verify_collection_code(record_id, entry_month, int(row_number), candidate_hmac)
                        if ok:
                            st.session_state[verify_key] = {"identity": identity, "candidate_hmac": candidate_hmac}
                            verified_state = st.session_state[verify_key]
                            verified_state_matches = True
                            st.success("Number Verification Code Verified Successfully")
                        else:
                            st.session_state.pop(verify_key, None)
                            verified_state_matches = False
                            st.error("Invalid Number Verification Code" if "Invalid Number Verification Code" in message else message)
                        normalized_code = ""
                    except RTOHMACConfigurationError as exc:
                        st.error(str(exc))
                    except Exception:
                        st.error("Number verification could not be completed. Contact Admin.")

            if verified_state_matches:
                st.success("Number Verification Code Verified Successfully")
                st.warning("Confirm the customer has physically received the number plate before completing handover.")
                confirmed = st.checkbox(
                    "Confirm Customer Has Received the Number Plate",
                    key=f"{key_prefix}_physical_handover_confirm_{record_token}",
                )
                if st.button("CONFIRM HANDOVER & GENERATE ACKNOWLEDGEMENT", type="primary",
                             disabled=not confirmed, key=f"{key_prefix}_complete_handover_{record_token}"):
                    try:
                        pdf_bytes = build_customer_acknowledgement_pdf(record)
                        candidate = str(verified_state.get("candidate_hmac") or "")
                        ok, message = complete_handover(record_id, entry_month, int(row_number), candidate, True)
                        if ok:
                            st.session_state.pop(verify_key, None)
                            st.session_state.pop(f"{key_prefix}_physical_handover_confirm_{record_token}", None)
                            st.session_state[f"_rto_handover_pdf_{record_token}"] = {
                                "identity": identity, "pdf": pdf_bytes,
                            }
                            customer_received = "Received"
                            st.success("Customer Number Plate Handover Completed")
                        else:
                            st.error(f"Customer handover was not saved. Google Sheets did not confirm the update: {message}")
                    except Exception as exc:
                        st.error(f"Acknowledgement could not be generated or handover failed: {exc}")

        ack_state = st.session_state.get(f"_rto_handover_pdf_{record_token}") or {}
        if ack_state.get("identity") == identity and ack_state.get("pdf"):
            st.download_button(
                "DOWNLOAD CUSTOMER RECEIVED ACKNOWLEDGEMENT PDF",
                data=ack_state["pdf"],
                file_name=f"SELVA_MOTORS_Number_Plate_Receipt_{record_id}_{entry_month}.pdf",
                mime="application/pdf", key=f"{key_prefix}_ack_pdf_download_{record_token}",
            )

    # 4. RC Download continues using the existing workflow, with the new receipt states.
    if rc_ready or customer_received in {"Received", "Old Received"}:
        st.success("RC Download Enabled" if rc_ready else "RC Download remains locked until the other RTO steps are completed.")
    else:
        st.warning("RC Download Locked – Complete the secure code, application and customer receipt steps first.")

    if parse_record_date(record.get("RTO Record Date")) is None and _can_correct_date():
        with st.expander("Admin – Correct missing original RTO Record Date"):
            st.warning("Only enter a date when you can confirm it is the customer's original RTO record creation date. This is a manual correction, not a verified system date.")
            corrected_date = st.date_input("Original RTO Record Date", value=None, key=f"{key_prefix}_record_date_{record_token}")
            confirmed_date = st.checkbox("I confirm this is the original RTO record date", key=f"{key_prefix}_record_date_confirm_{record_token}")
            if st.button("SAVE CONFIRMED ORIGINAL DATE", key=f"{key_prefix}_record_date_save_{record_token}", disabled=not confirmed_date or corrected_date is None):
                ok, message = update_record(record_id, entry_month, int(row_number), {"RTO Record Date": corrected_date.isoformat()})
                if ok:
                    st.session_state.pop("_rto_generated_report", None)
                    st.success(message)
                    st.rerun()
                else:
                    st.error(message)


# ---------------------------------------------------------------------------
# Sequential RTO customer stepper. Progress is derived exclusively from the
# selected physical worksheet row in the validated RTO A:M snapshot.
# ---------------------------------------------------------------------------
RTO_STEP_LABELS = [
    "RTO Customer Entry",
    "VAHAN Application",
    "HSRP Upload",
    "Number Plate Received at SELVA MOTORS",
    "Application Status",
    "Customer Received Number Plate",
    "RC Download",
]


def rto_step_facts(record: Mapping[str, Any]) -> list[bool]:
    """Return raw saved-data completion facts for the seven visible RTO steps.

    Step 1 follows the existing initial-details rule (name, phone, chassis).
    Step 2 includes the VAHAN application and registration identity. Step 4
    accepts only an existing valid HMAC or the separately admin-approved
    Old Received exception. Approval-pending is deliberately not complete.
    """
    customer_received = _norm(record.get("Customer Received"))
    application_status = _clean(record.get("Application Status"))
    hsrp_ok = _norm(record.get("HSRP Upload")) == "ok"
    plate_registered = _is_plate_hmac(record.get("Plate Received"))
    try:
        from rto_handover import can_unlock_rc
        rc_allowed = can_unlock_rc(record)
    except Exception:
        rc_allowed = False
    return [
        all(_clean(record.get(field)) for field in ("Customer Name", "Phone Number", "Chassis Number")),
        bool(_clean(record.get("VAHAN Application Number"))) and bool(_clean(record.get("Registration Number"))),
        hsrp_ok,
        plate_registered or customer_received == "old received",
        application_status in APPLICATION_OPTIONS,
        customer_received in {"received", "old received"},
        _norm(record.get("RC Download")) == "ok" and rc_allowed,
    ]


def rto_sequential_step_state(record: Mapping[str, Any]) -> dict[str, Any]:
    """Cumulative server-derived completion, first unlocked step and locks."""
    facts = rto_step_facts(record)
    completed: list[bool] = []
    prior_ok = True
    for fact in facts:
        is_done = bool(prior_ok and fact)
        completed.append(is_done)
        prior_ok = is_done
    first_incomplete = next((index + 1 for index, done in enumerate(completed) if not done), 8)
    locked = [index + 1 > first_incomplete for index in range(len(facts))]
    # A saved "No Vehicle Data" status can move the customer to collection
    # follow-up, but the pre-existing RC gate still forbids RC completion until
    # the application status qualifies. Keep Step 7 visibly locked in that case.
    rc_blocked_by_business_rule = False
    if first_incomplete == 7:
        try:
            from rto_handover import can_unlock_rc
            rc_blocked_by_business_rule = not can_unlock_rc(record)
        except Exception:
            rc_blocked_by_business_rule = True
        if rc_blocked_by_business_rule:
            locked[6] = True
    return {
        "facts": facts,
        "completed": completed,
        "first_incomplete": first_incomplete,
        "locked": locked,
        "rc_blocked_by_business_rule": rc_blocked_by_business_rule,
        "all_completed": first_incomplete == 8,
    }


def _can_edit_completed_rto_step() -> bool:
    if st is None:
        return False
    role = _norm(st.session_state.get("role"))
    access = st.session_state.get("_employee_access", {}) or {}
    permissions = set(access.get("permissions", []) or [])
    return role in {"admin", "manager", "super admin"} or "rto_step_edit" in permissions


def _rto_stepper_refresh_after_write(
    read_records: Callable[..., pd.DataFrame], identity: str, *, flash_message: str,
) -> None:
    """Refresh the A:M source after a confirmed write before unlocking a step."""
    try:
        # Keep the active customer's entry point across the deliberate source
        # refresh. The snapshot helper clears stale search state by design; we
        # restore only this exact physical row after it is found in the new A:M
        # snapshot, never an old cached record or a month/serial-only match.
        old_search_context = dict(st.session_state.get("_rto_search_context") or {})
        old_search_match_types = dict(st.session_state.get("_rto_search_match_types") or {})
        old_search_open_id = st.session_state.get("_rto_quick_search_open_id")
        refreshed_records, _snapshot = _get_or_load_records(read_records, force=True)
        refreshed = next((row for row in refreshed_records if record_identity(row) == identity), None)
        if refreshed is None:
            raise RuntimeError("The saved customer row was not returned by the refreshed RTO snapshot.")
        progress = rto_sequential_step_state(refreshed)
        st.session_state["_rto_stepper_customer_identity"] = identity
        st.session_state["_rto_stepper_snapshot_id"] = _clean(_snapshot.get("snapshot_id"))
        st.session_state["_rto_stepper_active_step"] = min(progress["first_incomplete"], 7)
        st.session_state["_rto_stepper_flash"] = {"identity": identity, "message": flash_message}
        st.session_state["_rto_stepper_edit_mode"] = None
        if old_search_context and _clean(old_search_context.get("entry_month")) == _clean(refreshed.get("RTO Entry Month")):
            st.session_state["_rto_search_context"] = old_search_context
            st.session_state["_rto_search_result_ids"] = [identity]
            if identity in old_search_match_types:
                st.session_state["_rto_search_match_types"] = {identity: old_search_match_types[identity]}
            else:
                st.session_state["_rto_search_match_types"] = {identity: "Saved customer"}
            st.session_state["_rto_quick_search_open_id"] = identity
            st.session_state["rto_quick_search_selected_id"] = identity
        elif old_search_open_id == identity:
            st.session_state["_rto_quick_search_open_id"] = identity
        st.rerun()
    except Exception as exc:
        st.error(
            "The save was confirmed, but the customer snapshot could not be refreshed. "
            "No later step has been unlocked. Click Refresh Search Data and reopen this customer. "
            f"Details: {type(exc).__name__}: {exc}"
        )


def _rto_stepper_save_changes(
    *, record: Mapping[str, Any], changes: Mapping[str, Any], update_record: Callable[..., tuple[bool, str]],
    read_records: Callable[..., pd.DataFrame], identity: str, success_message: str,
) -> None:
    record_id = _clean(record.get("Bike Sales Number"))
    entry_month = _clean(record.get("RTO Entry Month"))
    row_number = record.get("_row_number")
    if not record_id or not parse_entry_month(entry_month) or row_number is None:
        st.error("Customer identity is incomplete. Search the customer again; no update was attempted.")
        return
    ok, message = update_record(record_id, entry_month, int(row_number), dict(changes))
    if not ok:
        st.error(f"Save failed. The next RTO step remains locked: {message}")
        return
    _rto_stepper_refresh_after_write(read_records, record_identity(record), flash_message=success_message or message)


def _rto_step_read_only(record: Mapping[str, Any], step: int, key_prefix: str, record_token: str) -> None:
    """Show saved values for completed steps without exposing HMAC secrets."""
    fields_by_step = {
        1: ("Bike Sales Number", "RTO Entry Month", "Customer Name", "Phone Number", "Chassis Number"),
        2: ("VAHAN Application Number", "Registration Number"),
        3: ("HSRP Upload",),
        5: ("Application Status",),
        6: ("Customer Received",),
        7: ("RC Download",),
    }
    if step == 4:
        st.success(
            "Number plate arrival is recorded using a valid secure HMAC."
            if _is_plate_hmac(record.get("Plate Received"))
            else "Historical Old Received exception was approved by Admin."
        )
        st.caption("The original verification code and stored HMAC are never displayed.")
    else:
        cols = st.columns(2)
        fields = fields_by_step.get(step, ())
        for index, field in enumerate(fields):
            cols[index % 2].write(f"**{field}:** {_clean(record.get(field)) or '—'}")
    if step == 6:
        identity = record_identity(record)
        token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
        ack = st.session_state.get(f"_rto_handover_pdf_{token}") or {}
        if ack.get("identity") == identity and ack.get("pdf"):
            st.download_button(
                "DOWNLOAD CUSTOMER RECEIVED ACKNOWLEDGEMENT PDF",
                data=ack["pdf"],
                file_name=f"SELVA_MOTORS_Number_Plate_Receipt_{_clean(record.get('Bike Sales Number'))}_{_clean(record.get('RTO Entry Month'))}.pdf",
                mime="application/pdf", key=f"{key_prefix}_readonly_ack_{record_token}",
            )


def _render_rto_step_form(
    record: Mapping[str, Any], step: int, *, update_record: Callable[..., tuple[bool, str]],
    read_records: Callable[..., pd.DataFrame], register_plate_code: Callable[..., tuple[bool, str]] | None,
    verify_collection_code: Callable[..., tuple[bool, str]] | None,
    complete_handover: Callable[..., tuple[bool, str]] | None,
    request_old_received: Callable[..., tuple[bool, str]] | None,
    key_prefix: str, record_token: str, identity: str,
) -> None:
    """Render exactly one unlocked/editable workflow step."""
    record_id = _clean(record.get("Bike Sales Number"))
    entry_month = _clean(record.get("RTO Entry Month"))
    row_number = record.get("_row_number")
    customer_received = _clean(record.get("Customer Received"))
    hsrp_status = _clean(record.get("HSRP Upload"))
    app_status = _clean(record.get("Application Status"))
    registration = _clean(record.get("Registration Number"))
    record_token = record_token or "customer"
    if not record_id or not parse_entry_month(entry_month) or row_number is None:
        st.error("Selected RTO row identity is incomplete. Refresh Search Data and reopen the customer; no workflow action is allowed.")
        return

    if step == 1:
        st.markdown("#### Step 1 · RTO Customer Entry")
        st.caption("Complete the saved customer and vehicle identity details.")
        with st.form(f"{key_prefix}_step1_form_{record_token}"):
            col1, col2 = st.columns(2)
            name = col1.text_input("Customer Name", value=_clean(record.get("Customer Name")), key=f"{key_prefix}_s1_name_{record_token}")
            phone = col2.text_input("Phone Number", value=_clean(record.get("Phone Number")), key=f"{key_prefix}_s1_phone_{record_token}")
            chassis = st.text_input("Chassis Number", value=_clean(record.get("Chassis Number")), key=f"{key_prefix}_s1_chassis_{record_token}")
            submitted = st.form_submit_button("SAVE RTO CUSTOMER ENTRY", type="primary", use_container_width=True)
        if submitted:
            missing = [label for label, value in (("Customer Name", name), ("Phone Number", phone), ("Chassis Number", chassis)) if not _clean(value)]
            if missing:
                st.error("Complete the mandatory fields: " + ", ".join(missing))
            else:
                changes = {field: value.strip() for field, value in {
                    "Customer Name": name, "Phone Number": phone, "Chassis Number": chassis,
                }.items() if _clean(value) != _clean(record.get(field))}
                if changes:
                    _rto_stepper_save_changes(
                        record=record, changes=changes, update_record=update_record, read_records=read_records,
                        identity=identity, success_message="Step 1 completed. Customer entry saved and verified.",
                    )
                else:
                    st.info("No changes detected. The required customer details are already saved.")
        return

    if step == 2:
        st.markdown("#### Step 2 · VAHAN Application")
        st.caption("Save the VAHAN application number and registration number against this customer.")
        registration_disabled = bool(registration) and not _can_correct_registration()
        with st.form(f"{key_prefix}_step2_form_{record_token}"):
            app_no = st.text_input("VAHAN Application Number", value=_clean(record.get("VAHAN Application Number")), key=f"{key_prefix}_s2_appno_{record_token}")
            reg_no = st.text_input("Registration Number", value=registration, disabled=registration_disabled, key=f"{key_prefix}_s2_regno_{record_token}")
            submitted = st.form_submit_button("SAVE VAHAN APPLICATION", type="primary", use_container_width=True)
        if submitted:
            missing = [label for label, value in (("VAHAN Application Number", app_no), ("Registration Number", reg_no)) if not _clean(value)]
            if missing:
                st.error("Complete the mandatory fields: " + ", ".join(missing))
            else:
                changes = {field: value.strip() for field, value in {
                    "VAHAN Application Number": app_no, "Registration Number": reg_no,
                }.items() if _clean(value) != _clean(record.get(field))}
                if changes:
                    _rto_stepper_save_changes(
                        record=record, changes=changes, update_record=update_record, read_records=read_records,
                        identity=identity, success_message="Step 2 completed. VAHAN application details saved.",
                    )
                else:
                    st.info("No changes detected. The VAHAN details are already saved.")
        return

    if step == 3:
        st.markdown("#### Step 3 · HSRP Upload")
        st.caption("Mark HSRP as OK only after the existing HSRP upload process is completed.")
        current = hsrp_status if hsrp_status in HSRP_OPTIONS else "Pending"
        with st.form(f"{key_prefix}_step3_form_{record_token}"):
            choice = st.selectbox("HSRP Upload Status", HSRP_OPTIONS, index=HSRP_OPTIONS.index(current), key=f"{key_prefix}_s3_hsrp_{record_token}")
            submitted = st.form_submit_button("SAVE HSRP STATUS", type="primary", use_container_width=True)
        if submitted:
            if choice not in HSRP_OPTIONS:
                st.error("Select a valid HSRP status.")
            elif choice == hsrp_status:
                st.info("No changes detected.")
            else:
                _rto_stepper_save_changes(
                    record=record, changes={"HSRP Upload": choice}, update_record=update_record,
                    read_records=read_records, identity=identity,
                    success_message="Step 3 completed. HSRP Upload is confirmed." if choice == "OK" else "HSRP status saved as Pending. Step 3 remains active.",
                )
        return

    if step == 4:
        from rto_plate_code import (
            FORMAT_EXAMPLE, RTOHMACConfigurationError, calculate_code_hmac,
            is_valid_verification_code, is_stored_code_hmac, load_hmac_secret,
            normalize_verification_code,
        )
        st.markdown("#### Step 4 · Number Plate Received at SELVA MOTORS")
        plate_code_registered = is_stored_code_hmac(record.get("Plate Received"))
        st.write(f"**Plate Received:** {'Code Registered' if plate_code_registered else 'Not Yet Received'}")
        if customer_received == "Old Received Approval Pending":
            st.warning("Old Received approval is pending. No verification code is required for this historical exception.")
            return
        if customer_received == "Old Received":
            st.success("Old Number Plate Receipt is Admin-approved. Step 4 is completed.")
            return
        old_mode_key = f"{key_prefix}_s4_old_received_{record_token}"
        if request_old_received is not None:
            old_mode = st.checkbox("Customer Already Received Number Plate (Old Record)", key=old_mode_key)
            if old_mode:
                st.info("Separate historical exception: no verification code or HMAC is required. Admin approval is mandatory.")
                if st.button("SEND OLD RECEIVED ADMIN APPROVAL REQUEST", key=f"{key_prefix}_s4_old_request_{record_token}", type="primary"):
                    ok, message = request_old_received(record_id, entry_month, int(row_number))
                    if ok:
                        _rto_stepper_refresh_after_write(
                            read_records, identity,
                            flash_message="Old Received approval request submitted. Step 4 stays locked until Admin approves.",
                        )
                    else:
                        st.error(message)
                return
        if plate_code_registered:
            st.success("A secure HMAC is already registered. The original verification code is never displayed or recoverable.")
            return
        if hsrp_status != "OK":
            st.info("Complete HSRP Upload = OK before registering the number-plate arrival code.")
            return
        if register_plate_code is None:
            st.error("Secure number-plate registration is not connected. Contact Admin.")
            return
        with st.form(f"{key_prefix}_step4_code_form_{record_token}", clear_on_submit=True):
            code_first = st.text_input("Enter Number Verification Code", type="password", key=f"{key_prefix}_s4_code_first_{record_token}")
            code_again = st.text_input("Re-enter Number Verification Code", type="password", key=f"{key_prefix}_s4_code_again_{record_token}")
            submitted = st.form_submit_button("VERIFY AND REGISTER PLATE RECEIVED", type="primary", use_container_width=True)
        if submitted:
            normalized_first = normalize_verification_code(code_first)
            normalized_again = normalize_verification_code(code_again)
            if not is_valid_verification_code(code_first) or not is_valid_verification_code(code_again):
                st.error(f"Invalid Verification Code Format. Use exactly 2 English letters + 10 digits. Example: {FORMAT_EXAMPLE}")
            elif normalized_first != normalized_again:
                st.error("Verification Codes Do Not Match")
            else:
                try:
                    fingerprint = calculate_code_hmac(normalized_first, load_hmac_secret())
                    ok, message = register_plate_code(record_id, entry_month, int(row_number), fingerprint)
                    fingerprint = ""
                    if ok:
                        _rto_stepper_refresh_after_write(
                            read_records, identity,
                            flash_message=f"Number plate arrival saved successfully. Share the one-time code with the customer: {normalized_first}",
                        )
                    else:
                        st.error(message)
                except (RTOHMACConfigurationError, ValueError) as exc:
                    st.error(str(exc))
                except Exception:
                    st.error("Secure number-plate registration failed. No success was recorded. Contact Admin.")
        return

    if step == 5:
        st.markdown("#### Step 5 · Application Status")
        plate_ready = _is_plate_hmac(record.get("Plate Received")) or customer_received == "Old Received"
        if hsrp_status != "OK" or not plate_ready:
            st.error("Application Status remains locked until HSRP is OK and Step 4 is completed.")
            return
        current = app_status if app_status in APPLICATION_OPTIONS else None
        with st.form(f"{key_prefix}_step5_form_{record_token}"):
            choice = st.selectbox("Application Status", APPLICATION_OPTIONS, index=APPLICATION_OPTIONS.index(current) if current else None, placeholder="Select application status", key=f"{key_prefix}_s5_appstatus_{record_token}")
            submitted = st.form_submit_button("SAVE APPLICATION STATUS", type="primary", use_container_width=True)
        if submitted:
            if choice not in APPLICATION_OPTIONS:
                st.error("Select an application status.")
            elif choice == app_status:
                st.info("No changes detected.")
            else:
                _rto_stepper_save_changes(
                    record=record, changes={"Application Status": choice}, update_record=update_record,
                    read_records=read_records, identity=identity,
                    success_message="Step 5 completed. Application Status saved.",
                )
        return

    if step == 6:
        from rto_handover import build_customer_acknowledgement_pdf
        from rto_plate_code import (
            FORMAT_EXAMPLE, RTOHMACConfigurationError, calculate_code_hmac,
            is_valid_verification_code, is_stored_code_hmac, load_hmac_secret,
            normalize_verification_code,
        )
        st.markdown("#### Step 6 · Customer Received Number Plate")
        received_norm = _norm(customer_received)
        if received_norm == "old received approval pending":
            st.warning("Old Received Admin approval is pending. No verification code is required for this exception.")
            return
        if received_norm == "old received":
            st.success("Historical Old Received status is Admin-approved. Step 6 is completed without a verification code.")
            return
        if received_norm == "received":
            st.success("Customer collection is already recorded as Received.")
            return
        if not is_stored_code_hmac(record.get("Plate Received")):
            st.warning("No valid plate-arrival HMAC is registered. Complete Step 4 first.")
            return
        if hsrp_status != "OK" or app_status not in {"Submitted", "Data Already Submitted"}:
            st.warning("Customer collection can be completed after HSRP and Application Status are eligible.")
            return
        if verify_collection_code is None or complete_handover is None:
            st.error("Secure collection verification is not connected. Contact Admin.")
            return
        verify_key = f"_rto_stepper_collection_verified_{record_token}"
        verified = st.session_state.get(verify_key) or {}
        verified_matches = verified.get("identity") == identity and bool(verified.get("candidate_hmac"))
        with st.form(f"{key_prefix}_step6_verify_form_{record_token}", clear_on_submit=True):
            code_value = st.text_input("Enter Customer Number Verification Code", type="password", key=f"{key_prefix}_s6_customer_code_{record_token}")
            submitted = st.form_submit_button("VERIFY CUSTOMER CODE", type="primary", use_container_width=True)
        if submitted:
            if not is_valid_verification_code(code_value):
                st.session_state.pop(verify_key, None)
                st.error(f"Invalid Verification Code Format. Example: {FORMAT_EXAMPLE}")
            else:
                try:
                    candidate = calculate_code_hmac(normalize_verification_code(code_value), load_hmac_secret())
                    ok, message = verify_collection_code(record_id, entry_month, int(row_number), candidate)
                    if ok:
                        st.session_state[verify_key] = {"identity": identity, "candidate_hmac": candidate}
                        verified = st.session_state[verify_key]
                        verified_matches = True
                        st.success("Customer verification code confirmed. Confirm physical handover below.")
                    else:
                        st.session_state.pop(verify_key, None)
                        verified_matches = False
                        st.error("Invalid Number Verification Code" if "Invalid Number Verification Code" in message else message)
                except RTOHMACConfigurationError as exc:
                    st.error(str(exc))
                except Exception:
                    st.error("Customer code verification could not be completed. Contact Admin.")
        if verified_matches:
            st.success("Number Verification Code Verified Successfully")
            confirmed = st.checkbox("Confirm customer physically received the number plate", key=f"{key_prefix}_s6_handover_confirm_{record_token}")
            if st.button("CONFIRM HANDOVER & GENERATE ACKNOWLEDGEMENT", type="primary", disabled=not confirmed, key=f"{key_prefix}_s6_handover_{record_token}"):
                try:
                    pdf_bytes = build_customer_acknowledgement_pdf(record)
                    candidate = str(verified.get("candidate_hmac") or "")
                    ok, message = complete_handover(record_id, entry_month, int(row_number), candidate, True)
                    if ok:
                        st.session_state.pop(verify_key, None)
                        st.session_state.pop(f"{key_prefix}_s6_handover_confirm_{record_token}", None)
                        ack_token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity)
                        st.session_state[f"_rto_handover_pdf_{ack_token}"] = {"identity": identity, "pdf": pdf_bytes}
                        _rto_stepper_refresh_after_write(
                            read_records, identity,
                            flash_message="Customer handover confirmed and saved successfully.",
                        )
                    else:
                        st.error(f"Customer handover was not saved. Google Sheets did not confirm the update: {message}")
                except Exception as exc:
                    st.error(f"Acknowledgement could not be generated or handover failed: {exc}")
        return

    if step == 7:
        from rto_handover import can_unlock_rc
        st.markdown("#### Step 7 · RC Download")
        if not can_unlock_rc(record):
            st.error("RC Download is locked until HSRP, plate arrival, application status and customer receipt are completed.")
            return
        current = _clean(record.get("RC Download")) or "Pending"
        if current not in RC_OPTIONS:
            current = "Pending"
        with st.form(f"{key_prefix}_step7_form_{record_token}"):
            choice = st.selectbox("RC Download Status", RC_OPTIONS, index=RC_OPTIONS.index(current), key=f"{key_prefix}_s7_rc_{record_token}")
            submitted = st.form_submit_button("SAVE RC DOWNLOAD STATUS", type="primary", use_container_width=True)
        if submitted:
            if choice not in RC_OPTIONS:
                st.error("Select a valid RC Download status.")
            elif choice == _clean(record.get("RC Download")):
                st.info("No changes detected.")
            else:
                _rto_stepper_save_changes(
                    record=record, changes={"RC Download": choice}, update_record=update_record,
                    read_records=read_records, identity=identity,
                    success_message="All seven RTO steps are completed." if choice == "OK" else "RC Download status saved as Pending. Step 7 remains active.",
                )
        return


def render_rto_sequential_stepper(
    record: Mapping[str, Any], *, update_record: Callable[..., tuple[bool, str]],
    read_records: Callable[..., pd.DataFrame], key_prefix: str,
    register_plate_code: Callable[..., tuple[bool, str]] | None = None,
    verify_collection_code: Callable[..., tuple[bool, str]] | None = None,
    complete_handover: Callable[..., tuple[bool, str]] | None = None,
    request_old_received: Callable[..., tuple[bool, str]] | None = None,
) -> None:
    """Render the horizontally scrollable seven-step customer workflow."""
    active_source = _clean(st.session_state.get("_rto_active_customer_source"))
    if active_source and active_source != key_prefix:
        return
    if not active_source:
        st.session_state["_rto_active_customer_source"] = key_prefix
    identity = record_identity(record)
    record_token = re.sub(r"[^A-Za-z0-9_-]+", "_", identity) or "customer"
    progress = rto_sequential_step_state(record)
    state_identity_key = "_rto_stepper_customer_identity"
    active_key = "_rto_stepper_active_step"
    current_snapshot = st.session_state.get("_rto_snapshot") or {}
    current_snapshot_id = _clean(current_snapshot.get("snapshot_id"))
    identity_changed = st.session_state.get(state_identity_key) != identity
    snapshot_changed = (
        bool(current_snapshot_id)
        and _clean(st.session_state.get("_rto_stepper_snapshot_id")) != current_snapshot_id
    )
    if identity_changed or snapshot_changed:
        st.session_state[state_identity_key] = identity
        st.session_state["_rto_stepper_snapshot_id"] = current_snapshot_id
        st.session_state[active_key] = min(progress["first_incomplete"], 7)
        st.session_state["_rto_stepper_edit_mode"] = None
    first_incomplete = min(progress["first_incomplete"], 8)
    active = st.session_state.get(active_key, min(first_incomplete, 7))
    try:
        active = int(active)
    except (TypeError, ValueError):
        active = min(first_incomplete, 7)
    if active < 1 or active > 7 or (active > first_incomplete and not progress["completed"][active - 1]):
        active = min(first_incomplete, 7)
        st.session_state[active_key] = active

    flash = st.session_state.get("_rto_stepper_flash") or {}
    if flash.get("identity") == identity:
        st.success(flash.get("message", "RTO step saved successfully."))
        st.session_state.pop("_rto_stepper_flash", None)

    safe_customer_label = html_escape(_record_label(record))
    safe_entry_month = html_escape(_clean(record.get("RTO Entry Month")))
    safe_sales_number = html_escape(_clean(record.get("Bike Sales Number")))
    st.markdown(
        f"<div style='border:1px solid #e5e7eb;border-radius:12px;padding:12px 14px;margin:8px 0 12px;background:#fff;'>"
        f"<div style='font-weight:800;color:#17191f;font-size:17px;'>{safe_customer_label}</div>"
        f"<div style='font-size:12px;color:#6b7280;margin-top:3px;'>Monthly identity: {safe_entry_month} + Bike Sales Number {safe_sales_number} · Worksheet row {record.get('_row_number')}</div></div>",
        unsafe_allow_html=True,
    )
    nav_key = f"rto-stepper-nav-{key_prefix}-{record_token[:32]}"
    st.markdown(
        f"<style>"
        f".st-key-{nav_key} [data-testid='stHorizontalBlock']{{display:flex!important;flex-wrap:nowrap!important;overflow-x:auto!important;overflow-y:hidden!important;gap:.45rem!important;padding:2px 2px 10px!important;-webkit-overflow-scrolling:touch;scroll-snap-type:x proximity;}}"
        f".st-key-{nav_key} [data-testid='column']{{flex:0 0 154px!important;min-width:154px!important;width:154px!important;scroll-snap-align:start;}}"
        f".st-key-{nav_key} button{{min-height:62px!important;white-space:normal!important;line-height:1.2!important;border-radius:10px!important;font-size:12px!important;padding:7px!important;}}"
        f"@media(max-width:640px){{.st-key-{nav_key} [data-testid='column']{{flex-basis:148px!important;min-width:148px!important;width:148px!important;}}}}"
        f"</style>", unsafe_allow_html=True,
    )
    try:
        nav_container = st.container(key=nav_key)
    except TypeError:  # compatibility with older Streamlit releases
        nav_container = st.container()
    with nav_container:
        columns = st.columns(7, gap="small")
        for index, (col, label) in enumerate(zip(columns, RTO_STEP_LABELS), start=1):
            done = progress["completed"][index - 1]
            locked = progress["locked"][index - 1]
            if done:
                button_label = f"✅ {index}. {label}"
                button_type = "secondary"
            elif locked:
                button_label = f"🔒 {index}. {label}"
                button_type = "secondary"
            else:
                button_label = f"● {index}. {label}"
                button_type = "primary"
            if col.button(
                button_label, key=f"{key_prefix}_rto_step_nav_{record_token}_{index}",
                type=button_type, disabled=locked, use_container_width=True,
            ):
                st.session_state[active_key] = index
                st.session_state["_rto_stepper_edit_mode"] = None
                st.rerun()

    st.progress(sum(progress["completed"]) / 7.0, text=f"{sum(progress['completed'])} of 7 steps completed")
    if progress["all_completed"]:
        st.success("RTO FOLLOW-UP COMPLETED · All seven steps are saved and verified.")
    else:
        st.info(f"Current unlocked step: **Step {first_incomplete} – {RTO_STEP_LABELS[first_incomplete - 1]}**")

    if active == 7 and progress.get("rc_blocked_by_business_rule"):
        st.warning(
            "RC Download remains locked by the existing business rule. "
            "The Application Status must be Submitted or Data Already Submitted, "
            "and HSRP, plate arrival and customer receipt must be confirmed."
        )
        return
    active_done = progress["completed"][active - 1]
    edit_state = st.session_state.get("_rto_stepper_edit_mode")
    is_editing = edit_state == {"identity": identity, "step": active}
    if active_done and not is_editing:
        st.markdown(f"#### Step {active} · {RTO_STEP_LABELS[active - 1]} · Saved Details")
        _rto_step_read_only(record, active, key_prefix, record_token)
        if _can_edit_completed_rto_step() and active in {1, 2, 3, 5, 7}:
            if st.button("EDIT COMPLETED STEP (ADMIN / AUTHORIZED USER)", key=f"rto_step_edit_{record_token}_{active}"):
                st.session_state["_rto_stepper_edit_mode"] = {"identity": identity, "step": active}
                st.rerun()
        return

    _render_rto_step_form(
        record, active, update_record=update_record, read_records=read_records,
        register_plate_code=register_plate_code, verify_collection_code=verify_collection_code,
        complete_handover=complete_handover, request_old_received=request_old_received,
        key_prefix=key_prefix, record_token=record_token, identity=identity,
    )


def _render_rto_dashboard_summary(records: list[dict[str, Any]] | None, snapshot: Mapping[str, Any] | None) -> None:
    """Compact existing dashboard summary at the top of the RTO page."""
    st.subheader("RTO Dashboard Summary")
    if records is None or not snapshot or not snapshot.get("valid"):
        st.info("RTO summary data is not available yet. Use the existing Refresh Search Data action to load the current A:M snapshot.")
        return
    metrics = _summary_metrics(records)
    cols = st.columns(4)
    for col, label in zip(cols, ("Total RTO Records", "Completed RTO Records", "Total Pending Customers", "Total Pending Tasks")):
        col.metric(label, metrics.get(label, 0))
    _snapshot_caption(snapshot)

def _get_or_load_records(read_records: Callable[..., pd.DataFrame], *, force: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    frame, snapshot = _get_snapshot(read_records, force=force)
    return _records_from_frame(frame), snapshot


def _dashboard(records: list[dict[str, Any]], snapshot: Mapping[str, Any], read_records: Callable[..., pd.DataFrame], update_record: Callable[..., tuple[bool, str]], register_plate_code: Callable[..., tuple[bool, str]] | None = None, verify_collection_code: Callable[..., tuple[bool, str]] | None = None, complete_handover: Callable[..., tuple[bool, str]] | None = None, request_old_received: Callable[..., tuple[bool, str]] | None = None) -> None:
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
                    st.session_state["_rto_active_customer_source"] = "rto_dashboard"
                    st.session_state.pop("_rto_month_selected_id", None)
                    st.session_state.pop("_rto_quick_search_open_id", None)
        selected_id = st.session_state.get("_rto_dashboard_selected_id", "")
        if selected_id in options:
            with st.expander(f"Continue customer – {_record_label(options[selected_id])}", expanded=True):
                render_rto_sequential_stepper(options[selected_id], update_record=update_record, read_records=read_records, key_prefix="rto_dashboard", register_plate_code=register_plate_code, verify_collection_code=verify_collection_code, complete_handover=complete_handover, request_old_received=request_old_received)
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
    if c1.button("Refresh Dashboard", key="rto_dashboard_refresh", type="primary"):
        try:
            new_records, new_snapshot = _get_or_load_records(read_records, force=True)
            st.session_state["_rto_dashboard_last_records"] = new_records
            st.session_state["_rto_dashboard_open"] = True
            st.rerun()
        except Exception as exc:
            st.error(f"Dashboard refresh failed: {type(exc).__name__}: {exc}")
    if c2.button("Close Dashboard", key="rto_dashboard_close"):
        st.session_state["_rto_dashboard_open"] = False
        st.session_state.pop("_rto_dashboard_last_records", None)
        st.rerun()


def render_rto_page(*, ensure_worksheet: Callable[[], tuple[bool, str]], read_records: Callable[..., pd.DataFrame], create_record: Callable[[Mapping[str, Any]], tuple[bool, str]], update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]], register_plate_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None, verify_collection_code: Callable[[str, str, int, str], tuple[bool, str]] | None = None, complete_handover: Callable[[str, str, int, str, bool], tuple[bool, str]] | None = None, request_old_received: Callable[[str, str, int], tuple[bool, str]] | None = None, list_old_received_approvals: Callable[[], tuple[list[dict[str, Any]], str]] | None = None, decide_old_received_approval: Callable[[str, bool], tuple[bool, str]] | None = None) -> None:
    st.session_state["_rto_update_callback"] = update_record
    st.markdown(
        "<div style='padding:18px 20px;border-radius:16px;background:linear-gradient(110deg,#17191f,#343840);border-left:6px solid #e31837;color:#fff;margin-bottom:14px;'>"
        "<div style='font-size:23px;font-weight:900;'>SELVA MOTORS · RTO</div>"
        "<div style='color:#e5e7eb;font-size:13px;'>Smart Registration Follow-up · Customer tracking through RC Download</div></div>",
        unsafe_allow_html=True,
    )
    # The dashboard summary is shown on page entry. Load one A:M snapshot at
    # most once per session when none exists; ordinary reruns reuse it.
    initial_snapshot = st.session_state.get("_rto_snapshot") or {}
    if not _snapshot_is_current(initial_snapshot, st.session_state) and not st.session_state.get("_rto_initial_dashboard_load_attempted"):
        st.session_state["_rto_initial_dashboard_load_attempted"] = True
        try:
            _get_or_load_records(read_records, force=True)
        except Exception as exc:
            st.warning(f"RTO dashboard summary could not load: {type(exc).__name__}: {exc}")
    initial_snapshot = st.session_state.get("_rto_snapshot") or {}
    initial_records = (
        _records_from_frame(initial_snapshot["frame"])
        if _snapshot_is_current(initial_snapshot, st.session_state) else None
    )
    _render_rto_dashboard_summary(initial_records, initial_snapshot)
    st.divider()
    # Subsequent Streamlit reruns reuse this session-bound snapshot. Explicit
    # month/search refreshes and successful saves are the only other reads.
    now = ist_now()
    st.subheader("RTO Monthly Data Entry")
    snapshot = st.session_state.get("_rto_snapshot") or {}
    monthly_snapshot_records = (
        _records_from_frame(snapshot["frame"])
        if snapshot.get("valid") and isinstance(snapshot.get("frame"), pd.DataFrame)
        else None
    )
    available_years = month_year_options(monthly_snapshot_records)
    with st.form("rto_entry_period_form"):
        period_cols = st.columns(2)
        entry_month_name = period_cols[0].selectbox(
            "Select Month", [calendar.month_name[m] for m in range(1, 13)],
            index=now.month - 1, key="rto_entry_month_select",
        )
        entry_year = period_cols[1].selectbox(
            "Select Year", available_years,
            index=available_years.index(now.year) if now.year in available_years else 0,
            key="rto_entry_year_select",
        )
        confirm_period = st.form_submit_button("CONFIRM MONTH & YEAR", type="primary")
    if confirm_period:
        selected_month_number = list(calendar.month_name).index(entry_month_name)
        selected_period = f"{int(entry_year):04d}-{selected_month_number:02d}"
        try:
            # Confirm is a deliberate user action. It reuses a valid snapshot,
            # otherwise performs one RTO worksheet read to calculate the preview.
            _get_or_load_records(read_records, force=False)
            st.session_state["_rto_entry_period"] = selected_period
            st.session_state["_rto_entry_period_confirmed"] = True
            st.session_state.pop("_rto_month_search_result", None)
        except Exception as exc:
            st.session_state["_rto_entry_period_confirmed"] = False
            st.error(f"Could not verify the selected month's serial sequence: {type(exc).__name__}: {exc}")

    # Re-fetch only from the current session snapshot after confirm/save; never
    # trigger a new Google Sheets read merely to render the form.
    snapshot = st.session_state.get("_rto_snapshot") or {}
    monthly_snapshot_records = (
        _records_from_frame(snapshot["frame"])
        if snapshot.get("valid") and isinstance(snapshot.get("frame"), pd.DataFrame)
        else None
    )
    selected_entry_period = _clean(st.session_state.get("_rto_entry_period"))
    period_key = parse_entry_month(selected_entry_period)
    if st.session_state.get("_rto_entry_period_confirmed") and period_key:
        entry_year_num, entry_month_num = period_key
        entry_label = f"{month_name(entry_month_num).upper()} {entry_year_num}"
        st.markdown(f"### RTO DATA ENTRY – {entry_label}")
        if monthly_snapshot_records is not None:
            selected_month_records = monthly_records(monthly_snapshot_records, entry_year_num, entry_month_num)
            next_serial = next_monthly_bike_sales_number(monthly_snapshot_records, entry_year_num, entry_month_num)
            st.metric("Total Entries in Selected Month", len(selected_month_records))
            st.metric("Next Available Serial Number", next_serial)
        else:
            next_serial = None
            st.warning("A valid RTO snapshot is required to preview the next serial. Confirm the month again to load the records.")
        with st.form("rto_new_customer_form", clear_on_submit=True):
            if next_serial is not None:
                st.text_input("Auto-generated Bike Sales Number", value=str(next_serial), disabled=True, help="This is generated again from a fresh worksheet validation at Save time.")
            else:
                st.text_input("Auto-generated Bike Sales Number", value="Revalidation required", disabled=True)
            c1, c2 = st.columns(2)
            customer = c1.text_input("Customer Name")
            phone = c2.text_input("Phone Number", placeholder="10-digit mobile number")
            create = st.form_submit_button("SAVE CUSTOMER UNDER SELECTED MONTH", type="primary", use_container_width=True, disabled=next_serial is None)
        if create:
            new_record = {
                "Bike Sales Number": str(next_serial), "Customer Name": _clean(customer), "Phone Number": _clean(phone),
                "Chassis Number": "", "VAHAN Application Number": "", "Registration Number": "",
                "HSRP Upload": "", "Plate Received": "", "Application Status": "",
                "Customer Received": "", "RC Download": "Pending",
                "RTO Entry Month": selected_entry_period,
            }
            missing = [field for field in ("Customer Name", "Phone Number") if not new_record[field]]
            if missing:
                st.error("Enter all initial fields: " + ", ".join(missing))
            else:
                ok, message = create_record(new_record)
                if ok:
                    st.success(message)
                    st.session_state["_rto_selected_id"] = record_identity(new_record)
                    st.session_state["_rto_selected_month"] = selected_entry_period
                else:
                    st.error(message)
                # app wrapper updates the session snapshot from the append
                # response when the physical row index can be proven.
                snapshot = st.session_state.get("_rto_snapshot") or {}
                monthly_snapshot_records = (
                    _records_from_frame(snapshot["frame"])
                    if snapshot.get("valid") and isinstance(snapshot.get("frame"), pd.DataFrame)
                    else None
                )
                if ok and monthly_snapshot_records is not None:
                    next_serial_after_save = next_monthly_bike_sales_number(monthly_snapshot_records, entry_year_num, entry_month_num)
                    st.info(f"Next available {entry_label} serial: {next_serial_after_save}")
    else:
        st.info("Select a Month and Year, then click CONFIRM MONTH & YEAR. The system verifies the monthly sequence before showing the customer form.")

    st.divider()
    st.subheader("RTO Month-wise Search")
    search_years = month_year_options(monthly_snapshot_records)
    with st.form("rto_month_search_form"):
        month_search_cols = st.columns(2)
        selected_month_name = month_search_cols[0].selectbox(
            "Search Month", [calendar.month_name[m] for m in range(1, 13)],
            index=now.month - 1, key="rto_month_search_month",
        )
        selected_year = month_search_cols[1].selectbox(
            "Search Year", search_years,
            index=search_years.index(now.year) if now.year in search_years else 0,
            key="rto_month_search_year",
        )
        month_search_clicked = st.form_submit_button("SEARCH SELECTED MONTH", type="primary")
    if month_search_clicked:
        try:
            month_records_data, month_snapshot = _get_or_load_records(read_records, force=False)
            selected_month = list(calendar.month_name).index(selected_month_name)
            selected_month_records = monthly_records(month_records_data, int(selected_year), selected_month)
            st.session_state["_rto_month_search_result"] = {
                "year": int(selected_year), "month": selected_month,
                "record_keys": [record_identity(r) for r in selected_month_records],
                "date_unavailable": sum(parse_record_date(r.get("RTO Record Date")) is None for r in selected_month_records),
            }
        except Exception as exc:
            st.error(f"Month-wise RTO search failed: {type(exc).__name__}: {exc}")
            st.session_state.pop("_rto_month_search_result", None)
    month_result = st.session_state.get("_rto_month_search_result")
    if month_result:
        month_snapshot = st.session_state.get("_rto_snapshot") or {}
        if month_snapshot.get("valid") and isinstance(month_snapshot.get("frame"), pd.DataFrame):
            all_month_records = _records_from_frame(month_snapshot["frame"])
            month_rows = monthly_records(all_month_records, month_result["year"], month_result["month"])
            numbered_month_rows = add_month_display_serials(month_rows)
            month_metrics = monthly_summary(all_month_records, month_result["year"], month_result["month"])
            st.markdown(f"**{month_name(month_result['month'])} {month_result['year']}**")
            metrics_cols = st.columns(5)
            for col, label in zip(metrics_cols, ("Total Monthly Entries", "Completed Customers", "Pending Customers", "Pending Tasks", "No Vehicle Data")):
                col.metric(label, month_metrics[label])
            st.caption(f"Date Unavailable in selected month: {month_result['date_unavailable']}")
            if numbered_month_rows:
                show_rows = []
                for item in numbered_month_rows:
                    enriched = enrich_record(item)
                    show_rows.append({
                        "Display Serial No": enriched["Display Serial No"],
                        **{k: enriched[k] for k in ("Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number", "VAHAN Application Number", "Registration Number", "HSRP Upload", "Plate Received", "Application Status", "Customer Received", "RC Download", "RTO Record Date", "Pending Fields", "Next Pending Step", "Follow-up Priority")},
                    })
                st.dataframe(pd.DataFrame(show_rows), use_container_width=True, hide_index=True)
                labels = {record_identity(r): _record_label(r) + f" · Display Serial {r['Display Serial No']} · {r['RTO Entry Month']}" for r in numbered_month_rows}
                month_keys = [record_identity(r) for r in numbered_month_rows]
                chosen_month_id = st.selectbox("Open monthly customer", month_keys, format_func=lambda x: labels[x], key="rto_month_customer_select")
                if st.button("OPEN SELECTED MONTHLY CUSTOMER", key="rto_month_customer_open"):
                    st.session_state["_rto_month_selected_id"] = chosen_month_id
                    st.session_state["_rto_active_customer_source"] = "rto_month"
                    st.session_state.pop("_rto_dashboard_selected_id", None)
                    st.session_state.pop("_rto_quick_search_open_id", None)
                selected_month_id = st.session_state.get("_rto_month_selected_id", "")
                month_lookup = {record_identity(r): r for r in numbered_month_rows}
                if selected_month_id in month_lookup:
                    with st.expander(f"Continue monthly RTO record – {_record_label(month_lookup[selected_month_id])}", expanded=True):
                        render_rto_sequential_stepper(month_lookup[selected_month_id], update_record=update_record, read_records=read_records, key_prefix="rto_month", register_plate_code=register_plate_code, verify_collection_code=verify_collection_code, complete_handover=complete_handover, request_old_received=request_old_received)
            else:
                st.info("No RTO Entry Month records exist for the selected month/year. Records with Month Unavailable are intentionally excluded.")
        else:
            st.warning("The monthly search snapshot needs refresh. Click Search again.")

    st.divider()
    dashboard_open = bool(st.session_state.get("_rto_dashboard_open", False))
    if not dashboard_open:
        if st.button("Open Smart RTO Dashboard", key="rto_dashboard_open", type="primary", use_container_width=True):
            try:
                records, snapshot = _get_or_load_records(read_records, force=True)
                st.session_state["_rto_dashboard_last_records"] = records
                st.session_state["_rto_dashboard_open"] = True
                st.rerun()
            except Exception as exc:
                st.error(f"Smart RTO Dashboard could not load: {type(exc).__name__}: {exc}")
    else:
        snapshot = st.session_state.get("_rto_snapshot") or {}
        if snapshot.get("valid") and isinstance(snapshot.get("frame"), pd.DataFrame):
            records = _records_from_frame(snapshot["frame"])
        else:
            records = st.session_state.get("_rto_dashboard_last_records", [])
            st.warning("Snapshot status is Needs Refresh. Dashboard values are the last loaded snapshot; use Refresh Dashboard to verify current sheet data.")
        _dashboard(records, snapshot, read_records, update_record, register_plate_code, verify_collection_code, complete_handover, request_old_received)

    st.divider()
    st.subheader("QUICK SEARCH – RTO CUSTOMER")
    st.caption("Select Month + Year first. Search is always restricted to that RTO Entry Month; no global fallback is used.")
    with st.form("rto_quick_search_form"):
        search_period_cols = st.columns(2)
        search_month_options = ["Select Month"] + [calendar.month_name[m] for m in range(1, 13)]
        search_year_options = ["Select Year"] + [str(year) for year in month_year_options(None)]
        selected_search_month_name = search_period_cols[0].selectbox(
            "Select Month", search_month_options, index=0, key="rto_quick_search_month",
        )
        selected_search_year_text = search_period_cols[1].selectbox(
            "Select Year", search_year_options, index=0, key="rto_quick_search_year",
        )
        search_type = st.selectbox(
            "Search By", SEARCH_COLUMNS, key="rto_quick_search_type",
            format_func=lambda value: value,
        )
        query = st.text_input("Enter Search Value", key="rto_quick_search_query")
        allow_partial_chassis = st.checkbox(
            "Enable partial Chassis Number matching", value=False,
            key="rto_quick_search_partial_chassis",
        )
        search_clicked = st.form_submit_button("SEARCH SELECTED MONTH CUSTOMER", type="primary")

    if st.button("Refresh Search Data", key="rto_quick_search_refresh"):
        # Clear stale customer selections before attempting the read. If refresh
        # fails, the old result must not remain selectable or look current.
        st.session_state.pop("_rto_search_result_ids", None)
        st.session_state.pop("_rto_search_context", None)
        st.session_state.pop("_rto_search_match_types", None)
        st.session_state.pop("rto_quick_search_selected_id", None)
        st.session_state.pop("_rto_quick_search_open_id", None)
        try:
            refreshed_records, refreshed_snapshot = _get_or_load_records(read_records, force=True)
            if not refreshed_snapshot.get("valid") or not isinstance(refreshed_snapshot.get("frame"), pd.DataFrame):
                raise RuntimeError("Google Sheets did not return a valid RTO snapshot. Check worksheet access and try again.")
            st.success(f"RTO Search data refreshed successfully ({len(refreshed_records)} records). Run your month-wise search again.")
        except Exception as exc:
            stale = st.session_state.get("_rto_snapshot") or {}
            stale["valid"] = False
            stale["status"] = "Needs Refresh"
            st.session_state["_rto_snapshot"] = stale
            st.error(f"RTO Search refresh failed: {type(exc).__name__}: {exc}")

    if search_clicked:
        st.session_state.pop("rto_quick_search_selected_id", None)
        st.session_state.pop("_rto_quick_search_open_id", None)
        st.session_state["_rto_search_result_ids"] = []
        st.session_state.pop("_rto_search_context", None)
        if selected_search_month_name == "Select Month" or selected_search_year_text == "Select Year":
            st.warning("Select both Month and Year before searching.")
        elif not _clean(query):
            st.warning("Enter a search value. Blank searches are not allowed.")
        else:
            try:
                selected_search_month = list(calendar.month_name).index(selected_search_month_name)
                selected_search_year = int(selected_search_year_text)
                selected_search_period = f"{selected_search_year:04d}-{selected_search_month:02d}"
                # Search is an explicit action: always anchor the result to one
                # newly fetched A:M snapshot, never a stale cache or global fallback.
                search_records, search_snapshot = _get_or_load_records(read_records, force=True)
                if not search_snapshot.get("valid") or not isinstance(search_snapshot.get("frame"), pd.DataFrame):
                    raise RuntimeError("RTO customer snapshot could not be validated. Refresh Search Data and retry.")
                matches = _find_month_scoped_matches(
                    search_records, selected_search_period, search_type, query,
                    allow_partial_chassis=allow_partial_chassis,
                )
                st.session_state["_rto_search_result_ids"] = [record_identity(record) for record in matches]
                st.session_state["_rto_search_match_types"] = {
                    record_identity(record): record.get("_search_match_kind", "Exact match")
                    for record in matches
                }
                st.session_state["_rto_search_context"] = {
                    "entry_month": selected_search_period,
                    "search_type": search_type,
                    "query": _clean(query),
                    "match_count": len(matches),
                    "snapshot_fetched_at": search_snapshot.get("fetched_at", ""),
                }
                if not matches:
                    period_label = f"{month_name(selected_search_month)} {selected_search_year}"
                    st.info(f"No customer found in {period_label} for the selected search value. No other month was searched.")
            except Exception as exc:
                st.error(f"RTO Search failed: {type(exc).__name__}: {exc}")
                st.session_state["_rto_search_result_ids"] = []
                st.session_state.pop("_rto_search_context", None)

    search_context = st.session_state.get("_rto_search_context") or {}
    result_ids = st.session_state.get("_rto_search_result_ids", [])
    if search_context and result_ids:
        snapshot = st.session_state.get("_rto_snapshot") or {}
        if snapshot.get("valid") and isinstance(snapshot.get("frame"), pd.DataFrame):
            all_search_records = _records_from_frame(snapshot["frame"])
            parsed_period = parse_entry_month(search_context.get("entry_month"))
            if parsed_period is None:
                st.error("Saved search period is invalid. Search again with a valid Month and Year.")
            else:
                search_year, search_month = parsed_period
                month_rows = monthly_records(all_search_records, search_year, search_month)
                display_serials = _month_display_serial_map(all_search_records, search_year, search_month)
                by_id = {record_identity(record): record for record in month_rows}
                matches = []
                for identity in result_ids:
                    record = by_id.get(identity)
                    if record is not None:
                        enriched_source = dict(record)
                        enriched_source["Display Serial No"] = display_serials.get(identity, "—")
                        enriched_source["_search_match_kind"] = (st.session_state.get("_rto_search_match_types") or {}).get(identity, "Exact match")
                        matches.append(enriched_source)
                period_label = f"{month_name(search_month)} {search_year}"
                st.markdown(f"**Search results for {period_label}**")
                if matches:
                    table_rows = []
                    labels = {}
                    for record in matches:
                        enriched = enrich_record(record)
                        enriched["Match Type"] = record.get("_search_match_kind", "Exact match")
                        table_rows.append({
                            "RTO Entry Month": period_label,
                            "Display Serial Number": enriched.get("Display Serial No", "—"),
                            "Bike Sales Number": enriched["Bike Sales Number"],
                            "Customer Name": enriched["Customer Name"],
                            "Phone Number": enriched["Phone Number"],
                            "Chassis Number": enriched["Chassis Number"],
                            "VAHAN Application Number": enriched["VAHAN Application Number"],
                            "Registration Number": enriched["Registration Number"],
                            "HSRP Upload": enriched["HSRP Upload"],
                            "Application Status": enriched["Application Status"],
                            "RC Download": enriched["RC Download"],
                            "RTO Record Date": enriched["RTO Record Date"],
                            "Current RTO Stage": enriched["Current RTO Stage"],
                            "Pending Fields": enriched["Pending Fields"],
                            "Next Pending Step": enriched["Next Pending Step"],
                            "Follow-up Priority": enriched["Follow-up Priority"],
                            "Match Type": enriched["Match Type"],
                        })
                        labels[record_identity(record)] = (
                            f"{period_label} · Display Serial {enriched.get('Display Serial No', '—')} · "
                            f"Bike Sales No {record.get('Bike Sales Number', '')} · "
                            f"{record.get('Customer Name', '')} · worksheet row {record.get('_row_number')} · "
                            f"{record.get('_search_match_kind', 'Exact match')}"
                        )
                    st.caption(f"Selected period: {period_label} · Matching customers: {len(matches)} · Snapshot: {snapshot.get('status', 'Needs Refresh')} · Last refreshed: {snapshot.get('fetched_at', 'Not loaded')}")
                    st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)
                    match_ids = [record_identity(record) for record in matches]
                    selected_identity = st.selectbox(
                        "Select the correct customer record", match_ids,
                        format_func=lambda identity: labels[identity],
                        key="rto_quick_search_selected_id",
                    )
                    if st.button("CONTINUE EXISTING CUSTOMER", key="rto_quick_search_continue", type="primary"):
                        st.session_state["_rto_quick_search_open_id"] = selected_identity
                        st.session_state["_rto_active_customer_source"] = "rto_quick_search"
                        st.session_state.pop("_rto_dashboard_selected_id", None)
                        st.session_state.pop("_rto_month_selected_id", None)
                    if st.session_state.get("_rto_quick_search_open_id") == selected_identity:
                        selected_record = next((record for record in matches if record_identity(record) == selected_identity), None)
                        if selected_record is not None:
                            st.markdown(f"### Customer RTO History · {period_label}")
                            st.caption(f"Verified identity: {period_label} + Bike Sales Number {selected_record.get('Bike Sales Number')} + worksheet row {selected_record.get('_row_number')}")
                            render_rto_sequential_stepper(selected_record, update_record=update_record, read_records=read_records, key_prefix="rto_quick_search", register_plate_code=register_plate_code, verify_collection_code=verify_collection_code, complete_handover=complete_handover, request_old_received=request_old_received)
                else:
                    st.warning("Search results are no longer present in the current snapshot. Refresh Search Data and search again.")
        else:
            # A write may have invalidated the prior search snapshot during this
            # same session. Clear the stale results visibly and require a new
            # explicit search, which now fetches a fresh A:M snapshot.
            st.session_state.pop("_rto_search_result_ids", None)
            st.session_state.pop("_rto_search_context", None)
            st.session_state.pop("_rto_quick_search_open_id", None)
            st.warning("Your previous RTO search expired after a record change. Click Refresh Search Data, then search again. No other month or global customer fallback is used.")
    elif search_context and not result_ids:
        period = parse_entry_month(search_context.get("entry_month"))
        if period:
            st.caption(f"No matching customer in {month_name(period[1])} {period[0]}. Other months were not searched.")

    render_rto_old_received_admin_approvals(list_old_received_approvals, decide_old_received_approval)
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
            records, _snapshot = _get_or_load_records(read_records, force=True)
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
                if st.button(f"Open customer · {_record_label(record)}", key=f"rto_report_continue_{idx}_{record['Bike Sales Number']}"):
                    st.session_state["_rto_report_selected_id"] = record_identity(record)
            selected_id = st.session_state.get("_rto_report_selected_id", "")
            lookup = {record_identity(r): r for r in all_records}
            if selected_id in lookup:
                with st.expander(f"Continue RTO follow-up – {_record_label(lookup[selected_id])}", expanded=True):
                    render_record_editor(lookup[selected_id], update_record=update_record, key_prefix="rto_report", register_plate_code=None, verify_collection_code=None, complete_handover=None, request_old_received=None)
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

