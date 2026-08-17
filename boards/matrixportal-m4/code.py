# MatrixPortal M4: tri-mode display for 64x32 HUB75 matrix.
#
# Modes, switched automatically:
#   gif    -- no USB stream: loop a gif from flash (gifio.OnDiskGif), so the
#             board runs standalone on any USB power source. The playlist is
#             every /gifs/*.gif (alphabetical), or /play.gif if that directory
#             is absent. The two side buttons switch pattern: UP = next,
#             DOWN = previous, effective within one frame. The choice is kept
#             in microcontroller.nvm so it survives unplugging.
#   server -- wall power only: every 45 s the board asks led-visualsgen (over
#             WiFi, conditional GET with If-None-Match) whether a newer loop
#             has been baked, caches it as /server.gif and plays that instead
#             of the playlist. A button press drops back to the playlist until
#             a *new* etag lands; three failed polls in a row do the same.
#             Never runs while a USB host is attached -- the Mac owns the
#             flash then, and modalities 1+3 are the point of that cable.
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

import gc
import os
import storage
import supervisor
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
NVM_SLOT = 2  # nvm[0] = weather display's metric flag, nvm[1] = the retired
#   playlist-index slot (pre-carousel firmware); using a fresh byte means an
#   old value can never be misread as a carousel position.
IDLE_S = 3.0  # stream silence before falling back to gif

# Server mode (modality 2). The URL is the pinned LoadBalancer address of the
# led-visualsgen Service, e.g. MATRIX_LED_SERVER="http://192.0.2.159:8080".
SERVER_BASE = os.getenv("MATRIX_LED_SERVER")
SERVER_GIF = "/server.gif"  # deliberately outside /gifs: sync-gifs.sh owns that
SERVER_TMP = "/server.gif.tmp"
ETAG_PATH = "/server.etag"
POLL_S = 10.0  # steady-state interval, and the value ANY successful poll
#   returns to — a 304 counts. Discovery latency is the point of this number
#   (commit 02ae9ae picked 10s over 45s for exactly that reason): an
#   idle-backoff ramp that stretched it on unchanged answers was tried and
#   reverted, because it pushed new bakes past 15s. The cost is known and
#   accepted: a 304 blocks the render loop for 472-496 ms (measured 2026-08-17;
#   ESP32SPI spends it on ~15 SPI command round trips and the device is
#   single-threaded, so it cannot be hidden), i.e. ~4.8% of wall time.
POLL_BACKOFF_MAX_S = 60.0  # ceiling for the failure backoff below
#   Failures, not idleness, are what earns a longer interval: each consecutive
#   failure doubles it (10 -> 20 -> 40 -> 60), because a black-holed server
#   costs HTTP_TIMEOUT_S x2 of frozen panel per attempt. One answer of any kind
#   snaps straight back to POLL_S.
#   The first poll is not scheduled at all: it runs at boot, before the
#   carousel starts, because association and the first request are slow (see
#   srv_warmup below).
HTTP_TIMEOUT_S = 3.0  # per-socket timeout. adafruit_requests retries once on
#   top of this, so the worst case is ~2x: a failed poll was measured freezing
#   the panel for 10.9 s at the old 5 s setting.
WIFI_TIMEOUT_S = 12.0
MAX_GIF_BYTES = 700 * 1024  # device flash budget; the server caps at the same
SLOW_POLL_MS = 500  # a poll slower than this prints its cost; the panel is
#   frozen for exactly that long, so it is the number to watch when the
#   animation hitches.
POLL_ON_USB = bool(os.getenv("MATRIX_LED_POLL_ON_USB"))  # diagnostics: poll
#   while the Mac is attached (so the console is readable) but never install —
#   host-owned flash stays untouched. Off unless the key is in settings.toml.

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

def splash():
    """Dim blue->red diagonal gradient = "alive, no gif, no data"."""
    for y in range(HEIGHT):
        for x in range(WIDTH):
            v = ((x >> 2) << 11) | (y >> 1)
            i = (y * WIDTH + x) * 2
            rxbuf[i] = v & 0xFF
            rxbuf[i + 1] = v >> 8
    fb[:] = rxbuf
    matrix.refresh()


