#!/usr/bin/env python3
"""Aurora Drift -- slow curtains of northern light over a dark horizon.

ARCHETYPE: the flow field / perlin-ish drift. The single most common ambient
pattern in LED-matrix work and absent from this catalog. Everything here moves
continuously and nothing ever starts or stops, which is what makes it easy to
have on in the background for an hour.

Companion to still-lake: same brightness discipline (see CEILING), so the two
can be swapped at bedtime without the room changing.

HOW THE FIELD IS BUILT WITHOUT numpy OR A NOISE LIBRARY
-------------------------------------------------------
Real Perlin noise needs a gradient lattice and permutation table. A cheaper
construction that looks the same at 64x32: sum a handful of sine waves with
IRRATIONAL-ish frequency ratios so they never re-align into a visible tile.

The catch, and the reason this file has a seam assert: the animation has to
LOOP. A sum of sines only returns to its starting state if every temporal
frequency is an INTEGER number of cycles per loop. So the SPATIAL frequencies
can be anything, but every TIME term is `k * t` with integer k. That gives an
aperiodic-looking field in space and a perfectly periodic one in time.

WHY VERTICAL CURTAINS
---------------------
An aurora reads as an aurora because of vertical structure -- rays hanging down
from a horizontal band. A pure 2D blob field looks like lava. So brightness is
`band(y) * curtain(x, t)`, where the curtain term has much higher spatial
frequency in x than in y.
"""
import math
from PIL import Image

W, H = 64, 32
FRAMES = 96
FPS = 16                      # 6.0s

# Same ceiling as still-lake so switching between them does not change the room.
CEILING = 46

HORIZON = 25                  # dark land along the bottom
BAND_Y = 11.0                 # centre row of the aurora band
BAND_SPREAD = 7.0             # vertical falloff of the band

# Aurora green through to a colder blue-violet at the top of the rays. Kept off
# pure green: a single-hue wash reads as a fault on the panel, and the violet
# fringe is what makes it look like light rather than paint.
LOW = (10, 46, 22)            # dense base of the curtain
HIGH = (16, 12, 44)           # thin violet tips

STARS = [(3, 2, 0.5, 1, 0.10), (14, 4, 0.7, 2, 0.55), (27, 1, 0.4, 1, 0.80),
         (39, 3, 0.6, 3, 0.25), (51, 2, 0.5, 2, 0.65), (60, 5, 0.7, 1, 0.40),
         (8, 7, 0.35, 2, 0.90), (46, 6, 0.4, 3, 0.05), (33, 8, 0.3, 1, 0.70)]
STAR_PEAK = 22


def clamp(v, lo=0, hi=255):
    return lo if v < lo else hi if v > hi else v


def curtain(x, t):
    """Horizontal structure of the aurora: where the rays are, 0..1.

    Three sines whose SPATIAL periods are mutually non-commensurate (17, 9.3,
    31 px) so no repeating tile is visible across 64 px, but whose TEMPORAL
    rates are integers (1, 2, 1 cycles per loop) so the whole thing wraps.
    """
    a = math.sin(2 * math.pi * (x / 17.0 + 1 * t))
    b = math.sin(2 * math.pi * (x / 9.3 - 2 * t) + 1.7)
    c = math.sin(2 * math.pi * (x / 31.0 + 1 * t) + 0.4)
    v = 0.45 * a + 0.33 * b + 0.22 * c          # in [-1, 1]
    v = (v + 1.0) * 0.5                          # -> [0, 1]
    # Gamma pushes the field toward dark, so the curtain is mostly gaps with
    # bright rays, rather than an even wash. This is what keeps the lit-pixel
    # fraction low enough to satisfy the "most pixels off" rule.
    return v ** 2.6


def band(y, x, t):
    """Vertical envelope -- the aurora's height and how far its rays hang."""
    # The band itself undulates slowly across x, so it is not a straight stripe.
    centre = BAND_Y + 2.4 * math.sin(2 * math.pi * (x / 41.0 + 1 * t))
    d = (y - centre) / BAND_SPREAD
    if d > 0:
        # Below centre: rays hang down, so a slower falloff.
        return math.exp(-d * d * 0.75)
    # Above centre: sharper top edge, as real aurora have.
    return math.exp(-d * d * 2.3)


