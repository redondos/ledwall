#!/usr/bin/env python3
"""Infinite mandala zoom: concentric rings spinning in alternating directions.

Reference: a 12-fold kaleidoscopic mandala on near-black -- bright white core,
then bands of gold spikes, royal blue petals, gold chevrons and crimson petals
radiating outward.

THE TWO IDEAS THAT MAKE THIS WORK
---------------------------------

1. THE ZOOM IS EXPONENTIAL, AND THE LOOP MUST SHIFT BY A WHOLE NUMBER OF RING
   SLOTS -- AN EVEN NUMBER OF THEM.

   Rings sit at radii r_k = R0 * Q**k with Q = 2. Over one loop the field
   scales by Q**SHIFT with SHIFT = 2, i.e. exactly 4x, and every ring lands
   precisely on the slot that was two indices out at t=0. Frame N is then
   pixel-wise continuous with frame 0: the loop is seamless *and* the zoom
   appears to continue forever. A linear zoom cannot do this; it snaps back.

   THE FIRST VERSION OF THIS FILE GOT IT WRONG and the seam assert caught it:
   radii 2x apart with SHIFT=1 and a 4-long style cycle meant ring k landed on
   slot k+1, which had a DIFFERENT motif and the OPPOSITE spin direction. The
   seam measured 1298px against a 102px mean step -- a hard visible break.

   For the wrap to be invisible, for every k:
       style(k) == style(k+SHIFT)   ->  len(STYLES) must divide SHIFT
       sign(k)  == sign(k+SHIFT)    ->  SHIFT must be EVEN
   SHIFT=2 with 2 styles satisfies both. (SHIFT=1 fails the sign test for ANY
   style cycle, so a single-slot zoom can never counter-rotate seamlessly.)

2. COUNTER-ROTATION MUST BE COMMENSURATE OR THE LOOP SEAMS.

   Ring k spins at ang(k,t) = (-1)**k * t * TURNS * (2*pi/SYMMETRY).
   Because the motif repeats SYMMETRY times around the ring, rotating by a
   whole number of 2*pi/SYMMETRY steps is INDISTINGUISHABLE from not rotating
   at all. So TURNS must be an INTEGER -- then every ring returns to a
   visually identical state at t=1 regardless of direction or speed.

   Adjacent rings have opposite parity, so they spin in opposite directions:
   exactly the "inner one goes the other way, and its inner one again" the
   brief asks for, all the way down.

   This is why the skill's "rotating a computed glyph shimmers" warning does
   not bite here. That warning is about a FIXED sprite whose rasterisation is
   lopsided at each angle. A mandala is rotationally symmetric by construction,
   and we supersample (see below), so there is no preferred orientation to
   shimmer against.

ANTI-ALIASING IS NOT OPTIONAL HERE
----------------------------------
Radial spokes at 12-fold symmetry on a 64px grid alias horribly: adjacent
spokes touch into a blob near the centre and break into disconnected dots
further out (exactly the failure the skill records for a 6-spoke starburst at
r=5). We render at SS=3 (192x192) and box-downsample. That trades hard pixel
edges for smooth ones, which is correct for a glowing mandala -- it is a light
source, not pixel-art with a palette to preserve.

The centre is deliberately BLOWN OUT to white. Detail below ~2px cannot
resolve, so rather than let it turn to mud we let it bloom, which also sells
the "falling into it forever" read.

Colour budget: the panel contract allows <= 64 colours. A smooth radial glow
would blow past that instantly, so the final image is quantised to 64 with a
fixed adaptive palette.

Output: gifs/mandala-zoom.gif (64x32, m4). Derive the 64x64 s3 asset with
    /opt/hermes/.venv/bin/python make_s3.py mandala-zoom
"""
import math
import os

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "gifs", "mandala-zoom.gif")

