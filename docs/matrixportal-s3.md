# MatrixPortal S3 + 64×64, alongside the M4

The M4/64×32 setup remains the default and its device code, GIFs, fixture and
Chromatik project are unchanged. The S3 has parallel assets:

| M4 / 64×32 | S3 / 64×64 |
|---|---|
| `boards/matrixportal-m4/` | `boards/matrixportal-s3/` |
| `catalog/gifs/` | `catalog/gifs-s3/` |
| `integrations/chromatik/fixtures/MatrixPortal.lxf` | `integrations/chromatik/fixtures/MatrixPortalS3.lxf` |
| `integrations/chromatik/MatrixPortal.lxp` | `integrations/chromatik/MatrixPortalS3.lxp` |
| OPC port 7890 | OPC port 7891 |
| `ledwall --panel 64x32` (default) | `ledwall --panel 64x64` |

## Hardware and first flash

1. Leave power disconnected. Remove the protective amber tape from the
   MatrixPortal's +5V and GND standoffs. Red goes to **+5V**; black goes to
   **GND**.
2. The photographed panel is Adafruit product 3649:
   `P2.5-2121-64x64-32S-8H-M1.1`, 1/32 scan. Its connector legend puts E on
   HUB75 pin **8**. Solder the MatrixPortal S3 Address-E jumper's center pad to
   the pad marked **8**; do not bridge it to 16.
3. Plug the Portal into the panel's input connector. Viewed from the back, the
   panel's white arrow points up and right and the Portal overhangs the edge.
4. For first programming and a dim smoke test, use a known-good USB-C data
   cable. This panel can require up to **4A at 5V**. For sustained or bright
   use, power the panel directly from a regulated 5V/4A supply and disconnect
   the Portal's panel-power lead. The Portal's screw terminals are USB-powered
   outputs; Adafruit warns against back-powering them while USB is connected.
