# M4 black for two hours: seven OTA firmware builds that could not open a gif

**Date:** 2026-10-26
**Scope:** MatrixPortal M4 + 64x32 panel, server mode, against `led-visualsgen`
0.16.0–0.16.7 (gitops #1388–#1395).
**User impact:** the M4 panel was black from about 19:08 to 21:03 UTC, apart
from short windows after reboots. HomeKit showed `LED M4` as off for most of
that time. The board was also **off the network from 20:12:24 to 20:42:30**,
until the owner power-cycled it three times. The S3 was unaffected. No data
was lost: every slot file is in the server's manifest and the catalog, and
the five dropped legacy files are in `catalog/gifs/` in git.
**Resolved by:** serving 0.15.0's M4 `code.py` again (0.16.7, byte-identical
after stripping). All 0.16 server-side changes stay.
**Why this exists:** a cleanup the owner asked for turned into seven firmware
releases to a board whose only recovery is physical. Two of my diagnoses
along the way were wrong, and one of them sent the owner to power-cycle the
board on a false premise.

## Summary

The owner wanted the server to own the M4's flash. 0.16.0 did that on the
server side: the slot budget follows the board's free-space report, and the
UI lists and deletes files the server never put there. It also shipped a
firmware change, keeping the selection by name across slot changes. The five
USB-copied legacy files were dropped. Seven catalog GIFs and a 4.7 KB test
file were installed, taking the carousel from 3 files to 11.

From 0.16.0's firmware on, **the first gif open after every boot failed**:
`MemoryError('memory allocation failed, allocating 24024 bytes')` with 90–101 KB
free. The decoder needs 24,024 B in one piece (then 4,096 B for its bitmap)
and the heap had no such block. `open_gif` parks the panel on black when it
runs out of heap, without touching `nvm`. The board only reports what it shows
when it reconnects. The first reconnect after boot is the firmware check at
+30 s, so for four rounds the black looked as if the check caused it.

Each attempted fix was an OTA firmware release, because merging a new image
*is* the M4's update channel:

| Release | Firmware change | Result on the board |
|---|---|---|
| 0.16.0 | keep-by-name across slot changes | first open after boot fails |
| 0.16.1 | `X-Gif-Error` (file, exception, `gc.mem_free()`); keep-by-name from `nvm` | named the failure: 24024 B, free 92672 |
| 0.16.2 | reserve 24 KB at the top of the file, release before the first open | first open worked once; the next switch failed the 4096 B bitmap, free 67744 |
| 0.16.3 | an out-of-heap open after the first one → save to `nvm`, `supervisor.reload()` | the first open failed on the 4096 B bitmap |
| 0.16.4 | reserve 32 KB | downloaded at 20:12:24, then **no contact for 30 min**; still running it after the owner's power cycles |
| 0.16.5 | no reserve; open the first gif before the network | first open failed: 24024 B, free 101344 |
| 0.16.6 | 28 KB reserve (guarded) + first open before the network | first open failed: 24024 B, free 101008 |
| **0.16.7** | **0.15.0's `code.py`, byte-identical stripped** | boots onto a picture; ten switches land; holds through reconnects |

A second, smaller fault ran alongside. The M4 downloads at about 1.9 KB/s.
An install POSTed while the board was still pulling the previous file was
lost in that install's reload, because the 60 s wait was shorter than a 172 KB
download. Nothing re-offers a pending slot.

## Timeline (UTC)

From the led-visualsgen pod log, `/p/m4/status` (including `gif_error`), and
PR merge times.

