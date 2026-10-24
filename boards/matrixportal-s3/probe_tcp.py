# TCP inbound throughput probe for the MatrixPortal S3. Answers ONE question:
# can native wifi.radio + socketpool beat the board's USB CDC ceiling?
#
# Run me from the REPL (not as code.py, so the display code stays intact):
#   ./boards/matrixportal-s3/s3-console.py --seconds 25 eval 'import probe_tcp'
# then, while it is listening, blast it from the Mac:
#   boards/matrixportal-s3/tcp-blast.py 198.51.100.195
#
# What it settles, and the answers so far:
# 2026-09-02 (CircuitPython 10.3.0, MatrixPortal S3, native WiFi):
#   - see the table this prints; the USB CDC baseline it must beat is
#     57 KB/s (measured the same day, both 4,096 and 8,192-byte frames).
#
# Deliberately dumb: no framing, no display, no parsing. It counts bytes off
# the wire so a slow result can only mean the link, not our frame handling.

import time

import socketpool
import wifi

PORT = 5001
IDLE_STOP_S = 3.0  # end a run once the sender goes quiet this long
REPORT_S = 1.0  # progressive report interval, so a hang still shows numbers
SIZES = (1024, 2048, 4096, 8192)  # recv_into buffer sizes to compare

print("PROBE tcp: ip %s port %d" % (wifi.radio.ipv4_address, PORT))
print("PROBE tcp: USB CDC baseline to beat = 57 KB/s")

pool = socketpool.SocketPool(wifi.radio)
listener = pool.socket(pool.AF_INET, pool.SOCK_STREAM)
listener.setsockopt(pool.SOL_SOCKET, pool.SO_REUSEADDR, 1)
listener.bind(("0.0.0.0", PORT))
listener.listen(1)

for size in SIZES:
    print("PROBE tcp: listening, buffer %d B" % size)
    conn, addr = listener.accept()
    print("PROBE tcp: peer %s" % (addr,))
    # Non-blocking, exactly as the real read path would run it: a stalled
    # sender must never freeze the panel.
    conn.settimeout(0)
    buf = bytearray(size)
    mv = memoryview(buf)
    total = 0
    reads = 0
    empty = 0
    t0 = None
    last_rx = time.monotonic()
    next_report = last_rx + REPORT_S
    while True:
        try:
            n = conn.recv_into(mv)
        except OSError:
            n = 0  # EAGAIN: nothing pending
        now = time.monotonic()
        if n > 0:
            if t0 is None:
                t0 = now  # start the clock on the first byte, not on accept
            total += n
            reads += 1
            last_rx = now
        else:
            empty += 1
            if t0 is not None and now - last_rx > IDLE_STOP_S:
                break
            if t0 is None and now - last_rx > 15.0:
                print("PROBE tcp: no sender, giving up")
                break
        if now >= next_report:
            next_report = now + REPORT_S
            if t0 is not None and now > t0:
                print("PROBE tcp:  ... %d KB, %.1f KB/s"
                      % (total // 1024, (total / 1024.0) / (now - t0)))
    conn.close()
    if t0 is not None and total:
        span = last_rx - t0
        rate = (total / 1024.0) / span if span > 0 else 0.0
        print("PROBE tcp: buffer %d B -> %.1f KB/s (%d KB in %.1f s, "
              "%d reads avg %d B, %d empty polls)"
              % (size, rate, total // 1024, span, reads,
                 total // reads if reads else 0, empty))
        print("PROBE tcp: %d B frames -> %.1f fps"
              % (8192, rate * 1024.0 / 8192.0))
    else:
        print("PROBE tcp: buffer %d B -> no data" % size)

listener.close()
print("PROBE tcp: done")
