"""Manual Bill QR parsing, item-state helpers and camera scanner component.

The business logic is deliberately independent from Streamlit so it can be
unit-tested without camera or browser dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping
import re
import uuid

QR_COMPONENT_DIR = Path(__file__).resolve().parent / "manual_bill_qr_component"


@dataclass(frozen=True)
class ParsedSpareQR:
    raw_text: str
    part_number: str
    encoded_quantity: int
    price: Decimal
    segments: tuple[str, ...]


class SpareQRValidationError(ValueError):
    """The scanned QR payload is not a supported SELVA MOTORS spare QR."""


def normalize_part_number(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def parse_spare_part_qr(raw_text: str) -> ParsedSpareQR:
    """Parse the slash-delimited packet QR without relying on character offsets.

    Format:
      D/<batch>/<reference>/<part-number>/<qty-6>/<price>/<type>/<n>/<g>/<x>/<y>
    Each unique scan event adds the quantity encoded in its QR. The camera's
    event ID prevents Streamlit reruns from applying the same scan twice.
    """
    raw = str(raw_text or "").strip()
    parts = raw.split("/")
    if len(parts) != 11 or parts[0].strip().upper() != "D":
        raise SpareQRValidationError("Unsupported spare-part QR format. Expected 11 slash-separated fields beginning with D.")

    if not parts[1].strip() or not parts[2].strip():
        raise SpareQRValidationError("QR batch/reference fields are missing.")

    part_number = normalize_part_number(parts[3])
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{4,31}", part_number):
        raise SpareQRValidationError("QR Part Number is missing or has an invalid format.")

    quantity_text = parts[4].strip()
    if not re.fullmatch(r"\d{6}", quantity_text):
        raise SpareQRValidationError("QR quantity field must contain exactly six digits.")
    encoded_quantity = int(quantity_text)
    if encoded_quantity < 1:
        raise SpareQRValidationError("QR encoded quantity must be greater than zero.")

    price_text = parts[5].strip()
    if not re.fullmatch(r"\d{1,9}\.\d{2}", price_text):
        raise SpareQRValidationError("QR price must be a numeric amount with two decimal places.")
    try:
        price = Decimal(price_text).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise SpareQRValidationError("QR price is invalid.") from exc
    if not price.is_finite() or price <= 0:
        raise SpareQRValidationError("QR price must be greater than zero.")

    # Validate remaining structural fields without interpreting undocumented
    # business values. They must be present and contain only simple code chars.
    for index, value in enumerate(parts[6:], start=7):
        if not value.strip() or not re.fullmatch(r"[A-Za-z0-9_-]+", value.strip()):
            raise SpareQRValidationError(f"QR field {index} is missing or malformed.")

    return ParsedSpareQR(
        raw_text=raw,
        part_number=part_number,
        encoded_quantity=encoded_quantity,
        price=price,
        segments=tuple(parts),
    )


def decode_spare_part_qr_image(image_bytes: bytes) -> str:
    """Decode a QR directly from JPG/JPEG/PNG/WEBP image bytes (no OCR).

    OpenCV's QRCodeDetector is used only for QR decoding. The decoded payload
    is passed through the same ``parse_spare_part_qr`` validator as camera scans.
    """
    if not image_bytes:
        raise SpareQRValidationError("The uploaded QR photo is empty.")
    try:
        from io import BytesIO
        import cv2
        import numpy as np
        from PIL import Image

        with Image.open(BytesIO(image_bytes)) as source:
            if (source.format or "").upper() not in {"JPEG", "JPG", "PNG", "WEBP"}:
                raise SpareQRValidationError("Upload a JPG, JPEG, PNG or WEBP QR photo.")
            rgb = np.asarray(source.convert("RGB"))
    except SpareQRValidationError:
        raise
    except Exception as exc:
        raise SpareQRValidationError(f"The uploaded QR photo could not be opened: {type(exc).__name__}: {exc}") from exc

    detector = cv2.QRCodeDetector()
    for rotation in (0, 90, 180, 270):
        candidate = rgb if rotation == 0 else np.rot90(rgb, k=rotation // 90).copy()
        bgr = cv2.cvtColor(candidate, cv2.COLOR_RGB2BGR)
        try:
            decoded, _points, _straight = detector.detectAndDecode(bgr)
            if decoded and decoded.strip():
                return decoded.strip()
            multi_result = detector.detectAndDecodeMulti(bgr)
            if multi_result and multi_result[0]:
                for value in multi_result[1] or ():
                    if value and str(value).strip():
                        return str(value).strip()
        except Exception:
            continue
    raise SpareQRValidationError("No valid QR code was detected in the uploaded image. Try a clearer, well-lit photo.")


def _master_value(record: Mapping[str, Any], aliases: tuple[str, ...]) -> str:
    by_normalized = {
        re.sub(r"[^a-z0-9]", "", str(key).casefold()): value
        for key, value in record.items()
    }
    for alias in aliases:
        key = re.sub(r"[^a-z0-9]", "", alias.casefold())
        value = by_normalized.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def normalize_spare_master(records: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index existing master rows by part number; never creates master entries."""
    indexed: dict[str, dict[str, Any]] = {}
    for source in records:
        part_no = normalize_part_number(_master_value(
            source, ("Part Number", "Part No", "Part Code", "Item Code", "Material Code")
        ))
        part_name = _master_value(
            source, ("Part Name", "Spare Name", "Description", "Item Name", "Material Description")
        )
        if not part_no or not part_name:
            continue
        brand = _master_value(source, ("Brand", "Make"))
        compatible_model = _master_value(source, ("Compatible Model", "Model", "Vehicle Model"))
        selling_price_text = _master_value(source, ("Selling Price", "Sale Price", "Rate", "Price", "MRP"))
        selling_price = None
        if selling_price_text:
            try:
                selling_price = Decimal(re.sub(r"[₹,\s]", "", selling_price_text)).quantize(Decimal("0.01"))
            except InvalidOperation:
                selling_price = None
        indexed[part_no] = {
            "Part Number": part_no,
            "Part Name": part_name,
            "Brand": brand,
            "Compatible Model": compatible_model,
            "Master Selling Price": selling_price,
        }
    return indexed


