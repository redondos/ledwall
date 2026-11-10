# MatrixPortal M4: tri-mode display for 64x32 HUB75 matrix.
#
# This is the program; code.py beside it is a loader. The board never
# compiles this file: the server ships it inside code.py as mpy-cross output,
# the loader writes that to /m4app.mpy and imports it (see code.py for the
# heap measurement behind that). Over USB the cable path copies both files
# (scripts/mpy-cross.sh). Any name that reaches the board is a module global
# of `m4app`, nothing else changes.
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
#   stream -- bytes arriving on usb_cdc.data: live frames from the bridge.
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

import bitmaptools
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
# The last uncaught exception (issue #30), as on the S3: nvm[15] counts them,
# nvm[16:176] holds b"LC" + length + the line crash_record wrote. Written
# only on a crash, so no wear in normal running; survives a power cycle.
NVM_CRASH_COUNT = 15
NVM_CRASH = 16
NVM_CRASH_LEN = 160
NVM_FW_TRIES = 3  # nvm[3]: boots since a self-update, cleared once this
#   code.py has run long enough to be called healthy. boot.py restores
#   /code.py.bak when it reaches FW_MAX_TRIES, which is the only thing
#   standing between a bad over-the-air write and a trip to the wall.
IDLE_S = 3.0  # stream silence before falling back to gif

# Server mode (modality 2). The URL is the pinned LoadBalancer address of the
# led-visualsgen Service, e.g. MATRIX_LED_SERVER="http://192.0.2.159:8080".
SERVER_BASE = os.getenv("MATRIX_LED_SERVER")
# led-visualsgen serves both panels from that one address (the MetalLB pool
# has no spare VIP), so every request is panel-scoped. The prefix is DERIVED
# from this board's own geometry rather than written out: a panel swap that
# changes WIDTH/HEIGHT can then never leave the board fetching the other
# display's loop. The server resolves "64x32" as an alias of its `m4` id.
SERVER_ROOT = "/p/%dx%d" % (WIDTH, HEIGHT)
SERVER_GIF = "/server.gif"  # outside /gifs: those are named slots (pull/drop)
SERVER_TMP = "/server.gif.tmp"
ETAG_PATH = "/server.etag"
# Server push: the panel holds GET /stream open and the server writes one
# line the moment a bake lands. Steady-state cost is a single non-blocking
# read probe (one ESP32SPI round trip) every STREAM_CHECK_S, absorbed inside
# one frame — against the conditional GET this replaces, which was measured
# (2026-08-17) freezing the render loop 447-496 ms (~15 SPI round trips)
# every 10 s. Discovery improves too: NEW arrives the second the server
# publishes, not up to a poll interval later.
STREAM_CHECK_S = 1.0  # between read probes; one frame absorbs the cost
STREAM_RETRY_S = 10.0  # first reconnect delay; doubles per consecutive
#   failure (10 -> 20 -> 40 -> 60), because a black-holed server costs
#   HTTP_TIMEOUT_S of frozen panel per attempt. Any success resets it.
STREAM_RETRY_MAX_S = 60.0
NET_RESET_AFTER = 6  # consecutive failed stream connects (~4 min on the
#   ladder) before the ESP32 co-processor is hard-reset and rejoins WiFi,
NET_RESET_EVERY = 15  # then again every this many (~15 min at the cap).
#   Issue #35: after a server restart the M4 stayed off the network until a
#   person reset it, while the S3 came straight back. A hand reset also
#   resets the ESP32, and NINA 1.2.2 is known to leak sockets the far end
#   closed (nina-fw#77, "No socket available"), so this does that part
#   itself. Costs one WIFI_TIMEOUT_S-bounded freeze per reset.
STREAM_SILENCE_S = 60.0  # liveness: the server pings every 25 s, so two
#   missed pings and change means the hold is dead (NAT reaped it, the pod
#   restarted); reconnect rather than trust it.
HTTP_TIMEOUT_S = 3.0  # per-socket timeout. adafruit_requests retries once on
#   top of this, so the worst case is ~2x: a failed poll was measured freezing
#   the panel for 10.9 s at the old 5 s setting.
BULK_TIMEOUT_S = 15.0  # per-socket timeout for a body, not a poll. The 3 s
#   above buys a smooth panel when the server is unreachable; applied to a
#   100 KB download it ends iter_content early on one stall, with no exception
#   and a short file. Measured 2026-10-25: a 93784-byte slot stopped at 91064
#   after 26 s, three attempts running, on a mesh the same board streams over.
#   A bulk transfer has already frozen the panel for its duration — tolerating
#   a long stall costs seconds there and saves the whole install.
WIFI_TIMEOUT_S = 12.0
MAX_GIF_BYTES = 700 * 1024  # device flash budget; the server caps at the same
USB_SETTLE_S = 8.0  # how long the boot association below waits for USB
#   enumeration before concluding "no host". usb_connected is False until
#   the host configures the device (measured 2026-08-25: macOS mounts
#   CIRCUITPY at +3.9 s), so reading it earlier steals the flash from an
#   attached Mac for the whole session.
POLL_ON_USB = bool(os.getenv("MATRIX_LED_POLL_ON_USB"))  # diagnostics: run
#   the server stream while the Mac is attached (so the console is readable)
#   but never install — host-owned flash stays untouched. Off unless the key
#   is in settings.toml.

