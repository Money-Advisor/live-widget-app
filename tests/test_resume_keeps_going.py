"""A slow line must cost a call its timing, never its recording (20-21 Nov 2026).

Ref 437311 (20 Nov): the widget's audio fell behind from the first seconds (2, 4, 8,
16, 33 s), the widget declared the link dead, the server accepted two resumes - "2
stream(s) still open" - and 150 s after the FIRST stall the widget gave up and dropped
the remaining 2 h 15 min: 1.5 of 138 minutes recorded. On 19 Nov the same path left
calls that had already ended open on the server (no session_end, connection never
closed): 1,611 widget connections and 337 calls open at 16:00, ~110 / ~30 normally.

These tests pin the four changes:
  1. the resume deadline counts from the last audio DELIVERED, not the first stall -
     and still gives up on a line that delivers nothing;
  2. giving up after the call ended tells the server and closes the connection, and so
     does a late resume after close();
  3. audio that never reached the server is kept on the PC, never deleted at close;
  4. the log and the screen no longer promise that nothing is lost.
"""
import os
import struct
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import json

import pytest

import main


class FakeWS:
    """A socket that records what it was sent; `fail` makes every send raise."""

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail
        self.closed = False

    def send_binary(self, data):
        if self.fail:
            raise OSError("socket dead")
        self.sent.append(data)

    def send(self, data):
        if self.fail:
            raise OSError("socket dead")
        self.sent.append(data)

    def close(self):
        self.closed = True

    def settimeout(self, _t):
        pass


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, secs):
        self.t += secs


def frame(stream_type: str, pcm: bytes) -> bytes:
    tb = stream_type.encode()
    return struct.pack("I", len(tb)) + tb + pcm


def commands(ws):
    return [json.loads(m)["command"] for m in ws.sent if isinstance(m, str)]


@pytest.fixture
def streamer(tmp_path, monkeypatch):
    """A streamer on a fake socket and a hand-moved clock, spooling into tmp_path. Its
    reconnect loop is the REAL one, run on the test's thread; each test supplies the
    resume attempt."""
    monkeypatch.setattr(main, "_spool_dir", lambda: tmp_path)
    st = main.AudioStreamer(
        "ws://test.invalid", "client-1", "sess-1", "agent-1",
        "Cust", "cust-1", "REF1", token="tok", register_for_dialer=False)
    st._ws = FakeWS()
    st._session_live.set()
    st._clock = Clock()
    st._RECONNECT_BACKOFF = (0,)          # no real waiting between attempts
    st.seen = []
    st.on_message = st.seen.append
    return st


def go_offline(st, frames=()):
    """The link drops; whatever is captured meanwhile goes to the spool. The reconnect
    thread is NOT started here - each test runs the loop itself."""
    st._degraded.set()
    for f in frames:
        st._spool_write(f)


def states(st):
    return [m.get("state") for m in st.seen if m.get("type") == "connection_status"]


# ── 1. the deadline counts from the last audio delivered ───────────────────────
def test_a_slow_line_that_keeps_delivering_never_hits_the_give_up_deadline(streamer):
    """437311's shape: every resume is accepted and moves SOME audio before the line
    stalls again. Twenty minutes of that must end in a complete recording, not in
    giving up 150 s after the first stall."""
    st = streamer
    backlog = [frame("mic", bytes([i]) * 8) for i in range(20)]
    go_offline(st, backlog)
    delivered = []

    class TwoThenStall(FakeWS):
        def send_binary(self, data):
            if len(self.sent) >= 2:
                raise TimeoutError("timed out")        # what Ahsan's log shows
            st._clock.advance(10)                       # a slow send
            self.sent.append(data)
            delivered.append(data)

    attempts = {"n": 0}

    def resume_once():
        attempts["n"] += 1
        st._clock.advance(100)                          # reconnect + handshake, slowly
        st._ws = TwoThenStall()
        return st._drain_spool()

    st._reconnect_once = resume_once
    st._reconnect_loop()

    assert attempts["n"] >= 10, "the line needed many resumes"
    assert not st._gave_up.is_set(), \
        "a line that keeps delivering must never be given up on"
    assert delivered == backlog, "every buffered frame arrives, in order"
    assert "failed" not in states(st) and "resumed" in states(st)


def test_a_line_that_delivers_nothing_still_gives_up_after_the_deadline(streamer, tmp_path):
    """The opposite: if no audio reaches the server for the whole deadline, the server
    finalizes the call within its grace window, so the widget must stop - and keep
    what it captured."""
    st = streamer
    go_offline(st, [frame("mic", b"before-the-drop")])

    def nothing_gets_through():
        st._clock.advance(60)
        return False

    st._reconnect_once = nothing_gets_through
    st._reconnect_loop()

    assert st._gave_up.is_set()
    assert not st._degraded.is_set()
    assert "failed" in states(st)
    assert list(tmp_path.glob("sess-1.spool")), "captured audio is kept on the PC"


