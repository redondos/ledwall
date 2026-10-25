"""Caustics: the thin bright net of sunlight on a pool floor, drifting over black.

## The maths

The water surface is a sum of plane waves, and the light net is drawn where
that sum crosses zero. Each **layer** is three waves 120 degrees apart at one
scale. `DEPTH` stacks layers at relative scales 1, 0.57 and 0.33 (amplitudes
1, 0.7, 0.45), each rotated and drifting at its own rate:

```
f(x, y, t) = sum_i  a_i * sin(kx_i*x + ky_i*y + phase_i(t))
d          = |f| / |grad f|                 # distance to the crest, in px
ridge      = (1 - min(1, d / REACH_PX))^SHARP * min(1, |grad f| / (FOCUS * rms_grad))
```

- **`d` is a distance, not a field value.** It keeps the crest about a pixel
  wide everywhere (see "what did not work").
- **The last factor is "focus"**: where the surface is steep, the light piles
  up. Knots of the net glow, and slack stretches stay dim, instead of one flat
  line weight everywhere. `rms_grad = sqrt(sum a_i^2 k_i^2 / 2)` is analytic,
  so there are no per-frame statistics.
- **The colour** blends from cyan on dim crest pixels to warm white on the
  brightest ones, mixed on `ridge^2`.

## Why it is separable (board-effect candidate)

A plane wave in any direction is rank 2, and so is its derivative:

```
sin(kx*x + ky*y + p) = outer(cos(ky*y + p), sin(kx*x)) + outer(sin(ky*y + p), cos(kx*x))
cos(kx*x + ky*y + p) = outer(cos(ky*y + p), cos(kx*x)) - outer(sin(ky*y + p), sin(kx*x))
d/dx = kx * cos(...),   d/dy = ky * cos(...)
```

- **Trig only touches 64-long vectors**: 4 calls per wave, 36 at `DEPTH 3`.
- **`f`, `fx` and `fy` are built only from outer products and adds.**
- **One elementwise pass at the end**: hypot, divide, clip, power, multiply into
  colour. ulab has every op in it.
- **No per-pixel trig, no noise lookup, no neighbourhood.**

Porting means swapping `np.outer` for ulab's and keeping the rest.

## Knobs

Measured on the server preview (64x64, 40 frames), defaults unless stated:

- **SCALE**: cell size. At 1.0 the largest layer's wavelength is 24 px.
  - 0.6: busy small tiles, 28% lit, mean 12.
  - 2.0: a few big lazy cells, 9% lit, mean 3.5.
- **SPEED**: drift rate. Phases are integrated per frame, so a change never
  jumps the picture; 0 freezes it. The three waves in a layer drift at slightly
  different speeds, so the net morphs and reconnects instead of sliding.
- **SHARP**: the exponent, which sets how thin the net is.
  - 6: soft ribbons, 34% lit, mean 15.
  - 14 (default): hairlines, 17% lit, mean 7.
  - 30: broken threads, 8% lit, mean 3.5.
- **DEPTH**: layers, 1 to 3.
  - 1: a clean mesh of big cells, 12% lit.
  - 2 (default): an irregular pool net.
  - 3: adds a fine secondary web, 21% lit.
- **BRIGHT**: peak channel. 160 gives mean 7; 255 gives mean 12.

## Worth trying

- `DEPTH 1, SHARP 10, SPEED 0.5`: a slow, almost geometric net.
- `DEPTH 3, SCALE 1.6`: big cells crazed with fine detail.
- `SHARP 22, BRIGHT 90, SPEED 0.4`: a sparse, dim, slow night version.

## What did not work

- **`1 - |f|/(W*rms)` straight, the brief's first suggestion**: the net
  aliased into scattered dots. Where the field is steep, the crest is narrower
  than a pixel and falls between pixel centres: 10-15% lit, but not a single
  connected line. Dividing by `|grad f|` turns it into a distance in pixels,
  and the gradient costs only one more outer-product pair per wave.
- **`REACH_PX 16`, the first try with the distance form**: `(1 - d/R)^S` has a
  long tail, so pixels 2-3 px from a crest still lit. That was 61-67% lit at
  mean 35, a glowing mesh rather than a net. `REACH 6`, `FLOOR 0.1` and 24 px
  cells brought it to 20% lit at mean 11.
- **Uniform line weight**: correct, but it read like wireframe. The focus
  factor took it to 17% lit at mean 7, with visible bright knots.
"""
import numpy as np

