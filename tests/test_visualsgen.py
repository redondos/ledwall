"""Contract tests for visualsgen/server.py against a fake board.

The server runs in-process on a loopback port with a temp data dir. The
"board" is a raw socket speaking what boards/matrixportal-s3/code.py speaks:
GET /p/<panel>/stream with If-None-Match and X-Slots, then reading line
events (PING / NEW <etag> / CTL <words> / BYE). These pin the protocol both
sides depend on; the 0.4.0 smoke scripts lived in a shell history before.
"""
import ast
import importlib.util
import io
import json
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from datetime import date, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from PIL import Image, ImageSequence

from ledwall.firmware import m4_bundle, strip_source

ROOT = Path(__file__).resolve().parent.parent
SLOTS = "*black:0:black server:1:server gif:2:rain fx:7:aurora fx:8:gray_scott"
# Stands in for mpy-cross output in the test firmware directory: the real one
# needs the board's compiler (visualsgen/Dockerfile). Same magic, odd length,
# so the last base64 line of the bundle is a partial group.
FAKE_MPY = b"C\x06\x00\x1f" + bytes(range(256)) * 8 + b"\x07\x07\x07"


def _load_server():
    spec = importlib.util.spec_from_file_location(
        "visualsgen_server", ROOT / "visualsgen" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeFlash:
    """What `BoardWeb` does, in a dict: the board's /fx directory."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.refuse = None  # set to a BoardWebError to simulate a board saying no

    def write(self, path, data):
        if self.refuse:
            raise self.refuse
        existed = path in self.files
        self.files[path] = data
        return "replaced" if existed else "created"

    def read(self, path):
        return self.files[path]

    def delete(self, path):
        self.files.pop(path, None)

    def list_fx(self):
        return sorted(p.split("/")[-1] for p in self.files)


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
    srv.Handler.scripts = srv.LiveLibrary(srv.live.SEED_LIVE_DIR, data / "live",
                                          srv.PANEL_INDEX["s3"].geo)
    srv.Handler.scripts.load()
    # The writable half of fx/, with a board that lives in memory: the HTTP
    # half of the push is pinned in tests/test_boardweb.py against a real
    # web-workflow server, so here the board is a dict and what is under test
    # is the gate in front of it.
    srv.fxsim.SEARCH_DIRS = [srv.fxsim.FX_DIR, data / "fx"]
    flash = FakeFlash()
    srv.Handler.effects = srv.FxLibrary(srv.fxsim.FX_DIR, data / "fx",
                                        srv.Handler.fx, lambda: flash)
    srv.Handler.scenes = srv.Scenes(data / "scenes.json")
    srv.Handler.scenes.load()
    srv.Handler.provenance = srv.Provenance(data / "provenance.json")
    srv.Handler.provenance.load()
    # Slot installs count as flash writes, as in main(); the sampler it
    # returns is not started: the tests build and tick their own.
    srv.wire_history(bakery.stores, srv.Handler.catalog, srv.Handler.fx,
                     srv.Handler.scripts, srv.Handler.provenance)
    for panel in srv.PANELS:
        store = bakery.stores[panel.id]
        runner = srv.SceneRunner(
            store, data / panel.id / "scene.json",
            lambda spec, wait, stop, _s=store: srv.run_show(_s, spec, wait,
                                                            srv.Handler.catalog,
                                                            srv.Handler.scripts,
                                                            srv.Handler.fx, stop),
            lambda spec, _s=store: srv.resolve_step(_s, spec, srv.Handler.catalog),
            lambda cfg, avoid, _p=panel: srv.random_scene(_p, cfg, srv.Handler.fx,
                                                          srv.Handler.catalog,
                                                          srv.Handler.scripts, avoid))
        bakery.runners[panel.id] = runner
        store.scene_runner = runner
    # Schedules as in main(), with the clock not started: tests call tick().
    srv.Handler.schedules = srv.Schedules(data / "schedules.json", act=srv.schedule_act)
    # The firmware directory as the image has it: the repo's boards/ plus the
    # M4's compiled program, which only the Dockerfile builds (it needs the
    # board's own mpy-cross). Stand-in bytes are enough for the routes.
    fwdir = tmp_path_factory.mktemp("firmware")
    for board_dir in ("matrixportal-m4", "matrixportal-s3"):
        (fwdir / board_dir).mkdir()
        shutil.copy(ROOT / "boards" / board_dir / "code.py", fwdir / board_dir / "code.py")
    (fwdir / "matrixportal-m4" / "m4app.mpy").write_bytes(FAKE_MPY)
    srv.FIRMWARE_ROOT = fwdir
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    httpd.daemon_threads = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    yield type("S", (), {"mod": srv, "base": base, "port": httpd.server_address[1],
                         "presets_path": data / "presets.json",
                         "bakery": bakery, "flash": flash})
    httpd.shutdown()
    httpd.server_close()
    srv.fxsim.SEARCH_DIRS = [srv.fxsim.FX_DIR]  # a module-global; leave it as found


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

    def __init__(self, server, panel="s3", etag=None, slots=SLOTS, knobs=None,
                 firmware=None, fw_error=None, slot_error=None, gif_error=None,
                 dim=None, boot=None):
        self.sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
        req = (f"GET /p/{panel}/stream HTTP/1.1\r\nHost: x\r\n"
               f"X-Flash-Free: 2000000\r\n")
        # slots=None is the M4: it holds the stream and never reports slots,
        # which is also how the server knows it has no control channel.
        if slots is not None:
            req += f"X-Slots: {slots}\r\n"
        if knobs is not None:  # the S3 sends it always, empty after a reboot
            req += f"X-Knobs: {knobs}\r\n"
        if dim is not None:  # the level it runs at; 1.00 after every reboot
            req += f"X-Dim: {dim}\r\n"
        if fw_error is not None:  # why its last self-update did not install
            req += f"X-Firmware-Error: {fw_error}\r\n"
        if slot_error is not None:  # why its last pull or drop did not take
            req += f"X-Slot-Error: {slot_error}\r\n"
        if gif_error is not None:  # why its last gif would not open
            req += f"X-Gif-Error: {gif_error}\r\n"
        if firmware is not None:  # the ETag of the code.py it self-installed
            req += f"X-Firmware: {firmware}\r\n"
        if boot is not None:  # why this run started, last crash (issue #30)
            req += f"X-Boot: {boot}\r\n"
        if etag:
            req += f"If-None-Match: {etag}\r\n"
        self.sock.sendall((req + "\r\n").encode())
        self.rf = self.sock.makefile("rb")
        self.status = int(self.rf.readline().split()[1])
        while self.rf.readline() not in (b"\r\n", b""):
            pass

    def line(self, timeout=10):
        """The next event line, skipping `PING` as the firmware does: the
        hold pings every STREAM_PING_S of idle (0.5 s here), so any wait
        longer than that would otherwise read a keep-alive first. `timeout`
        bounds the whole wait; "" is the server closing."""
        deadline = time.monotonic() + timeout
        while True:
            line = self.raw_line(max(0.01, deadline - time.monotonic()))
            if line != "PING":
                return line

    def raw_line(self, timeout=10):
        """The next line as sent, keep-alives included."""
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
    # The S3 is listed first, and /status follows the same order.
    assert [p["panel"] for p in body["panels"]] == ["s3", "m4"]
    assert list(jcall(server, "GET", "/status")[2]["panels"]) == ["s3", "m4"]


@pytest.fixture
def as_browser(server, tmp_path, monkeypatch):
    """Requests arrive as a browser through the ingress, not over loopback
    (which the server reads as kubectl port-forward, and so the owner)."""
    mod = server.mod
    pw = tmp_path / "ledwall-admin"
    pw.write_text("hunter2\n")
    monkeypatch.setattr(mod, "OWNER_PASSWORD_FILE", str(pw))
    monkeypatch.setattr(mod, "OWNER_FAIL_DELAY_S", 0)
    monkeypatch.setattr(mod, "caller_of", lambda address, headers: {
        "address": address, "channel": "web", "namespace": "ingress"})
    return pw


def test_guest_may_play_but_not_manage(server, as_browser):
    assert jcall(server, "GET", "/owner")[2] == {"owner": False, "via": None, "configured": True}
    for method, path, body in (("PUT", "/site", {"lat": 91, "lon": 0}),
                               ("DELETE", "/p/s3/gifs/anything", None),
                               ("POST", "/p/s3/gifs", {}),
                               ("PUT", "/scenes/x", {"steps": []}),
                               ("POST", "/p/s3/reboot", {})):
        status, _, said = jcall(server, method, path, body)
        assert status == 403 and said["error"].startswith("owner only"), (method, path)
    # A guest write reaches its handler (400: the body is wrong, not the caller),
    # and a bad body changes nothing on the shared server.
    for leaf in ("ctl", "knob", "show", "power"):
        assert jcall(server, "POST", f"/p/s3/{leaf}", [])[0] == 400, leaf
    assert jcall(server, "PUT", "/p/s3/brightness", {})[0] == 400


def test_owner_signs_in_and_out(server, as_browser):
    assert jcall(server, "POST", "/owner", {"password": "nope"})[0] == 403
    status, hdrs, said = jcall(server, "POST", "/owner", {"password": "hunter2"})
    assert status == 200 and said["via"] == "cookie"
    cookie = hdrs["Set-Cookie"].split(";")[0]
    assert "HttpOnly" in hdrs["Set-Cookie"] and "SameSite=Strict" in hdrs["Set-Cookie"]
    signed = {"Cookie": cookie}
    assert jcall(server, "GET", "/owner", headers=signed)[2]["owner"] is True
    # Past the gate: the handler judges the body (out of range, so nothing is kept).
    assert jcall(server, "PUT", "/site", {"lat": 91, "lon": 0}, signed)[0] == 400
    # A forged or stale token is a guest's.
    assert jcall(server, "PUT", "/site", {"lat": 1, "lon": 1},
                 {"Cookie": cookie[:-4] + "0000"})[0] == 403
    # Changing the password signs every browser out.
    as_browser.write_text("correct horse\n")
    assert jcall(server, "GET", "/owner", headers=signed)[2]["owner"] is False
    status, hdrs, _ = jcall(server, "DELETE", "/owner")
    assert status == 200 and "Max-Age=0" in hdrs["Set-Cookie"]


def test_no_password_file_means_no_web_owner(server, as_browser):
    as_browser.unlink()
    assert jcall(server, "GET", "/owner")[2]["configured"] is False
    assert jcall(server, "POST", "/owner", {"password": ""})[0] == 503
    assert jcall(server, "PUT", "/site", {"lat": 1, "lon": 1})[0] == 403


def test_port_forward_is_the_owner(server):
    # The fixture's own loopback client: someone at a kubeconfig.
    assert jcall(server, "GET", "/owner")[2]["via"] == "port-forward"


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


def test_reused_pattern_show_still_requires_server_landing(server):
    params = {"test": "fire", "seconds": 0.4, "fps": 10}
    assert jcall(server, "POST", "/p/s3/pattern", params)[0] == 200
    store = server.bakery.stores["s3"]
    snap = store.snapshot
    assert call(server, "GET", "/p/s3/current.gif",
                headers={"X-Flash-Free": "2000000"})[0] == 200
    board = s3_board(server, slots=FX_SLOTS)
    show = {"kind": "pattern", "name": "fire",
            "knobs": {"seconds": 0.4, "fps": 10}, "wait": 0}
    try:
        status, _, body = jcall(server, "POST", "/p/s3/show", show)
        assert status == 202 and body["landed"] is False, body
        assert body["queued"] == ["server"] and board.line() == "CTL server"
        assert store.snapshot is snap
        drop(board, server)
        board = s3_board(server, slots=(
            "black:0:black *server:1:server gif:2:rain fx:7:aurora fx:8:gray_scott"))
        status, _, body = jcall(server, "POST", "/p/s3/show", show)
        assert status == 200 and body["landed"] is True, body
        assert store.snapshot is snap and "queued" not in body
    finally:
        drop(board, server)
        _drain_ctl(server, "s3")


@pytest.mark.parametrize("fps", [True, 10.5, "10", 4, 51])
def test_pattern_fps_refuses_nonintegral_or_out_of_range_values(server, fps):
    status, _, body = jcall(server, "POST", "/p/s3/pattern",
                            {"test": "fire", "fps": fps})
    assert status == 400 and "fps" in body["error"]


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


def test_pattern_shows_reuse_current_fire_asset(server, monkeypatch):
    """A stochastic show keeps its actual bytes; explicit bakes still render."""
    store = server.bakery.stores["s3"]
    renders = []
    export = server.mod.gen.export_gif

    def observed_export(*args, **kwargs):
        renders.append((args, kwargs))
        return export(*args, **kwargs)

    monkeypatch.setattr(server.mod.gen, "export_gif", observed_export)
    params = {"test": "fire", "seconds": 0.4, "fps": 10}
    status, _, first = jcall(server, "POST", "/p/s3/pattern", params)
    assert status == 200, first
    first_snapshot = store.snapshot
    status, headers, data = call(server, "GET", "/p/s3/current.gif")
    assert status == 200 and data == first_snapshot.data
    show = {"kind": "pattern", "name": "fire",
            "knobs": {"seconds": 0.4, "fps": 10, "text": "  "}, "wait": 0}
    try:
        for _ in range(2):
            status, _, shown = jcall(server, "POST", "/p/s3/show", show)
            assert status in (200, 202), shown
            assert shown["etag"] == headers["ETag"] == first["etag"]
            assert store.snapshot is first_snapshot
            assert call(server, "GET", "/p/s3/current.gif")[2] == data
            assert call(server, "GET", "/p/s3/current.gif",
                        headers={"If-None-Match": first["etag"]})[0] == 304
        assert len(renders) == 1

        # A changed device report is authoritative even for an already baked loop.
        with monkeypatch.context() as capacity:
            capacity.setattr(store, "device",
                             {"flash_free": server.mod.FLASH_MARGIN + len(data) - 1})
            status, _, rejected = jcall(server, "POST", "/p/s3/show", show)
            assert status == 413 and "installable capacity" in rejected["error"]
        assert len(renders) == 1 and store.snapshot is first_snapshot

        status, _, refreshed = jcall(server, "POST", "/p/s3/pattern", params)
        assert status == 200, refreshed
        refreshed_snapshot = store.snapshot
        assert len(renders) == 2 and refreshed_snapshot is not first_snapshot
        assert jcall(server, "POST", "/p/s3/show", show)[0] in (200, 202)
        assert len(renders) == 2 and store.snapshot is refreshed_snapshot
    finally:
        _drain_ctl(server, "s3")


@pytest.mark.parametrize("changed", [
    {"test": "plasma"}, {"text": "hello"}, {"bg": "sweep"},
    {"seconds": 0.6}, {"fps": 20}, {"colors": 16},
])
def test_pattern_show_reuse_invalidates_changed_inputs(server, tmp_path, monkeypatch, changed):
    mod = server.mod
    store = mod.Store(mod.PANEL_INDEX["s3"], tmp_path, threading.Lock())
    store.load()
    renders = []
    data = _tiny_gif((64, 64))

    def render(path, *args, **kwargs):
        renders.append((args, kwargs))
        Path(path).write_bytes(data)

    monkeypatch.setattr(mod.gen, "export_gif", render)
    params, _ = mod.parse_pattern_request(
        json.dumps({"test": "fire", "seconds": 0.4, "fps": 10}).encode(), scoped=True)
    first = store.bake(params, reuse=True)
    different = store.bake({**params, **changed}, reuse=True)
    again = store.bake(params, reuse=True)
    # Equal renderer output must not hide an incorrect cache-key or stale reuse.
    assert first.data == different.data == again.data == data
    assert first is not different and first is not again and different is not again
    assert len(renders) == 3


@pytest.mark.parametrize("publication", ["upload", "publish"])
def test_pattern_show_reuse_invalidates_intervening_publication(
        server, tmp_path, monkeypatch, publication):
    mod = server.mod
    store = mod.Store(mod.PANEL_INDEX["s3"], tmp_path, threading.Lock())
    store.load()
    renders = []
    data = _tiny_gif((64, 64))

    def render(path, *args, **kwargs):
        renders.append((args, kwargs))
        Path(path).write_bytes(data)

    monkeypatch.setattr(mod.gen, "export_gif", render)
    params, _ = mod.parse_pattern_request(b'{"test":"fire"}', scoped=True)
    first = store.bake(params, reuse=True)
    if publication == "upload":
        intervening = store.upload(data)
    else:
        intervening = store.publish(data, "catalog:test", first.seconds)
    again = store.bake(params, reuse=True)
    assert again is not first and again is not intervening
    assert again.data == first.data == intervening.data == data
    assert again.source == "pattern:fire" and len(renders) == 2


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
        assert board.raw_line(timeout=3) == "PING"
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


# A minimal effect that satisfies the fx contract: a diagonal band sweeping
# over a palette whose index 0 is true black.
GOOD_FX = b'''"""Band: a lit diagonal sweeping over black.

    Notes for the tune sheet: the band is one compare per frame against a
    precomputed x+y grid, which is the cheapest moving thing that is still an
    effect.
    """
from ulab import numpy as np

SIZE = 32
FPS = 10
WIDTH = 6
KNOBS = {"WIDTH": (2, 16, 1, "frame", "band thickness in cells")}

def palette(pal):
    for i in range(256):
        pal[i] = (i << 16) | (i << 8) | i
    pal[0] = 0x000000

class State:
    def __init__(self, size):
        self.size = size
        self.d = np.zeros((size, size))
        for y in range(size):
            for x in range(size):
                self.d[y, x] = x + y
        self.t = 0

    def frame(self):
        self.t = (self.t + 1) % (2 * self.size)
        near = (self.d - self.t) ** 2 < WIDTH * WIDTH
        return np.array(near * 200, dtype=np.uint8)

def start(size):
    return State(size)
'''


def test_pushing_an_effect_validates_it_then_writes_it_to_the_board(server):
    """`PUT /fx/<name>.py` is the only path that writes to hardware: it must
    render here before it reaches flash, and the board's copy is the proof."""
    status, _, body = call(server, "PUT", "/fx/band.py", GOOD_FX,
                           {"Content-Type": "text/x-python"})
    body = json.loads(body)
    assert status == 200, body
    assert body["board"] == "created" and body["origin"] == "user"
    assert body["checks"]["size"] == 32 and body["checks"]["moving"] >= 0.9
    assert 1.0 <= body["checks"]["mean_lum"] <= 85.0
    # on the board, byte for byte
    assert server.flash.files["fx/band.py"] == GOOD_FX
    # and in everything the UI reads
    cat = jcall(server, "GET", "/fx")[2]["fx"]
    assert cat["band"]["origin"] == "user" and cat["aurora"]["origin"] == "seed"
    assert cat["band"]["notes"].startswith("Notes for the tune sheet")
    assert call(server, "GET", "/fx/band.py")[2] == GOOD_FX
    assert call(server, "GET", "/fx/band/preview.gif")[0] == 200
    # a second push replaces rather than duplicates
    assert json.loads(call(server, "PUT", "/fx/band.py", GOOD_FX,
                           {"Content-Type": "text/x-python"})[2])["board"] == "replaced"
    # and DELETE takes it off the board as well as off the PVC
    assert jcall(server, "DELETE", "/fx/band")[0] == 200
    assert "fx/band.py" not in server.flash.files
    assert "band" not in jcall(server, "GET", "/fx")[2]["fx"]


def test_an_effect_that_breaks_a_rule_never_reaches_the_board(server):
    """Each rejection names the rule, and leaves the board untouched — the
    expensive half of this feature is refusing to write."""
    before = dict(server.flash.files)

    blank = GOOD_FX.replace(b"near * 200", b"near * 0")
    status, _, body = call(server, "PUT", "/fx/blank.py", blank,
                           {"Content-Type": "text/x-python"})
    assert status == 422 and b"mean luminance" in body

    still = GOOD_FX.replace(b"self.t = (self.t + 1) % (2 * self.size)", b"self.t = 8")
    status, _, body = call(server, "PUT", "/fx/still.py", still,
                           {"Content-Type": "text/x-python"})
    assert status == 422 and b"frames differ" in body

    glaring = GOOD_FX.replace(b"pal[0] = 0x000000", b"pal[0] = 0x202020")
    status, _, body = call(server, "PUT", "/fx/glaring.py", glaring,
                           {"Content-Type": "text/x-python"})
    assert status == 422 and b"exactly black" in body

    broken = b'"""Broken."""\nSIZE = 32\nFPS = 1\n'  # no palette/start
    assert call(server, "PUT", "/fx/broken.py", broken,
                {"Content-Type": "text/x-python"})[0] == 422

    odd_size = GOOD_FX.replace(b"SIZE = 32", b"SIZE = 30")
    status, _, body = call(server, "PUT", "/fx/oddsize.py", odd_size,
                           {"Content-Type": "text/x-python"})
    assert status == 422 and b"dividing 64" in body

    # a warm-up no bake could run: refused at push, not at the first slot bake
    sleepy = GOOD_FX.replace(b"SIZE = 32", b"SIZE = 32\nWARMUP_S = 600")
    status, _, body = call(server, "PUT", "/fx/sleepy.py", sleepy,
                           {"Content-Type": "text/x-python"})
    assert status == 422 and b"WARMUP_S" in body

    # a slider whose bottom end divides by zero: the board range-checks the
    # uint8 conversion, so this has to fail here, not on the panel
    bad_knob = GOOD_FX.replace(b"< WIDTH * WIDTH", b"< 12 / (WIDTH - 2)")
    status, _, body = call(server, "PUT", "/fx/badknob.py", bad_knob,
                           {"Content-Type": "text/x-python"})
    assert status == 422 and b"WIDTH=2" in body and b"slider" in body

    assert call(server, "PUT", "/fx/Band-2.py", GOOD_FX,
                {"Content-Type": "text/x-python"})[0] == 400      # not a module name
    assert call(server, "PUT", "/fx/aurora.py", GOOD_FX,
                {"Content-Type": "text/x-python"})[0] == 409      # seed, in the image
    assert jcall(server, "DELETE", "/fx/aurora")[0] == 409
    assert jcall(server, "DELETE", "/fx/nothing")[0] == 404
    assert server.flash.files == before


def test_a_board_that_refuses_the_write_is_a_502_and_changes_nothing(server):
    """A flash write that fails must not leave the server listing an effect
    the panel has never seen: the board goes first for exactly this reason."""
    server.flash.refuse = server.mod.boardweb.BoardWebError(
        409, "USB is active and preventing filesystem modification")
    try:
        status, _, body = call(server, "PUT", "/fx/nope.py", GOOD_FX,
                               {"Content-Type": "text/x-python"})
        assert status == 502 and b"USB is active" in body
    finally:
        server.flash.refuse = None
    assert "nope" not in jcall(server, "GET", "/fx")[2]["fx"]
    assert call(server, "GET", "/fx/nope.py")[0] == 404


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


def test_brightness_is_kept_sent_and_put_back_after_a_reboot(server):
    """A board's brightness is the user's choice and only theirs: stored even
    while the board is away, sent the moment it holds its stream, sent again
    when it comes back from a reboot at 1.00, never sent to firmware that
    cannot take it; a schedule rule sets it like the control does; and the
    frames the server streams are scaled by it, dark ones included."""
    from ledwall.sink.frame import rgb888_to_frame
    st = lambda: jcall(server, "GET", "/p/s3/status")[2]  # noqa: E731
    put = lambda level: jcall(server, "PUT", "/p/s3/brightness", {"level": level})  # noqa: E731
    etag = current_etag(server)
    store = server.bakery.stores["s3"]
    try:
        status, _, body = jcall(server, "GET", "/p/s3/brightness")
        assert status == 200 and body["level"] == 1.0 and body["board"] is None
        for bad in (0, 0.01, 1.5, "0.3", True, None):
            assert put(bad)[0] == 400, bad
        assert jcall(server, "PUT", "/p/s3/brightness", {})[0] == 400

        # away: kept, nothing to send, and the answer says when it will go
        status, _, body = put(0.3)
        assert status == 200 and body["level"] == 0.3 and body["queued"] is False
        assert "when it connects" in body["note"]
        assert st()["brightness"] == {"level": 0.3, "board": None}

        # back from a reboot at 1.00: the chosen level goes straight down
        board = FakeBoard(server, etag=etag, knobs="", dim="1.00")
        try:
            assert board.line() == "CTL dim 0.30"
            assert st()["brightness"] == {"level": 0.3, "board": 0.3}
            status, _, body = put(0.556)
            assert body["level"] == 0.56 and body["queued"] is True
            assert board.line() == "CTL dim 0.56"
            assert put(0.56)[2]["queued"] is False  # same level: no line
            assert put(0.8)[2]["queued"] is True
            assert board.line() == "CTL dim 0.80"  # nothing came between

            # rebooted again while its old hold is still open on our side
            # (a reboot sends no FIN): the new connection gets the line, not
            # the ghost — live on the first 0.27.0 update the ghost drained
            # it and the board sat at 1.00 with the server reading 0.30
            fresh = FakeBoard(server, etag=etag, knobs="", dim="1.00")
            try:
                assert fresh.line() == "CTL dim 0.80"
            finally:
                fresh.close()
        finally:
            board.close()
        assert wait_for(lambda: st()["streams"] == 0)

        # a board already at the level is left alone
        board = FakeBoard(server, etag=etag, knobs="", dim="0.80")
        try:
            assert wait_for(lambda: st()["streams"] == 1)
            assert board.raw_line(timeout=1.5) == "PING"
        finally:
            board.close()
        assert wait_for(lambda: st()["streams"] == 0)

        # firmware without X-Dim (older, or rolled back) cannot dim what it
        # draws: the server forgets the board's level and never sends `dim`
        board = FakeBoard(server, etag=etag, knobs="")
        try:
            assert wait_for(lambda: st()["streams"] == 1)
            status, _, body = put(0.4)
            assert body["queued"] is False and body["board"] is None
            assert "firmware" in body["note"]
            assert board.raw_line(timeout=1.5) == "PING"
        finally:
            board.close()
        assert wait_for(lambda: st()["streams"] == 0)

        # a restart keeps a dimmed wall dim
        again = server.mod.Store(store.panel, store.dir, threading.Lock())
        again.load()
        assert again.brightness == 0.4 and again.streamer.brightness == 0.4

        # a rule is the same control on a clock
        rule = {"label": "night", "panel": "s3", "when": {"time": "21:00"},
                "action": {"brightness": 0.3}}
        assert jcall(server, "POST", "/schedules",
                     {**rule, "action": {"brightness": 0}})[0] == 400
        status, _, body = jcall(server, "POST", "/schedules", rule)
        assert status == 201, body
        rid = body["rule"]["id"]
        try:
            assert st()["schedule"]["next"]["action"] == {"brightness": 0.3}
            status, _, body = jcall(server, "POST", f"/schedules/{rid}/run")
            assert status == 200 and body["rule"]["last"]["result"] == "ok"
            assert "brightness 30%" in body["rule"]["last"]["detail"]
            assert st()["brightness"]["level"] == 0.3
        finally:
            assert jcall(server, "DELETE", f"/schedules/{rid}")[0] == 200

        # streamed frames: a straight scale, unlike `cap`, which leaves a
        # dark frame alone; a white pixel at 0.3 is 76 of 255 before RGB565
        geo = server.mod.PANEL_INDEX["s3"].geo
        dark = np.full((geo.height, geo.width, 3), 40, np.uint8).tobytes()
        white = np.full((geo.height, geo.width, 3), 255, np.uint8).tobytes()
        assert rgb888_to_frame(dark, geo, 0.5)[0] == rgb888_to_frame(dark, geo)[0]
        assert rgb888_to_frame(dark, geo, 1.0, 0.3)[0] != rgb888_to_frame(dark, geo)[0]
        px = np.frombuffer(rgb888_to_frame(white, geo, 1.0, 0.3)[0], "<u2")
        assert set(px.tolist()) == {((76 >> 3) << 11) | ((76 >> 2) << 5) | (76 >> 3)}
    finally:
        put(1.0)


# GOOD_FX with a text knob, a choice and an event: what lips needs to be
# sequenced (a gesture fired by name, a sequence typed as text).
GESTURE_FX = GOOD_FX.replace(
    b'WIDTH = 6\nKNOBS = {"WIDTH": (2, 16, 1, "frame", "band thickness in cells")}',
    b'WIDTH = 6\nWORDS = "kiss:2"\nMOOD = "calm"\n'
    b'KNOBS = {"WIDTH": (2, 16, 1, "frame", "band thickness in cells"),\n'
    b'         "WORDS": (24, "str", "a sequence"),\n'
    b'         "MOOD": (("calm", "wild"), "enum", "how it moves"),\n'
    b'         "WAVE": (("left", "right"), "event", "wave once")}'
).replace(
    b"        self.t = 0\n",
    b"        self.t = 0\n        self.fired = 0\n\n"
    b"    def event(self, key, value):\n        self.fired += 1\n        self.t = 0\n",
)


def test_text_choice_and_event_knobs_travel_as_set_and_fire(server):
    """Text rides as the rest of a `set` line and comes back percent-encoded
    in X-Knobs; an event goes out as `fire` every time, the same value
    included, and never enters the mirror; a show sends it after the switch."""
    status, _, body = call(server, "PUT", "/fx/gesture.py", GESTURE_FX,
                           {"Content-Type": "text/x-python"})
    assert status == 200, body
    etag = current_etag(server)
    board = FakeBoard(server, etag=etag, slots=SLOTS + " fx:9:gesture",
                      knobs="gesture.WORDS=hi%20there%25 gesture.MOOD=wild gesture.N=007")
    st = lambda: jcall(server, "GET", "/p/s3/status")[2]  # noqa: E731
    try:
        assert wait_for(lambda: st()["streams"] == 1)
        assert st()["knobs"]["gesture"] == {"WORDS": "hi there%", "MOOD": "wild", "N": "007"}

        status, _, body = jcall(server, "POST", "/p/s3/knob",
                                {"fx": "gesture", "knob": "WORDS", "value": "  kiss:2 bite  "})
        assert status == 202, body
        assert body["value"] == "kiss:2 bite"
        assert board.line() == "CTL set gesture WORDS kiss:2 bite"
        assert st()["knobs"]["gesture"]["WORDS"] == "kiss:2 bite"

        for _ in range(2):
            status, _, body = jcall(server, "POST", "/p/s3/knob",
                                    {"fx": "gesture", "knob": "WAVE", "value": "left"})
            assert status == 202 and body["fired"] is True, body
            assert board.line() == "CTL fire gesture WAVE left"
        assert "WAVE" not in st()["knobs"]["gesture"]

        for bad in ({"fx": "gesture", "knob": "WORDS", "value": "h\u00e9llo"},
                    {"fx": "gesture", "knob": "WORDS", "value": "x" * 25},
                    {"fx": "gesture", "knob": "MOOD", "value": "sleepy"},
                    {"fx": "gesture", "knob": "WAVE", "value": "up"}):
            status, _, body = jcall(server, "POST", "/p/s3/knob", bad)
            assert status == 400, (bad, body)

        status, _, body = jcall(server, "POST", "/p/s3/show",
                                {"kind": "fx", "name": "gesture", "wait": 0,
                                 "knobs": {"WAVE": "right", "WORDS": "a b", "MOOD": "calm"}})
        assert status == 202, body
        assert body["queued"] == ["set gesture WORDS a b", "set gesture MOOD calm",
                                  "fx gesture", "fire gesture WAVE right"]
        assert [board.line() for _ in range(4)] == ["CTL " + q for q in body["queued"]]
        assert "WAVE" not in st()["knobs"]["gesture"]
    finally:
        board.close()
        assert jcall(server, "DELETE", "/fx/gesture")[0] == 200
    assert wait_for(lambda: st()["streams"] == 0)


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


def _forget_board(server, panel):
    """No report since the server started: what a restart looks like."""
    store = server.bakery.stores[panel]
    with store.change:
        store.slots = None


def _drain_ctl(server, panel):
    """The board would take queued lines on its next hold; none comes here."""
    store = server.bakery.stores[panel]
    with store.change:
        lines, store.ctl_queue[:] = list(store.ctl_queue), []
    return lines


def test_show_pattern_lands_on_the_device_fetch(server):
    """A pattern show bakes, then counts as landed when the *device* (the
    request carrying X-Flash-Free) downloads the new etag — for a board that
    has not reported slots since the server started. The `server` switch is
    still queued for its next hold."""
    _forget_board(server, "m4")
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
    assert body["evidence"]["slots_reported_since"] is False
    assert body["queued"] == ["server"] and _drain_ctl(server, "m4") == ["server"]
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
    _forget_board(server, "s3")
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
    assert _drain_ctl(server, "s3") == ["server"]
    st = jcall(server, "GET", "/p/s3/status")[2]
    assert st["source"] == "catalog:rain-window" and st["etag"] == body["etag"]
    shows = jcall(server, "GET", "/p/s3/shows")[2]["shows"]
    srv_entry = next(s for s in shows if s["kind"] == "server")
    assert srv_entry["catalog_id"] == "rain-window"
    assert jcall(server, "POST", "/p/s3/show",
                 {"kind": "catalog", "name": "nope", "wait": 0})[0] == 400


def _bake_on_fx_board(server, switches, held=True):
    """A board on an effect gets a catalog show: NEW (hold closes), the device
    fetches the file, reconnects and reads `CTL server`; then it either moves
    to its server slot (switches=True) or stays on the effect. held=False: the
    board holds no stream when the show arrives (the S3 on a live script) and
    comes back a moment later."""
    out = {}
    fx_slots = slots_with_current("fx", "aurora")
    # A piece other than the one already published, so the show is a new etag.
    source = jcall(server, "GET", "/p/s3/status")[2].get("source") or ""
    name = next(i["id"] for i in jcall(server, "GET", "/catalog")[2]["items"]
                if "s3" in i["assets"] and source != f"catalog:{i['id']}")
    etag0 = call(server, "GET", "/p/s3/current.gif")[1].get("ETag")  # None before any bake
    first = FakeBoard(server, etag=etag0, slots=fx_slots)
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 1)
    if not held:
        first.close()
        assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)

    def board_acts():
        nonlocal first
        if not held:
            time.sleep(0.5)
            first = FakeBoard(server, etag=etag0, slots=fx_slots)
        new = first.line()
        out["new"] = new
        first.close()
        etag = new.split(" ", 1)[1]
        call(server, "GET", "/p/s3/current.gif", headers={"X-Flash-Free": "500000"})
        second = FakeBoard(server, etag=etag, slots=fx_slots)
        out["ctl"] = second.line()
        second.close()
        time.sleep(0.2)
        out["third"] = FakeBoard(server, etag=etag, slots=slots_with_current(
            "server", "server") if switches else fx_slots)
    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "catalog", "name": name,
                             "wait": 10 if switches else 2})
    t.join()
    return status, body, out


