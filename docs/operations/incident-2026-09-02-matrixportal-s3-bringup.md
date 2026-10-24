# MatrixPortal S3 bring-up: dark panel, lying tools, and a 9x transport

**Date:** 2026-09-02
**Scope:** `matrix-stream` — new MatrixPortal S3 + 64x64 panel added alongside
the existing MatrixPortal M4 + 64x32.
**User impact:** none. No production service, no data loss. The M4 path was
byte-identical throughout (verified against `backups/CIRCUITPY-20260825-pre10x/`).
**Why this exists anyway:** several faults were *initially misdiagnosed*, two
tools reported success they had not verified, and one metric reported a
healthy 30 fps at a board that was not listening at all. Those are the
triggers, and the same defects are armed in any future board bring-up.

## Summary

Bringing up the S3 took far longer than the hardware warranted. The board
worked; the **instruments** did not.

1. A freshly flashed board booted to a **dark panel** because unwritten `nvm`
   reads `0xFF`, which the carousel mapped to slot 0 = "black / panel off".
   Indistinguishable from a wiring, address-line, or endpoint fault.
2. The panel then stayed dark for a *second, unrelated* reason: the ESP32-S3
   has fewer USB endpoints than the M4, so `CIRCUITPY` + console CDC + data
   CDC exceeds its budget and CircuitPython enters **safe mode**. Two
   overlapping dark-panel causes were diagnosed as one.
3. With no console CDC port, the console had to move to the **web workflow**.
   The client I wrote then produced a string of false negatives that led me to
   report GIF playback as broken when it was fine.
4. Live streaming over USB CDC measured **57 KB/s / 7 fps** at 64x64. I
   proposed and rejected two wrong explanations before establishing the
   ceiling is below anything `code.py` controls.
5. Adding a native-WiFi **TCP transport** raised that to **~30 fps sustained
   (measured device-side)**, ~5x, after a probe first proved the link could
   carry 517 KB/s.

The instruments cost more time than every real fault combined.

## Timeline (UTC, 2026-09-02)

| Time | Event |
|---|---|
| — | S3 flashed with CircuitPython 10.3.0; `boards/matrixportal-s3/`, `catalog/gifs-s3/`, S3 fixtures created |
| — | First boot: panel dark. Cause assumed to be wiring/Address-E |
| — | Serial console read: `Running in safe mode! USB devices need more endpoints than are available.` |
| — | `boot.py` fix #1 (disable HID/MIDI): still over budget, still safe mode |
| — | `boot.py` fix #2 (`console=False`, keep storage + data CDC): boots, panel lights |
| — | User reports panel flashed then went blank again |
| — | Web-workflow console written (`boards/matrixportal-s3/s3-console.py`) |
| — | Empty console reads misread as "panel is dark"; GIF playback wrongly suspected |
| — | Root cause of the empty reads found: **blocked WebSocket sessions**, not a dark panel |
| — | `nvm` carousel defect found and fixed: fresh board now boots to slot 1, not black |
| — | USB throughput measured: 57 KB/s constant at both 4,096 and 8,192-byte frames |
| — | Two throughput theories tested and rejected (see below) |
| — | `probe_tcp.py` measures TCP inbound at **517 KB/s** device-side |
| — | `probe_socket.py` settles four socket semantics; **one killed a planned code path** |
| — | TCP transport implemented on both ends; USB path regression-tested at 6.9 fps |
| — | `boards/matrixportal-s3/deploy.sh restart` found to be lying; board had sat at a stopped REPL |
| — | `stats["tx"]` found to count undelivered frames; fixed |
| — | Full lifecycle verified: reset mid-stream → detected → reconnect → 29.3 fps |

## Root causes

### 1. A "safe" default that is indistinguishable from a fault

`selected = nvm[NVM_SLOT]` with slot 0 meaning "black / panel off". Unwritten
`nvm` reads `0xFF`; the old code clamped that to 0. **A brand-new board's
correct behaviour was therefore a dark panel** — the single most alarming
symptom, and the one that sent me looking at the Address-E jumper and the
HUB75 connector.

Fixed in `boards/matrixportal-s3/code.py`: unwritten `nvm` starts on the first *playable*
slot. A deliberate black (nvm actually written to 0) is still honoured, which
is the behaviour that slot exists for.

