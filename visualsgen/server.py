"""led-visualsgen — bake ledwall.gen patterns into GIF loops for both LED panels.

This is modality 2 of the LED pipeline. Modality 1 is the Mac-tethered USB
stream (`ledwall` on the Mac, untouched); modality 3 is each device's own flash
playlist. Here, something upstream (hermes, or a human in the web UI) asks for
a pattern, this service renders it with *the very same generators* the bridge
streams over USB (imported, never forked), and each MatrixPortal holds
`GET /p/<panel>/stream` open over WiFi: the server pushes a one-line
`NEW <etag>` the moment a bake lands, and that panel fetches its own
`GET /p/<panel>/current.gif` and plays it from flash. No Mac in the path, and
no polling cadence — discovery latency is one network round trip.

Two panels, one process:

    m4   MatrixPortal M4   64x32   700KB cap   the wide one on the wall
    s3   MatrixPortal S3   64x64     3MB cap   the square P2.5 panel

One pod rather than one per panel is not a style choice. The panel URL is a
pinned MetalLB VIP because the boards have no DNS and no UI to re-point, and
the gitops repo's `values/microk8s.yaml` documents that 192.0.2.159 was the *last*
free address in the local-addresspool: a second Deployment could not get a
second VIP. So both panels are served from one address, on panel-scoped paths,
out of one RWO PVC (one subdirectory each).

    GET  /                       -> the web UI (visualsgen/ui.html, served verbatim)
    GET  /panels                 -> registry: ids, labels, geometry, caps, aliases
    GET  /status                 -> {"panels": {"s3": {...}, "m4": {...}}}
    POST /pattern                -> multi-target bake; `targets` is REQUIRED
                                    ("both" | id/alias | [ids]); 200 all ok,
                                    207 mixed, single status when all fail
    GET  /p/<panel>/status       -> one panel object
    POST /p/<panel>/pattern      -> bake exactly that panel
    PUT  /p/<panel>/current.gif  -> upload raw image/gif for that panel
    GET  /p/<panel>/current.gif  -> 200 image/gif + strong ETag (304 on INM)
    GET  /p/<panel>/stream       -> 200 text/x-led-stream, held open: `PING`
                                    every 25s, `NEW <etag>` when that panel's
                                    published GIF changes (then close), `BYE`
                                    at the 10-minute cap (client reconnects).
                                    If-None-Match makes a stale client get its
                                    `NEW` immediately on connect.
    GET  /healthz                -> "ok"

`<panel>` is a canonical id or any alias: `big screen`, `old display`, `64x32`
all mean `m4`. Aliases exist because humans name these boards in chat, and the
resolver is the one place that knowledge lives.

`GET /current.gif` and `GET /stream` (unscoped) stay bound to `m4`'s device
routes. The M4 hangs on a wall with no OTA path: its firmware predates
panel-scoped paths, so breaking those two URLs would blank it until someone
walks over with a USB cable. They are aliases of the same bound handlers, not
a second implementation.

Everything lives in $DATA_DIR (default ./data, /data in the container), one
subdirectory per panel: `<id>/current.gif`, a `current.json` sidecar so
/status survives a restart, and a `device.json` for that board's last
self-report. Writes are tmp-file + os.replace, so a reader never sees a
half-written GIF. A pre-0.3.0 flat layout is migrated into `m4/` on startup.

Concurrency: ThreadingHTTPServer, but ONE lock serializes every bake across
both panels. Geometry is a per-panel `Geometry` object now, so sizes cannot
race; the lock is kept because a bake is CPU-heavy (one render at a time
keeps the pod responsive) and because the panels' bakes share a scratch file
path convention. A bake is ~0.2s, the only writers are hermes and a human,
and a `targets: both` request bakes twice in sequence under that one lock.
Reads never take it (served bytes are an immutable in-memory snapshot), and
/stream waiters sit in a per-panel Condition the publish path notifies.

    ./server.py --port 8080 --data-dir ./data
"""

import argparse
import hashlib
import hmac
import io
import json
import math
import os
import contextlib
import concurrent.futures
import copy
import random
import re
import shutil
import signal
import socket
import threading
import time
import traceback
import zlib
from datetime import date, datetime, time as dtime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
from PIL import Image, ImageSequence

# ledwall.gen is the pattern source of truth: same generators, same exact-loop
# math, same GIF exporter the flash playlist was built with. The package is
# installed into the image (and into uv's project env locally), so there is
# no path to resolve.
import ledwall
from ledwall import boardweb, fxsim, gen, geometry, live
from ledwall.firmware import m4_bundle, strip_source
from ledwall.sink import TcpSink, rgb888_to_frame

PATTERNS = gen.PATTERNS
BACKGROUNDS = gen.BACKGROUNDS

# Served at GET /. Lives beside this file and is COPYied into the image.
UI_FILE = Path(__file__).resolve().parent / "ui.html"


class Panel:
    """One physical display: routing id, geometry, and its own size budget."""

    __slots__ = ("id", "label", "width", "height", "cap", "aliases", "geo",
                 "stream_host", "takes_slots", "model", "runs_fx")

    def __init__(self, id: str, label: str, width: int, height: int, cap: int,
                 aliases: tuple[str, ...], takes_slots: bool = False,
                 model: str | None = None, runs_fx: bool = False):
        self.id = id
        self.label = label
        self.width = width
        self.height = height
        self.cap = cap
        self.aliases = aliases
        self.geo = geometry.Geometry(width, height)
        # Where this board listens for live frames (its TCP frame port), if
        # the server has a leg onto its network: env STREAM_HOST_<ID>. Unset
        # = no `stream` kind for this panel. The M4 has no frame port.
        self.stream_host = os.environ.get("STREAM_HOST_" + id.upper()) or None
        # Whether this board's firmware understands `pull`/`drop` — i.e. whether
        # the server can replace what is on its flash over WiFi. Both boards
        # do today (the S3 since its code.py gained slot_pull/slot_drop).
        # Without this the slot API would store a file, relay a line the board
        # ignores, and answer 202 forever: a refusal is the honest answer.
        self.takes_slots = takes_slots
        # The hardware model, which is what a scene belongs to: every board of
        # one model has the same geometry and the same firmware abilities, so
        # a scene written for one plays on all of them. One board per model
        # today, so the id doubles as the model; a second S3 gets its own id
        # and model "s3".
        self.model = model or id
        # Whether the firmware runs Python effects itself (`fx NAME`). The M4
        # has no effect engine: an fx step there could only fail at play time.
        self.runs_fx = runs_fx

    @property
    def geometry(self) -> str:
        """The key geometry.PANELS uses — the same string in both codebases."""
        return self.geo.name

    def info(self) -> dict:
        return {
            "panel": self.id,
            "label": self.label,
            "width": self.width,
            "height": self.height,
            "geometry": self.geometry,
            "cap_bytes": self.cap,
            "aliases": list(self.aliases),
            "stream": self.stream_host is not None,
            "slots": self.takes_slots,
            "model": self.model,
            "fx": self.runs_fx,
        }


# The registry. Adding a third display is this tuple plus a firmware flash;
# nothing downstream hardcodes two panels (the UI iterates /panels, and the
# stores are built from this list).
#
# The M4's 700KB number is no longer a filesystem size: it is the largest
# single loop that panel will ever be asked to hold, and the slot budget
# keeps that many bytes in reserve so a full-size served loop always fits
# beside the carousel. How much room the carousel actually has comes from
# the board itself (X-Flash-Free), not from this number. The S3 has 8MB of
# flash and its own store, so full-resolution 64x64 loops get 3MB.
#
# On the aliases: `big` is the M4 and `small` is the S3, from the user
# verbatim, and it is about the physical panels — the S3's is a 160x160mm
# P2.5 square (Adafruit 3649), the M4's is the wide one on the wall. It is
# NOT about pixel count, where the S3's 4096 is the larger number. Do not
# "correct" this mapping; change it only if the hardware moves.
# Listed S3 first: its effects are what the owner changes most, and this
# order is the order /panels, /status and the UI list them in.
PANELS = (
    Panel("s3", "MatrixPortal S3", 64, 64, 3 * 1024 * 1024,
          ("64x64", "small", "small screen", "small display",
           "new", "new screen", "new display"), takes_slots=True, runs_fx=True),
    Panel("m4", "MatrixPortal M4", 64, 32, 700 * 1024,
          ("64x32", "big", "big screen", "big display",
           "old", "old screen", "old display", "wall"), takes_slots=True),
)

# Which panel the unscoped /current.gif and /stream aliases mean. This is the
# board whose deployed firmware predates panel-scoped routes.
LEGACY_PANEL = "m4"

# The firmware the boards pull for themselves. The M4's ESP32 is a SPI
# co-processor with no HTTP server of its own, so nothing can push code.py to
# it; the image that serves this file is the delivery channel, and a board
# polls this route with If-None-Match until a rebuild changes the answer.
# The M4's code.py is a loader, and the program itself (app.py) travels
# inside it precompiled: the Dockerfile runs mpy-cross on app.py and the
# route appends the .mpy as comment lines (ledwall.firmware.m4_bundle). An
# image without the .mpy carries no M4 firmware at all, on purpose.
FIRMWARE_ROOT = Path(os.environ.get("FIRMWARE_DIR")
                     or Path(__file__).resolve().parent.parent / "boards")
FIRMWARE_FILES = {"m4": ("matrixportal-m4/code.py", "matrixportal-m4/m4app.mpy"),
                  "s3": ("matrixportal-s3/code.py", None)}


def _norm(name: str) -> str:
    """Fold a human's spelling into a lookup key.

    Lowercase, collapse runs of whitespace/hyphen/underscore to one space,
    drop a leading article. `The Big-Screen` and `big screen` land together.
    """
    key = re.sub(r"[\s\-_]+", " ", name.strip().lower())
    return key[4:] if key.startswith("the ") else key


def _build_index() -> dict[str, Panel]:
    index: dict[str, Panel] = {}
    for panel in PANELS:
        if panel.geometry not in geometry.PANELS:
            # Fail at import, not at the first bake: a geometry this server
            # advertises but ledwall.gen cannot render is a packaging error.
            raise RuntimeError(
                "panel %s is %s, which ledwall.gen does not know (%s)"
                % (panel.id, panel.geometry, ", ".join(geometry.PANELS))
            )
        for key in (panel.id,) + panel.aliases:
            key = _norm(key)
            if index.setdefault(key, panel) is not panel:
                raise RuntimeError(f"alias {key!r} is claimed by two panels")
    return index


PANEL_INDEX = _build_index()

# Subtracted from the device-reported free space before comparing: FAT
# cluster slop plus the etag sidecar the device writes next to the gif.
FLASH_MARGIN = 8 * 1024
MAX_JSON_BYTES = 16 * 1024

# Held-stream protocol (GET /p/<panel>/stream). PING keeps NAT conntrack and
# the device's liveness window fed; the cap bounds how long a silently-dead
# peer can park a handler thread, and a healthy device just reconnects
# (~450 ms, amortized over 10 minutes). The send timeout covers the other
# half: a peer that vanished mid-hold fails the next write instead of
# blocking forever.
STREAM_PING_S = 25.0
STREAM_MAX_S = 600.0
STREAM_SEND_TIMEOUT_S = 10.0

# fx previews: the numpy simulator renders PREVIEW_FRAMES frames of an
# effect with the requested knob values, panel-sized, so a slider can be
# judged before the board hears about it. One render at a time (the
# simulator swaps module globals), a small LRU keyed by the knob tuple.
PREVIEW_FRAMES = 48
PREVIEW_FPS = 12
PREVIEW_CACHE = 64

DEFAULT_FPS = 25          # GIF delays are centisecond-quantized; 25 is exact
DEFAULT_COLORS = 32       # what the flash playlists are baked with
PATTERN_DEFAULTS = {"text": "", "bg": "plasma", "seconds": None,
                    "fps": DEFAULT_FPS, "colors": DEFAULT_COLORS}
MAX_SECONDS = 30.0
MAX_TEXT_CHARS = 200


def log(msg: str):
    print(msg, flush=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _etag(data: bytes) -> str:
    """Strong ETag: quoted sha256 prefix. The device persists this verbatim."""
    return '"%s"' % hashlib.sha256(data).hexdigest()[:32]


def fmt_knob(value) -> str:
    """A knob value as the control grammar carries it: `200`, `0.988`, or the
    text itself (the rest of the line; fxsim.knob_coerce kept it to one)."""
    if isinstance(value, str):
        return value
    return str(value) if isinstance(value, int) else repr(float(value))


def knob_from_word(raw: str):
    """A reported value back to its type: `200` and `0.988` (written the way
    Python writes them back) are numbers, anything else is text. `007` or
    `1.50` stay text, so a text knob that happens to look like a number
    round-trips intact (fxsim.knob_coerce turns a number back into text)."""
    if re.fullmatch(r"-?(0|[1-9]\d*)", raw):
        return int(raw)
    try:
        v = float(raw)
    except ValueError:
        return raw
    return v if repr(v) == raw else raw


class Previewer:
    """Renders `GET /fx/<name>/preview.gif?KEY=VALUE…` through the simulator."""

    def __init__(self, catalog: dict):
        self.catalog = catalog
        self._lock = threading.Lock()
        self._cache: dict[tuple, bytes] = {}

    def knobs_from_query(self, name: str, query: str) -> dict:
        """Coerce the query's knobs exactly as POST /knob would; unknown
        keys are a 400, so a typo cannot silently preview the defaults."""
        schema = self.catalog[name]["knobs"]
        out = {}
        for key, raw in parse_qsl(query, keep_blank_values=True):
            if key not in schema:
                raise ApiError(400, f"{name} has no knob {key!r}; it has "
                                    f"{', '.join(schema) or 'none'}")
            try:
                out[key] = fxsim.knob_coerce(schema[key], raw)
            except ValueError as exc:
                raise ApiError(400, f"{key}={raw!r}: {exc}")
        return out

    def render(self, name: str, knobs: dict) -> bytes:
        key = (name, tuple(sorted(knobs.items())))
        with self._lock:
            hit = self._cache.pop(key, None)
            if hit is not None:
                self._cache[key] = hit  # most recently used last
                return hit
            sim = fxsim.Sim(name, seed=1, knobs=knobs)
            for _ in range(30):  # warm-up: let drops land, curtains form
                sim.frame()
            buf = io.BytesIO()
            frames = [Image.fromarray(sim.rgb(), "RGB") for _ in range(PREVIEW_FRAMES)]
            frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:],
                           duration=round(1000 / PREVIEW_FPS), loop=0)
            data = buf.getvalue()
            self._cache[key] = data
            while len(self._cache) > PREVIEW_CACHE:
                del self._cache[next(iter(self._cache))]
            return data

    def render_live(self, path: Path, geo: geometry.Geometry, knobs: dict) -> bytes:
        """A few seconds of a live script with these knob values, from a
        worker that is started and stopped for the purpose."""
        # The geometry belongs in the key: the same script at 64x32 and 64x64
        # is two different GIFs, and without it `?panel=m4` was served the
        # S3's square render (found 2026-10-25, when the M4 came back).
        key = ("live", str(path), path.stat().st_mtime_ns, geo.name,
               tuple(sorted(knobs.items())))
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        src = live.ScriptSource(path, geo)
        try:
            for k, v in knobs.items():
                if k in src.knobs:
                    src.set(k, v)
            fps = min(12.0, max(1.0, src.fps))
            n = int(min(PREVIEW_FRAMES, max(4, fps * 4)))
            frames = [Image.fromarray(src.frame(i / fps), "RGB") for i in range(n)]
        finally:
            src.close()
        buf = io.BytesIO()
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:],
                       duration=round(1000 / fps), loop=0)
        data = buf.getvalue()
        with self._lock:
            self._cache[key] = data
            while len(self._cache) > PREVIEW_CACHE:
                del self._cache[next(iter(self._cache))]
        return data

    def render_pattern(self, name: str, panel: Panel, bake_lock: threading.Lock,
                       scratch_dir: Path) -> bytes:
        """A short bake of a generator at the panel's geometry — the library
        thumbnail for `pattern` entries. Patterns are the server's own
        renderers, so the preview is the real thing at 2 s / 12 fps. The
        scratch file goes under $DATA_DIR like bake()'s: the pod's root
        filesystem is read-only, there is no /tmp (0.6.0 shipped blank
        pattern tiles for exactly that)."""
        key = ("pattern", name, panel.id)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        with bake_lock:  # one CPU-heavy render at a time; same lock as bake()
            scratch_dir.mkdir(parents=True, exist_ok=True)
            path = scratch_dir / f"preview-{panel.id}-{name}.scratch.gif"
            try:
                gen.export_gif(str(path), name, "Hello" if name == "text" else "",
                               "plasma", 12.0, 2.0, panel.geo, colors=32)
                data = path.read_bytes()
            finally:
                path.unlink(missing_ok=True)
        with self._lock:
            self._cache[key] = data
        return data


# Flash slots: the GIFs the board's carousel plays off its own filesystem,
# the set this server can replace over WiFi. A name is the file's stem on a
# FAT volume the board writes with 8.3-era code, so: lowercase, digits and
# hyphens, short. The count is what a lap of the carousel and one small
# filesystem can carry; the byte budget is enforced per panel against cap().
SLOT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
SLOT_MAX_FILES = 12
BOARD_NAME_MAX = 32
# Bake bounds for the two generative sources. Narrower than a /pattern bake
# on purpose: a slot is written to flash and then played for hours, so the
# honest knobs are "how long a loop" and "how big a palette", and 20 fps is
# already past what a board decoding from flash holds.
SLOT_SECONDS = (2.0, 30.0)
SLOT_FPS = (2, 20)
SLOT_COLORS = (8, 256)
SLOT_DEFAULTS = {"seconds": 8.0, "fps": 10, "colors": 64}
SLOT_CROSSFADE_S = 0.5
# An on-board effect baked into a slot. The simulator renders it at the S3's
# 64x64 (FxSource refuses anything else), and a panel with fewer rows takes
# the square one of two ways: `squash` averages the rows in groups — the
# whole picture, 2:1 on the M4 — and `crop` keeps the middle rows — true
# proportions, half the picture. Squash is the default because the M4's
# library art is full-frame.
SLOT_FX_GEO = geometry.Geometry(fxsim.PANEL, fxsim.PANEL)
SLOT_FITS = ("squash", "crop")
SLOT_FIT_DEFAULT = "squash"
# Board seconds an effect runs before its loop starts, when neither the
# request (`warmup`) nor the effect (WARMUP_S) says: enough for drops and
# seeds to land, too little for anything that has to grow from a random seed.
SLOT_WARMUP_DEFAULT_S = 3.0
# Sized to the slowest install that still succeeds, because answering "queued"
# for something already on the flash sends someone hunting a failure that is
# not there. Three costs stack, all measured on the M4 on 2026-10-25: a
# ~100 KB body over the mesh (15-40 s, and 0.13.1 retries it once after a
# short read), the reload a slot write now forces (two such downloads leave
# the 192 KB heap too fragmented to open any gif), and the fresh WiFi
# association that reload costs before the board can report at all (~11 s).
# Observed worst landing, retry included: 53 s from request to proof.
SLOT_WAIT_DEFAULT_S = 75.0
SLOT_WAIT_MAX_S = 150.0


def slot_number(body: dict, key: str, bounds: tuple, integer: bool):
    """One bake parameter, refused rather than clamped when out of range:
    a silently shortened loop is a bug report about something else."""
    value = body[key] if key in body else SLOT_DEFAULTS[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or (integer and not isinstance(value, int)):
        raise ApiError(400, f"{key} must be "
                            f"{'an integer' if integer else 'a number'}")
    low, high = bounds
    if not low <= value <= high:
        raise ApiError(400, f"{key} must be between {low:g} and {high:g}, "
                            f"got {value:g} (out of range is refused, not clamped)")
    return int(value) if integer else float(value)


def fit_frame(px: np.ndarray, geo: geometry.Geometry, fit: str) -> np.ndarray:
    """A square effect frame onto a panel as wide and at most as tall: rows
    averaged in groups (`squash`) or the middle rows kept (`crop`)."""
    h = geo.height
    if px.shape[0] == h:
        return px
    if fit == "crop":
        top = (px.shape[0] - h) // 2
        return px[top:top + h]
    k = px.shape[0] // h
    rows = px.reshape(h, k, px.shape[1], 3).astype(np.uint16).sum(axis=1)
    return ((rows + k // 2) // k).astype(np.uint8)


def bake_slot_gif(kind: str, ref: str, panel: Panel, scripts: "LiveLibrary",
                  bake_lock: threading.Lock, scratch_dir: Path,
                  seconds: float, fps: int, colors: int, knobs: dict,
                  fit: str = SLOT_FIT_DEFAULT, warmup: float = 0.0) -> bytes:
    """Render a live script, a test pattern or an on-board effect at this
    panel's geometry into the looping GIF bytes a flash slot holds.

    This is the only route anything generative has onto a board with no
    frame port: the server renders, the board downloads a file. An effect
    runs `warmup` board seconds unseen first, then is fitted frame by frame
    (`fit`). The scratch file goes under $DATA_DIR because the pod's root
    filesystem is read-only and there is no /tmp.
    """
    if kind == "fx" and (panel.geo.width != fxsim.PANEL
                         or fxsim.PANEL % panel.geo.height):
        raise ApiError(400, f"an effect renders at {fxsim.PANEL}x{fxsim.PANEL}; "
                            f"{panel.id} is {panel.geometry} and cannot take one")
    scratch_dir.mkdir(parents=True, exist_ok=True)
    path = scratch_dir / f"slot-{panel.id}-{kind}-{ref}.scratch.gif"
    with bake_lock:  # one CPU-heavy render at a time; same lock as bake()
        src = None
        try:
            if kind == "live":
                try:
                    src = live.ScriptSource(scripts.path(ref), panel.geo, knobs)
                except live.ScriptError as exc:
                    raise ApiError(422, f"{ref}: {exc}", detail=exc.detail) from exc
                render = src.frame
            elif kind == "fx":
                try:
                    src = live.FxSource(ref, SLOT_FX_GEO, float(fps), knobs)
                    src.sim.warm_up(warmup)
                except Exception as exc:
                    raise ApiError(422, f"fx {ref} raised while starting: {exc}",
                                   detail=traceback.format_exc()) from exc

                def render(t):
                    try:
                        px = src.frame(t)
                    except Exception as exc:
                        # The effect's own frame() raised: its fault, like a
                        # refused push. Anything after this (quantising,
                        # writing the scratch file) is the server's, a 500.
                        raise ApiError(422, f"fx {ref} raised while rendering: {exc}",
                                       detail=traceback.format_exc()) from exc
                    return fit_frame(px, panel.geo, fit)
            else:
                render, _ = gen.make_test_renderer(ref, knobs.get("text", ""),
                                                   knobs.get("bg", "plasma"),
                                                   panel.geo)
            try:
                gen.export_loop_gif(str(path), render, float(fps), seconds,
                                    crossfade=SLOT_CROSSFADE_S, colors=colors)
            except live.ScriptError as exc:
                raise ApiError(422, f"{ref}: {exc}", detail=exc.detail) from exc
            return path.read_bytes()
        finally:
            if src is not None:
                src.close()
            path.unlink(missing_ok=True)


SEED_CATALOG_DIR = Path(__file__).resolve().parent.parent / "catalog"
CATALOG_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
CATALOG_MAX_TAGS = 20
CATALOG_MAX_DESCRIPTION = 2000


def stretch_to_s3(raw: bytes) -> bytes:
    """64x32 -> 64x64 by doubling every row (catalog/make_s3.py, verbatim
    method): NEAREST so hand-made pixel art keeps hard edges and no invented
    colours, one shared palette for the whole animation. The aspect change
    is the deliberate trade — the originals are full-bleed scenes, and a
    padded version left half the S3 dark."""
    src = Image.open(io.BytesIO(raw))
    frames, durations = [], []
    for fr in ImageSequence.Iterator(src):
        durations.append(fr.info.get("duration", 100))
        frames.append(fr.convert("RGB").resize((64, 64), Image.NEAREST))
    pal = [f.quantize(colors=64, method=Image.MEDIANCUT) for f in frames]
    buf = io.BytesIO()
    pal[0].save(buf, format="GIF", save_all=True, append_images=pal[1:],
                duration=durations, loop=0, optimize=True, disposal=1)
    return buf.getvalue()


class Catalog:
    """The GIF library every visual lives in.

    Two roots: the seed set baked into the image (`catalog/` in the repo —
    the old led-picker PVC, mirrored once) and the writable set on the pod's
    PVC (`$DATA_DIR/catalog/`), where anything new lands: hermes rendering a
    piece on request, a human uploading one. Same layout in both —
    registry.json, gifs/ (64x32, the M4 original), gifs-s3/ (64x64), src/ —
    and a writable entry shadows a seed entry with the same id. An entry has
    an asset per panel it can play on; no asset = not for that panel. The
    same directories hold the boards' flash playlists (`0-particles.gif` …),
    which is how a board's own `gif NAME` slot gets a preview here."""

    PANEL_DIRS = {"m4": "gifs", "s3": "gifs-s3"}
    GEOMETRY = {"m4": (64, 32), "s3": (64, 64)}

    def __init__(self, seed: Path, user: Path | None = None):
        self.seed = seed
        self.user = user
        self._lock = threading.Lock()
        self._seed_items: dict[str, dict] = {}
        self._user_items: dict[str, dict] = {}
        self._etags: dict[tuple[Path, int, int], str] = {}

    # ---- loading -----------------------------------------------------------

    def load(self):
        self._seed_items = self._load_root(self.seed, "seed")
        if self.user is not None:
            self._user_items = self._load_root(self.user, "user")
        log(f"[catalog] {len(self._seed_items)} seed + {len(self._user_items)} user "
            f"entries ({self.seed}; {self.user})")

    def _load_root(self, root: Path, origin: str) -> dict[str, dict]:
        reg = root / "registry.json"
        if not reg.exists():
            return {}
        try:
            data = json.loads(reg.read_text())
        except ValueError:
            log(f"[catalog] {reg} is not JSON; ignoring that root")
            return {}
        items = {}
        for raw in data.get("patterns", []):
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            item = self._entry(root, raw, origin)
            if item is not None:
                items[item["id"]] = item
        return items

    def _entry(self, root: Path, raw: dict, origin: str) -> dict | None:
        assets = {}
        declared = raw.get("assets") or {}
        base = Path(raw.get("gif") or f"gifs/{raw['id']}.gif").name
        for pid, sub in self.PANEL_DIRS.items():
            path = root / sub / (declared.get(pid) or base)
            if path.exists():
                assets[pid] = path
        if not assets:
            return None
        return {
            "id": raw["id"], "name": raw.get("name") or raw["id"],
            "description": raw.get("description", ""),
            "tags": list(raw.get("tags") or []),
            "created": raw.get("created"),
            "seconds": raw.get("seconds"), "fps": raw.get("fps"),
            "frames": raw.get("frames"), "colors": raw.get("colors"),
            "origin": origin,
            "source": (root / "src" / f"{raw['id']}.py").exists(),
            "assets": {pid: {"bytes": p.stat().st_size, "etag": self.etag_of(p)}
                       for pid, p in assets.items()},
            "_paths": assets,
            # The author's build notes: long, so they stay out of GET /catalog
            # and are served by GET /info/catalog/<id>.
            "_notes": raw.get("notes") or "",
        }

    def etag_of(self, path: Path) -> str:
        """Server-style etag of an asset, so a panel's published loop can be
        matched back to the entry it came from (the M4 reports no slots)."""
        st = path.stat()
        key = (path, st.st_mtime_ns, st.st_size)
        e = self._etags.get(key)
        if e is None:
            e = self._etags[key] = _etag(path.read_bytes())
        return e

    # ---- reads -------------------------------------------------------------

    @property
    def items(self) -> list[dict]:
        merged = dict(self._seed_items)
        merged.update(self._user_items)
        return sorted(merged.values(), key=lambda it: it["name"].lower())

    def public(self) -> list[dict]:
        return [{k: v for k, v in it.items() if not k.startswith("_")} for it in self.items]

    def get(self, item_id: str) -> dict | None:
        return self._user_items.get(item_id) or self._seed_items.get(item_id)

    def asset(self, item_id: str, panel_id: str) -> Path | None:
        item = self.get(item_id)
        return item["_paths"].get(panel_id) if item else None

    def source(self, item_id: str) -> Path | None:
        for root in (self.user, self.seed):
            if root is not None and (root / "src" / f"{item_id}.py").exists():
                return root / "src" / f"{item_id}.py"
        return None

    def flash_gif(self, stem: str, panel_id: str) -> Path | None:
        """A board's own playlist gif by slot name (file stem)."""
        sub = self.PANEL_DIRS.get(panel_id)
        if not sub or "/" in stem or stem.startswith("."):
            return None
        for root in (self.user, self.seed):
            if root is not None and (root / sub / f"{stem}.gif").exists():
                return root / sub / f"{stem}.gif"
        return None

    def id_for_etag(self, etag: str, panel_id: str) -> str | None:
        for it in self.items:
            a = it["assets"].get(panel_id)
            if a and a["etag"] == etag:
                return it["id"]
        return None

    # ---- writes (the user root) -------------------------------------------

    def _writable(self) -> Path:
        if self.user is None:
            raise ApiError(503, "this server has no writable catalog (no DATA_DIR)")
        return self.user

    def _save_user_registry(self):
        root = self._writable()
        root.mkdir(parents=True, exist_ok=True)
        patterns = []
        for it in sorted(self._user_items.values(), key=lambda it: it["id"]):
            row = {k: it[k] for k in ("id", "name", "description", "tags",
                                      "created", "seconds", "fps", "frames", "colors")}
            if it["_notes"]:
                row["notes"] = it["_notes"]
            patterns.append(row)
        _write_atomic(root / "registry.json",
                      json.dumps({"_comment": "led-visualsgen writable catalog; seed set "
                                              "is baked into the image", "patterns": patterns},
                                 indent=2).encode() + b"\n")

    def put_gif(self, item_id: str, data: bytes) -> dict:
        """Store an asset. A 64x32 upload is the M4 original and also yields
        the S3 version (stretch_to_s3); a 64x64 upload is an S3-only asset
        unless a 64x32 one exists too. Returns the entry."""
        if not CATALOG_ID.fullmatch(item_id):
            raise ApiError(400, "catalog ids are 1-48 chars of a-z, 0-9, dash")
        try:
            im = Image.open(io.BytesIO(data))
            size = im.size
            frames, millis = 0, 0
            for fr in ImageSequence.Iterator(im):
                fr.load()
                frames += 1
                millis += fr.info.get("duration") or 0
        except Exception as exc:
            raise ApiError(422, f"undecodable GIF: {exc}") from exc
        if size == self.GEOMETRY["m4"]:
            panel_id = "m4"
        elif size == self.GEOMETRY["s3"]:
            panel_id = "s3"
        else:
            raise ApiError(422, f"logical screen is {size[0]}x{size[1]}; the catalog takes "
                                f"64x32 (the M4 original, S3 version derived) or 64x64")
        cap = next(p.cap for p in PANELS if p.id == panel_id)
        if len(data) > cap:
            raise ApiError(413, f"{len(data)} bytes is over {panel_id}'s cap of {cap}")
        root = self._writable()
        with self._lock:
            (root / "gifs").mkdir(parents=True, exist_ok=True)
            (root / "gifs-s3").mkdir(parents=True, exist_ok=True)
            _write_atomic(root / self.PANEL_DIRS[panel_id] / f"{item_id}.gif", data)
            if panel_id == "m4":
                _write_atomic(root / "gifs-s3" / f"{item_id}.gif", stretch_to_s3(data))
            prev = self._user_items.get(item_id) or self._seed_items.get(item_id) or {}
            raw = {"id": item_id, "name": prev.get("name") or item_id,
                   "description": prev.get("description", ""), "tags": prev.get("tags", []),
                   "created": prev.get("created") or _now_iso()[:10],
                   "seconds": round(millis / 1000.0, 3), "fps": round(frames * 1000 / millis, 1) if millis else None,
                   "frames": frames, "colors": len(im.getpalette() or []) // 3 or None,
                   "notes": prev.get("_notes", "")}
            self._user_items[item_id] = self._entry(root, raw, "user")
            self._save_user_registry()
            log(f"[catalog] {item_id}: {panel_id} asset {len(data)} bytes, {frames} frames"
                + (", S3 version derived" if panel_id == "m4" else ""))
            return self._user_items[item_id]

    def put_meta(self, item_id: str, meta: dict) -> dict:
        """Name, description, tags for an entry (creates the registry row;
        the assets may arrive before or after)."""
        if not CATALOG_ID.fullmatch(item_id):
            raise ApiError(400, "catalog ids are 1-48 chars of a-z, 0-9, dash")
        if not isinstance(meta, dict):
            raise ApiError(400, 'body wants {"name": ..., "description": ..., "tags": [...]}')
        name = meta.get("name")
        if name is not None and (not isinstance(name, str) or not name.strip() or len(name) > 80):
            raise ApiError(400, "name: 1-80 characters")
        desc = meta.get("description", "")
        if not isinstance(desc, str) or len(desc) > CATALOG_MAX_DESCRIPTION:
            raise ApiError(400, f"description: a string of at most {CATALOG_MAX_DESCRIPTION} chars")
        tags = meta.get("tags", [])
        if not isinstance(tags, list) or len(tags) > CATALOG_MAX_TAGS \
                or not all(isinstance(t, str) and 0 < len(t) <= 24 for t in tags):
            raise ApiError(400, f"tags: up to {CATALOG_MAX_TAGS} strings of at most 24 chars")
        root = self._writable()
        with self._lock:
            prev = self._user_items.get(item_id)
            if prev is None:
                seed = self._seed_items.get(item_id)
                if seed is None:
                    raise ApiError(404, f"no catalog entry {item_id!r} yet; PUT /catalog/"
                                        f"{item_id}.gif first")
                # Editing a seed entry: copy its assets into the writable root
                # so the shadowing entry is complete on its own.
                for pid, path in seed["_paths"].items():
                    dst = root / self.PANEL_DIRS[pid] / path.name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not dst.exists():
                        _write_atomic(dst, path.read_bytes())
                prev = self._entry(root, {**{k: seed[k] for k in ("id", "name", "description",
                                                                 "tags", "created", "seconds",
                                                                 "fps", "frames", "colors")},
                                          "notes": seed["_notes"]},
                                   "user")
            raw = {k: prev[k] for k in ("id", "name", "description", "tags", "created",
                                        "seconds", "fps", "frames", "colors")}
            raw["notes"] = prev["_notes"]
            if name is not None:
                raw["name"] = name.strip()
            if "description" in meta:
                raw["description"] = desc.strip()
            if "tags" in meta:
                raw["tags"] = [t.strip().lower() for t in tags]
            self._user_items[item_id] = self._entry(root, raw, "user")
            self._save_user_registry()
            return self._user_items[item_id]

    def put_source(self, item_id: str, text: bytes) -> Path:
        """The generator script behind an entry, so it can be rebuilt or
        tweaked later (hermes writes one per piece)."""
        if not CATALOG_ID.fullmatch(item_id):
            raise ApiError(400, "catalog ids are 1-48 chars of a-z, 0-9, dash")
        if len(text) > 256 * 1024:
            raise ApiError(413, "source over 256 KB")
        root = self._writable()
        with self._lock:
            (root / "src").mkdir(parents=True, exist_ok=True)
            path = root / "src" / f"{item_id}.py"
            _write_atomic(path, text)
            it = self._user_items.get(item_id)
            if it is not None:
                it["source"] = True
            return path

    def delete(self, item_id: str):
        root = self._writable()
        with self._lock:
            if item_id not in self._user_items:
                if item_id in self._seed_items:
                    raise ApiError(409, f"{item_id!r} is part of the seed set baked into the "
                                        f"image; it cannot be deleted here")
                raise ApiError(404, f"no catalog entry {item_id!r}")
            it = self._user_items.pop(item_id)
            for path in it["_paths"].values():
                path.unlink(missing_ok=True)
            (root / "src" / f"{item_id}.py").unlink(missing_ok=True)
            self._save_user_registry()


# The site icon: an 8x8 LED matrix, mostly off, a few cells lit the way the
# aurora effect lights a panel — green low, teal above, one amber spark.
# Drawn with PIL on request (sized by ?size=), so the UI ships no binary.
ICON_CELLS = {  # (col, row) -> rgb; row 7 is the bottom
    (1, 7): (40, 170, 70), (1, 6): (30, 120, 60), (1, 5): (20, 70, 45),
    (2, 7): (60, 200, 90), (2, 6): (45, 165, 85), (2, 5): (30, 110, 70), (2, 4): (20, 70, 60),
    (3, 7): (40, 170, 70), (3, 6): (25, 110, 60),
    (5, 7): (50, 190, 120), (5, 6): (40, 160, 130), (5, 5): (30, 110, 110), (5, 4): (20, 70, 80),
    (6, 7): (40, 160, 90), (6, 6): (28, 115, 75),
    (4, 2): (235, 170, 60),
}
_icon_cache: dict[int, bytes] = {}


def icon_png(size: int) -> bytes:
    data = _icon_cache.get(size)
    if data is not None:
        return data
    im = Image.new("RGB", (size, size), (12, 12, 13))
    px = im.load()
    cell = size / 8.0
    gap = max(1, round(cell * 0.22))
    for cy in range(8):
        for cx in range(8):
            rgb = ICON_CELLS.get((cx, cy), (26, 26, 28))
            x0, y0 = round(cx * cell) + gap, round(cy * cell) + gap
            x1, y1 = round((cx + 1) * cell) - gap, round((cy + 1) * cell) - gap
            for y in range(y0, y1):
                for x in range(x0, x1):
                    px[x, y] = rgb
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    data = _icon_cache[size] = buf.getvalue()
    return data


def black_gif(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("P", (width, height), 0).save(buf, "GIF")
    return buf.getvalue()


def _write_atomic(path: Path, data: bytes):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class ApiError(Exception):
    """Client-visible failure: HTTP status + message, no traceback."""

    def __init__(self, status: int, message: str, detail: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message
        self.detail = detail  # e.g. a live script's traceback, for its author


def resolve_panel(name: str) -> Panel:
    """One id or alias -> Panel. 400 with the full vocabulary on a miss."""
    panel = PANEL_INDEX.get(_norm(name))
    if panel is None:
        raise ApiError(
            400,
            "unknown display %r; use %s (aliases: %s) or 'both'"
            % (name, " / ".join(p.id for p in PANELS),
               ", ".join(sorted(PANEL_INDEX))),
        )
    return panel


def resolve_targets(value) -> list[Panel]:
    """A `targets` field -> the panels to bake, in registry order.

    Accepts "both"/"all", one id/alias, or a list of them. Order is the
    registry's, not the caller's, so a response is comparable between calls
    and a `both` bake always hits the M4 first.
    """
    if value is None:
        raise ApiError(
            400,
            "targets is required: 'both', or %s (aliases accepted). There is "
            "no default display — naming it is what stops a bake landing on "
            "the wrong panel" % " / ".join(p.id for p in PANELS),
        )
    if isinstance(value, str):
        if _norm(value) in ("both", "all", "every", "everything"):
            return list(PANELS)
        names = [value]
    elif isinstance(value, list):
        if not value:
            raise ApiError(400, "targets list is empty")
        if not all(isinstance(v, str) for v in value):
            raise ApiError(400, "targets list must contain strings")
        names = value
    else:
        raise ApiError(400, "targets must be a string or a list of strings")
    wanted = {resolve_panel(n).id for n in names}
    return [p for p in PANELS if p.id in wanted]


def validate_gif(data: bytes, panel: Panel, cap: int) -> tuple[float, int]:
    """Reject anything this panel cannot play. Returns (seconds, frames).

    Checks the GIF signature, that PIL can decode *every* frame (not just the
    header), and that the logical screen is exactly this panel's size — a
    mismatched screen descriptor is the one failure gifio.OnDiskGif cannot
    recover from on the board.
    """
    if len(data) > cap:
        raise ApiError(413, f"gif is {len(data)} bytes, cap is {cap}")
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ApiError(422, "not a GIF (missing GIF87a/GIF89a signature)")
    try:
        img = Image.open(io.BytesIO(data))
        if img.format != "GIF":
            raise ApiError(422, f"PIL decoded this as {img.format}, not GIF")
        if img.size != (panel.width, panel.height):
            raise ApiError(
                422,
                f"logical screen is {img.size[0]}x{img.size[1]}, "
                f"{panel.id} needs {panel.geometry}",
            )
        millis = 0
        frames = 0
        for frame in ImageSequence.Iterator(img):
            frame.load()
            millis += frame.info.get("duration") or 0
            frames += 1
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(422, f"undecodable GIF: {exc}") from exc
    if frames == 0:
        raise ApiError(422, "GIF has no frames")
    return round(millis / 1000.0, 3), frames


STREAM_FPS_DEFAULT = 25.0
STREAM_IDLE_S = 3.0  # boards/matrixportal-s3/code.py IDLE_S: silence this long hands the panel back

# Knobs every stream has, whatever its source; the source adds its own.
STREAM_BASE_KNOBS = {
    "fps": {"type": "float", "default": STREAM_FPS_DEFAULT, "min": 1.0, "max": 30.0,
            "step": 1.0, "scope": "frame", "help": "frames per second sent to the board"},
    "cap": {"type": "float", "default": 1.0, "min": 0.1, "max": 1.0, "step": 0.05,
            "scope": "frame", "help": "brightness cap; 1 = as rendered"},
}


# A board's brightness (0.27.0): one number per board, the fraction of full
# drive everything it shows is scaled by. Opt-in by construction — every board
# starts at 1.0, which is "as rendered", and nothing on the server lowers it
# except the user: the board's own control, or a schedule rule they wrote
# ("30 % at sunset, 100 % at sunrise" is dimming by hour). The floor is not 0:
# off already exists (power), and below ~5 % the panel's 4-bit channels round
# almost every colour to black, which reads as a broken board, not a dim one.
# Where it is applied, and why there: on the board for what the board draws
# itself (gifs, effects — `dim LEVEL` down the held stream, reported back as
# X-Dim), here for frames we send it (multiplied into the stream's own cap).
BRIGHTNESS_MIN = 0.05
BRIGHTNESS_FILE = "brightness.json"


def brightness_level(value) -> float:
    """A requested level as stored: a number in BRIGHTNESS_MIN..1, to two
    decimals (what the board's `dim` line carries). 400 otherwise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not BRIGHTNESS_MIN <= value <= 1.0:
        raise ApiError(400, f"brightness level is a number from {BRIGHTNESS_MIN:g} "
                            f"to 1 (1 = full, as rendered)")
    return round(float(value), 2)


def stream_knob_schema() -> dict:
    """A `stream` (pattern) entry's knobs: the base pair plus text/bg."""
    return {
        **STREAM_BASE_KNOBS,
        "text": {"type": "str", "default": "", "max": MAX_TEXT_CHARS,
                 "help": "the message (text pattern)"},
        "bg": {"type": "enum", "default": "plasma", "options": list(BACKGROUNDS),
               "help": "what runs behind the text"},
    }


def board_web(panel: Panel) -> boardweb.BoardWeb:
    """A client for one panel's CircuitPython web workflow.

    The password is per panel (`env WEB_PASSWORD_<ID>`, a Secret in the
    cluster) and is the only credential this server holds for hardware. It is
    not configured by default: without it `PUT /fx/<name>.py` answers 503 and
    the server can still do everything else, which is the posture we want — an
    effect push is the one operation that writes to a device."""
    host = panel.stream_host
    if host is None:
        raise ApiError(503, f"{panel.id} has no address on the boards' network "
                            f"(env STREAM_HOST_{panel.id.upper()})")
    password = os.environ.get("WEB_PASSWORD_" + panel.id.upper())
    if not password:
        raise ApiError(503, f"this server holds no web-workflow password for "
                            f"{panel.id} (env WEB_PASSWORD_{panel.id.upper()}), "
                            f"so it cannot write to the board's flash")
    return boardweb.BoardWeb(host, password)


# A module name the board can import: snake_case, no dots, no dashes.
FX_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
FX_MAX_BYTES = 64 * 1024


def validate_fx(name: str, scratch: Path) -> dict:
    """Run a candidate effect under the simulator and return its measured
    numbers, or raise ApiError(422) saying which rule it broke.

    This is the fx contract (`fx/README.md`) and the rules `tests/test_fx.py`
    pins, checked against a file that is not on the search path yet. What it
    cannot check is the board-only half: a frame's *allocation*, which numpy
    hides because numpy allocates a temporary for every operation anyway. The
    board is the only honest test of that, and it contains the failure itself
    — `run_fx` drops an effect that raises and unloads the module, like an
    undecodable gif. So this gate proves the shape, the darkness and the
    motion; the panel proves the budget."""
    try:
        mod = fxsim.load(name, [scratch])
    except Exception as exc:
        raise ApiError(422, f"{name} does not import: {exc}",
                       detail=traceback.format_exc()) from exc
    try:
        size = mod.SIZE
        if not isinstance(size, int) or size <= 0 or fxsim.PANEL % size:
            raise ValueError(f"SIZE must be an int dividing {fxsim.PANEL}, not {size!r}")
        if not isinstance(mod.FPS, int) or mod.FPS < 0:
            raise ValueError(f"FPS must be an int >= 0, not {mod.FPS!r}")
        if not (callable(getattr(mod, "palette", None))
                and callable(getattr(mod, "start", None))):
            raise ValueError("needs palette(pal) and start(size)")
        fxsim.knob_schema(mod)  # raises on a malformed KNOBS row
        fxsim.warmup_of(mod)    # and on a WARMUP_S a bake could not use
    except Exception as exc:
        raise ApiError(422, f"{name}: {exc}", detail=traceback.format_exc()) from exc

    try:
        sim = fxsim.Sim(name, dirs=[scratch], seed=1)
        for _ in range(30):  # warm-up: drops and seeds have to land
            sim.frame()
        idx = np.asarray(sim.frame())
        if idx.shape != (sim.size, sim.size) or idx.dtype != np.uint8:
            raise ValueError(f"frame() returned {idx.shape} {idx.dtype}; the board "
                             f"blits ({sim.size}, {sim.size}) uint8 palette indices")
        stats = sim.stats(frames=60)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(422, f"{name} raised while rendering: {exc}",
                       detail=traceback.format_exc()) from exc

    # The same three rules the contract tests enforce, in the same order, so a
    # rejection here reads like the test that would have caught it.
    if not 1.0 <= stats["mean_lum"] <= 85.0:
        raise ApiError(422, f"{name}: mean luminance {stats['mean_lum']:.1f}/255 is "
                            f"outside 1..85 — dark by construction, but it must light up. "
                            f"Put the black in the palette, not in the maths.")
    if stats["peak"] < 64:
        raise ApiError(422, f"{name}: peak {stats['peak']} — nothing in the palette "
                            f"actually lights up")
    if stats["moving"] < 0.9:
        raise ApiError(422, f"{name}: only {stats['moving'] * 100:.0f}% of frames differ; "
                            f"an effect has to move")
    if not (sim.pal.rgb.sum(axis=1) == 0).any():
        raise ApiError(422, f"{name}: no palette entry is exactly black, so the "
                            f"'nothing here' index glows")
    knobs = fxsim.knob_schema(mod)
    for key, k in knobs.items():
        for label, value in fxsim.knob_probes(k):
            try:
                probe = fxsim.Sim(name, dirs=[scratch], seed=1,
                                  knobs={} if k["type"] == "event" else {key: value})
                for _ in range(12):
                    probe.frame()
                if k["type"] == "event":
                    # Fired mid-run, then again on top of itself: a scene
                    # can send the same event while the last one still plays.
                    probe.set(key, value)
                    for _ in range(6):
                        probe.frame()
                    probe.set(key, value)
                    for _ in range(48):
                        probe.frame()
            except Exception as exc:
                what = f"firing {key} {value}" if k["type"] == "event" else f"{key}={value!r}"
                raise ApiError(422, f"{name}: {what} ({label}) breaks it: {exc}. Every "
                                    f"point on a slider, every choice and every event "
                                    f"has to render.",
                               detail=traceback.format_exc()) from exc
    return {"size": sim.size, "fps": int(mod.FPS), "knobs": len(knobs),
            "mean_lum": round(stats["mean_lum"], 1), "peak": int(stats["peak"]),
            "moving": round(stats["moving"], 3)}


class FxLibrary:
    """On-board effects: the seed set baked into the image (`fx/`) and the set
    pushed since, which lives both on the PVC and **on the board's flash**.

    An effect only exists where it runs, so the push *is* the write: validate
    under the simulator, keep the source on the PVC as the record of what was
    sent, write it to the board over the CircuitPython web workflow, and read
    it back to prove the bytes arrived. The board needs no reboot —
    `build_slots()` re-scans `/fx` on every carousel lap — and because the
    effect is on flash it keeps playing with this server deleted, which is the
    whole reason to prefer one over a live script.

    The catalog dict is shared with `Handler.fx` and `Previewer`, so it is
    mutated in place rather than replaced."""

    def __init__(self, seed: Path, user: Path | None, catalog: dict,
                 board):
        self.seed = seed
        self.user = user
        self.catalog = catalog
        self.board = board
        self._lock = threading.Lock()

    def origin(self, name: str) -> str | None:
        info = self.catalog.get(name)
        return info.get("origin") if info else None

    def path(self, name: str) -> Path | None:
        try:
            return fxsim.fx_path(name)
        except FileNotFoundError:
            return None

    def refresh(self):
        fresh = fxsim.fx_catalog()
        self.catalog.clear()
        self.catalog.update(fresh)

    def put(self, name: str, text: bytes) -> dict:
        if not FX_NAME.fullmatch(name):
            raise ApiError(400, "effect names are 1-32 chars of a-z, 0-9 and "
                                "underscore, starting with a letter: the board "
                                "imports the file as a module")
        if len(text) > FX_MAX_BYTES:
            raise ApiError(413, f"effect over {FX_MAX_BYTES // 1024} KB")
        if self.user is None:
            raise ApiError(503, "this server has no writable fx/ (no DATA_DIR)")
        if self.origin(name) == "seed":
            raise ApiError(409, f"{name!r} is part of the seed set baked into the "
                                f"image; change it in the repo and rebuild, or "
                                f"pick another name")
        board = self.board()
        with self._lock:
            scratch = self.user / f".candidate-{name}"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / f"{name}.py").write_bytes(text)
            try:
                measured = validate_fx(name, scratch)
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
            # The board is the thing that has to end up holding it, so it goes
            # first: a flash write that fails must not leave the PVC claiming
            # an effect the panel has never seen.
            try:
                action = board.write(f"fx/{name}.py", text)
                back = board.read(f"fx/{name}.py")
            except boardweb.BoardWebError as exc:
                raise ApiError(502, f"the board would not take it: {exc}") from exc
            if back != text:
                raise ApiError(502, f"the board stored {len(back)} bytes of "
                                    f"{len(text)}; flash write did not land")
            self.user.mkdir(parents=True, exist_ok=True)
            tmp = self.user / f".{name}.tmp.py"
            tmp.write_bytes(text)
            os.replace(tmp, self.user / f"{name}.py")
            self.refresh()
            info = dict(self.catalog[name])
        log(f"[fx] {name}: {action} on the board, {len(text)} bytes, "
            f"mean {measured['mean_lum']}, {measured['knobs']} knobs")
        return {"name": name, "origin": "user", "bytes": len(text),
                "board": action, "checks": measured,
                "doc": info["doc"], "notes": info["notes"], "knobs": info["knobs"]}

    def delete(self, name: str):
        if self.origin(name) is None:
            raise ApiError(404, f"no effect {name!r}")
        if self.origin(name) == "seed":
            raise ApiError(409, f"{name!r} is baked into the image and into the "
                                f"board's own flash; it cannot be deleted here")
        board = self.board()
        with self._lock:
            try:
                board.delete(f"fx/{name}.py")
            except boardweb.BoardWebError as exc:
                raise ApiError(502, f"the board would not drop it: {exc}") from exc
            (self.user / f"{name}.py").unlink(missing_ok=True)
            self.refresh()

class LiveLibrary:
    """Live scripts (live/README.md): the seed set baked into the image and
    the writable set on the PVC, like Catalog. Each entry is described by
    running it once in a worker (doc, knobs, fps), at PUT time and at load."""

    def __init__(self, seed: Path, user: Path | None, geo: geometry.Geometry):
        self.seed = seed
        self.user = user
        self.geo = geo  # the geometry scripts are checked at (the streaming panel's)
        self._lock = threading.Lock()
        self.items: dict[str, dict] = {}

    def load(self):
        for root, origin in ((self.seed, "seed"), (self.user, "user")):
            if root is None or not root.exists():
                continue
            for path in sorted(root.glob("*.py")):
                if not live.LIVE_ID.fullmatch(path.stem):
                    continue
                try:
                    info = live.describe_script(path, self.geo)
                except live.ScriptError as exc:
                    log(f"[live] {path}: {exc}; not listed")
                    continue
                self.items[path.stem] = {"id": path.stem, "origin": origin, **info}
        log(f"[live] {len(self.items)} scripts: {', '.join(sorted(self.items)) or 'none'}")

    def public(self) -> list[dict]:
        return [dict(v) for _, v in sorted(self.items.items())]

    def get(self, item_id: str) -> dict | None:
        return self.items.get(item_id)

    def path(self, item_id: str) -> Path | None:
        for root in (self.user, self.seed):
            if root is not None and (root / f"{item_id}.py").exists():
                return root / f"{item_id}.py"
        return None

    def put(self, item_id: str, text: bytes) -> dict:
        if not live.LIVE_ID.fullmatch(item_id):
            raise ApiError(400, "live ids are 1-48 chars of a-z, 0-9, dash")
        if len(text) > live.SCRIPT_MAX_BYTES:
            raise ApiError(413, f"script over {live.SCRIPT_MAX_BYTES // 1024} KB")
        if self.user is None:
            raise ApiError(503, "this server has no writable live/ (no DATA_DIR)")
        with self._lock:
            self.user.mkdir(parents=True, exist_ok=True)
            tmp = self.user / f".{item_id}.candidate.py"
            tmp.write_bytes(text)
            try:
                info = live.describe_script(tmp, self.geo)
            except live.ScriptError as exc:
                tmp.unlink(missing_ok=True)
                raise ApiError(422, f"{exc}", detail=exc.detail) from exc
            os.replace(tmp, self.user / f"{item_id}.py")
            self.items[item_id] = {"id": item_id, "origin": "user", **info}
            log(f"[live] {item_id}: {info['doc']!r}, {len(info['knobs'])} knobs")
            return self.items[item_id]

    def delete(self, item_id: str):
        with self._lock:
            it = self.items.get(item_id)
            if it is None:
                raise ApiError(404, f"no live script {item_id!r}")
            if it["origin"] == "seed":
                raise ApiError(409, f"{item_id!r} is part of the seed set baked into the "
                                    f"image; it cannot be deleted here")
            (self.user / f"{item_id}.py").unlink(missing_ok=True)
            del self.items[item_id]
            if (self.seed / f"{item_id}.py").exists():  # a shadowed seed resurfaces
                try:
                    self.items[item_id] = {"id": item_id, "origin": "seed",
                                           **live.describe_script(self.seed / f"{item_id}.py", self.geo)}
                except live.ScriptError:
                    pass


class Streamer:
    """Live frames to one board's TCP frame port — modality 1, from the pod.

    One thread pulls frames from a source (ledwall.live: a pattern, an
    effect under the simulator, or a live script in a worker process) at the
    panel's geometry and writes RGB565 frames through ledwall.sink.TcpSink;
    the board shows whatever arrives on :5001 the moment it arrives and hands
    the panel back to its carousel STREAM_IDLE_S after the last frame. So
    "stop" is just closing the socket. One streamer per panel; starting
    another replaces the running one; knobs change in place (set()) without
    a restart. The board's own slot report is not evidence here (it does
    not report "streaming"); the socket's acceptance of frames is."""

    def __init__(self, panel: Panel):
        self.panel = panel
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._source = None
        self._pace = {"fps": STREAM_FPS_DEFAULT, "cap": 1.0}
        self.state: dict | None = None  # kind, name, knobs, started_at, sent, dropped, fps, …
        # The board's brightness (Store.set_brightness), read every frame so a
        # change lands on a running stream without restarting it. Not folded
        # into the stream's `cap` knob: cap is a mean-duty limit that leaves
        # dark frames alone and belongs to the show (a script that runs too
        # hot); this is a straight scale of every pixel that belongs to the
        # board and the hour, the same arithmetic the board's `dim` does to
        # what it draws itself.
        self.brightness = 1.0

    def status(self) -> dict | None:
        with self._lock:
            return dict(self.state) if self.state else None

    def running(self, kind: str, name: str) -> bool:
        st = self.status()
        return bool(st and st["kind"] == kind and st["name"] == name and not st.get("error"))

    def schema(self) -> dict | None:
        """The running stream's full knob schema (base + source)."""
        with self._lock:
            src = self._source
        if src is None:
            return None
        return {**STREAM_BASE_KNOBS, **getattr(src, "knobs", stream_knob_schema() if
                                               self.state and self.state["kind"] == "stream"
                                               else {})}

    def start(self, kind: str, name: str, knobs: dict, source) -> dict:
        """`source` is a ready ledwall.live source; knobs are already coerced
        (validate_show_spec) and the source's own ones already applied."""
        if self.panel.stream_host is None:
            raise ApiError(400, f"{self.panel.id} has no stream host configured "
                                f"(env STREAM_HOST_{self.panel.id.upper()})")
        self.stop()
        try:
            sink = TcpSink(self.panel.stream_host, geometry.STREAM_PORT)
        except OSError as exc:
            source.close()
            raise ApiError(409, f"{self.panel.id} is not listening on "
                                f"{self.panel.stream_host}:{geometry.STREAM_PORT} ({exc}); "
                                f"on USB the frame port is off") from exc
        fps = float(knobs.get("fps") or getattr(source, "fps", None) or STREAM_FPS_DEFAULT)
        with self._lock:
            self._source = source
            self._pace = {"fps": fps, "cap": float(knobs.get("cap", 1.0))}
            self._stop = threading.Event()
            self.state = {"kind": kind, "name": name, "knobs": dict(knobs),
                          "started_at": _now_iso(), "sent": 0, "dropped": 0, "fps": 0.0,
                          "connected": True}
            self._thread = threading.Thread(
                target=self._run, args=(sink, source, self._stop),
                daemon=True, name=f"stream-{self.panel.id}")
            self._thread.start()
        log(f"[stream:{self.panel.id}] {kind} {name} -> {sink.name} at {fps:g} fps")
        return self.status()

    def set(self, key: str, value):
        """Change one knob on the running stream, in place. fps/cap are the
        streamer's; everything else goes to the source. Returns the value."""
        with self._lock:
            src = self._source
            if src is None or self.state is None:
                raise ApiError(409, f"{self.panel.id} is not streaming")
            if key in STREAM_BASE_KNOBS:
                v = fxsim.knob_coerce(STREAM_BASE_KNOBS[key], value)
                self._pace[key] = float(v)
            else:
                schema = getattr(src, "knobs", None) or stream_knob_schema()
                if key not in schema:
                    raise ApiError(400, f"the running stream has no knob {key!r}; it has "
                                        f"{', '.join(list(STREAM_BASE_KNOBS) + list(schema))}")
                try:
                    v = src.set(key, live.coerce(schema[key], value))
                except ValueError as exc:
                    raise ApiError(400, f"{key}: {exc}") from exc
            self.state["knobs"][key] = v
            return v

    def _run(self, sink, source, stop: threading.Event):
        t0 = time.monotonic()
        next_t = t0
        window_t, window_n = t0, 0
        geo = self.panel.geo
        header = geo.frame_header  # MAGIC + length + ~length, as ledwall.cli sends
        try:
            while not stop.is_set():
                now = time.monotonic()
                with self._lock:
                    pace = dict(self._pace)
                px = source.frame(now - t0)
                frame, _duty = rgb888_to_frame(np.ascontiguousarray(px).tobytes(), geo,
                                               pace["cap"], self.brightness)
                ok = sink.write(header + frame)
                with self._lock:
                    if self.state is None:
                        break
                    self.state["sent" if ok else "dropped"] += 1
                    self.state["connected"] = sink.sock is not None
                    window_n += ok
                    if now - window_t >= 1.0:
                        self.state["fps"] = round(window_n / (now - window_t), 1)
                        window_t, window_n = now, 0
                period = 1.0 / pace["fps"]
                next_t += period
                delay = next_t - time.monotonic()
                if delay < -period:  # fell behind: resync rather than burst
                    next_t = time.monotonic()
                elif delay > 0:
                    stop.wait(delay)
        except (ConnectionError, live.ScriptError, ValueError) as exc:
            detail = getattr(exc, "detail", "")
            log(f"[stream:{self.panel.id}] ended: {exc}" + (f"\n{detail}" if detail else ""))
            with self._lock:
                if self.state is not None:
                    self.state["connected"] = False
                    self.state["error"] = str(exc)
                    if detail:
                        self.state["traceback"] = detail
        finally:
            sink.close()
            source.close()

    def stop(self) -> dict | None:
        with self._lock:
            state = self.state
            thread = self._thread
            self.state = None
            self._thread = None
            self._source = None
        if thread is not None:
            self._stop.set()
            thread.join(timeout=5)
            log(f"[stream:{self.panel.id}] stopped after {state['sent'] if state else 0} frames")
        return state

    def wait_frames(self, n: int, timeout: float) -> bool:
        """Landing evidence: the board's socket took n frames."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                st = self.state
                if st is None or st.get("error"):
                    return False
                if st["sent"] >= n:
                    return True
            time.sleep(0.05)
        with self._lock:
            return bool(self.state and self.state["sent"] >= n)


class Snapshot:
    """Immutable view of one panel's currently published GIF."""

    __slots__ = ("data", "etag", "seconds", "source", "updated_at")

    def __init__(self, data: bytes, etag: str, seconds: float, source: str,
                 updated_at: str):
        self.data = data
        self.etag = etag
        self.seconds = seconds
        self.source = source
        self.updated_at = updated_at

    def summary(self) -> dict:
        return {
            "etag": self.etag,
            "bytes": len(self.data),
            "seconds": self.seconds,
            "source": self.source,
        }

    def status(self) -> dict:
        return {
            "etag": self.etag,
            "bytes": len(self.data),
            "seconds": self.seconds,
            "updated_at": self.updated_at,
            "source": self.source,
        }


class GifSlots:
    """One panel's replaceable flash GIFs: `<panel>/gifs/<name>.gif` on disk
    plus a `slots.json` row per file — bytes, ETag, where it came from, when.

    The board pulls these by name and keeps every one of them on a single
    small filesystem at once, so the manifest is also the budget: what is
    already installed is what a new slot has to fit beside. Nothing here
    describes slot 0 — black is synthesised on the board, not a file.
    """

    def __init__(self, panel: Panel, data_dir: Path):
        self.panel = panel
        self.dir = data_dir / "gifs"
        self.manifest = data_dir / "slots.json"
        self._lock = threading.Lock()
        self.items: dict[str, dict] = {}

    def load(self):
        if not self.manifest.exists():
            return
        try:
            data = json.loads(self.manifest.read_text())
        except ValueError:
            log(f"[gifs:{self.panel.id}] {self.manifest} is not JSON; starting empty")
            return
        if not isinstance(data, dict):
            return
        # A row whose file did not survive is a row about nothing: acting on
        # it would tell the board to pull a 404.
        self.items = {k: v for k, v in data.items()
                      if isinstance(v, dict) and self.file(k).exists()}
        if self.items:
            log(f"[gifs:{self.panel.id}] adopted {len(self.items)} slot(s), "
                f"{self.used()} bytes: {', '.join(sorted(self.items))}")
        if len(self.items) != len(data):
            self._save()

    def file(self, name: str) -> Path:
        return self.dir / f"{name}.gif"

    def _save(self):
        _write_atomic(self.manifest, json.dumps(self.items, indent=2, sort_keys=True)
                      .encode() + b"\n")

    def _used(self) -> int:
        return sum(int(row.get("bytes", 0)) for row in self.items.values())

    def _room(self, name: str):
        if name not in self.items and len(self.items) >= SLOT_MAX_FILES:
            raise ApiError(400, f"{self.panel.id} already holds {SLOT_MAX_FILES} "
                                f"gif slots, which is the limit "
                                f"(SLOT_MAX_FILES={SLOT_MAX_FILES}): "
                                f"{', '.join(sorted(self.items))}. Delete one first.")

    def used(self) -> int:
        with self._lock:
            return self._used()

    def list(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in sorted(self.items.items())}

    def get(self, name: str) -> dict | None:
        with self._lock:
            row = self.items.get(name)
            return dict(row) if row is not None else None

    def room(self, name: str):
        """Refuse a thirteenth slot before anything is rendered for it."""
        with self._lock:
            self._room(name)

    def put(self, name: str, data: bytes, source: dict, budget: int,
            bound: str) -> dict:
        """Write the file and its manifest row, or refuse with the sum.

        Both limits are re-checked here, under the lock, because the count
        was checked before the render and the bytes only exist after it.
        """
        row = {"bytes": len(data), "etag": _etag(data), "source": source,
               "at": _now_iso()}
        with self._lock:
            self._room(name)
            others = self._used() - int(self.items.get(name, {}).get("bytes", 0))
            if others + len(data) > budget:
                raise ApiError(
                    413,
                    f"{name}.gif is {len(data)} bytes and {self.panel.id}'s other "
                    f"slots are {others}: {others + len(data)} together, over the "
                    f"{budget} bytes left for slots ({bound}). "
                    f"Delete a slot, or bake with fewer colors, a lower "
                    f"fps, or fewer seconds.")
            self.dir.mkdir(parents=True, exist_ok=True)
            _write_atomic(self.file(name), data)
            self.items[name] = row
            self._save()
        log(f"[gifs:{self.panel.id}] stored {name}.gif: {len(data)} bytes from "
            f"{source['kind']} {source['name']}, etag {row['etag']}")
        return dict(row)

    def drop(self, name: str) -> dict:
        with self._lock:
            row = self.items.pop(name, None)
            if row is None:
                raise ApiError(404, f"{self.panel.id} has no gif slot {name!r}; "
                                    f"it has {', '.join(sorted(self.items)) or 'none'}")
            self.file(name).unlink(missing_ok=True)
            self._save()
        log(f"[gifs:{self.panel.id}] dropped {name}.gif ({row.get('bytes')} bytes)")
        return dict(row)


# What the flash on both boards is rated for, and how the wear estimate is
# made. Both chips (the M4's GD25Q16-class QSPI part, the S3 module's 8 MB
# flash) are rated for at least 100,000 erase cycles per 4 KB sector, and
# CircuitPython does no wear levelling on either: CIRCUITPY is one FAT volume
# written straight onto raw sectors. File data spreads itself across the free
# space, but the FAT and the directory sit in a few fixed sectors that are
# erased on every file the board creates, rewrites or deletes. Those sectors
# wear out first, so the number worth showing is an estimate of *their* erase
# count, not bytes written divided by capacity, which would flatter the chip
# by orders of magnitude. ~4-8 erases of the hottest sector per installed
# file was worked out from FatFs's write pattern (FAT window, directory entry
# on create and close, the old file's entries on replace); 10 is the
# deliberately pessimistic round number. A firmware update writes two files
# (the new code.py and the copy kept as code.py.bak) plus an ETag sidecar; a
# drop rewrites only the metadata. The board cannot report sector wear, so
# all of this is counted from the writes this server caused, nothing more.
FLASH_ENDURANCE_CYCLES = 100_000
WEAR_ERASES = {"slot": 10, "server": 10, "fx": 10, "firmware": 20, "drop": 4}
WEAR_CAUTION = 0.5
WEAR_BAD = 0.9
WEAR_LOG_MAX = 200


class WearLedger:
    """Every flash write this server caused on one board, kept in
    `<panel>/wear.json` so a rollout does not reset the count to zero.

    Kinds: `slot` (a gif install the board's report confirmed), `server` (a
    200 on /server.gif to the board itself), `fx` (an effect pushed over the
    web workflow), `firmware` (the board reporting a new code.py ETag), `drop`
    (a slot delete the board confirmed). Writes the server did not cause —
    USB copies, code.py edits by hand, CircuitPython's own files — are not
    here, and the report says so rather than pretending to be the chip.
    """

    def __init__(self, panel: Panel, data_dir: Path):
        self.panel = panel
        self.path = data_dir / "wear.json"
        self._lock = threading.Lock()
        self.data: dict | None = None

    def load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except ValueError:
            log(f"[wear:{self.panel.id}] {self.path} is not JSON; counting afresh")
            return
        if isinstance(data, dict) and isinstance(data.get("by_kind"), dict):
            self.data = data

    def _fresh(self) -> dict:
        return {"since": _now_iso(), "seeded": None, "writes": 0, "bytes": 0,
                "erases": 0, "by_kind": {}, "log": [], "firmware_etag": None}

    def _add(self, kind: str, name: str, nbytes: int, at: str, seeded: bool):
        d = self.data
        erases = WEAR_ERASES[kind]
        d["writes"] += 1
        d["bytes"] += nbytes
        d["erases"] += erases
        k = d["by_kind"].setdefault(kind, {"writes": 0, "bytes": 0})
        k["writes"] += 1
        k["bytes"] += nbytes
        row = {"at": at, "kind": kind, "name": name, "bytes": nbytes}
        if seeded:
            row["seeded"] = True
        d["log"].append(row)
        d["log"].sort(key=lambda r: r["at"])
        del d["log"][:-WEAR_LOG_MAX]

    def _save(self):
        try:
            _write_atomic(self.path, json.dumps(self.data, indent=1).encode() + b"\n")
        except OSError as exc:   # the write happened either way; say so and go on
            log(f"[wear:{self.panel.id}] cannot persist {self.path}: {exc}")

    def seed(self, rows: list[dict], note: str):
        """Start a ledger that has never existed from what the server still
        remembers: rows of {at, kind, name, bytes}. A lower bound, labelled
        as one; a ledger that already exists is never re-seeded."""
        with self._lock:
            if self.data is not None:
                return
            self.data = self._fresh()
            self.data["seeded"] = {"at": self.data["since"], "writes": len(rows),
                                   "note": note}
            for r in rows:
                self._add(r["kind"], r["name"], int(r["bytes"]),
                          r.get("at") or self.data["since"], True)
            self._save()
        log(f"[wear:{self.panel.id}] new ledger, seeded with {len(rows)} write(s)")

    def record(self, kind: str, name: str, nbytes: int):
        with self._lock:
            if self.data is None:
                self.data = self._fresh()
            self._add(kind, name, int(nbytes), _now_iso(), False)
            self._save()

    def note_firmware(self, etag: str, nbytes: int):
        """The board named the code.py it runs. A tag different from the last
        one it named is a self-update that installed: the new file plus the
        backup copy of the old one, both about this size."""
        if not etag:
            return
        with self._lock:
            if self.data is None:
                self.data = self._fresh()
            prev = self.data.get("firmware_etag")
            if prev == etag:
                return
            self.data["firmware_etag"] = etag
            if prev is not None:
                self._add("firmware", etag, 2 * nbytes, _now_iso(), False)
            self._save()

    def summary(self) -> dict:
        """Badge-sized: what a board card shows."""
        with self._lock:
            d = self.data or self._fresh()
            used = d["erases"] / FLASH_ENDURANCE_CYCLES
            return {"status": "bad" if used >= WEAR_BAD else
                              "caution" if used >= WEAR_CAUTION else "good",
                    "used": round(used, 6), "erases": d["erases"],
                    "endurance": FLASH_ENDURANCE_CYCLES,
                    "writes": d["writes"], "bytes": d["bytes"], "since": d["since"]}

    def report(self) -> dict:
        out = self.summary()
        with self._lock:
            d = copy.deepcopy(self.data or self._fresh())
        per = WEAR_ERASES["slot"]
        out.update({
            "installs_left": max(0, (FLASH_ENDURANCE_CYCLES - d["erases"]) // per),
            "by_kind": d["by_kind"], "seeded": d["seeded"],
            "log": d["log"][::-1],
            "model": {"erases_per_write": WEAR_ERASES,
                      "caution_at": WEAR_CAUTION, "bad_at": WEAR_BAD,
                      "note": "estimated erase cycles on the most-worn 4 KB "
                              "sector (the FAT and directory, rewritten on "
                              "every file write; CircuitPython does no wear "
                              "levelling), counted from the writes this server "
                              "caused, worst case. USB copies, hand edits and "
                              "CircuitPython's own files are not counted."}})
        return out


class Store:
    """One panel's slice of $DATA_DIR: its GIF, sidecars, and stream waiters."""

    def __init__(self, panel: Panel, data_dir: Path, bake_lock: threading.Lock):
        self.panel = panel
        self.dir = data_dir
        self.gif = data_dir / "current.gif"
        self.meta = data_dir / "current.json"
        self.scratch = data_dir / "bake.scratch.gif"
        self.device_file = data_dir / "device.json"
        self.power_file = data_dir / "power.json"
        # Shared across panels: one CPU-heavy render at a time.
        self._bake_lock = bake_lock
        self._device_lock = threading.Lock()
        self.change = threading.Condition()  # this panel's /stream waiters
        self.snapshot: Snapshot | None = None
        # One reusable pattern render, only while its snapshot is current.
        self._last_bake: tuple[dict, Snapshot] | None = None
        self.device: dict | None = None  # {"flash_free": int, "last_seen": iso}
        # The board's X-Boot (issue #30): why its current run started and its
        # last uncaught exception. In memory; the board re-sends it on every
        # connect, and keeps the crash in its own nvm across power cycles.
        self.boot: dict | None = None
        self._device_persisted = 0.0
        # Carousel state and the remote-control relay, both under `change`:
        # slots is the device's X-Slots report from its last /stream connect
        # (in memory only; it is re-sent on every reconnect), ctl_queue holds
        # command lines waiting for the next PING slot on the held stream,
        # streams counts held /stream connections so POST /ctl can refuse
        # honestly when nobody is listening.
        self.slots: list[dict] | None = None
        self.slots_at: str | None = None
        self.ctl_queue: list[str] = []
        self.streams = 0
        # Knob overrides the board reports (X-Knobs) or we just relayed:
        # {fx name: {KEY: value}}; absent key = the module's default.
        self.knobs: dict[str, dict] = {}
        # Landing evidence for show(): the device's last 200 on current.gif,
        # and a counter bumped per X-Slots report (so a waiter can tell a
        # fresh report from the one it started with).
        self.fetched: dict | None = None
        self.slots_seq = 0
        # The firmware the board says it is running: {"etag", "at"} from the
        # X-Firmware header on its last /stream connect. None on a board that
        # has never self-updated — it has no ETag to name, and guessing one
        # from the image would report an update that never happened.
        self.firmware: dict | None = None
        # Why the board's last pull or drop did not take, in its own words.
        self.slot_error: dict | None = None
        # Why the board's last gif would not open (X-Gif-Error): the one
        # failure that turns a panel black on its own, and that was only ever
        # printed to a serial console nobody is attached to.
        self.gif_error: dict | None = None
        # Slots told to `pull` and not yet seen on the board: {name: {seq,
        # bytes, source}}. The report that first lists one after its pull is
        # the flash write, counted through on_installed(store, source, bytes).
        # The board's pull request itself carries no marker to tell it from
        # a browser fetching the same file, so the install is what counts.
        self.pending_pulls: dict[str, dict] = {}
        self.on_installed = None
        # The ETag of the served loop the board holds: what it sent as
        # If-None-Match, or last fetched. Only that loop is on its server slot.
        self.board_etag: str | None = None
        # What `power on` should put back: the show (or scene) that was on
        # the panel when something turned it black. Written to power.json so
        # a restart does not forget what "on" meant — off is the one state
        # the panel itself cannot tell you anything about.
        self.power_resume: dict | None = None
        # The replaceable carousel files this panel carries, as opposed to
        # `slots` above, which is what the board says it is actually holding.
        self.gifs = GifSlots(panel, data_dir)
        # Every flash write this server caused on the board: the wear estimate.
        self.wear = WearLedger(panel, data_dir)
        self.streamer = Streamer(panel)
        # What people call this board ("kitchen S3"); None = its id. Display
        # only, so a write button can name its target once a model has two.
        self.name_file = data_dir / "name.json"
        self.name: str | None = None
        # Brightness, BRIGHTNESS_MIN..1. `brightness` is what the user chose
        # (brightness.json, so a restart keeps a dimmed wall dim); `board_dim`
        # is what the board last said it runs at (X-Dim on connect) or was
        # last sent, None until a board that can dim has reported since this
        # server started — firmware without `dim` never sends the header.
        self.brightness_file = data_dir / BRIGHTNESS_FILE
        self.brightness = 1.0
        self.board_dim: float | None = None

    # ---- lifecycle ---------------------------------------------------------

    def load(self):
        """Adopt existing state on startup (pod restart, PVC reuse)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        self.gifs.load()
        self.wear.load()
        if self.name_file.exists():
            try:
                saved = json.loads(self.name_file.read_text()).get("name")
                self.name = saved if isinstance(saved, str) and saved else None
            except (ValueError, AttributeError):
                pass
        if self.device_file.exists():
            try:
                dev = json.loads(self.device_file.read_text())
                if isinstance(dev.get("flash_free"), int):
                    self.device = dev
                    log(f"[store:{self.panel.id}] adopted device report: {dev}")
            except ValueError:
                pass
        if self.power_file.exists():
            try:
                saved = json.loads(self.power_file.read_text())
                if isinstance(saved.get("resume"), dict):
                    self.power_resume = saved["resume"]
                    log(f"[store:{self.panel.id}] adopted power resume: "
                        f"{self.power_resume}")
            except (ValueError, AttributeError):
                pass
        if self.brightness_file.exists():
            try:
                level = brightness_level(json.loads(self.brightness_file.read_text())["level"])
                self.brightness = self.streamer.brightness = level
                log(f"[store:{self.panel.id}] adopted brightness {level:g}")
            except (ValueError, KeyError, TypeError, ApiError):
                log(f"[store:{self.panel.id}] {self.brightness_file} is unreadable; "
                    f"brightness stays 1")
        if not self.gif.exists():
            log(f"[store:{self.panel.id}] {self.gif} absent; 404 until first bake")
            return
        data = self.gif.read_bytes()
        etag = _etag(data)
        seconds, frames = 0.0, 0
        try:
            seconds, frames = validate_gif(data, self.panel, self.panel.cap)
        except ApiError as exc:
            log(f"[store:{self.panel.id}] existing current.gif is unusable "
                f"({exc.message}); serving it anyway, next bake replaces it")
        meta = {}
        if self.meta.exists():
            try:
                meta = json.loads(self.meta.read_text())
            except ValueError:
                meta = {}
        # Trust the sidecar only if it describes these exact bytes; a crash
        # between the two renames would otherwise mislabel the source.
        if meta.get("etag") == etag:
            source, updated_at = meta.get("source", "unknown"), meta["updated_at"]
        else:
            source = "unknown"
            updated_at = (
                datetime.fromtimestamp(self.gif.stat().st_mtime, timezone.utc)
                .replace(microsecond=0)
                .isoformat()
            )
        self.snapshot = Snapshot(data, etag, seconds, source, updated_at)
        log(f"[store:{self.panel.id}] adopted current.gif: {len(data)} bytes, "
            f"{frames} frames, etag {etag}, source {source}")

    def set_name(self, name):
        if name is not None and not isinstance(name, str):
            raise ApiError(400, "name is a string, or null to forget it")
        name = " ".join((name or "").split())
        if len(name) > BOARD_NAME_MAX or not name.isprintable():
            raise ApiError(400, f"a board name is at most {BOARD_NAME_MAX} printable "
                                f"characters")
        self.name = name or None
        _write_atomic(self.name_file, json.dumps({"name": self.name}).encode() + b"\n")

    # ---- reads -------------------------------------------------------------

    def status(self) -> dict:
        out = self.panel.info()
        out.pop("aliases")  # the registry carries those; status stays compact
        snap = self.snapshot
        out.update(snap.status() if snap else {
            "etag": None, "bytes": 0, "seconds": None,
            "updated_at": None, "source": None,
        })
        out["name"] = self.name
        out["device"] = self.device
        out["boot"] = self.boot
        out["wear"] = self.wear.summary()
        out["slots"] = self.slots
        out["slots_at"] = self.slots_at
        out["streams"] = self.streams
        out["knobs"] = self.knobs
        out["fetched"] = self.fetched
        out["gif_error"] = self.gif_error
        out["firmware"] = self.firmware_status()
        out["current"] = self.current()
        out["now"] = self.now()
        out["stream"] = self.streamer.status()
        out["power"] = self.power_status()
        out["brightness"] = {"level": self.brightness, "board": self.board_dim}
        # The slideshow, when one is running on this panel. Set by main() once
        # the runner exists, because the runner needs a way to show things and
        # that is assembled after the libraries are loaded.
        runner = getattr(self, "scene_runner", None)
        out["scene"] = runner.status() if runner else None
        return out

    def power_status(self) -> dict:
        """Is the panel on, and what does "on" mean for it right now.

        `on` is null rather than false when nothing is known (never baked,
        never reported): a panel the server cannot see is not a panel it can
        claim is off. `resume` is the last thing we took away from it, and
        survives a restart."""
        now = self.now()
        return {"on": None if now is None else now["kind"] != "black",
                "resume": self.power_resume}

    def save_power(self, resume: dict):
        """Remember what to come back to. Written only once black landed, so
        a refused off does not rewrite the memory of the last real one."""
        self.power_resume = resume
        try:
            _write_atomic(self.power_file, json.dumps(
                {"resume": resume, "at": _now_iso()}, indent=2).encode() + b"\n")
        except OSError as exc:   # the panel is off either way; say so and go on
            log(f"[power:{self.panel.id}] cannot persist {self.power_file}: {exc}")

    def brightness_status(self) -> dict:
        """The chosen level, the board's, and in words why they differ."""
        with self.change:
            level, board, online = self.brightness, self.board_dim, self.streams > 0
        out = {"panel": self.panel.id, "level": level, "board": board}
        if not online and board != level:
            out["note"] = (f"{self.panel.id} is not connected; it gets {level:g} "
                           f"when it connects")
        elif online and board is None:
            out["note"] = (f"{self.panel.id}'s firmware does not report X-Dim, so "
                           f"it cannot dim what it draws itself (gifs, effects); "
                           f"streams from the server are dimmed here")
        return out

    def set_brightness(self, level: float) -> dict:
        """Choose a level (already checked by brightness_level) and send it.

        Stored first and always: a board that is off or reconnecting gets it
        from note_dim the moment it is back, so this never refuses the way a
        slot command does. Sent now only to a board that holds its stream and
        has said it can dim; the mirror moves on the strength of the line,
        as set_knob's does, because `dim` does not make the board reconnect —
        its next X-Dim corrects the mirror if the line was lost."""
        with self.change:
            self.brightness = self.streamer.brightness = level
            queued = (self.board_dim is not None and self.streams > 0
                      and self.board_dim != level)
            if queued:
                self.ctl_queue.append(f"dim {level:.2f}")
                self.board_dim = level
                self.change.notify_all()
        try:
            _write_atomic(self.brightness_file, json.dumps(
                {"level": level, "at": _now_iso()}, indent=2).encode() + b"\n")
        except OSError as exc:   # applied either way; it just will not survive a restart
            log(f"[brightness:{self.panel.id}] cannot persist {self.brightness_file}: {exc}")
        log(f"[brightness:{self.panel.id}] {level:g}" + (" (sent)" if queued else ""))
        return {**self.brightness_status(), "queued": queued}

    def note_dim(self, header: str | None) -> str | None:
        """The board's X-Dim on connect: the level it runs at. A board fresh
        from a reboot says 1.00 whatever was chosen (it keeps the level in
        RAM), so a mismatch is the normal case after one. Returns the line
        that puts the chosen level back, for the caller to write on *this*
        connection — not via ctl_queue: a board that reboots does not close
        its old hold, and that ghost (alive until its next write fails) can
        drain the shared queue first and send the line into a dead socket.
        Seen live on the first 0.27.0 update: server mirror 0.30, board
        1.00. No header is firmware without `dim` — older, or what boot.py
        rolled back to — and it is told nothing it would only answer
        `err unknown` to."""
        if header is None:
            with self.change:
                self.board_dim = None
            return None
        try:
            board = round(float(header), 2)
        except ValueError:
            return None  # junk header: ignore, never fail the connect
        with self.change:
            if board == self.brightness:
                self.board_dim = board
                return None
            self.board_dim = self.brightness
            return f"dim {self.brightness:.2f}"

    def firmware_status(self) -> dict:
        """What code.py the panel is running against what this image carries.

        The comparison is between two ETags of the same file served by the
        same route, so `current` is exact: it is the board handing back the
        tag it stored when it installed the bytes. A board that has never
        reported says so (`running: null`) instead of being assumed current
        — the pre-self-update firmware sends no header, and calling that
        up to date would hide exactly the board that needs the USB cable.
        """
        running = self.firmware["etag"] if self.firmware else None
        available = firmware_etag(self.panel)
        out = {"running": running, "available": available,
               "current": bool(running) and running == available,
               "reported_at": self.firmware["at"] if self.firmware else None}
        if self.firmware and self.firmware.get("error"):
            # The board's own account of why its last update did not install.
            # It outranks every note below: a stuck update is the thing to
            # say, not "has never reported".
            out["error"] = self.firmware["error"]
            out["note"] = (f"{self.panel.id} tried to update itself and could "
                           f"not: {self.firmware['error']}")
        elif running is None:
            out["note"] = (f"{self.panel.id} has never sent X-Firmware: either "
                           f"its firmware predates self-update or it has not "
                           f"reconnected since it was flashed by hand")
        elif available is None:
            out["note"] = f"this image carries no firmware for {self.panel.id}"
        return out

    # ---- writes ------------------------------------------------------------

    def publish(self, data: bytes, source: str, seconds: float) -> Snapshot:
        """Atomically replace current.gif + sidecar, then swap the snapshot."""
        snap = Snapshot(data, _etag(data), seconds, source, _now_iso())
        _write_atomic(self.gif, data)
        _write_atomic(
            self.meta,
            json.dumps(
                {
                    "panel": self.panel.id,
                    "etag": snap.etag,
                    "bytes": len(data),
                    "seconds": seconds,
                    "source": source,
                    "updated_at": snap.updated_at,
                },
                indent=2,
            ).encode() + b"\n",
        )
        with self.change:
            self.snapshot = snap  # single attribute rebind: readers see old or new
            self._last_bake = None
            self.change.notify_all()  # every held /stream re-checks its etag
        return snap

    def note_device(self, flash_free: int):
        """Record this panel's self-reported free flash (from a request header).

        In-memory view is always fresh; the sidecar is written only when the
        number changes or 10 minutes have passed, so a reconnect loop cannot
        turn into a PVC write storm.
        """
        with self._device_lock:
            changed = not self.device or self.device.get("flash_free") != flash_free
            self.device = {"flash_free": flash_free, "last_seen": _now_iso()}
            now = time.monotonic()
            if changed or now - self._device_persisted > 600:
                self._device_persisted = now
                _write_atomic(self.device_file,
                              json.dumps(self.device).encode() + b"\n")

    def note_slots(self, header: str):
        """Parse the device's X-Slots header, one `kind:index:name` word per
        carousel slot (`black:0:black server:1:server gif:2:rain *fx:7:aurora`),
        the `*` marking the slot the carousel is on. Kind is the word a
        control command addresses the slot with (`fx NAME`, `gif NAME`,
        `black`, `server`); the UI groups and labels buttons by it."""
        slots = []
        for word in header.split():
            cur = word.startswith("*")
            parts = word.lstrip("*").split(":", 2)
            if len(parts) != 3 or not parts[1].isdigit() or not parts[2] \
                    or parts[0] not in ("black", "server", "fx", "gif"):
                continue
            slots.append({"kind": parts[0], "index": int(parts[1]),
                          "name": parts[2], "current": cur})
        with self.change:
            self.slots = slots or None
            self.slots_at = _now_iso()
            self.slots_seq += 1
            self.change.notify_all()  # a show() waiting for landing evidence

    def note_fetch(self, etag: str):
        """The device downloaded this snapshot (a 200 on its current.gif,
        not a 304): the first half of a `pattern` show's landing evidence."""
        with self.change:
            self.fetched = {"etag": etag, "at": _now_iso()}
            self.board_etag = etag
            self.change.notify_all()

    def note_boot(self, header: str):
        """The board's X-Boot: `reset=… run=…[ crashes=N last=Type: msg @line L]`,
        kept verbatim (it is a diagnostic for people) and logged when it
        changes, so a crash leaves a server log line with a timestamp even
        when nobody is looking at /status."""
        report = "".join(c for c in header.strip() if 32 <= ord(c) < 127)[:240]
        with self.change:
            changed = not self.boot or self.boot["report"] != report
            if changed:
                self.boot = {"report": report, "at": _now_iso()}
        if changed:
            log(f"[boot:{self.panel.id}] {report}")

    def note_firmware(self, header: str, error: str = ""):
        """Record the ETag of the code.py the board says it is running (its
        X-Firmware header, sent on every /stream connect). Kept verbatim and
        not parsed: it is this server's own ETag handed back, and string
        equality against the image's is the whole question being asked.

        `error` is the board's X-Firmware-Error: one line saying why its last
        self-update did not install. Without it a failed update is invisible
        from here and diagnosing one needs the cable the feature exists to
        avoid — which is exactly what happened on 2026-10-25."""
        tag = header.strip()
        why = error.strip()[:120]
        with self.change:
            if tag or why:
                self.firmware = {"etag": tag, "at": _now_iso()}
                if why:
                    self.firmware["error"] = why
            else:
                self.firmware = None
        if tag and not why:
            try:
                nbytes = len(firmware_file(self.panel)[0]) \
                    if tag == firmware_etag(self.panel) else 0
            except ApiError:
                nbytes = 0
            self.wear.note_firmware(tag, nbytes)

    def note_slot_error(self, error: str):
        """The board's X-Slot-Error: one line saying why its last pull or drop
        did not take, or empty once one works.

        Same bargain as note_firmware, for the same reason. A refused pull and
        a lost one are indistinguishable from here — both end as a slots report
        without the name — and the difference (no room, a short read, a 404)
        only ever existed on a serial console nobody is attached to."""
        why = error.strip()[:120]
        installed = []
        with self.change:
            self.slot_error = {"error": why, "at": _now_iso()} if why else None
            # Settled against the report this error came with (note_slots ran
            # first): listed and not named in the error = installed; named in
            # the error = refused; neither = not pulled yet, still pending.
            names = {s["name"] for s in self.slots or () if s["kind"] == "gif"}
            for name, p in list(self.pending_pulls.items()):
                if self.slots_seq <= p["seq"]:
                    continue
                if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", why):
                    del self.pending_pulls[name]
                elif name in names:
                    installed.append((name, self.pending_pulls.pop(name)))
                elif self.slots_seq - p["seq"] > 3:
                    # A batch where another pull succeeded reloads the board
                    # and wipes this one's error: three reports without it
                    # is a pull that did not take.
                    del self.pending_pulls[name]
        for name, p in installed:
            self.wear.record("slot", name, p["bytes"])
            if self.on_installed:
                self.on_installed(self, p["source"], p["bytes"])

    def expect_pull(self, name: str, row: dict):
        with self.change:
            self.pending_pulls[name] = {"seq": self.slots_seq, "bytes": row["bytes"],
                                        "source": row["source"]}

    def note_board_etag(self, etag: str | None):
        with self.change:
            self.board_etag = etag

    def note_gif_error(self, error: str):
        """The board's X-Gif-Error: the file, the exception and its free heap
        the last time a gif would not open, or empty once one opens.

        A board out of heap parks on black without touching its saved
        selection, so from here it looks like someone turned it off. This is
        the difference, in the board's words."""
        why = error.strip()[:120]
        with self.change:
            self.gif_error = {"error": why, "at": _now_iso()} if why else None

    def current(self) -> dict | None:
        """The slot the board says it is on, or None without a report."""
        for s in self.slots or ():
            if s["current"]:
                return s
        return None

    def served_visual(self) -> tuple[str, str] | None:
        """Which visual the served loop is: `catalog:<id>` or `pattern:<name>`
        in its source. An upload, or a bake from before 0.17.0 (`pattern`
        alone), is no visual anyone can look up."""
        snap = self.snapshot
        kind, _, name = (snap.source if snap else "").partition(":")
        return (kind, name) if kind in ("catalog", "pattern") and name else None

    def now(self) -> dict | None:
        """What the panel is showing, as far as the server can know: the
        board's current slot when it reports one, else — a board that never
        reports (the M4) — its served loop, which is the only thing the
        server put there. `key` changes whenever the picture would, so the
        UI refetches now.gif only then. None = nothing known (never baked,
        never reported)."""
        run = self.streamer.status()
        if run and run.get("connected") and not run.get("error"):
            # Frames on :5001 preempt whatever slot the board reported.
            return {"kind": run["kind"], "name": run["name"], "knobs": run["knobs"],
                    "fps": run["fps"],
                    "key": "%s:%s:%s" % (run["kind"], run["name"], run["started_at"])}
        cur = self.current()
        snap = self.snapshot
        if cur is None:
            if snap is None:
                return None
            return {"kind": "server", "name": "server", "etag": snap.etag,
                    "key": "server:" + snap.etag}
        kind, name = cur["kind"], cur["name"]
        if kind == "server":
            etag = snap.etag if snap else ""
            return {"kind": kind, "name": name, "etag": etag or None,
                    "key": "server:" + etag}
        if kind == "fx":
            values = self.knobs.get(name, {})
            key = "fx:%s:%s" % (name, ",".join("%s=%s" % kv for kv in sorted(values.items())))
            return {"kind": kind, "name": name, "values": values, "key": key}
        return {"kind": kind, "name": name, "key": f"{kind}:{name}"}

    def note_knobs(self, header: str):
        """Parse the device's X-Knobs header: one `fx.KEY=value` word per
        override it holds (`aurora.PEAK=200 lips.SEQ=kiss:2%20bite`). It is
        sent on every connect, empty when the board runs defaults (fresh
        boot), so the mirror follows the board rather than the last click.
        Values are percent-encoded (text may hold spaces); a canonical number
        becomes one, anything else stays text."""
        knobs: dict[str, dict] = {}
        for word in header.split():
            left, eq, raw = word.partition("=")
            name, dot, key = left.partition(".")
            if not (eq and dot and name and key):
                continue
            knobs.setdefault(name, {})[key] = knob_from_word(unquote(raw))
        with self.change:
            self.knobs = knobs

    def set_knob(self, name: str, key: str, value, event: bool = False) -> dict:
        """Relay `set NAME KEY VALUE` and mirror it. The board applies
        without reconnecting (no X-Knobs refresh follows), so the mirror is
        updated here on the strength of the shared coercion. An event goes
        as `fire NAME KEY VALUE`: a one-shot, not a setting, so no mirror."""
        out = self.control(f"{'fire' if event else 'set'} {name} {key} {fmt_knob(value)}")
        if not event:
            with self.change:
                self.knobs.setdefault(name, {})[key] = value
        out.update({"fx": name, "knob": key, "value": value})
        if event:
            out["fired"] = True
        return out

    def reset_knobs(self, name: str) -> dict:
        out = self.control(f"unset {name}")
        with self.change:
            self.knobs.pop(name, None)
        out.update({"fx": name, "reset": True})
        return out

    def control(self, line: str) -> dict:
        """Queue one control line for the held /stream; the stream thread
        writes it as `CTL <line>`. Refuses when no stream is held: the panel
        is off, on USB (server mode is off there), or mid-reconnect — a
        queued line would otherwise fire at an arbitrary later moment."""
        with self.change:
            if self.streams == 0:
                raise ApiError(409, f"{self.panel.id} holds no /stream right "
                                    f"now (off, on USB, or reconnecting); "
                                    f"nothing to relay the command to")
            self.ctl_queue.append(line)
            self.change.notify_all()
        return {"panel": self.panel.id, "queued": line, "streams": self.streams}

    def cap(self) -> tuple[int, str]:
        """Effective size limit and a human explanation of which bound it is.

        The device reports installable capacity on every connect (X-Flash-Free
        = free space PLUS the current /server.gif, which it deletes first when
        a replacement would not fit beside it). With no report yet, this
        panel's static cap stands alone.
        """
        device = self.device
        if device and isinstance(device.get("flash_free"), int):
            fits = device["flash_free"] - FLASH_MARGIN
            if fits < self.panel.cap:
                return max(fits, 0), (
                    "%s's installable capacity (%d bytes reported %s)"
                    % (self.panel.id, device["flash_free"],
                       device.get("last_seen", "?"))
                )
        return self.panel.cap, f"{self.panel.id}'s static cap"

    def slot_budget(self) -> tuple[int, str]:
        """How many bytes all the carousel files may add up to, and why.

        Once the board has reported its flash (X-Flash-Free = free space plus
        the current /server.gif, which it deletes first when a replacement
        would not fit beside it), that report is the budget's only source of
        truth. Room for *new* files is the reported free space minus the FAT
        slop margin minus this panel's cap, which is kept in reserve so a
        full-size served loop always still fits; on top of that come the
        bytes of the manifest rows the board says it is already holding,
        since those are flash the server already owns and may overwrite.

        Two consequences, both wanted: a manifest row the board has not
        pulled yet is charged against the room (it is not on the flash, so
        the board's figure does not account for it), and any file on the
        flash the server did not put there shrinks the room automatically,
        because the board reports it as space that is gone.

        With no device report at all there is nothing to measure, so the old
        static answer stands: the panel's cap minus the served loop.
        """
        device = self.device
        if device and isinstance(device.get("flash_free"), int):
            free = device["flash_free"]
            room = free - FLASH_MARGIN - self.panel.cap
            on_board = {s["name"] for s in (self.slots or ())
                        if s["kind"] == "gif"}
            held = sum(row["bytes"] for name, row in self.gifs.list().items()
                       if name in on_board)
            return max(0, room) + held, (
                "%d bytes %s reported free %s, less %d of FAT slop and the "
                "%d reserved so a full-size served loop always fits, plus "
                "the %d its own slots already hold on the flash"
                % (free, self.panel.id, device.get("last_seen", "?"),
                   FLASH_MARGIN, self.panel.cap, held)
            )
        cap, bound = self.cap()
        served = len(self.snapshot.data) if self.snapshot else 0
        return max(0, cap - served), f"{bound} minus the served loop"

    def bake(self, params: dict, reuse: bool = False) -> Snapshot:
        """Render and publish a loop, or reuse the current identical show."""
        with self._bake_lock:
            cached = self._last_bake
            snap = (cached[1] if reuse and cached is not None
                    and cached[0] == params and cached[1] is self.snapshot else None)
            if snap is not None:
                cap, bound = self.cap()
                if len(snap.data) > cap:
                    raise ApiError(
                        413, f"baked {len(snap.data)} bytes for {self.panel.id}, over {cap} "
                        f"— the limit is {bound}; retry with fewer colors, a "
                        f"lower fps, or fewer seconds",
                    )
                return snap
            t0 = time.monotonic()
            try:
                gen.export_gif(
                    str(self.scratch),
                    params["test"],
                    params["text"],
                    params["bg"],
                    params["fps"],
                    params["seconds"],
                    self.panel.geo,
                    colors=params["colors"],
                )
                data = self.scratch.read_bytes()
            finally:
                self.scratch.unlink(missing_ok=True)
            cap, bound = self.cap()
            if len(data) > cap:
                raise ApiError(
                    413,
                    f"baked {len(data)} bytes for {self.panel.id}, over {cap} "
                    f"— the limit is {bound}; retry with fewer colors, a "
                    f"lower fps, or fewer seconds",
                )
            seconds, frames = validate_gif(data, self.panel, cap)
            # Named, so the served loop says which pattern it is (status,
            # the sidecar, and ShowTracker's "last shown").
            snap = self.publish(data, f"pattern:{params['test']}", seconds)
            self._last_bake = (dict(params), snap)
            log(f"[bake:{self.panel.id}] {params['test']} -> {len(data)} bytes, "
                f"{frames} frames, {seconds:g}s, etag {snap.etag} in "
                f"{time.monotonic() - t0:.1f}s")
            return snap

    def upload(self, data: bytes, source: str = "upload") -> Snapshot:
        with self._bake_lock:
            cap, _ = self.cap()
            seconds, frames = validate_gif(data, self.panel, cap)
            snap = self.publish(data, source, seconds)
            log(f"[{source}:{self.panel.id}] {len(data)} bytes, {frames} frames, "
                f"{seconds:g}s, etag {snap.etag}")
            return snap


class Bakery:
    """Every panel's store, plus the one lock that serializes all rendering."""

    def __init__(self, data_dir: Path):
        self.dir = data_dir
        self.bake_lock = threading.Lock()
        self.stores = {
            p.id: Store(p, data_dir / p.id, self.bake_lock) for p in PANELS
        }
        # One slideshow per panel, filled in by main(): a runner needs to call
        # run_show, which needs the catalog and the script library.
        self.runners: dict[str, SceneRunner] = {}

    def store(self, panel: Panel) -> Store:
        return self.stores[panel.id]

    def migrate_legacy(self):
        """Move a pre-0.3.0 flat layout into the legacy panel's subdirectory.

        0.2.0 kept one panel's files at the root of $DATA_DIR. Left there they
        would be ignored and the wall would go blank until the next bake, so
        they are moved once, before any store loads.
        """
        target = self.stores[LEGACY_PANEL]
        moved = []
        for name in ("current.gif", "current.json", "device.json"):
            old = self.dir / name
            if not old.exists() or (target.dir / name).exists():
                continue
            target.dir.mkdir(parents=True, exist_ok=True)
            os.replace(old, target.dir / name)
            moved.append(name)
        if moved:
            log(f"[migrate] moved {', '.join(moved)} into {LEGACY_PANEL}/ "
                f"(pre-0.3.0 single-panel layout)")

    def load(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        self.migrate_legacy()
        for store in self.stores.values():
            store.load()


class Presets:
    """Named show requests, one JSON file under $DATA_DIR. A preset is the
    body of POST /p/<panel>/show minus `wait`, optionally pinned to a panel:
    {"kind": "fx", "name": "aurora", "knobs": {"PEAK": 120}, "panel": "s3"}."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.items: dict[str, dict] = {}

    def load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except ValueError:
            log(f"[presets] {self.path} is not JSON; starting empty")
            return
        if isinstance(data, dict):
            self.items = {k: v for k, v in data.items() if isinstance(v, dict)}
            log(f"[presets] loaded {len(self.items)}: {', '.join(sorted(self.items))}")

    def _save(self):
        _write_atomic(self.path, json.dumps(self.items, indent=2, sort_keys=True)
                      .encode() + b"\n")

    def list(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in sorted(self.items.items())}

    def get(self, name: str) -> dict:
        with self._lock:
            item = self.items.get(name)
        if item is None:
            raise ApiError(404, f"no preset {name!r}; have "
                                f"{', '.join(sorted(self.items)) or 'none'}")
        return dict(item)

    def put(self, name: str, spec: dict):
        with self._lock:
            spec = dict(spec)
            spec["saved_at"] = _now_iso()
            self.items[name] = spec
            self._save()
        return spec

    def delete(self, name: str):
        with self._lock:
            if name not in self.items:
                raise ApiError(404, f"no preset {name!r}")
            del self.items[name]
            self._save()


# Kinds a /show bakes into /server.gif (the board downloads and writes it to
# flash). Scenes no longer use them that way — a scene step plays content
# from a slot (resolve_step) — so they matter only to a one-off /show.
BAKE_KINDS = ("pattern", "catalog")
STEP_MIN_SECONDS = 5.0
STEP_MAX_SECONDS = 86400.0
SCENE_MAX_STEPS = 64
# A step may name another scene (0.26.0), which plays through and hands back.
# Four levels, outer scene included, is deeper than anyone builds by hand and
# shallow enough that a status line naming the path still fits on a phone;
# a thousand shows a lap bounds what one save can make the runner expand
# (64 steps nested four deep would otherwise be 16 million).
SCENE_MAX_DEPTH = 4
SCENE_MAX_TIMES = 20
SCENE_MAX_LEAVES = 1000
# How long a step that would not land is left before moving on. Short enough
# that a dead script does not hold the wall, long enough that a board which is
# merely reconnecting does not make the runner machine-gun through every step:
# the first real scene hit exactly that, skipping fx in 1 s because the panel
# had not finished reattaching after a rollout.
SCENE_ERROR_HOLD_S = 5.0
# How long a step waits for the board to show it landed, capped at the
# step's dwell. With no wait the M4's out-of-heap park on black (the gitops repo
# #1506) was never seen: the board reports it about a second after the
# switch, the scene had already moved on, and run_show's reload never ran —
# 2026-11-03 the M4 went black three times in one evening, once for 50 min,
# while the scene kept stepping. 8 s is the wait HA's power and input calls use.
SCENE_LAND_WAIT_S = 8.0


# The model every scene saved before scenes had one belongs to. They were all
# validated against the S3 (the only board with a frame port and an effect
# engine) and all of them were written for it; the M4 merely listed them and
# failed every fx step at play time.
SCENE_LEGACY_MODEL = "s3"


class Scenes:
    """Named slideshows, one JSON file under $DATA_DIR beside presets.json.

    A scene is an ordered list of steps, each a `/show` spec plus the seconds
    to hold it: {"steps": [{"kind","name","knobs","seconds"}, …],
    "loop": true, "shuffle": false, "model": "s3"}. A step is validated
    exactly as a show request is, so a scene cannot hold anything `/show`
    would refuse. `model` is the hardware model it is written for (0.25.0):
    it plays on every board of that model and is refused on any other."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.items: dict[str, dict] = {}

    def load(self, infer=None):
        """`infer(scene) -> model` names the model of a scene saved before
        scenes had one; without it they are all SCENE_LEGACY_MODEL."""
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except ValueError:
            log(f"[scenes] {self.path} is not JSON; starting empty")
            return
        if isinstance(data, dict):
            self.items = {k: v for k, v in data.items()
                          if isinstance(v, dict) and isinstance(v.get("steps"), list)}
            legacy = [k for k, v in self.items.items() if not v.get("model")]
            for k in legacy:
                self.items[k]["model"] = (infer(self.items[k]) if infer
                                          else SCENE_LEGACY_MODEL)
            if legacy:
                self._save()
                log(f"[scenes] {len(legacy)} scene(s) had no model; now "
                    + ", ".join(f"{k}: {self.items[k]['model']}" for k in sorted(legacy)))
            log(f"[scenes] loaded {len(self.items)}: {', '.join(sorted(self.items)) or 'none'}")

    def _save(self):
        _write_atomic(self.path, json.dumps(self.items, indent=2, sort_keys=True)
                      .encode() + b"\n")

    def list(self, model: str | None = None) -> dict:
        with self._lock:
            return {k: copy.deepcopy(v) for k, v in sorted(self.items.items())
                    if model is None or v.get("model") == model}

    def get(self, name: str) -> dict:
        with self._lock:
            item = self.items.get(name)
        if item is None:
            raise ApiError(404, f"no scene {name!r}; have "
                                f"{', '.join(sorted(self.items)) or 'none'}")
        return copy.deepcopy(item)

    def put(self, name: str, body: dict, model: str) -> dict:
        # A nested scene is kept as the reference it was written as, never
        # the expansion validate_scene embeds for playing it: editing `calm`
        # must reach every scene that names it the next time one starts.
        scene = {"steps": [scene_ref(s) for s in body["steps"]], "loop": body["loop"],
                 "shuffle": body["shuffle"], "model": model, "saved_at": _now_iso()}
        with self._lock:
            self.items[name] = scene
            self._save()
        return copy.deepcopy(scene)

    def delete(self, name: str):
        with self._lock:
            if name not in self.items:
                raise ApiError(404, f"no scene {name!r}")
            del self.items[name]
            self._save()

    def users(self, name: str) -> "list[str]":   # quoted: `list` is a method here
        """The scenes with a step naming this one, directly."""
        with self._lock:
            return sorted(k for k, v in self.items.items() if k != name
                          and any(isinstance(s, dict) and s.get("kind") == "scene"
                                  and s.get("name") == name for s in v["steps"]))


def scene_ref(step: dict) -> dict:
    """A step as it is saved: a nested scene by name and count only."""
    if step.get("kind") == "scene":
        return {"kind": "scene", "name": step["name"], "times": step.get("times", 1)}
    return step


def infer_scene_model(scene: dict, stores: dict, scenes: dict | None = None) -> str:
    """The model a scene that names none was written for, read off its steps:
    every scene saved before 0.25.0, and a new one PUT by a client that
    predates models.

    An effect or a streamed step can only have been meant for the S3. A scene
    of nothing but gif slots (and black) was built from one board's own
    carousel — on 2026-11-03 an "M4-slots" scene of the M4's slot names
    already existed — so it belongs to the model whose boards hold every one
    of those names (in the slot manifest or the board's last report), when
    exactly one model's do. A scene naming another scene is that scene's
    model. Anything else keeps the old meaning."""
    steps = scene.get("steps") if isinstance(scene.get("steps"), list) else []
    steps = [s for s in steps if isinstance(s, dict)]
    for s in steps:
        inner = (scenes or {}).get(s.get("name")) if s.get("kind") == "scene" else None
        if inner and inner.get("model"):
            return inner["model"]
    if any(s.get("kind") in ("fx",) + STREAMED_KINDS for s in steps):
        return SCENE_LEGACY_MODEL
    gifs = {s.get("name") for s in steps if s.get("kind") == "gif"}
    if gifs:
        holders = {st.panel.model for st in stores.values()
                   if gifs <= set(st.gifs.list())
                   | {s["name"] for s in st.slots or () if s["kind"] == "gif"}}
        if len(holders) == 1:
            return holders.pop()
    return SCENE_LEGACY_MODEL


# ---- where a visual came from -------------------------------------------------

# The things a client can author, and so the things that have a history here.
# Patterns are code in ledwall.gen and have none to record.
INFO_WRITABLE = ("catalog", "fx", "live", "preset", "scene")
INFO_KINDS = INFO_WRITABLE + ("pattern",)
# What an author may say about its own work, and how much of it.
INFO_DECLARED = {"agent": 48, "model": 120, "asked_on": 120, "asked_at": 40,
                 "session": 120, "prompt": 8000, "notes": 8000}
INFO_MAX_BYTES = 64 * 1024


def _session_links(raw: str) -> dict[str, str]:
    """$SESSION_LINKS: where a declared session can be looked at, per namespace.

    JSON, `{"<namespace>": "https://…/{session}"}`, e.g. an agent whose
    sessions are traced metadata-only into a Langfuse project. Keyed by the namespace the SERVER attributed the declaration to
    (caller_of, reverse DNS), never by the `agent` the author typed: only the
    agent whose sessions really are traced there gets a link, and another pod
    cannot point a link at someone else's sessions. The UI just opens the URL;
    this server holds no key for it and never fetches it. Anything malformed
    is dropped with a line in the log, so a bad value costs the links only."""
    if not raw.strip():
        return {}
    try:
        cfg = json.loads(raw)
    except ValueError:
        log("SESSION_LINKS is not JSON; no session links")
        return {}
    if not isinstance(cfg, dict):
        log("SESSION_LINKS is not a JSON object; no session links")
        return {}
    links = {}
    for ns, tpl in cfg.items():
        if (isinstance(ns, str) and isinstance(tpl, str)
                and tpl.startswith("https://") and tpl.count("{session}") == 1):
            links[ns] = tpl
        else:
            log(f"SESSION_LINKS[{ns!r}] wants an https:// URL with one {{session}}; dropped")
    return links


SESSION_LINKS = _session_links(os.environ.get("SESSION_LINKS", ""))

# On SIGTERM, how long requests already in flight get before the history is
# flushed and the process exits (well inside the pod's 30 s grace).
SHUTDOWN_DRAIN_S = 5.0


def _caller_names(raw: str) -> dict[str, str]:
    """$LEDWALL_CALLER_NAMES: the namespaces allowed to write here, by the name
    the owner calls them. JSON, `{"<namespace>": "<name>"}`. A namespace listed
    here is trusted as the owner (caller_of, needs_owner), so unset or
    malformed means none: only the web sign-in and port-forward remain."""
    if not raw.strip():
        return {}
    try:
        cfg = json.loads(raw)
    except ValueError:
        log("LEDWALL_CALLER_NAMES is not JSON; no trusted namespaces")
        return {}
    if not (isinstance(cfg, dict) and all(isinstance(ns, str) and isinstance(name, str)
                                          and ns and name for ns, name in cfg.items())):
        log("LEDWALL_CALLER_NAMES wants a JSON object of namespace -> name; "
            "no trusted namespaces")
        return {}
    return cfg


CALLER_NAMES = _caller_names(os.environ.get("LEDWALL_CALLER_NAMES", ""))
_POD_PTR = re.compile(r"[0-9a-f-]+\.([a-z0-9-]+)\.([a-z0-9-]+)\.svc\.cluster\.local\.?")
# Positive answers live a minute (a pod IP can be reused after a restart);
# "no such name" half that; a lookup that did not answer is never cached.
_PTR_TTL_S = {True: 60.0, False: 30.0}
_PTR_TIMEOUT_S = 1.0
_ptr_cache: dict[str, tuple[float, str | None]] = {}
_ptr_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="ptr")


def _lookup_ptr(address: str) -> str | None:
    try:
        return socket.gethostbyaddr(address)[0]
    except socket.herror:          # answered: no name for this address
        return None


def _ptr(address: str) -> tuple[str | None, bool]:
    """The caller's reverse-DNS name and whether DNS answered at all. In the
    cluster a pod behind a Service answers as
    `10-1-2-3.<service>.<ns>.svc.cluster.local`, which is how a write can be
    attributed without trusting the writer. Bounded at a second: a slow
    resolver must not hold a write's response."""
    hit = _ptr_cache.get(address)
    if hit and time.monotonic() - hit[0] < _PTR_TTL_S[hit[1] is not None]:
        return hit[1], True
    try:
        name = _ptr_pool.submit(_lookup_ptr, address).result(timeout=_PTR_TIMEOUT_S)
    except (concurrent.futures.TimeoutError, OSError, UnicodeError):
        return None, False
    _ptr_cache[address] = (time.monotonic(), name)
    return name, True


# ---- owner sign-in ------------------------------------------------------
# Guests play and tune; everything else that changes state is the owner's.
# The password is read from this file on every sign-in (so a rotated Secret
# applies without a restart) and signs the session cookie, so changing it
# signs every browser out. No file, or an empty one: nobody signs in through
# the web, and owner writes come only from port-forward and the agent pods.
OWNER_PASSWORD_FILE = os.environ.get("OWNER_PASSWORD_FILE", "/tmp/ledwall-admin")
OWNER_COOKIE = "lw_owner"
OWNER_SESSION_S = 30 * 86400
OWNER_FAIL_DELAY_S = 1.0
# The writes a guest may make: each plays or steers what is already there and
# never writes a board's flash (installs are POST /gifs, priced in Manage).
GUEST_WRITES = frozenset({("POST", "ctl"), ("POST", "knob"), ("POST", "show"),
                          ("POST", "scene"), ("POST", "power"), ("PUT", "brightness")})


def owner_password() -> str | None:
    try:
        pw = Path(OWNER_PASSWORD_FILE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return pw or None


def _owner_sig(password: str, expires: int) -> str:
    key = hmac.new(password.encode(), b"ledwall owner session", hashlib.sha256).digest()
    return hmac.new(key, str(expires).encode(), hashlib.sha256).hexdigest()


def owner_token(password: str, now: float) -> str:
    expires = int(now) + OWNER_SESSION_S
    return f"{expires}.{_owner_sig(password, expires)}"


def owner_token_ok(token: str, password: str | None, now: float) -> bool:
    expires, _, sig = (token or "").partition(".")
    if not password or not expires.isdigit() or int(expires) < now:
        return False
    return hmac.compare_digest(sig, _owner_sig(password, int(expires)))


def needs_owner(method: str, path: str) -> bool:
    """Whether this request changes something only the owner may change."""
    if method in ("GET", "HEAD", "OPTIONS"):
        return False
    parts = [p for p in path.split("/") if p]
    if parts == ["owner"]:
        return False
    return not (len(parts) == 3 and parts[0] == "p" and (method, parts[2]) in GUEST_WRITES)


def caller_of(address: str, headers) -> dict:
    """Who sent this request, as far as the server can tell on its own: the
    connection's address and what it resolves to, never what the body says.
    `channel` is one of port-forward, web, agent, pod, network, unknown."""
    out = {"address": address}
    ua = (headers.get("User-Agent") or "").strip()
    if ua:
        out["user_agent"] = ua[:160]
    if address.startswith("127.") or address == "::1":
        # kubectl port-forward connects from inside the pod's own network
        # namespace, so loopback here is someone at a kubeconfig.
        out.update(channel="port-forward",
                   label="kubectl port-forward (someone at a kubeconfig: the operator, "
                         "or a Claude Code session)")
        return out
    name, answered = _ptr(address)
    if not answered:
        out.update(channel="unknown", label=f"{address} (reverse DNS did not answer in time)")
        return out
    m = _POD_PTR.fullmatch(name or "")
    ns = m.group(2) if m else None
    if m:
        out.update(namespace=ns, service=m.group(1))
    if ns == "ingress":
        # Only the ingress is proven here. The Host it routed on is one of the
        # app's own names, and from the LAN either name reaches the same
        # controller, so neither says "through Cloudflare"; a Cf-Access
        # header is just a header on that path and is not read at all.
        host = headers.get("Host") or "the web host"
        out.update(channel="web", host=host,
                   label=f"the web UI or a browser, through the ingress (Host: {host})")
    elif ns:
        persona = CALLER_NAMES.get(ns)
        out.update(channel="agent" if persona else "pod",
                   label=(f"{persona} (its pod, {m.group(1)} in namespace {ns})" if persona
                          else f"a pod of {m.group(1)} in namespace {ns}"))
        if persona:
            out["agent"] = persona
    else:
        out.update(channel="network",
                   label=f"{address}: a LAN client through the service address, or a "
                         f"pod with no Service")
    return out


class Provenance:
    """A visual's history. One JSON file under $DATA_DIR, keyed "<kind>/<id>".

    Kept in separate parts, because only some of them can be trusted:
      made      what the server saw: the first write, the last write, how
                many, and who connected for each (caller_of);
      declared  what the author reported with PUT /info/<kind>/<id> —
                agent, model, the prompt, where and when it was asked. The
                server cannot check any of it, and the UI says so;
      shown     per panel, when it last came on and went off, from what the
                panel reported (ShowTracker), and how many times;
      flash     how many times a board downloaded it into its own flash, and
                how many bytes that cost — the wear the HARD RULE is about;
      attempts  uploads the server refused for their content (413/422):
                how many before the first one that worked, and since.
    A delete forgets the record, so a new piece under an old id starts clean.

    `made`/`declared` are saved on the write. `shown`/`flash` change on their
    own clock (a scene can switch every 5 s), so they mark the file dirty and
    `flush` — every FLUSH_S from `start` — writes it at most that often.

    No file I/O happens under `_lock`: a board's /stream connect can settle a
    slot install (flashed) and must not wait out an NFS write. A snapshot is
    serialised under the lock with a generation number, then written under
    `_io_lock`, and a snapshot older than one already written is dropped, so
    a slow flush can never put back a file a later save replaced."""

    FLUSH_S = 30.0

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._dirty = False
        self._gen = 0
        self._written = 0
        self._rejects: dict[str, dict] = {}
        self.items: dict[str, dict] = {}

    def start(self):
        def loop():
            while True:
                time.sleep(self.FLUSH_S)
                try:
                    self.flush()
                except OSError as exc:
                    log(f"[info] could not save {self.path}: {exc}")
        threading.Thread(target=loop, daemon=True, name="provenance").start()

    def flush(self):
        with self._lock:
            snap = self._snapshot() if self._dirty else None
        if snap:
            self._write(*snap)

    def load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
        except ValueError:
            log(f"[info] {self.path} is not JSON; starting empty")
            return
        if isinstance(data, dict):
            self.items = {k: v for k, v in data.items() if isinstance(v, dict)}
            log(f"[info] provenance for {len(self.items)} things")

    def _snapshot(self) -> tuple[int, bytes]:
        """Under _lock: the file's next contents, numbered."""
        self._gen += 1
        self._dirty = False
        return self._gen, json.dumps(self.items, indent=2, sort_keys=True).encode() + b"\n"

    def _write(self, gen: int, data: bytes):
        with self._io_lock:
            if gen <= self._written:
                return
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                _write_atomic(self.path, data)
            except OSError:
                with self._lock:        # not on disk: the next flush tries again
                    self._dirty = True
                raise
            self._written = gen

    def on_panel(self, panel: str, visual: tuple[str, str] | None, how: str | None):
        """What `panel` shows now, as ShowTracker read it. Closes whatever
        else was open on that panel and opens this one, unless it is already
        open — so a tick that sees no change writes nothing, and a restart
        does not count the piece that was on as shown again."""
        now = _now_iso()
        key = f"{visual[0]}/{visual[1]}" if visual else None
        with self._lock:
            for k, rec in self.items.items():
                p = (rec.get("shown") or {}).get("panels", {}).get(panel)
                if p and p.get("until") is None and k != key:
                    p["until"] = now
                    self._dirty = True
            if key is None:
                return
            rec = self.items.setdefault(key, {})
            shown = rec.setdefault("shown", {"times": 0, "panels": {}})
            p = shown["panels"].get(panel)
            if p and p.get("until") is None:
                return
            if "first" not in shown and shown["times"] > 0:
                # A 0.18.0 record: it kept only the latest showing per panel.
                # With one showing that one is the first; with more the first
                # is unknown for good, and None says so rather than letting
                # the next showing pose as it.
                shown["first"] = ({pid: q["since"] for pid, q in shown["panels"].items()
                                   if q.get("since")} if shown["times"] == 1 else None)
            shown["times"] += 1
            shown["panels"][panel] = {"since": now, "until": None, "how": how}
            # The first showing is never overwritten: "on the panel after"
            # is measured to it, however often the piece comes round again.
            if shown.setdefault("first", {}) is not None:
                shown["first"].setdefault(panel, now)
            self._dirty = True

    # Refusals for an id with no record yet are held in memory, bounded, and
    # written only when that id first saves: a typo that never succeeds must
    # not leave a record nothing can delete.
    REJECTS_KEPT = 500

    def rejected(self, kind: str, ident: str, status: int, error: str):
        key = f"{kind}/{ident}"
        lines = (error or "").strip().splitlines()
        entry = {"at": _now_iso(), "status": status, "error": lines[0][:160] if lines else ""}
        with self._lock:
            rec = self.items.get(key)
            if rec is not None and rec.get("made"):
                a = rec.setdefault("attempts", {"before_first": 0, "after": 0})
                a["after"] += 1
                a["last"] = entry
                self._dirty = True
                return
            held = self._rejects.pop(key, {"n": 0})
            held["n"] += 1
            held["last"] = entry
            self._rejects[key] = held               # newest last
            while len(self._rejects) > self.REJECTS_KEPT:
                self._rejects.pop(next(iter(self._rejects)))

    def flashed(self, kind: str, ident: str, panel: str, nbytes: int):
        """A board downloaded this visual into its own flash."""
        with self._lock:
            rec = self.items.setdefault(f"{kind}/{ident}", {})
            f = rec.setdefault("flash", {"writes": 0, "bytes": 0})
            f["writes"] += 1
            f["bytes"] += nbytes
            f["last"] = {"at": _now_iso(), "panel": panel, "bytes": nbytes}
            self._dirty = True

    def flash_records(self) -> dict:
        """{"<kind>/<id>": flash} for every visual a board has downloaded."""
        with self._lock:
            return {k: copy.deepcopy(v["flash"]) for k, v in self.items.items()
                    if isinstance(v, dict) and v.get("flash")}

    def get(self, kind: str, ident: str) -> dict | None:
        with self._lock:
            rec = self.items.get(f"{kind}/{ident}")
            return copy.deepcopy(rec) if rec else None

    def written(self, kind: str, ident: str, caller: dict):
        now = _now_iso()
        with self._lock:
            rec = self.items.setdefault(f"{kind}/{ident}", {})
            made = rec.get("made")
            if made is None:
                made = rec["made"] = {"created": now, "created_by": caller, "writes": 0}
                held = self._rejects.pop(f"{kind}/{ident}", None)
                if held:
                    # The refusal before the first success is kept on its own:
                    # `last` moves on with later ones, and the dialog's "tries"
                    # row must not quote an error from after it worked.
                    rec["attempts"] = {"before_first": held["n"], "after": 0,
                                       "last_before_first": held["last"],
                                       "last": held["last"]}
            made["updated"] = now
            made["updated_by"] = caller
            made["writes"] = made.get("writes", 0) + 1
            snap = self._snapshot()
        self._write(*snap)

    def declare(self, kind: str, ident: str, fields: dict, caller: dict) -> dict:
        if not isinstance(fields, dict) or not fields:
            raise ApiError(400, "body wants some of: " + ", ".join(INFO_DECLARED))
        unknown = sorted(set(fields) - set(INFO_DECLARED))
        if unknown:
            raise ApiError(400, f"unknown field(s) {', '.join(unknown)}; an author can "
                                f"say: {', '.join(INFO_DECLARED)}")
        for key, value in fields.items():
            if value is not None and (not isinstance(value, str)
                                      or len(value) > INFO_DECLARED[key]):
                raise ApiError(400, f"{key}: a string of at most {INFO_DECLARED[key]} "
                                    f"characters, or null to clear it")
        if (fields.get("asked_at") or "").strip():
            try:
                when = datetime.fromisoformat(fields["asked_at"].strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise ApiError(400, "asked_at: an ISO 8601 time, e.g. "
                                    "2026-10-26T20:30:00Z") from exc
            if when.tzinfo is None:
                raise ApiError(400, "asked_at: give the time zone (Z or +hh:mm)")
            fields = {**fields, "asked_at": when.astimezone(timezone.utc).isoformat()}
        with self._lock:
            rec = self.items.setdefault(f"{kind}/{ident}", {})
            said = dict(rec.get("declared") or {})
            for key, value in fields.items():
                if value is None or not value.strip():
                    said.pop(key, None)
                else:
                    said[key] = value.strip()
            if any(k in said for k in INFO_DECLARED):
                said["at"] = _now_iso()
                said["by"] = caller
                rec["declared"] = said
            else:                       # everything cleared: nothing was said
                rec.pop("declared", None)
                said = {}
            if not rec:
                self.items.pop(f"{kind}/{ident}", None)
            snap = self._snapshot()
            said = copy.deepcopy(said)
        self._write(*snap)
        return said

    def forget(self, kind: str, ident: str):
        with self._lock:
            self._rejects.pop(f"{kind}/{ident}", None)
            snap = self._snapshot() if self.items.pop(f"{kind}/{ident}", None) is not None else None
        if snap:
            self._write(*snap)



def visual_on(store: "Store", catalog: Catalog) -> tuple[tuple[str, str] | None, str | None]:
    """The visual a panel is showing now, as an /info (kind, id), and how
    that is known. (None, "offline") when the board holds no connection;
    (None, None) when it is on black, or what it plays maps to no visual.

    The board's own report is the evidence wherever it exists, so this also
    sees the carousel moving by itself and every scene step. A board that has
    never reported is credited only with the served loop it actually fetched."""
    run = store.streamer.status()
    streaming = bool(run and run.get("connected") and not run.get("error"))
    if not streaming and store.streams == 0:
        return None, "offline"
    now = store.now()
    if now is None:
        return None, None
    kind, name = now["kind"], now["name"]
    if kind in ("stream", "live"):
        how = "streamed from the server"
        if kind == "live":
            return ("live", name), how
        return stream_content(name), how
    reported = store.slots is not None
    how = "reported by the board" if reported else "the loop it fetched (it reports nothing else)"
    if kind == "fx":
        return ("fx", name), how
    if kind == "gif":
        src = (store.gifs.get(name) or {}).get("source") or {}
        if src.get("kind") in ("catalog", "live", "pattern", "fx") and src.get("name"):
            return (src["kind"], src["name"]), how
        for cid in (name, re.sub(r"^\d+-", "", name)):
            if catalog.get(cid) is not None:
                return ("catalog", cid), how
        return None, None
    if kind == "server":
        # The slot plays the loop the board holds, which is not the one just
        # published until it has fetched it.
        snap = store.snapshot
        if not (snap and etag_matches(store.board_etag, snap.etag)):
            return None, None
        return store.served_visual(), how
    return None, None                              # black


def _when(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except ValueError:
        return None


def timing_of(kind: str, made: dict | None, declared: dict | None,
              shown: dict | None) -> dict | None:
    """How long a visual took, from times that are real, never from a file's
    mtime: asked (the author's asked_at, the message's own timestamp) to the
    first save (the server's made.created), to the first time on a panel
    (shown.first), and the first-to-last-write span. A figure whose two ends
    are not both known, or are out of order, is None — a backfilled piece
    made before the server kept records has no first save to measure to.
    None for presets and scenes, which are saved the moment they are asked."""
    if kind in ("preset", "scene"):
        return None
    made, said, shown = made or {}, declared or {}, shown or {}
    asked, first, last = _when(said.get("asked_at")), _when(made.get("created")), \
        _when(made.get("updated"))
    if "first" in shown and shown["first"] is None:
        firsts = []                       # several 0.18.0 showings: first unknown
    else:
        firsts = [t for t in map(_when, (shown.get("first") or {}).values()) if t]
        if not firsts and shown.get("times") == 1:
            # 0.18.0 kept only the latest showing; with one showing it is the first.
            firsts = [t for t in (_when(p.get("since"))
                                  for p in (shown.get("panels") or {}).values()) if t]
    on_panel = min(firsts) if firsts else None

    def span(a, b):
        return round((b - a).total_seconds()) if a and b and b >= a else None

    return {
        "asked_at": said.get("asked_at"), "first_saved": made.get("created"),
        "last_write": made.get("updated"), "writes": made.get("writes"),
        "first_on_panel": on_panel.isoformat() if on_panel else None,
        "took_s": span(asked, first),
        # Only for a piece whose whole life was recorded: a first showing
        # before its first recorded save is a counting gap, not a time.
        "on_panel_after_s": span(asked, on_panel) if first and on_panel and on_panel >= first else None,
        "refined_s": span(first, last) if (made.get("writes") or 0) > 1 else None,
        "asked_after_first_save": bool(asked and first and asked > first),
    }


def visual_exists(kind: str, ident: str, catalog: Catalog, fx: dict,
                  scripts: "LiveLibrary") -> bool:
    """Whether /info would find it: a deleted piece still playing from a slot
    must not grow a new history under its old id."""
    if kind == "catalog":
        return catalog.get(ident) is not None
    if kind == "fx":
        return ident in fx
    if kind == "live":
        return scripts.get(ident) is not None
    if kind == "pattern":
        return ident in PATTERNS
    return False


class ShowTracker:
    """Reads what every panel shows every SAMPLE_S and hands it to
    Provenance.on_panel, which keeps "last shown" per visual and panel.
    Sampling rather than hooking show requests: the boards change by
    themselves (the carousel, a scene step, a reboot), and the report is
    what is true."""

    SAMPLE_S = 5.0
    # A board drops and retakes its stream on every control line and on its
    # own reconnects; only an absence longer than this means it went dark.
    OFFLINE_GRACE_S = 60.0
    # How long after this process starts an absent panel counts as "not back
    # yet" rather than dark. Bounded, so a board unplugged while the server
    # was down does not read "on now" forever.
    BOOT_GRACE_S = 300.0

    def __init__(self, stores: dict, catalog: Catalog, provenance: Provenance, exists):
        self.stores = stores
        self.catalog = catalog
        self.provenance = provenance
        self.exists = exists               # (kind, id) -> bool
        self._gone: dict[str, float] = {}
        # Panels seen connected since this process started. Until then an
        # absence is this server's own restart, not the board going dark: a
        # board whose retry backoff grew while the pod was down can take
        # minutes to come back, and must find what it was showing still open.
        self._seen: set[str] = set()
        self._born = time.monotonic()

    def tick(self):
        for pid, store in self.stores.items():
            try:
                visual, how = visual_on(store, self.catalog)
                if how == "offline":
                    if pid not in self._seen and \
                            time.monotonic() - self._born < self.BOOT_GRACE_S:
                        continue
                    since = self._gone.setdefault(pid, time.monotonic())
                    if time.monotonic() - since < self.OFFLINE_GRACE_S:
                        continue
                else:
                    self._seen.add(pid)
                    self._gone.pop(pid, None)
                if visual is not None and not self.exists(*visual):
                    visual = None
                self.provenance.on_panel(pid, visual, how)
            except Exception as exc:       # a sampler must never take the server down
                log(f"[shown:{pid}] {exc!r}")

    def start(self):
        def loop():
            while True:
                self.tick()
                time.sleep(self.SAMPLE_S)
        threading.Thread(target=loop, daemon=True, name="shown").start()


def wear_seed(store: "Store", provenance: Provenance) -> tuple[list[dict], str]:
    """What a board's first ledger starts from: the writes the server can
    still reconstruct. Two sources, neither complete: the history's per-visual
    flash counters (kept only since 2026-10, attributed to the board that
    took the visual last), and the slot manifest (every managed slot was
    written at least once). A slot whose source the history already counts on
    this board is not counted twice."""
    rows, counted = [], set()
    slot_of = {(r["source"].get("kind"), r["source"].get("name")): name
               for name, r in store.gifs.list().items()}
    for key, f in provenance.flash_records().items():
        last = f.get("last") or {}
        if last.get("panel") != store.panel.id or not f.get("writes"):
            continue
        kind, _, ident = key.partition("/")
        counted.add((kind, ident))
        wkind = "fx" if kind == "fx" else \
            "slot" if (kind, ident) in slot_of else "server"
        label = slot_of[(kind, ident)] if wkind == "slot" else key
        n = int(f["writes"])
        for _ in range(n):
            rows.append({"at": last.get("at"), "kind": wkind, "name": label,
                         "bytes": int(f["bytes"]) // n})
    for name, r in store.gifs.list().items():
        src = (r["source"].get("kind"), r["source"].get("name"))
        if src not in counted:
            rows.append({"at": r.get("at"), "kind": "slot", "name": name,
                         "bytes": int(r.get("bytes", 0))})
    return rows, ("a lower bound reconstructed from the per-visual flash history "
                  "(kept since 2026-10) and the slot manifest; every write since "
                  "is counted as it happens")


def wire_history(stores: dict, catalog: Catalog, fx: dict, scripts: "LiveLibrary",
                 provenance: Provenance) -> ShowTracker:
    """Connect the boards' stores to the history: slot installs count as
    flash writes, and a ShowTracker (not started) samples what they show."""
    exists = lambda kind, ident: visual_exists(kind, ident, catalog, fx, scripts)

    def installed(store: "Store", source: dict, nbytes: int):
        kind, ident = source.get("kind"), source.get("name")
        if kind and ident and exists(kind, ident):
            provenance.flashed(kind, ident, store.panel.id, nbytes)

    for store in stores.values():
        store.on_installed = installed
        store.wear.seed(*wear_seed(store, provenance))
    return ShowTracker(stores, catalog, provenance, exists)


def validate_scene(body, fx_catalog: dict, catalog: Catalog,
                   scripts: "LiveLibrary", panel: Panel, ctl_ok: bool = True,
                   lookup=None, name: str = "", _path: tuple = (),
                   _memo: dict | None = None) -> dict:
    """Shape-check a scene against one panel of its model.

    Since 0.25.0 a step names *content*, and each board resolves it at play
    time (resolve_step): an effect runs natively where the firmware has an
    engine, a live script or stream goes over the frame port where there is
    one, and everything else — a catalog piece, a pattern, an effect or live
    script on a board that can do neither — plays from whichever of the
    board's slots holds that content. Nothing in a scene bakes to
    /server.gif any more, so the old flash-wear rules for baked steps (a
    five-minute floor, one distinct bake per scene) have nothing left to
    guard: a scene costs flash only when something is installed, and that is
    asked for, priced and confirmed separately.

    `ctl_ok` is False for a board that holds a stream but reports no slots:
    it can be told nothing, so only streamed steps are left to it.

    A step `{"kind": "scene", "name", "times"}` (0.26.0) names another saved
    scene, found through `lookup(name) -> raw scene` (ApiError 404 when there
    is none). It is validated against this same panel and embedded in the
    answer under `scene`, which is the expansion the runner plays; what is
    saved is the reference (Scenes.put). `name` is this scene's own name, so
    a scene that names itself, or a chain that comes back round, is refused
    as a loop rather than discovered by a runner that never finishes.

    `_memo` holds each nested scene validated once per call, with its height
    and its show count: a scene naming `calm` sixty-four times, four deep,
    would otherwise validate it millions of times before the size check
    could say no. Reusing a finished one is sound for the loop check too —
    it is a depth-first search, and a scene it has finished reaches no scene
    still on the path, or that would have been found the first time."""
    path = _path + (name,)
    memo = {} if _memo is None else _memo
    if not isinstance(body, dict) or not isinstance(body.get("steps"), list):
        raise ApiError(400, 'body wants {"steps": [{"kind","name","seconds"}, …], '
                            '"loop": true, "shuffle": false}')
    model = body.get("model")
    if model is not None and model != panel.model:
        raise ApiError(400, f"this scene is written for model {model!r} and "
                            f"{panel.id} is model {panel.model!r}: a scene plays "
                            f"only on boards of the model it was written for")
    steps = body["steps"]
    if not steps:
        raise ApiError(400, "a scene needs at least one step")
    if len(steps) > SCENE_MAX_STEPS:
        raise ApiError(400, f"a scene holds at most {SCENE_MAX_STEPS} steps")
    out = []
    for i, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise ApiError(400, f"step {i + 1} is not an object")
        if raw.get("kind") == "scene":
            out.append(_nested_step(raw, i, fx_catalog, catalog, scripts, panel,
                                    ctl_ok, lookup, path, memo))
            continue
        seconds = raw.get("seconds", 60)
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise ApiError(400, f"step {i + 1}: seconds must be a number")
        spec = validate_show_spec({k: v for k, v in raw.items() if k != "seconds"},
                                  fx_catalog, catalog, scripts)
        kind = spec["kind"]
        if kind == "stream" and panel.stream_host is None:
            raise ApiError(400, f"step {i + 1}: {panel.id} has no frame port, so it "
                                f"cannot show stream {spec['name']!r}")
        streamed = kind in STREAMED_KINDS and panel.stream_host is not None
        if not ctl_ok and not streamed:
            raise ApiError(400, f"step {i + 1}: {panel.id} has no control channel, so "
                                f"it cannot be told to show {kind} {spec['name']!r} — "
                                f"its firmware takes only streamed frames")
        if not STEP_MIN_SECONDS <= float(seconds) <= STEP_MAX_SECONDS:
            raise ApiError(400, f"step {i + 1} ({kind} {spec['name']!r}): seconds "
                                f"must be {STEP_MIN_SECONDS:g}..{STEP_MAX_SECONDS:g}")
        out.append({**spec, "seconds": float(seconds)})
    scene = {"steps": out, "loop": bool(body.get("loop", True)),
             "shuffle": bool(body.get("shuffle", False))}
    shows = sum(s["times"] * memo[s["name"]][2] if s["kind"] == "scene" else 1
                for s in out)
    if shows > SCENE_MAX_LEAVES:
        raise ApiError(400, f"one lap of this scene is {shows} shows once its nested "
                            f"scenes are counted out; the most is {SCENE_MAX_LEAVES}")
    return scene


def _nested_step(raw: dict, i: int, fx_catalog: dict, catalog: Catalog,
                 scripts: "LiveLibrary", panel: Panel, ctl_ok: bool, lookup,
                 path: tuple, memo: dict) -> dict:
    """One `scene` step of validate_scene, checked and expanded."""
    extra = set(raw) - {"kind", "name", "times"}
    if extra:
        raise ApiError(400, f"step {i + 1}: a scene step is {{kind, name, times}} — "
                            f"it plays for as long as its own steps do, so "
                            f"{', '.join(sorted(extra))} has no meaning on it")
    inner_name = raw.get("name")
    if not isinstance(inner_name, str) or not inner_name:
        raise ApiError(400, f"step {i + 1}: a scene step names the scene to play")
    times = raw.get("times", 1)
    if isinstance(times, bool) or not isinstance(times, int) \
            or not 1 <= times <= SCENE_MAX_TIMES:
        raise ApiError(400, f"step {i + 1} (scene {inner_name!r}): times is a whole "
                            f"number, 1..{SCENE_MAX_TIMES}")
    if inner_name in path:
        loop = " → ".join(repr(n) for n in path[path.index(inner_name):] + (inner_name,))
        raise ApiError(400, f"step {i + 1}: scene {loop} is a loop; a scene cannot "
                            f"contain itself")
    deep = " → ".join(repr(n) for n in path + (inner_name,) if n)
    if len(path) >= SCENE_MAX_DEPTH or (
            inner_name in memo and len(path) + memo[inner_name][1] > SCENE_MAX_DEPTH):
        raise ApiError(400, f"step {i + 1}: scene {inner_name!r} nests too deep here "
                            f"({deep} …); the most is {SCENE_MAX_DEPTH} levels, "
                            f"this scene included")
    if inner_name in memo:
        return {"kind": "scene", "name": inner_name, "times": times,
                "scene": memo[inner_name][0]}
    if lookup is None:
        raise ApiError(400, f"step {i + 1}: scene {inner_name!r} can only be named "
                            f"from a scene this server keeps")
    try:
        inner_raw = lookup(inner_name)
    except ApiError as exc:
        raise ApiError(400, f"step {i + 1}: {exc.message}") from exc
    if inner_raw.get("model") not in (None, panel.model):
        raise ApiError(400, f"step {i + 1}: scene {inner_name!r} is written for model "
                            f"{inner_raw['model']!r}, and this one plays on "
                            f"{panel.model!r}")
    try:
        inner = validate_scene({k: v for k, v in inner_raw.items() if k != "model"},
                               fx_catalog, catalog, scripts, panel, ctl_ok,
                               lookup, inner_name, path, memo)
    except ApiError as exc:
        raise ApiError(exc.status, f"step {i + 1} (scene {inner_name!r}): "
                                   f"{exc.message}") from exc
    nested = [memo[s["name"]] for s in inner["steps"] if s["kind"] == "scene"]
    memo[inner_name] = (inner, 1 + max((m[1] for m in nested), default=0),
                        sum(s["times"] * memo[s["name"]][2] if s["kind"] == "scene" else 1
                            for s in inner["steps"]))
    return {"kind": "scene", "name": inner_name, "times": times, "scene": inner}


def scene_tree(scene: dict, name: str) -> tuple[list[dict], dict]:
    """A validated scene laid out for the runner: every show it contains once
    (`leaves`, each with the path that leads to it), and the shape that
    orders them (`tree`, a nested scene as one block with its `times`).
    A path entry is {scene, step, of}: the 1-based step of that scene's own
    saved list, which is what a person editing it would count."""
    leaves: list[dict] = []

    def lay(sc: dict, nm: str, prefix: tuple) -> dict:
        items, n = [], len(sc["steps"])
        for i, st in enumerate(sc["steps"]):
            here = prefix + ({"scene": nm, "step": i + 1, "of": n},)
            if st["kind"] == "scene":
                items.append({"times": st["times"], "tree": lay(st["scene"], st["name"], here)})
            else:
                leaves.append({"spec": st, "path": list(here)})
                items.append(len(leaves) - 1)
        return {"shuffle": sc["shuffle"], "items": items}

    return leaves, lay(scene, name, ())


def scene_lap(tree: dict) -> list[int]:
    """One lap's order of leaf indices. Shuffle reorders a scene's own items,
    so an outer shuffle moves a nested scene as one block and never mixes
    its shows into the rest; each pass of a nested scene draws its own
    order. Inner `loop` plays no part: a nested scene always hands back."""
    items = list(tree["items"])
    if tree["shuffle"]:
        random.shuffle(items)
    out: list[int] = []
    for it in items:
        if isinstance(it, int):
            out.append(it)
        else:
            for _ in range(it["times"]):
                out.extend(scene_lap(it["tree"]))
    return out


def scene_seconds(scene: dict, lookup=None, _depth: int = 0) -> float:
    """How long one lap takes, nested scenes counted out. Works on a saved
    scene too (references resolved through `lookup`; one that cannot be
    found counts as nothing)."""
    total = 0.0
    for s in scene.get("steps") or ():
        if s.get("kind") != "scene":
            total += float(s.get("seconds") or 0)
            continue
        inner = s.get("scene")
        if inner is None and lookup is not None and _depth < SCENE_MAX_DEPTH:
            try:
                inner = lookup(s.get("name"))
            except ApiError:
                inner = None
        if inner is not None:
            total += int(s.get("times") or 1) * scene_seconds(inner, lookup, _depth + 1)
    return total


def scene_reaches(scene: dict, target: str, lookup) -> bool:
    """Whether a saved scene plays `target` anywhere down its nesting."""
    seen: set[str] = set()
    todo = [scene]
    while todo:
        for s in todo.pop().get("steps") or ():
            n = s.get("name") if isinstance(s, dict) and s.get("kind") == "scene" else None
            if n is None or n in seen:
                continue
            if n == target:
                return True
            seen.add(n)
            try:
                todo.append(lookup(n))
            except ApiError:
                pass
    return False


def scene_limits() -> dict:
    """What GET /scenes and GET /p/<panel>/scenes advertise to an editor."""
    return {"step_min_seconds": STEP_MIN_SECONDS, "step_max_seconds": STEP_MAX_SECONDS,
            "max_steps": SCENE_MAX_STEPS, "max_depth": SCENE_MAX_DEPTH,
            "max_times": SCENE_MAX_TIMES, "max_leaves": SCENE_MAX_LEAVES}


def model_panel(model: str) -> Panel:
    """The board a scene of this model is validated against when it is saved:
    the one with a frame port when there is a choice, since that is the board
    that can show every kind."""
    boards = [p for p in PANELS if p.model == model]
    if not boards:
        raise ApiError(400, f"no model {model!r}; models are "
                            f"{', '.join(sorted({p.model for p in PANELS}))}")
    return next((p for p in boards if p.stream_host), boards[0])


def step_content(spec: dict) -> tuple[str, str] | None:
    """The library item a step stands for, as a slot's `source` names it:
    (kind, name). None for steps that are not content (black, server) or
    that name a slot directly (gif)."""
    kind, name = spec.get("kind"), spec.get("name")
    if kind in ("catalog", "pattern", "fx", "live"):
        return kind, name
    if kind == "stream":
        return stream_content(name)
    return None


def stream_content(name: str) -> tuple[str, str]:
    """The library item a `stream` name plays: fx:<effect>, gif:<catalog id>,
    or a pattern."""
    if name.startswith("fx:"):
        return "fx", name[3:]
    if name.startswith("gif:"):
        return "catalog", name[4:]
    return "pattern", name


# Random mode (0.28.0): "show me something different" without writing a
# scene. The pool is everything the server can stream to a board, sorted into
# categories that can each be switched off or weighted: the patterns, the
# effects under the simulator and the live scripts (generative: no two
# minutes alike), the catalog's art GIFs, and its baked loops (the numbered
# flash playlist, generator output frozen into a GIF). A lap draws a category
# by its weight, then an item in it by the item's own weight, never repeating
# one of the last few picks; each pick gets a random hold and, for effects and
# scripts, knobs drawn around the defaults. When the lap ends the next one is
# drawn afresh. Only streamed content, on purpose: it writes nothing to any
# board's flash however long it runs. It is a scene to the runner
# (status.scene, next/pause/stop, a manual show cancels it, it survives a
# restart, off and on bring it back) carrying its recipe under `random`.
RANDOM_SCENE_NAME = "random"
RANDOM_CATEGORIES = {   # id -> (label, group)
    "patterns": ("Patterns", "generative"),
    "effects": ("Effects", "generative"),
    "scripts": ("Live scripts", "generative"),
    "gifs": ("GIFs", "gif"),
    "baked": ("Baked loops", "gif"),
}
RANDOM_DEFAULTS = {"min_seconds": 60.0, "max_seconds": 300.0, "knobs": True,
                   "pool": {c: 1.0 for c in RANDOM_CATEGORIES}, "weights": {}}
RANDOM_WEIGHT_MAX = 10.0
RANDOM_MAX_WEIGHTS = 500
RANDOM_LAP_MAX = 40     # picks per lap; a lap is redrawn when it ends anyway
RANDOM_NO_REPEAT = 4    # a pick does not come back within this many picks
RANDOM_SKIP_PATTERNS = ("text",)   # a text stream needs words someone wrote
CATALOG_BAKED = re.compile(r"^\d+-")   # the flash playlist: 0-particles … 4-lastcall-fire


def _random_weight(v, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) \
            or not 0 <= v <= RANDOM_WEIGHT_MAX:
        raise ApiError(400, f"random {what} is a weight from 0 (off) to {RANDOM_WEIGHT_MAX:g}")
    return float(v)


def random_config(raw) -> dict:
    """A random-mode recipe from a request, normalized: `true` or
    {min_seconds, max_seconds, knobs, pool, weights}. `pool` maps a category to
    its weight; a category it leaves out is off (it is a set of checkboxes),
    and omitting `pool` means every category at 1. `weights` maps an item
    key (random_key) to its weight inside its category, 0 = never; items it
    does not name weigh 1, and a key naming nothing is kept (a deleted
    script may come back). 400 on anything else."""
    if raw is True:
        raw = {}
    if not isinstance(raw, dict):
        raise ApiError(400, 'random wants true or {"min_seconds", "max_seconds", '
                            '"knobs", "pool", "weights"}')
    extra = set(raw) - set(RANDOM_DEFAULTS)
    if extra:
        raise ApiError(400, f"random takes {', '.join(RANDOM_DEFAULTS)}, "
                            f"not {', '.join(sorted(extra))}")
    cfg = {"min_seconds": RANDOM_DEFAULTS["min_seconds"],
           "max_seconds": RANDOM_DEFAULTS["max_seconds"]}
    for key in ("min_seconds", "max_seconds"):
        v = raw.get(key, cfg[key])
        if isinstance(v, bool) or not isinstance(v, (int, float)) \
                or not STEP_MIN_SECONDS <= v <= STEP_MAX_SECONDS:
            raise ApiError(400, f"random {key} must be "
                                f"{STEP_MIN_SECONDS:g}..{STEP_MAX_SECONDS:g}")
        cfg[key] = float(v)
    if cfg["min_seconds"] > cfg["max_seconds"]:
        raise ApiError(400, "random min_seconds is more than max_seconds")
    if not isinstance(raw.get("knobs", True), bool):
        raise ApiError(400, "random knobs is true or false")
    cfg["knobs"] = raw.get("knobs", True)
    pool = raw.get("pool")
    if pool is None:
        pool = dict(RANDOM_DEFAULTS["pool"])
    if not isinstance(pool, dict):
        raise ApiError(400, f"random pool maps categories ({', '.join(RANDOM_CATEGORIES)}) "
                            f"to weights")
    unknown = set(pool) - set(RANDOM_CATEGORIES)
    if unknown:
        raise ApiError(400, f"random pool has no category {', '.join(sorted(unknown))}; "
                            f"it has {', '.join(RANDOM_CATEGORIES)}")
    cfg["pool"] = {c: _random_weight(pool.get(c, 0), f"pool.{c}") for c in RANDOM_CATEGORIES}
    if not any(cfg["pool"].values()):
        raise ApiError(400, "random pool switches every category off; nothing to play")
    weights = raw.get("weights") or {}
    if not isinstance(weights, dict) or len(weights) > RANDOM_MAX_WEIGHTS:
        raise ApiError(400, f"random weights maps item keys to weights "
                            f"(at most {RANDOM_MAX_WEIGHTS})")
    for k in weights:
        if not isinstance(k, str) or not 0 < len(k) <= 80:
            raise ApiError(400, "random weights keys are item keys (GET /p/<panel>/random)")
    cfg["weights"] = {k: _random_weight(v, f"weight of {k}") for k, v in sorted(weights.items())}
    return cfg


def random_key(spec: dict) -> str:
    """How random mode names one item: the stream name (`plasma`, `fx:aurora`,
    `gif:peace`), or `live:<id>` for a script."""
    return ("live:" if spec["kind"] == "live" else "") + spec["name"]


def random_pool(panel: Panel, fx_catalog: dict, catalog: Catalog,
                scripts: "LiveLibrary") -> dict:
    """Every item random mode can pick on this panel, by category: {cat:
    [{key, title, spec, schema}]}. `schema` is the knob schema random draws
    from (None = no knobs to draw)."""
    if panel.stream_host is None:
        raise ApiError(400, f"random mode streams from the server, and {panel.id} "
                            f"has no frame port")
    out = {c: [] for c in RANDOM_CATEGORIES}
    for n in PATTERNS:
        if n not in RANDOM_SKIP_PATTERNS:
            out["patterns"].append({"spec": {"kind": "stream", "name": n}, "title": n,
                                    "schema": None})
    for n, info in fx_catalog.items():
        out["effects"].append({"spec": {"kind": "stream", "name": "fx:" + n}, "title": n,
                               "schema": info["knobs"]})
    for it in scripts.public():
        out["scripts"].append({"spec": {"kind": "live", "name": it["id"]}, "title": it["id"],
                               "schema": it["knobs"]})
    for it in catalog.items:
        if panel.id in it["assets"]:
            cat = "baked" if CATALOG_BAKED.match(it["id"]) else "gifs"
            out[cat].append({"spec": {"kind": "stream", "name": "gif:" + it["id"]},
                             "title": it["name"], "schema": None})
    for items in out.values():
        for e in items:
            e["key"] = random_key(e["spec"])
    return out


def random_knobs(schema: dict, rng) -> dict:
    """Settings drawn for one appearance of an effect or script. Numbers come
    from a triangular distribution peaked at the default, so most draws look
    like the author's tuning and some reach the ends of the slider; choices
    are uniform. Text and event knobs keep their defaults, and so do the
    stream's own fps and cap (a random cap would read as a dim board)."""
    out = {}
    for key, spec in schema.items():
        if key in STREAM_BASE_KNOBS:
            continue
        if spec["type"] in ("int", "float"):
            out[key] = live.coerce(spec, rng.triangular(spec["min"], spec["max"],
                                                        spec["default"]))
        elif spec["type"] == "enum":
            out[key] = rng.choice(spec["options"])
    return out


def random_scene(panel: Panel, cfg: dict, fx_catalog: dict, catalog: Catalog,
                 scripts: "LiveLibrary", avoid: tuple[str, str] | None = None,
                 rng=random) -> dict:
    """One lap of random mode for this panel. Each pick is a category drawn
    by its pool weight, then an item in it by its own weight, leaving out the
    last RANDOM_NO_REPEAT picks so the same thing does not come straight
    back; a category with nothing left to offer sits that pick out. So the
    pool weights are the share each category gets of the screen, however
    many items it holds. `avoid` is the (kind, name) on the panel now, which
    the lap does not open on. Each step goes through validate_show_spec like
    any scene step."""
    pool = random_pool(panel, fx_catalog, catalog, scripts)
    items = {c: [(e, cfg["weights"].get(e["key"], 1.0)) for e in pool[c]]
             for c in RANDOM_CATEGORIES if cfg["pool"][c] > 0}
    items = {c: [(e, w) for e, w in es if w > 0] for c, es in items.items()}
    items = {c: es for c, es in items.items() if es}
    total = sum(len(es) for es in items.values())
    if not total:
        on = [RANDOM_CATEGORIES[c][0].lower() for c in RANDOM_CATEGORIES if cfg["pool"][c] > 0]
        raise ApiError(400, f"random mode has nothing to play on {panel.id}: "
                            f"{', '.join(on)} hold nothing it can stream, or every "
                            f"item in them weighs 0")
    recent = [random_key({"kind": avoid[0], "name": avoid[1]})] if avoid else []
    keep = min(RANDOM_NO_REPEAT, total - 1)
    steps = []
    for _ in range(min(RANDOM_LAP_MAX, max(total, 8))):
        recent = recent[-keep:] if keep else []
        fresh = {c: [(e, w) for e, w in es if e["key"] not in recent] for c, es in items.items()}
        fresh = {c: es for c, es in fresh.items() if es} or items
        cats = list(fresh)
        cat = rng.choices(cats, weights=[cfg["pool"][c] for c in cats])[0]
        entry = rng.choices([e for e, _ in fresh[cat]], weights=[w for _, w in fresh[cat]])[0]
        raw = dict(entry["spec"])
        if cfg["knobs"] and entry["schema"]:
            raw["knobs"] = random_knobs(entry["schema"], rng)
        seconds = round(rng.uniform(cfg["min_seconds"], cfg["max_seconds"]), 1)
        steps.append({**validate_show_spec(raw, fx_catalog, catalog, scripts),
                      "seconds": min(cfg["max_seconds"], max(cfg["min_seconds"], seconds))})
        recent.append(entry["key"])
    return {"steps": steps, "loop": True, "shuffle": False, "random": dict(cfg)}


# How a step reaches one board, cheapest first. `slot` and the three before it
# cost nothing to play; `pending` is installed on the server and not yet
# pulled; `install` is content the board does not hold; `missing` names a
# slot that neither the board nor this server knows, which nothing here can
# install.
STEP_PLAYABLE = ("instant", "native", "stream", "slot")


def resolve_step(store: "Store", spec: dict, catalog: Catalog) -> dict:
    """Where one scene step comes from on this board, right now.

    A slot counts once the board's own report lists it; the manifest alone
    is a promise. Until the board has reported at all (a server restart, the
    board reconnecting) there is nothing to check against, so the promise
    is taken: a slot the manifest holds plays as one, and a `gif` name it
    does not know is left to the board, as before 0.25.0. Without this, a
    rollout made every resumed slot scene skip every step until the board
    was back (seen live on the first 0.25.0 start). Content is matched on
    the slot's recorded source, kind and name — a step's knobs do not pick
    between two bakes of one effect, and a slot plays with the knobs it was
    baked with."""
    panel = store.panel
    kind, name = spec["kind"], spec["name"]
    if kind in ("black", "server"):
        return {"how": "instant", "slot": None, "source": None, "bytes": None}
    rows = store.gifs.list()
    reported = store.slots is not None
    on_board = ({s["name"] for s in store.slots if s["kind"] == "gif"} if reported
                else set(rows))
    if kind == "gif":
        how = ("slot" if name in on_board or not reported
               else "pending" if name in rows else "missing")
        row = rows.get(name) or {}
        return {"how": how, "slot": name, "source": row.get("source"),
                "bytes": row.get("bytes")}
    if kind == "fx" and panel.runs_fx:
        return {"how": "native", "slot": None, "source": None, "bytes": None}
    if kind in STREAMED_KINDS and panel.stream_host is not None:
        return {"how": "stream", "slot": None, "source": None, "bytes": None}
    ckind, cname = step_content(spec)
    holders = sorted(n for n, r in rows.items()
                     if (r.get("source") or {}).get("kind") == ckind
                     and (r.get("source") or {}).get("name") == cname)
    source = {"kind": ckind, "name": cname}
    for n in holders:
        if n in on_board:
            return {"how": "slot", "slot": n, "source": source, "bytes": rows[n]["bytes"]}
    if holders:
        return {"how": "pending", "slot": holders[0], "source": source,
                "bytes": rows[holders[0]]["bytes"]}
    nbytes = None
    if ckind == "catalog":
        path = catalog.asset(cname, panel.id)
        nbytes = path.stat().st_size if path is not None else None
    return {"how": "install", "slot": None, "source": source, "bytes": nbytes}


def scene_plan(store: "Store", scene: dict, catalog: Catalog, lookup=None) -> dict:
    """Every step of a scene resolved on one board, and what it would take to
    play all of it: the distinct content to install and its known size.
    Sizes are null for content that is rendered on install (an effect, a live
    script or a pattern on a board that cannot run it); POST /p/<panel>/gifs
    with `dry_run` prices one exactly.

    A nested scene's step is {how: "scene", scene, times, plan} with its own
    plan inside; the totals count every show the lap contains once, however
    many `times` it plays, because readiness is about what is on the board,
    not how often. `lap_seconds` is the whole lap, `times` included. Works on
    a validated scene (expansion embedded) and on a saved one (references
    resolved through `lookup`)."""
    plan, _ = _plan(store, scene, catalog, lookup, 0)
    return plan


def _plan(store: "Store", scene: dict, catalog: Catalog, lookup, depth: int):
    steps, shows, lap = [], [], 0.0
    for s in scene["steps"]:
        if s.get("kind") != "scene":
            st = resolve_step(store, s, catalog)
            steps.append(st)
            shows.append(st)
            lap += float(s.get("seconds") or 0)
            continue
        times = int(s.get("times") or 1)
        inner = s.get("scene")
        if inner is None and lookup is not None and depth < SCENE_MAX_DEPTH:
            try:
                inner = lookup(s["name"])
            except ApiError:
                inner = None
        if inner is None:
            gone = {"how": "missing", "scene": s.get("name"), "times": times, "plan": None,
                    "slot": None, "source": None, "bytes": None}
            steps.append(gone)
            shows.append(gone)
            continue
        sub, sub_shows = _plan(store, inner, catalog, lookup, depth + 1)
        steps.append({"how": "scene", "scene": s["name"], "times": times, "plan": sub})
        shows.extend(sub_shows)
        lap += times * sub["lap_seconds"]
    installs, seen = [], set()
    for st in shows:
        if st["how"] == "install":
            key = (st["source"]["kind"], st["source"]["name"])
            if key not in seen:
                seen.add(key)
                installs.append({"source": st["source"], "bytes": st["bytes"]})
    playable = sum(st["how"] in STEP_PLAYABLE for st in shows)
    return {"panel": store.panel.id, "steps": steps, "shows": len(shows),
            "ready": playable == len(shows), "playable": playable,
            "pending": sum(st["how"] == "pending" for st in shows),
            "missing": sum(st["how"] == "missing" for st in shows),
            "installs": installs,
            "install_bytes": sum(i["bytes"] or 0 for i in installs),
            "unknown_sizes": sum(i["bytes"] is None for i in installs),
            "lap_seconds": lap}, shows


class SceneRunner:
    """Runs one panel's slideshow on its own thread.

    It drives `run_show` — the same call the API makes — so a scene inherits
    landing evidence, knob coercion and every refusal the show path already
    knows, and there is no second way into a panel. Each step waits up to
    `SCENE_LAND_WAIT_S` for that evidence, which is also what lets run_show
    see an M4 that parks on black and reload it; the dwell starts after.
    Cancel, skip and a new start cut that wait short (a streamed step's
    frame wait excepted: it ignores `stop` and is normally instant).

    Three rules decide how it behaves when something goes wrong or someone
    interferes, and each is a choice:

    - **A step that will not land does not stop the show.** The error is kept
      in `last_error` and the next step runs. A slideshow that halts on one
      dead script is worse than one that limps.
    - **A manual show or knob cancels the scene** (`cancel`, called from those
      handlers). A slideshow that steals the panel back forty seconds after you
      chose something is the behaviour everyone hates in televisions.
    - **It survives a restart.** The running scene and position are written
      beside the panel's other state, so a pod rollout resumes the wall instead
      of dropping it to whatever is on flash.
    """

    def __init__(self, store: "Store", path: Path, show, resolve, reroll=None):
        self.store = store
        self.path = path          # $DATA_DIR/<panel>/scene.json
        self.show = show          # (spec, wait, stop) -> (status, result)
        self.resolve = resolve    # spec -> resolve_step(store, spec, catalog)
        self.reroll = reroll      # (random cfg, avoid) -> the next random-mode lap
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._state: dict | None = None   # None = nothing running
        self._thread: threading.Thread | None = None

    # ---- state --------------------------------------------------------

    def status(self) -> dict | None:
        with self._lock:
            st = self._state
            if st is None:
                return None
            step = st["order"][st["at"]] if st["order"] else None
            leaf = st["leaves"][step] if step is not None else None
            current = leaf["spec"] if leaf else None
            out = {
                "name": st["name"],
                "step": st["at"] + 1,            # 1-based: what the UI prints
                "of": len(st["order"]),
                "playing": st["playing"],
                "loop": st["scene"]["loop"],
                "shuffle": st["scene"]["shuffle"],
                "random": st["scene"].get("random"),
                "current": {"kind": current["kind"], "name": current["name"],
                            "seconds": current["seconds"]} if current else None,
                # Root first; a flat scene has one entry. `step`/`of` above
                # stay the place in the whole lap, nested shows counted out.
                "path": [dict(p, scene=p["scene"] or st["name"]) for p in leaf["path"]]
                if leaf else [],
                "next_at": st["next_at"],
                "last_error": st["last_error"],
                "last_error_at": st["last_error_at"],
            }
            steps = [lf["spec"] for lf in st["leaves"]]
        # Steps this board cannot play right now and the runner passes over
        # (the "play without them" choice), worked out fresh: an install
        # finishing mid-scene puts its step back without a restart.
        # One entry per show, however many nested scenes repeat it.
        out["skipping"] = list(dict.fromkeys(
            f"{s['kind']} {s['name']}" for s in steps
            if self.resolve(s)["how"] not in STEP_PLAYABLE))
        return out

    def _persist(self):
        st = self._state
        try:
            if st is None:
                self.path.unlink(missing_ok=True)
            else:
                _write_atomic(self.path, json.dumps(
                    {"name": st["name"], "scene": st["scene"], "at": st["at"],
                     "playing": st["playing"]}, indent=2).encode() + b"\n")
        except OSError as exc:      # a scene is not worth failing a request over
            log(f"[scene] cannot persist {self.path}: {exc}")

    def resume_saved(self):
        """Pick up where a previous process left off, if it left anything."""
        if not self.path.exists():
            return
        try:
            saved = json.loads(self.path.read_text())
            scene = saved["scene"]
            assert isinstance(scene["steps"], list) and scene["steps"]
        except (ValueError, OSError, KeyError, AssertionError, TypeError) as exc:
            log(f"[scene] {self.path} unusable ({exc}); starting with none")
            self.path.unlink(missing_ok=True)
            return
        self.start(saved.get("name") or "", scene, at=int(saved.get("at") or 0),
                   playing=bool(saved.get("playing", True)), resumed=True)

    # ---- control ------------------------------------------------------

    def start(self, name: str, scene: dict, at: int = 0, playing: bool = True,
              resumed: bool = False):
        with self._lock:
            leaves, tree = scene_tree(scene, name)
            order = scene_lap(tree)
            self._state = {
                "name": name, "scene": scene, "order": order,
                "leaves": leaves, "tree": tree,
                "at": max(0, min(at, len(order) - 1)),
                "playing": playing, "next_at": None,
                "last_error": None, "last_error_at": None,
                "shown": False,        # the current step has not been put up yet
                "due": 0.0,            # monotonic deadline for leaving it
            }
            self._persist()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, daemon=True,
                                                name=f"scene-{self.store.panel.id}")
                self._thread.start()
        log(f"[scene] {self.store.panel.id}: {'resumed' if resumed else 'playing'} "
            f"{name or 'an unsaved scene'}, {len(order)} shows a lap")
        self._interrupt()

    def cancel(self, why: str = "a manual show"):
        """Stop without touching the panel: whatever is on it stays on it."""
        with self._lock:
            if self._state is None:
                return False
            name = self._state["name"]
            self._state = None
            self._persist()
        log(f"[scene] {self.store.panel.id}: {name or 'scene'} stopped ({why})")
        self._interrupt()
        return True

    def pause(self, playing: bool):
        with self._lock:
            if self._state is None:
                raise ApiError(409, f"no scene is running on {self.store.panel.id}")
            self._state["playing"] = playing
            if playing:
                # Resume holds the current step for a full dwell again rather
                # than cutting to the next one the instant you press play.
                st = self._state
                dwell = float(st["leaves"][st["order"][st["at"]]]["spec"]["seconds"])
                st["due"] = time.monotonic() + dwell
                st["next_at"] = _in_s(dwell)
            else:
                self._state["next_at"] = None
            self._persist()
        self._wake.set()

    def skip(self, delta: int = 1):
        with self._lock:
            if self._state is None:
                raise ApiError(409, f"no scene is running on {self.store.panel.id}")
            self._advance(delta)
        self._interrupt()

    def _interrupt(self):
        """Wake the loop, and a step still waiting in run_show so it sees it
        is no longer current and neither holds the runner nor reloads the
        board for a scene that is gone. Never under self._lock: run_show's
        stop check takes it while holding store.change."""
        self._wake.set()
        with self.store.change:
            self.store.change.notify_all()

    # ---- the loop -----------------------------------------------------

    def _advance(self, delta: int = 1):
        """Move to another step and mark it as not yet shown. `at` always
        names what is on the panel, never what is coming — `status` is read by
        a UI that prints "step 2 of 5" next to the thing it can see."""
        st = self._state
        nxt = st["at"] + delta
        if nxt >= len(st["order"]) and st["scene"].get("random") and self.reroll:
            # Random mode: the next lap is drawn afresh — order, dwells and
            # knobs — never opening on what is on the panel now. A draw that
            # fails (a library changed under it) replays the last lap.
            cur = st["leaves"][st["order"][st["at"]]]["spec"]
            try:
                scene = self.reroll(st["scene"]["random"], (cur["kind"], cur["name"]))
            except Exception as exc:                   # never kill the thread
                log(f"[scene] {self.store.panel.id}: cannot draw a random lap "
                    f"({exc}); replaying the last one")
            else:
                st["scene"] = scene
                st["leaves"], st["tree"] = scene_tree(scene, st["name"])
                st["order"] = scene_lap(st["tree"])
            st["at"] = 0
            st["shown"] = False
            st["next_at"] = None
            return
        if nxt >= len(st["order"]) or nxt < 0:
            if not st["scene"]["loop"]:
                st["playing"] = False       # a finished scene holds its last step
                st["next_at"] = None
                return
            # A new lap draws every shuffled scene's order again, nested ones
            # included; without shuffle anywhere it comes out the same.
            st["order"] = scene_lap(st["tree"])
            nxt %= len(st["order"])
        st["at"] = nxt
        st["shown"] = False
        st["next_at"] = None   # not scheduled until the step has landed

    def _loop(self):
        while True:
            with self._lock:
                st = self._state
                if st is None or not st["playing"]:
                    todo, wait = None, None
                elif not st["shown"]:
                    todo, wait = "show", None
                else:
                    todo, wait = "advance", st["due"] - time.monotonic()
            if todo is None:
                self._wake.wait(60)
                self._wake.clear()
                continue
            if todo == "advance":
                if wait > 0:
                    self._wake.wait(min(wait, 5.0))
                    self._wake.clear()
                    continue
                with self._lock:
                    if self._state is not None and self._state["playing"] \
                            and self._state["shown"]:
                        self._advance()
                        self._persist()
                continue
            with self._lock:
                st0 = st = self._state
                spec = dict(st["leaves"][st["order"][st["at"]]]["spec"])
                dwell = float(spec.pop("seconds"))
                generation = (st["at"], st["order"][st["at"]])
                steps = [lf["spec"] for lf in st["leaves"]]
                # Marked before the call: a show that takes a second must not
                # be started twice by a status poll waking this loop.
                st["shown"] = True

            def moved():
                """This step is no longer the current one: cancelled, skipped,
                or the scene restarted (a new state dict, even at the same
                step). Takes the lock; run_show calls it under store.change."""
                with self._lock:
                    st = self._state
                    return st is not st0 or (st["at"], st["order"][st["at"]]) != generation

            # Outside the lock: a stream start and a landing wait on the
            # board take seconds, and neither may block `status` or `cancel`.
            error, skipped = None, False
            where = self.resolve(spec)
            if where["how"] == "slot" and spec["kind"] != "gif":
                # Content this board holds in a slot: play the slot. Its
                # knobs are the ones it was baked with.
                spec = {"kind": "gif", "name": where["slot"], "knobs": {}}
            if where["how"] not in STEP_PLAYABLE:
                # Not on this board (yet): passed over without a write and
                # without its dwell — the "play without them" choice, or an
                # install still on its way. Not an error: it is expected.
                skipped = True
                log(f"[scene] {self.store.panel.id}: {spec['kind']} {spec['name']} "
                    f"is not on the board ({where['how']}); skipping")
            else:
                try:
                    status, _ = self.show(spec, min(SCENE_LAND_WAIT_S, dwell), moved)
                    if status >= 400:
                        error = f"{spec['kind']} {spec['name']}: show answered {status}"
                except ApiError as exc:
                    error = f"{spec['kind']} {spec['name']}: {exc.message}"
                except Exception as exc:               # never kill the thread
                    error = f"{spec['kind']} {spec['name']}: {exc}"
            if error:
                log(f"[scene] {self.store.panel.id}: {error}; moving on")
            with self._lock:
                st = self._state
                if st is not st0 or (st["at"], st["order"][st["at"]]) != generation:
                    continue                        # cancelled, skipped or restarted
                # Kept until the scene is restarted, not cleared by the next
                # step that works: an intermittent failure that erases itself
                # on the following success is a failure nobody can see.
                if error:
                    st["last_error"] = error
                    st["last_error_at"] = _now_iso()
                # A step that could not be shown is not worth its dwell. A
                # pause during the landing wait schedules nothing: resume
                # gives the step a full dwell.
                if st["playing"]:
                    if skipped:
                        # Straight on to the next step, unless nothing in
                        # the scene can play: then wait as for an error
                        # rather than spin through steps that all skip.
                        hold = 0.0 if any(self.resolve(s)["how"] in STEP_PLAYABLE
                                          for s in steps) else SCENE_ERROR_HOLD_S
                    else:
                        hold = dwell if not error else SCENE_ERROR_HOLD_S
                    st["due"] = time.monotonic() + hold
                    st["next_at"] = _in_s(hold)
                self._persist()


def _in_s(seconds: float) -> str:
    """An absolute ISO instant for a relative deadline, so a browser can count
    down without trusting its own clock against ours for anything but drift."""
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


# ---- schedules ---------------------------------------------------------------
#
# Rules that act on one board at a time of day: start a scene, turn the board
# off, turn it back on. They sit on top of scenes rather than inside them —
# a scene is what plays, a schedule is when — so "calm at sunset, off at
# midnight" is two rules and two scenes, and nothing about a scene changes
# because it is also started by the clock.

SCHEDULE_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# A rule whose moment passed while the server was down still fires if it comes
# back within this long (a rollout takes under a minute); later than that the
# moment is gone, and firing "evening" at 2 am because the pod restarted then
# would be worse than saying it was missed.
SCHEDULE_GRACE_S = 600.0
# How often the clock is read. A rule fires up to this late; nothing here is
# timed to the second, and a sunset is not either.
SCHEDULE_TICK_S = 15.0
SCHEDULE_LABEL_MAX = 40
SCHEDULE_OFFSET_MAX_MIN = 180
SCHEDULE_MAX_RULES = 100
SCHEDULE_TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_J2000 = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)


def sun_times(day: date, lat: float, lon: float) -> tuple[datetime | None, datetime | None]:
    """Sunrise and sunset on a local calendar day, as UTC instants, or
    (None, None) on a day the sun does not cross the horizon.

    The sunrise equation with the usual corrections (the form NOAA's
    calculator and Wikipedia's "Sunrise equation" give): mean anomaly, centre
    of the orbit, ecliptic longitude, solar transit, declination, then the
    hour angle at which the sun's centre is 0.833° below the horizon
    (refraction plus its radius). Good to about a minute at mid latitudes,
    which is finer than anyone can tell a sunset by. Pure arithmetic: the pod
    has no internet, and a sun-times API would be one more thing to reach."""
    n = round(day.toordinal() + 1721425.0 - 2451545.0 + 0.0008)   # days since J2000
    j_star = n - lon / 360.0                                       # mean solar noon
    m = math.radians((357.5291 + 0.98560028 * j_star) % 360.0)
    c = 1.9148 * math.sin(m) + 0.0200 * math.sin(2 * m) + 0.0003 * math.sin(3 * m)
    lam = math.radians((math.degrees(m) + c + 180.0 + 102.9372) % 360.0)
    transit = 2451545.0 + j_star + 0.0053 * math.sin(m) - 0.0069 * math.sin(2 * lam)
    sin_d = math.sin(lam) * math.sin(math.radians(23.4397))
    cos_d = math.cos(math.asin(sin_d))
    phi = math.radians(lat)
    if abs(math.cos(phi) * cos_d) < 1e-9:
        return None, None
    cos_w = (math.sin(math.radians(-0.833)) - math.sin(phi) * sin_d) / (math.cos(phi) * cos_d)
    if not -1.0 <= cos_w <= 1.0:
        return None, None
    half = math.degrees(math.acos(cos_w)) / 360.0
    return (_J2000 + timedelta(days=transit - half - 2451545.0),
            _J2000 + timedelta(days=transit + half - 2451545.0))


def _iso_at(dt: datetime | None, tz) -> str | None:
    return dt.astimezone(tz).replace(microsecond=0).isoformat() if dt else None


class Schedules:
    """The site (where the wall is, for the sun; its time zone, for the clock)
    and the rules, in one JSON file under $DATA_DIR, plus the thread that
    fires them.

    A rule fires once per occurrence. What it last did is kept on the rule
    (`last`: ok, error or missed, with the reason), because a schedule that
    failed at 3 am and said so nowhere is a schedule nobody trusts. Firing is
    `act(rule) -> (result, detail)`, supplied by main(), so this class knows
    times and nothing about boards; `clock` is injectable for the same
    reason, and `tick(now)` is what a test drives."""

    def __init__(self, path: Path, act=None, clock=None):
        self.path = path
        self.act = act
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.site: dict = {"lat": None, "lon": None, "tz": None}
        self.rules: dict[str, dict] = {}

    def load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            site, rules = data.get("site") or {}, data.get("rules") or {}
        except (ValueError, AttributeError) as exc:
            log(f"[schedule] {self.path} unusable ({exc}); starting empty")
            return
        self.site = {"lat": site.get("lat"), "lon": site.get("lon"), "tz": site.get("tz")}
        self.rules = {k: v for k, v in rules.items() if isinstance(v, dict)}
        log(f"[schedule] loaded {len(self.rules)} rule(s); site tz {self.tz()[1]}")

    def _save(self):
        _write_atomic(self.path, json.dumps({"site": self.site, "rules": self.rules},
                                            indent=2, sort_keys=True).encode() + b"\n")

    # ---- the site -------------------------------------------------------

    def tz(self) -> tuple[ZoneInfo, str, str]:
        """(zone, its name, where it came from: site | env | default)."""
        for name, src in ((self.site.get("tz"), "site"), (os.environ.get("TZ"), "env")):
            if name:
                try:
                    return ZoneInfo(name), name, src
                except (ZoneInfoNotFoundError, ValueError):
                    continue
        return ZoneInfo("UTC"), "UTC", "default"

    def site_view(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        with self._lock:
            zone, name, src = self.tz()
            lat, lon = self.site.get("lat"), self.site.get("lon")
        sun = None
        if lat is not None and lon is not None:
            today = now.astimezone(zone).date()
            rise, set_ = sun_times(today, lat, lon)
            if rise is not None:
                sun = {"date": today.isoformat(), "sunrise": _iso_at(rise, zone),
                       "sunset": _iso_at(set_, zone)}
        return {"lat": lat, "lon": lon, "tz": name, "tz_from": src, "sun": sun}

    def set_site(self, body) -> dict:
        if not isinstance(body, dict):
            raise ApiError(400, 'body wants {"lat": 41.9, "lon": -87.6, "tz": "America/Chicago"}')
        lat, lon, name = body.get("lat"), body.get("lon"), body.get("tz")
        if (lat is None) != (lon is None):
            raise ApiError(400, "lat and lon go together: both, or neither to forget "
                                "the location")
        for key, val, lim in (("lat", lat, 90), ("lon", lon, 180)):
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float))
                                    or not -lim <= val <= lim):
                raise ApiError(400, f"{key} is a number of degrees, -{lim}..{lim}")
        if name is not None:
            if not isinstance(name, str):
                raise ApiError(400, "tz is an IANA time zone name, e.g. America/Chicago")
            try:
                ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ApiError(400, f"no time zone {name!r} (IANA names, e.g. "
                                    f"America/Chicago)") from exc
        with self._lock:
            sunny = [r["label"] or r["id"] for r in self.rules.values() if "sun" in r["when"]]
            if lat is None and sunny:
                # A sunset rule with no sun to read never fires and says
                # nothing; refusing here is the only place that can say it.
                raise ApiError(400, f"rule(s) {', '.join(sunny)} follow the sun; "
                                    f"change or delete them before forgetting the location")
            self.site = {"lat": None if lat is None else round(float(lat), 4),
                         "lon": None if lon is None else round(float(lon), 4),
                         "tz": name or None}
            # Moving the clock or the sun moves every rule's next moment; one
            # that already passed under the new reckoning must not fire now.
            for r in self.rules.values():
                r["armed_at"] = self.clock().isoformat()
            self._save()
        return self.site_view()

    # ---- rules ----------------------------------------------------------

    def _check(self, body, scene_model) -> dict:
        """A rule as it is stored, from a request body. `scene_model(name)`
        answers the model a saved scene is written for, or None."""
        if not isinstance(body, dict):
            raise ApiError(400, 'body wants {"panel", "when", "days", "action", ...}')
        extra = set(body) - {"label", "panel", "when", "days", "action", "enabled",
                             "id", "next_at", "last"}
        if extra:
            raise ApiError(400, f"unknown field(s): {', '.join(sorted(extra))}")
        label = body.get("label") or ""
        if not isinstance(label, str) or len(label.strip()) > SCHEDULE_LABEL_MAX:
            raise ApiError(400, f"label is text, at most {SCHEDULE_LABEL_MAX} characters")
        if not isinstance(body.get("panel"), str):
            raise ApiError(400, "panel names the board the rule acts on")
        panel = resolve_panel(body["panel"])
        when = body.get("when")
        if not isinstance(when, dict):
            raise ApiError(400, 'when is {"time": "21:30"} or '
                                '{"sun": "sunset", "offset_minutes": -15}')
        if "time" in when:
            if set(when) != {"time"} or not isinstance(when["time"], str) \
                    or not SCHEDULE_TIME.fullmatch(when["time"]):
                raise ApiError(400, 'when.time is a 24-hour "HH:MM"')
            when = {"time": when["time"]}
        elif "sun" in when:
            off = when.get("offset_minutes", 0)
            if set(when) - {"sun", "offset_minutes"} or when["sun"] not in ("sunrise", "sunset") \
                    or isinstance(off, bool) or not isinstance(off, int) \
                    or not -SCHEDULE_OFFSET_MAX_MIN <= off <= SCHEDULE_OFFSET_MAX_MIN:
                raise ApiError(400, f'when.sun is "sunrise" or "sunset", with '
                                    f'offset_minutes -{SCHEDULE_OFFSET_MAX_MIN}..'
                                    f'{SCHEDULE_OFFSET_MAX_MIN}')
            if self.site.get("lat") is None:
                raise ApiError(400, "set the wall's location first (PUT /site with lat "
                                    "and lon): sunrise and sunset depend on where it is")
            when = {"sun": when["sun"], "offset_minutes": off}
        else:
            raise ApiError(400, 'when is {"time": "21:30"} or {"sun": "sunset", ...}')
        days = body.get("days", list(SCHEDULE_DAYS))
        if not isinstance(days, list) or not days or not all(d in SCHEDULE_DAYS for d in days):
            raise ApiError(400, f"days is a non-empty list of {', '.join(SCHEDULE_DAYS)}")
        action = body.get("action")
        shapes = ('action is {"scene": NAME}, {"random": true|{…}}, '
                  '{"power": "off"|"on"} or {"brightness": 0.3}')
        if not isinstance(action, dict) or len(action) != 1:
            raise ApiError(400, shapes)
        if "scene" in action:
            name = action["scene"]
            model = scene_model(name) if isinstance(name, str) else None
            if model is None:
                raise ApiError(400, f"no scene {name!r} to start")
            if model != panel.model:
                raise ApiError(400, f"scene {name!r} is written for model {model!r}; "
                                    f"{panel.id} is {panel.model!r}")
        elif "random" in action:
            if panel.stream_host is None:
                raise ApiError(400, f"random mode streams from the server, and "
                                    f"{panel.id} has no frame port")
            action = {"random": random_config(action["random"])}
        elif "brightness" in action:
            action = {"brightness": brightness_level(action["brightness"])}
        elif action.get("power") not in ("on", "off"):
            raise ApiError(400, shapes)
        enabled = body.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ApiError(400, "enabled is true or false")
        return {"label": label.strip(), "panel": panel.id, "when": when,
                "days": [d for d in SCHEDULE_DAYS if d in days],
                "action": dict(action), "enabled": enabled}

    def create(self, body, scene_model) -> dict:
        with self._lock:
            rule = self._check(body, scene_model)
            if len(self.rules) >= SCHEDULE_MAX_RULES:
                raise ApiError(400, f"at most {SCHEDULE_MAX_RULES} rules")
            rid = "r" + os.urandom(3).hex()
            while rid in self.rules:
                rid = "r" + os.urandom(3).hex()
            self.rules[rid] = {**rule, "id": rid, "armed_at": self.clock().isoformat(),
                               "last": None}
            self._save()
        self._wake.set()
        return self.view(rid)

    def replace(self, rid: str, body, scene_model) -> dict:
        with self._lock:
            old = self._get(rid)
            rule = self._check(body, scene_model)
            # An edit is a new promise: a moment that passed before it was
            # made does not fire now, whatever the old rule would have done.
            self.rules[rid] = {**rule, "id": rid, "armed_at": self.clock().isoformat(),
                               "last": old.get("last")}
            self._save()
        self._wake.set()
        return self.view(rid)

    def delete(self, rid: str):
        with self._lock:
            self._get(rid)
            del self.rules[rid]
            self._save()

    def _get(self, rid: str) -> dict:
        rule = self.rules.get(rid)
        if rule is None:
            raise ApiError(404, f"no schedule {rid!r}")
        return rule

    def using_scene(self, name: str) -> list[dict]:
        with self._lock:
            return [{"id": r["id"], "label": r["label"]} for r in self.rules.values()
                    if r["action"].get("scene") == name]

    def view(self, rid: str, now: datetime | None = None) -> dict:
        now = now or self.clock()
        with self._lock:
            rule = copy.deepcopy(self._get(rid))
            zone = self.tz()[0]
            nxt = self._next(rule, now, zone) if rule["enabled"] else None
        rule.pop("armed_at", None)
        rule["next_at"] = _iso_at(nxt, zone)
        if rule.get("last"):
            rule["last"] = {k: rule["last"].get(k) for k in ("at", "result", "detail")}
        return rule

    def list(self, panel: str | None = None) -> list[dict]:
        now = self.clock()
        with self._lock:
            ids = [k for k, r in self.rules.items() if panel is None or r["panel"] == panel]
        views = [self.view(k, now) for k in ids]
        return sorted(views, key=lambda r: (r["next_at"] is None, r["next_at"] or "",
                                            r["label"], r["id"]))

    def next_for(self, panel: str) -> dict:
        """The next thing the clock will do to this board, for its status."""
        for r in self.list(panel):
            if r["next_at"]:
                return {"next": {"id": r["id"], "label": r["label"], "at": r["next_at"],
                                 "action": r["action"], "when": r["when"]}}
        return {"next": None}

    # ---- time -----------------------------------------------------------

    def _moments(self, rule: dict, now: datetime, zone) -> "list[datetime]":
        """Every moment the rule names from two days back to eight ahead, in
        UTC: enough for "the last one" and "the next one" on a rule that runs
        only on one weekday."""
        today = now.astimezone(zone).date()
        out = []
        for k in range(-2, 9):
            day = today + timedelta(days=k)
            if SCHEDULE_DAYS[day.weekday()] not in rule["days"]:
                continue
            when = rule["when"]
            if "time" in when:
                hh, mm = map(int, when["time"].split(":"))
                # A wall-clock time: across a DST change it is still 21:30
                # local. One that does not exist (spring forward) lands an
                # hour later, the way zoneinfo resolves it.
                local = datetime.combine(day, dtime(hh, mm), tzinfo=zone)
                out.append(local.astimezone(timezone.utc))
            else:
                lat, lon = self.site.get("lat"), self.site.get("lon")
                if lat is None or lon is None:
                    continue
                rise, set_ = sun_times(day, lat, lon)
                base = rise if when["sun"] == "sunrise" else set_
                if base is not None:
                    out.append(base + timedelta(minutes=when["offset_minutes"]))
        return sorted(out)

    def _next(self, rule: dict, now: datetime, zone) -> datetime | None:
        return next((m for m in self._moments(rule, now, zone) if m > now), None)

    def _prev(self, rule: dict, now: datetime, zone) -> datetime | None:
        past = [m for m in self._moments(rule, now, zone) if m <= now]
        return past[-1] if past else None

    # ---- firing ---------------------------------------------------------

    def start(self):
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as exc:            # the clock must keep running
                    log(f"[schedule] tick failed: {exc!r}")
                self._wake.wait(SCHEDULE_TICK_S)
                self._wake.clear()
        threading.Thread(target=loop, daemon=True, name="schedules").start()

    def tick(self, now: datetime | None = None) -> "list[str]":
        """Fire every rule whose moment has come since it last fired (or was
        made); record the ones whose moment passed beyond the grace. Answers
        the ids fired, in moment order."""
        now = now or self.clock()
        due = []
        with self._lock:
            zone = self.tz()[0]
            changed = False
            for r in self.rules.values():
                if not r["enabled"]:
                    continue
                prev = self._prev(r, now, zone)
                if prev is None:
                    continue
                floor = datetime.fromisoformat(r["armed_at"])
                done = (r.get("last") or {}).get("occurrence")
                if done:
                    floor = max(floor, datetime.fromisoformat(done))
                if prev <= floor:
                    continue
                late = (now - prev).total_seconds()
                if late > SCHEDULE_GRACE_S:
                    r["last"] = {"at": _iso_at(now, zone), "occurrence": prev.isoformat(),
                                 "result": "missed",
                                 "detail": f"the server was not running at "
                                           f"{prev.astimezone(zone):%H:%M} "
                                           f"({int(late // 60)} min ago)"}
                    changed = True
                    continue
                # Claimed before acting, so a second tick (or a slow action)
                # can never fire the same moment twice.
                r["last"] = {"at": _iso_at(now, zone), "occurrence": prev.isoformat(),
                             "result": "firing", "detail": ""}
                due.append((prev, r["id"], copy.deepcopy(r)))
                changed = True
            if changed:
                self._save()
        fired = []
        for prev, rid, rule in sorted(due, key=lambda d: (d[0], d[1])):
            self._record(rid, *self._fire(rule), occurrence=prev.isoformat())
            fired.append(rid)
        return fired

    def run_now(self, rid: str) -> dict:
        """Do what the rule does, now, without touching when it next fires."""
        with self._lock:
            rule = copy.deepcopy(self._get(rid))
        occurrence = (rule.get("last") or {}).get("occurrence")
        result, detail = self._fire(rule)
        self._record(rid, result, "run by hand: " + detail, occurrence=occurrence)
        return self.view(rid)

    def _fire(self, rule: dict) -> tuple[str, str]:
        try:
            result, detail = self.act(rule)
        except ApiError as exc:
            result, detail = "error", exc.message
        except Exception as exc:                     # never kill the clock
            result, detail = "error", f"{exc!r}"
        log(f"[schedule] {rule['label'] or rule['id']} on {rule['panel']}: "
            f"{rule['action']} -> {result}{': ' + detail if detail else ''}")
        return result, detail

    def _record(self, rid: str, result: str, detail: str, occurrence: str | None):
        with self._lock:
            rule = self.rules.get(rid)
            if rule is None:                 # deleted while it was firing
                return
            rule["last"] = {"at": _iso_at(self.clock(), self.tz()[0]),
                            "occurrence": occurrence, "result": result, "detail": detail}
            self._save()


PRESET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,47}")
SHOW_WAIT_DEFAULT_S = 8.0
SHOW_WAIT_MAX_S = 30.0

# Restarting the board from here. A `reload` re-runs code.py in place (~2 s
# on the M4) and a `reboot` re-runs boot.py and the whole radio bring-up
# (~6 s); both then have to rejoin WiFi and reconnect before the server can
# see anything, so the defaults are those times with room for a slow DHCP
# lease rather than the board's own stopwatch.
REBOOT_WAIT_DEFAULT_S = 30.0
REBOOT_HARD_WAIT_DEFAULT_S = 45.0
REBOOT_WAIT_MAX_S = 120.0


def pattern_knob_schema(name: str) -> dict:
    """The bake parameters as a knob schema, so a `pattern` show carries its
    settings the way an `fx` show carries its KNOBS. Same bounds as
    parse_pattern_request, which still does the validating."""
    knobs = {}
    if name == "text":
        knobs["text"] = {"type": "str", "required": True, "max": MAX_TEXT_CHARS,
                         "help": "the message; both panels are 64 px wide, long "
                                 "strings scroll"}
        knobs["bg"] = {"type": "enum", "default": PATTERN_DEFAULTS["bg"], "options": list(BACKGROUNDS),
                       "help": "what runs behind the text"}
    knobs["seconds"] = {"type": "float", "default": PATTERN_DEFAULTS["seconds"], "min": 0.2, "max": MAX_SECONDS,
                        "help": "loop length; omit for one exact period (6 s for "
                                "aperiodic patterns)"}
    knobs["fps"] = {"type": "int", "default": DEFAULT_FPS, "min": 5, "max": 50,
                    "help": "GIF frame rate; 10, 20, 25 and 50 are exact"}
    knobs["colors"] = {"type": "int", "default": DEFAULT_COLORS, "min": 2, "max": 256,
                       "help": "palette size; fewer colours, smaller GIF"}
    return knobs


def parse_pattern_request(body: bytes, scoped: bool) -> tuple[dict, object]:
    """Validate a pattern payload into gen.export_gif arguments.

    `scoped` marks the per-panel route, where the target comes from the path:
    a `targets` field there is a caller bug worth naming, not something to
    silently ignore. Returns (params, raw targets value or None).
    """
    try:
        raw = json.loads(body or b"{}")
    except ValueError as exc:
        raise ApiError(400, f"body is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ApiError(400, "body must be a JSON object")
    allowed = {"test", "text", "bg", "seconds", "fps", "colors"}
    if not scoped:
        allowed.add("targets")
    unknown = set(raw) - allowed
    if unknown:
        if scoped and "targets" in unknown:
            raise ApiError(400, "targets is not allowed here; this route "
                                "already names the panel")
        raise ApiError(400, f"unknown field(s): {', '.join(sorted(unknown))}")
    raw = {**PATTERN_DEFAULTS, **raw}

    test = raw.get("test")
    if test not in PATTERNS:
        raise ApiError(400, f"test must be one of {', '.join(PATTERNS)}")

    text = raw["text"]
    if not isinstance(text, str):
        raise ApiError(400, "text must be a string")
    text = text.strip()
    if len(text) > MAX_TEXT_CHARS:
        raise ApiError(400, f"text longer than {MAX_TEXT_CHARS} characters")
    if test == "text" and not text:
        raise ApiError(400, "test=text requires a non-empty text")

    bg = raw["bg"]
    if bg not in BACKGROUNDS:
        raise ApiError(400, f"bg must be one of {', '.join(BACKGROUNDS)}")

    seconds = raw["seconds"]
    if seconds is not None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise ApiError(400, "seconds must be a number")
        seconds = float(seconds)
        if not 0.2 <= seconds <= MAX_SECONDS:
            raise ApiError(400, f"seconds must be between 0.2 and {MAX_SECONDS:g}")

    fps = raw["fps"]
    # Older saved shows stored integral fps as floats; normalize them back to
    # integers here so every caller, including persisted scenes, round-trips.
    if (isinstance(fps, bool) or not isinstance(fps, (int, float))
            or isinstance(fps, float) and not fps.is_integer()):
        raise ApiError(400, "fps must be an integer")
    if not 5 <= fps <= 50:
        raise ApiError(400, "fps must be between 5 and 50 (10/20/25/50 are exact)")
    fps = int(fps)

    colors = raw["colors"]
    if isinstance(colors, bool) or not isinstance(colors, int):
        raise ApiError(400, "colors must be an integer")
    if not 2 <= colors <= 256:
        raise ApiError(400, "colors must be between 2 and 256")

    # seconds=None means "one exact loop" for periodic patterns and 6s for the
    # aperiodic ones (fire, marquee text), which export_gif wraps with a crossfade.
    params = {"test": test, "text": text, "bg": bg, "seconds": seconds,
              "fps": fps, "colors": colors}
    return params, raw.get("targets")


SHOW_KINDS = ("black", "server", "gif", "fx", "pattern", "catalog", "stream", "live")
STREAMED_KINDS = ("stream", "live")  # kinds the Streamer serves (frames over :5001)
# Kinds that are nothing but a line down the held /stream for the board to act
# on. Only a board that reports X-Slots has that handler: the M4's firmware
# knows PING/NEW/BYE and logs the rest as `srv: stream? …`.
CTL_KINDS = ("black", "gif", "fx")


def examples_for(store: Store, shows: list[dict], scenes: dict, presets: dict,
                 slots: dict, live_names: list[str], fx_names: list[str]) -> list[dict]:
    """Worked examples of every verb this panel answers, with real names.

    Written for the question "what can I ask for?", which a human asks in
    words and an agent has to answer in API calls. Every `say` is phrased the
    way someone actually asks, every `call` is the request it becomes, and
    every name in both comes from this panel's live state — there is no
    hard-coded `aurora` here, because a list of examples that names a thing
    the board does not have is worse than no list at all.

    Sections are ordered by what they cost: free first (showing what is
    already there, tuning a knob), then the server's own pixels (streams),
    then flash writes last, each carrying its own warning.
    """
    pid = store.panel.id
    by_kind: dict[str, list[dict]] = {}
    for s in shows:
        by_kind.setdefault(s["kind"], []).append(s)

    def first(kind: str, **want) -> dict | None:
        for s in by_kind.get(kind, ()):
            if all(s.get(k) == v for k, v in want.items()):
                return s
        return None

    def knob_of(entry: dict | None) -> tuple[str, object] | None:
        """One real knob and a value inside its range, for a tuning example."""
        for name, spec in (entry or {}).get("knobs", {}).items():
            if isinstance(spec, dict) and "min" in spec and "max" in spec:
                lo, hi = spec["min"], spec["max"]
                mid = lo + (hi - lo) * 0.75
                return name, int(mid) if isinstance(lo, int) and isinstance(hi, int) else round(mid, 2)
        return None

    out: list[dict] = []

    def section(title: str, note: str, rows: list[dict]):
        rows = [r for r in rows if r]
        if rows:
            out.append({"title": title, "note": note, "examples": rows})

    def ex(say: str, call: str, body: dict | None = None, note: str = "") -> dict:
        row = {"say": say, "call": call}
        if body is not None:
            row["body"] = body
        if note:
            row["note"] = note
        return row

    label = store.panel.label
    gif = first("gif")
    fx = first("fx")
    cat = first("catalog")
    section("Show something that is already on the panel",
            "Free: no flash write, no render. This is the common case.",
            [ex(f"show {gif['name']} on the {label}",
                f"POST /p/{pid}/show", {"kind": "gif", "name": gif["name"]},
                "a file already on the board's own flash") if gif else None,
             ex(f"run the {fx['name']} effect on the {label}",
                f"POST /p/{pid}/show", {"kind": "fx", "name": fx["name"]},
                "runs on the board itself; survives the server going away") if fx else None,
             ex(f"turn the {label} off",
                f"POST /p/{pid}/show", {"kind": "black", "name": "black"},
                "the dark slot — still listening, still remembers where it was")
             if first("black") else None])

    section("Turn the panel off, and back on to what it was",
            "Also free, and the difference from the black slot above is the "
            "memory: off writes down what it replaced, on puts that back. "
            "Every client shares that one answer to \u201con\u201d.",
            [ex(f"turn the {label} off",
                f"POST /p/{pid}/power", {"on": False},
                "the dark slot, plus the show (or scene) it replaced, kept "
                "across restarts") if first("black") else None,
             ex(f"turn the {label} back on",
                f"POST /p/{pid}/power", {"on": True},
                "answers `already: true` and sends nothing when it is on; "
                "falls back to the server's loop when nothing is remembered")
             if first("black") else None,
             ex(f"is the {label} on?", f"GET /p/{pid}/status", None,
                "`power.on` is null when the server has never heard from it; "
                "`power.resume` is what on would put back")
             if first("black") else None])

    tune = knob_of(fx)
    section("Tune what is running",
            "Also free. Knob names and ranges come from the effect itself; "
            "anything outside a range is refused, never quietly clamped.",
            [ex(f"turn {fx['name']}'s {tune[0]} up to {tune[1]} on the {label}",
                f"POST /p/{pid}/show",
                {"kind": "fx", "name": fx["name"], "knobs": {tune[0]: tune[1]}},
                f"{tune[0]} accepts {fx['knobs'][tune[0]]['min']}–"
                f"{fx['knobs'][tune[0]]['max']}") if fx and tune else None,
             ex(f"what can I change about {fx['name']}?",
                f"GET /p/{pid}/shows", None,
                "every effect carries its own KNOBS schema and current values")
             if fx else None])

    section("Put a library piece or a caption on the panel",
            "This rebakes the served loop, which is a flash write on the board "
            "— the HARD RULE applies: because someone asked for it on that "
            "screen, not to preview it.",
            [ex(f"show {cat.get('title') or cat['name']} on the {label}",
                f"POST /p/{pid}/show", {"kind": "catalog", "name": cat["name"]},
                f"{cat.get('seconds', 0):g} s loop from the library, already at "
                f"this panel's geometry") if cat else None,
             ex(f"put DINNER IS READY on the {label}",
                f"POST /p/{pid}/show",
                {"kind": "pattern", "name": "text",
                 "knobs": {"text": "DINNER IS READY", "bg": "fire"}},
                "backgrounds: plasma, sweep, fire, particles")
             if first("pattern", name="text") else None,
             ex(f"go back to the loop the server is holding for the {label}",
                f"POST /p/{pid}/show", {"kind": "server", "name": "server"},
                "free: the board already has those bytes")
             if first("server") else None])

    if store.panel.stream_host:
        stream_fx = first("stream", name=f"fx:{fx['name']}") if fx else None
        text = first("stream", name="text") or first("pattern", name="text")
        section("Live frames from the server",
                "The pod renders and pushes; nothing is written to the board. "
                f"Only the {label} has a frame port.",
                [ex(f"stream {fx['name']} to the {label} with every knob live",
                    f"POST /p/{pid}/show",
                    {"kind": "stream", "name": f"fx:{fx['name']}", "fps": 20},
                    "the same effect under the simulator: no board budget")
                 if stream_fx else None,
                 ex(f"put HOLA MATI on the {label}",
                    f"POST /p/{pid}/show",
                    {"kind": "stream", "name": "text", "knobs": {"text": "HOLA MATI"}},
                    "change the words without restarting: POST /p/%s/knob "
                    "{\"stream\":\"text\",\"knob\":\"text\",\"value\":\"...\"}" % pid)
                 if text else None,
                 ex(f"stop streaming to the {label}",
                    f"POST /p/{pid}/show", {"kind": "stream", "name": "stop"})
                 if store.panel.stream_host else None])

    # Scenes.list() is a {name: spec} mapping; iterating it gives names. Was
    # written as a list of rows here and crashed in production on the first
    # panel that had a scene, which no local test had — the fixture starts
    # empty. Accept either shape and take the names.
    scene_names = sorted(scenes) if isinstance(scenes, dict) else \
        [s["name"] if isinstance(s, dict) else str(s) for s in (scenes or ())]
    section("Slideshows",
            "A scene steps through shows on a timer. Steps that only switch "
            "slots are free; a step that bakes rewrites flash, and the server "
            "refuses more than one of those per scene.",
            [ex(f"run the {scene_names[0]} scene on the {label}",
                f"POST /p/{pid}/scene", {"scene": scene_names[0]})
             if scene_names else None,
             ex(f"cycle the {label}'s own gifs every two minutes",
                "PUT /scenes/<name>",
                {"steps": [{"kind": "gif", "name": g["name"], "seconds": 120}
                           for g in by_kind.get("gif", [])[:3]], "loop": True},
                "then POST /p/%s/scene {\"scene\": \"<name>\"}" % pid)
             if by_kind.get("gif") else None,
             ex(f"stop the slideshow on the {label}",
                f"POST /p/{pid}/scene", {"stop": True})
             if scene_names else None])

    preset_names = sorted(presets or {})
    section("Saved requests",
            "A preset is one show spec under a name — useful for anything "
            "asked for more than once.",
            [ex(f"apply the {preset_names[0]} preset to the {label}",
                f"POST /p/{pid}/show", {"preset": preset_names[0]})
             if preset_names else None,
             ex("save that as evening", "PUT /presets/evening",
                {"kind": "fx", "name": fx["name"]} if fx else {"kind": "server", "name": "server"},
                "a spec without `wait`; pin it with \"panel\" to refuse the other screen")])

    rows = slots.get("slots") or []
    pending = [r["name"] for r in rows if not r.get("on_board")]
    if store.panel.takes_slots:
      section("Replace what lives on the board's flash",
              f"**Each install is a flash write of up to "
              f"{store.panel.cap // 1024} KB** and takes 15–60 s"
              f"{', and restarts the board partway through' if pid == 'm4' else ''}. "
              f"{slots.get('used_bytes', 0) // 1024} KB used of "
              f"{(slots.get('used_bytes', 0) + slots.get('free_bytes', 0)) // 1024} KB, "
              f"{len(rows)} of {slots.get('max_files', 0)} files. Ask for one "
              f"because someone wants it on that screen — never to preview it.",
              [ex(f"put {cat.get('title') or cat['name']} on the {label}'s flash "
                  f"permanently",
                  f"POST /p/{pid}/gifs",
                  {"name": cat["name"].split("-", 1)[-1][:24] or cat["name"][:24],
                   "catalog": cat["name"]},
                  "a catalog piece, stored here so it can be rebuilt later")
               if cat else None,
               ex(f"bake ten seconds of the {fx_names[0]} effect onto the {label}",
                  f"POST /p/{pid}/gifs",
                  {"name": fx_names[0].replace("_", "-")[:24], "fx": fx_names[0],
                   "seconds": 10, "fps": 10, "colors": 64, "fit": "squash"},
                  "seconds 2–30, fps 2–20, colors 8–256, refused, not clamped; "
                  "an effect is fitted to the panel (squash | crop) and runs its "
                  "warm-up first (`warmup`, or the effect's WARMUP_S); `live` "
                  "and `pattern` bake the same way")
               if fx_names else None,
               ex(f"what is on the {label}'s flash?", f"GET /p/{pid}/gifs", None,
                  ("pending right now: " + ", ".join(pending)) if pending
                  else "`on_board: false` means stored here but not fetched yet"),
               ex(f"take {rows[0]['name']} off the {label}",
                  f"DELETE /p/{pid}/gifs/{rows[0]['name']}") if rows else None])

    if not store.panel.takes_slots:
        section("What this panel cannot be asked for",
                "Not a limitation to route around — asking anyway gets a 400 "
                "that says the same thing.",
                [ex(f"put something permanently on the {label}'s flash",
                    f"POST /p/{pid}/gifs", None,
                    "refused: this board's firmware has no pull/drop")])
    section("The board itself",
            "Restarting is the user's call, never a repair step taken quietly.",
            [ex(f"is the {label} up to date?", f"GET /p/{pid}/status", None,
                "`firmware.current` plus the board's own reason when an "
                "update refused to install"),
             ex(f"restart the {label}", f"POST /p/{pid}/reboot", {"hard": False},
                "`{\"hard\": true}` re-runs boot.py and its rollback, ~30 s dark"),
             ex(f"update the {label}'s software now",
                f"POST /p/{pid}/firmware", {"check": True},
                "answers without relaying when it already runs this build")])
    return out


def shows_for(store: Store, fx_catalog: dict, catalog: Catalog,
              scripts: "LiveLibrary") -> list[dict]:
    """Everything this panel can be asked to show, one entry per (kind, name):
    the slots the board reported (black, its gifs, its effects — enriched
    with the KNOBS schema and the current overrides when fx/ knows the
    name), the server loop, and every bake pattern with its parameters as
    knobs. A board that has not reported (the M4 never does) lists only the
    last two: those are the only kinds it can be asked for."""
    cur = store.current()
    out = []

    def entry(kind, name, **extra):
        e = {"kind": kind, "name": name,
             "current": bool(cur and cur["kind"] == kind and cur["name"] == name)}
        e.update(extra)
        return e

    for s in store.slots or ():
        if s["kind"] in ("black", "gif"):
            out.append(entry(s["kind"], s["name"]))
        elif s["kind"] == "fx":
            info = fx_catalog.get(s["name"])
            if info:
                out.append(entry("fx", s["name"], doc=info["doc"], notes=info["notes"],
                                 knobs=info["knobs"],
                                 values=store.knobs.get(s["name"], {})))
            else:
                out.append(entry("fx", s["name"], doc="", knobs={}, values={}))
    snap = store.snapshot
    live_id = catalog.id_for_etag(snap.etag, store.panel.id) if snap else None
    out.append(entry("server", "server", etag=snap.etag if snap else None,
                     source=snap.source if snap else None, catalog_id=live_id))
    # The served loop IS the catalog entry when the bytes match; for a board
    # that reports slots it is live only while that board sits on `server`.
    on_server = cur is None or cur["kind"] == "server"
    for it in catalog.items:
        a = it["assets"].get(store.panel.id)
        if a is None:
            continue
        out.append(entry("catalog", it["id"], title=it["name"], tags=it["tags"],
                         seconds=it["seconds"], bytes=a["bytes"],
                         current=bool(on_server and live_id == it["id"])))
    for name in PATTERNS:
        out.append(entry("pattern", name, knobs=pattern_knob_schema(name),
                         defaults=dict(PATTERN_DEFAULTS)))
    if store.panel.stream_host:
        run = store.streamer.status()
        if run and (not run.get("connected") or run.get("error")):
            run = None

        def is_running(kind, name):
            return bool(run and run["kind"] == kind and run["name"] == name)

        # Streamed kinds: the patterns live, the effects under the simulator
        # (every knob live, no board budget), the live scripts. `stop` ends
        # whichever runs. All S3-only: the M4 has no frame port.
        for name in PATTERNS:
            out.append(entry("stream", name, knobs=stream_knob_schema(),
                             current=is_running("stream", name)))
        for name, info in fx_catalog.items():
            out.append(entry("stream", "fx:" + name, doc=info["doc"],
                             notes=info["notes"],
                             knobs={**STREAM_BASE_KNOBS, **info["knobs"]},
                             current=is_running("stream", "fx:" + name)))
        for it in catalog.items:
            if store.panel.id in it["assets"]:
                out.append(entry("stream", "gif:" + it["id"], title=it["name"],
                                 tags=it["tags"], knobs=dict(STREAM_BASE_KNOBS),
                                 current=is_running("stream", "gif:" + it["id"])))
        for it in scripts.public():
            out.append(entry("live", it["id"], doc=it["doc"], origin=it["origin"],
                             notes=it.get("notes", ""),
                             knobs={**STREAM_BASE_KNOBS, **it["knobs"]},
                             fps=it["fps"], current=is_running("live", it["id"])))
        out.append(entry("stream", "stop", knobs={}, current=False))
    return out


def validate_show_spec(spec, fx_catalog: dict, catalog: Catalog,
                       scripts: "LiveLibrary") -> dict:
    """Shape-check a show request / preset body without touching a board:
    kind, name, knobs (coerced for fx; parsed for pattern), optional panel.
    Returns the normalized spec; raises ApiError 400."""
    if not isinstance(spec, dict):
        raise ApiError(400, 'body wants {"kind": ..., "name": ..., "knobs": {...}}')
    kind = spec.get("kind")
    if kind not in SHOW_KINDS:
        raise ApiError(400, f"kind must be one of {', '.join(SHOW_KINDS)}")
    name = kind if kind in ("black", "server") else spec.get("name")
    if not isinstance(name, str) or not name or len(name) > 64 \
            or not all(32 < ord(c) < 127 for c in name):
        raise ApiError(400, f"{kind} wants a name (printable, no spaces)")
    knobs = spec.get("knobs") or {}
    if not isinstance(knobs, dict):
        raise ApiError(400, "knobs must be an object")
    out = {"kind": kind, "name": name, "knobs": {}}
    if kind == "pattern":
        if name not in PATTERNS:
            raise ApiError(400, f"pattern must be one of {', '.join(PATTERNS)}")
        body = dict(knobs)
        body["test"] = name
        params, _ = parse_pattern_request(json.dumps(body).encode(), scoped=True)
        out["knobs"] = {k: v for k, v in params.items() if k != "test"}
    elif kind == "fx":
        schema = fx_catalog.get(name, {}).get("knobs", {})
        for key, value in knobs.items():
            if key not in schema:
                raise ApiError(400, f"{name} has no knob {key!r}; it has "
                                    f"{', '.join(schema) or 'none'}")
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ApiError(400, f"{key}: value must be a number")
            try:
                out["knobs"][key] = fxsim.knob_coerce(schema[key], value)
            except ValueError as exc:
                raise ApiError(400, f"{key}: {exc}") from exc
    elif kind == "catalog":
        if catalog.get(name) is None:
            raise ApiError(400, f"no catalog entry {name!r}; GET /catalog lists them")
        if knobs:
            raise ApiError(400, "catalog takes no knobs")
    elif kind in STREAMED_KINDS:
        if kind == "stream":
            if name == "stop":
                schema = {}
            elif name in PATTERNS:
                schema = stream_knob_schema()
            elif name.startswith("fx:") and name[3:] in fx_catalog:
                schema = {**STREAM_BASE_KNOBS, **fx_catalog[name[3:]]["knobs"]}
            elif name.startswith("gif:") and catalog.get(name[4:]) is not None:
                schema = dict(STREAM_BASE_KNOBS)
            else:
                raise ApiError(400, f"stream wants one of {', '.join(PATTERNS)}, "
                                    f"{', '.join('fx:' + n for n in fx_catalog)}, "
                                    f"gif:<catalog id>, or stop")
        else:
            info = scripts.get(name)
            if info is None:
                raise ApiError(400, f"no live script {name!r}; GET /live lists them")
            schema = {**STREAM_BASE_KNOBS, **info["knobs"]}
        for key, value in knobs.items():
            if key not in schema:
                raise ApiError(400, f"{kind} {name} has no knob {key!r}; it has "
                                    f"{', '.join(schema) or 'none'}")
            try:
                out["knobs"][key] = live.coerce(schema[key], value)
            except ValueError as exc:
                raise ApiError(400, f"{key}: {exc}") from exc
        if kind == "stream" and name == "text" and not out["knobs"].get("text"):
            raise ApiError(400, "stream text wants knobs.text")
    elif knobs:
        raise ApiError(400, f"{kind} takes no knobs")
    panel = spec.get("panel")
    if panel is not None:
        out["panel"] = resolve_panel(str(panel)).id
    return out


def run_show(store: Store, spec: dict, wait_s: float, catalog: Catalog,
             scripts: "LiveLibrary", fx_catalog: dict,
             stop=lambda: False) -> tuple[int, dict]:
    """Put one thing on the panel and wait up to wait_s for evidence that it
    landed. `spec` comes from validate_show_spec.

    Evidence is what the board itself does afterwards, never a timer:
    - black/server/gif/fx: the board acts on the CTL line, drops its stream
      and reconnects with a fresh X-Slots — a report newer than the one we
      started with, with `*` on the requested slot.
    - pattern/catalog: the board fetched the new etag (a 200 on its
      current.gif). A board with a control channel plays that file only from
      its server slot, so unless its last report already says `server` the
      server also queues `server` (held until the board next takes its
      stream, if it holds none now), and the show lands only once a fresh
      report says the board is on it. A board that has never reported since
      this process started (no control channel) lands on the fetch alone.
    200 when landed, 202 when queued/baked without evidence in time: the
    caller then polls GET /p/<panel>/status (`current`, `fetched`).

    `stop` is the scene runner's "this step is no longer current" (it notifies
    store.change when that flips): the wait ends there, and a park seen after
    it is not this show's to recover — a power-off cancels the scene before
    it queues black, and reloading on that black would undo the off."""
    kind, name, knobs = spec["kind"], spec["name"], spec["knobs"]
    t0 = time.monotonic()
    result = {"panel": store.panel.id, "kind": kind, "name": name, "knobs": knobs}
    with store.change:
        seq0 = store.slots_seq
    if kind in STREAMED_KINDS:
        if store.panel.stream_host is None:
            raise ApiError(400, f"{store.panel.id} has no frame port the server can reach")
        if kind == "stream" and name == "stop":
            before = store.streamer.stop()
            result.update({"landed": True, "stopped": before,
                           "evidence": {"waited_s": 0.0, "note": "the socket is closed; the "
                                        f"board hands the panel back after {STREAM_IDLE_S:g} s"}})
            return 200, result
        if store.streamer.running(kind, name):
            # Same thing already on the wire: apply the knobs in place and
            # report the running stream — no restart, no black gap.
            for key, value in knobs.items():
                store.streamer.set(key, value)
            st = store.streamer.status()
            result.update({"landed": True, "stream": st, "updated": True,
                           "evidence": {"waited_s": 0.0, "frames_sent": st["sent"],
                                        "frames_dropped": st["dropped"]}})
            return 200, result
        source_knobs = {k: v for k, v in knobs.items() if k not in STREAM_BASE_KNOBS}
        try:
            if kind == "live":
                source = live.ScriptSource(scripts.path(name), store.panel.geo, source_knobs)
            elif name.startswith("gif:"):
                # A catalog GIF played as frames: the board shows it without
                # a byte written to its flash.
                path = catalog.asset(name[4:], store.panel.id)
                if path is None:
                    raise ApiError(400, f"catalog entry {name[4:]!r} has no "
                                        f"{store.panel.geometry} asset for {store.panel.id}")
                source = live.GifSource(path, store.panel.geo)
            elif name.startswith("fx:"):
                source = live.FxSource(name[3:], store.panel.geo,
                                       float(knobs.get("fps", STREAM_FPS_DEFAULT)), source_knobs)
            else:
                source = live.PatternSource(gen.make_test_renderer, name, store.panel.geo,
                                            source_knobs.get("text", ""),
                                            source_knobs.get("bg", "plasma"))
        except live.ScriptError as exc:
            raise ApiError(422, f"{name}: {exc}", detail=exc.detail) from exc
        except ValueError as exc:
            raise ApiError(400, f"{name}: {exc}") from exc
        run = store.streamer.start(kind, name, knobs, source)
        # Evidence: the board's socket took real frames — a listening port
        # that accepts bytes is the board in stream mode (its frame loop is
        # what reads them); a dead board refuses the connect (409 above) or
        # stalls the writes (dropped climbs, sent does not).
        ok = store.streamer.wait_frames(10, max(0.0, wait_s))
        with store.change:
            store.change.notify_all()
        st = store.streamer.status() or run
        result.update({"landed": ok, "stream": st,
                       "evidence": {"waited_s": round(time.monotonic() - t0, 2),
                                    "frames_sent": st.get("sent", 0),
                                    "frames_dropped": st.get("dropped", 0)}})
        if st.get("error"):
            result["note"] = st["error"]
            if st.get("traceback"):
                result["traceback"] = st["traceback"]
            return 422, result
        if not ok:
            result["note"] = (f"the board accepted the connection but took "
                              f"{st.get('sent', 0)} frames in {wait_s:g} s; poll "
                              f"GET /p/{store.panel.id}/status (stream)")
        return (200 if ok else 202), result
    # Anything else replaces a running stream: frames on :5001 would keep
    # preempting the slot the caller just asked for.
    if store.streamer.status() is not None:
        result["stopped_stream"] = store.streamer.stop()

    def parked():
        # The M4 out of heap (incident 2026-10-26; again on the sunset
        # power-on 2026-10-27 and 10-28, gitops #1506): the board took
        # the line, saved the slot to nvm, could not get the decoder's
        # 24 KB in one piece after a while on black, parked on black
        # without saving that, and reconnected saying so. A reload gives
        # it a fresh heap and boots it into the saved slot — measured
        # 2026-10-28 23:58: reload, and the M4 came back on `rain`.
        # gif/server only: those are the switches that open a decoder.
        cur = store.current()
        return kind in ("gif", "server") and store.slots_seq > seq0 \
            and bool(cur) and cur["kind"] == "black"

    if kind in ("pattern", "catalog"):
        if kind == "pattern":
            params = dict(knobs)
            params["test"] = name
            snap = store.bake(params, reuse=True)
        else:
            path = catalog.asset(name, store.panel.id)
            if path is None:
                raise ApiError(400, f"catalog entry {name!r} has no {store.panel.geometry} "
                                    f"asset for {store.panel.id}")
            snap = store.upload(path.read_bytes(), source=f"catalog:{name}")
        result.update({"etag": snap.etag, "bytes": len(snap.data), "seconds": snap.seconds})
        # On an fx, a gif or black the download alone changes nothing on the
        # panel: 2026-10-26 the S3 fetched dino-night-run, stayed on `cyclic`,
        # and this answered 200 landed. Queued after the upload, so the board
        # finds the new etag when it gets to its server slot; queued even with
        # no stream held (a live script on the S3's frame port, a reconnect,
        # a server restart before the first report), since the line waits for
        # the next hold. A board without a control channel ignores it.
        with store.change:
            cur = store.current()
            # Holding its stream without ever sending X-Slots = no control
            # channel (see the CTL branch below): nothing to switch.
            no_ctl = store.slots is None and store.streams > 0
            switch = not no_ctl and not (cur is not None and cur["kind"] == "server")
            if switch:
                store.ctl_queue.append("server")
                store.change.notify_all()
        if switch:
            result["queued"] = ["server"]

        def landed():
            if not (store.fetched and store.fetched["etag"] == snap.etag):
                return False
            if not switch or store.slots is None:
                return True  # already on server, or a board that never reports
            cur = store.current()
            return store.slots_seq > seq0 and bool(cur) and cur["kind"] == "server"
    else:
        reported = {(s["kind"], s["name"]) for s in store.slots or ()}
        if kind in CTL_KINDS and store.slots is None and store.streams:
            # A board that holds a /stream but has never sent X-Slots is the
            # M4: its firmware's line handler knows PING, NEW and BYE and logs
            # anything else as `srv: stream? …`. Queueing a CTL line it will
            # drop looked like success (202, "no landing evidence") until the
            # dwell ran out, which is worse than a refusal.
            raise ApiError(400, f"{store.panel.id} reports no slots, so it has no "
                                f"control channel: its firmware takes only NEW/BYE and "
                                f"ignores `{kind}`. It can show pattern, catalog and "
                                f"server — GET /p/{store.panel.id}/shows lists them")
        if kind in ("gif", "fx") and store.slots is not None and (kind, name) not in reported:
            raise ApiError(400, f"{store.panel.id} reports no {kind} named {name!r}; "
                                f"GET /p/{store.panel.id}/shows lists what it has")
        # Settings first, so the effect opens with them; events after the
        # switch, so they reach the effect the switch starts (the board
        # queues a fire for an effect that is not running yet, and plays it
        # at once when it already is). Only settings are mirrored.
        schema = fx_catalog.get(name, {}).get("knobs", {}) if kind == "fx" else {}
        settings = fxsim.knob_settings(schema, knobs)
        lines = [f"set {name} {k} {fmt_knob(v)}" for k, v in settings.items()]
        lines.append(f"{kind} {name}" if kind in ("gif", "fx") else kind)
        lines += [f"fire {name} {k} {fmt_knob(v)}" for k, v in knobs.items()
                  if k not in settings]
        with store.change:
            if store.streams == 0:
                raise ApiError(409, f"{store.panel.id} holds no /stream right now "
                                    f"(off, on USB, or reconnecting); nothing to "
                                    f"relay the command to")
            store.ctl_queue.extend(lines)
            if settings:
                store.knobs.setdefault(name, {}).update(settings)
            store.change.notify_all()
        result["queued"] = lines

        def landed():
            cur = store.current()
            return store.slots_seq > seq0 and bool(cur) \
                and cur["kind"] == kind and cur["name"] == name

    with store.change:
        store.change.wait_for(lambda: landed() or parked() or stop(),
                              timeout=max(0.0, wait_s))
        if not landed() and parked() and not stop():
            # Once per show: a board that parks again after a fresh boot has a
            # problem a reload loop would only hide.
            seq0 = store.slots_seq  # landed() now wants the report after the reload
            store.ctl_queue.append("reload")
            store.change.notify_all()
            result["queued"] = result["queued"] + ["reload"]
            result["recovery"] = (f"{store.panel.id} reported black instead of "
                                  f"{kind} {name}: out of heap for the decoder; "
                                  f"reloading it into the slot it saved")
            log(f"[show:{store.panel.id}] parked on black after `{kind} {name}`; "
                f"relaying reload")
            store.change.wait_for(lambda: landed() or stop(),
                                  timeout=max(0.0, wait_s - (time.monotonic() - t0)))
        ok = landed()
        result["landed"] = ok
        result["evidence"] = {
            "waited_s": round(time.monotonic() - t0, 2),
            "fetched": store.fetched,
            "current": store.current(),
            "slots_reported_since": store.slots_seq > seq0,
        }
    if not ok:
        result["note"] = (f"no landing evidence within {wait_s:g} s; the board may "
                          f"still be fetching or reconnecting — poll "
                          f"GET /p/{store.panel.id}/status (current, fetched)")
    return (200 if ok else 202), result


def can_be_told(store: Store) -> bool:
    """Whether a scene may hold steps the board is *told* to show (a slot, an
    effect, black), rather than streamed. Only a board connected right now
    without a slots report is known to take nothing but frames — firmware
    that predates the control channel. One that has not reported because it
    is not connected (a restart, a board unplugged at sunset) is given the
    benefit of the doubt, as resolve_step gives its manifest: the runner
    keeps the scene and it plays when the board is back. Before 0.26.0 this
    was `slots is not None`, and a schedule firing while the board was away
    was refused for every step."""
    with store.change:
        return not (store.streams and store.slots is None)


def resume_target(store: Store) -> dict | None:
    """What "on" should put back for this panel, read off what is on it now.

    A running slideshow is the answer when there is one: restarting the scene
    is what a person means by "back on", not freezing its current step. Then
    the show itself, in the shape POST /show takes, so turning the panel back
    on is the same request anyone else would have made. None when the panel
    is already black or the server knows nothing — neither is worth
    remembering, and neither may overwrite the memory of a real one.
    """
    now = store.now()
    if now is None or now["kind"] == "black":
        return None
    runner = getattr(store, "scene_runner", None)
    scene = runner.status() if runner else None
    # Random mode is started again from its recipe, with a fresh draw.
    if scene and scene.get("random"):
        return {"random": scene["random"]}
    # An unsaved scene (POST /scene {"steps": …}) has no name to start again
    # by, so it falls through to whichever of its steps is up.
    if scene and scene.get("name"):
        return {"scene": scene["name"]}
    kind, name = now["kind"], now["name"]
    # now() reports the board's slot or the served loop, never the bake that
    # produced one: a pattern shows up as `server`. If that ever changes, a
    # resume would hand validate_show_spec a spec with no knobs and silently
    # rebake flash, so it is asserted rather than assumed.
    assert kind not in BAKE_KINDS, f"now() reported a {kind}"
    if kind == "fx":
        return {"kind": kind, "name": name, "knobs": dict(now["values"])}
    if kind in STREAMED_KINDS:
        # The streamer's knobs are the coerced ones it was started with,
        # fps and cap included, which is exactly what /show takes back.
        return {"kind": kind, "name": name, "knobs": dict(now["knobs"])}
    return {"kind": kind, "name": name, "knobs": {}}


def etag_matches(header: str | None, etag: str) -> bool:
    """RFC 9110 If-None-Match: `*`, or any (weak-prefixed) tag in the list."""
    if not header:
        return False
    header = header.strip()
    if header == "*":
        return True
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:].strip()
        if candidate == etag:
            return True
    return False


_firmware_lock = threading.Lock()
_firmware_digests: dict = {}


def _firmware_paths(panel: Panel) -> tuple[Path, Path | None]:
    source, mpy = FIRMWARE_FILES[panel.id]
    return FIRMWARE_ROOT / source, (FIRMWARE_ROOT / mpy if mpy else None)


def _firmware_key(paths: tuple[Path, Path | None]) -> tuple:
    """(mtime, size) of each file the firmware is built from; OSError when
    one is missing."""
    return tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in paths if p)


def firmware_file(panel: Panel) -> tuple[bytes, str, int]:
    """The bytes of a panel's code.py, its ETag and its adler32.

    What goes out is `ledwall.firmware.strip_source` of what is in the image:
    comments and docstrings cost the M4 heap it needs for the gif decoder, and
    a 66 KB build could not open a single slot on the real board where the
    34 KB strip of the same source runs at 16.7 fps. For the M4 the stripped
    loader then carries the compiled program (`m4_bundle`), so the board
    never compiles the firmware into that heap at all. The digests describe
    the bytes actually sent, because they are what the board verifies and
    stores.

    The files are read on every hit because a rebuilt image is the only thing
    that can change them and nothing downstream would notice a stale copy;
    the build and the digests are memoized on (mtime, size) so a board polling
    hourly costs a stat and a read, not a parse. adler32 travels along because
    the board checks what it wrote to flash with it — it has no hashlib it can
    count on, and a truncated download is the failure that would otherwise
    brick it.
    """
    paths = _firmware_paths(panel)
    try:
        key = _firmware_key(paths)
        source = paths[0].read_text()
        mpy = paths[1].read_bytes() if paths[1] else None
    except OSError as exc:
        raise ApiError(404, f"this image carries no firmware for {panel.id} "
                            f"({exc.filename}); GET /firmware lists what it has") from exc
    with _firmware_lock:
        hit = _firmware_digests.get(paths)
        if hit is None or hit[0] != key:
            data = m4_bundle(source, mpy) if mpy is not None else strip_source(source).encode()
            hit = (key, data, _etag(data), zlib.adler32(data) & 0xFFFFFFFF)
            _firmware_digests[paths] = hit
    return hit[1], hit[2], hit[3]


def firmware_etag(panel: Panel) -> str | None:
    """The ETag of the code.py this image carries for a panel, None when it
    carries none.

    Separate from firmware_file because every GET /status asks, and only for
    the tag: a (mtime, size) hit on the memo answers from a stat, instead of
    reading 60 KB off the PVC to hash bytes nothing is going to send.
    """
    if panel.id not in FIRMWARE_FILES:
        return None
    paths = _firmware_paths(panel)
    try:
        key = _firmware_key(paths)
    except OSError:
        return None
    with _firmware_lock:
        hit = _firmware_digests.get(paths)
    if hit is not None and hit[0] == key:
        return hit[2]
    try:
        return firmware_file(panel)[1]
    except ApiError:
        return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "led-visualsgen/" + ledwall.__version__
    sys_version = ""

    bakery: Bakery      # injected on the class by main()
    ui_body: bytes
    ui_etag: str
    fx: dict            # fxsim.fx_catalog(): what GET /fx serves
    previewer: Previewer
    presets: Presets
    catalog: Catalog
    scripts: LiveLibrary
    effects: FxLibrary  # the writable half of fx/, pushed to the board's flash
    scenes: Scenes      # saved slideshows; the runners live on the Bakery
    provenance: Provenance  # when and how each authored thing was made

    # ---- plumbing ----------------------------------------------------------

    def log_message(self, fmt, *args):
        log("[http] %s %s" % (self.address_string(), fmt % args))

    def _respond(self, status: int, body: bytes, content_type: str,
                 headers: tuple[tuple[str, str], ...] = ()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: int, payload: dict, headers=()):
        self._respond(status, json.dumps(payload).encode() + b"\n",
                      "application/json", headers)

    def _error(self, exc: ApiError):
        body = {"error": exc.message}
        if exc.detail:
            body["traceback"] = exc.detail
        self._json(exc.status, body)

    def _read_body(self, limit: int) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            raise ApiError(411, "chunked bodies are not supported; send "
                                "Content-Length")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ApiError(400, "malformed Content-Length") from exc
        if length <= 0:
            raise ApiError(400, "empty body")
        if length > limit:
            raise ApiError(413, f"body is {length} bytes, cap is {limit}")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ApiError(400, "body shorter than Content-Length")
        return body

    def _dispatch(self, exact: dict, scoped: dict):
        """Exact paths first, then /p/<panel>/<leaf>.

        Two tables rather than a regex router: the exact set is tiny and the
        scoped set is the same three leaves for every panel, so a miss can say
        which of the two shapes it failed to match.
        """
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        # Who is writing is settled before the write, never after it: a slow
        # lookup then delays a request that has not touched anything yet,
        # rather than the answer to one that has (an fx PUT is a flash write).
        self._who = None
        if self.command == "PUT" and path.split("/")[1:2] in (
                ["catalog"], ["fx"], ["live"], ["presets"], ["scenes"], ["info"]):
            self._who = self._caller()
        try:
            if needs_owner(self.command, path) and self._owner_via() is None:
                # The body is left unread, so the connection must not carry
                # another request after this answer.
                self.close_connection = True
                raise ApiError(403, "owner only: sign in on the Manage tab"
                               if owner_password() else
                               "owner only, and this server has no owner password "
                               f"({OWNER_PASSWORD_FILE}); use kubectl port-forward")
            handler = exact.get(path)
            if handler is not None:
                handler()
                return
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "p":
                leaf = scoped.get(parts[2])
                if leaf is None:
                    raise ApiError(404, "no %s route /p/<panel>/%s; this panel "
                                        "serves %s"
                                        % (self.command, parts[2],
                                           ", ".join(sorted(scoped))))
                leaf(self.bakery.store(resolve_panel(unquote(parts[1]))))
                return
            if len(parts) == 4 and parts[0] == "p" and parts[2] == "gifs":
                # One slot file: the only /p/<panel>/ path with a name under
                # the leaf, because the board addresses a slot by its name.
                self._gif_slot(self.bakery.store(resolve_panel(unquote(parts[1]))),
                               unquote(parts[3]))
                return
            if len(parts) == 3 and parts[0] == "fx" and parts[2] == "preview.gif" \
                    and self.command == "GET":
                self._fx_preview(unquote(parts[1]))
                return
            if len(parts) == 3 and parts[0] == "info":
                self._info(unquote(parts[1]), unquote(parts[2]))
                return
            if len(parts) == 2 and parts[0] == "presets":
                self._preset(unquote(parts[1]))
                return
            if len(parts) == 2 and parts[0] == "scenes":
                self._scene_item(unquote(parts[1]))
                return
            if len(parts) == 2 and parts[0] == "schedules":
                self._schedule_item(unquote(parts[1]))
                return
            if len(parts) == 3 and parts[0] == "schedules" and parts[2] == "run" \
                    and self.command == "POST":
                # The body means nothing here, but it is read: left on the
                # socket it becomes the start of the next keep-alive request.
                if int(self.headers.get("Content-Length") or 0) > 0:
                    self._read_body(MAX_JSON_BYTES)
                rule = self.schedules.run_now(unquote(parts[1]))
                self._json(200, {"rule": rule, "result": rule["last"]})
                return
            if len(parts) == 2 and parts[0] == "catalog":
                self._catalog_item(unquote(parts[1]))
                return
            if len(parts) == 2 and parts[0] == "docs" and self.command == "GET":
                self._docs(unquote(parts[1]))
                return
            if len(parts) == 2 and parts[0] == "fx":
                self._fx_item(unquote(parts[1]))
                return
            if len(parts) == 2 and parts[0] == "live":
                self._live_item(unquote(parts[1]))
                return
            if len(parts) == 3 and parts[0] == "live" and parts[2] == "preview.gif" \
                    and self.command == "GET":
                self._live_preview(unquote(parts[1]))
                return
            if len(parts) == 3 and parts[0] == "pattern" and parts[2] == "preview.gif" \
                    and self.command == "GET":
                self._pattern_preview(unquote(parts[1]))
                return
            if len(parts) == 3 and parts[0] == "firmware" and parts[2] == "code.py" \
                    and self.command == "GET":
                self._firmware(unquote(parts[1]))
                return
            self._json(404, {"error": f"no route for {self.command} {path}"})
        except ApiError as exc:
            self._error(exc)
        except Exception as exc:  # never leak a traceback to a panel
            log(f"[http] unhandled: {exc!r}")
            self._json(500, {"error": f"internal error: {exc}"})

    # ---- routes ------------------------------------------------------------

    def do_GET(self):
        self._dispatch(
            {
                "/": self._ui,
                "/owner": self._owner,
                "/healthz": self._healthz,
                "/panels": self._panels,
                "/status": self._status_all,
                "/fx": self._fx,
                "/shows": self._shows_all,
                "/presets": self._presets_list,
                "/catalog": self._catalog,
                "/live": self._live_list,
                "/docs": self._docs_index,
                "/scenes": self._scenes_list,
                "/schedules": self._schedules_list,
                "/site": self._site,
                "/examples": self._examples_all,
                "/firmware": self._firmware_list,
                "/icon.png": self._icon,
                # The M4's deployed firmware predates panel-scoped paths and
                # the board has no OTA path: same handlers, one hop earlier.
                "/current.gif": lambda: self._get_gif(self._legacy_store()),
                "/stream": lambda: self._stream(self._legacy_store()),
            },
            {
                "current.gif": self._get_gif,
                "stream": self._stream,
                "status": self._status_one,
                "shows": self._shows_one,
                "now.gif": self._now_gif,
                "gifs": self._gifs,
                "health": self._health,
                "scenes": self._scenes_one,
                "random": self._random_one,
                "examples": self._examples_one,
                "brightness": self._brightness,
            },
        )

    def do_POST(self):
        self._dispatch({"/pattern": self._post_pattern, "/schedules": self._schedule_create,
                        "/owner": self._owner},
                       {"pattern": self._post_pattern_scoped,
                        "ctl": self._post_ctl,
                        "knob": self._post_knob,
                        "scene": self._post_scene,
                        "show": self._post_show,
                        "power": self._post_power,
                        "gifs": self._post_gifs,
                        "reboot": self._post_reboot,
                        "firmware": self._post_firmware,
                        "name": self._post_name})

    def do_PUT(self):
        self._dispatch({"/site": self._site}, {"current.gif": self._put_gif,
                                               "brightness": self._brightness})

    def do_DELETE(self):
        self._dispatch({"/owner": self._owner}, {})

    def _legacy_store(self) -> Store:
        return self.bakery.stores[LEGACY_PANEL]

    # ---- handlers ----------------------------------------------------------

    def _healthz(self):
        self._respond(200, b"ok\n", "text/plain; charset=utf-8")

    def _ui(self):
        headers = (("ETag", self.ui_etag), ("Cache-Control", "no-cache"))
        if etag_matches(self.headers.get("If-None-Match"), self.ui_etag):
            self._respond(304, b"", "text/html; charset=utf-8", headers)
            return
        self._respond(200, self.ui_body, "text/html; charset=utf-8", headers)

    def _panels(self):
        self._json(200, {"panels": [{**p.info(), "name": self.bakery.stores[p.id].name}
                                    for p in PANELS]})

    def _post_name(self, store: Store):
        """POST /p/<panel>/name {"name": "kitchen S3"}: what people call this
        board, so a write button can say which board it writes to once there
        are two of a model. `null` or "" forgets it (the UI falls back to the
        id). Display only: routes, aliases and scenes never use it."""
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict) or "name" not in body:
            raise ApiError(400, 'body wants {"name": "kitchen S3"} (or null to forget it)')
        store.set_name(body["name"])
        self._json(200, {"panel": store.panel.id, "name": store.name})

    def _status_all(self):
        self._json(200, {"panels": {p.id: {**self.bakery.stores[p.id].status(),
                                           "schedule": self.schedules.next_for(p.id)}
                                    for p in PANELS}})

    def _status_one(self, store: Store):
        self._json(200, {**store.status(), "schedule": self.schedules.next_for(store.panel.id)})

    # ---- schedules ---------------------------------------------------------

    def _body_json(self):
        try:
            return json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc

    def _scene_model(self, name: str) -> str | None:
        return (self.scenes.list().get(name) or {}).get("model")

    def _site(self):
        """GET /site, PUT /site {lat, lon, tz}: where the wall is (for the
        sun) and the clock its schedules read. Kept on the data volume only."""
        if self.command == "PUT":
            self._json(200, self.schedules.set_site(self._body_json()))
        else:
            self._json(200, self.schedules.site_view())

    def _brightness(self, store: Store):
        """GET /p/<panel>/brightness, PUT {"level": 0.3}: the board's
        brightness (see BRIGHTNESS_MIN). A PUT always stores; it reaches the
        board now if the board is connected, otherwise when it reconnects."""
        if self.command == "PUT":
            body = self._body_json()
            if not isinstance(body, dict) or "level" not in body:
                raise ApiError(400, 'body wants {"level": 0.3} (1 = full)')
            self._json(200, store.set_brightness(brightness_level(body["level"])))
        else:
            self._json(200, store.brightness_status())

    def _schedules_list(self):
        panel = self._query().get("panel")
        pid = resolve_panel(panel).id if panel else None
        zone = self.schedules.tz()[0]
        self._json(200, {"rules": self.schedules.list(pid), "site": self.schedules.site_view(),
                         "now": _iso_at(datetime.now(timezone.utc), zone)})

    def _schedule_create(self):
        self._json(201, {"rule": self.schedules.create(self._body_json(), self._scene_model)})

    def _schedule_item(self, rid: str):
        if self.command == "GET":
            self._json(200, {"rule": self.schedules.view(rid)})
        elif self.command == "PUT":
            self._json(200, {"rule": self.schedules.replace(rid, self._body_json(),
                                                            self._scene_model)})
        elif self.command == "DELETE":
            self.schedules.delete(rid)
            self._json(200, {"id": rid, "deleted": True})
        else:
            raise ApiError(405, "a schedule takes GET, PUT, DELETE; POST …/run fires it now")

    def _note_flash_header(self, store: Store):
        # The panel reports its free flash on /stream connects and
        # /current.gif fetches; remember it per panel so bake and upload can
        # refuse anything that display could never install.
        free = self.headers.get("X-Flash-Free")
        if free is not None:
            try:
                store.note_device(int(free))
            except ValueError:
                pass  # junk header: ignore, never fail telemetry

    def _stream(self, store: Store):
        """Hold the response open; push one line the moment a bake lands.

        Wire format is line events: `PING` every STREAM_PING_S (feeds NAT
        conntrack and the device's 60s liveness window), `NEW <etag>` when
        this panel's published snapshot stops matching the client's
        If-None-Match (then close — the client fetches its current.gif and
        reconnects), `CTL <words>` for each command queued by POST /ctl (the
        device resolves it and reconnects with a fresh X-Slots), `BYE` at
        the STREAM_MAX_S cap. A client that connects already-stale gets its
        NEW immediately: wait_for evaluates the predicate before first
        waiting, so a reconnect after a missed bake degenerates to exactly
        one poll.

        Everything after end_headers() is hand-written body bytes: no _json
        error paths from here on — a send failure just means the peer is gone.
        """
        self._note_flash_header(store)
        slots = self.headers.get("X-Slots")
        if slots is not None:
            store.note_slots(slots)
        knobs = self.headers.get("X-Knobs")
        if knobs is not None:  # absent (older firmware) leaves the mirror alone
            store.note_knobs(knobs)
        # None = cannot dim on the board; a line = this connection's own first
        # words (see Store.note_dim for why not the shared queue).
        dim_line = store.note_dim(self.headers.get("X-Dim"))
        boot = self.headers.get("X-Boot")
        if boot is not None:  # absent = firmware older than issue #30
            store.note_boot(boot)
        running = self.headers.get("X-Firmware")
        fw_error = self.headers.get("X-Firmware-Error")
        if running is not None or fw_error is not None:  # absent = never
            #   self-updated and nothing went wrong; do not guess either way
            store.note_firmware(running or "", fw_error or "")
        if slots is not None:
            # Tied to the slots report, not sent on its own: a board that says
            # what it holds is also saying whether the last change to it took.
            # Absent header with a report present = nothing wrong.
            store.note_slot_error(self.headers.get("X-Slot-Error") or "")
            store.note_gif_error(self.headers.get("X-Gif-Error") or "")
        client_etag = self.headers.get("If-None-Match")
        store.note_board_etag(client_etag)
        self.send_response(200)
        self.send_header("Content-Type", "text/x-led-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        # A peer that vanished mid-hold must fail the next write instead of
        # parking this thread on a full TCP buffer forever.
        self.connection.settimeout(STREAM_SEND_TIMEOUT_S)
        # The device never sends on a held stream, so a blocking recv here
        # returns only at EOF/reset: this watcher turns "peer closed" into a
        # condition wake-up within milliseconds. Without it the hold would
        # discover the close at its next PING (up to STREAM_PING_S later), and
        # in that window the device's reconnect would make two holds compete
        # for one ctl_queue - the ghost would drain and discard a command
        # (the device closes after every CTL it acts on, so the window is
        # exactly when the next click arrives).
        gone = threading.Event()
        done = threading.Event()  # handler finished: lets the watcher exit
        sock = self.connection

        def watch():
            try:
                while not done.is_set():
                    try:
                        if not sock.recv(64):
                            break
                    except TimeoutError:
                        continue  # STREAM_SEND_TIMEOUT_S applies to recv too
            except OSError:
                pass
            gone.set()
            with store.change:
                store.change.notify_all()

        threading.Thread(target=watch, daemon=True,
                         name=f"stream-watch-{store.panel.id}").start()

        def pending():
            if gone.is_set():
                return gone
            snap = store.snapshot
            if snap is not None and not etag_matches(client_etag, snap.etag):
                return snap
            if store.ctl_queue:
                lines, store.ctl_queue[:] = list(store.ctl_queue), []
                return lines
            return None

        deadline = time.monotonic() + STREAM_MAX_S
        with store.change:
            store.streams += 1
        try:
            if dim_line:
                self.wfile.write(b"CTL %s\n" % dim_line.encode())
                log(f"[stream:{store.panel.id}] {self.address_string()} <- CTL {dim_line}")
            while True:
                with store.change:
                    got = store.change.wait_for(pending, timeout=STREAM_PING_S)
                if got is gone:
                    log(f"[stream:{store.panel.id}] {self.address_string()} "
                        f"closed by peer")
                    return
                if isinstance(got, Snapshot):
                    self.wfile.write(b"NEW %s\n" % got.etag.encode())
                    log(f"[stream:{store.panel.id}] {self.address_string()} "
                        f"<- NEW {got.etag}")
                    return
                if got:
                    for line in got:
                        self.wfile.write(b"CTL %s\n" % line.encode())
                        log(f"[stream:{store.panel.id}] "
                            f"{self.address_string()} <- CTL {line}")
                    continue
                if time.monotonic() >= deadline:
                    self.wfile.write(b"BYE\n")
                    return
                self.wfile.write(b"PING\n")
        except OSError as exc:
            log(f"[stream:{store.panel.id}] {self.address_string()} gone ({exc})")
        finally:
            done.set()
            with store.change:
                store.streams -= 1

    def _post_ctl(self, store: Store):
        """Relay one control-port command to the panel over its held stream.

        Body: {"cmd": "fx aurora"} — the same grammar as the device's TCP
        :5002 port (list|status|next|prev|slot N|fx NAME|gif NAME|black|
        server); the device resolves it, so an unknown name fails there (on
        its console), not here. 202: queued on a live stream. 409: no stream
        held, nothing to relay to."""
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        cmd = body.get("cmd") if isinstance(body, dict) else None
        if not isinstance(cmd, str) or not cmd.strip():
            raise ApiError(400, 'body wants {"cmd": "fx NAME"}')
        cmd = " ".join(cmd.split())
        if len(cmd) > 96 or not all(32 <= ord(c) < 127 for c in cmd):
            raise ApiError(400, "cmd must be printable ASCII, at most 96 chars")
        self._json(202, store.control(cmd))

    def _refuse_without_control(self, store: Store, line: str):
        """Refuse a line the board would drop on the floor.

        A board holding a /stream that has never sent X-Slots is running
        firmware older than the control channel: its line handler knows
        PING/NEW/BYE and logs everything else as `srv: stream? …`. Queueing
        for it answers "accepted" and does nothing, which is worse than a
        refusal that names the USB cable — and a restart verb is exactly
        where that silence would be read as a board that failed to come up.
        """
        with store.change:
            if store.slots is None and store.streams:
                raise ApiError(400, f"{store.panel.id} reports no slots, so it has "
                                    f"no control channel: its firmware takes only "
                                    f"NEW/BYE and would ignore `{line}`. Restart it "
                                    f"at the board (RESET, or microcontroller.reset() "
                                    f"from a USB REPL) and flash firmware that "
                                    f"self-updates")

    def _relay_restart(self, store: Store, line: str, wait_s: float) -> dict:
        """Queue a restart verb on the held stream and wait for the board.

        A restart is the one command that cannot be acknowledged: the board
        drops the stream in the middle of acting on it, and anything it said
        first would only prove it read the line. So the evidence is the
        return trip — a *fresh* X-Slots report, newer than the one we
        started with, which nothing but a booted board back on WiFi can
        send. Same refusals as a show: a line queued with nobody listening
        would restart the panel at an arbitrary later moment.
        """
        self._refuse_without_control(store, line)
        t0 = time.monotonic()
        with store.change:
            seq0 = store.slots_seq
            if store.streams == 0:
                raise ApiError(409, f"{store.panel.id} holds no /stream right now "
                                    f"(off, on USB, or reconnecting); nothing to "
                                    f"relay `{line}` to — a board that is not "
                                    f"talking has nothing to restart")
            store.ctl_queue.append(line)
            store.change.notify_all()

            def landed() -> bool:
                return store.slots_seq > seq0

            store.change.wait_for(landed, timeout=max(0.0, wait_s))
            ok = landed()
            evidence = {"waited_s": round(time.monotonic() - t0, 2),
                        "slots_reported_since": ok,
                        # Not `streams`: the board's reconnect parses its
                        # headers (and bumps the report) before the new hold
                        # is counted, so a landed restart can read 0 holds.
                        "slots_at": store.slots_at}
        return {"queued": [line], "landed": ok, "evidence": evidence}

    def _post_reboot(self, store: Store):
        """Restart the board's firmware from here.

        Body: {"hard": false} (the default) relays `reload` — the board
        calls supervisor.reload(), which re-runs code.py in place and leaves
        boot.py alone, so it is back in about two seconds. {"hard": true}
        relays `reboot` — microcontroller.reset(), the full power-on path:
        boot.py runs again (the only way to change what it set up) and the
        rollback counter gets its exercise. `wait` is how long to wait for
        the board to come back (default 30 s soft / 45 s hard, 0 = don't).
        200 with how long it took, 202 while it may still be booting.
        """
        # An empty POST is the ordinary case from a phone, and the default it
        # means — the soft reload — is the one that cannot cost a boot.py.
        length = self.headers.get("Content-Length", "0").strip()
        raw = self._read_body(MAX_JSON_BYTES) if length not in ("", "0") else b"{}"
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict):
            raise ApiError(400, 'body wants {"hard": true|false}')
        hard = body.get("hard", False)
        if not isinstance(hard, bool):
            raise ApiError(400, '"hard" must be true (microcontroller.reset: '
                                'boot.py runs again, ~6 s) or false '
                                '(supervisor.reload: code.py only, ~2 s)')
        wait = body.get("wait", REBOOT_HARD_WAIT_DEFAULT_S if hard
                        else REBOOT_WAIT_DEFAULT_S)
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) \
                or not 0 <= wait <= REBOOT_WAIT_MAX_S:
            raise ApiError(400, f"wait must be a number of seconds, "
                                f"0..{REBOOT_WAIT_MAX_S:g}")
        line = "reboot" if hard else "reload"
        result = {"panel": store.panel.id, "hard": hard, "command": line}
        result.update(self._relay_restart(store, line, float(wait)))
        # Read after the wait: a board that came back on new code reports the
        # ETag it is now running, which is the point of a reboot after an
        # update landed.
        result["firmware"] = store.firmware_status()
        if not result["landed"]:
            result["note"] = (
                f"{store.panel.id} has not reconnected within {wait:g} s; it may "
                f"still be booting ("
                f"{'boot.py runs again, then WiFi' if hard else 'code.py restarts'})"
                f" — poll GET /p/{store.panel.id}/status (streams, slots_at)")
        self._json(200 if result["landed"] else 202, result)

    def _post_firmware(self, store: Store):
        """Make the board run its self-update check now.

        Body: {"check": true}. The board asks GET /firmware/<panel>/code.py
        hourly by itself; this is for the minutes after a rebuild, when
        waiting out that hour to find out whether the new code.py works is
        the entire cost. When the board already reports this image's ETag
        nothing is relayed: the hourly poll is a conditional GET and cheap,
        but a check that can only answer 304 is a round trip to the board
        for no reason — and 200 saying "already on it" is the better answer.
        """
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict) or body.get("check") is not True:
            raise ApiError(400, 'body wants {"check": true}: the only thing this '
                                'route does is bring the board\'s hourly firmware '
                                'check forward to now')
        fw = store.firmware_status()
        result = {"panel": store.panel.id, "firmware": fw}
        if fw["available"] is None:
            raise ApiError(404, f"this image carries no firmware for "
                                f"{store.panel.id}; GET /firmware lists what it "
                                f"has, so the check would 404 on the board")
        if fw["current"]:
            result["relayed"] = False
            result["note"] = (f"{store.panel.id} already runs {fw['available']}, "
                              f"the code.py this image carries; nothing to fetch. "
                              f"POST /p/{store.panel.id}/reboot restarts it on the "
                              f"code it has")
            self._json(200, result)
            return
        self._refuse_without_control(store, "update")
        result.update(store.control("update"))
        result["relayed"] = True
        was = fw["running"] or "no firmware it can name (it has never self-updated)"
        result["note"] = (f"{store.panel.id} reports {was}, this image offers "
                          f"{fw['available']}; the board downloads, verifies the "
                          f"length and adler32, keeps the old file as /code.py.bak "
                          f"and reloads on its own — poll GET /p/{store.panel.id}"
                          f"/status (firmware)")
        self._json(202, result)

    def _fx(self):
        self._json(200, {"fx": self.fx})

    def _fx_item(self, leaf: str):
        """`/fx/<name>.py`: GET the source, PUT one (validated under the
        simulator, then written to the board's flash). `/fx/<name>`: GET the
        entry, DELETE it from both places.

        This is the only path in the server that writes to hardware, and it is
        deliberately narrow: one directory on the board, one file extension,
        a name that has to be an importable module, and nothing lands on flash
        that has not rendered 60 frames here first."""
        if leaf.endswith(".py"):
            name = leaf[:-3]
            if self.command == "GET":
                path = self.effects.path(name)
                if path is None:
                    raise ApiError(404, f"no effect {name!r}")
                self._respond(200, path.read_bytes(), "text/x-python; charset=utf-8")
            elif self.command == "PUT":
                with self._counting_refusals("fx", name):
                    info = self.effects.put(name, self._read_body(FX_MAX_BYTES))
                self._made("fx", name)
                # The push is itself the flash write: read back byte for byte.
                pid = next((p.id for p in PANELS if p.stream_host), "s3")
                self.provenance.flashed("fx", name, pid, info["bytes"])
                self.bakery.stores[pid].wear.record("fx", name, info["bytes"])
                self._json(200, info)
            else:
                raise ApiError(405, "effect sources take GET and PUT")
        else:
            if self.command == "GET":
                info = self.fx.get(leaf)
                if info is None:
                    raise ApiError(404, f"no effect {leaf!r}")
                self._json(200, {"name": leaf, **info})
            elif self.command == "DELETE":
                self.effects.delete(leaf)
                pid = next((p.id for p in PANELS if p.stream_host), "s3")
                self.bakery.stores[pid].wear.record("drop", f"fx/{leaf}", 0)
                self.provenance.forget("fx", leaf)
                self._json(200, {"name": leaf, "deleted": True})
            else:
                raise ApiError(405, "effect entries take GET and DELETE")

    def _fx_preview(self, name: str):
        if name not in self.fx:
            raise ApiError(404, f"no effect {name!r}; fx/ has "
                                f"{', '.join(self.fx) or 'none'}")
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        knobs = self.previewer.knobs_from_query(name, query)
        data = self.previewer.render(name, knobs)
        # The query string is the cache key on both ends; the UI changes it
        # whenever a slider moves, so a long max-age is safe.
        self._respond(200, data, "image/gif",
                      (("Cache-Control", "max-age=3600"),))

    def _post_knob(self, store: Store):
        """Change one knob on an on-board effect, or reset them all.

        Body: {"fx": "aurora", "knob": "PEAK", "value": 200} or
        {"fx": "aurora", "reset": true}. The value is coerced here with the
        same clamp/step/type rule the board applies (fxsim.knob_coerce), so
        the 202 reports what the panel will actually run, and /status's
        mirror can be updated without a round trip. An event knob is fired
        (`fire`), every time, and is not mirrored. 400 names the fault;
        409 as /ctl: no stream held."""
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict):
            raise ApiError(400, 'body wants {"fx": NAME, "knob": KEY, "value": V}')
        # Turning a knob is taking the panel by hand, same as choosing a show:
        # the slideshow stops rather than overwriting the adjustment seconds
        # later. Firing an event is not: it changes no setting, so a gesture
        # can be thrown in while a scene runs.
        fx_spec = self.fx.get(body.get("fx")) if isinstance(body.get("fx"), str) else None
        is_event = bool(fx_spec) and \
            fx_spec["knobs"].get(body.get("knob"), {}).get("type") == "event"
        runner = self.bakery.runners.get(store.panel.id)
        if runner is not None and not is_event:
            runner.cancel("a knob was turned")
        if "fx" not in body and ("stream" in body or "live" in body):
            # The running stream's knobs, in place: {"stream": "fx:aurora" | "live": "ticker",
            # "knob": K, "value": V}. 409 when that is not what is running.
            kind = "live" if "live" in body else "stream"
            name = body.get(kind)
            if not store.streamer.running(kind, str(name)):
                raise ApiError(409, f"{store.panel.id} is not streaming {kind} {name!r}")
            key = body.get("knob")
            if not isinstance(key, str):
                raise ApiError(400, 'body wants {"knob": KEY, "value": V}')
            value = store.streamer.set(key, body.get("value"))
            self._json(202, {"panel": store.panel.id, kind: name, "knob": key, "value": value,
                             "stream": store.streamer.status()})
            return
        name = body.get("fx")
        if name not in self.fx:
            raise ApiError(400, f"fx must be one of {', '.join(self.fx)}")
        if body.get("reset"):
            self._json(202, store.reset_knobs(name))
            return
        schema = self.fx[name]["knobs"]
        key = body.get("knob")
        if key not in schema:
            raise ApiError(400, f"{name} has no knob {key!r}; it has "
                                f"{', '.join(schema) or 'none'}")
        value = body.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ApiError(400, "value must be a number or text")
        try:
            value = fxsim.knob_coerce(schema[key], value)
        except ValueError as exc:
            raise ApiError(400, f"value: {exc}") from exc
        self._json(202, store.set_knob(name, key, value, event=is_event))

    def _shows_all(self):
        self._json(200, {"panels": {p.id: shows_for(self.bakery.stores[p.id], self.fx, self.catalog, self.scripts)
                                    for p in PANELS},
                         "presets": self.presets.list()})

    def _shows_one(self, store: Store):
        self._json(200, {"panel": store.panel.id, "shows": shows_for(store, self.fx, self.catalog, self.scripts),
                         "presets": self.presets.list()})

    def _show_wait(self, body: dict) -> float:
        """The `wait` every show-shaped verb takes, on the same terms: a show,
        a preset, and either half of power all wait for the same evidence."""
        wait = body.get("wait", SHOW_WAIT_DEFAULT_S)
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) \
                or not 0 <= wait <= SHOW_WAIT_MAX_S:
            raise ApiError(400, f"wait must be a number of seconds, 0..{SHOW_WAIT_MAX_S:g}")
        return float(wait)

    def _post_show(self, store: Store):
        """One verb for "put this on the panel": {"kind","name","knobs","wait"}
        or {"preset": NAME, "wait"}. See run_show for what 200 vs 202 mean."""
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict):
            raise ApiError(400, 'body wants {"kind": ..., "name": ...} or {"preset": ...}')
        wait = self._show_wait(body)
        if "preset" in body:
            spec = self.presets.get(str(body["preset"]))
            if spec.get("panel") not in (None, store.panel.id):
                raise ApiError(400, f"preset {body['preset']!r} is pinned to "
                                    f"{spec['panel']}, not {store.panel.id}")
            spec = validate_show_spec(spec, self.fx, self.catalog, self.scripts)  # re-check
        else:
            spec = validate_show_spec(body, self.fx, self.catalog, self.scripts)
        # HomeKit and this page's own "off" tile turn a panel off with a plain
        # black show rather than with POST /power, so what black replaces is
        # remembered here as well: both roads into the dark share one "on".
        # Read before the cancel below, while the scene is still running.
        target = resume_target(store) if spec["kind"] == "black" else None
        # A manual choice wins: a slideshow that takes the panel back forty
        # seconds later is the behaviour everyone hates in televisions.
        runner = self.bakery.runners.get(store.panel.id)
        if runner is not None:
            runner.cancel("a manual show")
        status, result = run_show(store, spec, wait, self.catalog, self.scripts, self.fx)
        if target is not None and status in (200, 202):
            store.save_power(target)
        if "preset" in body:
            result["preset"] = body["preset"]
        self._json(status, result)

    def _post_power(self, store: Store):
        """Off and back on: {"on": true|false, "wait": secs}.

        Off is the black slot — the same request, the same evidence, the same
        refusal when the board holds no stream — with one addition: the server
        writes down what it took away. On puts that back, so every client
        (this page, HomeKit, an agent) means the same thing by "on" and none
        of them has to carry the memory itself. A panel that is already on
        says so and sends nothing; a panel with nothing remembered comes back
        to the server's loop rather than to a guess."""
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict) or not isinstance(body.get("on"), bool):
            raise ApiError(400, 'body wants {"on": true} or {"on": false}')
        wait = self._show_wait(body)
        if body["on"]:
            self._json(*self.power_on(store, wait))
        else:
            self._json(*self.power_off(store, wait))

    # Power and named-scene starts are classmethods: the scheduler drives
    # them from its own thread, with no request to answer, and must mean
    # exactly what the page's Off and On and Play mean.

    @classmethod
    def named_scene(cls, store: Store, name: str) -> dict:
        """A saved scene validated for this board, nested scenes expanded, or
        the 400/404 that says why it cannot start here."""
        scene = validate_scene(cls.scenes.get(name), cls.fx, cls.catalog, cls.scripts,
                               store.panel, ctl_ok=can_be_told(store),
                               lookup=cls.scenes.get, name=name)
        cls.refuse_unplayable(store, scene, name)
        return scene

    @classmethod
    def power_off(cls, store: Store, wait: float) -> tuple[int, dict]:
        target = resume_target(store)
        spec = validate_show_spec({"kind": "black"}, cls.fx, cls.catalog, cls.scripts)
        runner = cls.bakery.runners.get(store.panel.id)
        if runner is not None:
            runner.cancel("the panel was turned off")
        status, result = run_show(store, spec, wait, cls.catalog, cls.scripts, cls.fx)
        # Only a black that landed (or at least went out) replaces the memory:
        # a refused off must leave the last real one alone, and a panel that
        # was already black has nothing worth remembering.
        if target is not None and status in (200, 202):
            store.save_power(target)
        result["power"] = store.power_status()
        return status, result

    @classmethod
    def power_on(cls, store: Store, wait: float) -> tuple[int, dict]:
        now = store.now()
        if now is not None and now["kind"] != "black":
            # Already on. Turning it "on" again would restart whatever is
            # running, which is the opposite of what the word promises.
            return 200, {"panel": store.panel.id, "landed": True,
                         "already": True, "power": store.power_status()}
        target = store.power_resume
        fallback = None
        if target is None:
            fallback = "nothing was saved for this panel"
        elif "random" in target:
            try:
                scene = random_scene(store.panel, random_config(target["random"]),
                                     cls.fx, cls.catalog, cls.scripts)
            except ApiError as exc:
                if exc.status != 400:
                    raise
                fallback = f"random mode cannot run now: {exc.message}"
            else:
                cls.bakery.runners[store.panel.id].start(RANDOM_SCENE_NAME, scene)
                return 200, {"panel": store.panel.id, "started": True,
                             "resumed": {"random": scene["random"]}, "fallback": None,
                             "scene": cls.bakery.runners[store.panel.id].status(),
                             "power": store.power_status()}
        elif "scene" in target:
            name = str(target["scene"])
            try:
                scene = cls.named_scene(store, name)
            except ApiError as exc:
                if exc.status not in (400, 404):
                    raise
                fallback = f"scene {name!r} cannot run now: {exc.message}"
            else:
                # Same refusal as every other road onto the panel: a scene
                # started with no board on the line would only pile errors
                # into scene.last_error while the page claimed it was on.
                with store.change:
                    if store.streams == 0:
                        raise ApiError(409, f"{store.panel.id} holds no /stream right now "
                                            f"(off, on USB, or reconnecting); nothing to "
                                            f"relay the scene to")
                cls.bakery.runners[store.panel.id].start(name, scene)
                # Started, not proven: the runner's first step lands on its
                # own thread, and its evidence (or last_error) is in
                # status.scene — so no `landed` claim here.
                return 200, {"panel": store.panel.id, "started": True,
                             "resumed": {"scene": name}, "fallback": None,
                             "scene": cls.bakery.runners[store.panel.id].status(),
                             "power": store.power_status()}
        else:
            try:
                spec = validate_show_spec(target, cls.fx, cls.catalog, cls.scripts)
                status, result = run_show(store, spec, wait, cls.catalog,
                                          cls.scripts, cls.fx)
            except ApiError as exc:
                # A 400 is the board or the library saying the saved thing is
                # no longer there (an effect dropped from flash, a script
                # deleted). That is a reason to come back to something, not a
                # reason to stay dark. Anything else — no stream held, a
                # script that threw — is the caller's to see.
                if exc.status != 400:
                    raise
                fallback = f"{target['kind']} {target['name']!r} cannot run "\
                           f"now: {exc.message}"
            else:
                result.update({"resumed": target, "fallback": None,
                               "power": store.power_status()})
                return status, result
        spec = validate_show_spec({"kind": "server"}, cls.fx, cls.catalog, cls.scripts)
        status, result = run_show(store, spec, wait, cls.catalog, cls.scripts, cls.fx)
        result.update({"resumed": spec, "fallback": fallback,
                       "power": store.power_status()})
        return status, result

    def _slot_view(self, store: Store) -> dict:
        """What this panel's carousel is meant to be holding, and what the
        board says it actually holds. A slot it has not pulled yet is
        `on_board: false` — pending, rather than invented. A file the board
        holds that this server never put there is `unmanaged`: it is eating
        the flash the budget is computed from, so it is named rather than
        hidden, and DELETE can drop it. Shared with the examples, which quote
        the real budget rather than describing one.

        Each slot also says whether it is `playing` (the board's report) and
        when this board `last_played` its content (the show history, so a
        native or streamed showing of the same piece counts too; null when it
        never has, or the history predates it). That is what a full board's
        "replace which one?" offers first: the least recently played."""
        rows = store.gifs.list()
        used = sum(row["bytes"] for row in rows.values())
        budget, _ = store.slot_budget()
        board = [s for s in (store.slots or ()) if s["kind"] == "gif"]
        on_board = {s["name"] for s in board}
        playing = {s["name"] for s in board if s["current"]}
        now = _now_iso()

        def last_played(row: dict) -> str | None:
            src = row.get("source") or {}
            rec = self.provenance.get(src.get("kind") or "", src.get("name") or "") or {}
            p = ((rec.get("shown") or {}).get("panels") or {}).get(store.panel.id)
            if not p:
                return None
            return now if p.get("until") is None else p["until"]

        payload = {
            "panel": store.panel.id,
            "max_files": SLOT_MAX_FILES,
            "free_bytes": max(0, budget - used),
            "used_bytes": used,
            "slots": [{"name": name, **row, "on_board": name in on_board,
                       "playing": name in playing, "last_played": last_played(row)}
                      for name, row in rows.items()],
            "unmanaged": [{"name": s["name"], "index": s["index"],
                           "current": s["current"]}
                          for s in board if s["name"] not in rows],
        }
        if store.slot_error:
            # The board's own last word on a pull or a drop. Here as well as in
            # the POST's evidence, because the install that failed may have been
            # someone else's and a pending slot otherwise explains nothing.
            payload["board_said"] = store.slot_error
        return payload

    def _gifs(self, store: Store):
        self._json(200, self._slot_view(store))

    def _health(self, store: Store):
        """GET /p/<panel>/health: how full the board's flash is and how worn.

        Two separate numbers on purpose. Full is about the next install
        fitting; worn is about the chip, and nothing a delete does gives
        erase cycles back."""
        view = self._slot_view(store)
        used, free = view["used_bytes"], view["free_bytes"]
        self._json(200, {
            "panel": store.panel.id,
            "wear": store.wear.report(),
            "storage": {"slot_bytes": used, "free_bytes": free,
                        "full": round(used / (used + free), 4) if used + free else None,
                        "slots": len(view["slots"]), "max_files": SLOT_MAX_FILES,
                        "unmanaged": len(view["unmanaged"]),
                        "device": store.device}})

    def _examples_one(self, store: Store):
        """GET /p/<panel>/examples: how to ask this panel for things.

        Exists because "what can I say?" is a question about live state. A
        fixed cheat sheet names effects a board may not carry and gifs that
        were replaced last week; this names what is there right now.
        """
        shows = shows_for(store, self.fx, self.catalog, self.scripts)
        self._json(200, {
            "panel": store.panel.id,
            "label": store.panel.label,
            "geometry": store.panel.geo.name,
            "sections": examples_for(store, shows, self.scenes.list(),
                                     self.presets.list(), self._slot_view(store),
                                     sorted(self.scripts.items), sorted(self.fx)),
        })

    def _examples_all(self):
        """Both panels, because almost every real request names one of them
        and the two differ in what they can be asked for at all."""
        self._json(200, {"panels": {
            p.id: {
                "label": p.label,
                "geometry": p.geo.name,
                "sections": examples_for(
                    self.bakery.stores[p.id],
                    shows_for(self.bakery.stores[p.id], self.fx, self.catalog,
                              self.scripts),
                    self.scenes.list(), self.presets.list(),
                    self._slot_view(self.bakery.stores[p.id]),
                    sorted(self.scripts.items), sorted(self.fx)),
            } for p in PANELS}})

    def _relay_slot(self, store: Store, line: str, settled, wait_s: float,
                    stored: str = "") -> dict:
        """Queue one slot command on the held stream and wait for the board's
        own report to agree with it.

        Same channel and same refusals as a show: a line queued with nobody
        listening would fire at an arbitrary later moment. The evidence is a
        *fresh* X-Slots report — one newer than the one we started with —
        whose gif names satisfy `settled`.
        """
        t0 = time.monotonic()
        with store.change:
            seq0 = store.slots_seq
            err0 = store.slot_error  # anything already here is somebody else's
            if store.slots is None and store.streams:
                raise ApiError(400, f"{store.panel.id} reports no slots, so it has no "
                                    f"control channel: its firmware takes only "
                                    f"NEW/BYE and would ignore `{line}`{stored}")
            if store.streams == 0:
                raise ApiError(409, f"{store.panel.id} holds no /stream right now "
                                    f"(off, on USB, or reconnecting); nothing to "
                                    f"relay `{line}` to{stored}")
            store.ctl_queue.append(line)
            store.change.notify_all()

            def gif_names() -> set:
                return {s["name"] for s in store.slots or () if s["kind"] == "gif"}

            def landed() -> bool:
                return store.slots_seq > seq0 and settled(gif_names())

            def done() -> bool:
                # A board that reported a failure has answered: waiting out the
                # rest of the window cannot change the result, and the reason is
                # worth more than the seconds. Identity, not equality: the same
                # failure twice is two reports, and a stale one from an earlier
                # command must not end this wait.
                return landed() or (store.slot_error is not None
                                    and store.slot_error is not err0
                                    and store.slots_seq > seq0)

            store.change.wait_for(done, timeout=max(0.0, wait_s))
            ok = landed()
            evidence = {"waited_s": round(time.monotonic() - t0, 2),
                        "slots_reported_since": store.slots_seq > seq0,
                        "on_board": sorted(gif_names())}
            if not ok and store.slot_error is not None and store.slot_error is not err0:
                evidence["board_said"] = store.slot_error["error"]
        return {"queued": [line], "landed": ok, "evidence": evidence}

    def _post_gifs(self, store: Store):
        """Install one GIF into a flash slot and tell the board to come and
        get it.

        Body is a slot name plus exactly one source: `{"catalog": ID}` for a
        stored piece already at this panel's geometry, `{"live": ID}`,
        `{"pattern": NAME}` or `{"fx": NAME}` for a loop baked here and now
        (an effect also takes `fit` and `warmup`). Deliberately no raw
        upload: a slot is something the library can reproduce, so the
        source row records what a rebake needs.
        200 landed / 202 queued, the evidence rule of /show.

        `"dry_run": true` answers what the install would cost instead —
        bytes, whether it fits, room and slots after, the wear it adds — and
        writes nothing anywhere. A bake is rendered for the answer (the bytes
        are the only honest size) and kept, so the install that follows
        sends exactly what was quoted without rendering it twice.
        """
        self._needs_slots(store)
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict):
            raise ApiError(400, 'body wants {"name": ..., '
                                '"catalog"|"live"|"pattern"|"fx": ...}')
        unknown = set(body) - {"name", "catalog", "live", "pattern", "fx", "seconds",
                               "fps", "colors", "knobs", "fit", "warmup", "wait",
                               "dry_run"}
        if unknown:
            raise ApiError(400, f"unknown field(s): {', '.join(sorted(unknown))}")
        wait = body.get("wait", SLOT_WAIT_DEFAULT_S)
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) \
                or not 0 <= wait <= SLOT_WAIT_MAX_S:
            raise ApiError(400, f"wait must be a number of seconds, "
                                f"0..{SLOT_WAIT_MAX_S:g}")
        if not isinstance(body.get("dry_run", False), bool):
            raise ApiError(400, "dry_run is true or false")
        name, source, data = self._slot_source(store, body)
        cap, bound = store.cap()
        if body.get("dry_run"):
            self._json(200, self._install_quote(store, name, source, data, cap, bound))
            return
        if len(data) > cap:
            raise ApiError(413, f"{name}.gif is {len(data)} bytes, over {cap} — the "
                                f"limit is {bound}; retry with fewer colors, a lower "
                                f"fps, or fewer seconds")
        gif_seconds, frames = validate_gif(data, store.panel, cap)
        budget, bound = store.slot_budget()
        row = store.gifs.put(name, data, source, budget, bound)
        result = {"panel": store.panel.id, "name": name, "source": row["source"],
                  "bytes": row["bytes"], "etag": row["etag"], "at": row["at"],
                  "seconds": gif_seconds, "frames": frames}
        store.expect_pull(name, row)
        try:
            result.update(self._relay_slot(
                store, f"pull {name}", lambda names: name in names, float(wait),
                stored=f" — {name}.gif is stored here, so POST again once it is back"))
        except ApiError:
            store.pending_pulls.pop(name, None)   # nothing was told to pull it
            raise
        if not result["landed"]:
            result["note"] = (f"no X-Slots report naming {name} within {wait:g} s; "
                              f"the board may still be downloading — poll "
                              f"GET /p/{store.panel.id}/gifs (on_board)")
        self._json(200 if result["landed"] else 202, result)

    # Renders a dry run made, so the install it quoted sends those bytes. A
    # handful is plenty: a quote is followed by its install within minutes or
    # not at all, and each entry is at most one panel cap.
    _slot_renders: "dict[str, bytes]" = {}
    _slot_renders_lock = threading.Lock()
    SLOT_RENDERS_KEPT = 6

    def _slot_source(self, store: Store, body: dict) -> tuple[str, dict, bytes]:
        """Validate an install body down to (slot name, source row, bytes)."""
        name = body.get("name")
        if not isinstance(name, str) or not SLOT_NAME.fullmatch(name):
            raise ApiError(400, "name must match ^[a-z0-9][a-z0-9-]{0,23}$: it is "
                                "the filename the board keeps on its flash")
        sources = [k for k in ("catalog", "live", "pattern", "fx") if k in body]
        if len(sources) != 1:
            raise ApiError(400, f"body wants exactly one source — catalog, live, "
                                f"pattern or fx (got {', '.join(sources) or 'none'})")
        kind = sources[0]
        ref = body[kind]
        if not isinstance(ref, str) or not ref:
            raise ApiError(400, f"{kind} must name one")
        # The count limit is checked before anything is rendered for a name
        # that cannot be stored; GifSlots.put re-checks it under its lock. A
        # dry run reports a full board instead of refusing: offering what to
        # replace is the point of asking.
        if not body.get("dry_run"):
            store.gifs.room(name)
        source = {"kind": kind, "name": ref}
        if kind == "catalog":
            for field in ("seconds", "fps", "colors", "knobs", "fit", "warmup"):
                if field in body:
                    raise ApiError(400, f"{field} is for live, pattern and fx bakes; "
                                        f"a catalog slot is the stored asset verbatim")
            path = self.catalog.asset(ref, store.panel.id)
            if path is None:
                if self.catalog.get(ref) is None:
                    raise ApiError(400, f"no catalog entry {ref!r}; GET /catalog "
                                        f"lists them")
                raise ApiError(400, f"catalog entry {ref!r} has no "
                                    f"{store.panel.geometry} asset for {store.panel.id}")
            return name, source, path.read_bytes()
        for field in ("fit", "warmup"):
            if field in body and kind != "fx":
                raise ApiError(400, f"{field} is for fx bakes: how an effect's "
                                    f"square frame meets this panel, and how long "
                                    f"it runs first")
        knobs = body.get("knobs") or {}
        if not isinstance(knobs, dict):
            raise ApiError(400, "knobs must be an object")
        knobs = self._slot_knobs(kind, ref, knobs)
        seconds = slot_number(body, "seconds", SLOT_SECONDS, integer=False)
        fps = slot_number(body, "fps", SLOT_FPS, integer=True)
        colors = slot_number(body, "colors", SLOT_COLORS, integer=True)
        fit, warmup = SLOT_FIT_DEFAULT, 0.0
        if kind == "fx":
            fit = body.get("fit", SLOT_FIT_DEFAULT)
            if fit not in SLOT_FITS:
                raise ApiError(400, f"fit must be one of {', '.join(SLOT_FITS)}: "
                                    f"squash keeps the whole square at 2:1, crop "
                                    f"keeps its middle rows")
            if "warmup" in body:
                warmup = slot_number(body, "warmup", (0.0, fxsim.WARMUP_MAX_S),
                                     integer=False)
            else:
                own = self.fx[ref].get("warmup_s")
                warmup = SLOT_WARMUP_DEFAULT_S if own is None else own
            source.update(knobs=knobs, fit=fit, warmup_s=warmup,
                          seconds=seconds, fps=fps, colors=colors)
        key = json.dumps([store.panel.id, kind, ref, seconds, fps, colors, knobs,
                          fit, warmup], sort_keys=True)
        with self._slot_renders_lock:
            data = self._slot_renders.get(key)
        if data is None:
            data = bake_slot_gif(kind, ref, store.panel, self.scripts,
                                 self.bakery.bake_lock, self.bakery.dir, seconds,
                                 fps, colors, knobs, fit=fit, warmup=warmup)
        with self._slot_renders_lock:
            renders = type(self)._slot_renders
            if body.get("dry_run"):
                renders[key] = data
                while len(renders) > self.SLOT_RENDERS_KEPT:
                    del renders[next(iter(renders))]
            else:
                renders.pop(key, None)
        return name, source, data

    def _install_quote(self, store: Store, name: str, source: dict, data: bytes,
                       cap: int, bound: str) -> dict:
        """What installing these bytes as `name` would cost, refusals included
        as answers: a full board is a question about what to replace."""
        rows = store.gifs.list()
        budget, budget_bound = store.slot_budget()
        used = sum(int(r.get("bytes", 0)) for r in rows.values())
        replaces = rows.get(name)
        others = used - (int(replaces["bytes"]) if replaces else 0)
        nbytes = len(data)
        count_after = len(rows) + (0 if replaces else 1)
        refusals = []
        if nbytes > cap:
            refusals.append(f"{name}.gif is {nbytes} bytes, over {cap} — the limit "
                            f"is {bound}")
        if count_after > SLOT_MAX_FILES:
            refusals.append(f"{store.panel.id} already holds {SLOT_MAX_FILES} gif "
                            f"slots; replace one")
        if others + nbytes > budget:
            refusals.append(f"{nbytes} bytes beside the other slots' {others} is "
                            f"{others + nbytes}, over the {budget} left for slots "
                            f"({budget_bound}); replace one or more")
        wear = store.wear.summary()
        erases = WEAR_ERASES["slot"]
        after = wear["erases"] + erases
        return {"dry_run": True, "panel": store.panel.id, "name": name,
                "source": source, "bytes": nbytes,
                "replaces": ({"name": name, "bytes": replaces["bytes"],
                              "source": replaces.get("source")} if replaces else None),
                "fits": not refusals, "refusals": refusals,
                "free_before": max(0, budget - used),
                "free_after": budget - others - nbytes,
                "slots_after": count_after, "max_files": SLOT_MAX_FILES,
                "wear": {"erases": erases, "erases_after": after,
                         "used_after": round(after / FLASH_ENDURANCE_CYCLES, 6),
                         "endurance": FLASH_ENDURANCE_CYCLES}}

    def _slot_knobs(self, kind: str, ref: str, knobs: dict) -> dict:
        """Coerce a bake's parameters: a live script's or an effect's own
        KNOBS, or the two a test pattern has. Unknown keys are a 400, never a
        silent default."""
        if kind == "fx":
            info = self.fx.get(ref)
            if info is None:
                raise ApiError(400, f"no effect {ref!r}; GET /fx lists them")
            out = {}
            for key, value in knobs.items():
                if key not in info["knobs"]:
                    raise ApiError(400, f"fx {ref} has no knob {key!r}; it has "
                                        f"{', '.join(info['knobs']) or 'none'}")
                try:
                    out[key] = fxsim.knob_coerce(info["knobs"][key], value)
                except (TypeError, ValueError) as exc:
                    raise ApiError(400, f"{key}: {exc}") from exc
            return out
        if kind == "live":
            info = self.scripts.get(ref)
            if info is None:
                raise ApiError(400, f"no live script {ref!r}; GET /live lists them")
            out = {}
            for key, value in knobs.items():
                if key not in info["knobs"]:
                    raise ApiError(400, f"live {ref} has no knob {key!r}; it has "
                                        f"{', '.join(info['knobs']) or 'none'}")
                try:
                    out[key] = live.coerce(info["knobs"][key], value)
                except ValueError as exc:
                    raise ApiError(400, f"{key}: {exc}") from exc
            return out
        if ref not in PATTERNS:
            raise ApiError(400, f"pattern must be one of {', '.join(PATTERNS)}")
        extra = set(knobs) - {"text", "bg"}
        if extra:
            raise ApiError(400, f"pattern {ref} has no knob(s) "
                                f"{', '.join(sorted(extra))}; it has text, bg")
        text = knobs.get("text", "")
        if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
            raise ApiError(400, f"text must be a string of at most "
                                f"{MAX_TEXT_CHARS} characters")
        bg = knobs.get("bg", "plasma")
        if bg not in BACKGROUNDS:
            raise ApiError(400, f"bg must be one of {', '.join(BACKGROUNDS)}")
        if ref == "text" and not text.strip():
            raise ApiError(400, "pattern text requires a non-empty knobs.text")
        return {"text": text.strip(), "bg": bg}

    def _needs_slots(self, store: Store):
        """Refuse a flash write to a board whose firmware cannot take one.

        Only a board whose firmware understands `pull`/`drop` qualifies.
        Without this the server would render the bake, store it, relay a line
        the board ignores and answer 202 forever — the exact "queued, probably
        fine" non-answer this API is built to avoid.
        """
        if not store.panel.takes_slots:
            raise ApiError(400, f"{store.panel.id} cannot take flash slots over "
                                f"WiFi: its firmware has no pull/drop. Flash "
                                f"slots are "
                                f"{', '.join(p.id for p in PANELS if p.takes_slots)}")

    def _gif_slot(self, store: Store, leaf: str):
        """`GET /p/<panel>/gifs/<name>.gif` is the data plane: the bytes the
        board downloads when it is told to pull one, with the manifest's
        ETag so a re-pull is a 304. `DELETE /p/<panel>/gifs/<name>` tells the
        board to drop it, waits for its report to agree, then forgets it."""
        if self.command == "GET":
            if not leaf.endswith(".gif"):
                raise ApiError(404, f"slot files are "
                                    f"/p/{store.panel.id}/gifs/<name>.gif")
            name = leaf[:-4]
            row = self._slot_row(store, name)
            self._note_flash_header(store)
            headers = (("ETag", row["etag"]), ("Cache-Control", "no-cache"))
            if etag_matches(self.headers.get("If-None-Match"), row["etag"]):
                self._respond(304, b"", "image/gif", headers)
                return
            try:
                data = store.gifs.file(name).read_bytes()
            except OSError as exc:
                raise ApiError(404, f"{name} is in {store.panel.id}'s manifest but "
                                    f"its file is gone") from exc
            self._respond(200, data, "image/gif", headers)
            return
        if self.command != "DELETE":
            raise ApiError(405, "gif slots take GET and DELETE")
        self._needs_slots(store)
        name = leaf
        # A name the manifest does not know may still be on the flash: a file
        # a USB copy left behind, or one this server has since forgotten. It
        # is the owner's to delete too — the drop is relayed exactly the same
        # way, there is just no manifest row to forget afterwards.
        managed = store.gifs.get(name) is not None
        if not managed:
            board = {s["name"] for s in (store.slots or ())
                     if s["kind"] == "gif"}
            if name not in board:
                raise ApiError(404, f"{store.panel.id} has no gif slot {name!r}, "
                                    f"and its last report holds no unmanaged "
                                    f"file by that name; "
                                    f"GET /p/{store.panel.id}/gifs lists both")
        raw = self._query().get("wait")
        try:
            wait = SLOT_WAIT_DEFAULT_S if raw is None else float(raw)
        except ValueError as exc:
            raise ApiError(400, "wait must be a number of seconds") from exc
        if not 0 <= wait <= SLOT_WAIT_MAX_S:
            raise ApiError(400, f"wait must be 0..{SLOT_WAIT_MAX_S:g} seconds")
        result = {"panel": store.panel.id, "name": name, "deleted": True,
                  "managed": managed}
        result.update(self._relay_slot(store, f"drop {name}",
                                       lambda names: name not in names, wait))
        if managed:
            # The server forgets it either way: it is the record of what it has
            # offered, and a board that missed the line drops the file on the
            # next one rather than holding a slot nothing can replace.
            result["bytes"] = store.gifs.drop(name)["bytes"]
        if result["landed"]:
            store.wear.record("drop", name, 0)
        else:
            result["note"] = (f"no X-Slots report without {name} within {wait:g} s; "
                              + ("it is gone from the server either way — poll "
                                 if managed else "poll ")
                              + f"GET /p/{store.panel.id}/gifs (on_board)")
        self._json(200 if result["landed"] else 202, result)

    def _slot_row(self, store: Store, name: str) -> dict:
        row = store.gifs.get(name)
        if row is None:
            raise ApiError(404, f"{store.panel.id} has no gif slot {name!r}; "
                                f"GET /p/{store.panel.id}/gifs lists them")
        return row

    def _catalog(self):
        self._json(200, {"items": self.catalog.public(),
                         "panels": {p.id: {"geometry": p.geometry} for p in PANELS}})

    def _query(self) -> dict:
        return dict(parse_qsl(self.path.split("?", 1)[1] if "?" in self.path else ""))

    def _send_gif(self, data: bytes, cache: str = "max-age=3600"):
        etag = _etag(data)
        headers = (("ETag", etag), ("Cache-Control", cache))
        if etag_matches(self.headers.get("If-None-Match"), etag):
            self._respond(304, b"", "image/gif", headers)
            return
        self._respond(200, data, "image/gif", headers)

    def _catalog_item(self, leaf: str):
        """/catalog/<id>.gif (GET the panel's asset via ?panel=, PUT a new
        one), /catalog/<id>.py (GET/PUT the generator source), /catalog/<id>
        (GET the entry, PUT its metadata, DELETE it). Uploads land in the
        writable root on the PVC; this is how a visual hermes just rendered
        becomes part of the library everyone picks from."""
        if leaf.endswith(".gif"):
            item_id = leaf[:-4]
            if self.command == "GET":
                panel = resolve_panel(self._query().get("panel", LEGACY_PANEL))
                path = self.catalog.asset(item_id, panel.id)
                if path is None:
                    if self.catalog.get(item_id) is None:
                        raise ApiError(404, f"no catalog entry {item_id!r}")
                    raise ApiError(404, f"{item_id!r} has no asset for {panel.id}")
                self._send_gif(path.read_bytes())
            elif self.command == "PUT":
                with self._counting_refusals("catalog", item_id):
                    data = self._read_body(max(p.cap for p in PANELS))
                    item = self.catalog.put_gif(item_id, data)
                self._made("catalog", item_id)
                self._json(200, {"id": item_id,
                                 "item": {k: v for k, v in item.items() if not k.startswith("_")}})
            else:
                raise ApiError(405, "catalog assets take GET and PUT")
        elif leaf.endswith(".py"):
            item_id = leaf[:-3]
            if self.command == "GET":
                path = self.catalog.source(item_id)
                if path is None:
                    raise ApiError(404, f"no source for {item_id!r}")
                self._respond(200, path.read_bytes(), "text/x-python; charset=utf-8")
            elif self.command == "PUT":
                self.catalog.put_source(item_id, self._read_body(256 * 1024))
                # A source can arrive before its piece exists. Recording it
                # then would leave a history nothing can delete, and on a
                # seed id it would read as the seed's own creation.
                it = self.catalog.get(item_id)
                if it is not None and it["origin"] == "user":
                    self._made("catalog", item_id)
                self._json(200, {"id": item_id, "source": True})
            else:
                raise ApiError(405, "catalog sources take GET and PUT")
        else:
            item_id = leaf
            if self.command == "GET":
                item = self.catalog.get(item_id)
                if item is None:
                    raise ApiError(404, f"no catalog entry {item_id!r}")
                self._json(200, {k: v for k, v in item.items() if not k.startswith("_")})
            elif self.command == "PUT":
                try:
                    meta = json.loads(self._read_body(MAX_JSON_BYTES))
                except ValueError as exc:
                    raise ApiError(400, "body is not JSON") from exc
                item = self.catalog.put_meta(item_id, meta)
                self._made("catalog", item_id)
                self._json(200, {k: v for k, v in item.items() if not k.startswith("_")})
            elif self.command == "DELETE":
                self.catalog.delete(item_id)
                self.provenance.forget("catalog", item_id)
                self._json(200, {"id": item_id, "deleted": True})
            else:
                raise ApiError(405, "catalog entries take GET, PUT, DELETE")

    def _pattern_preview(self, name: str):
        """GET /pattern/<name>/preview.gif?panel=<panel>: a 2 s bake."""
        if name not in PATTERNS:
            raise ApiError(404, f"no pattern {name!r}; have {', '.join(PATTERNS)}")
        panel = resolve_panel(self._query().get("panel", LEGACY_PANEL))
        self._send_gif(self.previewer.render_pattern(name, panel, self.bakery.bake_lock,
                                                     self.bakery.dir))

    def _now_gif(self, store: Store):
        """What the panel is showing right now, as a GIF the UI can put in
        front of the user: the simulator for an effect (with the board's
        live knob values), the board's own playlist file for a gif slot, the
        served loop for `server`, a black frame for `black`. 404 when the
        server knows nothing yet (never baked, never reported)."""
        now = store.now()
        if now is None:
            raise ApiError(404, f"nothing known about what {store.panel.id} shows: "
                                f"never baked and no slot report")
        kind, name = now["kind"], now["name"]
        hdr = (("X-Now", f"{kind} {name}"),)
        if kind == "server":
            snap = store.snapshot
            if snap is None:
                raise ApiError(404, f"{store.panel.id} is on its server slot but "
                                    f"nothing is baked yet")
            data = snap.data
        elif kind == "fx":
            if name not in self.fx:
                raise ApiError(404, f"{store.panel.id} runs effect {name!r}, which "
                                    f"fx/ here does not have; no preview")
            data = self.previewer.render(name, store.knobs.get(name, {}))
        elif kind == "stream" and name.startswith("fx:"):
            data = self.previewer.render(name[3:], {k: v for k, v in (now.get("knobs") or {}).items()
                                                    if k not in STREAM_BASE_KNOBS})
        elif kind == "stream" and name.startswith("gif:"):
            path = self.catalog.asset(name[4:], store.panel.id)
            if path is None:
                raise ApiError(404, f"no {store.panel.id} asset for catalog {name[4:]!r}")
            data = path.read_bytes()
        elif kind == "stream":
            if name not in PATTERNS:
                raise ApiError(404, f"no preview for stream {name!r}")
            data = self.previewer.render_pattern(name, store.panel, self.bakery.bake_lock,
                                                 self.bakery.dir)
        elif kind == "live":
            data = self.previewer.render_live(self.scripts.path(name), store.panel.geo,
                                              {k: v for k, v in (now.get("knobs") or {}).items()
                                               if k not in STREAM_BASE_KNOBS})
        elif kind == "gif":
            # Two places a gif the board plays can come from, and the slots
            # come first: anything installed through POST /p/<panel>/gifs is
            # stored here under the name the board reports, while the catalog
            # only knows the stock playlist. Looking in the catalog alone made
            # every installed slot a 404 — a blank panel card on the page for
            # a picture the server itself rendered and still holds.
            path = None
            if name in store.gifs.list():
                candidate = store.gifs.file(name)
                if candidate.exists():
                    path = candidate
            if path is None:
                path = self.catalog.flash_gif(name, store.panel.id)
            if path is None:
                raise ApiError(404, f"{store.panel.id} plays its own gif {name!r}, "
                                    f"which is neither one of its slots here nor "
                                    f"in the catalog — it was loaded over USB, so "
                                    f"the server has no copy to show")
            data = path.read_bytes()
        else:  # black
            data = black_gif(store.panel.width, store.panel.height)
        etag = _etag(data)
        headers = hdr + (("ETag", etag), ("Cache-Control", "no-cache"))
        if etag_matches(self.headers.get("If-None-Match"), etag):
            self._respond(304, b"", "image/gif", headers)
            return
        self._respond(200, data, "image/gif", headers)

    def _icon(self):
        try:
            size = int(self._query().get("size", "64"))
        except ValueError:
            raise ApiError(400, "size must be an integer")
        if not 16 <= size <= 512:
            raise ApiError(400, "size 16..512")
        self._respond(200, icon_png(size), "image/png",
                      (("Cache-Control", "max-age=86400"),))


    # The authoring contracts, served from the image so anything in the
    # cluster can read them: the repo is private and on a laptop, and an
    # agent that cannot read the rules writes something that cannot run.
    DOCS = {
        "live": (live.SEED_LIVE_DIR / "README.md",
                 "writing a live script: what the server runs and streams (your path)"),
        "fx": (Path(__file__).resolve().parent.parent / "fx" / "README.md",
               "writing an on-board effect: the board's own contract and budget"),
    }

    def _docs_index(self):
        self._json(200, {"docs": [{"name": n, "about": about,
                                   "url": f"/docs/{n}", "bytes": p.stat().st_size}
                                  for n, (p, about) in self.DOCS.items() if p.exists()]})

    def _docs(self, name: str):
        entry = self.DOCS.get(name)
        if entry is None or not entry[0].exists():
            raise ApiError(404, f"no doc {name!r}; GET /docs lists them")
        self._respond(200, entry[0].read_bytes(), "text/markdown; charset=utf-8",
                      (("Cache-Control", "max-age=300"),))

    def _firmware(self, panel_name: str):
        """GET /firmware/<panel>/code.py: the board updating itself.

        The M4 cannot be written to over WiFi, so the move is a pull: it asks
        with the ETag it installed last time and gets a 304 nearly always.
        Cache-Control: no-cache means revalidate — a proxy must not answer
        from its own copy, or a rebuilt image would never reach the board.
        """
        panel = resolve_panel(panel_name)
        data, etag, adler = firmware_file(panel)
        headers = (("ETag", etag),
                   ("X-Firmware-Adler32", str(adler)),
                   ("X-Firmware-Bytes", str(len(data))),
                   ("Cache-Control", "no-cache"))
        if etag_matches(self.headers.get("If-None-Match"), etag):
            self._respond(304, b"", "text/x-python", headers)
            return
        self._respond(200, data, "text/x-python", headers)

    def _firmware_list(self):
        """What this image can hand a board, with the digests it would send,
        so a human can tell which build is on the wall without a board."""
        out = []
        for panel in PANELS:
            try:
                data, etag, adler = firmware_file(panel)
            except ApiError:
                continue
            entry = {"panel": panel.id, "file": "code.py", "bytes": len(data),
                     "etag": etag, "adler32": adler}
            mpy = _firmware_paths(panel)[1]
            if mpy is not None:
                entry["mpy"] = mpy.name
                entry["mpy_bytes"] = mpy.stat().st_size
            out.append(entry)
        self._json(200, {"firmware": out})

    def _live_list(self):
        self._json(200, {"scripts": self.scripts.public()})

    def _live_item(self, leaf: str):
        """/live/<id>.py (GET the source, PUT a script — validated by running
        it once, 422 with the traceback when it does not render) and
        /live/<id> (GET the entry, DELETE it)."""
        if leaf.endswith(".py"):
            item_id = leaf[:-3]
            if self.command == "GET":
                path = self.scripts.path(item_id)
                if path is None:
                    raise ApiError(404, f"no live script {item_id!r}")
                self._respond(200, path.read_bytes(), "text/x-python; charset=utf-8")
            elif self.command == "PUT":
                with self._counting_refusals("live", item_id):
                    info = self.scripts.put(item_id, self._read_body(live.SCRIPT_MAX_BYTES))
                self._made("live", item_id)
                self._json(200, info)
            else:
                raise ApiError(405, "live scripts take GET and PUT")
        else:
            if self.command == "GET":
                info = self.scripts.get(leaf)
                if info is None:
                    raise ApiError(404, f"no live script {leaf!r}")
                self._json(200, info)
            elif self.command == "DELETE":
                self.scripts.delete(leaf)
                self.provenance.forget("live", leaf)
                self._json(200, {"id": leaf, "deleted": True})
            else:
                raise ApiError(405, "live entries take GET and DELETE")

    def _live_preview(self, name: str):
        path = self.scripts.path(name)
        if path is None:
            raise ApiError(404, f"no live script {name!r}")
        panel = resolve_panel(self._query().get("panel", "s3"))
        knobs = self._query()
        knobs.pop("panel", None)
        try:
            data = self.previewer.render_live(path, panel.geo, knobs)
        except live.ScriptError as exc:
            raise ApiError(422, f"{name}: {exc}", detail=exc.detail) from exc
        self._send_gif(data, "max-age=60")


    def _scenes_list(self):
        model = self._query().get("model")
        if model is not None and model not in {p.model for p in PANELS}:
            raise ApiError(400, f"no model {model!r}; models are "
                                f"{', '.join(sorted({p.model for p in PANELS}))}")
        self._json(200, {"scenes": self.scenes.list(model), "limits": scene_limits()})

    def _scene_lookup(self, override: dict | None = None):
        """name -> raw saved scene, as validate_scene and scene_plan take it;
        `override` stands in for scenes not saved yet (a PUT being checked)."""
        def lookup(name: str) -> dict:
            if override and name in override:
                return override[name]
            return self.scenes.get(name)
        return lookup

    def _scene_item(self, name: str):
        """`/scenes/<name>`: GET one, PUT to save it, DELETE to drop it.

        A scene belongs to a hardware model (`model` in the body; an existing
        scene keeps its own, and a new one without it gets the model its steps
        point at — infer_scene_model, the same rule old scenes were sorted by,
        so a client that predates models keeps working). It is validated
        against a board of that model — the one with a frame port when there
        is a choice, since that is the board that can show every kind — and
        refused again on any board it is started on that cannot do a step."""
        if not PRESET_NAME.fullmatch(name):
            raise ApiError(400, "scene names are 1-48 chars of letters, digits, "
                                "space, dot, underscore or dash")
        if self.command == "GET":
            self._json(200, {"name": name, "scene": self.scenes.get(name)})
        elif self.command == "PUT":
            try:
                body = json.loads(self._read_body(MAX_JSON_BYTES))
            except ValueError as exc:
                raise ApiError(400, "body is not JSON") from exc
            if not isinstance(body, dict):
                raise ApiError(400, 'body wants {"steps": [...], "model": ...}')
            model = body.get("model")
            if model is None:
                existing = self.scenes.list().get(name)
                model = (existing["model"] if existing
                         else infer_scene_model(body, self.bakery.stores, self.scenes.list()))
            panel = model_panel(model)
            lookup = self._scene_lookup({name: {**body, "model": model}})
            scene = validate_scene({**body, "model": model}, self.fx, self.catalog,
                                   self.scripts, panel, lookup=lookup, name=name)
            # Every scene that plays this one is checked again with the new
            # version in place: a deeper `calm` can push `evening`, which
            # names it, past the depth or size limit, and that is refused
            # here rather than found when `evening` next starts.
            for other, raw in self.scenes.list().items():
                if other == name or not scene_reaches(raw, name, lookup):
                    continue
                try:
                    validate_scene(raw, self.fx, self.catalog, self.scripts,
                                   model_panel(raw["model"]), lookup=lookup, name=other)
                except ApiError as exc:
                    raise ApiError(400, f"scene {other!r} plays {name!r}, and with this "
                                        f"version it would not be valid: "
                                        f"{exc.message}") from exc
            saved = self.scenes.put(name, scene, model)
            self._made("scene", name)
            self._json(200, {"name": name, "scene": saved})
        elif self.command == "DELETE":
            self.scenes.get(name)                      # 404 first, as before
            users = self.scenes.users(name)
            rules = self.schedules.using_scene(name)
            if users or rules:
                raise ApiError(409, f"scene {name!r} is still used — "
                               + "; ".join(filter(None, [
                                   f"played by scene(s) {', '.join(users)}" if users else "",
                                   f"started by schedule(s) "
                                   f"{', '.join(r['label'] or r['id'] for r in rules)}"
                                   if rules else ""]))
                               + "; take it out of those first")
            self.scenes.delete(name)
            self.provenance.forget("scene", name)
            self._json(200, {"name": name, "deleted": True})
        else:
            raise ApiError(405, "scenes take GET, PUT, DELETE")

    def _post_scene(self, store: Store):
        """Start, stop or steer this panel's slideshow:
        {"scene": NAME} | {"steps": […]} | {"stop"|"pause"|"resume"|"next": true}."""
        try:
            body = json.loads(self._read_body(MAX_JSON_BYTES))
        except ValueError as exc:
            raise ApiError(400, "body is not JSON") from exc
        if not isinstance(body, dict):
            raise ApiError(400, 'body wants {"scene": NAME} or {"steps": [...]} '
                                'or {"stop": true}')
        runner = self.bakery.runners[store.panel.id]
        if body.get("stop"):
            runner.cancel("stopped from the API")
        elif body.get("pause"):
            runner.pause(False)
        elif body.get("resume"):
            runner.pause(True)
        elif body.get("next"):
            runner.skip(1)
        elif body.get("previous"):
            runner.skip(-1)
        elif "random" in body:
            scene = random_scene(store.panel, random_config(body["random"]),
                                 self.fx, self.catalog, self.scripts)
            runner.start(RANDOM_SCENE_NAME, scene)
        elif "scene" in body or "steps" in body:
            name = str(body.get("scene") or "")
            if name:
                scene = self.named_scene(store, name)
            else:
                scene = validate_scene(body, self.fx, self.catalog, self.scripts,
                                       store.panel, ctl_ok=can_be_told(store),
                                       lookup=self.scenes.get)
                self.refuse_unplayable(store, scene, name)
            runner.start(name, scene)
        else:
            raise ApiError(400, 'nothing to do: send {"scene": NAME}, {"steps": [...]}, '
                                'or one of stop/pause/resume/next/previous')
        self._json(200, {"panel": store.panel.id, "scene": runner.status()})

    @classmethod
    def refuse_unplayable(cls, store: Store, scene: dict, name: str):
        """A scene none of whose steps this board can play would only cycle
        through skips; refuse it with what it would take instead. A scene
        with some steps missing starts and passes over those (the UI's "play
        without them"), so installing first is a choice, never a toll."""
        plan = scene_plan(store, scene, cls.catalog)
        if plan["playable"]:
            return
        what = ", ".join(f"{i['source']['kind']} {i['source']['name']}"
                         for i in plan["installs"]) or "slots this server does not know"
        raise ApiError(400, f"nothing in {('scene ' + repr(name)) if name else 'this scene'} "
                            f"is on {store.panel.id} yet: it needs {what}. "
                            f"Install them (POST /p/{store.panel.id}/gifs), "
                            f"see GET /p/{store.panel.id}/scenes for sizes")

    def _random_one(self, store: Store):
        """GET /p/<panel>/random: what random mode can pick on this board,
        by category, with the keys `weights` takes; 400 with no frame port."""
        pool = random_pool(store.panel, self.fx, self.catalog, self.scripts)
        self._json(200, {
            "panel": store.panel.id,
            "categories": [{"id": c, "label": label, "group": group,
                            "items": [{"key": e["key"], "title": e["title"]} for e in pool[c]]}
                           for c, (label, group) in RANDOM_CATEGORIES.items()],
            "defaults": RANDOM_DEFAULTS,
            "limits": {"weight_max": RANDOM_WEIGHT_MAX, "step_min_seconds": STEP_MIN_SECONDS,
                       "step_max_seconds": STEP_MAX_SECONDS, "lap_max": RANDOM_LAP_MAX}})

    def _scenes_one(self, store: Store):
        """GET /p/<panel>/scenes: this board's model's scenes, each resolved
        on this board — what plays from where, and what would have to be
        installed (and how big it is, where that is known before rendering)
        to play all of it. The scene list a board page shows."""
        scenes = self.scenes.list(store.panel.model)
        out = {}
        for name, scene in scenes.items():
            out[name] = {**scene, "plan": scene_plan(store, scene, self.catalog,
                                                     lookup=self.scenes.get)}
        self._json(200, {"panel": store.panel.id, "model": store.panel.model,
                         "scenes": out, "limits": scene_limits()})

    def _presets_list(self):
        self._json(200, {"presets": self.presets.list()})

    def _preset(self, name: str):
        if not PRESET_NAME.fullmatch(name):
            raise ApiError(400, "preset names are 1-48 chars of letters, digits, "
                                "space, dot, underscore or dash")
        if self.command == "GET":
            self._json(200, {"name": name, "preset": self.presets.get(name)})
        elif self.command == "PUT":
            try:
                body = json.loads(self._read_body(MAX_JSON_BYTES))
            except ValueError as exc:
                raise ApiError(400, "body is not JSON") from exc
            spec = validate_show_spec(body, self.fx, self.catalog, self.scripts)
            saved = self.presets.put(name, spec)
            self._made("preset", name)
            self._json(200, {"name": name, "preset": saved})
        elif self.command == "DELETE":
            self.presets.delete(name)
            self.provenance.forget("preset", name)
            self._json(200, {"name": name, "deleted": True})
        else:
            raise ApiError(405, "presets take GET, PUT, DELETE")

    # ---- provenance --------------------------------------------------------

    def _owner_via(self) -> str | None:
        """How this request is the owner's, or None: a signed-in browser,
        someone at a kubeconfig (port-forward), or a named agent pod."""
        try:
            jar = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            jar = SimpleCookie()
        token = jar[OWNER_COOKIE].value if OWNER_COOKIE in jar else ""
        if token and owner_token_ok(token, owner_password(), time.time()):
            return "cookie"
        who = self._caller()
        if who.get("channel") == "port-forward":
            return "port-forward"
        if who.get("namespace") in CALLER_NAMES:
            return "agent"
        return None

    def _owner_cookie(self, value: str, max_age: int) -> tuple:
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return ("Set-Cookie", f"{OWNER_COOKIE}={value}; Max-Age={max_age}; Path=/; "
                              f"HttpOnly; SameSite=Strict{secure}")

    def _owner(self):
        """GET /owner: am I the owner, and how. POST {"password"}: sign in
        (a cookie for OWNER_SESSION_S). DELETE: sign out."""
        if self.command == "POST":
            body = self._body_json()
            given = body.get("password") if isinstance(body, dict) else None
            password = owner_password()
            if password is None:
                raise ApiError(503, f"this server has no owner password ({OWNER_PASSWORD_FILE})")
            if not isinstance(given, str) or not hmac.compare_digest(
                    given.encode(), password.encode()):
                time.sleep(OWNER_FAIL_DELAY_S)  # one guess a second per connection
                raise ApiError(403, "wrong password")
            self._json(200, {"owner": True, "via": "cookie", "configured": True},
                       (self._owner_cookie(owner_token(password, time.time()), OWNER_SESSION_S),))
        elif self.command == "DELETE":
            self._json(200, {"owner": False, "via": None, "configured": owner_password() is not None},
                       (self._owner_cookie("", 0),))
        else:
            via = self._owner_via()
            self._json(200, {"owner": via is not None, "via": via,
                             "configured": owner_password() is not None})

    def _caller(self) -> dict:
        if getattr(self, "_who", None) is None:
            self._who = caller_of(self.client_address[0], self.headers)
        return self._who

    def _made(self, kind: str, ident: str):
        self.provenance.written(kind, ident, self._caller())

    def _exists(self, kind: str, ident: str) -> bool:
        return visual_exists(kind, ident, self.catalog, self.fx, self.scripts)

    @contextlib.contextmanager
    def _counting_refusals(self, kind: str, ident: str):
        """An upload refused for its content (413 too big, 422 does not
        decode / validate / render) is an attempt that did not work. A bad
        name, a seed, a board that would not take it are not."""
        try:
            yield
        except ApiError as exc:
            # Only under a name that could ever save: an oversized body is
            # refused before the name is checked, and a bad name is no visual.
            valid = {"fx": FX_NAME, "live": live.LIVE_ID, "catalog": CATALOG_ID}[kind]
            if exc.status in (413, 422) and valid.fullmatch(ident):
                self.provenance.rejected(kind, ident, exc.status, exc.message)
            raise

    def _info(self, kind: str, ident: str):
        """`/info/<kind>/<id>`: GET everything known about one visual — what
        it is, when and how it was made, what its author said about it, what
        uses it. PUT is the author saying that middle part (INFO_DECLARED):
        hermes sends it right after the write that made the thing."""
        if kind not in INFO_KINDS:
            raise ApiError(404, f"no info for kind {kind!r}; kinds are {', '.join(INFO_KINDS)}")
        if self.command == "GET":
            self._json(200, self._info_of(kind, ident))
        elif self.command == "PUT":
            have = self._info_of(kind, ident)      # a 404 for a thing that is not here
            if have["origin"] != "user":
                raise ApiError(409, f"{kind} {ident!r} ships with the image; its history "
                                    f"is the ledwall repo's, not something to declare here")
            try:
                body = json.loads(self._read_body(INFO_MAX_BYTES))
            except ValueError as exc:
                raise ApiError(400, "body is not JSON") from exc
            self.provenance.declare(kind, ident, body, self._caller())
            self._json(200, self._info_of(kind, ident))
        else:
            raise ApiError(405, "info takes GET and PUT")

    def _info_of(self, kind: str, ident: str) -> dict:
        rec = self.provenance.get(kind, ident) or {}
        out = {"kind": kind, "id": ident, "title": ident, "origin": "user",
               "made": rec.get("made"), "declared": rec.get("declared"),
               "notes": None, "source_url": None, "facts": {}}
        path = None
        if kind == "catalog":
            it = self.catalog.get(ident)
            if it is None:
                raise ApiError(404, f"no catalog entry {ident!r}")
            src = self.catalog.source(ident)
            path = next(iter(it["_paths"].values()))
            out.update(title=it["name"], origin=it["origin"], notes=it["_notes"] or None,
                       source_url=f"/catalog/{ident}.py" if src else None)
            out["facts"] = {
                "description": it["description"], "tags": it["tags"],
                "created_date": it["created"], "frames": it["frames"], "fps": it["fps"],
                "seconds": it["seconds"], "colors": it["colors"],
                "assets": {pid: {"bytes": a["bytes"],
                                 "geometry": "%dx%d" % Catalog.GEOMETRY[pid]}
                           for pid, a in it["assets"].items()},
                "source_bytes": src.stat().st_size if src else None}
        elif kind == "fx":
            info = self.fx.get(ident)
            if info is None:
                raise ApiError(404, f"no effect {ident!r}")
            path = self.effects.path(ident)
            out.update(origin=info["origin"], notes=info.get("notes") or None,
                       source_url=f"/fx/{ident}.py")
            out["facts"] = {"doc": info["doc"], "geometry": "%dx%d" % (info["size"], info["size"]),
                            "fps": info.get("fps"), "knobs": sorted(info["knobs"]),
                            "source_bytes": path.stat().st_size if path else None,
                            "runs_on": "the S3's own flash (an on-board effect)"}
        elif kind == "live":
            it = self.scripts.get(ident)
            if it is None:
                raise ApiError(404, f"no live script {ident!r}")
            path = self.scripts.path(ident)
            out.update(origin=it["origin"], notes=it.get("notes") or None,
                       source_url=f"/live/{ident}.py")
            out["facts"] = {"doc": it.get("doc"), "fps": it.get("fps"),
                            "knobs": sorted(it.get("knobs") or {}),
                            "source_bytes": path.stat().st_size if path else None,
                            "runs_on": "this server, streamed to the panel's frame port"}
        elif kind == "pattern":
            if ident not in PATTERNS:
                raise ApiError(404, f"no pattern {ident!r}")
            out.update(origin="builtin")
            out["facts"] = {"knobs": sorted(pattern_knob_schema(ident)),
                            "source": "ledwall/gen/patterns.py, baked by this server"}
        elif kind == "preset":
            spec = self.presets.get(ident)
            out["facts"] = {"saved_at": spec.pop("saved_at", None), "spec": spec}
        elif kind == "scene":
            scene = self.scenes.get(ident)
            steps = scene.get("steps") or []
            out["facts"] = {"saved_at": scene.get("saved_at"), "loop": scene.get("loop"),
                            "shuffle": scene.get("shuffle"),
                            "seconds": scene_seconds(scene, self.scenes.get),
                            "steps": [{"kind": s.get("kind"), "name": s.get("name"),
                                       "seconds": s.get("seconds"), "times": s.get("times")}
                                      if s.get("kind") == "scene" else
                                      {"kind": s.get("kind"), "name": s.get("name"),
                                       "seconds": s.get("seconds")} for s in steps]}
        # Made before this server kept a record: the file's own time is the
        # nearest fact there is, and it is the last write, not the first.
        if out["made"] is None and out["origin"] == "user" and path is not None:
            out["file_time"] = datetime.fromtimestamp(
                path.stat().st_mtime, timezone.utc).replace(microsecond=0).isoformat()
        out["used_by"] = self._used_by(kind, ident)
        out["shown"] = rec.get("shown")
        out["flash"] = rec.get("flash")
        out["attempts"] = rec.get("attempts")
        out["timing"] = timing_of(kind, out["made"], out["declared"], out["shown"])
        said = out["declared"]
        if said and said.get("session"):
            tpl = SESSION_LINKS.get((said.get("by") or {}).get("namespace") or "")
            if tpl:
                out["declared"] = {**said, "session_url": tpl.replace(
                    "{session}", quote(said["session"], safe=""))}
        return out

    def _used_by(self, kind: str, ident: str) -> dict:
        """Presets and scenes that name this visual. A preset is what becomes
        an Apple Home input, so this is also "which inputs play it". A scene
        is used by the scenes that play it and the schedules that start it."""
        if kind == "scene":
            return {"presets": [], "scenes": self.scenes.users(ident),
                    "schedules": [r["label"] or r["id"]
                                  for r in self.schedules.using_scene(ident)]}
        if kind not in ("catalog", "fx", "live", "pattern"):
            return {"presets": [], "scenes": []}

        # A flash slot cut from this visual plays it too, so a `gif` preset
        # or step naming that slot counts, on the panel that holds the slot.
        slots = {(pid, name) for pid, store in self.bakery.stores.items()
                 for name, row in store.gifs.list().items()
                 if (row.get("source") or {}).get("kind") == kind
                 and (row.get("source") or {}).get("name") == ident}

        def names_it(spec: dict) -> bool:
            k, n = spec.get("kind"), spec.get("name")
            if k == "gif":
                return any(n == slot and spec.get("panel") in (None, pid)
                           for pid, slot in slots)
            if kind == "fx":
                return (k == "fx" and n == ident) or (k == "stream" and n == "fx:" + ident)
            if kind == "pattern":
                return k in ("pattern", "stream") and n == ident
            return k == kind and n == ident

        return {"presets": [n for n, s in self.presets.list().items() if names_it(s)],
                "scenes": [n for n, sc in self.scenes.list().items()
                           if any(names_it(st) for st in sc.get("steps") or [])]}

    def _get_gif(self, store: Store):
        self._note_flash_header(store)
        snap = store.snapshot
        if snap is None:
            raise ApiError(404, f"nothing baked for {store.panel.id} yet; "
                                f"POST /p/{store.panel.id}/pattern first")
        # Cache-Control: no-cache means "revalidate", not "do not store" — the
        # device revalidates with If-None-Match after every /stream NEW.
        headers = (("ETag", snap.etag), ("Cache-Control", "no-cache"))
        if etag_matches(self.headers.get("If-None-Match"), snap.etag):
            if self.headers.get("X-Flash-Free") is not None:
                store.note_board_etag(snap.etag)    # already on its flash
            self._respond(304, b"", "image/gif", headers)
            return
        # A 200 here is the device taking the new loop (browsers hit the
        # cache-busted URL too, but only the device sends X-Flash-Free). It
        # counts as a flash write even when a board on USB discards the body:
        # the count is of downloads, and the board says nothing either way.
        # Recorded before the bytes go out, so whoever reads the history after
        # this response sees the write (the ledger's own file write made the
        # gap wide enough to lose a CI run).
        board = self.headers.get("X-Flash-Free") is not None
        if board:
            kind, _, ident = snap.source.partition(":")
            store.wear.record("server", snap.source, len(snap.data))
            if kind in ("catalog", "pattern") and ident and self._exists(kind, ident):
                self.provenance.flashed(kind, ident, store.panel.id, len(snap.data))
        self._respond(200, snap.data, "image/gif", headers)
        if board:
            store.note_fetch(snap.etag)

    def _post_pattern(self):
        """Multi-target bake. One render per panel, sequentially, one lock."""
        params, targets = parse_pattern_request(
            self._read_body(MAX_JSON_BYTES), scoped=False)
        panels = resolve_targets(targets)
        results: dict[str, dict] = {}
        failures: list[int] = []
        for panel in panels:
            try:
                results[panel.id] = self.bakery.store(panel).bake(params)\
                    .summary()
            except ApiError as exc:
                # One panel's cap or geometry must not cost the other its
                # bake: record and carry on, then report per target.
                results[panel.id] = {"error": exc.message, "status": exc.status}
                failures.append(exc.status)
        if not failures:
            self._json(200, {"results": results})
        elif len(failures) < len(panels) or len(set(failures)) > 1:
            # 207 Multi-Status (RFC 4918): the only honest code for "some of
            # this worked". A partial success must never read as a clean one.
            self._json(207, {"results": results})
        else:
            self._json(failures[0],
                       {"error": results[panels[0].id]["error"],
                        "results": results})

    def _post_pattern_scoped(self, store: Store):
        params, _ = parse_pattern_request(
            self._read_body(MAX_JSON_BYTES), scoped=True)
        snap = store.bake(params)
        payload = {"panel": store.panel.id}
        payload.update(snap.summary())
        self._json(200, payload, (("ETag", snap.etag),))

    def _put_gif(self, store: Store):
        # Cap at the header, so an oversize upload is refused before its body
        # is read and the 413 names the binding limit — this panel's static
        # cap or its own reported free flash, whichever is smaller.
        cap, bound = store.cap()
        try:
            body = self._read_body(cap)
        except ApiError as exc:
            if exc.status == 413:
                raise ApiError(413, f"{exc.message} ({bound})") from exc
            raise
        snap = store.upload(body)
        payload = {"panel": store.panel.id}
        payload.update(snap.summary())
        self._json(200, payload, (("ETag", snap.etag),))


# v2 seam (deliberately not implemented here): live OPC ingest. ledwall.sink
# already has the pieces — `opc_reader(listen, port, mailbox, stats)`
# fills a `LatestFrame` mailbox with RGB565 frames from any OPC sender.
# A v2 would run that reader on a thread, accumulate frames, and offer them as
# a bakeable source alongside the generators; nothing in this file needs to
# change to allow it. Deliberately absent: the devices play GIFs from flash and
# hear about new ones over /stream; live frame ingest over WiFi is gated on the
# M4's ESP32SPI link, not on this server.


def schedule_act(rule: dict) -> tuple[str, str]:
    """What a schedule rule does when its moment comes: exactly what Play,
    Off, On and the brightness control do on the page (Handler.named_scene,
    power_off, power_on, Store.set_brightness), so the clock has no second
    meaning for any of them. A scene starts even when the board is not
    connected — the runner keeps it, and it plays when the board is back,
    which is what "at sunset, play calm" means to a board that was unplugged
    at sunset. Brightness is the same: stored now, sent when the board
    reconnects. Off and On need the board, and say so when it is not there."""
    store = Handler.bakery.stores[rule["panel"]]
    action = rule["action"]
    if "brightness" in action:
        out = store.set_brightness(action["brightness"])
        detail = f"brightness {round(out['level'] * 100)}%"
        if not out["queued"] and out.get("note"):
            detail += f"; {out['note']}"
        return "ok", detail
    if "scene" in action:
        name = action["scene"]
        scene = Handler.named_scene(store, name)
        Handler.bakery.runners[store.panel.id].start(name, scene)
        with store.change:
            online = store.streams > 0
        return "ok", (f"started scene {name}" if online else
                      f"started scene {name}; {store.panel.id} is not connected, so it "
                      f"plays when the board is back")
    if "random" in action:
        # Like a scene: started even with the board away, played when it
        # is back. The draw happens now, against the library as it is.
        scene = random_scene(store.panel, random_config(action["random"]), Handler.fx,
                             Handler.catalog, Handler.scripts)
        Handler.bakery.runners[store.panel.id].start(RANDOM_SCENE_NAME, scene)
        return "ok", f"started a random mix, {len(scene['steps'])} picks a lap"
    status, result = (Handler.power_on if action["power"] == "on"
                      else Handler.power_off)(store, SHOW_WAIT_DEFAULT_S)
    if status >= 400:
        return "error", str(result.get("error") or f"answered {status}")
    if result.get("already"):
        return "ok", "already on"
    parts = [f"turned {action['power']}"]
    if result.get("started"):
        resumed = result["resumed"]
        parts.append("resumed the random mix" if "random" in resumed
                     else f"resumed scene {resumed['scene']}")
    elif result.get("landed") is False:
        parts.append("sent; the board has not confirmed it yet")
    if result.get("fallback"):
        parts.append(result["fallback"])
    return "ok", "; ".join(parts)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"),
                    help="bind address (env HOST)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)),
                    help="bind port (env PORT)")
    ap.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "./data"),
                    help="where each panel's current.gif lives (env DATA_DIR)")
    args = ap.parse_args()

    # Read once at startup: the UI is an immutable asset of the image, and a
    # missing file is a packaging error that must fail loudly at boot rather
    # than 500 on the first browser hit.
    try:
        ui_body = UI_FILE.read_bytes()
    except OSError as exc:
        raise SystemExit(f"cannot read the web UI at {UI_FILE}: {exc}")

    data_dir = Path(args.data_dir).resolve()
    bakery = Bakery(data_dir)
    bakery.load()

    # Effects pushed since the image was built live on the PVC and shadow a
    # seed effect of the same name. Registered before the catalog is built so
    # the first `GET /fx` already lists them.
    user_fx = data_dir / "fx"
    fxsim.SEARCH_DIRS = [fxsim.FX_DIR, user_fx]

    # Same posture as the UI: a bad KNOBS row in fx/ is a packaging error
    # that fails at boot (fx_catalog validates), not a 500 on the first tap.
    try:
        fx_catalog = fxsim.fx_catalog()
    except Exception as exc:
        raise SystemExit(f"cannot load the effects in {fxsim.FX_DIR}: {exc}")

    Handler.bakery = bakery
    Handler.ui_body = ui_body
    Handler.ui_etag = _etag(ui_body)
    Handler.fx = fx_catalog
    Handler.previewer = Previewer(fx_catalog)
    Handler.presets = Presets(data_dir / "presets.json")
    Handler.presets.load()
    Handler.catalog = Catalog(SEED_CATALOG_DIR, data_dir / "catalog")
    Handler.catalog.load()
    streaming = [p for p in PANELS if p.stream_host] or [PANEL_INDEX["s3"]]
    Handler.scripts = LiveLibrary(live.SEED_LIVE_DIR, data_dir / "live", streaming[0].geo)
    Handler.scripts.load()
    Handler.effects = FxLibrary(fxsim.FX_DIR, user_fx, fx_catalog,
                                lambda: board_web(streaming[0]))
    Handler.scenes = Scenes(data_dir / "scenes.json")
    Handler.scenes.load(infer=lambda sc: infer_scene_model(sc, bakery.stores))
    Handler.provenance = Provenance(data_dir / "provenance.json")
    Handler.provenance.load()
    Handler.provenance.start()
    wire_history(bakery.stores, Handler.catalog, Handler.fx, Handler.scripts,
                 Handler.provenance).start()
    # One slideshow runner per panel. It drives run_show with the same
    # libraries the API uses, and picks up a scene a previous process left
    # running — a rollout should not drop the wall to whatever is on flash.
    for panel in PANELS:
        store = bakery.stores[panel.id]
        runner = SceneRunner(
            store, data_dir / panel.id / "scene.json",
            lambda spec, wait, stop, _s=store: run_show(_s, spec, wait, Handler.catalog,
                                                        Handler.scripts, Handler.fx, stop),
            lambda spec, _s=store: resolve_step(_s, spec, Handler.catalog),
            lambda cfg, avoid, _p=panel: random_scene(_p, cfg, Handler.fx, Handler.catalog,
                                                      Handler.scripts, avoid))
        bakery.runners[panel.id] = runner
        store.scene_runner = runner
        runner.resume_saved()
    # After the runners, so a rule whose moment came during the rollout acts
    # on a board whose scene state is already back.
    Handler.schedules = Schedules(data_dir / "schedules.json", act=schedule_act)
    Handler.schedules.load()
    Handler.schedules.start()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    log("[serve] led-visualsgen on http://%s:%d (data %s, ui %d bytes)"
        % (args.host, args.port, data_dir, len(ui_body)))
    for panel in PANELS:
        log("[serve]   %-3s %-18s %-6s cap %4dKB  /p/%s/"
            % (panel.id, panel.label, panel.geometry, panel.cap // 1024,
               panel.id))
    for name, info in fx_catalog.items():
        log("[serve]   fx %-12s %dx%d  %d knobs" % (name, info["size"], info["size"],
                                                    len(info["knobs"])))
    # SIGTERM (every rollout) as a clean exit, so the history's last 30 s of
    # shown/flash changes are flushed rather than dropped with the process.
    # The server is stopped from a thread (shutdown() blocks until the loop
    # exits, so the main thread cannot call it), and requests already in
    # flight — an fx push, a bake, a slot relay — get SHUTDOWN_DRAIN_S to
    # finish inside the pod's 30 s grace. Held streams are cut, as before.
    signal.signal(signal.SIGTERM,
                  lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
        time.sleep(SHUTDOWN_DRAIN_S)
    except KeyboardInterrupt:
        pass
    finally:
        Handler.provenance.flush()
        httpd.server_close()


if __name__ == "__main__":
    main()
