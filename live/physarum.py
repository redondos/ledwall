"""Physarum: a slime-mould swarm grows a glowing amber vein network, coarsens, and re-spores.

## The model

Jeff Jones' agent model of *Physarum polycephalum* (Jones 2010,
uwe-repository.worktribe.com/output/980579). There are `COUNT` agents, each a
position and heading, and one trail map the size of the panel. Every frame is
one step:

1. **Sense**: sample the trail at three points `SENSOR_DIST` px ahead, at
   `-SENSOR_ANGLE`, 0 and `+SENSOR_ANGLE`.
2. **Turn** by Jones' rule:
   - centre strongest: go straight;
   - centre weakest: turn `TURN` to a random side;
   - otherwise: turn `TURN` toward the stronger side.

   A small Gaussian wobble (`JITTER`, 0.1 rad) keeps veins from freezing.
3. **Move** `SPEED` px, wrapping at the edges, and **deposit** 1 into the
   cell it lands in, using `np.add.at` so agents sharing a cell all count.
4. **Diffuse and decay**: a separable 1-2-1 blur (two 1-D passes with
   `np.roll`, wrapping), then multiply by `DECAY`.

Everything is vectorised over all agents at once; there is no Python loop per
agent. A step costs a few ms even at `COUNT 8000`, against a 2 s frame
deadline. `start()` runs 30 steps first, so frame 0 is already a net rather
than noise.

**Render**: the trail is normalised to an eased 99th percentile, so the level
holds steady while `COUNT` and `DECAY` change how much trail exists. Then:

- a gamma of 2.6;
- below 0.12, black;
- thin veins in amber, the busiest trunks blending to pale yellow on `v^2`.

## The life cycle (CYCLE)

On a 64 px **wrapping** panel the swarm does not settle into a network. It
coarsens until a straight vein that closes on itself around the wrap has
captured every agent. Measured with the defaults:

- about 15-100 steps (1-7 s): a cellular net, the good part;
- 100-200 steps: a few curved trunks;
- about 350 steps (23 s): one or two bands wrapping the panel.

So every `CYCLE` seconds the swarm **re-spores**: each agent jumps to a random
spot with a random heading at its own moment within a 1.5 s window. The old
veins fade by `DECAY` while the new net nucleates through them. The panel
grows, coarsens, dissolves and regrows, like the real organism foraging.
`CYCLE 0` turns this off, so you can watch the collapse.

## Knobs

- **COUNT** (500-8000): agents. Changed live; agents are added or dropped at
  random without a restart. 500 gives sparse wandering threads (mean luma
  1-8); 8000 a dense mesh (up to 40% lit, mean up to 21).
- **SENSOR_ANGLE**: how widely agents look. Wide angles (0.8 and up) make a
  rounder, cellular net; narrow ones (0.3) make long straight runs.
- **SENSOR_DIST**: the spatial scale of the net. Cells come out a few times
  this size, so 3 is fine lace and 10 is a few big loops.
- **TURN**: how hard agents steer. `TURN` well above `SENSOR_ANGLE` gives
  zigzag, nervous veins; below it, smooth arcs.
- **SPEED**: px per step. The whole life cycle runs faster or slower with it;
  0.6 was picked so the net phase lasts several seconds at 15 fps.
- **DECAY**: trail memory. 0.97 keeps ghost veins around (19-32% lit, mean up
  to 14, which is brighter); 0.8 keeps only the live traffic.
- **BRIGHT**: peak channel. At 130 the default runs 16-21% lit, mean luma 6-8.
- **CYCLE**: seconds between re-spores. 14 s shows the net phase and a little
  coarsening. 30 and up lets it reach trunks. 0 never re-spores.

## Worth trying

- `SENSOR_DIST 3, SENSOR_ANGLE 0.6, TURN 0.6`: fine lace, the dimmest
  setting (13-18% lit, mean 5-7); good for night.
- `COUNT 1000, DECAY 0.95`: sparse, long-lived threads, mean luma 6-8.
- `CYCLE 0`: watch it coarsen to a single wrapping band in about 20 s. This
  is the failure the life cycle exists to avoid.

## What did not work

Every one of these was run 800 steps on the server (about 53 s) and pixel-
checked. All ended as one to three straight bands closing on themselves
around the wrap:

- **54-point sweep** of SENSOR_ANGLE (0.4/0.8/1.2) x TURN (0.2/0.5) x
  SENSOR_DIST (2/6/10), and also with TURN = 2 x SENSOR_ANGLE (Sage Jenson's
  ratio). It always collapsed.
- **Simulating at 2x and 4x panel resolution**, then box-downsampling: same
  collapse, just thinner. So it is the dynamics, not the pixels.
- **Jones' occupancy exclusion** (an agent moves only into an empty cell,
  vectorised with a random winner per contested cell): the band became a
  traffic jam, and at COUNT 3000 on 4096 cells it was gridlocked anyway.
- **Crowding repulsion** (sensing `T*exp(-T/sat)`, so saturated veins repel)
  and **a cap on the trail** so saturated veins tie: parallel bands, not a net.
- **A steady trickle of respawns** (0.5-4% of agents per step): the dominant
  trunk swallowed the newcomers before they could found veins.
- **Drifting food sources** (Jones' nutrients): they slowed the collapse, but
  bands still formed, and the food points read as blobs.
- **Gamma 1.6 normalised to the 97th percentile**: the blur halo lit 40-82% of
  the panel at mean 17-28. Gamma 2.6, the 99th percentile and a 0.12 floor
  brought it to 16-21% at mean 6-8.
"""
import numpy as np

FPS = 15

