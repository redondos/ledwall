"""usb_cdc.data over a serial port, the transport both boards share."""
import sys

import serial
from serial.tools import list_ports

def find_data_port(explicit: str | None) -> str:
    if explicit:
        return explicit
    candidates = []
    for p in list_ports.comports():
        blob = " ".join(filter(None, (p.device, p.description, p.interface or "")))
        if "usbmodem" not in p.device and "ACM" not in p.device:
            continue
        candidates.append((p, blob))
    # CircuitPython enumerates the data channel as the second CDC interface.
    for p, blob in candidates:
        if "CDC2" in blob or "data" in blob.lower():
            return p.device
    if len(candidates) == 2:
        # Fall back to the higher-numbered interface (console enumerates first).
        return sorted(c[0].device for c in candidates)[1]
    names = ", ".join(c[0].device for c in candidates) or "none found"
    sys.exit(
        f"cannot identify the usb_cdc data port (candidates: {names}); "
        "pass --port explicitly"
    )


class SerialSink:
    """usb_cdc.data, the transport both boards share."""

    transport = "serial"

    def __init__(self, dev: str):
        self.name = dev
        try:
            # exclusive=True sets TIOCEXCL: a second bridge is refused instead
            # of interleaving frames into the same port. Two writers at 30 fps
            # each exceed the link's measured ~205 KB/s, the device counts the
            # sum (observed: rx 46 fps for two 30 fps senders), and the board
            # dropped off USB entirely during one such overlap.
            self.ser = serial.Serial(dev, baudrate=115200, write_timeout=5,
                                     exclusive=True)
        except serial.SerialException as err:
            sys.exit(f"[serial] cannot open {dev}: {err}\n"
                     f"[serial] another bridge already owns it? "
                     f"pgrep -fl ledwall")
        # Flush pad: a device desynced by a mid-frame interruption scans past
        # zeros (which cannot contain the magic) and locks onto the next header.
        self.ser.write(b"\x00" * 8192)

    def write(self, data: bytes) -> bool:
        self.ser.write(data)
        return True

    def close(self) -> None:
        self.ser.close()
