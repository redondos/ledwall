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
#   stream -- live frames from the bridge over EITHER transport: usb_cdc.data
#             (~57 KB/s, this board's measured USB CDC ceiling) or a TCP
#             socket the board listens on (517 KB/s measured 2026-09-02 with
#             boards/matrixportal-s3/probe_tcp.py, ~9x the USB path, which is the whole
#             reason it exists). Whichever speaks first owns the panel; 3s of
#             silence falls back to gif mode. Buttons do nothing here; the
#             host owns the picture.
#   fx     -- generative patterns computed ON the board: every /fx/*.py is a
#             carousel slot after the gifs. A module simulates a SIZE x SIZE
#             field in ulab and hands back uint8 palette indices per frame;
#             displayio colourises and scales it to the panel in C (1.3 ms a
#             frame), so the ulab step is the whole frame budget. Contract in
#             fx/gray_scott.py. Same interrupts as gif: buttons, stream
#             bytes, server ticks.
#   Remote switching: TCP MATRIX_CTL_PORT (5002), one line per connection -
#             list | status | next | prev | slot N | fx NAME | gif NAME |
#             black | server | pull NAME | drop NAME - replies "ok ..." or
#             "err ...". See ctl_poll. pull/drop replace /gifs/NAME.gif from
#             the server's <root>/gifs/NAME.gif (stream_service drains them).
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
import sys
import errno
import os
import storage
import supervisor
import time

import board
import bitmaptools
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
FX_DIR = "/fx"  # on-board generative modules; a slot each, after /gifs
FX_YIELD_S = 0.004  # minimum sleep per fx frame, so the web workflow (the
#   console) keeps getting CPU while an effect runs at or over budget
CTL_PORT = int(os.getenv("MATRIX_CTL_PORT") or "5002")  # remote carousel
#   switching, see ctl_poll. 0 disables it.
CTL_TIMEOUT_S = 0.5  # a connected control client may hold a frame this long
NVM_SLOT = 2  # dedicated carousel slot; preserved across power loss
# The last uncaught exception (issue #30): nvm[15] counts them, nvm[16:176]
# holds b"LC" + length + the line crash_record wrote. Written only on a crash,
# so it costs no wear in normal running, and it survives a power cycle, which
# is how a stopped board usually gets fixed (2026-11-10: reset by hand).
NVM_CRASH_COUNT = 15
NVM_CRASH = 16
NVM_CRASH_LEN = 160
# Safe mode (issue #30; incident-2026-11-10-s3-dark-9h-frame-streams): a
# crash below Python ends code.py with no exception to record, and the board
# then sat in safe mode, dark, for 9.5 hours. CircuitPython runs /safemode.py
# in safe mode (never for a USER button entry): it records the reason here
# and resets the board, at most 3 times in a row without a healthy run.
# code.py installs that file from SAFEMODE_SRC (the over-the-air update only
# replaces code.py) and clears the run once healthy (fw_mark_healthy).
NVM_SM_RUN = 4  # safe-mode entries since the last healthy run
NVM_SM_TOTAL = 5  # all of them, saturating at 254; reported in X-Boot
NVM_SM = 176  # b"SM" + length + the reason's name
NVM_SM_LEN = 24
SAFEMODE_PATH = "/safemode.py"
# The nvm offsets inside are NVM_SM_RUN, NVM_SM_TOTAL and NVM_SM above.
SAFEMODE_SRC = "\n".join((
    'import microcontroller',
    'import supervisor',
    'import time',
    '',
    'TRIES = 3',
    'RESET_ON = ("BROWNOUT", "GC_ALLOC_OUTSIDE_VM", "HARD_FAULT", "INTERRUPT_ERROR",',
    '            "NLR_JUMP_FAIL", "NO_HEAP", "SDK_FATAL_ERROR", "STACK_OVERFLOW",',
    '            "WATCHDOG")',
    'reason = str(supervisor.runtime.safe_mode_reason).split(".")[-1]',
    'run = TRIES',
    'nvm = microcontroller.nvm',
    'try:',
    '    run = nvm[4]',
    '    run = 0 if run == 0xFF else run',
    '    total = nvm[5]',
    '    total = 0 if total == 0xFF else total',
    '    nvm[4] = min(run + 1, 0xFE)',
    '    nvm[5] = min(total + 1, 0xFE)',
    '    name = reason.encode()[:21]',
    '    nvm[176:200] = b"SM" + bytes([len(name)]) + name + bytes(21 - len(name))',
    'except Exception as err:',
    '    print("safemode: could not record (%s)" % err)',
    'print("safemode: %s, %d in a row" % (reason, run + 1))',
    'if reason in RESET_ON and run < TRIES:',
    '    time.sleep(5)',
    '    microcontroller.reset()',
    '',
)) + "\n"
NVM_FW_TRIES = 3  # nvm[3]: boots since a self-update, cleared once this
#   code.py has run long enough to be called healthy. boot.py restores
#   /code.py.bak when it reaches its FW_TRIES, which is what stands between
#   a bad over-the-air write and a deploy.sh push by hand.
IDLE_S = 3.0  # stream silence before falling back to gif
# Loading-progress bar colour, RGB565. The M4 build draws this full-scale
# white (0xFFFF); on this panel that is genuinely painful - same 64 lit
# pixels, but a 2.5 mm pitch packs them into ~160 mm instead of the M4
# panel's much wider span, so the areal brightness is far higher. 0x2104 is
# a neutral ~1/8 white (R 4/31, G 8/63, B 4/31), which still lands on 2/16
# once the panel's 4-bit-per-channel drive quantises it, so the bar stays
# legible against black. The M4 is deliberately left alone.
PROGRESS_RGB565 = 0x2104
PROGRESS_LO = PROGRESS_RGB565 & 0xFF
PROGRESS_HI = PROGRESS_RGB565 >> 8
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
SERVER_GIF = "/server.gif"  # outside /gifs: those are named slots (pull/drop)
SERVER_TMP = "/server.gif.tmp"
ETAG_PATH = "/server.etag"
# Cloudflare Access service token, for polling the public server name from
# outside the home LAN. Sent only over https, never in cleartext. Unset =
# anonymous (Access then 302s to its login page, which srv_download's GIF
# magic check rejects cleanly).
CF_ACCESS_ID = os.getenv("CF_ACCESS_CLIENT_ID")
CF_ACCESS_SECRET = os.getenv("CF_ACCESS_CLIENT_SECRET")
# Server push: the panel holds GET /stream open and the server writes one
# line the moment a bake lands. Native ESP32-S3 Wi-Fi keeps the socket local
# to the main processor; one non-blocking read runs per STREAM_CHECK_S.
STREAM_CHECK_S = 0.3  # between read probes; one frame absorbs the cost.
#   Was 1.0: a knob slider in the UI then lagged up to a second behind the
#   hand moving it (2026-10-24). A non-blocking recv on the native socket is
#   microseconds, so three probes a second cost nothing visible.
STREAM_RETRY_S = 10.0  # first reconnect delay; doubles per consecutive
#   failure (10 -> 20 -> 40 -> 60), because a black-holed server costs
#   HTTP_TIMEOUT_S of frozen panel per attempt. Any success resets it.
STREAM_RETRY_MAX_S = 60.0
POLL_REMOTE_S = 45.0  # remote (https) cadence: one conditional GET per tick;
#   the raw-socket /stream cannot ride through Cloudflare (plain HTTP, and
#   the edge reaps idle held connections), so remote mode polls instead. A
#   bake lands within this window; 45 s matches the M4's old poll and is
#   invisible for a party display.
STREAM_SILENCE_S = 60.0  # liveness: the server pings every 25 s, so two
#   missed pings and change means the hold is dead (NAT reaped it, the pod
#   restarted); reconnect rather than trust it.
HTTP_TIMEOUT_S = 3.0
WIFI_TIMEOUT_S = 12.0
WDT_S = 60.0  # hardware watchdog (issue #31): this long without a frame on
#   the panel or a download chunk arriving resets the board. The longest
#   single blocking call is one wifi connect (WIFI_TIMEOUT_S, fed between
#   candidates) or an 8 s TLS request, well inside it.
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

# Self-update, as on the M4: the image that serves the loops also serves
# this board's own code.py (GET /firmware/64x64/code.py, comment-stripped by
# the server). Checked FW_FIRST_CHECK_S after the first stream connect, never
# at boot, then every FW_CHECK_S; `update` over the stream pulls it forward.
FW_ROOT = "/firmware/%dx%d" % (WIDTH, HEIGHT)
FW_PATH = "/code.py"
FW_TMP = "/code.py.tmp"
FW_BAK = "/code.py.bak"  # the copy boot.py restores after FW_TRIES boots
FW_ETAG_PATH = "/code.etag"
FW_CHECK_S = 3600.0
FW_FIRST_CHECK_S = 30.0  # after the first connect, not at boot
MAX_FW_BYTES = 256 * 1024  # code.py is ~90 KB with comments, about half
#   that as served; a sanity bound, and the rollback copy fits beside it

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
    # section in docs/matrixportal-s3.md.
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