FPS = 10

SCALE = 1.0
SPEED = 1.0
SHARP = 14.0
DEPTH = 2
BRIGHT = 160
KNOBS = {
    "SCALE": (0.4, 3.0, 0.05, "frame", "cell size; bigger = larger, lazier cells"),
    "SPEED": (0.0, 4.0, 0.05, "frame", "drift rate; 0 = frozen"),
    "SHARP": (2.0, 40.0, 1.0, "frame", "exponent on the ridge; higher = thinner net"),
    "DEPTH": (1, 3, 1, "frame", "noise layers; 1 = clean mesh, 3 = fine shimmer"),
    "BRIGHT": (40, 255, 5, "frame", "brightest channel value"),
}

REACH_PX = 6.0                          # (1 - d/REACH)^SHARP: SHARP 14 -> ~0.8 px half-width
FOCUS = 1.6                              # |grad f| (in RMS units) that reaches full brightness
FLOOR = 0.1                             # ridge below this renders black
# per layer: (relative scale, amplitude, rotation rad, drift rate rad/s)
LAYERS = (
    (1.00, 1.00, 0.00, 0.55),
    (0.57, 0.70, 0.71, -0.80),
    (0.33, 0.45, 1.93, 1.15),
)
CELL_PX = 24.0                           # largest layer's wavelength at SCALE 1
CYAN = np.array([0.45, 0.85, 1.00])      # dim crest
WARM = np.array([1.00, 0.95, 0.82])      # brightest crest


def start(geo):
    return State(geo)


class State:
    def __init__(self, geo):
        self.w, self.h = geo.width, geo.height
        self.xs = np.arange(self.w, dtype=float)    # row vector (columns)
        self.ys = np.arange(self.h, dtype=float)    # column vector (rows)
        self.ph = np.zeros((3, 3))                  # integrated phase per layer, per wave
        # fixed per-wave offsets so the three waves of a layer never align
        self.off = np.array([[0.0, 2.1, 4.4], [1.3, 3.7, 5.9], [0.6, 2.9, 5.2]])
        self.last_t = None

    def frame(self, t):
        dt = 0.0 if self.last_t is None else max(0.0, t - self.last_t)
        self.last_t = t
        depth = max(1, min(3, int(DEPTH)))
        spd = float(SPEED)

        f = np.zeros((self.h, self.w))
        fx = np.zeros((self.h, self.w))
        fy = np.zeros((self.h, self.w))
        var = 0.0
        gvar = 0.0
        for j in range(depth):
            rel, amp, rot, rate = LAYERS[j]
            k = 2 * np.pi / (CELL_PX * float(SCALE) * rel)
            for i in range(3):
                # each wave drifts at its own speed, so the net morphs rather than slides
                self.ph[j, i] += dt * spd * rate * (1.0 + 0.23 * i)
                ang = rot + i * 2 * np.pi / 3
                kx, ky = k * np.cos(ang), k * np.sin(ang)
                p = self.ph[j, i] + self.off[j, i]
                sx, cx = np.sin(kx * self.xs), np.cos(kx * self.xs)   # 64-vectors
                by = ky * self.ys + p
                sy, cy = np.sin(by), np.cos(by)
                f += amp * (np.outer(cy, sx) + np.outer(sy, cx))      # sin(kx x + ky y + p)
                c = amp * (np.outer(cy, cx) - np.outer(sy, sx))       # cos(kx x + ky y + p)
                fx += kx * c
                fy += ky * c
                var += amp * amp / 2.0
                gvar += amp * amp * k * k / 2.0

        # the only per-pixel pass: distance to the crest in px, then the power
        g = np.sqrt(fx * fx + fy * fy)
        d = np.abs(f) / (g + 1e-6)
        r = 1.0 - np.minimum(1.0, d / REACH_PX)
        r = r ** float(SHARP)
        # steep crossings are where the surface focuses light: brighter knots,
        # dimmer slack stretches, instead of one flat line weight everywhere
        r = r * np.minimum(1.0, g / (FOCUS * np.sqrt(gvar)))
        r[r < FLOOR] = 0.0
        mix = r * r
        rgb = r[..., None] * (CYAN + mix[..., None] * (WARM - CYAN)) * float(BRIGHT)
        return np.clip(rgb, 0, 255).astype(np.uint8)
