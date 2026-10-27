"""Lava lamp: a few soft warm blobs rising, sinking and merging very slowly over black.

The calm counterpart to `neon_tunnel`: no beat, no edges, nothing that
arrives. Blobs of wax drift on long, mutually prime periods, so the picture
never visibly repeats, and they melt into each other when they pass.

## The maths

- Each blob contributes `k = (r^2 / (d^2 + r^2))^2`: 1 at its centre, 0.25 at
  distance r, tails falling as d^-4 so separate blobs stay separate.
- The field is the sum, `F = sum k`, so two blobs near each other bridge
  into one shape - the metaball merge that makes it read as wax.
- Brightness is a soft threshold: `L = (F/K)^SOFT / (1 + (F/K)^SOFT)`, half
  bright at F = K (0.5). SOFT is the steepness of that step.
- Paths: vertical sine with a small second harmonic (asymmetric rise/sink),
  horizontal sine, periods 53-89 s and 83-127 s at SPEED 1. Radius breathes
  +-12% on 11-29 s cycles per blob. Phases integrate with dt and wrap mod 1,
  so SPEED changes never jump.
- Palette: index = level, black under 7%; brightness = BRIGHT * v^1.7; hue
  runs HUE_EDGE (rim) -> HUE_CORE (heart) the short way round the wheel.

## How it fits ulab

- 0 full-grid allocations per frame (measured in the strict shim).
- Distance squared is separable: `d^2 = (x-bx)^2 + (y-by)^2`, built with a
  64-vector and a 64x1 column broadcast into one preallocated grid.
- Per blob: 6 full-grid ops (clear, two broadcast adds, `**-1`, `*r2`,
  square) + 1 accumulate = 7. Threshold and quantise: 9. At 5 blobs ~44 ops,
  ~1 ms per full-grid op (measured on ripples) -> ~45 ms of the 100 ms
  frame budget at 10 fps; BLOBS 6 is ~52 ms.
  Real board time is only visible on the board's own fx console line.

## Knobs

- **SPEED** 0.7 default (~2 px/s at the fastest point of a blob's path).
  0.2 is barely-there drift, still moving every frame; 3.0 is a busy lamp.
- **BLOBS** 2 -> mean 2.5, 7% lit; 6 -> mean 10.2, 26% lit.
- **RADIUS** 5 -> mean 2.6; 12 -> mean 22.3, 54% lit (wax everywhere).
- **SOFT** 1.5 = hazy glow (peak 93, 27% lit); 6 = crisp wax (peak 147, 17% lit).
- **BRIGHT** 90 -> mean 4.6, peak 76; 230 -> mean 12.0, peak 194.
- **HUE_CORE / HUE_EDGE / SAT**: palette-only. SAT 0 is white wax (mean 15);
  cool hues read much darker (240/200: mean 4.8 at the same BRIGHT).

## Worth trying

- Bedtime: SPEED 0.3, BLOBS 3, BRIGHT 100.
- Deep sea: HUE_CORE 185, HUE_EDGE 235, SAT 0.8, BRIGHT 180.
- Rose quartz: HUE_CORE 330, HUE_EDGE 285, SAT 0.6.
- Big slow wax: RADIUS 11, SOFT 5, SPEED 0.4.

## What did not work

- Unsquared Cauchy kernel `r^2/(d^2+r^2)`: tails too long, five blobs summed
  into a lit haze over the whole panel (mean 34, 79% lit). Squaring it fixed
  that for one extra op per blob (mean 7.8, 21% lit at defaults).
- Max-everything (BLOBS 6, RADIUS 12, SOFT 1.5, BRIGHT 230) still passes but
  hits mean 37; min-everything (2 blobs, r 5, BRIGHT 90) drops to mean 0.6.
"""
import math
import time

from ulab import numpy as np

SIZE = 64
FPS = 10

SPEED = 0.7
BLOBS = 5
RADIUS = 8.0
SOFT = 3.0
BRIGHT = 150
HUE_CORE = 32
HUE_EDGE = 345
SAT = 0.9

KNOBS = {  # KEY -> (min, max, step, scope, help)
    "SPEED": (0.2, 3.0, 0.1, "frame", "how fast the wax drifts; 1 = one rise-and-fall per ~minute"),
    "BLOBS": (2, 6, 1, "frame", "how many blobs of wax"),
    "RADIUS": (5.0, 12.0, 0.5, "frame", "blob size in px"),
    "SOFT": (1.5, 6.0, 0.5, "frame", "edge softness: low = hazy glow, high = crisp wax edges"),
    "BRIGHT": (90, 230, 5, "palette", "brightest channel value at a blob's core"),
    "HUE_CORE": (0, 360, 1, "palette", "colour at the heart of a blob: 0 red 30 amber 60 yellow 180 cyan 240 blue 300 magenta"),
    "HUE_EDGE": (0, 360, 1, "palette", "colour at the blob's rim"),
    "SAT": (0.0, 1.0, 0.05, "palette", "saturation; 0 = white wax"),
}

