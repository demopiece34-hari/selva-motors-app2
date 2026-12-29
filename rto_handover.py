"""RTO number-plate customer handover acknowledgement and workflow gates."""
from __future__ import annotations
from datetime import datetime
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Mapping, Any

IST = ZoneInfo("Asia/Kolkata")


def can_unlock_rc(record: Mapping[str, Any]) -> bool:
    from rto_plate_code import is_stored_code_hmac
    return (
        str(record.get("HSRP Upload", "")).strip() == "OK"
        and (is_stored_code_hmac(record.get("Plate Received", ""))
             or str(record.get("Customer Received", "") or "").strip() == "Old Received")
        and str(record.get("Application Status", "")).strip() in {"Submitted", "Data Already Submitted"}
        and str(record.get("Customer Received", "") or "").strip() in {"Received", "Old Received"}
    )


def build_customer_acknowledgement_pdf(record: Mapping[str, Any], generated_at: datetime | None = None) -> bytes:
    """Build an A4 receipt acknowledgement; generation never confirms handover."""
    application_status = str(record.get("Application Status", "") or "").strip()
    no_vehicle_data = application_status == "No Vehicle Data"
    required = ["Customer Name", "Phone Number", "Chassis Number"]
    # Registration Number may genuinely be unavailable when VAHAN reports
    # No Vehicle Data. Keep the acknowledgement field blank rather than
    # fabricating a registration value; for all other statuses it remains required.
    if not no_vehicle_data:
        required.append("Registration Number")
    missing = [field for field in required if not str(record.get(field, "") or "").strip()]
    if missing:
        raise ValueError("Acknowledgement cannot be generated. Missing: " + ", ".join(missing))
    if str(record.get("HSRP Upload", "")).strip() != "OK":
        raise ValueError("HSRP Upload must be OK before acknowledgement generation.")
    from rto_plate_code import is_stored_code_hmac
    if not is_stored_code_hmac(record.get("Plate Received", "")):
        raise ValueError("A secure number verification code must be registered before acknowledgement generation.")
    if application_status not in {"Submitted", "Data Already Submitted", "No Vehicle Data"}:
        raise ValueError("A valid Application Status (Submitted, Data Already Submitted or No Vehicle Data) must be saved before acknowledgement generation.")
    generated_at = generated_at or datetime.now(IST)
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=IST)
    else:
        generated_at = generated_at.astimezone(IST)

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether, Image as RLImage
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=18*mm, leftMargin=18*mm, topMargin=18*mm, bottomMargin=18*mm,
                            title="SELVA MOTORS RTO Number Plate Receipt Acknowledgement", author="SELVA MOTORS")
    styles = getSampleStyleSheet()
    font_name = "Helvetica"
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ):
        if Path(candidate).is_file():
            font_name = "SelvaAckFont"
            try:
                pdfmetrics.registerFont(TTFont(font_name, candidate))
            except Exception:
                font_name = "Helvetica"
            break
    styles.add(ParagraphStyle(name="AckBody", parent=styles["BodyText"], fontName=font_name, fontSize=10.5, leading=16, alignment=TA_LEFT))
    styles.add(ParagraphStyle(name="AckCenter", parent=styles["Heading2"], fontName=font_name, alignment=TA_CENTER, textColor=colors.HexColor("#e31837"), fontSize=17, leading=21))
    styles.add(ParagraphStyle(name="AckTitle", parent=styles["Heading1"], fontName=font_name, alignment=TA_CENTER, fontSize=13, leading=18))
    styles.add(ParagraphStyle(name="AckSmall", parent=styles["BodyText"], fontName=font_name, fontSize=9, leading=13))
    story = []
    logo_path = Path(__file__).resolve().parent / "assets" / "hero_logo.png"
    if logo_path.is_file():
        try:
            logo = RLImage(str(logo_path), width=42*mm, height=15*mm, kind="proportional")
            logo.hAlign = "CENTER"
            story.extend([logo, Spacer(1, 2*mm)])
        except Exception:
            pass
    story.extend([
        Paragraph("SELVA MOTORS", styles["AckCenter"]),
        Paragraph("CUSTOMER NUMBER PLATE RECEIVED ACKNOWLEDGEMENT", styles["AckTitle"]),
        Spacer(1, 8*mm),
        Paragraph(f"Date: {generated_at.strftime('%d-%m-%Y')}", styles["AckBody"]),
        Spacer(1, 5*mm),
    ])
    details = [
        [Paragraph("<b>Customer Name</b>", styles["AckBody"]), Paragraph(str(record.get("Customer Name", "")), styles["AckBody"])],
        [Paragraph("<b>Phone Number</b>", styles["AckBody"]), Paragraph(str(record.get("Phone Number", "")), styles["AckBody"])],
        [Paragraph("<b>Registration Number</b>", styles["AckBody"]), Paragraph(str(record.get("Registration Number", "")), styles["AckBody"])],
        [Paragraph("<b>Chassis Number</b>", styles["AckBody"]), Paragraph(str(record.get("Chassis Number", "")), styles["AckBody"])],
        [Paragraph("<b>Number Plate Received</b>", styles["AckBody"]), Paragraph("<b>YES – RECEIVED</b>", styles["AckBody"])],
    ]
    table = Table(details, colWidths=[55*mm, 112*mm], rowHeights=[13*mm]*5)
    table.setStyle(TableStyle([
        ("GRID", (0,0), (-1,-1), 0.6, colors.HexColor("#9ca3af")),
        ("BACKGROUND", (0,0), (0,-1), colors.HexColor("#f3f4f6")),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("LEFTPADDING", (0,0), (-1,-1), 8),
        ("RIGHTPADDING", (0,0), (-1,-1), 8),
    ]))
    story += [table, Spacer(1, 9*mm),
              Paragraph("<b>Customer Acknowledgement</b>", styles["AckBody"]), Spacer(1, 2*mm),
              Paragraph("I hereby acknowledge that I have received the vehicle number plate corresponding to the Registration Number mentioned above from SELVA MOTORS.", styles["AckBody"]),
              Spacer(1, 19*mm)]
    signatures = [
        [Paragraph("<b>SELVA MOTORS - AUTHORIZED SIGNATURE</b>", styles["AckSmall"]), Paragraph("<b>CUSTOMER SIGNATURE</b>", styles["AckSmall"])],
        [Paragraph("<br/><br/>Signature: __________________________", styles["AckSmall"]), Paragraph("<br/><br/>Signature: __________________________", styles["AckSmall"])],
        [Paragraph("", styles["AckSmall"]), Paragraph(f"Customer Name: {record.get('Customer Name','')}", styles["AckSmall"])],
        [Paragraph("", styles["AckSmall"]), Paragraph("Date: ________________________________", styles["AckSmall"])],
    ]
    sign_table = Table(signatures, colWidths=[84*mm, 84*mm], rowHeights=[12*mm, 22*mm, 10*mm, 10*mm])
    sign_table.setStyle(TableStyle([
        ("LINEABOVE", (0,0), (0,0), 1.2, colors.HexColor("#e31837")),
        ("LINEABOVE", (1,0), (1,0), 1.2, colors.HexColor("#e31837")),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 2),
        ("RIGHTPADDING", (0,0), (-1,-1), 2),
    ]))
    story.append(KeepTogether([sign_table]))
    def draw_footer(canvas, _doc):
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor("#e31837")); canvas.setLineWidth(2)
        canvas.line(18*mm, 12*mm, A4[0]-18*mm, 12*mm)
        canvas.setFont(font_name, 7); canvas.setFillColor(colors.HexColor("#555555"))
        canvas.drawRightString(A4[0]-18*mm, 7*mm, "SELVA MOTORS | RTO Handover Acknowledgement")
        canvas.restoreState()
    doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return buffer.getvalue()
