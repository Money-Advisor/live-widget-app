#!/usr/bin/env python3
"""
Spark Flow Widget
-----------------
Desktop call-compliance widget (Phase 3).

Agent logs in (native PyQt6 login -> POST /auth/login-widget), the widget fetches
company compliance config (GET /api/widget/config), then records mic + speaker
audio to the recording server while showing live compliance alerts pushed back
over the same WebSocket. Minimizes to the Windows system tray instead of closing.

Requirements:
    pip install PyQt6 pyaudiowpatch websocket-client requests
"""

import os
import sys
import time
import wave
import datetime
import threading
import json
import struct
import subprocess
import tempfile
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

from send_queue import SendQueue, AUDIO as _Q_AUDIO, CONTROL as _Q_CONTROL
import downsample
import sso_sign_in

try:
    import pyaudiowpatch as pyaudio
except ImportError:
    sys.exit(
        "pyaudiowpatch is not installed.\n"
        "Install it with:  pip install pyaudiowpatch"
    )

try:
    import requests
except ImportError:
    sys.exit(
        "requests is not installed.\n"
        "Install it with:  pip install requests"
    )

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget,
    QVBoxLayout, QHBoxLayout, QGridLayout, QFormLayout,
    QLabel, QComboBox, QPushButton,
    QGroupBox, QSystemTrayIcon, QMenu,
    QMessageBox, QLineEdit, QSizePolicy, QGraphicsOpacityEffect,
    QFrame, QCheckBox, QStackedWidget, QScrollArea,
)
from PyQt6.QtCore import (
    Qt, QThread, QObject, pyqtSignal,
    QTimer, QEvent, QSettings, QPropertyAnimation, QEasingCurve,
    QSize, QRectF, QByteArray, pyqtProperty,
)
from PyQt6.QtGui import (
    QIcon, QPixmap, QPainter, QColor, QBrush, QPen, QAction, QFont,
)
from PyQt6.QtSvg import QSvgRenderer


# ──────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────
CHUNK = 4096                       # Phase 3: was 1024
AUDIO_FORMAT = pyaudio.paInt16

# Virtual / processed input devices we must never record from: they carry
# noise-cancelled and accent-converted audio (e.g. Krisp), not the raw agent
# voice the audit pipeline needs. We want the physical headset mic underneath.
_EXCLUDED_MIC_SUBSTRINGS = ("krisp",)


def _is_excluded_mic(name: str) -> bool:
    """True if a mic device name belongs to an excluded virtual/processed source."""
    lowered = (name or "").lower()
    return any(sub in lowered for sub in _EXCLUDED_MIC_SUBSTRINGS)


def _pick_stream_format(is_supported, channels_list, rates_list):
    """First (channels, rate) combo the device actually supports, else None.

    Used to capture a WASAPI *loopback* stream at the render device's true mix
    format. Guessing a format the device doesn't natively support (the old
    behaviour) yields misaligned/garbled samples — distortion + noise."""
    for ch in channels_list:
        for rate in rates_list:
            if is_supported(ch, rate):
                return (ch, rate)
    return None


def _norm_dev(name: str) -> str:
    """Normalize a device name for tolerant matching: lowercase, collapse spaces,
    and fold typographic apostrophes to a plain one. Bluetooth/AirPods names vary
    by exactly these between sessions/profiles, which broke exact-string matching."""
    s = (name or "").lower().strip()
    for ch in ("’", "‘", "ʼ", "`"):   # curly/modifier apostrophes
        s = s.replace(ch, "'")
    return " ".join(s.split())


def _match_device_index(names: list[str], target: str) -> int:
    """Index of the device best matching `target`, or -1. Exact (normalized) first,
    then a substring match either direction (handles profile-renamed suffixes)."""
    if not target:
        return -1
    nt = _norm_dev(target)
    norm = [_norm_dev(n) for n in names]
    if nt in norm:
        return norm.index(nt)
    for i, n in enumerate(norm):
        if n and (nt in n or n in nt):
            return i
    return -1


# PortAudio's global init/terminate is reference-counted but NOT thread-safe, and the
# widget stands up one PyAudio handle per RecordingThread, both started back to back.
# Constructing two concurrently segfaults the interpreter — reproduced deterministically
# on this hardware, 5 trials out of 5, while sequential construction never failed. A
# crash here takes the whole widget down mid-call, silently, from the agent's point of
# view. Serialising construction and teardown costs a few milliseconds once per call.
_PA_LOCK = threading.Lock()


def _new_pyaudio():
    """Construct a PyAudio handle without racing another thread's Pa_Initialize."""
    with _PA_LOCK:
        return pyaudio.PyAudio()


def _end_pyaudio(p) -> None:
    """Terminate a PyAudio handle without racing another thread's Pa_Terminate."""
    if p is None:
        return
    with _PA_LOCK:
        try:
            p.terminate()
        except Exception:
            pass


def _now() -> float:
    """Monotonic clock. Indirected through a function purely so the gap-fill can be
    driven deterministically in tests instead of by sleeping through real stalls."""
    return time.monotonic()


def _stamp() -> str:
    """Wall-clock time for the log, to the millisecond.

    widget.log had no clock on any line until 2.9.52, so a report like "the
    card came 40 seconds late" could not be checked against the server's
    record of when it fired. Wall clock, not `_now()`: it has to line up with
    the server's timestamps and the recording, not with this process.
    """
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]


# pyaudiowpatch names a loopback after the render endpoint it taps, e.g.
# 'Headphones (PLT Focus)' -> 'Headphones (PLT Focus) [Loopback]'.
_LOOPBACK_SUFFIX = " [Loopback]"


def _render_index_for_loopback(devices: list[dict], loopback_name: str) -> int:
    """PortAudio index of the render endpoint a loopback taps, or -1.

    Needed by RenderKeepAlive: to hold an endpoint open we must write to the
    OUTPUT device, and the loopback entry we capture from is a different device
    with a different index. Matching is by name, tolerant in the same way as
    _match_device_index (Bluetooth headsets get renamed between profiles)."""
    base = (loopback_name or "").strip()
    if base.lower().endswith(_LOOPBACK_SUFFIX.lower()):
        base = base[: -len(_LOOPBACK_SUFFIX)].strip()
    if not base:
        return -1
    outputs = [
        d for d in devices
        if int(d.get("maxOutputChannels", 0)) > 0
        and not d.get("isLoopbackDevice", False)
    ]
    nb = _norm_dev(base)
    for d in outputs:                                  # exact first
        if _norm_dev(d.get("name", "")) == nb:
            return int(d.get("index", -1))
    for d in outputs:                                  # then substring either way
        n = _norm_dev(d.get("name", ""))
        if n and (nb in n or n in nb):
            return int(d.get("index", -1))
    return -1


def _index_for_saved_mic(names: list[str], saved_name: str) -> int:
    """Index of the agent's remembered mic in the dropdown list, else 0.

    The agent picks their device (e.g. a Bluetooth headset) once; we persist the
    name and re-select it on every launch so they never re-pick. Tolerant matching
    (see _match_device_index) handles Bluetooth/AirPods name variance. Falls back
    to 0 when nothing is saved or the saved device isn't currently connected."""
    i = _match_device_index(names, saved_name)
    return i if i >= 0 else 0


def _index_for_saved_or_default_spk(spk_names: list[str], saved_name: str,
                                    default_output_name: str) -> int:
    """Index of the speaker-loopback to capture the customer's audio.

    Priority: (1) the agent's remembered manual override, (2) the loopback of the
    Windows default output device — which follows the headset when connected, so
    the customer side auto-pairs with the chosen mic — (3) first device. WASAPI
    loopback names embed the output device name (e.g. 'Headset (PLT) [Loopback]'),
    so we match the default output name as a substring."""
    i = _match_device_index(spk_names, saved_name)
    if i >= 0:
        return i
    i = _match_device_index(spk_names, default_output_name)
    if i >= 0:
        return i
    return 0


def _needs_mic_gate(token: str, saved_mic: str) -> bool:
    """First-run mic setup gate: True when the agent is logged in but has never
    picked a microphone. Blocks recording (incl. dialer auto-start) behind a
    one-time setup overlay so we never record a silent/wrong default device.
    Not logged in -> the login screen handles it, so no gate."""
    return bool(token) and not saved_mic

# Backend API (login + config) and recording-server WebSocket.
# Point at the deployed server; both are overridable via QSettings (Settings panel).
# (Update these to the public subdomain — https:// + wss:// — once DNS/HTTPS is live.)
DEFAULT_API_BASE_URL = "http://192.168.80.53:8080"
DEFAULT_RECORDING_WS = "ws://192.168.80.53:8765"

# WebSocket budgets. These answer two DIFFERENT questions and must not share a number:
#   - connect: "is the recording server reachable?" A server that isn't listening
#     should fail fast, so this stays short.
#   - handshake: "how long may the server take to ANSWER?" Answering identify /
#     session_start / session_resume means authenticating the agent's token and
#     writing a session row, so on a busy server it is legitimately slow.
# create_connection's timeout silently governs every later read on the socket too, so
# both used to be 10s. A server queueing behind a database connection then looked
# exactly like an unreachable one: the agent got "Connection timed out" and the call
# refused to start, and a buffered call could not be resumed so it stored as dropped.
# Keep the handshake budget comfortably above the server's worst-case DB wait
# (_ACQUIRE_* in the server's persistence.py).
WS_CONNECT_TIMEOUT = 10
WS_HANDSHAKE_TIMEOUT = 30
# Socket timeout while a call is streaming. The receiver thread used to set this to
# 1.0s just so it could poll its stop flag — but websocket-client applies ONE timeout
# to the whole socket, so that 1s governed audio SENDS as well. One busy second on the
# server (its TCP buffer momentarily undrained) made a 16KB chunk time out, send_audio
# treats any send failure as "the socket died mid-call", and a perfectly healthy call
# was buffered, resumed, and — when the resume couldn't complete — stored as a dropped
# recording. At fleet scale that was most calls.
# Since GF1 (Nov 2026) it is the SENDER thread that waits on a stuck send, not the
# capture threads - they only queue - so a stuck send no longer costs any sound. The
# value is unchanged: after 5 s the link is treated as dead, buffered and resumed, which
# on 4 Nov is what got a struggling call onto a fresh, healthy connection.
WS_STREAM_TIMEOUT = 5

ORG = "Spark Flow"
APP = "Widget"

# This build's version. MUST be kept in step with installer/installer.iss AppVersion —
# it's what the auto-updater compares against the release registry (GET /api/version).
APP_VERSION = "2.9.72"

FF = "'Plus Jakarta Sans','DM Sans','Segoe UI',sans-serif"


def resource_path(rel: str) -> str:
    """Resolve a bundled asset path (works under PyInstaller's _MEIPASS)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


# ── Lucide icon paths (rendered crisply via QSvgRenderer) ─────
_LUCIDE = {
    "mail": '<rect x="2" y="4" width="20" height="16" rx="2"/>'
            '<path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/>',
    "lock": '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/>'
            '<path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    "eye":  '<path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 '
            '1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/><circle cx="12" cy="12" r="3"/>',
    "eye_off": '<path d="M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 '
               '10.747 10.747 0 0 1-1.444 2.49"/>'
               '<path d="M14.084 14.158a3 3 0 0 1-4.242-4.242"/>'
               '<path d="M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 '
               '10.75 10.75 0 0 1 4.446-5.143"/><path d="m2 2 20 20"/>',
    # lucide "refresh-cw" — crisp vector rescan glyph (replaces the ↻ text char).
    "refresh": '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/>'
               '<path d="M21 3v5h-5"/>'
               '<path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/>'
               '<path d="M3 21v-5h5"/>',
    # Filled glyphs for the PCI pause/resume buttons (rendered solid via fill).
    "pause": '<rect x="6" y="4" width="4.2" height="16" rx="1.4"/>'
             '<rect x="13.8" y="4" width="4.2" height="16" rx="1.4"/>',
    "play":  '<path d="M7 4.2a1 1 0 0 1 1.52-.85l11 7.8a1 1 0 0 1 0 1.7l-11 7.8A1 1 0 0 1 7 19.8z"/>',
}


def _dpr() -> float:
    """Device pixel ratio of the primary screen (for crisp hi-DPI pixmaps)."""
    app = QApplication.instance()
    try:
        if app is not None and app.primaryScreen() is not None:
            return max(1.0, float(app.primaryScreen().devicePixelRatio()))
    except Exception:
        pass
    return 1.0


def svg_icon(name: str, color: str = "#9AA0B4", size: int = 18, fill: bool = False) -> QIcon:
    """Render a lucide icon to a crisp, hi-DPI-aware QIcon. fill=True draws a
    solid glyph (for the pause/play buttons); default is an outline stroke."""
    body = _LUCIDE[name]
    fill_attr = color if fill else "none"
    stroke_w = 0 if fill else 2
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 24 24" fill="{fill_attr}" stroke="{color}" stroke-width="{stroke_w}" '
        f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    )
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    dpr = _dpr()
    pix = QPixmap(round(size * dpr), round(size * dpr))
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(painter)
    painter.end()
    pix.setDevicePixelRatio(dpr)
    return QIcon(pix)


class ToggleSwitch(QCheckBox):
    """A small iOS-style pill toggle (purple when on), drawn natively."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(40, 20)

    def sizeHint(self) -> QSize:
        return QSize(40, 20)

    def hitButton(self, pos) -> bool:
        return self.contentsRect().contains(pos)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        track = QColor("#9333EA") if self.isChecked() else QColor(255, 255, 255, 56)
        p.setBrush(track)
        p.drawRoundedRect(QRectF(0, 0, 40, 20), 10, 10)
        p.setBrush(QColor("#FFFFFF"))
        x = 22.0 if self.isChecked() else 2.0
        p.drawEllipse(QRectF(x, 2, 16, 16))
        p.end()


# ──────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────
def _make_icon(color: str, size: int = 32) -> QIcon:
    """Programmatically create a filled-circle icon in the given hex colour."""
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QBrush(QColor(color)))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(2, 2, size - 4, size - 4)
    painter.end()
    return QIcon(pix)


ICON_IDLE: QIcon | None = None
ICON_RECORDING: QIcon | None = None


def _init_icons():
    global ICON_IDLE, ICON_RECORDING
    ICON_IDLE = _make_icon("#2196F3")    # blue – idle (source)
    ICON_RECORDING = _make_icon("#F44336")   # red    – recording


# ──────────────────────────────────────────────────────────────
# Backend API client (login + widget config)
# ──────────────────────────────────────────────────────────────
class BackendError(Exception):
    """Something went wrong talking to the backend. Treated as TRANSIENT by the startup
    path (no network yet, server restarting, 5xx) — the session is kept and retried."""
    pass


class AuthError(BackendError):
    """The backend definitively rejected our credentials (401/403, or a refresh token
    that is no longer valid). This — and only this — signs the agent out."""
    pass


def api_login(base_url: str, email: str, password: str) -> dict:
    """POST /auth/login-widget -> {token, user:{id,name,company_name,role}}."""
    try:
        r = requests.post(
            f"{base_url.rstrip('/')}/auth/login-widget",
            json={"email": email, "password": password},
            timeout=15,
        )
    except requests.RequestException:
        raise BackendError("Could not reach the server. Check your connection.")
    if r.status_code == 200:
        return r.json()
    if r.status_code in (400, 401, 403):
        raise BackendError("Incorrect email or password.")
    raise BackendError(f"Login failed (server error {r.status_code}).")


def api_forgot_password(base_url: str, email: str) -> None:
    """POST /auth/forgot-password. The server answers the same way whether or not the
    address exists (it must not confirm who has an account), so there is nothing to
    return — anything other than a network/server failure counts as done."""
    try:
        r = requests.post(
            f"{base_url.rstrip('/')}/auth/forgot-password",
            json={"email": email},
            timeout=15,
        )
    except requests.RequestException:
        raise BackendError("Could not reach the server. Check your connection.")
    if r.status_code == 200:
        return
    if r.status_code == 429:
        raise BackendError("Too many attempts. Please wait a minute and try again.")
    raise BackendError(f"Could not send the reset email (server error {r.status_code}).")


# How the current session was signed in, so a renewal goes to the right place:
# "firebase" (email and password, through the backend) or "sso" (single sign-on,
# sso_sign_in.py, renewed at the SSO server). Set at sign-in and from QSettings
# auth/method at start; a session from before SSO has no auth/method = "firebase".
_session_auth = {"method": "firebase", "sso": {}}


def set_session_auth(method: str, sso_session: "dict | None" = None) -> None:
    sso = method == "sso" and isinstance(sso_session, dict) and bool(sso_session)
    _session_auth["method"] = "sso" if sso else "firebase"
    _session_auth["sso"] = dict(sso_session) if sso else {}


def session_auth_method() -> str:
    return _session_auth["method"]


def api_refresh(base_url: str, refresh_token: str) -> dict:
    """Renew the session the way it was signed in -> {token, refresh_token, expires_in}.
    AuthError (sign out) only when the issuer of the session says it is over."""
    if _session_auth["method"] == "sso":
        try:
            return sso_sign_in.refresh(_session_auth["sso"], refresh_token)
        except sso_sign_in.SsoRejected as exc:
            raise AuthError(str(exc))
        except sso_sign_in.SsoError as exc:
            raise BackendError(str(exc))
    return _api_refresh_firebase(base_url, refresh_token)


def _api_refresh_firebase(base_url: str, refresh_token: str) -> dict:
    """POST /auth/refresh-widget -> {token, refresh_token, expires_in}. Renews the
    session's id token from the long-lived refresh token (no password needed)."""
    try:
        r = requests.post(
            f"{base_url.rstrip('/')}/auth/refresh-widget",
            json={"refresh_token": refresh_token},
            timeout=15,
        )
    except requests.RequestException:
        raise BackendError("Could not reach the server. Check your connection.")
    if r.status_code == 200:
        return r.json()
    # 400/401/403 = the refresh token itself is no longer valid (revoked, password
    # changed, account removed) -> a real sign-out. Anything else (5xx, proxy error)
    # is transient and must NOT cost the agent their session.
    if r.status_code in (400, 401, 403):
        raise AuthError("Your session is no longer valid. Please sign in again.")
    raise BackendError(f"Session refresh failed (server error {r.status_code}).")


def api_get_config(base_url: str, token: str, etag: str | None = None,
                   department: str | None = None):
    """GET /api/widget/config. Returns the requests.Response (caller inspects).

    `department` (a department key) scopes the config to shared ∪ that
    department. Omitted -> the backend falls back to the agent's home
    department, else the whole company (backward compatible)."""
    headers = {"Authorization": f"Bearer {token}"}
    if etag:
        headers["If-None-Match"] = etag
    params = {"department": department} if department else None
    try:
        return requests.get(
            f"{base_url.rstrip('/')}/api/widget/config",
            headers=headers, params=params, timeout=15,
        )
    except requests.RequestException:
        raise BackendError("Could not reach the server. Check your connection.")


def api_get_me(base_url: str, token: str) -> dict:
    """GET /api/me -> the current user's profile (id, full_name, email, role,
    company, department). Raises BackendError on any non-200."""
    try:
        r = requests.get(
            f"{base_url.rstrip('/')}/api/me",
            headers={"Authorization": f"Bearer {token}"}, timeout=15,
        )
    except requests.RequestException:
        raise BackendError("Could not reach the server. Check your connection.")
    if r.status_code == 200:
        return r.json()
    raise BackendError(f"Could not load your profile (server error {r.status_code}).")


def api_sso_widget_login(base_url: str, token: str) -> dict:
    """POST /auth/sso-widget-login -> the same `user` block /auth/login-widget gives.
    Records the sign-in on the backend (last login, the agent's activity, an invite
    left pending), which a token from the SSO server alone would never do."""
    try:
        r = requests.post(
            f"{base_url.rstrip('/')}/auth/sso-widget-login",
            headers={"Authorization": f"Bearer {token}"}, timeout=15,
        )
    except requests.RequestException:
        raise BackendError("Could not reach the server. Check your connection.")
    if r.status_code == 200:
        return (r.json() or {}).get("user") or {}
    if r.status_code in (401, 403):
        # The backend's own words: "not added to Spark Flow yet", "no access", ...
        try:
            detail = (r.json() or {}).get("detail")
        except ValueError:
            detail = None
        raise BackendError(detail if isinstance(detail, str) and detail
                           else "Your account doesn't have access to Spark Flow.")
    raise BackendError(f"Login failed (server error {r.status_code}).")


def _user_from_me(me: dict) -> dict:
    """Map a /api/me payload to the widget's internal _user shape
    ({id, name, email, company_name, role}), as returned by login-widget."""
    me = me or {}
    return {
        "id": me.get("id", "") or "",
        "name": me.get("full_name") or "",
        "email": me.get("email", "") or "",
        "company_name": (me.get("company") or {}).get("name", "") or "",
        "role": me.get("role", "") or "",
    }


# After a call the Focus panel asks "which department was this call for?" (OUTSTANDING
# MD2, Bilal + Faseeh, 3 Nov). Never on a call shorter than this: a no-answer or a
# wrong number is not worth the question.
DEPT_QUESTION_MIN_SECONDS = 30


def department_choices(me: dict) -> list:
    """The departments to pick from after a call, the main one first; [] = no question.

    The backend's rule for the answer (department_filing.answer_from_agent): only
    while the agent's main department files calls by department, and only into the
    departments that do, or the main one. One choice is no question, so an agent
    who works for one department is never asked."""
    depts = [d for d in ((me or {}).get("departments") or [])
             if isinstance(d, dict) and d.get("id") and d.get("name")]
    home = next((d for d in depts if d.get("main")), None)
    if home is None or not home.get("file_by_code"):
        return []
    picks = [{"id": str(d["id"]), "name": str(d["name"]), "main": bool(d.get("main"))}
             for d in depts if d.get("main") or d.get("file_by_code")]
    picks.sort(key=lambda d: not d["main"])
    return picks if len(picks) >= 2 else []


def api_answer_department(base_url: str, token: str, session_id: str, department_id: str) -> dict:
    """POST /api/widget/calls/{session_id}/department -> {department_id, result}.

    The agent's answer (MD2). It decides over the dialer's code; a manager's move by
    hand still stands (result "kept_hand_move"). A refusal (400) carries the
    backend's reason, written for the agent - "That is not one of your departments."."""
    try:
        r = requests.post(
            f"{base_url.rstrip('/')}/api/widget/calls/{session_id}/department",
            headers={"Authorization": f"Bearer {token}"},
            json={"department_id": department_id}, timeout=15,
        )
    except requests.RequestException:
        raise BackendError("Could not reach the server. Check your connection.")
    if r.status_code == 200:
        return r.json()
    if r.status_code == 400:
        try:
            detail = (r.json() or {}).get("detail")
        except ValueError:
            detail = None
        raise BackendError(detail if isinstance(detail, str) and detail
                           else "The server did not take the answer.")
    raise BackendError(f"Could not save the answer (server error {r.status_code}).")


# ──────────────────────────────────────────────────────────────
# Login worker: authenticate then load config, off the UI thread
# ──────────────────────────────────────────────────────────────
def _load_json_setting(settings, key) -> dict:
    """Read a JSON blob from QSettings, tolerating anything malformed/absent."""
    try:
        raw = settings.value(key, "") or ""
        if raw:
            val = json.loads(raw)
            if isinstance(val, dict):
                return val
    except Exception:
        pass
    return {}


def _as_expires_in(value) -> int:
    """Firebase returns expiresIn as a string of seconds; be tolerant."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 3600


def _needs_token_refresh(token, refresh_token, inflight, expiry, now=None) -> bool:
    """Pure decision (unit-testable without Qt): renew when we hold a session that's
    within 10 min of expiry (or of unknown age, expiry=0) plus a refresh token to
    renew it, and no refresh is already running."""
    now = time.time() if now is None else now
    return bool(token and refresh_token and not inflight and now >= expiry - 600)


class ForgotPasswordWorker(QThread):
    """Requests the reset email off the UI thread, like every other network call here."""
    succeeded = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, base_url, email, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.email = email

    def run(self):
        try:
            api_forgot_password(self.base_url, self.email)
        except BackendError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:                       # noqa: BLE001
            self.failed.emit(f"Unexpected error: {exc}")
        else:
            self.succeeded.emit()


class LoginWorker(QThread):
    # token, refresh_token, expires_in, user, config, etag
    succeeded = pyqtSignal(str, str, int, dict, dict, str)
    failed = pyqtSignal(str)

    def __init__(self, base_url, email, password, parent=None, sso_config=None):
        super().__init__(parent)
        self.base_url = base_url
        self.email = email
        self.password = password
        # Single sign-on: the backend's /auth/sso-config answer. None = email/password.
        self.sso_config = sso_config
        # Set on an SSO sign-in: what a later renewal needs (read by _on_login_succeeded).
        self.sso_session: dict = {}
        self._cancel = threading.Event()

    def cancel(self):
        """Stop waiting for the browser (the screen's Cancel)."""
        self._cancel.set()

    def run(self):
        try:
            if self.sso_config:
                try:
                    data = sso_sign_in.sign_in(self.sso_config, cancelled=self._cancel)
                except sso_sign_in.SsoError as exc:
                    raise BackendError(str(exc))
                self.sso_session = data.get("session") or {}
            else:
                data = api_login(self.base_url, self.email, self.password)
            token = data.get("token", "")
            refresh_token = data.get("refresh_token", "") or ""
            expires_in = _as_expires_in(data.get("expires_in"))
            if self.sso_config and token:
                user = api_sso_widget_login(self.base_url, token)
            else:
                user = data.get("user", {}) or {}
            if not token:
                raise BackendError("Server did not return a session token.")
            resp = api_get_config(self.base_url, token)
            if resp.status_code != 200:
                raise BackendError(
                    f"Could not load your company config ({resp.status_code}).")
            config = resp.json()
            etag = resp.headers.get("ETag", "")
            self.succeeded.emit(token, refresh_token, expires_in, user, config, etag)
        except BackendError as e:
            self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(f"Unexpected error: {e}")


class RefreshWorker(QThread):
    """Silently renews the id token from the refresh token, off the UI thread, so
    an idle widget never gets logged out mid-shift."""
    refreshed = pyqtSignal(str, str, int)   # token, refresh_token, expires_in
    failed = pyqtSignal(str)                # transient — keep the session, retry
    rejected = pyqtSignal()                 # credentials revoked — sign out

    def __init__(self, base_url, refresh_token, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.refresh_token = refresh_token

    def run(self):
        try:
            data = api_refresh(self.base_url, self.refresh_token)
            token = data.get("token", "") or ""
            if not token:
                raise BackendError("Server did not return a refreshed token.")
            refresh_token = data.get("refresh_token", "") or self.refresh_token
            self.refreshed.emit(token, refresh_token, _as_expires_in(data.get("expires_in")))
        except AuthError:
            # The refresh token itself was rejected (revoked, password changed, account
            # deleted). Must be caught BEFORE BackendError — AuthError subclasses it —
            # or a revoked agent would keep working for as long as the widget stays open.
            self.rejected.emit()
        except BackendError as e:
            self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(f"Unexpected error: {e}")


class SsoConfigFetch(QObject):
    """Asks the backend whether the sign-in screen offers single sign-on, off the UI
    thread, and hands the answer to the UI thread through `loaded` (None when the
    backend can't be reached: the screen then stays as it is).

    A daemon thread, not a QThread, on purpose. This starts by itself every time the
    sign-in screen comes up, and a QThread still running when its window is destroyed
    aborts the whole process ("QThread: Destroyed while thread is still running") -
    found 25 Nov when a test window was dropped while its fetch to a closed port was
    still in Windows' ~2 s connect retry. A daemon thread can outlive the window or the
    app harmlessly; a signal whose receiver is gone is simply not delivered."""
    loaded = pyqtSignal(object)

    def start(self, base_url: str) -> threading.Thread:
        def run():
            try:
                cfg = sso_sign_in.fetch_config(base_url)
            except Exception as exc:                   # noqa: BLE001 - never kill the screen
                print(f"[sso] sign-in options not loaded ({exc})")
                cfg = None
            try:
                self.loaded.emit(cfg)                  # queued to the UI thread
            except RuntimeError:
                pass                                   # the window is gone
        thread = threading.Thread(target=run, name="sso-config", daemon=True)
        thread.start()
        return thread


class DepartmentChoicesWorker(QThread):
    """The departments a call will be asked about (MD2), loaded off the UI thread
    when it connects, so the question is ready the moment the call ends. A failure
    asks nothing: the call is filed by the dialer's code, as it is without MD2."""
    loaded = pyqtSignal(object, object)     # the call's row id, the choices (a list)

    def __init__(self, base_url, token, call_id, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.token = token
        self.call_id = call_id

    def run(self):
        try:
            choices = department_choices(api_get_me(self.base_url, self.token))
        except Exception as e:
            print(f"[dept] departments not loaded ({e}) - this call is not asked about")
            choices = []
        self.loaded.emit(self.call_id, choices)


class DepartmentAnswerWorker(QThread):
    """Sends the agent's answer (MD2), off the UI thread."""
    done = pyqtSignal(object, str, object)  # the call's row id, the department, the reply
    failed = pyqtSignal(object, str, str)   # the call's row id, the department, why

    def __init__(self, base_url, token, call_id, department_id, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.token = token
        self.call_id = call_id
        self.department_id = department_id

    def run(self):
        try:
            reply = api_answer_department(self.base_url, self.token, self.call_id, self.department_id)
            self.done.emit(self.call_id, self.department_id, reply if isinstance(reply, dict) else {})
        except BackendError as e:
            self.failed.emit(self.call_id, self.department_id, str(e))
        except Exception as e:
            self.failed.emit(self.call_id, self.department_id, f"Unexpected error: {e}")


class ValidateWorker(QThread):
    """Restore a stored session at launch, off the UI thread.

    Two rules keep an agent signed in across restarts:

    1. RENEW BEFORE VALIDATING. The stored id token lives ~1 hour, so after an
       overnight restart it is almost always expired. Validating it first would come
       back 401 and look exactly like a rejected login — which is what used to sign
       agents out every morning. So if we hold a refresh token we mint a fresh id
       token first, then validate that.
    2. ONLY A DEFINITIVE REJECTION SIGNS OUT. "I couldn't reach the server" (no
       network yet — the widget auto-starts the moment Windows logs in, before the
       network is up), a 5xx, or a proxy error are OUR problem, not the agent's:
       those emit `unreachable`, the session is kept and retried. Only a genuine
       401/403 on a token we know is fresh — or a refresh token the backend rejects
       outright — emits `invalid`.
    """
    # config, etag, user, token, refresh_token, expires_in  (config={} on 304)
    valid = pyqtSignal(dict, str, dict, str, str, int)
    # The renewal worked (token, refresh_token, expires_in) - sent at once, whatever
    # the validation then says. A single sign-on server issues a NEW refresh token on
    # every renewal and refuses the old one: dropping it because the backend was
    # briefly unreachable (a deploy's ~90 s) would sign the agent out at the next
    # renewal (found in review, 25 Nov).
    renewed = pyqtSignal(str, str, int)
    invalid = pyqtSignal()          # credentials really are dead -> sign out
    unreachable = pyqtSignal(str)   # transient -> keep the session, retry later

    def __init__(self, base_url, token, etag, refresh_token="", parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.token = token
        self.etag = etag
        self.refresh_token = refresh_token or ""

    def run(self):
        token = self.token
        refresh_token = self.refresh_token
        expires_in = 0
        refreshed = False

        # 1. Renew first (see rule 1 above).
        if refresh_token:
            try:
                data = api_refresh(self.base_url, refresh_token)
                token = data.get("token") or token
                refresh_token = data.get("refresh_token") or refresh_token
                expires_in = _as_expires_in(data.get("expires_in"))
                refreshed = True
                self.renewed.emit(token, refresh_token, expires_in)
            except AuthError as exc:
                # The one path that legitimately signs an agent out. Log it: an
                # unexplained sign-out is impossible to support otherwise.
                print(f"[auth] SIGN-OUT: the server rejected our refresh token ({exc})")
                self.invalid.emit()
                return
            except BackendError as exc:
                # Transient: fall through and try the stored id token as-is; it may
                # still be inside its hour.
                print(f"[widget] startup refresh deferred: {exc}")

        if not token:
            print("[auth] SIGN-OUT: no token available to validate")
            self.invalid.emit()
            return

        # 2. Validate (and pick up config changes).
        try:
            resp = api_get_config(self.base_url, token, self.etag or None)
        except BackendError as exc:
            self.unreachable.emit(str(exc))
            return

        if resp.status_code in (401, 403):
            # Only definitive when the token we just used is known-fresh (or there was
            # no refresh token to try). If the refresh failed transiently, this 401 is
            # just the stale token — keep the session and retry.
            if refreshed or not self.refresh_token:
                print(f"[auth] SIGN-OUT: config returned {resp.status_code} on a "
                      f"{'freshly renewed' if refreshed else 'stored'} token")
                self.invalid.emit()
            else:
                self.unreachable.emit("could not renew the session yet")
            return
        if resp.status_code not in (200, 304):
            self.unreachable.emit(f"server error {resp.status_code}")
            return

        # Token is good -> restore the agent's profile. Best-effort: a /api/me hiccup
        # must not fail the launch (the token is still valid).
        user = {}
        try:
            user = _user_from_me(api_get_me(self.base_url, token))
        except Exception:
            pass
        if resp.status_code == 304:
            self.valid.emit({}, self.etag, user, token, refresh_token, expires_in)
        else:
            self.valid.emit(resp.json(), resp.headers.get("ETag", ""), user,
                            token, refresh_token, expires_in)


class StartCallWorker(QThread):
    """Runs AudioStreamer.connect() (WebSocket + identify + session_start, which
    includes server-side token validation) OFF the UI thread, so pressing Start
    never freezes the widget for the handshake."""
    connected = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, streamer, parent=None):
        super().__init__(parent)
        self.streamer = streamer

    def run(self):
        try:
            self.streamer.connect()
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.connected.emit()


# 9W1a (10 Dec 2026): what the dialer sends each widget, in widget.log. Bilal's 7 Dec
# lost calls could not be traced because nothing here said whether a start ever
# arrived, or what the widget did with it. Only these fields are written - never the
# customer's name (the line says whether one came, not what it is).
_DIALER_LOG_FIELDS = (("lead", "lead_id"), ("ref", "customer_reference"),
                      ("campaign", "campaign_id"), ("dept", "department"),
                      ("direction", "call_direction"), ("transfer", "is_transfer"),
                      ("reason", "reason"))


def _log_value(value) -> str:
    """One value on one log line: no line breaks, at most 40 characters, '-' if none."""
    text = " ".join(str(value).split()) if value is not None else ""
    return (text[:40] + "...") if len(text) > 40 else (text or "-")


def dialer_log_line(msg: dict) -> str:
    """The widget.log line for one dialer message as it arrives."""
    parts = [f"{label}={_log_value(msg.get(key))}" for label, key in _DIALER_LOG_FIELDS]
    parts.append("name=" + ("given" if str(msg.get("customer_name") or "").strip() else "none"))
    return f"[dialer] {_stamp()} got {_log_value(msg.get('type'))} " + " ".join(parts)


class _NotIdentified(Exception):
    """The recording server answered `identify` with something other than identified."""


class ControlConnection(QThread):
    """Persistent login-time WebSocket. It `identify`s the agent so the dialer can
    reach an IDLE widget (registers in the server's agent index) and forwards
    inbound control messages (dialer_activate / dialer_stop) to the widget. It
    does NO recording/session — that's the per-call AudioStreamer. Reconnects with
    a short backoff so the widget stays reachable across drops/server restarts.

    9W1a: it says so in widget.log when it connects, loses the connection, or cannot
    connect (the first failure, then every _STILL_FAILING_EVERY tries), and logs each
    dialer message as it arrives - before the UI thread sees it, so a widget whose
    window was busy still shows the start reached it."""
    message = pyqtSignal(dict)

    _BACKOFF_SECONDS = 3.0
    _STILL_FAILING_EVERY = 100            # ~5 minutes at the 3 s backoff

    def __init__(self, server_url, client_id, agent_id, agent_email, parent=None):
        super().__init__(parent)
        self.server_url = server_url
        self.client_id = client_id
        self.agent_id = agent_id
        self.agent_email = agent_email
        self._stop = threading.Event()
        self._ws = None
        self._fails = 0                   # failed tries since the last connection

    def _serve_once(self):
        """One connect → identify → receive-until-error pass (no reconnect)."""
        ws = _websocket.create_connection(
            self.server_url, timeout=WS_CONNECT_TIMEOUT, enable_multithread=True)
        # Let the server take its time to answer identify; a 10s read budget made a
        # busy server drop every widget out of the dialer index for a 3s backoff,
        # adding reconnect churn to the very load that caused it.
        ws.settimeout(WS_HANDSHAKE_TIMEOUT)
        self._ws = ws
        try:
            ws.send(json.dumps({
                "command": "identify",
                "client_id": self.client_id,
                "client_name": "SparkFlowWidget-control",
                "agent_email": self.agent_email,
                "agent_id": self.agent_id,
                # Reported so supervisors can see each agent's build on the dashboard
                # (the Aug-2026 server move left agents stranded on old builds with no
                # way to spot them). Rides the control connection, which is open the
                # whole shift, rather than the per-call stream.
                "app_version": APP_VERSION,
            }))
            status = json.loads(ws.recv()).get("status")
            if status != "identified":
                # A failed try in widget.log (said once, not every 3 s), then as before.
                self._note_failure(_NotIdentified(f"the server answered {_log_value(status)}"))
                return   # server didn't accept us — let run() back off + retry
            after = (f" (after {self._fails} failed tr{'y' if self._fails == 1 else 'ies'})"
                     if self._fails else "")
            self._fails = 0
            print(f"[control] {_stamp()} connected - the dialer can reach this widget{after}")
            ws.settimeout(1.0)
            while not self._stop.is_set():
                try:
                    raw = ws.recv()
                except _websocket.WebSocketTimeoutException:
                    continue                 # idle tick — re-check stop flag
                except Exception as exc:
                    if not self._stop.is_set():
                        print(f"[control] {_stamp()} connection lost ({type(exc).__name__}) - "
                              f"reconnecting; the dialer cannot reach this widget until then")
                    break                    # dropped — reconnect
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except (json.JSONDecodeError, TypeError, ValueError):
                    print(f"[control] {_stamp()} a message that is not JSON was ignored")
                    continue
                if isinstance(msg, dict):
                    if str(msg.get("type") or "").startswith("dialer_"):
                        print(dialer_log_line(msg))
                    self.message.emit(msg)
        finally:
            try:
                ws.close()
            except Exception:
                pass

    def run(self):
        while not self._stop.is_set():
            try:
                self._serve_once()
            except Exception as exc:
                self._note_failure(exc)      # connect failed — back off + retry
            if not self._stop.is_set():
                self._stop.wait(self._BACKOFF_SECONDS)

    def _note_failure(self, exc):
        """A failed try in widget.log: the first after a connection (or ever), then one
        line every _STILL_FAILING_EVERY tries - never one every 3 seconds."""
        if self._stop.is_set():
            return
        self._fails += 1
        if self._fails == 1:
            print(f"[control] {_stamp()} cannot reach the recording server "
                  f"({type(exc).__name__}: {_log_value(exc)}) - the dialer cannot start calls "
                  f"on this widget until it does; trying every {self._BACKOFF_SECONDS:g} s")
        elif self._fails % self._STILL_FAILING_EVERY == 0:
            print(f"[control] {_stamp()} still cannot reach the recording server "
                  f"({self._fails} tries)")

    def stop(self):
        self._stop.set()
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:
            pass


class ConfigRefreshWorker(QThread):
    """Re-fetch the widget config scoped to a department (dialer leg switch).
    Best-effort: on any failure we keep the current config."""
    loaded = pyqtSignal(dict, str)   # config, etag

    def __init__(self, base_url, token, department, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.token = token
        self.department = department

    def run(self):
        try:
            resp = api_get_config(self.base_url, self.token, department=self.department)
            if resp.status_code == 200:
                self.loaded.emit(resp.json(), resp.headers.get("ETag", ""))
        except Exception:
            pass   # keep existing config


# ──────────────────────────────────────────────────────────────
# Recording thread  (UNCHANGED audio capture logic)
# ──────────────────────────────────────────────────────────────
class RenderKeepAlive:
    """Hold the agent's output endpoint open with digital silence for the whole call.

    WASAPI loopback only produces samples while its render endpoint is actually
    rendering something. When the softphone plays nothing — far-end silence
    suppression, hold, the moment the customer hangs up — the loopback delivers
    NOTHING (not silence, no samples at all) and `stream.read()` simply blocks.
    Those seconds never reach the customer WAV, so it ends up SHORTER than the mic
    WAV. The post-call merge lines the two files up at sample 0 and pads the short
    one at the end, so every lost second slides the customer's speech earlier and
    the agent sounds progressively later.

    Measured on two real calls before this existed: the customer channel was 10s
    short on an 80-minute call and 51s short on an 87-minute one, with an audible
    ~3s skew by mid-call. Measured on this estate's hardware, capturing a loopback
    with nothing rendering: 15.0s elapsed -> 0.00s captured. With this running:
    12.06s elapsed -> 12.03s captured.

    Writing silence to the same endpoint keeps the Windows audio engine running so
    the loopback delivers continuously. It is inaudible (digital zero) and WASAPI
    shared mode lets it coexist with the softphone.

    Strictly best-effort: every failure path leaves recording exactly as it was —
    a silent keep-alive is an optimisation, a lost recording is an incident.
    """

    def __init__(self, pa, device_index: int, channels: int = 2, rate: int = 48000):
        # The caller's PyAudio handle, deliberately NOT one of our own. PortAudio's
        # init/terminate are reference-counted but not thread-safe, and the widget
        # already stands up two instances at once (one per RecordingThread). Adding a
        # third, concurrently, segfaulted the interpreter outright while this was being
        # built. Borrowing the capture thread's handle means no extra Pa_Initialize.
        self._pa = pa
        self.device_index = int(device_index)
        self.channels = max(1, min(int(channels), 2))
        self.rate = int(rate) if int(rate) > 0 else 48000
        self._stream = None
        self._stop_event = threading.Event()
        self._thread = None
        self.active = False

    def start(self) -> bool:
        """Open the endpoint and begin feeding silence. True if it is running."""
        if self.device_index < 0 or self._pa is None:
            return False
        try:
            self._stream = self._pa.open(
                format=AUDIO_FORMAT,
                channels=self.channels,
                rate=self.rate,
                output=True,
                output_device_index=self.device_index,
                frames_per_buffer=CHUNK,
            )
        except Exception as exc:
            print(f"[keepalive] could not open render device {self.device_index}: "
                  f"{exc} — customer channel may lose silent stretches")
            self._teardown()
            return False
        self._stop_event.clear()
        # Daemon: it holds no state worth draining, and must never keep the app alive.
        self._thread = threading.Thread(target=self._feed, name="render-keepalive",
                                        daemon=True)
        self._thread.start()
        self.active = True
        print(f"[keepalive] holding render device {self.device_index} open "
              f"({self.channels}ch @ {self.rate}Hz)")
        return True

    def _feed(self):
        """Blocking writes self-pace: write() returns as the device consumes."""
        silence = b"\x00" * (CHUNK * 2 * self.channels)
        while not self._stop_event.is_set():
            try:
                self._stream.write(silence)
            except Exception as exc:
                print(f"[keepalive] write stopped: {exc}")
                break

    def stop(self):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        self._teardown()
        self.active = False

    def _teardown(self):
        """Close our stream only. The PyAudio handle is the caller's to terminate."""
        if self._stream is not None:
            try:
                self._stream.stop_stream()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class RecordingThread(QThread):
    """Captures audio from one PyAudio device and writes it to a WAV file."""

    error_occurred = pyqtSignal(str)
    stream_ready = pyqtSignal(str, int, int)   # stream_type, channels, sample_rate

    def __init__(
        self,
        device_index: int,
        stream_type: str,
        sample_rate: int,
        channels: int,
        send_callback,
        is_loopback: bool = False,
        keepalive_device_index: int = -1,
        start_ref: float | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.device_index = device_index
        self.stream_type = stream_type
        self.sample_rate = sample_rate
        self.channels = channels
        self.send_callback = send_callback
        self.is_loopback = is_loopback
        # Render endpoint to hold open for a loopback capture (-1 = none/unknown).
        self.keepalive_device_index = int(keepalive_device_index)
        # The instant BOTH channels are supposed to begin. The merge lines the two WAVs
        # up at sample 0, so sample 0 has to mean the same moment in each — but the two
        # devices do not open together: measured 0.46-0.66s apart on this hardware, and
        # serialising PortAudio init (see _PA_LOCK) can widen it further. Whichever
        # stream opens later pads the difference so both files start at this instant.
        self.start_ref = start_ref
        self._keepalive = None
        # Observability for the gap-fill below; read by tests and printed at stop.
        self.gaps_filled = 0
        self.seconds_filled = 0.0
        self._gap_started_at = None      # seconds_filled when the current gap opened
        # Gaps that were THIS thread being held up (a busy PC), not the device. Such a
        # gap is real lost sound - Windows held only ~0.175 s of it for us - and the
        # log must not blame the headset for it (Bilal, 4 Nov 2026).
        self.held_up_seconds = 0.0       # time the loop itself was late, in total
        self.seconds_lost_held_up = 0.0  # silence inserted for those lost stretches
        self._held_up_pending = 0.0      # lateness not yet matched to a gap
        self._gap_held_up = False        # the open gap is a held-up one
        self._stop_event = threading.Event()
        self._start_ack = threading.Event()

    # Slack on top of the one chunk we are always legitimately behind by. Comfortably
    # clear of scheduling jitter, comfortably under anything audible.
    GAP_TOLERANCE_S = 0.25
    # Never insert more than this in one go. A pathological stall should leave a short
    # recording (obvious, recoverable) rather than an hour of fabricated silence.
    GAP_FILL_CAP_S = 60.0
    # How often to look for newly-available frames. A twentieth of a chunk: invisible
    # next to the 85ms a chunk takes to fill, and it keeps _stop_event responsive.
    POLL_S = 0.005
    # A loop pass that comes round later than this means the thread itself was held
    # up. Windows keeps only ~0.175 s of captured sound for us (measured 5 Nov 2026,
    # mic and loopback), so a longer hold-up loses sound - and a gap that follows it
    # is ours, not the device's.
    HELD_UP_S = 0.15

    @classmethod
    def _gap_to_fill(cls, deficit_s: float, chunk_s: float) -> float:
        """Silence needed to put this channel back on the wall clock.

        `deficit_s` is elapsed-time minus audio-delivered, evaluated only when the
        device has nothing ready for us. One chunk of slack is subtracted because in
        normal running we are always up to a chunk behind — a chunk has to fill before
        it can be read, and that is not a gap.

        A deficit has two possible causes, and only one is the device. Windows holds
        just ~0.175 s of captured sound for us: if THIS thread is held up for longer,
        the rest is discarded by Windows and can never be read - the silence filled in
        here then stands for sound that really was lost. This thread used to send each
        chunk to the server itself, so a slow network did exactly that (Bilal, 4 Nov
        2026: minutes of a client's side lost with a working headset). It no longer
        sends anything - it queues - so what is left is a PC too busy to run it, and
        the loop measures that and says so (HELD_UP_S). A device that has genuinely
        produced nothing is the other cause.
        """
        over = deficit_s - chunk_s
        if over <= cls.GAP_TOLERANCE_S:
            return 0.0
        return min(over, cls.GAP_FILL_CAP_S)

    def _emit_silence(self, seconds: float, rate: int, frame_bytes: int) -> int:
        """Send `seconds` of silence down the normal audio path. Returns frames sent.

        Deliberately routed through send_callback like real audio so it inherits
        every existing behaviour: PCI pause drops it, a dead socket spools it.

        The whole deficit goes in one go, ahead of the chunk that ends the gap - the
        missing time came BEFORE that chunk. That is instant: send_callback only
        queues (GF1), so a long fill can no longer hold this thread up while the
        device's next sound overflows. A device that stays dead is topped up a little
        on each pass, because its deficit only grows as the clock runs. Gap
        ACCOUNTING is the loop's job — a device that stays dead calls this many times
        over for what is one gap.
        """
        total = int(seconds * rate)
        full = b"\x00" * (CHUNK * frame_bytes)
        sent = 0
        while sent < total and not self._stop_event.is_set():
            n = min(CHUNK, total - sent)
            self.send_callback(
                self.stream_type, full if n == CHUNK else b"\x00" * (n * frame_bytes))
            sent += n
        self.seconds_filled += sent / float(rate)
        return sent

    def _gap_opened(self):
        """First top-up of a new gap. One log line per gap, not per top-up.

        Says which kind of gap it is: if this thread was itself held up just before,
        the sound was lost on our side (a busy PC), not by the device."""
        self.gaps_filled += 1
        self._gap_started_at = self.seconds_filled
        held, self._held_up_pending = self._held_up_pending, 0.0
        self._gap_held_up = held > 0
        if self._gap_held_up:
            print(f"[gapfill] {self.stream_type}: the widget was held up {held:.2f}s "
                  f"(busy PC) and Windows could not keep that sound - holding the "
                  f"channel on the clock with silence (gap #{self.gaps_filled}; "
                  f"the device is fine)")
        else:
            print(f"[gapfill] {self.stream_type}: device stopped producing — holding "
                  f"the channel on the clock with silence (gap #{self.gaps_filled})")

    def _gap_closed(self, reason: str = "device resumed"):
        """Device came back (or the call ended). Report what the gap cost."""
        if self._gap_started_at is None:
            return
        span = self.seconds_filled - self._gap_started_at
        self._gap_started_at = None
        if self._gap_held_up:
            self.seconds_lost_held_up += span
            self._gap_held_up = False
            if reason == "device resumed":
                reason = "capture caught up"
        print(f"[gapfill] {self.stream_type}: {reason} after {span:.2f}s of silence "
              f"(total {self.seconds_filled:.2f}s over {self.gaps_filled} gap(s))")

    @staticmethod
    def _try_open_stream(p, channels: int, rate: int, device_index: int):
        try:
            return p.open(
                format=AUDIO_FORMAT,
                channels=channels,
                rate=rate,
                input=True,
                input_device_index=device_index,
                frames_per_buffer=CHUNK,
            )
        except Exception:
            return None

    def run(self):
        p = _new_pyaudio()
        stream = None
        try:
            if self.is_loopback:
                # Hold the render endpoint open BEFORE the capture opens, so the
                # audio engine is already running when we start reading. Without
                # this a loopback yields literally nothing while the softphone is
                # quiet — see RenderKeepAlive for the measurements.
                if self.keepalive_device_index >= 0:
                    self._keepalive = RenderKeepAlive(
                        p, self.keepalive_device_index,
                        channels=max(1, min(self.channels, 2)),
                        rate=self.sample_rate if self.sample_rate > 0 else 48000)
                    if not self._keepalive.start():
                        self._keepalive = None
                else:
                    print("[keepalive] no render endpoint matched this loopback — "
                          "relying on gap-fill alone")

                # Capture the customer side at the render device's TRUE mix format.
                # Probe device-supported (channels, rate) — guessing a wrong format
                # (the old blind open) produced misaligned/garbled audio. Candidates
                # lead with the device's reported values; 16000 covers Bluetooth HFP.
                def _supported(ch, rate, _p=p, _idx=self.device_index):
                    try:
                        return bool(_p.is_format_supported(
                            rate, input_device=_idx, input_channels=ch,
                            input_format=AUDIO_FORMAT))
                    except Exception:
                        return False

                ch_candidates = list(dict.fromkeys([max(1, self.channels), 2, 1]))
                reported = self.sample_rate if self.sample_rate > 0 else 48000
                rate_candidates = list(dict.fromkeys([reported, 48000, 44100, 16000]))
                chosen = _pick_stream_format(_supported, ch_candidates, rate_candidates)

                if chosen is not None:
                    actual_channels, actual_rate = chosen
                else:
                    # Nothing reported supported — fall back to the device's values
                    # so we still record (better degraded than nothing).
                    actual_channels = max(1, self.channels)
                    actual_rate = reported
                stream = p.open(
                    format=AUDIO_FORMAT,
                    channels=actual_channels,
                    rate=actual_rate,
                    input=True,
                    input_device_index=self.device_index,
                    frames_per_buffer=CHUNK,
                )
            else:
                candidate_channels = list(dict.fromkeys([
                    max(1, min(self.channels, 2)),
                    1,
                    2,
                ]))
                reported_rate = self.sample_rate if self.sample_rate > 0 else 48000
                candidate_rates = list(dict.fromkeys([
                    reported_rate,
                    48000,
                    44100,
                ]))

                actual_channels = None
                actual_rate = None

                for ch in candidate_channels:
                    for rate in candidate_rates:
                        stream = self._try_open_stream(
                            p, ch, rate, self.device_index)
                        if stream is not None:
                            actual_channels = ch
                            actual_rate = rate
                            break
                    if stream is not None:
                        break

                if stream is None:
                    self.error_occurred.emit(
                        "Microphone: could not open audio stream with any format combination."
                    )
                    return

            # The device begins capturing the moment it is opened, so this is the real
            # time that this channel's sample 0 corresponds to.
            stream_opened_at = _now()
            self.stream_ready.emit(
                self.stream_type, actual_channels, actual_rate)
            if not self._start_ack.wait(timeout=10):
                self.error_occurred.emit(
                    f"Timeout waiting for server to acknowledge {self.stream_type} stream."
                )
                return

            # Gap-fill bookkeeping. The channel's WAV length must track WALL CLOCK,
            # not "bytes the device happened to hand us" — the merge aligns the two
            # channels by sample index, so a channel that silently loses time drags
            # everything after it out of sync with the other one.
            frame_bytes = 2 * actual_channels
            chunk_seconds = CHUNK / float(actual_rate)
            delivered_frames = 0

            # Put sample 0 of this channel at the shared start instant. Done here,
            # before a single frame is sent, because the padding has to come in FRONT
            # of the audio — and before the loop, which would otherwise drain the
            # backlog the device buffered while we waited for the server's ack.
            t_zero = _now()
            if self.start_ref is not None:
                lead = stream_opened_at - self.start_ref
                if lead > self.GAP_TOLERANCE_S:
                    print(f"[align] {self.stream_type}: stream opened {lead:.2f}s after "
                          f"the other channel — padding the difference so both files "
                          f"start together")
                    delivered_frames += self._emit_silence(
                        lead, actual_rate, frame_bytes)
                t_zero = self.start_ref

            # POLL rather than block. A blocking read() on a starved loopback never
            # returns — it does not time out and it does not return short — so the
            # thread would sit in it for the rest of the call: no gap could be
            # detected (nothing resumes to detect it with) and _stop_event would go
            # unseen, leaving the thread alive past the end of the call. Polling
            # get_read_available() keeps the loop alive through a dead device, which
            # is the case that actually happens: the far end hangs up, the softphone
            # stops rendering, and the loopback is finished for good.
            can_poll = True
            try:
                stream.get_read_available()
            except Exception:
                can_poll = False
                print(f"[gapfill] {self.stream_type}: device cannot report available "
                      f"frames — falling back to blocking reads, no gap detection")

            last_pass = None
            while not self._stop_event.is_set():
                try:
                    if not can_poll:
                        data = stream.read(CHUNK, exception_on_overflow=False)
                        delivered_frames += len(data) // frame_bytes
                        self.send_callback(self.stream_type, data)
                        continue

                    # Was this thread itself held up since the last pass? Then any gap
                    # found next is sound lost on our side, not a silent device.
                    now = _now()
                    if last_pass is not None and now - last_pass > self.HELD_UP_S:
                        self.held_up_seconds += now - last_pass
                        self._held_up_pending += now - last_pass
                    last_pass = now

                    if stream.get_read_available() >= CHUNK:
                        data = stream.read(CHUNK, exception_on_overflow=False)
                        delivered_frames += len(data) // frame_bytes
                        self.send_callback(self.stream_type, data)
                        self._gap_closed()
                        continue

                    # Nothing ready. Either the chunk is still filling (normal) or the
                    # device has stopped producing (the bug) — the clock tells us which.
                    deficit = ((_now() - t_zero)
                               - (delivered_frames / float(actual_rate)))
                    fill = self._gap_to_fill(deficit, chunk_seconds)
                    if fill > 0:
                        if self._gap_started_at is None:
                            self._gap_opened()
                        delivered_frames += self._emit_silence(
                            fill, actual_rate, frame_bytes)
                    else:
                        # On the clock: a hold-up just now cost nothing.
                        self._held_up_pending = 0.0
                        time.sleep(self.POLL_S)
                except OSError as exc:
                    self.error_occurred.emit(f"Stream read error: {exc}")
                    break

        except Exception as exc:
            self.error_occurred.emit(str(exc))
        finally:
            # A gap still open at the end is the common one: the customer hung up, the
            # softphone stopped rendering, and the loopback never came back.
            self._gap_closed("call ended")
            if self.gaps_filled:
                print(f"[gapfill] {self.stream_type}: {self.seconds_filled:.2f}s of "
                      f"silence inserted across {self.gaps_filled} gap(s) this call")
            if self.seconds_lost_held_up > 0:
                print(f"[gapfill] {self.stream_type}: {self.seconds_lost_held_up:.2f}s of "
                      f"that was the widget held up by a busy PC, not the device")
            if self._keepalive is not None:
                try:
                    self._keepalive.stop()
                except Exception:
                    pass
                self._keepalive = None
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            _end_pyaudio(p)

    def stop(self):
        self._stop_event.set()


# ──────────────────────────────────────────────────────────────
# Audio streamer (WebSocket client)
# ──────────────────────────────────────────────────────────────
try:
    import websocket as _websocket  # websocket-client package
except ImportError:
    sys.exit(
        "websocket-client is not installed.\n"
        "Install it with:  pip install websocket-client"
    )


# ──────────────────────────────────────────────────────────────
# Auto-update
# ──────────────────────────────────────────────────────────────
def _version_tuple(v: str) -> tuple:
    """'2.4.10' -> (2, 4, 10) for correct ordering (10 > 9, unlike string compare).
    Unparseable pieces sort as 0 rather than blowing up."""
    parts = []
    for chunk in str(v or "").strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """True only when `latest` is strictly newer, comparing numerically and padding
    so '2.5' > '2.4.9' and '2.4' == '2.4.0'."""
    if not latest:
        return False
    a, b = _version_tuple(latest), _version_tuple(current)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def _url_origin(url: str):
    """(scheme, host, port) for a URL, or None if it isn't plain http(s)."""
    try:
        p = urlparse((url or "").strip())
    except Exception:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return (p.scheme, p.hostname.lower(), p.port or (443 if p.scheme == "https" else 80))


# Hosts we accept a release from over HTTPS, in addition to the backend's own host.
# Releases are published to GitHub, and GitHub redirects asset downloads to its CDN.
# HTTPS is what makes these safe: the host is authenticated and the bytes can't be
# tampered with in flight, so a spoofed /api/version can't redirect us to an attacker.
TRUSTED_UPDATE_HOSTS = ("github.com", "githubusercontent.com")


def _host_is_trusted(host: str, api_base: str = "") -> bool:
    host = (host or "").lower()
    if api_base:
        base = _url_origin(api_base)
        if base is not None and host == base[1]:
            return True          # our own backend, http or https
    return any(host == h or host.endswith("." + h) for h in TRUSTED_UPDATE_HOSTS)


def is_safe_installer_url(url: str, api_base: str = "") -> bool:
    """Gate on what we're about to DOWNLOAD AND EXECUTE.

    /api/version is plaintext today, so its JSON must not be able to point us at an
    arbitrary binary. Accepted sources are only:
      * the backend's own host (any scheme — the LAN deployment is http), or
      * an HTTPS release host we trust (GitHub, where releases are published).
    Plain http anywhere else is refused: without TLS we cannot tell the real host from
    someone impersonating it.
    """
    origin = _url_origin(url)
    if origin is None:
        return False
    scheme, host, _port = origin
    path = (url or "").split("?", 1)[0].split("#", 1)[0]
    if not path.lower().endswith(".exe"):
        return False
    if not _host_is_trusted(host, api_base):
        return False
    # Off-backend downloads must be TLS; only our own host may be reached over http.
    base = _url_origin(api_base) if api_base else None
    if scheme != "https" and not (base is not None and host == base[1]):
        return False
    return True


def safe_installer_filename(version: str) -> str:
    """Build the temp filename from a SANITISED version. The version string comes from
    the network, and interpolating it raw would let '../..' escape the temp directory."""
    clean = "".join(ch for ch in str(version or "") if ch.isalnum() or ch in "._-")[:32]
    return f"SparkFlowSetup-{clean or 'update'}.exe"


def api_get_version(base_url: str) -> dict:
    """GET /api/version -> {version, windows_url, mac_url}. Public (no auth)."""
    try:
        r = requests.get(f"{base_url.rstrip('/')}/api/version", timeout=10)
    except requests.RequestException as exc:
        raise BackendError(f"version check unreachable: {exc}")
    if r.status_code != 200:
        raise BackendError(f"version check failed ({r.status_code})")
    return r.json() or {}


class UpdateCheckWorker(QThread):
    """Ask the backend for the current release and, if it's newer than us, download
    the installer to a temp file. Entirely best-effort: any failure just means no
    update this time — it must never interrupt an agent."""
    update_ready = pyqtSignal(str, str)   # installer_path, version
    no_update = pyqtSignal()

    MAX_BYTES = 300 * 1024 * 1024        # sanity cap on the download

    def __init__(self, base_url: str, current_version: str, parent=None):
        super().__init__(parent)
        self.base_url = base_url
        self.current_version = current_version

    def run(self):
        try:
            info = api_get_version(self.base_url)
            latest = str(info.get("version") or "")
            url = str(info.get("windows_url") or "")
            if not is_newer_version(latest, self.current_version):
                self.no_update.emit()
                return
            if not is_safe_installer_url(url, self.base_url):
                print(f"[update] {latest} available but the download URL is not trusted: {url!r}")
                self.no_update.emit()
                return
            print(f"[update] {self.current_version} -> {latest}; downloading installer")
            dest = Path(tempfile.gettempdir()) / safe_installer_filename(latest)
            # Redirects are followed (GitHub bounces release assets to its CDN) but the
            # host we ACTUALLY downloaded from is re-checked below — a redirect must not
            # be able to smuggle us off a trusted host onto an attacker's.
            with requests.get(url, stream=True, timeout=60) as r:
                if r.status_code != 200:
                    raise BackendError(f"download failed ({r.status_code})")
                final = _url_origin(str(r.url))
                if final is None or not _host_is_trusted(final[1], self.base_url):
                    raise BackendError(f"download redirected to an untrusted host: {r.url}")
                written = 0
                with open(dest, "wb") as fh:
                    for chunk in r.iter_content(chunk_size=262144):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if written > self.MAX_BYTES:
                            raise BackendError("installer larger than expected — aborting")
                        fh.write(chunk)
            # A truncated download or an HTML error page would brick the update, so
            # only accept something that really is a Windows executable.
            with open(dest, "rb") as fh:
                if fh.read(2) != b"MZ":
                    raise BackendError("downloaded file is not a Windows installer")
            print(f"[update] installer ready at {dest} ({written} bytes)")
            self.update_ready.emit(str(dest), latest)
        except Exception as exc:  # noqa: BLE001 — never let an update check surface
            print(f"[update] check skipped: {exc}")
            self.no_update.emit()


# Most the update helper waits for the widget's own processes to be gone (2.9.64).
UPDATE_WAIT_SECONDS = 60


def update_log_path() -> Path:
    """The installer's own log (Inno /LOG), beside widget.log: a failed update says why."""
    return log_path().with_name("update-install.log")


def _bat(text) -> str:
    """Text for a .cmd file: cmd expands %...% even inside quotes."""
    return str(text).replace("%", "%%")


def wait_for_exit_line(folder: str, seconds: int) -> str:
    """One .cmd line that waits until no process started from `folder` is running.

    2.9.64 (Bilal, 30 Oct): a fixed ~3s was not enough. Since 2.9.59 the widget
    has a Qt WebEngine process beside it (QtWebEngineProcess.exe), and the widget
    or that process could still hold its files when the installer started to
    replace them - [InstallDelete] _internal - so the install failed and nothing
    said so. This waits for whatever runs from the widget's OWN folder (any other
    copy, another user's included, is not this install's) for `seconds` at most,
    then goes on. If PowerShell cannot run, the line does nothing and the installer
    waits as well (installer.iss PrepareToInstall).
    """
    # A process is named by the path it was started with: the folder in full,
    # and by its 8.3 name too when Windows gives it one.
    forms = [folder.rstrip("\\/")]
    short = _short_path(folder)
    if short and short.rstrip("\\/").lower() != forms[0].lower():
        forms.append(short.rstrip("\\/"))
    lits = ",".join("'" + f.replace("'", "''") + "\\'" for f in forms)
    ps = (f"$d=@({lits}); $t=(Get-Date).AddSeconds({int(seconds)}); "
          "while ((Get-Date) -lt $t -and (Get-Process -ErrorAction SilentlyContinue | Where-Object "
          "{ try { $p = $_.Path; $p -and ($d | Where-Object { $p.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) }) } "
          "catch { $false } })) { Start-Sleep -Milliseconds 250 }")
    return f'powershell -NoProfile -NonInteractive -Command "{_bat(ps)}" >nul 2>&1\r\n'


def _short_path(path: str) -> str:
    """The folder's 8.3 name ("" when Windows gives none, or off Windows)."""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 1024)
        return buf.value if 0 < n < 1024 else ""
    except Exception:
        return ""


def build_updater_script(installer: str, exe: str, minimized: bool, log: str | None = None) -> str:
    """The batch a detached cmd runs after we quit.

    A running exe can't overwrite itself, so the sequence has to happen from
    outside the process: wait for us to exit, run the installer silently, relaunch.
    The install is per-user (Inno PrivilegesRequired=lowest), so there's no UAC
    prompt. Finally it deletes the installer and itself.

    Waiting for us to exit means for our processes to be gone, not a fixed time
    (wait_for_exit_line, 2.9.64). `log`: where the installer writes its log.
    """
    args = " --minimized" if minimized else ""
    exe_name = os.path.basename(exe) or "SparkFlow.exe"
    # The folder as Windows names running programs: in full, never 8.3-short
    # (C:\Users\FASEEH~1.IQB\... is the same folder, but no process path starts with it).
    folder = os.path.dirname(os.path.realpath(exe)) if os.path.dirname(exe) else ""
    log_arg = f' /LOG="{_bat(log)}"' if log else ""
    return (
        "@echo off\r\n"
        "ping 127.0.0.1 -n 4 >nul\r\n"                     # ~3s: let the widget exit
        + (wait_for_exit_line(folder, UPDATE_WAIT_SECONDS) if folder else "") +
        f'"{installer}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS{log_arg}\r\n'
        # Let the installer settle and antivirus finish scanning the new exe before
        # launching it — starting too eagerly is how the relaunch gets swallowed.
        "ping 127.0.0.1 -n 4 >nul\r\n"
        f'start "" "{exe}"{args}\r\n'
        # Verify it actually came up; AV can silently block the first attempt.
        "ping 127.0.0.1 -n 8 >nul\r\n"
        f'tasklist /FI "IMAGENAME eq {exe_name}" 2>nul | find /I "{exe_name}" >nul\r\n'
        f'if errorlevel 1 start "" "{exe}"{args}\r\n'
        f'del "{installer}" >nul 2>&1\r\n'
        'del "%~f0" >nul 2>&1\r\n'
    )


# Installs of one version per day. Two, as before - but for that DAY, not for good
# (2.9.64, Bilal, 30 Oct): a failure blocked a version for ever, so agents stayed
# on 2.9.59-2.9.62 with nothing to say why.
UPDATE_TRIES_PER_DAY = 2


def update_tries_today(attempts: dict, version: str, today: str) -> int:
    """How often `version` has been tried on `today` ("YYYY-MM-DD").

    A try is kept as {"tries": n, "day": "YYYY-MM-DD"}. The old count (a bare
    number, no day) is from before 2.9.64 and counts as another day's, so a widget
    blocked by it tries again."""
    rec = (attempts or {}).get(version)
    if isinstance(rec, dict) and rec.get("day") == today:
        try:
            return max(0, int(rec.get("tries", 0)))
        except (TypeError, ValueError):
            return 0
    return 0


def update_outcome(attempts: dict, current: str, log: Path) -> str | None:
    """What the last update came to, for widget.log - None when there is none.

    The try is recorded before the widget quits to install, so on the next start
    either this IS that version (it worked), or it is not (it failed, and the
    installer's log says why)."""
    if not attempts:
        return None
    version = next(iter(attempts))
    if version == current:
        return f"[update] now on {current} - the update installed"
    if not is_newer_version(version, current):
        return None
    rec = attempts[version]
    when = rec.get("day") if isinstance(rec, dict) else "before 2.9.64"
    msg = f"[update] {version} did not install (last tried {when}); still on {current}"
    try:
        lines = [ln.strip() for ln in Path(log).read_text(encoding="utf-8", errors="replace").splitlines()
                 if ln.strip()]
    except OSError:
        return msg + f" - no installer log at {log}"
    key = [ln for ln in lines if any(w in ln.lower() for w in ("error", "exception", "failed", "abort",
                                                               "denied", "in use", "waited"))]
    shown = (key or lines)[-5:]
    return msg + f". The installer's log ({log}) ends:\n" + "\n".join("    " + ln for ln in shown)


def _spool_dir() -> Path:
    """Where interrupted-call audio is buffered. Per-user app data (survives a reboot,
    unlike %TEMP% cleaners); falls back to the temp dir if that isn't writable."""
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    d = Path(base) / "Spark Flow" / "spool"
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        d = Path(tempfile.gettempdir()) / "SparkFlowSpool"
        d.mkdir(parents=True, exist_ok=True)
        return d


def purge_old_spools(max_age_days: int = 7) -> int:
    """Delete spool files we could never deliver, once they're older than
    `max_age_days`. Undelivered call audio is kept for a while so it isn't silently
    lost, but it is PII, so retention is bounded. Returns how many were removed."""
    removed = 0
    try:
        cutoff = time.time() - max_age_days * 86400
        for f in _spool_dir().glob("*.spool"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            except OSError:
                pass
    except Exception:
        pass
    return removed


class AudioStreamer:
    """Manages a single WebSocket connection to the recording server.

    Survives a mid-call disconnect. If the socket dies while recording, audio is
    spooled to a local file instead of being thrown away, a background thread
    reconnects and RESUMES the same server-side session, the spool is replayed in
    order, and only then does live streaming continue. Net effect: the stored
    recording has no gap, and the local copy is deleted as soon as it is delivered.
    """

    _CONNECT_TIMEOUT = WS_CONNECT_TIMEOUT
    _HANDSHAKE_TIMEOUT = WS_HANDSHAKE_TIMEOUT
    # Reconnect backoff (seconds) — quick at first, then easy on a struggling network.
    _RECONNECT_BACKOFF = (1, 2, 4, 8, 15, 30)
    # Give up resuming once this long has passed with NO audio reaching the server.
    # Must stay UNDER the server's resume grace window (RESUME_GRACE_SECONDS there,
    # 180 s), or we'd reconnect to a finalized session. Counted from the last audio
    # delivered, not the first stall: a slow line that is still delivering keeps a
    # live session on the server, and on 19-20 Nov 2026 counting from the first stall
    # gave up on calls the server was still accepting - ref 437311 resumed twice,
    # then the widget dropped the remaining 2 h 15 min (1.5 of 138 min recorded).
    _RESUME_DEADLINE_SECS = 150

    def __init__(
        self,
        server_url: str,
        client_id: str,
        session_id: str,
        agent_id: str,
        customer_name: str,
        customer_id: str,
        reference_id: str,
        token: str = "",
        agent_email: str = "",
        department: str = "",
        dialer_metadata: dict | None = None,
        register_for_dialer: bool = True,
        token_provider=None,
    ):
        # When False, the identify message omits agent_email/agent_id so this
        # connection does NOT register in the server's dialer index. The per-call
        # recording connection uses False so it won't clobber the persistent
        # ControlConnection's registration.
        self.register_for_dialer = register_for_dialer
        self.department = department  # call-leg department key (scopes the checklist)
        # Dialer call metadata (lead id, campaign, direction, transfer flag) for a
        # dialer-originated call; the server stores it on the session. None = manual.
        self.dialer_metadata = dialer_metadata
        self.server_url = server_url
        self.client_id = client_id
        self.session_id = session_id
        self.agent_id = agent_id
        self.agent_email = agent_email
        self.customer_name = customer_name
        self.customer_id = customer_id
        self.reference_id = reference_id
        self.token = token  # Phase 4: server validates this at session_start
        # Optional callable returning the CURRENT id token. The one above is a snapshot
        # from call start; on a long call it will have expired (~1h) by the time a
        # resume needs it, and the server would refuse. Set by MainWindow.
        self.token_provider = token_provider
        self._ws = None
        # Whether the server runs the live transcription/compliance pipeline for
        # this session (from the session_started ack). Default True = behave as
        # before (show compliance summary) for older servers that don't send it.
        self.live_pipeline = True
        # The call's row in the database (the same ack), which the widget's
        # "which department was this call for?" answer names (MD2). None from an
        # older server, or when the server could not reach its database.
        self.db_session_id = None
        self._lock = threading.Lock()
        self._receiver_stop = threading.Event()
        self._receiver_thread: threading.Thread | None = None
        # PCI pause: when set, send_audio drops chunks so nothing is recorded
        # during card capture. A STATE (not a toggle) so the manual button and a
        # future dialer pause/resume trigger can both drive it without fighting.
        self._pause_event = threading.Event()
        # Phase 3: set by MainWindow to receive inbound server messages.
        self.on_message = None

        # ── Interrupted-call buffering ──────────────────────────────────────
        # Set while the socket is down: send_audio spools to disk instead of
        # dropping chunks, and a reconnect thread works on resuming the session.
        self._degraded = threading.Event()
        self._closing = threading.Event()
        self._spool_path: Path | None = None
        self._spool_w = None            # append handle
        self._spool_r = None            # read handle (opened when draining)
        self._spool_lock = threading.Lock()   # guards the spool handles only
        self._reconnect_thread: threading.Thread | None = None
        # Streams we've started, so a resumed connection can be closed down
        # properly (stop per stream, then session_end) if the call already ended.
        self._started_streams: list = []
        # 'start' frames that never reached the server because the socket was already
        # down; replayed immediately after a resume so the streams exist again.
        self._deferred_starts: list = []
        self._final_stop = threading.Event()  # user ended the call while degraded
        # Set once we stop trying to resume. Audio after this point can never reach
        # the server, so it is dropped rather than spooled forever.
        self._gave_up = threading.Event()
        # close() ran while we were offline and could not close then. Whoever ends
        # the outage - a finished resume, or giving up - must close the connection,
        # or it stays open on the server for the rest of the shift (19 Nov 2026:
        # 1,611 widget connections and 337 calls open at 16:00, ~110 / ~30 normally).
        self._close_requested = threading.Event()
        # When audio last reached the server during an outage (or when the outage
        # began). The resume deadline counts from here, not from the first stall.
        self._clock = time.monotonic          # a test replaces it
        self._last_progress = 0.0
        # Only set once the server has accepted session_start. Until then there is
        # no session to resume, so a failure must surface to connect() as an error
        # rather than kicking off a pointless reconnect loop.
        self._session_live = threading.Event()

        # ── The send queue (GF1, Bilal 4 Nov 2026) ─────────────────────────
        # Once the session is live, nothing is sent by the thread that hands it
        # over: audio and control frames go into one ordered queue and a single
        # sender thread delivers them. A capture thread that waited on a slow send
        # lost the sound Windows could not hold for it (~0.175 s) - see send_queue.
        # None until connect() succeeds, so a streamer that never connected (the
        # unit tests) still delivers synchronously, exactly as before.
        self._sendq: SendQueue | None = None
        self._sender_thread: threading.Thread | None = None
        self._close_queued = False
        self._stream_rates: dict = {}        # stream_type -> PCM bytes per second, as SENT
        # DS1 (Bilal, 14 Nov 2026): each stream's 16 kHz mono conversion, or None for
        # a stream sent as captured - see downsample.py.
        self._downsamplers: dict = {}        # stream_type -> StreamDownsampler | None
        self._backlog_next_report = self._BACKLOG_FIRST_S
        self._backlog_episode_peak = 0.0
        self._backlog_call_peak = 0.0

    def set_paused(self, paused: bool):
        """Set the pause state (idempotent). Paused = audio chunks dropped."""
        if paused:
            self._pause_event.set()
        else:
            self._pause_event.clear()

    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def connect(self):
        """Open WebSocket, identify the client, and start a session."""
        self._ws = _websocket.create_connection(
            self.server_url, timeout=self._CONNECT_TIMEOUT, enable_multithread=True
        )
        # The connect timeout also governs every later read on this socket, and the
        # two handshake replies below wait on the server, not on the network.
        self._ws.settimeout(self._HANDSHAKE_TIMEOUT)

        identify_msg = {
            "command":     "identify",
            "client_id":   self.client_id,
            "client_name": "SparkFlowWidget",
        }
        # Only register this connection for dialer targeting when asked. The
        # persistent ControlConnection registers; the per-call recording
        # connection does NOT (so it can't clobber that registration).
        if self.register_for_dialer:
            identify_msg["agent_email"] = self.agent_email
            identify_msg["agent_id"] = self.agent_id
        self._send_json(identify_msg)
        resp = json.loads(self._ws.recv())
        if resp.get("status") != "identified":
            raise RuntimeError(f"Server identification failed: {resp}")

        session_payload = {
            "command":       "session_start",
            "client_id":     self.client_id,
            "session_id":    self.session_id,
            "agent_id":      self.agent_id,
            "customer_name": self.customer_name,
            "customer_id":   self.customer_id,
            "reference_id":  self.reference_id,
            "token":         self.token,
            "timestamp":     datetime.datetime.now().isoformat(),
        }
        # Scope the server-side compliance checklist to this call's department
        # (omitted -> server uses the agent's home department / company-wide).
        if self.department:
            session_payload["department"] = self.department
        # Forward dialer call metadata so the server can label the stored session
        # (omitted for manual calls -> backward compatible).
        if self.dialer_metadata:
            session_payload["dialer_metadata"] = self.dialer_metadata
        self._send_json(session_payload)
        resp = json.loads(self._ws.recv())
        if resp.get("status") != "session_started":
            raise RuntimeError(f"Server session_start failed: {resp}")
        self.live_pipeline = bool(resp.get("live_pipeline", True))
        self.db_session_id = resp.get("db_session_id") or None
        # From here on a socket failure is recoverable: the server holds the session
        # open for a grace period, so we buffer locally and resume.
        self._session_live.set()

        self._receiver_stop.clear()
        self._receiver_thread = threading.Thread(
            target=self._receiver_loop, args=(self._ws,),
            daemon=True, name="ws-receiver"
        )
        self._receiver_thread.start()
        self._start_sender()

    # ── the send queue ─────────────────────────────────────────────────────
    # A backlog is reported when this much audio is waiting, then again at each
    # doubling, and "caught up" once it is back under _BACKLOG_CLEAR_S.
    _BACKLOG_FIRST_S = 2.0
    _BACKLOG_CLEAR_S = 0.5

    def _start_sender(self) -> None:
        """Start the one thread that sends this call's frames, in order."""
        if self._sender_thread is not None:
            return
        self._sendq = SendQueue(_spool_dir() / f"{self.session_id}.queue.spool")
        self._sender_thread = threading.Thread(
            target=self._sender_loop, daemon=True, name="ws-sender")
        self._sender_thread.start()

    def _queueing(self) -> bool:
        """True when frames go through the send queue (a live, connected call)."""
        t = self._sender_thread
        return self._sendq is not None and t is not None and t.is_alive()

    def _queue_control(self, op: dict) -> None:
        self._sendq.put(_Q_CONTROL, json.dumps(op).encode("utf-8"))

    def _sender_loop(self) -> None:
        """Deliver queued frames in order until the queued close has run.

        This thread may sit in a slow socket send for seconds at a time - that is
        the point: nothing that captures sound ever waits here."""
        q = self._sendq
        while True:
            try:
                item = q.get(timeout=1.0)
            except Exception as exc:  # noqa: BLE001 - this thread must never die:
                # frames still queued would never be sent, and new ones would go
                # out the old, capture-blocking way.
                print(f"[send] queue read failed: {type(exc).__name__}: {exc}")
                time.sleep(0.1)
                continue
            if item is None:
                if self._closing.is_set():
                    return                  # closed directly (no queued close)
                continue
            kind, payload = item
            try:
                if kind == _Q_AUDIO:
                    self._deliver(payload)
                else:
                    op = json.loads(payload)
                    what = op.get("op")
                    if what == "json":
                        self._send_json(op["data"])
                    elif what == "status":
                        # Informational only: never worth a "deferred" line or a
                        # reconnect of its own.
                        if not (self._degraded.is_set() or self._gave_up.is_set()
                                or self._closing.is_set()):
                            try:
                                with self._lock:
                                    self._ws.send(json.dumps(op["data"]))
                            except Exception:
                                pass
                    elif what == "end_session":
                        self._end_session_now()
                    elif what == "close":
                        self._close_now()
                        return
            except Exception as exc:  # noqa: BLE001 - one bad frame must not stop the rest
                print(f"[send] frame not sent: {type(exc).__name__}: {exc}")
            finally:
                q.task_done()
            try:
                self._watch_backlog()
            except Exception as exc:  # noqa: BLE001 - a report must never stop sending
                print(f"[send] backlog report failed: {type(exc).__name__}: {exc}")

    def _backlog_seconds(self) -> float:
        rate = sum(self._stream_rates.values())
        q = self._sendq
        if q is None or rate <= 0:
            return 0.0
        return max(0.0, q.audio_bytes / float(rate))

    def _watch_backlog(self) -> None:
        """Say in the log - and tell the server - when audio is waiting to be sent.

        A slow connection used to show up only as silence in the recording. Now it
        shows up as audio arriving late, and this is where that is made visible."""
        secs = self._backlog_seconds()
        self._backlog_episode_peak = max(self._backlog_episode_peak, secs)
        self._backlog_call_peak = max(self._backlog_call_peak, secs)
        if secs >= self._backlog_next_report:
            print(f"[send] the connection to the server is slow: {secs:.1f}s of audio "
                  f"waiting to be sent - it is kept and sent in order")
            self._report_link("slow", secs)
            while self._backlog_next_report <= secs:
                self._backlog_next_report *= 2
        elif (self._backlog_next_report > self._BACKLOG_FIRST_S
              and secs < self._BACKLOG_CLEAR_S
              # While the link is down the queue empties into the local spool, not
              # to the server, so it is not "caught up". Ahsan's widget.log for ref
              # 437311 (20 Nov) said "caught up - the backlog peaked at 55.8s,
              # nothing was lost" seconds before it gave up and lost the call.
              and not self._degraded.is_set() and not self._gave_up.is_set()):
            print(f"[send] caught up - the backlog peaked at "
                  f"{self._backlog_episode_peak:.1f}s")
            self._report_link("ok", secs)
            self._backlog_next_report = self._BACKLOG_FIRST_S
            self._backlog_episode_peak = 0.0

    def _report_link(self, state: str, secs: float) -> None:
        """Tell the server how far behind this widget's audio is (old servers ignore
        an unknown command). Sent ahead of the backlog, or it would arrive late."""
        if self._sendq is None:
            return
        self._sendq.put_urgent(_Q_CONTROL, json.dumps({"op": "status", "data": {
            "command": "link_status",
            "client_id": self.client_id,
            "session_id": self.session_id,
            "state": state,
            "backlog_seconds": round(secs, 1),
            "peak_seconds": round(self._backlog_episode_peak, 1),
        }}).encode("utf-8"))

    def flush(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds for everything queued to be sent (used when
        the widget quits mid-call, so stop/session_end still go out). True if done."""
        if not self._queueing():
            return True
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if self._sendq.empty() and self._sendq.idle():
                return True
            time.sleep(0.02)
        return self._sendq.empty() and self._sendq.idle()

    def _receiver_loop(self, ws=None):
        """Drain inbound frames: keep pings answered AND dispatch JSON messages.

        websocket-client auto-sends a pong when recv() reads a ping frame.
        We use a 1 s timeout so _receiver_stop is checked promptly, parse JSON
        messages, and forward dict payloads to on_message (set by MainWindow).
        Non-JSON frames (pongs etc.) are ignored.

        `ws` is bound for the life of this thread. After a resume there is briefly an
        old thread still unwinding on the previous socket; binding it here lets that
        thread recognise it is stale and stay quiet instead of reporting the NEW,
        healthy connection as broken.
        """
        ws = ws if ws is not None else self._ws
        try:
            # NOT a poll interval: this is the whole socket's timeout, sends included
            # (see WS_STREAM_TIMEOUT). The loop doesn't need a short tick to shut down —
            # close() closes the socket, which makes a blocked recv raise at once.
            ws.settimeout(WS_STREAM_TIMEOUT)
        except Exception:
            pass
        print(f"[recv] {_stamp()} receiver loop started")
        while not self._receiver_stop.is_set():
            try:
                raw = ws.recv()
            except _websocket.WebSocketTimeoutException:
                continue                      # idle tick – re-check stop flag
            except Exception as exc:
                print(f"[recv] loop EXIT on {type(exc).__name__}: {exc}")
                # A dead socket usually shows up here first (the server closed it,
                # or the link died). If the call is still running ON THIS socket,
                # start buffering rather than waiting for the next chunk to fail.
                # `ws is self._ws` keeps a stale post-resume thread from wrongly
                # declaring the new connection dead.
                if (self._session_live.is_set() and not self._receiver_stop.is_set()
                        and not self._closing.is_set() and ws is self._ws):
                    self._enter_degraded(f"receiver: {type(exc).__name__}")
                break                         # socket closed / error – exit
            if not raw:
                continue
            print(f"[recv] {_stamp()} {str(raw)[:90]}")
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue                      # not JSON – ignore
            if self.on_message and isinstance(msg, dict):
                try:
                    self.on_message(msg)
                except Exception:
                    pass
        print("[recv] receiver loop ended")

    def start_stream(self, stream_type: str, channels: int, sample_rate: int):
        """Open one stream on the server. `channels` / `sample_rate` are the device's
        captured format; the server is told the format it will actually RECEIVE.

        DS1 (Bilal, 14 Nov 2026): a stream the widget can make smaller is sent as
        16 kHz mono - what the server turned it into anyway - so a slow office line
        carries a sixth of the sound it used to (downsample.py). The server writes
        each stream's WAV in the format its `start` names, so this is the one place
        the two sides must agree, and they do on every server version."""
        if stream_type not in self._started_streams:
            self._started_streams.append(stream_type)
        conv = downsample.for_stream(channels, sample_rate)
        self._downsamplers[stream_type] = conv
        if conv is not None:
            # Its own tag: "[send]" lines mean a slow link, and a healthy call has none.
            print(f"[audio] {stream_type}: captured {channels}ch @ {sample_rate} Hz, "
                  f"sent as {conv.out_channels}ch @ {conv.out_rate} Hz")
            channels, sample_rate = conv.out_channels, conv.out_rate
        try:
            self._stream_rates[stream_type] = 2 * int(channels) * int(sample_rate)
        except (TypeError, ValueError):
            pass
        data = {
            "command":     "start",
            "client_id":  self.client_id,
            "stream_type": stream_type,
            "channels":    channels,
            "sample_rate": sample_rate,
        }
        if self._queueing():
            self._queue_control({"op": "json", "data": data})
        else:
            self._send_json(data)

    def send_audio(self, stream_type: str, audio_data: bytes):
        """Hand over a raw PCM chunk with the binary framing the server expects.

        On a live call this only queues it - it never waits on the network, because
        the capture thread calling it would lose the sound Windows cannot hold for
        it (GF1). The sender thread delivers it in order. If the socket is down the
        chunk is written to the local spool instead of being discarded, and a
        reconnect is kicked off; the spool is replayed once the session resumes.
        Only if no audio at all reaches the server for _RESUME_DEADLINE_SECS does the
        rest of the call go unrecorded - and what was spooled is kept on the PC.
        """
        # PCI pause: drop the chunk while paused so card audio is never sent or
        # written. Both mic and speaker flow through here, so both pause together.
        # Decided HERE, when the sound is captured - not when it is sent - so audio
        # queued behind a slow connection is never caught by a pause that came
        # after it, and audio captured during a pause never enters the queue.
        if self._pause_event.is_set():
            return
        # We gave up: no audio has reached the server for _RESUME_DEADLINE_SECS, so it
        # finalizes this call within its grace window and nothing more can be
        # delivered. Drop rather than spool — otherwise the file grows for the rest
        # of the call for audio that can never be sent.
        if self._gave_up.is_set():
            return
        # DS1: the format `start` told the server - 16 kHz mono for a stream that
        # converts. Here, after the pause check and before the queue, so paused
        # sound is never converted and everything queued, spooled or replayed is
        # already in the format the server expects.
        conv = self._downsamplers.get(stream_type)
        if conv is not None:
            audio_data = conv.convert(audio_data)
            if not audio_data:
                return
        type_bytes = stream_type.encode("utf-8")
        packet = struct.pack("I", len(type_bytes)) + type_bytes + audio_data
        if self._queueing():
            self._sendq.put(_Q_AUDIO, packet)
            return
        self._deliver(packet)

    def _deliver(self, packet: bytes):
        """Put one framed chunk on the socket, or in the spool while it is down."""
        if self._gave_up.is_set():
            return

        # Already buffering -> straight to disk, preserving order. The check and the
        # write happen under the SAME lock the drain uses to flip back to live, so a
        # chunk can't slip through the check and then recreate a spool file the drain
        # has just deleted (which would strand it, out of order, forever).
        with self._spool_lock:
            if self._degraded.is_set():
                self._spool_write_locked(packet)
                return
        try:
            with self._lock:
                self._ws.send_binary(packet)
        except Exception as exc:
            # The socket just died mid-call. Keep this chunk and start recovering.
            self._enter_degraded(f"send failed: {type(exc).__name__}")
            self._spool_write(packet)

    # ── interrupted-call buffering ─────────────────────────────────────────
    def _spool_write(self, packet: bytes) -> None:
        """Append one length-prefixed frame to the local spool file."""
        with self._spool_lock:
            self._spool_write_locked(packet)

    def _spool_write_locked(self, packet: bytes) -> None:
        """_spool_write for callers that already hold _spool_lock."""
        try:
            if self._spool_w is None:
                if self._spool_path is None:
                    self._spool_path = _spool_dir() / f"{self.session_id}.spool"
                self._spool_w = open(self._spool_path, "ab")
            self._spool_w.write(struct.pack("<I", len(packet)) + packet)
            self._spool_w.flush()
        except Exception as exc:
            print(f"[buffer] spool write failed: {exc}")

    def _spool_next(self):
        """Read the next spooled frame, or None at end-of-spool."""
        with self._spool_lock:
            return self._spool_next_locked()

    def _spool_next_locked(self):
        """_spool_next for callers that already hold _spool_lock."""
        try:
            if self._spool_r is None:
                if self._spool_path is None or not self._spool_path.exists():
                    return None
                self._spool_r = open(self._spool_path, "rb")
            header = self._spool_r.read(4)
            if len(header) < 4:
                # Partial header (writer mid-flush). Rewind so the next read starts
                # on the frame boundary — otherwise the whole spool desyncs.
                if header:
                    self._spool_r.seek(-len(header), os.SEEK_CUR)
                return None
            (n,) = struct.unpack("<I", header)
            payload = self._spool_r.read(n)
            if len(payload) < n:              # torn tail (writer mid-flush) — retry later
                self._spool_r.seek(-len(header) - len(payload), os.SEEK_CUR)
                return None
            return payload
        except Exception as exc:
            print(f"[buffer] spool read failed: {exc}")
            return None

    def _spool_release(self) -> None:
        """Close the spool's handles but KEEP the file: its audio never reached the
        server (we gave up), so it is the only copy of that part of the call."""
        with self._spool_lock:
            for h in ("_spool_r", "_spool_w"):
                try:
                    handle = getattr(self, h)
                    if handle is not None:
                        handle.close()
                except Exception:
                    pass
                setattr(self, h, None)

    def _spool_discard(self) -> None:
        """Delete the local copy — called once everything has reached the server."""
        with self._spool_lock:
            self._spool_discard_locked()

    def _spool_discard_locked(self) -> None:
        """_spool_discard for callers that already hold _spool_lock."""
        for h in ("_spool_r", "_spool_w"):
            try:
                handle = getattr(self, h)
                if handle is not None:
                    handle.close()
            except Exception:
                pass
            setattr(self, h, None)
        try:
            if self._spool_path is not None and self._spool_path.exists():
                self._spool_path.unlink()
        except OSError as exc:
            print(f"[buffer] could not delete spool: {exc}")

    def _enter_degraded(self, reason: str) -> None:
        """Switch to local buffering and start trying to resume the session."""
        if self._degraded.is_set() or self._closing.is_set() or self._gave_up.is_set():
            return
        self._degraded.set()
        print(f"[buffer] connection lost ({reason}) — buffering locally and reconnecting")
        self._notify({"type": "connection_status", "state": "buffering", "reason": reason})
        # The old receiver is looping on a dead socket; let it exit.
        self._receiver_stop.set()
        if self._reconnect_thread is None or not self._reconnect_thread.is_alive():
            self._reconnect_thread = threading.Thread(
                target=self._reconnect_loop, daemon=True, name="ws-reconnect")
            self._reconnect_thread.start()

    def _notify(self, msg: dict) -> None:
        """Surface a locally-generated status message on the same path as server
        messages, so the UI can show 'reconnecting' without a second mechanism."""
        if self.on_message:
            try:
                self.on_message(msg)
            except Exception:
                pass

    def _note_progress(self) -> None:
        """Audio reached the server during an outage: the resume deadline restarts."""
        self._last_progress = self._clock()

    def _reconnect_loop(self) -> None:
        self._note_progress()          # the outage starts the clock
        attempt = 0
        while self._degraded.is_set() and not self._closing.is_set():
            if self._clock() - self._last_progress > self._RESUME_DEADLINE_SECS:
                self._give_up()
                return
            delay = self._RECONNECT_BACKOFF[min(attempt, len(self._RECONNECT_BACKOFF) - 1)]
            attempt += 1
            if self._closing.wait(timeout=delay):
                return
            try:
                if self._reconnect_once():
                    print("[buffer] session resumed — buffered audio delivered")
                    self._notify({"type": "connection_status", "state": "resumed"})
                    if self._final_stop.is_set():
                        self._finish_after_resume()
                    if self._close_requested.is_set():
                        # close() already ran while we were offline and returned
                        # without closing; nothing else will.
                        self._close_now()
                    return
            except Exception as exc:
                print(f"[buffer] resume attempt {attempt} failed: {exc}")

    def _give_up(self) -> None:
        """No audio has reached the server for _RESUME_DEADLINE_SECS. Stop spooling -
        the server finalizes the session within its grace window, so nothing more can
        be delivered, and the file would grow on the agent's disk for the rest of the
        call - keep what was captured so far, and close the call down properly."""
        self._gave_up.set()
        self._degraded.clear()
        self._spool_release()
        print(f"[buffer] gave up: no audio reached the server for "
              f"{self._RESUME_DEADLINE_SECS}s - from now on this call is NOT being "
              f"recorded; the audio not yet delivered is kept on this PC at "
              f"{self._spool_path}")
        self._notify({"type": "connection_status", "state": "failed"})
        # The call already ended while we were offline: tell the server, so it does not
        # hold the session open (best effort - a dead socket just fails), then close.
        # Before this, a resumed connection was left open with no session_end, and the
        # server kept the call open until the widget quit (19 Nov 2026).
        if self._final_stop.is_set():
            self._finish_after_resume()
        if self._close_requested.is_set():
            self._close_now()

    def _reconnect_once(self) -> bool:
        """One resume attempt: reopen, re-identify, resume the SAME session, then
        replay the spool. Returns True only when the spool is fully delivered."""
        ws = _websocket.create_connection(
            self.server_url, timeout=self._CONNECT_TIMEOUT, enable_multithread=True)
        # Same reasoning as connect(): the resume handshake waits on the server. A
        # 10s read budget here meant a busy server could not be resumed at all, so a
        # recording that WAS safely buffered still got stored as a dropped call.
        ws.settimeout(self._HANDSHAKE_TIMEOUT)
        try:
            ws.send(json.dumps({
                "command": "identify",
                "client_id": self.client_id,       # same id -> same server-side streams
                "client_name": "SparkFlowWidget",
            }))
            if json.loads(ws.recv()).get("status") != "identified":
                ws.close()
                return False
            # Use the freshest token we can get: on a long call the one captured at
            # session_start has already expired.
            token = self.token
            if self.token_provider is not None:
                try:
                    token = self.token_provider() or token
                except Exception:
                    pass
            ws.send(json.dumps({
                "command": "session_resume",
                "client_id": self.client_id,
                "session_id": self.session_id,
                "token": token,
            }))
            resp = json.loads(ws.recv())
            if resp.get("status") != "session_resumed":
                print(f"[buffer] server refused resume: {resp}")
                ws.close()
                return False
        except Exception:
            try:
                ws.close()
            except Exception:
                pass
            raise

        # Swap in the live socket and restart the receiver.
        with self._lock:
            old, self._ws = self._ws, ws
        try:
            if old is not None:
                old.close()
        except Exception:
            pass
        self._receiver_stop.clear()
        self._receiver_thread = threading.Thread(
            target=self._receiver_loop, args=(ws,), daemon=True, name="ws-receiver")
        self._receiver_thread.start()

        # Re-open any stream whose 'start' was lost to the outage, BEFORE replaying —
        # otherwise the server has nowhere to write the frames we're about to send.
        if self._deferred_starts:
            pending, self._deferred_starts = self._deferred_starts, []
            for frame_ in pending:
                try:
                    with self._lock:
                        self._ws.send(json.dumps(frame_))
                    print(f"[buffer] re-opened '{frame_.get('stream_type')}' after resume")
                except Exception as exc:
                    self._deferred_starts = pending      # try again next attempt
                    print(f"[buffer] could not re-open streams: {exc}")
                    return False

        return self._drain_spool()

    def _drain_spool(self) -> bool:
        """Replay buffered frames in order, then hand back to live streaming.

        Capture keeps appending while we drain, so we only flip back to live when
        the spool is genuinely empty — under the same lock the writer uses, so no
        chunk can slip in behind us and arrive out of order.
        """
        while not self._closing.is_set():
            packet = self._spool_next()
            if packet is None:
                # Looks empty. Re-check holding BOTH locks: _spool_lock is the one
                # send_audio uses to decide "buffer or send", so taking it here makes
                # the emptiness check and the flip back to live atomic against a
                # capture thread — otherwise a chunk could pass that check and then
                # recreate the spool file we are about to delete.
                with self._lock:
                    with self._spool_lock:
                        packet = self._spool_next_locked()
                        if packet is None:
                            self._degraded.clear()
                            self._spool_discard_locked()
                            return True
                    # A chunk landed in that window. We've already consumed it from
                    # the spool, so it MUST be sent here — dropping it would lose
                    # ~93ms of the call.
                    try:
                        self._ws.send_binary(packet)
                        self._note_progress()
                        continue
                    except Exception as exc:
                        self._rewind_spool(packet)
                        print(f"[buffer] replay interrupted: {exc}")
                        return False
            try:
                with self._lock:
                    self._ws.send_binary(packet)
                # Delivered: the line is slow, not dead, and the server still holds the
                # session - so the resume deadline starts again from now.
                self._note_progress()
            except Exception as exc:
                # Dropped again mid-replay: put this frame back so the next attempt
                # re-sends it instead of losing it.
                self._rewind_spool(packet)
                print(f"[buffer] replay interrupted: {exc}")
                return False
        return False

    def _rewind_spool(self, packet: bytes) -> None:
        """Un-consume the frame we just read, so a failed send doesn't lose it.
        The record on disk is 4 length bytes + the frame."""
        with self._spool_lock:
            try:
                if self._spool_r is not None:
                    self._spool_r.seek(-(len(packet) + 4), os.SEEK_CUR)
            except Exception as exc:
                print(f"[buffer] rewind failed: {exc}")

    def _finish_after_resume(self) -> None:
        """The agent ended the call while we were offline: now that the buffered
        audio has landed, close the call down properly so the server finalizes a
        COMPLETE recording instead of timing the session out as dropped."""
        try:
            # Directly, never through the send queue: by now the call is over and its
            # sender thread may already have finished.
            for stream_type in list(self._started_streams):
                self._send_json({
                    "command":     "stop",
                    "client_id":  self.client_id,
                    "stream_type": stream_type,
                })
            self._end_session_now()
            print("[buffer] deferred session_end sent")
        except Exception as exc:
            print(f"[buffer] deferred session_end failed: {exc}")

    def stop_stream(self, stream_type: str):
        data = {
            "command":     "stop",
            "client_id":  self.client_id,
            "stream_type": stream_type,
        }
        # Behind every chunk already queued: the server closes the stream's WAV on
        # 'stop', so audio arriving after it would be thrown away.
        if self._queueing():
            self._queue_control({"op": "json", "data": data})
        else:
            self._send_json(data)

    def end_session(self):
        """Send session_end but KEEP the socket open — the Phase 4 server
        sends session_summary / upload_complete after this. Call close()
        once those arrive (or on timeout).

        On a live call it is queued behind the call's audio and returns at once
        (the window never waits on the network); the sender delivers it in order."""
        if self._queueing():
            self._queue_control({"op": "end_session"})
            return
        self._end_session_now()

    def _end_session_now(self):
        if self._degraded.is_set():
            # The call is over but we're still offline. Record that NOW: the resume
            # thread may reconnect before close()'s 15s timer runs, and without this
            # it would deliver the audio and then just stop — never telling the server
            # the call ended, so a complete recording would time out as "dropped".
            self._final_stop.set()
            print("[buffer] call ended while offline — session_end deferred to the resume")
            return
        self._send_json({
            "command":    "session_end",
            "client_id":  self.client_id,
            "session_id": self.session_id,
        })

    def close(self):
        """Release the connection after post-call messages have arrived.

        If we're still buffering, the reconnect thread is deliberately left running
        (as a daemon) so it can finish delivering this call's audio — closing here
        would throw away recording we already captured. It stops itself on success
        or at its own deadline.

        On a live call the close is queued BEHIND everything still waiting to be
        sent, so a slow connection finishes delivering the call first (GF1).
        """
        if self._queueing() and threading.current_thread() is not self._sender_thread:
            if not self._close_queued:
                self._close_queued = True
                self._queue_control({"op": "close"})
            return
        self._close_now()

    def _close_now(self):
        if self._backlog_call_peak >= self._BACKLOG_FIRST_S:
            print(f"[send] this call's audio ran up to {self._backlog_call_peak:.1f}s "
                  f"behind on a slow connection; everything queued has been handed over")
        if self._degraded.is_set():
            print("[buffer] call closed while offline — resume still in progress")
            self._final_stop.set()
            self._close_requested.set()     # the resume, or giving up, closes it
            return
        self._closing.set()
        self._receiver_stop.set()
        try:
            self._ws.close()
        except Exception:
            pass
        if self._receiver_thread is not None:
            self._receiver_thread.join(timeout=3)
            self._receiver_thread = None
        if self._gave_up.is_set():
            # Audio that never reached the server: keep it on this PC (the folder's
            # 7-day purge still applies), never delete it as if it had been sent. It
            # used to be deleted here, so a call that gave up mid-call left nothing.
            self._spool_release()
        else:
            self._spool_discard()
        if self._sendq is not None:
            self._sendq.discard()

    def _send_json(self, data: dict):
        """Send a control frame. While the socket is down these are dropped on
        purpose: replaying stale control frames after a resume would confuse the
        server, and _finish_after_resume re-sends the ones that still matter."""
        if self._degraded.is_set():
            if data.get("command") == "start":
                # A 'start' that never reached the server means that stream does not
                # exist there — the replayed audio would be written nowhere. Queue it
                # and open the stream first thing after the resume.
                self._deferred_starts.append(data)
            print(f"[buffer] control frame '{data.get('command')}' deferred (offline)")
            return
        try:
            with self._lock:
                self._ws.send(json.dumps(data))
        except Exception as exc:
            # Before the session exists there is nothing to resume — let connect()
            # see the failure and fail the call cleanly, as it always has.
            if not self._session_live.is_set():
                raise
            # A control frame failing is the same signal as audio failing: the
            # socket is gone. Start buffering so the call keeps recording.
            self._enter_degraded(f"control send failed: {type(exc).__name__}")


def _smooth_fonts(root: "QWidget"):
    """Antialias + full hinting on root and every descendant widget.

    Needed wherever widgets are created dynamically (e.g. live compliance
    chips) — they miss the startup smoothing pass and render soft otherwise.
    """
    widgets = [root] + root.findChildren(QWidget)
    for w in widgets:
        f = w.font()
        f.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        f.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
        w.setFont(f)


# ──────────────────────────────────────────────────────────────
# Compliance alert panel  (live checklist during a call)
# ──────────────────────────────────────────────────────────────
class _Marker(QLabel):
    """The little status disc beside a check: green tick, or red exclamation."""

    def __init__(self, done: bool, parent=None):
        super().__init__("\u2713" if done else "!", parent)
        self.setFixedSize(15, 15)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        colour = "#16A34A" if done else "#DC2626"
        self.setStyleSheet(
            f"background:{colour}; color:white; border-radius:7px;"
            f" font-family:{FF}; font-size:9px; font-weight:800;")


def score_fraction(score):
    """The server's score as a fraction of 1, or None when there isn't one.

    Two recording servers are in the field and they disagree about the shape.
    The old matcher sends a bare float. The rulebook server sends a breakdown:

        {"covered": 1, "total": 59, "earned": 1.0, "fraction": 0.0169}

    The widget did `float(score)` on whichever arrived. Against the rulebook
    server that is `float(dict)`, which raises TypeError inside a Qt slot - and
    PyQt6 answers an unhandled exception in a slot by calling qFatal(), which
    aborts the process outright. No traceback, because abort() does not unwind.

    That is why the widget vanished a few seconds after every scored call. The
    log shows it exactly: each "Spark Flow x.y.z starting" line sits directly
    under a session_summary whose score was a dict, and the two calls whose
    score was None are the only ones that did not restart.
    """
    if score is None:
        return None
    if isinstance(score, dict):
        if score.get("fraction") is not None:
            score = score["fraction"]
        elif score.get("total"):
            score = (score.get("earned") or 0) / score["total"]
        else:
            return None
    try:
        return max(0.0, min(1.0, float(score)))
    except (TypeError, ValueError):
        # Never let an unrecognised shape take the widget down with it - a
        # missing score is a cosmetic loss, a dead widget is a lost recording.
        print(f"[widget] unrecognised score shape: {score!r}")
        return None


def wrapped_label(text: str, css: str = "") -> QLabel:
    """One factory for every word-wrapped label in the checklist.

    Expanding/Preferred is not decoration: the default policy lets a wrapped
    label collapse to nothing inside a horizontal row, and it is the reason each
    of these is set the same way.

    On heightForWidth, which this does NOT set explicitly, twice for different
    reasons:

    * An early version paired it with setMinimumWidth(1). The layout then asked
      "how tall at 1px wide?", got an enormous number and adopted it as the
      panel's minimum height - 533px became 1406px and the stage bar inflated
      to 338px. The 1px minimum was the fault, not the flag.
    * Setting the flag here is a no-op anyway. A word-wrapped QLabel advertises
      heightForWidth on its own; the two-argument setSizePolicy below clears it,
      and the setAlignment call after that makes QLabel re-assert it. Verified
      both offscreen and against real font metrics: adding the flag explicitly
      changes nothing at all.

    What the panel actually needed was to ASK for the height at a width -
    see _target_height. A wrapped label's plain sizeHint is one line, so a
    ten-row checklist measured ~15px short and got a scrollbar it did not need.
    """
    lab = QLabel(text)
    lab.setWordWrap(True)
    lab.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    lab.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    if css:
        lab.setStyleSheet(css)
    return lab


class SectionAccordion(QWidget):
    """The stage the call is in, opened out: every requirement, ticked or not.

    Emits `contents_changed` whenever the rows are rebuilt. Now that the panel
    scrolls, nothing else tells it to grow: opening a check simply scrolled
    inside the height the panel already had, so the parts appeared only if the
    advisor thought to scroll for them.

    A tick alone is not worth much on a compliance panel - an advisor who does not
    trust it will ignore it. So a covered check carries the advisor's OWN WORDS
    underneath, and an outstanding one carries the thing to say. That is also the
    honest division of what this system knows: the evidence is solid, the score is
    not (the same call scores several points apart between runs).

    Hidden entirely unless the server sends `section_checks`, so the old matcher's
    messages leave the panel exactly as it was.
    """

    # True  - the rows changed because new data arrived, so the panel may
    #         re-measure and glide to a new height.
    # False - the ADVISOR opened or closed a disclosure. The window must not
    #         move under their hand; the panel scrolls to what they opened
    #         instead. Growing was added because opening a check scrolled it
    #         out of sight; revealing it keeps that fixed without the window
    #         changing size mid-call, which is what Bilal reported.
    contents_changed = pyqtSignal(bool)

    # What this render draws. Equal to the cap now that nothing winds them
    # down; kept as separate names because the rendering reads better for
    # it and a future, better-targeted trim would set exactly these.
    _todo_limit = 7
    _done_limit = 3
    _last_label = None

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVisible(False)
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(0)

        self._head = QFrame()
        self._head.setObjectName("secHead")
        self._head.setStyleSheet(
            "QFrame#secHead { background:#F3F0FF;"
            " border-top-left-radius:10px; border-top-right-radius:10px; }")
        hb = QHBoxLayout(self._head)
        hb.setContentsMargins(10, 9, 10, 9)
        hb.setSpacing(10)
        self._title = QLabel("")
        self._title.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:13px;"
            " font-weight:800; color:#1A1A2E;")
        hb.addWidget(self._title, 1)
        self._ratio = QLabel("")
        self._ratio.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:11px;"
            " font-weight:800; color:#6B4EFF;")
        hb.addWidget(self._ratio)
        self._lay.addWidget(self._head)

        self._body = QFrame()
        self._body.setObjectName("secBody")
        self._body.setStyleSheet(
            "QFrame#secBody { background:#FBFAFF;"
            " border-bottom-left-radius:10px; border-bottom-right-radius:10px; }")
        self._rows = QVBoxLayout(self._body)
        self._rows.setContentsMargins(10, 6, 10, 11)
        self._rows.setSpacing(3)
        self._lay.addWidget(self._body)

        # Which checks the advisor has opened. Kept on the ACCORDION, not the row
        # widgets, because every update rebuilds the rows from scratch — without
        # this an open check would snap shut on the next transcript fragment,
        # roughly twice a second.
        self._open = set()
        self._label, self._checks = "", []
        self._sig = None
        # Set only for the rebuild the advisor themselves caused.
        self._user_toggle = False
        self._just_opened = None
        # The check row for each id in the CURRENT render, so the panel can
        # scroll to what was just opened. Rebuilt every render; a stale
        # widget here would be one Qt has already destroyed.
        self._row_by_id = {}

    def _clear(self):
        self._row_by_id = {}
        while self._rows.count():
            it = self._rows.takeAt(0)
            w = it.widget()
            if w is not None:
                # hide() then deleteLater(). Taking an item out of a LAYOUT
                # does not detach the widget from its PARENT, so without the
                # hide() the old row keeps painting at its last position
                # until the event loop destroys it - a test caught the
                # finished summary card still showing "WORKING OUT YOUR
                # SCORE". setParent(None) also fixes that, but it hands
                # ownership to Python while Qt still has the widget queued,
                # and the suite's rare teardown access violation got
                # measurably worse with it (3 runs in 8, against a 1-in-8
                # background rate). hide() leaves ownership exactly where it
                # was.
                w.hide()
                w.deleteLater()

    # ---------------------------------------------------------------- marks --
    # A tick, an exclamation or an empty ring, all the same size, so every label
    # in the list starts at the same x. Rows that do not line up were the other
    # half of why this looked shredded.
    MARK = 16

    def _mark(self, kind: str) -> QLabel:
        lab = QLabel({self.ROW_DONE: "\u2713",
                      self.ROW_DUE: "!"}.get(kind, ""))
        lab.setFixedSize(self.MARK, self.MARK)
        lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
        fill = {self.ROW_DONE: "#16A34A", self.ROW_DUE: "#DC2626"}.get(kind)
        if fill:
            lab.setStyleSheet(
                f"background:{fill}; color:#FFFFFF; border-radius:8px;"
                f" font-family:{FF}; font-size:10px; font-weight:800;")
        else:
            lab.setStyleSheet("background:transparent;"
                              " border:1.5px solid #D3D3E2; border-radius:8px;")
        return lab

    def _caption(self, text: str) -> QLabel:
        """A quiet divider between the outstanding items and the finished ones.

        WRAPPED, and that is not cosmetic. A QLabel without wordWrap reports
        its minimum width as the full width of its text, and no layout can
        make it narrower - so "·  2 more still to do in this stage" set a
        357px floor, the frame around it went to 377, the panel's inner
        widget to 409, and every card in a 340px panel was laid out 69px too
        wide and sliced off at the edge. That is what Bilal photographed on
        18 Sep as the follow-up questions and the Loans criticals running
        outside the panel.
        """
        lab = QLabel(text)
        lab.setWordWrap(True)
        lab.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:9px;"
            " font-weight:800; color:#A2A2BC; letter-spacing:1.1px;")
        lab.setContentsMargins(3, 8, 0, 2)
        return lab

    # --------------------------------------------------------- the dropdown --
    def _parts_block(self, chk: dict) -> QWidget:
        """The individual questions inside one check, shown when it is opened.

        Indented and on its own tinted card, so that at a glance it plainly
        belongs to the check above it rather than reading as four more checks.
        """
        outer = QWidget()
        pad = QHBoxLayout(outer)
        pad.setContentsMargins(24, 1, 2, 3)
        pad.setSpacing(0)

        box = QFrame()
        box.setObjectName("partsBox")
        box.setStyleSheet(
            "QFrame#partsBox { background:#F4F2FF; border:1px solid #E4DEFF;"
            " border-radius:9px; }")
        col = QVBoxLayout(box)
        col.setContentsMargins(10, 8, 10, 9)
        col.setSpacing(7)

        cap = QLabel("WHAT THIS CHECK COVERS")
        cap.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:9px;"
            " font-weight:800; color:#9A8FD0; letter-spacing:1px;")
        col.addWidget(cap)

        for part in chk.get("parts") or []:
            ok = bool(part.get("done"))
            # The customer's own answer made this one impossible to ask - no
            # partner means nothing about a partner applies. It is not a job
            # the advisor still has, and drawing it like one is what made a
            # "no" look as though it had been ignored.
            na = bool(part.get("na")) and not ok
            row = QHBoxLayout()
            row.setSpacing(8)
            row.setAlignment(Qt.AlignmentFlag.AlignTop)

            mark = QLabel("\u2713" if ok else ("\u2013" if na else ""))
            mark.setFixedSize(13, 13)
            mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if ok:
                mark.setStyleSheet(
                    f"background:#16A34A; color:#FFFFFF; border-radius:6px;"
                    f" font-family:{FF}; font-size:9px; font-weight:800;")
            elif na:
                mark.setStyleSheet(
                    f"background:transparent; color:#A9A9BE;"
                    f" font-family:{FF}; font-size:11px; font-weight:800;")
            else:
                mark.setStyleSheet(
                    "background:transparent; border:1.5px solid #CFC7F0;"
                    " border-radius:6px;")
            row.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)

            lab = wrapped_label(
                str(part.get("text", "")),
                f"background:transparent; font-family:{FF}; font-size:11px;"
                f" font-weight:{'600' if ok else '500'};"
                f" color:{'#4B5563' if ok else ('#A9A9BE' if na else '#8A8AA8')};"
                + (" text-decoration:line-through;" if na else ""))
            row.addWidget(lab, 1)
            if na:
                tag = QLabel("n/a")
                tag.setStyleSheet(
                    f"background:#F1F1F7; color:#8A8AA8; border-radius:5px;"
                    f" padding:1px 5px; font-family:{FF}; font-size:9px;"
                    " font-weight:700;")
                tag.setToolTip("The customer's answer ruled this one out - "
                               "it is not something you still have to ask.")
                row.addWidget(tag, 0, Qt.AlignmentFlag.AlignTop)
            col.addLayout(row)

        pad.addWidget(box, 1)
        return outer

    def _toggle(self, check_id):
        """Open or close one check. Rebuilds so the arrow and the list agree."""
        if check_id in self._open:
            self._open.discard(check_id)
            self._just_opened = None
        else:
            self._open.add(check_id)
            self._just_opened = check_id
        self._user_toggle = True
        try:
            self.update_section(self._label, self._checks)
        finally:
            self._user_toggle = False

    def has_open(self):
        """Is any check the advisor opened actually in this render?

        Not just "is _open non-empty": ids stay in that set across a stage
        change, so a check opened in Onboarding would otherwise keep the
        panel pinned for the rest of the call.
        """
        shown = {c.get("id") for c in (self._checks or [])}
        return bool(self._open & shown & set(self._row_by_id))

    def _caret(self, chk, row_widget=None):
        """The dropdown control: how many parts are proved, and an arrow.

        A bare chevron makes an advisor guess whether there is anything behind
        it, so the chip carries the tally as well - "2/3" is the reason to open
        it. Nothing at all for a single-part check: there is nothing inside.
        """
        parts = chk.get("parts") or []
        if len(parts) < 2:
            return None
        cid = chk.get("id")
        is_open = cid in self._open
        proved = sum(1 for p in parts if p.get("done"))
        # Retired parts leave the denominator. Four of five ruled out by a
        # "no" used to read 1/5 - a check the advisor could never finish, and
        # a running count that punished them for the customer's answer.
        parts = [p for p in parts if not p.get("na") or p.get("done")]
        proved = sum(1 for p in parts if p.get("done"))
        if not parts:
            return None
        arrow = "\u25be" if is_open else "\u25b8"      # down / right triangle

        btn = QPushButton(f"{proved}/{len(parts)}  {arrow}")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFlat(True)
        btn.setFixedHeight(19)
        btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        btn.setToolTip("Show the individual questions inside this check")
        fg, bg = ("#FFFFFF", "#6B4EFF") if is_open else ("#6E6E8C", "#ECECF5")
        btn.setStyleSheet(
            # Segoe UI Symbol is named explicitly: the display faces do not all
            # carry the small triangles, and a missing glyph draws as a box.
            f"QPushButton {{ background:{bg}; color:{fg}; border:none;"
            f" border-radius:9px; padding:0 8px; font-size:10px;"
            f" font-weight:800; font-family:{FF},'Segoe UI Symbol'; }}"
            "QPushButton:hover { background:#6B4EFF; color:#FFFFFF; }")
        btn.clicked.connect(lambda _=False, c=cid: self._toggle(c))
        return btn

    # -------------------------------------------------------------- the row --
    # One builder, three volumes. Giving EVERY outstanding check the full red
    # treatment turned a ten-item stage into a wall of text on a real screen -
    # the advisor has one next thing to say, not ten.
    ROW_DONE, ROW_TODO, ROW_DUE = "done", "todo", "due"

    def _check_row(self, chk: dict, kind: str) -> QWidget:
        """A single check. `kind` decides how loud it is."""
        due = kind == self.ROW_DUE
        done = kind == self.ROW_DONE

        row = QFrame()
        row.setObjectName("dueCard" if due else "plainRow")
        row.setStyleSheet(
            "QFrame#dueCard { background:#FFF6F6; border:1px solid #F7D8D8;"
            " border-radius:10px; }" if due else
            "QFrame#plainRow { background:transparent; }")
        col = QVBoxLayout(row)
        if due:
            col.setContentsMargins(10, 9, 10, 10)
        else:
            col.setContentsMargins(3, 4, 3, 4)
        col.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.setAlignment(Qt.AlignmentFlag.AlignTop)
        top.addWidget(self._mark(kind), 0, Qt.AlignmentFlag.AlignTop)
        top.addWidget(wrapped_label(
            chk.get("label", ""),
            f"background:transparent; font-family:{FF}; font-size:12px;"
            f" font-weight:{'800' if due else ('600' if done else '500')};"
            f" color:{'#991B1B' if due else ('#3B3B54' if done else '#5F5F78')};"),
            1)

        caret = self._caret(chk, row)
        if caret is not None:
            top.addWidget(caret, 0, Qt.AlignmentFlag.AlignTop)
        col.addLayout(top)

        # Everything below the first line hangs off the same indent as the label,
        # so the eye has one column to follow instead of three.
        indent = self.MARK + 8

        if due:
            pill = QLabel("SAY THIS NOW")
            pill.setFixedHeight(17)
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            pill.setStyleSheet(
                f"font-family:{FF}; font-size:9px; font-weight:800;"
                " color:#FFFFFF; background:#DC2626; border-radius:8px;"
                " padding:0 9px; letter-spacing:0.6px;")
            bar = QHBoxLayout()
            bar.setContentsMargins(indent, 0, 0, 0)
            bar.addWidget(pill, 0, Qt.AlignmentFlag.AlignLeft)
            bar.addStretch(1)
            col.addLayout(bar)

            # Named gaps beat a generic prompt, and one gap per line beats a
            # paragraph - the advisor is reading this while talking.
            gaps = [p for p in (chk.get("missing_parts") or []) if p]
            lines = gaps[:3] or ([chk["prompt"]] if chk.get("prompt") else [])
            if len(gaps) > 3:
                lines.append(f"+{len(gaps) - 3} more")
            for line in lines:
                item = QHBoxLayout()
                item.setContentsMargins(indent, 0, 0, 0)
                item.setSpacing(7)
                item.setAlignment(Qt.AlignmentFlag.AlignTop)
                dot = QLabel("\u2022")
                dot.setFixedWidth(7)
                dot.setStyleSheet(
                    f"background:transparent; font-family:{FF}; font-size:11px;"
                    " font-weight:800; color:#C86A6A;")
                item.addWidget(dot, 0, Qt.AlignmentFlag.AlignTop)
                item.addWidget(wrapped_label(
                    str(line),
                    f"background:transparent; font-family:{FF}; font-size:11px;"
                    " font-weight:600; color:#8A4444;"), 1)
                col.addLayout(item)

        elif done:
            quote = (chk.get("evidence") or "").strip()
            if quote:
                if len(quote) > 110:
                    quote = quote[:109].rstrip() + "\u2026"
                ev = QHBoxLayout()
                ev.setContentsMargins(indent, 0, 0, 0)
                ev.addWidget(wrapped_label(
                    "\u201c" + quote + "\u201d",
                    f"background:transparent; font-family:{FF}; font-size:10.5px;"
                    " font-weight:400; color:#9A9AB4; font-style:italic;"), 1)
                col.addLayout(ev)
        return row

    @staticmethod
    def _signature(label, checks, open_ids):
        """Everything about the inputs that changes what is drawn.

        Deliberately not the raw message: it carries timings and counters that
        differ every time and would defeat the whole point.
        """
        # `urgent` and each part's `na` are in here deliberately. Both change
        # what is drawn without changing anything else about the check, and
        # the panel skips the rebuild entirely when the signature matches -
        # so leaving either out means a customer's "no" retires four parts,
        # or a disclosure makes eight questions due, and the screen carries
        # on showing what it showed before.
        return (label, frozenset(open_ids), tuple(
            (c.get("id"), bool(c.get("done")), c.get("evidence"), c.get("prompt"),
             bool(c.get("urgent")),
             tuple(c.get("missing_parts") or ()),
             tuple((p.get("text"), bool(p.get("done")), bool(p.get("na")))
                   for p in (c.get("parts") or ())))
            for c in checks))

    def update_section(self, label: str, checks: list):
        """Called on the UI thread. No checks -> the accordion hides itself."""
        checks = checks or []
        if not checks:
            self.setVisible(False)
            # Forget what was last drawn. The signature below skips a rebuild
            # when nothing changed, and a hidden accordion holding the previous
            # payload's signature would match the very next message and skip
            # its way back into staying hidden - which is exactly how the panel
            # blanked and only recovered when some check finally changed.
            self._sig = None
            return
        # Kept so _toggle can rebuild without waiting for the next server message
        # - otherwise a click would do nothing for up to a couple of seconds.
        self._label, self._checks = label, checks

        # A stage change is a fresh budget: the new stage may be short enough
        # to show everything, and inheriting the last one's trim would hide
        # rows for no reason.
        if label != getattr(self, "_last_label", None):
            self._last_label = label
            self._todo_limit = self.MAX_TODO_ROWS
            self._done_limit = self.MAX_DONE_ROWS

        # The server sends this roughly twice a second, and the overwhelming
        # majority of those messages say exactly what the last one said. Every
        # one of them was tearing down ten row widgets and building ten more,
        # which is what the advisor saw as the panel flickering and breaking up.
        # Nothing below runs unless something actually changed.
        sig = (self._signature(label, checks, self._open)
               + (self._todo_limit, self._done_limit))
        if sig == self._sig:
            # Same contents, so nothing to rebuild - but visibility is not part
            # of the contents, and something else may have hidden us.
            self.setVisible(True)
            return
        self._sig = sig
        done = [c for c in checks if c.get("done")]
        todo = [c for c in checks if not c.get("done")]
        self._title.setText(label or "")
        self._ratio.setText(f"{len(done)}/{len(checks)}")

        # Freeze painting for the rebuild. Without this the panel is drawn
        # part-built at least once - rows gone, rows back - and that single
        # frame is the blink.
        self.setUpdatesEnabled(False)
        try:
            self._rebuild(label, checks, done, todo)
        finally:
            self.setUpdatesEnabled(True)
        self.setVisible(True)
        self.updateGeometry()
        self.contents_changed.emit(not self._user_toggle)

    # How many outstanding rows to draw before summarising the rest.
    #
    # A fixed number, deliberately. There was a pass here that wound this up
    # and down per render until the panel fitted its screen, and it was
    # removed: measured, going from nine rows to one shrinks the accordion
    # by 193px and the PANEL by 15px, because the panel's height comes from
    # the header, the stage tracker and the due card - none of which a row
    # cap can touch. It stripped the checklist to almost nothing and bought
    # fifteen pixels for it.
    MAX_TODO_ROWS = 7

    # How many completed rows to keep on screen. The rest are a count.
    # Four is what fits under a full outstanding list on a 720px screen with
    # the safety column beside it - measured, not guessed. See
    # measure_panel.py.
    MAX_DONE_ROWS = 3

    def _rebuild(self, label, checks, done, todo):
        self._clear()
        # Outstanding work first - the advisor is looking for what to do next,
        # and on a long stage the red card would otherwise sit below the fold.
        # Exactly ONE is marked due; the rest are quiet grey rows under a
        # caption, because ten red cards each with their own guidance is
        # unreadable at 340px.
        # Capped, like the done list. Thirty outstanding rows is 1332px of a
        # 600px panel, which is what put a scrollbar on it - and an advisor
        # mid-call does not scroll, so those rows were not "available", they
        # were invisible. A count is honest about the same thing and takes
        # one line. The header tally carries the real total either way, and
        # the list is worked top-down: what matters is the next few.
        limit = max(1, self._todo_limit)
        # Urgent rows are outside the cap. They are on screen because a
        # customer just disclosed something, and summarising one of those
        # away as "+1 more" would be the panel deciding for the advisor
        # which safeguarding question to skip.
        urgent = [c for c in todo if c.get("urgent")]
        ordinary = [c for c in todo if not c.get("urgent")]
        todo_shown = urgent + ordinary[:limit]
        todo_shown += [c for c in ordinary[limit:] if c.get("id") in self._open]
        # A vulnerability disclosed mid-call makes its follow-ups due NOW,
        # wherever the stage bar has got to - so they arrive in another
        # stage's list. Captioned, because a Vulnerability question landing
        # in the middle of Fact Find without explanation reads as the panel
        # losing its place. They go first: this is the conversation the
        # advisor is having.
        # One ordered list, drawn in that order. Urgent first: this is the
        # conversation the advisor is having right now. Keeping the order in
        # a single expression is deliberate - it used to be implied by two
        # separate loops, and then no single change could get it wrong,
        # which sounds safe and means untestable.
        urgent = [c for c in todo_shown if c.get("urgent")]
        rest = [c for c in todo_shown if not c.get("urgent")]
        ordered = urgent + rest

        captioned = False
        for i, chk in enumerate(ordered):
            is_urgent = bool(chk.get("urgent"))
            if i == 0 and is_urgent:
                self._rows.addWidget(self._caption(
                    (chk.get("urgent_reason") or "ASK THESE NOW").upper()))
            elif not captioned and (i == 1 or (i == 0 and not is_urgent)):
                if not is_urgent:
                    self._rows.addWidget(self._caption("ALSO STILL TO DO"))
                    captioned = True
            elif not captioned and not is_urgent and i > 0:
                self._rows.addWidget(self._caption("ALSO STILL TO DO"))
                captioned = True
            # Exactly one row is marked due: the urgent one if there is any,
            # otherwise the first outstanding. Ten red cards is unreadable.
            style = (self.ROW_DUE if (is_urgent or i == 0) else self.ROW_TODO)
            _row = self._check_row(chk, style)
            self._row_by_id[chk.get("id")] = _row
            self._rows.addWidget(_row)
            if chk.get("id") in self._open:
                self._rows.addWidget(self._parts_block(chk))
        left = len(ordinary) - len([c for c in todo_shown
                                    if not c.get("urgent")])
        if left > 0:
            self._rows.addWidget(self._caption(
                f"·  {left} more still to do in this stage"))
        if done:
            self._rows.addWidget(self._caption(f"DONE  \u00b7  {len(done)}"))
        # Capped. Thirty completed rows, each carrying a quote, is what put a
        # scrollbar on the panel - and no advisor scrolls a checklist while a
        # customer is talking. The header tally already says how many are
        # done; these say which. Anything the advisor has opened stays open,
        # because they opened it on purpose.
        #
        # The last few in the stage's own order, NOT the most recently
        # ticked: the payload carries no completion time, and a caption that
        # implied one would be quietly untrue.
        n = max(0, self._done_limit)
        keep = {c.get("id") for c in done[-n:]} if n else set()
        keep |= {c.get("id") for c in done if c.get("id") in self._open}
        shown = [c for c in done if c.get("id") in keep]
        hidden = len(done) - len(shown)
        if hidden > 0:
            self._rows.addWidget(self._caption(
                f"\u00b7  {hidden} more already done"))
        for chk in shown:
            _row = self._check_row(chk, self.ROW_DONE)
            self._row_by_id[chk.get("id")] = _row
            self._rows.addWidget(_row)
            if chk.get("id") in self._open:
                self._rows.addWidget(self._parts_block(chk))


class _OpenableRow(QWidget):
    """A still-to-do row that can be clicked to show what is missing inside it.

    A QPushButton would be the obvious thing and is the wrong one: these
    labels wrap to two and three lines, and a button sizes to one.
    """

    clicked = pyqtSignal()

    def mousePressEvent(self, ev):
        self.clicked.emit()
        super().mousePressEvent(ev)


class StillToDo(QWidget):
    """Everything the advisor has moved past without finishing, in one list.

    The panel follows the conversation now - it no longer holds a stage until
    the work there is done, because holding it stopped the stage the advisor
    was ACTUALLY in from being judged, and that cost more checks than it ever
    saved. This is the other half of that change: what gets left behind has
    to stay reachable, or the fix would simply lose it instead.

    ONE list for the whole call, not one per stage. Compliance were explicit:
    "a single dropdown covering all sections, not a separate dropdown for
    each". So a row carries its stage name, and the rows are grouped under it.

    Collapsed by default. An advisor mid-call is reading the stage they are
    in; this is for the moment they look up, and a list that opens itself
    would push that stage off the screen.
    """

    #: how many rows to draw under each stage heading before summarising
    MAX_PER_SECTION = 6

    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("stillToDo")
        self.setStyleSheet("QWidget#stillToDo { background:transparent; }")
        self._open = False
        # Which rows have been opened out, by check id. Kept on the widget
        # rather than in the row, because _render throws every row away and
        # builds it again - an advisor who opened "Step 6 - Missing debts" to
        # read the four categories they skipped would otherwise have it shut
        # itself the next time the server spoke, which is every 25 seconds.
        self._open_rows = set()
        # None, not [] - "nothing yet" and "nothing left to do" are different
        # states, and starting at [] made the first empty update a no-op, so
        # the widget kept whatever visibility it happened to have.
        self._rows = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(0)

        self._toggle = QPushButton()
        self._toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle.setFixedHeight(30)
        self._toggle.clicked.connect(self._flip)
        lay.addWidget(self._toggle)

        self._body = QWidget()
        self._body.setObjectName("stillToDoBody")
        self._body.setStyleSheet(
            "QWidget#stillToDoBody { background:#FAFAFE;"
            " border:1px solid #ECEBF5; border-radius:10px; }")
        self._body_lay = QVBoxLayout(self._body)
        self._body_lay.setContentsMargins(10, 8, 10, 10)
        self._body_lay.setSpacing(3)
        self._body.setVisible(False)
        lay.addWidget(self._body)
        self.setVisible(False)

    # ------------------------------------------------------------------ api
    def set_rows(self, rows):
        """`rows` as the server sends them: id, label, section_label."""
        rows = [r for r in (rows or [])
                if isinstance(r, dict) and (r.get("label") or "").strip()]
        if self._rows is not None and self._key(rows) == self._key(self._rows):
            return                      # unchanged; do not rebuild and flicker
        self._rows = rows
        self._render()
        self.changed.emit()

    def count(self):
        return len(self._rows or [])

    # --------------------------------------------------------------- inside
    def _flip(self):
        self._open = not self._open
        self._render()
        self.changed.emit()

    def _render(self):
        n = len(self._rows or [])
        self.setVisible(bool(n))
        if not n:
            self._body.setVisible(False)
            return
        arrow = "\u25be" if self._open else "\u25b8"
        self._toggle.setText(f"  {arrow}  STILL TO DO FROM EARLIER  ·  {n}")
        self._toggle.setStyleSheet(
            "QPushButton {"
            f"  font-family:{FF}; font-size:11.5px; font-weight:800;"
            "  letter-spacing:0.6px; color:#3B3B54; text-align:left;"
            "  background:#EDEBF8; border:1px solid #DDD9F0;"
            "  border-radius:9px; padding:0 6px;"
            "}"
            "QPushButton:hover { background:#E1DDF4; color:#241F45; }")
        self._body.setVisible(self._open)
        while self._body_lay.count():
            it = self._body_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        if not self._open:
            return
        # Grouped by the stage each one came from, in call order, because
        # "Creditor Check: recent spending" is a place the advisor can go
        # back to and a bare label is not.
        seen = []
        for r in (self._rows or []):
            sec = r.get("section_label") or ""
            if sec not in seen:
                seen.append(sec)
        for sec in seen:
            mine = [r for r in (self._rows or [])
                    if (r.get("section_label") or "") == sec]
            cap = QLabel(sec)
            cap.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:11px;"
                " font-weight:800; color:#4A4560; letter-spacing:0.3px;")
            cap.setContentsMargins(0, 8, 0, 3)
            self._body_lay.addWidget(cap)
            for r in mine[:self.MAX_PER_SECTION]:
                self._body_lay.addWidget(self._row(r))
            rest = len(mine) - self.MAX_PER_SECTION
            if rest > 0:
                more = QLabel(f"\u00b7  {rest} more in this stage")
                more.setWordWrap(True)      # see _caption: an unwrapped
                more.setStyleSheet(         # label sets a floor for the column
                    f"background:transparent; font-family:{FF};"
                    " font-size:10px; color:#A2A2BC;")
                self._body_lay.addWidget(more)

    @staticmethod
    def _key(rows):
        """What makes this list different from the one already drawn.

        The PARTS are in it, not just the ids. Keyed on ids alone, a check
        whose twelve categories were being worked through one at a time
        looked unchanged the whole way - so the list never redrew, and the
        parts the advisor had since covered stayed on it.
        """
        return [(r.get("id"), tuple(r.get("missing_parts") or []))
                for r in (rows or [])]

    def _flip_row(self, check_id):
        if check_id in self._open_rows:
            self._open_rows.discard(check_id)
        else:
            self._open_rows.add(check_id)
        self._render()
        self.changed.emit()

    def _row(self, r):
        """One check. Openable where it is made of several parts.

        "Step 6 - Missing debts" is one line on this list and twelve
        questions in the rulebook, so an advisor reading the line has no way
        to know which four they skipped. The parts are what they need, and
        they are already in the payload.
        """
        parts = [str(p).strip() for p in (r.get("missing_parts") or [])
                 if str(p).strip()]
        cid = r.get("id")
        open_here = bool(parts) and cid in self._open_rows

        box = QWidget()
        box.setStyleSheet("background:transparent;")
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        row = _OpenableRow() if parts else QWidget()
        row.setStyleSheet("background:transparent;")
        if parts:
            row.setCursor(Qt.CursorShape.PointingHandCursor)
            row.clicked.connect(lambda _c=cid: self._flip_row(_c))
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 1, 0, 1)
        h.setSpacing(7)
        # An open circle for a plain check, an arrow for one that opens out -
        # so the advisor can see which rows have more behind them without
        # clicking every line to find out.
        mark = ("\u25be" if open_here else "\u25b8") if parts else "\u25cb"
        dot = QLabel(mark)
        dot.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:11px;"
            f" color:{'#8A84B8' if parts else '#C4C2D6'};")
        dot.setFixedWidth(12)
        h.addWidget(dot, 0, Qt.AlignmentFlag.AlignTop)
        lab = QLabel(r.get("label") or "")
        lab.setWordWrap(True)
        lab.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:11.5px;"
            " color:#4A4560;")
        h.addWidget(lab, 1)
        if parts:
            n = QLabel(str(len(parts)))
            n.setStyleSheet(
                f"background:#EDEBF8; font-family:{FF}; font-size:9.5px;"
                " font-weight:800; color:#5B5580; border-radius:7px;"
                " padding:1px 6px;")
            h.addWidget(n, 0, Qt.AlignmentFlag.AlignTop)
        v.addWidget(row)

        if open_here:
            for p in parts:
                line = QLabel("\u00b7  " + p)
                line.setWordWrap(True)
                line.setContentsMargins(19, 0, 0, 0)
                line.setStyleSheet(
                    f"background:transparent; font-family:{FF};"
                    " font-size:10.5px; color:#7A7699;")
                v.addWidget(line)
        return box


class StageTracker(QWidget):
    """Where the call has got to: the stage name, and one segment per stage.

    Only the rulebook path sends `stage` and `sections`; the old matcher does not,
    so this stays hidden until a message actually carries them. That keeps one
    widget working against both servers instead of shipping two panels.
    """

    DONE = "#6B4EFF"        # stages the advisor has finished
    HERE = "#A897FF"        # the stage they are in now
    TODO = "#E8E8F0"        # not reached yet

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVisible(False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(7)

        row = QHBoxLayout()
        row.setSpacing(8)
        cap = QLabel("STAGE")
        cap.setStyleSheet(
            f"background:transparent; font-size:10px; font-family:{FF};"
            " font-weight:800; color:#8888A8; letter-spacing:1.2px;")
        row.addWidget(cap)
        row.addStretch(1)
        self._name = QLabel("")
        self._name.setStyleSheet(
            f"background:transparent; font-size:12px; font-family:{FF};"
            " font-weight:700; color:#6B4EFF;")
        row.addWidget(self._name)
        self._count = QLabel("")
        self._count.setStyleSheet(
            f"background:transparent; font-size:10px; font-family:{FF};"
            " font-weight:700; color:#AEB4C6;")
        row.addWidget(self._count)
        lay.addLayout(row)

        self._bar = QHBoxLayout()
        self._bar.setSpacing(3)
        lay.addLayout(self._bar)

    def _clear_bar(self):
        while self._bar.count():
            it = self._bar.takeAt(0)
            w = it.widget()
            if w is not None:
                # hide() then deleteLater(). Taking an item out of a LAYOUT
                # does not detach the widget from its PARENT, so without the
                # hide() the old row keeps painting at its last position
                # until the event loop destroys it - a test caught the
                # finished summary card still showing "WORKING OUT YOUR
                # SCORE". setParent(None) also fixes that, but it hands
                # ownership to Python while Qt still has the widget queued,
                # and the suite's rare teardown access violation got
                # measurably worse with it (3 runs in 8, against a 1-in-8
                # background rate). hide() leaves ownership exactly where it
                # was.
                w.hide()
                w.deleteLater()

    def update_stage(self, stage: str, sections: list):
        """Called on the UI thread. Empty sections hides the tracker."""
        if not sections:
            self.setVisible(False)
            return

        current_i = next((i for i, sec in enumerate(sections) if sec.get("current")), None)
        label = ""
        for sec in sections:
            if sec.get("current"):
                label = sec.get("label") or sec.get("key") or ""
                break
        if not label and stage:
            label = str(stage).replace("_", " ").title()
        self._name.setText(label)
        self._count.setText(
            f"{current_i + 1} of {len(sections)}" if current_i is not None
            else f"{len(sections)} stages")

        self._clear_bar()
        for i, sec in enumerate(sections):
            seg = QLabel("")
            seg.setFixedHeight(4)
            seg.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            if current_i is not None and i == current_i:
                colour = self.HERE
            elif current_i is not None and i < current_i:
                colour = self.DONE
            elif sec.get("total") and sec.get("done") == sec.get("total"):
                # finished, but the advisor has doubled back to an earlier stage
                colour = self.DONE
            else:
                colour = self.TODO
            seg.setStyleSheet(f"background:{colour}; border-radius:2px;")
            self._bar.addWidget(seg)
        self.setVisible(True)


class _PanelScroll(QScrollArea):
    """The compliance panel's scroller, sized by its contents.

    A plain QScrollArea reports a small fixed sizeHint, which would make the
    panel a stub. This one asks the content how tall it wants to be and only
    caps that at `setMaximumHeight`, so the panel is exactly as tall as it needs
    to be until it would run off the screen - and only then does it scroll.
    """

    # The scroll handle's length, in pixels, everywhere in the widget. Fixed
    # rather than proportional so the checklist's bar and the summary card's
    # are the same object to look at - see the stylesheet below.
    HANDLE_H = 34
    # Top and bottom margin in the QScrollBar:vertical rule below. The handle
    # slides in what is left, so the two have to agree - _pin_handle takes the
    # track length from here.
    BAR_MARGIN = 12
    # The bar's width, which is also the handle's. The corner radius is half
    # of it, so the handle is a capsule at any width.
    BAR_W = 6

    def __init__(self, parent=None):
        super().__init__(parent)
        # Set False while the idle page is up. Hiding the bar was never
        # enough - the wheel still scrolled, and the header slid off the top
        # of a card that had nothing below it to reach.
        self._scrollable = True
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.viewport().setAutoFillBackground(False)
        # A slim bar, and only when there is something to scroll. It was taken
        # away entirely for a while; compliance asked for it back, styled like
        # the one on the summary card - narrow, rounded, no arrow buttons and
        # no track, so it reads as a position marker rather than a control.
        #
        # THE HANDLE IS A FIXED LENGTH. Left to itself Qt sizes it as the
        # share of the content that fits, so the summary card's 113 finished
        # checks got a stub and a nine-row stage got a bar down most of the
        # panel - two very different-looking controls out of one stylesheet,
        # which is what Bilal reported. See _pin_handle for how: `max-height`
        # here does NOT do it, measured - Qt honours min-height on the handle
        # and ignores max-height, so 20 rows still drew a 143px handle.
        #
        # It costs the one thing a proportional handle tells you - roughly how
        # much more there is below - and compliance chose consistency.
        self.setStyleSheet(
            "QScrollArea { background:transparent; border:none; }"
            # Inset from the edge, not flush against it. At margin-right 0 the
            # bar ran into the card's 18px rounded corner and its ends looked
            # sheared off - which is the "distorted" part. 5px of clearance and
            # a deeper top/bottom margin give it room to read as a capsule.
            f"QScrollBar:vertical {{ background:transparent; width:{self.BAR_W}px;"
            f" margin:{self.BAR_MARGIN}px 5px {self.BAR_MARGIN}px 0;"
            f" border:none; }}"
            # Translucent rather than a flat grey: it sits over white here and
            # over the very faint lilac of an open disclosure there, and one
            # opaque colour cannot suit both.
            f"QScrollBar::handle:vertical {{ background:rgba(26,24,46,0.20);"
            f" border-radius:{self.BAR_W // 2}px;"
            f" min-height:{self.HANDLE_H}px; }}"
            "QScrollBar::handle:vertical:hover"
            " { background:rgba(107,78,255,0.55); }"
            "QScrollBar::handle:vertical:pressed"
            " { background:rgba(107,78,255,0.75); }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical"
            " { height:0; width:0; border:none; background:transparent; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical"
            " { background:transparent; }")
        # Re-pin AFTER the event-loop turn, not during it. QScrollArea sets
        # pageStep to the viewport height as part of its own bookkeeping, and
        # that happens after rangeChanged and after resizeEvent - so pinning
        # inline was immediately overwritten and the handle stayed
        # proportional. Owned by this widget, never a free-standing
        # singleShot: one of those outlived its panel and took the process
        # down with it.
        self._pin_timer = QTimer(self)
        self._pin_timer.setSingleShot(True)
        self._pin_timer.timeout.connect(self._pin_handle)
        self.verticalScrollBar().rangeChanged.connect(
            lambda *_: self._pin_timer.start(0))

    def _pin_handle(self):
        """Hold the scroll handle at HANDLE_H pixels, whatever the content.

        Qt derives the handle's length from pageStep:

            handle = track * pageStep / (range + pageStep)

        so pageStep is the only honest lever - `max-height` in the stylesheet
        is ignored for this subcontrol, which is why the first attempt at this
        changed nothing. Rearranged for the length we want:

            pageStep = HANDLE_H * range / (track - HANDLE_H)

        pageStep also decides how far a click on the empty track jumps. On a
        6px-wide indicator nobody clicks the track, and the wheel uses
        singleStep, so that is the whole cost.
        """
        bar = self.verticalScrollBar()
        rng = bar.maximum() - bar.minimum()
        if rng <= 0:
            return                       # nothing to scroll; no handle to size
        # The groove, not the widget: the stylesheet margins above and below
        # are not part of the track the handle slides in.
        track = bar.height() - self.BAR_MARGIN * 2
        if track <= self.HANDLE_H:
            return                       # too short to hold a fixed handle
        want = max(1, round(self.HANDLE_H * rng / (track - self.HANDLE_H)))
        if bar.pageStep() != want:
            bar.setPageStep(want)

    def resizeEvent(self, ev):
        # The track length changed, so the pageStep that produced HANDLE_H no
        # longer does.
        super().resizeEvent(ev)
        self._pin_timer.start(0)
        # ...and nothing inside may be laid out wider than the space there
        # is. setWidgetResizable grows the content to fill the viewport but
        # will not shrink it below its minimum, so a single un-wrapped label
        # can set a floor for the whole column and every card beside it gets
        # clipped at the edge - measured at 409px of content in a 340px
        # panel. The captions are wrapped now; this is the guard that stops
        # the next one doing it again.
        w = self.widget()
        if w is not None:
            w.setMaximumWidth(self.viewport().width())

    def sizeHint(self):
        # The panel drives the height through its `panelHeight` property, which
        # sets minimum == maximum; report that so the layout agrees with the
        # animation instead of pulling against it.
        w = self.widget()
        if w is None:
            return super().sizeHint()
        fixed = self.maximumHeight()
        h = w.sizeHint().height()
        return QSize(w.sizeHint().width(),
                     fixed if 0 < fixed < 16777215 else h)

    def minimumSizeHint(self):
        # Deliberately small: the panel must be allowed to scroll rather than
        # force the window taller than the screen.
        return QSize(0, 0)

    def set_scrollable(self, allowed):
        """Turn the wheel AND the bar off entirely, and go back to the top.

        The idle page is a status chip, one sentence and three figures. There
        is nothing below the fold, so a bar over it is always wrong and the
        wheel has nowhere to go - hiding the bar alone was never enough,
        because the header still slid off the top.
        """
        self._scrollable = bool(allowed)
        super().setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if allowed
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        if not allowed:
            self.verticalScrollBar().setValue(0)

    def wheelEvent(self, ev):
        """Ignore the wheel unless there is somewhere to go.

        Qt scrolls a QScrollArea whose range is a couple of pixels - which is
        layout rounding, not content - and it does not stop at a range of
        zero either, it just hands the event on. Both end up moving a panel
        that had nothing to show, so both are refused here.
        """
        if not self._scrollable or self.verticalScrollBar().maximum() <= 0:
            ev.ignore()
            return
        super().wheelEvent(ev)


class _AlertScroll(_PanelScroll):
    """_PanelScroll, but as tall as its contents rather than always full.

    The compliance panel is a fixed-height card and wants the parent's
    sizeHint to be the cap. This column is hidden when empty and holds one
    card most of the time, so taking the cap would make an empty-looking
    column the height of the screen. It takes the smaller of the two.
    """

    def sizeHint(self):
        w = self.widget()
        if w is None:
            return super().sizeHint()
        cap = self.maximumHeight()
        h = w.sizeHint().height()
        if 0 < cap < 16777215:
            h = min(h, cap)
        return QSize(w.sizeHint().width(), h)


def build_crisis_card(msg: dict, compact: bool = False) -> QFrame:
    """The customer-safety card. One builder, used by both columns.

    Module level on purpose. It carries the compliance-approved script,
    the 999 escalation bar and a grid that took two attempts to line up;
    a second copy in the other panel would drift, and the drifted one
    would be the one on screen during a disclosure.

    `compact` drops the five-sentence script and nothing else - the 999 bar,
    the heading and all three helplines stay exactly as they are. It is used
    only when a Q17 correction is also on screen and a short screen cannot
    hold both, which is a later moment in the call than the disclosure: the
    script has been read by then, and what the advisor still needs off this
    card is the numbers. Never on a first appearance.

    The sentence that stands in its place is APPROVED WORDING too - Bilal
    signed it off on 2026-09-11, having been shown exactly what the card
    keeps and what it drops. Like the script itself it is not ours to
    reword: tests/test_advisor_alerts_panel.py holds its own copy and
    compares the two, so an edit here fails the suite rather than reaching
    a call.
    """
    CONDENSED_LINE = ("Support signposted. These numbers stay here for the "
                      "rest of the call.")
    card = QFrame()
    card.setObjectName("crisis")
    card.setStyleSheet(
        "QFrame#crisis { background:#B3170B; border-radius:12px; }")
    col = QVBoxLayout(card)
    col.setContentsMargins(15, 13, 15, 14)
    col.setSpacing(8)

    cap = QLabel("CUSTOMER SAFETY")
    cap.setStyleSheet(
        f"background:transparent; font-family:{FF}; font-size:10px;"
        " font-weight:800; color:#FFD9D4; letter-spacing:1.4px;")
    col.addWidget(cap)

    # 999 gets its own bar, above the script, because the approved rule
    # says immediate risk must show it "prominently" - and because it is an
    # action to take, not words to say. Sent only when the server judges
    # the risk immediate, so the panel keeps no copy of that policy.
    escalation = (msg.get("escalation") or "").strip()
    if escalation:
        bar = QFrame()
        bar.setObjectName("escalate")
        bar.setStyleSheet(
            "QFrame#escalate { background:#7A0A02; border-radius:8px; }")
        bl = QVBoxLayout(bar)
        bl.setContentsMargins(11, 8, 11, 9)
        bl.setSpacing(0)
        bl.addWidget(wrapped_label(
            escalation,
            f"background:transparent; font-family:{FF}; font-size:12px;"
            " font-weight:800; color:#FFFFFF; letter-spacing:0.3px;"))
        col.addWidget(bar)

    line = wrapped_label(
        CONDENSED_LINE if compact else (msg.get("line") or ""),
        f"background:transparent; font-family:{FF}; font-size:13px;"
        " font-weight:700; color:#FFFFFF;")
    col.addWidget(line)

    # One grid, not a row each: a grid sizes the name column once from the
    # widest name, so every number starts at the same x. Rows of their own
    # meant "Immediate risk to life" pushed its own number out of line with
    # the three above it.
    res_grid = QGridLayout()
    res_grid.setHorizontalSpacing(8)
    res_grid.setVerticalSpacing(8)
    res_grid.setContentsMargins(0, 0, 0, 0)
    res_grid.setColumnStretch(1, 1)
    for r, res in enumerate(msg.get("resources") or []):
        name = QLabel(str(res.get("name", "")))
        name.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:12px;"
            " font-weight:800; color:#FFFFFF;")
        res_grid.addWidget(name, r, 0, Qt.AlignmentFlag.AlignTop)
        res_grid.addWidget(wrapped_label(
            str(res.get("detail", "")),
            f"background:transparent; font-family:{FF}; font-size:12px;"
            " font-weight:600; color:#FFE4E0;"), r, 1)
    if res_grid.rowCount():
        col.addLayout(res_grid)

    quote = (msg.get("evidence") or "").strip()
    if quote:
        col.addWidget(wrapped_label(
            "\u201c" + quote[:140] + "\u201d",
            f"background:transparent; font-family:{FF}; font-size:11px;"
            " font-weight:400; color:#FFC9C2; font-style:italic;"))

    return card


class AdvisorAlertsPanel(QFrame):
    """The left column: things that cannot be taken back once said.

    Deliberately NOT part of ComplianceAlertPanel. That panel is a checklist -
    a list of what is still to do, which the advisor works through at their
    own pace. This is the opposite kind of thing, and mixing them weakens
    both: a "do not say this" buried in a list of "you still need to ask
    this" reads as one more item rather than a stop sign.

    Narrower than the checklist at 300px against 340px, because a warning is
    one line and a checklist row is not, and because two full-width columns
    is 680px of a screen that also has Aryza and a browser on it.

    Hidden entirely when empty, and it fades rather than snapping - a red
    card appearing instantly in the corner of the eye reads as a glitch.
    """

    WIDTH = 300
    FADE_MS = 220

    def __init__(self):
        super().__init__()
        self.setObjectName("alertsPanel")
        self.setFixedWidth(self.WIDTH)
        self.setStyleSheet(
            "QFrame#alertsPanel { background:transparent; }")
        self.setSizePolicy(QSizePolicy.Policy.Fixed,
                           QSizePolicy.Policy.Minimum)

        # The cards live in a body widget inside a scroller, not directly on
        # the frame. Without it this column had no scrollbar at all - it grew
        # until it ran off the bottom of the screen, and the only defence was
        # to THROW CARDS AWAY until it fitted. A vulnerability disclosure
        # opens eight follow-ups at once and a Q17 correction is two cards on
        # its own, so on 16 Sep Bilal got a column cut off mid-card with "+1
        # more to put right" where the second repair should have been. Now it
        # scrolls and nothing is discarded.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._body = QWidget()
        self._body.setObjectName("alertsBody")
        self._body.setStyleSheet(
            "QWidget#alertsBody { background:transparent; }")
        self._scroll = _AlertScroll()
        self._scroll.setWidget(self._body)
        self._scroll.setSizePolicy(QSizePolicy.Policy.Fixed,
                                   QSizePolicy.Policy.Minimum)
        outer.addWidget(self._scroll)

        self._lay = QVBoxLayout(self._body)
        # Room on the right for the scrollbar, so a card's rounded corner and
        # the bar are never on top of one another.
        self._lay.setContentsMargins(0, 0, self._scroll.BAR_W + 5, 0)
        self._lay.setSpacing(10)
        self._lay.setAlignment(Qt.AlignmentFlag.AlignTop)

        # The safety card lives here now, above the warnings: it is the one
        # thing on either column that a silent trial does not hide.
        self._crisis_box = QVBoxLayout()
        self._crisis_box.setContentsMargins(0, 0, 0, 0)
        self._crisis_box.setSpacing(0)
        self._lay.addLayout(self._crisis_box)

        # Corrections sit above the reminders. An advisor who has just
        # invented a figure does not need to be told, underneath, not to
        # invent figures.
        self._action_box = QVBoxLayout()
        self._action_box.setContentsMargins(0, 0, 0, 0)
        self._action_box.setSpacing(8)
        self._lay.addLayout(self._action_box)

        # Critical checks the advisor has moved past without doing. Below
        # the corrections - a breach that has already happened outranks a
        # question still to ask - and above the standing reminders.
        self._open_crit_box = QVBoxLayout()
        self._open_crit_box.setContentsMargins(0, 0, 0, 0)
        self._open_crit_box.setSpacing(8)
        self._lay.addLayout(self._open_crit_box)
        self._open_crit_key = None

        self._warn_box = QVBoxLayout()
        self._warn_box.setContentsMargins(0, 0, 0, 0)
        self._warn_box.setSpacing(0)
        self._lay.addLayout(self._warn_box)

        self._crisis_shown = False
        # True while cards are being rebuilt, and while the fit pass is
        # running. Adding a widget resizes the panel, resizeEvent calls
        # _fit, and _fit trims by rebuilding - so without this the two
        # run inside one another and the layout ends up holding a
        # different set of cards from the one either pass believes in.
        self._busy = False
        # Armed by _restyle when the column first appears, spent by
        # _reveal once _fit has settled. Fading while the layout is
        # still moving is what made the panel look broken for a second.
        self._needs_fade = False
        self._reveal_timer = QTimer(self)
        self._reveal_timer.setSingleShot(True)
        self._reveal_timer.timeout.connect(self._reveal)
        # One more measurement after the layout has really settled - see
        # _recheck_height. Owned by the panel, never a free-standing
        # singleShot: one of those outlived its panel and took the process
        # down with it.
        self._recheck_timer = QTimer(self)
        self._recheck_timer.setSingleShot(True)
        self._recheck_timer.timeout.connect(self._recheck_height)
        self._rechecks_left = 0
        self._crisis_msg = None        # kept, so it can be rebuilt shorter
        self._crisis_compact = False
        self._action_key = None        # what is on screen, to avoid rebuilding
        self._action_items = []        # every correction we were sent
        # The one-minute cards: a timer each while they are up, and the ids
        # whose minute has already passed. The server keeps sending those
        # rows - the finding is permanent and it cannot know what the advisor
        # has had time to read - so without this they would come straight
        # back on the next message.
        self._expiry_timers = {}
        self._expired_actions = set()
        # Which message each card first arrived in - newest goes on top.
        self._card_order = {}
        self._card_batch = 0
        self._shown_actions = 0        # ...and how many fit
        self._logged_cards = {}        # what the log last said was on screen
        self._warn_key = None          # what is on screen, to avoid rebuilding
        self._warn_items = []          # everything we were sent
        self._shown_warnings = 0       # ...and how many fit

        # Fade, not a snap. Opacity rather than width: animating the width
        # would reflow the whole window on every frame, and the panel sits in
        # a layout that resizes the (frameless) window to fit.
        self._fx = QGraphicsOpacityEffect(self)
        self._fx.setOpacity(1.0)
        self.setGraphicsEffect(self._fx)
        self._fade = QPropertyAnimation(self._fx, b"opacity", self)
        self._fade.setDuration(self.FADE_MS)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        # The effect is only ON while it is doing something - fading in. At
        # full opacity it changes nothing a person can see, but the column
        # was being drawn THROUGH it, and that drawing was stale: measured 1
        # Oct, a correction card laid out at exactly 153px in a 153px column
        # came out with its top border and last line cut off on most runs,
        # and whole on the rest - the same pixels the effect-free drawing
        # gives every time. It stayed cut until something else repainted the
        # column, which is the "it fixed itself after a while" Bilal reported.
        self._fade.finished.connect(self._fade_done)
        self._fx.setEnabled(False)

        self.setVisible(False)

    def _fade_done(self):
        try:
            if self._fx.opacity() >= 0.999:
                self._fx.setEnabled(False)
        except RuntimeError:
            pass                      # the panel went away mid-fade

    # ── what is in it ────────────────────────────────────────────────────

    def has_content(self):
        # _open_crit_box was missing from this list, and it is the whole
        # reason the column failed to appear on 16 Sep when a client said
        # they were suicidal. The criticals were built, added and shown - and
        # then _restyle asked this whether there was anything to show, was
        # told no, and hid the column with the cards inside it.
        #
        # It only ever LOOKED like it worked because a Q17 correction usually
        # arrives alongside: that fills _action_box, which IS on this list, so
        # the column appeared and the criticals came up with it. A disclosure
        # on its own, with no correction, showed nothing at all.
        return (self._crisis_box.count() > 0 or self._action_box.count() > 0
                or self._open_crit_box.count() > 0
                or self._warn_box.count() > 0)

    def _reveal(self):
        """Fade in, now that nothing is moving any more."""
        try:
            if not self._needs_fade or not self.isVisible():
                return
        except RuntimeError:
            return                    # the panel went away while we waited
        self._needs_fade = False
        self._fade.stop()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()

    def _fit(self):
        """No wrapped label shorter than the text it holds, and no card
        below the bottom of the screen.

        Reached from resizeEvent as well as from each rebuild, and every
        addWidget causes a resize - so this refuses to run inside a rebuild
        rather than trimming a layout that is halfway through being built.
        Nothing is lost by returning: each rebuild calls _fit() when done.
        """
        if self._busy:
            return
        self._busy = True
        try:
            self._fit_now()
        finally:
            self._busy = False
        # One turn of the event loop later, so the window has taken its new
        # size before the first frame of the fade is drawn.
        #
        # A timer OWNED by this panel, not a free-standing singleShot. The
        # free one keeps firing after the panel's C++ side has been
        # destroyed, and touching a deleted QGraphicsEffect from it takes
        # the process down rather than raising - which is exactly what it
        # did: the whole widget suite died partway through, on a test that
        # passed perfectly well on its own. Owned, it dies with the panel.
        self._reveal_timer.start(0)
        # ...and look once more once Qt has actually laid the column out.
        # The three passes above run synchronously against sizes Qt has not
        # committed to yet; in the running app the real geometry arrives a
        # turn later, and a pin made before it leaves the column short - a
        # safety card cut off mid-sentence with half the screen empty below
        # it, which is what Bilal photographed on 17 Sep.
        self._rechecks_left = 2
        self._recheck_timer.start(0)

    def _recheck_height(self):
        """Re-pin if the settled layout wants a different height.

        Bounded twice over: it stops when the number stops changing, and it
        will not run more than _rechecks_left times whatever happens. This is
        the UI thread, so a loop here freezes the advisor's widget rather
        than merely looking wrong.
        """
        try:
            if self._busy or self._rechecks_left <= 0 or not self.isVisible():
                return
        except RuntimeError:
            return                    # the panel went away while we waited
        self._rechecks_left -= 1
        want = max(0, min(self._body.sizeHint().height(), self._room()))
        if want == self._scroll.maximumHeight():
            return                    # settled; nothing to do
        self._scroll.setMinimumHeight(want)
        self._scroll.setMaximumHeight(want)
        self._relayout()
        if self._rechecks_left > 0:
            self._recheck_timer.start(0)

    #: passes of grow-then-pin. Two is enough in every measured case; the
    #: third is there so a pathological card cannot leave the column short.
    FIT_PASSES = 3

    def _fit_now(self):
        """Grow the wrapped labels, then pin the scroller to what they need.

        Repeated, because the two depend on each other. A label cannot know
        its height until it has a width, it has no width until the scroller
        has been given a height, and the scroller's height comes from the
        labels. Run once through, the column pinned 369px for content that
        wanted 440 and stayed there - the resize that would have corrected it
        calls _fit, and _fit refuses to run inside itself, by design.

        THE COLUMN IS CAPPED AT THE SCREEN AND SCROLLS PAST IT, rather than
        discarding cards until it fits. It used to trim: reminders off the
        bottom first, then corrections down to one, then the safety card's
        approved script rewritten short. Every one of those was a real loss,
        and the last two happen at the worst moment of a call - a disclosure
        that opens eight follow-ups, or a second manipulation while the
        advisor is still repairing the first. Bilal saw both on 16 Sep: cards
        cut off at the screen edge, and "+1 more to put right" standing where
        a repair he needed the words for should have been. A scrollbar was
        the answer all along; this column simply never had one.

        The height is PINNED, not merely capped. A QScrollArea reports a
        small fixed sizeHint of its own and the layout item takes that rather
        than the override - measured at 11x0, which made the whole column
        vanish. Setting minimum AND maximum leaves the layout nothing to
        decide: as tall as the cards, or as tall as the screen, whichever is
        less.
        """
        for _ in range(self.FIT_PASSES):
            self._relayout()
            for lab in self.findChildren(QLabel):
                if not lab.wordWrap() or not lab.text().strip():
                    continue
                w = lab.width()
                if w <= 0:
                    continue
                need = lab.heightForWidth(w)
                if need > lab.minimumHeight():
                    lab.setMinimumHeight(need)
            want = max(0, min(self._body.sizeHint().height(), self._room()))
            if (want == self._scroll.maximumHeight()
                    and want == self._scroll.minimumHeight()):
                break                 # settled; another pass changes nothing
            self._scroll.setMinimumHeight(want)
            self._scroll.setMaximumHeight(want)
        self._relayout()

    def _relayout(self):
        for lay in (self._lay, self.layout()):
            if lay is not None:
                lay.invalidate()
                lay.activate()
        self._body.adjustSize()
        self.adjustSize()

    def resizeEvent(self, ev):
        # A label has no width until the layout has placed it, so the heights
        # can only be right after a resize - not when the card was built.
        super().resizeEvent(ev)
        self._fit()

    def _restyle(self):
        """Show or hide the whole column, fading in when it first appears."""
        want = self.has_content()
        if want and not self.isVisible():
            # Visible, but at zero opacity: a hidden widget is not laid out,
            # so it cannot be measured, and measuring is what _fit does next.
            # The fade is armed rather than started - see _reveal, called at
            # the end of _fit once the geometry has stopped moving.
            self._fx.setOpacity(0.0)
            self._fx.setEnabled(True)
            self.setVisible(True)
            self._fade.stop()
            self._needs_fade = True
        elif not want and self.isVisible():
            # No fade out. The column vanishing is always the end of a call or
            # a stage moving on, and a lingering ghost of a safety card is
            # worse than an abrupt one.
            self.setVisible(False)
        self.updateGeometry()

    # ── the do-not-say warnings ──────────────────────────────────────────

    MAX_WARNINGS = 4

    def set_warnings(self, warnings):
        """Replace the warnings for the section the call is in.

        Capped at four. AFFORDABILITY alone carries 23, and a column of 23
        prohibitions is a column nobody reads - the same reason the missing-
        parts line stops at three. Critical first, then the rest.
        """
        items = [w for w in (warnings or [])
                 if isinstance(w, dict) and (w.get("text") or "").strip()]
        key = tuple(w.get("id") or w["text"] for w in items)
        if key == self._warn_key:
            return                      # unchanged; do not rebuild and flicker
        self._warn_key = key
        self._warn_items = items
        was, self._busy = self._busy, True
        try:
            self._render_warnings(self.MAX_WARNINGS)
        finally:
            self._busy = was
        self._restyle()
        self._fit()

    def _render_warnings(self, limit):
        """Rebuild the warning card showing at most `limit` of them."""
        while self._warn_box.count():
            it = self._warn_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        # Floors at zero, not one. With corrections above them there
        # are columns that only fit once the reminders are gone, and a
        # floor of one made those impossible to fit at all.
        self._shown_warnings = max(0, int(limit))
        if self._warn_items and self._shown_warnings:
            card = self._warning_card(self._warn_items, self._shown_warnings)
            self._warn_box.addWidget(card)
            # A widget built without a parent starts hidden, and adding it to
            # a layout does not reliably show it. It bit here exactly as it
            # bit the safety card: the rebuilt card existed, every "is it
            # there?" check passed, and nothing was on screen.
            card.show()

    def _room(self):
        """How tall this column may be on the screen it is actually on.

        The screen the WINDOW is on, not the primary one - an advisor on a
        second monitor was getting the wrong ceiling once already.
        """
        win = self.window()
        scr = (win.screen() if win is not None else None) \
            or QApplication.primaryScreen()
        avail = scr.availableGeometry().height() if scr is not None else 900
        return max(240, avail - 40)

    def clear_warnings(self):
        self.set_warnings([])

    # Was 2, with "+N more to put right" underneath. Bilal, 16 Sep: "it
    # shows +1 instead, all should be displayed there". He is right - the
    # card carries the WORDS TO SAY, so a hidden one is a repair the advisor
    # cannot make. The cap existed because this column could not scroll; it
    # can now, so the ceiling is only a guard against an absurd number of
    # cards pushing the real one off the top.
    MAX_ACTIONS = 12

    def set_trigger_actions(self, rows):
        """Corrections for triggers that have already fired.

        Most stay until the advisor puts the thing right. Two cannot be put
        right at all - saying a guideline figure out loud, and working the
        figures towards an IVA target - and compliance asked on 2026-09-15
        that those show for a minute and then come off the live screen. The
        server marks them with `auto_clear_seconds`; which ones they are is
        its business, not the widget's.

        The FINDING is never removed either way. This is the advisor's screen,
        not the audit record.
        """
        items = [r for r in (rows or [])
                 if isinstance(r, dict) and (r.get("message") or "").strip()]
        items = [r for r in items if self._card_key(r) not in
                 self._expired_actions]
        # NEWEST ON TOP. Bilal, 2026-10-01 (ref444): "If there are multiple
        # cards on screen, the latest card should always appear at the top."
        # The server sends them worst first, then by name, so a new card could
        # land anywhere in the list. Each card is numbered by the message it
        # first arrived in; newer numbers go first, and cards that arrived
        # together keep the server's order among themselves. Only the order
        # of the correction cards changes - nothing about how they look.
        fresh = [r for r in items if self._card_key(r) not in self._card_order]
        if fresh:
            self._card_batch += 1
            for r in fresh:
                self._card_order[self._card_key(r)] = self._card_batch
        sent = {self._card_key(r): i for i, r in enumerate(items)}
        items = sorted(items, key=lambda r: (-self._card_order[self._card_key(r)],
                                             sent[self._card_key(r)]))
        key = self._actions_key(items)
        if key == self._action_key:
            return                      # unchanged; do not rebuild and flicker
        self._action_key = key
        self._action_items = items
        self._arm_expiries(items)
        was, self._busy = self._busy, True
        try:
            self._render_actions(self.MAX_ACTIONS, why="server")
        finally:
            self._busy = was
        self._restyle()
        self._fit()
        # ...and back to the top whenever a NEW card fires, so the advisor who
        # had scrolled down sees it at once (Bilal, same day). Only for a new
        # card: a card going away or being re-sent leaves the scroll alone,
        # and the column still scrolls by hand exactly as before.
        if fresh:
            self._scroll.verticalScrollBar().setValue(0)

    def _render_crisis(self, compact):
        """Rebuild the safety card at full length or condensed."""
        if self._crisis_msg is None or compact == self._crisis_compact:
            return
        while self._crisis_box.count():
            it = self._crisis_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._crisis_compact = compact
        card = build_crisis_card(self._crisis_msg, compact)
        self._crisis_box.addWidget(card)
        # A widget built without a parent starts hidden, and adding it to a
        # layout does not reliably show it. This bit here once already.
        card.show()
        _smooth_fonts(card)

    def _render_actions(self, limit, why="refit"):
        """Rebuild the correction cards showing at most `limit` of them."""
        while self._action_box.count():
            it = self._action_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        # Never none. An advisor mid-repair losing the script off the screen
        # is worse than being shown only the worst of two.
        #
        # ...and never more than there ARE. This counted the limit rather than
        # the cards, which was harmless while the limit was 2 and always
        # reached, and wrong the moment the cap went up to 12: five
        # corrections reported twelve on screen, and the "+N more" line below
        # is worked out from this number.
        self._shown_actions = (min(max(1, int(limit)), len(self._action_items))
                               if self._action_items else 0)
        for row in self._action_items[:self._shown_actions]:
            card = self._action_card(row)
            self._action_box.addWidget(card)
            # A widget built without a parent starts hidden, and adding it to
            # a layout does not reliably show it. It bit the safety card and
            # it bit the warnings: everything exists, nothing is on screen.
            card.show()
        rest = len(self._action_items) - self._shown_actions
        if rest > 0:
            more = QLabel(f"+{rest} more to put right")
            more.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:10.5px;"
                " font-weight:700; color:#8A1008;")
            self._action_box.addWidget(more)
            more.show()
        self._log_cards(self._action_items[:self._shown_actions], why)

    def _log_cards(self, rows, why):
        """One timestamped line whenever a correction card appears or goes.

        REF545, 25 Sep: Bilal saw one card "flash for a second" and two land
        40-50 seconds after the breach, where the server record says 10s and
        29s. His widget.log could settle neither - it had no clock on any line
        and never said a card was drawn or taken down, so the only record of
        what the advisor saw was the advisor's memory. `why` says who changed
        it: the server's message, the card's own minute running out, a new
        call, or a refit to the screen. Ids only - never the quote, which is
        the customer's words.
        """
        now = {self._card_key(r): r for r in rows}
        before = self._logged_cards
        for k, r in now.items():
            if k not in before:
                print(f"[cards] {_stamp()} SHOWN {k[0]} #{k[1] or 1} "
                      f"({r.get('severity') or '-'}; {why})")
        for k in before:
            if k not in now:
                print(f"[cards] {_stamp()} GONE  {k[0]} #{k[1] or 1} ({why})")
        self._logged_cards = now

    @classmethod
    def _actions_key(cls, rows):
        """What is on screen, card by card, WORDS included.

        It was the ids alone, so a card whose words changed was never
        redrawn. ref444 (1 Oct): the client gave new gas and electricity
        figures and the server updated the card in place - same id, new
        script - which the widget would have gone on showing with the old
        figures. The words are compared too; volatile fields are not, so the
        server re-sending an unchanged card still does nothing.
        """
        return tuple((cls._card_key(r), r.get("message"), r.get("script"),
                      r.get("action")) for r in rows)

    @staticmethod
    def _card_key(row):
        """What makes one card different from another.

        The trigger id AND which occurrence it is. On the id alone, an
        advisor who made the same mistake twice would see the warning once:
        the first card times out, its id is remembered as expired, and the
        server's second finding is filtered straight back out. Compliance
        want the second one shown and recorded separately.
        """
        return (row.get("id") or row.get("message"), row.get("occurrence"))

    def _arm_expiries(self, items):
        """Start the one-minute clock on any card that clears itself.

        One timer per card, owned by this panel. A free-standing
        QTimer.singleShot outlived its panel once and took the process down,
        so nothing here is allowed to be one.
        """
        for row in items:
            secs = row.get("auto_clear_seconds")
            rid = self._card_key(row)
            # `is None`, not a truth test: a card with no clock is one the
            # server left the field off, and 0 is a real duration meaning
            # "immediately". `if not secs` treated the two the same.
            if secs is None or rid in self._expiry_timers:
                continue
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda _rid=rid: self._expire_action(_rid))
            t.start(int(secs) * 1000)
            self._expiry_timers[rid] = t

    def _expire_action(self, rid):
        """Its minute is up: off the screen, and it does not come back.

        Remembered in `_expired_actions` because the server keeps sending the
        row - the finding is permanent and it has no idea what the advisor
        has already had time to read. Without that memory the card would
        reappear on the very next message.
        """
        try:
            self._expired_actions.add(rid)
            t = self._expiry_timers.pop(rid, None)
            if t is not None:
                t.stop()
        except RuntimeError:
            return      # the panel's C++ side has gone; nothing to redraw
        left = [r for r in self._action_items
                if self._card_key(r) != rid]
        if len(left) == len(self._action_items):
            return
        self._action_items = left
        self._action_key = self._actions_key(left)
        was, self._busy = self._busy, True
        try:
            self._render_actions(self.MAX_ACTIONS, why="its minute ran out")
        finally:
            self._busy = was
        self._restyle()
        self._fit()

    def clear_trigger_actions(self):
        """New call, clean slate. Not a way to dismiss one mid-call."""
        for t in self._expiry_timers.values():
            t.stop()
        self._expiry_timers = {}
        self._expired_actions = set()
        self._card_order = {}
        self._card_batch = 0
        self._action_key = None
        self._action_items = []
        self._shown_actions = 0
        while self._action_box.count():
            it = self._action_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._log_cards([], "new call")

    def set_open_criticals(self, rows):
        """Critical checks left behind when the panel moved on.

        The panel follows the conversation now, so a critical the advisor
        skipped leaves the screen with its stage and never comes back. These
        travel instead - ALL of them, because compliance were explicit that
        if several are live "they should all remain available in the same
        popup area, with scrolling if needed so none are lost".

        No cap, deliberately. The panel scrolls; that is what scrolling is
        for. A "+2 more" line here would be hiding a critical, which is the
        one thing this exists to stop.
        """
        rows = [r for r in (rows or [])
                if isinstance(r, dict) and (r.get("label") or "").strip()]
        key = tuple(r.get("id") or r["label"] for r in rows)
        if key == self._open_crit_key:
            return                      # unchanged; do not rebuild and flicker
        self._open_crit_key = key
        was, self._busy = self._busy, True
        try:
            while self._open_crit_box.count():
                it = self._open_crit_box.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.hide()
                    w.deleteLater()
            for r in rows:
                card = self._open_critical_card(r)
                self._open_crit_box.addWidget(card)
                # A widget built without a parent starts hidden, and adding
                # it to a layout does not reliably show it. This has bitten
                # the safety card and the warnings already.
                card.show()
        finally:
            self._busy = was
        self._restyle()
        self._fit()

    def clear_open_criticals(self):
        self._open_crit_key = None
        self.set_open_criticals([])

    def _open_critical_card(self, row):
        """One critical still outstanding, and where it was left."""
        card = QFrame()
        card.setObjectName("openCritCard")
        card.setStyleSheet(
            "QFrame#openCritCard { background:#FFF7F6;"
            " border:1px solid #E9A79F; border-left:3px solid #D93025;"
            " border-radius:12px; }")
        col = QVBoxLayout(card)
        col.setContentsMargins(14, 11, 14, 12)
        col.setSpacing(6)

        where = QLabel((row.get("section_label") or "").upper())
        where.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:9px;"
            " font-weight:800; color:#B4736C; letter-spacing:1.1px;")
        col.addWidget(where)

        title = QLabel(row.get("label") or "")
        title.setWordWrap(True)
        title.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:12.5px;"
            " font-weight:800; color:#7A130A;")
        col.addWidget(title)

        prompt = (row.get("prompt") or "").strip()
        if prompt:
            say = QLabel(prompt)
            say.setWordWrap(True)
            say.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:11.5px;"
                " color:#9A4238;")
            col.addWidget(say)

        for part in (row.get("missing_parts") or [])[:3]:
            bullet = QLabel(f"•  {part}")
            bullet.setWordWrap(True)
            bullet.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:11px;"
                " color:#9A4238;")
            col.addWidget(bullet)
        _smooth_fonts(card)
        return card

    def _action_card(self, row):
        """One correction: what went wrong, and the words that repair it."""
        critical = row.get("severity") == "critical"
        edge = "#D93025" if critical else "#E8A33D"
        wash = "#FDECEA" if critical else "#FEF6E7"
        ink = "#7A130A" if critical else "#6B4708"
        quiet = "#9A4238" if critical else "#8A6C3A"

        card = QFrame()
        card.setObjectName("actionCard")
        card.setStyleSheet(
            f"QFrame#actionCard {{ background:{wash};"
            f" border:1px solid {edge}; border-left:3px solid {edge};"
            " border-radius:12px; }")
        col = QVBoxLayout(card)
        col.setContentsMargins(14, 12, 14, 13)
        col.setSpacing(8)

        # The I&E panel's clarification popups (Bilal, 15 Oct) carry their
        # own title - "Income clarification required" - in the same place
        # and style; every other card reads exactly as before.
        title = str(row.get("title") or "").strip()
        cap = QLabel(title.upper() if title else
                     ("PUT THIS RIGHT NOW" if critical else "PUT THIS RIGHT"))
        cap.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:10px;"
            f" font-weight:800; color:{edge}; letter-spacing:1.4px;")
        col.addWidget(cap)

        col.addWidget(wrapped_label(
            str(row.get("message") or ""),
            f"background:transparent; font-family:{FF}; font-size:12px;"
            f" font-weight:600; color:{ink}; line-height:142%;"))

        script = (row.get("script") or "").strip()
        if script:
            # Its own block, and the only quoted text on the panel. The
            # advisor is about to read this out with the customer listening,
            # so it has to be findable without hunting for where it starts.
            say = QFrame()
            say.setObjectName("sayThis")
            say.setStyleSheet(
                "QFrame#sayThis { background:#FFFFFF;"
                f" border:1px solid {edge}; border-radius:9px; }}")
            inner = QVBoxLayout(say)
            inner.setContentsMargins(11, 9, 11, 10)
            inner.setSpacing(5)
            lab = QLabel("SAY THIS")
            lab.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:9.5px;"
                f" font-weight:800; color:{quiet}; letter-spacing:1.3px;")
            inner.addWidget(lab)
            inner.addWidget(wrapped_label(
                script,
                f"background:transparent; font-family:{FF}; font-size:12.5px;"
                " font-weight:600; color:#1A1A1A; line-height:146%;"))
            col.addWidget(say)

            # ...and any OTHER wording that would also put it right. The
            # server has sent these with every card since the handling file
            # was adopted and nothing here read them, so every alternative
            # compliance ever wrote arrived and was thrown away. Bilal's
            # second affordability route - "repeat back correctly what the
            # client said and ask them to confirm it" - is the one that made
            # it obvious, but it was never only that one.
            #
            # Either is enough on its own. Compliance, 2026-09-17: "Either
            # route is enough to complete the correction. Nothing additional
            # is required before the live warning can clear." So they are
            # drawn the same size and weight as the first, not as a footnote.
            for alt in (row.get("alternatives") or []):
                alt = str(alt or "").strip()
                if not alt or alt == script:
                    continue
                other = QFrame()
                other.setObjectName("sayThis")
                other.setStyleSheet(
                    "QFrame#sayThis { background:#FFFFFF;"
                    f" border:1px solid {edge}; border-radius:9px; }}")
                oin = QVBoxLayout(other)
                oin.setContentsMargins(11, 9, 11, 10)
                oin.setSpacing(5)
                olab = QLabel("OR SAY THIS")
                olab.setStyleSheet(
                    f"background:transparent; font-family:{FF};"
                    f" font-size:9.5px; font-weight:800; color:{quiet};"
                    " letter-spacing:1.3px;")
                oin.addWidget(olab)
                oin.addWidget(wrapped_label(
                    alt,
                    f"background:transparent; font-family:{FF};"
                    " font-size:12.5px; font-weight:600; color:#1A1A1A;"
                    " line-height:146%;"))
                col.addWidget(other)
        elif row.get("coaching_only"):
            # Compliance: the disclosure "cannot genuinely be taken back once
            # the customer has heard it". Saying so plainly is kinder than an
            # empty space where every other card has a script.
            col.addWidget(wrapped_label(
                "There is nothing to say to undo this. Carry on, and do not "
                "repeat it — it is recorded for coaching.",
                f"background:transparent; font-family:{FF}; font-size:11.5px;"
                f" font-weight:500; color:{quiet}; line-height:140%;"
                " font-style:italic;"))
        elif not (title and not str(row.get("action") or "").strip()):
            # A popup is its message alone: no empty line under it.
            col.addWidget(wrapped_label(
                str(row.get("action") or ""),
                f"background:transparent; font-family:{FF}; font-size:11.5px;"
                f" font-weight:500; color:{quiet}; line-height:140%;"))
        _smooth_fonts(card)
        return card

    def _warning_card(self, items, limit=None):
        card = QFrame()
        card.setObjectName("warnCard")
        card.setStyleSheet(
            "QFrame#warnCard { background:#FEF6E7; border:1px solid #E8C88A;"
            " border-radius:12px; }")
        col = QVBoxLayout(card)
        col.setContentsMargins(14, 12, 14, 13)
        col.setSpacing(9)

        cap = QLabel("BEFORE YOU SPEAK")
        cap.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:10px;"
            " font-weight:800; color:#A2600A; letter-spacing:1.4px;")
        col.addWidget(cap)

        shown = items[:limit if limit is not None else self.MAX_WARNINGS]
        rows = QGridLayout()
        rows.setHorizontalSpacing(9)
        rows.setVerticalSpacing(9)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setColumnStretch(1, 1)
        for r, w in enumerate(shown):
            mark = QLabel("\u2715")
            mark.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:11px;"
                " font-weight:800; color:#B3170B;")
            rows.addWidget(mark, r, 0, Qt.AlignmentFlag.AlignTop)
            rows.addWidget(wrapped_label(
                str(w["text"]),
                f"background:transparent; font-family:{FF}; font-size:12px;"
                " font-weight:600; color:#4A3410; line-height:140%;"), r, 1)
        col.addLayout(rows)

        rest = len(items) - len(shown)
        if rest > 0:
            more = QLabel(f"+{rest} more for this section")
            more.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:10.5px;"
                " font-weight:600; color:#8A6C3A;")
            col.addWidget(more)

        why = wrapped_label(
            "Said once, these cannot be undone later in the call.",
            f"background:transparent; font-family:{FF}; font-size:10.5px;"
            " font-weight:400; color:#8A6C3A; font-style:italic;")
        col.addWidget(why)
        _smooth_fonts(card)
        return card

    def show_crisis(self, msg: dict):
        """The safety card, in the column that is only for the irreversible.

        Shown once and never dismissed: it stays for the rest of the call. An
        advisor who has read it has lost nothing by it remaining, and one who
        looked away has not lost the numbers.
        """
        if self._crisis_shown:
            return
        self._crisis_shown = True
        self._crisis_msg = dict(msg)
        was, self._busy = self._busy, True
        card = build_crisis_card(msg)
        self._crisis_box.addWidget(card)
        self._busy = was
        # A widget built without a parent starts hidden, and adding it to a
        # layout does not reliably show it. This bit once, silently, and every
        # "is it there?" assertion passed while nothing was on screen.
        card.show()
        _smooth_fonts(card)
        self._restyle()
        self._fit()

    def clear_crisis(self):
        """New call, clean slate - including back to the full script."""
        self._crisis_msg = None
        self._crisis_compact = False
        self._crisis_shown = False
        while self._crisis_box.count():
            it = self._crisis_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._restyle()

    def resolve_crisis(self):
        """Take the card down: signposted, and the text sent or not wanted.

        Separate from clear_crisis on purpose. That one is a new call wiping
        the slate; this is the card finishing its job mid-call, and the two
        want to stay distinguishable when somebody is reading this later.

        `_crisis_shown` deliberately stays True. It is the latch that stops
        the same disclosure raising the card a second time, and a customer
        does not become un-at-risk because the advisor read the numbers out -
        re-raising it every sweep for the rest of the call would be worse
        than either keeping it or dropping it.
        """
        if self._crisis_msg is None and self._crisis_box.count() == 0:
            return                               # nothing on screen to take down
        self._crisis_msg = None
        self._crisis_compact = False
        while self._crisis_box.count():
            it = self._crisis_box.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._restyle()
        self._fit()



class ComplianceAlertPanel(QFrame):
    """Live compliance checklist. update_missing() must be called on the UI thread."""

    # severity palette: (accent, soft tint bg) on the white panel
    _LEVELS = {
        "red":   ("#DC2626", "#FEE2E2"),
        "amber": ("#D97706", "#FEF3C7"),
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVisible(False)
        self.setObjectName("compliancePanel")
        self.setStyleSheet("QFrame#compliancePanel { background:white; border-radius:18px; }")
        # 340 to match the mockup and every other card in this widget (front,
        # settings, summary). At 300 the opened-out stage wrapped its check labels
        # onto three lines and the panel grew taller than the call card beside it.
        self.setFixedWidth(340)   # own floating column beside the call card
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)

        # Everything lives inside a scroll area. A fourteen-check stage is taller
        # than a laptop screen, and without this the layout answers by squeezing
        # every row below its natural height: the due card collapsed to a strip
        # with the pill sliced in half, labels lost their descenders, and an
        # opened check showed an empty box. Scrolling is the honest answer -
        # nothing is ever drawn smaller than it needs to be.
        shell = QVBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self._scroll = _PanelScroll()
        self._cap = 0            # set from the real screen by _sync_window
        self._grow = None
        self._retarget_queued = False
        # While the advisor has a disclosure open, the panel holds the height
        # it had when they opened it. Suppressing the ANIMATED retarget was
        # not enough: the server sends the checklist about twice a second and
        # every one of those goes show_live -> _sync_window -> retarget
        # (animate=False), so the window grew half a second after the toggle
        # instead of instantly. Pinned here because _target_height is the one
        # place all of those paths meet.
        self._pinned_height = None
        # Owned by the panel, not a free-standing QTimer.singleShot. One of
        # those fired after this panel's C++ side had gone and took the whole
        # process down with it; a child timer dies with its parent.
        self._reveal_timer = QTimer(self)
        self._reveal_timer.setSingleShot(True)
        self._reveal_timer.timeout.connect(self._reveal_opened)
        shell.addWidget(self._scroll)
        inner = QWidget()
        inner.setObjectName("panelInner")
        inner.setStyleSheet("QWidget#panelInner { background:transparent; }")
        self._scroll.setWidget(inner)

        self._lay = QVBoxLayout(inner)
        self._lay.setContentsMargins(16, 14, 16, 16)
        self._lay.setSpacing(10)

        # ── heading row: title + count pill ──
        head = QHBoxLayout()
        head.setSpacing(8)
        self._heading = QLabel("COMPLIANCE")
        self._heading.setStyleSheet(
            f"background:transparent; font-size:11px; font-family:{FF};"
            " font-weight:800; color:#1A1A2E; letter-spacing:1.5px;")
        head.addWidget(self._heading)
        head.addStretch(1)
        self._count = QLabel("0")
        self._count.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._count.setStyleSheet(
            f"font-size:10px; font-family:{FF}; font-weight:800; color:white;"
            " background:#6B4EFF; border-radius:8px; padding:1px 8px;")
        head.addWidget(self._count)

        # READY pill — the idle counterpart of the count badge. Only one shows.
        self._ready = QLabel("READY")
        self._ready.setStyleSheet(
            f"font-size:10px; font-family:{FF}; font-weight:800; color:#16A34A;"
            " background:#F0FDF4; border-radius:10px; padding:3px 9px;"
            " letter-spacing:0.6px;")
        head.addWidget(self._ready)
        self._lay.addLayout(head)

        # ── where the call has got to (rulebook path only) ──
        self._stage = StageTracker()
        self._lay.addWidget(self._stage)

        # ── the current stage, opened out (rulebook path only) ──
        self._accordion = SectionAccordion()
        self._accordion.contents_changed.connect(self._refit)
        self._lay.addWidget(self._accordion)

        # ── what was left behind, from every stage, in one list ──
        self._still = StillToDo()
        self._still.changed.connect(lambda: self._refit(False))
        self._lay.addWidget(self._still)

        # ── idle: what the advisor sees between calls ──────────────────────
        # The panel used to vanish entirely between calls, which made a working
        # feature look like a broken one. It now always says something.
        self._idle = QWidget()
        idle = QVBoxLayout(self._idle)
        # The bottom is deliberately deeper than the top. The shift
        # tiles are the last thing on the page and they sit on a
        # tinted panel of their own, so a matching margin reads as
        # them being crammed against the card's edge.
        idle.setContentsMargins(8, 16, 8, 34)
        idle.setSpacing(11)
        idle.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        # There was a 48px ring here, standing in for an SVG clock from the
        # mockup that was never drawn. Empty, static, never referenced again -
        # so it read as a spinner that had stopped rather than as decoration,
        # and cost 59px of a panel that was already fighting for room between
        # calls. Deleted rather than filled: the screen says "Waiting for a
        # call" in words, which is the whole of what the ring was implying.

        _wait = QLabel("Waiting for a call")
        _wait.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _wait.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:14px;"
            " font-weight:700; color:#1A1A2E;")
        idle.addWidget(_wait)

        _hint = QLabel("Your checklist loads the moment the call connects.")
        _hint.setWordWrap(True)
        _hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _hint.setMaximumWidth(250)
        _hint.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:12px;"
            " font-weight:500; color:#8888A8;")
        idle.addWidget(_hint, 0, Qt.AlignmentFlag.AlignHCenter)

        _rule = QLabel("")
        _rule.setFixedHeight(1)
        _rule.setStyleSheet("background:#EEF0F6;")
        idle.addWidget(_rule)

        _shift_cap = QLabel("THIS SHIFT")
        _shift_cap.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:10px;"
            " font-weight:800; color:#8888A8; letter-spacing:1.2px;")
        idle.addWidget(_shift_cap)

        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        self._shift = {}
        for key, cap, colour in (("calls", "CALLS", "#1A1A2E"),
                                 ("average", "AVERAGE", "#16A34A"),
                                 ("flags", "FLAGS", "#D97706")):
            tile = QFrame()
            tile.setObjectName("tile")
            tile.setStyleSheet(
                "QFrame#tile { background:#F7F7FB; border-radius:12px; }")
            col = QVBoxLayout(tile)
            col.setContentsMargins(11, 10, 11, 10)
            col.setSpacing(2)
            val = QLabel("—")
            val.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:17px;"
                f" font-weight:800; color:{colour};")
            lab = QLabel(cap)
            lab.setStyleSheet(
                f"background:transparent; font-family:{FF}; font-size:10px;"
                " font-weight:700; color:#8888A8;")
            col.addWidget(val)
            col.addWidget(lab)
            tiles.addWidget(tile)
            self._shift[key] = val
        idle.addLayout(tiles)
        self._lay.addWidget(self._idle)

        # Counters for the tiles. Deliberately this SESSION only — the widget has
        # no history, and inventing a shift figure it cannot stand behind would be
        # worse than an honest dash.
        self._shift_calls = 0
        self._shift_scores = []
        self._shift_flags = 0

        # ── transcription status notice (R2): shown when live checking is
        # degraded / down so the agent knows the safety net dropped. ──
        self._status_label = QLabel("")
        self._status_label.setWordWrap(True)
        self._status_label.setVisible(False)
        self._status_label.setStyleSheet(
            f"QLabel {{ font-size:12px; font-family:{FF}; font-weight:700;"
            " color:white; background:#D97706; border-radius:8px; padding:7px 11px; }}")
        self._lay.addWidget(self._status_label)

        # ── forbidden-phrase violations (persistent red banners; a breach the
        # agent already committed, surfaced live). Survives checklist updates. ──
        self._forbidden_box = QVBoxLayout()
        self._forbidden_box.setSpacing(7)
        self._lay.addLayout(self._forbidden_box)

        # ── customer cues (R4): amber banners surfaced when the customer says
        # something noteworthy (e.g. discloses vulnerability). Not agent tasks. ──
        self._cue_box = QVBoxLayout()
        self._cue_box.setSpacing(7)
        self._lay.addLayout(self._cue_box)
        self._cue_seen: set = set()
        self._forbidden_seen: set = set()

        self._items_box = QVBoxLayout()
        self._items_box.setSpacing(7)
        self._lay.addLayout(self._items_box)

        # ── suggestion hint card ──
        self._suggestion = QLabel("")
        self._suggestion.setWordWrap(True)
        self._suggestion.setStyleSheet(
            f"QLabel {{ font-size:13px; font-family:{FF}; font-weight:600;"
            " color:#B91C1C; background:#FEF2F2; border-radius:8px;"
            " padding:9px 12px; }}")
        self._suggestion.setVisible(False)
        self._lay.addWidget(self._suggestion)

        # ── the outstanding PARTS of a multi-part requirement ──
        self._parts = QLabel("")
        self._parts.setWordWrap(True)
        self._parts.setVisible(False)
        self._parts.setStyleSheet(
            f"QLabel {{ font-size:12px; font-family:{FF}; font-weight:600;"
            " color:#7C3AED; background:#F5F3FF; border-radius:8px;"
            " padding:8px 11px; }}")
        self._lay.addWidget(self._parts)

        # ── live, but nothing from the server yet ──────────────────────────
        # Without this the panel is an empty header for the first seconds of a
        # call — worse than the idle block it replaced, because it looks broken
        # rather than waiting. It also stays up if the compliance layer never
        # sends anything at all, which is a real state and one worth naming.
        self._listening = QLabel("Listening — your checklist appears as the call gets going.")
        self._listening.setWordWrap(True)
        self._listening.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._listening.setStyleSheet(
            f"QLabel {{ font-size:12px; font-family:{FF}; font-weight:500;"
            " color:#8888A8; background:#F7F7FB; border-radius:10px;"
            " padding:14px 12px; }}")
        self._listening.setVisible(False)
        self._lay.addWidget(self._listening)

        # Somewhere for spare height to go.
        #
        # The panel is now always as tall as the screen allows, so on a short
        # stage there is real slack - and a QVBoxLayout with no stretch
        # distributes slack across its children. That is what blew the count
        # badge into a purple column down the side and left the heading
        # floating in the middle of an empty card. The same shape as the
        # green READY block, arrived at from the other direction.
        #
        # One stretch at the end takes all of it, so every row keeps the
        # height it asked for and the empty space collects at the bottom
        # where it belongs.
        self._lay.addStretch(1)

        # Last line of __init__ on purpose: show_idle() touches every widget
        # above, so calling it any earlier raises on whichever one does not
        # exist yet.
        self.show_idle()

    def show_idle(self):
        """Between calls: READY, and what this shift has looked like so far.

        Never scrolls. The idle page is a fixed handful of rows - a status
        chip, one sentence, three shift figures - so a scrollbar here can
        only ever be the leftover of a height the panel has not finished
        shrinking out of. It was reported as still being there after the
        live checklist was fixed, which is exactly that case: nothing to
        scroll, and a bar over it anyway.
        """
        # The idle page is four rows and keeps its own small height; a live
        # call gets the full available height and never changes.
        self._idle_mode = True
        self._pinned_height = None
        self._still.set_rows([])
        self._scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.set_scrollable(False)
        self._idle.setVisible(True)
        self._ready.setVisible(True)
        self._count.setVisible(False)
        self._stage.setVisible(False)
        self._accordion.setVisible(False)
        self._suggestion.setVisible(False)
        self._parts.setVisible(False)
        self._listening.setVisible(False)
        self._clear_items()
        self._shift["calls"].setText(str(self._shift_calls) if self._shift_calls else "—")
        self._shift["average"].setText(
            f"{round(100 * sum(self._shift_scores) / len(self._shift_scores))}%"
            if self._shift_scores else "—")
        self._shift["flags"].setText(str(self._shift_flags) if self._shift_flags else "—")
        self.setVisible(True)
        self.updateGeometry()
        QTimer.singleShot(0, self._sync_window)

    def show_live(self):
        """A call has started: swap the idle block for the live checklist.

        Hands the scrollbar back: show_idle turns it off outright, and
        without this it would stay off for the whole call - where, rarely, it
        is the honest answer to a stage that genuinely does not fit.
        """
        self._idle_mode = False
        self._scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.set_scrollable(True)
        self._idle.setVisible(False)
        self._ready.setVisible(False)
        self._count.setVisible(True)
        # Until the server sends a stage or a check, say what is happening
        # instead of showing a bare header.
        self._listening.setVisible(not (self._stage.isVisibleTo(self)
                                        or self._accordion.isVisibleTo(self)
                                        or self._items_box.count() > 0))
        self.setVisible(True)
        self.updateGeometry()
        QTimer.singleShot(0, self._sync_window)

    def record_call_result(self, score=None, flags=0):
        """Feed the shift tiles from a finished call."""
        self._shift_calls += 1
        fraction = score_fraction(score)
        if fraction is not None:
            self._shift_scores.append(fraction)
        self._shift_flags += int(flags or 0)

    def _has_anything_to_show(self):
        """Is there anything on this panel worth a pixel?

        Visibility used to be decided solely by update_missing(): no alert meant
        setVisible(False), which hid the WHOLE panel. That was fine when the panel
        was only a list of missing items, and wrong the moment it also carried the
        stage tracker and the opened-out stage — an advisor doing everything right
        saw nothing at all, including their own progress.
        """
        # The safety card is NOT in this list any more - it lives in the
        # alerts column now, so this panel showing or hiding has nothing to do
        # with it.
        return (self._items_box.count() > 0
                or self._forbidden_box.count() > 0
                or self._cue_box.count() > 0
                or self._status_label.isVisible()
                or self._stage.isVisibleTo(self)
                or self._accordion.isVisibleTo(self))

    GROW_MS = 190

    def _get_panel_height(self):
        return self._scroll.maximumHeight()

    def _set_panel_height(self, h):
        """One property for the animation to drive; everything follows it."""
        h = max(0, int(h))
        self._scroll.setMinimumHeight(h)
        self._scroll.setMaximumHeight(h)
        self.updateGeometry()
        win = self.window()
        if win is not None and win.isVisible():
            # Follow the panel frame by frame, or the card grows inside a window
            # that is still the old size and the bottom rows are clipped away
            # for the length of the animation.
            need = max(win.sizeHint().height(), win.minimumHeight())
            if need != win.height():
                win.resize(win.width(), need)

    panelHeight = pyqtProperty(int, _get_panel_height, _set_panel_height)

    def _growing(self):
        anim = getattr(self, "_grow", None)
        return (anim is not None
                and anim.state() == QPropertyAnimation.State.Running)

    def _grow_wrapped(self, inner):
        """No wrapped label shorter than the text it holds.

        A QHBoxLayout containing a fixed-width bullet and a wrapped label
        under-reports its height by a line: asked at the row's width it
        answered 45 for a label that then got 228px and needed 60. The label's
        OWN heightForWidth is right; only the box layout's is wrong, so the
        label is given that as a floor and the layout has nothing left to get
        wrong.

        Measured with the real font on all 83 prompts: five lost their last
        line before this, none after, and the panel's own height did not move.
        Minimum HEIGHT only - never minimum width, which is what turned a
        533px panel into 1406px the first time this was attempted.
        """
        grown = False
        for lab in inner.findChildren(QLabel):
            if not lab.wordWrap():
                continue
            w = lab.width()
            if w <= 0 or not lab.text().strip():
                continue
            need = lab.heightForWidth(w)
            if need > lab.minimumHeight():
                lab.setMinimumHeight(need)
                grown = True
        if grown:
            lay = inner.layout()
            if lay is not None:
                lay.invalidate()
                lay.activate()

    def _target_height(self):
        """How tall the contents want to be, capped at what the screen allows.

        Only correct once Qt has laid the rows out, which is why _refit defers
        by an event-loop turn before calling this - see the note there. An
        earlier attempt to make it correct SYNCHRONOUSLY, by resizing the
        content to the viewport width and forcing the layout, was tried and
        removed: measured against the deferred version it changed nothing, so
        it was machinery with no effect to explain.
        """
        inner = self._scroll.widget()
        if inner is None:
            return 0
        # Measure at the width the content will actually BE GIVEN, which is the
        # viewport's. adjustSize() measures at the content's own preferred
        # width instead - wider - so wrapped rows came back shorter than they
        # really are, the panel was left a few pixels short of what it needed,
        # and a scrollbar appeared on a checklist that fits.
        #
        # (This was here, removed on 2026-09-08 as "changed nothing", and put
        # back. It genuinely made no difference to the animation, which is all
        # that was being measured at the time; the scrollbar is what it was
        # actually for.)
        width = self._scroll.viewport().width()
        if width <= 0:
            width = max(1, self.width() or 340)
        if inner.width() != width:
            inner.resize(width, inner.height())
        # Every label's real width is known exactly here and nowhere earlier,
        # so this is where a wrapped one can be told how tall it needs to be.
        self._grow_wrapped(inner)
        lay = inner.layout()
        wanted = 0
        if lay is not None:
            lay.invalidate()      # or activate() hands back the cached hint
            lay.activate()
            if lay.hasHeightForWidth():
                wanted = lay.heightForWidth(width)
        if wanted <= 0:
            wanted = inner.sizeHint().height()
        cap = getattr(self, "_cap", 0)
        if not cap:
            return wanted
        # ONE HEIGHT FOR THE WHOLE CALL, and it is everything the screen
        # allows. Every resize complaint on this panel has come from the
        # height chasing the content:
        #
        #   the window stretched when a check was opened   (2026-09-15)
        #   the idle page spread four rows down a tall panel (2026-09-16)
        #   a stage scrolled with empty screen below it      (2026-09-16)
        #
        # The first two were fixed by pinning the height, which caused the
        # third: pinned to a short stage, a longer one scrolls inside it while
        # the screen underneath is empty. Chasing the content and pinning it
        # are two answers to the same bad question. A panel that is simply
        # always as tall as it may be never moves, never wastes the screen,
        # and has nothing left to get wrong.
        #
        # The idle page is the exception - four rows do not want a full-height
        # card - so it keeps its own height.
        if getattr(self, "_idle_mode", False):
            return min(wanted, cap)
        return cap

    def _retarget(self, animate=True):
        """Move the panel to the height its contents now need.

        Animated, because the checklist changes shape constantly - a check goes
        green, a dropdown opens, a stage turns over - and every one of those was
        a hard jump. One eased motion reads as the list growing; a snap reads as
        the panel glitching, which is what the advisor reported.
        """
        target = self._target_height()
        anim = getattr(self, "_grow", None)
        if anim is not None:
            anim.stop()
        current = self._scroll.height() or target
        if not animate or current == target or not self.isVisible():
            self._set_panel_height(target)
            return
        # No scrollbar while the panel is growing. Mid-animation the viewport
        # is briefly shorter than the content it is about to fit, so a bar
        # appears for a few frames and vanishes again - on a panel that
        # changes shape every time a check goes green, that flicker is
        # constant, and it is a good part of what reads as the widget
        # blipping. It comes back at rest, where it means something.
        self._scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        anim = QPropertyAnimation(self, b"panelHeight", self)
        anim.setDuration(self.GROW_MS)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(current)
        anim.setEndValue(target)
        self._grow = anim
        anim.finished.connect(lambda t=target: self._settle(t))
        anim.start()

    def _settle(self, target):
        """Land exactly, then re-fit the window once."""
        # Only now, with the panel at its final height, does a scrollbar mean
        # "there is more than fits" rather than "this is still moving".
        self._scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        if not self._growing():
            self._set_panel_height(target)
        QTimer.singleShot(0, self._sync_window)

    def _refit(self, may_resize=True):
        """The contents changed shape: re-measure and glide to the new height.

        `may_resize` is False when the ADVISOR opened or closed a disclosure.
        The window then stays exactly where it is and the panel scrolls to
        what they opened. Growing on a toggle was solving a real problem -
        opening a check used to scroll its parts out of sight - but it moved
        the whole window, Stop Recording included, while somebody was reading.
        Revealing the row fixes the first without causing the second.

        On the NEXT event-loop turn, not now. Rows added a moment ago have not
        been given a width yet, and almost every row here is a word-wrapped
        label whose height depends entirely on its width - so measured at the
        instant of the change they report nearly nothing.

        Traced on a live toggle: the accordion claimed 52px when its real height
        was 358px. The animation compared 382 against a target of 382, concluded
        there was nothing to do, and the panel snapped to 451px on the following
        tick. Which is exactly the jump this was meant to remove.
        """
        if not may_resize:
            # Next turn, for the same reason _retarget defers: the rows that
            # just appeared have not been given a width yet, so the one we
            # want to show has no position to scroll to.
            self._reveal_timer.start(0)
            return
        if self._retarget_queued:
            return
        self._retarget_queued = True
        QTimer.singleShot(0, self._deferred_retarget)

    def _reveal_opened(self):
        """Scroll the check the advisor just opened into view.

        Nothing if they CLOSED one - the rows above it have not moved, so
        yanking the view around would be the panel taking over.
        """
        acc = getattr(self, "_accordion", None)
        if acc is None:
            return
        cid = getattr(acc, "_just_opened", None)
        acc._just_opened = None
        if not cid:
            return
        row = (acc._row_by_id or {}).get(cid)
        if row is None:
            return
        try:
            # A margin below it, so the opened row lands clear of the bottom
            # edge rather than flush against it.
            self._scroll.ensureWidgetVisible(row, 0, 30)
        except RuntimeError:
            pass          # the row was rebuilt out from under us; harmless

    def _deferred_retarget(self):
        self._retarget_queued = False
        self._retarget(animate=True)

    def shown_check_ids(self):
        """Check ids the opened-out stage is already displaying."""
        return {c.get("id") for c in (self._accordion._checks or [])
                if c.get("id")} if self._accordion.isVisibleTo(self) else set()

    def _clear_items(self):
        while self._items_box.count():
            it = self._items_box.takeAt(0)
            w = it.widget()
            if w is not None:
                # hide() then deleteLater(). Taking an item out of a LAYOUT
                # does not detach the widget from its PARENT, so without the
                # hide() the old row keeps painting at its last position
                # until the event loop destroys it - a test caught the
                # finished summary card still showing "WORKING OUT YOUR
                # SCORE". setParent(None) also fixes that, but it hands
                # ownership to Python while Qt still has the widget queued,
                # and the suite's rare teardown access violation got
                # measurably worse with it (3 runs in 8, against a 1-in-8
                # background rate). hide() leaves ownership exactly where it
                # was.
                w.hide()
                w.deleteLater()

    def _forbidden_banner(self, item: dict) -> QFrame:
        label = item.get("label", "Forbidden phrase used")
        banner = QFrame()
        banner.setObjectName("forbidden")
        banner.setMinimumHeight(40)
        banner.setStyleSheet(
            "QFrame#forbidden { background:#DC2626; border-radius:10px; }")
        row = QHBoxLayout(banner)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(11)
        text = QLabel(f"⚠  Said: {label}")
        text.setWordWrap(True)
        text.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        text.setStyleSheet(
            f"background:transparent; border:none; color:white;"
            f" font-size:14px; font-family:{FF}; font-weight:700;")
        row.addWidget(text, 1)
        return banner

    def add_forbidden(self, forbidden_hits: list):
        """Surface forbidden-phrase breaches as persistent red banners. Called on
        the UI thread. De-duplicated per call; never cleared by checklist updates."""
        new = [f for f in forbidden_hits if f.get("id") not in self._forbidden_seen]
        if not new:
            return
        for f in new:
            self._forbidden_seen.add(f.get("id"))
            self._forbidden_box.addWidget(self._forbidden_banner(f))
        _smooth_fonts(self)
        self.setVisible(True)
        self.updateGeometry()
        QTimer.singleShot(0, self._sync_window)

    def clear_forbidden(self):
        """Reset forbidden banners (call at the start of a new call)."""
        self._forbidden_seen.clear()
        while self._forbidden_box.count():
            it = self._forbidden_box.takeAt(0)
            w = it.widget()
            if w is not None:
                # hide() then deleteLater(). Taking an item out of a LAYOUT
                # does not detach the widget from its PARENT, so without the
                # hide() the old row keeps painting at its last position
                # until the event loop destroys it - a test caught the
                # finished summary card still showing "WORKING OUT YOUR
                # SCORE". setParent(None) also fixes that, but it hands
                # ownership to Python while Qt still has the widget queued,
                # and the suite's rare teardown access violation got
                # measurably worse with it (3 runs in 8, against a 1-in-8
                # background rate). hide() leaves ownership exactly where it
                # was.
                w.hide()
                w.deleteLater()

    def _cue_banner(self, item: dict) -> QFrame:
        label = item.get("label", "Customer cue")
        suggestion = item.get("suggestion_text") or ""
        banner = QFrame()
        banner.setObjectName("cue")
        banner.setStyleSheet("QFrame#cue { background:#FEF3C7; border-radius:10px; }")
        col = QVBoxLayout(banner)
        col.setContentsMargins(14, 10, 14, 10)
        col.setSpacing(3)
        title = QLabel(f"👤  {label}")
        title.setWordWrap(True)
        title.setStyleSheet(
            f"background:transparent; border:none; color:#1A1A2E;"
            f" font-size:14px; font-family:{FF}; font-weight:700;")
        col.addWidget(title)
        if suggestion:
            hint = QLabel(suggestion)
            hint.setWordWrap(True)
            hint.setStyleSheet(
                f"background:transparent; border:none; color:#92400E;"
                f" font-size:12px; font-family:{FF}; font-weight:600;")
            col.addWidget(hint)
        return banner

    def add_cues(self, cue_hits: list):
        """Surface just-fired customer cues (amber, deduped per call)."""
        new = [c for c in cue_hits if c.get("id") not in self._cue_seen]
        if not new:
            return
        for c in new:
            self._cue_seen.add(c.get("id"))
            self._cue_box.addWidget(self._cue_banner(c))
        _smooth_fonts(self)
        self.setVisible(True)
        self.updateGeometry()
        QTimer.singleShot(0, self._sync_window)

    def clear_cues(self):
        self._cue_seen.clear()
        while self._cue_box.count():
            it = self._cue_box.takeAt(0)
            w = it.widget()
            if w is not None:
                # hide() then deleteLater(). Taking an item out of a LAYOUT
                # does not detach the widget from its PARENT, so without the
                # hide() the old row keeps painting at its last position
                # until the event loop destroys it - a test caught the
                # finished summary card still showing "WORKING OUT YOUR
                # SCORE". setParent(None) also fixes that, but it hands
                # ownership to Python while Qt still has the widget queued,
                # and the suite's rare teardown access violation got
                # measurably worse with it (3 runs in 8, against a 1-in-8
                # background rate). hide() leaves ownership exactly where it
                # was.
                w.hide()
                w.deleteLater()

    def set_transcription_status(self, state: str):
        """R2: show/clear a notice when live transcription drops or recovers."""
        if state == "recovered":
            self._status_label.setVisible(False)
        else:
            msg = ("⚠  Live checking unavailable — transcription stopped."
                   if state == "failed"
                   else "⚠  Live checking interrupted — reconnecting…")
            self._status_label.setText(msg)
            self._status_label.setStyleSheet(
                f"QLabel {{ font-size:12px; font-family:{FF}; font-weight:700;"
                " color:white; background:"
                + ("#DC2626" if state == "failed" else "#D97706")
                + "; border-radius:8px; padding:7px 11px; }}")
            self._status_label.setVisible(True)
            self.setVisible(True)
        QTimer.singleShot(0, self._sync_window)

    def _chip(self, item: dict) -> QFrame:
        level = (item.get("level") or "amber").lower()
        accent, bg = self._LEVELS.get(level, self._LEVELS["amber"])
        label = item.get("label", "Requirement")

        chip = QFrame()
        chip.setObjectName("chip")
        chip.setMinimumHeight(40)
        chip.setStyleSheet(
            f"QFrame#chip {{ background:{bg}; border-radius:10px; }}")
        row = QHBoxLayout(chip)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(11)

        dot = QLabel()
        dot.setFixedSize(10, 10)
        dot.setStyleSheet(f"background:{accent}; border-radius:5px;")
        row.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)

        text = QLabel(label)
        text.setWordWrap(True)
        text.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        text.setStyleSheet(
            f"background:transparent; border:none; color:#1A1A2E;"
            f" font-size:14px; font-family:{FF}; font-weight:600;")
        row.addWidget(text, 1)
        return chip

    def _sync_window(self):
        """Grow/shrink the (frameless, translucent) window leftward so the
        panel slides in beside the card without shifting it on screen.

        Also pins the widget above other windows while the panel is showing: a
        compliance prompt behind the advisor's browser is a prompt nobody acts on.
        """
        win = self.window()
        if win is None or not win.isVisible():
            return

        # How tall the panel may be before it has to scroll. Taken from the
        # screen the window is actually on, not the primary one - an advisor on
        # a second monitor was getting the wrong ceiling.
        scr = win.screen() or QApplication.primaryScreen()
        avail = scr.availableGeometry().height() if scr is not None else 900
        # The ceiling lives here, not on maximumHeight - the height animation
        # owns that now and would otherwise fight this every frame.
        self._cap = max(240, avail - 120)
        # ...and do not snap the panel to its target while a growth animation is
        # in flight. _refit starts the animation and then queues _sync_window on
        # a zero-length timer, so this ran roughly a millisecond later and
        # jumped straight to the end value. Measured: every transition arrived
        # "in ONE STEP - not animated".
        if not self._growing() and not self._retarget_queued:
            self._retarget(animate=False)

        old_w = win.width()
        new_w = max(win.sizeHint().width(), win.minimumWidth())
        if new_w != old_w:
            # ONE geometry call, not move() then resize(). Two calls are two
            # separate changes, and Qt lays the children out against the first
            # one before the second arrives - so the moment the safety card
            # opened the alerts column, the checklist beside it was laid out
            # at the old width for a frame and its questions came out chopped.
            # It corrected itself on the next layout pass, which is exactly
            # the "it fixed itself after a while" Bilal reported.
            win.setGeometry(win.x() - (new_w - old_w), win.y(),
                            new_w, win.height())
            # ...and lay the children out at the new width NOW, rather than
            # letting the queued pass do it one paint later.
            lay = win.layout()
            if lay is not None:
                lay.activate()

        # Height too. This was width-only, so the window stayed as tall as the
        # call card and the panel beside it was squeezed into whatever was left -
        # which is what shredded the checklist on a real screen. Clamped to the
        # screen, and the panel scrolls inside whatever it gets.
        new_h = max(win.sizeHint().height(), win.minimumHeight())
        new_h = min(new_h, avail)
        if new_h != win.height():
            # Keep it on screen: growing downward off the bottom edge hides the
            # Stop Recording button, which is the one control that must never
            # be out of reach. Worked out BEFORE the geometry is set so the
            # move and the resize land together, for the same reason as the
            # width above.
            new_y = win.y()
            bottom = scr.availableGeometry().bottom() if scr is not None else None
            if bottom is not None and new_y + new_h > bottom:
                new_y = max(scr.availableGeometry().top(), bottom - new_h)
            win.setGeometry(win.x(), new_y, win.width(), new_h)
            lay = win.layout()
            if lay is not None:
                lay.activate()

        pin = getattr(win, "set_compliance_on_top", None)
        if callable(pin):
            pin(self.isVisible())

    def set_still_to_do(self, rows):
        """What the advisor has moved past without finishing.

        Sent on every message, from every stage, already filtered by the
        server to things that apply on THIS call and are not critical -
        criticals travel as cards instead, where they cannot be collapsed
        away.
        """
        self._still.set_rows(rows)

    def update_stage(self, stage, sections, section_checks=None):
        """Show the stage tracker and the opened-out stage. Safe to call empty."""
        sections = sections or []
        self._stage.update_stage(stage, sections)
        label = next((s.get("label") or s.get("key") for s in sections
                      if s.get("current")), stage or "")
        self._accordion.update_section(label, section_checks or [])
        # Stage data means a call is under way, so leave idle behind — otherwise
        # the "waiting for a call" block sits underneath a live checklist.
        if sections or section_checks:
            self._listening.setVisible(False)
            self.show_live()
        elif self._has_anything_to_show():
            self.setVisible(True)
            self.updateGeometry()
            QTimer.singleShot(0, self._sync_window)

    def set_missing_parts(self, parts):
        """The specific parts of a multi-part requirement still outstanding.

        This is the most useful thing the panel can say, and the benchmark is why:
        the SCORE moves several points between runs of the same call, but the list
        of what is missing, with the words that prove it, does not. So the advisor
        is told "explain the other person stays liable", never "you are at 78%".
        """
        parts = [p for p in (parts or []) if p]
        if not parts:
            self._parts.setVisible(False)
            return
        shown = parts[:3]
        text = "\n".join(f"•  {p}" for p in shown)
        if len(parts) > len(shown):
            text += f"\n•  +{len(parts) - len(shown)} more"
        self._parts.setText(text)
        self._parts.setVisible(True)

    def update_missing(self, missing_items: list):
        """Render missing requirements. Empty list -> hide the panel.

        Anything the opened-out stage is already showing is dropped here. The
        two halves of the panel are fed from the same server message, so before
        this the advisor saw "Date of birth confirmed" as the red due card AND
        again as a chip with the same prompt at the bottom of the panel - twice
        the height for one instruction, on the panel with the least room to
        spare. The chips stay for the old matcher, which sends no stage at all.
        """
        self._clear_items()
        already = self.shown_check_ids()
        missing_items = [i for i in (missing_items or [])
                         if i.get("id") not in already]
        if not missing_items:
            self._suggestion.setVisible(False)
            self._parts.setVisible(False)
            # Never hide the panel outright. With nothing live to show it falls
            # back to the idle block — a panel that disappears reads as broken,
            # and an advisor mid-call with everything covered still wants to see
            # their progress.
            if not self._has_anything_to_show():
                self.show_idle()
            else:
                self.setVisible(True)
            QTimer.singleShot(0, self._sync_window)
            return

        self._listening.setVisible(False)
        self._count.setText(str(len(missing_items)))
        for item in missing_items:
            self._items_box.addWidget(self._chip(item))

        # Surface the first red item's suggestion text, if any.
        suggestion = ""
        for item in missing_items:
            if (item.get("level") or "").lower() == "red" and item.get("suggestion_text"):
                suggestion = "💡  " + item["suggestion_text"]
                break
        if suggestion:
            self._suggestion.setText(suggestion)
            self._suggestion.setVisible(True)
        else:
            self._suggestion.setVisible(False)

        # size to content — no height clamp (clamping mid-layout collapsed the
        # word-wrap cards into thin lines and cut the suggestion text off)
        _smooth_fonts(self)   # chips are dynamic; they miss the startup pass
        self.setVisible(True)
        self.updateGeometry()
        QTimer.singleShot(0, self._sync_window)


# ──────────────────────────────────────────────────────────────
# Post-call summary screen
# ──────────────────────────────────────────────────────────────
class SummaryScreen(QFrame):
    """Shown after a call: compliance score + covered / missed lists."""

    new_call_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(340)
        self.setObjectName("summaryCard")
        # scope to this frame only — bare "QFrame" cascades to every child
        # (QLabel inherits QFrame, so labels would get white boxes)
        self.setStyleSheet("QFrame#summaryCard { background:white; border-radius:18px; }")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(10)

        title = QLabel("Call Summary")
        title.setStyleSheet(
            f"font-size:17px; font-weight:700; font-family:{FF}; color:#1A1A2E;")
        lay.addWidget(title)

        self._score = QLabel("—")
        self._score.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._score)

        self._duration = QLabel("")
        self._duration.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._duration.setStyleSheet(
            f"font-size:12px; font-family:{FF}; color:#8888A8;")
        lay.addWidget(self._duration)

        # The list used to be two comma-joined runs of raw check ids. Now it is
        # the same bullets the advisor read during the call, in a scroller -
        # a finished call can carry sixty of them and the card is 340px wide.
        self._list = _PanelScroll()
        self._list.setMaximumHeight(300)
        self._list_inner = QWidget()
        self._list_inner.setObjectName("summaryList")
        self._list_inner.setStyleSheet(
            "QWidget#summaryList { background:transparent; }")
        self._rows = QVBoxLayout(self._list_inner)
        self._rows.setContentsMargins(0, 0, 6, 0)
        self._rows.setSpacing(4)
        self._list.setWidget(self._list_inner)
        lay.addWidget(self._list)

        self._saved_lbl = QLabel("Saving recording…")
        self._saved_lbl.setStyleSheet(
            f"font-size:11px; font-family:{FF}; color:#8888A8;")
        lay.addWidget(self._saved_lbl)

        lay.addStretch()

        new_btn = QPushButton("New Call")
        new_btn.setFixedHeight(46)
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.setStyleSheet(
            "QPushButton {"
            f"  background:#6B4EFF; color:white; border:none;"
            f"  border-radius:12px; font-size:14px; font-family:{FF}; font-weight:700;"
            "}"
            "QPushButton:hover { background:#5438D6; }")
        new_btn.clicked.connect(self.new_call_requested.emit)
        lay.addWidget(new_btn)

    def show_summary(self, score: float, covered: list, missed: list, duration_seconds: int):
        pct = int(round(score * 100))
        if pct >= 90:
            color = "#16A34A"
        elif pct >= 70:
            color = "#D97706"
        else:
            color = "#DC2626"
        self._score.setStyleSheet(
            f"font-size:44px; font-weight:800; font-family:{FF}; color:{color};")
        self._score.setText(f"{pct}%")

        m, s = divmod(int(duration_seconds or 0), 60)
        self._duration.setText(f"Duration  {m:02d}:{s:02d}")

        self._fill(covered, missed)
        self._saved_lbl.setText("Saving recording…")

    # ---------------------------------------------------------------- rows --
    @staticmethod
    def _row_text(item):
        """Accepts a plain label (old matcher) or {label, section} (rulebook)."""
        if isinstance(item, dict):
            return item.get("label") or "", item.get("section") or ""
        return str(item), ""

    def _clear_rows(self):
        while self._rows.count():
            it = self._rows.takeAt(0)
            w = it.widget()
            if w is not None:
                # hide() then deleteLater(). Taking an item out of a LAYOUT
                # does not detach the widget from its PARENT, so without the
                # hide() the old row keeps painting at its last position
                # until the event loop destroys it - a test caught the
                # finished summary card still showing "WORKING OUT YOUR
                # SCORE". setParent(None) also fixes that, but it hands
                # ownership to Python while Qt still has the widget queued,
                # and the suite's rare teardown access violation got
                # measurably worse with it (3 runs in 8, against a 1-in-8
                # background rate). hide() leaves ownership exactly where it
                # was.
                w.hide()
                w.deleteLater()

    def _caption(self, text, colour):
        lab = QLabel(text)
        lab.setStyleSheet(
            f"background:transparent; font-family:{FF}; font-size:9px;"
            f" font-weight:800; color:{colour}; letter-spacing:1.1px;")
        lab.setContentsMargins(0, 7, 0, 2)
        return lab

    def _bullet(self, text, done):
        """One check, drawn the way the live panel draws it."""
        row = QWidget()
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(8)
        line.setAlignment(Qt.AlignmentFlag.AlignTop)

        mark = QLabel("\u2713" if done else "")
        mark.setFixedSize(14, 14)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setStyleSheet(
            f"background:#16A34A; color:#FFFFFF; border-radius:7px;"
            f" font-family:{FF}; font-size:9px; font-weight:800;" if done else
            "background:transparent; border:1.5px solid #F0B4B4;"
            " border-radius:7px;")
        line.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
        line.addWidget(wrapped_label(
            text,
            f"background:transparent; font-family:{FF}; font-size:11.5px;"
            f" font-weight:{'600' if done else '500'};"
            f" color:{'#3B3B54' if done else '#8A5555'};"), 1)
        return row

    def _fill(self, covered, missed):
        """Covered first, then what was missed, grouped by the stage it sits in.

        Grouping is not decoration. A call that ends during Onboarding misses
        every later stage, so a flat list of fifty reds reads as a catastrophe
        when what actually happened is that the call ended early - the stage
        headings are what make that legible.
        """
        self._clear_rows()

        if covered:
            self._rows.addWidget(
                self._caption(f"COVERED  \u00b7  {len(covered)}", "#16A34A"))
            for item in covered:
                label, _sec = self._row_text(item)
                self._rows.addWidget(self._bullet(label, True))

        if missed:
            self._rows.addWidget(
                self._caption(f"MISSED  \u00b7  {len(missed)}", "#DC2626"))
            # Stage order is the order the server sent them in, which is call
            # order - do not sort, or the summary stops matching the panel.
            current = None
            for item in missed:
                label, section = self._row_text(item)
                if section and section != current:
                    current = section
                    self._rows.addWidget(self._caption(section, "#A2A2BC"))
                self._rows.addWidget(self._bullet(label, False))

        if not covered and not missed:
            self._rows.addWidget(self._bullet("Nothing to report", True))
        self._list_inner.adjustSize()

    def show_pending(self, duration_seconds: int):
        """Between hang-up and the server's verdict, roughly two seconds.

        The widget used to fill that gap with a summary of its own, computed
        from `_all_criteria_labels` - the OLD matcher's criteria list. On a
        rulebook call none of the check ids appear in that list, so nothing
        counted as missing and every call flashed a green 100% before the real
        score replaced it. Saying "working it out" is both honest and, for two
        seconds, all the advisor needs.
        """
        self._score.setStyleSheet(
            f"font-size:34px; font-weight:800; font-family:{FF}; color:#C7C7D6;")
        self._score.setText("\u2026")
        m, s = divmod(int(duration_seconds or 0), 60)
        self._duration.setText(f"Duration  {m:02d}:{s:02d}")
        self._clear_rows()
        self._rows.addWidget(self._caption("WORKING OUT YOUR SCORE", "#8888A8"))
        self._saved_lbl.setText("Saving recording\u2026")

    def show_saved_only(self, duration_seconds: int):
        """Recording-only confirmation — no compliance score (pipeline is off)."""
        self._score.setStyleSheet(
            f"font-size:44px; font-weight:800; font-family:{FF}; color:#16A34A;")
        self._score.setText("✓")
        m, s = divmod(int(duration_seconds or 0), 60)
        self._duration.setText(f"Duration  {m:02d}:{s:02d}")
        self._clear_rows()
        self._saved_lbl.setText("Saving recording…")

    def mark_saved(self):
        self._saved_lbl.setText("✓ Recording saved")


# ──────────────────────────────────────────────────────────────
# Frameless drag helper
# ──────────────────────────────────────────────────────────────
# ──────────────────────────────────────────────────────────────
# Live I&E panel  (its own column, right of the call card)
# ──────────────────────────────────────────────────────────────
# Bilal, 1 Oct 2026: the client's income and expenditure, built live by the
# recording server (ie_panel.py) and drawn here exactly as the server sends it.
# READ-ONLY: the advisor can open and close a group, nothing else. Every
# figure and every word on it is made on the server, so a wording fix reaches
# every widget without a new build - the QSettings lesson applies to code too.
#
# Laid out like the Standard Financial Statement screens Bilal sent: a card
# per group with an icon tile, its total and a chevron, opening to the items.
#
# NOTHING HERE TOUCHES THE OTHER THREE COLUMNS. Faseeh, 1 Oct: "dont make any
# kind of change to the current UI of all other 3 panels even a slight one".
# The column is one more widget in the page's row, hidden until the server
# says otherwise, and a hidden widget takes no space and no spacing in a
# QBoxLayout - so with it hidden the window is pixel-identical (proved by
# tests/test_ie_panel_widget.py against screenshots of the committed build).

_IE_ICONS = {
    "home": '<path d="M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8"/>'
            '<path d="M3 10a2 2 0 0 1 .709-1.528l7-5.999a2 2 0 0 1 2.582 0l7 5.999'
            'A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "bolt": '<path d="M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02'
            'A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02'
            'A1 1 0 0 0 11 14z"/>',
    "drop": '<path d="M12 22a7 7 0 0 0 7-7c0-2-1-3.9-3-5.5s-3.5-4-4-6.5c-.5 2.5-2 4.9-4 6.5'
            'C6 11.1 5 13 5 15a7 7 0 0 0 7 7z"/>',
    "phone": '<rect width="14" height="20" x="5" y="2" rx="2" ry="2"/><path d="M12 18h.01"/>',
    "car": '<path d="M19 17h2c.6 0 1-.4 1-1v-3c0-.9-.7-1.7-1.5-1.9C18.7 10.6 16 10 16 10'
           's-1.3-1.4-2.2-2.3c-.5-.4-1.1-.7-1.8-.7H5c-.6 0-1.1.4-1.4.9l-1.4 2.9A3.7 3.7 0 0 0 2 12'
           'v4c0 .6.4 1 1 1h2"/><circle cx="7" cy="17" r="2"/><path d="M9 17h6"/>'
           '<circle cx="17" cy="17" r="2"/>',
    "cart": '<circle cx="8" cy="21" r="1"/><circle cx="19" cy="21" r="1"/>'
            '<path d="M2.05 2.05h2l2.66 12.42a2 2 0 0 0 2 1.58h9.78a2 2 0 0 0 1.95-1.57'
            'l1.65-7.43H5.12"/>',
    "umbrella": '<path d="M22 12a10.06 10.06 1 0 0-20 0Z"/><path d="M12 12v8a2 2 0 0 0 4 0"/>'
                '<path d="M12 2v1"/>',
    "shirt": '<path d="M20.38 3.46 16 2a4 4 0 0 1-8 0L3.62 3.46a2 2 0 0 0-1.34 2.23l.58 3.47'
             'a1 1 0 0 0 .99.84H6v10c0 1.1.9 2 2 2h8a2 2 0 0 0 2-2V10h2.15a1 1 0 0 0 .99-.84'
             'l.58-3.47a2 2 0 0 0-1.34-2.23z"/>',
    "heart": '<path d="M19 14c1.49-1.46 3-3.21 3-5.5A5.5 5.5 0 0 0 16.5 3c-1.76 0-3 .5-4.5 2'
             '-1.5-1.5-2.74-2-4.5-2A5.5 5.5 0 0 0 2 8.5c0 2.3 1.5 4.05 3 5.5l7 7Z"/>'
             '<path d="M3.22 12H9.5l.5-1 2 4.5 2-7 1.5 3.5h5.27"/>',
    "cap": '<path d="M21.42 10.922a1 1 0 0 0-.019-1.838L12.83 5.18a2 2 0 0 0-1.66 0L2.6 9.08'
           'a1 1 0 0 0 0 1.832l8.57 3.908a2 2 0 0 0 1.66 0z"/><path d="M22 10v6"/>'
           '<path d="M6 12.5V16a6 3 0 0 0 12 0v-3.5"/>',
    "award": '<circle cx="12" cy="8" r="6"/><path d="M15.477 12.89 17 22l-5-3-5 3 1.523-9.11"/>',
    "piggy": '<path d="M19 5c-1.5 0-2.8 1.4-3 2-3.5-1.5-11-.3-11 5 0 1.8 0 3 2 4.5V20h4v-2h3v2h4'
             'v-4c1-.5 1.7-1 2-2h2v-4h-2c0-1-.5-1.5-1-2V5z"/><path d="M2 9v1c0 1.1.9 2 2 2h1"/>'
             '<path d="M16 11h.01"/>',
    "box": '<path d="M11 21.73a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16V8a2 2 0 0 0-1-1.73l-7-4'
           'a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73z"/><path d="M12 22V12"/>'
           '<path d="m3.3 7 7.703 4.734a2 2 0 0 0 1.994 0L20.7 7"/><path d="m7.5 4.27 9 5.15"/>',
    "briefcase": '<path d="M16 20V4a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v16"/>'
                 '<rect width="20" height="14" x="2" y="6" rx="2"/>',
    "hand": '<path d="M11 15h2a2 2 0 1 0 0-4h-3c-.6 0-1.1.2-1.4.6L3 17"/>'
            '<path d="m7 21 1.6-1.4c.3-.4.8-.6 1.4-.6h4c1.1 0 2.1-.4 2.8-1.2l4.6-4.4'
            'a2 2 0 0 0-2.75-2.91l-4.2 3.9"/><path d="m2 16 6 6"/>'
            '<circle cx="16" cy="9" r="2.9"/><circle cx="6" cy="5" r="3"/>',
    "coins": '<circle cx="8" cy="8" r="6"/><path d="M18.09 10.37A6 6 0 1 1 10.34 18"/>'
             '<path d="M7 6h1v4"/><path d="m16.71 13.88.7.71-2.82 2.82"/>',
    "chev_right": '<path d="m9 18 6-6-6-6"/>',
    "chev_down": '<path d="m6 9 6 6 6-6"/>',
}


def _ie_pixmap(name, color, size, stroke=1.8):
    """A crisp, hi-DPI icon from _IE_ICONS - the same rendering as svg_icon,
    kept separate so nothing the other panels draw can change."""
    body = _IE_ICONS.get(name) or _IE_ICONS["box"]
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
           f'viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="{stroke}" '
           f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    dpr = _dpr()
    pix = QPixmap(round(size * dpr), round(size * dpr))
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    renderer.render(painter)
    painter.end()
    pix.setDevicePixelRatio(dpr)
    return pix


class _IEElide(QLabel):
    """One line, cut with an ellipsis rather than wrapped or clipped - the
    screenshots' "Communications an..." - with the full text as a tooltip."""

    def __init__(self, text, style, parent=None):
        super().__init__(parent)
        self._full = text
        # Scoped to this label. Unscoped, the sheet's "background:transparent"
        # also reached the label's TOOLTIP, which Windows then drew as a
        # solid black box (Bilal, ref134, 7 Oct).
        self.setObjectName("ieElide")
        self.setStyleSheet(f"QLabel#ieElide {{ {style} }}")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(20)
        super().setText(text)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        shown = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, max(10, self.width()))
        super().setText(shown)
        # Only a name that has been cut needs its full text on hover.
        self.setToolTip(self._full if shown != self._full else "")


class _IEScroll(_PanelScroll):
    """The checklist's scroller - same slim bar, same fixed handle - except it
    never asks for height. The column takes whatever height the row already
    has; if it asked for more, the window would grow and the call card beside
    it would stretch, which is a change to a panel this one must not touch."""

    def sizeHint(self):
        return QSize(340, 120)

    def minimumSizeHint(self):
        return QSize(0, 0)


class _IEHeader(QWidget):
    """A group's clickable header row."""

    clicked = pyqtSignal()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(ev)


class IEPanel(QFrame):
    """The live I&E column. `apply(msg)` with each `ie_panel` message."""

    WIDTH = 340
    INK, MUTED, SOFT, LINE = "#1A1A2E", "#8888A8", "#F7F7FB", "#ECECF3"
    DIM = "#B4B4C6"
    ACCENT = "#6B4EFF"
    AMBER, AMBER_BG = "#B45309", "#FEF3C7"
    DOTS = {"green": "#16A34A", "red": "#DC2626", "grey": "#B4B4C6"}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVisible(False)
        self.setObjectName("iePanel")
        self.setStyleSheet("QFrame#iePanel { background:white; border-radius:18px; }")
        self.setFixedWidth(self.WIDTH)
        # Ignored vertically: the column fills the row's height and never sets
        # it (see _IEScroll).
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Ignored)
        self.setMinimumHeight(0)
        shell = QVBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self._scroll = _IEScroll()
        shell.addWidget(self._scroll)
        self._msg = None
        # Which groups the advisor has opened. Bilal (answer 3): closed until
        # the advisor opens one. Kept across updates, so a new figure never
        # snaps a group shut under the advisor's eyes.
        self._open = {}
        # Which lines' parts the advisor has opened - closed until opened,
        # kept across updates like the groups.
        self._open_parts = {}
        self._body = None

    # -- public --------------------------------------------------------------

    def apply(self, msg):
        """Draw a panel message. Returns True if visibility changed."""
        was = self.isVisible()
        if msg != self._msg:
            self._msg = msg
            self._rebuild()
        self.setVisible(bool(msg.get("visible")))
        return self.isVisible() != was

    def clear(self):
        """The call is over: forget it. Returns True if the column was showing."""
        was = self.isVisible()
        self._msg = None
        self._open = {}
        self._open_parts = {}
        self.setVisible(False)
        return was

    def toggle_group(self, key):
        self._open[key] = not self._is_open(key)
        self._rebuild()

    # -- drawing -------------------------------------------------------------

    def _is_open(self, key):
        if key in self._open:
            return self._open[key]
        # The income groups are open in the income view - they ARE the view;
        # everything else starts closed.
        return bool(self._msg and self._msg.get("view") == "income"
                    and key.startswith("income."))

    def _rebuild(self):
        msg = self._msg or {}
        bar = self._scroll.verticalScrollBar()
        keep = bar.value()
        self.setUpdatesEnabled(False)
        try:
            old = self._scroll.takeWidget()
            if old is not None:
                old.deleteLater()
            body = QWidget()
            body.setObjectName("ieBody")
            body.setStyleSheet("QWidget#ieBody { background:transparent; }")
            lay = QVBoxLayout(body)
            lay.setContentsMargins(16, 14, 16, 16)
            lay.setSpacing(8)
            self._body = body
            if msg:
                self._draw(lay, msg)
            lay.addStretch(1)
            self._scroll.setWidget(body)
            _smooth_fonts(body)
        finally:
            self.setUpdatesEnabled(True)
        QTimer.singleShot(0, lambda: bar.setValue(min(keep, bar.maximum())))

    @staticmethod
    def _label(text, style, wrap=False, align=None):
        lab = QLabel(text)
        lab.setStyleSheet(f"background:transparent; border:none; {style}")
        lab.setWordWrap(wrap)
        if align is not None:
            lab.setAlignment(align)
        return lab

    def _draw(self, lay, msg):
        view = msg.get("view")
        # heading: the same voice as the checklist's COMPLIANCE heading
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self._label(
            "I&E",
            f"font-size:11px; font-family:{FF}; font-weight:800; color:{self.INK};"
            " letter-spacing:1.5px;"))
        head.addStretch(1)
        stage = ("SOLUTIONS" if msg.get("solutions")
                 else "EXPENDITURE" if view == "expenditure" else "INCOME")
        head.addWidget(self._label(
            stage, f"font-size:10px; font-family:{FF}; font-weight:800; color:{self.ACCENT};"
                   " background:#F1EEFF; border-radius:10px; padding:3px 9px;"
                   " letter-spacing:0.6px;"))
        lay.addLayout(head)

        # the three facts that stay at the top all call (Bilal section 1)
        h = msg.get("header") or {}
        top = QFrame()
        top.setObjectName("ieTop")
        top.setStyleSheet(f"QFrame#ieTop {{ background:{self.SOFT}; border-radius:12px; }}")
        tl = QVBoxLayout(top)
        tl.setContentsMargins(12, 10, 12, 10)
        tl.setSpacing(5)
        for label, value in (("Household", h.get("household")),
                             ("Vehicles", h.get("vehicles")),
                             ("Client affordability", h.get("affordability"))):
            tl.addLayout(self._fact(label, value or "Pending"))
        lay.addWidget(top)

        # totals and DI
        inc, exp, di = msg.get("income") or {}, msg.get("expenditure") or {}, msg.get("di") or {}
        summ = QFrame()
        summ.setObjectName("ieSum")
        summ.setStyleSheet(f"QFrame#ieSum {{ background:white; border:1px solid {self.LINE};"
                           " border-radius:12px; }")
        sl = QVBoxLayout(summ)
        sl.setContentsMargins(12, 10, 12, 10)
        sl.setSpacing(6)
        sl.addLayout(self._total("Total income", inc.get("text") or "£0", inc.get("amber")))
        if view == "expenditure":
            sl.addLayout(self._total("Total outgoings", exp.get("text") or "£0",
                                     exp.get("amber")))
        if di.get("shown"):
            rule = QFrame()
            rule.setFixedHeight(1)
            rule.setStyleSheet(f"background:{self.LINE}; border:none;")
            sl.addWidget(rule)
            pending = di.get("value") is None
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(self._label(
                "Disposable income",
                f"font-size:13px; font-family:{FF}; font-weight:700; color:{self.INK};"))
            row.addStretch(1)
            # No red or green on DI, even negative (Bilal section 10).
            row.addWidget(self._label(
                di.get("text") or "",
                (f"font-size:12px; font-family:{FF}; font-weight:700; color:{self.AMBER};"
                 if pending else
                 f"font-size:14px; font-family:{FF}; font-weight:800; color:{self.INK};"),
                align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
            sl.addLayout(row)
            # The server's note whenever it sends one - also under a figure: "check: Relay
            # share not known" (K1), "check: <line>" (H7.3). None on a settled DI.
            if di.get("note"):
                sl.addWidget(self._label(
                    di["note"], f"font-size:11px; font-family:{FF}; color:{self.AMBER};",
                    align=Qt.AlignmentFlag.AlignRight))
        lay.addWidget(summ)

        if view == "income":
            lay.addWidget(self._section("Income"))
            groups = inc.get("groups") or []
            if not groups:
                lay.addWidget(self._label(
                    "Income sources appear here as the client gives them.",
                    f"font-size:12px; font-family:{FF}; color:{self.MUTED};", wrap=True))
            for g in groups:
                lay.addWidget(self._group(f"income.{g['key']}", g))
        else:
            # Income stays one click away (Bilal, answer 6), as one card.
            items = [i for g in (inc.get("groups") or []) for i in g.get("items") or []]
            lay.addWidget(self._section("Income"))
            lay.addWidget(self._group("income.all", {
                "label": "Income", "icon": "coins", "text": inc.get("text") or "£0",
                "amber": inc.get("amber"), "dot": None, "items": items}))
            lay.addWidget(self._section("Outgoings"))
            for g in exp.get("groups") or []:
                lay.addWidget(self._group(f"exp.{g['key']}", g))

    def _fact(self, label, value):
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(self._label(label, f"font-size:12px; font-family:{FF}; color:{self.MUTED};"))
        row.addStretch(1)
        pending = value == "Pending"
        val = self._label(
            value,
            (f"font-size:12px; font-family:{FF}; font-style:italic; color:{self.DIM};"
             if pending else
             f"font-size:12px; font-family:{FF}; font-weight:600; color:{self.INK};"),
            # Only a long value wraps ("1 adult, children aged 7 and 12"). A
            # wrapping label in a row is offered its smallest width, which
            # broke "£100–£150" in two at the dash.
            wrap=len(value) > 20,
            align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        val.setMaximumWidth(180)
        row.addWidget(val)
        return row

    def _total(self, label, text, amber):
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self._label(label, f"font-size:12px; font-family:{FF}; color:#55556E;"))
        row.addStretch(1)
        row.addWidget(self._label(
            text, f"font-size:12px; font-family:{FF}; font-weight:600;"
                  f" color:{self.AMBER if amber else self.INK};"))
        return row

    def _section(self, text):
        lab = self._label(text.upper(),
                          f"font-size:10px; font-family:{FF}; color:{self.MUTED};"
                          " letter-spacing:1px;")
        lab.setContentsMargins(2, 6, 0, 0)
        return lab

    def _dot(self, color, size=8):
        d = QLabel()
        d.setFixedSize(size, size)
        d.setStyleSheet(f"background:{color}; border:none; border-radius:{size // 2}px;")
        return d

    def _group(self, key, g):
        is_open = self._is_open(key)
        card = QFrame()
        card.setObjectName("ieGroup")
        card.setStyleSheet(f"QFrame#ieGroup {{ background:white; border:1px solid {self.LINE};"
                           " border-radius:12px; }")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)

        header = _IEHeader()
        header.setObjectName("ieHead")
        header.setCursor(Qt.CursorShape.PointingHandCursor)
        header.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        header.setStyleSheet("QWidget#ieHead { background:transparent; border-radius:12px; }"
                             "QWidget#ieHead:hover { background:#FAFAFE; }")
        header.clicked.connect(lambda k=key: self.toggle_group(k))
        hl = QHBoxLayout(header)
        hl.setContentsMargins(10, 8, 12, 8)
        hl.setSpacing(10)
        tile = QLabel()
        tile.setFixedSize(30, 30)
        tile.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tile.setStyleSheet("background:#F4F3FB; border:none; border-radius:8px;")
        tile.setPixmap(_ie_pixmap(g.get("icon") or "box", "#5B5B7A", 16))
        hl.addWidget(tile)
        hl.addWidget(_IEElide(g.get("label") or "",
                              f"background:transparent; border:none; font-size:13px;"
                              f" font-family:{FF}; font-weight:600; color:{self.INK};"), 1)
        text = g.get("text") or "Pending"
        pending = text == "Pending"
        if g.get("unresolved"):
            # Bilal, ref5544: "I did not know it was unresolved until I opened
            # it". The heading carries the amber mark, opened or not.
            hl.addWidget(self._dot(self.AMBER, 6), 0, Qt.AlignmentFlag.AlignVCenter)
        hl.addWidget(self._label(
            text,
            (f"font-size:12px; font-family:{FF}; font-style:italic; color:{self.DIM};"
             if pending else
             f"font-size:13px; font-family:{FF}; font-weight:600;"
             f" color:{self.AMBER if g.get('amber') else self.INK};")))
        if g.get("dot"):
            hl.addWidget(self._dot(self.DOTS.get(g["dot"], self.DOTS["grey"])))
        chev = QLabel()
        chev.setFixedSize(14, 14)
        chev.setStyleSheet("background:transparent; border:none;")
        chev.setPixmap(_ie_pixmap("chev_down" if is_open else "chev_right", "#A0A0B8", 14, 2))
        hl.addWidget(chev)
        cl.addWidget(header)

        if is_open:
            items = g.get("items") or []
            box = QWidget()
            box.setStyleSheet("background:transparent;")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(12, 0, 12, 6)
            bl.setSpacing(0)
            rule = QFrame()
            rule.setFixedHeight(1)
            rule.setStyleSheet(f"background:{self.LINE}; border:none;")
            bl.addWidget(rule)
            if not items:
                bl.addWidget(self._label(
                    "Nothing given yet.",
                    f"font-size:12px; font-family:{FF}; color:{self.MUTED}; padding:8px 0;"))
            for n, it in enumerate(items):
                if n:
                    line = QFrame()
                    line.setFixedHeight(1)
                    line.setStyleSheet("background:#F3F3F8; border:none;")
                    bl.addWidget(line)
                bl.addWidget(self._item(it, g.get("icon") or "box"))
            cl.addWidget(box)
        return card

    def toggle_parts(self, key):
        """Open or close one line's parts (Bilal, 11 Oct, Q3)."""
        self._open_parts[key] = not self._open_parts.get(key, False)
        self._rebuild()

    def _item(self, it, icon):
        off = it.get("state") == "pending"
        # Bilal, 11 Oct (Q3): a line made of several amounts (Netflix and Sky,
        # two phones, gym and swimming) opens to show them, each with its own
        # state. Only where the server sends more than one - every other line
        # is drawn exactly as before.
        parts = it.get("parts") or []
        expandable = len(parts) > 1
        if expandable:
            key = it.get("key") or it.get("label") or ""
            is_open = self._open_parts.get(key, False)
            w = _IEHeader()
            w.setCursor(Qt.CursorShape.PointingHandCursor)
            w.clicked.connect(lambda k=key: self.toggle_parts(k))
        else:
            w = QWidget()
        w.setStyleSheet("background:transparent;")
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 6, 0, 6)
        v.setSpacing(2)
        row = QHBoxLayout()
        row.setSpacing(9)
        ic = QLabel()
        ic.setFixedSize(14, 14)
        ic.setStyleSheet("background:transparent; border:none;")
        ic.setPixmap(_ie_pixmap(icon, "#C9C9D8" if off else "#8888A8", 14))
        row.addWidget(ic)
        row.addWidget(_IEElide(it.get("label") or "",
                               f"background:transparent; border:none; font-size:12px;"
                               f" font-family:{FF}; color:{self.DIM if off else '#3A3A55'};"), 1)
        row.addWidget(self._label(
            it.get("text") or "—",
            (f"font-size:12px; font-family:{FF}; color:{self.DIM};" if off else
             f"font-size:12px; font-family:{FF}; font-weight:600; color:{self.INK};")))
        if expandable:
            chev = QLabel()
            chev.setObjectName("iePartsChev")
            chev.setFixedSize(12, 12)
            chev.setStyleSheet("background:transparent; border:none;")
            chev.setPixmap(_ie_pixmap("chev_down" if is_open else "chev_right",
                                      "#A0A0B8", 12, 2))
            row.addWidget(chev)
        v.addLayout(row)
        if it.get("flag"):
            fl = QHBoxLayout()
            fl.setContentsMargins(23, 0, 0, 0)
            fl.setSpacing(5)
            fl.addWidget(self._dot(self.AMBER, 6), 0, Qt.AlignmentFlag.AlignVCenter)
            fl.addWidget(self._label(it["flag"], f"font-size:11px; font-family:{FF};"
                                                 f" font-weight:600; color:{self.AMBER};"), 1)
            v.addLayout(fl)
        if expandable and is_open:
            for p in parts:
                v.addWidget(self._part(p))
        elif it.get("note"):
            # Information, not a warning: "£100 of it paid from PIP/DLA".
            v.addWidget(self._label(it["note"], f"font-size:11px; font-family:{FF};"
                                                f" color:{self.MUTED}; padding-left:23px;"))
        return w

    def _part(self, p):
        """One part under an opened line: its name, its figure, and - amber -
        why it is not settled."""
        box = QWidget()
        box.setObjectName("iePart")
        box.setStyleSheet("background:transparent;")
        pv = QVBoxLayout(box)
        pv.setContentsMargins(23, 2, 0, 0)
        pv.setSpacing(1)
        pr = QHBoxLayout()
        pr.setSpacing(8)
        pr.addWidget(_IEElide(p.get("label") or "",
                              f"background:transparent; border:none; font-size:11px;"
                              f" font-family:{FF}; color:#55556E;"), 1)
        pr.addWidget(self._label(
            p.get("text") or "—",
            f"font-size:11px; font-family:{FF}; font-weight:600;"
            f" color:{self.AMBER if p.get('flag') else self.INK};"))
        pv.addLayout(pr)
        if p.get("flag"):
            fl = QHBoxLayout()
            fl.setSpacing(5)
            fl.addWidget(self._dot(self.AMBER, 6), 0, Qt.AlignmentFlag.AlignVCenter)
            fl.addWidget(self._label(p["flag"], f"font-size:11px; font-family:{FF};"
                                                f" font-weight:600; color:{self.AMBER};"), 1)
            pv.addLayout(fl)
        return box


class _DraggableWidget(QWidget):
    """A widget that lets the user drag the frameless window."""

    def __init__(self, window: QMainWindow, parent=None):
        super().__init__(parent)
        self._window = window
        self._drag_pos = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = (
                event.globalPosition().toPoint()
                - self._window.frameGeometry().topLeft()
            )
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.MouseButton.LeftButton and self._drag_pos is not None:
            self._window.move(
                event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        super().mouseReleaseEvent(event)


# ──────────────────────────────────────────────────────────────
class MainWindow(QMainWindow):
    # Cross-thread bridge: the ws receiver thread emits this; Qt delivers it
    # on the GUI thread (QueuedConnection). QTimer can't be used from a worker
    # thread — it has no event loop, so the callback would never fire.
    server_message = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.server_message.connect(self._handle_server_message)
        self.setWindowTitle("Spark Flow")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(460, 600)
        self._settings = QSettings(ORG, APP)

        _init_icons()

        # Auth / config state
        self._token: str = self._settings.value("auth/token", "") or ""
        # Long-lived refresh token + when the id token expires, for silent renewal
        # so an idle widget never gets logged out mid-shift.
        self._refresh_token: str = self._settings.value("auth/refresh_token", "") or ""
        # How that session was signed in (single sign-on, or email and password), so a
        # renewal goes to the right place. No auth/method = a session from before SSO.
        set_session_auth(self._settings.value("auth/method", "firebase") or "firebase",
                         _load_json_setting(self._settings, "auth/sso_session"))
        # The backend's last /auth/sso-config answer (sso_sign_in.py), so the sign-in
        # screen is right at once; refreshed whenever the screen is shown. With none,
        # or SSO off for the widget, the screen is exactly the email/password one.
        self._sso_cfg: dict = _load_json_setting(self._settings, "auth/sso_config")
        self._sso_use_password: bool = False   # the agent chose email/password instead
        self._sso_cfg_fetch = SsoConfigFetch(self)
        self._sso_cfg_fetch.loaded.connect(self._on_sso_config)
        self._sso_cfg_thread: "threading.Thread | None" = None
        self._token_expiry: float = 0.0        # epoch secs; 0 = unknown -> refresh soon
        self._refresh_inflight: bool = False
        self._refresh_worker: "RefreshWorker | None" = None
        # Cached agent identity. Persisted so a restart with no network still knows who
        # is signed in (name + agent id for the dialer control connection) instead of
        # waiting on /api/me.
        self._user: dict = _load_json_setting(self._settings, "auth/user")
        # Backoff for retrying a startup validation that failed transiently.
        self._validate_retry_secs: int = 0
        # Auto-update state: checked once per run; an update found mid-call is held
        # here and applied as soon as the agent is off the phone.
        self._update_checked: bool = False
        # True while signed out: the window pins itself on screen (see
        # _enter_logged_out_mode). Set before any UI is built so the close/minimise
        # guards can read it safely.
        self._logged_out_sticky: bool = False
        self._resurface_timer = None
        self._update_worker = None
        self._pending_update: tuple | None = None
        self._update_attempts: dict = {}
        self._config: dict = {}
        # Active department key for this widget (from the loaded config; the
        # dialer can switch it per call leg, e.g. on a transfer).
        self._active_department: str = ""
        # Dialer call metadata stashed by _handle_dialer_activate and consumed
        # (one-shot) by the next _start_recording. None for manual calls.
        self._pending_dialer_meta: dict | None = None
        # The dialer metadata of the call being recorded and when it was started
        # (None for a manual call), to tell a repeated start from a new call; and
        # a dialer start that arrived while a call was still connecting (F3).
        self._call_dialer_meta: dict | None = None
        self._call_started_at: float = 0.0
        self._queued_activate: dict | None = None
        # First-run mic-setup gate: dims the widget + shows a setup card until the
        # agent picks a microphone. Blocks recording (incl. dialer auto-start).
        self._mic_gate_active: bool = False
        self._mic_gate_overlay = None   # lazily built QFrame overlay
        # Whether the current call's server runs live transcription/compliance.
        # Set from the session_started ack; gates the post-call compliance summary.
        self._live_pipeline: bool = True
        # Connecting-to-server state: connect() runs on a worker thread so Start
        # never freezes the UI. _pending_streamer holds it until the worker reports.
        self._starting: bool = False
        self._pending_streamer = None
        self._start_worker = None
        # Persistent control connection (Option A): identifies the agent at login
        # so the dialer can reach an idle widget. Stable client id per widget run.
        self._control = None
        self._control_client_id = str(uuid.uuid4())
        self._company_name: str = ""
        self._api_base = self._settings.value("api/base_url", DEFAULT_API_BASE_URL)
        self._ws_url = self._settings.value("ws/url", DEFAULT_RECORDING_WS)
        self._migrate_server_urls()

        # Recording state
        self._recording = False
        self._paused = False        # PCI pause: True = audio dropped (card capture)
        self._elapsed = 0
        self._mic_thread: RecordingThread | None = None
        self._spk_thread: RecordingThread | None = None
        self._streamer:   AudioStreamer | None = None
        self._streams_started = 0

        # Live compliance state for this call
        self._all_criteria_labels: dict = {}   # id -> label
        self._missing_ids: set = set()

        self._login_worker: LoginWorker | None = None
        self._validate_worker: ValidateWorker | None = None

        self._pa = _new_pyaudio()
        self._mic_devices: list[dict] = []
        self._spk_devices: list[dict] = []
        self._all_devices: list[dict] = []   # incl. output-only; see _enumerate_devices

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)

        # Polls for hot-plugged audio devices (e.g. a Bluetooth headset connected
        # after launch). Runs only while the setup gate or Settings panel is open
        # — never during a call. See _start_rescan_poll / _stop_rescan_poll.
        self._rescan_timer = QTimer(self)
        self._rescan_timer.setInterval(2000)
        self._rescan_timer.timeout.connect(self._rescan_devices)

        # Silently renew the auth token before it expires so an idle widget never
        # gets logged out mid-shift. Checks every few minutes and refreshes when the
        # token is within ~10 min of its ~1-hour expiry. Harmless before login
        # (no-op until there's a token + refresh token).
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(240000)   # 4 minutes
        self._refresh_timer.timeout.connect(self._maybe_refresh_token)
        self._refresh_timer.start()

        # Bound how long undeliverable call audio lingers on the agent's machine.
        purged = purge_old_spools()
        if purged:
            print(f"[buffer] purged {purged} stale spool file(s)")

        self._build_ui()
        self._build_tray()
        self._enumerate_devices()
        # Apply after the event loop starts so it runs AFTER Qt's stylesheet
        # polish (which rebuilds widget fonts and would otherwise drop it).
        QTimer.singleShot(0, self._apply_font_smoothing)

        # Decide which page to show first.
        if self._token:
            self._stack.setCurrentWidget(self._page_main)
            self._validate_stored_token()
        else:
            # No stored session (fresh install, or a previous sign-out). The widget can
            # auto-start minimised at Windows login, which would hide the login screen
            # entirely — so make it sticky here too.
            self._enter_logged_out_mode("Sign in to start recording calls.")

    def showEvent(self, event):
        super().showEvent(event)
        # Per-monitor DPI: when the window is dragged to a screen with a
        # different scale factor, stale geometry mangles the frameless layout
        # and text renders soft. Re-sync after Qt finishes the DPI switch.
        wh = self.windowHandle()
        if wh is not None and not getattr(self, "_screen_hook_installed", False):
            self._screen_hook_installed = True
            wh.screenChanged.connect(self._on_screen_changed)

    def _on_screen_changed(self, _screen):
        QTimer.singleShot(0, self._refit_after_screen_change)

    def _refit_after_screen_change(self):
        self._apply_font_smoothing()
        lay = self.centralWidget().layout() if self.centralWidget() else None
        if lay is not None:
            lay.activate()
        # re-fit width to the (possibly rescaled) layout, keep height behavior
        hint = self.sizeHint()
        self.resize(max(hint.width(), self.minimumWidth()),
                    max(hint.height(), self.minimumHeight()))

    def _apply_font_smoothing(self):
        """Force antialiased / fully-hinted text on every label & button.

        Qt builds fresh QFonts from stylesheet `font-*` rules, which can drop
        the smoothing strategy set on the application font — this re-applies it
        per widget while preserving each one's size/weight/family.
        """
        _smooth_fonts(self)

    # ── Top-level layout: stacked login / main ────────────────
    def _build_ui(self):
        root = QWidget(self)
        root.setStyleSheet("background:transparent;")
        self.setCentralWidget(root)
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        self._stack = QStackedWidget()
        root_lay.addWidget(self._stack)

        self._page_login = self._build_login_page()
        self._page_main = self._build_main_page()
        self._stack.addWidget(self._page_login)
        self._stack.addWidget(self._page_main)

    # ── Login page (web view) ─────────────────────────────────
    def _build_login_page(self) -> QWidget:
        # Transparent page so the dark card floats on the desktop (matches the
        # main widget's floating cards). The DARK comes from the card (a QFrame,
        # which paints its background reliably) — not the page.
        page = _DraggableWidget(self)
        page.setStyleSheet("background:transparent;")
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # Centre the dark card.
        center = QHBoxLayout()
        center.setContentsMargins(16, 16, 16, 16)
        center.addStretch()

        card = QFrame()
        card.setObjectName("loginCard")
        card.setFixedWidth(360)
        # Dark, slightly transparent panel.
        card.setStyleSheet(
            "QFrame#loginCard { background: rgba(13,9,20,0.92);"
            " border:1px solid rgba(255,255,255,0.10); border-radius:18px; }")
        c = QVBoxLayout(card)
        c.setContentsMargins(30, 24, 30, 30)
        c.setSpacing(0)

        # Slim window-control row (minimise / close) inside the card.
        bar_lay = QHBoxLayout()
        bar_lay.setContentsMargins(0, 0, 0, 0)
        bar_lay.setSpacing(2)
        bar_lay.addStretch()
        for sym, slot in (("—", self.showMinimized), ("✕", self.close)):
            b = QPushButton(sym)
            b.setFixedSize(26, 22)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(
                "QPushButton { background:transparent; color:#B9B9D6; border:none;"
                f" font-size:12px; font-family:{FF}; border-radius:6px; }}"
                "QPushButton:hover { background: rgba(255,255,255,0.10); color:#FFFFFF; }")
            b.clicked.connect(slot)
            bar_lay.addWidget(b)
        c.addLayout(bar_lay)
        c.addSpacing(4)

        # ── Header: logo + title + subtitle ───────────────────
        logo = QLabel()
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pix = QPixmap(resource_path("assets/icon.png"))
        if not pix.isNull():
            dpr = _dpr()
            pix = pix.scaledToHeight(
                round(72 * dpr), Qt.TransformationMode.SmoothTransformation)
            pix.setDevicePixelRatio(dpr)
            logo.setPixmap(pix)
        c.addWidget(logo)
        c.addSpacing(14)

        title = QLabel("Spark Flow")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet(
            f"color:#FFFFFF; font-size:27px; font-weight:700; font-family:{FF};")
        c.addWidget(title)
        c.addSpacing(6)

        subtitle = QLabel("Sign in to start compliance-coached calls")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet(
            f"color: rgba(255,255,255,0.72); font-size:13px; font-family:{FF};")
        c.addWidget(subtitle)
        c.addSpacing(28)

        # Dark translucent inputs with a blue boundary.
        field_qss = (
            "QLineEdit { background: rgba(255,255,255,0.05);"
            " border:1px solid rgba(79,141,255,0.55); border-radius:10px;"
            f" color:#FFFFFF; padding:12px 14px; font-size:14px; font-family:{FF}; }}"
            "QLineEdit:focus { border:1px solid #4F8DFF; }"
        )

        # ── Email ─────────────────────────────────────────────
        self._email_edit = QLineEdit()
        self._email_edit.setPlaceholderText("Email address")
        self._email_edit.setStyleSheet(field_qss)
        self._email_edit.addAction(
            svg_icon("mail", "#AEB4C6"), QLineEdit.ActionPosition.LeadingPosition)
        self._style_placeholder(self._email_edit)
        c.addWidget(self._email_edit)
        c.addSpacing(14)

        # ── Password (+ show/hide eye) ────────────────────────
        self._pw_edit = QLineEdit()
        self._pw_edit.setPlaceholderText("Password")
        self._pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._pw_edit.setStyleSheet(field_qss)
        self._pw_edit.addAction(
            svg_icon("lock", "#AEB4C6"), QLineEdit.ActionPosition.LeadingPosition)
        self._style_placeholder(self._pw_edit)
        self._pw_action = self._pw_edit.addAction(
            svg_icon("eye", "#AEB4C6"), QLineEdit.ActionPosition.TrailingPosition)
        self._pw_action.triggered.connect(self._toggle_password_echo)
        self._pw_edit.returnPressed.connect(self._attempt_login)
        c.addWidget(self._pw_edit)
        c.addSpacing(22)

        # ── Sign In button ────────────────────────────────────
        self._signin_btn = QPushButton("Sign In")
        self._signin_btn.setObjectName("signin")
        self._signin_btn.setFixedHeight(46)
        self._signin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._signin_btn.setStyleSheet(
            "QPushButton#signin { background:#2563EB; color:#FFFFFF; border:none;"
            f" border-radius:12px; font-size:14px; font-weight:700; font-family:{FF}; }}"
            "QPushButton#signin:hover { background:#1D4ED8; }"
            "QPushButton#signin:disabled { background:#2C4A86; color: rgba(255,255,255,0.65); }")
        self._signin_btn.clicked.connect(self._attempt_login)
        c.addWidget(self._signin_btn)

        # ── Forgot password (self-service; no admin needed) ───
        self._forgot_btn = QPushButton("Forgot password?")
        self._forgot_btn.setObjectName("forgot")
        self._forgot_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._forgot_btn.setFlat(True)
        self._forgot_btn.setStyleSheet(
            "QPushButton#forgot { background:transparent; border:none; color:#93B4FF;"
            f" font-size:12px; font-family:{FF}; padding:8px 0 0 0; }}"
            "QPushButton#forgot:hover { color:#C7D8FF; text-decoration:underline; }"
            "QPushButton#forgot:disabled { color: rgba(147,180,255,0.45); }")
        self._forgot_btn.clicked.connect(self._attempt_forgot_password)
        c.addWidget(self._forgot_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        # ── Single sign-on: switch sign-in kind / Cancel (sso_sign_in.py) ──
        # Hidden unless the backend offers SSO in the widget; a hidden widget takes no
        # room, so without SSO this screen is exactly what it was.
        self._alt_signin_btn = QPushButton("")
        self._alt_signin_btn.setObjectName("altsignin")
        self._alt_signin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._alt_signin_btn.setFlat(True)
        self._alt_signin_btn.setStyleSheet(
            "QPushButton#altsignin { background:transparent; border:none; color:#93B4FF;"
            f" font-size:12px; font-family:{FF}; padding:8px 0 0 0; }}"
            "QPushButton#altsignin:hover { color:#C7D8FF; text-decoration:underline; }")
        self._alt_signin_btn.clicked.connect(self._on_alt_signin)
        self._alt_signin_btn.hide()
        c.addWidget(self._alt_signin_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        # ── Error line ────────────────────────────────────────
        self._login_error = QLabel("")
        self._login_error.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._login_error.setWordWrap(True)
        self._login_error.setStyleSheet(
            f"color:#FCA5A5; font-size:13px; font-family:{FF};")
        c.addSpacing(12)
        c.addWidget(self._login_error)

        center.addWidget(card)
        center.addStretch()
        v.addStretch()
        v.addLayout(center)
        v.addStretch()
        self._apply_signin_mode()
        return page

    # ── Single sign-on on the sign-in screen (sso_sign_in.py) ──────────────
    def _sso_offered(self) -> bool:
        return sso_sign_in.widget_offered(self._sso_cfg)

    def _sso_mode(self) -> bool:
        """Is the screen showing the company-account sign-in (rather than email and
        password)? Passwords switched off on the backend leave no choice."""
        if not self._sso_offered():
            return False
        return not (self._sso_use_password and self._sso_cfg.get("password_sign_in", True))

    def _sso_busy(self) -> bool:
        """Waiting for the browser. Read from the screen's own busy state, not the
        thread: a finished worker can still be running for a moment after it reported,
        and its Cancel must not linger on the screen after a failure."""
        w = getattr(self, "_login_worker", None)
        return bool(not self._signin_btn.isEnabled() and getattr(w, "sso_config", None))

    def _apply_signin_mode(self) -> None:
        """Show the sign-in screen the backend asked for. Without SSO offered: the
        email/password screen exactly as before (the extra link hidden)."""
        sso = self._sso_mode()
        for w in (self._email_edit, self._pw_edit, self._forgot_btn):
            w.setVisible(not sso)
        busy = not self._signin_btn.isEnabled()
        if sso:
            self._signin_btn.setText("Finish signing in in your browser…" if busy
                                     else "Sign in with your company account")
        else:
            self._signin_btn.setText("Signing in…" if busy else "Sign In")
        if self._sso_busy():
            alt = "Cancel"
        elif not self._sso_offered() or busy:
            alt = ""
        elif sso:
            alt = ("Sign in with email and password instead"
                   if self._sso_cfg.get("password_sign_in", True) else "")
        else:
            alt = "Sign in with your company account instead"
        self._alt_signin_btn.setText(alt)
        self._alt_signin_btn.setVisible(bool(alt))

    def _on_alt_signin(self) -> None:
        if self._sso_busy():
            self._login_worker.cancel()     # the worker stops waiting and reports "cancelled"
            return
        self._sso_use_password = self._sso_mode()
        self._login_error.setText("")
        self._apply_signin_mode()

    def _refresh_sso_config(self) -> None:
        """Ask the backend (again) whether to offer SSO; the screen follows the answer."""
        if self._sso_cfg_thread is not None and self._sso_cfg_thread.is_alive():
            return
        base = (self._api_edit.text().strip() if hasattr(self, "_api_edit") else "") or self._api_base
        self._sso_cfg_thread = self._sso_cfg_fetch.start(base)

    def _on_sso_config(self, cfg) -> None:
        if not isinstance(cfg, dict):
            return                      # unreachable: keep the screen as it is
        self._sso_cfg = cfg
        try:
            self._settings.setValue("auth/sso_config", json.dumps(cfg))
        except Exception:
            pass
        self._apply_signin_mode()

    def _style_placeholder(self, edit: QLineEdit):
        pal = edit.palette()
        pal.setColor(pal.ColorRole.PlaceholderText, QColor(255, 255, 255, 140))
        pal.setColor(pal.ColorRole.Text, QColor("#FFFFFF"))
        edit.setPalette(pal)

    def _toggle_password_echo(self):
        if self._pw_edit.echoMode() == QLineEdit.EchoMode.Password:
            self._pw_edit.setEchoMode(QLineEdit.EchoMode.Normal)
            self._pw_action.setIcon(svg_icon("eye_off", "#AEB4C6"))
        else:
            self._pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self._pw_action.setIcon(svg_icon("eye", "#AEB4C6"))

    def _attempt_forgot_password(self):
        """Email a reset link for whatever is in the email box.

        Reuses the email field rather than opening a dialog: the agent has usually just
        typed it and failed to sign in, so it is already there.
        """
        email = self._email_edit.text().strip()
        if not email or "@" not in email:
            self._login_error.setText("Enter your email address first, then click "
                                      "“Forgot password?”.")
            return
        self._login_error.setText("")
        self._forgot_btn.setEnabled(False)
        self._forgot_btn.setText("Sending…")
        self._forgot_worker = ForgotPasswordWorker(self._api_base, email, self)
        self._forgot_worker.succeeded.connect(self._on_forgot_sent)
        self._forgot_worker.failed.connect(self._on_forgot_failed)
        self._forgot_worker.start()

    def _on_forgot_sent(self):
        self._forgot_btn.setEnabled(True)
        self._forgot_btn.setText("Forgot password?")
        # Deliberately worded like the server's reply: we must not reveal whether the
        # address is registered, so this says the same thing either way.
        self._login_error.setStyleSheet(
            f"color:#86EFAC; font-size:13px; font-family:{FF};")
        self._login_error.setText(
            "If that email is registered, a reset link is on its way. "
            "Check your inbox, set a new password, then sign in here.")

    def _on_forgot_failed(self, msg: str):
        self._forgot_btn.setEnabled(True)
        self._forgot_btn.setText("Forgot password?")
        self._login_error.setStyleSheet(
            f"color:#FCA5A5; font-size:13px; font-family:{FF};")
        self._login_error.setText(msg)

    def _attempt_login(self):
        # The error line doubles as the reset-email confirmation (green); put it back to
        # red so a failed login after a reset request isn't rendered as success.
        self._login_error.setStyleSheet(
            f"color:#FCA5A5; font-size:13px; font-family:{FF};")
        if self._sso_mode():
            # Single sign-on: the browser opens on the company sign-in page.
            if self._sso_busy():
                return
            self._set_login_busy(True)
            self._on_login_requested("", "", True, sso_config=dict(self._sso_cfg))
            self._apply_signin_mode()       # shows Cancel while the browser is open
            return
        email = self._email_edit.text().strip()
        password = self._pw_edit.text()
        if not email or not password:
            self._login_error.setText("Enter your email and password.")
            return
        self._set_login_busy(True)
        # No "remember me" control any more — always persist the session token.
        self._on_login_requested(email, password, True)

    def _set_login_busy(self, busy: bool):
        self._signin_btn.setDisabled(busy)
        self._signin_btn.setText("Signing in…" if busy else "Sign In")
        if busy:
            self._login_error.setText("")
        if self._sso_offered():
            self._apply_signin_mode()       # the SSO wording, and the link's state

    # ── Main page (front card + summary + settings + pill) ────
    def _build_main_page(self) -> QWidget:
        INPUT_STYLE = (
            "QLineEdit, QComboBox {"
            f"  height:40px; border-radius:10px;"
            "  border:1px solid #E8E8F0;"
            f"  padding:0 12px; font-size:13px; font-family:{FF};"
            "  background:#F7F7FB; color:#1A1A2E;"
            "}"
            "QLineEdit:disabled, QComboBox:disabled {"
            "  background:#EBEBF0; color:#AAAACC;"
            "}"
            "QComboBox QAbstractItemView {"
            "  background:#FFFFFF; color:#1A1A2E;"
            "  selection-background-color:#6B4EFF; selection-color:#FFFFFF;"
            "  border:1px solid #E8E8F0; border-radius:8px;"
            f"  font-size:13px; font-family:{FF};"
            "}"
        )
        LABEL_STYLE = f"font-size:12px; font-family:{FF}; color:#1A1A2E;"
        SECTION_STYLE = (
            f"font-size:10px; font-family:{FF}; text-transform:uppercase;"
            " color:#8888A8; letter-spacing:1px;"
        )

        page = _DraggableWidget(self)
        page.setStyleSheet("background:transparent;")
        outer = QHBoxLayout(page)
        outer.setSpacing(6)
        outer.setContentsMargins(16, 16, 16, 16)

        # ── FRONT CARD ────────────────────────────────────────
        self._front_card = QFrame()
        self._front_card.setFixedWidth(340)
        self._front_card.setObjectName("frontCard")
        self._front_card.setStyleSheet(
            "QFrame#frontCard { background:white; border-radius:18px; }")
        front_lay = QVBoxLayout(self._front_card)
        front_lay.setSpacing(10)
        front_lay.setContentsMargins(24, 24, 24, 24)

        self._company_lbl = QLabel("Spark Flow")
        self._company_lbl.setStyleSheet(
            f"font-size:17px; font-weight:700; font-family:{FF}; color:#1A1A2E;")
        front_lay.addWidget(self._company_lbl)

        subtitle_lbl = QLabel("Securely capturing your call")
        subtitle_lbl.setStyleSheet(f"font-size:12px; font-family:{FF}; color:#8888A8;")
        front_lay.addWidget(subtitle_lbl)

        agent_row = QHBoxLayout()
        logged_lbl = QLabel("Logged in as:")
        logged_lbl.setStyleSheet(f"font-size:11px; font-family:{FF}; color:#8888A8;")
        self._agent_display_lbl = QLabel("Not Set")
        self._agent_display_lbl.setStyleSheet(
            f"font-size:12px; font-family:{FF}; font-weight:500; color:#1A1A2E;")
        agent_row.addWidget(logged_lbl)
        agent_row.addSpacing(4)
        agent_row.addWidget(self._agent_display_lbl)
        agent_row.addStretch()
        front_lay.addLayout(agent_row)

        self._status_chip = QLabel("● Ready to Record")
        self._status_chip.setStyleSheet(
            "background:#F0FDF4; color:#22C55E; border-radius:12px;"
            f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")
        self._status_chip.setFixedHeight(28)
        front_lay.addWidget(self._status_chip)

        hr1 = QFrame()
        hr1.setFrameShape(QFrame.Shape.HLine)
        hr1.setStyleSheet("background:#E8E8F0; border:none; max-height:1px;")
        front_lay.addWidget(hr1)

        sec_lbl = QLabel("SESSION DETAILS")
        sec_lbl.setStyleSheet(SECTION_STYLE)
        front_lay.addWidget(sec_lbl)

        self._cust_lbl = QLabel("Customer Name")
        self._cust_lbl.setStyleSheet(LABEL_STYLE)
        front_lay.addWidget(self._cust_lbl)
        self._customer_name_edit = QLineEdit()
        self._customer_name_edit.setPlaceholderText("e.g. John Smith")
        self._customer_name_edit.setStyleSheet(INPUT_STYLE)
        front_lay.addWidget(self._customer_name_edit)

        self._ref_lbl = QLabel("Reference ID")
        self._ref_lbl.setStyleSheet(LABEL_STYLE)
        front_lay.addWidget(self._ref_lbl)
        self._reference_edit = QLineEdit()
        self._reference_edit.setPlaceholderText("e.g. REF-12345")
        self._reference_edit.setStyleSheet(INPUT_STYLE)
        front_lay.addWidget(self._reference_edit)

        self._timer_lbl = QLabel("")
        self._timer_lbl.setStyleSheet("font-size:12px; color:#8888A8;")
        front_lay.addWidget(self._timer_lbl)

        front_lay.addStretch()

        self._rec_btn = QPushButton("Start Call Recording")
        self._rec_btn.setFixedHeight(46)
        self._rec_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._rec_btn.setStyleSheet(
            "QPushButton {"
            f"  background:#6B4EFF; color:white; border:none;"
            f"  border-radius:12px; font-size:14px; font-family:{FF}; font-weight:700;"
            "}"
            "QPushButton:hover { background:#5438D6; }")
        self._rec_btn.clicked.connect(self._toggle_recording)
        front_lay.addWidget(self._rec_btn)

        # ── PCI PAUSE — drop audio while the customer reads card details ──
        # Hidden until recording starts. State-driven (see _set_paused) so a
        # future dialer pause/resume trigger drives the same machine.
        self._pause_btn = QPushButton("Pause for Card Payment")
        self._pause_btn.setFixedHeight(44)
        self._pause_btn.setIconSize(QSize(19, 19))
        self._pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_btn.setVisible(False)
        self._pause_btn.clicked.connect(self._toggle_pause)
        front_lay.addWidget(self._pause_btn)
        self._style_pause_btn()

        # ── LIVE COMPLIANCE PANEL — own floating column, left of the card ──
        # (inside the card it fought the form for vertical space and the
        #  chips collapsed once 2+ alerts were showing)
        # ── ALERTS COLUMN — further left again ────────────────────────
        # Things that cannot be taken back once said: the safety card, and the
        # do-not-say warnings for the section the call is in. Its own column
        # because it is a different KIND of thing from a checklist - a "do not
        # say this" buried in a list of "you still need to ask this" reads as
        # one more item rather than a stop sign. Hidden until it has something.
        self._alerts_panel = AdvisorAlertsPanel()
        outer.addWidget(self._alerts_panel, 0, Qt.AlignmentFlag.AlignTop)

        self._compliance_panel = ComplianceAlertPanel()
        outer.addWidget(self._compliance_panel, 0, Qt.AlignmentFlag.AlignTop)

        outer.addWidget(self._front_card)

        # ── SUMMARY CARD (hidden until a call ends) ───────────
        self._summary_card = SummaryScreen()
        self._summary_card.setVisible(False)
        self._summary_card.new_call_requested.connect(self._on_new_call)
        outer.addWidget(self._summary_card)

        # ── SETTINGS CARD (audio + advanced only) ─────────────
        self._settings_card = QFrame()
        self._settings_card.setFixedWidth(340)
        self._settings_card.setObjectName("settingsCard")
        self._settings_card.setStyleSheet(
            "QFrame#settingsCard { background:white; border-radius:18px; }")
        self._settings_card.setVisible(False)
        settings_lay = QVBoxLayout(self._settings_card)
        settings_lay.setSpacing(10)
        settings_lay.setContentsMargins(24, 24, 24, 24)

        s_title = QLabel("Settings")
        s_title.setStyleSheet(
            f"font-size:17px; font-weight:700; font-family:{FF}; color:#1A1A2E;")
        settings_lay.addWidget(s_title)

        audio_sec = QLabel("AUDIO")
        audio_sec.setStyleSheet(SECTION_STYLE)
        settings_lay.addWidget(audio_sec)

        mic_lbl = QLabel("Your Voice")
        mic_lbl.setStyleSheet(LABEL_STYLE)
        settings_lay.addWidget(mic_lbl)
        self._mic_combo = QComboBox()
        self._mic_combo.setStyleSheet(INPUT_STYLE)
        # Remember the agent's manual mic pick. `activated` fires only on a real
        # user selection (not programmatic setCurrentIndex), so re-selecting the
        # saved device on launch won't loop back and overwrite it.
        self._mic_combo.activated.connect(self._on_mic_selected)
        settings_lay.addWidget(self._mic_combo)

        spk_lbl = QLabel("Customer Voice")
        spk_lbl.setStyleSheet(LABEL_STYLE)
        settings_lay.addWidget(spk_lbl)
        self._spk_combo = QComboBox()
        self._spk_combo.setStyleSheet(INPUT_STYLE)
        # Remember the agent's manual speaker pick (same one-shot rule as the mic).
        self._spk_combo.activated.connect(self._on_spk_selected)
        settings_lay.addWidget(self._spk_combo)

        rescan_btn = QPushButton("  Rescan devices")
        rescan_btn.setIcon(svg_icon("refresh", "#6B4EFF", 16))
        rescan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        rescan_btn.setStyleSheet(
            "QPushButton { background:transparent; color:#6B4EFF; border:none;"
            " font-size:12px; font-weight:600; text-align:left; }"
            " QPushButton:hover { color:#5438D6; }")
        rescan_btn.clicked.connect(self._rescan_devices)
        settings_lay.addWidget(rescan_btn)

        hr2 = QFrame()
        hr2.setFrameShape(QFrame.Shape.HLine)
        hr2.setStyleSheet("background:#E8E8F0; border:none; max-height:1px;")
        settings_lay.addWidget(hr2)

        adv_sec = QLabel("ADVANCED")
        adv_sec.setStyleSheet(SECTION_STYLE)
        settings_lay.addWidget(adv_sec)

        api_lbl = QLabel("API base URL")
        api_lbl.setStyleSheet(LABEL_STYLE)
        settings_lay.addWidget(api_lbl)
        self._api_edit = QLineEdit(self._api_base)
        self._api_edit.setStyleSheet(INPUT_STYLE)
        settings_lay.addWidget(self._api_edit)

        ws_lbl = QLabel("Recording server URL")
        ws_lbl.setStyleSheet(LABEL_STYLE)
        settings_lay.addWidget(ws_lbl)
        self._ws_edit = QLineEdit(self._ws_url)
        self._ws_edit.setStyleSheet(INPUT_STYLE)
        settings_lay.addWidget(self._ws_edit)

        settings_lay.addStretch()

        save_btn = QPushButton("Save Settings")
        save_btn.setFixedHeight(46)
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.setStyleSheet(
            "QPushButton {"
            f"  background:#6B4EFF; color:white; border:none;"
            f"  border-radius:12px; font-size:14px; font-family:{FF}; font-weight:700;"
            "}"
            "QPushButton:hover { background:#5438D6; }")
        save_btn.clicked.connect(self._save_settings)
        settings_lay.addWidget(save_btn)

        logout_btn = QPushButton("Log Out")
        logout_btn.setFixedHeight(38)
        logout_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        logout_btn.setStyleSheet(
            "QPushButton {"
            "  background:transparent; color:#DC2626; border:1px solid #F0C0C0;"
            f"  border-radius:10px; font-size:13px; font-family:{FF}; font-weight:700;"
            "}"
            "QPushButton:hover { background:#FFF5F5; }")
        logout_btn.clicked.connect(self._logout)
        settings_lay.addWidget(logout_btn)

        outer.addWidget(self._settings_card)

        # ── LIVE I&E PANEL — its own column, right of the card ──
        # Hidden until the server sends a visible `ie_panel` message, and a
        # hidden widget takes neither space nor spacing in this row, so every
        # call without the panel lays out exactly as before. See IEPanel.
        self._ie_panel = IEPanel()
        self._ie_shift = 0
        outer.addWidget(self._ie_panel)

        # ── PILL SIDEBAR ──────────────────────────────────────
        pill = QFrame()
        pill.setFixedWidth(52)
        pill.setObjectName("sidebarPill")
        pill.setStyleSheet("QFrame#sidebarPill { background:#1C1C2E; border-radius:26px; }")
        pill_lay = QVBoxLayout(pill)
        pill_lay.setContentsMargins(6, 16, 6, 16)
        pill_lay.setSpacing(10)
        pill_lay.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)

        self._pill_rec_btn = QPushButton("⏺")
        self._pill_rec_btn.setFixedSize(40, 40)
        self._pill_rec_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pill_rec_btn.setStyleSheet(
            "QPushButton { background:transparent; color:white; border:none;"
            " font-size:16px; border-radius:20px; }"
            "QPushButton:hover { background:#2D2D45; }")
        self._pill_rec_btn.clicked.connect(self._toggle_recording)
        pill_lay.addWidget(self._pill_rec_btn)

        self._pill_settings_btn = QPushButton("⚙")
        self._pill_settings_btn.setFixedSize(40, 40)
        self._pill_settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pill_settings_btn.setStyleSheet(
            "QPushButton { background:transparent; color:white; border:none;"
            " font-size:16px; border-radius:20px; }"
            "QPushButton:hover { background:#2D2D45; }")
        self._pill_settings_btn.clicked.connect(self._toggle_settings)
        pill_lay.addWidget(self._pill_settings_btn)

        pill_lay.addStretch()

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(40, 40)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            "QPushButton { background:transparent; color:#8888A8; border:none;"
            " font-size:14px; border-radius:20px; }"
            "QPushButton:hover { background:#2D2D45; color:white; }")
        close_btn.clicked.connect(self.close)
        pill_lay.addWidget(close_btn)

        outer.addWidget(pill)
        return page

    # ── Login handling ────────────────────────────────────────
    def _on_login_requested(self, email: str, password: str, remember: bool = True,
                            sso_config: "dict | None" = None):
        # `remember` is vestigial — the session is ALWAYS persisted now (sign in once).
        base = self._api_edit.text().strip() or self._api_base
        self._api_base = base
        self._login_worker = (LoginWorker(base, email, password, sso_config=sso_config) if sso_config
                              else LoginWorker(base, email, password))
        self._login_worker.succeeded.connect(self._on_login_succeeded)
        self._login_worker.failed.connect(self._on_login_failed)
        self._login_worker.start()

    def _on_login_succeeded(self, token: str, refresh_token: str, expires_in: int,
                            user: dict, config: dict, etag: str):
        # Remember how this session was signed in, so renewals (and the next start)
        # go to the right place: the SSO server, or the backend for email/password.
        worker = getattr(self, "_login_worker", None)
        sso_session = getattr(worker, "sso_session", None) or {}
        if sso_session:
            set_session_auth("sso", sso_session)
            self._settings.setValue("auth/method", "sso")
            self._settings.setValue("auth/sso_session", json.dumps(sso_session))
        else:
            set_session_auth("firebase")
            self._settings.remove("auth/method")
            self._settings.remove("auth/sso_session")
        self._set_auth_tokens(token, refresh_token, expires_in)
        self._set_user(user or {})
        self._apply_config(config, etag)
        self._settings.setValue("api/base_url", self._api_base)
        self._set_login_busy(False)
        self._pw_edit.clear()
        self._enter_main()

    def _set_user(self, user: dict) -> None:
        """Cache the agent's identity in memory AND on disk, so the next launch knows
        who is signed in even before (or without) reaching the backend."""
        self._user = user or {}
        try:
            self._settings.setValue("auth/user", json.dumps(self._user))
        except Exception:
            pass

    def _set_auth_tokens(self, token: str, refresh_token: str, expires_in) -> None:
        """Store the id token, refresh token, and id-token expiry.

        Always persisted: the agent signs in once and stays signed in. The id token
        lives ~1 hour, so it is the long-lived refresh token that actually keeps the
        session alive — renewed by the background timer and again at every launch."""
        self._token = token or ""
        if refresh_token:
            self._refresh_token = refresh_token
        self._token_expiry = time.time() + _as_expires_in(expires_in)
        if self._token:
            self._settings.setValue("auth/token", self._token)
            if self._refresh_token:
                self._settings.setValue("auth/refresh_token", self._refresh_token)

    def _token_needs_refresh(self) -> bool:
        return _needs_token_refresh(self._token, self._refresh_token,
                                    self._refresh_inflight, self._token_expiry)

    def _maybe_refresh_token(self) -> None:
        """Timer hook: renew the token in the background if it's near expiry."""
        if not self._token_needs_refresh():
            return
        v = getattr(self, "_validate_worker", None)
        if v is not None and v.isRunning():
            # The start-up check is renewing with the same refresh token right now. A
            # single sign-on server takes each refresh token once: two renewals at the
            # same time would see the second refused, and the agent signed out.
            return
        self._refresh_inflight = True
        self._refresh_worker = RefreshWorker(self._api_base, self._refresh_token)
        self._refresh_worker.refreshed.connect(self._on_token_refreshed)
        self._refresh_worker.failed.connect(self._on_token_refresh_failed)
        self._refresh_worker.rejected.connect(self._on_token_rejected)
        self._refresh_worker.start()

    def _on_token_rejected(self):
        """The backend revoked this session (password changed, account removed). Unlike
        a transient refresh failure, this must sign the agent out — otherwise a revoked
        account keeps working for as long as the widget stays open. Never mid-call."""
        self._refresh_inflight = False
        if self._recording:
            print("[widget] session revoked — signing out after this call")
            return
        print("[widget] session revoked by the server — signing out")
        self._on_validate_bad()

    def _on_token_refreshed(self, token: str, refresh_token: str, expires_in: int):
        self._refresh_inflight = False
        self._set_auth_tokens(token, refresh_token, expires_in)
        print("[widget] session token refreshed")

    def _on_token_refresh_failed(self, message: str):
        # Transient (network/backend) — keep the current token and retry next tick.
        # We don't force a logout: the refresh token is long-lived.
        self._refresh_inflight = False
        print(f"[widget] token refresh failed (will retry): {message}")

    def _on_login_failed(self, message: str):
        self._set_login_busy(False)
        self._login_error.setText(message)

    def _on_forgot_password(self):
        webbrowser.open(self._api_base.rstrip("/") + "/login")

    def _validate_stored_token(self):
        etag = self._settings.value("config/etag", "") or ""
        cached = self._settings.value("config/json", "") or ""
        if cached:
            try:
                self._apply_config(json.loads(cached), etag, persist=False)
            except Exception:
                pass
        self._validate_worker = ValidateWorker(
            self._api_base, self._token, etag, self._refresh_token)
        self._validate_worker.renewed.connect(self._set_auth_tokens)
        self._validate_worker.valid.connect(self._on_validate_ok)
        self._validate_worker.invalid.connect(self._on_validate_bad)
        self._validate_worker.unreachable.connect(self._on_validate_unreachable)
        self._validate_worker.start()

    def _on_validate_ok(self, config: dict, etag: str, user: dict,
                        token: str, refresh_token: str, expires_in: int):
        self._validate_retry_secs = 0
        # The worker renews the id token before validating, so store what it got back.
        if token:
            self._set_auth_tokens(token, refresh_token, expires_in)
        # Restore the agent's identity from /api/me so the session shows the name and
        # sends a real agent_id (not 'unknown'). Empty user (e.g. an /api/me hiccup)
        # -> keep the cached one rather than wiping it.
        if user and user.get("id"):
            self._set_user(user)
        if config:   # 200 with fresh config; {} means 304 -> keep cache
            self._apply_config(config, etag)
        self._enter_main()

    # ── Auto-update ───────────────────────────────────────────
    def _maybe_check_for_update(self):
        """Look for a newer release and, if there is one, fetch it in the background.

        Only from a packaged build (a dev checkout has nothing to install over), only
        once per run, and never while a call is in progress."""
        if self._update_checked or self._recording or self._starting:
            return
        if not getattr(sys, "frozen", False):
            print("[update] dev run — skipping update check")
            return
        self._update_checked = True
        # Loop guard: if the registry ever advertises a version the installer doesn't
        # actually produce (a mis-tagged release), we would reinstall and relaunch on
        # every start — across the whole fleet. Try a given version twice a day.
        self._update_attempts = _load_json_setting(self._settings, "update/attempts")
        outcome = update_outcome(self._update_attempts, APP_VERSION, update_log_path())
        if outcome:
            print(outcome)
        if APP_VERSION in (self._update_attempts or {}):
            # Installed: said once, then forgotten.
            self._update_attempts = {}
            try:
                self._settings.remove("update/attempts")
            except Exception:
                pass
        self._update_worker = UpdateCheckWorker(self._api_base, APP_VERSION)
        self._update_worker.update_ready.connect(self._on_update_ready)
        self._update_worker.no_update.connect(
            lambda: print(f"[update] up to date ({APP_VERSION})"))
        self._update_worker.start()

    def _on_update_ready(self, installer_path: str, version: str):
        """Installer downloaded. Install it once the agent isn't on a call."""
        today = datetime.date.today().isoformat()
        tried = update_tries_today(self._update_attempts, version, today)
        if tried >= UPDATE_TRIES_PER_DAY:
            print(f"[update] {version} already attempted {tried}x today and we're still on "
                  f"{APP_VERSION} — trying again tomorrow (the installer's log: {update_log_path()})")
            return
        # Keep only this version's counter; older ones are irrelevant once we move on.
        self._update_attempts = {version: {"tries": tried + 1, "day": today}}
        try:
            self._settings.setValue("update/attempts", json.dumps(self._update_attempts))
            self._settings.sync()      # must survive the imminent restart
        except Exception:
            pass
        self._pending_update = (installer_path, version)
        self._apply_pending_update()

    def _apply_pending_update(self):
        """Hand off to a detached helper and quit so the installer can replace us.

        Deferred while recording — an update must never cut off a live call. The
        deferral is retried from _stop_recording, so it lands right after the call.
        """
        if not self._pending_update:
            return
        if self._recording or self._starting:
            print("[update] on a call — update deferred until it ends")
            return
        installer, version = self._pending_update
        self._pending_update = None
        try:
            exe = sys.executable
            minimized = "--minimized" in sys.argv
            log = update_log_path()
            try:
                log.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                log = None          # no folder for it: install without a log, as before
            script = Path(tempfile.gettempdir()) / "sparkflow_update.cmd"
            script.write_text(build_updater_script(installer, exe, minimized,
                                                   str(log) if log else None),
                              encoding="utf-8")
            # CREATE_NO_WINDOW ONLY. Windows explicitly IGNORES CREATE_NO_WINDOW when
            # it is combined with DETACHED_PROCESS — which is why the helper's console
            # kept flashing up at the agent despite "hiding" it. CREATE_NO_WINDOW on its
            # own gives the console app no window and still outlives us.
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(["cmd", "/c", str(script)], creationflags=flags,
                             close_fds=True)
            print(f"[update] installing {version} — restarting")
            self._quit()
        except Exception as exc:  # noqa: BLE001 — a failed update must not kill the widget
            print(f"[update] could not start the installer: {exc}")

    def _on_validate_unreachable(self, reason: str):
        """Transient failure — the backend was unreachable / erroring, which says
        nothing about whether this agent is allowed in. Keep the session, carry on with
        the cached config + identity, and retry with backoff. This is the common case at
        Windows login, when the widget auto-starts before the network is ready."""
        print(f"[widget] session check deferred ({reason}) — keeping the stored session")
        # Only enter the main page on the FIRST deferral. _enter_main calls _show_front,
        # which would otherwise yank the agent off the settings panel or the post-call
        # summary every time a retry fires in the background.
        if not self._validate_retry_secs:
            self._enter_main()
        # 30s, 60s, 2m, 4m … capped at 5m.
        self._validate_retry_secs = min(300, (self._validate_retry_secs or 15) * 2)
        QTimer.singleShot(self._validate_retry_secs * 1000, self._retry_validate)

    def _retry_validate(self):
        # Only still relevant if we're signed in and no other check is running.
        if not self._token:
            return
        if self._validate_worker is not None and self._validate_worker.isRunning():
            return
        self._validate_stored_token()

    def _on_validate_bad(self):
        print("[auth] clearing the stored session; the agent must sign in again")
        self._settings.remove("auth/token")
        self._settings.remove("auth/refresh_token")
        self._settings.remove("auth/user")
        self._forget_sso_session()
        self._token = ""
        self._refresh_token = ""
        self._user = {}
        # Sticky: show it, keep it on top, and refuse to be hidden until they sign in.
        # Previously this only did showNormal/raise/activateWindow, so the window could
        # be minimised straight back into the tray and the sign-out became invisible
        # again. activateWindow() is deliberately gone — see _surface_login_window.
        self._enter_logged_out_mode(
            "Your session expired or was revoked (for example after a password change).")

    def _apply_config(self, config: dict, etag: str, persist: bool = True):
        self._config = config or {}
        # The backend echoes which department this config was scoped to (None =
        # company-wide). Track it so session_start tells the server the same.
        self._active_department = self._config.get("department") or ""
        self._company_name = self._config.get("company_name", "") or \
            self._user.get("company_name", "")
        # Build id -> label map across criteria + railguards for summaries.
        labels: dict = {}
        crit = self._config.get("criteria", {}) or {}
        for level in ("green", "amber", "red"):
            for item in crit.get(level, []) or []:
                if item.get("id"):
                    labels[item["id"]] = item.get("label", "Requirement")
        rg = self._config.get("railguards", {}) or {}
        for kind in ("forbidden", "required"):
            for item in rg.get(kind, []) or []:
                if item.get("id"):
                    labels[item["id"]] = item.get("label", "Railguard")
        self._all_criteria_labels = labels
        if persist and config:
            self._settings.setValue("config/json", json.dumps(config))
            if etag:
                self._settings.setValue("config/etag", etag)
        self._refresh_identity_labels()
        self._apply_customer_field_visibility()

    def _apply_customer_field_visibility(self):
        """Show/hide the Customer Name + Reference ID fields per the backend's
        superadmin toggle (config['hide_customer_fields']). Cosmetic only — the
        values are still captured from the dialer and sent with the recording."""
        hide = bool(self._config.get("hide_customer_fields", False))
        for w in (
            getattr(self, "_cust_lbl", None),
            getattr(self, "_customer_name_edit", None),
            getattr(self, "_ref_lbl", None),
            getattr(self, "_reference_edit", None),
        ):
            if w is not None:
                w.setVisible(not hide)

    def _refresh_identity_labels(self):
        company = self._company_name or "Spark Flow"
        self.setWindowTitle(
            f"Spark Flow — {company}" if self._company_name else "Spark Flow")
        if hasattr(self, "_company_lbl"):
            self._company_lbl.setText(company)
        # full_name may be None (invited agents) -> fall back to email.
        name = (self._user.get("name") or self._user.get("email") or "").strip()
        if hasattr(self, "_agent_display_lbl"):
            self._agent_display_lbl.setText(name if name else "Not Set")

    def _enter_main(self):
        # Signed in: stop pinning the window on top and allow hide-to-tray again.
        self._exit_logged_out_mode()
        self._refresh_identity_labels()
        self._show_front()
        self._stack.setCurrentWidget(self._page_main)
        # Re-scan + re-apply the saved device selection on login, so a headset
        # connected before login (or that enumerated late at startup) is used —
        # the selection isn't otherwise refreshed between logout and login.
        self._rescan_devices()
        # Open the persistent control connection so the dialer can reach this
        # widget while it sits idle (auto-start from XDial).
        self._start_control_connection()
        # First-run: block use behind the mic-setup gate until a mic is chosen.
        self._maybe_show_mic_gate()
        # Pick up a new release in the background (once per run, never mid-call).
        self._maybe_check_for_update()

    def _start_control_connection(self):
        """Open the persistent dialer-reachable control connection (idempotent).

        Requires a known agent id: the dialer finds an idle widget by that id, so
        registering with an empty one makes the agent silently unreachable. On an
        offline start (upgrading agents have a stored token but no cached profile yet)
        we skip and let the next successful validation open it.
        """
        if self._control is not None or not self._token:
            return
        if not (self._user.get("id") or self._user.get("email")):
            print("[widget] agent identity not known yet — deferring the dialer connection")
            return
        self._control = ControlConnection(
            self._ws_url, self._control_client_id,
            self._user.get("id", "") or "", self._user.get("email", "") or "")
        self._control.message.connect(self._on_inbound_message)
        self._control.start()

    def _stop_control_connection(self):
        if self._control is not None:
            try:
                self._control.stop()
                self._control.wait(2000)
            except Exception:
                pass
            self._control = None

    def _logout(self):
        if self._recording:
            self._stop_recording()
        self._stop_control_connection()
        # Clear the WHOLE session. The refresh token is long-lived, so leaving it on
        # disk after an explicit sign-out would let the session be resumed.
        self._settings.remove("auth/token")
        self._settings.remove("auth/refresh_token")
        self._settings.remove("auth/user")
        self._forget_sso_session()
        self._token = ""
        self._refresh_token = ""
        self._token_expiry = 0.0
        self._user = {}
        self._settings_card.setVisible(False)
        self._front_card.setVisible(True)
        # Reset the login form fields.
        self._email_edit.clear()
        self._pw_edit.clear()
        self._login_error.setText("")
        self._set_login_busy(False)
        # Sticky, exactly like an expired session and like a cold start with no token.
        # A deliberate sign-out leaves the agent in the SAME state as an involuntary
        # one — signed out, with calls not being recorded — so it must be just as hard
        # to lose behind other windows. Without this the window minimised to the tray
        # and the sign-out went unnoticed for the rest of the shift.
        # (_enter_logged_out_mode switches to the login page itself.)
        self._enter_logged_out_mode(
            "You signed out. Calls are NOT being recorded until you sign in.")

    # ── Settings helpers ──────────────────────────────────────
    def _show_front(self):
        self._front_card.setVisible(True)
        self._settings_card.setVisible(False)
        self._summary_card.setVisible(False)

    def _toggle_settings(self):
        showing_settings = self._settings_card.isVisible()
        self._settings_card.setVisible(not showing_settings)
        self._front_card.setVisible(showing_settings)
        if not showing_settings:
            self._summary_card.setVisible(False)
            self._rescan_devices()      # refresh list on open
            self._start_rescan_poll()   # keep catching hot-plugged devices
        else:
            self._stop_rescan_poll()

    # Servers moved from 192.168.80.52 to .53 in Aug 2026. A NEW BUILD IS NOT ENOUGH:
    # QSettings takes precedence over DEFAULT_*, so an agent who has ever run the widget
    # keeps the dead address and sees a 502 at login (the old box still runs nginx but
    # not the API). This rewrites only the retired host, so anyone who has deliberately
    # set a different server (a test box, a future move) is left alone.
    #
    # EMPTY SINCE 2026-09-24, and .52 must never go back in it. That address is the
    # STAGING box again — the whole AI pipeline is developed against it — so a widget
    # pointed there on purpose was being silently dragged back to production on every
    # launch, and the staging login then failed against production's database. The
    # migration has also finished its job: every one of the 106 agents reports a widget
    # version, which is only possible by reaching .53, so none is left to rescue.
    RETIRED_HOSTS: tuple = ()

    def _migrate_server_urls(self) -> None:
        """One-time: repoint a saved address that still names a retired server."""
        changed = []
        for host in self.RETIRED_HOSTS:
            if host in (self._api_base or ""):
                self._api_base = DEFAULT_API_BASE_URL
                self._settings.setValue("api/base_url", self._api_base)
                changed.append("api")
            if host in (self._ws_url or ""):
                self._ws_url = DEFAULT_RECORDING_WS
                self._settings.setValue("ws/url", self._ws_url)
                changed.append("ws")
        if changed:
            self._settings.sync()
            print(f"[migrate] retired server address replaced ({', '.join(changed)}) "
                  f"-> {self._api_base} / {self._ws_url}")

    def _save_settings(self):
        self._api_base = self._api_edit.text().strip() or DEFAULT_API_BASE_URL
        self._ws_url = self._ws_edit.text().strip() or DEFAULT_RECORDING_WS
        self._settings.setValue("api/base_url", self._api_base)
        self._settings.setValue("ws/url", self._ws_url)
        self._stop_rescan_poll()
        self._show_front()
        if not self._token:
            self._refresh_sso_config()      # another backend may offer SSO differently

    # ── Tray ──────────────────────────────────────────────────
    # ── Sticky sign-out ──────────────────────────────────────────────────────
    # A revoked session used to fail SILENTLY: _on_validate_bad switched the stack to
    # the login page, but if the window was hidden in the tray (the normal state — it
    # hides on close AND on minimise) the agent saw nothing and carried on working while
    # nothing recorded. The signal was there; it just had nowhere to appear.
    #
    # So while signed out the window forces itself back on screen, stays on top, and
    # refuses to hide. Quitting from the tray still works, so an agent can genuinely
    # shut down at the end of a shift.
    #
    # It deliberately does NOT call activateWindow(): agents type customer details into
    # the dialer, and stealing keyboard focus mid-call could send half a phone number
    # into our window. Raising without focus is unmissable but harmless.
    RESURFACE_MS = 60_000          # if it gets buried, come back a minute later

    def _forget_sso_session(self) -> None:
        """Signed out: the next sign-in decides afresh how this widget signs in, and the
        screen offers the company account first again (if the backend offers it)."""
        self._settings.remove("auth/method")
        self._settings.remove("auth/sso_session")
        set_session_auth("firebase")
        self._sso_use_password = False

    def _enter_logged_out_mode(self, reason: str = ""):
        """Make the sign-out impossible to miss. Idempotent."""
        self._logged_out_sticky = True
        self._stack.setCurrentWidget(self._page_login)
        # Whether to offer single sign-on is the backend's call; ask it each time the
        # sign-in screen comes up (sso_sign_in.py). Off or unreachable = no change.
        self._apply_signin_mode()
        self._refresh_sso_config()
        self._surface_login_window()
        if not getattr(self, "_resurface_timer", None):
            self._resurface_timer = QTimer(self)
            self._resurface_timer.setInterval(self.RESURFACE_MS)
            self._resurface_timer.timeout.connect(self._resurface_if_buried)
        self._resurface_timer.start()
        if getattr(self, "_tray", None):
            self._tray.setToolTip("Spark Flow – SIGNED OUT (calls are not recorded)")
            self._tray.showMessage(
                "Spark Flow – you are signed out",
                reason or "Calls are NOT being recorded. Sign in to start recording again.",
                QSystemTrayIcon.MessageIcon.Warning, 10_000)

    def set_compliance_on_top(self, on: bool):
        """Keep the widget above other windows while compliance is showing.

        The advisor works in Aryza and a browser all call; a prompt that slides
        behind them is a prompt nobody acts on, and the whole point is to catch a
        breach BEFORE the customer rings off.

        Two rules this must not break:

        * **Never take keyboard focus.** Advisors are typing customer details into
          another window, and stealing focus mid-sentence loses their input. So:
          raise, never activateWindow() (see _surface_login_window, which learned
          this the same way).
        * **Never fight the signed-out sticky mode.** That pins the window for its
          own reason; unpinning here because a call ended would let the "you are
          signed out, calls are NOT recording" warning drift behind a browser.
        """
        if getattr(self, "_logged_out_sticky", False):
            return                       # sticky mode owns the flag right now
        if bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint) == on:
            return                       # already there; re-setting flags flickers
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, on)
        # Changing a window flag HIDES the window on Windows - it must be re-shown,
        # or the widget vanishes the moment the first check is ticked.
        self.show()
        if on:
            self.raise_()

    def _exit_logged_out_mode(self):
        """Back to normal: hideable, not on top."""
        self._logged_out_sticky = False
        if getattr(self, "_resurface_timer", None):
            self._resurface_timer.stop()
        if self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            self.show()                      # re-show: changing flags hides the window
        if getattr(self, "_tray", None):
            self._tray.setToolTip("Spark Flow – idle")

    def _surface_login_window(self):
        """Show + raise + pin on top, WITHOUT taking keyboard focus."""
        if not (self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint):
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.showNormal()
        self.raise_()

    def _resurface_if_buried(self):
        """Nothing to do once signed in; otherwise make sure it is still visible."""
        if not getattr(self, "_logged_out_sticky", False):
            if getattr(self, "_resurface_timer", None):
                self._resurface_timer.stop()
            return
        if not self.isVisible() or self.isMinimized():
            self._surface_login_window()

    def _build_tray(self):
        self._tray = QSystemTrayIcon(ICON_IDLE, self)
        self._tray.setToolTip("Spark Flow – idle")
        self._tray.activated.connect(self._tray_activated)

        menu = QMenu()
        show_act = QAction("Show Window", self)
        show_act.triggered.connect(self._show_window)
        menu.addAction(show_act)
        menu.addSeparator()
        self._tray_rec_act = QAction("⏺  Start Recording", self)
        self._tray_rec_act.triggered.connect(self._toggle_recording)
        menu.addAction(self._tray_rec_act)
        menu.addSeparator()
        quit_act = QAction("Quit", self)
        quit_act.triggered.connect(self._quit)
        menu.addAction(quit_act)
        self._tray.setContextMenu(menu)
        self._tray.show()

    # ── Device enumeration ────────────────────────────────────
    def _enumerate_devices(self):
        self._mic_devices.clear()
        self._spk_devices.clear()
        # Every WASAPI endpoint, including pure OUTPUT devices which neither combo
        # lists. RenderKeepAlive needs those: to hold an endpoint open we write to
        # the render device, not to the loopback we capture from.
        self._all_devices: list[dict] = []
        self._mic_combo.clear()
        self._spk_combo.clear()

        try:
            wasapi_info = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        except OSError:
            QMessageBox.critical(
                self, "Error",
                "WASAPI host API is not available on this system.\n"
                "Spark Flow requires Windows + WASAPI.",
            )
            return

        for i in range(int(wasapi_info["deviceCount"])):
            dev = self._pa.get_device_info_by_host_api_device_index(
                int(wasapi_info["index"]), i)
            self._all_devices.append(dev)
            if dev.get("isLoopbackDevice", False):
                self._spk_devices.append(dev)
                self._spk_combo.addItem(dev["name"])
            elif int(dev.get("maxInputChannels", 0)) > 0:
                # Skip Krisp's virtual mic (and similar) so we record the raw
                # physical headset, not the accent-converted / denoised feed.
                if _is_excluded_mic(dev.get("name", "")):
                    continue
                self._mic_devices.append(dev)
                self._mic_combo.addItem(dev["name"])

        if not self._spk_devices:
            self._spk_combo.addItem("⚠  No WASAPI loopback devices found")
        if not self._mic_devices:
            self._mic_combo.addItem("⚠  No microphone devices found")

        # Re-select the agent's remembered mic (saved on a previous manual pick)
        # so a connected headset is used automatically — no re-picking each launch.
        if self._mic_devices:
            saved = self._settings.value("audio/mic_name", "") or ""
            names = [d["name"] for d in self._mic_devices]
            self._mic_combo.setCurrentIndex(_index_for_saved_mic(names, saved))

        # Auto-select the customer-audio loopback: saved override -> loopback of
        # the Windows default output (follows the headset) -> first.
        if self._spk_devices:
            saved_spk = self._settings.value("audio/spk_name", "") or ""
            default_out = ""
            try:
                out_idx = int(wasapi_info.get("defaultOutputDevice", -1))
                if out_idx >= 0:
                    default_out = self._pa.get_device_info_by_index(out_idx).get("name", "")
            except Exception:
                default_out = ""
            spk_names = [d["name"] for d in self._spk_devices]
            self._spk_combo.setCurrentIndex(
                _index_for_saved_or_default_spk(spk_names, saved_spk, default_out))

    def _on_mic_selected(self, index: int):
        """Persist the agent's manual mic choice (by name) for future launches."""
        if 0 <= index < len(self._mic_devices):
            self._settings.setValue("audio/mic_name", self._mic_devices[index]["name"])
            # Setup complete -> release the first-run gate if it was up.
            self._clear_mic_gate()

    def _on_spk_selected(self, index: int):
        """Persist the agent's manual speaker (customer-audio) choice by name."""
        if 0 <= index < len(self._spk_devices):
            self._settings.setValue("audio/spk_name", self._spk_devices[index]["name"])

    def _start_rescan_poll(self):
        """Begin polling for hot-plugged devices (gate/Settings open, idle only)."""
        if not self._recording:
            self._rescan_timer.start()

    def _stop_rescan_poll(self):
        self._rescan_timer.stop()

    def _rescan_devices(self):
        """Re-detect audio devices so a hot-plugged headset appears without a
        restart. PortAudio caches its device list at init, so we recreate the
        PyAudio instance. NEVER while recording — that would break live streams."""
        if self._recording:
            return
        _end_pyaudio(self._pa)
        self._pa = _new_pyaudio()
        self._enumerate_devices()   # preserves selection via saved names
        # Keep the gate's picker in sync if the gate is currently up.
        if self._mic_gate_active and self._mic_gate_overlay is not None:
            cur = self._gate_combo.currentText()
            self._gate_combo.clear()
            for d in self._mic_devices:
                self._gate_combo.addItem(d["name"])
            i = self._gate_combo.findText(cur)
            if i >= 0:
                self._gate_combo.setCurrentIndex(i)

    # ── First-run mic-setup gate (dim overlay) ────────────────
    def _build_mic_gate_overlay(self):
        """Lazily build the dim overlay + centered setup card (mic picker)."""
        overlay = QFrame(self._page_main)
        overlay.setObjectName("micGate")
        # Dim, semi-opaque scrim (reliable on the translucent window — true blur
        # renders unpredictably with WA_TranslucentBackground).
        overlay.setStyleSheet(
            "QFrame#micGate { background: rgba(10,12,20,0.78); }"
            "QFrame#micGateCard { background:white; border-radius:18px; }"
            "QLabel#micGateTitle { color:#0B1220; font-size:18px; font-weight:700; }"
            "QLabel#micGateBody  { color:#5B6577; font-size:13px; }"
        )
        outer = QVBoxLayout(overlay)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)

        card = QFrame(overlay)
        card.setObjectName("micGateCard")
        card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(22, 20, 22, 20)
        cl.setSpacing(12)

        title = QLabel("Choose your microphone")
        title.setObjectName("micGateTitle")
        body = QLabel("Select your headset so we record your voice clearly. "
                      "You only need to do this once.")
        body.setObjectName("micGateBody")
        body.setWordWrap(True)
        self._gate_combo = QComboBox()
        # Self-contained style (INPUT_STYLE is local to _build_main_page).
        self._gate_combo.setStyleSheet(
            "QComboBox { height:40px; border-radius:10px; border:1px solid #E8E8F0;"
            " padding:0 12px; font-size:13px; background:#F7F7FB; color:#1A1A2E; }"
            "QComboBox QAbstractItemView { background:#FFFFFF; color:#1A1A2E; }")
        confirm = QPushButton("Confirm microphone")
        confirm.setStyleSheet(
            "QPushButton { background:#6B4EFF; color:#FFFFFF; border:none;"
            " border-radius:12px; padding:10px 16px; font-weight:600; }"
            "QPushButton:hover { background:#5438D6; }")
        confirm.clicked.connect(self._confirm_gate_mic)

        rescan = QPushButton("  Don't see your headset? Rescan")
        rescan.setIcon(svg_icon("refresh", "#6B4EFF", 15))
        rescan.setStyleSheet(
            "QPushButton { background:transparent; color:#6B4EFF; border:none;"
            " font-size:12px; font-weight:600; } QPushButton:hover { color:#5438D6; }")
        rescan.setCursor(Qt.CursorShape.PointingHandCursor)
        rescan.clicked.connect(self._rescan_devices)

        cl.addWidget(title)
        cl.addWidget(body)
        cl.addWidget(self._gate_combo)
        cl.addWidget(confirm)
        cl.addWidget(rescan)

        wrap = QHBoxLayout()
        wrap.addStretch(1)
        wrap.addWidget(card, 3)
        wrap.addStretch(1)
        outer.addLayout(wrap)
        outer.addStretch(1)

        self._mic_gate_overlay = overlay
        # Dynamically-built widgets miss the startup smoothing pass and render
        # soft — apply antialias + full hinting so the card text/buttons are crisp.
        _smooth_fonts(overlay)

    def _show_mic_gate(self):
        """Dim the widget and present the one-time mic-setup card."""
        self._mic_gate_active = True
        if self._mic_gate_overlay is None:
            self._build_mic_gate_overlay()
        self._gate_combo.clear()
        for d in self._mic_devices:
            self._gate_combo.addItem(d["name"])
        self._mic_gate_overlay.setGeometry(self._page_main.rect())
        self._mic_gate_overlay.raise_()
        self._mic_gate_overlay.setVisible(True)
        _smooth_fonts(self._mic_gate_overlay)   # keep card text/buttons crisp
        self._start_rescan_poll()   # catch a headset connected after this opens

    def _confirm_gate_mic(self):
        """Save the mic chosen in the gate card; this also clears the gate."""
        i = self._gate_combo.currentIndex()
        if 0 <= i < len(self._mic_devices):
            self._mic_combo.setCurrentIndex(i)   # keep Settings in sync
            self._on_mic_selected(i)             # persists + clears the gate

    def _clear_mic_gate(self):
        """Release the gate and hide the overlay (safe if never shown)."""
        self._mic_gate_active = False
        self._stop_rescan_poll()
        if self._mic_gate_overlay is not None:
            self._mic_gate_overlay.setVisible(False)

    def _maybe_show_mic_gate(self):
        """Show the setup gate after login if the agent hasn't picked a mic yet."""
        if _needs_mic_gate(self._token, self._settings.value("audio/mic_name", "") or ""):
            self._show_mic_gate()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._mic_gate_active and self._mic_gate_overlay is not None:
            self._mic_gate_overlay.setGeometry(self._page_main.rect())

    # ── Recording control ─────────────────────────────────────
    def _toggle_recording(self):
        if self._starting:
            return   # a connection is already in flight — ignore extra presses
        if self._recording:
            self._stop_recording()
        else:
            self._start_recording()
        # The record button + status chip get restyled above, which rebuilds
        # their fonts — re-apply text smoothing so they stay crisp.
        self._apply_font_smoothing()

    # ── PCI pause (card capture) ──────────────────────────────
    def _style_pause_btn(self):
        """Clean filled-yellow buttons with crisp vector icons. Amber while
        recording (pause), brighter yellow while paused (resume)."""
        if self._paused:
            # Paused → bright yellow "resume" affordance, dark ink + play glyph.
            self._pause_btn.setIcon(svg_icon("play", "#7C2D12", 19, fill=True))
            self._pause_btn.setStyleSheet(
                "QPushButton {"
                "  background:#FBBF24; color:#7C2D12; border:none;"
                f"  border-radius:12px; font-size:14px; font-family:{FF}; font-weight:800;"
                "}"
                "QPushButton:hover { background:#F59E0B; }")
        else:
            # Recording → amber "pause for card" button, white ink + pause glyph.
            self._pause_btn.setIcon(svg_icon("pause", "#FFFFFF", 19, fill=True))
            self._pause_btn.setStyleSheet(
                "QPushButton {"
                "  background:#F59E0B; color:white; border:none;"
                f"  border-radius:12px; font-size:14px; font-family:{FF}; font-weight:700;"
                "}"
                "QPushButton:hover { background:#E08C07; }")

    def _toggle_pause(self):
        """Manual Pause/Resume button — flips the pause state."""
        self._set_paused(not self._paused)

    def _set_paused(self, paused: bool):
        """Pause/resume recording as a STATE (idempotent). While paused, audio is
        dropped at the streamer so nothing is captured — for PCI card capture.
        The manual button AND a future dialer pause/resume trigger both call this,
        so the two paths converge and never fight."""
        if not self._recording or self._streamer is None:
            return
        paused = bool(paused)
        if paused == self._paused:
            return                      # already in this state — no-op
        self._paused = paused
        self._streamer.set_paused(paused)
        self._update_pause_ui()
        self._apply_font_smoothing()

    def _update_pause_ui(self):
        """Reflect the pause state on the button, status chip and timer."""
        if self._paused:
            self._pause_btn.setText("Resume Recording")
            self._status_chip.setText("❚❚ Paused — not recording")
            self._status_chip.setStyleSheet(
                "background:#FFF7ED; color:#D97706; border-radius:12px;"
                f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")
            self._tray.setToolTip("Spark Flow – PAUSED (not recording)")
        else:
            self._pause_btn.setText("Pause for Card Payment")
            self._status_chip.setText("● Recording Live")
            self._status_chip.setStyleSheet(
                "background:#FFF5F5; color:#EF4444; border-radius:12px;"
                f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")
            self._tray.setToolTip("Spark Flow – RECORDING")
        self._style_pause_btn()

    def _start_recording(self, require_name: bool = True):
        # require_name=True for the manual Start button (agent must type a name);
        # the dialer auto-start passes False (name is blank, resolved via CRM).
        if not self._token:
            print(f"[start] {_stamp()} not started - not signed in")
            self._stack.setCurrentWidget(self._page_login)
            return
        if not self._mic_devices or not self._spk_devices:
            print(f"[start] {_stamp()} not started - no "
                  f"{'microphone' if not self._mic_devices else 'speaker'} device found")
            QMessageBox.warning(
                self, "No Devices",
                "At least one required audio device was not found.\n"
                "Make sure WASAPI loopback and a microphone are available.",
            )
            return

        server_url = self._ws_url
        agent_id = self._user.get("id", "") or "unknown"
        customer_name = self._customer_name_edit.text().strip()
        reference_id = self._reference_edit.text().strip()

        # When the superadmin hides the customer fields, the agent has nothing to type,
        # so demanding a Customer Name would make manual Start impossible. A reference
        # is still required though — the server rejects session_start without one — and
        # in that setup it arrives from the dialer, so say so plainly rather than
        # starting a call the server will refuse.
        fields_hidden = bool(self._config.get("hide_customer_fields", False))
        if fields_hidden:
            if not reference_id:
                print(f"[start] {_stamp()} not started - no reference (customer fields are "
                      f"hidden for this team, so it must come from the dialer)")
                QMessageBox.information(
                    self, "Start from the dialer",
                    "Customer details are managed by the dialer for your team.\n"
                    "Start the call in the dialer and this widget will record it "
                    "automatically.",
                )
                return
            require_name = False          # name is resolved from the CRM

        missing = (not all([customer_name, reference_id]) if require_name
                   else not reference_id)
        # Reference ID is always required. Customer Name is required for the
        # manual flow, but optional for dialer auto-start (resolved via CRM).
        if missing:
            print(f"[start] {_stamp()} not started - "
                  f"{'customer name or reference' if require_name else 'reference'} missing")
            QMessageBox.warning(
                self, "Missing Info",
                "Please fill in Customer Name and Reference ID before starting a recording."
                if require_name else
                "Please fill in the Reference ID before starting a recording.",
            )
            return

        # Guard against double-launch while a connection is already in flight.
        if self._starting:
            print(f"[start] {_stamp()} not started - a call is already connecting")
            return

        # Never re-enumerate/recreate PyAudio during a live recording.
        self._stop_rescan_poll()

        client_id = str(uuid.uuid4())
        session_id = str(uuid.uuid4())
        streamer = AudioStreamer(
            server_url=server_url,
            client_id=client_id,
            session_id=session_id,
            agent_id=agent_id,
            customer_name=customer_name,
            customer_id=customer_name,
            reference_id=reference_id,
            token=self._token,
            agent_email=self._user.get("email", ""),
            department=self._active_department,
            dialer_metadata=self._pending_dialer_meta,
            # The persistent ControlConnection holds the dialer registration; this
            # per-call connection must not register (it would clobber it on close).
            register_for_dialer=False,
            # Lets a mid-call resume authenticate with the CURRENT token rather than
            # the one captured here, which expires ~1h into a long call.
            token_provider=lambda: self._token,
        )
        # One-shot: a later manual call must not inherit this dialer metadata.
        self._call_dialer_meta = self._pending_dialer_meta
        self._call_started_at = time.monotonic()
        self._pending_dialer_meta = None
        # Phase 3: receive inbound server messages (compliance alerts etc.)
        streamer.on_message = self._on_inbound_message

        # Connect on a worker thread so the UI stays responsive ("Starting…").
        self._pending_streamer = streamer
        self._starting = True
        self._set_starting_ui()
        self._start_worker = StartCallWorker(streamer)
        self._start_worker.connected.connect(self._on_call_connected)
        self._start_worker.failed.connect(self._on_call_failed)
        self._start_worker.start()

    def _set_starting_ui(self):
        """Show an immediate 'connecting' state while the worker handshakes."""
        self._rec_btn.setText("Starting…")
        self._rec_btn.setEnabled(False)
        self._status_chip.setText("● Connecting…")
        self._status_chip.setStyleSheet(
            "background:#FFF7ED; color:#D97706; border-radius:12px;"
            f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")

    def _on_call_failed(self, detail: str):
        """Worker could not connect — surface the error and return to idle."""
        self._starting = False
        self._pending_streamer = None
        # A dialer start that came in while this one was connecting still gets
        # its call - queued now, before the error box below holds the loop.
        if self._queued_activate is not None:
            QTimer.singleShot(0, self._take_queued_activate)
        self._rec_btn.setEnabled(True)
        self._rec_btn.setText("Start Call Recording")
        self._status_chip.setText("● Ready to Record")
        self._status_chip.setStyleSheet(
            "background:#F0FDF4; color:#22C55E; border-radius:12px;"
            f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")
        self._tray.showMessage(
            "Spark Flow",
            "Connection issue – could not reach the server. Please check your connection.",
            QSystemTrayIcon.MessageIcon.Warning, 3000)
        QMessageBox.critical(
            self, "Connection Issue",
            f"Could not connect to the recording server.\n"
            f"Please check your connection and try again.\n\nDetail: {detail}")

    def _on_call_connected(self):
        """Worker connected — start the audio streams and enter recording state."""
        streamer = self._pending_streamer
        self._pending_streamer = None
        self._starting = False
        self._rec_btn.setEnabled(True)
        # A dialer start that came in while this call was connecting (F3): it
        # ends this call once it is up, or simply goes ahead if none came up.
        if self._queued_activate is not None:
            QTimer.singleShot(0, self._take_queued_activate)
        if streamer is None:
            return
        # The server told us whether live compliance runs (gates the summary).
        self._live_pipeline = getattr(streamer, "live_pipeline", True)

        self._streamer = streamer
        self._streams_started = 0

        # Reset live compliance state for this call.
        self._missing_ids = set()
        self._server_summary_shown = False  # server summary is authoritative
        # Set the moment the server sends a rulebook-only field. The widget
        # cannot summarise a rulebook call by itself - it has the ids but not
        # the labels - so on those calls it waits rather than guessing.
        self._rulebook_call = False
        self._summary_wait = None
        self._alerts_panel.clear_crisis()
        self._alerts_panel.clear_warnings()
        self._alerts_panel.clear_trigger_actions()
        self._alerts_panel.clear_open_criticals()
        self._compliance_panel.clear_forbidden()
        self._compliance_panel.clear_cues()
        self._reset_ie_panel()
        self._compliance_panel.set_transcription_status("recovered")  # hide any stale notice
        self._compliance_panel.update_missing([])
        self._compliance_panel.show_live()   # a call is starting: leave idle

        mic_dev = self._mic_devices[self._mic_combo.currentIndex()]
        spk_dev = self._spk_devices[self._spk_combo.currentIndex()]
        mic_ch = min(int(mic_dev["maxInputChannels"]), 2)
        spk_ch = min(int(spk_dev["maxInputChannels"]), 2)
        mic_rate = int(mic_dev["defaultSampleRate"])
        spk_rate = int(spk_dev["defaultSampleRate"])

        # One instant both channels are anchored to. Whichever device opens later pads
        # the difference, so sample 0 of each WAV is the same moment and the merge's
        # "line them up at sample 0" assumption actually holds.
        start_ref = _now()

        self._mic_thread = RecordingThread(
            device_index=int(mic_dev["index"]), stream_type="mic",
            sample_rate=mic_rate, channels=mic_ch,
            send_callback=self._streamer.send_audio, start_ref=start_ref)
        # The render endpoint behind this loopback, so the capture can hold it open
        # for the call (see RenderKeepAlive). -1 when it can't be matched, which is
        # not fatal — the gap-fill in RecordingThread still keeps the clock honest.
        keepalive_idx = _render_index_for_loopback(
            getattr(self, "_all_devices", []), spk_dev.get("name", ""))
        self._spk_thread = RecordingThread(
            device_index=int(spk_dev["index"]), stream_type="speaker",
            sample_rate=spk_rate, channels=spk_ch,
            send_callback=self._streamer.send_audio, is_loopback=True,
            keepalive_device_index=keepalive_idx, start_ref=start_ref)
        for t in (self._mic_thread, self._spk_thread):
            t.error_occurred.connect(self._on_error)
            t.stream_ready.connect(self._on_stream_ready)

        self._mic_thread.start()
        self._spk_thread.start()

        self._recording = True
        self._paused = False           # every call starts actively recording
        self._elapsed = 0
        self._timer.start(1000)

        self._show_front()
        # PCI pause control becomes available once recording.
        self._pause_btn.setVisible(True)
        self._update_pause_ui()
        self._customer_name_edit.setEnabled(False)
        self._reference_edit.setEnabled(False)
        self._rec_btn.setText("Stop Recording")
        self._rec_btn.setStyleSheet(
            "QPushButton {"
            "  background:#EF4444; color:white; border:none;"
            f"  border-radius:12px; font-size:14px; font-family:{FF}; font-weight:700;"
            "}"
            "QPushButton:hover { background:#DC2626; }")
        self._status_chip.setText("● Recording Live")
        self._status_chip.setStyleSheet(
            "background:#FFF5F5; color:#EF4444; border-radius:12px;"
            f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")
        self._timer_lbl.setText("00:00")
        self._tray_rec_act.setText("⏹  Stop Recording")
        self._tray.setIcon(ICON_RECORDING)
        self._tray.setToolTip("Spark Flow – RECORDING")
        # No tray toast on start/stop: its Windows notification ding is captured
        # by the customer-side loopback. The status chip already shows state.

    def _on_stream_ready(self, stream_type: str, channels: int, sample_rate: int):
        if self._streamer is None:
            return
        self._streamer.start_stream(stream_type, channels, sample_rate)
        self._streams_started += 1
        if stream_type == "mic" and self._mic_thread is not None:
            self._mic_thread._start_ack.set()
        elif stream_type == "speaker" and self._spk_thread is not None:
            self._spk_thread._start_ack.set()

    def _stop_recording(self):
        # Where the advisor's wait actually goes. The server finalises a call
        # in 0.0s - measured over about 300 real calls, the worst being 0.9s
        # on a 36-minute one - and building the summary screen takes 50ms. So
        # the "stuck on the summary screen" reported on a long call is spent
        # HERE, between the button and session_end leaving the widget.
        #
        # t.wait() blocks the GUI thread, whatever the old comment beside it
        # said: two threads at up to 1500ms each is up to three seconds of
        # frozen window. Timed rather than guessed at, because guessing is
        # what sent me to the server first.
        _t0 = time.monotonic()
        _marks = []
        for t in (self._mic_thread, self._spk_thread):
            if t is not None:
                t.stop()
                t.wait(1500)   # blocks this thread; see the timing below
        _marks.append(("audio threads", time.monotonic() - _t0))

        if self._streamer is not None:
            _t1 = time.monotonic()
            try:
                self._streamer.stop_stream("mic")
                self._streamer.stop_stream("speaker")
                self._streamer.end_session()
            except Exception:
                pass
            _marks.append(("streams + session_end", time.monotonic() - _t1))
            # Phase 4: hold the socket open so session_summary /
            # upload_complete can arrive; close on upload_complete or timeout.
            #
            # THIS BELONGS TO `if self._streamer is not None`, and for one
            # build it sat inside the timing report below instead - so on any
            # stop quicker than a quarter of a second the streamer was never
            # handed over, the backstop timer was never armed, and
            # self._streamer was never cleared, leaving the NEXT call to
            # start with the last call's streamer attached. The slow path
            # went on working perfectly, which is exactly why timing the slow
            # path did not show it.
            self._closing_streamer = self._streamer
            QTimer.singleShot(15000, self._close_finished_streamer)
            self._streamer = None
        total = time.monotonic() - _t0
        if total > 0.25:
            print(f"[stop] the window was frozen {total:.1f}s before "
                  f"session_end went out  ->  "
                  + "  ".join(f"{w} {s:.1f}s" for w, s in _marks))

        self._mic_thread = None
        self._spk_thread = None
        was_recording = self._recording
        duration = self._elapsed
        self._recording = False
        self._paused = False
        self._timer.stop()

        self._pause_btn.setVisible(False)
        self._customer_name_edit.setEnabled(True)
        self._reference_edit.setEnabled(True)
        self._rec_btn.setText("Start Call Recording")
        self._rec_btn.setStyleSheet(
            "QPushButton {"
            "  background:#6B4EFF; color:white; border:none;"
            f"  border-radius:12px; font-size:14px; font-family:{FF}; font-weight:700;"
            "}"
            "QPushButton:hover { background:#5438D6; }")
        self._status_chip.setText("● Ready to Record")
        self._status_chip.setStyleSheet(
            "background:#F0FDF4; color:#22C55E; border-radius:12px;"
            f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")
        self._timer_lbl.setText("")
        # Before the checklist goes idle, so the window gives back the I&E
        # column first and the checklist's own resize starts from the width
        # it knows.
        self._reset_ie_panel()
        self._compliance_panel.update_missing([])
        self._compliance_panel.show_idle()   # back to READY between calls
        # The left column belongs to the call that has just ended. It used to
        # be cleared only when the NEXT call connected, so a safety card sat
        # on screen through the wrap-up, through "New Call", and into the gap
        # before the next customer - which is exactly what Bilal saw.
        self._alerts_panel.clear_crisis()
        self._alerts_panel.clear_warnings()
        self._alerts_panel.clear_trigger_actions()
        self._alerts_panel.clear_open_criticals()
        self._tray_rec_act.setText("⏺  Start Recording")
        self._tray.setIcon(ICON_IDLE)
        self._tray.setToolTip("Spark Flow – idle")
        # No "Recording stopped" toast — its ding can be caught by the loopback tail.

        if was_recording:
            if self._live_pipeline and getattr(self, "_rulebook_call", False):
                # The server owns the verdict on a rulebook call; wait for it.
                self._show_pending_summary(duration)
            elif self._live_pipeline:
                # The old matcher: the widget holds the same criteria list the
                # server scores against, so its provisional summary is right.
                self._show_local_summary(duration)
            else:
                # Recording-only: no compliance to summarise — just confirm the save.
                self._show_saved_confirmation(duration)

        # An update that arrived mid-call was deferred; the agent is free now.
        if self._pending_update:
            QTimer.singleShot(2000, self._apply_pending_update)

    def _show_connection_status(self, state: str):
        """Reflect a mid-call connection drop in the status chip.

        The recording does NOT stop — audio is buffered locally and sent when the link
        comes back — so the wording tells the agent to carry on rather than hang up.
        """
        if not self._recording:
            return
        styles = {
            "buffering": ("● Reconnecting — still recording", "#FEF3C7", "#B45309"),
            "resumed":   ("● Recording Live", "#FEE2E2", "#EF4444"),
            # Since 21 Nov 2026 "failed" means no audio reached the server for 150 s, so
            # the rest of the call is NOT recorded. "Saved locally" read as the call
            # still being kept (ref 437311: 1.5 of 138 min recorded).
            "failed":    ("● Not recording — connection lost", "#FEE2E2", "#EF4444"),
        }
        if state not in styles:
            return
        text, bg, fg = styles[state]
        self._status_chip.setText(text)
        self._status_chip.setStyleSheet(
            f"background:{bg}; color:{fg}; border-radius:12px;"
            f"padding:4px 12px; font-size:12px; font-family:{FF}; font-weight:700;")

    # ── Inbound server messages (Phase 3) ─────────────────────
    def _on_inbound_message(self, msg: dict):
        """Called from the receiver thread – marshal to the UI thread via a
        queued signal (QTimer would not fire on this thread)."""
        self.server_message.emit(msg)

    def _handle_server_message(self, msg: dict):
        mtype = msg.get("type")
        if mtype == "crisis_alert":
            # Deliberately first, and deliberately not gated on self._recording
            # or on the live-pipeline flag. Nothing about a customer at risk is
            # conditional on the compliance layer's settings.
            # The alerts column, not the checklist. It used to go in at the
            # top of the one panel and push the checklist down - so an advisor
            # scrolled past ~600px of red card to reach the vulnerability
            # questions, which are the seven they need most at that moment.
            self._alerts_panel.show_crisis(msg)
            return
        if mtype == "compliance_alert":
            # The server's last few fragments land after the call has stopped -
            # the log shows one arriving after session_ended - and each of them
            # put the live checklist back on screen next to the finished call's
            # summary. Nothing about a call that has ended is worth acting on.
            if not self._recording:
                return
            forbidden = msg.get("forbidden_hits") or []
            if forbidden:
                # forbidden-only message: show the red breach banner without
                # disturbing the live checklist (missing_items is empty here).
                self._compliance_panel.add_forbidden(forbidden)
                return
            cues = msg.get("cue_hits") or []
            if cues:
                # customer-cue message (R4): amber, doesn't touch the checklist.
                self._compliance_panel.add_cues(cues)
                return
            items = msg.get("missing_items", []) or []
            self._missing_ids = {i.get("id") for i in items if i.get("id")}
            # New rulebook fields. The old matcher sends neither, and the panel
            # hides both when they are absent, so one widget serves both servers.
            has_stage = bool(msg.get("sections") or msg.get("section_checks")
                             or msg.get("stage"))
            if has_stage:
                self._rulebook_call = True
            # Only a message that CARRIES stage fields may change the stage.
            # The server also sends a "good job" message the moment a check goes
            # green - missing_items empty, praise set, and no stage fields at
            # all - and passing that straight through read as "there is no
            # checklist any more", so the panel blanked to a bare heading every
            # time the advisor got something right.
            if has_stage:
                self._compliance_panel.update_stage(
                    msg.get("stage"), msg.get("sections"),
                    msg.get("section_checks"))
            # What must NOT be said in this section. Its own column, and only
            # from a message that carries stage fields - the same reason
            # update_stage is gated: a "good job" message carries no stage and
            # would otherwise blank the warnings every time a check went green.
            if has_stage:
                self._compliance_panel.set_still_to_do(msg.get("still_to_do"))
                # Criticals left behind in an earlier stage. Cards, not list
                # rows: the panel moves on with the conversation now, so one
                # of these would otherwise leave the screen and never return.
                self._alerts_panel.set_open_criticals(msg.get("open_criticals"))
            if has_stage:
                self._alerts_panel.set_warnings(msg.get("warnings"))
                # Corrections for mistakes already made. Same gate: a "good
                # job" message carries no stage and would otherwise clear
                # a correction the advisor is halfway through reading.
                self._alerts_panel.set_trigger_actions(
                    msg.get("trigger_actions"))
                # Signposted, and the text either sent or never wanted. The
                # card was built to stay all call so an advisor who looked
                # away still had the numbers; compliance watched it in use
                # and asked for it to go once its job is done.
                if msg.get("crisis_resolved"):
                    self._alerts_panel.resolve_crisis()
            alert = msg.get("alert") or {}
            self._compliance_panel.set_missing_parts(alert.get("missing_parts"))
            self._compliance_panel.update_missing(items)
        elif mtype == "connection_status":
            # Locally generated by AudioStreamer while the socket is down. The call
            # keeps recording to disk, so this reassures rather than alarms.
            self._show_connection_status(msg.get("state", ""))
        elif mtype == "transcription_status":
            self._compliance_panel.set_transcription_status(msg.get("state", ""))
        elif mtype == "ie_panel":
            # Same rule as the checklist: a message landing after the call has
            # stopped belongs to a finished call.
            if self._recording:
                self._show_ie_panel(msg)
        elif mtype == "session_summary":
            print(f"[widget] session_summary received: score={msg.get('score')} "
                  f"scoring={msg.get('scoring_enabled')} "
                  f"covered={msg.get('covered')} missing={msg.get('missing')} "
                  f"recording_saved={msg.get('recording_saved')}")
            self._show_server_summary(msg)
            # Fix 2: the server confirms the audio is safely captured right here
            # in session_summary. Mark saved and release the socket NOW — don't
            # wait on upload_complete, which is the background merge and can be
            # minutes away on a long call (that wait was the "Saving…" freeze).
            if msg.get("recording_saved"):
                self._summary_card.mark_saved()
            QTimer.singleShot(500, self._close_finished_streamer)
        elif mtype == "upload_complete":
            # Background merge finished. The socket is usually already closed;
            # if it's still open this just reaffirms the saved state.
            self._summary_card.mark_saved()
            QTimer.singleShot(500, self._close_finished_streamer)
        elif mtype == "dialer_activate":
            self._handle_dialer_activate(msg)
        elif mtype == "dialer_stop":
            # Mirror the Stop button. Ignore if not on a call.
            if self._recording:
                print(f"[dialer] {_stamp()} stop -> ending the call")
                self._stop_recording()
            else:
                print(f"[dialer] {_stamp()} stop ignored - not recording")
        elif mtype == "dialer_pause":
            # Future: dialer-driven PCI pause. Same state machine as the manual
            # button, so manual and dialer control never fight.
            print(f"[dialer] {_stamp()} pause - "
                  f"{'on a call' if self._recording else 'not on a call, nothing to pause'}")
            self._set_paused(True)
        elif mtype == "dialer_resume":
            print(f"[dialer] {_stamp()} resume - "
                  f"{'on a call' if self._recording else 'not on a call, nothing to resume'}")
            self._set_paused(False)
        # Unknown types are ignored quietly.

    def _show_ie_panel(self, msg: dict):
        """Draw an `ie_panel` message, and make room when the column appears."""
        try:
            if self._ie_panel.apply(msg):
                self._fit_ie_column(self._ie_panel.isVisible())
        except Exception as exc:                      # noqa: BLE001
            # A drawing fault in the new column must never cost the advisor
            # the recording or the other three columns.
            print(f"[ie] panel not drawn ({type(exc).__name__}: {exc})")

    def _reset_ie_panel(self):
        try:
            if self._ie_panel.clear():
                self._fit_ie_column(False)
        except Exception as exc:                      # noqa: BLE001
            print(f"[ie] panel not cleared ({type(exc).__name__}: {exc})")

    def _fit_ie_column(self, showing: bool):
        """Widen (or narrow) the window by exactly the I&E column.

        The other columns grow the window to the LEFT so the call card never
        moves (ComplianceAlertPanel._sync_window). This column sits to the
        RIGHT of the card, so it grows the window to the right instead - the
        card still does not move - unless that would run off the screen, in
        which case the window slides left just enough, and slides back by the
        same amount when the column goes. One setGeometry, for the reason
        _sync_window gives: two calls lay the row out twice.
        """
        if not self.isVisible():
            return
        lay = self.centralWidget().layout() if self.centralWidget() else None
        # By the column's own width, not the window's sizeHint. Measured in
        # tests/test_ie_panel_widget.py: after the column hid, the stacked
        # page still reported the wider hint and the window never gave the
        # 346px back. The column is exactly WIDTH plus one gap of the row.
        page = self._page_main.layout()
        delta = IEPanel.WIDTH + (page.spacing() if page is not None else 6)
        new_w = self.width() + (delta if showing else -delta)
        new_w = max(new_w, self.minimumWidth())
        x, y, h = self.x(), self.y(), self.height()
        scr = self.screen() or QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else None
        x, self._ie_shift = self._ie_column_x(
            x, new_w, showing, self._ie_shift,
            avail.left() if avail is not None else None,
            avail.right() + 1 if avail is not None else None)
        if new_w != self.width() or x != self.x():
            self.setGeometry(x, y, new_w, h)
            if lay is not None:
                lay.activate()

    @staticmethod
    def _ie_column_x(x, new_w, showing, shift, left, right):
        """(window x, shift to undo later) for the I&E column appearing or going.

        The window only ever slides LEFT to make room, never right - moving it
        right moves the call card, which must stay where the advisor left it.
        A window already hanging off the left edge stays put (the first
        version "corrected" that by sliding it right, measured: the card moved
        143px). Going, it slides back by exactly what it moved.
        """
        if not showing:
            return x + shift, 0
        if left is None or right is None or x + new_w <= right:
            return x, 0
        nx = min(x, max(right - new_w, left))
        return nx, x - nx

    # A second start for the call already recording - the same start sent
    # twice, or that customer redialled straight away - is not a new call.
    DUPLICATE_START_S = 120
    # Labels the dialer sends where a customer reference belongs (the api's
    # _PLACEHOLDER_REFS): two different calls can both carry one.
    _PLACEHOLDER_REFS = {"hotkey", "-", "--", "n/a", "na", "none", "null", "unknown"}

    def _same_dialer_call(self, msg: dict) -> bool:
        """Is this dialer start for the call already recording?

        The start carries no per-call id (XDial sends that on the end), so the
        lead, or failing that the customer reference, and the time decide. A
        manual call is never the same as a dialer one.
        """
        cur = self._call_dialer_meta
        if not cur or time.monotonic() - self._call_started_at > self.DUPLICATE_START_S:
            return False
        lead_a, lead_b = (str(m.get("lead_id") or "").strip() for m in (cur, msg))
        if lead_a and lead_b:
            return lead_a == lead_b
        ref_a, ref_b = (str(m.get("customer_reference") or "").strip() for m in (cur, msg))
        return bool(ref_a) and ref_a == ref_b and ref_a.lower() not in self._PLACEHOLDER_REFS

    def _end_superseded_call(self):
        """End the call a new dialer start has replaced, ready for the new one.

        Its messages are cut off first: the server's summary of the old call
        lands about a second after the stop and would be read as the new call's
        (covering its screen). Its socket is still closed after the usual 15 s,
        but by its own timer, so the new call's own close never strands it.
        """
        if self._streamer is not None:
            self._streamer.on_message = None
        self._stop_recording()
        self._stop_summary_wait()
        old, self._closing_streamer = self._closing_streamer, None
        if old is not None:
            QTimer.singleShot(15000, lambda s=old: self._close_streamer(s))
        self._show_front()

    @staticmethod
    def _close_streamer(s):
        try:
            s.close()
        except Exception:
            pass

    def _take_queued_activate(self):
        msg, self._queued_activate = self._queued_activate, None
        if msg is not None:
            self._handle_dialer_activate(msg)

    def _handle_dialer_activate(self, msg: dict):
        """Dialer-driven auto-start — behaves exactly like clicking Start.

        A start while a call is still open means that call is over - the dialer
        never sent its end (24 Oct: one call recorded for a day, and every call
        after it silently not recorded). The old call is ended and this one
        started straight after it, never two at once (OUTSTANDING F3).
        """
        if self._starting:
            # A call is connecting: this start waits for it (the newest wins),
            # then ends it or follows it - _on_call_connected / _on_call_failed.
            print(f"[dialer] {_stamp()} start queued - the previous call is still connecting; "
                  f"this one follows it")
            self._queued_activate = msg
            return
        if self._recording:
            if self._same_dialer_call(msg):
                print(f"[dialer] {_stamp()} start ignored - the same call is already recording")
                return
            print("[dialer] a new call while recording - ending the old one first")
            self._end_superseded_call()
        # First-run gate: if the agent hasn't picked a mic yet, do NOT record on
        # a default/wrong device — surface the setup overlay and bail. The dialer
        # re-fires on the next call once setup is done.
        if _needs_mic_gate(self._token, self._settings.value("audio/mic_name", "") or ""):
            print(f"[dialer] {_stamp()} start NOT recorded - no microphone chosen yet "
                  f"(the setup screen is shown)")
            self._show_window()
            self._show_mic_gate()
            return
        # Stash the call metadata so the upcoming session_start can store it on
        # the session (one-shot; cleared after _start_recording consumes it).
        self._pending_dialer_meta = {
            "customer_reference": msg.get("customer_reference"),
            "lead_id": msg.get("lead_id"),
            "campaign_id": msg.get("campaign_id"),
            "call_direction": msg.get("call_direction"),
            "is_transfer": msg.get("is_transfer"),
            "department": msg.get("department"),
        }
        # Prefill the reference (fall back to lead_id) and the customer name when the
        # dialer resolved it (via the CRM phone->client lookup). If no name came
        # through, leave the field blank rather than showing a stale value.
        ref = msg.get("customer_reference") or msg.get("lead_id") or ""
        if ref:
            self._reference_edit.setText(str(ref))
        name = (msg.get("customer_name") or "").strip()
        if name:
            self._customer_name_edit.setText(name)
        else:
            self._customer_name_edit.clear()
        # Honor the call leg's department (e.g. a transfer routes to Advisor).
        # Set it now so session_start scopes the server checklist correctly, and
        # refresh the on-screen config to match (best-effort, non-blocking).
        dept = (msg.get("department") or "").strip()
        if dept and dept != self._active_department:
            self._active_department = dept
            if self._token:
                self._cfg_refresh_worker = ConfigRefreshWorker(self._api_base, self._token, dept)
                self._cfg_refresh_worker.loaded.connect(
                    lambda cfg, etag: self._apply_config(cfg, etag))
                self._cfg_refresh_worker.start()
        # Bring the widget to the foreground for the agent.
        self._show_window()
        # Reuse the SAME start path as the manual button — no parallel logic. The
        # name may be blank (if the CRM lookup found nothing), so don't require it.
        print(f"[dialer] {_stamp()} start -> starting the recording")
        self._start_recording(require_name=False)

    def _close_finished_streamer(self):
        s = getattr(self, "_closing_streamer", None)
        if s is not None:
            self._closing_streamer = None
            try:
                s.close()
            except Exception:
                pass

    def _show_saved_confirmation(self, duration: int):
        """Recording-only: show a simple 'recording saved' card (no compliance)."""
        self._server_summary_shown = True   # block any stale compliance summary
        self._summary_card.show_saved_only(duration)
        self._front_card.setVisible(False)
        self._settings_card.setVisible(False)
        self._summary_card.setVisible(True)

    SUMMARY_WAIT_MS = 25_000

    def _show_pending_summary(self, duration: int):
        """Hold the card until the server's verdict lands.

        With a backstop: if the summary never arrives - the socket dropped on
        the way, the server fell over - the card must not sit on "working out
        your score" for the rest of the shift. It falls back to the plain saved
        confirmation, which is the one thing still known to be true. The audio
        is written to disk during the call, not at the end.
        """
        if getattr(self, "_server_summary_shown", False):
            return
        print("[widget] waiting for the server summary")
        self._summary_card.show_pending(duration)
        self._front_card.setVisible(False)
        self._settings_card.setVisible(False)
        self._summary_card.setVisible(True)

        self._summary_wait = QTimer(self)
        self._summary_wait.setSingleShot(True)
        self._summary_wait.timeout.connect(
            lambda d=duration: self._summary_never_came(d))
        self._summary_wait.start(self.SUMMARY_WAIT_MS)

    def _summary_never_came(self, duration: int):
        if getattr(self, "_server_summary_shown", False):
            return
        print("[widget] no server summary — falling back to 'recording saved'")
        self._show_saved_confirmation(duration)

    def _stop_summary_wait(self):
        t = getattr(self, "_summary_wait", None)
        if t is not None:
            t.stop()
            self._summary_wait = None

    def _show_local_summary(self, duration: int):
        """Provisional summary from the last live state. The server sends an
        authoritative session_summary that overrides this; once that arrives,
        this must never clobber it."""
        if getattr(self, "_server_summary_shown", False):
            return
        print("[widget] showing LOCAL summary (provisional)")
        total = self._all_criteria_labels
        missing = {i for i in self._missing_ids if i in total}
        covered_ids = [i for i in total if i not in missing]
        covered = [total[i] for i in covered_ids]
        missed = [total[i] for i in missing]
        score = (len(covered_ids) / len(total)) if total else 1.0
        self._summary_card.show_summary(score, covered, missed, duration)
        self._front_card.setVisible(False)
        self._settings_card.setVisible(False)
        self._summary_card.setVisible(True)

    def _name_check(self, check_id, msg):
        """A check id turned into something a person can read.

        Three sources, in order. `check_info` is the rulebook server telling us
        the label and the stage outright - it has to, because the widget's own
        id -> label map is built from the backend's `criteria` config, which is
        the OLD matcher's list and holds none of the rulebook's ids. Every one
        of them fell through to the id, and the advisor's summary read
        "onb.dpa_dob, cc.aryza_loaded, ff.duration".

        The map still serves the old matcher, and the raw id is the last resort
        - ugly, but better than dropping a missed requirement off the list.
        """
        info = (msg.get("check_info") or {}).get(check_id)
        if info:
            return {"label": info.get("label") or check_id,
                    "section": info.get("section") or ""}
        known = self._all_criteria_labels.get(check_id)
        return {"label": known or check_id, "section": ""}

    def _show_server_summary(self, msg: dict):
        self._server_summary_shown = True  # authoritative — wins over local
        self._stop_summary_wait()
        # Feed the idle panel's THIS SHIFT tiles. Session-only, and the score is
        # recorded only when the server actually sent one — a silent trial sends
        # none, and a made-up average would be worse than a dash.
        self._compliance_panel.record_call_result(
            score=msg.get("score"), flags=len(self._missing_ids or ()))
        # No score => show the agent nothing about performance, just that the call
        # was saved. Two cases reach here: the live layer is off for this agent, and
        # scoring is switched off for their department (a separate setting).
        #
        # The test is "did the server send a score", not "which switches are set".
        # The server decides and simply omits the numbers; the widget never has to
        # know the rules, and an older build cannot end up showing a score the
        # dashboard does not have. `is None` and not falsiness — 0.0 is a real score.
        score = score_fraction(msg.get("score"))
        if not self._live_pipeline or score is None:
            self._summary_card.show_saved_only(
                int(msg.get("duration_seconds", self._elapsed) or 0))
            self._front_card.setVisible(False)
            self._settings_card.setVisible(False)
            self._summary_card.setVisible(True)
            return
        print("[widget] showing SERVER summary (authoritative)")
        # The rulebook server sends `covered` as {id: {how, evidence}} and the
        # old matcher as a plain list. Iterating either yields the ids.
        covered = list(msg.get("covered") or [])
        missed = list(msg.get("missing") or [])
        duration = int(msg.get("duration_seconds", self._elapsed) or 0)
        covered = [self._name_check(x, msg) for x in covered]
        missed = [self._name_check(x, msg) for x in missed]
        self._summary_card.show_summary(score, covered, missed, duration)
        self._front_card.setVisible(False)
        self._settings_card.setVisible(False)
        self._summary_card.setVisible(True)

    def _on_new_call(self):
        self._customer_name_edit.clear()
        self._reference_edit.clear()
        self._show_front()

    def _tick(self):
        self._elapsed += 1
        m, s = divmod(self._elapsed, 60)
        self._timer_lbl.setText(f"{m:02d}:{s:02d}")

    def _on_error(self, message: str):
        self._stop_recording()
        self._tray.showMessage(
            "Spark Flow",
            "Connection issue – recording stopped. Please reconnect.",
            QSystemTrayIcon.MessageIcon.Warning, 4000)
        QMessageBox.critical(
            self, "Connection Issue",
            f"{message}\n\nPlease check your connection and start a new recording.")

    # ── Tray interaction ──────────────────────────────────────
    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._show_window()

    def _show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        event.ignore()
        # While signed out the window must stay put — hiding it is what made the
        # sign-out invisible in the first place. Quit from the tray still works.
        if getattr(self, "_logged_out_sticky", False):
            self._surface_login_window()
            self._tray.showMessage(
                "Spark Flow – sign in required",
                "Calls are NOT being recorded until you sign in.",
                QSystemTrayIcon.MessageIcon.Warning, 4000)
            return
        self.hide()
        self._tray.showMessage(
            "Spark Flow",
            "Running in the system tray.  Right-click the icon to quit.",
            QSystemTrayIcon.MessageIcon.Information, 2500)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.WindowStateChange and self.isMinimized():
            event.ignore()
            if getattr(self, "_logged_out_sticky", False):
                self._surface_login_window()   # minimising away a sign-out is the bug
                return
            self.hide()
            return
        super().changeEvent(event)

    def _quit(self):
        if self._recording:
            self._stop_recording()
            # stop + session_end are queued behind the call's audio now (GF1); give
            # them a few seconds to go out before the process ends, as the old direct
            # send did.
            s = getattr(self, "_closing_streamer", None)
            flush = getattr(s, "flush", None)
            if callable(flush):
                try:
                    flush(5.0)
                except Exception:
                    pass
        self._stop_control_connection()
        # Quit while the browser sign-in is waiting: stop the wait first. The worker
        # can wait up to 5 minutes, and a QThread still running when the app ends
        # aborts the process.
        w = getattr(self, "_login_worker", None)
        if w is not None and getattr(w, "sso_config", None) and w.isRunning():
            w.cancel()
            w.wait(7000)
        _end_pyaudio(self._pa)
        QApplication.quit()


# ──────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────
class _Tee:
    """Write to the console (when there is one) AND the log file."""

    def __init__(self, stream, fh):
        self._stream = stream
        self._fh = fh

    def write(self, text):
        for target in (self._stream, self._fh):
            try:
                if target is not None:
                    target.write(text)
            except Exception:
                pass

    def flush(self):
        for target in (self._stream, self._fh):
            try:
                if target is not None:
                    target.flush()
            except Exception:
                pass


def log_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "Spark Flow" / "logs" / "widget.log"


def setup_logging() -> Path | None:
    """Mirror everything the widget prints into a log file.

    This is a --windowed build: there is no console, so print() output is simply lost.
    That is why field failures (a stalled update, an unexplained sign-out) have had to be
    diagnosed by guesswork — an agent had nothing to send us. Keep a bounded log under
    %LOCALAPPDATA%\\Spark Flow\\logs so support can just ask for the file.
    """
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Roll at ~2MB so it can never grow without bound on an agent's machine.
        if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
            path.replace(path.with_name("widget.prev.log"))
        fh = open(path, "a", encoding="utf-8", buffering=1, errors="replace")
        sys.stdout = _Tee(sys.__stdout__, fh)
        sys.stderr = _Tee(sys.__stderr__, fh)
        print(f"\n===== Spark Flow {APP_VERSION} starting "
              f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} =====")
        return path
    except Exception:
        return None      # logging must never stop the widget starting


_INSTANCE_LOCK = None


def acquire_single_instance(key: str = "SparkFlowWidget-singleton") -> bool:
    """True if we are the only running copy; False means one is already up.

    Two copies must never run. Beyond the obvious duplication, this build is a
    PyInstaller ONE-FILE exe: every instance unpacks ~44MB (including python312.dll)
    into its own %TEMP%\\_MEIxxxxxx and deletes it on exit. Two of them starting at once
    — which is exactly what the updater's relaunch-and-retry could cause — race over
    that temp state while antivirus scans it, and the loser dies with
    "Failed to load Python DLL ... python312.dll".

    The lock is a named shared-memory segment; Windows frees it automatically when the
    last process detaches, so a crash can't leave it stuck.
    """
    global _INSTANCE_LOCK
    try:
        from PyQt6.QtCore import QSharedMemory
        _INSTANCE_LOCK = QSharedMemory(key)
        return bool(_INSTANCE_LOCK.create(1))
    except Exception as exc:  # noqa: BLE001 — never block startup on the guard itself
        print(f"[startup] single-instance check unavailable: {exc}")
        return True


def main():
    lp = setup_logging()
    print(f">>> Spark Flow widget {APP_VERSION} <<<")
    if lp:
        print(f"[startup] logging to {lp}")
    # Crisp text on fractional-DPI displays (must be set before QApplication).
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    if not acquire_single_instance():
        print("[startup] Spark Flow is already running — exiting this copy")
        return 0
    app.setApplicationName("Spark Flow")
    app.setOrganizationName(ORG)
    app.setQuitOnLastWindowClosed(False)
    _icon_path = resource_path("assets/icon.png")
    if os.path.exists(_icon_path):
        app.setWindowIcon(QIcon(_icon_path))

    _app_font = QFont("Plus Jakarta Sans")
    if not _app_font.exactMatch():
        _app_font = QFont("Segoe UI")
    _app_font.setPointSizeF(10)
    _app_font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    _app_font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    app.setFont(_app_font)

    win = MainWindow()
    # Auto-start on login: the installer adds a "--minimized" Run entry so the widget
    # comes up quietly in the system tray instead of popping a window. The control
    # connection still opens via the remembered session, so the dialer can reach it.
    # With no remembered session we show the window so the agent can log in.
    if "--minimized" in sys.argv and win._token:
        pass
    else:
        win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
