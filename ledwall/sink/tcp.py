"""The MatrixPortal S3's TCP frame port (:5001). The board listens; we connect."""
import socket
import sys
import time

class TcpSink:
    """The S3's frame port. The board listens; we connect.

    Reconnects on purpose. The device hands the panel back to its gif
    carousel after 3 s of silence (IDLE_S in boards/matrixportal-s3/code.py) and closes
    the client, so any gap in the source costs a reconnect rather than a dead
    bridge - a paused Chromatik must not need the bridge restarted. Frames
    that arrive while the link is down are dropped, which is the same
    realtime contract the mailbox already applies.
    """

    transport = "tcp"
    RETRY_S = 1.0  # between reconnect attempts
    GIVEUP_S = 30.0  # down this long: exit non-zero and let run-bridge.sh retry

    def __init__(self, host: str, port: int):
        self.host, self.port = host, port
        self.name = f"{host}:{port}"
        self.sock: socket.socket | None = None
        self.reconnects = 0
        self._down_since = 0.0
        self._next_try = 0.0
        try:
            self._open()
        except OSError as err:
            sys.exit(f"[tcp] cannot reach {self.name}: {err}\n"
                     f"[tcp] is the board up and listening? "
                     f"curl -m 4 -s http://{host}/cp/version.json")

    def _open(self) -> None:
        sk = socket.create_connection((self.host, self.port), timeout=5)
        # Every write is a whole frame, so Nagle would only add latency.
        sk.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # A wedged device must surface as an error, never as a hung writer.
        sk.settimeout(5)
        # Same 8 KB zero pad as the serial path. Strictly unnecessary on a
        # fresh connection - the device's read loop starts at a boundary - but
        # 16 ms of link time removes a whole class of "did it keep partial
        # state" reasoning after a mid-frame drop.
        sk.sendall(b"\x00" * 8192)
        self.sock = sk

    def _mark_down(self, err: OSError) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        now = time.monotonic()
        if not self._down_since:
            self._down_since = now
            print(f"[tcp] {self.name} dropped ({err}); reconnecting")
        self._next_try = now + self.RETRY_S

    def write(self, data: bytes) -> bool:
        """True when the bytes actually went to the board.

        The return value is load-bearing: main() must not count a frame it
        only attempted. While this sink was reconnecting it swallowed every
        frame and still let `out` report a healthy 30 fps, which hid a board
        that had been sitting at a stopped REPL for 30 s (2026-09-02).
        """
        if self.sock is None:
            now = time.monotonic()
            if now < self._next_try:
                return False  # dropped: the next frame retries
            try:
                self._open()
            except OSError as err:
                self._next_try = now + self.RETRY_S
                if now - self._down_since > self.GIVEUP_S:
                    raise ConnectionError(
                        f"{self.name} unreachable for "
                        f"{self.GIVEUP_S:.0f}s: {err}") from err
                return False
            self.reconnects += 1
            self._down_since = 0.0
            print(f"[tcp] {self.name} back (reconnect {self.reconnects})")
        try:
            self.sock.sendall(data)
        except OSError as err:
            self._mark_down(err)
            return False
        return True

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
