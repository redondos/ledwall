"""Chromatik -> MatrixPortal bridge: OPC in, USB serial or TCP out.

Accepts Open Pixel Control (OPC) over TCP on --listen (Chromatik's native
"opc"/"tcp" output), converts RGB888 to the selected panel's native RGB565
little-endian framebuffer layout, and streams framed payloads over the
MatrixPortal's usb_cdc data channel.

Reader and writer are decoupled: the reader always drains the TCP socket and
keeps only the latest frame; the serial writer runs at its own pace. If the
sender outruns the device, frames are dropped (realtime semantics) instead of
back-pressuring Chromatik or wedging the board.

Panel profiles:
- 64x32 (default): native 64x32, or 2x/4x input for the M4 panel.
- 64x64: native 64x64, or 2x/4x square input for the S3 panel.

    ledwall --panel 64x32
    ledwall --panel 64x64 --test plasma
    ledwall --panel 64x64 --video clip.mp4
    ledwall --panel 64x64 --port /dev/cu.usbmodemXXX --fps 30
    ledwall --test particles --gif catalog/gifs/0-particles.gif --gif-colors 32

`run-bridge.sh` wraps this with a restart loop for the device going away.
"""
import argparse
import sys
import threading
import time

import serial

from ledwall.geometry import PANELS, STREAM_PORT, Geometry
from ledwall.gen import (BACKGROUNDS, PATTERNS, YTDLP_FALLBACK, VideoSource,
                         export_gif, export_video_gif, make_test_renderer)
from ledwall.sink import (LatestFrame, SerialSink, TcpSink, find_data_port,
                          opc_reader, rgb888_to_frame)

def test_generator(pattern: str, fps: float, mailbox: LatestFrame, stats: dict,
                   geo: Geometry, text: str = "", bg: str = "plasma",
                   cap: float = 1.0):
    render, _ = make_test_renderer(pattern, text, bg, geo)
    print(f"[test] generating '{pattern}' at {fps} fps")
    t0 = time.monotonic()
    period = 1.0 / fps
    next_t = t0
    while True:
        t = time.monotonic() - t0
        px = render(t)
        frame, duty = rgb888_to_frame(px.tobytes(), geo, cap)
        stats["rx"] += 1
        stats["duty"] = duty
        mailbox.put(frame)
        next_t += period
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()  # fell behind; resynchronize, don't burst


