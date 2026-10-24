#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyserial>=3.5",
#     "numpy>=1.26",
#     "pillow>=10.0",
# ]
# ///
"""Chromatik -> MatrixPortal USB bridge.

Accepts Open Pixel Control (OPC) over TCP on --listen (Chromatik's native
"opc"/"tcp" output), converts RGB888 to the selected panel's native RGB565
little-endian framebuffer layout, and streams framed payloads over the
MatrixPortal's usb_cdc data channel.

Reader and writer are decoupled: the reader always drains the TCP socket and
keeps only the latest frame; the serial writer runs at its own pace. If the
sender outruns the device, frames are dropped (realtime semantics) instead of
back-pressuring Chromatik or wedging the board.

Panel profiles:
- 64x32 (default): native 64x32, or 2x/4x input for the M4 panel.
- 64x64: native 64x64, or 2x/4x square input for the S3 panel.

    ./bridge.py --panel 64x32
    ./bridge.py --panel 64x64 --test plasma
    ./bridge.py --panel 64x64 --video clip.mp4
    ./bridge.py --panel 64x64 --port /dev/cu.usbmodemXXX --fps 30
"""

import argparse
import functools
import json
import math
import os
import select
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from fractions import Fraction

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
import serial
from serial.tools import list_ports

MAGIC = b"\xa5\x5a\xc3\x3c"
PANELS = {"64x32": (64, 32), "64x64": (64, 64)}
# The MatrixPortal S3's TCP frame port (boards/matrixportal-s3/code.py's MATRIX_STREAM_PORT
# default). USB CDC on that board caps at 57 KB/s; this path measured
# 517 KB/s device-side, so it is the only way to drive 64x64 at full rate.
STREAM_PORT = 5001


def configure_panel(name: str):
    """Select process-wide geometry before any renderer or source is built."""
    global WIDTH, HEIGHT, FRAME_BYTES, FRAME_HEADER, SIZES, VIDEO_BYTES
    WIDTH, HEIGHT = PANELS[name]
    FRAME_BYTES = WIDTH * HEIGHT * 2
    FRAME_HEADER = (
        MAGIC
        + FRAME_BYTES.to_bytes(2, "little")
        + (FRAME_BYTES ^ 0xFFFF).to_bytes(2, "little")
    )
    SIZES = {
        (WIDTH // scale) * (HEIGHT // scale):
            (WIDTH // scale, HEIGHT // scale, scale)
        for scale in (1, 2, 4)
    }
    VIDEO_BYTES = WIDTH * HEIGHT * 3


configure_panel("64x32")


def find_data_port(explicit: str | None) -> str:
    if explicit:
        return explicit
    candidates = []
    for p in list_ports.comports():
        blob = " ".join(filter(None, (p.device, p.description, p.interface or "")))
        if "usbmodem" not in p.device and "ACM" not in p.device:
            continue
        candidates.append((p, blob))
    # CircuitPython enumerates the data channel as the second CDC interface.
    for p, blob in candidates:
        if "CDC2" in blob or "data" in blob.lower():
            return p.device
    if len(candidates) == 2:
        # Fall back to the higher-numbered interface (console enumerates first).
        return sorted(c[0].device for c in candidates)[1]
    names = ", ".join(c[0].device for c in candidates) or "none found"
    sys.exit(
        f"cannot identify the usb_cdc data port (candidates: {names}); "
        "pass --port explicitly"
    )


def rgb888_to_frame(payload: bytes, cap: float = 1.0) -> tuple:
    """OPC RGB888 payload -> (native RGB565-LE frame, duty).

    `duty` is the frame's mean subpixel level, 0..1 — a linear proxy for panel
    current, because the panel's drive is duty-cycled per bit plane. The
    playlist GIFs sit at 0.06-0.22; real video measured 0.58-0.85, i.e. ~4x the
    current draw of anything this board had run before, straight off USB VBUS.
    `cap` scales a frame back to that mean duty (1.0 disables), which is a
    global dimmer that leaves dark scenes untouched.

    Returns (None, 0.0) for a payload whose pixel count is not a known size.
    """
    n = len(payload) // 3
    size = SIZES.get(n)
    if size is None:
        return None, 0.0
    w, h, scale = size
    px = np.frombuffer(payload, dtype=np.uint8, count=n * 3).reshape(h, w, 3)
    if scale > 1:
        # Nearest-neighbour (px.repeat) turns every source pixel into a hard
        # scale x scale block, which is what makes a 16x16 Chromatik fixture
        # read as Lego on a 64x64 panel. Bilinear cannot add detail that the
        # 1,000-pixel Free cap denied us, but these patterns are glows and
        # gradients, and those reconstruct far better smoothed than blocked.
        px = np.asarray(Image.fromarray(px).resize((WIDTH, HEIGHT),
                                                   Image.BILINEAR))
    duty = float(px.mean()) / 255.0
    if cap < 1.0 and duty > cap:
        px = (px * (cap / duty)).astype(np.uint8)
    r = px[:, :, 0].astype(np.uint16)
    g = px[:, :, 1].astype(np.uint16)
    b = px[:, :, 2].astype(np.uint16)
    rgb565 = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
    return rgb565.astype("<u2").tobytes(), duty


class LatestFrame:
    """Single-slot mailbox: writer overwrites, reader takes newest."""

    def __init__(self):
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self.dropped = 0

    def put(self, frame: bytes):
        with self._cond:
            if self._frame is not None:
                self.dropped += 1
            self._frame = frame
            self._cond.notify()

    def take(self, timeout: float = 1.0) -> bytes | None:
        with self._cond:
            if self._frame is None:
                self._cond.wait(timeout)
            frame, self._frame = self._frame, None
            return frame


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        r = sock.recv_into(view[got:], n - got)
        if r == 0:
            return None
        got += r
    return bytes(buf)


def opc_reader(listen: str, port: int, mailbox: LatestFrame, stats: dict,
               cap: float = 1.0):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((listen, port))
    srv.listen(1)
    print(f"[opc] listening on {listen}:{port}")
    while True:
        conn, addr = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        print(f"[opc] client connected: {addr[0]}:{addr[1]}")
        try:
            while True:
                head = recv_exact(conn, 4)
                if head is None:
                    break
                _channel, command, len_hi, len_lo = head
                length = (len_hi << 8) | len_lo
                payload = recv_exact(conn, length)
                if payload is None:
                    break
                if command != 0:  # only SET_PIXEL_COLORS
                    continue
                frame, duty = rgb888_to_frame(payload, cap)
                if frame is None:
                    stats["badsize"] = length // 3
                    continue
                stats["rx"] += 1
                stats["duty"] = duty
                mailbox.put(frame)
        finally:
            conn.close()
            print("[opc] client disconnected")


# Plasma loops every PLASMA_PERIOD: each wave's angular rate is an integer
# harmonic of 2*pi/PLASMA_PERIOD (4, 3, 2 -> 2.094, 1.571, 1.047 rad/s, within
# a few percent of the hand-tuned 2.1/1.7/1.0), so t and t+PERIOD render the
# same frame (float32 rounding aside: measured max delta 1/255 on one pixel,
# well under the panel's 4-bit output) and the GIF export needs no crossfade.
PLASMA_PERIOD = 12.0
_PLASMA_W = 2.0 * math.pi / PLASMA_PERIOD


def _plasma(xx, yy, t) -> np.ndarray:
    """Classic 3-wave plasma, float32 HxWx3 in 0..255."""
    v = (
        np.sin(xx / 7.0 + t * (4 * _PLASMA_W))
        + np.sin(yy / 4.0 - t * (3 * _PLASMA_W))
        + np.sin((xx + yy) / 9.0 + t * (2 * _PLASMA_W))
    )
    return np.dstack(
        (
            (np.sin(v * np.pi) + 1) * 127.5,
            (np.sin(v * np.pi + 2.1) + 1) * 127.5,
            (np.sin(v * np.pi + 4.2) + 1) * 127.5,
        )
    ).astype(np.float32)


_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Verdana Bold.ttf",
    "/System/Library/Fonts/Supplemental/Tahoma Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
)

# Text cycle: blur in -> hold sharp -> blur out -> background only.
TEXT_IN, TEXT_HOLD, TEXT_OUT, TEXT_GAP = 1.2, 2.5, 1.2, 1.1
TEXT_PERIOD = TEXT_IN + TEXT_HOLD + TEXT_OUT + TEXT_GAP
BLUR_RADII = (0.0, 0.6, 1.2, 2.0, 3.0, 4.5, 6.0)
TEXT_COLOR = np.array([255, 255, 235], dtype=np.float32)
MARQUEE_PX_PER_S = 22


def _find_font(size: int):
    for path in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _measure(font, text: str) -> tuple[int, int, tuple]:
    bbox = ImageDraw.Draw(Image.new("L", (1, 1))).textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1], bbox


