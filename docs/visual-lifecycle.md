# How a visual is made, stored, shown, and reaches Apple Home

The path from "hermes, make a visual" (or the web UI, or a `curl`) to a
picture on a panel and an input on its Apple Home TV. Each part is
documented in detail elsewhere; this page is how they fit together.

- Server API: [Server (led-visualsgen)](visualsgen.md#server-led-visualsgen)
- Flash rules: [Untethered mode](untethered-gifs.md#untethered-mode-gif-on-flash)
- Home Assistant side (sensors, TVs, HomeKit rebuilds): the gitops repo
  `docs/services/home-assistant-ledwall.md`
- Hermes' rules: the gitops repo's `argocd/hermes/hermes-agent/skills/led-display/SKILL.md`

```mermaid
sequenceDiagram
  actor Owner
  participant H as hermes (led-display skill)
  participant V as led-visualsgen
  participant B as Board (M4 / S3)
  participant HA as Home Assistant
  participant AH as Apple Home
  Owner->>H: "make a new visual for the big screen"
  H->>V: render + PUT /catalog/ID (.gif for both sizes, metadata, .py)
  H->>V: POST /p/m4/gifs {name, catalog}  (M4: install as a slot)
  V->>B: "pull name" on the held /stream
  B->>V: download (the M4 then reloads), X-Slots report lists it
  H->>V: PUT /presets/Name {kind: gif, name, panel: m4}
  H-->>Owner: "input on LED M4 in Apple Home in ~5 min"
  HA->>V: GET /presets (every 5 min), GET /status (every 30 s)
  HA->>AH: TV accessory rebuilt, config number bumped
  Owner->>AH: picks the input
  AH->>HA: select_source
  HA->>V: re-check preset, POST /p/m4/show {preset}
  V->>B: "gif name", board proves it, 200 OK
```

## 1. Where a visual lives

| Kind | Made by | Stored | Panels |
|---|---|---|---|
| `fx` (on-board effect) | `PUT /fx/<name>.py` | the S3's own flash, as a carousel slot | S3; on the M4 only as a baked slot (below) |
| `live` (script) | `PUT /live/<id>.py` | the server; rendered and streamed to the frame port | S3 (the M4 has no frame port) |
| catalog piece | `PUT /catalog/<id>.gif` + `PUT /catalog/<id>` + `PUT /catalog/<id>.py` | the server's library, one asset per panel | both; showing one is a bake (one flash write) |
| slot (`gif`) | `POST /p/<panel>/gifs` from a catalog piece or a bake of a live script, a pattern or (0.20.0) an effect, fitted to the panel | that board's flash. The server owns it: the budget is the board's own free space, max 12 files | both |
| preset | `PUT /presets/<Name>` | the server; a named show spec, optionally pinned to a panel | the panel it's pinned to, or both |

Hermes, the web UI (knob sheet, Slots tab) and the API all write the same
stores.

**One home per visual (0.22.0).** A visual made through the API lives on the
server's PVC (`led-visualsgen-data`, `/data/fx`, `/data/live`,
`/data/catalog`) and, for an effect, on the S3's flash. That is its only
home: it never goes into this repo. The off-site copy is the cluster's
backup (velero daily, 30 days; weekly, 90 days; mirrored to Backblaze B2).
Everything in `fx/`, `live/` and `catalog/` here was written in the repo and
ships in the image. When a name exists in both, the PVC copy wins: a live
script or catalog piece written over a seed's name overrides it. An effect
cannot be pushed over a seed's name (`409`).

### Why there is no git mirror (decided 2026-10-27)

From 0.8.6 to 0.21.0 the server pushed every authored file to the `fx-inbox`
branch and kept one pull request open against `main`. Merging it made the
piece a seed. The owner removed it after #1450 (the gitops repo) because:

- **The pull request gated nothing.** An effect is on the board before the
  PR exists, and closing the PR left it running. It was a record, not a
  control.
- **Merging created two homes, and the PVC copy always won.** Six effects
  merged in PR #3 (`caustics`, `chladni`, `cyclic`, `lava_lamp`, `moire`,
  `neon_tunnel`) stayed on the PVC, byte-identical, and kept shadowing the
  repo. So no repo change to them could ever load: 0.20.0's `WARMUP_S` on
  `cyclic` was the first one lost. Fixing that would have needed history
  lookups against GitHub and a new path for hermes to edit an adopted piece,
  which is more code for a gate that does not gate.
