# Writing an on-board effect

Everything in this directory runs **on the MatrixPortal S3** (CircuitPython
10.3, ulab, ~2 MB free, no FPU worth the name), one file per effect, one
carousel slot each. The same file also runs under CPython + numpy through
`ledwall/fxsim.py`, which is how you look at it, tune it and test it before
it gets near the panel. This page is the whole contract; `tests/test_fx.py`
enforces the checkable parts of it on every file here.

**You can deploy one of these from outside the repo** (0.8.4):
`PUT /fx/<name>.py` validates the module under the simulator and then writes
it to the board's flash over CircuitPython's web workflow. The board re-scans
`/fx` on every carousel lap, so it appears as a slot within seconds, with no
reboot and no USB. That is the path hermes uses, and the reason to prefer an
effect over a live script: **an effect is on the board**, so it keeps playing
with the server deleted, the pod rescheduled or the WiFi down. A live script
dies with its stream.

What the validator refuses, before anything is written (`422`, naming the
rule): a module that will not import; `SIZE` that does not divide 64; a
missing `palette`/`start`; a malformed `KNOBS` row; a frame that is not
`(SIZE, SIZE)` uint8; mean luminance outside 1..85; a peak under 64; fewer
than 90 % of frames differing; a palette with no true black; and any knob that
breaks rendering at either end of its slider. What it *cannot* check is the
allocation budget below — numpy allocates a temporary for every operation, so
the simulator cannot see what ulab would do. The board is the only honest test
of that, and it contains its own failure: `run_fx` drops an effect that raises
and unloads the module, like an undecodable gif.

The simulator is **exactly** ulab's surface, not numpy's (0.8.5): anything
`ulab.numpy` does not have raises `AttributeError` here rather than quietly
working. The trap that earned this is `np.abs` — ulab has no top-level `abs`
(only `carray.abs`, for complex arrays), so an effect using it imports, passes
every check, and then dies on the panel, where a failed effect is silently
dropped from the carousel. Also absent and worth knowing: `hypot`, `outer`,
`newaxis`, `pi`, `random`, and fancy indexing. `arctan2`, not `atan2`.

## The contract `code.py` drives

```python
"""One line saying what it looks like.

Then your notes, in markdown: how it is computed, what each knob does to
the picture, what the measured cost is, what you tried that was too slow.
The UI shows them in the tune sheet under "how it works" and `GET /fx`
returns them as `notes`, so the explanation ships with the effect instead
of living in someone's head. `aurora.py` and `ripples.py` are the pattern
to follow.
"""
from ulab import numpy as np

SIZE = 64        # grid side; must divide 64 (32 → Group(scale=2))
FPS = 0          # frame pacing; 0 = flat out (code.py still yields a sliver)
WARMUP_S = 15    # optional: board seconds before it looks like itself

KNOBS = {...}    # what the UI may change at runtime; see below

def palette(pal):      # fill a displayio.Palette(256): pal[i] = 0xRRGGBB
    ...

def start(size):       # allocate everything once; return an object with
    return State(size) #   .frame() -> (size, size) uint8 ndarray of palette indices
```

`open_fx` imports the module, calls `palette()` once, `start(SIZE)` once,
then `run_fx` calls `.frame()` per frame and `bitmaptools.arrayblit`s the
result into a 256-colour `Bitmap`. Colourising and scaling happen in C
(`display.refresh`, ~12 ms), so **your `frame()` is the entire budget**:
a 64×64 effect at 10 fps gets ~85 ms of ulab per frame. An effect that
fails to import, or raises in `frame()`, is dropped from the carousel like
an undecodable gif and its module is unloaded — nothing else breaks.

`WARMUP_S` is read only off the board: when the server bakes the effect
into a loop for a flash slot (`POST /p/m4/gifs {"fx": NAME}`, the M4's only
way to play an effect), it runs the effect that many seconds at its own
pace (`FPS`, or 12 for flat out) before the first frame it keeps. Set it
when the first seconds are a seed rather than the picture: `ripples` needs
~15 s for the water to fill, and hermes' `cyclic` (on the server) 20 s for
its spirals to form.
Without it a bake warms up for 3 s; a request's `warmup` overrides both.
A number of seconds, 0–60, or the push is refused.

## Dark by construction

These LEDs are bright and the panel lives in a bedroom. The mean luminance
of a frame should sit in the low tens out of 255 (aurora ≈ 10, ripples ≈ 4,
gray_scott ≈ 18); the test accepts 1–85. Get there with the **palette**, not
by dimming the maths: the index with "nothing here" (calm water, dead
reaction, empty sky) must map to `0x000000` so dead area is *off*, and the
level curve should have a gamma floor (`v ** GAMMA`, GAMMA 1.4–2) so the
first few levels are nearly black. One shaping stage per quantity — aurora
v1 squared both the field and the palette and read as black (mean 0.4).

## Allocation rules (measured; `docs/fx.md` → "What the board can afford")

