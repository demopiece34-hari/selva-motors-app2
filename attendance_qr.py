"""Pure helpers for SELVA MOTORS fixed-QR attendance flow."""
from __future__ import annotations

from collections import defaultdict, deque
from threading import RLock
from time import monotonic
from urllib.parse import quote, urlsplit, urlunsplit
import math


def build_attendance_qr_url(base_url: str, token: str) -> str:
    """Build an HTTPS QR URL without embedding employee or device credentials."""
    parsed = urlsplit(str(base_url or "").strip())
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("ATTENDANCE_BASE_URL must be a valid HTTPS application URL.")
    if not token or len(str(token)) < 32:
        raise ValueError("A valid opaque QR token is required.")
    # Put the opaque token in the URL fragment. Browsers do not send fragments
    # in HTTP requests, so reverse-proxy/access logs do not receive the token.
    fragment = "attendance_qr=" + quote(str(token), safe="")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, fragment))


def gps_accuracy_allowed(accuracy_meters, maximum_meters: float = 100.0) -> bool:
    """Require a finite, positive browser-reported accuracy within configured max."""
    try:
        accuracy = float(accuracy_meters)
        maximum = float(maximum_meters)
    except (TypeError, ValueError):
        return False
    return math.isfinite(accuracy) and math.isfinite(maximum) and accuracy > 0 and maximum > 0 and accuracy <= maximum


class QRScanRateLimiter:
    """Small process-local invalid/scan-attempt limiter; not a distributed WAF."""
    def __init__(self, max_attempts: int = 10, window_seconds: float = 60.0, clock=monotonic):
        self.max_attempts = int(max_attempts)
        self.window_seconds = float(window_seconds)
        self.clock = clock
        self._events = defaultdict(deque)
        self._lock = RLock()

    def allow(self, source_key: str) -> bool:
        key = str(source_key or "unknown-client")[:180]
        now = float(self.clock())
        with self._lock:
            queue = self._events[key]
            while queue and now - queue[0] > self.window_seconds:
                queue.popleft()
            if len(queue) >= self.max_attempts:
                return False
            queue.append(now)
            return True

    def clear(self):
        with self._lock:
            self._events.clear()
