#!/usr/bin/env -S uv run --quiet
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "websockets>=12,<14",
# ]
# ///
"""Console/REPL for the MatrixPortal S3 over the CircuitPython web workflow.

The S3's USB endpoint budget leaves no console CDC port (see boards/matrixportal-s3/boot.py),
so `print()` output and the REPL are only reachable over WiFi at /cp/serial/.
This is that client.

    ./s3-console.py read --seconds 10     # tail the device console
    ./s3-console.py eval 'print(microcontroller.nvm[2])'
    ./s3-console.py reset                 # hard reset, no RESET button press

Host and password come from --host/--password or S3_HOST/S3_WEB_PASSWORD.
`--host` accepts a bare address; mDNS discovery is `dns-sd -B _circuitpython._tcp`.

Two behaviours of this REPL are load-bearing and easy to rediscover the hard way:

- After Ctrl-C the firmware prints "Press any key to enter the REPL" and
  *consumes the next keystroke*. Sending a command immediately loses its first
  character, so `import ...` arrives as `mport ...` and fails with a
  SyntaxError that scrolls past unnoticed. `_enter_repl` sends a bare CR first.
- The device does not answer WebSocket pings while it is blitting frames, so
  the default keepalive closes the socket mid-session with 1011. Pings are
  disabled here; liveness is the read timeout instead.

Only one WebSocket client is accepted at a time. A stray client blocks the next
connection, which looks like a hang.
"""

import argparse
import asyncio
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

from websockets.legacy.client import connect

CTRL_C = "\x03"
CTRL_D = "\x04"
CONNECT_TIMEOUT = 10


def _http_alive(host: str, timeout: float = 5.0) -> dict | None:
    """The plain-HTTP half of the web workflow, or None. /cp/ needs no auth."""
    try:
        with urllib.request.urlopen(
                f"http://{host}/cp/version.json", timeout=timeout) as resp:
            return json.load(resp)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _preflight(host: str):
    """Fail loudly before opening a socket, so a hang is never the first clue."""
    info = _http_alive(host)
    if info is None:
        sys.exit(f"no CircuitPython web workflow answering at {host}: check the "
                 f"board is powered, on WiFi, and that settings.toml sets "
                 f"CIRCUITPY_WEB_API_PASSWORD")
    board = info.get("board_id")
    if board != "adafruit_matrixportal_s3":
        sys.exit(f"{host} reports board_id {board!r}, not a MatrixPortal S3")


def _endpoint(args) -> tuple[str, str]:
    host = args.host or os.environ.get("S3_HOST", "")
    password = args.password or os.environ.get("S3_WEB_PASSWORD", "")
    if not host:
        sys.exit("set --host or S3_HOST (discover: dns-sd -B _circuitpython._tcp)")
    if not password:
        sys.exit("set --password or S3_WEB_PASSWORD (CIRCUITPY_WEB_API_PASSWORD)")
    return host, password


async def _drain(ws, seconds: float) -> str:
    """Collect output until `seconds` pass with nothing new."""
    buf = ""
    while True:
        try:
            buf += await asyncio.wait_for(ws.recv(), timeout=seconds)
        except asyncio.TimeoutError:
            return buf
        except Exception:
            return buf


async def _capture(ws, seconds: float) -> str:
    """Collect for a fixed wall-clock window, whatever the gaps.

    `_drain` ends on silence, which cannot observe a periodic printer: this
    board reports `gif:` every 5 s, so any idle window under 5 s returns
    empty while any window over it never returns at all. That cost three
    diagnostic cycles and one wrong "the panel is dark" conclusion during
    2026-09-02 bring-up. Use this whenever the question is "what is it
    printing", not "what did it print just now".
    """
    buf = ""
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return buf
        try:
            buf += await asyncio.wait_for(ws.recv(), timeout=remaining)
        except asyncio.TimeoutError:
            return buf
        except Exception:
            return buf