# Self-update (modality 2's second channel). The image that serves the loops
# also serves this board's own code.py — the loader with this program's
# compiled form inside — so a firmware fix reaches the panel the same way a
# bake does: conditionally, over the LAN, with the cable only as the recovery
# path. Checked once per boot a short while after the first successful
# connect — never before, so a broken fetch can never stop the panel from
# playing — and then every FW_CHECK_S. The reset after an install re-runs
# the loader, which extracts the new /m4app.mpy before importing it.
FW_ROOT = "/firmware/%dx%d" % (WIDTH, HEIGHT)
FW_PATH = "/code.py"
FW_TMP = "/code.py.tmp"
FW_BAK = "/code.py.bak"  # the copy boot.py restores after NVM_FW_TRIES boots
FW_ETAG_PATH = "/code.etag"
FW_CHECK_S = 3600.0
FW_FIRST_CHECK_S = 30.0  # after the first connect, not at boot
MAX_FW_BYTES = 200 * 1024  # code.py is ~26 KB (loader + base64 .mpy); this is
#   a sanity bound, and the rollback copy has to fit beside it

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

# Brightness, 0.05..1 (`dim LEVEL`; 0.27.0). Same scheme as the S3 (see its
# code.py, "Brightness"): RGBMatrix.brightness is only on/off, so each gif
# frame is blended into a second bitmap scaled by the level, in C, and the
# panel shows that one. This board has no effects, so gifs are all of it.
# The two bitmaps (4 KB each at 64x32) are made here, before the first gif
# decoder exists, so they sit at the bottom of the heap for the whole run:
# made later they would land between decoder allocations and cut the one
# 24 KB hole every gif open needs (see open_gif). Kept in RAM; the server
# sends the chosen level again on every connect that reports 1.00.
DIM_MIN = 0.05
dim_level = 1.0
dim_dst = displayio.Bitmap(WIDTH, HEIGHT, 65536)
dim_black = displayio.Bitmap(WIDTH, HEIGHT, 65536)
gif_live = None  # (gif, group) while a gif is on the panel, for `dim` mid-play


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
srv_pool = None  # esp32spi SocketPool, stashed by srv_connect for raw sockets
srv_esp = None  # the ESP_SPIcontrol, kept so srv_esp_reset can reset it
net_resets = 0  # ESP32 resets this run, reported in X-Boot
net_last = None  # the last stream-connect failure, reported with them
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
srv_got_ctl = False  # a CTL line set ctl_target: the carousel must move
ctl_target = None  # carousel index a CTL line asked for, taken by gif_mode
slot_queue = []  # ("pull"|"drop", name) relayed by the server, drained by
#   stream_service where the open gif can be handed back first
slot_dirty = False  # /gifs changed: reconnect so X-Slots re-reports it
reset_mode = None  # "reload" or "reboot" asked for over the stream, performed
#   by stream_service once the socket is closed cleanly
fw_etag = None  # last firmware etag installed, from /code.etag
fw_next = 0.0  # monotonic of the next self-update check (0 = not scheduled)
fw_healthy = False  # this code.py has run long enough to clear nvm[3]
slot_error = None  # why the last pull or drop did not take, sent on connect.
#   Same bargain as fw_error below: a slot install that fails prints to a
#   console nobody is attached to, and from the server a refused pull and a
#   lost one look identical. Cleared by the next one that works.
fw_error = None  # why the last self-update did not install, sent on connect.
#   Reading this before it exists is a NameError, and stream_connect reads it
#   on EVERY connect: missing here (0.11.3-0.12.0) it took the M4 off the
#   network entirely while the panel kept playing, which is the hardest kind
#   of break to see from the server.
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


def srv_connect():
    """Bring up the ESP32 co-processor and an HTTP session. False = give up."""
    global srv_session, srv_state, srv_pool, srv_esp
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
        srv_esp = esp
        if not esp.is_connected:
            esp.connect_AP(ssid, password, timeout_s=WIFI_TIMEOUT_S)
        srv_pool = adafruit_connection_manager.get_radio_socketpool(esp)
        ssl_context = adafruit_connection_manager.get_radio_ssl_context(esp)
        srv_session = adafruit_requests.Session(srv_pool, ssl_context)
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


def net_reset_due(fails):
    """True on the failed connect that should reset the ESP32 (#35)."""
    return (fails >= NET_RESET_AFTER
            and (fails - NET_RESET_AFTER) % NET_RESET_EVERY == 0)


def srv_esp_reset():
    """Free every socket, hard-reset the ESP32 and rejoin WiFi. Never raises.

    The pool and session stay valid: both wrap srv_esp, which survives its
    own reset(). Constructing a new ESP_SPIcontrol is not an option, its
    pins are still held by this one.
    """
    global net_resets
    net_resets += 1
    print("srv: resetting the ESP32 (%d), last failure: %s" % (net_resets, net_last))
    try:
        import adafruit_connection_manager

        adafruit_connection_manager.connection_manager_close_all(srv_pool)
    except Exception as err:  # noqa: BLE001 - the reset below frees them anyway
        print("srv: close_all failed (%s)" % err)
    try:
        srv_esp.reset()
        srv_esp.connect_AP(os.getenv("CIRCUITPY_WIFI_SSID"),
                           os.getenv("CIRCUITPY_WIFI_PASSWORD"),
                           timeout_s=WIFI_TIMEOUT_S)
    except Exception as err:  # noqa: BLE001 - esp32spi raises its own types;
        #   the ladder retries and the next reset comes NET_RESET_EVERY later
        print("srv: ESP32 reset did not rejoin (%s)" % err)


def net_note():
    """The X-Boot suffix for #35: empty until the ESP32 has been reset."""
    if not net_resets:
        return ""
    return " net=esp-reset x%d last=%s" % (net_resets, net_last)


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


