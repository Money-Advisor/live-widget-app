"""The widget sends each stream as 16 kHz mono, and nothing the server keeps changes.

Bilal, 14 Nov 2026: on 13 Nov most long SFM calls were cut because advisors' lines
could not upload the raw 48 kHz stereo sound (~1.5 Mbit/s a stream) as fast as it was
captured. The server only ever used 16 kHz mono of it - Speechmatics is fed
speechmatics.resample_to_16k_mono, the stored recording is merged at 16 kHz mono a
side - so the widget now runs that same conversion before sending (downsample.py).
His condition: "transcript quality is the priority ... it should change nothing for
the transcript". These tests pin exactly that: what goes on the wire, once the server
has run its own step on it, is byte-for-byte what the server made of the raw sound.
"""
import ast
import json
import os
import random
import struct
import time
import warnings
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import pytest

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    import audioop

import downsample
import main
from test_send_queue_streamer import SlowWS, binaries, frame, wait_for, make  # noqa: F401

CHUNK = 4096                       # main.CHUNK: what a capture thread reads at a time


def server_resample(pcm, src_rate, src_channels, state):
    """live-widget-server speechmatics.resample_to_16k_mono, frozen here as it was on
    14 Nov 2026 - the reference every byte below is compared with."""
    if src_channels == 2:
        pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
    if src_rate != 16000:
        pcm, state = audioop.ratecv(pcm, 2, 1, src_rate, 16000, state)
    elif state is None:
        state = ()
    return pcm, state


