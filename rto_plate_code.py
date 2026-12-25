"""Secure verification-code helpers for the SELVA MOTORS RTO module.

Only HMAC fingerprints are stored in Google Sheets. The original code is never
serialized to disk, logged, or included in generated documents.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
from typing import Any

CODE_PATTERN = re.compile(r"^[A-Z]{2}[0-9]{10}$", re.ASCII)
CODE_INPUT_PATTERN = re.compile(r"^[A-Za-z]{2}[0-9]{10}$", re.ASCII)
HMAC_PATTERN = re.compile(r"^v1:[0-9a-f]{64}$", re.ASCII)
FORMAT_EXAMPLE = "IA0049527293"


class RTOHMACConfigurationError(RuntimeError):
    """Raised when the persistent application HMAC secret is missing/invalid."""


def normalize_verification_code(value: Any) -> str:
    """Uppercase ASCII letters only; deliberately do not trim or remove spaces."""
    return str(value if value is not None else "").upper()


def is_valid_verification_code(value: Any) -> bool:
    # Accept ASCII lower/uppercase only. Unicode lookalikes must not turn into
    # ASCII characters during .upper() and accidentally pass validation.
    raw = str(value if value is not None else "")
    return bool(CODE_INPUT_PATTERN.fullmatch(raw) and CODE_PATTERN.fullmatch(raw.upper()))


def is_stored_code_hmac(value: Any) -> bool:
    return bool(HMAC_PATTERN.fullmatch(str(value if value is not None else "")))


def load_hmac_secret(*, secrets_obj: Any = None, environ: Any = None) -> bytes:
    """Load a persistent 32-byte key from Streamlit secrets or environment.

    Recommended configuration is 64 hex characters from ``openssl rand -hex 32``.
    A non-hex secret is treated as UTF-8 raw key material and must be >=32 bytes.
    """
    env = os.environ if environ is None else environ
    raw: Any = env.get("RTO_PLATE_HMAC_SECRET", "")
    if not raw and secrets_obj is None:
        try:
            import streamlit as streamlit_module
            secrets_obj = streamlit_module.secrets
        except Exception:
            secrets_obj = None
    if not raw and secrets_obj is not None:
        try:
            raw = secrets_obj.get("RTO_PLATE_HMAC_SECRET", "")
        except Exception:
            raw = ""
    if not isinstance(raw, (str, bytes)):
        raise RTOHMACConfigurationError(
            "RTO verification secret is missing or invalid. Ask Admin to configure RTO_PLATE_HMAC_SECRET."
        )
    if isinstance(raw, bytes):
        key = raw
    else:
        value = raw
        if re.fullmatch(r"[0-9a-fA-F]{64}", value, re.ASCII):
            key = bytes.fromhex(value)
        else:
            key = value.encode("utf-8")
    if len(key) < 32:
        raise RTOHMACConfigurationError(
            "RTO verification secret must contain at least 32 bytes. Ask Admin to configure a secure key."
        )
    return key


def calculate_code_hmac(value: Any, key: bytes) -> str:
    raw_code = str(value if value is not None else "")
    code = normalize_verification_code(raw_code)
    if not is_valid_verification_code(raw_code):
        raise ValueError(f"Invalid verification code format. Use exactly two letters and ten digits, for example {FORMAT_EXAMPLE}.")
    if not isinstance(key, bytes) or len(key) < 32:
        raise RTOHMACConfigurationError("RTO verification secret is missing or invalid. Ask Admin to configure it.")
    digest = hmac.new(key, code.encode("ascii"), hashlib.sha256).hexdigest()
    return f"v1:{digest}"


def compare_code_hmac(value: Any, stored_hmac: Any, key: bytes) -> bool:
    """Constant-time comparison; malformed/legacy status cells never match."""
    if not is_stored_code_hmac(stored_hmac):
        return False
    try:
        candidate = calculate_code_hmac(value, key)
    except (ValueError, RTOHMACConfigurationError):
        return False
    return hmac.compare_digest(candidate, str(stored_hmac))
