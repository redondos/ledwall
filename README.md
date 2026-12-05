# ledwall

**Pixel art, generative effects, video and live data on HUB75 LED matrices**,
run like an appliance: a web app and HTTP API to choose what plays, schedules
that follow the clock or the sun, firmware the boards update themselves, and
panels that keep playing when the network goes away.

<p align="center">
  <img src="docs/screenshots/generative/gray_scott.gif" width="160" alt="Gray-Scott reaction-diffusion">
  <img src="docs/screenshots/generative/aurora.gif" width="160" alt="Aurora">
  <img src="docs/screenshots/generative/ripples.gif" width="160" alt="Ripples">
  <img src="docs/screenshots/generative/gray_scott_labyrinth.gif" width="160" alt="Gray-Scott labyrinth growing from its seed">
</p>
<p align="center">
  <img src="docs/screenshots/generative/fire.gif" width="160" alt="Fire">
  <img src="docs/screenshots/generative/particles.gif" width="160" alt="Particles">
  <img src="docs/screenshots/visuals/disco-ball.gif" width="160" alt="Disco Ball">
  <img src="docs/screenshots/visuals/la-palma.gif" width="160" alt="La Palma">
</p>
<p align="center"><sub>
Computed live, not played back: Gray-Scott reaction-diffusion in two regimes (crawling
spots at 4× speed, and a labyrinth growing from its seed squares), aurora and ripples run
on the board's microcontroller; fire and particles are rendered on the host. The last two are pixel-art loops from the catalog. All at 64×64, each LED drawn
as a square; aurora is brightened for screens.
</sub></p>

## What it does

