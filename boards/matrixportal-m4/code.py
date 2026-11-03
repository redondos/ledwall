# MatrixPortal M4 loader: puts the firmware on flash precompiled, then runs it.
#
# The firmware itself is app.py, next to this file in the repo. The board never
# compiles it. led-visualsgen serves this file with app.py's mpy-cross output
# appended as comment lines (`#mpy-begin <bytes>` ... `#mpy-end`, 76 base64
# characters per line; `ledwall.firmware.m4_bundle` writes them), and this
# loader copies that blob to /m4app.mpy when it differs from what is there,
# then imports m4app.
#
# Why: CircuitPython compiles a source code.py into the same 192 KB heap the
# gif decoder needs 24 KB of in one piece, and the compiler's parse tree is
# interleaved with the bytecode it emits. Measured 2026-11-02 under a 192 KB
# heap (scripts/m4-heap-probe): importing the firmware as source left 138 KB
# free with no block larger than 25 KB; the same code as .mpy left 138 KB free
# with 130 KB in one piece. That one hole is why every 0.16.x build failed its
# first open with 100 KB free, and why a scene changing gifs every 30 s parked
# the panel on black after 5-8 switches on 2026-11-03.
#
# The blob rides as comments because the lexer skips them without allocating;
# as a string constant it would stay resident for the life of the program.
# One file is still the whole update: fw_check in the app pulls code.py as
# before, boot.py's rollback still restores code.py.bak, and a half-written
# /m4app.mpy is re-extracted on the next boot from the blob, which is the copy
# of record.
#
# The Python stack: this module's frame sits under the app's for the whole
# run, and the app's requests/esp32spi chain was measured within one frame of
# exhausting CircuitPython's default 1536-byte pystack (app.py, run_gif). So
# before the app runs, settings.toml gets CIRCUITPY_PYSTACK_SIZE = 4096 when
# it names no size (read at boot, hence one reset the first time); the
# loader's own frame is kept to one try block on top of that.
#
# Kept as small as it can be, because this is the one piece the board does
# compile at every boot, and because it has to be right before the app is
# ever reached. Nothing here may raise except through _fail.
import gc
import os
import time

import microcontroller
import storage
import supervisor

APP = "/m4app.mpy"
APP_TMP = "/m4app.mpy.tmp"
SELF = "/code.py"
BAK = "/code.py.bak"  # what boot.py restores; see fw_install in the app
TOML = "/settings.toml"
TOML_TMP = "/settings.toml.new"
PYSTACK = 4096  # bytes; the default is 1536 and the app's deepest call chain
#   was measured within one frame of it. Comes out of the same RAM as the heap.
BEGIN = "#mpy-begin "
END = "#mpy-end"
USB_SETTLE_S = 8.0  # keep in step with the app: usb_connected reads False
#   until the host has configured the device (~4 s on macOS)


def _open_blob():
    """This file, positioned on the first blob line, and the byte count its
    header promises. (None, -1) when it carries no blob."""
    f = open(SELF, "r")
    while True:
        line = f.readline()
        if not line:
            f.close()
            return None, -1
        if line.startswith(BEGIN):
            try:
                return f, int(line[len(BEGIN):].strip())
            except ValueError:
                f.close()
                return None, -1


def _chunks(f):
    """The decoded blob, one line at a time, up to the end marker."""
    from binascii import a2b_base64
    while True:
        line = f.readline()
        if not line or line.startswith(END):
            return
        yield a2b_base64(line[1:].strip().encode())  # bytes in: str has no
        #   buffer protocol promise on CircuitPython


def _same():
    """True when /m4app.mpy already holds exactly this file's blob."""
    src, want = _open_blob()
    if src is None:
        return False
    try:
        if os.stat(APP)[6] != want:
            return False
        with open(APP, "rb") as cur:
            for chunk in _chunks(src):
                if cur.read(len(chunk)) != chunk:
                    return False
            return not cur.read(1)
    except OSError:
        return False
    finally:
        src.close()


def _writable():
    """Take the flash for a write, on the app's own terms: never from an
    attached Mac (it owns CIRCUITPY), and only once enumeration has had time
    to say whether there is one."""
    if not storage.getmount("/").readonly:
        return True
    while not supervisor.runtime.usb_connected \
            and time.monotonic() < USB_SETTLE_S:
        time.sleep(0.05)
    if supervisor.runtime.usb_connected:
        return False
    try:
        storage.remount("/", readonly=False)
    except (RuntimeError, OSError) as err:
        print("loader: cannot remount / writable (%s)" % err)
        return False
    return True


