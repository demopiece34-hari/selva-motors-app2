"""Read-only Job Card duplicate detection for SELVA MOTORS ERP.

The source is injected by the existing, permission-checked on-demand report
reader. This module has no Google Sheets write path and stores results only in
Streamlit's per-session memory.
"""
from __future__ import annotations

from collections import defaultdict
import re
import time
import uuid
from typing import Callable, Mapping, Any

import pandas as pd


# Every field below already exists in the current ``invoices`` worksheet schema.
# The worksheet does not currently store customer name/phone, KM, complaint text,
# or line-level spare descriptions, so this feature deliberately does not invent
# or display those fields.
JOBCARD_DUPLICATE_SOURCE_COLUMNS = [
    "Date",
    "Technician Name",
    "Invoice Number",
    "Job Card Number",
    "Registration Number",
    "Bike Model",
    "Service Type",
    "Labour Amount",
    "Spare Parts Count",
    "Spare Amount",
    "Oil Change Status",
    "Oil Amount",
    "Total Amount",
    "Status",
]

JOBCARD_DUPLICATE_DETAIL_COLUMNS = [
    "Job Card Number",
    "Date",
    "Registration Number",
    "Invoice Number",
    "Technician Name",
    "Bike Model",
    "Service Type",
    "Spare Parts Count",
    "Spare Amount",
    "Oil Change Status",
    "Oil Amount",
    "Labour Amount",
    "Total Amount",
    "Status",
]

SNAPSHOT_SESSION_KEY = "_jobcard_duplicate_snapshot"
RESULT_SESSION_KEY = "_jobcard_duplicate_result"
SNAPSHOT_TTL_SECONDS = 45.0


