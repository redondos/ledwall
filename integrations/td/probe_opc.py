#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyserial>=3.5",
#     "numpy>=1.26",
#     "pillow>=10.0",
# ]
# ///
"""Wire-format probe: opc_out.pack() -> bridge.py's real opc_reader.

Answers the questions `integrations/td/opc_out.py` is built on, against the actual bridge
code rather than by reading it:

- does the vertical flip put the TOP's top-left at frame index 0?
- is the OPC length field right for a native 64x32 payload (0x1800 = 6144)?
- does `rgb888_to_frame` accept native (2048 px) and half (512 px) input?
- does it silently drop an unlisted size (60x30 = 1800 px)?

No hardware and no TouchDesigner needed: a FakeTop stands in for the TOP with
a float32 RGBA bottom-up texture, exactly what `numpyArray` returns.

    integrations/td/probe_opc.py
"""
import contextlib
import io
import importlib.util
import socket
import sys
import threading
import time
from pathlib import Path

import numpy as np

REPO = str(Path(__file__).resolve().parent.parent.parent)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bridge = load("bridge", f"{REPO}/bridge/bridge.py")
opc_out = load("opc_out", f"{REPO}/integrations/td/opc_out.py")

PORT = 7899
bridge.configure_panel("64x32")
mailbox = bridge.LatestFrame()
stats = {"rx": 0, "bad": 0}
threading.Thread(
    target=bridge.opc_reader,
    args=("127.0.0.1", PORT, mailbox, stats),
    daemon=True,
).start()
time.sleep(0.3)

# --- a TD-shaped texture: float32 RGBA, origin bottom-left, 64x32 -----------
h, w = 32, 64
td_tex = np.zeros((h, w, 4), dtype=np.float32)
td_tex[:, :, 3] = 1.0
td_tex[h - 1, 0] = (1.0, 0.0, 0.0, 1.0)   # bottom row in memory = TOP-left on screen
td_tex[0, w - 1] = (0.0, 0.0, 1.0, 1.0)   # top row in memory = BOTTOM-right on screen
td_tex[16, 32] = (0.0, 1.0, 0.0, 1.0)
td_tex[5, 5] = (2.0, -1.0, 0.5, 1.0)      # HDR / negative, must clip


class FakeTop:
    def numpyArray(self, delayed=False):
        return td_tex


rgb = opc_out.texture(FakeTop())
assert rgb.shape == (h, w, 3) and rgb.dtype == np.uint8, rgb.shape
assert tuple(rgb[0, 0]) == (255, 0, 0), f"top-left not flipped: {rgb[0,0]}"
assert tuple(rgb[h - 1, w - 1]) == (0, 0, 255), f"bottom-right wrong: {rgb[h-1,w-1]}"
assert tuple(rgb[h - 1 - 5, 5]) == (255, 0, 128), f"clip wrong: {rgb[h-1-5,5]}"

packet = opc_out.pack(rgb)
assert len(packet) == 4 + w * h * 3 == 4 + 6144
assert packet[:4] == bytes((0, 0, 0x18, 0x00)), packet[:4]

s = socket.create_connection(("127.0.0.1", PORT), timeout=2)
s.sendall(packet)
frame = mailbox.take(timeout=2.0)
assert frame is not None, "bridge produced no frame"
assert len(frame) == bridge.FRAME_BYTES == 4096, len(frame)

got = np.frombuffer(frame, dtype="<u2").reshape(h, w)


def to565(r, g, b):
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


assert got[0, 0] == to565(255, 0, 0), hex(got[0, 0])
assert got[h - 1, w - 1] == to565(0, 0, 255), hex(got[h - 1, w - 1])
assert got[h - 1 - 16, 32] == to565(0, 255, 0), hex(got[h - 1 - 16, 32])
assert got[1, 1] == 0

# --- a size the bridge rejects ---------------------------------------------
bad = np.zeros((30, 60, 3), dtype=np.uint8)
s.sendall(opc_out.pack(bad))
time.sleep(0.4)
assert mailbox.take(timeout=0.3) is None, "bridge accepted a 60x30 payload"

# --- half-resolution input is accepted and upscaled -------------------------
half = np.zeros((16, 32, 3), dtype=np.uint8)
half[0, 0] = (255, 255, 255)
s.sendall(opc_out.pack(half))
up = mailbox.take(timeout=2.0)
assert up is not None and len(up) == 4096, "512 px payload rejected"

s.close()

# --- cadence: the frame gate must divide the cook rate exactly ---------------
# Gating on wall-clock inside a 60 Hz callback measured 22.8 fps against a
# 30 fps target on 2026-09-02 (bridge reported it; TD did not). The integer
# frame step is what makes the delivered rate exactly FPS.
sent = []
opc_out.project = type("P", (), {"cookRate": 60.0})()   # stands in for TD's builtin
opc_out.op = lambda _path: None                          # stop send() before any I/O
with contextlib.redirect_stdout(io.StringIO()):          # send() warns once per miss
    for f in range(120):
        before = opc_out._warned
        opc_out.send(f)
        if opc_out._warned != before or opc_out._warned == "source":
            sent.append(f)      # reached the op() lookup => the gate let it through
        opc_out._warned = None
assert len(sent) == 60, f"expected 60 sends in 120 frames at 60->30, got {len(sent)}"
assert sent[:4] == [0, 2, 4, 6], sent[:4]

print(f"OK  rx={stats['rx']} bad={stats['bad']}  native+half accepted, 60x30 dropped, "
      f"cadence {len(sent)}/120 frames (60->30 fps)")
