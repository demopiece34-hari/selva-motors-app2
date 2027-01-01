"""Centralized, policy-enforced Google Sheets access for Selva Motors ERP.

Business-data reads are intentionally restricted to explicit authentication and
report-generation purposes. Normal page code cannot read invoice records. The
invoice append path may inspect row 1 once to safely add/map the permitted Oil
Amount header; it never downloads the invoice data body or rewrites old rows.
"""
from __future__ import annotations

from collections import Counter
import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Callable, Mapping, Optional
import hmac
import uuid
from zoneinfo import ZoneInfo

from rto_plate_code import is_stored_code_hmac

import pandas as pd

try:
    import streamlit as st
except Exception:  # pragma: no cover - useful for isolated tests
    st = None


AUTH_SHEET = "employees"
REPORT_SHEETS = {"invoices", "attendance"}
APPEND_SHEETS = {"employees", "attendance", "invoices", "delete_requests", "manual_invoices", "employee_profiles", "employee_roles", "employee_permissions", "employee_salary", "salary_history", "employee_access_logs", "salary_policies"}
RANGE_UPDATE_SHEETS = {"employees", "delete_requests", "branch_settings"}
ROW_DELETE_SHEETS = {"invoices"}
AUTH_COLUMNS = ["User ID", "Password", "Employee Name", "Role", "Status", "Location"]
EMPLOYEE_BASE_HEADERS = ["User ID", "Password", "Employee Name", "Role", "Status"]
BRANCH_SETTINGS_HEADERS = ["Branch", "Latitude", "Longitude", "Allowed Radius"]
LEGACY_RTO_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "HSRP Upload", "Application Status", "RC Download",
]
RTO_V1_PRE_DATE_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number", "HSRP Upload",
    "Application Status", "RC Download",
]
RTO_V1_PRE_MONTH_COLUMNS = RTO_V1_PRE_DATE_COLUMNS + ["RTO Record Date"]
RTO_V1_COLUMNS = RTO_V1_PRE_MONTH_COLUMNS + ["RTO Entry Month"]
RTO_V2_PRE_DATE_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number", "HSRP Upload",
    "Plate Received", "Application Status", "RC Download",
]
RTO_V2_PRE_MONTH_COLUMNS = RTO_V2_PRE_DATE_COLUMNS + ["RTO Record Date"]
RTO_V2_COLUMNS = RTO_V2_PRE_MONTH_COLUMNS + ["RTO Entry Month"]
# Final approved layout preserves the original 12 columns in their order and
# appends Customer Received as column M.
RTO_PRE_DATE_COLUMNS = RTO_V2_PRE_DATE_COLUMNS
RTO_PRE_MONTH_COLUMNS = RTO_V2_PRE_MONTH_COLUMNS
RTO_COLUMNS = RTO_V2_COLUMNS + ["Customer Received"]
# The previously deployed 13-column layout placed Customer Received at J.
# It is migrated in-place using Google Sheets moveDimension (no row rewrite).
RTO_INTERLEAVED_CUSTOMER_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number", "HSRP Upload",
    "Plate Received", "Application Status", "Customer Received", "RC Download",
    "RTO Record Date", "RTO Entry Month",
]
LEGACY_RTO_MONTHLY_SERIAL_COLUMNS = RTO_V1_PRE_MONTH_COLUMNS + ["Monthly Serial No"]
RTO_STATUS_VALUES = {
    "HSRP Upload": {"Pending", "OK"},
    "Application Status": {"Submitted", "Data Already Submitted", "No Vehicle Data"},
    "Customer Received": {"Pending", "Received", "Old Received Approval Pending", "Old Received"},
    "RC Download": {"Pending", "OK"},
}
EMPLOYEE_BRANCHES = {"kilvelur": "Kilvelur", "thirukkuvalai": "Thirukkuvalai"}

_AUDIT_LOCK = RLock()
_API_AUDIT: list[dict[str, Any]] = []
_CACHED_CLIENT = None
_DEFAULT_GATEWAY: Optional["GoogleSheetsAccess"] = None
_ATTENDANCE_APPEND_CAPABILITY: Any = None
# Process-wide mutex shared by all Streamlit user sessions in this Python app
# process. It serializes read/allocate/append among threads in this instance.
# It is not a distributed lock across separate app processes/replicas.
_RTO_WRITE_LOCK = RLock()
# Serialize inventory read/recheck/append-or-cell-update operations within this app process.
_MANUAL_PARTS_INVENTORY_LOCK = RLock()
# Daily Manual Bill IDs are allocated from the existing manual_invoices tab.
# This process-wide lock serializes the read/allocate/append sequence across
# Streamlit sessions served by this Python process.
_MANUAL_BILL_ID_LOCK = RLock()
MANUAL_PARTS_INVENTORY_SHEET = "Manual Parts Inventory"


def configure_attendance_append_capability(capability: Any) -> Any:
    """Install once and return the stable capability across Streamlit reruns."""
    global _ATTENDANCE_APPEND_CAPABILITY
    if capability is None:
        raise ValueError("Attendance append capability cannot be empty.")
    if _ATTENDANCE_APPEND_CAPABILITY is None:
        _ATTENDANCE_APPEND_CAPABILITY = capability
    # Streamlit may re-execute app.py and create a fresh local object. Always
    # return the already-installed gateway capability so reruns stay valid.
    return _ATTENDANCE_APPEND_CAPABILITY


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record_api_call(
    operation: str,
    function_name: str,
    sheet_name: str = "",
    purpose: str = "",
    allowed: bool = True,
    reason: str = "",
) -> None:
    event = {
        "timestamp_utc": _now_iso(),
        "function": function_name,
        "operation": operation,
        "sheet": sheet_name,
        "purpose": purpose,
        "allowed": bool(allowed),
        "reason": reason,
    }
    with _AUDIT_LOCK:
        _API_AUDIT.append(event)


def get_api_call_audit() -> list[dict[str, Any]]:
    with _AUDIT_LOCK:
        return [dict(item) for item in _API_AUDIT]


def get_api_call_audit_summary() -> list[dict[str, Any]]:
    with _AUDIT_LOCK:
        grouped: dict[tuple[str, str, str, str, str, bool], int] = Counter(
            (x["function"], x["operation"], x["sheet"], x["purpose"], x["reason"], x["allowed"])
            for x in _API_AUDIT
        )
    return [
        {
            "Function": key[0],
            "Operation": key[1],
            "Sheet": key[2],
            "Purpose": key[3],
            "Reason": key[4],
            "Calls": count,
            "Allowed": key[5],
        }
        for key, count in sorted(grouped.items())
    ]


def reset_api_call_audit() -> None:
    with _AUDIT_LOCK:
        _API_AUDIT.clear()


def _column_name(index: int) -> str:
    """Convert a 1-based column number to an A1 column label."""
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _has_live_streamlit_context() -> bool:
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        return get_script_run_ctx(suppress_warning=True) is not None
    except Exception:
        return False


