#!/usr/bin/env python3
"""How the M4 firmware leaves a 192 KB heap: imported as source, and imported
precompiled, with the gif-switch loop the scene runner drives on top.

    scripts/m4-heap-probe/probe.py            # table for the repo's app.py
    scripts/m4-heap-probe/probe.py other.py   # a candidate firmware

Needs the unix MicroPython port on PATH (`brew install micropython`) and
`uvx` for MicroPython's own mpy-cross; neither is CircuitPython, and the
numbers are not the board's. What transfers is the mechanism: the compiler
interleaves its parse tree with the bytecode it emits, so a source import
leaves the heap in pieces, and a .mpy import does not. The board's decoder
needs 24,024 bytes in one piece (gifio.OnDiskGif, measured), so the column
that matters is `largest`.

Three passes: the firmware imported as source (what the board ran until
0.23.x), as .mpy, and the shipped arrangement — the real loader `code.py`,
bundled with that .mpy, importing it as m4app. 2026-11-02, app.py at 35,289
stripped bytes:

    py      after import   free 137984  largest  25056   (switch loop: 6240)
    mpy     after import   free 138240  largest 129728   (switch loop: 84416)
    loader  after import   free 132896  largest  95488   (switch loop: 79072)

Run this before shipping an M4 firmware change. A `largest` after import that
is not comfortably above 24,024 in the loader row, or a switch loop that
fails, is a build that will park the panel on black.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOADER = ROOT / "boards/matrixportal-m4/code.py"
sys.path.insert(0, str(ROOT))
from ledwall.firmware import m4_bundle, strip_source  # noqa: E402

HARNESS = r'''
import sys
sys.path.insert(0, sys.argv[1])
import stubs
stubs.report("fresh heap")
import app
stubs.report("after import")
app = sys.modules.get("m4app", app)   # the loader pass imports the firmware as m4app
gifs = ["%s/g%d.gif" % (sys.argv[1], i) for i in range(11)]
sock = g = None
for i in range(14):
    # gif_mode on a CTL switch: the stream closes, the gif closes, open_gif
    # collects and opens the next, run_gif's first tick reconnects.
    sock = None
    if g is not None:
        app.close_gif(g)
        g = None
    g = app.open_gif(gifs[i % 11])
    if g is None:
        print("OPEN FAILED at switch %d" % i)
        break
    resp = bytearray()
    for _ in range(3):
        resp += bytes(200)
    req = "GET /p/64x32/stream HTTP/1.1\r\nX-Slots: " + app.slots_report() + "\r\n"
    sock = [bytearray(1500), bytearray(256), req]
    for _ in range(6 * 30):   # 30 s of the 5 s stats line
        s = "gif: %.1f fps, worst frame %d ms, worst gap +%d ms, %d B free" % (24.9, 41, 12, 1)
    if i % 4 == 3:
        stubs.report("after switch %d" % i)
'''


def main() -> int:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "boards/matrixportal-m4/app.py"
    if shutil.which("micropython") is None:
        sys.exit("probe: needs the unix MicroPython port on PATH (brew install micropython)")
    stripped = strip_source(src.read_text())
    # Stop before the main loop, and read the framebuffer the stub keeps:
    # memoryview.cast is not in the unix port.
    cut = stripped.index('print("matrix-stream ready')
    app = stripped[:cut].replace('fb = memoryview(matrix).cast("B")', "fb = memoryview(matrix._buf)")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        shutil.copy(Path(__file__).with_name("stubs.py"), work / "stubs.py")
        (work / "harness.py").write_text(HARNESS)
        for i in range(11):
            (work / f"g{i}.gif").write_bytes(b"GIF89a" + bytes(100))
        (work / "py").mkdir()
        (work / "py" / "app.py").write_text(app)
        (work / "mpy").mkdir()
        (work / "mpy" / "app.py").write_text(app)
        subprocess.run(["uvx", "--from", "mpy-cross", "mpy-cross", str(work / "mpy" / "app.py")],
                       check=True)
        (work / "mpy" / "app.py").unlink()
        mpy = (work / "mpy" / "app.mpy").read_bytes()
        # The arrangement the board runs: the real loader, bundled with that
        # .mpy and pointed into this directory, importing it as m4app. The
        # stubs answer CIRCUITPY_PYSTACK_SIZE, so the loader writes nothing.
        (work / "loader").mkdir()
        (work / "loader" / "m4app.mpy").write_bytes(mpy)  # as the loader would extract it
        (work / "loader" / "app.py").write_text(
            "import sys; sys.path.insert(0, %r)\nexec(open(%r).read())\n"
            % (str(work / "loader"), str(work / "loader" / "code.py")))
        bundle = m4_bundle(LOADER.read_text(), mpy).decode()
        for name in ("/m4app.mpy", "/m4app.mpy.tmp", "/code.py", "/code.py.bak",
                     "/settings.toml", "/settings.toml.new"):
            bundle = bundle.replace('"%s"' % name, '"%s%s"' % (work / "loader", name))
        (work / "loader" / "code.py").write_text(bundle)
        print(f"{src} — {len(stripped.encode())} stripped bytes, {len(mpy)} as .mpy\n")
        for kind in ("py", "mpy", "loader"):
            env = {"MICROPYPATH": f"{work / kind}:{work}"}
            out = subprocess.run(["micropython", "-X", "heapsize=192K", str(work / "harness.py"), str(work)],
                                 capture_output=True, text=True, env={**__import__("os").environ, **env})
            for line in out.stdout.splitlines():
                if "largest" in line or "FAILED" in line:
                    print(f"{kind:7} {line}")
            if out.returncode:
                print(out.stderr)
                return 1
            print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