def scan_fx():
    """On-board effect modules, alphabetical. Empty if /fx is absent."""
    try:
        names = sorted(
            n for n in os.listdir(FX_DIR)
            if n.endswith(".py") and not n.startswith(".")
        )
    except OSError:
        return []
    return [FX_DIR + "/" + n for n in names]


def is_fx(path):
    return path is not None and path.startswith(FX_DIR + "/")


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

# The push channel (GET <SERVER_ROOT>/stream) rides a raw socket, not
# adafruit_requests:
# requests owns request/response lifecycles, and this socket deliberately has
# neither — it is a held connection whose body is an unbounded line stream.
def srv_set_server(base):
    """Point server mode at `base`, or disable it entirely when base is None.

    Late-bound because each network in settings.toml carries its own server.
    led-visualsgen answers on a private VIP at home; away from home the same
    service is reachable only as https://visuals.example.com through
    Cloudflare Access, with a service token (CF_ACCESS_* keys). A network
    with no server key gets no server at all — never a doomed poll.

    https sets SRV_TLS, which (a) sends the Access token headers, (b) uses
    the longer SRV_TIMEOUT_S (edge TLS handshake + WAN RTT do not fit the
    LAN's 3 s budget), and (c) disables the raw-socket /stream channel in
    favour of POLL_REMOTE_S conditional GETs — adafruit_requests carries
    the TLS; the handwritten socket path stays LAN-only.
    """
    global SERVER_BASE, srv_url, SRV_HOST, SRV_PORT, SRV_TLS, SRV_TIMEOUT_S
    SERVER_BASE = base
    if not base:
        srv_url, SRV_HOST, SRV_PORT = None, None, 0
        SRV_TLS, SRV_TIMEOUT_S = False, HTTP_TIMEOUT_S
        return
    SRV_TLS = base.startswith("https://")
    SRV_TIMEOUT_S = 8.0 if SRV_TLS else HTTP_TIMEOUT_S
    srv_url = base.rstrip("/") + SERVER_ROOT + "/current.gif"
    _hp = base.split("//", 1)[-1].split("/", 1)[0]
    SRV_HOST, _, _p = _hp.partition(":")
    SRV_PORT = int(_p or ("443" if SRV_TLS else "80"))


# Home default; wifi_up() re-points this once the joined SSID is known.
srv_set_server(SERVER_BASE)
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
srv_got_ctl = False  # a CTL line set ctl_target: the carousel must move
srv_got_bye = False  # the server closed its 10-minute cap
slot_queue = []  # ("pull"|"drop", name) relayed by the server, drained by
#   stream_service where the open gif can be handed back first
slot_error = None  # why the last pull or drop did not take, sent on connect
#   as X-Slot-Error: from the server a refused pull and a lost one look
#   identical otherwise. Cleared by the next one that works.
reset_mode = None  # "reload" or "reboot" asked for over the stream, performed
#   by stream_service once the socket is closed cleanly
fw_etag = None  # last firmware etag installed, from /code.etag
fw_next = 0.0  # monotonic of the next self-update check (0 = not scheduled)
fw_healthy = False  # this code.py has run long enough to clear nvm[3]
fw_error = None  # why the last self-update did not install, sent on connect
#   as X-Firmware-Error. Initialised here because stream_connect reads it on
#   every connect: missing on the M4 (0.11.3-0.12.0) it took the board off
#   the network while the panel kept playing.
srv_rxbuf = bytearray(256)
srv_rxmv = memoryview(srv_rxbuf)
srv_line = bytearray(192)  # current partial event line (a CTL may carry text)
srv_line_len = 0


def srv_off(why):
    """Stop server networking for this session (one line, then never again)."""
    global srv_state, srv_last_err
    srv_state = -1
    srv_last_err = "off: " + why  # status_line's most important case: the
    #   session was disarmed before any request, so nothing ever raises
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
wifi_joined = None  # SSID actually associated, as matched against settings
srv_last_err = ""  # last server-path failure, for status_line()


def status_line():
    """One-line diagnostic of every gate between boot and a fetch.

    Sent to each TCP frame client on accept. This board has no console away
    from its primary SSID, and the failures that matter most (srv_off before
    any request, an SSID that mapped to no server) never reach flash — a
    read-only filesystem is itself one of the causes. The socket always
    works, so the socket is the console. Frame senders never read, so the
    banner is invisible to the bridge.
    """
    try:
        ro = storage.getmount("/").readonly
    except Exception:  # noqa: BLE001 - diagnostics must never raise
        ro = "?"
    try:
        import wifi
        link = "rssi=%s pm=%s" % (wifi.radio.ap_info.rssi, wifi.radio.power_management)
    except Exception as err:  # noqa: BLE001
        link = "rssi=? pm=?(%s)" % (err,)
    return ("status ssid=%s %s url=%s srv_state=%s wifi_state=%s usb=%s "
            "flash_ro=%s etag=%s gif=%s err=%s boot[%s]\n"
            % (wifi_joined, link, srv_url, srv_state, wifi_state,
               supervisor.runtime.usb_connected, ro, srv_etag,
               srv_gif_present(), srv_last_err or "none", BOOT_REPORT))


# ---- why the last run ended (issue #30) ------------------------------------
#
# 2026-11-10: both boards' programs stopped and stayed down until someone
# reset them, and the reset destroyed the only evidence (the console). So the
# board now says, on every /stream connect (X-Boot) and in `status`, why this
# run started and what the last uncaught exception was. A hang raises nothing
# and a C-level crash goes to safe mode, where code.py does not run: neither
# is recorded here (the watchdog, issue #31, is the answer to both).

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


def safemode_read():
    """(count, reason) of the safe-mode entries /safemode.py recorded;
    (0, "") when there are none."""
    if nvm is None or len(nvm) < NVM_SM + NVM_SM_LEN:
        return 0, ""
    count = nvm[NVM_SM_TOTAL]
    raw = bytes(nvm[NVM_SM:NVM_SM + NVM_SM_LEN])
    if count == 0xFF or raw[0:2] != b"SM":
        return 0, ""
    try:
        return count, str(raw[3:3 + raw[2]], "utf-8")
    except (UnicodeError, ValueError):
        return count, "?"


def safemode_install():
    """Make /safemode.py SAFEMODE_SRC. Called once per healthy run; a no-op
    when it already matches or the host owns the flash. Never raises."""
    try:
        with open(SAFEMODE_PATH) as f:
            if f.read() == SAFEMODE_SRC:
                return
    except OSError:
        pass
    if not flash_writable():
        return
    tmp = SAFEMODE_PATH + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write(SAFEMODE_SRC)
        try:
            os.remove(SAFEMODE_PATH)
        except OSError:
            pass
        os.rename(tmp, SAFEMODE_PATH)
        print("boot: installed %s" % SAFEMODE_PATH)
    except OSError as err:
        print("boot: cannot install %s (%s)" % (SAFEMODE_PATH, err))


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
    count, why = safemode_read()
    if count:
        parts.append("safemode=%d last=%s" % (count, why))
    return _header_safe(" ".join(parts), 220)


wdt = None  # microcontroller.watchdog once armed


def wdt_arm():
    """Arm the hardware watchdog in RESET mode. None, or why it could not.

    CircuitPython keeps a RESET-mode watchdog running after code.py dies of
    an exception (shared-module/watchdog: only Ctrl-C and reloads disarm
    it), so a hang and a stopped program both end in a reset. On the
    ESP32-S3 that reset boots normally with reset=WATCHDOG; a panic that
    lands in safe mode instead is /safemode.py's to reset out of.
    """
    global wdt
    try:
        from watchdog import WatchDogMode

        w = microcontroller.watchdog
        w.timeout = WDT_S
        w.mode = WatchDogMode.RESET
    except Exception as err:  # noqa: BLE001 - a build without watchdog still plays
        print("boot: no watchdog (%r)" % (err,))
        return repr(err)
    wdt = w
    print("boot: watchdog armed, %d s" % WDT_S)
    return None


def wdt_feed():
    """Progress: a frame reached the panel or a download chunk arrived. Only
    those feed it, so a loop that spins without either is still caught."""
    if wdt is not None:
        wdt.feed()


# The report says so when the watchdog is missing; armed is the normal case.
BOOT_REPORT = boot_report() + (" wdt=off" if wdt_arm() else "")
print("boot: %s" % BOOT_REPORT)


