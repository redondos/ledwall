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
shuffle, current: {kind,name,seconds}, next_at, last_error, skipping}`, `null` when
nothing is running. `step` is **1-based and names what is on the panel**, never
what is coming, because it is printed next to a picture someone can see.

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

Deliberately absent: **transitions**. A crossfade is only possible between
things the *server* renders; there is no way to fade from a flash GIF to a live
script, because the board owns one and the server owns the other. Faking it
through a black step is worse than a clean cut. Also absent: **schedules**
("start `evening` at sunset") — that belongs on top of scenes, not inside them,
and is one cron away once this exists.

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