def apply_spare_scan(
    items: list[dict[str, Any]],
    parsed: ParsedSpareQR,
    master: Mapping[str, Mapping[str, Any]] | None,
    event_id: str,
    processed_event_ids: Iterable[str] = (),
    max_items: int = 15,
    new_row_index: int | None = None,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """Apply one unique QR event to the current bill without a Spare Master lookup.

    The QR is the source of Part Number, encoded quantity and unit price. The
    description is intentionally blank and must be entered by the user. A
    fresh scan adds the *encoded* quantity; a duplicate event ID is ignored.
    ``master`` remains an optional compatibility argument for older callers,
    but its contents are never used to populate or validate a bill line.
    """
    processed = list(processed_event_ids)
    if event_id and event_id in processed:
        return items, processed, "duplicate_event"
    if not event_id:
        return items, processed, "missing_event_id"

    updated = [dict(item) for item in items]
    existing = next(
        (item for item in updated if normalize_part_number(item.get("Part Number")) == parsed.part_number),
        None,
    )
    quantity_to_add = int(parsed.encoded_quantity)
    if quantity_to_add < 1:
        return items, processed, "invalid_quantity"

    if existing is not None:
        existing["Qty"] = int(existing.get("Qty", 0)) + quantity_to_add
        old_rate = Decimal(str(existing.get("Rate", parsed.price))).quantize(Decimal("0.01"))
        existing["Rate"] = parsed.price
        existing["Amount"] = (Decimal(existing["Qty"]) * parsed.price).quantize(Decimal("0.01"))
        existing["Price Changed"] = old_rate != parsed.price
        # Deliberately preserve the user-entered description and stable row.
    else:
        if len(updated) >= max_items:
            return items, processed, "bill_row_limit"
        updated.append({
            "Part Number": parsed.part_number,
            "row_index": len(updated) if new_row_index is None else int(new_row_index),
            "Spare Name": "",
            "Qty": quantity_to_add,
            "Rate": parsed.price,
            "Amount": (Decimal(quantity_to_add) * parsed.price).quantize(Decimal("0.01")),
            "Price Changed": False,
            "Scanned": True,
            "Description Source": "Manual",
            "QR Encoded Quantity": parsed.encoded_quantity,
        })

    processed.append(event_id)
    return updated, processed[-200:], "added"


def bill_fingerprint(
    customer_name: str,
    reg_no: str,
    bike_model: str,
    service_type: str,
    spare_rows: Iterable[Mapping[str, Any]],
    labour_amount: Any,
    other_rows: Iterable[Mapping[str, Any]] = (),
    technician_name: str = "",
    manager_id: str = "",
) -> str:
    """Stable fingerprint invalidated by every Spare Part or Other edit."""
    import hashlib
    import json

    canonical_rows = []
    for row in spare_rows:
        part_number = normalize_part_number(row.get("Part Number", ""))
        name = str(row.get("Spare Name", row.get("Description", ""))).strip()
        if not part_number and not name:
            continue
        canonical_rows.append({
            "Part Number": part_number,
            "Spare Name": name,
            "Qty": int(row.get("Qty", 0)),
            "Rate": str(Decimal(str(row.get("Rate", 0))).quantize(Decimal("0.01"))),
        })

    canonical_other = []
    for row in other_rows:
        canonical_other.append({
            "ID": str(row.get("id", row.get("ID", ""))),
            "Type": "Other",
            "Description": str(row.get("Description", "")).strip(),
            "Amount": str(Decimal(str(row.get("Amount", 0))).quantize(Decimal("0.01"))),
        })

    payload = {
        "Customer Name": str(customer_name or "").strip(),
        "Registration Number": str(reg_no or "").strip().upper(),
        "Bike Model": str(bike_model or "").strip(),
        "Service Type": str(service_type or "").strip(),
        "Technician Name": str(technician_name or "").strip(),
        "Manager ID": str(manager_id or "").strip(),
        "Spare Rows": canonical_rows,
        "Other Rows": canonical_other,
        "Labour Amount": str(Decimal(str(labour_amount or 0)).quantize(Decimal("0.01"))),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_manual_bill(
    customer_name: str,
    reg_no: str,
    bike_model: str,
    service_type: str,
    spare_rows: Iterable[Mapping[str, Any]],
    labour_amount: Any,
    other_rows: Iterable[Mapping[str, Any]] = (),
) -> list[str]:
    """Validate the combined inventory-based Manual Bill before generation."""
    errors: list[str] = []
    if not str(customer_name or "").strip():
        errors.append("Customer Name is required.")
    normalized_reg = str(reg_no or "").strip().upper()
    if not normalized_reg:
        errors.append("Registration Number is required.")
    elif not (
        re.fullmatch(r"[A-Z]{2}\d{2}[A-Z]{2}\d{4}", normalized_reg)
        or re.fullmatch(r"[A-Z]{2}\d{2}[A-Z]\d{4}", normalized_reg)
    ):
        errors.append(
            "Registration Number format is invalid. Use TN51AM5000 or TN50A3456 format."
        )
    if not str(bike_model or "").strip():
        errors.append("Bike Model is required.")
    if not str(service_type or "").strip():
        errors.append("Service Type is required.")

    valid_spare_rows = 0
    for index, row in enumerate(spare_rows, start=1):
        name = str(row.get("Spare Name", row.get("Part Description", row.get("Description", "")))).strip()
        part_number = normalize_part_number(row.get("Part Number", ""))
        if not part_number and not name:
            continue
        if not part_number:
            errors.append(f"Spare row {index}: Part Number is required.")
        if not name:
            errors.append(f"Spare row {index}: Part Description is required.")
        try:
            qty = int(row.get("Qty", 0))
            rate = Decimal(str(row.get("Rate", 0)))
            amount = Decimal(str(row.get("Amount", qty * rate if qty else 0)))
        except (TypeError, ValueError, InvalidOperation):
            errors.append(f"Spare row {index}: Quantity, Price or Amount is invalid.")
            continue
        if qty < 1:
            errors.append(f"Spare row {index}: Quantity must be greater than zero.")
        if not rate.is_finite() or rate <= 0:
            errors.append(f"Spare row {index}: Inventory Price must be greater than zero.")
        expected_amount = (Decimal(qty) * rate).quantize(Decimal("0.01")) if qty > 0 and rate.is_finite() else Decimal("0.00")
        if not amount.is_finite() or amount != expected_amount:
            errors.append(f"Spare row {index}: Amount does not match Quantity × Inventory Price.")
        if part_number and name and qty >= 1 and rate.is_finite() and rate > 0 and amount == expected_amount:
            valid_spare_rows += 1

    valid_other_rows = 0
    for index, row in enumerate(other_rows, start=1):
        description = str(row.get("Description", "")).strip().upper()
        amount_value = row.get("Amount", 0)
        if amount_value is None or str(amount_value).strip() == "":
            amount_value = 0
        try:
            amount = Decimal(str(amount_value))
        except (TypeError, ValueError, InvalidOperation):
            errors.append(f"Other entry {index}: Amount is invalid.")
            continue
        # Empty placeholder rows (blank description and zero amount) do not
        # block verification. A non-zero charge always needs a description.
        if not description and amount == 0:
            continue
        if not description:
            errors.append(f"Other entry {index}: Description is required when an amount is entered.")
        if not amount.is_finite() or amount < 0:
            errors.append(f"Other entry {index}: Amount must be numeric and non-negative.")
        if description and amount.is_finite() and amount >= 0:
            valid_other_rows += 1

    try:
        labour = Decimal(str(labour_amount or 0))
        if not labour.is_finite() or labour < 0:
            errors.append("Labour Amount cannot be negative.")
    except (TypeError, ValueError, InvalidOperation):
        labour = Decimal("0")
        errors.append("Labour Amount is invalid.")

    if valid_spare_rows == 0 and valid_other_rows == 0 and labour <= 0:
        errors.append("Add at least one Spare Part or Other entry before verifying.")
    return errors


# Declare the component lazily at render time. Import-time Streamlit component
# initialization can fail before an active script context exists; preserve the
# real error so the QR page can show a useful diagnostic.
_scanner_component = None
_scanner_component_error: Exception | None = None


def _get_scanner_component():
    global _scanner_component, _scanner_component_error
    if _scanner_component is not None:
        return _scanner_component
    try:  # pragma: no cover - browser host is exercised in the live Streamlit app
        import streamlit.components.v1 as components
        if not QR_COMPONENT_DIR.is_dir() or not (QR_COMPONENT_DIR / "index.html").is_file():
            raise FileNotFoundError(f"QR component files are missing: {QR_COMPONENT_DIR}")
        _scanner_component = components.declare_component(
            "selva_manual_parts_inventory_qr_scanner",
            path=str(QR_COMPONENT_DIR.resolve()),
        )
        _scanner_component_error = None
        return _scanner_component
    except Exception as exc:  # pragma: no cover
        _scanner_component_error = exc
        raise RuntimeError(
            f"QR scanner component initialization failed: {type(exc).__name__}: {exc}"
        ) from exc


def render_manual_bill_qr_scanner(key: str = "manual_parts_inventory_qr_scanner"):
    component = _get_scanner_component()
    return component(key=key, default=None)