splash()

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
if selected >= 64:
    selected = 0  # never-written nvm reads 0xFF; start on black, not garbage


# --------------------------------------------------------------- server mode
#
# Modality 2: led-visualsgen bakes a 64x32 loop in the cluster and the board
# fetches it over WiFi. Everything below is best-effort: any failure leaves
# the local playlist (modality 3) playing and only costs a console line.

srv_url = (SERVER_BASE.rstrip("/") + "/current.gif") if SERVER_BASE else None
srv_session = None  # adafruit_requests.Session, built lazily on the first poll
srv_state = 0  # 0 = untried, 1 = ready, -1 = off for the rest of this session
srv_etag = None  # last etag we successfully stored, from /server.etag
srv_jump = False  # a fresh bake landed: jump the carousel to the server slot
srv_fails = 0  # consecutive poll failures
srv_dark = False  # the panel was blanked for a download and not yet repainted
srv_interval = POLL_S  # current poll interval: POLL_S, doubled per failure
srv_next = time.monotonic() + POLL_S


def srv_off(why):
    """Stop polling for this session (one line, then never again)."""
    global srv_state
    srv_state = -1
    print("srv: %s; polling off" % why)


def flash_writable():
    """True once CircuitPython may write to /.

    boot.py cannot make this call: the USB device stack starts after boot.py,
    so supervisor.runtime.usb_connected is False there on every boot and an
    unconditional remount would take CIRCUITPY away from the Mac. By the time
    the first poll is due, enumeration has long settled.
    """
    if not storage.getmount("/").readonly:
        return True
    if supervisor.runtime.usb_connected:
        return False  # host owns the flash; never fight it
    try:
        storage.remount("/", readonly=False)
    except (RuntimeError, OSError) as err:
        print("srv: cannot remount / writable (%s)" % err)
        return False
    print("srv: / remounted writable (wall power)")
    return True


def srv_connect():
    """Bring up the ESP32 co-processor and an HTTP session. False = give up."""
    global srv_session, srv_state
    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    password = os.getenv("CIRCUITPY_WIFI_PASSWORD")
    if not ssid:
        srv_off("no CIRCUITPY_WIFI_SSID in settings.toml")
        return False
    try:
        import adafruit_connection_manager
        import adafruit_requests
        from adafruit_esp32spi import adafruit_esp32spi

        esp = adafruit_esp32spi.ESP_SPIcontrol(
            board.SPI(),
            digitalio.DigitalInOut(board.ESP_CS),
            digitalio.DigitalInOut(board.ESP_BUSY),
            digitalio.DigitalInOut(board.ESP_RESET),
            digitalio.DigitalInOut(board.ESP_GPIO0),
        )
        if not esp.is_connected:
            esp.connect_AP(ssid, password, timeout_s=WIFI_TIMEOUT_S)
        pool = adafruit_connection_manager.get_radio_socketpool(esp)
        ssl_context = adafruit_connection_manager.get_radio_ssl_context(esp)
        srv_session = adafruit_requests.Session(pool, ssl_context)
        print("srv: wifi %s, ip %s" % (ssid, esp.pretty_ip(esp.ip_address)))
    except Exception as err:
        # Broad for the same reason as srv_fetch: OSError covers a wrong
        # password, a missing SSID and an unresponsive ESP32, ImportError a
        # missing /lib bundle, but the ESP32SPI and connection-manager stacks
        # raise their own types too, and none of them may stop the panel.
        srv_off("wifi unavailable (%s)" % err)
        return False
    srv_state = 1
    gc.collect()
    return True


def srv_drop_tmp():
    """Remove a half-written download; a failed poll must change nothing."""
    try:
        os.remove(SERVER_TMP)
    except OSError:
        pass


