"""Exercise the web workflow client against a real HTTP server on loopback
that emulates CircuitPython's /fs/ API: the status codes documented at
docs.circuitpython.org/en/latest/docs/workflows.html, basic auth with an empty
user, and the USB-claimed-disk case where the listing reports writable: false
and writes are refused with 409."""
import base64
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ledwall.boardweb import BoardWeb, BoardWebError

PASSWORD = "passw0rd"


class FakeBoard(ThreadingHTTPServer):
    """A board's flash: files by path, directories as a set, plus the writable
    flag USB flips when it claims the disk."""

    daemon_threads = True

    def __init__(self, handler):
        super().__init__(("127.0.0.1", 0), handler)
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {""}
        # The flag the listing reports and the gate writes hit are separate so
        # a test can make the board flip between the two calls.
        self.writable = True
        self.listing_writable = True

    @property
    def host(self) -> str:
        return f"{self.server_address[0]}:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep the test output clean
        pass

    def _authed(self) -> bool:
        want = "Basic " + base64.b64encode(f":{PASSWORD}".encode()).decode()
        if self.headers.get("Authorization") == want:
            return True
        self._send(401, b"Unauthorized")
        return False

    def _send(self, status: int, body: bytes = b"", ctype: str = "text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _path(self) -> str:
        assert self.path.startswith("/fs/")
        return self.path[len("/fs/"):]

    def do_GET(self):
        if not self._authed():
            return
        path = self._path()
        if path.endswith("/"):
            name = path.rstrip("/")
            if name not in self.server.dirs:
                return self._send(404, b"Not Found")
            files = [
                {
                    "name": p.rsplit("/", 1)[-1],
                    "directory": False,
                    "modified_ns": 946934328000000000,
                    "file_size": len(data),
                }
                for p, data in sorted(self.server.files.items())
                if p.rsplit("/", 1)[0] == name or (not name and "/" not in p)
            ]
            body = json.dumps({
                "free": 451623,
                "total": 973344,
                "block_size": 1024,
                "writable": self.server.listing_writable,
                "files": files,
            }).encode()
            return self._send(200, body, "application/json")
        if path not in self.server.files:
            return self._send(404, b"Not Found")
        self._send(200, self.server.files[path])

    def do_PUT(self):
        if not self._authed():
            return
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else b""
        path = self._path()
        if not self.server.writable:
            return self._send(409, b"USB active")
        if path.endswith("/"):
            name = path.rstrip("/")
            existed = name in self.server.dirs
            self.server.dirs.add(name)
            return self._send(204 if existed else 201)
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        if parent not in self.server.dirs:
            return self._send(404, b"Missing parent directory")
        existed = path in self.server.files
        self.server.files[path] = data
        self._send(204 if existed else 201)

    def do_DELETE(self):
        if not self._authed():
            return
        path = self._path()
        if not self.server.writable:
            return self._send(409, b"USB active")
        if path not in self.server.files:
            return self._send(404, b"Not Found")
        del self.server.files[path]
        self._send(204)


@pytest.fixture
def board():
    srv = FakeBoard(Handler)
    # The default half-second poll interval would dominate the suite's runtime.
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


@pytest.fixture
def web(board):
    return BoardWeb(board.host, PASSWORD, timeout=5.0)


def test_write_creates_then_replaces_and_reads_back(board, web):
    assert web.write("fx/aurora.py", b"SIZE = 64\n") == "created"
    assert web.read("fx/aurora.py") == b"SIZE = 64\n"
    assert web.write("fx/aurora.py", b"SIZE = 32\n") == "replaced"
    assert web.read("fx/aurora.py") == b"SIZE = 32\n"


def test_write_creates_the_parent_directory(board, web):
    assert "fx" not in board.dirs
    web.write("fx/ripples.py", b"x")
    assert "fx" in board.dirs


def test_list_fx_is_sorted_and_empty_without_the_directory(board, web):
    assert web.list_fx() == []
    web.write("fx/ripples.py", b"x")
    web.write("fx/aurora.py", b"y")
    assert web.list_fx() == ["aurora.py", "ripples.py"]


def test_delete_removes_the_file_and_404s_when_absent(board, web):
    web.write("fx/aurora.py", b"x")
    web.delete("fx/aurora.py")
    assert web.list_fx() == []
    with pytest.raises(BoardWebError) as exc:
        web.delete("fx/aurora.py")
    assert exc.value.status == 404


def test_read_of_a_missing_file_carries_the_status(board, web):
    with pytest.raises(BoardWebError) as exc:
        web.read("fx/nope.py")
    assert exc.value.status == 404
    assert "fx/nope.py" in exc.value.message


def test_usb_write_control_is_diagnosed_not_reported_as_409(board, web):
    web.write("fx/aurora.py", b"x")  # the directory has to exist to be listed
    board.writable = board.listing_writable = False
    with pytest.raises(BoardWebError) as exc:
        web.write("fx/aurora.py", b"y")
    assert "USB write control" in exc.value.message
    assert "power-cycle" in exc.value.message


def test_usb_write_control_is_also_diagnosed_from_a_bare_409(board, web):
    # The board can flip between the listing and the write, so the 409 itself
    # must carry the same advice.
    board.dirs.add("fx")
    board.writable = False
    with pytest.raises(BoardWebError) as exc:
        web.write("fx/aurora.py", b"y")
    assert exc.value.status == 409
    assert "USB write control" in exc.value.message


def test_wrong_password_is_401(board):
    web = BoardWeb(board.host, "wrong", timeout=5.0)
    with pytest.raises(BoardWebError) as exc:
        web.list_fx()
    assert exc.value.status == 401


def test_unreachable_board_names_the_host():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    host = f"127.0.0.1:{sock.getsockname()[1]}"
    sock.close()  # nothing listens there now
    web = BoardWeb(host, PASSWORD, timeout=2.0)
    with pytest.raises(BoardWebError) as exc:
        web.list_fx()
    assert exc.value.status is None
    assert host in exc.value.message
