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

import pandas as pd

try:
    import streamlit as st
except Exception:  # pragma: no cover - useful for isolated tests
    st = None


AUTH_SHEET = "employees"
REPORT_SHEETS = {"invoices", "attendance"}
APPEND_SHEETS = {"employees", "attendance", "invoices", "delete_requests", "manual_invoices", "employee_profiles", "employee_roles", "employee_permissions", "employee_salary", "salary_history", "employee_access_logs", "salary_policies", "Customer Reminder"}
RANGE_UPDATE_SHEETS = {"employees", "delete_requests", "branch_settings"}
ROW_DELETE_SHEETS = {"invoices"}
AUTH_COLUMNS = ["User ID", "Password", "Employee Name", "Role", "Status", "Location"]
EMPLOYEE_BASE_HEADERS = ["User ID", "Password", "Employee Name", "Role", "Status"]
BRANCH_SETTINGS_HEADERS = ["Branch", "Latitude", "Longitude", "Allowed Radius"]
LEGACY_RTO_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "HSRP Upload", "Application Status", "RC Download",
]
RTO_PRE_DATE_COLUMNS = [
    "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
    "VAHAN Application Number", "Registration Number", "HSRP Upload",
    "Application Status", "RC Download",
]
RTO_PRE_MONTH_COLUMNS = RTO_PRE_DATE_COLUMNS + ["RTO Record Date"]
RTO_COLUMNS = RTO_PRE_MONTH_COLUMNS + ["RTO Entry Month"]
LEGACY_RTO_MONTHLY_SERIAL_COLUMNS = RTO_PRE_MONTH_COLUMNS + ["Monthly Serial No"]

CUSTOMER_REMINDER_SHEET = "Customer Reminder"
CUSTOMER_REMINDER_COLUMNS = [
    "Customer ID", "Mobile Number", "Reminder Date", "Month & Year", "Calling User ID",
]
LEGACY_CUSTOMER_CALL_COLUMNS = [
    "Follow-up ID", "Customer Name", "Mobile Number", "Bike Registration Number",
    "Bike Model", "Call Purpose", "Call Date", "Call Time", "Call Result",
    "Customer Remarks", "Next Visit / Follow-up Date", "Reminder Status",
    "Follow-up Owner", "Previous Follow-up ID", "Last Updated Date", "Last Updated Time",
]

