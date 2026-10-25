# M4 dark for five hours: a self-update that installed and then could not run

**Date:** 2026-10-25
**Scope:** `matrix-stream` — MatrixPortal M4 + 64x32 panel, server mode, against
`led-visualsgen` 0.11.0–0.11.6.
**User impact:** the M4 panel was dark from 13:24 UTC until 15:30 UTC and the
board was off the network for all of it. No data loss. The S3 was unaffected.
**Why this exists:** the symptom (a board that downloads firmware and keeps
running the old one) pointed at the download, the cause was in the heap, and
two releases were spent on the wrong layer before a cable settled it.

## Summary

CircuitPython compiles `code.py` into the same heap `gifio.OnDiskGif` needs
~24 KB of, contiguous, and the M4 has 192 KB of it. The firmware grew from
43614 bytes (2026-09) to 66493 bytes (0.11.6) during a session that added slot
verbs, self-update and reboot verbs — most of the growth being comments and
docstrings, which are not free: comments must be tokenised out of flash at
every boot, docstrings stay in the heap for the whole run.

At 13:24 the board self-updated to the 64754-byte build, verified it, kept the
old one as `/code.py.bak` and reloaded, exactly as designed. The new build then
raised `MemoryError: memory allocation failed, allocating 24024 bytes` in
`open_gif`, which was **not** in that call's `except` clause, so the exception
ended the program. CircuitPython dropped to the REPL: no panel, no network, no
console (nothing was plugged in), and nothing on the server's side of the wire
except a board that had fetched firmware and never come back.

## Timeline (UTC)

| time | event |
|---|---|
| 12:23:53 | `GET /firmware/64x32/code.py` 200, 61546 bytes. Board reconnects 31 s later on the old build, `flash_free` unchanged. |
| 12:24–13:24 | Read as a failed *download*. Shipped 0.11.3 (hard reset so `boot.py`'s rollback is reachable; `X-Firmware-Error` so a board can report its own failures) and 0.11.4 (`gc.collect()` + drop the held stream before fetching, on a MemoryError-during-download hypothesis). |
| 13:24:04 | `GET /firmware/64x32/code.py` 200, 64754 bytes. **This one installed.** The new build crashed at `open_gif`; board sat at the REPL, dark. |
| 13:24–15:08 | Server reported `firmware.running: null`, note "has never sent X-Firmware". Panel dark. No further contact. |
| 15:08 | User attached USB. `code.py` 64754 bytes with a board-written timestamp, `code.py.bak` 55829, `nvm[3]` = 1 → the update had installed and the board had booted into it once without ever marking itself healthy. |
| 15:12–15:20 | Three resets under the console reproduced it: `MemoryError` at `open_gif`, hard boot and soft reload, every slot. `nvm[3]` reached 3 and `boot.py` **restored `/code.py.bak`** — the rollback firing correctly for the first time, on a board whose firmware was fine and whose *size* was not. |
| 15:25 | Stripped build (34400 bytes, no statement changed) played at 16.7 fps. |
| 15:30 | 0.12.0 deployed; board installed by cable through the same stripper and verified at 16.6 fps. |

## Causes

1. **The firmware outgrew its heap.** 55829 bytes played with ~70 KB free;
   66493 bytes could not find 24024 contiguous. Nothing warned: the build that
   broke it was 10 KB of prose.
2. **`MemoryError` was not caught where allocation happens.** `open_gif` caught
   `OSError` and `ValueError`. An uncaught `MemoryError` at the top level is
   terminal on CircuitPython — the board stops being a panel *and* stops being
   reachable, which is the one failure mode the whole self-update feature is
   supposed to avoid.
3. **A crashed board looks exactly like a failed download from the server.**
   Both show a 200 followed by a reconnect without `X-Firmware` (and in this
   case not even a reconnect). `X-Firmware-Error`, added that morning for this
   reason, cannot help: the board was never running the code that sends it.
4. **`boot.py` rolled back but left `/code.etag`** naming the build it had just
   discarded, so the board would have answered every hourly check with
   `If-None-Match` for firmware it was not running and collected 304s forever.

## Fixes (0.12.0)

- `ledwall/firmware.py:strip_source` — comments and docstrings out, every
  statement untouched, `compile()` before returning. `GET /firmware/<panel>/
  code.py` serves the stripped bytes, with `ETag`, `X-Firmware-Adler32` and
  `X-Firmware-Bytes` computed over what it actually sends. `python3 -m
  ledwall.firmware boards/<board>/code.py` is the cable path, so both installs
  put the same bytes on the flash.
- `open_gif` catches `MemoryError`, `gc.collect()`s before the decoder's
  allocation (the largest the firmware makes, and it always follows the
  sawtooth of playback), and sets `gif_oom` so the carousel can tell a file
  that will not decode from a heap with no room: the first is dropped, the
  second parks on black with the stream, buttons and CDC still live.
- `boot.py` removes `/code.etag` when it restores `/code.py.bak`.

## What to check next time a board goes quiet after a 200

1. `GET /p/<panel>/status` → `firmware.error` (0.11.3+). Present means the
   board refused the update and said why.
2. Absent, with `running: null` and a 200 in the logs: assume **it installed and
   crashed**, not that the download failed. The flash is written; the program
   is not running.
3. The only instrument that can confirm it is USB: `/dev/cu.usbmodem*1401` at
   115200, Ctrl-D to reload and read the traceback. `code.py` with a
   board-written timestamp (year 2000) and a `code.py.bak` beside it means the
   install succeeded.
4. `microcontroller.nvm[3]` is the boot counter: non-zero means boots without a
   healthy mark; 3 means the next boot rolls back.

## What this cost

Two releases aimed at the wrong layer (0.11.3's rollback reachability and
0.11.4's pre-fetch collect are both correct and both kept — neither was the
bug), and a dark panel for five hours in a system whose entire point is not
needing the cable. The diagnostic that would have answered it in one minute —
"the board installed this and then stopped running" — is still not available
remotely, because a board that cannot run cannot report. The nearest thing is
`firmware.reported_at` going stale after a 200: a board that fetched firmware
and has not reconnected within a minute has almost certainly crashed into it.
