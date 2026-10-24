"""Panel profiles and the frame geometry every renderer and sink reads.

Geometry is an explicit value, not process state: `Geometry.of("64x64")`
builds an immutable descriptor and every renderer, source and sink takes one
as an argument. `ledwall.cli` builds it once from `--panel`; visualsgen builds
one per registered panel. Two panels can therefore be rendered concurrently —
visualsgen streams 64x64 frames from one thread while 64x32 bakes run in
another, and neither can see the other's size.
"""
from dataclasses import dataclass
from functools import cached_property

MAGIC = b"\xa5\x5a\xc3\x3c"
PANELS = {"64x32": (64, 32), "64x64": (64, 64)}
# The MatrixPortal S3's TCP frame port (boards/matrixportal-s3/code.py's MATRIX_STREAM_PORT
# default). USB CDC on that board caps at 57 KB/s; this path measured
# 517 KB/s device-side, so it is the only way to drive 64x64 at full rate.
STREAM_PORT = 5001


@dataclass(frozen=True)
class Geometry:
    """One panel's frame sizes. Immutable, hashable, cheap to pass around."""

    width: int
    height: int

    @staticmethod
    def of(name: str) -> "Geometry":
        """Look up a profile by its "WxH" key."""
        try:
            return Geometry(*PANELS[name])
        except KeyError:
            raise ValueError(
                f"unknown panel {name!r}; valid names: {', '.join(PANELS)}"
            ) from None

    @property
    def name(self) -> str:
        """The key PANELS uses — the same string visualsgen routes on."""
        return "%dx%d" % (self.width, self.height)

    @property
    def frame_bytes(self) -> int:
        """RGB565 framebuffer size."""
        return self.width * self.height * 2

    @property
    def video_bytes(self) -> int:
        """rgb24 frame size, what ffmpeg writes."""
        return self.width * self.height * 3

    @cached_property
    def frame_header(self) -> bytes:
        return (
            MAGIC
            + self.frame_bytes.to_bytes(2, "little")
            + (self.frame_bytes ^ 0xFFFF).to_bytes(2, "little")
        )

    @cached_property
    def sizes(self) -> dict:
        """Accepted OPC pixel counts -> (width, height, upscale factor)."""
        return {
            (self.width // scale) * (self.height // scale):
                (self.width // scale, self.height // scale, scale)
            for scale in (1, 2, 4)
        }
