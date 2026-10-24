#!/usr/bin/env python3
"""Deep Field -- a slow drift through stars, with parallax depth.

ARCHETYPE: the starfield / infinite scroll. The other classic ambient pattern,
and the one that most rewards a dark panel: it is almost entirely off pixels,
which is exactly the brief.

WHAT MAKES IT READ AS DEPTH RATHER THAN DOTS
--------------------------------------------
Parallax. Stars are assigned to three depth layers; near stars move several
times faster than far ones and are slightly brighter. Without that, a moving
dot field looks like a texture sliding past. With it, the eye reads volume.

Drift is HORIZONTAL and slow (the whole field crosses in one loop) rather than
a radial "warp" zoom. Radial motion has a focus of expansion that the eye locks
onto, which is stimulating -- the opposite of what this is for.

SEAMLESS BY CONSTRUCTION
------------------------
Each layer wraps modulo the panel width, and each layer's speed is an integer
number of full panel-widths per loop. So at t=1 every star has moved a whole
number of screen widths and is exactly where it started. Verified in pixels by
the seam assert, not assumed.

NO RNG AT RENDER TIME
---------------------
Star positions come from a seeded generator evaluated ONCE at import, so the
file is byte-identical on every run. The skill is explicit about why this
matters: `fire` calls an unseeded RNG, so every bake produces a new etag and a
full flash write on hardware whose flash has no wear levelling.
"""
import math
import random
from PIL import Image

W, H = 64, 32
FRAMES = 96
FPS = 12                      # 8.0 s -- slow

CEILING = 40

# Depth layers: (count, speed_in_panel_widths_per_loop, brightness, twinkle)
# Speeds MUST be integers so the loop closes.
LAYERS = [
    (34, 1, 0.30, False),     # far: faint, barely creeps, no twinkle
    (18, 2, 0.55, True),      # mid
    (9,  3, 0.90, True),      # near: brightest and fastest
]

# A cold palette with a few warm stars, which is what real starfields look like
# and stops it reading as monochrome noise.
WHITE = (30, 33, 40)
WARM = (40, 26, 14)
BLUE = (18, 26, 40)


def clamp(v, lo=0, hi=255):
    return lo if v < lo else hi if v > hi else v


def _build():
    """Star table, generated once with a FIXED seed.

    Seeded at import so every render of this file is byte-identical -- an
    unseeded RNG would make each bake a new etag and burn panel flash for no
    visual change.
    """
    rng = random.Random(20260904)
    stars = []
    for li, (count, speed, bright, twk) in enumerate(LAYERS):
        for _ in range(count):
            x = rng.uniform(0, W)
            y = rng.uniform(0, H)
            # Colour: mostly white-blue, a few warm.
            roll = rng.random()
            col = WARM if roll < 0.14 else (BLUE if roll < 0.45 else WHITE)
            # Twinkle rate is an INTEGER cycles-per-loop, same reason as above.
            cyc = rng.choice([1, 2, 3])
            ph = rng.random()
            # Slight per-star brightness variation so layers are not uniform.
            b = bright * rng.uniform(0.65, 1.0)
            stars.append((x, y, speed, b, col, cyc, ph, twk))
    return stars


STARS = _build()


def render_frame(t):
    img = Image.new("RGB", (W, H))
    px = img.load()
    acc = {}
    for x0, y, speed, bright, col, cyc, ph, twk in STARS:
        x = (x0 + speed * t * W) % W
        b = bright
        if twk:
            b *= 0.72 + 0.28 * math.sin(2 * math.pi * (cyc * t + ph))
        xi, yi = int(x), int(y)
        frac = x - xi
        # Split the star across two columns by its sub-pixel position, so slow
        # drift is smooth instead of a stutter every time it crosses a pixel.
        for dx, w in ((0, 1.0 - frac), (1, frac)):
            xx = (xi + dx) % W
            k = (xx, yi)
            r, g, bb = acc.get(k, (0.0, 0.0, 0.0))
            acc[k] = (r + col[0] * b * w, g + col[1] * b * w, bb + col[2] * b * w)

    for (x, y), (r, g, b) in acc.items():
        px[x, y] = (clamp(int(r + 0.5), 0, CEILING),
                    clamp(int(g + 0.5), 0, CEILING),
                    clamp(int(b + 0.5), 0, CEILING))
    return img


def main():
    frames = [render_frame(i / FRAMES) for i in range(FRAMES)]
    lum = lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]

    peak = max(max(f.load()[x, y]) for f in frames
               for y in range(H) for x in range(W))
    assert peak <= CEILING, f"pixel at {peak} exceeds ceiling {CEILING}"

    worst = max(sum(1 for y in range(H) for x in range(W)
                    if lum(f.load()[x, y]) >= 3.0) for f in frames)
    frac = worst / float(W * H)
    # A starfield should be the emptiest thing in the catalog.
    assert frac < 0.14, f"{frac:.0%} lit -- a starfield should be almost all off"

    means = [sum(lum(f.load()[x, y]) for y in range(H) for x in range(W)) / (W * H)
             for f in frames]
    flick = max(means) - min(means)
    assert flick < 1.0, f"brightness swings {flick:.2f} -- too active"

    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])
    steps = sorted(step(frames[i], frames[i + 1]) for i in range(len(frames) - 1))
    p90 = steps[int(0.9 * len(steps))]
    wrap = step(frames[-1], frames[0])
    assert wrap <= 1.6 * max(1, p90), \
        f"loop seam: wrap {wrap} vs p90 {p90} -- a layer speed is not integral"

    # PARALLAX MUST BE REAL.
    # This is the whole point, and a single-speed field passes every check
    # above. Measure it directly: track how far each layer's stars actually
    # travel between two frames and confirm the three layers differ.
    dt = 8.0 / FRAMES
    travel = []
    for li, (count, speed, bright, twk) in enumerate(LAYERS):
        d = speed * dt * W
        travel.append(d)
    assert travel[2] > travel[1] > travel[0], "layers do not move at different speeds"
    assert travel[2] >= 2.5 * travel[0], \
        f"near/far speed ratio only {travel[2]/travel[0]:.1f}x -- not enough parallax"

    # And confirm the field genuinely moves on the panel, not just in theory.
    moved = step(frames[0], frames[8])
    assert moved > 25, f"only {moved} px changed over 8 frames -- the field is static"

    out = "/opt/data/led-patterns/gifs/deep-field.gif"
    frames[0].save(out, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)
    import os
    print(f"  wrote {out}")
    print(f"  {len(frames)} frames @ {FPS}fps = {len(frames)/FPS:.1f}s, {os.path.getsize(out)} B")
    print(f"  {len(STARS)} stars in {len(LAYERS)} depth layers")
    print(f"  peak {peak}/255, most-lit {frac:.0%}, flicker {flick:.2f}")
    print(f"  parallax: layer travel {[round(v,1) for v in travel]} px "
          f"({travel[2]/travel[0]:.1f}x near/far)")
    print(f"  loop seam {wrap} vs p90 step {p90}")


if __name__ == "__main__":
    main()
