#!/usr/bin/env python3
"""disco-ball - a mirrored ball spinning, throwing pink/purple light at you.

64x32, seamless loop.

Design notes / lessons baked in:

  * BEAM WIDTH IS PERPENDICULAR DISTANCE, NOT ANGLE. A constant angular
    half-width makes a ray that is ~2px wide near the ball but ~12px wide at
    the panel edge, so the near-horizontal beams merge into a solid wall of
    colour across the middle rows. Measuring the pixel's perpendicular
    distance to the ray line keeps every beam a constant few px wide, which
    is what actually reads as a "shaft of light" on a 64px panel.

  * Beams are drawn only in FRONT of the ray origin (dot > 0), otherwise each
    ray also paints its mirror image out the far side.

  * The ball is a sphere of facets. Rotation is faked by scrolling the facet
    grid's longitude with frame phase; brightness = key light + a per-facet
    sparkle that flares on its own schedule. At 17px across, the eye tracks
    the twinkle pattern, not the geometry, so this reads as "spinning".

  * Palette: index 0 MUST be black (skill rule) - Image.new("P") fills with
    index 0, and if that is a real colour the background floods the panel.
    Real colours start at index 1. Under 64 colours total.

Seamlessness: every animated quantity is sin/cos/modulo of i/N, so frame N-1
flows into frame 0 exactly.
"""
import math
import os

from PIL import Image

W, H, N = 64, 32, 30          # 30 frames @ 15fps = 2.0s loop
FPS = 15
OUT = "/opt/data/led-patterns/gifs/disco-ball.gif"

CX, CY = 32.0, 12.5           # ball centre (above middle: it hangs)
R = 8.0                       # ball radius

N_BEAMS = 8                   # rays thrown outward
BEAM_W = 1.35                 # beam half-width in PIXELS at the ball
BEAM_SPREAD = 0.018           # widening per px - keep SMALL. At 0.055 a beam
                              # is 3.3px wide at the panel edge, and the two
                              # near-horizontal rays smear into solid bars
                              # across the middle rows.


# ---------------------------------------------------------------- palette ---
# index 0 = black (reserved). Then two ramps.
BEAM_RAMP = [                 # dim purple -> hot pink, for the light beams
    (16, 4, 28), (26, 6, 44), (38, 8, 62), (52, 10, 84),
    (68, 13, 104), (86, 16, 126), (106, 20, 146), (128, 25, 162),
    (150, 31, 174), (174, 38, 184), (198, 47, 192), (220, 60, 200),
    (238, 80, 210), (248, 108, 222), (253, 142, 234), (255, 180, 246),
]
FACET_RAMP = [                # ball facets: deep magenta -> white-hot
    (24, 8, 32), (44, 13, 54), (68, 19, 80), (94, 25, 106),
    (122, 33, 132), (150, 43, 156), (178, 55, 176), (204, 70, 194),
    (224, 94, 208), (238, 122, 222), (247, 152, 234), (252, 182, 243),
    (255, 208, 249), (255, 230, 252), (255, 245, 254), (255, 255, 255),
]
BEAM0 = 1
FACET0 = BEAM0 + len(BEAM_RAMP)
NCOL = FACET0 + len(FACET_RAMP)

PALETTE = [0, 0, 0]
for r, g, b in BEAM_RAMP:
    PALETTE += [r, g, b]
for r, g, b in FACET_RAMP:
    PALETTE += [r, g, b]
PALETTE += [0] * (256 * 3 - len(PALETTE))


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def beam_idx(t):
    return BEAM0 + int(clamp(t, 0.0, 1.0) * (len(BEAM_RAMP) - 1) + 0.5)


def facet_idx(t):
    return FACET0 + int(clamp(t, 0.0, 1.0) * (len(FACET_RAMP) - 1) + 0.5)


