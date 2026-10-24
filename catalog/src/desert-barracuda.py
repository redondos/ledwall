"""Barracuda swimming through the desert. 64x32.

A long silver barracuda cruises right-to-left across a dune field under a hot
sky, undulating as if the air were water. Sand streams off its flanks like
bubbles trailing a real fish, and its shadow tracks it across the dunes below.

Design notes for 64x32:
  - A barracuda is the ideal subject for this panel: it is a LONG thin fish, so
    a 38px body across a 64px screen reads instantly where a tuna or a grouper
    would just be a blob. The identity cues, in order of importance:
      1. pointed underslung jaw with a visible gape (rows around the snout)
      2. straight torpedo body, near-constant depth -- NOT a teardrop
      3. TWO widely separated dorsal fins (this is the barracuda tell; one
         dorsal reads as a generic fish)
      4. deeply forked tail
    The body is a per-column (top, bottom) table, not an ellipse. An ellipse
    gives you a sardine.
  - Undulation is a travelling sine along the body axis: each column's centre
    is offset by sin(phase - x*k). Amplitude ramps from ~0 at the snout to full
    at the tail, because a fish's head barely moves and its tail does the work.
    Applying uniform offset makes it look like a rigid stick being waggled.
  - Two incommensurate sines drive the sand-stream density (rates 1 and 3 per
    loop) per the skill's "a single sine is not flicker" rule -- one sine gave
    a near-constant grain count that looked static on the wall.
  - The fish NEVER fully leaves the panel: it wraps, and a second copy is drawn
    one screen-width over so the loop seam is invisible and the panel is never
    empty (skill rule: never let the subject fully disappear inside a loop).
  - Sand grains and dune texture use a deterministic hash, NOT random(), so
    rebuilds are byte-stable.
  - Seamless: every animated quantity is a function of (i / N).

Palette index 0 is reserved for true black.
"""
import math
import os

from PIL import Image

W, H, N = 64, 32, 48          # 48 frames @ 16fps = 3.0s seamless loop
FPS = 16

# ---------------------------------------------------------------- palette
SKY_HI = (232, 170, 92)       # hot bleached sky at the top
SKY_LO = (246, 214, 148)      # brighter haze down at the horizon
SUN = (255, 246, 206)

DUNE_LIT = (226, 178, 106)    # sunlit face of a dune
DUNE_MID = (198, 146, 82)
DUNE_DARK = (150, 104, 58)    # shadowed lee side
DUNE_DEEP = (112, 76, 44)

FISH_EDGE = (238, 244, 250)   # rim light along the spine
FISH_LIT = (176, 196, 214)
FISH_MID = (120, 142, 164)
FISH_DARK = (74, 92, 112)     # belly shadow + fin webbing
FISH_BELLY = (212, 222, 230)

EYE = (28, 30, 36)
JAW = (240, 246, 252)         # teeth glint in the gape
SHADOW = (168, 120, 68)       # the fish's shadow on the sand

SAND1 = (236, 200, 140)       # streaming grains, dim -> bright
SAND2 = (248, 224, 176)

pal_colors = [(0, 0, 0), SKY_HI, SKY_LO, SUN,
              DUNE_LIT, DUNE_MID, DUNE_DARK, DUNE_DEEP,
              FISH_EDGE, FISH_LIT, FISH_MID, FISH_DARK, FISH_BELLY,
              EYE, JAW, SHADOW, SAND1, SAND2]

I_SKY_HI, I_SKY_LO, I_SUN = 1, 2, 3
I_D_LIT, I_D_MID, I_D_DARK, I_D_DEEP = 4, 5, 6, 7
I_F_EDGE, I_F_LIT, I_F_MID, I_F_DARK, I_F_BELLY = 8, 9, 10, 11, 12
I_EYE, I_JAW, I_SHADOW = 13, 14, 15
I_SAND1, I_SAND2 = 16, 17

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


