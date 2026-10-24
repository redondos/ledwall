"""Easter Island moai smoking a cigarette. 64x32.

A stone head in three-quarter profile facing right, filling the left half of
the panel. A cigarette juts from the corner of its mouth; the ember flares on
the draw and smoke rises from the tip in drifting puffs that fade as they climb.

Design notes for 64x32:
  - The silhouette is a hand-tuned per-row (x0, x1) table, not a curve. At this
    scale the moai only reads if the four landmarks are exaggerated: flat cap,
    heavy brow overhang (row 9), a LONG nose projecting to the widest point
    (row 15), and a forward-jutting chin (rows 22-23). A smooth outline turns
    into an anonymous slab -- that was the first attempt.
  - Three stone tones plus a rim highlight. More tones read as noise at 1:1.
  - Sky is a single flat colour. A two-band sky put a hard horizontal seam
    across the face at the mouth line (caught in preview, first attempt).
  - Smoke uses a deterministic hash, NOT random(), so `ledp rebuild` is
    byte-stable.
  - Seamless: every animated quantity is a function of (i / N).

Palette index 0 is reserved for true black (see README gotchas).
"""
import math
import os

from PIL import Image

W, H, N = 64, 32, 36          # 36 frames @ 15fps = 2.4s seamless loop
FPS = 15

# ---------------------------------------------------------------- palette
SKY = (18, 16, 32)            # flat night sky -- no bands, no seam
GROUND = (34, 27, 24)

STONE_EDGE = (178, 174, 166)  # rim highlight down the lit contour
STONE_LIT = (146, 142, 134)
STONE_MID = (100, 97, 92)
STONE_DARK = (58, 56, 54)     # shadow side + carved recesses

CIG_BODY = (236, 232, 218)
CIG_BAND = (190, 152, 98)
EMBER_LO = (172, 54, 12)
EMBER_HI = (255, 154, 42)

SMOKE = [(52, 50, 58), (84, 82, 92), (118, 116, 128), (152, 150, 162)]
STAR = (208, 212, 234)

pal_colors = [(0, 0, 0), SKY, GROUND,
              STONE_EDGE, STONE_LIT, STONE_MID, STONE_DARK,
              CIG_BODY, CIG_BAND, EMBER_LO, EMBER_HI, STAR] + SMOKE

I_SKY, I_GROUND = 1, 2
I_EDGE, I_LIT, I_MID, I_DARK = 3, 4, 5, 6
I_CIG, I_BAND, I_EMB_LO, I_EMB_HI, I_STAR = 7, 8, 9, 10, 11
I_SMOKE = 12                  # 4 consecutive entries, dim -> bright

pal = []
for c in pal_colors:
    pal.extend(c)