# Panel geometry. Both panels are rendered NATIVELY rather than deriving the
# 64x64 by stretching the 64x32: a row-double turns every ring into a 2:1
# ellipse and doubles the pixels without adding detail, whereas this generator
# is fully parameterised by (W, H) so the square panel gets true circles and
# real resolution in the extra rows. (The skill prefers a native render
# whenever the generator supports one; this one does.)
PANELS = {"m4": (64, 32), "s3": (64, 64)}

W, H = 64, 32               # rebound per panel in main()
SS = 3                      # supersample factor; 192x96 internally
FRAMES = 48
FPS = 16                    # 48/16 = 3.0s loop
SYMMETRY = 12               # 12-fold, matching the reference

# Ring geometry. Radii are a factor Q apart; the loop advances the field by
# SHIFT slots, so the visible zoom over one loop is Q**SHIFT.
# SHIFT must be EVEN (to preserve spin parity) and divisible by len(STYLES).
SHIFT = 2
Q = 2.0                     # ring radius ratio -> loop zoom is Q**SHIFT = 4x
R0 = 2.0                    # radius of ring k=0 at t=0, in panel pixels

# Ring half-thickness as a fraction of its radius.
#
# THIS HAS A HARD CEILING AND IT DRIVES THE WHOLE GEOMETRY. Neighbouring rings
# are Q apart, so they stay clear of each other only while
#     f < (Q - 1) / (Q + 1)
# An earlier version used Q=sqrt(2) (a 2x zoom per loop) with f=0.26, which is
# well past that ceiling of 0.172: EVERY ring overlapped both neighbours.
# Counter-rotating bands that physically overlap smear into each other, so the
# effect the brief asks for could not read -- and it also wrecked the
# rotation measurement, because a profile sampled at ring k's radius was
# picking up rings k-1 and k+1 spinning the other way.
#
# Q=2 raises the ceiling to 0.333, which buys genuinely thick bands with dark
# gaps between them. The cost is a 4x zoom per loop instead of 2x, which reads
# as a stronger dive and is, if anything, more what "endless zoom" means.
THICK_F = 0.28              # ceiling is 0.333; leaves a 0.16*base dark gap

# Per-ring style, cycled by k. len(STYLES) MUST divide SHIFT, so with SHIFT=2
# this list has exactly two entries. Adjacent rings alternate, and because
# parity is preserved under a shift of 2 the wrap is invisible.
#   (motif, colour)
STYLES = [
    ("petal",   ( 90, 150, 255)),   # royal blue petals
    ("chevron", (255, 200,  70)),   # gold chevrons
]

# Additive gain on every ring. The blend is additive (overlapping edges get
# brighter, which is what sells a light source), so this lifts the whole
# figure without washing out the dark gaps between rings -- those have no
# contribution to amplify. Mean luma was 58 before this, dim for a mandala
# that is meant to glow.
GAIN = 1.45

# Integer LOBE-STEPS per loop (see note 2). Same for every ring so the wrap
# holds; direction alternates by ring parity, which produces the
# counter-rotation.
#
# TURNS=1 was too subtle to read: one lobe is 360/SYMMETRY = 30 degrees, so a
# ring crawled 30 deg over the whole 3s loop and measured as a 1-2 deg drift
# per eighth. The brief asks for rings that visibly SPIN, so step 6 lobes =
# 180 deg per loop (60 deg/s), which is a clear rotation while still landing
# on an identical-looking state at the wrap.
TURNS = 6