def wifi_networks():
    """(ssid, password, server) from settings.toml, in priority order.

    Entry 0 is always CIRCUITPY_WIFI_*, because the firmware's web workflow
    can only ever use that one: supervisor/shared/web_workflow/web_workflow.c
    reads CIRCUITPY_WIFI_SSID and nothing else, and on failure it DISABLES
    the radio. Keeping home first is what keeps the console — this board's
    only console — working. WIFI_2_*, WIFI_3_* ... are read by us alone.

    Each entry may carry its own WIFI_<n>_SERVER; omitting it disables server
    mode on that network, which is the right default anywhere but home.
    """
    nets = []
    ssid = os.getenv("CIRCUITPY_WIFI_SSID")
    if ssid:
        nets.append((ssid, os.getenv("CIRCUITPY_WIFI_PASSWORD"),
                     os.getenv("MATRIX_LED_SERVER")))
    n = 2
    while True:
        ssid = os.getenv("WIFI_%d_SSID" % n)
        if not ssid:
            break
        nets.append((ssid, os.getenv("WIFI_%d_PASSWORD" % n),
                     os.getenv("WIFI_%d_SERVER" % n)))
        n += 1
    return nets


def wifi_join(wifi, nets):
    """Scan, then associate with the strongest known network. SSID or None.

    One ~3 s scan beats trying each candidate blind: a blind attempt costs
    WIFI_TIMEOUT_S apiece when the network is absent, and would also settle
    for a weak AP that merely appears earlier in settings.toml.
    """
    seen = {}
    try:
        for net in wifi.radio.start_scanning_networks():
            if net.ssid and net.rssi > seen.get(net.ssid, -1000):
                seen[net.ssid] = net.rssi
    finally:
        # A live scan blocks connect(); this must run on every path.
        wifi.radio.stop_scanning_networks()
    ranked = [(seen[s], s, pw) for s, pw, _srv in nets if s in seen]
    # key= matters: passwords may be None and must never be compared.
    ranked.sort(key=lambda t: t[0], reverse=True)
    if not ranked:
        print("net: scanned %d APs, none of our %d known networks"
              % (len(seen), len(nets)))
    for rssi, ssid, password in ranked:
        try:
            wdt_feed()  # each candidate may block WIFI_TIMEOUT_S
            # `or ""`: open networks store no password; connect() wants str.
            wifi.radio.connect(ssid, password or "", timeout=WIFI_TIMEOUT_S)
            return ssid
        except Exception as err:  # noqa: BLE001 - try the next candidate
            print("net: %s (%d dBm) refused us (%s)" % (ssid, rssi, err))
    return None


def wifi_up():
    """Associate if needed. True once wifi.radio is connected.

    Split out of srv_connect because the TCP frame transport needs the radio
    even when no server is configured: both features share one association,
    and one permanent give-up.
    """
    global wifi_state, wifi_joined
    if wifi_state:
        return wifi_state == 1
    nets = wifi_networks()
    if not nets:
        wifi_state = -1
        print("net: no CIRCUITPY_WIFI_SSID in settings.toml")
        return False
    try:
        import wifi

        # Load-bearing: when its one SSID is absent the supervisor leaves the
        # radio switched OFF (web_workflow.c, connect fail -> set_enabled
        # False). Anywhere but home, this line is what makes the rest work.
        if not wifi.radio.enabled:
            wifi.radio.enabled = True
        if wifi.radio.connected:
            # Only the supervisor can have associated us this early, and it
            # only ever uses the primary, so ap_info is a safe read-back.
            info = wifi.radio.ap_info
            joined = info.ssid if info else nets[0][0]
        else:
            joined = wifi_join(wifi, nets)
        if joined is None:
            wifi_state = -1
            print("net: no known network in range (%d configured)" % len(nets))
            return False
        server = None
        for ssid, _pw, srv in nets:
            if ssid == joined:
                server = srv
                break
        wifi_joined = joined
        srv_set_server(server)
        # Modem power save (the default, MIN) makes every TCP ACK wait for a
        # DTIM wake: 8 KB stream frames took 110 ms of socket reads each
        # (8 fps) at -49 dBm (§0b, 2026-10-24). Wall power here, so trade
        # the milliwatts for latency. Set here, not in wifi_join: at home
        # the supervisor has already associated us before code.py runs.
        try:
            wifi.radio.power_management = wifi.PowerManagement.NONE
        except Exception as err:  # noqa: BLE001 - older firmware: keep going
            print("net: cannot turn wifi power save off (%r)" % (err,))
        print("net: wifi %s, ip %s, server %s"
              % (joined, wifi.radio.ipv4_address, server or "none"))
    except Exception as err:  # noqa: BLE001 - wrong credentials or a missing
        # module must never stop local playback.
        wifi_state = -1
        print("net: wifi unavailable (%s)" % err)
        return False
    wifi_state = 1
    return True


def srv_log_err(where, err):
    """Record the last server-path failure: memory first, flash if allowed.

    `srv_last_err` always gets it, because status_line() must be able to
    report a failure even when the filesystem is read-only — and a
    host-owned filesystem is itself one of the faults worth reporting.
    The flash copy is a convenience for a later USB session: one line,
    overwritten each time, since the last error is the one being debugged.
    """
    global srv_last_err
    srv_last_err = "%s: %s: %s" % (where, type(err).__name__, err)
    try:
        if storage.getmount("/").readonly:
            return
        with open("/srv-error.log", "w") as f:
            f.write("t=%d %s\n" % (time.monotonic(), srv_last_err))
    except OSError:
        pass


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
        srv_log_err("session", err)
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


# Flash is erased in 4 KB sectors, and this port erases and rewrites every
# sector a write touches, at once. A download arrives in socket-sized pieces:
# iter_content(1024) yields 1024-byte parts, but a short one (the rest of the
# header read, a slow segment) shifts every later write off the sector grid,
# and from then on most writes straddle two sectors and each sector is
# rewritten several times. Measured on this board 2026-11-06, a 172 KB gif
# from the server: 11.8-13.8 s written as it arrived, 4.3-4.8 s through
# SectorWriter, 0.6-2.0 s for the transfer alone. Synthetic 256 KB writes
# put the cost on alignment, not size: 1024- and 4096-byte aligned writes
# both took 5.8 s, 1000-byte writes 19.6 s. Time is spent erasing, so the
# same factor is [INFERENCE] the extra wear per downloaded byte. One shared
# buffer: downloads never overlap, and 4 KB once beats 4 KB per fetch.
FLASH_SECTOR = 4096
sector_buf = bytearray(FLASH_SECTOR)


class SectorWriter:
    """Collects writes into whole, aligned sectors for `out`; close() writes
    the tail. Only valid for a file written from offset 0."""

    def __init__(self, out):
        self.out = out
        self.fill = 0

    def write(self, part):
        src = memoryview(part)
        i = 0
        n = len(part)
        while i < n:
            k = min(FLASH_SECTOR - self.fill, n - i)
            sector_buf[self.fill:self.fill + k] = src[i:i + k]
            self.fill += k
            i += k
            if self.fill == FLASH_SECTOR:
                self.out.write(sector_buf)
                self.fill = 0

    def close(self):
        if self.fill:
            self.out.write(memoryview(sector_buf)[:self.fill])
            self.fill = 0


