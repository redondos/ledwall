# Server (led-visualsgen)

How a visual travels from generation (hermes, the web UI, the API) through
the library, the boards' flash and presets to an Apple Home input:
[docs/visual-lifecycle.md](visual-lifecycle.md).

`visualsgen/server.py` is the cluster half of [server mode](server-mode.md#server-mode-k8s): a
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

What this does **not** touch is [flash wear](server-mode.md#flash-wear--the-pattern-to-avoid):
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

## Who writes to it, and from where

Four writers share one server, and they are not layered — each talks to the
same API directly. Nothing proxies anything else, so a failure in one never
takes the others down:

| Writer | Where it runs | Reaches the server at | Scope |
|---|---|---|---|
| **led-picker** | `hermes` ns, its own Deployment + ingress at `led.example.com` / `led.example.home` | `$VISUALS_API` (cluster DNS) | **`m4` only** — every GIF in its 16-entry catalog has a 64×32 logical screen, and `s3` answers those with `422` |
| **hermes `led-display` skill** | inside the hermes agent | `$VISUALS_API` | either panel, `targets` resolved from the user's words |
| **the built-in web UI** | served by this server at `/` | same origin, `visuals.example.com` / `visuals.example.home` | either panel, per-panel previews and uploads |
| **Home Assistant `ledwall` package** | ns `home-assistant` (the gitops repo's `docs/services/home-assistant-ledwall.md`) | cluster DNS `led-visualsgen.visuals.svc.cluster.local:8080` | both panels as Apple Home TVs: power = `black` / last preset, inputs = presets each panel can play without a flash write; only `POST /p/<id>/show`, `GET /status`, `GET /presets` |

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

## API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | The web UI (rebuilt in 0.25.0), **board first**: a Home page of board cards grouped by model, and per board five sections — **Now** (the live picture, the running scene, power, tuning, a quick shelf of what plays instantly), **Scenes** (the model's scenes with each one's readiness on this board, the editor with a cost-ordered picker and drag/↑↓/keyboard reorder), **On board** (the 12 slots split by size, built-in effects, files copied over USB), **Library** (catalog, patterns, live scripts, effects and presets; anything not on the board opens an install sheet priced by a `dry_run` — bytes, free space and slots after, wear — and, on a full board, offers the least recently played slot to replace; scripts the board cannot run carry a *script* badge) and **Health** (flash wear first, then storage, the write history, firmware, restarts and the board's name). Playing a scene that is not ready opens a sheet to install what it lacks or play without it; saving one offers the same installs. Two themes, **Player** (Auto/Light/Dark) and **Console**, chosen under Appearance and kept in `localStorage`; deep links `#/<board>/<section>`. Self-contained — no external asset of any kind, because the pod's only egress is kube-dns. |
| `GET` | `/panels` | The registry: `{"panels":[{panel,label,width,height,geometry,cap_bytes,aliases,stream,slots,model,fx,name}, …]}`, `m4` first. `model` (0.25.0) is the hardware model, which scenes belong to (today one board per model, so it equals `panel`); `fx` says the firmware runs effects natively (the S3), `stream` that the server reaches its frame port, `name` is the board's display name or `null`. The UI and the hermes skill read it instead of hardcoding the panel list, so a third display is one tuple entry here. |
| `POST` | `/pattern` | Bake `{targets,test,text,bg,seconds,fps,colors}`. **`targets` is required** — `"both"`, an id, an alias, or a list. There is deliberately no default display: a bake with no target is a `400`, which is what stops one landing on the wrong panel. |
| `POST` | `/p/<panel>/pattern` | The same bake for exactly one panel, target from the path. A `targets` field here is a `400` naming the conflict. |
| `PUT` | `/p/<panel>/current.gif` | Upload a ready-made GIF for that panel. Single-panel by construction: one file cannot be 64×32 and 64×64. |
| `GET` | `/p/<panel>/stream` | That panel's push channel. Held open; body is one line per event: `PING` every 25 s, `NEW <etag>` when *that panel's* published loop changes (then close — fetch its `current.gif` and reconnect), `CTL <words>` for each command queued by `POST /p/<panel>/ctl` (0.4.0), `BYE` at the 10-minute cap. `If-None-Match` makes an already-stale client get its `NEW` immediately, so a reconnect after a missed bake degenerates to one poll. The S3 sends `X-Slots` and (0.5.0) `X-Knobs: aurora.PEAK=220 …` on connect — its carousel as `*kind:index:name` words — which is where `/status`'s `slots` comes from. A self-updating board also sends `X-Firmware: "<etag>"` (0.11.1), the `code.py` it installed, which is where `/status`'s `firmware.running` comes from; a board that has never self-updated sends none. Both boards send `X-Boot: reset=… run=…[ crashes=N last=Type: message @line L]` (S3 0.29.0, M4 0.30.0; issue #30), the S3 also `[ safemode=N last=REASON]` and, only if its build has no watchdog module, `[ wdt=off]` (0.33.0: a 60 s hardware watchdog resets it after a hang or a stopped program, reported as `reset=WATCHDOG`) (0.32.0: its `/safemode.py`, installed by `code.py`, records each entry into CircuitPython safe mode and resets the board back out of a crash-type one, at most 3 times in a row without a healthy run; the M4 adds `[ net=esp-reset xN last=…]` after resetting its ESP32, 0.31.0): why its current run started (`microcontroller.cpu.reset_reason`, `supervisor.runtime.run_reason`) and the last uncaught exception, which it keeps in nvm across power cycles; it lands in `/status` as `boot: {report, at}`, is logged as `[boot:s3] …` when it changes, and shows on the board's Health page. An exception that escapes the main loop is recorded; the S3 then resets itself once that run has been marked healthy, and the M4's loader resets it as it always did when a `code.py.bak` exists. On the M4 the line number is the stripped file's (`ledwall.firmware.strip_source`). Both boards send `X-Dim: 0.30` (0.27.0), the brightness they run at — `1.00` after every reboot, since the level lives in RAM — and get `CTL dim <level>` on that same stream when it is not the chosen one; no header = firmware that cannot dim. `curl -sN $S/p/s3/stream` watches it live. |
| `POST` | `/p/<panel>/ctl` | `{"cmd": "fx aurora"}` — relay one control-port command (the board's `:5002` grammar: `list|status|next|prev|slot N|fx NAME|gif NAME|black|server`) to that panel as a `CTL` line. `202` once queued on a live stream; `409` when no stream is held (board off, on USB — server mode is off there — or mid-reconnect), because a line queued for later would fire at an arbitrary moment. The board resolves names itself, so an unknown effect fails on its console, not here; it then drops the stream and reconnects with a fresh `X-Slots`, which moves the UI's highlight. A peer-close watcher thread per held stream keeps `streams` honest within milliseconds — without it a device reconnect would race its own ghost hold for the queue. |
| `POST` | `/p/<panel>/knob` | `{"fx":"aurora","knob":"PEAK","value":203}` or `{"fx":"aurora","reset":true}` (0.5.0). Validates against the effect's `KNOBS` (unknown fx/knob or a value the knob refuses → `400`), clamps + snaps to the step + casts numbers, trims text (printable ASCII, ≤ its `max`), checks choices, relays `set FX KEY VALUE` / `unset FX` as a `CTL` line (`409` as `/ctl` when no stream is held), and updates `status.knobs` optimistically — the board applies without reconnecting. An **event** knob (0.23.0) relays `fire FX KEY VALUE` instead, every time, answers `"fired": true`, is never mirrored, and does not stop a running scene. `202` carries the coerced value. See [Knobs](fx.md#knobs-tuning-a-running-effect). |
| `GET` | `/fx` | `{"fx":{"aurora":{"size","fps","doc","knobs":{KEY:{type,…,help}},"warmup_s"}}}` — every `fx/*.py`'s declaration, knobs in UI order. A knob is `{type: int\|float, default, min, max, step, scope}`, `{type: str, default, max}`, `{type: enum, default, options}` or `{type: event, options}` (0.23.0). `warmup_s` (0.20.0) is the effect's own `WARMUP_S` or `null`: the board seconds a slot bake runs it before the loop starts. Loaded at boot; an invalid `KNOBS` row refuses to start. |
| `GET` | `/fx/<name>/preview.gif?KEY=VALUE…` | 48 frames at 12 fps of the effect rendered by `ledwall.fxsim` with those knob values (omitted = defaults), 64×64. ~150 ms uncached, small LRU keyed by the query; unknown knob `400`, unknown effect `404`. |
| `GET` | `/shows`, `/p/<panel>/shows` | **The one list of what a panel can show** (0.5.0): `{"panel","shows":[{kind,name,current,…}],"presets":{…}}`. Entries come from the board's own `X-Slots` report — `black`, each `gif`, each `fx` (with `doc`, its `KNOBS` schema and the current `values`) — plus `server` (the baked loop: `etag`, `source`) and every bake `pattern` with its parameters as knobs (`text` has `text` (required) and `bg` (enum); all have `seconds`, `fps`, `colors`). A board that has never reported (the M4) lists only `server` and the patterns: those are the only kinds it can be asked for. `/shows` is the two-panel form plus the presets. |
| `GET` | `/examples`, `/p/<panel>/examples` | **How to ask for things**, worked from live state (0.14.0): sections of `{say, call, body, note}` ordered by what they cost — free switches and knob tweaks, then streams, then flash writes. Every name comes from the same `X-Slots` report `/shows` reads, so an example cannot name an effect the board does not carry; a panel that cannot take flash slots gets a section saying so instead of an install that would answer 202 forever. Built for the question "what can I say?", which is a question about live state and not a thing to hardcode in a skill file. |
| `POST` | `/p/<panel>/show` | **One verb for "put this on the panel"** (0.5.0): `{"kind","name","knobs","wait"}` or `{"preset": NAME, "wait"}`. `fx` with `knobs` → `set` lines then `fx NAME` on the stream (sticky on the board), then a `fire` line per event knob (0.23.0: the board queues it until that effect has started; events are not mirrored or remembered by power/resume); an `fx`/`gif` that is already playing keeps playing without a reopen (S3 firmware 0.23.0) and still reconnects, so it lands the same way; `gif`/`black`/`server` → that command; `pattern` → a bake with `knobs` as the pattern's parameters. Then it waits up to `wait` s (default 8, max 30, 0 = don't) for **landing evidence from the board itself**: for the slot kinds, a fresh `X-Slots` report (the board drops and reconnects after acting) with `*` on the requested slot; for `pattern` and `catalog`, the device's `200` on `current.gif` with the new etag (the request carrying `X-Flash-Free` — browsers don't count) **and**, on a board that reports slots, a fresh report with `*` on `server`: such a board plays the bake only from its server slot, so unless its last report already says `server` the server also queues `server` (`queued: ["server"]`). The line waits for the board's next hold when it holds none (the S3 on a live script, a reconnect, a restart before its first report); a board that holds its stream without ever reporting slots has no control channel and lands on the fetch alone. 0.16.8 added the switch, 0.16.9 the queue-while-away. Before, a fetch on a board left on an effect answered `200 landed` with the panel unchanged. **`200` = landed, with `evidence` `{waited_s, current, fetched, slots_reported_since}`; `202` = sent/baked but no evidence in time, with a `note` saying what to poll.** `400` names the fault (unknown kind, a gif the board didn't report, a bad knob, `text` without text); `409` as `/ctl` when the slot kinds find no stream. Nothing here is ever reported done on a timer. |
| `POST` | `/p/<panel>/power` | **Off and back on, with a memory** (0.15.0): `{"on": true\|false, "wait"}`. `on: false` is the `black` show — same relay, same evidence, same `409` with no stream held — plus the thing it replaced, written to `$DATA_DIR/<panel>/power.json` once black answered `200`/`202` and adopted on load, because off is the one state the panel itself can tell you nothing about. A panel showing a scene remembers `{"scene": NAME}`; anything else remembers the `/show` spec with its knob values. The same capture happens on a plain `POST /p/<panel>/show {"kind":"black"}`, so HomeKit, the web UI and an agent all share one "on". `on: true` sends that back exactly as the equivalent `/show` or `/scene` request would, and answers `resumed` (what it used) and `fallback` (`null`, or why it could not): a panel that is already on answers `200 {"landed": true, "already": true}` and relays nothing; nothing remembered, or a saved target the board or library no longer has (`400`), falls back to `{"kind":"server"}` rather than staying dark. |
| `GET`/`PUT` | `/p/<panel>/brightness` | **The board's brightness, opt-in** (0.27.0): `{panel, level, board, note?}`; `PUT {"level": 0.3}` (0.05–1, two decimals, `1` = as rendered, the default) stores it in `$DATA_DIR/<panel>/brightness.json` and answers the same plus `queued`. It is a straight scale of every pixel, dark ones included, done where the colour is made: on the board for what it draws itself (gifs and effects; relayed as `CTL dim 0.30`, applied without a reconnect, mirrored in `board`), here for streams and live scripts (after their own `cap`, which is a mean-duty limit and leaves dark frames alone). Never refused for an absent board: the level is sent when it next connects (`note` says so). `board: null` with the board online = firmware without `dim` (`note` says that too); USB frames from a computer are not dimmed. `status.brightness` is `{level, board}`. Dimming by hour is a pair of schedule rules, nothing automatic. |
| `GET`/`PUT`/`DELETE` | `/presets`, `/presets/<name>` | Named show requests in `$DATA_DIR/presets.json` (0.5.0). `PUT` body = a show spec without `wait` (validated like one; knobs coerced), optionally `"panel"` to pin it to one display — applying a pinned preset to the other panel is a `400`. Names: 1–48 chars of letters, digits, space, `.`, `_`, `-` (URL-encode the space). `POST /p/<panel>/show {"preset": NAME}` applies one; the response carries `preset` beside the usual `landed` evidence. |
| `GET`/`PUT`/`DELETE` | `/scenes`, `/scenes/<name>` | Saved slideshows in `$DATA_DIR/scenes.json` (0.9.0). `PUT` body = `{"steps":[{kind,name,knobs,seconds}, …], "loop", "shuffle", "model"}`; every step is validated as a show spec, so a scene cannot hold anything `/show` would refuse. **A scene belongs to a hardware model and its steps name content** (0.25.0): `model` is a panel's `model` from `/panels` (`s3`, `m4`); the scene plays on every board of that model and is refused (`400`) on any other, and each board resolves a step when it comes up — native `fx`, a `live`/`stream` over the frame port, else the slot on that board whose source is that content (`gif` names a slot directly). Nothing in a scene bakes `/server.gif` any more, so the old baked-step rules (300 s floor, one distinct bake) are gone; see [Scenes](shows.md#scenes-a-slideshow-of-shows). A `PUT` without `model` keeps an existing scene's; a new scene without one, and every scene saved before 0.25.0 (on load, written back once), gets the model its steps point at: a scene made only of gif slots (and black) whose names one model's boards all hold — in the slot manifest or the board's last report — belongs to that model, and every other one is `s3`. A `stream` step on a model with no frame port is a `400`. `GET /scenes?model=` lists one model's. An event knob in a step's `knobs` is fired as the step starts (0.23.0). `GET /scenes` also returns `limits` (`step_min_seconds` 5, `step_max_seconds`, `max_steps` 64). The UI's **duplicate** (0.23.0) is a `GET` of the list and a `PUT` of the same body as `NAME copy` (or `copy 2`, …), then opens the copy in the editor. |
| `GET` | `/p/<panel>/scenes` | **This board's model's scenes, resolved on this board** (0.25.0): `{panel, model, scenes: {NAME: {…scene, plan}}, limits}`. `plan` = `{steps: [{how, slot, source, bytes}], ready, playable, pending, missing, installs: [{source, bytes}], install_bytes, unknown_sizes}`; `how` is `instant` (black, server), `native`, `stream`, `slot` (the board reports holding it), `pending` (installed here, not pulled yet), `install` (no slot holds it) or `missing` (a `gif` name nobody knows). `bytes` is known for a catalog asset and `null` for content rendered on install — `POST /p/<panel>/gifs` with `dry_run` prices it. |
| `POST` | `/p/<panel>/scene` | Run one: `{"scene": NAME}` or `{"steps": […]}` for an unsaved sequence, or `{"random": true \| {min_seconds, max_seconds, knobs, pool, weights}}` for **random mode** (0.28.0): picks from every streamable pattern, effect, live script, art GIF and baked loop by category weight (`pool`; a category left out is off) and item weight (`weights`, 0 = never), with random holds and knobs, redrawn every lap, no flash writes, `400` on a board with no frame port (see [Random mode](shows.md#random-mode-0280)). `GET /p/<panel>/random` lists the categories with their items' keys, the defaults and the limits; a schedule rule takes the same recipe as `{"action": {"random": …}}`. Plus `{"stop"\|"pause"\|"resume"\|"next"\|"previous": true}`. `409` when steering a panel with no scene running. Steps the board cannot play (not in any of its slots) are passed over without their dwell and listed in `status.scene.skipping`; a scene with nothing playable is a `400` naming what it needs (0.25.0). The runner reports through `status.scene`; a manual `/show` or `/knob` on that panel cancels it (firing an event does not). |
| `PUT` | `/scenes/<name>` with `{"kind": "scene", "name", "times"}` steps | **Scenes inside scenes** (0.26.0): a step naming another scene of the same model, played through `times` (1–20) and handed back — its own `loop` ignored, its `shuffle` applied each pass; an outer `shuffle` moves it as one block. Saved as the reference, so editing the inner scene changes every scene that plays it from its next start. `400` on a loop (named: `'a' → 'b' → 'a'`), more than `max_depth` 4 levels, more than `max_leaves` 1,000 shows in one lap, another model, or `seconds`/`knobs` on the step — and on an edit that would push a scene playing this one past a limit. `DELETE` of a scene another scene or a schedule uses is `409`, naming them. Plans give a scene step `{how: "scene", scene, times, plan}` and add `shows`/`lap_seconds`; `status.scene.path` = `[{scene, step, of}, …]` root first. See [shows.md](shows.md#scenes-inside-scenes-0260). |
| `GET`/`PUT` | `/site` | **Where the wall is and which clock it reads** (0.26.0): `{lat, lon, tz, tz_from, sun: {date, sunrise, sunset}}`. `PUT {lat, lon, tz}` — both coordinates or neither (`null` forgets), `tz` an IANA name; `tz_from` is `site`, `env` (`TZ`) or `default` (UTC). Sunrise/sunset are computed in-process (no internet). Kept in `$DATA_DIR/schedules.json` only. Changing it re-arms every rule, so no moment fires twice or retroactively. |
| `GET`/`POST` | `/schedules`, `/schedules?panel=` | **Rules that act on a board at a time of day** (0.26.0): `{id, label, panel, when: {time: "HH:MM"} \| {sun: "sunrise"\|"sunset", offset_minutes}, days, action: {scene} \| {power: "on"\|"off"} \| {brightness: 0.3}, enabled, next_at, last: {at, result: ok\|error\|missed, detail}}` (`brightness` 0.27.0). `POST` a rule without `id` → `201`. `400` for an unknown board, a bad time, a sun rule with no `/site` location, empty or unknown `days`, a scene that does not exist or is of another model, a brightness outside 0.05–1. `GET` answers `{rules, site, now}`, rules sorted by `next_at`; `status` carries `schedule.next` per board. |
| `GET`/`PUT`/`DELETE`, `POST …/run` | `/schedules/<id>`, `/schedules/<id>/run` | One rule: read, replace (an edit re-arms it: a moment before the edit never fires), delete. `run` does the action now — the same `Handler.named_scene` / `power_off` / `power_on` / `Store.set_brightness` as Play, Off, On and the brightness slider — and records it in `last` without moving the next moment. The clock is read every 15 s; one firing per moment; a moment missed by up to 10 min (a restart) still fires, later ones are recorded as `missed`. A scene or brightness action takes even with the board disconnected (it applies when the board is back); Off/On need the board and record the `409`. |
| `POST` | `/p/<panel>/name` | `{"name": "kitchen S3"}` or `null` (0.25.0): what people call the board, ≤ 32 printable characters, whitespace collapsed, in `$DATA_DIR/<panel>/name.json`. Display only — `/panels` and `status` carry it as `name`, so a write button can name its target once a model has two boards; routes, aliases and scenes never use it. |
| `GET` | `/p/<panel>/now.gif` | **What the panel is showing right now**, as a picture (0.6.0): the simulator's render of the running effect with the board's live knob values, the board's own playlist file for a `gif` slot (the catalog holds the flash sets too), the served loop for `server`, a black frame for `black`. `X-Now: <kind> <name>`; `404` when nothing is known. `status.now.key` changes exactly when this picture would — the UI refetches on that, not on a timer. |
| `GET` | `/info/<kind>/<id>`: `timing`, `attempts` | **How long it took, and how many tries** (0.19.0). `timing`: `{asked_at, first_saved, last_write, writes, first_on_panel, took_s, on_panel_after_s, refined_s, asked_after_first_save}`, derived on each read, not stored. `took_s` = `made.created` − the author's `asked_at`; `on_panel_after_s` = the first showing on any panel (`shown.first`, kept per panel from 0.19.0) − `asked_at`, only for a piece whose first save was recorded before its first showing. A 0.18.0 record shown once is seeded with that showing; one shown more than once gets `first: null`, the first showing being unknown, and no on-panel figure. `refined_s` = first → last write when there was more than one. Any figure whose ends are missing or out of order is `null`; `asked_after_first_save` flags the second case. `null` for presets and scenes. `attempts`: `{before_first, after, last_before_first, last}`, uploads refused with `413`/`422` (`PUT /live/<id>.py`, `/fx/<name>.py`, `/catalog/<id>.gif`, body size included) under a valid name before the first success and since; `400` (a bad name) does not count. Refusals for an id that has never saved are held in memory (bounded, 500 ids) and written only when it first saves. |
| `GET` | `/info/<kind>/<id>`: `shown`, `flash` | **What happened to it since** (0.18.0), in the same answer as the row below. `shown`: `{times, panels: {<panel>: {since, until, how}}}`, `until: null` = on now. A sampler reads every panel's `now` every 5 s, so the board's own report is the evidence, including its carousel and scene steps; the server slot is credited only with the loop the board holds (its `If-None-Match` or last fetch). A board gone over 60 s counts as dark, a reconnect inside that does not, and in the first 5 min after a server restart a board not yet back closes nothing. Only visuals that still exist are recorded. `flash`: `{writes, bytes, last: {at, panel, bytes}}`: a `200` with `X-Flash-Free` on `current.gif` (never a `304`, never the UI's thumbnails; a board on USB that discards the body still counts), a slot install (the first report listing a slot after the server's `pull`; a refusal naming it in `X-Slot-Error`, or three reports without it, does not count; a raw `pull` sent through `/ctl` is not tracked), an effect push. Both are kept in `provenance.json`, flushed every 30 s and on SIGTERM (which now stops the server, gives in-flight requests 5 s, flushes and exits). The `review` field (the git mirror's state for the piece) is gone since 0.22.0, with the mirror and `GET`/`POST /mirror`: [why](visual-lifecycle.md#why-there-is-no-git-mirror-decided-2026-10-27). Also 0.18.0: the author may send `asked_at` (ISO 8601 with a zone, stored as UTC), and a pattern bake's `source` is `pattern:<name>`. |
| `GET`/`PUT` | `/info/<kind>/<id>` | **Where a visual came from** (0.17.0), the ⓘ on every tile in the UI. `kind` is `catalog`, `fx`, `live`, `pattern`, `preset` or `scene`. `GET` returns `made` (what the server saw, kept in `$DATA_DIR/provenance.json`: first and last write, how many writes, and who connected for each. The caller is resolved before the write, by reverse DNS bounded at 1 s: `channel` `agent` when it is a pod in a namespace the server knows by name, e.g. `hermes` → ohmniscient; `web` through the ingress, with the `Host` it routed on, which does not prove Cloudflare, and no client header such as `Cf-Access-*` is trusted; `port-forward` for loopback; `pod`/`network` otherwise; `unknown` when DNS did not answer in time), `declared` (what the author reported; see `PUT`. Since 0.21.0 it also carries a computed `session_url` when the author gave a `session` and `$SESSION_LINKS`, JSON `{"<namespace>": "https://…/{session}"}`, has an entry for the namespace the server attributed that `PUT` to; the UI turns the session into that link. Never stored), the build `notes` (the seed catalog's long ones live only here, never in `GET /catalog`), `facts` (asset sizes per panel, frames, fps, loop length, colours, knobs, source size + `source_url`; the spec for a preset, the steps for a scene), `used_by` (presets and scenes that name it, including `gif` ones for a flash slot cut from it; a preset is an Apple Home input). A user piece written before 0.17.0 has `made: null` and a `file_time` (the last write). `PUT` is the author's account, sent after the write that made the thing: any of `agent` (≤ 48), `model`, `asked_on`, `session` (≤ 120), `prompt`, `notes` (≤ 8000); `null` clears one field, and clearing all of them returns `declared` to `null`. Stored apart from `made` because the server cannot check it. `409` for a seed or a built-in, `404` for something not here. Deleting the thing forgets both halves. |
| `GET`/`PUT`/`DELETE` | `/catalog`, `/catalog/<id>`, `/catalog/<id>.gif?panel=`, `/catalog/<id>.py` | **The library every visual lives in** (0.6.0). Two roots, one list: the seed set baked into the image (`catalog/` here — the old led-picker PVC, mirrored once; `origin: seed`, cannot be deleted) and the writable set on the pod's PVC (`$DATA_DIR/catalog/`, `origin: user`), same layout (`registry.json`, `gifs/` 64×32, `gifs-s3/` 64×64, `src/`), a user entry shadowing a seed one by id. `PUT /catalog/<id>.gif` (image/gif, 64×32 → the S3 version is derived by row-doubling, `catalog/make_s3.py`'s method; or 64×64 for an S3-only asset), `PUT /catalog/<id>` `{name, description, tags}`, `PUT /catalog/<id>.py` the generator source. This is how hermes' "generate me a …" ends up in the UI: render, three PUTs, then `POST /p/<panel>/show {"kind":"catalog","name":<id>}` — one flash write, landing on the device fetch and the board's move to its server slot. Entries list per-panel `assets` (no asset = not for that panel); `/shows` carries them with `current` when the served bytes match and the board sits on `server`. |
| `GET`/`POST` | `/p/<panel>/gifs` | **Replace what the board's own carousel plays**, over WiFi. `GET` lists the slots this panel is meant to hold: `{panel, max_files: 12, free_bytes, used_bytes, slots:[{name, bytes, etag, source, at, on_board}], unmanaged:[{name, index, current}]}` — `on_board` compares the manifest against the board's last `X-Slots`, so a slot it has not fetched yet reads as *pending*, not invented, and `unmanaged` (0.16.0) names the gifs that report holds which this server never installed: a USB leftover is eating the same flash, so it is listed rather than hidden (empty list when there are none). `POST` installs one: a name matching `^[a-z0-9][a-z0-9-]{0,23}$` (it is the filename on the board's flash) plus exactly one source — `{"catalog": ID}`, the stored asset at this panel's geometry, or `{"live": ID}` / `{"pattern": NAME}` / `{"fx": NAME}` with `seconds` 2–30, `fps` 2–20, `colors` 8–256 and the source's own `knobs`, **baked here** into a loop whose tail crossfades into its own pre-roll (the board repeats the file forever, so an aperiodic render would hard-cut once a lap). Out-of-range numbers are refused, not clamped. **An effect** (0.20.0) is the M4's only way to play one — it has no effect engine: the simulator runs it at 64×64 for `warmup` board seconds at its own pace (0–60; default the effect's `WARMUP_S`, else 3), then fits each frame to the panel with `fit` — `squash` (default: rows averaged in pairs, the whole picture at 2:1) or `crop` (the middle 32 rows, true proportions, half the picture). Its knobs are frozen at bake time, and its `source` row is `{kind: "fx", name, knobs, fit, warmup_s, seconds, fps, colors}` — everything a rebake needs; `fit`/`warmup` on any other source is a `400`, as is an unknown effect or knob. The slot then counts as that effect: `/info/fx/<name>` lists `gif` presets that play it, and a board on it is showing the effect. The bytes land in `$DATA_DIR/<panel>/gifs/<name>.gif` with a row in `slots.json`, then `pull <name>` goes down the held stream and the reply waits up to `wait` s (**default 75, max 150** — a ~100 KB body over the mesh, one retry after a short read, the reload a slot write forces and the WiFi association that reload costs; measured worst case 53 s request-to-proof on the M4) for a fresh `X-Slots` naming it: `200` landed, `202` queued. `409` when no stream is held — the file is stored, so the same `POST` once the board is back is all it takes. When the board refuses or loses a pull it says so: its `X-Slot-Error` becomes `evidence.board_said` on the `202` (and `board_said` on `GET /p/<panel>/gifs`), and a reported failure **ends the wait early** — there is nothing left to wait for. Two ceilings, both the board's: a file over that panel's `cap()`, and a manifest whose **sum** would pass the slot budget — the board's reported free space less the 8 KB margin and the cap reserved for a full-size served loop, plus what its own slots already hold — each refused with the arithmetic in the message; a thirteenth slot is a `400`. No raw-GIF upload here on purpose — a slot is something the catalog or the renderer can reproduce. |
| `GET` | `/p/<panel>/gifs`: `playing`, `last_played` | Per slot row (0.25.0): `playing` is the board's report that it is on that slot now, and `last_played` when this board last showed its content (from the show history, so a native or streamed showing of the same piece counts; `null` when never, or before the history began). A full board's install sheet offers the least recently played slot for replacement and never the playing one. |
| `POST` | `/p/<panel>/gifs {…, "dry_run": true}` | **What an install would cost, without making it** (0.25.0) — the install sheet's numbers. Same body and the same 400s as the install; writes nothing and relays nothing. Answers `{dry_run, name, source, bytes, replaces: {name, bytes, source}\|null, fits, refusals: [...], free_before, free_after, slots_after, max_files, wear: {erases, erases_after, used_after, endurance}}`. A full board or a file past the budget is not an error here: `fits: false` with the arithmetic in `refusals`, because the next question is what to replace. A `live`/`pattern`/`fx` source is rendered to quote it (the bytes are the only honest size) and the render is kept, so the install that follows with the same parameters sends exactly the quoted bytes without rendering again. |
| `GET`/`DELETE` | `/p/<panel>/gifs/<name>.gif`, `/p/<panel>/gifs/<name>` | The data plane and the bin for the slots above. `GET …/<name>.gif` is what the board downloads when it is told to pull one: the stored bytes under the manifest's `ETag`, `304` on `If-None-Match`. `DELETE …/<name>` queues `drop <name>`, waits (`?wait=`, same default) for a fresh report *without* the name, then removes the file and the manifest row — `200`/`202` on the same rule, `"managed": true`. A name the manifest never had but the board's report does is dropped the same way (0.16.0), `"managed": false` and nothing touched on the server — the flash is the server's to account for, so the files it did not install are the owner's to delete too. `404` only for a name neither knows. Slot 0 is untouchable either way: black is synthesised by the board, not a file. |
| `GET` | `/p/<panel>/health` | **How full and how worn the board's flash is** (0.25.0). Two numbers that are kept apart on purpose: `storage` is about the next install fitting (`{slot_bytes, free_bytes, full, slots, max_files, unmanaged, device}`), `wear` is about the chip, and no delete gives erase cycles back. Both boards' flash is rated for ≥100,000 erase cycles per 4 KB sector, and CircuitPython does no wear levelling: the FAT and directory sectors are rewritten on every file the board creates, replaces or deletes, so they wear out first. `wear.erases` estimates *their* count, worst case, from the writes this server caused — 10 per slot install, `/server.gif` download or effect push, 20 per firmware self-update (the new `code.py` plus the `.bak` copy), 4 per confirmed drop (`wear.model` carries the table) — against `endurance` 100 000; `used` is the fraction, `status` `good`/`caution` (≥ 50 %)/`bad` (≥ 90 %), `installs_left` what remains at 10 each. `writes`, `bytes` and `by_kind` are plain counters; `log` the last 200 writes, newest first. The ledger lives in `$DATA_DIR/<panel>/wear.json`; a board with none is seeded once from the per-visual flash history and the slot manifest (`seeded`, rows marked `seeded: true`) — a lower bound, and labelled one. Writes the server did not cause (USB copies, hand edits, CircuitPython's own files) are not counted. `GET /p/<panel>/status` carries the badge-sized `wear` summary. |
| `GET` | `/pattern/<name>/preview.gif?panel=` | A 2 s / 12 fps bake of a generator at that panel's geometry — the library thumbnail for patterns. First call renders (1–3 s), then cached. |
| `POST` | `/p/<panel>/show {"kind":"stream"}` | **Live frames from the pod** (0.7.0; 0.8.0 adds sources and in-place knobs). `name` is a pattern (`knobs`: `text`, `bg`), **`fx:<effect>`** (the effect run on the server under the simulator — no board budget, all its `KNOBS` live), or `stop`; every stream also has `fps` (1–30) and `cap` (brightness 0.1–1). One thread pulls frames from the source (`ledwall/live.py`) at the panel's geometry and writes RGB565 to the board's TCP frame port (`STREAM_HOST_<ID>:5001`, env; S3 only — the M4 has no frame port; the pod reaches the boards' WiFi through its Multus leg, see the gitops repo's `values/microk8s.yaml`). Landed = the board's socket took 10 frames; `409` when nothing listens (board off, on USB). **Posting the same `kind`+`name` again applies the knobs in place** (`updated: true`, no restart); any *other* show stops the stream first because frames on `:5001` preempt every slot. `status.stream` carries `{kind, name, knobs, sent, dropped, fps, connected, error?, traceback?}`; `now` becomes `stream:<name>`. The board hands the panel back 3 s after the last frame. **Nothing here touches the board's flash** — this is where changing content belongs. |
| `POST` | `/p/<panel>/show {"kind":"live"}` | **A live script** (0.8.0): `name` is a script id from `/live`; `knobs` its `KNOBS` plus `fps`/`cap`. The script runs in its own worker process (`python -m ledwall.live --worker`), 8 s to start and 2 s per frame or it is killed; a script that fails answers `422 {error, traceback}` so its author (hermes) can fix it. Same evidence, same in-place knob updates, same `stop` as `stream`. Contract: [`live/README.md`](../live/README.md). |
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
| `GET` | `/firmware`, `/firmware/<panel>/code.py` | **What the boards pull for themselves** (0.11.1). The file is `ledwall.firmware.strip_source` of the image's `boards/<board>/code.py`, with `ETag`, `X-Firmware-Adler32` and `X-Firmware-Bytes` over the bytes sent; `304` on `If-None-Match`. For the M4 (0.24.0) `code.py` is a loader and the program, `app.py`, travels inside it **precompiled**: the image build runs mpy-cross on the stripped source and `ledwall.firmware.m4_bundle` appends the `.mpy` as comment lines, which the loader writes to `/m4app.mpy` and imports — CircuitPython's compiler leaves a source import's heap in pieces too small for the gif decoder (`docs/device-maintenance.md`, "Heap layout"). An image without `m4app.mpy` carries no M4 firmware (`404`). `GET /firmware` lists each panel's `{file, bytes, etag, adler32}` and, for the M4, `mpy` and `mpy_bytes`. |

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

## Limits, defaults, failure modes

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
  pulls, `m4/wear.json` for the board's flash-write ledger (0.25.0, see
  `/p/<panel>/health`), `m4/brightness.json` for the chosen brightness
  (0.27.0; absent = 1), and the same for `s3/`. Beside them, `scenes.json`,
  `presets.json` and `schedules.json` (0.26.0: the site and the rules, with
  each rule's last result). Every write is tmp-file + `os.replace`, so a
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
