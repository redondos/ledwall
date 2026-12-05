# Raw-socket semantics probe for the /stream client. Run me BEFORE trusting
# a new lib bundle or NINA firmware: copy to CIRCUITPY as code.py, read the
# console, then restore the real code.py (auto-reload interrupts even a
# wedged spin). Every step prints before it runs, so a hang names its own
# culprit.
#
# What it settles, and the answers so far:
# 2026-08-17 (CircuitPython 9.2.8, NINA 1.2.2, the installed bundle .mpys):
#   - hostname-mode connect: sk.connect((host_str, port)) -> BrokenPipeError
#     at the SPI layer. MUST resolve first (getaddrinfo -> packed IP, 2 ms).
#   - recv_into on a settimeout(0) socket with nothing pending: SPINS
#     FOREVER (bundle predates upstream's timeout==0 break). MUST gate reads
#     on _available() instead - 1.36 ms/call measured - and keep a nonzero
#     timeout only as a bound.
#   - recv_into with bytes already buffered: returns immediately via its
#     num_read>0 break, so avail-gated reads never wait.
# 2026-08-25 (CircuitPython 10.2.1 frozen modules, NINA 1.2.2, /lib empty):
#   - resolve + packed-IP connect unchanged (2 ms resolve, 19 ms connect).
#   - _available() survives in the frozen esp32spi, same 1.36 ms/call.
#   - the settimeout(0) recv_into hang is FIXED upstream: returns 0 in
#     2 ms. code.py's avail-gate is defensive now, not load-bearing.
# If a fresh bundle changes any of these answers, boards/matrixportal-m4/code.py's
# stream_connect/stream_service comments say which assumption to revisit.

import os
import time

import board
import digitalio
import adafruit_connection_manager
from adafruit_esp32spi import adafruit_esp32spi

BASE = os.getenv("MATRIX_LED_SERVER")
if not BASE:
    raise RuntimeError("set MATRIX_LED_SERVER in settings.toml")
_hp = BASE.split("//", 1)[-1].split("/", 1)[0]
HOST, PORT = (_hp.split(":", 1)[0], int(_hp.split(":", 1)[1])) \
    if ":" in _hp else (_hp, 80)

print("PROBE start (%s:%d)" % (HOST, PORT))
esp = adafruit_esp32spi.ESP_SPIcontrol(
    board.SPI(),
    digitalio.DigitalInOut(board.ESP_CS),
    digitalio.DigitalInOut(board.ESP_BUSY),
    digitalio.DigitalInOut(board.ESP_RESET),
)
print("PROBE fw %r" % (esp.firmware_version,))
t0 = time.monotonic()
esp.connect_AP(os.getenv("CIRCUITPY_WIFI_SSID"),
               os.getenv("CIRCUITPY_WIFI_PASSWORD"), timeout_s=12)
print("PROBE wifi %.1fs ip %s" % (time.monotonic() - t0,
                                  esp.pretty_ip(esp.ip_address)))
pool = adafruit_connection_manager.get_radio_socketpool(esp)
sk = pool.socket()
sk.settimeout(3.0)
t0 = time.monotonic()
addr = pool.getaddrinfo(HOST, PORT)[0][4]
print("PROBE resolved %r %d ms" % (addr, (time.monotonic() - t0) * 1000))
t0 = time.monotonic()
sk.connect(addr)
print("PROBE connect %d ms socknum %r" % ((time.monotonic() - t0) * 1000,
                                          sk._socknum))
req = ("GET /stream HTTP/1.1\r\nHost: %s:%d\r\n"
       "Connection: close\r\nAccept: text/x-led-stream\r\n\r\n" % (HOST, PORT))
t0 = time.monotonic()
sk.send(req.encode())
print("PROBE send %d ms" % ((time.monotonic() - t0) * 1000,))
buf = bytearray(256)
mv = memoryview(buf)
t0 = time.monotonic()
n = sk.recv_into(mv)  # blocking, bounded by the 3 s timeout
print("PROBE hdr n=%d %d ms" % (n, (time.monotonic() - t0) * 1000))
print("PROBE hdr bytes %r" % (bytes(buf[:min(n, 90)]),))
# No If-None-Match was sent, so a NEW + close usually rides that same burst
# (the 0.2.0 server treats no-etag as stale). Everything after this is
# therefore probed against a likely-dead socket - which is fine: the client
# spends its life doing exactly these calls against a quiet one.

t0 = time.monotonic()
for _ in range(50):
    av = sk._available()
dt = (time.monotonic() - t0) * 1000
print("PROBE avail cost %.2f ms/call (50 calls, last=%d)" % (dt / 50, av))

# THE dangerous call, last: non-blocking recv_into with nothing pending.
# On a good bundle it returns 0 in ~2 ms; on the 2026-08-17 bundle it never
# returns and this is the final line you see.
sk.settimeout(0)
print("PROBE nb calling (a hang here = bundle lacks the timeout==0 break)")
t0 = time.monotonic()
n = sk.recv_into(mv)
print("PROBE nb n=%d %.1f ms -> settimeout(0) reads are SAFE here"
      % (n, (time.monotonic() - t0) * 1000))
sk.close()
print("PROBE done")
while True:
    time.sleep(10)
    print("PROBE idle")