@dataclass
class GoogleSheetsAccess:
    """Small injectable gateway; accepts a fake client in unit tests."""

    spreadsheet_id: str
    schemas: Mapping[str, list[str]]
    client: Any = None
    client_factory: Optional[Callable[[], Any]] = None

    def __post_init__(self) -> None:
        self._spreadsheet = None
        self._worksheets: dict[str, Any] = {}
        self._worksheet_headers: dict[str, list[str]] = {}
        self._attendance_datetime_format_applied = False
        self._rto_worksheet_ready = False
        self._spare_master_worksheet_name: str | None = None

    def _ensure_attendance_datetime_formats(self, worksheet: Any) -> None:
        """Format the existing attendance Date/Time columns without reading sheet data.

        Existing Google Sheets date/time serials remain unchanged; this only changes
        their display format. The format applies to the full A and B columns so
        historical rows and future appended rows display consistently.
        """
        if self._attendance_datetime_format_applied:
            return

        sheet_id = getattr(worksheet, "id", None)
        if sheet_id is None:
            raise RuntimeError("Attendance worksheet ID is unavailable; Date/Time formatting was not applied.")

        requests = [
            {
                "repeatCell": {
                    "range": {
                        "sheetId": int(sheet_id),
                        "startColumnIndex": 0,
                        "endColumnIndex": 1,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "numberFormat": {"type": "DATE", "pattern": "dd-mm-yyyy"}
                        }
                    },
                    "fields": "userEnteredFormat.numberFormat",
                }
            },
            {
                "repeatCell": {
                    "range": {
                        "sheetId": int(sheet_id),
                        "startColumnIndex": 1,
                        "endColumnIndex": 2,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "numberFormat": {"type": "TIME", "pattern": "hh:mm:ss AM/PM"}
                        }
                    },
                    "fields": "userEnteredFormat.numberFormat",
                }
            },
        ]
        _record_api_call(
            "WRITE", "spreadsheet.batch_update", "attendance",
            "attendance_datetime_format", True,
            "Apply DD-MM-YYYY and 12-hour AM/PM display formats to existing Date and Time columns; no sheet data is read or rewritten.",
        )
        self._get_spreadsheet().batch_update({"requests": requests})
        self._attendance_datetime_format_applied = True

    def _ensure_write_sheet(self, sheet_name: str, allowed_sheets: set[str], operation: str) -> None:
        if sheet_name not in allowed_sheets or sheet_name not in self.schemas:
            raise PermissionError(f"Google Sheets {operation} blocked for worksheet: {sheet_name}")

    def _get_client(self):
        if self.client is not None:
            return self.client
        if self.client_factory is not None:
            self.client = self.client_factory()
            return self.client
        return _authorize_client()

    def _get_spreadsheet(self):
        if self._spreadsheet is not None:
            return self._spreadsheet
        if not self.spreadsheet_id:
            raise RuntimeError("SHEET_ID is missing in Streamlit secrets.")
        client = self._get_client()
        if client is None:
            raise RuntimeError("Google Sheets client is not configured.")
        _record_api_call("META_READ", "open_by_key", reason="Open spreadsheet metadata")
        self._spreadsheet = client.open_by_key(self.spreadsheet_id)
        return self._spreadsheet

    def _get_worksheet(self, sheet_name: str):
        if sheet_name in self._worksheets:
            return self._worksheets[sheet_name]
        # Resolve an existing tab only. Missing sheets fail closed rather than
        # silently creating tabs or writing rows under an unexpected schema.
        spreadsheet = self._get_spreadsheet()
        _record_api_call("META_READ", "worksheet", sheet_name, reason="Resolve existing worksheet metadata")
        worksheet = spreadsheet.worksheet(sheet_name)
        self._worksheets[sheet_name] = worksheet
        return worksheet

    def read_sheet(self, sheet_name: str, *, purpose: Optional[str], columns: Optional[list[str]] = None) -> pd.DataFrame:
        if purpose == "auth":
            allowed = sheet_name == AUTH_SHEET
            selected_columns = AUTH_COLUMNS
        elif purpose == "report":
            allowed = sheet_name in REPORT_SHEETS and bool(columns)
            selected_columns = list(columns or [])
        elif purpose == "rto":
            role = str(st.session_state.get("role", "")) if st is not None else ""
            logged_in = bool(st.session_state.get("logged_in")) if st is not None else False
            requested = list(columns or [])
            allowed = logged_in and sheet_name == "rto" and requested == RTO_COLUMNS
            selected_columns = requested
        elif purpose in {"access_config", "employee_admin", "self_profile", "payroll", "branch_config", "attendance_guard"}:
            role = str(st.session_state.get("role", "")) if st is not None else ""
            access = st.session_state.get("_employee_access", {}) if st is not None else {}
            permissions = set(access.get("permissions", []))
            is_admin = role in {"Admin", "Super Admin"} or bool(access.get("is_admin"))
            logged_in = bool(st.session_state.get("logged_in")) if st is not None else False
            if purpose == "access_config":
                allowed = logged_in and sheet_name in {"employee_roles", "employee_permissions"}
            elif purpose == "employee_admin":
                allowed = logged_in and is_admin and sheet_name in {"employees", "employee_profiles", "employee_roles", "employee_permissions", "employee_access_logs"}
            elif purpose == "self_profile":
                allowed = logged_in and sheet_name in {"employee_profiles", "employee_salary", "salary_history"}
            elif purpose == "branch_config":
                # Branch coordinates are needed by authenticated attendance users;
                # edits remain Admin-only through update_range().
                allowed = logged_in and sheet_name == "branch_settings"
            elif purpose == "attendance_guard":
                # One-per-day protection reads only Date and User ID, and only
                # at final attendance submission. No other attendance fields
                # or worksheets are available through this purpose.
                requested = set(columns or [])
                allowed = (
                    logged_in
                    and sheet_name == "attendance"
                    and bool(requested)
                    and requested.issubset({"Date", "User ID"})
                )
            else:
                allowed = logged_in and (is_admin or "salary_management" in permissions) and sheet_name in {"employees", "employee_salary", "salary_history", "salary_policies"}
            selected_columns = list(columns or self.schemas.get(sheet_name, []))
        else:
            allowed = False
            selected_columns = []

        if not allowed:
            _record_api_call(
                "BLOCKED_READ", "read_sheet", sheet_name, str(purpose or "normal"), False,
                "Business-data read is restricted to employee authentication and explicit reports.",
            )
            raise PermissionError(
                "Google Sheets READ blocked. Only login authentication and explicit report generation may read business data."
            )

        schema_columns = list(self.schemas.get(sheet_name, []))
        if not selected_columns:
            selected_columns = schema_columns
        if (
            not schema_columns
            or not selected_columns
            or len(set(selected_columns)) != len(selected_columns)
            or any(column not in schema_columns for column in selected_columns)
        ):
            raise PermissionError("Explicit, unique report columns from the approved worksheet schema are required.")

        if purpose == "rto":
            return self._read_rto_snapshot()

        worksheet = self._get_worksheet(sheet_name)
        if sheet_name == "attendance" and purpose in {"attendance_guard", "report"}:
            # Format before reading so duplicate checks and reports receive readable
            # DD-MM-YYYY values instead of raw Sheets serial numbers.
            self._ensure_attendance_datetime_formats(worksheet)
        # Group only the requested columns into contiguous A1 ranges. Multiple ranges
        # are fetched with one batch_get HTTP request, not one request per column.
        selected_indexes = sorted({schema_columns.index(column) + 1 for column in selected_columns})
        groups: list[list[int]] = []
        for index in selected_indexes:
            if not groups or index != groups[-1][-1] + 1:
                groups.append([index])
            else:
                groups[-1].append(index)
        ranges = [f"{_column_name(group[0])}:{_column_name(group[-1])}" for group in groups]

        if len(ranges) == 1:
            _record_api_call(
                "READ", "worksheet.get", sheet_name, purpose, True,
                f"Read only required columns {ranges[0]} for {purpose}.",
            )
            range_values = [worksheet.get(ranges[0])]
        else:
            _record_api_call(
                "READ", "worksheet.batch_get", sheet_name, purpose, True,
                f"Read only required ranges {', '.join(ranges)} for {purpose} in one batch request.",
            )
            batch_get = getattr(worksheet, "batch_get", None)
            if callable(batch_get):
                range_values = batch_get(ranges)
            else:
                # Older gspread-compatible clients still get one bounded read.
                fallback = f"{_column_name(selected_indexes[0])}:{_column_name(selected_indexes[-1])}"
                range_values = [worksheet.get(fallback)]
                groups = [list(range(selected_indexes[0], selected_indexes[-1] + 1))]

        # Confirm the configured column order before mapping values. This avoids
        # silently mislabelling report data if a worksheet header was manually moved.
        group_columns = [[schema_columns[index - 1] for index in group] for group in groups]
        auth_location_header_present = True
        for values, columns_in_group in zip(range_values, group_columns):
            if not values:
                continue
            for offset, expected_header in enumerate(columns_in_group):
                actual_header = str(values[0][offset]).strip() if offset < len(values[0]) else ""
                if purpose == "auth" and expected_header == "Location" and actual_header != "Location":
                    # Until an Admin initializes the Location header, never interpret
                    # an unlabelled F-column value as an employee branch assignment.
                    auth_location_header_present = False
                    continue
                if actual_header and actual_header != expected_header:
                    raise ValueError(
                        f"Worksheet '{sheet_name}' header mismatch at '{expected_header}': found '{actual_header}'."
                    )

        # Reconstruct the selected frame by original worksheet row index.
        row_count = max((len(values) for values in range_values if values), default=0)
        result_rows: list[dict[str, Any]] = []
        for row_index in range(1, row_count):
            record: dict[str, Any] = {}
            for values, columns_in_group in zip(range_values, group_columns):
                row = values[row_index] if row_index < len(values) else []
                for offset, column in enumerate(columns_in_group):
                    record[column] = row[offset] if offset < len(row) else ""
            result_rows.append(record)
        result = pd.DataFrame(result_rows, columns=selected_columns).fillna("")
        if purpose == "auth" and "Location" in result.columns and not auth_location_header_present:
            result["Location"] = ""
        return result

    @staticmethod
    def _manual_inventory_normalize_part_number(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or "")).upper()

    @staticmethod
    def _manual_inventory_price(value: Any) -> Any:
        from decimal import Decimal, InvalidOperation

        raw = re.sub(r"[₹,\s]", "", str(value or ""))
        if not raw:
            raise ValueError("The existing Manual Parts Inventory Price cell is blank.")
        try:
            price = Decimal(raw).quantize(Decimal("0.01"))
        except InvalidOperation as exc:
            raise ValueError(f"Invalid inventory price value: {value!r}.") from exc
        if not price.is_finite() or price <= 0:
            raise ValueError("Inventory Price must be a valid amount greater than zero.")
        return price

    @staticmethod
    def _manual_inventory_is_worksheet_not_found(exc: Exception) -> bool:
        # gspread raises WorksheetNotFound for an absent tab. Do not treat
        # permission, authentication, timeout, or other API errors as absence.
        return exc.__class__.__name__ == "WorksheetNotFound"

    @staticmethod
    def _manual_inventory_write_headers(worksheet: Any, reason: str) -> None:
        headers = ["Part Number", "Part Description", "Price"]
        _record_api_call(
            "WRITE", "worksheet.update", MANUAL_PARTS_INVENTORY_SHEET,
            "manual_parts_inventory_setup", True, reason,
        )
        try:
            # Only the header cells A1:C1 are written. Existing inventory rows
            # and all other worksheets/cells are left untouched.
            worksheet.update("A1:C1", [headers], value_input_option="RAW")
        except Exception as exc:
            raise RuntimeError(
                f"Could not set the three headers in '{MANUAL_PARTS_INVENTORY_SHEET}': "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    def _manual_inventory_get_or_create_worksheet(self) -> Any:
        if MANUAL_PARTS_INVENTORY_SHEET in self._worksheets:
            return self._worksheets[MANUAL_PARTS_INVENTORY_SHEET]

        spreadsheet = self._get_spreadsheet()
        _record_api_call(
            "META_READ", "spreadsheet.worksheet", MANUAL_PARTS_INVENTORY_SHEET,
            "manual_parts_inventory", True,
            "Resolve the exact inventory tab; create it only when that exact tab is absent.",
        )
        try:
            worksheet = spreadsheet.worksheet(MANUAL_PARTS_INVENTORY_SHEET)
        except Exception as exc:
            if not self._manual_inventory_is_worksheet_not_found(exc):
                raise RuntimeError(
                    f"Unable to open '{MANUAL_PARTS_INVENTORY_SHEET}': {type(exc).__name__}: {exc}"
                ) from exc
            _record_api_call(
                "WRITE", "spreadsheet.add_worksheet", MANUAL_PARTS_INVENTORY_SHEET,
                "manual_parts_inventory_setup", True,
                "Create the one exact required inventory tab because it does not exist; do not create a second copy.",
            )
            try:
                worksheet = spreadsheet.add_worksheet(
                    title=MANUAL_PARTS_INVENTORY_SHEET, rows=1000, cols=3
                )
            except Exception as create_exc:
                raise RuntimeError(
                    f"Could not create the required '{MANUAL_PARTS_INVENTORY_SHEET}' worksheet: "
                    f"{type(create_exc).__name__}: {create_exc}"
                ) from create_exc
            self._worksheets[MANUAL_PARTS_INVENTORY_SHEET] = worksheet
            self._manual_inventory_write_headers(
                worksheet, "Initialize A1:C1 in the newly created exact inventory tab."
            )
            return worksheet

        self._worksheets[MANUAL_PARTS_INVENTORY_SHEET] = worksheet
        return worksheet

    def _manual_inventory_read_payload(self) -> tuple[Any, list[str], dict[str, int], list[dict[str, Any]]]:
        """Read and validate the exact inventory tab, repairing only a blank or known combined header."""
        worksheet = self._manual_inventory_get_or_create_worksheet()
        _record_api_call(
            "READ", "worksheet.get", MANUAL_PARTS_INVENTORY_SHEET,
            "manual_parts_inventory", True,
            "Read existing inventory rows A:Z after exact-tab setup; no inventory records are rewritten.",
        )
        try:
            values = worksheet.get("A:Z")
        except Exception as exc:
            raise RuntimeError(
                f"Unable to read '{MANUAL_PARTS_INVENTORY_SHEET}': "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if not values or not any(str(value or "").strip() for value in (values[0] if values else [])):
            self._manual_inventory_write_headers(
                worksheet, "Initialize missing headers in the existing empty inventory tab."
            )
            values = [["Part Number", "Part Description", "Price"]]

        headers = [str(value or "").strip() for value in values[0]]
        nonempty_headers = [header for header in headers if header]
        combined_header = re.sub(r"[^a-z0-9]", "", " ".join(nonempty_headers).casefold())
        if len(nonempty_headers) == 1 and combined_header == "partnumberpartdescriptionprice":
            # A common setup mistake is pasting all three headings into A1 as
            # one text value. Repair just A1:C1; retain every data row below.
            self._manual_inventory_write_headers(
                worksheet, "Split the recognized combined A1 header into the required A1:C1 cells."
            )
            headers = ["Part Number", "Part Description", "Price"]
        normalized_headers: dict[str, int] = {}
        for index, header in enumerate(headers):
            key = re.sub(r"[^a-z0-9]", "", header.casefold())
            if key:
                if key in normalized_headers:
                    raise RuntimeError(
                        f"The '{MANUAL_PARTS_INVENTORY_SHEET}' worksheet contains duplicate header '{header}'."
                    )
                normalized_headers[key] = index

        aliases = {
            "part_number": (
                "Part Number", "Part No", "Part No.", "Part Code",
                "Spare Part No", "Spare Part Number", "Item Code", "Material Code",
            ),
            "description": (
                "Part Description", "Description", "Part Name", "Spare Description",
                "Spare Name", "Item Name", "Material Description",
            ),
            "price": ("Price", "Rate", "Selling Price", "Sale Price", "MRP", "Unit Price"),
        }
        indexes: dict[str, int] = {}
        for field, names in aliases.items():
            for name in names:
                normalized = re.sub(r"[^a-z0-9]", "", name.casefold())
                if normalized in normalized_headers:
                    indexes[field] = normalized_headers[normalized]
                    break
            if field not in indexes:
                raise RuntimeError(
                    f"The existing '{MANUAL_PARTS_INVENTORY_SHEET}' worksheet is missing a supported "
                    f"{field.replace('_', ' ')} header. Existing headers: "
                    + ", ".join(header for header in headers if header)
                )

        records: list[dict[str, Any]] = []
        for row_number, row in enumerate(values[1:], start=2):
            part_number = str(row[indexes["part_number"]] if indexes["part_number"] < len(row) else "").strip()
            description = str(row[indexes["description"]] if indexes["description"] < len(row) else "").strip()
            price_value = row[indexes["price"]] if indexes["price"] < len(row) else ""
            if not part_number:
                continue
            records.append({
                "Part Number": part_number,
                "Part Description": description,
                "Price": str(price_value or "").strip(),
                "_row_number": row_number,
            })
        return worksheet, headers, indexes, records

    def _require_manual_inventory_login(self) -> None:
        logged_in = bool(st.session_state.get("logged_in")) if st is not None else False
        if not logged_in:
            _record_api_call(
                "BLOCKED_READ", "manual_parts_inventory", MANUAL_PARTS_INVENTORY_SHEET,
                "manual_parts_inventory", False, "Authenticated access is required.",
            )
            raise PermissionError("Please sign in before accessing Manual Parts Inventory.")

    def read_manual_parts_inventory(self) -> list[dict[str, Any]]:
        """Read the exact existing Manual Parts Inventory worksheet, preserving its schema."""
        self._require_manual_inventory_login()
        _, _, _, records = self._manual_inventory_read_payload()
        return records

    def process_manual_parts_inventory_qr(
        self, part_number: str, qr_price: Any, description: str | None = None
    ) -> dict[str, Any]:
        """Recheck a scanned part and append once or update only its Price cell.

        The lock prevents duplicate read/append races among sessions handled by
        this Python process. A fresh worksheet read is performed inside the lock
        for every save/update decision.
        """
        from decimal import Decimal, InvalidOperation

        self._require_manual_inventory_login()
        original_part_number = str(part_number or "").strip()
        normalized_part_number = self._manual_inventory_normalize_part_number(original_part_number)
        if not normalized_part_number or not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{4,31}", normalized_part_number):
            raise ValueError("QR Part Number is invalid.")
        try:
            new_price = Decimal(re.sub(r"[₹,\s]", "", str(qr_price or ""))).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("QR Price is invalid.") from exc
        if not new_price.is_finite() or new_price <= 0:
            raise ValueError("QR Price must be greater than zero.")

        entered_description = str(description or "").strip().upper()
        with _MANUAL_PARTS_INVENTORY_LOCK:
            worksheet, headers, indexes, records = self._manual_inventory_read_payload()
            matches = [
                record for record in records
                if self._manual_inventory_normalize_part_number(record.get("Part Number")) == normalized_part_number
            ]
            if len(matches) > 1:
                raise RuntimeError(
                    f"Duplicate Part Number '{normalized_part_number}' already exists more than once in "
                    f"'{MANUAL_PARTS_INVENTORY_SHEET}'. No write was performed."
                )

            if not matches:
                if not entered_description:
                    return {
                        "status": "new_part", "Part Number": original_part_number,
                        "Part Description": "", "Price": new_price,
                    }
                # This fresh read under the inventory lock is the mandatory
                # pre-append recheck; append only after confirming no match.
                if not entered_description.strip():
                    raise ValueError("Part Description is required.")
                row_values: list[Any] = [""] * len(headers)
                row_values[indexes["part_number"]] = original_part_number
                row_values[indexes["description"]] = entered_description
                row_values[indexes["price"]] = float(new_price)
                _record_api_call(
                    "WRITE", "worksheet.append_row", MANUAL_PARTS_INVENTORY_SHEET,
                    "manual_parts_inventory", True,
                    "Append one complete new part record in the existing header order; do not create or rewrite the worksheet.",
                )
                try:
                    worksheet.append_row(
                        row_values, value_input_option="USER_ENTERED", insert_data_option="INSERT_ROWS"
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"Google Sheets could not save the new inventory part: {type(exc).__name__}: {exc}"
                    ) from exc
                return {
                    "status": "saved", "Part Number": original_part_number,
                    "Part Description": entered_description, "Price": new_price,
                }

            existing = matches[0]
            existing_price = self._manual_inventory_price(existing.get("Price"))
            result = {
                "Part Number": existing["Part Number"],
                "Part Description": existing.get("Part Description", ""),
                "Existing Price": existing_price,
                "QR Price": new_price,
                "Price": existing_price,
            }
            if new_price > existing_price:
                row_number = int(existing["_row_number"])
                price_column = int(indexes["price"]) + 1
                _record_api_call(
                    "WRITE", "worksheet.update_cell", MANUAL_PARTS_INVENTORY_SHEET,
                    "manual_parts_inventory", True,
                    "Update only the existing row's Price cell because the newly scanned QR price is higher.",
                )
                try:
                    worksheet.update_cell(row_number, price_column, float(new_price))
                except Exception as exc:
                    raise RuntimeError(
                        f"Google Sheets could not update the inventory Price cell: {type(exc).__name__}: {exc}"
                    ) from exc
                result.update({"status": "price_updated", "Price": new_price})
                return result
            if new_price == existing_price:
                result["status"] = "part_already_exists"
                return result
            result["status"] = "lower_price"
            return result

    def read_manual_bill_technician_names(self) -> list[str]:
        """Read active technician names only from the existing employees master.

        Passwords, user IDs and unrelated employee fields are never fetched.
        """
        logged_in = bool(st.session_state.get("logged_in")) if st is not None else False
        if not logged_in:
            raise PermissionError("Please sign in before loading the technician list.")
        worksheet = self._get_worksheet("employees")
        _record_api_call(
            "READ", "worksheet.get", "employees", "manual_bill_technicians", True,
            "Read only Employee Name, Role and Status (C:E) for the Manual Bill technician dropdown.",
        )
        values = worksheet.get("C:E")
        if not values:
            raise RuntimeError("The existing employees worksheet has no header row.")
        expected = ["Employee Name", "Role", "Status"]
        actual = [str(value or "").strip() for value in values[0][:3]]
        if actual != expected:
            raise RuntimeError(
                "The existing employees worksheet headers do not match the supported technician source. "
                f"Expected C:E = {expected}; found {actual}. No employee data was changed."
            )
        names: list[str] = []
        seen: set[str] = set()
        for row in values[1:]:
            name = str(row[0] if len(row) > 0 else "").strip()
            role = str(row[1] if len(row) > 1 else "").strip().casefold()
            status = str(row[2] if len(row) > 2 else "").strip().casefold()
            key = name.casefold()
            if name and "technician" in role and status == "active" and key not in seen:
                names.append(name)
                seen.add(key)
        return names

    def create_manual_bill_with_daily_id(
        self, date_prefix: str, record_factory: Callable[[str], Mapping[str, Any]]
    ) -> tuple[str, dict[str, Any]]:
        """Allocate YYYYMMDD-XXX and append the matching bill row atomically in-process.

        The existing manual_invoices worksheet is the sole persistence source.
        The callback must finish creating and validating the PDF before this
        method appends the row. If the append fails, the generated local PDF is
        removed so an unsuccessful save does not consume a serial.
        """
        logged_in = bool(st.session_state.get("logged_in")) if st is not None else False
        if not logged_in:
            raise PermissionError("Please sign in before generating a Manual Bill.")
        prefix = str(date_prefix or "").strip()
        if not re.fullmatch(r"\d{8}", prefix):
            raise ValueError("Manual Bill date prefix must use YYYYMMDD format.")
        if "manual_invoices" not in self.schemas:
            raise RuntimeError("The existing manual_invoices schema is not configured.")

        with _MANUAL_BILL_ID_LOCK:
            worksheet = self._get_worksheet("manual_invoices")
            _record_api_call(
                "READ", "worksheet.get", "manual_invoices", "manual_bill_id", True,
                "Read only the existing Manual Bill ID column to allocate the next daily serial.",
            )
            values = worksheet.get("A:A")
            header = str(values[0][0] if values and values[0] else "").strip()
            if header != "Manual Bill ID":
                raise RuntimeError(
                    "The existing manual_invoices worksheet must have 'Manual Bill ID' in A1. "
                    f"Found: {header or '(blank)'}. No bill was saved."
                )
            serials = []
            pattern = re.compile(rf"^{re.escape(prefix)}-(\d{{3}})$")
            for row in values[1:]:
                cell = str(row[0] if row else "").strip()
                match = pattern.fullmatch(cell)
                if match:
                    serials.append(int(match.group(1)))
            next_serial = max(serials, default=0) + 1
            if next_serial > 999:
                raise RuntimeError(
                    f"Daily Manual Bill serial limit reached for {prefix}; no bill was saved."
                )
            bill_id = f"{prefix}-{next_serial:03d}"
            record = dict(record_factory(bill_id))
            supplied_id = str(record.get("Manual Bill ID", bill_id)).strip()
            if supplied_id != bill_id:
                raise ValueError("The Manual Bill record factory returned a mismatched Bill ID.")
            record["Manual Bill ID"] = bill_id
            saved, detail = self.append_row("manual_invoices", record)
            if not saved:
                pdf_file = str(record.get("PDF File", "") or "").strip()
                if pdf_file:
                    try:
                        from pathlib import Path
                        Path(pdf_file).unlink(missing_ok=True)
                    except Exception:
                        pass
                raise RuntimeError(detail or "Google Sheets did not confirm the manual_invoices record append.")
            return bill_id, record

    def read_spare_master(self) -> list[dict[str, Any]]:
        """Read the existing spare-parts master tab without assuming its title.

        The original QR integration assumed a worksheet titled exactly
        ``Spare Master``. Existing ERP spreadsheets may use names such as
        ``Spares``, ``Parts Master`` or ``Inventory``. We now resolve the tab
        read-only by inspecting existing worksheet metadata and validating the
        actual header row. No sheet, header, row, or formatting is created or
        changed. Ambiguous matches fail closed.
        """
        logged_in = bool(st.session_state.get("logged_in")) if st is not None else False
        if not logged_in:
            _record_api_call(
                "BLOCKED_READ", "read_spare_master", "",
                "manual_bill_qr_spare_lookup", False,
                "Authenticated Manual Bill access is required.",
            )
            raise PermissionError("Please sign in before looking up spare parts.")

        part_number_aliases = (
            "Part Number", "Part No", "Part No.", "Part Code", "Spare Part No",
            "Spare Part Number", "Spare Code", "Item Code", "Material Code",
            "Product Code", "SKU",
        )
        part_name_aliases = (
            "Part Name", "Spare Name", "Spare Part Name", "Part Description",
            "Spare Description", "Description", "Item Name", "Material Description",
            "Product Name",
        )
        brand_aliases = ("Brand", "Make")
        model_aliases = ("Compatible Model", "Model", "Vehicle Model")
        price_aliases = ("Selling Price", "Sale Price", "Rate", "Price", "MRP")

        def header_map(values: list[Any]) -> dict[str, int]:
            return {
                re.sub(r"[^a-z0-9]", "", str(header or "").casefold()): index
                for index, header in enumerate(values)
                if str(header or "").strip()
            }

        def find_index(mapping: Mapping[str, int], aliases: tuple[str, ...]) -> int | None:
            for alias in aliases:
                found = mapping.get(re.sub(r"[^a-z0-9]", "", alias.casefold()))
                if found is not None:
                    return found
            return None

        def parse_values(values: list[list[Any]], title: str) -> list[dict[str, Any]]:
            if not values:
                raise ValueError(f"Worksheet '{title}' is empty or has no header row.")
            headers = [str(value or "").strip() for value in values[0]]
            mapping = header_map(headers)
            part_number_index = find_index(mapping, part_number_aliases)
            part_name_index = find_index(mapping, part_name_aliases)
            if part_number_index is None or part_name_index is None:
                raise ValueError(
                    f"Worksheet '{title}' does not contain both a supported Part Number and Part Name header."
                )
            records: list[dict[str, Any]] = []
            for row in values[1:]:
                if not row:
                    continue
                record = {
                    header: (row[index] if index < len(row) else "")
                    for index, header in enumerate(headers)
                    if header
                }
                part_no = str(row[part_number_index] if part_number_index < len(row) else "").strip()
                part_name = str(row[part_name_index] if part_name_index < len(row) else "").strip()
                if part_no and part_name:
                    records.append(record)
            return records

        def read_candidate(worksheet: Any, title: str) -> tuple[str, list[dict[str, Any]]]:
            _record_api_call(
                "READ", "worksheet.get", title,
                "manual_bill_qr_spare_lookup", True,
                "Read existing A:Z spare master data after validating the real worksheet headers; read-only.",
            )
            try:
                values = worksheet.get("A:Z")
            except Exception as exc:
                raise RuntimeError(
                    f"Unable to read existing candidate worksheet '{title}': {type(exc).__name__}: {exc}"
                ) from exc
            return title, parse_values(values, title)

        def is_missing_worksheet(exc: Exception) -> bool:
            name = type(exc).__name__.casefold()
            message = str(exc).casefold()
            return (
                "worksheetnotfound" in name
                or isinstance(exc, KeyError)
                or ("worksheet" in message and "not found" in message)
            )

        # A previously resolved worksheet is reused for this gateway instance.
        # The application-level five-minute cache normally prevents even this
        # method from running on ordinary Streamlit reruns.
        if self._spare_master_worksheet_name:
            title = self._spare_master_worksheet_name
            worksheet = self._worksheets.get(title)
            if worksheet is not None:
                return read_candidate(worksheet, title)[1]

        spreadsheet = self._get_spreadsheet()
        exact_worksheet = None
        exact_error: Exception | None = None
        try:
            exact_worksheet = self._get_worksheet("Spare Master")
        except Exception as exc:
            if not is_missing_worksheet(exc):
                raise RuntimeError(
                    f"Unable to resolve the existing 'Spare Master' worksheet: {type(exc).__name__}: {exc}"
                ) from exc
            exact_error = exc

        if exact_worksheet is not None:
            try:
                title, records = read_candidate(exact_worksheet, "Spare Master")
                self._spare_master_worksheet_name = title
                return records
            except ValueError:
                # Exact title exists but its headers do not match. Continue with
                # read-only discovery in case the real master uses another tab.
                pass

        list_method = getattr(spreadsheet, "worksheets", None)
        if not callable(list_method):
            available = "unavailable (the Sheets client does not expose worksheet metadata)"
            raise RuntimeError(
                "The configured Google spreadsheet has no usable tab named 'Spare Master', "
                f"and existing worksheet names could not be discovered ({available}). "
                "Check the actual Spare Master tab name and its Part Number/Part Name headers."
            ) from exact_error

        _record_api_call(
            "META_READ", "worksheets", "",
            "manual_bill_qr_spare_lookup", True,
            "Discover existing worksheet titles only; no worksheet contents or schema are modified.",
        )
        try:
            worksheets = list(list_method() or [])
        except Exception as exc:
            raise RuntimeError(
                f"Unable to list existing worksheet names for spare lookup: {type(exc).__name__}: {exc}"
            ) from exc

        # Search plausible existing parts/master tabs first; this avoids reading
        # unrelated customer, invoice, attendance, or RTO worksheets.
        name_tokens = (
            "spare", "part", "item", "material", "inventory", "stock",
            "catalog", "product", "master",
        )
        candidates: list[Any] = []
        seen_titles: set[str] = set()
        for worksheet in worksheets:
            title = str(getattr(worksheet, "title", "") or "").strip()
            normalized_title = re.sub(r"[^a-z0-9]", "", title.casefold())
            if not title or title in seen_titles:
                continue
            if any(token in normalized_title for token in name_tokens):
                candidates.append(worksheet)
                seen_titles.add(title)

        def has_supported_headers(header_values: list[list[Any]] | None, title: str) -> bool:
            if not header_values:
                candidate_errors.append(f"Worksheet '{title}' has no readable header row.")
                return False
            mapping = header_map(header_values[0])
            part_number_index = find_index(mapping, part_number_aliases)
            part_name_index = find_index(mapping, part_name_aliases)
            if part_number_index is None or part_name_index is None:
                candidate_errors.append(
                    f"Worksheet '{title}' does not contain both a supported Part Number and Part Name/Description header."
                )
                return False
            return True

        def inspect_header(worksheet: Any, title: str) -> bool:
            _record_api_call(
                "READ", "worksheet.get", title,
                "manual_bill_qr_spare_lookup_header", True,
                "Read only A1:Z1 to discover the existing spare master schema; read-only.",
            )
            try:
                header_values = worksheet.get("A1:Z1")
            except Exception as exc:
                candidate_errors.append(
                    f"Unable to inspect worksheet '{title}' header: {type(exc).__name__}: {exc}"
                )
                return False
            return has_supported_headers(header_values, title)

        candidate_errors: list[str] = []
        matching: list[tuple[str, Any]] = []
        inspected_titles: set[str] = set()

        for worksheet in candidates:
            title = str(getattr(worksheet, "title", "") or "").strip()
            if not title:
                continue
            inspected_titles.add(title)
            if inspect_header(worksheet, title):
                matching.append((title, worksheet))

        # If no likely-name tab matched, inspect only the header row of the
        # remaining existing tabs. This catches workbooks whose real master is
        # named generically (for example ``Sheet2``) without downloading the
        # unrelated worksheet bodies.
        if not matching:
            for worksheet in worksheets:
                title = str(getattr(worksheet, "title", "") or "").strip()
                if not title or title in inspected_titles:
                    continue
                inspected_titles.add(title)
                if inspect_header(worksheet, title):
                    matching.append((title, worksheet))

        # Prefer a single exact semantic match; never guess between multiple
        # worksheets that both look like valid spare masters.
        if len(matching) > 1:
            preferred = [
                item for item in matching
                if re.sub(r"[^a-z0-9]", "", item[0].casefold()) in {
                    "sparemaster", "sparepartmaster", "partsmaster",
                }
            ]
            if len(preferred) == 1:
                matching = preferred
            else:
                titles = ", ".join(item[0] for item in matching)
                raise RuntimeError(
                    "More than one existing worksheet has compatible spare-master headers: "
                    f"{titles}. Configure the intended existing tab explicitly to avoid an incorrect part lookup."
                )

        if len(matching) == 1:
            title, worksheet = matching[0]
            title, records = read_candidate(worksheet, title)
            self._worksheets[title] = worksheet
            self._spare_master_worksheet_name = title
            return records

        available_titles = [str(getattr(ws, "title", "") or "").strip() for ws in worksheets]
        available_titles = [title for title in available_titles if title]
        title_text = ", ".join(available_titles) if available_titles else "no existing worksheet tabs were returned"
        detail = " ".join(candidate_errors[:3])
        raise RuntimeError(
            "No existing spare-parts master worksheet could be identified in the configured ERP spreadsheet. "
            "The lookup checked existing tabs with spare/part/item/material/inventory/stock/master-like names "
            "and requires both a Part Number (or equivalent) and Part Name/Description (or equivalent) header. "
            f"Available tabs: {title_text}. {detail} "
            "No worksheet or column was created or modified."
        ) from exact_error

    def read_employee_record_for_attendance_qr(self, row_number: int) -> dict[str, Any]:
        """Read exactly one employee row after a valid QR token was resolved.

        The QR registry stores the original employee worksheet row. This method
        re-checks the live User ID, active status and assigned branch at scan time
        without downloading the full employee register.
        """
        if st is None or not bool(st.session_state.get("_qr_attendance_preverified")):
            raise PermissionError("Employee QR must be verified before the employee row can be read.")
        try:
            row_number = int(row_number)
        except (TypeError, ValueError):
            raise ValueError("Invalid employee worksheet row reference.")
        if row_number < 2:
            raise ValueError("Employee worksheet row must be at least 2.")
        worksheet = self._get_worksheet("employees")
        ranges = [f"A{row_number}:A{row_number}", f"C{row_number}:F{row_number}"]
        batch_get = getattr(worksheet, "batch_get", None)
        if callable(batch_get):
            _record_api_call(
                "READ", "worksheet.batch_get", "employees", "attendance_qr_employee_verify", True,
                f"Read only employee ID and public attendance fields at row {row_number}; password column B is excluded.",
            )
            range_values = batch_get(ranges)
            user_values = range_values[0] if len(range_values) > 0 else []
            public_values = range_values[1] if len(range_values) > 1 else []
            user_row = user_values[0] if user_values else []
            public_row = public_values[0] if public_values else []
            row = [user_row[0] if user_row else ""] + list(public_row[:4])
        else:
            # Compatibility fallback for older gspread adapters; use only a
            # bounded row read and never return/store the password field.
            _record_api_call(
                "READ", "worksheet.get", "employees", "attendance_qr_employee_verify", True,
                f"Read the assigned employee row {row_number}; password is discarded immediately.",
            )
            values = worksheet.get(f"A{row_number}:F{row_number}")
            row = values[0] if values else []
            row = [row[0] if len(row) > 0 else ""] + [row[index] if len(row) > index else "" for index in (2, 3, 4, 5)]
        if not row:
            raise LookupError("Assigned employee row is empty or unavailable.")
        headers = ["User ID", "Employee Name", "Role", "Status", "Location"]
        return {header: row[index] if index < len(row) else "" for index, header in enumerate(headers)}

    def _invoice_headers_for_append(self, worksheet: Any, approved_columns: list[str]) -> list[str]:
        """Resolve the live invoice header row and add only the permitted Oil Amount header.

        This narrow row-1 check is cached for this gateway instance. It never reads
        invoice records and never rewrites, reorders, or renames existing headers.
        """
        cached = self._worksheet_headers.get("invoices")
        if cached is None:
            _record_api_call(
                "READ", "worksheet.row_values", "invoices", "schema_migration", True,
                "Read only row 1 once to map invoice append values safely.",
            )
            headers = [str(value or "").strip() for value in worksheet.row_values(1)]
            if not headers:
                raise RuntimeError("Invoice worksheet row 1 is empty. No data was appended; configure the existing headers first.")

            oil_header = "Oil Amount"
            existing_columns = [column for column in approved_columns if column != oil_header]
            missing = [column for column in existing_columns if headers.count(column) != 1]
            if missing:
                raise RuntimeError(
                    "Invoice worksheet headers do not match the existing ERP schema. Missing or duplicate headers: "
                    + ", ".join(missing)
                    + ". No existing columns or records were changed."
                )
            if headers.count(oil_header) > 1:
                raise RuntimeError("More than one Oil Amount header exists. No data was appended; remove the duplicate manually after backup.")
            if oil_header not in headers:
                next_column = len(headers) + 1
                if getattr(worksheet, "col_count", next_column) < next_column:
                    worksheet.add_cols(next_column - int(worksheet.col_count))
                _record_api_call(
                    "WRITE", "worksheet.update_cell", "invoices", "schema_migration", True,
                    "Create the single permitted Oil Amount header at the end of row 1.",
                )
                worksheet.update_cell(1, next_column, oil_header)
                headers.append(oil_header)

            for column in approved_columns:
                if headers.count(column) != 1:
                    raise RuntimeError(f"Invoice header '{column}' is not present exactly once. No invoice row was appended.")
            self._worksheet_headers["invoices"] = headers
            cached = headers
        return list(cached)

    def append_row(
        self, sheet_name: str, row: Mapping[str, Any], *, columns: Optional[list[str]] = None,
        _attendance_capability: Any = None,
    ) -> tuple[bool, str]:
        try:
            if sheet_name == "attendance" and (
                _ATTENDANCE_APPEND_CAPABILITY is None
                or _attendance_capability is not _ATTENDANCE_APPEND_CAPABILITY
            ):
                raise PermissionError("Direct attendance append is blocked. Use the fully validated attendance submission flow.")
            management_sheets = {"employee_profiles", "employee_roles", "employee_permissions", "employee_access_logs"}
            payroll_sheets = {"employee_salary", "salary_history", "salary_policies"}
            if sheet_name in management_sheets | payroll_sheets | {"employees"}:
                role = str(st.session_state.get("role", "")) if st is not None else ""
                access = st.session_state.get("_employee_access", {}) if st is not None else {}
                permissions = set(access.get("permissions", []))
                is_admin = role in {"Admin", "Super Admin"} or bool(access.get("is_admin"))
                if _has_live_streamlit_context():
                    if not bool(st.session_state.get("logged_in")):
                        raise PermissionError("Management writes require an authenticated session.")
                    if sheet_name in payroll_sheets and not (is_admin or "salary_management" in permissions):
                        raise PermissionError("Payroll write denied: salary management permission required.")
                    if sheet_name in management_sheets | {"employees"} and not is_admin:
                        if sheet_name != "employee_profiles" or "photo_upload" not in permissions or str(row.get("User ID", "")).casefold() != str(st.session_state.get("user_id", "")).casefold():
                            raise PermissionError("Employee management write denied. Admin access is required.")
            self._ensure_write_sheet(sheet_name, APPEND_SHEETS, "APPEND")
            ordered_columns = list(columns or self.schemas.get(sheet_name, list(row.keys())))
            if not ordered_columns or any(column not in self.schemas[sheet_name] for column in ordered_columns):
                raise PermissionError("Append columns must be present in the approved worksheet schema.")
            row = dict(row)
            if sheet_name == "employees":
                branch = EMPLOYEE_BRANCHES.get(str(row.get("Location", "")).strip().casefold())
                if not branch:
                    raise ValueError("A valid employee Location is required: Kilvelur or Thirukkuvalai.")
                row["Location"] = branch
            worksheet = self._get_worksheet(sheet_name)
            if sheet_name == "attendance":
                # Existing serial values need a one-time column display-format fix.
                # This is a write-only formatting request; it does not read rows.
                self._ensure_attendance_datetime_formats(worksheet)
            if sheet_name == "invoices" and "Oil Amount" in ordered_columns:
                live_headers = self._invoice_headers_for_append(worksheet, ordered_columns)
                # Match by the worksheet's actual header order so a pre-existing
                # Oil Amount column is reused wherever it already lives.
                values = [row.get(header, "") if header in ordered_columns else "" for header in live_headers]
            else:
                values = [row.get(column, "") for column in ordered_columns]
            _record_api_call(
                "WRITE", "append_row", sheet_name, "normal_write", True,
                "Direct append API; invoice schema check reads row 1 only and no invoice records are read or rewritten.",
            )
            worksheet.append_row(
                values,
                # Attendance Date/Time are already server-formatted strings. RAW
                # keeps DD-MM-YYYY and hh:mm:ss AM/PM literal instead of converting
                # them into serial values whose appearance depends on sheet locale.
                value_input_option=("RAW" if sheet_name == "attendance" else "USER_ENTERED"),
                insert_data_option="INSERT_ROWS",
            )
            return True, f"{sheet_name} row appended."
        except Exception as exc:
            return False, str(exc)

    def append_rows_atomic(self, entries: list[tuple[str, Mapping[str, Any]]]) -> tuple[bool, str]:
        """Append rows across worksheets in one Google Sheets batchUpdate request."""
        try:
            if not entries:
                return False, "No rows supplied for atomic append."
            role = str(st.session_state.get("role", "")) if st is not None else ""
            access = st.session_state.get("_employee_access", {}) if st is not None else {}
            permissions = set(access.get("permissions", []))
            is_admin = role in {"Admin", "Super Admin"} or bool(access.get("is_admin"))
            if _has_live_streamlit_context():
                if not bool(st.session_state.get("logged_in")):
                    raise PermissionError("Atomic management writes require an authenticated session.")
                for sheet_name, row in entries:
                    if sheet_name in {"employee_salary", "salary_history", "salary_policies"} and not (is_admin or "salary_management" in permissions):
                        raise PermissionError("Payroll write denied.")
                    if sheet_name in {"employees", "employee_profiles", "employee_roles", "employee_permissions", "employee_access_logs"} and not is_admin:
                        raise PermissionError("Employee management atomic writes are Admin-only.")
            requests = []
            for sheet_name, row in entries:
                if sheet_name == "attendance":
                    raise PermissionError("Attendance cannot use atomic batch append; use the validated single-row attendance submission flow.")
                self._ensure_write_sheet(sheet_name, APPEND_SHEETS, "ATOMIC APPEND")
                columns = list(self.schemas.get(sheet_name, []))
                if not columns:
                    raise PermissionError(f"Missing schema for {sheet_name}.")
                worksheet = self._get_worksheet(sheet_name)
                cells = []
                for column in columns:
                    value = row.get(column, "")
                    if isinstance(value, bool):
                        entered = {"boolValue": value}
                    elif isinstance(value, (int, float)) and not isinstance(value, bool):
                        entered = {"numberValue": float(value)}
                    else:
                        entered = {"stringValue": str(value if value is not None else "")}
                    cells.append({"userEnteredValue": entered})
                requests.append({"appendCells": {"sheetId": int(worksheet.id), "rows": [{"values": cells}], "fields": "userEnteredValue"}})
            spreadsheet = self._get_spreadsheet()
            _record_api_call("WRITE", "spreadsheet.batch_update", ",".join(x[0] for x in entries), "atomic_management_write", True, f"Atomically append {len(entries)} row(s) across worksheets.")
            spreadsheet.batch_update({"requests": requests})
            return True, "Rows appended atomically."
        except Exception as exc:
            return False, str(exc)

    def update_range(self, sheet_name: str, range_name: str, values: list[list[Any]]) -> tuple[bool, str]:
        try:
            role = str(st.session_state.get("role", "")) if st is not None else ""
            access = st.session_state.get("_employee_access", {}) if st is not None else {}
            permissions = set(access.get("permissions", []))
            is_admin = role in {"Admin", "Super Admin"} or bool(access.get("is_admin"))
            if _has_live_streamlit_context():
                if not bool(st.session_state.get("logged_in")):
                    raise PermissionError("Employee account updates require an authenticated session.")
                if sheet_name in {"employees", "branch_settings"} and not is_admin:
                    raise PermissionError("Employee and branch settings updates are Admin-only.")
                if sheet_name == "delete_requests" and not is_admin:
                    raise PermissionError("Delete request approval is restricted to Admin.")
            self._ensure_write_sheet(sheet_name, RANGE_UPDATE_SHEETS, "RANGE UPDATE")
            normalized_range = str(range_name).upper()
            if sheet_name == "employees":
                allowed_ranges = (r"B\d+:E\d+", r"C\d+:E\d+", r"F\d+:F\d+")
            elif sheet_name == "branch_settings":
                allowed_ranges = (r"B\d+:D\d+",)
            else:
                allowed_ranges = (r"H\d+:I\d+",)
            if not any(re.fullmatch(pattern, normalized_range) for pattern in allowed_ranges):
                raise PermissionError("Only approved employee, branch-settings, and delete-request row ranges may be updated.")
            start_cell, end_cell = str(range_name).upper().split(":")
            start_row = int(re.search(r"\d+", start_cell).group())
            end_row = int(re.search(r"\d+", end_cell).group())
            if start_row != end_row or start_row < 2:
                raise PermissionError("Range updates must target one data row (row 2 or later).")
            if sheet_name == "employees":
                expected_width = 4 if start_cell.startswith("B") else (3 if start_cell.startswith("C") else 1)
            elif sheet_name == "branch_settings":
                expected_width = 3
            else:
                expected_width = 2
            if not values or any(len(row) != expected_width for row in values) or len(values) != 1:
                raise ValueError(f"This update range requires exactly one row with {expected_width} values.")
            if sheet_name == "employees" and start_cell.startswith("F"):
                canonical_branch = EMPLOYEE_BRANCHES.get(str(values[0][0] or "").strip().casefold())
                if not canonical_branch:
                    raise ValueError("Employee Location must be exactly Kilvelur or Thirukkuvalai.")
                values = [[canonical_branch]]
            worksheet = self._get_worksheet(sheet_name)
            _record_api_call(
                "WRITE", "worksheet.update", sheet_name, "normal_write", True,
                f"Update the explicitly supplied range {range_name}; no read.",
            )
            worksheet.update(range_name, values, value_input_option="USER_ENTERED")
            return True, f"{sheet_name} {range_name} updated."
        except Exception as exc:
            return False, str(exc)

    def update_branch_settings_rows(self, updates: list[tuple[int, list[Any]]]) -> tuple[bool, str]:
        """Batch-update only the GPS value cells for existing branch rows (Admin only)."""
        try:
            role = str(st.session_state.get("role", "")) if st is not None else ""
            if _has_live_streamlit_context():
                if not bool(st.session_state.get("logged_in")) or role not in {"Admin", "Super Admin"}:
                    raise PermissionError("Only an authenticated Admin can update branch GPS settings.")
            self._ensure_write_sheet("branch_settings", RANGE_UPDATE_SHEETS, "BATCH RANGE UPDATE")
            if not updates:
                raise ValueError("No branch GPS settings were supplied.")
            ranges = []
            seen_rows = set()
            for row_number, values in updates:
                row_number = int(row_number)
                if row_number < 2 or row_number in seen_rows:
                    raise ValueError("Branch settings rows must be unique worksheet rows starting at row 2.")
                seen_rows.add(row_number)
                if len(values) != 3:
                    raise ValueError("Each branch settings row must contain Latitude, Longitude and Allowed Radius.")
                try:
                    lat, lon, radius = map(float, values)
                except (TypeError, ValueError):
                    raise ValueError("Branch GPS values must all be numeric.") from None
                if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 1 <= radius <= 100000):
                    raise ValueError("Invalid branch GPS values: latitude/longitude range or radius is invalid.")
                ranges.append({"range": f"B{row_number}:D{row_number}", "values": [[lat, lon, radius]]})
            worksheet = self._get_worksheet("branch_settings")
            batch_update = getattr(worksheet, "batch_update", None)
            if not callable(batch_update):
                raise RuntimeError("This Google Sheets client does not support branch settings batch updates.")
            _record_api_call("WRITE", "worksheet.batch_update", "branch_settings", "branch_config_update", True,
                             f"Update {len(ranges)} existing branch GPS row(s) in one request; branch labels and other rows are untouched.")
            batch_update(ranges, value_input_option="USER_ENTERED")
            return True, "Branch GPS settings updated in one Google Sheets batch write."
        except Exception as exc:
            return False, str(exc)

    def ensure_employee_location_column(self) -> tuple[bool, str]:
        """Add exactly one Location header at F1 only when the current A:E schema matches."""
        try:
            role = str(st.session_state.get("role", "")) if st is not None else ""
            if _has_live_streamlit_context():
                if not bool(st.session_state.get("logged_in")) or role not in {"Admin", "Super Admin"}:
                    raise PermissionError("Only an authenticated Admin can add the employee Location column.")
            if "employees" not in self.schemas or "Location" not in self.schemas["employees"]:
                raise RuntimeError("The approved employees schema does not include Location.")
            worksheet = self._get_worksheet("employees")
            _record_api_call("READ", "worksheet.row_values", "employees", "employee_schema_check", True,
                             "Read only the employee header row before adding Location.")
            headers = [str(x or "").strip() for x in worksheet.row_values(1)]
            while headers and not headers[-1]:
                headers.pop()
            if headers == EMPLOYEE_BASE_HEADERS + ["Location"]:
                return True, "Employee Location column is already configured at F1."
            if headers != EMPLOYEE_BASE_HEADERS:
                return False, (
                    "Employee header check stopped safely. Expected the existing five columns "
                    "User ID, Password, Employee Name, Role, Status, with no extra columns; "
                    "no employee data was changed."
                )
            current_column_count = int(getattr(worksheet, "col_count", 6) or 6)
            if current_column_count < 6:
                worksheet.add_cols(6 - current_column_count)
            col_values_method = getattr(worksheet, "col_values", None)
            if not callable(col_values_method):
                return False, "Cannot verify whether column F contains existing values. No cells were changed."
            _record_api_call("READ", "worksheet.col_values", "employees", "employee_schema_check", True,
                             "Check only column F so existing unlabelled values are never repurposed as Location.")
            column_f_values = col_values_method(6) or []
            if any(str(value or "").strip() for value in column_f_values[1:]):
                return False, "Column F already contains data without a Location header. No cells were changed; Admin must inspect the existing employee worksheet first."
            _record_api_call("WRITE", "worksheet.update_cell", "employees", "employee_schema_extension", True,
                             "Add the single Location header in the next unused F1 cell; employee rows are untouched.")
            worksheet.update_cell(1, 6, "Location")
            return True, "Added exactly one Location column at F1. Existing employee rows were not modified."
        except Exception as exc:
            return False, str(exc)

    def ensure_branch_settings_sheet(self, kilvelur_config: Mapping[str, Any]) -> tuple[bool, str]:
        """Create one dedicated branch_settings tab on explicit Admin action; never rewrite existing rows."""
        try:
            role = str(st.session_state.get("role", "")) if st is not None else ""
            if _has_live_streamlit_context():
                if not bool(st.session_state.get("logged_in")) or role not in {"Admin", "Super Admin"}:
                    raise PermissionError("Only an authenticated Admin can initialize branch GPS settings.")
            if "branch_settings" not in self.schemas:
                raise RuntimeError("branch_settings is not registered in the approved sheet schema.")
            spreadsheet = self._get_spreadsheet()
            created = False
            try:
                worksheet = self._get_worksheet("branch_settings")
            except Exception as lookup_exc:
                # Create only when Google Sheets explicitly reports that this tab is absent.
                if lookup_exc.__class__.__name__ != "WorksheetNotFound" and "worksheet not found" not in str(lookup_exc).lower():
                    raise
                _record_api_call("META_WRITE", "spreadsheet.add_worksheet", "branch_settings", "branch_config_init", True,
                                 "Create the one required branch GPS configuration worksheet after Admin action.")
                worksheet = spreadsheet.add_worksheet(title="branch_settings", rows=10, cols=4)
                self._worksheets["branch_settings"] = worksheet
                _record_api_call("WRITE", "worksheet.update", "branch_settings", "branch_config_init", True,
                                 "Write branch settings headers and two initial branch rows; no business data is changed.")
                worksheet.update("A1:D3", [
                    BRANCH_SETTINGS_HEADERS,
                    ["Kilvelur", kilvelur_config.get("latitude"), kilvelur_config.get("longitude"), kilvelur_config.get("allowed_radius")],
                    ["Thirukkuvalai", "", "", ""],
                ], value_input_option="USER_ENTERED")
                created = True
            if not created:
                _record_api_call("READ", "worksheet.row_values", "branch_settings", "branch_config_init", True,
                                 "Validate existing branch settings header before any append.")
                headers = [str(x or "").strip() for x in worksheet.row_values(1)]
                if headers != BRANCH_SETTINGS_HEADERS:
                    return False, "Existing branch_settings header does not match Branch, Latitude, Longitude, Allowed Radius. No rows were modified."
                _record_api_call("READ", "worksheet.get", "branch_settings", "branch_config_init", True,
                                 "Read current branch names to avoid duplicate initialization rows.")
                rows = worksheet.get("A2:D") or []
                existing = set()
                for row in rows:
                    if row and str(row[0] if row else "").strip():
                        existing.add(str(row[0]).strip().casefold())
                defaults = [
                    ["Kilvelur", kilvelur_config.get("latitude"), kilvelur_config.get("longitude"), kilvelur_config.get("allowed_radius")],
                    ["Thirukkuvalai", "", "", ""],
                ]
                for item in defaults:
                    if item[0].casefold() not in existing:
                        _record_api_call("WRITE", "worksheet.append_row", "branch_settings", "branch_config_init", True,
                                         f"Append missing {item[0]} settings row without changing existing rows.")
                        worksheet.append_row(item, value_input_option="USER_ENTERED", insert_data_option="INSERT_ROWS")
            return True, "Branch GPS settings are initialized. Kilvelur retains its existing code coordinates; Thirukkuvalai is blank until Admin configures it."
        except Exception as exc:
            return False, str(exc)

    def approve_delete_request(self, invoice_row: int, request_row: int, action_date: str) -> tuple[bool, str]:
        """Atomically delete one invoice row and mark its request Approved."""
        if int(invoice_row) < 2 or int(request_row) < 2:
            return False, "Invoice and request row numbers must be 2 or greater."
        if "invoices" not in self.schemas or "delete_requests" not in self.schemas:
            return False, "Required worksheets are not configured."
        try:
            spreadsheet = self._get_spreadsheet()
            invoice_ws = self._get_worksheet("invoices")
            request_ws = self._get_worksheet("delete_requests")
            requests = [
                {
                    "deleteDimension": {
                        "range": {
                            "sheetId": int(invoice_ws.id),
                            "dimension": "ROWS",
                            "startIndex": int(invoice_row) - 1,
                            "endIndex": int(invoice_row),
                        }
                    }
                },
                {
                    "updateCells": {
                        "range": {
                            "sheetId": int(request_ws.id),
                            "startRowIndex": int(request_row) - 1,
                            "endRowIndex": int(request_row),
                            "startColumnIndex": 7,
                            "endColumnIndex": 9,
                        },
                        "rows": [{
                            "values": [
                                {"userEnteredValue": {"stringValue": "Approved"}},
                                {"userEnteredValue": {"stringValue": str(action_date)}},
                            ]
                        }],
                        "fields": "userEnteredValue",
                    }
                },
            ]
            _record_api_call(
                "WRITE", "spreadsheet.batch_update", "invoices+delete_requests", "normal_write", True,
                f"Atomically delete invoice row {int(invoice_row)} and approve request row {int(request_row)}.",
            )
            spreadsheet.batch_update({"requests": requests})
            return True, "Invoice deleted and request approved atomically."
        except Exception as exc:
            return False, str(exc)

    def delete_row(self, sheet_name: str, row_number: int) -> tuple[bool, str]:
        try:
            self._ensure_write_sheet(sheet_name, ROW_DELETE_SHEETS, "ROW DELETE")
        except PermissionError as exc:
            return False, str(exc)
        if int(row_number) < 2:
            return False, "Row number must be 2 or greater; row 1 is the header."
        try:
            worksheet = self._get_worksheet(sheet_name)
            _record_api_call(
                "WRITE", "worksheet.delete_rows", sheet_name, "normal_write", True,
                f"Delete explicitly supplied row {row_number}; no read.",
            )
            worksheet.delete_rows(int(row_number))
            return True, f"{sheet_name} row {row_number} deleted."
        except Exception as exc:
            return False, str(exc)



    def _ensure_rto_grid_columns(self, worksheet: Any, required: int = 13) -> None:
        current = int(getattr(worksheet, "col_count", required) or required)
        if current < required:
            amount = required - current
            _record_api_call(
                "META_WRITE", "worksheet.add_cols", "rto", "rto_schema_migration", True,
                f"Extend only the existing RTO worksheet grid to {required} columns.",
            )
            worksheet.add_cols(amount)

    @staticmethod
    def _entry_month_from_record_date(value: Any) -> str:
        """Return YYYY-MM only from a canonical, non-future ISO record date."""
        from datetime import date
        from zoneinfo import ZoneInfo
        raw = str(value or "").strip()
        try:
            parsed = date.fromisoformat(raw)
        except (TypeError, ValueError):
            return ""
        if parsed.isoformat() != raw or parsed > datetime.now(ZoneInfo("Asia/Kolkata")).date():
            return ""
        return parsed.strftime("%Y-%m")

    def _migrate_old_monthly_serial_column(
        self, worksheet: Any, *, existing_values: list[list[Any]] | None = None
    ) -> list[str]:
        """Convert the previous K=Monthly Serial No column into K=RTO Entry Month.

        The previous released implementation calculated its monthly serial from
        RTO Record Date (column J). That makes J a documented source for the old
        monthly grouping. We retain only that YYYY-MM grouping; old serials are
        deliberately discarded because serials are no longer stored.
        """
        if existing_values is None:
            _record_api_call("READ", "worksheet.get", "rto", "rto_month_schema_migration", True,
                             "One-time migration reads only J:K to derive legacy month grouping from the old serial scheme.")
            existing_values = worksheet.get("J:K") or []
            # J:K includes a header row; preserve its physical data order.
        migrated_months: list[str] = []
        for raw in existing_values[1:]:
            raw = list(raw or [])
            # When a complete A:K snapshot is supplied, J is index 9. For J:K
            # migration reads, J is index 0.
            record_date = raw[9] if len(raw) >= 10 else (raw[0] if raw else "")
            old_entry_month = raw[10] if len(raw) >= 11 else (raw[1] if len(raw) > 1 else "")
            text_month = str(old_entry_month or "").strip()
            if len(text_month) == 7 and text_month[4:5] == "-" and text_month[:4].isdigit() and text_month[5:7].isdigit() and 1 <= int(text_month[5:7]) <= 12:
                migrated_months.append(text_month)
            else:
                migrated_months.append(self._entry_month_from_record_date(record_date))
        if migrated_months:
            last_row = len(migrated_months) + 1
            _record_api_call("WRITE", "worksheet.update", "rto", "rto_month_schema_migration", True,
                             "Replace only K2:K with YYYY-MM derived from the previously documented record-date grouping; leave unknown dates blank.")
            worksheet.update(f"K2:K{last_row}", [[value] for value in migrated_months], value_input_option="RAW")
        _record_api_call("WRITE", "worksheet.update", "rto", "rto_schema_migration", True,
                         "Rename K1 from Monthly Serial No to RTO Entry Month; do not add another column.")
        worksheet.update("K1", [["RTO Entry Month"]], value_input_option="RAW")
        return migrated_months

    @staticmethod
    def _insert_rto_columns(spreadsheet: Any, worksheet: Any, indexes: list[int], reason: str) -> None:
        requests = []
        for index in indexes:
            requests.append({"insertDimension": {
                "range": {"sheetId": int(worksheet.id), "dimension": "COLUMNS",
                          "startIndex": index, "endIndex": index + 1},
                "inheritFromBefore": False,
            }})
        _record_api_call("WRITE", "spreadsheet.batch_update.insertDimension", "rto", "rto_schema_migration", True, reason)
        spreadsheet.batch_update({"requests": requests})

    def _prepare_rto_headers(
        self, worksheet: Any, headers: list[str], spreadsheet: Any,
        *, existing_values: list[list[Any]] | None = None,
    ) -> tuple[bool, str, str]:
        """Migrate the existing RTO tab to the exact 12+1 appended-column layout.

        Existing 12-column records are not rewritten. The older deployed layout
        (where Customer Received sat between Application Status and RC Download)
        is corrected with a column-dimension move, preserving each cell value.
        """
        headers = [str(value or "").strip() for value in headers]
        legacy_layout = "current"

        if headers == LEGACY_RTO_COLUMNS:
            legacy_layout = "legacy8"
            self._insert_rto_columns(
                spreadsheet, worksheet, [5],
                "Insert Registration Number at F while retaining all existing legacy fields.",
            )
            worksheet.update("F1", [["Registration Number"]], value_input_option="RAW")
            headers = RTO_V1_PRE_DATE_COLUMNS[:]

        if headers == RTO_V1_PRE_DATE_COLUMNS:
            if legacy_layout == "current":
                legacy_layout = "legacy9"
            self._ensure_rto_grid_columns(worksheet, 11)
            worksheet.update("J1", [["RTO Record Date"]], value_input_option="RAW")
            headers = RTO_V1_PRE_MONTH_COLUMNS[:]

        if headers == RTO_V1_PRE_MONTH_COLUMNS:
            if legacy_layout == "current":
                legacy_layout = "legacy10"
            self._ensure_rto_grid_columns(worksheet, 12)
            worksheet.update("K1", [["RTO Entry Month"]], value_input_option="RAW")
            headers = RTO_V1_COLUMNS[:]

        if headers == LEGACY_RTO_MONTHLY_SERIAL_COLUMNS:
            legacy_layout = "legacy_monthly_serial"
            self._ensure_rto_grid_columns(worksheet, 12)
            self._migrate_old_monthly_serial_column(worksheet, existing_values=existing_values)
            headers = RTO_V1_COLUMNS[:]

        if headers == RTO_V1_COLUMNS:
            if legacy_layout == "current":
                legacy_layout = "legacy11"
            # Insert only the new Plate Received field inside the original
            # layout. Customer Received is an appended header, not a second
            # column insertion that would shift the original K/L fields.
            self._insert_rto_columns(
                spreadsheet, worksheet, [7],
                "Insert Plate Received after HSRP; preserve Application Status, RC Download, Date and Month columns.",
            )
            self._ensure_rto_grid_columns(worksheet, 13)
            worksheet.update("H1", [["Plate Received"]], value_input_option="RAW")
            worksheet.update("M1", [["Customer Received"]], value_input_option="RAW")
            headers = RTO_COLUMNS[:]
        elif headers == RTO_V2_PRE_DATE_COLUMNS:
            if legacy_layout == "current":
                legacy_layout = "legacy10b"
            self._ensure_rto_grid_columns(worksheet, 12)
            worksheet.update("K1", [["RTO Record Date"]], value_input_option="RAW")
            headers = RTO_V2_PRE_MONTH_COLUMNS[:]

        if headers == RTO_V2_PRE_MONTH_COLUMNS:
            if legacy_layout == "current":
                legacy_layout = "legacy11b"
            self._ensure_rto_grid_columns(worksheet, 12)
            worksheet.update("L1", [["RTO Entry Month"]], value_input_option="RAW")
            headers = RTO_V2_COLUMNS[:]

        if headers == RTO_V2_COLUMNS:
            if legacy_layout == "current":
                legacy_layout = "legacy12"
            self._ensure_rto_grid_columns(worksheet, 13)
            worksheet.update("M1", [["Customer Received"]], value_input_option="RAW")
            headers = RTO_COLUMNS[:]
        elif headers == RTO_INTERLEAVED_CUSTOMER_COLUMNS:
            legacy_layout = "legacy_interleaved_customer"
            self._ensure_rto_grid_columns(worksheet, 13)
            _record_api_call(
                "WRITE", "spreadsheet.batch_update.moveDimension", "rto", "rto_schema_migration", True,
                "Move the existing Customer Received column J to the end (M) without rewriting any customer row values.",
            )
            spreadsheet.batch_update({"requests": [{"moveDimension": {
                "source": {"sheetId": int(worksheet.id), "dimension": "COLUMNS", "startIndex": 9, "endIndex": 10},
                "destinationIndex": 13,
            }}]})
            headers = RTO_COLUMNS[:]
        elif headers == RTO_COLUMNS:
            self._ensure_rto_grid_columns(worksheet, 13)
        elif not headers:
            self._ensure_rto_grid_columns(worksheet, 13)
            worksheet.update("A1:M1", [RTO_COLUMNS], value_input_option="RAW")
            headers = RTO_COLUMNS[:]
            legacy_layout = "empty"

        if headers != RTO_COLUMNS:
            return False, (
                "Existing RTO worksheet header does not match a supported layout. "
                "No customer rows were rewritten. Verify the RTO header row before retrying."
            ), legacy_layout

        # One-time column-H hygiene during schema readiness: remove retired OCR
        # status words and any non-HMAC legacy content. Valid v1 fingerprints
        # are preserved exactly. This is a narrow H-column read/write, not a
        # worksheet rewrite, and prevents non-HMAC values remaining in H.
        _record_api_call("READ", "worksheet.get", "rto", "rto_plate_hmac_hygiene", True,
                         "Read only Plate Received column H to retain valid HMAC fingerprints and clear legacy status text.")
        legacy_plate_values = worksheet.get("H2:H") or []
        clear_legacy_cells = []
        for row_number, raw in enumerate(legacy_plate_values, start=2):
            value = str((raw or [""])[0] if raw is not None else "").strip()
            if value and not is_stored_code_hmac(value):
                clear_legacy_cells.append({"range": f"H{row_number}", "values": [[""]]})
        if clear_legacy_cells:
            _record_api_call("WRITE", "worksheet.batch_update", "rto", "rto_plate_hmac_hygiene", True,
                             f"Clear {len(clear_legacy_cells)} retired non-HMAC values from Plate Received column H; preserve valid HMACs and all other columns.")
            worksheet.batch_update(clear_legacy_cells, value_input_option="RAW")

        self._rto_worksheet_ready = True
        return True, "RTO worksheet is ready with the original 12 columns preserved and Customer Received appended as column M.", legacy_layout

    def _read_rto_snapshot(self) -> pd.DataFrame:
        """Read one A:M snapshot only after header-only schema validation."""
        ready, message = self.ensure_rto_worksheet()
        if not ready:
            raise RuntimeError(message)
        worksheet = self._get_worksheet("rto")
        _record_api_call("READ", "worksheet.get", "rto", "rto", True,
                         "One explicit A:M snapshot read after the RTO header was validated.")
        values = worksheet.get("A:M") or []
        rows: list[dict[str, Any]] = []
        for raw_value in values[1:]:
            raw = list(raw_value or [])
            mapped = raw[:13]
            mapped.extend([""] * (13 - len(mapped)))
            record = {column: (mapped[i] if i < len(mapped) else "") for i, column in enumerate(RTO_COLUMNS)}
            # Legacy OCR status words are not verification codes. Keep them
            # hidden in the app view and allow a fresh secure code registration.
            if not is_stored_code_hmac(record.get("Plate Received")):
                record["Plate Received"] = ""
            record["Customer Received"] = str(record.get("Customer Received") or "").strip()
            rows.append(record)
        frame = pd.DataFrame(rows, columns=RTO_COLUMNS).fillna("")
        frame.index = range(0, len(frame))
        frame.attrs["rto_row_start"] = 2
        frame.attrs["rto_row_number_by_index"] = {index: index + 2 for index in frame.index}
        frame.attrs["rto_schema"] = "12-original-columns-plus-customer-received"
        return frame

    def ensure_rto_worksheet(self) -> tuple[bool, str]:
        """Create or safely migrate the dedicated RTO worksheet to 13 columns."""
        try:
            if _has_live_streamlit_context() and not bool(st.session_state.get("logged_in")):
                raise PermissionError("RTO worksheet setup requires an authenticated employee session.")
            if "rto" not in self.schemas or list(self.schemas["rto"]) != RTO_COLUMNS:
                raise RuntimeError("The approved RTO schema must contain exactly the thirteen specified columns.")
            if self._rto_worksheet_ready:
                return True, "RTO worksheet is ready."
            spreadsheet = self._get_spreadsheet()
            try:
                worksheet = self._get_worksheet("rto")
            except Exception as lookup_exc:
                if lookup_exc.__class__.__name__ != "WorksheetNotFound" and "worksheet not found" not in str(lookup_exc).lower():
                    raise
                _record_api_call("META_WRITE", "spreadsheet.add_worksheet", "rto", "rto_init", True,
                                 "Create the dedicated RTO worksheet with exactly thirteen columns.")
                worksheet = spreadsheet.add_worksheet(title="rto", rows=1000, cols=13)
                self._worksheets["rto"] = worksheet
                self._ensure_rto_grid_columns(worksheet, 13)
                _record_api_call("WRITE", "worksheet.update", "rto", "rto_init", True,
                                 "Write the thirteen approved RTO headers to the new worksheet.")
                worksheet.update("A1:M1", [RTO_COLUMNS], value_input_option="RAW")
                self._rto_worksheet_ready = True
                return True, "RTO worksheet created with exactly thirteen columns."
            _record_api_call("READ", "worksheet.row_values", "rto", "rto_schema_check", True,
                             "Read only the RTO header row to validate/migrate the 13-column schema.")
            headers = worksheet.row_values(1)
            ok, message, _ = self._prepare_rto_headers(worksheet, headers, spreadsheet)
            return ok, message
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _read_rto_ranges(worksheet: Any, ranges: list[str], *, purpose: str) -> list[list[list[Any]]]:
        """Read only the required RTO columns, preferring one Sheets batchGet.

        gspread's ``batch_get`` performs one HTTP read for multiple non-contiguous
        ranges. Older compatible clients fall back to one bounded get per range;
        no caller silently expands these reads to A:M.
        """
        selected = list(dict.fromkeys(str(value).strip() for value in ranges if str(value).strip()))
        if not selected:
            return []
        batch_get = getattr(worksheet, "batch_get", None)
        if callable(batch_get):
            _record_api_call(
                "READ", "worksheet.batch_get", "rto", purpose, True,
                f"Read only RTO ranges {', '.join(selected)} in one batch request.",
            )
            return [values or [] for values in batch_get(selected)]
        outputs: list[list[list[Any]]] = []
        for cell_range in selected:
            _record_api_call(
                "READ", "worksheet.get", "rto", purpose, True,
                f"Compatibility read of only RTO range {cell_range}.",
            )
            outputs.append(worksheet.get(cell_range) or [])
        return outputs

    @staticmethod
    def _rto_sparse_identity_rows(range_values: list[list[list[Any]]]) -> list[list[Any]]:
        """Reconstruct just the legacy helper's required A/D/E/F/L row fields."""
        serial_values = range_values[0] if len(range_values) > 0 else []
        duplicate_values = range_values[1] if len(range_values) > 1 else []
        month_values = range_values[2] if len(range_values) > 2 else []
        row_count = max(len(serial_values), len(duplicate_values), len(month_values), 1)
        sparse_rows: list[list[Any]] = [list(RTO_COLUMNS)]
        for index in range(1, row_count):
            row = [""] * len(RTO_COLUMNS)
            serial_row = serial_values[index] if index < len(serial_values) else []
            duplicate_row = duplicate_values[index] if index < len(duplicate_values) else []
            month_row = month_values[index] if index < len(month_values) else []
            row[0] = serial_row[0] if serial_row else ""
            row[3] = duplicate_row[0] if len(duplicate_row) > 0 else ""
            row[4] = duplicate_row[1] if len(duplicate_row) > 1 else ""
            row[5] = duplicate_row[2] if len(duplicate_row) > 2 else ""
            row[11] = month_row[0] if month_row else ""
            sparse_rows.append(row)
        return sparse_rows

    @staticmethod
    def _numeric_monthly_serial(value: Any) -> int | None:
        text = str(value if value is not None else "").strip()
        # Accept RAW text values with leading zeroes and legacy integral numeric
        # cells such as 1.0; preserve their original stored representation.
        match = re.fullmatch(r"(\d+)(?:\.0+)?", text)
        if not match:
            return None
        try:
            number = int(match.group(1))
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    @classmethod
    def _next_monthly_serial(cls, rows: list[list[Any]], entry_month: str) -> int:
        serials: list[int] = []
        for raw in rows[1:]:
            values = list(raw or [])
            bike_no = str(values[0] if len(values) > 0 else "").strip()
            month = str(values[11] if len(values) > 11 else "").strip()
            if month == entry_month:
                number = cls._numeric_monthly_serial(bike_no)
                if number is not None:
                    serials.append(number)
        return max(serials, default=0) + 1

    @classmethod
    def _month_serial_duplicate_rows(cls, rows: list[list[Any]], entry_month: str, serial: int) -> list[int]:
        matches: list[int] = []
        for offset, raw in enumerate(rows[1:], start=2):
            values = list(raw or [])
            bike_no = cls._numeric_monthly_serial(values[0] if values else "")
            month = str(values[11] if len(values) > 11 else "").strip()
            if month == entry_month and bike_no == serial:
                matches.append(offset)
        return matches

    @classmethod
    def _existing_month_serial_collisions(cls, rows: list[list[Any]], entry_month: str) -> dict[int, list[int]]:
        grouped: dict[int, list[int]] = {}
        for row_number, raw in enumerate(rows[1:], start=2):
            values = list(raw or [])
            month = str(values[11] if len(values) > 11 else "").strip()
            if month != entry_month:
                continue
            serial = cls._numeric_monthly_serial(values[0] if values else "")
            if serial is not None:
                grouped.setdefault(serial, []).append(row_number)
        return {serial: row_numbers for serial, row_numbers in grouped.items() if len(row_numbers) > 1}

    @staticmethod
    def _valid_rto_entry_month(value: Any) -> str:
        raw = str(value or "").strip()
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", raw):
            raise ValueError("RTO Entry Month must use YYYY-MM format, for example 2026-11.")
        return raw

    @staticmethod
    def _append_row_number(response: Any) -> int | None:
        updated_range = ""
        if isinstance(response, Mapping):
            updated_range = str((response.get("updates") or {}).get("updatedRange") or response.get("updatedRange") or "")
        match = re.search(r"![A-Z]+(\d+):[A-Z]+\d+$", updated_range)
        if not match:
            match = re.search(r"(?:^|!)A(\d+):M\d+$", updated_range)
        return int(match.group(1)) if match else None

    def create_rto_record(self, row: Mapping[str, Any]) -> tuple[bool, str]:
        """Append one customer with a month-scoped numeric Bike Sales Number.

        The UI preview is checked against a freshly calculated next serial from
        A:M while holding the process-wide RTO lock. The authoritative serial is
        stored only in the existing Bike Sales Number column.
        """
        appended_row_number: int | None = None
        generated_record_date = ""
        generated_serial = ""
        entry_month = ""
        try:
            if _has_live_streamlit_context() and not bool(st.session_state.get("logged_in")):
                raise PermissionError("RTO writes require an authenticated employee session.")
            base_columns = RTO_PRE_DATE_COLUMNS[:]
            # Plate Received and Customer Received are optional on initial entry;
            # they are created as Pending and later changed only by their gated flows.
            optional_stage_fields = {"Plate Received", "Customer Received"}
            expected_fields = (set(base_columns) - optional_stage_fields) | {"RTO Entry Month"}
            supplied_fields = set(row.keys())
            if not expected_fields.issubset(supplied_fields) or supplied_fields - (set(base_columns) | {"RTO Entry Month", "RTO Record Date", "Customer Received"}):
                raise ValueError("RTO record must include customer details, existing status fields and selected RTO Entry Month. Bike Sales Number is generated automatically.")
            entry_month = self._valid_rto_entry_month(row.get("RTO Entry Month"))
            requested_serial_raw = str(row.get("Bike Sales Number", "") or "").strip()
            requested_serial = self._numeric_monthly_serial(requested_serial_raw) if requested_serial_raw else None
            if requested_serial_raw and requested_serial is None:
                raise ValueError("Bike Sales Number is an auto-generated monthly serial. Do not enter a customer ID or text value.")
            values = [""] + [str(row.get(column, "") or "").strip() for column in base_columns[1:]]
            # Plate Received is reserved for a secure HMAC, so it starts blank.
            # Customer Received stays blank until a plate-arrival event occurs.
            values[7] = ""
            if isinstance(row, dict):
                row["Plate Received"] = ""
                row["Customer Received"] = ""
            if not values[1] or not values[2]:
                raise ValueError("Customer Name and Phone Number are required for initial entry.")
            from zoneinfo import ZoneInfo
            record_date = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
            generated_record_date = record_date

            with _RTO_WRITE_LOCK:
                ready, message = self.ensure_rto_worksheet()
                if not ready:
                    raise RuntimeError(message)
                worksheet = self._get_worksheet("rto")
                # Monthly serial allocation needs only A + L. Global duplicate
                # protection needs only D:F. Batch them into one API request.
                validation_ranges = self._read_rto_ranges(
                    worksheet, ["A:A", "D:F", "L:L"], purpose="rto_create_validate"
                )
                live_values = self._rto_sparse_identity_rows(validation_ranges)

                # Sequence identity is strictly (RTO Entry Month, numeric Bike Sales Number).
                existing_collisions = self._existing_month_serial_collisions(live_values, entry_month)
                if existing_collisions:
                    details = "; ".join(
                        f"serial {serial} at rows {rows}" for serial, rows in sorted(existing_collisions.items())
                    )
                    return False, f"Existing duplicate monthly Bike Sales Numbers detected in {entry_month}: {details}. Admin resolution is required; no row was created."
                generated_number = self._next_monthly_serial(live_values, entry_month)
                if requested_serial is not None and requested_serial != generated_number:
                    duplicate_rows = self._month_serial_duplicate_rows(live_values, entry_month, requested_serial)
                    if duplicate_rows:
                        return False, (
                            f"Duplicate Bike Sales Number {requested_serial} already exists in {entry_month} "
                            f"at worksheet row(s) {', '.join(map(str, duplicate_rows))}. No row was created."
                        )
                    return False, (
                        f"Monthly serial changed before Save. {entry_month} next available serial is {generated_number}, "
                        f"not {requested_serial}. Refresh the month selection and try again. No row was created."
                    )
                duplicate_rows = self._month_serial_duplicate_rows(live_values, entry_month, generated_number)
                if duplicate_rows:
                    return False, (
                        f"Duplicate monthly serial {generated_number} already exists in {entry_month} "
                        f"at worksheet row(s) {', '.join(map(str, duplicate_rows))}. No row was created."
                    )
                generated_serial = str(generated_number)
                values[0] = generated_serial

                # Other identifiers retain their independent global duplicate checks.
                for field, col_idx in (("Chassis Number", 3), ("VAHAN Application Number", 4), ("Registration Number", 5)):
                    candidate = values[col_idx]
                    if candidate:
                        duplicates = [
                            str(r[0]).strip() for r in live_values[1:]
                            if len(r) > col_idx and str(r[col_idx] or "").strip().casefold() == candidate.casefold()
                        ]
                        if duplicates:
                            return False, f"Duplicate {field} '{candidate}' exists in Bike Sales Number(s): {', '.join(duplicates)}. No row was created."

                final_values = values + [record_date, entry_month, ""]
                _record_api_call(
                    "WRITE", "worksheet.append_row", "rto", "rto_create", True,
                    "Append exactly one A:M row after a fresh month-scoped serial check; serial stored in existing Bike Sales Number column.",
                )
                append_response = worksheet.append_row(
                    final_values, value_input_option="RAW", insert_data_option="INSERT_ROWS", include_values_in_response=True
                )
                row_number = self._append_row_number(append_response)
                if row_number is None:
                    # Match on the composite identity, never Bike Sales Number
                    # alone. Recovery still reads only the two identity columns.
                    recovery_values = self._read_rto_ranges(
                        worksheet, ["A:A", "L:L"], purpose="rto_append_row_recovery"
                    )
                    serial_values = recovery_values[0] if recovery_values else []
                    month_values = recovery_values[1] if len(recovery_values) > 1 else []
                    matches = []
                    for idx in range(1, max(len(serial_values), len(month_values))):
                        serial_row = serial_values[idx] if idx < len(serial_values) else []
                        month_row = month_values[idx] if idx < len(month_values) else []
                        if (str(serial_row[0] if serial_row else "").strip() == generated_serial
                                and str(month_row[0] if month_row else "").strip() == entry_month):
                            matches.append(idx + 1)
                    if len(matches) != 1:
                        raise RuntimeError("Customer row was appended, but the exact month + serial row could not be verified. Do not retry until the RTO sheet is checked.")
                    row_number = matches[0]
                appended_row_number = row_number

            # Return the authoritative values to the caller's mutable dict so the
            # current session snapshot can be updated without another sheet read.
            if isinstance(row, dict):
                row["Bike Sales Number"] = generated_serial
                row["RTO Record Date"] = record_date
                row["_row_number"] = row_number
            month_number = int(entry_month[5:7])
            month_label = f"{calendar.month_name[month_number]} {entry_month[:4]}"
            return True, f"{month_label} – Serial {generated_serial} – Customer Saved Successfully."
        except Exception as exc:
            if appended_row_number is not None:
                return True, (
                    f"Customer serial {generated_serial} was appended under {entry_month} with RTO Record Date {generated_record_date}. "
                    f"Verify worksheet row {appended_row_number}; do not submit again. Technical detail: {type(exc).__name__}: {exc}"
                )
            return False, f"{type(exc).__name__}: {exc}"

    def update_rto_record(
        self, bike_sales_number: str, entry_month: str, expected_row_number: int | None,
        changes: Mapping[str, Any]
    ) -> tuple[bool, str]:
        """Update only the exact (RTO Entry Month, Bike Sales Number, worksheet row)."""
        try:
            if _has_live_streamlit_context() and not bool(st.session_state.get("logged_in")):
                raise PermissionError("RTO updates require an authenticated employee session.")
            record_id = str(bike_sales_number or "").strip()
            month_key = self._valid_rto_entry_month(entry_month)
            if not record_id:
                raise ValueError("Bike Sales Number is required to update an RTO record.")
            allowed_fields = set(RTO_COLUMNS) - {"Bike Sales Number", "RTO Entry Month"}
            if not changes or any(column not in allowed_fields for column in changes):
                raise ValueError("Only existing customer/status fields can be updated; Bike Sales Number and RTO Entry Month are immutable.")
            if "Plate Received" in changes:
                raise PermissionError("Plate Received can only be written by the secure HMAC code-registration workflow.")
            if "Customer Received" in changes:
                raise PermissionError("Customer Received can only be changed by the verified handover or Admin approval workflow.")
            if expected_row_number is None:
                return False, "A selected physical worksheet row is required. Search the customer again; no worksheet-wide lookup is performed during an update."

            clean_changes: dict[str, str] = {}
            for column, value in changes.items():
                text_value = str(value if value is not None else "").strip()
                if not text_value:
                    continue
                if column in RTO_STATUS_VALUES and text_value not in RTO_STATUS_VALUES[column]:
                    raise ValueError(f"Invalid value for {column}: {text_value}")
                if column == "RTO Record Date":
                    from datetime import date
                    from zoneinfo import ZoneInfo
                    role = str(st.session_state.get("role", "")) if st is not None else ""
                    access = st.session_state.get("_employee_access", {}) if st is not None else {}
                    permissions = set((access or {}).get("permissions", []))
                    if _has_live_streamlit_context() and not (role in {"Admin", "Manager", "Super Admin"} or "rto_record_date_correction" in permissions):
                        raise PermissionError("Only Admin / Manager or RTO date-correction permission can correct the original record date.")
                    try:
                        parsed = date.fromisoformat(text_value)
                    except ValueError as exc:
                        raise ValueError("RTO Record Date must use YYYY-MM-DD format.") from exc
                    if parsed.isoformat() != text_value or parsed > datetime.now(ZoneInfo("Asia/Kolkata")).date():
                        raise ValueError("RTO Record Date must be a valid YYYY-MM-DD date and cannot be in the future.")
                clean_changes[column] = text_value
            if not clean_changes:
                return False, "No nonblank field changes were supplied. Existing values were kept."

            with _RTO_WRITE_LOCK:
                ready, message = self.ensure_rto_worksheet()
                if not ready:
                    raise RuntimeError(message)
                worksheet = self._get_worksheet("rto")
                row_number = int(expected_row_number)
                # Validate the selected A:M row plus month-scoped identity and
                # only the global identifier columns relevant to this edit.
                duplicate_columns = {
                    "Chassis Number": "D", "VAHAN Application Number": "E", "Registration Number": "F",
                }
                changed_unique_fields = [field for field in duplicate_columns if clean_changes.get(field)]
                ranges = [f"A{row_number}:M{row_number}", "A:A", "L:L"]
                ranges.extend(f"{duplicate_columns[field]}:{duplicate_columns[field]}" for field in changed_unique_fields)
                validation_values = self._read_rto_ranges(
                    worksheet, ranges, purpose="rto_update_validate"
                )
                current_row_values = validation_values[0] if validation_values else []
                if not current_row_values:
                    return False, f"RTO customer {month_key} + Bike Sales Number {record_id} was not found. No row was changed."
                current = list(current_row_values[0] or [])
                current.extend([""] * (13 - len(current)))
                requested_numeric_id = self._numeric_monthly_serial(record_id)
                serial_column = validation_values[1] if len(validation_values) > 1 else []
                month_column = validation_values[2] if len(validation_values) > 2 else []
                matching_rows: list[int] = []
                row_count = max(len(serial_column), len(month_column))
                for offset in range(1, row_count):
                    serial_row = serial_column[offset] if offset < len(serial_column) else []
                    month_row = month_column[offset] if offset < len(month_column) else []
                    row_id = str(serial_row[0] if serial_row else "").strip()
                    row_month = str(month_row[0] if month_row else "").strip()
                    row_numeric_id = self._numeric_monthly_serial(row_id)
                    id_matches = row_numeric_id == requested_numeric_id if requested_numeric_id is not None else row_id.casefold() == record_id.casefold()
                    if id_matches and row_month == month_key:
                        matching_rows.append(offset + 1)
                if matching_rows != [row_number]:
                    if not matching_rows:
                        return False, f"RTO customer {month_key} + Bike Sales Number {record_id} was not found. No row was changed."
                    if len(matching_rows) > 1:
                        return False, f"Duplicate {month_key} + Bike Sales Number {record_id} records found at rows {matching_rows}. Admin resolution is required; no update was made."
                    return False, f"Customer row verification failed. Expected row {row_number}, but current matching row is {matching_rows[0]}. Search again; no update was made."
                selected_row_id = str(current[0] or "").strip()
                selected_row_month = str(current[11] or "").strip()
                selected_numeric_id = self._numeric_monthly_serial(selected_row_id)
                selected_id_matches = selected_numeric_id == requested_numeric_id if requested_numeric_id is not None else selected_row_id.casefold() == record_id.casefold()
                if not selected_id_matches or selected_row_month != month_key:
                    return False, "Customer row verification failed. The selected month + Bike Sales Number no longer matches this row. No update was made."

                role = str(st.session_state.get("role", "")) if st is not None else ""
                access = st.session_state.get("_employee_access", {}) if st is not None else {}
                permissions = set((access or {}).get("permissions", []))
                is_admin = role in {"Admin", "Manager", "Super Admin"} or "rto_record_date_correction" in permissions
                if "RTO Record Date" in clean_changes and _has_live_streamlit_context() and not is_admin:
                    raise PermissionError("Only Admin / Manager or RTO date-correction permission can correct the original RTO Record Date.")
                can_correct_registration = role in {"Admin", "Manager", "Super Admin"} or "rto_registration_correction" in permissions
                if "Registration Number" in clean_changes and _has_live_streamlit_context():
                    old_reg = str(current[5] if len(current) > 5 else "").strip()
                    if old_reg and old_reg != clean_changes["Registration Number"] and not can_correct_registration:
                        raise PermissionError("Changing an existing Registration Number is restricted to Admin / Manager or RTO correction permission.")

                # Workflow gates: status cells are never trusted from UI choices alone.
                identity = f"{month_key}|{record_id.casefold()}|{row_number}"
                current_hsrp = str(current[6] if len(current) > 6 else "").strip()
                current_plate = str(current[7] if len(current) > 7 else "Pending").strip() or "Pending"
                current_application = str(current[8] if len(current) > 8 else "").strip()
                current_customer_received = str(current[12] if len(current) > 12 else "").strip()
                current_rc = str(current[9] if len(current) > 9 else "Pending").strip() or "Pending"
                effective_hsrp = clean_changes.get("HSRP Upload", current_hsrp)
                effective_plate = current_plate
                effective_application = clean_changes.get("Application Status", current_application)
                effective_customer_received = current_customer_received
                effective_rc = clean_changes.get("RC Download", current_rc)
                system_changes: dict[str, str] = {}
                if "Registration Number" in clean_changes:
                    old_reg = str(current[5] if len(current) > 5 else "").strip()
                    if old_reg and old_reg != clean_changes["Registration Number"]:
                        # An Admin correction invalidates all downstream verification.
                        system_changes.update({
                            "Plate Received": "", "Application Status": "",
                            "Customer Received": "Pending", "RC Download": "Pending",
                        })
                        effective_plate = ""
                        effective_application = ""
                        effective_customer_received = "Pending"
                        effective_rc = "Pending"

                # Changing HSRP away from OK invalidates all later gates. Do not
                # leave an old OCR/handover success attached to an unready plate.
                if current_hsrp == "OK" and effective_hsrp != "OK":
                    system_changes.update({
                        "Plate Received": "", "Application Status": "",
                        "Customer Received": "Pending", "RC Download": "Pending",
                    })
                    effective_plate = ""
                    effective_application = ""
                    effective_customer_received = "Pending"
                    effective_rc = "Pending"

                if "Application Status" in clean_changes:
                    if effective_hsrp != "OK" or not (is_stored_code_hmac(effective_plate) or effective_customer_received == "Old Received"):
                        raise ValueError("Application Status is locked until HSRP Upload = OK and either a secure code is registered or Admin has approved Old Received.")
                    if effective_application in {"Submitted", "Data Already Submitted"} and not str(clean_changes.get("Registration Number", current[5] if len(current) > 5 else "") or "").strip():
                        raise ValueError("Registration Number is required for Submitted or Data Already Submitted. Use No Vehicle Data only when VAHAN has no vehicle record.")
                    if effective_application == "No Vehicle Data":
                        system_changes.update({"Customer Received": "Pending", "RC Download": "Pending"})
                        effective_customer_received = "Pending"
                        effective_rc = "Pending"
                if effective_rc == "OK":
                    if (effective_hsrp != "OK"
                            or not (is_stored_code_hmac(effective_plate) or effective_customer_received == "Old Received")
                            or effective_application not in {"Submitted", "Data Already Submitted"}
                            or effective_customer_received not in {"Received", "Old Received"}):
                        raise ValueError("RC Download is locked. Complete HSRP, register a secure code, complete Application Status, and confirm customer receipt first.")

                for range_index, field in enumerate(changed_unique_fields, start=3):
                    candidate = clean_changes.get(field, "").casefold()
                    if not candidate:
                        continue
                    duplicates = []
                    column_values = validation_values[range_index] if range_index < len(validation_values) else []
                    for other_row_number, raw in enumerate(column_values[1:], start=2):
                        if other_row_number == row_number:
                            continue
                        values = list(raw or [])
                        other_value = str(values[0] if values else "").strip().casefold()
                        if other_value == candidate:
                            other_serial_row = serial_column[other_row_number - 1] if other_row_number - 1 < len(serial_column) else []
                            other_month_row = month_column[other_row_number - 1] if other_row_number - 1 < len(month_column) else []
                            other_id = str(other_serial_row[0] if other_serial_row else "").strip()
                            other_month = str(other_month_row[0] if other_month_row else "").strip()
                            duplicates.append(f"{other_month or 'Month Unavailable'} / {other_id} (row {other_row_number})")
                    if duplicates:
                        return False, f"Duplicate {field} '{clean_changes[field]}' also belongs to: {', '.join(duplicates)}. No update was made."

                # System invalidations are written only when a prerequisite changes.
                final_changes = dict(clean_changes)
                final_changes.update(system_changes)
                data = []
                for column, value in final_changes.items():
                    col_letter = _column_name(RTO_COLUMNS.index(column) + 1)
                    data.append({"range": f"{col_letter}{row_number}", "values": [[value]]})
                # Optimistic conflict check immediately before write. When a
                # globally-unique identifier is being changed, re-read only the
                # selected row plus the relevant identity/duplicate columns in
                # one batch request and repeat the duplicate check. For ordinary
                # status/metadata edits, a single targeted row read is enough.
                if changed_unique_fields:
                    latest_ranges = self._read_rto_ranges(
                        worksheet, ranges, purpose="rto_update_conflict_check"
                    )
                    latest_row_values = latest_ranges[0] if latest_ranges else []
                    latest = list(latest_row_values[0] or []) if latest_row_values else []
                    latest.extend([""] * (13 - len(latest)))
                    if latest != current:
                        return False, "This RTO customer was changed by another staff member while you were editing. No cells were overwritten. Refresh the customer and retry."

                    latest_serials = latest_ranges[1] if len(latest_ranges) > 1 else []
                    latest_months = latest_ranges[2] if len(latest_ranges) > 2 else []
                    for unique_index, field in enumerate(changed_unique_fields, start=3):
                        candidate = clean_changes.get(field, "").casefold()
                        if not candidate:
                            continue
                        latest_column = latest_ranges[unique_index] if unique_index < len(latest_ranges) else []
                        duplicates = []
                        for other_row_number, raw in enumerate(latest_column[1:], start=2):
                            if other_row_number == row_number:
                                continue
                            other_values = list(raw or [])
                            other_value = str(other_values[0] if other_values else "").strip().casefold()
                            if other_value != candidate:
                                continue
                            serial_row = latest_serials[other_row_number - 1] if other_row_number - 1 < len(latest_serials) else []
                            month_row = latest_months[other_row_number - 1] if other_row_number - 1 < len(latest_months) else []
                            other_id = str(serial_row[0] if serial_row else "").strip()
                            other_month = str(month_row[0] if month_row else "").strip()
                            duplicates.append(f"{other_month or 'Month Unavailable'} / {other_id} (row {other_row_number})")
                        if duplicates:
                            return False, f"Duplicate {field} '{clean_changes[field]}' appeared during the update. Matches: {', '.join(duplicates)}. No update was made. Refresh and retry."
                else:
                    latest = self._rto_selected_row(worksheet, record_id, month_key, row_number)
                    if latest != current:
                        return False, "This RTO customer was changed by another staff member while you were editing. No cells were overwritten. Refresh the customer and retry."
                _record_api_call("WRITE", "worksheet.batch_update", "rto", "rto_partial_update", True,
                                 f"Update only {', '.join(clean_changes.keys())} in verified RTO row {row_number} ({month_key} + {record_id}).")
                worksheet.batch_update(data, value_input_option="RAW")
            return True, f"RTO record '{month_key} + {record_id}' updated in the same verified Google Sheets row {row_number}."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"


    def _rto_actor(self, *, require_admin: bool = False) -> tuple[str, str, str, set[str]]:
        if _has_live_streamlit_context():
            if not bool(st.session_state.get("logged_in")):
                raise PermissionError("RTO action requires an authenticated employee session.")
            role = str(st.session_state.get("role", "")).strip().casefold()
            access = st.session_state.get("_employee_access", {}) or {}
            permissions = set(access.get("permissions", []) or [])
            admin = role in {"admin", "super admin"} or bool(access.get("is_admin"))
            if require_admin and not admin:
                raise PermissionError("Only an authorized Admin can approve old-received requests.")
            return (
                str(st.session_state.get("user_id", "")).strip(),
                str(st.session_state.get("employee_name", "")).strip(),
                role,
                permissions,
            )
        if require_admin:
            # Unit tests may exercise the gateway without a live Streamlit session.
            return "test-admin", "Test Admin", "Admin", set()
        return "test-staff", "Test Staff", "Staff", set()

    def _rto_selected_row(self, worksheet: Any, bike_sales_number: str, entry_month: str,
                         expected_row_number: int) -> list[Any]:
        if int(expected_row_number) < 2:
            raise ValueError("Selected RTO worksheet row must be 2 or greater.")
        _record_api_call("READ", "worksheet.get", "rto", "rto_targeted_row", True,
                         f"Read only selected RTO row {int(expected_row_number)} for month-scoped identity verification.")
        result = worksheet.get(f"A{int(expected_row_number)}:M{int(expected_row_number)}") or []
        if not result:
            raise LookupError("The selected RTO customer row is empty. Search the customer again.")
        values = list(result[0] or [])
        row_id = str(values[0] if len(values) > 0 else "").strip()
        row_month = str(values[11] if len(values) > 11 else "").strip()
        requested = self._numeric_monthly_serial(bike_sales_number)
        actual = self._numeric_monthly_serial(row_id)
        id_matches = actual == requested if requested is not None else row_id.casefold() == str(bike_sales_number).strip().casefold()
        if not id_matches or row_month != entry_month:
            raise LookupError("Selected customer identity no longer matches this worksheet row. Search again; no changes were made.")
        values.extend([""] * (13 - len(values)))
        return values

    def read_rto_record(self, bike_sales_number: str, entry_month: str,
                        expected_row_number: int) -> dict[str, Any]:
        """Refresh one month-scoped customer row after a successful RTO write."""
        self._rto_actor()
        month_key = self._valid_rto_entry_month(entry_month)
        ready, message = self.ensure_rto_worksheet()
        if not ready:
            raise RuntimeError(message)
        worksheet = self._get_worksheet("rto")
        values = self._rto_selected_row(worksheet, bike_sales_number, month_key, int(expected_row_number))
        record: dict[str, Any] = {column: str(values[index] or "") for index, column in enumerate(RTO_COLUMNS)}
        record["_row_number"] = int(expected_row_number)
        return record

    def register_rto_plate_code(self, bike_sales_number: str, entry_month: str,
                                expected_row_number: int, fingerprint: str) -> tuple[bool, str]:
        """Write only the versioned HMAC to H and Pending to M for the selected row."""
        from rto_plate_code import is_stored_code_hmac
        try:
            self._rto_actor()
            month_key = self._valid_rto_entry_month(entry_month)
            if not is_stored_code_hmac(fingerprint):
                raise ValueError("Secure verification fingerprint is invalid; no data was written.")
            with _RTO_WRITE_LOCK:
                ready, message = self.ensure_rto_worksheet()
                if not ready:
                    raise RuntimeError(message)
                worksheet = self._get_worksheet("rto")
                values = self._rto_selected_row(worksheet, bike_sales_number, month_key, int(expected_row_number))
                if str(values[6] if len(values) > 6 else "").strip() != "OK":
                    raise ValueError("HSRP Upload must be OK before registering the number verification code.")
                if is_stored_code_hmac(values[7] if len(values) > 7 else ""):
                    raise ValueError("A verification code is already registered for this customer. Contact Admin if it must be reset.")
                if str(values[12] if len(values) > 12 else "").strip() in {"Received", "Old Received", "Old Received Approval Pending"}:
                    raise ValueError("This customer already has a collection status. A new code cannot be registered.")
                _record_api_call("WRITE", "worksheet.batch_update", "rto", "rto_code_register", True,
                                 f"Write only Plate Received HMAC and Customer Received Pending for {month_key} + {bike_sales_number}, row {expected_row_number}; plaintext code is never sent to Sheets.")
                worksheet.batch_update([
                    {"range": f"H{int(expected_row_number)}", "values": [[fingerprint]]},
                    {"range": f"M{int(expected_row_number)}", "values": [["Pending"]]},
                ], value_input_option="RAW")
            return True, "Number plate received and secure verification code registered successfully."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def verify_rto_collection_code(self, bike_sales_number: str, entry_month: str,
                                   expected_row_number: int, candidate_hmac: str) -> tuple[bool, str]:
        """Verify a supplied candidate against the selected row's stored HMAC."""
        from rto_plate_code import is_stored_code_hmac
        try:
            self._rto_actor()
            month_key = self._valid_rto_entry_month(entry_month)
            if not is_stored_code_hmac(candidate_hmac):
                return False, "Invalid Number Verification Code."
            ready, message = self.ensure_rto_worksheet()
            if not ready:
                raise RuntimeError(message)
            worksheet = self._get_worksheet("rto")
            values = self._rto_selected_row(worksheet, bike_sales_number, month_key, int(expected_row_number))
            stored = str(values[7] if len(values) > 7 else "")
            if not is_stored_code_hmac(stored):
                return False, "Number verification code is not registered for this customer. Use the Admin approval process only for an eligible old-received request."
            if not hmac.compare_digest(stored, candidate_hmac):
                return False, "Invalid Number Verification Code."
            if str(values[12] if len(values) > 12 else "").strip() in {"Received", "Old Received"}:
                return False, "This customer's number plate collection is already recorded."
            return True, "Number Verification Code Verified Successfully."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def complete_rto_handover(self, bike_sales_number: str, entry_month: str,
                              expected_row_number: int, candidate_hmac: str,
                              handover_confirmed: bool) -> tuple[bool, str]:
        """Revalidate the selected row/code, then atomically set only M=Received."""
        from rto_plate_code import is_stored_code_hmac
        try:
            self._rto_actor()
            if not handover_confirmed:
                raise PermissionError("Staff must explicitly confirm the customer's physical handover.")
            if not is_stored_code_hmac(candidate_hmac):
                raise PermissionError("A successful customer code verification is required before handover.")
            month_key = self._valid_rto_entry_month(entry_month)
            with _RTO_WRITE_LOCK:
                ready, message = self.ensure_rto_worksheet()
                if not ready:
                    raise RuntimeError(message)
                worksheet = self._get_worksheet("rto")
                values = self._rto_selected_row(worksheet, bike_sales_number, month_key, int(expected_row_number))
                stored = str(values[7] if len(values) > 7 else "")
                if not is_stored_code_hmac(stored) or not hmac.compare_digest(stored, candidate_hmac):
                    raise PermissionError("Number Verification Code could not be revalidated. Verify the customer's code again.")
                if str(values[6] if len(values) > 6 else "").strip() != "OK":
                    raise ValueError("HSRP Upload is not complete; handover is blocked.")
                application_status = str(values[8] if len(values) > 8 else "").strip()
                registration_number = str(values[5] if len(values) > 5 else "").strip()
                if application_status not in {"Submitted", "Data Already Submitted", "No Vehicle Data"}:
                    raise ValueError("A valid Application Status (Submitted, Data Already Submitted or No Vehicle Data) must be saved before customer handover.")
                if application_status in {"Submitted", "Data Already Submitted"} and not registration_number:
                    raise ValueError("Registration Number is required before customer handover for Submitted or Data Already Submitted.")
                current_status = str(values[12] if len(values) > 12 else "").strip()
                if current_status == "Received":
                    raise ValueError("Customer handover is already recorded. Duplicate submission was blocked.")
                if current_status == "Old Received" or current_status == "Old Received Approval Pending":
                    raise ValueError("An old-received approval request or approved receipt already exists.")
                _record_api_call("WRITE", "worksheet.update", "rto", "rto_handover", True,
                                 f"Update only Customer Received M{expected_row_number}=Received after fresh identity/HMAC validation and staff confirmation.")
                worksheet.update(f"M{int(expected_row_number)}", [["Received"]], value_input_option="RAW")
            return True, "Customer number plate handover completed. Google Sheets update confirmed."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"


    RTO_OLD_RECEIVED_QUEUE = "RTO_Old_Received_Approval_Queue"
    RTO_OLD_RECEIVED_QUEUE_HEADERS = [
        "Request ID", "RTO Entry Month", "Bike Sales Number", "Customer Name",
        "Phone Number", "Registration Number", "Chassis Number", "Request Status",
        "Requested By", "Request Date", "Reviewed By", "Review Date",
    ]

    def ensure_rto_old_received_approval_queue(self):
        """Create/validate the dedicated persistent old-received approval queue."""
        try:
            spreadsheet = self._get_spreadsheet()
            queue_name = self.RTO_OLD_RECEIVED_QUEUE
            try:
                worksheet = self._get_worksheet(queue_name)
            except Exception as lookup_exc:
                if lookup_exc.__class__.__name__ != "WorksheetNotFound" and "worksheet not found" not in str(lookup_exc).lower():
                    raise
                _record_api_call(
                    "META_WRITE", "spreadsheet.add_worksheet", queue_name,
                    "rto_old_received_queue_init", True,
                    "Create the dedicated temporary approval queue; never create another customer RTO worksheet.",
                )
                worksheet = spreadsheet.add_worksheet(title=queue_name, rows=1000, cols=12)
                self._worksheets[queue_name] = worksheet
                _record_api_call(
                    "WRITE", "worksheet.update", queue_name,
                    "rto_old_received_queue_init", True,
                    "Write only the twelve approved queue headers.",
                )
                worksheet.update("A1:L1", [self.RTO_OLD_RECEIVED_QUEUE_HEADERS], value_input_option="RAW")
                return True, "Old-received approval queue created."
            _record_api_call(
                "READ", "worksheet.row_values", queue_name,
                "rto_old_received_queue_schema", True,
                "Read only the approval queue header row.",
            )
            headers = [str(value or "").strip() for value in worksheet.row_values(1)]
            if not headers:
                worksheet.update("A1:L1", [self.RTO_OLD_RECEIVED_QUEUE_HEADERS], value_input_option="RAW")
            elif headers != self.RTO_OLD_RECEIVED_QUEUE_HEADERS:
                raise RuntimeError(
                    f"{queue_name} headers do not match the approved 12-column queue schema. "
                    "No queue data was changed."
                )
            return True, "Old-received approval queue is ready."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def _resolve_rto_month_serial_row(self, worksheet: Any, bike_sales_number: str,
                                      entry_month: str) -> int:
        """Resolve the current physical RTO row using month + Bike Sales Number only."""
        requested_serial = self._numeric_monthly_serial(bike_sales_number)
        if requested_serial is None:
            raise ValueError("Bike Sales Number is invalid.")
        _record_api_call(
            "READ", "worksheet.batch_get", "rto", "rto_month_serial_resolve", True,
            "Read only identity columns A and L to resolve the current row; no global fallback.",
        )
        if hasattr(worksheet, "batch_get"):
            identity_columns = worksheet.batch_get(["A:A", "L:L"])
            bike_values = identity_columns[0] or []
            month_values = identity_columns[1] or []
        else:
            bike_values = worksheet.get("A:A") or []
            month_values = worksheet.get("L:L") or []
        matches = []
        max_rows = max(len(bike_values), len(month_values))
        for row_number in range(2, max_rows + 1):
            bike_row = bike_values[row_number - 1] if row_number - 1 < len(bike_values) else []
            month_row = month_values[row_number - 1] if row_number - 1 < len(month_values) else []
            raw_bike = bike_row[0] if bike_row else ""
            raw_month = str(month_row[0] if month_row else "").strip()
            serial = self._numeric_monthly_serial(raw_bike)
            if serial == requested_serial and raw_month == entry_month:
                matches.append(row_number)
        if not matches:
            raise LookupError("No matching RTO customer was found for this month and Bike Sales Number.")
        if len(matches) != 1:
            raise LookupError("Duplicate RTO records exist for this month and Bike Sales Number. Admin correction is required.")
        return matches[0]

    def request_rto_old_received(self, bike_sales_number: str, entry_month: str,
                                 expected_row_number: int) -> tuple[bool, str]:
        """Create a persistent queue request and mark only M=Approval Pending.

        This exception deliberately does not require a verification HMAC or HSRP
        code gate. The existing Plate Received cell is never read for validation
        and is never written.
        """
        try:
            user_id, _employee_name, _role, _permissions = self._rto_actor()
            month_key = self._valid_rto_entry_month(entry_month)
            with _RTO_WRITE_LOCK:
                ready, message = self.ensure_rto_worksheet()
                if not ready:
                    raise RuntimeError(message)
                queue_ready, queue_message = self.ensure_rto_old_received_approval_queue()
                if not queue_ready:
                    raise RuntimeError(queue_message)
                rto_ws = self._get_worksheet("rto")
                queue_ws = self._get_worksheet(self.RTO_OLD_RECEIVED_QUEUE)
                row_number = int(expected_row_number)
                values = self._rto_selected_row(rto_ws, bike_sales_number, month_key, row_number)
                # Validate that the current row is still the selected monthly customer.
                resolved_row = self._resolve_rto_month_serial_row(rto_ws, bike_sales_number, month_key)
                if resolved_row != row_number:
                    raise LookupError("The selected RTO row has changed. Refresh search data and select the customer again.")
                current_status = str(values[12] if len(values) > 12 else "").strip()
                if current_status in {"Received", "Old Received"}:
                    raise ValueError("This customer is already marked as received.")
                if current_status == "Old Received Approval Pending":
                    raise ValueError("An Old Received approval request is already pending for this customer.")
                if current_status not in {"", "Pending"}:
                    raise ValueError("This customer is not in a state that allows an old-received request.")
                queue_values = queue_ws.get("A:L") or []
                for queue_row in queue_values[1:]:
                    padded = list(queue_row or []) + [""] * (12 - len(queue_row or []))
                    same_customer = (
                        str(padded[1] or "").strip() == month_key
                        and self._numeric_monthly_serial(padded[2]) == self._numeric_monthly_serial(bike_sales_number)
                    )
                    if same_customer and str(padded[7] or "").strip() == "Pending":
                        raise ValueError("An Old Received approval request is already pending for this customer.")
                request_id = f"RTO-OLD-{uuid.uuid4().hex[:16].upper()}"
                timestamp = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d-%m-%Y %I:%M:%S %p")
                queue_row = [
                    request_id, month_key, str(bike_sales_number).strip(),
                    str(values[1] or "").strip(), str(values[2] or "").strip(),
                    str(values[5] or "").strip(), str(values[3] or "").strip(),
                    "Pending", user_id, timestamp, "", "",
                ]
                append_request = {
                    "appendCells": {
                        "sheetId": int(queue_ws.id),
                        "rows": [{"values": [{"userEnteredValue": {"stringValue": str(value)}} for value in queue_row]}],
                        "fields": "userEnteredValue",
                    }
                }
                update_customer_status = {
                    "updateCells": {
                        "range": {
                            "sheetId": int(rto_ws.id), "startRowIndex": row_number - 1,
                            "endRowIndex": row_number, "startColumnIndex": 12, "endColumnIndex": 13,
                        },
                        "rows": [{"values": [{"userEnteredValue": {"stringValue": "Old Received Approval Pending"}}]}],
                        "fields": "userEnteredValue",
                    }
                }
                _record_api_call(
                    "WRITE", "spreadsheet.batch_update",
                    f"rto+{self.RTO_OLD_RECEIVED_QUEUE}", "rto_old_received_request", True,
                    f"Atomically append the old-received queue entry and update only Customer Received M{row_number}; Plate Received HMAC is untouched.",
                )
                self._get_spreadsheet().batch_update({"requests": [append_request, update_customer_status]})
            return True, "Old Received Approval Request Submitted Successfully."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def _migrate_legacy_old_received_requests(self, queue_ws: Any) -> None:
        """Move still-pending requests from the former delete_requests encoding.

        This is an explicit Admin-load compatibility step. It preserves requester
        and request-date information where available and never changes RTO HMACs.
        """
        if "delete_requests" not in self.schemas:
            return
        try:
            legacy_ws = self._get_worksheet("delete_requests")
        except Exception as exc:
            if exc.__class__.__name__ == "WorksheetNotFound" or "worksheet not found" in str(exc).lower():
                return
            raise
        expected_headers = list(self.schemas.get("delete_requests", []))
        if not expected_headers:
            return
        _record_api_call(
            "READ", "worksheet.get", "delete_requests", "rto_old_received_legacy_migration", True,
            "Explicit Admin queue load checks only the previous approval sheet for pending RTO exception rows.",
        )
        legacy_rows = legacy_ws.get("A:I") or []
        if not legacy_rows:
            return
        if [str(value or "").strip() for value in legacy_rows[0]] != expected_headers:
            raise RuntimeError("The previous Admin approval worksheet headers are invalid; legacy requests were not migrated.")
        current_queue = queue_ws.get("A:L") or []
        existing_identities = {
            (
                str(row[1] if len(row) > 1 else "").strip(),
                self._numeric_monthly_serial(row[2] if len(row) > 2 else ""),
            )
            for row in current_queue[1:]
        }
        append_rows = []
        rto_ws = self._get_worksheet("rto")
        for raw in legacy_rows[1:]:
            values = list(raw or []) + [""] * (9 - len(raw or []))
            reason = str(values[6] or "")
            if str(values[7] or "").strip() != "Pending" or not reason.startswith("RTO_OLD_RECEIVED|"):
                continue
            parts = reason.split("|")
            if len(parts) != 4:
                continue
            month_key = self._valid_rto_entry_month(parts[1])
            bike_number = str(parts[2]).strip()
            identity = (month_key, self._numeric_monthly_serial(bike_number))
            if identity in existing_identities:
                continue
            resolved_row = self._resolve_rto_month_serial_row(rto_ws, bike_number, month_key)
            customer = self._rto_selected_row(rto_ws, bike_number, month_key, resolved_row)
            if str(customer[12] or "").strip() != "Old Received Approval Pending":
                continue
            append_rows.append([
                str(values[0] or f"RTO-OLD-MIGRATED-{uuid.uuid4().hex[:12].upper()}"),
                month_key, bike_number, str(customer[1] or ""), str(customer[2] or ""),
                str(customer[5] or ""), str(customer[3] or ""), "Pending",
                str(values[5] or values[4] or "Legacy Requester"),
                f"{str(values[1] or '').strip()} {str(values[2] or '').strip()}".strip(),
                "", "",
            ])
            existing_identities.add(identity)
        if append_rows:
            request = {
                "appendCells": {
                    "sheetId": int(queue_ws.id),
                    "rows": [
                        {"values": [{"userEnteredValue": {"stringValue": str(value)}} for value in row]}
                        for row in append_rows
                    ],
                    "fields": "userEnteredValue",
                }
            }
            _record_api_call(
                "WRITE", "spreadsheet.batch_update", self.RTO_OLD_RECEIVED_QUEUE,
                "rto_old_received_legacy_migration", True,
                f"Migrate {len(append_rows)} outstanding legacy RTO approval request(s) to the dedicated queue.",
            )
            self._get_spreadsheet().batch_update({"requests": [request]})

    def list_rto_old_received_approvals(self) -> tuple[list[dict[str, Any]], str]:
        """Explicit Admin read of all persisted Pending rows in the dedicated queue."""
        try:
            self._rto_actor(require_admin=True)
            ready, message = self.ensure_rto_old_received_approval_queue()
            if not ready:
                raise RuntimeError(message)
            queue_ws = self._get_worksheet(self.RTO_OLD_RECEIVED_QUEUE)
            self._migrate_legacy_old_received_requests(queue_ws)
            _record_api_call(
                "READ", "worksheet.get", self.RTO_OLD_RECEIVED_QUEUE,
                "rto_admin_approvals", True,
                "Explicit Admin action reads the dedicated A:L old-received approval queue.",
            )
            rows = queue_ws.get("A:L") or []
            headers = [str(value or "").strip() for value in (rows[0] if rows else [])]
            if headers != self.RTO_OLD_RECEIVED_QUEUE_HEADERS:
                raise RuntimeError("Old-received approval queue headers are invalid.")
            pending: list[dict[str, Any]] = []
            for row_number, raw in enumerate(rows[1:], start=2):
                values = list(raw or []) + [""] * (12 - len(raw or []))
                if str(values[7] or "").strip() != "Pending":
                    continue
                month_key = str(values[1] or "").strip()
                bike_number = str(values[2] or "").strip()
                try:
                    self._valid_rto_entry_month(month_key)
                    self._numeric_monthly_serial(bike_number)
                except Exception:
                    continue
                pending.append({
                    "request_row_number": row_number,
                    "request_id": str(values[0] or ""),
                    "entry_month": month_key,
                    "bike_sales_number": bike_number,
                    "customer_name": str(values[3] or ""),
                    "phone_number": str(values[4] or ""),
                    "registration_number": str(values[5] or ""),
                    "chassis_number": str(values[6] or ""),
                    "request_status": str(values[7] or ""),
                    "requester_user_id": str(values[8] or ""),
                    "requester_name": str(values[8] or ""),
                    "date": str(values[9] or ""),
                })
            return pending, ""
        except Exception as exc:
            return [], f"{type(exc).__name__}: {exc}"

    def decide_rto_old_received_approval(self, request_id: str, *, approve: bool) -> tuple[bool, str]:
        """Admin-only decision keyed by unique Request ID, then live month-scoped RTO identity."""
        try:
            admin_id, _admin_name, _role, permissions = self._rto_actor(require_admin=True)
            selected_request_id = str(request_id or "").strip()
            if not selected_request_id:
                raise ValueError("Approval Request ID is missing.")
            with _RTO_WRITE_LOCK:
                queue_ready, queue_message = self.ensure_rto_old_received_approval_queue()
                if not queue_ready:
                    raise RuntimeError(queue_message)
                queue_ws = self._get_worksheet(self.RTO_OLD_RECEIVED_QUEUE)
                rto_ws = self._get_worksheet("rto")
                _record_api_call(
                    "READ", "worksheet.get", self.RTO_OLD_RECEIVED_QUEUE,
                    "rto_admin_approval_request_id", True,
                    "Read the persistent queue and resolve the selected unique Request ID; do not trust a displayed queue row number.",
                )
                queue_rows = queue_ws.get("A:L") or []
                matches = [
                    (row_number, list(raw or []) + [""] * (12 - len(raw or [])))
                    for row_number, raw in enumerate(queue_rows[1:], start=2)
                    if str((raw or [""])[0] or "").strip() == selected_request_id
                ]
                if not matches:
                    raise LookupError("Selected Old Received approval request was not found.")
                if len(matches) != 1:
                    raise LookupError("Duplicate approval Request IDs were found. Admin correction is required.")
                queue_row_number, request_values = matches[0]
                request_id = str(request_values[0] or "").strip()
                if str(request_values[7] or "").strip() != "Pending":
                    raise ValueError("This Old Received request is no longer pending.")
                requester_id = str(request_values[8] or "").strip()
                if requester_id and requester_id.casefold() == str(admin_id).casefold() and "rto_old_received_self_approve" not in permissions:
                    raise PermissionError("An Admin cannot approve their own old-received request without the explicit self-approval permission.")
                month_key = self._valid_rto_entry_month(str(request_values[1] or ""))
                bike_sales_number = str(request_values[2] or "").strip()
                resolved_row = self._resolve_rto_month_serial_row(rto_ws, bike_sales_number, month_key)
                values = self._rto_selected_row(rto_ws, bike_sales_number, month_key, resolved_row)
                if str(values[12] or "").strip() != "Old Received Approval Pending":
                    raise ValueError("The selected RTO customer is no longer awaiting Old Received approval.")
                # This exception is explicitly for historical physical collection:
                # no HMAC and no HSRP revalidation are required. Column H is untouched.
                new_status = "Old Received" if approve else "Pending"
                action = "Approved" if approve else "Rejected"
                timestamp = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d-%m-%Y %I:%M:%S %p")
                requests = [
                    {"updateCells": {
                        "range": {"sheetId": int(rto_ws.id), "startRowIndex": resolved_row - 1,
                                  "endRowIndex": resolved_row, "startColumnIndex": 12, "endColumnIndex": 13},
                        "rows": [{"values": [{"userEnteredValue": {"stringValue": new_status}}]}],
                        "fields": "userEnteredValue",
                    }},
                    {"updateCells": {
                        "range": {"sheetId": int(queue_ws.id), "startRowIndex": queue_row_number - 1,
                                  "endRowIndex": queue_row_number, "startColumnIndex": 7, "endColumnIndex": 8},
                        "rows": [{"values": [{"userEnteredValue": {"stringValue": action}}]}],
                        "fields": "userEnteredValue",
                    }},
                    {"updateCells": {
                        "range": {"sheetId": int(queue_ws.id), "startRowIndex": queue_row_number - 1,
                                  "endRowIndex": queue_row_number, "startColumnIndex": 10, "endColumnIndex": 12},
                        "rows": [{"values": [
                            {"userEnteredValue": {"stringValue": admin_id}},
                            {"userEnteredValue": {"stringValue": timestamp}},
                        ]}],
                        "fields": "userEnteredValue",
                    }},
                ]
                _record_api_call(
                    "WRITE", "spreadsheet.batch_update",
                    f"rto+{self.RTO_OLD_RECEIVED_QUEUE}", "rto_admin_approval_decision", True,
                    f"Atomically update Customer Received M{resolved_row} and queue status for {request_id}; Plate Received HMAC is untouched.",
                )
                self._get_spreadsheet().batch_update({"requests": requests})
                if _has_live_streamlit_context():
                    # Keep the post-write refresh scoped to this exact customer;
                    # never invalidate and reload the full RTO worksheet.
                    st.session_state["_rto_last_admin_approval_identity"] = {
                        "bike_sales_number": bike_sales_number,
                        "entry_month": month_key,
                        "row_number": resolved_row,
                    }
            return True, "Old Number Plate Receipt Approved Successfully." if approve else "Old Number Plate Receipt Request Rejected."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"



def _authorize_client():
    global _CACHED_CLIENT
    if _CACHED_CLIENT is not None:
        return _CACHED_CLIENT
    if st is None:
        raise RuntimeError("Streamlit is required for Google Sheets secrets.")
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        secrets = st.secrets
        account = secrets.get("gcp_service_account")
        if not account:
            raise RuntimeError("gcp_service_account is missing in Streamlit secrets.")
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        credentials = Credentials.from_service_account_info(account, scopes=scopes)
        _CACHED_CLIENT = gspread.authorize(credentials)
        return _CACHED_CLIENT
    except Exception as exc:
        raise RuntimeError(f"Unable to initialize Google Sheets client: {exc}") from exc


def _get_default_gateway() -> GoogleSheetsAccess:
    global _DEFAULT_GATEWAY
    if _DEFAULT_GATEWAY is None:
        if st is None:
            raise RuntimeError("Streamlit secrets are unavailable.")
        spreadsheet_id = str(st.secrets.get("SHEET_ID", "")).strip()
        # The application supplies schemas with configure_default_gateway().
        _DEFAULT_GATEWAY = GoogleSheetsAccess(spreadsheet_id, {})
    return _DEFAULT_GATEWAY


def configure_default_gateway(spreadsheet_id: str, schemas: Mapping[str, list[str]]) -> None:
    global _DEFAULT_GATEWAY
    normalized_id = str(spreadsheet_id or "").strip()
    if _DEFAULT_GATEWAY is not None and _DEFAULT_GATEWAY.spreadsheet_id == normalized_id and dict(_DEFAULT_GATEWAY.schemas) == dict(schemas):
        return
    _DEFAULT_GATEWAY = GoogleSheetsAccess(normalized_id, schemas)


def configure_gateway_for_testing(gateway: Optional[GoogleSheetsAccess]) -> None:
    global _DEFAULT_GATEWAY
    _DEFAULT_GATEWAY = gateway


def read_sheet(sheet_name: str, *, purpose: Optional[str] = None, columns: Optional[list[str]] = None) -> pd.DataFrame:
    return _get_default_gateway().read_sheet(sheet_name, purpose=purpose, columns=columns)


def read_spare_master() -> list[dict[str, Any]]:
    return _get_default_gateway().read_spare_master()


def read_manual_parts_inventory() -> list[dict[str, Any]]:
    return _get_default_gateway().read_manual_parts_inventory()


def process_manual_parts_inventory_qr(
    part_number: str, qr_price: Any, description: str | None = None
) -> dict[str, Any]:
    return _get_default_gateway().process_manual_parts_inventory_qr(part_number, qr_price, description)


def read_manual_bill_technician_names() -> list[str]:
    return _get_default_gateway().read_manual_bill_technician_names()


def create_manual_bill_with_daily_id(
    date_prefix: str, record_factory: Callable[[str], Mapping[str, Any]]
) -> tuple[str, dict[str, Any]]:
    return _get_default_gateway().create_manual_bill_with_daily_id(date_prefix, record_factory)


def read_employee_record_for_attendance_qr(row_number: int) -> dict[str, Any]:
    return _get_default_gateway().read_employee_record_for_attendance_qr(row_number)


def append_row(
    sheet_name: str, row: Mapping[str, Any], *, columns: Optional[list[str]] = None,
    _attendance_capability: Any = None,
) -> tuple[bool, str]:
    return _get_default_gateway().append_row(
        sheet_name, row, columns=columns, _attendance_capability=_attendance_capability
    )


def append_rows_atomic(entries: list[tuple[str, Mapping[str, Any]]]) -> tuple[bool, str]:
    return _get_default_gateway().append_rows_atomic(entries)


def update_range(sheet_name: str, range_name: str, values: list[list[Any]]) -> tuple[bool, str]:
    return _get_default_gateway().update_range(sheet_name, range_name, values)


def update_branch_settings_rows(updates: list[tuple[int, list[Any]]]) -> tuple[bool, str]:
    return _get_default_gateway().update_branch_settings_rows(updates)


def ensure_employee_location_column() -> tuple[bool, str]:
    return _get_default_gateway().ensure_employee_location_column()


def ensure_branch_settings_sheet(kilvelur_config: Mapping[str, Any]) -> tuple[bool, str]:
    return _get_default_gateway().ensure_branch_settings_sheet(kilvelur_config)


def delete_row(sheet_name: str, row_number: int) -> tuple[bool, str]:
    return _get_default_gateway().delete_row(sheet_name, row_number)


def approve_delete_request(invoice_row: int, request_row: int, action_date: str) -> tuple[bool, str]:
    return _get_default_gateway().approve_delete_request(invoice_row, request_row, action_date)


def ensure_rto_worksheet() -> tuple[bool, str]:
    return _get_default_gateway().ensure_rto_worksheet()


def create_rto_record(row: Mapping[str, Any]) -> tuple[bool, str]:
    return _get_default_gateway().create_rto_record(row)


def update_rto_record(bike_sales_number: str, entry_month: str, expected_row_number: int | None, changes: Mapping[str, Any]) -> tuple[bool, str]:
    return _get_default_gateway().update_rto_record(bike_sales_number, entry_month, expected_row_number, changes)


def read_rto_record(bike_sales_number: str, entry_month: str, expected_row_number: int) -> dict[str, Any]:
    return _get_default_gateway().read_rto_record(bike_sales_number, entry_month, expected_row_number)


def register_rto_plate_code(
    bike_sales_number: str, entry_month: str, expected_row_number: int, fingerprint: str
) -> tuple[bool, str]:
    """Public gateway wrapper used by app.py for secure RTO code registration."""
    return _get_default_gateway().register_rto_plate_code(
        bike_sales_number, entry_month, expected_row_number, fingerprint
    )


def verify_rto_collection_code(
    bike_sales_number: str, entry_month: str, expected_row_number: int, candidate_hmac: str
) -> tuple[bool, str]:
    """Public gateway wrapper used to verify a customer's collection code."""
    return _get_default_gateway().verify_rto_collection_code(
        bike_sales_number, entry_month, expected_row_number, candidate_hmac
    )


def complete_rto_handover(
    bike_sales_number: str, entry_month: str, expected_row_number: int,
    candidate_hmac: str, handover_confirmed: bool,
) -> tuple[bool, str]:
    """Public gateway wrapper for the confirmed physical number-plate handover."""
    return _get_default_gateway().complete_rto_handover(
        bike_sales_number, entry_month, expected_row_number, candidate_hmac, handover_confirmed
    )


def request_rto_old_received(
    bike_sales_number: str, entry_month: str, expected_row_number: int
) -> tuple[bool, str]:
    """Public gateway wrapper for an Admin approval request."""
    return _get_default_gateway().request_rto_old_received(
        bike_sales_number, entry_month, expected_row_number
    )


def list_rto_old_received_approvals() -> tuple[list[dict[str, Any]], str]:
    """Public gateway wrapper for the explicit Admin approval list read."""
    return _get_default_gateway().list_rto_old_received_approvals()


def decide_rto_old_received_approval(
    request_id: str, *, approve: bool
) -> tuple[bool, str]:
    """Public gateway wrapper for Admin approval/rejection by unique Request ID."""
    return _get_default_gateway().decide_rto_old_received_approval(
        request_id, approve=approve
    )


def reset_client_cache() -> None:
    """Reset the shared credential client and default gateway (mainly for tests)."""
    global _CACHED_CLIENT, _DEFAULT_GATEWAY
    _CACHED_CLIENT = None
    _DEFAULT_GATEWAY = None
