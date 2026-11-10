# Hardware stand-ins so boards/matrixportal-m4/app.py imports under the unix
# MicroPython port. Run by probe.py, never by hand. Each stub allocates about
# what the real object costs in the gc heap where that matters (the decoder's
# 24 KB + 4 KB), and nothing where it does not (the matrix framebuffer lives
# outside the heap on the board).
import gc
import sys


class _Mod:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _Pin:
    pass


board = _Mod(**{n: _Pin() for n in (
    "MTX_R1 MTX_G1 MTX_B1 MTX_R2 MTX_G2 MTX_B2 MTX_ADDRA MTX_ADDRB MTX_ADDRC "
    "MTX_ADDRD MTX_CLK MTX_LAT MTX_OE BUTTON_UP BUTTON_DOWN ESP_CS ESP_BUSY "
    "ESP_RESET ESP_GPIO0").split()})
board.SPI = lambda: None


class Pull:
    UP = 1


class DigitalInOut:
    def __init__(self, pin):
        self.value = True

    def switch_to_input(self, pull=None):
        pass


class Group:
    def __init__(self):
        self.items = []

    def append(self, x):
        self.items.append(x)


class TileGrid:
    def __init__(self, bmp, pixel_shader=None):
        self.b = bmp


class ColorConverter:
    def __init__(self, input_colorspace=None):
        pass


class Colorspace:
    RGB565_SWAPPED = 1


class FramebufferDisplay:
    def __init__(self, fb, auto_refresh=False):
        self.root_group = None

    def refresh(self, minimum_frames_per_second=0):
        pass


class RGBMatrix:
    def __init__(self, width, height, **kw):
        self._buf = bytearray(width * height * 2)

    def refresh(self):
        pass


class OnDiskGif:
    """gifio.OnDiskGif as the heap sees it: a file object, then the GIFIMAGE
    struct ("allocating 24024 bytes", measured on the board), then the bitmap."""

    def __init__(self, path):
        self.f = open(path, "rb")
        self.img = bytearray(24024)
        self.bitmap = bytearray(4096)
        self.width, self.height, self.frame_count = 64, 32, 10

    def next_frame(self):
        return 0.04

    def deinit(self):
        self.f.close()
        self.img = self.bitmap = None


class Bitmap:
    """The two 64x32 RGB565 blend buffers app.py makes at import (0.27.0):
    allocated for real, so the heap numbers carry their 8 KB."""

    def __init__(self, w, h, colors):
        self.buf = bytearray(w * h * (2 if colors > 256 else 1))


class _Runtime:
    usb_connected = False


class _Mount:
    readonly = True


import time as _time  # noqa: E402

_t0 = _time.ticks_ms()
import os as _os  # noqa: E402


class os:
    getenv = staticmethod(lambda k: 4096 if k == "CIRCUITPY_PYSTACK_SIZE" else None)
    listdir = staticmethod(_os.listdir)
    stat = staticmethod(_os.stat)
    remove = staticmethod(_os.remove)
    rename = staticmethod(_os.rename)
    statvfs = staticmethod(getattr(_os, "statvfs", lambda p: (512, 512, 1000, 500, 500)))
    sync = staticmethod(lambda: None)


for _name, _mod in dict(
        board=board,
        # app.py imports it for the brightness blend (0.27.0); the probe was
        # written before that and failed at import until 2026-11-10.
        bitmaptools=_Mod(alphablend=lambda *a, **k: None),
        digitalio=_Mod(Pull=Pull, DigitalInOut=DigitalInOut),
        displayio=_Mod(release_displays=lambda: None, Group=Group, TileGrid=TileGrid, Bitmap=Bitmap,
                       ColorConverter=ColorConverter, Colorspace=Colorspace),
        framebufferio=_Mod(FramebufferDisplay=FramebufferDisplay),
        rgbmatrix=_Mod(RGBMatrix=RGBMatrix),
        gifio=_Mod(OnDiskGif=OnDiskGif),
        microcontroller=_Mod(nvm=bytearray(b"\xff" * 8), reset=lambda: None),
        supervisor=_Mod(runtime=_Runtime(), reload=lambda: None),
        usb_cdc=_Mod(data=None),
        storage=_Mod(getmount=lambda p: _Mount(), remount=lambda p, readonly=True: None),
        time=_Mod(monotonic=lambda: _time.ticks_diff(_time.ticks_ms(), _t0) / 1000.0,
                  sleep=_time.sleep),
        os=os).items():
    sys.modules[_name] = _mod


def largest():
    """The biggest single allocation the heap can make right now, by
    bisection. Each failed try costs a collection, so the number is what a
    gc.collect() would leave, which is what open_gif sees."""
    lo, hi = 0, gc.mem_free()
    while lo < hi:
        mid = (lo + hi + 1) // 2
        try:
            bytearray(mid)  # garbage at once
            lo = mid
        except MemoryError:
            hi = mid - 1
    gc.collect()
    return lo


def report(tag):
    gc.collect()
    print("%-26s free %6d  largest %6d" % (tag, gc.mem_free(), largest()))
