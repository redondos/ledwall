# Task brief: led-picker → send GIFs to both LED panels

Paste-ready brief for hermes. Everything it needs is here; it starts with no
context from the session that produced it.

---

## What you own

`led.example.com` / `led.example.home` = the **led-picker** app you
deployed in namespace `hermes`. It has no git home — its source lives only in
ConfigMaps, which is why a repo grep will not find it:

| Object | Holds |
|---|---|
| `cm/led-picker-app` | key `app.py`, the whole application (stdlib only, no pip deps) |
| `cm/led-picker-catalog` | key `registry.json` — 16 `patterns` + 5 `builtins` |
| `cm/led-picker-gifs` | `binaryData`, 16 hand-made GIFs, **all 64×32** |
| `deploy/led-picker` | `python:3.12-alpine`, env `VISUALS_API`, `CATALOG_DIR=/catalog`, `PANEL_ID` |

It is a **peer client** of `led-visualsgen`, not a layer in front of it. Three
things write to that server independently: you, the `led-display` skill, and
the server's own web UI at `visuals.example.com`.

## Goal

A target selector in the picker UI: push a catalog GIF or a builtin to **m4**,
**s3**, or **both**.

## The constraint that decides the design — measured, do not re-derive

- Every one of the 16 catalog GIFs has a **64×32** logical screen. The S3 panel
  requires **exactly 64×64**; a 64×32 upload to `s3` is rejected `422`.
- `cm/led-picker-gifs` is **660,344 bytes serialized = 63% of the 1 MiB etcd
  object limit**. A second image set will not fit inside it.
- A letterboxed 64×64 set — art centred, black bands top and bottom,
  re-quantised to 32 colours — measures **255,727 bytes decoded ≈ 341 KB as
  base64 ≈ 33% of the limit**. It fits comfortably in a ConfigMap **of its own**.
  (It is *smaller* than the 64×32 originals because the re-encode is more
  aggressive than whatever produced them.)

**So: create a second ConfigMap `led-picker-gifs-s3` and mount it at
`/catalog/gifs-s3`.** Do not try to extend the existing one.

Letterboxing means the art occupies the middle 64×32 band of the S3's square
and the rest is black. That is the honest cheap option. Re-rendering each piece
at true 64×64 looks better and is a much bigger job — if you want it, say so
rather than silently shipping upscaled mush.

## The API you are calling (led-visualsgen 0.3.0)

Base URL is `$VISUALS_API`. Never hardcode it.

| Method | Path | Notes |
|---|---|---|
| `GET` | `/panels` | Registry: `panel`, `label`, `width`, `height`, `geometry`, `cap_bytes`, `aliases`. **Absent before 0.3.0 — use it as the version probe.** |
| `GET` | `/status` | All panels: `{"panels": {"m4": {...}, "s3": {...}}}` |
| `GET` | `/p/<panel>/status` | One panel, **flat**: `bytes`, `etag`, `source`, `updated_at`, `geometry`, `cap_bytes`, `device` |
| `GET` | `/p/<panel>/current.gif` | That panel's live GIF. `404` if never baked |
| `PUT` | `/p/<panel>/current.gif` | Upload, `Content-Type: image/gif` |
| `POST` | `/pattern` | Multi-target bake. **`targets` is REQUIRED** |
| `POST` | `/p/<panel>/pattern` | Single-panel bake; sending `targets` here is a `400` |
| `GET` | `/healthz` | Liveness only, says nothing about content |

Panel ids are `m4` (64×32) and `s3` (64×64). Aliases resolve in the path and in
`targets`, case- and separator-insensitively: `big`/`old`/`64x32`/`wall` → m4,
`small`/`new`/`64x64` → s3. `big` is the 64×32 board on purpose — physical size,
not pixel count.

### Four breaking changes from the version you built against

1. **`PUT /current.gif` unscoped is gone → `404`.** Use `PUT /p/<panel>/current.gif`.
2. **`POST /pattern` without `targets` → `400`.** There is deliberately no
   default: a bake must never quietly land on the wrong panel.
3. **`GET /status` changed shape** to a `panels` map. The old flat body is now
   at `/p/<panel>/status`. This one fails *silently* — read the wrong one and
   your device-health badge goes blank with no error.
4. `GET /current.gif` and `GET /stream` unscoped still work and always will —
   they are permanent aliases for `m4`'s, because that board is on a wall with
   no OTA path. **They are for the firmware. Do not use them.**

### Response shapes

`POST /pattern` always returns a `results` map keyed by panel id, even for one
target:

