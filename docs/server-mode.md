# Server mode (k8s)

The third way to get pixels on the panel: the server (deployed with
[the Helm chart](../deploy/helm/ledwall/)) bakes a GIF loop per panel in the cluster and each
board fetches its own over WiFi — no Mac, no bridge, no cable except power.

Verified end-to-end on hardware 2026-08-16: `POST /pattern {"test":"text",
"text":"K8S OK","bg":"fire"}` against the cluster, board moved to wall power,
panel picked the loop up on its first poll and played it. The USB-attached
arbitration (`gif: server poll due` → `srv: flash is host-owned (USB
attached); polling off`) was captured verbatim on the serial console the same
day. On 2026-08-17 the poll was replaced by a held `GET /stream` (the console
lines are now `srv: stream open` / `srv: flash is host-owned (USB attached);
server off`); the ownership rules below are unchanged. The push path was
verified on wall power 2026-08-18 from the server's own logs alone: two
quiet holds reconnecting at exactly the 600 s cap, then four pushed bakes
(hermes, unprompted) each answered by a `NEW` in the same millisecond and a
re-connect **3-8 s** later — fetch + install + rejoin, scaling with bake
size (~25 KB/s over ESP32SPI), where the not-taken ladder would have been a
flat ≥10 s. Fresh `X-Flash-Free` telemetry rode every connect.

Who owns the panel, and the flash, depends only on what is plugged in:

| Situation | Flash owner | What plays | Server link |
|---|---|---|---|
| Mac attached (USB data) | the host — `cp code.py` works | live stream when the bridge runs, otherwise `/gifs/` playlist | **off** for the whole session (one `srv:` line says so) |
| Wall power (no host) | CircuitPython (`/` remounted writable on the first service) | the selected carousel slot (a fresh bake pulls it to the server gif) | `GET /stream` held open; between frames the panel spends one SPI round trip checking it (every 1 s), and a `NEW` line triggers one conditional GET + install. Association and the first connect happen at boot, before any frame is shown (see the warm-up note in [Troubleshooting](troubleshooting.md#troubleshooting)) |
| Wall power, server unreachable | CircuitPython | whatever the carousel has selected — the cached `/server.gif` stays playable | reconnects on a failure ladder, 10 → 20 → 40 → 60 s (each attempt freezes the panel for the socket timeout, so a black-holed server must not be hammered); any successful connect resets it, and a stale cache gets its `NEW` immediately on connect |

Configuration — one new key in `settings.toml` on the device, next to the
existing `CIRCUITPY_WIFI_SSID` / `CIRCUITPY_WIFI_PASSWORD` (which server mode
reuses; without an SSID it logs one line and stays off):

```toml
MATRIX_LED_SERVER = "http://192.0.2.159:8080"   # pinned LoadBalancer IP of the server
```

Since CircuitPython 10.x the whole client stack — `adafruit_esp32spi/`,
`adafruit_requests` and `adafruit_connection_manager` — ships **frozen in the
firmware**, so `/lib` is empty (cut over 2026-08-25, probe re-run below). On
9.2.8, `/lib` had to carry all three from the 9.x bundle in `../bundles/`.
Pinning a different esp32spi on 10.x cannot go through `/lib` — `.frozen`
precedes it in `sys.path` — copy the package to the CIRCUITPY root instead,
which sits at index 1, ahead of `.frozen`.

How the link works: the board holds
`GET {MATRIX_LED_SERVER}/p/<geometry>/stream` open with
`If-None-Match` from `/server.etag`. The server answers `PING` every 25 s
(liveness), `NEW <etag>` the instant a bake publishes (immediately on connect
if the cached etag is already stale), and `BYE` at its 10-minute cap, after
which the board reconnects (~350-450 ms, the only blocking step). A `NEW`
triggers one conditional `GET /p/<geometry>/current.gif`: the `200` is streamed to
`/server.gif.tmp` 1 KB at a time (never buffered whole — the board has 192 KB
of RAM), checked for a `GIF87a`/`GIF89a` magic and for `Content-Length`
agreement, capped at that panel's budget (700 KB on the M4, 3 MB on the S3),
then renamed over `/server.gif` and the new etag
persisted. Anything that does not add up deletes the temp file and leaves the
previous loop playing.

Artifacts the device writes for the served loop, all outside `/gifs/` (the
named slots `pull`/`drop` manage) so the buttons keep their existing meaning:

| Path | Contents |
|---|---|
| `/server.gif` | the current bake; played in preference to the playlist |
| `/server.etag` | the etag it was fetched with, so a reboot does not refetch |
| `/server.gif.tmp` | download in flight; never left behind on success |

Arbitration, in priority order: **stream beats everything** (a service tick is
skipped outright if `usb_cdc.data` has bytes waiting, and the server link
never even starts while a USB host is attached); the **buttons** move a
carousel of black → server gif → playlist, and a **new etag always pulls the
selection back to the server slot** — the "your command shows up on the wall"
guarantee survives manual cycling.

One consequence worth knowing before you stare at the panel: a fresh download
shows a **black panel with a white bottom-row progress bar** for as long as the
transfer takes — a few seconds for a large loop over ESP32-SPI. That is
deliberate: black+bar
reads as "loading" where a frozen frame read as "hung", and a visible transfer
is one nobody unplugs mid-write (a flash-corruption incident taught that). The bar
only ever appears once a `200` body has started — `304`s and connection
failures never touch the display — and if a transfer dies, the previous loop
(or the splash, if the flash holds nothing playable) takes the panel back.
Console lines are all prefixed `srv:`.

## Flash wear — the pattern to avoid

The held stream is free: while nothing changes, no requests happen at all, and
a reconnect revalidates with `If-None-Match` — a `304` with no body and **no
flash write**. What consumes the hardware
is a **changed etag**: each new bake is a full-file write to `/server.gif`
(~25–100 erase cycles across data clusters) plus a few cycles on the FAT and
directory sectors — which are rewritten on *every* change and have **no wear
leveling** under CircuitPython's FAT filesystem, against ~100k rated erases.

| Change rate | Hot-sector outlook |
|---|---|
| A few bakes a day (a human on buzz/telegram) | years to decades — ignore |
| Dozens a day | still years |
| **Automated rebake of *changing* content on a timer** (clock face, ticker, cron) | **months — never build this** |

Two design facts keep normal use safe: the server's etag is a content hash,
so re-baking a *deterministic* pattern produces the same etag and writes
nothing; and failed or truncated downloads are discarded at the tmp file
without touching the current loop. If live-ish data on the panel is ever
wanted, that is a streaming-mode or long-refresh design conversation — not a
fast rebake cron. (The hermes-side `led-display` skill carries the same
prohibition.)

**Which patterns are actually deterministic** — measured 2026-09-02 by baking
each twice at 64×32 and comparing etags:

| pattern | rebake |
|---|---|
| `particles`, `plasma`, `sweep`, `text` | same etag → `304`, no flash write |
| **`fire`** | **new etag every time → a flash erase every time** |

`particles` seeds its RNG (`np.random.default_rng(7)` in `ledwall/gen/patterns.py`); the
fire renderer calls `default_rng()` unseeded (same file) and so draws
fresh entropy per bake. So the "identical rebake is free" escape hatch does
**not** cover `fire`: a cron re-baking `fire` on an interval wears flash at
the full rate even though the *request* never changes, which is the exact
failure the rule above exists to prevent. Seeding line 418 would close the
gap at the cost of every `fire` render looking the same on the USB path too —
deliberately not changed here.

`boot.py` deliberately does *not* do the read-write remount: CircuitPython
starts its USB stack after `boot.py` runs, so `supervisor.runtime.usb_connected`
is `False` there on every boot and remounting would take CIRCUITPY away from
the Mac permanently. `code.py` does it on the first stream service instead,
when enumeration has settled (`flash_writable()`).