def _build_text_levels(text: str) -> tuple[np.ndarray, int, bool]:
    """Render text once at every blur level.

    Returns (levels[L, HEIGHT, strip_w] float32 0..1, strip_w, static).
    Static & centered when it fits the panel; otherwise a marquee strip
    with a half-panel gap before the wrap.
    """
    font = None
    static = False
    for size in range(20, 9, -1):
        candidate = _find_font(size)
        tw, th, bbox = _measure(candidate, text)
        if tw <= WIDTH - 2 and th <= HEIGHT - 2:
            font, static = candidate, True
            break
    if font is None:
        font = _find_font(14)
        tw, th, bbox = _measure(font, text)
    strip_w = WIDTH if static else tw + WIDTH // 2
    img = Image.new("L", (strip_w, HEIGHT), 0)
    draw = ImageDraw.Draw(img)
    x = ((strip_w - tw) // 2 if static else 0) - bbox[0]
    y = (HEIGHT - th) // 2 - bbox[1]
    draw.text((x, y), text, fill=255, font=font)
    levels = []
    for radius in BLUR_RADII:
        blurred = img if radius == 0 else img.filter(ImageFilter.GaussianBlur(radius))
        a = np.asarray(blurred, dtype=np.float32) / 255.0
        peak = a.max()
        if peak > 0:
            a /= peak  # keep mid-blur glow visible; fade is alpha's job
        levels.append(a)
    return np.stack(levels), strip_w, static


def _text_phase(tc: float) -> tuple[float, float]:
    """Cycle position -> (sharpness, alpha), both 0..1 cosine-eased."""
    if tc < TEXT_IN:
        k = tc / TEXT_IN
    elif tc < TEXT_IN + TEXT_HOLD:
        k = 1.0
    elif tc < TEXT_IN + TEXT_HOLD + TEXT_OUT:
        k = 1.0 - (tc - TEXT_IN - TEXT_HOLD) / TEXT_OUT
    else:
        return 0.0, 0.0
    eased = 0.5 - 0.5 * math.cos(math.pi * k)
    return eased, eased


def _loop_lcm(a: float, b: float) -> float:
    """Smallest period containing whole numbers of both a and b."""
    fa = Fraction(a).limit_denominator(1000)
    fb = Fraction(b).limit_denominator(1000)
    return float(
        Fraction(
            math.lcm(fa.numerator, fb.numerator),
            math.gcd(fa.denominator, fb.denominator),
        )
    )


SWEEP_PX_PER_S = 32  # crosses the 64px panel in exactly 2s
SWEEP_PERIOD = WIDTH / SWEEP_PX_PER_S  # divides the 6s text cycle -> exact loop


def _make_sweep(level: float, trail: float):
    """Single bright column marching right, with a dim one-pixel trail."""

    def render(t):
        col = int(t * SWEEP_PX_PER_S) % WIDTH
        px = np.zeros((HEIGHT, WIDTH, 3), dtype=np.float32)
        px[:, col] = level
        px[:, (col - 1) % WIDTH] = trail
        return px

    return render


# Particles: a drifting swarm on black, in the spirit of the Chromatik
# project's Sparkles channel. Every particle moves in a straight line with a
# perpendicular wobble and a brightness pulse, and each of those motions
# completes a whole number of cycles per PARTICLE_PERIOD, so the loop is exact
# with no crossfade and no trail buffer: each glow is stretched along its own
# direction of travel instead, which is what reads as motion on the panel.
PARTICLE_PERIOD = 6.0  # matches the text cycle, so captions loop with it
PARTICLE_COUNT = 32
PARTICLE_SIGMA = (0.55, 1.1)  # glow radius across travel, pixels
PARTICLE_STRETCH = (2.0, 3.6)  # how many times longer the glow is along travel
PARTICLE_WOBBLE = 2.6  # peak perpendicular excursion, pixels
PARTICLE_CORE = np.array([255.0, 246.0, 228.0], dtype=np.float32)
PARTICLE_GLOW = np.array([255.0, 138.0, 40.0], dtype=np.float32)


def _make_particles(level: float = 1.0):
    """Drifting particle swarm: (render(t) -> HxWx3 float32 0..255, period).

    Positions wrap on the panel torus, so a particle leaving the right edge
    glows back in on the left instead of popping.
    """
    rng = np.random.default_rng(7)
    n = PARTICLE_COUNT
    x0 = rng.uniform(0, WIDTH, n).astype(np.float32)
    y0 = rng.uniform(0, HEIGHT, n).astype(np.float32)
    # Whole-panel crossings per loop: integer counts keep the wrap seamless.
    vx = (rng.choice([-2, -1, 1, 2], n) * WIDTH / PARTICLE_PERIOD).astype(np.float32)
    vy = (rng.choice([-1, 0, 0, 1], n) * HEIGHT / PARTICLE_PERIOD).astype(np.float32)
    speed = np.hypot(vx, vy)
    ux, uy = vx / speed, vy / speed  # along travel
    nx, ny = -uy, ux  # across travel, also the wobble axis
    wobble_k = rng.choice([1, 2], n).astype(np.float32)  # cycles per loop
    wobble_phase = rng.uniform(0, 2 * np.pi, n).astype(np.float32)
    pulse_k = rng.choice([1, 2, 3], n).astype(np.float32)
    pulse_phase = rng.uniform(0, 2 * np.pi, n).astype(np.float32)
    weight = rng.uniform(0.55, 1.0, n).astype(np.float32)
    sigma = rng.uniform(*PARTICLE_SIGMA, n).astype(np.float32)
    stretch = rng.uniform(*PARTICLE_STRETCH, n).astype(np.float32)
    inv_across = 1.0 / (2.0 * sigma * sigma)
    inv_along = inv_across / (stretch * stretch)

    yy = np.arange(HEIGHT, dtype=np.float32)[:, None, None]
    xx = np.arange(WIDTH, dtype=np.float32)[None, :, None]

    def render(t):
        w = np.sin(wobble_k * 2.0 * np.pi * t / PARTICLE_PERIOD + wobble_phase)
        cx = (x0 + vx * t + PARTICLE_WOBBLE * w * nx) % WIDTH
        cy = (y0 + vy * t + PARTICLE_WOBBLE * w * ny) % HEIGHT
        # Signed toroidal deltas: wrap on both axes so edge crossings stay
        # smooth and the streak keeps its orientation across the seam.
        dx = (xx - cx + WIDTH * 0.5) % WIDTH - WIDTH * 0.5
        dy = (yy - cy + HEIGHT * 0.5) % HEIGHT - HEIGHT * 0.5
        along = dx * ux + dy * uy
        across = dx * nx + dy * ny
        glow = np.exp(-(along * along * inv_along + across * across * inv_across))
        pulse = 0.65 + 0.35 * np.sin(
            pulse_k * 2.0 * np.pi * t / PARTICLE_PERIOD + pulse_phase
        )
        soft = (glow * (weight * pulse)).sum(axis=2)[:, :, None]
        # Warm halo plus a hot core where a particle actually sits.
        hot = np.clip(soft - 0.55, 0.0, None) / 0.45
        out = soft * PARTICLE_GLOW + hot * PARTICLE_CORE
        np.clip(out, 0.0, 255.0, out=out)
        return out * level if level != 1.0 else out

    return render, PARTICLE_PERIOD


def _make_fire():
    """Doom-style fire: heat propagates upward with random decay and lateral
    wander; palette runs black -> red -> orange -> yellow -> white.

    render(t) ignores t: the simulation advances one step per call, so frames
    must be pulled in order (which both the streamer and the export do).
    """
    rng = np.random.default_rng()
    heat = np.zeros((HEIGHT + 1, WIDTH), dtype=np.int16)
    stops = [0.0, 0.25, 0.55, 0.85, 1.0]
    ramp = np.linspace(0.0, 1.0, 256)
    palette = np.stack(
        [
            np.interp(ramp, stops, [0, 160, 255, 255, 255]),
            np.interp(ramp, stops, [0, 20, 110, 210, 255]),
            np.interp(ramp, stops, [0, 0, 10, 60, 220]),
        ],
        axis=1,
    ).astype(np.uint8)
    row_idx = np.arange(HEIGHT)[:, None]
    col_base = np.arange(WIDTH)[None, :]

    def render(t):
        heat[HEIGHT] = rng.integers(170, 256, WIDTH)  # flickering fuel row
        shift = rng.integers(-1, 2, (HEIGHT, WIDTH))
        decay = rng.integers(0, 14, (HEIGHT, WIDTH), dtype=np.int16)
        src = heat[1:][row_idx, (col_base + shift) % WIDTH]
        np.clip(src - decay, 0, 255, out=heat[:HEIGHT])
        return palette[heat[:HEIGHT].astype(np.uint8)]

    return render


def _make_background(bg: str, xx, yy):
    """Text backdrop: (render(t) -> HxWx3 float32, loop_seconds or None).

    Dimmed so the caption stays legible on top.
    """
    if bg == "sweep":
        return _make_sweep(110.0, 30.0), SWEEP_PERIOD
    if bg == "fire":
        fire = _make_fire()
        return lambda t: fire(t).astype(np.float32) * 0.5, None
    if bg == "particles":
        return _make_particles(0.75)
    return lambda t: _plasma(xx, yy, t) * 0.35, PLASMA_PERIOD


def make_test_renderer(pattern: str, text: str = "", bg: str = "plasma"):
    """Build a frame renderer: (render(t) -> HxWx3 uint8, loop_seconds).

    loop_seconds is the exact period after which the animation repeats
    seamlessly, or None for stochastic/aperiodic patterns (fire, marquee
    text), which the GIF export instead wraps with a crossfade.
    """
    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH].astype(np.float32)

    if pattern == "sweep":
        sweep = _make_sweep(255.0, 60.0)
        return lambda t: sweep(t).astype(np.uint8), SWEEP_PERIOD

    if pattern == "fire":
        return _make_fire(), None

    if pattern == "particles":
        particles, period = _make_particles()
        return lambda t: particles(t).astype(np.uint8), period

    if pattern == "text":
        text_levels, text_strip_w, text_static = _build_text_levels(text)
        text_cols = np.arange(WIDTH)
        backdrop, bg_period = _make_background(bg, xx, yy)
        print(
            "[test] text %r over %s: %s, strip %dpx"
            % (text, bg, "static" if text_static else "marquee", text_strip_w)
        )

        def render(t):
            base = backdrop(t)
            sharp, alpha = _text_phase(t % TEXT_PERIOD)
            if alpha > 0.0:
                xoff = 0 if text_static else int(t * MARQUEE_PX_PER_S) % text_strip_w
                cols = (text_cols + xoff) % text_strip_w
                level = round((1.0 - sharp) * (len(BLUR_RADII) - 1))
                a = (text_levels[level][:, cols] * alpha)[:, :, None]
                base = base * (1.0 - a) + TEXT_COLOR * a
            return base.astype(np.uint8)

        # Text cycle and background both loop -> the combination loops on their
        # lcm (sweep: 2s into 6s; plasma: 6s and 12s -> 12s). Fire is
        # stochastic and a marquee's scroll period is arbitrary: aperiodic.
        loops = text_static and bg_period is not None
        return render, _loop_lcm(TEXT_PERIOD, bg_period) if loops else None

    def render(t):  # plasma
        return _plasma(xx, yy, t).astype(np.uint8)

    return render, PLASMA_PERIOD


