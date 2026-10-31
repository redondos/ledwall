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
import importlib.util
import sys
import textwrap
import types
from pathlib import Path

import numpy

FX_DIR = Path(__file__).resolve().parent.parent / "fx"
PANEL = 64
# The pace the simulator assumes for an effect that runs flat out (FPS = 0):
# what the board roughly reaches with one, and the rate its clock advances.
FLAT_OUT_FPS = 12.0
# An effect may say how long it has to run before it looks like itself
# (WARMUP_S, seconds of board time: seeds landed, spirals formed). Bounded,
# because a bake runs it on the server, holding the render lock.
WARMUP_MAX_S = 60.0

# ulab's float is the MCU's single-precision float; matching it keeps the
# simulated arithmetic (and the overflow a float32 clamp hides) honest.
_ULAB_NAMES = {
    "float": numpy.float32,
    "bool": numpy.bool_,
    "uint8": numpy.uint8, "int8": numpy.int8,
    "uint16": numpy.uint16, "int16": numpy.int16,
}


# What `ulab.numpy` actually exposes on CircuitPython 10.3, from
# docs.circuitpython.org/en/latest/shared-bindings/ulab/numpy/. The shim used
# to forward *every* attribute to numpy, which meant an effect could use
# something ulab has never had, pass every check here, and then raise
# AttributeError on the board — `np.abs` is the trap (ulab has `carray.abs`
# for complex arrays and nothing else), and a pushed effect that dies on the
# board is dropped from the carousel where nobody sees why. The simulator
# refuses those names instead.
ULAB_API = frozenset("""
    acos acosh arange arctan2 argmax argmin argsort around array asin asinh
    atan atanh bool ceil clip concatenate cos cosh cross degrees diag diff dot
    empty equal erf erfc exp expm1 eye flip float floor full gamma
    get_printoptions int16 int8 interp isfinite isinf lgamma linspace log
    log10 log2 logspace max maximum mean median meshgrid min minimum ndarray
    ndinfo nonzero not_equal ones radians roll set_printoptions sin sinc sinh
    sort sqrt std sum take tan tanh trace trapz uint16 uint8 vectorize where
    zeros
""".split())


def _ulab_getattr(name: str):
    if name.startswith("__"):
        raise AttributeError(name)
    if name not in ULAB_API:
        raise AttributeError(
            f"ulab.numpy has no {name!r} — this is the board's numpy subset, not "
            f"numpy (fx/README.md). An effect using it would import here and "
            f"raise on the panel.")
    return getattr(numpy, name)


def install() -> None:
    """Register `ulab` and `ulab.numpy` in sys.modules (idempotent)."""
    if "ulab" in sys.modules:
        return
    ul_np = types.ModuleType("ulab.numpy")
    ul_np.__dict__.update(_ULAB_NAMES)
    ul_np.__getattr__ = _ulab_getattr  # type: ignore[attr-defined]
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


SEARCH_DIRS: list[Path] = [FX_DIR]


def _dirs(dirs: list[Path] | None) -> list[Path]:
    return list(SEARCH_DIRS if dirs is None else dirs)


def fx_names(dirs: list[Path] | None = None) -> list[str]:
    names = set()
    for d in _dirs(dirs):
        names.update(p.stem for p in d.glob("*.py") if not p.stem.startswith("_"))
    return sorted(names)


def fx_path(name: str, dirs: list[Path] | None = None) -> Path:
    """Where `name` lives: the last directory that has it wins, so an effect
    hermes pushed into the writable directory shadows the seed of the same
    name."""
    for d in reversed(_dirs(dirs)):
        p = d / (name + ".py")
        if p.is_file():
            return p
    raise FileNotFoundError("no effect named %r" % name)


def load(name: str, dirs: list[Path] | None = None):
    """Import <dir>/<name>.py the way the board does: the module sees itself
    under the bare effect name.

    The source is read from the resolved path on every call, so an effect the
    server overwrote in place is re-executed rather than served from a cache.
    The sys.modules entry is keyed on that path, not on the bare name, so a
    candidate being validated in a scratch directory and a live effect of the
    same name on the PVC cannot serve each other's code.
    """
    install()
    path = fx_path(name, dirs)
    key = "ledwall.fx:%s" % path
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return mod


SCOPES = ("frame", "palette", "start")
# A text knob's value rides one control line to the board (`CTL set NAME KEY
# VALUE`, code.py reads at most 192 bytes of it), so it is bounded, and kept
# to printable ASCII: the line is the framing and the board decodes UTF-8 a
# byte at a time. Choice and event options are single words for the same
# reason and because the UI puts each one on a button.
TEXT_MAX = 100
OPTION_MAX = 24
OPTIONS_MAX = 32


