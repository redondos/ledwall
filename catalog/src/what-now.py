"""Stick-figure girl on a beach at dusk with a 'WHAT NOW?' thought bubble.

64x32. Text is the subject: hand-drawn 5px glyphs, chunky and high contrast,
filling the top ~19 rows. The figure is small, bottom-left, standing ON the
sand line, looking up at her own thought.

Palette index 0 is reserved for true black (see README gotchas).
"""
from PIL import Image
import math
import os

W, H, N = 64, 32, 24          # 24 frames @ 12fps = 2.0s seamless loop

# ---------------------------------------------------------------- palette
SKY = [(28, 18, 58), (46, 26, 78), (72, 38, 92), (104, 54, 96),
       (140, 74, 92), (176, 100, 88)]          # dusk: deep violet -> warm rose
SAND = [(46, 32, 26), (34, 23, 19), (24, 16, 13)]
FIG = (255, 245, 215)                           # warm off-white silhouette
BUB = (255, 255, 255)                           # bubble outline + text
BUBF = (58, 44, 96)                             # bubble fill: dark, so white text pops
STAR = (255, 250, 225)

pal_colors = [(0, 0, 0)] + SKY + SAND + [FIG, BUB, BUBF, STAR]
I_SKY = 1
I_SAND = 1 + len(SKY)
I_FIG = I_SAND + len(SAND)
I_BUB = I_FIG + 1
I_BUBF = I_BUB + 1
I_STAR = I_BUBF + 1

pal = []
for c in pal_colors:
    pal.extend(c)
