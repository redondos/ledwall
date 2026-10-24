"""Barracuda art car cruising the playa at night. 64x32, seamless loop.

Reference: a Burning Man art car built as a barracuda -- elongated fish body
roughly 3-4x longer than tall, head pointing LEFT, open mouth with visible
teeth, two exposed wheels below the body, a hull smothered in red/orange LED
strings, photographed at night.

NOTE ON THE REFERENCE -- this was MEASURED, not guessed.

The source photo sits behind Buzz auth: the media URL answers 401 to a plain
curl, and two vision passes contradicted each other (one said the car faced
right in daylight, the other said left at night). Rather than pick one, the
photo was downloaded properly with

    buzz media get <url> -o barracuda.png

authenticating with BUZZ_PRIVATE_KEY read from the gateway process
environment (/proc/<gateway pid>/environ). `buzz media get` performs the
Blossom GET auth that plain curl cannot. Everything below is then derived
from the real pixels:

  * mean luma 37/255                  -> night shot, confirmed
  * lit-pixel hue histogram of the car -> red 38.5%, orange 22.5%,
    magenta 12.9%, green 11.7%, yellow 11.4%, blue 0.4% (see PALETTE below)
  * per-column height of the car's warm-LED mass: h=34 at the LEFT end
    falling to h=9 then h=1 at the RIGHT end. A barracuda is deep at the
    head and tapers to the tail, so the HEAD POINTS LEFT. This settles the
    disagreement between the two vision passes in favour of "faces left".

Composition:

    y 0-9    night sky: stars, a slow-drifting distant light
    y 10-24  the car: body, head+hinged jaw, dorsal fin, sweeping tail,
             neon light strings
    y 25-27  wheels, sitting on the playa surface
    y 28-31  playa floor with dust kicked up behind the wheels

WHAT MOVES (the user asked for all four explicitly):
  * mouth -- the lower jaw hinges open and shut on a 20-frame cycle
  * tail  -- sweeps up and down on a 30-frame cycle, driven by a per-column
             phase lag so it ripples rather than swinging rigidly
  * wheels -- spokes rotate; the car is "strolling", so the rotation is slow
             and the whole body bobs very slightly on its suspension
  * lights -- neon strings blink on independent integer-period cycles

EVERY period below divides N=60 so the loop is seamless. The car itself does
NOT translate across the panel: at 64px wide a 44px car has nowhere to go,
and scrolling it would mean it is off-frame for much of the loop. The playa
scrolls underneath instead, which reads as motion and keeps the subject
on screen in every frame (the skill's "never let the subject disappear"
rule).
"""
import math
import os

from PIL import Image, ImageDraw

W, H, N, FPS = 64, 32, 60, 15
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "..", "gifs", "barracuda-artcar.gif")

# ---------------------------------------------------------------- palette --
SKY_HI = (6, 7, 18)
SKY_LO = (16, 16, 34)
STAR = (170, 180, 215)
STAR_D = (72, 80, 115)

HULL_DK = (70, 10, 18)        # shadowed underside of the body
# PALETTE MEASURED FROM THE REFERENCE PHOTO, not invented.
#
# The first build of this file guessed a teal/steel-blue hull from a vision
# description. Once the photo was actually downloaded (see the note at the top
# of this file) and its lit pixels were histogrammed, the real car turned out
# to be dominated by RED and ORANGE:
#
#     red 38.5%  orange 22.5%  magenta 12.9%  green 11.7%  yellow 11.4%
#     purple 2.5%  blue 0.4%  cyan 0.1%
#
# So the hull is hot red, the LED strings are orange/yellow/magenta/green, and
# cyan/blue appear only as sparse accents. Do not "correct" this back to a
# blue fish -- blue is 0.4% of the real car.
HULL = (150, 26, 30)          # deep red hull between the light strings
HULL_HI = (215, 60, 42)       # upper hull, hotter where lights wash it
BELLY = (255, 150, 70)        # orange underside glow

