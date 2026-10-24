"""ledwall — everything that puts pictures on the two HUB75 panels.

    ledwall.geometry   panel profiles and the process-wide frame geometry
    ledwall.gen        pattern renderers, video decode, GIF baking (pure: frames out)
    ledwall.sink       transports that take frames to a board: USB serial, TCP, OPC in
    ledwall.cli        the `ledwall` command (Chromatik/OPC bridge, test patterns, bakes)

visualsgen/server.py imports `ledwall.gen` so the k8s bake service renders with
the very same generators the flash playlist was built with.
"""

__version__ = "0.5.0.dev0"
