"""Claude walks off a cliff. 64x32, seamless loop.

The subject is Anthropic's "starburst" mark -- the asterisk/sunburst glyph in
their clay-orange (#D97757) -- given little legs so it can walk. It strolls
right along a cliff top, steps into empty air, keeps walking for a beat
(cartoon hang time), notices, flails, then plummets past the bottom of the
panel. It re-enters from the left and the whole thing repeats.

Design notes for whoever tweaks this later:

* 64x32 is TINY. The starburst is 11px across and that is already near the
  floor of legibility -- 6 spokes at 3px stroke. Do not add a 7th spoke or
  shrink it; it turns to mush.
* The loop is a single modulo cycle over `i/N`, so frame N-1 flows into
  frame 0 with no snap. The character is off-panel (fallen past y=32) for
  the last ~8 frames, which is what makes the seam invisible.
* Cliff is drawn as a solid dark-slate block with a lighter top edge so the
  silhouette reads instantly at this size. The gap is the right 40% of the
  panel.
* Palette is hand-built and small (well under 64) so the GIF stays tiny.
  Index 0 is the sky and MUST stay dark or the panel glares at night.
"""
import math
import os

from PIL import Image, ImageDraw

W, H, N, FPS = 64, 32, 48, 16
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "..", "gifs", "claude-cliff.gif")

# ---------------------------------------------------------------- palette --
SKY_TOP = (10, 10, 22)
SKY_BOT = (34, 24, 40)
ROCK = (58, 54, 66)
ROCK_LIP = (96, 90, 104)
ROCK_DARK = (30, 28, 38)
CLAUDE = (217, 119, 87)      # Anthropic clay orange #D97757
CLAUDE_HI = (240, 160, 130)
STAR = (70, 66, 84)

PAL = [SKY_TOP, SKY_BOT, ROCK, ROCK_LIP, ROCK_DARK, CLAUDE, CLAUDE_HI, STAR]
FLAT = []
for c in PAL:
    FLAT += list(c)
FLAT += [0] * (256 * 3 - len(FLAT))
I_SKYT, I_SKYB, I_ROCK, I_LIP, I_DARK, I_C, I_CHI, I_STAR = range(8)

CLIFF_X = 26          # where the ground ends and the void begins
GROUND_Y = 22         # top surface of the cliff

# A few fixed stars so the sky is not dead flat.
STARS = [(4, 3), (13, 7), (21, 2), (35, 5), (44, 3), (52, 8), (59, 4), (30, 10)]


# Anthropic's starburst, hand-authored as an 11x11 sprite.
#
# WHY A HARD-CODED SPRITE instead of trigonometry: I tried three procedural
# versions (line width=2, line width=1, point-plotted rays) and every one of
# them looked lopsided, because a 6-fold radial mark simply does not have a
# symmetric rasterisation on an 11px grid -- and rotating it made each frame
# lopsided in a *different* way, so the character shimmered while it walked.
# Anthropic's mark is a fixed logo, not a spinning pinwheel, so drawing it
# once by hand is both more accurate and more legible. Do not "improve" this
# back into a loop.
#
# 'O' = clay orange, '@' = highlight core, '.' = transparent.
STARBURST = [
    ".....O.....",
    ".....O.....",
    "..O..O..O..",
    "...O.O.O...",
    "....OOO....",
    "OOO..@..OOO",
    "....OOO....",
    "...O.O.O...",
    "..O..O..O..",
    ".....O.....",
    ".....O.....",
]
SPR_W = len(STARBURST[0])
SPR_H = len(STARBURST)


def starburst(img, cx, cy, color, hicolor, flip=False):
    """Stamp the mark centred on (cx, cy).

    Writes pixels directly so it always paints over the sky gradient; the
    horizon band used to slice the character in half. `flip` mirrors it
    vertically, which is how the tumble during the fall is done -- a cheap
    2-state flip reads far better at 11px than a real rotation.
    """
    px = img.load()
    W_, H_ = img.size
    for ry, row in enumerate(STARBURST):
        sy = SPR_H - 1 - ry if flip else ry
        for rx, ch in enumerate(row):
            if ch == ".":
                continue
            x = cx + rx - SPR_W // 2
            y = cy + sy - SPR_H // 2
            if 0 <= x < W_ and 0 <= y < H_:
                px[x, y] = hicolor if ch == "@" else color


def legs(d, cx, cy, r, swing, color, foot_y):
    """Two stick legs with an alternating gait, ending exactly at `foot_y`.

    Feet are pinned to an explicit y rather than `cy + r + 4`: with the body
    centred at GROUND_Y - r - 2 the old formula put the feet 2px BELOW the
    cliff surface, so it waded through the rock instead of walking on it.
    """
    hy = cy + r - 1
    for side in (-1, 1):
        d.line([cx + side * 2, hy, cx + side * 2 + swing * side, foot_y],
               fill=color, width=1)


