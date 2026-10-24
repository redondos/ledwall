"""A mountain summit looking down over a city at night. 64x32, seamless.

Composition (depth at 64x32 comes from stacking bands, not perspective):

    y 0-9    night sky: gradient, twinkling stars, an aircraft beacon
    y 6-19   the city: towers of varying height with lit windows, sitting
             far below and away to the RIGHT of the viewer
    y 20-21  valley floor + a road with moving headlights/taillights
    y 18-31  the NEAR summit: a two-sided dark peak in the lower LEFT with a
             city-lit rim, so it reads as "you are standing here"

WHAT WENT WRONG THE FIRST TIME, so nobody re-does it:

* The ground glow was painted as a broad radial wash over the sky band. It
  filled the gaps BETWEEN towers, so the skyline had no silhouette -- the
  city rendered as an undifferentiated soup of glow and windows (glow was
  12.2% of the panel vs 4.6% windows). Glow is now clipped to a few rows
  directly above the rooftops and never covers a gap wider than the halo,
  so dark sky still separates every tower.
* The far ridgeline was a solid slab eating the left third of the panel.
  Removed entirely: the near summit already provides the dark mass, and two
  competing mountain shapes at this size just read as noise.
* The summit was a right triangle wedged in the corner because its height
  function only sloped one way. It now has a real apex with slopes on BOTH
  sides.

Other constraints:

* EVERY periodic thing completes an INTEGER number of cycles over N frames
  or the loop seams: window blink periods divide N, the beacon crosses
  exactly once, car positions are modulo W.
* Windows are 1px. 2px windows at this scale fuse into a glowing slab and
  the towers stop reading as separate buildings.
* Buildings and windows are DETERMINISTIC (hard-coded list + integer hash,
  no `random`), so re-running reproduces byte-identical output. A random
  skyline would change the catalog etag on every render.
"""
import math
import os

from PIL import Image, ImageDraw

W, H, N, FPS = 64, 32, 60, 15
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "..", "gifs", "summit-city.gif")

# ---------------------------------------------------------------- palette --
SKY_HI = (5, 6, 16)          # zenith
SKY_MID = (10, 12, 28)
SKY_LO = (18, 18, 40)        # just above the rooftops
GLOW_1 = (62, 44, 66)        # tight halo right above the skyline
GLOW_2 = (34, 26, 48)        # outer halo
CITY_DK = (16, 15, 26)       # tower bodies -- MUST be darker than GLOW_2
CITY_MD = (30, 28, 44)       # lit face of the taller towers
WIN_A = (255, 214, 130)      # warm window
WIN_B = (255, 160, 60)       # warmer window
WIN_C = (140, 195, 255)      # cool window (offices / screens)
GROUND = (28, 22, 38)
ROAD = (58, 50, 62)
CAR = (255, 245, 210)
CAR_R = (255, 80, 60)
STAR = (170, 180, 215)
STAR_D = (70, 78, 112)
PEAK = (8, 8, 14)            # near summit body
PEAK_LIT = (52, 50, 72)      # rim catching light from the city below-right
SNOW = (135, 145, 175)
BEACON = (255, 70, 70)

PAL = [SKY_HI, SKY_MID, SKY_LO, GLOW_1, GLOW_2, CITY_DK, CITY_MD, WIN_A,
       WIN_B, WIN_C, GROUND, ROAD, CAR, CAR_R, STAR, STAR_D, PEAK, PEAK_LIT,
       SNOW, BEACON]
FLAT = []
for c in PAL:
    FLAT += list(c)
FLAT += [0] * (256 * 3 - len(FLAT))
(I_SKY_HI, I_SKY_MID, I_SKY_LO, I_GLOW1, I_GLOW2, I_CITY_DK, I_CITY_MD,
 I_WIN_A, I_WIN_B, I_WIN_C, I_GROUND, I_ROAD, I_CAR, I_CAR_R, I_STAR,
 I_STAR_D, I_PEAK, I_PEAK_LIT, I_SNOW, I_BEACON) = range(20)

HORIZON = 20          # rooftops sit on this line; ground below it
ROAD_Y = 22