### 2. Declared configuration is not enforced behaviour — again

`boot.py` declaring `usb_cdc.enable(console=True, data=True)` does not mean the
board *has* those endpoints. The ESP32-S3's budget is: `CIRCUITPY` 1 pair,
console 2, data 2, HID 1 — over the limit. Disabling HID/MIDI was not enough;
the layer that *enforces* the limit only reports "USB devices need more
endpoints than are available" and drops to safe mode.

The fix is a documented, deliberate trade: **`CIRCUITPY` + data CDC, no
console CDC**. That is why the S3's console lives on the web workflow, and it
is a permanent consequence of the hardware, not a preference.

### 3. Probes that could not fail correctly (the expensive one)

Three separate false negatives, all the same shape — a broken instrument read
as a broken device:

- **Blocked WebSocket sessions.** CircuitPython accepts exactly **one**
  serial client. A client killed rather than closed leaves the session
  half-open, so every later connection silently hung. I read those empty
  results as "the panel is dark / GIF playback is broken" and was about to
  report a decode failure. `gifio.OnDiskGif` was fine the whole time:
  `OPENOK= 64 64 150`.
- **My own diagnostics stopping the program.** Every `eval` sends Ctrl-C,
  which *halts `code.py`*. Several "the device is silent" readings were
  observations of a device I had just stopped.
- **A silence window that cannot observe a periodic printer.** `read` ended
  on N seconds of silence, but the board prints `gif:`/`rx:` every 5 s. Any
  window under 5 s returns empty; any window over it never returns. This
  produced *three* separate empty reads that I interpreted as a dark panel
  before spotting the pattern.

### 4. Two tools that reported success they never checked

- **`s3-console.py reset`** printed `[s3] reset sent` unconditionally. Several
  "resets" never happened, and I asked the user to press physical RESET
  repeatedly while chasing a fault the console could have shown me.
- **`boards/matrixportal-s3/deploy.sh restart`** was worse, and it broke a real test. It sent
  Ctrl-C then the reset command 0.4 s later — but CircuitPython's "Press any
  key to enter the REPL" **eats the first keystroke**, so
  `import microcontroller...` arrived as `mport microcontroller...` and raised
  `NameError`. It then printed success. The board sat at a *stopped REPL*:
  web workflow alive, `code.py` not running, frame port unbound. I had
  already found and fixed this exact keystroke bug in `s3-console.py`, then
  left a second implementation of the same thing in the shell script.

### 5. A metric that could not report failure

`stats["tx"] += 1` ran unconditionally after `sink.write(...)`. That was true
for the serial sink, which either writes or raises. The new `TcpSink`
*swallows* failures and drops frames by design (realtime semantics), so
`out 30.0 fps` was printed for 30 s while **every single frame was discarded**
at a board that was not listening. Same family as the
`cnpg_pg_stat_archiver_failed_count` mistake: a number that cannot express the
bad state.

`write()` now returns whether bytes reached the board, and `main()` counts
only delivered frames. The outage is now visible as
`out 0.0 fps | dropped 146`.

## Wrong theories, recorded so they are not retried

**USB throughput.** 57 KB/s at 64x64 (7.0 fps) needed an explanation.

1. *"`usb_cdc` timeout handling is the cost."* In CircuitPython 10.3.0,
   `shared-module/usb_cdc/Serial.c` runs an internal wait loop between FIFO
   reads when `timeout` is nonzero. Setting `timeout = 0` skips it entirely.
   **Measured: no change.** 7.0 fps at 8,200 B and 13.9 fps at 4,104 B — a
   constant byte rate either way. Reverted; the code keeps `timeout = 0.25`
   to match the M4 build.
2. *"One 64-byte packet per 1 ms USB frame ≈ 64 KB/s."* Seductive because it
   matches 57 KB/s almost exactly. It is a coincidence — the same
   full-speed budget allows far more per frame. Counting before theorising
   would have killed it; the constant byte rate across frame sizes is what
   actually localises the ceiling below `code.py`.

**Panel state.** "The panel is dark because GIF playback is broken" — wrong
three times over, from blocked sockets and from Ctrl-C stopping the program.

## What the measurements actually say

Verified on this hardware, 2026-09-02. Device-side numbers come from the
board's own `rx N fps` counter, which only increments *after* a frame is
blitted.

