"""Frame producers. Pure: numpy/PIL in, frames or GIF files out, no board."""
from ledwall.gen.gif import export_gif, export_loop_gif, export_video_gif
from ledwall.gen.patterns import BACKGROUNDS, PATTERNS, make_test_renderer
from ledwall.gen.video import YTDLP_FALLBACK, VideoSource

__all__ = ["BACKGROUNDS", "PATTERNS", "VideoSource", "YTDLP_FALLBACK",
           "export_gif", "export_loop_gif", "export_video_gif",
           "make_test_renderer"]
