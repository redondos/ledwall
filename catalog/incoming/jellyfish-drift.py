"""Jellyfish drift: two bioluminescent jellyfish pulsing slowly upward through black water.

Generator for catalog id `jellyfish-drift`. Pillow only (no numpy):

    python jellyfish-drift.py m4 out_m4.gif    # 64x32 master (the big screen)
    python jellyfish-drift.py s3 out_s3.gif    # native 64x64 (not row-doubled)

How it works
- Everything is a function of t in [0, LOOP), and every motion completes a
  whole number of cycles per loop, so frame LOOP would equal frame 0: the
  seam is exact by construction, not cross-faded.
- The water wraps vertically with period P = panel height + one jellyfish
  (bell top to tentacle tip + glow). Each jellyfish rises exactly P px per
  loop, so it leaves through the top fully before it re-enters at the bottom.
  The second one is half a period behind, so the panel is never empty.
- Jet propulsion: the bell contracts PULSES times per loop. Rise speed is
  v = P/LOOP * (1 - 0.7 cos phi), always positive, peaking on the
  contraction, so it surges and coasts instead of sliding at constant speed.
  The bell narrows and lengthens on the stroke.
- Tentacles hang below and carry a travelling sine wave; a bead of light
  runs down them after each stroke (the bioluminescence).
- Drawn 4x supersampled with a Gaussian glow layer, box-downsampled, then
  floored (channels < 7 -> 0) so the water is pure black, and mapped to one
  shared 32-colour palette with index 0 black, no dithering.
- Sideways sway is sub-pixel translation only; nothing rotates.
"""
import math
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter

FPS = 20
LOOP = 12.0               # seconds
PULSES = 6                # bell strokes per loop (one every 2 s)
SS = 4                    # supersampling
FLOOR = 7                 # channel values below this become black
COLOURS = 32


def geometry(panel):
    if panel == "m4":
        return 64, 32, 1.0
    return 64, 64, 1.6     # native square render, jellies drawn 1.6x


def jelly(d, glow, cx, top, s, phi, hue, dim):
    """Draw one jellyfish at supersampled coords. cx, top in panel px."""
    c = ((1 - math.cos(phi)) / 2) ** 2            # contraction 0..1, sharp at the stroke
    bw = (12.0 - 3.0 * c) * s                       # bell width
    bh = (4.0 + 1.5 * c) * s                        # bell height
    k = SS
    x0, x1 = (cx - bw / 2) * k, (cx + bw / 2) * k
    y0, y1 = top * k, (top + 2 * bh) * k
    rim, body, tent, bead = hue
    sc = lambda col, a: tuple(int(v * a * dim) for v in col)
    flash = 0.75 + 0.25 * c
    # bell: faint translucent dome, brighter rim
    d.chord([x0, y0, x1, y1], 180, 360, fill=sc(body, flash))
    d.arc([x0, y0, x1, y1], 180, 360, fill=sc(rim, flash), width=k)
    glow.arc([x0, y0, x1, y1], 180, 360, fill=sc(rim, 0.6 * flash), width=2 * k)   # halo on the rim only
    base = top + bh
    d.line([x0, base * k, x1, base * k], fill=sc(rim, 0.8 * flash), width=k)
    # tentacles
    L = 14.0 * s
    n = 5
    bead_pos = ((phi / (2 * math.pi)) % 1.0)        # 0..1 along the tentacle after each stroke
    for i in range(n):
        u = (i + 0.5) / n
        ax = cx + (u - 0.5) * (bw / s - 2.0) * s
        pts = []
        steps = 14
        for j in range(steps + 1):
            q = j / steps
            sway = (0.6 + 1.6 * q) * s * math.sin(phi - 5.0 * q + 1.7 * i)
            pts.append(((ax + sway) * k, (base + q * L * (1.0 - 0.15 * c)) * k))
        for j in range(steps):
            q = j / steps
            a = (1.0 - q) * 0.95
            hb = math.exp(-((q - bead_pos) / 0.09) ** 2)
            col = tuple(min(255, int(tv * a + bv * hb * 0.9)) for tv, bv in zip(tent, bead))
            d.line([pts[j], pts[j + 1]], fill=sc(col, 1.0), width=k)
            if hb > 0.2:
                glow.line([pts[j], pts[j + 1]], fill=sc(bead, 0.6 * hb), width=2 * k)
    # two short oral arms, brighter, in the middle
    for side in (-1, 1):
        ax = cx + side * 0.9 * s
        pts = [((ax + side * 0.7 * s * math.sin(phi - 3 * q)) * k, (base + q * 6 * s) * k)
               for q in (0, 0.25, 0.5, 0.75, 1.0)]
        d.line(pts, fill=sc(rim, 0.55 * flash), width=k)