COUNT = 3000
SENSOR_ANGLE = 0.80      # rad, +- from heading
SENSOR_DIST = 6.0        # px ahead
TURN = 0.40              # rad per step, max
SPEED = 0.6              # px per step
DECAY = 0.90             # trail kept per step
BRIGHT = 130
CYCLE = 14.0             # s between re-sporing; 0 = never
KNOBS = {
    "COUNT": (500, 8000, 100, "frame", "number of agents"),
    "SENSOR_ANGLE": (0.05, 1.5, 0.05, "frame", "angle of the left/right sensors, radians"),
    "SENSOR_DIST": (1.0, 12.0, 0.5, "frame", "how far ahead the sensors look, px"),
    "TURN": (0.05, 1.5, 0.05, "frame", "max turn per step toward the strongest sensor, radians"),
    "SPEED": (0.2, 3.0, 0.1, "frame", "step length, px"),
    "DECAY": (0.70, 0.99, 0.01, "frame", "trail kept per step; higher = longer-lived veins"),
    "BRIGHT": (40, 255, 5, "frame", "brightest channel value"),
    "CYCLE": (0.0, 120.0, 1.0, "frame", "seconds between re-sporing the swarm; 0 = never"),
}

DEPOSIT = 1.0
JITTER = 0.10            # rad of random wobble per step
SPORE_S = 1.5            # a re-spore is staggered over this many seconds
WARMUP = 30              # steps run in start(), so frame 0 is already a net
GAMMA = 2.6
REF_PCT = 99.0
FLOOR = 0.12
DIM = np.array([0.95, 0.55, 0.08])   # thin veins: amber
HOT = np.array([1.00, 0.92, 0.55])   # busy trunks: pale yellow


def start(geo):
    return State(geo)


class State:
    def __init__(self, geo):
        self.w, self.h = geo.width, geo.height
        self.rng = np.random.default_rng()
        self.trail = np.zeros((self.h, self.w))
        self.x = np.empty(0)
        self.y = np.empty(0)
        self.a = np.empty(0)
        self.spore_at = np.empty(0)          # per agent: t at which it re-spores, inf = not due
        self._resize(int(COUNT))
        self.ref = None
        self.born = 0.0
        for _ in range(WARMUP):
            self._step()

    def _resize(self, n):
        n = max(1, n)
        have = self.x.size
        if n < have:
            keep = self.rng.permutation(have)[:n]
            self.x, self.y, self.a = self.x[keep], self.y[keep], self.a[keep]
            self.spore_at = self.spore_at[keep]
        elif n > have:
            k = n - have
            self.x = np.concatenate([self.x, self.rng.uniform(0, self.w, k)])
            self.y = np.concatenate([self.y, self.rng.uniform(0, self.h, k)])
            self.a = np.concatenate([self.a, self.rng.uniform(0, 2 * np.pi, k)])
            self.spore_at = np.concatenate([self.spore_at, np.full(k, np.inf)])

    def _cells(self, x, y):
        return np.floor(y).astype(int) % self.h, np.floor(x).astype(int) % self.w

    def _sense(self, off, dist):
        ang = self.a + off
        return self.trail[self._cells(self.x + dist * np.cos(ang), self.y + dist * np.sin(ang))]

    def _step(self):
        sa, turn, dist = float(SENSOR_ANGLE), float(TURN), float(SENSOR_DIST)
        fl, fc, fr = self._sense(-sa, dist), self._sense(0.0, dist), self._sense(sa, dist)
        # Jones (2010): straight if the centre is strongest, a random side if
        # the centre is weakest, otherwise toward the stronger side
        rnd = self.rng.choice((-1.0, 1.0), self.a.size)
        d = np.where(fc >= np.maximum(fl, fr), 0.0,
            np.where(fc < np.minimum(fl, fr), rnd,
            np.where(fr > fl, 1.0, -1.0)))
        self.a += d * turn + self.rng.normal(0.0, JITTER, self.a.size)
        spd = float(SPEED)
        self.x = (self.x + spd * np.cos(self.a)) % self.w
        self.y = (self.y + spd * np.sin(self.a)) % self.h
        np.add.at(self.trail, self._cells(self.x, self.y), DEPOSIT)
        # separable 1-2-1 blur (two 1-D passes, wrapping), then decay
        t = self.trail
        t = (np.roll(t, 1, 0) + 2 * t + np.roll(t, -1, 0)) * 0.25
        t = (np.roll(t, 1, 1) + 2 * t + np.roll(t, -1, 1)) * 0.25
        self.trail = t * float(DECAY)

    def _spores(self, t):
        cyc = float(CYCLE)
        if cyc > 0 and t - self.born >= cyc:
            self.born = t
            self.spore_at = t + self.rng.uniform(0, SPORE_S, self.x.size)
        due = self.spore_at <= t
        n = int(due.sum())
        if n:
            self.x[due] = self.rng.uniform(0, self.w, n)
            self.y[due] = self.rng.uniform(0, self.h, n)
            self.a[due] = self.rng.uniform(0, 2 * np.pi, n)
            self.spore_at[due] = np.inf

    def frame(self, t):
        if int(COUNT) != self.x.size:
            self._resize(int(COUNT))
        self._spores(t)
        self._step()
        # normalise to an eased 97th percentile, so the picture holds its level
        # while COUNT / DECAY change the absolute amount of trail
        p = float(np.percentile(self.trail, REF_PCT)) + 1e-6
        self.ref = p if self.ref is None else self.ref + 0.1 * (p - self.ref)
        v = np.minimum(1.0, self.trail / self.ref) ** GAMMA
        v[v < FLOOR] = 0.0
        rgb = v[..., None] * (DIM + (v * v)[..., None] * (HOT - DIM)) * float(BRIGHT)
        return np.clip(rgb, 0, 255).astype(np.uint8)
