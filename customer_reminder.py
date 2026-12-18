"""Simple five-column Customer Calling and Reminder Follow-up module.

Google Sheets is the only persistent store. One sheet row represents one reminder
interaction; repeated calls append another row with the same Customer ID.
"""
from __future__ import annotations

from datetime import date, datetime
from threading import RLock
from typing import Any, Callable
from uuid import uuid4
from zoneinfo import ZoneInfo
import html
import re

import pandas as pd
import streamlit as st

SHEET_NAME = "Customer Reminder"
COLUMNS = ["Customer ID", "Mobile Number", "Reminder Date", "Month & Year", "Calling User ID"]
IST = ZoneInfo("Asia/Kolkata")
_APPEND_LOCK = RLock()


def ist_today() -> date:
    return datetime.now(IST).date()


def generate_customer_id() -> str:
    """Create a permanent, high-entropy ID for a genuinely new customer."""
    return "CUST-" + uuid4().hex.upper()


def normalize_mobile_for_match(value: Any) -> str:
    """Comparison-only mobile normalization; never changes the stored value."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    return digits


def validate_mobile(value: Any) -> tuple[bool, str, str]:
    """Return (valid, message, dialable-number); preserves original elsewhere."""
    raw = str(value or "").strip()
    if not raw:
        return False, "Enter a mobile number.", ""
    if not re.fullmatch(r"\+?[0-9\s().-]+", raw):
        return False, "Mobile number contains unsupported characters.", ""
    digits = normalize_mobile_for_match(raw)
    if not 10 <= len(digits) <= 15:
        return False, "Enter a valid mobile number with 10 to 15 digits.", ""
    # India-friendly dialing: 10-digit numbers and 0-prefixed 11-digit numbers
    # receive +91; an existing 91 country prefix is retained. Other international
    # values retain their digits with a leading plus.
    if len(digits) == 10:
        dialable = "+91" + digits
    elif len(digits) == 11 and digits.startswith("0"):
        dialable = "+91" + digits[-10:]
    elif len(digits) == 12 and digits.startswith("91"):
        dialable = "+" + digits
    else:
        dialable = "+" + digits
    return True, "Mobile number is valid.", dialable


def reminder_values(customer_id: Any, mobile: Any, reminder_date: date | datetime | str | None,
                    calling_user_id: Any, *, close_without_followup: bool = False) -> dict[str, str]:
    """Build an exact five-field reminder row with validated canonical dates."""
    cid = str(customer_id or "").strip()
    user_id = str(calling_user_id or "").strip()
    original_mobile = str(mobile or "").strip()
    valid_mobile, message, _ = validate_mobile(original_mobile)
    if not cid:
        raise ValueError("Customer ID is required.")
    if not user_id:
        raise ValueError("Authenticated Calling User ID is unavailable. Please sign in again.")
    if not valid_mobile:
        raise ValueError(message)

    if close_without_followup:
        iso_date = ""
        month_year = ""
    else:
        if reminder_date is None or str(reminder_date).strip() == "":
            raise ValueError("Select a Reminder Date or deliberately close the reminder.")
        if isinstance(reminder_date, datetime):
            parsed = reminder_date.date()
        elif isinstance(reminder_date, date):
            parsed = reminder_date
        else:
            try:
                parsed = date.fromisoformat(str(reminder_date).strip())
            except ValueError as exc:
                raise ValueError("Reminder Date must be a valid date.") from exc
        iso_date = parsed.isoformat()
        month_year = parsed.strftime("%Y-%m")

    return {
        "Customer ID": cid,
        "Mobile Number": original_mobile,
        "Reminder Date": iso_date,
        "Month & Year": month_year,
        "Calling User ID": user_id,
    }


def records_from_frame(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """Convert a five-column snapshot to records retaining physical worksheet rows."""
    physical_rows = list(frame.attrs.get("worksheet_row_numbers", []))
    records: list[dict[str, Any]] = []
    for index, (_, row) in enumerate(frame.iterrows()):
        item = {column: str(row.get(column, "") or "").strip() for column in COLUMNS}
        item["_worksheet_row"] = physical_rows[index] if index < len(physical_rows) else index + 2
        item["_entry_order"] = index
        records.append(item)
    return records


def latest_per_customer(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Latest interaction per customer by actual sheet row, not date or index."""
    latest: dict[str, dict[str, Any]] = {}
    for record in sorted(records, key=lambda r: int(r.get("_worksheet_row", 0))):
        customer_id = str(record.get("Customer ID", "")).strip()
        if customer_id:
            latest[customer_id] = record
    return sorted(latest.values(), key=lambda r: int(r.get("_worksheet_row", 0)), reverse=True)


