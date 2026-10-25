"""Fireflies: pulse-coupled oscillators that fall into step on their own (Mirollo & Strogatz 1990).

## The model

`COUNT` fireflies sit at random spots. Each has a phase that charges from 0
to 1 in `PERIOD` seconds. On reaching 1 it **flashes** and resets, and every
other firefly closer than `RADIUS` px gets kicked forward by `COUPLING`. The
kick is clamped at 1, so a kick can push a neighbour over, and its flash
kicks its own neighbours: a **cascade**, resolved inside the same frame,
wave by wave, until nobody new fires. Anyone who fired in a cascade resets
together with the firefly that started it (Mirollo & Strogatz's *absorption*),
and once two have reset together they stay together.

Two details matter, both found by measuring:

- **The kick lands on a concave charge**, x = ln(1 + (e^b - 1)·phase) / b with
  b = `CURVE` = 1, then converts back to phase. This is M&S's actual
  condition for sync: a firefly near flashing gets pushed further than one
  that just flashed. With a plain linear phase the kicks are neutral, and
  only absorption pulls them together: at COUPLING 0.02-0.03 most runs had
  still not synced after 5 minutes.
- **A firefly that crosses 1 by itself keeps its overshoot** (the time since
  it crossed). Resetting it to exactly 0 snaps everyone to the frame grid,
  so two that cross in the same 50 ms frame merge for free. In the first
  version that faked a sync in 5 s.

**Render**: brightness is the afterglow of the last flash, exp(-age/0.25 s),
never the phase, so the panel is black between flashes. Each firefly is a
soft Gaussian dot (sigma 1.3 px) in its own colour. The image is three
matrix products (one per channel) of per-firefly column and row profiles
(`gy.T @ diag(b*rgb) @ gx`), with no per-pixel loop.

## Colour

- **PALETTE** picks the species, more or less: `firefly` (the yellow-green of
  *Photinus*), `amber`, `ember` (orange-red, the warmest and darkest),
  `blue ghost` (the pale blue-white of *Phausis reticulata*), `teal`
  (deep blue-green, 170°), `ice` (cyan, 180°),
  `violet`, `white`, and `rainbow`, where every firefly gets its own random
  hue around the whole wheel.
- **HUE_SPREAD** (0-0.25 of the wheel): each firefly keeps a fixed random
  offset from the palette hue, scaled by this knob live. 0 is a uniform
  swarm; 0.05 the natural variation of a real field; 0.2 a mixed swarm of
  neighbouring colours. Ignored by `rainbow` and `white`.
- **WHITE_CORE** (0-1): how white-hot the flash starts before it cools into
  its colour. Mixes white in by afterglow², so only the first ~100 ms is
  white and the tail is pure hue. 0 is flat colour; 0.5 reads like a real
  bioluminescent flash; 1 makes a synced swarm flash look like lightning.
- **SATURATION** (0-1): pastel to full. Multiplies the palette's own
  saturation (`blue ghost` is already pale at 0.45).
- Overlapping glows are scaled down as a whole pixel, not clipped per
  channel: clipping turned every synced flash white where dots overlapped,
  whatever the palette.
- Blue and violet look dimmer than yellow at the same BRIGHT: LEDs and
  eyes are both less sensitive there. Raise BRIGHT ~40 for those.

## How long it takes

Measured by running this file for 300 simulated seconds, 12 random layouts
per setting. "Synced" means three flashes in a row each had 90% or more of
the swarm.

- **Defaults** (COUNT 40, PERIOD 1.5, COUPLING 0.02, RADIUS 20): all 12
  synced, in 34-121 s, typically **about 45 s**. In an earlier batch of 10,
  2 were still split at 5 minutes (order 0.7). Expect one big flash within a
  minute or two, occasionally a holdout cluster.
- What you see: first independent twinkle, then local clusters flashing
  together, then clusters swallowing clusters, then the whole panel pulsing
  at once with dark gaps between.
- **COUPLING 0**: never. The order parameter stayed 0.02-0.26 over 10
  minutes, with flashes everywhere at all times.

## Knobs

- **COUNT** (10-120): re-scatters the swarm. 10 is too sparse to talk to
  itself at RADIUS 20: 1 of 12 synced in 5 minutes. 120 syncs in 7-15 s, and
  its group flash is the brightest moment (panel mean about 48).
- **PERIOD**: seconds between a firefly's own flashes. Sync time scales with
  it, since convergence happens per cycle: PERIOD 3 took 70-205 s (1 of 12
  still split).
- **COUPLING** (0-0.3): the size of the kick. 0.02 gives the slow, watchable
  convergence. 0.3, or RADIUS 96 (everyone hears everyone), syncs in about
  3-5 s, a few flashes.
- **RADIUS**: px a flash reaches. Small radii give local clusters and
  ripples; 24 synced 26-66 s.
- **BRIGHT**: peak of one firefly's flash. At 200 the default runs mean luma
  about 3-4. A whole-swarm flash peaks around 20, then black.

## Worth trying

- `COUPLING 0`, then raise it to 0.02 while it runs: you watch order appear
  from nothing.
- `COUNT 120, COUPLING 0.01`: a dense swarm that syncs slowly and visibly in
  patches.
- `PERIOD 0.8`: frantic, like Pteroptyx in a mangrove.
- `PALETTE rainbow, COUNT 80`: the clusters are easy to tell apart before
  they merge, because they are not one colour.
- `PALETTE ember, WHITE_CORE 0.7, PERIOD 3`: slow, warm, sparks off a fire.

## What did not work

- **Linear phase plus additive kick** (the brief taken literally): kicks are
  neutral, and with the frame-grid artefact removed, COUPLING 0.02-0.05 at
  RADIUS 14-20 mostly never synced in 5 minutes (order 0.3-0.9). The concave
  charge (`CURVE`) fixed it.
- **Resetting to exactly 0**: fake synchrony from frame quantisation, 5 s at
  COUPLING 0.08. Overshoot is now kept.
- **COUPLING 0.08 / RADIUS 24** as defaults: about 17 neighbours each, so one
  flash already carried everyone. Synced in 5 s, too fast to watch.
- **COUPLING 0.05 at RADIUS 20** is not "faster and safer": 2 of 12 runs
  locked into a split state that never merged. Stronger is not always better
  with local coupling.
"""
import numpy as np

