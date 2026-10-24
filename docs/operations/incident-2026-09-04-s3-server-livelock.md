# S3 frozen panel: a dropped NEW livelocked the server channel

**Date:** 2026-09-04
**Scope:** `matrix-stream` — MatrixPortal S3 + 64x64 panel, server mode
(modality 2) against the 0.3.0 `led-visualsgen` bare-origin server.
**User impact:** the S3 panel showed a static image and did not animate.
Reported as "showing the particles but it's slow and / or stuck". No data
loss. The M4 was unaffected (see *Why the M4 was fine*). No production
service.
**Why this exists:** a user-facing surface was degraded, the cause was two
layers below the symptom, and the same defect was armed in the M4 build.

## Summary

`stream_service()` discarded a pending `NEW` whenever the push socket dropped
before the next read probe. Because this server closes immediately after
sending `NEW` — which `code.py` itself documents on the `stream_close("new
bake")` line — the `NEW` always arrived inside the connect burst and the very
next `recv_into` always raised `ENOTCONN` (errno 128). The `except OSError`
handler closed the socket and **returned**, jumping over the `if srv_got_new:`
block that performs the fetch. `stream_connect()` then cleared the flag on
reconnect, so nothing survived.

Consequences, in order:

1. The GIF was never fetched: `/server.gif` and `/server.etag` were both
   **404** on the device.
2. With no stored etag, every conditional GET was unconditional, so the server
   re-announced the same etag forever (`251a7d99…` in every `NEW` line).
3. The failure path set `srv_next = time.monotonic()`, i.e. reconnect on the
   *next frame*. Each reconnect cost a 24–31 ms TCP connect plus request,
   against a ~40 ms frame budget, so essentially every frame was spent on the
   network.
4. The animation loop never reached its 5 s report: **zero `gif:` lines in
   30 s**, where six were due. The panel held whichever frame it had, which is
   what "stuck" looked like.

The panel was blameless. So was the server, the WiFi, the flash and the power.

## Why the M4 was fine

