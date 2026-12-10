# Troubleshooting — Desktop Widget

> **Spark Flow** · `live-widget-app` · Owner: Faseeh Iqbal · Last reviewed: 2026-08-27
> System-wide troubleshooting: [live-widget-api/docs/TROUBLESHOOTING.md](https://github.com/Money-Advisor/live-widget-api/blob/main/docs/TROUBLESHOOTING.md)

## A code change appears to have no effect

Before anything else, check for a stale `__pycache__`. Python decides a `.pyc`
is current from the source file's **size and mtime in whole seconds** - so a
same-size edit reverted inside the same second leaves the old bytecode in
place and running.

This is not theoretical: a script that flips a constant, runs one test and
flips it back does exactly that. `STAGE_CONFIRM = 2` -> `1` -> `2` left the
server importing `1` while `grep` and `inspect.getsource` both showed `2`, and
a passing fix looked like a failing one for several minutes.

    find . -name __pycache__ -type d -exec rm -rf {} +

and run the child process with `python -B` when a tool edits sources under it.

## The panel animation does not animate

`_refit` deliberately defers by one event-loop turn before measuring. Rows added
a moment ago have not been given a width yet, and nearly every row is a
word-wrapped label whose height depends on its width - measured synchronously
the accordion reported 52px when its real height was 358px. Anything that
measures the panel immediately after a rebuild will get the old height, decide
there is nothing to animate, and the panel will snap on the following tick.

`_sync_window` must also leave a running animation alone; it used to re-target
without animating a millisecond after the animation started, which had the same
effect.

## A cleared row is still on screen

Taking an item out of a **layout** does not detach the widget from its
**parent**, so a row removed with `layout.takeAt()` keeps painting at its last
position until `deleteLater()` is serviced. Call `hide()` before
`deleteLater()`.

Do **not** reach for `setParent(None)` instead. It fixes the painting, but it
hands ownership to Python while Qt still has the widget queued for deletion,
and the widget suite's rare teardown access violation went from a 1-in-8
background rate to 3 runs in 8 with it in. `hide()` leaves ownership alone.

Related, and still open: that background access violation at test teardown
pre-dates all of this - it reproduces on the suite with none of the 2.9.24
changes present. It has never been seen in the field, only at interpreter exit
under pytest, so it has not been chased down. If you are hunting a widget
crash, do not assume this is it.

## The widget disappears a few seconds after a call ends

Look in `%LOCALAPPDATA%\Spark Flow\logs\widget.log` for a
`===== Spark Flow x.y.z starting =====` line sitting directly underneath a
`session_summary received` line. That pairing is the signature: the widget did
not close, it was **aborted**, and the tray relaunch is what wrote the next
starting line.

The cause is always the same shape - an unhandled Python exception inside a Qt
slot. PyQt6 responds to that by calling `qFatal()`, which aborts the process
without unwinding, so **there is no traceback in the log**. Do not go looking
for one; look instead at the last message the widget handled before the restart
and at what changed on the server side of it.

The instance this was found on: the rulebook server started sending `score` as
`{"covered": 1, "total": 59, "earned": 1.0, "fraction": 0.0169}` where the old
matcher sent a bare float, and `float(dict)` raises TypeError. Fixed in 2.9.22
by `score_fraction()`, which accepts either shape and returns None rather than
raising on anything it does not recognise. Any new field the server sends the
widget should be read the same defensive way.

## The old four-column screen is showing (2.9.59+)

The panel could not start, so the widget fell back to the old screen by itself
(tray message: "The new layout could not start"). Recording is not affected.
`widget.log` says why on the line `[focus] falling back to the classic layout:`
- WebEngine missing from the build, the page failing to load, or no "ready"
within 10s.

## "x" is greyed out, or missing from the bar (2.9.62; "-" before that)

Deliberate: hiding to the tray is locked from the moment a call starts
connecting until it stops, after an advisor hid a call by mistake. `widget.log`
shows `[focus] hide refused - a call is in progress` if anything tried. Folding
to the bar ("-" between calls, the fold button on a call) is never locked.

## The widget stays a thin bar when a call starts or ends (2.9.62)

Deliberate: an agent who minimised it to the bar keeps the bar until they open
it. The bar shows the call while it runs and the score after it; tapping the
score opens the summary. A customer-safety card opens the panel by itself.

**Except a coached call (2.9.64):** on a call whose live AI is on, the panel
opens when the call connects and cannot be folded, hidden or minimised until it
ends; then the bar comes back. `widget.log` shows `[focus] a coached call:
opening the panel` and `... refused - the panel stays open on a coached call`.
A call with live AI off keeps the bar as before.

## "Which department was this call for?" (2.9.65)

It opens the panel after a call, and the next call waits for the answer. That is
the design (MD2): it is asked on a call of 30 seconds or more, for an agent of two
or more departments that file calls by department, and the panel stays open until
it is answered. A new call never waits on it - the dialer's next call drops it.

**An agent is not asked when they expected to be.** In `widget.log`:
`[dept] not asked - a 12s call (under 30s)` is the 30-second rule;
`[dept] departments not loaded (...)` means `/api/me` failed when the call
connected (the call is filed by the dialer's code, as without the question). No
`[dept]` line at all: check on the dashboard that the agent's main department is
switched on to file by code (Settings > Departments) and that a second department
of theirs is on too - one choice is no question - and that the recording server
is new enough to send the call's row (`db_session_id`). The classic fallback
screen never asks.

**"Not saved."** The answer did not reach the backend; the panel says why and the
agent can carry on - the call keeps the dialer's code. Picking again retries.
`[dept] answer not saved (...)` in the log.

## No CAT flags bar, or a CAT card shown twice (2.9.66)

The bar on top of Checklist and I&E appears only when the recording server sends
the CAT section (`cat_section` on the checklist state). An older server, or CAT
flags off for the department, leaves the panel exactly as 2.9.65 - that is not a
fault in the widget.

**A CAT card shows in the section AND as a "put right" card:** the server sent it
in `trigger_actions` without `in_cat_section`, which is the marker that tells the
panel the section draws it.

**A new flag did not pop:** it arrived while the call was paused, with the panel
folded to the bar, or with the CAT flags sheet open. That is the design: it is in
the bar's count (or marked "New" in the open sheet). A flag waiting for CAT never
pops - there is nothing to do.

## Ask for the log file first

```
%LOCALAPPDATA%\Spark Flow\logs\widget.log
```

This is a windowed build with no console, so `print()` output would otherwise be
lost. Before this file existed, field failures — a stalled update, an unexplained
sign-out — had to be diagnosed by guesswork and the agent had nothing to send. It is
bounded, contains no customer names or references, and is the single most useful
thing an agent can give you.

Then check the dashboard's **Agents** page: is that agent online, and what build are
they on? Those two facts eliminate most of the possibilities immediately.

## "The dialer started a call and nothing was recorded"

From the next widget after 2.9.70 (9W1a, 10 Dec 2026) `widget.log` says what the dialer
sent and what the widget did with it. Before, none of this was logged, and Bilal's
7 Dec lost calls could not be traced. Each line carries the time to the millisecond:

```
[control] 09:01:12.004 connected - the dialer can reach this widget
[dialer] 09:14:03.551 got dialer_activate lead=L-77 ref=441902 campaign=ADVICE dept=sfm direction=outbound transfer=False reason=- name=given
[dialer] 09:14:03.560 start -> starting the recording
[dialer] 09:31:40.118 got dialer_stop lead=L-77 ref=441902 ... name=given
[dialer] 09:31:40.120 stop -> ending the call
```

- No `got dialer_activate` at the call's time = the start never reached the widget:
  look at the `[control]` lines around it (`connection lost`, `cannot reach the
  recording server ... trying every 3 s`, `still cannot reach ... (N tries)`), then at
  the api's `dialer_events` row (`widget_notified`).
- A `got` line with no decision after it = the widget's window was busy (a message box
  open?) - the line is written on the connection's own thread, before the window sees it.
- The decision says why a start was not recorded: `start queued` (the last call was
  still connecting), `start ignored - the same call is already recording`, `start NOT
  recorded - no microphone chosen yet`, and from the start itself `[start] ... not
  started - not signed in` / `no microphone device found` / `reference missing` /
  `no reference (customer fields are hidden ...)` / `a call is already connecting`.
- `stop ignored - not recording`: the end came when no call was on.

Only the call's ids are logged (lead, reference, campaign, department) - never the
customer's name: `name=given` / `name=none` says only whether one came.

## "The card flashed" or "the card came late"

From 2.9.52 every `[recv]` line carries the wall-clock time to the millisecond,
and every correction card that appears or goes is logged on its own line:

```
[cards] 13:52:10.481 SHOWN q17.partial_category_steering #1 (high; server)
[cards] 13:52:11.302 GONE  q17.partial_category_steering #1 (server)
```

The bracket says who changed it: `server` (a message from the recording server
added or dropped it), `its minute ran out` (a no-repair card's own one-minute
clock), `new call`, or `refit`. A card that flashed is two lines a second apart,
and the reason on the `GONE` line tells you which side to look at. For a late
card, compare its `SHOWN` time with the trigger's `fired_at` in the call's
`compliance_records/<session>.json` on the server. The widget logs UK local
time; the record's `fired_at` and `started_at` are UTC (an hour behind in
summer).

