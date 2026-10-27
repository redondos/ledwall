"""Clifford attractor: a log-density map of x'=sin(ay)+c*cos(ax), y'=sin(bx)+d*cos(by), building and breathing over black.

## The maths

The Clifford attractor (Paul Bourke, paulbourke.net/fractals/clifford) is
the 2-D map

```
x' = sin(a*y) + c*cos(a*x)
y' = sin(b*x) + d*cos(b*y)
```

For most (a, b, c, d) a point wanders over a fractal set and never repeats.
The picture is a **density map**, not the orbit itself: each frame runs 200k
iterations, bins every hit into the 64x64 grid, and shows `log(1 + count)`
normalised to the brightest bin. A gamma of 2.2 sits on top of that, so the
fold lines where the orbit piles up glow and the interiors read as faint
filigree against black.

## How a frame is made

- **1000 walkers x 200 steps**, each walker continuing from where it stopped
  last frame, all vectorised in numpy (about 27 ms per frame). One walker
  doing 200k steps in a Python loop would use most of the 2 s frame budget.
- **1% of walkers are reseeded each frame**, so parameters that collapse the
  orbit onto a fixed point or a short cycle recover when you move off them. Each
  frame's first 4 steps are not binned (`SKIP`), which hides the reseeded
  walkers' transients.
- **The accumulator decays by 0.90 per frame**, so it remembers about 10 frames.
  The image builds and breathes instead of flickering, and a knob change
  cross-fades from the old shape to the new one over about a second.
- **Auto-framing**: the 0.2-99.8 percentile extent of each frame's hits sets
  the view, eased 20% per frame, with square pixels and a 6% margin. Any
  a, b, c, d stays centred and fills the panel.
- `DRIFT` adds a slow sine wobble to all four parameters, at incommensurate
  rates (1, 0.618, 0.414, 0.732) so they never fall into lockstep. The shape keeps
  morphing even when nobody touches it.

## Knobs

- **A, B** (-2..2): the frequencies. They set how many lobes and folds there
  are; values near +-2 give more tangled sets.
- **C, D** (-2..2): how much each axis feeds back on itself. Near 0 the set
  thins to a few curves; near +-1 and beyond it thickens into lobes.
- **BRIGHT**: peak channel. Mean luma ran 7-17 at 160 across the sets below.
- **HUE**: filigree colour in degrees (200 = cyan-blue). The densest bins shade
  towards white.
- **DRIFT**: how far a-d wander around the knob values. 0 is still, 0.15
  gently alive, 0.4 and up visits quite different attractors.
- **PERIOD**: seconds per drift cycle. Lower is a faster morph.

## Worth trying

- `A -1.4, B 1.6, C 1.0, D 0.7`: Bourke's reference set (the default), two
  big swirled lobes.
- `A 1.7, B 1.7, C 0.6, D 1.2`: denser, more lit (about 38%).
- `A -1.7, B 1.3, C -0.1, D -1.2`: sparse and delicate, the darkest of the
  three (mean luma 7-10). Good for night.
- `DRIFT 0`, then step one knob by 0.05 at a time, and watch it cross-fade.

## What did not work

- **Plain `log(1 + count)`**, as specified, flattened the dense lobes into a
  slab at about 70% of peak. Mean luma was 24-27, too bright for the bedroom,
  and the filigree was lost. Adding the gamma of 2.2 fixed both.
- **Without SKIP**, reseeded walkers scattered stray dots outside the set on
  their first few steps.
"""
import numpy as np

FPS = 8

A = -1.4          # Bourke's reference set
B = 1.6
C = 1.0
D = 0.7
BRIGHT = 160
HUE = 200.0
KNOBS = {
    "A": (-2.0, 2.0, 0.05, "frame", "a in sin(a*y) + c*cos(a*x)"),
    "B": (-2.0, 2.0, 0.05, "frame", "b in sin(b*x) + d*cos(b*y)"),
    "C": (-2.0, 2.0, 0.05, "frame", "c, weight of cos(a*x) in x'"),
    "D": (-2.0, 2.0, 0.05, "frame", "d, weight of cos(b*y) in y'"),
    "BRIGHT": (40, 255, 5, "frame", "brightest channel value"),
    "HUE": (0.0, 360.0, 5.0, "frame", "colour of the filigree, degrees"),
    "DRIFT": (0.0, 0.5, 0.01, "frame", "how far a,b,c,d wander around their knob values (0 = still)"),
    "PERIOD": (10.0, 300.0, 5.0, "frame", "seconds per slow drift cycle; lower = faster morph"),
}
DRIFT = 0.15
PERIOD = 60.0
# incommensurate rates + phases, so the four parameters never fall back into lockstep
_RATES = np.array([1.0, 0.618, 0.414, 0.732])
_PHASE = np.array([0.0, 1.7, 3.1, 4.6])

