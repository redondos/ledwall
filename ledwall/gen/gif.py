"""Bake a renderer or a video into a GIF loop for a board's flash playlist."""
import os
import sys

import numpy as np
from PIL import Image

from ledwall.geometry import Geometry
from ledwall.gen.patterns import make_test_renderer
from ledwall.gen.video import VideoSource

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
               seconds: float | None, geo: Geometry, crossfade: float = 0.5,
               colors: int = 256):
    """Render one loop of a test pattern to an animated GIF.

    Periodic patterns (sweep, plasma, static text) render exactly one period,
    so the wrap is bit-exact. Aperiodic ones (fire, marquee text) render
    `seconds` and crossfade the tail into pre-roll frames that lead into
    frame 0, which hides the seam in the motion.
    """
    render, loop_s = make_test_renderer(pattern, text, bg, geo)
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


def export_loop_gif(path: str, render, fps: float, seconds: float,
                    crossfade: float = 0.5, colors: int = 256):
    """Bake `seconds` of any frame renderer into a GIF a device loops forever.

    `render(t) -> HxWx3 uint8` is whatever makes the frames — a test
    renderer, a live script in its worker. Asking for a wall-clock duration
    means the result is never a whole period of anything, so the tail fades
    into pre-roll frames whose natural successor is frame 0: the file plays
    for hours and the seam would otherwise be a visible cut once a lap.
    """
    n = max(1, round(seconds * fps))
    xf = min(round(crossfade * fps), n // 2) if crossfade > 0 else 0
    raw = [np.asarray(render(i / fps), dtype=np.float32) for i in range(n + xf)]
    px = raw[xf:]
    for k in range(xf):
        w = (k + 1) / xf
        j = n - xf + k
        px[j] = px[j] * (1.0 - w) + raw[k] * w
    _write_gif(path, px, fps, colors,
               f"{xf}-frame crossfade wrap" if xf else "hard seam at wrap")


def export_video_gif(path: str, source: VideoSource, fps: float, seconds: float,
                     geo: Geometry, crossfade: float = 0.5, colors: int = 256):
    """Bake `seconds` of a video into a GIF for the device's flash playlist.

    Footage has no natural loop, so the tail fades into the opening frames —
    the device repeats the file forever and would otherwise hard-cut.
    """
    limit = max(1, round(seconds * fps))
    raw = []
    for frame in source.frames():
        raw.append(np.frombuffer(frame, dtype=np.uint8)
                   .reshape(geo.height, geo.width, 3).astype(np.float32))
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
