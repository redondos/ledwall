"""Verify a GIF meets a panel's contract before it goes in the catalog.

Usage: python3 verify.py /path/to/x.gif [m4|s3]

The panel argument defaults to m4 (64x32). Pass s3 for the 64x64 board. If it
is omitted the panel is INFERRED from the image geometry, so verifying a whole
directory of mixed assets does the right thing without per-file flags.

Checks only things that are objectively true of the file -- size, format, loop,
duration, colour count -- plus a brightness profile and a letterbox detector.
It cannot judge whether the art is *good*; dump the pixels for that.
"""
import os
import sys

from PIL import Image

# Per-panel contract. cap_bytes is the device flash limit the server enforces.
PANELS = {
    "m4": {"size": (64, 32), "cap": 700 * 1024},
    "s3": {"size": (64, 64), "cap": 3 * 1024 * 1024},
}

path = sys.argv[1]
im = Image.open(path)
N = getattr(im, "n_frames", 1)
W, H = im.size
size = os.path.getsize(path)

if len(sys.argv) > 2:
    panel = sys.argv[2].lower()
    if panel not in PANELS:
        raise SystemExit(f"unknown panel {panel!r}; expected one of {list(PANELS)}")
else:
    # Infer from geometry so a mixed-directory sweep needs no flags. An
    # unrecognised size falls back to m4 and fails the size check loudly,
    # which is the correct outcome -- never silently accept a third geometry.
    panel = next((p for p, c in PANELS.items() if c["size"] == (W, H)), "m4")

SPEC = PANELS[panel]
EXP_W, EXP_H = SPEC["size"]
CAP = SPEC["cap"]

fails = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


print(f"{path}\n  panel {panel}  {W}x{H}  {N} frames  {size} bytes\n")

check(f"logical size is {EXP_W}x{EXP_H}", (W, H) == (EXP_W, EXP_H), f"{W}x{H}")
check("GIF89a", open(path, "rb").read(6) == b"GIF89a")
check(f"<= {CAP//1024} KB", size <= CAP, f"{size/1024:.1f} KB")
im.seek(0)
check("loops forever", im.info.get("loop", 1) == 0, str(im.info.get("loop")))
dur = im.info.get("duration", 0) * N / 1000.0
check("loop <= 12s", 0 < dur <= 12, f"{dur:.2f}s")

# colour census across the whole animation
allc = set()
for i in range(N):
    im.seek(i)
    for _, c in (im.convert("RGB").getcolors(65536) or []):
        allc.add(c)
print(f"\n  distinct colours across all frames: {len(allc)}")
if len(allc) > 64:
    print("  NOTE: over the 64-colour quality target (not server-enforced)")