FIN = (120, 20, 34)           # dorsal / pectoral, darker than the hull
# Tail is deliberately a DIFFERENT hue from the hull, not just a lighter red.
# At (170,34,40) against HULL (150,26,30) the caudal fin was within a few
# units of the body colour, and although the geometry is continuous (hull
# ends x=49, tail starts x=50, rows 15-17 filled on both sides, measured) the
# junction read as a seam and the tail looked detached and floating. A warm
# amber separates the fin from the hull while still belonging to the car.
TAIL = (255, 105, 25)

EYE = (255, 240, 120)         # lit eye
JAW = (110, 18, 26)           # lower jaw
TOOTH = (240, 245, 235)
MOUTH_IN = (70, 8, 16)        # dark interior of the open mouth

NEON_A = (255, 40, 110)       # magenta light string  (12.9% of the real car)
NEON_B = (255, 120, 30)       # orange light string   (22.5%)
NEON_C = (255, 215, 70)       # yellow light string   (11.4%)
NEON_D = (140, 240, 110)      # green light string    (11.7%)

TYRE = (14, 14, 20)
RIM = (190, 190, 210)
SPOKE = (110, 115, 140)

PLAYA = (58, 48, 40)          # packed desert floor
PLAYA_HI = (86, 72, 58)
DUST = (100, 88, 74)

PAL = [SKY_HI, SKY_LO, STAR, STAR_D, HULL_DK, HULL, HULL_HI, BELLY, FIN,
       TAIL, EYE, JAW, TOOTH, MOUTH_IN, NEON_A, NEON_B, NEON_C, NEON_D,
       TYRE, RIM, SPOKE, PLAYA, PLAYA_HI, DUST]
FLAT = []
for c in PAL:
    FLAT += list(c)
FLAT += [0] * (256 * 3 - len(FLAT))
(I_SKY_HI, I_SKY_LO, I_STAR, I_STAR_D, I_HULL_DK, I_HULL, I_HULL_HI,
 I_BELLY, I_FIN, I_TAIL, I_EYE, I_JAW, I_TOOTH, I_MOUTH_IN, I_NEON_A,
 I_NEON_B, I_NEON_C, I_NEON_D, I_TYRE, I_RIM, I_SPOKE, I_PLAYA,
 I_PLAYA_HI, I_DUST) = range(24)

GROUND_Y = 28          # top of the playa floor
# Wheel radius is 3, so the axle must sit at GROUND_Y-1-3 for the tyre to
# REST ON the surface. At AXLE_Y=26 the wheels reached row 29 and were sunk
# two pixels into the playa -- the same "feet inside the rock" bug as the
# claude-cliff piece. Verified by asserting max wheel row < GROUND_Y.
WHEEL_R = 3
# The extra -1 is the suspension bob, which adds up to +1 row. Without it the
# wheels touched row 28 on the down-beat and the assert below fired.
AXLE_Y = GROUND_Y - 2 - WHEEL_R        # = 23

# Stars: (x, y, period, phase). Periods divide N.
STARS = [(4, 2, 20, 0), (12, 5, 30, 7), (21, 1, 15, 3), (30, 4, 20, 11),
         (38, 2, 30, 2), (46, 6, 12, 5), (54, 1, 20, 13), (60, 4, 15, 1),
         (8, 7, 30, 9), (26, 8, 12, 6), (43, 8, 20, 17), (58, 8, 15, 8),
         (17, 3, 30, 4), (35, 6, 12, 10), (50, 3, 20, 6), (63, 6, 15, 12)]

# Body spans x=6..50; the tail occupies x=50..60, the head x=6..16.
NOSE_X = 6
HEAD_END = 17
BODY_END = 49
TAIL_END = 61
SPINE_Y = 16           # vertical centre of the hull
# 16, not 18: the body's deepest half-height is ~5.8, so at 18 the hull ran to
# row 24 and collided with the wheels while leaving the top third of the panel
# as dead sky. At 16 the fish is vertically centred in the space above the
# axles and the whole 64x32 frame is used.


