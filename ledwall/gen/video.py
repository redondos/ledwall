"""Video sources: a local file, a direct media URL, or a page URL via yt-dlp.

`VideoSource.frames()` yields rgb24 frames at native panel size, the same
shape the test renderers produce; ffmpeg does container, codec, frame-rate
conversion and the scale.
"""
import functools
import json
import os
import select
import shlex
import shutil
import subprocess
import sys
import threading
from collections import deque

from ledwall.geometry import Geometry

# ---- video -----------------------------------------------------------------
# ffmpeg owns the hard parts: container, codec, frame-rate conversion and the
# scale to the selected panel. Area resampling preserves thin bright features
# during large reductions better than the default bicubic filter. Output is
# rgb24 at native panel size, the same shape the test renderers produce.
# Suffixes ffmpeg opens itself; any other http(s) source goes through yt-dlp.
DIRECT_SUFFIXES = (".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".ts",
                   ".mpg", ".mpeg", ".gif", ".m3u8", ".mpd")
# 720p already carries 450x the panel's pixel count; larger only costs
# bandwidth and decode time.
MAX_HEIGHT = 720
# AV1 counts as decodable only with a software decoder: this ffmpeg lists a
# bare `av1` entry that is hwaccel-only and dies on this Mac with "Your
# platform doesn't support hardware accelerated AV1 decoding", and YouTube's
# best <=720p stream is AV1 — an unconstrained selector spews "Missing
# Sequence Header" forever instead of failing.
AV1_DECODERS = ("libdav1d", "libaom-av1")
# No frame within this many seconds: the source is dead or wedged. ffmpeg does
# not always exit in that case (see AV1 above), so the read side has to be the
# one that gives up. Startup gets its own, larger budget: a seek into an http
# source costs a range request plus a decoder warm-up, and 20 s was measured
# too tight for `--video-start 300` on YouTube.
FIRST_FRAME_S = 45.0
STALL_S = 20.0
# Extractors rot fast: the yt-dlp on PATH here (2025.09.26) failed every
# YouTube URL with "The page needs to be reloaded" on 2026-08-17, where
# 2026.07.04 resolved them instantly. uv is already required to run this
# script, so a failed resolve retries once with a throwaway current yt-dlp
# rather than blaming the URL.
YTDLP_FALLBACK = ["uvx", "--quiet", "yt-dlp@latest"]
# A CDN that stalls mid-stream must not end playback silently; only valid for
# http inputs, so these are appended per-input, not unconditionally.
HTTP_OPTS = ["-reconnect", "1", "-reconnect_streamed", "1",
             "-reconnect_delay_max", "5"]


@functools.lru_cache(maxsize=1)
def _ffmpeg_version() -> str:
    got = subprocess.run(["ffmpeg", "-hide_banner", "-version"],
                         capture_output=True, text=True)
    first = got.stdout.splitlines()[:1]
    return first[0].split(" Copyright")[0] if first else "version unknown"


@functools.lru_cache(maxsize=1)
def _ffmpeg_decoders() -> frozenset:
    """Video decoder names this ffmpeg build lists."""
    got = subprocess.run(["ffmpeg", "-hide_banner", "-decoders"],
                         capture_output=True, text=True)
    names = set()
    for line in got.stdout.splitlines():
        parts = line.split()
        # " V....D av1   Alliance for Open Media AV1"; the legend rows that
        # open the listing have "=" in the name column.
        if len(parts) >= 3 and parts[0].startswith("V") and parts[1] != "=":
            names.add(parts[1])
    return frozenset(names)


@functools.lru_cache(maxsize=1)
def _ytdlp_format() -> str:
    """Format selector preferring codecs this ffmpeg can actually decode."""
    have = _ffmpeg_decoders()
    prefs = []
    if "h264" in have:
        prefs.append(f"bv*[height<={MAX_HEIGHT}][vcodec^=avc1]")
    if "vp9" in have or "libvpx-vp9" in have:
        prefs.append(f"bv*[height<={MAX_HEIGHT}][vcodec^=vp9]")
    if any(dec in have for dec in AV1_DECODERS):
        prefs.append(f"bv*[height<={MAX_HEIGHT}][vcodec^=av01]")
    prefs += [f"b[height<={MAX_HEIGHT}]", "b"]
    return "/".join(prefs)


@functools.lru_cache(maxsize=1)
def _ffmpeg_filters() -> frozenset:
    """Filter names this ffmpeg build actually has.

    A missing filter aborts the whole graph, and the GPL-only colour filters
    are absent from LGPL builds — the ffmpeg 6.1.1 on PATH here has no `eq` —
    so the punch chain is assembled from what is present.
    """
    got = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                         capture_output=True, text=True)
    names = set()
    for line in got.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "->" in parts[2]:
            names.add(parts[1])
    return frozenset(names)