FPS = 20

COUNT = 40
PERIOD = 1.5             # s for a phase to charge 0 -> 1
COUPLING = 0.02          # phase kick a flash gives each neighbour
RADIUS = 20.0            # px; neighbours closer than this get the kick
BRIGHT = 200
PALETTE = "firefly"
HUE_SPREAD = 0.04        # fraction of the colour wheel each firefly may drift
WHITE_CORE = 0.35        # how white the first instant of a flash is
SATURATION = 1.0
PALETTES = {             # name: (hue 0-1, saturation)
    "firefly": (0.19, 0.75),
    "amber": (0.10, 0.90),
    "ember": (0.03, 0.95),
    "blue ghost": (0.56, 0.45),
    "teal": (0.47, 0.90),
    "ice": (0.50, 0.80),
    "violet": (0.78, 0.75),
    "white": (0.0, 0.0),
    "rainbow": (0.0, 1.0),
}
KNOBS = {
    "COUNT": (10, 120, 1, "start", "number of fireflies (re-scatters them)"),
    "PERIOD": (0.5, 5.0, 0.1, "frame", "seconds between a firefly's own flashes"),
    "COUPLING": (0.0, 0.3, 0.01, "frame", "phase kick a flash gives every neighbour; 0 = never synchronise"),
    "RADIUS": (2.0, 96.0, 1.0, "frame", "px a flash reaches; 96 = the whole panel"),
    "BRIGHT": (40, 255, 5, "frame", "peak brightness of a flash"),
    "PALETTE": (list(PALETTES), "enum", "flash colour; rainbow = every firefly its own hue"),
    "HUE_SPREAD": (0.0, 0.25, 0.01, "frame", "per-firefly hue variation around the palette; 0 = uniform"),
    "WHITE_CORE": (0.0, 1.0, 0.05, "frame", "white-hot start of each flash before it cools to colour"),
    "SATURATION": (0.0, 1.0, 0.05, "frame", "pastel (0) to full colour (1)"),
}

GLOW_TAU = 0.25          # s, e-folding of a flash's afterglow
SIGMA = 1.3              # px, glow radius
MAX_DT = 0.25            # s; a stalled frame never jumps the phases further


CURVE = 1.0             # M&S curvature b of the charge curve; 0 would be linear


def _charge(p):
    b = CURVE
    return np.log1p(np.expm1(b) * np.clip(p, 0.0, 1.0)) / b


def _phase(x):
    b = CURVE
    return np.expm1(b * x) / np.expm1(b)


