"""9W1a (10 Dec 2026): widget.log says what the dialer sent, and what the widget did.

Bilal's 7 Dec lost calls could not be traced: nothing in widget.log said whether a
dialer start ever reached the widget, nor why it was not recorded. These lines are the
evidence for the silent-start fixes still to come - logging only, nothing behaves
differently.

Every window here runs on a throwaway settings file with dead local addresses: a bare
MainWindow reads the signed-in agent's real registry settings (see conftest)."""
import os
os.environ["QT_QPA_PLATFORM"] = "offscreen"  # headless Qt

import json
import tempfile
import time

import pytest
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication

import main

app = QApplication.instance() or QApplication([])


# -- throwaway settings, never the agent's ------------------------------------------------

@pytest.fixture
def win(monkeypatch):
    ini = os.path.join(tempfile.mkdtemp(prefix="dialerlog-"), "widget.ini")
    seed = QSettings(ini, QSettings.Format.IniFormat)
    seed.setValue("ws/url", "ws://127.0.0.1:9")
    seed.setValue("api/base_url", "http://127.0.0.1:9")
    seed.setValue("audio/mic_name", "Headset (Realtek)")
    seed.sync()
    monkeypatch.setattr(main, "QSettings",
                        lambda *a, **k: QSettings(ini, QSettings.Format.IniFormat))
    monkeypatch.setattr(main.QMessageBox, "warning", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(main.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    w = main.MainWindow()
    assert w._settings.format() == QSettings.Format.IniFormat and not w._token
    w._token = "tok"
    w._config = {}
    w._user = {"id": "u1", "email": "agent@x.test"}
    w._recording = False
    yield w
    w._stop_control_connection()


def _lines(capsys, tag):
    return [l for l in capsys.readouterr().out.splitlines() if l.startswith(tag)]


# -- the line itself ---------------------------------------------------------------------

def test_a_dialer_line_has_the_call_fields_and_never_the_customers_name():
    line = main.dialer_log_line({
        "type": "dialer_activate", "action": "start", "customer_reference": "441902",
        "customer_name": "Jane Example", "lead_id": "L-77", "campaign_id": "ADVICE",
        "department": "sfm", "call_direction": "outbound", "is_transfer": True})
    assert line.startswith("[dialer] ") and " got dialer_activate " in line
    for part in ("lead=L-77", "ref=441902", "campaign=ADVICE", "dept=sfm",
                 "direction=outbound", "transfer=True", "reason=-", "name=given"):
        assert part in line
    assert "Jane" not in line and "Example" not in line


def test_a_missing_name_and_missing_fields_are_said_plainly():
    line = main.dialer_log_line({"type": "dialer_stop", "reason": "conference_kick"})
    assert "got dialer_stop" in line and "reason=conference_kick" in line
    assert "lead=- ref=- campaign=- dept=- direction=- transfer=-" in line
    assert line.endswith("name=none")


def test_a_value_can_never_break_or_flood_the_log_line():
    line = main.dialer_log_line({"type": "dialer_activate",
                                 "customer_reference": "12\n34\r\n" + "9" * 100})
    assert "\n" not in line and "\r" not in line
    assert "ref=12 34 " + "9" * 34 + "..." in line


# -- the control connection --------------------------------------------------------------

class FakeWS:
    def __init__(self, replies, conn=None, stop_at_end=False):
        self.replies, self.sent, self.conn, self.stop_at_end = list(replies), [], conn, stop_at_end

    def settimeout(self, t):
        pass

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self):
        if not self.replies:
            if self.stop_at_end:
                self.conn._stop.set()        # the agent signs out: the socket closes
            raise ConnectionResetError("gone")
        r = self.replies.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r

    def close(self):
        pass


def _conn():
    return main.ControlConnection("ws://127.0.0.1:9", "cid", "u1", "agent@x.test")


def test_each_dialer_message_is_logged_as_it_arrives_and_still_handed_on(monkeypatch, capsys):
    c = _conn()
    got = []
    c.message.connect(got.append)
    start = {"type": "dialer_activate", "customer_reference": "441902", "lead_id": "L-1",
             "customer_name": "Jane Example"}
    ws = FakeWS([json.dumps({"status": "identified"}), json.dumps(start),
                 json.dumps({"type": "compliance_alert", "items": []}), "not json {"])
    monkeypatch.setattr(main._websocket, "create_connection", lambda *a, **k: ws)
    c._serve_once()
    out = capsys.readouterr().out
    assert "[control] " in out and "connected - the dialer can reach this widget" in out
    assert "got dialer_activate lead=L-1 ref=441902" in out
    assert "Jane" not in out
    assert out.count("[dialer] ") == 1                       # only dialer_* messages
    assert "a message that is not JSON was ignored" in out
    assert "connection lost (ConnectionResetError) - reconnecting" in out
    # Nothing else changed: identify sent as before, both messages handed on.
    assert ws.sent[0]["command"] == "identify"
    assert [m.get("type") for m in got] == ["dialer_activate", "compliance_alert"]


def test_signing_out_is_not_reported_as_a_lost_connection(monkeypatch, capsys):
    c = _conn()
    ws = FakeWS([json.dumps({"status": "identified"})], conn=c, stop_at_end=True)
    monkeypatch.setattr(main._websocket, "create_connection", lambda *a, **k: ws)
    c._serve_once()
    assert "connection lost" not in capsys.readouterr().out


def test_cannot_connect_is_said_once_then_every_hundred_tries(monkeypatch, capsys):
    c = _conn()
    c._BACKOFF_SECONDS = 0
    tries = {"n": 0}

    def refuse():
        tries["n"] += 1
        if tries["n"] >= 250:
            c._stop.set()
        raise ConnectionRefusedError("No connection could be made")
    monkeypatch.setattr(c, "_serve_once", refuse)
    c.run()
    lines = _lines(capsys, "[control] ")
    assert len(lines) == 3
    assert "cannot reach the recording server (ConnectionRefusedError: No connection " \
           "could be made) - the dialer cannot start calls on this widget" in lines[0]
    assert lines[1].endswith("still cannot reach the recording server (100 tries)")
    assert lines[2].endswith("still cannot reach the recording server (200 tries)")


def test_a_server_that_will_not_identify_the_widget_is_a_failed_try(monkeypatch, capsys):
    c = _conn()
    c._BACKOFF_SECONDS = 0
    made = {"n": 0}

    def connect(*a, **k):
        made["n"] += 1
        if made["n"] >= 3:
            c._stop.set()
        return FakeWS([json.dumps({"status": "rejected"})])
    monkeypatch.setattr(main._websocket, "create_connection", connect)
    c.run()
    lines = _lines(capsys, "[control] ")
    assert len(lines) == 1 and "the server answered rejected" in lines[0]
    # Two failed tries counted; the third came as the agent signed out, which is no failure.
    assert c._fails == 2


def test_connecting_again_says_how_many_tries_it_took_and_the_count_restarts(
        monkeypatch, capsys):
    c = _conn()
    c._fails = 7
    ws = FakeWS([json.dumps({"status": "identified"})], conn=c, stop_at_end=True)
    monkeypatch.setattr(main._websocket, "create_connection", lambda *a, **k: ws)
    c._serve_once()
    assert "connected - the dialer can reach this widget (after 7 failed tries)" in \
        capsys.readouterr().out
    assert c._fails == 0


# -- what the widget did with it -----------------------------------------------------------

def test_a_stop_says_whether_it_ended_a_call(win, monkeypatch, capsys):
    ended = []
    monkeypatch.setattr(win, "_stop_recording", lambda *a, **k: ended.append(1))
    win._handle_server_message({"type": "dialer_stop"})
    assert _lines(capsys, "[dialer] ")[-1].endswith("stop ignored - not recording")
    assert ended == []
    win._recording = True
    win._handle_server_message({"type": "dialer_stop"})
    assert _lines(capsys, "[dialer] ")[-1].endswith("stop -> ending the call")
    assert ended == [1]


def test_a_pause_and_a_resume_say_whether_there_was_a_call(win, capsys):
    win._handle_server_message({"type": "dialer_pause"})
    win._handle_server_message({"type": "dialer_resume"})
    lines = _lines(capsys, "[dialer] ")
    assert lines[-2].endswith("pause - not on a call, nothing to pause")
    assert lines[-1].endswith("resume - not on a call, nothing to resume")


def test_a_start_says_it_is_starting_the_recording(win, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(win, "_start_recording", lambda *a, **k: started.append(k))
    win._handle_server_message({"type": "dialer_activate", "customer_reference": "441902"})
    assert _lines(capsys, "[dialer] ")[-1].endswith("start -> starting the recording")
    assert started == [{"require_name": False}]


def test_a_start_while_the_last_call_connects_says_it_is_queued(win, capsys):
    win._starting = True
    msg = {"type": "dialer_activate", "customer_reference": "441903"}
    win._handle_server_message(msg)
    assert _lines(capsys, "[dialer] ")[-1].endswith(
        "start queued - the previous call is still connecting; this one follows it")
    assert win._queued_activate is msg


def test_a_repeated_start_for_the_same_call_says_so(win, monkeypatch, capsys):
    monkeypatch.setattr(win, "_start_recording", lambda *a, **k: None)
    win._recording = True
    win._call_dialer_meta, win._call_started_at = {"customer_reference": "441902"}, time.monotonic()
    win._handle_server_message({"type": "dialer_activate", "customer_reference": "441902"})
    assert _lines(capsys, "[dialer] ")[-1].endswith(
        "start ignored - the same call is already recording")


def test_a_start_with_no_microphone_chosen_says_it_was_not_recorded(win, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(win, "_start_recording", lambda *a, **k: started.append(1))
    monkeypatch.setattr(win, "_show_mic_gate", lambda *a, **k: None)
    win._settings.remove("audio/mic_name")
    win._handle_server_message({"type": "dialer_activate", "customer_reference": "441902"})
    assert _lines(capsys, "[dialer] ")[-1].endswith(
        "start NOT recorded - no microphone chosen yet (the setup screen is shown)")
    assert started == []


# -- why a start did not start ---------------------------------------------------------------

def test_not_signed_in_is_said(win, capsys):
    win._token = ""
    win._start_recording(require_name=False)
    assert _lines(capsys, "[start] ")[-1].endswith("not started - not signed in")


def test_no_audio_device_is_said(win, capsys):
    win._mic_devices, win._spk_devices = [], [{"name": "Speakers"}]
    win._start_recording(require_name=False)
    assert _lines(capsys, "[start] ")[-1].endswith("not started - no microphone device found")
    win._mic_devices, win._spk_devices = [{"name": "Mic"}], []
    win._start_recording(require_name=False)
    assert _lines(capsys, "[start] ")[-1].endswith("not started - no speaker device found")


def test_no_reference_is_said(win, capsys):
    win._mic_devices, win._spk_devices = [{"name": "Mic"}], [{"name": "Speakers"}]
    win._reference_edit.setText("")
    win._start_recording(require_name=False)
    assert _lines(capsys, "[start] ")[-1].endswith("not started - reference missing")
    win._config = {"hide_customer_fields": True}
    win._start_recording(require_name=False)
    assert _lines(capsys, "[start] ")[-1].endswith(
        "not started - no reference (customer fields are hidden for this team, so it "
        "must come from the dialer)")


def test_a_second_start_while_one_connects_is_said(win, capsys):
    win._mic_devices, win._spk_devices = [{"name": "Mic"}], [{"name": "Speakers"}]
    win._reference_edit.setText("441902")
    win._starting = True
    win._start_recording(require_name=False)
    assert _lines(capsys, "[start] ")[-1].endswith("not started - a call is already connecting")
