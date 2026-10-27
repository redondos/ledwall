# Troubleshooting

- **A channel is enabled but the panel stays dark** → three separate controls
  all read as "on", and only one of them sends pixels anywhere:
  `enabled` (the channel participates at all), `fader` (how much of it reaches
  the mix — **this is usually the culprit**, a channel added over MCP can sit
  at 0), and `cue` (routes to Chromatik's *preview window only*, never to
  output). Check with `get_channel`; `get_frame` on `bus: "main"` going black
  while `bus: "cue"` is lit is the signature of exactly this.
- **Only one `usbmodem` port** → `boot.py` hasn't run: press RESET once
  (eject first if you just copied files).
- **Both `usbmodem` ports and `/Volumes/CIRCUITPY` disappear at once** (and
  the writer sees `SerialException: write failed: [Errno 6] Device not
  configured`) → **two different failures share this symptom**, and the kernel
  log tells them apart. Panel brightness explains neither.

  **Signature A — no port event (host-side).** 2026-08-17 14:37, twice, during
  sustained video. `log show` has `AppleUserECMData::start(…) Fail` and *no*
  `AppleUSBHostPort::cableChangeOccurred`, no re-enumeration; a replug logs a
  clear pair of those. The ttys and the volume came back **without** a replug
  once the stream stopped. Both occurrences had extra load, not extra
  brightness: one had two bridges writing the same port (~60 fps into a
  ~205 KB/s link, the device reporting the sum as `rx 46 fps`), the other had
  Chromatik running alongside. The port is now opened `exclusive=True`
  (TIOCEXCL + flock), so the two-writer case is refused outright — check
  `pgrep -fl ledwall`.

  **Signature B — port powers off (link lost).** 2026-08-17 16:07, with the
  panel on its GIF playlist, polling off, **nothing streaming at all**:

  ```
  .371  endpoint 0x87: status 0xe00002ed (transaction error): 0 bytes transferred
  .391  usb-drd1-port-ss@01200000: AppleUSBHostPort::cableChangeOccurred: powering off
  .476  terminateDevice: destroying 0x239a/80ca/0100 (Matrix Portal M4): hardware connection lost
  .494  usb-drd1-port-hs@01100000: AppleUSBHostPort::cableChangeOccurred: powering off
  .519  Granting 0mA wake and 0mA sleep based on override for port 2
  ```

  Both ports power off, the device is destroyed as "hardware connection lost",
  and — unlike signature A — it did **not** come back on its own; the ports
  stayed absent until a replug. No over-current/SMC event anywhere in the
  window, and no software correlate (idle GIF, ~0.2 duty, no poll, no serial
  writer). That is the cable, the connector, or the host port cutting power.
  Cheap test before touching code: swap the cable, then move to a different
  port or a powered hub.

  Two theories were held and **withdrawn**, both listed here because they
  survived a while on plausibility alone:
  - **`UsbExclusiveOwner` is a red herring.** `ioreg -p IOUSB -l -w0` shows
    `"UsbExclusiveOwner" = "pid …, MIDIServer"` on the Matrix Portal as the
    *steady state* (CircuitPython exposes USB-MIDI, CoreMIDI claims it), with
    Chromatik running or not, while the ttys work fine.
  - **Panel current is real but reproduces nothing.** The SMC logged six
    `handleSMCOverCurrentEvent() port:1` lines in the first 15 s of a
    duty-0.59-0.72 video stream — and that stream then ran 6.5 min at 30 fps
    with zero drops. A duty-0.06 control (80 s) and a duty-0.49 video (80 s)
    logged none, and signature B happened at ~0.2 duty.

  To classify the next occurrence:

  ```sh
  log show --last 15m --style compact --predicate 'senderImagePath CONTAINS \
      "IOUSBHostFamily" OR eventMessage CONTAINS[c] "overcurrent"'
  # cableChangeOccurred / hardware connection lost -> signature B (physical)
  # nothing at port level                          -> signature A (host-side)
  #   ls /dev/cu.usbmodem*; ls -d /Volumes/CIRCUITPY   # did it self-heal?
  ```

  `--max-duty 0.25` plus a 2 A+ supply remains insurance for long unattended
  runs; on this evidence it is not a fix for either signature.
- **`[opc] client connected` never appears** → check Chromatik's log
  (`~/Chromatik/Logs/`). `Network output is disabled due to license
  restrictions` means the loaded model exceeds 1,000 points — use the provided
  project/fixture at 32×16, or buy Lite for 64×32.