def printable(text: str) -> bool:
    return all(" " <= c <= "~" for c in text)


def _options(mod, key, row) -> list[str]:
    opts = row[0]
    if not isinstance(opts, (tuple, list)) or not 1 <= len(opts) <= OPTIONS_MAX \
            or not all(isinstance(o, str) and 1 <= len(o) <= OPTION_MAX and printable(o)
                       and " " not in o for o in opts) or len(set(opts)) != len(opts):
        raise ValueError("%s.KNOBS[%r]: options want 1-%d distinct words of 1-%d "
                         "printable ASCII characters" % (mod.__name__, key, OPTIONS_MAX,
                                                         OPTION_MAX))
    return [str(o) for o in opts]


def knob_schema(mod) -> dict:
    """`KNOBS` as the UI and the server see it, in declaration order. Validates
    the dict the way fx/README.md specifies; raises ValueError naming the
    offending row, so a bad declaration fails in tests, not on the panel.

    Four row shapes, told apart by length and the second field:
    (min, max, step, scope, help) a number   -> {type int|float, default, min, max, step, scope, help}
    (max, "str", help)            text       -> {type str, default, max, help}
    (options, "enum", help)       a choice   -> {type enum, default, options, help}
    (options, "event", help)      one-shot   -> {type event, options, help}
    Text and choices are read every frame (frame scope). An event has no
    global: the board calls the state's `event(KEY, VALUE)` each time one is
    fired, the same value included."""
    out = {}
    for key, row in getattr(mod, "KNOBS", {}).items():
        if not isinstance(row, (tuple, list)) or len(row) not in (3, 5):
            raise ValueError("%s.KNOBS[%r]: want (min, max, step, scope, help), "
                             "(max, 'str', help), (options, 'enum', help) or "
                             "(options, 'event', help)" % (mod.__name__, key))
        if len(row) == 3:
            first, kind, help_ = row
            if kind == "event":
                out[key] = {"type": "event", "options": _options(mod, key, row),
                            "help": str(help_)}
                continue
            if kind not in ("str", "enum"):
                raise ValueError("%s.KNOBS[%r]: a 3-field row is (max, 'str', help), "
                                 "(options, 'enum', help) or (options, 'event', help)"
                                 % (mod.__name__, key))
            if not hasattr(mod, key):
                raise ValueError("%s.KNOBS[%r]: no such global" % (mod.__name__, key))
            default = getattr(mod, key)
            if not isinstance(default, str):
                raise ValueError("%s.%s is %s; a %r knob is a str global"
                                 % (mod.__name__, key, type(default).__name__, kind))
            if kind == "str":
                if type(first) is not int or not 1 <= first <= TEXT_MAX:
                    raise ValueError("%s.KNOBS[%r]: a text knob's max is 1..%d characters"
                                     % (mod.__name__, key, TEXT_MAX))
                if len(default) > first or not printable(default):
                    raise ValueError("%s.%s: the default must be printable ASCII of at "
                                     "most %d characters" % (mod.__name__, key, first))
                out[key] = {"type": "str", "default": default, "max": first,
                            "help": str(help_)}
            else:
                opts = _options(mod, key, row)
                if default not in opts:
                    raise ValueError("%s.%s: default %r is not one of its options"
                                     % (mod.__name__, key, default))
                out[key] = {"type": "enum", "default": default, "options": opts,
                            "help": str(help_)}
            continue
        lo, hi, step, scope, help_ = row
        if not hasattr(mod, key):
            raise ValueError("%s.KNOBS[%r]: no such global" % (mod.__name__, key))
        default = getattr(mod, key)
        if type(default) is int:
            typ = "int"
        elif type(default) is float:
            typ = "float"
        else:
            raise ValueError("%s.%s is %s; a (min, max, step, scope, help) knob is "
                             "an int or a float" % (mod.__name__, key, type(default).__name__))
        if scope not in SCOPES:
            raise ValueError("%s.KNOBS[%r]: scope %r not in %s"
                             % (mod.__name__, key, scope, SCOPES))
        if not (lo <= default <= hi) or step <= 0:
            raise ValueError("%s.KNOBS[%r]: need min <= default <= max, step > 0"
                             % (mod.__name__, key))
        out[key] = {"type": typ, "default": default, "min": lo, "max": hi,
                    "step": step, "scope": scope, "help": str(help_)}
    return out


