"""Contract tests for visualsgen/server.py against a fake board.

The server runs in-process on a loopback port with a temp data dir. The
"board" is a raw socket speaking what boards/matrixportal-s3/code.py speaks:
GET /p/<panel>/stream with If-None-Match and X-Slots, then reading line
events (PING / NEW <etag> / CTL <words> / BYE). These pin the protocol both
sides depend on; the 0.4.0 smoke scripts lived in a shell history before.
"""
import importlib.util
import io
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SLOTS = "*black:0:black server:1:server gif:2:rain fx:7:aurora fx:8:gray_scott"


def _load_server():
    spec = importlib.util.spec_from_file_location(
        "visualsgen_server", ROOT / "visualsgen" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    srv = _load_server()
    srv.STREAM_PING_S = 0.5  # keep the hold's idle wake-up short in tests
    data = tmp_path_factory.mktemp("data")
    bakery = srv.Bakery(data)
    bakery.load()
    srv.Handler.bakery = bakery
    srv.Handler.ui_body = srv.UI_FILE.read_bytes()
    srv.Handler.ui_etag = srv._etag(srv.Handler.ui_body)
    srv.Handler.fx = srv.fxsim.fx_catalog()
    srv.Handler.previewer = srv.Previewer(srv.Handler.fx)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    httpd.daemon_threads = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    yield type("S", (), {"mod": srv, "base": base, "port": httpd.server_address[1],
                         "bakery": bakery})
    httpd.shutdown()
    httpd.server_close()


def call(server, method, path, body=None, headers=None):
    data = None
    hdrs = dict(headers or {})
    if isinstance(body, (dict, list)):
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    elif body is not None:
        data = body
    req = urllib.request.Request(server.base + path, data=data, method=method,
                                 headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def jcall(server, method, path, body=None, headers=None):
    status, hdrs, raw = call(server, method, path, body, headers)
    return status, hdrs, json.loads(raw) if raw else None


class FakeBoard:
    """Holds /p/<panel>/stream like the S3 firmware and reads line events."""

    def __init__(self, server, panel="s3", etag=None, slots=SLOTS, knobs=None):
        self.sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
        req = (f"GET /p/{panel}/stream HTTP/1.1\r\nHost: x\r\n"
               f"X-Flash-Free: 2000000\r\nX-Slots: {slots}\r\n")
        if knobs is not None:  # the S3 sends it always, empty after a reboot
            req += f"X-Knobs: {knobs}\r\n"
        if etag:
            req += f"If-None-Match: {etag}\r\n"
        self.sock.sendall((req + "\r\n").encode())
        self.rf = self.sock.makefile("rb")
        self.status = int(self.rf.readline().split()[1])
        while self.rf.readline() not in (b"\r\n", b""):
            pass

    def line(self, timeout=10):
        self.sock.settimeout(timeout)
        return self.rf.readline().decode().rstrip("\n")

    def close(self):
        # makefile() holds an io-ref: without closing it first, sock.close()
        # defers the real close and the server never sees the peer go away.
        self.rf.close()
        self.sock.close()


def wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


# ---- plain HTTP contract ----------------------------------------------------

def test_panels_registry(server):
    status, _, body = jcall(server, "GET", "/panels")
    assert status == 200
    byid = {p["panel"]: p for p in body["panels"]}
    assert (byid["m4"]["width"], byid["m4"]["height"]) == (64, 32)
    assert (byid["s3"]["width"], byid["s3"]["height"]) == (64, 64)


def test_ui_is_served(server):
    status, hdrs, body = call(server, "GET", "/")
    assert status == 200 and b"<html" in body.lower()
    assert "ETag" in hdrs


def test_current_gif_is_404_before_first_bake(server):
    status, _, _ = call(server, "GET", "/p/s3/current.gif")
    assert status == 404


def test_bake_both_renders_each_geometry(server):
    status, _, body = jcall(server, "POST", "/pattern",
                            {"targets": "both", "test": "sweep"})
    assert status == 200, body
    for panel, size in (("m4", (64, 32)), ("s3", (64, 64))):
        st, hdrs, gif = call(server, "GET", f"/p/{panel}/current.gif")
        assert st == 200
        im = Image.open(io.BytesIO(gif))
        assert im.size == size and im.n_frames > 1
        assert hdrs["ETag"] == body["results"][panel]["etag"]


def test_etag_conditional_get(server):
    _, hdrs, _ = call(server, "GET", "/p/s3/current.gif")
    status, _, _ = call(server, "GET", "/p/s3/current.gif",
                        headers={"If-None-Match": hdrs["ETag"]})
    assert status == 304


def test_pattern_validation(server):
    status, _, body = jcall(server, "POST", "/pattern",
                            {"targets": "s3", "test": "nope"})
    assert status == 400 and "test" in body["error"]
    status, _, body = jcall(server, "POST", "/pattern", {"test": "sweep"})
    assert status == 400  # targets is REQUIRED


def test_upload_rejects_wrong_geometry(server):
    buf = io.BytesIO()
    Image.new("RGB", (64, 32)).save(buf, "GIF")
    status, _, body = jcall(server, "PUT", "/p/s3/current.gif", buf.getvalue(),
                            {"Content-Type": "image/gif"})
    assert status == 422, body


def test_upload_accepts_right_geometry(server):
    buf = io.BytesIO()
    frames = [Image.new("RGB", (64, 64), (i, 0, 0)) for i in (10, 20)]
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:],
                   duration=100, loop=0)
    status, _, body = jcall(server, "PUT", "/p/s3/current.gif", buf.getvalue(),
                            {"Content-Type": "image/gif"})
    assert status == 200 and body["panel"] == "s3", body