def test_show_catalog_on_an_effect_switches_the_board_to_its_server_slot(server):
    status, body, out = _bake_on_fx_board(server, switches=True)
    try:
        assert out["new"] == f"NEW {body['etag']}" and out["ctl"] == "CTL server"
        assert status == 200, body
        assert body["landed"] is True and body["queued"] == ["server"]
        assert body["evidence"]["current"]["kind"] == "server"
        assert body["evidence"]["fetched"]["etag"] == body["etag"]
    finally:
        out["third"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)


def test_show_catalog_with_no_stream_held_switches_when_the_board_returns(server):
    """The S3 on a live script holds no /stream; the switch waits for it."""
    status, body, out = _bake_on_fx_board(server, switches=True, held=False)
    try:
        assert out["new"] == f"NEW {body['etag']}" and out["ctl"] == "CTL server"
        assert status == 200, body
        assert body["landed"] is True and body["queued"] == ["server"]
        assert body["evidence"]["current"]["kind"] == "server"
    finally:
        out["third"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)


def test_show_catalog_fetched_but_still_on_the_effect_is_202(server):
    """The 2026-10-26 dino: the download alone is not the panel showing it."""
    status, body, out = _bake_on_fx_board(server, switches=False)
    try:
        assert out["ctl"] == "CTL server"
        assert body["evidence"]["fetched"]["etag"] == body["etag"]
        assert status == 202 and body["landed"] is False, body
        assert body["evidence"]["current"]["kind"] == "fx"
    finally:
        out["third"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)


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


# ---- /info: when and how a visual was made ------------------------------------

def test_info_records_the_writes_keeps_the_author_apart_and_forgets_on_delete(server):
    gif = _tiny_gif((64, 32))
    assert call(server, "PUT", "/catalog/info-comet.gif", gif, {"Content-Type": "image/gif"})[0] == 200
    st, _, info = jcall(server, "GET", "/info/catalog/info-comet")
    assert st == 200, info
    made = info["made"]
    # a loopback connection is kubectl port-forward: the server says so itself
    assert made["writes"] == 1 and made["created"] == made["updated"]
    assert made["created_by"]["channel"] == "port-forward"
    assert info["declared"] is None and info["origin"] == "user"
    assert set(info["facts"]["assets"]) == {"m4", "s3"}
    assert info["facts"]["assets"]["s3"]["geometry"] == "64x64" and info["facts"]["frames"] == 4

    # later writes move `updated`, never `created`
    time.sleep(1.1)
    jcall(server, "PUT", "/catalog/info-comet", {"name": "Info Comet"})
    made2 = jcall(server, "GET", "/info/catalog/info-comet")[2]["made"]
    assert made2["writes"] == 2 and made2["created"] == made["created"]
    assert made2["updated"] > made["created"]

    # what the author says is stored apart from what the server saw; null clears one field
    st, _, info = jcall(server, "PUT", "/info/catalog/info-comet",
                        {"agent": "example-agent", "model": "opus", "asked_on": "chat #visuals",
                         "prompt": "a comet crossing the panel, slowly \u2604"})
    assert st == 200, info
    said = info["declared"]
    assert said["agent"] == "example-agent" and said["prompt"].endswith("\u2604")
    assert said["by"]["channel"] == "port-forward" and said["at"]
    assert info["made"]["writes"] == 2      # declaring is not a write of the piece
    said = jcall(server, "PUT", "/info/catalog/info-comet", {"model": None})[2]["declared"]
    assert "model" not in said and said["agent"] == "example-agent"
    for bad in ({"author": "x"}, {"prompt": "x" * 8001}, {"model": 5}, {}):
        assert jcall(server, "PUT", "/info/catalog/info-comet", bad)[0] == 400, bad
    # clearing every field is the same as never having said anything
    cleared = jcall(server, "PUT", "/info/catalog/info-comet",
                    {"agent": None, "asked_on": None, "prompt": None})[2]
    assert cleared["declared"] is None and cleared["made"]["writes"] == 2
    jcall(server, "PUT", "/info/catalog/info-comet",
          {"agent": "example-agent", "prompt": "a comet crossing the panel, slowly"})

    # a preset naming it is what makes it an Apple Home input: info says which
    assert jcall(server, "PUT", "/presets/Info%20comet", {"kind": "catalog", "name": "info-comet"})[0] == 200
    assert jcall(server, "GET", "/info/catalog/info-comet")[2]["used_by"]["presets"] == ["Info comet"]
    assert jcall(server, "GET", "/info/preset/Info%20comet")[2]["made"]["writes"] == 1
    assert jcall(server, "DELETE", "/presets/Info%20comet")[0] == 200
    assert jcall(server, "GET", "/info/preset/Info%20comet")[0] == 404

    # survives a restart
    p2 = server.mod.Provenance(server.presets_path.parent / "provenance.json")
    p2.load()
    assert p2.get("catalog", "info-comet")["declared"]["agent"] == "example-agent"

    # a piece made before records were kept shows its file time instead
    server.mod.Handler.provenance.forget("catalog", "info-comet")
    info = jcall(server, "GET", "/info/catalog/info-comet")[2]
    assert info["made"] is None and info["file_time"]

    # deleting forgets it: the same id made again starts with a clean history
    jcall(server, "PUT", "/info/catalog/info-comet", {"prompt": "the old one"})
    assert jcall(server, "DELETE", "/catalog/info-comet")[0] == 200
    assert jcall(server, "GET", "/info/catalog/info-comet")[0] == 404
    call(server, "PUT", "/catalog/info-comet.gif", gif, {"Content-Type": "image/gif"})
    info = jcall(server, "GET", "/info/catalog/info-comet")[2]
    assert info["declared"] is None and info["made"]["writes"] == 1
    assert jcall(server, "DELETE", "/catalog/info-comet")[0] == 200


def test_info_for_what_ships_with_the_image(server):
    st, _, fx = jcall(server, "GET", "/info/fx/aurora")
    assert st == 200 and fx["origin"] == "seed" and fx["made"] is None and "file_time" not in fx
    assert fx["source_url"] == "/fx/aurora.py" and fx["facts"]["knobs"]
    # the author of a seed is the repo: nothing to declare here
    assert jcall(server, "PUT", "/info/fx/aurora", {"prompt": "x"})[0] == 409
    st, _, pat = jcall(server, "GET", "/info/pattern/plasma")
    assert st == 200 and pat["origin"] == "builtin"
    assert jcall(server, "PUT", "/info/pattern/plasma", {"prompt": "x"})[0] == 409
    # a seed piece's build notes are served here, and only here
    seed = next(i for i in server.mod.Handler.catalog.items
                if i["origin"] == "seed" and i["_notes"])
    info = jcall(server, "GET", "/info/catalog/" + seed["id"])[2]
    assert info["notes"] == seed["_notes"] and info["facts"]["created_date"]
    listed = jcall(server, "GET", "/catalog")[2]["items"]
    assert not any("notes" in i or "_notes" in i for i in listed)
    for path in ("/info/pattern/nope", "/info/fx/nope", "/info/bogus/x", "/info/scene/nope"):
        assert jcall(server, "GET", path)[0] == 404, path


def test_info_links_a_session_only_for_the_namespace_that_is_traced(server, monkeypatch):
    mod = server.mod
    gif = _tiny_gif((64, 32))
    assert call(server, "PUT", "/catalog/link-comet.gif", gif, {"Content-Type": "image/gif"})[0] == 200
    monkeypatch.setattr(mod, "SESSION_LINKS", mod._session_links(json.dumps(
        {"hermes": "https://langfuse.example/project/p/sessions/{session}"})))
    prov = mod.Handler.provenance
    hermes = {"channel": "agent", "namespace": "hermes", "label": "example-agent"}
    private_agent = {"channel": "agent", "namespace": "agent-reader", "label": "private-agent"}

    prov.declare("catalog", "link-comet", {"agent": "example-agent", "session": "20261027_08 a/b"}, hermes)
    said = jcall(server, "GET", "/info/catalog/link-comet")[2]["declared"]
    assert said["session_url"] == "https://langfuse.example/project/p/sessions/20261027_08%20a%2Fb"
    # what an author TYPES as its agent does not earn a link; the namespace the
    # server attributed the declaration to does
    prov.declare("catalog", "link-comet", {"agent": "example-agent", "session": "x"}, private_agent)
    assert "session_url" not in jcall(server, "GET", "/info/catalog/link-comet")[2]["declared"]
    prov.declare("catalog", "link-comet", {"session": None}, hermes)
    assert "session_url" not in jcall(server, "GET", "/info/catalog/link-comet")[2]["declared"]
    # nothing configured, nothing linked; the record itself never holds a URL
    prov.declare("catalog", "link-comet", {"session": "s1"}, hermes)
    monkeypatch.setattr(mod, "SESSION_LINKS", {})
    assert "session_url" not in jcall(server, "GET", "/info/catalog/link-comet")[2]["declared"]
    assert "session_url" not in prov.get("catalog", "link-comet")["declared"]
    assert jcall(server, "DELETE", "/catalog/link-comet")[0] == 200

    # a malformed value costs the links, never the server
    for raw in ("not json", "[]", '{"hermes": "http://plain/{session}"}',
                '{"hermes": "https://no-placeholder/"}', '{"hermes": 5}'):
        assert mod._session_links(raw) == {}, raw
    assert mod._session_links("") == {}



def test_caller_of_attributes_a_write_by_reverse_dns(server, monkeypatch):
    mod = server.mod
    names = {"10.1.0.5": "10-1-0-5.hermes-agent.hermes.svc.cluster.local",
             "10.1.0.6": "10-1-0-6.ingress-nginx-controller.ingress.svc.cluster.local",
             "10.1.0.7": "10-1-0-7.thing.misc.svc.cluster.local"}
    monkeypatch.setattr(mod, "_ptr", lambda a: (names.get(a), True))
    # Trusted namespaces are deployment config (LEDWALL_CALLER_NAMES); none by default.
    assert mod._caller_names("") == {}
    for raw in ("not json", "[]", '{"hermes": 5}', '{"": "x"}'):
        assert mod._caller_names(raw) == {}, raw
    monkeypatch.setattr(mod, "CALLER_NAMES", mod._caller_names('{"hermes": "example-agent"}'))
    agent = mod.caller_of("10.1.0.5", {"User-Agent": "curl/8.5.0"})
    assert agent["channel"] == "agent" and agent["agent"] == "example-agent"
    assert agent["namespace"] == "hermes" and agent["user_agent"] == "curl/8.5.0"
    # through the ingress only the ingress is proven: a Cf-Access header from
    # a LAN client is just a header, and never reaches the record
    web = mod.caller_of("10.1.0.6", {"Host": "visuals.example.home",
                                     "Cf-Access-Authenticated-User-Email": "owner@example.com"})
    assert web["channel"] == "web" and web["host"] == "visuals.example.home"
    assert "owner@example.com" not in json.dumps(web)
    assert mod.caller_of("10.1.0.7", {})["channel"] == "pod"
    assert mod.caller_of("192.0.2.3", {})["channel"] == "network"
    assert mod.caller_of("127.0.0.1", {})["channel"] == "port-forward"
    # DNS that did not answer is "unknown", not a guess at the LAN
    monkeypatch.setattr(mod, "_ptr", lambda a: (None, False))
    assert mod.caller_of("10.1.0.5", {})["channel"] == "unknown"