- **The PVC is already backed up off-site**, so the mirror's durability
  argument was already covered.
- **It was the namespace's only internet path**: a GitHub token held in
  OneCLI and an egress rule to it, in the most closed namespace in the
  cluster.

What was given up: a diff of every version hermes wrote, and copies older
than the backup window. If those start to matter, the cheap way back is a
history-only branch that is never merged, so the one-home rule holds.

On removal, every file the mirror had merged was checked byte-for-byte
against the PVC before it left `main`: 6 effects, 6 live scripts and 3
catalog pieces with their registry entries, all identical to the versions
the mirror merged. One had changed in the repo since: `fx/cyclic.py` gained
`WARMUP_S = 20` in 0.20.0. That version was pushed to the server first
(`PUT /fx/cyclic.py`, which also rewrote the S3's copy), so the PVC holds it
byte-for-byte. A fresh backup of the namespace was taken first
(`visuals-pre-mirror-removal-20261027`, kept 90 days). All of them stay in
this repo's history. The OneCLI agent, its token and the pod's proxy wiring
were kept for future use, owner's choice.

**Every catalog piece has an asset for both panels.** The 64×32 master is
row-doubled for the S3 by the server. When doubling would distort it, hermes
also uploads a 64×64 version. Hermes puts a piece only on the panel it was
asked for, and says the other size is in the library. It never shows,
installs or saves a preset for the other panel on its own: the owner's
choice, 2026-10-26.

**Each one keeps a history**, shown by the ⓘ on its tile and served at
`GET /info/<kind>/<id>` (0.17.0; the last three parts 0.18.0):

- **What the server saw**: when each write arrived, how many there were, and
  who connected. Reverse DNS names a pod: hermes' pod resolves to
  `…hermes-agent.hermes.svc.cluster.local`, shown by the name
  `$LEDWALL_CALLER_NAMES` gives that namespace. The web UI
  arrives through the ingress, and `kubectl port-forward` arrives from
  loopback.
- **What the author says**: agent, model, the prompt verbatim, where and when
  it was asked, and notes. Hermes sends it with `PUT /info/<kind>/<id>` right
  after making something. The server cannot check it, and the dialog says so.
  The model is hermes' LiteLLM route (`opus`, the newest Opus that
  claude-bridge resolved), not a version number, which hermes cannot see.
  When hermes says which **session** asked for it, the session is a link to
  that session's trace in Langfuse (gitops #1430): model and tool calls,
  timings, tokens, a notional cost, and no text. The server adds
  `declared.session_url` from `$SESSION_LINKS`
  (`{"<namespace>": "https://…/{session}"}`). The lookup is keyed by the
  namespace the server attributed the `PUT` to, so it ignores whatever agent
  name the author typed: only hermes' pod gets a link, and a private
  agent whose sessions are never traced never does. The browser opens Langfuse
  itself, behind Cloudflare Access. This server holds no Langfuse key and
  never fetches the URL.
- **On the panels**: per panel, when it last came on and went off, and how
  many times it was shown. Read every 5 s from what each board reports, so it
  also sees the carousel moving by itself and every scene step. A board gone
  for more than 60 s counts as dark; a reconnect inside that does not, and
  in the first 5 min after a server restart a board not back yet closes
  nothing.
