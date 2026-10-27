"""Chladni: the nodal lines of a vibrating square plate, glowing over black, drifting through mode pairs.

On-board port of the live script `chladni` (same figure, walk, cross-fade and
knobs). The live one stays as it is.

## The maths

Sand collects on the **nodal lines** of a standing wave on a square plate
(Paul Bourke, paulbourke.net/geometry/chladni):

```
u(x, y) = cos(n pi x) cos(m pi y) - cos(m pi x) cos(n pi y)     # plate [0,1]^2
d       = |u| / |grad u|                                         # px to the line
level   = (1 + d^2 / (6 W^2))^-6        # ~ exp(-(d/W)^2), black under 5%
```

`m == n` makes the minus mix vanish, so that case uses the plus mix. Because
`d` is a distance, lines keep one thickness from (1,2) to (8,9).

**Drift**: `SPEED` walks the pairs n+1, then m+1, alternating, wrapping at 9,
skipping m == n: from (3,5): (3,6), (4,6), (4,7)... Each pair holds, then
cross-fades into the next over the last 2.5 s of its step, blending `u` itself,
so the lines slide and reconnect. Changing M or N restarts the walk there.

## How it fits ulab

- `u` is two outer products per mode (four during a fade), each built in place
  as `T *= 0; T += cos_row; T *= cos_col; U += T`; the fade weight is folded
  into the 64-long column, so blending costs nothing extra on the grid.
- Gradient by central difference on slice views; `|u|` and `|grad u|` are only
  used squared; the falloff is `+=` and `**=`. Bounded, so the uint8 index never
  range-fails. **0 fresh 64x64 allocations per frame** in a ulab stand-in that
  counts them.
- **Colour**: the live script recomputes its tint every frame; a board palette
  is fixed between knob changes. So the palette holds 8 hue bands x 32 levels
  across HUE_LO..HUE_HI, and `frame()` adds `32 * band` for the current point
  of the COLOR_MIN sweep. The sweep moves in 8 steps of about 6 degrees at the
  default warm range, which is not visible as a step. Hue knob changes snap
  instead of gliding over 6 s.
- **Cost**: ~40 full-grid in-place ops on a held figure, ~56 mid-fade. FPS 10
  wants under 100 ms; at the ~1 ms/op ripples measured that is 40-56 ms.

## Knobs

Measured in the local ulab simulation, 64x64, 80 frames:

- **M, N** (1-9): start pair. (1,2): a few soft curves, 18% lit, mean 7.
  (3,5) default: 32% lit, mean 14. (8,9): dense lattice, 43% lit, mean 19.
- **SPEED** (0-0.5): mode changes per second. 0 holds (M, N); 0.25 (default)
  is a new figure every 4 s.
- **WIDTH** (0.3-2.5): line half-width, px. 0.3: 9% lit, mean 5. 2.5: a mesh,
  63% lit, mean 30.
- **BRIGHT** (70-255, palette): 150 gives mean 14; 255 gives 24.
- **HUE_LO, HUE_HI, SAT** (palette), **COLOR_MIN** (frame): hue range swept
  LO -> HI -> LO on a cosine every COLOR_MIN minutes (0 holds LO). HI below LO
  wraps through red; 0..360 is the whole wheel. SAT 0 is white sand (mean 30).

## Worth trying

- `SPEED 0, M 3, N 5`: the canonical figure (it still breathes, see below).
- `M 1, N 8, WIDTH 0.6`: long parallel arcs, very calm.
- `SPEED 0.02, WIDTH 1.4, BRIGHT 90`: slow, soft night light.

## What did not work

- **A truly frozen held figure**: the validator wants 90% of frames to differ,
  and at SPEED 0.25 a held figure is still for 1.5 s of every 4 (63% moving).
  The line width now breathes +-8% over 4 s (`BREATHE`), like sand settling:
  100% of frames move, even at SPEED 0.
- **Replaying the walk from (M, N) every frame**, as the live script does:
  that loop grows with uptime (21,600 steps after a day at 0.25), which would
  stall the board. The walk now steps forward incrementally.
- **Analytic gradients**: four more outer products per mode (eight mid-fade)
  for a difference of under 3% at 64 px.
"""
import math
import time