def _punch_chain() -> list[str]:
    """Contrast/saturation boost plus edge restore, for --video-punch."""
    have = _ffmpeg_filters()
    chain = []
    if "eq" in have:
        chain.append("eq=contrast=1.25:saturation=1.45:gamma=0.92")
    else:
        # colorlevels pulls the black and white points inward, which is the
        # midtone stretch eq's contrast does; hue carries the saturation.
        if "colorlevels" in have:
            chain.append("colorlevels=rimin=0.05:gimin=0.05:bimin=0.05"
                         ":rimax=0.92:gimax=0.92:bimax=0.92")
        if "hue" in have:
            chain.append("hue=s=1.45")
    if "unsharp" in have:
        chain.append("unsharp=3:3:0.7")
    elif "convolution" in have:
        sharpen = "0 -1 0 -1 5 -1 0 -1 0"  # sums to 1, so no rescale needed
        chain.append(f"convolution={sharpen}:{sharpen}:{sharpen}:{sharpen}")
    if not chain:
        print("[video] --video-punch: this ffmpeg has none of the colour "
              "filters it needs; playing the source unmodified")
    return chain


def _video_filter(fps: float, fit: str, punch: bool, geo: Geometry) -> str:
    w, h = geo.width, geo.height
    if fit == "cover":
        fitter = (f"scale={w}:{h}:force_original_aspect_ratio=increase"
                  f":flags=area,crop={w}:{h}")
    elif fit == "stretch":
        fitter = f"scale={w}:{h}:flags=area"
    else:
        fitter = (f"scale={w}:{h}:force_original_aspect_ratio=decrease"
                  f":flags=area,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2")
    chain = [f"fps={fps:g}", fitter]
    if punch:
        # Four-bit matrix output makes mid-tones muddy; contrast, saturation,
        # and light sharpening restore edges lost in the area reduction.
        chain += _punch_chain()
    return ",".join(chain)


def _drain(stream, tag: str, sink: deque, limit: int = 6):
    """Echo a child's stderr, capped.

    A wedged decoder repeats one error per packet — an unusable AV1 stream
    produced 79k lines in five minutes here — so only the first `limit` lines
    are printed; the ring buffer keeps the latest for the failure report.
    """
    shown = suppressed = 0
    for raw in stream:
        line = raw.decode("utf-8", "replace").rstrip()
        if not line:
            continue
        sink.append(line)
        if shown < limit:
            shown += 1
            print(f"[{tag}] {line}")
        else:
            suppressed += 1
    if suppressed:
        print(f"[{tag}] … {suppressed} more messages suppressed")


def _last_line(text: str) -> str:
    return (text.strip().splitlines() or ["no error output"])[-1]


def _header_map(raw: str) -> dict:
    """yt-dlp's `%(http_headers)j` as a dict, or empty when unparseable."""
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def _header_opts(headers: dict) -> list[str]:
    """ffmpeg args carrying yt-dlp's HTTP headers for a resolved media URL.

    YouTube mints CDN URLs against the client that asked for them: fetching one
    without that User-Agent times out silently (measured — ffmpeg sat on a
    googlevideo TCP connect until it gave up).
    """
    rest = dict(headers)
    opts = []
    # ffmpeg always sends a User-Agent, so this one has to replace it rather
    # than be appended as a second copy.
    agent = rest.pop("User-Agent", None)
    if agent:
        opts += ["-user_agent", agent]
    joined = "".join(f"{k}: {v}\r\n" for k, v in rest.items())
    if joined:
        opts += ["-headers", joined]
    return opts


