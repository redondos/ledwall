# On-board generative effects (fx)

Modality 4, S3 only: the board *computes* the picture instead of playing
or receiving one. Every `/fx/*.py` on flash is a carousel slot after the
gifs (UP/DOWN reach it like any other; the selection persists in nvm), and
needs no Mac, no server and no network. Added 2026-10-23. Three effects so
far, all built dark because these LEDs are bright — black floor, light
only on sparse moving structure:

| Module | What | Grid | Measured |
|---|---|---|---|
| `gray_scott.py` | reaction-diffusion on a 64×64 torus, chaotic band (F 0.018 / K 0.051): spots and arcs that crawl, split and merge and never settle | 64×64 | 9–13 fps |
| `ripples.py` | raindrop rings + slow travelling waves on black water, slope-lit | 64×64 | 14 fps |
| `aurora.py` | green→teal→violet curtains swaying low over black | 64×64 | 14 fps |

```sh
# USB attached (Mac owns the flash):
mkdir -p /Volumes/CIRCUITPY/fx && cp fx/*.py /Volumes/CIRCUITPY/fx/ && sync
# wall power (board owns the flash): over WiFi, with byte-for-byte readback
export S3_HOST=198.51.100.195 S3_WEB_PASSWORD=…
boards/matrixportal-s3/deploy.sh push                        # code.py + fx/*.py
boards/matrixportal-s3/deploy.sh push fx/aurora.py # one file
```

`code.py` auto-reloads on either write. The two paths are exclusive by the
flash-ownership rule: `push` with the cable in gets HTTP 409 and says so. A
pushed `code.py` does not stick: the board updates itself from the server
image, so about 30 s after it reconnects it installs the image's build over
it (see Device maintenance). Effects in `fx/` are not touched by that.

## Switching remotely: the control port, and the server relay

Two paths, one grammar. On the LAN, `code.py` listens on TCP
`MATRIX_CTL_PORT` (default **5002**) and takes one text line per connection:

```sh
echo list       | nc 198.51.100.195 5002   # ok 0:black 1:server 2:0-particles … 7:aurora *8:gray_scott 9:ripples
echo fx aurora  | nc 198.51.100.195 5002   # ok 7 aurora
echo next       | nc 198.51.100.195 5002   # also: prev | slot N | gif NAME | black | server | status
```

`*` marks the current slot. The port is polled once per frame exactly like
the frame port (`ctl_poll` beside `tcp_ready`), a connected client can hold
a frame for at most `CTL_TIMEOUT_S` (0.5 s), the choice goes to nvm like a
button press, and nothing is written to flash. Stream bytes still preempt
it.

From anywhere else — the web UI, hermes, a phone off the LAN — the same
words ride the led-visualsgen stream (server 0.4.0, 2026-10-23):

```sh
curl -X POST http://192.0.2.159:8080/p/s3/ctl -d '{"cmd":"fx aurora"}'
# 202 {"panel":"s3","queued":"fx aurora","streams":1}
# 409 when the board holds no stream (off, on USB, or mid-reconnect)
```

The board reports its carousel on every `/stream` connect (`X-Slots:
black:0:black server:1:server gif:2:rain *fx:7:aurora …`), the UI draws
one button per slot from `/status`, a click becomes a `CTL fx aurora` line
on the held stream, `stream_line` hands it to the same `ctl_apply()` the
port uses, the carousel moves, and the board drops the stream so its
reconnect re-reports with the new `*`. Wall power only, like everything on
the stream: on USB the board's server mode is off and the UI's row says so
with the 409. The port stays the right tool with the cable in.

## Knobs: tuning a running effect

Each effect declares what it wants in the UI — sliders `(min, max, step,
scope, help)`, text `(max, "str", help)`, choices `(options, "enum", help)`
and one-shot events `(options, "event", help)` in its `KNOBS` dict, see
[`fx/README.md`](../fx/README.md) — and nothing else knows anything about
it: the board, the server, the simulator and the UI all read that one
dict, so a new effect with a `KNOBS` block gets its controls for free.

```sh
echo "set aurora PEAK 220"  | nc 198.51.100.195 5002   # ok set aurora PEAK 220
echo "set ripples RAIN 2.5" | nc 198.51.100.195 5002   # ok … (applies when it runs)
echo "knobs"                | nc 198.51.100.195 5002   # ok aurora PEAK=220 GAMMA=1.6 …
echo "set lips SEQ kiss:2 bite" | nc 198.51.100.195 5002  # text: the rest of the line
echo "fire lips GESTURE kiss"   | nc 198.51.100.195 5002  # an event, every time it is sent
echo "unset aurora"         | nc 198.51.100.195 5002   # back to the module's defaults
```

