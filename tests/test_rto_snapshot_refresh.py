from types import SimpleNamespace
import uuid
import time

import pandas as pd
import pytest

import rto_module


class FakeSessionState(dict):
    pass


def _frame(value="fresh", *, snapshot_id=None):
    from rto_module import RTO_COLUMNS
    row = {column: "" for column in RTO_COLUMNS}
    row.update({
        "Bike Sales Number": "1",
        "RTO Entry Month": "2026-11",
        "Customer Name": value,
        "Phone Number": "09876543210",
        "Registration Number": "TN51BB2007",
    })
    frame = pd.DataFrame([row], columns=RTO_COLUMNS)
    frame.attrs["sheets_fetched_at"] = "25-12-2026 01:00:00 PM IST"
    frame.attrs["rto_row_number_by_index"] = {0: 2}
    frame.attrs["rto_snapshot_id"] = snapshot_id or uuid.uuid4().hex
    frame.attrs["rto_snapshot_scope"] = "rto:A:M"
    return frame


def _snapshot(frame, owner="staff-1", valid=True):
    return {
        "snapshot_id": frame.attrs["rto_snapshot_id"],
        "owner_user_id": owner,
        "scope": "rto:A:M",
        "frame": frame.copy(),
        "fetched_at_epoch": time.time(),
        "status": "Fresh" if valid else "Needs Refresh",
        "valid": valid,
    }


def test_invalid_snapshot_is_replaced_after_successful_explicit_read(monkeypatch):
    state = FakeSessionState(
        user_id="staff-1",
        _rto_snapshot=_snapshot(_frame("stale"), valid=False),
        _rto_search_context={"snapshot_id": "old"},
        _rto_search_result_ids=["2026-11|1|2"],
    )
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    calls = []

    def read_records(*, force_refresh=False):
        calls.append(force_refresh)
        # The old frame must already have been removed before the source read.
        assert "_rto_snapshot" not in state
        return _frame("latest")

    frame, snapshot = rto_module._get_snapshot(read_records, force=False)

    assert calls == [True]
    assert frame.iloc[0]["Customer Name"] == "latest"
    assert snapshot["valid"] is True
    assert snapshot["scope"] == "rto:A:M"
    assert snapshot["frame"].iloc[0]["Customer Name"] == "latest"
    assert snapshot["frame"].attrs["rto_snapshot_id"] == snapshot["snapshot_id"]
    assert state["_rto_snapshot"] is snapshot
    assert "_rto_search_context" not in state
    assert "_rto_search_result_ids" not in state


def test_explicit_search_refresh_bypasses_even_a_valid_cached_snapshot(monkeypatch):
    cached = _frame("cached")
    state = FakeSessionState(
        user_id="staff-1",
        _rto_snapshot=_snapshot(cached),
        _rto_search_context={"snapshot_id": cached.attrs["rto_snapshot_id"]},
        _rto_search_result_ids=["2026-11|1|2"],
    )
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    calls = []

    def read_records(*, force_refresh=False):
        calls.append(force_refresh)
        return _frame("new-read")

    frame, snapshot = rto_module._get_snapshot(read_records, force=True)

    assert calls == [True]
    assert frame.iloc[0]["Customer Name"] == "new-read"
    assert snapshot["frame"].iloc[0]["Customer Name"] == "new-read"
    assert snapshot["snapshot_id"] != cached.attrs["rto_snapshot_id"]
    assert "_rto_search_context" not in state
    assert "_rto_search_result_ids" not in state


def test_bad_refresh_result_is_rejected_without_old_or_global_fallback(monkeypatch):
    stale = _frame("stale")
    state = FakeSessionState(
        user_id="staff-1",
        _rto_snapshot=_snapshot(stale, valid=False),
        _rto_search_context={"snapshot_id": stale.attrs["rto_snapshot_id"]},
        _rto_search_result_ids=["2026-11|1|2"],
    )
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))

    def read_records(*, force_refresh=False):
        assert force_refresh is True
        return None

    with pytest.raises(RuntimeError, match="did not return a valid A:M customer data snapshot"):
        rto_module._get_snapshot(read_records, force=False)

    assert "_rto_snapshot" not in state
    assert "_rto_search_context" not in state
    assert "_rto_search_result_ids" not in state


def test_snapshot_is_rejected_when_owned_by_another_user(monkeypatch):
    old_frame = _frame("other-user")
    state = FakeSessionState(user_id="staff-1", _rto_snapshot=_snapshot(old_frame, owner="staff-2"))
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    calls = []

    def read_records(*, force_refresh=False):
        calls.append(force_refresh)
        return _frame("current-user")

    frame, snapshot = rto_module._get_snapshot(read_records)
    assert calls == [True]
    assert frame.iloc[0]["Customer Name"] == "current-user"
    assert snapshot["owner_user_id"] == "staff-1"


def test_snapshot_is_rejected_when_frame_version_does_not_match_metadata(monkeypatch):
    frame = _frame("tampered")
    snapshot = _snapshot(frame)
    snapshot["snapshot_id"] = "different-version"
    state = FakeSessionState(user_id="staff-1", _rto_snapshot=snapshot)
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    calls = []

    def read_records(*, force_refresh=False):
        calls.append(force_refresh)
        return _frame("reloaded")

    result, _new_snapshot = rto_module._get_snapshot(read_records)
    assert calls == [True]
    assert result.iloc[0]["Customer Name"] == "reloaded"


def test_valid_same_user_snapshot_is_reused_without_unnecessary_read(monkeypatch):
    frame = _frame("valid")
    state = FakeSessionState(user_id="staff-1", _rto_snapshot=_snapshot(frame))
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))

    def read_records(**_kwargs):
        raise AssertionError("Valid session snapshot should be reused")

    result, snapshot = rto_module._get_snapshot(read_records, force=False)
    assert result.iloc[0]["Customer Name"] == "valid"
    assert snapshot["snapshot_id"] == frame.attrs["rto_snapshot_id"]


def test_expired_snapshot_is_refreshed_once_and_never_used_as_stale_fallback(monkeypatch):
    now = 2_000_000_000.0
    monkeypatch.setattr(rto_module.time, "time", lambda: now)
    stale = _frame("expired")
    snapshot = _snapshot(stale)
    snapshot["fetched_at_epoch"] = now - rto_module.RTO_SNAPSHOT_TTL_SECONDS - 1
    state = FakeSessionState(user_id="staff-1", _rto_snapshot=snapshot)
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    calls = []

    def read_records(*, force_refresh=False):
        calls.append(force_refresh)
        assert "_rto_snapshot" not in state
        return _frame("refreshed")

    result, refreshed = rto_module._get_snapshot(read_records, force=False)
    assert calls == [True]
    assert result.iloc[0]["Customer Name"] == "refreshed"
    assert refreshed["fetched_at_epoch"] == now
