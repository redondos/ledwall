"""Run the boards' on-board effects (fx/*.py, CircuitPython + ulab) under
CPython + numpy, so they can be previewed, measured and tested off-board.

    uv run python -m ledwall.fxsim aurora                 # 120 frames, stats
    uv run python -m ledwall.fxsim ripples --gif /tmp/r.gif --frames 300

The shim is deliberately thin: `ulab.numpy` becomes a module that forwards
every attribute to numpy except the names ulab spells differently (`float`,
`uint8`…, `bool`). Anything an effect does that ulab would refuse (e.g. a
numpy-only function) still works here, so passing the simulator is necessary,
not sufficient: the board's allocation rules (fx/ripples.py docstring) are
only measured on the board. What this does catch: imports, shapes, dtypes,
palette ranges, luminance (dark-by-construction is a stated rule), motion.

Effect contract, as boards/matrixportal-s3/code.py `open_fx` drives it:
    SIZE          int, must tile the 64x64 panel (64, 32, 16)
    FPS           int, 0 = flat out
    palette(pal)  fills a displayio.Palette(256): pal[i] = 0xRRGGBB
    start(size)   -> state with .frame() -> SIZExSIZE uint8 palette indices
"""
import importlib
import sys
import types
from pathlib import Path

import numpy

FX_DIR = Path(__file__).resolve().parent.parent / "fx"
PANEL = 64

# ulab's float is the MCU's single-precision float; matching it keeps the
# simulated arithmetic (and the overflow a float32 clamp hides) honest.
_ULAB_NAMES = {
    "float": numpy.float32,
    "bool": numpy.bool_,
    "uint8": numpy.uint8, "int8": numpy.int8,
    "uint16": numpy.uint16, "int16": numpy.int16,
}


def install() -> None:
    """Register `ulab` and `ulab.numpy` in sys.modules (idempotent)."""
    if "ulab" in sys.modules:
        return
    ul_np = types.ModuleType("ulab.numpy")
    ul_np.__dict__.update(_ULAB_NAMES)
    ul_np.__getattr__ = lambda name: getattr(numpy, name)  # type: ignore[attr-defined]
    ulab = types.ModuleType("ulab")
    ulab.numpy = ul_np  # type: ignore[attr-defined]
    sys.modules["ulab"] = ulab
    sys.modules["ulab.numpy"] = ul_np


class Palette:
    """Stand-in for displayio.Palette: 256 entries of 0xRRGGBB or (r, g, b)."""

    def __init__(self, n: int = 256):
        self.rgb = numpy.zeros((n, 3), dtype=numpy.uint8)

    def __len__(self):
        return len(self.rgb)

    def __setitem__(self, i, color):
        if isinstance(color, int):
            if not 0 <= color <= 0xFFFFFF:
                raise ValueError("palette colour out of range: %r" % color)
            self.rgb[i] = ((color >> 16) & 255, (color >> 8) & 255, color & 255)
        else:
            self.rgb[i] = tuple(color)

    def __getitem__(self, i):
        r, g, b = self.rgb[i]
        return (int(r) << 16) | (int(g) << 8) | int(b)


def fx_names(fx_dir: Path = FX_DIR) -> list[str]:
    return sorted(p.stem for p in fx_dir.glob("*.py") if not p.stem.startswith("_"))


def load(name: str, fx_dir: Path = FX_DIR):
    """Import fx/<name>.py the way the board does (bare module name)."""
    install()
    d = str(fx_dir)
    if d not in sys.path:
        sys.path.insert(0, d)
    sys.modules.pop(name, None)  # a fresh module per load, like the board
    return importlib.import_module(name)


class Clock:
    """Replaces an effect's `time` module: monotonic() advances by 1/fps per
    frame instead of following the wall clock, so a simulation that renders
    10,000 fps still animates at board speed, and reruns are deterministic."""

    def __init__(self, fps: float):
        self.dt = 1.0 / fps
        self.t = 1000.0  # like a board that has been up a while, not 0.0

    def monotonic(self) -> float:
        return self.t

    def monotonic_ns(self) -> int:
        return int(self.t * 1e9)

    def sleep(self, s: float) -> None:
        self.t += s

    def tick(self) -> None:
        self.t += self.dt