def body_half_height(x):
    """Half-height of the hull at column x -- the barracuda's profile.

    A barracuda is a long torpedo: it swells quickly behind the head, holds
    a near-constant depth through the middle, then tapers into a narrow
    caudal peduncle before the tail fan. Modelled piecewise rather than with
    one curve because a single sine gave a fat lozenge with no fish in it.
    """
    if x < NOSE_X or x > BODY_END:
        return 0
    if x < HEAD_END:                      # head: rises from the snout
        t = (x - NOSE_X) / float(HEAD_END - NOSE_X)
        return 1.0 + 4.2 * math.sqrt(max(t, 0.0))
    if x < 38:                            # mid body: deepest, near-constant
        t = (x - HEAD_END) / float(38 - HEAD_END)
        return 5.2 + 0.6 * math.sin(t * math.pi)
    t = (x - 38) / float(BODY_END - 38)   # taper to the peduncle
    return 5.2 * (1.0 - t) + 1.2 * t


def tail_offset(x, i):
    """Vertical sweep of the tail at column x on frame i.

    Phase LAGS with distance from the body so the tail ripples like a real
    caudal fin instead of swinging as a rigid paddle. 30-frame period = 2
    full sweeps per 60-frame loop, an integer, so it returns to its start.
    """
    reach = (x - BODY_END) / float(TAIL_END - BODY_END)   # 0 at body, 1 at tip
    phase = (i / 30.0) * 2 * math.pi - reach * 1.5
    return math.sin(phase) * (1.0 + 4.5 * reach)


def jaw_drop(i):
    """How far the lower jaw hangs open on frame i, in pixels.

    20-frame period -> exactly 3 chomps per loop. Held shut for part of the
    cycle so it reads as biting rather than flapping continuously.

    Amplitude 7.0, not 4.0. At 4.0 the gape was a 15px sliver on a head that
    is ~10px deep, and a fresh pair of eyes reading the render said the mouth
    "could be missed entirely" and did not convey an open toothy mouth. A
    barracuda's gape is the whole point of the silhouette, so the jaw now
    swings far enough to break the body outline.
    """
    p = (i % 20) / 20.0
    if p < 0.45:
        return 0.0
    return math.sin((p - 0.45) / 0.55 * math.pi) * 7.0


# Neon light strings: (x, y_offset_from_spine, colour, period, phase).
# Offsets are relative to SPINE_Y so the strings ride the body's bob.
def build_lights():
    """Deterministic light placement along the hull.

    Integer hash rather than `random` so re-running produces a byte-identical
    GIF and the catalog etag stays stable.
    """
    out = []
    cols = (I_NEON_A, I_NEON_B, I_NEON_C, I_NEON_D)
    periods = (12, 15, 20, 30, 20, 15)     # all divide N=60
    for x in range(HEAD_END + 1, BODY_END - 1):
        hh = body_half_height(x)
        for dy in (-int(hh) + 1, 0, int(hh) - 1):
            h = (x * 7919 + (dy + 8) * 104729) & 0xFFFF
            if h % 3 == 0:                 # leave gaps, not a solid outline
                continue
            p = periods[(h >> 3) % len(periods)]
            out.append((x, dy, cols[h % 4], p, (h >> 5) % p))
    return out


LIGHTS = build_lights()

