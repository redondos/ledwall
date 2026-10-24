#!/usr/bin/env python3
"""Liquid Surface -- a calm body of water seen side-on, moving.

Brief: "make a visual that's liquid, water moving, minimal but appealing".

Composition: pure black above, a single bright waterline that rolls across the
panel, and below it deep blue water lit by a slow caustic web -- the bright
net of refracted light you see on the floor of a pool. Three elements, no
props. The surface and the caustics are the whole picture.

HOW IT LOOPS
------------
Every element is a sum of travelling sines. Spatial wavelengths are deliberately
incommensurate (37, 23, 61 px; caustics 17/11/29) so nothing visibly tiles
across 64 px, but every TEMPORAL rate is an integer number of cycles per loop,
so the last frame flows into the first exactly. (Skill rule: spatial
frequencies can be anything, temporal rates must be integers.)

Two surface waves travel one way and one travels back, so the line does not
read as a conveyor belt; where they meet it swells and flattens like real
water.

WHY THE CAUSTICS ARE IN SURFACE COORDINATES
-------------------------------------------
The caustic field is sampled at (x, y - surface(x)), i.e. relative to the
waterline above it. When a crest passes, the web beneath it bends with it.
That coupling is what makes the two layers read as one liquid instead of a
line drawn over an unrelated texture.

NATIVE RENDER AT BOTH GEOMETRIES
--------------------------------
Rendered at H=32 and H=64 directly. A row-double would make the 1 px
anti-aliased waterline 2 px thick and stair-step its slope; a native render
keeps it a hairline and gives s3 a deeper water column.

Run with no arguments to build both assets.
"""
import math
import os

from PIL import Image

W = 64
FRAMES = 96
FPS = 16                       # 6.0 s loop
CEILING = 190                  # not a sleep visual, but no glare either
TAU = 2.0 * math.pi

# Surface waves: (wavelength px, amplitude at H=32, integer cycles/loop, phase)
WAVES = [
    (37.0, 1.6,  1, 0.00),
    (23.0, 0.8,  2, 0.31),
    (61.0, 0.7, -1, 0.57),     # travels the other way
]

# Caustic components: (kx, ky, integer cycles/loop, phase), in cycles per px
CAUSTIC = [
    ( 1 / 17.0,  1 / 29.0,  1, 0.00),
    (-1 / 11.0,  1 / 19.0, -1, 0.40),
    ( 1 / 41.0, -1 / 13.0,  2, 0.75),
]

SURFACE_RGB = (170, 225, 255)
# Water body. Was (2,14,34): median underwater luma 10, and once the caustics
# were dimmed to keep the waterline dominant, the ambient fill became the
# loudest thing underwater (contrast 2.0x -- a flat blue slab). Halved, the
# body reads as depth and the caustic web reads as light moving through it.
DEEP_RGB = (1, 7, 18)
# Dimmer than the waterline on purpose. The first render used (60,150,200)
# and the web right under the surface burned as bright as the line itself, so
# the one element that defines "liquid" got lost in texture. The line must be
# the brightest thing on the panel; caustics are the supporting cast.
CAUSTIC_RGB = (30, 85, 120)
# Caustics fade IN below the surface instead of starting at full strength.
# A dark band directly under the waterline is what makes the line read as a
# surface (and it is physically right: refracted light focuses at depth).
CAUSTIC_FADE_IN = 3.0


def surface(x, t, H):
    """Row of the waterline at column x. Fills from ~38% of the panel down."""
    s = H * 0.38
    k = H / 32.0
    for lam, amp, cyc, ph in WAVES:
        s += amp * k * math.sin(TAU * (x / lam - cyc * t + ph))
    return s


def caustic(x, d, t):
    """0..1 ridge intensity of the caustic web at depth d below the surface."""
    v = 0.0
    for kx, ky, cyc, ph in CAUSTIC:
        v += math.sin(TAU * (kx * x + ky * d - cyc * t + ph))
    # Ridges where the sum crosses zero: a thin bright network, not a wash.
    r = max(0.0, 1.0 - abs(v) * 2.4)     # 1.6 was a dense mesh; 2.4 is a sparse web
    return r ** 3


def clamp(v):
    return max(0, min(CEILING, int(round(v))))


def render_frame(t, H):
    img = Image.new("RGB", (W, H), (0, 0, 0))
    px = img.load()
    for x in range(W):
        s = surface(x + 0.5, t, H)
        # slope -> crests facing up-left catch more light (a glint that travels)
        slope = surface(x + 1.0, t, H) - surface(x, t, H)
        glint = 0.65 + 0.35 * max(-1.0, min(1.0, -slope * 1.5))
        for y in range(H):
            yc = y + 0.5
            r = g = b = 0.0
            # waterline: anti-aliased hairline
            a = max(0.0, 1.0 - abs(yc - s) / 0.9)
            if a > 0:
                r += SURFACE_RGB[0] * a * glint
                g += SURFACE_RGB[1] * a * glint
                b += SURFACE_RGB[2] * a * glint
            d = yc - s
            if d > 0.4:
                # light falls off with depth; s3 has a deeper column
                fall = math.exp(-d / (H * 0.45))
                body = min(1.0, d / 1.5)
                c = caustic(x + 0.5, d, t) * fall * min(1.0, (d / CAUSTIC_FADE_IN) ** 2)
                r += DEEP_RGB[0] * body + CAUSTIC_RGB[0] * c
                g += DEEP_RGB[1] * body * (0.5 + 0.5 * fall) + CAUSTIC_RGB[1] * c
                b += DEEP_RGB[2] * body * (0.5 + 0.5 * fall) + CAUSTIC_RGB[2] * c
            px[x, y] = (clamp(r), clamp(g), clamp(b))
    return img


