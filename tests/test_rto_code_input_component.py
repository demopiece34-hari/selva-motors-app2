from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import rto_module


def test_verification_code_input_component_blocks_clipboard_and_drag_drop_only_on_code_inputs():
    source = (ROOT / "rto_code_input_component" / "index.html").read_text(encoding="utf-8")
    for event_name in ('"paste"', '"copy"', '"cut"', '"contextmenu"', '"drop"', '"dragenter"', '"dragover"'):
        assert event_name in source
    assert 'event.inputType === "insertFromPaste"' in source
    assert 'event.inputType === "insertFromDrop"' in source
    assert 'event.inputType === "deleteByCut"' in source
    assert 'event.ctrlKey || event.metaKey' in source
    assert '["v", "c", "x"]' in source
    assert 'event.shiftKey && key === "insert"' in source
    assert '.manual-entry, .manual-entry *' in source
    assert '-webkit-touch-callout: none' in source
    assert 'input.addEventListener(name, stopClipboard, true)' in source
    # No clipboard handler is installed on document/body/application root.
    assert 'document.addEventListener("paste"' not in source
    assert 'document.addEventListener("copy"' not in source
    assert 'document.addEventListener("cut"' not in source


def test_component_keeps_manual_typing_and_navigation_available():
    source = (ROOT / "rto_code_input_component" / "index.html").read_text(encoding="utf-8")
    assert 'input.type = "password"' in source
    assert 'input.maxLength = 12' in source
    assert 'input.setAttribute("inputmode", "text")' in source
    assert 'input.addEventListener("input", updateButton)' in source
    # Only clipboard-related key combinations are prevented, not all keydown.
    assert 'if (clipboardShortcut || shiftInsert) stopClipboard(event)' in source
    assert 'input.addEventListener("keydown"' in source


def test_component_submission_is_consumed_once_without_persisting_code_values(monkeypatch):
    from types import SimpleNamespace
    state = {}
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    event = {"submitted": True, "submission_id": "evt-123", "values": ["IA0049527293", "IA0049527293"]}
    result = rto_module._consume_manual_code_submission(event, "register-test", 2)
    assert result == ["IA0049527293", "IA0049527293"]
    assert rto_module._consume_manual_code_submission(event, "register-test", 2) is None
    assert all("IA0049527293" not in str(value) for value in state.values())


def test_component_rejects_malformed_submission_payload(monkeypatch):
    from types import SimpleNamespace
    state = {}
    monkeypatch.setattr(rto_module, "st", SimpleNamespace(session_state=state))
    assert rto_module._consume_manual_code_submission(
        {"submitted": True, "submission_id": "evt-1", "values": ["only-one"]},
        "register-test", 2,
    ) is None
    assert rto_module._consume_manual_code_submission(
        {"submitted": True, "submission_id": "", "values": ["A", "B"]},
        "register-test", 2,
    ) is None
