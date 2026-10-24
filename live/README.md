# Writing a live script

A **live script** is a small Python module that renders frames on the server
and is streamed to the panel over WiFi — nothing is baked, nothing is written
to the board's flash, so this is the place for anything that changes:
clocks, countdowns, tickers, "what's playing", data someone keeps pushing in.
(The HARD RULE against rebaking changing content exists because GIF bakes
wear the flash. Live scripts don't touch it.)

The scripts in this directory are the seed set baked into the image
(`clock.py`, `ticker.py`). New ones go to the server with
`PUT /live/<id>.py` and run from there — that is what hermes does when asked
for something live. `ledwall/live.py` runs them; this page is the contract.

## The contract

```python
"""One line saying what it shows. Shown in the UI as the description.

Everything after that first line is **your notes**, in markdown, and the UI
shows them in the tune sheet under "how it works". Write them: what the
maths or the idea is, what each knob does to the picture, what is worth
trying, what you tried that did not work. They travel inside this file, so
whoever opens it in a year — a person, or you again — gets your reasoning
along with your code.
"""
import numpy as np

FPS = 10          # frames per second you want; the streamer paces to it (≤ 30)

MESSAGE = "HI"    # knobs are module globals with a row in KNOBS …
SPEED = 1.0
COLOR = "amber"
KNOBS = {         # … and the UI, hermes and curl can change them while it runs
    "MESSAGE": (200, "str", "the words"),                       # str: (max_len, "str", help)
    "SPEED":   (0.1, 5.0, 0.1, "frame", "how fast"),            # int/float: (min, max, step, scope, help)
    "COLOR":   (["amber", "white"], "enum", "text colour"),     # enum: (options, "enum", help)
}

def start(geo):             # geo.width, geo.height (64x64 for the S3); allocate here
    return State(geo)       # anything with .frame(t)

class State:
    def frame(self, t):     # t: seconds since start; return (H, W, 3) uint8 RGB
        ...
```

- `frame(t)` returns a numpy array shaped `(geo.height, geo.width, 3)`. uint8
  is what the panel takes; a float array in 0..1 or 0..255 is converted.
- Read knobs from the module globals **inside `frame()`** (that is what makes
  them live). `scope` means the same as for effects: `frame` = read per frame,
  `start` = the runner calls `start(geo)` again after a change.
- Use `time.time()` for wall-clock content (clock.py does); the pod runs on
  UTC, so keep a timezone knob. Use `t` for animation.
- Pillow and numpy are there (fonts: DejaVu Sans / Sans Mono, Bold). Nothing
  else is promised; the pod has no internet. Data comes *in* through knobs
  (`str` knobs hold up to 200 characters) — hermes or curl sets them.
- Dark by construction, as everywhere on this wall: mean level in the low
  tens out of 255. The panel is in a bedroom.
- The docstring is two things at once: **first line = the caption**, the rest
  = **the notes** the tune sheet shows under "how it works". Headings,
  bullets, fenced code and inline `code`/`**bold**` render; the rest reads as
  plain text. One line and nothing else is a visual nobody can maintain —
  `GET /live/<id>` returns `{doc, notes, knobs, fps}`, and a missing `notes`
  is visible to everyone.

## What the runner guarantees, and demands

The script runs in **its own process** (`python -m ledwall.live --worker`),
one per running stream. The server talks to it over pipes: `set` lines for
knob changes, a `frame` request per frame, raw bytes back.

- Import + `start()` + first frame must finish within 8 s, and every frame
  within 2 s, or the process is killed and the stream ends with the
  traceback in `status.stream.error`. A hung script cannot take the server
  with it.
- An exception in `frame()` ends the stream with the traceback.
- `PUT /live/<id>.py` starts the script once, renders frame 0 and stops it;
  a failure is a **422 with the traceback** so the author can fix it. Only
  a script that rendered is listed.

## Working loop

```sh
uv run python -m ledwall.live live/clock.py --gif /tmp/c.gif         # schema, timing, a GIF to look at
uv run python -m ledwall.live live/ticker.py --set MESSAGE="HOLA" --set COLOR=cyan --gif /tmp/t.gif
curl -T live/ticker.py -H 'Content-Type: text/x-python' $S/live/ticker.py   # 200 {knobs, doc, fps} or 422 {error, traceback}
curl -X POST $S/p/s3/show -d '{"kind":"live","name":"ticker","knobs":{"MESSAGE":"DINNER"}}'
curl -X POST $S/p/s3/knob -d '{"live":"ticker","knob":"MESSAGE","value":"DINNER IS READY"}'
```

In the UI: the **Live** tab lists scripts beside the stream patterns, with
the same tune sheet (text knobs get a text field, enums a select).
