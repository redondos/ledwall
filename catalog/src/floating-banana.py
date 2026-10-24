#!/usr/bin/env python3
"""Floating Banana -- one banana drifting weightlessly in dark space.

Brief: "a visual of a floating banana".

Floating, not falling and not spinning. It bobs, drifts sideways, and rocks a
few degrees either way, the way something neutrally buoyant actually moves.


WHY THE BANANA IS A HAND-AUTHORED SPRITE
----------------------------------------
The skill is explicit and this is exactly the case it describes: any
recognisable glyph under ~12 px must be written out as a list of strings and
stamped pixel by pixel, because drawing it with curves looks correct in the
code and wrong on the panel.

A banana is a crescent, and a crescent computed from two arcs at this scale
degenerates into either a fat diagonal bar or a string of disconnected dots.
So BANANA below is authored by hand, and two properties are asserted in
pixels rather than trusted by eye:

  * It must BOW. A best-fit straight line through the top edge leaves a
    deviation whose sign is NEGATIVE across the middle span and positive at
    both ends -- measured `++++---------+++`, max 2.2 px. A straight diagonal
    bar measures ~0.0 and reads as a chip, not a fruit.
  * It must have DARK TIPS AT BOTH ENDS. Without the stem and blossom stubs a
    yellow crescent reads as a crescent MOON. This is the single detail that
    makes it legible as fruit, and it costs 3 pixels.


WHY IT ROCKS INSTEAD OF ROTATING
--------------------------------
The skill: "Fixed glyphs should stay fixed; if you want motion, mirror or flip
the sprite rather than rotating it." Rotating a hand-authored sprite makes
every frame lopsided in a DIFFERENT way, so the subject shimmers as it moves --
this cost three failed attempts on Anthropic's starburst.

So the banana never rotates. Its rock is a SHEAR: each row is offset
horizontally by an amount proportional to its distance from the sprite's
centre row. A shear of a pixel grid is exact -- every source pixel lands on
exactly one destination pixel -- so the silhouette is identical in every frame
and only its lean changes. At the few degrees used here a shear and a rotation
are visually indistinguishable, and the shear cannot shimmer.


WHY THE LOOP CLOSES
-------------------
Every motion is a sine or cosine with an INTEGER number of cycles per loop, so
the last frame flows into the first exactly. Bob, drift and rock run at 1, 1
and 2 cycles respectively -- incommensurate enough that the path is a slow
Lissajous figure rather than an obvious back-and-forth, but all integers.

The one thing that must NOT be integer-locked in the same phase is everything
at once: if bob, drift and rock all peak together the motion looks mechanical.
They are offset by a quarter and an eighth of a cycle.


BRIGHTNESS
----------
A banana is a bright object and this is not a sleep visual, so it is allowed
real colour -- but a hard CEILING is still applied as the LAST step before
each frame is emitted, per the skill, so additive stacking can never overshoot
it. Background is literally (0,0,0): the brief says floating, and a background
wash that looks black in a thumbnail still turns on every LED.

NATIVE 64x64 RATHER THAN A ROW-DOUBLE
-------------------------------------
Renders both panels itself instead of deriving s3 with make_s3.py. The
row-double would stretch the banana to twice its height -- a 16x6 sprite
becoming 16x12, which is no longer a banana. Same class of problem as
bubble-rise's ellipses, and no check in verify.py would catch it.

Run with no arguments to build both assets.
"""
import math

from PIL import Image

W = 64
FRAMES = 96
FPS = 16                      # 6.0 s loop

SS = 3                        # supersampling for the glow only; the sprite
                              # itself is stamped at 1:1 so it stays crisp

CEILING = 210                 # hard cap on any channel, applied last

