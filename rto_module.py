"""SELVA MOTORS Smart RTO management, session-snapshot reports and PDF output.

RTO customer data lives only in the dedicated Google Sheets worksheet. Derived
stages, pending tasks, ages, priorities and duplicate groups are calculated in
memory and never stored as extra sheet columns.
"""
from __future__ import annotations

from datetime import date, datetime
import calendar
import hashlib
import logging
from io import BytesIO
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo
import re

import pandas as pd

try:
    import streamlit as st
except Exception:  # allow pure rule tests without Streamlit installed
    st = None

RTO_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number", "HSRP Upload",
    "Plate Received", "Application Status", "Customer Received", "RC Download",
    "RTO Record Date", "RTO Entry Month",
]
HSRP_OPTIONS = ["Pending", "OK"]
PLATE_RECEIVED_OPTIONS = ["Pending", "Verified", "Mismatch"]
APPLICATION_OPTIONS = ["Submitted", "Data Already Submitted", "No Vehicle Data"]
CUSTOMER_RECEIVED_OPTIONS = ["Pending", "Success"]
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
    "HSRP Pending", "Plate Received Pending", "Plate Received Mismatch",
    "Application Status Pending", "No Vehicle Data", "Customer Received Pending",
    "RC Download Pending", "RTO Completed", "Follow-up Aging Report", "Duplicate Records", "Month-wise RTO Report",
]
AGING_GROUPS = ["0–3 Days", "4–7 Days", "8–14 Days", "15+ Days", "Date Unavailable"]
APP_TZ = ZoneInfo("Asia/Kolkata")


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
    plate_status = _clean(record.get("Plate Received")) or "Pending"
    if plate_status != "Verified":
        pending.append("Plate Received Mismatch" if plate_status == "Mismatch" else "Plate Received Pending")
    application = _clean(record.get("Application Status"))
    if not application:
        pending.append("Application Status")
    elif application == "No Vehicle Data":
        pending.append("No Vehicle Data Follow-up")
    elif application not in {"Submitted", "Data Already Submitted"}:
        pending.append("Application Status")
    customer_received = _clean(record.get("Customer Received")) or "Pending"
    if customer_received != "Success":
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
    plate_status = _clean(record.get("Plate Received")) or "Pending"
    if plate_status == "Mismatch":
        return "Plate Received Mismatch"
    if plate_status != "Verified":
        return "Plate Received Pending"
    application = _clean(record.get("Application Status"))
    if not application:
        return "Application Status Pending"
    if application == "No Vehicle Data":
        return "No Vehicle Data Follow-up"
    if application not in {"Submitted", "Data Already Submitted"}:
        return "Application Status Pending"
    if (_clean(record.get("Customer Received")) or "Pending") != "Success":
        return "Customer Received Pending"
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
        "Plate Received Pending": sum((_clean(row.get("Plate Received")) or "Pending") == "Pending" for row in active),
        "Plate Received Mismatch": sum(_clean(row.get("Plate Received")) == "Mismatch" for row in active),
        "Application Status Pending": sum(not _clean(row.get("Application Status")) or _clean(row.get("Application Status")) not in {"Submitted", "Data Already Submitted", "No Vehicle Data"} for row in active),
        "No Vehicle Data Follow-up": sum(_clean(row.get("Application Status")) == "No Vehicle Data" for row in records),
        "Customer Received Pending": sum((_clean(row.get("Customer Received")) or "Pending") != "Success" for row in active),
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
    if record.get("_row_number") is not None:
        result["_row_number"] = record.get("_row_number")
    if record.get("Display Serial No") is not None:
        result["Display Serial No"] = record.get("Display Serial No")
    pending = pending_fields(result)
    age = record_age_days(result, today=today)
    result.update({
        "Current RTO Stage": current_stage(result),
        "Next Pending Step": next_pending_step(result),
        "Pending Fields": ", ".join(pending) if pending else "—",
        "Completed Fields": ", ".join(
            field for field in ("Customer Name", "Phone Number", "Chassis Number", "VAHAN Application Number", "Registration Number", "HSRP Upload", "Plate Received", "Application Status", "Customer Received", "RC Download")
            if (bool(_clean(result.get(field))) and (field not in {"HSRP Upload", "RC Download"} or _norm(result.get(field)) == "ok") and (field != "Application Status" or _clean(result.get(field)) in {"Submitted", "Data Already Submitted"}) and (field != "Plate Received" or _clean(result.get(field)) == "Verified") and (field != "Customer Received" or _clean(result.get(field)) == "Success"))
        ) or "—",
        "Record Age in Days": age if age is not None else "Date Unavailable",
        "Follow-up Priority": followup_priority(result, today=today),
        "Aging Group": aging_group(result, today=today),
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


def _get_snapshot(read_records: Callable[..., pd.DataFrame], *, force: bool = False) -> tuple[pd.DataFrame, dict[str, Any]]:
    snapshot = st.session_state.get("_rto_snapshot") or {}
    if not force and snapshot.get("valid") and isinstance(snapshot.get("frame"), pd.DataFrame):
        return snapshot["frame"].copy(), snapshot
    frame = read_records(force_refresh=True)
    snapshot = st.session_state.get("_rto_snapshot") or {
        "frame": frame.copy(), "fetched_at": ist_now().strftime("%d-%m-%Y %I:%M:%S %p IST"),
        "status": "Fresh", "valid": True,
    }
    return frame.copy(), snapshot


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
        selected = [r for r in pending if (_clean(r.get("Plate Received")) or "Pending") == "Pending"]
    elif category == "Plate Received Mismatch":
        selected = [r for r in pending if _clean(r.get("Plate Received")) == "Mismatch"]
    elif category == "Application Status Pending":
        selected = [r for r in pending if not _clean(r.get("Application Status")) or _clean(r.get("Application Status")) not in {"Submitted", "Data Already Submitted", "No Vehicle Data"}]
    elif category == "No Vehicle Data":
        selected = [r for r in pending if _clean(r.get("Application Status")) == "No Vehicle Data"]
    elif category == "Customer Received Pending":
        selected = [r for r in pending if (_clean(r.get("Customer Received")) or "Pending") != "Success"]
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
        ("Number Plate Verification", _clean(record.get("Plate Received")) == "Verified"),
        ("Application Status", _clean(record.get("Application Status")) in {"Submitted", "Data Already Submitted"}),
        ("Customer Physical Handover", _clean(record.get("Customer Received")) == "Success"),
        ("RC Download", _norm(record.get("RC Download")) == "ok"),
    ]
    st.markdown("**RTO Workflow Timeline**")
    st.write(" → ".join(("✅ " if done else "⏳ ") + label for label, done in stages))


def render_record_editor(record: Mapping[str, Any], *, update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]], key_prefix: str) -> None:
    """Edit one verified monthly customer row and enforce the plate handover gates."""
    from rto_handover import build_customer_acknowledgement_pdf, can_unlock_rc
    from plate_ocr import verify_plate_image, PlateModelUnavailable, PlateImageInvalid, decode_original_photo_for_preview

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
        st.success("RTO Registration Completed · Plate Verified · Customer Received · RC Download OK")
    else:
        st.warning("Pending: " + (", ".join(pending) if pending else "—"))

    plate_status = _clean(record.get("Plate Received")) or "Pending"
    customer_received = _clean(record.get("Customer Received")) or "Pending"
    app_status = _clean(record.get("Application Status"))
    hsrp_status = _clean(record.get("HSRP Upload"))
    registration = _clean(record.get("Registration Number"))
    app_ready = hsrp_status == "OK" and plate_status == "Verified"
    rc_ready = can_unlock_rc(record)

    st.markdown("#### Existing Customer Details and Editable Fields")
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
            placeholder="Select after number plate is verified", disabled=not app_ready,
            key=f"{key_prefix}_appstatus_{record_token}")
        rc_status = _clean(record.get("RC Download")) or "Pending"
        rc_choice = s3.selectbox("RC Download", RC_OPTIONS, index=(RC_OPTIONS.index(rc_status) if rc_status in RC_OPTIONS else 0),
            disabled=not rc_ready, key=f"{key_prefix}_rc_{record_token}")
        if not app_ready:
            st.caption("Application Status is locked until HSRP Upload = OK and Plate Received = Verified.")
        if not rc_ready:
            st.caption("RC Download is locked until HSRP = OK, Plate Received = Verified, Application Status is completed, and Customer Received = Success.")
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
            st.info("No changes detected. Plate verification and handover statuses can only be set through their separate workflow steps.")
        else:
            ok, message = update_record(record_id, entry_month, int(row_number), changes)
            if ok:
                st.session_state.pop("_rto_generated_report", None)
                # Any customer or prerequisite edit makes an old acknowledgement PDF stale.
                if set(changes).intersection({"Customer Name", "Phone Number", "Registration Number", "Chassis Number", "HSRP Upload", "Plate Received", "Application Status"}):
                    ack_state = st.session_state.get("_rto_ack_pdf_state") or {}
                    if ack_state.get("identity") == identity:
                        st.session_state.pop("_rto_ack_pdf_state", None)
                        st.session_state.pop("_rto_ack_generated_identity", None)
                        st.session_state.pop(f"{key_prefix}_handover_confirm_{record_token}", None)
                st.success(message)
                st.rerun()
            else:
                st.error(f"Update failed: {message}")

    # Stage 5: one upload starts detection + recognition automatically. The upload
    # fingerprint and selected monthly identity prevent duplicate jobs on reruns.
    st.divider()
    st.markdown("#### Stage 5 – Number Plate Received Verification (OCR)")
    st.write(f"**Saved Registration Number:** {registration or 'Pending'}")
    st.write(f"**Plate Received:** {plate_status}")
    if hsrp_status != "OK":
        st.info("Complete HSRP Upload = OK before uploading the number plate photo.")
    elif not registration:
        st.info("Save the customer's Registration Number before OCR verification.")
    else:
        upload = st.file_uploader(
            "Upload one standard number plate photo (JPG / JPEG / PNG / HEIC / HEIF, maximum 12 MB)",
            type=["jpg", "jpeg", "png", "heic", "heif"], key=f"{key_prefix}_plate_photo_{record_token}",
        )
        if upload is not None:
            upload_bytes = upload.getvalue()
            upload_hash = hashlib.sha256(upload_bytes).hexdigest()
            result_key_hash = hashlib.sha256(f"{identity}|{registration}|{upload_hash}".encode("utf-8")).hexdigest()[:24]
            result_key = f"_rto_ocr_result_{result_key_hash}"
            preview_key = f"_rto_ocr_original_preview_{result_key_hash}"
            original_preview = st.session_state.get(preview_key)
            if original_preview is None:
                try:
                    # Keep a decoded display copy in session. Source upload bytes remain untouched.
                    original_preview = decode_original_photo_for_preview(upload_bytes)
                    st.session_state[preview_key] = original_preview
                except (PlateModelUnavailable, PlateImageInvalid) as preview_error:
                    st.warning(str(preview_error))
            if original_preview is not None:
                st.image(original_preview, caption="Original uploaded photo (unchanged)", width="stretch")
            cached_result = st.session_state.get(result_key)
            if not isinstance(cached_result, dict):
                try:
                    st.info("Processing Number Plate Photo...")
                    with st.spinner("Detecting plate → correcting orientation internally → recognizing characters → comparing customer record..."):
                        result = verify_plate_image(upload_bytes, registration)
                    cached_result = {**result, "upload_hash": upload_hash, "save_state": "not_required"}
                    if result.get("status") in {"Verified", "Mismatch"}:
                        st.session_state["_rto_ocr_authorized_identity"] = identity
                        ok, message = update_record(
                            record_id, entry_month, int(row_number), {"Plate Received": result["status"]}
                        )
                        if ok:
                            cached_result["save_state"] = "saved"
                            cached_result["save_message"] = message
                            plate_status = result["status"]
                        else:
                            cached_result["save_state"] = "failed"
                            cached_result["save_error"] = message
                            st.session_state.pop("_rto_ocr_authorized_identity", None)
                    st.session_state[result_key] = cached_result
                except PlateModelUnavailable as exc:
                    logging.exception("RTO OCR service unavailable for selected record %s", record_token)
                    cached_result = {"status": "Unavailable", "reason": str(exc), "upload_hash": upload_hash, "save_state": "not_required"}
                    st.session_state[result_key] = cached_result
                except PlateImageInvalid as exc:
                    cached_result = {"status": "Invalid", "reason": str(exc), "upload_hash": upload_hash, "save_state": "not_required"}
                    st.session_state[result_key] = cached_result
                except Exception as exc:
                    logging.exception("RTO plate OCR failed for selected record %s", record_token)
                    cached_result = {"status": "Unavailable", "reason": "Number plate verification failed safely. Contact Admin.", "upload_hash": upload_hash, "save_state": "not_required"}
                    st.session_state[result_key] = cached_result

            result_status = cached_result.get("status")
            crop_png = cached_result.get("plate_crop_png")
            if crop_png:
                image_col, detail_col = st.columns([1, 1])
                image_col.image(crop_png, caption="Detected number plate crop", use_container_width=True)
                detail_col.write(f"**Extracted Registration Number:** {cached_result.get('prediction') or 'Uncertain'}")
                detail_col.write(f"**Recognition Confidence:** {float(cached_result.get('confidence') or 0):.3f}")
                if cached_result.get("detection_confidence") is not None:
                    detail_col.write(f"**Plate Detection Confidence:** {float(cached_result['detection_confidence']):.3f}")
            if result_status == "Verified":
                if cached_result.get("save_state") == "saved":
                    plate_status = "Verified"
                    st.success("NUMBER PLATE VERIFIED SUCCESSFULLY · Google Sheets update confirmed.")
                else:
                    st.error("OCR matched, but Google Sheets did not confirm the save. Plate remains unverified.")
            elif result_status == "Mismatch":
                if cached_result.get("save_state") == "saved":
                    plate_status = "Mismatch"
                    st.caption("Google Sheets mismatch update confirmed.")
                else:
                    st.error("Mismatch was detected, but Google Sheets did not confirm the status update.")
            elif result_status == "Pending":
                st.warning(cached_result.get("reason", "Number Plate Not Clear – Please Upload a Clear Photo."))
                st.caption("Plate Received remains Pending; no verification status was written.")
            elif result_status == "Invalid":
                st.warning(cached_result.get("reason", "Invalid number plate image."))
            elif result_status == "Unavailable":
                st.error(cached_result.get("reason", "OCR service unavailable. Contact Admin."))
                if st.button("RETRY OCR SERVICE", key=f"{key_prefix}_ocr_service_retry_{record_token}"):
                    st.session_state.pop(result_key, None)
                    st.rerun()

            if cached_result.get("save_state") == "failed":
                st.error(f"Google Sheets save failed: {cached_result.get('save_error', 'Unknown error')}")
                if st.button("RETRY SAVE VERIFICATION RESULT", key=f"{key_prefix}_ocr_retry_{record_token}"):
                    ok, message = update_record(
                        record_id, entry_month, int(row_number), {"Plate Received": result_status}
                    )
                    if ok:
                        cached_result["save_state"] = "saved"
                        cached_result["save_message"] = message
                        st.session_state[result_key] = cached_result
                        plate_status = result_status
                        st.success("Verification status saved successfully.")
                        st.rerun()
                    else:
                        st.error(f"Retry failed: {message}")
        if plate_status == "Verified":
            st.success("Number Plate Verified Successfully")
        elif plate_status == "Mismatch":
            st.error("Registration Number Mismatch – Application Status remains locked.")

    # Stages 7–9: acknowledgement generation, physical handover confirmation, then RC unlock.
    st.divider()
    st.markdown("#### Stage 7–9 – Customer Physical Handover & Acknowledgement")
    st.write(f"**Plate Received:** {plate_status}  |  **Application Status:** {app_status or 'Pending'}  |  **Customer Received:** {customer_received}")
    if hsrp_status != "OK" or plate_status != "Verified" or app_status not in {"Submitted", "Data Already Submitted"}:
        st.info("Customer handover is locked until HSRP Upload = OK, Plate Received = Verified, and Application Status is completed.")
    elif customer_received == "Success":
        st.success("✓ CUSTOMER RECEIVED SUCCESS · Customer number plate handover successfully confirmed.")
    else:
        st.info("Confirm whether the customer has physically received the number plate.")
        if st.button("GENERATE CUSTOMER ACKNOWLEDGEMENT", type="primary", key=f"{key_prefix}_ack_generate_{record_token}"):
            try:
                pdf_bytes = build_customer_acknowledgement_pdf(record)
                st.session_state["_rto_ack_pdf_state"] = {"identity": identity, "pdf": pdf_bytes}
                st.session_state["_rto_ack_generated_identity"] = identity
                st.success("Customer Acknowledgement Form Ready for Printing")
            except Exception as exc:
                st.error(f"Acknowledgement PDF could not be generated: {exc}")
        ack_state = st.session_state.get("_rto_ack_pdf_state") or {}
        if ack_state.get("identity") == identity and ack_state.get("pdf"):
            st.download_button(
                "DOWNLOAD CUSTOMER ACKNOWLEDGEMENT PDF",
                data=ack_state["pdf"], file_name=f"RTO_Acknowledgement_{record_id}_{entry_month}.pdf",
                mime="application/pdf", key=f"{key_prefix}_ack_download_{record_token}",
            )
            st.caption("Print the PDF, obtain both physical signatures, and verify actual customer handover before confirming.")
            handover_confirmed = st.checkbox(
                "I confirm the customer physically received the number plate and both required signatures were completed.",
                key=f"{key_prefix}_handover_confirm_{record_token}",
            )
            if st.button("CONFIRM CUSTOMER RECEIVED", type="primary", disabled=not handover_confirmed,
                         key=f"{key_prefix}_handover_save_{record_token}"):
                st.session_state["_rto_handover_authorized_identity"] = identity
                ok, message = update_record(record_id, entry_month, int(row_number), {"Customer Received": "Success"})
                if ok:
                    st.success("✓ CUSTOMER RECEIVED SUCCESS · Customer number plate handover successfully confirmed.")
                    st.rerun()
                else:
                    st.session_state.pop("_rto_handover_authorized_identity", None)
                    st.error(f"Customer handover was not saved. RC Download remains locked: {message}")

    if rc_ready:
        st.success("RC Download Enabled")
    else:
        st.warning("RC Download Locked – HSRP = OK, Plate Received = Verified, Application Status completed, and Customer Received = Success are required.")

    if parse_record_date(record.get("RTO Record Date")) is None and _can_correct_date():
        with st.expander("Admin – Correct missing original RTO Record Date"):
            st.warning("Only enter a date when you can confirm it is the customer's original RTO record creation date. This is a manual correction, not a verified system date.")
            corrected_date = st.date_input("Original RTO Record Date", value=None, key=f"{key_prefix}_record_date_{record_token}")
            confirmed = st.checkbox("I confirm this is the original RTO record date", key=f"{key_prefix}_record_date_confirm_{record_token}")
            if st.button("SAVE CONFIRMED ORIGINAL DATE", key=f"{key_prefix}_record_date_save_{record_token}", disabled=not confirmed or corrected_date is None):
                ok, message = update_record(record_id, entry_month, int(row_number), {"RTO Record Date": corrected_date.isoformat()})
                if ok:
                    st.session_state.pop("_rto_generated_report", None)
                    st.success(message)
                    st.rerun()
                else:
                    st.error(message)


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
        "HSRP Pending", "Plate Received Pending", "Plate Received Mismatch",
        "Application Status Pending", "No Vehicle Data Follow-up", "Customer Received Pending", "RC Download Pending",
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
                render_record_editor(options[selected_id], update_record=st.session_state["_rto_update_callback"], key_prefix="rto_dashboard")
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