def slots_report():
    """The carousel as the server's `X-Slots` header: `kind:index:name`,
    space separated, `*` on the one playing.

    Reporting this is what gives the panel a control channel at all: the
    server only relays CTL lines to a board that has told it what it holds,
    and only then can a show land with evidence instead of hope.
    """
    out = []
    for i, path in enumerate(build_slots()):
        if path is None:
            kind, name = "black", "black"
        elif path == SERVER_GIF:
            kind, name = "server", "server"
        else:
            kind = "gif"
            name = path.rsplit("/", 1)[-1]
            if name.endswith(".gif"):
                name = name[:-4]
        out.append("%s%s:%d:%s" % ("*" if i == selected else "", kind, i, name))
    return " ".join(out)


def ctl_apply(cmd):
    """One control command, same grammar as the S3's port 5002, minus
    everything this board cannot do (no effects engine, so no `fx`/`set`).

    It never switches the slot itself: it resolves a carousel index into
    `ctl_target` and leaves gif_mode to take it between frames, because the
    playing gif has the file open and the decoder may only be torn down at a
    frame boundary.
    """
    global ctl_target, reset_mode, fw_next
    parts = cmd.split()
    if not parts:
        return "err empty"
    verb = parts[0]
    slots = build_slots()
    if verb == "black":
        ctl_target = 0
        return "ok 0 black"
    if verb == "server":
        if SERVER_GIF not in slots:
            return "err no server gif cached"
        ctl_target = slots.index(SERVER_GIF)
        return "ok %d server" % ctl_target
    if verb == "gif" and len(parts) > 1:
        want = parts[1]
        for i, path in enumerate(slots):
            if path and path != SERVER_GIF and path.rsplit("/", 1)[-1] in (want, want + ".gif"):
                ctl_target = i
                return "ok %d gif %s" % (i, want)
        return "err no gif %s" % want
    if verb == "slot" and len(parts) > 1:
        try:
            i = int(parts[1])
        except ValueError:
            return "err slot wants a number"
        if not 0 <= i < len(slots):
            return "err slot %d of %d" % (i, len(slots))
        ctl_target = i
        return "ok %d" % i
    if verb in ("next", "prev"):
        ctl_target = (selected + (1 if verb == "next" else -1)) % len(slots)
        return "ok %d %s" % (ctl_target, verb)
    if verb == "list":
        return "ok " + slots_report()
    if verb in ("pull", "drop"):
        if len(parts) < 2:
            return "err %s wants a slot name" % verb
        name = parts[1]
        if not slot_name_ok(name):
            return "err %s is not a slot name" % name[:24]
        # Queued, not done here: both touch the flash, and the carousel may
        # have the very file open through gifio. stream_service drains the
        # queue where it can hand the file back first, exactly as a NEW bake
        # does. The carousel is left alone — installing is not showing.
        if (verb, name) not in slot_queue:
            slot_queue.append((verb, name))
        return "ok %s %s queued" % (verb, name)
    if verb in ("reload", "reboot"):
        # Queued for the same reason pull is: this runs inside the stream read
        # loop, and resetting from here would drop the socket mid-line with
        # the server still waiting on a reply it will never parse.
        # stream_service closes the stream first, so the server sees a clean
        # disconnect and starts waiting for the reconnect that is the evidence.
        reset_mode = verb
        return "ok %s queued" % verb
    if verb == "update":
        # Pull the hourly self-update check forward. Cheap: a 304 when the
        # image has not changed, which is the normal answer.
        fw_next = time.monotonic()
        return "ok firmware check queued"
    if verb == "dim":
        # Applied here and now: no slot moves, so no reconnect follows.
        if len(parts) > 2:
            return "err dim wants LEVEL (0.05..1)"
        if len(parts) == 2:
            try:
                dim_set(parts[1])
            except ValueError:
                return "err dim wants LEVEL (0.05..1)"
        return "ok dim %.2f" % dim_level
    # `fx`, `set`, `unset` and the rest of the S3's grammar reach here. Saying
    # so is better than a silent drop: the server turns a refusal into a 400.
    return "err %s is not supported on this board" % verb


def dim_fits(gif):
    """A gif the panel's own size: the only kind the dim bitmaps fit. The
    server bakes and stores every gif at 64x32, so anything else came by USB
    and plays at full brightness."""
    return gif.width == WIDTH and gif.height == HEIGHT


def dim_blend(gif):
    """The gif's current frame, scaled, into the bitmap the panel shows."""
    bitmaptools.alphablend(dim_dst, gif.bitmap, dim_black,
                           displayio.Colorspace.RGB565_SWAPPED, 1.0, 1.0 - dim_level)


def gif_tile(gif):
    """What the panel shows for a gif: its own bitmap at full brightness,
    otherwise the scaled copy run_gif blends every frame into."""
    bmp = gif.bitmap
    if dim_level < 1.0 and dim_fits(gif):
        dim_blend(gif)
        bmp = dim_dst
    return displayio.TileGrid(
        bmp,
        pixel_shader=displayio.ColorConverter(
            input_colorspace=displayio.Colorspace.RGB565_SWAPPED
        ),
    )


def dim_set(raw):
    """`dim LEVEL`: clamp, keep, and swap what the panel shows if a gif is
    playing. ValueError = not a number."""
    global dim_level
    level = round(min(1.0, max(DIM_MIN, float(raw))) * 100) / 100
    if level == dim_level:
        return
    dim_level = level
    if gif_live is not None:
        gif_live[1][0] = gif_tile(gif_live[0])