class Sim:
    """One effect, started: `.frame()` indices, `.rgb()` pixels, `.stats()`.

    `clock_fps` is the frame rate the effect is assumed to achieve on the
    board (its FPS, or `default_fps` when it runs flat out), which sets how
    far the virtual clock advances per frame."""

    def __init__(self, name: str, fx_dir: Path = FX_DIR, seed: int | None = None,
                 default_fps: float = 12.0):
        if seed is not None:
            import random
            random.seed(seed)
            numpy.random.seed(seed)
        self.mod = load(name, fx_dir)
        self.name = name
        self.size = int(self.mod.SIZE)
        if self.size <= 0 or PANEL % self.size:
            raise ValueError("%s: SIZE %d does not tile %dx%d"
                             % (name, self.size, PANEL, PANEL))
        self.scale = PANEL // self.size
        self.clock = Clock(self.mod.FPS or default_fps)
        if hasattr(self.mod, "time"):
            self.mod.time = self.clock
        self.pal = Palette(256)
        self.mod.palette(self.pal)
        self.state = self.mod.start(self.size)
        self.frames = 0

    def frame(self):
        idx = self.state.frame()
        self.frames += 1
        self.clock.tick()
        return idx

    def rgb(self):
        """The panel's pixels for the next frame, PANELxPANELx3 uint8."""
        idx = numpy.asarray(self.frame())
        px = self.pal.rgb[idx.astype(numpy.intp)]
        if self.scale > 1:
            px = px.repeat(self.scale, axis=0).repeat(self.scale, axis=1)
        return px

    def stats(self, frames: int = 120) -> dict:
        """Luminance and motion over `frames` frames, after warm-up."""
        import time
        lum = []
        peak = 0
        changed = 0
        prev = None
        t0 = time.perf_counter()
        for _ in range(frames):
            px = self.rgb()
            y = px.astype(numpy.float32) @ (0.299, 0.587, 0.114)
            lum.append(float(y.mean()))
            peak = max(peak, int(px.max()))
            if prev is not None and not numpy.array_equal(px, prev):
                changed += 1
            prev = px
        dt = time.perf_counter() - t0
        return {
            "fx": self.name, "size": self.size, "frames": frames,
            "mean_lum": sum(lum) / len(lum), "min_lum": min(lum),
            "max_lum": max(lum), "peak": peak,
            "moving": changed / max(1, frames - 1),
            "sim_fps": frames / dt if dt else float("inf"),
        }


def write_gif(sim: Sim, path: str, frames: int, fps: float = 20.0) -> None:
    from PIL import Image
    imgs = [Image.fromarray(sim.rgb(), "RGB") for _ in range(frames)]
    imgs[0].save(path, save_all=True, append_images=imgs[1:],
                 duration=round(1000 / fps), loop=0)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("fx", nargs="?", help="effect name (default: all)")
    ap.add_argument("--frames", type=int, default=120)
    ap.add_argument("--warmup", type=int, default=30,
                    help="frames to run before measuring")
    ap.add_argument("--gif", help="also write the measured frames as a GIF")
    ap.add_argument("--seed", type=int)
    args = ap.parse_args(argv)
    names = [args.fx] if args.fx else fx_names()
    for name in names:
        sim = Sim(name, seed=args.seed)
        for _ in range(args.warmup):
            sim.frame()
        if args.gif:
            write_gif(sim, args.gif, args.frames, fps=sim.mod.FPS or 20)
            print("wrote", args.gif)
            sim = Sim(name, seed=args.seed)
        s = sim.stats(args.frames)
        print("%-12s %dx%d  lum mean %5.1f  min %5.1f  max %5.1f  peak %3d  "
              "moving %3.0f%%  sim %5.0f fps"
              % (s["fx"], s["size"], s["size"], s["mean_lum"], s["min_lum"],
                 s["max_lum"], s["peak"], 100 * s["moving"], s["sim_fps"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