The same `return` exists in the M4 build, but it is only *latent* there. The
M4 gates its read on `srv_sock._available()` (an ESP32SPI SPI round trip),
so an orderly close yields `n == 0` and takes `if not n: break` — which falls
through to the fetch. The S3 uses native `socketpool` sockets, which expose no
peek (already recorded in the 2026-09-02 write-up as *"CircuitPython sockets
expose no `in_waiting`"*), so it calls `recv_into` on a closed socket and
takes the raising path every single cycle.

A transport difference turned a latent bug into a deterministic livelock.

## Timeline (UTC, 2026-09-04)

| Time | Event |
|---|---|
| — | User reports S3 particles slow/stuck, no animation |
| — | Host checked: no stray console or bridge clients, nothing connected to :5001, web workflow answering in 58–320 ms |
| — | Device console: repeating `stream NEW` / `stream open, 24 ms` / `stream closed (ENOTCONN)`, and **no `gif:` line at all** |
| — | Device config read over the web workflow: `MATRIX_LED_SERVER = "http://192.0.2.159:8080"` — server mode had been enabled since my last deploy |
| — | Version skew ruled out: board `code.py` byte-identical to repo; server answered 200 on `/p/64x64/current.gif`, `/current.gif` and `/stream` |
| — | `/server.etag` and `/server.gif` both 404 → the install never lands |
| — | Space and permissions ruled out: bake is 144,135 B; device reports 4,263 KB free, `writable: true` |
| — | Read `stream_service()`: the `except OSError` path returns before `if srv_got_new:` |
| — | Fix: `return` → `break` on all three drop paths in the S3 build; pushed over the web workflow (HTTP 204), verified by byte-identical readback |
| — | Verified: `srv: new gif, 35206 bytes` → `NEW handled in 2675 ms` → `gif: playing /server.gif` ; `/server.etag` and `/server.gif` now 200 |
| — | Same `return` disarmed in the M4 build (repo only — deploying to the M4 needs USB, which is not connected) |

## Root cause, at the layer that enforces it

Not "the server closes early" — that is documented, intended behaviour the
code already anticipates when it feeds the connect burst through
`stream_feed`. The enforcing layer is `stream_service()`'s control flow: a
pending `NEW` is state that must be consumed in the same tick it was
observed, and three error paths returned without consuming it.

The invariant is now explicit in both builds: **never `return` from the read
loop; `break`, so `srv_got_new` is always evaluated.** The remaining early
returns are pre-read guards (`srv_state`, `srv_url`, flash ownership, connect
failure), where no `NEW` can be pending.

## Why this was not caught earlier

- **The 2026-08-17 fix for the same symptom guarded a different door.** Lines
  738–749 of `boards/matrixportal-s3/code.py` document a ~1 Hz livelock on an untakeable
  bake and install a backoff ladder for it. That branch lives *inside* the
  `if srv_got_new:` block, so the path that never reaches the block never
  reaches the ladder either. The livelock returned at one connect per frame
  instead of one per second.
- **Server mode was enabled after the S3's own verification.** The
  2026-09-02 bring-up tested server mode with `MATRIX_LED_POLL_ON_USB=1`,
  where installs are deliberately skipped — which produces a repeating `NEW`
  *by design*. I recorded that repetition as expected. With installs enabled
  the same log line meant a fault, and the two are indistinguishable by eye.
- **No metric distinguishes "idle" from "wedged" here.** `gif:` lines
  stopping is the real signal, and its absence is silence, which is exactly
  the trap named in the standing notes: find the signal that separates
  "nothing to do" from "unable to do it".

## Verification (copy-pasteable)

```sh
export S3_HOST=198.51.100.195 S3_WEB_PASSWORD=…

# 1. install landed: both must be 200, and the etags must match
curl -s -o /dev/null -w '%{http_code}\n' -u ":$S3_WEB_PASSWORD" http://$S3_HOST/fs/server.gif
curl -s -u ":$S3_WEB_PASSWORD" http://$S3_HOST/fs/server.etag; echo
curl -s -o /dev/null -D - http://192.0.2.159:8080/p/64x64/current.gif | grep -i etag

# 2. the animation loop is actually running: expect ~1 gif: line per 5 s,
#    and NO repeating "stream NEW" with an unchanging etag
./boards/matrixportal-s3/s3-console.py --for 30 read

# 3. force a re-download to watch a full fetch+install
curl -s -X DELETE -u ":$S3_WEB_PASSWORD" http://$S3_HOST/fs/server.etag
boards/matrixportal-s3/deploy.sh restart
```

## Prevention — what landed

| Fault | Fix |
|---|---|
| A pending `NEW` is discarded when the socket drops | `boards/matrixportal-s3/code.py` `stream_service()`: all three drop paths `break` instead of `return`; the invariant is stated at the handler |
| Same defect latent in the M4 build | `boards/matrixportal-m4/code.py`: same change, with the `_available()` gate explained as the reason it never fired |
| Progress bar unreadably bright on a 2.5 mm-pitch panel | `boards/matrixportal-s3/code.py`: `PROGRESS_RGB565 = 0x2104` (~1/8 white) replaces the hard-coded `0xFFFF`; M4 left at full white deliberately |

## Still open

- **The M4 fix is undeployed.** `boards/matrixportal-m4/code.py` in the repo has it; the board
  does not. Deploying needs USB (`scripts/sync-gifs.sh` / a `CIRCUITPY` mount), and
  the M4 is not currently attached. Its exposure is low — it needs a genuine
  read exception with a `NEW` pending — but it is not zero.
- **Server bake cadence, not a fault.** The installed bake plays at 8.0 fps
  (40 frames) with `worst frame 19 ms, worst gap +2 ms`, i.e. the device is
  pacing to the GIF's own frame delays and is nowhere near saturated. If 8 fps
  is not wanted, that is a `--gif-fps` choice on the server side, not a device
  problem.
- **`ETIMEDOUT` on stream connect** was observed once during verification and
  correctly took the retry ladder (`stream down (1); retry in 10s`). That is
  the designed behaviour for a transient, and is distinct from the livelock.
