# matrix-stream

Drive the Adafruit Matrix Portal M4 (64×32 HUB75 matrix) from
[Chromatik](https://chromatik.co) — or anything that speaks OPC — over **USB
serial** instead of WiFi.

```
Chromatik ──OPC/TCP (localhost:7890)──▶ bridge.py ──USB CDC serial──▶ MatrixPortal M4
 (any OPC sender)                       (Mac, uv)    4 KB RGB565/frame   (CircuitPython 9.2.8)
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

## Components

| Path | Runs on | Purpose |
|---|---|---|
| `device/boot.py` | MatrixPortal | Enables the `usb_cdc` **data** channel (2nd serial port) and documents who owns the flash. Runs only on hard reset. |
| `device/code.py` | MatrixPortal | Tri-mode: loops the `/gifs/` playlist from flash when idle (standalone, no Mac needed; side buttons switch pattern); on wall power also polls `led-visualsgen` every 10 s and plays the baked `/server.gif` (see [Server mode](#server-mode-k8s)); switches to live RGB565 streaming whenever bridge bytes arrive, and back after 3s of silence. |
| `bridge/bridge.py` | Mac | OPC/TCP server → RGB565 conversion/upscale → serial writer. Self-contained `uv` script (pyserial, numpy). |
| `server/server.py` | k8s (`visuals/led-visualsgen`) | HTTP GIF bakery: imports `bridge.py`'s generators, bakes a 64×32 loop on `POST /pattern`, serves `GET /current.gif` with a strong ETag for the board to poll. See [Server (led-visualsgen)](#server-led-visualsgen). |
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

Useful flags (pass through the launcher): `--port /dev/cu.usbmodemXXX` if
auto-detection picks wrong, `--opc-port`/`--listen` to move the OPC server.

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
day.

Who owns the panel, and the flash, depends only on what is plugged in:

| Situation | Flash owner | What plays | Polling |
|---|---|---|---|
| Mac attached (USB data) | the host — `sync-gifs.sh`, `cp code.py` work | live stream when the bridge runs, otherwise `/gifs/` playlist | **off** for the whole session (one `srv:` line says so) |
| Wall power (no host) | CircuitPython (`/` remounted writable on the first poll) | the selected carousel slot (a fresh bake pulls it to the server gif) | every 10 s (first poll 5 s after boot) |
| Wall power, server unreachable | CircuitPython | whatever the carousel has selected — the cached `/server.gif` stays playable | after three failures the interval backs off to 60 s (a 10 s cadence against a black-holed server would spend half its time in the 5 s socket timeout); one success — even a `304` — snaps back to 10 s |

Configuration — one new key in `settings.toml` on the device, next to the
existing `CIRCUITPY_WIFI_SSID` / `CIRCUITPY_WIFI_PASSWORD` (which server mode
reuses; without an SSID it logs one line and stays off):

```toml
MATRIX_LED_SERVER = "http://192.0.2.159:8080"   # pinned LoadBalancer IP of led-visualsgen
```

`/lib` must carry `adafruit_esp32spi/`, `adafruit_requests.mpy` and
`adafruit_connection_manager.mpy` — the 9.x bundle in `../bundles/` has all
three, and the original weather-display image already shipped them.

How a poll works: conditional `GET {MATRIX_LED_SERVER}/current.gif` with
`If-None-Match` from `/server.etag`. `304` costs one frame gap and nothing
else. `200` is streamed to `/server.gif.tmp` 1 KB at a time (never buffered
whole — the board has 192 KB of RAM), checked for a `GIF87a`/`GIF89a` magic
and for `Content-Length` agreement, capped at 700 KB, then renamed over
`/server.gif` and the new etag persisted. Anything that does not add up
deletes the temp file and leaves the previous loop playing.

Artifacts the device writes, all outside `/gifs/` so `sync-gifs.sh` and the
buttons keep their existing meaning:

| Path | Contents |
|---|---|
| `/server.gif` | the current bake; played in preference to the playlist |
| `/server.etag` | the etag it was fetched with, so a reboot does not refetch |
| `/server.gif.tmp` | download in flight; never left behind on success |

Arbitration, in priority order: **stream beats everything** (a poll is skipped
outright if `usb_cdc.data` has bytes waiting, and polling never even starts
while a USB host is attached); the **buttons** move a carousel of
black → server gif → playlist, and a **new etag always pulls the selection
back to the server slot** — the "your command shows up on the wall"
guarantee survives manual cycling.

Two consequences worth knowing before you stare at the panel: the poll happens
between GIF frames, so the loop restarts every 10 s (invisible on a looping
animation, obvious on a slow pan), and a fresh download shows a **black panel
with a white bottom-row progress bar** for as long as the transfer takes — a
few seconds for a large loop over ESP32-SPI. That is deliberate: black+bar
reads as "loading" where a frozen frame read as "hung", and a visible transfer
is one nobody unplugs mid-write (see the incident in `HANDOFF.md`). The bar
only ever appears once a `200` body has started — `304`s and connection
failures never touch the display — and if a transfer dies, the previous loop
(or the splash, if the flash holds nothing playable) takes the panel back.
Console lines are all prefixed `srv:`.

### Flash wear — the pattern to avoid

Polls are free: `If-None-Match` means an unchanged loop is a `304` with no
body and **no flash write**, at any polling rate. What consumes the hardware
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
the Mac permanently. `code.py` does it on the first poll instead, when
enumeration has settled (`flash_writable()`).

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
| `GET` | `/current.gif` | What the board polls. Strong `ETag`, `304` on `If-None-Match`, `404` before the first bake. The board sends `X-Flash-Free: <bytes>` on every poll; the server remembers the latest report. |
| `GET` | `/status` | `{etag, bytes, updated_at, source, device}` — `source` is `pattern`, `upload`, or `unknown` after a restart with no sidecar; `device` is `{flash_free, last_seen}` from the board's polls, or `null` if it has never polled. |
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
  on both write paths. The board reports **installable capacity** on every
  poll (`X-Flash-Free` = free flash *plus* the current `/server.gif` — the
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
  take that lock, so the board's 10 s poll is never stuck behind hermes.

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
  bad poll, `srv: … polling off` when it has given up for the session.
- **`sync-gifs.sh` on a different mount point**: set `CIRCUITPY=/Volumes/OTHER`.
- **Flash went read-only** (after an unplug, `cp` fails with `Read-only file
  system`): see Troubleshooting — replugging does not clear it, a reset does.
- **Restore the original weather display** (full pre-project snapshot,
  checksum-verified):
  ```sh
  rsync -rt --exclude='.fseventsd' --exclude='.Trashes' \
      ../backups/CIRCUITPY-20260815/ /Volumes/CIRCUITPY/
  ```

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
  has no `adafruit_esp32spi` — polling is then off until the next reset, by
  design (the board must never spend show time retrying).
- **Server mode does nothing with the Mac plugged in** → that is the design:
  `srv: flash is host-owned (USB attached); polling off`. The host owns
  CIRCUITPY while enumerated, so the device cannot cache a download. Unplug
  from the Mac, power from the wall adapter, and it starts polling 5 s after
  boot.
- **Panel keeps showing an old loop** → the etag matched, so the server
  believes nothing changed: check `curl -I http://<LB_IP>:8080/current.gif`
  against `/server.etag` on the board. Delete `/server.etag` (see Device
  maintenance) to force a full refetch.
- **`srv: bad download (N of M bytes)` / `srv: refusing N bytes`** → the
  transfer was truncated, the body was not a GIF, or the bake exceeded the
  700 KB flash budget. The previous `/server.gif` keeps playing and the next
  poll retries; nothing on flash is left half-written.
- **The loop hitches every 10 s** → that is the poll: the GIF is closed,
  the conditional GET runs, playback restarts from frame 0. Nothing is wrong.