def video_generator(source: VideoSource, fps: float, mailbox: LatestFrame,
                    stats: dict, done: threading.Event, geo: Geometry,
                    cap: float = 1.0):
    """Pace decoded frames into the mailbox at fps.

    Pacing here instead of with ffmpeg's -re makes the OS pipe the flow
    control: decoding to matrix resolution is far faster than realtime, so
    ffmpeg blocks on a full pipe and the mailbox never has to drop a frame.
    """
    period = 1.0 / fps
    next_t = time.monotonic()
    for frame in source.frames():
        frame, duty = rgb888_to_frame(frame, geo, cap)
        stats["rx"] += 1
        stats["played"] += 1
        stats["duty"] = duty
        mailbox.put(frame)
        next_t += period
        delay = next_t - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_t = time.monotonic()  # fell behind; resynchronize, don't burst
    print("[video] end of source")
    done.set()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", help="usb_cdc data serial port (auto-detect if omitted)")
    ap.add_argument("--tcp", metavar="HOST[:PORT]",
                    help="stream to a listening MatrixPortal S3 over TCP "
                         f"instead of USB serial (default port {STREAM_PORT}); "
                         "~9x the USB CDC rate, so it is what 64x64 needs")
    ap.add_argument("--panel", choices=PANELS, default="64x32",
                    help="target panel geometry (default: 64x32)")
    ap.add_argument("--listen", default="127.0.0.1", help="OPC bind address")
    ap.add_argument("--opc-port", type=int, default=7890, help="OPC TCP port")
    ap.add_argument("--test", nargs="?", const="plasma",
                    choices=PATTERNS,
                    help="generate a test animation instead of serving OPC")
    ap.add_argument("--text", default="LAST CALL",
                    help="caption for --test text (blurs in and out)")
    ap.add_argument("--bg", default="plasma",
                    choices=BACKGROUNDS,
                    help="background for --test text")
    ap.add_argument("--fps", type=float, default=30.0,
                    help="test/video frame rate")
    ap.add_argument("--video", metavar="SRC",
                    help="play a video instead of serving OPC: a local file, a "
                         "direct media/stream URL, or a page URL (resolved with "
                         "yt-dlp). Needs ffmpeg on PATH")
    ap.add_argument("--video-fit", default="contain",
                    choices=["contain", "cover", "stretch"],
                    help="how source footage meets the selected panel: "
                         "letterbox, crop to fill, or distort")
    ap.add_argument("--video-start", type=float, default=0.0, metavar="SECONDS",
                    help="seek this far into the source before playing")
    ap.add_argument("--video-loop", action="store_true",
                    help="repeat the source instead of exiting at its end")
    ap.add_argument("--video-punch", action="store_true",
                    help="boost contrast/saturation and re-sharpen edges")
    ap.add_argument("--max-duty", type=float, default=1.0, metavar="FRACTION",
                    help="dim any frame whose mean subpixel level exceeds this "
                         "(1.0 = off). Panel current tracks that mean: the GIF "
                         "playlist sits at 0.06-0.22 while real video measures "
                         "0.58-0.85, and the panel runs off USB VBUS")
    ap.add_argument("--video-format", metavar="SELECTOR",
                    help="yt-dlp format selector for page URLs (default: the "
                         "best stream at most 720p tall in a codec this ffmpeg "
                         "can decode)")
    ap.add_argument("--video-ytdlp", metavar="CMD",
                    help="yt-dlp command to resolve page URLs with, e.g. "
                         f"{' '.join(YTDLP_FALLBACK)!r} or one carrying "
                         "'--cookies-from-browser chrome' (default: yt-dlp on "
                         "PATH, retried with a current one if it fails)")
    ap.add_argument("--video-direct", action="store_true",
                    help="hand ffmpeg the extractor-resolved CDN URL instead of "
                         "streaming through yt-dlp: faster seeks and in-process "
                         "looping, but YouTube answers those URLs with 403")
    ap.add_argument("--gif", metavar="PATH",
                    help="render one seamless loop of the --test pattern to an "
                         "animated GIF and exit (no device needed)")
    ap.add_argument("--gif-fps", type=float, default=25.0,
                    help="GIF frame rate; use 10/20/25/50 for exact GIF timing")
    ap.add_argument("--seconds", type=float,
                    help="override GIF length (default: one exact loop, or 6s "
                         "for aperiodic patterns)")
    ap.add_argument("--gif-crossfade", type=float, default=0.5, metavar="SECONDS",
                    help="tail crossfade that hides the wrap seam of aperiodic "
                         "patterns (0 disables); ignored when the loop is exact")
    ap.add_argument("--gif-colors", type=int, default=256, choices=range(2, 257),
                    metavar="N", help="palette size per frame; lower shrinks "
                                      "the file stored on the device")
    args = ap.parse_args()
    geo = Geometry.of(args.panel)

    if args.video and args.test:
        ap.error("--video and --test are different sources; pick one")
    if args.tcp and args.port:
        ap.error("--tcp and --port are different transports; pick one")

    if args.gif:
        if args.video:
            export_video_gif(
                args.gif,
                VideoSource(args.video, args.gif_fps, geo, args.video_fit,
                            args.video_punch, args.video_start, loop=False,
                            fmt=args.video_format, ytdlp=args.video_ytdlp,
                            direct=args.video_direct),
                args.gif_fps, args.seconds or 6.0, geo, args.gif_crossfade,
                args.gif_colors,
            )
            return
        if not args.test:
            sys.exit("--gif requires --test <pattern> or --video <src>")
        export_gif(args.gif, args.test, args.text, args.bg, args.gif_fps,
                   args.seconds, geo, args.gif_crossfade, args.gif_colors)
        return

    # Built before the port is touched: a bad path or a yt-dlp failure should
    # exit before the device is put into stream mode.
    source = None
    if args.video:
        source = VideoSource(args.video, args.fps, geo, args.video_fit,
                             args.video_punch, args.video_start, args.video_loop,
                             args.video_format, args.video_ytdlp,
                             args.video_direct)
        print(f"[video] {args.video} -> {geo.width}x{geo.height} @ {args.fps:g} fps, "
              f"fit {args.video_fit}"
              + (", looping" if args.video_loop else "")
              + ("" if source.seekable else ", piped from yt-dlp"))

    if args.tcp:
        _host, _, _port = args.tcp.partition(":")
        try:
            sink = TcpSink(_host, int(_port or STREAM_PORT))
        except OSError as err:
            sys.exit(f"[tcp] cannot reach {_host}:{_port or STREAM_PORT}: {err}\n"
                     f"[tcp] is the board up and listening? "
                     f"curl -m 4 -s http://{_host}/cp/version.json")
    else:
        sink = SerialSink(find_data_port(args.port))
    print(f"[{sink.transport}] streaming to {sink.name}")

    mailbox = LatestFrame()
    stats = {"rx": 0, "tx": 0, "badsize": None, "played": 0, "duty": 0.0}

    done = threading.Event()

    if source is not None:
        src = threading.Thread(
            target=video_generator,
            args=(source, args.fps, mailbox, stats, done, geo, args.max_duty),
            daemon=True,
        )
    elif args.test:
        src = threading.Thread(
            target=test_generator,
            args=(args.test, args.fps, mailbox, stats, geo, args.text, args.bg,
                  args.max_duty),
            daemon=True
        )
    else:
        src = threading.Thread(
            target=opc_reader,
            args=(args.listen, args.opc_port, mailbox, stats, geo, args.max_duty),
            daemon=True,
        )
    src.start()

    header = geo.frame_header
    last_report = time.monotonic()
    lost = False
    try:
        while True:
            frame = mailbox.take(timeout=1.0)
            if frame is not None:
                # Only count what the sink actually delivered. Counting
                # attempts let `out` read 30 fps at a board that was not
                # listening at all (2026-09-02).
                if sink.write(header + frame):
                    stats["tx"] += 1
            elif done.is_set():
                break  # video ended: the device falls back to its playlist
            now = time.monotonic()
            if now - last_report >= 2.0:
                dt = now - last_report
                msg = (
                    f"[bridge] in {stats['rx'] / dt:5.1f} fps | "
                    f"out {stats['tx'] / dt:5.1f} fps | dropped {mailbox.dropped}"
                    f" | duty {stats['duty']:.2f}"
                )
                if stats["badsize"] is not None:
                    msg += (
                        f" | UNSUPPORTED pixel count {stats['badsize']}"
                        f" (expected one of {sorted(geo.sizes)})"
                    )
                    stats["badsize"] = None
                print(msg)
                stats["rx"] = stats["tx"] = 0
                mailbox.dropped = 0
                last_report = now
    except KeyboardInterrupt:
        pass
    except (serial.SerialException, ConnectionError) as err:
        # The board reset, was unplugged mid-frame ("Device not configured"),
        # or stayed unreachable past TcpSink.GIVEUP_S. run-bridge.sh already
        # retries until it comes back, so report one line, not a traceback.
        lost = True
        print(f"[{sink.transport}] {sink.name} went away ({err})")
    finally:
        sink.close()
        if source is not None:
            source.close()

    if lost or (source is not None and not stats["played"]):
        # Nothing reached the panel, or the panel left: exit non-zero so
        # run-bridge.sh retries, the same way it does for a missing device.
        sys.exit(1)


if __name__ == "__main__":
    main()
