# Socket-semantics probe for the S3's TCP frame transport. probe_tcp.py
# answers "how fast"; this answers "what do the calls actually do", which is
# what the read path is written against.
#
# Run me from the REPL (the display code stays intact):
#   ./boards/matrixportal-s3/s3-console.py --seconds 20 eval 'import probe_socket'
# then, while it waits, run the client it asks for.
#
# What it settles, and the answers so far:
# 2026-09-02 (CircuitPython 10.3.0, MatrixPortal S3, native wifi.radio):
#   - see the printed table; the four questions are numbered below.
#
# Why each one matters, i.e. what breaks if the answer is not what code.py
# assumes:
#   Q1 accept() on a settimeout(0) listener with nobody waiting. code.py
#      polls this once per gif frame. If it BLOCKS, the panel freezes until
#      someone connects - the whole animation loop dies.
#   Q2 the errno for "nothing buffered". The read path must tell "no data
#      yet" (keep waiting) from "this client is gone" (drop it). Guessing
#      EAGAIN=11 and being wrong turns an idle stream into a dropped one.
#   Q3 recv_into(mv[got:]) - a memoryview SLICE, not a whole buffer. That is
#      how a partial frame gets completed; probe_tcp.py only ever passed a
#      whole buffer, so it never tested this.
#   Q4 an orderly peer close: does recv_into return 0, or raise? code.py
#      treats 0 as "closed", so if it raises instead, a disconnect would be
#      misread as a transient empty read and the socket would leak.

import time

import socketpool
import wifi

PORT = 5002

print("PROBE sock: ip %s port %d" % (wifi.radio.ipv4_address, PORT))
pool = socketpool.SocketPool(wifi.radio)
lsn = pool.socket(pool.AF_INET, pool.SOCK_STREAM)
lsn.setsockopt(pool.SOL_SOCKET, pool.SO_REUSEADDR, 1)
lsn.bind(("0.0.0.0", PORT))
lsn.listen(1)

# --- Q1: non-blocking accept with nobody waiting -------------------------
lsn.settimeout(0)
t0 = time.monotonic()
try:
    conn, addr = lsn.accept()
    print("PROBE sock: Q1 accept RETURNED a peer %s (unexpected here)" % (addr,))
except OSError as err:
    print("PROBE sock: Q1 accept raised errno %s after %.1f ms -> non-blocking OK"
          % (err.errno, (time.monotonic() - t0) * 1000))
except Exception as err:
    print("PROBE sock: Q1 accept raised %r (NOT an OSError)" % (err,))

# Cost of the poll code.py runs every frame: it must be microseconds, not ms.
t0 = time.monotonic()
polls = 0
while polls < 200:
    try:
        lsn.accept()
    except Exception:
        pass
    polls += 1
print("PROBE sock: Q1 poll cost %.3f ms/call (%d calls)"
      % ((time.monotonic() - t0) * 1000 / polls, polls))

print("PROBE sock: waiting for the client now - run:")
print("PROBE sock:   boards/matrixportal-s3/tcp-blast.py %s --port %d --semantics"
      % (wifi.radio.ipv4_address, PORT))
conn = None
deadline = time.monotonic() + 30
while conn is None and time.monotonic() < deadline:
    try:
        conn, addr = lsn.accept()
    except OSError:
        time.sleep(0.02)
if conn is None:
    print("PROBE sock: no client arrived; giving up")
else:
    print("PROBE sock: peer %s" % (addr,))
    conn.settimeout(0)
    buf = bytearray(64)
    mv = memoryview(buf)

    # --- Q2: read with the client connected but deliberately silent ------
    t0 = time.monotonic()
    try:
        n = conn.recv_into(mv)
        print("PROBE sock: Q2 recv_into on idle link RETURNED %d" % n)
    except OSError as err:
        print("PROBE sock: Q2 recv_into on idle link raised errno %s "
              "after %.1f ms" % (err.errno, (time.monotonic() - t0) * 1000))

    # --- Q3: fill a SLICE, so a partial frame can be completed -----------
    buf[:] = bytes(64)
    got = 0
    deadline = time.monotonic() + 20
    while got < 16 and time.monotonic() < deadline:
        try:
            n = conn.recv_into(mv[got:])
        except OSError:
            n = 0
        if n:
            got += n
    print("PROBE sock: Q3 slice fill got %d bytes, first 8 = %s, "
          "byte[0]=%d byte[%d]=%d"
          % (got, bytes(buf[:8]), buf[0], got - 1 if got else 0,
             buf[got - 1] if got else -1))
    # A slice that is honored writes at the offset and leaves the tail alone.
    print("PROBE sock: Q3 tail untouched past %d: %s"
          % (got, all(b == 0 for b in buf[got:])))

    # --- Q4: orderly close, once the buffer is drained -------------------
    print("PROBE sock: Q4 draining until the peer closes")
    zero = raised = 0
    errno_seen = None
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        try:
            n = conn.recv_into(mv)
        except OSError as err:
            raised += 1
            errno_seen = err.errno
            time.sleep(0.02)
            continue
        if n == 0:
            zero += 1
            if zero > 2:
                break
        time.sleep(0.01)
    print("PROBE sock: Q4 after close -> %d zero-returns, %d raises "
          "(last errno %s)" % (zero, raised, errno_seen))
    if zero:
        print("PROBE sock: Q4 orderly close reads as 0 -> code.py's rule holds")
    else:
        print("PROBE sock: Q4 close NEVER returned 0; it raises errno %s"
              % errno_seen)
    conn.close()

lsn.close()
print("PROBE sock: done")
