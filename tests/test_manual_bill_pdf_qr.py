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



def _create_qr(directory, value):
    image = qrcode.make(value)
    path = Path(directory) / f"qr_{uuid.uuid4().hex[:8]}.png"
    image.save(path)
    return str(path)

def _load_generator(tmp_path):
    app_source = (PROJECT_ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(app_source)
    wanted = {
        "_draw_manual_bill_pdf_header",
        "_draw_manual_bill_label_value",
        "generate_manual_bill_pdf",
    }
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in wanted]
    assert {node.name for node in functions} == wanted
    isolated_module = ast.Module(body=functions, type_ignores=[])
    compiled = compile(ast.fix_missing_locations(isolated_module), "app.py", "exec")

    namespace = {
        "__file__": str(PROJECT_ROOT / "app.py"),
        "PDF_DIR": Path(tmp_path),
        "Path": Path,
        "re": re,
        "Decimal": Decimal,
        "canvas": canvas,
        "A4": A4,
        "colors": colors,
        "simpleSplit": __import__("reportlab.lib.utils", fromlist=["simpleSplit"]).simpleSplit,
        "clean_customer_name": lambda value: str(value).strip(),
        "clean_reg_no": lambda value: str(value).strip().upper(),
        "clean_bike_model": lambda value: str(value).strip(),
        "create_qr_image": lambda value: _create_qr(tmp_path, value),
        "today_str": lambda: "01-01-2027",
        "draw_pdf_footer": _footer,
    }
    exec(compiled, namespace)
    return namespace["generate_manual_bill_pdf"]


def test_generated_manual_bill_pdf_contains_scanned_part_number_name_qty_and_price(tmp_path):
    generate = _load_generator(tmp_path)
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
        bill_id="20270101-001", technician_name="Mohan", manager_id="manager-01",
    )
    assert Path(pdf_path).is_file()
    with pdfplumber.open(pdf_path) as pdf:
        assert len(pdf.pages) >= 1
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        embedded_images = len(pdf.pages[0].images)
    assert "34901KVN971S" in text
    assert "HERO SPROCKET ASSY" in text
    assert "115.00" in text
    assert "50.00" in text
    assert "20270101-001" in text
    assert "HERO" in text
    assert "Mohan" in text
    assert "Manual Service Bill" in text
    assert "DOCUMENT" in text
    assert "manager-01" not in text  # The reference layout keeps the DOCUMENT card; ID is saved in Sheets.
    assert text.count("TEST CUSTOMER") == 1
    assert embedded_images >= 1  # The existing QR verification image remains embedded.


def test_generated_manual_bill_pdf_contains_other_line_and_combined_total(tmp_path):
    generate = _load_generator(tmp_path)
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
        "MANUAL",
        other_rows=[
            {"id": "other-1", "Description": "Additional labour charge", "Amount": 150.00},
            {"id": "other-2", "Description": "Miscellaneous charge", "Amount": 50.00},
        ],
        bill_id="20270101-002", technician_name="Ajay", manager_id="manager-01",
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
    assert "20270101-002" in text
    assert "MANUAL" in text


def test_manual_bill_pdf_keeps_reference_layout_with_only_logo_and_header_ink_saving_changes(tmp_path):
    generate = _load_generator(tmp_path)
    pdf_path = generate(
        "Raja",
        "TN51AM5000",
        "Splendor Plus",
        [{
            "Part Number": "17910ABH00099S",
            "Spare Name": "CABLE COMP THROTTLE",
            "Qty": 1,
            "Rate": 210.00,
        }],
        0,
        "Paid Service",
        bill_id="20261231-012", technician_name="harish", manager_id="manager-01",
    )

    with pdfplumber.open(pdf_path) as pdf:
        page = pdf.pages[0]
        text = page.extract_text() or ""

        # Original document structure and card text remain in their original positions.
        for expected in (
            "HERO", "SELVA MOTORS", "KATCHANAM MAIN ROAD, KILVELUR", "Manual Bill",
            "Bill Items Details", "CUSTOMER NAME", "REGISTRATION NO", "SERVICE TYPE",
            "TECHNICIAN", "BIKE MODEL", "DOCUMENT", "Manual Service Bill",
            "Spare Parts Amount", "Other Amount", "Labour Amount", "Total Amount",
            "QR Verification", "Customer Signature", "Customer Acknowledgement",
            "For SELVA MOTORS", "Authorised Signatory", "Page 1",
        ):
            assert expected in text

        # The items header keeps its original position and dimensions, with a
        # very light-grey fill, soft light-grey shadow layers and black headings.
        header = next(
            shape for shape in page.curves
            if abs(shape["x0"] - 38) < 0.2
            and abs(shape["top"] - 283) < 0.2
            and abs(shape["x1"] - 557.2756) < 0.3
            and abs(shape["bottom"] - 305) < 0.2
        )
        assert header["fill"] is True
        assert header["non_stroking_color"] == (0.952941, 0.956863, 0.964706)
        assert header["stroking_color"] == (0.819608, 0.835294, 0.858824)
        assert abs(header["linewidth"] - 0.45) < 0.02

        shadow_fills = {
            shape.get("non_stroking_color")
            for shape in page.curves
            if shape.get("fill") is True
            and 37.5 <= shape["x0"] <= 39.0
            and 282.5 <= shape["top"] <= 284.0
            and shape["x1"] >= 557.0
            and shape["bottom"] >= 305.0
        }
        assert (0.933333, 0.941176, 0.94902) in shadow_fills
        assert (0.898039, 0.905882, 0.921569) in shadow_fills
        assert (0.92549, 0.933333, 0.945098) in shadow_fills

        header_chars = [
            char for char in page.chars
            if 283 <= char["top"] <= 304 and char["text"].strip()
        ]
        assert header_chars
        assert all(char["non_stroking_color"] == (0.0, 0.0, 0.0) for char in header_chars)
        for label in ("S.No", "Type", "Part Number", "Description", "Qty", "Rate", "Amount"):
            assert label in text

        # Pale customer cards and the pink total card are retained.
        customer_card = next(shape for shape in page.curves if abs(shape["x0"] - 38) < 0.2 and abs(shape["top"] - 145) < 0.2)
        service_card = next(shape for shape in page.curves if abs(shape["x0"] - 378) < 0.2 and abs(shape["top"] - 145) < 0.2)
        total_card = next(shape for shape in page.curves if abs(shape["x0"] - 330) < 0.2 and abs(shape["top"] - 353) < 0.2)
        assert customer_card["non_stroking_color"] == (0.972549, 0.980392, 0.988235)
        assert service_card["non_stroking_color"] == (1.0, 0.945098, 0.94902)
        assert total_card["non_stroking_color"] == (1.0, 0.945098, 0.94902)

        # HERO is plain black text, not a black circular badge or a replacement image.
        hero_chars = [
            char for char in page.chars
            if 40 <= char["x0"] <= 90 and 50 <= char["top"] <= 75
        ]
        assert "".join(char["text"] for char in hero_chars) == "HERO"
        assert all(char["non_stroking_color"] == (0.0, 0.0, 0.0) for char in hero_chars)
        assert not any(
            32 <= shape["x0"] <= 34 and 30 <= shape["top"] <= 32
            and 98 <= shape["x1"] <= 100 and 96 <= shape["bottom"] <= 100
            and shape.get("non_stroking_color") == (0.0, 0.0, 0.0)
            for shape in page.curves
        )
