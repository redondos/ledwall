#!/usr/bin/env python3
"""Bubble Rise -- soap bubbles drifting up from an unseen machine below the panel.

Brief: "bubbles floating in a black background, like as if they came from a
bubble machine on the bottom of the screen. bubble machine not depicted."

So the emitter is OFF-PANEL: bubbles must already be moving when they enter at
the bottom edge, and must leave cleanly off the top. Nothing is ever born or
killed inside the visible frame, which is also what makes the loop work.

WHAT MAKES A BUBBLE READ AS A BUBBLE
------------------------------------
A filled circle is a dot. A bubble is a THIN RING with a highlight. Measured on
this grid with a 4x supersampled coverage model, counting how many interior
pixels get contaminated by the anti-aliasing skirt:

    r=1.5 thick=0.6 -> 20 rim px, 0/1  interior lit   HOLLOW
    r=2.0 thick=0.6 -> 28 rim px, 0/4  interior lit   HOLLOW
    r=2.5 thick=0.6 -> 28 rim px, 0/9  interior lit   HOLLOW
    r=3.0 thick=0.6 -> 40 rim px, 4/16 interior lit   contaminated
    r=4.0 thick=0.6 -> 48 rim px, 0/32 interior lit   HOLLOW
    r=2.5 thick=0.8 -> 40 rim px, 4/9  interior lit   contaminated

Two rules fall out and both are enforced below:
  * RIM_THICK stays at 0.6. At 0.8 the skirt fills r=2.5 and the bubble
    becomes a blob.
  * radii are chosen from the hollow set. r=3.0 is avoided outright -- it is
    the one small radius that cannot be drawn hollow at this thickness.

THE LOOP
--------
Rising objects are the classic seam bug: an upward ramp snaps back at the wrap.
Every bubble travels an INTEGER number of wrap-distances per loop, so at t=1
each one is exactly where it started. Same rule for the sway: an integer number
of sine cycles per loop. (See the skill's "integer temporal frequencies".)

WRAP is taller than the panel so bubbles spend time fully off-screen rather
than popping into existence on the bottom row.

DARKNESS
--------
Same discipline as the sleep visuals: a hard CEILING applied as the LAST step
so additive overlap can never produce a hot pixel, and NO ambient wash at all.
The brief says black background, and a background gradient that looks black in
a thumbnail still turns on every LED (this cost two earlier visuals 48% and 37%
lit -- see the skill). Here the background is literally (0,0,0).

NATIVE 64x64 RATHER THAN A ROW-DOUBLE
-------------------------------------
This generator renders BOTH panels itself instead of deriving s3 with
make_s3.py. Bubbles are the one subject where the nearest-neighbour row-double
is not acceptable: it turns every circle into an ellipse. Measured on the
stretched asset, the big bubble's bounding box was 9 wide x 18 tall -- an
aspect of exactly 2.00, with every duplicated row plainly visible.

The stretched version passed every single contract check, including the
letterbox detector. Nothing in verify.py looks at whether a circle is round.

Run with no arguments to build both assets.
"""
import math

from PIL import Image

W = 64
FRAMES = 96
FPS = 16                      # 6.0 s loop

# Hard ceiling on every channel, applied last. Soap film is iridescent and
# bright-looking, so this sits a little above the sleep visuals' 44 but well
# under a full-brightness render.
CEILING = 96

RIM_THICK = 0.6               # measured: 0.8 fills the interior at r=2.5
SS = 3                        # supersampling for the rim's anti-aliasing

