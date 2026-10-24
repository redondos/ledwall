"""Test patterns: plasma, sweep, fire, particles and captioned text.

`make_test_renderer(pattern, text, bg, geo)` -> (render(t) -> HxWx3 uint8,
loop_seconds | None). Periodic patterns report the exact period after which
they repeat so the GIF export can loop them without a crossfade.
"""
import math
from fractions import Fraction

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from ledwall.geometry import Geometry

PATTERNS = ("plasma", "sweep", "fire", "particles", "text")
BACKGROUNDS = ("plasma", "sweep", "fire", "particles")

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


# First path that loads wins, so on macOS the system faces win; the DejaVu
# entries are what the visualsgen image installs (fonts-dejavu-core). Without
# any of them PIL's ~6px bitmap default renders unreadable captions.
_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Verdana Bold.ttf",
    "/System/Library/Fonts/Supplemental/Tahoma Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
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


def _build_text_levels(text: str, geo: Geometry) -> tuple[np.ndarray, int, bool]:
    """Render text once at every blur level.

    Returns (levels[L, geo.height, strip_w] float32 0..1, strip_w, static).
    Static & centered when it fits the panel; otherwise a marquee strip
    with a half-panel gap before the wrap.
    """
    font = None
    static = False
    for size in range(20, 9, -1):
        candidate = _find_font(size)
        tw, th, bbox = _measure(candidate, text)
        if tw <= geo.width - 2 and th <= geo.height - 2:
            font, static = candidate, True
            break
    if font is None:
        font = _find_font(14)
        tw, th, bbox = _measure(font, text)
    strip_w = geo.width if static else tw + geo.width // 2
    img = Image.new("L", (strip_w, geo.height), 0)
    draw = ImageDraw.Draw(img)
    x = ((strip_w - tw) // 2 if static else 0) - bbox[0]
    y = (geo.height - th) // 2 - bbox[1]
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


def sweep_period(geo: Geometry) -> float:
    """One full crossing; divides the 6s text cycle -> exact loop."""
    return geo.width / SWEEP_PX_PER_S


def _make_sweep(level: float, trail: float, geo: Geometry):
    """Single bright column marching right, with a dim one-pixel trail."""

    def render(t):
        col = int(t * SWEEP_PX_PER_S) % geo.width
        px = np.zeros((geo.height, geo.width, 3), dtype=np.float32)
        px[:, col] = level
        px[:, (col - 1) % geo.width] = trail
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


def _make_particles(geo: Geometry, level: float = 1.0):
    """Drifting particle swarm: (render(t) -> HxWx3 float32 0..255, period).

    Positions wrap on the panel torus, so a particle leaving the right edge
    glows back in on the left instead of popping.
    """
    rng = np.random.default_rng(7)
    n = PARTICLE_COUNT
    x0 = rng.uniform(0, geo.width, n).astype(np.float32)
    y0 = rng.uniform(0, geo.height, n).astype(np.float32)
    # Whole-panel crossings per loop: integer counts keep the wrap seamless.
    vx = (rng.choice([-2, -1, 1, 2], n) * geo.width / PARTICLE_PERIOD).astype(np.float32)
    vy = (rng.choice([-1, 0, 0, 1], n) * geo.height / PARTICLE_PERIOD).astype(np.float32)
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

    yy = np.arange(geo.height, dtype=np.float32)[:, None, None]
    xx = np.arange(geo.width, dtype=np.float32)[None, :, None]

    def render(t):
        w = np.sin(wobble_k * 2.0 * np.pi * t / PARTICLE_PERIOD + wobble_phase)
        cx = (x0 + vx * t + PARTICLE_WOBBLE * w * nx) % geo.width
        cy = (y0 + vy * t + PARTICLE_WOBBLE * w * ny) % geo.height
        # Signed toroidal deltas: wrap on both axes so edge crossings stay
        # smooth and the streak keeps its orientation across the seam.
        dx = (xx - cx + geo.width * 0.5) % geo.width - geo.width * 0.5
        dy = (yy - cy + geo.height * 0.5) % geo.height - geo.height * 0.5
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


def _make_fire(geo: Geometry):
    """Doom-style fire: heat propagates upward with random decay and lateral
    wander; palette runs black -> red -> orange -> yellow -> white.

    render(t) ignores t: the simulation advances one step per call, so frames
    must be pulled in order (which both the streamer and the export do).
    """
    rng = np.random.default_rng()
    w, h = geo.width, geo.height
    heat = np.zeros((h + 1, w), dtype=np.int16)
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
    row_idx = np.arange(h)[:, None]
    col_base = np.arange(w)[None, :]

    def render(t):
        heat[h] = rng.integers(170, 256, w)  # flickering fuel row
        shift = rng.integers(-1, 2, (h, w))
        decay = rng.integers(0, 14, (h, w), dtype=np.int16)
        src = heat[1:][row_idx, (col_base + shift) % w]
        np.clip(src - decay, 0, 255, out=heat[:h])
        return palette[heat[:h].astype(np.uint8)]

    return render


def _make_background(bg: str, xx, yy, geo: Geometry):
    """Text backdrop: (render(t) -> HxWx3 float32, loop_seconds or None).

    Dimmed so the caption stays legible on top.
    """
    if bg == "sweep":
        return _make_sweep(110.0, 30.0, geo), sweep_period(geo)
    if bg == "fire":
        fire = _make_fire(geo)
        return lambda t: fire(t).astype(np.float32) * 0.5, None
    if bg == "particles":
        return _make_particles(geo, 0.75)
    return lambda t: _plasma(xx, yy, t) * 0.35, PLASMA_PERIOD


def make_test_renderer(pattern: str, text: str, bg: str, geo: Geometry):
    """Build a frame renderer: (render(t) -> HxWx3 uint8, loop_seconds).

    loop_seconds is the exact period after which the animation repeats
    seamlessly, or None for stochastic/aperiodic patterns (fire, marquee
    text), which the GIF export instead wraps with a crossfade.
    """
    yy, xx = np.mgrid[0:geo.height, 0:geo.width].astype(np.float32)

    if pattern == "sweep":
        sweep = _make_sweep(255.0, 60.0, geo)
        return lambda t: sweep(t).astype(np.uint8), sweep_period(geo)

    if pattern == "fire":
        return _make_fire(geo), None

    if pattern == "particles":
        particles, period = _make_particles(geo)
        return lambda t: particles(t).astype(np.uint8), period

    if pattern == "text":
        text_levels, text_strip_w, text_static = _build_text_levels(text, geo)
        text_cols = np.arange(geo.width)
        backdrop, bg_period = _make_background(bg, xx, yy, geo)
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