- **Streams anything to a panel.** A Python bridge takes frames from
  [Chromatik](https://chromatik.co), TouchDesigner or any OPC sender, from a
  video file or a YouTube URL (ffmpeg and yt-dlp), or from built-in test
  patterns and captions, and pushes them over USB serial or TCP: about
  50 fps on a 64×32 panel over USB.
- **Runs generative effects on the board itself.** Reaction-diffusion
  (Gray-Scott), aurora and ripples run on the microcontroller in CircuitPython
  with ulab at about 20 fps, with no computer attached. A desktop simulator
  runs the same effect code in the tests.
- **Includes a self-hosted server with a web UI** (`visualsgen`). It bakes
  GIFs, keeps a catalog of visuals, installs them on the boards' flash, and
  plays shows, nested scenes and schedules by time of day or sunrise and
  sunset. It is one stdlib Python file and one HTML file with no external
  assets; CI builds the container image.
- **Is made to be driven by other software.** Everything the UI does is a
  plain HTTP call, so home automation, AI agents and `curl` all use the same
  API: an agent makes new visuals on request, and Home Assistant presents each
  panel to Apple Home as a TV ([Integrations](#integrations)). Guests can play
  things; only the owner can write to flash.
- **Keeps working offline.** Each board falls back to the GIFs and effects on
  its flash, cycled with its side buttons. Network faults never stall
  playback, and the boards pull firmware updates from the server.

## Hardware

Built and run on two Adafruit MatrixPortal boards: the **S3** (ESP32-S3,
64×64 panel, frames over WiFi/TCP, runs the on-board effects) and the **M4**
(SAMD51 with an ESP32 co-processor, 64×32 panel, frames over USB). Renderers,
sinks and server routes all take the panel size as a parameter and are keyed
by panel id, so another HUB75 size or board is a profile in
`ledwall/geometry.py` and `PANELS` in `visualsgen/server.py`, plus firmware
for the board ([Components](docs/components.md) maps every file).

Live frames reach the two boards differently. The S3 takes them over WiFi, on
a TCP socket, from the bridge or from the server. The M4 cannot: its WiFi is an ESP32 co-processor on an SPI bus, and sustained network
video wedges it, so it gets live frames over USB from the bridge (about
50 fps) and uses WiFi only to download finished GIFs from the server. The
measurements behind that are in [USB bridge](docs/usb-protocol.md#why-usb-for-the-m4).

## How it works

```mermaid
flowchart LR
  subgraph live["live, from a computer"]
    OPC["Chromatik, TouchDesigner<br/>or any OPC sender"]
    VID["video file or URL"]
    BR["bridge"]
  end
  subgraph srv["server"]
    CL["web UI, Home Assistant,<br/>AI agents, curl"]
    VS["visualsgen<br/>bakes, streams, scenes"]
  end
  S3["MatrixPortal S3<br/>64x64, on-board effects"]
  M4["MatrixPortal M4<br/>64x32"]
  OPC -- OPC --> BR
  VID --> BR
  BR -- TCP frames --> S3
  BR -- USB serial --> M4
  CL -- HTTP API --> VS
  VS -- "held stream: new GIFs,<br/>commands, live frames" --> S3
  VS -- "held stream: new GIFs,<br/>commands" --> M4
```

Each board also plays GIFs and effects from its own flash, cycled by its side
buttons, with no computer or server. On the board one loop runs everything:
live frames preempt the rest, the buttons walk black, the server's loop, the
GIFs on flash and the effects, and the server link is serviced between frames.
Which feed owns the panel, and who may write its flash, depends only on what
is plugged in ([Server mode](docs/server-mode.md#server-mode-k8s)). Measured
on this hardware: 30-50 fps tethered over USB, about 20 fps for on-board
effects on the S3. Design notes: [docs/architecture.md](docs/architecture.md).

The web UI, running locally with no boards attached (hence "never
connected") and two catalog visuals loaded:

<p align="center">
  <img src="docs/screenshots/home-1440x900-dark.png" width="49%" alt="Home: both panels, dark">
  <img src="docs/screenshots/home-1440x900-light.png" width="49%" alt="Home: both panels, light">
</p>
<p align="center">
  <img src="docs/screenshots/library-1440x900-dark.png" width="62%" alt="Install: the catalog for the S3">
  <img src="docs/screenshots/home-390x844-dark.png" width="17%" alt="Home on a phone">
  <img src="docs/screenshots/play-390x844-light.png" width="17%" alt="Play on a phone">
</p>

## Quick start

**The web UI, no hardware needed:**

```sh
uv sync --frozen
.venv/bin/python visualsgen/server.py --port 8765 --data-dir /tmp/lw-data
# then open http://localhost:8765 (loopback counts as the owner)
```

**Streaming to an M4 over USB** (CircuitPython from [`firmware/README.md`](firmware/README.md),
`boards/matrixportal-m4/` on its CIRCUITPY drive):

```sh
./run-bridge.sh                              # then play anything in Chromatik's MatrixPortal.lxp
./run-bridge.sh --test particles --fps 30    # or a built-in pattern: fire, plasma, sweep, text
./run-bridge.sh --video ~/Movies/clip.mp4    # or a YouTube URL
```

Video options are in [Playing video](docs/video.md); the S3's own setup, including
streaming to it over WiFi, is in [MatrixPortal S3](docs/matrixportal-s3.md).

## Integrations

### Make visuals with an AI agent

[`integrations/agents/led-display/SKILL.md`](integrations/agents/led-display/SKILL.md)
is a skill for any agent that loads `SKILL.md` files (Claude Code, Hermes and
others). Give the agent the skill and the server's address in `$VISUALS_API`,
and it can be asked things like *"something calm and teal on the small
screen"*, *"make it slower"*, *"put a countdown to midnight on it"*, or
*"turn the big screen off"*. For something new, it picks the right kind:

- **an on-board effect** (`PUT /fx/<name>.py`): the server runs it under the
  ulab simulator, refuses it with the broken rule named (too bright, static,
  no true black) or writes it to the board's flash, where it keeps running
  with the server down;
- **a live script** (`PUT /live/<id>.py`) when it needs the time or outside
  data, streamed and never written to flash;
- **a catalog GIF** for a specific piece of art, with its generator saved
  beside it.

It confirms every change from the board's own report, never on a timer, and
records the request that made each visual (`PUT /info/...`), which the web
UI shows on the visual's info sheet. The skill also teaches it the one rule
that protects the hardware: never rebake changing content on a timer, since
that wears out the flash.

### Home Assistant and Apple Home

[`integrations/home-assistant/`](integrations/home-assistant/) is a Home
Assistant package that turns each panel into a TV in Apple Home: power on
and off, an input list of everything the panel can play without a flash
write (effects, its own GIFs, scenes, saved presets), Siri, and automations.
New presets show up as inputs within minutes, and the panels can follow your
house scenes. Its README has the install and pairing steps.

### Chromatik, TouchDesigner and video

The bridge takes frames from anything that speaks OPC: the Chromatik
projects are in [`integrations/chromatik/`](integrations/chromatik/), a
TouchDesigner sender is in [`integrations/td/`](integrations/td/), and
`--video` plays files and YouTube URLs ([Playing video](docs/video.md)).

### Plain HTTP

```sh
curl -X POST $VISUALS_API/p/s3/show -d '{"kind":"fx","name":"aurora","knobs":{"SPEED":0.5}}'
curl -X POST $VISUALS_API/p/m4/power -d '{"on":false}'
curl $VISUALS_API/p/s3/examples   # what this panel can be asked, built from its live state
```

The full API is in [Server (led-visualsgen)](docs/visualsgen.md).

## Deploy on Kubernetes

[`deploy/helm/led-visualsgen/`](deploy/helm/led-visualsgen/) runs the server
as one pod with a small volume. Build the image (there is no public one),
then:

```sh
helm install ledwall deploy/helm/led-visualsgen -n ledwall --create-namespace \
  --set image.repository=registry.example/led-visualsgen
```

The chart's README covers the parts that need care: a fixed address for the
boards, an Ingress for people only, and a network route to the S3 for live
streaming. Outside Kubernetes, `podman run -p 8080:8080` on the same image is
enough.

## Documentation

| Doc | Covers |
|---|---|
| [Architecture: design notes](docs/architecture.md) | Where visuals live, control vs data plane, the one-thread frame budget, failure containment, load-bearing constraints |
| [Components](docs/components.md) | Every file and directory: where it runs and what it does |
| [MatrixPortal S3](docs/matrixportal-s3.md) | The 64×64 board: first flash, web-workflow console, USB vs TCP link budgets, Chromatik streaming, server mode for both panels |
| [Playing video](docs/video.md) | `--video` flags, panel power and `--max-duty`, online video via yt-dlp, video on flash |
| [Untethered mode](docs/untethered-gifs.md) | The GIF playlist on flash, side buttons, power loss |
| [On-board effects](docs/fx.md) | `fx/*.py` on the S3: deploy, control port and server relay, knobs, module contract, simulator, ulab budget |
| [Shows, scenes and live content](docs/shows.md) | `/shows` + `/show` with landing evidence, scenes (nested too), schedules by time or sunrise/sunset, server-rendered streams and live scripts |
| [Chromatik from an agent](docs/chromatik.md) | chromatik-mcp: setup, skills, restarts, `ImagePattern`, `ScriptPattern` |
| [USB bridge protocol](docs/usb-protocol.md) | Wire framing bridge → device, measured performance |
| [Server mode](docs/server-mode.md) | Board side of the held `/stream`: arbitration table, configuration, flash wear |
| [Server (led-visualsgen)](docs/visualsgen.md) | Writers, running locally, the API, limits and failure modes |
| [Configuration](docs/configuration.md) | Every env var, board `settings.toml` key and CI secret, with neutral defaults |
| [led-visualsgen deploy](docs/visualsgen-deploy.md) | Test locally, release by tag, CI and runner security, deployment, network topology |
| [Helm chart](deploy/helm/led-visualsgen/) | Install on Kubernetes and the settings that need care |
| [`firmware/README.md`](firmware/README.md) | The CircuitPython versions each board runs (download them; they are not in the repo) |
| [Device maintenance](docs/device-maintenance.md) | Updating `code.py`, firmware self-update, firmware versions |
| [Troubleshooting](docs/troubleshooting.md) | Symptom → cause entries from this hardware |
| [Visual lifecycle](docs/visual-lifecycle.md) | A visual from generation through the library and flash to an Apple Home input |
| [`fx/README.md`](fx/README.md), [`live/README.md`](live/README.md) | Authoring contracts for effects and live scripts |
| [`docs/operations/`](docs/operations/) | Incident post-mortems |