- Preallocate every full-grid array in `start()`; in `frame()` use only
  in-place ops on them: `A *= x`, `A += B`, `A **= -0.5`, slice views.
- `A = A * 2` allocates 16 KB at 64×64 and fragments the heap; a few hundred
  frames later the effect dies with `MemoryError`. Not in `frame()`.
- `x[:] = ndarray` copies the RHS first: 250–340 ms at 64×64. Use the
  `+=`/`*= 0.0` idiom. A float → `uint8` conversion (`idx[:] = F`) is the one
  copy you want and it range-checks, so keep values in 0..255 — but at 64×64
  do it in 8-row chunks through views bound once in `start()`: one 4.3 KB
  result cost ~250 ms every frame in most starts of `gray_scott` (looks like
  a garbage collection per frame; `docs/fx.md`).
- No `np.clip` at 64×64 (300–400 ms). Soft-clamp in place:
  `g·I / sqrt(1 + (g·I)²)` as in aurora, or rely on a bounded formula.
- Row/column vectors (64 floats) are cheap to allocate; do your trig there
  and broadcast, as aurora does.
- `np.max` / `np.sum` are full passes: fine every N frames, not every frame.
- `random` and `math` are fine per frame; `time.monotonic()` is the clock.
  Under the simulator `time` is a virtual clock that advances 1/FPS per
  frame (or 1/12 s when FPS = 0), so time-driven effects animate and
  seeded runs reproduce.

## Knobs: what the UI exposes

Every tunable the effect wants on a slider is a module-level global with a
row in `KNOBS`. Nothing else is exposed; the UI, the server, the simulator
and the board all read this one dict. Types are inferred from the default
(`int` or `float`; tuples and bools cannot be knobs).

```python
KNOBS = {
    # KEY: (min, max, step, scope, help) — the default is the global itself
    "PEAK":  (40, 255, 5, "palette", "brightest channel value"),
    "GAMMA": (1.0, 2.5, 0.1, "palette", "level curve; higher = darker floor"),
    "DAMP":  (0.95, 0.999, 0.001, "frame", "energy kept per step"),
    "SIZE_X": (1, 4, 1, "start", "...needs the state rebuilt"),
}
```

`scope` tells the board what a change costs, and so what it must redo:

| scope | the global is read… | after `set` the board… |
|---|---|---|
| `frame` | inside `frame()`, every frame | does nothing; the next frame sees it |
| `palette` | inside `palette()` only | calls `palette(pal)` again on the live Palette (one pass over 256 entries) |
| `start` | inside `start()` / `__init__` | rebuilds the state with `start(SIZE)` (a full reallocation; keep these few) |

A knob in `frame` scope must therefore be read from the module global on
every frame — don't copy it into `self` in `__init__` (that silently makes
it `start` scope, and the test for it will fail). Keep ranges honest: the
whole slider should produce something you'd leave on. The test sets each
knob to its `min` and `max` and requires `frame()` to keep returning valid
indices, so a range that overflows the palette (`uint8[:] = …` raises on
values outside 0..255) fails here, not on the panel.

Changes are **sticky until the board reboots**: `code.py` keeps the
overrides per effect and re-applies them each time the slot opens, and
reports them back to the server (`X-Knobs:` on the stream request) so the
UI shows the real state. `unset NAME` restores the module's defaults.

## Control grammar (port 5002 and the server's `CTL` relay)

```
set NAME KEY VALUE     # clamp to the KNOBS range, apply per scope
unset NAME [KEY]       # back to defaults, one knob or all
knobs                  # ok NAME KEY=VALUE ... for the running effect
```

## Working loop

```sh
uv run python -m ledwall.fxsim NAME                  # luminance, peak, motion
uv run python -m ledwall.fxsim NAME --gif /tmp/x.gif # watch it
uv run python -m ledwall.fxsim NAME --set PEAK=220   # with a knob
uv run pytest tests/test_fx.py                       # the contract, per file
cp fx/NAME.py /Volumes/CIRCUITPY/fx/                 # it is a slot on next boot
echo "fx NAME" | nc -w 3 198.51.100.195 5002         # and switch to it
```

From anywhere that can reach the server — which is the only loop hermes has —
the same cycle is three calls:

```sh
curl -T NAME.py -H 'Content-Type: text/x-python' $S/fx/NAME.py   # 200 {checks,…} or 422
curl -s $S/fx/NAME/preview.gif?WIDTH=8 -o /tmp/x.gif             # look at it
curl -s -X POST $S/p/s3/show -d '{"kind":"fx","name":"NAME","wait":8}'
```

The `200` carries `checks`: the measured `mean_lum`, `peak` and `moving` the
validator saw, plus `board: "created" | "replaced"` — the board's own answer,
after the source was read back and compared byte for byte. `DELETE /fx/<name>`
removes it from the board and the server; the effects baked into the image are
`409` (change them in the repo and rebuild).

Then watch the board's `fx: NAME …` frame-time line on the console: that is
the only measurement of the budget that counts. `CIRCUITPY/bench_fx.py`
times individual ulab ops when a frame comes in over budget.