RTO_STATUS_VALUES = {
    "HSRP Upload": {"Pending", "OK"},
    "Application Status": {"Submitted", "Data Already Submitted", "No Vehicle Data"},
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
        self._customer_reminder_migration_error = ""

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
        elif purpose == "customer_reminder":
            logged_in = bool(st.session_state.get("logged_in")) if st is not None else False
            requested = list(columns or [])
            allowed = logged_in and sheet_name == CUSTOMER_REMINDER_SHEET and requested == CUSTOMER_REMINDER_COLUMNS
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
        if purpose == "customer_reminder":
            # Physical Google Sheets row numbers travel with the snapshot; callers
            # must never infer worksheet rows from a filtered/sorted DataFrame index.
            result.attrs["worksheet_row_numbers"] = list(range(2, row_count + 1))
            result.attrs["worksheet_name"] = CUSTOMER_REMINDER_SHEET
        return result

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
            if sheet_name == CUSTOMER_REMINDER_SHEET and _has_live_streamlit_context():
                if not bool(st.session_state.get("logged_in")):
                    raise PermissionError("Customer reminders require an authenticated ERP session.")
                session_user = str(st.session_state.get("user_id", "") or "").strip()
                if not session_user or str(row.get("Calling User ID", "") or "").strip() != session_user:
                    raise PermissionError("Calling User ID must match the authenticated employee session.")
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
            append_response = worksheet.append_row(
                values,
                # Attendance Date/Time are already server-formatted strings. RAW
                # preserves those values and Customer Reminder phone/ID strings
                # (including leading zeroes) exactly as supplied.
                value_input_option=("RAW" if sheet_name in {"attendance", CUSTOMER_REMINDER_SHEET} else "USER_ENTERED"),
                insert_data_option="INSERT_ROWS",
            )
            updated_range = str((append_response or {}).get("updates", {}).get("updatedRange", ""))
            row_match = re.search(r"![A-Z]+(\d+)", updated_range) or re.search(r"^[A-Z]+(\d+)", updated_range)
            if row_match:
                return True, f"{sheet_name} row appended at worksheet row {int(row_match.group(1))}."
            return True, f"{sheet_name} row appended; worksheet row was not returned by the Sheets API."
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



    @staticmethod
    def _legacy_reminder_date_to_iso(value: Any) -> str:
        """Parse only recognizable legacy reminder dates; never guess an unknown date."""
        from datetime import date, datetime, timedelta
        raw = str(value or "").strip()
        if not raw:
            return ""
        if re.fullmatch(r"\d+(?:\.0+)?", raw):
            # Google Sheets date serial epoch. This path is only for a numeric cell
            # under the explicitly named legacy Next Visit / Follow-up Date header.
            days = int(float(raw))
            return (date(1899, 12, 30) + timedelta(days=days)).isoformat()
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
            try:
                return datetime.strptime(raw, fmt).date().isoformat()
            except ValueError:
                continue
        raise ValueError(f"Legacy reminder date '{raw}' is not in a supported date format; migration stopped without changing the legacy sheet.")

    def _migrate_legacy_customer_call_followups(self, target_worksheet: Any) -> tuple[bool, str]:
        """Migrate a prior 16-column tab only when previous-ID chains prove identity.

        The source tab is never changed or deleted. Rows that cannot be linked
        unambiguously stop migration; no merging by mobile number/name is attempted.
        """
        spreadsheet = self._get_spreadsheet()
        try:
            source = spreadsheet.worksheet("Customer Call Follow-up")
        except Exception as exc:
            if "WorksheetNotFound" in type(exc).__name__ or "not found" in str(exc).casefold():
                return True, "No legacy Customer Call Follow-up worksheet found; no migration needed."
            raise
        _record_api_call("READ", "worksheet.get", "Customer Call Follow-up", "customer_reminder_migration", True,
                         "One-time read of legacy 16-column call history for safe five-column migration.")
        values = source.get("A:P") or []
        headers = [str(v or "").strip() for v in (values[0] if values else [])]
        if headers != LEGACY_CUSTOMER_CALL_COLUMNS:
            return False, ("Legacy Customer Call Follow-up tab was left untouched because its headers do not match "
                           "the known 16-column format. Migration is blocked until an Admin verifies the legacy layout; "
                           "no customer data was imported or changed.")
        rows = [list(row or []) for row in values[1:] if any(str(v or "").strip() for v in (row or []))]
        if not rows:
            return True, "Legacy call history is empty; no migration rows were required."

        by_followup_id: dict[str, list[Any]] = {}
        for row in rows:
            row += [""] * (16 - len(row))
            followup_id = str(row[0] or "").strip()
            if not followup_id or followup_id in by_followup_id:
                return False, ("Legacy migration stopped: Follow-up ID is blank or duplicated. "
                               "The old worksheet and new five-column worksheet were not modified with legacy rows.")
            by_followup_id[followup_id] = row

        root_cache: dict[str, str] = {}
        def find_root(followup_id: str) -> str:
            if followup_id in root_cache:
                return root_cache[followup_id]
            seen: set[str] = set()
            current = followup_id
            while True:
                if current in seen:
                    raise ValueError("Legacy follow-up chain contains a cycle; migration stopped without merging customers.")
                seen.add(current)
                row = by_followup_id[current]
                previous_id = str(row[13] or "").strip()
                if not previous_id:
                    root = current
                    break
                if previous_id not in by_followup_id:
                    raise ValueError(f"Legacy follow-up '{current}' references missing previous ID '{previous_id}'; migration stopped.")
                current = previous_id
            for item in seen:
                root_cache[item] = root
            return root

        try:
            customer_ids: dict[str, str] = {}
            migrated_rows: list[list[str]] = []
            for row in rows:
                row += [""] * (16 - len(row))
                followup_id = str(row[0]).strip()
                root_id = find_root(followup_id)
                customer_id = customer_ids.setdefault(root_id, "CUST-" + __import__("uuid").uuid4().hex.upper())
                reminder_date = self._legacy_reminder_date_to_iso(row[10])
                month_year = reminder_date[:7] if reminder_date else ""
                mobile = str(row[2] or "").strip()
                calling_user_id = str(row[12] or "").strip()
                migrated_rows.append([customer_id, mobile, reminder_date, month_year, calling_user_id])
        except Exception as exc:
            return False, f"Legacy customer identity/date mapping is ambiguous. Migration stopped safely: {exc}"

        # Google Sheets batchUpdate appends all migrated interaction rows in one
        # atomic request. Source history remains untouched as the backup.
        append_rows = []
        for row in migrated_rows:
            cells = [{"userEnteredValue": {"stringValue": str(value)}} for value in row]
            append_rows.append({"values": cells})
        _record_api_call("WRITE", "spreadsheet.batch_update", CUSTOMER_REMINDER_SHEET, "customer_reminder_migration", True,
                         f"Atomically append {len(append_rows)} safely linked legacy interactions; preserve legacy source worksheet unchanged.")
        spreadsheet.batch_update({"requests": [{"appendCells": {
            "sheetId": int(target_worksheet.id), "rows": append_rows, "fields": "userEnteredValue"
        }}]})
        return True, f"Migrated {len(append_rows)} legacy reminder interactions. Old Customer Call Follow-up worksheet was preserved unchanged."

    def ensure_customer_reminder_worksheet(self) -> tuple[bool, str]:
        """Create/reuse the exact five-column Customer Reminder worksheet.

        Existing incompatible data is never truncated or rewritten automatically.
        When the new tab is first created, a known legacy 16-column tab may be copied
        safely by following explicit Previous Follow-up ID chains. The legacy source
        remains unchanged; no customer is merged based only on a shared phone number.
        """
        try:
            if self._customer_reminder_migration_error:
                return False, self._customer_reminder_migration_error
            spreadsheet = self._get_spreadsheet()
            try:
                worksheet = self._get_worksheet(CUSTOMER_REMINDER_SHEET)
            except Exception as exc:
                if "WorksheetNotFound" not in type(exc).__name__ and "not found" not in str(exc).casefold():
                    raise
                _record_api_call("META_WRITE", "spreadsheet.add_worksheet", CUSTOMER_REMINDER_SHEET, "customer_reminder_init", True,
                                 "Create one dedicated five-column Customer Reminder worksheet.")
                worksheet = spreadsheet.add_worksheet(title=CUSTOMER_REMINDER_SHEET, rows=1000, cols=5)
                self._worksheets[CUSTOMER_REMINDER_SHEET] = worksheet
                _record_api_call("WRITE", "worksheet.update", CUSTOMER_REMINDER_SHEET, "customer_reminder_init", True,
                                 "Write only the exact five approved headers to the new worksheet.")
                worksheet.update("A1:E1", [CUSTOMER_REMINDER_COLUMNS], value_input_option="RAW")
                self._worksheet_headers[CUSTOMER_REMINDER_SHEET] = CUSTOMER_REMINDER_COLUMNS[:]
                migrated, migration_message = self._migrate_legacy_customer_call_followups(worksheet)
                if not migrated:
                    self._worksheet_headers.pop(CUSTOMER_REMINDER_SHEET, None)
                    self._customer_reminder_migration_error = migration_message
                    return False, migration_message
                return True, "Customer Reminder worksheet created with exactly five columns. " + migration_message

            cached = self._worksheet_headers.get(CUSTOMER_REMINDER_SHEET)
            if cached == CUSTOMER_REMINDER_COLUMNS:
                return True, "Customer Reminder worksheet is ready."
            _record_api_call("READ", "worksheet.row_values", CUSTOMER_REMINDER_SHEET, "customer_reminder_schema", True,
                             "Read only the Customer Reminder header row to verify the exact five-column schema.")
            headers = [str(value or "").strip() for value in worksheet.row_values(1)]
            if not headers:
                _record_api_call("WRITE", "worksheet.update", CUSTOMER_REMINDER_SHEET, "customer_reminder_init", True,
                                 "Initialize a verified empty Customer Reminder tab with the exact five headers.")
                worksheet.update("A1:E1", [CUSTOMER_REMINDER_COLUMNS], value_input_option="RAW")
                self._worksheet_headers[CUSTOMER_REMINDER_SHEET] = CUSTOMER_REMINDER_COLUMNS[:]
                migrated, migration_message = self._migrate_legacy_customer_call_followups(worksheet)
                if not migrated:
                    self._worksheet_headers.pop(CUSTOMER_REMINDER_SHEET, None)
                    self._customer_reminder_migration_error = migration_message
                    return False, migration_message
                return True, "Customer Reminder worksheet initialized with exactly five columns. " + migration_message
            if headers != CUSTOMER_REMINDER_COLUMNS:
                return False, (
                    "Customer Reminder worksheet headers do not match the required five columns. "
                    "No existing data was changed. Back up and inspect this worksheet before migration; "
                    "the legacy Customer Call Follow-up worksheet, if present, remains untouched."
                )
            # An already initialized five-column target is reused without reading
            # its data body. Legacy migration runs only when this target is first
            # created or an existing target tab is completely header-empty.
            self._worksheet_headers[CUSTOMER_REMINDER_SHEET] = headers
            return True, "Customer Reminder worksheet is ready with exactly five columns."
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    def _ensure_rto_grid_columns(self, worksheet: Any, required: int = 11) -> None:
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

    def _prepare_rto_headers(
        self, worksheet: Any, headers: list[str], spreadsheet: Any,
        *, existing_values: list[list[Any]] | None = None,
    ) -> tuple[bool, str, str]:
        """Safely migrate the existing RTO tab to the exact 11-column month-first schema."""
        headers = [str(value or "").strip() for value in headers]
        legacy_layout = "current"
        if headers == LEGACY_RTO_COLUMNS:
            legacy_layout = "legacy8"
            _record_api_call(
                "WRITE", "spreadsheet.batch_update.insertDimension", "rto", "rto_schema_migration", True,
                "Insert Registration Number at F while preserving legacy HSRP/Application/RC cells.",
            )
            spreadsheet.batch_update({"requests": [{"insertDimension": {
                "range": {"sheetId": int(worksheet.id), "dimension": "COLUMNS", "startIndex": 5, "endIndex": 6},
                "inheritFromBefore": False,
            }}]})
            _record_api_call("WRITE", "worksheet.update", "rto", "rto_schema_migration", True,
                             "Write Registration Number header in inserted column F only.")
            worksheet.update("F1", [["Registration Number"]], value_input_option="RAW")
            headers = RTO_PRE_DATE_COLUMNS[:]

        if headers == RTO_PRE_DATE_COLUMNS:
            legacy_layout = "legacy9"
            self._ensure_rto_grid_columns(worksheet, 11)
            _record_api_call("WRITE", "worksheet.update", "rto", "rto_schema_migration", True,
                             "Add RTO Record Date in J1 only; preserve all existing customer values.")
            worksheet.update("J1", [["RTO Record Date"]], value_input_option="RAW")
            headers = RTO_PRE_MONTH_COLUMNS[:]

        if headers == RTO_PRE_MONTH_COLUMNS:
            legacy_layout = "legacy10"
            self._ensure_rto_grid_columns(worksheet, 11)
            _record_api_call("WRITE", "worksheet.update", "rto", "rto_schema_migration", True,
                             "Add RTO Entry Month in K1 only; old month cannot be safely inferred from legacy rows.")
            worksheet.update("K1", [["RTO Entry Month"]], value_input_option="RAW")
            headers = RTO_COLUMNS[:]
        elif headers == LEGACY_RTO_MONTHLY_SERIAL_COLUMNS:
            legacy_layout = "legacy_monthly_serial"
            self._ensure_rto_grid_columns(worksheet, 11)
            self._migrate_old_monthly_serial_column(worksheet, existing_values=existing_values)
            headers = RTO_COLUMNS[:]
        elif headers == RTO_COLUMNS:
            self._ensure_rto_grid_columns(worksheet, 11)
        elif not headers:
            self._ensure_rto_grid_columns(worksheet, 11)
            _record_api_call("WRITE", "worksheet.update", "rto", "rto_init", True,
                             "Write the eleven approved month-first RTO headers on a new or empty worksheet.")
            worksheet.update("A1:K1", [RTO_COLUMNS], value_input_option="RAW")
            headers = RTO_COLUMNS[:]
            legacy_layout = "empty"
        else:
            return False, (
                "Existing RTO worksheet header does not match the approved eleven columns. "
                "No existing customer data was rewritten. Check the rto header row before retrying."
            ), legacy_layout

        if headers != RTO_COLUMNS:
            return False, "RTO worksheet migration did not produce the exact eleven-column month-first schema.", legacy_layout
        self._rto_worksheet_ready = True
        return True, "RTO worksheet is ready with exactly eleven columns, including RTO Entry Month.", legacy_layout

    def _read_rto_snapshot(self) -> pd.DataFrame:
        """One bounded A:K read for the complete RTO snapshot, including headers."""
        worksheet = self._get_worksheet("rto")
        self._ensure_rto_grid_columns(worksheet, 11)
        _record_api_call("READ", "worksheet.get", "rto", "rto", True,
                         "One RTO snapshot read: A:K includes the approved headers and all RTO records.")
        values = worksheet.get("A:K") or []
        spreadsheet = self._get_spreadsheet()
        headers = [str(value or "").strip() for value in (values[0] if values else [])]
        ok, message, legacy_layout = self._prepare_rto_headers(
            worksheet, headers, spreadsheet, existing_values=values
        )
        if not ok:
            raise ValueError(message)

        rows: list[dict[str, Any]] = []
        for raw in values[1:]:
            raw = list(raw or [])
            if legacy_layout == "legacy8":
                mapped = raw[:5] + [""] + raw[5:8] + ["", ""]
            elif legacy_layout == "legacy9":
                mapped = raw[:9] + ["", ""]
            elif legacy_layout == "legacy10":
                mapped = raw[:10] + [""]
            elif legacy_layout == "legacy_monthly_serial":
                record_date = raw[9] if len(raw) > 9 else ""
                old_month = raw[10] if len(raw) > 10 else ""
                if str(old_month or "").strip().startswith(("19", "20")) and len(str(old_month).strip()) == 7:
                    entry_month = str(old_month).strip()
                else:
                    entry_month = self._entry_month_from_record_date(record_date)
                mapped = raw[:10] + [entry_month]
            else:
                mapped = raw[:11]
                if len(mapped) < 11:
                    mapped.extend([""] * (11 - len(mapped)))
            record = {column: (mapped[i] if i < len(mapped) else "") for i, column in enumerate(RTO_COLUMNS)}
            rows.append(record)
        frame = pd.DataFrame(rows, columns=RTO_COLUMNS)
        frame.index = range(0, len(frame))
        frame.attrs["rto_row_start"] = 2
        # Keep an explicit source worksheet row map attached to the snapshot.
        # Filtering/sorting preserves DataFrame indices, so UI selections can
        # never mistake a filtered result position for a physical sheet row.
        frame.attrs["rto_row_number_by_index"] = {index: index + 2 for index in frame.index}
        frame.attrs["rto_schema"] = "11-column-month-first"
        frame = frame.fillna("")
        frame.attrs["rto_row_start"] = 2
        frame.attrs["rto_row_number_by_index"] = {index: index + 2 for index in frame.index}
        frame.attrs["rto_schema"] = "11-column-month-first"
        return frame

    def ensure_rto_worksheet(self) -> tuple[bool, str]:
        """Create or safely migrate the dedicated RTO worksheet to 11 month-first columns."""
        try:
            if _has_live_streamlit_context() and not bool(st.session_state.get("logged_in")):
                raise PermissionError("RTO worksheet setup requires an authenticated employee session.")
            if "rto" not in self.schemas or list(self.schemas["rto"]) != RTO_COLUMNS:
                raise RuntimeError("The approved RTO schema must contain exactly the eleven specified columns.")
            if self._rto_worksheet_ready:
                return True, "RTO worksheet is ready."
            spreadsheet = self._get_spreadsheet()
            try:
                worksheet = self._get_worksheet("rto")
            except Exception as lookup_exc:
                if lookup_exc.__class__.__name__ != "WorksheetNotFound" and "worksheet not found" not in str(lookup_exc).lower():
                    raise
                _record_api_call("META_WRITE", "spreadsheet.add_worksheet", "rto", "rto_init", True,
                                 "Create the dedicated RTO worksheet with exactly eleven columns.")
                worksheet = spreadsheet.add_worksheet(title="rto", rows=1000, cols=11)
                self._worksheets["rto"] = worksheet
                self._ensure_rto_grid_columns(worksheet, 11)
                _record_api_call("WRITE", "worksheet.update", "rto", "rto_init", True,
                                 "Write the eleven approved month-first RTO headers to the new worksheet.")
                worksheet.update("A1:K1", [RTO_COLUMNS], value_input_option="RAW")
                self._rto_worksheet_ready = True
                return True, "RTO worksheet created with exactly eleven columns."
            _record_api_call("READ", "worksheet.row_values", "rto", "rto_schema_check", True,
                             "Read only the RTO header row to validate/migrate the eleven-column schema.")
            headers = worksheet.row_values(1)
            ok, message, _ = self._prepare_rto_headers(worksheet, headers, spreadsheet)
            return ok, message
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _read_rto_identifier_columns(worksheet: Any) -> list[list[Any]]:
        """Read the bounded RTO A:K range for month-scoped identity and row verification."""
        return worksheet.get("A:K") or []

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
            month = str(values[10] if len(values) > 10 else "").strip()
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
            month = str(values[10] if len(values) > 10 else "").strip()
            if month == entry_month and bike_no == serial:
                matches.append(offset)
        return matches

    @classmethod
    def _existing_month_serial_collisions(cls, rows: list[list[Any]], entry_month: str) -> dict[int, list[int]]:
        grouped: dict[int, list[int]] = {}
        for row_number, raw in enumerate(rows[1:], start=2):
            values = list(raw or [])
            month = str(values[10] if len(values) > 10 else "").strip()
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
            match = re.search(r"(?:^|!)A(\d+):K\d+$", updated_range)
        return int(match.group(1)) if match else None

    def create_rto_record(self, row: Mapping[str, Any]) -> tuple[bool, str]:
        """Append one customer with a month-scoped numeric Bike Sales Number.

        The UI preview is checked against a freshly calculated next serial from
        A:K while holding the process-wide RTO lock. The authoritative serial is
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
            expected_fields = set(base_columns) | {"RTO Entry Month"}
            if set(row.keys()) not in (expected_fields, expected_fields | {"RTO Record Date"}):
                raise ValueError("RTO record must include the customer/status fields and selected RTO Entry Month. Bike Sales Number is generated automatically.")
            entry_month = self._valid_rto_entry_month(row.get("RTO Entry Month"))
            requested_serial_raw = str(row.get("Bike Sales Number", "") or "").strip()
            requested_serial = self._numeric_monthly_serial(requested_serial_raw) if requested_serial_raw else None
            if requested_serial_raw and requested_serial is None:
                raise ValueError("Bike Sales Number is an auto-generated monthly serial. Do not enter a customer ID or text value.")
            values = [""] + [str(row.get(column, "") or "").strip() for column in base_columns[1:]]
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
                _record_api_call(
                    "READ", "worksheet.get", "rto", "rto_month_serial_validate", True,
                    "Fresh bounded A:K read validates same-month Bike Sales Number uniqueness and other identifiers before append.",
                )
                live_values = self._read_rto_identifier_columns(worksheet)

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

                final_values = values + [record_date, entry_month]
                _record_api_call(
                    "WRITE", "worksheet.append_row", "rto", "rto_create", True,
                    "Append exactly one A:K row after a fresh month-scoped serial check; serial stored in existing Bike Sales Number column.",
                )
                append_response = worksheet.append_row(
                    final_values, value_input_option="RAW", insert_data_option="INSERT_ROWS", include_values_in_response=True
                )
                row_number = self._append_row_number(append_response)
                if row_number is None:
                    # Match on the composite identity, never Bike Sales Number alone.
                    _record_api_call("READ", "worksheet.get", "rto", "rto_append_row_recovery", True,
                                     "Recovery reads A:K and matches selected month plus generated monthly serial.")
                    all_values = worksheet.get("A:K") or []
                    matches = []
                    for idx, raw in enumerate(all_values[1:], start=2):
                        vals = list(raw or [])
                        if (str(vals[0] if vals else "").strip() == generated_serial
                                and str(vals[10] if len(vals) > 10 else "").strip() == entry_month):
                            matches.append(idx)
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
                _record_api_call("READ", "worksheet.get", "rto", "rto_row_lookup", True,
                                 "One bounded A:K read verifies actual worksheet row, month, Bike Sales Number and duplicate identifiers.")
                identifier_values = self._read_rto_identifier_columns(worksheet)
                matching_rows: list[int] = []
                matching_values: list[Any] = []
                requested_numeric_id = self._numeric_monthly_serial(record_id)
                for row_number, raw in enumerate(identifier_values[1:], start=2):
                    values = list(raw or [])
                    row_id = str(values[0] if len(values) > 0 else "").strip()
                    row_month = str(values[10] if len(values) > 10 else "").strip()
                    row_numeric_id = self._numeric_monthly_serial(row_id)
                    id_matches = (
                        row_numeric_id == requested_numeric_id
                        if requested_numeric_id is not None
                        else row_id.casefold() == record_id.casefold()
                    )
                    if id_matches and row_month == month_key:
                        matching_rows.append(row_number)
                        matching_values.append(values)
                if not matching_rows:
                    return False, f"RTO customer {month_key} + Bike Sales Number {record_id} was not found. No row was changed."
                if len(matching_rows) != 1:
                    return False, f"Duplicate {month_key} + Bike Sales Number {record_id} records found at rows {matching_rows}. Admin resolution is required; no row was changed."
                row_number = matching_rows[0]
                if expected_row_number is not None and int(expected_row_number) != row_number:
                    return False, f"Customer row verification failed. Expected row {expected_row_number}, but current matching row is {row_number}. Search again; no update was made."
                current = matching_values[0]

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

                duplicate_indexes = {"Chassis Number": 3, "VAHAN Application Number": 4, "Registration Number": 5}
                for field, idx in duplicate_indexes.items():
                    candidate = clean_changes.get(field, "").casefold()
                    if not candidate:
                        continue
                    duplicates = []
                    for other_row_number, raw in enumerate(identifier_values[1:], start=2):
                        if other_row_number == row_number:
                            continue
                        values = list(raw or [])
                        other_value = str(values[idx] if len(values) > idx else "").strip().casefold()
                        if other_value == candidate:
                            other_id = str(values[0] if values else "").strip()
                            other_month = str(values[10] if len(values) > 10 else "").strip()
                            duplicates.append(f"{other_month or 'Month Unavailable'} / {other_id} (row {other_row_number})")
                    if duplicates:
                        return False, f"Duplicate {field} '{clean_changes[field]}' also belongs to: {', '.join(duplicates)}. No update was made."

                data = []
                for column, value in clean_changes.items():
                    col_letter = _column_name(RTO_COLUMNS.index(column) + 1)
                    data.append({"range": f"{col_letter}{row_number}", "values": [[value]]})
                _record_api_call("WRITE", "worksheet.batch_update", "rto", "rto_partial_update", True,
                                 f"Update only {', '.join(clean_changes.keys())} in verified RTO row {row_number} ({month_key} + {record_id}).")
                worksheet.batch_update(data, value_input_option="RAW")
            return True, f"RTO record '{month_key} + {record_id}' updated in the same verified Google Sheets row {row_number}."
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


def ensure_customer_reminder_worksheet() -> tuple[bool, str]:
    return _get_default_gateway().ensure_customer_reminder_worksheet()


def create_rto_record(row: Mapping[str, Any]) -> tuple[bool, str]:
    return _get_default_gateway().create_rto_record(row)


def update_rto_record(bike_sales_number: str, entry_month: str, expected_row_number: int | None, changes: Mapping[str, Any]) -> tuple[bool, str]:
    return _get_default_gateway().update_rto_record(bike_sales_number, entry_month, expected_row_number, changes)


def reset_client_cache() -> None:
    """Reset the shared credential client and default gateway (mainly for tests)."""
    global _CACHED_CLIENT, _DEFAULT_GATEWAY
    _CACHED_CLIENT = None
    _DEFAULT_GATEWAY = None
