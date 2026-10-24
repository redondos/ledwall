#!/usr/bin/env python3
"""Negative controls for verify.py's blank-frame check. NOT shipped.

The check was changed from `max(mean_luma) > 2` to a content test, because the
old rule failed an entire legitimate genre (deliberately near-black sleep
visuals). A looser check is only acceptable if it still catches the thing it
was written for, so this builds the actual failure cases and asserts they fail.

Run:  /opt/hermes/.venv/bin/python test_verify_blank.py
"""
import subprocess
import sys

from PIL import Image

PY = "/opt/hermes/.venv/bin/python"
VERIFY = "/opt/data/led-patterns/verify.py"
TMP = "/opt/data/cache/verifytest"

import os
os.makedirs(TMP, exist_ok=True)


def build(path, maker, frames=24):
    fs = []
    for i in range(frames):
        im = Image.new("RGB", (64, 32), (0, 0, 0))
        maker(im, i, frames)
        fs.append(im)
    fs[0].save(path, save_all=True, append_images=fs[1:], duration=60,
               loop=0, optimize=True, disposal=1)


def run(path):
    r = subprocess.run([PY, VERIFY, path], capture_output=True, text=True)
    return r.returncode, r.stdout


def main():
    ok = True

    # 1. TRULY BLACK -- must FAIL. This is what the check exists for.
    p = f"{TMP}/black.gif"
    build(p, lambda im, i, n: None)
    rc, out = run(p)
    hit = "FAIL  not a blank frame" in out
    print(f"[{'ok' if hit else 'BAD'}] all-black GIF -> "
          f"{'correctly rejected' if hit else 'WRONGLY ACCEPTED'}")
    ok &= hit

    # 2. FLAT FILL, non-black -- must FAIL the flat-fill check. A solid colour
    #    is not art and the old mean-luma rule would have happily passed it.
    p = f"{TMP}/flat.gif"

    def flat(im, i, n):
        px = im.load()
        for y in range(32):
            for x in range(64):
                px[x, y] = (20, 20, 20)
    build(p, flat)
    rc, out = run(p)
    hit = "FAIL  not a flat fill" in out
    print(f"[{'ok' if hit else 'BAD'}] flat grey fill -> "
          f"{'correctly rejected' if hit else 'WRONGLY ACCEPTED'}")
    ok &= hit

    # 3. NEARLY blank -- a handful of pixels, below the 12 px floor. Must FAIL:
    #    this is the "the render silently produced almost nothing" case.
    p = f"{TMP}/sparse.gif"

    def sparse(im, i, n):
        px = im.load()
        for k in range(4):
            px[10 + k * 8, 16] = (30, 30, 30)
    build(p, sparse)
    rc, out = run(p)
    hit = "FAIL  not a blank frame" in out
    print(f"[{'ok' if hit else 'BAD'}] 4-pixel GIF -> "
          f"{'correctly rejected' if hit else 'WRONGLY ACCEPTED'}")
    ok &= hit

    # 4. DARK BUT REAL -- the genre the old rule wrongly failed. Mean luma is
    #    far below the old threshold of 2, but it is a well-formed image.
    p = f"{TMP}/dark.gif"

    def dark(im, i, n):
        px = im.load()
        for k in range(40):
            x = (k * 7 + i) % 64
            y = (k * 11) % 32
            v = 6 + (k % 5) * 4
            px[x, y] = (v // 2, v // 2, v)
    build(p, dark)
    rc, out = run(p)
    passed = "FAIL  not a blank frame" not in out and "FAIL  not a flat fill" not in out
    mean = [l for l in out.splitlines() if "mean luma" in l]
    print(f"[{'ok' if passed else 'BAD'}] dark-but-real GIF -> "
          f"{'correctly accepted' if passed else 'WRONGLY REJECTED'}")
    if mean:
        print(f"      {mean[0].strip()}")
    ok &= passed

    print()
    print("ALL NEGATIVE CONTROLS BEHAVE" if ok else "CHECK IS BROKEN")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