frames = []
for i in range(N):
    t = i / N
    img = Image.new("P", (W, H), I_SKYT)
    img.putpalette(FLAT)
    d = ImageDraw.Draw(img)

    # sky gradient (two bands is enough at this size) + stars
    d.rectangle([0, 14, W, H], fill=I_SKYB)
    for sx, sy in STARS:
        d.point((sx, sy), fill=I_STAR)

    # ---- cliff -------------------------------------------------------------
    d.rectangle([0, GROUND_Y, CLIFF_X, H], fill=I_ROCK)
    d.line([0, GROUND_Y, CLIFF_X, GROUND_Y], fill=I_LIP)
    d.line([CLIFF_X, GROUND_Y, CLIFF_X, H], fill=I_LIP)
    # a couple of strata so the rock is not a flat slab
    d.line([0, GROUND_Y + 4, CLIFF_X - 3, GROUND_Y + 4], fill=I_DARK)
    d.line([0, GROUND_Y + 7, CLIFF_X - 6, GROUND_Y + 7], fill=I_DARK)

    # ---- Claude ------------------------------------------------------------
    # Timeline over the loop:
    #   t < .46  walking right along the cliff top
    #   t < .58  out over the void, still walking (hasn't looked down)
    #   t < .66  the realisation -- stops, wobbles
    #   else     falls, accelerating, off the bottom
    r = 5
    walk_end = 0.46
    hang_end = 0.58
    oops_end = 0.66

    body_y = GROUND_Y - r - 3          # feet land exactly on GROUND_Y
    if t < walk_end:
        # strolling along the cliff top, oblivious
        x = 2 + (t / walk_end) * 36
        swing = int(round(2 * math.sin(t * N * 0.9)))
        legs(d, round(x), body_y, r, swing, I_C, GROUND_Y - 1)
        starburst(img, round(x), body_y, I_C, I_CHI)
    elif t < hang_end:
        # OVER THE VOID, still walking. This beat is the whole joke, so it
        # gets real screen time: it must be obvious the ground ended and the
        # character has not noticed. Legs keep striding on nothing.
        f = (t - walk_end) / (hang_end - walk_end)
        x = 38 + f * 8
        swing = int(round(2 * math.sin(t * N * 0.9)))
        legs(d, round(x), body_y, r, swing, I_C, GROUND_Y - 1)
        starburst(img, round(x), body_y, I_C, I_CHI)
    elif t < oops_end:
        # the realisation: a startled bob and splayed legs, one held beat
        x = 46
        bob = int(round(math.sin((t - hang_end) * 90) * 1.5))
        legs(d, x, body_y + bob, r, 4, I_C, GROUND_Y + 1)
        starburst(img, x, body_y + bob, I_C, I_CHI)
    else:
        # fall: quadratic so it accelerates like gravity. Must clear the
        # bottom before the last frame or the loop seam is a visible
        # teleport. `flip` alternates to read as tumbling.
        f = (t - oops_end) / (1.0 - oops_end)
        x = 46 + f * 5
        y = body_y + f * f * 58
        legs(d, round(x), round(y), r, -4, I_C, round(y) + r + 3)
        starburst(img, round(x), round(y), I_C, I_CHI, flip=(i % 4 < 2))

    frames.append(img)

os.makedirs(os.path.dirname(OUT), exist_ok=True)
# NOTE ON FRAME COUNT -- I got this wrong twice before checking properly.
#
# The file contains FEWER frames than N and that is correct. Pillow collapses
# runs of byte-identical consecutive frames into one frame with a longer delay.
# Once Claude has fallen past the bottom of the panel the remaining frames are
# all identical empty sky, so they merge. Total wall-clock duration is
# unchanged.
#
# I first blamed `optimize=True`, then blamed the encoder coalescing
# "near-duplicates" and added `disposal=2` to fight it. Both were wrong: I
# hashed the in-memory frames and found N-`unique` genuinely identical ones.
# Diagnose before theorising.
#
# That empty tail is deliberate -- it is the beat of held silence after the
# fall that makes the loop feel intentional instead of abrupt. So the assert
# checks UNIQUE frames, which is the number that is actually under our control.
_unique = len({f.tobytes() for f in frames})
frames[0].save(OUT, save_all=True, append_images=frames[1:],
               duration=int(1000 / FPS), loop=0, optimize=False)

_check = Image.open(OUT)
assert _check.n_frames == _unique, (
    f"unexpected frame loss: {_unique} unique frames built, "
    f"file has {_check.n_frames}")
assert _check.n_frames >= 40, f"animation too short: {_check.n_frames}"
print(OUT, os.path.getsize(OUT), "bytes", len(frames), "frames")