def render_rto_page(*, ensure_worksheet: Callable[[], tuple[bool, str]], read_records: Callable[..., pd.DataFrame], create_record: Callable[[Mapping[str, Any]], tuple[bool, str]], update_record: Callable[[str, str, int | None, Mapping[str, Any]], tuple[bool, str]]) -> None:
    st.session_state["_rto_update_callback"] = update_record
    st.markdown(
        "<div style='padding:18px 20px;border-radius:16px;background:linear-gradient(110deg,#17191f,#343840);border-left:6px solid #e31837;color:#fff;margin-bottom:14px;'>"
        "<div style='font-size:23px;font-weight:900;'>SELVA MOTORS · RTO</div>"
        "<div style='color:#e5e7eb;font-size:13px;'>Smart Registration Follow-up · Customer tracking through RC Download</div></div>",
        unsafe_allow_html=True,
    )
    # Opening the page never touches the RTO worksheet. Selecting a period is
    # an explicit action; if the session has no valid snapshot it loads one once.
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
                "HSRP Upload": "", "Plate Received": "Pending", "Application Status": "",
                "Customer Received": "Pending", "RC Download": "Pending",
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
                selected_month_id = st.session_state.get("_rto_month_selected_id", "")
                month_lookup = {record_identity(r): r for r in numbered_month_rows}
                if selected_month_id in month_lookup:
                    with st.expander(f"Continue monthly RTO record – {_record_label(month_lookup[selected_month_id])}", expanded=True):
                        render_record_editor(month_lookup[selected_month_id], update_record=update_record, key_prefix="rto_month")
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
        _dashboard(records, snapshot, read_records)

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
        try:
            _get_or_load_records(read_records, force=True)
            st.session_state.pop("_rto_search_result_ids", None)
            st.session_state.pop("_rto_search_context", None)
            st.session_state.pop("_rto_quick_search_open_id", None)
            st.success("RTO Search data refreshed. Run your month-wise search again.")
        except Exception as exc:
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
                search_records, search_snapshot = _get_or_load_records(read_records, force=False)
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
                    if st.session_state.get("_rto_quick_search_open_id") == selected_identity:
                        selected_record = next((record for record in matches if record_identity(record) == selected_identity), None)
                        if selected_record is not None:
                            st.markdown(f"### Customer RTO History · {period_label}")
                            st.caption(f"Verified identity: {period_label} + Bike Sales Number {selected_record.get('Bike Sales Number')} + worksheet row {selected_record.get('_row_number')}")
                            render_record_editor(selected_record, update_record=update_record, key_prefix="rto_quick_search")
                else:
                    st.warning("Search results are no longer present in the current snapshot. Refresh Search Data and search again.")
        else:
            st.warning("The RTO snapshot is no longer valid. Click Refresh Search Data, then run the search again; no global fallback is allowed.")
    elif search_context and not result_ids:
        period = parse_entry_month(search_context.get("entry_month"))
        if period:
            st.caption(f"No matching customer in {month_name(period[1])} {period[0]}. Other months were not searched.")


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
                    render_record_editor(lookup[selected_id], update_record=update_record, key_prefix="rto_report")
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

