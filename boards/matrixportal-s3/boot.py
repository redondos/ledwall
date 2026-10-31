# Enable one USB CDC channel for binary frame streaming, and roll a failed
# self-update back.
# ESP32-S3 endpoint limits do not allow storage + console + data together.
# boot.py runs only on hard reset / power-up.
#
# Flash ownership matrix (who may write to CIRCUITPY):
#
#   Mac attached (USB data)  -> the host owns the flash. CircuitPython stays
#                               read-only, so cp code.py works.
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
# The S3 exposes fewer USB endpoints than the M4. Its required combination is
# CIRCUITPY mass storage plus the data CDC interface; console + data + storage
# exceeds the hardware endpoint limit and enters safe mode. HID and MIDI are
# unused and disabled too.
import os
import storage
import usb_cdc
import usb_hid
import usb_midi

import microcontroller

usb_hid.disable()
usb_midi.disable()
usb_cdc.enable(console=False, data=True)

# ---- rollback for a self-update that cannot run ----------------------------
#
# Same contract as the M4's boot.py. code.py replaces itself over WiFi
# (fw_check); what it cannot handle itself is a new file that never reaches a
# working state. nvm[3] counts boots since an update; code.py zeroes it after
# FW_FIRST_CHECK_S of frames on the panel (fw_mark_healthy). Three boots that
# never got that far restore /code.py.bak, the copy fw_install made before
# the swap. The web workflow (deploy.sh push) stays the manual way back.
#
# boot.py is the one place this remount is free: the USB stack is not up
# yet, so taking the flash writable here cannot steal it from an attached
# Mac as long as it is handed straight back.
FW_TRIES = 3
NVM_FW_TRIES = 3  # keep in step with code.py; nvm[2] is the carousel slot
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
            # The etag names the build that just lost; keeping it would earn a
            # 304 for it forever and the board would never see the fix.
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