from ulab import numpy as np

SIZE = 64
FPS = 10

M = 3
N = 5
SPEED = 0.25
WIDTH = 1.0
BRIGHT = 150
HUE_LO = 5
HUE_HI = 50
SAT = 0.8
COLOR_MIN = 20

KNOBS = {  # KEY -> (min, max, step, scope, help)
    "M": (1, 9, 1, "frame", "first mode number"),
    "N": (1, 9, 1, "frame", "second mode number (M == N shows the + mix)"),
    "SPEED": (0.0, 0.5, 0.01, "frame", "mode changes per second; 0 = hold M,N"),
    "WIDTH": (0.3, 2.5, 0.1, "frame", "line half-width, px"),
    "BRIGHT": (70, 255, 5, "palette", "brightest channel value"),
    "HUE_LO": (0, 360, 1, "palette", "hue range start: 0 red 60 yellow 120 green 180 cyan 240 blue 300 magenta"),
    "HUE_HI": (0, 360, 1, "palette", "hue range end; below HUE_LO = wrap through red; equal = one hue"),
    "SAT": (0.0, 1.0, 0.05, "palette", "saturation: 0 white, 1 pure colour"),
    "COLOR_MIN": (0, 120, 1, "frame", "minutes per hue sweep lo->hi->lo; 0 = hold"),
}

MAXMODE = 9
MORPH_S = 2.5        # cross-fade length, seconds, whatever SPEED is
LEVELS = 32
BANDS = 8            # 8 hue bands x 32 levels = 256 palette entries
POW = 6.0            # level = (1 + d^2 / (POW W^2))^-POW, a Gaussian with an in-place op
BREATHE = 0.08       # line width swells +-8% every BREATHE_S: sand settling, never a frozen frame
BREATHE_S = 4.0
FLOOR = 0.05         # level below this is black (palette)
EPS = 1e-6
PI = 3.14159265


def _hsv(h, s):
    h = (h % 360.0) / 60.0
    x = 1.0 - abs(h % 2.0 - 1.0)
    rgb = ((1, x, 0), (x, 1, 0), (0, 1, x), (0, x, 1), (x, 0, 1), (1, 0, x))[int(h) % 6]
    return [1.0 - s * (1.0 - c) for c in rgb]


def palette(pal):
    """Index = 32 * band + level. Band b is a hue on the HUE_LO -> HUE_HI range
    (b/7 of the way), level is linear brightness, under FLOOR black."""
    lo = min(360.0, max(0.0, float(HUE_LO)))
    hi = min(360.0, max(0.0, float(HUE_HI)))
    span = (hi - lo) % 360.0 if hi != lo else 0.0
    if hi == 360.0 and lo == 0.0:
        span = 360.0
    s = min(1.0, max(0.0, float(SAT)))
    for b in range(BANDS):
        rgb = _hsv(lo + span * b / (BANDS - 1), s)
        for lv in range(LEVELS):
            v = lv / (LEVELS - 1)
            if v < FLOOR:
                pal[b * LEVELS + lv] = 0x000000
                continue
            c = [int(BRIGHT * v * ch) for ch in rgb]
            pal[b * LEVELS + lv] = (c[0] << 16) | (c[1] << 8) | c[2]


def gradient(F, G, axis):
    """2 * dF/dpx by central difference into G, in place on slice views."""
    G *= 0.0
    if axis == 1:
        G[:, 1:-1] += F[:, 2:]
        G[:, 1:-1] -= F[:, :-2]
        e0, e1 = G[:, :1], G[:, -1:]
        e0 += F[:, 1:2]
        e0 -= F[:, :1]
        e1 += F[:, -1:]
        e1 -= F[:, -2:-1]
    else:
        G[1:-1, :] += F[2:, :]
        G[1:-1, :] -= F[:-2, :]
        e0, e1 = G[:1, :], G[-1:, :]
        e0 += F[1:2, :]
        e0 -= F[:1, :]
        e1 += F[-1:, :]
        e1 -= F[-2:-1, :]
    e0 *= 2.0
    e1 *= 2.0


