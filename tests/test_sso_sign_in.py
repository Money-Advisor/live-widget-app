# -*- coding: utf-8 -*-
"""Single sign-on in the widget (Nooh's SingleSso, ported 25 Nov 2026).

sso_sign_in.py does the browser sign-in (PKCE, a loopback address) and renewals; main.py
decides from the backend's /auth/sso-config whether the sign-in screen offers it, and
renews each session the way it was signed in. With SSO not offered, everything here
must be exactly what it was before.

No test reaches a server: the SSO server's answers are stand-ins, the "browser" is a
thread that calls the widget's loopback address, and every window reads a throwaway
settings file whose servers are dead local ports.
"""
import base64
import hashlib
import json
import socket
import threading
import urllib.request
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication, QWidget

import main
import sso_sign_in

app = QApplication.instance() or QApplication([])

ISSUER = "https://sso.test/"
META = {"issuer": ISSUER, "authorization_endpoint": ISSUER + "connect/authorize",
        "token_endpoint": ISSUER + "connect/token"}
CFG = {"enabled": True, "dashboard": False, "widget": True, "password_sign_in": True,
       "issuer": ISSUER, "dashboard_client_id": "sparkflow-web",
       "widget_client_id": "sparkflow-widget",
       "scope": "openid profile email roles offline_access sparkflow-api"}


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.headers = {}

    def json(self):
        return self._body


@pytest.fixture(scope="module", autouse=True)
def _never_the_real_widget_settings(tmp_path_factory):
    """Every window here reads a throwaway INI (never the real registry key - see
    test_focus_ui.py), with both servers on dead local ports so nothing is reached."""
    path = str(tmp_path_factory.mktemp("sso-settings") / "widget.ini")
    s = QSettings(path, QSettings.Format.IniFormat)
    s.setValue("api/base_url", "http://127.0.0.1:9")
    s.setValue("ws/url", "ws://127.0.0.1:9")
    s.sync()
    real = main.QSettings
    main.QSettings = lambda *a, **k: QSettings(path, QSettings.Format.IniFormat)
    yield path
    main.QSettings = real


@pytest.fixture(autouse=True)
def _session_back_to_firebase(_never_the_real_widget_settings):
    # Each test starts with no remembered SSO answer and nobody signed in.
    s = QSettings(_never_the_real_widget_settings, QSettings.Format.IniFormat)
    for key in ("auth/sso_config", "auth/method", "auth/sso_session", "auth/token",
                "auth/refresh_token", "auth/user"):
        s.remove(key)
    s.sync()
    yield
    main.set_session_auth("firebase")


@pytest.fixture
def sso_server(monkeypatch):
    """The SSO server: its discovery document, and a token endpoint that records."""
    seen = {"posts": []}

    def get(url, timeout=None, **_):
        seen["get"] = url
        return _Resp(200, META)

    def post(url, data=None, timeout=None, **_):
        seen["posts"].append((url, dict(data or {})))
        return _Resp(200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600})

    monkeypatch.setattr(sso_sign_in, "_get", get)
    monkeypatch.setattr(sso_sign_in, "_post", post)
    return seen


def _browser(reply):
    """A stand-in browser: reads the sign-in address, then comes back to the widget."""
    seen = {}

    def open_browser(url):
        seen["url"] = url
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        seen["query"] = q
        back = reply(q)

        def go():
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                opener.open(f"{sso_sign_in.REDIRECT_URI}?{urlencode(back)}", timeout=5).read()
            except Exception:
                pass

        threading.Thread(target=go, daemon=True).start()
        return True

    return open_browser, seen


# ── The browser sign-in ───────────────────────────────────────────────────

