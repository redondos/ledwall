# M4 black after filling its flash, then off the network after a fix

**Date:** 2026-10-26
**Scope:** MatrixPortal M4 + 64x32 panel, server mode, against `led-visualsgen`
0.16.0–0.16.5 (homelab #1388–#1393).
**User impact:** the M4 panel was black from about 19:08 UTC, apart from short
windows after each reboot, and **off the network from 20:12:24 UTC** until the
owner power-cycled it (see Recovery). The S3 was unaffected. No data was lost: every
slot file is in the server's manifest and the catalog, and the five dropped
legacy files are in `catalog/gifs/` in git.
**Why this exists:** a cleanup the owner asked for (delete the five USB-copied
playlist files, fill the flash from the server) exposed a heap limit the
firmware already sat on. Four OTA firmware releases in 50 minutes then chased
it. The fourth died at import: the failure class of
[2026-10-25](incident-2026-10-25-m4-firmware-oom.md), documented the day
before.

## Summary

The owner wanted the server to own the M4's flash. 0.16.0 did that: the slot
budget follows the board's own free-space report, the UI lists and deletes
files the server never put there, and the board keeps its selection by name
across slot changes. Then seven catalog GIFs (plus a 4.7 KB test file) were
installed, taking the carousel from 3 files to 11.

From then on, **the first gif open after every boot failed**:
`MemoryError('memory allocation failed, allocating 24024 bytes') free 92672`.
After WiFi and the first `/stream` connect the heap had 92 KB free and no
24 KB block in one piece, which the decoder needs. `open_gif` parks the panel
on black on an out-of-heap failure, without touching `nvm`. The board only
reports `*` on reconnect, and the first reconnect after boot is the firmware
check at +30 s, so the black looked like it was *caused by* the check for
four rounds.

The fixes went through the firmware's only delivery path, the image:

| Release | Change | Result on the board |
|---|---|---|
| 0.16.1 | `X-Gif-Error` (file, exception, `gc.mem_free()`) on every connect | Named the failure on the first try |
| 0.16.2 | Reserve 24 KB at import, release before the first open | First open worked once; the next switch failed the decoder's **second** allocation, 4096 B, with 67744 B free |
| 0.16.3 | Out-of-heap on a *later* open → save to `nvm`, `supervisor.reload()` | The very first open now failed on the 4096 B bitmap. The reserve had covered only the 24024 B decoder, and its earlier success was luck. |
| 0.16.4 | Reserve 32 KB | **Board never came back.** [INFERENCE] `bytearray(32 * 1024)` at import found no 32 KB hole after compiling the 36 KB `code.py` → uncaught `MemoryError` → REPL, dark, off the network |
| 0.16.5 | No reserve. The first gif opens **before** the network; the 0.16.3 reload covers later opens | (see Recovery) |

A second, smaller fault ran alongside: an install POSTed while the board was
still downloading the previous one (the M4 pulls at ~1.9 KB/s; 172 KB took
~90 s against a 60 s wait) was lost in that install's reload, and nothing
re-offers a pending slot.

## Timeline (UTC)

From the led-visualsgen pod log, `/p/m4/status`, and the PR merge times.

| Time | Event |
|---|---|
| ~18:41 | Five legacy files dropped via `POST /p/m4/ctl {"cmd":"drop …"}`. The panel left `caustics` for the server loop: its `nvm` index pointed past the shortened list. Restored with `/show`. |
| 19:04:43 | 0.16.0 (#1388) running; 19:05:18 board installs its firmware |
| 19:05:59 | `pull particles`; the 60 s wait expires, the file lands 19:07:30 |
| 19:07:05 | `pull aurora-drift` relayed while the board is mid-download; lost in the 19:07:30 reload |
| 19:07:50 | First check after that boot (304); next report: **black** |
| 19:08–19:11 | Five more installs; each reload hides the black for <30 s |
| 19:11:39 | Black again. 19:13:13 `gif caustics` by CTL: stays black |
| 19:15:52–19:16:47 | `aurora-drift` re-sent and lands; panel comes back on `aurora-drift`, not `caustics`: keep-by-name read the in-memory `selected` (0 while parked), not `nvm` |
| 19:22:40 | Test install `a-test` (4.7 KB, sorts first) reproduces it |
| 19:39:46 | 0.16.1 (#1389): `X-Gif-Error: a-test.gif MemoryError(… 24024 bytes) free 92672` |
| 19:42–19:43 | CTL reconnect 18 s after boot (no HTTP GET) already carries the error: the **boot** open fails, not the check |
| 19:50:52 | 0.16.2 (#1390): boot open works; 19:51:02 switch fails on 4096 B, free 67744 |
| 20:02:11 | 0.16.3 (#1391): first open fails on 4096 B, free 68192; parked (correctly not reloading) |
| 20:12:24 | 0.16.4 (#1392) downloaded. **Last contact.** |
| ~20:30 | 0.16.5 (#1393) running, waiting on three power cycles |

## Root cause

The M4 is a SAMD51 with a 192 KB heap that also holds the compiled `code.py`.
A `gifio.OnDiskGif` open needs two blocks in one piece each: 24,024 B for the
decoder and then 4,096 B for the bitmap. The esp32spi stack's connect and
request buffers leave the heap in pieces: 92 KB free, largest block under 24 KB.

Before today the board opened its gif after the network as well and got away
with it, with 3–8 carousel files and a smaller `code.py`. 0.16.0's firmware
was 277 bytes larger and the carousel grew to 11 files: more path strings on
every `build_slots()` and a longer `X-Slots` header on every connect. That was
enough to remove the last 24 KB hole. The margin had been measured once, the
day before, as "a 66 KB build cannot open a single slot". It was never
measured again as the slot count changed.

0.16.4's failure is the same layer seen from the other side: right after the
compile, the heap had 24 KB in one piece but not 32 KB. An uncaught
`MemoryError` at module level ends the program. CircuitPython waits at the
REPL, and `boot.py`'s three-strikes rollback only counts **boots**, which
nothing triggers.

## Fix applied

- **0.16.5** (`boards/matrixportal-m4/code.py`): the boot sequence enters
  `gif_mode()` before the first `stream_service()`, so the first open happens
  on the post-import heap. The ~11 s `esp.connect_AP` now holds frame one
  instead of a dark panel.
- **0.16.3**: an out-of-heap open after the first open of a boot runs
  `remember(selected); supervisor.reload()`. A first-open failure still parks
  on black, so this cannot loop.
- **0.16.1**: `X-Gif-Error` → `status.gif_error`.
- **0.16.1**: keep-by-name reads `nvm[NVM_SLOT]`, not `selected`.

## Recovery

The board has to be power-cycled **three** times, about 10 s between cycles:

1. Boots 1–3 run 0.16.4, crash at import and leave `nvm[3]` at 1, 2 and 3.
2. Boot 4 sees 3 and restores `/code.py.bak` (0.16.3). It also deletes
   `/code.etag`, so 0.16.3's first check 30 s after connecting downloads
   0.16.5 and resets into it.

0.16.5 had to be live before the first power cycle. If the image still served
0.16.4, the rolled-back board would have installed it again.

<!-- outcome recorded below once observed -->

## Why it wasn't caught earlier

- Nothing on the board reported a failed gif open until 0.16.1. A parked panel
  reads as `black` (power `on: false`), which looks like someone turned it off.
- The board reports state only on reconnect. The first reconnect after boot is
  the firmware check, which made the check look like the cause.
- There is no heap gate. Tests prove the stripped firmware is the same
  program, but nothing measures whether it opens a gif on the board with N
  slots. That measurement only exists on the board.
- Each firmware release was verified **after** it was on the wall. Merging is
  the OTA, and the M4 has no recovery path without hands.

## Operator errors (this session)

1. Filled the carousel from 3 to 11 files in one go, a day after an incident
   whose whole lesson was that the M4's heap has no margin.
2. Used a 60 s wait for downloads that take ~90 s. The next install's pull
   was relayed into a busy board and lost.
3. Reported keep-by-name as working after installs that never exercised it:
   all of them sorted after the current file. It read the in-memory
   `selected`.
4. Blamed the firmware check for four rounds on timing alone. One CTL
   reconnect would have shown the boot open failing, and it eventually did.
5. Shipped the 24 KB reserve without knowing an open makes two allocations,
   then the 32 KB one without guarding it, in a file whose own README says
   import-time `MemoryError` means a cable. **0.16.4 should never have been
   merged without a `try`.**
6. Ran five OTA firmware releases in ~70 minutes, each verified only after
   landing.

## Verification

```sh
S=http://127.0.0.1:18080   # kubectl port-forward -n visuals svc/led-visualsgen 18080:8080
curl -s $S/p/m4/status | jq '{now: .now.key, fw: .firmware.current, gif_error, streams}'
# expect: fw true, gif_error null, now = the chosen gif, streams 1
for g in particles aurora-drift sunrise chladni caustics; do
  curl -s -X POST $S/p/m4/show -H 'content-type: application/json' \
    -d "{\"kind\":\"gif\",\"name\":\"$g\",\"wait\":30}" | jq -c '{landed}'
done
# expect landed true for each (a reload may add ~15 s to one)
```

## Prevention

Landed in this change:

- `X-Gif-Error` / `status.gif_error` (0.16.1)
- First open before the network, and reload on later out-of-heap opens (0.16.3, 0.16.5)
- Keep-by-name from `nvm` (0.16.1)
- README → Device maintenance: never add a module-level allocation to the M4's
  `code.py` without a `try`

Still open (TODO.md):

- **A crash at import must reach `boot.py`'s rollback without hands.** Today
  only a power cycle counts a boot. Options: a hardware watchdog armed early
  and fed by the main loop, or `supervisor.set_next_code_file(…,
  reload_on_error=True)` plus a counter that survives a reload.
- **Re-offer pending slots.** A `pull` lost to a reload leaves the manifest row
  `on_board: false` forever. The server should resend pulls for pending rows
  when the board reconnects and isn't busy.
- **Heap budget per slot count.** Measure `gc.mem_free()` and the largest free
  block on the board at 3, 8, 11 and 12 files with 0.16.5, and record the
  ceiling next to `SLOT_MAX_FILES`.

## Related

- [incident-2026-10-25-m4-firmware-oom.md](incident-2026-10-25-m4-firmware-oom.md),
  the same heap, one day earlier
- homelab #1388–#1393; homelab `docs/services/home-assistant-ledwall.md`
  (the `Particles` preset)
- README → Device maintenance → "Heap fragmentation, not just heap size"