def test_ptr_lookup_is_bounded_and_only_answers_are_cached(server, monkeypatch):
    mod = server.mod
    monkeypatch.setattr(mod, "_PTR_TIMEOUT_S", 0.2)
    monkeypatch.setattr(mod, "_ptr_cache", {})
    monkeypatch.setattr(mod, "_lookup_ptr", lambda a: time.sleep(1) or "late.example")
    t0 = time.monotonic()
    assert mod._ptr("10.9.9.9") == (None, False)
    assert time.monotonic() - t0 < 0.6
    assert "10.9.9.9" not in mod._ptr_cache
    monkeypatch.setattr(mod, "_lookup_ptr", lambda a: "10-9-9-9.svc1.ns1.svc.cluster.local")
    assert mod._ptr("10.9.9.9") == ("10-9-9-9.svc1.ns1.svc.cluster.local", True)
    assert "10.9.9.9" in mod._ptr_cache


def test_a_source_before_its_piece_leaves_no_history(server):
    assert call(server, "PUT", "/catalog/early-src.py", b"print(1)\n",
                {"Content-Type": "text/x-python"})[0] == 200
    assert server.mod.Handler.provenance.get("catalog", "early-src") is None
    call(server, "PUT", "/catalog/early-src.gif", _tiny_gif((64, 32)), {"Content-Type": "image/gif"})
    assert jcall(server, "GET", "/info/catalog/early-src")[2]["made"]["writes"] == 1
    assert jcall(server, "DELETE", "/catalog/early-src")[0] == 200


def test_used_by_counts_a_gif_preset_for_a_slot_cut_from_the_piece(server):
    call(server, "PUT", "/catalog/slot-src.gif", _tiny_gif((64, 32)), {"Content-Type": "image/gif"})
    store = server.bakery.stores["m4"]
    rows = store.gifs.items
    rows["slotsrc"] = {"bytes": 1, "etag": '"x"', "source": {"kind": "catalog", "name": "slot-src"},
                       "at": "2026-10-27T00:00:00+00:00"}
    try:
        server.mod.Handler.presets.items["Slot src"] = {"kind": "gif", "name": "slotsrc", "panel": "m4"}
        server.mod.Handler.presets.items["Slot src s3"] = {"kind": "gif", "name": "slotsrc", "panel": "s3"}
        used = jcall(server, "GET", "/info/catalog/slot-src")[2]["used_by"]["presets"]
        assert used == ["Slot src"]           # the S3 has no such slot
    finally:
        rows.pop("slotsrc", None)
        server.mod.Handler.presets.items.pop("Slot src", None)
        server.mod.Handler.presets.items.pop("Slot src s3", None)
        jcall(server, "DELETE", "/catalog/slot-src")


def _info(server, kind, ident):
    return jcall(server, "GET", f"/info/{kind}/{ident}")[2]


def _exists(mod):
    return lambda k, i: mod.visual_exists(k, i, mod.Handler.catalog, mod.Handler.fx,
                                          mod.Handler.scripts)


def test_last_shown_follows_the_boards_report(server, monkeypatch):
    mod, prov = server.mod, server.mod.Handler.provenance
    store = server.bakery.stores["s3"]
    tracker = mod.ShowTracker({"s3": store}, mod.Handler.catalog, prov, _exists(mod))
    _drain_ctl(server, "s3")                 # a queued line would drop the stream at once
    etag0 = call(server, "GET", "/p/s3/current.gif")[1].get("ETag")   # or NEW closes the hold
    board = FakeBoard(server, etag=etag0,
                      slots="black:0:black server:1:server *fx:7:aurora fx:8:gray_scott")
    try:
        assert wait_for(lambda: store.streams == 1 and (store.current() or {}).get("name") == "aurora")
        tracker.tick()
        tracker.tick()                       # still on: not shown a second time
        shown = _info(server, "fx", "aurora")["shown"]
        assert shown["times"] == 1
        assert shown["panels"]["s3"]["until"] is None
        assert shown["panels"]["s3"]["how"] == "reported by the board"
        # the carousel moved by itself: the board's report is the evidence
        store.note_slots("black:0:black server:1:server fx:7:aurora *fx:8:gray_scott")
        tracker.tick()
        assert _info(server, "fx", "aurora")["shown"]["panels"]["s3"]["until"]
        assert _info(server, "fx", "gray_scott")["shown"]["panels"]["s3"]["until"] is None
    finally:
        board.close()
    # a dropped stream is a reconnect until the grace runs out, then the panel went dark
    assert wait_for(lambda: store.streams == 0)
    tracker.tick()
    assert _info(server, "fx", "gray_scott")["shown"]["panels"]["s3"]["until"] is None
    monkeypatch.setattr(tracker, "OFFLINE_GRACE_S", 0)
    tracker.tick()
    assert _info(server, "fx", "gray_scott")["shown"]["panels"]["s3"]["until"]
    # after this server's own restart a board that has not come back yet is
    # still showing what it was: no grace runs before it is seen once
    prov.on_panel("s3", ("fx", "aurora"), "reported by the board")
    fresh = mod.ShowTracker({"s3": store}, mod.Handler.catalog, prov, _exists(mod))
    monkeypatch.setattr(fresh, "OFFLINE_GRACE_S", 0)
    fresh.tick()
    assert _info(server, "fx", "aurora")["shown"]["panels"]["s3"]["until"] is None
    # persisted on the flush, not on every tick
    prov.flush()
    p2 = mod.Provenance(prov.path)
    p2.load()
    assert p2.get("fx", "aurora")["shown"]["times"] == 2
    prov.forget("fx", "aurora")
    prov.forget("fx", "gray_scott")


def test_a_deleted_piece_still_on_a_panel_grows_no_new_history(server):
    mod, prov = server.mod, server.mod.Handler.provenance
    call(server, "PUT", "/catalog/gone-test.gif", _tiny_gif((64, 32)), {"Content-Type": "image/gif"})
    store = server.bakery.stores["m4"]
    store.gifs.items["gonetest"] = {"bytes": 1, "etag": '"g"', "at": "2026-10-27T00:00:00+00:00",
                                    "source": {"kind": "catalog", "name": "gone-test"}}
    saved = (store.slots, store.streams)
    tracker = mod.ShowTracker({"m4": store}, mod.Handler.catalog, prov, _exists(mod))
    try:
        store.slots = [{"kind": "gif", "index": 2, "name": "gonetest", "current": True}]
        store.streams = 1
        tracker.tick()
        assert prov.get("catalog", "gone-test")["shown"]["times"] == 1
        assert jcall(server, "DELETE", "/catalog/gone-test")[0] == 200
        tracker.tick()                       # the slot still plays it
        assert prov.get("catalog", "gone-test") is None
    finally:
        store.slots, store.streams = saved
        store.gifs.items.pop("gonetest", None)


def test_the_server_slot_is_credited_only_with_the_loop_the_board_holds(server):
    mod = server.mod
    call(server, "PUT", "/catalog/served-test.gif", _tiny_gif((64, 32)), {"Content-Type": "image/gif"})
    store = server.bakery.stores["m4"]
    saved = (store.slots, store.streams, store.board_etag, store.snapshot)
    try:
        snap = store.upload(mod.Handler.catalog.asset("served-test", "m4").read_bytes(),
                            source="catalog:served-test")
        store.slots = [{"kind": "server", "index": 1, "name": "server", "current": True}]
        store.streams = 1
        store.board_etag = '"an-older-loop"'          # published, not fetched yet
        assert mod.visual_on(store, mod.Handler.catalog) == (None, None)
        store.note_board_etag(snap.etag)
        assert mod.visual_on(store, mod.Handler.catalog)[0] == ("catalog", "served-test")
    finally:
        store.slots, store.streams, store.board_etag, store.snapshot = saved
        jcall(server, "DELETE", "/catalog/served-test")


def test_flash_writes_count_the_boards_downloads_and_installs_nothing_else(server):
    gif = _tiny_gif((64, 32))
    call(server, "PUT", "/catalog/flash-test.gif", gif, {"Content-Type": "image/gif"})
    store = server.bakery.stores["m4"]
    data = server.mod.Handler.catalog.asset("flash-test", "m4").read_bytes()
    snap = store.upload(data, source="catalog:flash-test")
    board = {"X-Flash-Free": "500000"}
    assert call(server, "GET", "/p/m4/current.gif")[0] == 200               # a browser
    assert _info(server, "catalog", "flash-test")["flash"] is None
    assert call(server, "GET", "/p/m4/current.gif", headers=board)[0] == 200
    assert call(server, "GET", "/p/m4/current.gif",                          # already on flash
                headers={**board, "If-None-Match": snap.etag})[0] == 304
    f = _info(server, "catalog", "flash-test")["flash"]
    assert f["writes"] == 1 and f["bytes"] == len(data) and f["last"]["panel"] == "m4"
    # a slot cut from it: the install is the board's next report listing the
    # slot after a pull; a download of the file alone (the UI's thumbnail) is not
    row = {"bytes": len(data), "etag": '"s1"', "at": "2026-10-27T00:00:00+00:00",
           "source": {"kind": "catalog", "name": "flash-test"}}
    store.gifs.items["flashtest"] = row
    path = store.gifs.file("flashtest")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    saved = store.slots
    try:
        store.expect_pull("flashtest", row)
        assert call(server, "GET", "/p/m4/gifs/flashtest.gif?v=x")[0] == 200
        store.note_slots("black:0:black *gif:2:other")             # not pulled yet
        store.note_slot_error("")
        assert _info(server, "catalog", "flash-test")["flash"]["writes"] == 1
        store.note_slots("black:0:black *gif:2:flashtest")         # there now
        store.note_slot_error("")
        store.note_slots("black:0:black *gif:2:flashtest")         # and still: once
        store.note_slot_error("")
        f = _info(server, "catalog", "flash-test")["flash"]
        assert f["writes"] == 2 and f["bytes"] == 2 * len(data)
        store.expect_pull("flashtest", row)                       # a refused re-pull
        store.note_slots("black:0:black *gif:2:flashtest")
        store.note_slot_error("pull flashtest: no room")
        assert _info(server, "catalog", "flash-test")["flash"]["writes"] == 2
        assert "flashtest" not in store.pending_pulls
        # a refusal names one slot by whole name: `fire-2` failing is not `fire`
        store.expect_pull("fire", row)
        store.expect_pull("fire-2", row)
        store.note_slots("black:0:black *gif:2:fire")
        store.note_slot_error("slot fire-2 needs 120000 bytes")
        assert _info(server, "catalog", "flash-test")["flash"]["writes"] == 3
        # a pull whose error the board lost (a reload wipes it) expires
        store.expect_pull("lost", row)
        for _ in range(4):
            store.note_slots("black:0:black *gif:2:fire")
            store.note_slot_error("")
        assert "lost" not in store.pending_pulls
    finally:
        store.slots = saved
        store.pending_pulls.clear()
        store.gifs.items.pop("flashtest", None)
        path.unlink(missing_ok=True)
        jcall(server, "DELETE", "/catalog/flash-test")


def test_a_boards_wear_ledger_starts_from_what_the_server_remembers(server, tmp_path):
    """The first ledger is a lower bound rebuilt from the per-visual history
    and the slot manifest — a slot the history already counts on this board
    is not counted again, nor is a visual some other board took last — and
    an existing ledger is never re-seeded over the writes it has counted."""
    mod = server.mod
    prov = mod.Provenance(tmp_path / "provenance.json")
    prov.flashed("catalog", "rain-window", "m4", 50_000)
    prov.flashed("catalog", "rain-window", "m4", 50_000)
    prov.flashed("fx", "lips", "s3", 9_000)                       # another board's
    store = mod.Store(mod.PANEL_INDEX["m4"], tmp_path / "m4", threading.Lock())
    store.load()
    for name, src, nbytes in (("rain", "rain-window", 50_000), ("lake", "still-lake", 40_000)):
        store.gifs.items[name] = {"bytes": nbytes, "etag": '"x"', "at": "2026-10-20T00:00:00+00:00",
                                  "source": {"kind": "catalog", "name": src}}
    store.wear.seed(*mod.wear_seed(store, prov))
    w = store.wear.report()
    assert (w["writes"], w["bytes"]) == (3, 140_000)
    assert w["by_kind"] == {"slot": {"writes": 3, "bytes": 140_000}}
    assert w["erases"] == 3 * mod.WEAR_ERASES["slot"] and w["seeded"]["writes"] == 3
    store.wear.record("server", "pattern:fire", 120_000)

    again = mod.Store(mod.PANEL_INDEX["m4"], tmp_path / "m4", threading.Lock())
    again.load()
    again.wear.seed([{"kind": "slot", "name": "x", "bytes": 1}], "would double count")
    w = again.wear.report()
    assert (w["writes"], w["bytes"]) == (4, 260_000)
    assert w["log"][0] == {"at": w["log"][0]["at"], "kind": "server",
                           "name": "pattern:fire", "bytes": 120_000}   # newest first


def test_wear_counts_firmware_changes_and_confirmed_installs_once(server, tmp_path):
    """A self-update is the board naming a different code.py than last time
    (the first name it ever gives is a baseline, not an install); a slot is
    written when the report after its pull lists it, once."""
    mod = server.mod
    store = mod.Store(mod.PANEL_INDEX["m4"], tmp_path, threading.Lock())
    store.load()
    store.note_firmware('"build-1"')
    store.note_firmware('"build-1"')
    assert store.wear.summary()["writes"] == 0
    store.note_firmware('"build-2"', '')
    store.note_firmware('"build-2"', 'adler32 1 != 2')         # a failed retry: no write
    store.note_firmware('"build-2"')
    w = store.wear.report()
    assert w["by_kind"] == {"firmware": {"writes": 1, "bytes": 0}}
    assert w["erases"] == mod.WEAR_ERASES["firmware"]

    store.expect_pull("rain", {"bytes": 53_666, "source": {"kind": "catalog", "name": "rain"}})
    for _ in range(3):
        store.note_slots("black:0:black *gif:2:rain")
        store.note_slot_error("")
    w = store.wear.report()
    assert w["by_kind"]["slot"] == {"writes": 1, "bytes": 53_666}
    assert w["installs_left"] == (mod.FLASH_ENDURANCE_CYCLES - w["erases"]) // 10
    assert w["status"] == "good"
    store.wear.data["erases"] = int(mod.FLASH_ENDURANCE_CYCLES * mod.WEAR_CAUTION)
    assert store.wear.summary()["status"] == "caution"
    store.wear.data["erases"] = mod.FLASH_ENDURANCE_CYCLES
    assert store.wear.summary()["status"] == "bad"
    assert store.wear.report()["installs_left"] == 0


def test_asked_at_is_an_aware_iso_time_normalised_to_utc(server):
    call(server, "PUT", "/catalog/asked-at.gif", _tiny_gif((64, 32)), {"Content-Type": "image/gif"})
    try:
        st, _, info = jcall(server, "PUT", "/info/catalog/asked-at",
                            {"asked_at": "2026-10-26T14:30:00-06:00", "prompt": "a dino"})
        assert st == 200 and info["declared"]["asked_at"] == "2026-10-26T20:30:00+00:00"
        for bad in ("yesterday", "2026-10-26T14:30:00"):
            assert jcall(server, "PUT", "/info/catalog/asked-at", {"asked_at": bad})[0] == 400, bad
    finally:
        jcall(server, "DELETE", "/catalog/asked-at")


def test_timing_uses_only_real_ends(server):
    t = server.mod.timing_of
    made = {"created": "2026-10-27T10:04:00+00:00", "updated": "2026-10-27T10:30:00+00:00",
            "writes": 4}
    asked = {"asked_at": "2026-10-27T10:00:00+00:00"}
    shown = {"times": 3, "panels": {"s3": {"since": "2026-10-27T12:00:00+00:00"}},
             "first": {"s3": "2026-10-27T10:06:00+00:00", "m4": "2026-10-27T11:00:00+00:00"}}
    r = t("live", made, asked, shown)
    assert r["took_s"] == 240 and r["on_panel_after_s"] == 360 and r["refined_s"] == 1560
    assert r["first_on_panel"] == "2026-10-27T10:06:00+00:00"     # the first, not the latest
    # a backfilled piece from before records were kept: no first save, no "took"
    assert t("catalog", None, asked, shown)["took_s"] is None
    assert t("catalog", None, asked, shown)["on_panel_after_s"] is None
    # an ask time after the first save is a wrong match, not a negative duration
    late = t("live", made, {"asked_at": "2026-10-27T10:10:00+00:00"}, None)
    assert late["took_s"] is None and late["asked_after_first_save"] is True
    # 0.18.0 kept only the latest showing: with one showing it is the first
    one = {"times": 1, "panels": {"m4": {"since": "2026-10-27T10:05:00+00:00"}}}
    assert t("catalog", made, asked, one)["on_panel_after_s"] == 300
    assert t("preset", made, asked, shown) is None


def test_first_showing_survives_later_ones(server):
    prov = server.mod.Provenance(server.presets_path.parent / "first-showing.json")
    prov.on_panel("s3", ("fx", "ripples"), "reported by the board")
    first = prov.get("fx", "ripples")["shown"]["first"]["s3"]
    time.sleep(1.1)
    prov.on_panel("s3", None, None)
    prov.on_panel("s3", ("fx", "ripples"), "reported by the board")
    shown = prov.get("fx", "ripples")["shown"]
    assert shown["times"] == 2 and shown["first"]["s3"] == first
    assert shown["panels"]["s3"]["since"] > first


def test_a_0_18_record_keeps_its_true_first_showing_or_admits_it_is_lost(server):
    mod = server.mod
    prov = mod.Provenance(server.presets_path.parent / "first-migrate.json")
    made = {"created": "2026-10-27T10:04:00+00:00", "updated": "2026-10-27T10:04:00+00:00",
            "writes": 1}
    asked = {"asked_at": "2026-10-27T10:00:00+00:00"}
    # shown once under 0.18.0, at 10:05: that is the first showing
    prov.items["fx/once"] = {"made": made, "declared": asked, "shown": {
        "times": 1, "panels": {"m4": {"since": "2026-10-27T10:05:00+00:00",
                                      "until": "2026-10-27T10:06:00+00:00"}}}}
    prov.on_panel("m4", ("fx", "once"), "reported by the board")
    rec = prov.get("fx", "once")
    assert mod.timing_of("fx", rec["made"], rec["declared"], rec["shown"])["on_panel_after_s"] == 300
    # shown twice under 0.18.0: the first is unknown, and a new showing must not pose as it
    prov.items["fx/twice"] = {"made": made, "declared": asked, "shown": {
        "times": 2, "panels": {"m4": {"since": "2026-10-27T12:00:00+00:00",
                                      "until": "2026-10-27T12:01:00+00:00"}}}}
    prov.on_panel("m4", ("fx", "twice"), "reported by the board")
    rec = prov.get("fx", "twice")
    assert rec["shown"]["first"] is None and rec["shown"]["times"] == 3
    assert mod.timing_of("fx", rec["made"], rec["declared"], rec["shown"])["on_panel_after_s"] is None


BROKEN_SCRIPT = b'"""Broken: raises on import."""\nraise RuntimeError("not today")\n'


def test_refused_uploads_count_as_attempts_and_typos_leave_nothing(server):
    prov = server.mod.Handler.provenance
    hdr = {"Content-Type": "text/x-python"}
    for _ in range(2):
        assert call(server, "PUT", "/live/tries.py", BROKEN_SCRIPT, hdr)[0] == 422
    assert prov.get("live", "tries") is None              # nothing on disk while it never worked
    assert call(server, "PUT", "/live/tries.py", GOOD_SCRIPT, hdr)[0] == 200
    a = _info(server, "live", "tries")["attempts"]
    assert a["before_first"] == 2 and a["after"] == 0 and a["last"]["status"] == 422
    assert call(server, "PUT", "/live/tries.py", BROKEN_SCRIPT, hdr)[0] == 422
    later = _info(server, "live", "tries")["attempts"]
    assert later["after"] == 1
    # the "tries" row quotes the refusal before the first success, not this one
    assert later["last_before_first"]["at"] <= later["last"]["at"]
    assert later["last_before_first"] == a["last_before_first"]
    # a bad name is not an attempt at a visual
    assert call(server, "PUT", "/live/Bad%20Name.py", GOOD_SCRIPT, hdr)[0] == 400
    assert "live/Bad Name" not in prov._rejects
    # an oversized library GIF is refused before put_gif sees it, and still
    # counts. The server answers 413 from Content-Length alone, so only the
    # headers are sent (a client pushing the whole body would hit a reset).
    def oversized(path):
        s = socket.create_connection(("127.0.0.1", server.port))
        try:
            s.sendall((f"PUT {path} HTTP/1.1\r\nHost: x\r\nContent-Type: image/gif\r\n"
                       f"Content-Length: {max(p.cap for p in server.mod.PANELS) + 1}\r\n\r\n").encode())
            return int(s.recv(64).split()[1])
        finally:
            s.close()

    assert oversized("/catalog/too-big.gif") == 413
    assert prov._rejects.pop("catalog/too-big")["last"]["status"] == 413
    assert oversized("/catalog/Too%20Big.gif") == 413
    assert "catalog/Too Big" not in prov._rejects
    # a typo that never works stays in memory only, and a delete forgets both
    call(server, "PUT", "/live/tires.py", BROKEN_SCRIPT, hdr)
    assert "live/tires" in prov._rejects and prov.get("live", "tires") is None
    assert jcall(server, "DELETE", "/live/tries")[0] == 200
    assert prov.get("live", "tries") is None
    prov._rejects.pop("live/tires", None)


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


# ---- live knobs, fx under the simulator, live scripts -----------------------

def test_stream_knobs_change_in_place(server, frame_port):
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "stream", "name": "text", "knobs": {"text": "one", "fps": 20},
                             "wait": 5})
    assert status == 200 and body["stream"]["knobs"]["text"] == "one"
    started = body["stream"]["started_at"]
    sent0 = body["stream"]["sent"]
    # same stream again with new knobs: updated in place, not restarted
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "stream", "name": "text", "knobs": {"text": "two", "fps": 10}})
    assert status == 200 and body.get("updated") is True
    assert body["stream"]["started_at"] == started and body["stream"]["knobs"]["text"] == "two"
    # /knob on the running stream
    status, _, body = jcall(server, "POST", "/p/s3/knob",
                            {"stream": "text", "knob": "cap", "value": 0.33})
    assert status == 202 and body["value"] == pytest.approx(0.35)
    assert body["stream"]["knobs"]["cap"] == pytest.approx(0.35)
    assert jcall(server, "POST", "/p/s3/knob", {"stream": "text", "knob": "nope", "value": 1})[0] == 400
    assert jcall(server, "POST", "/p/s3/knob", {"stream": "plasma", "knob": "cap", "value": 1})[0] == 409
    time.sleep(0.6)
    assert jcall(server, "GET", "/p/s3/status")[2]["stream"]["sent"] > sent0
    jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "stop"})


