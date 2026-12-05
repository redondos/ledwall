"""Clock: the time of day in big digits over a slow colour wash that follows the hour.

A live script (live/README.md): runs on the server, streamed to the panel,
nothing written to flash — which is exactly why a clock is allowed here and
never as a baked GIF. The wash is warm at dawn, cold blue at night; the
digits are the panel's own 64 px width, two rows on a square panel.
"""
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
from PIL import Image, ImageDraw, ImageFont

FPS = 2  # the seconds colon blinks; nothing else moves faster

TZ_OFFSET_H = 0.0  # extra hours on top of the zone below; the pod runs on UTC
BRIGHT = 180  # peak channel value of the digits
SECONDS = 1  # 1 = show seconds (HH:MM:SS, smaller digits), 0 = HH:MM
WASH = 0.25  # strength of the background wash, 0 = black behind the digits

KNOBS = {
    "TZ_OFFSET_H": (-12.0, 14.0, 0.5, "frame", "extra hours on top of the configured time zone"),
    "BRIGHT": (40, 255, 5, "frame", "digit brightness"),
    "SECONDS": (0, 1, 1, "frame", "show seconds too"),
    "WASH": (0.0, 1.0, 0.05, "frame", "colour wash behind the digits"),
}


def _zone():
    """$LEDWALL_TZ, an IANA name (e.g. Europe/Madrid), so DST follows the
    calendar; unset or unknown is UTC."""
    try:
        return ZoneInfo(os.environ.get("LEDWALL_TZ") or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


ZONE = _zone()


def _font(size):
    for name in ("DejaVuSansMono-Bold.ttf", "DejaVuSans-Bold.ttf", "Menlo.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


class Clock:
    def __init__(self, geo):
        self.geo = geo
        yy, xx = np.mgrid[0:geo.height, 0:geo.width].astype(np.float32)
        self.xx = xx / max(1, geo.width - 1)
        self.yy = yy / max(1, geo.height - 1)
        self.fonts = {}

    def font(self, size):
        if size not in self.fonts:
            self.fonts[size] = _font(size)
        return self.fonts[size]

    def wash(self, hour):
        """Hour of day -> a two-colour gradient: dawn amber, day sky, dusk
        violet, night deep blue; the gradient slides diagonally."""
        stops = [(0, (10, 10, 40)), (6, (120, 60, 20)), (9, (40, 90, 160)),
                 (17, (150, 70, 40)), (20, (60, 20, 90)), (24, (10, 10, 40))]
        for (h0, c0), (h1, c1) in zip(stops, stops[1:]):
            if h0 <= hour <= h1:
                f = (hour - h0) / (h1 - h0)
                c = [c0[i] + (c1[i] - c0[i]) * f for i in range(3)]
                break
        g = (self.xx * 0.6 + self.yy * 0.4)[:, :, None]
        px = np.empty((self.geo.height, self.geo.width, 3), dtype=np.float32)
        for i in range(3):
            px[:, :, i] = c[i] * (0.4 + 0.6 * g[:, :, 0])
        return px * WASH

    def frame(self, t):
        now = time.time()
        now += (datetime.fromtimestamp(now, ZONE).utcoffset().total_seconds()
                + TZ_OFFSET_H * 3600.0)
        tm = time.gmtime(now)
        hour = tm.tm_hour + tm.tm_min / 60.0
        px = self.wash(hour)
        colon = ":" if int(now) % 2 == 0 else " "
        img = Image.new("L", (self.geo.width, self.geo.height), 0)
        d = ImageDraw.Draw(img)
        if self.geo.height >= 64:
            hm = "%02d%s%02d" % (tm.tm_hour, colon, tm.tm_min)
            f = self.font(20)
            w = d.textlength(hm, font=f)
            d.text(((self.geo.width - w) / 2, 10), hm, font=f, fill=255)
            if SECONDS:
                s = "%02d" % tm.tm_sec
                f2 = self.font(16)
                w2 = d.textlength(s, font=f2)
                d.text(((self.geo.width - w2) / 2, 40), s, font=f2, fill=255)
        else:
            txt = "%02d%s%02d" % (tm.tm_hour, colon, tm.tm_min)
            if SECONDS:
                txt += "%02d" % tm.tm_sec
            f = self.font(18 if not SECONDS else 12)
            w = d.textlength(txt, font=f)
            d.text(((self.geo.width - w) / 2, (self.geo.height - f.size) / 2 - 2),
                   txt, font=f, fill=255)
        mask = np.asarray(img, dtype=np.float32)[:, :, None] / 255.0
        digits = np.array([BRIGHT, BRIGHT, BRIGHT * 0.9], dtype=np.float32)
        px = px * (1.0 - mask) + digits * mask
        return np.clip(px, 0, 255).astype(np.uint8)


def start(geo):
    return Clock(geo)