| Path | Frame | Rate | Byte rate |
|---|---|---|---|
| USB CDC | 8,200 B | 7.0 fps | 57 KB/s |
| USB CDC | 4,104 B (discarded) | 13.9 fps | 57 KB/s |
| **TCP, full 64x64 + blit** | 8,200 B | **~30 fps sustained** | **~245 KB/s** |
| TCP, 64x32 (discarded, no blit) | 4,104 B | ~87 fps | 357 KB/s |
| TCP raw probe (no framing, no blit) | 8,192 B buffer | — | 517 KB/s |
| TCP raw probe | 1,024 B buffer | — | 397 KB/s |

Two conclusions the shape of that table supports:

- **USB was link-limited.** Constant 57 KB/s across frame sizes means neither
  the blit nor the framing was the constraint.
- **TCP is not link-limited.** Byte rate *changes* with frame size and with
  read-buffer size, so the remaining ceiling is per-read Python overhead
  (larger reads amortise it) plus ~17% for the blit. Not pursued further:
  30 fps at 64x64 exceeds any rate Chromatik is asked to produce here.

**Observer effect worth remembering:** an open web-workflow console costs a
large fraction of throughput. The same stream measured 13.6 fps device-side
with the console attached and ~36 fps host-side without it. Any future
throughput number must state whether the console was open.

## Verification (copy-pasteable)

```sh
cd matrix-stream
export S3_HOST=198.51.100.195 S3_WEB_PASSWORD=...   # dns-sd -B _circuitpython._tcp

# board identity and liveness
curl -m 6 -s "http://$S3_HOST/cp/version.json" | jq -c '{board_id, version, ip}'

# the frame port is actually bound (refused = code.py is not running)
uv run --quiet python -c "
import socket; socket.create_connection(('$S3_HOST',5001),timeout=5).close(); print('port 5001 accepted')"

# what is it printing right now?  --for observes periodic output; --seconds cannot
./boards/matrixportal-s3/s3-console.py --for 11 read

# live TCP stream; expect device-side 'rx ~30 fps (tcp)'
uv run ledwall --panel 64x64 --tcp "$S3_HOST" --test particles --fps 30

# USB path regression (expect ~6.9 fps, unchanged)
uv run ledwall --panel 64x64 --port /dev/cu.usbmodem<UID>1 --test text --text "USB OK"

# M4 assets untouched
cmp boards/matrixportal-m4/code.py ../backups/CIRCUITPY-20260825-pre10x/code.py
cmp boards/matrixportal-m4/boot.py ../backups/CIRCUITPY-20260825-pre10x/boot.py
```

Socket semantics are not assumed anywhere; `boards/matrixportal-s3/probe_socket.py`
measures them and `boards/matrixportal-s3/code.py`'s `src_read` cites the results.

## Prevention — what landed in this change

Every item below is a code change in this same commit, not an intention.

| Fault | Fix |
|---|---|
| Fresh board boots dark | `boards/matrixportal-s3/code.py`: unwritten `nvm` → first playable slot; deliberate black still honoured |
| Safe mode from USB endpoints | `boards/matrixportal-s3/boot.py`: `CIRCUITPY` + data CDC only, HID/MIDI off, with the endpoint budget written down |
| Half-open console sessions lock out the next client | `s3-console.py`: always closes the session in `finally`; names the one-client limit in the error text |
| Reset reported without happening | `s3-console.py reset` verifies the HTTP half drops **and** returns |
| A second, lying reset implementation | `boards/matrixportal-s3/deploy.sh restart` now `exec`s `s3-console.py reset`; the inline REPL driver is deleted, not deprecated |
| First keystroke eaten after Ctrl-C | `_enter_repl` sends a `\r` to absorb "Press any key" |
| Silence window cannot observe periodic output | `s3-console.py --for SECONDS` (fixed wall-clock capture), with the trap documented at the function |
| `out` fps reported undelivered frames | `Sink.write()` returns delivery; `main()` counts only real sends |
| Socket semantics guessed | `boards/matrixportal-s3/probe_socket.py` measures accept/EAGAIN/slice/close; `src_read` cites the measured errnos |
| Throughput theories retried | Both recorded above as tested-and-rejected, in `README.md` too |
| Piped video restarts mutely from frame 0 | `VideoSource.frames()` (`ledwall/gen/video.py`): prints frame count, cause and the fetch command when a piped source ends mid-playback |
| `duty` documented as a CPU cost | `README.md`: corrected to brightness / panel-current proxy, which is what the docstring always said |

