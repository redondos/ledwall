"""La Palma - a palm tree swaying in the wind beside a spinning vinyl record.

64x32 landscape. Two subjects, so each gets half the panel and neither may
bleed into the other:

    x  0..30   palm tree over sand, sunset sky
    x 32..63   vinyl record, spinning

Design notes for this panel size:

- The record is the hard part. At r=13 a "record" is basically a dark disc,
  and the only cue that says *vinyl* is the CONCENTRIC GROOVES plus a bright
  off-centre specular highlight that sweeps as it turns. Radial spokes read as
  a pie chart, not a record - draw rings, and let a single highlight arc do
  the spinning. The label must be a solid contrasting circle with a visible
  spindle hole punched to true black.
- The palm trunk must CURVE. A straight line reads as a pole. Sway is applied
  as f*f (quadratic in height) so the base stays planted and the crown moves.
- Fronds droop under gravity: each is a short arc whose tip falls faster than
  its root. Straight fronds read as a starburst/sun.
- Everything cycles on phase = 2*pi*i/N so the loop seams exactly.

Palette index 0 is reserved for true black (see led-webapp README gotchas).
"""
import math
import os

from PIL import Image

W, H, N = 64, 32, 30          # 30 frames @ 15fps = 2.0s seamless loop
FPS = 15

# ---------------------------------------------------------------- palette
SKY = [(24, 20, 56), (44, 30, 78), (78, 42, 88), (122, 58, 84),
       (170, 82, 76), (214, 116, 68)]        # dusk, dark at top -> hot at horizon
SAND = [(196, 150, 92), (150, 112, 68), (108, 78, 46)]
TRUNK = [(96, 62, 34), (140, 96, 52)]        # shadow / lit side
FROND = [(22, 96, 52), (44, 150, 74), (86, 200, 104)]   # dark / mid / rim-lit
VINYL = [(16, 16, 20), (34, 34, 42)]         # disc body, groove
SHEEN = (206, 214, 235)                      # specular sweep on the grooves
LABEL = (208, 58, 66)
LABEL_HI = (240, 128, 96)
COCO = (74, 48, 26)
SUN = (255, 214, 130)

pal_colors = ([(0, 0, 0)] + SKY + SAND + TRUNK + FROND + VINYL
              + [SHEEN, LABEL, LABEL_HI, COCO, SUN])

i = 1
I_SKY = i;    i += len(SKY)
I_SAND = i;   i += len(SAND)
I_TRUNK = i;  i += len(TRUNK)
I_FROND = i;  i += len(FROND)
I_VINYL = i;  i += len(VINYL)
I_SHEEN = i;  i += 1
I_LABEL = i;  i += 1
I_LABEL_HI = i; i += 1
I_COCO = i;   i += 1
I_SUN = i;    i += 1

pal = []
for c in pal_colors:
    pal.extend(c)