# ── 2. the call is closed down properly ─────────────────────────────────────────
def test_giving_up_after_the_call_ended_tells_the_server_and_closes_the_connection(
        streamer, tmp_path):
    """19 Nov: a call that ended while offline, then gave up, sent no session_end and
    left its last connection open - the server kept the call open for hours."""
    st = streamer
    st.start_stream("mic", 1, 16000)
    st.start_stream("speaker", 1, 16000)
    st._ws.sent.clear()
    go_offline(st, [frame("mic", b"undelivered")])
    st.end_session()                     # the agent hangs up while offline...
    st.close()                           # ...and the window closes the call
    assert st._close_requested.is_set() and st._final_stop.is_set()

    def nothing_gets_through():
        st._clock.advance(200)
        return False

    st._reconnect_once = nothing_gets_through
    ws = st._ws
    st._reconnect_loop()

    assert commands(ws) == ["stop", "stop", "session_end"], \
        "the server must be told the call is over"
    assert ws.closed, "and the connection closed, not left open on the server"
    assert st._closing.is_set()
    assert list(tmp_path.glob("sess-1.spool")), "the undelivered audio is still kept"


def test_giving_up_mid_call_leaves_the_end_of_the_call_to_the_normal_path(streamer):
    """The opposite: the call is still going. Giving up must not end it on the server
    or close the connection - the agent's own hang-up does that, as before."""
    st = streamer
    st.start_stream("mic", 1, 16000)
    st._ws.sent.clear()
    go_offline(st)

    def nothing_gets_through():
        st._clock.advance(200)
        return False

    st._reconnect_once = nothing_gets_through
    ws = st._ws
    st._reconnect_loop()

    assert st._gave_up.is_set()
    assert "session_end" not in commands(ws)
    assert not ws.closed and not st._closing.is_set()


def test_a_late_resume_after_close_closes_the_connection_it_opened(streamer):
    """close() ran while offline and could not close then. When the resume finally
    delivers everything, it must close the connection it opened, or that connection
    stays open on the server until the widget quits."""
    st = streamer
    st.start_stream("mic", 1, 16000)
    go_offline(st, [frame("mic", b"late")])
    st.end_session()
    st.close()
    new_ws = FakeWS()

    def resumes():
        st._ws = new_ws
        return st._drain_spool()

    st._reconnect_once = resumes
    st._reconnect_loop()

    assert new_ws.sent[0] == frame("mic", b"late")
    assert commands(new_ws) == ["stop", "session_end"]
    assert new_ws.closed, "the resumed connection is closed once the call is told off"


def test_a_resume_mid_call_keeps_the_connection_open(streamer):
    """The opposite: the call is still live, so the resumed connection carries on."""
    st = streamer
    go_offline(st, [frame("mic", b"buffered")])
    new_ws = FakeWS()

    def resumes():
        st._ws = new_ws
        return st._drain_spool()

    st._reconnect_once = resumes
    st._reconnect_loop()

    assert not new_ws.closed and not st._closing.is_set()
    st.send_audio("mic", b"live")
    assert new_ws.sent == [frame("mic", b"buffered"), frame("mic", b"live")]


# ── 3. undelivered audio is kept ────────────────────────────────────────────────
def test_closing_a_call_we_gave_up_on_keeps_its_undelivered_audio_on_the_pc(
        streamer, tmp_path):
    """437311 gave up mid-call; when the call closed, its spool - the only copy of
    the audio the server never got - was deleted as if it had been delivered."""
    st = streamer
    go_offline(st, [frame("mic", b"never-delivered")])

    def nothing_gets_through():
        st._clock.advance(200)
        return False

    st._reconnect_once = nothing_gets_through
    st._reconnect_loop()
    st.end_session()
    st.close()                                   # the call ends normally afterwards

    spools = list(tmp_path.glob("sess-1.spool"))
    assert spools, "audio that never reached the server must not be deleted"
    with open(spools[0], "rb") as fh:
        (n,) = struct.unpack("<I", fh.read(4))
        assert fh.read(n) == frame("mic", b"never-delivered")


# ── 4. honest wording ───────────────────────────────────────────────────────────
def test_the_backlog_is_not_called_caught_up_while_the_audio_is_only_on_disk(
        streamer, capsys):
    """While offline the send queue empties into the local spool, not the server.
    Ahsan's log said "caught up ... nothing was lost" seconds before losing the call."""
    st = streamer
    st._backlog_seconds = lambda: 0.0
    st._backlog_next_report = 8.0                # a backlog was reported earlier
    st._backlog_episode_peak = 5.0
    st._degraded.set()
    st._watch_backlog()
    assert "caught up" not in capsys.readouterr().out


def test_the_backlog_is_called_caught_up_once_it_really_reached_the_server(
        streamer, capsys):
    """The opposite: online, an emptied queue did reach the server."""
    st = streamer
    st._backlog_seconds = lambda: 0.0
    st._backlog_next_report = 8.0
    st._backlog_episode_peak = 5.0
    st._watch_backlog()
    out = capsys.readouterr().out
    assert "[send] caught up - the backlog peaked at 5.0s" in out
    assert "nothing was lost" not in out


def test_giving_up_says_the_rest_of_the_call_is_not_recorded(streamer, capsys):
    """It used to say only that the audio so far was "kept"."""
    st = streamer
    go_offline(st, [frame("mic", b"x")])

    def nothing_gets_through():
        st._clock.advance(200)
        return False

    st._reconnect_once = nothing_gets_through
    st._reconnect_loop()
    out = capsys.readouterr().out
    assert "NOT being recorded" in out
    assert str(st._spool_path) in out


def test_the_panel_no_longer_says_saved_locally_when_the_call_is_not_recorded():
    """The docked panel (focus/app.js) shows the same state as the classic chip."""
    src = (Path(main.__file__).parent / "focus" / "app.js").read_text(encoding="utf-8")
    assert "Not recording \\u2014 connection lost" in src
    assert "Saved locally" not in src
