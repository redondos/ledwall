# Playing video

`--video` makes ffmpeg the frame source: it decodes, converts frame rate and
scales to 64×32, and hands the bridge rgb24 frames — the same shape the test
renderers produce, so the rest of the pipeline is untouched. Measured on
hardware 2026-08-17: `--fps 30` gives `rx 29.5 fps` on the device console for
both a local file and a YouTube stream, at 123 KB/s over a link measured at
205 KB/s.

```sh
./run-bridge.sh --video clip.mp4                  # plays once, then exits
./run-bridge.sh --video clip.mp4 --video-loop     # repeats until Ctrl-C
./run-bridge.sh --video URL --video-start 90      # seek in first
```

| Flag | Effect |
|---|---|
| `--video-fit contain` (default) | letterbox: whole frame, black bars |
| `--video-fit cover` | crop to fill 2:1 — what most footage wants |
| `--video-fit stretch` | distort to 64×32 |
| `--video-punch` | contrast + saturation boost and a re-sharpen |
| `--max-duty F` | **read [Power](#power-video-is-4x-brighter-than-anything-else-here) first** — dim frames whose mean level exceeds `F` |
| `--video-start S` / `--video-loop` | seek / repeat |
| `--video-format SEL` | yt-dlp format selector (default: best ≤720p in a codec this ffmpeg decodes) |
| `--video-ytdlp CMD` | replace the resolver, e.g. to add `--cookies-from-browser chrome` |
| `--video-direct` | hand ffmpeg the resolved CDN URL instead of piping through yt-dlp (403s on YouTube) |

Two deliberate choices in the scaler: `flags=area` (not the default bicubic),
because 1080p → 2048 px is a ~500:1 area reduction where box-averaging keeps
thin bright features that bicubic rings and drops; and `--video-punch`, because
the panel shows 4 bits per channel on 64×32 — mid-tone footage reads as mush
without it. Pacing happens in the bridge, not with ffmpeg's `-re`: decode is
far faster than realtime, so ffmpeg blocks on a full pipe and the mailbox never
has to drop a frame (`dropped 0` in the stats line, unlike Chromatik input).

## Power: video is 4x brighter than anything else here

The MatrixPortal drives the panel straight from USB VBUS, and panel current
tracks the frame's **mean subpixel level** (`duty` in the stats line), because
the drive is duty-cycled per bit plane. Measured over this repo's own content:

| Content | mean duty | relative draw |
|---|---|---|
| `catalog/gifs/0-particles.gif` | 0.058 | 0.26× |
| `catalog/gifs/3-lastcall-plasma.gif`, `4-…-fire.gif` | 0.219 | 1.0× |
| YouTube clip, dim scene | 0.577 | 2.6× |
| YouTube clip, daylight scene | 0.845 | 3.9× |

Nothing this project shipped before video ever asked for more than 0.25, and
the SMC notices: six `handleSMCOverCurrentEvent() port:1` lines appeared in the
first 15 s of a duty-0.59-0.72 stream on the Mac's own USB-C port, where a
duty-0.06 control and a duty-0.49 video (80 s each) produced none.
`--video-punch` pushes duty higher still.

What that does **not** establish: the two USB dropouts seen on 2026-08-17 are
*not* pinned on current — the duty-0.72 stream that logged those events then
ran 6.5 min at 30 fps with zero drops, and neither dropout logged a port-level
USB event (see
[Troubleshooting](troubleshooting.md#troubleshooting)). Treat duty as a known stressor with a
measured signature, not as the diagnosis.

`--max-duty F` scales any frame whose mean exceeds `F` (dark scenes untouched,
so it is not a flat dimmer). Verified numerically: a full-white frame lands at
panel duty 0.288 under `--max-duty 0.3`, a 0.847 frame likewise, and a 0.251
frame passes through unchanged.

```sh
./run-bridge.sh --video clip.mp4 --max-duty 0.25   # ≈ the playlist's draw
```

For long or unattended runs, cap it and give the panel amps: a 5 V/2 A+ supply,
or the Mac's USB-C port (a known-good supply per
[Power](untethered-gifs.md#power-read-this-before-unplugging)). Anything sustained above ~0.25 is
outside what this hardware has run for hours.

**64×32 is the real constraint, not the plumbing.** Close-ups, titles, logos
and high-contrast motion read; wide shots and anything with small text become
abstract colour. The panel is 2:1 and 16:9 is 1.78:1, so `--video-fit cover`
crops 11% of the frame's height (1920×1080 → 64×36 → 64×32) while `contain`
fits it to 57×32 with 7 px of black split across the sides; framing matters
more than source resolution.

**Streaming writes nothing to flash.** In stream mode the device only blits
into the framebuffer: `stream_until_idle()` has no `open()`, no
`storage.remount()`, and `srv_poll()` is reachable *only* from `gif_mode()`'s
loop, so while bytes are arriving there are no server polls and no flash
writes at all. Verified on hardware: 22 s of streaming produced five `rx 29.5
fps` lines on the device console and zero `srv:`/`gif:` lines. The panel's
flash is therefore untouched by any amount of video — this is the modality to
use when flash wear or the ~1.34 MB budget is the concern.

Which binaries you get is not obvious and both are printed at startup, because
capability differs sharply between builds on this machine:

```
[video] /opt/homebrew/bin/ffmpeg ffmpeg version 9.0.1
[video] resolving https://… with yt-dlp 2026.07.04 (bv*[height<=720][vcodec^=avc1]/…)
```

`~/.asdf/shims/ffmpeg` is 6.1.1 (LGPL: no `eq` filter, no libdav1d) while
`/opt/homebrew/bin/ffmpeg` is 9.0.1 with both, and PATH order differs between
an interactive shell and a launched service. The same shadowing hits yt-dlp:
the asdf shim resolves to 2025.09.26 from the repo root and to 2026.07.04
inside this repo (its own `.tool-versions`). Nothing is assumed — the
filter chain, the AV1 preference and the resolver are all probed — but read
those two lines before debugging anything else.

## Online video

A page URL is **streamed through yt-dlp**: `yt-dlp -f … -o - | ffmpeg -i
pipe:0`. yt-dlp is the only client YouTube still serves, and piping also skips
an extraction round trip. `--video-direct` asks ffmpeg to fetch the
extractor-resolved CDN URL instead (fast seeks, in-process `-stream_loop`); it
works on some sites and is dead on YouTube. Everything here was measured on
2026-08-17:

- **A stale yt-dlp is the most likely failure, and "I upgraded it" is not
  enough.** yt-dlp 2025.09.26 failed *every* YouTube URL with `ERROR:
  [youtube] …: The page needs to be reloaded.`; 2026.07.04 resolved them
  instantly. The trap is which one PATH hands over: `~/.asdf/shims/yt-dlp`
  resolved to 2025.09.26 from the repo root and to 2026.07.04 inside
  this repo, from two different `.tool-versions` files, while a
  Homebrew 2026.07.04 sat unused behind the shim. `run-bridge.sh` cds into
  the repo root first, so it gets the pinned one — and the console prints the
  version it actually ran. A failed resolve still retries once with
  `uvx yt-dlp@latest` (uv is already required to run the bridge).
- **A resolved URL 403s for everyone but yt-dlp, and no header set fixes it.**
  yt-dlp 2026.07.04 resolved an `itag=298` / `c=ANDROID_VR` URL that then
  returned `403 Forbidden` to ffmpeg with (a) no headers, (b) `-user_agent`
  only, (c) the full `%(http_headers)j` set — *and* to plain `curl`, with or
  without a `Range` header, minutes after a freshly resolved URL had served
  `206` to curl. Those URLs are bound to the fetching session, not to a UA.
- **A pre-flight check on that URL is not worth having.** A one-byte range
  probe was tried and removed: it answered `206` and ffmpeg still got `403`
  seconds later, i.e. it produced false confidence at the cost of a request.
  Piping by default is both simpler and the thing that actually works — the
  fallback ladder (zero frames → pipe, escalate the yt-dlp too) stays for
  `--video-direct` and for mid-stream expiry.
- **A mid-playback 403 restarts the video from frame 0, and the errors you see
  are two hops from the cause.** Measured 2026-09-02: a 10-minute YouTube video
  piped from yt-dlp died ~85 s in with `HTTP Error 403: Forbidden`, ffmpeg
  reported `Error splitting the input into NAL units`, and `--video-loop`
  faithfully respawned the chain from the top. The tell is the `duty` column
  replaying its opening sequence (`0.87 0.88 0.93 …`) — frame rate stays a
  healthy 30 fps throughout, so the stats line looks fine. Downstream, the
  frame gap crosses the device's `IDLE_S` = 3 s, so `code.py` closes the socket
  with unread data, the board sends RST, and the host's next `sendall` raises
  `[Errno 32] Broken pipe`. Chasing that pipe error, or the board, is chasing a
  symptom: nothing on the device is wrong and `reset_reason` stays `POWER_ON`.
  The fix is to take the expiring URL out of the playback path:

  ```sh
  uvx yt-dlp -f 'bv*[height<=480]' -o /tmp/clip.mp4 'https://…'
  ./run-bridge.sh --video /tmp/clip.mp4 --video-fit cover --video-punch \
                  --video-loop --panel 64x64 --tcp <board-ip>
  ```

  A local file is seekable, so ffmpeg loops it in-process with `-stream_loop`
  and nothing refetches. `frames()` now prints the frame count and the fetch
  command when a piped source ends mid-playback, instead of restarting mutely.
- **Seeking on the pipe is done by our ffmpeg, not by yt-dlp.**
  `--download-sections "*S-"` was tried and removed: yt-dlp cuts with its own
  ffmpeg and, writing to stdout, produced a stream ours could not open
  (`ffmpeg exited with code 8` → `Invalid data found when processing input`) at
  60 s and 240 s while working at 30 s and 120 s **on the same video**. So
  `--video-start S` is `ffmpeg -ss S` ahead of `-i pipe:0`: a decode-and-discard
  on an unseekable input, slower for deep offsets but reliable (verified at 30,
  60, 120 and 240 s). `--video-loop` on a pipe respawns the chain (a pipe
  cannot `-stream_loop`).
- **Codec, not resolution, is the trap.** The asdf ffmpeg 6.1.1 (LGPL) lists an
  `av1` decoder that is hwaccel-only and dies on Apple Silicon with *"Your
  platform doesn't support hardware accelerated AV1 decoding"*. YouTube's best
  ≤720p stream is AV1, so an unconstrained `bv*` selector produced 79k
  `Missing Sequence Header` lines and never a frame. The default selector
  prefers `avc1`/`vp9` and asks for `av01` only when libdav1d/libaom is present
  — which is why it *does* offer `av01` under Homebrew's 9.0.1.
- That LGPL build also has no `eq` filter, so `--video-punch` probes
  `ffmpeg -filters` and falls back to `colorlevels` + `hue` (+ `unsharp` or a
  `convolution` sharpen kernel). A missing filter aborts the whole graph, so
  this is checked, never assumed.
- **Timeouts are split, and a stall is terminal.** 45 s for the first frame
  (an http seek costs a range request plus decoder warm-up: 20 s was measured
  too tight for `--video-start 300`), 20 s between frames afterwards. A stall
  is *not* escalated to the pipe — re-requesting the same CDN object through
  `yt-dlp -o -` measurably made it worse (403, then a partial file), so the
  bridge exits non-zero and `run-bridge.sh` starts over with freshly resolved
  URLs. Only a hard ffmpeg failure escalates.
- Child stderr is echoed at most 6 lines per spawn, then counted: a wedged
  decoder repeats one error per packet and produced 79k lines in five minutes.

## Why not through Chromatik

Chromatik has no video decoder. `list_available_patterns` on this install
returns exactly two image patterns — `heronarts.lx.pattern.image.ImagePattern`
and `SlideshowPattern` — and `ImagePattern` handles stills and **animated
GIFs** only. Routing video through Chromatik therefore means transcoding to
GIF first, which is strictly worse than the bridge path (256 colours per frame,
no seeking, a file per clip) — and there is no OPC *input*, so video cannot be
injected as a layer either. Use Chromatik when you want its patterns and
effects composited; use `--video` when you want the video.

What *does* work through Chromatik: bake a short loop and load it into
`ImagePattern` as a layer (see
[Putting artwork on the panel](chromatik.md#putting-artwork-on-the-panel-imagepattern)),
where its `scrollX/Y`, `scaleX/Y` and blend mode are ordinary modulatable
parameters.

## Video on flash (untethered) — the exception, not the default

Streaming is the flash-free path; this subsection exists only for playback with
no Mac attached at all. It writes to the device's flash, so it fights the
[flash-wear budget](server-mode.md#flash-wear--the-pattern-to-avoid) and the ~1.34 MB
capacity, and every re-bake is another erase cycle on a board that has already
had one [flash-corruption incident](../HANDOFF.md). Prefer `--video`.

```sh
uv run ledwall --video clip.mp4 --video-fit cover --video-punch \
    --gif clip.gif --gif-fps 20 --seconds 4 --gif-colors 64
curl -X PUT --data-binary @clip.gif -H 'Content-Type: image/gif' \
    http://192.0.2.159:8080/catalog/clip.gif
curl -X POST -d '{"name":"clip","catalog":"clip"}' http://192.0.2.159:8080/p/s3/gifs
```

Footage has no natural loop, so the tail crossfades into the opening frames
(`--gif-crossfade`, 0.5 s default). Budget first: a single loop is capped at
min(700 KB, reported free − 8 KB), the M4's carousel budget is whatever its own
`X-Flash-Free` report leaves once that cap is reserved, and the playlist uses 1.02 MB
of ~1.34 MB — a 4 s clip at 20 fps/64 colours came out at 40 KB, but real
footage dithers far worse than the synthetic patterns do.

[Server mode](server-mode.md#server-mode-k8s) has the same flash cost *and* cannot bake video
yet: the `led-visualsgen` image ships `ledwall.gen` but no ffmpeg or
yt-dlp binary, so `POST /pattern` has no video source. There is no flash-free
untethered path today — the board's WiFi route is capped at ~10 Hz by the
ESP32SPI constraint in [Why this exists](../README.md#why-this-exists), which is why the
bridge streams over USB.
