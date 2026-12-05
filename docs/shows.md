# Shows, scenes and live content

## Shows: one verb, with evidence

Slots, effects, knobs and bakes — everything in [On-board effects](fx.md) and
[Server mode](server-mode.md) — collapse into two calls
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

## Scenes: a slideshow of shows

A **scene** is a named, ordered list of steps, each a `/show` spec plus the
seconds to hold it, run by one thread per panel that drives the *same*
`run_show()` the API does — so a slideshow inherits landing evidence, knob
coercion and every refusal the show path already knows, and there is no second
way into a panel.

**A scene belongs to a hardware model, and its steps name content** (0.25.0).
An S3 scene plays on every S3 and is refused on an M4; the page opens a
board's scenes from that board, because that is where it can say what will
play. Each step names a library item — `catalog`, `pattern`, `fx`, `live`,
`stream` — and each board resolves it when the step comes up, cheapest
first: the effect natively where the firmware has an engine, the stream over
the frame port where there is one, and otherwise **the slot on that board
that holds that content** (matched on the slot's recorded source). `gif`
still names a slot directly, for files with no managed source; `black` and
`server` need nothing. So one scene works on every board of its model however
their slots are laid out, and an M4 scene can name an effect: it plays the
slot baked from it.

`GET /p/<panel>/scenes` lists the board's model's scenes with a `plan` per
scene — every step's `how` (`instant`, `native`, `stream`, `slot`;
`pending` = installed here, not yet pulled; `install`; `missing`), the
distinct content to install with its size where it is known before rendering
(a catalog asset; `null` for a bake, which `POST /p/<panel>/gifs` with
`dry_run` prices exactly), and `ready`. Starting a scene passes over steps
the board cannot play (`scene.skipping` names them, re-read on every poll so
an install that lands mid-scene puts its step back) and refuses with `400`
only when *nothing* is playable.

