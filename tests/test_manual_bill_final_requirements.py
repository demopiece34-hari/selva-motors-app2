import ast
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = PROJECT_ROOT / "app.py"


def _load_app_function(name, namespace):
    tree = ast.parse(APP_SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
    )
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(APP_SOURCE), "exec"), namespace)
    return namespace[name]


def test_existing_vehicle_catalogue_is_the_manual_bill_model_source():
    class SessionState(dict):
        pass

    namespace = {
        "Path": Path,
        "json": json,
        "st": type("StreamlitStub", (), {"session_state": SessionState()})(),
        "__file__": str(APP_SOURCE),
    }
    get_models = _load_app_function("_manual_bill_bike_model_options", namespace)
    models = get_models()
    catalogue = json.loads((PROJECT_ROOT / "vehicle_catalogue.json").read_text(encoding="utf-8"))
    expected = [item["name"] for group in catalogue["categories"].values() for item in group]
    assert models == expected
    assert len(models) == len(set(model.casefold() for model in models))


def test_manual_bill_model_other_uppercase_and_session_uppercase_callback():
    state = {"customer": "hari selva", "other_model": "splendor flux"}
    namespace = {
        "st": type("StreamlitStub", (), {"session_state": state})(),
        "str": str,
    }
    uppercase = _load_app_function("_uppercase_session_value", namespace)
    uppercase("customer")
    uppercase("other_model")
    assert state["customer"] == "HARI SELVA"
    assert state["other_model"] == "SPLENDOR FLUX"


def test_manual_bill_page_does_not_write_manual_parts_inventory():
    tree = ast.parse(APP_SOURCE.read_text(encoding="utf-8"))
    page = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "page_manual_invoice")
    calls = {
        node.func.id for node in ast.walk(page)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "sheets_process_manual_parts_inventory_qr" not in calls
    assert "sheets_read_manual_parts_inventory" not in calls  # page uses only cached inventory snapshot helper
    assert "sheets_create_manual_bill_with_daily_id" in calls


def test_manual_bill_uses_existing_manager_id_and_plain_black_hero_wording():
    source = APP_SOURCE.read_text(encoding="utf-8")
    assert 'st.session_state.get("user_id"' in source
    assert 'Manager ID: {manager_id' in source
    assert '"User ID": manager_id' in source
    assert 'drawCentredString(66, h - 69, "HERO")' in source
    assert '"Document", "Manual Service Bill"' in source
    assert "make_circle_hero_logo_for_pdf()" not in source[source.index("def generate_manual_bill_pdf("):source.index("# LOGIN")]


def test_manual_bill_adds_manual_service_type_without_removing_existing_values():
    source = APP_SOURCE.read_text(encoding="utf-8")
    assert '["FSC", "Paid Service", "General", "Joyride", "Accident", "MANUAL"]' in source
