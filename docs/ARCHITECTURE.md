# Architecture — Desktop Widget

> **Spark Flow** · `live-widget-app` · Owner: Faseeh Iqbal · Last reviewed: 2026-08-27
> System-wide architecture: [live-widget-api/docs/ARCHITECTURE.md](https://github.com/Money-Advisor/live-widget-api/blob/main/docs/ARCHITECTURE.md)

## Stack

| | |
| --- | --- |
| Language | Python 3.12 |
| UI | The panel: a web page (`focus/`) in Qt WebEngine over PyQt6 (2.9.59+); the old PyQt6 screen is the fallback |
| Audio | `pyaudiowpatch` — a PyAudio fork with WASAPI loopback support |
| Networking | `websocket-client` for audio, `requests` for REST |
| Packaging | PyInstaller (folder build) then Inno Setup |
| Storage | `QSettings` — the Windows registry, `HKCU\Software\Spark Flow\Widget` |

Windows only. WASAPI loopback is how the customer's side of a call is captured, and
`pyaudiowpatch` is the only practical way to reach it from Python.

The widget's logic lives in one file, `main.py`. Since 2.9.59 the screen is
`focus_main.py` + `focus_ui.py` + the page in `focus/` (see "The panel" below);
`main.py` itself is unchanged by that. The one-file choice is unusual and
deliberate: it is packaged as a single binary, there is no import graph to reason
about at runtime, and a PyInstaller build with one module has one fewer thing to go
wrong. It has held up, but see [HANDOVER.md](HANDOVER.md) for the argument on both
sides.

## The panel (2.9.59)

Since 2.9.59 the widget's screen is one 360px panel docked to the screen edge,
replacing the old four columns. It is a web page (`focus/`: `index.html`,
`app.js`, `model.js`, `app.css`, local fonts) drawn by **Qt WebEngine** inside
the same window, and `focus_main.py` is the entry point.

The page is only a screen. `FocusWindow` (`focus_ui.py`) **is** the old
`MainWindow`, unchanged: every worker, the recording, the dialer connection,
sign-in, tray and auto-update run exactly as before, and the old panels are
still built and fed every message, just hidden. The page talks to Python over
`QWebChannel`, and every button ends in the same `MainWindow` method the old
button called - the page has no recording, sign-in or network code of its own.
Only window placement is overridden (docked full height; 360px, 720 with the
I&E pinned, 64 folded).

- **It falls back by itself.** If WebEngine is missing, the page fails to load,
  or it is not ready within 10s, the old screen shows instead (tray message;
  recording is not affected).
- **Nothing flashes on opening.** The window stays transparent until the page
  has drawn, then appears already docked.
- **Minimise and tray** (2.9.62, 26 Oct). Between calls and on the summary the
  header has Settings, **"-"** (fold to the 64px bar, as the fold button does on
  a call) and **"x"** (hide to the tray; the next call brings it back by itself,
  in the shape it was left). Folded stays folded when a call starts and when it
  ends: the bar shows "Ready" and the shift's calls, a spinner while connecting,
  the call's timer and counts on a call, then the length, the score (tap: the
  summary) and **Done** (ready for the next call). A new correction card still
  slides out for 8 seconds; a safety card, the first-run microphone choice and
  signing in always open the panel. Only the page changed - the window takes
  whatever width the page asks for in any phase.
- **A coached call keeps the panel open** (2.9.64, Faseeh 30 Oct). On a call whose
  live AI is on (`_live_pipeline`, known once the call has connected), the panel
  opens when the call connects - from the bar too - and its fold button is greyed
  out ("Stays open during coached calls"); when the call ends the agent's own
  fold comes back. Python refuses it too, whatever is sent: the page's fold
  (`layout` strip), its "x", Windows' minimise (taskbar, Win+M: the classic widget
  hides to the tray then, this brings it straight back) and Alt+F4
  (`FocusWindow.keep_open`, `changeEvent`, `closeEvent`). Quit from the tray still
  works - it stops the call first. A call with live AI off, a call still
  connecting, and every moment between calls are as before. The panel was already
  kept above other windows while signed in.
