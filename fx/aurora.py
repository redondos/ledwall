"""Aurora: faint curtains of green-teal light swaying low over black.

Same /fx contract as gray_scott.py (SIZE, FPS, palette(), start().frame()),
same allocation rules as ripples.py (in-place ops only on the full grid).

The picture is separable, which is what makes it cheap: a 1-D "curtain" row
c(x, t) - a few slow sines multiplied and squared so most columns are dark -
times a fixed vertical profile p(y) that peaks low on the panel and fades
upward. A second, faster row of narrow "rays" times a taller profile adds
the shimmer. All the trigonometry runs on 64-element rows (256-byte
allocations, harmless); the full 64x64 work is eight in-place broadcasts.

Colour needs height as well as intensity, and one palette index carries
both: index = LEVELS * band(y) + level, BANDS vertical bands of LEVELS
levels each (8 x 32 = 256). Bottom band leans yellow-green, then green,
teal, and a faint violet top. Levels follow a gamma curve (GAMMA), so the
floor is black and the mean stays low.

History: v1 squared the curtain row *and* squared the palette levels; the
two floors multiplied and the panel read as black (simulated: mean 0.4/255,
brightest pixel 19). v2 keeps one shaping stage per quantity: the row gets
a mild power (CURTAIN_POW), the sum is soft-clamped s/sqrt(1+s^2) so it
never exceeds the 63 levels (the uint8 conversion range-checks), and the
palette curve does the floor.
"""
import math
import random
import time

from ulab import numpy as np

SIZE = 64
FPS = 0

LEVELS = 32
BANDS = 8  # 8 x 32 = 256 palette entries; 8 bands hide the colour steps
PEAK = 180  # brightest channel value anywhere; these LEDs are bright
GAMMA = 1.6  # palette level curve; 1 = linear, 2 = very dark floor
CURTAIN_POW = 1.5  # sparsity of the curtain row; higher = narrower curtains
CLAMP_GAIN = 5.0  # soft clamp slope: level = max * g*I / sqrt(1 + (g*I)^2)
SPEED = 1.0  # time multiplier for the drift, breathing and shimmer

KNOBS = {  # fx/README.md: KEY -> (min, max, step, scope, help)
    "PEAK": (40, 255, 5, "palette", "brightest channel value"),
    "GAMMA": (1.0, 2.5, 0.1, "palette", "level curve; higher = darker floor"),
    "CURTAIN_POW": (0.5, 4.0, 0.1, "frame", "higher = fewer, narrower curtains"),
    "CLAMP_GAIN": (1.0, 12.0, 0.5, "frame", "how hard the curtains saturate"),
    "SPEED": (0.1, 4.0, 0.1, "frame", "drift and shimmer rate"),
}

STOPS = (  # (height 0..1, r, g, b weights, gain) interpolated per band
    (0.00, 0.40, 1.00, 0.20, 1.00),
    (0.35, 0.10, 1.00, 0.45, 0.90),
    (0.65, 0.10, 0.75, 0.75, 0.70),
    (1.00, 0.55, 0.20, 0.90, 0.45),
)


def _stop(h):
    """Linear interpolation through STOPS at height h; (r, g, b, gain)."""
    for i in range(1, len(STOPS)):
        if h <= STOPS[i][0]:
            a, b = STOPS[i - 1], STOPS[i]
            f = (h - a[0]) / (b[0] - a[0])
            return [a[k] + (b[k] - a[k]) * f for k in range(1, 5)]
    return list(STOPS[-1][1:])


def palette(pal):
    for b in range(BANDS):
        w = _stop((b + 0.5) / BANDS)
        g = w[3] * PEAK
        for lv in range(LEVELS):
            v = (lv / (LEVELS - 1)) ** GAMMA
            pal[b * LEVELS + lv] = ((int(w[0] * v * g) << 16)
                                    | (int(w[1] * v * g) << 8)
                                    | int(w[2] * v * g))


def _gauss(y, mu, sigma):
    return math.exp(-((y - mu) / sigma) ** 2)


class Aurora:
    def __init__(self, n):
        self.n = n
        self.I = np.zeros((n, n), dtype=np.float)
        self.T = np.zeros((n, n), dtype=np.float)
        self.idx = np.zeros((n, n), dtype=np.uint8)
        self.x = np.linspace(0.0, 6.2832, n)
        # yb = height above the bottom edge, 0..1 (row 0 is the top).
        yb = [1.0 - r / (n - 1) for r in range(n)]
        # Curtain body: bright low, long soft tail upward. Rays: taller, dim.
        p1 = [_gauss(y, 0.20, 0.16) + 0.55 * _gauss(y, 0.45, 0.30) for y in yb]
        p2 = [0.5 * _gauss(y, 0.50, 0.32) for y in yb]
        m1 = max(p1)
        self.col1 = np.array([[v / m1] for v in p1])  # (n, 1) for broadcasting
        self.col2 = np.array([[v] for v in p2])
        # Band offset per row: LEVELS * band, band 0 at the bottom.
        self.band = np.zeros((n, n), dtype=np.float)
        for r in range(n):
            self.band[r, :] = LEVELS * min(BANDS - 1, int(yb[r] * BANDS))
        self.ph = [random.random() * 6.2832 for _ in range(6)]
        self.t0 = time.monotonic()

    def rows(self, t):
        """Curtain and ray intensity per column, both in 0..1."""
        x = self.x
        ph = self.ph
        # Three incommensurate spatial frequencies: 2-3 curtains across the
        # width that drift, merge and split rather than one standing hump.
        c = 0.5 + 0.5 * np.sin(x * 2.0 + ph[0] + 0.09 * t)
        c = c * (0.5 + 0.5 * np.sin(x * 3.7 + ph[1] + 0.17 * t))
        c = c * (0.7 + 0.3 * np.sin(x * 1.3 + ph[2] - 0.06 * t))
        c = c ** CURTAIN_POW  # sparse: most columns go dark
        breathe = 0.75 + 0.25 * math.sin(0.11 * t + ph[3])
        c = c * breathe
        r = 0.5 + 0.5 * np.sin(x * 7.0 + ph[4] + 1.9 * t)
        r = r * (0.5 + 0.5 * np.sin(x * 11.0 + ph[5] - 2.7 * t))
        r = r * r * c  # narrow spikes, only inside the curtain
        return c, r

    def frame(self):
        t = (time.monotonic() - self.t0) * SPEED
        c, r = self.rows(t)
        I, T = self.I, self.T
        I *= 0.0
        I += c  # broadcast row across all rows
        I *= self.col1  # times the vertical profile, per row
        T *= 0.0
        T += r
        T *= self.col2
        I += T  # <= 1.0 + 0.5
        # Soft clamp into 0..1 without np.clip (allocates 16 KB, ~300 ms):
        # I <- g*I / sqrt(1 + (g*I)^2), all in place through T.
        I *= CLAMP_GAIN
        T *= 0.0
        T += I
        T *= T
        T += 1.0
        T **= -0.5
        I *= T
        I *= LEVELS - 1  # level 0..63, strictly below 63 by construction
        I += self.band
        self.idx[:] = I
        return self.idx


def start(size):
    return Aurora(size)