# ---- video -----------------------------------------------------------------
# ffmpeg owns the hard parts: container, codec, frame-rate conversion and the
# scale to the selected panel. Area resampling preserves thin bright features
# during large reductions better than the default bicubic filter. Output is
# rgb24 at native panel size, the same shape the test renderers produce.
# Set by configure_panel(); kept global because VideoSource runs per process.
VIDEO_BYTES = WIDTH * HEIGHT * 3
# Suffixes ffmpeg opens itself; any other http(s) source goes through yt-dlp.
DIRECT_SUFFIXES = (".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ts",
                   ".mpg", ".mpeg", ".gif", ".m3u8", ".mpd")
# 720p already carries 450x the panel's pixel count; larger only costs
# bandwidth and decode time.
MAX_HEIGHT = 720
# AV1 counts as decodable only with a software decoder: this ffmpeg lists a
# bare `av1` entry that is hwaccel-only and dies on this Mac with "Your
# platform doesn't support hardware accelerated AV1 decoding", and YouTube's
# best <=720p stream is AV1 — an unconstrained selector spews "Missing
# Sequence Header" forever instead of failing.
AV1_DECODERS = ("libdav1d", "libaom-av1")
# No frame within this many seconds: the source is dead or wedged. ffmpeg does
# not always exit in that case (see AV1 above), so the read side has to be the
# one that gives up. Startup gets its own, larger budget: a seek into an http
# source costs a range request plus a decoder warm-up, and 20 s was measured
# too tight for `--video-start 300` on YouTube.
FIRST_FRAME_S = 45.0
STALL_S = 20.0
# Extractors rot fast: the yt-dlp on PATH here (2025.09.26) failed every
# YouTube URL with "The page needs to be reloaded" on 2026-08-17, where
# 2026.07.04 resolved them instantly. uv is already required to run this
# script, so a failed resolve retries once with a throwaway current yt-dlp
# rather than blaming the URL.
YTDLP_FALLBACK = ["uvx", "--quiet", "yt-dlp@latest"]
# A CDN that stalls mid-stream must not end playback silently; only valid for
# http inputs, so these are appended per-input, not unconditionally.
HTTP_OPTS = ["-reconnect", "1", "-reconnect_streamed", "1",
             "-reconnect_delay_max", "5"]