- **"Which department was this call for?"** (2.9.65, OUTSTANDING MD2 - Bilal and
  Faseeh, 3 Nov). On the summary of a call of **30 seconds or more**
  (`DEPT_QUESTION_MIN_SECONDS`, the call's own recorded seconds), for an agent who
  works for **two or more** departments that file calls by department. The choices
  are `department_choices(/api/me)`: the main department and the others whose
  `file_by_code` is on, the main one first - nothing at all while the main one is
  off, which is the backend's own rule for the answer. They are loaded off the UI
  thread when the call connects (`DepartmentChoicesWorker`), so the question is
  there the moment it ends; the call's row is the server's `db_session_id` from
  `session_started`. Tapping a department sends it (`DepartmentAnswerWorker`,
  `POST /api/widget/calls/{id}/department`); the answer files the call over the
  dialer's code, and "Change" sends another. Until it is answered the panel stays
  open exactly as on a coached call (`keep_open`), comes back on screen for it if
  it was in the tray, and **Ready for the next call** is greyed out (Python
  refuses it too). **Recording never waits on it:** a new call starting - the
  dialer's or a manual one - drops the question, and that call is filed as without
  it: by the dialer's code, else "not confirmed" for a manager; so does a sign-out
  or quit. A save that fails says why and frees
  the agent at once; a manager's move by hand stands ("Already filed by your
  manager"). Not asked: a call under 30 seconds, an agent of one department, a
  server too old to send the row, departments that would not load, the classic
  fallback screen. (`FocusWindow._start_dept_call`, `_ask_department`,
  `dept_question`, `answer_department`; the page's `deptHtml`.) A call's end
  reaches the page as one state now (`FocusController._held` while the classic
  code fills the summary and then shows it), so the coached call's lock runs
  straight into the question's.
- **"x" is locked during a call** (19 Oct): greyed out from the moment a call
  starts connecting until it stops (not on the bar at all then), and refused in
  Python whatever the page sends; the old screen's "-" is locked the same way.
- **A popup says why** (2.9.60, 20 Oct): an I&E clarification popup (a card
  with a `title`) shows the server's `why` ("Two figures, not settled: £1,000
  or £1,500") and, under "Customer said", the words that opened it (`quote`,
  cut at 220 characters). Either is left out when the server sends none, and
  no other card changes (`popup-said` in the harness).
- **Continuing case** (2.9.61, 25 Oct; the server's case continuity, off by
  default and not deployed): when a call continues an earlier call of the same
  customer, the server adds fields to the messages it already sends, and the
  page draws them. To the advisor it is a **call**, not a recording.
  - A banner above the checklist (`compliance_alert` `case`, `model.caseBanner`):
    "Continuing case <reference> · Call 2", the last call (when, advisor, dropped
    or reached Solutions), "n done on earlier calls", "Pick up at <stage>" and
    "Confirm DPA first - it is asked again on every call." Once the advisor moves
    past the first stage it shrinks to one line. If this call's customer name
    does not match the case's, an amber "Check the reference" banner sits above it.
  - A small chain-link chip on a checklist row or part done earlier ("Call 1",
    with "Done on Call 1 · advisor · date" on hover; `carried_from`), and on an
    I&E figure given earlier.
  - A card carried from an earlier call (`carried` on the card) keeps its own
    wording and adds "Carried over from Call 1 · advisor · date" - with
    "· held for Solutions" for a held one - and a chip in the queue. An I&E popup
    left open by an earlier call says "Left open on Call 1 ...", a CAT mismatch
    "CAT figure from ...".
  An older widget ignores the new fields; with case continuity off they are never
  sent and the page is exactly as before (`case-*` scenarios in the harness).
- **"We can't hear the client"** (2.9.67; TG1, Bilal 4-5 Nov): the recording
  server sends `{"type": "silent_side", "side": "customer"|null, "window_seconds":
  180}` once the client's side has been exact silence for 3 minutes while the
  advisor talks, and `side: null` when sound is back or a hold begins. `focus_ui.py`
  forwards it only while recording and keeps the newest for a reloaded page;
  `model.js` keeps `silent`. The panel shows an amber banner at the top of the live
  body ("We can't hear the client - no sound from their side for 3 minutes. Check
  your headset and connection."), the foot says "No sound from the client", and the
  folded bar gets an amber "Client" button that opens the panel - none of them while
  paused for a card payment (nothing is recorded then). Only the client's side is
  drawn. A server that never sends it leaves the panel exactly as 2.9.66
  (`live-silent-*` scenarios; every other screen is checked to have none of it).
- **CAT flags** (2.9.66; Bilal's CAT requirement §8, 3 Nov, and the mockup
  approved 4 Nov): what CAT raises gets a section of its own, never mixed in with
  the I&E cards. The server adds `cat_section: {items, done}` to the full
  `compliance_alert` state; each item is one card it has worded (`kind` ask, check,
  unsure or waiting; `pill`, `title`, `section`, `text`; and when it has them the
  reason, what was sent, CAT's rejection, payments, the customer's words, the
  candidates, a status and a listening line). The page draws it and decides nothing
  about what it says.
  - A full-width **CAT flags** bar on top of the dock - Checklist and I&E keep
    their size - with a summary ("2 to ask · 1 to check", "3 to act on", "1 waiting
    for CAT", "Nothing to act on") and a red count of what is to ask, check or
    confirm. Waiting for CAT is never counted.
  - Tapping it opens a sheet like the others: "Check your action", "To ask", "Not
    sure which one", "Waiting for CAT", in that order, each with its count; an
    answer CAT turned down comes first in its group. Then "Done on this call · N",
    which opens to the list, and a line saying the widget cannot check that a
    document arrived.
  - A flag this call has not shown before (id + occurrence: the occurrence goes up
    when it comes back) **pops** just above the bar for 6 seconds, with "Open CAT
    flags" and "Move it now", then drops into the bar and the count bumps. It is not
    counted until it lands. Several at once are one pop listing each with its
    section; more arriving while one is up start it again with all of them; one that
    goes leaves it, and an empty pop closes. Waiting-for-CAT items never pop. No pop
    with the CAT sheet open (they appear there marked "New"), while paused, with
    live AI off or folded to the strip - they wait in the count. Opening any sheet
    takes the pop away; a new call clears everything.
  - The server keeps sending today's CAT cards in `trigger_actions` for older
    widgets, marked `in_cat_section`. Beside a `cat_section` the page does not draw
    them as corrections, nor count them on the strip, the state line or the queue;
    without one they are drawn as before.
  - No `cat_section` (an older server, or CAT flags off): the panel is 2.9.65's,
    pixel for pixel - every earlier harness screen was compared. The strip, the
    peek, the summary and the classic screen do not change. (`model.catView`,
    `catPop`, `announceCat`; the page's `catBar`, `catSheet`, `catPopHtml`;
    `cat-*` scenarios in the harness.)
- **Why lines (CR3, Bilal 14 Dec 2026).** New fields only, drawn only when the server
  sends them (its `WHY_LINES_DEPARTMENTS`): a card's `why_line` + `heard` ({at, who,
  words}) as a "Why this card" box; on Drafters (`counts_checks: true`) a check card's
  `why_line` + `heard` as a red "Check" card with "Showing because", the server's
  `reopened` rows as amber "Re-opened" cards (`model.attention` puts them after the
  corrections and keeps them out of the check cards and "Say next"), both counted in
  "N things to put right" and on the strip (`model.fixCount(items, countsChecks)`); the
  checklist sheet's rows say why they ticked / are showing / re-opened; the summary shows a
  miss's why from `session_summary`'s `check_info` (`FocusController._add_summary_whys`,
  whichever of the card and the message arrives first). Without the fields: every earlier
  harness screen compared with main, pixel for pixel. (`cr3-*` scenarios; `focus/tests/cr3.test.cjs`.)
- The page's rules (card order, auto-clear, safety card) are tested in
  `focus/tests/` (node); every screen state is rendered and checked in Edge by
  `focus_dev/check_harness.py`; `focus_dev/qt_e2e.py` drives the real window.

## Threading model

**Qt only. No asyncio anywhere, and no `await`.** This is a hard constraint, and the
mirror image of the recording server, which is asyncio-only.

```
main thread (Qt event loop)
├── every widget, every paint, every UI state change
├── ControlConnection      (QThread)  persistent socket to the recording server;
│                                     logs connect / lost / can't reach and each
│                                     dialer_* message as it arrives (9W1a)
├── AudioStreamer          (threads)  per call: ws-receiver, and ws-sender, the ONE
│                                     thread that sends a live call's frames (GF1)
├── RecordingThread        (QThread)  one per device: reads the sound, queues it
├── LoginWorker            (QThread)  POST /auth/login-widget
├── RefreshWorker          (QThread)  token renewal
├── ValidateWorker         (QThread)  token check on launch
├── StartCallWorker        (QThread)  so pressing Start is instant
├── ConfigRefreshWorker    (QThread)  GET /api/widget/config
├── ForgotPasswordWorker   (QThread)
└── UpdateCheckWorker      (QThread)  GET /api/version, download, install
```

**Every UI update from a worker goes through a `pyqtSignal` or
`QTimer.singleShot(0, ...)`.** Touching a widget directly from a worker thread
crashes the process rather than raising an exception, and the crash appears far from
the cause. `_receiver_loop` reads from the socket on a worker and hands each message
to `_handle_server_message` on the main thread through exactly that route.

`StartCallWorker` exists purely so that pressing Start does not block the UI while
devices are opened. On some machines that takes a noticeable moment, and a frozen
window at the start of a call looks like a broken application.

## Audio capture

Two streams per call.

| Stream | Source | Notes |
| --- | --- | --- |
| `mic` | The selected input device | Recorded **raw** — no noise suppression |
| `speaker` | A WASAPI **loopback** of the selected output device | This is the customer's side |

`CHUNK = 4096` frames, 16-bit PCM (`paInt16`). The chunk size is part of the
protocol contract with the recording server and must not be changed on one side.

**Krisp's virtual microphone is excluded** (`_EXCLUDED_MIC_SUBSTRINGS = ("krisp",)`).
Suppression mangles fast speech, and compliance review needs to hear what was
actually said, so the widget records the physical device instead. This was verified
against a purpose-built probe.

**Device selection is remembered and matched tolerantly.** Names are normalised
before comparison, which is what makes a device survive Windows renaming it
slightly — including an AirPods entry whose name contained a curly apostrophe. There
is a rescan poll for hot-plugged devices, a format probe for loopback streams, and a
first-run gate so an agent cannot start recording before choosing a microphone.

**The customer channel is only as good as the selected speaker device.** If it is
not the device the call actually plays through — a swapped headset leaves the old
name selected — the widget records an idle output and channel 2 comes out silent.
That is the single most common audio fault reported from the field.

### The capture never waits on the network (2.9.68, GF1, Nov 2026)

**Windows holds only about 0.175 s of captured sound for the widget** (measured 5 Nov
2026 on a mic and a speaker loopback opened with the widget's own settings - two
chunks and a little, whatever the stall). A capture thread that is not back reading
within that time loses the rest for good.

Until GF1 the capture threads sent each chunk to the server themselves, so a slow
network did exactly that: the send took longer than 0.175 s, Windows threw the sound
away, and the gap-fill (below) pasted exact silence, logging `device stopped
producing` on a working headset. On 4 Nov 2026 SFM agents lost up to the whole of a
client's side for minutes at a time, several agents in the same windows. Reproduced on
a real mic and loopback against the real recording server through a slowed link: 43%
of the mic and 42% of the speaker became silence; with GF1, 0%.

Now a live call has **one ordered send queue** (`send_queue.py`) and **one sender
thread** (`ws-sender`, started by `connect()`):

- `send_audio` only queues a chunk - it never touches the network - so a slow link
  delays the recording and never shortens it.
- Order on the wire is exactly the order of capture. `start`, `stop`,
  `session_end` and the 15-second `close()` go through the same queue, so they wait
  behind the audio: the server closes a stream's WAV on `stop`, and audio overtaken by
  it would be thrown away. Stopping a call never waits on the network either.
- **PCI pause is decided when the sound is captured**, not when it is sent: audio said
  before the pause still goes; audio captured during it never enters the queue.
- Past 16 MB (about a minute of a call) the backlog moves to
  `<spool>/<session>.queue.spool` and comes back in order; the 7-day spool purge covers
  the file. If the disk refuses a write the frame stays in memory.
- When 2 s of audio is waiting the log says `[send] the connection to the server is
  slow: Ns of audio waiting …` (again at each doubling) and `[send] caught up …` after;
  the server is told with a `link_status` frame sent ahead of the backlog (older
  servers ignore it).
- If the link dies the existing buffering and resume take over (below), unchanged. A
  quit mid-call waits up to 5 s for the queued end of the call to go out.

A streamer that never connected (the unit tests) still sends synchronously, as before.

### Each stream is sent as 16 kHz mono (2.9.69, DS1, Bilal 14 Nov 2026)

**On 13 Nov 2026 14 of 20 SFM calls over 20 minutes were cut short.** The recording
server's log showed widget after widget reporting its audio further and further behind
(2 s, 4, 8 … 514 s), then the connection dropping and the 150 s resume deadline ending
the call; Munaza's `widget.log` showed the backlog doubling from the first minute of
every call. Her line could not upload the sound as fast as it was captured: the widget
sent it raw, in the device's own format - a 48 kHz stereo speaker loopback is 1.5 Mbit/s
for that stream alone, about 10 MB a minute a call.

The server only ever used 16 kHz mono of it. Speechmatics is fed
`resample_to_16k_mono` (server `speechmatics.py`), and the stored recording is merged
at `RECORDING_OUTPUT_RATE` (16000) with each side made mono. So `downsample.py` runs
**the server's own function, on the same chunks, with its state carried** - in
`AudioStreamer.send_audio`, after the PCI pause check and before the send queue - and
`start_stream` tells the server `channels: 1, sample_rate: 16000`. The server's step
then passes it straight through.

- **What Speechmatics hears and what is stored do not change.** Measured on 4 real
  calls x 2 mic rates through the real server code: Speechmatics input 0 of 75,001,600
  samples different; the merged recording identical; call-tag silent seconds 0 of 4,684
  different (4 seconds on the edge of "talking" moved, now measured exactly as the
  transcriber measures it). `tests/test_downsample.py` compares the widget's copy with
  the server checkout's function and fails if they part.
- **The one deliberate difference:** a chunk of exact digital silence (the gap-fill)
  stays exact silence. At 44.1 kHz `ratecv` carries the last real sound into the first
  sample of the next chunk on about a third of gaps, and the server reads an all-zero
  chunk as gap-fill (dropout marks) and as a silent client (call tags).
- **Upload:** a 48 kHz stereo stream a sixth, a 48 kHz mono mic a third, 44.1 kHz mono
  0.36. On a link slowed to 0.8 Mbit/s with the real mic and loopback: 2.9.68 fell 39 s
  behind in one minute (the field's doubling, exactly) and its call closed 130 s late;
  2.9.69 never passed 0.3 s and closed on time.
- **Sent as captured, as before:** a stream already at or under 16 kHz mono (a
  Bluetooth headset's 8 kHz would grow), more than two channels, or no `audioop` in the
  build (it leaves Python in 3.13; the self-test prints `send_16k=` and fails without
  it). The server reads each stream's format from its `start`, so either kind works
  with every server version.
- `widget.log` says it once a stream: `[audio] speaker: captured 2ch @ 48000 Hz, sent as
  1ch @ 16000 Hz`. The backlog (`[send] … Ns of audio waiting`) is measured in the
  format on the wire.

**The gap-fill keeps each channel on the wall clock.** When a device has produced
nothing for longer than a chunk plus 0.25 s, silence is inserted so the two WAVs stay
the same length (the merge lines them up at sample 0). It now says whose gap it was:
`device stopped producing` when the device went quiet while the loop ran on time; `the
widget was held up Ns (busy PC) … the device is fine` when the capture thread itself
came round late (`HELD_UP_S`, 0.15 s) - with the send off this thread, only a PC too
busy to run it can do that.

## The WebSocket protocol

Shared with the recording server. **Do not change one side alone.** Full reference:
[live-widget-server/docs/ARCHITECTURE.md](https://github.com/Money-Advisor/live-widget-server/blob/main/docs/ARCHITECTURE.md#the-websocket-protocol-port-8765).

### Two kinds of connection

| Connection | Lives | Purpose |
| --- | --- | --- |
| **Control** (`ControlConnection`) | The whole time the widget runs | Registers the agent so the dialer can pop an idle widget. Reports the widget's build. |
| **Call** (`AudioStreamer`) | One per call | Audio frames, live alerts, the post-call summary |

The per-call streamer connects with `register_for_dialer=False`, because the control
connection already owns that registration. Two registrations for the same agent
would make the dialer's target ambiguous.

### Handshake, in order

```
identify → session_start (+token) → start (mic) → start (speaker)
        → binary audio frames → stop → stop → session_end
```

### Binary frames

```
struct.pack("I", len(stream_type)) + stream_type.encode() + pcm_bytes
```

Little-endian 4-byte length, then `mic` or `speaker`, then the raw 16-bit PCM, in the
format that stream's `start` named - 16 kHz mono from 2.9.69 for any stream it can
shrink (DS1, above), the device's own format before that.

### Messages received from the server

| Type | What the widget does |
| --- | --- |
| `compliance_alert` | Renders missing items in `ComplianceAlertPanel` — amber and red chips, forbidden hits, cue hits |
| `ie_panel` | Draws the live I&E column (`IEPanel`) exactly as sent, and widens the window for it when it appears |
| `knowledge_surface` | Shows the relevant knowledge item |
| `transcription_status` | Updates the transcription indicator |
| `session_summary` | Populates `SummaryScreen` — score, covered, missing, duration |
| `upload_complete` | Marks the recording saved |
| `dialer_activate` | Pop up and start recording. During a call: the same call's start again is ignored; any other start ends the call first, then starts (see ARCHITECTURE, *A dialer start during a call*) |
| `dialer_stop` | Stop |
| `dialer_pause` / `dialer_resume` | PCI pause and resume |

### A dialer start during a call

Until 2.9.62 a `dialer_activate` that arrived while the widget was recording was
thrown away. When the dialer never sent a call's end (24 Oct: one call recorded
for a day), every call after it went unrecorded. From 2.9.63 (`_handle_dialer_activate`):

* **The same call again** - the same `lead_id` (or, with no lead on either side,
  the same real customer reference; never a placeholder such as `HOTKEY`) within
  `DUPLICATE_START_S` (120 s) of the call starting - is ignored, as before.
* **Any other start** ends the call first (`_end_superseded_call`: the normal
  `_stop_recording`, so both streams and `session_end` go out on its socket), then
  starts the new one. Never two calls at once. The old call's socket is cut off
  from the screen before it stops - the server's summary of it arrives about a
  second later and would otherwise cover the new call - and is still closed after
  the usual 15 s, by its own timer. Its summary is not shown, so the idle panel's
  THIS SHIFT tiles miss that one call.
* **A start while a call is connecting** waits for it (`_queued_activate`, the
  newest wins): once that call is up it is ended as above (or kept, if the start
  was for the same call); if it failed to connect, the queued call starts.

A `dialer_stop` carries no call identity, so a stop that arrived late for the
replaced call would end the new one. XDial sends a call's end before the next
call's start, so this does not arise; it is noted here in case that ever changes.

Timeouts: `WS_CONNECT_TIMEOUT` 10s, `WS_HANDSHAKE_TIMEOUT` 30s,
`WS_STREAM_TIMEOUT` 5s. The 30-second handshake deadline is why the recording
server's database retry ladder is sized to finish well inside it. Since GF1 only the
sender thread waits out `WS_STREAM_TIMEOUT`; after it the link is buffered and resumed.

## Configuration and state

No `.env`, no configuration file. Compile-time constants:

```python
DEFAULT_API_BASE_URL = "http://192.168.80.53:8080"
DEFAULT_RECORDING_WS = "ws://192.168.80.53:8765"
ORG = "Spark Flow";  APP = "Widget"
CHUNK = 4096
APP_VERSION = "2.9.50"
```

`QSettings("Spark Flow", "Widget")` keys:

| Key | Holds |
| --- | --- |
| `api/base_url`, `ws/url` | Server addresses — **these override the defaults above** |
| `auth/token`, `auth/refresh_token`, `auth/user` | The session, only with "Remember me" |
| `config/json`, `config/etag` | The cached compliance configuration and its ETag |
| `audio/mic_name`, `audio/spk_name` | The remembered devices |
| `update/attempts` | Auto-update retry bookkeeping: `{version: {"tries": n, "day": "YYYY-MM-DD"}}`, two a day (2.9.64) |

**`QSettings` takes precedence over the compile-time defaults.** This is the most
important operational fact about the widget, and it is what
`_migrate_server_urls()` exists for.

## Technical decisions, and why

### A folder build, not one-file

`build_all.py` passes `--onedir`. A one-file build unpacks about 44 MB, including
`python312.dll`, into a fresh `%TEMP%\_MEIxxxxxx` on **every launch** and deletes it
on exit. With antivirus scanning that unpack, agents hit
`Failed to load Python DLL ...\_MEIxxxxxx\python312.dll` and end up with no widget
at all — which for a call recorder means no recording. The failure happens in the
PyInstaller bootloader, before any of our Python runs, so it cannot be handled
in-app. A folder build ships the DLLs beside the executable, unpacks nothing, and
starts noticeably faster.

### The retired-host migration

Shipping a new build with a new default address is **not enough**. `QSettings` wins,
so an agent who has ever run the widget keeps the dead address and sees a 502 at
login — the old box still runs nginx but not the API.

`_migrate_server_urls()` rewrites a saved address only if it names a host in
`RETIRED_HOSTS`, so anyone who has deliberately set a different server (a test box,
a future move) is left alone. It runs once, on launch.

The proper fix is a DNS hostname both boxes can answer to, so a future move needs no
widget change at all.

### A sticky sign-out

A revoked session used to fail silently. `_on_validate_bad` switched the stack to
the login page, but if the window was hidden in the tray — the normal state, since
it hides on both close and minimise — the agent saw nothing, carried on working, and
nothing recorded. The signal existed; it just had nowhere to appear.

So while signed out the window forces itself back on screen, stays on top and
refuses to hide, resurfacing after a minute if it gets buried. Quitting from the
tray still works, so an agent can genuinely shut down at the end of a shift.

It deliberately does **not** call `activateWindow()`. Agents type customer details
into the dialer, and stealing keyboard focus mid-call could send half a phone number
into our window. Raising without focus is unmissable and harmless.

Version 2.9.13 extended this to the manual Log Out button, which had been left out
and could therefore still be minimised away.

### PCI pause at one choke point

Pause is implemented at the single `send_audio` choke point, where the chunk is
simply dropped. That means there is exactly one place in the code where audio can be
suppressed, so the guarantee is easy to verify — and both channels pause together by
construction rather than by coordination. Since GF1 that check happens as the chunk is
handed over by the capture, before the send queue, so a chunk waiting behind a slow
connection is judged by when it was captured.

The consequence downstream is that a paused stretch is **absent** from the recording
rather than silent, so the audio jumps from before the pause to after it. QA
reasonably hears that seam as a fault. See
[TROUBLESHOOTING.md](TROUBLESHOOTING.md).

### Local buffering and resume

If the socket dies mid-call the widget spools audio locally and replays it on
reconnect, so the finished recording has no hole. The widget's deadline is 150
seconds and the server holds the session for 180 — the server's window must stay the
larger of the two, or the widget will try to resume into a session that has already
been finalised.

**The 150 s counts from the last audio that reached the server**, not from the first
stall (21 Nov 2026). On a slow line each resume moves some audio and then stalls again;
every frame delivered restarts the clock, so such a call ends late but complete. Before
this, ref 437311 (20 Nov) resumed twice - the server answered "2 stream(s) still open" -
and the widget still gave up 150 s after the first stall and dropped the remaining
2 h 15 min. A line that delivers nothing for 150 s is still given up on: the server
finalises the session within its window, so nothing more could be delivered.

**Giving up closes the call down.** If the call had already ended while offline, the
widget sends `stop` / `session_end` and closes the connection; a late resume after
`close()` closes the connection it opened. Before this, such a call stayed open on the
server until the widget quit - 19 Nov 2026: 1,611 widget connections and 337 calls open
at 16:00, against ~110 and ~30 on a normal day. Audio that never reached the server is
**kept** in the spool folder when the call closes (it used to be deleted as if sent), and
the agent's chip and the panel say "Not recording — connection lost", not "Saved
locally". Tests: `tests/test_resume_keeps_going.py`.

Old spool files are purged after seven days.

### Auto-update that will not run arbitrary code

`/api/version` is plaintext over the LAN today, so its JSON must not be able to
point the widget at any binary it likes. `is_safe_installer_url()` accepts a
download only if:

- the path ends in `.exe`; **and**
- the host is either the backend's own host (any scheme, since the LAN deployment is HTTP) or an HTTPS host under `github.com` / `githubusercontent.com`, where releases are published.

Plain HTTP anywhere else is refused, because without TLS the real host cannot be
distinguished from someone impersonating it. `safe_installer_filename()` sanitises
the version string before it is interpolated into a temp path, so a crafted version
cannot escape the directory with `../..`.

### An update waits until the widget has really gone (2.9.64)

The widget hands the install to a detached helper (`build_updater_script`) and
quits. The helper used to wait a fixed ~3s; since 2.9.59 the widget has a Qt
WebEngine process beside it, and the widget or that process could still hold
`_internal` when the installer replaced it (`[InstallDelete]`), so the install
failed with nothing said - and after two tries a version was never tried again
(Bilal, 30 Oct: agents on 2.9.59-2.9.62). Now:

- the helper waits until nothing runs from the widget's own folder
  (`wait_for_exit_line`, PowerShell, `UPDATE_WAIT_SECONDS` = 60 at most), then
  installs. Windows names a process by the path it was started with, so the
  folder is matched by its full name and by its 8.3 name;
- the installer waits the same way itself, in silent installs only
  (`installer.iss` `PrepareToInstall`, both paths compared in full) - every widget
  up to 2.9.63 still runs it after a fixed ~3s, so this is what lets those widgets
  update;
- the installer writes its log beside `widget.log`
  (`%LOCALAPPDATA%\Spark Flow\logs\update-install.log`), and on its next start the
  widget writes into `widget.log` whether the update took and, if not, the log's
  lines that say why (`update_outcome`);
- a version is tried twice a DAY (`update/attempts` = `{version: {tries, day}}`);
  the old count, a bare number, no longer blocks.

### Login: the panel draws it; main.py stays web-free

Since 2.9.59 the sign-in screen is drawn by the panel (a web page in Qt
WebEngine), and its button calls the same `_attempt_login`. An earlier design
had put a `QWebEngineView` inside `main.py` itself and it was removed; the smoke
test still asserts `main.py` has none, so the old screen - the fallback - works
with no browser engine at all. The cost of the engine is real: the package is
~530 MB installed (WebEngine ~195 MB) against ~105 MB before.

### Single sign-on: one more button, only when the backend says so

`sso_sign_in.py` (25 Nov 2026) is plain functions with no Qt; `LoginWorker` and
`RefreshWorker` call them on their own threads, so nothing waits on the UI thread, and
the browser wait is a loop on that same worker thread (no extra thread). The classic
screen decides (`_apply_signin_mode`): with SSO not offered it hides one link button and
is pixel-identical to before; with it offered it hides the email, password and "Forgot
password?" and shows "Sign in with your company account". The panel reads `login.sso`
and `login.alt` from that classic screen, as it reads everything else, and its link
calls `_on_alt_signin` (switch, or Cancel while the browser is open). The return address
127.0.0.1:53682 is held exclusively (Python's HTTPServer would let another program share
it), a connection that never speaks times out after 5 s, and quitting cancels the wait
before the app ends (a QThread still running at exit aborts the process).

### A log file, because there is no console

This is a `--windowed` build, so `print()` output is lost. Field failures — a
stalled update, an unexplained sign-out — had to be diagnosed by guesswork, and the
agent had nothing to send. Everything is now mirrored to a bounded log at
`%LOCALAPPDATA%\Spark Flow\logs\widget.log`. Ask for that file first.

### Single instance

`acquire_single_instance()` prevents two widgets running at once. Two would compete
for the same audio devices and register the same agent twice with the dialer.

## The screens

| Class | What it is |
| --- | --- |
| `MainWindow` | The whole application shell, and by far the largest class |
| `ComplianceAlertPanel` | Live alert chips: amber, red, forbidden hits, cue hits, transcription status |
| `SummaryScreen` | Post-call: score, covered, missing, duration — or a plain "recording saved" card when the live pipeline is off |
| `IEPanel` | The live I&E column, right of the call card (2.9.54): household, vehicles and affordability at the top, totals and DI, the income sources, and the 13 expenditure groups as cards that open to their items. Read-only - opening a group, or a line made of several amounts, is the only click. A line the server sends with two or more `parts` (Netflix and Sky, the client's and their son's phone, gym and swimming - Bilal, 11 Oct) carries a small arrow and opens to one row per part with its own figure and, amber, why it is unsettled; closed it is drawn exactly as before, grey note included, and a line with one amount has no arrow. Every word on it comes from the server. It grows the window to the RIGHT (the card never moves), slides left only if it would run off the screen, and never sets the window's height. Hidden, it takes no space, and `scripts/prove_panels_unchanged.py` proves the other columns pixel-identical to the committed build. A group with a figure still unsettled reads "Unresolved" in amber on its closed heading; a line PIP/DLA pays for carries a grey note (ref5544, 5 Oct). A name cut short ("Communications and leis…") shows its full text on hover; a name shown whole shows nothing. The names' style sheet is scoped to the label (`QLabel#ieElide`), because unscoped its transparent background reached the tooltip and Windows drew a black box (ref134, 7 Oct); the column itself is pixel-identical (`prove_panels_unchanged.py` now also compares it). The server's note under the DI (amber, right-aligned) shows whenever it is sent - also under a figure: "check: Child Benefit share not known" (K1) and "check: <line>" (H7.3) come WITH a DI that stands on a line not settled yet (Bilal's v4, 17 Dec; before this the widget drew it only while the DI was pending, so the advisor never saw it). A settled DI comes with no note and draws exactly as before; the Focus page (`focus/app.js` `ieBody`, `.ie-note`) does the same |
| `AdvisorAlertsPanel` | The left column: the safety card, correction cards (`trigger_actions` in `compliance_alert`), open criticals and standing warnings. A card's heading is "PUT THIS RIGHT (NOW)" - or, from 2.9.58, the `title` the server sends with it: the live I&E panel's clarification popups ("Income clarification required" and two more, Bilal 15 Oct) are drawn as cards with their own title and their message alone. Every other card is pixel-identical (`scripts/prove_panels_unchanged.py`). |
| `ToggleSwitch`, `_DraggableWidget`, `RenderKeepAlive` | Small custom UI pieces |

The window minimises to the tray rather than closing, and `hide_customer_fields`
from the widget configuration can hide the customer name and reference inputs —
cosmetic only, since the values are still captured.

## Constraints that must not change

- `CHUNK = 4096`.
- The binary frame layout.
- The handshake order.
- Qt threads only. No asyncio, no `await`.
- No UI access from a worker thread except via `pyqtSignal` or `QTimer.singleShot(0, ...)`.
- No web view in the login flow.
- WAV writing on the server side always continues in parallel — nothing the widget does may assume otherwise.

## Related documentation

- [API_INTEGRATIONS.md](API_INTEGRATIONS.md) — the endpoints and the protocol
- [SETUP.md](SETUP.md) · [DEPLOYMENT.md](DEPLOYMENT.md) · [TESTING.md](TESTING.md)
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) · [HANDOVER.md](HANDOVER.md)
- [live-widget-server/docs/ARCHITECTURE.md](https://github.com/Money-Advisor/live-widget-server/blob/main/docs/ARCHITECTURE.md) — the other half of the protocol