def test_fx_stream_runs_the_effect_on_the_server(server, frame_port):
    shows = jcall(server, "GET", "/p/s3/shows")[2]["shows"]
    fxs = [s for s in shows if s["kind"] == "stream" and s["name"].startswith("fx:")]
    assert {s["name"] for s in fxs} >= {"fx:aurora", "fx:ripples", "fx:gray_scott"}
    aurora = next(s for s in fxs if s["name"] == "fx:aurora")
    assert "PEAK" in aurora["knobs"] and "fps" in aurora["knobs"]
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "stream", "name": "fx:aurora",
                             "knobs": {"PEAK": 203, "fps": 30}, "wait": 5})
    assert status == 200, body
    assert body["landed"] and body["knobs"]["PEAK"] == 205
    hdrs = call(server, "GET", "/p/s3/now.gif")[1]
    assert hdrs["X-Now"] == "stream fx:aurora"
    status, _, body = jcall(server, "POST", "/p/s3/knob",
                            {"stream": "fx:aurora", "knob": "SPEED", "value": 3})
    assert status == 202 and body["value"] == 3.0
    assert jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "fx:nope"})[0] == 400
    jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "stop"})


GOOD_SCRIPT = b'''"""Dot: one pixel walking right."""
import numpy as np
FPS = 8
SPEED = 2.0
WORD = "x"
MODE = "a"
KNOBS = {"SPEED": (0.5, 10.0, 0.5, "frame", "px per second"),
         "WORD": (20, "str", "a word"), "MODE": (["a", "b"], "enum", "a mode")}
class S:
    def __init__(self, geo): self.geo = geo
    def frame(self, t):
        px = np.zeros((self.geo.height, self.geo.width, 3), dtype=np.uint8)
        px[self.geo.height // 2, int(t * SPEED) % self.geo.width] = (200, 100, 0)
        return px
def start(geo): return S(geo)
'''


def test_live_script_library_and_show(server, frame_port):
    # seed scripts are listed with their schema, from a real run
    scripts = {s["id"]: s for s in jcall(server, "GET", "/live")[2]["scripts"]}
    assert {"clock", "ticker"} <= set(scripts)
    assert scripts["ticker"]["knobs"]["MESSAGE"]["type"] == "str"
    assert scripts["ticker"]["knobs"]["COLOR"]["type"] == "enum"
    assert scripts["clock"]["fps"] == 2 and scripts["clock"]["origin"] == "seed"
    live_shows = [s for s in jcall(server, "GET", "/p/s3/shows")[2]["shows"] if s["kind"] == "live"]
    assert {s["name"] for s in live_shows} >= {"clock", "ticker"}
    assert "fps" in next(s for s in live_shows if s["name"] == "ticker")["knobs"]

    # PUT a new one: validated by running it
    status, _, body = call(server, "PUT", "/live/dot.py", GOOD_SCRIPT, {"Content-Type": "text/x-python"})
    body = json.loads(body)
    assert status == 200, body
    assert body["doc"].startswith("Dot") and body["fps"] == 8 and body["origin"] == "user"
    assert call(server, "GET", "/live/dot.py")[2] == GOOD_SCRIPT
    st, _, gif = call(server, "GET", "/live/dot/preview.gif?panel=s3&SPEED=4")
    assert st == 200 and Image.open(io.BytesIO(gif)).size == (64, 64)
    # The same script at the other panel is a different picture, not the
    # cached square one: the M4 is 64x32 and asked for it second.
    st, _, gif = call(server, "GET", "/live/dot/preview.gif?panel=m4&SPEED=4")
    assert st == 200 and Image.open(io.BytesIO(gif)).size == (64, 32)

    # show it, tune it live, stop it
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "live", "name": "dot", "knobs": {"WORD": "hi", "MODE": "b"},
                             "wait": 5})
    assert status == 200, body
    assert body["landed"] and body["stream"]["kind"] == "live"
    assert jcall(server, "GET", "/p/s3/status")[2]["now"]["kind"] == "live"
    assert call(server, "GET", "/p/s3/now.gif")[1]["X-Now"] == "live dot"
    status, _, body = jcall(server, "POST", "/p/s3/knob", {"live": "dot", "knob": "SPEED", "value": 9.7})
    assert status == 202 and body["value"] == 9.5
    assert jcall(server, "POST", "/p/s3/knob", {"live": "dot", "knob": "MODE", "value": "zzz"})[0] == 400
    assert jcall(server, "POST", "/p/s3/show", {"kind": "live", "name": "dot",
                                                 "knobs": {"NOPE": 1}})[0] == 400
    time.sleep(0.5)
    assert jcall(server, "GET", "/p/s3/status")[2]["stream"]["sent"] >= 10
    jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "stop"})

    # persisted; a fresh library sees it; seed cannot be deleted, user can
    lib2 = server.mod.LiveLibrary(server.mod.live.SEED_LIVE_DIR, server.presets_path.parent / "live",
                                  server.mod.PANEL_INDEX["s3"].geo)
    lib2.load()
    assert lib2.get("dot")["origin"] == "user"
    assert jcall(server, "DELETE", "/live/clock")[0] == 409
    assert jcall(server, "DELETE", "/live/dot")[0] == 200
    assert jcall(server, "GET", "/live/dot")[0] == 404


NOTED_SCRIPT = b'''"""Noted: a flat field, for the notes.

    How it works

    The field is one `np.full` per frame, which is the cheapest thing that
    can still be called a visual.

    - `LEVEL` is the value every channel gets
    - nothing else moves
    """
import numpy as np
LEVEL = 20
KNOBS = {"LEVEL": (0, 60, 1, "frame", "the flat value")}
class S:
    def __init__(self, geo): self.geo = geo
    def frame(self, t):
        return np.full((self.geo.height, self.geo.width, 3), LEVEL, dtype=np.uint8)
def start(geo): return S(geo)
'''


def test_notes_come_from_the_docstring_under_its_first_line(server, frame_port):
    """A visual's long-form explanation ships inside the module: first line is
    the caption, the dedented rest is the notes the tune sheet shows."""
    status, _, body = call(server, "PUT", "/live/noted.py", NOTED_SCRIPT,
                           {"Content-Type": "text/x-python"})
    body = json.loads(body)
    assert status == 200, body
    assert body["doc"] == "Noted: a flat field, for the notes."
    # dedented, markdown intact, caption not repeated
    assert body["notes"].startswith("How it works")
    assert "- `LEVEL` is the value every channel gets" in body["notes"]
    assert "Noted:" not in body["notes"]
    assert "\n    The field" not in body["notes"]
    # and it reaches both places the UI reads
    listed = {s["id"]: s for s in jcall(server, "GET", "/live")[2]["scripts"]}
    assert listed["noted"]["notes"] == body["notes"]
    shown = next(s for s in jcall(server, "GET", "/p/s3/shows")[2]["shows"]
                 if s["kind"] == "live" and s["name"] == "noted")
    assert shown["notes"] == body["notes"]
    # effects carry theirs too, from fx/*.py
    fx = jcall(server, "GET", "/fx")[2]["fx"]
    assert "separable" in fx["aurora"]["notes"]
    assert jcall(server, "DELETE", "/live/noted")[0] == 200


def test_a_one_line_docstring_has_no_notes(server):
    """No notes is empty, never the caption again — the UI hides the
    disclosure on "" and would otherwise show a heading over nothing."""
    status, _, body = call(server, "PUT", "/live/bare.py", GOOD_SCRIPT,
                           {"Content-Type": "text/x-python"})
    assert status == 200
    assert json.loads(body)["notes"] == ""
    assert jcall(server, "DELETE", "/live/bare")[0] == 200


def test_live_script_validation_rejects_broken_scripts_with_traceback(server):
    bad = b"def start(geo):\n    return 1 / 0\n"
    status, _, body = call(server, "PUT", "/live/broken.py", bad, {"Content-Type": "text/x-python"})
    body = json.loads(body)
    assert status == 422 and "ZeroDivisionError" in body["traceback"]
    assert jcall(server, "GET", "/live/broken")[0] == 404
    wrong_shape = b"import numpy as np\nclass S:\n    def frame(self, t): return np.zeros((3, 3, 3), dtype=np.uint8)\ndef start(geo): return S()\n"
    status, _, body = call(server, "PUT", "/live/shape.py", wrong_shape, {"Content-Type": "text/x-python"})
    assert status == 422 and b"want (64, 64, 3)" in body
    assert call(server, "PUT", "/live/Bad_Id.py", GOOD_SCRIPT, {"Content-Type": "text/x-python"})[0] == 400
    no_start = b"X = 1\n"
    assert call(server, "PUT", "/live/nostart.py", no_start, {"Content-Type": "text/x-python"})[0] == 422


def test_live_script_that_hangs_is_killed(server, frame_port, monkeypatch):
    monkeypatch.setattr(server.mod.live, "FRAME_DEADLINE_S", 0.5)
    hang = (b"import numpy as np, time\nN = 0\nclass S:\n    def __init__(self, geo): self.geo = geo\n"
            b"    def frame(self, t):\n        if t > 0.2: time.sleep(5)\n"
            b"        return np.zeros((self.geo.height, self.geo.width, 3), dtype=np.uint8)\n"
            b"def start(geo): return S(geo)\n")
    status, _, body = call(server, "PUT", "/live/hang.py", hang, {"Content-Type": "text/x-python"})
    assert status == 200, body  # frame 0 is fine; it hangs later
    status, _, body = jcall(server, "POST", "/p/s3/show", {"kind": "live", "name": "hang",
                                                            "knobs": {"fps": 20}, "wait": 3})
    assert status in (200, 422), body
    time.sleep(2.0)
    st = jcall(server, "GET", "/p/s3/status")[2]["stream"]
    assert st is not None and st.get("error") and "longer than" in st["error"]
    assert st["connected"] is False
    # the worker is gone (no zombie hold on the frame port either)
    assert jcall(server, "GET", "/p/s3/status")[2]["now"]["kind"] != "live"
    jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "stop"})
    assert jcall(server, "DELETE", "/live/hang")[0] == 200


def test_docs_are_served_from_the_image(server):
    status, _, body = jcall(server, "GET", "/docs")
    assert status == 200
    names = {d["name"]: d for d in body["docs"]}
    assert {"fx", "live"} <= set(names) and names["live"]["bytes"] > 1000
    status, hdrs, text = call(server, "GET", "/docs/live")
    assert status == 200 and hdrs["Content-Type"].startswith("text/markdown")
    assert b"def start(geo)" in text and b"KNOBS" in text
    assert b"Allocation rules" in call(server, "GET", "/docs/fx")[2]
    assert jcall(server, "GET", "/docs/nope")[0] == 404


# ---- scenes: the slideshow ---------------------------------------------------

def test_pattern_scene_knobs_are_normalized_on_save_and_on_load(server, tmp_path):
    """New and older persisted fps values survive scene-start revalidation."""
    mod = server.mod
    name = "normalized-fire"
    scene = {"steps": [
        {"kind": "pattern", "name": "fire", "seconds": 600,
         "knobs": {"fps": 10, "seconds": 0.4}},
        {"kind": "pattern", "name": "fire", "seconds": 600,
         "knobs": {"fps": 10.0, "seconds": 0.4, "text": "  ",
                   "bg": "plasma", "colors": 32}},
    ]}
    status, _, body = jcall(server, "PUT", f"/scenes/{name}", scene)
    assert status == 200, body
    saved = body["scene"]
    assert all(type(step["knobs"]["fps"]) is int for step in saved["steps"])
    assert saved["steps"][0]["knobs"] == saved["steps"][1]["knobs"]
    assert jcall(server, "DELETE", f"/scenes/{name}")[0] == 200

    # Simulate the previous server's on-disk format, not just an incoming body.
    for step in saved["steps"]:
        step["knobs"]["fps"] = float(step["knobs"]["fps"])
    path = tmp_path / "scenes.json"
    path.write_text(json.dumps({name: saved}))
    loaded = mod.Scenes(path)
    loaded.load()
    again = mod.validate_scene(loaded.get(name), mod.Handler.fx, mod.Handler.catalog,
                               mod.Handler.scripts, mod.PANEL_INDEX["s3"])
    assert all(type(step["knobs"]["fps"]) is int for step in again["steps"])


def test_a_scene_runs_in_order_and_can_be_steered(server, frame_port, monkeypatch):
    """The runner drives the same show path the API does, reports 1-based
    progress, and holds whatever is on the panel when it stops."""
    # fx/black reach the panel over the CTL relay, so a board has to be holding
    # /stream. It must connect with the published etag: without one the server
    # answers NEW immediately and the hold ends before the scene starts.
    hdrs = call(server, "GET", "/p/s3/current.gif")[1]
    board = FakeBoard(server, etag=hdrs.get("ETag"))
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] >= 1)
    # This board never acts on a CTL line, so no step can land: without this
    # each one would sit out its landing wait before its dwell is scheduled.
    monkeypatch.setattr(server.mod, "SCENE_LAND_WAIT_S", 0.0)
    steps = [{"kind": "fx", "name": "aurora", "seconds": 600},
             {"kind": "live", "name": "ticker", "knobs": {"MESSAGE": "SCENE"}, "seconds": 600},
             {"kind": "black", "name": "black", "seconds": 600}]
    status, _, body = jcall(server, "PUT", "/scenes/evening",
                            {"steps": steps, "loop": True})
    assert status == 200, body
    assert [s["name"] for s in body["scene"]["steps"]] == ["aurora", "ticker", "black"]
    assert jcall(server, "GET", "/scenes")[2]["scenes"]["evening"]["loop"] is True

    status, _, body = jcall(server, "POST", "/p/s3/scene", {"scene": "evening"})
    assert status == 200, body
    sc = body["scene"]
    assert sc["name"] == "evening" and sc["of"] == 3 and sc["playing"] is True
    deadline = time.time() + 5
    while time.time() < deadline:
        sc = jcall(server, "GET", "/p/s3/status")[2]["scene"]
        if sc and sc["current"] and sc["current"]["name"] == "aurora":
            break
        time.sleep(0.1)
    assert sc["step"] == 1 and sc["current"]["name"] == "aurora", sc
    assert sc["next_at"] and sc["last_error"] is None

    # next advances without waiting out the dwell
    sc = jcall(server, "POST", "/p/s3/scene", {"next": True})[2]["scene"]
    assert sc["step"] == 2
    time.sleep(0.6)
    sc = jcall(server, "GET", "/p/s3/status")[2]["scene"]
    assert sc["current"]["name"] == "ticker"

    sc = jcall(server, "POST", "/p/s3/scene", {"pause": True})[2]["scene"]
    assert sc["playing"] is False and sc["next_at"] is None
    assert jcall(server, "POST", "/p/s3/scene", {"resume": True})[2]["scene"]["playing"] is True

    # a manual show takes the panel: the scene stops rather than fighting it
    jcall(server, "POST", "/p/s3/show", {"kind": "fx", "name": "gray_scott", "wait": 0})
    assert jcall(server, "GET", "/p/s3/status")[2]["scene"] is None
    assert jcall(server, "POST", "/p/s3/scene", {"next": True})[0] == 409

    # a step that cannot land is skipped, and the failure stays visible: the
    # board is gone now, so every step fails from here
    board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)
    jcall(server, "POST", "/p/s3/scene", {"scene": "evening"})
    assert wait_for(lambda: (jcall(server, "GET", "/p/s3/status")[2]["scene"] or {})
                    .get("last_error"))
    sc = jcall(server, "GET", "/p/s3/status")[2]["scene"]
    assert "no /stream" in sc["last_error"] and sc["last_error_at"]
    assert sc["playing"] is True            # it limps on rather than halting
    jcall(server, "POST", "/p/s3/scene", {"stop": True})

    assert jcall(server, "DELETE", "/scenes/evening")[0] == 200
    assert jcall(server, "GET", "/scenes")[2]["scenes"] == {}


def test_a_scene_plays_content_from_slots_and_skips_what_is_not_there(
        server, monkeypatch):
    """A step names content; each board plays it from whichever slot holds
    it, and nothing in a scene bakes to /server.gif any more — so the old
    five-minute floor for baked steps is gone. Content the board lacks is
    passed over (the "play without them" choice) and priced in the plan;
    a scene with nothing playable is refused with what it needs."""
    short = {"steps": [{"kind": "fx", "name": "aurora", "seconds": 2}]}
    status, _, body = jcall(server, "PUT", "/scenes/too-fast", short)
    assert status == 400 and "seconds must be 5" in body["error"]

    m4 = server.bakery.stores["m4"]
    saved_slots, before = m4.slots, m4.snapshot
    m4.slots = [{"kind": "black", "index": 0, "name": "black", "current": True},
                {"kind": "gif", "index": 2, "name": "rainy", "current": False}]
    m4.gifs.items["rainy"] = {"bytes": 4321, "etag": '"r"', "at": "2026-11-03T00:00:00+00:00",
                              "source": {"kind": "catalog", "name": "rain-window"}}
    scene = {"model": "m4", "loop": True, "steps": [
        {"kind": "catalog", "name": "rain-window", "seconds": 60},
        {"kind": "pattern", "name": "plasma", "seconds": 60},
        {"kind": "black", "seconds": 60}]}
    runner, shown = m4.scene_runner, []
    monkeypatch.setattr(runner, "show",
                        lambda spec, wait, stop: shown.append(spec) or (200, {}))
    try:
        assert jcall(server, "PUT", "/scenes/from-slots", scene)[0] == 200
        plan = jcall(server, "GET", "/p/m4/scenes")[2]["scenes"]["from-slots"]["plan"]
        assert [s["how"] for s in plan["steps"]] == ["slot", "install", "instant"]
        assert plan["steps"][0]["slot"] == "rainy" and plan["ready"] is False
        assert plan["installs"] == [{"source": {"kind": "pattern", "name": "plasma"},
                                     "bytes": None}]
        assert plan["playable"] == 2 and plan["unknown_sizes"] == 1

        assert jcall(server, "POST", "/p/m4/scene", {"scene": "from-slots"})[0] == 200
        assert wait_for(lambda: shown and shown[0] == {"kind": "gif", "name": "rainy",
                                                       "knobs": {}})
        assert runner.status()["skipping"] == ["pattern plasma"]
        assert jcall(server, "POST", "/p/m4/scene", {"next": True})[0] == 200
        assert wait_for(lambda: len(shown) == 2)
        assert shown[1]["kind"] == "black"                      # plasma passed over
        assert runner.status()["last_error"] is None and m4.snapshot is before

        status, _, body = jcall(server, "POST", "/p/m4/scene",
                                {"steps": [{"kind": "live", "name": "ticker", "seconds": 60}]})
        assert status == 400 and "nothing in this scene is on m4" in body["error"]
        assert "live ticker" in body["error"]
    finally:
        jcall(server, "POST", "/p/m4/scene", {"stop": True})
        m4.slots = saved_slots
        m4.gifs.items.pop("rainy", None)
        jcall(server, "DELETE", "/scenes/from-slots")


def test_a_scene_belongs_to_a_model_and_plays_only_there(server):
    """An S3 scene listed on the M4 "played" by failing every fx step. A scene
    now names its model: a body without one gets the model its steps point
    at (an effect: S3; slots only one model's boards hold: that model), an
    existing scene keeps its own, the list filters by it, and every board of
    another model refuses to start it."""
    fx = {"steps": [{"kind": "fx", "name": "aurora", "seconds": 60}]}
    status, _, body = jcall(server, "PUT", "/scenes/model-old-client", fx)
    assert status == 200 and body["scene"]["model"] == "s3"
    gif = {"steps": [{"kind": "black", "seconds": 60}], "model": "m4"}
    assert jcall(server, "PUT", "/scenes/model-m4", gif)[2]["scene"]["model"] == "m4"
    resaved = jcall(server, "PUT", "/scenes/model-m4", {"steps": gif["steps"]})[2]
    assert resaved["scene"]["model"] == "m4"                       # keeps its own
    try:
        # An effect in an M4 scene is content: it plays from a slot baked from
        # it, and until one is installed the plan says so.
        assert jcall(server, "PUT", "/scenes/model-fx-m4", {**fx, "model": "m4"})[0] == 200
        step = jcall(server, "GET", "/p/m4/scenes")[2]["scenes"]["model-fx-m4"]["plan"]["steps"][0]
        assert step["how"] == "install" and step["source"] == {"kind": "fx", "name": "aurora"}
        assert jcall(server, "PUT", "/scenes/model-bad", {**fx, "model": "c64"})[0] == 400
        listed = jcall(server, "GET", "/scenes?model=m4")[2]["scenes"]
        assert "model-m4" in listed and "model-old-client" not in listed
        assert jcall(server, "GET", "/scenes?model=c64")[0] == 400
        status, _, body = jcall(server, "POST", "/p/m4/scene", {"scene": "model-old-client"})
        assert status == 400 and "written for model 's3'" in body["error"]
        status, _, body = jcall(server, "POST", "/p/s3/scene", {"scene": "model-m4"})
        assert status == 400 and "written for model 'm4'" in body["error"]
        m4 = server.bakery.stores["m4"]
        m4.gifs.items["only-on-m4"] = {"bytes": 1, "source": {"kind": "catalog", "name": "x"}}
        slots_only = {"steps": [{"kind": "gif", "name": "only-on-m4", "seconds": 60}]}
        assert jcall(server, "PUT", "/scenes/model-inferred",
                     slots_only)[2]["scene"]["model"] == "m4"
    finally:
        server.bakery.stores["m4"].gifs.items.pop("only-on-m4", None)
        for name in ("model-old-client", "model-m4", "model-inferred", "model-fx-m4"):
            jcall(server, "DELETE", f"/scenes/{name}")