@functools.lru_cache(maxsize=1)
def _ffmpeg_version() -> str:
    got = subprocess.run(["ffmpeg", "-hide_banner", "-version"],
                         capture_output=True, text=True)
    first = got.stdout.splitlines()[:1]
    return first[0].split(" Copyright")[0] if first else "version unknown"


@functools.lru_cache(maxsize=1)
def _ffmpeg_decoders() -> frozenset:
    """Video decoder names this ffmpeg build lists."""
    got = subprocess.run(["ffmpeg", "-hide_banner", "-decoders"],
                         capture_output=True, text=True)
    names = set()
    for line in got.stdout.splitlines():
        parts = line.split()
        # " V....D av1   Alliance for Open Media AV1"; the legend rows that
        # open the listing have "=" in the name column.
        if len(parts) >= 3 and parts[0].startswith("V") and parts[1] != "=":
            names.add(parts[1])
    return frozenset(names)


@functools.lru_cache(maxsize=1)
def _ytdlp_format() -> str:
    """Format selector preferring codecs this ffmpeg can actually decode."""
    have = _ffmpeg_decoders()
    prefs = []
    if "h264" in have:
        prefs.append(f"bv*[height<={MAX_HEIGHT}][vcodec^=avc1]")
    if "vp9" in have or "libvpx-vp9" in have:
        prefs.append(f"bv*[height<={MAX_HEIGHT}][vcodec^=vp9]")
    if any(dec in have for dec in AV1_DECODERS):
        prefs.append(f"bv*[height<={MAX_HEIGHT}][vcodec^=av01]")
    prefs += [f"b[height<={MAX_HEIGHT}]", "b"]
    return "/".join(prefs)


@functools.lru_cache(maxsize=1)
def _ffmpeg_filters() -> frozenset:
    """Filter names this ffmpeg build actually has.

    A missing filter aborts the whole graph, and the GPL-only colour filters
    are absent from LGPL builds — the ffmpeg 6.1.1 on PATH here has no `eq` —
    so the punch chain is assembled from what is present.
    """
    got = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                         capture_output=True, text=True)
    names = set()
    for line in got.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "->" in parts[2]:
            names.add(parts[1])
    return frozenset(names)


def _punch_chain() -> list[str]:
    """Contrast/saturation boost plus edge restore, for --video-punch."""
    have = _ffmpeg_filters()
    chain = []
    if "eq" in have:
        chain.append("eq=contrast=1.25:saturation=1.45:gamma=0.92")
    else:
        # colorlevels pulls the black and white points inward, which is the
        # midtone stretch eq's contrast does; hue carries the saturation.
        if "colorlevels" in have:
            chain.append("colorlevels=rimin=0.05:gimin=0.05:bimin=0.05"
                         ":rimax=0.92:gimax=0.92:bimax=0.92")
        if "hue" in have:
            chain.append("hue=s=1.45")
    if "unsharp" in have:
        chain.append("unsharp=3:3:0.7")
    elif "convolution" in have:
        sharpen = "0 -1 0 -1 5 -1 0 -1 0"  # sums to 1, so no rescale needed
        chain.append(f"convolution={sharpen}:{sharpen}:{sharpen}:{sharpen}")
    if not chain:
        print("[video] --video-punch: this ffmpeg has none of the colour "
              "filters it needs; playing the source unmodified")
    return chain


def _video_filter(fps: float, fit: str, punch: bool) -> str:
    if fit == "cover":
        fitter = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase"
                  f":flags=area,crop={WIDTH}:{HEIGHT}")
    elif fit == "stretch":
        fitter = f"scale={WIDTH}:{HEIGHT}:flags=area"
    else:
        fitter = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease"
                  f":flags=area,pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2")
    chain = [f"fps={fps:g}", fitter]
    if punch:
        # Four-bit matrix output makes mid-tones muddy; contrast, saturation,
        # and light sharpening restore edges lost in the area reduction.
        chain += _punch_chain()
    return ",".join(chain)


def _drain(stream, tag: str, sink: deque, limit: int = 6):
    """Echo a child's stderr, capped.

    A wedged decoder repeats one error per packet — an unusable AV1 stream
    produced 79k lines in five minutes here — so only the first `limit` lines
    are printed; the ring buffer keeps the latest for the failure report.
    """
    shown = suppressed = 0
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip()
        if not line:
            continue
        sink.append(line)
        if shown < limit:
            shown += 1
            print(f"[{tag}] {line}")
        else:
            suppressed += 1
    if suppressed:
        print(f"[{tag}] … {suppressed} more messages suppressed")


def _last_line(text: str) -> str:
    return (text.strip().splitlines() or ["no error output"])[-1]


