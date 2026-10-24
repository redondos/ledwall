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
    srv.Handler.presets = srv.Presets(data / "presets.json")
    srv.Handler.presets.load()
    srv.Handler.catalog = srv.Catalog(srv.SEED_CATALOG_DIR, data / "catalog")
    srv.Handler.catalog.load()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    httpd.daemon_threads = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    yield type("S", (), {"mod": srv, "base": base, "port": httpd.server_address[1],
                         "presets_path": data / "presets.json",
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


# ---- /shows, /show with landing evidence, presets -----------------------------

def slots_with_current(kind, name):
    words = []
    for w in SLOTS.split():
        w = w.lstrip("*")
        k, _, n = w.split(":")
        words.append(("*" if (k, n) == (kind, name) else "") + w)
    return " ".join(words)


def test_shows_lists_board_slots_server_and_patterns(server):
    # no report yet on m4: only what it can be asked for
    status, _, body = jcall(server, "GET", "/p/m4/shows")
    assert status == 200
    kinds = [(s["kind"], s["name"]) for s in body["shows"]]
    assert kinds[0] == ("server", "server")
    assert set(k for k, _ in kinds) == {"server", "pattern", "catalog"}
    text = next(s for s in body["shows"] if s["name"] == "text")
    assert text["knobs"]["text"]["required"] and "bg" in text["knobs"]
    assert set(next(s for s in body["shows"] if s["name"] == "fire")["knobs"]) \
        == {"seconds", "fps", "colors"}

    etag = current_etag(server)
    board = FakeBoard(server, etag=etag, knobs="aurora.PEAK=205")
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        body = jcall(server, "GET", "/p/s3/shows")[2]
        byname = {(s["kind"], s["name"]): s for s in body["shows"]}
        assert ("black", "black") in byname and ("gif", "rain") in byname
        aurora = byname[("fx", "aurora")]
        assert aurora["knobs"]["PEAK"]["scope"] == "palette"
        assert aurora["values"] == {"PEAK": 205}
        assert byname[("black", "black")]["current"] is True
        assert byname[("server", "server")]["etag"] == etag
        allp = jcall(server, "GET", "/shows")[2]
        assert set(allp["panels"]) == {"m4", "s3"} and "presets" in allp
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)


def test_show_fx_with_knobs_lands_when_the_board_reports_back(server):
    """The fake board plays its part: reads the CTL lines, 'acts' by
    reconnecting with `*` on the requested slot. 200 + landed only then."""
    etag = current_etag(server)
    board = FakeBoard(server, etag=etag, knobs="")
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
    out = {}

    def board_acts():
        lines = [board.line() for _ in range(3)]
        out["lines"] = lines
        board.close()
        time.sleep(0.3)
        out["second"] = FakeBoard(server, etag=etag, slots=slots_with_current("fx", "gray_scott"),
                                  knobs="gray_scott.STEPS=2 gray_scott.PEAK=120")
    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "fx", "name": "gray_scott",
                             "knobs": {"STEPS": 2, "PEAK": 118}, "wait": 10})
    t.join()
    try:
        assert status == 200, body
        assert body["landed"] is True
        assert body["queued"] == ["set gray_scott STEPS 2", "set gray_scott PEAK 120",
                                  "fx gray_scott"]
        assert out["lines"] == ["CTL " + q for q in body["queued"]]
        assert body["evidence"]["current"]["name"] == "gray_scott"
        assert body["evidence"]["slots_reported_since"] is True
        assert body["knobs"] == {"STEPS": 2, "PEAK": 120}
        st = jcall(server, "GET", "/p/s3/status")[2]
        assert st["current"]["name"] == "gray_scott"
        assert st["knobs"]["gray_scott"] == {"STEPS": 2, "PEAK": 120}
    finally:
        out["second"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)


def test_show_without_evidence_is_202_not_a_lie(server):
    etag = current_etag(server)
    board = FakeBoard(server, etag=etag)  # reads the line, never reconnects
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        t0 = time.monotonic()
        status, _, body = jcall(server, "POST", "/p/s3/show",
                                {"kind": "gif", "name": "rain", "wait": 0.5})
        assert status == 202 and body["landed"] is False and "note" in body
        assert 0.4 <= time.monotonic() - t0 < 3
        assert board.line() == "CTL gif rain"
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)