def search_customer_records(records: list[dict[str, Any]], search_type: str, query: Any) -> list[dict[str, Any]]:
    """Search IDs/mobile values as exact strings; multiple customer IDs are retained."""
    value = str(query or "").strip()
    if not value:
        return []
    if search_type == "Customer ID":
        target = value.casefold()
        candidate_ids = {
            str(r.get("Customer ID", "")).strip()
            for r in records
            if str(r.get("Customer ID", "")).strip().casefold() == target
        }
    elif search_type == "Mobile Number":
        target = normalize_mobile_for_match(value)
        candidate_ids = {
            str(r.get("Customer ID", "")).strip()
            for r in records
            if target and normalize_mobile_for_match(r.get("Mobile Number")) == target
        }
    else:
        raise ValueError("Search type must be Customer ID or Mobile Number.")
    # A historical phone match identifies candidate Customer IDs, but the result
    # must display each candidate's latest interaction/current mobile number.
    return [r for r in latest_per_customer(records) if r["Customer ID"] in candidate_ids]


def active_reminders(records: list[dict[str, Any]], selected_month: str | None = None) -> dict[str, list[dict[str, Any]]]:
    """Categorize latest reminder per customer using IST date and optional YYYY-MM."""
    today = ist_today()
    result = {"Overdue Reminders": [], "Today's Reminders": [], "Upcoming Reminders": []}
    for record in latest_per_customer(records):
        raw_date = str(record.get("Reminder Date", "")).strip()
        if not raw_date:  # latest blank-date row deliberately closes active follow-up
            continue
        try:
            due_date = date.fromisoformat(raw_date)
        except ValueError:
            continue
        if selected_month and str(record.get("Month & Year", "")).strip() != selected_month:
            continue
        if due_date < today:
            result["Overdue Reminders"].append(record)
        elif due_date == today:
            result["Today's Reminders"].append(record)
        else:
            result["Upcoming Reminders"].append(record)
    return result


def history_for_customer(records: list[dict[str, Any]], customer_id: str) -> list[dict[str, Any]]:
    target = str(customer_id or "").strip().casefold()
    matches = [r for r in records if str(r.get("Customer ID", "")).strip().casefold() == target]
    def chronological_key(record):
        raw = str(record.get("Reminder Date", "")).strip()
        try:
            parsed = date.fromisoformat(raw)
            return (0, parsed, int(record.get("_worksheet_row", 0)))
        except ValueError:
            return (1, date.max, int(record.get("_worksheet_row", 0)))
    return sorted(matches, key=chronological_key)


def _tel_link(mobile: str, *, label: str = "Call Customer") -> None:
    valid, message, dialable = validate_mobile(mobile)
    if not valid:
        st.warning(message)
        return
    escaped = html.escape(dialable, quote=True)
    st.markdown(
        f'<a href="tel:{escaped}" style="display:block;text-align:center;padding:13px 16px;'
        'border-radius:12px;background:#e31837;color:white;font-weight:800;text-decoration:none;">'
        f'☎ {html.escape(label)}</a>',
        unsafe_allow_html=True,
    )


def _snapshot(read_records: Callable[..., pd.DataFrame], *, refresh: bool = False) -> tuple[list[dict[str, Any]], str]:
    frame = read_records(force_refresh=refresh)
    stamp = str(frame.attrs.get("sheets_fetched_at", "") or "")
    return records_from_frame(frame), stamp


def _render_reminder_editor(customer_id: str, mobile: str, append_record: Callable[[dict[str, str]], tuple[bool, str]], current_user_id: str,
                            *, key_prefix: str) -> None:
    st.markdown("#### After Call – Save Reminder")
    customer_key = re.sub(r"[^A-Za-z0-9]", "", str(customer_id))[-18:] or "customer"
    st.text_input("Customer ID", value=customer_id, disabled=True, key=f"{key_prefix}_customer_id_{customer_key}")
    st.text_input("Mobile Number", value=mobile, disabled=True, key=f"{key_prefix}_mobile_{customer_key}")
    close_without = st.checkbox("Close without another follow-up", key=f"{key_prefix}_close_{customer_key}")
    selected_date = None
    if not close_without:
        selected_date = st.date_input("Reminder Date", value=ist_today(), key=f"{key_prefix}_date_{customer_key}")
    st.caption(f"Calling User ID: {current_user_id or 'Not available'}")
    if st.button("Save Reminder", type="primary", use_container_width=True, key=f"{key_prefix}_save_{customer_key}"):
        try:
            row = reminder_values(customer_id, mobile, selected_date, current_user_id, close_without_followup=close_without)
        except ValueError as exc:
            st.error(str(exc))
            return
        # The lock only serializes submissions in this Python process. This feature
        # uses append-only rows and has no update race; it is not a distributed lock.
        with _APPEND_LOCK:
            ok, message = append_record(row)
        if ok:
            notice = (f"Reminder saved successfully for {row['Reminder Date']}."
                      if row["Reminder Date"] else "Reminder history saved; active follow-up closed.")
            st.session_state["_cr_success_notice"] = notice
            st.session_state["_cr_last_saved_customer_id"] = customer_id
            st.session_state["_cr_last_saved_mobile"] = mobile
            st.rerun()
        else:
            st.error("Reminder could not be saved. No success was recorded.")
            st.caption(str(message))