def _header_map(raw: str) -> dict:
    """yt-dlp's `%(http_headers)j` as a dict, or empty when unparseable."""
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def _header_opts(headers: dict) -> list[str]:
    """ffmpeg args carrying yt-dlp's HTTP headers for a resolved media URL.

    YouTube mints CDN URLs against the client that asked for them: fetching one
    without that User-Agent times out silently (measured — ffmpeg sat on a
    googlevideo TCP connect until it gave up).
    """
    rest = dict(headers)
    opts = []
    # ffmpeg always sends a User-Agent, so this one has to replace it rather
    # than be appended as a second copy.
    agent = rest.pop("User-Agent", None)
    if agent:
        opts += ["-user_agent", agent]
    joined = "".join(f"{k}: {v}\r\n" for k, v in rest.items())
    if joined:
        opts += ["-headers", joined]
    return opts


class VideoSource:
    """Native-size rgb24 frames decoded from a file, stream URL, or video page.

    Local paths and direct media URLs go straight into ffmpeg, which can seek
    them and loop them in-process (`-stream_loop -1`).

    A page URL (YouTube et al) is **streamed through yt-dlp** by default:
    `yt-dlp -o - | ffmpeg -i pipe:0`. Handing ffmpeg the extractor-resolved CDN
    URL is faster to seek but no longer works on YouTube — measured 2026-08-17,
    a freshly resolved `itag=298` URL returned 403 to ffmpeg *and* to curl,
    with any header set or none, while yt-dlp's own fetch of the same video
    streamed fine. `--video-direct` asks for that path anyway (other sites, and
    it keeps `-stream_loop`); zero frames from it falls back to the pipe.
    """

    def __init__(self, src: str, fps: float, fit: str = "contain",
                 punch: bool = False, start: float = 0.0, loop: bool = False,
                 fmt: str | None = None, ytdlp: str | None = None,
                 direct: bool = False):
        binary = shutil.which("ffmpeg")
        if binary is None:
            sys.exit("--video needs ffmpeg on PATH (brew install ffmpeg)")
        # Which ffmpeg matters and is not obvious: this machine has an asdf
        # 6.1.1 (LGPL: no eq filter, no libdav1d) and a Homebrew 9.0.1 that has
        # both, and PATH order differs between a shell and a launched service.
        print(f"[video] {binary} {_ffmpeg_version()}")
        self.src = src
        self.filter = _video_filter(fps, fit, punch)
        self.start = start
        self.loop = loop
        self.fmt = fmt or _ytdlp_format()
        self.ytdlp = shlex.split(ytdlp) if ytdlp else None
        self.direct = direct
        self._buf = bytearray(VIDEO_BYTES)
        self.headers: list[str] = []
        self.base: list[str] | None = None
        self.feed_cmd: list[str] | None = None
        self.piping = False
        self.input = self._resolve(src)
        self._spawn()

    @property
    def seekable(self) -> bool:
        return not self.piping

    def _ytdlp_base(self) -> list[str]:
        if self.ytdlp:
            return self.ytdlp
        if shutil.which("yt-dlp"):
            return ["yt-dlp"]
        if shutil.which("uvx") is None:
            sys.exit(f"--video: {self.src} is a page URL and needs yt-dlp "
                     f"(brew install yt-dlp) or uv")
        return YTDLP_FALLBACK

    @staticmethod
    def _ytdlp_version(base: list[str]) -> str:
        """The resolver's version, printed because it is the usual suspect.

        `yt-dlp` on PATH is not necessarily the one that was just installed:
        an asdf shim resolved to 2025.09.26 from the repo root and to 2026.07.04
        inside matrix-stream/, from two different .tool-versions files.
        """
        got = subprocess.run([*base, "--version"], capture_output=True,
                             text=True)
        return got.stdout.strip() or "version unknown"

    def _ytdlp_resolve(self, base: list[str]):
        return subprocess.run(
            [*base, "--quiet", "--no-warnings", "-f", self.fmt,
             "--print", "%(url)s", "--print", "%(http_headers)j", self.src],
            capture_output=True, text=True,
        )

    def _feed_cmd(self, base: list[str]) -> list[str]:
        # No --download-sections: yt-dlp cuts with its own ffmpeg and, writing
        # to stdout, produced a stream ours could not open ("ffmpeg exited with
        # code 8" -> "Invalid data found") at some offsets and not others —
        # measured failing at 60 s and 240 s, working at 30 s and 120 s on the
        # same video. Seeking is done on our side instead.
        return [*base, "--quiet", "--no-warnings", "-f", self.fmt, "-o", "-",
                self.src]

    def _can_escalate(self) -> bool:
        """True if a current yt-dlp is still worth trying.

        An explicit --video-ytdlp is respected as given; nothing is silently
        substituted for it.
        """
        return (self.ytdlp is None and self.base != YTDLP_FALLBACK
                and shutil.which("uvx") is not None)

    def _resolve(self, src: str) -> str:
        """The ffmpeg input for src; sets self.headers/feed_cmd/piping."""
        if not src.startswith(("http://", "https://")):
            if not os.path.exists(src):
                sys.exit(f"--video: no such file: {src}")
            return src
        if os.path.splitext(src.split("?", 1)[0])[1].lower() in DIRECT_SUFFIXES:
            return src
        base = self._ytdlp_base()
        version = self._ytdlp_version(base)
        self.base = base
        self.feed_cmd = self._feed_cmd(base)
        if not self.direct:
            # Default: yt-dlp fetches. It is the only client YouTube still
            # serves, and this skips a whole extraction round trip.
            print(f"[video] streaming {src} through {' '.join(base)} "
                  f"{version} ({self.fmt})")
            self.piping = True
            return "pipe:0"
        print(f"[video] resolving {src} with {' '.join(base)} {version} "
              f"({self.fmt}) — --video-direct")
        got = self._ytdlp_resolve(base)
        if got.returncode and base != YTDLP_FALLBACK and self.ytdlp is None \
                and shutil.which("uvx"):
            print(f"[video] {base[0]} {version} failed "
                  f"({_last_line(got.stderr)}); retrying with a current yt-dlp")
            base = YTDLP_FALLBACK
            self.base = base
            self.feed_cmd = self._feed_cmd(base)
            got = self._ytdlp_resolve(base)
        if got.returncode:
            sys.exit(f"--video: yt-dlp cannot read {src}: "
                     f"{_last_line(got.stderr)}")
        lines = got.stdout.splitlines()
        url = lines[0].strip() if lines else ""
        if not url.startswith("http"):
            print("[video] no single stream URL for that format; piping instead")
            self.piping = True
            return "pipe:0"
        self.headers = _header_opts(_header_map(lines[1] if len(lines) > 1
                                                else ""))
        return url

    def _spawn(self):
        self.errs = deque(maxlen=4)
        self.delivered = 0
        self.stalled = False
        self.feed = None
        stdin = None
        if self.piping:
            self.feed = subprocess.Popen(self.feed_cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
            threading.Thread(target=_drain, daemon=True,
                             args=(self.feed.stderr, "yt-dlp", self.errs)).start()
            stdin = self.feed.stdout
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
        if stdin is None:
            cmd.append("-nostdin")
        if self.loop and not self.piping:
            cmd += ["-stream_loop", "-1"]
        if self.input.startswith("http"):
            cmd += HTTP_OPTS + self.headers
        if self.start:
            # On a pipe this is a decode-and-discard: unavoidable, and still
            # more reliable than making yt-dlp cut the stream.
            cmd += ["-ss", f"{self.start:g}"]
        cmd += ["-i", self.input, "-an", "-sn", "-dn", "-vf", self.filter,
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
        # bufsize=0: an unbuffered stdout lets select() below see readiness
        # honestly, so a wedged decoder cannot park the reader forever.
        self.proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0)
        if stdin is not None:
            stdin.close()  # ffmpeg owns the read end; holding it hides EOF
        threading.Thread(target=_drain, daemon=True,
                         args=(self.proc.stderr, "ffmpeg", self.errs)).start()

    def read(self) -> bytearray | None:
        """One full frame, or None at end of stream or after a stall.

        The returned buffer is reused on the next call: callers convert or copy
        before reading again (rgb888_to_frame and the GIF export both do).
        """
        out = self.proc.stdout
        view = memoryview(self._buf)
        budget = STALL_S if self.delivered else FIRST_FRAME_S
        got = 0
        while got < VIDEO_BYTES:
            if not select.select([out], [], [], budget)[0]:
                self.stalled = True
                print(f"[video] no frame for {budget:g}s; abandoning this "
                      f"attempt")
                return None
            n = out.readinto(view[got:])
            if not n:
                return None
            got += n
        return self._buf

    def frames(self):
        """Yield frames until the source ends; with loop=True, forever."""
        while True:
            frame = self.read()
            if frame is not None:
                self.delivered += 1
                yield frame
                continue
            code = self.close()
            why = "; ".join(self.errs) or f"exit {code}"
            # A stall means ffmpeg was alive and fetching, just too slowly:
            # re-requesting the same CDN object through yt-dlp made it worse
            # (measured: 403, then a partial file), so only a hard failure
            # escalates. A stall exits and lets run-bridge.sh start over with
            # freshly resolved URLs.
            if (not self.delivered and not self.piping and self.feed_cmd
                    and not self.stalled):
                if self._can_escalate():
                    # A stale yt-dlp resolves URLs the CDN then rejects
                    # (measured: 403 from googlevideo), so escalate the
                    # downloader, not just the transport.
                    self.base = YTDLP_FALLBACK
                    self.feed_cmd = self._feed_cmd(self.base)
                print(f"[video] direct fetch produced no frames ({why}); "
                      f"retrying through {' '.join(self.base)}")
                self.piping = True
                self.input = "pipe:0"
                self.headers = []
                self._spawn()
                continue
            if not self.loop or not self.piping:
                if code:
                    print(f"[video] ffmpeg exited {code}: {why}")
                return
            if self.delivered:
                # Mid-playback end on a piped source. We cannot tell a truncated
                # fetch from a real EOF here, so say so instead of silently
                # replaying frame 0 - which is what the restart looks like from
                # the panel, and what cost a debugging session on 2026-09-02
                # (yt-dlp hit HTTP 403 ~85 s in, every time).
                print(f"[video] source ended after {self.delivered} frames "
                      f"({why}); restarting from the beginning. If this was "
                      f"mid-playback, the URL was throttled or expired - fetch "
                      f"the file once and stream that instead:\n"
                      f"  uvx yt-dlp -f 'bv*[height<=480]' -o /tmp/clip.mp4 URL")
                self.delivered = 0
            self._spawn()  # unseekable: loop by refetching from the top

    def close(self) -> int:
        """Stop the child processes; returns ffmpeg's exit code."""
        for proc in (self.proc, self.feed):
            if proc is None:
                continue
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self.proc.stdout.close()
        return self.proc.returncode or 0


def _write_gif(path: str, px: list, fps: float, colors: int, wrap: str):
    duration_ms = 1000.0 / fps
    if abs(duration_ms - round(duration_ms / 10) * 10) > 1e-6:
        print(f"[gif] note: GIF timing is centisecond-quantized; "
              f"prefer --fps 10/20/25/50 (got {fps})")
    frames = [
        Image.fromarray(f.astype(np.uint8), "RGB").convert(
            "P", palette=Image.Palette.ADAPTIVE, colors=colors
        )
        for f in px
    ]
    frames[0].save(
        path,
        save_all=True,
        append_images=frames[1:],
        duration=round(duration_ms),
        loop=0,
        optimize=True,
    )
    print(f"[gif] wrote {path}: {len(px)} frames @ {fps:g} fps, {colors} colors "
          f"({len(px) / fps:g}s, {wrap}), {os.path.getsize(path) / 1024:.0f} KB")


def export_gif(path: str, pattern: str, text: str, bg: str, fps: float,
               seconds: float | None, crossfade: float = 0.5,
               colors: int = 256):
    """Render one loop of a test pattern to an animated GIF.

    Periodic patterns (sweep, plasma, static text) render exactly one period,
    so the wrap is bit-exact. Aperiodic ones (fire, marquee text) render
    `seconds` and crossfade the tail into pre-roll frames that lead into
    frame 0, which hides the seam in the motion.
    """
    render, loop_s = make_test_renderer(pattern, text, bg)
    exact = seconds is None and loop_s is not None
    total_s = seconds or loop_s or 6.0
    n = max(1, round(total_s * fps))
    # Pre-roll: xf frames rendered before the loop body, whose natural
    # successor is body frame 0; the body's last xf frames fade into them.
    xf = 0 if exact else min(round(crossfade * fps), n // 2)
    raw = [render(i / fps).astype(np.float32) for i in range(n + xf)]
    px = raw[xf:]
    for k in range(xf):
        w = (k + 1) / xf
        j = n - xf + k
        px[j] = px[j] * (1.0 - w) + raw[k] * w
    _write_gif(path, px, fps, colors, "exact loop" if exact else (
        f"{xf}-frame crossfade wrap" if xf else "hard seam at wrap"))


def export_video_gif(path: str, source: VideoSource, fps: float, seconds: float,
                     crossfade: float = 0.5, colors: int = 256):
    """Bake `seconds` of a video into a GIF for the device's flash playlist.

    Footage has no natural loop, so the tail fades into the opening frames —
    the device repeats the file forever and would otherwise hard-cut.
    """
    limit = max(1, round(seconds * fps))
    raw = []
    for frame in source.frames():
        raw.append(np.frombuffer(frame, dtype=np.uint8)
                   .reshape(HEIGHT, WIDTH, 3).astype(np.float32))
        if len(raw) >= limit:
            break
    source.close()
    if not raw:
        sys.exit("--gif: the video decoded no frames")
    n = len(raw)
    xf = min(round(crossfade * fps), n // 2) if crossfade > 0 else 0
    for k in range(xf):
        w = (k + 1) / (xf + 1)
        raw[n - xf + k] = raw[n - xf + k] * (1.0 - w) + raw[k] * w
    _write_gif(path, raw, fps, colors,
               f"{xf}-frame crossfade wrap" if xf else "hard seam at wrap")


def test_generator(pattern: str, fps: float, mailbox: LatestFrame, stats: dict,
                   text: str = "", bg: str = "plasma", cap: float = 1.0):
    render, _ = make_test_renderer(pattern, text, bg)
    print(f"[test] generating '{pattern}' at {fps} fps")
    t0 = time.monotonic()
    period = 1.0 / fps
    next_t = t0
    while True:
        t = time.monotonic() - t0
        px = render(t)
        frame, duty = rgb888_to_frame(px.tobytes(), cap)
        stats["rx"] += 1
        stats["duty"] = duty
        mailbox.put(frame)
        next_t += period
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()  # fell behind; resynchronize, don't burst


def video_generator(source: VideoSource, fps: float, mailbox: LatestFrame,
                    stats: dict, done: threading.Event, cap: float = 1.0):
    """Pace decoded frames into the mailbox at fps.

    Pacing here instead of with ffmpeg's -re makes the OS pipe the flow
    control: decoding to matrix resolution is far faster than realtime, so
    ffmpeg blocks on a full pipe and the mailbox never has to drop a frame.
    """
    period = 1.0 / fps
    next_t = time.monotonic()
    for frame in source.frames():
        frame, duty = rgb888_to_frame(frame, cap)
        stats["rx"] += 1
        stats["played"] += 1
        stats["duty"] = duty
        mailbox.put(frame)
        next_t += period
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()  # fell behind; resynchronize, don't burst
    print("[video] end of source")
    done.set()


class SerialSink:
    """usb_cdc.data, the transport both boards share."""

    transport = "serial"

    def __init__(self, dev: str):
        self.name = dev
        try:
            # exclusive=True sets TIOCEXCL: a second bridge is refused instead
            # of interleaving frames into the same port. Two writers at 30 fps
            # each exceed the link's measured ~205 KB/s, the device counts the
            # sum (observed: rx 46 fps for two 30 fps senders), and the board
            # dropped off USB entirely during one such overlap.
            self.ser = serial.Serial(dev, baudrate=115200, write_timeout=5,
                                     exclusive=True)
        except serial.SerialException as err:
            sys.exit(f"[serial] cannot open {dev}: {err}\n"
                     f"[serial] another bridge already owns it? "
                     f"pgrep -fl bridge.py")
        # Flush pad: a device desynced by a mid-frame interruption scans past
        # zeros (which cannot contain the magic) and locks onto the next header.
        self.ser.write(b"\x00" * 8192)

    def write(self, data: bytes) -> bool:
        self.ser.write(data)
        return True

    def close(self) -> None:
        self.ser.close()


class TcpSink:
    """The S3's frame port. The board listens; we connect.

    Reconnects on purpose. The device hands the panel back to its gif
    carousel after 3 s of silence (IDLE_S in boards/matrixportal-s3/code.py) and closes
    the client, so any gap in the source costs a reconnect rather than a dead
    bridge - a paused Chromatik must not need the bridge restarted. Frames
    that arrive while the link is down are dropped, which is the same
    realtime contract the mailbox already applies.
    """

    transport = "tcp"
    RETRY_S = 1.0  # between reconnect attempts
    GIVEUP_S = 30.0  # down this long: exit non-zero and let run-bridge.sh retry

    def __init__(self, host: str, port: int):
        self.host, self.port = host, port
        self.name = f"{host}:{port}"
        self.sock: socket.socket | None = None
        self.reconnects = 0
        self._down_since = 0.0
        self._next_try = 0.0
        try:
            self._open()
        except OSError as err:
            sys.exit(f"[tcp] cannot reach {self.name}: {err}\n"
                     f"[tcp] is the board up and listening? "
                     f"curl -m 4 -s http://{host}/cp/version.json")

    def _open(self) -> None:
        sk = socket.create_connection((self.host, self.port), timeout=5)
        # Every write is a whole frame, so Nagle would only add latency.
        sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # A wedged device must surface as an error, never as a hung writer.
        sk.settimeout(5)
        # Same 8 KB zero pad as the serial path. Strictly unnecessary on a
        # fresh connection - the device's read loop starts at a boundary - but
        # 16 ms of link time removes a whole class of "did it keep partial
        # state" reasoning after a mid-frame drop.
        sk.sendall(b"\x00" * 8192)
        self.sock = sk

    def _mark_down(self, err: OSError) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        now = time.monotonic()
        if not self._down_since:
            self._down_since = now
            print(f"[tcp] {self.name} dropped ({err}); reconnecting")
        self._next_try = now + self.RETRY_S

    def write(self, data: bytes) -> bool:
        """True when the bytes actually went to the board.

        The return value is load-bearing: main() must not count a frame it
        only attempted. While this sink was reconnecting it swallowed every
        frame and still let `out` report a healthy 30 fps, which hid a board
        that had been sitting at a stopped REPL for 30 s (2026-09-02).
        """
        if self.sock is None:
            now = time.monotonic()
            if now < self._next_try:
                return False  # dropped: the next frame retries
            try:
                self._open()
            except OSError as err:
                self._next_try = now + self.RETRY_S
                if now - self._down_since > self.GIVEUP_S:
                    raise ConnectionError(
                        f"{self.name} unreachable for "
                        f"{self.GIVEUP_S:.0f}s: {err}") from err
                return False
            self.reconnects += 1
            self._down_since = 0.0
            print(f"[tcp] {self.name} back (reconnect {self.reconnects})")
        try:
            self.sock.sendall(data)
        except OSError as err:
            self._mark_down(err)
            return False
        return True

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", help="usb_cdc data serial port (auto-detect if omitted)")
    ap.add_argument("--tcp", metavar="HOST[:PORT]",
                    help="stream to a listening MatrixPortal S3 over TCP "
                         f"instead of USB serial (default port {STREAM_PORT}); "
                         "~9x the USB CDC rate, so it is what 64x64 needs")
    ap.add_argument("--panel", choices=PANELS, default="64x32",
                    help="target panel geometry (default: 64x32)")
    ap.add_argument("--listen", default="127.0.0.1", help="OPC bind address")
    ap.add_argument("--opc-port", type=int, default=7890, help="OPC TCP port")
    ap.add_argument("--test", nargs="?", const="plasma",
                    choices=["plasma", "sweep", "fire", "particles", "text"],
                    help="generate a test animation instead of serving OPC")
    ap.add_argument("--text", default="LAST CALL",
                    help="caption for --test text (blurs in and out)")
    ap.add_argument("--bg", default="plasma",
                    choices=["plasma", "sweep", "fire", "particles"],
                    help="background for --test text")
    ap.add_argument("--fps", type=float, default=30.0,
                    help="test/video frame rate")
    ap.add_argument("--video", metavar="SRC",
                    help="play a video instead of serving OPC: a local file, a "
                         "direct media/stream URL, or a page URL (resolved with "
                         "yt-dlp). Needs ffmpeg on PATH")
    ap.add_argument("--video-fit", default="contain",
                    choices=["contain", "cover", "stretch"],
                    help="how source footage meets the selected panel: "
                         "letterbox, crop to fill, or distort")
    ap.add_argument("--video-start", type=float, default=0.0, metavar="SECONDS",
                    help="seek this far into the source before playing")
    ap.add_argument("--video-loop", action="store_true",
                    help="repeat the source instead of exiting at its end")
    ap.add_argument("--video-punch", action="store_true",
                    help="boost contrast/saturation and re-sharpen edges")
    ap.add_argument("--max-duty", type=float, default=1.0, metavar="FRACTION",
                    help="dim any frame whose mean subpixel level exceeds this "
                         "(1.0 = off). Panel current tracks that mean: the GIF "
                         "playlist sits at 0.06-0.22 while real video measures "
                         "0.58-0.85, and the panel runs off USB VBUS")
    ap.add_argument("--video-format", metavar="SELECTOR",
                    help="yt-dlp format selector for page URLs (default: the "
                         "best stream at most 720p tall in a codec this ffmpeg "
                         "can decode)")
    ap.add_argument("--video-ytdlp", metavar="CMD",
                    help="yt-dlp command to resolve page URLs with, e.g. "
                         f"{' '.join(YTDLP_FALLBACK)!r} or one carrying "
                         "'--cookies-from-browser chrome' (default: yt-dlp on "
                         "PATH, retried with a current one if it fails)")
    ap.add_argument("--video-direct", action="store_true",
                    help="hand ffmpeg the extractor-resolved CDN URL instead of "
                         "streaming through yt-dlp: faster seeks and in-process "
                         "looping, but YouTube answers those URLs with 403")
    ap.add_argument("--gif", metavar="PATH",
                    help="render one seamless loop of the --test pattern to an "
                         "animated GIF and exit (no device needed)")
    ap.add_argument("--gif-fps", type=float, default=25.0,
                    help="GIF frame rate; use 10/20/25/50 for exact GIF timing")
    ap.add_argument("--seconds", type=float,
                    help="override GIF length (default: one exact loop, or 6s "
                         "for aperiodic patterns)")
    ap.add_argument("--gif-crossfade", type=float, default=0.5, metavar="SECONDS",
                    help="tail crossfade that hides the wrap seam of aperiodic "
                         "patterns (0 disables); ignored when the loop is exact")
    ap.add_argument("--gif-colors", type=int, default=256, choices=range(2, 257),
                    metavar="N", help="palette size per frame; lower shrinks "
                                      "the file stored on the device")
    args = ap.parse_args()
    configure_panel(args.panel)

    if args.video and args.test:
        ap.error("--video and --test are different sources; pick one")
    if args.tcp and args.port:
        ap.error("--tcp and --port are different transports; pick one")

    if args.gif:
        if args.video:
            export_video_gif(
                args.gif,
                VideoSource(args.video, args.gif_fps, args.video_fit,
                            args.video_punch, args.video_start, loop=False,
                            fmt=args.video_format, ytdlp=args.video_ytdlp,
                            direct=args.video_direct),
                args.gif_fps, args.seconds or 6.0, args.gif_crossfade,
                args.gif_colors,
            )
            return
        if not args.test:
            sys.exit("--gif requires --test <pattern> or --video <src>")
        export_gif(args.gif, args.test, args.text, args.bg, args.gif_fps,
                   args.seconds, args.gif_crossfade, args.gif_colors)
        return

    # Built before the port is touched: a bad path or a yt-dlp failure should
    # exit before the device is put into stream mode.
    source = None
    if args.video:
        source = VideoSource(args.video, args.fps, args.video_fit,
                             args.video_punch, args.video_start, args.video_loop,
                             args.video_format, args.video_ytdlp,
                             args.video_direct)
        print(f"[video] {args.video} -> {WIDTH}x{HEIGHT} @ {args.fps:g} fps, "
              f"fit {args.video_fit}"
              + (", looping" if args.video_loop else "")
              + ("" if source.seekable else ", piped from yt-dlp"))

    if args.tcp:
        _host, _, _port = args.tcp.partition(":")
        sink = TcpSink(_host, int(_port or STREAM_PORT))
    else:
        sink = SerialSink(find_data_port(args.port))
    print(f"[{sink.transport}] streaming to {sink.name}")

    mailbox = LatestFrame()
    stats = {"rx": 0, "tx": 0, "badsize": None, "played": 0, "duty": 0.0}

    done = threading.Event()

    if source is not None:
        src = threading.Thread(
            target=video_generator,
            args=(source, args.fps, mailbox, stats, done, args.max_duty),
            daemon=True,
        )
    elif args.test:
        src = threading.Thread(
            target=test_generator,
            args=(args.test, args.fps, mailbox, stats, args.text, args.bg,
                  args.max_duty),
            daemon=True
        )
    else:
        src = threading.Thread(
            target=opc_reader,
            args=(args.listen, args.opc_port, mailbox, stats, args.max_duty),
            daemon=True,
        )
    src.start()

    header = FRAME_HEADER
    last_report = time.monotonic()
    lost = False
    try:
        while True:
            frame = mailbox.take(timeout=1.0)
            if frame is not None:
                # Only count what the sink actually delivered. Counting
                # attempts let `out` read 30 fps at a board that was not
                # listening at all (2026-09-02).
                if sink.write(header + frame):
                    stats["tx"] += 1
            elif done.is_set():
                break  # video ended: the device falls back to its playlist
            now = time.monotonic()
            if now - last_report >= 2.0:
                dt = now - last_report
                msg = (
                    f"[bridge] in {stats['rx'] / dt:5.1f} fps | "
                    f"out {stats['tx'] / dt:5.1f} fps | dropped {mailbox.dropped}"
                    f" | duty {stats['duty']:.2f}"
                )
                if stats["badsize"] is not None:
                    msg += (
                        f" | UNSUPPORTED pixel count {stats['badsize']}"
                        f" (expected one of {sorted(SIZES)})"
                    )
                    stats["badsize"] = None
                print(msg)
                stats["rx"] = stats["tx"] = 0
                mailbox.dropped = 0
                last_report = now
    except KeyboardInterrupt:
        pass
    except (serial.SerialException, ConnectionError) as err:
        # The board reset, was unplugged mid-frame ("Device not configured"),
        # or stayed unreachable past TcpSink.GIVEUP_S. run-bridge.sh already
        # retries until it comes back, so report one line, not a traceback.
        lost = True
        print(f"[{sink.transport}] {sink.name} went away ({err})")
    finally:
        sink.close()
        if source is not None:
            source.close()

    if lost or (source is not None and not stats["played"]):
        # Nothing reached the panel, or the panel left: exit non-zero so
        # run-bridge.sh retries, the same way it does for a missing device.
        sys.exit(1)


if __name__ == "__main__":
    main()