Only ids are logged, never the quote. Before 2.9.52 there was no clock on any
line and no card was ever logged, which is why REF545's two card complaints
(25 Sep) could not be settled from Bilal's log.

**A card cut off at the top and bottom that "fixes itself" (fixed in 2.9.54).**
The alerts column fades in through an opacity effect, and before 2.9.54 it was
drawn through that effect for the rest of the call. The drawing went stale: a
correction card laid out at exactly the right height came out with its top
border and last line cut off on most runs, and stayed that way until something
else repainted the column. The effect is now on only while the column fades in.

**A card titled "Income clarification required", "Expenditure category needs
confirming" or "Household expenditure needs confirming" (2.9.58).** Not a
breach: the live I&E panel holds a figure it cannot place and asks the advisor to
clarify it. It goes when the customer answers (asking is not enough). On a
widget older than 2.9.58 the same card reads "PUT THIS RIGHT" over the same
message.

**Card order (2.9.53, Bilal 1 Oct).** The newest correction card is always at
the top, and when a new one fires the column scrolls back to the top so it is
seen at once; it still scrolls by hand as before. Cards that arrived in the
same message keep the server's order (worst first). A card whose words change
on the server - new figures for the same gas and electricity card - is redrawn
in place and does not move. Before 2.9.53 the cards came in the server's
order, so a new card could land below the fold, and a card's changed words
were never redrawn at all (the widget compared ids only).