def slot_name_ok(name):
    """A slot name the server would accept: lowercase, digits, dashes, <= 24.

    Checked on the board too, because this one becomes a filename under
    /gifs: a relayed `..` or a slash must never reach open().
    """
    if not 1 <= len(name) <= 24:
        return False
    for ch in name:
        if not (("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "-"):
            return False
    return name[0] != "-"


def slot_path(name):
    return "%s/%s.gif" % (GIF_DIR, name)


def slot_free():
    """Bytes installable right now, for the refusal below."""
    try:
        st = os.statvfs("/")
    except (OSError, AttributeError):
        return None
    return st[1] * st[4]


def slot_pull(name, release=None):
    """Fetch one named slot into /gifs. True when the file changed.

    The same conditional-GET shape as srv_fetch, against
    <SERVER_ROOT>/gifs/<name>.gif: stream to a .tmp, check the GIF magic and
    the length, then rename. `release` closes the playing gif first, because
    replacing the file the decoder is reading is how FAT corruption happens.
    """
    gc.collect()  # the body is ~100 KB through a 192 KB heap; see fw_check
    url = SERVER_BASE.rstrip("/") + SERVER_ROOT + "/gifs/" + name + ".gif"
    tmp = slot_path(name) + ".tmp"
    resp = None
    got = 0
    length = 0
    bad = False
    try:
        resp = srv_session.get(url, headers={"Accept": "image/gif"},
                               timeout=BULK_TIMEOUT_S)
        if resp.status_code != 200:
            slot_fail("slot %s http %d" % (name, resp.status_code))
            resp.close()
            return False
        length = int(resp.headers.get("content-length") or 0)
        if not 0 < length <= MAX_GIF_BYTES:
            slot_fail("refusing %d bytes for slot %s" % (length, name))
            resp.close()
            return False
        free = slot_free()
        if free is not None and length > free - 8192:
            slot_fail("slot %s needs %d, only %d free" % (name, length, free))
            resp.close()
            return False
        if release is not None:
            release()  # from here on we write
        head = b""
        with open(tmp, "wb") as out:
            for part in resp.iter_content(1024):
                if len(head) < 6:
                    head += part[:6 - len(head)]
                    if len(head) == 6 and head not in (b"GIF87a", b"GIF89a"):
                        bad = True
                        break
                got += len(part)
                if got > length:
                    bad = True
                    break
                out.write(part)
        resp.close()
    except Exception as err:  # noqa: BLE001 - as srv_fetch: a network fault
        #   may cost one slot install, never the panel
        if resp is not None:
            resp.close()
        slot_fail("slot %s failed (%s)" % (name, err))
        bad = True
    finally:
        gc.collect()
    if bad or got != length:
        try:
            os.remove(tmp)
        except OSError:
            pass
        slot_fail("slot %s not installed (%d of %d bytes)" % (name, got, length))
        return False
    try:
        try:
            os.remove(slot_path(name))
        except OSError:
            pass
        os.rename(tmp, slot_path(name))
    except OSError as err:
        slot_fail("cannot install slot %s (%s)" % (name, err))
        return False
    global slot_error
    slot_error = None  # installed: whatever went wrong before is history
    print("srv: slot %s installed, %d bytes" % (name, length))
    return True


def slot_drop(name, release=None):
    """Remove one named slot. True when a file went away."""
    if release is not None:
        release()
    try:
        os.remove(slot_path(name))
    except OSError:
        slot_fail("slot %s was not there" % name)
        return False
    global slot_error
    slot_error = None
    print("srv: slot %s removed" % name)
    return True


def slot_drain(release=None):
    """Run the queued pull/drop commands. True when /gifs changed.

    Called from stream_service, at the one depth where the esp32spi chain
    still fits the pystack and where the caller can hand back an open gif.
    """
    changed = False
    while slot_queue:
        verb, name = slot_queue.pop(0)
        if verb == "pull":
            ok = slot_pull(name, release)
            if not ok and slot_error and "not installed" in slot_error:
                # A short read is worth exactly one more go: the file is
                # stored on the server, the carousel is already interrupted,
                # and the alternative is a human noticing a 202 an hour later.
                print("srv: slot %s short; one retry" % name)
                ok = slot_pull(name, release)
            changed = ok or changed
        else:
            changed = slot_drop(name, release) or changed
    return changed


def slot_fail(why):
    """Record and print why a slot command did not take.

    Printed for a console that may not be attached, kept for the header that
    reaches the server either way.
    """
    global slot_error
    slot_error = why[:96]
    print("srv: %s" % why)


def fw_fail(why):
    """Record and print why an update did not install.

    Printed for a console that may not be attached, kept for the header that
    reaches the server either way.
    """
    global fw_error
    fw_error = why[:96]
    print("srv: firmware %s" % why)


def fw_load_etag():
    """The firmware etag this code.py was installed with, if any."""
    global fw_etag
    try:
        with open(FW_ETAG_PATH) as f:
            fw_etag = f.read().strip() or None
    except OSError:
        fw_etag = None


def fw_adler32(data, value=1):
    """Rolling Adler-32, the integrity check for a firmware download.

    Not a hash: this guards against a truncated or corrupted transfer over a
    LAN that already delivers the GIFs, not against someone on it. ulab is
    absent here and hashlib is not something this build can be relied on to
    carry, so eleven lines of arithmetic it is.
    """
    a = value & 0xFFFF
    b = (value >> 16) & 0xFFFF
    for byte in data:
        a = (a + byte) % 65521
        b = (b + a) % 65521
    return (b << 16) | a


def fw_install(resp, length, want_adler, etag):
    """Stream a firmware body to FW_TMP, verify it, and swap it in.

    Verification is length plus Adler-32 over exactly the bytes written, so a
    short read or a proxy that mangles the body cannot become a code.py that
    does not import. The previous file is kept as FW_BAK first: boot.py
    restores it if this one cannot get through NVM_FW_TRIES boots.
    """
    got = 0
    adler = 1
    with open(FW_TMP, "wb") as out:
        for part in resp.iter_content(1024):
            got += len(part)
            if got > length:
                fw_fail("oversold its length")
                return False
            adler = fw_adler32(part, adler)
            out.write(part)
    if got != length:
        fw_fail("short: %d of %d bytes" % (got, length))
        return False
    if want_adler is not None and adler != want_adler:
        fw_fail("adler32 %d != %d" % (adler, want_adler))
        return False
    try:
        try:
            os.remove(FW_BAK)
        except OSError:
            pass
        # Copy, not rename: the running code.py must stay in place until the
        # new one is ready, or a power cut mid-swap leaves no code.py at all.
        with open(FW_PATH, "rb") as src, open(FW_BAK, "wb") as dst:
            while True:
                part = src.read(1024)
                if not part:
                    break
                dst.write(part)
        os.remove(FW_PATH)
        os.rename(FW_TMP, FW_PATH)
    except OSError as err:
        fw_fail("cannot install (%s)" % err)
        return False
    if nvm is not None:
        nvm[NVM_FW_TRIES] = 0  # boot.py counts from here
    try:
        with open(FW_ETAG_PATH, "w") as f:
            f.write(etag or "")
    except OSError:
        pass
    print("srv: firmware %d bytes installed (etag %s); reloading" % (length, etag))
    return True


def fw_check():
    """One conditional GET for this board's own code.py.

    A 304 is the normal answer and costs one round trip an hour. A 200 is
    installed and the board reloads into it immediately — there is no point
    running the old code until the next power cut. Every failure path leaves
    the panel exactly as it was: this is the one feature that must never be
    able to take the display down.
    """
    global fw_next, fw_error
    fw_next = time.monotonic() + FW_CHECK_S
    if not flash_writable():
        return
    # Make room first. The board has 192 KB of RAM and gc.mem_free() was
    # measured drifting from ~66 KB to ~38 KB over five minutes of playback,
    # so an hour-old process asking adafruit_requests for a 60 KB body is the
    # one request most likely to hit MemoryError — which the broad except
    # below would turn into a silent "check failed". The held stream is a
    # socket and its buffers: dropping it costs one reconnect on the next
    # tick, and an install reboots anyway.
    stream_close("firmware check")
    gc.collect()
    resp = None
    try:
        headers = {"Accept": "text/x-python"}
        if fw_etag:
            headers["If-None-Match"] = fw_etag
        resp = srv_session.get(SERVER_BASE.rstrip("/") + FW_ROOT + "/code.py",
                               headers=headers, timeout=BULK_TIMEOUT_S)
        if resp.status_code == 304:
            resp.close()
            fw_error = None  # current: whatever went wrong before is history
            return
        if resp.status_code != 200:
            fw_fail("http %d" % resp.status_code)
            resp.close()
            return
        length = int(resp.headers.get("content-length") or 0)
        if not 0 < length <= MAX_FW_BYTES:
            fw_fail("refusing %d bytes" % length)
            resp.close()
            return
        want = resp.headers.get("x-firmware-adler32")
        ok = fw_install(resp, length, int(want) if want else None,
                        resp.headers.get("etag"))
        resp.close()
    except Exception as err:  # noqa: BLE001 - see srv_fetch: nothing here may
        #   cost more than one skipped check
        if resp is not None:
            resp.close()
        fw_fail("check failed (%s)" % err)
        ok = False
    finally:
        gc.collect()
    if not ok:
        try:
            os.remove(FW_TMP)
        except OSError:
            pass
        return
    # A hard reset, NOT supervisor.reload(): boot.py is where the rollback
    # lives, and reload() does not run it. With reload(), a new code.py that
    # raises on import would sit at the REPL forever — no network, no panel,
    # and nvm[3] still on 0, so the three-strikes restore could never fire.
    # A reset costs ~6 s of dark panel once an hour at most, and buys the
    # only recovery path this board has without a cable.
    microcontroller.reset()


# ---- why the last run ended (issue #30) ------------------------------------
#
# Same as the S3 (boards/matrixportal-s3/code.py): X-Boot on every /stream
# connect says why this run started and what the last uncaught exception was.
# The M4 already resets after one: the loader's _fail does it whenever a
# code.py.bak exists. What it never had is the record, so on 2026-11-10 its
# 63 minutes of silence left nothing behind. Line numbers in the record are
# the stripped file's (ledwall.firmware.strip_source reproduces it). A hang
# and a crash into safe mode are not recorded here (issue #31).

def _enum_word(value):
    """`microcontroller.ResetReason.POWER_ON` -> `POWER_ON`."""
    return str(value).split(".")[-1]


def _header_safe(text, limit):
    """Printable ASCII on one line, at most `limit` characters."""
    out = "".join(c if 32 <= ord(c) < 127 else "?" for c in str(text))
    return out[:limit]


def _crash_room():
    return nvm is not None and len(nvm) >= NVM_CRASH + NVM_CRASH_LEN


def crash_read():
    """(count, line) of the last recorded crash; (0, "") when there is none."""
    if not _crash_room():
        return 0, ""
    count = nvm[NVM_CRASH_COUNT]
    raw = bytes(nvm[NVM_CRASH:NVM_CRASH + NVM_CRASH_LEN])
    if count == 0xFF or raw[0:2] != b"LC":
        return 0, ""
    try:
        return count, str(raw[3:3 + raw[2]], "utf-8")
    except (UnicodeError, ValueError):
        return count, "?"


def crash_record(err):
    """Write `err` where the next boot reports it: `Type: message @line N`.
    Must never raise: it runs on the way down."""
    try:
        where = ""
        try:
            import traceback
            text = "".join(traceback.format_exception(err))
            at = text.rfind(", line ")
            if at >= 0:
                digits = ""
                for c in text[at + 7:]:
                    if not c.isdigit():
                        break
                    digits += c
                where = " @line " + digits
        except Exception:  # noqa: BLE001 - the type and message still help
            pass
        line = _header_safe("%s: %s%s" % (type(err).__name__, err, where),
                            NVM_CRASH_LEN - 3)
        if not _crash_room():
            return
        data = line.encode()
        nvm[NVM_CRASH:NVM_CRASH + NVM_CRASH_LEN] = (
            b"LC" + bytes([len(data)]) + data + bytes(NVM_CRASH_LEN - 3 - len(data)))
        count = nvm[NVM_CRASH_COUNT]
        # 0xFF is never-written flash; saturate at 254 rather than wrap.
        nvm[NVM_CRASH_COUNT] = 1 if count == 0xFF else min(count + 1, 0xFE)
    except Exception as werr:  # noqa: BLE001
        print("crash: could not record (%s)" % (werr,))


def boot_report():
    """Why this run started, and the last crash: one header-safe line."""
    parts = []
    try:
        parts.append("reset=%s" % _enum_word(microcontroller.cpu.reset_reason))
    except Exception:  # noqa: BLE001 - diagnostics must never raise
        parts.append("reset=?")
    try:
        parts.append("run=%s" % _enum_word(supervisor.runtime.run_reason))
    except Exception:  # noqa: BLE001
        parts.append("run=?")
    count, last = crash_read()
    if count:
        parts.append("crashes=%d last=%s" % (count, last))
    return _header_safe(" ".join(parts), 220)


BOOT_REPORT = boot_report()
print("boot: %s" % BOOT_REPORT)


def fw_mark_healthy():
    """Clear boot.py's rollback counter once this code.py has proved it runs.

    "Runs" means it is putting frames on the panel: the state a bad update
    cannot reach, and the only one every boot shares -- a board with no wifi,
    or with a Mac holding its flash, never opens a stream at all. Called
    from the frame loops (run_gif's 5 s stats block, black_hold's idle) and
    from the service tick; all three short-circuit on the first global read
    once the mark is in.
    """
    global fw_healthy
    if fw_healthy or nvm is None:
        return
    if time.monotonic() < FW_FIRST_CHECK_S:
        return
    fw_healthy = True
    if nvm[NVM_FW_TRIES] != 0:
        nvm[NVM_FW_TRIES] = 0
        print("srv: this firmware is healthy; rollback counter cleared")


def stream_line(line):
    """One event line from /stream. PING is pure liveness (srv_last_rx was
    already fed); NEW means a bake waits on /current.gif; BYE is the server's
    10-minute cap; CTL <words> is a control command relayed by the server,
    resolved by ctl_apply so the UI can pick a slot from anywhere. Unknown
    lines are logged and ignored (forward compat)."""
    global srv_got_new, srv_got_bye, srv_got_ctl, ctl_target
    if line == b"PING":
        return
    if line.startswith(b"NEW "):
        srv_got_new = True
        print("srv: stream %s" % line.decode())
    elif line == b"BYE":
        srv_got_bye = True
    elif line.startswith(b"CTL "):
        # Clear the previous command's target first: a command that resolves
        # to nothing must not re-fire the last slot switch. Unless a switch
        # from this same burst is still waiting to be taken.
        if not srv_got_ctl:
            ctl_target = None
        reply = ctl_apply(line[4:].decode())
        print("srv: stream %s -> %s" % (line.decode(), reply))
        if reply.startswith("ok") and ctl_target is not None:
            srv_got_ctl = True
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
    except Exception:  # noqa: BLE001 - esp32spi close raises RuntimeError
        #   on a wedged co-processor; a close may never take the loop down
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
    global net_last
    sk = None
    resp = bytearray()
    end = -1
    try:
        sk = srv_pool.socket()
        sk.settimeout(HTTP_TIMEOUT_S)
        # NINA 1.2.2 rejects hostname-mode socket_open outright
        # (BrokenPipeError at the SPI layer; probed on-device 2026-08-17).
        # getaddrinfo resolves to a packed IP first — the same path
        # adafruit_requests takes, and it costs ~2 ms.
        sk.connect(srv_pool.getaddrinfo(SRV_HOST, SRV_PORT)[0][4])
        req = ("GET %s/stream HTTP/1.1\r\nHost: %s:%d\r\n"
               "Connection: close\r\nAccept: text/x-led-stream\r\n"
               % (SERVER_ROOT, SRV_HOST, SRV_PORT))
        fs = srv_flash_state()
        if fs is not None:
            req += "X-Flash-Free: %d\r\n" % (fs[0] + fs[1])
        # What the carousel offers and where it stands. Without this header
        # the server has no evidence a command landed and refuses to relay
        # one at all (it answers 400, "no control channel").
        req += "X-Slots: %s\r\n" % slots_report()
        # The level it runs at: 1.00 after every reboot, which is the
        # server's cue to send the chosen one again.
        req += "X-Dim: %.2f\r\n" % dim_level
        # Why this run started and the last uncaught exception (issue #30).
        req += "X-Boot: %s%s\r\n" % (BOOT_REPORT, net_note())
        # Which code.py is actually running, so the server can say whether a
        # self-update has been taken instead of inferring it from a log line.
        # Absent on a board that has never updated itself.
        if fw_etag:
            req += "X-Firmware: %s\r\n" % fw_etag
        if fw_error:
            # One line of why the last update did not take. Cleared by the
            # next successful check, so it never outlives the problem.
            req += "X-Firmware-Error: %s\r\n" % fw_error
        if slot_error:
            # And why the last pull or drop did not take, on the same terms.
            req += "X-Slot-Error: %s\r\n" % slot_error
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
        net_last = ("%s: %s" % (type(err).__name__, err))[:60]
        print("srv: stream connect failed (%s)" % err)
        return 0
    if not resp.startswith(b"HTTP/1.1 200"):
        try:
            sk.close()
        except Exception:  # noqa: BLE001 - same as above
            pass
        print("srv: stream refused (%s)" % bytes(resp[:16]).decode())
        return -1
    # The 3 s timeout stays: this bundle's recv_into spins forever at
    # settimeout(0) (probed 2026-08-17 - it predates the timeout==0 break
    # upstream), so non-blocking reads are done by gating on _available()
    # in stream_service, and the timeout is only the bound on a lying
    # avail count.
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

    Steady state is one non-blocking read probe — a single ESP32SPI round
    trip, absorbed inside one frame — every STREAM_CHECK_S. Compare the
    conditional GET this replaced: 447-496 ms of frozen panel every 10 s.

    Events: NEW -> srv_fetch (transfer + install + srv_jump) and a reconnect
    on the next tick; BYE or STREAM_SILENCE_S of quiet -> reconnect; connect
    failure -> retry on the 10-20-40-60 s ladder so a black-holed server
    freezes the panel HTTP_TIMEOUT_S per minute, not per second.

    `release` is forwarded to srv_fetch: see there for why it matters.
    """
    global srv_next, srv_fails, srv_got_new, srv_got_bye, srv_last_rx, fw_next
    global slot_dirty, reset_mode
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
            if got == 0 and net_reset_due(srv_fails):
                srv_esp_reset()
            backoff = min(STREAM_RETRY_S * (2 ** (srv_fails - 1)),
                          STREAM_RETRY_MAX_S)
            srv_next = time.monotonic() + backoff
            print("srv: stream down (%d); retry in %ds" % (srv_fails, backoff))
            return
        srv_fails = 0
        print("srv: stream open, %d ms" % int((time.monotonic() - t0) * 1000))
        if fw_next == 0.0:
            # First successful connect: schedule the self-update check a
            # little later. Never at boot — a panel must come up and play
            # before it is allowed to rewrite its own code.
            fw_next = time.monotonic() + FW_FIRST_CHECK_S
    while srv_sock is not None:
        try:
            # _available() is the probe: one SPI round trip, measured
            # 1.4 ms. recv_into must never touch an idle socket (see
            # stream_connect); with bytes already buffered it returns
            # immediately via its num_read>0 break.
            n = (srv_sock.recv_into(srv_rxmv)
                 if srv_sock._available() else 0)
        except Exception as err:  # noqa: BLE001 - esp32spi raises its own
            #   types (BrokenPipeError, RuntimeError); none may stop the panel
            stream_close("read failed: %s" % err)
            srv_next = time.monotonic()  # reconnect on the next tick
            # Fall through rather than return: a NEW that arrived in the
            # connect burst is still pending and returning discards it. This
            # build rarely reaches here because the read is gated on
            # _available(), so an orderly close yields n == 0 and breaks
            # below. The S3 has no such peek, called recv_into on a closed
            # socket, took this path on every cycle and livelocked at one TCP
            # connect per frame (2026-09-02). Same fix in both builds.
            break
        if not n:
            break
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
    elif slot_queue or slot_dirty:
        # A pull or a drop rewrote /gifs. Reconnect so the next X-Slots
        # reports the new set: that report is the server's only evidence the
        # install landed, and the carousel picks the file up on its own lap.
        if slot_queue and may_install:
            slot_dirty = slot_drain(release) or slot_dirty
        if not slot_queue:
            stream_close("slots changed" if slot_dirty else "slot command")
            srv_next = time.monotonic()
            if slot_dirty:
                # And start over. Measured 2026-10-25 on the panel: after two
                # ~100 KB pulls the board could not allocate the decoder's
                # 24 KB for ANY slot — every open failed, the carousel parked
                # on black and stayed there through four relayed commands,
                # and only a restart brought pictures back. gc.collect() is no
                # answer: a collect does not defragment, and the download
                # buffers leave the heap in pieces. Two seconds of reload is
                # the cheap, deterministic fix, and the rescan it forces is
                # one the new file needs anyway.
                reset_mode = "reload"
            slot_dirty = False
    elif srv_got_ctl:
        # The carousel is about to move (gif_mode consumes the flag); drop the
        # stream so the reconnect re-sends X-Slots with the new `*`. That
        # report is the server's only evidence the command landed — without
        # this the show answers 202 forever and the UI never marks the slot.
        stream_close("control command")
        srv_next = time.monotonic()
    elif time.monotonic() - srv_last_rx > STREAM_SILENCE_S:
        stream_close("silent %ds" % STREAM_SILENCE_S)
        srv_next = time.monotonic()
    if reset_mode is not None:
        # Close first so the server sees a clean disconnect and can start
        # timing the reconnect, which is its only evidence the board came
        # back. `reload` restarts code.py (~2 s, boot.py untouched); `reboot`
        # is a hard reset that re-runs boot.py, which is what a firmware
        # rollback needs. Neither returns.
        stream_close("%s requested" % reset_mode)
        print("srv: %s now" % reset_mode)
        if reset_mode == "reload":
            supervisor.reload()
        else:
            microcontroller.reset()
    fw_mark_healthy()
    # Last, and only with the stream settled: fw_check reloads on success, so
    # nothing after it would run. A download here costs the same frozen frames
    # a bake does, and happens an order of magnitude less often.
    if fw_next and time.monotonic() >= fw_next and srv_sock is not None \
            and may_install:
        fw_check()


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
    fw_load_etag()
    print("srv: %s, cached gif %s, etag %s"
          % (srv_url, "yes" if srv_gif_present() else "no", srv_etag))
    print("srv: firmware %s, etag %s, boot tries %s"
          % (FW_ROOT + "/code.py", fw_etag,
             nvm[NVM_FW_TRIES] if nvm is not None else "n/a"))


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
gif_oom = False  # last open_gif failed for want of heap, not a bad file

def open_gif(path):
    """Start decoding `path` onto the panel. Returns the gif, or None.

    Kept separate from run_gif so a stream service tick can happen between
    frames WITHOUT closing the decoder: the object keeps its own decode
    position, so resuming is free and the animation never jumps back to
    frame 0.
    """
    global fps_t, fps_shown, fps_worst, fps_late, fps_prev_t, gif_oom, gif_live
    fps_t = time.monotonic()
    fps_shown = 0
    fps_worst = fps_late = 0.0
    fps_prev_t = 0.0  # new gif, new cadence: no gap to charge yet
    # The decoder wants ~24 KB contiguous for a 64x32 gif (measured:
    # "allocating 24024 bytes"). Collect first: by the time a slot changes
    # the heap is sawtoothed down to single-digit KB by the stats line, and
    # this is the largest allocation the firmware ever asks for.
    gc.collect()
    gif_oom = False
    try:
        gif = gifio.OnDiskGif(path)
    except (OSError, ValueError, MemoryError) as err:
        # MemoryError belongs here with the others. Uncaught, it ends the
        # program: the board drops to the REPL, dark and off the network,
        # recoverable only over USB. That is what happened to the 64754-byte
        # build this board installed at 13:24 -- it was read as a failed
        # download for hours. The flag tells the carousel which kind of no
        # this was: a file that will not decode is dropped, a heap with no
        # room is waited out.
        gif_oom = isinstance(err, MemoryError)
        print("gif: cannot play %s (%s)" % (path, err))
        return None
    print("gif: playing %s (%dx%d, %d frames)"
          % (path, gif.width, gif.height, gif.frame_count))
    group = displayio.Group()
    group.append(gif_tile(gif))
    display.root_group = group
    gif_live = (gif, group)
    return gif


def close_gif(gif):
    """Detach the bitmap and hand the file back to the filesystem."""
    global gif_live
    gif_live = None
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
        step = button_step()
        if step:
            return step
        if srv_due():
            return 2
        work_t = time.monotonic()
        delay = gif.next_frame()
        if dim_level < 1.0 and dim_fits(gif):
            dim_blend(gif)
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
            # Playing frames is the proof boot.py's counter wants, and this
            # is the only hook that sees it on a server-off boot: a gif loops
            # forever, so the carousel head runs once at ~2 s and the service
            # tick never fires at all. Measured nvm[3] climbing 1 -> 2 across
            # two USB boots with the mark at the carousel head instead.
            fw_mark_healthy()


def black_hold():
    """The "off" slot: dark panel that still honors every interrupt."""
    fb[:] = bytes(FRAME_BYTES)
    matrix.refresh()
    print("gif: black (panel off; buttons, CDC and the server stream still live)")
    while True:
        if ser is not None and ser.in_waiting:
            return 0
        step = button_step()
        if step:
            return step
        if srv_due():
            # Nothing is open here, so service in place: only a fresh bake
            # (which sets srv_jump) or a relayed command is worth leaving the
            # black slot for, and staying put keeps this from reprinting its
            # banner every tick.
            stream_service()
            if srv_jump or srv_got_ctl:
                return 2
            continue
        # A dark panel still counts: the file imported, the matrix is up and
        # this loop is running it. Without this a board parked on black with
        # the server off (no wifi, or a Mac holding the flash) would never
        # clear nvm[3] either. Twenty short-circuited calls a second against
        # a 50 ms sleep.
        fw_mark_healthy()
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
    global srv_got_ctl, ctl_target
    failed = 0
    announced = -1
    while True:
        slots = build_slots()
        # A relayed command outranks a fresh bake: it is someone asking, now,
        # for this slot. Taken here, between frames, because the gif playing
        # has its file open and gifio may only be torn down at a boundary.
        if srv_got_ctl:
            srv_got_ctl = False
            if ctl_target is not None:
                selected = ctl_target % len(slots)
                remember(selected)
            ctl_target = None
        elif srv_jump:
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
                        print("gif: flash rewritten (bake or slot); rescanning")
                        break
                    if srv_got_ctl:
                        break  # the loop head takes ctl_target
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
            if gif_oom:
                # Out of heap, not a bad file: park dark and stop trying. The
                # black slot needs no decoder and keeps buttons, CDC and the
                # stream alive, so a bake or a ctl can still wake the panel —
                # and whatever the server has cached stays cached.
                print("gif: no room to decode %s; parking on black" % path)
                selected = 0
                continue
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
# A crash is recorded for the next boot's X-Boot, then re-raised: the
# loader's _fail resets the board (when a code.py.bak exists) exactly as
# before, so this changes what is remembered, not what happens.
try:
    while not supervisor.runtime.usb_connected \
            and time.monotonic() < USB_SETTLE_S:
        time.sleep(0.05)
    stream_service()
    _boot_drain = time.monotonic() + 0.6
    while srv_sock is not None and not srv_jump and time.monotonic() < _boot_drain:
        time.sleep(0.05)
        stream_service()

    while True:
        gif_mode()  # returns only when stream bytes arrive (never, with no CDC)
        stream_until_idle()
except Exception as crash:  # noqa: BLE001 - recorded, then the loader's _fail
    crash_record(crash)
    raise
