# MatrixPortal S3: tri-mode display for 64x64 HUB75 matrix.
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
#             a *new* etag lands. Never runs while a USB host is attached --
#             the Mac owns the flash then, and modalities 1+3 are the point
#             of that cable.
#   stream -- live frames from bridge.py over EITHER transport: usb_cdc.data
#             (~57 KB/s, this board's measured USB CDC ceiling) or a TCP
#             socket the board listens on (517 KB/s measured 2026-09-02 with
#             device-s3/probe_tcp.py, ~9x the USB path, which is the whole
#             reason it exists). Whichever speaks first owns the panel; 3s of
#             silence falls back to gif mode. Buttons do nothing here; the
#             host owns the picture.
#
# Stream protocol (host -> usb_cdc.data, or tcp to MATRIX_STREAM_PORT),
# 8-byte header + payload:
#   A5 5A C3 3C <len_lo> <len_hi> <~len_lo> <~len_hi> <payload>
# The length complement makes headers self-validating: payload bytes that
# happen to contain the magic cannot masquerade as a frame boundary. Both
# transports carry identical bytes, so parse_len/resync/discard are shared
# and only the byte source differs (src_read).
# Payload: 8192 bytes = 64x64 RGB565 little-endian, row-major, top-left first.
#
# Fast paths: memoryview(RGBMatrix).cast("B") is the writable framebuffer
# (single C-level copy per streamed frame; refresh() swaps Protomatter's
# double buffer atomically). GIF frames decode in C via gifio into a
# displayio TileGrid (RGB565_SWAPPED). Resync after stream interruption
# scans with bytes.find() at C speed and costs at most one frame.

import gc
import errno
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
HEIGHT = 64
FRAME_BYTES = WIDTH * HEIGHT * 2  # RGB565
MAGIC = b"\xa5\x5a\xc3\x3c"
GIF_DIR = "/gifs"
GIF_FALLBACK = "/play.gif"  # single-gif layout, still supported
NVM_SLOT = 2  # dedicated carousel slot; preserved across power loss
IDLE_S = 3.0  # stream silence before falling back to gif
# The TCP frame port. The USB CDC link on this board caps at 57 KB/s (7 fps
# at 64x64); native WiFi measured 517 KB/s / ~64 fps. The board LISTENS and
# the bridge connects, so the device needs no host address - and mDNS already
# advertises the board. 0 disables it.
STREAM_PORT = int(os.getenv("MATRIX_STREAM_PORT") or "5001")

# Server mode (modality 2). The URL is the pinned LoadBalancer address of the
# led-visualsgen Service, e.g. MATRIX_LED_SERVER="http://192.0.2.159:8080".
SERVER_BASE = os.getenv("MATRIX_LED_SERVER")
# led-visualsgen serves both panels from that one address (the MetalLB pool
# has no spare VIP), so every request is panel-scoped. The prefix is DERIVED
# from this board's own geometry rather than written out: a panel swap that
# changes WIDTH/HEIGHT can then never leave the board fetching the other
# display's loop. The server resolves "64x64" as an alias of its `s3` id.
SERVER_ROOT = "/p/%dx%d" % (WIDTH, HEIGHT)
SERVER_GIF = "/server.gif"  # deliberately outside /gifs: sync-gifs.sh owns that
SERVER_TMP = "/server.gif.tmp"
ETAG_PATH = "/server.etag"
# Server push: the panel holds GET /stream open and the server writes one
# line the moment a bake lands. Native ESP32-S3 Wi-Fi keeps the socket local
# to the main processor; one non-blocking read runs per STREAM_CHECK_S.
STREAM_CHECK_S = 1.0  # between read probes; one frame absorbs the cost
STREAM_RETRY_S = 10.0  # first reconnect delay; doubles per consecutive
#   failure (10 -> 20 -> 40 -> 60), because a black-holed server costs
#   HTTP_TIMEOUT_S of frozen panel per attempt. Any success resets it.
STREAM_RETRY_MAX_S = 60.0
STREAM_SILENCE_S = 60.0  # liveness: the server pings every 25 s, so two
#   missed pings and change means the hold is dead (NAT reaped it, the pod
#   restarted); reconnect rather than trust it.
HTTP_TIMEOUT_S = 3.0
WIFI_TIMEOUT_S = 12.0
MAX_GIF_BYTES = 3 * 1024 * 1024  # 8MB S3 flash leaves room for 64x64 loops
USB_SETTLE_S = 8.0  # how long the boot association below waits for USB
#   enumeration before concluding "no host". usb_connected is False until
#   the host configures the device (measured 2026-08-25: macOS mounts
#   CIRCUITPY at +3.9 s), so reading it earlier steals the flash from an
#   attached Mac for the whole session.
POLL_ON_USB = bool(os.getenv("MATRIX_LED_POLL_ON_USB"))  # diagnostics: run
#   the server stream while the Mac is attached (so the console is readable)
#   but never install — host-owned flash stays untouched. Off unless the key
#   is in settings.toml.