pal.extend([0, 0, 0] * (256 - len(pal) // 3))

HORIZON = 26                  # sand starts here
PALM_X = 13                   # trunk base
REC_CX, REC_CY, REC_R = 46, 15, 13


def put(px, x, y, idx):
    """Bounds-checked plot."""
    x, y = int(round(x)), int(round(y))
    if 0 <= x < W and 0 <= y < H:
        px[x, y] = idx


def thick(px, x, y, idx):
    """2px-wide dab, for the trunk."""
    put(px, x, y, idx)
    put(px, x + 1, y, idx)


frames = []
for fi in range(N):
    ph = 2 * math.pi * fi / N            # seamless phase

    img = Image.new("P", (W, H), I_SKY)
    img.putpalette(pal)
    px = img.load()

    # ------------------------------------------------------------ sky
    # Banded gradient: darkest at top, hottest just above the horizon.
    for y in range(HORIZON):
        band = int(len(SKY) * y / HORIZON)
        for x in range(W):
            px[x, y] = I_SKY + min(len(SKY) - 1, band)

    # Low sun, half-sunk at the horizon. Placed at x=31 in the gap BETWEEN the
    # palm and the record: at x=46 it sat entirely behind the disc and never
    # showed a single pixel.
    sx, sy, sr = 31, HORIZON - 1, 5
    for y in range(sy - sr, sy + 1):
        for x in range(sx - sr, sx + sr + 1):
            if (x - sx) ** 2 + ((y - sy) * 1.15) ** 2 <= sr * sr:
                put(px, x, y, I_SUN)

    # ------------------------------------------------------------ sand
    for y in range(HORIZON, H):
        band = min(len(SAND) - 1, (y - HORIZON) * len(SAND) // (H - HORIZON))
        for x in range(W):
            px[x, y] = I_SAND + band

    # ------------------------------------------------------- palm trunk
    base_y = HORIZON + 1
    top_y = 7
    sway = math.sin(ph) * 2.6            # the wind
    # Sample the trunk per SCANLINE, not by arc length: stepping along the
    # curve in 15 chunks left gaps, so the trunk came out as a dotted line.
    # One dab per y guarantees a continuous stroke.
    pts = []
    for y in range(base_y, top_y - 1, -1):
        f = (base_y - y) / float(base_y - top_y)
        x = PALM_X + sway * f * f + f * 3.2
        pts.append((x, y))
    for k, (x, y) in enumerate(pts):
        lit = I_TRUNK + (1 if k % 3 else 0)     # banded, reads as ridged bark
        thick(px, x, y, lit)
    tx, ty = pts[-1]

    # ------------------------------------------------------- palm fronds
    # Six fronds radiating from the crown. Angles are chosen explicitly rather
    # than by an even fan: an even fan puts fronds straight up and straight
    # down, which reads as a starburst. Real palms droop, so every frond
    # starts out sideways-and-up and falls.
    #
    # PALM_MAX_X clamps the crown to its half of the panel - fronds that run
    # past x=30 collide with the record and the whole thing turns to soup.
    PALM_MAX_X = 30
    FROND_ANGLES = (-2.75, -2.25, -1.75, -0.95, -0.45, 0.10)
    for k, a0 in enumerate(FROND_ANGLES):
        flut = math.sin(ph + k * 1.05) * 0.16
        a = a0 + flut
        L = 10 if k % 2 == 0 else 8
        outward = 1.0 if math.cos(a) >= 0 else -1.0
        for s in range(1, L + 1):
            f = s / L
            ang = a + f * 0.70 * outward        # curve away from the crown
            fx = tx + math.cos(ang) * s
            fy = ty + math.sin(ang) * s * 0.62 + f * f * 4.0   # gravity droop
            if fx > PALM_MAX_X:
                break
            idx = I_FROND + (2 if f > 0.70 else (1 if s > 2 else 0))
            put(px, fx, fy, idx)
            # thicken the inner third so fronds are fans, not hairlines
            if s <= max(3, L // 3):
                put(px, fx, fy + 1, I_FROND + 0)

    # coconuts under the crown
    put(px, tx - 1, ty + 2, I_COCO)
    put(px, tx + 2, ty + 3, I_COCO)

    # ------------------------------------------------------ vinyl record
    # Grooves are drawn as a FEW discrete rings, not `int(d) % 2` on every
    # radius: alternating every single pixel-ring turns a 26px disc into
    # checkerboard dither noise that reads as static, not vinyl (verified by
    # dumping the pixels). Three rings at fixed radii is legible at this size.
    # The disc is squashed vertically (the panel is 64x32, so a circle in
    # pixel space is a wide ellipse on the wall - we WANT a circle on the
    # wall, and the panel's pixels are square, so keep it circular here).
    #
    # Grooves: compare against ROUNDED distance. Testing `abs(d-g) < 0.6` on
    # the raw float scattered hits into diagonal spokes that read as a
    # dartboard. `round(d) == g` gives clean closed rings.
    GROOVES = (6, 8, 10, 12)
    LABEL_R = 3                          # small: a 4px label ate the grooves
    spin = -ph * 2.0                     # 2 turns per loop, clockwise
    for y in range(REC_CY - REC_R, REC_CY + REC_R + 1):
        for x in range(REC_CX - REC_R, REC_CX + REC_R + 1):
            dx, dy = x - REC_CX, y - REC_CY
            d = math.hypot(dx, dy)
            if d > REC_R:
                continue
            rd = int(round(d))

            if rd <= LABEL_R:
                idx = I_LABEL
            else:
                idx = I_VINYL + (1 if rd in GROOVES else 0)
                # Specular sheen: two lobes 180 apart sweep as the disc turns.
                ang = math.atan2(dy, dx)
                rel = (ang - spin) % (2 * math.pi)
                for lobe in (0.0, math.pi):
                    delta = abs(((rel - lobe + math.pi) % (2 * math.pi))
                                - math.pi)
                    if delta < 0.26 and LABEL_R < d <= REC_R - 1:
                        idx = I_SHEEN
            put(px, x, y, idx)

    # A highlight pip on the label, so the spin is legible at the centre too.
    put(px, REC_CX + math.cos(spin) * 2.0,
        REC_CY + math.sin(spin) * 2.0, I_LABEL_HI)
    put(px, REC_CX, REC_CY, 0)           # spindle hole, true black

    frames.append(img)

out = "/opt/data/led-patterns/gifs/la-palma.gif"
os.makedirs(os.path.dirname(out), exist_ok=True)
frames[0].save(out, save_all=True, append_images=frames[1:],
               duration=int(1000 / FPS), loop=0, optimize=True)
print("wrote", out, os.path.getsize(out), "bytes", len(frames), "frames")
