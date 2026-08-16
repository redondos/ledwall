# MatrixPortal M4: dual-mode display for 64x32 HUB75 matrix.
#
# Modes, switched automatically:
#   gif    -- no USB stream: loop a gif from flash (gifio.OnDiskGif), so the
#             board runs standalone on any USB power source. The playlist is
#             every /gifs/*.gif (alphabetical), or /play.gif if that directory
#             is absent. The two side buttons switch pattern: UP = next,
#             DOWN = previous, effective within one frame. The choice is kept
#             in microcontroller.nvm so it survives unplugging.
#   stream -- bytes arriving on usb_cdc.data: live frames from bridge.py.
#             3s of silence falls back to gif mode. Buttons do nothing here;
#             the host owns the picture.
#
# Stream protocol (host -> usb_cdc.data), 8-byte header + payload:
#   A5 5A C3 3C <len_lo> <len_hi> <~len_lo> <~len_hi> <payload>
# The length complement makes headers self-validating: payload bytes that
# happen to contain the magic cannot masquerade as a frame boundary.
# Payload: 4096 bytes = 64x32 RGB565 little-endian, row-major, top-left first.
#
# Fast paths: memoryview(RGBMatrix).cast("B") is the writable framebuffer
# (single C-level copy per streamed frame; refresh() swaps Protomatter's
# double buffer atomically). GIF frames decode in C via gifio into a
# displayio TileGrid (RGB565_SWAPPED). Resync after stream interruption
# scans with bytes.find() at C speed and costs at most one frame.

import os
import time

import board
import digitalio
import displayio
import framebufferio
import gifio
import microcontroller
import rgbmatrix
import usb_cdc

WIDTH = 64
HEIGHT = 32
FRAME_BYTES = WIDTH * HEIGHT * 2  # RGB565
MAGIC = b"\xa5\x5a\xc3\x3c"
GIF_DIR = "/gifs"
GIF_FALLBACK = "/play.gif"  # single-gif layout, still supported
NVM_SLOT = 1  # nvm[0] is the weather display's metric flag; don't clobber it
IDLE_S = 3.0  # stream silence before falling back to gif

displayio.release_displays()
matrix = rgbmatrix.RGBMatrix(
    width=WIDTH,
    height=HEIGHT,
    bit_depth=4,
    rgb_pins=[
        board.MTX_R1, board.MTX_G1, board.MTX_B1,
        board.MTX_R2, board.MTX_G2, board.MTX_B2,
    ],
    addr_pins=[board.MTX_ADDRA, board.MTX_ADDRB, board.MTX_ADDRC, board.MTX_ADDRD],
    clock_pin=board.MTX_CLK,
    latch_pin=board.MTX_LAT,
    output_enable_pin=board.MTX_OE,
)
display = framebufferio.FramebufferDisplay(matrix, auto_refresh=False)
fb = memoryview(matrix).cast("B")  # byte view of the RGB565 framebuffer

rxbuf = bytearray(FRAME_BYTES)
rxmv = memoryview(rxbuf)
header = bytearray(8)
hmv = memoryview(header)
chunk = bytearray(1024)
chunk_mv = memoryview(chunk)

# Startup splash: dim blue->red diagonal gradient = "alive, no gif, no data".
for y in range(HEIGHT):
    for x in range(WIDTH):
        v = ((x >> 2) << 11) | (y >> 1)
        i = (y * WIDTH + x) * 2
        rxbuf[i] = v & 0xFF
        rxbuf[i + 1] = v >> 8
fb[:] = rxbuf
matrix.refresh()

ser = usb_cdc.data
if ser is not None:
    ser.timeout = 0.25  # short waits so idle detection stays responsive
else:
    print("usb_cdc.data disabled; gif-only mode (RESET runs boot.py)")

# Side buttons: both idle high through internal pull-ups, grounded when
# pressed. Polled once per gif frame (~40 ms), which is slower than any
# contact bounce, so edge detection alone debounces them.
btn_prev = digitalio.DigitalInOut(board.BUTTON_DOWN)
btn_prev.switch_to_input(pull=digitalio.Pull.UP)
btn_next = digitalio.DigitalInOut(board.BUTTON_UP)
btn_next.switch_to_input(pull=digitalio.Pull.UP)
held = [False, False]

nvm = microcontroller.nvm  # None on boards without one


def button_step():
    """-1 (DOWN), +1 (UP) on a fresh press, else 0."""
    step = 0
    for i, io in enumerate((btn_prev, btn_next)):
        down = not io.value
        if down != held[i]:
            held[i] = down
            if down:
                step = -1 if i == 0 else 1
    return step


def scan_playlist():
    """Selectable gifs on flash, alphabetical. Empty if there are none."""
    try:
        # Skip macOS AppleDouble sidecars (._name.gif), which are not gifs.
        names = sorted(
            n for n in os.listdir(GIF_DIR)
            if n.endswith(".gif") and not n.startswith(".")
        )
    except OSError:
        names = []
    if names:
        return [GIF_DIR + "/" + n for n in names]
    try:
        os.stat(GIF_FALLBACK)
    except OSError:
        return []
    return [GIF_FALLBACK]


def remember(index):
    """Persist the selection across power loss (nvm write only on change)."""
    if nvm is not None and nvm[NVM_SLOT] != index and index < 256:
        nvm[NVM_SLOT] = index


