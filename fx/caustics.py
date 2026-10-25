"""Caustics: the thin bright net of sunlight on a pool floor, drifting over black.

On-board port of the live script `caustics` (same waves, layers, knobs and
look). The live one stays as it is.

## The maths

The water surface is a sum of plane waves, and the net is drawn where the sum
crosses zero. Each **layer** is three waves 120 degrees apart; `DEPTH` stacks
layers at relative scales 1, 0.57 and 0.33 (amplitudes 1, 0.7, 0.45), each
rotated and drifting at its own rate.

```
f      = sum_i a_i sin(kx_i x + ky_i y + p_i(t))
d      = |f| / |grad f|                       # distance to the crest, px
ridge  = (1 + d^2 / REACH^2)^-SHARP * focus
focus  = (1 + (FOCUS * rms_grad)^2 / |grad f|^2)^-1/2   # soft min(1, g / (FOCUS rms))
```

Focus makes steep crossings (where light piles up) glow and slack stretches
dim. The palette maps ridge to HUE/SAT on dim crest pixels, TIP_HUE/TIP_SAT on
the brightest (cyan -> warm white by default), black under 0.1.

## How it fits ulab

- **Separable**: sin(kx x + ky y + p) = cos(ky y + p) sin(kx x) + sin(ky y + p)
  cos(kx x). All trig runs on 64-long row and column vectors; each wave is two
  outer products built in place as `T *= 0; T += row; T *= col; F += T`
  (ulab has no `outer`, but broadcasting a (64,) row and a (64,1) column does
  the same job without allocating).
- **Gradient by central difference** on slice views (`G[:, 1:-1] += F[:, 2:]`,
  one-sided at the edges), not analytically. The analytic gradient cost two
  more outer products per wave per axis (~16 extra full-grid ops per wave);
  the difference costs ~12 ops total. It under-reads the slope by sin(k)/k:
  3% at the default largest cells, 10% on the 8 px layer.
- **No exp, abs or clip**: `|f|` and `|grad f|` are only ever used squared, the
  falloff is the Cauchy-shaped `(1 + x)^-SHARP` built with `+=` and `**=`, and
  the result is bounded in (0, 1], so `idx[:] = F * 254 + 0.5` can never
  range-fail.
- Four float grids and one uint8 index, allocated in `start()`. Checked
  locally with a ulab stand-in that counts fresh 64x64 allocations: **0 per
  frame**.
- **Cost**: about 8 full-grid in-place ops per wave (6 waves at DEPTH 2) plus
  ~28 for gradient and shading, so ~76 at DEPTH 2, ~52 at 1, ~100 at 3. At the
  ~1 ms/op ripples measured that is ~75 ms, inside FPS 8's 125 ms; at
  gray_scott's 0.8 us/element figure it would be ~250 ms (4 fps). The board's
  `fx: caustics` frame-time line decides; drop to DEPTH 1 if it is slow.

## Knobs

Measured in the local ulab simulation, 64x64, 80 frames, defaults unless stated:

- **SCALE** (0.6-3): cell size, 24 px wavelength at 1. 0.6: busy tiles, 26%
  lit, mean 12. 3.0: a few big lazy cells, 6% lit, mean 3.
- **SPEED** (0-4): drift rate, integrated per frame so changes never jump; 0
  freezes it.
- **SHARP** (4-40): how thin the net is. 4: soft ribbons, 32% lit, mean 15.
  14 (default): hairlines, 17% lit, mean 8. 40: broken threads, 10% lit, mean 5.
- **DEPTH** (1-3): layers. 1 clean big mesh (13% lit), 3 adds a fine web (19%).
- **BRIGHT** (95-255, palette): peak channel. 160 gives mean 8, peak 117;
  255 gives mean 13.
- **HUE, SAT** (palette): colour of the dim net. **TIP_HUE, TIP_SAT**
  (palette): colour of the brightest focus points. The two blend on ridge^2,
  so most of the net wears HUE and only the hot crossings reach TIP. Defaults
  (196/0.55 -> 43/0.18) are the original cyan -> warm white. Palette-only:
  zero frame cost, no flash write when changed. Peak channel stays BRIGHT,
  but perceived brightness follows the hue: at BRIGHT 160, pure blue is
  mean 1.1, red->amber 4.1, green->yellow 7.3, all white 10.0.

## Colours worth trying

- `HUE 0, SAT 1, TIP_HUE 40, TIP_SAT 0.6`: lava net, mean 4.
- `HUE 120, SAT 0.8, TIP_HUE 60, TIP_SAT 0.3`: green pond, mean 7.
- `HUE 290, SAT 0.7, TIP_HUE 200, TIP_SAT 0.2`: violet with ice-blue sparks.
- `SAT 0, TIP_SAT 0`: plain white light, mean 10.
- Pure blue (`HUE 240, SAT 1`) is very dim on LEDs; raise BRIGHT to ~255.

## Worth trying

- `DEPTH 1, SHARP 10, SPEED 0.5`: slow, almost geometric, and the cheapest.
- `DEPTH 3, SCALE 1.6`: big cells crazed with fine detail.
- `SHARP 22, BRIGHT 100, SPEED 0.4`: sparse dim night version.

## What did not work

- **Analytic gradients** as in the live script: correct but ~2.3x the
  full-grid ops at DEPTH 2. Finite differences look the same at 64 px.
- **The live script's `(1 - min(1, d/REACH))^SHARP`**: needs a clip, which
  ulab cannot do in place at 64x64. The Cauchy form matched its look (17% lit,
  mean 8 against the live 17%, mean 7) with REACH 2.2 px.
- **SCALE down to 0.4 and BRIGHT down to 85** (the live ranges): at 0.4 the
  smallest layer is 3 px per wave and the finite difference halves the slope,
  so lines smear; at BRIGHT 85 the brightest pixel is 62, under the
  validator's peak-64 floor. Hence 0.6 and 95.
"""
import math
import time