# Crimson accent, to pick up the reference's red band.
#
# It CANNOT be keyed to its own ring period. An earlier version tinted every
# 6th ring (`k % 6 == 0`) and reasoned "6 is a multiple of SHIFT so it
# survives the wrap" -- backwards. The wrap slides k by SHIFT, so any periodic
# property must have a period that DIVIDES SHIFT, not one that SHIFT divides.
# With SHIFT=2 that leaves periods 1 and 2 only, and the 6-ring accent showed
# up as exactly 6 colour mismatches at the wrap while radii, motif and spin
# all aligned.
#
# So the red is applied per-STYLE instead (period 2, which divides SHIFT):
# petals carry a crimson core that fades to blue at their tips, giving three
# reading colours -- red, blue, gold -- with a period the wrap preserves.
ACCENT = (255, 40, 60)
# How far the petal band pulls to crimson at its inner edge.
#
# This has to go nearly to 1.0. At 0.55 the mixed colour came out (169,92,156)
# -- a muddy purple whose blue channel still dominated, and a colour census of
# the rendered frame found ZERO red pixels: blue 820, gold 288, red 0. Additive
# blending means the surrounding blue keeps piling on, so a half-mix never
# reads as red. At 0.95 the inner edge is essentially pure crimson and the
# band grades crimson -> blue outward, giving the reference's three colours.
ACCENT_MIX = 0.95

BG = (6, 2, 12)             # near-black with a violet undertone


def ring_style(k):
    """(motif, colour) for ring k. Period len(STYLES), which divides SHIFT.

    EVERY periodic property of a ring must have a period that DIVIDES SHIFT,
    or ring k and ring k+SHIFT differ and the wrap is visible. That is the
    only rule here, and breaking it is what produced both seam bugs.
    """
    return STYLES[k % len(STYLES)]


def blend(dst, x, y, rgb, a):
    """Additive-ish blend into the supersampled buffer.

    Additive rather than alpha because this is a light source: overlapping
    petals should get BRIGHTER, which is what sells the glow toward the
    centre. Clamped to 255.
    """
    if a <= 0:
        return
    i = (y * W * SS + x) * 3
    for c in range(3):
        v = dst[i + c] + int(rgb[c] * a)
        dst[i + c] = 255 if v > 255 else v


def motif_radius(kind, theta, base):
    """Radial extent of the motif at angle theta, for a ring of radius `base`.

    Each motif is a periodic function of theta with SYMMETRY lobes. Returning
    a radius (rather than stamping a shape) keeps everything continuous, which
    is what lets the supersampler produce clean edges at any rotation.
    """
    # phase within one lobe, in [-pi/SYM, +pi/SYM]
    lobe = (theta % (2 * math.pi / SYMMETRY)) - math.pi / SYMMETRY
    u = lobe * SYMMETRY / math.pi           # normalised [-1, 1]

    if kind == "petal":
        # rounded almond: fat in the middle of the lobe
        return base * (0.55 + 0.45 * math.cos(u * math.pi / 2) ** 2)
    if kind == "chevron":
        # kite/arrow: linear rise to a point
        return base * (0.55 + 0.45 * (1.0 - abs(u)))
    # spike: sharp, narrow, reaches furthest
    return base * (0.45 + 0.62 * max(0.0, 1.0 - abs(u) * 1.9))