def srv_discard():
    """Throw away a cached bake we cannot play; the next poll refetches it."""
    global srv_etag
    srv_etag = None
    for path in (SERVER_GIF, ETAG_PATH):
        try:
            os.remove(path)
        except OSError:
            pass


def srv_download(resp, length):
    """Stream the body into SERVER_TMP. Bytes written, or -1 if it is not a gif.

    The panel goes black with a white bottom-row progress bar for the whole
    transfer. This only ever runs once a 200 body has started, so 304s and
    connection failures never touch the display; afterwards the next frame
    blit (the new gif, the old loop, or srv_repaint_fallback's splash)
    repaints the panel.

    Never buffers the whole response: 1 KB at a time, straight to flash.
    A dirty reused socket is adafruit_requests' problem: the library
    detects that on the next request (its reused-socket 'H' probe fails),
    drops the socket and retries once, so the next poll is unaffected.
    """
    global srv_dark
    got = 0
    bad = False
    head = b""  # a short first read must not fail the magic check
    fb[:] = bytes(FRAME_BYTES)  # loading = black + progress, not a frozen frame
    matrix.refresh()
    srv_dark = True
    lit = 0
    row = (HEIGHT - 1) * WIDTH * 2  # bottom row, RGB565 little-endian
    with open(SERVER_TMP, "wb") as out:
        for part in resp.iter_content(1024):
            if len(head) < 6:
                head += part[:6 - len(head)]
                if len(head) == 6 and head not in (b"GIF87a", b"GIF89a"):
                    bad = True
                    break
            got += len(part)
            if got > length:
                bad = True  # server oversold Content-Length; distrust the lot
                break
            out.write(part)
            want = WIDTH * got // length
            if want > lit:
                while lit < want:
                    o = row + lit * 2
                    fb[o] = 0xFF
                    fb[o + 1] = 0xFF
                    lit += 1
                matrix.refresh()
    return -1 if bad or len(head) < 6 else got


def srv_repaint_fallback():
    """A failed download may have left the panel black. The gif loop repaints
    itself on its next frame; only the nothing-playable case needs rescuing,
    or the panel would sit dark until the next successful poll."""
    global srv_dark
    if not srv_dark:
        return
    srv_dark = False
    if not srv_gif_present() and not scan_playlist():
        splash()


def srv_store_etag(etag):
    """Persist the etag next to the gif so a reboot does not refetch it."""
    global srv_etag
    srv_etag = etag
    try:
        with open(ETAG_PATH, "w") as f:
            f.write(etag if etag else "")
    except OSError as err:
        print("srv: cannot write %s (%s)" % (ETAG_PATH, err))