`scope` says what a change costs the board: `frame` globals are read every
frame (nothing to do), `palette` ones re-run `palette()` on the live
Palette, `start` ones rebuild the state; text and choices are `frame`. A
`set` to the value already held does nothing (0.23.0: a scene step re-sends
its knobs, and a `start` knob re-sent froze `blink_eye` for ~15 s each
step). Overrides are sticky until reboot (`fx_knobs` in `code.py`;
re-applied each time the slot opens) and ride the next `/stream` connect as
`X-Knobs: aurora.PEAK=220 lips.SEQ=kiss:2%20bite …` (values percent-encoded:
text may hold spaces), so the server's mirror follows the board, not the
last click. Events are never sticky and never reported: `fire` calls the
effect's `state.event(KEY, VALUE)`, or waits for its `start()` when it is
not running yet. Over HTTP (server 0.5.0; text and events 0.23.0):

```sh
curl http://192.0.2.159:8080/fx                       # every effect's schema, in slider order
curl -X POST http://192.0.2.159:8080/p/s3/knob -d '{"fx":"aurora","knob":"PEAK","value":203}'
# 202 {"fx":"aurora","knob":"PEAK","value":205,"queued":"set aurora PEAK 205",…}
curl -X POST http://192.0.2.159:8080/p/s3/knob -d '{"fx":"aurora","reset":true}'
curl -o a.gif "http://192.0.2.159:8080/fx/aurora/preview.gif?PEAK=255&SPEED=2"
curl -X POST http://192.0.2.159:8080/p/s3/knob -d '{"fx":"lips","knob":"GESTURE","value":"kiss"}'
# 202 {…,"queued":"fire lips GESTURE kiss","fired":true} — does not stop a running scene
```

The server clamps, snaps to the step and casts before relaying (the
board only clamps and casts — step snapping in float32 produced
`3.000001`), so the `202` reports exactly what the panel runs. The
preview is the numpy simulator rendering 4 s of the effect with those
values, panel-sized; the UI's "tune" button beside each effect opens a
bottom sheet with one slider per number, a field per text, a select per
choice and a row of buttons per event, the preview above them, and
"Reset to defaults". In a scene step's sheet an event's button picks the
gesture fired when the step starts: `/show` sends settings as `set`, then
`fx NAME`, then events as `fire`; `fx NAME` for the effect already playing
keeps it playing (no reopen) and still reconnects for the landing report.

## Module contract

`fx/gray_scott.py` is the reference. `code.py`'s `open_fx` imports
the module, builds a `displayio.Palette(256)` through `palette(pal)`, a
`SIZE × SIZE` 8-bit `Bitmap`, and a `Group(scale=WIDTH // SIZE)`; `run_fx`
then calls `start(SIZE).frame()` once per frame and `bitmaptools.arrayblit`s
the returned `(SIZE, SIZE)` uint8 ndarray of palette indices into the bitmap.
Colourising and scaling happen in C (`display.refresh`, ~12 ms for a dirty
64×64), so **the ulab step is the whole frame budget**. `FPS` paces the loop;
`0` runs flat out. `SIZE` must divide 64. An effect that fails to import or
raises mid-run is dropped from the lap like an undecodable gif, and the
module is unloaded (`sys.modules` + `gc.collect()`) when the slot ends.