displayio.release_displays()
matrix = rgbmatrix.RGBMatrix(
    width=WIDTH,
    height=HEIGHT,
    bit_depth=4,
    rgb_pins=[
        board.MTX_R1, board.MTX_G1, board.MTX_B1,
        board.MTX_R2, board.MTX_G2, board.MTX_B2,
    ],
    addr_pins=[
        board.MTX_ADDRA, board.MTX_ADDRB, board.MTX_ADDRC, board.MTX_ADDRD,
        board.MTX_ADDRE,
    ],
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
    # 0.25 matches the M4 build. Do not "optimise" this to 0 expecting more
    # throughput: tried and measured on hardware 2026-09-02, timeout 0 (which
    # skips the internal wait loop in CircuitPython 10.3.0's
    # shared-module/usb_cdc/Serial.c) left the rate at exactly 7.0 fps /
    # 57 KB/s. The CDC ceiling is below this layer -- see the S3 link-budget
    # section in README.md.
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
    # Never-written nvm reads 0xFF. Slot 0 is "black = panel off", so mapping
    # unwritten nvm to 0 makes a freshly flashed board boot to a dark panel
    # that is indistinguishable from a wiring, endpoint or address-line fault
    # -- it cost several diagnostic cycles during this board's bring-up on
    # 2026-09-02. Start on the first playable slot instead. A deliberate
    # black (nvm actually written to 0) is still honored and still survives
    # unplugging, which is the behaviour that slot exists for.
    selected = 1


# --------------------------------------------------------------- server mode
#
# Modality 2: led-visualsgen bakes a 64x64 loop and the board
# fetches it over WiFi. Everything below is best-effort: any failure leaves
# the local playlist (modality 3) playing and only costs a console line.

srv_url = ((SERVER_BASE.rstrip("/") + SERVER_ROOT + "/current.gif")
           if SERVER_BASE else None)
# The push channel (GET <SERVER_ROOT>/stream) rides a raw socket, not
# adafruit_requests:
# requests owns request/response lifecycles, and this socket deliberately has
# neither — it is a held connection whose body is an unbounded line stream.
if SERVER_BASE:
    _hp = SERVER_BASE.split("//", 1)[-1].split("/", 1)[0]
    SRV_HOST, _, _p = _hp.partition(":")
    SRV_PORT = int(_p or "80")
else:
    SRV_HOST, SRV_PORT = None, 0
srv_session = None  # adafruit_requests.Session, built lazily by srv_connect
srv_pool = None  # native socketpool.SocketPool, shared with raw sockets
srv_state = 0  # 0 = untried, 1 = ready, -1 = off for the rest of this session
srv_etag = None  # last etag we successfully stored, from /server.etag
srv_jump = False  # a fresh bake landed: jump the carousel to the server slot
srv_fails = 0  # consecutive stream-connect failures
srv_dark = False  # the panel was blanked for a download and not yet repainted
srv_sock = None  # the held /stream socket, or None while down
srv_last_rx = 0.0  # monotonic of the last stream byte (pings count)
srv_next = 0.0  # next service tick: STREAM_CHECK_S, or the retry ladder
srv_got_new = False  # a NEW line arrived: a bake waits on /current.gif
srv_got_bye = False  # the server closed its 10-minute cap
srv_rxbuf = bytearray(256)
srv_rxmv = memoryview(srv_rxbuf)
srv_line = bytearray(96)  # current partial event line
srv_line_len = 0


def srv_off(why):
    """Stop server networking for this session (one line, then never again)."""
    global srv_state
    srv_state = -1
    print("srv: %s; server off" % why)


def flash_writable():
    """True once CircuitPython may write to /.

    boot.py cannot make this call: the USB device stack starts after boot.py,
    so supervisor.runtime.usb_connected is False there on every boot and an
    unconditional remount would take CIRCUITPY away from the Mac. The same
    race exists at the boot association (stream_service() below), which is
    why that callsite first waits for usb_connected or USB_SETTLE_S:
    usb_connected only means "no host" once enumeration has settled
    (measured +3.9 s on macOS; found 2026-08-25 bringing up a fresh board).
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


wifi_state = 0  # 0 = untried, 1 = associated, -1 = off for this session


def wifi_up():
    """Associate if needed. True once wifi.radio is connected.

    Split out of srv_connect because the TCP frame transport needs the radio
    even when MATRIX_LED_SERVER is unset: both features share one
    association, and one permanent give-up.
    """
    global wifi_state
    if wifi_state:
        return wifi_state == 1
    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    if not ssid:
        wifi_state = -1
        print("net: no CIRCUITPY_WIFI_SSID in settings.toml")
        return False
    try:
        import wifi

        if not wifi.radio.connected:
            wifi.radio.connect(ssid, os.getenv("CIRCUITPY_WIFI_PASSWORD"),
                               timeout=WIFI_TIMEOUT_S)
        print("net: wifi %s, ip %s" % (ssid, wifi.radio.ipv4_address))
    except Exception as err:  # noqa: BLE001 - wrong credentials or a missing
        # module must never stop local playback.
        wifi_state = -1
        print("net: wifi unavailable (%s)" % err)
        return False
    wifi_state = 1
    return True


def srv_connect():
    """Bring up Wi-Fi and an HTTP session. False = give up."""
    global srv_session, srv_state, srv_pool
    if not wifi_up():
        srv_off("wifi unavailable")
        return False
    try:
        import adafruit_connection_manager
        import adafruit_requests
        import wifi

        srv_pool = adafruit_connection_manager.get_radio_socketpool(wifi.radio)
        ssl_context = adafruit_connection_manager.get_radio_ssl_context(wifi.radio)
        srv_session = adafruit_requests.Session(srv_pool, ssl_context)
    except Exception as err:  # noqa: BLE001 - missing bundle modules and
        # socket failures must never stop local playback.
        srv_off("http session unavailable (%s)" % err)
        return False
    srv_state = 1
    gc.collect()
    return True


def srv_drop_tmp():
    """Remove a half-written download; a failed fetch must change nothing."""
    try:
        os.remove(SERVER_TMP)
    except OSError:
        pass


def srv_discard():
    """Throw away a cached bake we cannot play; the next fetch replaces it."""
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
    drops the socket and retries once, so the next fetch is unaffected.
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
    or the panel would sit dark until the next successful fetch."""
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


def srv_flash_state():
    """(free_bytes, current_gif_bytes), or None where statvfs is unavailable.

    Their sum is what X-Flash-Free reports: installable capacity, because the
    old gif is deleted first when a replacement would not fit beside it.
    """
    try:
        st = os.statvfs("/")
    except (OSError, AttributeError):
        return None
    free = st[1] * st[4]  # f_frsize * f_bavail
    try:
        old = os.stat(SERVER_GIF)[6]
    except OSError:
        old = 0
    return free, old


def srv_fetch(release=None, may_install=True):
    """One conditional GET against /current.gif. True when the server answered
    usefully. This is the data plane: /stream only ever says "something
    changed", and this fetch does the transfer, validation and install.

    `release` (optional) is called exactly once, immediately before anything
    touches the flash, so a caller that has /server.gif open through gifio can
    hand the file back. It is NOT called on a 304, an error, or a refusal —
    so a spurious NEW leaves the player running.

    `may_install=False` (POLL_ON_USB diagnostics) answers the same conditional
    GET but never writes: a 200 is acknowledged, dropped, and reported False -
    "not taken" - so the caller backs off instead of re-earning the same
    instant NEW on every reconnect.
    """
    global srv_dark, srv_jump
    headers = {"Accept": "image/gif"}
    # Tell the server how large a gif can end up INSTALLED (see
    # srv_flash_state). The server refuses oversize bakes and uploads at
    # accept time; the checks below are the local backstop.
    free = None
    old_size = 0
    fs = srv_flash_state()
    if fs is not None:
        free, old_size = fs
        headers["X-Flash-Free"] = str(free + old_size)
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
            return False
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
            # the playlist plays until a reconnect's NEW refetches (no etag
            # file match without the gif, so the refetch is unconditional).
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
        # network fault may cost more than one skipped fetch.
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


def stream_line(line):
    """One event line from /stream. PING is pure liveness (srv_last_rx was
    already fed); NEW means a bake waits on /current.gif; BYE is the server's
    10-minute cap. Unknown lines are logged and ignored (forward compat)."""
    global srv_got_new, srv_got_bye
    if line == b"PING":
        return
    if line.startswith(b"NEW "):
        srv_got_new = True
        print("srv: stream %s" % line.decode())
    elif line == b"BYE":
        srv_got_bye = True
    else:
        print("srv: stream? %s" % line[:32])


def stream_feed(buf, n):
    """Scan n received bytes for newline-framed event lines."""
    global srv_line_len
    for i in range(n):
        b = buf[i]
        if b == 0x0A:
            stream_line(bytes(srv_line[:srv_line_len]))
            srv_line_len = 0
        elif b != 0x0D and srv_line_len < len(srv_line):
            srv_line[srv_line_len] = b
            srv_line_len += 1
        # on overflow bytes drop until a newline resyncs the framing


def stream_close(why):
    global srv_sock
    if srv_sock is None:
        return
    try:
        srv_sock.close()
    except Exception:  # networking teardown must never stop local playback
        # A dead socket is already unusable; there is nothing else to recover.
        pass
    srv_sock = None
    print("srv: stream closed (%s)" % why)


def stream_connect():
    """Open /stream and swallow its response headers.

    1 = held open, 0 = network failure, -1 = an HTTP answer that is not a
    200 (an old server without the route): the caller then falls back to one
    conditional GET so content still updates across a version skew.

    Blocking is confined to here — connect plus headers cost one poll's worth
    (~350-450 ms, printed) and happen once per NEW/BYE/failure, not per tick.
    """
    global srv_sock, srv_last_rx, srv_line_len, srv_got_new, srv_got_bye
    sk = None
    resp = bytearray()
    end = -1
    try:
        sk = srv_pool.socket()
        sk.settimeout(HTTP_TIMEOUT_S)
        # Resolve explicitly so this path and adafruit_requests use the same
        # address representation across CircuitPython socketpool versions.
        sk.connect(srv_pool.getaddrinfo(SRV_HOST, SRV_PORT)[0][4])
        req = ("GET %s/stream HTTP/1.1\r\nHost: %s:%d\r\n"
               "Connection: close\r\nAccept: text/x-led-stream\r\n"
               % (SERVER_ROOT, SRV_HOST, SRV_PORT))
        fs = srv_flash_state()
        if fs is not None:
            req += "X-Flash-Free: %d\r\n" % (fs[0] + fs[1])
        if srv_etag and srv_gif_present():
            req += "If-None-Match: %s\r\n" % srv_etag
        sk.send(bytes(req + "\r\n", "utf-8"))
        deadline = time.monotonic() + HTTP_TIMEOUT_S
        while True:
            n = sk.recv_into(srv_rxmv)  # blocking, bounded by settimeout
            if n:
                resp += srv_rxbuf[:n]
                end = resp.find(b"\r\n\r\n")
                if end >= 0:
                    break
            if len(resp) > 1024 or time.monotonic() >= deadline:
                raise OSError("no header end")
    except Exception as err:
        # Broad for the same reason as srv_fetch: the esp32spi stack raises
        # its own types and none of them may stop the panel.
        if sk is not None:
            try:
                sk.close()
            except Exception:  # noqa: BLE001 - close on a wedged ESP raises
                #   RuntimeError, not OSError; nothing here may escape
                pass
        print("srv: stream connect failed (%s)" % err)
        return 0
    if not resp.startswith(b"HTTP/1.1 200"):
        try:
            sk.close()
        except Exception:  # noqa: BLE001 - same as above
            pass
        print("srv: stream refused (%s)" % bytes(resp[:16]).decode())
        return -1
    # Header reads are bounded; steady-state service uses a true non-blocking
    # native socket. No bytes available raises EAGAIN on the ESP32-S3 port.
    sk.settimeout(0)
    srv_sock = sk
    srv_last_rx = time.monotonic()
    srv_line_len = 0
    srv_got_new = srv_got_bye = False
    # A stale client's NEW usually rides the same burst as the headers.
    tail = memoryview(resp)[end + 4:]
    stream_feed(tail, len(tail))
    return 1


def stream_service(release=None):
    """Tend the push channel. Never raises; always reschedules.

    Steady state is one non-blocking native-socket read per
    STREAM_CHECK_S, absorbed inside one frame.

    Events: NEW -> srv_fetch (transfer + install + srv_jump) and a reconnect
    on the next tick; BYE or STREAM_SILENCE_S of quiet -> reconnect; connect
    failure -> retry on the 10-20-40-60 s ladder so a black-holed server
    freezes the panel HTTP_TIMEOUT_S per minute, not per second.

    `release` is forwarded to srv_fetch: see there for why it matters.
    """
    global srv_next, srv_fails, srv_got_new, srv_got_bye, srv_last_rx
    srv_next = time.monotonic() + STREAM_CHECK_S  # rescheduled again below on
    #   failure paths; this covers the early returns
    if srv_state < 0 or srv_url is None:
        return
    may_install = flash_writable()
    if not may_install and not POLL_ON_USB:
        srv_off("flash is host-owned (USB attached)")
        return
    if srv_state == 0 and not srv_connect():
        return
    if srv_sock is None:
        t0 = time.monotonic()
        got = stream_connect()
        if got != 1:
            if got < 0:
                # Server alive but pre-/stream: stay useful as a slow poller.
                srv_fetch(release, may_install)
            srv_fails += 1
            backoff = min(STREAM_RETRY_S * (2 ** (srv_fails - 1)),
                          STREAM_RETRY_MAX_S)
            srv_next = time.monotonic() + backoff
            print("srv: stream down (%d); retry in %ds" % (srv_fails, backoff))
            return
        srv_fails = 0
        print("srv: stream open, %d ms" % int((time.monotonic() - t0) * 1000))
    while srv_sock is not None:
        try:
            n = srv_sock.recv_into(srv_rxmv)
        except OSError as err:
            if err.args and err.args[0] == errno.EAGAIN:
                break
            stream_close("read failed: %s" % err)
            srv_next = time.monotonic()  # reconnect on the next tick
            return
        except Exception as err:  # networking must never stop local playback
            stream_close("read failed: %s" % err)
            srv_next = time.monotonic()
            return
        if not n:
            stream_close("peer closed")
            srv_next = time.monotonic()
            return
        srv_last_rx = time.monotonic()
        stream_feed(srv_rxmv, n)
    if srv_got_new:
        srv_got_new = False
        stream_close("new bake")  # the server closes after NEW anyway
        t0 = time.monotonic()
        ok = srv_fetch(release, may_install)
        print("srv: NEW handled in %d ms"
              % int((time.monotonic() - t0) * 1000))
        if ok:
            srv_fails = 0
            srv_next = time.monotonic()  # reconnect: If-None-Match now matches
        else:
            # The bake was not taken (failed transfer, refused size, or
            # installs-refused diagnostics). Reconnecting now would earn the
            # same instant NEW again - measured livelocking at ~1 Hz on
            # 2026-08-17 before this branch existed. Ride the ladder instead;
            # with each reconnect resetting srv_fails, a persistently
            # untakeable bake settles at one fetch per STREAM_RETRY_S - the
            # old poll's cadence.
            srv_fails += 1
            backoff = min(STREAM_RETRY_S * (2 ** (srv_fails - 1)),
                          STREAM_RETRY_MAX_S)
            srv_next = time.monotonic() + backoff
            print("srv: bake not taken; retry in %ds" % backoff)
    elif srv_got_bye:
        srv_got_bye = False
        stream_close("server cap")
        srv_next = time.monotonic()
    elif time.monotonic() - srv_last_rx > STREAM_SILENCE_S:
        stream_close("silent %ds" % STREAM_SILENCE_S)
        srv_next = time.monotonic()


def srv_due():
    """True when a service tick is owed. Checked once per gif frame; cheap."""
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


# ------------------------------------------------------------- tcp transport
#
# The fast path for live frames, and the reason this board can stream at all:
# see the header note and the link-budget section in README.md. Framing is
# identical to USB, so only the byte source below differs.
#
# Socket semantics are not guessed; device-s3/probe_socket.py measured them
# on this board (CircuitPython 10.3.0, 2026-09-02) and they drive every
# branch here:
#   - accept() on a settimeout(0) listener raises EAGAIN in 0.0 ms and costs
#     0.071 ms/call, so polling it once per gif frame (~40 ms) is free.
#   - "nothing buffered" is a RAISE (EAGAIN), never a 0 return.
#   - an orderly peer close raises ENOTCONN (128) and keeps raising it -
#     1224 times in 25 s. It never returns 0, so treating 0 as "closed"
#     would have been dead code; the errno is what distinguishes idle from
#     gone, and a wrong guess here turns a pause into a dropped client.
#   - recv_into(mv[got:]) honors a memoryview slice, which is what completes
#     a partial frame.
#   - one listener accepts client after client (four in a row, measured), so
#     dropping a client never costs the port.
RX_AGAIN = 11  # EAGAIN: connected, nothing buffered yet

tcp_state = 0  # 0 = unbound, 1 = listening, -1 = off for this session
tcp_listener = None
tcp_conn = None  # the live frame client, or None
tcp_peer = None  # last client's address, to keep reconnect churn out of the log
stream_src = 0  # 0 = usb_cdc.data, 1 = tcp_conn


def tcp_listen():
    """Bind the frame port. Idempotent; gives up permanently on failure.

    One attempt, at boot: a retry from inside the animation loop could pay
    wifi.radio.connect's ~11 s inside a frame, which is the freeze the boot
    ordering at the bottom of this file exists to avoid.
    """
    global tcp_state, tcp_listener
    if tcp_state:
        return tcp_state == 1
    if STREAM_PORT <= 0:
        tcp_state = -1
        print("stream: tcp disabled (MATRIX_STREAM_PORT=0)")
        return False
    if not wifi_up():
        tcp_state = -1
        print("stream: tcp off, no wifi")
        return False
    try:
        import socketpool
        import wifi

        pool = socketpool.SocketPool(wifi.radio)
        lsn = pool.socket(pool.AF_INET, pool.SOCK_STREAM)
        lsn.setsockopt(pool.SOL_SOCKET, pool.SO_REUSEADDR, 1)
        lsn.bind(("0.0.0.0", STREAM_PORT))
        lsn.listen(1)
        lsn.settimeout(0)  # polled per frame; it must never block
        tcp_listener = lsn
        tcp_state = 1
        print("stream: tcp %s:%d" % (wifi.radio.ipv4_address, STREAM_PORT))
    except Exception as err:  # noqa: BLE001 - never stop local playback
        tcp_state = -1
        print("stream: tcp unavailable (%s)" % err)
        return False
    return True


def tcp_close(why):
    """Drop the frame client; keep the port listening for the next one."""
    global tcp_conn, stream_src
    stream_src = 0
    if tcp_conn is None:
        return
    try:
        tcp_conn.close()
    except Exception:  # noqa: BLE001 - a dead socket is already unusable
        pass
    tcp_conn = None
    if why:
        print("stream: tcp client dropped (%s)" % why)


def tcp_ready():
    """Adopt a waiting frame client. Polled once per frame; never blocks."""
    global tcp_conn, stream_src, tcp_peer
    if tcp_state != 1 or tcp_conn is not None:
        return False
    try:
        conn, addr = tcp_listener.accept()
    except OSError:
        return False  # EAGAIN: nobody waiting, which is the common case
    conn.settimeout(0)
    tcp_conn = conn
    stream_src = 1
    # The device drops an idle client after IDLE_S, so a bridge with nothing
    # to send reconnects every few seconds. Announce a host once, not its
    # every ephemeral port, or the console fills with churn.
    if addr and addr[0] != tcp_peer:
        tcp_peer = addr[0]
        print("stream: tcp client %s" % tcp_peer)
    return True


def src_read(mv):
    """Read into mv from the active transport.

    >0 bytes read, 0 nothing pending yet, -1 the transport is gone. The -1 is
    what keeps a closed socket from spinning out the full IDLE_S: ENOTCONN
    raises on every call, so there is nothing left to wait for.
    """
    if stream_src:
        try:
            n = tcp_conn.recv_into(mv)
        except OSError as err:
            if err.errno == RX_AGAIN:
                return 0
            tcp_close("read failed, errno %s" % err.errno)
            return -1
        if not n:  # not observed on this build, but an orderly close elsewhere
            tcp_close("peer closed")
            return -1
        return n
    if ser is None:
        return -1  # gif-only board: nothing can arrive
    return ser.readinto(mv)


def read_exact(mv):
    """Fill mv from the active transport; False once silent for IDLE_S."""
    got = 0
    last = time.monotonic()
    while got < len(mv):
        n = src_read(mv[got:])
        if n > 0:
            got += n
            last = time.monotonic()
        elif n < 0:
            return False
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
        n = src_read(chunk_mv)
        if n > 0:
            buf += bytes(chunk_mv[:n])
            last = time.monotonic()
        elif n < 0:
            return False
        elif time.monotonic() - last >= IDLE_S:
            return False


def stream_until_idle():
    """Live mode: blit frames until the stream goes silent."""
    label = "tcp" if stream_src else "usb"
    print("stream: live (%s)" % label)
    frames = 0
    t0 = time.monotonic()
    while True:
        if not read_exact(hmv):
            print("stream: idle, back to gif")
            break
        length = parse_len(header)
        if length < 0:
            if not resync():
                print("stream: idle during resync, back to gif")
                break
            continue
        if length != FRAME_BYTES:
            if not discard(length):
                break
            continue
        if not read_exact(rxmv):
            break
        fb[:] = rxbuf
        matrix.refresh()
        frames += 1
        now = time.monotonic()
        if now - t0 >= 5:
            print("rx %.1f fps (%s)" % (frames / (now - t0), label))
            frames = 0
            t0 = now
    # Hand the panel back to the carousel with no client attached: the next
    # connect then starts from a clean frame boundary instead of inheriting
    # a half-sent frame. tcp_close is a no-op on the USB path.
    tcp_close(None)



# Playback report state. Module-level because run_gif returns every
# STREAM_CHECK_S for a service tick while a stream is held - locals would
# reset the 5 s report window on every re-entry and the report would only
# ever fire while the link is down (observed 2026-08-17: one fps line in
# 195 s). fps_prev_t/fps_prev_delay span re-entries, so "worst gap" charges
# service work between frames - probes, reconnects - to the frame cadence,
# which is exactly the number a freeze would show up in.
fps_t = 0.0  # report window start
fps_shown = 0  # frames blitted this window
fps_worst = 0.0  # slowest decode+blit this window
fps_late = 0.0  # worst overrun of a frame's scheduled gap this window
fps_prev_t = 0.0  # when the previous frame was blitted (0 = none yet)
fps_prev_delay = 0.0  # the gap that frame asked for

def open_gif(path):
    """Start decoding `path` onto the panel. Returns the gif, or None.

    Kept separate from run_gif so a stream service tick can happen between
    frames WITHOUT closing the decoder: the object keeps its own decode
    position, so resuming is free and the animation never jumps back to
    frame 0.
    """
    global fps_t, fps_shown, fps_worst, fps_late, fps_prev_t
    fps_t = time.monotonic()
    fps_shown = 0
    fps_worst = fps_late = 0.0
    fps_prev_t = 0.0  # new gif, new cadence: no gap to charge yet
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

    0 = stream bytes arrived, -1/+1 = button, 2 = the server stream service
    is due. The caller services at ITS stack depth, not ours: the
    esp32spi chain is ~11 Python frames deep and one extra caller frame
    exhausts CircuitPython's fixed pystack (measured: `RuntimeError: pystack
    exhausted` inside _wait_spi_char).
    """
    global fps_t, fps_shown, fps_worst, fps_late, fps_prev_t, fps_prev_delay
    next_t = time.monotonic()
    while True:
        if ser is not None and ser.in_waiting:
            return 0
        if tcp_ready():
            return 0
        step = button_step()
        if step:
            return step
        if srv_due():
            return 2
        work_t = time.monotonic()
        delay = gif.next_frame()
        display.refresh(minimum_frames_per_second=0)
        now = time.monotonic()
        work = now - work_t  # decode+blit: a slow frame (flash read, gc)
        if work > fps_worst:
            fps_worst = work
        if fps_prev_t:
            # How late was this blit against the gap the previous frame
            # asked for? Spans run_gif re-entries, so stream probes,
            # reconnects and fetches land here - the freeze metric.
            over = (now - fps_prev_t) - fps_prev_delay
            if over > fps_late:
                fps_late = over
        fps_prev_t = now
        fps_prev_delay = delay
        fps_shown += 1
        next_t += delay
        d = next_t - now
        if d > 0:
            time.sleep(d)
        else:
            next_t = time.monotonic()  # decode slower than gif delay
        if now - fps_t >= 5.0:
            print("gif: %.1f fps, worst frame %d ms, worst gap +%d ms, %d B free"
                  % (fps_shown / (now - fps_t), fps_worst * 1000,
                     fps_late * 1000, gc.mem_free()))
            fps_shown = 0
            fps_worst = fps_late = 0.0
            fps_t = now


def black_hold():
    """The "off" slot: dark panel that still honors every interrupt."""
    fb[:] = bytes(FRAME_BYTES)
    matrix.refresh()
    print("gif: black (panel off; buttons, CDC and the server stream still live)")
    while True:
        if ser is not None and ser.in_waiting:
            return 0
        if tcp_ready():
            return 0
        step = button_step()
        if step:
            return step
        if srv_due():
            # Nothing is open here, so service in place: only a fresh bake
            # (which sets srv_jump) is worth leaving the black slot for, and
            # staying put keeps this from reprinting its banner every tick.
            stream_service()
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
# of gif_mode: stream_service has to be called from gif_mode's own frame (the
# requests/esp32spi chain is ~11 Python frames deep and one more caller
# exhausts CircuitPython's fixed pystack), so the release hook it passes down
# cannot be a closure over a deeper scope.
open_gif_obj = None
open_gif_released = False


def release_slot():
    """Close the playing gif so a NEW's fetch may rewrite /server.gif.

    srv_fetch calls this only when a 200 is about to be written: gifio holds
    the file open and FAT cannot have it swapped underneath. Steady stream
    ticks and 304s never get here, so the decoder keeps its position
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
    (which keeps its stream serviced) instead of spinning.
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
            # Playback and the stream service both live in this frame: run_gif
            # returns 2 when a tick is due, stream_service runs here (shallow
            # enough for the esp32spi chain), and only release_slot ends the
            # slot early.
            open_gif_obj = open_gif(path)
            open_gif_released = False
            if open_gif_obj is None:
                step = None
            else:
                while True:
                    step = run_gif(open_gif_obj)
                    if step != 2:
                        break
                    stream_service(release_slot)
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
            # A NEW installed something: rebuild the slots and let srv_jump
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
                selected = 0  # a whole bad lap: park on black, keep the stream
                remember(selected)
                failed = 0
                continue
            step = 1
        else:
            failed = 0
        selected = (selected + step) % len(slots)
        remember(selected)


print("matrix-stream ready: %dx%d, %d bytes/frame" % (WIDTH, HEIGHT, FRAME_BYTES))

# Bring the network up before any animation starts. Measured 2026-08-17 on
# the panel: esp.connect_AP blocks ~11 s and a first HTTP exchange ~350 ms,
# against single-digit ms for every stream probe after it. Spent here the
# panel is still dark and it reads as boot; spent mid-animation it was a
# ~15 s freeze — the "pause after loading". stream_service both associates
# and opens the held stream; a stale cache gets its NEW in the connect burst,
# so the fetch+install also lands before the first frame. The short drain
# window catches a NEW that arrives a segment later; on USB the first call
# prints "server off" and the loop never runs.
# The comment above assumed usb_connected was readable here; it is not.
# It stays False until the host configures the device, and stream_service
# at ~1.5 s read that as "wall power" on every boot and remounted /,
# write-protecting CIRCUITPY to an attached Mac for the session. Wait for
# the flag (attached: flips in ~2 s, then one "server off" line) or the
# settle window (wall power: spent dark, before association).
while not supervisor.runtime.usb_connected \
        and time.monotonic() < USB_SETTLE_S:
    time.sleep(0.05)
stream_service()
_boot_drain = time.monotonic() + 0.6
while srv_sock is not None and not srv_jump and time.monotonic() < _boot_drain:
    time.sleep(0.05)
    stream_service()

# The frame port needs the radio, so bind it after the boot association
# above: server mode may already have paid the ~11 s connect, and if it did
# not, this is still the one place where a dark panel reads as booting
# rather than as a freeze.
tcp_listen()

while True:
    gif_mode()  # returns when USB or TCP frame bytes arrive; with neither
    #             transport available (no CDC port, no wifi) it never returns
    stream_until_idle()
