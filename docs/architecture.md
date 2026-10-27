# Architecture: design notes

The four-modality overview and diagram are in the [README](../README.md#architecture);
this file is why the system is shaped that way.

## Where visuals live, and who makes them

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

## Modality 2 is a control plane and a data plane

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
no write — see [Flash wear](server-mode.md#flash-wear--the-pattern-to-avoid)).

## The device is one thread; the frame budget is the design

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

## Failure containment, one rule per layer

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

## Load-bearing constraints (why it is shaped this way)

- ESP32SPI cannot take sustained inbound frames (NINA wedges under UDP
  floods; ~10 Hz polling ceiling — [Why this exists](../README.md#why-this-exists)), so
  live video is USB-tethered (modality 1) and untethered content is a baked
  GIF played from flash, announced over one mostly-idle TCP stream.
- Chromatik's free license caps network output at 1,000 px; the fixture is
  32×16 and the bridge upscales 2× to the panel's 2,048.
- The flash is FAT with no wear leveling (~100k erases on hot sectors):
  content-hash etags make identical re-bakes free for four of the five
  generators (`fire` is unseeded — see [Flash wear](server-mode.md#flash-wear--the-pattern-to-avoid)),
  and nothing rebakes on a timer by design.
- `ledwall.gen` is the single source of pattern truth: the server imports its
  generators and renders each panel at its own geometry, so there is exactly
  one copy of the exact-loop math — a `particles` bake reproduces
  `catalog/gifs/0-particles.gif` exactly when it runs on the architecture that baked
  it (see [Server](visualsgen.md#server-led-visualsgen) for the 2-byte cross-arch caveat).
- Reader and writer are decoupled everywhere frames flow: the bridge keeps
  only the newest frame (senders are never back-pressured, the board can
  never be flooded), and the device's framebuffer blit is a single C-level
  copy because the wire format *is* the `rgbmatrix` layout.