def knob_coerce(spec: dict, value) -> int | float | str:
    """A knob value as the board will hold it. Numbers: clamp into [min, max],
    snap to the step grid, cast to the knob's type. The board (knob_coerce in
    code.py) clamps and casts the same way but does not snap — float32 drift —
    so values reach it already on-grid. Text: trimmed (the board's line
    parser trims too), bounded, printable ASCII. Choices and events: one of
    the options. ValueError says what is wrong."""
    t = spec["type"]
    if t == "str":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = repr(value)  # a reported text that looked like a number
        if not isinstance(value, str):
            raise ValueError("wants text")
        value = value.strip()
        if len(value) > spec["max"]:
            raise ValueError("longer than %d characters" % spec["max"])
        if not printable(value):
            raise ValueError("printable ASCII only: it travels on one control line")
        return value
    if t in ("enum", "event"):
        if value not in spec["options"]:
            raise ValueError("must be one of %s" % ", ".join(spec["options"]))
        return value
    if isinstance(value, bool):
        raise ValueError("wants a number")
    v = float(value)
    if v != v:  # NaN
        raise ValueError("not a number")
    lo, hi, step = spec["min"], spec["max"], spec["step"]
    v = min(hi, max(lo, v))
    v = lo + round((v - lo) / step) * step
    v = min(hi, max(lo, v))
    if spec["type"] == "int":
        return int(round(v))
    return round(v, 6)


def knob_settings(schema: dict, knobs: dict) -> dict:
    """`knobs` without its events: what the board keeps, reports and replays."""
    return {k: v for k, v in knobs.items() if schema.get(k, {}).get("type") != "event"}


def knob_probes(spec: dict) -> list[tuple[str, object]]:
    """The values a knob must survive, as (label, value): a slider's two
    ends, every choice and every event, and for text the empty string and a
    full-length run of separators and digits — an effect that parses its
    text has to shrug off what it cannot read, since the board will run it."""
    t = spec["type"]
    if t == "str":
        return [("empty", ""), ("full", (":x9-, " * spec["max"])[:spec["max"]].strip())]
    if t in ("enum", "event"):
        return [(o, o) for o in spec["options"]]
    return [("min", spec["min"]), ("max", spec["max"])]


def warmup_of(mod) -> float | None:
    """The effect's `WARMUP_S` in seconds, or None when it sets none. Raises
    ValueError for anything else, so a bad value fails the contract (the PUT
    validator, tests/test_fx.py) rather than a bake."""
    if not hasattr(mod, "WARMUP_S"):
        return None
    v = mod.WARMUP_S
    if isinstance(v, bool) or not isinstance(v, (int, float)) \
            or not 0 <= v <= WARMUP_MAX_S:
        raise ValueError("%s.WARMUP_S must be a number of seconds, 0..%g, not %r"
                         % (mod.__name__, WARMUP_MAX_S, v))
    return float(v)


def fx_catalog(dirs: list[Path] | None = None) -> dict:
    """Every effect's static description for `GET /fx`.

    The module docstring is two things: its first line is the caption the UI
    puts under the picture, and everything after it is the effect's own notes
    — how it works, what the knobs do to it, what to try. They ship with the
    code they describe, so an effect can never end up with someone else's
    explanation.

    `origin` says where the file came from: "seed" for the effects in the
    repo, "user" for one pushed into a writable directory."""
    cat = {}
    dirs = _dirs(dirs)
    for name in fx_names(dirs):
        path = fx_path(name, dirs)
        mod = load(name, dirs)
        doc, notes = split_doc(mod.__doc__)
        cat[name] = {"size": int(mod.SIZE), "fps": int(mod.FPS),
                     "doc": doc, "notes": notes, "knobs": knob_schema(mod),
                     "warmup_s": warmup_of(mod),
                     "origin": "seed" if path.parent == FX_DIR else "user"}
    return cat


