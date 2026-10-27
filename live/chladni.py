"""Chladni: the nodal lines of a vibrating square plate, glowing over black, drifting through mode pairs.

## The maths

A square plate clamped at its centre and bowed at one frequency settles into a
standing wave; sand is thrown off everything that moves and collects on the
**nodal lines**, where the plate stays still. For a free square plate on the
unit square (Paul Bourke, paulbourke.net/geometry/chladni) the classic figures
come from mixing two degenerate modes:

```
u(x, y) = cos(n*pi*x) * cos(m*pi*y) - cos(m*pi*x) * cos(n*pi*y)
```

The figure is the set where `u = 0`. Each pixel's brightness is a Gaussian of
its **distance to that line in pixels**, estimated as `|u| / |grad u|` with the
gradient computed analytically. Because it is a distance, lines stay one
thickness whether the mode is sparse (1,2) or dense (8,9). Anything below 5%
of peak is forced to 0, so the plate itself is black, not a dim wash.

`m == n` makes the minus mix vanish everywhere (blank plate), so that one case
uses the plus mix instead.

## Drift

`SPEED` walks through mode pairs: n+1, then m+1, alternating, wrapping at 9 and
skipping m == n. From (3,5): (3,6), (4,6), (4,7), (5,7)... Each pair holds as a
clean figure, then cross-fades into the next over the last 2.5 s of its step
(`MORPH_S`). The cross-fade blends `u` and its gradient, so the lines themselves
slide and reconnect rather than one picture dissolving into another. The phase is
integrated frame by frame, so changing `SPEED` mid-run never jumps the figure.

## Knobs

- **M, N** set the starting pair. Higher numbers mean more cells: (1,2) is
  a few soft curves, (3,5) the textbook diamond crossed by diagonals,
  (2,7) interlocking loops, and (8,9) a dense lattice that is close to the limit
  of what 64 px resolves.
- **SPEED**: mode changes per second. 0 holds (M, N) still. 0.05 is about 20 s
  per figure (contemplative). 0.25 is a new figure every 4 s. At 0.4 and up it
  is almost always mid-fade.
- **WIDTH**: line half-width in px. 0.6-0.8 is crisp sand. 1.5 and up glows, but
  dense modes merge into a mesh.
- **BRIGHT**: peak channel value. Lit pixels are about 25% of the panel, so 150
  gives a mean around 19, which suits the bedroom.
- **HUE_LO / HUE_HI / SAT / COLOR_MIN**: the line colour sweeps HUE_LO to HUE_HI
  and back on a cosine, once every COLOR_MIN minutes (0 holds it). If HI is below
  LO it takes the short way round through red, and 0..360 runs the whole wheel.
  Knob changes glide over about 6 s instead of snapping.

## Worth trying

- `SPEED 0, M 3, N 5`: the canonical figure, frozen.
- `M 1, N 8, WIDTH 0.6`: long parallel arcs, very calm.
- `SPEED 0.02, WIDTH 1.4, BRIGHT 90`: slow, soft, and dim enough for a night light.

## What did not work

- **Morphing by rotating the mix angle** (`a*cos..cos.. + b*cos..cos..` with
  `a, b = cos, sin` of time) passed through the pure single modes at a = 0 and
  b = 0. A pure mode is a separable grid of straight lines, not a Chladni figure,
  so a quarter of the loop looked like graph paper. Sweeping the mix only between
  A-B and A+B fixed that, and now the drift goes between mode pairs instead.
- **Holding each pair for a fixed share of the step** (70%) made the cross-fade
  length depend on SPEED: 6 s at 0.05 but a blink at 0.5. It is now a fixed
  2.5 s.
"""
import numpy as np

FPS = 10

M = 3            # mode pair the figure starts on
N = 5
SPEED = 0.25     # mode changes per second; 0 holds (M, N)
WIDTH = 1.0      # half-width of a bright line, px
BRIGHT = 150     # brightest channel value
HUE_LO = 5       # hue range, degrees on the full wheel: 0 red, 30 orange, 60 yellow, 120 green,
                 # 180 cyan, 240 blue, 300 magenta. Default 5..50 = warm reds to amber
HUE_HI = 50
SAT = 0.8        # 0 = white, 1 = pure colour
COLOR_MIN = 20   # minutes for one slow sweep HUE_LO -> HUE_HI -> HUE_LO; 0 = hold the hue
KNOBS = {
    "M": (1, 9, 1, "frame", "first mode number"),
    "N": (1, 9, 1, "frame", "second mode number (M == N has no figure, shows the + mix)"),
    "SPEED": (0.0, 0.5, 0.01, "frame", "mode changes per second; 0 = hold M,N"),
    "WIDTH": (0.3, 2.5, 0.1, "frame", "line half-width, px"),
    "BRIGHT": (40, 255, 5, "frame", "brightest channel value"),
    "HUE_LO": (0, 360, 1, "frame", "hue range start: 0 red 60 yellow 120 green 180 cyan 240 blue 300 magenta"),
    "HUE_HI": (0, 360, 1, "frame", "hue range end; below HUE_LO = wrap through red (e.g. 300->30); equal = one hue"),
    "SAT": (0.0, 1.0, 0.05, "frame", "saturation: 0 white, 1 pure colour"),
    "COLOR_MIN": (0, 120, 1, "frame", "minutes per full hue sweep (lo->hi->lo), continuous; 0 = hold"),
}

