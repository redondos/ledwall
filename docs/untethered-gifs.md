# Untethered mode (GIF on flash)

The board has 2 MB of flash (~1.34 MB usable for GIFs alongside the
weather-display leftovers). Every test pattern exports as a seamless loop; the
playlist in `catalog/gifs/` is what lives on the device (1.02 MB of the budget). The
numeric filename prefixes fix the button order:

| Button order | File | Pattern | Loop | Size |
|---|---|---|---|---|
| 0 | `catalog/gifs/0-particles.gif` | `particles` (no caption) | 6 s exact | 168 KB |
| 1 | `catalog/gifs/1-lastcall-particles.gif` | `text --bg particles` | 6 s exact | 168 KB |
| 2 | `catalog/gifs/2-lastcall-sweep.gif` | `text --bg sweep` | 6 s exact (three 2 s bar sweeps per text cycle) | 106 KB |
| 3 | `catalog/gifs/3-lastcall-plasma.gif` | `text --bg plasma` | 12 s exact (2 text cycles per plasma period) | 392 KB |
| 4 | `catalog/gifs/4-lastcall-fire.gif` | `text --bg fire` | 6 s, 0.5 s crossfade wrap | 208 KB |

`particles` is a drifting swarm on black, in the spirit of the Sparkles channel
in `integrations/chromatik/MatrixPortal.lxp`: warm sparks travel in straight lines with a
perpendicular wobble and a brightness pulse, each glow stretched along its own
direction of travel so the motion reads on the panel. Positions wrap on the
panel torus (a spark leaving the right edge glows back in on the left), and
every motion completes a whole number of cycles per 6 s loop, so the wrap is
bit-exact with no crossfade and no trail buffer.

## Switching patterns with the side buttons

```sh
scripts/sync-gifs.sh          # the S3 only: copy the whole playlist to its /gifs/
```

Then, with no Mac attached (or attached but not streaming), **UP** = next and
**DOWN** = previous through a wrapping carousel:

| Position | Shows |
|---|---|
| black | panel off — but buttons, streaming and server polls all stay live |
| server | the cached `/server.gif` (present whenever one has been fetched) |
| gifs | every `/gifs/*.gif`, alphabetical — the `0-`/`1-` prefixes pin the order |

- The device polls the buttons once per GIF frame, so a press lands within
  ~40 ms; in the black slot, within ~50 ms.
- **A fresh bake always jumps the carousel to the server slot** — sending
  content from hermes/the web app overrides whatever was selected, including
  black. Manual selections stick until the next new bake.
- The position is stored in `microcontroller.nvm[2]`, so it survives
  unplugging — black included: a board you turned "off" comes back off.
  (`nvm[0]` belongs to the weather display, `nvm[1]` to the retired
  pre-carousel firmware.) It is an *index* into the sorted carousel, so a
  server `pull`/`drop` that adds or removes a file sorting ahead of the
  current one leaves the panel on someone else's gif (2026-10-26). A by-name
  fix shipped in 0.16.0–0.16.6 went back out with the rest of that firmware
  (see "Heap fragmentation" below). Until it returns, re-`show` the gif after
  such a change.
- Buttons do nothing while the bridge is streaming — the host owns the picture
  then. The remembered position returns 3 s after the stream stops.
- `scripts/sync-gifs.sh catalog/gifs-s3/0-particles.gif …` syncs a subset to the
  S3. The script refuses to copy more than fits and replaces the previous
  playlist wholesale — and it refuses the M4 outright, whose `/gifs` the server
  owns (Slots tab, `POST /p/m4/gifs`, `DELETE /p/m4/gifs/<name>`; it can also
  list and drop files it did not put there).
- Single-GIF layout still works: with no `/gifs/` directory the carousel is
  black → server → `/play.gif`.

Re-export or roll your own (no device needed):

```sh
uv run ledwall --test particles --gif catalog/gifs/0-particles.gif --gif-colors 32
uv run ledwall --test text --text "LAST CALL" --bg particles \
    --gif catalog/gifs/1-lastcall-particles.gif --gif-colors 32
uv run ledwall --test text --text "LAST CALL" --bg sweep \
    --gif catalog/gifs/2-lastcall-sweep.gif
uv run ledwall --test text --text "LAST CALL" --bg plasma \
    --gif catalog/gifs/3-lastcall-plasma.gif --gif-colors 32
uv run ledwall --test text --text "LAST CALL" --bg fire \
    --gif catalog/gifs/4-lastcall-fire.gif --gif-colors 32
```

`code.py` auto-reloads and loops the GIF from flash — after that the board
runs standalone on any USB power source, no Mac required. When the bridge
starts streaming, the device switches to live mode automatically and falls
back to the GIF 3 seconds after the stream stops.

How looping works:

- **Exact loops.** `sweep` (bar at 32 px/s crosses 64 px in 2 s), `plasma`
  (wave rates are integer harmonics of 2π/12 s), `particles` (every drift,
  wobble and pulse completes whole cycles in 6 s), and static `text` (6 s cycle,
  lcm'd with the background period) repeat frame-for-frame, so the wrap is
  invisible by construction.
- **Crossfade wrap.** `fire` is stochastic and a marquee's scroll period is
  arbitrary, so the export renders `--seconds` (default 6) plus pre-roll frames
  and dissolves the tail into them over `--gif-crossfade` seconds (default
  0.5, `0` disables). Measured wrap discontinuity for `fire.gif` is *below* the
  average frame-to-frame delta, i.e. the seam is hidden in the turbulence.
- **Timing.** `--gif-fps 25` by default; GIF delays are centisecond-quantized,
  so use 10/20/25/50. On-device decode matches the export rate for every
  playlist entry (`gif: 25.1 fps`), including 300-frame full-screen plasma —
  the M4 keeps up.
- **Size.** `--gif-colors N` sets the per-frame palette; it is the main lever
  for fitting the playlist, which is why the current five entries are exported
  at 32 (the caption stays pure white either way). 12 s of plasma-with-caption
  is 542 KB at 64 colors, 392 KB at 32. The panel runs `bit_depth=4`
  (16 levels/channel), which by itself costs 7.4/255 mean error, so 64 colors
  (+1.9) is free and 32 (+4.0) is still below the hardware's own quantization.
- **Out of space?** `/lib` and `/fonts` on the device (855 KB) belong to the
  old weather display, not to matrix-stream — deleting them doubles the GIF
  budget, and `../backups/CIRCUITPY-20260815/` restores them.

## Power (read this before unplugging)

The board has **no battery**: unplugging = off, screen dark. The GIF lives
on flash and resumes automatically ~2 s after power returns — from *any*
USB-C power source, Mac not required.

Power budget matters: the MatrixPortal drives the panel straight from USB
VBUS, and a 64×32 panel can draw well over 1.5 A on bright frames. Use a
**5 V / 2 A+ wall adapter** and a real cable. Weak sources brown the board
out during panel inrush, which drops CircuitPython into safe mode
(user code stops, panel stays dark, onboard NeoPixel blinks **yellow**).
Some power banks also sleep on "low" loads. The Mac's USB-C port is a
known-good supply.