One implementation detail worth flagging, because it was *not* what I planned:
`probe_socket.py` proved an orderly peer close **never returns 0** on this
build — it raises `ENOTCONN` (128), 1,224 times in 25 s. My planned
`if n == 0: closed` branch would have been dead code, and the errno is what
actually distinguishes "idle" from "gone". `src_read` is written against the
measured behaviour, with the `n == 0` case kept only as defence for other
builds.

## Addendum: video "keeps getting restarted" (same day, after bring-up)

**Symptom as reported:** streaming a 10-minute YouTube video to the panel kept
restarting, with `[Errno 32] Broken pipe` in the bridge output.

**Causal chain, measured:**

1. yt-dlp's piped fetch died ~85 s in with `HTTP Error 403: Forbidden`
   (YouTube throttling/expiring the session-bound CDN URL — already recorded
   in this repo as a known behaviour of those URLs).
2. ffmpeg, fed a truncated pipe, reported `Error splitting the input into NAL
   units` / `Invalid data found when processing input`.
3. `--video-loop` on an unseekable pipe respawns the whole chain, so playback
   resumed **from frame 0**. Frame rate never dropped below ~30 fps, so the
   stats line looked healthy; the tell was the `duty` column replaying its
   opening sequence `0.87 0.88 0.93 0.90 …`.
4. The resulting frame gap crossed the device's `IDLE_S` (3 s), so `code.py`
   closed the socket with unread data, the board sent RST, and the host's next
   `sendall` raised `Broken pipe`.

So the reported error was **two hops downstream** of the cause, and pointed at
the board — which was blameless.

**My wrong theory, recorded so it is not retried.** I proposed a brownout:
video measures `duty` 0.58–0.93, `--video-punch` pushes it higher, and a
64×64 at duty 0.9 is by far the largest current this panel draws. It was a
tidy story and it was wrong. One command killed it —
`microcontroller.cpu.reset_reason` read `POWER_ON`, not `BROWNOUT`, and a
45-second watch of the device console showed continuous `rx ~30 fps` with **no
boot banner and no `gif:` fallback**, i.e. the board neither reset nor dropped
its client. This is the same "count before theorising" failure as the WAL
arithmetic: the seductive number was the moment to measure, not to commit.

I also nearly used the wrong instrument: `s3-console.py eval` sends Ctrl-C,
which **stops `code.py`**. Running it against a live stream would have
manufactured the exact restart under investigation. Diagnosis used passive
`read` plus `lsof` socket sampling instead, and `eval` only once the stream
was stopped — after which `code.py` had to be explicitly reloaded.

**Fix:** take the expiring URL out of the playback path — fetch once with
yt-dlp, stream the local file. A local file is seekable, so ffmpeg loops it
in-process with `-stream_loop` and nothing refetches.

**Verification:** the previous failure was deterministic at ~85 s. From the
local file the same clip ran past that point with the `duty` sequence
progressing rather than replaying (`… 0.69 0.24 0.24 0.23 0.22 0.22 0.22 …`),
`out 30.0 | dropped 0` steady state, `rx 28.5–31.4 fps` device-side, no 403,
no ffmpeg error, no reconnect, no boot banner.

**Not fixed, deliberately:** a ~3 s startup transient (`out 6.2 | dropped 54`)
at every stream start, while ffmpeg's initial burst outruns the fresh socket
and the mailbox discards superseded frames. That is the documented realtime
semantics doing their job, not a fault.

## Still open

- **Per-read overhead caps TCP at ~30 fps.** Reading the 8-byte header and
  the 8,192-byte payload in one buffered read would amortise it, and the
  probe's buffer-size sweep (397 KB/s at 1 KB → 517 KB/s at 8 KB) suggests
  headroom. Not attempted: unnecessary for current use, and it touches the
  shared framing path used by both transports.
- **Idle-client flap.** The device drops a silent client after `IDLE_S` (3 s),
  so a connected-but-idle bridge reconnects every few seconds. Harmless and
  self-healing; the console line is suppressed unless the peer *host* changes.
  A peek-without-consume would remove it, but CircuitPython sockets expose no
  `in_waiting`.