MAXMODE = 9
MORPH_S = 2.5                    # cross-fade length, seconds, whatever SPEED is


COLOR_EASE_S = 6.0               # knob changes to hue/sat glide over ~this, never snap


def hsv(h, s):
    """Full-wheel hue (degrees) and saturation -> RGB in 0..1 at full value."""
    h = (h % 360.0) / 60.0
    x = 1.0 - abs(h % 2.0 - 1.0)
    i = int(h) % 6
    rgb = [(1, x, 0), (x, 1, 0), (0, 1, x), (0, x, 1), (x, 0, 1), (1, 0, x)][i]
    return 1.0 - s * (1.0 - np.array(rgb, dtype=float))


def warm(c):
    """Colour at sweep phase c (cycles): hue ping-pongs from HUE_LO to HUE_HI and back on a
    cosine, so it has no corners. HUE_HI < HUE_LO takes the short way through red (0/360)."""
    lo = min(360.0, max(0.0, float(HUE_LO)))
    hi = min(360.0, max(0.0, float(HUE_HI)))
    span = (hi - lo) % 360.0 if hi != lo else 0.0
    if hi == 360.0 and lo == 0.0:
        span = 360.0                       # 0..360 = the whole rainbow
    h = lo + (0.5 - 0.5 * np.cos(2 * np.pi * c)) * span
    s = min(1.0, max(0.0, float(SAT)))
    return hsv(h, s)


def start(geo):
    return State(geo)


def pair_at(m, n, k):
    """k-th pair of the drift walk from (m, n): n+1, then m+1, alternating, wrapping, never m == n."""
    m, n = int(m), int(n)
    for i in range(k):
        while True:
            if i % 2 == 0:
                n = n % MAXMODE + 1
            else:
                m = m % MAXMODE + 1
            if m != n:
                break
    return m, n


def field(m, n, x, y):
    """u = cos(n pi x)cos(m pi y) - cos(m pi x)cos(n pi y) and its gradient (plate is [0,1]^2)."""
    pi = np.pi
    sign = -1.0 if m != n else 1.0  # m == n makes the - mix vanish everywhere
    cnx, cmx = np.cos(n * pi * x), np.cos(m * pi * x)
    cny, cmy = np.cos(n * pi * y), np.cos(m * pi * y)
    snx, smx = np.sin(n * pi * x), np.sin(m * pi * x)
    sny, smy = np.sin(n * pi * y), np.sin(m * pi * y)
    u = cnx * cmy + sign * cmx * cny
    ux = -pi * (n * snx * cmy + sign * m * smx * cny)
    uy = -pi * (m * cnx * smy + sign * n * cmx * sny)
    return u, ux, uy


class State:
    def __init__(self, geo):
        self.w, self.h = geo.width, geo.height
        s = min(self.w, self.h)
        xs = (np.arange(self.w) + 0.5 - (self.w - s) / 2) / s
        ys = (np.arange(self.h) + 0.5 - (self.h - s) / 2) / s
        self.x, self.y = np.meshgrid(xs, ys)
        self.px = 1.0 / s
        self.phase = 0.0      # integrated, so a SPEED change never jumps the figure
        self.last_t = None
        self.cphase = 0.0     # colour sweep, integrated so COLOR_MIN changes never jump
        self.tint = None

    def frame(self, t):
        dt = 0.0 if self.last_t is None else max(0.0, t - self.last_t)
        self.last_t = t
        self.phase += dt * float(SPEED)
        cm = float(COLOR_MIN)
        if cm > 0:
            self.cphase += dt / (cm * 60.0)
        target = warm(self.cphase)
        if self.tint is None:
            self.tint = target
        else:  # low-pass toward the target so a knob change glides instead of snapping
            self.tint = self.tint + (target - self.tint) * (1.0 - np.exp(-dt / COLOR_EASE_S))
        tint = self.tint

        k = int(self.phase)
        f = self.phase - k
        a = pair_at(M, N, k)
        u, ux, uy = field(a[0], a[1], self.x, self.y)
        hold = max(0.0, 1.0 - MORPH_S * float(SPEED))  # share of the step on a clean figure
        if f > hold and hold < 1.0:  # ease into the next pair over the last MORPH_S seconds
            s = (f - hold) / (1.0 - hold)
            s = s * s * (3 - 2 * s)
            b = pair_at(M, N, k + 1)
            v, vx, vy = field(b[0], b[1], self.x, self.y)
            u = (1 - s) * u + s * v
            ux = (1 - s) * ux + s * vx
            uy = (1 - s) * uy + s * vy

        # distance to the nodal line in pixels: |u| / |grad u|, so lines keep
        # one thickness however dense the mode is
        dist = np.abs(u) / (np.hypot(ux, uy) + 1e-6) / self.px
        level = np.exp(-(dist / max(0.05, float(WIDTH))) ** 2)
        level[level < 0.05] = 0.0          # the plate stays black
        img = level[..., None] * (float(BRIGHT) * tint)
        return np.clip(img, 0, 255).astype(np.uint8)