def test_a_board_that_has_not_reported_yet_plays_what_its_manifest_holds(server, tmp_path):
    """After a restart the board has not said what it holds; a slot scene
    must not skip every step until it does (the first 0.25.0 rollout did)."""
    mod = server.mod
    store = mod.Store(mod.PANEL_INDEX["m4"], tmp_path, threading.Lock())
    store.gifs.items["rainy"] = {"bytes": 9, "source": {"kind": "catalog", "name": "rain-window"}}
    resolve = lambda spec: mod.resolve_step(store, spec, mod.Handler.catalog)["how"]
    assert store.slots is None
    assert resolve({"kind": "gif", "name": "rainy"}) == "slot"
    assert resolve({"kind": "gif", "name": "usb-file"}) == "slot"       # the board decides
    assert resolve({"kind": "catalog", "name": "rain-window"}) == "slot"
    assert resolve({"kind": "catalog", "name": "bubble-rise"}) == "install"
    store.slots = [{"kind": "black", "index": 0, "name": "black", "current": True}]
    assert resolve({"kind": "gif", "name": "rainy"}) == "pending"
    assert resolve({"kind": "gif", "name": "usb-file"}) == "missing"


def test_a_board_can_be_named_and_the_name_survives_a_restart(server):
    """Two S3s on one page are told apart by name; the name is display only."""
    store = server.bakery.stores["m4"]
    try:
        status, _, body = jcall(server, "POST", "/p/m4/name", {"name": "  kitchen   M4 "})
        assert status == 200 and body["name"] == "kitchen M4"
        panels = {p["panel"]: p for p in jcall(server, "GET", "/panels")[2]["panels"]}
        assert panels["m4"]["name"] == "kitchen M4" and panels["s3"]["name"] is None
        assert jcall(server, "GET", "/p/m4/status")[2]["name"] == "kitchen M4"
        fresh = server.mod.Store(store.panel, store.dir, threading.Lock())
        fresh.load()
        assert fresh.name == "kitchen M4"
        assert jcall(server, "POST", "/p/m4/name", {"name": "x" * 33})[0] == 400
        assert jcall(server, "POST", "/p/m4/name", {"name": 7})[0] == 400
        assert jcall(server, "POST", "/p/m4/name", {"name": None})[2]["name"] is None
    finally:
        jcall(server, "POST", "/p/m4/name", {"name": None})


def test_slots_say_which_is_playing_and_when_each_last_played(server):
    """A full board offers the least recently played slot for replacement,
    never the one on the panel: both facts come with the slot list."""
    m4 = server.bakery.stores["m4"]
    prov = server.mod.Handler.provenance
    saved = m4.slots
    for name, src in (("old-one", "rain-window"), ("on-now", "bubble-rise")):
        m4.gifs.items[name] = {"bytes": 10, "etag": '"x"', "at": "2026-11-01T00:00:00+00:00",
                               "source": {"kind": "catalog", "name": src}}
    m4.slots = [{"kind": "gif", "index": 2, "name": "old-one", "current": False},
                {"kind": "gif", "index": 3, "name": "on-now", "current": True}]
    try:
        prov.on_panel("m4", ("catalog", "rain-window"), "test")
        prov.on_panel("m4", ("catalog", "bubble-rise"), "test")       # closes rain-window
        rows = {r["name"]: r for r in jcall(server, "GET", "/p/m4/gifs")[2]["slots"]}
        assert rows["on-now"]["playing"] is True and rows["old-one"]["playing"] is False
        assert rows["old-one"]["last_played"] is not None
        assert rows["old-one"]["last_played"] <= rows["on-now"]["last_played"]
    finally:
        prov.on_panel("m4", None, None)
        m4.slots = saved
        for name in ("old-one", "on-now"):
            m4.gifs.items.pop(name, None)


def test_scenes_saved_before_models_get_the_model_they_were_written_for(server, tmp_path):
    """Every pre-model scene was validated against the S3, but one built only
    from the M4's own slot names (a real "M4-slots" scene existed) is an M4
    scene; a slot name both boards hold, or none, keeps the old meaning."""
    mod = server.mod
    stores = {}
    for pid, held in (("m4", ("still-lake", "rain")), ("s3", ("rain",))):
        st = mod.Store(mod.PANEL_INDEX[pid], tmp_path / pid, threading.Lock())
        st.gifs.items = {n: {"bytes": 1, "source": {"kind": "catalog", "name": n}}
                         for n in held}
        stores[pid] = st
    gif = lambda *names: [{"kind": "gif", "name": n, "seconds": 30} for n in names]
    old = {"fx": [{"kind": "fx", "name": "aurora", "seconds": 9}],
           "m4-slots": gif("still-lake", "rain") + [{"kind": "black", "seconds": 9}],
           "both-hold": gif("rain"), "nobody": gif("ghost"),
           "kept": [{"kind": "black", "seconds": 9}]}
    path = tmp_path / "scenes.json"
    path.write_text(json.dumps({k: {"steps": v, "loop": True, "shuffle": False}
                                for k, v in old.items()}
                               | {"kept": {"steps": old["kept"], "loop": True,
                                           "shuffle": False, "model": "m4"}}))
    scenes = mod.Scenes(path)
    scenes.load(infer=lambda sc: mod.infer_scene_model(sc, stores))
    assert {k: v["model"] for k, v in scenes.list().items()} == {
        "fx": "s3", "m4-slots": "m4", "both-hold": "s3", "nobody": "s3", "kept": "m4"}
    assert json.loads(path.read_text())["m4-slots"]["model"] == "m4"  # written back
    bare = mod.Scenes(path.with_name("bare.json"))
    bare.path.write_text(json.dumps({"x": {"steps": gif("still-lake"),
                                           "loop": True, "shuffle": False}}))
    bare.load()
    assert bare.get("x")["model"] == "s3"


def test_a_board_that_reports_no_slots_refuses_control_lines(server):
    """The M4 holds a /stream but its firmware knows only PING/NEW/BYE, so a
    CTL line is dropped on the floor. Queueing one used to answer 202 and look
    like success until the dwell expired; it is a 400 now."""
    # With a stale cache the server sends NEW and closes the stream at once,
    # so the board has to arrive already holding the current etag to stay up.
    etag = jcall(server, "GET", "/p/m4/status")[2]["etag"]
    board = FakeBoard(server, panel="m4", slots=None, etag=etag)
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] >= 1)
        for spec in ({"kind": "black"},
                     {"kind": "fx", "name": "aurora"},
                     {"kind": "gif", "name": "0-particles"}):
            status, _, body = jcall(server, "POST", "/p/m4/show", {**spec, "wait": 0})
            assert status == 400, (spec, body)
            assert "no control channel" in body["error"]
        # a scene made of those steps is refused where it would be started,
        # not skipped step by step at 3am
        jcall(server, "PUT", "/scenes/ctl-only",
              {"steps": [{"kind": "gif", "name": "0-particles", "seconds": 600},
                         {"kind": "black", "name": "black", "seconds": 600}],
               "model": "m4"})
        status, _, body = jcall(server, "POST", "/p/m4/scene", {"scene": "ctl-only"})
        assert status == 400 and "no control channel" in body["error"]
        assert jcall(server, "DELETE", "/scenes/ctl-only")[0] == 200
        # what it can take still works: a catalog piece is a download, not a line
        assert jcall(server, "POST", "/p/m4/show",
                     {"kind": "catalog", "name": "rain-window", "wait": 0})[0] in (200, 202)
    finally:
        board.close()


def test_a_scene_outlives_the_process_that_started_it(server, frame_port):
    """A rollout should resume the wall, not drop it to whatever is on flash."""
    jcall(server, "PUT", "/scenes/persisted",
          {"steps": [{"kind": "fx", "name": "aurora", "seconds": 600},
                     {"kind": "black", "name": "black", "seconds": 600}]})
    jcall(server, "POST", "/p/s3/scene", {"scene": "persisted"})
    jcall(server, "POST", "/p/s3/scene", {"next": True})
    time.sleep(0.4)
    store = server.bakery.stores["s3"]
    path = store.scene_runner.path
    assert json.loads(path.read_text())["at"] in (0, 1)

    fresh = server.mod.SceneRunner(store, path, lambda spec, wait, stop: (200, {}),
                                   lambda spec: {"how": "native"})
    fresh.resume_saved()
    try:
        resumed = fresh.status()
        assert resumed["name"] == "persisted" and resumed["of"] == 2
    finally:
        fresh.cancel("test over")
    jcall(server, "POST", "/p/s3/scene", {"stop": True})
    assert jcall(server, "GET", "/p/s3/status")[2]["scene"] is None
    assert not path.exists()
    assert jcall(server, "DELETE", "/scenes/persisted")[0] == 200


def test_a_catalog_gif_streams_as_frames_without_touching_flash(server, frame_port):
    gifs = [s for s in jcall(server, "GET", "/p/s3/shows")[2]["shows"]
            if s["kind"] == "stream" and s["name"].startswith("gif:")]
    assert gifs and all(set(s["knobs"]) == {"fps", "cap"} for s in gifs)
    name = gifs[0]["name"]
    status, _, body = jcall(server, "POST", "/p/s3/show",
                            {"kind": "stream", "name": name, "wait": 5})
    assert status == 200 and body["landed"], body
    st = jcall(server, "GET", "/p/s3/status")[2]
    assert st["now"]["kind"] == "stream" and st["now"]["name"] == name
    status, hdrs, data = call(server, "GET", "/p/s3/now.gif")
    assert status == 200 and hdrs["X-Now"] == f"stream {name}"
    assert data == server.mod.Handler.catalog.asset(name[4:], "s3").read_bytes()
    for bad in ({"kind": "stream", "name": "gif:no-such-thing"},
                {"kind": "stream", "name": name, "knobs": {"SPEED": 1}}):
        assert jcall(server, "POST", "/p/s3/show", bad)[0] == 400, bad
    jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "stop"})


def test_a_gif_source_plays_at_the_gifs_own_speed(server, tmp_path):
    live, Geometry = server.mod.live, server.mod.geometry.Geometry
    path = tmp_path / "t.gif"
    path.write_bytes(_tiny_gif((64, 64), frames=4))      # 4 frames x 120 ms
    src = live.GifSource(path, Geometry(64, 64))
    assert src.period == pytest.approx(0.48)
    assert src.frame(0.0).shape == (64, 64, 3)
    assert np.array_equal(src.frame(0.13), src.frames[1])
    assert np.array_equal(src.frame(0.48 + 0.25), src.frames[2])   # loops
    with pytest.raises(ValueError):
        live.GifSource(path, Geometry(64, 32))                     # wrong geometry


def test_random_knobs_stay_inside_each_knobs_range(server):
    import random as _random
    rng = _random.Random(1)
    schema = {
        **server.mod.STREAM_BASE_KNOBS,
        "SPEED": {"type": "float", "default": 1.0, "min": 0.2, "max": 3.0, "step": 0.1},
        "PEAK": {"type": "int", "default": 200, "min": 60, "max": 255, "step": 1},
        "MODE": {"type": "enum", "default": "a", "options": ["a", "b", "c"]},
        "MESSAGE": {"type": "str", "default": "hi", "max": 20},
    }
    draws = [server.mod.random_knobs(schema, rng) for _ in range(200)]
    assert all(set(d) == {"SPEED", "PEAK", "MODE"} for d in draws)
    assert all(0.2 <= d["SPEED"] <= 3.0 and 60 <= d["PEAK"] <= 255 for d in draws)
    assert all(isinstance(d["PEAK"], int) for d in draws)
    assert {d["MODE"] for d in draws} == {"a", "b", "c"}
    assert len({d["SPEED"] for d in draws}) > 5                   # it really varies


def test_random_mode_draws_a_new_lap_and_follows_the_scene_rules(server, frame_port, monkeypatch):
    """Random mode is a scene of streamed things only: a fresh lap when one
    ends, never opening on what is up, and the usual scene rules."""
    monkeypatch.setattr(server.mod, "SCENE_LAND_WAIT_S", 0.0)
    for bad in ({"random": {"min_seconds": 2}}, {"random": {"min_seconds": 90, "max_seconds": 60}},
                {"random": {"loud": True}}, {"random": "yes"},
                {"random": {"pool": {"videos": 1}}}, {"random": {"pool": {"gifs": 0}}},
                {"random": {"pool": {"gifs": 11}}}, {"random": {"weights": {"gif:peace": -1}}},
                {"random": {"pool": {"gifs": 1}, "weights": {
                    f"gif:{it['id']}": 0 for it in server.mod.Handler.catalog.items}}}):
        assert jcall(server, "POST", "/p/s3/scene", bad)[0] == 400, bad
    assert jcall(server, "POST", "/p/m4/scene", {"random": True})[0] == 400   # no frame port

    status, _, body = jcall(server, "POST", "/p/s3/scene",
                            {"random": {"min_seconds": 30, "max_seconds": 40}})
    assert status == 200, body
    sc = body["scene"]
    assert sc["name"] == "random" and sc["random"]["pool"] == {
        "patterns": 1.0, "effects": 1.0, "scripts": 1.0, "gifs": 1.0, "baked": 1.0}
    runner = server.bakery.runners["s3"]
    steps = [lf["spec"] for lf in runner._state["leaves"]]
    assert {s["kind"] for s in steps} <= {"stream", "live"}
    assert "text" not in {s["name"] for s in steps} and len(steps) == sc["of"]
    assert all(30 <= s["seconds"] <= 40 for s in steps)

    # Past the last step, a new lap is drawn and it never opens on a repeat.
    first_lap = runner._state["scene"]
    for _ in range(sc["of"] - 1):
        jcall(server, "POST", "/p/s3/scene", {"next": True})
    last = jcall(server, "GET", "/p/s3/status")[2]["scene"]
    assert last["step"] == sc["of"]
    nxt = jcall(server, "POST", "/p/s3/scene", {"next": True})[2]["scene"]
    assert nxt["step"] == 1 and nxt["current"]["name"] != last["current"]["name"]
    assert runner._state["scene"] is not first_lap and nxt["random"] == sc["random"]

    # Off remembers random mode, not one of its picks; a manual show cancels it.
    # (The fake frame port takes one connection, so the panel is pinned on.)
    store = server.bakery.stores["s3"]
    store.now = lambda: {"kind": "stream", "name": "plasma", "knobs": {}}
    try:
        assert server.mod.resume_target(store) == {"random": sc["random"]}
    finally:
        del store.now                                # the class's method again
    jcall(server, "POST", "/p/s3/show", {"kind": "stream", "name": "plasma", "wait": 0})
    assert jcall(server, "GET", "/p/s3/status")[2]["scene"] is None


def test_random_pool_categories_and_weights_decide_what_comes_up(server, frame_port):
    import random as _random
    mod, h = server.mod, server.mod.Handler
    panel = mod.PANEL_INDEX["s3"]
    cats = {c["id"]: c for c in jcall(server, "GET", "/p/s3/random")[2]["categories"]}
    assert list(cats) == ["patterns", "effects", "scripts", "gifs", "baked"]
    assert {i["key"] for i in cats["baked"]["items"]} == {
        "gif:0-particles", "gif:1-lastcall-particles", "gif:2-lastcall-sweep",
        "gif:3-lastcall-plasma", "gif:4-lastcall-fire"}
    assert "live:clock" in {i["key"] for i in cats["scripts"]["items"]}
    assert jcall(server, "GET", "/p/m4/random")[0] == 400

    def lap(raw, seed=3):
        cfg = mod.random_config(raw)
        sc = mod.random_scene(panel, cfg, h.fx, h.catalog, h.scripts, rng=_random.Random(seed))
        return [mod.random_key(s) for s in sc["steps"]]

    gen = lap({"pool": {"patterns": 1, "effects": 1, "scripts": 1}})
    assert gen and not any(k.startswith("gif:") for k in gen)
    gifs = lap({"pool": {"gifs": 1}})
    assert len(gifs) == min(mod.RANDOM_LAP_MAX, max(len(cats["gifs"]["items"]), 8))
    assert all(k in {i["key"] for i in cats["gifs"]["items"]} for k in gifs)
    baked = lap({"pool": {"baked": 1}})
    assert len(baked) == 8 and set(baked) <= {i["key"] for i in cats["baked"]["items"]}
    # Nothing comes back within RANDOM_NO_REPEAT picks while there is choice.
    for keys in (gen, gifs, baked):
        n = min(mod.RANDOM_NO_REPEAT, len(set(keys)) - 1)
        assert all(keys[i] not in keys[max(0, i - n):i] for i in range(len(keys))), keys
    # An item weighing 0 never plays; a heavy category takes most of the lap.
    assert "fx:aurora" not in lap({"pool": {"effects": 1}, "weights": {"fx:aurora": 0}})
    mixed = lap({"pool": {"patterns": 1, "gifs": 9}}, seed=11)
    assert sum(k.startswith("gif:") for k in mixed) > 2 * sum(not k.startswith("gif:") for k in mixed)


def test_a_schedule_can_start_a_random_mix(server, frame_port):
    sched_body = {"label": "mix", "panel": "s3", "when": {"time": "20:00"},
                  "action": {"random": {"pool": {"effects": 2, "scripts": 1}, "min_seconds": 20}}}
    bad = dict(sched_body, panel="m4")
    status, _, out = jcall(server, "POST", "/schedules", bad)
    assert status == 400 and "no frame port" in out["error"]
    status, _, out = jcall(server, "POST", "/schedules",
                           dict(sched_body, action={"random": {"pool": {"nope": 1}}}))
    assert status == 400
    status, _, out = jcall(server, "POST", "/schedules", sched_body)
    assert status == 201, out
    rule = out["rule"]
    assert rule["action"]["random"]["pool"]["effects"] == 2.0
    assert rule["action"]["random"]["pool"]["gifs"] == 0.0
    try:
        out = jcall(server, "POST", f"/schedules/{rule['id']}/run")[2]["rule"]
        assert out["last"]["result"] == "ok" and "random mix" in out["last"]["detail"], out["last"]
        sc = server.bakery.runners["s3"].status()
        assert sc["name"] == "random" and sc["random"] == rule["action"]["random"]
        steps = [lf["spec"] for lf in server.bakery.runners["s3"]._state["leaves"]]
        assert all(s["kind"] == "live" or s["name"].startswith("fx:") for s in steps)
    finally:
        jcall(server, "POST", "/p/s3/scene", {"stop": True})
        assert jcall(server, "DELETE", f"/schedules/{rule['id']}")[0] == 200


def test_a_board_says_why_its_run_started_and_its_last_crash(server):
    """X-Boot (issue #30) lands in /status as the board sent it, and a change
    is logged; a board without it leaves the field alone."""
    report = "reset=SOFTWARE run=STARTUP crashes=2 last=OSError: [Errno 104] @line 2371"
    board = FakeBoard(server, boot=report)
    try:
        assert wait_for(lambda: (jcall(server, "GET", "/p/s3/status")[2].get("boot") or {})
                        .get("report") == report)
        assert jcall(server, "GET", "/p/s3/status")[2]["boot"]["at"]
    finally:
        drop(board, server)
    board = FakeBoard(server)                       # older firmware: no header
    try:
        assert jcall(server, "GET", "/p/s3/status")[2]["boot"]["report"] == report
    finally:
        drop(board, server)


def _m4_with_slots(server, names):
    """The M4 reporting gif slots, so steps naming them resolve as playable."""
    m4 = server.bakery.stores["m4"]
    saved = m4.slots
    m4.slots = [{"kind": "black", "index": 0, "name": "black", "current": True}] + [
        {"kind": "gif", "index": i + 2, "name": n, "current": False}
        for i, n in enumerate(names)]
    return m4, saved


def test_a_scene_plays_another_scene_and_hands_back(server, monkeypatch, tmp_path):
    """A nested scene plays through `times` times and then the outer scene
    moves on: its own loop does not trap the runner, the status names where
    in the nesting the panel is, readiness counts its shows, a restart
    resumes inside it, and it cannot be deleted while something plays it."""
    m4, saved = _m4_with_slots(server, ["a", "b", "c"])
    runner, shown = m4.scene_runner, []
    monkeypatch.setattr(runner, "show",
                        lambda spec, wait, stop: shown.append(spec["name"]) or (200, {}))
    gif = lambda n: {"kind": "gif", "name": n, "seconds": 10}
    try:
        assert jcall(server, "PUT", "/scenes/calm",
                     {"model": "m4", "loop": True, "steps": [gif("a"), gif("b")]})[0] == 200
        # No model: a scene that plays an M4 scene is an M4 scene.
        status, _, body = jcall(server, "PUT", "/scenes/evening", {"loop": False, "steps": [
            gif("c"), {"kind": "scene", "name": "calm", "times": 2},
            {"kind": "black", "seconds": 10}]})
        assert status == 200, body
        assert body["scene"]["model"] == "m4"
        assert body["scene"]["steps"][1] == {"kind": "scene", "name": "calm", "times": 2}

        plan = jcall(server, "GET", "/p/m4/scenes")[2]["scenes"]["evening"]["plan"]
        assert [s["how"] for s in plan["steps"]] == ["slot", "scene", "instant"]
        assert plan["steps"][1]["times"] == 2 and plan["steps"][1]["plan"]["shows"] == 2
        assert plan["shows"] == 4 and plan["ready"] is True and plan["lap_seconds"] == 60

        assert jcall(server, "POST", "/p/m4/scene", {"scene": "evening"})[0] == 200
        for k in range(1, 6):
            assert wait_for(lambda: len(shown) == k), shown
            if k == 4:
                sc = runner.status()
                assert sc["step"] == 4 and sc["of"] == 6
                assert sc["path"] == [{"scene": "evening", "step": 2, "of": 3},
                                      {"scene": "calm", "step": 1, "of": 2}]
                fresh = server.mod.SceneRunner(m4, tmp_path / "scene.json",
                                               lambda spec, wait, stop: (200, {}),
                                               lambda spec: {"how": "slot"})
                shutil.copy(runner.path, fresh.path)
                fresh.resume_saved()
                try:
                    assert fresh.status()["path"] == sc["path"]
                finally:
                    fresh.cancel("test over")
            jcall(server, "POST", "/p/m4/scene", {"next": True})
        assert wait_for(lambda: len(shown) == 6)
        assert shown == ["c", "a", "b", "a", "b", "black"]
        jcall(server, "POST", "/p/m4/scene", {"next": True})   # past the end, no loop
        assert runner.status()["playing"] is False and runner.status()["step"] == 6

        status, _, body = jcall(server, "DELETE", "/scenes/calm")
        assert status == 409 and "evening" in body["error"]
        info = jcall(server, "GET", "/info/scene/calm")[2]
        assert info["used_by"]["scenes"] == ["evening"]
        assert jcall(server, "GET", "/info/scene/evening")[2]["facts"]["seconds"] == 60
    finally:
        jcall(server, "POST", "/p/m4/scene", {"stop": True})
        m4.slots = saved
        jcall(server, "DELETE", "/scenes/evening")
        jcall(server, "DELETE", "/scenes/calm")