def test_browser_sign_in_swaps_the_code_for_tokens_with_pkce(sso_server):
    browser, seen = _browser(lambda q: {"code": "the-code", "state": q["state"]})

    result = sso_sign_in.sign_in(CFG, open_browser=browser, timeout=10)

    assert result["token"] == "at" and result["refresh_token"] == "rt" and result["expires_in"] == 3600
    assert result["session"] == {"issuer": ISSUER, "client_id": "sparkflow-widget",
                                 "token_endpoint": ISSUER + "connect/token"}
    assert sso_server["get"] == ISSUER + ".well-known/openid-configuration"
    q = seen["query"]
    assert seen["url"].startswith(ISSUER + "connect/authorize?")
    assert q["client_id"] == "sparkflow-widget"
    assert q["redirect_uri"] == "http://127.0.0.1:53682/callback"
    assert q["code_challenge_method"] == "S256"
    assert "sparkflow-api" in q["scope"] and "offline_access" in q["scope"]
    url, data = sso_server["posts"][0]
    assert url == ISSUER + "connect/token"
    assert data["grant_type"] == "authorization_code" and data["code"] == "the-code"
    # The token request proves the PKCE verifier that matches the challenge sent.
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(data["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert q["code_challenge"] == expected


def test_no_access_is_explained(sso_server):
    browser, _ = _browser(lambda q: {"error": "access_denied", "state": q["state"],
                                     "error_description": "You can't open Spark Flow"})

    with pytest.raises(sso_sign_in.SsoError, match="You can't open Spark Flow"):
        sso_sign_in.sign_in(CFG, open_browser=browser, timeout=10)
    assert sso_server["posts"] == []


def test_a_reply_for_another_sign_in_is_ignored(sso_server):
    browser, _ = _browser(lambda q: {"code": "c", "state": "not-ours"})

    with pytest.raises(sso_sign_in.SsoError, match="timed out"):
        sso_sign_in.sign_in(CFG, open_browser=browser, timeout=1.5)
    assert sso_server["posts"] == []


def test_cancel_stops_waiting_for_the_browser(sso_server):
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()

    with pytest.raises(sso_sign_in.SsoCancelled):
        sso_sign_in.sign_in(CFG, open_browser=lambda url: True, timeout=30, cancelled=stop)


def test_a_sign_in_address_already_in_use_is_explained(sso_server):
    held = socket.socket()
    held.bind(("127.0.0.1", sso_sign_in.REDIRECT_PORT))
    held.listen(1)
    try:
        with pytest.raises(sso_sign_in.SsoError, match="another program"):
            sso_sign_in.sign_in(CFG, open_browser=lambda url: True, timeout=2)
    finally:
        held.close()


def test_an_unreachable_sign_in_server_is_explained(monkeypatch):
    def down(*_a, **_k):
        raise sso_sign_in.requests.ConnectionError("refused")
    monkeypatch.setattr(sso_sign_in, "_get", down)

    with pytest.raises(sso_sign_in.SsoError, match="Could not reach"):
        sso_sign_in.sign_in(CFG, open_browser=lambda url: True, timeout=2)


# ── Renewals: the way the session was signed in ───────────────────────────

SESSION = {"issuer": ISSUER, "client_id": "sparkflow-widget", "token_endpoint": ISSUER + "connect/token"}


def test_an_sso_session_renews_at_the_sso_server(sso_server):
    main.set_session_auth("sso", SESSION)

    data = main.api_refresh("http://api.test", "rt1")

    assert data["token"] == "at" and data["refresh_token"] == "rt"
    url, sent = sso_server["posts"][0]
    assert url == ISSUER + "connect/token"
    assert sent == {"grant_type": "refresh_token", "refresh_token": "rt1", "client_id": "sparkflow-widget"}


def test_a_session_from_before_sso_still_renews_through_the_backend(monkeypatch):
    calls = []
    monkeypatch.setattr(main.requests, "post", lambda url, **kw: calls.append(url)
                        or _Resp(200, {"token": "fb", "refresh_token": "r", "expires_in": 3600}))
    main.set_session_auth("firebase")

    main.api_refresh("http://api.test", "old-firebase-refresh-token")

    assert calls == ["http://api.test/auth/refresh-widget"]


def test_an_sso_method_with_no_session_details_is_treated_as_email_and_password():
    main.set_session_auth("sso", {})
    assert main.session_auth_method() == "firebase"


def test_a_revoked_sso_session_signs_the_agent_out(monkeypatch):
    monkeypatch.setattr(sso_sign_in, "_post", lambda url, **kw: _Resp(400, {"error": "invalid_grant"}))
    main.set_session_auth("sso", SESSION)

    with pytest.raises(main.AuthError):
        main.api_refresh("http://api.test", "revoked")


def test_an_unreachable_sign_in_server_keeps_the_session(monkeypatch):
    def down(*_a, **_k):
        raise sso_sign_in.requests.ConnectionError("refused")
    monkeypatch.setattr(sso_sign_in, "_post", down)
    main.set_session_auth("sso", SESSION)

    with pytest.raises(main.BackendError) as e:
        main.api_refresh("http://api.test", "rt")
    assert not isinstance(e.value, main.AuthError)        # transient: never a sign-out


def test_a_sign_in_server_error_keeps_the_session(monkeypatch):
    monkeypatch.setattr(sso_sign_in, "_post", lambda url, **kw: _Resp(502, {}))
    main.set_session_auth("sso", SESSION)

    with pytest.raises(main.BackendError) as e:
        main.api_refresh("http://api.test", "rt")
    assert not isinstance(e.value, main.AuthError)


# ── What the backend offers ───────────────────────────────────────────────

@pytest.mark.parametrize("cfg", [
    None, {}, {"enabled": False, "widget": False, "dashboard": False, "password_sign_in": True},
    dict(CFG, widget=False), dict(CFG, enabled=False), dict(CFG, issuer=""), "nonsense",
])
def test_sso_is_offered_only_when_the_backend_says_so_for_the_widget(cfg):
    assert sso_sign_in.widget_offered(cfg) is False


def test_an_older_or_unreachable_backend_offers_nothing(monkeypatch):
    monkeypatch.setattr(sso_sign_in.requests, "get", lambda url, **kw: _Resp(404, {"detail": "Not Found"}))
    assert sso_sign_in.fetch_config("http://api.test") is None

    def down(*_a, **_k):
        raise sso_sign_in.requests.ConnectionError("refused")
    monkeypatch.setattr(sso_sign_in.requests, "get", down)
    assert sso_sign_in.fetch_config("http://api.test") is None


# ── The sign-in worker ────────────────────────────────────────────────────

def _run(worker):
    got = {}
    worker.succeeded.connect(lambda *a: got.update(ok=a))
    worker.failed.connect(lambda m: got.update(failed=m))
    worker.run()                         # on this thread: the signals arrive at once
    return got


def test_an_sso_sign_in_is_recorded_on_the_backend_then_loads_the_config(monkeypatch):
    order = []
    monkeypatch.setattr(main.sso_sign_in, "sign_in", lambda cfg, cancelled=None: order.append("browser") or {
        "token": "at", "refresh_token": "rt", "expires_in": 3600, "session": SESSION})

    def backend_login(base, token):
        order.append(("sso-widget-login", token))
        return {"id": "u1", "name": "Ann", "email": "ann@t.test", "company_name": "TIG", "role": "agent",
                "department": None}
    monkeypatch.setattr(main, "api_sso_widget_login", backend_login)
    monkeypatch.setattr(main, "api_get_config", lambda base, token, *a, **k: order.append(("config", token))
                        or type("R", (), {"status_code": 200, "json": lambda self: {"criteria": []},
                                          "headers": {"ETag": "e1"}})())

    worker = main.LoginWorker("http://api.test", "", "", sso_config=CFG)
    got = _run(worker)

    assert order == ["browser", ("sso-widget-login", "at"), ("config", "at")]
    token, refresh, expires, user, config, etag = got["ok"]
    assert (token, refresh, expires, etag) == ("at", "rt", 3600, "e1")
    assert user["email"] == "ann@t.test"
    assert worker.sso_session == SESSION


def test_the_backends_refusal_is_shown_in_its_own_words(monkeypatch):
    monkeypatch.setattr(main.sso_sign_in, "sign_in", lambda cfg, cancelled=None: {
        "token": "at", "refresh_token": "rt", "expires_in": 3600, "session": SESSION})
    words = "You're signed in, but you haven't been added to Spark Flow yet."
    monkeypatch.setattr(main.requests, "post", lambda url, **kw: _Resp(403, {"detail": words}))

    got = _run(main.LoginWorker("http://api.test", "", "", sso_config=CFG))

    assert got == {"failed": words}


def test_an_email_and_password_sign_in_never_touches_sso(monkeypatch):
    monkeypatch.setattr(main.sso_sign_in, "sign_in", lambda *a, **k: pytest.fail("SSO used"))
    monkeypatch.setattr(main, "api_login", lambda base, e, p: {
        "token": "fb", "refresh_token": "r", "expires_in": "3600", "user": {"email": e}})
    monkeypatch.setattr(main, "api_get_config", lambda *a, **k: type(
        "R", (), {"status_code": 200, "json": lambda self: {}, "headers": {}})())

    worker = main.LoginWorker("http://api.test", "a@b.c", "pw")
    got = _run(worker)

    assert got["ok"][3] == {"email": "a@b.c"}
    assert worker.sso_session == {}


# ── The sign-in screen ────────────────────────────────────────────────────

def _window(monkeypatch=None):
    win = main.MainWindow()
    assert win._settings.format() == QSettings.Format.IniFormat and not win._token
    win._refresh_sso_config = lambda: None          # these tests feed the answer themselves
    return win


def _screen(win):
    return {
        "fields": not win._email_edit.isHidden() and not win._pw_edit.isHidden(),
        "forgot": not win._forgot_btn.isHidden(),
        "button": win._signin_btn.text(),
        "alt": "" if win._alt_signin_btn.isHidden() else win._alt_signin_btn.text(),
    }


BEFORE = {"fields": True, "forgot": True, "button": "Sign In", "alt": ""}


def test_the_sign_in_screen_asks_the_backend_and_follows_its_answer(monkeypatch):
    asked = []
    monkeypatch.setattr(main.sso_sign_in, "fetch_config", lambda base, timeout=5: asked.append(base) or CFG)
    win = main.MainWindow()                         # signed out: it asks as the screen comes up
    deadline = __import__("time").monotonic() + 5
    while _screen(win)["button"] != "Sign in with your company account" and __import__("time").monotonic() < deadline:
        app.processEvents()

    assert asked and asked[0] == "http://127.0.0.1:9"
    assert _screen(win)["button"] == "Sign in with your company account"
    win._on_sso_config({"enabled": False, "dashboard": False, "widget": False, "password_sign_in": True})


def test_without_sso_the_sign_in_screen_is_exactly_as_before():
    win = _window()
    assert _screen(win) == BEFORE

    win._on_sso_config({"enabled": False, "dashboard": False, "widget": False, "password_sign_in": True})
    assert _screen(win) == BEFORE
    win._on_sso_config(dict(CFG, widget=False))      # SSO on the dashboard only
    assert _screen(win) == BEFORE
    win._on_sso_config(None)                         # backend unreachable: no change
    assert _screen(win) == BEFORE


def test_the_screen_offers_the_company_account_when_the_backend_does():
    win = _window()
    win._on_sso_config(CFG)

    assert _screen(win) == {"fields": False, "forgot": False, "button": "Sign in with your company account",
                            "alt": "Sign in with email and password instead"}
    # Remembered for the next start, so the screen is right at once.
    assert json.loads(win._settings.value("auth/sso_config")) == CFG
    win._on_sso_config({"enabled": False, "dashboard": False, "widget": False, "password_sign_in": True})
    assert _screen(win) == BEFORE                    # switched off again: back as it was


def test_the_agent_can_choose_email_and_password_while_passwords_still_work():
    win = _window()
    win._on_sso_config(CFG)

    win._on_alt_signin()
    assert _screen(win) == dict(BEFORE, alt="Sign in with your company account instead")
    win._on_alt_signin()
    assert _screen(win)["button"] == "Sign in with your company account"


def test_with_passwords_off_there_is_no_way_back_to_the_password_form():
    win = _window()
    win._sso_use_password = True                     # chosen earlier, then passwords went off
    win._on_sso_config(dict(CFG, password_sign_in=False))

    assert _screen(win) == {"fields": False, "forgot": False, "button": "Sign in with your company account",
                            "alt": ""}


class _BrowserWorker:
    """LoginWorker stand-in: waiting for the browser until told otherwise."""
    def __init__(self, base, email, password, parent=None, sso_config=None):
        self.sso_config = sso_config
        self.cancelled = False
        self.succeeded = self.failed = type("S", (), {"connect": lambda *a: None})()

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def isRunning(self):
        return True


def test_while_the_browser_is_open_the_agent_can_cancel(monkeypatch):
    monkeypatch.setattr(main, "LoginWorker", _BrowserWorker)
    win = _window()
    win._on_sso_config(CFG)

    win._attempt_login()

    assert not win._signin_btn.isEnabled()
    assert _screen(win)["button"] == "Finish signing in in your browser…"
    assert _screen(win)["alt"] == "Cancel"
    assert win._login_worker.sso_config == CFG
    win._on_alt_signin()
    assert win._login_worker.cancelled
    # The worker reports the cancellation; the screen is ready again, without "Cancel".
    win._on_login_failed("Sign-in cancelled.")
    assert win._signin_btn.isEnabled()
    assert _screen(win)["alt"] == "Sign in with email and password instead"
    assert win._login_error.text() == "Sign-in cancelled."


def test_an_sso_sign_in_is_remembered_for_renewals_and_forgotten_at_sign_out():
    win = _window()
    win._start_control_connection = lambda: None
    win._login_worker = type("W", (), {"sso_session": SESSION})()

    win._on_login_succeeded("at", "rt", 3600, {"id": "u1", "email": "a@t.test"}, {}, "")

    assert main.session_auth_method() == "sso"
    assert win._settings.value("auth/method") == "sso"
    assert json.loads(win._settings.value("auth/sso_session")) == SESSION
    # The next start renews the same way. (Its tokens set aside first, so the new
    # window does not go and renew them against the stand-in SSO address.)
    main.set_session_auth("firebase")
    tokens = {k: win._settings.value(k) for k in ("auth/token", "auth/refresh_token")}
    for k in tokens:
        win._settings.remove(k)
    _window()
    assert main.session_auth_method() == "sso"
    for k, v in tokens.items():
        win._settings.setValue(k, v)

    win._logout()

    assert main.session_auth_method() == "firebase"
    assert win._settings.value("auth/method") is None and win._settings.value("auth/sso_session") is None


def test_an_email_and_password_sign_in_renews_through_the_backend_even_after_an_sso_one():
    win = _window()
    win._start_control_connection = lambda: None
    main.set_session_auth("sso", SESSION)
    win._settings.setValue("auth/method", "sso")
    win._login_worker = type("W", (), {"sso_session": {}})()

    win._on_login_succeeded("fb", "r", 3600, {"id": "u1", "email": "a@t.test"}, {}, "")

    assert main.session_auth_method() == "firebase"
    assert win._settings.value("auth/method") is None
    win._logout()


# ── The panel agents actually see (Focus) ─────────────────────────────────

def test_the_focus_panel_is_told_which_sign_in_to_draw():
    import focus_ui
    win = focus_ui.FocusWindow(view_factory=lambda: QWidget(), start=True)
    win._refresh_sso_config = lambda: None
    assert win._focus.snapshot()["login"]["sso"] is False
    assert win._focus.snapshot()["login"]["alt"] == ""

    win._on_sso_config(CFG)
    s = win._focus.snapshot()["login"]
    assert s["sso"] is True and s["alt"] == "Sign in with email and password instead"

    win._focus.bridge.call("altSignin", "{}")       # the page's link, through the real bridge
    s = win._focus.snapshot()["login"]
    assert s["sso"] is False and s["alt"] == "Sign in with your company account instead"


# ── Found in the independent review (25 Nov) ──────────────────────────────

@pytest.mark.parametrize("status,body,signs_out", [
    (400, {"error": "invalid_grant"}, True),
    (401, {"error": "invalid_client"}, True),
    (400, {"error": "invalid_request"}, False),
    (403, "<html>Blocked by the proxy</html>", False),
    (401, "<html>Unauthorized</html>", False),
])
def test_only_the_sso_servers_own_session_over_answer_signs_an_agent_out(monkeypatch, status, body, signs_out):
    class _R(_Resp):
        def json(self):
            if isinstance(self._body, str):
                raise ValueError("not json")
            return self._body
    monkeypatch.setattr(sso_sign_in, "_post", lambda url, **kw: _R(status, body))

    with pytest.raises(sso_sign_in.SsoError) as e:
        sso_sign_in.refresh(SESSION, "rt")
    assert isinstance(e.value, sso_sign_in.SsoRejected) is signs_out


def _sign_in_in_background(sso_server, stop):
    out = {}

    def run():
        try:
            sso_sign_in.sign_in(CFG, open_browser=lambda url: True, timeout=60, cancelled=stop)
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc
    t = threading.Thread(target=run, daemon=True)
    t.start()
    deadline = __import__("time").monotonic() + 5
    while __import__("time").monotonic() < deadline:       # until it is listening
        try:
            socket.create_connection(("127.0.0.1", sso_sign_in.REDIRECT_PORT), timeout=0.2).close()
            break
        except OSError:
            __import__("time").sleep(0.05)
    return t, out


def test_no_other_program_can_take_the_browsers_return_address(sso_server):
    stop = threading.Event()
    t, out = _sign_in_in_background(sso_server, stop)
    other = socket.socket()
    other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        with pytest.raises(OSError):
            other.bind(("127.0.0.1", sso_sign_in.REDIRECT_PORT))
    finally:
        other.close()
        stop.set()
        t.join(10)
    assert not t.is_alive()


def test_a_connection_that_never_speaks_cannot_hold_the_sign_in_open(sso_server):
    stop = threading.Event()
    t, out = _sign_in_in_background(sso_server, stop)
    silent = socket.create_connection(("127.0.0.1", sso_sign_in.REDIRECT_PORT), timeout=2)
    try:
        __import__("time").sleep(0.3)        # handle_request is now reading from it
        stop.set()                           # the agent presses Cancel
        t.join(9)
        assert not t.is_alive(), "Cancel did not stop the wait"
        assert isinstance(out.get("error"), sso_sign_in.SsoCancelled)
    finally:
        silent.close()


def test_a_renewal_at_start_up_is_kept_even_when_the_backend_is_down(monkeypatch):
    monkeypatch.setattr(main, "api_refresh", lambda base, rt: {"token": "new-at", "refresh_token": "new-rt",
                                                              "expires_in": 3600})

    def down(*a, **k):
        raise main.BackendError("Could not reach the server.")
    monkeypatch.setattr(main, "api_get_config", down)
    w = main.ValidateWorker("http://api.test", "old-at", "", "old-rt")
    got = []
    w.renewed.connect(lambda *a: got.append(("renewed",) + a))
    w.unreachable.connect(lambda m: got.append(("unreachable",)))

    w.run()

    assert got == [("renewed", "new-at", "new-rt", 3600), ("unreachable",)]


class _FakeValidate:
    """ValidateWorker stand-in: renews, then finds the backend down."""
    def __init__(self, *a, **k):
        from PyQt6.QtCore import QObject, pyqtSignal

        class S(QObject):
            renewed = pyqtSignal(str, str, int)
            valid = pyqtSignal(dict, str, dict, str, str, int)
            invalid = pyqtSignal()
            unreachable = pyqtSignal(str)
        self._s = S()
        self.renewed, self.valid = self._s.renewed, self._s.valid
        self.invalid, self.unreachable = self._s.invalid, self._s.unreachable

    def start(self):
        self.renewed.emit("new-at", "new-rt", 3600)
        self.unreachable.emit("down")

    def isRunning(self):
        return False


def test_the_window_keeps_a_start_up_renewal_when_the_backend_is_down(monkeypatch):
    monkeypatch.setattr(main, "ValidateWorker", _FakeValidate)
    win = _window()
    win._token, win._refresh_token = "old-at", "old-rt"
    win._retry_validate = lambda: None

    win._validate_stored_token()

    assert (win._token, win._refresh_token) == ("new-at", "new-rt")
    assert win._settings.value("auth/refresh_token") == "new-rt"
    win._logout()


def test_no_renewal_runs_beside_the_start_up_check(monkeypatch):
    made = []

    class _Refresh:
        def __init__(self, *a, **k):
            made.append(a)
            self.refreshed = self.failed = self.rejected = type("S", (), {"connect": lambda *a: None})()

        def start(self):
            pass
    monkeypatch.setattr(main, "RefreshWorker", _Refresh)
    win = _window()
    win._token, win._refresh_token, win._token_expiry, win._refresh_inflight = "at", "rt", 0.0, False
    win._validate_worker = type("V", (), {"isRunning": lambda self: True})()

    win._maybe_refresh_token()
    assert made == []                         # the start-up check is renewing right now

    win._validate_worker = type("V", (), {"isRunning": lambda self: False})()
    win._maybe_refresh_token()
    assert len(made) == 1
    win._token = win._refresh_token = ""


def test_quitting_while_the_browser_is_open_stops_the_wait_first(monkeypatch):
    calls = []

    class _Waiting:
        sso_config = CFG

        def isRunning(self):
            return True

        def cancel(self):
            calls.append("cancel")

        def wait(self, ms):
            calls.append(("wait", ms))
    monkeypatch.setattr(main.QApplication, "quit", staticmethod(lambda: calls.append("quit")))
    monkeypatch.setattr(main, "_end_pyaudio", lambda pa: None)
    win = _window()
    win._stop_control_connection = lambda: None
    win._login_worker = _Waiting()

    win._quit()

    assert calls[0] == "cancel" and calls[1][0] == "wait" and calls[-1] == "quit"


# ── The SSO server's certificate (26 Nov, the real server through Avast) ──

def test_sso_calls_also_trust_the_windows_certificate_store():
    # Avast re-signs every https certificate with a root it puts in the Windows store;
    # requests' own list alone failed the real SSO server from an office laptop.
    adapter = sso_sign_in._sso_http().get_adapter("https://login.example.test/")
    assert isinstance(adapter, sso_sign_in._SystemTrust)


def test_a_certificate_nobody_trusts_is_still_refused(tmp_path):
    import datetime
    import ssl
    from http.server import HTTPServer, BaseHTTPRequestHandler
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(__import__("ipaddress").ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    (tmp_path / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "k.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                        serialization.NoEncryption()))

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(tmp_path / "c.pem"), str(tmp_path / "k.pem"))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.handle_request, daemon=True).start()
    try:
        with pytest.raises(sso_sign_in.requests.exceptions.SSLError):
            sso_sign_in._get(f"https://127.0.0.1:{server.server_port}/", timeout=5)
    finally:
        server.server_close()