# Bubbles: (x_at_bottom, radius, speed_wraps_per_loop, sway_amp, sway_cycles,
#           sway_phase, hue_phase, brightness)
#
# radius is drawn from the HOLLOW set {1.5, 2.0, 2.5, 4.0} -- see the module
# docstring. r=3.0 is deliberately absent.
#
# speed is an integer number of wraps per loop. Bigger bubbles rise SLOWER
# (1 wrap) and small ones faster (2), which is both physically right for drag
# and gives the field parallax depth.
#
# sway_cycles is an integer so the horizontal drift closes too. Different
# values per bubble stop the field moving as one mass.
# PHASES ARE SOLVED, NOT CHOSEN.
#
# Hand-picked phases clump. The first table's spd=1 group had a largest phase
# gap of 0.43 where even spacing is 0.20 -- a 2.2x clump -- and the result was a
# band of 8-10 COMPLETELY EMPTY ROWS sweeping up the panel across frames 33-42.
# Row occupancy was uniform (77-91 of 96 frames per row), so nothing that looks
# at rows in aggregate can see it; it is a transient hole that only a per-frame
# dead-band measurement finds.
#
# Within each speed group the EFFECTIVE phase `(phase * spd) mod 1` is what
# determines vertical position, so that is what must be evenly spread. These
# values are generated as `eff = (j + 0.5)/n`, then inverted through
# `phase = (eff + k)/spd` with `k = j mod spd` so bubbles sharing a speed still
# get distinct raw phases (and therefore distinct sway timing). Both groups now
# measure a 1.00x gap ratio. There is an assert for this below.
BUBBLES = [
    # x     r    spd  amp  cyc  phase  hue   bright
    ( 7.0, 2.0,  2,  3.0,  2,  0.036, 0.05, 0.85),
    (14.0, 1.5,  2,  2.2,  3,  0.607, 0.55, 0.70),
    (21.0, 4.0,  1,  4.0,  1,  0.100, 0.30, 1.00),
    (28.0, 2.5,  1,  2.6,  2,  0.300, 0.80, 0.90),
    (35.0, 1.5,  2,  3.4,  2,  0.179, 0.15, 0.65),
    (42.0, 2.0,  2,  2.0,  3,  0.750, 0.65, 0.80),
    (49.0, 4.0,  1,  3.2,  1,  0.500, 0.40, 0.92),
    (56.0, 1.5,  2,  2.4,  3,  0.321, 0.92, 0.68),
    (61.0, 2.0,  1,  2.8,  2,  0.700, 0.22, 0.78),
    ( 3.0, 1.5,  2,  1.8,  2,  0.893, 0.72, 0.62),
    (31.0, 2.0,  2,  3.6,  1,  0.464, 0.48, 0.82),
    (45.0, 1.5,  1,  2.0,  3,  0.900, 0.08, 0.64),
]

# Bubbles enter from below the panel and leave above it, so the emitter stays
# off-screen as the brief requires. The travel distance is taller than the
# panel by a full bubble diameter at each end.
def wrap_for(H):
    """Travel distance per loop, taller than the panel at BOTH ends.

    Derived from H rather than fixed, so the 64x64 render gives bubbles the
    same off-screen margin proportionally and nothing is born mid-panel.
    """
    return H + 16.0


Y0 = -8.0                     # start this far BELOW the bottom edge


def clamp(v, lo=0, hi=255):
    return lo if v < lo else hi if v > hi else int(v)


def soap(hue, v):
    """Iridescent soap-film colour. hue in [0,1), v is brightness 0..1.

    Real soap films shift through cyan/magenta/gold as the film thins, so the
    palette is a wide hue sweep rather than one tint. Kept desaturated toward
    white at the highlight end, which is what sells "transparent film" rather
    than "coloured marble".
    """
    a = 2.0 * math.pi * hue
    r = 0.62 + 0.38 * math.sin(a)
    g = 0.62 + 0.38 * math.sin(a + 2.0944)
    b = 0.62 + 0.38 * math.sin(a + 4.1888)
    return (r * v, g * v, b * v)


