# Enable the second USB CDC channel for binary frame streaming, and roll a
# failed self-update back.
# Console (REPL) stays on the first channel for logs/debug.
# boot.py runs only on hard reset / power-up.
#
# Flash ownership matrix (who may write to CIRCUITPY):
#
#   Mac attached (USB data)  -> the host owns the flash. CircuitPython stays
#                               read-only, so sync-gifs.sh / cp code.py work.
#                               Modality 1 (USB streaming from the bridge) and
#                               modality 3 (local /gifs playlist) are live.
#   Wall power (no USB host) -> the device owns the flash: code.py remounts /
#                               writable on its first server poll and caches
#                               the baked GIF as /server.gif. Modality 2
#                               (poll led-visualsgen over WiFi) and modality 3.
#
# The remount deliberately does NOT happen here. supervisor.runtime.usb_connected
# is tud_ready(), and CircuitPython starts the USB device stack *after* boot.py
# (main.c run_boot_py(): "USB isn't up, so we can write the file"; usb_init()
# runs later, from supervisor_workflow_start). So at boot.py time the flag reads
# False on every boot, Mac attached or not -- remounting here would hand the
# flash to CircuitPython permanently and make CIRCUITPY read-only to the Mac.
# code.py does it instead, once enumeration has settled: see flash_writable().
import os
import storage
import usb_cdc

import microcontroller

usb_cdc.enable(console=True, data=True)

# ---- rollback for a self-update that cannot run ----------------------------
#
# code.py can replace itself over WiFi (fw_check), which is the only way this
# board gets a fix without a cable. The failure it cannot handle itself is the
# one where the *new* file does not reach a working state: a code.py that
# raises on import leaves the board at the REPL with no network and no panel,
# and recovery would need the cable this feature exists to avoid.
#
# So: nvm[3] counts boots since an update. code.py zeroes it once it has run
# FW_FIRST_CHECK_S with the panel playing (fw_mark_healthy). Three boots that
# never got that far mean the new file is the problem, and /code.py.bak -- the
# copy fw_install made before the swap -- goes back.
#
# This is the one place the counter can be acted on, because boot.py is also
# the one place a remount is free: the USB stack is not up yet, so taking the
# flash writable here cannot steal it from an attached Mac as long as it is
# handed straight back (CircuitPython re-evaluates readonly after boot.py).
FW_TRIES = 3
NVM_FW_TRIES = 3  # keep in step with code.py
FW_PATH = "/code.py"
FW_BAK = "/code.py.bak"
FW_ETAG = "/code.etag"  # code.py's FW_ETAG_PATH; dropped with a rollback

nvm = microcontroller.nvm
if nvm is not None:
    tries = nvm[NVM_FW_TRIES]
    if tries == 0xFF:  # never written
        tries = 0
    try:
        os.stat(FW_BAK)
        have_backup = True
    except OSError:
        have_backup = False
    if have_backup and tries >= FW_TRIES:
        try:
            storage.remount("/", readonly=False)
            os.remove(FW_PATH)
            os.rename(FW_BAK, FW_PATH)
            nvm[NVM_FW_TRIES] = 0
            # The etag describes the file that just lost: leave it and the
            # board would answer every hourly check with If-None-Match for a
            # build it is no longer running, collect 304s forever and never
            # see the fix. Observed 2026-10-25 after the first real rollback.
            try:
                os.remove(FW_ETAG)
            except OSError:
                pass
            print("boot: %d boots without a healthy mark; restored %s"
                  % (tries, FW_BAK))
        except OSError as err:
            print("boot: cannot roll back (%s)" % err)
        finally:
            try:
                storage.remount("/", readonly=True)
            except OSError:
                pass
    elif have_backup:
        # Count this attempt. A healthy run clears it; a hang, a crash or a
        # power cut leaves it, which is exactly what should accumulate.
        nvm[NVM_FW_TRIES] = tries + 1
