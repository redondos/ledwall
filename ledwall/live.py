"""Frame sources for live streaming, and the worker that runs live scripts.

The server's Streamer (visualsgen/server.py) pulls RGB frames from one of
these and writes them to a board's TCP frame port:

- `PatternSource`: the bake generators (`ledwall.gen`), rendered on the fly.
- `FxSource`: an on-board effect (`fx/*.py`) run under the ulab -> numpy
  simulator (`ledwall.fxsim`) — no allocation budget here, so it can run at
  full rate with every knob live.
- `ScriptSource`: a **live script** (`live/*.py`, contract in live/README.md)
  run in a *worker process* (`python -m ledwall.live --worker`). A script is
  arbitrary Python someone just wrote — hermes, on request — so it gets its
  own interpreter, a frame deadline, and a kill, never the server's thread.

All three share one surface: `knobs` (schema), `set(key, value)` applied
live, `frame(t) -> (H, W, 3) uint8`, `close()`. Pacing and brightness cap
belong to the Streamer, not the source.

Worker protocol (one script per process, stdio only):
  stdin  : JSON lines  {"set": {KEY: VALUE}}  |  {"frame": t}  |  {"quit": true}
  stdout : for each "frame", exactly W*H*3 raw bytes (RGB, row-major)
  stderr : one JSON line at start — {"ok": true, "doc", "knobs", "fps"} or
           {"error": "...traceback..."} — then one JSON line per failure.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import select
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import numpy as np

from ledwall import fxsim
from ledwall.geometry import Geometry

SEED_LIVE_DIR = Path(__file__).resolve().parent.parent / "live"
LIVE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
FRAME_DEADLINE_S = 2.0   # a script that cannot produce a frame in this long is dead
START_DEADLINE_S = 8.0   # import + first frame (numpy warm-up, fonts)
SCRIPT_MAX_BYTES = 256 * 1024
SCRIPT_FPS_DEFAULT = 10.0


# ---------------------------------------------------------------------------
# the script contract, shared by the worker (runs it) and the host (checks it)

def load_script(path: Path):
    """Import live/<id>.py as a fresh module (bare module name, like fx/)."""
    name = "live_" + path.stem.replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules.pop(name, None)
    spec.loader.exec_module(mod)
    if not callable(getattr(mod, "start", None)):
        raise ValueError("live script needs `def start(geo)` returning an object with .frame(t)")
    return mod


def script_schema(mod) -> dict:
    """KNOBS as the UI sees it. Same rules as fx (fxsim.knob_schema) plus
    `str` and `enum` knobs: (max, "str", help) / (options, "enum", help)."""
    out = {}
    for key, row in getattr(mod, "KNOBS", {}).items():
        if not hasattr(mod, key):
            raise ValueError(f"KNOBS[{key!r}]: no such global")
        default = getattr(mod, key)
        if isinstance(default, str):
            if len(row) == 3 and row[1] == "str":
                out[key] = {"type": "str", "default": default, "max": int(row[0]),
                            "help": str(row[2])}
            elif len(row) == 3 and row[1] == "enum":
                opts = [str(o) for o in row[0]]
                if default not in opts:
                    raise ValueError(f"KNOBS[{key!r}]: default {default!r} not in options")
                out[key] = {"type": "enum", "default": default, "options": opts,
                            "help": str(row[2])}
            else:
                raise ValueError(f"KNOBS[{key!r}]: a str global wants (max, 'str', help) "
                                 f"or (options, 'enum', help)")
            continue
        if len(row) != 5:
            raise ValueError(f"KNOBS[{key!r}]: want (min, max, step, scope, help)")
        lo, hi, step, scope, help_ = row
        typ = "int" if type(default) is int else "float" if type(default) is float else None
        if typ is None:
            raise ValueError(f"{key} is {type(default).__name__}; knobs are int, float, str or enum")
        if scope not in fxsim.SCOPES:
            raise ValueError(f"KNOBS[{key!r}]: scope {scope!r} not in {fxsim.SCOPES}")
        if not (lo <= default <= hi) or step <= 0:
            raise ValueError(f"KNOBS[{key!r}]: need min <= default <= max, step > 0")
        out[key] = {"type": typ, "default": default, "min": lo, "max": hi, "step": step,
                    "scope": scope, "help": str(help_)}
    return out


def coerce(spec: dict, value):
    """Validate/coerce one knob value against its schema entry."""
    t = spec["type"]
    if t == "str":
        if not isinstance(value, str):
            raise ValueError("wants a string")
        if len(value) > spec["max"]:
            raise ValueError(f"longer than {spec['max']} characters")
        return value
    if t == "enum":
        if value not in spec["options"]:
            raise ValueError(f"must be one of {', '.join(spec['options'])}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("wants a number")
    return fxsim.knob_coerce(spec, value)


def check_frame(px, geo: Geometry) -> np.ndarray:
    arr = np.asarray(px)
    if arr.shape != (geo.height, geo.width, 3):
        raise ValueError(f"frame is {arr.shape}, want ({geo.height}, {geo.width}, 3)")
    if arr.dtype != np.uint8:
        if np.issubdtype(arr.dtype, np.floating):
            arr = np.clip(arr, 0.0, 1.0 if arr.max() <= 1.0 else 255.0)
            if arr.max() <= 1.0:
                arr = arr * 255.0
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr)


# ---------------------------------------------------------------------------
# worker side

def _worker(path: str, width: int, height: int) -> int:
    geo = Geometry(width, height)
    err_out = sys.stderr
    out = sys.stdout.buffer
    try:
        mod = load_script(Path(path))
        schema = script_schema(mod)
        state = mod.start(geo)
        if not callable(getattr(state, "frame", None)):
            raise ValueError("start(geo) must return an object with .frame(t)")
        doc, notes = fxsim.split_doc(mod.__doc__)
        fps = float(getattr(mod, "FPS", SCRIPT_FPS_DEFAULT) or SCRIPT_FPS_DEFAULT)
    except Exception:
        err_out.write(json.dumps({"error": traceback.format_exc()}) + "\n")
        err_out.flush()
        return 1
    err_out.write(json.dumps({"ok": True, "doc": doc, "notes": notes,
                              "knobs": schema, "fps": fps}) + "\n")
    err_out.flush()
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("quit"):
            break
        if "set" in msg:
            for key, value in msg["set"].items():
                spec = schema.get(key)
                if spec is None:
                    continue
                try:
                    v = coerce(spec, value)
                    setattr(mod, key, v)
                    if spec.get("scope") == "start":
                        state = mod.start(geo)
                except Exception:
                    err_out.write(json.dumps({"error": traceback.format_exc()}) + "\n")
                    err_out.flush()
            continue
        if "frame" in msg:
            try:
                arr = check_frame(state.frame(float(msg["frame"])), geo)
            except Exception:
                err_out.write(json.dumps({"error": traceback.format_exc()}) + "\n")
                err_out.flush()
                return 2
            out.write(arr.tobytes())
            out.flush()
    return 0


# ---------------------------------------------------------------------------
# host side

class ScriptError(RuntimeError):
    """A live script failed to import, start, or render; .detail is its traceback."""

    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


class ScriptSource:
    """A live script in its own process. frame() blocks up to FRAME_DEADLINE_S."""

    def __init__(self, path: Path, geo: Geometry, knobs: dict | None = None):
        self.path = path
        self.geo = geo
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "ledwall.live", "--worker", str(path),
             str(geo.width), str(geo.height)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        self._lock = threading.Lock()
        self.errors: list[str] = []
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._hello: dict | None = None
        self._hello_event = threading.Event()
        self._stderr_thread.start()
        if not self._hello_event.wait(START_DEADLINE_S):
            self.close()
            raise ScriptError("live script did not start within %gs" % START_DEADLINE_S)
        if "error" in self._hello:
            detail = self._hello["error"]
            self.close()
            raise ScriptError("live script failed to start", detail)
        self.doc = self._hello["doc"]
        self.notes = self._hello.get("notes", "")
        self.knobs = self._hello["knobs"]
        self.fps = float(self._hello["fps"])
        self.values: dict = {}
        for key, value in (knobs or {}).items():
            self.set(key, value)
        self._nbytes = geo.width * geo.height * 3

    def _drain_stderr(self):
        for raw in self.proc.stderr:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if self._hello is None:
                self._hello = msg
                self._hello_event.set()
            elif "error" in msg:
                self.errors.append(msg["error"])
        if self._hello is None:
            self._hello = {"error": "worker exited before saying hello"}
            self._hello_event.set()

    def set(self, key: str, value):
        spec = self.knobs.get(key)
        if spec is None:
            raise KeyError(key)
        v = coerce(spec, value)
        self.values[key] = v
        with self._lock:
            self._send({"set": {key: v}})
        return v

    def _send(self, msg: dict):
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise ScriptError("live script is gone", "\n".join(self.errors[-1:])) from exc

    def frame(self, t: float) -> np.ndarray:
        with self._lock:
            self._send({"frame": t})
            buf = bytearray()
            fd = self.proc.stdout.fileno()
            deadline = time.monotonic() + FRAME_DEADLINE_S
            while len(buf) < self._nbytes:
                left = deadline - time.monotonic()
                if left <= 0:
                    self.close()
                    raise ScriptError("live script took longer than %gs for one frame"
                                      % FRAME_DEADLINE_S, "\n".join(self.errors[-1:]))
                r, _, _ = select.select([fd], [], [], left)
                if not r:
                    continue
                chunk = os.read(fd, self._nbytes - len(buf))
                if not chunk:
                    self.close()
                    raise ScriptError("live script exited while rendering",
                                      "\n".join(self.errors[-1:]))
                buf += chunk
        return np.frombuffer(bytes(buf), dtype=np.uint8).reshape(self.geo.height, self.geo.width, 3)

    def close(self):
        p = self.proc
        if p.poll() is None:
            try:
                p.stdin.write(b'{"quit": true}\n')
                p.stdin.flush()
            except OSError:
                pass
            try:
                p.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2.0)


def describe_script(path: Path, geo: Geometry) -> dict:
    """Start the script once, render frame 0, stop it. What PUT validates
    with, and what the library lists: {doc, knobs, fps}. Raises ScriptError
    with the traceback so the author (hermes) can fix it."""
    src = ScriptSource(path, geo)
    try:
        src.frame(0.0)
        return {"doc": src.doc, "notes": src.notes, "knobs": src.knobs,
                "fps": src.fps}
    finally:
        src.close()


class PatternSource:
    """A bake generator rendered live. text/bg rebuild the renderer in
    place; nothing else of the pattern is a knob."""

    def __init__(self, make_renderer, name: str, geo: Geometry, text: str = "",
                 bg: str = "plasma"):
        self._make = make_renderer
        self.name = name
        self.geo = geo
        self.values = {"text": text, "bg": bg}
        self._render, _ = make_renderer(name, text, bg, geo)
        self.fps = None

    def set(self, key: str, value):
        if key not in ("text", "bg"):
            raise KeyError(key)
        self.values[key] = value
        self._render, _ = self._make(self.name, self.values["text"], self.values["bg"], self.geo)
        return value

    def frame(self, t: float) -> np.ndarray:
        return self._render(t)

    def close(self):
        pass


class FxSource:
    """An on-board effect under the simulator. Virtual clock: the Streamer's
    pacing is the frame rate the effect sees."""

    def __init__(self, name: str, geo: Geometry, fps: float, knobs: dict | None = None):
        if (geo.width, geo.height) != (fxsim.PANEL, fxsim.PANEL):
            raise ValueError(f"fx run on {fxsim.PANEL}x{fxsim.PANEL} panels, not {geo.name}")
        self.sim = fxsim.Sim(name, default_fps=fps, knobs=knobs or {})
        self.sim.clock.dt = 1.0 / fps
        self.knobs = self.sim.knobs
        self.values = fxsim.knob_settings(self.knobs, knobs or {})
        self.fps = None

    def set(self, key: str, value):
        v = self.sim.set(key, value)
        if self.knobs[key]["type"] != "event":  # a fire is not a setting
            self.values[key] = v
        return v

    def frame(self, t: float) -> np.ndarray:
        return self.sim.rgb()

    def close(self):
        pass


class GifSource:
    """A finished GIF played over the frame port instead of from flash: every
    frame decoded once (Pillow composites each one onto the last, so frames
    are whole pictures), then picked by the stream's clock against the GIF's
    own frame durations — the loop runs at its authored speed whatever the
    stream's fps. No knobs of its own."""

    MIN_FRAME_S = 0.02   # browsers' clamp: a 0 or 10 ms delay plays as ~100 ms elsewhere

    def __init__(self, path: Path, geo: Geometry):
        from PIL import Image, ImageSequence
        frames, ends, t = [], [], 0.0
        with Image.open(path) as img:
            for fr in ImageSequence.Iterator(img):
                rgb = fr.convert("RGB")
                if rgb.size != (geo.width, geo.height):
                    raise ValueError(f"{path.name} is {rgb.size[0]}x{rgb.size[1]}, "
                                     f"the panel is {geo.width}x{geo.height}")
                frames.append(np.asarray(rgb, dtype=np.uint8).copy())
                t += max((fr.info.get("duration") or 100) / 1000.0, self.MIN_FRAME_S)
                ends.append(t)
        if not frames:
            raise ValueError(f"{path.name} has no frames")
        self.frames = frames
        self.ends = np.array(ends)
        self.period = t
        self.knobs: dict = {}
        self.values: dict = {}
        self.fps = None

    def set(self, key: str, value):
        raise KeyError(key)

    def frame(self, t: float) -> np.ndarray:
        i = int(np.searchsorted(self.ends, t % self.period, side="right"))
        return self.frames[min(i, len(self.frames) - 1)]

    def close(self):
        pass


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 4 and argv[0] == "--worker":
        return _worker(argv[1], int(argv[2]), int(argv[3]))
    if len(argv) >= 1 and argv[0] != "--worker":
        # `python -m ledwall.live live/clock.py [--gif out.gif] [--set K=V]`:
        # the authoring loop — start it, print its schema, render a few frames.
        import argparse
        ap = argparse.ArgumentParser(description="run a live script the way the server does")
        ap.add_argument("script")
        ap.add_argument("--panel", default="64x64")
        ap.add_argument("--frames", type=int, default=30)
        ap.add_argument("--gif")
        ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
        args = ap.parse_args(argv)
        geo = Geometry.of(args.panel)
        try:
            src = ScriptSource(Path(args.script), geo)
        except ScriptError as exc:
            print(exc, file=sys.stderr)
            print(exc.detail, file=sys.stderr)
            return 1
        try:
            for kv in args.set:
                k, v = kv.split("=", 1)
                src.set(k, v)
            print("%s  fps %g  %s" % (Path(args.script).stem, src.fps, src.doc))
            for key, k in src.knobs.items():
                print("  %-14s %-5s %r  %s" % (key, k["type"], k.get("default"), k["help"]))
            frames = []
            t0 = time.perf_counter()
            for i in range(args.frames):
                frames.append(src.frame(i / src.fps))
            dt = time.perf_counter() - t0
            lum = float(np.mean([f.astype(np.float32).mean() for f in frames]))
            print("%d frames in %.2fs (%.0f fps possible), mean level %.1f/255"
                  % (len(frames), dt, len(frames) / dt if dt else 0, lum))
            if args.gif:
                from PIL import Image
                imgs = [Image.fromarray(f, "RGB") for f in frames]
                imgs[0].save(args.gif, save_all=True, append_images=imgs[1:],
                             duration=round(1000 / src.fps), loop=0)
                print("wrote", args.gif)
            if src.errors:
                print("script errors:", *src.errors, sep="\n", file=sys.stderr)
                return 1
        finally:
            src.close()
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
