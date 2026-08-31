# matrix-stream

Drive the Adafruit Matrix Portal M4 (64×32 HUB75 matrix) from
[Chromatik](https://chromatik.co) — or anything that speaks OPC — over **USB
serial** instead of WiFi.

```
Chromatik ──OPC/TCP (localhost:7890)──▶ bridge.py ──USB CDC serial──▶ MatrixPortal M4
 (any OPC sender)                       (Mac, uv)    4 KB RGB565/frame   (CircuitPython 10.2.1)
```

## Why this exists

Two hard constraints killed the obvious "Chromatik → ArtNet → WiFi" path:

1. **The board can't take network video.** The M4 talks to its ESP32 WiFi
   co-processor over SPI via `adafruit_esp32spi`. Sustained UDP floods wedge
   the NINA firmware (documented upstream, e.g. ESP32SPI issue #135); past
   experiments in `../chromatik/` topped out at ~10 Hz polling before
   timeouts. Chromatik's 40+ fps multi-universe ArtNet crashed it instantly.
2. **Chromatik's free license caps network output at 1,000 pixels.** The
   matrix is 2,048. The fixture therefore defaults to **32×16 = 512 px** and
   the bridge upscales 2×. A Lite license ($99, 5,000 px) unlocks native
   64×32: set `columns=64`, `rows=32` in the fixture inspector — nothing else
   changes.

USB serial has none of these problems: flow-controlled, no ESP32 involvement,
and measured at **~50 fps sustained** for full 64×32 frames (target is 30).

## Architecture

One 64×32 panel, three independent feeds, one owner at a time. The numbers
here are measured on this hardware (2026-08-15 → 17); the deep dives live in
the linked sections.

```
1 · tethered    Chromatik/any OPC ─TCP :7890─▶ bridge.py ─USB CDC, 4 KB RGB565/frame─▶ framebuffer   30-50 fps
                ffmpeg/yt-dlp ─--video──────▶    (Mac)
2 · server      hermes/curl ─POST /pattern─▶ led-visualsgen ─held GET /stream: "NEW"─▶ code.py
                                                  (k8s)     ◀─one GET /current.gif──  ▼
                                                                               /server.gif ─gifio─▶ panel
3 · standalone  /gifs/*.gif on flash ─gifio─▶ panel                    (side buttons cycle the carousel)
```

The device (`code.py`) runs all three as one loop: live CDC bytes preempt
everything, the button carousel walks black → `/server.gif` → `/gifs/`, and
the server link runs between frames. Who may write the flash and which feed
owns the panel is decided only by what is plugged in — the arbitration table
in [Server mode](#server-mode-k8s) is the authority.

### Modality 2 is a control plane and a data plane

The server link is deliberately split:

- **Control**: `GET /stream`, a response held open for minutes. Body is one
  line per event — `PING` every 25 s, `NEW <etag>` the moment a bake
  publishes (then the server closes), `BYE` at a 10-minute cap. Server-side
  it costs one waiting thread on a `Condition` that `Store.publish` notifies;
  device-side it costs **one non-blocking ESP32SPI read probe per second**.
- **Data**: one conditional `GET /current.gif` (strong content-hash ETag),
  run only when `/stream` said `NEW`. It reuses the same validated path for
  transfer, GIF sanity checks, capacity checks, tmp-file install and
  rollback that the old poller used.

The split is what makes failure cheap: a reconnect sends `If-None-Match`, and
a stale client gets its `NEW` immediately — so a missed bake, a server
restart, or a version skew all degenerate to exactly one poll. Discovery
latency is one network round trip after publish, against ≤10 s under the
retired poll (and the flash-wear story is unchanged: no `NEW`, no request,
no write — see [Flash wear](#flash-wear--the-pattern-to-avoid)).

### The device is one thread; the frame budget is the design

CircuitPython on the SAMD51 has no preemption and every `adafruit_esp32spi`
call blocks — WiFi lives behind a SPI command protocol at roughly 30 ms per
round trip (a full conditional GET was ~15 of them = the measured 447-496 ms
freeze that motivated the push design). Everything therefore interleaves
*between* frames, and each thing that can touch the network has a known,
bounded cost:

| Work | Cost | When |
|---|---|---|
| decode + blit (`gifio.OnDiskGif`) | flat 15 ms | every frame |
| stream probe (`_available()`-gated read) | one SPI round trip, 1.4 ms measured | every 1 s |
| stream (re)connect + headers | 350-450 ms, printed | boot, after `NEW`/`BYE`, 10-min cap, failures |
| WiFi association (`connect_AP`) | 6.5-11 s | boot only, before the first frame |
| `NEW` → fetch + install | transfer time; panel shows black + progress bar | per new bake |
| failed connect | ≤ `HTTP_TIMEOUT_S` (3 s) | per retry, on the 10→20→40→60 s ladder |

Mechanically: `run_gif` returns `2` when a service tick is due and
`gif_mode` calls `stream_service` from its own stack frame — the
requests→esp32spi chain is ~11 Python frames deep and one extra caller
exhausts CircuitPython's fixed pystack (measured), which is also why the
release hook that closes the playing gif before an install is a module-level
function, not a closure.

### Failure containment, one rule per layer

- **Network faults never propagate**: `srv_connect`, `srv_fetch` and
  `stream_connect` catch `Exception` (the esp32spi stack raises non-OSErrors;
  one once killed `code.py` and froze the panel until a power cycle). Worst
  case is one skipped fetch.
- **A dead hold is detected, not trusted**: 60 s without a byte (the server
  pings every 25 s) closes and reconnects. The server's 10-minute cap bounds
  its own leaked-thread exposure the same way.
- **A black-holed server is rate-limited**: reconnects ride 10→20→40→60 s,
  because each attempt freezes the panel for the socket timeout; any success
  resets the ladder.
- **An untakeable bake is rate-limited the same way**: a `NEW` whose fetch
  does not end in an install (failed transfer, refused size, installs-refused
  diagnostics) backs off on the ladder instead of reconnecting — an instant
  reconnect just re-earns the same instant `NEW` (measured livelocking at
  ~1 Hz on 2026-08-17 before this rule existed). With each successful connect
  resetting the ladder, a persistently refused bake settles at one fetch per
  10 s — the retired poll's cadence, as the floor instead of the ceiling.
- **A bad transfer changes nothing**: download to `/server.gif.tmp`,
  validate, then rename; FAT has no atomic replace, so the unlink+rename
  window is kept to microseconds between frames. Truncated or non-GIF bodies
  are discarded and the previous loop keeps playing.
- **No credentials, no server, USB host present** → one `srv:` console line
  and the panel is a plain GIF player for the session. Show time is never
  spent retrying the unretryable.

### Load-bearing constraints (why it is shaped this way)

- ESP32SPI cannot take sustained inbound frames (NINA wedges under UDP
  floods; ~10 Hz polling ceiling — [Why this exists](#why-this-exists)), so
  live video is USB-tethered (modality 1) and untethered content is a baked
  GIF played from flash, announced over one mostly-idle TCP stream.
- Chromatik's free license caps network output at 1,000 px; the fixture is
  32×16 and `bridge.py` upscales 2× to the panel's 2,048.
- The flash is FAT with no wear leveling (~100k erases on hot sectors):
  content-hash etags make identical re-bakes free, and nothing rebakes on a
  timer by design.
- `bridge.py` is the single source of pattern truth: the server imports its
  generators (`POST /pattern` for `particles` is byte-identical to the
  shipped `gifs/0-particles.gif`), so there is exactly one copy of the
  exact-loop math.
- Reader and writer are decoupled everywhere frames flow: the bridge keeps
  only the newest frame (senders are never back-pressured, the board can
  never be flooded), and the device's framebuffer blit is a single C-level
  copy because the wire format *is* the `rgbmatrix` layout.

## Components

| Path | Runs on | Purpose |
|---|---|---|
| `device/boot.py` | MatrixPortal | Enables the `usb_cdc` **data** channel (2nd serial port) and documents who owns the flash. Runs only on hard reset. |
| `device/code.py` | MatrixPortal | Tri-mode: loops the `/gifs/` playlist from flash when idle (standalone, no Mac needed; side buttons switch pattern); on wall power holds `led-visualsgen`'s `GET /stream` open and installs a fresh bake the second the server announces it (see [Server mode](#server-mode-k8s)); switches to live RGB565 streaming whenever bridge bytes arrive, and back after 3s of silence. |
| `bridge/bridge.py` | Mac | OPC/TCP server → RGB565 conversion/upscale → serial writer, plus two other frame sources: built-in test animations and `--video` (ffmpeg-decoded file/stream/page URL, see [Playing video](#playing-video)). Self-contained `uv` script (pyserial, numpy, pillow); `--video` also needs ffmpeg, and yt-dlp for page URLs. |
| `server/server.py` | k8s (`visuals/led-visualsgen`) | HTTP GIF bakery: imports `bridge.py`'s generators, bakes a 64×32 loop on `POST /pattern`, serves `GET /current.gif` with a strong ETag and pushes `NEW` over a held `GET /stream` the moment a bake lands. See [Server (led-visualsgen)](#server-led-visualsgen). |
| `server/Dockerfile` | — | `linux/amd64` image for the above. Built from *this* directory, not from `server/` — it copies `bridge/bridge.py` in as well. |
| `run-bridge.sh` | Mac | Launcher: pre-flight checks + auto-restart on device unplug. |
| `sync-gifs.sh` | Mac | Copies `gifs/*.gif` to the device's `/gifs/` playlist, with a flash-space check. |
| `fixtures/MatrixPortal.lxf` | Chromatik | Parameterized grid fixture (installed to `~/Chromatik/Fixtures/`). |
| `chromatik/MatrixPortal.lxp` | Chromatik | Ready-to-open project: fixture added, output pre-enabled (copy in `~/Chromatik/Projects/`). |
| `gifs/` | — | The 5-entry device playlist (`0-particles`, then `1-`…`4-lastcall-*`), built by `bridge.py --gif`; `./sync-gifs.sh` puts them on the device. |
| `sync-chromatik.sh` | Mac | Symlinks the repo's Chromatik assets (`scripts/`, `images/banana.png`) into `~/Chromatik/`, and pulls/pushes the project file. Touches only what this project created. |
| `scripts/` | Chromatik | JavaScript patterns for `ScriptPattern`, linked in as `~/Chromatik/Scripts/matrix-stream`. `warm-particles.js` is the live-show twin of the GIF playlist's particle look. |
| `images/` | Chromatik | Art authored at the model's native 32×16 (`banana.png`), linked in as `~/Chromatik/Images/banana.png`. |

## Quick start

1. Plug in the display (mounts as CIRCUITPY; `code.py`/`boot.py` already deployed).
2. ```sh
   ./run-bridge.sh
   ```
3. In Chromatik: **File → Open Project → `MatrixPortal.lxp`**, play any pattern.

No Chromatik? Standalone test:

```sh
./run-bridge.sh --test particles --fps 30   # also: fire, plasma, sweep
./run-bridge.sh --test text --text "LAST CALL" --bg fire
# text mode: caption blurs in -> holds -> blurs out over a moving background
# (--bg plasma|sweep|fire|particles); auto-sized static if it fits, marquee if wider.
```

Video (local file, direct stream URL, or a page URL through yt-dlp):

```sh
./run-bridge.sh --video ~/Movies/clip.mp4 --video-fit cover --video-punch
./run-bridge.sh --video 'https://www.youtube.com/watch?v=aqz-KE-bpKQ' \
                --video-start 120 --video-loop
```

Useful flags (pass through the launcher): `--port /dev/cu.usbmodemXXX` if
auto-detection picks wrong, `--opc-port`/`--listen` to move the OPC server.

## Playing video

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

### Power: video is 4× brighter than anything else here

The MatrixPortal drives the panel straight from USB VBUS, and panel current
tracks the frame's **mean subpixel level** (`duty` in the stats line), because
the drive is duty-cycled per bit plane. Measured over this repo's own content:

| Content | mean duty | relative draw |
|---|---|---|
| `gifs/0-particles.gif` | 0.058 | 0.26× |
| `gifs/3-lastcall-plasma.gif`, `4-…-fire.gif` | 0.219 | 1.0× |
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
[Troubleshooting](#troubleshooting)). Treat duty as a known stressor with a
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
[Power](#power-read-this-before-unplugging)). Anything sustained above ~0.25 is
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
inside `matrix-stream/` (its own `.tool-versions`). Nothing is assumed — the
filter chain, the AV1 preference and the resolver are all probed — but read
those two lines before debugging anything else.

### Online video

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
  `matrix-stream/`, from two different `.tool-versions` files, while a
  Homebrew 2026.07.04 sat unused behind the shim. `run-bridge.sh` cds into
  `matrix-stream/` first, so it gets the pinned one — and the console prints the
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

### Why not through Chromatik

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
[Putting artwork on the panel](#putting-artwork-on-the-panel-imagepattern)),
where its `scrollX/Y`, `scaleX/Y` and blend mode are ordinary modulatable
parameters.

### Video on flash (untethered) — the exception, not the default

Streaming is the flash-free path; this subsection exists only for playback with
no Mac attached at all. It writes to the device's flash, so it fights the
[flash-wear budget](#flash-wear--the-pattern-to-avoid) and the ~1.34 MB
capacity, and every re-bake is another erase cycle on a board that has already
had one [flash-corruption incident](HANDOFF.md). Prefer `--video`.

```sh
uv run bridge/bridge.py --video clip.mp4 --video-fit cover --video-punch \
    --gif gifs/5-clip.gif --gif-fps 20 --seconds 4 --gif-colors 64
./sync-gifs.sh
```

Footage has no natural loop, so the tail crossfades into the opening frames
(`--gif-crossfade`, 0.5 s default). Budget first: the device's cap is
min(700 KB, reported free − 8 KB) and the current playlist already uses 1.02 MB
of ~1.34 MB — a 4 s clip at 20 fps/64 colours came out at 40 KB, but real
footage dithers far worse than the synthetic patterns do.

[Server mode](#server-mode-k8s) has the same flash cost *and* cannot bake video
yet: the `led-visualsgen` image ships `bridge.py`'s generators but no ffmpeg or
yt-dlp binary, so `POST /pattern` has no video source. There is no flash-free
untethered path today — the board's WiFi route is capped at ~10 Hz by the
ESP32SPI constraint in [Why this exists](#why-this-exists), which is why the
bridge streams over USB.

## Untethered mode (GIF on flash)

The board has 2 MB of flash (~1.34 MB usable for GIFs alongside the
weather-display leftovers). Every test pattern exports as a seamless loop; the
playlist in `gifs/` is what lives on the device (1.02 MB of the budget). The
numeric filename prefixes fix the button order:

| Button order | File | Pattern | Loop | Size |
|---|---|---|---|---|
| 0 | `gifs/0-particles.gif` | `particles` (no caption) | 6 s exact | 168 KB |
| 1 | `gifs/1-lastcall-particles.gif` | `text --bg particles` | 6 s exact | 168 KB |
| 2 | `gifs/2-lastcall-sweep.gif` | `text --bg sweep` | 6 s exact (three 2 s bar sweeps per text cycle) | 106 KB |
| 3 | `gifs/3-lastcall-plasma.gif` | `text --bg plasma` | 12 s exact (2 text cycles per plasma period) | 392 KB |
| 4 | `gifs/4-lastcall-fire.gif` | `text --bg fire` | 6 s, 0.5 s crossfade wrap | 208 KB |

`particles` is a drifting swarm on black, in the spirit of the Sparkles channel
in `chromatik/MatrixPortal.lxp`: warm sparks travel in straight lines with a
perpendicular wobble and a brightness pulse, each glow stretched along its own
direction of travel so the motion reads on the panel. Positions wrap on the
panel torus (a spark leaving the right edge glows back in on the left), and
every motion completes a whole number of cycles per 6 s loop, so the wrap is
bit-exact with no crossfade and no trail buffer.

### Switching patterns with the side buttons

```sh
./sync-gifs.sh          # copy the whole playlist to the device's /gifs/
```

Then, with no Mac attached (or attached but not streaming), **UP** = next and
**DOWN** = previous through a wrapping carousel:

| Position | Shows |
|---|---|
| black | panel off — but buttons, streaming and server polls all stay live |
| server | the cached `/server.gif` (present whenever one has been fetched) |
| gifs | every `/gifs/*.gif`, alphabetical — the `0-`/`1-` prefixes pin the order |

- The device polls the buttons once per GIF frame, so a press lands within
  ~40 ms; in the black slot, within ~50 ms.
- **A fresh bake always jumps the carousel to the server slot** — sending
  content from hermes/the web app overrides whatever was selected, including
  black. Manual selections stick until the next new bake.
- The position is stored in `microcontroller.nvm[2]`, so it survives
  unplugging — black included: a board you turned "off" comes back off.
  (`nvm[0]` belongs to the weather display, `nvm[1]` to the retired
  pre-carousel firmware.)
- Buttons do nothing while the bridge is streaming — the host owns the picture
  then. The remembered position returns 3 s after the stream stops.
- `./sync-gifs.sh gifs/0-particles.gif gifs/2-lastcall-sweep.gif` syncs a
  subset. The script refuses to copy more than fits and replaces the previous
  playlist wholesale.
- Single-GIF layout still works: with no `/gifs/` directory the carousel is
  black → server → `/play.gif`.

Re-export or roll your own (no device needed):

```sh
uv run bridge/bridge.py --test particles --gif gifs/0-particles.gif --gif-colors 32
uv run bridge/bridge.py --test text --text "LAST CALL" --bg particles \
    --gif gifs/1-lastcall-particles.gif --gif-colors 32
uv run bridge/bridge.py --test text --text "LAST CALL" --bg sweep \
    --gif gifs/2-lastcall-sweep.gif
uv run bridge/bridge.py --test text --text "LAST CALL" --bg plasma \
    --gif gifs/3-lastcall-plasma.gif --gif-colors 32
uv run bridge/bridge.py --test text --text "LAST CALL" --bg fire \
    --gif gifs/4-lastcall-fire.gif --gif-colors 32
```

`code.py` auto-reloads and loops the GIF from flash — after that the board
runs standalone on any USB power source, no Mac required. When the bridge
starts streaming, the device switches to live mode automatically and falls
back to the GIF 3 seconds after the stream stops.

How looping works:

- **Exact loops.** `sweep` (bar at 32 px/s crosses 64 px in 2 s), `plasma`
  (wave rates are integer harmonics of 2π/12 s), `particles` (every drift,
  wobble and pulse completes whole cycles in 6 s), and static `text` (6 s cycle,
  lcm'd with the background period) repeat frame-for-frame, so the wrap is
  invisible by construction.
- **Crossfade wrap.** `fire` is stochastic and a marquee's scroll period is
  arbitrary, so the export renders `--seconds` (default 6) plus pre-roll frames
  and dissolves the tail into them over `--gif-crossfade` seconds (default
  0.5, `0` disables). Measured wrap discontinuity for `fire.gif` is *below* the
  average frame-to-frame delta, i.e. the seam is hidden in the turbulence.
- **Timing.** `--gif-fps 25` by default; GIF delays are centisecond-quantized,
  so use 10/20/25/50. On-device decode matches the export rate for every
  playlist entry (`gif: 25.1 fps`), including 300-frame full-screen plasma —
  the M4 keeps up.
- **Size.** `--gif-colors N` sets the per-frame palette; it is the main lever
  for fitting the playlist, which is why the current five entries are exported
  at 32 (the caption stays pure white either way). 12 s of plasma-with-caption
  is 542 KB at 64 colors, 392 KB at 32. The panel runs `bit_depth=4`
  (16 levels/channel), which by itself costs 7.4/255 mean error, so 64 colors
  (+1.9) is free and 32 (+4.0) is still below the hardware's own quantization.
- **Out of space?** `/lib` and `/fonts` on the device (855 KB) belong to the
  old weather display, not to matrix-stream — deleting them doubles the GIF
  budget, and `../backups/CIRCUITPY-20260815/` restores them.

### Power (read this before unplugging)

The board has **no battery**: unplugging = off, screen dark. The GIF lives
on flash and resumes automatically ~2 s after power returns — from *any*
USB-C power source, Mac not required.

Power budget matters: the MatrixPortal drives the panel straight from USB
VBUS, and a 64×32 panel can draw well over 1.5 A on bright frames. Use a
**5 V / 2 A+ wall adapter** and a real cable. Weak sources brown the board
out during panel inrush, which drops CircuitPython into safe mode
(user code stops, panel stays dark, onboard NeoPixel blinks **yellow**).
Some power banks also sleep on "low" loads. The Mac's USB-C port is a
known-good supply.


## Driving Chromatik from an agent (chromatik-mcp)

[chromatik-mcp](https://oveddan.github.io/chromatik-mcp/) runs an MCP server
*inside* Chromatik, so an agent can compose into the same show you are looking
at — and, via `get_frame`, actually see the composited output instead of
guessing. That closes the loop for this project: build a look in Chromatik,
look at the frame, then bake it to a GIF with `--gif` for the flash playlist.

Installed state on this machine (2026-08-16):

| Piece | Where |
|---|---|
| Package | `~/Chromatik/Packages/chromatik-mcp.jar` |
| Plugin enable flags | `~/Chromatik/.lxpreferences` → `registry.plugins[].enabled = true` |
| Pinned port | `~/.chromatik-mcp/config.json` → `{"port": 3232, "host": "127.0.0.1"}` |
| Discovery file | `~/.chromatik-mcp/status.json` (pid, port, url, connected) |
| Client entry | `~/.claude.json` → `mcpServers.chromatik` = `http://127.0.0.1:3232/mcp` |
| Agent plugin | `~/src/chromatik-mcp` cloned; local marketplace manifest at `~/src/chromatik-mcp/.claude-plugin/marketplace.json` (see below) |
| Project profile | `~/.chromatik-mcp/profiles/matrixportal.md` — full survey of `MatrixPortal.lxp` |
| Repo-owned assets in Chromatik | `Scripts/matrix-stream` → `scripts/`, `Images/banana.png` → `images/banana.png`, both symlinks made by `./sync-chromatik.sh link` |

Four things cost real debugging time here; they are worth knowing:

- **The jar needs Chromatik 1.2.2.** It is Java 25 bytecode (class file major
  69). Chromatik 1.2.1 bundles Java 21 (max 65) and fails every class load with
  `UnsupportedClassVersionError`, hundreds of lines of it, while still logging
  the package as "loaded". Each app version carries its own JRE, so the fix is
  upgrading Chromatik, not installing a JDK.
- **The plugin ships disabled.** With it disabled, nothing starts and no
  `status.json` appears — indistinguishable at a glance from the failure above.
  Enable it in **Preferences → Plugins → Chromatik-MCP**, or set both
  `registry.plugins[].enabled` flags in `.lxpreferences` **with Chromatik
  closed** (it rewrites that file on exit and would clobber the edit).
- **Pin the port.** The server binds an ephemeral port by default, so any static
  client config goes stale on every Chromatik restart; the agent plugin's
  bundled connection also assumes 3232 because a plugin manifest cannot run
  `jq`. With the port pinned, no client config needs touching again.
- **`status.json` can be stale.** A clean exit rewrites it with
  `connected: false`, but the file still names a dead port — check `pid`
  liveness before trusting it.

Quick health check:

```sh
jq -c '{pid, port, connected}' ~/.chromatik-mcp/status.json
curl -s -X POST "$(jq -r .url ~/.chromatik-mcp/status.json)" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
```

Responses come back as SSE (`event: message` / `data: {…}`), and `initialize`
returns an `Mcp-Session-Id` header that every later call must echo. The server
is **unauthenticated**, loopback-only by default — do not change `host`.

The tool surface is 102 tools: compose (`add_channel`, `add_pattern`,
`add_effect`), animate (`add_modulator`, `wire_modulator`), tune
(`get/set_parameter`, `list_parameters`, `get_component_doc`), map
(`list_fixtures`, `set_fixture_params`, `reload_fixtures`), perform (snapshots,
clips, MIDI mappings), inspect (`get_frame`, `get_project_info`,
`list_channels`), and `save_project`. Full reference:
[docs/tools.md](https://github.com/oveddan/chromatik-mcp/blob/main/docs/tools.md).

MCP tools and the agent plugin's skills only mount when the *client* starts, so
a running agent session will not see them until it restarts.

### Skills do not mount from `~/.claude/skills/`

The upstream README's install (`ln -s …/agent-plugin ~/.claude/skills/chromatik`)
is Claude Code's `<name>@skills-dir` convention, and it mounted nothing here:
this harness discovers skills under `~/.claude/plugins/marketplaces/<mp>/skills/`
and `~/.claude/plugins/cache/<mp>/`. `/plugin marketplace add` could not fix it
either, because the repo ships no marketplace manifest — only
`agent-plugin/.claude-plugin/plugin.json`. One was added locally (untracked in
that clone), so registration is now:

```sh
# in the client, after a restart
/plugin marketplace add ~/src/chromatik-mcp
/plugin install chromatik@chromatik-local
```

Until that is verified, the fallback costs nothing: read the two skills straight
off disk — `~/src/chromatik-mcp/agent-plugin/skills/driving-chromatik/SKILL.md`
(house rules: canonical paths, error codes, undo semantics, the mutate → look →
adjust loop) and `…/skills/project-profile/SKILL.md` (the profile format).

### Restarts invalidate everything you are holding

Chromatik restarts often here, and each one moves the ground:

- **PIDs and sessions die.** In-flight tool calls fail with a timeout, then
  socket errors. Recovery is: re-read `status.json`, retry — the harness
  re-initializes the session — and re-list before reusing any canonical path.
- **Nothing reaches disk without `save_project`.** Every mutation is
  in-memory only. A restart discards the whole session's work.
- **`output.enabled` can come back off** after a restart, upstream of what
  `get_frame` shows: the frame can look right while the panel stays dark.
- **Paths are positional.** `/lx/mixer/channel/N` and `…/pattern/N` shift after
  any add/remove/move.

### Putting artwork on the panel (`ImagePattern`)

`heronarts.lx.pattern.image.ImagePattern` is registered, so arbitrary art —
stills *and* animated GIFs — can go on the panel over MCP without writing a
pattern class. Three things are not guessable:

- **The file lives on a child component**, not the pattern:
  `…/pattern/1/image/fileName`. `list_parameters` on the pattern path only
  reveals it as a `children` entry.
- **A relative `fileName` resolves against `~/Chromatik/`**, not the project
  directory: `"banana.png"` means `~/Chromatik/banana.png`, so the repo's art
  is `"Images/banana.png"` via the symlink `sync-chromatik.sh` creates.
  Absolute paths are also accepted — the Banana channel's other patterns point
  straight at `~/Pictures/*.jpeg`, which is why nothing in `~/Chromatik/Images`
  may be assumed to be the only image source.
- **A failed load is silent over MCP.** `set_parameter` echoes back the value it
  stored with no error, while the actual `java.io.IOException: Image file not
  found` goes only to `~/Chromatik/logs/Chromatik-<timestamp>.log`. `get_frame`
  returning all-black is the first MCP-visible symptom — check the log, not the
  echo.

Also on that child: `imageMode` (Clamp/Clip/Tile/Mirror), `translateX/Y/Z`,
`yaw/pitch/roll`, `scaleX/Y`, `stretchAspect`, `scrollX/Y` — all ordinary
modulatable parameters — plus `gifAnimating`, `gifLooping` and `gifCycleTimeMs`.
The flash playlist's GIFs can therefore run *inside* Chromatik as a layer,
compositing with the noise patterns, instead of only standalone on the device.

Worked example — `images/banana.png`, authored at the model's native 32×16 so
no resampling happens (`litFraction` came back 0.2246 ≈ 115 of 512 points, the
art's own 123 lit pixels):

```sh
cp matrix-stream/images/banana.png ~/Chromatik/Images/
```

```jsonc
// add_channel      {"class":"heronarts.lx.pattern.image.ImagePattern"}  -> /lx/mixer/channel/7
// set_parameter    {"path":"/lx/mixer/channel/7/pattern/1/image/fileName","value":"Images/banana.png"}
// apply_operations: faders 1-6 -> 0, channel 7 blendMode "Normal", fader 1.0
// get_frame        {"include_image":true}   <- always look before declaring victory
```

`add_channel` ignores a `label` argument; set `/lx/mixer/channel/N/label`
afterwards. Soloing that way is destructive to the mixer's live state — the
project's own fader positions are **ch1 0.5, ch2 0.0, ch3–ch6 1.0**, and undo
will not restore them in one step because a batch is one history entry per
operation.

### Writing patterns in JavaScript (`ScriptPattern`)

`heronarts.lx.script.ScriptPattern` runs a JS file as a pattern — arbitrary
per-pixel code with no Java, no build and no restart. `scripts/` here is
symlinked into Chromatik's script directory, so an edit in this repo is one
`reload` trigger away from the panel:

```sh
ln -sfn "$PWD/scripts" ~/Chromatik/Scripts/matrix-stream
```

```jsonc
// add_channel   {"class":"heronarts.lx.script.ScriptPattern"}
// set_parameter {"path":"…/pattern/1/scriptName","value":"matrix-stream/warm-particles.js"}
// fire_trigger  {"path":"…/pattern/1/reload"}          <- hot reload after every edit
// get_frame     {"bus":"cue","grid":8,"litThreshold":60}
```

`scripts/warm-particles.js` is the worked example: the JS port of `bridge.py`'s
`_make_particles`, so the live show and the flash playlist share one look.

What the environment actually provides (probed, because the shipped examples in
`~/Chromatik/Scripts/Examples/` only show the happy path):

- **Every `knob()`/`toggle()` becomes a real LX parameter** at
  `…/pattern/1/<name>`, so a script's controls are modulatable, MIDI-mappable
  and settable over MCP like any other parameter. This is the whole point.
- **The engine is Nashorn — ES5.1 only.** No `let`/`const`, no arrow functions,
  no `Math.imul` (that one cost a debugging round; a bitwise xorshift PRNG
  replaced it). A parse or runtime error renders the pattern **black**.
- **Errors go to `~/Chromatik/logs/`, and only there.** `print()` is callable
  but its output never reached the log file, so debugging by log statement does
  not work. Encoding answers as pixels and reading them with `get_frame` does.
- **`renderPoint(point, deltaMs)` is the only hook** — no per-frame callback and
  no `model`/`lx` global. `point.index` and a positive per-frame `deltaMs` do
  exist, so per-frame work is hoisted into an `if (point.index <= lastIndex)`
  branch that fires once per frame instead of 512 times.
- **`bus: "cue"`** on `get_frame` reads the cue buffer, so a new pattern can be
  tuned on a cued, fader-at-zero channel without disturbing the main mix.
- Useful globals seen in the examples: `hsb()`, `gray()`, `lerp()`, `clamp()`,
  `LXUtils.dist()`, `LXColor.multiply()`, and `point.xn/yn` normalised coords.

### What the profile already answers

`~/.chromatik-mcp/profiles/matrixportal.md` is a full six-concern survey of
`MatrixPortal.lxp` (mixer, colour, effects, per-instance modulation tables,
global modulation, external control) — read it before re-deriving anything.
The short version: six single-pattern channels composited by blend mode (two of
them *subtractive*), no groups, no views, no playlist cycling; all modulation is
free-running Perlin `NoiseModulator` at full depth onto swarm/plane positions,
with tempo sync unused everywhere and MIDI/OSC wired off; colour is Static on
both palette-capable instances, and the one-colour palette has no subscribers.
The composite renders a dark-red field (`#9c2121` over ~85% of the panel) —
which is the look the GIF playlist was built to get *away* from.

## Wire protocol (bridge → device)

```
A5 5A C3 3C <len_lo> <len_hi> <~len_lo> <~len_hi> <payload>
```

The 8-byte header is self-validating (4-byte magic + length + length
complement), so payload bytes that happen to contain the magic can never be
mistaken for a frame boundary. Payload: `4096` bytes = 64×32 pixels, RGB565
**little-endian**, row-major, top-left first — exactly the native
`rgbmatrix.RGBMatrix` framebuffer layout, so the device does a single C-level
copy per frame. After any stream interruption the device rescans for a valid
header at C speed (`bytes.find`), costing at most one frame; the bridge also
sends an 8 KB zero preamble on connect so a device stuck mid-frame always
realigns. Frames with valid headers but unsupported lengths are skipped.

OPC input accepted by the bridge (`SET_PIXEL_COLORS`, command 0, any channel):

| Pixels | Interpreted as | Action |
|---|---|---|
| 2048 | 64×32 | native |
| 512 | 32×16 | 2× upscale (free-license default) |
| 128 | 16×8 | 4× upscale |

Other sizes are dropped and reported in the bridge stats line.

## Performance (measured 2026-08-15)

- Device blit + refresh sustains **50 fps** (USB CDC ~205 KB/s) with zero drops.
- At the 30 fps fixture cap: bridge in=out ≈ 27–30 fps, device matches, 0 drops.
- Chromatik itself is usually the ceiling, not the link: with the six-channel
  project it delivered ~23 fps (bridge `in` == `out`, device `rx 23 fps`) against
  the fixture's 30 fps setting. If you want more, raise the fixture's `fps`
  parameter and watch Chromatik's CPU load — the link measured 50 fps.
- Reader/writer decoupling: if a sender outruns the device, the bridge drops
  to the latest frame (realtime semantics) — senders are never back-pressured,
  the board can never be flooded.

## Server mode (k8s)

The third way to get pixels on the panel: `led-visualsgen` (namespace
`visuals`, homelab gitops) bakes a 64×32 GIF loop in the cluster and the
board fetches it over WiFi — no Mac, no bridge, no cable except power.

Verified end-to-end on hardware 2026-08-16: `POST /pattern {"test":"text",
"text":"K8S OK","bg":"fire"}` against the cluster, board moved to wall power,
panel picked the loop up on its first poll and played it. The USB-attached
arbitration (`gif: server poll due` → `srv: flash is host-owned (USB
attached); polling off`) was captured verbatim on the serial console the same
day. On 2026-08-17 the poll was replaced by a held `GET /stream` (the console
lines are now `srv: stream open` / `srv: flash is host-owned (USB attached);
server off`); the ownership rules below are unchanged. The push path was
verified on wall power 2026-08-18 from the server's own logs alone: two
quiet holds reconnecting at exactly the 600 s cap, then four pushed bakes
(hermes, unprompted) each answered by a `NEW` in the same millisecond and a
re-connect **3-8 s** later — fetch + install + rejoin, scaling with bake
size (~25 KB/s over ESP32SPI), where the not-taken ladder would have been a
flat ≥10 s. Fresh `X-Flash-Free` telemetry rode every connect.

Who owns the panel, and the flash, depends only on what is plugged in:

| Situation | Flash owner | What plays | Server link |
|---|---|---|---|
| Mac attached (USB data) | the host — `sync-gifs.sh`, `cp code.py` work | live stream when the bridge runs, otherwise `/gifs/` playlist | **off** for the whole session (one `srv:` line says so) |
| Wall power (no host) | CircuitPython (`/` remounted writable on the first service) | the selected carousel slot (a fresh bake pulls it to the server gif) | `GET /stream` held open; between frames the panel spends one SPI round trip checking it (every 1 s), and a `NEW` line triggers one conditional GET + install. Association and the first connect happen at boot, before any frame is shown (see the warm-up note in [Troubleshooting](#troubleshooting)) |
| Wall power, server unreachable | CircuitPython | whatever the carousel has selected — the cached `/server.gif` stays playable | reconnects on a failure ladder, 10 → 20 → 40 → 60 s (each attempt freezes the panel for the socket timeout, so a black-holed server must not be hammered); any successful connect resets it, and a stale cache gets its `NEW` immediately on connect |

Configuration — one new key in `settings.toml` on the device, next to the
existing `CIRCUITPY_WIFI_SSID` / `CIRCUITPY_WIFI_PASSWORD` (which server mode
reuses; without an SSID it logs one line and stays off):

```toml
MATRIX_LED_SERVER = "http://192.0.2.159:8080"   # pinned LoadBalancer IP of led-visualsgen
```

Since CircuitPython 10.x the whole client stack — `adafruit_esp32spi/`,
`adafruit_requests` and `adafruit_connection_manager` — ships **frozen in the
firmware**, so `/lib` is empty (cut over 2026-08-25, probe re-run below). On
9.2.8, `/lib` had to carry all three from the 9.x bundle in `../bundles/`.
Pinning a different esp32spi on 10.x cannot go through `/lib` — `.frozen`
precedes it in `sys.path` — copy the package to the CIRCUITPY root instead,
which sits at index 1, ahead of `.frozen`.

How the link works: the board holds `GET {MATRIX_LED_SERVER}/stream` open with
`If-None-Match` from `/server.etag`. The server answers `PING` every 25 s
(liveness), `NEW <etag>` the instant a bake publishes (immediately on connect
if the cached etag is already stale), and `BYE` at its 10-minute cap, after
which the board reconnects (~350-450 ms, the only blocking step). A `NEW`
triggers one conditional `GET /current.gif`: the `200` is streamed to
`/server.gif.tmp` 1 KB at a time (never buffered whole — the board has 192 KB
of RAM), checked for a `GIF87a`/`GIF89a` magic and for `Content-Length`
agreement, capped at 700 KB, then renamed over `/server.gif` and the new etag
persisted. Anything that does not add up deletes the temp file and leaves the
previous loop playing.

Artifacts the device writes, all outside `/gifs/` so `sync-gifs.sh` and the
buttons keep their existing meaning:

| Path | Contents |
|---|---|
| `/server.gif` | the current bake; played in preference to the playlist |
| `/server.etag` | the etag it was fetched with, so a reboot does not refetch |
| `/server.gif.tmp` | download in flight; never left behind on success |

Arbitration, in priority order: **stream beats everything** (a service tick is
skipped outright if `usb_cdc.data` has bytes waiting, and the server link
never even starts while a USB host is attached); the **buttons** move a
carousel of black → server gif → playlist, and a **new etag always pulls the
selection back to the server slot** — the "your command shows up on the wall"
guarantee survives manual cycling.

One consequence worth knowing before you stare at the panel: a fresh download
shows a **black panel with a white bottom-row progress bar** for as long as the
transfer takes — a few seconds for a large loop over ESP32-SPI. That is
deliberate: black+bar
reads as "loading" where a frozen frame read as "hung", and a visible transfer
is one nobody unplugs mid-write (see the incident in `HANDOFF.md`). The bar
only ever appears once a `200` body has started — `304`s and connection
failures never touch the display — and if a transfer dies, the previous loop
(or the splash, if the flash holds nothing playable) takes the panel back.
Console lines are all prefixed `srv:`.

### Flash wear — the pattern to avoid

The held stream is free: while nothing changes, no requests happen at all, and
a reconnect revalidates with `If-None-Match` — a `304` with no body and **no
flash write**. What consumes the hardware
is a **changed etag**: each new bake is a full-file write to `/server.gif`
(~25–100 erase cycles across data clusters) plus a few cycles on the FAT and
directory sectors — which are rewritten on *every* change and have **no wear
leveling** under CircuitPython's FAT filesystem, against ~100k rated erases.

| Change rate | Hot-sector outlook |
|---|---|
| A few bakes a day (a human on buzz/telegram) | years to decades — ignore |
| Dozens a day | still years |
| **Automated rebake of *changing* content on a timer** (clock face, ticker, cron) | **months — never build this** |

Two design facts keep normal use safe: the server's etag is a content hash,
so re-baking an identical deterministic pattern produces the same etag and
writes nothing; and failed or truncated downloads are discarded at the tmp
file without touching the current loop. If live-ish data on the panel is ever
wanted, that is a streaming-mode or long-refresh design conversation — not a
fast rebake cron. (The hermes-side `led-display` skill carries the same
prohibition.)

`boot.py` deliberately does *not* do the read-write remount: CircuitPython
starts its USB stack after `boot.py` runs, so `supervisor.runtime.usb_connected`
is `False` there on every boot and remounting would take CIRCUITPY away from
the Mac permanently. `code.py` does it on the first stream service instead,
when enumeration has settled (`flash_writable()`).

## Server (led-visualsgen)

`server/server.py` is the cluster half of [server mode](#server-mode-k8s): a
stdlib HTTP service that bakes a 64×32 GIF loop on demand and hands it to the
board. It **imports** the bridge rather than reimplementing it — `sys.path`
insert of `../bridge`, then `bridge.export_gif` — so there is exactly one
copy of the generators and their exact-loop math. `POST /pattern` for
`particles` returns a file byte-identical to `gifs/0-particles.gif`
(`34cc8283…`, 172 372 bytes), which is the cheapest possible proof of that.

It runs anywhere Python does, cluster or laptop:

```sh
cd server
uv run server.py --port 8080 --data-dir ./data
# inline deps: numpy, pillow, pyserial. pyserial is dead weight the server
# never uses — bridge.py imports it at module scope for the USB path.
```

### API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/pattern` | Bake `{test,text,bg,seconds,fps,colors}` and replace the current loop. |
| `PUT` | `/current.gif` | Upload a ready-made GIF instead of baking one. |
| `GET` | `/stream` | The push channel. Held open; body is one line per event: `PING` every 25 s, `NEW <etag>` when the published loop changes (then close — fetch `/current.gif` and reconnect), `BYE` at the 10-minute cap. `If-None-Match` makes an already-stale client get its `NEW` immediately, so a reconnect after a missed bake degenerates to one poll. `curl -sN $S/stream` watches it live. |
| `GET` | `/current.gif` | The data plane: what the board fetches when `/stream` says `NEW`. Strong `ETag`, `304` on `If-None-Match`, `404` before the first bake. |
| `GET` | `/status` | `{etag, bytes, updated_at, source, device}` — `source` is `pattern`, `upload`, or `unknown` after a restart with no sidecar; `device` is `{flash_free, last_seen}` from the board's `X-Flash-Free` header (sent on stream connects and fetches), or `null` if it has never checked in. |
| `GET` | `/healthz` | `ok`. Constant-time, never touches the disk or the bake lock, so it is safe as a liveness probe during a bake. |

```sh
S=http://192.0.2.159:8080     # in-cluster: http://led-visualsgen.visuals.svc.cluster.local:8080

curl -X POST $S/pattern -d '{"test":"particles"}'
# {"etag": "\"34cc82833d5691fb67e3b91951b42143\"", "bytes": 172372, "seconds": 6.0, "source": "pattern"}

curl -X POST $S/pattern -d '{"test":"text","text":"LAST CALL","bg":"fire","seconds":4,"fps":20}'
# {"etag": "\"ba291082ec394711eec528cffb8c8504\"", "bytes": 108233, "seconds": 4.0, "source": "pattern"}

curl -sD- -o loop.gif $S/current.gif | grep -i etag     # ETag: "ba291082ec394711eec528cffb8c8504"
curl -o /dev/null -w '%{http_code}\n' \
     -H 'If-None-Match: "ba291082ec394711eec528cffb8c8504"' $S/current.gif   # 304

curl -X PUT $S/current.gif --data-binary @loop.gif      # …"source": "upload"
curl $S/status
```

The `etag` in those JSON bodies **includes** its double quotes (it is a strong
ETag); hand it back to `If-None-Match` verbatim.

### Limits, defaults, failure modes

- **Size cap = min(700 KB, the board's reported capacity − 8 KB)**, enforced
  on both write paths. The board reports **installable capacity** with every
  stream connect and fetch (`X-Flash-Free` = free flash *plus* the current `/server.gif` — the
  old loop is deleted before downloading when a replacement would not fit
  beside it, so its own size never blocks its successor). The report survives
  server restarts via `device.json`. An upload over the cap is `413` at the
  header stage; a *bake* over it is also `413` with the previous loop left
  untouched — the message names which bound won and when the board last
  reported. Before any report exists, the static 700 KB stands alone; the
  board also refuses oversize transfers locally as a backstop.
- Defaults: `fps` 25, `colors` 32, `bg` plasma, and `seconds` unset meaning
  **one exact loop** (6 s particles/text, 12 s plasma, 2 s sweep; 6 s with a
  crossfade wrap for the aperiodic fire and marquee cases). Same knobs, same
  numbers as `bridge.py --gif`; the shipped playlist was baked at `colors 32`.
- `422` for anything the board could not play: bad magic, a truncated file, or
  a logical screen that is not 64×32. `400` for bad parameters, including
  `{"test":"text"}` with no text — it will not silently caption `LAST CALL`.
- `$DATA_DIR` (`/data` in the cluster) holds `current.gif` plus a
  `current.json` sidecar. Every write is tmp-file + `os.replace`, so a poller
  mid-download can never see half a GIF, and the etag survives a pod restart —
  a board that reboots with a stored etag still gets its `304`.
- One bake at a time (a lock), ~2 s for a 150-frame loop on an M2. Reads never
  take that lock, and held `/stream`s wait on a Condition the publish path
  notifies, so the board is never stuck behind hermes.

### Build and push

The image is `linux/amd64` — the cluster node (node1) is amd64, so an
Apple Silicon Mac cross-builds it under qemu (podman handles this
transparently; an arm64 build CrashLoops on `exec format error` — 0.1.0 did).
Build from **this** directory,
not from `server/`: the image needs `bridge/bridge.py` too.

```sh
cd matrix-stream
docker build --platform linux/amd64 -f server/Dockerfile \
  -t registry.example.home/led-visualsgen:0.1.1 .
docker push registry.example.home/led-visualsgen:0.1.1
```

`registry.example.home` resolves to the LAN ingress LoadBalancer
(192.0.2.154) and serves HTTPS with the `*.homelab.com` cert, so the
hostname never matches and the push fails until the daemon is told to trust
it. Per homelab `docs/infrastructure/docker-registry.md`, add to
`/etc/docker/daemon.json` and restart Docker:

```json
{ "insecure-registries": ["registry.example.home"] }
```

With podman the same doc's flow is a flag instead of a config file:

```sh
podman build --platform linux/amd64 -f server/Dockerfile \
  -t registry.example.home/led-visualsgen:0.1.1 .
podman push --tls-verify=false registry.example.home/led-visualsgen:0.1.1
```

That LAN path is for pushing from a Mac. Builds that run *inside* the cluster
push to `docker-registry.tools.svc.cluster.local:5000` over plain HTTP
(Kaniko) instead; both names front the same storage, and workloads always
*pull* by the `registry.example.home` name because containerd on the node
cannot resolve cluster DNS.

### Deployment

Manifests live in the homelab gitops repo at
`argocd/visuals/led-visualsgen/`:

| File | What it is |
|---|---|
| `app.yaml` | Picked up by the `apps-from-local-charts` ApplicationSet (namespace `visuals`, `CreateNamespace=true`). |
| `led-visualsgen-chart/` | Deployment, Service, PVC. |
| `values/microk8s.yaml` | Image tag and the pinned LoadBalancer IP. |
| `resources/global-network-policy.yaml` | Calico: ingress TCP 8080 from the `hermes` namespace and from LAN `192.0.2.0/24`, egress to kube-dns only. |

- LAN: **`192.0.2.159:8080`**, a MetalLB VIP pinned with
  `metallb.universe.tf/loadBalancerIPs`. This is the board's
  `MATRIX_LED_SERVER`, so it must never float.
- In-cluster: `http://led-visualsgen.visuals.svc.cluster.local:8080`, which is
  what hermes calls.
- Storage: PVC `led-visualsgen-data` (`nfs`, 100 Mi) at `/data`.

Bump the tag in `values/microk8s.yaml` and the chart's `values.yaml` together
after a rebuild.

## Device maintenance

- **Update `code.py`**: copy to `/Volumes/CIRCUITPY/` and `sync`; CircuitPython
  auto-reloads. No reset needed.
- **Update `boot.py`**: requires a hard reset to take effect. `sync`, then
  **eject the volume** (`diskutil unmount /Volumes/CIRCUITPY`), then press
  RESET (or run `microcontroller.reset()` from the REPL).
- **Serial console** (logs, `rx N fps` while streaming, `gif: N fps` while
  looping from flash): first CDC port at 115200,
  e.g. `screen /dev/cu.usbmodem101 115200`. The data channel enumerates as the
  second port (`…103`).
- **Change the playlist**: `./sync-gifs.sh` (replaces `/gifs/`, keeps the
  remembered carousel position). The serial console prints
  `gif: carousel = …` / `gif: playing /gifs/NAME.gif` on every switch.
- **Force a carousel position without pressing buttons** (handy for testing):
  on the console port, Ctrl-C into the REPL, then
  ```python
  import microcontroller; microcontroller.nvm[2] = 3   # 0=black, 1=server, 2+=gifs
  ```
  and Ctrl-D to soft-reload. The console then prints which slot it opened.
  (Index 1 means the first gif when no `/server.gif` is cached.)
- **Point the board at the cluster**: add `MATRIX_LED_SERVER =
  "http://192.0.2.159:8080"` to `/Volumes/CIRCUITPY/settings.toml` (the file
  that already holds the WiFi credentials; it is gitignored on purpose — the
  repo carries no copy). Unset means "local playlist only", printed once at
  startup.
- **Force a refetch of the server loop**: on the console port, Ctrl-C into the
  REPL, then
  ```python
  import storage, os
  storage.remount("/", readonly=False)   # only works on wall power
  os.remove("/server.etag")              # and /server.gif to start from nothing
  ```
  and Ctrl-D. The next poll (≤10 s) downloads unconditionally.
- **Watch server mode**: every `srv:` line on the console — `srv: new gif, N
  bytes, etag …` on a fresh bake, `srv: http 503` / `srv: fetch failed …` on a
  bad fetch, `srv: … server off` when it has given up for the session.
- **`sync-gifs.sh` on a different mount point**: set `CIRCUITPY=/Volumes/OTHER`.
- **Flash went read-only** (after an unplug, `cp` fails with `Read-only file
  system`): see Troubleshooting — replugging does not clear it, a reset does.
- **Restore the original weather display** (full pre-project snapshot,
  checksum-verified):
  ```sh
  rsync -rt --exclude='.fseventsd' --exclude='.Trashes' \
      ../backups/CIRCUITPY-20260815/ /Volumes/CIRCUITPY/
  ```

### Firmware versions — three layers, one deliberate hold (2026-08-25)

| Layer | Running | Latest | How it updates |
|---|---|---|---|
| UF2 bootloader | v4.0.0 | v4.0.0 | MATRIXBOOT → drag `firmware/update-bootloader-…uf2` |
| CircuitPython | 10.2.1 | 10.2.1 | MATRIXBOOT → drag the CP `.uf2` (CIRCUITPY filesystem survives) |
| NINA (ESP32 WiFi) | **1.2.2** | 3.3.0 | esptool through a passthrough — held, below |

The first two were brought current 2026-08-25 (from `v1.23.1-adafruit.1` and
9.2.8; MATRIXBOOT is reachable hands-free via
`microcontroller.on_next_reset(microcontroller.RunMode.UF2)` + `reset()`).
Rollback set: the 9.2.8 UF2 in `../firmware/`, the 9.x bundle in
`../bundles/`, and `../backups/CIRCUITPY-20260825-pre10x/` — the
byte-verified pre-upgrade tree, old bootloader string included. 10.2.1
freezes the whole client stack, so `/lib` is empty — pinning notes in
[Server mode](#server-mode-k8s).

**NINA stays on 1.2.2 — a decision, not neglect.** It is the ancient factory
image (both this board and the 2025 one shipped with it), and everything
[3.3.0](https://github.com/adafruit/nina-fw/releases) offers misses this
project's traffic profile:

- TLS/cert modernisation → we speak plain HTTP to a pinned LAN IP;
- the "no socket available" exhaustion fix (3.3.0's headline, nina-fw#77) →
  the client holds one socket for life (`socknum 0` on every probe) and
  already ladders reconnects;
- hostname/mDNS work → sidestepped by the packed-IP resolve path;
- possible sustained-UDP robustness → unused; the ArtNet path was abandoned
  for USB serial because 1.2.2 wedges ([Why this exists](#why-this-exists)).

Against zero payoff, the risk is real: a ~6-year jump (1.2.2 → 1.7.7 →
2.0.0+adafruit upstream sync → 3.x) under a stack frozen and characterised
the same week — every number in `device/probe_socket.py`'s header and the
hardware truths below were measured against 1.2.2, on both CP 9.2.8 and
10.2.1. It is also the most invasive flash of the three layers.

**Upgrade NINA when any of these becomes true** — then it is the right move:

1. the board needs HTTPS or any public-internet fetch (the 1.2.2 cert bundle
   is hopeless);
2. WiFi ArtNet gets revived (`../artnet-for-circuitpython/`) — 2.x/3.x is
   the only candidate fix for the UDP wedge;
3. `srv:` logs ever show socket exhaustion.

Procedure for that day: flash the SerialESPPassthrough UF2 (Adafruit's
[Upgrading ESP32 Firmware](https://learn.adafruit.com/upgrading-esp32-firmware)
guide covers the MatrixPortal M4), `esptool write_flash` the release `.bin`,
re-flash CircuitPython, then run `device/probe_socket.py` as `code.py` and
diff its printed answers against its header — it exists precisely to
re-answer what a NINA change reopens.

## Troubleshooting

- **A channel is enabled but the panel stays dark** → three separate controls
  all read as "on", and only one of them sends pixels anywhere:
  `enabled` (the channel participates at all), `fader` (how much of it reaches
  the mix — **this is usually the culprit**, a channel added over MCP can sit
  at 0), and `cue` (routes to Chromatik's *preview window only*, never to
  output). Check with `get_channel`; `get_frame` on `bus: "main"` going black
  while `bus: "cue"` is lit is the signature of exactly this.
- **Only one `usbmodem` port** → `boot.py` hasn't run: press RESET once
  (eject first if you just copied files).
- **Both `usbmodem` ports and `/Volumes/CIRCUITPY` disappear at once** (and
  the writer sees `SerialException: write failed: [Errno 6] Device not
  configured`) → **two different failures share this symptom**, and the kernel
  log tells them apart. Panel brightness explains neither.

  **Signature A — no port event (host-side).** 2026-08-17 14:37, twice, during
  sustained video. `log show` has `AppleUserECMData::start(…) Fail` and *no*
  `AppleUSBHostPort::cableChangeOccurred`, no re-enumeration; a replug logs a
  clear pair of those. The ttys and the volume came back **without** a replug
  once the stream stopped. Both occurrences had extra load, not extra
  brightness: one had two bridges writing the same port (~60 fps into a
  ~205 KB/s link, the device reporting the sum as `rx 46 fps`), the other had
  Chromatik running alongside. The port is now opened `exclusive=True`
  (TIOCEXCL + flock), so the two-writer case is refused outright — check
  `pgrep -fl bridge.py`.

  **Signature B — port powers off (link lost).** 2026-08-17 16:07, with the
  panel on its GIF playlist, polling off, **nothing streaming at all**:

  ```
  .371  endpoint 0x87: status 0xe00002ed (transaction error): 0 bytes transferred
  .391  usb-drd1-port-ss@01200000: AppleUSBHostPort::cableChangeOccurred: powering off
  .476  terminateDevice: destroying 0x239a/80ca/0100 (Matrix Portal M4): hardware connection lost
  .494  usb-drd1-port-hs@01100000: AppleUSBHostPort::cableChangeOccurred: powering off
  .519  Granting 0mA wake and 0mA sleep based on override for port 2
  ```

  Both ports power off, the device is destroyed as "hardware connection lost",
  and — unlike signature A — it did **not** come back on its own; the ports
  stayed absent until a replug. No over-current/SMC event anywhere in the
  window, and no software correlate (idle GIF, ~0.2 duty, no poll, no serial
  writer). That is the cable, the connector, or the host port cutting power.
  Cheap test before touching code: swap the cable, then move to a different
  port or a powered hub.

  Two theories were held and **withdrawn**, both listed here because they
  survived a while on plausibility alone:
  - **`UsbExclusiveOwner` is a red herring.** `ioreg -p IOUSB -l -w0` shows
    `"UsbExclusiveOwner" = "pid …, MIDIServer"` on the Matrix Portal as the
    *steady state* (CircuitPython exposes USB-MIDI, CoreMIDI claims it), with
    Chromatik running or not, while the ttys work fine.
  - **Panel current is real but reproduces nothing.** The SMC logged six
    `handleSMCOverCurrentEvent() port:1` lines in the first 15 s of a
    duty-0.59-0.72 video stream — and that stream then ran 6.5 min at 30 fps
    with zero drops. A duty-0.06 control (80 s) and a duty-0.49 video (80 s)
    logged none, and signature B happened at ~0.2 duty.

  To classify the next occurrence:

  ```sh
  log show --last 15m --style compact --predicate 'senderImagePath CONTAINS \
      "IOUSBHostFamily" OR eventMessage CONTAINS[c] "overcurrent"'
  # cableChangeOccurred / hardware connection lost -> signature B (physical)
  # nothing at port level                          -> signature A (host-side)
  #   ls /dev/cu.usbmodem*; ls -d /Volumes/CIRCUITPY   # did it self-heal?
  ```

  `--max-duty 0.25` plus a 2 A+ supply remains insurance for long unattended
  runs; on this evidence it is not a fix for either signature.
- **`[opc] client connected` never appears** → check Chromatik's log
  (`~/Chromatik/Logs/`). `Network output is disabled due to license
  restrictions` means the loaded model exceeds 1,000 points — use the provided
  project/fixture at 32×16, or buy Lite for 64×32.
- **`address already in use`** → another bridge instance is holding :7890.
- **`Read-only file system` when syncing GIFs** → an unplug (or any dirty
  unmount) leaves the board presenting its flash write-protected;
  `diskutil info /Volumes/CIRCUITPY` shows `Media Read-Only: Yes` and
  `storage.getmount('/').readonly` is `True` on the device. Replugging does
  **not** fix it. Reset the board instead:
  ```sh
  diskutil unmount /Volumes/CIRCUITPY
  # then on the console port: Ctrl-C, and
  #   import microcontroller; microcontroller.reset()
  ```
  It remounts writable within a second or two. Playback and the buttons are
  unaffected while read-only — only host writes fail.
  A second cause with the same host symptom — but `readonly` **False** on
  the device — was a boot race fixed 2026-08-25: the boot-time association
  ran ~1.5 s after reset, before USB enumeration finished, so
  `usb_connected` still read False and `code.py` remounted `/` writable,
  write-protecting the USB drive for the session. The association now waits
  for `usb_connected` or `USB_SETTLE_S` (8 s): attached, the flag flips in
  ~2 s and `srv: flash is host-owned (USB attached); server off` prints
  then; on wall power the 8 s window is spent dark before association.
- **Stopping the bridge** → Ctrl-C in its terminal is the only clean stop; the
  launcher deliberately restarts the bridge on any *nonzero* exit, so killing
  the Python child alone makes it respawn. If the terminal is gone:
  `pkill -f run-bridge.sh && pkill -f bridge/bridge.py` (supervisor first).
- **Panel frozen** → last received frame persists by design; check bridge
  stats for `in 0.0 fps` (sender stopped) vs serial errors (launcher restarts
  automatically).
- **Buttons don't switch patterns** → they only act in GIF mode: stop the
  bridge and wait 3 s. Check the console for `gif: N in playlist` (N must be
  > 1; a single `/play.gif` has nothing to switch to) and for
  `gif: cannot play …` on a corrupt file. Presses register on release-to-press
  edges, so a stuck/held button steps exactly once.
- **Colors/orientation wrong** → fixture wiring is row-major top-left;
  `byteOrder` in the `.lxf` is `rgb`. Adjust there, not on the device.
- **Panel dark on wall power** → no battery: it must stay plugged into 5 V.
  If it *is* powered and dark, check the onboard NeoPixel: blinking yellow =
  safe mode from a brown-out during panel inrush — use a 5 V/2 A+ adapter and
  a data-rated cable, then press RESET. Steady/off LED with a dark panel:
  reconnect to the Mac and read the serial console.
- **Server mode does nothing on wall power** → read the `srv:` lines at
  startup. `srv: MATRIX_LED_SERVER unset` = no key in `settings.toml`.
  `srv: no CIRCUITPY_WIFI_SSID …` = credentials missing. `srv: wifi
  unavailable (…)` = the AP refused us, the ESP32 did not answer, or `/lib`
  has no `adafruit_esp32spi` — server networking is then off until the next
  reset, by design (the board must never spend show time retrying).
- **Server mode does nothing with the Mac plugged in** → that is the design:
  `srv: flash is host-owned (USB attached); server off`. The host owns
  CIRCUITPY while enumerated, so the device cannot cache a download. Unplug
  from the Mac, power from the wall adapter, and it connects at boot, before
  the first frame.
- **Panel keeps showing an old loop** → the etag matched, so the server
  believes nothing changed: check `curl -I http://<LB_IP>:8080/current.gif`
  against `/server.etag` on the board. Delete `/server.etag` (see Device
  maintenance) to force a full refetch.
- **`srv: bad download (N of M bytes)` / `srv: refusing N bytes`** → the
  transfer was truncated, the body was not a GIF, or the bake exceeded the
  700 KB flash budget. The previous `/server.gif` keeps playing and the bake
  retries on the not-taken ladder (`srv: bake not taken; retry in Ns` — a
  flat 10 s while connects keep succeeding); nothing on flash is left
  half-written.
- **The loop used to hitch every 10 s** → that was the poll, and it is gone.
  The device is single-threaded: `adafruit_esp32spi` calls block, so any
  network work freezes the render loop. **Measured on hardware 2026-08-17: a
  `304` froze it 447-496 ms** — ~15 SPI command round trips per conditional
  GET, every 10 s (~4.4% of wall time). The replacement holds `GET /stream`
  open and, between frames, spends **one** SPI round trip checking the socket
  (an `_available()`-gated read — **1.4 ms measured**, every 1 s; see the
  hardware-truths entry below for why it is not a `settimeout(0)` read). What
  still blocks, and how much:
  - a stream (re)connect — ~350-450 ms, printed (`srv: stream open, N ms`);
    happens at boot, after a `NEW`/`BYE`, at the server's 10-minute cap, and
    on failures — not on a cadence;
  - a `NEW`'s fetch+install — the download's black+progress-bar window;
  - nothing else: `PING`s cost one probe like any other tick.

  History that shaped this: the player used to `gif.deinit()` for *every*
  poll and restart at frame 0 (fixed first — a `304` left the decoder at its
  position, verified `gif: playing` printed once over 2.5 min); an idle
  backoff ramp was tried and reverted because it pushed bake discovery past
  15 s. The stream removes that trade: discovery is one round trip after
  publish, and the steady cost is a probe. Each `gif:` line reports the
  longest single decode+blit in its window, the worst overrun of a frame's
  scheduled gap (which is where any stall shows up, service work included),
  and free heap (`gif: 20.1 fps, worst frame 15 ms, worst gap +4 ms,
  57072 B free`) — measured 2026-08-17 on a held stream: decode+blit a flat
  **15-16 ms**, worst gap **+4-12 ms** over minutes of quiet hold (+12 ms is
  a full GC), a reconnect charging its ~50 ms to exactly one gap. A visible
  pause is never the decoder.
- **A long pause a few seconds after the panel starts playing** → that was
  association, and it is fixed. `esp.connect_AP` blocks **~6.5-11 s** and the
  first HTTP exchange on a fresh session up to **3.9 s** (versus single-digit
  ms for every stream probe after it) — and the retired poller scheduled all
  of it for 5 s *after* the carousel had started, i.e. a ~15 s freeze in the
  middle of a running animation. The network now comes up at boot, before the
  first frame: association, the stream connect, and — when the cached bake is
  stale — the `NEW`+install all land while the panel still reads as booting.
  With USB attached it costs nothing (`srv: flash is host-owned (USB
  attached); server off` prints ~2 s in, once enumeration lets
  `usb_connected` read True, and playback begins immediately).
- **Free heap counts down, then jumps back up** → normal. Playback allocates
  ~81 B/frame that only a full collection reclaims (measured 6816 B per 5 s at
  16.7 fps, wrapping ~every 60 s with no visible pause: `worst frame` stayed
  15 ms across the collection). After a `NEW`'s fetch, `srv_fetch`'s
  `gc.collect()` resets the sawtooth; steady stream probes do not allocate.
- **A failed connect freezes much longer than a good probe** → the socket
  timeout bounds it: `HTTP_TIMEOUT_S` (3.0) per attempt, and `adafruit_requests`
  retries a fetch once on top, so the worst case is ~2×. Measured
  10.9 s at the old 5 s timeout; it is now 3.0 s.
- **`OutOfRetries: Repeated socket failures` used to kill `code.py`** → it is
  not an `OSError`, so it escaped `srv_fetch`'s `except` tuple: the panel froze
  on its last frame until a power cycle (`Code done running`). Both `srv_fetch`
  and `srv_connect` now catch `Exception` — no network fault may cost more than
  one skipped fetch; `stream_connect` catches everything for the same reason.
- **Hardware truths under the raw stream socket** (probed on-device
  2026-08-17 — CircuitPython 9.2.8, NINA 1.2.2, bundle-pinned `.mpy`s — and
  re-probed 2026-08-25 on 10.2.1 frozen modules, same NINA; all three found
  by the probe-first rule, none by reading source — `device/probe_socket.py`
  is that probe, kept re-runnable for the next firmware or NINA update):
  - `sock.connect(("192.0.2.159", 8080))` **fails outright** —
    hostname-mode `socket_open` dies at the SPI layer (`BrokenPipeError:
    Expected 01 but got 00`) on this NINA firmware. Resolve first:
    `pool.getaddrinfo(host, port)[0][4]` → packed IP (2 ms), which is the
    path `adafruit_requests` always took — why fetches never hit this.
  - `recv_into` on a `settimeout(0)` socket **spins forever** — the 9.x
    bundle predates upstream's `timeout == 0: break`. Hence the client keeps
    the 3 s timeout as a bound and gates every read on `_available()`; with
    bytes already buffered, `recv_into` returns without waiting via its
    `num_read > 0` break. The 10.2.1 frozen esp32spi has the upstream fix —
    re-probed: returns 0 in 2 ms — so the gate is defensive there, not
    load-bearing, and `_available()` survives at the same 1.36 ms/call.
  - The quiet-hold path (`n == 0`, no event) executed for the first time ever
    only after the livelock fix — and immediately raised a latent
    `NameError`: `stream_service` assigned `srv_last_rx` without declaring it
    global. A code path that has never run is a code path that has never been
    tested, however trivial it looks.
- **Watching the server link with the console attached** → it is normally
  off while USB is connected (the host owns the flash). Set
  `MATRIX_LED_POLL_ON_USB = "1"` in `settings.toml` and the stream runs anyway
  with installs refused: a stale cache then cycles `srv: stream NEW`,
  `srv: 200 with a new bake; not installing (host owns flash)`,
  `srv: bake not taken; retry in 10s` on the ladder, printing connect and
  `NEW`-handling times. Nothing is written to host-owned flash. Remove the
  key when done.
