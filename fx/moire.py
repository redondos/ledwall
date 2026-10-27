"""Moire: two fine gratings over black, one slowly turning against the other.

## How it works

Two line gratings, `sin(k(x cos a + y sin a))`, at the same pitch but a few
degrees apart. Where their crests coincide the product is bright; where they
disagree it cancels. Rotating one by a fraction of a degree per second walks
the interference figure across the panel, so the motion comes from the beat
between the two, not from anything moving.

Both gratings are **separable**: `sin(kx*x + ky*y)` is two outer products of
64-long rows, so the whole frame is a handful of in-place ops on preallocated
buffers. The trig only ever touches the rows.

## Knobs

- **PITCH**: cells per stripe. Low is a fine weave, high is a few fat bars.
- **TILT**: degrees between the gratings. Under a degree gives huge slow
  blobs; 10 gives a tight plaid.
- **SPIN**: degrees per second the second grating turns. 0 freezes the figure.
- **PEAK**: brightest palette entry.
"""
import time

from ulab import numpy as np

SIZE = 64
FPS = 0

PITCH = 3.0
TILT = 4.0
SPIN = 3.0
PEAK = 170
KNOBS = {
    "PITCH": (1.5, 12.0, 0.5, "frame", "cells per stripe"),
    "TILT": (0.5, 12.0, 0.5, "frame", "degrees between the two gratings"),
    "SPIN": (0.0, 8.0, 0.5, "frame", "degrees per second the second one turns"),
    "PEAK": (40, 255, 5, "palette", "brightest channel value"),
}

GAMMA = 1.8


def palette(pal):
    # Black at 0 and a gamma floor: the dark half of the beat is off, not dim.
    for i in range(256):
        v = (i / 255.0) ** GAMMA
        pal[i] = (int(v * PEAK) << 16) | (int(v * PEAK * 0.86) << 8) | int(v * PEAK * 0.62)


class State:
    def __init__(self, size):
        self.size = size
        self.x = np.linspace(-1.0, 1.0, size)
        self.y = np.linspace(-1.0, 1.0, size)
        self.a = np.zeros((size, size))
        self.b = np.zeros((size, size))
        self.t = 0.0

    def frame(self):
        self.t = time.monotonic()
        k = 3.14159265 * float(PITCH)
        ang = 0.0
        tilt = (float(TILT) + float(SPIN) * self.t) * 0.0174532925
        for out, th in ((self.a, ang), (self.b, tilt)):
            kx, ky = k * np.cos(th), k * np.sin(th)
            sx, cx = np.sin(kx * self.x), np.cos(kx * self.x)
            sy, cy = np.sin(ky * self.y), np.cos(ky * self.y)
            # sin(kx x + ky y) = sin(kx x)cos(ky y) + cos(kx x)sin(ky y): two
            # rank-1 products of 64-long rows, written into a buffer that was
            # allocated in start().
            out[:] = np.array([cy]).transpose() * np.array([sx])
            out += np.array([sy]).transpose() * np.array([cx])
        # Where the gratings agree the product is positive; the disagreeing
        # half is pushed to zero rather than dimmed, so the panel is black
        # between the fringes.
        self.a *= self.b
        # Keep the agreeing half only. ulab has no abs (it is not numpy: see
        # fx/README.md), and a comparison multiply is one pass in place.
        self.a *= (self.a > 0)
        self.a *= 220.0
        return np.array(self.a, dtype=np.uint8)


def start(size):
    return State(size)