# brightness profile -- catches all-black or blinding renders
lums = []
for i in range(0, N, max(1, N // 8)):
    im.seek(i)
    px = im.convert("RGB").load()
    vals = [(px[x, y][0] * 299 + px[x, y][1] * 587 + px[x, y][2] * 114) // 1000
            for y in range(H) for x in range(W)]
    lums.append(sum(vals) / len(vals))
print(f"  mean luma per sampled frame: {[round(v, 1) for v in lums]}")

# "Not blank" must be tested by CONTENT, not by average brightness.
#
# This used to be `max(mean_luma) > 2`, which conflates "empty" with "dark" and
# fails an entire legitimate genre. A deliberately near-black sleep visual has a
# mean luma well under 1 while being perfectly well-formed: deep-field measures
# a mean of 0.29 yet has 77 lit pixels, 56 distinct colours and a peak channel
# of 25/255. Meanwhile `peace` (mean 8.8) peaks at 97 and `meteor-shower`
# (mean 4.6) peaks at 227 -- so mean luma does not even rank these by how
# bright they LOOK in a dark room.
#
# A genuinely blank frame has no lit pixels and one colour. Test that instead:
# the brightest frame must contain a usable number of lit pixels and more than
# a single flat colour.
im.seek(0)
best_i, best_lit, best_cols = 0, 0, 0
for i in range(0, N, max(1, N // 8)):
    im.seek(i)
    px = im.convert("RGB").load()
    lit = sum(1 for y in range(H) for x in range(W)
              if (px[x, y][0] * 299 + px[x, y][1] * 587 + px[x, y][2] * 114) // 1000 >= 3)
    if lit > best_lit:
        best_i, best_lit = i, lit
    best_cols = max(best_cols, len({px[x, y] for y in range(H) for x in range(W)}))
check("not a blank frame (has lit pixels)", best_lit >= 12,
      f"{best_lit} px >= luma 3 on the most-lit frame")
check("not a flat fill (>1 colour)", best_cols > 1, f"{best_cols} colours")
check("no strobing (flicker range < 40)",
      max(lums) - min(lums) < 40, f"range {max(lums)-min(lums):.1f}")

# Loop seam.
#
# Compare the wrap against the animation's OWN ordinary frame-to-frame step,
# not against an absolute fraction of the panel.
#
# The absolute rule ("< 55% of pixels differ") assumes a mostly-static scene
# with a moving subject. A continuous zoom or scroll moves EVERY pixel every
# frame, so it fails outright while looping perfectly: mandala-zoom measured a
# 1928 px wrap against ordinary steps of 1848-1994 px, ranking 25th of 48 --
# the median. Flagging that as a seam is a false positive, and "fix" attempts
# would have damaged a correct animation.
#
# A real seam is a step much LARGER than the animation's own typical step.
def _frame_rgb(idx):
    im.seek(idx)
    return im.convert("RGB").load()


def _step(i, j):
    pa, pb = _frame_rgb(i), _frame_rgb(j)
    return sum(1 for y in range(H) for x in range(W) if pa[x, y] != pb[x, y])


diff = _step(N - 1, 0)
check("animates (frame 0 != last)", diff > 10, f"{diff} px")

if N >= 8:
    # Compare against the 90th-percentile ordinary step, not the median.
    #
    # Step distributions are often BIMODAL: barracuda-art-car sits at 20-50 px
    # for most frames but has six 161-175 px steps (blink/flash frames). Its
    # wrap of 174 px is 0.99x the largest ordinary step -- perfectly normal --
    # yet 4.83x the median, so a median-based rule called a good loop broken.
    # The 90th percentile tracks the animation's real upper range while still
    # sitting far below a genuine discontinuity.
    steps = sorted(_step(i, i + 1) for i in range(N - 1))
    p90 = steps[min(len(steps) - 1, int(0.9 * len(steps)))]
    ratio = diff / max(1.0, p90)
    check("loop seam (wrap <= 1.6x the 90th-pct frame step)", ratio <= 1.6,
          f"wrap {diff} px vs p90 step {p90} px ({ratio:.2f}x)")
else:
    # Too few frames for a distribution; fall back to the absolute rule.
    check("seams (< 55% of pixels differ)", diff < W * H * 0.55,
          f"{diff} of {W*H}")

# Letterbox detector.
#
# This check exists because 16 padded s3 assets once passed EVERY other check
# in this file. Geometry was 64x64, the magic was GIF89a, frame counts and
# durations matched, and the md5 matched the catalog -- all of which describe
# the CONTAINER. On the wall, half the panel sat dark with the 64x32 picture
# floating in the middle. Nothing here looked at the pixels' vertical extent.
#
# It measures the union of non-black rows across ALL frames (a single frame can
# legitimately be dark at the top or bottom; the whole animation cannot be).
# A dead band at BOTH edges is the padding signature.
rows = set()
for i in range(N):
    im.seek(i)
    px = im.convert("RGB").load()
    for y in range(H):
        if y not in rows and any(px[x, y] != (0, 0, 0) for x in range(W)):
            rows.add(y)

if rows:
    top, bot = min(rows), max(rows)
    dead_top, dead_bot = top, H - 1 - bot
    # Sprites on a black field are legitimate, so only flag SYMMETRIC dead
    # bands of real size -- that is padding, not composition.
    boxed = dead_top >= 2 and dead_bot >= 2 and abs(dead_top - dead_bot) <= 2

    # DO NOT ADD A "the subject moves, so it is not padding" EXEMPTION HERE.
    #
    # It was tried (2026-09-20, floating-banana) and it is not separable. A
    # padded 64x32-in-64x64 asset covers 50% of the height with a 16-row dead
    # band; a single object hovering in the middle of a 64x64 panel covered 53%
    # with a 15-row band. Those are the same numbers. Keying the exemption on
    # whether the dead band MOVES does not help either: a subject can drift
    # happily inside a padded canvas and never approach the edges, which is
    # exactly the case that must still fail -- a negative control proved the
    # exemption let it through.
    #
    # The detector is right and the art is wrong in that situation. The fix is
    # to make the subject USE the panel (scale its motion to the geometry),
    # not to teach this check to look away.
    check("not letterboxed (art reaches the panel edges)", not boxed,
          f"rows {top}..{bot} of 0..{H-1}"
          + (f"  DEAD {dead_top} top / {dead_bot} bottom" if boxed else ""))
    if boxed:
        print("        ^ padded, not scaled. Regenerate with a NEAREST stretch:")
        print("          /opt/data/led-patterns/make_s3.py <id>")

print()
if fails:
    print(f"FAILED ({len(fails)}): {', '.join(fails)}")
    raise SystemExit(1)
print("ALL PASS")
