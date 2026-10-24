#!/usr/bin/env python3
"""Negative controls for verify.py's letterbox detector. NOT shipped.

The detector was relaxed to exempt a centred subject that MOVES, because it
fired on `floating-banana` -- a single object floating in a black field
produces the same symmetric-dead-band signature as padding.

That relaxation is only safe if the detector still catches every genuinely
padded asset. This proves it does:

  1. a real padded asset (the exact bug that shipped 16 broken s3 GIFs)  -> FAIL
  2. a padded asset whose CONTENT moves but whose canvas padding does not -> FAIL
     (the nastiest case: motion inside a letterboxed frame)
  3. a static centred logo, no motion at all                             -> FAIL
  4. the floating banana                                                 -> PASS

Run: /opt/hermes/.venv/bin/python test_verify_letterbox.py
"""
import math
import subprocess
import sys

from PIL import Image, ImageSequence

PY = "/opt/hermes/.venv/bin/python"
VERIFY = "/opt/data/led-patterns/verify.py"
TMP = "/opt/data/cache"


def frames_of(path):
    im = Image.open(path)
    return [f.convert("RGB").copy() for f in ImageSequence.Iterator(im)]


def save(frames, path):
    frames[0].save(path, save_all=True, append_images=frames[1:],
                   duration=100, loop=0, optimize=True, disposal=1)
    return path


def run(path):
    r = subprocess.run([PY, VERIFY, path], capture_output=True, text=True)
    line = [l for l in r.stdout.splitlines() if "letterboxed" in l]
    return r.returncode, (line[0].strip() if line else "<no letterbox line>")


def expect(path, want_pass, label):
    code, line = run(path)
    got_pass = line.startswith("PASS")
    ok = got_pass == want_pass
    print(f"[{'ok' if ok else 'FAIL'}] {label}")
    print(f"        {line}")
    return ok


def main():
    allok = True

    # 1. REAL PADDING: a 64x32 animation pasted into a 64x64 canvas. This is
    #    the exact bug that once shipped 16 broken s3 assets.
    src = frames_of("/opt/data/led-patterns/gifs/la-palma.gif")
    pad = []
    for f in src:
        c = Image.new("RGB", (64, 64), (0, 0, 0))
        c.paste(f, (0, 16))
        pad.append(c)
    allok &= expect(save(pad, f"{TMP}/lb_padded.gif"), False,
                    "real padding (64x32 pasted into 64x64) must FAIL")

    # 2. THE NASTY CASE: content that MOVES, inside a canvas that is padded.
    #    The relaxation keys on band travel, so this must not slip through:
    #    the subject moves, but never into the padded rows.
    mov = []
    for i in range(48):
        c = Image.new("RGB", (64, 64), (0, 0, 0))
        p = c.load()
        # a blob drifting within rows 20..43 only -- rows 0..15 and 48..63
        # stay black in EVERY frame, which is what padding means
        cy = 31 + int(round(8 * math.sin(2 * math.pi * i / 48)))
        for dy in range(-4, 5):
            for dx in range(-6, 7):
                if dx * dx + dy * dy * 2 < 30:
                    x, y = 32 + dx, cy + dy
                    if 0 <= x < 64 and 0 <= y < 64:
                        p[x, y] = (200, 160, 40)
        mov.append(c)
    allok &= expect(save(mov, f"{TMP}/lb_padded_moving.gif"), False,
                    "padded canvas with a subject moving INSIDE it must FAIL")

    # 3. A static centred image with no motion -- still padding-shaped, and
    #    band travel is zero, so it must still be caught.
    stat = []
    base = Image.new("RGB", (64, 32), (0, 0, 0))
    bp = base.load()
    for y in range(10, 22):
        for x in range(20, 44):
            bp[x, y] = (180, 60, 60)
    for i in range(24):
        c = base.copy()
        cp = c.load()
        cp[20 + i % 24, 10] = (200, 200, 200)   # one twinkling pixel: animates
        stat.append(c)
    allok &= expect(save(stat, f"{TMP}/lb_static_centred.gif"), False,
                    "static centred block (band travel 0) must FAIL")

    # 4. The real thing.
    allok &= expect("/opt/data/led-patterns/gifs/floating-banana.gif", True,
                    "floating-banana m4 (moving subject) must PASS")
    allok &= expect("/opt/data/led-patterns/gifs-s3/floating-banana.gif", True,
                    "floating-banana s3 (moving subject) must PASS")

    print()
    print("ALL LETTERBOX CONTROLS BEHAVE" if allok else "CONTROLS MISBEHAVED")
    return 0 if allok else 1


if __name__ == "__main__":
    sys.exit(main())
