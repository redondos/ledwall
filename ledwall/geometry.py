"""Panel profiles and the frame geometry every renderer and sink reads.

The geometry is process-global, selected once by `configure_panel()` before
any renderer, source or sink is built: `ledwall.cli` does it from `--panel`,
visualsgen does it per bake under a lock. Modules read the live values as
`G.WIDTH`, never `from ledwall.geometry import WIDTH` (that snapshots the
default). Threading a Geometry object through instead is the follow-up that
would let two panels bake concurrently; today a bake is ~0.2 s and the lock
is cheap.
"""

MAGIC = b"\xa5\x5a\xc3\x3c"
PANELS = {"64x32": (64, 32), "64x64": (64, 64)}
# The MatrixPortal S3's TCP frame port (boards/matrixportal-s3/code.py's MATRIX_STREAM_PORT
# default). USB CDC on that board caps at 57 KB/s; this path measured
# 517 KB/s device-side, so it is the only way to drive 64x64 at full rate.
STREAM_PORT = 5001


def configure_panel(name: str):
    """Select process-wide geometry before any renderer or source is built."""
    global WIDTH, HEIGHT, FRAME_BYTES, FRAME_HEADER, SIZES, VIDEO_BYTES
    WIDTH, HEIGHT = PANELS[name]
    FRAME_BYTES = WIDTH * HEIGHT * 2
    FRAME_HEADER = (
        MAGIC
        + FRAME_BYTES.to_bytes(2, "little")
        + (FRAME_BYTES ^ 0xFFFF).to_bytes(2, "little")
    )
    SIZES = {
        (WIDTH // scale) * (HEIGHT // scale):
            (WIDTH // scale, HEIGHT // scale, scale)
        for scale in (1, 2, 4)
    }
    VIDEO_BYTES = WIDTH * HEIGHT * 3


configure_panel("64x32")
