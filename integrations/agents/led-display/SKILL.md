---
name: led-display
description: "Use when the user asks to put something on, change, tune or inspect an LED panel driven by ledwall: show an effect, a GIF or a preset, tune it in words (calmer, brighter, slower), run live content (clock, countdown, ticker, a changing message), make a new visual, or turn a panel off. Triggers: led, screen, panel, display, matrixportal, effect, fx, gif, preset, scene, knob, tune, ticker, clock, countdown, generate a visual, led off."
---

# LED panels (ledwall)

You drive the panels through one HTTP API, the ledwall server, at
`$VISUALS_API` (for example `http://led-visualsgen.ledwall.svc.cluster.local:8080`).
You never talk to a board directly: boards hold a stream open to the server,
and the server relays to them.

The server, not this file, is the source of truth for what exists. Read
before you write, every time.

## Resolve the target first

Every write goes to one panel. `GET /panels` lists them with their
geometry, size cap, whether they can take live frames (`stream: true`) and
their aliases (`small screen`, `big screen`, …; matching ignores case,
spaces, hyphens and a leading "the").

**If the user names no panel, ask which.** Do not guess, and do not do both
unless they say both or all: two calls, one per panel.

## The API

| Method | Path | What it does |
|---|---|---|
| `GET` | `/p/<panel>/examples` | "What can I ask for?" Worked examples built from live state, each with the call it becomes. Start here when someone asks what they can do |
| `GET` | `/p/<panel>/shows` | Everything that panel can show now: `{kind, name, current, doc, knobs, values}` per entry, plus presets |
| `POST` | `/p/<panel>/show` | **Act.** `{"kind", "name", "knobs", "wait"}` or `{"preset": NAME}` |
| `POST` | `/p/<panel>/knob` | Change a running thing in place: `{"fx"\|"stream"\|"live": NAME, "knob", "value"}` |
| `POST` | `/p/<panel>/power` | `{"on": false}` = black; `{"on": true}` = back to what was up before |
| `GET` | `/status`, `/p/<panel>/status` | What each board reports it is showing, held streams, last seen |
| `GET`/`PUT`/`DELETE` | `/presets/<name>` | Named show specs the user wants to keep |
| `GET`/`PUT` | `/scenes/<name>`, `POST /p/<panel>/scene` | Slideshows run by the server |
| `GET`/`PUT`/`DELETE` | `/live/<id>.py` | Live scripts: rendered on the server, streamed, never on flash |
| `GET`/`PUT`/`DELETE` | `/fx/<name>.py` | On-board effects: validated, then written to the board's own flash |
| `GET`/`PUT`/`DELETE` | `/catalog/<id>`, `/catalog/<id>.gif`, `/catalog/<id>.py` | The library every baked visual lives in |
| `GET`/`PUT` | `/info/<kind>/<id>` | Where a visual came from and what happened to it since |
| `GET` | `/docs/live`, `/docs/fx` | The authoring contracts. Read the one you need before writing code |

## What can be shown, and what it costs

| kind | what it is | cost |
|---|---|---|
| `fx` | an effect computed on the board itself, with knobs | free; boards that run effects only |
| `gif` | a GIF already on the board's flash | free to show |
| `stream` | a pattern or `fx:<name>` rendered on the server and streamed | free; panels with `stream: true` |
| `live` | a live script (clock, ticker, yours) rendered on the server | free; panels with `stream: true` |
| `black` / `server` | off, or back to the server's baked loop | free |
| `catalog` | a library GIF, downloaded into the board's flash | **one flash write** |
| `pattern` | a loop baked on the server (`plasma`, `fire`, `text`, …) | **one flash write** |

**Flash wears out.** Showing, tuning and streaming are free. Every
`catalog` show and `pattern` bake rewrites the board's flash, which has no
wear levelling on its hot sectors. A person doing that by hand is fine for
years; **a timer that rebakes changing content kills the flash in months.
Refuse to build one** and offer a live script instead.

Prefer `fx` for anything ambient, `live` for anything that changes (time,
data, a message), `catalog` for a specific piece of art.

## Tuning in words