## The four questions that resolve most reports

1. **Is the widget running and online?** The Agents page says. Running but offline usually means a wrong server address.
2. **What build?** A blank version means older than 2.9.12. An old build may not contain the fix being discussed.
3. **Does the agent have an extension set?** Without `users.extension` the dialer cannot reach them at all, and the widget has no way to know anything was expected of it. In the August 2026 reconciliation, 16 agents had never captured a single call — 1,474 calls — largely for this reason.
4. **Which server does their Settings panel show?** `QSettings` overrides the shipped default, so a build alone does not repoint anyone.

---

## Sign-in problems

### 502 or "cannot reach server" at login

The saved address names a dead server. `_migrate_server_urls()` rewrites addresses
naming a host in `RETIRED_HOSTS` (currently `192.168.80.52`), but only those. Any
other stale value has to be corrected in the Settings panel.

The retired box still runs nginx but not the API, which is why this presents as a
502 rather than as a connection failure — and why it looks like a server problem
rather than a client one.

### "Authentication failed. Please log in again"

This message comes from the recording server when `session_start` fails token
validation, and it points at the wrong thing about half the time. The real causes,
in order of likelihood:

1. **The backend is down or unreachable** from the recording server. The recording server calls `GET /api/me` and rejects the session on any failure.
2. The token genuinely is stale, and refresh failed.
3. The account has been marked former staff.

### Single sign-on problems