def _hsv(h, s):
    """(n,) hue, saturation at value 1 -> (n, 3) rgb."""
    k = (np.array([5.0, 3.0, 1.0])[None, :] + (h % 1.0)[:, None] * 6.0) % 6.0
    return 1.0 - s[:, None] * np.clip(np.minimum(k, 4.0 - k), 0.0, 1.0)


def start(geo):
    return State(geo)


class State:
    def __init__(self, geo):
        self.w, self.h = geo.width, geo.height
        rng = np.random.default_rng()
        n = int(COUNT)
        m = 2.0
        self.px = rng.uniform(m, self.w - 1 - m, n)
        self.py = rng.uniform(m, self.h - 1 - m, n)
        self.phase = rng.uniform(0.0, 1.0, n)
        self.hoff = rng.uniform(-1.0, 1.0, n)  # fixed per-firefly hue offset, scaled live
        self.rain = rng.uniform(0.0, 1.0, n)   # per-firefly hue for 'rainbow'
        self.last = np.full(n, -1e9)        # time of each firefly's last flash
        self.dist = np.hypot(self.px[:, None] - self.px[None, :],
                             self.py[:, None] - self.py[None, :])
        # separable glow: each firefly is gy (column) x gx (row)
        xs, ys = np.arange(self.w), np.arange(self.h)
        self.gx = np.exp(-0.5 * ((xs[None, :] - self.px[:, None]) / SIGMA) ** 2)   # (n, w)
        self.gy = np.exp(-0.5 * ((ys[None, :] - self.py[:, None]) / SIGMA) ** 2)   # (n, h)
        self.t = None
        self.flashes = []                   # (t, how many fired together), for measuring

    def step(self, t):
        dt = 0.0 if self.t is None else min(MAX_DT, max(0.0, t - self.t))
        self.t = t
        self.phase += dt / float(PERIOD)
        raw = self.phase.copy()
        fired = np.zeros(self.phase.size, bool)
        new = self.phase >= 1.0
        nbr = (self.dist < float(RADIUS)) & ~np.eye(self.phase.size, dtype=bool)
        k = float(COUPLING)
        # cascade: each wave of flashes kicks the neighbours; whoever reaches 1 joins
        while new.any():
            fired |= new
            if k <= 0:
                break
            kicks = nbr[new].sum(axis=0) * k
            # Mirollo & Strogatz: the kick lands on the concave 'charge' x = f(phase),
            # so a firefly close to flashing is pushed further in phase than one that
            # just flashed. That asymmetry is what makes the swarm contract into step.
            x = np.minimum(1.0, _charge(self.phase) + kicks)
            self.phase = np.where(fired, self.phase, _phase(x))
            new = (self.phase >= 1.0) & ~fired
        if fired.any():
            # a firefly that charged past 1 on its own keeps the overshoot (time since it
            # crossed), so frame timing never merges two of them; one kicked over fires
            # with the firefly that kicked it, and inherits that overshoot. That shared
            # reset (absorption) is the only thing that ever pulls two into step.
            over = self.phase - 1.0
            own = fired & (over >= 0) & (raw >= 1.0)
            base = float(over[own].max()) if own.any() else 0.0
            self.phase[fired] = base
            self.phase[own] = over[own]
            self.last[fired] = t
            self.flashes.append((t, int(fired.sum())))
            del self.flashes[:-500]

    def frame(self, t):
        self.step(t)
        b = np.exp(-(t - self.last) / GLOW_TAU)          # afterglow, not phase
        b[b < 0.02] = 0.0
        hue, sat = PALETTES.get(PALETTE, PALETTES["firefly"])
        n = b.size
        if PALETTE == "rainbow":
            h = self.rain
        else:
            h = hue + float(HUE_SPREAD) * self.hoff
        col = _hsv(h, np.full(n, sat * float(SATURATION)))   # (n, 3)
        w = float(WHITE_CORE) * b * b                         # white only at the very start
        col = col * (1.0 - w[:, None]) + w[:, None]
        rgb = np.empty((self.h, self.w, 3))
        for c in range(3):                                    # sum of outer products, per channel
            rgb[..., c] = (self.gy * (b * col[:, c])[:, None]).T @ self.gx
        # overlapping dots: scale the whole pixel down to its brightest channel instead of
        # clipping each channel, which bleached a synced flash toward white
        peak = rgb.max(axis=2, keepdims=True)
        rgb = rgb / np.maximum(1.0, peak) * float(BRIGHT)
        return np.clip(rgb, 0, 255).astype(np.uint8)
