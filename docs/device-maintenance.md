# Device maintenance

- **Update `code.py`**: the repo copy is **not** what goes on a board. The M4
  compiles `code.py` into the same 192 KB heap its gif decoder needs ~24 KB of,
  and comments and docstrings are heap: measured 2026-10-25, the 66493-byte
  build raised `MemoryError: memory allocation failed, allocating 24024 bytes`
  in `gifio.OnDiskGif` on every slot, hard boot and soft reload alike, and
  dropped to the REPL — dark, off the network, USB-only recovery. The same
  source stripped (34400 bytes) plays at 16.7 fps. Since 0.24.0 the M4 does
  not compile its program at all (next bullet): `boards/matrixportal-m4/app.py`
  is the firmware, `code.py` a loader, and the cable path is three files:
  ```sh
  python3 -m ledwall.firmware boards/matrixportal-m4/app.py > /tmp/app.py
  scripts/mpy-cross.sh -o boards/matrixportal-m4/m4app.mpy /tmp/app.py
  cp boards/matrixportal-m4/m4app.mpy /Volumes/CIRCUITPY/m4app.mpy   # first: code.py auto-reloads on write
  python3 -m ledwall.firmware boards/matrixportal-m4/code.py boards/matrixportal-m4/m4app.mpy > /Volumes/CIRCUITPY/code.py && sync
  ```
  Over USB the Mac owns the flash, so the loader cannot write `/m4app.mpy`
  itself (it runs whatever is there), and cannot add `CIRCUITPY_PYSTACK_SIZE`
  to `settings.toml` either: on a fresh board put `CIRCUITPY_PYSTACK_SIZE = 4096`
  in `settings.toml` by hand. (The S3 still takes
  `python3 -m ledwall.firmware boards/matrixportal-s3/code.py`.)
  `ledwall/firmware.py:strip_source` removes comments and docstrings and
  nothing else, and compiles the result before returning it. CircuitPython
  auto-reloads; no reset needed. **Both boards update themselves** (the S3
  since 0.22.3): `fw_check()` asks `GET /firmware/<geometry>/code.py` with
  the ETag it installed last, 30 s after its first successful connect and
  hourly after that, verifies length and Adler-32 over the bytes it wrote,
  keeps the old file as `/code.py.bak` and hard-resets into the new one. A
  build that cannot reach a healthy state (30 s of frames on the panel) three
  boots running is rolled back by `boot.py` (`nvm[3]` on both boards).
  **Rebuilding the image is therefore how a board gets new firmware**; the
  cable is the M4's recovery path. The S3's is `deploy.sh push` over its web
  workflow, which also outlives a `code.py` that dies at import: push drops
  `/code.etag` first, so the board's next check puts the image's build back
  over whatever was pushed. `boot.py` itself is never served — changing it is
  a `push boards/matrixportal-s3/boot.py` (it runs on the next hard reset).