# ---------------------------------------------------------------------------
# The banana. Hand-authored -- see the module docstring.
#
#   .  empty
#   h  highlight   pale yellow, the lit upper-left facets
#   p  peel        mid yellow, the body
#   s  shadow      amber, the underside
#   t  tip         brown, stem and blossom end
#
# Lying horizontally and bowed UPWARD. Horizontal because a 64x32 panel is
# wide and a vertical banana wastes that while leaving no headroom to float.
# ---------------------------------------------------------------------------
BANANA = [
    "....hhhhhhh.....",
    "..hhpppppppph...",
    ".tpppppppppppps.",
    "tsppppppppppppst",
    ".sssppppppppss..",
    "...ssssssssss...",
]
BW = len(BANANA[0])
BH = len(BANANA)

_PALETTE_RAW = {
    "h": (255, 242, 150),     # highlight
    "p": (250, 205,  40),     # peel
    "s": (186, 132,  22),     # shadow / underside
    "t": ( 96,  58,  20),     # stem and blossom tip
}


def _fit_palette(raw, ceiling):
    """Scale a palette under `ceiling` PROPORTIONALLY, preserving hue.

    Clamping each channel independently at the ceiling DESATURATES the colour,
    because it squashes the bright channels toward each other while leaving the
    dim ones untouched. Measured here: the peel (250,205,40) clamped to
    (210,205,40), taking its R/G ratio from 1.22 to 1.02 -- banana yellow
    turning OLIVE. The highlight (255,242,150) clamped to (210,210,150), i.e.
    exactly neutral in R and G.

    Scaling every channel by one factor keeps every ratio intact (1.22 -> 1.22,
    1.41 -> 1.40) and the colour stays the colour, just dimmer. The ceiling is
    still enforced in the writeback as a backstop against additive stacking.
    """
    mx = max(v for rgb in raw.values() for v in rgb)
    if mx <= ceiling:
        return dict(raw)
    k = ceiling / float(mx)
    return {ch: tuple(int(round(v * k)) for v in rgb) for ch, rgb in raw.items()}


PALETTE = _fit_palette(_PALETTE_RAW, CEILING)

# Motion. Every rate is an INTEGER number of cycles per loop.
# Vertical travel, as a FRACTION of the free space above and below the banana,
# rather than a fixed pixel count.
#
# A fixed amplitude wasted the s3 panel: at 4.2 px scaled to 8.4 px the banana
# used only 53% of the 64-row height and left a 15-row dead band at each edge.
# verify.py's letterbox detector flagged that, and it was RIGHT to -- a real
# padded asset covers 50% with a 16-row band, which is indistinguishable. The
# honest fix was the art, not the checker: the banana should use the panel it
# is given.
#
# 0.80 of the available space keeps a small margin so it never clips.
BOB_FRAC = 0.80
BOB_CYC = 1
DRIFT_AMP = 6.0               # horizontal travel, px
DRIFT_CYC = 1
# Shear slope: px of horizontal offset per row away from the middle row.
#
# At 0.30 the rock was real but invisible. The sprite is only 6 rows tall, so
# the furthest row is 3 from the middle and the largest offset was
# round(3*0.30) = 1 px -- a one-pixel lean. Worse, the offset quantised to
# ZERO for 36 of the 96 frames, so for 38% of the loop the banana did not lean
# at all. Rendering produced just 5 distinct shapes.
#
# 0.62 gives round(3*0.62) = 2 px at the tips and keeps intermediate rows
# moving, so the lean is legible and continuous. It cannot go much higher:
# a shear that outruns the sprite's own bow stops reading as a rock and starts
# reading as a different, broken shape.
ROCK_AMP = 0.62
ROCK_CYC = 2

# Phase offsets so the three motions do not peak together and look mechanical.
BOB_PH = 0.00
DRIFT_PH = 0.25
ROCK_PH = 0.125

# A soft halo so the banana reads as floating in space rather than pasted on
# black. Kept dim and tight -- it must not become an ambient wash.
GLOW_R = 7.0
GLOW_MAX = 0.20               # fraction of CEILING at the glow's brightest


def clamp(v, lo=0, hi=255):
    return max(lo, min(hi, int(round(v))))