def srv_download(resp, length):
    """Stream the body into SERVER_TMP. Bytes written, or -1 if it is not a gif.

    The panel goes black with a dim bottom-row progress bar (PROGRESS_RGB565,
    ~1/8 white - the M4 build uses full white) for the whole
    transfer. This only ever runs once a 200 body has started, so 304s and
    connection failures never touch the display; afterwards the next frame
    blit (the new gif, the old loop, or srv_repaint_fallback's splash)
    repaints the panel.

    Never buffers the whole response: 4 KB at a time (SectorWriter), to flash.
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
        sink = SectorWriter(out)
        for part in resp.iter_content(1024):
            if len(head) < 6:
                head += part[:6 - len(head)]
                if len(head) == 6 and head not in (b"GIF87a", b"GIF89a"):
                    bad = True
                    break
            wdt_feed()
            got += len(part)
            if got > length:
                bad = True  # server oversold Content-Length; distrust the lot
                break
            sink.write(part)
            want = WIDTH * got // length
            if want > lit:
                while lit < want:
                    o = row + lit * 2
                    fb[o] = PROGRESS_LO
                    fb[o + 1] = PROGRESS_HI
                    lit += 1
                matrix.refresh()
        sink.close()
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
    if SRV_TLS and CF_ACCESS_ID and CF_ACCESS_SECRET:
        headers["CF-Access-Client-Id"] = CF_ACCESS_ID
        headers["CF-Access-Client-Secret"] = CF_ACCESS_SECRET
    resp = None
    try:
        resp = srv_session.get(srv_url, headers=headers, timeout=SRV_TIMEOUT_S)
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
        srv_log_err("fetch", err)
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


def slot_fail(why):
    """Record and print why a slot command did not take: printed for a
    console that may not be attached, kept for the X-Slot-Error header that
    reaches the server either way."""
    global slot_error
    slot_error = why[:96]
    print("srv: %s" % why)


def slot_pull(name, release=None):
    """Fetch one named slot into /gifs. True when the file changed.

    The same shape as srv_fetch, against <SERVER_ROOT>/gifs/<name>.gif:
    stream to a .tmp, check the GIF magic and the length, then rename.
    `release` closes the playing gif first, because replacing a file the
    decoder is reading is how FAT corruption happens.
    """
    global slot_error
    url = SERVER_BASE.rstrip("/") + SERVER_ROOT + "/gifs/" + name + ".gif"
    tmp = slot_path(name) + ".tmp"
    resp = None
    got = 0
    length = 0
    bad = False
    try:
        resp = srv_session.get(url, headers={"Accept": "image/gif"},
                               timeout=SRV_TIMEOUT_S)
        if resp.status_code != 200:
            slot_fail("slot %s http %d" % (name, resp.status_code))
            resp.close()
            return False
        length = int(resp.headers.get("content-length") or 0)
        if not 0 < length <= MAX_GIF_BYTES:
            slot_fail("refusing %d bytes for slot %s" % (length, name))
            resp.close()
            return False
        fs = srv_flash_state()
        if fs is not None and length > fs[0] - 8192:
            slot_fail("slot %s needs %d, only %d free" % (name, length, fs[0]))
            resp.close()
            return False
        if release is not None:
            release()  # from here on we write
        try:
            os.mkdir(GIF_DIR)
        except OSError:
            pass  # already there, the normal case
        head = b""
        with open(tmp, "wb") as out:
            sink = SectorWriter(out)
            for part in resp.iter_content(1024):
                if len(head) < 6:
                    head += part[:6 - len(head)]
                    if len(head) == 6 and head not in (b"GIF87a", b"GIF89a"):
                        bad = True
                        break
                wdt_feed()
                got += len(part)
                if got > length:
                    bad = True
                    break
                sink.write(part)
            sink.close()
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
    slot_error = None  # installed: whatever went wrong before is history
    print("srv: slot %s installed, %d bytes" % (name, length))
    return True


def slot_drop(name, release=None):
    """Remove one named slot. True when a file went away."""
    global slot_error
    if release is not None:
        release()
    try:
        os.remove(slot_path(name))
    except OSError:
        slot_fail("slot %s was not there" % name)
        return False
    slot_error = None
    print("srv: slot %s removed" % name)
    return True


def slot_drain(release=None):
    """Run the queued pull/drop commands. True when /gifs changed.

    Called from stream_service, where the caller can hand back an open gif.
    Adding or removing a file shifts every carousel index after it, so the
    selection follows the slot it was on by path: otherwise a running effect
    would be reported (X-Slots `*`) and stepped from as its neighbour.
    """
    global selected
    before = build_slots()
    was = before[selected % len(before)]
    changed = False
    while slot_queue:
        verb, name = slot_queue.pop(0)
        if verb == "pull":
            ok = slot_pull(name, release)
            if not ok and slot_error and "not installed" in slot_error:
                # A short read is worth exactly one more go: the file is
                # stored on the server and the carousel is already interrupted.
                print("srv: slot %s short; one retry" % name)
                ok = slot_pull(name, release)
            changed = ok or changed
        else:
            changed = slot_drop(name, release) or changed
    if changed:
        after = build_slots()
        if was in after:
            selected = after.index(was)
        else:
            selected %= len(after)  # its file went: the next one takes over
        remember(selected)
    return changed


def fw_fail(why):
    """Record and print why an update did not install: printed for a console
    that may not be attached, kept for the X-Firmware-Error header."""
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
    """Rolling Adler-32, the integrity check for a firmware download: a
    truncated or mangled transfer must never become a code.py that does not
    import. Not a hash; this build has no zlib.adler32 to lean on."""
    a = value & 0xFFFF
    b = (value >> 16) & 0xFFFF
    for byte in data:
        a = (a + byte) % 65521
        b = (b + a) % 65521
    return (b << 16) | a


def fw_install(resp, length, want_adler, etag):
    """Stream a firmware body to FW_TMP, verify length and Adler-32 over
    exactly the bytes written, keep the running file as FW_BAK, swap.
    boot.py restores FW_BAK if the new one cannot get through its FW_TRIES
    boots without fw_mark_healthy()."""
    got = 0
    adler = 1
    with open(FW_TMP, "wb") as out:
        sink = SectorWriter(out)
        for part in resp.iter_content(1024):
            wdt_feed()
            got += len(part)
            if got > length:
                fw_fail("oversold its length")
                return False
            adler = fw_adler32(part, adler)
            sink.write(part)
        sink.close()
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
                wdt_feed()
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
    print("srv: firmware %d bytes installed (etag %s); resetting" % (length, etag))
    return True


def fw_check():
    """One conditional GET for this board's own code.py. A 304 is the normal
    answer; a 200 is installed and the board hard-resets into it. Every
    failure path leaves the panel as it was."""
    global fw_next, fw_error
    fw_next = time.monotonic() + FW_CHECK_S
    if not flash_writable():
        return
    resp = None
    ok = False
    try:
        headers = {"Accept": "text/x-python"}
        if fw_etag:
            headers["If-None-Match"] = fw_etag
        resp = srv_session.get(SERVER_BASE.rstrip("/") + FW_ROOT + "/code.py",
                               headers=headers, timeout=SRV_TIMEOUT_S)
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
    # A hard reset, NOT supervisor.reload(): boot.py holds the rollback, and
    # reload() does not run it. A new code.py that raised on import would sit
    # at the REPL with nvm[3] at 0 and the three-strikes restore never firing.
    stream_close("firmware installed")
    microcontroller.reset()


def fw_mark_healthy():
    """Clear boot.py's rollback counter once this code.py has proved it runs:
    FW_FIRST_CHECK_S of putting frames on the panel. Called from the frame
    report (gif and fx), black_hold's idle and the service tick; one global
    read once the mark is in."""
    global fw_healthy
    if fw_healthy or nvm is None:
        return
    if time.monotonic() < FW_FIRST_CHECK_S:
        return
    fw_healthy = True
    if nvm[NVM_FW_TRIES] != 0:
        nvm[NVM_FW_TRIES] = 0
        print("srv: this firmware is healthy; rollback counter cleared")
    if nvm[NVM_SM_RUN] not in (0, 0xFF):
        nvm[NVM_SM_RUN] = 0  # safemode.py may reset out of the next crash
    safemode_install()


def stream_line(line):
    """One event line from /stream. PING is pure liveness (srv_last_rx was
    already fed); NEW means a bake waits on /current.gif; BYE is the server's
    10-minute cap; CTL <words> is a control-port command relayed by the
    server (same grammar as :5002, resolved by ctl_apply, so the UI can pick
    an on-board effect or a gif from anywhere). Unknown lines are logged and
    ignored (forward compat)."""
    global srv_got_new, srv_got_bye, srv_got_ctl, ctl_target
    if line == b"PING":
        return
    if line.startswith(b"NEW "):
        srv_got_new = True
        print("srv: stream %s" % line.decode())
    elif line == b"BYE":
        srv_got_bye = True
    elif line.startswith(b"CTL "):
        # Clear the previous command's target first, as ctl_poll does: a
        # knob `set` must not re-fire the last slot switch (seen 2026-10-24:
        # every slider move dropped the stream and re-entered the old slot).
        # Unless a switch from this same burst is still waiting to be taken.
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
        # What the carousel offers and where it stands, so the server's UI
        # can show real buttons: "black:0:black server:1:server *fx:7:aurora".
        req += "X-Slots: %s\r\n" % slots_report()
        # Sticky knob overrides (fx/README.md), empty after a reboot: the
        # server's mirror follows this header, not its last relayed click.
        req += "X-Knobs: %s\r\n" % knobs_report()
        # The level it runs at, so the server can send the chosen one back
        # after a reboot reset it to 1.00 (dim_level lives in RAM).
        req += "X-Dim: %.2f\r\n" % dim_level
        # Why this run started and the last uncaught exception (issue #30).
        req += "X-Boot: %s\r\n" % BOOT_REPORT
        # Which code.py is running (absent until the first self-update) and
        # why the last update did not take, if one did not.
        if fw_etag:
            req += "X-Firmware: %s\r\n" % fw_etag
        if fw_error:
            req += "X-Firmware-Error: %s\r\n" % fw_error
        if slot_error:
            # Why the last pull or drop did not take; cleared by the next
            # one that works, so it never outlives the problem.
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
    global srv_next, srv_fails, srv_got_new, srv_got_bye, srv_last_rx, fw_next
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
    if SRV_TLS:
        # Remote server behind Cloudflare: the handwritten /stream socket is
        # plain HTTP and the edge reaps idle held connections, so remote mode
        # is poll-only. srv_fetch is True on both 304 and install — either
        # means the server answered, so ride POLL_REMOTE_S; failures take the
        # same ladder as a down stream.
        if srv_fetch(release, may_install):
            srv_fails = 0
            srv_next = time.monotonic() + POLL_REMOTE_S
        else:
            srv_fails += 1
            backoff = min(STREAM_RETRY_S * (2 ** (srv_fails - 1)),
                          STREAM_RETRY_MAX_S)
            srv_next = time.monotonic() + backoff
            print("srv: remote poll failed (%d); retry in %ds"
                  % (srv_fails, backoff))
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
        if fw_next == 0.0:
            # First successful connect: schedule the self-update check a
            # little later, never at boot. A panel must come up and play
            # before it is allowed to rewrite its own code.
            fw_next = time.monotonic() + FW_FIRST_CHECK_S
    while srv_sock is not None:
        try:
            n = srv_sock.recv_into(srv_rxmv)
        except OSError as err:
            if err.args and err.args[0] == errno.EAGAIN:
                break
            stream_close("read failed: %s" % err)
            srv_next = time.monotonic()  # reconnect on the next tick
            # NEVER return here. This server closes immediately after NEW, so
            # the NEW arrives in the connect burst (see stream_connect) and the
            # very next read raises ENOTCONN. Returning discarded the pending
            # bake, stream_connect cleared the flag, and the server re-announced
            # the same etag forever - one full TCP connect per frame, which
            # reads as a frozen panel (measured 2026-09-02: no /server.gif, no
            # /server.etag, no gif report in 30 s). Fall through to srv_got_new.
            break
        except Exception as err:  # networking must never stop local playback
            stream_close("read failed: %s" % err)
            srv_next = time.monotonic()
            break
        if not n:
            stream_close("peer closed")
            srv_next = time.monotonic()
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
    elif slot_queue:
        # A pull or a drop. Drained here because the caller can hand back the
        # open gif; then reconnect so the next X-Slots reports the new set,
        # which is the server's only evidence the command landed. The M4
        # reloads afterwards because downloads fragment its 192 KB heap; the
        # S3 has 2 MB of PSRAM, so it carries on in place.
        changed = False
        if may_install:
            changed = slot_drain(release)
        else:
            # Host-owned flash: refuse the batch outright rather than hold
            # it, so the error reaches the server on the reconnect below.
            for verb, name in slot_queue:
                slot_fail("slot %s %s refused: flash is host-owned (USB)"
                          % (verb, name))
            slot_queue.clear()
        stream_close("slots changed" if changed else "slot command")
        srv_next = time.monotonic()
    elif srv_got_ctl:
        # The carousel is about to move (the caller consumes the flag); drop
        # the stream so the reconnect re-sends X-Slots with the new '*'.
        stream_close("control command")
        srv_next = time.monotonic()
    elif time.monotonic() - srv_last_rx > STREAM_SILENCE_S:
        stream_close("silent %ds" % STREAM_SILENCE_S)
        srv_next = time.monotonic()
    if reset_mode is not None:
        # Close first so the server sees a clean disconnect and can time the
        # reconnect, its only evidence the board came back. `reload` re-runs
        # code.py; `reboot` is a hard reset that re-runs boot.py (and its
        # rollback). Neither returns.
        stream_close("%s requested" % reset_mode)
        print("srv: %s now" % reset_mode)
        if reset_mode == "reload":
            supervisor.reload()
        else:
            microcontroller.reset()
    fw_mark_healthy()
    # Last, and only with the stream settled: an install resets the board, so
    # nothing after it would run.
    if fw_next and time.monotonic() >= fw_next and srv_sock is not None \
            and may_install:
        fw_check()


def srv_due():
    """True when a service tick is owed. Checked once per gif frame; cheap."""
    return srv_state >= 0 and srv_url is not None and time.monotonic() >= srv_next


def srv_ctl_take():
    """Consume a stream-relayed control command. True once per CTL line that
    chose a slot; ctl_target then holds the slot, exactly as after ctl_poll."""
    global srv_got_ctl
    if not srv_got_ctl or ctl_target is None:
        srv_got_ctl = False
        return False
    srv_got_ctl = False
    return True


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
fw_load_etag()
print("srv: firmware %s, etag %s, boot tries %s"
      % (FW_ROOT + "/code.py", fw_etag,
         nvm[NVM_FW_TRIES] if nvm is not None else "n/a"))


# ------------------------------------------------------------- tcp transport
#
# The fast path for live frames, and the reason this board can stream at all:
# see the header note and the link-budget section in docs/matrixportal-s3.md. Framing is
# identical to USB, so only the byte source below differs.
#
# Socket semantics are not guessed; boards/matrixportal-s3/probe_socket.py measured them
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


# Control port: remote carousel switching over the LAN, one text line per
# connection, e.g. `echo "fx ripples" | nc <board> 5002`. Polled once per
# frame like the frame port; a connected client costs at most CTL_TIMEOUT_S
# inside one frame. No flash is written (the selection goes to nvm as a
# button press would), and no server is involved - the led-visualsgen push
# stream can call ctl_apply() with the same words later.
ctl_state = 0  # 0 = unbound, 1 = listening, -1 = off for this session
ctl_listener = None
ctl_target = None  # slot index chosen by the last accepted command
ctl_buf = bytearray(192)  # one command line; text knob values ride in it


def ctl_listen():
    """Bind the control port. Same one-shot contract as tcp_listen."""
    global ctl_state, ctl_listener
    if ctl_state:
        return ctl_state == 1
    if CTL_PORT <= 0 or not wifi_up():
        ctl_state = -1
        return False
    try:
        import socketpool
        import wifi

        pool = socketpool.SocketPool(wifi.radio)
        lsn = pool.socket(pool.AF_INET, pool.SOCK_STREAM)
        lsn.setsockopt(pool.SOL_SOCKET, pool.SO_REUSEADDR, 1)
        lsn.bind(("0.0.0.0", CTL_PORT))
        lsn.listen(1)
        lsn.settimeout(0)
        ctl_listener = lsn
        ctl_state = 1
        print("ctl: tcp %s:%d" % (wifi.radio.ipv4_address, CTL_PORT))
    except Exception as err:  # noqa: BLE001 - never stop local playback
        ctl_state = -1
        print("ctl: unavailable (%s)" % err)
        return False
    return True


def slot_name(path):
    """Short name a command can address: black, server, or the file stem."""
    if path is None:
        return "black"
    if path == SERVER_GIF:
        return "server"
    name = path[path.rfind("/") + 1:]
    return name[:name.rfind(".")] if "." in name else name


def slot_kind(path):
    """black | server | fx | gif — the word a control command uses for it."""
    if path is None:
        return "black"
    if path == SERVER_GIF:
        return "server"
    return "fx" if is_fx(path) else "gif"


# Knob overrides, sticky until reboot: {fx name: {KEY: value}}. Re-applied
# every time the effect's slot opens (the module is reloaded fresh), changed
# live by `set` while it runs, reported to the server as X-Knobs on every
# stream connect so its UI mirrors this board rather than the last click.
# Schema and scopes: fx/README.md "Knobs". fx_live is the running effect's
# record (see open_fx) or None. fx_fire holds `fire` events for an effect
# that is not running yet, {name: [(KEY, VALUE)]}, fired once when it opens:
# a scene step sends the event right behind the `fx NAME` that starts it.
fx_knobs = {}
fx_live = None
fx_fire = {}
FIRE_QUEUE = 4  # per effect; older queued events give way


def knob_kind(mod, key):
    """`num`, `str`, `enum` or `event`, read off the KNOBS row's shape:
    (min, max, step, scope, help) is a number, (max, "str", help) text,
    (options, "enum"|"event", help) a choice or a one-shot event. KeyError /
    AttributeError = no such knob."""
    row = mod.KNOBS[key]
    return row[1] if len(row) == 3 else "num"


def knob_coerce(mod, key, raw):
    """Clamp into the KNOBS range and cast to the default's type. Snapping
    to the step is the server's job (ledwall.fxsim.knob_coerce): doing it
    here in float32 turned `set SPEED 3` into 3.000001. Text and choices
    pass through checked, never altered. KeyError / AttributeError = no such
    knob; ValueError = a value the row refuses."""
    row = mod.KNOBS[key]
    if len(row) == 3:
        raw = str(raw)
        if row[1] == "str":
            if len(raw) > row[0]:
                raise ValueError("longer than %d" % row[0])
            return raw
        if raw not in row[0]:
            raise ValueError("not one of %s" % " ".join(row[0]))
        return raw
    lo, hi = row[:2]
    v = min(hi, max(lo, float(raw)))
    if isinstance(getattr(mod, key), int):
        return int(round(v))
    return v


def knob_apply(fx, key, value):
    """Set a global on the running effect and do what its scope costs.
    Text and choices are read every frame: frame scope, nothing to redo."""
    mod = fx[4]
    if key not in fx[7]:
        fx[7][key] = getattr(mod, key)  # the default, for unset
    setattr(mod, key, value)
    row = mod.KNOBS[key]
    scope = row[3] if len(row) == 5 else "frame"
    if scope == "palette":
        mod.palette(fx[5])  # the live Palette: next refresh shows it
        dim_palette(fx[5])
    elif scope == "start":
        fx[2] = None
        gc.collect()
        fx[2] = mod.start(fx[6])


def fx_names():
    return [slot_name(p) for p in build_slots() if is_fx(p)]


def knob_set(name, key, raw):
    if name not in fx_names():
        return "err no such fx: %s" % name
    if fx_live is not None and fx_live[0] == name:
        mod = fx_live[4]
        try:
            if knob_kind(mod, key) == "event":
                return "err %s %s is an event; use fire" % (name, key)
            value = knob_coerce(mod, key, raw)
        except (KeyError, AttributeError):
            return "err %s has no knob %s" % (name, key)
        except ValueError as err:
            return "err %s %s=%s refused: %s" % (name, key, raw[:24], err)
        if value == getattr(mod, key):
            # Nothing to redo: a scene step re-sends every knob it carries,
            # and a start-scope knob would rebuild the state for the same
            # value (blink_eye: ~15 s with the panel frozen, 2026-10-31).
            fx_knobs.setdefault(name, {})[key] = value
            return "ok set %s %s %s (unchanged)" % (name, key, value)
        try:
            knob_apply(fx_live, key, value)
        except Exception as err:  # palette()/start() with this value: stays unset
            return "err %s %s=%s failed: %r" % (name, key, value, err)
        fx_knobs.setdefault(name, {})[key] = value
        return "ok set %s %s %s" % (name, key, value)
    # Not running: no module to validate against without importing it.
    # Keep the text; open_fx coerces it (and drops it with a console line
    # if the effect has no such knob).
    fx_knobs.setdefault(name, {})[key] = raw
    return "ok set %s %s %s (applies when it runs)" % (name, key, raw)


def knob_fire(name, key, raw):
    """`fire NAME KEY VALUE`: one event, delivered as state.event(KEY, VALUE)
    every time, the same value included. Never sticky, never reported."""
    if name not in fx_names():
        return "err no such fx: %s" % name
    if fx_live is None or fx_live[0] != name:
        q = fx_fire.setdefault(name, [])
        q.append((key, raw))
        if len(q) > FIRE_QUEUE:
            q.pop(0)
        return "ok fire %s %s %s (when it runs)" % (name, key, raw)
    return fire_now(fx_live, key, raw)


def fire_now(fx, key, raw):
    mod = fx[4]
    try:
        if knob_kind(mod, key) != "event":
            return "err %s %s is not an event" % (fx[0], key)
        value = knob_coerce(mod, key, raw)
    except (KeyError, AttributeError):
        return "err %s has no event %s" % (fx[0], key)
    except ValueError as err:
        return "err %s %s=%s refused: %s" % (fx[0], key, raw[:24], err)
    try:
        fx[2].event(key, value)
    except Exception as err:  # the effect keeps running; the event is lost
        return "err %s %s %s failed: %r" % (fx[0], key, value, err)
    return "ok fire %s %s %s" % (fx[0], key, value)


def knob_unset(name, key):
    ov = fx_knobs.get(name)
    if ov is None:
        return "ok %s at defaults" % name
    keys = [key] if key else list(ov)
    for k in keys:
        ov.pop(k, None)
        if fx_live is not None and fx_live[0] == name and k in fx_live[7]:
            try:
                knob_apply(fx_live, k, fx_live[7].pop(k))
            except Exception as err:
                return "err %s unset %s failed: %r" % (name, k, err)
    if not ov:
        del fx_knobs[name]
    return "ok unset %s %s" % (name, key or "all")


def knobs_line():
    """The running effect's knobs as KEY=VALUE words, or `none`. Events have
    no value to show."""
    if fx_live is None:
        return "none running"
    mod = fx_live[4]
    keys = [k for k in getattr(mod, "KNOBS", {}) if knob_kind(mod, k) != "event"]
    if not keys:
        return "%s has no knobs" % fx_live[0]
    return "%s %s" % (fx_live[0], " ".join("%s=%s" % (k, knob_word(getattr(mod, k))) for k in keys))


def knob_word(v):
    """A value as one header word: text knobs may hold spaces, so `%` and
    space are percent-encoded (the server unquotes; numbers pass as is)."""
    return str(v).replace("%", "%25").replace(" ", "%20")


def knobs_report():
    """Every sticky override as `fx.KEY=value` words: the X-Knobs header."""
    return " ".join("%s.%s=%s" % (n, k, knob_word(v))
                    for n in fx_knobs for k, v in fx_knobs[n].items())


def slots_report():
    """The carousel as one header line: `*kind:index:name` per slot, `*`
    marking the current one. The server's UI builds its buttons from this
    and sends back `fx NAME` / `gif NAME` / `black` / `server`."""
    return " ".join("%s%s:%d:%s" % ("*" if i == selected else "",
                                    slot_kind(p), i, slot_name(p))
                    for i, p in enumerate(build_slots()))


# Brightness, 0.05..1 (`dim LEVEL`; 0.27.0). The panel has no dimmer of its
# own: RGBMatrix.brightness is on/off, 0 or anything else. So the scaling is
# done to what the board draws, once per source of colour:
#   - gifs: gifio decodes each frame into its own RGB565 bitmap, and patches
#     only what changed since the last frame, so that bitmap cannot be scaled
#     in place (the scale would compound). The panel shows a second bitmap
#     instead, and every frame is blended into it in C:
#     alphablend(dest, frame, black, RGB565_SWAPPED, 1.0, 1 - level). With
#     factor1 = 1 CircuitPython's src-over arithmetic reduces to
#     frame * level, exactly; measured on this board 2026-11-06: ~6.5 ms per
#     64x64 frame, linear (white at 0.5 = 0x7BEF). The shortcut of skipping
#     source2 is wrong for the swapped colorspace (10.x does not swap back),
#     hence the black bitmap. ulab did the same scale in 40-130 ms.
#   - effects: colour comes from a 256-entry Palette filled by the module's
#     palette(); scaling those entries costs nothing per frame. Every
#     effect writes its palette only there, so a refill + rescale on open,
#     on a palette-scope knob and on `dim` covers it.
#   - frames the server streams are scaled by the server; black is black.
# Kept in RAM: after a reboot the board runs at 1.0 and says so (X-Dim) on
# its next connect, and the server sends the chosen level straight back.
DIM_MIN = 0.05
dim_level = 1.0
dim_bufs = None  # (dest, black) at the open gif's size, made on first need
gif_live = None  # (gif, group) while a gif is on the panel, for `dim` mid-play


def dim_palette(pal):
    """Scale a freshly filled effect palette by dim_level (RGB888 entries)."""
    if dim_level >= 1.0:
        return
    k = int(dim_level * 256)
    for i in range(len(pal)):
        c = pal[i]
        pal[i] = ((((c >> 16) & 255) * k >> 8) << 16) \
            | ((((c >> 8) & 255) * k >> 8) << 8) | ((c & 255) * k >> 8)


def dim_blend(gif):
    """The gif's current frame, scaled, into the bitmap the panel shows."""
    bitmaptools.alphablend(dim_bufs[0], gif.bitmap, dim_bufs[1],
                           displayio.Colorspace.RGB565_SWAPPED, 1.0, 1.0 - dim_level)