def test_nested_scenes_refuse_loops_depth_size_and_other_models(server):
    """Every way a nesting could make a runner that never finishes, or one
    too big to lay out, is refused when it is saved — including an edit to a
    scene that pushes a scene playing it past a limit."""
    m4, saved = _m4_with_slots(server, ["a"])
    mod, made = server.mod, []
    one = [{"kind": "gif", "name": "a", "seconds": 10}]

    def put(name, steps, model="m4"):
        status, _, body = jcall(server, "PUT", f"/scenes/{name}",
                                {"model": model, "steps": steps})
        if status == 200:
            made.append(name)
        return status, body.get("error", "")

    nest = lambda n, times=1: {"kind": "scene", "name": n, "times": times}
    try:
        assert put("d1", one)[0] == 200
        for k in range(2, mod.SCENE_MAX_DEPTH + 1):
            assert put(f"d{k}", [nest(f"d{k - 1}")])[0] == 200
        status, err = put("d5", [nest("d4")])
        assert status == 400 and "nests too deep" in err
        # Deepening d1 would push d4, which plays it, past the limit.
        assert put("leaf", one)[0] == 200
        status, err = put("d1", [nest("leaf")])
        assert status == 400 and "'d4' plays 'd1'" in err

        status, err = put("d1", [nest("d3")])
        assert status == 400 and "'d1' → 'd3' → 'd2' → 'd1' is a loop" in err
        assert put("self", [nest("self")])[1].endswith("a scene cannot contain itself")

        assert put("wide", one * mod.SCENE_MAX_STEPS)[0] == 200
        status, err = put("huge", [nest("wide", mod.SCENE_MAX_TIMES)])
        assert status == 400 and "one lap of this scene is 1280 shows" in err
        assert put("ok-times", [nest("wide", 2)])[0] == 200
        assert put("bad-times", [nest("wide", 0)])[0] == 400
        status, err = put("timed", [{**nest("leaf"), "seconds": 30}])
        assert status == 400 and "seconds has no meaning" in err
        assert "no scene 'ghost'" in put("ghost-user", [nest("ghost")])[1]

        assert jcall(server, "PUT", "/scenes/s3-only",
                     {"model": "s3", "steps": [{"kind": "fx", "name": "aurora",
                                                "seconds": 10}]})[0] == 200
        made.append("s3-only")
        status, err = put("crossed", [nest("s3-only")])
        assert status == 400 and "written for model 's3'" in err
    finally:
        m4.slots = saved
        for name in reversed(made):
            jcall(server, "DELETE", f"/scenes/{name}")


def test_an_outer_shuffle_moves_a_nested_scene_as_one_block(server):
    """Shuffle reorders a scene's own items: a nested scene stays contiguous
    and in its own order, and every lap holds every show exactly once per
    pass."""
    mod = server.mod
    leaf = lambda n: {"kind": "gif", "name": n, "seconds": 10}
    inner = {"steps": [leaf("i1"), leaf("i2"), leaf("i3")], "loop": True, "shuffle": False}
    outer = {"steps": [leaf("o1"), {"kind": "scene", "name": "in", "times": 2, "scene": inner},
                       leaf("o2"), leaf("o3")], "loop": True, "shuffle": True}
    leaves, tree = mod.scene_tree(outer, "out")
    names = [lf["spec"]["name"] for lf in leaves]
    firsts = set()
    for _ in range(200):
        lap = [names[i] for i in mod.scene_lap(tree)]
        assert sorted(lap) == sorted(["o1", "o2", "o3"] + ["i1", "i2", "i3"] * 2)
        start = lap.index("i1")
        assert lap[start:start + 6] == ["i1", "i2", "i3"] * 2
        firsts.add(lap[0])
    assert firsts == {"o1", "o2", "o3", "i1"}     # it does shuffle


def test_sun_times_match_published_tables():
    """Chicago's solstices against the US Naval Observatory's tables, to the
    couple of minutes a sunset rule can tell apart; and the polar night,
    which has no sunset to schedule by."""
    mod = _load_server()
    chicago = ZoneInfo("America/Chicago")
    for day, rise, set_ in ((date(2026, 6, 21), "05:15", "20:29"),
                            (date(2026, 12, 21), "07:15", "16:22")):
        r, s = mod.sun_times(day, 41.88, -87.63)
        for got, want in ((r, rise), (s, set_)):
            local = got.astimezone(chicago)
            assert local.date() == day
            hh, mm = map(int, want.split(":"))
            assert abs((local.hour * 60 + local.minute) - (hh * 60 + mm)) <= 3, (day, local)
    assert mod.sun_times(date(2026, 12, 21), 78.2, 15.6) == (None, None)


def test_a_schedule_fires_once_per_moment_and_says_what_it_missed(tmp_path):
    """The clock is injected: a rule fires on the first tick at or after its
    moment, never twice for one moment, still fires inside the grace after
    a restart, records a moment it was too late for, keeps to its days and
    to wall-clock time across a DST change, and an edit does not fire a
    moment that passed before it."""
    mod = _load_server()
    chicago = ZoneInfo("America/Chicago")
    clock = [datetime(2026, 10, 29, 12, 0, tzinfo=chicago)]
    acted = []
    sched = mod.Schedules(tmp_path / "schedules.json",
                          act=lambda rule: acted.append(rule["id"]) or ("ok", "done"),
                          clock=lambda: clock[0])
    sched.set_site({"lat": 41.88, "lon": -87.63, "tz": "America/Chicago"})
    rule = sched.create({"panel": "m4", "when": {"time": "21:30"},
                         "action": {"power": "off"}}, lambda n: None)
    rid = rule["id"]
    assert rule["next_at"] == "2026-10-29T21:30:00-05:00"

    def at(*args):
        clock[0] = datetime(*args, tzinfo=chicago)
        return sched.tick()

    assert at(2026, 10, 29, 21, 29) == []
    assert at(2026, 10, 29, 21, 30, 10) == [rid]
    assert at(2026, 10, 29, 21, 31) == []
    assert sched.view(rid)["last"]["result"] == "ok"
    # Down over the moment, back four minutes later: still fires.
    assert at(2026, 10, 30, 21, 34) == [rid]
    # Back forty minutes later: too late, and it says so.
    assert at(2026, 10, 31, 22, 10) == []
    last = sched.view(rid)["last"]
    assert last["result"] == "missed" and "21:30" in last["detail"]
    # Across the fall-back change (Nov 1) 21:30 stays 21:30 local.
    assert sched.view(rid)["next_at"] == "2026-11-01T21:30:00-06:00"
    assert at(2026, 11, 1, 21, 30, 5) == [rid]
    # Weekdays only: Saturday Nov 7 is skipped, Monday Nov 9 is next.
    sched.replace(rid, {"panel": "m4", "when": {"time": "21:30"},
                        "days": ["mon", "tue", "wed", "thu", "fri"],
                        "action": {"power": "off"}}, lambda n: None)
    clock[0] = datetime(2026, 11, 7, 12, 0, tzinfo=chicago)
    assert sched.view(rid)["next_at"] == "2026-11-09T21:30:00-06:00"
    # An edit at 21:45 does not fire the 21:30 that passed before it.
    clock[0] = datetime(2026, 11, 9, 21, 45, tzinfo=chicago)
    sched.replace(rid, {"panel": "m4", "when": {"time": "21:30"},
                        "action": {"power": "off"}}, lambda n: None)
    assert sched.tick() == []
    # Sunset, fifteen minutes early: Nov 10 sunset in Chicago is ~16:35.
    sun = sched.create({"panel": "m4", "when": {"sun": "sunset", "offset_minutes": -15},
                        "action": {"power": "on"}}, lambda n: None)
    nxt = datetime.fromisoformat(sun["next_at"])
    assert nxt.date() == date(2026, 11, 10) and abs(nxt.hour * 60 + nxt.minute - 980) <= 3
    assert acted == [rid] * 3 + []
    # Persisted: a fresh store reads the same rules and last results.
    again = mod.Schedules(tmp_path / "schedules.json", clock=lambda: clock[0])
    again.load()
    assert again.view(rid)["last"]["result"] == "ok" and again.site["tz"] == "America/Chicago"


def test_schedules_api_checks_rules_and_acts_like_the_page(server):
    """Rules are checked against the boards and scenes they name; a rule's
    action is the page's own Play / Off; a scene a rule starts cannot be
    deleted from under it; a board's status names its next scheduled act."""
    m4, saved = _m4_with_slots(server, ["a"])
    sched = server.mod.Handler.schedules
    assert jcall(server, "PUT", "/scenes/nightly",
                 {"model": "m4", "steps": [{"kind": "gif", "name": "a", "seconds": 60}]})[0] == 200
    try:
        bad = [({"panel": "m4", "when": {"time": "25:00"}, "action": {"power": "off"}}, "HH:MM"),
               ({"panel": "m4", "when": {"sun": "sunset"}, "action": {"power": "off"}},
                "location first"),
               ({"panel": "m4", "when": {"time": "21:00"}, "action": {"scene": "ghost"}},
                "no scene 'ghost'"),
               ({"panel": "s3", "when": {"time": "21:00"}, "action": {"scene": "nightly"}},
                "written for model 'm4'"),
               ({"panel": "m4", "when": {"time": "21:00"}, "days": [],
                 "action": {"power": "on"}}, "non-empty"),
               ({"panel": "m4", "when": {"time": "21:00"}, "action": {"power": "dim"}},
                "action is")]
        for body, why in bad:
            status, _, out = jcall(server, "POST", "/schedules", body)
            assert status == 400 and why in out["error"], (body, out)
        assert jcall(server, "PUT", "/site", {"lat": 91, "lon": 0})[0] == 400
        assert jcall(server, "PUT", "/site", {"lat": 41.88})[0] == 400
        site = jcall(server, "PUT", "/site", {"lat": 41.88, "lon": -87.63,
                                              "tz": "America/Chicago"})[2]
        assert site["tz_from"] == "site" and site["sun"]["sunset"]
        dusk = jcall(server, "POST", "/schedules",
                     {"label": "dusk", "panel": "m4", "when": {"sun": "sunset"},
                      "action": {"power": "on"}})[2]["rule"]
        status, _, out = jcall(server, "PUT", "/site", {"lat": None, "lon": None})
        assert status == 400 and "dusk follow the sun" in out["error"]
        assert jcall(server, "DELETE", f"/schedules/{dusk['id']}")[0] == 200

        status, _, out = jcall(server, "POST", "/schedules",
                               {"label": "night", "panel": "64x32", "when": {"time": "23:00"},
                                "action": {"scene": "nightly"}})
        assert status == 201, out
        rule = out["rule"]
        assert rule["panel"] == "m4" and rule["next_at"] and rule["last"] is None
        nxt = jcall(server, "GET", "/status")[2]["panels"]["m4"]["schedule"]["next"]
        assert nxt["id"] == rule["id"] and nxt["action"] == {"scene": "nightly"}
        assert [r["id"] for r in jcall(server, "GET", "/schedules?panel=m4")[2]["rules"]] \
            == [rule["id"]]
        assert jcall(server, "GET", "/schedules?panel=s3")[2]["rules"] == []

        status, _, out = jcall(server, "DELETE", "/scenes/nightly")
        assert status == 409 and "night" in out["error"]

        # Run now: the scene starts though the board holds no stream, and
        # the rule says it will play when the board is back.
        out = jcall(server, "POST", f"/schedules/{rule['id']}/run")[2]["rule"]
        assert out["last"]["result"] == "ok" and "not connected" in out["last"]["detail"]
        assert m4.scene_runner.status()["name"] == "nightly"
        # Nor has it reported since a restart: still started, as a resumed
        # scene would be — the first local run refused every step here.
        m4.slots = None
        jcall(server, "POST", "/p/m4/scene", {"stop": True})
        out = jcall(server, "POST", f"/schedules/{rule['id']}/run")[2]["rule"]
        assert out["last"]["result"] == "ok", out["last"]
        assert m4.scene_runner.status()["name"] == "nightly"
        # Off needs the board: the failure is the rule's to show.
        off = jcall(server, "POST", "/schedules",
                    {"panel": "m4", "when": {"time": "23:30"}, "action": {"power": "off"}})[2]
        out = jcall(server, "POST", f"/schedules/{off['rule']['id']}/run")[2]["rule"]
        assert out["last"]["result"] == "error" and "no /stream" in out["last"]["detail"]

        assert jcall(server, "DELETE", f"/schedules/{rule['id']}")[0] == 200
        assert jcall(server, "DELETE", f"/schedules/{off['rule']['id']}")[0] == 200
        assert jcall(server, "GET", f"/schedules/{rule['id']}")[0] == 404
    finally:
        jcall(server, "POST", "/p/m4/scene", {"stop": True})
        m4.slots = saved
        for r in list(sched.rules):
            sched.delete(r)
        jcall(server, "DELETE", "/scenes/nightly")
        jcall(server, "PUT", "/site", {"lat": None, "lon": None, "tz": None})


def test_firmware_is_served_with_the_digests_the_board_checks(server):
    """The M4 pulls its own code.py: the stripped loader with the compiled
    program inside, an ETag to remember, and an adler32 it can recompute
    without hashlib."""
    loader = (ROOT / "boards" / "matrixportal-m4" / "code.py").read_text()
    on_disk = m4_bundle(loader, FAKE_MPY)
    status, hdrs, body = call(server, "GET", "/firmware/m4/code.py")
    assert status == 200
    assert body == on_disk
    assert hdrs["Content-Type"].startswith("text/x-python")
    assert int(hdrs["X-Firmware-Adler32"]) == zlib.adler32(body) & 0xFFFFFFFF
    assert int(hdrs["X-Firmware-Bytes"]) == len(body)
    assert hdrs["ETag"]

    # The hourly poll: nothing changed, so nothing is downloaded.
    status, hdrs304, body304 = call(server, "GET", "/firmware/m4/code.py",
                                    headers={"If-None-Match": hdrs["ETag"]})
    assert status == 304
    assert body304 == b""
    assert hdrs304["ETag"] == hdrs["ETag"]

    # The board may know itself by geometry; same file either way.
    assert call(server, "GET", "/firmware/64x32/code.py")[2] == on_disk

    listed = jcall(server, "GET", "/firmware")[2]["firmware"]
    entry = next(f for f in listed if f["panel"] == "m4")
    assert entry["etag"] == hdrs["ETag"] and entry["bytes"] == len(on_disk)
    assert entry["adler32"] == zlib.adler32(on_disk) & 0xFFFFFFFF
    assert entry["mpy"] == "m4app.mpy" and entry["mpy_bytes"] == len(FAKE_MPY)
    # The S3 compiles its own source (2 MB of PSRAM): no blob, nothing listed.
    s3 = next(f for f in listed if f["panel"] == "s3")
    assert "mpy" not in s3
    assert call(server, "GET", "/firmware/s3/code.py")[2] == strip_source(
        (ROOT / "boards" / "matrixportal-s3" / "code.py").read_text()).encode()


def test_a_new_compiled_program_is_a_new_firmware(server):
    """The board decides whether to download by ETag alone, so the ETag has
    to move when only the .mpy did — the loader's source does not change
    between most releases."""
    mpy_path = server.mod.FIRMWARE_ROOT / "matrixportal-m4" / "m4app.mpy"
    before = call(server, "GET", "/firmware/m4/code.py")[1]["ETag"]
    mpy_path.write_bytes(FAKE_MPY + b"\x00")
    try:
        status, hdrs, body = call(server, "GET", "/firmware/m4/code.py",
                                  headers={"If-None-Match": before})
        assert status == 200 and hdrs["ETag"] != before
        assert body.endswith(b"#mpy-end\n") and f"#mpy-begin {len(FAKE_MPY) + 1}\n".encode() in body
    finally:
        mpy_path.write_bytes(FAKE_MPY)


def test_a_panel_with_no_firmware_in_the_image_is_a_404(server, tmp_path):
    """An image built without a board's directory must say so, not serve
    another panel's code. And an M4 directory without the compiled program
    is no M4 firmware either: a loader with nothing to extract would run
    whatever stale /m4app.mpy the board has, or nothing."""
    (tmp_path / "matrixportal-m4").mkdir()
    shutil.copy(ROOT / "boards" / "matrixportal-m4" / "code.py",
                tmp_path / "matrixportal-m4" / "code.py")
    srv = server.mod
    before = srv.FIRMWARE_ROOT
    srv.FIRMWARE_ROOT = tmp_path
    try:
        status, _, payload = jcall(server, "GET", "/firmware/m4/code.py")
        assert status == 404 and "m4app.mpy" in payload["error"]
        assert jcall(server, "GET", "/p/m4/status")[2]["firmware"]["available"] is None
        status, _, payload = jcall(server, "GET", "/firmware/s3/code.py")
        assert status == 404 and "s3" in payload["error"]
        assert jcall(server, "GET", "/firmware")[2]["firmware"] == []
        (tmp_path / "matrixportal-m4" / "m4app.mpy").write_bytes(FAKE_MPY)
        assert call(server, "GET", "/firmware/m4/code.py")[0] == 200
        assert [f["panel"] for f in jcall(server, "GET", "/firmware")[2]["firmware"]] == ["m4"]
    finally:
        srv.FIRMWARE_ROOT = before


def test_the_loader_reads_back_exactly_what_m4_bundle_wrote(tmp_path):
    """The framing is a contract between ledwall.firmware.m4_bundle and the
    loader's reader on the board. Run that reader (its two functions and
    two constants, lifted from the source) over a bundle and get the .mpy
    back byte for byte, including a payload whose last line is a partial
    base64 group."""
    src = (ROOT / "boards" / "matrixportal-m4" / "code.py").read_text()
    tree = ast.parse(src)
    keep = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in ("_open_blob", "_chunks"))
            or (isinstance(n, ast.Assign) and n.targets[0].id in ("BEGIN", "END"))]
    assert len(keep) == 4
    reader = compile(ast.Module(body=keep, type_ignores=[]), "loader", "exec")
    for i, payload in enumerate((FAKE_MPY, b"C\x06\x00\x1f" + bytes(range(256)) * 9 + b"\x01")):
        bundle = tmp_path / f"code{i}.py"
        bundle.write_bytes(m4_bundle(src, payload))
        ns = {"SELF": str(bundle)}
        exec(reader, ns)
        fh, want = ns["_open_blob"]()
        try:
            got = b"".join(ns["_chunks"](fh))
        finally:
            fh.close()
        assert (want, got) == (len(payload), payload)
    with pytest.raises(ValueError):
        m4_bundle(src, b"")


# ---- flash gif slots: replacing what the board's own carousel plays ----------

def m4_slots(*names):
    """An M4's X-Slots: black, the served loop, then one gif slot per name."""
    words = ["*black:0:black", "server:1:server"]
    words += [f"gif:{i + 2}:{n}" for i, n in enumerate(names)]
    return " ".join(words)


def m4_board(server, *names):
    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots(*names))
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] >= 1)
    return board


def slot_rows(server, panel="m4"):
    return {s["name"]: s for s in jcall(server, "GET", f"/p/{panel}/gifs")[2]["slots"]}


def test_installing_a_catalog_piece_tells_the_board_to_pull_it(server):
    """The server stores the file and queues `pull`; the board fetches it by
    name and says so in its next X-Slots, which is the only landing proof."""
    asset = call(server, "GET", "/catalog/rain-window.gif?panel=m4")[2]
    board = m4_board(server)
    out = {}

    def board_acts():
        out["line"] = board.line()
        board.close()
        time.sleep(0.3)
        out["second"] = m4_board(server, "rain")

    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "POST", "/p/m4/gifs",
                            {"name": "rain", "catalog": "rain-window", "wait": 10})
    t.join()
    try:
        assert status == 200, body
        assert out["line"] == "CTL pull rain"
        assert body["landed"] is True and body["queued"] == ["pull rain"]
        assert body["source"] == {"kind": "catalog", "name": "rain-window"}
        assert body["bytes"] == len(asset)

        # The data plane: the bytes the board just pulled, and a second pull
        # that costs nothing.
        st, hdrs, raw = call(server, "GET", "/p/m4/gifs/rain.gif")
        assert st == 200 and raw == asset
        assert hdrs["ETag"] == body["etag"]
        st304, _, empty = call(server, "GET", "/p/m4/gifs/rain.gif",
                               headers={"If-None-Match": hdrs["ETag"]})
        assert st304 == 304 and empty == b""

        listing = jcall(server, "GET", "/p/m4/gifs")[2]
        assert listing["max_files"] == server.mod.SLOT_MAX_FILES
        assert listing["used_bytes"] == len(asset)
        row = next(s for s in listing["slots"] if s["name"] == "rain")
        assert row["on_board"] is True and row["bytes"] == len(asset)
    finally:
        out["second"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)
    assert jcall(server, "GET", "/p/m4/gifs/nope.gif")[0] == 404