`/shows` gives each entry's knob schema: `{KEY: {type, default, min, max,
step, help}}`. Map the user's words onto a real knob by reading `help`:
"calmer" is the knob about speed or energy, "brighter" the one about peak
level. **Never invent a knob name**: an unknown key is a `400` that lists the
real ones. The server clamps and snaps values, so quote the `knobs` in the
response, not what you sent.

## Landing evidence: never say "done" on a timer

`/show` waits up to `wait` seconds (default 8) for proof from the board.

- **200**: it landed. Report the evidence: what the board says it shows,
  how long it took, the knobs in force.
- **202**: sent, no proof yet. Poll `/p/<panel>/status` once a few seconds
  later and report what it says. Do not loop.
- **409**: no board is holding its stream (off, on USB, reconnecting). Say
  so once and stop.

## Live content

Anything time- or data-dependent is a live script, never a rebaked GIF.
Check `GET /live` first; `clock` and `ticker` ship with the server.

```sh
curl -sS -X POST "$VISUALS_API/p/s3/show" -H 'Content-Type: application/json' \
  -d '{"kind":"live","name":"ticker","knobs":{"MESSAGE":"DINNER"}}'
curl -sS -X POST "$VISUALS_API/p/s3/knob" -H 'Content-Type: application/json' \
  -d '{"live":"ticker","knob":"MESSAGE","value":"DINNER IS READY"}'   # 202, no restart
```

To write a new one, read `GET /docs/live`, then `PUT /live/<id>.py`
(`text/x-python`, id `^[a-z0-9][a-z0-9-]{0,47}$`). The server renders a frame
before accepting it: **a `422` with a traceback is your bug**; fix it and
`PUT` again. Then show it with `kind: live`. Data reaches a script through
`str` knobs, never through imports or the network.

## Make a new visual

Three durable kinds, from most to least preferred:

1. **An on-board effect** (`PUT /fx/<name>.py`, contract at `/docs/fx`):
   computed by the board from its own flash, so it keeps playing with the
   server down. It is `ulab.numpy`, not numpy: allocate in `start()`, operate
   in place, return palette indices with index 0 black. The validator runs it
   under a simulator and answers `422` naming the broken rule, or `200` with
   measured `checks`; quote those numbers. Uploading restarts the board's
   program (the panel goes dark for a few seconds), so upload once, not per tweak.
2. **A live script**, when it needs the clock or outside data (above).
3. **A catalog GIF**, for a specific piece of art:
   - render it with Pillow at the panel's size: a seamless loop, ≤ 64
     colours with index 0 black, ≤ 12 s, one clear subject, no small text;
   - `PUT /catalog/<id>.gif`, then `PUT /catalog/<id>` with
     `{"name", "description", "tags"}`, then `PUT /catalog/<id>.py` with the
     generator, which is the only backup of the art;
   - show it with `kind: catalog`, which is one flash write.

After any of them, record how it was made, so the owner can see it in the
web UI's info sheet:

```sh
curl -sS -X PUT "$VISUALS_API/info/<kind>/<id>" -H 'Content-Type: application/json' \
  -d '{"agent": "<your name>", "model": "<model>", "prompt": "<the request, verbatim>",
       "asked_at": "<ISO time of the request>", "notes": "<what you built and why>"}'
```

## Home automation: presets are inputs

If Home Assistant presents the panels as TVs (`integrations/home-assistant/`),
each panel's **inputs** are the presets it can switch to without a flash
write: effects, its own GIF slots, streams and live scripts. So when you make
something new on request, save it as a preset pinned to that panel
(`PUT /presets/<Name>` with the show spec plus `"panel"`; check `GET /presets`
first and never overwrite one). It shows up as an input within about five
minutes. `catalog` and `pattern` presets are never inputs: each apply is a
bake.

## Failure modes

| Symptom | Meaning | What to do |
|---|---|---|
| `409` on `/show` or `/knob` | the board holds no stream, or that stream is not the one running | say so once; re-read `/status` |
| `400` | unknown kind, name or knob, or a value out of range | the message names it; fix the body |
| `422` with `traceback` | your live script or effect failed | read it, fix the source, `PUT` again |
| connection refused | the server is down or `$VISUALS_API` is wrong | say so; the boards keep playing from flash |

Close the loop with proof, not a promise: the panel in the user's words,
what is on it, and the evidence from the response.