def gif_tile(gif):
    """What the panel shows for a gif: its own bitmap at full brightness,
    otherwise the scaled copy run_gif blends every frame into."""
    global dim_bufs
    bmp = gif.bitmap
    if dim_level < 1.0:
        w, h = gif.width, gif.height
        if dim_bufs is None or dim_bufs[0].width != w or dim_bufs[0].height != h:
            dim_bufs = None
            gc.collect()
            try:
                dim_bufs = (displayio.Bitmap(w, h, 65536), displayio.Bitmap(w, h, 65536))
            except MemoryError:
                # A bright gif beats no gif: say so and play it undimmed.
                print("dim: no room for %dx%d buffers; this gif plays at full" % (w, h))
        if dim_bufs is not None:
            dim_blend(gif)
            bmp = dim_bufs[0]
    return displayio.TileGrid(
        bmp,
        pixel_shader=displayio.ColorConverter(
            input_colorspace=displayio.Colorspace.RGB565_SWAPPED
        ),
    )


def dim_set(raw):
    """`dim LEVEL`: clamp, keep, and apply to whatever is on the panel now.
    ValueError = not a number."""
    global dim_level
    level = round(min(1.0, max(DIM_MIN, float(raw))) * 100) / 100
    if level == dim_level:
        return
    dim_level = level
    if gif_live is not None:
        gif_live[1][0] = gif_tile(gif_live[0])
    if fx_live is not None:
        fx_live[4].palette(fx_live[5])
        dim_palette(fx_live[5])