| Time | Event |
|---|---|
| ~18:41 | Five legacy files dropped via `POST /p/m4/ctl {"cmd":"drop …"}`, on the then-running firmware (0.15.0). The panel left `caustics` for the server loop: its `nvm` index now pointed past the shortened list. Restored with `/show`. |
| 19:05:18 | 0.16.0 (#1388) firmware installed |
| 19:05:59 | `pull particles`; the 60 s wait expires, and the file lands at 19:07:30 |
| 19:07:05 | `pull aurora-drift` relayed while the board is mid-download; lost in the 19:07:30 reload |
| 19:07:50 | First check after that boot; the next report is **black** |
| 19:08–19:11 | Five more installs; each reload hides the black for under 30 s |
| 19:13:13 | `gif caustics` by CTL; the panel stays black |
| 19:15:52–19:16:47 | `aurora-drift` re-sent and lands; the panel comes back on `aurora-drift`, not `caustics` (keep-by-name read the in-memory `selected`, 0 while parked) |
| 19:39:46 | 0.16.1 (#1389): `X-Gif-Error: a-test.gif MemoryError(… 24024 bytes) free 92672` |
| 19:42–19:43 | A CTL reconnect 18 s after boot, with no HTTP request, already carries the error: the **boot** open fails, not the check |
| 19:51:02 | 0.16.2 (#1390): boot open worked; a switch fails on 4096 B, free 67744 |
| 20:02:11 | 0.16.3 (#1391): first open fails on 4096 B, free 68192 |
| 20:12:24 | 0.16.4 (#1392) downloaded. Last contact for 30 min. I told the owner it had crashed at import and asked for three power cycles. |
| ~20:30 | 0.16.5 (#1393) live |
| 20:42:30 | Board back after the owner's power cycles, **still running 0.16.4** (its `X-Firmware` ETag; a rollback would have deleted it). So it had not crashed at import. |
| 20:43:29 | 0.16.5 installed; first open (before the network) fails: 24024 B, free 101344 |
| 20:49:53 | The owner turns `LED M4` on in HomeKit (`/power` → `CTL server`); `server.gif` fails, free 90992 |
| 20:52:15 | 0.16.6 (#1394) installed; first open fails, free 101008 |
| 21:03:11 | 0.16.7 (#1395): 0.15.0's firmware installed; board on the server loop, which holds through a forced reconnect |
| 21:03:59–21:05:33 | `a-test` dropped; ten `/show`s land; `caustics` holds through a reconnect 40 s later |

## Root cause

Measured: with 11 files on the flash, **0.15.0's firmware opens gifs and
0.16.x's did not**. So the slot count, which I blamed first, is not the
cause on its own. The 0.16.x builds differ from 0.15.0 by 0.3–1.0 KB of
stripped source and a few module globals. On a SAMD51 whose 192 KB heap also
holds the code CircuitPython compiles at boot, that difference was enough to
leave no 24 KB block in one piece at the first open. That held both after
the network came up and, in 0.16.5–0.16.6, before it.

The exact mechanism was not measured at the time. Nothing on the board
reports the largest free block, and every attempt to work around it was a
blind OTA release.

**Found 2026-11-02, off the board** (`scripts/m4-heap-probe/probe.py`: the
stripped firmware imported under a 192 KB heap in the unix MicroPython port,
hardware stubbed). The compiler interleaves its parse tree with the bytecode
it emits, so a source import leaves the heap a sieve: 138 KB free, no block
larger than 25 KB. The same code imported as `.mpy`: 138 KB free, 130 KB in
one piece. One hole for a 24,024-byte decoder is why 0.3–1 KB of extra source
moved it out of reach, and why "before the network" made no difference (the
holes exist before line 1 runs). Fixed in 0.24.0 by shipping the M4's
program precompiled inside `code.py` (`docs/device-maintenance.md`, "Heap
layout").

What kept the board off the network on 0.16.4 for 30 minutes is unexplained.
[INFERENCE] 0.16.4 still brought up WiFi before opening a gif, with its 32 KB
reservation held, and the network stack may have failed for lack of heap. Its
exceptions are swallowed by design ("no network fault may cost more than one
skipped fetch").

## Fix applied

0.16.7 serves `boards/matrixportal-m4/code.py` from `a59ad92` (0.15.0). The
stripped bytes are identical: 35,289 B, and the same `b4f5b217…` ETag the
board ran all day.

```sh
git checkout a59ad92 -- boards/matrixportal-m4/code.py
# then build, push, bump the chart; after the sync:
curl -s -X POST $S/p/m4/firmware -H 'content-type: application/json' -d '{"check":true}'
```

These 0.16 server changes stay: the board-reported slot budget, listing and
deleting unmanaged files, the Slots tab, `sync-gifs.sh` refusing the M4, and
`status.gif_error` (empty with this firmware).

These went back out with the firmware: keep-by-name, `X-Gif-Error`, and
reload-on-OOM.

## Recovery

Done by the owner and the 0.16.7 OTA. Three power cycles brought the board
back on the network, still on 0.16.4, and from there every update installed
over the air. The power cycles were requested on a wrong diagnosis (an
import-time crash). They may still be what ended the 30 minutes off the
network.

## Why it wasn't caught earlier

- Nothing reported a failed gif open until 0.16.1. A parked panel reads as
  `black` (`power.on: false`), the same as a panel someone turned off. The
  owner saw "off" in HomeKit.
- The board reports its state only on reconnect, and the first reconnect is
  the firmware check. That made the check look like the cause.
- There is no heap gate. Tests prove the stripped firmware is the same
  program as the source, not that it fits the board. That measurement exists
  only on the board.
- Merging is the OTA, and every release was verified only after it was on the
  wall.

## Operator errors (this session)

1. Shipped a firmware change (keep-by-name) inside a server feature release,
   a day after an incident whose lesson was that the M4's heap has no margin.
   It was not measured on the board first.
2. Used a 60 s wait for downloads that take about 90 s.
3. Reported keep-by-name as working after installs that never exercised it:
   every file installed sorted after the current one.
4. Blamed the firmware check for four rounds on timing alone. One CTL
   reconnect disproved it.
5. Blamed the slot count, without testing the old firmware at 11 files. That
   test took one OTA at the end and settled it.
6. Shipped the 24 KB reserve without knowing that an open makes two
   allocations, then the 32 KB one without a `try`.
7. **Told the owner the board had crashed at import and needed three power
   cycles. It hadn't crashed.** The inference rested on "no contact" and on
   the previous day's incident. The board's own `X-Firmware` header refuted it
   as soon as it reconnected.
8. Ran seven OTA firmware releases in about two hours before reverting to the
   last known-good build. The revert should have come after the second
   failure.

## Verification

```sh
S=http://127.0.0.1:18080   # kubectl port-forward -n visuals svc/led-visualsgen 18080:8080
curl -s $S/p/m4/status | jq '{now: .now.key, running: .firmware.running, streams}'
# expect: running "\"b4f5b2170add7cf3575d40014207ecf5\"", now = the chosen gif, streams 1
for g in particles aurora-drift sunrise chladni caustics; do
  curl -s -X POST $S/p/m4/show -H 'content-type: application/json' \
    -d "{\"kind\":\"gif\",\"name\":\"$g\",\"wait\":30}" | jq -c '{landed}'
done
# expect landed true each time; then force a reconnect and check `now` again:
curl -s -X POST $S/p/m4/ctl -H 'content-type: application/json' -d '{"cmd":"update"}'
sleep 6; curl -s $S/p/m4/status | jq -r .now.key   # caustics, not black
```

## Prevention

Landed in this change:

- The M4 runs the last firmware seen working on it (0.16.7).
- `docs/device-maintenance.md`: M4 firmware changes are gated on measuring on
  the board first. Never add a module-level allocation to its `code.py`
  without a `try`.
- `status.gif_error` on the server, ready for a firmware that sends
  `X-Gif-Error`.

Still open (backlog item):

- **15: a crash at import must reach `boot.py`'s rollback without hands.**
- **16: re-offer pending slots** after a lost `pull`.
- **17: measure the M4's heap on the board** before any further firmware
  change: `gc.mem_free()` and the largest free block at boot, after WiFi, and
  after the first open, on 0.15.0. Then re-add keep-by-name and
  `X-Gif-Error` one at a time, each measured.

## Related

- [incident-2026-10-25-m4-firmware-oom.md](incident-2026-10-25-m4-firmware-oom.md),
  the same heap, one day earlier
- gitops #1388–#1395; the gitops repo's `docs/services/home-assistant-ledwall.md`
  (the `Particles` preset)
- `docs/device-maintenance.md` → "Heap layout, not just heap size"
