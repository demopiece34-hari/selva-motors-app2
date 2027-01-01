
import re
import uuid
import math
import time as time_module
import base64
import logging
import json
import inspect
import importlib
import sys
from io import BytesIO
from pathlib import Path
from typing import Any, Mapping
import threading

# Ensure local project packages are importable on Streamlit Cloud and local runs.
_APP_ROOT = str(Path(__file__).resolve().parent)
# Always prefer this repository's modules over any stale/colliding module path.
# Streamlit Cloud may keep imported modules in memory across source updates.
if _APP_ROOT in sys.path:
    sys.path.remove(_APP_ROOT)
sys.path.insert(0, _APP_ROOT)

# Reload the Job Card renderer from this deployment's project directory. This
# avoids retaining an older imported function after partial source updates.
import ui_modules.jobcard_print as _jobcard_print_module
try:
    _jobcard_print_module = importlib.reload(_jobcard_print_module)
except Exception:
    # Keep startup resilient; the compatibility dispatcher below can still
    # call an older zero-argument renderer and mount the finder separately.
    pass
show_jobcard_print = _jobcard_print_module.show_jobcard_print
from ui_modules.hero_invoice_loader import hero_loading_context
from jobcard_page_compat import invoke_jobcard_renderer
from ui_modules.invoice_ocr import (
    calculate_oil_and_spare_amounts,
    extract_invoice_text as _extract_invoice_text,
    parse_invoice as _parse_invoice_text,
)
from ui_modules.verified_bill import (
    VerifiedBillError,
    authenticated_technician,
    build_verified_bill_pdf,
    find_official_seal,
    seal_asset_sha256,
    safe_verified_bill_filename,
    VERIFIED_INVOICE_LAYOUT_VERSION,
)
from ui_modules.invoice_upload_workflow import (
    append_result_status,
    bind_uploaded_invoice,
    can_download_generated_invoice,
    can_generate_invoice,
    reset_invoice_upload_workflow,
)
from ui_modules.manual_bill_qr import (
    apply_spare_scan,
    bill_fingerprint,
    parse_spare_part_qr,
    render_manual_bill_qr_scanner,
    validate_manual_bill,
    normalize_part_number,
    decode_spare_part_qr_image,
    SpareQRValidationError,
)
from ui_modules.hero_bikes_catalog_en_th import page_hero_bikes
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import streamlit as st
import pandas as pd

from PIL import Image
import qrcode

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader, simpleSplit

try:
    import pdfplumber
except Exception:
    pdfplumber = None

try:
    import PyPDF2
except Exception:
    PyPDF2 = None

try:
    import pytesseract
except Exception:
    pytesseract = None

try:
    from streamlit_js_eval import get_geolocation
except Exception:
    get_geolocation = None


# ============================================================
# SELVA MOTORS ERP — Google Sheets write-only workflow with on-demand reports.
# No local spreadsheet or database is used for business-data storage.
# ============================================================

st.set_page_config(
    page_title="Selva Motors Google Sheet Only App",
    page_icon="🏍️",
    layout="wide"
)

APP_TITLE = "SELVA MOTORS WRITE-ONLY ERP"
VERSION_TEXT = "Google Sheets Write-Only / On-Demand Reports"

UPLOAD_DIR = Path("uploads")
PDF_DIR = Path("generated_reports")

UPLOAD_DIR.mkdir(exist_ok=True)
PDF_DIR.mkdir(exist_ok=True)


COMPANY_LAT = 10.759710
COMPANY_LON = 79.742772
ALLOWED_RADIUS_METER = 100

APP_TZ = ZoneInfo("Asia/Kolkata")

# Branch coordinates are shared, non-personal configuration. A process-level cache
# allows Admin changes to invalidate the values for all active attendance sessions.
_BRANCH_SETTINGS_CACHE_LOCK = threading.RLock()
_BRANCH_SETTINGS_CACHE = {"sheet_id": "", "cached_at": 0.0, "settings": {}, "error": ""}

# Device identity and attendance uniqueness live outside employee-readable Sheets.
_DEVICE_REGISTRY_LOCK = threading.RLock()
_DEVICE_REGISTRY_CACHE = {"project_id": "", "pepper_digest": "", "registry": None}
_ATTENDANCE_DUPLICATE_CACHE_LOCK = threading.RLock()
_ATTENDANCE_DUPLICATE_CACHE = {"sheet_id": "", "cached_at": 0.0, "records": set(), "error": ""}
_ATTENDANCE_WRITE_CAPABILITY = object()


def app_now():
    """Return current India time. Streamlit Cloud UTC issue fix."""
    return datetime.now(APP_TZ)


# ============================================================
# STYLE
# ============================================================
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;800;900&display=swap');

:root {
    --hero-dark: #070b13;
    --hero-navy: #0f172a;
    --hero-green: #22c55e;
    --hero-blue: #2563eb;
    --hero-red: #ef4444;
    --hero-gold: #f59e0b;
    --hero-card: rgba(255,255,255,.88);
    --hero-border: rgba(226,232,240,.85);
}

html, body, [class*="css"] {
    font-family: 'Inter', sans-serif;
}