async def _enter_repl(ws):
    """Interrupt code.py and land on a prompt that will not eat a character."""
    await ws.send(CTRL_C)
    await asyncio.sleep(0.8)
    await ws.send("\r")  # absorbed by "Press any key to enter the REPL"
    await asyncio.sleep(0.5)
    await _drain(ws, 0.5)


async def run(args):
    host, password = _endpoint(args)
    _preflight(host)
    auth = base64.b64encode(f":{password}".encode()).decode()
    try:
        ws_cm = connect(
            f"ws://{host}/cp/serial/",
            extra_headers={"Authorization": f"Basic {auth}"},
            ping_interval=None,  # the device cannot pong while blitting
            open_timeout=CONNECT_TIMEOUT,
        )
        ws = await ws_cm.__aenter__()
    except (asyncio.TimeoutError, OSError) as err:
        sys.exit(
            f"HTTP works but the serial WebSocket did not open ({err}). "
            f"CircuitPython accepts ONE serial client: a previous client that "
            f"was killed rather than closed leaves the session half-open and "
            f"blocks new ones until the device times it out. Wait, or press "
            f"RESET on the board."
        )
    try:
        if args.command == "read":
            # Passive read only: sending anything here could disturb code.py.
            if args.duration:
                print(await _capture(ws, args.duration), end="")
            else:
                print(await _drain(ws, args.seconds), end="")
            return 0

        await _enter_repl(ws)

        if args.command == "reset":
            await ws.send("import microcontroller\r\n")
            await asyncio.sleep(0.4)
            await ws.send("microcontroller.reset()\r\n")
            await asyncio.sleep(0.6)
            # Never claim a reset that did not happen: confirm the HTTP half
            # drops and comes back. Reporting success blindly hid a string of
            # failed resets during this board's bring-up (2026-09-02).
            for _ in range(20):
                await asyncio.sleep(1.0)
                if _http_alive(host, timeout=2.0) is None:
                    break
            else:
                print("[s3] WARNING: board never went away; reset may not have "
                      "taken", file=sys.stderr)
                return 1
            for _ in range(30):
                await asyncio.sleep(1.0)
                if _http_alive(host, timeout=2.0) is not None:
                    print("[s3] reset confirmed: board rebooted and is back on WiFi")
                    return 0
            print("[s3] WARNING: board went away and has not returned",
                  file=sys.stderr)
            return 1

        if args.command == "reload":
            await ws.send(CTRL_D)
            print(await _drain(ws, args.seconds), end="")
            return 0

        # eval
        await ws.send("import microcontroller, board, storage\r\n")
        await asyncio.sleep(0.4)
        await _drain(ws, 0.4)
        for line in args.code:
            await ws.send(line + "\r\n")
            await asyncio.sleep(0.4)
        out = await _drain(ws, args.seconds)
        print(out, end="")
        return 1 if "Traceback" in out or "SyntaxError" in out else 0
    finally:
        # Always hand the single serial slot back. A killed client leaves the
        # session half-open and locks out the next one.
        try:
            await ws_cm.__aexit__(None, None, None)
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host")
    ap.add_argument("--password")
    ap.add_argument("--seconds", type=float, default=4.0,
                    help="idle seconds that end a read (default 4)")
    ap.add_argument("--for", type=float, default=0.0, dest="duration",
                    metavar="SECONDS",
                    help="capture for this long regardless of gaps; use this "
                         "for periodic output like the 5 s gif/rx reports, "
                         "which --seconds cannot observe")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("read", help="tail the device console")
    sub.add_parser("reset", help="hard reset the board")
    sub.add_parser("reload", help="Ctrl-D: rerun code.py without a reboot")
    ev = sub.add_parser("eval", help="run REPL statements")
    ev.add_argument("code", nargs="+", help="one statement per argument")
    args = ap.parse_args()
    try:
        sys.exit(asyncio.run(run(args)))
    except OSError as err:
        sys.exit(f"cannot reach the board: {err}")


if __name__ == "__main__":
    main()
