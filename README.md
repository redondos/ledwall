# matrix-stream

Drive the Adafruit Matrix Portal M4 (64×32 HUB75 matrix) from
[Chromatik](https://chromatik.co) — or anything that speaks OPC — over **USB
serial** instead of WiFi.

```
Chromatik ──OPC/TCP (localhost:7890)──▶ bridge.py ──USB CDC serial──▶ MatrixPortal M4
 (any OPC sender)                       (Mac, uv)    4 KB RGB565/frame   (CircuitPython 9.2.8)
```

## Why this exists

Two hard constraints killed the obvious "Chromatik → ArtNet → WiFi" path:

1. **The board can't take network video.** The M4 talks to its ESP32 WiFi
   co-processor over SPI via `adafruit_esp32spi`. Sustained UDP floods wedge
   the NINA firmware (documented upstream, e.g. ESP32SPI issue #135); past
   experiments in `../chromatik/` topped out at ~10 Hz polling before
   timeouts. Chromatik's 40+ fps multi-universe ArtNet crashed it instantly.
2. **Chromatik's free license caps network output at 1,000 pixels.** The
   matrix is 2,048. The fixture therefore defaults to **32×16 = 512 px** and
   the bridge upscales 2×. A Lite license ($99, 5,000 px) unlocks native
   64×32: set `columns=64`, `rows=32` in the fixture inspector — nothing else
   changes.

USB serial has none of these problems: flow-controlled, no ESP32 involvement,
and measured at **~50 fps sustained** for full 64×32 frames (target is 30).

## Components

| Path | Runs on | Purpose |
|---|---|---|
| `device/boot.py` | MatrixPortal | Enables the `usb_cdc` **data** channel (2nd serial port). Runs only on hard reset. |
| `device/code.py` | MatrixPortal | Dual-mode: loops `/play.gif` from flash when idle (standalone, no Mac needed); switches to live RGB565 streaming whenever bridge bytes arrive, and back after 3s of silence. |
| `bridge/bridge.py` | Mac | OPC/TCP server → RGB565 conversion/upscale → serial writer. Self-contained `uv` script (pyserial, numpy). |
| `run-bridge.sh` | Mac | Launcher: pre-flight checks + auto-restart on device unplug. |
| `fixtures/MatrixPortal.lxf` | Chromatik | Parameterized grid fixture (installed to `~/Chromatik/Fixtures/`). |
| `chromatik/MatrixPortal.lxp` | Chromatik | Ready-to-open project: fixture added, output pre-enabled (copy in `~/Chromatik/Projects/`). |
| `gifs/` | — | Exported pattern loops (`bridge.py --gif`); copy to CIRCUITPY as `play.gif`. |

## Quick start

1. Plug in the display (mounts as CIRCUITPY; `code.py`/`boot.py` already deployed).
2. ```sh
   ./run-bridge.sh
   ```
3. In Chromatik: **File → Open Project → `MatrixPortal.lxp`**, play any pattern.

No Chromatik? Standalone test:

```sh
./run-bridge.sh --test fire --fps 30       # also: plasma, sweep
./run-bridge.sh --test text --text "LAST CALL" --bg sweep
# text mode: caption blurs in -> holds -> blurs out over a moving background
# (--bg plasma|sweep); auto-sized static if it fits, marquee if wider.
```

Useful flags (pass through the launcher): `--port /dev/cu.usbmodemXXX` if
auto-detection picks wrong, `--opc-port`/`--listen` to move the OPC server.

## Untethered mode (GIF on flash)

The board has 2 MB of flash; a full 6-second seamless loop of the text
pattern is ~110 KB. Export any test pattern and park it on the device:

```sh
uv run bridge/bridge.py --test text --text "LAST CALL" --bg sweep \
    --gif gifs/lastcall.gif
cp gifs/lastcall.gif /Volumes/CIRCUITPY/play.gif && sync
```

`code.py` auto-reloads and loops the GIF from flash — after that the board
runs standalone on any USB power source, no Mac required. When the bridge
starts streaming, the device switches to live mode automatically and falls
back to the GIF 3 seconds after the stream stops.

GIF export details: renders exactly one seamless loop when the pattern is
periodic (text-over-sweep: 6s = three 2s bar sweeps per text cycle) at
`--gif-fps 25` (GIF timing is centisecond-quantized: use 10/20/25/50).
Non-periodic patterns (fire, plasma backgrounds) render `--seconds` worth
with a visible seam at the wrap.

### Power (read this before unplugging)

The board has **no battery**: unplugging = off, screen dark. The GIF lives
on flash and resumes automatically ~2 s after power returns — from *any*
USB-C power source, Mac not required.

Power budget matters: the MatrixPortal drives the panel straight from USB
VBUS, and a 64×32 panel can draw well over 1.5 A on bright frames. Use a
**5 V / 2 A+ wall adapter** and a real cable. Weak sources brown the board
out during panel inrush, which drops CircuitPython into safe mode
(user code stops, panel stays dark, onboard NeoPixel blinks **yellow**).
Some power banks also sleep on "low" loads. The Mac's USB-C port is a
known-good supply.


## Wire protocol (bridge → device)

```
A5 5A C3 3C <len_lo> <len_hi> <~len_lo> <~len_hi> <payload>
```

The 8-byte header is self-validating (4-byte magic + length + length
complement), so payload bytes that happen to contain the magic can never be
mistaken for a frame boundary. Payload: `4096` bytes = 64×32 pixels, RGB565
**little-endian**, row-major, top-left first — exactly the native
`rgbmatrix.RGBMatrix` framebuffer layout, so the device does a single C-level
copy per frame. After any stream interruption the device rescans for a valid
header at C speed (`bytes.find`), costing at most one frame; the bridge also
sends an 8 KB zero preamble on connect so a device stuck mid-frame always
realigns. Frames with valid headers but unsupported lengths are skipped.

OPC input accepted by the bridge (`SET_PIXEL_COLORS`, command 0, any channel):

| Pixels | Interpreted as | Action |
|---|---|---|
| 2048 | 64×32 | native |
| 512 | 32×16 | 2× upscale (free-license default) |
| 128 | 16×8 | 4× upscale |

Other sizes are dropped and reported in the bridge stats line.

## Performance (measured 2026-08-15)

- Device blit + refresh sustains **50 fps** (USB CDC ~205 KB/s) with zero drops.
- At the 30 fps fixture cap: bridge in=out ≈ 27–30 fps, device matches, 0 drops.
- Reader/writer decoupling: if a sender outruns the device, the bridge drops
  to the latest frame (realtime semantics) — senders are never back-pressured,
  the board can never be flooded.

## Device maintenance

- **Update `code.py`**: copy to `/Volumes/CIRCUITPY/` and `sync`; CircuitPython
  auto-reloads. No reset needed.
- **Update `boot.py`**: requires a hard reset to take effect. `sync`, then
  **eject the volume** (`diskutil unmount /Volumes/CIRCUITPY`), then press
  RESET (or run `microcontroller.reset()` from the REPL).
- **Serial console** (logs, `rx N fps` reports): first CDC port at 115200,
  e.g. `screen /dev/cu.usbmodem101 115200`. The data channel enumerates as the
  second port (`…103`).
- **Restore the original weather display** (full pre-project snapshot,
  checksum-verified):
  ```sh
  rsync -rt --exclude='.fseventsd' --exclude='.Trashes' \
      ../backups/CIRCUITPY-20260815/ /Volumes/CIRCUITPY/
  ```

## Troubleshooting

- **Only one `usbmodem` port** → `boot.py` hasn't run: press RESET once
  (eject first if you just copied files).
- **`[opc] client connected` never appears** → check Chromatik's log
  (`~/Chromatik/Logs/`). `Network output is disabled due to license
  restrictions` means the loaded model exceeds 1,000 points — use the provided
  project/fixture at 32×16, or buy Lite for 64×32.
- **`address already in use`** → another bridge instance is holding :7890.
- **Panel frozen** → last received frame persists by design; check bridge
  stats for `in 0.0 fps` (sender stopped) vs serial errors (launcher restarts
  automatically).
- **Colors/orientation wrong** → fixture wiring is row-major top-left;
  `byteOrder` in the `.lxf` is `rgb`. Adjust there, not on the device.
- **Panel dark on wall power** → no battery: it must stay plugged into 5 V.
  If it *is* powered and dark, check the onboard NeoPixel: blinking yellow =
  safe mode from a brown-out during panel inrush — use a 5 V/2 A+ adapter and
  a data-rated cable, then press RESET. Steady/off LED with a dark panel:
  reconnect to the Mac and read the serial console.
