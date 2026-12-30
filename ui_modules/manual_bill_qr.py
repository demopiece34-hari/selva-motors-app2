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
    One accepted camera scan always contributes one bill quantity; the QR's
    encoded package quantity is returned for audit/display only.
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
    master: Mapping[str, Mapping[str, Any]],
    event_id: str,
    processed_event_ids: Iterable[str] = (),
    max_items: int = 15,
    new_row_index: int | None = None,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """Apply one unique scan event; duplicate part numbers share one row.

    Exactly one physical item is added per unique scan event irrespective of
    the QR-encoded pack quantity.
    """
    processed = list(processed_event_ids)
    if event_id and event_id in processed:
        return items, processed, "duplicate_event"
    if not event_id:
        return items, processed, "missing_event_id"

    part = master.get(parsed.part_number)
    if not part:
        processed.append(event_id)
        return items, processed[-200:], "unknown_part"

    updated = [dict(item) for item in items]
    existing = next((item for item in updated if normalize_part_number(item.get("Part Number")) == parsed.part_number), None)
    if existing is not None:
        existing["Qty"] = int(existing.get("Qty", 0)) + 1
        old_rate = Decimal(str(existing.get("Rate", parsed.price))).quantize(Decimal("0.01"))
        existing["Rate"] = parsed.price
        existing["Amount"] = (Decimal(existing["Qty"]) * parsed.price).quantize(Decimal("0.01"))
        existing["Price Changed"] = old_rate != parsed.price
        # Preserve the same table row and index; never append a duplicate part.
    else:
        if len(updated) >= max_items:
            return items, processed, "bill_row_limit"
        updated.append({
            "Part Number": parsed.part_number,
            "row_index": len(updated) if new_row_index is None else int(new_row_index),
            "Spare Name": str(part.get("Part Name", "")).strip(),
            "Brand": str(part.get("Brand", "")).strip(),
            "Compatible Model": str(part.get("Compatible Model", "")).strip(),
            "Master Selling Price": part.get("Master Selling Price"),
            "Qty": 1,
            "Rate": parsed.price,
            "Amount": parsed.price.quantize(Decimal("0.01")),
            "Price Changed": False,
            "Scanned": True,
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
) -> str:
    """Stable fingerprint used to invalidate Verify when any bill input changes."""
    import hashlib
    import json

    canonical_rows = []
    for row in spare_rows:
        name = str(row.get("Spare Name", "")).strip()
        if not name:
            continue
        canonical_rows.append({
            "Part Number": normalize_part_number(row.get("Part Number", "")),
            "Spare Name": name,
            "Qty": int(row.get("Qty", 0)),
            "Rate": str(Decimal(str(row.get("Rate", 0))).quantize(Decimal("0.01"))),
        })
    payload = {
        "Customer Name": str(customer_name or "").strip(),
        "Registration Number": str(reg_no or "").strip().upper(),
        "Bike Model": str(bike_model or "").strip(),
        "Service Type": str(service_type or "").strip(),
        "Spare Rows": canonical_rows,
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
) -> list[str]:
    errors: list[str] = []
    if not str(customer_name or "").strip():
        errors.append("Customer Name is required.")
    if not str(reg_no or "").strip():
        errors.append("Registration Number is required.")
    if not str(bike_model or "").strip():
        errors.append("Bike Model is required.")
    if not str(service_type or "").strip():
        errors.append("Service Type is required.")
    valid_rows = 0
    for index, row in enumerate(spare_rows, start=1):
        name = str(row.get("Spare Name", "")).strip()
        part_number = normalize_part_number(row.get("Part Number", ""))
        if row.get("Scanned") and not part_number:
            errors.append(f"Spare row {index}: scanned Part Number is missing.")
        if row.get("Scanned") and not name:
            errors.append(f"Spare row {index}: scanned Part Name is missing.")
        if not name:
            continue
        try:
            qty = int(row.get("Qty", 0))
            rate = Decimal(str(row.get("Rate", 0)))
        except (TypeError, ValueError, InvalidOperation):
            errors.append(f"Spare row {index}: quantity or unit price is invalid.")
            continue
        if qty < 1:
            errors.append(f"Spare row {index}: quantity must be at least 1.")
        if not rate.is_finite() or rate < 0:
            errors.append(f"Spare row {index}: unit price cannot be negative.")
        valid_rows += 1
    labour = Decimal("0")
    try:
        labour = Decimal(str(labour_amount or 0))
        if not labour.is_finite() or labour < 0:
            errors.append("Labour Amount cannot be negative.")
    except (TypeError, ValueError, InvalidOperation):
        errors.append("Labour Amount is invalid.")
    if valid_rows == 0 and labour <= 0:
        errors.append("Add at least one spare part or a labour amount before verifying.")
    return errors


# The browser scanner is a Streamlit component. The parser above remains usable
# in test environments where Streamlit is not installed.
try:  # pragma: no cover - component host is exercised in the live Streamlit app
    import streamlit.components.v1 as components
    _scanner_component = components.declare_component(
        "selva_manual_bill_qr_scanner",
        path=str(QR_COMPONENT_DIR),
    )
except Exception:  # pragma: no cover
    _scanner_component = None


def render_manual_bill_qr_scanner(key: str = "manual_bill_qr_scanner"):
    if _scanner_component is None:
        raise RuntimeError("Streamlit custom component support is unavailable.")
    return _scanner_component(key=key, default=None)
