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
"opc"/"tcp" output), converts RGB888 to the device's native 64x32 RGB565
little-endian framebuffer layout, and streams framed payloads over the
MatrixPortal's usb_cdc data channel.

Reader and writer are decoupled: the reader always drains the TCP socket and
keeps only the latest frame; the serial writer runs at its own pace. If the
sender outruns the device, frames are dropped (realtime semantics) instead of
back-pressuring Chromatik or wedging the board.

Supported input sizes: 64x32 (native), 32x16 (2x upscale, fits Chromatik's
free-tier 1000-pixel output cap), 16x8 (4x upscale).

    ./bridge.py                      # OPC server on :7890 -> auto-detected port
    ./bridge.py --test plasma        # built-in animation, no Chromatik needed
    ./bridge.py --test text --text "LAST CALL"   # caption blurring in/out over plasma
    ./bridge.py --port /dev/cu.usbmodemXXX --fps 30
"""

import argparse
import math
import os
import socket
import sys
import threading
import time
from fractions import Fraction

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
import serial
from serial.tools import list_ports

WIDTH, HEIGHT = 64, 32
MAGIC = b"\xa5\x5a\xc3\x3c"
FRAME_BYTES = WIDTH * HEIGHT * 2
# Self-validating header: magic + length + length complement.
FRAME_HEADER = (
    MAGIC
    + FRAME_BYTES.to_bytes(2, "little")
    + (FRAME_BYTES ^ 0xFFFF).to_bytes(2, "little")
)
# OPC pixel count -> (w, h, upscale factor)
SIZES = {2048: (64, 32, 1), 512: (32, 16, 2), 128: (16, 8, 4)}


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


def rgb888_to_frame(payload: bytes) -> bytes | None:
    """OPC RGB888 payload -> 4096-byte RGB565-LE 64x32 frame (or None)."""
    n = len(payload) // 3
    size = SIZES.get(n)
    if size is None:
        return None
    w, h, scale = size
    px = np.frombuffer(payload, dtype=np.uint8, count=n * 3).reshape(h, w, 3)
    if scale > 1:
        px = px.repeat(scale, axis=0).repeat(scale, axis=1)
    r = px[:, :, 0].astype(np.uint16)
    g = px[:, :, 1].astype(np.uint16)
    b = px[:, :, 2].astype(np.uint16)
    rgb565 = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
    return rgb565.astype("<u2").tobytes()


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


def opc_reader(listen: str, port: int, mailbox: LatestFrame, stats: dict):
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
                frame = rgb888_to_frame(payload)
                if frame is None:
                    stats["badsize"] = length // 3
                    continue
                stats["rx"] += 1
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
    duration_ms = 1000.0 / fps
    if abs(duration_ms - round(duration_ms / 10) * 10) > 1e-6:
        print(f"[gif] note: GIF timing is centisecond-quantized; "
              f"prefer --fps 10/20/25/50 (got {fps})")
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
    wrap = "exact loop" if exact else (
        f"{xf}-frame crossfade wrap" if xf else "hard seam at wrap"
    )
    print(f"[gif] wrote {path}: {n} frames @ {fps:g} fps, {colors} colors "
          f"({total_s:g}s, {wrap}), {os.path.getsize(path) / 1024:.0f} KB")


def test_generator(pattern: str, fps: float, mailbox: LatestFrame, stats: dict,
                   text: str = "", bg: str = "plasma"):
    render, _ = make_test_renderer(pattern, text, bg)
    print(f"[test] generating '{pattern}' at {fps} fps")
    t0 = time.monotonic()
    period = 1.0 / fps
    next_t = t0
    while True:
        t = time.monotonic() - t0
        px = render(t)
        stats["rx"] += 1
        mailbox.put(rgb888_to_frame(px.tobytes()))
        next_t += period
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()  # fell behind; resynchronize, don't burst


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", help="usb_cdc data serial port (auto-detect if omitted)")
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
    ap.add_argument("--fps", type=float, default=30.0, help="test-mode frame rate")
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
                    metavar="N", help="palette size per frame; lower shrinks the "
                                      "file for the device's 2 MB flash")
    args = ap.parse_args()

    if args.gif:
        if not args.test:
            sys.exit("--gif requires --test <pattern>")
        export_gif(args.gif, args.test, args.text, args.bg, args.gif_fps,
                   args.seconds, args.gif_crossfade, args.gif_colors)
        return

    dev = find_data_port(args.port)
    ser = serial.Serial(dev, baudrate=115200, write_timeout=5)
    print(f"[serial] streaming to {dev}")
    # Flush pad: a device desynced by a mid-frame interruption scans past
    # zeros (which cannot contain the magic) and locks onto the next header.
    ser.write(b"\x00" * 8192)

    mailbox = LatestFrame()
    stats = {"rx": 0, "tx": 0, "badsize": None}

    if args.test:
        src = threading.Thread(
            target=test_generator,
            args=(args.test, args.fps, mailbox, stats, args.text, args.bg),
            daemon=True
        )
    else:
        src = threading.Thread(
            target=opc_reader, args=(args.listen, args.opc_port, mailbox, stats),
            daemon=True,
        )
    src.start()

    header = FRAME_HEADER
    last_report = time.monotonic()
    try:
        while True:
            frame = mailbox.take(timeout=1.0)
            if frame is not None:
                ser.write(header + frame)
                stats["tx"] += 1
            now = time.monotonic()
            if now - last_report >= 2.0:
                dt = now - last_report
                msg = (
                    f"[bridge] in {stats['rx'] / dt:5.1f} fps | "
                    f"out {stats['tx'] / dt:5.1f} fps | dropped {mailbox.dropped}"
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
    finally:
        ser.close()


if __name__ == "__main__":
    main()