def render_customer_calling_page(*, read_records: Callable[..., pd.DataFrame], append_record: Callable[[dict[str, str]], tuple[bool, str]], current_user_id: str) -> None:
    notice = st.session_state.pop("_cr_success_notice", None)
    if notice:
        st.success(notice)
    st.markdown("### Customer Calling")
    st.caption("Enter or find a customer, open the mobile dialer, return here and save the next reminder date.")
    new_tab, existing_tab = st.tabs(["New Customer Call", "Existing Customer Search"])

    with new_tab:
        st.markdown("#### New Customer")
        mobile = st.text_input("Mobile Number", key="_cr_new_mobile", placeholder="Enter customer mobile number")
        valid, validation_message, dialable = validate_mobile(mobile)
        if mobile.strip():
            if valid:
                st.session_state["_cr_new_mobile_valid"] = mobile.strip()
                if st.session_state.get("_cr_new_customer_mobile_key") != normalize_mobile_for_match(mobile):
                    st.session_state["_cr_new_customer_mobile_key"] = normalize_mobile_for_match(mobile)
                    st.session_state["_cr_new_customer_id"] = generate_customer_id()
                customer_id = st.session_state.get("_cr_new_customer_id", "")
                st.info(f"New Customer ID: **{customer_id}**")
                _tel_link(mobile)
                st.caption("For a returning customer, search under Existing Customer first. The same mobile number can belong to multiple Customer IDs; do not reuse an ID unless you have selected the correct customer.")
                st.caption("The dialer opens after you tap Call Customer. Return here after the call and select the next reminder date.")
                if st.button("This is a different customer – Generate Separate Customer ID", key="_cr_separate_id"):
                    st.session_state["_cr_new_customer_id"] = generate_customer_id()
                    st.rerun()
                _render_reminder_editor(customer_id, mobile.strip(), append_record, current_user_id, key_prefix="_cr_new")
            else:
                st.warning(validation_message)
        else:
            st.info("Enter the customer's mobile number to prepare a new customer call.")

    with existing_tab:
        st.markdown("#### Search Existing Customer")
        search_type = st.selectbox("Search By", ["Customer ID", "Mobile Number"], key="_cr_existing_search_type")
        query = st.text_input("Customer ID / Mobile Number", key="_cr_existing_query")
        if st.button("Search Existing Customer", key="_cr_existing_search", use_container_width=True):
            if not query.strip():
                st.error("Enter a Customer ID or mobile number.")
                st.session_state.pop("_cr_existing_matches", None)
            else:
                try:
                    records, refreshed = _snapshot(read_records)
                    matches = search_customer_records(records, search_type, query)
                    st.session_state["_cr_existing_matches"] = matches
                    st.session_state["_cr_existing_snapshot_time"] = refreshed
                    st.session_state.pop("_cr_existing_selected_id", None)
                except Exception as exc:
                    st.error("Customer Reminder data could not be loaded.")
                    st.caption(str(exc))
        matches = st.session_state.get("_cr_existing_matches", [])
        if matches:
            if len(matches) == 1:
                selected = matches[0]
                selected_id = selected["Customer ID"]
                st.success(f"Customer found: {selected_id}")
            else:
                st.warning("More than one customer matches this mobile number. Select the correct Customer ID.")
                options = {f"{r['Customer ID']} — {r['Mobile Number']} — last reminder {r['Reminder Date'] or 'Closed'}": r
                           for r in matches}
                label = st.selectbox("Select the correct customer", list(options), key="_cr_existing_choice")
                selected = options[label]
                selected_id = selected["Customer ID"]
            if selected_id:
                st.session_state["_cr_existing_selected_id"] = selected_id
                st.write(f"**Customer ID:** {selected_id}")
                st.write(f"**Mobile Number:** {selected['Mobile Number']}")
                _tel_link(selected["Mobile Number"])
                _render_reminder_editor(selected_id, selected["Mobile Number"], append_record, current_user_id, key_prefix="_cr_existing")
        elif "_cr_existing_matches" in st.session_state:
            st.info("No matching customer found. No Google Sheets data was changed. Use New Customer Call if this is a new customer.")


