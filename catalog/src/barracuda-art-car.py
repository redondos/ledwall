"""Barracuda Burning Man art car at night. 64x32.

A neon-outlined barracuda mounted on a wheeled chassis, parked on the playa
under a night sky. The jaw chomps open and shut, the wheels spin, the tail
sweeps, and the body's LED strips run colour-cycling chase patterns.

SOURCE / PROVENANCE
-------------------
Built from a user photo (img_a88ceb144f7e.jpg) that the vision layer REFUSED
to describe. What is grounded in the actual pixels, measured directly:

  - It is a NIGHT shot: 14.5% of the image is near-black (#110b0d), and the
    top ~40% of the frame is empty dark sky.
  - The dominant non-black colours are deep blue/violet -- #1b0370 (10.3%),
    #13034d (8.5%), #0b0330 (7.8%), #350369 (4.3%) -- i.e. saturated blue and
    purple lighting, not daylight.
  - Bright pixels are SCATTERED POINTS against that dark field, consistent
    with LED/EL-wire outlining rather than broad illuminated surfaces.

What came from the USER, not the pixels:
  - The head faces RIGHT.

Everything else (jaw shape, fin placement, wheel count, chassis) is my
construction from barracuda anatomy + art-car convention. It is NOT a claim
about what is in the photo. If it is wrong, it is wrong because I could not
see the reference, and the fix is a description, not another render.

Design notes for 64x32:
  - Head faces RIGHT, so the body runs from tail at x~4 to snout at x~58.
    The whole silhouette is a per-column (top, bottom) table, not a curve.
  - The jaw is the animated feature and the identity cue. The lower jaw
    hinges: it drops away from the fixed upper jaw and closes again, twice
    per loop. Barracuda underbite means the LOWER jaw juts further right than
    the upper -- that asymmetry is what reads as "barracuda" and not "shark".
  - Wheels are 5px, drawn as a dark tyre ring with a 2-spoke hub that rotates
    through 4 positions. At this size a filled circle reads as a blob, so the
    tyre is a RING and the rotation lives in the spokes.
  - Body LEDs are three horizontal strips (dorsal, lateral, ventral) running
    a colour chase. The chase index is (x - frame) so light travels head-ward,
    which reads as motion even while the car is parked.
  - Neon outline: the silhouette edge is drawn in a bright cycling colour.
    Against the near-black sky this is what makes it look like an art car and
    not a fish sticker.
  - Two incommensurate sines drive the sky sparkle density (rates 1 and 3 per
    loop) per the skill's "a single sine is not flicker" rule.
  - The car NEVER leaves the panel -- it is parked. Nothing to tile, so the
    "PERIOD == W" cylinder trick from desert-barracuda does not apply here.
  - Deterministic hash, NOT random(), so rebuilds are byte-stable.
  - Seamless: every animated quantity is a function of (i / N), and every
    rate is an INTEGER number of cycles per loop so the seam is invisible.

Palette index 0 is reserved for true black.
"""
import math
import os

from PIL import Image

W, H, N = 64, 32, 48          # 48 frames @ 16fps = 3.0s seamless loop
FPS = 16

# ---------------------------------------------------------------- palette
# Sampled from the reference photo's dominant colours (see docstring).
NIGHT = (9, 6, 14)            # near-black playa night  (ref #110b0d)
NIGHT2 = (20, 12, 30)         # very slightly lifted sky (ref #140c1e)
DUST = (46, 38, 52)           # ground haze / playa dust

BODY_DK = (11, 3, 48)         # ref #0b0330 -- deepest blue, body shadow
BODY_MD = (19, 3, 77)         # ref #13034d
BODY_LT = (27, 3, 112)        # ref #1b0370 -- the dominant blue
BODY_VI = (53, 3, 105)        # ref #350369 -- violet cast

NEON_C = (60, 240, 255)       # cyan   \
NEON_M = (255, 60, 200)       # magenta | the outline cycles through these
NEON_Y = (255, 220, 70)       # amber  /
NEON_G = (90, 255, 140)       # green

MOUTH = (140, 20, 30)         # lit interior of the jaw
TOOTH = (255, 250, 240)
EYE_LT = (255, 240, 120)

TYRE = (24, 20, 28)
HUB = (150, 150, 165)
CHASSIS = (40, 34, 46)

SPARK = (200, 210, 255)       # sky sparkle / distant camp lights

pal_colors = [(0, 0, 0), NIGHT, NIGHT2, DUST,
              BODY_DK, BODY_MD, BODY_LT, BODY_VI,
              NEON_C, NEON_M, NEON_Y, NEON_G,
              MOUTH, TOOTH, EYE_LT,
              TYRE, HUB, CHASSIS, SPARK]