def test_show_validation(server):
    etag = current_etag(server)
    board = FakeBoard(server, etag=etag)
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        for bad in ({"kind": "disco", "name": "x"},
                    {"kind": "gif", "name": "nope"},            # board reports no such gif
                    {"kind": "fx", "name": "aurora", "knobs": {"NOPE": 1}},
                    {"kind": "black", "knobs": {"PEAK": 1}},    # black takes no knobs
                    {"kind": "pattern", "name": "text"},        # text needs text
                    {"kind": "pattern", "name": "fire", "knobs": {"fps": 999}},
                    {"kind": "gif", "name": "rain", "wait": 99},
                    {"preset": "does-not-exist"}):
            status, _, body = jcall(server, "POST", "/p/s3/show", bad)
            assert status in (400, 404), (bad, body)
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)
    status, _, body = jcall(server, "POST", "/p/s3/show", {"kind": "black", "wait": 0})
    assert status == 409, body


def test_show_pattern_lands_on_the_device_fetch(server):
    """A pattern show bakes, then counts as landed when the *device* (the
    request carrying X-Flash-Free) downloads the new etag — the M4 path,
    which never reports slots."""
    def device_fetches():
        time.sleep(0.4)
        st = jcall(server, "GET", "/p/m4/status")[2]
        call(server, "GET", "/p/m4/current.gif", headers={"X-Flash-Free": "500000"})
        return st
    t = threading.Thread(target=device_fetches)
    t.start()
    status, _, body = jcall(server, "POST", "/p/m4/show",
                            {"kind": "pattern", "name": "text",
                             "knobs": {"text": "hi", "bg": "sweep", "seconds": 1}, "wait": 10})
    t.join()
    assert status == 200, body
    assert body["landed"] is True and body["etag"] and body["bytes"] > 0
    assert body["evidence"]["fetched"]["etag"] == body["etag"]
    assert body["knobs"]["text"] == "hi" and body["knobs"]["bg"] == "sweep"
    assert body["evidence"]["slots_reported_since"] is False  # the M4 never does
    # a browser's fetch (no X-Flash-Free) is not evidence
    st = jcall(server, "GET", "/p/m4/status")[2]
    assert st["fetched"]["etag"] == body["etag"] and st["current"] is None


def test_presets_roundtrip_and_apply(server):
    spec = {"kind": "fx", "name": "aurora", "knobs": {"PEAK": 203, "SPEED": "2.0"}}
    status, _, body = jcall(server, "PUT", "/presets/calm%20evening", spec)
    assert status == 200 and body["preset"]["knobs"] == {"PEAK": 205, "SPEED": 2.0}
    assert "saved_at" in body["preset"]
    assert jcall(server, "PUT", "/presets/bad", {"kind": "fx", "name": "aurora",
                                                 "knobs": {"X": 1}})[0] == 400
    assert jcall(server, "PUT", "/presets/" + "x" * 60, spec)[0] == 400
    assert jcall(server, "PUT", "/presets/m4only",
                 {"kind": "pattern", "name": "sweep", "panel": "big"})[0] == 200
    listing = jcall(server, "GET", "/presets")[2]["presets"]
    assert set(listing) == {"calm evening", "m4only"}
    assert listing["m4only"]["panel"] == "m4"
    # persisted: a fresh Presets on the same file sees them
    p2 = server.mod.Presets(server.presets_path)
    p2.load()
    assert set(p2.list()) == {"calm evening", "m4only"}

    # pinned preset refuses the other panel; applying needs a stream like any show
    status, _, body = jcall(server, "POST", "/p/s3/show", {"preset": "m4only", "wait": 0})
    assert status == 400 and "pinned" in body["error"]
    status, _, body = jcall(server, "POST", "/p/s3/show", {"preset": "calm evening", "wait": 0})
    assert status == 409

    etag = current_etag(server)
    board = FakeBoard(server, etag=etag)
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        status, _, body = jcall(server, "POST", "/p/s3/show", {"preset": "calm evening", "wait": 0})
        assert status == 202 and body["preset"] == "calm evening"
        assert body["queued"] == ["set aurora PEAK 205", "set aurora SPEED 2.0", "fx aurora"]
        assert [board.line() for _ in range(3)] == ["CTL " + q for q in body["queued"]]
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)

    assert jcall(server, "DELETE", "/presets/m4only")[0] == 200
    assert jcall(server, "DELETE", "/presets/m4only")[0] == 404
    assert jcall(server, "GET", "/presets/calm%20evening")[2]["preset"]["kind"] == "fx"


# ---- catalog, now.gif, pattern previews ---------------------------------------

