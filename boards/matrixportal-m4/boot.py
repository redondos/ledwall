# Enable the second USB CDC channel for binary frame streaming.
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
import usb_cdc

usb_cdc.enable(console=True, data=True)