# Stars: (x, y, period, phase). Periods divide N=60 so the twinkle returns
# to its starting state exactly at the loop point.
STARS = [(3, 2, 20, 0), (11, 5, 30, 7), (19, 1, 15, 3), (27, 6, 20, 11),
         (34, 2, 30, 2), (41, 7, 12, 5), (48, 1, 20, 13), (55, 4, 15, 1),
         (60, 7, 30, 9), (7, 8, 12, 6), (23, 9, 20, 17), (44, 9, 15, 8),
         (52, 8, 30, 4), (15, 3, 12, 10), (30, 10, 20, 6), (62, 3, 15, 12),
         (37, 5, 30, 15), (9, 1, 20, 5)]

# Skyline: (x, width, height above HORIZON). Hand-placed, deterministic.
# Confined to x>=22: the near summit owns the left of the panel. A 1px gap
# is left between most towers so each silhouette reads separately.
# Widths and gaps are deliberately IRREGULAR (2-5 px wide, 0-2 px apart).
# An earlier version used uniform 2-3 px towers with a rigid 1 px gap and
# read as a picket fence, not a skyline. A couple of towers deliberately
# touch, forming blocks, the way a real downtown does.
BUILDINGS = [
    (22, 4, 4), (26, 2, 8), (29, 5, 5), (35, 2, 11), (37, 3, 7),
    (41, 2, 14), (43, 4, 9), (48, 3, 12), (51, 2, 6), (54, 5, 10),
    (60, 2, 5), (62, 2, 8),
]


def build_windows():
    """Deterministic window layout derived from the building list.

    Uses a fixed integer hash of the coordinates rather than `random` so the
    output is byte-identical across runs.
    """
    out = []
    cols = (I_WIN_A, I_WIN_A, I_WIN_B, I_WIN_C)   # warm-biased
    periods = (0, 0, 0, 0, 20, 30, 15, 12)        # mostly steady
    for bx, bw, bh in BUILDINGS:
        for row in range(bh - 1):
            for col in range(bw):
                x, y = bx + col, HORIZON - bh + row
                if x >= W:
                    continue
                h = (x * 7919 + y * 104729 + bx * 31) & 0xFFFF
                if h % 3 == 0:                    # ~33% dark, keeps it sparse
                    continue
                p = periods[(h >> 3) % len(periods)]
                out.append((x, y, cols[h % 4], p, (h >> 5) % max(p, 1)))
    return out


WINDOWS = build_windows()

# Roof height per column, for clipping the glow tightly to the skyline.
ROOF = {}
for bx, bw, bh in BUILDINGS:
    for x in range(bx, min(bx + bw, W)):
        ROOF[x] = min(ROOF.get(x, HORIZON), HORIZON - bh)

CARS = [(0, 1, I_CAR), (21, 1, I_CAR), (39, 1, I_CAR),
        (11, -1, I_CAR_R), (30, -1, I_CAR_R), (50, -1, I_CAR_R)]

APEX_X, APEX_Y = 13, 18


def summit_top(x):
    """y at which the near summit starts, or None where it has ended.

    Two-sided: a steep left flank and a longer right flank, so it reads as a
    peak you are standing on rather than a wedge in the corner. The first
    version sloped only one way and looked like a right triangle.

    PITFALL -- the None guard is RIGHT-SIDE ONLY. A shared `if y > 31: return
    None` looks harmless but silently deleted the entire left flank: for
    x < 7 the steep left slope computes y > 31, so nothing was drawn and the
    bottom-left corner showed open valley where solid foreground rock should
    be. The mountain appeared to float. On the LEFT the slope must be CLAMPED
    to the panel (the rock continues below the frame); only on the RIGHT does
    running past the bottom genuinely mean "the mountain has ended".
    """
    if x < APEX_X:
        # The left flank rises BACK UP toward the left edge, forming a
        # summit ridge rather than a single diagonal. Two earlier versions
        # failed here: at 2.1 px/col the flank left the panel within 8
        # columns, and at 1.05 px/col it was a thin diagonal with open
        # valley above it -- in both cases the lower-left corner, which is
        # the foreground the viewer is standing on, was mostly empty sky.
        # A shallow parabola keeps the whole left of the panel solid rock.
        t = (APEX_X - x) / float(APEX_X)          # 0 at apex, 1 at x=0
        y = APEX_Y + 5.0 * t - 2.0 * t * t
        return min(int(round(y)), H - 1)          # clamp, never None
    t = (x - APEX_X) / 30.0
    y = APEX_Y + 14.0 * t * t
    if y > H - 1:
        return None                                # mountain really ends here
    return int(round(y))