def render_frame(t, H=32):
    """One frame at loop phase t in [0,1). Returns a PIL RGB image.

    H is the panel height: 32 for m4, 64 for s3. Bubble RADII are deliberately
    NOT scaled with H -- a bubble is a physical object and should look the same
    size on both boards; the taller panel simply shows more of the column of
    rising bubbles, which is the honest interpretation of more pixels.

    Drawn at SS x supersampling then box-downsampled, which is what gives the
    rims their anti-aliased edge. Everything accumulates into a float buffer so
    overlapping bubbles add like transparent film rather than one overwriting
    the other.
    """
    SW, SH = W * SS, H * SS
    WRAP = wrap_for(H)
    acc = [[0.0, 0.0, 0.0] for _ in range(SW * SH)]

    for bx, r, spd, amp, cyc, phase, hue, bright in BUBBLES:
        # Position. The integer `spd` is what closes the loop.
        y = Y0 + ((t * spd + phase) % 1.0) * WRAP
        cy = H - y                       # rising: larger y -> higher on panel
        cx = bx + amp * math.sin(2.0 * math.pi * (cyc * t + phase))

        # Skip bubbles entirely off-panel -- pure speed, no visual effect.
        if cy < -r - 2 or cy > H + r + 2:
            continue

        # Slight size wobble, as real bubbles deform while they rise. Integer
        # cycles again so it returns to its starting shape.
        wob = 1.0 + 0.06 * math.sin(2.0 * math.pi * (2 * t + phase))
        rr = r * wob

        scx, scy = (cx + 0.5) * SS, (cy + 0.5) * SS
        srr, sth = rr * SS, RIM_THICK * SS

        y0 = max(0, int(scy - srr - sth - 2))
        y1 = min(SH - 1, int(scy + srr + sth + 2))
        x0 = max(0, int(scx - srr - sth - 2))
        x1 = min(SW - 1, int(scx + srr + sth + 2))

        for sy in range(y0, y1 + 1):
            dy = sy + 0.5 - scy
            for sx in range(x0, x1 + 1):
                dx = sx + 0.5 - scx
                d = math.hypot(dx, dy)
                off = abs(d - srr)
                if off >= sth:
                    continue
                # Soft falloff across the rim -> anti-aliased edge.
                a = 1.0 - (off / sth) ** 2

                # The rim is not uniformly bright. A real bubble catches light
                # on one side and shows a thin bright highlight; the opposite
                # limb is much dimmer. Without this the ring reads as a drawn
                # circle rather than a sphere.
                ang = math.atan2(dy, dx)
                lit = 0.35 + 0.65 * (0.5 + 0.5 * math.cos(ang + 2.2))

                v = bright * a * lit
                cr, cg, cb = soap(hue + 0.12 * lit, v)
                i = sy * SW + sx
                acc[i][0] += cr
                acc[i][1] += cg
                acc[i][2] += cb

        # Specular highlight: a small bright dot on the upper-left of the film.
        # This is the single strongest "bubble" cue and costs about 4 pixels.
        hx = scx - srr * 0.55
        hy = scy - srr * 0.55
        hr = max(0.9, srr * 0.20)
        hy0, hy1 = max(0, int(hy - hr - 1)), min(SH - 1, int(hy + hr + 1))
        hx0, hx1 = max(0, int(hx - hr - 1)), min(SW - 1, int(hx + hr + 1))
        for sy in range(hy0, hy1 + 1):
            for sx in range(hx0, hx1 + 1):
                d = math.hypot(sx + 0.5 - hx, sy + 0.5 - hy)
                if d >= hr:
                    continue
                a = (1.0 - (d / hr) ** 2) * bright * 0.95
                i = sy * SW + sx
                acc[i][0] += a
                acc[i][1] += a
                acc[i][2] += a

    # Box-downsample the supersampled buffer, then apply the ceiling LAST so
    # no amount of additive overlap can produce a hot pixel.
    img = Image.new("RGB", (W, H), (0, 0, 0))
    px = img.load()
    inv = 1.0 / (SS * SS)
    for y in range(H):
        for x in range(W):
            r = g = b = 0.0
            for sy in range(y * SS, y * SS + SS):
                row = sy * SW
                for sx in range(x * SS, x * SS + SS):
                    c = acc[row + sx]
                    r += c[0]
                    g += c[1]
                    b += c[2]
            # Clamp at CEILING, not at 255. The accumulator is additive, so
            # wherever two rims cross (or a rim meets a highlight) the coverage
            # exceeds 1.0 and `acc * CEILING` overshoots. One pixel at frame 51
            # reached 132 against a ceiling of 96 -- a single pixel in the whole
            # loop, which an every-8th-frame sample missed completely.
            px[x, y] = (clamp(r * inv * CEILING, 0, CEILING),
                        clamp(g * inv * CEILING, 0, CEILING),
                        clamp(b * inv * CEILING, 0, CEILING))
    return img