def render_frame(t, supersampled=False):
    """Render one frame at zoom phase t in [0,1). Returns a PIL RGB image.

    supersampled=True returns the pre-downsample buffer. Only the rotation
    check uses it: at 64x32 a ring of radius 4 touches just 30 distinct pixels
    against 12 lobes -- about 2.5 samples per lobe, at the Nyquist limit -- so
    an angular measurement there latches onto quantisation and can report the
    wrong SIGN. Verified: the same ring measured -15 deg on the panel grid and
    +11.0 deg (matching the applied +11.25) on the 3x buffer.
    """
    buf = bytearray(BG * (W * SS * H * SS))
    cx, cy = W * SS / 2.0, H * SS / 2.0
    # The field advances SHIFT slots over one loop: zoom = Q**(SHIFT*t).
    zoom = Q ** (SHIFT * t)

    # Which rings to draw. THIS MUST BE DERIVED FROM THE VISIBLE RADIUS
    # WINDOW, NOT A FIXED k RANGE.
    #
    # The second bug in this file: with `for k in range(-4, N_RINGS)` the ring
    # set was k=-4..8 at t=0 but k=-4..7 at t=1 -- 13 rings versus 12, because
    # zooming pushed the outermost past the cull and pulled a new one in at
    # the centre that the fixed range never produced. The seam was zero at
    # r=5..8 and grew steadily outward (measured: mean |diff| 0 at r=6, 160 at
    # r=30), which is the signature of a TRUNCATED field, not a style
    # mismatch. An "endless" zoom has to actually be endless at both ends.
    #
    # So: solve for the k whose radius brackets the window and iterate that,
    # which yields the same COUNT and the same relative positions at every t.
    max_r = math.hypot(W, H) / 2.0 + 2.0
    r_hi = max_r * 1.7
    r_lo = 0.30                      # below this a ring is sub-pixel anyway
    k_lo = int(math.floor(math.log(r_lo / (R0 * zoom)) / math.log(Q)))
    k_hi = int(math.ceil(math.log(r_hi / (R0 * zoom)) / math.log(Q)))

    rings = []
    for k in range(k_lo, k_hi + 1):
        base = R0 * (Q ** k) * zoom
        kind, rgb = ring_style(k)
        # Integer TURNS * lobe angle == visually identical at t=0 and t=1.
        # (-1)**k alternates direction between neighbouring rings.
        ang = ((-1) ** k) * t * TURNS * (2 * math.pi / SYMMETRY)
        # Thickness scales with the ring so it looks self-similar under zoom.
        # The 1.1px floor keeps the inner rings from thinning to nothing: at
        # r=4 the proportional thickness is only +/-1.1px and the ring
        # measured a weak 30-67 luma against 46-115 for the outer bands.
        # The floor only engages inside r~4, where rings are close enough to
        # the bloom that slight overlap does not read as smearing.
        thick = max(1.1, base * THICK_F) * SS
        rings.append((base * SS, ang, kind, rgb, thick))

    # Rasterise. Iterating pixels (not shapes) is what keeps every rotation
    # angle equally well sampled -- no preferred orientation, so no shimmer.
    for py in range(H * SS):
        dy = py + 0.5 - cy
        for px in range(W * SS):
            dx = px + 0.5 - cx
            r = math.hypot(dx, dy)
            if r < 0.5:
                continue
            theta = math.atan2(dy, dx)

            for base, ang, kind, rgb, thick in rings:
                # cheap reject before the expensive motif call
                if abs(r - base) > thick * 1.6:
                    continue
                rr = motif_radius(kind, theta + ang, base)
                d = abs(r - rr)
                if d < thick:
                    # soft falloff -> anti-aliased edge
                    a = (1.0 - d / thick) ** 1.6
                    col = rgb
                    if kind == "petal":
                        # Crimson at the inner edge fading to the ring colour
                        # outward: gives the reference's red band without a
                        # per-ring accent (which the wrap cannot preserve).
                        # sqrt profile: crimson holds across the inner HALF of
                        # the band instead of a thin sliver at the very edge,
                        # so the red survives the downsample to 64x32.
                        u2 = max(0.0, min(1.0, (rr - r) / thick))
                        g = ACCENT_MIX * math.sqrt(u2)
                        col = (int(rgb[0] + (ACCENT[0] - rgb[0]) * g),
                               int(rgb[1] + (ACCENT[1] - rgb[1]) * g),
                               int(rgb[2] + (ACCENT[2] - rgb[2]) * g))
                    blend(buf, px, py, col, a * GAIN)

    img = Image.frombytes("RGB", (W * SS, H * SS), bytes(buf))
    if supersampled:
        return img
    # Box downsample = the actual anti-aliasing step.
    img = img.resize((W, H), Image.BOX)

    # Core bloom. Detail under ~2px cannot resolve on the panel, so blow the
    # centre out to white rather than letting it read as mud.
    #
    # KEEP THIS TIGHT. At BLOOM_R=6 on a 32px-tall panel the skirt covered
    # nearly 40% of the visible height and swallowed the rings at r=2 and r=4
    # whole: the radial luma profile was a flat 40-65 mush from r=4 to r=9
    # with no ring structure at all. Only rings from r=8 outward survived.
    # A steeper falloff over a smaller radius reads as a hot core instead of
    # a fog bank, and lets the inner rings show.
    BLOOM_R = 3.2
    px = img.load()
    ccx, ccy = W / 2.0, H / 2.0
    for y in range(H):
        for x in range(W):
            r = math.hypot(x + 0.5 - ccx, y + 0.5 - ccy)
            if r < BLOOM_R:
                g = (1.0 - r / BLOOM_R) ** 2.4
                o = px[x, y]
                px[x, y] = (
                    min(255, int(o[0] + 255 * g)),
                    min(255, int(o[1] + 240 * g)),
                    min(255, int(o[2] + 250 * g)),
                )
    return img


