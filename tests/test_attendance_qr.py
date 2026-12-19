from urllib.parse import urlsplit

from attendance_qr import QRScanRateLimiter, build_attendance_qr_url, gps_accuracy_allowed


def test_qr_url_uses_https_fragment_and_does_not_put_token_in_request_query():
    url = build_attendance_qr_url("https://selva.example/", "a" * 48)
    assert url == "https://selva.example/#attendance_qr=" + ("a" * 48)
    assert urlsplit(url).query == ""
    assert urlsplit(url).fragment.startswith("attendance_qr=")


def test_qr_url_rejects_http_and_invalid_token():
    try:
        build_attendance_qr_url("http://selva.example", "a" * 48)
        assert False, "HTTP must be rejected"
    except ValueError:
        pass
    try:
        build_attendance_qr_url("https://selva.example", "short")
        assert False, "short token must be rejected"
    except ValueError:
        pass


def test_gps_accuracy_requires_finite_positive_value_within_limit():
    assert gps_accuracy_allowed(35, 100)
    assert gps_accuracy_allowed("100", 100)
    assert not gps_accuracy_allowed(100.1, 100)
    assert not gps_accuracy_allowed(None, 100)
    assert not gps_accuracy_allowed(0, 100)
    assert not gps_accuracy_allowed(float("nan"), 100)
    assert not gps_accuracy_allowed(20, 0)


def test_process_rate_limiter_enforces_window_and_expires_old_entries():
    now = [0.0]
    limiter = QRScanRateLimiter(max_attempts=2, window_seconds=10, clock=lambda: now[0])
    assert limiter.allow("ip-1")
    assert limiter.allow("ip-1")
    assert not limiter.allow("ip-1")
    assert limiter.allow("ip-2")
    now[0] = 11.0
    assert limiter.allow("ip-1")


def test_bridge_requires_storage_key_only_for_device_token_read_and_store():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "device_token_bridge" / "index.html").read_text(encoding="utf-8")
    assert 'if ((command === "read" || command === "store") && !storageKey)' in source
    assert 'command === "read_qr_fragment"' in source
    assert 'command === "geolocation"' in source
    assert 'if (!storageKey)' not in source


def test_qr_attendance_refreshes_branch_settings_before_verification():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    assert 'branch_config, config_error = get_employee_branch_gps_config(force_refresh=True)' in source
    assert 'request_qr_geolocation(' in source
    assert 'gps_accuracy_allowed(accuracy, max_accuracy)' in source


def test_qr_bridge_reads_only_fragment_and_supports_fresh_gps_request_ids():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "device_token_bridge" / "index.html").read_text(encoding="utf-8")
    bridge = (root / "device_token_bridge.py").read_text(encoding="utf-8")
    app = (root / "app.py").read_text(encoding="utf-8")
    assert 'const marker = "#attendance_qr="' in html
    assert 'requestId === qrLocationRequestId' in html or 'qrLocationRequestId === requestId' in html
    assert 'request_id=component_key' in bridge
    assert 'st.query_params.get("attendance_qr"' not in app
    assert 'window.parent.history.replaceState' in html
    assert 'window.parent.addEventListener("hashchange", readParentQrFragment)' in html


def test_qr_attendance_route_dispatches_before_normal_login():
    from pathlib import Path
    import ast
    source = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    main_fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    body = ast.unparse(main_fn)
    qr_pos = body.index("if st.session_state.get('_qr_attendance_active'):")
    login_pos = body.index("if not st.session_state.get('logged_in'):")
    assert qr_pos < login_pos