- **Flash writes**: every time it went into a board's flash: a served loop
  the board fetched (a `200` to its own request, which carries
  `X-Flash-Free`; the UI's thumbnails do not), a slot install (the board's
  first report listing the slot after the server told it to pull one; the
  pull request itself looks like any browser's), an effect pushed to it.
  That is the wear the [flash-wear rule](server-mode.md#flash-wear--the-pattern-to-avoid) is about. A loop a board on
  USB fetches and throws away still counts: the board does not say.
- **Timing** (0.19.0): *took* is asked (the author's `asked_at`, your
  message's own timestamp) to the first save (the server's). *On the panel*
  is asked to the first time a board showed it; the first showing per panel
  is kept however often it comes round again. *Refined* is the first save to
  the last write. Each figure appears only when both ends are real: never from
  a file's time, never for a piece made before the server kept records (a
  backfilled `asked_at` has no first save to measure to), never for presets
  and scenes, and not when the reported ask is after the first save (a wrong
  match, not a negative duration).
- **Tries** (0.19.0): uploads the server refused for their content (413 too
  big, 422 does not decode, validate or render) before the first one that
  worked, and since. A bad name is not counted. Refusals for an id that has
  never worked are held in memory only, so a typo leaves nothing behind.

Seeds show their registry date and build notes. Pieces made before 0.17.0
show only their file time, and shown/flash counts start at 0.18.0.

## 2. Showing a library piece

`POST /p/<panel>/show {"kind":"catalog","name":ID}` publishes the panel's
asset as that panel's served loop. The board downloads it (one flash write)
and plays it from its **server slot**. A board on an effect, a gif or black
would download the file and keep playing what it was on, so the server also
queues `server`. It does this unless the board's last report already says
`server`, and the line waits for the board's next hold if it holds none
right now: the S3 on a live script, a reconnect, or a server restart before
its first report.

The show **lands** only on the board's own evidence: the download of the new
etag, plus a fresh report on `server` from any board that reports slots.

This is since 0.16.8/0.16.9. Before, on 2026-10-26, the S3 downloaded
`dino-night-run`, stayed on the `cyclic` effect, and `/show` answered
`200 landed`.

Measured on the S3 after the fix: from `aurora`, `queued: ["server"]`,
`landed` in 11.2 s.

## 3. Which presets become Apple Home inputs

Each panel is an Apple Home TV (`LED S3`, `LED M4`): the tile is
`/p/<panel>/power`, the inputs are presets. A preset is an input of a panel
when it is pinned there (or unpinned) **and** switching to it costs no flash
write:

- `server`;
- an `fx` or `gif` the board lists in its own slot report;
- on the S3, a `stream` or `live`.

Bakes (`pattern`, `catalog`) and `black` never are. So:

- **A new S3 effect or live script** → hermes saves a pinned preset → input of
  `LED S3`.
- **A new piece for the M4** → hermes installs it as a slot, then saves a
  `gif` preset → input of `LED M4`.
- **A catalog piece shown on the S3** → not an input: the S3 has no slot
  install yet (TODO 14). Hermes says so and can offer to write the idea as an
  effect.

## 4. How an input list reaches Apple Home

HA polls `/presets` every 5 min and `/status` every 30 s. When a panel's
input list changes, HA's HomeKit rebuilds that TV by itself. When the change
lands while the panel shows **No Response** (no held stream, e.g. the M4
rebooting mid-install), HA skips the rebuild; a gitops-repo automation catches
that 2 min after the panel returns.

A rebuild keeps the pairing, room, Home-view position and input names set in
the Home app. Renaming a preset makes a new input, though, so a Home-app name
on the old one does not carry over.

## 5. Tapping an input

HA re-reads the preset from `/presets`. If it has since become a bake, moved
to the other panel or been deleted, HA stops with an error and nothing reaches
the board. Otherwise HA sends `POST /p/<panel>/show {"preset": …}`, and the
server answers `200` once the board reports the change.

## Limits

- **Slots full**: 12 files, or not enough `free_bytes`. Hermes then shows the
  piece as a catalog bake (not an input) and asks what to drop. It never
  drops a slot on its own.
- **Slot names**: an install under an existing name replaces that slot
  silently. Hermes checks `GET /p/<panel>/gifs` first.
- **M4 firmware 0.15.0** keeps the slot *number* across a slot change, so
  adding or dropping a file that sorts before the current one moves the
  panel. Keep-by-name returns only after on-board heap measurement (TODO 17).
  The S3 already keeps its slot by path.

## When a new visual doesn't show up

Work down the chain; the first step that's wrong is the cause.

```bash
S=http://127.0.0.1:18080   # kubectl port-forward -n visuals svc/led-visualsgen 18080:8080
curl -s $S/catalog/<id> | jq '{assets}'                     # both "m4" and "s3"?
curl -s $S/presets | jq '.presets["<Name>"]'                # exists, right kind, right panel?
curl -s $S/p/m4/gifs | jq '.slots[] | {name, on_board}'     # slot on the board? (or p/s3)
curl -s $S/p/s3/status | jq '{current, now: .now.key}'      # what the board says it plays
```

- Asset missing for a panel → re-upload the GIF at that geometry.
- Preset missing or wrong → fix it in the web UI or with `PUT /presets`.
- `on_board: false` → the board hasn't fetched it yet; see [Server
  (led-visualsgen)](visualsgen.md#api), the `/p/<panel>/gifs` rows.
- All right here but not in the Home app → the HA side; see the gitops repo
  `docs/services/home-assistant-ledwall.md` → "Adding, renaming or removing a
  preset".
