#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "numpy>=1.26",
#     "pillow>=10.0",
#     "pyserial>=3.5",
# ]
# ///
"""led-visualsgen — bake bridge.py patterns into 64x32 GIF loops and serve them.

This is modality 2 of the LED pipeline. Modality 1 is the Mac-tethered USB
stream (`bridge/bridge.py`, untouched); modality 3 is the device's own flash
playlist. Here, something upstream (hermes) POSTs a pattern request, this
service renders it with *the very same generators* bridge.py streams over USB
(imported, never forked), and the MatrixPortal holds `GET /stream` open over
WiFi: the server pushes a one-line `NEW <etag>` the moment a bake lands, and
the panel fetches `GET /current.gif` and plays it from flash. No Mac in the
path, and no polling cadence — discovery latency is one network round trip.

    POST /pattern      {"test":"particles|fire|plasma|sweep|text",
                        "text":str?, "bg":str?, "seconds":float?,
                        "fps":int?, "colors":int?}   -> bake, replace, 200 JSON
    PUT  /current.gif  raw image/gif body                -> replace, 200 JSON
    GET  /current.gif  -> 200 image/gif + strong ETag (304 on If-None-Match)
    GET  /stream       -> 200 text/x-led-stream, held open: `PING` every 25s,
                          `NEW <etag>` when the published GIF changes (then
                          close), `BYE` at the 10-minute cap (client
                          reconnects). If-None-Match makes a stale client get
                          its `NEW` immediately on connect.
    GET  /status       -> {"etag","bytes","updated_at","source"}
    GET  /healthz      -> "ok"

Everything lives in $DATA_DIR (default ./data, /data in the container):
`current.gif` plus a `current.json` sidecar so /status survives a restart.
Writes are tmp-file + os.replace, so a poller never reads a half-written GIF.

Concurrency: ThreadingHTTPServer, but a single lock serializes bakes — a bake
is seconds of numpy/PIL work, so a second concurrent POST waits for the first.
Acceptable for v1: the only writer is hermes, at human tempo. Reads never take
the lock (the served bytes are an immutable in-memory snapshot), and /stream
waiters sit in a Condition the publish path notifies — a held stream costs one
idle thread and wakes in the same millisecond the snapshot rebinds.

    ./server.py --port 8080 --data-dir ./data
"""

import argparse
import hashlib
import io
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# bridge.py is the pattern source of truth: same generators, same exact-loop
# math, same GIF exporter the flash playlist was built with. Import it from
# its sibling directory rather than duplicating a single line of it. The
# container mirrors this layout (/app/bridge/bridge.py, /app/server/server.py)
# so there is exactly one path resolution to reason about.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bridge"))
import bridge  # noqa: E402

from PIL import Image, ImageSequence  # noqa: E402

# bridge.py's font list is macOS-only; on Linux it would silently fall back to
# PIL's ~6px bitmap default and render unreadable captions. Appending (not
# replacing) keeps the Mac behaviour identical: _find_font returns the first
# path that loads, so macOS still wins on macOS.
bridge._FONT_CANDIDATES += (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)

WIDTH, HEIGHT = bridge.WIDTH, bridge.HEIGHT
PATTERNS = ("particles", "fire", "plasma", "sweep", "text")
BACKGROUNDS = ("plasma", "sweep", "fire", "particles")

# Device flash budget: ~1.34MB usable, and /server.gif must coexist with the
# local /gifs/ playlist. 700KB is the hard server-side cap for both bake and
# upload; the shipped playlist entries are 106-392KB at --gif-colors 32.
MAX_GIF_BYTES = 700 * 1024
# Subtracted from the device-reported free space before comparing: FAT
# cluster slop plus the etag sidecar the device writes next to the gif.
FLASH_MARGIN = 8 * 1024
MAX_JSON_BYTES = 16 * 1024

