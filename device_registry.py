"""Server-side, transactional employee/browser-device registry for SELVA MOTORS.

Only HMAC digests of high-entropy browser tokens are stored. The raw token is
kept by the browser storage bridge and held transiently in the active Streamlit
session. Firestore transactions enforce unique employee<->device bindings and
one daily attendance claim across concurrent app sessions.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def new_device_token() -> str:
    """Create a server-generated, high-entropy token for one browser profile."""
    return secrets.token_urlsafe(32)


def _normalise_employee_id(value: Any) -> str:
    return str(value or "").strip().casefold()


class FirestoreDeviceRegistry:
    """Firestore-backed device registry with transactional uniqueness checks.

    `transactional` is injected so the transaction logic can be unit-tested
    without a live Google Cloud project. Production passes
    `google.cloud.firestore.transactional`.
    """

    def __init__(
        self,
        db: Any,
        pepper: str,
        transactional: Optional[Callable] = None,
        now_func: Optional[Callable[[], datetime]] = None,
        registry_collection: str = "selva_device_registry",
        audit_collection: str = "selva_device_audit",
        claims_collection: str = "selva_attendance_claims",
        qr_collection: str = "selva_employee_qr_registry",
    ) -> None:
        if not isinstance(pepper, str) or len(pepper.encode("utf-8")) < 32:
            raise ValueError("DEVICE_TOKEN_PEPPER must be a secret of at least 32 bytes.")
        self.db = db
        self._pepper = pepper.encode("utf-8")
        self._transactional = transactional
        self._now_func = now_func or (lambda: datetime.now(IST))
        self.registry_collection = registry_collection
        self.audit_collection = audit_collection
        self.claims_collection = claims_collection
        self.qr_collection = qr_collection

    def _digest(self, label: str, value: str) -> str:
        message = f"{label}:{value}".encode("utf-8")
        return hmac.new(self._pepper, message, hashlib.sha256).hexdigest()

    def _employee_key(self, employee_id: str) -> str:
        normalised = _normalise_employee_id(employee_id)
        if not normalised:
            raise ValueError("Authenticated Employee ID is missing.")
        return "employee_" + self._digest("employee", normalised)

    def _token_digest(self, token: str) -> str:
        token = str(token or "")
        if len(token) < 32:
            raise ValueError("Device token is missing or invalid.")
        return self._digest("device-token", token)

    def _device_doc_id(self, token_digest: str) -> str:
        return "device_" + token_digest

    def _employee_ref(self, employee_id: str):
        return self.db.collection(self.registry_collection).document(self._employee_key(employee_id))

    def _device_ref(self, token_digest: str):
        return self.db.collection(self.registry_collection).document(self._device_doc_id(token_digest))

    def _qr_assignment_ref(self, employee_id: str):
        """One active QR assignment per employee, addressed by a private HMAC key."""
        return self.db.collection(self.qr_collection).document(
            "employee_" + self._employee_key(employee_id)
        )

    def _qr_token_ref(self, token_digest: str):
        """Token lookup is a direct document read; only its HMAC digest is in the ID."""
        return self.db.collection(self.qr_collection).document("qr_" + token_digest)

    def _now(self) -> datetime:
        value = self._now_func()
        if value.tzinfo is None:
            value = value.replace(tzinfo=IST)
        else:
            value = value.astimezone(IST)
        return value

    def _transaction(self, callback: Callable):
        if self._transactional is None:
            from google.cloud import firestore
            transactional = firestore.transactional
        else:
            transactional = self._transactional
        transaction = self.db.transaction(max_attempts=5)
        return transactional(callback)(transaction)

    def _audit_doc(self, employee_id: str, event_type: str, result: str, admin_id: str = "", reason: str = "") -> dict[str, Any]:
        now = self._now()
        return {
            "Employee ID": str(employee_id or ""),
            "Event Type": str(event_type),
            "Date": now.strftime("%d-%m-%Y"),
            "Time": now.strftime("%I:%M:%S %p"),
            "Timestamp": now,
            "Admin ID": str(admin_id or ""),
            "Result": str(result),
            "Reason": str(reason or "")[:240],
        }

    def _write_blocked_audit(self, employee_id: str, event_type: str, reason: str) -> None:
        # A logging outage must never turn a rejected attendance attempt into an
        # allowed one. The caller always returns the validation failure.
        try:
            self.db.collection(self.audit_collection).document(uuid.uuid4().hex).create(
                self._audit_doc(employee_id, event_type, "Blocked", reason=reason)
            )
        except Exception:
            logging.exception("Device security audit event could not be persisted; attendance remains blocked.")

    def employee_status(self, employee_id: str) -> dict[str, Any]:
        """Admin-facing status without returning a token, digest, or device ID."""
        snapshot = self._employee_ref(employee_id).get()
        if not snapshot.exists:
            return {"status": "NOT_REGISTERED", "registered_at": "", "reset_at": ""}
        data = snapshot.to_dict() or {}
        status = str(data.get("status", "reset")).upper()
        registered = data.get("registered_at_ist", "")
        reset_at = data.get("reset_at_ist", "")
        return {
            "status": "REGISTERED" if status == "ACTIVE" else "RESET_REQUIRED",
            "registered_at": registered,
            "reset_at": reset_at,
        }

    def validate_device(self, employee_id: str, token: str) -> dict[str, Any]:
        """Validate both directions of the employee/device binding on the server."""
        try:
            employee_key = self._employee_key(employee_id)
            if token and len(str(token)) < 32:
                result = {"ok": False, "code": "INVALID_TOKEN", "message": "Device registration token is invalid. Contact Admin; attendance is blocked."}
                self._write_blocked_audit(employee_id, "DEVICE_VALIDATION", result["code"])
                return result
            if not token:
                emp = self._employee_ref(employee_id).get()
                data = emp.to_dict() or {} if emp.exists else {}
                if str(data.get("status", "")).upper() == "ACTIVE":
                    result = {"ok": False, "code": "ACCOUNT_BOUND", "message": "This account is registered to another device. Contact Admin to reset your device registration."}
                else:
                    result = {"ok": False, "code": "NOT_REGISTERED", "message": "This browser has not registered a device yet."}
                self._write_blocked_audit(employee_id, "DEVICE_VALIDATION", result["code"])
                return result

            token_digest = self._token_digest(token)
            device_snapshot = self._device_ref(token_digest).get()
            device_data = device_snapshot.to_dict() or {} if device_snapshot.exists else {}
            if device_snapshot.exists:
                device_status = str(device_data.get("status", "")).upper()
                if device_status == "ACTIVE" and device_data.get("employee_key") != employee_key:
                    result = {"ok": False, "code": "DEVICE_IN_USE", "message": "This device is already registered to another employee. Please contact Admin."}
                    self._write_blocked_audit(employee_id, "DEVICE_CONFLICT", result["code"])
                    return result
                if device_status != "ACTIVE":
                    result = {"ok": False, "code": "DEVICE_REVOKED", "message": "This device registration was revoked. Register this browser again after Admin authorization."}
                    self._write_blocked_audit(employee_id, "REVOKED_DEVICE_ATTEMPT", result["code"])
                    return result

            employee_snapshot = self._employee_ref(employee_id).get()
            if not employee_snapshot.exists:
                result = {"ok": False, "code": "NOT_REGISTERED", "message": "This browser has not registered a device yet."}
                self._write_blocked_audit(employee_id, "DEVICE_VALIDATION", result["code"])
                return result

            employee_data = employee_snapshot.to_dict() or {}
            if str(employee_data.get("status", "")).upper() != "ACTIVE":
                result = {"ok": False, "code": "ADMIN_RESET_REQUIRED", "message": "Your device registration was reset by Admin. Register this browser again."}
                self._write_blocked_audit(employee_id, "REVOKED_DEVICE_ATTEMPT", result["code"])
                return result

            if not hmac.compare_digest(str(employee_data.get("token_digest", "")), token_digest):
                result = {"ok": False, "code": "ACCOUNT_BOUND", "message": "This account is registered to another device. Contact Admin to reset your device registration."}
                self._write_blocked_audit(employee_id, "EMPLOYEE_DEVICE_MISMATCH", result["code"])
                return result

            if not device_snapshot.exists or device_data.get("employee_key") != employee_key:
                result = {"ok": False, "code": "REGISTRY_INCONSISTENT", "message": "Device registration could not be verified. Contact Admin; attendance is blocked."}
                self._write_blocked_audit(employee_id, "DEVICE_VALIDATION", result["code"])
                return result

            return {"ok": True, "code": "VALID", "message": "Registered device verified."}
        except Exception as exc:
            # Fail closed on Firestore, credential, transaction, or storage errors.
            return {"ok": False, "code": "SERVICE_UNAVAILABLE", "message": f"Device validation service is unavailable. Attendance is blocked. Contact Admin. ({type(exc).__name__})"}

    def generate_employee_qr(
        self, employee_id: str, employee_sheet_row: int, admin_id: str, admin_role: str
    ) -> dict[str, Any]:
        """Issue one permanent employee QR token; raw token is returned once only.

        Firestore stores only the HMAC digest. Regeneration atomically revokes the
        previous QR token and replaces the employee's single active assignment.
        """
        if str(admin_role or "") not in {"Admin", "Super Admin"} or not str(admin_id or "").strip():
            raise PermissionError("Only an authenticated Admin can generate employee QR codes.")
        employee_id = str(employee_id or "").strip()
        try:
            row_number = int(employee_sheet_row)
        except (TypeError, ValueError):
            raise ValueError("A verified employee worksheet row is required.")
        if not employee_id or row_number < 2:
            raise ValueError("A valid employee ID and worksheet row are required.")

        token = new_device_token()
        token_digest = self._digest("employee-qr-token", token)
        assignment_ref = self._qr_assignment_ref(employee_id)
        token_ref = self._qr_token_ref(token_digest)
        device_employee_ref = self._employee_ref(employee_id)
        now = self._now()
        audit_ref = self.db.collection(self.audit_collection).document(uuid.uuid4().hex)
        audit_data = self._audit_doc(employee_id, "EMPLOYEE_QR_GENERATED", "Allowed", admin_id=admin_id)

        def operation(transaction):
            assignment_snapshot = assignment_ref.get(transaction=transaction)
            device_employee_snapshot = device_employee_ref.get(transaction=transaction)
            assignment_data = assignment_snapshot.to_dict() or {} if assignment_snapshot.exists else {}
            device_employee_data = device_employee_snapshot.to_dict() or {} if device_employee_snapshot.exists else {}
            old_token_ref = None
            old_token_snapshot = None
            old_doc_id = str(assignment_data.get("qr_doc_id", ""))
            if old_doc_id:
                old_token_ref = self.db.collection(self.qr_collection).document(old_doc_id)
                old_token_snapshot = old_token_ref.get(transaction=transaction)

            if str(device_employee_data.get("attendance_claim_status", "")).upper() == "CLAIMED":
                return {
                    "ok": False, "code": "ATTENDANCE_IN_PROGRESS",
                    "message": "An attendance save is in progress. QR regeneration is blocked until it finishes.",
                }

            if old_token_ref is not None and old_token_snapshot is not None and old_token_snapshot.exists:
                transaction.update(old_token_ref, {
                    "status": "REVOKED", "revoked_at": now,
                    "revoked_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                    "revoked_by": str(admin_id),
                })
            transaction.create(token_ref, {
                "employee_id": employee_id,
                "employee_key": self._employee_key(employee_id),
                "employee_sheet_row": row_number,
                "token_digest": token_digest,
                "status": "ACTIVE",
                "generated_at": now,
                "generated_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                "generated_by": str(admin_id),
            })
            transaction.set(assignment_ref, {
                "employee_id": employee_id,
                "employee_sheet_row": row_number,
                "qr_doc_id": token_ref.id,
                "token_digest": token_digest,
                "status": "ACTIVE",
                "generated_at": now,
                "generated_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                "generated_by": str(admin_id),
                "updated_at": now,
            })
            transaction.create(audit_ref, audit_data)
            return {"ok": True, "code": "GENERATED", "message": "Employee QR generated. The raw token is available only for this response."}

        try:
            result = self._transaction(operation)
            if result.get("ok"):
                result.update({"token": token, "employee_id": employee_id, "employee_sheet_row": row_number})
            return result
        except Exception as exc:
            logging.exception("Employee QR generation failed safely.")
            return {"ok": False, "code": "QR_GENERATION_FAILED", "message": f"Employee QR generation failed. ({type(exc).__name__})"}

    def resolve_employee_qr(self, token: str) -> dict[str, Any]:
        """Resolve a raw QR token to its server-side employee assignment."""
        try:
            token = str(token or "")
            if len(token) < 32:
                return {"ok": False, "code": "INVALID_QR", "message": "Invalid QR Code."}
            digest = self._digest("employee-qr-token", token)
            snapshot = self._qr_token_ref(digest).get()
            data = snapshot.to_dict() or {} if snapshot.exists else {}
            if not snapshot.exists or str(data.get("status", "")).upper() != "ACTIVE":
                return {"ok": False, "code": "QR_REVOKED", "message": "Invalid or revoked QR Code."}
            if not hmac.compare_digest(str(data.get("token_digest", "")), digest):
                return {"ok": False, "code": "INVALID_QR", "message": "Invalid QR Code."}
            employee_id = str(data.get("employee_id", "")).strip()
            employee_row = int(data.get("employee_sheet_row", 0) or 0)
            if not employee_id or employee_row < 2:
                return {"ok": False, "code": "QR_ASSIGNMENT_INVALID", "message": "Employee QR assignment is invalid. Contact Admin."}
            return {
                "ok": True, "code": "VALID", "employee_id": employee_id,
                "employee_sheet_row": employee_row,
            }
        except Exception as exc:
            return {"ok": False, "code": "SERVICE_UNAVAILABLE", "message": f"QR verification is unavailable. ({type(exc).__name__})"}

    def employee_qr_status(self, employee_id: str) -> dict[str, Any]:
        """Admin-facing QR status; never returns raw token or token digest."""
        snapshot = self._qr_assignment_ref(employee_id).get()
        if not snapshot.exists:
            return {"status": "NOT_GENERATED", "generated_at": "", "employee_sheet_row": ""}
        data = snapshot.to_dict() or {}
        return {
            "status": "ACTIVE" if str(data.get("status", "")).upper() == "ACTIVE" else "REVOKED",
            "generated_at": str(data.get("generated_at_ist", "") or ""),
            "employee_sheet_row": data.get("employee_sheet_row", ""),
        }

    def record_qr_audit_event(
        self, employee_id: str, event_type: str, result: str, reason: str = ""
    ) -> None:
        """Record a QR/attendance outcome without storing QR/device tokens or GPS."""
        safe_reason = str(reason or "")[:240]
        self.db.collection(self.audit_collection).document(uuid.uuid4().hex).create(
            self._audit_doc(employee_id, event_type, result, reason=safe_reason)
        )

    def revoke_employee_qr(self, employee_id: str, admin_id: str, admin_role: str) -> dict[str, Any]:
        """Immediately revoke the active fixed QR token; attendance history is untouched."""
        if str(admin_role or "") not in {"Admin", "Super Admin"} or not str(admin_id or "").strip():
            raise PermissionError("Only an authenticated Admin can revoke employee QR codes.")
        employee_id = str(employee_id or "").strip()
        assignment_ref = self._qr_assignment_ref(employee_id)
        device_employee_ref = self._employee_ref(employee_id)
        now = self._now()
        audit_ref = self.db.collection(self.audit_collection).document(uuid.uuid4().hex)
        audit_data = self._audit_doc(employee_id, "EMPLOYEE_QR_REVOKED", "Allowed", admin_id=admin_id)

        def operation(transaction):
            assignment_snapshot = assignment_ref.get(transaction=transaction)
            device_employee_snapshot = device_employee_ref.get(transaction=transaction)
            assignment_data = assignment_snapshot.to_dict() or {} if assignment_snapshot.exists else {}
            device_employee_data = device_employee_snapshot.to_dict() or {} if device_employee_snapshot.exists else {}
            old_token_ref = None
            old_token_snapshot = None
            old_doc_id = str(assignment_data.get("qr_doc_id", ""))
            if old_doc_id:
                old_token_ref = self.db.collection(self.qr_collection).document(old_doc_id)
                old_token_snapshot = old_token_ref.get(transaction=transaction)
            if str(device_employee_data.get("attendance_claim_status", "")).upper() == "CLAIMED":
                return {"ok": False, "code": "ATTENDANCE_IN_PROGRESS", "message": "Attendance is being saved. QR revocation is blocked until verification finishes."}
            if old_token_ref is not None and old_token_snapshot is not None and old_token_snapshot.exists:
                transaction.update(old_token_ref, {
                    "status": "REVOKED", "revoked_at": now,
                    "revoked_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                    "revoked_by": str(admin_id),
                })
            if assignment_snapshot.exists:
                transaction.update(assignment_ref, {
                    "status": "REVOKED", "token_digest": "", "qr_doc_id": "",
                    "revoked_at": now, "revoked_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                    "revoked_by": str(admin_id), "updated_at": now,
                })
            transaction.create(audit_ref, audit_data)
            return {"ok": True, "code": "REVOKED", "message": "Employee QR revoked. The old QR can no longer be used."}

        try:
            return self._transaction(operation)
        except Exception as exc:
            logging.exception("Employee QR revocation failed safely.")
            return {"ok": False, "code": "QR_REVOCATION_FAILED", "message": f"Employee QR revocation failed. ({type(exc).__name__})"}

    def register_first_device(self, employee_id: str, token: str) -> dict[str, Any]:
        """Atomically reserve one employee and one device. Never stores raw token."""
        try:
            employee_id = str(employee_id or "").strip()
            employee_key = self._employee_key(employee_id)
            token_digest = self._token_digest(token)
            employee_ref = self._employee_ref(employee_id)
            device_ref = self._device_ref(token_digest)
            registered_at = self._now()
            audit_ref = self.db.collection(self.audit_collection).document(uuid.uuid4().hex)
            audit_data = self._audit_doc(employee_id, "DEVICE_REGISTRATION", "Allowed")

            def operation(transaction):
                employee_snapshot = employee_ref.get(transaction=transaction)
                device_snapshot = device_ref.get(transaction=transaction)
                employee_data = employee_snapshot.to_dict() or {} if employee_snapshot.exists else {}
                device_data = device_snapshot.to_dict() or {} if device_snapshot.exists else {}

                if device_snapshot.exists:
                    if device_data.get("status") == "ACTIVE" and device_data.get("employee_key") == employee_key:
                        if employee_data.get("status") == "ACTIVE" and employee_data.get("token_digest") == token_digest:
                            return {"ok": True, "code": "ALREADY_REGISTERED", "message": "This device is already registered to this employee."}
                        return {"ok": False, "code": "REGISTRY_INCONSISTENT", "message": "Existing device registration is inconsistent. Contact Admin."}
                    return {"ok": False, "code": "DEVICE_IN_USE" if device_data.get("status") == "ACTIVE" else "DEVICE_REVOKED", "message": "This device token is already assigned or revoked. Generate a new registration token or contact Admin."}

                if employee_snapshot.exists and employee_data.get("status") == "ACTIVE":
                    if employee_data.get("token_digest") == token_digest:
                        # The employee document claims a binding but the reverse
                        # device index is missing. Never silently heal or trust it.
                        return {"ok": False, "code": "REGISTRY_INCONSISTENT", "message": "Existing device registration is incomplete. Contact Admin; attendance is blocked."}
                    return {"ok": False, "code": "ACCOUNT_BOUND", "message": "This account is already registered to another device. Contact Admin to reset it."}

                employee_document = {
                    "employee_id": employee_id,
                    "status": "ACTIVE",
                    "token_digest": token_digest,
                    "device_doc_id": device_ref.id,
                    "registered_at_ist": registered_at.strftime("%d-%m-%Y %I:%M:%S %p"),
                    "registered_at": registered_at,
                    "reset_at_ist": "",
                    "updated_at": registered_at,
                }
                device_document = {
                    "employee_id": employee_id,
                    "employee_key": employee_key,
                    "status": "ACTIVE",
                    "registered_at_ist": registered_at.strftime("%d-%m-%Y %I:%M:%S %p"),
                    "registered_at": registered_at,
                }
                if employee_snapshot.exists:
                    transaction.set(employee_ref, employee_document)
                else:
                    transaction.create(employee_ref, employee_document)
                transaction.create(device_ref, device_document)
                transaction.create(audit_ref, audit_data)
                return {"ok": True, "code": "REGISTERED", "message": "This browser is now registered to your employee account."}

            result = self._transaction(operation)
            if not result.get("ok"):
                self._write_blocked_audit(employee_id, "DEVICE_REGISTRATION_BLOCKED", str(result.get("code", "BLOCKED")))
            return result
        except Exception as exc:
            logging.exception("Device registration service failed; attendance remains blocked.")
            return {"ok": False, "code": "SERVICE_UNAVAILABLE", "message": f"Device registration failed safely. Attendance remains blocked. ({type(exc).__name__})"}

    def reset_employee_device(self, employee_id: str, admin_id: str, admin_role: str) -> dict[str, Any]:
        """Admin-only atomic revocation; attendance history is never touched."""
        if str(admin_role or "") not in {"Admin", "Super Admin"} or not str(admin_id or "").strip():
            raise PermissionError("Only an authenticated Admin can reset device registration.")
        employee_id = str(employee_id or "").strip()
        employee_ref = self._employee_ref(employee_id)
        now = self._now()
        audit_ref = self.db.collection(self.audit_collection).document(uuid.uuid4().hex)
        audit_data = self._audit_doc(employee_id, "ADMIN_DEVICE_RESET", "Allowed", admin_id=admin_id)

        def operation(transaction):
            employee_snapshot = employee_ref.get(transaction=transaction)
            employee_data = employee_snapshot.to_dict() or {} if employee_snapshot.exists else {}
            if str(employee_data.get("attendance_claim_status", "")).upper() == "CLAIMED":
                blocked_audit = self._audit_doc(
                    employee_id, "ADMIN_DEVICE_RESET", "Blocked",
                    admin_id=admin_id, reason="ATTENDANCE_IN_PROGRESS",
                )
                transaction.create(audit_ref, blocked_audit)
                return {
                    "ok": False,
                    "code": "ATTENDANCE_IN_PROGRESS",
                    "message": "An attendance save is currently in progress or needs verification. Check today's attendance record before resetting this device.",
                }

            device_doc_id = str(employee_data.get("device_doc_id", ""))
            device_ref = None
            device_snapshot = None
            if device_doc_id:
                device_ref = self.db.collection(self.registry_collection).document(device_doc_id)
                device_snapshot = device_ref.get(transaction=transaction)

            # All transaction reads finish before the writes below.
            if device_ref is not None and device_snapshot is not None and device_snapshot.exists:
                transaction.update(device_ref, {
                    "status": "REVOKED",
                    "revoked_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                    "revoked_by": admin_id,
                })
            reset_document = {
                "employee_id": employee_id,
                "status": "RESET",
                "token_digest": "",
                "device_doc_id": "",
                "attendance_claim_id": "",
                "attendance_claim_date": "",
                "attendance_claim_status": "",
                "reset_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                "reset_at": now,
                "reset_by": admin_id,
                "updated_at": now,
            }
            transaction.set(employee_ref, reset_document)
            transaction.create(audit_ref, audit_data)
            return {"ok": True, "code": "RESET", "message": "Old device registration revoked. Employee may register a new device."}

        try:
            return self._transaction(operation)
        except Exception as exc:
            return {"ok": False, "code": "RESET_FAILED", "message": f"Admin device reset failed. No success was confirmed. ({type(exc).__name__})"}

    def claim_daily_attendance(
        self, employee_id: str, iso_date: str, branch: str, token: str,
        qr_token: Optional[str] = None, idempotency_nonce: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomically validate the binding and reserve an employee/date attendance slot.

        The employee lock prevents an Admin reset from racing between the
        final device validation and the Google Sheets append.
        """
        try:
            employee_id = str(employee_id or "").strip()
            employee_key = self._employee_key(employee_id)
            token_digest = self._token_digest(token)
            employee_ref = self._employee_ref(employee_id)
            device_ref = self._device_ref(token_digest)
            qr_token_digest = self._digest("employee-qr-token", str(qr_token)) if qr_token else ""
            qr_token_ref = self._qr_token_ref(qr_token_digest) if qr_token_digest else None
            nonce_digest = self._digest("attendance-scan-nonce", str(idempotency_nonce)) if idempotency_nonce else ""
            claim_id = self._digest("attendance", f"{employee_key}:{iso_date}")
            claim_ref = self.db.collection(self.claims_collection).document("claim_" + claim_id)
            now = self._now()

            def operation(transaction):
                employee_snapshot = employee_ref.get(transaction=transaction)
                device_snapshot = device_ref.get(transaction=transaction)
                claim_snapshot = claim_ref.get(transaction=transaction)
                qr_snapshot = qr_token_ref.get(transaction=transaction) if qr_token_ref is not None else None
                employee_data = employee_snapshot.to_dict() or {} if employee_snapshot.exists else {}
                device_data = device_snapshot.to_dict() or {} if device_snapshot.exists else {}
                qr_data = qr_snapshot.to_dict() or {} if qr_snapshot is not None and qr_snapshot.exists else {}

                if not employee_snapshot.exists or str(employee_data.get("status", "")).upper() != "ACTIVE":
                    return {"ok": False, "code": "DEVICE_REVOKED", "message": "Device registration is not active. Contact Admin."}
                if not hmac.compare_digest(str(employee_data.get("token_digest", "")), token_digest):
                    return {"ok": False, "code": "ACCOUNT_BOUND", "message": "This account is registered to another device. Contact Admin to reset it."}
                if not device_snapshot.exists or str(device_data.get("status", "")).upper() != "ACTIVE" or device_data.get("employee_key") != employee_key:
                    return {"ok": False, "code": "DEVICE_IN_USE", "message": "Registered device ownership could not be verified. Attendance is blocked."}
                if qr_token_ref is not None:
                    if (
                        qr_snapshot is None or not qr_snapshot.exists
                        or str(qr_data.get("status", "")).upper() != "ACTIVE"
                        or not hmac.compare_digest(str(qr_data.get("token_digest", "")), qr_token_digest)
                        or _normalise_employee_id(qr_data.get("employee_id")) != _normalise_employee_id(employee_id)
                    ):
                        return {"ok": False, "code": "QR_REVOKED", "message": "Employee QR is invalid or revoked. Attendance is blocked."}
                if claim_snapshot.exists:
                    return {"ok": False, "code": "DUPLICATE", "message": "Attendance for this employee and date is already recorded or being processed."}
                if str(employee_data.get("attendance_claim_status", "")).upper() == "CLAIMED":
                    return {"ok": False, "code": "ATTENDANCE_IN_PROGRESS", "message": "Another attendance save is still being processed. Contact Admin if it does not complete."}

                transaction.create(claim_ref, {
                    "employee_id": employee_id,
                    "date": str(iso_date),
                    "branch": str(branch),
                    "scan_nonce_digest": nonce_digest,
                    "qr_attendance": bool(qr_token_ref is not None),
                    "status": "CLAIMED",
                    "claimed_at_ist": now.strftime("%d-%m-%Y %I:%M:%S %p"),
                    "claimed_at": now,
                })
                transaction.update(employee_ref, {
                    "attendance_claim_id": claim_ref.id,
                    "attendance_claim_date": str(iso_date),
                    "attendance_claim_status": "CLAIMED",
                    "updated_at": now,
                })
                return {"ok": True, "code": "CLAIMED", "message": "Daily attendance slot reserved."}

            return self._transaction(operation)
        except Exception as exc:
            return {"ok": False, "code": "SERVICE_UNAVAILABLE", "message": f"Daily attendance validation is unavailable. Attendance is blocked. ({type(exc).__name__})"}

    def mark_daily_attendance_saved(self, employee_id: str, iso_date: str) -> None:
        """Mark the claim saved and release the employee's in-flight reset lock."""
        employee_key = self._employee_key(employee_id)
        claim_id = self._digest("attendance", f"{employee_key}:{iso_date}")
        claim_ref = self.db.collection(self.claims_collection).document("claim_" + claim_id)
        employee_ref = self._employee_ref(employee_id)
        now = self._now()

        def operation(transaction):
            claim_snapshot = claim_ref.get(transaction=transaction)
            employee_snapshot = employee_ref.get(transaction=transaction)
            if not claim_snapshot.exists:
                raise RuntimeError("Daily attendance claim is missing; cannot confirm saved status.")
            employee_data = employee_snapshot.to_dict() or {} if employee_snapshot.exists else {}
            transaction.update(claim_ref, {"status": "SAVED", "saved_at": now})
            if employee_snapshot.exists and employee_data.get("attendance_claim_id") == claim_ref.id:
                transaction.update(employee_ref, {
                    "attendance_claim_id": "",
                    "attendance_claim_date": "",
                    "attendance_claim_status": "",
                    "updated_at": now,
                })
            return True

        self._transaction(operation)

    def list_recent_audit_events(self, limit: int = 50) -> list[dict[str, Any]]:
        query = (
            self.db.collection(self.audit_collection)
            .order_by("Timestamp", direction="DESCENDING")
            .limit(max(1, min(int(limit), 200)))
        )
        return [snapshot.to_dict() or {} for snapshot in query.stream()]
