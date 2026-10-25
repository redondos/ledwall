"""Sunrise: a slow dawn glow swelling up from a black horizon, 64x32, 6 s seamless loop.

Generator for catalog id `sunrise`. Pillow only (no numpy):

    python sunrise.py [out.gif]

How it works
- Every pixel is a single scalar "heat" h in 0..1, and the GIF palette is one
  32-step warm ramp indexed by heat: index 0 is pure black, then deep red,
  red-orange, amber, and pale gold at the top. Low heat is dim *and* red, high
  heat is brighter *and* golder, so colour and level can never disagree and no
  dithering or quantiser is involved.
- The dawn is a phase p = (1 - cos(2 pi t / 6 s)) / 2: 0 at the loop seam,
  1 at 3 s, back to 0 at 6 s. A ramp would jump at the seam; a raised cosine
  is a seamless swell. At p = 0 the sky is a faint red smear on the horizon;
  at p = 1 the glow reaches ~2/3 up the panel, amber over the centre, and a
  pale-gold sun cap breaks the horizon.
- Glow: h = strength(p) * exp(-height / reach(p)) * a broad centre bump, so it
  is brightest low and in the middle. The horizon row (y = 24) gets its own
  brighter line that rises with p. Ground (rows 25-31) is black.
- Two thin cloud bands darken the glow. They translate sideways one full
  32 px period per loop (integer cycles, so the seam is invisible) and never
  rotate; their lower edges catch a little light near the peak.
- Darkness: the ramp's peak is capped (pale gold ~(235, 200, 120)) and the
  upper sky stays black, so mean luma is in the low tens at the brightest
  frame and a few at the seam.
"""
import math
import sys

from PIL import Image

W, H = 64, 32
FPS = 25
SECONDS = 6.0
N = int(FPS * SECONDS)          # 150 frames, 40 ms each
LEVELS = 32                     # palette size; index 0 black
HY = 24                         # horizon row
CX = 31.5                       # sun / glow centre

# heat -> colour anchors (u, (r, g, b))
ANCHORS = [
    (0.00, (0, 0, 0)),
    (0.18, (34, 2, 1)),        # deep red
    (0.40, (100, 14, 3)),      # red
    (0.60, (160, 50, 6)),      # red-orange
    (0.80, (205, 120, 20)),    # amber
    (1.00, (235, 200, 120)),   # pale gold
]


def ramp(u):
    for (u0, c0), (u1, c1) in zip(ANCHORS, ANCHORS[1:]):
        if u <= u1:
            f = (u - u0) / (u1 - u0)
            return tuple(int(round(a + (b - a) * f)) for a, b in zip(c0, c1))
    return ANCHORS[-1][1]


def palette():
    pal = []
    for i in range(LEVELS):
        pal.extend(ramp(i / (LEVELS - 1)))
    return pal + [0, 0, 0] * (256 - LEVELS)


def cloud(x, y, shift, yc, thick, seed):
    """Wisp density 0..1 for a band centred on row yc; period 32 px in x."""
    dy = (y - yc) / thick
    band = math.exp(-dy * dy)
    xs = (x + shift) * 2 * math.pi / 32.0
    w = 0.55 + 0.30 * math.sin(xs + seed) + 0.20 * math.sin(2 * xs + 1.7 * seed)
    return max(0.0, min(1.0, band * w))


def heat(x, y, p, shift):
    if y > HY:
        return 0.0
    centre = 0.45 + 0.55 * math.exp(-((x - CX) / 20.0) ** 2)
    if y == HY:
        return min(1.0, (0.30 + 0.45 * p) * (0.55 + 0.45 * centre) + 0.25 * p * centre)
    d = HY - y
    reach = 2.5 + 7.5 * p
    strength = 0.42 + 0.40 * p
    h = strength * math.exp(-d / reach) * centre
    # sun cap: disc of radius 4.5 whose centre rises from 5 below to 1 below the horizon
    sy = HY + 5.0 - 4.0 * p
    r = math.hypot(x - CX, (y - sy) * 1.1)
    if r < 4.5:
        h = max(h, 0.80 + 0.20 * (1 - r / 4.5))
    elif r < 6.0:
        h = max(h, (0.80 * (6.0 - r) / 1.5) * p)
    # clouds: darken, with a faint lit underside near the peak
    for yc, thick, seed, sh in ((17.0, 1.3, 0.0, shift), (11.0, 1.0, 2.3, -shift)):
        c = cloud(x, y, sh, yc, thick, seed)
        h *= 1.0 - 0.75 * c
        if y > yc:
            h += 0.10 * p * c
    return max(0.0, min(1.0, h))


def render():
    frames = []
    pal = palette()
    for f in range(N):
        t = f / N
        p = 0.5 - 0.5 * math.cos(2 * math.pi * t)
        shift = 32.0 * t
        im = Image.new("P", (W, H), 0)
        im.putpalette(pal)
        px = im.load()
        for y in range(H):
            for x in range(W):
                px[x, y] = int(round(heat(x, y, p, shift) * (LEVELS - 1)))
        frames.append(im)
    return frames


def main(out="sunrise.gif"):
    frames = render()
    frames[0].save(out, save_all=True, append_images=frames[1:], duration=1000 // FPS,
                   loop=0, optimize=False, disposal=1)
    return out


if __name__ == "__main__":
    print(main(*sys.argv[1:]))