def sprite_pixels(rock):
    """Yield (dx, dy, rgb) for the banana, sheared by `rock`.

    dx/dy are INTEGER offsets from the sprite's top-left, NOT from its
    floating-point centre.

    THIS DISTINCTION IS THE WHOLE BUG THAT COST THIS FILE A RENDER.
    The sprite is 16x6 -- both dimensions EVEN -- so its centre sits at
    (7.5, 2.5) and every offset from it is a half-integer. Adding a float
    panel position and calling round() then collapses neighbours together,
    because Python rounds half to EVEN: 13.5 -> 14 and 14.5 -> 14 are the
    same row. Measured: 71 source pixels landed on just 22 destinations, with
    up to 4 pixels stacked in one cell. The banana was being crushed to a
    quarter of its area, and it still looked like "a small yellow thing" so
    nothing but a pixel count would have caught it.

    Integer offsets plus an integer anchor (see render_frame) mean every
    source pixel maps to exactly one destination, always.

    The shear is likewise an INTEGER offset per row, which is why the
    silhouette is bit-identical in every frame and only its lean changes --
    the reason this rocks instead of rotating, per the skill: a rotation
    resamples and makes each frame lopsided differently, so the subject
    shimmers.
    """
    mid = (BH - 1) // 2
    for y, row in enumerate(BANANA):
        # Shear: rows above the middle slide one way, rows below the other.
        off = int(round((y - mid) * rock))
        for x, ch in enumerate(row):
            if ch == ".":
                continue
            yield (x + off, y, PALETTE[ch])


def render_frame(t, H=32):
    """One frame at loop phase t in [0,1). Returns a PIL RGB image.

    H is the panel height: 32 for m4, 64 for s3. The banana's SIZE does not
    change with H -- it is a physical object and should look the same on both
    boards. The taller panel simply gives it more room to float, and the bob
    amplitude scales so it uses that room.
    """
    img = Image.new("RGB", (W, H), (0, 0, 0))
    px = img.load()

    # Centre of the panel, plus this frame's drift and bob.
    #
    # The bob fills the free space above and below the sprite, so the banana
    # uses the whole panel on both geometries instead of hovering in a band in
    # the middle. The +1 margin keeps it from touching the very edge row.
    bob_amp = BOB_FRAC * ((H - BH) / 2.0 - 1.0)
    cx = W / 2.0 + DRIFT_AMP * math.sin(2 * math.pi * (DRIFT_CYC * t + DRIFT_PH))
    cy = H / 2.0 + bob_amp * math.sin(2 * math.pi * (BOB_CYC * t + BOB_PH))
    rock = ROCK_AMP * math.sin(2 * math.pi * (ROCK_CYC * t + ROCK_PH))

    # --- halo, drawn first so the sprite lands on top of it ---
    # Accumulated into a float buffer then written once, so it cannot stack
    # past the ceiling.
    gmax = GLOW_MAX * CEILING
    y0, y1 = max(0, int(cy - GLOW_R - BH)), min(H, int(cy + GLOW_R + BH) + 1)
    x0, x1 = max(0, int(cx - GLOW_R - BW)), min(W, int(cx + GLOW_R + BW) + 1)
    for y in range(y0, y1):
        for x in range(x0, x1):
            # distance to the banana's bounding ellipse, roughly
            dx = (x + 0.5 - cx) / (BW / 2.0 + GLOW_R * 0.5)
            dy = (y + 0.5 - cy) / (BH / 2.0 + GLOW_R)
            d = math.hypot(dx, dy)
            if d >= 1.0:
                continue
            a = (1.0 - d) ** 2
            px[x, y] = (clamp(gmax * a * 1.00, 0, CEILING),
                        clamp(gmax * a * 0.80, 0, CEILING),
                        clamp(gmax * a * 0.22, 0, CEILING))

    # --- the banana itself, stamped straight into the buffer ---
    # Per the skill: stamp into the image buffer, never through a draw context
    # layered under later fills.
    #
    # The anchor is rounded to an INTEGER top-left ONCE, then integer sprite
    # offsets are added to it. Rounding per-pixel instead collapsed 71 source
    # pixels onto 22 destinations -- see sprite_pixels' docstring.
    ax = int(round(cx - (BW - 1) / 2.0))
    ay = int(round(cy - (BH - 1) / 2.0))
    for dx, dy, rgb in sprite_pixels(rock):
        x, y = ax + dx, ay + dy
        if 0 <= x < W and 0 <= y < H:
            px[x, y] = (clamp(rgb[0], 0, CEILING),
                        clamp(rgb[1], 0, CEILING),
                        clamp(rgb[2], 0, CEILING))

    return img