def render_frame(i):
    phase = i / N                     # 0..1, wraps exactly
    spin = phase * 2.0 * math.pi      # ball rotation
    px = [0] * (W * H)

    # Room "breathes" with the light. One full cycle per loop => seamless.
    pulse = 0.74 + 0.26 * math.sin(phase * 2.0 * math.pi)

    # Precompute this frame's ray directions.
    rays = []
    for b in range(N_BEAMS):
        ba = spin + b * (2.0 * math.pi / N_BEAMS)
        rays.append((math.cos(ba), math.sin(ba)))

    # ------------------------------------------------------------- beams ---
    for y in range(H):
        dy = y - CY
        for x in range(W):
            dx = x - CX
            dist = math.hypot(dx, dy)
            if dist < R - 0.5:
                continue                        # inside the ball

            best = 0.0
            for rx, ry in rays:
                along = dx * rx + dy * ry        # distance along the ray
                if along <= 0.0:
                    continue                    # behind the origin
                perp = abs(dx * ry - dy * rx)    # perpendicular distance
                halfw = BEAM_W + along * BEAM_SPREAD
                if perp < halfw:
                    edge = 1.0 - (perp / halfw) ** 2
                    # bright at the ball, fading out - but still reaching the
                    # edges so the light washes over the viewer. Squared so
                    # the tail dims fast instead of ending in a hard bar.
                    falloff = clamp(1.06 - along / 34.0, 0.0, 1.0) ** 2
                    v = edge * falloff
                    if v > best:
                        best = v

            # ambient glow hugging the ball
            glow = clamp((R + 11.0 - dist) / 26.0, 0.0, 1.0) ** 2 * 0.34

            t = (best * 1.0 + glow) * pulse
            if t > 0.05:
                px[y * W + x] = beam_idx(t)

    # ------------------------------------------------------- hanging stem ---
    # Drawn before the ball so the ball overpaints its lower end cleanly.
    for y in range(0, int(CY - R) + 1):
        if 0 <= y < H:
            px[y * W + 31] = facet_idx(0.34)
            px[y * W + 32] = facet_idx(0.20)

    # -------------------------------------------------------------- ball ---
    for y in range(H):
        dy = y - CY
        for x in range(W):
            dx = x - CX
            rr = math.hypot(dx, dy)
            if rr > R:
                continue

            nx = dx / R
            ny = dy / R
            k = 1.0 - nx * nx - ny * ny
            nz = math.sqrt(k) if k > 0.0 else 0.0

            lon = math.atan2(nx, nz)            # rotates with spin
            lat = math.asin(clamp(ny, -1.0, 1.0))

            # facet grid, quantised in the ball's own rotating frame
            fu = math.floor((lon + spin) / (math.pi / 6.0))
            fv = math.floor(lat / (math.pi / 7.0))

            # key light from up-left-front
            lambert = clamp(nx * -0.42 + ny * -0.64 + nz * 0.64, 0.0, 1.0)
            base = 0.14 + 0.46 * lambert

            # per-facet sparkle: hash -> phase offset so facets flare in turn
            h = (fu * 73856093) ^ (fv * 19349663)
            hp = ((h >> 4) & 1023) / 1023.0
            flare = math.sin((phase + hp) * 2.0 * math.pi * 2.0)
            spark = clamp(flare, 0.0, 1.0) ** 3

            # facet seams: darken the grid lines so the ball reads faceted
            su = ((lon + spin) / (math.pi / 6.0)) % 1.0
            sv = (lat / (math.pi / 7.0)) % 1.0
            seam = 1.0
            if su < 0.14 or sv < 0.14:
                seam = 0.55

            t = (base + 0.62 * spark * (0.30 + lambert)) * seam
            # darken the silhouette edge so it reads as a sphere
            t *= clamp(1.05 - (rr / R) ** 4 * 0.50, 0.0, 1.0)

            px[y * W + x] = facet_idx(t * pulse)

    img = Image.new("P", (W, H))
    img.putpalette(PALETTE)
    img.putdata(px)
    return img


def main():
    frames = [render_frame(i) for i in range(N)]
    frames[0].save(
        OUT, save_all=True, append_images=frames[1:],
        duration=int(round(1000 / FPS)), loop=0, optimize=True,
    )
    print(f"wrote {OUT} {os.path.getsize(OUT)} bytes, "
          f"{N} frames @ {FPS}fps = {N / FPS:.2f}s, palette {NCOL} colours")


if __name__ == "__main__":
    main()
