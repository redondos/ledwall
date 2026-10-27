"""Gray-Scott reaction-diffusion, simulated on the board in ulab.

Contract every /fx/*.py module meets (see run_fx in code.py):
  SIZE          grid edge; the panel scales it up by WIDTH // SIZE in C
  FPS           target cadence; 0 = as fast as frame() allows
  palette(pal)  fill a displayio.Palette(256): index = field value 0..255
  start(size)   -> object whose frame() returns a (size, size) uint8 ndarray
                   of palette indices

Three measured facts (2026-10-23 and 2026-10-27, this board and the
simulator) shape the code below:

1. Every ulab op costs ~0.8 us per element, so a step is ~22 ms at 32x32 and
   roughly 4x that at 64x64. The effect runs at 64x64 anyway, because of 3.
2. ALLOCATION IS THE REAL COST. `a + b` allocates a fresh 4 KB array, and
   MicroPython's allocator scans its allocation table past every live and
   dead block before it; in code.py's heap that made the identical step
   101 ms instead of 22, and gc.collect() there costs ~40 ms. So the hot
   loop only uses in-place operators (+=, *=) on scratch arrays
   preallocated here. Not even `T[:] = a`: ulab copies an ndarray RHS before
   assigning (measured 300 ms for 16 KB at 64x64), so a copy is `T *= 0.0;
   T += a`. Keep it that way in new effects.
3. NO SETTING KEEPS MOVING AT 32x32 (#1446). The original "mitosis" corner
   (F 0.037, K 0.060) with a zero-flux border settled into a still border
   ridge by frame ~500 every time, and no F/K on a 32x32 grid, with fixed or
   wrap-around edges, both stayed alive and kept moving over 8,000 frames.
   What does: a 64x64 torus in the chaotic band, F 0.018 / K 0.051 —
   8/8 seeds alive and never still over 20,000 frames in the simulator.
   Wrap-around edges also remove the bright border ridge the fixed edge drew.
"""
import math
import random

from ulab import numpy as np

SIZE = 64
FPS = 0  # flat out: the 64x64 step is the frame budget
WARMUP_S = 40  # seed squares -> rings -> crawling spots takes ~480 steps
STEPS = 1  # simulation steps per frame; 2 halves the fps, doubles the pace

# Feed/kill in the chaotic band: spots and arcs that crawl, split and merge
# without settling (see 3. above).
F = 0.018
K = 0.051
DU = 0.16
DV = 0.08
GAIN = 4.0  # V -> brightness: level = 255 s / (1 + s), s = (GAIN V)^2
DEAD_V = 0.02  # max(V) below this = the reaction died out; reseed
MOTION_MIN = 0.01  # RMS V change between checks; below this = stalled (backstop)
CHECK_EVERY = 100  # frames between death/motion checks
PEAK = 255  # brightest channel value in the palette
CHUNK_ROWS = 8  # rows per float -> uint8 conversion; see frame()

KNOBS = {  # fx/README.md: KEY -> (min, max, step, scope, help)
    "F": (0.010, 0.050, 0.001, "frame", "feed rate; low = sparse spots, high = worms"),
    "K": (0.045, 0.067, 0.001, "frame", "kill rate; pairs with F on Pearson's map"),
    "DU": (0.10, 0.18, 0.01, "frame", "U diffusion; with DV sets ridge width (stable below 0.19)"),
    "DV": (0.04, 0.12, 0.01, "frame", "V diffusion; keep below DU"),
    "STEPS": (1, 4, 1, "frame", "simulation steps per frame; pace vs fps"),
    "GAIN": (1.0, 12.0, 0.5, "frame", "V to brightness gain; how bright the spots read"),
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
        # Shifted adds and the float -> uint8 conversion, as pairs of views
        # bound ONCE: `x += y` on a view held in a variable adds in place.
        # `L[1:, :] += a[:-1, :]` (subscript form) measured 11.7 ms each in
        # the REPL on this board; bound views measured 0.4-0.8 ms in code.py.
        self.pairs_u = self.shifts(self.Lu, self.U)
        self.pairs_v = self.shifts(self.Lv, self.V)
        self.chunks = [(self.idx[r:r + CHUNK_ROWS, :], self.T[r:r + CHUNK_ROWS, :])
                       for r in range(0, size, CHUNK_ROWS)]
        self.seed()

    @staticmethod
    def shifts(L, a):
        """Views of L and of a such that adding each pair's source onto its
        target gives every cell its four wrapped neighbours."""
        return (
            (L[1:, :], a[:-1, :]),
            (L[:-1, :], a[1:, :]),
            (L[:, 1:], a[:, :-1]),
            (L[:, :-1], a[:, 1:]),
            (L[0, :], a[-1, :]),
            (L[-1, :], a[0, :]),
            (L[:, 0], a[:, -1]),
            (L[:, -1], a[:, 0]),
        )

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

    def lap(self, a, L, pairs):
        """5-point Laplacian of a into L, in place, on a torus: the panel's
        edges wrap, so nothing piles up against them."""
        T = self.T
        T *= 0.0
        T += a
        T *= -4.0
        L *= 0.0
        L += T
        for dst, src in pairs:
            dst += src

    def step(self):
        U, V, T, Lu, Lv = self.U, self.V, self.T, self.Lu, self.Lv
        self.lap(U, Lu, self.pairs_u)
        self.lap(V, Lv, self.pairs_v)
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
            if not (np.max(self.V) >= DEAD_V and motion >= MOTION_MIN):  # NaN-safe
                print("fx: gray_scott died out or stalled; reseeding")
                self.seed()
            else:
                self.checked_V *= 0.0
                self.checked_V += self.V
        # level = 255 s / (1 + s), s = (GAIN V)^2 == 255 - 255 / (1 + s), in
        # place: >= 0 even where the explicit scheme overshoots V negative,
        # <= 255 always, so the uint8 conversion can never range-fail. No
        # np.clip: at 64x64 it allocates 16 KB and costs 300-400 ms.
        T = self.T
        T *= 0.0
        T += self.V
        T *= GAIN
        T *= T
        T += 1.0
        T **= -1.0
        T *= -255.0
        T += 255.0
        # Convert 8 rows at a time. `idx[:] = T` allocates its uint8 result
        # in ONE 4.3 KB block, and on this board that single request cost
        # ~250 ms every frame in most starts (3-4 fps; the same file ran
        # 12 fps in the others, 2026-10-27: free memory flat vs falling
        # ~9 KB a frame, i.e. a full collection per frame, inferred).
        # 512 B temporaries are the size every other op here already makes.
        for dst, src in self.chunks:
            dst[:] = src
        return self.idx


def start(size):
    return GrayScott(size)
