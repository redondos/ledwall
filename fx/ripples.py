"""Dark water: raindrop rings and slow travelling waves on a black surface.

Same /fx contract as gray_scott.py (SIZE, FPS, palette(), start().frame()).

Physics is the discrete 2D wave equation in its cheapest form (Hugo Elias):
    next = (left + right + up + down) / 2 - prev,  then damped
over three height buffers rotated each step. The border stays 0, so waves
reflect off the panel edge like a tank wall. Two sources: raindrops (5x5
impulses, so each ring starts as a visible circle) and a weak sinusoidal
wave maker that relocates every WAVE_MOVE_S, so something is always moving.

Look: shading by SLOPE (x+y gradient, a light low on one side). The calm
surface and a dead zone around it are black; the lit side of a crest runs
deep blue -> cyan -> white, the shadowed side a faint navy. Mostly black by
construction: only moving edges carry light.

ALLOCATION RULES, measured on this board at 64x64 (2026-10-23):
  - in-place ops on views (`Ni += cur[2:, 1:-1]`, `Ni *= 0.5`): ~1 ms each
  - `Ni[:] = cur[:-2, 1:-1]`: ulab copies the RHS first -> 16 KB alloc ->
    250-340 ms. Never assign an ndarray into a slice; use `x *= 0; x += v`.
  - `np.clip(S, 0, 255)`: a 16 KB result -> 300-400 ms. Clamp with in-place
    math instead (the soft clamp in frame(), which needs `**=`).
  - `S[:] = 0.0` (scalar) and `idx[:] = S` (dtype conversion) are fine.
"""
import math
import random
import time

from ulab import numpy as np

SIZE = 64
FPS = 0  # flat out; code.py still yields a sliver per frame
WARMUP_S = 15  # slot bakes: the first drops land on a flat, black tank

DAMP = 0.988  # energy kept per step: rings fade before they muddle the tank
DROP_EVERY = (8, 36)  # frames between raindrops, before RAIN scales it
RAIN = 1.0  # drop rate multiplier
DROP_AMP = (0.5, 1.1)
DROP_R = 2  # 5x5 impulse: the ring starts as a circle, not a dot
SPLASH_CHANCE = 0.10  # heavier drop with satellites
WAVE_AMP = 0.05  # wave maker push per frame (sinusoidal)
WAVE_PERIOD_F = 26  # frames per wave-maker cycle (ring spacing)
WAVE_MOVE_S = 18.0  # wave maker relocates this often
SLOPE_GAIN = 1.2  # slope scale before the soft clamp; higher = harder edges
CALM = 128
DEAD = 14  # |index - CALM| below this renders black

KNOBS = {  # fx/README.md: KEY -> (min, max, step, scope, help)
    "RAIN": (0.0, 4.0, 0.1, "frame", "raindrops per unit time; 0 = wave maker only"),
    "SPLASH_CHANCE": (0.0, 0.6, 0.05, "frame", "share of drops that splash"),
    "DAMP": (0.950, 0.998, 0.001, "frame", "energy kept per step; higher = longer rings"),
    "WAVE_AMP": (0.0, 0.15, 0.01, "frame", "wave maker strength; 0 = rain only"),
    "WAVE_PERIOD_F": (8, 60, 1, "frame", "frames per wave cycle; ring spacing"),
    "SLOPE_GAIN": (0.4, 3.0, 0.1, "frame", "contrast of the crests"),
    "DEAD": (0, 40, 1, "palette", "band around calm that renders black"),
}


def palette(pal):
    """Black around the calm midpoint; the lit side of a crest climbs deep
    blue -> cyan -> white, the shadowed side sinks to a faint navy."""
    anchors = (
        (0, (0, 10, 60)),  # deepest shadow side of a crest
        (CALM - DEAD, (0, 0, 0)),
        (CALM + DEAD, (0, 0, 0)),
        (168, (0, 30, 110)),
        (200, (20, 120, 200)),
        (232, (90, 200, 240)),
        (255, (240, 252, 255)),  # specular tip
    )
    for (i0, c0), (i1, c1) in zip(anchors, anchors[1:]):
        for i in range(i0, i1 + 1):
            t = (i - i0) / (i1 - i0) if i1 > i0 else 0.0  # DEAD = 0: both anchors at CALM
            r = int(c0[0] + (c1[0] - c0[0]) * t)
            g = int(c0[1] + (c1[1] - c0[1]) * t)
            b = int(c0[2] + (c1[2] - c0[2]) * t)
            pal[i] = (r << 16) | (g << 8) | b


