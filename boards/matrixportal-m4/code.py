# MatrixPortal M4: USB-serial frame receiver for 64x32 HUB75 matrix.
#
# Protocol (host -> usb_cdc.data), 8-byte header + payload:
#   A5 5A C3 3C <len_lo> <len_hi> <~len_lo> <~len_hi> <payload>
# The length complement makes headers self-validating: payload bytes that
# happen to contain the magic cannot masquerade as a frame boundary.
# Payload: 4096 bytes = 64x32 RGB565 little-endian, row-major, top-left first.
#
# Fast path: memoryview(RGBMatrix) is the writable RGB565 framebuffer
# (typecode 'H'); full-frame slice assignment is a C-level copy, and
# matrix.refresh() swaps Protomatter's double buffer atomically (no tearing).
# Resync after stream interruption scans with bytes.find() (C speed) and
# costs at most one frame.

import array
import time

import board
import displayio
import rgbmatrix
import usb_cdc

WIDTH = 64
HEIGHT = 32
FRAME_BYTES = WIDTH * HEIGHT * 2  # RGB565
MAGIC = b"\xa5\x5a\xc3\x3c"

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
fb = memoryview(matrix)  # RGB565 framebuffer, WIDTH*HEIGHT uint16

frame = array.array("H", (0 for _ in range(WIDTH * HEIGHT)))

# Startup splash: dim blue->red diagonal gradient = "receiver alive, no data yet".
for y in range(HEIGHT):
    base = y * WIDTH
    for x in range(WIDTH):
        frame[base + x] = ((x >> 2) << 11) | (y >> 1)
fb[:] = frame
matrix.refresh()

ser = usb_cdc.data
if ser is None:
    # boot.py did not run (or data channel disabled): nothing to receive.
    print("usb_cdc.data is None -- press RESET so boot.py enables it")
    while True:
        time.sleep(1)

ser.timeout = None  # blocking reads: readinto() completes the whole buffer

header = bytearray(8)
chunk = bytearray(1024)
chunk_mv = memoryview(chunk)


def parse_len(h):
    """Validated payload length from an 8-byte header, or -1."""
    if h[0] != 0xA5 or h[1] != 0x5A or h[2] != 0xC3 or h[3] != 0x3C:
        return -1
    length = h[4] | (h[5] << 8)
    if (length ^ 0xFFFF) != (h[6] | (h[7] << 8)):
        return -1
    return length


def discard(n):
    """Consume and drop n bytes."""
    while n > 0:
        m = n if n < 1024 else 1024
        ser.readinto(chunk_mv[:m])
        n -= m


def resync():
    """Scan for a valid header, skip that frame, return at a frame boundary."""
    buf = b""
    while True:
        i = buf.find(MAGIC)
        if i >= 0 and len(buf) >= i + 8:
            length = parse_len(memoryview(buf)[i:i + 8])
            if length < 0:
                buf = buf[i + 1:]
                continue
            have = len(buf) - i - 8
            if have >= length:
                buf = buf[i + 8 + length:]  # whole frame already buffered; skip it
                continue
            discard(length - have)
            return
        if len(buf) > 8192:
            buf = buf[-3:]  # keep a possible partial magic
        ser.readinto(chunk)
        buf += bytes(chunk)


print("matrix-stream ready: %dx%d, %d bytes/frame" % (WIDTH, HEIGHT, FRAME_BYTES))

frames = 0
t0 = time.monotonic()

while True:
    ser.readinto(header)
    length = parse_len(header)
    if length < 0:
        resync()
        continue
    if length != FRAME_BYTES:
        discard(length)  # valid header, size we don't support
        continue

    ser.readinto(frame)
    fb[:] = frame
    matrix.refresh()

    frames += 1
    now = time.monotonic()
    if now - t0 >= 5:
        print("rx %.1f fps" % (frames / (now - t0)))
        frames = 0
        t0 = now
