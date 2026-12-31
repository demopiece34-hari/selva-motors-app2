import ast
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import re
import tempfile
import uuid

import pdfplumber
import qrcode
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _draw_pdf_header(c, w, h, title, subtitle, right_line1="", right_line2=""):
    c.setFont("Helvetica-Bold", 16)
    c.drawString(38, h - 45, "SELVA MOTORS")
    c.setFont("Helvetica-Bold", 12)
    c.drawString(38, h - 75, title)
    c.setFont("Helvetica", 8)
    c.drawString(38, h - 90, subtitle)
    c.drawRightString(w - 38, h - 45, right_line1)
    c.drawRightString(w - 38, h - 60, right_line2)


def _label_box(c, x, y, width, label, value, background="#FFFFFF"):
    c.setFillColor(colors.HexColor(background))
    c.roundRect(x, y - 42, width, 48, 4, fill=True, stroke=True)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 7)
    c.drawString(x + 6, y - 12, label)
    c.setFont("Helvetica", 8)
    c.drawString(x + 6, y - 27, str(value)[:45])


def _footer(c, w, page_no):
    c.setFont("Helvetica", 7)
    c.drawString(38, 30, f"SELVA MOTORS • Page {page_no}")


def _load_generator(tmp_path):
    app_source = (PROJECT_ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(app_source)
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "generate_manual_bill_pdf")
    isolated_module = ast.Module(body=[fn], type_ignores=[])
    compiled = compile(ast.fix_missing_locations(isolated_module), "app.py", "exec")

    saved_rows = []

    class SessionState(dict):
        pass

    namespace = {
        "app_now": lambda: datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc),
        "PDF_DIR": Path(tmp_path),
        "st": SimpleNamespace(session_state=SessionState(employee_name="Test Technician")),
        "clean_customer_name": lambda value: str(value).strip(),
        "clean_reg_no": lambda value: str(value).strip().upper(),
        "clean_bike_model": lambda value: str(value).strip(),
        "re": re,
        "create_qr_image": lambda value: _create_qr(tmp_path, value),
        "canvas": canvas,
        "A4": A4,
        "draw_pdf_header": _draw_pdf_header,
        "pdf_label_value_box": _label_box,
        "colors": colors,
        "draw_pdf_footer": _footer,
        "today_str": lambda: "30-12-2026",
        "append_row": lambda sheet, row: saved_rows.append((sheet, dict(row))) or True,
        "uuid": uuid,
        "Decimal": Decimal,
        "simpleSplit": __import__("reportlab.lib.utils", fromlist=["simpleSplit"]).simpleSplit,
    }
    exec(compiled, namespace)
    return namespace["generate_manual_bill_pdf"], saved_rows


def _create_qr(directory, value):
    image = qrcode.make(value)
    path = Path(directory) / f"qr_{uuid.uuid4().hex[:8]}.png"
    image.save(path)
    return str(path)


def test_generated_manual_bill_pdf_contains_scanned_part_number_name_qty_and_price(tmp_path):
    generate, saved_rows = _load_generator(tmp_path)
    pdf_path = generate(
        "Test Customer",
        "TN51AB1234",
        "Splendor Plus",
        [{
            "S.No": 1,
            "Part Number": "34901KVN971S",
            "Spare Name": "HERO SPROCKET ASSY",
            "Qty": 1,
            "Rate": 115.00,
            "Amount": 115.00,
        }],
        50.00,
        "Paid Service",
    )
    assert Path(pdf_path).is_file()
    with pdfplumber.open(pdf_path) as pdf:
        assert len(pdf.pages) >= 1
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    assert "34901KVN971S" in text
    assert "HERO SPROCKET ASSY" in text
    assert "115.00" in text
    assert "50.00" in text
    assert len(saved_rows) == 1
    assert saved_rows[0][0] == "manual_invoices"


def test_generated_manual_bill_pdf_contains_other_line_and_combined_total(tmp_path):
    generate, saved_rows = _load_generator(tmp_path)
    pdf_path = generate(
        "Test Customer",
        "TN51AB1234",
        "Splendor Plus",
        [{
            "S.No": 1,
            "Part Number": "34901KVN971S",
            "Spare Name": "User entered sprocket description",
            "Qty": 2,
            "Rate": 115.00,
            "Amount": 230.00,
        }],
        50.00,
        "Paid Service",
        other_rows=[
            {"id": "other-1", "Description": "Additional labour charge", "Amount": 150.00},
            {"id": "other-2", "Description": "Miscellaneous charge", "Amount": 50.00},
        ],
    )
    with pdfplumber.open(pdf_path) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    assert "34901KVN971S" in text
    assert "USER ENTERED SPROCKET DESCRIPTION" in text
    assert "ADDITIONAL LABOUR CHARGE" in text
    assert "MISCELLANEOUS CHARGE" in text
    assert "Spare Part" in text
    assert "Other" in text
    assert "230.00" in text
    assert "150.00" in text
    assert "50.00" in text
    assert "480.00" in text  # 230 spare + 150 + 50 other + 50 labour
    assert saved_rows[0][1]["Total Amount"] == 480.0