def speechlike(seconds, rate, channels, seed=1):
    """Sound with broadband content (a voiced tone, harmonics, noise) - nothing a
    16 kHz conversion could pass through untouched by accident."""
    rnd = random.Random(seed)
    n = int(seconds * rate)
    out = []
    for i in range(n):
        t = i / rate
        v = (6000 * ((t * 180) % 1.0 - 0.5) + 2500 * ((t * 3100) % 1.0 - 0.5)
             + rnd.randint(-900, 900))
        s = max(-32768, min(32767, int(v)))
        out.extend([s, max(-32768, min(32767, s // 2 + rnd.randint(-300, 300)))][:channels])
    return struct.pack(f"<{len(out)}h", *out)


def chunks(data, channels, frames=CHUNK):
    step = frames * 2 * channels
    return [data[i:i + step] for i in range(0, len(data), step)]


def through_server(pieces, rate, channels):
    """What Speechmatics received: the server's step over each chunk, state carried."""
    state, out = None, []
    for p in pieces:
        o, state = server_resample(p, rate, channels, state)
        out.append(o)
    return out


FORMATS = [(48000, 2), (44100, 2), (48000, 1), (44100, 1), (32000, 1), (16000, 2)]


# ── what Speechmatics hears ─────────────────────────────────────────────────
@pytest.mark.parametrize("rate,channels", FORMATS)
def test_what_reaches_speechmatics_is_byte_for_byte_what_it_was(rate, channels):
    """Before: raw chunks -> the server's step -> Speechmatics. Now: the widget's step
    -> the wire -> the server's step (a pass-through at 16 kHz mono) -> Speechmatics."""
    pieces = chunks(speechlike(3.0, rate, channels), channels)
    before = through_server(pieces, rate, channels)
    conv = downsample.for_stream(channels, rate)
    wire = [conv.convert(p) for p in pieces]
    after = through_server(wire, 16000, 1)
    assert b"".join(after) == b"".join(before)
    assert after == before                    # chunk for chunk, not just in total


def test_the_server_step_is_a_pass_through_for_what_the_widget_sends():
    conv = downsample.for_stream(2, 48000)
    sent = conv.convert(speechlike(1.0, 48000, 2))
    again, _ = server_resample(sent, 16000, 1, None)
    assert again == sent


def test_the_widget_copy_is_still_the_servers_function():
    """If the server's conversion ever changes, the widget's copy must change with it
    (or Speechmatics would hear two different things). Compared with the server
    checkout next to this repo, when there is one."""
    server = Path(__file__).resolve().parents[2] / "live-widget-server" / "speechmatics.py"
    if not server.is_file():
        pytest.skip("no live-widget-server checkout beside this repo")

    def body(src, name):
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef) and n.name == name)
        stmts = fn.body[1:] if isinstance(fn.body[0], ast.Expr) else fn.body   # no docstring
        return [ast.dump(s) for s in stmts]

    theirs = body(server.read_text(encoding="utf-8"), "resample_to_16k_mono")
    ours = body(Path(downsample.__file__).read_text(encoding="utf-8"), "to_16k_mono")
    assert ours == theirs


# ── the recording ───────────────────────────────────────────────────────────
def test_the_stored_recording_side_is_the_same_bytes_however_it_was_chunked():
    """The server's merge reads each WAV in its own block sizes and runs the same
    tomono + ratecv on it. Converted per capture chunk here, it must come out the
    same - the stored recording's sides do not change either."""
    raw = speechlike(4.0, 48000, 2)
    conv = downsample.for_stream(2, 48000)
    widget = b"".join(conv.convert(p) for p in chunks(raw, 2))
    merge_like = b"".join(through_server(chunks(raw, 2, frames=12288), 48000, 2))
    assert widget == merge_like


# ── silence ─────────────────────────────────────────────────────────────────
def gaps_after_each_chunk(rate, ch, n=12):
    """For k = 1..n: k real capture chunks (4096 frames, as the capture thread reads
    them), one chunk of the widget's gap-fill silence, then one more real chunk.
    Where the gap falls decides whether ratecv carries sound into it, so a sweep."""
    real = chunks(speechlike(5.0, rate, ch), ch)
    return [real[:k] + [bytes(CHUNK * 2 * ch), real[k]] for k in range(1, n + 1)]


def test_gap_fill_silence_stays_exact_digital_silence():
    """The server reads an all-zero chunk as the widget's gap-fill (a dropout under a
    figure, REF7700) and as a silent client (call tags). At 44.1 kHz - a common mic
    rate - ratecv carries the last real sound into the first sample of the silence on
    about a third of gaps (measured 14 of 39), and that one sample hides the whole
    chunk's silence from the server."""
    rate, ch = 44100, 2
    carried = 0
    for pieces in gaps_after_each_chunk(rate, ch):
        ref = through_server(pieces, rate, ch)
        carried += bool(ref[-2].strip(b"\x00"))
        conv = downsample.for_stream(ch, rate)
        got = [conv.convert(p) for p in pieces]
        assert got[:-2] == ref[:-2]
        assert len(got[-2]) == len(ref[-2]) and not got[-2].strip(b"\x00")
        assert got[-1] == ref[-1]             # the state ran on through the silence
    assert carried, "the sweep must include a gap the server's step would smear"


@pytest.mark.parametrize("rate", [44100, 48000])
def test_silence_differs_from_the_servers_only_in_the_one_carried_sample(rate):
    """The one deliberate difference from the server's own step, measured: at most
    the first sample of a gap (at 44.1 kHz); nothing at all at 48 kHz."""
    ch = 2
    for pieces in gaps_after_each_chunk(rate, ch):
        ref = b"".join(through_server(pieces, rate, ch))
        conv = downsample.for_stream(ch, rate)
        got = b"".join(conv.convert(p) for p in pieces)
        differ = sum(1 for i in range(0, len(ref), 2) if ref[i:i + 2] != got[i:i + 2])
        assert len(got) == len(ref) and differ <= (1 if rate == 44100 else 0)


# ── odd chunks ──────────────────────────────────────────────────────────────
def test_a_part_frame_is_carried_to_the_next_chunk():
    raw = speechlike(0.5, 48000, 2)
    whole = downsample.for_stream(2, 48000).convert(raw)
    conv = downsample.for_stream(2, 48000)
    cuts = [0, 3, 1001, 1002, 7777, len(raw)]
    parts = [conv.convert(raw[a:b]) for a, b in zip(cuts, cuts[1:])]
    assert b"".join(parts) == whole


# ── which streams convert ───────────────────────────────────────────────────
@pytest.mark.parametrize("channels,rate", [(1, 16000), (1, 8000), (2, 8000), (6, 48000),
                                           (8, 44100), (2, 0), (0, 48000), ("x", 48000)])
def test_a_stream_it_cannot_shrink_is_sent_as_captured(channels, rate):
    assert downsample.for_stream(channels, rate) is None


@pytest.mark.parametrize("channels,rate", [(2, 48000), (2, 44100), (1, 48000), (1, 44100),
                                           (2, 16000), (1, 22050)])
def test_a_stream_it_can_shrink_converts(channels, rate):
    conv = downsample.for_stream(channels, rate)
    assert conv is not None and (conv.out_channels, conv.out_rate) == (1, 16000)


def test_without_audioop_every_stream_is_sent_as_captured(monkeypatch):
    monkeypatch.setattr(downsample, "audioop", None)
    assert downsample.available() is False
    assert downsample.for_stream(2, 48000) is None


def test_a_conversion_fault_keeps_the_clock_and_says_so_once(monkeypatch, capsys):
    conv = downsample.for_stream(2, 48000)

    def broken(*a, **k):
        raise audioop.error("boom")
    monkeypatch.setattr(downsample.audioop, "ratecv", broken)
    a = conv.convert(speechlike(0.1, 48000, 2))
    b = conv.convert(speechlike(0.1, 48000, 2))
    assert a == bytes(len(a)) and len(a) == 2 * (4800 * 16000 // 48000)
    assert b == bytes(len(b))
    assert capsys.readouterr().out.count("16 kHz conversion failed") == 1


# ── the streamer ────────────────────────────────────────────────────────────
def starts(ws):
    return [d for k, d in ws.sent if k == "json" and d.get("command") == "start"]


def test_start_tells_the_server_the_format_it_will_receive(make):
    ws = SlowWS()
    st = make(ws)
    st.start_stream("speaker", 2, 48000)
    st.start_stream("mic", 1, 44100)
    assert wait_for(lambda: len(starts(ws)) == 2)
    got = {d["stream_type"]: (d["channels"], d["sample_rate"]) for d in starts(ws)}
    assert got == {"speaker": (1, 16000), "mic": (1, 16000)}
    assert st._stream_rates == {"speaker": 32000, "mic": 32000}


def test_start_keeps_the_captured_format_where_it_cannot_shrink(make):
    ws = SlowWS()
    st = make(ws)
    st.start_stream("mic", 1, 8000)
    st.send_audio("mic", b"\x01\x02" * 100)
    assert wait_for(lambda: len(binaries(ws)) == 1)
    assert [(d["channels"], d["sample_rate"]) for d in starts(ws)] == [(1, 8000)]
    assert binaries(ws) == [frame("mic", b"\x01\x02" * 100)]


def test_every_chunk_on_the_wire_is_the_converted_sound(make):
    ws = SlowWS()
    st = make(ws)
    st.start_stream("speaker", 2, 48000)
    pieces = chunks(speechlike(1.0, 48000, 2), 2)
    for p in pieces:
        st.send_audio("speaker", p)
    assert wait_for(lambda: len(binaries(ws)) == len(pieces))
    assert binaries(ws) == [frame("speaker", o) for o in through_server(pieces, 48000, 2)]


def test_a_mic_and_a_speaker_each_keep_their_own_conversion(make):
    ws = SlowWS()
    st = make(ws)
    st.start_stream("mic", 1, 48000)
    st.start_stream("speaker", 2, 44100)
    mic = chunks(speechlike(0.6, 48000, 1, seed=4), 1)
    spk = chunks(speechlike(0.6, 44100, 2, seed=5), 2)
    for m, s in zip(mic, spk):
        st.send_audio("mic", m)
        st.send_audio("speaker", s)
    n = 2 * min(len(mic), len(spk))
    assert wait_for(lambda: len(binaries(ws)) == n)
    want_m = through_server(mic[:n // 2], 48000, 1)
    want_s = through_server(spk[:n // 2], 44100, 2)
    want = [x for pair in zip(want_m, want_s) for x in
            (frame("mic", pair[0]), frame("speaker", pair[1]))]
    assert binaries(ws) == want


def test_paused_sound_never_reaches_the_conversion(make):
    """PCI pause: card details are dropped at capture, before they are converted."""
    ws = SlowWS()
    st = make(ws)
    st.start_stream("mic", 1, 48000)
    conv = st._downsamplers["mic"]
    st.send_audio("mic", speechlike(0.1, 48000, 1))
    seen = conv.bytes_in
    st.set_paused(True)
    st.send_audio("mic", speechlike(0.1, 48000, 1, seed=9))
    assert conv.bytes_in == seen
    st.set_paused(False)
    st.send_audio("mic", speechlike(0.1, 48000, 1, seed=10))
    assert wait_for(lambda: len(binaries(ws)) == 2)


def test_a_chunk_that_converts_to_nothing_is_not_sent(make):
    """The server writes a block of silence for an EMPTY audio frame - so an empty
    frame would put sound into the recording that never happened."""
    ws = SlowWS()
    st = make(ws)
    st.start_stream("speaker", 2, 48000)
    st.send_audio("speaker", b"\x01\x02\x03")          # under one frame: nothing yet
    st.send_audio("speaker", b"\x04" + speechlike(0.1, 48000, 2)[4:])
    assert wait_for(lambda: len(binaries(ws)) == 1)
    time.sleep(0.1)
    assert len(binaries(ws)) == 1 and len(binaries(ws)[0]) > len(frame("speaker", b""))


def test_a_chunk_spooled_on_a_dead_link_is_already_converted(make):
    ws = SlowWS(fail_after=0)
    st = make(ws)
    st.start_stream("mic", 1, 48000)
    pieces = chunks(speechlike(0.5, 48000, 1), 1)
    for p in pieces:
        st.send_audio("mic", p)
    assert wait_for(lambda: st._sendq.empty() and st._sendq.idle())
    assert st._degraded.is_set()
    spooled = []
    while True:
        p = st._spool_next()
        if p is None:
            break
        spooled.append(p)
    want = [frame("mic", o) for o in through_server(pieces, 48000, 1)]
    assert spooled[-len(pieces):] == want


def test_the_backlog_is_measured_in_the_format_on_the_wire(make):
    ws = SlowWS()
    ws.release.clear()                                  # nothing goes out
    st = make(ws)
    st.start_stream("speaker", 2, 48000)
    for p in chunks(speechlike(2.0, 48000, 2), 2):
        st.send_audio("speaker", p)
    secs = st._backlog_seconds()
    ws.release.set()
    assert 1.8 <= secs <= 2.1, f"2 s of sound read as {secs:.2f}s waiting"


def test_a_48k_stereo_call_sends_a_sixth_of_the_bytes(make):
    ws = SlowWS()
    st = make(ws)
    st.start_stream("speaker", 2, 48000)
    raw = speechlike(2.0, 48000, 2)
    for p in chunks(raw, 2):
        st.send_audio("speaker", p)
    assert wait_for(lambda: st._sendq.empty() and st._sendq.idle())
    sent = sum(len(b) for b in binaries(ws))
    assert 0.16 <= sent / len(raw) <= 0.17