def ctl_apply(line):
    """Resolve one command against the current slots. Returns the reply
    text; sets ctl_target when the carousel should move."""
    global ctl_target, reset_mode, fw_next
    words = line.strip().split()
    if not words:
        return "err empty"
    slots = build_slots()
    cmd = words[0].lower()
    if cmd == "list":
        return "ok " + " ".join(
            "%s%d:%s" % ("*" if i == selected else "", i, slot_name(p))
            for i, p in enumerate(slots))
    if cmd == "status":
        return "ok slot %d %s | %s | stream %s" % (selected, slot_name(slots[selected % len(slots)]),
                                                    status_line().strip(), stream_report)
    if cmd in ("set", "fire"):
        # The value is the rest of the line: a text knob may hold spaces.
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            return "err %s wants FX KEY VALUE" % cmd
        return (knob_set if cmd == "set" else knob_fire)(
            parts[1], parts[2], parts[3] if len(parts) == 4 else "")
    if cmd == "unset":
        if len(words) not in (2, 3):
            return "err unset wants FX [KEY]"
        return knob_unset(words[1], words[2] if len(words) == 3 else None)
    if cmd == "knobs":
        return "ok " + knobs_line()
    if cmd == "dim":
        # Applied here and now: no slot moves, so no reconnect follows, and
        # the server mirrors the level on the strength of having sent it.
        if len(words) > 2:
            return "err dim wants LEVEL (0.05..1)"
        if len(words) == 2:
            try:
                dim_set(words[1])
            except ValueError:
                return "err dim wants LEVEL (0.05..1)"
        return "ok dim %.2f" % dim_level
    if cmd in ("reload", "reboot"):
        # Queued, as pull is: this runs inside the stream read loop, and
        # resetting here would drop the socket mid-line. stream_service closes
        # the stream first, so the server sees a clean disconnect.
        reset_mode = cmd
        return "ok %s queued" % cmd
    if cmd == "update":
        # Pull the hourly self-update check forward: a 304 when the image has
        # not changed, which is the normal answer.
        fw_next = time.monotonic()
        return "ok firmware check queued"
    if cmd in ("pull", "drop"):
        if len(words) != 2:
            return "err %s wants a slot name" % cmd
        name = words[1]
        if not slot_name_ok(name):
            return "err %s is not a slot name" % name[:24]
        # Queued, not done here: both touch the flash, and the carousel may
        # have the very file open through gifio. stream_service drains the
        # queue where it can hand the file back first, exactly as a NEW bake
        # does. The carousel is left alone: installing is not showing.
        if (cmd, name) not in slot_queue:
            slot_queue.append((cmd, name))
        return "ok %s %s queued" % (cmd, name)
    if cmd == "next":
        ctl_target = (selected + 1) % len(slots)
    elif cmd == "prev":
        ctl_target = (selected - 1) % len(slots)
    elif cmd == "slot" and len(words) == 2:
        try:
            n = int(words[1])
        except ValueError:
            return "err slot wants a number"
        if not 0 <= n < len(slots):
            return "err slot out of range 0..%d" % (len(slots) - 1)
        ctl_target = n
    elif cmd in ("fx", "gif", "black", "server"):
        want = cmd if cmd in ("black", "server") else (words[1] if len(words) == 2 else None)
        if want is None:
            return "err %s wants a name" % cmd
        for i, p in enumerate(slots):
            if slot_name(p) == want and (cmd != "fx" or is_fx(p)) \
                    and (cmd != "gif" or (p is not None and p != SERVER_GIF and not is_fx(p))):
                ctl_target = i
                break
        else:
            return "err no such %s: %s" % (cmd, want)
    else:
        return ("err unknown; try list|status|next|prev|slot N|fx NAME|gif NAME|"
                "black|server|set FX KEY VALUE|fire FX KEY VALUE|unset FX [KEY]|"
                "knobs|dim [LEVEL]|pull NAME|drop NAME|reload|reboot|update")
    return "ok %d %s" % (ctl_target, slot_name(slots[ctl_target]))


