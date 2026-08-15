#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyserial>=3.5",
#     "numpy>=1.26",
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
    ./bridge.py --port /dev/cu.usbmodemXXX --fps 30
"""

import argparse
import socket
import sys
import threading
import time

import numpy as np
import serial
from serial.tools import list_ports

WIDTH, HEIGHT = 64, 32
MAGIC = b"\xa5\x5a"
FRAME_BYTES = WIDTH * HEIGHT * 2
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


def test_generator(pattern: str, fps: float, mailbox: LatestFrame, stats: dict):
    yy, xx = np.mgrid[0:HEIGHT, 0:WIDTH].astype(np.float32)
    if pattern == "fire":
        # Doom-style fire: heat propagates upward with random decay and
        # lateral wander; palette runs black -> red -> orange -> yellow -> white.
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
    print(f"[test] generating '{pattern}' at {fps} fps")
    t0 = time.monotonic()
    period = 1.0 / fps
    next_t = t0
    while True:
        t = time.monotonic() - t0
        if pattern == "sweep":
            col = int(t * 30) % WIDTH
            px = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
            px[:, col] = (255, 255, 255)
            px[:, (col - 1) % WIDTH] = (60, 60, 60)
        elif pattern == "fire":
            heat[HEIGHT] = rng.integers(170, 256, WIDTH)  # flickering fuel row
            shift = rng.integers(-1, 2, (HEIGHT, WIDTH))
            decay = rng.integers(0, 14, (HEIGHT, WIDTH), dtype=np.int16)
            src = heat[1:][row_idx, (col_base + shift) % WIDTH]
            np.clip(src - decay, 0, 255, out=heat[:HEIGHT])
            px = palette[heat[:HEIGHT].astype(np.uint8)]
        else:  # plasma
            v = (
                np.sin(xx / 7.0 + t * 2.1)
                + np.sin(yy / 4.0 - t * 1.7)
                + np.sin((xx + yy) / 9.0 + t)
            )
            r = ((np.sin(v * np.pi) + 1) * 127.5).astype(np.uint8)
            g = ((np.sin(v * np.pi + 2.1) + 1) * 127.5).astype(np.uint8)
            b = ((np.sin(v * np.pi + 4.2) + 1) * 127.5).astype(np.uint8)
            px = np.dstack((r, g, b))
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
                    choices=["plasma", "sweep", "fire"],
                    help="generate a test animation instead of serving OPC")
    ap.add_argument("--fps", type=float, default=30.0, help="test-mode frame rate")
    args = ap.parse_args()

    dev = find_data_port(args.port)
    ser = serial.Serial(dev, baudrate=115200, write_timeout=5)
    print(f"[serial] streaming to {dev}")

    mailbox = LatestFrame()
    stats = {"rx": 0, "tx": 0, "badsize": None}

    if args.test:
        src = threading.Thread(
            target=test_generator, args=(args.test, args.fps, mailbox, stats), daemon=True
        )
    else:
        src = threading.Thread(
            target=opc_reader, args=(args.listen, args.opc_port, mailbox, stats),
            daemon=True,
        )
    src.start()

    header = MAGIC + FRAME_BYTES.to_bytes(2, "little")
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