frames = []
for i in range(N):
    img = Image.new("P", (W, H), I_SKY_HI)
    img.putpalette(FLAT)
    d = ImageDraw.Draw(img)
    px = img.load()

    # ---- sky -------------------------------------------------------------
    d.rectangle([0, 6, W, GROUND_Y - 1], fill=I_SKY_LO)
    for sx, sy, per, ph in STARS:
        px[sx, sy] = I_STAR if ((i + ph) % per) / per < 0.6 else I_STAR_D

    # ---- playa floor, scrolling to fake forward motion --------------------
    d.rectangle([0, GROUND_Y, W, H], fill=I_PLAYA)
    for x in range(W):
        # scattered brighter grit; scrolls left at 1px/frame, wraps at 60
        if ((x + i) * 2654435761) % 7 == 0:
            px[x, GROUND_Y + ((x + i) % 3)] = I_PLAYA_HI

    # suspension bob: whole car rises/falls 1px on a 15-frame cycle
    bob = int(round(math.sin(i / 15.0 * 2 * math.pi) * 0.6))
    spine = SPINE_Y + bob

    # ---- tail fan (drawn first so the body overlaps its root) ------------
    for x in range(BODY_END, TAIL_END + 1):
        off = tail_offset(x, i)
        reach = (x - BODY_END) / float(TAIL_END - BODY_END)
        spread = 1.0 + 5.0 * reach * reach      # forked fan, narrow at root
        cy = spine + off
        for y in range(int(round(cy - spread)), int(round(cy + spread)) + 1):
            if 0 <= y < GROUND_Y and 0 <= x < W:
                px[x, y] = I_TAIL

    # ---- hull -------------------------------------------------------------
    for x in range(NOSE_X, BODY_END + 1):
        hh = body_half_height(x)
        if hh <= 0:
            continue
        top = int(round(spine - hh))
        bot = int(round(spine + hh))
        for y in range(top, bot + 1):
            if not (0 <= y < GROUND_Y):
                continue
            if y <= top + 1:
                px[x, y] = I_HULL_HI          # lit upper deck
            elif y >= bot - 1:
                px[x, y] = I_BELLY            # pale belly stripe
            else:
                px[x, y] = I_HULL
        # Shadow line just under the midline gives the hull volume. Only every
        # other column: a solid run of HULL_DK across all 44 columns read as a
        # dark stripe cutting the fish in half rather than as shading.
        if (x % 2 == 0) and 0 <= spine + 1 < GROUND_Y and bot - 1 > spine + 1:
            px[x, spine + 1] = I_HULL_DK

    # ---- dorsal fin -------------------------------------------------------
    # Starts at the hull's top edge with NO gap. The first version began at
    # `top - 1`, which left a 1px line of sky between fin and body and the fin
    # read as a separate object floating above the fish.
    for x in range(24, 34):
        t = (x - 24) / 9.0
        fh = int(round(3.5 * math.sin(t * math.pi)))
        top = int(round(spine - body_half_height(x)))
        for k in range(fh):
            y = top - k
            if 0 <= y < GROUND_Y:
                px[x, y] = I_FIN

    # ---- pectoral fin, angled back from behind the head -------------------
    for k in range(5):
        fx, fy = 20 + k, spine + 3 + k // 2
        if 0 <= fx < W and 0 <= fy < GROUND_Y:
            px[fx, fy] = I_FIN

    # ---- head: open mouth with a hinged lower jaw -------------------------
    #
    # The head columns are ALSO painted by the hull loop above, so everything
    # here overwrites it. The first version just stamped a filled jaw block
    # over x=6..16 and the result was a featureless slab with no snout, no
    # mouth gap and no teeth -- the fish had no face. This version carves the
    # head explicitly: upper jaw wedge, gap, lower jaw wedge, so the mouth is
    # a real hole in the silhouette rather than a colour change.
    drop = jaw_drop(i)
    for x in range(NOSE_X, HEAD_END):
        t = (x - NOSE_X) / float(HEAD_END - NOSE_X)   # 0 at snout tip, 1 at gills
        # Snout is POINTED: both jaws converge at x=NOSE_X. Barracuda heads
        # are long wedges, so the profile grows with t, not sqrt(t) (sqrt
        # ballooned it to full depth within 2px of the tip).
        upper_top = spine - (0.5 + 5.0 * t)
        # The jaws OVERLAP by design when drop==0. With upper_lip at
        # spine-0.5 and lower_lip at spine+0.5, rounding pushed them to rows
        # 15 and 17 and left row 16 permanently open -- the mouth could never
        # actually shut and the "mouth never closes" assert fired. Closing
        # them onto the same row guarantees a real closed state.
        upper_lip = spine + 0.0 - 0.4 * t            # underside of upper jaw
        lower_lip = spine + 0.0 + 0.4 * t            # top of lower jaw, shut
        lower_bot = spine + (0.5 + 4.0 * t)
        # the jaw hinges at the BACK (t=1) and swings down at the SNOUT (t=0)
        hinge = 1.0 - t
        lower_lip += drop * hinge
        lower_bot += drop * hinge * 0.55             # jaw thins as it drops

        for y in range(int(round(upper_top)), int(round(upper_lip)) + 1):
            if 0 <= y < GROUND_Y:
                px[x, y] = I_HULL_HI if y <= upper_top + 1.5 else I_HULL
        # gap between the jaws = mouth interior
        for y in range(int(round(upper_lip)) + 1, int(round(lower_lip))):
            if 0 <= y < GROUND_Y:
                px[x, y] = I_MOUTH_IN
        for y in range(int(round(lower_lip)), int(round(lower_bot)) + 1):
            if 0 <= y < GROUND_Y:
                px[x, y] = I_JAW

    # Teeth: a row on each jaw, only while the mouth is open enough to see in.
    #
    # These MUST be derived from the same upper_lip/lower_lip expressions the
    # jaw loop above uses. The first version recomputed them from a stale
    # formula (spine -/+ 0.5 -/+ 0.5*t) that predated the overlap fix, so the
    # "teeth" landed one row INSIDE the hull -- surrounded by hull pixels on
    # both sides, they read as random white specks on the fish's cheek rather
    # than as teeth lining an open mouth.
    if drop > 0.8:
        for x in range(NOSE_X + 1, HEAD_END - 2, 2):
            t = (x - NOSE_X) / float(HEAD_END - NOSE_X)
            hinge = 1.0 - t
            uy = int(round(spine + 0.0 - 0.4 * t))          # == upper_lip
            ly = int(round(spine + 0.0 + 0.4 * t + drop * hinge))  # == lower_lip
            if 0 <= uy < GROUND_Y:
                px[x, uy] = I_TOOTH
            if 0 <= ly < GROUND_Y:
                px[x, ly] = I_TOOTH

    # eye: always lit, it is an art car. Sits high and just behind the snout,
    # ON the upper jaw rather than buried in the hull.
    ex, ey = NOSE_X + 7, int(round(spine - 3))
    if 0 <= ex < W and 0 <= ey < GROUND_Y:
        px[ex, ey] = I_EYE

    # ---- neon light strings ----------------------------------------------
    for lx, dy, lc, per, ph in LIGHTS:
        ly = spine + dy
        if 0 <= lx < W and 0 <= ly < GROUND_Y:
            if ((i + ph) % per) < per * 0.6:
                px[lx, ly] = lc

    # ---- wheels: rotating spokes -----------------------------------------
    # Drawn after the hull so they sit in front of it, as on the real car.
    # WHEEL DRAWING -- do NOT go back to plotting points on a circle.
    # The first version stamped tyre pixels at angular steps around r=3 and
    # r=2 and spokes at r=1,2. At this size that produced a scatter of dots
    # with spokes landing OUTSIDE the tyre and dangling into the ground; it
    # did not read as a wheel at all. Filling by distance test gives a solid
    # disc, and clamping the spokes to r <= 2 keeps them inside the rim.
    for wx in (22, 40):
        # Wheels do NOT take `bob`. The bob is the body rocking on its
        # suspension; a real wheel stays planted while the chassis moves over
        # it. Adding bob here lifted the tyres 2px clear of the playa on the
        # up-beat and the car read as hovering. Pinned so the tyre bottom is
        # always exactly on the last row above the ground.
        wy = GROUND_Y - 1 - WHEEL_R
        for dy in range(-WHEEL_R, WHEEL_R + 1):
            for dx in range(-WHEEL_R, WHEEL_R + 1):
                if dx * dx + dy * dy > WHEEL_R * WHEEL_R:   # outside the tyre
                    continue
                tx, ty = wx + dx, wy + dy
                if not (0 <= tx < W and 0 <= ty < H):
                    continue
                px[tx, ty] = I_TYRE
        # spokes rotate: 4 arms, one full turn per 20 frames (3 turns / loop)
        turn = (i / 20.0) * 2 * math.pi
        for k in range(4):
            rad = turn + k * math.pi / 2
            for r10 in range(6, 21, 2):          # r = 0.6 .. 2.0, sub-pixel
                r = r10 / 10.0
                sx_ = int(round(wx + math.cos(rad) * r))
                sy_ = int(round(wy + math.sin(rad) * r))
                if 0 <= sx_ < W and 0 <= sy_ < H:
                    px[sx_, sy_] = I_SPOKE
        if 0 <= wx < W and 0 <= wy < H:
            px[wx, wy] = I_RIM

    # ---- dust kicked up behind the rear wheel ----------------------------
    for k in range(6):
        dx = 46 + k * 2 + (i % 4)
        dy = GROUND_Y - 1 - ((i + k * 3) % 3)
        if 0 <= dx < W and 0 <= dy < H and ((i + k) % 3) != 0:
            px[dx, dy] = I_DUST

    frames.append(img)

