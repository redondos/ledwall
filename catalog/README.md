# LED pattern catalog

Every custom pattern rendered for the 64x32 MatrixPortal wall panel is archived here
so it can be pulled back instantly instead of re-rendered.

## Quick use

```bash
/opt/data/led-patterns/ledp list             # what exists + what is LIVE right now
/opt/data/led-patterns/ledp show <id>        # full metadata
/opt/data/led-patterns/ledp restore <id>     # push it back to the display
/opt/data/led-patterns/ledp status           # live etag + which pattern it matches
/opt/data/led-patterns/ledp save <id> --name "Name"   # archive whatever is live
/opt/data/led-patterns/ledp rebuild <id>     # re-run the generator script
```

## Layout

| Path | What |
|---|---|
| `registry.json` | Metadata for every pattern: id, etag, bytes, frames, colors, tags, description |
| `gifs/<id>.gif` | The actual artifact — this is what gets re-uploaded on restore |
| `src/<id>.py` | The generator script, so a pattern can be tweaked and rebuilt |
| `verify.py` | Pixel-level checks; run before uploading anything |
| `preview.py` | ASCII-renders a frame so layout is inspectable without vision |
| `ledp` | The CLI above |

## Adding a pattern

1. Write the generator to `src/<id>.py`, output to `gifs/<id>.gif`.
2. `./verify.py gifs/<id>.gif` — must PASS.
3. Upload, then add an entry to `registry.json` with the returned `etag` and `bytes`.

`ledp list` marks any live GIF that matches no catalog entry as **uncatalogued**;
`ledp save` grabs it before it is overwritten.

## Constraints

64x32 px · GIF89a · <=700 KB · <=12 s loop · <=64 colors · `loop=0`

**The colour cap is NOT actually enforced on upload.** `unknown-2026-08-17` has 1391
colours and the server accepted it. Treat <=64 as a quality target for the panel
(it may dither badly on real hardware), not as something upload will catch for you.

## Gotchas

- **Reserve palette index 0 for black.** `Image.new("P", size, 0)` fills with index 0;
  if that is a real color the subject covers the whole panel and cannot visibly move.
- **`vision_analyze` frequently fails to receive images here** — trust `verify.py`
  and `preview.py <gif> [frame]`, which reads real pixels.
- **Distrust diagnostics before distrusting the art.** Both a hand-written
  colour→symbol ASCII mapper and `verify.py`'s original motion check (topmost
  non-black pixel per column) produced confident false failures on correct GIFs.
  `preview.py` now derives its legend from the palette, and motion is counted as
  differing pixels between frames. Confirm a failure is real before "fixing" it.
- **`rebuild` is deterministic** — regenerating from `src/` reproduces the GIF
  byte-for-byte (verified on `what-now`), so the source is a genuine backup.
- **`terminal` heredocs / script paths hit a lifecycle-guard bug**
  (`embedded null character in path`). Use `write_file` + `execute_code` with
  `subprocess.run([...])`.
- **`write_file` is confined to `/opt/data`** — `/tmp` is denied.
- **Container clock is UTC**; `ledp` dates new entries in `$LEDWALL_TZ` (IANA name, default UTC).
- **The device polls every ~45 s** — a restore is not instant, and the server
  accepting it does not prove the wall changed.