def srv_fetch(release=None, may_install=True):
    """One conditional GET. True when the server answered usefully.

    `release` (optional) is called exactly once, immediately before anything
    touches the flash, so a caller that has /server.gif open through gifio can
    hand the file back. It is NOT called on a 304, an error, or a refusal —
    which is the whole point: the common poll leaves the player running.

    `may_install=False` (POLL_ON_USB diagnostics) answers the same conditional
    GET but never writes: a 200 is acknowledged and dropped.
    """
    global srv_dark, srv_jump
    headers = {"Accept": "image/gif"}
    # Tell the server how large a gif can end up INSTALLED: free space plus
    # the current /server.gif, because the old one is deleted first when a
    # replacement would not fit beside it (below). Without adding the old
    # gif's own size back, a large cached loop could never be replaced by
    # another large one. The server refuses oversize bakes and uploads at
    # accept time; the checks below are the local backstop.
    free = None
    old_size = 0
    try:
        st = os.statvfs("/")
        free = st[1] * st[4]  # f_frsize * f_bavail
        try:
            old_size = os.stat(SERVER_GIF)[6]
        except OSError:
            old_size = 0
        headers["X-Flash-Free"] = str(free + old_size)
    except (OSError, AttributeError):
        pass
    if srv_etag and srv_gif_present():
        headers["If-None-Match"] = srv_etag
    resp = None
    try:
        resp = srv_session.get(srv_url, headers=headers, timeout=HTTP_TIMEOUT_S)
        code = resp.status_code
        if code == 304:
            resp.close()
            return True
        if code != 200:
            resp.close()
            print("srv: http %d" % code)
            return False
        if not may_install:
            resp.close()
            print("srv: 200 with a new bake; not installing (host owns flash)")
            return True
        etag = resp.headers.get("etag")
        length = int(resp.headers.get("content-length") or 0)
        if length <= 0 or length > MAX_GIF_BYTES:
            resp.close()
            print("srv: refusing %d bytes" % length)
            return False
        if free is not None and length > free + old_size - 8192:
            resp.close()
            print("srv: refusing %d bytes (only %d installable)"
                  % (length, free + old_size))
            return False
        if release is not None:
            release()  # from here on we write: the old gif must be closed
        if free is not None and length > free - 8192:
            # Fits the budget but not beside the old gif: sacrifice the
            # rollback copy to make room. A failed transfer then just means
            # the playlist plays until the next poll refetches (no etag file
            # match without the gif, so the refetch is unconditional).
            print("srv: deleting old gif to make room (%d free, need %d)"
                  % (free, length))
            srv_discard()
        got = srv_download(resp, length)
        resp.close()
    except Exception as err:
        # Deliberately broad: adafruit_requests raises its own OutOfRetries,
        # which is not an OSError, and a socket timeout used to take code.py
        # down with it ("OutOfRetries: Repeated socket failures" -> "Code done
        # running", panel frozen on its last frame until a power cycle). No
        # network fault may cost more than one skipped poll.
        if resp is not None:
            resp.close()
        srv_drop_tmp()
        srv_repaint_fallback()
        print("srv: fetch failed (%s)" % err)
        return False
    finally:
        gc.collect()
    if got != length:
        srv_drop_tmp()
        srv_repaint_fallback()
        print("srv: bad download (%d of %d bytes)" % (got, length))
        return False
    try:
        # FAT has no atomic replace: unlink first, then rename. The window
        # where neither name exists is microseconds and /server.gif is only
        # ever opened between frames, never while it is being replaced.
        try:
            os.remove(SERVER_GIF)
        except OSError:
            pass
        os.rename(SERVER_TMP, SERVER_GIF)
    except OSError as err:
        srv_drop_tmp()
        srv_repaint_fallback()
        print("srv: cannot install %s (%s)" % (SERVER_GIF, err))
        return False
    srv_dark = False  # the fresh gif's first frame repaints on the next blit
    srv_jump = True  # a new bake always wins the panel back
    srv_store_etag(etag)
    print("srv: new gif, %d bytes, etag %s" % (length, etag))
    return True


def srv_poll(release=None):
    """Ask the server for a newer loop. Never raises; always reschedules.

    Scheduling: POLL_S while the server answers — a 304 is an answer and keeps
    the interval there, because discovery latency is what this number buys.
    Consecutive failures double it up to POLL_BACKOFF_MAX_S, since each failed
    attempt freezes the render loop for the socket timeout (x2 with the retry
    adafruit_requests does internally); the first success resets it.

    `release` is forwarded to srv_fetch: see there for why it matters.
    """
    global srv_next, srv_fails, srv_interval
    srv_next = time.monotonic() + srv_interval  # rescheduled again on the way
    #   out; this covers the early returns below
    if srv_state < 0 or srv_url is None:
        return
    may_install = flash_writable()
    if not may_install and not POLL_ON_USB:
        srv_off("flash is host-owned (USB attached)")
        return
    if srv_state == 0 and not srv_connect():
        return
    t0 = time.monotonic()
    ok = srv_fetch(release, may_install)
    cost = int((time.monotonic() - t0) * 1000)
    if POLL_ON_USB or cost >= SLOW_POLL_MS:
        # The panel is frozen for exactly this long unless the poll installed
        # something (in which case the download's progress bar owns the panel).
        print("srv: poll %d ms%s" % (cost, "" if ok else " (failed)"))
    if ok:
        srv_fails = 0
        srv_interval = POLL_S  # any answer, 304 included, restores the cadence
    else:
        srv_fails += 1
        srv_interval = min(POLL_S * (2 ** srv_fails), POLL_BACKOFF_MAX_S)
        print("srv: %d failed poll%s; next in %ds"
              % (srv_fails, "" if srv_fails == 1 else "s", srv_interval))
    srv_next = time.monotonic() + srv_interval