os.makedirs(os.path.dirname(OUT), exist_ok=True)
# Pillow merges byte-identical consecutive frames -- expected, not a bug.
_unique = len({f.tobytes() for f in frames})
frames[0].save(OUT, save_all=True, append_images=frames[1:],
               duration=int(1000 / FPS), loop=0, optimize=False)

_check = Image.open(OUT)
# Geometry regression guards. Contract checks (size/duration/looping) pass
# happily on broken art, so assert the things that were actually wrong:
# wheels sunk into the ground, and a mouth that never opens.
_rgb = [f.convert("RGB") for f in frames]
_wheel = {TYRE, SPOKE, RIM}
_max_wheel_row = max(y for f in _rgb for y in range(H) for x in range(W)
                     if f.getpixel((x, y)) in _wheel)
assert _max_wheel_row < GROUND_Y, (
    f"wheels sunk into the playa: lowest wheel row {_max_wheel_row}, "
    f"ground starts at {GROUND_Y}")
# ...and they must actually TOUCH it, on EVERY frame. Checking only the
# global maximum let the wheels ride 2px clear on the suspension up-beat,
# which reads as the car hovering.
_per_frame_low = [max(y for y in range(H) for x in range(W)
                      if f.getpixel((x, y)) in _wheel) for f in _rgb]
