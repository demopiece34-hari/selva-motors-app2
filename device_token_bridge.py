"""Small local Streamlit component bridge for a persistent browser device token.

The component has no visible UI and never prints, logs, or places the token in a
URL. The token is still browser storage, not a cryptographic hardware identity.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

_component = None


def _get_component():
    global _component
    if _component is None:
        import streamlit.components.v1 as components
        component_dir = Path(__file__).resolve().parent / "device_token_bridge"
        _component = components.declare_component(
            "selva_device_token_bridge", path=str(component_dir)
        )
    return _component


def read_browser_device_token(storage_key: str, component_key: str = "selva-device-token-read") -> Any:
    return _get_component()(
        command="read", storage_key=storage_key,
        key=component_key, default=None,
    )


def store_browser_device_token(storage_key: str, token: str, component_key: str) -> Any:
    return _get_component()(
        command="store", storage_key=storage_key, token=token,
        key=component_key, default=None,
    )


def read_attendance_qr_fragment(component_key: str = "selva-attendance-qr-fragment") -> Any:
    """Read and immediately clear an opaque QR token from the parent URL fragment.

    URL fragments are not sent in HTTP requests, keeping QR bearer tokens out of
    normal access/proxy request logs. The token is returned only to this Streamlit
    server session over the component channel.
    """
    return _get_component()(
        command="read_qr_fragment", key=component_key, default=None,
    )


def request_qr_geolocation(component_key: str) -> Any:
    """Request one fresh browser location reading for a single QR scan."""
    return _get_component()(
        command="geolocation", request_id=component_key, key=component_key,
        high_accuracy=True, maximum_age_ms=0, timeout_ms=20000, default=None,
    )