from ulab import numpy as np

SIZE = 64
FPS = 8

SCALE = 1.0
SPEED = 1.0
SHARP = 14.0
DEPTH = 2
BRIGHT = 160
HUE = 196
SAT = 0.55
TIP_HUE = 43
TIP_SAT = 0.18

KNOBS = {  # KEY -> (min, max, step, scope, help)
    "SCALE": (0.6, 3.0, 0.05, "frame", "cell size; bigger = larger, lazier cells"),
    "SPEED": (0.0, 4.0, 0.05, "frame", "drift rate; 0 = frozen"),
    "SHARP": (4.0, 40.0, 1.0, "frame", "falloff exponent; higher = thinner net"),
    "DEPTH": (1, 3, 1, "frame", "wave layers; 1 = clean mesh, 3 = fine shimmer"),
    "BRIGHT": (95, 255, 5, "palette", "brightest channel value"),
    "HUE": (0, 360, 1, "palette", "colour of the dim net: 0 red 60 yellow 120 green 180 cyan 240 blue 300 magenta"),
    "SAT": (0.0, 1.0, 0.05, "palette", "saturation of the dim net; 0 = white"),
    "TIP_HUE": (0, 360, 1, "palette", "colour of the brightest focus points"),
    "TIP_SAT": (0.0, 1.0, 0.05, "palette", "saturation of the focus points; low = white-hot"),
}

REACH = 2.2          # px; ridge = (1 + d^2/REACH^2)^-SHARP
FOCUS = 1.6          # |grad f| in RMS units that reaches full brightness
FLOOR = 0.1          # ridge below this is black (palette)
EPS = 1e-6
CELL_PX = 24.0       # largest layer's wavelength at SCALE 1
# per layer: (relative scale, amplitude, rotation rad, drift rate rad/s)
LAYERS = (
    (1.00, 1.00, 0.00, 0.55),
    (0.57, 0.70, 0.71, -0.80),
    (0.33, 0.45, 1.93, 1.15),
)
OFF = ((0.0, 2.1, 4.4), (1.3, 3.7, 5.9), (0.6, 2.9, 5.2))


def _hsv(h, s):
    """Full-value HSV -> (r, g, b) in 0..1, max channel 1 (so BRIGHT stays the peak)."""
    s = min(1.0, max(0.0, float(s)))
    h = (float(h) % 360.0) / 60.0
    x = 1.0 - abs(h % 2.0 - 1.0)
    rgb = ((1, x, 0), (x, 1, 0), (0, 1, x), (0, x, 1), (x, 0, 1), (1, 0, x))[int(h) % 6]
    return [1.0 - s * (1.0 - c) for c in rgb]