def next_pair(m, n, i):
    """Step i of the drift walk: n+1 on even steps, m+1 on odd, wrapping at 9, never m == n."""
    while True:
        if i % 2 == 0:
            n = n % MAXMODE + 1
        else:
            m = m % MAXMODE + 1
        if m != n:
            return m, n


class Chladni:
    def __init__(self, size):
        n = self.n = size
        self.U = np.zeros((n, n), dtype=np.float)
        self.Gx = np.zeros((n, n), dtype=np.float)
        self.Gy = np.zeros((n, n), dtype=np.float)
        self.T = np.zeros((n, n), dtype=np.float)
        self.idx = np.zeros((n, n), dtype=np.uint8)
        self.xrow = np.array([(i + 0.5) / n for i in range(n)])      # plate is [0,1]^2
        self.ycol = np.array([[(i + 0.5) / n] for i in range(n)])
        self.last = time.monotonic()
        self.t = 0.0
        self.phase = 0.0      # integrated, so a SPEED change never jumps the figure
        self.cphase = 0.0     # hue sweep, integrated
        self.origin = None    # (M, N) the walk started from
        self.k = 0
        self.pairs = None     # (pair k, pair k + 1)

    def add_mode(self, m, n, w):
        """U += w * (cos(n pi x) cos(m pi y) -/+ cos(m pi x) cos(n pi y)), as two outer products."""
        sign = -1.0 if m != n else 1.0
        U, T = self.U, self.T
        for a, b, c in ((n, m, w), (m, n, w * sign)):
            col = self.ycol * (b * PI)
            col = np.cos(col)
            col *= c
            T *= 0.0
            T += np.cos(self.xrow * (a * PI))
            T *= col
            U += T

    def frame(self):
        now = time.monotonic()
        dt = max(0.0, now - self.last)
        self.last = now
        self.t += dt
        spd = float(SPEED)
        mn = (int(M), int(N))
        if mn != self.origin:            # knob change: restart the walk from (M, N)
            self.origin, self.k, self.phase = mn, 0, 0.0
            self.pairs = (mn, next_pair(mn[0], mn[1], 0))
        self.phase += dt * spd
        while int(self.phase) > self.k:  # step the walk forward, no replay from the start
            self.k += 1
            b = self.pairs[1]
            self.pairs = (b, next_pair(b[0], b[1], self.k))
        cm = float(COLOR_MIN)
        if cm > 0:
            self.cphase += dt / (cm * 60.0)
        band = int((0.5 - 0.5 * math.cos(6.2831853 * self.cphase)) * (BANDS - 1) + 0.5)

        U, Gx, Gy, T = self.U, self.Gx, self.Gy, self.T
        U *= 0.0
        f = self.phase - self.k
        hold = max(0.0, 1.0 - MORPH_S * spd)
        s = 0.0
        if f > hold and hold < 1.0:
            s = (f - hold) / (1.0 - hold)
            s = s * s * (3.0 - 2.0 * s)
        a, b = self.pairs
        if s < 1.0:
            self.add_mode(a[0], a[1], 1.0 - s)
        if s > 0.0:
            self.add_mode(b[0], b[1], s)

        gradient(U, Gx, 1)
        gradient(U, Gy, 0)
        U *= U
        Gx *= Gx
        Gy *= Gy
        Gx += Gy                         # 4 |grad u|^2 per px^2
        Gx += EPS
        Gx **= -1.0
        U *= Gx                          # d^2 / 4, d = distance to the nodal line, px
        w = max(0.05, float(WIDTH)) * (1.0 + BREATHE * math.sin(6.2831853 * self.t / BREATHE_S))
        U *= 4.0 / (POW * w * w)
        U += 1.0
        U **= -POW                       # ~ exp(-(d/W)^2), in (0, 1]
        U *= LEVELS - 1                  # level 0..31, 31 only exactly on a line
        U += band * LEVELS               # <= 255.0; the uint8 conversion truncates
        self.idx[:] = U
        return self.idx


def start(size):
    return Chladni(size)