def test_catalog_lists_entries_with_per_panel_assets(server):
    status, _, body = jcall(server, "GET", "/catalog")
    assert status == 200 and len(body["items"]) >= 20
    byid = {i["id"]: i for i in body["items"]}
    rain = byid["rain-window"]
    assert set(rain["assets"]) == {"m4", "s3"} and rain["tags"]
    st, hdrs, gif = call(server, "GET", "/catalog/rain-window.gif?panel=s3")
    assert st == 200 and Image.open(io.BytesIO(gif)).size == (64, 64)
    st, _, gif = call(server, "GET", "/catalog/rain-window.gif?panel=m4")
    assert st == 200 and Image.open(io.BytesIO(gif)).size == (64, 32)
    assert call(server, "GET", "/catalog/rain-window.gif?panel=s3",
                headers={"If-None-Match": hdrs["ETag"]})[0] == 304
    assert jcall(server, "GET", "/catalog/nope.gif")[0] == 404


def test_pattern_preview_is_a_short_bake_at_panel_geometry(server):
    st, _, gif = call(server, "GET", "/pattern/plasma/preview.gif?panel=s3")
    assert st == 200
    im = Image.open(io.BytesIO(gif))
    assert im.size == (64, 64) and im.n_frames >= 20
    st, _, gif = call(server, "GET", "/pattern/text/preview.gif?panel=m4")
    assert st == 200 and Image.open(io.BytesIO(gif)).size == (64, 32)
    assert jcall(server, "GET", "/pattern/nope/preview.gif")[0] == 404


def test_show_catalog_publishes_the_panel_asset(server):
    def device_fetches():
        time.sleep(0.4)
        call(server, "GET", "/p/s3/current.gif", headers={"X-Flash-Free": "500000"})
    t = threading.Thread(target=device_fetches)
    t.start()
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "catalog", "name": "rain-window", "wait": 10})
    t.join()
    assert status == 200, body
    assert body["landed"] and body["etag"]
    st = jcall(server, "GET", "/p/s3/status")[2]
    assert st["source"] == "catalog:rain-window" and st["etag"] == body["etag"]
    shows = jcall(server, "GET", "/p/s3/shows")[2]["shows"]
    srv_entry = next(s for s in shows if s["kind"] == "server")
    assert srv_entry["catalog_id"] == "rain-window"
    assert jcall(server, "POST", "/p/s3/show",
                 {"kind": "catalog", "name": "nope", "wait": 0})[0] == 400


def test_now_gif_follows_the_board(server):
    # a board that never reports (the M4): `now` is the served loop
    st, hdrs, gif = call(server, "GET", "/p/m4/now.gif")
    assert st == 200 and hdrs["X-Now"] == "server server"
    assert jcall(server, "GET", "/p/m4/status")[2]["now"]["kind"] == "server"

    etag = current_etag(server)
    board = FakeBoard(server, etag=etag, slots=slots_with_current("fx", "aurora"),
                      knobs="aurora.PEAK=120")
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        now = jcall(server, "GET", "/p/s3/status")[2]["now"]
        assert now["kind"] == "fx" and now["values"] == {"PEAK": 120} and "PEAK=120" in now["key"]
        st, hdrs, gif = call(server, "GET", "/p/s3/now.gif")
        assert st == 200 and hdrs["X-Now"] == "fx aurora"
        im = Image.open(io.BytesIO(gif))
        assert im.size == (64, 64) and im.n_frames == server.mod.PREVIEW_FRAMES
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)

    board = FakeBoard(server, etag=etag, slots="*black:0:black server:1:server gif:2:0-particles")
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        st, hdrs, gif = call(server, "GET", "/p/s3/now.gif")
        assert st == 200 and hdrs["X-Now"] == "black black"
        im = Image.open(io.BytesIO(gif))
        assert im.size == (64, 64) and im.convert("RGB").getextrema() == ((0, 0), (0, 0), (0, 0))
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)

    board = FakeBoard(server, etag=etag, slots="black:0:black server:1:server *gif:2:0-particles")
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
        st, hdrs, gif = call(server, "GET", "/p/s3/now.gif")
        assert st == 200 and hdrs["X-Now"] == "gif 0-particles"
        assert Image.open(io.BytesIO(gif)).size == (64, 64)
    finally:
        board.close()


# ---- the writable catalog: how a new visual joins the library -----------------