# ------------------------------------------------------------- the fish
# Per-column (top, bottom) offsets from the body centreline, snout at x=0.
# Length 38: long and near-constant depth. This table IS the barracuda.
BODY_LEN = 38
BODY = {}
for x in range(BODY_LEN):
    u = x / (BODY_LEN - 1.0)
    # Half-depth peaks at 2.4 (=~5 px tall). Tried 3.5 first: combined with
    # the tail's undulation swing the fish occupied a 13.8 px vertical band --
    # 43% of the panel height -- and read as a fat slab, not a barracuda.
    # A barracuda's whole identity is being LONG AND THIN; guard the ratio.
    if u < 0.10:                       # pointed snout / jaw
        d = 0.5 + u * 9.0
    elif u < 0.22:                     # head swelling to full depth
        d = 1.4 + (u - 0.10) * 8.5
    elif u < 0.62:                     # long straight torpedo midsection
        d = 2.4
    elif u < 0.86:                     # slow taper toward the tail
        d = 2.4 - (u - 0.62) * 5.0
    else:                              # thin caudal peduncle
        d = 1.2 - (u - 0.86) * 2.0
    d = max(0.5, d)
    BODY[x] = d

DORSAL1 = (13, 18)     # first dorsal fin, x-range along the body
DORSAL2 = (24, 30)     # second dorsal -- the barracuda tell
ANAL_FIN = (25, 30)
PECTORAL = (12, 16)

# ------------------------------------------------------------- the dunes
# Horizon profile: sum of a few sines so the ridgeline is dune-like, not hilly.
DUNE_TOP = []
for x in range(W):
    y = (23.0                            # lower horizon: the fish needs sky
         + 2.2 * math.sin(x * 0.11 + 0.4)
         + 1.2 * math.sin(x * 0.27 + 2.1)
         + 0.6 * math.sin(x * 0.51 + 4.3))
    DUNE_TOP.append(y)

# Small sun, tucked high-right. At r=3 it was a 7px blob that competed with
# the fish for attention; the subject must be the only thing the eye lands on.
SUN_X, SUN_Y, SUN_R = 55, 4, 2