def test_a_live_script_bakes_into_a_slot_as_a_loop_at_panel_geometry(server):
    """The whole point of the renderer: something generative on a board that
    cannot take frames. The slot is pending until the board reports it."""
    board = m4_board(server, "rain")
    try:
        status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "crawl", "live": "ticker", "seconds": 2,
                                 "fps": 5, "colors": 32,
                                 "knobs": {"MESSAGE": "SLOT"}, "wait": 0})
        assert status == 202, body
        assert body["landed"] is False and body["queued"] == ["pull crawl"]
        assert body["source"] == {"kind": "live", "name": "ticker"}
        assert board.line() == "CTL pull crawl"

        raw = call(server, "GET", "/p/m4/gifs/crawl.gif")[2]
        im = Image.open(io.BytesIO(raw))
        assert im.size == (64, 32)
        # PIL drops frames identical to their predecessor, so this counts
        # motion, not the 10 the renderer handed it.
        assert sum(1 for _ in ImageSequence.Iterator(im)) > 1
        assert len(raw) == body["bytes"]
        row = slot_rows(server)["crawl"]
        assert row["bytes"] == len(raw) and row["on_board"] is False

        for bad in ({"name": "nope", "live": "ticker", "seconds": 90},
                    {"name": "nope", "live": "ticker", "fps": 99},
                    {"name": "nope", "live": "ticker", "colors": 2},
                    {"name": "nope", "live": "ticker", "knobs": {"NOPE": 1}},
                    {"name": "nope", "live": "no-such-script"},
                    {"name": "nope", "pattern": "plasma", "knobs": {"NOPE": 1}},
                    {"name": "Nope", "pattern": "plasma"},
                    {"name": "nope", "pattern": "plasma", "catalog": "rain-window"},
                    {"name": "nope", "catalog": "rain-window", "fps": 10},
                    {"name": "nope"}):
            assert jcall(server, "POST", "/p/m4/gifs", bad)[0] == 400, bad
        assert "nope" not in slot_rows(server)
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_dry_run_quotes_the_install_and_the_install_sends_what_was_quoted(
        server, monkeypatch):
    """The install sheet's numbers come from the bytes themselves, so a bake
    is rendered to quote it; the install that follows must send exactly
    those bytes, rendered once. A dry run writes and relays nothing, and a
    full board is an answer (what to replace), not a refusal."""
    mod = server.mod
    renders = []
    real = mod.bake_slot_gif
    monkeypatch.setattr(mod, "bake_slot_gif",
                        lambda *a, **k: renders.append(a[1]) or real(*a, **k))
    store = server.bakery.stores["m4"]
    board = m4_board(server, "rain")
    spec = {"name": "quoted", "live": "ticker", "seconds": 2, "fps": 5, "colors": 32,
            "knobs": {"MESSAGE": "QUOTE"}}
    try:
        before = jcall(server, "GET", "/p/m4/gifs")[2]
        status, _, q = jcall(server, "POST", "/p/m4/gifs", {**spec, "dry_run": True})
        assert status == 200, q
        assert q["dry_run"] is True and q["fits"] is True and q["replaces"] is None
        assert q["free_before"] == before["free_bytes"]
        assert q["free_after"] == before["free_bytes"] - q["bytes"]
        assert q["slots_after"] == len(before["slots"]) + 1
        assert q["wear"]["erases"] == mod.WEAR_ERASES["slot"]
        assert "quoted" not in slot_rows(server) and store.ctl_queue == []

        status, _, body = jcall(server, "POST", "/p/m4/gifs", {**spec, "wait": 0})
        assert status == 202, body
        assert body["bytes"] == q["bytes"] and renders == ["ticker"]
        assert board.line() == "CTL pull quoted"

        filler = {f"fill-{i}": {"bytes": 1, "etag": '"f"', "at": "2026-11-01T00:00:00+00:00",
                                "source": {"kind": "catalog", "name": "x"}}
                  for i in range(mod.SLOT_MAX_FILES)}
        store.gifs.items.update(filler)
        status, _, full = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "one-more", "catalog": "rain-window",
                                 "dry_run": True})
        assert status == 200 and full["fits"] is False
        assert any("replace one" in r for r in full["refusals"])
        assert jcall(server, "POST", "/p/m4/gifs",
                     {"name": "one-more", "catalog": "rain-window", "wait": 0})[0] == 400
    finally:
        for k in [k for k in store.gifs.items if k.startswith("fill-") or k == "quoted"]:
            del store.gifs.items[k]
        store.pending_pulls.pop("quoted", None)
        store.gifs.file("quoted").unlink(missing_ok=True)
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_fit_frame_squashes_row_pairs_or_crops_the_middle(server):
    """64x64 onto 64x32: squash averages rows 2i and 2i+1, crop keeps rows
    16..47. Rows carry their own index so a wrong row shows up as a value."""
    mod = server.mod
    px = np.repeat((np.arange(64, dtype=np.uint8) * 2)[:, None, None], 64, axis=1)
    px = np.repeat(px, 3, axis=2)
    m4 = mod.PANEL_INDEX["m4"].geo
    squash = mod.fit_frame(px, m4, "squash")
    crop = mod.fit_frame(px, m4, "crop")
    assert squash.shape == crop.shape == (32, 64, 3)
    assert squash.dtype == np.uint8
    assert list(squash[:, 0, 0]) == [4 * i + 1 for i in range(32)]   # mean(4i, 4i+2)
    assert list(crop[:, 0, 0]) == [2 * (16 + i) for i in range(32)]
    assert mod.fit_frame(px, mod.PANEL_INDEX["s3"].geo, "squash") is px


def test_an_effect_bakes_into_a_slot_fitted_to_the_panel(server):
    """The M4 has no effect engine: an effect reaches it only as a loop the
    server renders at 64x64, warms up, and fits to 64x32. The source row
    keeps what a rebake needs, and the slot counts as the effect for what is
    showing and for which presets play it."""
    mod = server.mod
    store = server.bakery.stores["m4"]
    board = m4_board(server, "rain")
    made = []
    try:
        gifs = {}
        for fit in ("squash", "crop"):
            name = f"aurora-{fit}"
            status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                    {"name": name, "fx": "aurora", "fit": fit,
                                     "seconds": 2, "fps": 5, "colors": 32,
                                     "knobs": {"PEAK": 201}, "wait": 0})
            assert status == 202, body
            made.append(name)
            assert board.line() == f"CTL pull {name}"
            # PEAK 201 snaps to the knob's step of 5; no WARMUP_S on aurora
            assert body["source"] == {"kind": "fx", "name": "aurora",
                                      "knobs": {"PEAK": 200}, "fit": fit,
                                      "warmup_s": mod.SLOT_WARMUP_DEFAULT_S,
                                      "seconds": 2.0, "fps": 5, "colors": 32}
            assert slot_rows(server)[name]["source"] == body["source"]
            raw = call(server, "GET", f"/p/m4/gifs/{name}.gif")[2]
            im = Image.open(io.BytesIO(raw))
            assert im.size == (64, 32) and im.n_frames > 1
            gifs[fit] = raw
        assert gifs["squash"] != gifs["crop"]

        # The effect's own WARMUP_S is the default; the request's overrides it;
        # an unspecified fit is squash.
        status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "ripples", "fx": "ripples", "seconds": 2,
                                 "fps": 2, "colors": 16, "wait": 0})
        assert status == 202, body
        made.append("ripples")
        assert board.line() == "CTL pull ripples"
        assert body["source"]["warmup_s"] == 15.0 and body["source"]["fit"] == "squash"
        status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "ripples", "fx": "ripples", "seconds": 2,
                                 "fps": 2, "colors": 16, "warmup": 0, "wait": 0})
        assert status == 202 and body["source"]["warmup_s"] == 0.0, body
        assert board.line() == "CTL pull ripples"

        for bad in ({"name": "nope", "fx": "no-such-effect"},
                    {"name": "nope", "fx": "aurora", "knobs": {"NOPE": 1}},
                    {"name": "nope", "fx": "aurora", "knobs": {"PEAK": "high"}},
                    {"name": "nope", "fx": "aurora", "fit": "stretch"},
                    {"name": "nope", "fx": "aurora", "warmup": 61},
                    {"name": "nope", "fx": "aurora", "pattern": "plasma"},
                    {"name": "nope", "live": "ticker", "fit": "crop"},
                    {"name": "nope", "pattern": "plasma", "warmup": 1},
                    {"name": "nope", "catalog": "rain-window", "fit": "crop"}):
            status, _, body = jcall(server, "POST", "/p/m4/gifs", bad)
            assert status == 400, (bad, body)
        assert "nope" not in slot_rows(server)
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)

    saved = (store.slots, store.streams)
    try:
        # The board on that slot is showing the effect, not an unknown gif.
        store.slots = [{"kind": "gif", "index": 2, "name": "aurora-crop", "current": True}]
        store.streams = 1
        assert mod.visual_on(store, mod.Handler.catalog)[0] == ("fx", "aurora")
        # A preset playing the slot is an input that plays the effect.
        mod.Handler.presets.items["Aurora m4"] = {"kind": "gif", "name": "aurora-crop",
                                                  "panel": "m4"}
        assert "Aurora m4" in _info(server, "fx", "aurora")["used_by"]["presets"]
    finally:
        store.slots, store.streams = saved
        mod.Handler.presets.items.pop("Aurora m4", None)
        for name in made:
            store.gifs.drop(name)


def test_slots_are_refused_past_the_count_and_past_the_flash_budget(server):
    """Both limits are the board's, not the server's: it holds every slot on
    one small filesystem, beside the loop the server already serves it."""
    srv = server.mod
    jcall(server, "PUT", "/catalog/slot-dot.gif", _tiny_gif((64, 32)),
          {"Content-Type": "image/gif"})
    slots = server.bakery.stores["m4"].gifs
    board = m4_board(server, "rain")
    fillers = []
    try:
        while len(slot_rows(server)) < srv.SLOT_MAX_FILES:
            name = "filler-%d" % len(slot_rows(server))
            status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                    {"name": name, "catalog": "slot-dot", "wait": 0})
            assert status == 202, body
            fillers.append(name)
        status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "one-too-many", "catalog": "slot-dot",
                                 "wait": 0})
        assert status == 400, body
        assert str(srv.SLOT_MAX_FILES) in body["error"]
        assert "one-too-many" not in slot_rows(server)
    finally:
        for name in fillers:
            slots.drop(name)

    # Now the bytes. The budget is the board's own report: free space, less
    # the margin and the cap kept in reserve for a full-size served loop,
    # plus the slots it says it is already holding. A manifest row the board
    # has not pulled yet is not on that flash, so it is charged against the
    # room — add it to the figure reported to get exactly 1000 bytes free.
    try:
        asset = call(server, "GET", "/catalog/rain-window.gif?panel=m4")[2]
        view = jcall(server, "GET", "/p/m4/gifs")[2]
        used = view["used_bytes"]
        pending = sum(s["bytes"] for s in view["slots"] if not s["on_board"])
        call(server, "GET", "/p/m4/gifs/rain.gif",
             headers={"X-Flash-Free": str(srv.FLASH_MARGIN
                                          + srv.PANEL_INDEX["m4"].cap
                                          + pending + 1000)})
        assert jcall(server, "GET", "/p/m4/gifs")[2]["free_bytes"] == 1000
        status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "overflow", "catalog": "rain-window",
                                 "wait": 0})
        assert status == 413, body
        for number in (len(asset), used, used + len(asset), used + 1000):
            assert str(number) in body["error"], (number, body["error"])
        assert "overflow" not in slot_rows(server)
    finally:
        call(server, "GET", "/p/m4/gifs/rain.gif",
             headers={"X-Flash-Free": "2000000"})
        board.close()
        jcall(server, "DELETE", "/catalog/slot-dot")
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_deleting_a_slot_queues_drop_and_takes_the_file_with_it(server):
    path = server.bakery.stores["m4"].gifs.file("rain")
    assert path.exists()
    board = m4_board(server, "rain", "crawl")
    out = {}

    def board_acts():
        out["line"] = board.line()
        board.close()
        time.sleep(0.3)
        out["second"] = m4_board(server, "crawl")

    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "DELETE", "/p/m4/gifs/rain?wait=10")
    t.join()
    try:
        assert status == 200, body
        assert out["line"] == "CTL drop rain"
        assert body["landed"] is True and body["deleted"] is True
        assert not path.exists()
        assert "rain" not in slot_rows(server)
        assert jcall(server, "DELETE", "/p/m4/gifs/rain")[0] == 404
        assert jcall(server, "GET", "/p/m4/gifs/rain.gif")[0] == 404
    finally:
        out["second"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_the_slot_budget_follows_the_boards_flash_report(server):
    """The budget is the board's free-space report, not the static cap: a
    file the server never put there eats room it can never get back, and a
    manifest row only counts as flash the server owns once the board says it
    is holding it."""
    srv = server.mod
    jcall(server, "PUT", "/catalog/slot-dot.gif", _tiny_gif((64, 32)),
          {"Content-Type": "image/gif"})
    reserve = srv.FLASH_MARGIN + srv.PANEL_INDEX["m4"].cap
    board = m4_board(server, "0-particles")  # a leftover from a USB copy
    try:
        status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "budget-probe", "catalog": "slot-dot",
                                 "wait": 0})
        assert status == 202, body
        probe = slot_rows(server)["budget-probe"]["bytes"]
        board.close()
        time.sleep(0.3)
        # Now the board says it holds the probe as well as the stray file.
        board = m4_board(server, "0-particles", "budget-probe")
        view = jcall(server, "GET", "/p/m4/gifs")[2]
        pending = sum(s["bytes"] for s in view["slots"] if not s["on_board"])

        def report(free):
            call(server, "GET", "/p/m4/gifs/budget-probe.gif",
                 headers={"X-Flash-Free": str(free)})
            return jcall(server, "GET", "/p/m4/gifs")[2]

        view = report(reserve + pending + 300)
        assert view["free_bytes"] == 300
        # The stray file is named rather than hidden, and it is not part of
        # the budget: dropping it from the report changes nothing.
        assert view["unmanaged"] == [{"name": "0-particles", "index": 2,
                                      "current": False}]
        board.close()
        time.sleep(0.3)
        board = m4_board(server, "budget-probe")
        assert report(reserve + pending + 300)["free_bytes"] == 300
        assert jcall(server, "GET", "/p/m4/gifs")[2]["unmanaged"] == []
        # A manifest row the board stops reporting is pending again, and its
        # bytes come straight back out of the budget.
        board.close()
        time.sleep(0.3)
        board = m4_board(server)
        assert report(reserve + pending + 300)["free_bytes"] == 300 - probe
        # 300 bytes of room against a 700 KB static cap: the piece the old
        # budget would have taken is refused, with the board's own figure.
        asset = call(server, "GET", "/catalog/rain-window.gif?panel=m4")[2]
        assert 300 < len(asset) < srv.PANEL_INDEX["m4"].cap
        status, _, body = jcall(server, "POST", "/p/m4/gifs",
                                {"name": "too-big", "catalog": "rain-window",
                                 "wait": 0})
        assert status == 413, body
        assert "reported free" in body["error"]
        assert "too-big" not in slot_rows(server)
    finally:
        server.bakery.stores["m4"].gifs.drop("budget-probe")
        server.bakery.stores["m4"].note_device(2000000)
        board.close()
        jcall(server, "DELETE", "/catalog/slot-dot")
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_file_the_server_never_put_there_can_still_be_dropped(server):
    """The flash is the server's to account for, so the files on it that it
    did not install are deletable too — the same relay, no manifest row to
    forget, and `managed: false` so the caller can tell the two apart."""
    before = slot_rows(server)
    board = m4_board(server, "0-particles")
    out = {}

    def board_acts():
        while True:
            line = board.line()
            if line.startswith("CTL drop"):
                out["line"] = line
                break
        board.close()
        time.sleep(0.3)
        out["second"] = m4_board(server)

    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "DELETE", "/p/m4/gifs/0-particles?wait=10")
    t.join()
    try:
        assert status == 200, body
        assert out["line"] == "CTL drop 0-particles"
        assert body["landed"] is True and body["managed"] is False
        assert "bytes" not in body
        assert slot_rows(server) == before
        status, _, body = jcall(server, "DELETE", "/p/m4/gifs/never-existed")
        assert status == 404, body
    finally:
        out["second"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_the_s3_drops_a_usb_playlist_file_over_wifi(server):
    """The S3's /gifs used to be USB-only, and DELETE answered 400 while the
    UI kept offering the button. Its firmware now takes `drop`, so the S3's
    own numbered playlist files go the same way as the M4's."""
    holding = ("*black:0:black server:1:server gif:2:1-lastcall-particles "
               "gif:3:2-lastcall-sweep fx:4:aurora")
    etag = call(server, "GET", "/p/s3/current.gif")[1].get("ETag")
    board = FakeBoard(server, panel="s3", etag=etag, slots=holding)
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] >= 1)
    out = {}

    def board_acts():
        while True:
            line = board.line()
            if line.startswith("CTL drop"):
                out["line"] = line
                break
        board.close()
        time.sleep(0.3)
        out["second"] = FakeBoard(server, panel="s3", etag=etag, slots=holding.replace(
            "gif:2:1-lastcall-particles gif:3:2-lastcall-sweep fx:4:aurora",
            "gif:2:2-lastcall-sweep fx:3:aurora"))

    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "DELETE", "/p/s3/gifs/1-lastcall-particles?wait=10")
    if status != 200:
        board.close()  # no drop is coming: end the board thread's read
    t.join()
    assert status == 200, body
    try:
        assert out["line"] == "CTL drop 1-lastcall-particles"
        assert body["landed"] is True and body["managed"] is False
        unmanaged = jcall(server, "GET", "/p/s3/gifs")[2]["unmanaged"]
        assert [u["name"] for u in unmanaged] == ["2-lastcall-sweep"]
    finally:
        out["second"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)



def test_a_slot_needs_a_board_holding_the_stream(server):
    """Nothing to relay `pull` to is a 409 — but the file is stored, so the
    same POST once the board is back is all it takes."""
    status, _, body = jcall(server, "POST", "/p/m4/gifs",
                            {"name": "offline", "catalog": "rain-window", "wait": 0})
    assert status == 409, body
    assert "offline.gif is stored here" in body["error"]
    assert slot_rows(server)["offline"]["on_board"] is False
    server.bakery.stores["m4"].gifs.drop("offline")


# ---- remote restart, and which firmware a board is running ------------------

def image_firmware_etag(server, panel="m4"):
    """The ETag of the code.py this image would hand that board."""
    listed = jcall(server, "GET", "/firmware")[2]["firmware"]
    return next(f["etag"] for f in listed if f["panel"] == panel)


def panel_firmware(server, panel="m4"):
    return jcall(server, "GET", f"/p/{panel}/status")[2]["firmware"]


def test_a_reboot_lands_when_the_board_comes_back(server):
    """A restart is the one command that cannot be acknowledged — the board
    drops the stream while acting on it — so landing is the return trip: a
    second X-Slots report, which only a booted board on WiFi can send."""
    board = m4_board(server)
    out = {}

    def board_acts():
        out["line"] = board.line()
        board.close()
        time.sleep(0.3)
        out["second"] = m4_board(server)

    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "POST", "/p/m4/reboot",
                            {"hard": False, "wait": 10})
    t.join()
    try:
        assert status == 200, body
        assert out["line"] == "CTL reload"
        assert body["command"] == "reload" and body["queued"] == ["reload"]
        assert body["hard"] is False and body["landed"] is True
        assert body["evidence"]["slots_reported_since"] is True
        assert body["evidence"]["waited_s"] < 10
    finally:
        out["second"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_hard_reboot_relays_the_verb_that_reruns_boot_py(server):
    """`reboot` is microcontroller.reset(): boot.py runs again and the
    rollback counter gets its exercise. Nothing reconnects inside the wait
    here, so the answer has to be a 202 that says it may still be booting."""
    board = m4_board(server)
    try:
        status, _, body = jcall(server, "POST", "/p/m4/reboot",
                                {"hard": True, "wait": 0})
        assert status == 202, body
        assert board.line() == "CTL reboot"
        assert body["command"] == "reboot" and body["hard"] is True
        assert body["landed"] is False and "booting" in body["note"]
        assert "boot.py" in body["note"]
        assert jcall(server, "POST", "/p/m4/reboot", {"hard": "yes"})[0] == 400
        assert jcall(server, "POST", "/p/m4/reboot", {"wait": 999})[0] == 400
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def _m4_reports(server, slots):
    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    return FakeBoard(server, panel="m4", etag=etag, slots=slots)


def test_a_switch_the_m4_answers_with_black_is_reloaded_into_the_slot(server):
    """Out of heap, the M4 saves the requested slot, fails to open it and
    reconnects on black. One reload boots it into the saved slot with a fresh
    heap. Without this the sunset power-on left the M4 dark two evenings
    running (2026-10-27, 10-28; gitops #1506)."""
    first = m4_board(server, "rain")
    out = {}

    def board_acts():
        out["asked"] = first.line()
        first.close()
        parked = _m4_reports(server, "*black:0:black server:1:server gif:2:rain")
        try:
            out["then"] = parked.line(timeout=12)  # a reload, or nothing at all
        except OSError:
            out["then"] = None
        finally:
            parked.close()
        if out["then"] == "CTL reload":
            out["back"] = _m4_reports(server, "black:0:black server:1:server *gif:2:rain")

    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "POST", "/p/m4/show",
                            {"kind": "gif", "name": "rain", "wait": 10})
    t.join()
    try:
        assert (out["asked"], out["then"]) == ("CTL gif rain", "CTL reload")
        assert status == 200, body
        assert body["landed"] is True and body["queued"] == ["gif rain", "reload"]
        assert "out of heap" in body["recovery"]
        assert body["evidence"]["current"]["name"] == "rain"
    finally:
        if "back" in out:
            out["back"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_switch_that_lands_relays_nothing_else(server):
    """The reload is for a board that answered black, never a routine extra:
    a reload is two seconds of dark panel."""
    first = m4_board(server, "rain")
    out = {}

    def board_acts():
        out["asked"] = first.line()
        first.close()
        out["back"] = _m4_reports(server, "black:0:black server:1:server *gif:2:rain")

    t = threading.Thread(target=board_acts)
    t.start()
    status, _, body = jcall(server, "POST", "/p/m4/show",
                            {"kind": "gif", "name": "rain", "wait": 10})
    t.join()
    try:
        assert status == 200, body
        assert body["queued"] == ["gif rain"] and "recovery" not in body
        assert list(server.bakery.stores["m4"].ctl_queue) == []
    finally:
        out["back"].close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_scene_step_the_m4_answers_with_black_is_reloaded(server):
    """A scene changes gifs every dwell, which is how the M4 runs out of heap
    fastest. The runner used to put each step up with no wait, so it never
    saw the board report black and the wall stayed dark while the scene
    stepped on (2026-11-03, three times in one evening)."""
    m4 = server.bakery.stores["m4"]
    assert jcall(server, "PUT", "/scenes/m4-park",
                 {"steps": [{"kind": "gif", "name": "rain", "seconds": 600}],
                  "model": "m4"})[0] == 200
    first = _m4_reports(server, m4_slots("rain"))
    assert wait_for(lambda: m4.streams >= 1)
    out = {}

    def board_acts():
        out["asked"] = first.line()
        first.close()
        parked = _m4_reports(server, m4_slots("rain"))  # back, still on black
        try:
            out["then"] = parked.line(timeout=12)
        except OSError:
            out["then"] = None
        finally:
            parked.close()
        if out["then"] == "CTL reload":
            out["back"] = _m4_reports(server, "black:0:black server:1:server *gif:2:rain")

    t = threading.Thread(target=board_acts)
    t.start()
    try:
        assert jcall(server, "POST", "/p/m4/scene", {"scene": "m4-park"})[0] == 200
        t.join()
        assert (out["asked"], out["then"]) == ("CTL gif rain", "CTL reload")
        assert wait_for(lambda: (m4.current() or {}).get("name") == "rain")
        assert jcall(server, "GET", "/p/m4/status")[2]["scene"]["last_error"] is None
    finally:
        jcall(server, "POST", "/p/m4/scene", {"stop": True})
        if "back" in out:
            out["back"].close()
        assert jcall(server, "DELETE", "/scenes/m4-park")[0] == 200
    assert wait_for(lambda: m4.streams == 0)


def test_an_off_during_a_scene_step_is_not_reloaded_away(server):
    """A scene step now waits for its gif to land, so a power-off can arrive
    inside that wait. The black the board then reports is the off landing,
    not the gif failing: a reload would boot it straight back into the gif."""
    m4 = server.bakery.stores["m4"]
    assert jcall(server, "PUT", "/scenes/m4-off",
                 {"steps": [{"kind": "gif", "name": "rain", "seconds": 600}],
                  "model": "m4"})[0] == 200
    first = _m4_reports(server, "black:0:black server:1:server *gif:2:rain")
    assert wait_for(lambda: m4.streams >= 1)
    try:
        assert jcall(server, "POST", "/p/m4/scene", {"scene": "m4-off"})[0] == 200
        assert first.line() == "CTL gif rain"   # taken; the board has not moved yet
        assert power(server, "m4", False)[0] == 202
        assert first.line() == "CTL black"
    finally:
        first.close()
    off = _m4_reports(server, m4_slots("rain"))  # the off, landed
    try:
        with pytest.raises(OSError):
            off.line(timeout=3)                  # nothing follows it, least of all a reload
        assert "reload" not in m4.ctl_queue
    finally:
        off.close()
        assert jcall(server, "DELETE", "/scenes/m4-off")[0] == 200
    assert wait_for(lambda: m4.streams == 0)


def test_a_reboot_needs_a_board_holding_the_stream(server):
    """Nobody listening means the line would fire at an arbitrary later
    moment — restarting the panel in the middle of an evening."""
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)
    status, _, body = jcall(server, "POST", "/p/m4/reboot", {"wait": 0})
    assert status == 409, body
    assert "holds no /stream" in body["error"]