def ctl_poll():
    """Serve one waiting control client. True when the carousel must move.
    Polled once per frame; never blocks when nobody is connected."""
    global ctl_target
    if ctl_state != 1:
        return False
    try:
        conn, addr = ctl_listener.accept()
    except OSError:
        return False  # EAGAIN: the common case
    ctl_target = None
    try:
        conn.settimeout(CTL_TIMEOUT_S)
        n = conn.recv_into(ctl_buf)
        line = str(ctl_buf[:n], "utf-8") if n else ""
        reply = ctl_apply(line)
        conn.send(bytes(reply + "\n", "utf-8"))
        print("ctl: %s -> %s -> %s" % (addr[0] if addr else "?", line.strip(), reply))
    except Exception as err:  # noqa: BLE001 - a bad client changes nothing
        print("ctl: client failed (%r)" % err)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return ctl_target is not None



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
    # Status banner first, while the socket can still block briefly: this is
    # the only console the board has on a foreign network (see status_line).
    try:
        conn.settimeout(1)
        conn.send(bytes(status_line(), "utf-8"))
    except Exception:  # noqa: BLE001 - a client that will not take it
        pass          #   changes nothing about serving frames
    conn.settimeout(0)  # frame reads are non-blocking; restore before use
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


stream_report = "none yet"  # last rx line; `status` on :5002 carries it, so the
#   intake rate can be read without a console (which itself halves it)