# (rim, bell body, tentacle, travelling bead)
CYAN = ((70, 200, 210), (6, 22, 30), (30, 110, 140), (150, 90, 210))
VIOLET = ((120, 80, 200), (14, 8, 28), (70, 50, 140), (60, 170, 200))
JELLIES = (  # x centre, phase offset in loop fractions, pulse offset, colours, dim, size
    (22.0, 0.0, 0.0, CYAN, 1.0, 1.0),
    (44.0, 0.5, 2.1, VIOLET, 0.75, 0.8),
)
SNOW = ((5, 0.10), (13, 0.62), (31, 0.35), (38, 0.84), (51, 0.21), (58, 0.55), (27, 0.93), (47, 0.47))


def frame(t, panel):
    W, H, s = geometry(panel)
    k = SS
    img = Image.new("RGB", (W * k, H * k))
    glow = Image.new("RGB", (W * k, H * k))
    d, g = ImageDraw.Draw(img), ImageDraw.Draw(glow)
    tau = t / LOOP
    # marine snow: faint specks sinking one panel height per loop (parallax against the rise)
    for sx, off in SNOW:
        y = ((tau + off) % 1.0) * (H + 2) - 1
        x = sx + 0.8 * math.sin(2 * math.pi * (tau * 2 + off))
        d.ellipse([(x - 0.35) * k, (y - 0.35) * k, (x + 0.35) * k, (y + 0.35) * k], fill=(26, 40, 48))
    for x, off, poff, hue, dim, size in JELLIES:
        ss = s * size
        span = (4.0 + 1.5 + 14.0 + 2.0) * ss                 # bell + tentacles + glow margin
        P = H + span
        phi = 2 * math.pi * PULSES * tau + poff
        rise = P * tau - 0.7 * P / (2 * math.pi * PULSES) * math.sin(phi) \
            + 0.7 * P / (2 * math.pi * PULSES) * math.sin(poff)
        top = H - ((rise + off * P) % P)                   # top of bell, wraps with period P
        cx = x + 1.5 * math.sin(2 * math.pi * tau + 3 * off)
        for wrap in (0.0, P):
            if -span < top + wrap < H:
                jelly(d, g, cx, top + wrap, ss, phi, hue, dim)
    glow = glow.filter(ImageFilter.GaussianBlur(2.2 * k))
    img = ImageChops.add(img, glow)
    img = img.resize((W, H), Image.BOX)
    return img.point(lambda v: 0 if v < FLOOR else v)


def render(panel):
    n = int(round(LOOP * FPS))
    rgb = [frame(i / FPS, panel) for i in range(n)]
    # one shared palette: index 0 black, 31 colours from a sample of all frames
    W, H = rgb[0].size
    sheet = Image.new("RGB", (W, H * len(rgb[::6])))
    for i, f in enumerate(rgb[::6]):
        sheet.paste(f, (0, i * H))
    q = sheet.quantize(COLOURS - 1, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    pal = [0, 0, 0] + q.getpalette()[: 3 * (COLOURS - 1)]
    palimg = Image.new("P", (1, 1))
    palimg.putpalette(pal + [0] * (768 - len(pal)))
    return [f.quantize(palette=palimg, dither=Image.Dither.NONE) for f in rgb]


if __name__ == "__main__":
    panel = sys.argv[1] if len(sys.argv) > 1 else "m4"
    out = sys.argv[2] if len(sys.argv) > 2 else f"jellyfish-drift_{panel}.gif"
    fr = render(panel)
    fr[0].save(out, save_all=True, append_images=fr[1:], duration=int(round(1000 / FPS)),
               loop=0, optimize=True, disposal=1)   # cropped deltas, like the existing M4 slots
    print(out, len(fr), "frames")