frames = []
for i in range(N):
    t = i / N
    img = Image.new("P", (W, H), I_SKY_HI)
    img.putpalette(FLAT)
    d = ImageDraw.Draw(img)
    px = img.load()

    # ---- sky bands ------------------------------------------------------
    d.rectangle([0, 5, W, 12], fill=I_SKY_MID)
    d.rectangle([0, 13, W, HORIZON - 1], fill=I_SKY_LO)

    # ---- stars ----------------------------------------------------------
    for sx, sy, per, ph in STARS:
        px[sx, sy] = I_STAR if ((i + ph) % per) / per < 0.6 else I_STAR_D

    # ---- aircraft beacon: crosses exactly once per loop ------------------
    bx_ = int(t * (W + 8)) - 4
    by_ = 4 + int(round(math.sin(t * 2 * math.pi) * 1.5))
    if 0 <= bx_ < W and i % 10 < 4:
        px[bx_, by_] = I_BEACON

    # ---- ground glow, CLIPPED TIGHTLY TO THE ROOFLINE -------------------
    # Only 3 rows above each roof, and only over columns that actually have
    # a building. This is the fix for the "city is soup" bug: a broad radial
    # wash filled the gaps between towers and destroyed every silhouette.
    for x in range(W):
        if x not in ROOF:
            continue
        roof = ROOF[x]
        for k in range(1, 4):
            y = roof - k
            if 0 <= y < H:
                px[x, y] = I_GLOW1 if k == 1 else I_GLOW2

    # ---- city -----------------------------------------------------------
    for bx, bw, bh in BUILDINGS:
        for x in range(bx, min(bx + bw, W)):
            face = I_CITY_MD if (x == bx and bh >= 7) else I_CITY_DK
            for y in range(HORIZON - bh, HORIZON):
                px[x, y] = face

    for wx, wy, wc, per, ph in WINDOWS:
        if per == 0 or ((i + ph) % per) < per * 0.55:
            px[wx, wy] = wc

    # ---- valley floor + road --------------------------------------------
    # Drawn full width; the near summit is painted afterwards and occludes
    # the left portion, so the road correctly disappears behind the peak.
    d.rectangle([0, HORIZON, W, H], fill=I_GROUND)
    d.line([0, ROAD_Y, W, ROAD_Y], fill=I_ROAD)
    for start, direction, col in CARS:
        px[(start + direction * i) % W, ROAD_Y] = col

    # ---- near summit (LAST, so it occludes everything) ------------------
    for x in range(W):
        top = summit_top(x)
        if top is None:
            continue
        for y in range(top, H):
            px[x, y] = I_PEAK
        px[x, top] = I_PEAK_LIT              # lit rim
        if top + 1 < H and x % 3:
            px[x, top + 1] = I_PEAK_LIT

    # snow catching light just below the apex (static -- rock does not move)
    for sx, sy in ((12, 19), (13, 19), (14, 20), (11, 20), (13, 21),
                   (15, 22), (10, 22), (14, 23)):
        st = summit_top(sx)
        if st is not None and sy >= st:
            px[sx, sy] = I_SNOW

    frames.append(img)

os.makedirs(os.path.dirname(OUT), exist_ok=True)
# Pillow merges byte-identical consecutive frames -- expected, not a bug.
_unique = len({f.tobytes() for f in frames})
frames[0].save(OUT, save_all=True, append_images=frames[1:],
               duration=int(1000 / FPS), loop=0, optimize=False)

_check = Image.open(OUT)
assert _check.n_frames == _unique, (
    f"unexpected frame loss: {_unique} unique built, file has {_check.n_frames}")
print(OUT, os.path.getsize(OUT), "bytes", _check.n_frames, "frames",
      f"({_unique} unique of {N})")