def split_doc(text: str | None) -> tuple[str, str]:
    """A module docstring split into (caption, notes): the first line, and the
    rest dedented by its common indent — not per line, so nested bullets and
    fenced code in the notes survive as markdown."""
    lines = (text or "").strip("\n").splitlines()
    if not lines:
        return "", ""
    rest = textwrap.dedent("\n".join(lines[1:])).strip("\n")
    return lines[0].strip(), rest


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

    def __init__(self, name: str, dirs: list[Path] | None = None,
                 seed: int | None = None,
                 default_fps: float = FLAT_OUT_FPS, knobs: dict | None = None):
        if seed is not None:
            import random
            random.seed(seed)
            numpy.random.seed(seed)
        self.mod = load(name, dirs)
        self.name = name
        self.size = int(self.mod.SIZE)
        if self.size <= 0 or PANEL % self.size:
            raise ValueError("%s: SIZE %d does not tile %dx%d"
                             % (name, self.size, PANEL, PANEL))
        self.scale = PANEL // self.size
        self.clock = Clock(self.mod.FPS or default_fps)
        if hasattr(self.mod, "time"):
            self.mod.time = self.clock
        self.knobs = knob_schema(self.mod)
        # Knobs land before palette()/start() so start-scope values are
        # built in, like the board re-applying its sticky overrides on open;
        # events fire once the state exists, as the board fires the ones
        # queued for an effect that was not running yet.
        fire = []
        for key, value in (knobs or {}).items():
            v = knob_coerce(self.knobs[key], value)
            if self.knobs[key]["type"] == "event":
                fire.append((key, v))
            else:
                setattr(self.mod, key, v)
        self.pal = Palette(256)
        self.mod.palette(self.pal)
        self.state = self.mod.start(self.size)
        if any(k["type"] == "event" for k in self.knobs.values()) \
                and not callable(getattr(self.state, "event", None)):
            raise ValueError("%s declares event knobs, but what start() returns has "
                             "no event(KEY, VALUE) method" % name)
        for key, v in fire:
            self.state.event(key, v)
        self.frames = 0

    def set(self, key: str, value) -> int | float | str:
        """Change a knob on the running effect, doing what the board does
        for its scope (nothing at all when the value is unchanged, as on the
        board), or fire an event. Returns the coerced value."""
        spec = self.knobs[key]
        v = knob_coerce(spec, value)
        if spec["type"] == "event":
            self.state.event(key, v)
            return v
        if v == getattr(self.mod, key):
            return v
        setattr(self.mod, key, v)
        if spec.get("scope") == "palette":
            self.mod.palette(self.pal)
        elif spec.get("scope") == "start":
            self.state = self.mod.start(self.size)
        return v

    def frame(self):
        idx = self.state.frame()
        self.frames += 1
        self.clock.tick()
        return idx

    def warm_up(self, seconds: float) -> int:
        """Run `seconds` of board time unseen, at the effect's own pace (its
        FPS, or FLAT_OUT_FPS when it runs flat out) whatever rate the caller
        reads frames at afterwards: a step-per-frame simulation (ripples,
        gray_scott) needs its steps, not a wall-clock span at a slower rate.
        Returns the number of frames run."""
        pace = self.mod.FPS or FLAT_OUT_FPS
        n = round(seconds * pace)
        dt, self.clock.dt = self.clock.dt, 1.0 / pace
        try:
            for _ in range(n):
                self.frame()
        finally:
            self.clock.dt = dt
        return n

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
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="knob override (repeatable); only with one fx")
    ap.add_argument("--knobs", action="store_true",
                    help="print each effect's KNOBS schema and exit")
    args = ap.parse_args(argv)
    names = [args.fx] if args.fx else fx_names()
    if args.knobs:
        for name, info in fx_catalog().items():
            if name in names:
                print("%s  %dx%d fps %s  %s" % (name, info["size"], info["size"],
                                                info["fps"] or "max", info["doc"]))
                for key, k in info["knobs"].items():
                    if k["type"] in ("int", "float"):
                        rng = "[%s..%s step %s]  %-7s" % (k["min"], k["max"], k["step"],
                                                          k["scope"])
                    elif k["type"] == "str":
                        rng = "text of at most %d" % k["max"]
                    else:
                        rng = "one of %s" % "|".join(k["options"])
                    print("  %-14s %-5s %8s  %s %s" % (key, k["type"], k.get("default", ""),
                                                     rng, k["help"]))
        return 0
    if args.set and len(names) != 1:
        ap.error("--set needs an fx name")
    knobs = dict(s.split("=", 1) for s in args.set)
    for name in names:
        sim = Sim(name, seed=args.seed, knobs=knobs)
        for _ in range(args.warmup):
            sim.frame()
        if args.gif:
            write_gif(sim, args.gif, args.frames, fps=sim.mod.FPS or 20)
            print("wrote", args.gif)
            sim = Sim(name, seed=args.seed, knobs=knobs)
        s = sim.stats(args.frames)
        print("%-12s %dx%d  lum mean %5.1f  min %5.1f  max %5.1f  peak %3d  "
              "moving %3.0f%%  sim %5.0f fps"
              % (s["fx"], s["size"], s["size"], s["mean_lum"], s["min_lum"],
                 s["max_lum"], s["peak"], 100 * s["moving"], s["sim_fps"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
