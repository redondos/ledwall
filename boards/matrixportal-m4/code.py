# MatrixPortal M4: USB-serial frame receiver for 64x32 HUB75 matrix.
#
# Protocol (host -> usb_cdc.data): 0xA5 0x5A <len_lo> <len_hi> <payload>
# Payload: 4096 bytes = 64x32 RGB565 little-endian, row-major, top-left first.
#
# Fast path: memoryview(RGBMatrix) is the writable RGB565 framebuffer
# (typecode 'H'); full-frame slice assignment is a C-level copy, and
# matrix.refresh() swaps Protomatter's double buffer atomically (no tearing).

import array
import time

import board
import displayio
import rgbmatrix
import usb_cdc

WIDTH = 64
HEIGHT = 32
FRAME_BYTES = WIDTH * HEIGHT * 2  # RGB565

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

header = bytearray(4)


def resync():
    """Scan the byte stream for the frame magic; return declared length."""
    prev = -1
    one = bytearray(1)
    while True:
        ser.readinto(one)
        b = one[0]
        if prev == 0xA5 and b == 0x5A:
            ser.readinto(header)  # reuse first 2 slots for length
            return header[0] | (header[1] << 8)
        prev = b


def discard(n):
    """Drop n payload bytes (frame size we don't support)."""
    scratch = memoryview(frame)  # element-granular; n is always even
    while n > 0:
        chunk = min(n // 2, len(frame))
        if chunk == 0:
            ser.read(1)
            return
        ser.readinto(scratch[:chunk])
        n -= chunk * 2


print("matrix-stream ready: %dx%d, %d bytes/frame" % (WIDTH, HEIGHT, FRAME_BYTES))

frames = 0
t0 = time.monotonic()

while True:
    ser.readinto(header)
    if header[0] == 0xA5 and header[1] == 0x5A:
        length = header[2] | (header[3] << 8)
    else:
        length = resync()

    if length != FRAME_BYTES:
        discard(length)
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