# ---- the held stream and the control relay -----------------------------------

def test_ctl_without_a_stream_is_409(server):
    status, _, body = jcall(server, "POST", "/p/s3/ctl", {"cmd": "fx aurora"})
    assert status == 409, body


def test_ctl_validation(server):
    board = FakeBoard(server, etag=current_etag(server))
    try:
        assert jcall(server, "POST", "/p/s3/ctl", {"cmd": ""})[0] == 400
        assert jcall(server, "POST", "/p/s3/ctl", {"cmd": "x" * 97})[0] == 400
        assert jcall(server, "POST", "/p/s3/ctl", {"cmd": "fx \x01"})[0] == 400
        status, _, _ = call(server, "POST", "/p/s3/ctl", b"not json",
                            {"Content-Type": "application/json"})
        assert status == 400
    finally:
        board.close()


def current_etag(server):
    return call(server, "GET", "/p/s3/current.gif")[1]["ETag"]


def test_stream_reports_slots_and_relays_ctl(server):
    etag = current_etag(server)
    board = FakeBoard(server, etag=etag)
    assert board.status == 200
    st = lambda: jcall(server, "GET", "/p/s3/status")[2]  # noqa: E731
    assert wait_for(lambda: st()["streams"] == 1)
    slots = st()["slots"]
    assert [s["name"] for s in slots] == ["black", "server", "rain", "aurora",
                                          "gray_scott"]
    assert [s["kind"] for s in slots] == ["black", "server", "gif", "fx", "fx"]
    assert [s for s in slots if s["current"]][0]["name"] == "black"

    status, _, body = jcall(server, "POST", "/p/s3/ctl", {"cmd": "fx   gray_scott"})
    assert status == 202 and body["queued"] == "fx gray_scott"
    assert board.line() == "CTL fx gray_scott"

    # The firmware closes after acting on a CTL; the server must notice at
    # once (not at the next PING) so a queued command cannot be lost to a
    # ghost hold, and /ctl goes back to 409.
    board.close()
    assert wait_for(lambda: st()["streams"] == 0, timeout=2.0)
    assert jcall(server, "POST", "/p/s3/ctl", {"cmd": "black"})[0] == 409


def test_stale_client_gets_new_immediately(server):
    board = FakeBoard(server, etag='"not-the-current-etag"')
    try:
        line = board.line(timeout=3)
        assert line == f"NEW {current_etag(server)}"
        assert board.line(timeout=3) == ""  # server closes after NEW
    finally:
        board.close()


def test_bake_pushes_new_to_a_held_stream(server):
    board = FakeBoard(server, etag=current_etag(server))
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        status, _, body = jcall(server, "POST", "/p/s3/pattern",
                                {"test": "plasma", "seconds": 1})
        assert status == 200, body
        assert board.line() == f"NEW {body['etag']}"
    finally:
        board.close()


def test_idle_stream_pings(server):
    board = FakeBoard(server, etag=current_etag(server))
    try:
        assert board.line(timeout=3) == "PING"
    finally:
        board.close()


def test_second_hold_gets_the_command_after_first_closes(server):
    """The ghost-hold race fixed in 0.4.0: close, reconnect, command lands."""
    etag = current_etag(server)
    first = FakeBoard(server, etag=etag)
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
    first.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)
    second = FakeBoard(server, etag=etag)
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        assert jcall(server, "POST", "/p/s3/ctl", {"cmd": "slot 2"})[0] == 202
        assert second.line() == "CTL slot 2"
    finally:
        second.close()


# ---- knobs: /fx, previews, /knob relay and the X-Knobs mirror ---------------

