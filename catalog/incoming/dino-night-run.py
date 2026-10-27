"""Dino night run: a pixel T-rex jogging across a moonlit desert, hopping cacti.

Generator for catalog id `dino-night-run`. Pillow only (no numpy):

    python dino-night-run.py m4 out_m4.gif    # 64x32 master
    python dino-night-run.py s3 out_s3.gif    # native 64x64 (sprites at 2x)

How it works
- The world is a 128 px strip that scrolls left 1 world px per frame, so
  128 frames (8 s at 16 fps) is exactly one lap: a seamless loop by
  construction. The S3 draws the same world at 2x, scrolling 2 px per frame.
- Two cacti per lap. The dino jumps each one on an integer parabola timed
  so its feet clear the cactus top; legs alternate every 3 frames on the
  ground and tuck during the jump.
- Stars twinkle on periods that divide 128, the moon and stars only
  translate, nothing rotates. Hand-built palette, index 0 black, no
  quantiser, so the colours are exactly the ones below.
- Dark by construction: black sky, dim sand line, muted green dino.
"""
import sys

from PIL import Image

FPS = 16
LAP = 128          # world px per loop = frames per loop

PAL = [
    (0, 0, 0),        # 0 black
    (62, 104, 52),    # 1 dino body
    (92, 140, 70),    # 2 dino back highlight
    (0, 0, 0),        # 3 eye (black, separate index for clarity)
    (70, 52, 28),     # 4 ground line
    (34, 26, 14),     # 5 pebbles / dark sand
    (40, 82, 46),     # 6 cactus
    (24, 52, 30),     # 7 cactus shade
    (88, 84, 64),     # 8 moon
    (46, 46, 56),     # 9 star bright
    (20, 20, 28),     # 10 star dim
    (16, 12, 24),     # 11 far dune
]

BODY = [
    "..........########.",
    ".........##########",
    ".........#o########",
    ".........##########",
    ".........##########",
    ".........#####.....",
    ".........########..",
    "#.......#####......",
    "#......######......",
    "##....########.....",
    "###..##########....",
    "###############.#..",
    ".#############.....",
    "..###########......",
    "...#########.......",
    "....#######........",
]
LEGS = {
    "a": [".....###.##........",
          ".....##...##.......",
          ".....#.............",
          ".....##............"],
    "b": [".....###.##........",
          "......#...#........",
          "..........#........",
          "..........##......."],
    "jump": [".....###.##........",
             ".....##...##.......",
             ".....#....#........",
             ".....##...##......."],
}
CACTUS_BIG = [
    "...##...",
    "...##...",
    "#..##...",
    "#..##..#",
    "#..##..#",
    "#######.",
    "...##...",
    "...##...",

]
CACTUS_SMALL = [
    "..#..",
    "#.#..",
    "#.#.#",
    "#####",
    "..#..",
    "..#..",
]
MOON = [
    ".###.",
    "##...",
    "#....",
    "##...",
    ".###.",
]
DINO_X = 6                     # world-screen x of the sprite's left edge
CACTI = ((44, CACTUS_BIG), (108, CACTUS_SMALL))   # world x at frame 0
STARS = ((9, 3, 32), (23, 8, 16), (37, 2, 64), (51, 6, 32), (59, 11, 16), (30, 13, 64), (4, 10, 32))


def jump_height(f):
    """Integer jump height at frame f: a parabola centred where each cactus
    passes under the dino's middle."""
    best = 0
    for cx, spr in CACTI:
        w = len(spr[0])
        # cactus screen x at frame f is (cx - f) mod LAP; its centre meets dino centre (DINO_X + 8)
        meet = (cx + w / 2.0 - (DINO_X + 8)) % LAP
        d = ((f - meet + LAP / 2) % LAP) - LAP / 2
        span = 12.0
        if abs(d) < span:
            t = (d + span) / (2 * span)
            hmax = len(spr) + 2
            best = max(best, int(round(hmax * 4 * t * (1 - t))))
    return best


def blit(px, W, H, spr, x0, y0, s, colours):
    for r, row in enumerate(spr):
        for c, ch in enumerate(row):
            if ch == ".":
                continue
            col = colours(ch, r, c)
            for dy in range(s):
                for dx in range(s):
                    x, y = x0 + c * s + dx, y0 + r * s + dy
                    if 0 <= x < W and 0 <= y < H:
                        px[y * W + x] = col


def render(panel):
    if panel == "m4":
        W, H, s, ground = 64, 32, 1, 31   # bottom row: max headroom for the jump
    else:
        W, H, s, ground = 64, 64, 2, 61   # 2x sprite + 2x jump needs 60 rows
    frames = []
    for f in range(LAP):
        px = [0] * (W * H)
        # stars (sky only), twinkle on periods dividing LAP
        for sx, sy, per in STARS:
            if s == 2:
                sx, sy = sx, sy * 2 + 1
            if sy >= ground - 8:
                continue
            ph = (f * 64 // per) % 64
            px[sy * W + sx] = 9 if ph < 40 else 10
        # moon, fixed
        mx, my = (50, 2) if s == 1 else (46, 4)
        blit(px, W, H, MOON, mx, my, s, lambda ch, r, c: 8)
        # far dune silhouette on the S3, parallax half speed (period 64 world px -> 128 frames)
        if s == 2:
            for x in range(W):
                wx = (x + f) % 128           # 1 screen px / frame = half the ground speed
                h = 3 + (2 if (wx // 16) % 2 else 0) + (1 if (wx // 8) % 3 == 0 else 0)
                for y in range(ground - h, ground):
                    px[y * W + x] = 11
        # ground line and pebbles, scrolling with the world
        for x in range(W):
            wx = (x // s + f) % LAP
            px[ground * W + x] = 4
            for k, (pp, dy) in enumerate(((5, 2), (17, 3), (29, 2), (41, 4), (58, 2), (71, 3), (86, 2), (99, 4), (113, 3))):
                if wx == pp and ground + dy * (1 if s == 1 else 2) - (0 if s == 1 else 1) < H:
                    y = ground + (dy if s == 1 else dy * 2 - 1)
                    if y < H:
                        px[y * W + x] = 5
        # cacti
        for cx, spr in CACTI:
            sxw = ((cx - f) % LAP)
            for wrap in (0, -LAP):
                x0 = (sxw + wrap) * s
                y0 = ground - len(spr) * s
                blit(px, W, H, spr, x0, y0, s, lambda ch, r, c: 7 if c == 0 else 6)
        # dino
        h = jump_height(f)
        legs = LEGS["jump"] if h > 0 else LEGS["a" if (f // 3) % 2 == 0 else "b"]
        spr = BODY + legs
        y0 = ground - len(spr) * s - h * s
        blit(px, W, H, spr, DINO_X * s, y0, s,
             lambda ch, r, c: 3 if ch == "o" else (2 if r == 0 or (r <= 4 and c == 9) else 1))
        im = Image.new("P", (W, H))
        flat = []
        for c in PAL:
            flat += list(c)
        im.putpalette(flat + [0] * (768 - len(flat)))
        im.putdata(px)
        frames.append(im)
    return frames


if __name__ == "__main__":
    panel = sys.argv[1] if len(sys.argv) > 1 else "m4"
    out = sys.argv[2] if len(sys.argv) > 2 else f"dino-night-run_{panel}.gif"
    fr = render(panel)
    fr[0].save(out, save_all=True, append_images=fr[1:], duration=1000 // FPS, loop=0,
               optimize=False, disposal=1)
    print(out, len(fr), "frames")