def srv_due():
    """True when a poll is owed. Checked once per gif frame; must stay cheap."""
    return srv_state >= 0 and srv_url is not None and time.monotonic() >= srv_next


def srv_gif_present():
    try:
        os.stat(SERVER_GIF)
    except OSError:
        return False
    return True


if srv_url is None:
    print("srv: MATRIX_LED_SERVER unset; local playlist only")
else:
    try:
        with open(ETAG_PATH) as f:
            srv_etag = f.read(128).strip() or None
    except OSError:
        srv_etag = None
    print("srv: %s, cached gif %s, etag %s"
          % (srv_url, "yes" if srv_gif_present() else "no", srv_etag))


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


def open_gif(path):
    """Start decoding `path` onto the panel. Returns the gif, or None.

    Kept separate from run_gif so a server poll can happen between frames
    WITHOUT closing the decoder: the object keeps its own decode position, so
    resuming is free and the animation never jumps back to frame 0.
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
    return gif


def close_gif(gif):
    """Detach the bitmap and hand the file back to the filesystem."""
    display.root_group = displayio.Group()
    gif.deinit()


def run_gif(gif):
    """Blit frames until something interrupts.

    0 = stream bytes arrived, -1/+1 = button, 2 = a server poll is owed. The
    caller polls at ITS stack depth, not ours: the adafruit_requests ->
    esp32spi chain is ~11 Python frames deep and one extra caller frame
    exhausts CircuitPython's fixed pystack (measured: `RuntimeError: pystack
    exhausted` inside _wait_spi_char).
    """
    next_t = time.monotonic()
    report_t = next_t
    shown = 0
    worst = 0.0  # longest decode+blit in this report window: pauses have to be
    #   attributed to something, and this separates a slow frame (flash read, gc)
    #   from the poll's own ~480 ms stall.
    while True:
        if ser is not None and ser.in_waiting:
            return 0
        step = button_step()
        if step:
            return step
        if srv_due():
            return 2
        work_t = time.monotonic()
        delay = gif.next_frame()
        display.refresh(minimum_frames_per_second=0)
        work = time.monotonic() - work_t
        if work > worst:
            worst = work
        shown += 1
        next_t += delay
        now = time.monotonic()
        d = next_t - now
        if d > 0:
            time.sleep(d)
        else:
            next_t = time.monotonic()  # decode slower than gif delay
        if now - report_t >= 5.0:
            print("gif: %.1f fps, worst frame %d ms, %d B free"
                  % (shown / (now - report_t), worst * 1000, gc.mem_free()))
            shown = 0
            worst = 0.0
            report_t = now


def black_hold():
    """The "off" slot: dark panel that still honors every interrupt."""
    fb[:] = bytes(FRAME_BYTES)
    matrix.refresh()
    print("gif: black (panel off; buttons, stream and polls still live)")
    while True:
        if ser is not None and ser.in_waiting:
            return 0
        step = button_step()
        if step:
            return step
        if srv_due():
            # Nothing is open here, so poll in place: only a fresh bake (which
            # sets srv_jump) is worth leaving the black slot for, and staying
            # put keeps this from reprinting its banner every POLL_S.
            srv_poll()
            if srv_jump:
                return 2
            continue
        time.sleep(0.05)


def build_slots():
    """The button carousel: black, the cached server gif, then /gifs."""
    slots = [None]  # None = the black slot
    if srv_gif_present():
        slots.append(SERVER_GIF)
    slots.extend(scan_playlist())
    return slots


# The gif the carousel currently owns, as a module global rather than a local
# of gif_mode: srv_poll has to be called from gif_mode's own frame (the
# requests/esp32spi chain is ~11 Python frames deep and one more caller
# exhausts CircuitPython's fixed pystack), so the release hook it passes down
# cannot be a closure over a deeper scope.
open_gif_obj = None
open_gif_released = False


def release_slot():
    """Close the playing gif so a poll may rewrite /server.gif.

    srv_fetch calls this only when a 200 is about to be written: gifio holds
    the file open and FAT cannot have it swapped underneath. A 304 — every
    poll but the rare one — never gets here, so the decoder keeps its position
    and the animation does not restart at frame 0.
    """
    global open_gif_obj, open_gif_released
    if open_gif_obj is None:
        return
    close_gif(open_gif_obj)
    open_gif_obj = None
    open_gif_released = True


def gif_mode():
    """Run the carousel until stream bytes arrive.

    UP/DOWN move through build_slots(), wrapping; the position persists in
    nvm. A fresh bake (srv_jump) pulls the selection to the server slot; an
    undecodable server gif is discarded so its slot vanishes; undecodable
    playlist entries are skipped, and a whole failed lap parks on black
    (which keeps polling) instead of spinning.
    """
    global selected, srv_jump, open_gif_obj, open_gif_released
    failed = 0
    announced = -1
    while True:
        slots = build_slots()
        if srv_jump:
            srv_jump = False
            if SERVER_GIF in slots:
                selected = slots.index(SERVER_GIF)
                remember(selected)
        if len(slots) != announced:
            announced = len(slots)
            print("gif: carousel = black, %s%d local"
                  % ("server, " if SERVER_GIF in slots else "", len(slots) - (2 if SERVER_GIF in slots else 1)))
        selected %= len(slots)
        path = slots[selected]
        if path is None:
            step = black_hold()
        else:
            # Playback and the poll both live in this frame: run_gif returns 2
            # when a poll is owed, srv_poll runs here (shallow enough for the
            # esp32spi chain), and only release_slot ends the slot early.
            open_gif_obj = open_gif(path)
            open_gif_released = False
            if open_gif_obj is None:
                step = None
            else:
                while True:
                    step = run_gif(open_gif_obj)
                    if step != 2:
                        break
                    srv_poll(release_slot)
                    if open_gif_released:
                        print("gif: new server gif")
                        break
                if open_gif_obj is not None:
                    close_gif(open_gif_obj)
                    open_gif_obj = None
                if step != 2:
                    print("gif: %s" % ("stream data arrived" if step == 0
                                       else "button switch"))
        if step == 0:
            return
        if step == 2:
            # A poll installed something: rebuild the slots and let srv_jump
            # pull the selection over.
            failed = 0
            continue
        if step is None:  # only a failed open lands here
            if path == SERVER_GIF:
                print("srv: %s will not decode; dropping it" % SERVER_GIF)
                srv_discard()
                continue
            failed += 1
            if failed >= len(slots):
                selected = 0  # a whole bad lap: park on black, keep polling
                remember(selected)
                failed = 0
                continue
            step = 1
        else:
            failed = 0
        selected = (selected + step) % len(slots)
        remember(selected)


print("matrix-stream ready: %dx%d, %d bytes/frame" % (WIDTH, HEIGHT, FRAME_BYTES))

# Associate and prime the session before any animation starts. Measured
# 2026-08-17 on the panel: esp.connect_AP blocks ~11 s and the first request on
# a fresh session another 3.9 s, against 456-459 ms for every poll after it.
# Spent here the panel is still dark and it reads as boot; spent on the first
# scheduled poll (the old POLL_FIRST_S = 5 s) it was a ~15 s freeze in the
# middle of a running animation — the "pause after loading". A bake waiting on
# the server is therefore also installed before the first frame is shown, and
# srv_poll leaves the steady cadence scheduled POLL_S from now.
srv_poll()

while True:
    gif_mode()  # returns only when stream bytes arrive (never, with no CDC)
    stream_until_idle()