def palette(pal):
    """Index i carries the ridge r = i/254. Below FLOOR: black. Above, the
    HUE/SAT colour on dim crest pixels blending to TIP_HUE/TIP_SAT on the
    brightest, mixed on r^2. Defaults reproduce the original cyan -> warm white."""
    lo = _hsv(HUE, SAT)
    hi = _hsv(TIP_HUE, TIP_SAT)
    for i in range(256):
        r = min(1.0, i / 254.0)
        if r < FLOOR:
            pal[i] = 0x000000
            continue
        m = r * r
        c = [int(BRIGHT * r * (lo[k] + m * (hi[k] - lo[k]))) for k in range(3)]
        pal[i] = (c[0] << 16) | (c[1] << 8) | c[2]


def gradient(F, G, axis):
    """Central difference of F along axis into G, in place on slice views.
    Interior holds 2x the slope; the two edge lines get one-sided x2, so all of G
    is 2 * dF/dpx. Callers fold the 4 into their constants."""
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


class Caustics:
    def __init__(self, n):
        self.n = n
        self.F = np.zeros((n, n), dtype=np.float)
        self.Gx = np.zeros((n, n), dtype=np.float)
        self.Gy = np.zeros((n, n), dtype=np.float)
        self.T = np.zeros((n, n), dtype=np.float)
        self.idx = np.zeros((n, n), dtype=np.uint8)
        self.xrow = np.array([float(i) for i in range(n)])        # (n,)  columns
        self.ycol = np.array([[float(i)] for i in range(n)])      # (n,1) rows
        self.ph = [[0.0, 0.0, 0.0] for _ in range(3)]
        self.last = time.monotonic()

    def outer_add(self, col, row):
        """F += outer(col, row): col (n,1), row (n,), through T, no allocation."""
        T = self.T
        T *= 0.0
        T += row
        T *= col
        self.F += T

    def frame(self):
        now = time.monotonic()
        dt = max(0.0, now - self.last)
        self.last = now
        depth = max(1, min(3, int(DEPTH)))
        spd = float(SPEED)
        F, Gx, Gy, T = self.F, self.Gx, self.Gy, self.T
        F *= 0.0
        gvar = 0.0
        for j in range(depth):
            rel, amp, rot, rate = LAYERS[j]
            k = 6.2831853 / (CELL_PX * float(SCALE) * rel)
            for i in range(3):
                self.ph[j][i] += dt * spd * rate * (1.0 + 0.23 * i)
                ang = rot + i * 2.0943951
                kx, ky = k * math.cos(ang), k * math.sin(ang)
                p = self.ph[j][i] + OFF[j][i]
                xr = self.xrow * kx                     # 64-vectors: all the trig
                by = self.ycol * ky
                by += p
                sx, cx = np.sin(xr), np.cos(xr)
                cy, sy = np.cos(by), np.sin(by)
                cy *= amp
                sy *= amp
                # sin(kx x + ky y + p) = cos(ky y + p) sin(kx x) + sin(ky y + p) cos(kx x)
                self.outer_add(cy, sx)
                self.outer_add(sy, cx)
                gvar += amp * amp * k * k / 2.0
        # gradients by central difference: 2 * dF/dpx
        gradient(F, Gx, 1)
        gradient(F, Gy, 0)
        F *= F                       # f^2
        Gx *= Gx
        Gy *= Gy
        Gx += Gy                     # 4 |grad f|^2
        T *= 0.0
        T += Gx
        T += EPS
        T **= -1.0                   # 1 / (4 g^2)
        F *= T                       # d^2 / 4, d = distance to the crest in px
        F *= 4.0 / (REACH * REACH)
        F += 1.0
        F **= -float(SHARP)          # ridge in (0, 1]
        # focus: soft min(1, g / (FOCUS rms)) = (1 + (FOCUS rms)^2 / g^2)^-1/2
        T *= 4.0 * FOCUS * FOCUS * gvar
        T += 1.0
        T **= -0.5
        F *= T
        F *= 254.0
        F += 0.5                     # <= 254.5: uint8 never range-fails
        self.idx[:] = F
        return self.idx


def start(size):
    return Caustics(size)
