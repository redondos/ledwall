"""Countdown ticker: a scrolling message over big MM:SS digits and a draining bar.

## What it shows

- **Top**: `MESSAGE` scrolling in dim cyan.
- **Middle**: the time left in big MM:SS digits. They are amber, and turn red in
  the last minute.
- **Bottom**: a bar that drains as time runs out.
- **At zero**: TIME'S UP in red, breathing at 1 Hz between 55% and 100%. It
  never strobes. It stays up until someone changes the show or the target.

## How the time works

It counts down to an **absolute end time**, not a duration. `TARGET` is a wall
clock in `TZ_OFFSET_H` (hours east of UTC, so NYC is -6). The pod runs on UTC,
so the script converts it with `calendar.timegm` minus the offset and compares
that with `time.time()`. Seconds are rounded **up**, so a fresh 30-minute
countdown shows 30:00 and the last second shows 00:01. Under 100 minutes it
reads MM:SS; beyond that it switches to `Xh MM`.

`DURATION_MIN` only sets what a **full bar** means. It does not move the end
time. Retargeting to something longer or shorter? Set both, or the bar starts
part-empty or pinned full.

## Knobs

- **TARGET**: `YYYY-MM-DD HH:MM:SS`, local to TZ_OFFSET_H. Change it live with
  `POST /p/s3/knob`; nothing restarts.
- **TZ_OFFSET_H**: hours east of UTC.
- **DURATION_MIN**: minutes the full bar represents.
- **MESSAGE**: the ticker words (up to 200 chars). Blank falls back to COUNTDOWN.
- **SPEED**: scroll speed in px/s. 16 reads comfortably at 9 px type.
- **BRIGHT**: scales everything. At 170 the mean luma is about 14.
- **MIRROR**: flips left-right, for watching it in a mirror.

## Worth trying

- A tea timer: `TARGET` = now + 4 min, `DURATION_MIN 4`, `MESSAGE TEA`.
- A dim night countdown: `BRIGHT 60`, `SPEED 8`.

## Pitfalls, and what did not work

- **A malformed TARGET fails silently**: it is treated as "now", so the panel
  goes straight to TIME'S UP. If you see TIME'S UP unexpectedly, check the
  format first (seconds are required).
- **The seed `ticker` script cannot count**: it has no time knob, so this is a
  separate script, not a ticker preset.
- **`time.mktime` reads the struct as local time**, which only gives the right
  answer because the pod happens to be on UTC. `calendar.timegm` is explicit
  and survives a TZ change in the image.
"""
import calendar
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFont

FPS = 10
TARGET = "2026-10-24 14:22:00"   # wall clock in TZ_OFFSET_H, YYYY-MM-DD HH:MM:SS
TZ_OFFSET_H = -6.0                # NYC; the pod clock is UTC
DURATION_MIN = 30.0               # full length of the bar
MESSAGE = "COUNTDOWN"
SPEED = 16.0
BRIGHT = 170
MIRROR = "off"
KNOBS = {
    "TARGET": (32, "str", "end time, YYYY-MM-DD HH:MM:SS in TZ_OFFSET_H"),
    "TZ_OFFSET_H": (-12.0, 14.0, 0.5, "frame", "hours east of UTC"),
    "DURATION_MIN": (1.0, 240.0, 1.0, "frame", "minutes the full bar represents"),
    "MESSAGE": (200, "str", "the scrolling words"),
    "SPEED": (4.0, 60.0, 2.0, "frame", "scroll speed, px/s"),
    "BRIGHT": (40, 255, 5, "frame", "overall brightness"),
    "MIRROR": (["off", "on"], "enum", "flip left-right, for watching in a mirror"),
}

FONTS = ("DejaVuSansMono-Bold.ttf", "DejaVuSans-Bold.ttf")


def _font(size):
    for name in FONTS:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def start(geo):
    return State(geo)


class State:
    def __init__(self, geo):
        self.w, self.h = geo.width, geo.height
        self.big = _font(17 if self.h >= 64 else 14)
        self.small = _font(9)

    def frame(self, t):
        try:
            end = calendar.timegm(time.strptime(TARGET.strip(), "%Y-%m-%d %H:%M:%S"))
            end -= TZ_OFFSET_H * 3600.0
        except ValueError:
            end = time.time()
        left = max(0.0, end - time.time())
        k = int(BRIGHT) / 255.0
        img = Image.new("RGB", (self.w, self.h))
        d = ImageDraw.Draw(img)
        w, h = self.w, self.h

        if left > 0:
            secs = int(left + 0.999)          # ceil: shows 30:00 at the start, 00:01 last
            text = f"{secs // 60:02d}:{secs % 60:02d}" if secs < 6000 else f"{secs // 3600}h{secs % 3600 // 60:02d}"
            frac = min(1.0, left / max(1.0, DURATION_MIN * 60.0))
            # colour: amber, turning red in the last minute
            col = (255, 150, 20) if left > 60 else (255, 40, 20)
            digits = tuple(int(c * k) for c in col)

            # ticker strip at the top
            msg = MESSAGE.strip() or "COUNTDOWN"
            span = d.textlength(msg + "   ", font=self.small)
            x0 = -((t * SPEED) % span)
            x = x0
            tc = tuple(int(c * k * 0.7) for c in (120, 200, 255))
            while x < w:
                d.text((x, 1), msg, font=self.small, fill=tc)
                x += span
            d.line([(0, 12), (w - 1, 12)], fill=tuple(int(c * k * 0.25) for c in tc))

            # big digits
            d.text((w // 2, h // 2 + 2), text, font=self.big, anchor="mm", fill=digits)

            # draining bar at the bottom
            bw = int(round((w - 4) * frac))
            d.rectangle([2, h - 6, w - 3, h - 3], outline=tuple(int(c * 0.25) for c in digits))
            if bw > 0:
                d.rectangle([2, h - 6, 1 + bw, h - 3], fill=tuple(int(c * 0.6) for c in digits))
        else:
            # time's up: slow 1 Hz breathe, never a strobe
            pulse = 0.55 + 0.45 * (0.5 + 0.5 * np.cos(2 * np.pi * t))
            c = tuple(int(v * k * pulse) for v in (255, 40, 20))
            d.text((w // 2, h // 2 - 7), "TIME'S", font=self.big if h >= 64 else self.small, anchor="mm", fill=c)
            d.text((w // 2, h // 2 + 10), "UP", font=self.big if h >= 64 else self.small, anchor="mm", fill=c)
        if MIRROR == "on":
            img = img.transpose(Image.FLIP_LEFT_RIGHT)
        return np.asarray(img, dtype=np.uint8)
