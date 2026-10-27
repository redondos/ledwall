"""Neon tunnel: square neon rings rushing at you out of a black vanishing point, pumping on a tempo.

Made after the Vecteezy neon-tunnel loop: rebuilt from scratch rather than
converted, dark by construction, and set to a kick drum.

## The maths

Each pixel's distance from the vanishing point uses the **Chebyshev radius**
`r = max(|dx|, |dy|)`, which gives a square cross-section. Perspective puts a wall
point at depth `z = DEPTH / r`. Rings sit at integer `z + e`, so rings are
denser toward the centre (spacing `r^2 / DEPTH` px) and swell as they come at
you. As `e` runs 0 -> 1 every beat, every ring moves outward by exactly one
ring, so the motion has no seam at any tempo.

```
e     = f + PUMP * ((1 - (1-f)^3) - f)        # f = beat phase 0..1
d     = (z + e) - round(z + e)                # ring spacings to the nearest ring
d_px  = d * spacing / (1 + r/16)              # px, thickened toward the edge
level = (1 + (d_px / WIDTH)^2)^-4 * fog(r) * glow
glow  = 1 - 0.3 * PUMP * (1 - (1-f)^4)        # flare on the beat, settle to 0.7
```

With PUMP above 0 the rings **lunge on the beat and coast**, which is what reads
as a kick: e is cubic ease-out, so the velocity jumps at every beat. The
vanishing point wanders on a 23 s x 31 s Lissajous path by up to SWAY px, in
whole pixels, as a sliding window over oversized maps. It is translated,
never rotated or resampled.

Colour follows depth: deep rings are HUE_FAR and arriving rings are HUE_NEAR,
in 8 hue bands x 32 levels. The palette squares the level, so each neon line
has a hot core and a quick falloff, and anything under 6% is black. Fog
blacks out everything within 3 px of the vanishing point and reaches full
brightness at 14 px, so the dense inner rings never smear into a grey blob.

## How it fits ulab

- `start()` builds four static maps (z, spacing^2, fog, band*32) on an 88x88
  canvas, plus two 64x64 work grids and the uint8 index.
- `frame()` does about 17 in-place full-grid ops and no trig on the grid.
  Rounding uses `(x + 1.5*2^23) - 1.5*2^23`, which is exact in float32
  (the same trick as cyclic). The beat phase wraps mod 1, so float32 never
  loses precision with uptime.
- A local ulab stand-in counted **0 fresh 64x64 allocations per frame** at
  every knob extreme.
- **Cost**: at 0.8 us/element that is about 56 ms, inside FPS 12's ~70 ms of
  ulab time. `**=` (a pow per pixel) is the unknown. If the board's `fx:`
  frame-time line says it is over budget, drop FPS to 10.

## Knobs

Measured in the local simulation (64x64, 80 frames, defaults unless stated):

- **BPM** (40-160): one ring arrives per beat. The default 122 sits in the
  melodic house pocket. The board has no audio, so this sets the feel; it does
  not sync to the music.
- **PUMP** (0-1): 0 is a steady glide (mean 10), 0.6 by default (mean 7),
  1 is a hard lunge and long coast (mean 5.5).
- **WIDTH** (0.4-2): line half-width in px. 0.5: 20% lit, mean 6. 0.6
  (default): 24% lit, mean 7. 2.0: thick bars, 69% lit, mean 22; too bright
  for a bedroom.
- **SWAY** (0-12): how far the vanishing point drifts, in px. 0 is dead centre.
- **BRIGHT** (90-255, palette): peak channel. 170 gives peak about 159.
- **HUE_FAR, HUE_NEAR, SAT** (palette): the default 225 -> 320 is blue ->
  violet -> magenta, the palette of the reference video. The hue takes the
  short way round the wheel. SAT 0 is white neon (mean 18, so lower BRIGHT with it).

## Worth trying

- `HUE_FAR 180, HUE_NEAR 300, PUMP 0.8, BPM 124`: cyan to magenta, punchier.
- `HUE_FAR 0, HUE_NEAR 45, SAT 0.9`: a red-to-amber furnace tunnel.
- `PUMP 0, BPM 50, SWAY 12, WIDTH 0.5`: a slow, drifting night glide.

## What did not work

- **Ring width as a fraction of the ring spacing** (true perspective): the
  inner rings fell under a pixel and vanished. Only the outer ring showed
  (5% lit, mean 1.7, under the validator's floor). The width is now in px with
  a gentle x3 thickening toward the edge.
- **DEPTH 50, fog to 24 px**: two rings visible, mean 4. DEPTH 80 with fog
  3 -> 14 px shows 5 rings.
- **A linear palette level**: a grey haze between the lines (mean 12, 41%
  lit). Squaring the level keeps the gaps black.
"""
import math
import time