# Held-stream protocol (GET /stream). PING keeps NAT conntrack and the
# device's liveness window fed; the cap bounds how long a silently-dead peer
# can park a handler thread, and a healthy device just reconnects (~450 ms,
# amortized over 10 minutes). The send timeout covers the other half: a peer
# that vanished mid-hold fails the next write instead of blocking forever.
STREAM_PING_S = 25.0
STREAM_MAX_S = 600.0
STREAM_SEND_TIMEOUT_S = 10.0

DEFAULT_FPS = 25          # GIF delays are centisecond-quantized; 25 is exact
DEFAULT_COLORS = 32       # what the flash playlist is baked with
MAX_SECONDS = 30.0
MAX_TEXT_CHARS = 200


def log(msg: str):
    print(msg, flush=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _etag(data: bytes) -> str:
    """Strong ETag: quoted sha256 prefix. The device persists this verbatim."""
    return '"%s"' % hashlib.sha256(data).hexdigest()[:32]


def _write_atomic(path: Path, data: bytes):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class ApiError(Exception):
    """Client-visible failure: HTTP status + message, no traceback."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Snapshot:
    """Immutable view of the currently published GIF."""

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
            "updated_at": self.updated_at,
            "source": self.source,
        }


def device_cap(device: dict | None) -> tuple[int, str]:
    """Effective size limit and a human explanation of which bound it is.

    The device reports installable capacity on every poll (X-Flash-Free =
    free space PLUS the current /server.gif, which it deletes first when a
    replacement would not fit beside it). With no report yet, the static cap
    stands alone.
    """
    if device and isinstance(device.get("flash_free"), int):
        fits = device["flash_free"] - FLASH_MARGIN
        if fits < MAX_GIF_BYTES:
            return max(fits, 0), (
                "the display's installable capacity (%d bytes reported %s)"
                % (device["flash_free"], device.get("last_seen", "?"))
            )
    return MAX_GIF_BYTES, "the static device cap"


def validate_gif(data: bytes) -> tuple[float, int]:
    """Reject anything the device cannot play. Returns (seconds, frames).

    Checks the GIF signature, that PIL can decode *every* frame (not just the
    header), and that the logical screen is exactly the panel size — a
    mismatched screen descriptor is the one failure gifio.OnDiskGif cannot
    recover from on the board.
    """
    if len(data) > MAX_GIF_BYTES:
        raise ApiError(413, f"gif is {len(data)} bytes, cap is {MAX_GIF_BYTES}")
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ApiError(422, "not a GIF (missing GIF87a/GIF89a signature)")
    try:
        img = Image.open(io.BytesIO(data))
        if img.format != "GIF":
            raise ApiError(422, f"PIL decoded this as {img.format}, not GIF")
        if img.size != (WIDTH, HEIGHT):
            raise ApiError(
                422,
                f"logical screen is {img.size[0]}x{img.size[1]}, "
                f"device needs {WIDTH}x{HEIGHT}",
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


class Store:
    """Owns $DATA_DIR: the published GIF, its sidecar metadata, the bake lock."""

    def __init__(self, data_dir: Path):
        self.dir = data_dir
        self.gif = data_dir / "current.gif"
        self.meta = data_dir / "current.json"
        self.scratch = data_dir / "bake.scratch.gif"
        self.device_file = data_dir / "device.json"
        self._bake_lock = threading.Lock()
        self._device_lock = threading.Lock()
        self.change = threading.Condition()  # /stream waiters; notified on publish
        self.snapshot: Snapshot | None = None
        self.device: dict | None = None  # {"flash_free": int, "last_seen": iso}
        self._device_persisted = 0.0

    def load(self):
        """Adopt existing state on startup (pod restart, PVC reuse)."""
        if self.device_file.exists():
            try:
                dev = json.loads(self.device_file.read_text())
                if isinstance(dev.get("flash_free"), int):
                    self.device = dev
                    log(f"[store] adopted device report: {dev}")
            except ValueError:
                pass
        if not self.gif.exists():
            log(f"[store] {self.gif} absent; serving 404 until first bake")
            return
        data = self.gif.read_bytes()
        etag = _etag(data)
        seconds, frames = 0.0, 0
        try:
            seconds, frames = validate_gif(data)
        except ApiError as exc:
            log(f"[store] existing current.gif is unusable ({exc.message}); "
                f"serving it anyway, next bake replaces it")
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
        log(f"[store] adopted current.gif: {len(data)} bytes, {frames} frames, "
            f"etag {etag}, source {source}")

    def publish(self, data: bytes, source: str, seconds: float) -> Snapshot:
        """Atomically replace current.gif + sidecar, then swap the snapshot."""
        snap = Snapshot(data, _etag(data), seconds, source, _now_iso())
        _write_atomic(self.gif, data)
        _write_atomic(
            self.meta,
            json.dumps(
                {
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
            self.change.notify_all()  # every held /stream re-checks its etag
        return snap

    def note_device(self, flash_free: int):
        """Record the panel's self-reported free flash (from a poll header).

        In-memory view is always fresh; the sidecar is written only when the
        number changes or 10 minutes have passed, so a healthy 10s poll
        cadence does not turn into a PVC write storm.
        """
        with self._device_lock:
            changed = not self.device or self.device.get("flash_free") != flash_free
            self.device = {"flash_free": flash_free, "last_seen": _now_iso()}
            now = time.monotonic()
            if changed or now - self._device_persisted > 600:
                self._device_persisted = now
                _write_atomic(self.device_file,
                              json.dumps(self.device).encode() + b"\n")

    def bake(self, params: dict) -> Snapshot:
        """Render one loop via bridge.export_gif and publish it."""
        with self._bake_lock:
            t0 = time.monotonic()
            try:
                bridge.export_gif(
                    str(self.scratch),
                    params["test"],
                    params["text"],
                    params["bg"],
                    params["fps"],
                    params["seconds"],
                    colors=params["colors"],
                )
                data = self.scratch.read_bytes()
            finally:
                self.scratch.unlink(missing_ok=True)
            cap, bound = device_cap(self.device)
            if len(data) > cap:
                raise ApiError(
                    413,
                    f"baked {len(data)} bytes, over {cap} — the limit is "
                    f"{bound}; retry with fewer colors, a lower fps, or "
                    f"fewer seconds",
                )
            seconds, frames = validate_gif(data)
            snap = self.publish(data, "pattern", seconds)
            log(f"[bake] {params['test']} -> {len(data)} bytes, {frames} frames, "
                f"{seconds:g}s, etag {snap.etag} in {time.monotonic() - t0:.1f}s")
            return snap

    def upload(self, data: bytes) -> Snapshot:
        with self._bake_lock:
            seconds, frames = validate_gif(data)
            snap = self.publish(data, "upload", seconds)
            log(f"[upload] {len(data)} bytes, {frames} frames, {seconds:g}s, "
                f"etag {snap.etag}")
            return snap


def parse_pattern_request(body: bytes) -> dict:
    """Validate a POST /pattern payload into bridge.export_gif arguments."""
    try:
        raw = json.loads(body or b"{}")
    except ValueError as exc:
        raise ApiError(400, f"body is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ApiError(400, "body must be a JSON object")
    unknown = set(raw) - {"test", "text", "bg", "seconds", "fps", "colors"}
    if unknown:
        raise ApiError(400, f"unknown field(s): {', '.join(sorted(unknown))}")

    test = raw.get("test")
    if test not in PATTERNS:
        raise ApiError(400, f"test must be one of {', '.join(PATTERNS)}")

    text = raw.get("text", "")
    if not isinstance(text, str):
        raise ApiError(400, "text must be a string")
    text = text.strip()
    if len(text) > MAX_TEXT_CHARS:
        raise ApiError(400, f"text longer than {MAX_TEXT_CHARS} characters")
    if test == "text" and not text:
        raise ApiError(400, "test=text requires a non-empty text")

    bg = raw.get("bg", "plasma")
    if bg not in BACKGROUNDS:
        raise ApiError(400, f"bg must be one of {', '.join(BACKGROUNDS)}")

    seconds = raw.get("seconds")
    if seconds is not None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise ApiError(400, "seconds must be a number")
        seconds = float(seconds)
        if not 0.2 <= seconds <= MAX_SECONDS:
            raise ApiError(400, f"seconds must be between 0.2 and {MAX_SECONDS:g}")

    fps = raw.get("fps", DEFAULT_FPS)
    if isinstance(fps, bool) or not isinstance(fps, int):
        raise ApiError(400, "fps must be an integer")
    if not 5 <= fps <= 50:
        raise ApiError(400, "fps must be between 5 and 50 (10/20/25/50 are exact)")

    colors = raw.get("colors", DEFAULT_COLORS)
    if isinstance(colors, bool) or not isinstance(colors, int):
        raise ApiError(400, "colors must be an integer")
    if not 2 <= colors <= 256:
        raise ApiError(400, "colors must be between 2 and 256")

    # seconds=None means "one exact loop" for periodic patterns and 6s for the
    # aperiodic ones (fire, marquee text), which bridge wraps with a crossfade.
    return {"test": test, "text": text, "bg": bg, "seconds": seconds,
            "fps": float(fps), "colors": colors}


def etag_matches(header: str | None, etag: str) -> bool:
    """RFC 9110 If-None-Match: `*`, or any (weak-prefixed) tag in the list."""
    if not header:
        return False
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate == "*":
            return True
        if candidate.startswith(("W/", "w/")):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "led-visualsgen/0.2.0"
    sys_version = ""

    store: Store  # injected on the class by main()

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
        self._json(exc.status, {"error": exc.message})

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

    def _dispatch(self, routes: dict):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        handler = routes.get(path)
        if handler is None:
            self._json(404, {"error": f"no route for {self.command} {path}"})
            return
        try:
            handler()
        except ApiError as exc:
            self._error(exc)
        except Exception as exc:  # never leak a traceback to the panel
            log(f"[http] unhandled: {exc!r}")
            self._json(500, {"error": f"internal error: {exc}"})

    # ---- routes ------------------------------------------------------------

    def do_GET(self):
        self._dispatch({
            "/healthz": self._healthz,
            "/status": self._status,
            "/current.gif": self._get_gif,
            "/stream": self._stream,
        })

    def do_POST(self):
        self._dispatch({"/pattern": self._post_pattern})

    def do_PUT(self):
        self._dispatch({"/current.gif": self._put_gif})

    def _healthz(self):
        self._respond(200, b"ok\n", "text/plain; charset=utf-8")

    def _status(self):
        snap = self.store.snapshot
        payload = snap.status() if snap else {
            "etag": None, "bytes": 0, "updated_at": None, "source": None}
        payload["device"] = self.store.device  # None until the panel polls
        self._json(200, payload)

    def _note_flash_header(self):
        # The panel reports its free flash on /stream connects and /current.gif
        # fetches; remember it so bake and upload can refuse anything the
        # display could never install.
        free = self.headers.get("X-Flash-Free")
        if free is not None:
            try:
                self.store.note_device(int(free))
            except ValueError:
                pass  # junk header: ignore, never fail telemetry

    def _stream(self):
        """Hold the response open; push one line the moment a bake lands.

        Wire format is line events: `PING` every STREAM_PING_S (feeds NAT
        conntrack and the device's 60s liveness window), `NEW <etag>` when the
        published snapshot stops matching the client's If-None-Match (then
        close — the client fetches /current.gif and reconnects), `BYE` at the
        STREAM_MAX_S cap. A client that connects already-stale gets its NEW
        immediately: wait_for evaluates the predicate before first waiting,
        so a reconnect after a missed bake degenerates to exactly one poll.

        Everything after end_headers() is hand-written body bytes: no _json
        error paths from here on — a send failure just means the peer is gone.
        """
        self._note_flash_header()
        client_etag = self.headers.get("If-None-Match")
        self.send_response(200)
        self.send_header("Content-Type", "text/x-led-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        # A peer that vanished mid-hold must fail the next write instead of
        # parking this thread on a full TCP buffer forever.
        self.connection.settimeout(STREAM_SEND_TIMEOUT_S)

        def fresher():
            snap = self.store.snapshot
            if snap is None or etag_matches(client_etag, snap.etag):
                return None
            return snap

        deadline = time.monotonic() + STREAM_MAX_S
        try:
            while True:
                with self.store.change:
                    snap = self.store.change.wait_for(fresher,
                                                      timeout=STREAM_PING_S)
                if snap is not None:
                    self.wfile.write(b"NEW %s\n" % snap.etag.encode())
                    log(f"[stream] {self.address_string()} <- NEW {snap.etag}")
                    return
                if time.monotonic() >= deadline:
                    self.wfile.write(b"BYE\n")
                    return
                self.wfile.write(b"PING\n")
        except OSError as exc:
            log(f"[stream] {self.address_string()} gone ({exc})")

    def _get_gif(self):
        self._note_flash_header()
        snap = self.store.snapshot
        if snap is None:
            raise ApiError(404, "nothing baked yet; POST /pattern first")
        # Cache-Control: no-cache means "revalidate", not "do not store" — the
        # device revalidates with If-None-Match after every /stream NEW.
        headers = (("ETag", snap.etag), ("Cache-Control", "no-cache"))
        if etag_matches(self.headers.get("If-None-Match"), snap.etag):
            self._respond(304, b"", "image/gif", headers)
            return
        self._respond(200, snap.data, "image/gif", headers)

    def _post_pattern(self):
        params = parse_pattern_request(self._read_body(MAX_JSON_BYTES))
        snap = self.store.bake(params)
        self._json(200, snap.summary(), (("ETag", snap.etag),))

    def _put_gif(self):
        # Cap at the header, so an oversize upload is refused before its body
        # is read and the 413 names the binding limit — the static cap or the
        # display's own reported free flash, whichever is smaller.
        cap, bound = device_cap(self.store.device)
        try:
            body = self._read_body(cap)
        except ApiError as exc:
            if exc.status == 413:
                raise ApiError(413, f"{exc.message} ({bound})") from exc
            raise
        snap = self.store.upload(body)
        self._json(200, snap.summary(), (("ETag", snap.etag),))


# v2 seam (deliberately not implemented here): live OPC ingest. bridge.py
# already has the pieces — `bridge.opc_reader(listen, port, mailbox, stats)`
# fills a `bridge.LatestFrame` mailbox with 4KB RGB565 frames from any OPC
# sender. A v2 would run that reader on a thread, accumulate frames, and offer
# them as a bakeable source alongside the generators; nothing in this file
# needs to change to allow it. Deliberately absent: the device plays GIFs from
# flash and hears about new ones over /stream; live frame ingest over WiFi is
# gated on the ESP32SPI link, not on this server.


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"),
                    help="bind address (env HOST)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)),
                    help="bind port (env PORT)")
    ap.add_argument("--data-dir", default=os.environ.get("DATA_DIR", "./data"),
                    help="where current.gif lives (env DATA_DIR)")
    args = ap.parse_args()

    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(data_dir)
    store.load()

    Handler.store = store
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    log(f"[serve] led-visualsgen on http://{args.host}:{args.port} "
        f"(data {data_dir}, cap {MAX_GIF_BYTES // 1024}KB, {WIDTH}x{HEIGHT})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
