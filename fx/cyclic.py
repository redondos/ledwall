"""Cyclic cellular automaton: random noise organising itself into rotating spiral waves.

## The rule

Each cell holds a state 0..`STATES`-1. Every step, all at once: a cell whose
**next** state, (s + 1) mod `STATES`, is already held by at least `THRESHOLD`
of its four neighbours (up, down, left, right, wrapping at the edges)
advances to it; otherwise it holds. Nothing ever goes backwards. This is
Griffeath's cyclic CA, the discrete cousin of Greenberg-Hastings excitable
media, also called rock-paper-scissors: each state is eaten by the next one.

## Why spirals appear

From noise, any pair of adjacent cells in states s and s+1 is a tiny wave:
the s cell gets eaten, then its other neighbours. Most of these fronts run
into each other and annihilate, so the first few seconds are **debris**:
small flickering droplets. But a 2x2 patch whose states climb all the way
round the cycle (a **defect**, winding number +-1) can never be undone: the
front around it has no end, so it keeps turning, and every turn emits
another arm. Defects eat the debris around them, and what is left is a few
spiral cores pumping bands across the panel. Each cell then cycles once
every `STATES` frames, so a spiral turns once per `STATES` frames.

Measured at the defaults (STATES 12, 64x64, wrapping): defects (2x2
plaquettes with non-zero winding) fall from about 1,450 at frame 0 to 775 at
frame 30, 17 at frame 100 and then 6, steady through frame 1,500. At 8 fps
that is about 12 s from noise to spirals. Over 8 random seeds it organised
(12 or fewer cores) by frame 90-340, ending on 1-18 cores.

## Knobs

- **STATES** (4-16, rebuilds): the width of the cycle. It sets the spacing
  of the arms and how long organising takes. 4-8 settle in a few seconds
  into many small spirals and a busy lattice (60-800 defects). 11-12 give a
  few big, clean spirals. 13 and up form bigger ones more slowly but can
  **fixate**: every front stalls and the panel freezes (8 random seeds over
  2,400 steps: 13 froze 1/8, 14 3/8, 16 6/8, at about steps 300-800). A
  frozen panel is detected (`np.sum` of the advance mask every 16 frames)
  and reseeded with fresh noise.
- **THRESHOLD** (1-3): see below. With four neighbours only **1** keeps
  moving.
- **SEED_DENSITY** (0.9-1.0, rebuilds): the share of cells seeded with
  random states; the rest start at 0 (black).
- **BRIGHT** (85-255, palette): the peak channel. At 90 the default runs at
  a mean luminance of about 17; 255 is about 49.

**Palette.** Index 0 is pure black. A state s maps to index 254 s /
(STATES - 1), so the top state always reaches `BRIGHT` whatever STATES is.
Along the cycle the hue walks deep blue -> violet -> red -> amber, and the
level rises on gamma 2.2. Each arm reads as a band that brightens to amber
at its leading edge and drops to black behind it.

## Worth trying

- `STATES 12, THRESHOLD 1` (default): a few large spirals, steady.
- `STATES 11`: organises fastest into big spirals (frames 70-90 in 7 of 8
  seeds), 4-16 cores.
- `STATES 6-8`: a dense, fast lattice of small spirals. Busier, and at
  STATES 4 a bit brighter (mean 22 against 17).
- `STATES 14-16`: slow, large spirals that sometimes freeze and reseed,
  so it plays as growth, freeze, regrow.

## How it runs on the board (ulab)

The brief asked for `np.roll` on the four shifts and a sum of `==` booleans.
Under ulab both of those **allocate** a fresh 64x64 array on every call
(eight or more per frame), which the allocation rules forbid in `frame()`.
So the same maths is built in place on five float buffers and one uint8
index, all allocated in `start()`:

- **roll**: `X *= 0`, then two slice adds (the body and the wrapped row or
  column). This is exactly `np.roll`, with no temporary.
- **== as arithmetic**: d = N - (S+1) is in -k..k-2, and N is the next
  state iff d is 0 or -k. With z = d + k/2 that is z^2 == k^2/4, otherwise
  |z^2 - k^2/4| >= k - 1. So `1/((z^2 - k^2/4)^2 + 1e-3)` is 1000 for a
  match and under 0.12 for a miss, giving a boolean from `*=`, `-=`, `+=`
  and `**= -1`.
- **count >= THRESHOLD**: the soft clamp s/sqrt(1+s^2) of
  count - (T - 0.5)*1000, as in aurora.
- **exactness**: x + 1.5*2^23 - 1.5*2^23 rounds to an integer in float32
  (1.5*2^52 for float64; probed once in `start()`). It snaps the state
  back to exact integers every frame and does the wrap k -> 0 as a floor.

Verified against a plain numpy `np.roll`/`==` reference: 0 cell mismatches
over 1,500 frames, in float32 and float64, for STATES 4/5/12/16 and
THRESHOLD 1/2/3.

**Cost**: about 65 full-grid in-place ops per frame, no allocation. At the
~1 ms per in-place op measured for ripples that is ~65-70 ms, inside the
125 ms that FPS 8 allows. gray_scott's 0.8 us/element figure would make it
~210 ms (about 5 fps). The board's `fx: cyclic` frame-time line is the real
answer. A reseed is a 4,096-iteration Python loop, a one-off hitch.

## What did not work

- **THRESHOLD 2 and 3 with four neighbours.** From noise they freeze within
  a few frames. Seeded with pinwheels (1 or 4 cores, with and without 30%
  noise) for STATES 4-16 they also stopped dead within 100 steps, in all 30
  runs. A curved front needs a cell with 2+ next-state neighbours among 4,
  which only a perfect diagonal staircase provides. Spirals at higher
  thresholds need a bigger neighbourhood (Moore, range 2+), which this
  brief and frame budget rule out. On the panel, 2-3 show static debris
  that reseeds every 2 s.
- **SEED_DENSITY below 0.9.** The unseeded 0 cells form one connected
  domain that the first wave synchronises. The whole panel then pulses in
  step, mean luminance swinging 0 -> 56 every STATES frames: a full-panel
  blink. At 0.05-0.6 that happened in every run (6 seeds each), at 0.7-0.85
  in 2-5 of 6, and at 0.9-1.0 in none. Hence the slider floor.
- **Exact soft steps instead of the integer snap.** s/sqrt(1+s^2) at gain
  1e5 is +-1 on paper, but in float32 it lands an ulp off. The state
  drifted and the first version disagreed with the reference.
- **A palette indexed by 256/STATES**: the top state only reached 56-94%
  of `BRIGHT`, under the validator's peak-64 floor at low BRIGHT. Indexing
  by 254/(STATES-1) fixed it.
"""
import random