- **`address already in use`** → another bridge instance is holding :7890.
- **`Read-only file system` when syncing GIFs** → an unplug (or any dirty
  unmount) leaves the board presenting its flash write-protected;
  `diskutil info /Volumes/CIRCUITPY` shows `Media Read-Only: Yes` and
  `storage.getmount('/').readonly` is `True` on the device. Replugging does
  **not** fix it. Reset the board instead:
  ```sh
  diskutil unmount /Volumes/CIRCUITPY
  # then on the console port: Ctrl-C, and
  #   import microcontroller; microcontroller.reset()
  ```
  It remounts writable within a second or two. Playback and the buttons are
  unaffected while read-only — only host writes fail.
  A second cause with the same host symptom — but `readonly` **False** on
  the device — was a boot race fixed 2026-08-25: the boot-time association
  ran ~1.5 s after reset, before USB enumeration finished, so
  `usb_connected` still read False and `code.py` remounted `/` writable,
  write-protecting the USB drive for the session. The association now waits
  for `usb_connected` or `USB_SETTLE_S` (8 s): attached, the flag flips in
  ~2 s and `srv: flash is host-owned (USB attached); server off` prints
  then; on wall power the 8 s window is spent dark before association.
- **Stopping the bridge** → Ctrl-C in its terminal is the only clean stop; the
  launcher deliberately restarts the bridge on any *nonzero* exit, so killing
  the Python child alone makes it respawn. If the terminal is gone:
  `pkill -f run-bridge.sh && pkill -f 'ledwall '` (supervisor first).
- **Panel frozen** → last received frame persists by design; check bridge
  stats for `in 0.0 fps` (sender stopped) vs serial errors (launcher restarts
  automatically).
- **Buttons don't switch patterns** → they only act in GIF mode: stop the
  bridge and wait 3 s. Check the console for `gif: N in playlist` (N must be
  > 1; a single `/play.gif` has nothing to switch to) and for
  `gif: cannot play …` on a corrupt file. Presses register on release-to-press
  edges, so a stuck/held button steps exactly once.
- **Colors/orientation wrong** → fixture wiring is row-major top-left;
  `byteOrder` in the `.lxf` is `rgb`. Adjust there, not on the device.
- **Panel dark on wall power** → no battery: it must stay plugged into 5 V.
  If it *is* powered and dark, check the onboard NeoPixel: blinking yellow =
  safe mode from a brown-out during panel inrush — use a 5 V/2 A+ adapter and
  a data-rated cable, then press RESET. Steady/off LED with a dark panel:
  reconnect to the Mac and read the serial console.
- **Server mode does nothing on wall power** → read the `srv:` lines at
  startup. `srv: MATRIX_LED_SERVER unset` = no key in `settings.toml`.
  `srv: no CIRCUITPY_WIFI_SSID …` = credentials missing. `srv: wifi
  unavailable (…)` = the AP refused us, the ESP32 did not answer, or `/lib`
  has no `adafruit_esp32spi` — server networking is then off until the next
  reset, by design (the board must never spend show time retrying).
- **Server mode does nothing with the Mac plugged in** → that is the design:
  `srv: flash is host-owned (USB attached); server off`. The host owns
  CIRCUITPY while enumerated, so the device cannot cache a download. Unplug
  from the Mac, power from the wall adapter, and it connects at boot, before
  the first frame.
- **Panel keeps showing an old loop** → the etag matched, so the server
  believes nothing changed: check `curl -I http://<LB_IP>:8080/p/<geometry>/current.gif`
  against `/server.etag` on the board. Delete `/server.etag` (see Device
  maintenance) to force a full refetch.
- **`srv: bad download (N of M bytes)` / `srv: refusing N bytes`** → the
  transfer was truncated, the body was not a GIF, or the bake exceeded the
  700 KB flash budget. The previous `/server.gif` keeps playing and the bake
  retries on the not-taken ladder (`srv: bake not taken; retry in Ns` — a
  flat 10 s while connects keep succeeding); nothing on flash is left
  half-written.
- **The loop used to hitch every 10 s** → that was the poll, and it is gone.
  The device is single-threaded: `adafruit_esp32spi` calls block, so any
  network work freezes the render loop. **Measured on hardware 2026-08-17: a
  `304` froze it 447-496 ms** — ~15 SPI command round trips per conditional
  GET, every 10 s (~4.4% of wall time). The replacement holds `GET /stream`
  open and, between frames, spends **one** SPI round trip checking the socket
  (an `_available()`-gated read — **1.4 ms measured**, every 1 s; see the
  hardware-truths entry below for why it is not a `settimeout(0)` read). What
  still blocks, and how much:
  - a stream (re)connect — ~350-450 ms, printed (`srv: stream open, N ms`);
    happens at boot, after a `NEW`/`BYE`, at the server's 10-minute cap, and
    on failures — not on a cadence;
  - a `NEW`'s fetch+install — the download's black+progress-bar window;
  - nothing else: `PING`s cost one probe like any other tick.

  History that shaped this: the player used to `gif.deinit()` for *every*
  poll and restart at frame 0 (fixed first — a `304` left the decoder at its
  position, verified `gif: playing` printed once over 2.5 min); an idle
  backoff ramp was tried and reverted because it pushed bake discovery past
  15 s. The stream removes that trade: discovery is one round trip after
  publish, and the steady cost is a probe. Each `gif:` line reports the
  longest single decode+blit in its window, the worst overrun of a frame's
  scheduled gap (which is where any stall shows up, service work included),
  and free heap (`gif: 20.1 fps, worst frame 15 ms, worst gap +4 ms,
  57072 B free`) — measured 2026-08-17 on a held stream: decode+blit a flat
  **15-16 ms**, worst gap **+4-12 ms** over minutes of quiet hold (+12 ms is
  a full GC), a reconnect charging its ~50 ms to exactly one gap. A visible
  pause is never the decoder.