def build(H, out):
    """Render, verify and write one panel's asset. H is 32 (m4) or 64 (s3).

    Every assert runs against BOTH renders. The s3 asset is not a derivative
    here, so it gets the same scrutiny rather than inheriting confidence from
    the m4 one.
    """
    WRAP = wrap_for(H)

    # ---- structural invariants, checked BEFORE spending time rendering ----
    for bx, r, spd, amp, cyc, phase, hue, bright in BUBBLES:
        assert float(spd).is_integer() and spd >= 1, \
            "rise speed must be a whole number of wraps per loop or the loop seams"
        assert float(cyc).is_integer() and cyc >= 1, \
            "sway must be a whole number of cycles per loop or the loop seams"
        assert r != 3.0, \
            "r=3.0 cannot be drawn hollow at RIM_THICK=0.6 -- it reads as a disc"
    assert RIM_THICK <= 0.6, \
        "a thicker rim fills the bubble's interior; measured at r=2.5"

    frames = [render_frame(i / FRAMES, H) for i in range(FRAMES)]

    lum = lambda c: (c[0] * 299 + c[1] * 587 + c[2] * 114) / 1000.0

    # ---- 1. THE BACKGROUND MUST BE ACTUALLY BLACK ------------------------
    # The brief says black background. Two earlier visuals shipped a "black"
    # background that was really a luma-3 wash and lit 48% / 37% of the panel.
    # Here there is no wash at all, so assert the panel is mostly dead.
    fracs = []
    for f in frames:
        p = f.load()
        lit = sum(1 for y in range(H) for x in range(W) if lum(p[x, y]) >= 3)
        fracs.append(lit / float(W * H))
    assert max(fracs) < 0.20, \
        f"{max(fracs):.0%} of pixels lit -- the field is too crowded for a black background"

    # ---- 2. PEAK BRIGHTNESS MUST RESPECT THE CEILING ---------------------
    peak = 0
    for f in frames:
        p = f.load()
        for y in range(H):
            for x in range(W):
                peak = max(peak, max(p[x, y]))
    assert peak <= CEILING, f"peak channel {peak} exceeds the ceiling {CEILING}"

    # ---- 3. BUBBLES MUST BE HOLLOW ---------------------------------------
    # This is the whole point and every other check is blind to it. For each
    # bubble fully on-panel, compare the mean luma of its rim annulus against
    # the mean luma of its interior disc. A filled blob scores ~1.0; a real
    # bubble scores far higher.
    # TWO THINGS THIS MEASUREMENT MUST GET RIGHT, both learned the hard way --
    # the first version of this assert reported a ratio of 0.64 (interior
    # BRIGHTER than rim) on art that was in fact perfectly hollow:
    #
    #  (a) Only bubbles with a real interior can be measured. At r=2.0 the
    #      interior band `d < r-1.2` is a 0.8 px disc holding just TWO pixels,
    #      and both sit under the specular highlight -- so the "interior" being
    #      measured WAS the highlight. Every bad sample had n_inner of 2 or 3.
    #      Require at least 8 interior pixels, which means r >= 4 in practice.
    #  (b) The highlight must be excluded. It is deliberately drawn inside the
    #      rim at 0.55r on the upper-left, so it is legitimately bright and
    #      legitimately interior; counting it as "fill" penalises the exact
    #      feature that makes a bubble read as a sphere.
    ratios = []
    for i, f in enumerate(frames):
        t = i / FRAMES
        p = f.load()
        for bx, r, spd, amp, cyc, phase, hue, bright in BUBBLES:
            y = Y0 + ((t * spd + phase) % 1.0) * WRAP
            cy = H - y
            cx = bx + amp * math.sin(2.0 * math.pi * (cyc * t + phase))
            if not (r + 2 < cy < H - r - 2 and r + 2 < cx < W - r - 2):
                continue
            hx, hy = cx - r * 0.55, cy - r * 0.55
            rim, inner = [], []
            for yy in range(int(cy - r - 2), int(cy + r + 3)):
                for xx in range(int(cx - r - 2), int(cx + r + 3)):
                    if not (0 <= xx < W and 0 <= yy < H):
                        continue
                    d = math.hypot(xx + 0.5 - cx, yy + 0.5 - cy)
                    if abs(d - r) <= 1.0:
                        rim.append(lum(p[xx, yy]))
                    elif d < r - 1.2:
                        # skip the specular highlight -- see (b) above
                        if math.hypot(xx + 0.5 - hx, yy + 0.5 - hy) <= max(1.4, r * 0.35):
                            continue
                        inner.append(lum(p[xx, yy]))
            if rim and len(inner) >= 8 and sum(rim) > 0:
                ratios.append((sum(rim) / len(rim)) / max(0.35, sum(inner) / len(inner)))
    # Guard against the assert passing vacuously: if the interior filter is
    # ever tightened past the point where anything qualifies, `ratios` shrinks
    # to a handful of lucky samples and the check silently stops testing.
    assert len(ratios) >= 40, (
        f"only {len(ratios)} hollowness samples -- not enough bubbles are large "
        "enough and on-panel long enough for this check to mean anything")
    worst = min(ratios)
    assert worst > 2.0, (
        f"bubbles are not hollow -- worst rim/interior luma ratio {worst:.2f}; "
        "they will read as dots")

    # ---- 4. THE EMITTER MUST STAY OFF-PANEL ------------------------------
    # Nothing may be born or die inside the frame: a bubble appearing from
    # nothing mid-panel would look like a glitch, and would also imply the
    # machine is visible, which the brief forbids.
    for bx, r, spd, amp, cyc, phase, hue, bright in BUBBLES:
        assert Y0 + r < 0, "a bubble starts inside the panel instead of below it"
        assert Y0 + WRAP - r > H, "a bubble wraps before it has left the top"

    # ---- 5. THE FIELD MUST NOT MOVE AS ONE MASS --------------------------
    # If every bubble shares a speed the panel reads as a scrolling texture
    # rather than independent objects. Require at least two distinct speeds and
    # a spread of sway rates.
    assert len({b[2] for b in BUBBLES}) >= 2, "all bubbles rise at the same speed"
    assert len({b[4] for b in BUBBLES}) >= 2, "all bubbles sway at the same rate"

    # ---- 5b. NO LARGE DEAD BAND MAY SWEEP THE PANEL ----------------------
    # Even phase spacing is a property of the TABLE, so check it there; but the
    # symptom is visual, so also measure it in the rendered pixels.
    #
    # The bug this guards: hand-picked phases clumped the spd=1 group (largest
    # gap 0.43 vs 0.20 even) and produced 8-10 consecutive EMPTY ROWS drifting
    # up the panel over frames 33-42. Per-ROW occupancy across the loop was
    # uniform (77-91 of 96), so an aggregate row check sees nothing at all --
    # the hole is transient and only a PER-FRAME measurement finds it.
    for spd in {b[2] for b in BUBBLES}:
        eff = sorted((b[5] * spd) % 1.0 for b in BUBBLES if b[2] == spd)
        gaps = [(eff[i + 1] - eff[i]) for i in range(len(eff) - 1)]
        gaps.append(1.0 + eff[0] - eff[-1])
        assert max(gaps) * len(eff) <= 1.35, (
            f"speed group {spd} is clumped: largest phase gap {max(gaps):.2f} "
            f"vs {1/len(eff):.2f} even ({max(gaps)*len(eff):.2f}x)")

    worst_band = 0
    for f in frames:
        p = f.load()
        cur = 0
        for y in range(H):
            if any(lum(p[x, y]) >= 3 for x in range(W)):
                cur = 0
            else:
                cur += 1
                worst_band = max(worst_band, cur)
    assert worst_band <= 7, (
        f"a band of {worst_band} empty rows sweeps the panel -- bubbles are "
        "clumping instead of arriving steadily")

    # ---- 6. THE LOOP MUST CLOSE ------------------------------------------
    def step(a, b):
        pa, pb = a.load(), b.load()
        return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])

    steps = sorted(step(frames[i], frames[i + 1]) for i in range(len(frames) - 1))
    p90 = steps[int(0.9 * len(steps))]
    wrap = step(frames[-1], frames[0])
    assert wrap <= 1.6 * max(1, p90), f"loop seam: wrap {wrap} vs p90 step {p90}"
    # ...and must not be zero, or verify.py calls it a still image.
    assert wrap > 30, f"only {wrap} px differ across the wrap; reads as static"

    # ---- 7. BUBBLES MUST BE ROUND ----------------------------------------
    # The reason this generator renders both panels natively instead of using
    # make_s3.py's row-double. A stretched 64x64 asset measured an aspect of
    # exactly 2.00 on the big bubble -- visibly oval -- while passing every
    # single check in verify.py, including the letterbox detector. Nothing in
    # the shared contract looks at whether a circle is circular.
    aspects = []
    for i, f in enumerate(frames):
        t = i / FRAMES
        p = f.load()
        for bx, r, spd, amp, cyc, phase, hue, bright in BUBBLES:
            if r < 4.0:
                continue                  # too small to measure an aspect reliably
            y = Y0 + ((t * spd + phase) % 1.0) * WRAP
            cy = H - y
            cx = bx + amp * math.sin(2.0 * math.pi * (cyc * t + phase))
            if not (r + 3 < cy < H - r - 3 and r + 3 < cx < W - r - 3):
                continue
            xs, ys = [], []
            for yy in range(int(cy - r - 2), int(cy + r + 3)):
                for xx in range(int(cx - r - 2), int(cx + r + 3)):
                    if 0 <= xx < W and 0 <= yy < H and lum(p[xx, yy]) >= 3:
                        xs.append(xx)
                        ys.append(yy)
            if len(xs) > 8:
                bw = max(xs) - min(xs) + 1
                bh = max(ys) - min(ys) + 1
                aspects.append(bh / float(bw))
    assert aspects, "no bubble was large enough and isolated enough to measure roundness"
    assert 0.75 <= min(aspects) and max(aspects) <= 1.35, (
        f"bubbles are not round: aspect range {min(aspects):.2f}..{max(aspects):.2f} "
        "(1.00 is circular, 2.00 is a row-doubled ellipse)")

    frames[0].save(out, save_all=True, append_images=frames[1:],
                   duration=int(1000 / FPS), loop=0, optimize=True, disposal=1)

    means = [sum(lum(f.load()[x, y]) for y in range(H) for x in range(W)) / (W * H)
             for f in frames]
    import os
    print(f"wrote {out}  ({W}x{H})")
    print(f"  {FRAMES} frames @ {FPS}fps = {FRAMES/FPS:.1f}s, {os.path.getsize(out)} B")
    print(f"  peak {peak}/255 (ceiling {CEILING}), most-lit {max(fracs):.0%}")
    print(f"  hollowness: worst rim/interior ratio {worst:.2f} over {len(ratios)} samples")
    print(f"  roundness: aspect {min(aspects):.2f}..{max(aspects):.2f} "
          f"over {len(aspects)} samples (1.00 = circular)")
    print(f"  mean luma {sum(means)/len(means):.2f}, flicker range {max(means)-min(means):.2f}")
    print(f"  worst empty band {worst_band} rows")
    print(f"  loop seam {wrap} vs p90 step {p90}")


def main():
    # Both resolutions, rendered NATIVELY. See the module docstring: a
    # row-doubled bubble is an ellipse, and no contract check catches it.
    build(32, "/opt/data/led-patterns/gifs/bubble-rise.gif")
    print()
    build(64, "/opt/data/led-patterns/gifs-s3/bubble-rise.gif")


if __name__ == "__main__":
    main()
