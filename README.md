# ledwall

Two HUB75 LED panels on a wall — the Adafruit MatrixPortal M4 (64×32) and
S3 (64×64) — and everything that puts pictures on them: a Mac bridge, a k8s
bake server (**visualsgen**) with a web UI, on-board generative effects,
and the boards' own firmware. Until 2026-10 this lived as `matrix-stream/`
inside a scratch repo; the name survives in the boards' banner and in the
`~/Chromatik/Scripts/matrix-stream` link, which Chromatik projects reference.

Drive the Adafruit Matrix Portal M4 (64×32 HUB75 matrix) from
[Chromatik](https://chromatik.co) — or anything that speaks OPC — over **USB
serial** instead of WiFi.

```
Chromatik ──OPC/TCP (localhost:7890)──▶ ledwall  ──USB CDC serial──▶ MatrixPortal M4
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

Two panels — a 64×32 MatrixPortal M4 and a 64×64 MatrixPortal S3 — each with
three independent feeds and one owner at a time. The numbers here are measured
on this hardware (2026-08-15 → 09-02); the deep dives live in the linked
sections.

```
1 · tethered    Chromatik/any OPC ─TCP :7890─▶ ledwall ─USB CDC, 4 KB RGB565/frame─▶ framebuffer   30-50 fps
                ffmpeg/yt-dlp ─--video──────▶    (Mac)
2 · server      visuals.* web UI ──────────┐
                hermes led-display skill ──┼─POST /p/<id>/show {kind,name,knobs}─▶ led-visualsgen ─held GET /p/<id>/stream: "NEW" | "CTL …"─▶ code.py
                anything with curl ────────┘   kinds: catalog · pattern · fx · gif · black · server   (k8s)  ◀─one GET /p/<id>/current.gif──   ▼
                                                                                                 /server.gif ─gifio─▶ panel
3 · standalone  /gifs/*.gif on flash ─gifio─▶ panel                    (side buttons cycle the carousel)
4 · on-board fx /fx/*.py on flash ─ulab step ─▶ uint8 indices ─arrayblit─▶ Palette+Group(scale) ─▶ panel   ~20 fps (S3 only)
```

The device (`code.py`) runs all four as one loop: live CDC bytes preempt
everything, the button carousel walks black → `/server.gif` → `/gifs/` →
`/fx/`, and the server link runs between frames. Who may write the flash and
which feed owns the panel is decided only by what is plugged in — the
arbitration table in [Server mode](#server-mode-k8s) is the authority.

### Where visuals live, and who makes them

**Every visual lives in led-visualsgen** — the library (`GET /catalog`) is
the one place to pick from, the web UI is its face, and `POST /show` is
the one verb that puts anything on a panel. Three kinds of visual, three
makers, none of them the UI:

| kind | made by | runs where | in the library as |
|---|---|---|---|
| `catalog` GIFs | **hermes**, on request from buzz/Telegram ("generate me a …"): renders 64×32 with Pillow, `PUT /catalog/<id>.gif` + metadata + source, then `/show`. Also any human with a GIF, through the UI | the board plays the file (`/server.gif`) | an entry with an asset per panel; the S3 version is derived from the M4 original |
| `pattern` loops | this server, on request (`ledwall.gen`: plasma, sweep, fire, particles, text) | baked here, played by the board | the five generators, parameters as knobs |
| `fx` effects | this repo, `fx/*.py`, pushed to the S3 over WiFi | computed on the board every frame | whatever the board reports, with its `KNOBS` schema |

hermes is a shortcut, not a store: it generates on the fly and hands the
result to the library; it keeps nothing of its own. The seed set (`catalog/`
here) is the old led-picker PVC mirrored once; new pieces go to the pod's
PVC (`$DATA_DIR/catalog/`) and appear in the UI the moment the `PUT`
returns. Previews — what a panel shows right now (`/p/<id>/now.gif`), an
effect at some knob values, a pattern — are rendered on the pod with numpy
(the `ulab` shim in `ledwall/fxsim.py`, the real generators for patterns).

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
  32×16 and the bridge upscales 2× to the panel's 2,048.
- The flash is FAT with no wear leveling (~100k erases on hot sectors):
  content-hash etags make identical re-bakes free for four of the five
  generators (`fire` is unseeded — see [Flash wear](#flash-wear--the-pattern-to-avoid)),
  and nothing rebakes on a timer by design.
- `ledwall.gen` is the single source of pattern truth: the server imports its
  generators and renders each panel at its own geometry, so there is exactly
  one copy of the exact-loop math — a `particles` bake reproduces
  `catalog/gifs/0-particles.gif` exactly when it runs on the architecture that baked
  it (see [Server](#server-led-visualsgen) for the 2-byte cross-arch caveat).
- Reader and writer are decoupled everywhere frames flow: the bridge keeps
  only the newest frame (senders are never back-pressured, the board can
  never be flooded), and the device's framebuffer blit is a single C-level
  copy because the wire format *is* the `rgbmatrix` layout.

## Components

| Path | Runs on | Purpose |
|---|---|---|
| `boards/matrixportal-m4/boot.py` | MatrixPortal **M4** | Enables the `usb_cdc` **data** channel (2nd serial port) and documents who owns the flash. Runs only on hard reset. |
| `boards/matrixportal-m4/code.py` | MatrixPortal **M4** | Tri-mode 64×32 build: loops the `/gifs/` playlist from flash when idle (standalone, no Mac needed; side buttons switch pattern); on wall power holds `led-visualsgen`'s `GET /stream` open and installs a fresh bake the second the server announces it (see [Server mode](#server-mode-k8s)); switches to live RGB565 streaming whenever bridge bytes arrive, and back after 3s of silence. |
| `boards/matrixportal-s3/boot.py` | MatrixPortal **S3** | Same data channel, but the S3's USB endpoint budget forces `console=False` plus HID/MIDI off — see [the S3 section](#matrixportal-s3--6464-alongside-the-m4). |
| `boards/matrixportal-s3/code.py` | MatrixPortal **S3** | The 64×64 twin of `boards/matrixportal-m4/code.py`: native `wifi.radio`/`socketpool` instead of ESP32SPI, 8,192-byte frames, five HUB75 address lines, 3MB GIF cap, a fresh board that boots to a picture rather than black, and live frames over **either** USB CDC or its TCP frame port (`src_read` picks the source). |
| `live/README.md`, `live/clock.py`, `live/ticker.py` | k8s | **The contract for writing a live script** and the seed set: a module with `KNOBS` (int/float/str/enum), `FPS`, `start(geo)` → `.frame(t)` returning (H, W, 3) uint8, run in a worker process by `ledwall/live.py` and streamed to the S3. Clocks, tickers and anything that changes go here — no flash write. See [Live content](#live-content-streams-effects-on-the-server-live-scripts). |
| `ledwall/live.py` | k8s + Mac | The three frame sources behind the Streamer (pattern, effect-under-simulator, script-in-worker), the worker itself (`python -m ledwall.live --worker`), and the authoring CLI (`python -m ledwall.live live/x.py --gif …`). |
| `fx/README.md` | — | **The contract for writing an effect** — what `code.py` calls, dark-by-construction, the allocation rules with numbers, the `KNOBS` schema and its three scopes, the control grammar, the simulate → test → push loop. Read it before generating a new `fx/*.py`; `tests/test_fx.py` enforces the checkable parts on every file. |
| `fx/gray_scott.py` | MatrixPortal **S3** | First on-board generative effect and the reference for the `/fx` module contract (`SIZE`, `FPS`, `palette()`, `start().frame()`): Gray-Scott reaction-diffusion in ulab, 32×32 scaled ×2 in C, allocation-free hot loop. See [On-board effects](#on-board-generative-effects-fx). |
| `fx/ripples.py` | MatrixPortal **S3** | Dark water at native 64×64: wave equation over three rotated buffers, raindrop rings and a relocating wave maker, slope-lit so only crests carry light. Its docstring holds the allocation rules every effect must follow (the `x[:] = ndarray` copy and `np.clip` each cost 300 ms at this size). |
| `fx/aurora.py` | MatrixPortal **S3** | Separable aurora: 1-D curtain and ray rows (cheap sines) broadcast in place against fixed vertical profiles, soft-clamped in place (no `np.clip`); palette carries height as eight colour bands × 32 levels. v1 read as black — two squared floors multiplied; the docstring keeps the numbers. |
| `boards/matrixportal-s3/s3-console.py` | Mac | Console/REPL/reset for the S3 over the web workflow, which is its only console. `--for SECONDS` captures periodic output that `--seconds` structurally cannot see. |
| `boards/matrixportal-s3/probe_tcp.py` | MatrixPortal **S3** | Throughput probe: how fast can native WiFi take frames? Answered 517 KB/s, which is why the TCP transport exists. Run from the REPL, paired with `boards/matrixportal-s3/tcp-blast.py`. |
| `boards/matrixportal-s3/probe_socket.py` | MatrixPortal **S3** | Semantics probe: what do `accept`/`recv_into`/close actually *do* on this build? Every branch in `src_read` cites its measured answers rather than guessing errnos. |
| `boards/matrixportal-s3/settings.toml.example` | MatrixPortal **S3** | Template: WiFi keys, web API password, optional 64×64 server URL, optional `MATRIX_STREAM_PORT`, optional `WIFI_<n>_*` fallback networks (scan once, join the strongest known SSID; per-network server, none = server mode off — the home VIP does not exist elsewhere and the public name is behind Cloudflare Access, which boards cannot answer). |
| `boards/matrixportal-s3/deploy.sh` | Mac | Flashes the pinned S3 UF2, deploys code/libs to a verified S3 volume over USB, **pushes** `code.py`/`fx/*.py` over WiFi with readback when the board is wall-powered, and restarts it over WiFi (delegating to `s3-console.py reset`, which verifies). Refuses any volume that is not a MatrixPortal S3. |
| `ledwall/` | Mac + k8s | The Python package: `ledwall.gen` (pattern renderers, `VideoSource`, GIF baking — pure, no board), `ledwall.sink` (USB serial, the S3's TCP port, the OPC server), `ledwall.geometry` (panel profiles and the `Geometry` frame descriptor every renderer, source and sink takes as an argument) and `ledwall.cli` — the `ledwall` command: OPC/TCP server → RGB565 conversion/upscale → frame sink, plus two other frame sources: built-in test animations and `--video` (ffmpeg-decoded file/stream/page URL, see [Playing video](#playing-video)). The sink is USB serial by default or `--tcp HOST[:PORT]` for the S3's fast path. `pyproject.toml` pins the deps (pyserial, numpy, pillow); `uv run ledwall …`; `--video` also needs ffmpeg, and yt-dlp for page URLs. |
| `ledwall/fxsim.py`, `tests/` | Mac | The effects simulator (ulab→numpy shim, virtual clock; see [Simulating off-board](#simulating-off-board)) and the test suite: `tests/test_fx.py` checks every `fx/*.py` against the module contract, `tests/test_visualsgen.py` runs `server.py` in-process against a fake board holding `/stream` — bakes at each geometry, 422 on the wrong one, `X-Slots`/`X-Knobs` → `/status`, `/ctl` and `/knob` 409/202/400 and the `CTL` lines on the wire, previews, `NEW` on bake, `PING`, the ghost-hold reconnect. `uv run pytest`, ~2 s. |
| `boards/matrixportal-s3/tcp-blast.py` | Mac | Drives the two probes above: `--runs 4` for the throughput sweep, `--semantics` for the socket questions. Diagnostics only; not in the frame path. |
| `visualsgen/server.py` | k8s (`visuals/led-visualsgen`) | HTTP GIF bakery for **both** panels: imports `ledwall.gen`, bakes each target at its own geometry on `POST /pattern {targets}`, serves `GET /p/<panel>/current.gif` with a strong ETag and pushes `NEW` over a held `GET /p/<panel>/stream` the moment that panel's bake lands. 0.4.0: `POST /p/<panel>/ctl` relays the S3's control-port grammar down the same stream as `CTL` lines, and `/status` carries the board's reported carousel. 0.5.0: `GET /fx` (every effect's `KNOBS` schema), `POST /p/<panel>/knob` (validated, relayed as `set`/`unset`), `GET /fx/<name>/preview.gif` (simulator render), `X-Knobs` mirrored into `/status`. See [Server (led-visualsgen)](#server-led-visualsgen). |
| `visualsgen/ui.html` | k8s (`visuals/led-visualsgen`) | The web UI served at `GET /`: a card per panel with a pixel-scaled live preview, a Both/M4/S3 target selector, the bake form, an upload box and — once the board has reported — a row of buttons for its on-board effects and gifs, each effect with a `tune` button that opens a bottom sheet built from its `KNOBS` schema (one slider per knob, simulator preview above, reset). One self-contained file with no external asset — the pod's only egress is kube-dns, so anything remote would simply hang. |
| `visualsgen/Dockerfile` | — | `linux/amd64` image for the above. Built from the repo root, not from `visualsgen/` — it copies the `ledwall/` package in as well. |
| `run-bridge.sh` | Mac | Launcher: pre-flight checks + auto-restart on device unplug. |
| `scripts/fetch-bundle.sh`, `boards/matrixportal-s3/lib.txt` | Mac | The pinned CircuitPython library bundle (`bundle 10.x-mpy 20260825`) and the libraries `code.py` imports from it. `deploy.sh deploy` calls the script when `CP_BUNDLE_LIB` is unset: first use downloads the ~190 MB release into `bundles/` (gitignored) and `--check` verifies each listed library exists; the fetched `.mpy`s are byte-identical to the archived copy. |
| `scripts/sync-gifs.sh` | Mac | Copies `gifs/*.gif` to the **S3**'s `/gifs/` playlist, with a flash-space check. It refuses the M4: led-visualsgen owns that board's `/gifs` (Slots tab, `POST /p/m4/gifs`, `DELETE /p/m4/gifs/<name>`) and keeps a manifest a USB copy would invalidate. |
| `scripts/watch-agent.py` | Mac | Follows a subagent's transcript live. omp writes one JSONL per subagent under `~/.omp/agent/sessions/<project>/<session>/<Name>.jsonl`; `history://<name>` resolves only inside an agent's own tools, this is the file equivalent. No argument lists the newest session's agents with their last write; `--tail N` replays without following. |
| `integrations/chromatik/fixtures/MatrixPortal.lxf` | Chromatik | Parameterized 64×32 grid fixture (installed to `~/Chromatik/Fixtures/`). |
| `integrations/chromatik/fixtures/MatrixPortalS3.lxf` | Chromatik | The square 64×64 fixture, defaulting to 16×16 to fit Chromatik Free, on OPC port 7891. |
| `integrations/chromatik/MatrixPortal.lxp` | Chromatik | Ready-to-open M4 project: fixture added, output pre-enabled (copy in `~/Chromatik/Projects/`). |
| `integrations/chromatik/MatrixPortalS3.lxp` | Chromatik | The S3 twin of that project, wired to the S3 fixture and script. |
| `catalog/gifs/`, `catalog/gifs-s3/` | — | Every GIF that has played on the wall, 64×32 and 64×64 respectively. The numbered five (`0-particles` … `4-lastcall-fire`) are the bridge-baked playlist; `scripts/sync-gifs.sh` puts the 64×64 set on the S3, while the M4's copies are installed by the server as slots. The other 25 are the hermes agent's hand-rendered patterns, indexed by `catalog/registry.json`. |
| `catalog/registry.json`, `catalog/src/`, `catalog/{ledp,verify.py,make_s3.py,preview.py}` | hermes | The agent's pattern catalog, mirrored verbatim from its PVC by `scripts/sync-catalog.sh` (TODO §0 step 1): metadata with etags and descriptions, the generator script per pattern (`rebuild` is byte-for-byte deterministic), and the CLI/checks it uses. Its README is written for the agent, hence the `/opt/data/led-patterns` paths. The PVC is still the write side; re-sync before anything here starts serving it. |
| `integrations/chromatik/sync-chromatik.sh` | Mac | Symlinks the repo's Chromatik assets (`integrations/chromatik/scripts/`, `images/banana.png`) into `~/Chromatik/`, and pulls/pushes the project file. Touches only what this project created. |
| `integrations/chromatik/scripts/` | Chromatik | JavaScript patterns for `ScriptPattern`, linked in as `~/Chromatik/Scripts/matrix-stream`. `warm-particles.js` is the live-show twin of the GIF playlist's particle look; `warm-particles-s3.js` is its square 16×16 variant. |
| `images/` | Chromatik | Art authored at the model's native 32×16 (`banana.png`), linked in as `~/Chromatik/Images/banana.png`. |
| `integrations/touchdesigner/Example.toe` | TouchDesigner | The TD project, build 2025.33230: one COMP `/project1/banana64` renders a 64x64 LED-matrix loop of a banana sprite adrift in a starfield (boxPOP birth slab → sprinklePOP `vol` → particlePOP with zero drag → pointspriteMAT, flown +Z past a perspective camera), additively trailed, bloomed, over a crushed simplex3d nebula, graded. Deliverable TOPs: `matrix_out` and `out1` (both 64x64, opaque alpha = 4096 px for the bridge); `preview_up` is 8x blow-up for humans. Custom pars on `banana64` (shortcut B64) tune Res/Brightness/Gamma and Bananascale/Spin/Trail/Bloom/Sparkcolor/Count/Speed/Sparksize; in-COMP docs in `agents_md` textDAT. Costs 0.8% of 60fps budget, duty 0.13. The camera projection is load-bearing, not decoration: screen speed goes as 1/depth (measured 9x near-vs-far spread), and switching to ortho cuts frame-to-frame motion energy 22x to a nearly frozen field. Wire `integrations/td/opc_out.py`'s SOURCE to `matrix_out`; note OPC port takes one sender (stop Chromatik first). |
| `integrations/touchdesigner/assets/banana.svg` | -- | The banana art, authored (not fetched) because every candidate found on Wikimedia Commons / Twemoji / Noto Emoji lacked a dark outline and dissolved against the particles at 64 px. SVG is source, 256x256 PNG is what TD loads (path relative to `project.folder`). Load-bearing design rules at this size: ~3px dark outline, flat fills, no drop shadow, face features >= 3px, geometry as a thick circular arc. Same yellow-crescent family as the existing 32x16 `images/banana.png` used by Chromatik. |
| `integrations/td/opc_out.py` | TouchDesigner | OPC/TCP sender: any TOP → the bridge's OPC port, so TD joins Chromatik as a modality-1 frame source. Paste into a Text DAT, drive from an Execute DAT's `onFrameEnd`. Sends the panel's **native** resolution — TD has no pixel-count licence cap, so nothing is upscaled. |
| `integrations/td/probe_opc.py` | Mac | Wire-format probe for the above, run against the bridge's real `opc_reader` with no TD and no hardware: proves the vertical flip, the OPC length field, and which pixel counts are accepted vs silently dropped. |
| `integrations/td/td_safe_delete.py` | TouchDesigner | Guard for deleting TD operators from an agent session: literal names only (TD pattern chars refused), optional `expect=` snapshot that refuses deletes when parent's children have changed since snapshot (recoverable from stale snapshots if a COMP is created mid-session), every delete wrapped in `ui.undo.startBlock`/`endBlock` for recovery, and `/ui` / `/sys` / `/local` refused. Exists because a bare `for c in comp.children: c.destroy()` destroyed a COMP the user created during the session; all ten guard branches were forced against the live TD instance before it shipped. |
| `integrations/td/twozero_preflight.sh` | Mac | Gate before opening an agent session against TouchDesigner: verifies the twozero hub answers on 40404, which project it is actually serving, the TD build floor, the `~/.claude.json` registration and port agreement, and who holds the agent slot. Exit 0 = safe to open a session. Checks its own instruments first, and every failure branch was exercised against stub hubs before it shipped. |
| `docs/operations/` | — | Post-mortems. `incident-2026-09-02-matrixportal-s3-bringup.md` records the S3 bring-up: two overlapping dark-panel causes, three instruments that reported false negatives, two throughput theories tested and rejected, and what changed so they cannot recur. `incident-2026-09-04-s3-server-livelock.md` records a frozen S3 panel caused by `stream_service()` discarding a pending `NEW` on socket close: why the M4's `_available()` gate hid the same defect, why an earlier fix for the identical symptom guarded a different door, and why "repeating NEW" was indistinguishable from the bring-up's expected output. `incident-2026-09-02-twozero-mcp-session-ordering.md` records why an agent session opened before twozero's MCP server existed can never see TouchDesigner, the installer-scratch-project trap that looks like success, and a probe of mine that returned the right answer for the wrong reason. `incident-2026-09-02-td-blanket-destroy.md` records a bare-selector delete, the 9-minute stale snapshot behind it, the measured fact that an unwrapped `destroy()` from `td_execute_python` leaves no undo entry while the same call inside an undo block is recoverable, and the guard that shipped. `incident-2026-10-25-m4-firmware-oom.md` records five hours of dark M4: a self-update that installed correctly and then could not run, because code.py had grown past the heap its gif decoder needs — why that is indistinguishable from a failed download from the server's side, why the X-Firmware-Error channel added that same morning could not help, the first real firing of boot.py's rollback (on a build that was not at fault), and the two releases spent on the wrong layer before a cable settled it. |

## Pending work — see `TODO.md`

`TODO.md` is the canonical list. Do not duplicate its detail here.

**Both boards run this repo's firmware.** The `stream_service()` fix reached
the M4 on 2026-10-25, the first time the board was attached since it landed
(background: `docs/operations/incident-2026-09-04-s3-server-livelock.md`). The
M4's flash is not *byte*-identical to `boards/matrixportal-m4/code.py` and must
not be: it holds `strip_source` of it (34646 bytes against 66639), because the
full text does not leave the board enough heap to decode a gif — see
`docs/operations/incident-2026-10-25-m4-firmware-oom.md` and **Update
`code.py`** under *Device maintenance*.

One consequence to know before running any verification snippet in this repo:
`boards/matrixportal-m4/code.py` no longer matches `backups/CIRCUITPY-20260825-pre10x/`. That
byte-identity check was a bring-up safety net, and the mismatch on `code.py`
is now **expected**. Do not "fix" it by reverting.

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

## MatrixPortal S3 + 64×64, alongside the M4

The M4/64×32 setup remains the default and its device code, GIFs, fixture and
Chromatik project are unchanged. The S3 has parallel assets:

| M4 / 64×32 | S3 / 64×64 |
|---|---|
| `boards/matrixportal-m4/` | `boards/matrixportal-s3/` |
| `catalog/gifs/` | `catalog/gifs-s3/` |
| `integrations/chromatik/fixtures/MatrixPortal.lxf` | `integrations/chromatik/fixtures/MatrixPortalS3.lxf` |
| `integrations/chromatik/MatrixPortal.lxp` | `integrations/chromatik/MatrixPortalS3.lxp` |
| OPC port 7890 | OPC port 7891 |
| `ledwall --panel 64x32` (default) | `ledwall --panel 64x64` |

### Hardware and first flash

1. Leave power disconnected. Remove the protective amber tape from the
   MatrixPortal's +5V and GND standoffs. Red goes to **+5V**; black goes to
   **GND**.
2. The photographed panel is Adafruit product 3649:
   `P2.5-2121-64x64-32S-8H-M1.1`, 1/32 scan. Its connector legend puts E on
   HUB75 pin **8**. Solder the MatrixPortal S3 Address-E jumper's center pad to
   the pad marked **8**; do not bridge it to 16.
3. Plug the Portal into the panel's input connector. Viewed from the back, the
   panel's white arrow points up and right and the Portal overhangs the edge.
4. For first programming and a dim smoke test, use a known-good USB-C data
   cable. This panel can require up to **4A at 5V**. For sustained or bright
   use, power the panel directly from a regulated 5V/4A supply and disconnect
   the Portal's panel-power lead. The Portal's screw terminals are USB-powered
   outputs; Adafruit warns against back-powering them while USB is connected.
5. Double-press RESET (press once, then again while the NeoPixel is purple).
   When `MATRXS3BOOT` mounts:

   ```sh
   boards/matrixportal-s3/deploy.sh firmware
   ```

   This installs the repo-pinned
   `firmware/adafruit-circuitpython-adafruit_matrixportal_s3-en_US-10.3.0.uf2`.
   If `MATRXS3BOOT` never appears, some S3 boards shipped without TinyUF2; use
   Adafruit's
   [factory-reset/bootloader repair](https://learn.adafruit.com/adafruit-matrixportal-s3/factory-reset#factory-reset-and-bootloader-repair-3107941)
   first.
6. Wait for `CIRCUITPY`, then deploy only after the script verifies
   `Board ID:adafruit_matrixportal_s3`:

   ```sh
   boards/matrixportal-s3/deploy.sh deploy
   cp boards/matrixportal-s3/settings.toml.example /Volumes/CIRCUITPY/settings.toml
   # edit settings.toml: fill WiFi credentials; MATRIX_LED_SERVER is optional
   scripts/sync-gifs.sh
   diskutil unmount /Volumes/CIRCUITPY
   # press RESET once
   ```

`boards/matrixportal-s3/code.py` is a separate 64×64 build. It uses the S3's native
`wifi.radio`/`socketpool`, an 8,192-byte RGB565 frame, all five HUB75 address
lines, and a 3MB per-GIF cap. `boards/matrixportal-m4/code.py` remains the measured M4 build
with ESP32SPI/NINA, a 4,096-byte frame and its 700KB cap.

The S3 cannot expose CIRCUITPY mass storage, a console CDC port and a data CDC
port together: that exceeds its USB endpoint limit and CircuitPython enters
safe mode. Its `boot.py` therefore keeps CIRCUITPY and the streaming data port
but disables the serial console, HID and MIDI. The M4 retains both CDC ports.

### The S3 console lives on the web workflow

With no console CDC port, `print()` output has nowhere to go over USB, so the
S3 relies on CircuitPython's web workflow. `settings.toml` needs
`CIRCUITPY_WEB_API_PASSWORD` alongside the WiFi keys. `boards/matrixportal-s3/s3-console.py`
is the client:

```sh
export S3_HOST=198.51.100.195 S3_WEB_PASSWORD=...     # discover: dns-sd -B _circuitpython._tcp
./boards/matrixportal-s3/s3-console.py --for 11 read               # what is it printing NOW
./boards/matrixportal-s3/s3-console.py read --seconds 4            # what did it print just now
./boards/matrixportal-s3/s3-console.py eval "print(microcontroller.nvm[2])"
./boards/matrixportal-s3/s3-console.py reset                       # reboot, no RESET press
```

`boards/matrixportal-s3/deploy.sh restart` execs that same `reset`. Four behaviours of this
console cost real debugging time on 2026-09-02 and are worth knowing before
using it:

- **`--seconds` cannot observe periodic output.** It ends a read on N seconds
  of *silence*, but the board prints `gif:`/`rx:` every 5 s: any window under
  5 s returns empty, any window over it never returns. Three separate empty
  reads were misread as "the panel is dark" before the pattern was spotted.
  Use **`--for SECONDS`** — a fixed wall-clock capture — to answer "what is
  it printing"; keep `--seconds` for "what did it print just now".
- **One client only.** A client that is killed rather than closed leaves the
  session half-open and every later connection hangs. That looks exactly like
  a dead board or a blank panel — several "the panel must be black"
  conclusions here were really just blocked sockets. The tool now checks the
  plain-HTTP `/cp/version.json` first, so an unreachable board and an occupied
  serial slot report differently, and it always closes the session.
- **`eval` stops your program.** It sends Ctrl-C to reach the REPL, so
  `code.py` is not running afterwards until `reload` or `reset`. Diagnosing
  with `eval` and then reading the console shows a frozen panel you created.
  A stopped `code.py` also leaves the TCP frame port **unbound** while the web
  workflow keeps answering — so `curl /cp/version.json` succeeding proves the
  board is up, not that your program is running. Check the port:
  `nc -z $S3_HOST 5001`.
- **The prompt eats one keystroke.** After Ctrl-C the firmware prints "Press
  any key to enter the REPL" and swallows the next character, so `import x`
  arrives as `mport x` and fails with a `NameError` that is easy to miss. The
  tool sends a bare CR first. `boards/matrixportal-s3/deploy.sh restart` had its own copy of this
  bug, printed success anyway, and left the board at a stopped REPL; it now
  delegates instead of reimplementing.

`/cp/` is GET-only: there is no HTTP restart route, and writing files over
WiFi is refused with 409 while `boot.py` presents the USB drive. Files go over
USB (`boards/matrixportal-s3/deploy.sh deploy`); only control goes over WiFi.

### A fresh S3 boots to a picture, not to black

`boards/matrixportal-s3/code.py` starts the carousel on the first playable slot when
`nvm[2]` has never been written (a fresh board reads `0xFF`). The M4 build
maps that to slot 0, which is "black = panel off"; on a newly flashed board
that is indistinguishable from a wiring, USB-endpoint or address-line fault,
and it sent this bring-up chasing three non-faults. A *deliberate* black
(`nvm[2]` actually written to 0) is still remembered across power loss, which
is the behaviour that slot exists for.

Verified on hardware: a fresh boot lands on `catalog/gifs-s3/0-particles.gif` and the
console reports `gif: 24.8 fps, worst frame 47 ms, worst gap +52 ms,
1936560 B free` — the 25 fps export rate, with ~1.9 MB free thanks to PSRAM.

### The S3's USB CDC link caps at ~57 KB/s (measured 2026-09-02)

Live USB streaming works on the S3, but not at the M4's rate. Measured on
hardware with `ledwall` reporting `out` fps:

| Frame payload | Device rate | Byte rate |
|---|---|---|
| 8,192 B (64×64) | 7.0 fps | 57.4 KB/s |
| 4,096 B (64×32, discarded on the length check) | 13.9 fps | 57.0 KB/s |

The byte rate is constant across frame size. That is what rules out the panel
blit and the frame geometry: the 4,096-byte case fails the device's length
check and is discarded through the same reads, so it exercises the link
without the blit, and still lands on the same ~57 KB/s. For comparison, the
M4 sustains ~205 KB/s (50 fps at 4 KB/frame) over its own CDC link.

**Two theories tested and rejected**, recorded so they are not retried:

1. *"A nonzero `usb_cdc` timeout is the cost."* In CircuitPython 10.3.0's
   `shared-module/usb_cdc/Serial.c`, a nonzero `timeout` does make every
   `readinto` enter an internal wait loop that runs `RUN_BACKGROUND_TASKS`
   between FIFO reads, and that loop really does return short (its
   `total_num_read < len` condition compares cumulative bytes against a `len`
   it decrements as it goes). All true, and all irrelevant here: deploying
   `ser.timeout = 0`, which skips that loop entirely, left the rate at
   *exactly* 7.0 fps. Reverted.
2. *"One 64-byte packet per 1 ms USB frame."* 64 B/ms ≈ 64 KB/s sits
   seductively close to the measured 57 KB/s. It is a coincidence, and
   matching arithmetic is not evidence — the ceiling holds regardless of how
   the Python read loop is written.

The remaining ceiling is below anything `code.py` controls, in the
ESP32-S3/TinyUSB CDC path in firmware. What this does **not** affect:
GIF playback from flash and server-push mode, which do not carry frames over
USB and run at full speed. Only Mac-tethered live streaming is capped — and
the fix is not to tune the USB path but to leave it: see the TCP transport
below.

### TCP is the S3's fast transport (~30 fps at 64×64, measured 2026-09-02)

The S3 — unlike the M4, whose crippled ESP32SPI co-processor is the whole
reason this project chose USB serial — has native WiFi. The board listens on
`MATRIX_STREAM_PORT` (default 5001) and the bridge connects:

```sh
./run-bridge.sh --panel 64x64 --tcp 198.51.100.195       # or matrixportal-s3.local
uv run ledwall --panel 64x64 --tcp $S3_HOST --test particles --fps 30
```

The board listens rather than dialling out, so the device needs no host
address and mDNS already advertises the board. `--tcp` and `--port` are
different transports and are refused together.

Framing is **identical** to the USB path — the same self-validating 8-byte
header — so `parse_len`/`resync`/`discard` are shared and only the byte
source differs (`src_read` in `boards/matrixportal-s3/code.py`).

Measured device-side, from the board's own `rx N fps` counter, which only
increments after a frame is blitted:

| Path | Frame | Rate | Byte rate |
|---|---|---|---|
| USB CDC | 8,200 B | 7.0 fps | 57 KB/s |
| **TCP, full 64×64 + blit** | 8,200 B | **~30 fps sustained** | **~245 KB/s** |
| TCP, 64×32 (discarded, no blit) | 4,104 B | ~87 fps | 357 KB/s |
| TCP raw probe (no framing, no blit) | 8,192 B buffer | — | 517 KB/s |
| TCP raw probe | 1,024 B buffer | — | 397 KB/s |

Unlike the USB row, the byte rate **changes** with frame size and read-buffer
size, so TCP is not link-limited: what is left is per-read Python overhead
(bigger reads amortise it) plus ~17% for the blit. Reading header and payload
in one buffered read would claw some back; not attempted, because 30 fps at
64×64 already exceeds what Chromatik is asked to produce here and it would
touch the framing path both transports share.

**2026-10-24: ~8 fps for a day, then 30 again — it was the link.** The
board's `status` line now ends with the last `rx N fps (tcp) hdr/body/blit
ms/frame`, its RSSI and its power-management state, which is the instrument
that settled it: `body` (the socket reads) was 110 of 120 ms per 8 KB frame,
identically from the Mac, from the node's own `wlp6s0` and from
`probe_tcp.py` run in place of `code.py` (84 KB/s raw, no framing, no
display) — so not firmware, not the sender, not modem power save (off since
this day: `wifi.PowerManagement.NONE` in `wifi_up`), not the held server
stream. After the panel was repositioned and the WiFi side dropped and
recovered, the same code did 30 fps with `body` at 25 ms. The AP/mesh path
was the whole story. `pm`, `rssi` and that `rx` line stay in `status` because
they are what distinguishes a slow link from slow firmware in one command.

**Measure with the console closed.** An open web-workflow console costs a
large fraction of throughput: the same stream read 13.6 fps device-side with
the console attached and ~36 fps host-side without it. Any throughput number
has to say whether the console was open.

**Lifecycle**, verified on hardware end-to-end:

- The device drops a client after `IDLE_S` (3 s) of silence and hands the
  panel back to the gif carousel, so a paused source costs a reconnect, not a
  restart. The bridge reconnects on its own (1 s retry, giving up after 30 s
  so `run-bridge.sh` can retry).
- One listener serves client after client; dropping a client never costs the
  port (four sequential accepts measured).
- Resetting the board mid-stream reads as
  `dropped (Broken pipe); reconnecting` → `out 0.0 fps | dropped 146` →
  `back (reconnect 1)` → `rx 29.3 fps (tcp)`.

`out` fps counts only frames the sink **delivered**. It used to count
attempts, which let it report a healthy 30 fps at a board that was not
listening at all; see `docs/operations/incident-2026-09-02-matrixportal-s3-bringup.md`.

Socket semantics here are measured, not assumed —
`boards/matrixportal-s3/probe_socket.py` settles them and `src_read` cites the results.
The load-bearing one: an orderly peer close **never returns 0** on this
build, it raises `ENOTCONN` (128) on every call, so the errno is what
distinguishes "idle" from "gone".

### Chromatik streaming (USB or WiFi)

Identify the ports first; `--port` matters once two boards are attached,
because auto-detection assumes the M4's two-CDC layout:

```sh
uv run --with pyserial python -m serial.tools.list_ports -v
```

The S3 exposes exactly one port, described `MatrixPortal S3` and named after
its UID (e.g. `/dev/cu.usbmodem090796C974861`) — that single port *is* the
data channel. The M4 exposes two; its data channel is the second.

Hardware smoke test:

```sh
./run-bridge.sh --panel 64x64 --port /dev/cu.usbmodem<S3-UID>1 \
  --test text --text "S3 OK" --bg sweep --fps 20 --max-duty 0.15
```

`--max-duty` matters on a 64×64 running off USB VBUS: it has twice the M4's
pixel count, so a bright frame draws roughly twice the current
([Power](#power-read-this-before-unplugging)).

Install the second fixture/project without replacing the M4 project:

```sh
integrations/chromatik/sync-chromatik.sh link
integrations/chromatik/sync-chromatik.sh push-s3
```

Open `MatrixPortalS3.lxp` in Chromatik. Its 16×16 fixture stays under
Chromatik Free's 1,000-output-pixel cap and the S3 bridge upscales 4× to
64×64. With Lite+, change both fixture dimensions to 64 for native output.
The tempting 32×32 middle setting is 1,024 pixels and therefore does not fit
the Free cap.

Chromatik never talks to the board. It speaks OPC to the bridge on
`127.0.0.1`, and only the bridge's own hop to the panel is wireless:

```
Chromatik --OPC/TCP 127.0.0.1:7891-- ledwall --TCP :5001 over WiFi-- S3
```

So the wireless run is one flag different - `--tcp <board-ip>` replaces
`--port <serial>`. This is the path 64×64 wants: ~30 fps against USB's 7.

```sh
./run-bridge.sh --panel 64x64 --tcp 198.51.100.195 --opc-port 7891
```

**`--opc-port 7891` is mandatory.** It defaults to 7890 - the M4's port - so
omitting it leaves the S3 fixture connecting to nothing while the bridge sits
there looking healthy. Verified 2026-09-02: 16×16 OPC in, `in 27.0 | out 27.0
| dropped 0` at the bridge, `rx 30.7 fps (tcp)` device-side.

`duty` in the bridge log is **brightness, not CPU** - the frame's mean
subpixel level, a panel-current proxy. A Chromatik pattern of saturated
colour reads ~0.59 where dark text on plasma reads ~0.23; that is the
content, not the upscale. Use `--max-duty` to cap current, not to fix frame
rate.

Both displays can run concurrently. Pin each bridge to its board's transport;
the separate OPC ports match their fixtures:

```sh
./run-bridge.sh --panel 64x32 --port /dev/cu.usbmodem<M4-DATA> --opc-port 7890
./run-bridge.sh --panel 64x64 --tcp <S3-IP> --opc-port 7891
```

**Do not verify this with a particle pattern.** `warm-particles-s3.js` is the
live twin of `catalog/gifs-s3/0-particles.gif`, which is the slot the board boots
into, so a working stream is indistinguishable from flash playback - a
confusion that cost two debugging rounds on 2026-09-02. Ask the device
instead; `rx` versus `gif:` is unambiguous:

```sh
./boards/matrixportal-s3/s3-console.py --for 11 read
```

### Server mode for both panels

One `led-visualsgen` process serves both boards on panel-scoped paths, so the
S3 needs no second instance and no second port:

```sh
uv run visualsgen/server.py --port 8080 --data-dir ./data
```

`MATRIX_LED_SERVER` stays the bare origin on **both** boards
(`http://HOST:8080`); each firmware appends its own `/p/<geometry>/` prefix,
derived from its `WIDTH`/`HEIGHT` so a panel swap cannot leave a board
fetching the other display's loop. The store is one subdirectory per panel
(`data/m4/`, `data/s3/`), and a bake names its target — see
[Server (led-visualsgen)](#server-led-visualsgen).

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

### Power: video is 4x brighter than anything else here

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
inside this repo (its own `.tool-versions`). Nothing is assumed — the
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
uv run ledwall --video clip.mp4 --video-fit cover --video-punch \
    --gif catalog/gifs/5-clip.gif --gif-fps 20 --seconds 4 --gif-colors 64
scripts/sync-gifs.sh
```

Footage has no natural loop, so the tail crossfades into the opening frames
(`--gif-crossfade`, 0.5 s default). Budget first: a single loop is capped at
min(700 KB, reported free − 8 KB), the M4's carousel budget is whatever its own
`X-Flash-Free` report leaves once that cap is reserved, and the playlist uses 1.02 MB
of ~1.34 MB — a 4 s clip at 20 fps/64 colours came out at 40 KB, but real
footage dithers far worse than the synthetic patterns do.

[Server mode](#server-mode-k8s) has the same flash cost *and* cannot bake video
yet: the `led-visualsgen` image ships `ledwall.gen` but no ffmpeg or
yt-dlp binary, so `POST /pattern` has no video source. There is no flash-free
untethered path today — the board's WiFi route is capped at ~10 Hz by the
ESP32SPI constraint in [Why this exists](#why-this-exists), which is why the
bridge streams over USB.

## Untethered mode (GIF on flash)

The board has 2 MB of flash (~1.34 MB usable for GIFs alongside the
weather-display leftovers). Every test pattern exports as a seamless loop; the
playlist in `catalog/gifs/` is what lives on the device (1.02 MB of the budget). The
numeric filename prefixes fix the button order:

| Button order | File | Pattern | Loop | Size |
|---|---|---|---|---|
| 0 | `catalog/gifs/0-particles.gif` | `particles` (no caption) | 6 s exact | 168 KB |
| 1 | `catalog/gifs/1-lastcall-particles.gif` | `text --bg particles` | 6 s exact | 168 KB |
| 2 | `catalog/gifs/2-lastcall-sweep.gif` | `text --bg sweep` | 6 s exact (three 2 s bar sweeps per text cycle) | 106 KB |
| 3 | `catalog/gifs/3-lastcall-plasma.gif` | `text --bg plasma` | 12 s exact (2 text cycles per plasma period) | 392 KB |
| 4 | `catalog/gifs/4-lastcall-fire.gif` | `text --bg fire` | 6 s, 0.5 s crossfade wrap | 208 KB |

`particles` is a drifting swarm on black, in the spirit of the Sparkles channel
in `integrations/chromatik/MatrixPortal.lxp`: warm sparks travel in straight lines with a
perpendicular wobble and a brightness pulse, each glow stretched along its own
direction of travel so the motion reads on the panel. Positions wrap on the
panel torus (a spark leaving the right edge glows back in on the left), and
every motion completes a whole number of cycles per 6 s loop, so the wrap is
bit-exact with no crossfade and no trail buffer.

### Switching patterns with the side buttons

```sh
scripts/sync-gifs.sh          # the S3 only: copy the whole playlist to its /gifs/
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
  pre-carousel firmware.) It is an *index* into the sorted carousel, so a
  server `pull`/`drop` that adds or removes a file sorting ahead of the
  current one leaves the panel on someone else's gif (2026-10-26). A by-name
  fix shipped in 0.16.0–0.16.6 went back out with the rest of that firmware
  (see "Heap fragmentation" below). Until it returns, re-`show` the gif after
  such a change.
- Buttons do nothing while the bridge is streaming — the host owns the picture
  then. The remembered position returns 3 s after the stream stops.
- `scripts/sync-gifs.sh catalog/gifs-s3/0-particles.gif …` syncs a subset to the
  S3. The script refuses to copy more than fits and replaces the previous
  playlist wholesale — and it refuses the M4 outright, whose `/gifs` the server
  owns (Slots tab, `POST /p/m4/gifs`, `DELETE /p/m4/gifs/<name>`; it can also
  list and drop files it did not put there).
- Single-GIF layout still works: with no `/gifs/` directory the carousel is
  black → server → `/play.gif`.

Re-export or roll your own (no device needed):

```sh
uv run ledwall --test particles --gif catalog/gifs/0-particles.gif --gif-colors 32
uv run ledwall --test text --text "LAST CALL" --bg particles \
    --gif catalog/gifs/1-lastcall-particles.gif --gif-colors 32
uv run ledwall --test text --text "LAST CALL" --bg sweep \
    --gif catalog/gifs/2-lastcall-sweep.gif
uv run ledwall --test text --text "LAST CALL" --bg plasma \
    --gif catalog/gifs/3-lastcall-plasma.gif --gif-colors 32
uv run ledwall --test text --text "LAST CALL" --bg fire \
    --gif catalog/gifs/4-lastcall-fire.gif --gif-colors 32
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

## On-board generative effects (fx)

Modality 4, S3 only: the board *computes* the picture instead of playing
or receiving one. Every `/fx/*.py` on flash is a carousel slot after the
gifs (UP/DOWN reach it like any other; the selection persists in nvm), and
needs no Mac, no server and no network. Added 2026-10-23. Three effects so
far, all built dark because these LEDs are bright — black floor, light
only on sparse moving structure:

| Module | What | Grid | Measured |
|---|---|---|---|
| `gray_scott.py` | reaction-diffusion, crawling/splitting spots | 32×32 ×2 | 20 fps (target 20) |
| `ripples.py` | raindrop rings + slow travelling waves on black water, slope-lit | 64×64 | 13 fps |
| `aurora.py` | green→teal→violet curtains swaying low over black | 64×64 | 11 fps |

```sh
# USB attached (Mac owns the flash):
mkdir -p /Volumes/CIRCUITPY/fx && cp fx/*.py /Volumes/CIRCUITPY/fx/ && sync
# wall power (board owns the flash): over WiFi, with byte-for-byte readback
export S3_HOST=198.51.100.195 S3_WEB_PASSWORD=…
boards/matrixportal-s3/deploy.sh push                        # code.py + fx/*.py
boards/matrixportal-s3/deploy.sh push fx/aurora.py # one file
```

`code.py` auto-reloads on either write. The two paths are exclusive by the
flash-ownership rule: `push` with the cable in gets HTTP 409 and says so.

### Switching remotely: the control port, and the server relay

Two paths, one grammar. On the LAN, `code.py` listens on TCP
`MATRIX_CTL_PORT` (default **5002**) and takes one text line per connection:

```sh
echo list       | nc 198.51.100.195 5002   # ok 0:black 1:server 2:0-particles … 7:aurora *8:gray_scott 9:ripples
echo fx aurora  | nc 198.51.100.195 5002   # ok 7 aurora
echo next       | nc 198.51.100.195 5002   # also: prev | slot N | gif NAME | black | server | status
```

`*` marks the current slot. The port is polled once per frame exactly like
the frame port (`ctl_poll` beside `tcp_ready`), a connected client can hold
a frame for at most `CTL_TIMEOUT_S` (0.5 s), the choice goes to nvm like a
button press, and nothing is written to flash. Stream bytes still preempt
it.

From anywhere else — the web UI, hermes, a phone off the LAN — the same
words ride the led-visualsgen stream (server 0.4.0, 2026-10-23):

```sh
curl -X POST http://192.0.2.159:8080/p/s3/ctl -d '{"cmd":"fx aurora"}'
# 202 {"panel":"s3","queued":"fx aurora","streams":1}
# 409 when the board holds no stream (off, on USB, or mid-reconnect)
```

The board reports its carousel on every `/stream` connect (`X-Slots:
black:0:black server:1:server gif:2:rain *fx:7:aurora …`), the UI draws
one button per slot from `/status`, a click becomes a `CTL fx aurora` line
on the held stream, `stream_line` hands it to the same `ctl_apply()` the
port uses, the carousel moves, and the board drops the stream so its
reconnect re-reports with the new `*`. Wall power only, like everything on
the stream: on USB the board's server mode is off and the UI's row says so
with the 409. The port stays the right tool with the cable in.

### Knobs: tuning a running effect

Each effect declares what it wants on a slider — `KNOBS = {KEY: (min,
max, step, scope, help)}` over its module globals, see
[`fx/README.md`](fx/README.md) — and nothing else knows anything about
it: the board, the server, the simulator and the UI all read that one
dict, so a new effect with a `KNOBS` block gets its sliders for free.

```sh
echo "set aurora PEAK 220"  | nc 198.51.100.195 5002   # ok set aurora PEAK 220
echo "set ripples RAIN 2.5" | nc 198.51.100.195 5002   # ok … (applies when it runs)
echo "knobs"                | nc 198.51.100.195 5002   # ok aurora PEAK=220 GAMMA=1.6 …
echo "unset aurora"         | nc 198.51.100.195 5002   # back to the module's defaults
```

`scope` says what a change costs the board: `frame` globals are read every
frame (nothing to do), `palette` ones re-run `palette()` on the live
Palette, `start` ones rebuild the state. Overrides are sticky until reboot
(`fx_knobs` in `code.py`; re-applied each time the slot opens) and ride
the next `/stream` connect as `X-Knobs: aurora.PEAK=220 …`, so the server's
mirror follows the board, not the last click. Over HTTP (server 0.5.0):

```sh
curl http://192.0.2.159:8080/fx                       # every effect's schema, in slider order
curl -X POST http://192.0.2.159:8080/p/s3/knob -d '{"fx":"aurora","knob":"PEAK","value":203}'
# 202 {"fx":"aurora","knob":"PEAK","value":205,"queued":"set aurora PEAK 205",…}
curl -X POST http://192.0.2.159:8080/p/s3/knob -d '{"fx":"aurora","reset":true}'
curl -o a.gif "http://192.0.2.159:8080/fx/aurora/preview.gif?PEAK=255&SPEED=2"
```

The server clamps, snaps to the step and casts before relaying (the
board only clamps and casts — step snapping in float32 produced
`3.000001`), so the `202` reports exactly what the panel runs. The
preview is the numpy simulator rendering 4 s of the effect with those
values, panel-sized; the UI's "tune" button beside each effect opens a
bottom sheet with one slider per knob, the preview above them, and
"Reset to defaults".

### Shows: one verb, with evidence

Everything above — slots, effects, knobs, bakes — collapses into two calls
for anyone driving the panels from outside (hermes, `ledp`, a shortcut on a
phone): **`GET /p/<panel>/shows`** lists what that panel can show right
now, **`POST /p/<panel>/show`** puts one of them up and waits for the board
to prove it.

```sh
curl -s $S/p/s3/shows | jq '.shows[] | {kind, name, current}'
curl -s -X POST $S/p/s3/show -d '{"kind":"fx","name":"aurora","knobs":{"PEAK":120,"SPEED":0.6}}'
# 200 {"landed": true, "queued": ["set aurora PEAK 120","set aurora SPEED 0.6","fx aurora"],
#      "evidence": {"waited_s": 1.8, "current": {"kind":"fx","name":"aurora",…}, …}}
curl -s -X POST $S/p/m4/show -d '{"kind":"pattern","name":"text","knobs":{"text":"hi","bg":"sweep"}}'
# 200 {"landed": true, "etag": "…", "evidence": {"fetched": {"etag": "…", "at": "…"}, …}}
```

The list is the board's own report (`X-Slots`) joined with what the server
knows — `fx/`'s `KNOBS` schema and the current overrides for each effect,
the baked loop's etag, every bake pattern with its parameters as knobs —
so a panel that has never reported (the M4) lists just `server` and the
patterns, which is exactly what it can be asked for.

"Landed" is never a timer. For the slot kinds it is the board acting on the
`CTL` line, dropping its stream and reconnecting with `*` on the requested
slot; for a `pattern` it is the device's `200` on the new etag. Without
that within `wait` seconds the answer is a `202` with a `note` — the
command was sent, the proof hasn't arrived, poll `/status` (`current`,
`fetched`). A `409` means no board holds the stream (off, on USB). Presets
(`PUT /presets/<name>` with the same body) make "the calm one" a single
`{"preset": "calm evening"}`; the knob sheet saves them, each card lists
them. Step 6 adds the catalog's GIFs as a `catalog` kind, step 7 live
streaming as `stream` — the verb stays the same.

### Scenes: a slideshow of shows

A **scene** is a named, ordered list of steps, each a `/show` spec plus the
seconds to hold it, run by one thread per panel that drives the *same*
`run_show()` the API does — so a slideshow inherits landing evidence, knob
coercion and every refusal the show path already knows, and there is no second
way into a panel.

```sh
curl -X PUT $S/scenes/evening -d '{"steps":[
  {"kind":"fx","name":"aurora","knobs":{"PEAK":120},"seconds":600},
  {"kind":"live","name":"caustics","seconds":900},
  {"kind":"stream","name":"fx:ripples","seconds":600}],"loop":true,"shuffle":false}'
curl -X POST $S/p/s3/scene -d '{"scene":"evening"}'
curl -X POST $S/p/s3/scene -d '{"next":true}'     # also pause/resume/previous/stop
```

`GET /p/<panel>/status` grows a `scene` key — `{name, step, of, playing, loop,
shuffle, current: {kind,name,seconds}, next_at, last_error}`, `null` when
nothing is running. `step` is **1-based and names what is on the panel**, never
what is coming, because it is printed next to a picture someone can see.

Four behaviours, each a decision rather than a default:

- **Bakes are rationed, because flash wear is real and this is exactly where it
  bites.** Switching an `fx`/`gif`/`black` slot costs one byte of NVM, and only
  when the index changes; `live`/`stream` steps write nothing at all. A
  `pattern` or `catalog` step makes the board download the bake and write
  100–700 KB to its own flash **every time it comes round**. So a baked step is
  held for `bake_min_seconds` (300) against 5 for everything else, and a scene
  may hold at most **one** — revisiting the same baked GIF is free (the board
  still has it as `/server.gif`), but a second one means both are re-downloaded
  and rewritten on every lap, forever. Over the limits, `PUT /scenes/<name>` is
  a `400` that explains the arithmetic; `GET /scenes` advertises them under
  `limits` so the UI can refuse before the round trip.
- **A manual show or knob cancels the scene.** A slideshow that takes the panel
  back forty seconds after you chose something is the behaviour everyone hates
  in televisions. Cancelling leaves whatever is on the panel exactly where it
  is: stopping a scene is not a command to the board.
- **A step that will not land does not stop the show.** The error goes to
  `scene.last_error` (with `last_error_at`, and it is **not** cleared by the
  next step that works — a failure that erases itself on the following success
  is a failure nobody can see), the step gets `SCENE_ERROR_HOLD_S` (5 s)
  instead of its dwell, and the next one runs. A slideshow that halts on one
  dead script is worse than one that limps. The 5 s is not arbitrary: at 1 s
  the first real scene machine-gunned through every step while the board was
  merely reconnecting after a rollout.
- **It survives a restart.** The scene and position persist to
  `$DATA_DIR/<panel>/scene.json`, so a pod rollout resumes the wall instead of
  dropping it to whatever is on flash (measured: step 2 before a restart, back
  up and running after it).

Deliberately absent: **transitions**. A crossfade is only possible between
things the *server* renders; there is no way to fade from a flash GIF to a live
script, because the board owns one and the server owns the other. Faking it
through a black step is worse than a clean cut. Also absent: **schedules**
("start `evening` at sunset") — that belongs on top of scenes, not inside them,
and is one cron away once this exists.

### Live content: streams, effects on the server, live scripts

Everything above either lives on the board (effects, flash GIFs) or is a
**baked GIF** the board downloads and writes to flash — which is why the
HARD RULE says never rebake changing content. Live content is the third
way and the answer to "I want a clock / a ticker / something that follows
the real world": the **server renders frames and streams them** to the
S3's TCP frame port (`:5001`, the same port Chromatik uses from the Mac).
Nothing is written to flash, ever; the board shows what arrives and hands
the panel back 3 s after the last frame.

```
/show {kind: stream|live, name, knobs}
        │
        ▼
  Streamer (one thread per panel, visualsgen/server.py)
        │   paces at knobs.fps, dims by knobs.cap, packs RGB565 + header, TcpSink → board :5001
        │
        ├─ PatternSource   ledwall.gen renderers    stream  plasma|sweep|fire|particles|text
        ├─ FxSource        fx/*.py under fxsim      stream  fx:aurora|fx:ripples|fx:gray_scott   (every KNOB live)
        └─ ScriptSource    live/*.py in a worker    live    clock|ticker|<anything hermes writes>
                            ↑ ledwall/live.py, pipes: {"set": …} / {"frame": t} in, raw RGB out
```

Three sources, one surface (`ledwall/live.py`): a knob schema, `set()`
applied while running, `frame(t)`, `close()`. The Streamer owns pacing and
brightness; **posting the same show again applies knobs in place**, and
`POST /knob {"live": "ticker", "knob": "MESSAGE", "value": "DINNER"}` changes
one knob without a restart — so a message, a speed, a colour move under
the hand (UI sliders, hermes, curl) with no black gap.

| source | what it is for | where the code lives | adding one |
|---|---|---|---|
| `stream` *pattern* | the five generators, live instead of baked; `text`/`bg` are knobs | `ledwall/gen/patterns.py` | a new generator = `PATTERNS` + `make_test_renderer` |
| `stream fx:<name>` | an on-board effect rendered on the server: no allocation budget, full rate, a place to try an effect before it goes to the board | `fx/*.py` via `ledwall/fxsim.py` | drop a file in `fx/` (contract: `fx/README.md`); it appears in both places |
| `live <id>` | **anything else** — clocks, countdowns, tickers, "what's playing", data pushed in through `str` knobs | `live/*.py` (seed) and `$DATA_DIR/live/` (user) via `ledwall/live.py` | `PUT /live/<id>.py` (hermes does this) or a file in `live/` (contract: `live/README.md`) |

Why a worker process for scripts: a live script is arbitrary Python
someone just wrote, possibly an agent. It gets its own interpreter, 8 s to
start and 2 s per frame; past that it is killed and the stream ends with
the traceback in `status.stream.traceback`. `PUT` runs the script once
(import, `start`, frame 0) and answers `422` with the traceback instead of
listing something that cannot render — that is the author's fix loop.

What the UI shows: the **Live** tab — patterns, effects on the server,
scripts — each with **tune** (text fields for `str` knobs, selects for
`enum`, sliders for numbers), "show on the S3" when it isn't running,
live updates when it is, and "Add a live script (.py)" with the traceback
shown on a 422. The panel caption reads "ticker — live script · 8 fps".

**Each visual carries its own explanation** (0.8.3). A module docstring is
read as two things: its **first line** is the caption under the picture, and
**everything after it** is the author's notes — markdown, returned as `notes`
by `GET /fx`, `GET /live` and `/p/<panel>/shows`, and shown in the tune sheet
behind a *how it works* disclosure (a disclosure, not a second dialog: a
dialog over a bottom sheet stacks two scrims on a phone and buries the knobs
you opened it for). Headings, bullets, fenced code and inline
`code`/`**bold**`/`*italic*` render; everything is built as DOM text nodes, so
a docstring can never inject markup. The point is posterity: whoever writes a
visual — a person or hermes, which is told to do this by the skill and by
`/docs/live` — explains the maths, what each knob does to the picture, and
what was tried, *inside the file*, where it cannot drift from the code or get
lost. The existing effects already read this way (`aurora.py`'s notes end with
why v1 came out black).

**Pushing an effect onto the board** (0.8.4). A live script dies with its
stream; an effect lives on the board's flash and keeps playing with this
server deleted. `PUT /fx/<name>.py` closes the gap that left on-board effects
undeliverable from outside the repo: it validates the module under the
simulator — the fx contract plus the rules `tests/test_fx.py` pins (import,
`SIZE` dividing 64, `palette`/`start`, `KNOBS` shape, frame shape and dtype,
mean luminance 1..85, peak ≥ 64, ≥ 90 % of frames moving, a true-black palette
entry, every knob rendering at both ends of its slider) — and then writes it to
the board over CircuitPython's **web workflow**, reads it back byte for byte,
and only then records it on the PVC. The board needs nothing: `build_slots()`
re-scans `/fx` on every carousel lap, so the effect becomes a slot within
seconds. `422` names the broken rule; `502` means the board refused (USB has
the disk, most likely) and nothing was recorded.

What the gate *cannot* check is the allocation budget, because numpy allocates
a temporary for every operation and so the simulator cannot see what ulab would
do. The board is the only honest test, and it contains its own failure:
`run_fx` drops an effect that raises and unloads the module, like an
undecodable gif. The board's password is per panel
(`WEB_PASSWORD_<ID>`, the `led-board-web` Secret, created out of band and
**never in git**); without it this one endpoint answers `503` and everything
else is unaffected — an effect push is the only thing in this system that
writes to hardware, so it fails closed.

**Where what hermes writes ends up** (0.8.6). An effect or a script authored
through the API lives on the PVC and, for effects, on the board's flash —
neither of which is a record: an image rebuild reverts to the seed sets, a
reflash wipes the board, and no diff exists of what the agent changed between
attempts. So the server **mirrors the authored files into this repo**: `fx/*.py`,
`live/*.py` and `catalog/incoming/*` (sources always; a GIF only for a piece
with no generator script, because git keeps every version of a blob forever),
pushed to the `fx-inbox` branch with **one pull request left open** against
`main`. That PR is the review surface: merge to adopt something as a seed,
close it to reject an experiment — the artefact keeps running on the panel
either way, since rejecting only declines to adopt it. `POST /mirror
{"reset": true}` then points the branch back at `main`. A visual deleted at the
source is **deleted on the branch too** (0.8.8): a pull request claiming a visual
exists after the server dropped it is a lie about the thing under review. Only
paths under the mirrored prefixes are ever pruned — the rest of the repository
on that branch is not the mirror's to touch.

Three deliberate properties. It is **debounced** (`MIRROR_DEBOUNCE_S`, 300 s):
an author's 422-fix-422 loop collapses into one commit of the version that
survived, and a flash write never waits on GitHub. It writes **one commit per
batch** through the git data API (blobs, tree with `base_tree`, commit, ref) —
no `git` binary in the image, no working copy on the PVC, and it re-reads the
head immediately before the ref update so it can never clobber a commit pushed
from the laptop. And the client enforces a **path allowlist** (`fx/`, `live/`,
`catalog/incoming/`) before the first socket call, so no bug or confused agent
can write `visualsgen/`, `boards/` or `.github/` into the repo this code came
from. Token: a fine-grained PAT on this repo only (Contents + Pull requests),
`GIT_MIRROR_TOKEN` from a sops-managed Secret; absent, mirroring is off and
everything else is unaffected.

Limits to know: S3 only (the M4 has no frame port); the pod needs its
Multus leg onto the boards' WiFi (homelab `values/microk8s.yaml`,
`STREAM_HOST_S3`); the board takes ~8 fps on today's WiFi path (§0b in
`TODO.md`), so design for ambient motion, not video; the pod has no
internet — data reaches a script only through knobs, which is deliberate
(hermes is the thing with the internet, and it pushes).

```sh
uv run python -m ledwall.live live/clock.py --gif /tmp/c.gif      # run a script the way the server does
curl -T my.py -H 'Content-Type: text/x-python' $S/live/my.py       # 200 {knobs,…} or 422 {traceback}
curl -X POST $S/p/s3/show -d '{"kind":"live","name":"my","knobs":{"fps":10}}'
curl -X POST $S/p/s3/knob -d '{"live":"my","knob":"MESSAGE","value":"hi"}'
curl -X POST $S/p/s3/show -d '{"kind":"stream","name":"fx:aurora","knobs":{"PEAK":255,"SPEED":2}}'
curl -X POST $S/p/s3/show -d '{"kind":"stream","name":"stop"}'
```

### Module contract

`fx/gray_scott.py` is the reference. `code.py`'s `open_fx` imports
the module, builds a `displayio.Palette(256)` through `palette(pal)`, a
`SIZE × SIZE` 8-bit `Bitmap`, and a `Group(scale=WIDTH // SIZE)`; `run_fx`
then calls `start(SIZE).frame()` once per frame and `bitmaptools.arrayblit`s
the returned `(SIZE, SIZE)` uint8 ndarray of palette indices into the bitmap.
Colourising and scaling happen in C (`display.refresh`, ~12 ms for a dirty
64×64), so **the ulab step is the whole frame budget**. `FPS` paces the loop;
`0` runs flat out. `SIZE` must divide 64. An effect that fails to import or
raises mid-run is dropped from the lap like an undecodable gif, and the
module is unloaded (`sys.modules` + `gc.collect()`) when the slot ends.

### Simulating off-board

`ledwall/fxsim.py` runs the same modules under CPython + numpy: `ulab.numpy`
becomes a forwarding module (with ulab's `np.float` = float32 and friends),
`displayio.Palette` a 256×3 array, and the module's `time` a virtual clock
that advances 1/FPS per frame so a 10,000 fps simulation still animates at
board speed and seeded runs reproduce exactly.

```sh
uv run python -m ledwall.fxsim                       # every effect: luminance, peak, motion
uv run python -m ledwall.fxsim aurora --gif /tmp/a.gif --frames 300
uv run pytest                                        # tests/test_fx.py: the contract above, per effect
```

This is how aurora v1's black panel was diagnosed (mean luminance 0.4/255 —
a floor squared twice) and how a new effect should be tuned before it
goes anywhere near the board. It proves imports, shapes, dtypes, palette
ranges, darkness and motion; it cannot see the allocation rules or the
frame time, which only the board measures (next table).

### What the board can afford (measured 2026-10-23)

| ulab op, float32 | 32×32 (1,024) | 64×64 (4,096) |
|---|---|---|
| elementwise `+`/`*`, allocating | 0.85 ms | 3–5 ms |
| elementwise `+=`/`*=`, in place, on views | ~1 ms | ~1.5 ms |
| 5-point Laplacian via slices | — | 31 ms (`np.roll` version: 50 ms) |
| Gray-Scott step, allocating | 25 ms | 153 ms |
| Gray-Scott step, in place | 22 ms | — |
| `x[:] = ndarray` (ulab copies the RHS first) | 4 KB alloc | **250–340 ms** |
| `np.clip(S, 0, 255)` (16 KB result) | 4.4 ms | **300–400 ms** |
| cosine palette → RGB565 pack in ulab | — | 228 ms (never do this; use a Palette) |
| `uint8[:] = float_array` (dtype conversion) | — | 8 ms |
| `bitmaptools.arrayblit` | 0.4 ms | 1.6 ms |
| `display.refresh`, dirty, through `Group(scale)` | 12 ms | 12 ms |

Two consequences:

- **32×32 ×2 when the physics is heavy, 64×64 when it is light.** Gray-Scott
  (two Laplacians a step) runs at 20 fps only at 32; the wave equation and
  the separable aurora fit at native 64.
- **The hot loop must not allocate anything large.** The *same* 22 ms
  step measured 82 ms inside `code.py` (and 101 ms in a REPL seeded with
  2,000 live objects): `a + b` allocates a fresh array, and MicroPython's
  allocator scans its allocation table past every live and dead block ahead
  of the free run, so the cost of each ulab op depends on heap history, not
  on the math — and at 16 KB (one 64×64 float array) a single allocation
  was the whole 300 ms frame of `ripples.py`'s first version (1.3 fps).
  Three false leads were measured and rejected on the way to that: float32
  denormals (tiny × tiny costs the same as normal × normal), PSRAM vs SRAM
  placement (all arrays live in PSRAM; speed still varied 3×), and
  per-frame `gc.collect()` (1 ms on an empty heap, **40 ms** with code.py's
  live objects). The rules that came out, all in `ripples.py`'s docstring:
  in-place operators (`+=`, `-=`, `*=`, `**=`) on scratch arrays allocated
  once in `start()`, applied to views too (`Li += a[2:, 1:-1]`); **no
  ndarray on the right of a slice assignment** — `T[:] = a` copies, write
  `T *= 0.0; T += a`; no `np.clip` — clamp with in-place math (ripples uses
  `s/√(1+s²)` via `**= -0.5`) or bound the field by construction (aurora);
  scalar fills `S[:] = 0.0` and dtype conversions `idx[:] = S` are fine but
  the conversion **range-checks** rather than wraps. Small allocations
  (64-float rows, slice objects) cost nothing measurable. Also: ndarrays have
  no `<<`/`|`, and `memoryview[:] = ndarray` is unsupported (`tobytes()`
  works). And because a flat-out effect starves the VM's background tasks,
  `run_fx` always sleeps `FX_YIELD_S` (4 ms) a frame — without it the web
  workflow, this board's only console, stopped answering.

### Ideas that fit this budget

Fields with a handful of in-place ops per step: plasma (`sin` of precomputed
coordinate grids, ~20 ms at 32×32), fire (shift + blur + decay), cyclic or
Life-like cellular automata, and palette cycling (rewriting 256 Palette
entries is free motion on top of a slow field). Anything per-particle in
Python is out: 4,096 pixels at ~1 µs per ulab element is the ceiling, and a
Python-level loop is ~100× slower still.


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
| Repo-owned assets in Chromatik | `Scripts/matrix-stream` → `integrations/chromatik/scripts/`, `Images/banana.png` → `images/banana.png`, both symlinks made by `integrations/chromatik/sync-chromatik.sh link` |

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
  is `"Images/banana.png"` via the symlink `integrations/chromatik/sync-chromatik.sh` creates.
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
cp images/banana.png ~/Chromatik/Images/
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
per-pixel code with no Java, no build and no restart. `integrations/chromatik/scripts/` here is
symlinked into Chromatik's script directory, so an edit in this repo is one
`reload` trigger away from the panel:

```sh
ln -sfn "$PWD/integrations/chromatik/scripts" ~/Chromatik/Scripts/matrix-stream
```

```jsonc
// add_channel   {"class":"heronarts.lx.script.ScriptPattern"}
// set_parameter {"path":"…/pattern/1/scriptName","value":"matrix-stream/warm-particles.js"}
// fire_trigger  {"path":"…/pattern/1/reload"}          <- hot reload after every edit
// get_frame     {"bus":"cue","grid":8,"litThreshold":60}
```

`integrations/chromatik/scripts/warm-particles.js` is the worked example: the JS port of `ledwall.gen`'s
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
`visuals`, homelab gitops) bakes a GIF loop per panel in the cluster and each
board fetches its own over WiFi — no Mac, no bridge, no cable except power.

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
| Mac attached (USB data) | the host — `scripts/sync-gifs.sh`, `cp code.py` work | live stream when the bridge runs, otherwise `/gifs/` playlist | **off** for the whole session (one `srv:` line says so) |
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

How the link works: the board holds
`GET {MATRIX_LED_SERVER}/p/<geometry>/stream` open with
`If-None-Match` from `/server.etag`. The server answers `PING` every 25 s
(liveness), `NEW <etag>` the instant a bake publishes (immediately on connect
if the cached etag is already stale), and `BYE` at its 10-minute cap, after
which the board reconnects (~350-450 ms, the only blocking step). A `NEW`
triggers one conditional `GET /p/<geometry>/current.gif`: the `200` is streamed to
`/server.gif.tmp` 1 KB at a time (never buffered whole — the board has 192 KB
of RAM), checked for a `GIF87a`/`GIF89a` magic and for `Content-Length`
agreement, capped at that panel's budget (700 KB on the M4, 3 MB on the S3),
then renamed over `/server.gif` and the new etag
persisted. Anything that does not add up deletes the temp file and leaves the
previous loop playing.

Artifacts the device writes, all outside `/gifs/` so `scripts/sync-gifs.sh` and the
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
so re-baking a *deterministic* pattern produces the same etag and writes
nothing; and failed or truncated downloads are discarded at the tmp file
without touching the current loop. If live-ish data on the panel is ever
wanted, that is a streaming-mode or long-refresh design conversation — not a
fast rebake cron. (The hermes-side `led-display` skill carries the same
prohibition.)

**Which patterns are actually deterministic** — measured 2026-09-02 by baking
each twice at 64×32 and comparing etags:

| pattern | rebake |
|---|---|
| `particles`, `plasma`, `sweep`, `text` | same etag → `304`, no flash write |
| **`fire`** | **new etag every time → a flash erase every time** |

`particles` seeds its RNG (`np.random.default_rng(7)` in `ledwall/gen/patterns.py`); the
fire renderer calls `default_rng()` unseeded (same file) and so draws
fresh entropy per bake. So the "identical rebake is free" escape hatch does
**not** cover `fire`: a cron re-baking `fire` on an interval wears flash at
the full rate even though the *request* never changes, which is the exact
failure the rule above exists to prevent. Seeding line 418 would close the
gap at the cost of every `fire` render looking the same on the USB path too —
deliberately not changed here.

`boot.py` deliberately does *not* do the read-write remount: CircuitPython
starts its USB stack after `boot.py` runs, so `supervisor.runtime.usb_connected`
is `False` there on every boot and remounting would take CIRCUITPY away from
the Mac permanently. `code.py` does it on the first stream service instead,
when enumeration has settled (`flash_writable()`).

## Server (led-visualsgen)

How a visual travels from generation (hermes, the web UI, the API) through
the library, the boards' flash and presets to an Apple Home input:
[docs/visual-lifecycle.md](docs/visual-lifecycle.md).

`visualsgen/server.py` is the cluster half of [server mode](#server-mode-k8s): a
stdlib HTTP service that bakes GIF loops on demand for **both** panels and
hands each board its own. It **imports** the bridge rather than reimplementing
it — `sys.path` insert of `../bridge`, then `bridge.export_gif` — so there is
exactly one copy of the generators and their exact-loop math.

The cheap proof of that, and its one honest caveat — a `particles` bake for
`m4`, measured 2026-09-03 with pillow 12.3.0 and numpy 2.5.2 on both sides:

| Where | bytes | file md5 |
|---|---|---|
| `ledwall` direct, this Mac (arm64 darwin) | 172 372 | `0d02e4db…` |
| `server.py`, this Mac (arm64 darwin) | 172 372 | `0d02e4db…` |
| shipped `catalog/gifs/0-particles.gif` | 172 372 | `0d02e4db…` |
| **the cluster image (amd64 linux)** | **172 374** | `e760d817…` |

So on one architecture the server's bake is byte-identical to the shipped GIF
— the generators really are shared, not copied. Across architectures it drifts
**2 bytes**, first diverging at offset 148906, deep in the frame data: the
particle sim's floating-point rounding differs between arm64 and x86-64, which
shifts LZW output slightly. Same pillow, same numpy, same parameters; the
0.2.0 and 0.3.0 images produce identical bytes, so this is not a regression and
has been true since 0.1.x.

What this does **not** touch is [flash wear](#flash-wear--the-pattern-to-avoid):
that rule needs determinism *within one server*, and re-baking `particles`
twice in the cluster image returns the same etag both times (verified
2026-09-03), so the board still sees a `304` and writes nothing.

| id | board | geometry | cap | device routes |
|---|---|---|---|---|
| `m4` | MatrixPortal **M4** | 64×32 | 700 KB (largest single loop; also the reserve the slot budget keeps free) | `/p/m4/current.gif`, `/p/m4/stream` |
| `s3` | MatrixPortal **S3** | 64×64 | 3 MB (8 MB flash, own store) | `/p/s3/current.gif`, `/p/s3/stream` |

Aliases resolve both in the path and in `targets`, case- and
separator-insensitively (`Big-Screen`, `the big screen`, `BIG_SCREEN`):

- `m4` ← `64x32`, `big`, `big screen`, `big display`, `old`, `old screen`, `old display`, `wall`
- `s3` ← `64x64`, `small`, `small screen`, `small display`, `new`, `new screen`, `new display`

`big` being the 64×32 board is deliberate: it is the wide panel on the wall,
while the S3 drives a 160×160 mm P2.5 square. The mapping is about physical
size, not pixel count — where the S3's 4096 is the bigger number.

**One pod, not one per panel**, and that is forced by the network rather than
taste: the boards have no DNS and no UI to re-point, so their URL is a pinned
MetalLB VIP, and `192.0.2.159` was the *last free address* in
`local-addresspool` (150-159, audited live 2026-08-16). There is no second VIP
to give a second Deployment, so both panels are served from one address on
panel-scoped paths, out of one PVC with a subdirectory each. One lock
serializes every bake across both: geometry is a per-panel
`ledwall.geometry.Geometry` object (no process-global state), but a bake is
CPU-heavy and one render at a time keeps the pod responsive. A `targets:
both` request bakes twice in sequence, ~0.2 s each.

### Who writes to it, and from where

Four writers share one server, and they are not layered — each talks to the
same API directly. Nothing proxies anything else, so a failure in one never
takes the others down:

| Writer | Where it runs | Reaches the server at | Scope |
|---|---|---|---|
| **led-picker** | `hermes` ns, its own Deployment + ingress at `led.example.com` / `led.example.home` | `$VISUALS_API` (cluster DNS) | **`m4` only** — every GIF in its 16-entry catalog has a 64×32 logical screen, and `s3` answers those with `422` |
| **hermes `led-display` skill** | inside the hermes agent | `$VISUALS_API` | either panel, `targets` resolved from the user's words |
| **the built-in web UI** | served by this server at `/` | same origin, `visuals.example.com` / `visuals.example.home` | either panel, per-panel previews and uploads |
| **Home Assistant `ledwall` package** | ns `home-assistant` (homelab `docs/services/home-assistant-ledwall.md`) | cluster DNS `led-visualsgen.visuals.svc.cluster.local:8080` | both panels as Apple Home TVs: power = `black` / last preset, inputs = presets each panel can play without a flash write; only `POST /p/<id>/show`, `GET /status`, `GET /presets` |

And the boards read at `http://192.0.2.159:8080/p/<geometry>/…` — the pinned
VIP, never a hostname. They cannot answer a Cloudflare Access SSO challenge,
so **the ingress is for humans only**; putting a board behind it would blank
the panel at the login redirect. Three doors, one Service.

**led-picker is a curated inventory, this server's UI is raw control.** The
picker holds hand-made art (`disco-ball`, `meteor-shower`, …) in ConfigMaps
with thumbnails and a "what is on the wall now" badge that it resolves by
**hashing the live bytes**, because the etag is a version token and not a
content digest. This server keeps only the *current* GIF per panel and knows
nothing about a library. Neither replaces the other; keeping the catalog out
of the bakery is why the bakery has no database.

Writes are **last-writer-wins per panel**, with no locking between writers: a
picker restore, a hermes bake and a UI upload all just publish, and the newest
one is what the board fetches. That is fine for a wall nobody contends over,
and it is the reason the picker's live badge hashes bytes rather than trusting
what it last sent.

led-picker predates panel scoping and had to be migrated for 0.3.0 — it now
**discovers** the API generation with one `GET /panels` (404 on 0.2.x, cached
60 s) and prefixes `/p/m4` only when the server offers it. That is what lets
the server and the picker deploy in either order without the wall going stale:
hardcoding either shape would have broken one side of the rollout.

> The picker's source lives **only** in the `led-picker-app` ConfigMap, not in
> git — hermes deployed it at runtime through its `k8s-deploy` skill. Anything
> that reinstalls it from a chart will revert the 0.3.0 migration above.

It runs anywhere Python does, cluster or laptop:

```sh
# from the repo root
uv run visualsgen/server.py --port 8080 --data-dir ./data
# deps from pyproject.toml: numpy, pillow, pyserial. pyserial is dead weight
# the server never uses — ledwall.sink.usb imports it at module scope.
```

### API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | The web UI: one card per panel with a live pixel-scaled preview, a **Both / M4 / S3** target selector, the bake form and an upload box. On a card whose board has reported its carousel, an **On-board effects / GIFs on the board** button row switches the board over its held stream (0.4.0). Under each card a one-button power strip (0.15.0) reads **turn off** while the panel is on and **turn on · back to \<what\>** while it is off, naming what the server remembers; it is hidden for a panel the server has never heard from and for a board with no control channel. Self-contained — no external asset of any kind, because the pod's only egress is kube-dns. |
| `GET` | `/panels` | The registry: `{"panels":[{panel,label,width,height,geometry,cap_bytes,aliases}, …]}`, `m4` first. The UI and the hermes skill read it instead of hardcoding the panel list, so a third display is one tuple entry here. |
| `POST` | `/pattern` | Bake `{targets,test,text,bg,seconds,fps,colors}`. **`targets` is required** — `"both"`, an id, an alias, or a list. There is deliberately no default display: a bake with no target is a `400`, which is what stops one landing on the wrong panel. |
| `POST` | `/p/<panel>/pattern` | The same bake for exactly one panel, target from the path. A `targets` field here is a `400` naming the conflict. |
| `PUT` | `/p/<panel>/current.gif` | Upload a ready-made GIF for that panel. Single-panel by construction: one file cannot be 64×32 and 64×64. |
| `GET` | `/p/<panel>/stream` | That panel's push channel. Held open; body is one line per event: `PING` every 25 s, `NEW <etag>` when *that panel's* published loop changes (then close — fetch its `current.gif` and reconnect), `CTL <words>` for each command queued by `POST /p/<panel>/ctl` (0.4.0), `BYE` at the 10-minute cap. `If-None-Match` makes an already-stale client get its `NEW` immediately, so a reconnect after a missed bake degenerates to one poll. The S3 sends `X-Slots` and (0.5.0) `X-Knobs: aurora.PEAK=220 …` on connect — its carousel as `*kind:index:name` words — which is where `/status`'s `slots` comes from. A self-updating board also sends `X-Firmware: "<etag>"` (0.11.1), the `code.py` it installed, which is where `/status`'s `firmware.running` comes from; a board that has never self-updated sends none. `curl -sN $S/p/s3/stream` watches it live. |
| `POST` | `/p/<panel>/ctl` | `{"cmd": "fx aurora"}` — relay one control-port command (the board's `:5002` grammar: `list|status|next|prev|slot N|fx NAME|gif NAME|black|server`) to that panel as a `CTL` line. `202` once queued on a live stream; `409` when no stream is held (board off, on USB — server mode is off there — or mid-reconnect), because a line queued for later would fire at an arbitrary moment. The board resolves names itself, so an unknown effect fails on its console, not here; it then drops the stream and reconnects with a fresh `X-Slots`, which moves the UI's highlight. A peer-close watcher thread per held stream keeps `streams` honest within milliseconds — without it a device reconnect would race its own ghost hold for the queue. |
| `POST` | `/p/<panel>/knob` | `{"fx":"aurora","knob":"PEAK","value":203}` or `{"fx":"aurora","reset":true}` (0.5.0). Validates against the effect's `KNOBS` (unknown fx/knob/non-number → `400`), clamps + snaps to the step + casts, relays `set FX KEY VALUE` / `unset FX` as a `CTL` line (`409` as `/ctl` when no stream is held), and updates `status.knobs` optimistically — the board applies without reconnecting. `202` carries the coerced value. See [Knobs](#knobs-tuning-a-running-effect). |
| `GET` | `/fx` | `{"fx":{"aurora":{"size","fps","doc","knobs":{KEY:{type,default,min,max,step,scope,help}}}}}` — every `fx/*.py`'s declaration, knobs in slider order. Loaded at boot; an invalid `KNOBS` row refuses to start. |
| `GET` | `/fx/<name>/preview.gif?KEY=VALUE…` | 48 frames at 12 fps of the effect rendered by `ledwall.fxsim` with those knob values (omitted = defaults), 64×64. ~150 ms uncached, small LRU keyed by the query; unknown knob `400`, unknown effect `404`. |
| `GET` | `/shows`, `/p/<panel>/shows` | **The one list of what a panel can show** (0.5.0): `{"panel","shows":[{kind,name,current,…}],"presets":{…}}`. Entries come from the board's own `X-Slots` report — `black`, each `gif`, each `fx` (with `doc`, its `KNOBS` schema and the current `values`) — plus `server` (the baked loop: `etag`, `source`) and every bake `pattern` with its parameters as knobs (`text` has `text` (required) and `bg` (enum); all have `seconds`, `fps`, `colors`). A board that has never reported (the M4) lists only `server` and the patterns: those are the only kinds it can be asked for. `/shows` is the two-panel form plus the presets. |
| `GET` | `/examples`, `/p/<panel>/examples` | **How to ask for things**, worked from live state (0.14.0): sections of `{say, call, body, note}` ordered by what they cost — free switches and knob tweaks, then streams, then flash writes. Every name comes from the same `X-Slots` report `/shows` reads, so an example cannot name an effect the board does not carry; a panel that cannot take flash slots gets a section saying so instead of an install that would answer 202 forever. Built for the question "what can I say?", which is a question about live state and not a thing to hardcode in a skill file. |
| `POST` | `/p/<panel>/show` | **One verb for "put this on the panel"** (0.5.0): `{"kind","name","knobs","wait"}` or `{"preset": NAME, "wait"}`. `fx` with `knobs` → `set` lines then `fx NAME` on the stream (sticky on the board); `gif`/`black`/`server` → that command; `pattern` → a bake with `knobs` as the pattern's parameters. Then it waits up to `wait` s (default 8, max 30, 0 = don't) for **landing evidence from the board itself**: for the slot kinds, a fresh `X-Slots` report (the board drops and reconnects after acting) with `*` on the requested slot; for `pattern` and `catalog`, the device's `200` on `current.gif` with the new etag (the request carrying `X-Flash-Free` — browsers don't count) **and**, on a board that reports slots, a fresh report with `*` on `server`: such a board plays the bake only from its server slot, so unless its last report already says `server` the server also queues `server` (`queued: ["server"]`). The line waits for the board's next hold when it holds none (the S3 on a live script, a reconnect, a restart before its first report); a board that holds its stream without ever reporting slots has no control channel and lands on the fetch alone. 0.16.8 added the switch, 0.16.9 the queue-while-away. Before, a fetch on a board left on an effect answered `200 landed` with the panel unchanged. **`200` = landed, with `evidence` `{waited_s, current, fetched, slots_reported_since}`; `202` = sent/baked but no evidence in time, with a `note` saying what to poll.** `400` names the fault (unknown kind, a gif the board didn't report, a bad knob, `text` without text); `409` as `/ctl` when the slot kinds find no stream. Nothing here is ever reported done on a timer. |
| `POST` | `/p/<panel>/power` | **Off and back on, with a memory** (0.15.0): `{"on": true\|false, "wait"}`. `on: false` is the `black` show — same relay, same evidence, same `409` with no stream held — plus the thing it replaced, written to `$DATA_DIR/<panel>/power.json` once black answered `200`/`202` and adopted on load, because off is the one state the panel itself can tell you nothing about. A panel showing a scene remembers `{"scene": NAME}`; anything else remembers the `/show` spec with its knob values. The same capture happens on a plain `POST /p/<panel>/show {"kind":"black"}`, so HomeKit, the web UI and an agent all share one "on". `on: true` sends that back exactly as the equivalent `/show` or `/scene` request would, and answers `resumed` (what it used) and `fallback` (`null`, or why it could not): a panel that is already on answers `200 {"landed": true, "already": true}` and relays nothing; nothing remembered, or a saved target the board or library no longer has (`400`), falls back to `{"kind":"server"}` rather than staying dark. |
| `GET`/`PUT`/`DELETE` | `/presets`, `/presets/<name>` | Named show requests in `$DATA_DIR/presets.json` (0.5.0). `PUT` body = a show spec without `wait` (validated like one; knobs coerced), optionally `"panel"` to pin it to one display — applying a pinned preset to the other panel is a `400`. Names: 1–48 chars of letters, digits, space, `.`, `_`, `-` (URL-encode the space). `POST /p/<panel>/show {"preset": NAME}` applies one; the response carries `preset` beside the usual `landed` evidence. |
| `GET`/`PUT`/`DELETE` | `/scenes`, `/scenes/<name>` | Saved slideshows in `$DATA_DIR/scenes.json` (0.9.0). `PUT` body = `{"steps":[{kind,name,knobs,seconds}, …], "loop", "shuffle"}`; every step is validated as a show spec, so a scene cannot hold anything `/show` would refuse. `GET /scenes` also returns `limits` (`step_min_seconds` 5, `bake_min_seconds` 300, `bake_kinds`, `max_bake_steps` 1, `max_steps` 64) — the flash-wear rules, advertised so a client can refuse before the round trip. |
| `POST` | `/p/<panel>/scene` | Run one: `{"scene": NAME}` or `{"steps": […]}` for an unsaved sequence, plus `{"stop"\|"pause"\|"resume"\|"next"\|"previous": true}`. `409` when steering a panel with no scene running. The runner reports through `status.scene`; a manual `/show` or `/knob` on that panel cancels it. |
| `GET` | `/p/<panel>/now.gif` | **What the panel is showing right now**, as a picture (0.6.0): the simulator's render of the running effect with the board's live knob values, the board's own playlist file for a `gif` slot (the catalog holds the flash sets too), the served loop for `server`, a black frame for `black`. `X-Now: <kind> <name>`; `404` when nothing is known. `status.now.key` changes exactly when this picture would — the UI refetches on that, not on a timer. |
| `GET` | `/info/<kind>/<id>`: `timing`, `attempts` | **How long it took, and how many tries** (0.19.0). `timing`: `{asked_at, first_saved, last_write, writes, first_on_panel, took_s, on_panel_after_s, refined_s, asked_after_first_save}`, derived on each read, not stored. `took_s` = `made.created` − the author's `asked_at`; `on_panel_after_s` = the first showing on any panel (`shown.first`, kept per panel from 0.19.0) − `asked_at`, only for a piece whose first save was recorded before its first showing. A 0.18.0 record shown once is seeded with that showing; one shown more than once gets `first: null`, the first showing being unknown, and no on-panel figure. `refined_s` = first → last write when there was more than one. Any figure whose ends are missing or out of order is `null`; `asked_after_first_save` flags the second case. `null` for presets and scenes. `attempts`: `{before_first, after, last_before_first, last}`, uploads refused with `413`/`422` (`PUT /live/<id>.py`, `/fx/<name>.py`, `/catalog/<id>.gif`, body size included) under a valid name before the first success and since; `400` (a bad name) does not count. Refusals for an id that has never saved are held in memory (bounded, 500 ids) and written only when it first saves. |
| `GET` | `/info/<kind>/<id>`: `shown`, `flash`, `review` | **What happened to it since** (0.18.0), in the same answer as the row below. `shown`: `{times, panels: {<panel>: {since, until, how}}}`, `until: null` = on now. A sampler reads every panel's `now` every 5 s, so the board's own report is the evidence, including its carousel and scene steps; the server slot is credited only with the loop the board holds (its `If-None-Match` or last fetch). A board gone over 60 s counts as dark, a reconnect inside that does not, and in the first 5 min after a server restart a board not yet back closes nothing. Only visuals that still exist are recorded. `flash`: `{writes, bytes, last: {at, panel, bytes}}`: a `200` with `X-Flash-Free` on `current.gif` (never a `304`, never the UI's thumbnails; a board on USB that discards the body still counts), a slot install (the first report listing a slot after the server's `pull`; a refusal naming it in `X-Slot-Error`, or three reports without it, does not count; a raw `pull` sent through `/ctl` is not tracked), an effect push. Both are kept in `provenance.json`, flushed every 30 s and on SIGTERM (which now stops the server, gives in-flight requests 5 s, flushes and exits). `review`: the file's state in the git mirror (`waiting`, `in review` with `pr`, `on the branch`, `adopted` = the same bytes are on `main`, `seed`, `not mirrored`, `unknown` before the first look, `off`), by blob sha against the branch and base trees. The mirror reads them a minute after boot and hourly with `GitMirror.inspect`, which never commits: only a write syncs (a `.mirror-pending` marker carries one across a restart and retries a failed one at the hourly tick), so a reset after a rejected PR stays reset. Also 0.18.0: the author may send `asked_at` (ISO 8601 with a zone, stored as UTC), and a pattern bake's `source` is `pattern:<name>`. |
| `GET`/`PUT` | `/info/<kind>/<id>` | **Where a visual came from** (0.17.0), the ⓘ on every tile in the UI. `kind` is `catalog`, `fx`, `live`, `pattern`, `preset` or `scene`. `GET` returns `made` (what the server saw, kept in `$DATA_DIR/provenance.json`: first and last write, how many writes, and who connected for each. The caller is resolved before the write, by reverse DNS bounded at 1 s: `channel` `agent` when it is a pod in a namespace the server knows by name, e.g. `hermes` → ohmniscient; `web` through the ingress, with the `Host` it routed on, which does not prove Cloudflare, and no client header such as `Cf-Access-*` is trusted; `port-forward` for loopback; `pod`/`network` otherwise; `unknown` when DNS did not answer in time), `declared` (what the author reported; see `PUT`), the build `notes` (the seed catalog's long ones live only here, never in `GET /catalog`), `facts` (asset sizes per panel, frames, fps, loop length, colours, knobs, source size + `source_url`; the spec for a preset, the steps for a scene), `used_by` (presets and scenes that name it, including `gif` ones for a flash slot cut from it; a preset is an Apple Home input). A user piece written before 0.17.0 has `made: null` and a `file_time` (the last write). `PUT` is the author's account, sent after the write that made the thing: any of `agent` (≤ 48), `model`, `asked_on`, `session` (≤ 120), `prompt`, `notes` (≤ 8000); `null` clears one field, and clearing all of them returns `declared` to `null`. Stored apart from `made` because the server cannot check it. `409` for a seed or a built-in, `404` for something not here. Deleting the thing forgets both halves. |
| `GET`/`PUT`/`DELETE` | `/catalog`, `/catalog/<id>`, `/catalog/<id>.gif?panel=`, `/catalog/<id>.py` | **The library every visual lives in** (0.6.0). Two roots, one list: the seed set baked into the image (`catalog/` here — the old led-picker PVC, mirrored once; `origin: seed`, cannot be deleted) and the writable set on the pod's PVC (`$DATA_DIR/catalog/`, `origin: user`), same layout (`registry.json`, `gifs/` 64×32, `gifs-s3/` 64×64, `src/`), a user entry shadowing a seed one by id. `PUT /catalog/<id>.gif` (image/gif, 64×32 → the S3 version is derived by row-doubling, `catalog/make_s3.py`'s method; or 64×64 for an S3-only asset), `PUT /catalog/<id>` `{name, description, tags}`, `PUT /catalog/<id>.py` the generator source. This is how hermes' "generate me a …" ends up in the UI: render, three PUTs, then `POST /p/<panel>/show {"kind":"catalog","name":<id>}` — one flash write, landing on the device fetch and the board's move to its server slot. Entries list per-panel `assets` (no asset = not for that panel); `/shows` carries them with `current` when the served bytes match and the board sits on `server`. |
| `GET`/`POST` | `/p/<panel>/gifs` | **Replace what the board's own carousel plays**, over WiFi. `GET` lists the slots this panel is meant to hold: `{panel, max_files: 12, free_bytes, used_bytes, slots:[{name, bytes, etag, source, at, on_board}], unmanaged:[{name, index, current}]}` — `on_board` compares the manifest against the board's last `X-Slots`, so a slot it has not fetched yet reads as *pending*, not invented, and `unmanaged` (0.16.0) names the gifs that report holds which this server never installed: a USB leftover is eating the same flash, so it is listed rather than hidden (empty list when there are none). `POST` installs one: a name matching `^[a-z0-9][a-z0-9-]{0,23}$` (it is the filename on the board's flash) plus exactly one source — `{"catalog": ID}`, the stored asset at this panel's geometry, or `{"live": ID}` / `{"pattern": NAME}` with `seconds` 2–30, `fps` 2–20, `colors` 8–256 and the source's own `knobs`, **baked here** into a loop whose tail crossfades into its own pre-roll (the board repeats the file forever, so an aperiodic render would hard-cut once a lap). Out-of-range numbers are refused, not clamped. The bytes land in `$DATA_DIR/<panel>/gifs/<name>.gif` with a row in `slots.json`, then `pull <name>` goes down the held stream and the reply waits up to `wait` s (**default 75, max 150** — a ~100 KB body over the mesh, one retry after a short read, the reload a slot write forces and the WiFi association that reload costs; measured worst case 53 s request-to-proof on the M4) for a fresh `X-Slots` naming it: `200` landed, `202` queued. `409` when no stream is held — the file is stored, so the same `POST` once the board is back is all it takes. When the board refuses or loses a pull it says so: its `X-Slot-Error` becomes `evidence.board_said` on the `202` (and `board_said` on `GET /p/<panel>/gifs`), and a reported failure **ends the wait early** — there is nothing left to wait for. Two ceilings, both the board's: a file over that panel's `cap()`, and a manifest whose **sum** would pass the slot budget — the board's reported free space less the 8 KB margin and the cap reserved for a full-size served loop, plus what its own slots already hold — each refused with the arithmetic in the message; a thirteenth slot is a `400`. No raw-GIF upload here on purpose — a slot is something the catalog or the renderer can reproduce. |
| `GET`/`DELETE` | `/p/<panel>/gifs/<name>.gif`, `/p/<panel>/gifs/<name>` | The data plane and the bin for the slots above. `GET …/<name>.gif` is what the board downloads when it is told to pull one: the stored bytes under the manifest's `ETag`, `304` on `If-None-Match`. `DELETE …/<name>` queues `drop <name>`, waits (`?wait=`, same default) for a fresh report *without* the name, then removes the file and the manifest row — `200`/`202` on the same rule, `"managed": true`. A name the manifest never had but the board's report does is dropped the same way (0.16.0), `"managed": false` and nothing touched on the server — the flash is the server's to account for, so the files it did not install are the owner's to delete too. `404` only for a name neither knows. Slot 0 is untouchable either way: black is synthesised by the board, not a file. |
| `GET` | `/pattern/<name>/preview.gif?panel=` | A 2 s / 12 fps bake of a generator at that panel's geometry — the library thumbnail for patterns. First call renders (1–3 s), then cached. |
| `POST` | `/p/<panel>/show {"kind":"stream"}` | **Live frames from the pod** (0.7.0; 0.8.0 adds sources and in-place knobs). `name` is a pattern (`knobs`: `text`, `bg`), **`fx:<effect>`** (the effect run on the server under the simulator — no board budget, all its `KNOBS` live), or `stop`; every stream also has `fps` (1–30) and `cap` (brightness 0.1–1). One thread pulls frames from the source (`ledwall/live.py`) at the panel's geometry and writes RGB565 to the board's TCP frame port (`STREAM_HOST_<ID>:5001`, env; S3 only — the M4 has no frame port; the pod reaches the boards' WiFi through its Multus leg, see homelab `values/microk8s.yaml`). Landed = the board's socket took 10 frames; `409` when nothing listens (board off, on USB). **Posting the same `kind`+`name` again applies the knobs in place** (`updated: true`, no restart); any *other* show stops the stream first because frames on `:5001` preempt every slot. `status.stream` carries `{kind, name, knobs, sent, dropped, fps, connected, error?, traceback?}`; `now` becomes `stream:<name>`. The board hands the panel back 3 s after the last frame. **Nothing here touches the board's flash** — this is where changing content belongs. |
| `POST` | `/p/<panel>/show {"kind":"live"}` | **A live script** (0.8.0): `name` is a script id from `/live`; `knobs` its `KNOBS` plus `fps`/`cap`. The script runs in its own worker process (`python -m ledwall.live --worker`), 8 s to start and 2 s per frame or it is killed; a script that fails answers `422 {error, traceback}` so its author (hermes) can fix it. Same evidence, same in-place knob updates, same `stop` as `stream`. Contract: [`live/README.md`](live/README.md). |
| `POST` | `/p/<panel>/knob {"stream"\|"live": NAME}` | Change one knob on the **running** stream in place — `{"live":"ticker","knob":"MESSAGE","value":"DINNER"}`, `{"stream":"fx:aurora","knob":"PEAK","value":120}`, `fps`/`cap` on any. `202 {value}` coerced; `409` when that is not what is running; `400` unknown knob / bad value. (The `{"fx": …}` form still tunes an effect running *on the board*.) |
| `GET`/`PUT`/`DELETE` | `/live`, `/live/<id>`, `/live/<id>.py`, `/live/<id>/preview.gif?panel=&KNOB=` | The live-script library (0.8.0): seed set baked into the image (`live/` here: `clock`, `ticker`; `origin: seed`, undeletable) plus the writable set on the PVC (`$DATA_DIR/live/`, `origin: user`). `PUT` body = the script (text/x-python, ≤ 256 KB); it is **run once** (import, `start`, frame 0) before it is accepted — `200 {id, doc, knobs, fps, origin}` or `422 {error, traceback}`. `GET /live` lists `{id, origin, doc, knobs, fps}`, each derived from a real run. The preview runs the script for a few seconds with the given knob values. |
| `GET` | `/docs`, `/docs/{fx,live}` | The authoring contracts (`fx/README.md`, `live/README.md`) served as markdown **from the image** (0.8.1). This repo is private and lives on a laptop; anything in the cluster that writes an effect or a live script — hermes, above all — reads the rules from here, and they can never drift from the code that is running. |
| `GET` | `/p/<panel>/current.gif` | The data plane: what that board fetches when its stream says `NEW`. Strong `ETag`, `304` on `If-None-Match`, `404` before that panel's first bake. |
| `GET` | `/status` | `{"panels":{"m4":{…},"s3":{…}}}`. Each entry carries `etag, bytes, seconds, updated_at, source, width, height, geometry, cap_bytes, device, slots, slots_at, streams`; `source` is `pattern`, `upload`, or `unknown` after a restart with no sidecar; `device` is `{flash_free, last_seen}` from that board's `X-Flash-Free` header, or `null` if it has never checked in; `slots` is `[{kind, index, name, current}]` from its last `X-Slots` (null for the M4, which does not send one); `streams` is the number of `/stream` holds right now; `fetched` is `{etag, at}` of the device's last `200` on `current.gif` and `current` the slot its last report marked `*` — the two facts `/show` waits on. `firmware` (0.11.1) is `{running, available, current, reported_at}`: `running` is the ETag the board hands back in `X-Firmware` on every `/stream` connect (the `code.py` it actually installed), `available` the one this image carries. A board that has never self-updated sends no header and reads `running: null, current: false` with a `note` saying so — never assumed up to date. `power` (0.15.0) is `{on, resume}`: `on` is `now.kind != "black"`, or **`null`** when nothing is known (never baked, never reported) — a panel the server cannot see is not one it may call off — and `resume` is the target `POST /p/<panel>/power {"on": true}` would put back, `null` until something turns the panel off. |
| `GET` | `/p/<panel>/status` | Just that panel's entry. |
| `GET` | `/healthz` | `ok`. Constant-time, never touches the disk or the bake lock, so it is safe as a liveness probe during a bake. |
| `GET` | `/current.gif`, `/stream` | Permanent aliases for `m4`'s two device routes — the same bound handlers, not a second implementation. The M4 is on a wall with no OTA path and the firmware in the field predates panel-scoped paths; without these it would fall back to its flash playlist until someone walks over with a USB cable. |
| `POST` | `/p/<panel>/reboot` | **Restart the board's firmware over WiFi** (0.11.1): `{"hard": false}` (default) relays `reload` — `supervisor.reload()`, `code.py` re-run in place, `boot.py` untouched, ~2 s; `{"hard": true}` relays `reboot` — `microcontroller.reset()`, the full power-on path, `boot.py` runs again and the rollback counter is exercised, ~6 s. Same relay as `/ctl`: `409` with no `/stream` held, `400` for a board that reports no slots (firmware older than the control channel — that one needs the RESET button). Then it waits `wait` s (default 30 soft / 45 hard, max 120, 0 = don't) for the board's **own reconnect** — a fresh `X-Slots`, the only thing that proves it booted, since a restart cannot be acknowledged by the board performing it. `200 {landed: true, evidence: {waited_s, slots_reported_since, slots_at}, firmware}`, `202` with a `note` while it may still be booting. |
| `POST` | `/p/<panel>/firmware` | `{"check": true}` (0.11.1) — relay `update` so the board runs its self-update check now instead of at the next hourly one, for the minutes after a rebuild. `202` once queued; **`200` without relaying** when the board already reports this image's ETag (the hourly poll is a conditional GET and cheap, a needless 60 KB download is not); `404` when the image carries no firmware for that panel; `409`/`400` as `/p/<panel>/reboot`. Both answers carry the `firmware` block of `/p/<panel>/status`. |

```sh
S=http://192.0.2.159:8080     # in-cluster: http://led-visualsgen.visuals.svc.cluster.local:8080

# One panel, by alias
curl -X POST $S/pattern -d '{"targets":"the big screen","test":"particles"}'
# {"results": {"m4": {"etag": "\"684d9b2db7678b23757647f4f8d930a5\"", "bytes": 172374, "seconds": 6.0, "source": "pattern:particles"}}}

# Both at once: one render per geometry, M4 first. Measured 2026-09-02.
curl -X POST $S/pattern -d '{"targets":"both","test":"text","text":"LAST CALL","bg":"fire","seconds":4,"fps":20}'
# {"results": {"m4": {…"bytes": 108965…}, "s3": {…"bytes": 127015…}}}

# Partial failure is 207, never a quiet success: at colors=32 a 12 s plasma is
# 412 850 bytes at 64x32 (fits) and 720 523 at 64x64 (does not, if the S3's
# own flash report leaves less than that).
curl -so /dev/null -w '%{http_code}\n' -X POST $S/pattern \
     -d '{"targets":"both","test":"plasma","colors":32}'   # 207

# Path form needs no body target. `fire` is the one non-deterministic
# generator, so its etag and byte count differ on every bake (~250 KB at
# 64x64) — see the determinism table in Flash wear.
curl -X POST $S/p/s3/pattern -d '{"test":"fire"}'
# {"panel": "s3", "etag": "\"9b59ea55…\"", "bytes": 250346, "seconds": 6.0, "source": "pattern:fire"}

et=$(curl -sD- -o loop.gif $S/p/m4/current.gif | awk 'tolower($1)=="etag:"{print $2}' | tr -d '\r')
curl -o /dev/null -w '%{http_code}\n' -H "If-None-Match: $et" $S/p/m4/current.gif   # 304

curl -X PUT $S/p/m4/current.gif --data-binary @loop.gif      # …"source": "upload"
curl $S/status | jq '.panels | map_values({bytes, source, device})'
```

The `etag` in those JSON bodies **includes** its double quotes (it is a strong
ETag); hand it back to `If-None-Match` verbatim.

A `targets: both` bake is **200** only when every panel succeeded. Mixed
outcomes are **207** with per-target results, where a failure carries its own
`{"error", "status"}` — so a 207 must never be reported as a clean success. If
every target fails the same way (both over cap, say) the shared status is
returned instead.

### Limits, defaults, failure modes

- **Size cap = min(that panel's static cap, the board's reported capacity
  − 8 KB)**, enforced on both write paths. Static caps are 700 KB for `m4`
  and 3 MB for `s3`. Each board reports **installable capacity** with every
  stream connect and fetch (`X-Flash-Free` = free flash *plus* the current `/server.gif` — the
  old loop is deleted before downloading when a replacement would not fit
  beside it, so its own size never blocks its successor), and the two reports
  are tracked separately. They survive server restarts via each panel's
  `device.json`. An upload over the cap is `413` at the header stage; a *bake*
  over it is also `413` with the previous loop left untouched — the message
  names which bound won, for which panel, and when that board last reported.
  Before a report exists, the static cap stands alone; the boards also refuse
  oversize transfers locally as a backstop.
- **Slot budget = the board's own report.** What all the carousel files may
  add up to is `X-Flash-Free − 8 KB − that panel's cap` (the cap is held back
  so a full-size served loop always still fits) plus the bytes of the
  manifest rows the board says it is already holding. A slot the board has
  not pulled yet is charged against the room, and a file on the flash the
  server never put there shrinks it automatically — that is what makes the
  figure honest. With no report at all the old answer stands: the cap minus
  the served loop. A slot over the budget is `413` quoting the reported free
  bytes, when they were reported, and the reserve.
- Defaults: `fps` 25, `colors` 32, `bg` plasma, and `seconds` unset meaning
  **one exact loop** (6 s particles/text, 12 s plasma, 2 s sweep; 6 s with a
  crossfade wrap for the aperiodic fire and marquee cases). Same knobs, same
  numbers as `ledwall --gif`; the shipped playlists were baked at
  `colors 32`. The same request costs more bytes at 64×64: `text`/`fire`/4 s
  measured 108 965 on `m4` against 127 015 on `s3`, and a `colors 32` plasma
  412 850 against 720 523 — which is why `s3` gets the larger cap and why a
  `both` bake can succeed on one panel and 413 on the other.
- `422` for anything a board could not play: bad magic, a truncated file, or a
  logical screen that is not *that panel's* geometry — a 64×32 GIF `PUT` to
  `s3` is refused with both sizes named. `400` for bad parameters, including a
  missing `targets` and `{"test":"text"}` with no text — it will not silently
  caption `LAST CALL`.
- `$DATA_DIR` (`/data` in the cluster) holds one subdirectory per panel:
  `m4/current.gif` + `m4/current.json` + `m4/device.json`, plus
  `m4/gifs/<name>.gif` and `m4/slots.json` for the carousel files the board
  pulls, and the same for `s3/`. Every write is tmp-file + `os.replace`, so a
  fetch mid-publish can never see half a GIF, and the etag survives a pod
  restart — a board that reboots with a stored etag still gets its `304`. A
  manifest row whose file did not survive is dropped on startup rather than
  offered: it would only tell the board to pull a `404`. A pre-0.3.0 flat
  layout (`current.gif` at the root) is moved into `m4/` once, on startup, so
  an upgrade does not blank the wall.
- One bake at a time across *both* panels (a single lock, because a render is
  CPU-heavy — geometry itself is a per-panel `Geometry` object and never
  shared), ~0.2 s for a 150-frame loop
  in-cluster. Reads never take that lock, and each panel's held `/stream`s
  wait on their own Condition that only their own publish notifies — verified
  by holding both and baking one: the other stayed silent.
- The web UI remembers **which panel you had selected and which section was
  open on it**, per panel, in `localStorage` under `ledwall.ui.v1` (0.8.2) —
  opening the page lands where you left it instead of on `m4` + GIFs every
  time. Both halves are re-validated against the server on load: an unlisted
  panel falls back to the first one, a section that panel does not have (the
  M4 has no Effects or Live tab) falls back to its first, and unparseable
  storage is ignored. Nothing else in the page is remembered; everything else
  comes from `/status` and `/shows`.

### Build and push

The image is `linux/amd64` — the cluster node (node1) is amd64, so an
Apple Silicon Mac cross-builds it under qemu (podman handles this
transparently; an arm64 build CrashLoops on `exec format error` — 0.1.0 did).
Build from **this** directory,
not from `visualsgen/`: the image needs the `ledwall/` package too.

```sh
cd ledwall
docker build --platform linux/amd64 -f visualsgen/Dockerfile \
  -t registry.example.home/led-visualsgen:0.4.0 .
docker push registry.example.home/led-visualsgen:0.4.0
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
podman build --platform linux/amd64 -f visualsgen/Dockerfile \
  -t registry.example.home/led-visualsgen:0.4.0 .
podman push --tls-verify=false registry.example.home/led-visualsgen:0.4.0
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

### Network topology — three subnets, one of them NATed

Three address ranges, and knowing which is which saves an hour of
misdiagnosis (it cost one on 2026-10-25):

| Range | What lives there |
|---|---|
| `198.51.100.0/24` | the Nest mesh: **both panels** and the Mac. The S3 is `198.51.100.195` |
| `192.0.2.0/24` | the upstream LAN the cluster is on. The MetalLB VIP `192.0.2.159` and the ingress `192.0.2.154` |
| `203.0.113.3` | the node's own interface. Not reachable from either LAN; `kubectl` only |

**The Nest router NATs 86 → 1, so everything on the WiFi side reaches the
server as a single source address, `192.0.2.8`** (the router's WAN
address). That is the whole reason the Calico ingress rule is written as LAN
`192.0.2.0/24`: a per-device allowlist of `198.51.100.x` would match
nothing, and **the server cannot tell the panels apart by source IP** — in
`[http]` logs an M4 fetch and a laptop curl look identical. Both appear as:

```
[http] 192.0.2.8 "GET /p/64x32/stream HTTP/1.1" 200 -
```

Use the request path (`/p/64x32/` is the M4, `/p/64x64/` the S3) or
`X-Flash-Free` to attribute traffic, never the address. Requests arriving via
the ingress instead show the ingress controller's **pod** IP (`10.1.x.x`), so
"human through the hostname" and "board through the VIP" are at least
distinguishable.

The direction that matters for each board is different, which is why one
asymmetry is invisible until something breaks:

- **Board → server** works from 86 through the NAT. This is the M4's only
  channel, and why its `MATRIX_LED_SERVER` has always been correct.
- **Server → board** works too (the pod connects to `198.51.100.195:5001/5002`
  directly, and cluster DNS resolves the board's `.lan` name). This is the
  S3's frame path, `STREAM_HOST_S3`.

**Testing from the Mac needs one precaution.** This laptop also runs a VPN
whose `utun11` claims `192.0.2.0/24` and black-holes it, so a plain
`curl http://192.0.2.159:8080/` times out while the boards are fine. Bind to
the LAN interface to test the path a board actually takes:

```sh
curl --interface 198.51.100.40 http://192.0.2.159:8080/healthz   # 200
curl http://192.0.2.159:8080/healthz                             # times out via utun11
```

A tagged probe is how the NAT was confirmed, and is the fastest way to re-check
it after any router change — the URL comes back in the server log under
whatever source address the server actually sees:

```sh
curl -s --interface 198.51.100.40 "http://192.0.2.159:8080/healthz?probe=mac" >/dev/null
kubectl -n visuals logs deploy/led-visualsgen --since=60s | grep probe=mac
```


## Device maintenance

- **Update `code.py`**: the repo copy is **not** what goes on a board. The M4
  compiles `code.py` into the same 192 KB heap its gif decoder needs ~24 KB of,
  and comments and docstrings are heap: measured 2026-10-25, the 66493-byte
  build raised `MemoryError: memory allocation failed, allocating 24024 bytes`
  in `gifio.OnDiskGif` on every slot, hard boot and soft reload alike, and
  dropped to the REPL — dark, off the network, USB-only recovery. The same
  source stripped (34400 bytes) plays at 16.7 fps. So strip on the way in:
  ```sh
  python3 -m ledwall.firmware boards/matrixportal-m4/code.py > /Volumes/CIRCUITPY/code.py && sync
  ```
  `ledwall/firmware.py:strip_source` removes comments and docstrings and
  nothing else, and compiles the result before returning it. CircuitPython
  auto-reloads; no reset needed. The S3 can also take `deploy.sh push` over
  WiFi (native networking, web-workflow HTTP server). The M4 has no server
  side at all — its ESP32 is a SPI co-processor — so **it updates itself
  instead**: `fw_check()` asks `GET /firmware/64x32/code.py` with the ETag it
  installed last, 30 s after its first successful connect and hourly after
  that, verifies length and Adler-32 over the bytes it wrote, keeps the old
  file as `/code.py.bak` and hard-resets into the new one. A build that cannot
  reach a healthy state three boots running is rolled back by `boot.py`.
  **Rebuilding the image is therefore how the M4 gets new firmware**; the
  cable is the recovery path, not the delivery path.
- **Heap layout, not just heap size** (2026-10-26): stripping is not enough on
  its own. Every 0.16.x M4 build (0.16.0–0.16.6, 35.5–36.3 KB stripped) failed
  the first `gifio.OnDiskGif` after boot on this board: `MemoryError …
  allocating 24024 bytes` with 90–101 KB free, so the panel parked on black.
  Neither moving the first open ahead of the network nor reserving a block at
  the top of the file fixed it reliably. **0.16.7 serves 0.15.0's `code.py`
  again** (35,289 B stripped), the last build seen playing on the wall. A
  firmware change to the M4 is now gated on measuring it on the board first
  (TODO item 17). The server reads `X-Gif-Error` (`status.gif_error`) if a
  board sends it, and 0.15.0's firmware does not. **Never add a module-level
  allocation to the M4's `code.py` without a `try`: a `MemoryError` at import
  leaves the board at the REPL, and only power cycles reach `boot.py`'s
  rollback from there.** See
  `docs/operations/incident-2026-10-26-m4-black-heap-fragmentation.md`.
- **Serve firmware for a self-update**: `GET /firmware/<panel>/code.py` returns
  the `boards/` copy baked into the image, stripped as above, with an `ETag`,
  `X-Firmware-Adler32` and `X-Firmware-Bytes` over **the bytes it sends** (the
  board verifies its flash against them), and answers `If-None-Match` with a
  304 — so the image is the firmware's delivery channel, and rebuilding it is
  how a board gets new code. `GET /firmware` lists what the running image
  carries.
- **Restart a board without walking over**: `POST /p/<panel>/reboot` relays a
  line down the held `/stream`. The default (`{"hard": false}`) is `reload` —
  `supervisor.reload()`, `code.py` again in place, `boot.py` untouched, back in
  ~2 s. `{"hard": true}` is `reboot` — `microcontroller.reset()`, the full
  power-on path, so **this is the one that re-runs `boot.py`** (and exercises
  the rollback counter) — ~6 s. Either way the server waits for the board's own
  reconnect before answering `200`; a `202` means it has not come back yet.
  `GET /p/<panel>/status` carries `firmware: {running, available, current}` —
  `running` is the ETag the board reports in `X-Firmware` on every connect, so
  a board still on the previous build is visible rather than assumed.
  `POST /p/<panel>/firmware {"check": true}` brings its hourly check forward,
  and answers without relaying anything when it already runs this build.
- **Update `boot.py`**: requires a hard reset to take effect. `sync`, then
  **eject the volume** (`diskutil unmount /Volumes/CIRCUITPY`), then press
  RESET (or run `microcontroller.reset()` from the REPL).
- **M4 serial console** (logs, `rx N fps` while streaming, `gif: N fps` while
  looping from flash): first CDC port at 115200,
  e.g. `screen /dev/cu.usbmodem101 115200`. The data channel enumerates as the
  second port (`…103`). The S3 intentionally exposes only its data CDC port;
  see its USB endpoint constraint above.
- **Change the playlist**: on the S3, `scripts/sync-gifs.sh` (replaces `/gifs/`,
  keeps the remembered carousel position); on the M4, the server owns `/gifs`
  — the Slots tab, `POST /p/m4/gifs`, `DELETE /p/m4/gifs/<name>`, and the
  script refuses that board. The serial console prints
  `gif: carousel = …` / `gif: playing /gifs/NAME.gif` on every switch.
- **Force a carousel position without pressing buttons** (handy for testing):
  on the console port, Ctrl-C into the REPL, then
  ```python
  import microcontroller; microcontroller.nvm[2] = 3   # 0=black, 1=server, 2+=gifs
  ```
  and Ctrl-D to soft-reload. The console then prints which slot it opened.
  (Index 1 means the first gif when no `/server.gif` is cached.)
- **Turn a panel dark.** `POST /p/<panel>/show {"kind": "black"}` on either
  board now: one CTL line down the held stream, one `nvm` byte, and only when
  the slot actually changes. Nothing is written to flash, so this is the
  cheapest thing either panel can be asked to do, and it is how a scene should
  end a night. The M4 gained it with the firmware that reports `X-Slots`
  (2026-10-25); before that its line handler knew only `PING`/`NEW`/`BYE` and
  the server refused the kind outright (400, "no control channel") rather than
  queueing a line into the void. The **DOWN button** still walks the carousel
  to slot 0, and `nvm[2] = 0` from the REPL does it over USB.
- **Point a board at the cluster**: add `MATRIX_LED_SERVER =
  "http://192.0.2.159:8080"` to `/Volumes/CIRCUITPY/settings.toml` — the
  bare origin, identical on both boards, because each firmware appends its own
  `/p/64x32/` or `/p/64x64/` prefix derived from its `WIDTH`/`HEIGHT` (the file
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
- **`scripts/sync-gifs.sh` on a different mount point**: set `CIRCUITPY=/Volumes/OTHER`.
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
the same week — every number in `boards/matrixportal-m4/probe_socket.py`'s header and the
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
re-flash CircuitPython, then run `boards/matrixportal-m4/probe_socket.py` as `code.py` and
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
  `pgrep -fl ledwall`.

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
  `pkill -f run-bridge.sh && pkill -f 'ledwall '` (supervisor first).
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
  believes nothing changed: check `curl -I http://<LB_IP>:8080/p/<geometry>/current.gif`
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
  by the probe-first rule, none by reading source — `boards/matrixportal-m4/probe_socket.py`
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