from ulab import numpy as np

SIZE = 64
FPS = 12

BPM = 122
PUMP = 0.6
WIDTH = 0.6
SWAY = 6
BRIGHT = 170
HUE_FAR = 225
HUE_NEAR = 320
SAT = 0.85

KNOBS = {  # KEY -> (min, max, step, scope, help)
    "BPM": (40, 160, 1, "frame", "tempo: one ring arrives per beat"),
    "PUMP": (0.0, 1.0, 0.05, "frame", "0 = steady glide, 1 = rings lunge on the beat and coast"),
    "WIDTH": (0.4, 2.0, 0.05, "frame", "ring half-width in px at the vanishing point; grows x3 toward the edge"),
    "SWAY": (0, 12, 1, "frame", "px the vanishing point wanders (whole-pixel steps)"),
    "BRIGHT": (90, 255, 5, "palette", "brightest channel value"),
    "HUE_FAR": (0, 360, 1, "palette", "colour deep in the tunnel: 0 red 60 yellow 120 green 180 cyan 240 blue 300 magenta"),
    "HUE_NEAR": (0, 360, 1, "palette", "colour of rings as they reach you"),
    "SAT": (0.0, 1.0, 0.05, "palette", "saturation; 0 = white neon"),
}

SWAYMAX = 12
DEPTH = 80         # ring phase = DEPTH / r; spacing at r px is r^2 / DEPTH px
POW = 4.0            # ring profile (1 + (d/WIDTH)^2)^-POW
FOG_IN = 3         # r (px from the vanishing point) where rings start to show
FOG_OUT = 14       # r where they reach full brightness
BANDS = 8
LEVELS = 32
FLOOR = 0.06
M32 = 12582912.0     # 1.5 * 2^23: (x + M32) - M32 rounds x to the nearest integer in float32
SWAY_S = (23.0, 31.0)


def _hsv(h, s):
    s = min(1.0, max(0.0, float(s)))
    h = (float(h) % 360.0) / 60.0
    x = 1.0 - abs(h % 2.0 - 1.0)
    rgb = ((1, x, 0), (x, 1, 0), (0, 1, x), (0, x, 1), (x, 0, 1), (1, 0, x))[int(h) % 6]
    return [1.0 - s * (1.0 - c) for c in rgb]


def palette(pal):
    """Index = 32 * band + level. Band 0 is deepest (HUE_FAR), band 7 nearest
    (HUE_NEAR), taking the short way round the wheel. Level is linear
    brightness; under FLOOR is black, so index 0 is black."""
    lo, hi = float(HUE_FAR), float(HUE_NEAR)
    d = (hi - lo + 180.0) % 360.0 - 180.0
    for b in range(BANDS):
        rgb = _hsv(lo + d * b / (BANDS - 1), SAT)
        for lv in range(LEVELS):
            v = lv / (LEVELS - 1)
            if v < FLOOR:
                pal[b * LEVELS + lv] = 0x000000
                continue
            v = v ** 2  # neon: thin hot core, quick falloff
            c = [int(BRIGHT * v * ch) for ch in rgb]
            pal[b * LEVELS + lv] = (c[0] << 16) | (c[1] << 8) | c[2]


