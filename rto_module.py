"""SELVA MOTORS RTO follow-up page and on-demand report UI.

The Google Sheets RTO schema is intentionally fixed at nine columns. No audit,
created/updated timestamps, attachments, or derived overall-status columns are stored.
"""
from __future__ import annotations

from typing import Callable, Mapping, Any
import pandas as pd

try:
    import streamlit as st
except Exception:  # allow pure rule tests without Streamlit installed
    st = None

RTO_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number", "HSRP Upload",
    "Application Status", "RC Download",
]
HSRP_OPTIONS = ["Pending", "OK"]
APPLICATION_OPTIONS = ["Submitted", "Data Already Submitted", "No Vehicle Data"]
RC_OPTIONS = ["Pending", "OK"]
SEARCH_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number",
]


def _clean(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _can_correct_registration() -> bool:
    """Existing Registration Number values may be corrected by Admin/Manager."""
    if st is None:
        return False
    role = str(st.session_state.get("role", ""))
    access = st.session_state.get("_employee_access", {}) or {}
    permissions = set(access.get("permissions", []))
    return role in {"Admin", "Manager", "Super Admin"} or "rto_registration_correction" in permissions


def pending_fields(record: Mapping[str, Any]) -> list[str]:
    pending: list[str] = []
    for column in (
        "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number",
    ):
        if not _clean(record.get(column)):
            pending.append(column)
    if _clean(record.get("HSRP Upload")).casefold() != "ok":
        pending.append("HSRP Upload")
    application = _clean(record.get("Application Status"))
    if not application:
        pending.append("Application Status")
    elif application == "No Vehicle Data":
        pending.append("Application Status (No Vehicle Data)")
    elif application not in {"Submitted", "Data Already Submitted"}:
        pending.append("Application Status")
    if _clean(record.get("RC Download")).casefold() != "ok":
        pending.append("RC Download")
    return pending


def is_completed(record: Mapping[str, Any]) -> bool:
    return not pending_fields(record) and _clean(record.get("Application Status")) in {
        "Submitted", "Data Already Submitted"
    }


def pending_counts(records: list[Mapping[str, Any]]) -> dict[str, int]:
    """Calculate report category counts from the nine stored fields only."""
    return {
        "Chassis Pending": sum(not _clean(row.get("Chassis Number")) for row in records),
        "Application Number Pending": sum(not _clean(row.get("VAHAN Application Number")) for row in records),
        "Registration Number Pending": sum(not _clean(row.get("Registration Number")) for row in records),
        "HSRP Pending": sum(_clean(row.get("HSRP Upload")).casefold() != "ok" for row in records),
        "Application Status Pending": sum(
            _clean(row.get("Application Status")) not in {"Submitted", "Data Already Submitted"}
            for row in records
        ),
        "RC Download Pending": sum(_clean(row.get("RC Download")).casefold() != "ok" for row in records),
    }


def _records_from_frame(frame: pd.DataFrame) -> list[dict[str, Any]]:
    if frame is None or frame.empty:
        return []
    out = []
    for _, row in frame.iterrows():
        item = {column: _clean(row.get(column, "")) for column in RTO_COLUMNS}
        if item["Bike Sales Number"]:
            item["_row_number"] = int(row.name) + 2
            out.append(item)
    return out


def _find_matches(records: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    needle = _clean(query).casefold()
    if not needle:
        return []
    return [row for row in records if any(needle in _clean(row.get(column)).casefold() for column in SEARCH_COLUMNS)]


def _record_label(record: Mapping[str, Any]) -> str:
    return " · ".join(part for part in [
        _clean(record.get("Bike Sales Number")), _clean(record.get("Customer Name")),
        _clean(record.get("Phone Number")),
    ] if part)


def render_record_editor(record: Mapping[str, Any], *, update_record: Callable[[str, Mapping[str, Any]], tuple[bool, str]], key_prefix: str) -> None:
    """Render a partial-update form. Empty text fields never erase saved values."""
    record_id = _clean(record.get("Bike Sales Number"))
    if not record_id:
        st.error("RTO record ID is missing. Search the customer again.")
        return
    st.markdown(f"**Customer:** {_record_label(record)}")
    st.caption(f"Google Sheets row: {record.get('_row_number', 'verified by record ID')}")
    fields = pending_fields(record)
    if is_completed(record):
        st.success("RTO Registration Completed · Registration Number saved · HSRP OK · RC Download OK")
    else:
        st.warning("Pending: " + (", ".join(fields) if fields else "Review required"))

    existing_registration = _clean(record.get("Registration Number"))
    registration_disabled = bool(existing_registration) and not _can_correct_registration()
    if registration_disabled:
        st.caption("Registration Number already exists. Only Admin / Manager or an employee with RTO correction permission can change it.")

    with st.form(f"{key_prefix}_edit_{record_id}"):
        c1, c2 = st.columns(2)
        name = c1.text_input("Customer Name", value=_clean(record.get("Customer Name")), key=f"{key_prefix}_name_{record_id}")
        phone = c2.text_input("Phone Number", value=_clean(record.get("Phone Number")), key=f"{key_prefix}_phone_{record_id}")
        st.markdown("**Step 2 – Chassis Number**")
        chassis = st.text_input("Chassis Number", value=_clean(record.get("Chassis Number")), key=f"{key_prefix}_chassis_{record_id}")
        st.markdown("**Step 3 – VAHAN Application Number**")
        application_number = st.text_input("VAHAN Application Number", value=_clean(record.get("VAHAN Application Number")), key=f"{key_prefix}_appno_{record_id}")
        st.markdown("**Step 4 – Registration Number**")
        registration_number = st.text_input(
            "Registration Number", value=existing_registration, disabled=registration_disabled,
            placeholder="Enter when received from VAHAN / RTO", key=f"{key_prefix}_regno_{record_id}",
        )

        s1, s2, s3 = st.columns(3)
        hsrp_current = _clean(record.get("HSRP Upload"))
        app_current = _clean(record.get("Application Status"))
        rc_current = _clean(record.get("RC Download"))
        st.markdown("**Step 5 – HSRP Upload Status**")
        hsrp_choice = s1.selectbox("HSRP Upload", HSRP_OPTIONS, index=(HSRP_OPTIONS.index(hsrp_current) if hsrp_current in HSRP_OPTIONS else None), placeholder="Select HSRP status", key=f"{key_prefix}_hsrp_{record_id}")
        st.markdown("**Step 6 – Application Status**")
        app_choice = s2.selectbox("Application Status", APPLICATION_OPTIONS, index=(APPLICATION_OPTIONS.index(app_current) if app_current in APPLICATION_OPTIONS else None), placeholder="Select application status", key=f"{key_prefix}_appstatus_{record_id}")
        st.markdown("**Step 7 – RC Download Status**")
        rc_choice = s3.selectbox("RC Download", RC_OPTIONS, index=(RC_OPTIONS.index(rc_current) if rc_current in RC_OPTIONS else None), placeholder="Select RC status", key=f"{key_prefix}_rc_{record_id}")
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
        for column, choice in (("HSRP Upload", hsrp_choice), ("Application Status", app_choice), ("RC Download", rc_choice)):
            if choice is not None and choice != _clean(record.get(column)):
                changes[column] = choice
        if not changes:
            st.info("No changes detected. Existing values were kept.")
        else:
            ok, message = update_record(record_id, changes)
            if ok:
                st.success(message)
                st.caption("Saved fields: " + ", ".join(changes.keys()))
                st.rerun()
            else:
                st.error(f"Update failed: {message}")


def render_rto_page(*, ensure_worksheet: Callable[[], tuple[bool, str]], read_records: Callable[..., pd.DataFrame], create_record: Callable[[Mapping[str, Any]], tuple[bool, str]], update_record: Callable[[str, Mapping[str, Any]], tuple[bool, str]]) -> None:
    st.markdown(
        "<div style='padding:18px 20px;border-radius:16px;background:linear-gradient(110deg,#17191f,#343840);border-left:6px solid #e31837;color:#fff;margin-bottom:14px;'>"
        "<div style='font-size:23px;font-weight:900;'>SELVA MOTORS · RTO</div>"
        "<div style='color:#e5e7eb;font-size:13px;'>Registration Follow-up · Step-by-step customer tracking</div></div>",
        unsafe_allow_html=True,
    )
    ready, setup_message = ensure_worksheet()
    if not ready:
        st.error(f"RTO worksheet is not ready: {setup_message}")
        return

    st.subheader("1. New Customer – Initial Entry")
    with st.form("rto_new_customer_form", clear_on_submit=True):
        c1, c2, c3 = st.columns(3)
        bike_no = c1.text_input("Bike Sales Number / Serial No", placeholder="SM001")
        customer = c2.text_input("Customer Name")
        phone = c3.text_input("Phone Number", placeholder="10-digit mobile number")
        create = st.form_submit_button("SAVE INITIAL CUSTOMER", type="primary", use_container_width=True)
    if create:
        new_record = {
            "Bike Sales Number": _clean(bike_no), "Customer Name": _clean(customer), "Phone Number": _clean(phone),
            "Chassis Number": "", "VAHAN Application Number": "", "Registration Number": "",
            "HSRP Upload": "", "Application Status": "", "RC Download": "",
        }
        missing = [field for field in ("Bike Sales Number", "Customer Name", "Phone Number") if not new_record[field]]
        if missing:
            st.error("Enter all initial fields: " + ", ".join(missing))
        else:
            ok, message = create_record(new_record)
            if ok:
                st.success(message)
                st.session_state["_rto_selected_id"] = new_record["Bike Sales Number"]
                st.session_state["_rto_search_query"] = new_record["Bike Sales Number"]
                st.session_state["_rto_search_ids"] = [new_record["Bike Sales Number"]]
            else:
                st.error(message)

    st.divider()
    st.subheader("2. Search Existing Customer & Continue Entry")
    q1, q2 = st.columns([4, 1])
    query = q1.text_input(
        "Search Bike Sales Number / Name / Phone / Chassis / VAHAN Application Number / Registration Number",
        value=st.session_state.get("_rto_search_query", ""), key="rto_search_input",
    )
    if q2.button("SEARCH", type="primary", use_container_width=True):
        try:
            frame = read_records(force_refresh=True)
            matches = _find_matches(_records_from_frame(frame), query)
            st.session_state["_rto_search_query"] = query
            st.session_state["_rto_search_ids"] = [row["Bike Sales Number"] for row in matches]
            st.session_state["_rto_selected_id"] = matches[0]["Bike Sales Number"] if len(matches) == 1 else ""
            st.session_state.pop("rto_match_select", None)
            st.session_state["_rto_search_error"] = ""
        except Exception as exc:
            st.session_state["_rto_search_error"] = f"{type(exc).__name__}: {exc}"
            st.session_state["_rto_search_ids"] = []
    error = st.session_state.get("_rto_search_error", "")
    if error:
        st.error(f"Search failed: {error}")
    ids = st.session_state.get("_rto_search_ids", [])
    if ids:
        try:
            records = _records_from_frame(read_records(force_refresh=False))
            indexed = {row["Bike Sales Number"]: row for row in records}
            available_ids = [record_id for record_id in ids if record_id in indexed]
            if available_ids:
                selected = st.selectbox(
                    "Matching customer records", available_ids,
                    index=(available_ids.index(st.session_state.get("_rto_selected_id")) if st.session_state.get("_rto_selected_id") in available_ids else 0),
                    format_func=lambda value: _record_label(indexed[value]), key="rto_match_select",
                )
                st.session_state["_rto_selected_id"] = selected
                render_record_editor(indexed[selected], update_record=update_record, key_prefix="rto_page")
            else:
                st.info("No matching RTO records. Search again or create a new customer.")
        except Exception as exc:
            st.error(f"Could not load selected customer: {type(exc).__name__}: {exc}")
    elif st.session_state.get("_rto_search_query"):
        st.info("No matching customer found. Search does not create records; use Initial Entry to create a new customer.")


def render_rto_reports(*, ensure_worksheet: Callable[[], tuple[bool, str]], read_records: Callable[..., pd.DataFrame], update_record: Callable[[str, Mapping[str, Any]], tuple[bool, str]]) -> None:
    st.subheader("RTO Reports")
    st.caption("RTO worksheet-இல் உள்ள 9 columns-ஐ மட்டும் வாசித்து Pending / Completed கணக்கிடப்படுகிறது.")
    ready, setup_message = ensure_worksheet()
    if not ready:
        st.error(f"RTO worksheet is not ready: {setup_message}")
        return
    force = st.button("REFRESH RTO REPORTS", key="rto_reports_refresh", type="primary")
    try:
        records = _records_from_frame(read_records(force_refresh=force))
    except Exception as exc:
        st.error(f"RTO report read failed: {type(exc).__name__}: {exc}")
        return

    pending = [row for row in records if not is_completed(row)]
    completed = [row for row in records if is_completed(row)]
    counts = pending_counts(records)
    filter_choices = [
        "All Records", "All Pending", "Chassis Pending", "Application Number Pending",
        "Registration Number Pending", "HSRP Pending", "Application Status Pending", "RC Download Pending", "Completed",
    ]
    st.session_state.setdefault("rto_report_filter", "All Pending")
    count_buttons = [("All Pending", len(pending))] + list(counts.items())
    for start in range(0, len(count_buttons), 3):
        metric_cols = st.columns(3)
        for metric_col, (filter_name, count) in zip(metric_cols, count_buttons[start:start + 3]):
            if metric_col.button(f"{filter_name} · {count}", key=f"rto_filter_count_{filter_name}", use_container_width=True):
                st.session_state["rto_report_filter"] = filter_name

    f1, f2 = st.columns([2, 3])
    selected_filter = f1.selectbox("RTO Report Filter", filter_choices, key="rto_report_filter")
    search = f2.text_input("Search RTO Reports", key="rto_report_search")

    def filter_match(row: Mapping[str, Any]) -> bool:
        if selected_filter == "All Pending" and is_completed(row):
            return False
        if selected_filter == "Completed" and not is_completed(row):
            return False
        checks = {
            "Chassis Pending": not _clean(row.get("Chassis Number")),
            "Application Number Pending": not _clean(row.get("VAHAN Application Number")),
            "Registration Number Pending": not _clean(row.get("Registration Number")),
            "HSRP Pending": _clean(row.get("HSRP Upload")).casefold() != "ok",
            "Application Status Pending": _clean(row.get("Application Status")) not in {"Submitted", "Data Already Submitted"},
            "RC Download Pending": _clean(row.get("RC Download")).casefold() != "ok",
        }
        return checks.get(selected_filter, True)

    filtered = [row for row in records if filter_match(row)]
    if _clean(search):
        filtered = _find_matches(filtered, search)
    st.caption(f"Showing {len(filtered)} of {len(records)} records · {len(pending)} pending · {len(completed)} completed")
    if filtered:
        display = [{**{column: row.get(column, "") for column in RTO_COLUMNS}, "Pending Field Names": ", ".join(pending_fields(row)) or "—"} for row in filtered]
        st.dataframe(pd.DataFrame(display), use_container_width=True, hide_index=True)
        st.markdown("**Open a customer record to continue follow-up**")
        for i, row in enumerate(filtered):
            label = f"{_record_label(row)} · {'Completed' if is_completed(row) else 'Pending'}"
            if st.button(label, key=f"rto_report_open_{i}_{row['Bike Sales Number']}", use_container_width=True):
                st.session_state["_rto_report_selected_id"] = row["Bike Sales Number"]
        selected_id = st.session_state.get("_rto_report_selected_id", "")
        if selected_id and selected_id in {row["Bike Sales Number"] for row in records}:
            selected_record = next(row for row in records if row["Bike Sales Number"] == selected_id)
            with st.expander(f"Continue RTO follow-up – {selected_id}", expanded=True):
                render_record_editor(selected_record, update_record=update_record, key_prefix="rto_report")
    else:
        st.info("No records match this RTO report filter.")
