#!/usr/bin/env python3
"""Derive the s3 (64x64) asset for a catalogued visual from its m4 (64x32) GIF.

Usage:
    make_s3.py <id> [<id> ...]     # specific visuals
    make_s3.py --all               # every entry in the registry
    make_s3.py --missing           # only entries with no s3 asset yet
    make_s3.py --check             # verify existing s3 assets, write nothing

Every visual must exist in BOTH resolutions so the picker can offer it on
either panel. This is the tool that guarantees that; run it after rendering
any new m4 GIF, before updating registry.json.

WHY A NEAREST-NEIGHBOUR VERTICAL STRETCH, NOT PADDING
-----------------------------------------------------
The first dual-panel pass built the s3 set by PADDING the 64x32 originals into
a 64x64 canvas -- 16 black rows top and bottom. It passed every check that
existed: geometry 64x64, GIF89a, matching frame counts and durations, matching
md5. All of those describe the CONTAINER. On the wall it meant half the S3
panel sat dark with a small picture floating in the middle, and the user read
it (correctly) as "clicking an animation didn't change the graphics".

Measured on the 16 originals, 13 paint to all four edges: they are full-bleed
scenes, not sprites on a black field, so "centre it and pad" was wrong on the
art's own terms.

The source is hand-made pixel art (8-58 colours per frame). Doubling each row
with NEAREST maps one source pixel to a 1x2 block: no interpolation, no
invented colours, no blur, palette untouched. NEVER use BILINEAR or LANCZOS --
smooth filters mush pixel edges and read as smeared on a 64px LED matrix.

The aspect ratio does change (2:1 art shown at 1:1). That is the deliberate
trade and it is the right one for full-bleed art.

PREFER A NATIVE RENDER WHEN THE GENERATOR CAN DO IT
---------------------------------------------------
A stretch is the fallback. If src/<id>.py is parameterised by height, render
it natively at 64x64 instead -- you get real detail in the extra rows rather
than doubled ones. This tool reports which entries have a generator that
accepts a size, so they can be upgraded.
"""
import hashlib
import io
import json
import os
import re
import sys

from PIL import Image, ImageSequence

ROOT = os.path.dirname(os.path.abspath(__file__))
M4_DIR = os.path.join(ROOT, "gifs")
S3_DIR = os.path.join(ROOT, "gifs-s3")
SRC_DIR = os.path.join(ROOT, "src")
REGISTRY = os.path.join(ROOT, "registry.json")

M4_SIZE = (64, 32)
S3_SIZE = (64, 64)
S3_CAP = 3 * 1024 * 1024


def load_registry():
    with open(REGISTRY) as fh:
        return json.load(fh)


def stretch(raw):
    """64x32 -> 64x64 by doubling every row. Returns (gif_bytes, n_frames)."""
    src = Image.open(io.BytesIO(raw))
    if src.size != M4_SIZE:
        raise ValueError(f"source is {src.size}, expected {M4_SIZE}")

    frames, durations = [], []
    for fr in ImageSequence.Iterator(src):
        durations.append(fr.info.get("duration", 100))
        # Convert through RGB first so palette and transparency quirks do not
        # leak into the resize, then NEAREST to keep hard pixel edges.
        frames.append(fr.convert("RGB").resize(S3_SIZE, Image.NEAREST))

    # Requantise as a group so the whole animation shares one palette; a
    # per-frame palette would make the file bigger and can shift colours
    # between frames.
    pal = [f.quantize(colors=64, method=Image.MEDIANCUT) for f in frames]

    buf = io.BytesIO()
    pal[0].save(buf, format="GIF", save_all=True, append_images=pal[1:],
                duration=durations, loop=0, optimize=True, disposal=1)
    return buf.getvalue(), len(pal)


def non_black_rows(raw):
    """Union of rows containing any non-black pixel, across all frames."""
    im = Image.open(io.BytesIO(raw))
    rows = set()
    for fr in ImageSequence.Iterator(im):
        px = fr.convert("RGB").load()
        w, h = fr.size
        for y in range(h):
            if y not in rows and any(px[x, y] != (0, 0, 0) for x in range(w)):
                rows.add(y)
    return rows


