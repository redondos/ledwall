"""Gray-Scott reaction-diffusion, simulated on the board in ulab.

Contract every /fx/*.py module meets (see run_fx in code.py):
  SIZE          grid edge; the panel scales it up by WIDTH // SIZE in C
  FPS           target cadence; 0 = as fast as frame() allows
  palette(pal)  fill a displayio.Palette(256): index = field value 0..255
  start(size)   -> object whose frame() returns a (size, size) uint8 ndarray
                   of palette indices

Two measured facts (2026-10-23, this board) shape the code below:

1. Every ulab op costs ~0.8 us per element, so a step is ~22 ms at 32x32 and
   roughly 4x that at 64x64. 32 doubled in C reads as soft blobs at this
   pitch; set SIZE = 64 for crisp edges at a few fps.
2. ALLOCATION IS THE REAL COST. `a + b` allocates a fresh 4 KB array, and
   MicroPython's allocator scans its allocation table past every live and
   dead block before it; in code.py's heap that made the identical step
   101 ms instead of 22, and gc.collect() there costs ~40 ms. So the hot
   loop only uses in-place operators (+=, *=) on scratch arrays
   preallocated here. Not even `T[:] = a`: ulab copies an ndarray RHS before
   assigning (measured 300 ms for 16 KB at 64x64), so a copy is `T *= 0.0;
   T += a`. Keep it that way in new effects.
"""
import math
import random

from ulab import numpy as np

SIZE = 32
FPS = 20
WARMUP_S = 10  # skip the initial seed rings in slot bakes
STEPS = 1  # simulation steps per frame; 2 halves the fps, doubles the pace

# Feed/kill in the "mitosis" corner: spots that split, crawl and never settle.
F = 0.037
K = 0.060
DU = 0.16
DV = 0.08
V_SCALE = 300.0  # ridges sit around 0.3-0.8; the clip in frame() takes overshoot
DEAD_V = 0.02  # max(V) below this = the reaction died out; reseed
MOTION_MIN = 0.05  # RMS V change between checks; below this is nearly static
CHECK_EVERY = 100  # frames between death/motion checks
PEAK = 255  # brightest channel value in the palette

KNOBS = {  # fx/README.md: KEY -> (min, max, step, scope, help)
    "F": (0.025, 0.050, 0.001, "frame", "feed rate; low = sparse spots, high = worms"),
    "K": (0.055, 0.067, 0.001, "frame", "kill rate; pairs with F on Pearson's map"),
    "DU": (0.10, 0.24, 0.01, "frame", "U diffusion; with DV sets ridge width"),
    "DV": (0.04, 0.12, 0.01, "frame", "V diffusion; keep below DU"),
    "STEPS": (1, 4, 1, "frame", "simulation steps per frame; pace vs fps"),
    "V_SCALE": (100.0, 600.0, 10.0, "frame", "V to palette index gain; brightness of ridges"),
    "PEAK": (60, 255, 5, "palette", "brightest channel value"),
}


def palette(pal):
    """Cosine palette (Quilez) with a near-black floor.

    Gray-Scott's V field is mostly 0 with sparse ridges, so the floor stays
    dark (panel current follows mean brightness) and the ridges carry the
    colour: deep blue, teal, amber, white tips.
    """
    for i in range(256):
        t = i / 255.0
        r = 0.5 + 0.5 * math.cos(6.2832 * (t + 0.00))
        g = 0.5 + 0.5 * math.cos(6.2832 * (t + 0.33))
        b = 0.5 + 0.5 * math.cos(6.2832 * (0.5 * t + 0.67))
        k = t * t if t < 0.5 else t  # square the low end: floor near black
        pal[i] = (int(r * k * PEAK) << 16) | (int(g * k * PEAK) << 8) | int(b * k * PEAK)


class GrayScott:
    def __init__(self, size):
        self.n = size
        self.U = np.ones((size, size), dtype=np.float)
        self.V = np.zeros((size, size), dtype=np.float)
        # Scratch: Laplacians, a general temporary, the last watchdog snapshot,
        # and the index frame. Allocated once; see above why that matters.
        self.Lu = np.zeros((size, size), dtype=np.float)
        self.Lv = np.zeros((size, size), dtype=np.float)
        self.T = np.zeros((size, size), dtype=np.float)
        self.checked_V = np.zeros((size, size), dtype=np.float)
        self.idx = np.zeros((size, size), dtype=np.uint8)
        self.frames = 0
        self.seed()

    def seed(self):
        """A few random blobs of V. Noise in U breaks the symmetry so the
        blobs grow into asymmetric, moving structures rather than rings."""
        n = self.n
        self.U[:] = 1.0
        self.V[:] = 0.0
        for _ in range(3 + n // 16):
            r = 2 + n // 32
            cx = random.randrange(r, n - r)
            cy = random.randrange(r, n - r)
            self.V[cy - r:cy + r, cx - r:cx + r] = 1.0
            self.U[cy - r:cy + r, cx - r:cx + r] = 0.5
        for y in range(n):
            for x in range(n):
                self.U[y, x] -= random.random() * 0.05
        self.checked_V *= 0.0
        self.checked_V += self.V

    def lap(self, a, L):
        """5-point Laplacian of a into L, in place. The border stays 0: no
        flux through the panel edge."""
        Li = L[1:-1, 1:-1]
        Li *= 0.0
        Li += a[:-2, 1:-1]
        Li += a[2:, 1:-1]
        Li += a[1:-1, :-2]
        Li += a[1:-1, 2:]
        T = self.T
        T *= 0.0
        T += a
        T *= -4.0
        Li += T[1:-1, 1:-1]

    def step(self):
        U, V, T, Lu, Lv = self.U, self.V, self.T, self.Lu, self.Lv
        self.lap(U, Lu)
        self.lap(V, Lv)
        T *= 0.0
        T += V
        T *= V
        T *= U  # T = U V^2
        # U += DU lap(U) - U V^2 + F (1 - U)   ==   U (1-F) + F + DU lap(U) - T
        U *= 1.0 - F
        U += F
        Lu *= DU
        U += Lu
        U -= T
        # V += DV lap(V) + U V^2 - (F+K) V     ==   V (1-F-K) + DV lap(V) + T
        V *= 1.0 - F - K
        Lv *= DV
        V += Lv
        V += T

    def frame(self):
        for _ in range(STEPS):
            self.step()
        self.frames += 1
        if self.frames % CHECK_EVERY == 0:
            T = self.T
            T *= 0.0
            T += self.V
            T -= self.checked_V
            T *= T
            motion = math.sqrt(float(np.mean(T)))
            if np.max(self.V) < DEAD_V or motion < MOTION_MIN:
                print("fx: gray_scott died out or stalled; reseeding")
                self.seed()
            else:
                self.checked_V *= 0.0
                self.checked_V += self.V
        T = self.T
        T *= 0.0
        T += self.V
        T *= V_SCALE
        # The explicit scheme overshoots (seeded cells push U below 0, V a
        # little past 1) and uint8 assignment range-checks rather than wraps.
        # ulab has no in-place clip, so this is the loop's one allocation.
        self.idx[:] = np.clip(T, 0.0, 255.0)
        return self.idx


def start(size):
    return GrayScott(size)
