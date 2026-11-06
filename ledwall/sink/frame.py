"""The wire frame: OPC RGB888 -> the panel's RGB565-LE framebuffer, and the
single-slot mailbox between a producer and a transport."""
import socket
import threading

import numpy as np
from PIL import Image

from ledwall.geometry import Geometry

def rgb888_to_frame(payload: bytes, geo: Geometry, cap: float = 1.0,
                    brightness: float = 1.0) -> tuple:
    """OPC RGB888 payload -> (native RGB565-LE frame, duty).

    `duty` is the frame's mean subpixel level, 0..1 — a linear proxy for panel
    current, because the panel's drive is duty-cycled per bit plane. The
    playlist GIFs sit at 0.06-0.22; real video measured 0.58-0.85, i.e. ~4x the
    current draw of anything this board had run before, straight off USB VBUS.
    `cap` scales a frame back to that mean duty (1.0 disables), which is a
    global dimmer that leaves dark scenes untouched. `brightness` is the
    other kind of dimmer, applied after it: every pixel times the same factor,
    dark scenes included — the board's own brightness setting, which has to
    match what the board's `dim` does to the gifs and effects it draws itself.

    Returns (None, 0.0) for a payload whose pixel count is not a known size.
    """
    n = len(payload) // 3
    size = geo.sizes.get(n)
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
        px = np.asarray(Image.fromarray(px).resize((geo.width, geo.height),
                                                   Image.BILINEAR))
    duty = float(px.mean()) / 255.0
    if cap < 1.0 and duty > cap:
        px = (px * (cap / duty)).astype(np.uint8)
    if brightness < 1.0:
        px = (px * brightness).astype(np.uint8)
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