MAXB = 6
# Per blob: vertical period, horizontal period (s at SPEED 1), phase offsets, travel.
PY = (53.0, 67.0, 79.0, 61.0, 89.0, 71.0)
PX = (97.0, 83.0, 113.0, 101.0, 89.0, 127.0)
OY = (0.00, 0.37, 0.71, 0.18, 0.55, 0.88)
OX = (0.20, 0.64, 0.05, 0.43, 0.81, 0.30)
AY = 0.40            # vertical travel, fraction of the panel either side of centre
AX = 0.30
PULSE_S = (11.0, 13.0, 17.0, 19.0, 23.0, 29.0)   # each blob breathes +-12% on its own slow cycle
K = 0.5              # field value that maps to half brightness
FLOOR = 0.07
GAM = 1.7
TAU = 6.2831853


def _hsv(h, s):
    s = min(1.0, max(0.0, float(s)))
    h = (float(h) % 360.0) / 60.0
    x = 1.0 - abs(h % 2.0 - 1.0)
    rgb = ((1, x, 0), (x, 1, 0), (0, 1, x), (0, x, 1), (x, 0, 1), (1, 0, x))[int(h) % 6]
    return [1.0 - s * (1.0 - c) for c in rgb]


def palette(pal):
    """Index = brightness level 0..255. Hue runs from HUE_EDGE (dim rim) to
    HUE_CORE (bright heart) the short way round; under FLOOR is black."""
    lo, hi = float(HUE_EDGE), float(HUE_CORE)
    d = (hi - lo + 180.0) % 360.0 - 180.0
    for i in range(256):
        v = i / 255.0
        if v < FLOOR:
            pal[i] = 0x000000
            continue
        rgb = _hsv(lo + d * v, SAT)
        lv = BRIGHT * (v ** GAM)
        c = [int(lv * ch) for ch in rgb]
        pal[i] = (c[0] << 16) | (c[1] << 8) | c[2]


class Lamp:
    def __init__(self, n):
        self.n = n
        self.X = np.array([i + 0.5 for i in range(n)], dtype=np.float)
        self.Y = np.array([[i + 0.5] for i in range(n)], dtype=np.float)
        self.rx = np.zeros(n, dtype=np.float)
        self.ry = np.zeros((n, 1), dtype=np.float)
        self.F = np.zeros((n, n), dtype=np.float)
        self.T = np.zeros((n, n), dtype=np.float)
        self.idx = np.zeros((n, n), dtype=np.uint8)
        self.py = list(OY)
        self.px = list(OX)
        self.t = 0.0
        self.last = time.monotonic()

    def frame(self):
        now = time.monotonic()
        dt = max(0.0, min(0.5, now - self.last))
        self.last = now
        self.t = (self.t + dt) % 7429.0     # wrapped: float32-safe over long uptime
        sp = float(SPEED)
        n = self.n
        c = n / 2.0
        nb = min(MAXB, max(1, int(BLOBS)))
        F, T, rx, ry = self.F, self.T, self.rx, self.ry
        F *= 0.0
        for i in range(nb):
            self.py[i] = (self.py[i] + dt * sp / PY[i]) % 1.0
            self.px[i] = (self.px[i] + dt * sp / PX[i]) % 1.0
            # Lava rises fast-ish and sinks slowly: skew the vertical sine a little.
            s = math.sin(TAU * self.py[i])
            by = c + AY * n * (s + 0.25 * math.sin(2.0 * TAU * self.py[i]))
            bx = c + AX * n * math.sin(TAU * self.px[i])
            r = float(RADIUS) * (1.0 + 0.12 * math.sin(TAU * self.t / PULSE_S[i]))
            r2 = r * r
            rx *= 0.0
            rx += self.X
            rx -= bx
            rx *= rx
            rx += r2
            ry *= 0.0
            ry += self.Y
            ry -= by
            ry *= ry
            T *= 0.0
            T += rx
            T += ry                  # d^2 + r^2
            T **= -1.0
            T *= r2                  # r^2 / (d^2 + r^2): 1 at the centre, 0.5 at d = r
            T *= T                   # squared: 0.25 at d = r, tails fall as d^-4 so blobs stay separate
            F += T
        F *= 1.0 / K
        F **= max(1.0, float(SOFT))
        T *= 0.0
        T += F
        T += 1.0
        T **= -1.0
        F *= T                       # F / (1 + F): soft threshold in [0, 1)
        F *= 254.0
        F += 0.5
        self.idx[:] = F
        return self.idx


def start(size):
    return Lamp(size)