def lum(c):
    return (c[0] * 299 + c[1] * 587 + c[2] * 114) / 1000.0


def build(H, out):
    for name, comps in (("wave", WAVES), ("caustic", CAUSTIC)):
        for c in comps:
            assert float(c[2]).is_integer() and c[2] != 0, \
                f"{name} temporal rate must be a nonzero integer or the loop seams"

    frames = [render_frame(i / FRAMES, H) for i in range(FRAMES)]

    # 1. ceiling, every frame
    peak = max(max(f.load()[x, y]) for f in frames for y in range(H) for x in range(W))
    assert peak <= CEILING, f"peak {peak} > ceiling {CEILING}"

    # 2. above the water is genuinely black (minimal: one line, then water)
    top = min(surface(x + 0.5, i / FRAMES, H) for i in range(FRAMES) for x in range(W))
    for f in frames:
        p = f.load()
        for y in range(int(top) - 1):
            assert all(p[x, y] == (0, 0, 0) for x in range(W)), \
                f"row {y} above the waterline is lit -- the sky must stay black"

    # 3. the surface really moves: per-column waterline row must shift
    # The waterline is the TOPMOST lit pixel in each column -- the sky above
    # is asserted black, so this is unambiguous. The first version took the
    # BRIGHTEST pixel in the top 70% and latched onto caustics in 6 of 64
    # columns, reporting a 10 px wave span where the waves allow at most ~6.
    def line_rows(f):
        p = f.load()
        return [next(y for y in range(H) if lum(p[x, y]) >= 12) for x in range(W)]
    l0, lq = line_rows(frames[0]), line_rows(frames[FRAMES // 4])
    moved = sum(1 for a, b in zip(l0, lq) if a != b)
    assert moved >= W * 0.4, f"only {moved} columns of the waterline moved; reads as static"
    true = [surface(x + 0.5, 0.0, H) for x in range(W)]
    off = sum(1 for x in range(W) if abs(l0[x] + 0.5 - true[x]) > 1.5)
    assert off == 0, f"detected waterline disagrees with the model in {off} columns"
    span = max(l0) - min(l0)
    assert span >= 2, f"waterline is flat ({span} px); not a wave"

    # 4. caustics read as a PATTERN, not a flat fill: underwater contrast
    contrasts, caus_counts = [], []
    for i, f in enumerate(frames):
        p = f.load()
        vals = sorted(lum(p[x, y]) for x in range(W) for y in range(H)
                      if y > surface(x + 0.5, i / FRAMES, H) + 2)
        med, p95 = vals[len(vals) // 2], vals[int(len(vals) * 0.95)]
        contrasts.append(p95 / max(1.0, med))
        caus_counts.append(sum(1 for v in vals if v >= 20))
    assert min(contrasts) >= 3.0, f"caustic contrast {min(contrasts):.1f}x; it is a wash"
    assert min(caus_counts) >= 25, f"only {min(caus_counts)} caustic px in some frame"

    # 4b. THE WATERLINE IS THE BRIGHTEST THING. Caustics must stay supporting:
    #     brightest caustic pixel (3+ px below the line) well under the line.
    line_pk, caus_pk = 0.0, 0.0
    for i, f in enumerate(frames):
        p = f.load()
        for x in range(W):
            sx = surface(x + 0.5, i / FRAMES, H)
            for y in range(H):
                v = lum(p[x, y])
                if abs(y + 0.5 - sx) < 1.0:
                    line_pk = max(line_pk, v)
                elif y + 0.5 > sx + 3:
                    caus_pk = max(caus_pk, v)
    assert caus_pk < 0.65 * line_pk, (
        f"caustics peak {caus_pk:.0f} vs waterline {line_pk:.0f}; the line is lost")

    # 5. no strobing
    means = [sum(lum(f.load()[x, y]) for y in range(H) for x in range(W)) / (W * H)
             for f in frames]
    assert max(means) - min(means) < 6, f"brightness pumps {max(means)-min(means):.1f}"

    # 6. loop closes and is not frozen
    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])
    steps = sorted(step(frames[i], frames[i + 1]) for i in range(FRAMES - 1))
    p90 = steps[int(0.9 * len(steps))]
    wrap = step(frames[-1], frames[0])
    assert 30 < wrap <= 1.6 * p90, f"loop seam: wrap {wrap} vs p90 {p90}"

    frames[0].save(out, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)
    print(f"wrote {out} ({W}x{H}) {os.path.getsize(out)} B")
    print(f"  peak {peak}/{CEILING}, mean luma {sum(means)/len(means):.1f}, "
          f"flicker {max(means)-min(means):.2f}")
    print(f"  waterline span {span} px, {moved}/{W} cols moved in 1/4 loop")
    print(f"  caustic contrast min {min(contrasts):.1f}x, caustic px/frame "
          f"{min(caus_counts)}..{max(caus_counts)}, peak {caus_pk:.0f} vs line {line_pk:.0f}")
    print(f"  loop seam {wrap} vs p90 {p90}")


def main():
    build(32, "/opt/data/led-patterns/gifs/liquid-surface.gif")
    print()
    build(64, "/opt/data/led-patterns/gifs-s3/liquid-surface.gif")


if __name__ == "__main__":
    main()