class Tunnel:
    def __init__(self, n):
        self.n = n
        big = n + 2 * SWAYMAX
        c = big / 2.0
        # Static maps on the oversized canvas; sway is a sliding window over them.
        self.Z = np.zeros((big, big), dtype=np.float)      # DEPTH / r
        self.FOG = np.zeros((big, big), dtype=np.float)    # 0..1
        self.BAND = np.zeros((big, big), dtype=np.float)   # 32 * band
        self.S = np.zeros((big, big), dtype=np.float)      # (ring spacing / thickness scale)^2, px
        for y in range(big):
            dy = abs(y + 0.5 - c)
            z, fg, bd, sp = [], [], [], []
            for x in range(big):
                r = max(dy, abs(x + 0.5 - c))          # square cross-section: Chebyshev radius
                z.append(DEPTH / max(r, 0.5))
                g = max(r, 0.5) ** 2 / DEPTH / (1.0 + r / 16.0)   # spacing px over perspective thickening
                sp.append(g * g)
                f = min(1.0, max(0.0, (r - FOG_IN) / (FOG_OUT - FOG_IN)))
                fg.append(f * f * (3.0 - 2.0 * f))
                b = min(1.0, max(0.0, (r - FOG_IN) / (n / 2.0 - FOG_IN)))
                bd.append(float(LEVELS * int(b * (BANDS - 1) + 0.5)))
            self.Z[y, :] = np.array(z)
            self.FOG[y, :] = np.array(fg)
            self.BAND[y, :] = np.array(bd)
            self.S[y, :] = np.array(sp)
        self.T = np.zeros((n, n), dtype=np.float)
        self.R = np.zeros((n, n), dtype=np.float)
        self.idx = np.zeros((n, n), dtype=np.uint8)
        self.beat = 0.0
        self.t = 0.0
        self.last = time.monotonic()

    def frame(self):
        now = time.monotonic()
        dt = max(0.0, now - self.last)
        self.last = now
        self.t += dt
        self.beat = (self.beat + dt * float(BPM) / 60.0) % 1.0   # wrapped: never loses float32 precision
        f = self.beat
        k = 1.0 - f
        pump = min(1.0, max(0.0, float(PUMP)))
        e = f + pump * ((1.0 - k * k * k) - f)                   # 0 -> 1 each beat, lunge then coast
        glow = 1.0 - pump * 0.3 * (1.0 - k * k * k * k)          # rings flare on the beat, dim to 0.7

        sw = min(SWAYMAX, max(0, int(SWAY)))
        ox = SWAYMAX + int(round(sw * math.sin(6.2831853 * self.t / SWAY_S[0])))      # whole px: translate, never resample
        oy = SWAYMAX + int(round(sw * math.sin(6.2831853 * self.t / SWAY_S[1] + 1.3)))
        n = self.n
        T, R = self.T, self.R
        T *= 0.0
        T += self.Z[oy:oy + n, ox:ox + n]
        T += e                       # rings sit at integer phase; +e pushes them outward = toward you
        R *= 0.0
        R += T
        R += M32
        R -= M32                     # nearest ring index
        T -= R                       # signed distance to it, in ring spacings, [-0.5, 0.5]
        T *= T
        T *= self.S[oy:oy + n, ox:ox + n]   # -> (px from the ring / perspective scale)^2
        w = max(0.1, float(WIDTH))
        T *= 1.0 / (w * w)
        T += 1.0
        T **= -POW                   # ring profile, (0, 1]
        T *= self.FOG[oy:oy + n, ox:ox + n]
        T *= glow * (LEVELS - 1)     # level <= 31
        T += self.BAND[oy:oy + n, ox:ox + n]   # <= 255
        self.idx[:] = T
        return self.idx


def start(size):
    return Tunnel(size)