```json
{"results": {"m4": {"etag": "\"ab..\"", "bytes": 172374, "seconds": 6.0, "source": "pattern"},
             "s3": {"etag": "\"cd..\"", "bytes": 226498, "seconds": 6.0, "source": "pattern"}}}
```

- **200** — every target succeeded.
- **207** — *mixed*: some landed, others did not, each failed entry carrying its
  own `error` and `status`. Report both outcomes; retry only what failed.
- **413** — over that panel's cap: `min(cap_bytes, that board's live free
  flash)`. 700 KB for m4, 3 MB for s3.
- **422** — not a decodable GIF, or the logical screen is not that panel's exact
  geometry.
- **400** — bad params, unknown target, or missing `targets`.

Builtin generator names: `particles`, `fire`, `plasma`, `sweep`, `text`
(`text` needs a `text` field). The server renders each target at its own
geometry, so **builtins already work on both panels with no new assets** — that
is your cheapest first milestone.

## What is already done in app.py — build on it, don't redo it

The app was migrated so 0.3.0 would not break it:

- `PANEL_ID` env, default `m4`.
- `api_prefix()` — probes `GET /panels` once per 60 s and returns `"/p/m4"` on
  0.3.0+ or `""` on 0.2.x. Discovery, not configuration, so the server and this
  app can deploy in either order.
- `purl(leaf)` — every server call goes through it.

Your job is to widen this from **one panel per process** to **a target chosen
per request**. Keep the discovery probe.

## Work items

1. **Assets.** Generate the letterboxed 64×64 set from the 16 originals and put
   it in a new `cm/led-picker-gifs-s3`. Needs Pillow — if your container has no
   image library, ask for the set to be baked rather than shelling out to
   something unverified. Pad, never stretch: centre the 64×32 art vertically on
   a black 64×64 canvas, quantise to 32 colours, preserve frame durations and
   `loop=0`.
2. **Registry.** Give each `patterns` entry a per-panel asset map, e.g.
   `"assets": {"m4": "disco-ball.gif", "s3": "disco-ball.gif"}`, resolved
   against `/catalog/gifs` and `/catalog/gifs-s3`. An entry with no `s3` asset
   must be *unselectable* for s3 in the UI, not a 422 at click time.
3. **app.py.**
   - `POST /api/restore/<id>` takes a target (`m4` | `s3` | `both`) and PUTs the
     right asset to each `"/p/<panel>/current.gif"`.
   - `POST /api/text` and builtin restores pass `targets` straight through to
     `POST /pattern` — one call, both panels.
   - Aggregate per-panel outcomes and surface `207` honestly.
   - **The live badge is now per panel.** It identifies what is showing by
     hashing the live bytes — keep that (the etag is a version token, not a
     content digest) but hash each panel against *its own* asset set. Comparing
     m4 bytes to the 64×64 set will never match.
4. **UI.** A Both / M4 / S3 selector, per-panel live previews at native size,
   and a partial-failure state that names which panel failed and why.
5. **Deployment.** Mount the new ConfigMap; drop `PANEL_ID` if target becomes
   fully per-request.

## Acceptance

- Restore one catalog GIF to m4 only → s3's `etag` and `updated_at` unchanged.
- Restore to s3 only → m4 unchanged.
- Restore to both → one `200`, two changed etags, each panel's asset at its own
  geometry.
- A builtin to both → one `POST /pattern` with `targets: "both"`, not two calls.
- Force a `207` (e.g. one panel over cap) → UI names the failed panel; the
  successful one still shows as landed.
- `GET /p/s3/current.gif` returns a **64×64** GIF after an s3 restore.
- The picker still works against a 0.2.x server (probe returns `""`) — do not
  regress the discovery path.

## Rules

- **Never rebake changing content on a timer.** The panels' flash is FAT with no
  wear levelling, ~100k erases on hot sectors. A cron rebaking a clock face
  kills the display in months. Identical re-bakes are free *for four of the five
  generators*: `fire` calls `np.random.default_rng()` **unseeded**, so every
  `fire` bake is a new etag and a full flash write. Do not offer a periodic
  refresh built on `fire`.
- Do not use, alias, or "clean up" the unscoped `/current.gif` and `/stream`.
- Do not upload a 64×32 image to `s3`, or a 64×64 to `m4`.
- Writes are **last-writer-wins per panel** with no locking between the three
  writers. Read status before telling anyone what is on a panel.
- Keep app.py stdlib-only if you can; if the Pillow dependency is unavoidable
  for step 1, do that work outside the request path and ship the result as data.