def test_a_reboot_refuses_a_board_with_no_control_channel(server):
    """The pre-self-update M4 holds a stream and ignores every line but
    NEW/BYE. Queueing `reload` for it would read as accepted and do nothing,
    which is the worst possible answer about a board that may be down."""
    store = server.bakery.stores["m4"]
    etag = jcall(server, "GET", "/p/m4/status")[2]["etag"]
    board = FakeBoard(server, panel="m4", slots=None, etag=etag)
    reported, store.slots = store.slots, None  # as if it had never reported
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] >= 1)
        status, _, body = jcall(server, "POST", "/p/m4/reboot", {"wait": 0})
        assert status == 400, body
        assert "no control channel" in body["error"] and "RESET" in body["error"]
    finally:
        store.slots = reported
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_status_says_which_firmware_the_board_is_running(server):
    """X-Firmware is the board handing back the ETag of the code.py it
    installed: the only way to tell a board that took the last rebuild from
    one still running the build before it."""
    store = server.bakery.stores["m4"]
    store.firmware = None  # a board that has never self-updated sends nothing
    available = image_firmware_etag(server)
    fw = panel_firmware(server)
    assert fw["running"] is None and fw["available"] == available
    assert fw["current"] is False and "never" in fw["note"]

    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots(),
                      firmware=available)
    try:
        assert wait_for(lambda: panel_firmware(server)["running"] == available)
        fw = panel_firmware(server)
        assert fw["current"] is True and fw["reported_at"]
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)

    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots(),
                      firmware='"an-older-build"')
    try:
        assert wait_for(lambda: panel_firmware(server)["running"] == '"an-older-build"')
        fw = panel_firmware(server)
        assert fw["available"] == available and fw["current"] is False
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_firmware_check_is_not_relayed_to_a_board_already_on_this_build(server):
    """The hourly poll is a conditional GET and costs nothing; a check that
    can only answer 304 still costs a round trip to the board, and saying
    "already on it" is the more useful answer."""
    store = server.bakery.stores["m4"]
    available = image_firmware_etag(server)
    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots(),
                      firmware=available)
    try:
        assert wait_for(lambda: panel_firmware(server)["current"] is True)
        status, _, body = jcall(server, "POST", "/p/m4/firmware", {"check": True})
        assert status == 200, body
        assert body["relayed"] is False and body["firmware"]["current"] is True
        assert store.ctl_queue == []  # nothing went down the stream
        assert jcall(server, "POST", "/p/m4/firmware", {})[0] == 400
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)

    # A board on an older build is told to go and look now.
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots(),
                      firmware='"an-older-build"')
    try:
        assert wait_for(lambda: panel_firmware(server)["running"] == '"an-older-build"')
        status, _, body = jcall(server, "POST", "/p/m4/firmware", {"check": True})
        assert status == 202, body
        assert body["relayed"] is True and body["queued"] == "update"
        assert board.line() == "CTL update"
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_board_says_why_its_self_update_failed(server):
    """A failed update used to be invisible from here: the board printed the
    reason to a console nobody is plugged into, and the server only saw a 200
    for the download followed by the old firmware reconnecting. Diagnosing it
    needed the cable the whole feature exists to avoid."""
    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots(),
                      firmware='"an-older-build"',
                      fw_error="adler32 2495389929 != 3478187206")
    try:
        assert wait_for(lambda: "error" in panel_firmware(server))
        fw = panel_firmware(server)
        assert fw["error"] == "adler32 2495389929 != 3478187206"
        # the stuck update is what the note says, not "has never reported"
        assert "could not" in fw["note"] and "adler32" in fw["note"]
        assert fw["current"] is False
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)

    # a board that updates cleanly reports no error at all
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots(),
                      firmware=image_firmware_etag(server))
    try:
        assert wait_for(lambda: panel_firmware(server)["current"] is True)
        assert "error" not in panel_firmware(server)
    finally:
        board.close()


def test_firmware_goes_out_stripped_because_the_board_has_no_room_for_prose(server):
    """Measured on the real M4: the 66493-byte build raised MemoryError in
    gifio.OnDiskGif on every slot -- hard boot and soft reload -- where the
    34400-byte strip of the same source plays at 16.7 fps. CircuitPython
    compiles code.py into the same 192 KB heap the gif decoder needs ~24 KB of,
    so comments and docstrings are not free on the wire. The M4's program now
    travels compiled (the Dockerfile strips it before mpy-cross); the loader
    in front of it is what the board still compiles, and it goes out bare."""
    for panel, board_dir in (("m4", "matrixportal-m4"), ("s3", "matrixportal-s3")):
        source = (ROOT / "boards" / board_dir / "code.py").read_text()
        body = call(server, "GET", f"/firmware/{panel}/code.py")[2]
        text = body.decode().split("\n#mpy-begin ")[0]  # the part the board compiles
        assert len(text.encode()) < len(source.encode()) * 0.75, panel
        assert "#" not in text.split("\n")[0]  # no shebang-comment leftovers
        assert '"""' not in text                # no docstrings survive
        assert "\n#" not in text                # no comment lines either
        compile(text, "code.py", "exec")        # and it is still the program

        # The board verifies what it wrote with the digests in the headers, so
        # they describe the bytes sent, not the repo's.
        status, hdrs, _ = call(server, "GET", f"/firmware/{panel}/code.py")
        assert int(hdrs["X-Firmware-Bytes"]) == len(body)
        assert int(hdrs["X-Firmware-Adler32"]) == zlib.adler32(body) & 0xFFFFFFFF


def test_stripping_keeps_every_statement_it_cannot_prove_unnecessary():
    """The strip is allowed to lose a reader's prose and nothing else: a
    docstring that IS a function body stays (removing it is a SyntaxError),
    and code inside strings is untouched."""
    src = ('"""module doc"""\n'
           "import sys  # trailing\n"
           "\n"
           "def only_doc():\n"
           '    """kept: this is the whole body"""\n'
           "\n"
           "def real(x):\n"
           '    """dropped"""\n'
           "    s = '# not a comment'\n"
           "    return s, x\n")
    out = strip_source(src)
    assert "module doc" not in out and "dropped" not in out
    assert "kept: this is the whole body" in out
    assert "'# not a comment'" in out and "# trailing" not in out
    ns: dict = {}
    exec(compile(out, "<t>", "exec"), ns)
    assert ns["real"](1) == ("# not a comment", 1)
    assert ns["only_doc"]() is None


def test_the_stripped_firmware_is_the_same_program():
    """Serving a board different bytes than the repo holds is only defensible
    if the difference cannot change behaviour. Every board firmware's syntax
    tree must survive the strip intact, docstrings aside -- that is what rules
    out tokenize.untokenize reflowing something load-bearing."""
    def tree(src):
        parsed = ast.parse(src)
        for node in ast.walk(parsed):
            body = getattr(node, "body", None)
            if (isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                  ast.AsyncFunctionDef))
                    and body and len(body) > 1
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                node.body = body[1:]
        return ast.dump(parsed)

    firmwares = sorted((ROOT / "boards").glob("*/*.py"))
    assert len(firmwares) >= 3, "boards/ should hold the panels' code.py and boot.py"
    for path in firmwares:
        source = path.read_text()
        assert tree(source) == tree(strip_source(source)), path


def test_a_board_parked_on_black_says_why(server):
    """Out of heap, the M4 parks on black without touching its saved choice:
    from the server that is a panel someone turned off. X-Gif-Error is the
    board's own account, and the next connect without it clears it, so a
    panel that recovered never keeps a stale reason. Found 2026-10-26, when
    every self-update check left the wall dark and nothing said why."""
    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    why = "caustics.gif MemoryError() free 21344"
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots("rain"),
                      gif_error=why)
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["gif_error"])
        said = jcall(server, "GET", "/p/m4/status")[2]["gif_error"]
        assert said["error"] == why and said["at"]
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots("rain"))
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["gif_error"] is None)
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)


def test_a_board_says_why_a_slot_install_did_not_take(server):
    """A pull that fails and a pull that is lost both end as a slots report
    without the name. The difference — no room, a short read, a 404, a heap
    with nothing left — only ever existed on a serial console, and on a wall
    nothing is attached to one. Measured 2026-10-25: a 93784-byte bake failed
    twice running and the server could only answer "queued"."""
    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    why = "slot chladni needs 93784, only 40960 free"

    # Read side: the complaint rides the connect and is visible without
    # re-POSTing, because the install that failed may have been someone else's.
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots("rain"),
                      slot_error=why)
    try:
        assert wait_for(lambda: jcall(server, "GET", "/p/m4/gifs")[2].get("board_said"))
        said = jcall(server, "GET", "/p/m4/gifs")[2]["board_said"]
        assert said["error"] == why and said["at"]
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)

    # Write side: a board that drops the stream and comes back still missing the
    # name, now carrying the reason, ends the wait — the request must not burn
    # its whole window on a question already answered.
    board = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots("rain"))
    result: dict = {}

    def install():
        result.update(jcall(server, "POST", "/p/m4/gifs",
                            {"name": "chladni", "pattern": "plasma",
                             "seconds": 2, "fps": 2, "wait": 40})[2])

    caller = threading.Thread(target=install, daemon=True)
    caller.start()
    try:
        assert board.line(timeout=20) == "CTL pull chladni"
    finally:
        board.close()
    retry = FakeBoard(server, panel="m4", etag=etag, slots=m4_slots("rain"),
                      slot_error=why)
    try:
        caller.join(timeout=30)
        assert not caller.is_alive(), "the wait ignored the board's answer"
        assert result["landed"] is False
        assert result["evidence"]["board_said"] == why
        assert result["evidence"]["waited_s"] < 35  # not the full 40
    finally:
        retry.close()


def test_the_examples_only_name_things_this_panel_really_has(server):
    """A help page is worth having only if nothing on it is a lie. Every name
    in an example has to come from this panel's live state and every call has
    to be a route that exists — the failure mode of a hand-written cheat sheet
    is naming an effect the board does not carry, which is worse than no help
    at all."""
    # With the state production actually has: a reporting board, a scene and a
    # preset. The first version of this test had none of those and passed
    # while the endpoint raised on every real request (Scenes.list() is a
    # mapping, and iterating it gives names, not rows).
    etag = call(server, "GET", "/p/s3/current.gif")[1].get("ETag")
    assert jcall(server, "PUT", "/scenes/evening",
                 {"steps": [{"kind": "fx", "name": "aurora", "seconds": 30},
                            {"kind": "black", "name": "black", "seconds": 30}],
                  "loop": True})[0] in (200, 201)
    assert jcall(server, "PUT", "/presets/calm",
                 {"kind": "fx", "name": "aurora"})[0] in (200, 201)
    board = FakeBoard(server, panel="s3", etag=etag)
    try:
        assert wait_for(lambda: server.bakery.stores["s3"].slots)
        check_examples_are_honest(server)
    finally:
        board.close()
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)
    check_examples_are_honest(server)  # and with no board reporting at all


def check_examples_are_honest(server):
    shows = jcall(server, "GET", "/p/s3/shows")[2]["shows"]
    real = {(e["kind"], e["name"]) for e in shows}
    live_ids = {s["id"] for s in jcall(server, "GET", "/live")[2]["scripts"]}
    scenes = set(jcall(server, "GET", "/scenes")[2]["scenes"])
    presets = set(jcall(server, "GET", "/presets")[2]["presets"])
    payload = jcall(server, "GET", "/p/s3/examples")[2]
    assert payload["panel"] == "s3" and payload["geometry"] == "64x64"
    rows = [e for sec in payload["sections"] for e in sec["examples"]]
    assert rows, "a panel with a catalog and patterns always has examples"

    for row in rows:
        assert row["say"] and row["call"]
        method, path = row["call"].split(" ", 1)
        assert method in ("GET", "POST", "PUT", "DELETE")
        body = row.get("body") or {}
        if path.endswith("/show") and {"kind", "name"} <= set(body):
            assert (body["kind"], body["name"]) in real, row
        if path.endswith("/gifs") and "catalog" in body:
            assert ("catalog", body["catalog"]) in real, row
        if path.endswith("/gifs") and "live" in body:
            assert body["live"] in live_ids, row
        if isinstance(body.get("scene"), str):
            assert body["scene"] in scenes, row
        if isinstance(body.get("preset"), str):
            assert body["preset"] in presets, row

    # Both boards take flash slots now, so the S3's examples offer installs
    # rather than a refusal.
    titles = [sec["title"] for sec in payload["sections"]]
    assert any("Replace what lives" in t for t in titles)
    assert not any("cannot be asked for" in t for t in titles)

    # And the M4 offers it with its real budget in the note.
    m4 = jcall(server, "GET", "/p/m4/examples")[2]
    slots = next(sec for sec in m4["sections"] if "Replace what lives" in sec["title"])
    assert "of 12 files" in slots["note"] and "flash write" in slots["note"]
    effects = jcall(server, "GET", "/fx")[2]["fx"]
    for row in slots["examples"]:
        if "fx" in (row.get("body") or {}):
            assert row["body"]["fx"] in effects, row
            assert row["body"].get("fit", "squash") in server.mod.SLOT_FITS, row

    assert set(jcall(server, "GET", "/examples")[2]["panels"]) == {"m4", "s3"}


def test_the_preview_shows_an_installed_slot_the_catalog_never_heard_of(server):
    """The page's panel card is `now.gif`, and for a gif it used to look only
    in the catalog. Every slot installed through POST /p/<panel>/gifs is named
    by the user, not the catalog, so the card went blank for exactly the
    pictures the server rendered itself and still holds on disk — reported from
    the wall on 2026-10-25 as "always blank on the m4"."""
    # 409 = no board holding a stream, which is fine here: the bytes are
    # stored either way, and storing them is the half this test is about.
    status, _, slot = jcall(server, "POST", "/p/m4/gifs",
                            {"name": "mine", "pattern": "plasma",
                             "seconds": 2, "fps": 2, "colors": 32, "wait": 0})
    assert status in (200, 202, 409), slot
    assert any(r["name"] == "mine" and r["bytes"] > 0
               for r in jcall(server, "GET", "/p/m4/gifs")[2]["slots"])

    etag = call(server, "GET", "/p/m4/current.gif")[1].get("ETag")
    board = FakeBoard(server, panel="m4", etag=etag,
                      slots="black:0:black server:1:server *gif:2:mine")
    try:
        assert wait_for(lambda: (jcall(server, "GET", "/p/m4/status")[2]["now"] or {})
                        .get("name") == "mine")
        st, hdrs, body = call(server, "GET", "/p/m4/now.gif")
        assert st == 200, body
        assert hdrs["X-Now"] == "gif mine"
        im = Image.open(io.BytesIO(body))
        assert im.size == (64, 32) and im.n_frames > 1
        assert body == call(server, "GET", "/p/m4/gifs/mine.gif")[2]

        # A name from neither place is still an honest 404, and says why.
        board.close()
        assert wait_for(lambda: jcall(server, "GET", "/p/m4/status")[2]["streams"] == 0)
    finally:
        board.close()
    board = FakeBoard(server, panel="m4", etag=etag,
                      slots="black:0:black server:1:server *gif:2:from-usb")
    try:
        assert wait_for(lambda: (jcall(server, "GET", "/p/m4/status")[2]["now"] or {})
                        .get("name") == "from-usb")
        st, _, payload = jcall(server, "GET", "/p/m4/now.gif")
        assert st == 404 and "no copy to show" in payload["error"]
    finally:
        board.close()


# ---- power: off remembers what it replaced, on puts it back -----------------

# The same five slots as SLOTS, with the mark moved: what the board reports as
# current is the only thing the server can read "what is on" from.
FX_SLOTS = "black:0:black server:1:server gif:2:rain *fx:7:aurora fx:8:gray_scott"
GIF_SLOTS = "black:0:black server:1:server *gif:2:rain fx:7:aurora fx:8:gray_scott"


def s3_board(server, slots=SLOTS, knobs=None):
    etag = jcall(server, "GET", "/p/s3/status")[2]["etag"]
    board = FakeBoard(server, etag=etag, slots=slots, knobs=knobs)
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] >= 1)
    return board


def drop(board, server, panel="s3"):
    board.close()
    assert wait_for(lambda: jcall(server, "GET", f"/p/{panel}/status")[2]["streams"] == 0)


def power(server, panel, on):
    return jcall(server, "POST", f"/p/{panel}/power", {"on": on, "wait": 0})


def power_of(server, panel="s3"):
    return jcall(server, "GET", f"/p/{panel}/status")[2]["power"]


def test_power_off_remembers_the_effect_and_on_puts_it_back_with_its_knobs(server):
    """Off is the black slot plus a memory; on is that memory sent again as
    the show anyone else would have asked for, knob values included."""
    assert wait_for(lambda: jcall(server, "GET", "/p/s3/status")[2]["streams"] == 0)
    # Off is a show like any other: with no board holding /stream there is
    # nothing to relay it to, and nothing is remembered.
    assert power(server, "s3", False)[0] == 409

    board = s3_board(server, slots=FX_SLOTS, knobs="aurora.PEAK=205")
    try:
        status, _, body = power(server, "s3", False)
        assert status == 202, body          # queued; this board never re-reports
        assert body["kind"] == "black" and body["queued"] == ["black"]
        assert board.line() == "CTL black"
        assert body["power"]["resume"] == {"kind": "fx", "name": "aurora",
                                           "knobs": {"PEAK": 205}}
    finally:
        drop(board, server)

    # A board that reports black is the panel actually off.
    board = s3_board(server, slots=SLOTS, knobs="aurora.PEAK=205")
    try:
        assert power_of(server) == {"on": False,
                                    "resume": {"kind": "fx", "name": "aurora",
                                               "knobs": {"PEAK": 205}}}
        status, _, body = power(server, "s3", True)
        assert status == 202, body
        assert body["resumed"] == {"kind": "fx", "name": "aurora",
                                   "knobs": {"PEAK": 205}}
        assert body["fallback"] is None
        assert body["queued"] == ["set aurora PEAK 205", "fx aurora"]
        assert [board.line() for _ in range(2)] == ["CTL set aurora PEAK 205",
                                                       "CTL fx aurora"]
    finally:
        drop(board, server)


def test_power_on_a_panel_that_is_already_on_sends_nothing(server):
    """"On" means the panel is on, not "restart whatever is running" — the
    word promises the opposite of a flicker."""
    board = s3_board(server, slots=FX_SLOTS)
    try:
        status, _, body = power(server, "s3", True)
        assert status == 200 and body["already"] is True and body["landed"] is True
        assert body["power"]["on"] is True
        assert "queued" not in body
        # Nothing was relayed: the next thing down the held stream is a
        # keep-alive, not a control line.
        assert board.raw_line(timeout=3) == "PING"
    finally:
        drop(board, server)


def test_power_on_with_nothing_remembered_falls_back_to_the_server_loop(server):
    """A panel nobody ever turned off through this verb still has to come
    back on: the server's own loop is the one thing it always has."""
    store = server.bakery.stores["m4"]
    # The fixture's server is module-scoped; this is the state of a panel
    # whose power.json has never been written.
    store.power_resume = None
    store.power_file.unlink(missing_ok=True)
    board = m4_board(server, "rain")
    try:
        assert power_of(server, "m4") == {"on": False, "resume": None}
        status, _, body = power(server, "m4", True)
        assert status == 202, body
        assert body["resumed"]["kind"] == "server"
        assert "nothing was saved" in body["fallback"]
        assert board.line() == "CTL server"
    finally:
        drop(board, server, "m4")


def test_a_plain_black_show_remembers_too(server):
    """HomeKit and this page's own "off" tile send a black show, not a power
    request. Both roads into the dark have to leave the same way back."""
    board = s3_board(server, slots=GIF_SLOTS)
    try:
        status, _, body = jcall(server, "POST", "/p/s3/show",
                                {"kind": "black", "wait": 0})
        assert status == 202, body
        assert board.line() == "CTL black"
        assert power_of(server)["resume"] == {"kind": "gif", "name": "rain",
                                              "knobs": {}}
    finally:
        drop(board, server)


def test_power_off_during_a_scene_remembers_the_scene_and_on_restarts_it(server):
    """A slideshow is what was on the panel, so it is what comes back — from
    its first step, because that is what "on" means for a scene."""
    assert jcall(server, "PUT", "/scenes/nightly",
                 {"steps": [{"kind": "fx", "name": "aurora", "seconds": 600}]})[0] == 200
    board = s3_board(server, slots=FX_SLOTS)
    try:
        assert jcall(server, "POST", "/p/s3/scene", {"scene": "nightly"})[0] == 200
        status, _, body = power(server, "s3", False)
        assert status == 202, body
        assert body["power"]["resume"] == {"scene": "nightly"}
        # Off stops the slideshow rather than leaving it to light the panel
        # again forty seconds later.
        assert jcall(server, "GET", "/p/s3/status")[2]["scene"] is None
    finally:
        drop(board, server)

    board = s3_board(server, slots=SLOTS)
    try:
        status, _, body = power(server, "s3", True)
        assert status == 200, body
        assert body["resumed"] == {"scene": "nightly"} and body["fallback"] is None
        assert body["scene"]["name"] == "nightly" and body["scene"]["step"] == 1
        jcall(server, "POST", "/p/s3/scene", {"stop": True})
    finally:
        drop(board, server)
    assert jcall(server, "DELETE", "/scenes/nightly")[0] == 200


def test_what_on_means_outlives_the_process(server):
    """Off is the one state the panel itself can tell you nothing about, so
    the memory has to survive a rollout — it lives beside the panel's other
    sidecars and is adopted on load."""
    board = s3_board(server, slots=GIF_SLOTS)
    try:
        assert power(server, "s3", False)[0] == 202
        assert board.line() == "CTL black"
    finally:
        drop(board, server)
    store = server.bakery.stores["s3"]
    assert store.power_resume == {"kind": "gif", "name": "rain", "knobs": {}}

    fresh = server.mod.Store(store.panel, store.dir, threading.Lock())
    fresh.load()
    assert fresh.power_resume == store.power_resume
    assert fresh.power_status()["resume"] == store.power_resume
