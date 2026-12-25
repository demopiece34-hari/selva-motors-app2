from __future__ import annotations

import pandas as pd

from jobcard_duplicate_finder import (
    JOBCARD_DUPLICATE_SOURCE_COLUMNS,
    build_duplicate_summary,
    filter_duplicate_summary,
    normalize_duplicate_value,
    records_for_duplicate_pair,
    refresh_jobcard_snapshot,
    validate_snapshot,
)


def _frame(rows):
    frame = pd.DataFrame(rows)
    for column in JOBCARD_DUPLICATE_SOURCE_COLUMNS:
        if column not in frame:
            frame[column] = ""
    return frame[JOBCARD_DUPLICATE_SOURCE_COLUMNS]


def _row(reg, job, *, date="25-12-2026", technician="Tech A", invoice="INV-1"):
    return {
        "Date": date,
        "Technician Name": technician,
        "Invoice Number": invoice,
        "Job Card Number": job,
        "Registration Number": reg,
        "Bike Model": "Splendor Plus",
        "Service Type": "Paid",
        "Labour Amount": "500",
        "Spare Parts Count": "2",
        "Spare Amount": "300",
        "Oil Change Status": "YES",
        "Oil Amount": "200",
        "Total Amount": "1000",
        "Status": "Completed",
    }


def test_same_registration_and_job_card_pair_shows_all_records():
    frame = _frame([
        _row("TN51AB1234", "JC001", invoice="INV-1"),
        _row("TN51AB1234", "JC001", invoice="INV-2"),
    ])
    summary = build_duplicate_summary(frame)
    assert len(summary) == 1
    assert summary.iloc[0]["Duplicate Record Count"] == 2
    details = records_for_duplicate_pair(frame, "TN51AB1234", "JC001")
    assert len(details) == 2
    assert details["Invoice Number"].tolist() == ["INV-1", "INV-2"]


def test_three_or_more_same_pair_records_are_all_included():
    frame = _frame([
        _row("TN51AB1234", "JC001", invoice=f"INV-{n}") for n in range(1, 5)
    ])
    summary = build_duplicate_summary(frame)
    assert summary.iloc[0]["Duplicate Record Count"] == 4
    assert len(records_for_duplicate_pair(frame, "TN51AB1234", "JC001")) == 4


def test_same_registration_with_different_job_card_numbers_is_not_a_duplicate_pair():
    frame = _frame([
        _row("TN51AB1234", "JC001"),
        _row("TN51AB1234", "JC002"),
    ])
    assert build_duplicate_summary(frame).empty


def test_same_job_card_number_with_different_registrations_is_not_a_duplicate_pair():
    frame = _frame([
        _row("TN51AB1234", "JC001"),
        _row("TN51AB5678", "JC001"),
    ])
    assert build_duplicate_summary(frame).empty


def test_multiple_duplicate_pairs_remain_separate():
    frame = _frame([
        _row("TN51AB1234", "JC001", invoice="A1"),
        _row("TN51AB1234", "JC001", invoice="A2"),
        _row("TN51AB5678", "JC001", invoice="B1"),
        _row("TN51AB5678", "JC001", invoice="B2"),
        _row("TN51AB1234", "JC002", invoice="C1"),
        _row("TN51AB1234", "JC002", invoice="C2"),
    ])
    summary = build_duplicate_summary(frame)
    assert len(summary) == 3
    assert int(summary["Duplicate Record Count"].sum()) == 6


def test_normalization_ignores_case_and_repeated_whitespace_but_preserves_punctuation():
    assert normalize_duplicate_value("  tn51ab1234  ") == "TN51AB1234"
    assert normalize_duplicate_value("  jc   - 001 ") == "JC - 001"
    frame = _frame([
        _row(" tn51ab1234 ", "jc   - 001", invoice="A"),
        _row("TN51AB1234", "JC - 001", invoice="B"),
    ])
    summary = build_duplicate_summary(frame)
    assert len(summary) == 1
    assert summary.iloc[0]["Registration Number"] == "TN51AB1234"
    assert summary.iloc[0]["Job Card Number"] == "JC - 001"


def test_exact_search_supports_registration_only_jobcard_only_and_both():
    frame = _frame([
        _row("TN51AB1234", "JC001", invoice="A1"),
        _row("TN51AB1234", "JC001", invoice="A2"),
        _row("TN51AB1234", "JC002", invoice="B1"),
        _row("TN51AB1234", "JC002", invoice="B2"),
        _row("TN51AB5678", "JC001", invoice="C1"),
        _row("TN51AB5678", "JC001", invoice="C2"),
    ])
    summary = build_duplicate_summary(frame)
    assert len(filter_duplicate_summary(summary, registration_number="tn51ab1234")) == 2
    assert len(filter_duplicate_summary(summary, job_card_number="jc001")) == 2
    exact = filter_duplicate_summary(summary, "TN51AB1234", "JC001")
    assert len(exact) == 1
    assert exact.iloc[0]["Duplicate Record Count"] == 2
    assert filter_duplicate_summary(summary, "TN51AB12", "").empty


def test_blank_identity_fields_never_form_duplicate_pairs():
    frame = _frame([
        _row("", "JC001"), _row("", "JC001"),
        _row("TN51AB1234", ""), _row("TN51AB1234", ""),
    ])
    assert build_duplicate_summary(frame).empty


def test_refresh_uses_one_explicit_read_and_snapshot_is_session_owned_and_expires():
    frame = _frame([
        _row("TN51AB1234", "JC001"),
        _row("TN51AB1234", "JC001", invoice="INV-2"),
    ])
    calls = []

    def source(*, force_refresh=False):
        calls.append(force_refresh)
        return frame.copy()

    snapshot = refresh_jobcard_snapshot(source, "tech-1", now=100.0)
    assert calls == [True]
    assert validate_snapshot(snapshot, "tech-1", now=120.0) == (True, "")
    assert validate_snapshot(snapshot, "tech-2", now=120.0)[0] is False
    assert validate_snapshot(snapshot, "tech-1", now=146.0)[0] is False


def test_feature_source_columns_are_existing_invoice_fields_only():
    existing_schema = {
        "Entry ID", "Date", "Technician Name", "User ID", "Invoice Number",
        "Job Card Number", "Registration Number", "Bike Model", "Service Type",
        "Labour Amount", "Spare Parts Count", "Spare Amount", "Oil Change Status",
        "Total Amount", "Status", "Oil Amount",
    }
    assert set(JOBCARD_DUPLICATE_SOURCE_COLUMNS).issubset(existing_schema)
    assert "Customer Name" not in JOBCARD_DUPLICATE_SOURCE_COLUMNS
    assert "Phone Number" not in JOBCARD_DUPLICATE_SOURCE_COLUMNS
    assert "KM Reading" not in JOBCARD_DUPLICATE_SOURCE_COLUMNS
    assert "Customer Complaint" not in JOBCARD_DUPLICATE_SOURCE_COLUMNS