I_NIGHT, I_NIGHT2, I_DUST = 1, 2, 3
I_B_DK, I_B_MD, I_B_LT, I_B_VI = 4, 5, 6, 7
I_NEON = 8                     # 4 consecutive: C, M, Y, G
I_MOUTH, I_TOOTH, I_EYE = 12, 13, 14
I_TYRE, I_HUB, I_CHASSIS = 15, 16, 17
I_SPARK = 18

NEON_N = 4                     # number of neon colours in the cycle

pal = []
for c in pal_colors:
    pal.extend(c)
pal.extend([0, 0, 0] * (256 - len(pal) // 3))


def h(*a):
    """Deterministic hash in [0,1). Replaces random() for byte-stable builds."""
    x = 0
    for v in a:
        x = (x * 1103515245 + int(v) * 12345 + 7919) & 0x7FFFFFFF
        x ^= (x >> 13)
    return (x % 100000) / 100000.0


# ------------------------------------------------------------- geometry
# Head faces RIGHT (user-confirmed). seg 0 = TAIL end, seg L-1 = SNOUT.
#
# LAYOUT BUDGET -- get this wrong and the tail vanishes. The panel is 64 wide
# and the tail fin needs ~6 columns LEFT of the body's tail end. First attempt
# used BODY_LEN=46 at TAIL_X=5: the fork was crammed into x=0..4 with no
# margin (its 6.5px spread had nowhere to go) while 13 columns sat empty to
# the RIGHT of the snout. Budget the fin first, then the body.
TAIL_FIN = 7                   # columns reserved for the forked tail
BODY_LEN = 42
TAIL_X = TAIL_FIN + 1          # leftmost body column, fin lives to its left
SNOUT_X = TAIL_X + BODY_LEN - 1
BODY_CY = 14                   # body centreline row (deck sits below)

# Per-segment half-depth. Long straight torpedo; taper only near the ends.
BODY = {}
for s in range(BODY_LEN):
    u = s / (BODY_LEN - 1.0)   # 0 = tail, 1 = snout
    if u < 0.08:               # caudal peduncle, thin
        d = 1.0 + u * 6.0
    elif u < 0.30:             # widening into the body
        d = 1.5 + (u - 0.08) * 9.0
    elif u < 0.68:             # straight midsection -- the barracuda look
        d = 3.5
    elif u < 0.86:             # head, slightly deeper
        d = 3.5 + (u - 0.68) * 2.0
    else:                      # snout tapers to the jaw
        d = 3.9 - (u - 0.86) * 12.0
    BODY[s] = max(0.8, d)

DORSAL1 = (15, 20)             # first dorsal fin (segment range)
DORSAL2 = (25, 30)             # second dorsal -- the barracuda tell
ANAL_FIN = (15, 20)

# Jaw occupies the front segments; the hinge is at JAW_HINGE.
# 8 segments of jaw. At hinge=39 (left over from BODY_LEN=46) the jaw was only
# 3 segments long -- the chomp was technically animating but far too small to
# read as a mouth on a 64px panel.
JAW_HINGE = 34
JAW_TIP = BODY_LEN - 1

# Chassis / wheels. Deck runs under the body, wheels below that.
DECK_Y = 22
WHEEL_R = 2
WHEELS = [17, 30, 43]          # x positions of wheel centres, under the body
WHEEL_CY = DECK_Y + 4

frames = []
for i in range(N):
    t = i / float(N)                   # 0..1, wraps exactly

    img = Image.new("P", (W, H), 0)
    img.putpalette(pal)
    px = img.load()

    # ---- night sky: two nearly-identical dark bands, no visible seam
    for y in range(H):
        band = I_NIGHT if y < 16 else I_NIGHT2
        for x in range(W):
            px[x, y] = band

    # ---- playa floor
    for y in range(WHEEL_CY + WHEEL_R, H):
        for x in range(W):
            px[x, y] = I_DUST

    # ---- distant camp lights / sky sparkle.
    # Density beats TWO incommensurate sines (integer rates 1 and 3 per loop)
    # so the field surges rather than sitting at a constant count.
    surge = 0.5 + 0.5 * (0.6 * math.sin(t * 2 * math.pi * 1.0)
                         + 0.4 * math.sin(t * 2 * math.pi * 3.0 + 1.7))
    for k in range(30):
        if h(k, 71) > surge:
            continue
        sx = int(h(k, 73) * W)
        sy = int(h(k, 79) * 12)
        if 0 <= sx < W and 0 <= sy < H:
            px[sx, sy] = I_SPARK

    # ---- neon colour cycle index for this frame (integer cycles per loop)
    neon_phase = int(t * NEON_N * 2) % NEON_N

    # ---- LED chase position. The pulse repeats every 18px, so the travel
    # must advance a whole multiple of 18 across the loop or the pattern
    # jumps at the seam. 48 frames * 1.5 px/frame = 72 px = exactly 4 cycles.
    s_travel = int(round(t * 72))
    # Strip colour advances 2 whole steps per loop -- integer, so seamless.
    strip_col = int(t * 2 * NEON_N) % NEON_N

    # ---- jaw opening: two full chomps per loop, integer -> seamless.
    # Held closed for part of the cycle so it reads as a bite, not a flap.
    chomp = 0.5 - 0.5 * math.cos(t * 2 * math.pi * 2.0)
    gape = 4.2 * (chomp ** 1.5)        # px the lower jaw drops

    # ---- chassis deck
    for x in range(TAIL_X + 2, SNOUT_X - 6):
        for y in range(DECK_Y, DECK_Y + 2):
            px[x, y] = I_CHASSIS

    # ---- body
    for s in range(BODY_LEN):
        x = TAIL_X + s
        if not (0 <= x < W):
            continue
        d = BODY[s]
        top = BODY_CY - d
        bot = BODY_CY + d

        # Segments past the hinge belong to the JAW, drawn separately.
        if s >= JAW_HINGE:
            continue

        for y in range(int(math.floor(top)), int(math.ceil(bot)) + 1):
            if not (0 <= y < H):
                continue
            rel = (y - BODY_CY) / max(0.8, d)     # -1 back .. +1 belly
            if rel < -0.55:
                c = I_B_DK
            elif rel < 0.10:
                c = I_B_MD
            elif rel < 0.65:
                c = I_B_LT
            else:
                c = I_B_VI
            px[x, y] = c

        # ---- LED strips: three chases running head-ward.
        #
        # ONE travelling pulse, not a per-pixel colour lottery. The first
        # version indexed the colour by ((x + i) // 3) while gating the
        # on/off by ((x - i) // 3), so adjacent lit pixels landed on
        # different colours and the strip read as CONFETTI -- random static
        # rather than a light running down the car. Now a single moving
        # position `pulse` decides both WHERE the light is and WHICH colour,
        # so a coherent 3px blob of one colour travels toward the snout.
        for si, frac in enumerate((-0.62, 0.0, 0.62)):
            ly = int(round(BODY_CY + frac * d))
            if not (0 <= ly < H):
                continue
            # each strip offset so the three pulses are staggered, not stacked
            pulse = (x - s_travel + si * 7) % 18
            if pulse < 3:
                px[x, ly] = I_NEON + (si + strip_col) % NEON_N

        # ---- neon outline along the silhouette edge.
        # Slow single cycle so the whole outline glows as one colour at a
        # time -- per-pixel variation here fights the body strips for
        # attention and neither one wins.
        for edge_y in (int(math.floor(top)), int(math.ceil(bot))):
            if 0 <= edge_y < H:
                px[x, edge_y] = I_NEON + neon_phase

    # ---- fins, outlined in neon
    def fin(seg_range, up):
        for s in range(seg_range[0], seg_range[1] + 1):
            x = TAIL_X + s
            if not (0 <= x < W):
                continue
            d = BODY[s]
            mid = (seg_range[0] + seg_range[1]) / 2.0
            hgt = 3 - int(abs(s - mid) * 0.9)
            for k in range(1, max(1, hgt) + 1):
                y = int(round(BODY_CY - d - k)) if up else \
                    int(round(BODY_CY + d + k))
                if 0 <= y < H:
                    px[x, y] = I_B_DK if k > 1 else I_NEON + neon_phase

    fin(DORSAL1, True)
    fin(DORSAL2, True)
    fin(ANAL_FIN, False)

    # ---- forked tail, sweeping. Integer 2 cycles/loop keeps the seam clean.
    #
    # Drawn as two SOLID lobes, not two thin lines. At 1:1 a 1px fork edge
    # aliases into disconnected dots as it sweeps; filling between the
    # centreline and the lobe edge keeps it readable in every frame.
    sweep = 2.2 * math.sin(t * 2 * math.pi * 2.0)
    for k in range(1, TAIL_FIN + 1):
        spread = 1.0 + k * 1.15        # fork opens toward the left
        tx = TAIL_X - k
        if not (0 <= tx < W):
            continue
        off = sweep * (k / float(TAIL_FIN))
        for sgn in (-1, 1):
            tip = BODY_CY + sgn * spread + off
            base = BODY_CY + sgn * 0.8 + off
            lo, hi = sorted((int(round(base)), int(round(tip))))
            for ty in range(lo, hi + 1):
                if 0 <= ty < H:
                    # lobe edge glows, interior is dark body blue
                    px[tx, ty] = (I_NEON + neon_phase
                                  if ty in (lo, hi) else I_B_MD)

    # ---- head + hinged jaw (head faces RIGHT)
    for s in range(JAW_HINGE, BODY_LEN):
        x = TAIL_X + s
        if not (0 <= x < W):
            continue
        d = BODY[s]
        u = (s - JAW_HINGE) / float(BODY_LEN - 1 - JAW_HINGE)

        # UPPER jaw is fixed to the skull.
        up_top = BODY_CY - d
        up_bot = BODY_CY - d * 0.15
        for y in range(int(math.floor(up_top)), int(math.ceil(up_bot)) + 1):
            if 0 <= y < H:
                px[x, y] = I_B_MD if y > up_top else I_B_DK
        ey = int(math.floor(up_top))
        if 0 <= ey < H:
            px[x, ey] = I_NEON + neon_phase

        # LOWER jaw swings down about the hinge, and juts FURTHER RIGHT than
        # the upper jaw -- the underbite is the barracuda tell.
        lo_top = BODY_CY + d * 0.15 + gape * u
        lo_bot = BODY_CY + d + gape * u * 0.55
        for y in range(int(math.floor(lo_top)), int(math.ceil(lo_bot)) + 1):
            if 0 <= y < H:
                px[x, y] = I_B_LT
        by = int(math.ceil(lo_bot))
        if 0 <= by < H:
            px[x, by] = I_NEON + neon_phase

        # Lit mouth interior between the jaws when open.
        for y in range(int(math.ceil(up_bot)), int(math.floor(lo_top))):
            if 0 <= y < H:
                px[x, y] = I_MOUTH

        # Teeth: alternate columns, on both jaw lines.
        if x % 2 == 0:
            ty_u = int(math.ceil(up_bot))
            ty_l = int(math.floor(lo_top))
            if 0 <= ty_u < H and gape > 0.6:
                px[x, ty_u] = I_TOOTH
            if 0 <= ty_l < H and gape > 0.6:
                px[x, ty_l] = I_TOOTH

    # underbite: lower jaw extends one column past the snout
    jut_x = SNOUT_X + 1
    if 0 <= jut_x < W:
        jy = int(round(BODY_CY + 0.9 + gape * 0.55))
        if 0 <= jy < H:
            px[jut_x, jy] = I_NEON + neon_phase

    # ---- eye, high on the head, blinks off briefly once per loop.
    # Must sit BEHIND the hinge or it lands inside the moving jaw.
    eye_x = TAIL_X + JAW_HINGE - 2
    eye_y = BODY_CY - 2
    blink = (t > 0.72) and (t < 0.78)
    if 0 <= eye_x < W and 0 <= eye_y < H and not blink:
        px[eye_x, eye_y] = I_EYE

    # ---- wheels: dark tyre RING with rotating 2-spoke hub.
    # A filled 5px circle reads as a featureless blob at 1:1; the ring plus
    # moving spokes is what makes rotation legible at this scale.
    spoke = int(t * 8) % 4                      # 8 integer steps per loop
    ang = spoke * math.pi / 4.0
    for wx in WHEELS:
        for dy in range(-WHEEL_R, WHEEL_R + 1):
            for dx in range(-WHEEL_R, WHEEL_R + 1):
                r = math.hypot(dx, dy)
                x2, y2 = wx + dx, WHEEL_CY + dy
                if not (0 <= x2 < W and 0 <= y2 < H):
                    continue
                if WHEEL_R - 0.85 <= r <= WHEEL_R + 0.35:
                    px[x2, y2] = I_TYRE
        # hub + two opposed spokes
        if 0 <= wx < W and 0 <= WHEEL_CY < H:
            px[wx, WHEEL_CY] = I_HUB
        for sgn in (-1, 1):
            for rr in (1, 2):
                sx = int(round(wx + sgn * rr * math.cos(ang)))
                sy = int(round(WHEEL_CY + sgn * rr * math.sin(ang)))
                if 0 <= sx < W and 0 <= sy < H:
                    px[sx, sy] = I_HUB

    frames.append(img)

out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "gifs", "barracuda-art-car.gif")
frames[0].save(out, save_all=True, append_images=frames[1:],
               duration=int(1000 / FPS), loop=0, optimize=True)

im = Image.open(out)
print("size", im.size, "frames", im.n_frames, "version", im.info.get("version"),
      "bytes", os.path.getsize(out))
print(f"body {TAIL_X}..{SNOUT_X} | jaw hinge seg {JAW_HINGE} | wheels {WHEELS} | "
      f"unique frames {len({f.tobytes() for f in frames})}")