ITERS = 200_000          # hits binned per frame
WALKERS = 1000           # independent orbits, each continued from its last point
STEPS = ITERS // WALKERS
DECAY = 0.90             # accumulator kept per frame: builds over ~10 frames, never flickers
RESEED = 0.01            # share of walkers restarted per frame, so a collapsed orbit recovers
FLOOR = 0.08             # normalised level below which a bin is black
GAMMA = 2.2              # on top of log(1+count): without it the log map flattens the dense
                         # lobes into a slab at ~0.7 (mean luma 25) and the filigree is lost
SKIP = 4                 # first steps of each frame not binned: restarted walkers' transients


def start(geo):
    return State(geo)


def hue_rgb(h):
    h = (float(h) % 360.0) / 60.0
    i, f = int(h) % 6, h - int(h)
    return np.array([(1, f, 0), (1 - f, 1, 0), (0, 1, f),
                     (0, 1 - f, 1), (f, 0, 1), (1, 0, 1 - f)][i], dtype=float)


class State:
    def __init__(self, geo):
        self.w, self.h = geo.width, geo.height
        self.rng = np.random.default_rng()
        self.x = self.rng.uniform(-1, 1, WALKERS)
        self.y = self.rng.uniform(-1, 1, WALKERS)
        self.acc = np.zeros(self.w * self.h)
        self.box = None          # smoothed (x0, x1, y0, y1), so a knob change re-frames gently

    def frame(self, t):
        wob = float(DRIFT) * np.sin(2 * np.pi * t / max(float(PERIOD), 1.0) * _RATES + _PHASE)
        a, b, c, d = np.array([A, B, C, D], dtype=float) + wob
        x, y = self.x, self.y
        k = max(1, int(WALKERS * RESEED))
        i = self.rng.integers(0, WALKERS, k)
        x[i] = self.rng.uniform(-1, 1, k)
        y[i] = self.rng.uniform(-1, 1, k)

        xs = np.empty((STEPS, WALKERS))
        ys = np.empty((STEPS, WALKERS))
        for s in range(STEPS):
            x, y = np.sin(a * y) + c * np.cos(a * x), np.sin(b * x) + d * np.cos(b * y)
            xs[s] = x
            ys[s] = y
        self.x, self.y = x, y

        # frame the attractor: robust extent of this frame's hits, eased
        xs, ys = xs[SKIP:], ys[SKIP:]
        new = np.array([*np.percentile(xs, (0.2, 99.8)), *np.percentile(ys, (0.2, 99.8))])
        self.box = new if self.box is None else 0.8 * self.box + 0.2 * new
        x0, x1, y0, y1 = self.box
        sx, sy = max(x1 - x0, 1e-3), max(y1 - y0, 1e-3)
        scale = 0.94 * min(self.w / sx, self.h / sy)          # square pixels, small margin
        px = ((xs - (x0 + x1) / 2) * scale + self.w / 2).astype(np.int64).ravel()
        py = (((y0 + y1) / 2 - ys) * scale + self.h / 2).astype(np.int64).ravel()
        ok = (px >= 0) & (px < self.w) & (py >= 0) & (py < self.h)
        hits = np.bincount(py[ok] * self.w + px[ok], minlength=self.w * self.h)

        self.acc *= DECAY
        self.acc += hits
        lv = np.log1p(self.acc)
        top = lv.max()
        if top > 0:
            lv /= top
        lv[lv < FLOOR] = 0.0
        lv = lv ** GAMMA
        lv = lv.reshape(self.h, self.w)

        col = hue_rgb(HUE)
        core = lv ** 4 * 0.35                                  # densest bins warm toward white
        rgb = (lv[..., None] * col + core[..., None] * (1 - col)) * float(BRIGHT)
        return np.clip(rgb, 0, 255).astype(np.uint8)