def _tiny_gif(size, frames=4):
    buf = io.BytesIO()
    imgs = []
    for i in range(frames):
        im = Image.new("RGB", size, (0, 0, 0))
        for x in range(size[0] // 4):
            im.putpixel(((x + i * 3) % size[0], size[1] // 2), (200, 40 + 40 * i, 10))
        imgs.append(im)
    imgs[0].save(buf, "GIF", save_all=True, append_images=imgs[1:], duration=120, loop=0)
    return buf.getvalue()


def test_catalog_upload_flow_renders_both_geometries_and_shows(server):
    gif = _tiny_gif((64, 32))
    status, _, body = jcall(server, "PUT", "/catalog/test-comet.gif", gif,
                            {"Content-Type": "image/gif"})
    assert status == 200, body
    item = body["item"]
    assert item["origin"] == "user" and set(item["assets"]) == {"m4", "s3"}
    assert item["frames"] == 4 and item["seconds"] == pytest.approx(0.48)

    # the S3 asset is the row-doubled original, same frame count and timing
    st, _, s3 = call(server, "GET", "/catalog/test-comet.gif?panel=s3")
    im = Image.open(io.BytesIO(s3))
    assert im.size == (64, 64) and im.n_frames == 4
    assert im.convert("RGB").getpixel((0, 32)) != (0, 0, 0) or \
        im.convert("RGB").getpixel((0, 33)) != (0, 0, 0)

    status, _, body = jcall(server, "PUT", "/catalog/test-comet",
                            {"name": "Test Comet", "description": "a dot going right",
                             "tags": ["Test", "comet"]})
    assert status == 200 and body["name"] == "Test Comet" and body["tags"] == ["test", "comet"]
    status, _, _ = call(server, "PUT", "/catalog/test-comet.py", b"print('hi')\n",
                        {"Content-Type": "text/x-python"})
    assert status == 200
    assert call(server, "GET", "/catalog/test-comet.py")[2] == b"print('hi')\n"
    listing = {i["id"]: i for i in jcall(server, "GET", "/catalog")[2]["items"]}
    assert listing["test-comet"]["source"] is True and listing["test-comet"]["origin"] == "user"

    # it is a show like any catalog entry, on both panels
    shows = jcall(server, "GET", "/p/s3/shows")[2]["shows"]
    assert any(s["kind"] == "catalog" and s["name"] == "test-comet" for s in shows)
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "catalog", "name": "test-comet", "wait": 0})
    assert status == 202 and body["bytes"] == len(s3)
    assert jcall(server, "GET", "/p/s3/status")[2]["source"] == "catalog:test-comet"

    # persisted on the PVC layout; a fresh Catalog on the same roots sees it
    c2 = server.mod.Catalog(server.mod.SEED_CATALOG_DIR, server.presets_path.parent / "catalog")
    c2.load()
    assert c2.get("test-comet")["name"] == "Test Comet"

    assert jcall(server, "DELETE", "/catalog/test-comet")[0] == 200
    assert jcall(server, "GET", "/catalog/test-comet")[0] == 404


def test_catalog_upload_validation(server):
    assert jcall(server, "PUT", "/catalog/Bad_Id.gif", _tiny_gif((64, 32)),
                 {"Content-Type": "image/gif"})[0] == 400
    assert jcall(server, "PUT", "/catalog/wrong-size.gif", _tiny_gif((32, 32)),
                 {"Content-Type": "image/gif"})[0] == 422
    assert jcall(server, "PUT", "/catalog/not-a-gif.gif", b"hello",
                 {"Content-Type": "image/gif"})[0] == 422
    assert jcall(server, "PUT", "/catalog/no-asset-yet", {"name": "x"})[0] == 404
    # seed entries cannot be deleted, but can be edited (shadowed in the user root)
    assert jcall(server, "DELETE", "/catalog/rain-window")[0] == 409
    status, _, body = jcall(server, "PUT", "/catalog/rain-window", {"tags": ["rain", "edited"]})
    assert status == 200 and body["origin"] == "user" and "edited" in body["tags"]
    assert set(body["assets"]) == {"m4", "s3"}
    assert jcall(server, "DELETE", "/catalog/rain-window")[0] == 200  # the shadow goes
    assert jcall(server, "GET", "/catalog/rain-window")[2]["origin"] == "seed"


def test_catalog_s3_only_upload(server):
    status, _, body = jcall(server, "PUT", "/catalog/square-only.gif", _tiny_gif((64, 64)),
                            {"Content-Type": "image/gif"})
    assert status == 200 and set(body["item"]["assets"]) == {"s3"}
    assert not any(s["name"] == "square-only" for s in jcall(server, "GET", "/p/m4/shows")[2]["shows"])
    assert jcall(server, "POST", "/p/m4/show", {"kind": "catalog", "name": "square-only",
                                                 "wait": 0})[0] == 400
    assert jcall(server, "DELETE", "/catalog/square-only")[0] == 200


# ---- stream kind: live frames to a fake frame port ---------------------------

class FakeFramePort:
    """The S3's :5001 as the firmware presents it: a listener that reads
    MAGIC-framed RGB565 frames. Counts frames; nothing else."""

    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.frames = 0
        self.bytes = 0
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._serve, daemon=True)
        self.t.start()

    def _serve(self):
        self.srv.settimeout(0.2)
        conn = None
        while not self.stop.is_set():
            try:
                conn, _ = self.srv.accept()
                break
            except socket.timeout:
                continue
        if conn is None:
            return
        conn.settimeout(0.2)
        buf = b""
        magic = srv_mod.geometry.MAGIC
        while not self.stop.is_set():
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            self.bytes += len(chunk)
            buf += chunk
            while True:
                i = buf.find(magic)
                if i < 0 or len(buf) < i + 8:
                    buf = buf[-3:] if i < 0 else buf[i:]
                    break
                n = int.from_bytes(buf[i + 4:i + 6], "little")
                if len(buf) < i + 8 + n:
                    buf = buf[i:]
                    break
                self.frames += 1
                buf = buf[i + 8 + n:]
        conn.close()

    def close(self):
        self.stop.set()
        self.t.join(timeout=2)
        self.srv.close()