pal.extend([0, 0, 0] * (256 - len(pal) // 3))

HORIZON = 29                  # ground line, below the head

# ---------------------------------------------------------------- silhouette
# Per-row inclusive (x0, x1). x0 is the back of the skull, x1 the profile edge.
# Landmarks: brow overhang r6-9, nose tip r15 (widest, x44), chin r22-23.
HEAD = {
    1:  (13, 30), 2:  (12, 31), 3:  (11, 32),      # flat cap
    4:  (11, 33), 5:  (11, 33),
    6:  (10, 34), 7:  (10, 36),                    # brow ridge pushes out
    8:  (10, 37), 9:  (10, 37),                    # brow overhang
    10: (10, 34), 11: (10, 34),                    # recess under brow (eyes)
    12: (10, 36),                                  # nose bridge
    13: (10, 39),
    14: (10, 42),                                  # nose projects
    15: (10, 44),                                  # nose tip -- widest point
    16: (10, 43),
    17: (10, 35),                                  # sharp cut back under nose
    18: (10, 34),                                  # upper lip
    19: (11, 35),                                  # mouth line
    20: (11, 36),                                  # lower lip
    21: (11, 39),                                  # chin builds forward
    22: (12, 41), 23: (12, 41),                    # chin jut
    24: (13, 39),                                  # under-chin
    25: (14, 35), 26: (15, 32),                    # jaw -> neck
    27: (16, 30), 28: (17, 29),
}

# Deep-set eyes, tucked under the brow overhang. Two sockets: the far eye is
# narrower because the head is turned. Both sit in the row-10/11 recess.
EYE_SOCKETS = {10: [(13, 18), (22, 28)],
               11: [(14, 18), (23, 28)]}
# The nose is on the DARK side of the panel, so a dark shadow would be
# invisible. Lifting the top plane of the nose to I_MID is what makes it read
# as a projecting form against the I_DARK cheek behind it.
NOSE_TOP = {13: [(31, 39)], 14: [(33, 42)], 15: [(35, 44)], 16: [(36, 43)]}
# Pressed lips. Row 19 is the mouth line; the cigarette leaves its right corner.
MOUTH = {19: [(17, 34)]}

# Cigarette: starts AT the mouth corner (x35, just past the lip) and juts right.
CIG_Y = 19
CIG_X0, CIG_X1 = 36, 47
EMBER_X = 48


def hsh(a, b):
    """Deterministic 0..1 hash. Avoids random() so rebuild is byte-stable."""
    n = (a * 73856093) ^ (b * 19349663)
    n = (n ^ (n >> 13)) * 1274126177
    return ((n ^ (n >> 16)) & 0xFFFF) / 65535.0


# Stars: fixed positions, twinkling on independent cycles. Keep them out of the
# head's bounding box (x 10-44, y 1-28) and off the smoke column.
STARS = []
for k in range(40):
    sx = int(hsh(k, 1) * W)
    sy = int(hsh(k, 2) * (HORIZON - 2))
    if (sx < 9 or sx > 46) and sy < HORIZON - 1:
        STARS.append((sx, sy, hsh(k, 3)))

# Smoke: each puff has a spawn phase, lateral drift, wobble and lifetime.
PUFFS = []
for k in range(30):
    PUFFS.append({
        "phase": k / 30.0,                     # when in the loop it starts
        "drift": (hsh(k, 11) - 0.30) * 8.0,    # px drifted over the full rise
        "wob": 0.6 + hsh(k, 12) * 2.0,         # wobble amplitude
        "freq": 1.3 + hsh(k, 13) * 2.4,        # wobble frequency
        "life": 0.60 + hsh(k, 14) * 0.40,      # fraction of loop it lives
    })

frames = []
for i in range(N):
    t = i / N                                  # 0..1, wraps exactly

    img = Image.new("P", (W, H), 0)
    img.putpalette(pal)
    px = img.load()

    # ---- flat sky + ground
    for y in range(H):
        c = I_SKY if y < HORIZON else I_GROUND
        for x in range(W):
            px[x, y] = c

    # ---- stars
    for (sx, sy, ph) in STARS:
        if 0.5 + 0.5 * math.sin(2 * math.pi * (t + ph)) > 0.45:
            px[sx, sy] = I_STAR

    # ---- moai: fill each row, shade by ABSOLUTE x (a fixed light direction).
    # Shading by per-row fraction instead makes the light bend around the
    # silhouette: the projecting nose rows get the full gradient squeezed into
    # them and the nose stops reading as a nose (caught in preview, attempt 2).
    # A real light source does not care how wide the row is.
    for y, (x0, x1) in HEAD.items():
        for x in range(x0, x1 + 1):
            if x <= x0 + 1:                    # rim highlight on the back edge
                px[x, y] = I_EDGE
            elif x < 22:                       # lit plane
                px[x, y] = I_LIT
            elif x < 31:                       # turning away
                px[x, y] = I_MID
            else:                              # shadow side / front planes
                px[x, y] = I_DARK

    # ---- carved recesses
    for y, spans in EYE_SOCKETS.items():
        for (a, b) in spans:
            for x in range(a, b + 1):
                px[x, y] = I_DARK
    for y, spans in NOSE_TOP.items():
        for (a, b) in spans:
            for x in range(a, b + 1):
                if px[x, y] != I_SKY:          # only inside the silhouette
                    px[x, y] = I_MID
    for y, spans in MOUTH.items():
        for (a, b) in spans:
            for x in range(a, b + 1):
                px[x, y] = I_DARK

    # ---- one slow draw per loop
    draw = 0.5 + 0.5 * math.sin(2 * math.pi * t - math.pi / 2)   # 0..1
    hot = draw ** 2.2                                            # sharp peak

    # ---- cigarette
    for x in range(CIG_X0, CIG_X1 + 1):
        if 0 <= x < W:
            px[x, CIG_Y] = I_CIG
    for x in range(CIG_X0, CIG_X0 + 3):        # filter band nearest the lip
        if 0 <= x < W:
            px[x, CIG_Y] = I_BAND

    # ember: brighter and larger on the draw
    px[EMBER_X, CIG_Y] = I_EMB_HI if hot > 0.35 else I_EMB_LO
    if hot > 0.72:
        px[EMBER_X - 1, CIG_Y] = I_EMB_HI
        if CIG_Y - 1 >= 0:
            px[EMBER_X, CIG_Y - 1] = I_EMB_LO

    # ---- smoke rising from the ember
    for p in PUFFS:
        age = (t - p["phase"]) % 1.0
        if age > p["life"]:
            continue
        a = age / p["life"]                    # 0 = born, 1 = gone
        rise = a * 18.0
        sx = EMBER_X + p["drift"] * a + math.sin(a * math.pi * p["freq"]) * p["wob"]
        sy = CIG_Y - 1 - rise
        xi, yi = int(round(sx)), int(round(sy))
        if not (0 <= xi < W and 0 <= yi < H):
            continue
        if a < 0.12:
            lvl = 2
        elif a < 0.45:
            lvl = 3
        elif a < 0.72:
            lvl = 1
        else:
            lvl = 0
        if px[xi, yi] in (I_SKY, I_STAR):      # never draw over the stone
            px[xi, yi] = I_SMOKE + lvl

    frames.append(img)

out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "gifs", "moai-smoking.gif")
frames[0].save(out, save_all=True, append_images=frames[1:],
               duration=int(1000 / FPS), loop=0, optimize=True)

im = Image.open(out)
print("size", im.size, "frames", im.n_frames, "version", im.info.get("version"),
      "bytes", os.path.getsize(out))
nose = max(HEAD, key=lambda y: HEAD[y][1])
print(f"head rows {min(HEAD)}-{max(HEAD)} | nose tip row {nose} x{HEAD[nose][1]} | "
      f"cig y{CIG_Y} x{CIG_X0}-{CIG_X1} ember x{EMBER_X} | "
      f"puffs {len(PUFFS)} | stars {len(STARS)}")