class VideoSource:
    """Native-size rgb24 frames decoded from a file, stream URL, or video page.

    Local paths and direct media URLs go straight into ffmpeg, which can seek
    them and loop them in-process (`-stream_loop -1`).

    A page URL (YouTube et al) is **streamed through yt-dlp** by default:
    `yt-dlp -o - | ffmpeg -i pipe:0`. Handing ffmpeg the extractor-resolved CDN
    URL is faster to seek but no longer works on YouTube — measured 2026-08-17,
    a freshly resolved `itag=298` URL returned 403 to ffmpeg *and* to curl,
    with any header set or none, while yt-dlp's own fetch of the same video
    streamed fine. `--video-direct` asks for that path anyway (other sites, and
    it keeps `-stream_loop`); zero frames from it falls back to the pipe.
    """

    def __init__(self, src: str, fps: float, geo: Geometry,
                 fit: str = "contain",
                 punch: bool = False, start: float = 0.0, loop: bool = False,
                 fmt: str | None = None, ytdlp: str | None = None,
                 direct: bool = False):
        binary = shutil.which("ffmpeg")
        if binary is None:
            sys.exit("--video needs ffmpeg on PATH (brew install ffmpeg)")
        # Which ffmpeg matters and is not obvious: this machine has an asdf
        # 6.1.1 (LGPL: no eq filter, no libdav1d) and a Homebrew 9.0.1 that has
        # both, and PATH order differs between a shell and a launched service.
        print(f"[video] {binary} {_ffmpeg_version()}")
        self.src = src
        self.geo = geo
        self.filter = _video_filter(fps, fit, punch, geo)
        self.start = start
        self.loop = loop
        self.fmt = fmt or _ytdlp_format()
        self.ytdlp = shlex.split(ytdlp) if ytdlp else None
        self.direct = direct
        self._buf = bytearray(geo.video_bytes)
        self.headers: list[str] = []
        self.base: list[str] | None = None
        self.feed_cmd: list[str] | None = None
        self.piping = False
        self.input = self._resolve(src)
        self._spawn()

    @property
    def seekable(self) -> bool:
        return not self.piping

    def _ytdlp_base(self) -> list[str]:
        if self.ytdlp:
            return self.ytdlp
        if shutil.which("yt-dlp"):
            return ["yt-dlp"]
        if shutil.which("uvx") is None:
            sys.exit(f"--video: {self.src} is a page URL and needs yt-dlp "
                     f"(brew install yt-dlp) or uv")
        return YTDLP_FALLBACK

    @staticmethod
    def _ytdlp_version(base: list[str]) -> str:
        """The resolver's version, printed because it is the usual suspect.

        `yt-dlp` on PATH is not necessarily the one that was just installed:
        an asdf shim resolved to 2025.09.26 from the repo root and to 2026.07.04
        inside matrix-stream/, from two different .tool-versions files.
        """
        got = subprocess.run([*base, "--version"], capture_output=True,
                             text=True)
        return got.stdout.strip() or "version unknown"

    def _ytdlp_resolve(self, base: list[str]):
        return subprocess.run(
            [*base, "--quiet", "--no-warnings", "-f", self.fmt,
             "--print", "%(url)s", "--print", "%(http_headers)j", self.src],
            capture_output=True, text=True,
        )

    def _feed_cmd(self, base: list[str]) -> list[str]:
        # No --download-sections: yt-dlp cuts with its own ffmpeg and, writing
        # to stdout, produced a stream ours could not open ("ffmpeg exited with
        # code 8" -> "Invalid data found") at some offsets and not others —
        # measured failing at 60 s and 240 s, working at 30 s and 120 s on the
        # same video. Seeking is done on our side instead.
        return [*base, "--quiet", "--no-warnings", "-f", self.fmt, "-o", "-",
                self.src]

    def _can_escalate(self) -> bool:
        """True if a current yt-dlp is still worth trying.

        An explicit --video-ytdlp is respected as given; nothing is silently
        substituted for it.
        """
        return (self.ytdlp is None and self.base != YTDLP_FALLBACK
                and shutil.which("uvx") is not None)

    def _resolve(self, src: str) -> str:
        """The ffmpeg input for src; sets self.headers/feed_cmd/piping."""
        if not src.startswith(("http://", "https://")):
            if not os.path.exists(src):
                sys.exit(f"--video: no such file: {src}")
            return src
        if os.path.splitext(src.split("?", 1)[0])[1].lower() in DIRECT_SUFFIXES:
            return src
        base = self._ytdlp_base()
        version = self._ytdlp_version(base)
        self.base = base
        self.feed_cmd = self._feed_cmd(base)
        if not self.direct:
            # Default: yt-dlp fetches. It is the only client YouTube still
            # serves, and this skips a whole extraction round trip.
            print(f"[video] streaming {src} through {' '.join(base)} "
                  f"{version} ({self.fmt})")
            self.piping = True
            return "pipe:0"
        print(f"[video] resolving {src} with {' '.join(base)} {version} "
              f"({self.fmt}) — --video-direct")
        got = self._ytdlp_resolve(base)
        if got.returncode and base != YTDLP_FALLBACK and self.ytdlp is None \
                and shutil.which("uvx"):
            print(f"[video] {base[0]} {version} failed "
                  f"({_last_line(got.stderr)}); retrying with a current yt-dlp")
            base = YTDLP_FALLBACK
            self.base = base
            self.feed_cmd = self._feed_cmd(base)
            got = self._ytdlp_resolve(base)
        if got.returncode:
            sys.exit(f"--video: yt-dlp cannot read {src}: "
                     f"{_last_line(got.stderr)}")
        lines = got.stdout.splitlines()
        url = lines[0].strip() if lines else ""
        if not url.startswith("http"):
            print("[video] no single stream URL for that format; piping instead")
            self.piping = True
            return "pipe:0"
        self.headers = _header_opts(_header_map(lines[1] if len(lines) > 1
                                                else ""))
        return url

    def _spawn(self):
        self.errs = deque(maxlen=4)
        self.delivered = 0
        self.stalled = False
        self.feed = None
        stdin = None
        if self.piping:
            self.feed = subprocess.Popen(self.feed_cmd, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
            threading.Thread(target=_drain, daemon=True,
                             args=(self.feed.stderr, "yt-dlp", self.errs)).start()
            stdin = self.feed.stdout
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
        if stdin is None:
            cmd.append("-nostdin")
        if self.loop and not self.piping:
            cmd += ["-stream_loop", "-1"]
        if self.input.startswith("http"):
            cmd += HTTP_OPTS + self.headers
        if self.start:
            # On a pipe this is a decode-and-discard: unavoidable, and still
            # more reliable than making yt-dlp cut the stream.
            cmd += ["-ss", f"{self.start:g}"]
        cmd += ["-i", self.input, "-an", "-sn", "-dn", "-vf", self.filter,
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
        # bufsize=0: an unbuffered stdout lets select() below see readiness
        # honestly, so a wedged decoder cannot park the reader forever.
        self.proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0)
        if stdin is not None:
            stdin.close()  # ffmpeg owns the read end; holding it hides EOF
        threading.Thread(target=_drain, daemon=True,
                         args=(self.proc.stderr, "ffmpeg", self.errs)).start()

    def read(self) -> bytearray | None:
        """One full frame, or None at end of stream or after a stall.

        The returned buffer is reused on the next call: callers convert or copy
        before reading again (rgb888_to_frame and the GIF export both do).
        """
        out = self.proc.stdout
        view = memoryview(self._buf)
        budget = STALL_S if self.delivered else FIRST_FRAME_S
        got = 0
        while got < self.geo.video_bytes:
            if not select.select([out], [], [], budget)[0]:
                self.stalled = True
                print(f"[video] no frame for {budget:g}s; abandoning this "
                      f"attempt")
                return None
            n = out.readinto(view[got:])
            if not n:
                return None
            got += n
        return self._buf

    def frames(self):
        """Yield frames until the source ends; with loop=True, forever."""
        while True:
            frame = self.read()
            if frame is not None:
                self.delivered += 1
                yield frame
                continue
            code = self.close()
            why = "; ".join(self.errs) or f"exit {code}"
            # A stall means ffmpeg was alive and fetching, just too slowly:
            # re-requesting the same CDN object through yt-dlp made it worse
            # (measured: 403, then a partial file), so only a hard failure
            # escalates. A stall exits and lets run-bridge.sh start over with
            # freshly resolved URLs.
            if (not self.delivered and not self.piping and self.feed_cmd
                    and not self.stalled):
                if self._can_escalate():
                    # A stale yt-dlp resolves URLs the CDN then rejects
                    # (measured: 403 from googlevideo), so escalate the
                    # downloader, not just the transport.
                    self.base = YTDLP_FALLBACK
                    self.feed_cmd = self._feed_cmd(self.base)
                print(f"[video] direct fetch produced no frames ({why}); "
                      f"retrying through {' '.join(self.base)}")
                self.piping = True
                self.input = "pipe:0"
                self.headers = []
                self._spawn()
                continue
            if not self.loop or not self.piping:
                if code:
                    print(f"[video] ffmpeg exited {code}: {why}")
                return
            if self.delivered:
                # Mid-playback end on a piped source. We cannot tell a truncated
                # fetch from a real EOF here, so say so instead of silently
                # replaying frame 0 - which is what the restart looks like from
                # the panel, and what cost a debugging session on 2026-09-02
                # (yt-dlp hit HTTP 403 ~85 s in, every time).
                print(f"[video] source ended after {self.delivered} frames "
                      f"({why}); restarting from the beginning. If this was "
                      f"mid-playback, the URL was throttled or expired - fetch "
                      f"the file once and stream that instead:\n"
                      f"  uvx yt-dlp -f 'bv*[height<=480]' -o /tmp/clip.mp4 URL")
                self.delivered = 0
            self._spawn()  # unseekable: loop by refetching from the top

    def close(self) -> int:
        """Stop the child processes; returns ffmpeg's exit code."""
        for proc in (self.proc, self.feed):
            if proc is None:
                continue
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self.proc.stdout.close()
        return self.proc.returncode or 0

