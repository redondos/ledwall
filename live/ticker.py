"""Ticker: a message scrolling across the panel, changeable while it runs.

The MESSAGE knob is a string: `set` it from the UI, from hermes, from curl,
and the next pass of the text shows the new words — no bake, no flash
write. Speed and colour are knobs too; the background is a faint moving
grain so a long message never looks frozen between passes.
"""
import numpy as np
from PIL import Image, ImageDraw, ImageFont

FPS = 20

MESSAGE = "LAST CALL"
SPEED = 24.0  # pixels per second
COLOR = "amber"
BRIGHT = 200
GAP_PX = 32  # black gap between passes

KNOBS = {
    "MESSAGE": (200, "str", "the words"),
    "SPEED": (4.0, 80.0, 2.0, "frame", "scroll speed, px/s"),
    "COLOR": (["amber", "white", "green", "cyan", "red"], "enum", "text colour"),
    "BRIGHT": (40, 255, 5, "frame", "text brightness"),
}

COLORS = {"amber": (1.0, 0.65, 0.1), "white": (1.0, 1.0, 0.9), "green": (0.3, 1.0, 0.4),
          "cyan": (0.2, 0.9, 1.0), "red": (1.0, 0.2, 0.15)}


def _font(size):
    for name in ("DejaVuSans-Bold.ttf", "DejaVuSansMono-Bold.ttf", "Menlo.ttc"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


class Ticker:
    def __init__(self, geo):
        self.geo = geo
        self.font = _font(max(10, geo.height // 2 - 2))
        self.rendered = None
        self.strip = None
        self.rng = np.random.default_rng(1)
        self.grain = self.rng.random((geo.height, geo.width)).astype(np.float32)

    def render_strip(self):
        text = MESSAGE.strip() or " "
        probe = ImageDraw.Draw(Image.new("L", (1, 1)))
        w = int(probe.textlength(text, font=self.font)) + 2
        img = Image.new("L", (w, self.geo.height), 0)
        d = ImageDraw.Draw(img)
        bbox = d.textbbox((0, 0), text, font=self.font)
        y = (self.geo.height - (bbox[3] - bbox[1])) // 2 - bbox[1]
        d.text((1, y), text, font=self.font, fill=255)
        self.strip = np.asarray(img, dtype=np.float32) / 255.0
        self.rendered = MESSAGE

    def frame(self, t):
        if self.rendered != MESSAGE:
            self.render_strip()
        w = self.geo.width
        period = self.strip.shape[1] + GAP_PX
        x0 = int(t * SPEED) % period
        # the window [x0, x0+w) over the repeating strip+gap
        cols = (np.arange(w) + x0) % period
        mask = np.where(cols < self.strip.shape[1], self.strip[:, np.minimum(cols, self.strip.shape[1] - 1)], 0.0)
        c = np.array(COLORS[COLOR], dtype=np.float32) * BRIGHT
        px = mask[:, :, None] * c[None, None, :]
        # grain: a faint drifting field so the panel reads as alive in the gap
        shift = int(t * 3) % w
        g = np.roll(self.grain, shift, axis=1)[:, :, None] * 6.0
        px = np.maximum(px, g * np.array([0.6, 0.5, 1.0], dtype=np.float32))
        return np.clip(px, 0, 255).astype(np.uint8)


def start(geo):
    return Ticker(geo)