def _extract():
    """Write this file's blob to /m4app.mpy. True when it is in place."""
    src, want = _open_blob()
    if src is None:
        print("loader: %s carries no firmware blob" % SELF)
        return False
    try:
        if not _writable():
            print("loader: flash is host-owned; cannot update %s" % APP)
            return False
        got = 0
        try:
            with open(APP_TMP, "wb") as out:
                for chunk in _chunks(src):
                    out.write(chunk)
                    got += len(chunk)
            if got != want:
                print("loader: blob is %d bytes, header says %d" % (got, want))
                os.remove(APP_TMP)
                return False
            try:
                os.remove(APP)
            except OSError:
                pass
            os.rename(APP_TMP, APP)
        except OSError as err:
            print("loader: cannot write %s (%s)" % (APP, err))
            return False
    finally:
        src.close()
    print("loader: %s updated, %d bytes" % (APP, got))
    return True


def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


def _pystack():
    """Ask for PYSTACK bytes of Python stack in settings.toml, once. True
    when the file changed (the size is read at boot, so a reset follows).

    Written beside the WiFi credentials, so carefully: the new file is
    complete before the old one goes, and a power cut between the two is
    repaired here on the next boot before anything reads the file. A size the
    owner already set, whatever it is, is left alone."""
    if _exists(TOML_TMP):
        if _exists(TOML):
            os.remove(TOML_TMP)  # a write that never got to the swap
        else:
            os.rename(TOML_TMP, TOML)  # a swap the power cut in half
            print("loader: restored %s" % TOML)
            return True
    if os.getenv("CIRCUITPY_PYSTACK_SIZE") is not None:
        return False
    if not _writable():
        print("loader: flash is host-owned; add CIRCUITPY_PYSTACK_SIZE = %d "
              "to %s by hand" % (PYSTACK, TOML))
        return False
    text = ""
    if _exists(TOML):
        with open(TOML, "r") as f:
            text = f.read()
    if text and not text.endswith("\n"):
        text += "\n"
    with open(TOML_TMP, "w") as f:
        f.write(text + "CIRCUITPY_PYSTACK_SIZE = %d\n" % PYSTACK)
    if _exists(TOML):
        os.remove(TOML)
    os.rename(TOML_TMP, TOML)
    print("loader: %s now asks for a %d-byte Python stack" % (TOML, PYSTACK))
    return True


def _fail(why, err=None):
    """The firmware cannot run. With a previous code.py on flash, reset so
    boot.py counts the boot: three of these restore code.py.bak, which is a
    whole firmware of its own. Without one (a cable install) there is nothing
    to fall back to; stay here where a console can read why."""
    print("loader: %s" % why)
    if err is not None:
        try:
            import traceback
            traceback.print_exception(err)
        except Exception:  # noqa: BLE001 - the report must not be the crash
            print("loader: %r" % err)
    if not _exists(BAK):
        return
    print("loader: resetting so boot.py can count this boot")
    time.sleep(2)
    microcontroller.reset()


def _prepare():
    """Everything before the import, in its own frame so that only the import
    is left on the Python stack while the app runs. True when m4app may be
    imported; False after _fail has had its say (which does not return on a
    board with a code.py.bak)."""
    try:
        if _pystack():
            os.sync()
            print("loader: resetting for the new stack size")
            time.sleep(1)
            microcontroller.reset()
        if _same() or _extract():
            return True
        if supervisor.runtime.usb_connected and _exists(APP):
            # The Mac owns the flash, so the blob could not be written: the
            # program already there is the best the board can do until the
            # cable path copies the new one (scripts/mpy-cross.sh).
            print("loader: running the %s already on flash" % APP)
            return True
    except Exception as err:  # noqa: BLE001 - nothing may escape before _fail
        _fail("preparing %s" % APP, err)
        return False
    # Wall power and no usable program: never run a stale one quietly, or the
    # board would report the new code.py's ETag while running the old app.
    _fail("no runnable %s" % APP)
    return False


if _prepare():
    # The extraction's garbage goes first, so the app's bytecode lands in one
    # region rather than in its holes (scripts/m4-heap-probe reports both).
    gc.collect()
    try:
        __import__("m4app")  # the firmware; returns only on a crash
    except Exception as err:  # noqa: BLE001 - a crash in the firmware, at
        #   import or hours in, is boot.py's business, not the REPL's
        _fail("m4app stopped", err)