- **Heap layout, not just heap size** (2026-10-26, cause found 2026-11-02):
  stripping is not enough on its own. Every 0.16.x M4 build (0.16.0–0.16.6,
  35.5–36.3 KB stripped) failed the first `gifio.OnDiskGif` after boot on
  this board: `MemoryError … allocating 24024 bytes` with 90–101 KB free, so
  the panel parked on black. Neither moving the first open ahead of the
  network nor reserving a block at the top of the file fixed it reliably, and
  0.16.7 went back to 0.15.0's `code.py` (35,289 B stripped). **The cause is
  the compiler.** CircuitPython interleaves its parse tree with the bytecode
  it emits, so after a source import the heap is a sieve. Measured under a
  192 KB heap with the unix MicroPython port and the hardware stubbed
  (`scripts/m4-heap-probe/probe.py`, 2026-11-02):

  | the firmware imported as | free after import | largest free block | largest block, switching gifs |
  |---|---|---|---|
  | source (`code.py`, 35,289 B stripped) — until 0.23.x | 138 KB | **25 KB** | 6 KB |
  | `.mpy` (16.5 KB) | 138 KB | **130 KB** | 84 KB |
  | loader `code.py` + `.mpy` as `m4app` — 0.24.0 | 133 KB | **95 KB** | 79 KB |

  One hole of 25 KB for a decoder that wants 24,024 B in one piece: that is
  why 0.3–1 KB of extra source moved the holes and broke every 0.16.x build,
  and why a scene changing gifs every 30 s used the hole up after 5–8
  switches (2026-11-03). **Since 0.24.0 the M4 runs its firmware
  precompiled.** `boards/matrixportal-m4/app.py` is the program; the image
  build runs mpy-cross (Adafruit's 10.2.1 binary, pinned by digest in
  `visualsgen/Dockerfile`) on the stripped source, and `GET /firmware/64x32/code.py`
  serves `code.py` — a ~130-line loader — with the `.mpy` appended as comment
  lines (`ledwall.firmware.m4_bundle`; comments cost the lexer nothing). The
  loader writes that blob to `/m4app.mpy` when it differs, `gc.collect()`s,
  and imports it; nothing else about the OTA changed (one file, one ETag,
  `code.py.bak` and `boot.py`'s rollback as before). A loader that cannot
  run the app — no `.mpy`, an `.mpy` from the wrong CircuitPython, a crash in
  the app at any point — resets when a `code.py.bak` exists, so three such
  boots roll back (TODO 15 for that class). **The Python stack**: the
  loader's frame sits under the app's for the whole run, and the app's
  requests/esp32spi chain was measured within one frame (`run_gif`, ~90 B) of
  CircuitPython's default 1536-byte pystack. So the loader adds
  `CIRCUITPY_PYSTACK_SIZE = 4096` to `settings.toml` once when the file names
  no size — new file written whole, then swapped, with the half-done swap
  repaired on the next boot before anything reads the credentials — and
  resets (the size is read at boot). Costs 2.5 KB of heap; a size the owner
  set is left alone. **Run the probe before shipping an M4 firmware
  change**, and keep the board's CircuitPython and the mpy-cross pin
  together: a `.mpy` from another major does not load. The server still
  reads `X-Gif-Error` (`status.gif_error`) if a board sends it; this firmware
  does not. See `docs/operations/incident-2026-10-26-m4-black-heap-fragmentation.md`.
- **A switch answered with black gets one reload** (server-side, 2026-10-28):
  the same heap also fails *later*, on 0.15.0's firmware. After 30 min to 3 h
  parked on black (HomeKit / the scene automation turning it off), the next
  `gif`/`server` switch could not open the decoder. The board reconnected on
  black, and the sunset power-on left the M4 dark on 2026-10-27 and 10-28
  (gitops #1506). The firmware has already saved the requested slot to
  `nvm` when the open fails, so `run_show` now answers a fresh `*black`
  report to a `gif`/`server` line with one `reload`. The board boots into the
  saved slot with a fresh heap; measured on the wall 2026-10-28 23:58. The
  response carries `recovery` and `queued: [..., "reload"]`. This is once per
  show: a board that parks again after a fresh boot is a firmware problem
  for TODO 17, not something to loop on. No firmware change.
  It also fails without the long black: on 2026-11-03 a scene switching gifs
  every 30 s parked the M4 after 5–8 switches (2–4 min), three times in one
  evening. Scene steps reached `run_show` with no wait, so the reload never
  ran until scenes started waiting for landing (`docs/shows.md`). In a scene,
  "once per show" means once per step: at most one reload per dwell.
- **Serve firmware for a self-update**: `GET /firmware/<panel>/code.py` returns
  the `boards/` copy baked into the image, stripped as above, with an `ETag`,
  `X-Firmware-Adler32` and `X-Firmware-Bytes` over **the bytes it sends** (the
  board verifies its flash against them), and answers `If-None-Match` with a
  304 — so the image is the firmware's delivery channel, and rebuilding it is
  how a board gets new code. `GET /firmware` lists what the running image
  carries.
- **Restart a board without walking over**: `POST /p/<panel>/reboot` relays a
  line down the held `/stream`. The default (`{"hard": false}`) is `reload` —
  `supervisor.reload()`, `code.py` again in place, `boot.py` untouched, back in
  ~2 s. `{"hard": true}` is `reboot` — `microcontroller.reset()`, the full
  power-on path, so **this is the one that re-runs `boot.py`** (and exercises
  the rollback counter) — ~6 s. Either way the server waits for the board's own
  reconnect before answering `200`; a `202` means it has not come back yet.
  `GET /p/<panel>/status` carries `firmware: {running, available, current}` —
  `running` is the ETag the board reports in `X-Firmware` on every connect, so
  a board still on the previous build is visible rather than assumed.
  `POST /p/<panel>/firmware {"check": true}` brings its hourly check forward,
  and answers without relaying anything when it already runs this build.
- **Update `boot.py`**: requires a hard reset to take effect. `sync`, then
  **eject the volume** (`diskutil unmount /Volumes/CIRCUITPY`), then press
  RESET (or run `microcontroller.reset()` from the REPL).
- **M4 serial console** (logs, `rx N fps` while streaming, `gif: N fps` while
  looping from flash): first CDC port at 115200,
  e.g. `screen /dev/cu.usbmodem101 115200`. The data channel enumerates as the
  second port (`…103`). The S3 intentionally exposes only its data CDC port;
  see its USB endpoint constraint above.
- **Change the playlist**: the server owns `/gifs` on both boards — the Slots
  tab, `POST /p/<panel>/gifs`, `DELETE /p/<panel>/gifs/<name>` (the board must
  be on wall power and holding its stream). The serial console prints
  `gif: carousel = …` / `gif: playing /gifs/NAME.gif` on every switch.
- **Force a carousel position without pressing buttons** (handy for testing):
  on the console port, Ctrl-C into the REPL, then
  ```python
  import microcontroller; microcontroller.nvm[2] = 3   # 0=black, 1=server, 2+=gifs
  ```
  and Ctrl-D to soft-reload. The console then prints which slot it opened.
  (Index 1 means the first gif when no `/server.gif` is cached.)
- **Turn a panel dark.** `POST /p/<panel>/show {"kind": "black"}` on either
  board now: one CTL line down the held stream, one `nvm` byte, and only when
  the slot actually changes. Nothing is written to flash, so this is the
  cheapest thing either panel can be asked to do, and it is how a scene should
  end a night. The M4 gained it with the firmware that reports `X-Slots`
  (2026-10-25); before that its line handler knew only `PING`/`NEW`/`BYE` and
  the server refused the kind outright (400, "no control channel") rather than
  queueing a line into the void. The **DOWN button** still walks the carousel
  to slot 0, and `nvm[2] = 0` from the REPL does it over USB.
- **Point a board at the cluster**: add `MATRIX_LED_SERVER =
  "http://192.0.2.159:8080"` to `/Volumes/CIRCUITPY/settings.toml` — the
  bare origin, identical on both boards, because each firmware appends its own
  `/p/64x32/` or `/p/64x64/` prefix derived from its `WIDTH`/`HEIGHT` (the file
  that already holds the WiFi credentials; it is gitignored on purpose — the
  repo carries no copy). Unset means "local playlist only", printed once at
  startup.
- **Force a refetch of the server loop**: on the console port, Ctrl-C into the
  REPL, then
  ```python
  import storage, os
  storage.remount("/", readonly=False)   # only works on wall power
  os.remove("/server.etag")              # and /server.gif to start from nothing
  ```
  and Ctrl-D. The next poll (≤10 s) downloads unconditionally.
- **Watch server mode**: every `srv:` line on the console — `srv: new gif, N
  bytes, etag …` on a fresh bake, `srv: http 503` / `srv: fetch failed …` on a
  bad fetch, `srv: … server off` when it has given up for the session.
- **Flash went read-only** (after an unplug, `cp` fails with `Read-only file
  system`): see Troubleshooting — replugging does not clear it, a reset does.
- **Restore the original weather display** (full pre-project snapshot,
  checksum-verified):
  ```sh
  rsync -rt --exclude='.fseventsd' --exclude='.Trashes' \
      ../backups/CIRCUITPY-20260815/ /Volumes/CIRCUITPY/
  ```

## Firmware versions — three layers, one deliberate hold (2026-08-25)

| Layer | Running | Latest | How it updates |
|---|---|---|---|
| UF2 bootloader | v4.0.0 | v4.0.0 | MATRIXBOOT → drag `firmware/update-bootloader-…uf2` |
| CircuitPython | 10.2.1 | 10.2.1 | MATRIXBOOT → drag the CP `.uf2` (CIRCUITPY filesystem survives) |
| NINA (ESP32 WiFi) | **1.2.2** | 3.3.0 | esptool through a passthrough — held, below |

The first two were brought current 2026-08-25 (from `v1.23.1-adafruit.1` and
9.2.8; MATRIXBOOT is reachable hands-free via
`microcontroller.on_next_reset(microcontroller.RunMode.UF2)` + `reset()`).
Rollback set: the 9.2.8 UF2 in `../firmware/` (downloaded, see `firmware/README.md`), the 9.x bundle in
`../bundles/`, and `../backups/CIRCUITPY-20260825-pre10x/` — the
byte-verified pre-upgrade tree, old bootloader string included. 10.2.1
freezes the whole client stack, so `/lib` is empty — pinning notes in
[Server mode](server-mode.md#server-mode-k8s).

**NINA stays on 1.2.2 — a decision, not neglect.** It is the ancient factory
image (both this board and the 2025 one shipped with it), and everything
[3.3.0](https://github.com/adafruit/nina-fw/releases) offers misses this
project's traffic profile:

- TLS/cert modernisation → we speak plain HTTP to a pinned LAN IP;
- the "no socket available" exhaustion fix (3.3.0's headline, nina-fw#77) →
  the client holds one socket for life (`socknum 0` on every probe) and
  already ladders reconnects. **Reopened 2026-11-10 (#35):** after a server
  restart the M4 stayed offline until reset by hand, which #77's leak of
  remotely closed sockets would explain but nothing has confirmed. Since
  0.31.0 the board hard-resets the ESP32 after 6 failed connects and reports
  it as `net=esp-reset xN last=…` in `X-Boot`: a `last=` naming socket
  exhaustion is trigger 3 below;
- hostname/mDNS work → sidestepped by the packed-IP resolve path;
- possible sustained-UDP robustness → unused; the ArtNet path was abandoned
  for USB serial because 1.2.2 wedges ([Why this exists](../README.md#why-this-exists)).

Against zero payoff, the risk is real: a ~6-year jump (1.2.2 → 1.7.7 →
2.0.0+adafruit upstream sync → 3.x) under a stack frozen and characterised
the same week — every number in `boards/matrixportal-m4/probe_socket.py`'s header and the
hardware truths below were measured against 1.2.2, on both CP 9.2.8 and
10.2.1. It is also the most invasive flash of the three layers.

**Upgrade NINA when any of these becomes true** — then it is the right move:

1. the board needs HTTPS or any public-internet fetch (the 1.2.2 cert bundle
   is hopeless);
2. WiFi ArtNet gets revived (`../artnet-for-circuitpython/`) — 2.x/3.x is
   the only candidate fix for the UDP wedge;
3. `srv:` logs ever show socket exhaustion.

Procedure for that day: flash the SerialESPPassthrough UF2 (Adafruit's
[Upgrading ESP32 Firmware](https://learn.adafruit.com/upgrading-esp32-firmware)
guide covers the MatrixPortal M4), `esptool write_flash` the release `.bin`,
re-flash CircuitPython, then run `boards/matrixportal-m4/probe_socket.py` as `code.py` and
diff its printed answers against its header — it exists precisely to
re-answer what a NINA change reopens.

## The boards' firmware versus the repo

Both boards run this repo's firmware. The `stream_service()` fix reached
the M4 on 2026-10-25, the first time the board was attached since it landed
(background: `docs/operations/incident-2026-09-04-s3-server-livelock.md`). The
M4's flash is not *byte*-identical to the repo and must not be: since 0.24.0
the program is `boards/matrixportal-m4/app.py`, and the board holds it
**precompiled** (`/m4app.mpy`, written by the loader `code.py` from the blob
the server appends to it), because a source import leaves the heap in pieces
too small for the gif decoder — see **Heap layout** in
[Device maintenance](docs/device-maintenance.md#device-maintenance) and
`docs/operations/incident-2026-10-26-m4-black-heap-fragmentation.md`.

One consequence to know before running any verification snippet in this repo:
`boards/matrixportal-m4/code.py` no longer matches `backups/CIRCUITPY-20260825-pre10x/`. That
byte-identity check was a bring-up safety net, and the mismatch on `code.py`
is now **expected**. Do not "fix" it by reverting.