def build(H, out):
    """Render, verify and write one panel's asset. H is 32 (m4) or 64 (s3).

    Every assert runs against BOTH renders -- the s3 asset is not a derivative
    here, so it does not get to inherit confidence from the m4 one.
    """
    lum = lambda c: (c[0] * 299 + c[1] * 587 + c[2] * 114) / 1000.0

    # Detect the subject by EXACT PALETTE MATCH, not by a colour threshold.
    #
    # The first version counted `R > 120 and B < 110`, which quietly excluded
    # the highlight (B=150) and the brown tips, so it found 18 pixels where the
    # sprite has 71 and reported the banana as "clipped by a panel edge" when
    # nothing was clipped at all. A threshold invented to describe a colour is
    # a second, unverified copy of the palette; matching the palette itself
    # cannot drift away from it.
    #
    # The halo is a smooth ramp and never lands exactly on a palette entry, so
    # this separates subject from glow cleanly.
    SPRITE_RGB = set(PALETTE.values())
    def subject_pixels(p):
        return [(x, y) for y in range(H) for x in range(W) if p[x, y] in SPRITE_RGB]

    # ---- structural invariants, checked BEFORE spending time rendering ----
    for name, cyc in (("bob", BOB_CYC), ("drift", DRIFT_CYC), ("rock", ROCK_CYC)):
        assert float(cyc).is_integer() and cyc >= 1, \
            f"{name} must be a whole number of cycles per loop or the loop seams"

    # THE PALETTE MUST STILL BE THE COLOUR IT WAS. Per-channel clamping at the
    # ceiling desaturates: the peel's R/G ratio went 1.22 -> 1.02 (yellow to
    # olive) before _fit_palette existed. Proportional scaling must hold every
    # ratio to within a rounding step.
    for ch, raw in _PALETTE_RAW.items():
        fit = PALETTE[ch]
        assert max(fit) <= CEILING, f"'{ch}' {fit} exceeds the ceiling {CEILING}"
        for i, j in ((0, 1), (1, 2)):
            if raw[j] and fit[j]:
                a, b = raw[i] / raw[j], fit[i] / fit[j]
                # RELATIVE tolerance, not absolute. These ratios span 0.5 to
                # 6.0 across the palette, and one rounding step on a channel of
                # 18 moves a ratio of 6.00 by 0.06 -- which an absolute 0.05
                # tolerance flags as a hue shift when it is pure quantisation.
                assert abs(a - b) / a < 0.04, (
                    f"'{ch}' shifted hue under the ceiling: {raw} -> {fit} "
                    f"(channel ratio {a:.2f} -> {b:.2f}, "
                    f"{100*abs(a-b)/a:.1f}% off)")

    # THE SPRITE MUST BOW. A straight diagonal bar is not a banana.
    # Fit a line to the top edge; the deviation must be negative across the
    # middle (top edge riding higher) and positive at both ends.
    tops, xs = [], []
    for x in range(BW):
        col = [y for y in range(BH) if BANANA[y][x] != "."]
        if col:
            xs.append(x)
            tops.append(col[0])
    n = len(xs)
    mx = sum(xs) / n
    my = sum(tops) / n
    slope = (sum((xs[i] - mx) * (tops[i] - my) for i in range(n))
             / sum((x - mx) ** 2 for x in xs))
    icept = my - slope * mx
    dev = [tops[i] - (icept + slope * xs[i]) for i in range(n)]
    mid = dev[n // 3: 2 * n // 3]
    assert max(abs(d) for d in dev) >= 1.0, (
        f"the sprite does not bow (max deviation {max(abs(d) for d in dev):.2f} px) "
        "-- a straight bar reads as a chip, not a banana")
    assert all(d < 0.5 for d in mid), (
        "the middle of the top edge does not ride above the straight-line fit; "
        "the banana is bowed the wrong way or not at all")

    # IT MUST HAVE DARK TIPS AT BOTH ENDS, or it reads as a crescent moon.
    tip_cols = [x for x in range(BW) if any(BANANA[y][x] == "t" for y in range(BH))]
    assert tip_cols, "no stem/tip pixels -- a bare yellow crescent is a MOON"
    assert min(tip_cols) <= 1 and max(tip_cols) >= BW - 2, (
        f"tips only at columns {tip_cols}; a banana needs a dark stub at BOTH "
        "ends or it reads as a moon")

    frames = [render_frame(i / FRAMES, H) for i in range(FRAMES)]

    # ---- 1. THE BANANA IS ALWAYS FULLY ON THE PANEL ----------------------
    # It is floating, not drifting off-screen. The subject must never be
    # clipped, in any frame.
    n_sprite = sum(1 for row in BANANA for ch in row if ch != ".")
    for i, f in enumerate(frames):
        got = len(subject_pixels(f.load()))
        assert got == n_sprite, (
            f"frame {i}: {got} sprite pixels on the panel but the sprite has "
            f"{n_sprite} -- it is clipped by an edge or overdrawn")

    # ---- 2. THE SILHOUETTE MUST BE IDENTICAL IN EVERY FRAME --------------
    # This is what proves the shear does not shimmer. A rotation would change
    # the lit-pixel COUNT frame to frame as pixels alias in and out; an
    # integer shear cannot.
    counts = [len(subject_pixels(f.load())) for f in frames]
    assert max(counts) - min(counts) == 0, (
        f"lit-pixel count varies {min(counts)}..{max(counts)} across the loop -- "
        "the sprite is being resampled, not sheared, and will shimmer")

    # ---- 3. IT MUST ACTUALLY MOVE ----------------------------------------
    # Track the subject's centroid and require real travel on both axes.
    cents = []
    for f in frames:
        pts = subject_pixels(f.load())
        cents.append((sum(q[0] for q in pts) / len(pts),
                      sum(q[1] for q in pts) / len(pts)))
    xtrav = max(c[0] for c in cents) - min(c[0] for c in cents)
    ytrav = max(c[1] for c in cents) - min(c[1] for c in cents)
    assert xtrav >= 6.0, f"horizontal drift is only {xtrav:.1f} px; barely moves"
    assert ytrav >= 4.0, f"vertical bob is only {ytrav:.1f} px; barely moves"

    # ---- 3b. IT MUST USE THE PANEL IT IS GIVEN ---------------------------
    # With a FIXED bob amplitude the banana hovered in a band in the middle of
    # the s3 panel: 53% of the height used, a 15-row dead band at each edge.
    # verify.py's letterbox detector flagged that and was RIGHT to -- a truly
    # padded asset covers 50% with a 16-row band, which is the same signature.
    # There is no threshold separating them, so the art has to fill the panel.
    rows = set()
    for f in frames:
        p = f.load()
        for y in range(H):
            if y not in rows and any(p[x, y] != (0, 0, 0) for x in range(W)):
                rows.add(y)
    cover = (max(rows) - min(rows) + 1) / float(H)
    dead = min(min(rows), H - 1 - max(rows))
    assert cover >= 0.85, (
        f"content covers only {cover:.0%} of the panel height with a {dead}-row "
        "dead band -- indistinguishable from letterboxing; scale the bob to H")

    # ---- 4. IT MUST ROCK, AND ROCK BOTH WAYS -----------------------------
    # Measure the lean directly: the x-offset between the sprite's top row and
    # its bottom row. Must swing through both signs, or it leans one way only.
    # MEASURE THE RENDERED SPRITE, not the formula.
    #
    # The first version of this check recomputed the shear from ROCK_AMP and
    # asserted on that, so it reported a healthy lean of -2..2 while the
    # rendered banana leaned by ONE pixel and sat perfectly upright for 36 of
    # the 96 frames. An assert that re-derives the thing it is testing only
    # proves the arithmetic is self-consistent.
    #
    # Lean is measured as the x-offset between the sprite's topmost and
    # bottommost rows, taken from the actual pixels on the panel.
    leans = []
    for f in frames:
        pts = subject_pixels(f.load())
        ymin, ymax = min(q[1] for q in pts), max(q[1] for q in pts)
        top = [q[0] for q in pts if q[1] == ymin]
        bot = [q[0] for q in pts if q[1] == ymax]
        leans.append((sum(top) / len(top)) - (sum(bot) / len(bot)))
    assert min(leans) < -0.5 < 0.5 < max(leans), (
        f"the banana does not rock through vertical (lean range "
        f"{min(leans):.1f}..{max(leans):.1f})")
    assert max(leans) - min(leans) >= 2.5, (
        f"the rock is only {max(leans)-min(leans):.1f} px peak to peak; "
        "too subtle to read on the panel")
    # It must also not spend most of the loop bolt upright.
    flat = sum(1 for v in leans if abs(v) < 0.5)
    assert flat < 0.30 * FRAMES, (
        f"the banana is upright for {flat} of {FRAMES} frames "
        f"({100*flat/FRAMES:.0f}%) -- the shear is quantising to zero")

    # ---- 5. BRIGHTNESS CEILING -------------------------------------------
    # Scan EVERY frame. An every-Nth-frame sample missed a single over-ceiling
    # pixel in bubble-rise; do not repeat that.
    peak = max(max(f.load()[x, y]) for f in frames
               for y in range(H) for x in range(W))
    assert peak <= CEILING, f"peak channel {peak} exceeds the ceiling {CEILING}"

    # ---- 6. MOST OF THE PANEL STAYS DARK ---------------------------------
    # It is one object floating in space, not a colour wash.
    fracs = []
    for f in frames:
        p = f.load()
        lit = sum(1 for y in range(H) for x in range(W) if lum(p[x, y]) >= 3)
        fracs.append(lit / float(W * H))
    assert max(fracs) < 0.34, \
        f"{max(fracs):.0%} of the panel is lit; the halo has become a wash"

    # ---- 7. THE LOOP MUST CLOSE ------------------------------------------
    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])

    steps = sorted(step(frames[i], frames[i + 1]) for i in range(len(frames) - 1))
    p90 = steps[int(0.9 * len(steps))]
    wrap = step(frames[-1], frames[0])
    assert wrap <= 1.6 * max(1, p90), f"loop seam: wrap {wrap} vs p90 step {p90}"
    # ...and must not be zero, or verify.py calls it a still image.
    assert wrap > 30, f"only {wrap} px differ across the wrap; reads as static"

    frames[0].save(out, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)

    means = [sum(lum(f.load()[x, y]) for y in range(H) for x in range(W)) / (W * H)
             for f in frames]
    import os
    print(f"wrote {out}  ({W}x{H})")
    print(f"  {FRAMES} frames @ {FPS}fps = {FRAMES/FPS:.1f}s, {os.path.getsize(out)} B")
    print(f"  peak {peak}/255 (ceiling {CEILING}), most-lit {max(fracs):.0%}")
    print(f"  sprite {counts[0]} px, IDENTICAL in all {FRAMES} frames (no shimmer)")
    print(f"  travel: {xtrav:.1f} px across, {ytrav:.1f} px up/down "
          f"(uses {cover:.0%} of panel height)")
    print(f"  rock: lean {min(leans):+.1f}..{max(leans):+.1f} px measured on the "
          f"sprite, upright in {flat}/{FRAMES} frames")
    print(f"  mean luma {sum(means)/len(means):.2f}, "
          f"flicker range {max(means)-min(means):.2f}")
    print(f"  loop seam {wrap} vs p90 step {p90}")


def main():
    # Both resolutions, rendered NATIVELY. A row-double would stretch a 16x6
    # banana into a 16x12 one, which is not a banana.
    build(32, "/opt/data/led-patterns/gifs/floating-banana.gif")
    print()
    build(64, "/opt/data/led-patterns/gifs-s3/floating-banana.gif")


if __name__ == "__main__":
    main()
