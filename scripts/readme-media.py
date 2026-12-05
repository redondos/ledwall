"""Render the README's animations into docs/screenshots/.

    .venv/bin/python scripts/readme-media.py

generative/: the on-board effects, run through ledwall.fxsim (the same code
the S3 runs), and the bridge's procedural patterns, each from a mature state
(Gray-Scott after its seeding phase, fire once lit), plus Gray-Scott's labyrinth
regime growing from its seed squares. visuals/: two catalog
GIFs. Everything is a 64x64 frame scaled 3x nearest-neighbor so each LED stays
a crisp square, then palette-quantized to keep the README light.
"""
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageSequence

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from ledwall import fxsim  # noqa: E402
from ledwall.gen.patterns import make_test_renderer  # noqa: E402
from ledwall.geometry import Geometry  # noqa: E402

OUT = REPO / "docs" / "screenshots"
K = 3

# output, effect, knobs, warm-up steps, frames kept, steps per kept frame, brightness gain,
# ms per frame. Aurora is built dark for a bright LED panel; the gain makes it legible on a screen.
EFFECTS = [
    ("gray_scott", "gray_scott", {}, 1500, 80, 4, 1.0, 80),
    # Ends at step 780: the settled labyrinth trips the effect's stall reseed at step 799.
    ("gray_scott_labyrinth", "gray_scott", {"F": "0.030", "K": "0.057"}, 0, 78, 10, 1.0, 80),
    ("ripples", "ripples", {}, 240, 60, 1, 1.0, 83),
    ("aurora", "aurora", {}, 120, 72, 1, 2.0, 83),
]
# pattern, fps, frames rendered and discarded first (fire starts cold)
PATTERNS = [("fire", 20, 40), ("particles", 20, 0)]
CATALOG = ["disco-ball", "la-palma"]


def save(frames, path, ms, colors=128):
    imgs = []
    for f in frames:
        im = Image.fromarray(np.ascontiguousarray(f, dtype=np.uint8), "RGB")
        im = im.resize((im.width * K, im.height * K), Image.Resampling.NEAREST)
        imgs.append(im.quantize(colors=colors, method=Image.Quantize.MEDIANCUT,
                                dither=Image.Dither.NONE))
    imgs[0].save(path, save_all=True, append_images=imgs[1:], duration=ms,
                 loop=0, optimize=True, disposal=1)
    print(path.relative_to(REPO), len(imgs), "frames")


def main() -> int:
    gen = OUT / "generative"
    gen.mkdir(parents=True, exist_ok=True)
    for out, name, knobs, warm, n, step, gain, ms in EFFECTS:
        sim = fxsim.Sim(name, seed=1, knobs=knobs)
        for _ in range(warm):
            sim.frame()
        frames = []
        for _ in range(n):
            for _ in range(step - 1):
                sim.frame()
            frames.append(np.clip(np.asarray(sim.rgb(), dtype=np.float32) * gain, 0, 255))
        save(frames, gen / f"{out}.gif", ms)
    geo = Geometry.of("64x64")
    for pat, fps, skip in PATTERNS:
        render, loop = make_test_renderer(pat, "", "plasma", geo)
        n = min(max(round((loop or 4.0) * fps), 40), 72)
        for i in range(skip):
            render(i / fps)
        save([render((i + skip) / fps) for i in range(n)], gen / f"{pat}.gif",
             round(1000 / fps), colors=96)
    vis = OUT / "visuals"
    vis.mkdir(parents=True, exist_ok=True)
    for name in CATALOG:
        src = Image.open(REPO / "catalog" / "gifs-s3" / f"{name}.gif")
        frames, durs = [], []
        for f in ImageSequence.Iterator(src):
            durs.append(f.info.get("duration", src.info.get("duration", 100)))
            frames.append(f.convert("RGB").resize((f.width * K, f.height * K),
                                                  Image.Resampling.NEAREST))
        frames[0].save(vis / f"{name}.gif", save_all=True, append_images=frames[1:],
                       duration=durs, loop=0, disposal=1)
        print((vis / f"{name}.gif").relative_to(REPO), len(frames), "frames")
    return 0


if __name__ == "__main__":
    sys.exit(main())