def build(panel):
    """Render, verify and encode the GIF for one panel.

    Rebinds the module-level W/H so every helper picks up this panel's
    geometry, then runs the full assertion suite against THIS render -- the
    checks matter just as much at 64x64, where the extra rows change which
    rings are visible.
    """
    global W, H
    W, H = PANELS[panel]
    out = os.path.join(ROOT, "gifs" if panel == "m4" else "gifs-s3",
                       "mandala-zoom.gif")
    print(f"[{panel}] {W}x{H} -> {out}")

    # ---- structural invariants, checked BEFORE spending time rendering ----
    # These are the exact conditions the first version violated. Checking them
    # algebraically fails in milliseconds instead of after a full render, and
    # states the rule rather than just detecting its symptom.
    assert SHIFT % 2 == 0, (
        f"SHIFT={SHIFT} is odd: ring k lands on opposite spin parity at the "
        f"wrap, so the loop cannot be seamless")
    assert SHIFT % len(STYLES) == 0, (
        f"len(STYLES)={len(STYLES)} does not divide SHIFT={SHIFT}: ring k "
        f"would land on a different motif at the wrap")
    assert float(TURNS).is_integer(), (
        "TURNS must be a whole number of symmetry steps or rings do not "
        "return to their starting orientation")
    # Rings must not overlap their neighbours, or counter-rotating bands smear
    # together and the whole effect is lost. Ceiling derived in the THICK_F
    # comment above.
    f_max = (Q - 1.0) / (Q + 1.0)
    assert THICK_F < f_max, (
        f"THICK_F={THICK_F} >= ceiling {f_max:.4f} for Q={Q}: adjacent rings "
        f"overlap and the counter-rotation cannot read")
    # The invariant itself, tested rather than restated: ring k must be
    # indistinguishable from ring k+SHIFT in EVERY property. This is what
    # catches a new periodic feature (like the old 6-ring colour accent) whose
    # period does not divide SHIFT.
    for k in range(-12, 13):
        assert ring_style(k) == ring_style(k + SHIFT), (
            f"ring {k} and ring {k+SHIFT} differ ({ring_style(k)} vs "
            f"{ring_style(k+SHIFT)}): every periodic ring property must have "
            f"a period DIVIDING SHIFT={SHIFT}")
        assert (-1) ** k == (-1) ** (k + SHIFT), "spin parity breaks at the wrap"

    frames = [render_frame(i / FRAMES) for i in range(FRAMES)]

    # ---- assertions: the things that were actually at risk here ----

    # 1. Never black. A zoom that dims to nothing between rings would strobe.
    lumas = []
    for f in frames:
        p = f.load()
        lumas.append(sum(
            (p[x, y][0] * 299 + p[x, y][1] * 587 + p[x, y][2] * 114) // 1000
            for y in range(H) for x in range(W)) / float(W * H))
    assert min(lumas) > 8, f"frame goes near-black: min mean luma {min(lumas):.1f}"
    # verify.py fails on a flicker range >= 40; keep well inside it
    assert max(lumas) - min(lumas) < 30, (
        f"strobing: luma range {max(lumas) - min(lumas):.1f}")

    # 2. THE LOOP MUST BE SEAMLESS. This is the whole premise of the piece:
    #    a 2x zoom over one loop should land exactly on the start state.
    #    Compare the seam (last->first) against the mean of ordinary steps;
    #    a real break shows up as a seam far above that mean.
    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W)
                   if max(abs(pa[x, y][c] - pb[x, y][c]) for c in range(3)) > 40)

    steps = [step(frames[i], frames[i + 1]) for i in range(FRAMES - 1)]
    seam = step(frames[-1], frames[0])
    mean_step = sum(steps) / len(steps)
    assert seam < mean_step * 2.2, (
        f"loop seams: seam {seam}px vs mean step {mean_step:.1f}px")

    # 3. It must actually ANIMATE -- and by more than a shimmer.
    assert mean_step > 30, f"barely animates: mean step {mean_step:.1f}px"

    # 4. COUNTER-ROTATION MUST BE REAL, and adjacent rings must go OPPOSITE
    #    ways. This is the headline feature, so measure it on the rendered
    #    pixels rather than trusting the sign in the formula.
    #
    #    Two things make the naive version of this check useless, and both bit
    #    here:
    #      a) The zoom moves rings radially, so sampling a FIXED radius drifts
    #         across ring boundaries mid-loop and returns noise. Sample each
    #         ring at ITS OWN radius, which is known analytically.
    #      b) The motif repeats every 360/SYMMETRY degrees, so a measured
    #         shift is only defined MODULO ONE LOBE. Sampling an eighth of a
    #         loop apart meant 22.5 deg of true travel inside a 30 deg lobe --
    #         indistinguishable from -7.5 deg, and the matcher duly returned
    #         negative shifts for rings that were rotating positively. The gap
    #         must be short enough that true travel stays under half a lobe.
    LOBE = 360.0 / SYMMETRY

    #      c) The measurement must be taken on the SUPERSAMPLED buffer. See
    #         render_frame's docstring: on the 64x32 grid a ring at r=4 has
    #         ~2.5 samples per lobe and can report the wrong sign outright.
    NB = 720                       # profile bins; 0.5 deg resolution

    def angular_profile(img, radius, nbins=NB):
        p = img.load()
        iw, ih = img.size
        prof = []
        for b in range(nbins):
            a = 2 * math.pi * b / nbins
            x = iw / 2.0 + radius * math.cos(a)
            y = ih / 2.0 + radius * math.sin(a)
            xi, yi = int(x), int(y)
            if 0 <= xi < iw and 0 <= yi < ih:
                c = p[xi, yi]
                prof.append((c[0] * 299 + c[1] * 587 + c[2] * 114) / 1000.0)
            else:
                prof.append(0.0)
        return prof

    def best_shift_deg(p0, p1, span_deg):
        """Signed shift in DEGREES that best aligns p1 onto p0."""
        n = len(p0)
        span = int(span_deg * n / 360.0)
        best, bs = None, 0
        for s in range(-span, span + 1):
            d = sum(abs(p0[i] - p1[(i + s) % n]) for i in range(n))
            if best is None or d < best:
                best, bs = d, s
        return bs * 360.0 / n

    def ring_radius(k, t):
        return R0 * (Q ** k) * (Q ** (SHIFT * t))

    # Largest frame gap whose true travel stays under ~0.4 of a lobe, so the
    # sign of the measured shift is never ambiguous.
    per_frame = LOBE * TURNS / FRAMES
    e = max(1, int(0.4 * LOBE / per_frame))
    t1 = e / float(FRAMES)
    exp_mag = per_frame * e

    ss0 = render_frame(0.0, supersampled=True)
    ss1 = render_frame(t1, supersampled=True)
    # Bound by the panel HALF-WIDTH, not half-height: with Q=2 the rings sit at
    # 2, 4, 8, 16 px and the 32px height alone would admit only two of them,
    # too few to demonstrate alternation. A ring beyond the half-height is
    # still fully sampled along the horizontal, and angular_profile already
    # returns 0 for points off-canvas.
    limit = W * SS / 2.0 - 2 * SS

    # CALIBRATED SIGN CONVENTION: motif_radius is evaluated at (theta + ang),
    # so a POSITIVE applied angle moves features to LOWER theta and the
    # measured profile shift is NEGATIVE. Verified directly by rendering one
    # isolated ring at +10 and -10 degrees: the instrument returned -10 and
    # +10. Hence expected_measured = -applied.
    drifts = []
    for k in range(0, 7):
        r0, r1 = ring_radius(k, 0.0) * SS, ring_radius(k, t1) * SS
        if r1 > limit or r0 < 3.0 * SS:
            continue
        s = best_shift_deg(angular_profile(ss0, r0),
                           angular_profile(ss1, r1), LOBE / 2.0)
        applied = ((-1) ** k) * exp_mag
        drifts.append((k, -applied, s))

    print(f"  counter-rotation over {e} frame(s), measured on the {SS}x buffer:")
    for k, expected, s in drifts:
        print(f"    ring k={k}: expected {expected:+6.2f} deg, "
              f"measured {s:+6.2f} deg")

    assert len(drifts) >= 3, (
        f"only {len(drifts)} rings resolvable; cannot prove counter-rotation")
    # Every ring must move in the direction the generator claims.
    wrong = [d for d in drifts if d[1] * d[2] <= 0]
    assert not wrong, (
        f"these rings spin the WRONG way (k, expected, measured): {wrong}")
    # ...and by close to the right amount.
    for k, expected, s in drifts:
        assert abs(s - expected) <= 3.0, (
            f"ring k={k} rotated {s:+.2f} deg, expected {expected:+.2f}")
    # Adjacent rings must genuinely oppose each other -- the headline feature.
    flips = sum(1 for i in range(len(drifts) - 1)
                if drifts[i][2] * drifts[i + 1][2] < 0)
    assert flips == len(drifts) - 1, (
        f"adjacent rings do not alternate: {[round(d[2], 2) for d in drifts]}")
    # And the motion must be big enough to actually see on the panel.
    assert exp_mag >= 6.0, (
        f"rotation too subtle to read: {exp_mag:.2f} deg per {e} frames")

    # 4b. THE RINGS MUST ACTUALLY READ AS SEPARATE RINGS.
    #     Concentric bands are the entire subject, and every contract check
    #     passes happily on a radially flat blur. Measure the radial luma
    #     profile and require real peak/trough structure outside the core.
    #     This is the check that caught the bloom swallowing two whole rings:
    #     r=4..9 measured a flat 40-65 with no alternation at all.
    def radial_profile(img):
        p = img.load()
        acc = {}
        for y in range(H):
            for x in range(W):
                rr_ = round(math.hypot(x + .5 - W / 2., y + .5 - H / 2.) * 2) / 2
                c = p[x, y]
                acc.setdefault(rr_, []).append(
                    (c[0] * 299 + c[1] * 587 + c[2] * 114) / 1000.0)
        return {k: sum(v) / len(v) for k, v in acc.items()}

    rp = radial_profile(frames[0])
    band = [rp[r] for r in sorted(rp) if 4.0 <= r <= 15.0]
    # count direction changes -- one per ring edge crossed
    turns_ = sum(1 for i in range(1, len(band) - 1)
                 if (band[i] - band[i - 1]) * (band[i + 1] - band[i]) < 0)
    contrast = (max(band) - min(band)) / max(1.0, max(band))
    print(f"  ring structure r=4..15: {turns_} direction changes, "
          f"contrast {contrast:.0%}")
    assert turns_ >= 5, (
        f"radial profile is flat ({turns_} direction changes): the rings are "
        f"blurring into each other instead of reading as separate bands")
    assert contrast >= 0.45, (
        f"ring contrast only {contrast:.0%}: no visible dark gaps between rings")

    # 4c. ALL THREE REFERENCE COLOURS MUST SURVIVE TO THE PANEL.
    #     The reference is red, blue and gold. An earlier version blended the
    #     crimson only halfway into the blue petals; the mixed colour came out
    #     (169,92,156) -- a purple whose blue channel still dominated -- and a
    #     census of the rendered frame found blue 820, gold 288, red 0. The
    #     accent existed in the code and nowhere on the panel.
    def family(c):
        r_, g_, b_ = c
        if r_ < 45 and g_ < 45 and b_ < 55:
            return "bg"
        if r_ > 200 and g_ > 195 and b_ > 195:
            return "white"
        if b_ > r_ and b_ > g_:
            return "blue"
        if r_ > 140 and g_ > 110 and b_ < 130:
            return "gold"
        if r_ > 110 and g_ < 105:
            return "red"
        return "other"

    census = {}
    for f in frames[::4]:
        q = f.load()
        for y in range(H):
            for x in range(W):
                fam = family(q[x, y])
                census[fam] = census.get(fam, 0) + 1
    print(f"  colour census: "
          f"{ {k: v for k, v in sorted(census.items(), key=lambda kv: -kv[1])} }")
    for want in ("blue", "gold", "red"):
        assert census.get(want, 0) >= 40, (
            f"colour '{want}' is effectively absent from the render "
            f"({census.get(want, 0)} px): the reference has all three")

    # 5. 12-fold symmetry must survive rasterisation. Rotating a frame by one
    #    full symmetry step (30 deg) must reproduce it closely; if the
    #    supersampling were too coarse this would fail and the ring would
    #    visibly wobble.
    f0 = frames[0]
    rot = f0.rotate(360.0 / SYMMETRY, resample=Image.BICUBIC, center=(W / 2.0, H / 2.0))
    pa, pb = f0.load(), rot.load()
    # only compare the annulus that is safely inside the panel on all sides
    # Annulus scaled to the panel: fixed 6..14 only suited 64x32.
    r_in, r_out = H * 0.19, H * 0.44
    pts = [(x, y) for y in range(H) for x in range(W)
           if r_in < math.hypot(x + .5 - W / 2., y + .5 - H / 2.) < r_out]
    diff = sum(1 for x, y in pts
               if max(abs(pa[x, y][c] - pb[x, y][c]) for c in range(3)) > 70)
    frac = diff / float(len(pts))
    assert frac < 0.34, f"12-fold symmetry broken: {frac:.0%} of annulus differs"
    print(f"  symmetry check: {frac:.1%} of annulus differs under a 30deg rotation")

    # ---- encode ----
    os.makedirs(os.path.dirname(out), exist_ok=True)
    pal = [f.quantize(colors=64, method=Image.MEDIANCUT) for f in frames]
    pal[0].save(out, save_all=True, append_images=pal[1:],
                duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)

    cols = set()
    for f in frames:
        cols |= {c for _, c in f.getcolors(65536)}
    print(f"  wrote {out}")
    print(f"  {FRAMES} frames @ {FPS}fps = {FRAMES/FPS:.1f}s, "
          f"{os.path.getsize(out)} B, {len(cols)} distinct colours pre-quantise")
    print(f"  mean luma {sum(lumas)/len(lumas):.1f}  "
          f"range {max(lumas)-min(lumas):.1f}  seam {seam} vs mean step {mean_step:.1f}")
    return out


def main():
    # BOTH resolutions, every time -- the picker offers each visual on either
    # panel, so a single-resolution visual is a card greyed out for no reason
    # the user can see.
    for panel in ("m4", "s3"):
        build(panel)
        print()


if __name__ == "__main__":
    main()