def test_fx_catalog(server):
    status, _, body = jcall(server, "GET", "/fx")
    assert status == 200
    aurora = body["fx"]["aurora"]
    assert aurora["size"] == 64 and aurora["doc"].startswith("Aurora")
    peak = aurora["knobs"]["PEAK"]
    assert peak == {"type": "int", "default": 180, "min": 40, "max": 255,
                    "step": 5, "scope": "palette", "help": "brightest channel value"}
    # declaration order survives JSON: the UI lays sliders out in it
    assert list(aurora["knobs"])[:2] == ["PEAK", "GAMMA"]


def test_fx_preview_is_a_panel_sized_gif(server):
    status, hdrs, gif = call(server, "GET", "/fx/ripples/preview.gif?RAIN=4&DEAD=0")
    assert status == 200 and hdrs["Content-Type"] == "image/gif"
    im = Image.open(io.BytesIO(gif))
    assert im.size == (64, 64) and im.n_frames == server.mod.PREVIEW_FRAMES
    assert jcall(server, "GET", "/fx/ripples/preview.gif?NOPE=1")[0] == 400
    assert jcall(server, "GET", "/fx/nothing/preview.gif")[0] == 404


def test_knob_without_a_stream_is_409(server):
    status, _, body = jcall(server, "POST", "/p/s3/knob",
                            {"fx": "aurora", "knob": "PEAK", "value": 200})
    assert status == 409, body


def test_knob_relay_mirror_and_reset(server):
    etag = current_etag(server)
    board = FakeBoard(server, etag=etag, knobs="aurora.PEAK=200 ripples.DAMP=0.99")
    st = lambda: jcall(server, "GET", "/p/s3/status")[2]  # noqa: E731
    try:
        assert wait_for(lambda: st()["streams"] == 1)
        # the board's report seeds the mirror, typed
        assert st()["knobs"] == {"aurora": {"PEAK": 200}, "ripples": {"DAMP": 0.99}}

        # value is coerced here (203 -> step 5 -> 205) and the wire carries it
        status, _, body = jcall(server, "POST", "/p/s3/knob",
                                {"fx": "aurora", "knob": "PEAK", "value": 203})
        assert status == 202, body
        assert body["value"] == 205 and body["queued"] == "set aurora PEAK 205"
        assert board.line() == "CTL set aurora PEAK 205"
        assert st()["knobs"]["aurora"]["PEAK"] == 205

        status, _, body = jcall(server, "POST", "/p/s3/knob",
                                {"fx": "gray_scott", "knob": "F", "value": "0.0404"})
        assert status == 202 and body["value"] == pytest.approx(0.04)
        assert board.line() == "CTL set gray_scott F 0.04"

        # 400s name the fault and relay nothing
        for bad in ({"fx": "nope", "knob": "PEAK", "value": 1},
                    {"fx": "aurora", "knob": "NOPE", "value": 1},
                    {"fx": "aurora", "knob": "PEAK", "value": "high"},
                    {"fx": "aurora", "knob": "PEAK", "value": True},
                    {"fx": "aurora"}):
            status, _, body = jcall(server, "POST", "/p/s3/knob", bad)
            assert status == 400, (bad, body)
        assert st()["knobs"]["aurora"] == {"PEAK": 205}

        status, _, body = jcall(server, "POST", "/p/s3/knob",
                                {"fx": "aurora", "reset": True})
        assert status == 202 and body["queued"] == "unset aurora"
        assert board.line() == "CTL unset aurora"
        assert "aurora" not in st()["knobs"] and st()["knobs"]["gray_scott"] == {"F": 0.04}
    finally:
        board.close()
    assert wait_for(lambda: st()["streams"] == 0)

    # a rebooted board connects with an empty X-Knobs: the mirror follows it
    board = FakeBoard(server, etag=etag, knobs="")
    try:
        assert wait_for(lambda: st()["streams"] == 1)
        assert st()["knobs"] == {}
    finally:
        board.close()
    assert wait_for(lambda: st()["streams"] == 0)


def test_board_without_x_knobs_leaves_the_mirror_alone(server):
    """Older firmware (the M4) sends no X-Knobs; absence is not 'none'."""
    etag = current_etag(server)
    board = FakeBoard(server, etag=etag, knobs="ripples.RAIN=2")
    st = lambda: jcall(server, "GET", "/p/s3/status")[2]  # noqa: E731
    assert wait_for(lambda: st()["streams"] == 1)
    board.close()
    assert wait_for(lambda: st()["streams"] == 0)
    board = FakeBoard(server, etag=etag)
    try:
        assert wait_for(lambda: st()["streams"] == 1)
        assert st()["knobs"] == {"ripples": {"RAIN": 2}}
    finally:
        board.close()