from ulab import numpy as np

SIZE = 64
FPS = 8
WARMUP_S = 20       # slot bakes: the random seed takes ~15 s to organise into spirals

STATES = 12          # number of colours in the cycle
THRESHOLD = 1        # neighbours (of 4) that must already hold my next state
SEED_DENSITY = 1.0   # share of cells seeded with a random state; the rest start at 0
BRIGHT = 90          # brightest channel value in the palette
GAMMA = 2.2          # level curve inside each band
CHECK_EVERY = 16     # frames between fixation checks (np.sum is a full pass)

KNOBS = {  # KEY -> (min, max, step, scope, help)
    "STATES": (4, 16, 1, "start", "colours in the cycle; more = wider, slower-forming spirals"),
    "THRESHOLD": (1, 3, 1, "frame", "neighbours (of 4) that must hold my next state before I advance"),
    "SEED_DENSITY": (0.9, 1.0, 0.01, "start", "share of cells seeded with random noise; the rest start black"),
    "BRIGHT": (85, 255, 5, "palette", "brightest channel value"),
}

EPS = 1.0e-3         # a matching neighbour contributes 1/EPS to the count, a miss < 0.12
M32 = 12582912.0     # 1.5 * 2^23: x + M - M rounds to an integer in float32
M64 = 6755399441055744.0   # 1.5 * 2^52: the same in float64


def palette(pal):
    """Index 0 is black. A live state s maps to index ~ 254 s / (STATES - 1),
    so the top state is always index 254 whatever STATES is. Along the cycle
    the hue walks deep blue -> violet -> red -> amber and the level rises on a
    gamma curve: each spiral arm is a band that brightens toward amber at its
    leading edge and falls to black behind it."""
    pal[0] = 0x000000
    for i in range(1, 256):
        f = min(1.0, i / 254.0)
        v = BRIGHT * (f ** GAMMA)
        h = 6.0 * ((0.62 + 0.50 * f) % 1.0)
        k = int(h)
        x = h - k
        rgb = ((1, x, 0), (1 - x, 1, 0), (0, 1, x), (0, 1 - x, 1), (x, 0, 1), (1, 0, 1 - x))[k % 6]
        r, g, b = (0.15 + 0.85 * c for c in rgb)   # a little white, so dim levels are not single channels
        pal[i] = (int(r * v) << 16) | (int(g * v) << 8) | int(b * v)