5. Double-press RESET (press once, then again while the NeoPixel is purple).
   When `MATRXS3BOOT` mounts:

   ```sh
   boards/matrixportal-s3/deploy.sh firmware
   ```

   This installs the pinned
   `firmware/adafruit-circuitpython-adafruit_matrixportal_s3-en_US-10.3.0.uf2`
   (not in the repo: download it first, see `firmware/README.md`).
   If `MATRXS3BOOT` never appears, some S3 boards shipped without TinyUF2; use
   Adafruit's
   [factory-reset/bootloader repair](https://learn.adafruit.com/adafruit-matrixportal-s3/factory-reset#factory-reset-and-bootloader-repair-3107941)
   first.
6. Wait for `CIRCUITPY`, then deploy only after the script verifies
   `Board ID:adafruit_matrixportal_s3`:

   ```sh
   boards/matrixportal-s3/deploy.sh deploy
   cp boards/matrixportal-s3/settings.toml.example /Volumes/CIRCUITPY/settings.toml
   # edit settings.toml: fill WiFi credentials; MATRIX_LED_SERVER is optional
   diskutil unmount /Volumes/CIRCUITPY
   # press RESET once; on wall power, fill /gifs from the web UI's Slots tab
   ```

`boards/matrixportal-s3/code.py` is a separate 64×64 build. It uses the S3's native
`wifi.radio`/`socketpool`, an 8,192-byte RGB565 frame, all five HUB75 address
lines, and a 3MB per-GIF cap. `boards/matrixportal-m4/app.py` remains the measured M4 build
with ESP32SPI/NINA, a 4,096-byte frame and its 700KB cap.

The S3 cannot expose CIRCUITPY mass storage, a console CDC port and a data CDC
port together: that exceeds its USB endpoint limit and CircuitPython enters
safe mode. Its `boot.py` therefore keeps CIRCUITPY and the streaming data port
but disables the serial console, HID and MIDI. The M4 retains both CDC ports.

## The S3 console lives on the web workflow

With no console CDC port, `print()` output has nowhere to go over USB, so the
S3 relies on CircuitPython's web workflow. `settings.toml` needs
`CIRCUITPY_WEB_API_PASSWORD` alongside the WiFi keys. `boards/matrixportal-s3/s3-console.py`
is the client:

```sh
export S3_HOST=198.51.100.195 S3_WEB_PASSWORD=...     # discover: dns-sd -B _circuitpython._tcp
./boards/matrixportal-s3/s3-console.py --for 11 read               # what is it printing NOW
./boards/matrixportal-s3/s3-console.py read --seconds 4            # what did it print just now
./boards/matrixportal-s3/s3-console.py eval "print(microcontroller.nvm[2])"
./boards/matrixportal-s3/s3-console.py reset                       # reboot, no RESET press
```

`boards/matrixportal-s3/deploy.sh restart` execs that same `reset`. Four behaviours of this
console cost real debugging time on 2026-09-02 and are worth knowing before
using it:

- **`--seconds` cannot observe periodic output.** It ends a read on N seconds
  of *silence*, but the board prints `gif:`/`rx:` every 5 s: any window under
  5 s returns empty, any window over it never returns. Three separate empty
  reads were misread as "the panel is dark" before the pattern was spotted.
  Use **`--for SECONDS`** — a fixed wall-clock capture — to answer "what is
  it printing"; keep `--seconds` for "what did it print just now".
- **One client only.** A client that is killed rather than closed leaves the
  session half-open and every later connection hangs. That looks exactly like
  a dead board or a blank panel — several "the panel must be black"
  conclusions here were really just blocked sockets. The tool now checks the
  plain-HTTP `/cp/version.json` first, so an unreachable board and an occupied
  serial slot report differently, and it always closes the session.
- **`eval` stops your program.** It sends Ctrl-C to reach the REPL, so
  `code.py` is not running afterwards until `reload` or `reset`. Diagnosing
  with `eval` and then reading the console shows a frozen panel you created.
  A stopped `code.py` also leaves the TCP frame port **unbound** while the web
  workflow keeps answering — so `curl /cp/version.json` succeeding proves the
  board is up, not that your program is running. Check the port:
  `nc -z $S3_HOST 5001`.
- **The prompt eats one keystroke.** After Ctrl-C the firmware prints "Press
  any key to enter the REPL" and swallows the next character, so `import x`
  arrives as `mport x` and fails with a `NameError` that is easy to miss. The
  tool sends a bare CR first. `boards/matrixportal-s3/deploy.sh restart` had its own copy of this
  bug, printed success anyway, and left the board at a stopped REPL; it now
  delegates instead of reimplementing.

`/cp/` is GET-only: there is no HTTP restart route, and writing files over
WiFi is refused with 409 while `boot.py` presents the USB drive. Files go over
USB (`boards/matrixportal-s3/deploy.sh deploy`); only control goes over WiFi.

## A fresh S3 boots to a picture, not to black

`boards/matrixportal-s3/code.py` starts the carousel on the first playable slot when
`nvm[2]` has never been written (a fresh board reads `0xFF`). The M4 build
maps that to slot 0, which is "black = panel off"; on a newly flashed board
that is indistinguishable from a wiring, USB-endpoint or address-line fault,
and it sent this bring-up chasing three non-faults. A *deliberate* black
(`nvm[2]` actually written to 0) is still remembered across power loss, which
is the behaviour that slot exists for.

Verified on hardware: a fresh boot lands on `catalog/gifs-s3/0-particles.gif` and the
console reports `gif: 24.8 fps, worst frame 47 ms, worst gap +52 ms,
1936560 B free` — the 25 fps export rate, with ~1.9 MB free thanks to PSRAM.

## The S3's USB CDC link caps at ~57 KB/s (measured 2026-09-02)

Live USB streaming works on the S3, but not at the M4's rate. Measured on
hardware with `ledwall` reporting `out` fps:

| Frame payload | Device rate | Byte rate |
|---|---|---|
| 8,192 B (64×64) | 7.0 fps | 57.4 KB/s |
| 4,096 B (64×32, discarded on the length check) | 13.9 fps | 57.0 KB/s |

The byte rate is constant across frame size. That is what rules out the panel
blit and the frame geometry: the 4,096-byte case fails the device's length
check and is discarded through the same reads, so it exercises the link
without the blit, and still lands on the same ~57 KB/s. For comparison, the
M4 sustains ~205 KB/s (50 fps at 4 KB/frame) over its own CDC link.

**Two theories tested and rejected**, recorded so they are not retried:

1. *"A nonzero `usb_cdc` timeout is the cost."* In CircuitPython 10.3.0's
   `shared-module/usb_cdc/Serial.c`, a nonzero `timeout` does make every
   `readinto` enter an internal wait loop that runs `RUN_BACKGROUND_TASKS`
   between FIFO reads, and that loop really does return short (its
   `total_num_read < len` condition compares cumulative bytes against a `len`
   it decrements as it goes). All true, and all irrelevant here: deploying
   `ser.timeout = 0`, which skips that loop entirely, left the rate at
   *exactly* 7.0 fps. Reverted.
2. *"One 64-byte packet per 1 ms USB frame."* 64 B/ms ≈ 64 KB/s sits
   seductively close to the measured 57 KB/s. It is a coincidence, and
   matching arithmetic is not evidence — the ceiling holds regardless of how
   the Python read loop is written.

The remaining ceiling is below anything `code.py` controls, in the
ESP32-S3/TinyUSB CDC path in firmware. What this does **not** affect:
GIF playback from flash and server-push mode, which do not carry frames over
USB and run at full speed. Only Mac-tethered live streaming is capped — and
the fix is not to tune the USB path but to leave it: see the TCP transport
below.

## TCP is the S3's fast transport (~30 fps at 64×64, measured 2026-09-02)

The S3 — unlike the M4, whose crippled ESP32SPI co-processor is the whole
reason this project chose USB serial — has native WiFi. The board listens on
`MATRIX_STREAM_PORT` (default 5001) and the bridge connects:

```sh
./run-bridge.sh --panel 64x64 --tcp 198.51.100.195       # or matrixportal-s3.local
uv run ledwall --panel 64x64 --tcp $S3_HOST --test particles --fps 30
```

The board listens rather than dialling out, so the device needs no host
address and mDNS already advertises the board. `--tcp` and `--port` are
different transports and are refused together.

Framing is **identical** to the USB path — the same self-validating 8-byte
header — so `parse_len`/`resync`/`discard` are shared and only the byte
source differs (`src_read` in `boards/matrixportal-s3/code.py`).

Measured device-side, from the board's own `rx N fps` counter, which only
increments after a frame is blitted:

| Path | Frame | Rate | Byte rate |
|---|---|---|---|
| USB CDC | 8,200 B | 7.0 fps | 57 KB/s |
| **TCP, full 64×64 + blit** | 8,200 B | **~30 fps sustained** | **~245 KB/s** |
| TCP, 64×32 (discarded, no blit) | 4,104 B | ~87 fps | 357 KB/s |
| TCP raw probe (no framing, no blit) | 8,192 B buffer | — | 517 KB/s |
| TCP raw probe | 1,024 B buffer | — | 397 KB/s |

Unlike the USB row, the byte rate **changes** with frame size and read-buffer
size, so TCP is not link-limited: what is left is per-read Python overhead
(bigger reads amortise it) plus ~17% for the blit. Reading header and payload
in one buffered read would claw some back; not attempted, because 30 fps at
64×64 already exceeds what Chromatik is asked to produce here and it would
touch the framing path both transports share.

**2026-10-24: ~8 fps for a day, then 30 again — it was the link.** The
board's `status` line now ends with the last `rx N fps (tcp) hdr/body/blit
ms/frame`, its RSSI and its power-management state, which is the instrument
that settled it: `body` (the socket reads) was 110 of 120 ms per 8 KB frame,
identically from the Mac, from the node's own `wlp6s0` and from
`probe_tcp.py` run in place of `code.py` (84 KB/s raw, no framing, no
display) — so not firmware, not the sender, not modem power save (off since
this day: `wifi.PowerManagement.NONE` in `wifi_up`), not the held server
stream. After the panel was repositioned and the WiFi side dropped and
recovered, the same code did 30 fps with `body` at 25 ms. The AP/mesh path
was the whole story. `pm`, `rssi` and that `rx` line stay in `status` because
they are what distinguishes a slow link from slow firmware in one command.

**Measure with the console closed.** An open web-workflow console costs a
large fraction of throughput: the same stream read 13.6 fps device-side with
the console attached and ~36 fps host-side without it. Any throughput number
has to say whether the console was open.

**Lifecycle**, verified on hardware end-to-end:

- The device drops a client after `IDLE_S` (3 s) of silence and hands the
  panel back to the gif carousel, so a paused source costs a reconnect, not a
  restart. The bridge reconnects on its own (1 s retry, giving up after 30 s
  so `run-bridge.sh` can retry).
- One listener serves client after client; dropping a client never costs the
  port (four sequential accepts measured).
- Resetting the board mid-stream reads as
  `dropped (Broken pipe); reconnecting` → `out 0.0 fps | dropped 146` →
  `back (reconnect 1)` → `rx 29.3 fps (tcp)`.

`out` fps counts only frames the sink **delivered**. It used to count
attempts, which let it report a healthy 30 fps at a board that was not
listening at all; see `docs/operations/incident-2026-09-02-matrixportal-s3-bringup.md`.

Socket semantics here are measured, not assumed —
`boards/matrixportal-s3/probe_socket.py` settles them and `src_read` cites the results.
The load-bearing one: an orderly peer close **never returns 0** on this
build, it raises `ENOTCONN` (128) on every call, so the errno is what
distinguishes "idle" from "gone".

## Chromatik streaming (USB or WiFi)

Identify the ports first; `--port` matters once two boards are attached,
because auto-detection assumes the M4's two-CDC layout:

```sh
uv run --with pyserial python -m serial.tools.list_ports -v
```

The S3 exposes exactly one port, described `MatrixPortal S3` and named after
its UID (e.g. `/dev/cu.usbmodem090796C974861`) — that single port *is* the
data channel. The M4 exposes two; its data channel is the second.

Hardware smoke test:

```sh
./run-bridge.sh --panel 64x64 --port /dev/cu.usbmodem<S3-UID>1 \
  --test text --text "S3 OK" --bg sweep --fps 20 --max-duty 0.15
```

`--max-duty` matters on a 64×64 running off USB VBUS: it has twice the M4's
pixel count, so a bright frame draws roughly twice the current
([Power](untethered-gifs.md#power-read-this-before-unplugging)).

Install the second fixture/project without replacing the M4 project:

```sh
integrations/chromatik/sync-chromatik.sh link
integrations/chromatik/sync-chromatik.sh push-s3
```

Open `MatrixPortalS3.lxp` in Chromatik. Its 16×16 fixture stays under
Chromatik Free's 1,000-output-pixel cap and the S3 bridge upscales 4× to
64×64. With Lite+, change both fixture dimensions to 64 for native output.
The tempting 32×32 middle setting is 1,024 pixels and therefore does not fit
the Free cap.

Chromatik never talks to the board. It speaks OPC to the bridge on
`127.0.0.1`, and only the bridge's own hop to the panel is wireless:

```
Chromatik --OPC/TCP 127.0.0.1:7891-- ledwall --TCP :5001 over WiFi-- S3
```

So the wireless run is one flag different - `--tcp <board-ip>` replaces
`--port <serial>`. This is the path 64×64 wants: ~30 fps against USB's 7.

```sh
./run-bridge.sh --panel 64x64 --tcp 198.51.100.195 --opc-port 7891
```

**`--opc-port 7891` is mandatory.** It defaults to 7890 - the M4's port - so
omitting it leaves the S3 fixture connecting to nothing while the bridge sits
there looking healthy. Verified 2026-09-02: 16×16 OPC in, `in 27.0 | out 27.0
| dropped 0` at the bridge, `rx 30.7 fps (tcp)` device-side.

`duty` in the bridge log is **brightness, not CPU** - the frame's mean
subpixel level, a panel-current proxy. A Chromatik pattern of saturated
colour reads ~0.59 where dark text on plasma reads ~0.23; that is the
content, not the upscale. Use `--max-duty` to cap current, not to fix frame
rate.

Both displays can run concurrently. Pin each bridge to its board's transport;
the separate OPC ports match their fixtures:

```sh
./run-bridge.sh --panel 64x32 --port /dev/cu.usbmodem<M4-DATA> --opc-port 7890
./run-bridge.sh --panel 64x64 --tcp <S3-IP> --opc-port 7891
```

**Do not verify this with a particle pattern.** `warm-particles-s3.js` is the
live twin of `catalog/gifs-s3/0-particles.gif`, which is the slot the board boots
into, so a working stream is indistinguishable from flash playback - a
confusion that cost two debugging rounds on 2026-09-02. Ask the device
instead; `rx` versus `gif:` is unambiguous:

```sh
./boards/matrixportal-s3/s3-console.py --for 11 read
```

## Server mode for both panels

One `led-visualsgen` process serves both boards on panel-scoped paths, so the
S3 needs no second instance and no second port:

```sh
uv run visualsgen/server.py --port 8080 --data-dir ./data
```

`MATRIX_LED_SERVER` stays the bare origin on **both** boards
(`http://HOST:8080`); each firmware appends its own `/p/<geometry>/` prefix,
derived from its `WIDTH`/`HEIGHT` so a panel swap cannot leave a board
fetching the other display's loop. The store is one subdirectory per panel
(`data/m4/`, `data/s3/`), and a bake names its target — see
[Server (led-visualsgen)](visualsgen.md#server-led-visualsgen).
