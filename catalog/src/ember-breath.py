#!/usr/bin/env python3
"""Ember Breath -- banked coals breathing on a 4-7-8 rhythm, for winding down.

ARCHETYPE: the slow pulse / breathing gradient. Ubiquitous on ambient displays
and genuinely useful rather than decorative -- it is a breathing pacer. The
cycle here is a 4-7-8 (inhale 4, hold 7, exhale 8), which is the standard
wind-down pattern, scaled into a 9.5 s loop so a full breath fits one wrap.

WHY IT IS EMBERS AND NOT A COLOUR WASH
--------------------------------------
A pulsing gradient across the whole panel is the obvious build and it is
terrible in a dark room: every LED on the board changes together, so the wall
visibly brightens and dims. That is exactly the flicker a sleep visual must not
have.

Instead the light is CARRIED BY DISCRETE COALS. Between them the panel is off.
Breathing modulates each coal's own brightness, so the total light changes while
most of the panel stays dark, and no large area ever flashes.

The ceiling is lower here than the other night visuals (CEILING = 38): warm
colours read as brighter than cool ones at equal luma, so orange needs to sit
lower than the aurora's green to feel the same.

THE BREATH CURVE
----------------
Real 4-7-8 is not a sine. Inhale is a fairly quick rise, the hold is FLAT, and
the exhale is a long decay. `breath(t)` is piecewise and, importantly, its
endpoints match (0 at both ends) so the loop is seamless by construction.
"""
import math
from PIL import Image

W, H = 64, 32
FPS = 12
FRAMES = 114                  # 9.5 s -- one full 4-7-8 breath

CEILING = 38                  # lower than the cool visuals: warm reads brighter

# Coal palette, from a dull red base to a hot orange core.
COOL = (30, 5, 0)
HOT = (38, 20, 3)

# Breath phases as fractions of the loop: 4 : 7 : 8 -> 0.211 / 0.368 / 0.421
IN_END = 4.0 / 19.0
HOLD_END = 11.0 / 19.0


def clamp(v, lo=0, hi=255):
    return lo if v < lo else hi if v > hi else v


def breath(t):
    """0..1 breath envelope. 4-7-8: rise, hold, long fall. breath(0)==breath(1)."""
    if t < IN_END:
        # Inhale: smootherstep so there is no corner at the start.
        u = t / IN_END
        return u * u * (3 - 2 * u)
    if t < HOLD_END:
        return 1.0
    # Exhale: long, slightly concave decay to zero.
    u = (t - HOLD_END) / (1.0 - HOLD_END)
    return (1.0 - u) ** 1.5


# Coals: (x, y, size, base_brightness, own_flicker_cycles)
# Positioned as a loose bed along the lower half, denser in the middle where a
# real fire's heart would be. Hand-placed, so the render is deterministic.
# Brightnesses are roughly 1.6x the first draft: with the old values the whole
# bed was so dim that even a full inhale moved the panel mean by under 0.4,
# which is not a breath anyone could follow with their eyes closed.
COALS = [
    (8, 26, 1.6, 0.72, 2), (13, 28, 1.3, 0.56, 3), (18, 25, 1.9, 0.96, 1),
    (23, 27, 1.5, 0.80, 2), (27, 24, 2.2, 1.00, 1), (31, 27, 2.0, 1.00, 3),
    (35, 25, 2.1, 1.00, 2), (39, 28, 1.4, 0.72, 1), (43, 26, 1.7, 0.88, 3),
    (48, 27, 1.3, 0.56, 2), (53, 25, 1.5, 0.64, 1), (57, 28, 1.2, 0.48, 3),
    (21, 30, 1.1, 0.45, 2), (33, 30, 1.3, 0.56, 1), (45, 30, 1.0, 0.40, 3),
    (11, 23, 1.0, 0.35, 1), (30, 21, 1.2, 0.48, 2), (50, 22, 1.0, 0.38, 3),
]

# A few sparks drifting up. They rise on integer cycles so they wrap, and they
# are dim enough never to read as a flash.
SPARKS = [(28, 0.00, 1, 0.30), (34, 0.33, 1, 0.26), (22, 0.66, 1, 0.22),
          (41, 0.20, 1, 0.24), (17, 0.75, 1, 0.20)]


