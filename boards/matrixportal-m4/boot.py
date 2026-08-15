# Enable the second USB CDC channel for binary frame streaming.
# Console (REPL) stays on the first channel for logs/debug.
# boot.py runs only on hard reset / power-up.
import usb_cdc

usb_cdc.enable(console=True, data=True)