class Ripples:
    def __init__(self, size):
        self.n = size
        self.prev = np.zeros((size, size), dtype=np.float)
        self.cur = np.zeros((size, size), dtype=np.float)
        self.nxt = np.zeros((size, size), dtype=np.float)
        self.S = np.zeros((size, size), dtype=np.float)  # slope
        self.T = np.zeros((size, size), dtype=np.float)  # clamp scratch
        self.idx = np.zeros((size, size), dtype=np.uint8)
        self.until_drop = 2
        self.phase = 0
        self.wave_t0 = -1e9
        self.wx = self.wy = size // 2

    def drop(self, x, y, amp, r=DROP_R):
        n = self.n
        x0, x1 = max(x - r, 1), min(x + r + 1, n - 1)
        y0, y1 = max(y - r, 1), min(y + r + 1, n - 1)
        if x1 > x0 and y1 > y0:
            self.cur[y0:y1, x0:x1] -= amp  # a drop pushes the surface down

    def wave_maker(self, now):
        if now - self.wave_t0 > WAVE_MOVE_S:
            self.wave_t0 = now
            n = self.n
            self.wx = random.randrange(n // 6, n - n // 6)
            self.wy = random.randrange(n // 6, n - n // 6)
        self.phase = (self.phase + 1) % WAVE_PERIOD_F
        push = WAVE_AMP * math.sin(6.2832 * self.phase / WAVE_PERIOD_F)
        self.cur[self.wy - 1:self.wy + 2, self.wx - 1:self.wx + 2] += push

    def rain(self):
        self.until_drop -= 1
        if self.until_drop > 0:
            return
        if RAIN <= 0.0:
            self.until_drop = DROP_EVERY[1]  # look again later; no drop
            return
        self.until_drop = max(1, int(random.randrange(*DROP_EVERY) / RAIN))
        n = self.n
        x = random.randrange(3, n - 3)
        y = random.randrange(3, n - 3)
        amp = DROP_AMP[0] + random.random() * (DROP_AMP[1] - DROP_AMP[0])
        if random.random() < SPLASH_CHANCE:
            self.drop(x, y, amp * 1.6, r=DROP_R + 1)
            for _ in range(3):
                self.drop(x + random.randrange(-6, 7), y + random.randrange(-6, 7),
                          amp * 0.4, r=1)
        else:
            self.drop(x, y, amp)

    def step(self):
        prev, cur, nxt = self.prev, self.cur, self.nxt
        Ni = nxt[1:-1, 1:-1]
        Ni *= 0.0
        Ni += cur[:-2, 1:-1]
        Ni += cur[2:, 1:-1]
        Ni += cur[1:-1, :-2]
        Ni += cur[1:-1, 2:]
        Ni *= 0.5
        Ni -= prev[1:-1, 1:-1]
        nxt *= DAMP
        # rotate: the old prev becomes next step's scratch
        self.prev, self.cur, self.nxt = cur, nxt, prev

    def frame(self):
        self.wave_maker(time.monotonic())
        self.rain()
        self.step()
        cur, S, T = self.cur, self.S, self.T
        # Slope along x + y: light from the top-left.
        S[:] = 0.0
        Sx = S[:, 1:-1]
        Sx += cur[:, 2:]
        Sx -= cur[:, :-2]
        Sy = S[1:-1, :]
        Sy += cur[2:, :]
        Sy -= cur[:-2, :]
        S *= SLOPE_GAIN
        # Soft clamp s -> s / sqrt(1 + s^2) in (-1, 1), all in place, then
        # into 1..255 so the uint8 conversion can never range-fail.
        T *= 0.0
        T += S
        T *= S
        T += 1.0
        T **= -0.5
        S *= T
        S *= 127.0
        S += CALM
        self.idx[:] = S
        return self.idx


def start(size):
    return Ripples(size)