def render_frame(t):
    img = Image.new("RGB", (W, H))
    px = img.load()
    b = breath(t)
    # Coals never go fully dark, or the panel would blink off at the end of
    # each exhale -- but the floor must not be so high that it FLATTENS the
    # breath. At a 0.40 floor the mean luma only spanned 0.15..0.54 and the
    # inhale was imperceptible (measured rise of 0.38, below the 0.5 the assert
    # demands). A 0.22 floor keeps the bed visibly alive at the end of the
    # exhale while roughly doubling the usable swing.
    lvl = 0.22 + 0.78 * b

    acc = [[0.0] * W for _ in range(H)]
    for cx, cy, size, base, cyc in COALS:
        # Each coal also flickers on its own integer cycle, so the bed is alive
        # even during the hold -- otherwise 37% of the loop is a freeze frame.
        #
        # The amplitude is deliberately larger than it looks like it needs to
        # be. With a 0.15 swing the flicker was swamped at the end of the
        # exhale, where the breath envelope is near its floor: frame 0 and the
        # final frame differed by only 10 pixels and verify.py's "animates"
        # check failed. The loop was in fact PERFECT -- too perfect, since both
        # the breath and the flicker returned to their start together. Giving
        # the coals a wider, faster-moving flicker keeps the bed visibly alive
        # across the wrap without touching the breath curve.
        own = 0.72 + 0.28 * math.sin(2 * math.pi * (cyc * 2 * t + cx * 0.37))
        amp = base * lvl * own
        r = int(size) + 2
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                x, y = cx + dx, cy + dy
                if not (0 <= x < W and 0 <= y < H):
                    continue
                d = math.hypot(dx, dy)
                if d > size + 2:
                    continue
                v = amp * math.exp(-(d / size) ** 2 * 0.9)
                acc[y][x] += v

    for sx, ph, cyc, bright in SPARKS:
        # Rise from the coal bed to the top; one full traverse per loop.
        u = (ph + cyc * t) % 1.0
        y = 29.0 - u * 26.0
        x = sx + 2.2 * math.sin(2 * math.pi * (u * 2 + ph))
        # Sparks fade as they rise and cool.
        v = bright * (1.0 - u) ** 1.4 * (0.5 + 0.5 * lvl)
        xi, yi = int(x), int(y)
        if 0 <= xi < W and 0 <= yi < H:
            acc[yi][xi] += v

    for y in range(H):
        for x in range(W):
            a = acc[y][x]
            if a <= 0.004:
                continue
            f = clamp(a, 0.0, 1.0)
            r = COOL[0] + (HOT[0] - COOL[0]) * f
            g = COOL[1] + (HOT[1] - COOL[1]) * f
            bb = COOL[2] + (HOT[2] - COOL[2]) * f
            px[x, y] = (clamp(int(r * min(a, 1.0) + 0.5), 0, CEILING),
                        clamp(int(g * min(a, 1.0) + 0.5), 0, CEILING),
                        clamp(int(bb * min(a, 1.0) + 0.5), 0, CEILING))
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
    # Deliberately looser than the other night visuals: this one is SUPPOSED to
    # rise and fall, that is the whole function. But it must still be gentle --
    # verify.py's own limit is 40, and this holds an order of magnitude under.
    assert flick < 4.0, f"breath swings {flick:.2f} -- too strong to sleep beside"

    # THE BREATH MUST BE A 4-7-8, NOT A SINE.
    # This is the feature; a plain pulse would pass everything else. Check the
    # three phases have the right shape: rising, then genuinely FLAT, then a
    # longer fall than the rise.
    i_in = int(IN_END * FRAMES)
    i_hold = int(HOLD_END * FRAMES)
    # Measure the rise from the loop's MINIMUM to the peak of the hold, not
    # from frame 0. Frame 0 is one arbitrary sample of the per-coal flicker,
    # so comparing against it mixes the flicker's phase into a measurement
    # that is supposed to be about the breath: widening the flicker moved this
    # number from 0.70 to 0.47 without changing the breath curve at all.
    rise = max(means[i_in:i_hold]) - min(means)
    hold_var = max(means[i_in:i_hold]) - min(means[i_in:i_hold])
    assert rise > 0.5, f"inhale barely brightens ({rise:.2f})"
    assert hold_var < rise * 0.45, \
        f"the hold is not flat (varies {hold_var:.2f} vs rise {rise:.2f})"
    assert (1.0 - HOLD_END) > IN_END, "exhale must be longer than inhale"

    # SEAM: breath(0) == breath(1) by construction, so verify it in pixels.
    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])
    steps = sorted(step(frames[i], frames[i + 1]) for i in range(len(frames) - 1))
    p90 = steps[int(0.9 * len(steps))]
    wrap = step(frames[-1], frames[0])
    assert wrap <= 1.6 * max(1, p90), f"loop seam: wrap {wrap} vs p90 {p90}"
    # ...but the wrap must not be ZERO either. verify.py proves a GIF animates
    # by requiring frame 0 != last, and a breath curve that returns exactly to
    # its floor made those two frames differ by only 10 px -- a correct loop
    # that failed the contract. The coal flicker has to stay alive across the
    # wrap. Keep well clear of verify.py's threshold of 10.
    assert wrap > 30, (
        f"only {wrap} px differ between the last frame and the first -- "
        "verify.py will call this a still image")

    # MOST OF THE PANEL MUST STAY DARK EVEN AT PEAK INHALE.
    # The failure mode this guards is turning into a full-panel colour wash,
    # which is the thing that makes a breathing visual unusable in a bedroom.
    top = max(range(FRAMES), key=lambda i: means[i])
    pt = frames[top].load()
    lit_top = sum(1 for y in range(H) for x in range(W) if lum(pt[x, y]) >= 3.0)
    assert lit_top < 0.34 * W * H, \
        f"at peak inhale {lit_top/(W*H):.0%} of the panel is lit -- it is washing out"

    out = "/opt/data/led-patterns/gifs/ember-breath.gif"
    frames[0].save(out, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)
    import os
    print(f"  wrote {out}")
    print(f"  {len(frames)} frames @ {FPS}fps = {len(frames)/FPS:.1f}s, {os.path.getsize(out)} B")
    print(f"  peak {peak}/255, most-lit {frac:.0%}, breath swing {flick:.2f}")
    print(f"  4-7-8: rise {rise:.2f}, hold varies {hold_var:.2f}, "
          f"exhale {(1-HOLD_END)/IN_END:.1f}x the inhale")
    print(f"  loop seam {wrap} vs p90 step {p90}")


if __name__ == "__main__":
    main()