- **No company-account button:** the backend's `GET /auth/sso-config` must say `widget: true` (`SSO_ISSUER` + `SSO_SIGN_IN` in the api's `.env`). The screen asks each time it comes up.
- **"Couldn't start sign-in: another program is using it":** something holds `127.0.0.1:53682` (another Spark Flow, or a second sign-in). Close it and try again. A firewall or antivirus prompt about Spark Flow listening on 127.0.0.1:53682 is this address; it only accepts this PC.
- **"Could not reach the sign-in server":** port 5001 to the SSO server is blocked from this PC. (Not Avast: its HTTPS scanning re-signs the server's certificate with a root in the Windows store, and the widget trusts that store for SSO since 26 Nov - before, that was this exact error. Certificate checking is never turned off.)
- **"You're signed in, but you haven't been added to Spark Flow yet" / "doesn't have access":** the backend's own words - add them in Settings > Team, or give them the Spark Flow role in the SSO admin console.
- **Stuck on "Finish signing in in your browser…":** the browser tab was closed. Press Cancel (or wait 5 minutes) and sign in again.

### Signed out unexpectedly

Token refresh failed. The widget deliberately makes this impossible to miss: the
window forces itself back on screen, stays on top and refuses to hide.

If an agent says they were signed out **and did not notice**, they are on a build
older than 2.9.13 — the manual Log Out button was not covered by the sticky
behaviour until then, so it could still be minimised away while nothing recorded.

### "This account is no longer active"

`users.left_at` is set. Reinstate them from the dashboard's Agents page, and
remember that reinstating deliberately does **not** restore their extension — set
that separately or the dialer still will not reach them.

### The sticky sign-out window steals focus

It should not, and does not call `activateWindow()` on purpose: agents type customer
details into the dialer, and stealing focus mid-call could send half a phone number
into our window. If focus is genuinely being taken, that is a bug worth reporting.

---

## The widget never pops up for a call

This is the most consequential report, because the agent may not notice for hours.

1. **Is the control connection up?** The Agents page shows online state. An offline widget cannot be reached by the dialer, no matter what XDial does.
2. **Is the extension set?** See above.
3. **Was the campaign mapped?** An unmapped campaign is ignored by design and nothing pops up. Check `dialer_campaign_map`.
4. **Did the relay reach the recording server?** The backend's log line is the answer:
   ```
   [dialer] event=start user=409 campaign=ADVICE ref=122283 -> dept=sfm agent_matched=True widget_notified=True
   ```
   `widget_notified=False` with `agent_matched=True` means the command never reached a widget. On the server side that is usually `RECORDING_CONTROL_URL` including `/dialer/activate` when it must be a base URL — it fails silently and the webhook still returns 200.
5. **Can the agent's machine reach port 8765?** Agents are on 10.10.30.x and the server is on 192.168.80.x. A firewall rule restricted to `192.168.80.0/24` cuts off every agent.

Full detail in the [backend's troubleshooting guide](https://github.com/Money-Advisor/live-widget-api/blob/main/docs/TROUBLESHOOTING.md#a-call-was-not-recorded-at-all).

---

## Audio problems

### The customer cannot be heard on the recording

**The most common real fault in the field**, and it is fixed on the agent's machine.

The widget captures the customer from the **selected speaker device**. If that is not
the device the call actually plays through — and a swapped headset leaves the old
name selected — it records an idle output. The only trace of the customer is
acoustic bleed into the microphone, which is exactly what "both voices in one
earpiece" sounds like.

Confirmed by measuring the channels: channel 2 around −120 dB is digital silence.
Loudness normalisation targets −18 LUFS and can rescue quiet speech, but **cannot
amplify silence**, so a still-silent channel means nothing was captured.

Fix: gear icon, set Speaker to the device the call plays through, and use a wired or
USB headset. **Their existing recordings cannot be repaired.**

The measurement command is in the
[recording server's guide](https://github.com/Money-Advisor/live-widget-server/blob/main/docs/TROUBLESHOOTING.md#one-channel-is-silent).

### The recording has gaps

Almost always **PCI pause**, not a fault. Pause drops the chunk at the widget's
single send choke point and **both channels pause together**, so the audio jumps from
before the pause to after it. QA hears the seam and reasonably reports it as broken.

Measured over three days in August 2026: **3,162 pause events against 2,600
resumes**, so roughly 562 pauses were never lifted — meaning everything after them
was never recorded. About 8% of calls involve a pause at all.

Nothing currently flags a pause that is never resumed. Until it does, the check is
manual: if a recording ends abruptly and the session stayed open, ask whether the
agent paused.

### `[gapfill] … device stopped producing` many times, on a working headset

**Before 2.9.68 (GF1) this was almost always a slow network, not the device (4 Nov 2026).** The
capture threads used to send to the server themselves; Windows keeps only ~0.175 s of
sound for them, so a slow send lost the sound and the gap-fill pasted exact silence
under this message. Signs: hundreds of gaps a call, the mic's many and short (the agent
glitches), the speaker's fewer and long (the client vanishes), both channels at the
same moments, `[buffer] connection lost (send failed: WebSocketTimeoutException)` now
and then, X-Dial's own recording complete, and other agents broken in the same time
windows. Fix: widget 2.9.68 or later.

From 2.9.68 on, a slow network shows as `[send] the connection to the server is slow: Ns
of audio waiting to be sent - it is kept and sent in order` and `[send] caught up …` -
the recording is complete, only late. (Up to 2.9.69 the lines also said "nothing is
lost", and "caught up" could appear while the audio was only on the PC's disk, just
before the call was lost - see "Calls cut after a few minutes" below.) The server's log has the
same as `[link] …` lines. A gap that the widget itself caused (a PC too busy to run the
capture thread) now reads `the widget was held up Ns (busy PC) … the device is fine`;
`device stopped producing` is left for a device that really went quiet. A client side
silent for the WHOLE call with the client heard faintly on the agent's side is still
the wrong speaker device (above).

### Calls cut after a few minutes; the backlog doubles from the start of every call

**A line too slow for the sound (13 Nov 2026, 14 of 20 long SFM calls).** `widget.log`
shows `[send] the connection to the server is slow: 2s … 4s … 8s …` from the first
minute, the connection drops, and `[buffer] gave up resuming after 150s` ends the
recording while the call goes on; the server's log shows the same as `[link] … Ns
behind` for several agents at once, then `never came back - finalizing as dropped`.
Up to 2.9.68 the widget sent each stream raw, in the device's format (a 48 kHz stereo
loopback alone is 1.5 Mbit/s). Fix: widget 2.9.69 or later, which sends 16 kHz mono
(a sixth of that) - check for `[audio] speaker: captured 2ch @ 48000 Hz, sent as 1ch @
16000 Hz` once a call. If 2.9.69 still falls behind, the line itself is the problem
(network team), not the widget.

**It happened again on 2.9.69 (19-20 Nov 2026)**, for the same advisors on both days.
Ref 437311: behind 2 → 33 s within a minute, `connection lost (send failed:
WebSocketTimeoutException)`, `replay interrupted: timed out` twice, the server
accepting both resumes, then `gave up resuming after 150s` - 1.5 of 138 minutes
recorded. That PC reached the server through the office-to-office tunnel at ~220 ms
(a fine PC on the server's LAN: under 1 ms). Since 21 Nov the widget counts the 150 s
from the last audio delivered, so a line that is slow but still delivering ends with a
late, complete recording; giving up now logs `[buffer] gave up: no audio reached the
server for 150s - from now on this call is NOT being recorded; the audio not yet
delivered is kept on this PC at …\spool\<session>.spool`, and that file is kept (seven
days). The line itself is still the network team's.

### One sentence is clipped but the other side is intact

Not a pause — a pause removes **both** sides. Either a small microphone-stream drop
or, just as likely, the audit tool's own transcriber dropping words during
overlapping speech. **Listen to the audio at that timestamp before investigating
anything.**

### The agent sounds late relative to the customer

Fixed in **2.9.14** — the customer channel was losing time. If it is still
happening, check the build number first.

### Krisp is missing from the device list

By design. The widget records the physical microphone, because suppression mangles
fast speech and compliance review needs to hear what was actually said.

### No loopback device at all

Loopback needs a real, enabled output device. A machine with nothing connected, or
with output disabled, has nothing to capture.

### Poor audio quality

Bluetooth headsets cap the quality. The rule is wired or USB, and that is an
enforcement matter rather than a bug.

---

## Recording stops or fails mid-call

### "Connection timed out" at the start of a call

Usually the recording server being **slow**, not broken. 2.9.8 changed the widget to
stop treating one for the other. On the server side, grep the loop watchdog — it
names the blocking code.

The widget's handshake deadline is 30 seconds.

### A call dropped and the recording is short

If no audio got through for under 150 seconds the widget should have buffered and
replayed, leaving no gap (since 21 Nov 2026 the 150 s restarts whenever audio gets
through, so a slow line does not count). Beyond that the call finalises, the session is
flagged `connection_dropped`, and the audit pollers deliberately skip it; the audio that
never reached the server is kept in `%LOCALAPPDATA%\Spark Flow\spool\` for seven days.

If a resume attempt is rejected, check that the server's `RESUME_GRACE_SECONDS`
(180) is still **above** the widget's 150-second deadline. Lower it and the widget
will try to resume into a session that has already been finalised.

### The widget froze when starting a call

`StartCallWorker` exists precisely so it should not — opening devices happens off the
UI thread. A freeze means either a very slow device enumeration or a genuine bug
worth capturing with the log.

---

## Update problems

| Symptom | Cause |
| --- | --- |
| No update offered, though a new version exists | It was not published in Settings ▸ Releases. The widget compares against `/api/version`, not against GitHub. |
| Update downloads then does nothing | From 2.9.64: `widget.log` says on the next start `[update] X did not install ...` with the installer's own lines, and the full installer log is `%LOCALAPPDATA%\Spark Flow\logs\update-install.log`. It tries twice a day (`update/attempts`). Widgets up to 2.9.63 kept no installer log and stopped after two tries for good - one manual install of 2.9.64 unsticks a PC that has already given up on it. |
| Update refused outright | `is_safe_installer_url()` rejected it. The URL must end in `.exe` and be on the backend's own host or an HTTPS GitHub host. A plain-HTTP file server elsewhere is refused on purpose. |
| SmartScreen warns on install | The installer is not code-signed. Expected today, and on the open list — it is exactly the wrong signal to give someone installing a recording tool. |
| `Failed to load Python DLL ...\_MEIxxxxxx\python312.dll` | Someone changed the build to `--onefile`. Revert it: antivirus scanning the per-launch unpack causes this, it happens in the PyInstaller bootloader before any of our code runs, and the agent ends up with no widget at all. |

---

## Getting a machine back to a clean state

```powershell
reg delete "HKCU\Software\Spark Flow\Widget" /f
```

That clears the saved server addresses, the session, the cached configuration and
the remembered devices. The widget then starts as a fresh install: code defaults,
signed out, first-run microphone gate.

Useful when a machine's state has become unexplainable — but it does mean the agent
has to sign in and pick their devices again, so it is not a first resort.

---

## What to collect before escalating

1. `%LOCALAPPDATA%\Spark Flow\logs\widget.log`
2. The widget version, from the Agents page or the log.
3. What the Settings panel shows for both server addresses.
4. The approximate time of the call, so the server-side logs can be matched.
5. For an audio complaint: the session id or the customer reference, so the file itself can be measured.

## Escalation

| Problem | Who |
| --- | --- |
| The widget, the build, the installer | **Faseeh Iqbal** — faseeh.iqbal@theinsolvencygroup.co.uk |
| Rolling the installer out to machines, GPO, antivirus exclusions | TIG IT |
| The dialer not triggering at all | **Keith** (XDial vendor) |
| Network reachability between agent subnets and the server | **Nooh** |

## Related documentation

- [live-widget-api/docs/TROUBLESHOOTING.md](https://github.com/Money-Advisor/live-widget-api/blob/main/docs/TROUBLESHOOTING.md) — the dialer chain and the server side
- [live-widget-server/docs/TROUBLESHOOTING.md](https://github.com/Money-Advisor/live-widget-server/blob/main/docs/TROUBLESHOOTING.md) — audio measurement and merge health
- [ARCHITECTURE.md](ARCHITECTURE.md) · [SETUP.md](SETUP.md) · [DEPLOYMENT.md](DEPLOYMENT.md)