srv_mod = None


@pytest.fixture
def frame_port(server, monkeypatch):
    global srv_mod
    srv_mod = server.mod
    port = FakeFramePort()
    panel = server.mod.PANEL_INDEX["s3"]
    monkeypatch.setattr(panel, "stream_host", "127.0.0.1")
    monkeypatch.setattr(server.mod.geometry, "STREAM_PORT", port.port)
    yield port
    server.bakery.stores["s3"].streamer.stop()
    port.close()


def test_stream_show_sends_frames_and_stop_returns(server, frame_port):
    shows = jcall(server, "GET", "/p/s3/shows")[2]["shows"]
    assert any(s["kind"] == "stream" and s["name"] == "particles" for s in shows)
    assert any(s["kind"] == "stream" and s["name"] == "stop" for s in shows)

    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "stream", "name": "sweep", "knobs": {"fps": 30, "cap": 0.5},
                             "wait": 5})
    assert status == 200, body
    assert body["landed"] and body["stream"]["sent"] >= 10
    assert body["knobs"] == {"fps": 30.0, "cap": 0.5}
    st = jcall(server, "GET", "/p/s3/status")[2]
    assert st["now"]["kind"] == "stream" and st["now"]["name"] == "sweep"
    assert st["stream"]["connected"] is True
    hdrs = call(server, "GET", "/p/s3/now.gif")[1]
    assert hdrs["X-Now"] == "stream sweep"
    time.sleep(0.5)
    assert frame_port.frames >= 10
    # one frame is header + 64*64*2 bytes
    assert frame_port.bytes >= frame_port.frames * (8 + 64 * 64 * 2) * 0.9

    # another stream replaces it; a non-stream show stops it
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "stream", "name": "text", "knobs": {"text": "hi"}, "wait": 5})
    assert status == 200 and body["stream"]["name"] == "text"
    status, _, body = jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "stop"})
    assert status == 200 and body["stopped"]["name"] == "text"
    assert jcall(server, "GET", "/p/s3/status")[2]["stream"] is None
    assert jcall(server, "GET", "/p/s3/status")[2]["now"]["kind"] != "stream"


def test_stream_validation_and_no_listener(server, frame_port):
    for bad in ({"kind": "stream", "name": "disco"},
                {"kind": "stream", "name": "text"},                      # needs text
                {"kind": "stream", "name": "plasma", "knobs": {"fps": "x"}},
                {"kind": "stream", "name": "plasma", "knobs": {"nope": 1}}):
        assert jcall(server, "POST", "/p/s3/show", bad)[0] == 400, bad
    # the M4 has no frame port
    assert jcall(server, "POST", "/p/m4/show", {"kind": "stream", "name": "plasma"})[0] == 400
    assert not any(s["kind"] == "stream" for s in jcall(server, "GET", "/p/m4/shows")[2]["shows"])
    # nobody listening: 409, nothing left running
    frame_port.close()
    status, _, body = jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "plasma"})
    assert status == 409, body
    assert jcall(server, "GET", "/p/s3/status")[2]["stream"] is None
