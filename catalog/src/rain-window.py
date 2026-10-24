#!/usr/bin/env python3
"""Rain Window -- rain running down dark glass, with a blurred glow behind it.

ARCHETYPE: falling particles with persistence/trails. The other universal
ambient pattern (matrix rain, snowfall, embers) and the natural counterpart to
aurora's horizontal drift. Reads as weather, which is why it works as
background: it is busy enough to watch but has no events in it.

THE HARD PART IS THE LOOP, NOT THE RAIN
---------------------------------------
Falling objects are the classic seam bug. If a drop starts at the top and exits
the bottom on its own schedule, the last frame will not match the first and the
loop visibly jumps.

The fix is to make every drop's fall an exact integer number of PANEL HEIGHTS
per loop. A drop with speed `v` px/frame over FRAMES frames travels
`v * FRAMES` px; if that is an integer multiple of the wrap distance, the drop
is exactly back where it started. So speeds are chosen as
`wrap_distance * k / FRAMES` for integer k, never as arbitrary floats.

`assert_seamless` at the bottom verifies this on the rendered pixels rather
than trusting the arithmetic.

WHY THE STREAKS ARE DRAWN, NOT ACCUMULATED
------------------------------------------
A trail buffer that fades each frame (the usual approach) cannot loop: its state
at frame 0 depends on frames before it, which do not exist. Each drop therefore
draws its OWN tail analytically every frame, so any frame can be rendered
independently -- which also means frame 0 and frame FRAMES are identical by
construction.
"""
import math
from PIL import Image

W, H = 64, 32
FRAMES = 80
FPS = 16                      # 5.0s

CEILING = 44                  # matched to still-lake / aurora-drift

# Cold blue-grey water on near-black glass.
DROP = (26, 40, 52)
# The glow must stay UNDER the "off" threshold at its brightest, or it lights
# the whole panel on its own. At (5,7,14) it peaked at luma 7.2 and 424 of the
# 728 lit pixels were glow rather than rain -- 37% of the board on, failing the
# most-pixels-off rule while contributing nothing you would call an image.
# At (2,3,6) the wash peaks around luma 3 and only the rain reads as lit.
GLOW = (2, 3, 6)              # diffuse light behind the window

WRAP = H + 10.0               # drops recycle over a distance taller than the
                              # panel so they do not all reappear in lockstep


def clamp(v, lo=0, hi=255):
    return lo if v < lo else hi if v > hi else v


# (x, phase0, k, length, brightness)
#   k     = integer panel-wraps per loop -> guarantees a seamless loop
#   length= tail length in px
#
# Mixed k values give parallax: distant rain (k=1) drifts, near rain (k=3) is
# fast and brighter. That depth is what stops it reading as a screensaver.
DROPS = [
    (2, 0.10, 2, 5.0, 0.55), (6, 0.62, 3, 7.0, 0.85), (9, 0.31, 1, 3.5, 0.35),
    (13, 0.88, 2, 5.5, 0.60), (17, 0.05, 3, 6.5, 0.80), (20, 0.47, 1, 3.0, 0.30),
    (24, 0.73, 2, 5.0, 0.55), (28, 0.19, 3, 7.5, 0.90), (31, 0.55, 1, 3.5, 0.35),
    (35, 0.92, 2, 6.0, 0.65), (39, 0.27, 3, 6.5, 0.80), (42, 0.66, 1, 3.0, 0.30),
    (46, 0.13, 2, 5.5, 0.60), (50, 0.79, 3, 7.0, 0.85), (53, 0.41, 1, 3.5, 0.35),
    (57, 0.08, 2, 5.0, 0.55), (61, 0.70, 3, 6.5, 0.80), (44, 0.36, 1, 3.2, 0.32),
    (11, 0.51, 3, 6.0, 0.75), (34, 0.84, 1, 3.4, 0.33),
]

# Static beads clinging to the glass. They only shimmer; they never move, which
# gives the eye a fixed reference and makes the falling drops read as motion
# rather than as noise.
BEADS = [(5, 8, 0.40, 1), (22, 14, 0.5, 2), (37, 6, 0.35, 1),
         (48, 19, 0.45, 3), (59, 11, 0.4, 2), (15, 24, 0.35, 1),
         (29, 28, 0.4, 2), (54, 26, 0.3, 3)]


