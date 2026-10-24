#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.11"
# ///
"""Blast bytes at boards/matrixportal-s3/probe_tcp.py to measure the S3's TCP inbound rate.

    boards/matrixportal-s3/tcp-blast.py 198.51.100.195            # one 6 s run
    boards/matrixportal-s3/tcp-blast.py 198.51.100.195 --runs 4   # one run per probe buffer

Pairs with `probe_tcp.py`, which reports the *device-side* rate. This end
reports what the socket accepted, which is the upper bound: TCP buffering
means the host can be well ahead of the board.
"""

import argparse
import socket
import sys
import time

PORT = 5001


def blast(host: str, port: int, seconds: float, chunk: int, nodelay: bool) -> None:
    payload = bytes(range(256)) * (chunk // 256)
    sk = socket.create_connection((host, port), timeout=10)
    if nodelay:
        # Frame streaming is latency-sensitive and every write is a whole
        # frame, so Nagle only adds delay.
        sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sent = 0
    t0 = time.monotonic()
    deadline = t0 + seconds
    try:
        while time.monotonic() < deadline:
            sk.sendall(payload)
            sent += len(payload)
    except (BrokenPipeError, ConnectionResetError, TimeoutError) as err:
        print(f"[blast] link dropped after {sent} B: {err}", file=sys.stderr)
    finally:
        span = time.monotonic() - t0
        sk.close()
    print(f"[blast] host sent {sent / 1024:.0f} KB in {span:.1f} s "
          f"= {sent / 1024 / span:.1f} KB/s (chunk {chunk} B, "
          f"nodelay {'on' if nodelay else 'off'})")


def semantics(host: str, port: int) -> None:
    """Drive boards/matrixportal-s3/probe_socket.py's four questions, in its order.

    The pauses are the point: they hold the link open while the device reads
    an idle socket (Q2), then deliver a small known payload so a sliced
    recv_into can be checked byte-for-byte (Q3), then close cleanly (Q4).
    """
    sk = socket.create_connection((host, port), timeout=10)
    sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print("[blast] connected; holding idle 3 s for Q2")
    time.sleep(3.0)
    payload = bytes(range(0xE1, 0xF1))  # 16 non-zero, recognizable bytes
    sk.sendall(payload)
    print(f"[blast] sent {len(payload)} B for Q3: {payload[:8].hex()}...")
    time.sleep(3.0)
    sk.close()
    print("[blast] closed cleanly for Q4")
    time.sleep(1.0)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("host")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--seconds", type=float, default=6.0)
    ap.add_argument("--chunk", type=int, default=8192,
                    help="bytes per send() (default 8192 = one 64x64 frame)")
    ap.add_argument("--runs", type=int, default=1,
                    help="sequential connections; probe_tcp.py wants 4")
    ap.add_argument("--no-nodelay", action="store_true")
    ap.add_argument("--semantics", action="store_true",
                    help="drive boards/matrixportal-s3/probe_socket.py instead of blasting")
    args = ap.parse_args()
    if args.semantics:
        try:
            semantics(args.host, args.port)
        except OSError as err:
            print(f"[blast] cannot reach {args.host}:{args.port}: {err}",
                  file=sys.stderr)
            return 1
        return 0
    for i in range(args.runs):
        if args.runs > 1:
            print(f"[blast] run {i + 1}/{args.runs}")
        try:
            blast(args.host, args.port, args.seconds, args.chunk,
                  not args.no_nodelay)
        except OSError as err:
            print(f"[blast] cannot reach {args.host}:{args.port}: {err}",
                  file=sys.stderr)
            return 1
        if i + 1 < args.runs:
            time.sleep(4.0)  # let the probe finish its report and re-accept
    return 0


if __name__ == "__main__":
    sys.exit(main())