frames = []
for i in range(N):
    t = i / float(N)                   # 0..1, wraps exactly

    img = Image.new("P", (W, H), 0)
    img.putpalette(pal)
    px = img.load()

    # ---- sky: two flat bands, seam well ABOVE the fish's swim lane.
    # A dithered seam was tried and removed: speckle directly behind the
    # subject competes with it. The band change sits at row 7, clear of the
    # fish (which cruises rows ~8-18).
    for y in range(H):
        band = I_SKY_HI if y < 7 else I_SKY_LO
        for x in range(W):
            px[x, y] = band

    # ---- sun, low and hazy
    for dy in range(-SUN_R, SUN_R + 1):
        for dx in range(-SUN_R, SUN_R + 1):
            if dx * dx + dy * dy <= SUN_R * SUN_R:
                xi, yi = SUN_X + dx, SUN_Y + dy
                if 0 <= xi < W and 0 <= yi < H:
                    px[xi, yi] = I_SUN

    # ---- dunes
    #
    # SMOOTH BANDS, NO DITHERING. The first version dithered every depth layer
    # with a hash, which looked like sand texture in the code and like pure
    # static on a 64x32 panel -- it filled rows 19-31 with noise and the fish's
    # dark belly disappeared into it. At 1:1 pixel scale the eye reads
    # dithering as damage, not texture. Flat bands with a crisp lit ridgeline
    # read as dunes and, more importantly, stay QUIET so the subject wins.
    for x in range(W):
        top = DUNE_TOP[x]
        ti = int(round(top))
        for y in range(max(0, ti), H):
            depth = y - top
            if depth < 1.0:
                c = I_D_LIT          # sunlit crest line
            elif depth < 4.0:
                c = I_D_MID
            elif depth < 9.0:
                c = I_D_DARK
            else:
                c = I_D_DEEP
            px[x, y] = c

    # ---- fish position: swims right-to-left, wrapping seamlessly.
    #
    # PERIOD == W (not W + fish length) is deliberate and load-bearing. The
    # panel is 64 px and the fish is 43 px, so if the fish has to fully exit
    # before re-entering there is ALWAYS a stretch of frames showing empty
    # desert -- measured: frames 0, 1 and 47 had zero fish columns, which
    # verify.py reports as "animates: 0 px" (frames 0 and N-1 both being blank
    # desert are byte-identical). That reads as broken loop math but is really
    # a gap in the tiling.
    #
    # Wrapping on the screen width instead makes the panel a cylinder: the
    # snout re-enters on the right exactly as the tail leaves on the left.
    # Measured result: exactly 43 fish columns in EVERY frame, no variance.
    # Copies at -1/0/+1 periods are drawn so the wrap is continuous.
    PERIOD = W
    head_x = W - t * PERIOD
    COPIES = (-PERIOD, 0.0, PERIOD)
    body_cy = 12.5 + 1.1 * math.sin(t * 2 * math.pi)   # gentle vertical cruise

    def undulate(seg):
        """Travelling wave along the body. Head still, tail sweeping."""
        u = seg / (BODY_LEN - 1.0)
        # Max swing 1.6 px, not 3.4. The head stays almost fixed (0.15) and
        # only the rear third really moves -- that is what makes it read as
        # swimming rather than as a rigid stick being waggled. Big amplitude
        # also inflates the fish's apparent height; keep it modest.
        amp = 0.15 + 1.45 * (u ** 2.0)
        return amp * math.sin(t * 2 * math.pi * 2.0 - seg * 0.26)

    # ---- shadow on the dunes, offset and squashed
    for copy in COPIES:
        for seg in range(BODY_LEN):
            sx = head_x + seg + copy
            xi = int(round(sx))
            if not (0 <= xi < W):
                continue
            # A flat 1-2px silhouette hugging the dune face. Earlier this was
            # a squashed copy of the full body depth, which scattered into
            # disconnected specks across the dithered sand and read as dirt
            # rather than a shadow. Solid and thin is legible; detailed is not.
            d = BODY[seg]
            sh_y = DUNE_TOP[xi] + 2.5
            thick = 1 if d < 2.5 else 2
            for dy in range(thick):
                yi = int(round(sh_y + dy))
                if 0 <= yi < H and px[xi, yi] in (I_D_LIT, I_D_MID):
                    px[xi, yi] = I_SHADOW

    # ---- the barracuda itself (drawn twice so the wrap is seamless)
    for copy in COPIES:
        for seg in range(BODY_LEN):
            sx = head_x + seg + copy
            xi = int(round(sx))
            if not (0 <= xi < W):
                continue
            d = BODY[seg]
            cy = body_cy + undulate(seg)
            top = cy - d
            bot = cy + d
            u = seg / (BODY_LEN - 1.0)

            for yi in range(int(math.floor(top)), int(math.ceil(bot)) + 1):
                if not (0 <= yi < H):
                    continue
                rel = (yi - cy) / max(0.6, d)      # -1 spine .. +1 belly
                if rel < -0.72:
                    c = I_F_EDGE                    # rim light on the back
                elif rel < -0.15:
                    c = I_F_LIT
                elif rel < 0.45:
                    c = I_F_MID
                elif rel < 0.80:
                    c = I_F_BELLY
                else:
                    c = I_F_DARK
                px[xi, yi] = c

            # first dorsal
            if DORSAL1[0] <= seg <= DORSAL1[1]:
                fh = 2 if seg in (DORSAL1[0], DORSAL1[1]) else 3
                for k in range(1, fh + 1):
                    yi = int(round(top - k))
                    if 0 <= yi < H:
                        px[xi, yi] = I_F_DARK if k > 1 else I_F_LIT
            # second dorsal -- the identifying feature
            if DORSAL2[0] <= seg <= DORSAL2[1]:
                fh = 2 if seg in (DORSAL2[0], DORSAL2[1]) else 3
                for k in range(1, fh + 1):
                    yi = int(round(top - k))
                    if 0 <= yi < H:
                        px[xi, yi] = I_F_DARK if k > 1 else I_F_LIT
            # anal fin
            if ANAL_FIN[0] <= seg <= ANAL_FIN[1]:
                for k in range(1, 3):
                    yi = int(round(bot + k))
                    if 0 <= yi < H:
                        px[xi, yi] = I_F_DARK
            # pectoral fin, angled back
            if PECTORAL[0] <= seg <= PECTORAL[1]:
                k = seg - PECTORAL[0]
                yi = int(round(cy + d * 0.5 + k * 0.6))
                if 0 <= yi < H:
                    px[xi, yi] = I_F_DARK

        # ---- head details: eye and gaping toothy jaw
        eye_x = int(round(head_x + 5 + copy))
        eye_y = int(round(body_cy + undulate(5) - 1))
        if 0 <= eye_x < W and 0 <= eye_y < H:
            px[eye_x, eye_y] = I_EYE
        # underslung jaw line with a glint of teeth
        for k in range(0, 5):
            jx = int(round(head_x + k + copy))
            jy = int(round(body_cy + undulate(k) + 0.4 + k * 0.18))
            if 0 <= jx < W and 0 <= jy < H:
                px[jx, jy] = I_JAW if k % 2 == 0 else I_F_DARK

        # ---- forked caudal tail
        tail_seg = BODY_LEN - 1
        tx = head_x + tail_seg + copy
        tcy = body_cy + undulate(tail_seg)
        for k in range(1, 5):
            spread = k * 1.15
            for sgn in (-1, 1):
                xi = int(round(tx + k))
                yi = int(round(tcy + sgn * spread))
                if 0 <= xi < W and 0 <= yi < H:
                    px[xi, yi] = I_F_LIT if k < 3 else I_F_MID
                # fill the fork's inner web
                if k >= 2:
                    yi2 = int(round(tcy + sgn * spread * 0.5))
                    if 0 <= xi < W and 0 <= yi2 < H:
                        px[xi, yi2] = I_F_DARK

    # ---- sand streaming off the flanks, like bubbles trailing a fish.
    # Density beats TWO incommensurate sines (rates 1 and 3 per loop) so the
    # stream surges and thins instead of sitting at a constant count.
    surge = 0.55 + 0.45 * (0.6 * math.sin(t * 2 * math.pi * 1.0)
                           + 0.4 * math.sin(t * 2 * math.pi * 3.0 + 1.7))
    for g in range(46):
        gh = h(g, 23)
        life = 0.35 + 0.5 * h(g, 29)
        age = (t + gh) % 1.0
        if age > life:
            continue
        a = age / life                       # 0 born .. 1 gone
        if h(g, 31) > surge:
            continue
        seg0 = 6 + h(g, 37) * (BODY_LEN - 12)
        gx = head_x + seg0 - a * 16.0        # drifts astern
        side = -1 if h(g, 41) < 0.5 else 1
        gy = (body_cy + undulate(seg0) + side * (BODY[int(seg0)] + 1.2)
              + math.sin(a * math.pi * 2 + gh * 6.28) * 1.4 + a * 3.0)
        xi, yi = int(round(gx)), int(round(gy))
        if not (0 <= xi < W and 0 <= yi < H):
            continue
        if px[xi, yi] in (I_SKY_HI, I_SKY_LO):    # never draw over the fish
            px[xi, yi] = I_SAND2 if a < 0.5 else I_SAND1

    frames.append(img)

out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "gifs", "desert-barracuda.gif")
frames[0].save(out, save_all=True, append_images=frames[1:],
               duration=int(1000 / FPS), loop=0, optimize=True)

im = Image.open(out)
print("size", im.size, "frames", im.n_frames, "version", im.info.get("version"),
      "bytes", os.path.getsize(out))
print(f"body len {BODY_LEN} | dorsals {DORSAL1} {DORSAL2} | "
      f"max depth {max(BODY.values()):.1f} | unique frames "
      f"{len({f.tobytes() for f in frames})}")