def render_frame(t):
    img = Image.new("RGB", (W, H))
    px = img.load()
    for x in range(W):
        cur = curtain(x, t)
        for y in range(H):
            if y >= HORIZON:
                # Dark land. Not pure black: a hair of colour so the horizon
                # line reads as ground rather than as the panel ending.
                px[x, y] = (0, 1, 1)
                continue
            e = band(y, x, t) * cur
            if e <= 0.004:
                # Sky above/below the aurora, with a few stars.
                r = g = b = 0.0
            else:
                # Colour shifts with height inside the band: dense green low,
                # violet at the tips.
                f = clamp((BAND_Y - y) / 12.0 + 0.35, 0.0, 1.0)
                r = (LOW[0] + (HIGH[0] - LOW[0]) * f) * e
                g = (LOW[1] + (HIGH[1] - LOW[1]) * f) * e
                b = (LOW[2] + (HIGH[2] - LOW[2]) * f) * e
            # stars, drawn into the same buffer
            for sx, sy, base, cyc, ph in STARS:
                if sx == x and sy == y:
                    tw = 0.78 + 0.22 * math.sin(2 * math.pi * (cyc * t + ph))
                    v = STAR_PEAK * base * tw
                    r += v * 0.8; g += v * 0.86; b += v
            px[x, y] = (clamp(int(r + 0.5), 0, CEILING),
                        clamp(int(g + 0.5), 0, CEILING),
                        clamp(int(b + 0.5), 0, CEILING))
    return img


def main():
    frames = [render_frame(i / FRAMES) for i in range(FRAMES)]
    lum = lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]

    # 1. brightness ceiling
    peak = max(max(f.load()[x, y]) for f in frames
               for y in range(H) for x in range(W))
    assert peak <= CEILING, f"pixel at {peak} exceeds ceiling {CEILING}"

    # 2. most pixels off, measured on the most-lit frame
    worst = max(sum(1 for y in range(H) for x in range(W)
                    if lum(f.load()[x, y]) >= 3.0) for f in frames)
    frac = worst / float(W * H)
    assert frac < 0.40, f"{frac:.0%} lit -- too much of the panel is on"

    # 3. no blinking
    means = [sum(lum(f.load()[x, y]) for y in range(H) for x in range(W)) / (W * H)
             for f in frames]
    flick = max(means) - min(means)
    assert flick < 2.5, f"brightness swings {flick:.2f} -- too active for ambient"

    # 4. THE LOOP MUST BE SEAMLESS.
    #    This is the assert that justifies the integer-time-frequency design.
    #    If any temporal rate were fractional the field would not return, and
    #    the wrap would be a visible jump. Compare the wrap against the
    #    animation's own typical step (the same relative test verify.py uses).
    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])
    steps = sorted(step(frames[i], frames[i + 1]) for i in range(len(frames) - 1))
    p90 = steps[int(0.9 * len(steps))]
    wrap = step(frames[-1], frames[0])
    assert wrap <= 1.6 * max(1, p90), \
        f"loop seam: wrap {wrap} vs p90 step {p90} -- a temporal rate is not integral"

    # 5. IT MUST LOOK LIKE CURTAINS, NOT SOUP.
    #    Every check above passes on a uniform glow. The subject here is
    #    vertical structure, so measure it: along the band's centre row the
    #    brightness must alternate between rays and gaps several times.
    p = frames[0].load()
    row = [lum(p[x, int(BAND_Y)]) for x in range(W)]
    m = sum(row) / len(row)
    crossings = sum(1 for i in range(1, W) if (row[i] > m) != (row[i - 1] > m))
    assert crossings >= 6, \
        f"only {crossings} light/dark transitions across the band -- no curtain structure"

    out = "/opt/data/led-patterns/gifs/aurora-drift.gif"
    frames[0].save(out, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)
    import os
    print(f"  wrote {out}")
    print(f"  {len(frames)} frames @ {FPS}fps = {len(frames)/FPS:.1f}s, {os.path.getsize(out)} B")
    print(f"  peak {peak}/255, most-lit frame {frac:.0%}, flicker {flick:.2f}")
    print(f"  curtain transitions across band: {crossings}")
    print(f"  loop seam {wrap} vs p90 step {p90}")


if __name__ == "__main__":
    main()