`gray_scott` runs at 64×64 with wrap-around edges, because nothing else keeps
it alive and moving (#1446): at 32×32 with the original "mitosis" parameters
it settled into a still border ridge by frame ~500, and no F/K on a 32×32
grid, fixed or wrapped, both stayed alive and kept moving over 8,000 frames;
a 64×64 torus at F 0.018 / K 0.051 did, 8/8 seeds over 20,000 frames in the
simulator. It keeps a death/stall check every 100 frames (`DEAD_V`,
`MOTION_MIN`, NaN-safe) as a backstop that does not fire in normal running;
a stall used to cost a visible restart every ~25 s. `WARMUP_S = 40` (the
pattern takes ~480 steps to form) keeps slot bakes past the seed rings.
`DU` is capped at 0.18: the explicit scheme goes to NaN above ~0.19, and on
the board a NaN raises in the `uint8` conversion and drops the effect.

## Simulating off-board

`ledwall/fxsim.py` runs the same modules under CPython + numpy: `ulab.numpy`
becomes a forwarding module (with ulab's `np.float` = float32 and friends),
`displayio.Palette` a 256×3 array, and the module's `time` a virtual clock
that advances 1/FPS per frame so a 10,000 fps simulation still animates at
board speed and seeded runs reproduce exactly.

```sh
uv run python -m ledwall.fxsim                       # every effect: luminance, peak, motion
uv run python -m ledwall.fxsim aurora --gif /tmp/a.gif --frames 300
uv run pytest                                        # tests/test_fx.py: the contract above, per effect
```

This is how aurora v1's black panel was diagnosed (mean luminance 0.4/255 —
a floor squared twice) and how a new effect should be tuned before it
goes anywhere near the board. It proves imports, shapes, dtypes, palette
ranges, darkness and motion; it cannot see the allocation rules or the
frame time, which only the board measures (next table).

## What the board can afford (measured 2026-10-23)

| ulab op, float32 | 32×32 (1,024) | 64×64 (4,096) |
|---|---|---|
| elementwise `+`/`*`, allocating | 0.85 ms | 3–5 ms |
| elementwise `+=`/`*=`, in place, on views | ~1 ms | ~1.5 ms |
| 5-point Laplacian via slices | — | 31 ms (`np.roll` version: 50 ms) |
| Gray-Scott step, allocating | 25 ms | 153 ms |
| Gray-Scott step, in place | 22 ms | — |
| `x[:] = ndarray` (ulab copies the RHS first) | 4 KB alloc | **250–340 ms** |
| `np.clip(S, 0, 255)` (16 KB result) | 4.4 ms | **300–400 ms** |
| cosine palette → RGB565 pack in ulab | — | 228 ms (never do this; use a Palette) |
| `uint8[:] = float_array` (dtype conversion) | — | 8 ms |
| `bitmaptools.arrayblit` | 0.4 ms | 1.6 ms |
| `display.refresh`, dirty, through `Group(scale)` | 12 ms | 12 ms |

Two consequences:

- **32×32 ×2 when the physics is heavy, 64×64 when it is light — unless
  32×32 cannot hold the behaviour.** The 2026-10-23 measurement was
  Gray-Scott at 20 fps only at 32×32, and that version is the one that froze
  (#1446); at 64×64 it runs 9–10.6 fps. The wave equation and the separable
  aurora fit at native 64.
- **The hot loop must not allocate anything large.** The *same* 22 ms
  step measured 82 ms inside `code.py` (and 101 ms in a REPL seeded with
  2,000 live objects): `a + b` allocates a fresh array, and MicroPython's
  allocator scans its allocation table past every live and dead block ahead
  of the free run, so the cost of each ulab op depends on heap history, not
  on the math — and at 16 KB (one 64×64 float array) a single allocation
  was the whole 300 ms frame of `ripples.py`'s first version (1.3 fps).
  Three false leads were measured and rejected on the way to that: float32
  denormals (tiny × tiny costs the same as normal × normal), PSRAM vs SRAM
  placement (all arrays live in PSRAM; speed still varied 3×), and
  per-frame `gc.collect()` (1 ms on an empty heap, **40 ms** with code.py's
  live objects). The rules that came out, all in `ripples.py`'s docstring:
  in-place operators (`+=`, `-=`, `*=`, `**=`) on scratch arrays allocated
  once in `start()`, applied to views too (`Li += a[2:, 1:-1]`); **no
  ndarray on the right of a slice assignment** — `T[:] = a` copies, write
  `T *= 0.0; T += a`; no `np.clip` — clamp with in-place math (ripples uses
  `s/√(1+s²)` via `**= -0.5`) or bound the field by construction (aurora);
  scalar fills `S[:] = 0.0` are fine and dtype conversions range-check rather
  than wrap. **Do not convert a whole 64×64 float field with one
  `idx[:] = S`** (2026-10-27): it allocates its 4.3 KB `uint8` result in a
  single block, and in most starts of `gray_scott` that one request cost
  ~250 ms *every frame* — 3–4 fps — while the same file ran at 12 fps in the
  others. Free memory sat flat in the slow starts and fell ~9 KB a frame in
  the fast ones (a `gc.mem_free()` trace), which is what a full collection
  per frame looks like; the collection is inferred, not observed. Converting
  eight rows at a time through views
  bound once in `start()` (`for dst, src in chunks: dst[:] = src`, 512 B
  temporaries) made 4 of 4 starts hold 9–10.6 fps. `ripples` and `aurora`
  use the same single conversion and do **not** show it: four `ctl fx` starts
  each (2026-10-27) held 14.0–14.6 fps with no slow start, so it is not a
  rule that every effect needs chunking — measure across starts, since one
  start looks like the other until it doesn't. (`gray_scott`'s fps also read
  9.4–10.8 in a 60 s carousel-started capture and 11.4–12.8 in the four
  `ctl` starts; the gap is unexplained.)
  Likewise `L[1:, :] += a[:-1, :]` (subscript form) costs 11.7 ms in the REPL;
  `x += y` on a view bound to a variable 0.4–0.8 ms in `code.py`. Small allocations
  (64-float rows, slice objects) cost nothing measurable. Also: ndarrays have
  no `<<`/`|`, and `memoryview[:] = ndarray` is unsupported (`tobytes()`
  works). And because a flat-out effect starves the VM's background tasks,
  `run_fx` always sleeps `FX_YIELD_S` (4 ms) a frame — without it the web
  workflow, this board's only console, stopped answering.

## Ideas that fit this budget

Fields with a handful of in-place ops per step: plasma (`sin` of precomputed
coordinate grids, ~20 ms at 32×32), fire (shift + blur + decay), cyclic or
Life-like cellular automata, and palette cycling (rewriting 256 Palette
entries is free motion on top of a slow field). Anything per-particle in
Python is out: 4,096 pixels at ~1 µs per ulab element is the ceiling, and a
Python-level loop is ~100× slower still.