def render_customer_reminder_list(*, read_records: Callable[..., pd.DataFrame], append_record: Callable[[dict[str, str]], tuple[bool, str]]) -> None:
    notice = st.session_state.pop("_cr_success_notice", None)
    if notice:
        st.success(notice)
    st.markdown("### Customer Reminder List")
    st.caption("The latest row for each Customer ID is the active reminder. The page loads one snapshot only when needed.")

    def load_snapshot(*, refresh: bool) -> None:
        try:
            records, stamp = _snapshot(read_records, refresh=refresh)
            st.session_state["_cr_list_records"] = records
            st.session_state["_cr_list_refreshed"] = stamp
            st.session_state["_cr_list_valid"] = True
        except Exception as exc:
            st.session_state["_cr_list_valid"] = False
            st.error("Reminder list could not be loaded.")
            st.caption(str(exc))

    # Opening the Reminder List loads one range only if there is no valid page
    # snapshot. A normal Streamlit rerun reuses this per-session snapshot.
    if not st.session_state.get("_cr_list_valid"):
        load_snapshot(refresh=False)

    if st.button("Manual Refresh", use_container_width=True, key="_cr_refresh_reminders"):
        load_snapshot(refresh=True)
    if not st.session_state.get("_cr_list_valid"):
        st.info("Reminder data is not currently available. Use Manual Refresh after checking the worksheet setup.")
        return

    records = st.session_state.get("_cr_list_records", [])
    st.caption(f"Last refreshed: {st.session_state.get('_cr_list_refreshed') or 'Unknown'}")
    today = ist_today()
    month_names = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
    year_values = {today.year + offset for offset in range(-5, 6)}
    for record in records:
        stored = str(record.get("Month & Year", "")).strip()
        if re.fullmatch(r"\d{4}-\d{2}", stored):
            year_values.add(int(stored[:4]))
    month_col, year_col = st.columns(2)
    with month_col:
        selected_month_number = st.selectbox("Select Month", list(range(1, 13)), index=today.month - 1,
                                             format_func=lambda value: month_names[value - 1], key="_cr_reminder_month_filter")
    sorted_years = sorted(year_values)
    with year_col:
        selected_year = st.selectbox("Select Year", sorted_years, index=sorted_years.index(today.year), key="_cr_reminder_year_filter")
    selected_month = f"{selected_year:04d}-{selected_month_number:02d}"
    categories = active_reminders(records, selected_month)
    st.markdown(f"#### Reminders – {month_names[selected_month_number - 1]} {selected_year}")
    for title, items in categories.items():
        with st.expander(f"{title} ({len(items)})", expanded=(title != "Upcoming Reminders")):
            if items:
                st.dataframe(pd.DataFrame([{k: r.get(k, "") for k in COLUMNS} for r in items]), use_container_width=True, hide_index=True)
            else:
                st.info("No reminders in this category.")

    active = [r for items in categories.values() for r in items]
    if active:
        options = {f"{r['Customer ID']} — {r['Mobile Number']} — {r['Reminder Date']}": r for r in active}
        label = st.selectbox("Select customer reminder", list(options), key="_cr_active_selection")
        selected = options[label]
        st.write(f"**Customer ID:** {selected['Customer ID']}  ")
        st.write(f"**Mobile Number:** {selected['Mobile Number']}  ")
        st.write(f"**Reminder Date:** {selected['Reminder Date']}  ")
        st.write(f"**Calling User ID:** {selected['Calling User ID']}")
        _tel_link(selected["Mobile Number"])
        _render_reminder_editor(selected["Customer ID"], selected["Mobile Number"],
                                append_record,
                                str(st.session_state.get("user_id", "") or ""), key_prefix="_cr_list")

    st.divider()
    st.markdown("#### Customer Reminder History")
    history_customer_id = st.text_input("Search Customer ID for History", key="_cr_history_customer_id")
    if st.button("View Reminder History", key="_cr_view_history", use_container_width=True):
        if not history_customer_id.strip():
            st.error("Enter a Customer ID.")
        else:
            history = history_for_customer(records, history_customer_id)
            st.session_state["_cr_history_records"] = history
            st.session_state["_cr_history_selected_id"] = history_customer_id.strip()
    if st.session_state.get("_cr_history_selected_id"):
        history = st.session_state.get("_cr_history_records", [])
        if history:
            st.caption(f"Reminder history for {st.session_state['_cr_history_selected_id']} – oldest to newest")
            st.dataframe(pd.DataFrame([{k: r.get(k, "") for k in COLUMNS} for r in history]), use_container_width=True, hide_index=True)
        else:
            st.info("No reminder history found for this Customer ID.")