def render_frame(t):
    img = Image.new("RGB", (W, H))
    px = img.load()

    # Background: a soft glow low and off-centre, as if a streetlight were
    # somewhere out there. Static, so it costs nothing in flicker.
    for y in range(H):
        for x in range(W):
            d = math.hypot((x - 40) / 34.0, (y - 26) / 15.0)
            v = math.exp(-d * d * 1.6)
            px[x, y] = (int(GLOW[0] * v), int(GLOW[1] * v), int(GLOW[2] * v))

    acc = [[0.0] * W for _ in range(H)]

    # Falling drops with analytic tails.
    for x, ph, k, length, bright in DROPS:
        head = ((ph + k * t) % 1.0) * WRAP - 5.0
        for i in range(int(length) + 1):
            y = head - i
            if y < 0 or y >= H:
                continue
            # Tail fades quadratically from the head.
            f = (1.0 - i / (length + 1.0)) ** 2
            acc[int(y)][x] += bright * f
            # Sub-pixel bleed to the row below the head only, so drops look
            # like streaks rather than dotted lines.
            yb = int(y) + 1
            if i == 0 and yb < H:
                acc[yb][x] += bright * 0.25

    # Static beads: a slow shimmer, integer cycles so they wrap.
    for bx, by, base, cyc in BEADS:
        v = base * (0.72 + 0.28 * math.sin(2 * math.pi * (cyc * t + bx * 0.07)))
        acc[by][bx] += v
        if by + 1 < H:
            acc[by + 1][bx] += v * 0.30

    for y in range(H):
        for x in range(W):
            a = acc[y][x]
            if a <= 0:
                continue
            r0, g0, b0 = px[x, y]
            px[x, y] = (clamp(int(r0 + DROP[0] * a), 0, CEILING),
                        clamp(int(g0 + DROP[1] * a), 0, CEILING),
                        clamp(int(b0 + DROP[2] * a), 0, CEILING))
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
    assert frac < 0.34, f"{frac:.0%} lit -- too much of the panel is on"

    means = [sum(lum(f.load()[x, y]) for y in range(H) for x in range(W)) / (W * H)
             for f in frames]
    flick = max(means) - min(means)
    assert flick < 2.0, f"brightness swings {flick:.2f} -- too active"

    # THE SEAM CHECK THAT THE INTEGER-WRAP DESIGN EXISTS FOR.
    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])
    steps = sorted(step(frames[i], frames[i + 1]) for i in range(len(frames) - 1))
    p90 = steps[int(0.9 * len(steps))]
    wrap = step(frames[-1], frames[0])
    assert wrap <= 1.6 * max(1, p90), (
        f"loop seam: wrap {wrap} vs p90 {p90} -- a drop speed is not an "
        "integer number of wraps per loop")

    # IT MUST ACTUALLY RAIN.
    # Every check above passes on a static glow. Rain means vertical streaks
    # that MOVE, so assert both: streaks are taller than they are wide, and
    # the lit set genuinely changes between frames.
    p = frames[0].load()
    cols = {}
    for x in range(W):
        run = 0
        for y in range(H):
            if lum(p[x, y]) >= 6.0:
                run += 1
            else:
                if run >= 3:
                    cols[x] = cols.get(x, 0) + 1
                run = 0
        if run >= 3:
            cols[x] = cols.get(x, 0) + 1
    assert len(cols) >= 6, f"only {len(cols)} columns hold a vertical streak -- not rain"

    moved = step(frames[0], frames[4])
    assert moved > 40, f"only {moved} px change over 4 frames -- the rain is not falling"

    out = "/opt/data/led-patterns/gifs/rain-window.gif"
    frames[0].save(out, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)
    import os
    print(f"  wrote {out}")
    print(f"  {len(frames)} frames @ {FPS}fps = {len(frames)/FPS:.1f}s, {os.path.getsize(out)} B")
    print(f"  peak {peak}/255, most-lit {frac:.0%}, flicker {flick:.2f}")
    print(f"  {len(cols)} streak columns, {moved} px move per 4 frames")
    print(f"  loop seam {wrap} vs p90 step {p90}")


if __name__ == "__main__":
    main()