.stApp {
    background:
        radial-gradient(circle at 3% 0%, rgba(34,197,94,.18), transparent 26%),
        radial-gradient(circle at 98% 3%, rgba(37,99,235,.16), transparent 28%),
        radial-gradient(circle at 70% 100%, rgba(245,158,11,.12), transparent 30%),
        linear-gradient(135deg, #f8fafc 0%, #eef2ff 48%, #f0fdf4 100%);
}

.block-container {
    padding-top: 1.05rem;
    padding-bottom: 2rem;
    max-width: 1420px;
}

[data-testid="stSidebar"] {
    background:
        linear-gradient(180deg, rgba(2,6,23,.98), rgba(15,23,42,.99) 58%, rgba(5,46,22,.98)),
        radial-gradient(circle at 50% 0%, rgba(34,197,94,.22), transparent 36%);
    border-right: 1px solid rgba(255,255,255,.08);
}

[data-testid="stSidebar"] * {
    color: #e5e7eb;
}

[data-testid="stSidebar"] .stRadio label {
    background: rgba(255,255,255,.04);
    border: 1px solid rgba(255,255,255,.07);
    border-radius: 15px;
    margin: 6px 0;
    padding: 7px 8px;
    transition: all .18s ease;
}

[data-testid="stSidebar"] .stRadio label:hover {
    background: rgba(34,197,94,.18);
    border-color: rgba(34,197,94,.38);
    transform: translateX(3px);
}

[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input,
textarea {
    border-radius: 14px !important;
    border: 1px solid #cbd5e1 !important;
}

.app-title {
    font-size: 34px;
    font-weight: 900;
    letter-spacing: -.8px;
    color: #0f172a;
    margin-bottom: 2px;
}

.subtle {
    color: #64748b;
    font-size: 14px;
    margin-bottom: 12px;
}

.login-wrap {
    min-height: 77vh;
    display:flex;
    align-items:center;
    justify-content:center;
}

.login-hero {
    max-width: 620px;
    width: 100%;
    padding: 36px;
    border-radius: 32px;
    background:
        linear-gradient(145deg, rgba(255,255,255,.94), rgba(255,255,255,.78)),
        radial-gradient(circle at 0% 0%, rgba(34,197,94,.24), transparent 40%);
    box-shadow: 0 30px 80px rgba(15,23,42,.22);
    border: 1px solid rgba(255,255,255,.8);
    backdrop-filter: blur(18px);
    position: relative;
    overflow: hidden;
}

.login-hero:before {
    content:"";
    position:absolute;
    width:210px;
    height:210px;
    border-radius:50%;
    background:rgba(34,197,94,.16);
    right:-70px;
    top:-80px;
}

.brand-row {
    display:flex;
    align-items:center;
    gap:12px;
    margin-bottom: 12px;
}

.brand-logo {
    height:58px;
    width:58px;
    border-radius:20px;
    display:grid;
    place-items:center;
    background: linear-gradient(135deg, #111827, #16a34a);
    color:white;
    font-size:28px;
    box-shadow:0 16px 30px rgba(22,163,74,.28);
}

.brand-text h1 {
    margin:0;
    font-size:31px;
    font-weight:900;
    letter-spacing:-.7px;
    color:#0f172a;
}

.brand-text p {
    margin:0;
    color:#16a34a;
    font-weight:900;
    letter-spacing:3px;
    font-size:12px;
}

.feature-strip {
    display:flex;
    flex-wrap:wrap;
    gap:8px;
    margin: 14px 0 4px 0;
}

.feature-pill {
    padding: 7px 10px;
    border-radius: 999px;
    background:#ecfdf5;
    color:#166534;
    border:1px solid #bbf7d0;
    font-weight:800;
    font-size:12px;
}

.hero-panel {
    position:relative;
    overflow:hidden;
    padding: 24px;
    border-radius: 28px;
    background:
        radial-gradient(circle at 100% 0%, rgba(34,197,94,.28), transparent 34%),
        linear-gradient(135deg, #020617 0%, #0f172a 58%, #052e16 130%);
    color: white;
    box-shadow: 0 22px 54px rgba(2,6,23,.22);
    border: 1px solid rgba(255,255,255,.10);
    margin-bottom: 20px;
}

.hero-panel:after {
    content:"🏍️";
    position:absolute;
    right:24px;
    bottom:12px;
    font-size:74px;
    opacity:.10;
}

.hero-panel h1 {
    margin: 0;
    font-size: 31px;
    font-weight: 900;
    letter-spacing: -.7px;
}

.hero-panel p {
    margin: 7px 0 0 0;
    color: #cbd5e1;
}

.status-chip {
    display: inline-flex;
    align-items:center;
    gap:6px;
    padding: 6px 11px;
    border-radius: 999px;
    font-weight: 900;
    font-size: 12px;
    background: rgba(34,197,94,.16);
    color: #bbf7d0;
    border: 1px solid rgba(187,247,208,.25);
    margin-bottom: 10px;
}

.glow-card {
    background: rgba(255,255,255,.92);
    border: 1px solid var(--hero-border);
    border-radius: 24px;
    padding: 20px;
    box-shadow: 0 17px 42px rgba(15,23,42,.09);
    transition: transform .16s ease, box-shadow .16s ease;
}

.glow-card:hover {
    transform: translateY(-2px);
    box-shadow: 0 24px 58px rgba(15,23,42,.13);
}

.metric-card {
    position: relative;
    overflow: hidden;
    min-height: 132px;
    border-radius: 26px;
    padding: 21px;
    color: white;
    background:
        radial-gradient(circle at 100% 0%, rgba(255,255,255,.18), transparent 30%),
        linear-gradient(135deg, #111827 0%, #1e293b 58%, #16a34a 145%);
    box-shadow: 0 20px 50px rgba(15,23,42,.20);
    border: 1px solid rgba(255,255,255,.13);
}

.metric-card:before {
    content: "";
    position: absolute;
    width: 135px;
    height: 135px;
    right: -46px;
    top: -48px;
    background: rgba(255,255,255,.12);
    border-radius: 999px;
}

.metric-card p {
    margin: 0;
    color: #dbeafe;
    font-size: 13px;
    font-weight: 800;
}

.metric-card h2 {
    margin: 8px 0 0 0;
    font-size: 31px;
    font-weight: 900;
    letter-spacing: -.6px;
}

.metric-card small {
    color: #bbf7d0;
    font-weight: 800;
}

.quick-card {
    padding:18px;
    border-radius:22px;
    background: linear-gradient(135deg, rgba(255,255,255,.95), rgba(240,253,244,.92));
    border:1px solid rgba(187,247,208,.7);
    box-shadow:0 14px 34px rgba(15,23,42,.08);
}

.quick-card h3 {
    margin:0;
    font-size:17px;
    color:#0f172a;
    font-weight:900;
}

.quick-card p {
    color:#64748b;
    margin:6px 0 0 0;
    font-size:13px;
}

.section-title {
    font-size: 20px;
    font-weight: 900;
    color: #0f172a;
    margin: 10px 0 11px 0;
    letter-spacing:-.2px;
}

.bill-preview {
    border-radius:26px;
    background:#fff;
    border:1px solid #e2e8f0;
    padding:22px;
    box-shadow:0 18px 44px rgba(15,23,42,.10);
    position:relative;
    overflow:hidden;
}

.bill-preview:before {
    content:"";
    height:7px;
    background:linear-gradient(90deg,#111827,#16a34a,#ef4444);
    position:absolute;
    top:0;
    left:0;
    right:0;
}

.bill-preview h2 {
    margin:8px 0 3px 0;
    font-weight:900;
    color:#0f172a;
}

.preview-grid {
    display:grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap:12px;
}

.preview-item {
    padding:13px;
    border-radius:17px;
    background:#f8fafc;
    border:1px solid #e2e8f0;
}

.preview-item b {
    display:block;
    color:#64748b;
    font-size:12px;
}

.preview-item span {
    display:block;
    color:#0f172a;
    font-weight:900;
    margin-top:4px;
}

.approve-box {
    border-radius:20px;
    background:#fff;
    padding:16px;
    border:1px solid #fee2e2;
    box-shadow:0 12px 28px rgba(239,68,68,.08);
    margin-bottom:12px;
}

.stButton>button {
    border-radius: 15px !important;
    font-weight: 900 !important;
    border: 0 !important;
    background: linear-gradient(135deg, #16a34a, #2563eb) !important;
    color: white !important;
    box-shadow: 0 12px 28px rgba(37,99,235,.19);
}

.stDownloadButton>button {
    border-radius: 15px !important;
    font-weight: 900 !important;
    border: 0 !important;
    background: linear-gradient(135deg, #0f172a, #16a34a) !important;
    color: white !important;
}

[data-testid="stDataFrame"] {
    border-radius: 20px;
    overflow: hidden;
    box-shadow: 0 11px 30px rgba(15,23,42,.08);
}

[data-testid="stMetric"] {
    background: rgba(255,255,255,.88);
    padding:16px;
    border-radius:18px;
    border:1px solid #e2e8f0;
    box-shadow:0 10px 28px rgba(15,23,42,.07);
}

hr {
    border: none;
    height: 1px;
    background: linear-gradient(90deg, transparent, #cbd5e1, transparent);
    margin: 24px 0;
}

@media (max-width: 768px) {
    .preview-grid { grid-template-columns: repeat(1, minmax(0, 1fr)); }
    .hero-panel h1 { font-size: 24px; }
    .metric-card h2 { font-size: 25px; }
}

.approve-box h3 {
    letter-spacing: -.3px;
}
.glow-card, .bill-preview, .approve-box {
    animation: softFadeIn .25s ease-in-out;
}
@keyframes softFadeIn {
    from { opacity: 0; transform: translateY(6px); }
    to { opacity: 1; transform: translateY(0); }
}


/* ===== SELVA MOTORS ULTRA DESIGN PATCH ===== */
.ultra-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
    margin-bottom: 18px;
}
.ultra-card {
    background: rgba(255,255,255,.94);
    border: 1px solid rgba(226,232,240,.95);
    border-radius: 24px;
    padding: 18px;
    box-shadow: 0 18px 42px rgba(15,23,42,.09);
    position: relative;
    overflow: hidden;
}
.ultra-card:before {
    content: "";
    position: absolute;
    width: 92px;
    height: 92px;
    right: -28px;
    top: -28px;
    background: rgba(34,197,94,.12);
    border-radius: 999px;
}
.ultra-card .label {
    color: #64748b;
    font-size: 12px;
    font-weight: 900;
    text-transform: uppercase;
    letter-spacing: .5px;
}
.ultra-card .value {
    color: #0f172a;
    font-size: 25px;
    font-weight: 900;
    margin-top: 6px;
}
.ultra-card .note {
    color: #16a34a;
    font-size: 12px;
    font-weight: 800;
    margin-top: 4px;
}
.ultra-status {
    padding: 14px;
    border-radius: 22px;
    background: linear-gradient(135deg, #0f172a, #052e16);
    color: white;
    box-shadow: 0 18px 40px rgba(15,23,42,.18);
    margin-bottom: 16px;
}
.ultra-status h3 {
    margin: 0;
    font-weight: 900;
    font-size: 18px;
}
.ultra-status p {
    margin: 6px 0 0 0;
    color: #cbd5e1;
    font-size: 13px;
}
.badge-green, .badge-red, .badge-yellow, .badge-blue {
    display: inline-block;
    padding: 6px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 900;
}
.badge-green { background:#dcfce7; color:#166534; }
.badge-red { background:#fee2e2; color:#991b1b; }
.badge-yellow { background:#fef3c7; color:#92400e; }
.badge-blue { background:#dbeafe; color:#1e40af; }
.invoice-preview-pro {
    border-radius: 28px;
    background: #ffffff;
    border: 1px solid #e2e8f0;
    box-shadow: 0 22px 55px rgba(15,23,42,.11);
    overflow: hidden;
    margin-bottom: 18px;
}
.invoice-preview-head {
    background: linear-gradient(135deg, #111827, #16a34a);
    color: #ffffff;
    padding: 18px 22px;
}
.invoice-preview-head h2 {
    margin: 0;
    font-size: 22px;
    font-weight: 900;
}
.invoice-preview-head p {
    margin: 5px 0 0 0;
    color: #dcfce7;
}
.invoice-preview-body {
    padding: 18px;
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 12px;
}
.invoice-field {
    background: #f8fafc;
    border: 1px solid #e2e8f0;
    border-radius: 18px;
    padding: 13px;
}
.invoice-field b {
    display: block;
    color: #64748b;
    font-size: 12px;
    text-transform: uppercase;
}
.invoice-field span {
    display: block;
    margin-top: 5px;
    color: #0f172a;
    font-size: 16px;
    font-weight: 900;
}
.approval-card {
    border-radius: 24px;
    background: #fff;
    border: 1px solid #e5e7eb;
    box-shadow: 0 16px 36px rgba(15,23,42,.08);
    padding: 18px;
    margin-bottom: 14px;
}
.approval-card h3 {
    margin: 0 0 6px 0;
    color: #111827;
    font-size: 18px;
    font-weight: 900;
}
.approval-card p {
    color: #475569;
    margin: 4px 0;
}
.admin-tab-note {
    background: #f8fafc;
    border-left: 5px solid #22c55e;
    padding: 12px 14px;
    border-radius: 14px;
    margin: 10px 0 16px 0;
    color: #334155;
    font-weight: 700;
}
@media (max-width: 900px) {
    .ultra-grid { grid-template-columns: repeat(1, minmax(0, 1fr)); }
    .invoice-preview-body { grid-template-columns: repeat(1, minmax(0, 1fr)); }
}


.cloud-excel-head {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
    background: linear-gradient(135deg, #f8fafc, #ecfdf5);
    border: 1px solid #bbf7d0;
    border-radius: 18px;
    padding: 14px;
    margin: 10px 0 16px 0;
    color: #0f172a;
    box-shadow: 0 10px 25px rgba(15,23,42,.06);
}
.cloud-excel-head div {
    background: white;
    border-radius: 14px;
    padding: 10px;
    border: 1px solid #e2e8f0;
}
[data-testid="stTabs"] button {
    font-weight: 900;
}
@media (max-width: 900px) {
    .cloud-excel-head {
        grid-template-columns: repeat(1, minmax(0, 1fr));
    }
}


/* ===== SELVA MOTORS PREMIUM DESIGN V2 ===== */
.stApp {
    background:
        radial-gradient(circle at 2% 2%, rgba(34,197,94,.17), transparent 28%),
        radial-gradient(circle at 98% 0%, rgba(239,68,68,.10), transparent 25%),
        linear-gradient(135deg, #f8fafc 0%, #eef2ff 45%, #f0fdf4 100%);
}
.block-container {
    padding-top: 1rem;
    max-width: 1450px;
}
[data-testid="stSidebar"] {
    background:
        radial-gradient(circle at 50% 0%, rgba(34,197,94,.20), transparent 35%),
        linear-gradient(180deg, #020617, #0f172a 60%, #052e16);
    border-right: 1px solid rgba(255,255,255,.08);
}
[data-testid="stSidebar"] * {
    color: #e5e7eb;
}
[data-testid="stSidebar"] .stRadio label {
    border-radius: 16px;
    margin: 6px 0;
    padding: 8px;
    background: rgba(255,255,255,.045);
    border: 1px solid rgba(255,255,255,.08);
}
[data-testid="stSidebar"] .stRadio label:hover {
    background: rgba(34,197,94,.18);
    border-color: rgba(34,197,94,.42);
}
.hero-panel {
    border-radius: 30px !important;
    box-shadow: 0 24px 60px rgba(15,23,42,.22) !important;
}
.premium-title-card {
    padding: 20px;
    border-radius: 26px;
    background: linear-gradient(135deg, #111827, #052e16);
    color: white;
    box-shadow: 0 20px 45px rgba(15,23,42,.20);
    margin-bottom: 18px;
}
.premium-title-card h2 {
    margin: 0;
    font-size: 24px;
    font-weight: 900;
}
.premium-title-card p {
    margin: 7px 0 0 0;
    color: #cbd5e1;
    font-size: 13px;
}
.erp-card-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 14px;
    margin: 15px 0 20px 0;
}
.erp-card {
    background: rgba(255,255,255,.95);
    border: 1px solid rgba(226,232,240,.95);
    border-radius: 24px;
    padding: 18px;
    box-shadow: 0 16px 38px rgba(15,23,42,.08);
    position: relative;
    overflow: hidden;
}
.erp-card:after {
    content: "";
    position: absolute;
    height: 90px;
    width: 90px;
    right: -34px;
    top: -34px;
    border-radius: 999px;
    background: rgba(34,197,94,.13);
}
.erp-card small {
    color: #64748b;
    font-size: 12px;
    font-weight: 900;
    text-transform: uppercase;
}
.erp-card h3 {
    color: #0f172a;
    font-size: 25px;
    font-weight: 900;
    margin: 7px 0 0 0;
}
.erp-card span {
    color: #16a34a;
    font-size: 12px;
    font-weight: 800;
}
.professional-panel {
    background: rgba(255,255,255,.94);
    border: 1px solid #e2e8f0;
    border-radius: 24px;
    padding: 18px;
    box-shadow: 0 14px 34px rgba(15,23,42,.08);
    margin: 12px 0 18px 0;
}
.professional-panel h3 {
    margin: 0 0 8px 0;
    font-size: 18px;
    font-weight: 900;
    color: #0f172a;
}
.status-row {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
    margin: 10px 0;
}
.status-pill {
    padding: 7px 11px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 900;
}
.status-ok { background:#dcfce7; color:#166534; }
.status-warn { background:#fef3c7; color:#92400e; }
.status-danger { background:#fee2e2; color:#991b1b; }
.status-info { background:#dbeafe; color:#1e40af; }
.cloud-excel-head {
    background: linear-gradient(135deg, #ffffff, #ecfdf5) !important;
    border: 1px solid #bbf7d0 !important;
    box-shadow: 0 18px 44px rgba(15,23,42,.09) !important;
}
.stButton > button {
    border-radius: 15px !important;
    font-weight: 900 !important;
    min-height: 42px;
}
.stDownloadButton > button {
    border-radius: 15px !important;
    font-weight: 900 !important;
}
[data-testid="stDataFrame"] {
    border-radius: 20px;
    overflow: hidden;
    box-shadow: 0 12px 32px rgba(15,23,42,.08);
}
[data-testid="stTabs"] button {
    font-weight: 900 !important;
    border-radius: 12px 12px 0 0 !important;
}
@media (max-width: 900px) {
    .erp-card-grid { grid-template-columns: repeat(1, minmax(0, 1fr)); }
}


/* ===== SELVA MOTORS PRO ERP UI V3 ===== */
.pro-alert-bar {
    display:grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap:12px;
    margin: 10px 0 18px 0;
}
.pro-alert {
    padding:14px;
    border-radius:20px;
    background: rgba(255,255,255,.95);
    border: 1px solid #e2e8f0;
    box-shadow: 0 14px 34px rgba(15,23,42,.08);
}
.pro-alert b { color:#0f172a; display:block; font-size:15px; }
.pro-alert span { color:#64748b; font-size:12px; font-weight:800; }
.quick-action-grid {
    display:grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap:14px;
    margin:16px 0;
}
.quick-action {
    background: linear-gradient(135deg, #ffffff, #f0fdf4);
    border: 1px solid #bbf7d0;
    border-radius: 24px;
    padding: 18px;
    box-shadow: 0 16px 38px rgba(15,23,42,.08);
}
.quick-action h3 {
    margin:0;
    font-size:18px;
    font-weight:900;
    color:#0f172a;
}
.quick-action p {
    margin:7px 0 0 0;
    color:#64748b;
    font-size:13px;
    font-weight:700;
}
.stepper {
    display:flex;
    gap:8px;
    flex-wrap:wrap;
    margin: 12px 0 18px 0;
}
.step {
    padding:9px 12px;
    border-radius:999px;
    background:#e2e8f0;
    color:#334155;
    font-size:12px;
    font-weight:900;
}
.step.active { background:#dcfce7; color:#166534; }
.step.warn { background:#fef3c7; color:#92400e; }
.timeline {
    display:flex;
    gap:8px;
    flex-wrap:wrap;
    margin: 10px 0;
}
.timeline span {
    padding:8px 11px;
    border-radius:999px;
    background:#dbeafe;
    color:#1e40af;
    font-size:12px;
    font-weight:900;
}
.theme-note {
    padding: 14px;
    border-radius: 20px;
    background: linear-gradient(135deg, #020617, #052e16);
    color: white;
    margin-bottom: 14px;
    box-shadow: 0 16px 36px rgba(15,23,42,.18);
}
.print-card {
    background: white;
    border: 1px solid #e2e8f0;
    border-radius: 24px;
    padding: 16px;
    box-shadow: 0 14px 32px rgba(15,23,42,.08);
    margin: 12px 0;
}
@media (max-width: 900px) {
    .pro-alert-bar, .quick-action-grid {
        grid-template-columns: repeat(1, minmax(0, 1fr));
    }
}


.gps-refresh-card {
    background: rgba(255,255,255,.96);
    border: 1px solid #dbeafe;
    border-radius: 18px;
    padding: 14px;
    box-shadow: 0 10px 24px rgba(15,23,42,.08);
    animation: gpsPulse 1.4s infinite;
    margin: 12px 0;
}
@keyframes gpsPulse {
    0% { transform: scale(1); box-shadow: 0 10px 24px rgba(15,23,42,.08); }
    50% { transform: scale(1.01); box-shadow: 0 16px 34px rgba(37,99,235,.15); }
    100% { transform: scale(1); box-shadow: 0 10px 24px rgba(15,23,42,.08); }
}


.service-type-panel {
    background: rgba(255,255,255,.94);
    border: 1px solid #bbf7d0;
    border-radius: 18px;
    padding: 14px;
    margin: 10px 0 14px 0;
    box-shadow: 0 12px 28px rgba(15,23,42,.07);
}
.service-type-panel b {
    color: #0f172a;
}


/* ============================================================
   HERO PROFESSIONAL PORTAL DESIGN PATCH - DESIGN ONLY
   Red / Black / White premium showroom style
   ============================================================ */
:root {
    --hero-red-main: #e31837;
    --hero-red-dark: #b00020;
    --hero-black: #070707;
    --hero-charcoal: #111827;
    --hero-soft: #fff5f5;
    --hero-border-red: rgba(227,24,55,.22);
}
.stApp {
    background:
        radial-gradient(circle at 6% 2%, rgba(227,24,55,.16), transparent 26%),
        radial-gradient(circle at 95% 4%, rgba(0,0,0,.13), transparent 25%),
        linear-gradient(135deg, #fff7f7 0%, #ffffff 45%, #f8fafc 100%) !important;
}
.block-container {
    padding-top: 1rem !important;
    max-width: 1480px !important;
}
[data-testid="stSidebar"] {
    background:
        radial-gradient(circle at 50% 0%, rgba(227,24,55,.30), transparent 35%),
        linear-gradient(180deg, #050505 0%, #111111 52%, #3a0009 130%) !important;
    border-right: 1px solid rgba(227,24,55,.22) !important;
    box-shadow: 18px 0 45px rgba(0,0,0,.10);
}
[data-testid="stSidebar"] * {
    color: #ffffff !important;
}
[data-testid="stSidebar"] .stRadio label {
    background: rgba(255,255,255,.055) !important;
    border: 1px solid rgba(255,255,255,.10) !important;
    border-radius: 16px !important;
    margin: 7px 0 !important;
    padding: 9px 9px !important;
    transition: all .18s ease !important;
}
[data-testid="stSidebar"] .stRadio label:hover {
    background: rgba(227,24,55,.25) !important;
    border-color: rgba(227,24,55,.56) !important;
    transform: translateX(4px);
    box-shadow: 0 12px 26px rgba(227,24,55,.13);
}
.hero-panel {
    background:
        radial-gradient(circle at 96% 2%, rgba(227,24,55,.36), transparent 35%),
        linear-gradient(135deg, #050505 0%, #111827 55%, #7f0016 145%) !important;
    color: #fff !important;
    border-radius: 32px !important;
    border: 1px solid rgba(227,24,55,.26) !important;
    box-shadow: 0 26px 70px rgba(17,24,39,.22), 0 0 0 1px rgba(255,255,255,.05) inset !important;
}
.hero-panel h1 {
    font-size: 33px !important;
    letter-spacing: -1px !important;
}
.status-chip {
    background: rgba(227,24,55,.18) !important;
    color: #fecdd3 !important;
    border: 1px solid rgba(248,113,113,.28) !important;
}
.login-wrap {
    min-height: 78vh !important;
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
}
.login-hero {
    max-width: 560px !important;
    padding: 34px !important;
    border-radius: 34px !important;
    background:
        radial-gradient(circle at 0% 0%, rgba(227,24,55,.20), transparent 42%),
        linear-gradient(145deg, rgba(255,255,255,.98), rgba(255,245,245,.92)) !important;
    border: 1px solid rgba(227,24,55,.18) !important;
    box-shadow: 0 34px 95px rgba(17,24,39,.22), 0 0 70px rgba(227,24,55,.12) !important;
    backdrop-filter: blur(18px);
}
.login-hero:before {
    background: rgba(227,24,55,.14) !important;
}
.feature-pill {
    background: #fff1f2 !important;
    color: #be123c !important;
    border: 1px solid #fecdd3 !important;
}
.metric-card {
    background:
        radial-gradient(circle at 100% 0%, rgba(255,255,255,.18), transparent 30%),
        linear-gradient(135deg, #060606 0%, #111827 58%, #e31837 145%) !important;
    box-shadow: 0 20px 50px rgba(227,24,55,.15) !important;
    border: 1px solid rgba(227,24,55,.18) !important;
}
.glow-card, .quick-card, .bill-preview, .approval-card, .professional-panel,
.erp-card, .ultra-card, .cloud-excel-head {
    border: 1px solid rgba(227,24,55,.12) !important;
    box-shadow: 0 18px 45px rgba(17,24,39,.08), 0 0 36px rgba(227,24,55,.045) !important;
}
.quick-card {
    background: linear-gradient(135deg, #ffffff, #fff1f2) !important;
    border-color: rgba(227,24,55,.16) !important;
}
.stButton>button {
    background: linear-gradient(135deg, #e31837, #111827) !important;
    color: white !important;
    border-radius: 16px !important;
    font-weight: 900 !important;
    box-shadow: 0 14px 32px rgba(227,24,55,.20) !important;
    border: 1px solid rgba(255,255,255,.10) !important;
}
.stButton>button:hover {
    filter: brightness(1.06);
    transform: translateY(-1px);
}
.stDownloadButton>button {
    background: linear-gradient(135deg, #111827, #e31837) !important;
    color: white !important;
    border-radius: 16px !important;
    font-weight: 900 !important;
    box-shadow: 0 14px 32px rgba(227,24,55,.18) !important;
}
[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input,
textarea,
.stSelectbox div[data-baseweb="select"] > div {
    border-radius: 16px !important;
    border: 1px solid rgba(227,24,55,.22) !important;
    box-shadow: 0 8px 22px rgba(17,24,39,.04) !important;
}
[data-testid="stMetric"] {
    background: rgba(255,255,255,.95) !important;
    border: 1px solid rgba(227,24,55,.13) !important;
    border-radius: 20px !important;
    box-shadow: 0 14px 32px rgba(17,24,39,.07) !important;
}
[data-testid="stDataFrame"] {
    border-radius: 22px !important;
    overflow: hidden !important;
    box-shadow: 0 16px 38px rgba(17,24,39,.09) !important;
    border: 1px solid rgba(227,24,55,.10) !important;
}
.invoice-preview-pro,
.bill-preview {
    border-top: 6px solid var(--hero-red-main) !important;
}
.invoice-preview-head {
    background: linear-gradient(135deg, #060606, #e31837) !important;
}
.admin-tab-note {
    border-left: 5px solid var(--hero-red-main) !important;
    background: #fff7f7 !important;
}
.hero-login-logo-img {
    max-width: 185px;
    width: 100%;
    display: block;
    margin: 0 auto 18px auto;
    filter: drop-shadow(0 14px 24px rgba(227,24,55,.20));
}
.hero-connect-title {
    font-size: 42px;
    line-height: 1;
    text-align: center;
    font-weight: 800;
    color: #2f3542;
    margin: 8px 0 22px 0;
    letter-spacing: -1px;
}
.hero-login-panel {
    background: rgba(255,255,255,.92);
    border: 1px solid rgba(227,24,55,.14);
    border-radius: 28px;
    padding: 28px;
    box-shadow: 0 22px 58px rgba(17,24,39,.13), 0 0 55px rgba(227,24,55,.08);
}
.hero-login-note {
    text-align: center;
    color: #6b7280;
    font-size: 12px;
    margin-top: 12px;
}
@media (max-width: 768px) {
    .hero-connect-title { font-size: 34px; }
    .login-hero { padding: 24px !important; border-radius: 28px !important; }
    .hero-panel h1 { font-size: 25px !important; }
}


/* ============================================================
   SELVA MOTORS OPTIMAL V4 PATCH
   Added: 1 Speed UI, 3 OCR UX, 4 PDF logo support, 5 Role UI,
   6 Mobile view, 7 Admin filters, 8 Sync status, 9 Duplicate UX, 10 Login UX
   ============================================================ */
.optimal-v4-note {
    background: linear-gradient(135deg, #fff, #fff1f2);
    border: 1px solid rgba(227,24,55,.16);
    border-radius: 18px;
    padding: 13px 15px;
    box-shadow: 0 12px 28px rgba(17,24,39,.06);
    margin: 10px 0 14px 0;
    color: #374151;
    font-size: 13px;
}
.optimal-v4-note b {
    color: #111827;
}
.mobile-action-card {
    background: #ffffff;
    border: 1px solid rgba(227,24,55,.14);
    border-radius: 20px;
    padding: 16px;
    box-shadow: 0 12px 30px rgba(17,24,39,.08);
    margin-bottom: 10px;
}
.mobile-action-card h3 {
    margin: 0;
    font-size: 16px;
    font-weight: 900;
    color: #111827;
}
.mobile-action-card p {
    color: #6b7280;
    margin: 5px 0 0 0;
    font-size: 13px;
}
.sync-status-box {
    border-radius: 20px;
    padding: 14px;
    border: 1px solid rgba(37,99,235,.18);
    background: linear-gradient(135deg, #eff6ff, #fff);
    box-shadow: 0 12px 28px rgba(17,24,39,.06);
    margin: 10px 0 16px 0;
}
.duplicate-compare-box {
    border-radius: 20px;
    padding: 14px;
    border: 1px solid rgba(245,158,11,.25);
    background: linear-gradient(135deg, #fffbeb, #fff);
    box-shadow: 0 12px 28px rgba(17,24,39,.06);
    margin: 10px 0 16px 0;
}
@media (max-width: 768px) {
    .block-container {
        padding-left: .75rem !important;
        padding-right: .75rem !important;
    }
    .hero-panel {
        padding: 18px !important;
        border-radius: 24px !important;
    }
    .hero-panel h1 {
        font-size: 23px !important;
    }
    .metric-card, .glow-card, .quick-card, .bill-preview, .approval-card {
        border-radius: 18px !important;
        padding: 14px !important;
    }
    [data-testid="stHorizontalBlock"] {
        gap: .55rem !important;
    }
    .stButton>button, .stDownloadButton>button {
        width: 100% !important;
        min-height: 44px !important;
    }
    [data-testid="stDataFrame"] {
        font-size: 12px !important;
    }
}


/* ===== SELVA MOTORS EXTREME REPORT CENTER UI ===== */
.report-center-wrap {
    background: radial-gradient(circle at 0% 0%, rgba(227,24,55,.12), transparent 34%),
                linear-gradient(135deg, rgba(255,255,255,.96), rgba(255,241,242,.82));
    border: 1px solid rgba(227,24,55,.15);
    border-radius: 28px;
    padding: 18px;
    box-shadow: 0 20px 55px rgba(17,24,39,.10), 0 0 44px rgba(227,24,55,.05);
    margin-bottom: 18px;
}
.report-center-wrap h2 { margin:0; font-size:24px; font-weight:900; color:#111827; }
.report-center-wrap p { margin:7px 0 0 0; color:#64748b; font-size:13px; font-weight:700; }
.report-badge-row { display:flex; gap:8px; flex-wrap:wrap; margin-top:12px; }
.report-badge { background:#fff1f2; color:#be123c; border:1px solid #fecdd3; border-radius:999px; padding:7px 11px; font-size:12px; font-weight:900; }
.report-control-panel { background:#fff; border:1px solid rgba(226,232,240,.98); border-radius:24px; padding:18px; box-shadow:0 16px 38px rgba(17,24,39,.08); margin:12px 0 18px 0; }
.report-control-panel h3 { margin:0 0 8px 0; font-size:18px; font-weight:900; color:#111827; }
.report-summary-grid { display:grid; grid-template-columns:repeat(4, minmax(0,1fr)); gap:12px; margin:12px 0 18px 0; }
.report-summary-card { background:linear-gradient(135deg,#fff,#fff7f7); border:1px solid rgba(227,24,55,.12); border-radius:20px; padding:14px; box-shadow:0 12px 28px rgba(17,24,39,.07); }
.report-summary-card small { display:block; color:#64748b; font-size:11px; font-weight:900; text-transform:uppercase; }
.report-summary-card b { display:block; margin-top:5px; color:#111827; font-size:22px; font-weight:900; }
.report-summary-card span { color:#e31837; font-size:12px; font-weight:800; }
@media (max-width:900px){ .report-summary-grid{grid-template-columns:repeat(1,minmax(0,1fr));} .report-center-wrap{border-radius:22px;padding:14px;} }


/* ============================================================
   SELVA MOTORS HERO MOVING ANIMATION PATCH
   CSS only - app logic not affected
   ============================================================ */

.hero-login-logo-img {
    animation: heroLogoFloat 3.2s ease-in-out infinite;
    transform-origin: center;
}

@keyframes heroLogoFloat {
    0% { transform: translateY(0px) scale(1); filter: drop-shadow(0 12px 20px rgba(227,24,55,.18)); }
    50% { transform: translateY(-9px) scale(1.045); filter: drop-shadow(0 20px 34px rgba(227,24,55,.36)); }
    100% { transform: translateY(0px) scale(1); filter: drop-shadow(0 12px 20px rgba(227,24,55,.18)); }
}

.login-hero {
    position: relative;
    overflow: hidden;
}

.login-hero::after {
    content: "";
    position: absolute;
    width: 230px;
    height: 230px;
    border-radius: 999px;
    background: radial-gradient(circle, rgba(227,24,55,.22), transparent 66%);
    top: -80px;
    right: -80px;
    z-index: 0;
    animation: heroRedGlowMove 4.4s ease-in-out infinite;
}

.login-hero::before {
    content: "";
    position: absolute;
    width: 260px;
    height: 260px;
    border-radius: 999px;
    background: radial-gradient(circle, rgba(17,24,39,.12), transparent 70%);
    bottom: -105px;
    left: -105px;
    z-index: 0;
    animation: heroDarkGlowMove 5.2s ease-in-out infinite;
}

.login-hero > * {
    position: relative;
    z-index: 1;
}

@keyframes heroRedGlowMove {
    0% { transform: translate(0,0) scale(1); opacity: .55; }
    50% { transform: translate(-34px, 42px) scale(1.25); opacity: .86; }
    100% { transform: translate(0,0) scale(1); opacity: .55; }
}

@keyframes heroDarkGlowMove {
    0% { transform: translate(0,0) scale(1); opacity: .40; }
    50% { transform: translate(38px,-34px) scale(1.18); opacity: .70; }
    100% { transform: translate(0,0) scale(1); opacity: .40; }
}

.hero-connect-title {
    animation: heroTitleSlide 650ms ease-out both;
}

@keyframes heroTitleSlide {
    from { opacity: 0; transform: translateY(12px) scale(.98); }
    to { opacity: 1; transform: translateY(0) scale(1); }
}

[data-testid="stSidebar"] img {
    animation: sidebarLogoFloat 3.8s ease-in-out infinite;
}

@keyframes sidebarLogoFloat {
    0% { transform: translateY(0px); }
    50% { transform: translateY(-5px); }
    100% { transform: translateY(0px); }
}

.stApp::before {
    content: "";
    position: fixed;
    width: 420px;
    height: 420px;
    top: -180px;
    right: -180px;
    border-radius: 999px;
    background: radial-gradient(circle, rgba(227,24,55,.13), transparent 70%);
    z-index: 0;
    pointer-events: none;
    animation: appRedAura 7s ease-in-out infinite;
}

@keyframes appRedAura {
    0% { transform: translate(0,0) scale(1); opacity: .50; }
    50% { transform: translate(-80px,70px) scale(1.18); opacity: .84; }
    100% { transform: translate(0,0) scale(1); opacity: .50; }
}

.hero-panel {
    position: relative;
    overflow: hidden;
}

.hero-panel::before {
    content: "";
    position: absolute;
    top: 0;
    left: -120%;
    width: 55%;
    height: 100%;
    background: linear-gradient(110deg, transparent, rgba(255,255,255,.16), transparent);
    animation: heroPanelShine 5.8s ease-in-out infinite;
}

@keyframes heroPanelShine {
    0% { left: -120%; }
    45% { left: 130%; }
    100% { left: 130%; }
}

.stButton > button,
.stDownloadButton > button {
    transition: transform .18s ease, box-shadow .18s ease, filter .18s ease !important;
    animation: heroButtonSoftGlow 3.3s ease-in-out infinite;
}

.stButton > button:hover,
.stDownloadButton > button:hover {
    transform: translateY(-2px) scale(1.01) !important;
    filter: brightness(1.06) !important;
}

@keyframes heroButtonSoftGlow {
    0% { box-shadow: 0 10px 24px rgba(227,24,55,.16); }
    50% { box-shadow: 0 16px 38px rgba(227,24,55,.32); }
    100% { box-shadow: 0 10px 24px rgba(227,24,55,.16); }
}

.metric-card,
.quick-card,
.glow-card,
.erp-card,
.ultra-card,
.report-summary-card,
.report-control-panel,
.invoice-preview-pro,
.bill-preview,
.approval-card,
.professional-panel {
    transition: transform .22s ease, box-shadow .22s ease, border-color .22s ease !important;
}

.metric-card:hover,
.quick-card:hover,
.glow-card:hover,
.erp-card:hover,
.ultra-card:hover,
.report-summary-card:hover,
.report-control-panel:hover,
.invoice-preview-pro:hover,
.bill-preview:hover,
.approval-card:hover,
.professional-panel:hover {
    transform: translateY(-5px) scale(1.006);
    box-shadow: 0 24px 58px rgba(17,24,39,.13), 0 0 44px rgba(227,24,55,.10) !important;
    border-color: rgba(227,24,55,.28) !important;
}

.report-badge,
.feature-pill,
.status-chip {
    animation: badgeSoftPulse 3.6s ease-in-out infinite;
}

@keyframes badgeSoftPulse {
    0% { box-shadow: 0 0 0 rgba(227,24,55,0); }
    50% { box-shadow: 0 0 18px rgba(227,24,55,.16); }
    100% { box-shadow: 0 0 0 rgba(227,24,55,0); }
}

.hero-panel::after {
    animation: bikeGhostMove 4.6s ease-in-out infinite !important;
}

@keyframes bikeGhostMove {
    0% { transform: translateX(0) scale(1); opacity: .08; }
    50% { transform: translateX(-18px) scale(1.04); opacity: .15; }
    100% { transform: translateX(0) scale(1); opacity: .08; }
}

[data-testid="stDataFrame"] {
    animation: tableFadeIn .32s ease-out both;
}

@keyframes tableFadeIn {
    from { opacity: 0; transform: translateY(8px); }
    to { opacity: 1; transform: translateY(0); }
}

@media (prefers-reduced-motion: reduce) {
    .hero-login-logo-img,
    .login-hero::after,
    .login-hero::before,
    .hero-connect-title,
    [data-testid="stSidebar"] img,
    .stApp::before,
    .hero-panel::before,
    .stButton > button,
    .stDownloadButton > button,
    .report-badge,
    .feature-pill,
    .status-chip,
    .hero-panel::after,
    [data-testid="stDataFrame"] {
        animation: none !important;
    }
}


/* ============================================================
   HERO LOGIN PREMIUM CORNER LIGHT / CROP DESIGN PATCH
   CSS only - app logic not affected
   ============================================================ */

/* Main login card: premium glass + corner lights */
.login-hero {
    max-width: 590px !important;
    padding: 36px !important;
    border-radius: 36px !important;
    background:
        radial-gradient(circle at 0% 0%, rgba(227,24,55,.24), transparent 38%),
        radial-gradient(circle at 100% 0%, rgba(255,255,255,.90), transparent 34%),
        linear-gradient(145deg, rgba(255,255,255,.98), rgba(255,241,242,.92)) !important;
    border: 1px solid rgba(227,24,55,.22) !important;
    box-shadow:
        0 38px 100px rgba(17,24,39,.24),
        0 0 80px rgba(227,24,55,.13),
        inset 0 1px 0 rgba(255,255,255,.70) !important;
}

/* Top-right corner crop light */
.login-hero .hero-login-panel {
    position: relative;
    overflow: hidden;
    border-radius: 32px !important;
    background:
        radial-gradient(circle at 92% 8%, rgba(227,24,55,.17), transparent 28%),
        linear-gradient(145deg, rgba(255,255,255,.96), rgba(255,248,248,.91)) !important;
    border: 1px solid rgba(227,24,55,.16) !important;
    box-shadow:
        0 25px 65px rgba(17,24,39,.14),
        inset 0 1px 0 rgba(255,255,255,.82) !important;
}

/* Decorative red cropped corner */
.hero-login-panel::before {
    content: "";
    position: absolute;
    width: 170px;
    height: 170px;
    top: -82px;
    right: -82px;
    border-radius: 42px;
    background:
        linear-gradient(135deg, rgba(227,24,55,.95), rgba(127,0,22,.88));
    transform: rotate(18deg);
    box-shadow: 0 22px 55px rgba(227,24,55,.25);
    animation: cornerCropPulse 4.5s ease-in-out infinite;
    z-index: 0;
}

/* White glass shine from corner */
.hero-login-panel::after {
    content: "";
    position: absolute;
    width: 160px;
    height: 360px;
    top: -115px;
    right: 38px;
    background: linear-gradient(105deg, transparent, rgba(255,255,255,.45), transparent);
    transform: rotate(28deg);
    animation: cornerLightSweep 4.8s ease-in-out infinite;
    z-index: 0;
}

@keyframes cornerCropPulse {
    0% { transform: rotate(18deg) scale(1); opacity: .72; }
    50% { transform: rotate(24deg) scale(1.10); opacity: .92; }
    100% { transform: rotate(18deg) scale(1); opacity: .72; }
}

@keyframes cornerLightSweep {
    0% { transform: translateX(140px) rotate(28deg); opacity: 0; }
    35% { opacity: .55; }
    60% { transform: translateX(-310px) rotate(28deg); opacity: .18; }
    100% { transform: translateX(-310px) rotate(28deg); opacity: 0; }
}

/* Logo becomes premium crop badge */
.hero-login-logo-img {
    position: relative;
    z-index: 2;
    max-width: 205px !important;
    padding: 14px 18px;
    border-radius: 24px;
    background: rgba(255,255,255,.95);
    border: 1px solid rgba(227,24,55,.15);
    box-shadow:
        0 18px 42px rgba(227,24,55,.20),
        0 0 0 7px rgba(255,241,242,.80),
        inset 0 1px 0 rgba(255,255,255,.85);
    animation: premiumLogoFloat 3.6s ease-in-out infinite !important;
}

/* Crop-like half shadow around logo */
.hero-login-logo-img::selection {
    background: transparent;
}

@keyframes premiumLogoFloat {
    0% {
        transform: translateY(0px) scale(1);
        filter: drop-shadow(0 12px 20px rgba(227,24,55,.18));
    }
    50% {
        transform: translateY(-10px) scale(1.055);
        filter: drop-shadow(0 24px 40px rgba(227,24,55,.34));
    }
    100% {
        transform: translateY(0px) scale(1);
        filter: drop-shadow(0 12px 20px rgba(227,24,55,.18));
    }
}

/* Login title premium */
.hero-connect-title {
    position: relative;
    z-index: 2;
    font-size: 44px !important;
    font-weight: 900 !important;
    color: #111827 !important;
    letter-spacing: -1.2px;
    text-shadow: 0 12px 28px rgba(17,24,39,.10);
}

.hero-connect-title::after {
    content: "";
    display: block;
    width: 86px;
    height: 4px;
    border-radius: 999px;
    margin: 14px auto 0 auto;
    background: linear-gradient(90deg, transparent, #e31837, transparent);
    animation: titleLineGlow 2.8s ease-in-out infinite;
}

@keyframes titleLineGlow {
    0% { width: 60px; opacity: .45; }
    50% { width: 108px; opacity: 1; }
    100% { width: 60px; opacity: .45; }
}

/* Feature pills over light corner */
.hero-login-panel .feature-strip {
    position: relative;
    z-index: 2;
}

.hero-login-panel .feature-pill {
    background: rgba(255,255,255,.88) !important;
    backdrop-filter: blur(10px);
    border: 1px solid rgba(227,24,55,.20) !important;
    color: #be123c !important;
    box-shadow: 0 10px 28px rgba(227,24,55,.08);
}

/* Login inputs premium focus */
[data-testid="stTextInput"] input:focus {
    border-color: rgba(227,24,55,.55) !important;
    box-shadow:
        0 0 0 4px rgba(227,24,55,.10),
        0 14px 30px rgba(17,24,39,.06) !important;
}

/* Animated login button stronger */
.stButton > button[kind="primary"],
.stButton > button {
    position: relative;
    overflow: hidden;
}

.stButton > button::before {
    content: "";
    position: absolute;
    inset: 0;
    left: -120%;
    width: 70%;
    background: linear-gradient(110deg, transparent, rgba(255,255,255,.28), transparent);
    animation: buttonShineMove 4s ease-in-out infinite;
}

@keyframes buttonShineMove {
    0% { left: -120%; }
    45% { left: 130%; }
    100% { left: 130%; }
}

/* Login note style */
.hero-login-note {
    padding: 9px 12px;
    border-radius: 999px;
    background: rgba(255,255,255,.76);
    border: 1px solid rgba(227,24,55,.10);
    box-shadow: 0 10px 24px rgba(17,24,39,.05);
}

/* Mobile login adjustments */
@media (max-width: 768px) {
    .login-hero {
        padding: 22px !important;
        border-radius: 28px !important;
    }
    .hero-login-panel {
        padding: 22px !important;
        border-radius: 24px !important;
    }
    .hero-login-logo-img {
        max-width: 175px !important;
        padding: 11px 14px;
    }
    .hero-connect-title {
        font-size: 35px !important;
    }
    .hero-login-panel::before {
        width: 135px;
        height: 135px;
        top: -72px;
        right: -72px;
    }
}


.hero-login-status-badge {
    position: relative;
    z-index: 2;
    text-align: center;
    margin: -8px auto 18px auto;
    display: table;
    padding: 7px 13px;
    border-radius: 999px;
    background: linear-gradient(135deg, #111827, #e31837);
    color: #fff;
    font-size: 11px;
    font-weight: 900;
    letter-spacing: .8px;
    box-shadow: 0 14px 30px rgba(227,24,55,.18);
    animation: badgeSlideIn 700ms ease-out both;
}
@keyframes badgeSlideIn {
    from { opacity: 0; transform: translateY(8px) scale(.96); }
    to { opacity: 1; transform: translateY(0) scale(1); }
}


/* ============================================================
   ATTENDANCE MAP + KM DISTANCE PATCH
   CSS only + Attendance UI enhancement
   ============================================================ */
.att-map-card {
    background:
        radial-gradient(circle at 100% 0%, rgba(34,197,94,.16), transparent 32%),
        linear-gradient(135deg, #ffffff, #f0fdf4);
    border: 1px solid rgba(34,197,94,.25);
    border-radius: 24px;
    padding: 18px;
    box-shadow: 0 18px 44px rgba(15,23,42,.09);
    margin: 14px 0 18px 0;
}
.att-map-card h3 { margin: 0; font-size: 19px; font-weight: 900; color: #0f172a; }
.att-map-card p { color: #475569; font-size: 13px; margin: 8px 0 0 0; font-weight: 700; }
.att-map-actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 14px; }
.att-map-btn {
    display: inline-block;
    padding: 10px 14px;
    border-radius: 14px;
    background: linear-gradient(135deg, #16a34a, #111827);
    color: #ffffff !important;
    text-decoration: none !important;
    font-weight: 900;
    font-size: 13px;
    box-shadow: 0 12px 28px rgba(22,163,74,.18);
}
.att-map-btn.secondary { background: linear-gradient(135deg, #e31837, #111827); }
.att-distance-chip {
    display:inline-block;
    padding: 7px 11px;
    border-radius: 999px;
    background:#dcfce7;
    color:#166534;
    font-weight:900;
    font-size:12px;
    margin-top:10px;
}
@media (max-width: 768px) {
    .att-map-actions { flex-direction: column; }
    .att-map-btn { text-align:center; width:100%; }
}


/* ============================================================
   SELVA MOTORS MONTHLY ATTENDANCE + ADMIN BIG DATA PATCH
   Logic safe patch
   ============================================================ */
.monthly-att-panel, .bigdata-panel, .password-reset-panel {
    background: linear-gradient(135deg, #ffffff, #fff7f7);
    border: 1px solid rgba(227,24,55,.14);
    border-radius: 24px;
    padding: 16px;
    box-shadow: 0 16px 38px rgba(17,24,39,.08);
    margin: 12px 0 18px 0;
}
.monthly-att-panel h3, .bigdata-panel h3, .password-reset-panel h3 {
    margin: 0 0 6px 0;
    color: #111827;
    font-size: 18px;
    font-weight: 900;
}
.monthly-att-panel p, .bigdata-panel p, .password-reset-panel p {
    margin: 0;
    color: #64748b;
    font-size: 13px;
    font-weight: 700;
}
.bigdata-warning {
    background: #fffbeb;
    border: 1px solid #fde68a;
    color: #92400e;
    padding: 12px 14px;
    border-radius: 16px;
    font-weight: 800;
    margin: 10px 0 14px 0;
}


/* ============================================================
   CLOUD EXCEL VIEW ONLY PATCH
   ============================================================ */
.cloud-view-panel {
    background: linear-gradient(135deg, #ffffff, #eff6ff);
    border: 1px solid rgba(37,99,235,.18);
    border-radius: 24px;
    padding: 16px;
    box-shadow: 0 16px 38px rgba(15,23,42,.08);
    margin: 12px 0 18px 0;
}
.cloud-view-panel h3 { margin:0 0 6px 0; color:#0f172a; font-size:18px; font-weight:900; }
.cloud-view-panel p { margin:0; color:#475569; font-size:13px; font-weight:700; }

</style>
""", unsafe_allow_html=True)



def get_hero_logo_base64():
    """Load the one maintained Hero logo asset and detect its true image MIME type."""
    logo_path = Path(__file__).resolve().parent / "assets" / "hero_logo.png"
    try:
        if not logo_path.is_file():
            return ""
        with Image.open(logo_path) as image:
            image_format = (image.format or "PNG").upper()
        mime = "image/jpeg" if image_format in {"JPEG", "JPG"} else "image/png"
        encoded = base64.b64encode(logo_path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{encoded}"
    except Exception:
        return ""


# ============================================================
# GOOGLE SHEETS WORKSHEET SCHEMAS
# ============================================================
SHEETS = {
    "employees": [
        "User ID", "Password", "Employee Name", "Role", "Status", "Location"
    ],
    "branch_settings": [
        "Branch", "Latitude", "Longitude", "Allowed Radius"
    ],
    "attendance": [
        "Date", "Time", "User ID", "Technician Name", "Role",
        "Attendance Status", "Latitude", "Longitude", "Distance Meter",
        "Selfie Saved"
    ],
    "invoices": [
        "Entry ID", "Date", "Technician Name", "User ID",
        "Invoice Number", "Job Card Number", "Registration Number", "Bike Model", "Service Type",
        "Labour Amount", "Spare Parts Count", "Spare Amount", "Oil Change Status",
        "Total Amount", "Entry Type", "Status", "Oil Amount"
    ],
    "delete_requests": [
        "Request ID", "Date", "Time", "Entry ID", "Technician Name",
        "User ID", "Reason", "Request Status", "Admin Action Date"
    ],
    "manual_invoices": [
        "Manual Bill ID", "Date", "Technician Name", "User ID",
        "Customer Name", "Registration Number", "Bike Model", "Service Type",
        "Labour Amount", "Spare Parts Count", "Oil Count",
        "Total Amount", "PDF File", "Status"
    ],
    "rto": [
        "Bike Sales Number", "Customer Name", "Phone Number", "Chassis Number",
        "VAHAN Application Number", "Registration Number", "HSRP Upload",
        "Plate Received", "Application Status", "RC Download",
        "RTO Record Date", "RTO Entry Month", "Customer Received",
    ],
}

def today_str():
    return app_now().strftime("%d-%m-%Y")


def time_str():
    return app_now().strftime("%I:%M:%S %p")


def now_stamp():
    return app_now().strftime("%d-%m-%Y %I:%M:%S %p")


def role():
    return st.session_state.get("role", "")


def is_admin():
    return role() == "Admin"


def is_manager():
    return role() == "Manager"


def is_technician():
    return role() == "Technician"


def is_prathisha():
    return role() == "Prathisha / System Staff"


# ============================================================
# CLEANING
# ============================================================
def clean_customer_name(value):
    text = str(value or "").strip()
    text = re.sub(r"Invoice\s*(No|Number)?\s*[:\-]?\s*[A-Z0-9\-\/]+", "", text, flags=re.I)
    text = re.sub(r"Bill\s*(No|Number)?\s*[:\-]?\s*[A-Z0-9\-\/]+", "", text, flags=re.I)
    text = re.sub(r"\b[A-Z]{2}\s?\d{1,2}\s?[A-Z]{1,3}\s?\d{3,4}\b", "", text, flags=re.I)
    text = re.sub(r"\b[6-9]\d{9}\b", "", text)
    text = re.sub(r"\s+", " ", text).strip(" :-|")
    return text


def clean_bike_model(value):
    text = str(value or "").strip()
    text = re.sub(r"\bVIN\s*[:\-]?\s*[A-Z0-9]{8,30}\b", "", text, flags=re.I)
    text = re.sub(r"\bMBL[A-Z0-9]{8,30}\b", "", text, flags=re.I)
    text = re.sub(r"\b[6-9]\d{9}\b", "", text)
    text = re.sub(r"\s+", " ", text).strip(" :-|")
    return text


def clean_reg_no(value):
    text = str(value or "").upper().replace(" ", "")
    text = re.sub(r"[^A-Z0-9]", "", text)
    return text


def to_float(value):
    text = str(value or "").replace(",", "")
    nums = re.findall(r"\d+(?:\.\d+)?", text)
    return float(nums[0]) if nums else 0.0


def find_one(patterns, text, default=""):
    for pat in patterns:
        m = re.search(pat, text, flags=re.I | re.M)
        if m:
            return str(m.group(1)).strip()
    return default


# ============================================================
# GPS
# ============================================================
def distance_meter(lat1, lon1, lat2, lon2):
    try:
        lat1, lon1, lat2, lon2 = map(float, [lat1, lon1, lat2, lon2])
    except Exception:
        return 999999.0

    radius = 6371000
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)

    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * radius * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)



def bearing_to_company(user_lat, user_lon, company_lat=COMPANY_LAT, company_lon=COMPANY_LON):
    try:
        lat1 = math.radians(float(user_lat))
        lat2 = math.radians(float(company_lat))
        diff_lon = math.radians(float(company_lon) - float(user_lon))

        x = math.sin(diff_lon) * math.cos(lat2)
        y = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(diff_lon)
        bearing = (math.degrees(math.atan2(x, y)) + 360) % 360
        return bearing
    except Exception:
        return None


def compass_direction(bearing):
    if bearing is None:
        return "Unknown"
    dirs = [
        "North", "North-East", "East", "South-East",
        "South", "South-West", "West", "North-West"
    ]
    idx = round(bearing / 45) % 8
    return dirs[idx]


def direction_hint(direction):
    hints = {
        "North": "Move straight towards North side.",
        "North-East": "Move towards right-front / North-East side.",
        "East": "Move towards right side / East side.",
        "South-East": "Move towards right-back / South-East side.",
        "South": "Move towards South side.",
        "South-West": "Move towards left-back / South-West side.",
        "West": "Move towards left side / West side.",
        "North-West": "Move towards left-front / North-West side.",
        "Unknown": "Direction not detected."
    }
    return hints.get(direction, "Direction not detected.")



def format_distance_km(distance_m):
    try:
        distance_m = float(distance_m)
        km = distance_m / 1000.0
        if km < 1:
            return f"{distance_m:.0f} m ({km:.2f} km)"
        return f"{km:.2f} km"
    except Exception:
        return "Distance not available"


def google_maps_direction_url(user_lat=None, user_lon=None, company_lat=COMPANY_LAT, company_lon=COMPANY_LON):
    try:
        if user_lat is not None and user_lon is not None:
            return (
                "https://www.google.com/maps/dir/"
                f"{float(user_lat)},{float(user_lon)}/"
                f"{company_lat},{company_lon}"
            )
    except Exception:
        pass
    return f"https://www.google.com/maps/search/?api=1&query={company_lat},{company_lon}"


def google_maps_embed_url(user_lat=None, user_lon=None, company_lat=COMPANY_LAT, company_lon=COMPANY_LON):
    try:
        if user_lat is not None and user_lon is not None:
            return (
                "https://maps.google.com/maps"
                f"?saddr={float(user_lat)},{float(user_lon)}"
                f"&daddr={company_lat},{company_lon}"
                "&output=embed"
            )
    except Exception:
        pass
    return f"https://maps.google.com/maps?q={company_lat},{company_lon}&z=16&output=embed"


def attendance_map_card(user_lat, user_lon, dist, direction, hint, show_embed=True, company_lat=COMPANY_LAT, company_lon=COMPANY_LON, branch_name="Kilvelur"):
    dist_text = format_distance_km(dist)
    maps_url = google_maps_direction_url(user_lat, user_lon, company_lat, company_lon)
    location_url = f"https://www.google.com/maps/search/?api=1&query={company_lat},{company_lon}"
    embed_url = google_maps_embed_url(user_lat, user_lon, company_lat, company_lon)

    st.markdown(f"""
    <div class="att-map-card">
        <h3>🗺️ Selva Motors {branch_name} Direction Map</h3>
        <p>
            Selva Motors location-ku poganum na below direction use pannunga.
            Distance mismatch / outside radius irundha map helpful-aa irukkum.
        </p>
        <div class="att-distance-chip">Distance: {dist_text}</div>
        <p><b>Direction:</b> {direction} — {hint}</p>
        <div class="att-map-actions">
            <a class="att-map-btn" href="{maps_url}" target="_blank">Open Google Maps Direction</a>
            <a class="att-map-btn secondary" href="{location_url}" target="_blank">Open Selva Motors Location</a>
        </div>
    </div>
    """, unsafe_allow_html=True)

    if show_embed:
        st.components.v1.iframe(embed_url, height=310, scrolling=False)



def extract_gps_from_browser_location(loc):
    try:
        if not loc:
            return None, None, None

        coords = loc.get("coords", loc)
        lat = coords.get("latitude")
        lon = coords.get("longitude")
        accuracy = coords.get("accuracy", "")

        if lat is None or lon is None:
            return None, None, None

        return float(lat), float(lon), accuracy
    except Exception:
        return None, None, None




def save_uploaded_file(uploaded_file, folder=UPLOAD_DIR):
    if uploaded_file is None:
        return ""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", uploaded_file.name)
    path = folder / f"{app_now().strftime('%Y%m%d%H%M%S')}_{safe}"
    with open(path, "wb") as f:
        f.write(uploaded_file.getbuffer())
    return str(path)


# ============================================================
# OCR
# ============================================================
def extract_text_from_pdf(file_path):
    """Compatibility wrapper around the improved multi-page PDF reader."""
    return _extract_invoice_text(file_path)


def extract_text_from_image(file_path):
    """Compatibility wrapper around the preprocessed image OCR reader."""
    return _extract_invoice_text(file_path)


def extract_invoice_text(file_path):
    """Read one supported invoice file using the dedicated OCR module."""
    return _extract_invoice_text(file_path)


def get_section(text, start_keywords, end_keywords):
    if not text:
        return ""

    lower_text = text.lower()
    start = -1

    for key in start_keywords:
        pos = lower_text.find(key.lower())
        if pos != -1:
            start = pos
            break

    if start == -1:
        return ""

    end = len(text)
    for key in end_keywords:
        pos = lower_text.find(key.lower(), start + 5)
        if pos != -1:
            end = min(end, pos)

    return text[start:end]


def clean_part_description(line):
    line = str(line or "").strip()
    line = re.sub(r"^\d+\s+", "", line)
    line = re.sub(r"\b[A-Z0-9]{6,}[-_]", "", line)
    line = re.sub(r"\b\d{8}\b", "", line)
    line = re.sub(r"\s+", " ", line).strip()
    return line


def is_total_or_header_line(line):
    lower = str(line or "").lower().strip()
    if not lower:
        return True

    blocked_words = [
        "genuine parts details", "other parts details", "labour details",
        "other labour details", "description of goods", "hsn code",
        "billing", "taxable", "cgst", "sgst", "discount", "rate amount",
        "total value", "uom", "qty", "s.no"
    ]

    if lower == "total":
        return True

    if any(word in lower for word in blocked_words):
        return True

    if re.fullmatch(r"total\s+[\d.,\s]+", lower):
        return True

    return False


def count_genuine_spare_items(text):
    """
    Count actual spare rows only from Genuine Parts Details / Spares Details.
    Algorithm:
    - Take Genuine Parts section only.
    - Count rows starting with serial number: 1, 2, 3...
    - Ignore totals, taxes, mobile, VIN, job card, footer numbers.
    Works for multi-line descriptions like Hero 4T PLUS split into next line.
    """
    section = get_section(
        text,
        ["Genuine Parts Details", "Genuine Part Details", "Spares Details", "Spare Details", "Parts Details"],
        ["Other Parts Details", "Labour Details", "Other Labour Details", "CGST", "SGST", "IGST", "Net Amount", "Round Off", "Invoice Amount", "Total Invoice"]
    )

    if not section:
        return 0

    count = 0
    for line in section.splitlines():
        line = str(line or "").strip()
        if not line or is_total_or_header_line(line):
            continue

        # Real item row starts with serial number.
        # Example:
        # "1"
        # "2 SPDMCYL02SS-HERO 4T ..."
        # Avoid continuation like "10W30..." because digit+letter has no word boundary.
        if re.match(r"^\d+\b", line) and not re.match(r"^\d{4,}", line):
            count += 1

    return count



def extract_genuine_spare_details(text):
    """
    Extract spare item descriptions from Genuine Parts section for preview/debug only.
    Not saved as a separate Google Sheets field; the normalized invoice row stores only the approved summary values.
    """
    section = get_section(
        text,
        ["Genuine Parts Details", "Genuine Part Details", "Spares Details", "Spare Details", "Parts Details"],
        ["Other Parts Details", "Labour Details", "Other Labour Details", "CGST", "SGST", "IGST", "Net Amount", "Round Off", "Invoice Amount", "Total Invoice"]
    )

    if not section:
        return []

    items = []
    current = ""
    for line in section.splitlines():
        line = str(line or "").strip()
        if not line or is_total_or_header_line(line):
            continue

        if re.match(r"^\d+\b", line) and not re.match(r"^\d{4,}", line):
            if current:
                items.append(clean_part_description(current))
            current = re.sub(r"^\d+\s*", "", line).strip()
        else:
            if current and not re.match(r"^Total\b", line, flags=re.I):
                current += " " + line

    if current:
        items.append(clean_part_description(current))

    return items[:20]


def detect_oil(text):
    """
    Detect Hero engine oil internally.
    Supports:

    SPDMCYL02SS-HERO 4T PLUS 10W30 SL MA2 (900 ML)
    SPDMCYL09SS-HERO 4T PLUS 10W30 SL MA2 (1000 ML)
    SPDSCOT01SS-HERO 4T PLUS 10W30 SL MB (800 ML)

    Returns:
        (1, "-") if oil found
        (0, "-") if oil not found
    """

    if not text:
        return 0, "-"

    flat = re.sub(r"\s+", " ", str(text)).upper()

    oil_patterns = [

        # Exact Hero Oil Part Numbers
        r"SPDMCYL02SS",
        r"SPDMCYL09SS",
        r"SPDSCOT01SS",

        # Full Oil Descriptions
        r"HERO\s*4T\s*PLUS\s*10W30\s*ML\s*MA2",
        r"HERO\s*4T\s*PLUS\s*10W30\s*SL\s*MA2",
        r"HERO\s*4T\s*PLUS\s*10W30\s*SL\s*MB",

        # Generic Keywords
        r"HERO\s*4T\s*PLUS",
        r"10W30\s*SL\s*MA2",
        r"10W30\s*SL\s*MB",
        r"ENGINE\s*OIL"
    ]

    for pat in oil_patterns:
        if re.search(pat, flat, flags=re.I):
            return 1, "-"

    return 0, "-"


def section_total_amount(section):
    """
    Extract dark final amount from section Total row.
    For Hero invoice tables this is the last number in the Total row:
    Genuine Parts Total -> Spare Amount
    Labour Details Total -> Labour Amount
    Other Labour Details Total -> Other Labour Amount
    """
    if not section:
        return 0.0

    lines = [str(x or "").strip() for x in section.splitlines() if str(x or "").strip()]
    total_lines = [line for line in lines if re.match(r"^Total\b", line, flags=re.I)]

    if total_lines:
        # Use the last Total line inside that section.
        line = total_lines[-1]
        nums = re.findall(r"\d+(?:,\d+)*(?:\.\d+)?", line)
        if nums:
            return to_float(nums[-1])

    return 0.0


def section_amount(section):
    # Backward-compatible wrapper
    return section_total_amount(section)


def extract_spare_total(text):
    section = get_section(
        text,
        ["Genuine Parts Details", "Genuine Part Details", "Spares Details", "Spare Details", "Parts Details"],
        ["Other Parts Details", "Labour Details", "Other Labour Details", "CGST", "SGST", "IGST", "Net Amount", "Round Off", "Invoice Amount", "Total Invoice"]
    )
    return round(section_total_amount(section), 2)


def extract_labour_total(text):
    """
    Labour Amount = Labour Details final dark Total Amount + Other Labour Details final dark Total Amount.
    Supports CGST/SGST and IGST invoices.
    """
    labour_section = get_section(
        text,
        ["Labour Details", "Labor Details"],
        ["Other Labour Details", "Other Labor Details", "CGST", "SGST", "IGST", "Net Amount", "Round Off", "Invoice Amount", "Total Invoice"]
    )

    other_section = get_section(
        text,
        ["Other Labour Details", "Other Labor Details"],
        ["CGST", "SGST", "IGST", "Net Amount", "Round Off", "Invoice Amount", "Total Invoice"]
    )

    return round(section_total_amount(labour_section) + section_total_amount(other_section), 2)


def extract_invoice_amount(text):
    """
    Extract invoice payable / total invoice value.
    Supports comma values like 2,599.00.
    """
    flat = re.sub(r"\s+", " ", str(text or ""))

    return to_float(find_one([
        r"Total\s*Invoice\s*Value\s*\(In figure\)\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
        r"Total\s*Invoice\s*Value\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
        r"Invoice\s*Amount\s*Payable\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
        r"Invoice\s*Amt\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
        r"Net\s*Amount\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)",
        r"Grand\s*Total\s*[:\-]?\s*(?:Rs\.?|₹)?\s*([\d,]+(?:\.\d+)?)"
    ], flat))




def parse_invoice(text):
    """Parse one invoice into editable details and separately classified item rows."""
    data = _parse_invoice_text(text)
    # Keep the stronger existing ERP-specific vehicle/job-card extractors in use.
    strong_job = strong_extract_jobcard(text)
    strong_reg = strong_extract_reg_no(text)
    if strong_job:
        data["Job Card Number"] = strong_job
    if strong_reg:
        data["Registration Number"] = strong_reg
    return data


def normalize_invoice_jobcard_no(value):
    """
    Strict Job Card duplicate compare normalizer.
    Only real full job card numbers are returned.
    Blank, nan, none, '-', invoice-only values are ignored.
    """
    text = str(value or "").strip().upper()
    text = text.replace("\u00a0", "")
    text = re.sub(r"\s+", "", text)
    text = text.strip(":-_/|., ")

    if text in ["", "-", "NAN", "NONE", "NULL", "0"]:
        return ""

    return text


def save_invoice_entry_from_data(data, entry_type="OCR Upload"):
    """Append one invoice row and propagate the gateway's actual failure detail."""
    entry_id = "E-" + uuid.uuid4().hex[:8].upper()
    result = append_row("invoices", {
        "Entry ID": entry_id,
        "Date": today_str(),
        "Technician Name": st.session_state.get("employee_name", data.get("Technician Name", "")),
        "User ID": st.session_state.get("user_id", data.get("User ID", "")),
        "Invoice Number": data.get("Invoice Number", ""),
        "Job Card Number": data.get("Job Card Number", ""),
        "Registration Number": data.get("Registration Number", ""),
        "Bike Model": clean_bike_model(data.get("Bike Model", "")),
        "Service Type": data.get("Service Type", strong_detect_service_type(str(data))),
        "Labour Amount": data.get("Labour Amount", 0),
        "Spare Parts Count": data.get("Spare Parts Count", 0),
        "Spare Amount": data.get("Spare Amount", 0),
        "Oil Change Status": data.get("Oil Change Status", "No"),
        "Total Amount": data.get("Total Amount", 0),
        "Oil Amount": data.get("Oil Amount", 0),
        "Entry Type": entry_type,
        "Status": "Active"
    })
    # GoogleSheetsAccess.append_row returns (success, message). Do not use
    # tuple truthiness: (False, "...error...") is still a truthy tuple.
    saved, detail = append_result_status(result)
    if not saved:
        raise RuntimeError(detail or "Google Sheets did not confirm the invoice append.")
    return entry_id



def processing_wait_3s(message="Processing entry"):
    box = st.empty()
    box.info(f"{message}... Please wait")
    return box



def require_hero_show(page_key, button_text, loading_text="Loading..."):
    session_key = f"hero_show_unlocked_{page_key}"
    if not st.session_state.get(session_key, False):
        st.markdown("""
        <div class="cloud-view-panel">
            <h3>HERO SHOW</h3>
            <p>🅲🅻🅸🅲🅺 🅷🅴🆁🅴 
                      🔻 </p>
        </div>
        """, unsafe_allow_html=True)
        if st.button(button_text, use_container_width=True, key=f"{page_key}_hero_show_button"):
            st.session_state[session_key] = True
            st.rerun()
        return False
    st.info(loading_text)
    return True


def hero_loading_overlay(message="Loading...", wait_text="Please wait"):
    st.markdown(f"""
    <style>
    .hero-fullscreen-wait {{
        position: fixed !important;
        inset: 0 !important;
        width: 100vw !important;
        height: 100vh !important;
        z-index: 2147483647 !important;
        display:flex !important;
        align-items:center !important;
        justify-content:center !important;
        background: linear-gradient(135deg, rgba(255,255,255,.98), rgba(255,241,242,.98)) !important;
        backdrop-filter: blur(10px) !important;
    }}
    .hero-wait-card {{
        width:min(460px,92vw);
        padding:36px 30px;
        border-radius:34px;
        background:#fff;
        border:2px solid #fecaca;
        box-shadow:0 32px 95px rgba(127,29,29,.28);
        text-align:center;
        font-family:Arial,sans-serif;
    }}
    .hero-wait-logo {{
        color:#e31837;
        font-size:56px;
        font-weight:1000;
        letter-spacing:3px;
        margin-bottom:18px;
        animation:heroPulse 1.1s infinite ease-in-out;
    }}
    .hero-wait-spinner {{
        width:72px;
        height:72px;
        border:7px solid #fee2e2;
        border-top:7px solid #e31837;
        border-radius:999px;
        margin:0 auto 20px auto;
        animation:heroSpin .75s linear infinite;
    }}
    .hero-wait-title {{
        font-size:20px;
        font-weight:900;
        color:#111827;
    }}
    .hero-wait-sub {{
        color:#4b5563;
        font-size:14px;
        margin-top:10px;
        font-weight:650;
    }}
    .hero-wait-time {{
        display:inline-block;
        margin-top:16px;
        padding:9px 14px;
        border-radius:999px;
        background:#fff1f2;
        color:#991b1b;
        border:1px solid #fecdd3;
        font-weight:900;
        font-size:14px;
    }}
    @keyframes heroSpin {{ from {{ transform: rotate(0deg); }} to {{ transform: rotate(360deg); }} }}
    @keyframes heroPulse {{ 0%,100% {{ transform: scale(1); opacity:1; }} 50% {{ transform: scale(1.08); opacity:.76; }} }}
    </style>
    <div class="hero-fullscreen-wait">
      <div class="hero-wait-card">
        <div class="hero-wait-logo">HERO</div>
        <div class="hero-wait-spinner"></div>
        <div class="hero-wait-title">{message}</div>
        <div class="hero-wait-sub">{wait_text}</div>
        <div class="hero-wait-time">Expected waiting time: 2 - 10 seconds</div>
      </div>
    </div>
    """, unsafe_allow_html=True)


    st.markdown(f"""
    <style>
    .hero-fullscreen-wait {{
        position: fixed !important;
        inset: 0 !important;
        width: 100vw !important;
        height: 100vh !important;
        z-index: 2147483647 !important;
        display:flex !important;
        align-items:center !important;
        justify-content:center !important;
        background: linear-gradient(135deg, rgba(255,255,255,.98), rgba(255,241,242,.98)) !important;
        backdrop-filter: blur(10px) !important;
    }}
    .hero-wait-card {{
        width:min(460px,92vw);
        padding:36px 30px;
        border-radius:34px;
        background:#fff;
        border:2px solid #fecaca;
        box-shadow:0 32px 95px rgba(127,29,29,.28);
        text-align:center;
        font-family:Arial,sans-serif;
    }}
    .hero-wait-logo {{ color:#e31837; font-size:56px; font-weight:1000; letter-spacing:3px; margin-bottom:18px; animation:heroPulse 1.1s infinite ease-in-out; }}
    .hero-wait-spinner {{ width:72px; height:72px; border:7px solid #fee2e2; border-top:7px solid #e31837; border-radius:999px; margin:0 auto 20px auto; animation:heroSpin .75s linear infinite; }}
    .hero-wait-title {{ font-size:20px; font-weight:900; color:#111827; }}
    .hero-wait-sub {{ color:#4b5563; font-size:14px; margin-top:10px; font-weight:650; }}
    .hero-wait-time {{ display:inline-block; margin-top:16px; padding:9px 14px; border-radius:999px; background:#fff1f2; color:#991b1b; border:1px solid #fecdd3; font-weight:900; font-size:14px; }}
    @keyframes heroSpin {{ from {{ transform: rotate(0deg); }} to {{ transform: rotate(360deg); }} }}
    @keyframes heroPulse {{ 0%,100% {{ transform: scale(1); opacity:1; }} 50% {{ transform: scale(1.08); opacity:.76; }} }}
    </style>
    <div class="hero-fullscreen-wait">
      <div class="hero-wait-card">
        <div class="hero-wait-logo">HERO</div>
        <div class="hero-wait-spinner"></div>
        <div class="hero-wait-title">{message}</div>
        <div class="hero-wait-sub">{wait_text}</div>
        <div class="hero-wait-time">Expected waiting time: 2 - 10 seconds</div>
      </div>
    </div>
    """, unsafe_allow_html=True)


def hero_waiting_loader(message="Saving to Google Sheet", seconds=0):
    hero_loading_overlay(message, "Please wait")



def create_qr_image(text):
    qr = qrcode.make(text)
    path = PDF_DIR / f"qr_{uuid.uuid4().hex[:8]}.png"
    qr.save(path)
    return str(path)


def _draw_manual_bill_pdf_header(c, w, h, title, subtitle="", right_line1="", right_line2=""):
    """Draw the original Service Bill header, with only the circular logo removed."""
    c.setFillColor(colors.white)
    c.rect(0, h - 112, w, 112, fill=True, stroke=False)

    # Preserve the original slim Hero-red left accent.
    c.setFillColor(colors.HexColor("#E31837"))
    c.rect(0, h - 112, 14, 112, fill=True, stroke=False)

    # Reuse the app's existing repository-asset loader for the original Hero image.
    # Decode the data URI back to the same source bytes; do not crop, recolour,
    # add effects, or substitute a text/recreated logo.
    logo_data_uri = get_hero_logo_base64()
    if not logo_data_uri or "," not in logo_data_uri:
        raise FileNotFoundError("The existing assets/hero_logo.png image is unavailable.")
    logo_bytes = base64.b64decode(logo_data_uri.split(",", 1)[1])
    logo_reader = ImageReader(BytesIO(logo_bytes))
    source_logo_width, source_logo_height = logo_reader.getSize()
    logo_display_width = 68.0
    logo_display_height = logo_display_width * source_logo_height / source_logo_width
    logo_center_x = 66.0
    logo_center_y = h - 69.0
    c.drawImage(
        logo_reader,
        logo_center_x - logo_display_width / 2,
        logo_center_y - logo_display_height / 2,
        width=logo_display_width,
        height=logo_display_height,
        mask=None,
    )

    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(115, h - 45, "SELVA MOTORS")
    c.setFont("Helvetica", 8)
    c.drawString(115, h - 61, "KATCHANAM MAIN ROAD, KILVELUR")
    c.drawString(115, h - 76, subtitle or "Authorised Service Bill")

    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 15)
    c.drawRightString(w - 36, h - 42, title)
    c.setFont("Helvetica", 8)
    if right_line1:
        c.drawRightString(w - 36, h - 60, right_line1)
    if right_line2:
        c.drawRightString(w - 36, h - 76, right_line2)

    c.setStrokeColor(colors.HexColor("#E31837"))
    c.setLineWidth(2)
    c.line(34, h - 116, w - 34, h - 116)


def _draw_manual_bill_label_value(c, x, y, width, label, value, accent="#F8FAFC"):
    """Keep the original rounded, pale customer/detail cards and their spacing."""
    c.setFillColor(colors.HexColor(accent))
    c.roundRect(x, y - 44, width, 44, 10, fill=True, stroke=False)
    c.setFillColor(colors.HexColor("#64748B"))
    c.setFont("Helvetica-Bold", 7)
    c.drawString(x + 10, y - 15, str(label).upper())
    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 10)
    c.drawString(x + 10, y - 32, str(value or "—")[:30])


def generate_manual_bill_pdf(
    customer_name, reg_no, bike_model, spare_rows, labour_amount, service_type,
    other_rows=None, *, bill_id, technician_name, manager_id,
):
    """Generate the existing Service Bill design with the requested logo/header edits only."""
    if not re.fullmatch(r"\d{8}-\d{3}", str(bill_id or "")):
        raise ValueError("A reserved YYYYMMDD-XXX Manual Bill ID is required.")
    pdf_path = PDF_DIR / f"{bill_id}.pdf"
    other_rows = [dict(item) for item in (other_rows or [])]

    technician_name = str(technician_name or "").strip()
    # Manager ID is persisted in the existing manual_invoices User ID field and
    # shown on the Manual Bill screen. The reference PDF's sixth card is DOCUMENT;
    # do not replace that existing card with a new Manager ID card.
    manager_id = str(manager_id or "").strip()
    customer_name = clean_customer_name(customer_name).upper()
    reg_no = clean_reg_no(reg_no)
    bike_model = str(clean_bike_model(bike_model) or "").strip()

    normalized_spares = []
    for source in spare_rows:
        row = dict(source)
        part_number = str(row.get("Part Number", "")).strip()
        description = str(row.get("Spare Name", row.get("Description", ""))).strip().upper()
        if not part_number and not description:
            continue
        qty = int(row.get("Qty", 0))
        rate = Decimal(str(row.get("Rate", 0))).quantize(Decimal("0.01"))
        amount = (Decimal(qty) * rate).quantize(Decimal("0.01"))
        row.update({"Part Number": part_number, "Spare Name": description, "Qty": qty,
                    "Rate": rate, "Amount": amount})
        normalized_spares.append(row)

    normalized_other = []
    for source in other_rows:
        description = str(source.get("Description", "")).strip().upper()
        amount = Decimal(str(source.get("Amount", 0) or 0)).quantize(Decimal("0.01"))
        if description or amount:
            normalized_other.append({
                "Type": "Other", "Description": description, "Amount": amount,
                "id": str(source.get("id", source.get("ID", ""))),
            })

    spare_total = sum((Decimal(str(row["Amount"])) for row in normalized_spares), Decimal("0.00"))
    other_total = sum((Decimal(str(row["Amount"])) for row in normalized_other), Decimal("0.00"))
    labour_amount = Decimal(str(labour_amount or 0)).quantize(Decimal("0.01"))
    total_amount = (spare_total + other_total + labour_amount).quantize(Decimal("0.01"))
    spare_count = len(normalized_spares)
    oil_count = sum(
        1 for row in normalized_spares
        if re.search(r"Hero\s*4T\s*PLUS|\boil\b", str(row["Spare Name"]), flags=re.I)
    )

    qr_path = create_qr_image(
        f"Manual Bill: {bill_id}, Reg: {reg_no}, Service Type: {service_type}, Total: {total_amount}"
    )
    c = canvas.Canvas(str(pdf_path), pagesize=A4)
    w, h = A4
    page_no = 1
    _draw_manual_bill_pdf_header(
        c, w, h, "Manual Bill", "Authorised Service Bill",
        right_line1=f"Bill ID: {bill_id}", right_line2=f"Date: {today_str()}"
    )

    # Preserve the original two-row / three-column detail card arrangement.
    y = h - 145
    _draw_manual_bill_label_value(c, 38, y, 165, "Customer Name", customer_name, "#F8FAFC")
    _draw_manual_bill_label_value(c, 218, y, 145, "Registration No", reg_no, "#F8FAFC")
    _draw_manual_bill_label_value(c, 378, y, 175, "Service Type", service_type, "#FFF1F2")
    y -= 62
    _draw_manual_bill_label_value(c, 38, y, 165, "Technician", technician_name, "#F8FAFC")
    _draw_manual_bill_label_value(c, 218, y, 145, "Bike Model", bike_model, "#F8FAFC")
    _draw_manual_bill_label_value(c, 378, y, 175, "Document", "Manual Service Bill", "#F8FAFC")
    y -= 72

    table_x = 38
    table_w = w - 76
    column_x = {"sno": 43, "type": 68, "part": 116, "description": 222,
                "qty": 378, "rate": 424, "amount": 497}

    def draw_item_header(current_y):
        c.setFillColor(colors.HexColor("#0F172A"))
        c.setFont("Helvetica-Bold", 11)
        c.drawString(table_x, current_y, "Bill Items Details")
        current_y -= 20

        # Keep the exact header position, dimensions, rounded geometry and
        # column layout. Add only a restrained light-grey shadow and a very
        # light-grey fill for printer-friendly contrast.
        c.saveState()
        c.setFillColor(colors.HexColor("#EEF0F2"))
        c.roundRect(table_x - 0.25, current_y - 6.25, table_w + 0.5, 22.5, 7.2,
                    fill=True, stroke=False)
        c.setFillColor(colors.HexColor("#E5E7EB"))
        c.roundRect(table_x + 0.8, current_y - 7.0, table_w, 22, 7,
                    fill=True, stroke=False)
        c.setFillColor(colors.HexColor("#ECEEF1"))
        c.roundRect(table_x + 0.4, current_y - 6.6, table_w, 22, 7,
                    fill=True, stroke=False)
        c.restoreState()

        c.setFillColor(colors.HexColor("#F3F4F6"))
        c.setStrokeColor(colors.HexColor("#D1D5DB"))
        c.setLineWidth(0.45)
        c.roundRect(table_x, current_y - 6, table_w, 22, 7, fill=True, stroke=True)
        c.setFillColor(colors.black)
        c.setFont("Helvetica-Bold", 7)
        for label, key in (("S.No", "sno"), ("Type", "type"), ("Part Number", "part"),
                           ("Description", "description"), ("Qty", "qty"),
                           ("Rate", "rate"), ("Amount", "amount")):
            c.drawString(column_x[key], current_y, label)
        return current_y - 24

    y = draw_item_header(y)
    all_lines = []
    serial = 1
    for row in normalized_spares:
        all_lines.append({
            "S.No": serial, "Type": "Spare Part", "Part Number": row["Part Number"],
            "Description": row["Spare Name"], "Qty": str(row["Qty"]),
            "Rate": f"Rs.{row['Rate']:.2f}", "Amount": f"Rs.{row['Amount']:.2f}",
        })
        serial += 1
    for row in normalized_other:
        all_lines.append({
            "S.No": serial, "Type": "Other", "Part Number": "-",
            "Description": row["Description"], "Qty": "-",
            "Rate": f"Rs.{row['Amount']:.2f}", "Amount": f"Rs.{row['Amount']:.2f}",
        })
        serial += 1

    for index, line in enumerate(all_lines):
        part_number_lines = simpleSplit(str(line["Part Number"]), "Helvetica", 6.8, 101) or [""]
        description_lines = simpleSplit(str(line["Description"]), "Helvetica", 6.8, 150) or [""]
        row_height = max(18, max(len(part_number_lines), len(description_lines)) * 8 + 5)
        if y - row_height < 145:
            draw_pdf_footer(c, w, page_no)
            c.showPage()
            page_no += 1
            _draw_manual_bill_pdf_header(
                c, w, h, "Manual Bill", "Authorised Service Bill",
                f"Bill ID: {bill_id}", f"Date: {today_str()}"
            )
            y = draw_item_header(h - 110)
        if index % 2 == 0:
            c.setFillColor(colors.HexColor("#F8FAFC"))
            c.roundRect(table_x, y - row_height + 5, table_w, row_height, 4, fill=True, stroke=False)
        c.setFillColor(colors.black)
        c.setFont("Helvetica", 6.8)
        for field, key, limit in (
            ("S.No", "sno", 4), ("Type", "type", 10),
            ("Qty", "qty", 6), ("Rate", "rate", 12), ("Amount", "amount", 12),
        ):
            c.drawString(column_x[key], y, str(line[field])[:limit])
        for line_index, part_line in enumerate(part_number_lines):
            c.drawString(column_x["part"], y - (line_index * 8), part_line)
        for line_index, description_line in enumerate(description_lines):
            c.drawString(column_x["description"], y - (line_index * 8), description_line)
        y -= row_height

    y -= 12
    if y < 185:
        draw_pdf_footer(c, w, page_no)
        c.showPage()
        page_no += 1
        _draw_manual_bill_pdf_header(
            c, w, h, "Manual Bill", "Authorised Service Bill",
            f"Bill ID: {bill_id}", f"Date: {today_str()}"
        )
        y = h - 150

    summary_height = 112
    summary_y = y
    summary_x = 330
    c.setFillColor(colors.HexColor("#FFF1F2"))
    c.roundRect(summary_x, summary_y - summary_height, 225, summary_height, 12, fill=True, stroke=False)
    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 8)
    c.drawString(summary_x + 12, summary_y - 20, f"Spare Parts Amount: Rs.{spare_total:.2f}")
    c.drawString(summary_x + 12, summary_y - 39, f"Other Amount: Rs.{other_total:.2f}")
    c.drawString(summary_x + 12, summary_y - 58, f"Labour Amount: Rs.{labour_amount:.2f}")
    c.setFillColor(colors.HexColor("#E31837"))
    c.setFont("Helvetica-Bold", 12)
    c.drawString(summary_x + 12, summary_y - 88, f"Total Amount: Rs.{total_amount:.2f}")

    try:
        c.drawImage(qr_path, 45, 85, width=70, height=70)
        c.setFillColor(colors.HexColor("#64748B"))
        c.setFont("Helvetica", 7)
        c.drawString(45, 74, "QR Verification")
    except Exception:
        pass

    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 9)
    c.drawString(160, 105, "Customer Signature")
    c.setStrokeColor(colors.HexColor("#111827"))
    c.line(145, 88, 305, 88)
    c.setFillColor(colors.HexColor("#64748B"))
    c.setFont("Helvetica", 8)
    c.drawString(170, 73, "Customer Acknowledgement")
    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 9)
    c.drawString(385, 105, "For SELVA MOTORS")
    c.setStrokeColor(colors.HexColor("#111827"))
    c.line(365, 88, 525, 88)
    c.setFillColor(colors.HexColor("#64748B"))
    c.setFont("Helvetica", 8)
    c.drawString(392, 73, "Authorised Signatory")

    draw_pdf_footer(c, w, page_no)
    c.save()
    if not pdf_path.is_file() or pdf_path.stat().st_size < 100:
        raise RuntimeError("Generated Manual Bill PDF is empty or invalid.")
    return str(pdf_path)


# ============================================================
# LOGIN
# ============================================================
def page_login():
    logo_b64 = get_hero_logo_base64()
    logo_html = f'<img class="hero-login-logo-img" src="{logo_b64}" />' if logo_b64 else '<div style="font-size:42px;text-align:center;font-weight:900;color:#e31837;">HERO</div>'

    st.markdown(f"""
    <div class="login-wrap">
        <div class="login-hero">
            <div class="hero-login-panel">
                {logo_html}
                <div class="hero-connect-title">Hero Connect</div>
                <div class="hero-login-status-badge">SELVA MOTORS ERP • SECURE ACCESS</div>
                <div class="feature-strip" style="justify-content:center;margin-bottom:18px;">
                    <div class="feature-pill">Google Sheet Only</div>
                    <div class="feature-pill">Service ERP</div>
                    <div class="feature-pill">Selva Motors</div>
                </div>
            </div>
        </div>
    </div>
    """, unsafe_allow_html=True)

    c1, c2, c3 = st.columns([1, 1.05, 1])
    with c2:
        user_id = st.text_input("User ID", value=st.session_state.get("remembered_user_id", ""), placeholder="Enter user id")
        password = st.text_input("Password", type="password", placeholder="Enter password")
        remember = st.checkbox("Remember my User ID", value=False)

        if st.button("Login", use_container_width=True):
            user = login_user(user_id, password)
            if user:
                if remember:
                    st.session_state["remembered_user_id"] = user_id
                else:
                    st.session_state.pop("remembered_user_id", None)
                st.session_state["logged_in"] = True
                st.session_state["user_id"] = user["User ID"]
                st.session_state["employee_name"] = user["Employee Name"]
                st.session_state["role"] = user["Role"]
                st.session_state["employee_location"] = user.get("Location", "")
                st.success("Login success")
                st.rerun()
            else:
                st.error("Invalid login")

        st.markdown("<div class='hero-login-note'>HTML5 Browser Compatibility ✓ &nbsp; | &nbsp; Professional Hero Portal UI • Animated Experience</div>", unsafe_allow_html=True)






@st.cache_data(ttl=20, show_spinner=False)
# ============================================================
# HERO EXTREME UI HELPERS
# ============================================================
def hero_badge(text):
    return f"<span class='status-chip'>⚡ {text}</span>" if text else ""


def page_hero(title, subtitle, chip=""):
    st.markdown(f"""
    <div class="hero-panel">
        {hero_badge(chip)}
        <h1>{title}</h1>
        <p>{subtitle}</p>
    </div>
    """, unsafe_allow_html=True)


def quick_card(title, body, icon="✨"):
    st.markdown(f"""
    <div class="quick-card">
        <h3>{icon} {title}</h3>
        <p>{body}</p>
    </div>
    """, unsafe_allow_html=True)


def preview_item(label, value):
    st.markdown(f"""
    <div class="preview-item">
        <b>{label}</b>
        <span>{value}</span>
    </div>
    """, unsafe_allow_html=True)



def ultra_card(label, value, note="", icon=""):
    st.markdown(f"""
    <div class="ultra-card">
        <div class="label">{icon} {label}</div>
        <div class="value">{value}</div>
        <div class="note">{note}</div>
    </div>
    """, unsafe_allow_html=True)


def ultra_status(title, body):
    st.markdown(f"""
    <div class="ultra-status">
        <h3>{title}</h3>
        <p>{body}</p>
    </div>
    """, unsafe_allow_html=True)


def status_badge(text, kind="green"):
    cls = {
        "green": "badge-green",
        "red": "badge-red",
        "yellow": "badge-yellow",
        "blue": "badge-blue"
    }.get(kind, "badge-green")
    return f"<span class='{cls}'>{text}</span>"



def erp_card(label, value, note="", icon=""):
    st.markdown(f"""
    <div class="erp-card">
        <small>{icon} {label}</small>
        <h3>{value}</h3>
        <span>{note}</span>
    </div>
    """, unsafe_allow_html=True)


def premium_panel(title, subtitle=""):
    st.markdown(f"""
    <div class="premium-title-card">
        <h2>{title}</h2>
        <p>{subtitle}</p>
    </div>
    """, unsafe_allow_html=True)


def status_pill(text, kind="ok"):
    cls = {
        "ok": "status-ok",
        "warn": "status-warn",
        "danger": "status-danger",
        "info": "status-info"
    }.get(kind, "status-ok")
    return f"<span class='status-pill {cls}'>{text}</span>"



def pro_alert_bar(items):
    html = "<div class='pro-alert-bar'>"
    for title, value in items:
        html += f"<div class='pro-alert'><b>{title}</b><span>{value}</span></div>"
    html += "</div>"
    st.markdown(html, unsafe_allow_html=True)


def quick_action_grid(items):
    html = "<div class='quick-action-grid'>"
    for title, body, icon in items:
        html += f"<div class='quick-action'><h3>{icon} {title}</h3><p>{body}</p></div>"
    html += "</div>"
    st.markdown(html, unsafe_allow_html=True)


def service_timeline():
    st.markdown("""
    <div class="timeline">
        <span>Received</span>
        <span>Work Started</span>
        <span>Billing Done</span>
        <span>Delivered</span>
    </div>
    """, unsafe_allow_html=True)


def ocr_stepper(active="Ready"):
    steps = ["Upload", "Reading", "Extracting", "Preview", "Save"]
    html = "<div class='stepper'>"
    for s in steps:
        cls = "step active" if s == active else "step"
        html += f"<span class='{cls}'>{s}</span>"
    html += "</div>"
    st.markdown(html, unsafe_allow_html=True)



def draw_hero_logo_on_pdf(c, x, y, width=110, height=38):
    """
    Draw Hero logo image in ReportLab PDF if available.
    Uses embedded/base64 logo helper through a temp file fallback.
    """
    try:
        logo_b64 = get_hero_logo_base64()
        if not logo_b64:
            return False
        temp_logo = PDF_DIR / "hero_pdf_logo_temp.jpg"
        if not temp_logo.exists():
            import base64 as _b64
            temp_logo.write_bytes(_b64.b64decode(logo_b64))
        c.drawImage(str(temp_logo), x, y, width=width, height=height, preserveAspectRatio=True, mask='auto')
        return True
    except Exception:
        return False


def optimal_v4_note(title, body):
    st.markdown(f"""
    <div class="optimal-v4-note">
        <b>{title}</b><br>{body}
    </div>
    """, unsafe_allow_html=True)


def mobile_action_card(title, body, icon="⚡"):
    st.markdown(f"""
    <div class="mobile-action-card">
        <h3>{icon} {title}</h3>
        <p>{body}</p>
    </div>
    """, unsafe_allow_html=True)


def strong_extract_reg_no(text):
    flat = re.sub(r"\\s+", " ", str(text or "").upper())
    patterns = [
        r"\\b(TN\\s?\\d{1,2}\\s?[A-Z]{1,3}\\s?\\d{3,4})\\b",
        r"\\b([A-Z]{2}\\s?\\d{1,2}\\s?[A-Z]{1,3}\\s?\\d{3,4})\\b"
    ]
    for p in patterns:
        m = re.search(p, flat)
        if m:
            return clean_reg_no(m.group(1))
    return ""


def strong_extract_jobcard(text):
    flat = re.sub(r"\\s+", " ", str(text or "").upper())
    patterns = [
        r"JOB\\s*CARD\\s*(?:NO|NUMBER)?\\s*[:\\-]?\\s*([0-9]{4,8}\\-[0-9]{2}\\-[A-Z]{2,4}\\-[0-9]{3,6}\\-[0-9]{2,6})",
        r"\\b([0-9]{4,8}\\-[0-9]{2}\\-[A-Z]{2,4}\\-[0-9]{3,6}\\-[0-9]{2,6})\\b"
    ]
    for p in patterns:
        m = re.search(p, flat)
        if m:
            return m.group(1).strip()
    return ""


def strong_detect_service_type(text):
    flat = re.sub(r"\\s+", " ", str(text or "").upper())
    if "JOY" in flat or "JOYRIDE" in flat:
        return "Joyride"
    if "ACCIDENT" in flat or "INSURANCE" in flat:
        return "Accident"
    if re.search(r"\\bFSC\\b|FREE\\s*SERVICE", flat):
        return "FSC"
    if "GENERAL" in flat:
        return "General"
    return "Paid Service"



def make_circle_hero_logo_for_pdf(size=230):
    """
    Creates a zoomed circular Hero logo PNG for professional PDF headers.
    The logo is slightly zoomed/cropped so it is clearly visible inside the circle.
    Cached file is reused for faster PDF generation.
    """
    out_path = PDF_DIR / "hero_circle_logo_pdf_zoom.png"
    try:
        if out_path.exists() and out_path.stat().st_size > 0:
            return str(out_path)
    except Exception:
        pass

    try:
        logo_b64 = get_hero_logo_base64()
        if not logo_b64:
            return ""

        import base64 as _b64
        import io as _io
        from PIL import Image as _Image, ImageOps as _ImageOps, ImageDraw as _ImageDraw

        raw = _b64.b64decode(logo_b64)
        img = _Image.open(_io.BytesIO(raw)).convert("RGBA")

        # Remove transparent/empty border if any
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)

        # White round canvas
        canvas_img = _Image.new("RGBA", (size, size), (255, 255, 255, 255))

        # Zoom factor: larger than circle inner area so logo fills circle better
        logo_target = int(size * 1.08)
        logo_fit = _ImageOps.contain(img, (logo_target, logo_target))

        # Center crop if fitted logo exceeds canvas
        x = (size - logo_fit.width) // 2
        y = (size - logo_fit.height) // 2
        canvas_img.alpha_composite(logo_fit, (x, y))

        # Circular mask
        mask = _Image.new("L", (size, size), 0)
        draw = _ImageDraw.Draw(mask)
        draw.ellipse((2, 2, size - 2, size - 2), fill=255)

        circle = _Image.new("RGBA", (size, size), (255, 255, 255, 0))
        circle.paste(canvas_img, (0, 0), mask)

        # Red outer border + soft inner border
        border = _ImageDraw.Draw(circle)
        border.ellipse((3, 3, size - 3, size - 3), outline=(227, 24, 55, 255), width=9)
        border.ellipse((13, 13, size - 13, size - 13), outline=(255, 228, 232, 255), width=3)

        circle.save(out_path)
        return str(out_path)
    except Exception:
        return ""

        
def draw_pdf_header(c, w, h, title, subtitle="", right_line1="", right_line2=""):
    """
    White background and Pure Black Text header for clear printouts.
    """
    # 1. Background-a White aakidrom
    c.setFillColor(colors.white)
    c.rect(0, h - 112, w, 112, fill=True, stroke=False)
    
    # Left side-la oru chinna red design line
    c.setFillColor(colors.HexColor("#E31837"))
    c.rect(0, h - 112, 14, 112, fill=True, stroke=False)

    # Circle logo
    logo_path = make_circle_hero_logo_for_pdf()
    if logo_path:
        c.drawImage(logo_path, 32, h - 98, width=68, height=68, mask="auto")
    else:
        c.setFillColor(colors.black)
        c.circle(66, h - 64, 34, fill=True, stroke=False)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 14)
        c.drawCentredString(66, h - 69, "HERO")

    # 2. Company Name & Details - Pure Black Text
    c.setFillColor(colors.black) # PURE BLACK COLOR
    c.setFont("Helvetica-Bold", 18)
    c.drawString(115, h - 45, "SELVA MOTORS")

    c.setFont("Helvetica", 8)
    c.drawString(115, h - 61, "KATCHANAM MAIN ROAD, KILVELUR")
    c.drawString(115, h - 76, subtitle or "Authorised Hero Service Document")

    # 3. Right side Title & Date - Pure Black Text
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 15)
    c.drawRightString(w - 36, h - 42, title)
    
    c.setFont("Helvetica", 8)
    if right_line1:
        c.drawRightString(w - 36, h - 60, right_line1)
    if right_line2:
        c.drawRightString(w - 36, h - 76, right_line2)

    # Bottom Divider line
    c.setStrokeColor(colors.HexColor("#E31837"))
    c.setLineWidth(2)
    c.line(34, h - 116, w - 34, h - 116)

def pdf_label_value_box(c, x, y, width, label, value, accent="#F8FAFC"):
    c.setFillColor(colors.HexColor(accent))
    c.roundRect(x, y - 44, width, 44, 10, fill=True, stroke=False)
    c.setFillColor(colors.HexColor("#64748B"))
    c.setFont("Helvetica-Bold", 7)
    c.drawString(x + 10, y - 15, str(label).upper())
    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 10)
    c.drawString(x + 10, y - 32, str(value)[:30])


def draw_pdf_footer(c, w, page_no=None):
    c.setStrokeColor(colors.HexColor("#E5E7EB"))
    c.setLineWidth(1)
    c.line(34, 48, w - 34, 48)

    c.setFillColor(colors.HexColor("#0F172A"))
    c.setFont("Helvetica-Bold", 9)
    c.drawString(38, 32, "For SELVA MOTORS")

    c.setFillColor(colors.HexColor("#64748B"))
    c.setFont("Helvetica", 8)
    footer_text = "Generated by Selva Motors ERP"
    if page_no is not None:
        footer_text += f"  |  Page {page_no}"
    c.drawRightString(w - 38, 32, footer_text)




def clear_pdf_logo_cache():
    try:
        (PDF_DIR / "hero_circle_logo_pdf_zoom.png").unlink(missing_ok=True)
        (PDF_DIR / "hero_circle_logo_pdf.png").unlink(missing_ok=True)
        (PDF_DIR / "hero_pdf_logo_temp.jpg").unlink(missing_ok=True)
        return True
    except Exception:
        return False


# ============================================================
# DASHBOARD
# ============================================================


def gps_refresh_box():
    st.markdown("""
    <div class="gps-refresh-card">
        <b>📍 GPS Location Not Detected</b><br>
        <span style="color:#64748b;font-size:13px;">Browser location permission ON pannitu Refresh Location click pannunga.</span>
    </div>
    """, unsafe_allow_html=True)
    if st.button("🔄 Refresh Location", use_container_width=False, key="gps_refresh_small_btn"):
        st.rerun()


# ============================================================
# ATTENDANCE
# ============================================================

# ============================================================
# UPLOAD INVOICE
# ============================================================
def page_upload_invoice():
    """Upload -> OCR summary -> explicit save -> explicit PDF generation -> download."""
    current_verified_layout = VERIFIED_INVOICE_LAYOUT_VERSION
    previous_verified_layout = st.session_state.get("_verified_bill_layout_version")
    if previous_verified_layout != current_verified_layout:
        # Never expose a PDF generated by an older overlay implementation.
        for _key in (
            "_verified_bill_pdf", "_verified_bill_filename", "_verified_bill_error",
            "_verified_bill_file_key", "_verified_bill_user_id", "_verified_bill_technician",
            "_verified_bill_generated_at", "_verified_bill_source_sha256", "_verified_bill_seal_sha256",
            "_verified_bill_page_count", "_verified_bill_target_page", "_verified_bill_selection_reason",
        ):
            st.session_state.pop(_key, None)
        st.session_state["_verified_bill_layout_version"] = current_verified_layout

    page_hero(
        "AI Invoice OCR Upload",
        "Upload an invoice, review its summary, save it, then generate the verified original invoice.",
        "OCR",
    )
    ocr_stepper("Upload")
    st.caption("One invoice per scan. Supported formats: PDF, JPG, JPEG, PNG.")

    uploaded = st.file_uploader(
        "Upload Invoice",
        type=["pdf", "jpg", "jpeg", "png"],
        accept_multiple_files=False,
        key="invoice_uploader",
    )

    if uploaded is None:
        # Clearing the uploader removes any old invoice, save state and PDF so
        # a later upload cannot inherit another file's status or technician.
        if st.session_state.get("_invoice_flow_file_key"):
            reset_invoice_upload_workflow(st.session_state)
        return

    import hashlib as _hashlib
    original_invoice_bytes = uploaded.getvalue()
    active_file_key = _hashlib.sha256(original_invoice_bytes).hexdigest()
    upload_changed = bind_uploaded_invoice(
        st.session_state,
        active_file_key,
        original_invoice_bytes,
        uploaded.name,
    )

    already_saved_for_this_upload = (
        st.session_state.get("_invoice_save_status") == "saved"
        and st.session_state.get("_invoice_saved_file_key") == active_file_key
    )
    service_types = ["FSC", "Paid Service", "General", "Joyride", "Accident"]
    upload_service_type = st.selectbox(
        "Service Type",
        service_types,
        key="upload_service_type",
        disabled=already_saved_for_this_upload,
    )

    # OCR starts automatically as soon as a new upload is bound to this session.
    # The full source SHA-256 prevents reruns from scanning or mixing files again.
    if upload_changed or st.session_state.get("_invoice_ocr_status") in (None, "pending"):
        file_path = None
        st.session_state["_invoice_ocr_status"] = "processing"
        st.session_state.pop("_invoice_ocr_error", None)
        try:
            with hero_loading_context(
                "Processing Invoice...",
                "Reading invoice pages, recognizing item rows, and calculating invoice totals.",
            ):
                file_path = save_uploaded_file(uploaded)
                invoice_text = extract_invoice_text(file_path)
                if not invoice_text.strip():
                    raise RuntimeError("No readable text was found in this invoice.")
                parsed = parse_invoice(invoice_text)
                parsed["Source File Key"] = active_file_key
                parsed["Service Type"] = upload_service_type
                st.session_state["ocr_preview"] = parsed
                st.session_state["ocr_preview_file_key"] = active_file_key
                st.session_state["_invoice_ocr_status"] = "complete"
        except Exception as exc:
            logging.exception("Invoice OCR processing failed")
            st.session_state["_invoice_ocr_status"] = "failed"
            st.session_state["_invoice_ocr_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if file_path:
                try:
                    Path(file_path).unlink(missing_ok=True)
                except Exception:
                    logging.exception("Temporary invoice file cleanup failed")

    if st.session_state.get("_invoice_ocr_status") == "failed":
        st.error(f"Invoice processing failed: {st.session_state.get('_invoice_ocr_error', 'Unknown OCR error')}")
        st.info("Please clear this upload and upload the invoice again to retry processing.")
        return
    if st.session_state.get("_invoice_ocr_status") != "complete":
        st.info("Invoice processing is in progress.")
        return

    if st.session_state.get("ocr_preview_file_key") != active_file_key:
        st.error("The invoice summary does not match the currently uploaded file. Upload the invoice again.")
        return

    data = st.session_state.get("ocr_preview")
    if not isinstance(data, dict):
        st.error("Invoice summary could not be loaded. Please upload the invoice again.")
        return
    data["Service Type"] = upload_service_type

    ocr_stepper("Preview")
    st.markdown("<div class='section-title'>Invoice Summary</div>", unsafe_allow_html=True)

    def _invoice_number(value):
        try:
            number = float(str(value or 0).replace(",", "").replace("₹", "").strip())
            return round(number, 2) if math.isfinite(number) else 0.0
        except (TypeError, ValueError):
            return 0.0

    items = list(data.get("Items", []) or [])
    oil_items = [item for item in items if str(item.get("Classification", "")).strip() == "Oil"]
    spare_items = [item for item in items if str(item.get("Classification", "")).strip() == "Spare Part"]
    labour_items = [item for item in items if str(item.get("Classification", "")).strip() == "Labour"]
    other_items = [item for item in items if str(item.get("Classification", "")).strip() == "Other"]

    oil_amount, spare_amount = calculate_oil_and_spare_amounts(
        items,
        fallback_oil_amount=data.get("Oil Amount", 0),
        fallback_spare_amount=data.get("Spare Amount", 0),
    )
    labour_amount = round(sum(_invoice_number(item.get("Line Total")) for item in labour_items), 2)
    other_charges = round(sum(_invoice_number(item.get("Line Total")) for item in other_items), 2)
    spare_parts_count = len(spare_items)
    discount_amount = _invoice_number(data.get("Discount", 0))
    gst_amount = _invoice_number(data.get("GST / Tax", 0))
    round_off = _invoice_number(data.get("Round Off", 0))
    grand_total = _invoice_number(data.get("Total Amount", 0))

    invoice_number = str(data.get("Invoice Number", "") or "").strip().upper().replace(" ", "")
    invoice_date = str(data.get("Invoice Date", "") or "").strip()
    customer_name = str(data.get("Customer Name", "") or "").strip()
    customer_phone = str(data.get("Customer Phone", "") or "").strip()
    registration_number = str(data.get("Registration Number", "") or "").strip().upper().replace(" ", "")
    job_card_number = str(data.get("Job Card Number", "") or "").strip().upper().replace(" ", "")
    bike_model = str(data.get("Bike Model", "") or "").strip()
    oil_status = "Yes" if oil_amount > 0 else "No"

    details_frame = pd.DataFrame([
        {"Field": "Invoice Number", "Value": invoice_number or "Not detected"},
        {"Field": "Invoice Date", "Value": invoice_date or "Not detected"},
        {"Field": "Customer Name", "Value": customer_name or "Not detected"},
        {"Field": "Customer Phone", "Value": customer_phone or "Not detected"},
        {"Field": "Vehicle Registration Number", "Value": registration_number or "Not detected"},
        {"Field": "Chassis Number", "Value": str(data.get("Chassis Number", "") or "Not detected")},
        {"Field": "Job Card Number", "Value": job_card_number or "Not detected"},
        {"Field": "Bike Model", "Value": bike_model or "Not detected"},
        {"Field": "Service Type", "Value": upload_service_type},
    ])
    st.dataframe(details_frame, use_container_width=True, hide_index=True)

    st.markdown("<div class='section-title'>Billing Summary</div>", unsafe_allow_html=True)
    summary_rows = [
        {"Field": "Oil Change", "Amount": oil_status},
        {"Field": "Oil Amount", "Amount": f"₹{oil_amount:,.2f}"},
        {"Field": "Spare Parts Amount", "Amount": f"₹{spare_amount:,.2f}"},
        {"Field": "Labour Amount", "Amount": f"₹{labour_amount:,.2f}"},
        {"Field": "Other Charges", "Amount": f"₹{other_charges:,.2f}"},
        {"Field": "Discount", "Amount": f"₹{discount_amount:,.2f}"},
        {"Field": "GST / Tax", "Amount": f"₹{gst_amount:,.2f}"},
        {"Field": "Round Off", "Amount": f"₹{round_off:,.2f}"},
        {"Field": "Grand Total", "Amount": f"₹{grand_total:,.2f}"},
    ]
    st.dataframe(pd.DataFrame(summary_rows), use_container_width=True, hide_index=True)

    calculated_total = round(oil_amount + spare_amount + labour_amount + other_charges + round_off, 2)
    difference = round(grand_total - calculated_total, 2)
    if abs(difference) > 0.05:
        st.warning(
            f"Invoice total mismatch: item line totals + round off = ₹{calculated_total:,.2f}; "
            f"invoice grand total = ₹{grand_total:,.2f}; difference = ₹{difference:,.2f}. "
            "The invoice will not be saved while this mismatch remains."
        )

    original_warnings = data.get("Warnings", []) or []
    visible_warnings = []
    for warning in original_warnings:
        warning_text = str(warning)
        lowered_warning = warning_text.lower()
        if "part numbers need manual verification" in lowered_warning:
            continue
        if "item totals differ" in lowered_warning and abs(difference) <= 0.05:
            continue
        if "no invoice line items could be parsed" in lowered_warning:
            continue
        visible_warnings.append(warning_text)
    if visible_warnings:
        with st.expander("OCR extraction notes", expanded=True):
            for warning in visible_warnings:
                st.warning(warning)

    st.caption(
        "Storage limitation: the existing invoices worksheet has no columns for Invoice Date, Customer Name, "
        "Customer Phone, Other Charges, Discount, or GST / Tax. These extracted values remain view-only here. "
        "The existing Date column continues to store the ERP entry date; no unrelated column is repurposed."
    )
    st.caption("Google Sheets duplicate protection remains write-only and session-level; no invoice rows are read for this workflow.")

    required_missing = [
        field_name for field_name, value in [
            ("Invoice Number", invoice_number),
            ("Invoice Date", invoice_date),
        ] if not str(value or "").strip()
    ]
    if grand_total <= 0:
        required_missing.append("Grand Total")
    if required_missing:
        st.warning("Required values were not detected: " + ", ".join(required_missing))

    normalized_invoice_number = re.sub(r"[^A-Z0-9]", "", invoice_number.upper())
    invoice_number_incomplete = len(normalized_invoice_number) < 8
    if invoice_number and invoice_number_incomplete:
        st.warning("Invoice Number appears incomplete. Saving is blocked because the summary is view-only.")

    invoice_date_valid = False
    invoice_date_prefix = invoice_date[:10].strip()
    for date_format in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            datetime.strptime(invoice_date_prefix, date_format)
            invoice_date_valid = True
            break
        except ValueError:
            continue
    if invoice_date and not invoice_date_valid:
        st.warning("Invoice Date was not recognized. Saving is blocked because the summary is view-only.")

    save_disabled = bool(
        required_missing
        or invoice_number_incomplete
        or not invoice_date_valid
        or grand_total <= 0
    )

    current_user_id = str(st.session_state.get("user_id", "") or "").strip()
    current_employee_name = str(st.session_state.get("employee_name", "") or "").strip()
    save_status = str(st.session_state.get("_invoice_save_status", "not_saved") or "not_saved")
    authenticated_user_id = ""
    authenticated_employee_name = ""
    authentication_error = ""
    if save_status == "saved":
        try:
            authenticated_user_id, authenticated_employee_name = authenticated_technician(st.session_state)
        except Exception as auth_exc:
            authentication_error = str(auth_exc)
    saved_owner_matches = bool(
        authenticated_user_id
        and authenticated_user_id == current_user_id
        and authenticated_employee_name == current_employee_name
        and can_generate_invoice(st.session_state, active_file_key, authenticated_user_id, upload_service_type)
        and st.session_state.get("_invoice_saved_technician") == authenticated_employee_name
    )

    if save_status == "saved":
        if not saved_owner_matches:
            st.error(
                authentication_error
                or "This invoice was saved under a different signed-in account or service type. Sign in with the original account; do not save it again."
            )
            return
        st.success(f"Invoice saved successfully. Entry ID: {st.session_state.get('_invoice_saved_entry_id', '')}")

        generation_status = str(st.session_state.get("_invoice_generation_status", "not_generated") or "not_generated")
        if generation_status == "generated":
            try:
                current_user_id_check, current_technician_check = authenticated_technician(st.session_state)
                current_seal_path = find_official_seal(Path(__file__).resolve().parent)
                current_seal_sha256 = seal_asset_sha256(current_seal_path)
                generated_is_current = (
                    can_download_generated_invoice(st.session_state, active_file_key, current_user_id_check)
                    and st.session_state.get("_invoice_generated_technician") == current_technician_check
                    and st.session_state.get("_invoice_generated_source_sha256") == active_file_key
                    and st.session_state.get("_invoice_generated_seal_sha256") == current_seal_sha256
                )
                if not generated_is_current:
                    st.session_state.pop("_invoice_generated_pdf", None)
                    st.session_state["_invoice_generation_status"] = "failed"
                    st.session_state["_invoice_generation_error"] = "The generated PDF no longer matches the current upload, signed-in technician or corrected seal. Generate it again."
                    generation_status = "failed"
            except Exception as validation_exc:
                st.session_state.pop("_invoice_generated_pdf", None)
                st.session_state["_invoice_generation_status"] = "failed"
                st.session_state["_invoice_generation_error"] = str(validation_exc)
                generation_status = "failed"

        if generation_status == "generated" and st.session_state.get("_invoice_generated_pdf"):
            st.success("Verified invoice generated successfully.")
            st.download_button(
                "DOWNLOAD GENERATED INVOICE",
                data=st.session_state["_invoice_generated_pdf"],
                file_name=st.session_state.get("_invoice_generated_filename", "SELVA_MOTORS_VERIFIED_INVOICE.pdf"),
                mime="application/pdf",
                use_container_width=True,
                key=f"download_generated_invoice_{active_file_key}",
            )
        else:
            if generation_status == "failed":
                st.error(f"Verified invoice generation failed: {st.session_state.get('_invoice_generation_error', 'Unknown PDF error')}")
            generate_clicked = st.button(
                "GENERATE INVOICE",
                use_container_width=True,
                type="primary",
                key=f"generate_invoice_{active_file_key}",
            )
            if generate_clicked:
                st.session_state["_invoice_generation_status"] = "generating"
                st.session_state.pop("_invoice_generation_error", None)
                st.session_state.pop("_invoice_generated_pdf", None)
                try:
                    with st.spinner("Generating verified invoice PDF. Please wait."):
                        verified_user_id, verified_technician = authenticated_technician(st.session_state)
                        if verified_user_id != str(st.session_state.get("_invoice_saved_user_id", "")):
                            raise VerifiedBillError("The signed-in user does not match the user who saved this invoice. Sign in with the original account.")
                        if verified_technician != str(st.session_state.get("_invoice_saved_technician", "")):
                            raise VerifiedBillError("The signed-in technician does not match the saved invoice owner.")
                        source_bytes = bytes(st.session_state.get("_invoice_original_bytes") or b"")
                        if not source_bytes or _hashlib.sha256(source_bytes).hexdigest() != active_file_key:
                            raise VerifiedBillError("The original uploaded invoice changed. Upload and save it again before generating.")
                        seal_path = find_official_seal(Path(__file__).resolve().parent)
                        current_seal_sha256 = seal_asset_sha256(seal_path)
                        verified_at = app_now()
                        verified_pdf, verification_metadata = build_verified_bill_pdf(
                            original_bytes=source_bytes,
                            original_filename=st.session_state.get("_invoice_original_filename", uploaded.name),
                            technician_name=verified_technician,
                            seal_path=seal_path,
                            verified_at=verified_at,
                            return_metadata=True,
                        )
                        if not isinstance(verified_pdf, bytes) or not verified_pdf.startswith(b"%PDF"):
                            raise VerifiedBillError("The generated file is not a valid PDF.")
                        if int(verification_metadata.get("page_count", -1)) <= 0:
                            raise VerifiedBillError("The generated PDF page count could not be validated.")
                        st.session_state["_invoice_generated_pdf"] = verified_pdf
                        st.session_state["_invoice_generated_filename"] = safe_verified_bill_filename(
                            st.session_state.get("_invoice_original_filename", uploaded.name)
                        )
                        st.session_state["_invoice_generated_file_key"] = active_file_key
                        st.session_state["_invoice_generated_user_id"] = verified_user_id
                        st.session_state["_invoice_generated_technician"] = verified_technician
                        st.session_state["_invoice_generated_entry_id"] = st.session_state.get("_invoice_saved_entry_id")
                        st.session_state["_invoice_generated_source_sha256"] = _hashlib.sha256(source_bytes).hexdigest()
                        st.session_state["_invoice_generated_seal_sha256"] = current_seal_sha256
                        st.session_state["_invoice_generated_at"] = verified_at.strftime("%d-%m-%Y %I:%M:%S %p IST")
                        st.session_state["_invoice_generated_page_count"] = int(verification_metadata["page_count"])
                        st.session_state["_invoice_generated_target_page"] = int(verification_metadata["target_page"])
                        st.session_state["_invoice_generated_selection_reason"] = str(verification_metadata.get("selection_reason", ""))
                        st.session_state["_invoice_generation_status"] = "generated"
                    st.rerun()
                except Exception as generation_exc:
                    logging.exception("Verified invoice generation failed")
                    st.session_state.pop("_invoice_generated_pdf", None)
                    st.session_state["_invoice_generation_status"] = "failed"
                    st.session_state["_invoice_generation_error"] = f"{type(generation_exc).__name__}: {generation_exc}"
                    st.error(f"Verified invoice generation failed: {st.session_state['_invoice_generation_error']}")
    else:
        if save_status == "failed":
            st.error(f"Invoice save failed: {st.session_state.get('_invoice_save_error', 'Unknown Google Sheets error')}")
        elif save_status == "saving":
            st.info("Saving invoice. Please wait.")

        if st.button(
            "SAVE INVOICE",
            use_container_width=True,
            type="primary",
            disabled=save_disabled or save_status == "saving",
            key=f"save_invoice_{active_file_key}",
        ):
            st.session_state["_invoice_save_status"] = "saving"
            st.session_state.pop("_invoice_save_error", None)
            try:
                saved_user_id, saved_technician = authenticated_technician(st.session_state)
                duplicate_values = []
                normalized_job = normalize_invoice_jobcard_no(job_card_number)
                normalized_invoice = normalize_invoice_jobcard_no(invoice_number)
                if normalized_job:
                    duplicate_values.append(("invoice_jobcard_saved", normalized_job))
                if normalized_invoice:
                    duplicate_values.append(("invoice_number_saved", normalized_invoice))
                duplicate_keys = [f"{prefix}_{saved_user_id}_{value}" for prefix, value in duplicate_values]
                already_saved = next((key for key in duplicate_keys if st.session_state.get(key)), None)
                if already_saved:
                    raise RuntimeError("This Job Card / Invoice Number was already submitted in this signed-in session. No second invoice row was appended.")

                final_data = {
                    **data,
                    "Invoice Number": invoice_number,
                    "Invoice Date": invoice_date,
                    "Customer Name": customer_name,
                    "Customer Phone": customer_phone,
                    "Job Card Number": normalized_job,
                    "Registration Number": registration_number,
                    "Bike Model": bike_model,
                    "Service Type": upload_service_type,
                    "Items": items,
                    "Oil Change Status": oil_status,
                    "Oil Amount": oil_amount,
                    "Spare Parts Count": spare_parts_count,
                    "Spare Amount": spare_amount,
                    "Labour Amount": labour_amount,
                    "Other Charges": other_charges,
                    "Discount": discount_amount,
                    "GST / Tax": gst_amount,
                    "Round Off": round_off,
                    "Total Amount": grand_total,
                    "Technician Name": saved_technician,
                    "User ID": saved_user_id,
                }
                with st.spinner("Saving invoice details to Google Sheets. Please wait."):
                    saved_entry_id = save_invoice_entry_from_data(final_data, entry_type="OCR Upload")
                if not saved_entry_id:
                    raise RuntimeError("Google Sheets did not confirm that the invoice was saved.")
                for duplicate_key in duplicate_keys:
                    st.session_state[duplicate_key] = saved_entry_id
                st.session_state["_invoice_save_status"] = "saved"
                st.session_state["_invoice_save_error"] = ""
                st.session_state["_invoice_saved_entry_id"] = saved_entry_id
                st.session_state["_invoice_saved_file_key"] = active_file_key
                st.session_state["_invoice_saved_user_id"] = saved_user_id
                st.session_state["_invoice_saved_technician"] = saved_technician
                st.session_state["_invoice_saved_service_type"] = upload_service_type
                st.session_state["_invoice_generation_status"] = "not_generated"
                st.rerun()
            except Exception as save_exc:
                logging.exception("Invoice save failed")
                st.session_state["_invoice_save_status"] = "failed"
                st.session_state["_invoice_save_error"] = f"{type(save_exc).__name__}: {save_exc}"
                st.error(f"Invoice save failed: {st.session_state['_invoice_save_error']}")

# ============================================================
# REPORTS
# ============================================================
# ============================================================
# SEARCH
# ============================================================

# ============================================================
# CUSTOMER SERVICE HISTORY
# ============================================================

# ============================================================
# MANUAL INVOICE GENERATOR
# ============================================================
def _manual_bill_technician_options(force_refresh: bool = False) -> list[str]:
    """Return the active technician names from the existing employees worksheet.

    Results are cached per signed-in session for five minutes; no read occurs on
    every widget edit or Streamlit rerun.
    """
    cached = st.session_state.get("_manual_bill_technician_cache") or {}
    try:
        age = time_module.time() - float(cached.get("fetched_at", 0))
    except (TypeError, ValueError):
        age = float("inf")
    current_user_id = str(st.session_state.get("user_id", "") or "").strip()
    if (not force_refresh and isinstance(cached.get("names"), list)
            and cached.get("user_id") == current_user_id and 0 <= age <= 300):
        return list(cached["names"])
    _ensure_sheets_gateway()
    names = sheets_read_manual_bill_technician_names()
    st.session_state["_manual_bill_technician_cache"] = {
        "names": list(names), "user_id": current_user_id, "fetched_at": time_module.time(),
    }
    return list(names)


def _manual_bill_bike_model_options() -> list[str]:
    """Load all model names from the ERP's existing vehicle_catalogue.json source."""
    cached = st.session_state.get("_manual_bill_model_catalogue")
    if isinstance(cached, list) and cached:
        return list(cached)
    catalogue_path = Path(__file__).resolve().parent / "vehicle_catalogue.json"
    if not catalogue_path.is_file():
        raise FileNotFoundError(
            "The ERP vehicle_catalogue.json model source is missing; no incomplete model list was substituted."
        )
    try:
        catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"The existing Hero bike model catalogue could not be read: {exc}") from exc
    categories = catalogue.get("categories", {}) if isinstance(catalogue, dict) else {}
    names: list[str] = []
    seen: set[str] = set()
    for models in categories.values() if isinstance(categories, dict) else []:
        if not isinstance(models, list):
            continue
        for model in models:
            name = str(model.get("name", "") if isinstance(model, dict) else "").strip()
            if name and name.casefold() not in seen:
                names.append(name)
                seen.add(name.casefold())
    if not names:
        raise RuntimeError("The existing Hero bike model catalogue contains no model names.")
    st.session_state["_manual_bill_model_catalogue"] = list(names)
    return names


def _manual_bill_actor_errors(technician_name: str, manager_id: str) -> list[str]:
    errors = []
    if not str(technician_name or "").strip():
        errors.append("Select a Technician Name from the existing technician list.")
    if not str(manager_id or "").strip():
        errors.append("The logged-in Manager ID is unavailable. Sign in again before generating the bill.")
    return errors


def _manual_bill_reset_for_new_bill():
    """Clear only Manual Bill page state; do not touch inventory or other modules."""
    prefixes = (
        "_manual_bill_", "manual_bill_", "manual_spare_name_", "manual_part_number_",
        "manual_qty_", "manual_rate_",
    )
    for key in list(st.session_state.keys()):
        if key.startswith(prefixes):
            st.session_state.pop(key, None)
    st.session_state["_manual_bill_session_id"] = uuid.uuid4().hex
    st.session_state["_manual_bill_inventory_items"] = []
    st.session_state["_manual_bill_other_items"] = []
    st.session_state["_manual_bill_other_entry_nonce"] = 0
    st.session_state["_manual_bill_labour_amount"] = 0.0


def _manual_bill_invalidate_verification():
    """Invalidate verification and generated output after any bill edit."""
    for key in (
        "_manual_bill_verified_fingerprint", "_manual_bill_generated_fingerprint",
        "_manual_bill_generated_pdf_bytes", "_manual_bill_generated_pdf_name",
        "_manual_bill_generated_pdf_path",
    ):
        st.session_state.pop(key, None)


def _uppercase_session_value(key: str):
    """Keep description text visually uppercase while the user types."""
    st.session_state[key] = str(st.session_state.get(key, "") or "").upper()


def _manual_parts_inventory_snapshot(force_refresh: bool = False) -> list[dict[str, Any]]:
    """Session-cache the single Manual Parts Inventory tab; refresh only on demand/expiry."""
    _ensure_sheets_gateway()
    cached = st.session_state.get("_manual_parts_inventory_snapshot") or {}
    try:
        age = time_module.time() - float(cached.get("fetched_at", 0))
    except (TypeError, ValueError):
        age = float("inf")
    rows = cached.get("records")
    if (
        not force_refresh and isinstance(rows, list)
        and 0 <= age <= 300
    ):
        return [dict(row) for row in rows]

    records = sheets_read_manual_parts_inventory()
    st.session_state["_manual_parts_inventory_snapshot"] = {
        "records": [dict(row) for row in records],
        "fetched_at": time_module.time(),
    }
    return [dict(row) for row in records]


def _manual_inventory_price(item: Mapping[str, Any]) -> Decimal:
    raw = re.sub(r"[₹,\s]", "", str(item.get("Price", "") or ""))
    try:
        value = Decimal(raw).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Inventory Price is invalid for Part Number {item.get('Part Number', '')}.") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError(f"Inventory Price must be greater than zero for Part Number {item.get('Part Number', '')}.")
    return value


def _manual_bill_inventory_index(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for item in records:
        part_number = normalize_part_number(item.get("Part Number", ""))
        if part_number:
            indexed[part_number] = dict(item)
    return indexed


def _manual_bill_refresh_selected_parts(
    selected_items: list[dict[str, Any]], records: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve every bill line against the latest inventory snapshot and use its saved rate/name."""
    indexed = _manual_bill_inventory_index(records)
    refreshed: list[dict[str, Any]] = []
    errors: list[str] = []
    for item in selected_items:
        part_number = normalize_part_number(item.get("Part Number", ""))
        inventory_item = indexed.get(part_number)
        if inventory_item is None:
            errors.append(f"Part Number {part_number} no longer exists in Manual Parts Inventory.")
            refreshed.append(dict(item))
            continue
        try:
            rate = _manual_inventory_price(inventory_item)
        except ValueError as exc:
            errors.append(str(exc))
            refreshed.append(dict(item))
            continue
        try:
            qty = int(item.get("Qty", 0))
        except (TypeError, ValueError):
            qty = 0
        description = str(inventory_item.get("Part Description", "") or "").strip().upper()
        if not description:
            errors.append(f"Part Number {part_number} has no Part Description in inventory.")
        refreshed.append({
            **dict(item),
            "Part Number": str(inventory_item.get("Part Number", part_number)).strip(),
            "Spare Name": description,
            "Qty": qty,
            "Rate": rate,
            "Amount": (Decimal(qty) * rate).quantize(Decimal("0.01")),
            "Inventory Source": True,
        })
    return refreshed, errors


def _manual_bill_spare_rows(selected_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for index, item in enumerate(selected_items, start=1):
        try:
            qty = int(item.get("Qty", 0))
            rate = Decimal(str(item.get("Rate", 0))).quantize(Decimal("0.01"))
        except (TypeError, ValueError, InvalidOperation):
            qty, rate = 0, Decimal("0.00")
        rows.append({
            "S.No": index,
            "Part Number": str(item.get("Part Number", "")).strip(),
            "Spare Name": str(item.get("Spare Name", "")).strip().upper(),
            "Qty": qty,
            "Rate": rate,
            "Amount": (Decimal(qty) * rate).quantize(Decimal("0.01")),
            "Inventory Source": True,
        })
    return rows


def _process_qr_inventory_scan_event(scan_event: Mapping[str, Any]):
    """Shared camera/photo payload path: one QR parser and one inventory action."""
    event_id = str(scan_event.get("scan_event_id", "")).strip()
    if not event_id:
        return
    processed_ids = list(st.session_state.get("_qr_inventory_processed_event_ids", []))
    if event_id in processed_ids:
        return
    processed_ids.append(event_id)
    st.session_state["_qr_inventory_processed_event_ids"] = processed_ids[-200:]
    try:
        if scan_event.get("error"):
            st.session_state["_qr_inventory_last_error"] = str(scan_event.get("error"))
            st.session_state.pop("_qr_inventory_pending_part", None)
            st.session_state.pop("_qr_inventory_last_result", None)
            return
        parsed = parse_spare_part_qr(str(scan_event.get("raw_text", "")))
        result = sheets_process_manual_parts_inventory_qr(parsed.part_number, parsed.price, description=None)
        result["QR Quantity"] = parsed.encoded_quantity
        result["QR Price"] = parsed.price
        result["Source"] = str(scan_event.get("source", "camera"))
        st.session_state["_qr_inventory_last_result"] = result
        st.session_state["_qr_inventory_last_error"] = ""
        if result.get("status") == "new_part":
            st.session_state["_qr_inventory_pending_part"] = {
                "Part Number": parsed.part_number, "Price": parsed.price,
                "QR Quantity": parsed.encoded_quantity,
            }
        else:
            st.session_state.pop("_qr_inventory_pending_part", None)
            if result.get("status") in {"price_updated", "saved"}:
                st.session_state.pop("_manual_parts_inventory_snapshot", None)
    except (SpareQRValidationError, ValueError) as exc:
        st.session_state["_qr_inventory_last_error"] = str(exc)
        st.session_state.pop("_qr_inventory_pending_part", None)
        st.session_state.pop("_qr_inventory_last_result", None)
    except Exception as exc:
        st.session_state["_qr_inventory_last_error"] = (
            f"Inventory check failed: {type(exc).__name__}: {exc}. No inventory save was confirmed."
        )
        st.session_state.pop("_qr_inventory_pending_part", None)
        st.session_state.pop("_qr_inventory_last_result", None)


def page_qr_scan_inventory():
    """Separate QR Scan option for maintaining the existing Manual Parts Inventory."""
    page_hero("QR Scan", "Register spare parts in the existing Manual Parts Inventory.", "Inventory")
    st.caption("QR Scan is separate from Manual Bill. Scan a packet QR or upload a QR photo; the QR quantity is not saved as stock.")

    refresh_col, note_col = st.columns([1.15, 2.85])
    try:
        # First visit initializes the exact inventory worksheet/header when
        # needed. The session snapshot prevents a Sheets read on every rerun.
        inventory_records = _manual_parts_inventory_snapshot()
        note_col.caption(
            f"Manual Parts Inventory connected · {len(inventory_records)} part(s). "
            "If the exact tab is missing, the app creates it; blank or combined headers are repaired safely."
        )
    except Exception as exc:
        note_col.error(f"Inventory setup/check failed: {type(exc).__name__}: {exc}")

    if refresh_col.button("Refresh Inventory", key="qr_inventory_refresh", use_container_width=True):
        try:
            records = _manual_parts_inventory_snapshot(force_refresh=True)
            st.success(f"Inventory refreshed. {len(records)} part(s) found.")
        except Exception as exc:
            st.error(f"Unable to refresh Manual Parts Inventory: {type(exc).__name__}: {exc}")

    try:
        scan_event = render_manual_bill_qr_scanner(key="manual_parts_inventory_qr_scanner")
        _process_qr_inventory_scan_event(scan_event if isinstance(scan_event, dict) else {})
    except Exception as scanner_exc:
        st.error(f"Camera QR scanner is unavailable: {type(scanner_exc).__name__}: {scanner_exc}")

    uploaded_photo = st.file_uploader(
        "UPLOAD QR PHOTO", type=["jpg", "jpeg", "png", "webp"],
        key="qr_inventory_photo_upload", help="Choose a QR image from the gallery or take a photo using your phone's file picker.",
    )
    if uploaded_photo is not None and st.button(
        "DECODE QR PHOTO", key="qr_inventory_decode_photo", use_container_width=True
    ):
        try:
            photo_bytes = uploaded_photo.getvalue()
            raw_qr_text = decode_spare_part_qr_image(photo_bytes)
            # Each explicit Decode click is a new scan event, even when the
            # same gallery photo is intentionally submitted again later.
            _process_qr_inventory_scan_event({
                "scan_event_id": f"photo-{uuid.uuid4().hex}",
                "raw_text": raw_qr_text,
                "source": "photo",
            })
            st.rerun()
        except SpareQRValidationError as photo_exc:
            st.session_state["_qr_inventory_last_error"] = str(photo_exc)
            st.session_state.pop("_qr_inventory_pending_part", None)
            st.session_state.pop("_qr_inventory_last_result", None)
        except Exception as photo_exc:
            st.session_state["_qr_inventory_last_error"] = (
                f"QR photo decoding failed: {type(photo_exc).__name__}: {photo_exc}. No inventory write was made."
            )
            st.session_state.pop("_qr_inventory_pending_part", None)
            st.session_state.pop("_qr_inventory_last_result", None)

    if st.session_state.get("_qr_inventory_last_error"):
        st.error(st.session_state["_qr_inventory_last_error"])

    result = st.session_state.get("_qr_inventory_last_result")
    if isinstance(result, dict):
        status = result.get("status")
        st.markdown("---")
        st.subheader("Scanned QR Details")
        data_col1, data_col2, data_col3 = st.columns(3)
        data_col1.metric("Part Number", str(result.get("Part Number", "—")))
        data_col2.metric("QR Quantity", str(result.get("QR Quantity", "—")))
        price_value = result.get("QR Price", result.get("Price", result.get("Existing Price", "—")))
        if isinstance(price_value, Decimal):
            data_col3.metric("QR Price", f"₹{price_value:,.2f}")
        else:
            data_col3.metric("QR Price", str(price_value))

        if status == "saved":
            st.success("PART SAVED TO MANUAL PARTS INVENTORY")
            st.write(f"**Part Number:** {result.get('Part Number', '')}")
            st.write(f"**Part Description:** {result.get('Part Description', '')}")
            st.write(f"**Price:** ₹{result.get('Price', Decimal('0')):,.2f}")
        elif status == "part_already_exists":
            st.success("PART ALREADY EXISTS")
            st.write(f"**Part Number:** {result.get('Part Number', '')}")
            st.write(f"**Part Description:** {result.get('Part Description', '')}")
            st.write(f"**Existing Price:** ₹{result.get('Existing Price', Decimal('0')):,.2f}")
            st.caption("No Google Sheets write was performed.")
        elif status == "price_updated":
            st.warning("PRICE INCREASE DETECTED")
            st.write(f"**Part Number:** {result.get('Part Number', '')}")
            st.write(f"**Existing Price:** ₹{result.get('Existing Price', Decimal('0')):,.2f}")
            st.write(f"**New QR Price:** ₹{result.get('QR Price', Decimal('0')):,.2f}")
            st.success("Inventory Price cell updated successfully. No other cell was changed.")
        elif status == "lower_price":
            st.warning("LOWER PRICE DETECTED")
            st.write(f"**Part Number:** {result.get('Part Number', '')}")
            st.write(f"**Existing Price:** ₹{result.get('Existing Price', Decimal('0')):,.2f}")
            st.write(f"**New QR Price:** ₹{result.get('QR Price', Decimal('0')):,.2f}")
            st.caption("Existing higher price was kept. No Google Sheets write was performed.")

    pending = st.session_state.get("_qr_inventory_pending_part")
    if isinstance(pending, dict):
        st.markdown("---")
        st.subheader("NEW PART DETECTED")
        st.text_input(
            "Part Number", value=str(pending.get("Part Number", "")),
            key="_qr_inventory_new_part_number", disabled=True,
        )
        description_key = "_qr_inventory_new_part_description"
        pending_part_number = normalize_part_number(pending.get("Part Number", ""))
        if st.session_state.get("_qr_inventory_description_part_number") != pending_part_number:
            # Reset the text value before the widget is instantiated for a new
            # pending part. Never mutate a widget key after creating its widget.
            st.session_state[description_key] = ""
            st.session_state["_qr_inventory_description_part_number"] = pending_part_number
        st.session_state.setdefault(description_key, "")
        description = st.text_input(
            "Part Description", key=description_key,
            placeholder="Enter part description", on_change=_uppercase_session_value,
            args=(description_key,),
        )
        st.text_input(
            "QR Price", value=f"₹{Decimal(str(pending.get('Price'))):,.2f}",
            key="_qr_inventory_new_part_price", disabled=True,
        )
        if st.button("SAVE TO INVENTORY", key="qr_inventory_save_new_part", type="primary", use_container_width=True):
            try:
                normalized_description = str(description or "").strip().upper()
                if not normalized_description:
                    st.error("Part Description is required before saving.")
                else:
                    save_result = sheets_process_manual_parts_inventory_qr(
                        str(pending.get("Part Number", "")), pending.get("Price"), normalized_description
                    )
                    save_result["QR Quantity"] = pending.get("QR Quantity")
                    save_result["QR Price"] = pending.get("Price")
                    st.session_state["_qr_inventory_last_result"] = save_result
                    st.session_state["_qr_inventory_last_error"] = ""
                    st.session_state.pop("_qr_inventory_pending_part", None)
                    st.session_state.pop("_manual_parts_inventory_snapshot", None)
                    if save_result.get("status") == "saved":
                        st.success(
                            f"Saved: {save_result['Part Number']} | {save_result['Part Description']} | "
                            f"₹{save_result['Price']:,.2f}"
                        )
                    else:
                        st.info("Inventory was checked again before saving; the part already exists. Review the latest scan result above.")
                    st.rerun()
            except Exception as exc:
                st.error(f"Inventory save failed: {type(exc).__name__}: {exc}")


def page_manual_invoice():
    """Manual Bill uses the saved Manual Parts Inventory; no QR scanner exists here."""
    page_hero("Manual Bill", "Search saved inventory, select parts and enter quantity only.", "PDF Bill")

    if "_manual_bill_session_id" not in st.session_state:
        st.session_state["_manual_bill_session_id"] = uuid.uuid4().hex
        st.session_state["_manual_bill_inventory_items"] = []
        st.session_state["_manual_bill_other_items"] = []
        st.session_state["_manual_bill_other_entry_nonce"] = 0
        st.session_state["_manual_bill_labour_amount"] = 0.0
    st.session_state.setdefault("_manual_bill_inventory_items", [])
    st.session_state.setdefault("_manual_bill_other_items", [])
    st.session_state.setdefault("_manual_bill_other_entry_nonce", 0)
    bill_already_generated = bool(st.session_state.get("_manual_bill_generated_pdf_bytes"))

    if bill_already_generated and st.button("Start New Manual Bill", key="manual_bill_new_bill", use_container_width=True):
        _manual_bill_reset_for_new_bill()
        st.rerun()

    manager_id = str(st.session_state.get("user_id", "") or "").strip()
    st.info(f"Manager ID: {manager_id or 'Unavailable — please sign in again'}")

    technician_load_error = ""
    try:
        technician_names = _manual_bill_technician_options()
    except Exception as technician_exc:
        technician_names = []
        technician_load_error = (
            f"Technician list could not be loaded from the existing employees worksheet: "
            f"{type(technician_exc).__name__}: {technician_exc}"
        )
        st.error(technician_load_error)

    try:
        bike_model_options = _manual_bill_bike_model_options()
        bike_model_load_error = ""
    except Exception as model_exc:
        bike_model_options = []
        bike_model_load_error = f"Bike model list could not be loaded: {type(model_exc).__name__}: {model_exc}"
        st.error(bike_model_load_error)

    customer_col1, customer_col2 = st.columns(2)
    customer_name = customer_col1.text_input(
        "Customer Name", key="manual_bill_customer_name", disabled=bill_already_generated,
        on_change=_uppercase_session_value, args=("manual_bill_customer_name",),
    )
    reg_no = customer_col2.text_input(
        "Registration Number", key="manual_bill_registration_number", disabled=bill_already_generated,
        on_change=_uppercase_session_value, args=("manual_bill_registration_number",),
        placeholder="TN51AM5000 or TN50A3456",
    )
    if bike_model_options:
        bike_choice = customer_col1.selectbox(
            "Bike Model", bike_model_options + ["OTHER"],
            key="manual_bill_bike_model_select", disabled=bill_already_generated,
        )
        if bike_choice == "OTHER":
            bike_model = customer_col1.text_input(
                "Enter Other Model", key="manual_bill_bike_model_other",
                disabled=bill_already_generated, on_change=_uppercase_session_value,
                args=("manual_bill_bike_model_other",), placeholder="Enter model name in any case",
            ).strip().upper()
        else:
            bike_model = bike_choice
    else:
        bike_model = ""
    service_type = customer_col2.selectbox(
        "Service Type", ["FSC", "Paid Service", "General", "Joyride", "Accident", "MANUAL"],
        key="manual_bill_service_type", disabled=bill_already_generated,
    )
    technician_col, actor_col = st.columns([1.5, 1.0])
    if technician_names:
        current_employee = str(st.session_state.get("employee_name", "") or "").strip()
        default_index = (technician_names.index(current_employee) + 1) if current_employee in technician_names else 0
        technician_name = technician_col.selectbox(
            "Technician Name", [""] + technician_names, index=default_index,
            format_func=lambda value: value if value else "Select Technician",
            key="manual_bill_selected_technician", disabled=bill_already_generated,
        )
    else:
        technician_name = ""
        if not technician_load_error:
            technician_col.warning("No active Technician accounts were found in the existing employees master.")
        technician_col.selectbox(
            "Technician Name", [""], format_func=lambda _value: "No active technicians found",
            key="manual_bill_selected_technician_empty", disabled=True,
        )
    actor_col.caption("Selected technician is printed separately from the logged-in Manager ID.")

    st.subheader("Search Manual Parts Inventory")
    refresh_col, search_col = st.columns([1.0, 3.0])
    if refresh_col.button("Refresh Inventory", key="manual_bill_refresh_inventory", disabled=bill_already_generated):
        try:
            _manual_parts_inventory_snapshot(force_refresh=True)
            st.success("Manual Parts Inventory refreshed.")
            st.rerun()
        except Exception as exc:
            st.error(f"Inventory refresh failed: {type(exc).__name__}: {exc}")

    inventory_records = []
    inventory_error = ""
    try:
        inventory_records = _manual_parts_inventory_snapshot()
    except Exception as exc:
        inventory_error = f"Manual Parts Inventory could not be loaded: {type(exc).__name__}: {exc}"
        st.error(inventory_error)

    search_text = search_col.text_input(
        "SEARCH PART NUMBER / DESCRIPTION", key="manual_bill_inventory_search",
        placeholder="Type Part Number or Part Description", disabled=bill_already_generated,
    )
    if search_text.strip() and not inventory_error:
        query = search_text.strip().casefold()
        matching = [
            item for item in inventory_records
            if query in str(item.get("Part Number", "")).casefold()
            or query in str(item.get("Part Description", "")).casefold()
        ]
        matching.sort(key=lambda item: (
            0 if query == str(item.get("Part Number", "")).casefold()
            or query == str(item.get("Part Description", "")).casefold() else 1,
            str(item.get("Part Number", "")).casefold(),
        ))
        if not matching:
            st.info("No matching spare part found in Manual Parts Inventory.")
        else:
            st.caption(f"{len(matching)} matching part(s). Select a part to add it to this bill.")
            selected_part_numbers = {
                normalize_part_number(item.get("Part Number", ""))
                for item in st.session_state.get("_manual_bill_inventory_items", [])
            }
            for item in matching[:50]:
                part_number = str(item.get("Part Number", "")).strip()
                description = str(item.get("Part Description", "")).strip().upper()
                part_key = hashlib.sha256(normalize_part_number(part_number).encode("utf-8")).hexdigest()[:12]
                try:
                    price = _manual_inventory_price(item)
                    price_label = f"₹{price:,.2f}"
                    price_ok = True
                except ValueError:
                    price = Decimal("0.00")
                    price_label = "Invalid Price"
                    price_ok = False
                with st.container(border=True):
                    info_col, price_col, action_col = st.columns([2.8, 1.0, 1.0])
                    info_col.markdown(f"**{part_number}**")
                    info_col.caption(description or "Description missing in inventory")
                    price_col.metric("Price", price_label)
                    already_added = normalize_part_number(part_number) in selected_part_numbers
                    if action_col.button(
                        "ADDED" if already_added else "SELECT",
                        key=f"manual_bill_select_part_{part_key}",
                        disabled=bill_already_generated or already_added or not price_ok or not description,
                        use_container_width=True,
                    ):
                        amount = price.quantize(Decimal("0.01"))
                        selected = [dict(row) for row in st.session_state.get("_manual_bill_inventory_items", [])]
                        selected.append({
                            "Part Number": part_number, "Spare Name": description,
                            "Qty": 1, "Rate": price, "Amount": amount,
                            "Inventory Source": True,
                        })
                        st.session_state["_manual_bill_inventory_items"] = selected
                        _manual_bill_invalidate_verification()
                        st.rerun()

    st.subheader("Selected Spare Parts")
    selected_items = [dict(item) for item in st.session_state.get("_manual_bill_inventory_items", [])]
    spare_rows = []
    remove_part_key = None
    if not selected_items:
        st.info("No spare parts selected yet. Search the inventory above.")
    for index, item in enumerate(selected_items, start=1):
        part_number = str(item.get("Part Number", "")).strip()
        part_id = hashlib.sha256(normalize_part_number(part_number).encode("utf-8")).hexdigest()[:12]
        description = str(item.get("Spare Name", "")).strip().upper()
        try:
            rate = Decimal(str(item.get("Rate", 0))).quantize(Decimal("0.01"))
        except (TypeError, ValueError, InvalidOperation):
            rate = Decimal("0.00")
        qty_key = f"_manual_bill_qty_{part_id}"
        st.session_state.setdefault(qty_key, max(1, int(item.get("Qty", 1))))
        with st.container(border=True):
            part_col, qty_col, rate_col, amount_col, remove_col = st.columns([1.65, 0.75, 0.95, 1.05, 0.65])
            part_col.markdown(f"**{part_number}**")
            part_col.caption(description)
            qty = qty_col.number_input(
                "Quantity", min_value=1, step=1, key=qty_key, disabled=bill_already_generated,
            )
            amount = (Decimal(int(qty)) * rate).quantize(Decimal("0.01"))
            rate_col.metric("Rate", f"₹{rate:,.2f}")
            amount_col.metric("Amount", f"₹{amount:,.2f}")
            if remove_col.button("Remove", key=f"manual_bill_remove_part_{part_id}", disabled=bill_already_generated):
                remove_part_key = normalize_part_number(part_number)
            item.update({"Qty": int(qty), "Rate": rate, "Amount": amount, "Spare Name": description})
            spare_rows.append({
                "S.No": index, "Part Number": part_number, "Spare Name": description,
                "Qty": int(qty), "Rate": rate, "Amount": amount, "Inventory Source": True,
            })
    if remove_part_key:
        st.session_state["_manual_bill_inventory_items"] = [
            row for row in selected_items
            if normalize_part_number(row.get("Part Number", "")) != remove_part_key
        ]
        st.session_state.pop(f"_manual_bill_qty_{hashlib.sha256(remove_part_key.encode('utf-8')).hexdigest()[:12]}", None)
        _manual_bill_invalidate_verification()
        st.rerun()
    st.session_state["_manual_bill_inventory_items"] = selected_items

    st.subheader("ADD OTHER")
    nonce = int(st.session_state.get("_manual_bill_other_entry_nonce", 0))
    new_description_key = f"manual_bill_other_new_description_{nonce}"
    new_amount_key = f"manual_bill_other_new_amount_{nonce}"
    st.session_state.setdefault(new_description_key, "")
    other_input_col, other_amount_col, other_add_col = st.columns([2.5, 1.0, 0.9])
    new_other_description = other_input_col.text_input(
        "Other Description", key=new_description_key, placeholder="Description (CAPITAL LETTERS)",
        disabled=bill_already_generated, on_change=_uppercase_session_value, args=(new_description_key,),
    )
    new_other_amount = other_amount_col.number_input(
        "Amount (₹) – Optional", min_value=0.0, value=0.0, step=1.0, format="%.2f",
        key=new_amount_key, disabled=bill_already_generated,
    )
    if other_add_col.button("ADD OTHER", key=f"manual_bill_add_other_{nonce}", disabled=bill_already_generated):
        description = str(new_other_description or "").strip().upper()
        amount_value = Decimal(str(new_other_amount or 0)).quantize(Decimal("0.01"))
        if not description:
            st.error("Enter an Other Description. Amount may remain ₹0.00.")
        else:
            other_items = [dict(item) for item in st.session_state.get("_manual_bill_other_items", [])]
            other_items.append({
                "id": uuid.uuid4().hex, "Type": "Other",
                "Description": description, "Amount": amount_value,
            })
            st.session_state["_manual_bill_other_items"] = other_items
            st.session_state["_manual_bill_other_entry_nonce"] = nonce + 1
            _manual_bill_invalidate_verification()
            st.rerun()

    st.subheader("Other Entries")
    other_items = [dict(item) for item in st.session_state.get("_manual_bill_other_items", [])]
    remove_other_id = None
    if not other_items:
        st.caption("No Other entries added.")
    for index, item in enumerate(other_items, start=1):
        item_id = str(item.get("id", item.get("ID", index)))
        description_key = f"manual_bill_other_description_{item_id}"
        amount_key = f"manual_bill_other_amount_{item_id}"
        st.session_state.setdefault(description_key, str(item.get("Description", "")).upper())
        try:
            st.session_state.setdefault(amount_key, float(item.get("Amount", 0) or 0))
        except (TypeError, ValueError):
            st.session_state.setdefault(amount_key, 0.0)
        with st.container(border=True):
            other_col1, other_col2, other_col3 = st.columns([2.8, 1.0, 0.8])
            description = other_col1.text_input(
                f"Other Description {index}", key=description_key,
                disabled=bill_already_generated, on_change=_uppercase_session_value, args=(description_key,),
            )
            amount_value = other_col2.number_input(
                f"Other Amount {index} (₹)", min_value=0.0, step=1.0, format="%.2f",
                key=amount_key, disabled=bill_already_generated,
            )
            if other_col3.button("Remove", key=f"manual_bill_remove_other_{item_id}", disabled=bill_already_generated):
                remove_other_id = item_id
            item["Description"] = str(description or "").strip().upper()
            item["Amount"] = Decimal(str(amount_value or 0)).quantize(Decimal("0.01"))
    if remove_other_id is not None:
        st.session_state["_manual_bill_other_items"] = [
            item for item in other_items if str(item.get("id", item.get("ID", ""))) != remove_other_id
        ]
        _manual_bill_invalidate_verification()
        st.rerun()
    st.session_state["_manual_bill_other_items"] = other_items

    st.session_state.setdefault("_manual_bill_labour_amount", 0.0)
    labour_amount = st.number_input(
        "Labour Amount (₹) – Optional", min_value=0.0, value=0.0, step=1.0, format="%.2f",
        key="_manual_bill_labour_amount", disabled=bill_already_generated,
    )

    st.subheader("Combined Bill Review")
    if not spare_rows and not other_items:
        st.info("Add at least one Spare Part or Other entry to this bill.")
    serial = 1
    for row in spare_rows:
        with st.container(border=True):
            st.caption(f"{serial}. PART")
            st.markdown(f"**{row['Part Number']}** — {row['Spare Name']}")
            review_col1, review_col2, review_col3 = st.columns(3)
            review_col1.metric("Qty", str(row["Qty"]))
            review_col2.metric("Rate", f"₹{row['Rate']:,.2f}")
            review_col3.metric("Amount", f"₹{row['Amount']:,.2f}")
        serial += 1
    for item in other_items:
        amount = Decimal(str(item.get("Amount", 0) or 0)).quantize(Decimal("0.01"))
        with st.container(border=True):
            st.caption(f"{serial}. OTHER")
            st.markdown(f"**{str(item.get('Description', '')).upper() or 'EMPTY OTHER ROW'}**")
            st.metric("Amount", f"₹{amount:,.2f}")
        serial += 1

    spare_total = sum((Decimal(str(row["Amount"])) for row in spare_rows), Decimal("0.00"))
    other_total = sum((Decimal(str(item.get("Amount", 0) or 0)) for item in other_items), Decimal("0.00"))
    labour_total = Decimal(str(labour_amount or 0)).quantize(Decimal("0.01"))
    total_amount = (spare_total + other_total + labour_total).quantize(Decimal("0.01"))
    total_col1, total_col2 = st.columns(2)
    total_col1.metric("Spare Parts Amount", f"₹{spare_total:,.2f}")
    total_col2.metric("FINAL BILL TOTAL", f"₹{total_amount:,.2f}")
    with st.expander("View Amount Breakdown"):
        st.write(f"Other Amount: ₹{other_total:,.2f}")
        st.write(f"Labour Amount: ₹{labour_total:,.2f}")

    current_fingerprint = bill_fingerprint(
        customer_name, reg_no, bike_model, service_type, spare_rows, labour_amount, other_items,
        technician_name=technician_name, manager_id=manager_id,
    )
    verified_fingerprint = st.session_state.get("_manual_bill_verified_fingerprint")
    generated_fingerprint = st.session_state.get("_manual_bill_generated_fingerprint")
    if verified_fingerprint and verified_fingerprint != current_fingerprint:
        _manual_bill_invalidate_verification()
        verified_fingerprint = None
        generated_fingerprint = None
    if generated_fingerprint and generated_fingerprint != current_fingerprint:
        _manual_bill_invalidate_verification()
        generated_fingerprint = None

    st.subheader("Verify and Generate")
    if not verified_fingerprint and not bill_already_generated:
        if st.button("Verify Bill", key="manual_bill_verify", type="primary", use_container_width=True):
            try:
                fresh_inventory = _manual_parts_inventory_snapshot(force_refresh=True)
                fresh_selected, inventory_errors = _manual_bill_refresh_selected_parts(selected_items, fresh_inventory)
                st.session_state["_manual_bill_inventory_items"] = fresh_selected
                fresh_spare_rows = _manual_bill_spare_rows(fresh_selected)
                errors = list(inventory_errors) + validate_manual_bill(
                    customer_name, reg_no, bike_model, service_type,
                    fresh_spare_rows, labour_amount, other_items,
                ) + _manual_bill_actor_errors(technician_name, manager_id)
                if technician_load_error:
                    errors.append("Technician master could not be verified; bill generation is blocked.")
                if bike_model_load_error:
                    errors.append("Hero bike model source could not be verified; bill generation is blocked.")
                if errors:
                    for message in errors:
                        st.error(message)
                else:
                    st.session_state["_manual_bill_verified_fingerprint"] = bill_fingerprint(
                        customer_name, reg_no, bike_model, service_type,
                        fresh_spare_rows, labour_amount, other_items,
                        technician_name=technician_name, manager_id=manager_id,
                    )
                    st.session_state.pop("_manual_bill_generation_error", None)
                    st.rerun()
            except Exception as exc:
                st.error(f"Bill verification could not read the latest inventory: {type(exc).__name__}: {exc}")
    elif verified_fingerprint:
        st.success("Bill verified. Generate Bill is now available.")

    current_fingerprint = bill_fingerprint(
        customer_name, reg_no, bike_model, service_type, spare_rows, labour_amount, other_items,
        technician_name=technician_name, manager_id=manager_id,
    )
    verified_now = st.session_state.get("_manual_bill_verified_fingerprint") == current_fingerprint
    generated_now = (
        st.session_state.get("_manual_bill_generated_fingerprint") == current_fingerprint
        and bool(st.session_state.get("_manual_bill_generated_pdf_bytes"))
    )
    if verified_now and not generated_now and not bill_already_generated:
        if st.button("Generate Bill", key="manual_bill_generate", type="primary", use_container_width=True):
            try:
                latest_inventory = _manual_parts_inventory_snapshot(force_refresh=True)
                latest_selected, inventory_errors = _manual_bill_refresh_selected_parts(selected_items, latest_inventory)
                latest_rows = _manual_bill_spare_rows(latest_selected)
                latest_fingerprint = bill_fingerprint(
                    customer_name, reg_no, bike_model, service_type, latest_rows, labour_amount, other_items,
                    technician_name=technician_name, manager_id=manager_id,
                )
                if inventory_errors:
                    for message in inventory_errors:
                        st.error(message)
                elif latest_fingerprint != current_fingerprint:
                    st.session_state["_manual_bill_inventory_items"] = latest_selected
                    _manual_bill_invalidate_verification()
                    st.warning("Inventory details or price changed after verification. Review the updated bill and verify again.")
                    st.rerun()
                else:
                    errors = validate_manual_bill(
                        customer_name, reg_no, bike_model, service_type, latest_rows, labour_amount, other_items
                    ) + _manual_bill_actor_errors(technician_name, manager_id)
                    if technician_load_error:
                        errors.append("Technician master could not be verified; bill generation is blocked.")
                    if bike_model_load_error:
                        errors.append("Hero bike model source could not be verified; bill generation is blocked.")
                    if errors:
                        for message in errors:
                            st.error(message)
                    else:
                        generated_pdf = {}

                        def _build_saved_manual_bill_record(new_bill_id: str) -> dict[str, Any]:
                            pdf_path_value = generate_manual_bill_pdf(
                                customer_name, reg_no, bike_model, latest_rows, labour_amount,
                                service_type, other_rows=other_items, bill_id=new_bill_id,
                                technician_name=technician_name, manager_id=manager_id,
                            )
                            pdf_payload = Path(pdf_path_value).read_bytes()
                            if not pdf_payload.startswith(b"%PDF") or len(pdf_payload) < 100:
                                raise RuntimeError("Generated bill PDF is empty or invalid.")
                            generated_pdf["bytes"] = pdf_payload
                            generated_pdf["path"] = str(pdf_path_value)
                            return {
                                "Manual Bill ID": new_bill_id,
                                "Date": today_str(),
                                "Technician Name": technician_name,
                                "User ID": manager_id,
                                "Customer Name": str(customer_name or "").strip().upper(),
                                "Registration Number": clean_reg_no(reg_no),
                                "Bike Model": bike_model,
                                "Service Type": service_type,
                                "Labour Amount": float(labour_total),
                                "Spare Parts Count": len(latest_rows),
                                "Oil Count": sum(
                                    1 for row in latest_rows
                                    if re.search(r"Hero\s*4T\s*PLUS|\boil\b", str(row.get("Spare Name", "")), flags=re.I)
                                ),
                                "Total Amount": float(total_amount),
                                "PDF File": str(pdf_path_value),
                                "Status": "Generated",
                            }

                        bill_id, saved_bill_record = sheets_create_manual_bill_with_daily_id(
                            app_now().strftime("%Y%m%d"), _build_saved_manual_bill_record
                        )
                        pdf_bytes = generated_pdf["bytes"]
                        pdf_path = str(saved_bill_record["PDF File"])
                        st.session_state["_manual_bill_generated_bill_id"] = bill_id
                        st.session_state["_manual_bill_generated_pdf_bytes"] = pdf_bytes
                        st.session_state["_manual_bill_generated_pdf_name"] = Path(pdf_path).name
                        st.session_state["_manual_bill_generated_pdf_path"] = pdf_path
                        st.session_state["_manual_bill_generated_fingerprint"] = current_fingerprint
                        st.session_state["_manual_bill_generation_error"] = ""
                        st.rerun()
            except Exception as generation_exc:
                st.session_state.pop("_manual_bill_generated_pdf_bytes", None)
                st.session_state.pop("_manual_bill_generated_fingerprint", None)
                st.session_state["_manual_bill_generation_error"] = (
                    f"{type(generation_exc).__name__}: {generation_exc}"
                )
                st.error(f"Bill generation failed: {st.session_state['_manual_bill_generation_error']}")

    if st.session_state.get("_manual_bill_generation_error"):
        st.error(f"Bill generation failed: {st.session_state['_manual_bill_generation_error']}")

    generated_now = (
        st.session_state.get("_manual_bill_generated_fingerprint") == current_fingerprint
        and bool(st.session_state.get("_manual_bill_generated_pdf_bytes"))
    )
    if generated_now:
        st.success(
            f"Bill generated successfully. Bill ID: "
            f"{st.session_state.get('_manual_bill_generated_bill_id', 'Saved')}"
        )
        st.download_button(
            "Download / Print Manual Bill",
            data=st.session_state["_manual_bill_generated_pdf_bytes"],
            file_name=st.session_state.get("_manual_bill_generated_pdf_name", "Selva_Motors_Manual_Bill.pdf"),
            mime="application/pdf",
            key=f"manual_bill_download_{st.session_state['_manual_bill_session_id']}",
        )

# ============================================================
# DELETE INVOICE REQUEST
# ============================================================


# ============================================================
# CENTRAL GOOGLE SHEETS ACCESS POLICY + APP ROUTING
# ============================================================
import hashlib
import hmac
import secrets

from device_registry import FirestoreDeviceRegistry, new_device_token
from device_token_bridge import (
    read_attendance_qr_fragment,
    read_browser_device_token,
    request_qr_geolocation,
    store_browser_device_token,
)
from attendance_qr import QRScanRateLimiter, build_attendance_qr_url, gps_accuracy_allowed

_QR_SCAN_RATE_LIMITER = QRScanRateLimiter(max_attempts=10, window_seconds=60.0)
_QR_SCAN_RATE_LIMIT_LOCK = threading.RLock()

# Multi-branch attendance helpers. The separate module is shipped beside
# app.py; the inline fallback keeps older deployments working if Streamlit
# Cloud is still serving an older/missing helper file during a partial update.
try:
    from branch_attendance import (
        BRANCHES,
        attendance_date_time_fields,
        normalize_branch,
        resolve_gps_config,
        validate_gps_config,
    )
except ImportError as _branch_import_error:
    logging.warning(
        "branch_attendance.py could not be imported (%s); using the matching "
        "backward-compatible helpers embedded in app.py.",
        _branch_import_error,
    )

    BRANCHES = ("Kilvelur", "Thirukkuvalai")
    _BRANCH_LOOKUP = {name.casefold(): name for name in BRANCHES}

    def normalize_branch(value):
        return _BRANCH_LOOKUP.get(str(value or "").strip().casefold())

    def validate_gps_config(latitude, longitude, radius):
        try:
            lat = float(str(latitude).strip())
            lon = float(str(longitude).strip())
            allowed_radius = float(str(radius).strip())
        except (TypeError, ValueError):
            return None, "Latitude, Longitude and Allowed Radius are all required numeric values."
        if not (-90.0 <= lat <= 90.0):
            return None, "Latitude must be between -90 and 90."
        if not (-180.0 <= lon <= 180.0):
            return None, "Longitude must be between -180 and 180."
        if not (1.0 <= allowed_radius <= 100000.0):
            return None, "Allowed Radius must be between 1 and 100000 metres."
        return {
            "latitude": lat,
            "longitude": lon,
            "allowed_radius": allowed_radius,
        }, ""

    def resolve_gps_config(branch_value, settings, legacy_kilvelur):
        branch = normalize_branch(branch_value)
        if not branch:
            return None, (
                "Your employee Location is missing or invalid. Contact Admin to "
                "assign Kilvelur or Thirukkuvalai."
            )
        record = settings.get(branch)
        if record is None:
            if branch == "Kilvelur":
                cfg, error = validate_gps_config(
                    legacy_kilvelur.get("latitude"),
                    legacy_kilvelur.get("longitude"),
                    legacy_kilvelur.get("allowed_radius"),
                )
                if cfg:
                    return {"branch": branch, **cfg, "source": "legacy_code"}, ""
                return None, (
                    "Existing Kilvelur GPS values are invalid; Admin configuration is required."
                )
            return None, "Your branch GPS settings are not configured. Contact Admin."
        cfg, error = validate_gps_config(
            record.get("Latitude"),
            record.get("Longitude"),
            record.get("Allowed Radius"),
        )
        if not cfg:
            return None, (
                f"{branch} GPS settings are incomplete or invalid. Contact Admin. {error}"
            )
        return {"branch": branch, **cfg, "source": "google_sheets"}, ""

    def attendance_date_time_fields(now=None):
        current = now or datetime.now(APP_TZ)
        if current.tzinfo is None:
            current = current.replace(tzinfo=APP_TZ)
        else:
            current = current.astimezone(APP_TZ)
        return {
            "Date": current.strftime("%d-%m-%Y"),
            "Time": current.strftime("%I:%M:%S %p"),
        }

# Import the local Google Sheets gateway as a module first.  A direct
# ``from google_sheet import ...`` can fail on Streamlit Cloud when an older
# module object is still cached after a GitHub update.  Reload that module if
# the attendance capability API is missing, then bind the validated exports.
import importlib

_expected_google_sheet = (Path(_APP_ROOT) / "google_sheet.py").resolve()
try:
    import google_sheet as _google_sheet_module
    _loaded_google_sheet = Path(getattr(_google_sheet_module, "__file__", "")).resolve()
    if _loaded_google_sheet != _expected_google_sheet:
        # Discard a same-named module imported from outside this repository.
        sys.modules.pop("google_sheet", None)
        importlib.invalidate_caches()
        _google_sheet_module = importlib.import_module("google_sheet")
    if (
        not callable(getattr(_google_sheet_module, "configure_attendance_append_capability", None))
        or not callable(getattr(_google_sheet_module, "read_spare_master", None))
    ):
        importlib.invalidate_caches()
        _google_sheet_module = importlib.reload(_google_sheet_module)
except Exception as _google_sheet_load_error:
    raise RuntimeError(
        "SELVA MOTORS could not load the repository's google_sheet.py. "
        "Upload app.py and google_sheet.py from the same updated ZIP, then reboot "
        "the Streamlit app. Original error: "
        f"{type(_google_sheet_load_error).__name__}: {_google_sheet_load_error}"
    ) from _google_sheet_load_error

_required_google_sheet_exports = (
    "append_row",
    "ensure_employee_location_column",
    "ensure_branch_settings_sheet",
    "approve_delete_request",
    "configure_default_gateway",
    "configure_attendance_append_capability",
    "ensure_rto_worksheet",
    "read_rto_record",
    "create_rto_record",
    "update_rto_record",
    "register_rto_plate_code",
    "verify_rto_collection_code",
    "complete_rto_handover",
    "request_rto_old_received",
    "list_rto_old_received_approvals",
    "decide_rto_old_received_approval",
    "delete_row",
    "get_api_call_audit_summary",
    "read_sheet",
    "reset_api_call_audit",
    "update_range",
    "update_branch_settings_rows",
    "read_employee_record_for_attendance_qr",
    "read_spare_master",
    "read_manual_parts_inventory",
    "process_manual_parts_inventory_qr",
    "read_manual_bill_technician_names",
    "create_manual_bill_with_daily_id",
)
_missing_google_sheet_exports = [
    name for name in _required_google_sheet_exports
    if not callable(getattr(_google_sheet_module, name, None))
]
if _missing_google_sheet_exports:
    raise RuntimeError(
        "The deployed google_sheet.py is out of sync with app.py. Missing functions: "
        + ", ".join(_missing_google_sheet_exports)
        + ". Upload BOTH app.py and google_sheet.py from the same updated ZIP, "
        "then reboot Streamlit. Attendance security has not been disabled."
    )

sheets_append_row = _google_sheet_module.append_row
sheets_ensure_employee_location_column = _google_sheet_module.ensure_employee_location_column
sheets_ensure_branch_settings_sheet = _google_sheet_module.ensure_branch_settings_sheet
sheets_approve_delete_request = _google_sheet_module.approve_delete_request
configure_default_gateway = _google_sheet_module.configure_default_gateway
configure_attendance_append_capability = _google_sheet_module.configure_attendance_append_capability
sheets_delete_row = _google_sheet_module.delete_row
get_api_call_audit_summary = _google_sheet_module.get_api_call_audit_summary
sheets_read_sheet = _google_sheet_module.read_sheet
reset_api_call_audit = _google_sheet_module.reset_api_call_audit
sheets_update_range = _google_sheet_module.update_range
sheets_update_branch_settings_rows = _google_sheet_module.update_branch_settings_rows
sheets_read_employee_record_for_attendance_qr = _google_sheet_module.read_employee_record_for_attendance_qr
sheets_read_spare_master = _google_sheet_module.read_spare_master
sheets_read_manual_parts_inventory = _google_sheet_module.read_manual_parts_inventory
sheets_process_manual_parts_inventory_qr = _google_sheet_module.process_manual_parts_inventory_qr
sheets_read_manual_bill_technician_names = _google_sheet_module.read_manual_bill_technician_names
sheets_create_manual_bill_with_daily_id = _google_sheet_module.create_manual_bill_with_daily_id
sheets_ensure_rto_worksheet = _google_sheet_module.ensure_rto_worksheet
sheets_read_rto_record = _google_sheet_module.read_rto_record
sheets_create_rto_record = _google_sheet_module.create_rto_record
sheets_update_rto_record = _google_sheet_module.update_rto_record
sheets_register_rto_plate_code = _google_sheet_module.register_rto_plate_code
sheets_verify_rto_collection_code = _google_sheet_module.verify_rto_collection_code
sheets_complete_rto_handover = _google_sheet_module.complete_rto_handover
sheets_request_rto_old_received = _google_sheet_module.request_rto_old_received
sheets_list_rto_old_received_approvals = _google_sheet_module.list_rto_old_received_approvals
sheets_decide_rto_old_received_approval = _google_sheet_module.decide_rto_old_received_approval

from report_center import render_report_center

# The Google Sheets gateway also rejects direct attendance appends; only this
# app's fully validated attendance path can present the private capability.
_ATTENDANCE_WRITE_CAPABILITY = configure_attendance_append_capability(_ATTENDANCE_WRITE_CAPABILITY)


def _ensure_sheets_gateway():
    sheet_id = str(st.secrets.get("SHEET_ID", "")).strip()
    configured_id = st.session_state.get("_sheets_gateway_id")
    if configured_id != sheet_id:
        configure_default_gateway(sheet_id, SHEETS)
        st.session_state["_sheets_gateway_id"] = sheet_id


def ensure_rto_worksheet():
    _ensure_sheets_gateway()
    return sheets_ensure_rto_worksheet()


def read_rto_records(force_refresh=False):
    """Load one A:M snapshot, reusing it only while within the five-minute TTL."""
    _ensure_sheets_gateway()
    snapshot = st.session_state.get("_rto_snapshot") or {}
    try:
        snapshot_age = time_module.time() - float(snapshot.get("fetched_at_epoch"))
    except (TypeError, ValueError):
        snapshot_age = float("inf")
    if (not force_refresh and snapshot.get("valid")
            and 0 <= snapshot_age <= 300
            and isinstance(snapshot.get("frame"), pd.DataFrame)):
        return snapshot["frame"].copy()

    frame = sheets_read_sheet("rto", purpose="rto", columns=SHEETS["rto"])
    refreshed = app_now().strftime("%d-%m-%Y %I:%M:%S %p IST")
    frame.attrs["sheets_fetched_at"] = refreshed
    st.session_state["_rto_snapshot"] = {
        "frame": frame.copy(),
        "fetched_at": refreshed,
        "fetched_at_epoch": time_module.time(),
        "status": "Fresh",
        "valid": True,
    }
    return frame.copy()


def create_rto_record(row):
    """Create a month-scoped numeric Bike Sales Number and reconcile session snapshot."""
    _ensure_sheets_gateway()
    ok, message = sheets_create_rto_record(row)
    if ok:
        snapshot = st.session_state.get("_rto_snapshot") or {}
        frame = snapshot.get("frame")
        row_number = row.get("_row_number") if isinstance(row, dict) else None
        if snapshot.get("valid") and isinstance(frame, pd.DataFrame) and row_number is not None:
            frame_index = int(row_number) - 2
            expected = {column: str(row.get(column, "") or "") for column in SHEETS["rto"]}
            updated = frame.copy()
            try:
                if frame_index == len(updated):
                    updated.loc[frame_index] = expected
                elif 0 <= frame_index < len(updated) and not str(updated.iloc[frame_index].get("Bike Sales Number", "") or "").strip():
                    for column, value in expected.items():
                        updated.at[updated.index[frame_index], column] = value
                else:
                    raise ValueError("Append response row does not map to the next snapshot row")
                snapshot["frame"] = updated
                snapshot["status"] = "Updated"
                snapshot["updated_at"] = app_now().strftime("%d-%m-%Y %I:%M:%S %p IST")
                snapshot["fetched_at_epoch"] = time_module.time()
                snapshot["valid"] = True
                st.session_state["_rto_snapshot"] = snapshot
            except Exception:
                snapshot["valid"] = False
                snapshot["status"] = "Needs Refresh"
                st.session_state["_rto_snapshot"] = snapshot
        elif snapshot:
            snapshot["valid"] = False
            snapshot["status"] = "Needs Refresh"
            st.session_state["_rto_snapshot"] = snapshot
    elif st.session_state.get("_rto_snapshot"):
        # A failed save may mean another session advanced this month's serial.
        # Never keep showing the old preview as verified after that attempt.
        snapshot = st.session_state["_rto_snapshot"]
        snapshot["valid"] = False
        snapshot["status"] = "Needs Refresh"
        st.session_state["_rto_snapshot"] = snapshot
    return ok, message


def _refresh_rto_snapshot_customer(bike_sales_number, entry_month, expected_row_number):
    """Refresh only the just-written A:M customer row; never reload the worksheet."""
    for key in ("_rto_generated_report", "_rto_pending_collection_pdf",
                "_rto_pending_collection_pdf_name", "_rto_pending_collection_pdf_snapshot_token",
                "_rto_monthly_search_context", "_rto_monthly_search_result_ids"):
        st.session_state.pop(key, None)
    snapshot = st.session_state.get("_rto_snapshot")
    frame = snapshot.get("frame") if isinstance(snapshot, dict) else None
    if not snapshot or not snapshot.get("valid") or not isinstance(frame, pd.DataFrame):
        if isinstance(snapshot, dict):
            snapshot["valid"] = False
            snapshot["status"] = "Needs Refresh"
        return False
    try:
        age = time_module.time() - float(snapshot.get("fetched_at_epoch"))
    except (TypeError, ValueError):
        age = float("inf")
    if age < 0 or age > 300:
        snapshot["valid"] = False
        snapshot["status"] = "Needs Refresh"
        st.session_state["_rto_snapshot"] = snapshot
        return False
    try:
        fresh_record = sheets_read_rto_record(bike_sales_number, entry_month, int(expected_row_number))
        frame_index = int(expected_row_number) - 2
        if frame_index < 0 or frame_index >= len(frame):
            raise ValueError("Selected worksheet row is outside the loaded RTO snapshot")
        existing = frame.iloc[frame_index]
        if (str(existing.get("Bike Sales Number", "") or "").strip().casefold() != str(bike_sales_number).strip().casefold()
                or str(existing.get("RTO Entry Month", "") or "").strip() != str(entry_month).strip()):
            raise ValueError("Snapshot row identity does not match the saved customer")
        updated = frame.copy()
        for column in SHEETS["rto"]:
            updated.at[updated.index[frame_index], column] = str(fresh_record.get(column, "") or "")
        # Any search/report derived from the previous frame must be re-evaluated.
        updated.attrs.update(frame.attrs)
        updated.attrs["rto_snapshot_id"] = uuid.uuid4().hex
        updated.attrs["rto_snapshot_scope"] = "rto:A:M"
        snapshot.update({
            "frame": updated,
            "snapshot_id": updated.attrs["rto_snapshot_id"],
            "fetched_at": app_now().strftime("%d-%m-%Y %I:%M:%S %p IST"),
            "fetched_at_epoch": time_module.time(),
            "updated_at": app_now().strftime("%d-%m-%Y %I:%M:%S %p IST"),
            "status": "Updated",
            "valid": True,
        })
        st.session_state["_rto_snapshot"] = snapshot
        for key in ("_rto_search_result_ids", "_rto_search_context", "_rto_search_match_types",
                    "_rto_monthly_search_context", "_rto_monthly_search_result_ids",
                    "_rto_generated_report", "_rto_pending_collection_pdf",
                    "_rto_pending_collection_pdf_name", "_rto_pending_collection_pdf_snapshot_token"):
            st.session_state.pop(key, None)
        return True
    except Exception:
        snapshot["valid"] = False
        snapshot["status"] = "Needs Refresh"
        st.session_state["_rto_snapshot"] = snapshot
        return False


def update_rto_record(bike_sales_number, entry_month, expected_row_number, changes):
    """Update exact customer cells and refresh only that customer row."""
    _ensure_sheets_gateway()
    ok, message = sheets_update_rto_record(bike_sales_number, entry_month, expected_row_number, changes)
    if ok:
        _refresh_rto_snapshot_customer(bike_sales_number, entry_month, expected_row_number)
    elif st.session_state.get("_rto_snapshot"):
        snapshot = st.session_state["_rto_snapshot"]
        snapshot["valid"] = False
        snapshot["status"] = "Needs Refresh"
        st.session_state["_rto_snapshot"] = snapshot
    return ok, message


def _invalidate_rto_snapshot_after_secure_write(bike_sales_number=None, entry_month=None, expected_row_number=None):
    if bike_sales_number is not None and entry_month is not None and expected_row_number is not None:
        _refresh_rto_snapshot_customer(bike_sales_number, entry_month, expected_row_number)
    else:
        snapshot = st.session_state.get("_rto_snapshot")
        if isinstance(snapshot, dict):
            snapshot["valid"] = False
            snapshot["status"] = "Needs Refresh"
            st.session_state["_rto_snapshot"] = snapshot
        st.session_state.pop("_rto_generated_report", None)


def register_rto_plate_code(bike_sales_number, entry_month, expected_row_number, fingerprint):
    _ensure_sheets_gateway()
    ok, message = sheets_register_rto_plate_code(bike_sales_number, entry_month, expected_row_number, fingerprint)
    if ok:
        _invalidate_rto_snapshot_after_secure_write(bike_sales_number, entry_month, expected_row_number)
    return ok, message


def verify_rto_collection_code(bike_sales_number, entry_month, expected_row_number, candidate_hmac):
    _ensure_sheets_gateway()
    return sheets_verify_rto_collection_code(bike_sales_number, entry_month, expected_row_number, candidate_hmac)


def complete_rto_handover(bike_sales_number, entry_month, expected_row_number, candidate_hmac, handover_confirmed):
    _ensure_sheets_gateway()
    ok, message = sheets_complete_rto_handover(
        bike_sales_number, entry_month, expected_row_number, candidate_hmac, handover_confirmed
    )
    if ok:
        _invalidate_rto_snapshot_after_secure_write(bike_sales_number, entry_month, expected_row_number)
    return ok, message


def request_rto_old_received(bike_sales_number, entry_month, expected_row_number):
    _ensure_sheets_gateway()
    ok, message = sheets_request_rto_old_received(bike_sales_number, entry_month, expected_row_number)
    if ok:
        _invalidate_rto_snapshot_after_secure_write(bike_sales_number, entry_month, expected_row_number)
    return ok, message


def list_rto_old_received_approvals():
    _ensure_sheets_gateway()
    return sheets_list_rto_old_received_approvals()


def decide_rto_old_received_approval(request_id, approve):
    _ensure_sheets_gateway()
    ok, message = sheets_decide_rto_old_received_approval(request_id, approve=approve)
    if ok:
        identity = st.session_state.pop("_rto_last_admin_approval_identity", None)
        if isinstance(identity, dict):
            _invalidate_rto_snapshot_after_secure_write(
                identity.get("bike_sales_number"), identity.get("entry_month"), identity.get("row_number")
            )
        else:
            _invalidate_rto_snapshot_after_secure_write()
    return ok, message


def page_rto():
    from rto_module import render_rto_page
    page_hero("RTO – Registration Follow-up", "Step-by-step bike registration tracking through RC Download", "RTO")
    render_rto_page(
        ensure_worksheet=ensure_rto_worksheet,
        read_records=read_rto_records,
        create_record=create_rto_record,
        update_record=update_rto_record,
        register_plate_code=register_rto_plate_code,
        verify_collection_code=verify_rto_collection_code,
        complete_handover=complete_rto_handover,
        request_old_received=request_rto_old_received,
        list_old_received_approvals=list_rto_old_received_approvals,
        decide_old_received_approval=decide_rto_old_received_approval,
    )


def get_device_registry():
    """Build/cache the private Firestore registry; missing setup fails closed."""
    service_info = dict(st.secrets.get("gcp_service_account", {}) or {})
    project_id = str(
        st.secrets.get("DEVICE_REGISTRY_PROJECT_ID", "")
        or service_info.get("project_id", "")
    ).strip()
    pepper = str(st.secrets.get("DEVICE_TOKEN_PEPPER", "") or "")
    if not project_id:
        raise RuntimeError("DEVICE_REGISTRY_PROJECT_ID or gcp_service_account.project_id is required.")
    if len(pepper.encode("utf-8")) < 32:
        raise RuntimeError("DEVICE_TOKEN_PEPPER must be configured as a secret with at least 32 bytes.")
    if not service_info:
        raise RuntimeError("gcp_service_account is missing from Streamlit secrets.")

    pepper_digest = hashlib.sha256(pepper.encode("utf-8")).hexdigest()
    with _DEVICE_REGISTRY_LOCK:
        cache = _DEVICE_REGISTRY_CACHE
        if (
            cache.get("registry") is not None
            and cache.get("project_id") == project_id
            and cache.get("pepper_digest") == pepper_digest
        ):
            return cache["registry"]
        try:
            from google.cloud import firestore
            from google.oauth2 import service_account
            credentials = service_account.Credentials.from_service_account_info(
                service_info,
                scopes=["https://www.googleapis.com/auth/datastore"],
            )
            db = firestore.Client(project=project_id, credentials=credentials)
            registry = FirestoreDeviceRegistry(
                db=db, pepper=pepper, transactional=firestore.transactional
            )
        except Exception as exc:
            raise RuntimeError(
                "Private device registry could not connect. Enable Cloud Firestore and grant the service account "
                f"Cloud Datastore User access. Details: {type(exc).__name__}: {exc}"
            ) from exc
        _DEVICE_REGISTRY_CACHE.update({
            "project_id": project_id,
            "pepper_digest": pepper_digest,
            "registry": registry,
        })
        return registry


def device_browser_storage_key():
    """Application-specific localStorage key; the sheet ID itself is not exposed."""
    sheet_id = str(st.secrets.get("SHEET_ID", "")).strip()
    namespace = hashlib.sha256(sheet_id.encode("utf-8")).hexdigest()[:20]
    return f"selva_motors_device_v1_{namespace}"


def read_employee_directory_for_device_admin():
    """Read only non-secret employee identity fields after an explicit Admin search."""
    if not is_admin():
        raise PermissionError("Admin access only.")
    _ensure_sheets_gateway()
    frame = sheets_read_sheet(
        "employees", purpose="employee_admin",
        columns=["User ID", "Employee Name", "Role", "Status", "Location"],
    )
    # read_sheet preserves physical worksheet order, including blank rows. The
    # resulting index therefore maps to the actual Google Sheets row (header=1).
    frame["_sheet_row"] = [int(index) + 2 for index in frame.index]
    return frame


def clear_attendance_duplicate_cache():
    global _ATTENDANCE_DUPLICATE_CACHE
    with _ATTENDANCE_DUPLICATE_CACHE_LOCK:
        _ATTENDANCE_DUPLICATE_CACHE = {"sheet_id": "", "cached_at": 0.0, "records": set(), "error": ""}


def attendance_record_exists_for_date(employee_id, date_text, force_refresh=False):
    """Check legacy records with only Date and User ID columns.

    A short cache limits repeated reads; Firestore's transactionally-created
    daily claim is the cross-session concurrency guard.
    """
    global _ATTENDANCE_DUPLICATE_CACHE
    sheet_id = str(st.secrets.get("SHEET_ID", "")).strip()
    now_ts = time_module.time()
    with _ATTENDANCE_DUPLICATE_CACHE_LOCK:
        cache = dict(_ATTENDANCE_DUPLICATE_CACHE)
        if (
            not force_refresh
            and cache.get("sheet_id") == sheet_id
            and now_ts - cache.get("cached_at", 0.0) <= 10
        ):
            if cache.get("error"):
                raise RuntimeError(cache["error"])
            return (str(date_text), str(employee_id).strip().casefold()) in cache.get("records", set())
    try:
        _ensure_sheets_gateway()
        frame = sheets_read_sheet(
            "attendance", purpose="attendance_guard", columns=["Date", "User ID"]
        )
        records = set()
        for _, row in frame.iterrows():
            saved_date = str(row.get("Date", "") or "").strip()
            saved_user = str(row.get("User ID", "") or "").strip().casefold()
            if saved_date and saved_user:
                records.add((saved_date, saved_user))
        error = ""
    except Exception as exc:
        records = set()
        error = f"Attendance duplicate check failed: {type(exc).__name__}: {exc}"
    with _ATTENDANCE_DUPLICATE_CACHE_LOCK:
        _ATTENDANCE_DUPLICATE_CACHE = {
            "sheet_id": sheet_id, "cached_at": now_ts, "records": records, "error": error
        }
    if error:
        raise RuntimeError(error)
    return (str(date_text), str(employee_id).strip().casefold()) in records


def ensure_attendance_device_registration():
    """Require a valid browser token before branch GPS or attendance controls appear."""
    if not st.session_state.get("logged_in"):
        st.error("Your login session is invalid. Please log in again.")
        return False
    employee_id = str(st.session_state.get("user_id", "")).strip()
    if not employee_id:
        st.error("Authenticated Employee ID is missing. Please log in again.")
        return False
    try:
        registry = get_device_registry()
    except Exception as exc:
        st.error("Device security service is not configured or unavailable. Attendance is blocked.")
        st.caption(str(exc))
        return False

    pending_token = str(st.session_state.get("_device_registration_pending", "") or "")
    if pending_token:
        store_key = "selva-device-store-" + hashlib.sha256(pending_token.encode("utf-8")).hexdigest()[:16]
        store_result = store_browser_device_token(
            device_browser_storage_key(), pending_token, component_key=store_key
        )
        if store_result is None:
            st.info("Securing this browser registration…")
            return False
        if not isinstance(store_result, dict) or not store_result.get("ok"):
            st.error("Browser device storage is unavailable. Enable browser storage and retry; attendance is blocked.")
            return False
        registration = registry.register_first_device(employee_id, pending_token)
        if registration.get("ok"):
            st.session_state["_attendance_device_token"] = pending_token
            st.session_state.pop("_device_registration_pending", None)
            st.success("This browser is now registered to your employee account.")
            st.rerun()
        st.error(registration.get("message", "Device registration failed. Attendance is blocked."))
        return False

    try:
        browser_result = read_browser_device_token(
            device_browser_storage_key(), component_key="selva-device-token-read"
        )
    except Exception as exc:
        st.error("Browser device storage could not be checked. Attendance is blocked.")
        st.caption(f"{type(exc).__name__}: {exc}")
        return False
    if browser_result is None:
        st.info("Checking this browser's registered device…")
        return False
    if not isinstance(browser_result, dict) or not browser_result.get("ok"):
        st.error("Browser device storage is unavailable. Attendance is blocked; contact Admin or enable site storage.")
        return False

    token = str(browser_result.get("token", "") or "")
    if token:
        st.session_state["_attendance_device_token"] = token
        validation = registry.validate_device(employee_id, token)
        if validation.get("ok"):
            return True
        code = validation.get("code", "")
        if code in {"DEVICE_IN_USE", "ACCOUNT_BOUND", "REGISTRY_INCONSISTENT", "SERVICE_UNAVAILABLE"}:
            st.error(validation.get("message", "Device validation failed. Attendance is blocked."))
            return False
        status = registry.employee_status(employee_id)
        if status.get("status") == "REGISTERED" and code != "ADMIN_RESET_REQUIRED":
            st.error("This account is registered to another device. Contact Admin to reset your device registration.")
            return False
    else:
        st.session_state.pop("_attendance_device_token", None)
        status = registry.employee_status(employee_id)
        if status.get("status") == "REGISTERED":
            st.error("This account is registered to another device. Contact Admin to reset your device registration.")
            return False

    status = registry.employee_status(employee_id)
    if status.get("status") == "RESET_REQUIRED":
        st.warning("Admin has reset your previous device registration. Register this browser to continue.")
        button_label = "REGISTER REPLACEMENT DEVICE"
    else:
        st.info("This employee account does not have a registered device yet.")
        button_label = "REGISTER THIS DEVICE"
    st.caption("A browser token is stored locally. Browser reset, cleared site data, or another browser may appear as a new device and require Admin reset for an already-registered account.")
    if st.button(button_label, type="primary", use_container_width=True, key="register_attendance_device"):
        st.session_state["_device_registration_pending"] = new_device_token()
        st.rerun()
    return False


def ensure_local_work_dirs():
    """Create temporary-upload and generated-PDF folders; no business data is stored here."""
    UPLOAD_DIR.mkdir(exist_ok=True)
    PDF_DIR.mkdir(exist_ok=True)


def clear_storage_cache(sheet_name=None):
    """Invalidate only this Streamlit session's report cache after a successful write."""
    cache = st.session_state.get("_report_read_cache", {})
    if sheet_name:
        for key in list(cache):
            if key == sheet_name or key.startswith(f"{sheet_name}|"):
                cache.pop(key, None)
    else:
        cache.clear()
    st.session_state["_report_read_cache"] = cache
    if sheet_name == "invoices":
        for key in (
            "_report_result_service", "_report_result_daily", "_advanced_report_snapshot",
            "_advanced_report_source_snapshot", "_individual_monthly_report_result",
            "_todays_business_report_result", "_technician_daily_only_result",
            "_todays_selected_technician_report_result",
        ):
            st.session_state.pop(key, None)
        for key in list(st.session_state.keys()):
            if str(key).startswith(("_report_missing_audit_", "_individual_missing_audit_")):
                st.session_state.pop(key, None)
    elif sheet_name == "attendance":
        st.session_state.pop("_report_result_attendance", None)
        st.session_state.pop("_report_attendance_result_new", None)
        clear_attendance_duplicate_cache()
    elif sheet_name == "branch_settings":
        st.session_state.pop("_branch_settings_cache", None)


def read_sheet(sheet_name):
    """Backend deny-by-default. Normal application pages cannot read business data."""
    _ensure_sheets_gateway()
    return sheets_read_sheet(sheet_name, purpose=None, columns=SHEETS.get(sheet_name, []))


def read_branch_settings(force_refresh=False):
    """Read the small shared branch settings table once per process/short TTL."""
    global _BRANCH_SETTINGS_CACHE
    sheet_id = str(st.secrets.get("SHEET_ID", "")).strip()
    now_ts = time_module.time()
    with _BRANCH_SETTINGS_CACHE_LOCK:
        cache = dict(_BRANCH_SETTINGS_CACHE)
        if (
            not force_refresh
            and cache.get("sheet_id") == sheet_id
            and now_ts - cache.get("cached_at", 0) <= 30
        ):
            return cache.get("settings", {}), cache.get("error", "")
    try:
        _ensure_sheets_gateway()
        frame = sheets_read_sheet(
            "branch_settings", purpose="branch_config", columns=SHEETS["branch_settings"]
        )
        settings = {}
        for index, row in frame.iterrows():
            branch = normalize_branch(row.get("Branch", ""))
            if not branch:
                continue
            if branch in settings:
                settings = {}
                raise ValueError(
                    f"Duplicate '{branch}' rows found in branch_settings. Contact Admin; attendance is blocked for this configuration."
                )
            settings[branch] = {
                "Latitude": row.get("Latitude", ""),
                "Longitude": row.get("Longitude", ""),
                "Allowed Radius": row.get("Allowed Radius", ""),
                "row_number": int(index) + 2,
            }
        error = ""
    except Exception as exc:
        settings = {}
        error = f"{type(exc).__name__}: {exc}"
    with _BRANCH_SETTINGS_CACHE_LOCK:
        _BRANCH_SETTINGS_CACHE = {
            "sheet_id": sheet_id,
            "settings": settings,
            "error": error,
            "cached_at": now_ts,
        }
    return settings, error


def clear_branch_settings_cache():
    global _BRANCH_SETTINGS_CACHE
    with _BRANCH_SETTINGS_CACHE_LOCK:
        _BRANCH_SETTINGS_CACHE = {"sheet_id": "", "cached_at": 0.0, "settings": {}, "error": ""}


def get_employee_branch_gps_config(force_refresh=False):
    branch = normalize_branch(st.session_state.get("employee_location", ""))
    settings, settings_error = read_branch_settings(force_refresh=force_refresh)
    legacy = {
        "latitude": COMPANY_LAT,
        "longitude": COMPANY_LON,
        "allowed_radius": ALLOWED_RADIUS_METER,
    }
    if settings_error:
        # Keep existing Kilvelur attendance alive only when the new tab is absent.
        # Header errors, duplicates, and other read failures must fail closed.
        missing_tab = "WorksheetNotFound" in settings_error or "worksheet not found" in settings_error.lower()
        if branch == "Kilvelur" and missing_tab:
            return resolve_gps_config(branch, {}, legacy)
        return None, settings_error
    return resolve_gps_config(branch, settings, legacy)


def ensure_employee_location_column_for_admin():
    """Run the one-time, header-only employees worksheet extension."""
    if st.session_state.get("_employee_location_column_ready"):
        return True, "Employee Location column is already verified in this session."
    ok, message = sheets_ensure_employee_location_column()
    if ok:
        st.session_state["_employee_location_column_ready"] = True
    return ok, message


def read_auth_sheet():
    """The sole normal-workflow read: auth fields plus the employee-assigned branch."""
    _ensure_sheets_gateway()
    return sheets_read_sheet("employees", purpose="auth", columns=SHEETS["employees"])


JOBCARD_DUPLICATE_SOURCE_COLUMNS = [
    "Date", "Technician Name", "Invoice Number", "Job Card Number",
    "Registration Number", "Bike Model", "Service Type", "Labour Amount",
    "Spare Parts Count", "Spare Amount", "Oil Change Status", "Oil Amount",
    "Total Amount", "Status",
]


def read_jobcard_duplicate_source(*, force_refresh=False):
    """Explicit read-only source for Job Card duplicate finder; invoices schema only."""
    return read_report_sheet(
        "invoices", force_refresh=force_refresh,
        columns=JOBCARD_DUPLICATE_SOURCE_COLUMNS,
    )


def render_jobcard_page_compat():
    """Render Job Card page with both current and older cached UI modules.

    A partial GitHub update can leave ``ui_modules/jobcard_print.py`` at its
    older zero-argument signature while app.py is already updated. Detect that
    mismatch instead of raising ``unexpected keyword argument`` at startup.
    In compatibility mode, the duplicate finder is mounted separately.
    """
    from jobcard_duplicate_finder import render_jobcard_duplicate_finder
    mode = invoke_jobcard_renderer(
        show_jobcard_print,
        read_jobcard_duplicate_source,
        render_jobcard_duplicate_finder,
    )
    if mode == "compatibility":
        st.info("Job Card Duplicate Finder loaded in compatibility mode. Update ui_modules/jobcard_print.py to enable the integrated layout.")


def read_report_sheet(sheet_name, force_refresh=False, columns=None):
    """Read an approved sheet/column set only after an explicit Generate action."""
    if sheet_name not in {"invoices", "attendance"}:
        raise PermissionError("Reports may read only invoices or attendance.")
    if not columns:
        raise PermissionError("Reports must request explicit columns; full-worksheet report reads are blocked.")
    approved_columns = list(columns)
    if any(column not in SHEETS[sheet_name] for column in approved_columns):
        raise PermissionError("This report requested an unapproved worksheet column.")
    _ensure_sheets_gateway()
    cache = st.session_state.setdefault("_report_read_cache", {})
    cache_key = f"{sheet_name}|{'|'.join(approved_columns)}"
    cached = cache.get(cache_key)
    now_ts = time_module.time()
    if not force_refresh and cached and now_ts - cached["cached_at"] <= 45:
        result = cached["frame"].copy()
        result.attrs["sheets_fetched_at"] = cached["fetched_at"]
        result.attrs["sheets_cache_reused"] = True
        return result
    # Remove the expired copy before fetching: a failed fresh read is never shown as fresh.
    cache.pop(cache_key, None)
    frame = sheets_read_sheet(sheet_name, purpose="report", columns=approved_columns)
    fetched_at = app_now().strftime("%d-%m-%Y %I:%M:%S %p IST")
    frame.attrs["sheets_fetched_at"] = fetched_at
    frame.attrs["sheets_cache_reused"] = False
    cache[cache_key] = {"frame": frame.copy(), "cached_at": now_ts, "fetched_at": fetched_at}
    st.session_state["_report_read_cache"] = cache
    return frame.copy()


def _verify_attendance_write_context(row_dict):
    """Revalidate the authenticated user, registered device, and assigned GPS immediately before Sheets append."""
    if not st.session_state.get("logged_in"):
        return False, "Your login session is invalid. Please log in again."
    employee_id = str(st.session_state.get("user_id", "")).strip()
    if not employee_id or str(row_dict.get("User ID", "")).strip().casefold() != employee_id.casefold():
        return False, "Attendance Employee ID does not match the authenticated session."
    token = str(st.session_state.get("_attendance_device_token", "") or "")
    if not token:
        return False, "Registered device token is missing. Contact Admin."
    try:
        device_check = get_device_registry().validate_device(employee_id, token)
    except Exception:
        return False, "Device validation service is unavailable. Attendance is blocked."
    if not device_check.get("ok"):
        return False, device_check.get("message", "Registered device validation failed.")
    employee_branch = normalize_branch(st.session_state.get("employee_location", ""))
    if not employee_branch:
        return False, "Employee branch is missing or invalid. Contact Admin."
    branch_config, config_error = get_employee_branch_gps_config()
    if not branch_config or branch_config.get("branch") != employee_branch:
        return False, config_error or "Assigned branch GPS settings could not be verified."
    try:
        lat = float(row_dict.get("Latitude"))
        lon = float(row_dict.get("Longitude"))
        if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Invalid GPS coordinate range.")
        distance = distance_meter(lat, lon, branch_config["latitude"], branch_config["longitude"])
    except Exception:
        return False, "Current GPS coordinates are invalid. Attendance is blocked."
    if distance > branch_config["allowed_radius"]:
        return False, "You are outside your assigned branch attendance location. Attendance was not saved."
    return True, ""


def append_row(sheet_name, row_dict, *, _attendance_capability=None):
    """Direct append; attendance is permitted only through the fully validated save path."""
    if sheet_name not in SHEETS:
        st.error(f"Unknown Google Sheet worksheet: {sheet_name}")
        return False
    if sheet_name == "attendance":
        if _attendance_capability is not _ATTENDANCE_WRITE_CAPABILITY:
            st.error("Direct attendance writes are blocked. Use the validated GPS and registered-device submission flow.")
            return False
        authorized, validation_message = _verify_attendance_write_context(row_dict)
        if not authorized:
            st.error(validation_message)
            return False
    _ensure_sheets_gateway()
    if sheet_name == "employees":
        if normalize_branch(row_dict.get("Location", "")) is None:
            st.error("A valid employee Location is required: Kilvelur or Thirukkuvalai.")
            return False
        if not st.session_state.get("_employee_location_column_ready"):
            location_ok, location_message = ensure_employee_location_column_for_admin()
            if not location_ok:
                st.error(location_message)
                return False
    ok, message = sheets_append_row(
        sheet_name, row_dict, columns=SHEETS[sheet_name],
        _attendance_capability=(
            _ATTENDANCE_WRITE_CAPABILITY if sheet_name == "attendance" else None
        ),
    )
    if ok:
        clear_storage_cache(sheet_name)
        st.success("Saved directly to Google Sheets.")
        return True
    st.error(f"Google Sheets save failed: {message}")
    return False


def update_sheet_range(sheet_name, range_name, values):
    _ensure_sheets_gateway()
    ok, message = sheets_update_range(sheet_name, range_name, values)
    if ok:
        clear_storage_cache(sheet_name)
        if sheet_name == "branch_settings":
            clear_branch_settings_cache()
    else:
        st.error(f"Google Sheets update failed: {message}")
    return ok


def update_branch_settings_rows(updates):
    _ensure_sheets_gateway()
    ok, message = sheets_update_branch_settings_rows(updates)
    if ok:
        clear_storage_cache("branch_settings")
        clear_branch_settings_cache()
    else:
        st.error(f"Branch GPS settings update failed: {message}")
    return ok


def delete_sheet_row(sheet_name, row_number):
    _ensure_sheets_gateway()
    ok, message = sheets_delete_row(sheet_name, int(row_number))
    if ok:
        clear_storage_cache(sheet_name)
    else:
        st.error(f"Google Sheets delete failed: {message}")
    return ok


def approve_delete_request(invoice_row, request_row):
    """Atomically delete an invoice and mark its delete-request row approved."""
    _ensure_sheets_gateway()
    ok, message = sheets_approve_delete_request(int(invoice_row), int(request_row), now_stamp())
    if ok:
        clear_storage_cache("invoices")
    else:
        st.error(f"Delete approval failed: {message}")
    return ok


def google_append_row(sheet_name, row_dict):
    # Keep compatibility callers on the same cache-invalidating write path.
    return append_row(sheet_name, row_dict)


def google_write_sheet(*args, **kwargs):
    raise PermissionError(
        "Full-sheet clear/rewrite is disabled. Use append_row() or a narrowly scoped explicit row/range update."
    )


def write_sheet(*args, **kwargs):
    raise PermissionError(
        "Full-sheet replacement is disabled to prevent data loss and unnecessary Google Sheets API calls."
    )


def _password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    iterations = 260_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256${}${}${}".format(
        iterations, salt.hex(), digest.hex()
    )


def _password_matches(stored: str, supplied: str) -> bool:
    stored = str(stored or "")
    supplied = str(supplied or "")
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, rounds, salt_hex, digest_hex = stored.split("$", 3)
            actual = hashlib.pbkdf2_hmac(
                "sha256", supplied.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds)
            ).hex()
            return hmac.compare_digest(actual, digest_hex)
        except Exception:
            return False
    # Existing deployed employee rows may still contain legacy plain-text passwords.
    return hmac.compare_digest(stored.encode("utf-8"), supplied.encode("utf-8"))


def login_user(user_id, password):
    """Read employee auth fields once on explicit login; never cache or expose passwords."""
    try:
        users = read_auth_sheet()
    except Exception:
        return None
    required = ["User ID", "Password", "Employee Name", "Role", "Status", "Location"]
    for column in required:
        if column not in users.columns:
            users[column] = ""
    requested_id = str(user_id or "").strip().casefold()
    for _, row in users.iterrows():
        current_id = str(row.get("User ID", "")).strip()
        if current_id.casefold() != requested_id:
            continue
        if str(row.get("Status", "")).strip().casefold() != "active":
            return None
        if not _password_matches(row.get("Password", ""), password):
            return None
        # Password is deliberately excluded from the authenticated session object.
        return {
            "User ID": current_id,
            "Employee Name": str(row.get("Employee Name", "")).strip(),
            "Role": str(row.get("Role", "")).strip(),
            "Location": normalize_branch(row.get("Location", "")) or str(row.get("Location", "")).strip(),
        }
    return None


def page_dashboard():
    st.error("Dashboard is disabled. This ERP is configured for direct entry and on-demand reports only.")


def page_search():
    st.error("Search is disabled to prevent normal-page Google Sheets reads.")


def page_customer_service_history():
    st.error("Customer service history is disabled. Use the authorized on-demand Reports workflow.")


def page_cloud_excel_view_only():
    st.error("Google Sheet / Excel view-only pages are disabled.")


def page_duplicate_upload_finder():
    st.error("Duplicate upload finder is disabled because it requires a normal business-data read.")


def page_reports(daily_only=False):
    """Open the matching report UI safely and expose actionable runtime errors."""
    required_report_api = {
        "read_report_sheet", "today_str", "pdf_dir", "is_admin", "is_manager",
        "is_technician", "is_prathisha", "user_id", "employee_name", "daily_only",
    }
    try:
        report_signature = inspect.signature(render_report_center)
        report_parameters = report_signature.parameters
        accepts_kwargs = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in report_parameters.values()
        )
        missing_parameters = sorted(
            name for name in required_report_api
            if name not in report_parameters and not (name == "daily_only" and accepts_kwargs)
        )
        if missing_parameters:
            st.error("Advanced Reports files are from different versions. The report page was stopped safely.")
            st.warning(
                "Replace app.py, report_center.py and report_engine.py together "
                "from the same SELVA MOTORS ZIP, commit the files to the app root, "
                "then reboot Streamlit Cloud."
            )
            st.caption("Report UI function is missing required parameters: " + ", ".join(missing_parameters))
            return

        report_kwargs = {
            "read_report_sheet": read_report_sheet,
            "today_str": today_str,
            "pdf_dir": PDF_DIR,
            "is_admin": is_admin(),
            "is_manager": is_manager(),
            "is_technician": is_technician(),
            "is_prathisha": is_prathisha(),
            "user_id": st.session_state.get("user_id", ""),
            "employee_name": st.session_state.get("employee_name", ""),
            "daily_only": bool(daily_only),
            "ensure_rto_worksheet": ensure_rto_worksheet,
            "read_rto_records": read_rto_records,
            "update_rto_record": update_rto_record,
        }
        render_report_center(**report_kwargs)
    except Exception as exc:
        logging.exception("SELVA MOTORS Reports page failed")
        st.error(f"Reports page failed to load: {type(exc).__name__}: {exc}")
        with st.expander("Technical details", expanded=False):
            st.exception(exc)


def page_attendance():
    if not require_hero_show("attendance", "📍 SHOW ATTENDANCE", "GPS attendance is ready"):
        return
    page_hero(
        "Smart Attendance",
        "Branch-specific GPS verification. Existing attendance records and approval fields remain unchanged.",
        "Write Only",
    )
    st.caption("Attendance time: India Time • 12-hour AM/PM format")

    # Device registration is checked before branch GPS or any attendance action.
    if not ensure_attendance_device_registration():
        return

    # Branch is taken only from the authenticated employee register; no user branch selector exists.
    employee_branch = normalize_branch(st.session_state.get("employee_location", ""))
    if not employee_branch:
        st.error("Your employee Location is missing or invalid. Attendance is blocked. Contact Admin to assign Kilvelur or Thirukkuvalai.")
        return

    branch_config, config_error = get_employee_branch_gps_config()
    if not branch_config:
        st.error(config_error or "Your branch GPS settings are not configured. Contact Admin.")
        return

    st.info(f"Assigned branch: **{employee_branch}**. GPS will be checked only against this branch.")
    user_id = st.session_state.get("user_id", "")
    today = today_str()
    saved_key = f"attendance_saved_{today}_{user_id}"
    if st.session_state.get(saved_key):
        st.success("Attendance was already saved in this signed-in session today.")
        return
    if get_geolocation is None:
        st.error("GPS component is not installed. Install streamlit-js-eval.")
        return
    st.info("Allow browser location. Attendance is saved only when your GPS distance is within your assigned branch radius.")
    location = get_geolocation()
    if not location:
        gps_refresh_box()
        return
    lat, lon, accuracy = extract_gps_from_browser_location(location)
    if lat is None or lon is None:
        st.warning("Browser location was not available. Allow location permission and retry.")
        gps_refresh_box()
        return

    distance = distance_meter(
        lat, lon, branch_config["latitude"], branch_config["longitude"]
    )
    c1, c2, c3 = st.columns(3)
    c1.metric("Distance to " + employee_branch, format_distance_km(distance))
    c2.metric("GPS Accuracy", f"{accuracy} m" if accuracy else "Not reported")
    c3.metric("Allowed Radius", f"{branch_config['allowed_radius']:.0f} m")
    if distance <= branch_config["allowed_radius"]:
        ok, saved_distance = auto_save_attendance_from_gps(lat, lon)
        if ok:
            st.success(f"Attendance location verified – {employee_branch}. Attendance saved. Distance: {format_distance_km(saved_distance)}")
        elif st.session_state.get(saved_key):
            st.success("Attendance was already saved in this signed-in session today.")
        else:
            st.error("Attendance could not be saved. Please retry or contact Admin.")
    else:
        st.error("You are outside your assigned branch attendance location. Attendance was not saved.")
        bearing = bearing_to_company(
            lat, lon, branch_config["latitude"], branch_config["longitude"]
        )
        direction = compass_direction(bearing)
        attendance_map_card(
            lat, lon, distance, direction, direction_hint(direction), show_embed=True,
            company_lat=branch_config["latitude"],
            company_lon=branch_config["longitude"],
            branch_name=employee_branch,
        )


def _qr_scan_source_key(qr_token=""):
    """Best-effort client source key for process-local scan rate limiting."""
    try:
        value = getattr(st.context, "ip_address", None)
    except Exception:
        value = None
    if value:
        return str(value)
    # If the hosting proxy does not expose a client IP, rate-limit repeated
    # attempts for this QR digest rather than blocking every employee behind
    # one shared service-centre network address.
    token_fingerprint = hashlib.sha256(str(qr_token or "").encode("utf-8")).hexdigest()[:20]
    return "qr:" + token_fingerprint


def _attendance_qr_result(message, *, success=False, details=None):
    st.session_state["_qr_attendance_result"] = {
        "ok": bool(success), "message": str(message), **(details or {})
    }
    try:
        employee_info = st.session_state.get("_qr_attendance_employee") or {}
        employee_id = str(employee_info.get("employee_id", "") or st.session_state.get("user_id", ""))
        get_device_registry().record_qr_audit_event(
            employee_id,
            "QR_ATTENDANCE_SUCCESS" if success else "QR_ATTENDANCE_BLOCKED",
            "Allowed" if success else "Blocked",
            "ATTENDANCE_SAVED" if success else str(message),
        )
    except Exception:
        # Audit failure must never convert a rejected or saved attendance into a
        # different result. The daily Firestore claim remains the idempotency guard.
        logging.exception("QR attendance audit event could not be stored.")


def _clear_qr_attendance_identity():
    """Clear only the temporary QR attendance identity; leave normal login alone."""
    for key in (
        "_qr_attendance_preverified", "_qr_attendance_active",
        "_qr_attendance_token", "_qr_attendance_employee",
        "_qr_attendance_device_checked", "_qr_attendance_device_token",
        "_qr_attendance_nonce", "_qr_attendance_attempted",
    ):
        st.session_state.pop(key, None)


def page_qr_attendance():
    """Unauthenticated camera-scan entry: QR + bound browser + branch GPS -> save.

    The QR URL GET itself never appends attendance. A save is attempted only after
    server-side QR/device/employee checks and a browser geolocation result.
    """
    qr_token = str(st.session_state.get("_qr_attendance_token", "") or "")
    if not qr_token or not st.session_state.get("_qr_attendance_active"):
        st.error("Invalid QR Code.")
        return

    result = st.session_state.get("_qr_attendance_result")
    page_hero("SELVA MOTORS ATTENDANCE", "One Scan • Automatic Verification", "Secure Attendance")
    if result:
        if result.get("ok"):
            st.success("Attendance Successfully Marked")
            st.write(f"**Employee:** {result.get('employee', '')}")
            st.write(f"**Branch:** {result.get('branch', '')}")
            st.write(f"**Date:** {result.get('date', '')}")
            st.write(f"**Time:** {result.get('time', '')}")
            st.write(f"**Status:** {result.get('status', 'Present')}")
        else:
            st.error(str(result.get("message", "Unable to Verify Attendance")))
        return

    st.info("Verifying Attendance...")
    try:
        registry = get_device_registry()
        employee_info = st.session_state.get("_qr_attendance_employee")
        if not employee_info:
            resolved = registry.resolve_employee_qr(qr_token)
            if not resolved.get("ok"):
                allowed = _QR_SCAN_RATE_LIMITER.allow(_qr_scan_source_key(qr_token))
                message = "Invalid QR Code." if allowed else "Too many scan attempts. Please try again later."
                _attendance_qr_result(message)
                st.error(message)
                return
            employee_info = {
                "employee_id": resolved["employee_id"],
                "employee_sheet_row": int(resolved["employee_sheet_row"]),
            }
            st.session_state["_qr_attendance_employee"] = employee_info
        st.session_state["_qr_attendance_preverified"] = True
    except Exception:
        _attendance_qr_result("Unable to Verify Attendance. Please contact Admin.")
        st.error("Unable to Verify Attendance. Please contact Admin.")
        return

    # Resolve active status/name/role/branch from the exact employee worksheet row.
    if not st.session_state.get("_qr_attendance_employee_record"):
        try:
            _ensure_sheets_gateway()
            employee_record = sheets_read_employee_record_for_attendance_qr(
                employee_info["employee_sheet_row"]
            )
        except Exception:
            _attendance_qr_result("Employee details could not be verified. Contact Admin.")
            st.error("Employee details could not be verified. Contact Admin.")
            return
        expected_id = str(employee_info["employee_id"]).strip().casefold()
        saved_id = str(employee_record.get("User ID", "") or "").strip().casefold()
        if not expected_id or saved_id != expected_id:
            _attendance_qr_result("Employee QR assignment does not match the employee register.")
            st.error("Employee QR assignment does not match the employee register.")
            return
        if str(employee_record.get("Status", "")).strip().casefold() != "active":
            _attendance_qr_result("Employee Inactive. Attendance is blocked.")
            st.error("Employee Inactive. Attendance is blocked.")
            return
        branch = normalize_branch(employee_record.get("Location", ""))
        if not branch:
            _attendance_qr_result("Branch location is not configured. Contact Admin.")
            st.error("Branch location is not configured. Contact Admin.")
            return
        employee_record = {
            "User ID": str(employee_record.get("User ID", "")).strip(),
            "Employee Name": str(employee_record.get("Employee Name", "")).strip(),
            "Role": str(employee_record.get("Role", "")).strip(),
            "Status": str(employee_record.get("Status", "")).strip(),
            "Location": branch,
        }
        st.session_state["_qr_attendance_employee_record"] = employee_record
    else:
        employee_record = st.session_state["_qr_attendance_employee_record"]

    # Reuse the existing localStorage token from the prior one-time device setup.
    if not st.session_state.get("_qr_attendance_device_checked"):
        try:
            browser_result = read_browser_device_token(
                device_browser_storage_key(), component_key="selva-qr-device-token-read"
            )
        except Exception:
            _attendance_qr_result("Employee Device Not Authorized.")
            st.error("Employee Device Not Authorized.")
            return
        if browser_result is None:
            st.info("Checking registered mobile device…")
            return
        if not isinstance(browser_result, dict) or not browser_result.get("ok"):
            _attendance_qr_result("Employee Device Not Authorized.")
            st.error("Employee Device Not Authorized.")
            return
        device_token = str(browser_result.get("token", "") or "")
        if not device_token:
            _attendance_qr_result("This browser is not registered. Complete the one-time device registration first.")
            st.error("This browser is not registered. Complete the one-time device registration first.")
            return
        validation = registry.validate_device(employee_info["employee_id"], device_token)
        if not validation.get("ok"):
            allowed = _QR_SCAN_RATE_LIMITER.allow(_qr_scan_source_key(qr_token))
            message = "Employee Device Not Authorized." if allowed else "Too many scan attempts. Please try again later."
            _attendance_qr_result(message)
            st.error(message)
            return
        st.session_state["_qr_attendance_device_token"] = device_token
        st.session_state["_qr_attendance_device_checked"] = True

    # Build the same server-side identity context consumed by the existing
    # branch resolver and protected attendance append gateway.
    st.session_state["logged_in"] = True
    st.session_state["user_id"] = employee_record["User ID"]
    st.session_state["employee_name"] = employee_record["Employee Name"]
    st.session_state["role"] = employee_record["Role"]
    st.session_state["employee_location"] = employee_record["Location"]
    st.session_state["_attendance_device_token"] = st.session_state["_qr_attendance_device_token"]

    branch_config, config_error = get_employee_branch_gps_config(force_refresh=True)
    if not branch_config:
        _attendance_qr_result("Branch location is not configured. Contact Admin.")
        st.error("Branch location is not configured. Contact Admin.")
        return

    try:
        nonce_key = hashlib.sha256(
            str(st.session_state.get("_qr_attendance_nonce", "")).encode("utf-8")
        ).hexdigest()[:16]
        location = request_qr_geolocation("selva-qr-gps-" + nonce_key)
    except Exception:
        _attendance_qr_result("Location permission required. Enable mobile location and scan again.")
        st.error("Location permission required. Enable mobile location and scan again.")
        return
    if not location:
        st.info("Allow location permission. Attendance will be marked automatically after verification.")
        return
    if isinstance(location, dict) and not location.get("ok", False):
        error_code = location.get("error_code")
        user_message = (
            "Location permission required. Enable mobile location and scan again."
            if error_code == 1 else "Unable to identify your location. Please enable mobile GPS and scan again."
        )
        _attendance_qr_result(user_message)
        st.error(user_message)
        return
    lat, lon, accuracy = extract_gps_from_browser_location(location)
    max_accuracy = st.secrets.get("ATTENDANCE_MAX_GPS_ACCURACY_METERS", 100)
    try:
        max_accuracy = float(max_accuracy)
    except (TypeError, ValueError):
        max_accuracy = 100.0
    if lat is None or lon is None or not gps_accuracy_allowed(accuracy, max_accuracy):
        _attendance_qr_result("Unable to identify your location accurately. Enable GPS and scan again.")
        st.error("Unable to identify your location accurately. Enable GPS and scan again.")
        return

    distance = distance_meter(
        lat, lon, branch_config["latitude"], branch_config["longitude"]
    )
    if distance > branch_config["allowed_radius"]:
        _attendance_qr_result("You are outside your assigned branch.")
        st.error("You are outside your assigned branch.")
        return

    if st.session_state.get("_qr_attendance_attempted"):
        st.info("Attendance verification is already being processed. Please do not rescan repeatedly.")
        return
    st.session_state["_qr_attendance_attempted"] = True
    saved, _distance = auto_save_attendance_from_gps(lat, lon, qr_token=qr_token)
    final_result = st.session_state.get("_qr_attendance_result")
    if saved and final_result and final_result.get("ok"):
        st.rerun()
    elif final_result and not final_result.get("ok"):
        st.error(str(final_result.get("message", "Unable to Verify Attendance")))
    else:
        _attendance_qr_result("Unable to Verify Attendance. No attendance was confirmed.")
        st.error("Unable to Verify Attendance. No attendance was confirmed.")


def auto_save_attendance_from_gps(lat, lon, *, qr_token=None):
    """Final server-side device/GPS/duplicate checks followed by one existing-sheet append.

    When qr_token is supplied, the Firestore claim also atomically revalidates the
    active QR mapping. The existing login-based attendance workflow remains valid.
    """
    def fail(message, distance=999999.0, technical=None):
        if qr_token:
            st.session_state["_qr_attendance_result"] = {"ok": False, "message": str(message)}
            try:
                registry_for_audit = get_device_registry()
                registry_for_audit.record_qr_audit_event(
                    str(st.session_state.get("user_id", "") or ""),
                    "QR_ATTENDANCE_BLOCKED", "Blocked", str(message),
                )
            except Exception:
                logging.exception("QR attendance rejection audit could not be stored.")
        st.error(message)
        if technical and not qr_token:
            st.caption(str(technical))
        return False, float(distance)

    if not st.session_state.get("logged_in"):
        return fail("Your login session is invalid. Please log in again.")

    user_id = str(st.session_state.get("user_id", "")).strip()
    name = str(st.session_state.get("employee_name", "")).strip()
    user_role = str(st.session_state.get("role", "")).strip()
    device_token = str(st.session_state.get("_attendance_device_token", "") or "")
    if not user_id or not device_token:
        return fail("Registered device validation is required before attendance can be saved.")

    try:
        registry = get_device_registry()
    except Exception as exc:
        return fail("Device security service is unavailable. Attendance is blocked.", technical=f"{type(exc).__name__}: {exc}")

    employee_branch = normalize_branch(st.session_state.get("employee_location", ""))
    if not employee_branch:
        return fail("Employee branch is missing or invalid. Contact Admin.")
    branch_config, config_error = get_employee_branch_gps_config()
    if not branch_config or branch_config.get("branch") != employee_branch:
        return fail(config_error or "Assigned branch GPS settings could not be verified.")

    try:
        latitude = float(lat)
        longitude = float(lon)
        if not (math.isfinite(latitude) and math.isfinite(longitude)
                and -90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValueError("GPS coordinates are outside the allowed range.")
    except Exception:
        return fail("Current GPS coordinates are invalid. Attendance was not saved.")

    distance = distance_meter(
        latitude, longitude, branch_config["latitude"], branch_config["longitude"]
    )
    if distance > branch_config["allowed_radius"]:
        return fail("You are outside your assigned branch attendance location. Attendance was not saved.", distance)

    precheck_date = app_now().strftime("%d-%m-%Y")
    saved_key = f"attendance_saved_{precheck_date}_{user_id}"
    if st.session_state.get(saved_key):
        return fail("Attendance Already Recorded Today", 0)
    try:
        if attendance_record_exists_for_date(user_id, precheck_date, force_refresh=True):
            return fail("Attendance Already Recorded Today", distance)
    except Exception as exc:
        return fail("Attendance duplicate check failed. No attendance was saved.", distance, technical=exc)

    submission_instant = app_now()
    final_date = submission_instant.strftime("%d-%m-%Y")
    if final_date != precheck_date:
        try:
            if attendance_record_exists_for_date(user_id, final_date, force_refresh=True):
                return fail("Attendance Already Recorded Today", distance)
        except Exception as exc:
            return fail("Attendance duplicate check failed at the IST date boundary. No attendance was saved.", distance, technical=exc)

    daily_claim = registry.claim_daily_attendance(
        user_id,
        submission_instant.date().isoformat(),
        employee_branch,
        device_token,
        qr_token=qr_token,
        idempotency_nonce=(st.session_state.get("_qr_attendance_nonce") if qr_token else None),
    )
    if not daily_claim.get("ok"):
        message = daily_claim.get("message", "Daily attendance could not be reserved. Attendance is blocked.")
        if daily_claim.get("code") == "DUPLICATE":
            message = "Attendance Already Recorded Today"
        return fail(message, distance)

    attendance_timestamp = attendance_date_time_fields(submission_instant)
    attendance_record = {
        **attendance_timestamp,
        "User ID": user_id,
        "Technician Name": name,
        "Role": user_role,
        "Attendance Status": "Present",
        "Latitude": latitude,
        "Longitude": longitude,
        "Distance Meter": distance,
        "Selfie Saved": "No",
    }
    ok = append_row(
        "attendance", attendance_record,
        _attendance_capability=_ATTENDANCE_WRITE_CAPABILITY,
    )
    if ok:
        try:
            registry.mark_daily_attendance_saved(user_id, submission_instant.date().isoformat())
        except Exception:
            logging.exception("Attendance saved, but the Firestore daily claim status update failed.")
        saved_key = f"attendance_saved_{attendance_timestamp['Date']}_{user_id}"
        st.session_state[saved_key] = True
        if qr_token:
            st.session_state["_qr_attendance_result"] = {
                "ok": True,
                "employee": name,
                "employee_id": user_id,
                "branch": employee_branch,
                "date": attendance_timestamp["Date"],
                "time": attendance_timestamp["Time"],
                "status": "Present",
            }
            try:
                registry.record_qr_audit_event(user_id, "QR_ATTENDANCE_SUCCESS", "Allowed", "ATTENDANCE_SAVED")
            except Exception:
                logging.exception("QR attendance success audit could not be stored.")
        return True, distance

    return fail("Attendance save could not be confirmed. The daily submission is locked to prevent duplicate entries. Contact Admin to verify the record.", distance)


def page_delete_invoice_request():
    page_hero("Delete Invoice Request", "Submit a deletion request without downloading invoice or request records.", "Write Only")
    st.info("To avoid reading existing invoice records, enter the exact Entry ID and invoice details from your own saved confirmation.")
    entry_id = st.text_input("Invoice Entry ID")
    registration = st.text_input("Registration Number")
    job_card = st.text_input("Job Card Number")
    reason = st.text_area("Reason for delete request")
    if st.button("SUBMIT DELETE REQUEST", type="primary", use_container_width=True):
        if not all([entry_id.strip(), reason.strip()]):
            st.error("Entry ID and reason are required.")
            return
        session_key = f"delete_request_sent_{entry_id.strip()}"
        if st.session_state.get(session_key):
            st.warning("A request for this Entry ID was already submitted in this signed-in session.")
            return
        ok = append_row("delete_requests", {
            "Request ID": "DR-" + uuid.uuid4().hex[:8].upper(),
            "Date": today_str(),
            "Time": time_str(),
            "Entry ID": entry_id.strip(),
            "Technician Name": st.session_state.get("employee_name", ""),
            "User ID": st.session_state.get("user_id", ""),
            "Reason": reason.strip() + (f" | Registration: {registration.strip()}" if registration.strip() else "") + (f" | Job Card: {job_card.strip()}" if job_card.strip() else ""),
            "Request Status": "Pending",
            "Admin Action Date": "",
        })
        if ok:
            st.session_state[session_key] = True
            st.success("Delete request submitted to Admin.")


def render_employee_qr_management():
    """Admin-only fixed employee QR issuance, regeneration, revocation and print."""
    st.subheader("Employee QR Management")
    st.caption("Each employee receives one fixed QR. Only the HMAC token hash is stored in Firestore; the raw QR is shown only immediately after generation in this Admin session.")
    base_url = str(st.secrets.get("ATTENDANCE_BASE_URL", "") or "").strip()
    if not base_url:
        st.warning('Add ATTENDANCE_BASE_URL = "https://your-existing-streamlit-app-url" to Streamlit Secrets before generating employee QR codes.')
    else:
        st.caption("Attendance URL configured. QR links use HTTPS and carry only an opaque revocable token.")

    if st.button("LOAD ACTIVE EMPLOYEES FOR QR", type="primary", key="load_employee_qr_directory"):
        try:
            frame = read_employee_directory_for_device_admin()
            employees = []
            for _, item in frame.iterrows():
                employee_id = str(item.get("User ID", "") or "").strip()
                if not employee_id:
                    continue
                employees.append({
                    "User ID": employee_id,
                    "Employee Name": str(item.get("Employee Name", "") or "").strip(),
                    "Role": str(item.get("Role", "") or "").strip(),
                    "Status": str(item.get("Status", "") or "").strip(),
                    "Location": normalize_branch(item.get("Location", "")) or "",
                    "_sheet_row": int(item.get("_sheet_row", 0) or 0),
                })
            st.session_state["_employee_qr_directory"] = employees
            st.success(f"Loaded {len(employees)} employee rows for Admin QR management.")
        except Exception as exc:
            st.session_state.pop("_employee_qr_directory", None)
            st.error("Employee list could not be loaded. No QR was changed.")
            st.caption(f"{type(exc).__name__}: {exc}")

    employee_rows = st.session_state.get("_employee_qr_directory", [])
    if not employee_rows:
        st.info("Click LOAD ACTIVE EMPLOYEES FOR QR. Employee data is not read automatically when this tab opens.")
        return

    active_rows = [
        item for item in employee_rows
        if item.get("Status", "").strip().casefold() == "active"
    ]
    if not active_rows:
        st.warning("No active employee records were found.")
        return
    by_id = {item["User ID"]: item for item in active_rows}
    selected_id = st.selectbox(
        "Select Employee", options=list(by_id),
        format_func=lambda value: f"{by_id[value]['Employee Name']} — {value}",
        key="employee_qr_selected_id",
    )
    selected = by_id[selected_id]
    st.write(f"**Employee:** {selected['Employee Name']}")
    st.write(f"**Assigned Branch:** {selected['Location'] or 'Not configured'}")
    st.write(f"**Employee Sheet Row:** {selected['_sheet_row']}")
    if not selected["Location"]:
        st.error("Assign a valid employee branch in the existing Employee Management section before issuing this QR.")
        return
    try:
        registry = get_device_registry()
        qr_status = registry.employee_qr_status(selected_id)
        st.write(f"**QR Assignment:** {qr_status['status']}")
        if qr_status.get("generated_at"):
            st.caption(f"Last generated: {qr_status['generated_at']}")
    except Exception as exc:
        st.error("Private QR registry is unavailable. QR management is blocked.")
        st.caption(f"{type(exc).__name__}: {exc}")
        return

    generate_label = "REGENERATE QR (REVOKE OLD QR)" if qr_status["status"] == "ACTIVE" else "GENERATE EMPLOYEE QR"
    if st.button(generate_label, type="primary", key="generate_employee_qr_button"):
        try:
            qr_url = build_attendance_qr_url(base_url, "placeholder-token-that-will-be-replaced-000000000000")
            # Re-read the employee directory only on this explicit Admin action,
            # so an inactive employee or moved row cannot receive a fresh QR.
            fresh_directory = read_employee_directory_for_device_admin()
            fresh_matches = []
            for fresh_index, fresh_row in fresh_directory.iterrows():
                if str(fresh_row.get("User ID", "") or "").strip().casefold() == selected_id.casefold():
                    fresh_matches.append({
                        "row": int(fresh_index) + 2,
                        "name": str(fresh_row.get("Employee Name", "") or "").strip(),
                        "role": str(fresh_row.get("Role", "") or "").strip(),
                        "status": str(fresh_row.get("Status", "") or "").strip(),
                        "branch": normalize_branch(fresh_row.get("Location", "")) or "",
                    })
            if len(fresh_matches) != 1:
                st.error("Employee ID is missing or duplicated in the employee register. No QR was generated.")
                return
            fresh_employee = fresh_matches[0]
            if fresh_employee["status"].casefold() != "active" or not fresh_employee["branch"]:
                st.error("Employee is inactive or branch is not configured. No QR was generated.")
                return
            # Build the URL only after the registry has issued its one-time raw token.
            issued = registry.generate_employee_qr(
                selected_id, fresh_employee["row"],
                str(st.session_state.get("user_id", "")), str(st.session_state.get("role", "")),
            )
            if not issued.get("ok"):
                st.error(issued.get("message", "QR generation failed."))
            else:
                qr_url = build_attendance_qr_url(base_url, issued["token"])
                qr_image = qrcode.make(qr_url)
                qr_png_buffer = BytesIO()
                qr_image.save(qr_png_buffer, format="PNG")
                qr_png = qr_png_buffer.getvalue()

                pdf_buffer = BytesIO()
                pdf_canvas = canvas.Canvas(pdf_buffer, pagesize=A4)
                page_width, page_height = A4
                pdf_canvas.setFillColor(colors.HexColor("#E31837"))
                pdf_canvas.rect(0, page_height - 105, page_width, 105, fill=True, stroke=False)
                pdf_canvas.setFillColor(colors.white)
                pdf_canvas.setFont("Helvetica-Bold", 22)
                pdf_canvas.drawString(42, page_height - 48, "SELVA MOTORS")
                pdf_canvas.setFont("Helvetica-Bold", 12)
                pdf_canvas.drawString(42, page_height - 72, "FIXED EMPLOYEE ATTENDANCE QR")
                pdf_canvas.setFillColor(colors.HexColor("#111827"))
                pdf_canvas.setFont("Helvetica-Bold", 15)
                pdf_canvas.drawCentredString(page_width / 2, page_height - 150, fresh_employee["name"])
                pdf_canvas.setFont("Helvetica", 11)
                pdf_canvas.drawCentredString(page_width / 2, page_height - 171, f"Employee ID: {selected_id}")
                pdf_canvas.drawCentredString(page_width / 2, page_height - 190, f"Branch: {fresh_employee['branch']}")
                pdf_canvas.drawImage(ImageReader(BytesIO(qr_png)), (page_width - 235) / 2, page_height - 465, width=235, height=235)
                pdf_canvas.setFont("Helvetica-Bold", 11)
                pdf_canvas.drawCentredString(page_width / 2, page_height - 495, "Scan using the registered mobile device")
                pdf_canvas.setFont("Helvetica", 9)
                pdf_canvas.drawCentredString(page_width / 2, page_height - 514, "Attendance is saved only after device and assigned-branch GPS verification.")
                pdf_canvas.save()
                st.session_state["_employee_qr_generated_asset"] = {
                    "employee_id": selected_id,
                    "employee_name": fresh_employee["name"],
                    "branch": fresh_employee["branch"],
                    "png": qr_png,
                    "pdf": pdf_buffer.getvalue(),
                }
                st.success(f"QR generated for {fresh_employee['name']}. Previous QR is revoked.")
        except Exception as exc:
            st.error("QR could not be generated. No QR result was confirmed.")
            st.caption(f"{type(exc).__name__}: {exc}")

    generated_asset = st.session_state.get("_employee_qr_generated_asset") or {}
    if generated_asset.get("employee_id") == selected_id:
        st.image(generated_asset["png"], caption=f"{generated_asset['employee_name']} — {generated_asset['branch']}", width=260)
        c1, c2 = st.columns(2)
        with c1:
            st.download_button(
                "DOWNLOAD QR PNG", generated_asset["png"],
                file_name=f"SELVA_MOTORS_QR_{selected_id}.png", mime="image/png",
                key="download_employee_qr_png",
            )
        with c2:
            st.download_button(
                "DOWNLOAD / PRINT QR PDF", generated_asset["pdf"],
                file_name=f"SELVA_MOTORS_QR_{selected_id}.pdf", mime="application/pdf",
                key="download_employee_qr_pdf",
            )
    elif qr_status["status"] == "ACTIVE":
        st.info("An active QR exists, but its raw token is intentionally not recoverable. Regenerate it to view/download a new printable QR; the previous QR will be revoked.")

    if qr_status["status"] == "ACTIVE":
        confirm_revoke = st.checkbox("I confirm that this employee QR should be revoked immediately.", key=f"confirm_qr_revoke_{selected_id}")
        if st.button("REVOKE EMPLOYEE QR", key="revoke_employee_qr_button"):
            if not confirm_revoke:
                st.error("Confirm QR revocation first.")
            else:
                revoked = registry.revoke_employee_qr(
                    selected_id, str(st.session_state.get("user_id", "")),
                    str(st.session_state.get("role", "")),
                )
                if revoked.get("ok"):
                    st.session_state.pop("_employee_qr_generated_asset", None)
                    st.success("Employee QR revoked. The old QR is no longer valid.")
                else:
                    st.error(revoked.get("message", "QR revocation failed."))


def page_admin_panel():
    if not is_admin():
        st.error("Admin access only.")
        return
    page_hero("Admin Panel", "Employee writes, manual approval actions and local API-call audit. No business records are fetched.", "Admin")
    employee_tab, branch_gps_tab, device_tab, qr_tab, approval_tab, audit_tab = st.tabs([
        "Employee Management", "Branch GPS Settings", "Device Management",
        "Employee QR Management", "Request Approval", "API Call Audit",
    ])

    with employee_tab:
        st.subheader("Create Employee")
        with st.form("create_employee_write_only"):
            new_user_id = st.text_input("User ID")
            new_password = st.text_input("Password", type="password")
            new_name = st.text_input("Employee Name")
            new_role = st.selectbox("Role", ["Admin", "Manager", "Technician", "Prathisha / System Staff"])
            new_status = st.selectbox("Status", ["Active", "Inactive"])
            new_location = st.selectbox("Assigned Branch / Location", ["Select branch", *BRANCHES], key="new_employee_location")
            confirmed_unique = st.checkbox("I verified this User ID is unique in the employee register.")
            create_submitted = st.form_submit_button("CREATE EMPLOYEE", type="primary", use_container_width=True)
        if create_submitted:
            if not all([new_user_id.strip(), new_password, new_name.strip()]):
                st.error("User ID, password and employee name are required.")
            elif new_location not in BRANCHES:
                st.error("Select a valid employee branch: Kilvelur or Thirukkuvalai.")
            elif not confirmed_unique:
                st.error("Verify that the User ID is unique before appending the employee row.")
            else:
                ok = append_row("employees", {
                    "User ID": new_user_id.strip(),
                    "Password": _password_hash(new_password),
                    "Employee Name": new_name.strip(),
                    "Role": new_role,
                    "Status": new_status,
                    "Location": new_location,
                })
                if ok:
                    st.success("Employee row created. Password is stored as a salted PBKDF2 hash.")

        st.divider()
        st.subheader("Update Employee / Reset Password")
        st.caption("Write-only mode does not fetch the employee register. Enter the exact Google Sheet row number (row 1 is the header).")
        with st.form("update_employee_write_only"):
            employee_row = st.number_input("Employee worksheet row number", min_value=2, step=1, value=2)
            update_user_id = st.text_input("Confirm User ID for this row")
            update_name = st.text_input("Employee Name")
            update_role = st.selectbox("Updated Role", ["Admin", "Manager", "Technician", "Prathisha / System Staff"], key="update_employee_role")
            update_status = st.selectbox("Updated Status", ["Active", "Inactive"], key="update_employee_status")
            updated_password = st.text_input("New Password (leave blank to keep unchanged)", type="password")
            update_confirmed = st.checkbox("I verified the row number and User ID against the employee register.")
            update_submitted = st.form_submit_button("UPDATE EMPLOYEE", use_container_width=True)
        if update_submitted:
            if not update_user_id.strip() or not update_confirmed:
                st.error("Confirm the User ID and exact row number before updating.")
            else:
                if updated_password:
                    values = [[_password_hash(updated_password), update_name.strip(), update_role, update_status]]
                    if update_sheet_range("employees", f"B{int(employee_row)}:E{int(employee_row)}", values):
                        st.success("Employee details and password updated.")
                else:
                    values = [[update_name.strip(), update_role, update_status]]
                    if update_sheet_range("employees", f"C{int(employee_row)}:E{int(employee_row)}", values):
                        st.success("Employee details updated; the existing password was left unchanged.")

        st.divider()
        st.subheader("Employee Branch Assignment")
        st.caption("The employee register is the existing Google Sheets 'employees' worksheet in this project; no separate Employee .xlsx file was included in the uploaded project.")
        st.warning("Existing employee Location values cannot be inferred from the current source data. Assign every existing employee explicitly before they use Attendance; missing or invalid Location is blocked rather than defaulted.")
        if st.button("ADD LOCATION COLUMN TO EMPLOYEE REGISTER", key="add_employee_location_column", use_container_width=True):
            location_ok, location_message = ensure_employee_location_column_for_admin()
            if location_ok:
                st.success(location_message)
            else:
                st.error(location_message)
        st.caption("This adds only the Location header at F1 after verifying the existing A:E headers and checking that F2:F is empty. It does not edit any employee row.")
        st.caption("Employee register reads are disabled in normal Admin operations. Before saving a branch assignment, Admin must cross-check the worksheet row number and User ID directly in Google Sheets; the confirmation is manual, not an automatic row-ID lookup.")
        with st.form("employee_branch_assignment_form"):
            branch_employee_row = st.number_input("Employee worksheet row number", min_value=2, step=1, value=2, key="branch_employee_row")
            branch_employee_user = st.text_input("Confirm Employee User ID", key="branch_employee_user_id")
            branch_employee_location = st.selectbox("Assign Branch", list(BRANCHES), key="branch_employee_location")
            branch_employee_confirm = st.checkbox("I checked the exact Employee row number and User ID.", key="branch_employee_confirm")
            branch_employee_submit = st.form_submit_button("UPDATE EMPLOYEE BRANCH", use_container_width=True)
        if branch_employee_submit:
            if not branch_employee_user.strip() or not branch_employee_confirm:
                st.error("Confirm the employee User ID and row number before updating the branch.")
            else:
                header_ok, header_message = ensure_employee_location_column_for_admin()
                if not header_ok:
                    st.error(header_message)
                elif update_sheet_range("employees", f"F{int(branch_employee_row)}:F{int(branch_employee_row)}", [[branch_employee_location]]):
                    st.success(f"Employee branch updated to {branch_employee_location}. The employee must log out and log in again for the new assignment to load.")

    with device_tab:
        st.subheader("Secure Employee Device Registration")
        reset_notice = st.session_state.pop("_device_admin_reset_notice", "")
        if reset_notice:
            st.success(reset_notice)
        st.caption("One active browser token per Employee ID and one Employee ID per active token. Only Admin can revoke and authorize a replacement registration.")
        st.info("Device records are stored in a private Firestore registry, not in the employee or attendance Google Sheets worksheets. Raw browser tokens are never stored in Firestore.")
        with st.form("device_employee_search_form"):
            device_employee_query = st.text_input("Search by Employee ID or Employee Name")
            device_search_submitted = st.form_submit_button("SEARCH EMPLOYEE", use_container_width=True)
        if device_search_submitted:
            if not device_employee_query.strip():
                st.warning("Enter an Employee ID or Employee Name to search.")
            else:
                try:
                    employee_frame = read_employee_directory_for_device_admin()
                    query_value = device_employee_query.strip().casefold()
                    matches = []
                    for _, employee_row in employee_frame.iterrows():
                        employee_id_value = str(employee_row.get("User ID", "") or "").strip()
                        employee_name_value = str(employee_row.get("Employee Name", "") or "").strip()
                        if query_value in employee_id_value.casefold() or query_value in employee_name_value.casefold():
                            if employee_id_value:
                                matches.append({
                                    "User ID": employee_id_value,
                                    "Employee Name": employee_name_value,
                                    "Role": str(employee_row.get("Role", "") or ""),
                                    "Status": str(employee_row.get("Status", "") or ""),
                                })
                    st.session_state["_device_admin_search_results"] = matches
                    st.session_state["_device_admin_search_query"] = device_employee_query.strip()
                except Exception as exc:
                    st.session_state.pop("_device_admin_search_results", None)
                    st.error("Employee search failed. No device settings were changed.")
                    st.caption(f"{type(exc).__name__}: {exc}")

        device_matches = st.session_state.get("_device_admin_search_results", [])
        if device_matches:
            match_by_id = {item["User ID"]: item for item in device_matches}
            selected_device_employee = st.selectbox(
                "Matching employee",
                options=list(match_by_id),
                format_func=lambda employee_id_value: (
                    f"{match_by_id[employee_id_value]['Employee Name']} — {employee_id_value}"
                ),
                key="device_admin_selected_employee",
            )
            selected_employee_record = match_by_id[selected_device_employee]
            st.write(
                f"**Role:** {selected_employee_record['Role']}  |  **Account Status:** {selected_employee_record['Status']}"
            )
            try:
                device_registry = get_device_registry()
                registration_status = device_registry.employee_status(selected_device_employee)
                if registration_status.get("status") == "REGISTERED":
                    st.success("Device status: REGISTERED")
                    st.write("Registration date/time (IST): " + str(registration_status.get("registered_at") or "Not available"))
                elif registration_status.get("status") == "RESET_REQUIRED":
                    st.warning("Device status: RESET – employee must register a replacement browser.")
                    st.write("Last reset date/time (IST): " + str(registration_status.get("reset_at") or "Not available"))
                else:
                    st.info("Device status: NOT REGISTERED")

                with st.form("admin_device_reset_confirmation_form"):
                    reset_confirm = st.checkbox(
                        f"I confirm that I am resetting the device registration for {selected_device_employee}.",
                        key=f"admin_device_reset_confirm_{selected_device_employee}",
                    )
                    reset_submit = st.form_submit_button("RESET / REVOKE DEVICE", type="primary", use_container_width=True)
                if reset_submit:
                    if not reset_confirm:
                        st.error("Confirm the device reset before continuing.")
                    else:
                        reset_result = device_registry.reset_employee_device(
                            selected_device_employee,
                            admin_id=str(st.session_state.get("user_id", "")),
                            admin_role=str(st.session_state.get("role", "")),
                        )
                        if reset_result.get("ok"):
                            st.session_state["_device_admin_reset_notice"] = reset_result.get("message", "Device registration reset.")
                            if selected_device_employee.casefold() == str(st.session_state.get("user_id", "")).strip().casefold():
                                st.session_state.pop("_attendance_device_token", None)
                                st.session_state.pop("_device_registration_pending", None)
                            st.rerun()
                        else:
                            st.error(reset_result.get("message", "Device reset failed."))
            except Exception as exc:
                st.error("Private device registry is unavailable. Device status and reset are blocked.")
                st.caption(f"{type(exc).__name__}: {exc}")
        elif st.session_state.get("_device_admin_search_results") == [] and st.session_state.get("_device_admin_search_query"):
            st.warning("No matching employee was found. Check the exact Employee ID or Name.")

        st.divider()
        st.subheader("Device Security Audit")
        if st.button("LOAD RECENT DEVICE SECURITY EVENTS", key="load_device_security_audit"):
            try:
                recent_events = get_device_registry().list_recent_audit_events(limit=50)
                safe_events = [
                    {key: event.get(key, "") for key in (
                        "Employee ID", "Event Type", "Date", "Time", "Admin ID", "Result", "Reason"
                    )}
                    for event in recent_events
                ]
                st.session_state["_device_security_audit_view"] = safe_events
            except Exception as exc:
                st.error("Device audit log could not be loaded.")
                st.caption(f"{type(exc).__name__}: {exc}")
        if st.session_state.get("_device_security_audit_view"):
            st.dataframe(pd.DataFrame(st.session_state["_device_security_audit_view"]), use_container_width=True, hide_index=True)
        elif st.session_state.get("_device_security_audit_view") == []:
            st.info("No device security events have been recorded yet.")

    with qr_tab:
        render_employee_qr_management()

    with branch_gps_tab:
        st.subheader("Branch-wise GPS Configuration")
        st.caption("Kilvelur uses the exact existing app coordinates until a saved Google Sheets setting is available. Thirukkuvalai has no default coordinates and must be entered by Admin.")
        current_settings, settings_error = read_branch_settings()
        missing_branch_tab = "WorksheetNotFound" in settings_error or "worksheet not found" in settings_error.lower()
        if settings_error and not current_settings and missing_branch_tab:
            st.warning("Branch GPS settings are not initialized in Google Sheets yet. Press the button below to create the one required configuration worksheet.")
            if st.button("INITIALIZE BRANCH GPS SETTINGS", type="primary", use_container_width=True, key="initialize_branch_settings"):
                init_ok, init_message = sheets_ensure_branch_settings_sheet({
                    "latitude": COMPANY_LAT,
                    "longitude": COMPANY_LON,
                    "allowed_radius": ALLOWED_RADIUS_METER,
                })
                if init_ok:
                    clear_branch_settings_cache()
                    st.success(init_message)
                    st.rerun()
                else:
                    st.error(init_message)
        elif settings_error:
            st.error("Branch GPS settings could not be verified: " + settings_error)
            st.warning("No GPS configuration was changed. Correct the branch_settings worksheet before attendance can use it.")
        else:
            kilvelur_row = current_settings.get("Kilvelur", {})
            thirukkuvalai_row = current_settings.get("Thirukkuvalai", {})
            display_rows = []
            for branch_name, row in (("Kilvelur", kilvelur_row), ("Thirukkuvalai", thirukkuvalai_row)):
                if branch_name == "Kilvelur" and not row:
                    lat_value, lon_value, radius_value = COMPANY_LAT, COMPANY_LON, ALLOWED_RADIUS_METER
                    source_label = "Existing code coordinates"
                else:
                    lat_value = row.get("Latitude", "")
                    lon_value = row.get("Longitude", "")
                    radius_value = row.get("Allowed Radius", "")
                    source_label = "Google Sheets" if row else "Not configured"
                display_rows.append({"Branch": branch_name, "Latitude": lat_value, "Longitude": lon_value, "Allowed Radius (m)": radius_value, "Source": source_label})
            st.dataframe(pd.DataFrame(display_rows), use_container_width=True, hide_index=True)
            if not kilvelur_row or not thirukkuvalai_row:
                st.warning("One or both branch rows are missing. Add only the missing branch row; existing settings will not be overwritten.")
                if st.button("ADD MISSING BRANCH SETTINGS ROWS", key="add_missing_branch_settings_rows"):
                    init_ok, init_message = sheets_ensure_branch_settings_sheet({
                        "latitude": COMPANY_LAT,
                        "longitude": COMPANY_LON,
                        "allowed_radius": ALLOWED_RADIUS_METER,
                    })
                    if init_ok:
                        clear_branch_settings_cache()
                        st.success(init_message)
                        st.rerun()
                    else:
                        st.error(init_message)
            else:
                def _number_or_default(value, default=0.0):
                    try:
                        return float(value)
                    except (TypeError, ValueError):
                        return float(default)
                with st.form("branch_gps_configuration_form"):
                    st.markdown("**Kilvelur – Existing location**")
                    k1, k2, k3 = st.columns(3)
                    k_lat = k1.number_input("Kilvelur Latitude", value=_number_or_default(kilvelur_row.get("Latitude"), COMPANY_LAT), format="%.6f")
                    k_lon = k2.number_input("Kilvelur Longitude", value=_number_or_default(kilvelur_row.get("Longitude"), COMPANY_LON), format="%.6f")
                    k_radius = k3.number_input("Kilvelur Allowed Radius (m)", min_value=1.0, value=_number_or_default(kilvelur_row.get("Allowed Radius"), ALLOWED_RADIUS_METER), step=5.0)
                    st.markdown("**Thirukkuvalai – Admin configuration required**")
                    t1, t2, t3 = st.columns(3)
                    # Text inputs intentionally remain blank until Admin enters real GPS values;
                    # zero coordinates must not be silently treated as configured defaults.
                    t_lat = t1.text_input("Thirukkuvalai Latitude", value=str(thirukkuvalai_row.get("Latitude", "") or ""))
                    t_lon = t2.text_input("Thirukkuvalai Longitude", value=str(thirukkuvalai_row.get("Longitude", "") or ""))
                    t_radius = t3.text_input("Thirukkuvalai Allowed Radius (m)", value=str(thirukkuvalai_row.get("Allowed Radius", "") or ""))
                    gps_save = st.form_submit_button("SAVE BOTH BRANCH GPS SETTINGS", type="primary", use_container_width=True)
                if gps_save:
                    k_cfg, k_err = validate_gps_config(k_lat, k_lon, k_radius)
                    t_cfg, t_err = validate_gps_config(t_lat, t_lon, t_radius)
                    if not k_cfg:
                        st.error("Kilvelur: " + k_err)
                    elif not t_cfg:
                        st.error("Thirukkuvalai: " + t_err)
                    else:
                        saved = update_branch_settings_rows([
                            (kilvelur_row["row_number"], [k_cfg["latitude"], k_cfg["longitude"], k_cfg["allowed_radius"]]),
                            (thirukkuvalai_row["row_number"], [t_cfg["latitude"], t_cfg["longitude"], t_cfg["allowed_radius"]]),
                        ])
                        if saved:
                            st.success("Both branch GPS configurations were saved in one Google Sheets write. Attendance sessions will use refreshed values.")

    with approval_tab:
        st.subheader("Approve / Reject Delete Request")
        st.caption("The request and invoice registers are not downloaded. Admin must provide the exact row numbers checked in the secure Google Sheet register.")
        request_row = st.number_input("Delete request row number", min_value=2, step=1, value=2, key="approval_request_row")
        invoice_row = st.number_input("Invoice row number (approve only)", min_value=2, step=1, value=2, key="approval_invoice_row")
        approval_note = st.text_input("Admin note (optional)", key="approval_note")
        confirm_approval = st.checkbox("I verified both worksheet row numbers and the request details.", key="confirm_delete_approval")
        confirm_rejection = st.checkbox("I verified the delete request row before rejecting it.", key="confirm_delete_rejection")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("APPROVE & DELETE INVOICE", type="primary", use_container_width=True):
                if not confirm_approval:
                    st.error("Confirm the request and invoice row numbers before deletion.")
                    return
                if approve_delete_request(int(invoice_row), int(request_row)):
                    st.success("Invoice row deleted and request marked Approved atomically.")
        with c2:
            if st.button("REJECT REQUEST", use_container_width=True):
                if not confirm_rejection:
                    st.error("Confirm the request row before rejecting it.")
                    return
                if update_sheet_range("delete_requests", f"H{int(request_row)}:I{int(request_row)}", [["Rejected", now_stamp()]]):
                    st.success("Request marked Rejected.")
        if approval_note.strip():
            st.caption("Admin note entered: " + approval_note.strip())

    with audit_tab:
        st.subheader("Google Sheets API Activity — this server session")
        summary = get_api_call_audit_summary()
        if summary:
            st.dataframe(pd.DataFrame(summary), use_container_width=True, hide_index=True)
        else:
            st.info("No Google Sheets API activity has been recorded in this server session yet.")
        audit_col1, audit_col2 = st.columns(2)
        with audit_col1:
            if st.button("Refresh Audit View", use_container_width=True):
                st.rerun()
        with audit_col2:
            if st.button("Reset Audit Counters", use_container_width=True):
                reset_api_call_audit()
                st.rerun()


def menu_page():
    st.sidebar.markdown(
        "<div style='text-align:center;padding:10px 0 16px 0;'><div style='font-size:25px;font-weight:900;color:#fff;'>HERO CONNECT</div><div style='font-size:11px;letter-spacing:2px;color:#fb7185;'>SELVA MOTORS ERP</div></div>",
        unsafe_allow_html=True,
    )
    st.sidebar.markdown(
        f"<div style='padding:12px;border-radius:16px;background:#ffffff12;margin-bottom:12px;'><b>{st.session_state.get('employee_name','')}</b><br><span style='color:#fda4af'>{st.session_state.get('role','')}</span></div>",
        unsafe_allow_html=True,
    )
    if st.sidebar.button("Logout", use_container_width=True):
        retained = {
            key: value for key, value in st.session_state.items()
            if key.startswith(("attendance_saved_", "invoice_jobcard_saved_", "delete_request_sent_"))
        }
        st.session_state.clear()
        st.session_state.update(retained)
        st.rerun()
    if is_admin():
        pages = ["Advanced Reports", "RTO – Registration Follow-up", "Attendance", "Admin Panel", "Hero Bikes", "QR Scan", "Manual Bill", "Extra Fittings", "JOBCARD"]
    elif is_manager():
        pages = ["Attendance", "Advanced Reports", "RTO – Registration Follow-up", "QR Scan", "Manual Bill", "Hero Bikes", "LETTER PAD", "Extra Fittings", "JOBCARD"]
    elif is_technician():
        pages = ["Attendance", "Upload Invoice", "Daily Service Report", "RTO – Registration Follow-up", "QR Scan", "Manual Bill", "Delete Invoice Request", "Hero Bikes", "JOBCARD"]
    elif is_prathisha():
        pages = ["Attendance", "Advanced Reports", "RTO – Registration Follow-up", "Hero Bikes", "Extra Fittings", "JOBCARD"]
    else:
        pages = ["Attendance", "RTO – Registration Follow-up", "JOBCARD"]
    icons = {
        "Reports": "📑", "Advanced Reports": "📈", "RTO – Registration Follow-up": "🛵", "Attendance": "📍", "Admin Panel": "⚙️", "Hero Bikes": "🏍️",
        "Manual Bill": "🧾", "QR Scan": "🔎", "Extra Fittings": "📋", "Upload Invoice": "📄",
        "Daily Service Report": "📊", "Delete Invoice Request": "🗑️", "LETTER PAD": "📝", "JOBCARD": "📄",
    }
    labels = [f"{icons.get(page, '•')} {page}" for page in pages]
    selected = st.sidebar.radio("Menu", labels, label_visibility="collapsed")
    return selected.split(" ", 1)[1]


def main():
    ensure_local_work_dirs()
    # The QR token is carried in a URL fragment, not a query string. The browser
    # component reads it once and removes it from the address bar; fragments are
    # not sent in HTTP request/access logs.
    try:
        qr_fragment = read_attendance_qr_fragment()
    except Exception:
        qr_fragment = None
    if isinstance(qr_fragment, dict) and qr_fragment.get("ok"):
        incoming_qr_token = str(qr_fragment.get("token", "") or "").strip()
        existing_qr_token = str(st.session_state.get("_qr_attendance_token", "") or "")
        if incoming_qr_token and not hmac.compare_digest(existing_qr_token, incoming_qr_token):
            for key in list(st.session_state.keys()):
                if key.startswith("_qr_attendance_"):
                    st.session_state.pop(key, None)
            st.session_state["_qr_attendance_token"] = incoming_qr_token
            st.session_state["_qr_attendance_active"] = True
            st.session_state["_qr_attendance_nonce"] = secrets.token_urlsafe(24)
    # A fixed employee QR opens the same HTTPS application. This route is
    # intentionally handled before normal login/menu routing; it still requires
    # a valid QR, the matching registered browser token and assigned-branch GPS.
    if st.session_state.get("_qr_attendance_active"):
        page_qr_attendance()
        return
    if not st.session_state.get("logged_in"):
        page_login()
        return
    selected_page = menu_page()
    if selected_page == "JOBCARD":
        render_jobcard_page_compat()
    elif selected_page == "RTO – Registration Follow-up":
        page_rto()
    elif selected_page == "Attendance":
        page_attendance()
    elif selected_page == "Upload Invoice":
        page_upload_invoice()
    elif selected_page == "Daily Service Report":
        page_reports(daily_only=True)
    elif selected_page in {"Advanced Reports", "Reports"}:
        page_reports(daily_only=False)
    elif selected_page == "Hero Bikes":
        page_hero_bikes()
    elif selected_page == "QR Scan":
        page_qr_scan_inventory()
    elif selected_page == "Manual Bill":
        page_manual_invoice()
    elif selected_page == "Delete Invoice Request":
        page_delete_invoice_request()
    elif selected_page == "Admin Panel":
        page_admin_panel()
    elif selected_page == "Extra Fittings":
        try:
            from extra_fittings import render_extra_fittings_page
            render_extra_fittings_page()
        except Exception as exc:
            st.error("Extra Fittings page could not be loaded.")
            st.caption(str(exc))
    elif selected_page == "LETTER PAD":
        from ui_modules.letter_pad import render_letter_pad_page
        render_letter_pad_page()
    else:
        st.error("This page is not available in the write-only ERP workflow.")


if __name__ == "__main__":
    main()