pal.extend([0, 0, 0] * (256 - len(pal) // 3))

HORIZON = 25                                    # sand starts here

# ---------------------------------------------------------------- glyphs
# 5px tall, 5px wide. Hand-drawn so they stay legible at 1:1.
GLYPHS = {
    "W": ["X...X", "X...X", "X.X.X", "XX.XX", "X...X"],
    "H": ["X...X", "X...X", "XXXXX", "X...X", "X...X"],
    "A": [".XXX.", "X...X", "XXXXX", "X...X", "X...X"],
    "T": ["XXXXX", "..X..", "..X..", "..X..", "..X.."],
    "N": ["X...X", "XX..X", "X.X.X", "X..XX", "X...X"],
    "O": [".XXX.", "X...X", "X...X", "X...X", ".XXX."],
    "?": [".XXX.", "X...X", "..XX.", ".....", "..X.."],
}
GAP = 1


def text_w(s):
    return sum(len(GLYPHS[c][0]) for c in s) + GAP * (len(s) - 1)


def draw_text(px, s, x0, y0, color):
    x = x0
    for ch in s:
        g = GLYPHS[ch]
        for gy, row in enumerate(g):
            for gx, c in enumerate(row):
                if c == "X":
                    tx, ty = x + gx, y0 + gy
                    if 0 <= tx < W and 0 <= ty < H:
                        px[tx, ty] = color
        x += len(g[0]) + GAP
    return x - GAP


# --- bubble geometry: size the box to the text, THEN center the box on screen.
PAD_X, PAD_TOP, PAD_BOT = 3, 1, 1
L1, L2 = "WHAT", "NOW?"
TW = max(text_w(L1), text_w(L2))                # 23
LINE_GAP = 1
TH = 5 + LINE_GAP + 5                           # two 5px lines

BW = TW + 2 * PAD_X + 2                         # + 2 for the outline columns
BH = TH + PAD_TOP + PAD_BOT + 2
BX0 = (W - BW) // 2
BY0 = 1
BX1 = BX0 + BW - 1
BY1 = BY0 + BH - 1

# center each line inside the box independently
L1X = BX0 + 1 + PAD_X + (TW - text_w(L1)) // 2
L2X = BX0 + 1 + PAD_X + (TW - text_w(L2)) // 2
L1Y = BY0 + 1 + PAD_TOP
L2Y = L1Y + 5 + LINE_GAP

# ---------------------------------------------------------------- figure
# 8 rows, feet resting ON the sand line (last body row == HORIZON).
FIG_X = 7
BODY = [
    "..XX..",   # head
    "..XX..",
    "XXXXXX",   # arms out
    "..XX..",   # torso
    "..XX..",
    ".X..X.",   # legs
    ".X..X.",
    "X....X",   # feet
]
FIG_FEET = HORIZON - 1                          # bottom row rests on top of the sand

STARS = [(4, 3), (57, 2), (61, 8), (3, 13), (59, 15), (2, 19), (62, 21)]


def sky_band(y, phase):
    """Vertical gradient with a slow breathing shimmer."""
    t = y / max(1, HORIZON - 1)
    drift = 0.10 * math.sin(2 * math.pi * (phase + t * 0.7))
    v = min(0.999, max(0.0, t + drift))
    return I_SKY + int(v * len(SKY))


frames = []
for i in range(N):
    phase = i / N                                  # wraps exactly -> seamless
    img = Image.new("P", (W, H), 0)
    img.putpalette(pal)
    px = img.load()

    # sky: flat horizontal bands. NO dithering -- on a 1:1 LED panel ordered
    # dither reads as static/speckle, not as a smooth gradient. Flat bands with
    # a slow drift are what actually look like sky on this hardware.
    for y in range(HORIZON):
        b = min(sky_band(y, phase), I_SKY + len(SKY) - 1)
        for x in range(W):
            px[x, y] = b

    # stars twinkle on the loop cycle
    for si, (sx, sy) in enumerate(STARS):
        if math.sin(2 * math.pi * (phase + si / len(STARS))) > 0.1:
            px[sx, sy] = I_STAR

    # dark sand, banded so it reads as ground not a void
    for y in range(HORIZON, H):
        band = I_SAND + min(len(SAND) - 1, (y - HORIZON) // 3)
        for x in range(W):
            px[x, y] = band
    # dune ripple for texture
    for x in range(W):
        r = HORIZON + 2 + int(1.2 + 1.2 * math.sin(x / 7.0 + phase * 2 * math.pi))
        if HORIZON <= r < H:
            px[x, r] = I_SAND + 2

    # thought bubble: filled box, bright outline, rounded corners
    for y in range(BY0, BY1 + 1):
        for x in range(BX0, BX1 + 1):
            if not (0 <= x < W and 0 <= y < H):
                continue
            if (x in (BX0, BX1)) and (y in (BY0, BY1)):
                continue                            # rounded corners
            edge = x in (BX0, BX1) or y in (BY0, BY1)
            px[x, y] = I_BUB if edge else I_BUBF

    draw_text(px, L1, L1X, L1Y, I_BUB)
    draw_text(px, L2, L2X, L2Y, I_BUB)

    # thought trail: dots rising from her head to the bubble's lower-left
    bob = math.sin(2 * math.pi * phase)
    trail = [(FIG_X + 6, BY1 + 4), (FIG_X + 9, BY1 + 2)]
    for di, (dx, dy) in enumerate(trail):
        yy = dy + (1 if bob > 0.5 else 0)
        if 0 <= dx < W and 0 <= yy < H:
            px[dx, yy] = I_BUB
            if di == 1 and dx + 1 < W:
                px[dx + 1, yy] = I_BUB

    # the girl, breathing (1px bob on the upper body)
    lift = 1 if bob > 0.6 else 0
    for by, row in enumerate(BODY):
        for bx, c in enumerate(row):
            if c == "X":
                tx = FIG_X + bx
                ty = FIG_FEET - (len(BODY) - 1) + by - (lift if by < 3 else 0)
                if 0 <= tx < W and 0 <= ty < H:
                    px[tx, ty] = I_FIG

    frames.append(img)

out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "gifs", "what-now.gif")
frames[0].save(out, save_all=True, append_images=frames[1:],
               duration=83, loop=0, optimize=True)

im = Image.open(out)
print("size", im.size, "frames", im.n_frames, "version", im.info.get("version"),
      "bytes", os.path.getsize(out))
print(f"bubble x{BX0}-{BX1} y{BY0}-{BY1} | {L1}@{L1X} w{text_w(L1)} | "
      f"{L2}@{L2X} w{text_w(L2)} | figure feet y{FIG_FEET} horizon y{HORIZON}")