def stream_until_idle():
    """Live mode: blit frames until the stream goes silent."""
    label = "tcp" if stream_src else "usb"
    print("stream: live (%s)" % label)
    frames = 0
    t0 = time.monotonic()
    t_hdr = t_body = t_blit = 0.0  # where a frame's time goes; `status` reports it
    while True:
        a = time.monotonic()
        if not read_exact(hmv):
            print("stream: idle, back to gif")
            break
        b = time.monotonic()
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
        c = time.monotonic()
        fb[:] = rxbuf
        matrix.refresh()
        d = time.monotonic()
        t_hdr += b - a
        t_body += c - b
        t_blit += d - c
        wdt_feed()
        frames += 1
        now = time.monotonic()
        if now - t0 >= 5:
            global stream_report
            stream_report = ("rx %.1f fps (%s) hdr %.0f body %.0f blit %.0f ms/frame"
                             % (frames / (now - t0), label, 1000 * t_hdr / frames,
                                1000 * t_body / frames, 1000 * t_blit / frames))
            print(stream_report)
            frames = 0
            t_hdr = t_body = t_blit = 0.0
            t0 = now
            fw_mark_healthy()  # streamed frames on the panel count too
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
    global gif_live
    fps_reset()
    try:
        gif = gifio.OnDiskGif(path)
    except (OSError, ValueError) as err:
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
    is due, 3 = a control-port command chose a slot (ctl_target). The caller
    services at ITS stack depth, not ours: the
    esp32spi chain is ~11 Python frames deep and one extra caller frame
    exhausts CircuitPython's fixed pystack (measured: `RuntimeError: pystack
    exhausted` inside _wait_spi_char).
    """
    next_t = time.monotonic()
    while True:
        if ser is not None and ser.in_waiting:
            return 0
        if tcp_ready():
            return 0
        step = button_step()
        if step:
            return step
        if ctl_poll():
            return 3
        if srv_due():
            return 2
        work_t = time.monotonic()
        delay = gif.next_frame()
        if dim_level < 1.0 and dim_bufs is not None:
            dim_blend(gif)
        display.refresh(minimum_frames_per_second=0)
        now = time.monotonic()
        frame_account("gif", work_t, now, delay)
        next_t += delay
        d = next_t - now
        if d > 0:
            time.sleep(d)
        else:
            next_t = time.monotonic()  # decode slower than gif delay


def fps_reset():
    """New slot, new cadence: no gap to charge yet."""
    global fps_t, fps_shown, fps_worst, fps_late, fps_prev_t
    fps_t = time.monotonic()
    fps_shown = 0
    fps_worst = fps_late = 0.0
    fps_prev_t = 0.0


def frame_account(label, work_t, now, delay):
    """Per-frame cadence bookkeeping and the 5 s report line.

    work = decode/compute+blit of this frame (a slow one: flash read, gc,
    a heavy ulab step). The gap metric asks how late this blit was against
    the delay the previous frame requested; it spans run_* re-entries, so
    stream probes, reconnects and fetches land here - the freeze metric.
    """
    global fps_t, fps_shown, fps_worst, fps_late, fps_prev_t, fps_prev_delay
    wdt_feed()  # every gif and fx frame comes through here
    work = now - work_t
    if work > fps_worst:
        fps_worst = work
    if fps_prev_t:
        over = (now - fps_prev_t) - fps_prev_delay
        if over > fps_late:
            fps_late = over
    fps_prev_t = now
    fps_prev_delay = delay
    fps_shown += 1
    if now - fps_t >= 5.0:
        print("%s: %.1f fps, worst frame %d ms, worst gap +%d ms, %d B free"
              % (label, fps_shown / (now - fps_t), fps_worst * 1000,
                 fps_late * 1000, gc.mem_free()))
        fps_shown = 0
        fps_worst = fps_late = 0.0
        fps_t = now
        # Playing frames is the proof boot.py's rollback counter wants; this
        # report runs for gifs and effects alike, server or no server.
        fw_mark_healthy()


# On-board effects. An fx slot is a module in /fx (see fx/gray_scott.py for
# the contract): it owns a SIZE x SIZE uint8 index bitmap that displayio
# colourises through a 256-entry Palette and scales to the panel in C. The
# module stays imported across stream-service re-entries, like a gif keeps
# its decode position, and is unloaded (sys.modules + gc) when the slot ends
# so the next effect starts with the whole heap.
sys.path.append(FX_DIR)


def open_fx(path):
    """Import the effect and put its bitmap on the panel. Returns the fx
    record (see fx_live), or None when it will not start (bad SIZE, import
    error, out of memory): the carousel then skips it like an undecodable gif."""
    global fx_live
    fps_reset()
    name = path[len(FX_DIR) + 1:-3]
    try:
        mod = __import__(name)
        size = mod.SIZE
        scale = WIDTH // size
        if size * scale != WIDTH or size * scale != HEIGHT:
            raise ValueError("SIZE %d does not tile %dx%d" % (size, WIDTH, HEIGHT))
        defaults = {}  # of every knob overridden this run, for `unset`
        ov = fx_knobs.get(name)
        if ov:
            # Sticky overrides, in the module before palette()/start() so
            # every scope is built in; a `set` from before this run may
            # still be raw text, so coerce (and drop what the module rejects).
            for key in list(ov):
                try:
                    if knob_kind(mod, key) == "event":
                        raise ValueError("an event; fire it")
                    ov[key] = knob_coerce(mod, key, ov[key])
                    defaults[key] = getattr(mod, key)
                    setattr(mod, key, ov[key])
                except (KeyError, AttributeError, ValueError) as err:
                    print("fx: %s knob %s=%s dropped (%r)" % (name, key, ov[key], err))
                    del ov[key]
            print("fx: %s knobs %s" % (name, " ".join("%s=%s" % kv for kv in ov.items())))
        pal = displayio.Palette(256)
        mod.palette(pal)
        dim_palette(pal)
        bmp = displayio.Bitmap(size, size, 256)
        state = mod.start(size)
    except Exception as err:
        print("fx: cannot start %s (%r)" % (path, err))
        sys.modules.pop(name, None)
        gc.collect()
        return None
    group = displayio.Group(scale=scale)
    group.append(displayio.TileGrid(bmp, pixel_shader=pal))
    display.root_group = group
    delay = 1.0 / mod.FPS if mod.FPS else 0.0
    print("fx: running %s (%dx%d x%d, %s fps target, %d B free)"
          % (name, size, size, scale, mod.FPS or "max", gc.mem_free()))

    # A list, not a tuple: a start-scope knob replaces [2] while it runs.
    # [7] holds the defaults of knobs `set` has touched, for `unset`.
    fx_live = [name, bmp, state, delay, mod, pal, size, defaults]
    for key, raw in fx_fire.pop(name, ()):
        print("fx: queued %s" % fire_now(fx_live, key, raw))
    return fx_live


def close_fx(fx):
    """Detach the bitmap and unload the module so its heap comes back."""
    global fx_live
    fx_live = None
    display.root_group = displayio.Group()
    sys.modules.pop(fx[0], None)
    gc.collect()


def run_fx(fx):
    """Compute and blit frames until something interrupts.

    Same return codes as run_gif (0 stream, -1/+1 button, 2 service due),
    plus None when the effect raised mid-run: the caller then drops the slot
    the way it drops a gif that fails to open.
    """
    name, bmp, delay = fx[0], fx[1], fx[3]
    next_t = time.monotonic()
    while True:
        if ser is not None and ser.in_waiting:
            return 0
        if tcp_ready():
            return 0
        step = button_step()
        if step:
            return step
        if ctl_poll():
            return 3
        if srv_due():
            return 2
        work_t = time.monotonic()
        try:
            bitmaptools.arrayblit(bmp, fx[2].frame())  # fx[2]: a start-scope knob rebuilds it
        except Exception as err:
            print("fx: %s failed mid-run (%r)" % (name, err))
            return None
        display.refresh(minimum_frames_per_second=0)
        now = time.monotonic()
        frame_account(name, work_t, now, delay)
        next_t += delay
        d = next_t - now
        if d < FX_YIELD_S:
            # The step is at or over budget. Still sleep a sliver: ulab
            # runs with the VM's background tasks starved, and those are
            # the web workflow - this board's only console. Observed
            # 2026-10-23: a flat-out effect left connects at ~30 s and
            # Ctrl-C/Ctrl-D unanswered until the next auto-reload.
            d = FX_YIELD_S
            next_t = now + d
        time.sleep(d)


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
        if ctl_poll():
            return 3
        if srv_due():
            # Nothing is open here, so service in place: only a fresh bake
            # (which sets srv_jump) is worth leaving the black slot for, and
            # staying put keeps this from reprinting its banner every tick.
            stream_service()
            if srv_jump:
                return 2
            if srv_ctl_take():
                return 3
            continue
        fw_mark_healthy()
        wdt_feed()
        time.sleep(0.05)


def build_slots():
    """The button carousel: black, the cached server gif, /gifs, then /fx."""
    slots = [None]  # None = the black slot
    if srv_gif_present():
        slots.append(SERVER_GIF)
    slots.extend(scan_playlist())
    slots.extend(scan_fx())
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
            n_fx = len(scan_fx())
            print("gif: carousel = black, %s%d local, %d fx"
                  % ("server, " if SERVER_GIF in slots else "",
                     len(slots) - n_fx - (2 if SERVER_GIF in slots else 1), n_fx))
        selected %= len(slots)
        path = slots[selected]
        if path is None:
            step = black_hold()
        elif is_fx(path):
            # Nothing of ours is open on flash, so a NEW can install without
            # a release hook; srv_jump is the only reason to leave early.
            fx = open_fx(path)
            if fx is None:
                step = None
            else:
                while True:
                    step = run_fx(fx)
                    if step == 2:
                        stream_service()
                        if srv_jump:
                            break
                        if not srv_ctl_take():
                            continue
                        step = 3
                    if step == 3 and ctl_target == selected:
                        # Asked for what is already playing (every scene
                        # step sends `fx NAME`): keep the state rather than
                        # pay open_fx again. The stream still reconnects, so
                        # the server sees its fresh X-Slots and calls it landed.
                        print("fx: %s already playing" % fx[0])
                        continue
                    break
                close_fx(fx)
                if step == 0:
                    print("fx: stream data arrived")
                elif step == 2:
                    print("fx: new server gif")
                elif step == 3:
                    print("fx: remote switch")
                elif step is not None:
                    print("fx: button switch")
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
                    if step == 2:
                        stream_service(release_slot)
                        if open_gif_released:
                            print("gif: released for a flash write")
                            break
                        if not srv_ctl_take():
                            continue
                        step = 3
                    if step == 3 and ctl_target == selected:
                        print("gif: %s already playing" % slot_name(path))
                        continue
                    break
                if open_gif_obj is not None:
                    close_gif(open_gif_obj)
                    open_gif_obj = None
                if step != 2:
                    print("gif: %s" % ("stream data arrived" if step == 0
                                       else "remote switch" if step == 3
                                       else "button switch"))
        if step == 0:
            return
        if step == 2:
            # A NEW installed something: rebuild the slots and let srv_jump
            # pull the selection over.
            failed = 0
            continue
        if step == 3:
            # A control command picked a slot; nothing was installed.
            selected = ctl_target
            remember(selected)
            failed = 0
            continue
        if step is None:  # a failed open, or an effect that raised mid-run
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
# An exception that escapes from here used to stop code.py for good: the
# display and sockets were released, the panel went blank, and the board sat
# there until someone reset it (2026-11-10, 50 min). Now it is recorded for
# the next boot's X-Boot and the board resets itself, but only once this run
# has been marked healthy (fw_healthy). A build that dies at every start is
# not reset here; the armed watchdog resets it WDT_S later (0.33.0), so it
# retries once a minute and boot.py's rollback counts those boots instead of
# waiting for someone to press reset. KeyboardInterrupt, SystemExit and reloads are BaseException and
# pass straight through.
try:
    while not supervisor.runtime.usb_connected \
            and time.monotonic() < USB_SETTLE_S:
        time.sleep(0.05)
    stream_service()
    _boot_drain = time.monotonic() + 0.6
    while srv_sock is not None and not srv_jump and time.monotonic() < _boot_drain:
        time.sleep(0.05)
        stream_service()

    # The frame port needs the radio, so bind it after the boot association
    # above: server mode may already have paid the ~11 s connect, and if it
    # did not, this is still the one place where a dark panel reads as
    # booting rather than as a freeze.
    tcp_listen()
    ctl_listen()

    while True:
        gif_mode()  # returns when USB or TCP frame bytes arrive; with neither
        #             transport available (no CDC port, no wifi) it never returns
        stream_until_idle()
except Exception as crash:  # noqa: BLE001 - recorded, then reset or re-raised
    print("crash: %r" % (crash,))
    crash_record(crash)
    if fw_healthy:
        print("crash: recorded; resetting")
        time.sleep(0.5)
        microcontroller.reset()
    raise
