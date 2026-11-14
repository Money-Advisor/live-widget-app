"""Each call's sound goes to the recording server as 16 kHz mono (DS1, Bilal 14 Nov 2026).

Why. On 13 Nov 14 of 20 SFM calls over 20 minutes were cut short. Munaza's widget.log
showed the backlog doubling every few seconds from the first minute of every call
until the 150 s resume deadline ended it: her line could not upload the sound as fast
as it was captured. The widget sent it raw, at the device's own format - her speaker
loopback is 2 channels at 48 kHz, 1.5 Mbit/s for that stream alone (~10 MB a minute a
call) - and the server then threw five sixths of it away: everything it uses is 16 kHz
mono. Speechmatics is fed `resample_to_16k_mono` (live-widget-server speechmatics.py),
and the stored recording is merged at RECORDING_OUTPUT_RATE (16000) with each side
made mono (merge_upload.merge_to_stereo). So nothing the server keeps or transcribes
ever had more than 16 kHz mono in it.

What. The SAME conversion, moved to this side of the network: the server's function,
line for line, run on the same chunks in the same order with its state carried from
chunk to chunk - so what Speechmatics receives is byte-for-byte what it received
before (the server's own step becomes a pass-through for 16 kHz mono), and the mic
side of the stored recording is too (`ratecv` with its state carried gives the same
bytes however the stream is chunked; measured for 8-48 kHz, mono and stereo). About
a sixth of the upload for a 48 kHz stereo device, a third for a 48 kHz mono mic.
Bilal, 14 Nov: "transcript quality is the priority ... only downsample to 16 kHz
mono per stream (mic and speaker kept separate) ... don't add compression".

One deliberate difference: a chunk of exact digital silence stays exact digital
silence. At 44.1 kHz (a common mic rate) `ratecv` carries the last real sound into
the first output sample of the next chunk (measured: one sample; none at 48 kHz),
so the first chunk of the widget's gap-fill would come out with one non-zero
sample - and the server reads an all-zero chunk as the widget's gap-fill (it marks
a figure said through a dropout, REF7700) and as a silent client (call tags,
EXACT_PEAK). The state still advances through the silence, so the sound after it
is exactly what the server would have made.

Never raises: it runs on the capture threads (QThread), and a capture thread that
stops loses the call. A stream it cannot convert - no `audioop` (removed from
Python 3.13), more than two channels, a rate at or under 16 kHz mono already - is
sent exactly as captured, as every stream was before, and the server converts it
as it always has. The server reads the format from each stream's `start`, so both
kinds of stream work against every server version.
"""
from __future__ import annotations

import threading
import warnings

try:
    with warnings.catch_warnings():
        # Deprecated since 3.11, removed in 3.13. The widget ships on 3.12.
        warnings.simplefilter("ignore", DeprecationWarning)
        import audioop
except ImportError:                  # pragma: no cover - Python 3.13+
    audioop = None

TARGET_RATE = 16000                  # what the server transcribes and stores
TARGET_CHANNELS = 1


def available() -> bool:
    """Can this build convert at all? (The self-test of a built exe asks.)"""
    return audioop is not None


def to_16k_mono(pcm: bytes, src_rate: int, src_channels: int, state):
    """16-bit PCM -> 16 kHz mono, carrying `state` across chunks.

    A copy of live-widget-server speechmatics.resample_to_16k_mono - it must stay
    one: tests/test_downsample.py holds the server's text and fails if they part."""
    if src_channels == 2:
        pcm = audioop.tomono(pcm, 2, 0.5, 0.5)
    if src_rate != TARGET_RATE:
        pcm, state = audioop.ratecv(pcm, 2, 1, src_rate, TARGET_RATE, state)
    elif state is None:
        state = ()
    return pcm, state


class StreamDownsampler:
    """One stream's conversion (mic or speaker), with its state. Fed only by that
    stream's capture thread; the lock is there so that stays true by construction."""

    def __init__(self, channels: int, sample_rate: int):
        self.in_channels = int(channels)
        self.in_rate = int(sample_rate)
        self.out_channels = TARGET_CHANNELS
        self.out_rate = TARGET_RATE
        self._frame = 2 * self.in_channels
        self._state = None
        self._rest = b""             # a part frame, held for the next chunk
        self._lock = threading.Lock()
        self._said = False
        self.bytes_in = 0
        self.bytes_out = 0

    def convert(self, pcm: bytes) -> bytes:
        """This chunk as 16 kHz mono. Never raises."""
        with self._lock:
            data = self._rest + pcm if self._rest else pcm
            whole = len(data) - (len(data) % self._frame)
            self._rest = data[whole:]
            data = data[:whole]
            if not data:
                return b""
            self.bytes_in += len(data)
            try:
                out, self._state = to_16k_mono(
                    data, self.in_rate, self.in_channels, self._state)
                if not data.strip(b"\x00"):
                    out = bytes(len(out))          # silence stays exact (see above)
            except Exception as exc:  # noqa: BLE001 - a capture thread must not die
                # Keep the channel on the clock: the same length of silence. Said
                # once a stream - a fault here would repeat on every chunk.
                frames = (len(data) // self._frame) * TARGET_RATE // max(1, self.in_rate)
                out = bytes(2 * frames)
                if not self._said:
                    self._said = True
                    print(f"[send] 16 kHz conversion failed ({type(exc).__name__}: {exc})"
                          f" - silence sent in its place")
            self.bytes_out += len(out)
            return out


def for_stream(channels: int, sample_rate: int) -> StreamDownsampler | None:
    """The converter for a stream in this captured format, or None to send it as
    captured (the server then converts it, as it did for every stream before)."""
    try:
        channels, sample_rate = int(channels), int(sample_rate)
    except (TypeError, ValueError):
        return None
    if audioop is None or channels not in (1, 2) or sample_rate <= 0:
        return None
    # Only where it makes the upload smaller. A Bluetooth headset's 8 kHz mono, or
    # 16 kHz mono already, would grow or stay the same.
    if sample_rate * channels <= TARGET_RATE * TARGET_CHANNELS:
        return None
    return StreamDownsampler(channels, sample_rate)