- **A long pause a few seconds after the panel starts playing** → that was
  association, and it is fixed. `esp.connect_AP` blocks **~6.5-11 s** and the
  first HTTP exchange on a fresh session up to **3.9 s** (versus single-digit
  ms for every stream probe after it) — and the retired poller scheduled all
  of it for 5 s *after* the carousel had started, i.e. a ~15 s freeze in the
  middle of a running animation. The network now comes up at boot, before the
  first frame: association, the stream connect, and — when the cached bake is
  stale — the `NEW`+install all land while the panel still reads as booting.
  With USB attached it costs nothing (`srv: flash is host-owned (USB
  attached); server off` prints ~2 s in, once enumeration lets
  `usb_connected` read True, and playback begins immediately).
- **Free heap counts down, then jumps back up** → normal. Playback allocates
  ~81 B/frame that only a full collection reclaims (measured 6816 B per 5 s at
  16.7 fps, wrapping ~every 60 s with no visible pause: `worst frame` stayed
  15 ms across the collection). After a `NEW`'s fetch, `srv_fetch`'s
  `gc.collect()` resets the sawtooth; steady stream probes do not allocate.
- **A failed connect freezes much longer than a good probe** → the socket
  timeout bounds it: `HTTP_TIMEOUT_S` (3.0) per attempt, and `adafruit_requests`
  retries a fetch once on top, so the worst case is ~2×. Measured
  10.9 s at the old 5 s timeout; it is now 3.0 s.
- **`OutOfRetries: Repeated socket failures` used to kill `code.py`** → it is
  not an `OSError`, so it escaped `srv_fetch`'s `except` tuple: the panel froze
  on its last frame until a power cycle (`Code done running`). Both `srv_fetch`
  and `srv_connect` now catch `Exception` — no network fault may cost more than
  one skipped fetch; `stream_connect` catches everything for the same reason.
- **Hardware truths under the raw stream socket** (probed on-device
  2026-08-17 — CircuitPython 9.2.8, NINA 1.2.2, bundle-pinned `.mpy`s — and
  re-probed 2026-08-25 on 10.2.1 frozen modules, same NINA; all three found
  by the probe-first rule, none by reading source — `boards/matrixportal-m4/probe_socket.py`
  is that probe, kept re-runnable for the next firmware or NINA update):
  - `sock.connect(("192.0.2.159", 8080))` **fails outright** —
    hostname-mode `socket_open` dies at the SPI layer (`BrokenPipeError:
    Expected 01 but got 00`) on this NINA firmware. Resolve first:
    `pool.getaddrinfo(host, port)[0][4]` → packed IP (2 ms), which is the
    path `adafruit_requests` always took — why fetches never hit this.
  - `recv_into` on a `settimeout(0)` socket **spins forever** — the 9.x
    bundle predates upstream's `timeout == 0: break`. Hence the client keeps
    the 3 s timeout as a bound and gates every read on `_available()`; with
    bytes already buffered, `recv_into` returns without waiting via its
    `num_read > 0` break. The 10.2.1 frozen esp32spi has the upstream fix —
    re-probed: returns 0 in 2 ms — so the gate is defensive there, not
    load-bearing, and `_available()` survives at the same 1.36 ms/call.
  - The quiet-hold path (`n == 0`, no event) executed for the first time ever
    only after the livelock fix — and immediately raised a latent
    `NameError`: `stream_service` assigned `srv_last_rx` without declaring it
    global. A code path that has never run is a code path that has never been
    tested, however trivial it looks.
- **Watching the server link with the console attached** → it is normally
  off while USB is connected (the host owns the flash). Set
  `MATRIX_LED_POLL_ON_USB = "1"` in `settings.toml` and the stream runs anyway
  with installs refused: a stale cache then cycles `srv: stream NEW`,
  `srv: 200 with a new bake; not installing (host owns flash)`,
  `srv: bake not taken; retry in 10s` on the ladder, printing connect and
  `NEW`-handling times. Nothing is written to host-owned flash. Remove the
  key when done.