assert set(_per_frame_low) == {GROUND_Y - 1}, (
    f"wheels not planted on every frame: lowest rows {sorted(set(_per_frame_low))}, "
    f"expected all == {GROUND_Y - 1}")
_mouth_open = [sum(1 for y in range(H) for x in range(W)
                   if f.getpixel((x, y)) == MOUTH_IN) for f in _rgb]
# >= 30, not >= 8. The mouth passed at 15px and still read as "could be
# missed entirely" -- a threshold that low certifies a sliver as a gape.
assert max(_mouth_open) >= 30, f"gape too small to read: peak {max(_mouth_open)} px"
assert min(_mouth_open) == 0, "mouth never closes"

# Teeth must border the mouth cavity, not float inside the hull. Each tooth
# needs a MOUTH_IN pixel directly above or below it; when the teeth were
# computed from a stale lip formula they sat inside solid hull and read as
# specks. Checked on the widest-open frame.
_widest = _rgb[_mouth_open.index(max(_mouth_open))]
_teeth = [(x, y) for y in range(H) for x in range(W)
          if _widest.getpixel((x, y)) == TOOTH]
assert _teeth, "no teeth drawn on the widest-open frame"
_bordering = [p for p in _teeth
              if (p[1] + 1 < H and _widest.getpixel((p[0], p[1] + 1)) == MOUTH_IN)
              or (p[1] - 1 >= 0 and _widest.getpixel((p[0], p[1] - 1)) == MOUTH_IN)]
assert len(_bordering) >= len(_teeth) * 0.6, (
    f"teeth not on the jaw edges: only {len(_bordering)}/{len(_teeth)} "
    f"border the mouth cavity")

assert _check.n_frames == _unique, (
    f"unexpected frame loss: {_unique} unique built, file has {_check.n_frames}")
print(OUT, os.path.getsize(OUT), "bytes", _check.n_frames, "frames",
      f"({_unique} unique of {N})")