The scene editor offers the panel's compatible presets alongside its concrete
shows. Choosing a preset copies its underlying `{kind, name, knobs}` into the
step: later preset edits do not rewrite the scene. Configured text presets
already carry their words and can be selected too. An ordinary show's
**in scene** badge counts all its tuning variants; a preset's badge counts
only matching effective tuning, with defaults resolved from `/shows`
metadata (including a live script's own FPS). Repeats stay selectable.
Effect options open a scene-local tuning sheet before they are added, and an
effect step's **tune** action edits those saved values later; neither path
changes the live panel or its board-side knob overrides.

```sh
curl -X PUT $S/scenes/evening -d '{"steps":[
  {"kind":"fx","name":"aurora","knobs":{"PEAK":120},"seconds":600},
  {"kind":"live","name":"caustics","seconds":900},
  {"kind":"stream","name":"fx:ripples","seconds":600}],"loop":true,"shuffle":false,
  "model":"s3"}'
curl -s $S/p/s3/scenes                            # each scene's plan on this board
curl -X POST $S/p/s3/scene -d '{"scene":"evening"}'
curl -X POST $S/p/s3/scene -d '{"next":true}'     # also pause/resume/previous/stop
```

`GET /p/<panel>/status` grows a `scene` key — `{name, step, of, playing, loop,
shuffle, current: {kind,name,seconds}, path, next_at, last_error, skipping}`,
`null` when nothing is running. `step` is **1-based and names what is on the
panel**, never what is coming, because it is printed next to a picture someone
can see. `path` (0.26.0) is where that is in the nesting, root first:
`[{scene, step, of}, …]`, one entry for a flat scene.

Four behaviours, each a decision rather than a default:

- **Playing a scene never writes flash; installing does, and is asked for.**
  Switching an `fx`/`gif`/`black` slot costs one byte of NVM, and only when
  the index changes; `live`/`stream` steps write nothing at all; content in a
  slot is already on the flash. Before 0.25.0 a `pattern` or `catalog` step
  baked into `/server.gif` and the board rewrote 100–700 KB each time a
  different one came round, which is why a baked step was held for five
  minutes and a scene allowed one distinct bake. Those rules are gone with the
  bake: content goes into a slot once — through the install sheet, priced in
  bytes, free space after and wear before it is confirmed (see
  [visualsgen](visualsgen.md), `/p/<panel>/health`) — and every lap after
  that is free. `GET /scenes` still advertises the limits that remain
  (`step_min_seconds` 5, `step_max_seconds`, `max_steps` 64).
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
- **Each step waits for its landing evidence, then its dwell.** A step is put
  up through the same `run_show` as `POST /show`, with up to
  `SCENE_LAND_WAIT_S` (8 s, capped at the dwell) for the board to say it
  landed. That wait is what lets the show path see an M4 that answers a gif
  switch by parking on **black** (out of heap for the decoder) and send it one
  `reload` (log: `[show:m4] parked on black after …; relaying reload`). Until
  this, steps went up with no wait, the park was reported a second after the
  runner had moved on, and on 2026-11-03 an 11-gif M4 scene went black three
  times in one evening, once for 50 min, while it kept stepping. Cancel, skip
  and a new start end the wait at once (except a streamed step's, which waits
  for frames on the socket and ends when they flow or after the 8 s), and a
  park reported after the step was cancelled is not recovered: a power-off
  cancels the scene before it sends black, and a reload would boot the board
  straight back into the gif. `next_at` is empty while a step is still
  landing, and a pause during the wait schedules nothing.
- **It survives a restart.** The scene and position persist to
  `$DATA_DIR/<panel>/scene.json`, so a pod rollout resumes the wall instead of
  dropping it to whatever is on flash (measured: step 2 before a restart, back
  up and running after it).

### Scenes inside scenes (0.26.0)

A step can name another saved scene: `{"kind": "scene", "name": "calm",
"times": 2}`. One concept covers both "a sequence of scenes" and nesting — a
sequence is just a scene whose steps are scenes — so there is no second
object with its own list, runner, restart rule and Home input.

- **A reference, not a copy.** What is saved is the name; editing `calm`
  changes every scene that plays it, from the next time one starts (a running
  scene keeps the expansion it started with).
- **It plays through and hands back.** `times` (1–20) passes, then the outer
  scene moves on. The inner scene's own `loop` is ignored — a nested loop would
  never give the panel back; its `shuffle` applies, with a fresh order on each
  pass. An outer `shuffle` moves a nested scene as one block and never mixes
  its shows into the rest.
- **Refused when saved, not discovered when played:** a scene that ends up
  containing itself (the error names the loop, `'d1' → 'd3' → 'd2' → 'd1'`),
  more than 4 levels counting the outer scene, more than 1,000 shows in one
  lap once `times` is counted out, a scene of another model, a `seconds` on a
  scene step (it lasts as long as its own steps). An edit that would push a
  scene that plays it past one of those limits is refused too, naming that
  scene. Deleting a scene another scene or a schedule uses is `409`, naming
  them. `GET /scenes` advertises `max_depth`, `max_times`, `max_leaves`.
- **Readiness counts shows, not passes.** A scene step's plan entry is
  `{how: "scene", scene, times, plan}`; the totals (`ready`, `playable`,
  `installs`, …) count each show the lap contains once, plus `shows` and
  `lap_seconds` (the whole lap, `times` included).
- `step`/`of` stay the place in the whole lap — `of` is every show, nested
  ones and repeats counted out — and `path` says which scene that is in.

### Random mode (0.28.0)

> **Caution (2026-11-10):** the first unattended run ended with the S3's
> program stopping at a stream switch 14 minutes in, and the panel stayed blank
> until it was reset by hand. The cause is unknown
> ([incident](operations/incident-2026-11-10-boards-dark-after-0.28.0.md)).
> Since 0.29.0 the S3 records an exception and resets itself after one, since
> 0.32.0 it resets out of safe mode, and since 0.33.0 a hardware watchdog
> resets it after 60 s without a frame (#31). The M4 has no watchdog yet, so
> watch it in random mode.

For "show me something different" without writing a scene. The board's
Now page has a **Random** button that opens the mix sheet, and the API
equivalent is:

```sh
curl -X POST $S/p/s3/scene -d '{"random": true}'
curl -X POST $S/p/s3/scene -d '{"random": {"min_seconds": 30, "max_seconds": 120, "knobs": true,
  "pool": {"patterns": 1, "effects": 3, "scripts": 1},
  "weights": {"fx:gray_scott": 0, "live:clock": 2}}}'
curl -s $S/p/s3/random       # the categories and item keys this board can pick from
```

- **The pool is everything the server can stream, in five categories**:

  | category | what | group |
  |---|---|---|
  | `patterns` | the generators live (`text` left out: it needs someone's words) | generative |
  | `effects` | every effect under the simulator, `stream fx:<name>` | generative |
  | `scripts` | every live script | generative |
  | `gifs` | the catalog's art GIFs played as frames, `stream gif:<id>` | GIF |
  | `baked` | the numbered flash playlist (`0-particles` … `4-lastcall-fire`): generator output frozen into a GIF, recognised by the `<digit>-` id prefix | GIF |

- **`pool` is the checkboxes and their weights.** It maps a category to a
  weight from 0 to 10; a category it leaves out is off, and no `pool` at all
  means every category at 1. The weight is the category's **share of the
  screen**, however many items it holds: with everything at 1 each category
  gets a fifth, so the 25 art GIFs no longer crowd out 3 effects. The sheet
  has quick picks for Everything, Generative, GIFs and Baked loops, and
  shows each category's share.
- **`weights` weighs single items inside their category**, by the key
  `GET /p/<panel>/random` lists (`plasma`, `fx:aurora`, `gif:peace`,
  `live:clock`): 0 = never, items it does not name weigh 1. A key that names
  nothing is kept, so a script deleted and re-added keeps its weight.
- **A lap is up to 40 picks** (at least 8), each a category drawn by its
  weight and then an item in it by its own weight, never one of the last 4
  picks while there is anything else to choose. Each pick is held for a
  random time between `min_seconds` and `max_seconds` (defaults 60 and 300;
  the scene step bounds apply).
- **Knobs are drawn too** (`knobs: true`, the default). For each effect and
  script, numbers come from a triangular distribution peaked at the
  default, so most picks look like the author's tuning and some reach the
  ends of a slider. Choices are uniform. Text and event knobs keep their
  defaults, and so do `fps` and `cap`.
- **A new lap is drawn when one ends**: fresh order, holds and knobs. A new
  lap never opens on what is on the panel now.
- **Streamed only, so it never writes flash**, however long it runs. That
  makes it S3-only: the M4 has no frame port and gets a `400`.
- **It is a scene to the runner.** `status.scene` reports it with
  `name: "random"` and its recipe under `random`. Next, previous, pause and
  stop work as usual, a manual show cancels it, and it survives a restart.
  Off remembers `{"random": …}` rather than whichever pick was up, so On
  starts a fresh draw.
- **A schedule rule can start one**: `{"action": {"random": {…}}}` takes the
  same recipe (the rule sheet's *Play a random mix* shows the same form),
  and is refused on a board with no frame port. Like a scene rule it starts
  even when the board is away, and it draws against the library as it is
  when the rule fires.

`stream gif:<catalog id>` also works on its own through `/show`. It plays
the board's catalog asset over the frame port at the GIF's own frame
timing, with no install and no flash write, and `now.gif` serves that
asset.

Deliberately absent: **transitions**. A crossfade is only possible between
things the *server* renders; there is no way to fade from a flash GIF to a live
script, because the board owns one and the server owns the other. Faking it
through a black step is worse than a clean cut.

## Schedules: when, on top of what (0.26.0)

A scene is what plays; a schedule is when. Rules act on one board at a time
of day — **start a scene**, **turn the board off**, **turn it on**, **set its
brightness** (0.27.0) — every day or on chosen days, at a wall-clock time
(`{"time": "21:30"}`) or relative to the sun (`{"sun": "sunset",
"offset_minutes": -15}`, ±180).

```sh
curl -X PUT $S/site -d '{"lat":41.9,"lon":-87.6,"tz":"America/Chicago"}'
curl -X POST $S/schedules -d '{"label":"evening","panel":"s3",
  "when":{"sun":"sunset","offset_minutes":-15},"action":{"scene":"evening"}}'
curl -X POST $S/schedules -d '{"panel":"s3","when":{"time":"00:30"},
  "days":["sun","mon","tue","wed","thu"],"action":{"power":"off"}}'
curl -s $S/schedules                     # rules with next_at and last
curl -X POST $S/schedules/<id>/run       # do it now, as the clock would
```

- **The site is where the wall is and which clock it reads.** Sunrise and
  sunset are computed here (the sunrise equation; within a couple of minutes
  of the published tables, pinned by a test against Chicago's solstices) —
  the pod has no internet and needs none. The location is kept on the data
  volume only, never in git or the chart; the page offers the browser's
  location, rounded to 2 decimals (about a kilometre, a few seconds of
  sunset). Time zone: the site's, else env `TZ`, else UTC (`tz_from` says
  which); a wall-clock rule stays at 21:30 local across a DST change.
- **One firing per moment, and it says what it did.** Each rule keeps `last`
  — `ok`, `error` or `missed`, with the reason — because a rule that failed at
  3 am and said so nowhere is a rule nobody trusts. The clock is read every
  15 s. A moment that passed while the server was down still fires if it
  comes back within 10 minutes (a rollout); later than that it is recorded
  as missed rather than firing "evening" at 2 am. Editing a rule (or moving
  the site) never fires a moment that passed before the edit.
- **The actions are the page's own Play, Off, On and brightness slider**
  (`Handler.named_scene`, `power_off`, `power_on`, `Store.set_brightness`),
  so the clock has no second meaning for any of them: Off remembers what it
  replaced, On puts it back. A scene or a brightness takes even when the
  board is not connected — the runner keeps the scene and the store keeps
  the level, and both apply when the board is back; Off and On need the
  board and record an error when it is not there.
- **A manual choice still wins until the next moment.** Choosing something by
  hand cancels a scheduled scene as it cancels any scene; the schedule acts
  again at its next time, not sooner.
- Rules name scenes by name and are checked against them: the scene must
  exist and be of the board's model, and a scene a rule starts cannot be
  deleted from under it. `GET /p/<panel>/status` carries
  `schedule.next` — the next thing the clock will do to that board.

This covers "auto-dark on a schedule" (a backlog item): off in the small
hours, a dim scene in the evening, and dimming by hour are all rules.

### Brightness: a board-wide dimmer, only when asked (0.27.0)

Every board runs at **1.0 — as rendered** until someone lowers it: the
slider under power on the board's Now page, `PUT /p/<panel>/brightness
{"level": 0.3}`, or a rule. Nothing dims on its own. Dimming at night is
two rules:

```sh
curl -X POST $S/schedules -d '{"label":"dim","panel":"s3",
  "when":{"sun":"sunset","offset_minutes":30},"action":{"brightness":0.3}}'
curl -X POST $S/schedules -d '{"label":"bright","panel":"s3",
  "when":{"sun":"sunrise"},"action":{"brightness":1}}'
```

- **A straight scale of every pixel, 0.05–1.** The panel has no dimmer
  (`RGBMatrix.brightness` is on/off), so the scaling happens where each
  colour is made: the board scales what it draws itself — each gif frame
  blended into a second bitmap in C (~6.5 ms per 64×64 frame on the S3), an
  effect's 256-entry palette once — and the server scales the frames it
  streams, after the stream's own `cap` (which limits mean duty and leaves
  dark frames alone, so it is not a dimmer for the hour). Not dimmed: frames
  a computer pushes over USB, the boot splash.
- **Low levels cost colour.** The panel drives 4 bits per channel, so below
  about 0.2 the dark half of most palettes rounds to black.
- **The board keeps it in RAM.** After a reboot it runs at 1.0 and says so on
  its next connect (`X-Dim: 1.00`); the server sends the chosen level straight
  back down that stream (`CTL dim 0.30`). The chosen level lives in
  `$DATA_DIR/<panel>/brightness.json`, so a pod restart keeps a dimmed wall
  dim. A board whose firmware predates `dim` sends no `X-Dim`; it is never
  sent the line, and `status.brightness.board` is `null`.
- On the board's control port the same line works by hand: `dim 0.3`, `dim`
  alone reports the level.

## Live content: streams, effects on the server, live scripts

Everything else either lives on the board (effects, flash GIFs) or is a
**baked GIF** the board downloads and writes to flash — which is why the
[flash-wear rule](server-mode.md#flash-wear--the-pattern-to-avoid) says never rebake changing content. Live content is the third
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
| `stream gif:<id>` (0.28.0) | a catalog GIF played as frames: no install, no flash write, the GIF's own timing | `catalog/` via `ledwall/live.py` `GifSource` | add it to the catalog; it is streamable on every board with a frame port |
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

**Where what hermes writes ends up.** An effect or a script authored through
the API lives on the server's PVC and, for effects, on the board's flash. That
is its only home: the PVC is backed up off-site (velero → B2), and nothing is
pushed into this repo. 0.8.6–0.21.0 mirrored it to a review branch; 0.22.0
removed that. Why:
[visual-lifecycle.md → Why there is no git mirror](visual-lifecycle.md#why-there-is-no-git-mirror-decided-2026-10-27).

Limits to know: S3 only (the M4 has no frame port); the pod needs its
Multus leg onto the boards' WiFi (the gitops repo's `values/microk8s.yaml`,
`STREAM_HOST_S3`); the board takes ~8 fps on today's WiFi path (a known
backlog item), so design for ambient motion, not video; the pod has no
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
