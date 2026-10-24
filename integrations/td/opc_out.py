"""TouchDesigner TOP -> the ledwall bridge, over OPC/TCP.

    TD (any TOP) --OPC/TCP 127.0.0.1:7890--> ledwall bridge --USB CDC--> MatrixPortal

Load this into a Text DAT named `opc_out` inside your TD project -- either
paste it, or point the DAT's `file` par at this file (`../integrations/td/opc_out.py`,
resolved from `project.folder`) with `loadonstart` on, which keeps the patch
and the repo copy identical. Then add an Execute DAT with `onFrameEnd`
enabled containing:

    def onFrameEnd(frame):
        mod('opc_out').send(frame)

Set SOURCE to the TOP you want on the panel and give that TOP the panel's
native resolution (64x32 for the M4, 64x64 for the S3). Unlike Chromatik,
TouchDesigner has no pixel-count licence cap, so send native and skip the
bridge's upscaler entirely.

The bridge's OPC reader (`opc_reader` in ledwall/sink/opc.py) is a TCP server with
`listen(1)`: exactly one sender owns the panel at a time. Stop Chromatik's
output before starting this, and start the bridge with no `--test/--video/--gif`
flag, or the OPC socket is never opened at all:

    ./run-bridge.sh                      # M4,  64x32, OPC on :7890
    ./run-bridge.sh --panel 64x64 --tcp <s3-ip>   # S3, 64x64, OPC on :7890

Wire format is Open Pixel Control: a 4-byte header (channel, command,
length-hi, length-lo -- big-endian 16-bit length) then RGB888 triplets,
row-major from the TOP LEFT. `rgb888_to_frame` accepts only pixel counts in its
SIZES table -- native, 1/2, or 1/4 of the panel -- and silently drops anything
else, so a mismatched TOP resolution looks exactly like a dead link.

Pass `frame` through: the cadence is an integer frame step derived from
`project.cookRate`, not a wall-clock deadline. Gating on wall time inside a
60 Hz callback measures 22.8 fps against a 30 fps target, because `now + 1/30`
lands mid-frame and the next callback that clears it is usually the third
(50 ms), not the second (33.3 ms). An integer step sends every 2nd frame of 60
and reports exactly 30.
"""

import socket
import time

import numpy as np

# --- configuration ----------------------------------------------------------

# TOP to send; must be panel-native (or 1/2, 1/4). Relative paths resolve from
# the opc_out DAT's parent COMP, so this is 'banana64/matrix_out' when the DAT
# sits in /project1 beside the banana64 COMP.
SOURCE = "banana64/matrix_out"
TARGET = ("127.0.0.1", 7890)  # ledwall --listen / --opc-port
FPS = 30.0                  # panel target; TD cooks faster, so gate here
CONNECT_TIMEOUT = 0.25      # never stall a cook on a dead bridge
RETRY_S = 1.0               # backoff after a failed connect/send

# Pixel counts the bridge accepts, per panel (native, 1/2, 1/4).
ACCEPTED = {
    "64x32": (2048, 512, 128),
    "64x64": (4096, 1024, 256),
}

_sock = None
_next_retry = 0.0
_next_frame = 0.0
_warned = None


def pack(rgb: np.ndarray) -> bytes:
    """(h, w, 3) uint8, top-row-first -> one OPC SET_PIXEL_COLORS message."""
    payload = np.ascontiguousarray(rgb, dtype=np.uint8).tobytes()
    n = len(payload)
    if n > 0xFFFF:
        raise ValueError(f"payload {n} B exceeds OPC's 16-bit length field")
    return bytes((0, 0, (n >> 8) & 0xFF, n & 0xFF)) + payload


def texture(top) -> np.ndarray:
    """TOP -> (h, w, 3) uint8, top row first.

    `numpyArray` hands back float32 RGBA with the texture origin at the BOTTOM
    left, so the vertical flip is mandatory: without it the panel renders
    upside down. `delayed=True` reads last frame's texture instead of blocking
    the cook on a GPU readback.
    """
    px = top.numpyArray(delayed=True)
    if px is None:                     # first frame after the TOP starts cooking
        return None
    rgb = np.flipud(px[:, :, :3])
    return (np.clip(rgb, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def _connect():
    global _sock, _next_retry
    now = time.monotonic()
    if _sock is not None or now < _next_retry:
        return _sock
    try:
        s = socket.create_connection(TARGET, timeout=CONNECT_TIMEOUT)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(CONNECT_TIMEOUT)
        _sock = s
        print(f"opc_out: connected to {TARGET[0]}:{TARGET[1]}")
    except OSError as err:
        _next_retry = now + RETRY_S
        print(f"opc_out: {TARGET[0]}:{TARGET[1]} unreachable ({err}); "
              "is the bridge running without --test/--video?")
    return _sock


def _drop():
    global _sock
    if _sock is not None:
        try:
            _sock.close()
        finally:
            _sock = None


def send(frame=None):
    """Send one frame, gated to FPS. Call from an Execute DAT's onFrameEnd.

    `frame` is TD's frame number. With it the cadence is an exact integer
    divisor of the cook rate; without it (a Timer CHOP, a manual call) it falls
    back to a wall-clock deadline, which under-delivers on a 60 Hz callback.
    """
    global _next_frame, _next_retry, _warned

    if frame is None:
        now = time.monotonic()
        if now < _next_frame:
            return
        _next_frame = now + 1.0 / FPS
    else:
        step = max(1, round(project.cookRate / FPS))  # noqa: F821 - TD builtin
        if frame % step:
            return

    top = op(SOURCE)  # noqa: F821 - TD builtin
    if top is None:
        if _warned != "source":
            print(f"opc_out: no TOP at '{SOURCE}'")
            _warned = "source"
        return

    rgb = texture(top)
    if rgb is None:
        return

    h, w, _ = rgb.shape
    count = w * h
    if not any(count in sizes for sizes in ACCEPTED.values()):
        if _warned != count:
            print(f"opc_out: {w}x{h} ({count} px) is not a size the bridge "
                  f"accepts; it will drop every frame. Use "
                  f"{' or '.join(str(s) for s in sorted(ACCEPTED['64x32'] + ACCEPTED['64x64']))} px")
            _warned = count
        return

    if _connect() is None:
        return
    try:
        _sock.sendall(pack(rgb))
    except OSError as err:
        print(f"opc_out: send failed ({err}); reconnecting")
        _drop()
        _next_retry = time.monotonic() + RETRY_S


def stop():
    """Close the socket; the bridge then frees the panel for another sender."""
    _drop()
    print("opc_out: disconnected")