class Cyclic:
    def __init__(self, size):
        n = self.n = size
        self.k = int(STATES)
        self.S = np.zeros((n, n), dtype=np.float)    # state 0..k-1, exact small integers
        self.P = np.zeros((n, n), dtype=np.float)    # S + 1 - k/2, the centred target
        self.X = np.zeros((n, n), dtype=np.float)    # neighbour scratch
        self.Y = np.zeros((n, n), dtype=np.float)    # scratch
        self.C = np.zeros((n, n), dtype=np.float)    # weighted count, then advance 0/1
        self.idx = np.zeros((n, n), dtype=np.uint8)
        # The rounding constant depends on the float width: the board's ulab is
        # float32, the server's simulator may be float64. Probe once.
        t = np.zeros((1,), dtype=np.float)
        t += 1.0
        t += 1.0 / 1073741824.0           # 2^-30: lost in float32, kept in float64
        t -= 1.0
        self.magic = M32 if t[0] == 0.0 else M64
        self.frames = 0
        self.seed()

    def seed(self):
        n, k, S = self.n, self.k, self.S
        S *= 0.0
        d = float(SEED_DENSITY)
        for y in range(n):
            for x in range(n):
                if random.random() < d:
                    S[y, x] = random.randrange(k)

    def _neighbour(self, dy, dx):
        """X = S rolled by (dy, dx) with wrap, i.e. np.roll(S, ...), built in place
        from two slice adds so nothing is allocated."""
        X, S = self.X, self.S
        X *= 0.0
        if dy == 1:
            X[1:, :] += S[:-1, :]
            X[:1, :] += S[-1:, :]
        elif dy == -1:
            X[:-1, :] += S[1:, :]
            X[-1:, :] += S[:1, :]
        elif dx == 1:
            X[:, 1:] += S[:, :-1]
            X[:, :1] += S[:, -1:]
        else:
            X[:, :-1] += S[:, 1:]
            X[:, -1:] += S[:, :1]

    def step(self):
        k = float(self.k)
        mg = self.magic
        S, P, X, Y, C = self.S, self.P, self.X, self.Y, self.C
        P *= 0.0
        P += S
        P += 1.0 - 0.5 * k
        C *= 0.0
        q = 0.25 * k * k
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            self._neighbour(dy, dx)
            # d = N - (S+1) lies in -k..k-2 and N is my next state iff d is 0 or
            # -k (the wrap k-1 -> 0). With z = d + k/2 that is z^2 == k^2/4, and
            # otherwise |z^2 - k^2/4| >= k - 1. So 1/((z^2 - k^2/4)^2 + EPS) is
            # 1/EPS for a match and under 0.12 for a miss: a boolean, in place.
            X -= P
            X *= X
            X -= q
            X *= X
            X += EPS
            X **= -1.0
            C += X
        # advance where matches >= THRESHOLD: C = matches/EPS + (< 0.5), so the
        # soft clamp s/sqrt(1+s^2) of C - (T - 0.5)/EPS sits within 2e-6 of +-1
        C -= (float(THRESHOLD) - 0.5) / EPS
        Y *= 0.0
        Y += C
        Y *= C
        Y += 1.0
        Y **= -0.5
        C *= Y
        C += 1.0
        C *= 0.5
        S += C
        S += mg                           # snap to the nearest integer: exact 0..k
        S -= mg
        # wrap k -> 0: floor(S/k) by rounding S/k - 1/2 + 1/(2k)
        Y *= 0.0
        Y += S
        Y *= 1.0 / k
        Y += 0.5 / k - 0.5
        Y += mg
        Y -= mg
        Y *= k
        S -= Y

    def frame(self):
        self.step()
        self.frames += 1
        if self.frames % CHECK_EVERY == 0 and np.sum(self.C) < 0.5:
            print("fx: cyclic froze; reseeding")
            self.seed()
        Y = self.Y
        Y *= 0.0
        Y += self.S
        Y *= 254.0 / (self.k - 1)
        Y += 0.5                          # top state -> 254.5, never past the uint8 range
        self.idx[:] = Y
        return self.idx


def start(size):
    return Cyclic(size)