def normalize_duplicate_value(value: object) -> str:
    """Normalize case and whitespace only; retain punctuation and all characters."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).replace("\u00a0", " ").strip().upper()
    return re.sub(r"\s+", " ", text)


def build_duplicate_summary(frame: pd.DataFrame) -> pd.DataFrame:
    """Return one row per exact normalized (Registration, Job Card) pair >1."""
    columns = ["Registration Number", "Job Card Number", "Duplicate Record Count"]
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame(columns=columns)
    if not {"Registration Number", "Job Card Number"}.issubset(frame.columns):
        raise ValueError("Job Card source is missing Registration Number or Job Card Number.")

    counts: dict[tuple[str, str], int] = defaultdict(int)
    for _, row in frame.iterrows():
        registration = normalize_duplicate_value(row.get("Registration Number", ""))
        job_card = normalize_duplicate_value(row.get("Job Card Number", ""))
        if not registration or not job_card:
            continue
        counts[(registration, job_card)] += 1

    duplicates = [
        {
            "Registration Number": registration,
            "Job Card Number": job_card,
            "Duplicate Record Count": count,
        }
        for (registration, job_card), count in counts.items()
        if count > 1
    ]
    duplicates.sort(key=lambda item: (item["Registration Number"], item["Job Card Number"]))
    return pd.DataFrame(duplicates, columns=columns)


def filter_duplicate_summary(
    summary: pd.DataFrame,
    registration_number: str = "",
    job_card_number: str = "",
) -> pd.DataFrame:
    """Filter duplicate combinations by exact normalized values, never fuzzy."""
    if summary.empty:
        return summary.copy()
    registration = normalize_duplicate_value(registration_number)
    job_card = normalize_duplicate_value(job_card_number)
    result = summary.copy()
    if registration:
        result = result[result["Registration Number"].map(normalize_duplicate_value) == registration]
    if job_card:
        result = result[result["Job Card Number"].map(normalize_duplicate_value) == job_card]
    return result.reset_index(drop=True)


def records_for_duplicate_pair(
    frame: pd.DataFrame, registration_number: str, job_card_number: str
) -> pd.DataFrame:
    """Return every source row for exactly one normalized duplicate combination."""
    registration = normalize_duplicate_value(registration_number)
    job_card = normalize_duplicate_value(job_card_number)
    if not registration or not job_card or frame.empty:
        return pd.DataFrame(columns=[c for c in JOBCARD_DUPLICATE_DETAIL_COLUMNS if c in frame.columns])
    mask = (
        frame["Registration Number"].map(normalize_duplicate_value).eq(registration)
        & frame["Job Card Number"].map(normalize_duplicate_value).eq(job_card)
    )
    columns = [column for column in JOBCARD_DUPLICATE_DETAIL_COLUMNS if column in frame.columns]
    return frame.loc[mask, columns].copy().reset_index(drop=True)


def create_snapshot(frame: pd.DataFrame, owner_user_id: str, *, now: float | None = None) -> dict[str, Any]:
    """Create a session-owned in-memory snapshot; no persistence or sheet writes."""
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("Job Card refresh did not return a DataFrame.")
    required = {"Registration Number", "Job Card Number"}
    missing = sorted(required.difference(frame.columns))
    if missing:
        raise ValueError("Job Card source is missing required columns: " + ", ".join(missing))
    return {
        "snapshot_id": uuid.uuid4().hex,
        "owner_user_id": str(owner_user_id or "").strip().casefold(),
        "created_at": float(time.time() if now is None else now),
        "frame": frame.copy(deep=True),
    }


def validate_snapshot(snapshot: object, owner_user_id: str, *, now: float | None = None) -> tuple[bool, str]:
    if not isinstance(snapshot, dict):
        return False, "Search data not loaded. Click Refresh Search Data."
    if not snapshot.get("snapshot_id") or not isinstance(snapshot.get("frame"), pd.DataFrame):
        return False, "Search data is invalid. Click Refresh Search Data."
    owner = str(owner_user_id or "").strip().casefold()
    if not owner or snapshot.get("owner_user_id") != owner:
        return False, "Search data belongs to a different login. Click Refresh Search Data."
    current = float(time.time() if now is None else now)
    created = float(snapshot.get("created_at", 0) or 0)
    if created <= 0 or current < created or current - created > SNAPSHOT_TTL_SECONDS:
        return False, "Search data has expired. Click Refresh Search Data."
    required = {"Registration Number", "Job Card Number"}
    if not required.issubset(snapshot["frame"].columns):
        return False, "Search data schema is invalid. Click Refresh Search Data."
    return True, ""


def _current_user(st: Any) -> str:
    return str(st.session_state.get("user_id", "") or "").strip()


def render_jobcard_duplicate_finder(read_source: Callable[..., pd.DataFrame] | None) -> None:
    """Render the isolated read-only duplicate finder inside the Job Card page."""
    import streamlit as st

    st.divider()
    st.markdown(
        "<div style='font-size:22px;font-weight:900;color:#111827'>Job Card Duplicate Finder</div>"
        "<div style='font-size:13px;color:#64748b'>Exact matching by Registration Number + Job Card Number. Read-only.</div>",
        unsafe_allow_html=True,
    )

    with st.container(border=True):
        c_refresh, c_status = st.columns([1, 2], vertical_alignment="center")
        with c_refresh:
            refresh_clicked = st.button(
                "REFRESH SEARCH DATA", type="primary", use_container_width=True,
                key="jobcard_duplicate_refresh",
            )
        with c_status:
            current_snapshot = st.session_state.get(SNAPSHOT_SESSION_KEY)
            valid_before_refresh, reason_before_refresh = validate_snapshot(
                current_snapshot, _current_user(st)
            )
            if valid_before_refresh:
                st.caption("Search snapshot: Ready · " + str(current_snapshot.get("snapshot_id", ""))[:8])
            else:
                st.caption(reason_before_refresh)

        if refresh_clicked:
            # Clear prior data first. If the explicit read fails, never keep showing it.
            st.session_state.pop(SNAPSHOT_SESSION_KEY, None)
            st.session_state.pop(RESULT_SESSION_KEY, None)
            if read_source is None:
                st.error("Job Card search data reader is not configured. Contact Admin.")
            else:
                try:
                    with st.spinner("Refreshing existing Job Card records..."):
                        snapshot = refresh_jobcard_snapshot(read_source, _current_user(st))
                    st.session_state[SNAPSHOT_SESSION_KEY] = snapshot
                    refreshed = snapshot["frame"]
                    st.success(f"Search Data Refreshed Successfully · {len(refreshed):,} records loaded")
                    valid_before_refresh = True
                    current_snapshot = snapshot
                except Exception as exc:
                    st.error("Job Card search data could not be refreshed. No old data is being used.")
                    st.caption(f"Technical detail: {type(exc).__name__}: {exc}")

        registration_input, jobcard_input = st.columns(2)
        with registration_input:
            registration_query = st.text_input(
                "Registration Number", key="jobcard_duplicate_registration_search",
                placeholder="Example: TN51AB1234",
            )
        with jobcard_input:
            jobcard_query = st.text_input(
                "Job Card Number", key="jobcard_duplicate_number_search",
                placeholder="Example: JC001",
            )

        action_search, action_all = st.columns(2)
        with action_search:
            search_clicked = st.button("SEARCH DUPLICATES", use_container_width=True,
                                        key="jobcard_duplicate_search")
        with action_all:
            view_all_clicked = st.button("VIEW ALL DUPLICATE JOB CARDS", use_container_width=True,
                                         key="jobcard_duplicate_view_all")

        if search_clicked or view_all_clicked:
            snapshot = st.session_state.get(SNAPSHOT_SESSION_KEY)
            is_valid, invalid_reason = validate_snapshot(snapshot, _current_user(st))
            if not is_valid:
                st.session_state.pop(RESULT_SESSION_KEY, None)
                st.warning(invalid_reason)
            elif search_clicked and not (normalize_duplicate_value(registration_query) or normalize_duplicate_value(jobcard_query)):
                st.warning("Enter a Registration Number, a Job Card Number, or both before searching.")
            else:
                frame = snapshot["frame"]
                all_summary = build_duplicate_summary(frame)
                if search_clicked:
                    selected_summary = filter_duplicate_summary(
                        all_summary, registration_query, jobcard_query
                    )
                    action = "search"
                else:
                    selected_summary = all_summary
                    action = "all"
                st.session_state.pop("jobcard_duplicate_pair_select", None)
                st.session_state[RESULT_SESSION_KEY] = {
                    "snapshot_id": snapshot["snapshot_id"],
                    "action": action,
                    "summary": selected_summary,
                }

        result = st.session_state.get(RESULT_SESSION_KEY)
        snapshot = st.session_state.get(SNAPSHOT_SESSION_KEY)
        is_valid, invalid_reason = validate_snapshot(snapshot, _current_user(st))
        if result:
            if not is_valid or result.get("snapshot_id") != (snapshot or {}).get("snapshot_id"):
                st.session_state.pop(RESULT_SESSION_KEY, None)
                st.warning("Search result is no longer valid. Click Refresh Search Data and search again.")
            else:
                summary = result.get("summary")
                if not isinstance(summary, pd.DataFrame):
                    st.warning("Search result is invalid. Refresh Search Data and search again.")
                    st.session_state.pop(RESULT_SESSION_KEY, None)
                elif summary.empty:
                    st.info("No duplicate Job Cards found for this Registration Number and Job Card Number.")
                    st.metric("Duplicate combinations", 0)
                    st.metric("Matching job card records", 0)
                else:
                    total_combinations = len(summary)
                    total_records = int(summary["Duplicate Record Count"].sum())
                    m1, m2 = st.columns(2)
                    m1.metric("Duplicate combinations", f"{total_combinations:,}")
                    m2.metric("Matching job card records", f"{total_records:,}")
                    st.dataframe(summary, use_container_width=True, hide_index=True)
                    options = [
                        (str(row["Registration Number"]), str(row["Job Card Number"]))
                        for _, row in summary.iterrows()
                    ]
                    labels = [
                        f"{reg}  |  {job}  |  {int(summary.iloc[i]['Duplicate Record Count'])} records"
                        for i, (reg, job) in enumerate(options)
                    ]
                    selected_index = st.selectbox(
                        "Select duplicate combination to view every matching record",
                        options=list(range(len(options))),
                        format_func=lambda index: labels[index],
                        key="jobcard_duplicate_pair_select",
                    )
                    selected_reg, selected_job = options[int(selected_index)]
                    details = records_for_duplicate_pair(snapshot["frame"], selected_reg, selected_job)
                    details = details.rename(columns={"Date": "Job Card Date"})
                    st.markdown("**ALL MATCHING JOB CARD RECORDS**")
                    st.dataframe(details, use_container_width=True, hide_index=True)
                    st.caption(
                        f"Showing all {len(details):,} matching records for {selected_reg} + {selected_job}. "
                        "Only fields already stored in the current invoices worksheet are available."
                    )

    st.caption(
        "Read-only feature: duplicate checks run in application memory. No Google Sheets rows, "
        "columns, tabs, formats or values are created or modified."
    )


def refresh_jobcard_snapshot(
    read_source: Callable[..., pd.DataFrame], owner_user_id: str, *, now: float | None = None
) -> dict[str, Any]:
    """Perform exactly one explicit source read and construct a new session snapshot."""
    frame = read_source(force_refresh=True)
    return create_snapshot(frame, owner_user_id, now=now)