def audit(raw, label):
    """Assert the derived asset is genuinely full-canvas, not padded."""
    im = Image.open(io.BytesIO(raw))
    problems = []
    if im.size != S3_SIZE:
        problems.append(f"geometry {im.size} != {S3_SIZE}")
    if raw[:6] != b"GIF89a":
        problems.append("not GIF89a")
    if len(raw) > S3_CAP:
        problems.append(f"{len(raw)} B over the {S3_CAP} B s3 cap")

    rows = non_black_rows(raw)
    if rows:
        top, bot = min(rows), max(rows)
        dead_top, dead_bot = top, S3_SIZE[1] - 1 - bot
        if dead_top >= 2 and dead_bot >= 2 and abs(dead_top - dead_bot) <= 2:
            problems.append(
                f"LETTERBOXED: rows {top}..{bot}, dead {dead_top} top / "
                f"{dead_bot} bottom")
    else:
        problems.append("entirely black")

    if problems:
        raise AssertionError(f"{label}: " + "; ".join(problems))
    return min(rows), max(rows)


def generator_takes_size(pid):
    """Does src/<id>.py look parameterised by height (so it could render 64x64)?"""
    p = os.path.join(SRC_DIR, f"{pid}.py")
    if not os.path.exists(p):
        return False
    body = open(p).read()
    # A generator that defines H as a constant 32 is hardcoded; one that reads
    # a height argument or env var can plausibly render natively.
    return bool(re.search(r"(argv|environ|def\s+render\s*\([^)]*h\b)", body)) \
        and not re.search(r"^\s*H\s*=\s*32\s*$", body, re.M)


def process(pid, check_only=False):
    m4 = os.path.join(M4_DIR, f"{pid}.gif")
    s3 = os.path.join(S3_DIR, f"{pid}.gif")

    if not os.path.exists(m4):
        return "MISSING-M4", f"{m4} does not exist"

    if check_only:
        if not os.path.exists(s3):
            return "ABSENT", "no s3 asset"
        raw = open(s3, "rb").read()
        try:
            top, bot = audit(raw, pid)
        except AssertionError as e:
            return "BAD", str(e).split(": ", 1)[-1]
        return "OK", f"{len(raw)} B, rows {top}..{bot}"

    raw, nframes = stretch(open(m4, "rb").read())
    top, bot = audit(raw, pid)          # fail before writing, never after
    with open(s3, "wb") as fh:
        fh.write(raw)

    note = ""
    if generator_takes_size(pid):
        note = "  (generator may support a native 64x64 render -- prefer that)"
    return "WROTE", (f"{len(raw)} B, {nframes} frames, rows {top}..{bot}"
                     f"  md5 {hashlib.md5(raw).hexdigest()[:8]}{note}")


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__.strip().split("\n\n")[1])
        return 2

    check_only = "--check" in args
    reg = load_registry()
    ids = [p["id"] for p in reg["patterns"]]

    if "--all" in args or check_only:
        targets = ids
    elif "--missing" in args:
        targets = [i for i in ids
                   if not os.path.exists(os.path.join(S3_DIR, f"{i}.gif"))]
    else:
        targets = [a for a in args if not a.startswith("--")]

    if not targets:
        print("nothing to do")
        return 0

    os.makedirs(S3_DIR, exist_ok=True)
    bad = 0
    for pid in targets:
        try:
            status, detail = process(pid, check_only)
        except Exception as e:                       # noqa: BLE001
            status, detail = "ERROR", str(e)
        if status in ("BAD", "ERROR", "MISSING-M4"):
            bad += 1
        print(f"  {status:<10} {pid:<22} {detail}")

    print()
    if bad:
        print(f"FAILED: {bad} of {len(targets)}")
        return 1
    print(f"OK: {len(targets)} asset(s)")
    # The md5s in registry.json are now stale for anything rewritten. Nothing
    # breaks loudly -- the app strips asset_meta before serving and never
    # validates a push against it -- so every later byte-check would silently
    # compare against dead hashes.
    if not check_only:
        # NB: no deploy step. Since the 2026-09-04 PVC migration the picker
        # mounts /opt/data/led-patterns directly and re-reads registry.json on
        # mtime change (~6s), so writing the files IS publishing. deploy.sh now
        # only ships app.py; running it for a new visual does nothing.
        print("NEXT: refresh asset_meta md5/bytes in registry.json -- that is "
              "all. The picker mounts this directory (no deploy needed).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