selected = nvm[NVM_SLOT] if nvm is not None else 0


def read_exact(mv):
    """Fill mv from the stream; False once silent for IDLE_S."""
    got = 0
    last = time.monotonic()
    while got < len(mv):
        n = ser.readinto(mv[got:])
        if n:
            got += n
            last = time.monotonic()
        elif time.monotonic() - last >= IDLE_S:
            return False
    return True


def parse_len(h):
    """Validated payload length from an 8-byte header, or -1."""
    if h[0] != 0xA5 or h[1] != 0x5A or h[2] != 0xC3 or h[3] != 0x3C:
        return -1
    length = h[4] | (h[5] << 8)
    if (length ^ 0xFFFF) != (h[6] | (h[7] << 8)):
        return -1
    return length


def discard(n):
    """Consume and drop n bytes; False on idle timeout."""
    while n > 0:
        m = n if n < 1024 else 1024
        if not read_exact(chunk_mv[:m]):
            return False
        n -= m
    return True


def resync():
    """Position the stream at a frame boundary; False on idle timeout."""
    buf = b""
    last = time.monotonic()
    while True:
        while True:
            i = buf.find(MAGIC)
            if i < 0 or len(buf) < i + 8:
                break
            length = parse_len(memoryview(buf)[i:i + 8])
            if length < 0:
                buf = buf[i + 1:]
                continue
            have = len(buf) - i - 8
            if have >= length:
                buf = buf[i + 8 + length:]  # whole frame buffered; skip it
                continue
            return discard(length - have)
        if len(buf) > 8192:
            buf = buf[-3:]  # keep a possible partial magic
        n = ser.readinto(chunk)
        if n:
            buf += bytes(chunk_mv[:n])
            last = time.monotonic()
        elif time.monotonic() - last >= IDLE_S:
            return False


def stream_until_idle():
    """Live mode: blit frames until the stream goes silent."""
    print("stream: live")
    frames = 0
    t0 = time.monotonic()
    while True:
        if not read_exact(hmv):
            print("stream: idle, back to gif")
            return
        length = parse_len(header)
        if length < 0:
            if not resync():
                print("stream: idle during resync, back to gif")
                return
            continue
        if length != FRAME_BYTES:
            if not discard(length):
                return
            continue
        if not read_exact(rxmv):
            return
        fb[:] = rxbuf
        matrix.refresh()
        frames += 1
        now = time.monotonic()
        if now - t0 >= 5:
            print("rx %.1f fps" % (frames / (now - t0)))
            frames = 0
            t0 = now


def play_gif(path):
    """Play one gif until interrupted.

    Returns 0 when stream bytes arrive, -1/+1 on a button press, None if the
    file cannot be decoded.
    """
    try:
        gif = gifio.OnDiskGif(path)
    except (OSError, ValueError) as err:
        print("gif: cannot play %s (%s)" % (path, err))
        return None
    print("gif: playing %s (%dx%d, %d frames)"
          % (path, gif.width, gif.height, gif.frame_count))
    group = displayio.Group()
    group.append(
        displayio.TileGrid(
            gif.bitmap,
            pixel_shader=displayio.ColorConverter(
                input_colorspace=displayio.Colorspace.RGB565_SWAPPED
            ),
        )
    )
    display.root_group = group
    reason = 0
    try:
        next_t = time.monotonic()
        report_t = next_t
        shown = 0
        while True:
            if ser is not None and ser.in_waiting:
                break
            step = button_step()
            if step:
                reason = step
                break
            delay = gif.next_frame()
            display.refresh(minimum_frames_per_second=0)
            shown += 1
            next_t += delay
            now = time.monotonic()
            d = next_t - now
            if d > 0:
                time.sleep(d)
            else:
                next_t = time.monotonic()  # decode slower than gif delay
            if now - report_t >= 5.0:
                print("gif: %.1f fps" % (shown / (now - report_t)))
                shown = 0
                report_t = now
    finally:
        display.root_group = displayio.Group()  # detach gif bitmap
        gif.deinit()
    print("gif: %s" % ("stream data arrived" if reason == 0 else "button switch"))
    return reason


def gif_mode():
    """Play the selected gif, honoring the buttons, until the stream starts.

    False means there is nothing playable on flash (yet).
    """
    global selected
    playlist = scan_playlist()
    if not playlist:
        return False
    print("gif: %d in playlist" % len(playlist))
    selected %= len(playlist)
    failed = 0
    while failed < len(playlist):
        step = play_gif(playlist[selected])
        if step == 0:
            return True
        if step is None:
            failed += 1  # unreadable: skip forward, give up after a full lap
            step = 1
        else:
            failed = 0
        selected = (selected + step) % len(playlist)
        remember(selected)
    print("gif: no playable gif on flash")
    return False


print("matrix-stream ready: %dx%d, %d bytes/frame" % (WIDTH, HEIGHT, FRAME_BYTES))

while True:
    had_gif = gif_mode()
    if ser is None:
        # gif-only mode; if the gif is missing keep the splash and retry.
        time.sleep(1)
        continue
    if not had_gif and ser.in_waiting == 0:
        time.sleep(0.25)  # no gif on flash: wait quietly for a stream
        continue
    stream_until_idle()
