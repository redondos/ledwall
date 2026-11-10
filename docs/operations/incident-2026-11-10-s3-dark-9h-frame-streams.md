# The S3 went dark again during frame-stream switching, for 9.5 hours

**Date:** 2026-11-10 (the same day as
[incident-2026-11-10-boards-dark-after-0.28.0](incident-2026-11-10-boards-dark-after-0.28.0.md))
**Scope:** MatrixPortal S3 in server mode, `led-visualsgen` 0.30.0, the saved
scene `generative-dim` running on the S3 (**not** random mode), S3 firmware
`af7f334e` (0.29.0, with the crash record).
**User impact:** the **S3 panel was dark for about 9.5 hours**, from 08:52:37
to 18:24:24 UTC, until the owner power-cycled it. HomeKit showed `LED S3` as No
Response from 08:54. No data was lost: slots, settings, the scene library and
schedules are intact.
**Resolved by:** the owner power-cycling the S3. It did not recover on its own.
**Why this exists:** a repeat of the morning's outage, six hours after its
post-mortem was merged, which I also misreported as healthy.

## Summary

When the 0.30.0 pod started at 05:53, the S3 resumed the saved scene
`generative-dim`: a shuffled loop of seven 30-second steps, three of them
frame streams to the S3's port 5001 (`stream fx:chladni`, `live fireflies`,
`live caustics`) and four native effects. Random mode was not running; the
pod's log never mentions it. At 08:52:32 the scene switched the S3 to `live fireflies`. Five
seconds later the server's frame connection timed out; from 08:53:08 the S3's
frame port **refused** connections, and from 10:12:13 the S3 was not on the
network at all (`No route to host`). It never held its control stream again.

This time the board had 0.29.0's crash record, and it narrows the cause:

- After the power cycle the S3 reported `reset=POWER_ON run=STARTUP` with
  **no `crashes=` field**. The record lives in nvm and survives a power
  cycle, so **no Python exception escaped `code.py`**.
- A **refused** port means the listening socket was gone. A hung `code.py`
  keeps its sockets open, so it would have accepted connections and then
  stalled them, not refused them. So `code.py` **was not running**, not hung.
- `code.py` ending without an uncaught exception leaves a crash below Python
  (a C-level fault or brownout) that puts CircuitPython into **safe mode** as
  the remaining explanation. Safe mode releases the display, which matches a
  black panel. The owner saw no status-LED activity after 9 hours; whether
  this board blinks its LED in safe mode was not checked.

That is an inference from two observations, not an observed safe-mode
message: nobody read a console, and the power cycle cleared the state.

Both of today's S3 stops happened while the server was switching the S3's
frame-port streams: at 03:20 under random mode, at 08:52 under
`generative-dim`. **This moves the suspect from random mode to frame-stream
switching**, which both do. That is still a correlation over two events. I
first wrote this up as random mode from memory of the morning, before reading
which scene the log says was running.

## Impact

- **S3:** dark 9 h 32 min. It came back on its own content after the power cycle.
- **M4:** not affected. It was offline 04:48 to 17:18 for a separate reason
  ([#35](https://github.com/redondos/ledwall/issues/35)).
- **Not affected:** the server, Home Assistant, the catalog, schedules.
- **Alerting worked:** `LedPanelDisconnected` (15 min, homelab #1930) went
  pending at 08:54 and fired at 09:09. Alertmanager sent one Discord
  notification in that window with no failures.

## Timeline (UTC, 2026-11-10)

Server lines are from the 0.30.0 pod's log, saved before the 0.31.0 rollout
replaced it; availability and alert state from Prometheus.

| Time | Event |
|---|---|
| 05:53:58 | 0.30.0 pod: `[scene] s3: resumed generative-dim, 7 shows a lap` |
| 05:54:39 | S3 reconnects: `[boot:s3] reset=SOFTWARE run=STARTUP` |
| 05:54–08:52 | `generative-dim` cycles the S3 through native effects and frame streams every 30 s. HA shows it "unavailable" for 1 min at 06:02, 06:15, 07:20, 08:01 and 08:47: the minutes it sat on a live frame stream and held no control stream. Not restarts; its hourly firmware checks (06:50, 07:50, 08:51) are routine |
| 08:51:31 | **Last request from the S3** (`GET /p/64x64/stream`) |
| 08:52:32 | Scene step: `live fireflies -> 198.51.100.195:5001 at 20 fps` |
| 08:52:37 | `[tcp] 198.51.100.195:5001 dropped (timed out)` |
| 08:53:08 | `unreachable for 30s: [Errno 111] Connection refused`, and every scene step after it fails |
| 08:54 | HA: `LED S3` unavailable; the alert goes pending |
| 09:09 | **`LedPanelDisconnected{panel="s3"}` fires**; one Discord notification sent |
| 10:12:13 | Errors change to `[Errno 113] No route to host`: the board is off the network |
| ≈17:30 | Asked "all done here?", **I report both boards running the new firmware and reporting boot reasons**, without checking the S3. It had been dark for 8.5 hours |
| 18:10:45 | Taking a baseline before the 0.31.0 deploy, I find the S3 holding no stream and the alert firing |
| 18:18:08 | led-visualsgen 0.31.0 pod starts; `generative-dim` resumes on the (dark) S3 at 18:18:12 |
| ≈18:20 | Owner reports the S3 black, with no LED activity |
| 18:24:24 | **Owner power-cycles the S3.** It reconnects with `reset=POWER_ON run=STARTUP`, no crash recorded; firmware check 304 at 18:24:55 |
| 18:24:35 | The Home app turns the S3 off (`POST /p/s3/power`): `generative-dim stopped (the panel was turned off)` |

## Root cause, at the layer that enforces it

**Narrowed, not established.** `code.py` on the S3 stopped without raising a
Python exception, most likely a crash below Python into safe mode. The trigger
correlates with frame-stream switching on port 5001 (2 of 2 stops, under two
different scenes). The layer
that should enforce recovery is the board, and it has nothing that acts when
`code.py` is not running: the crash record and reset from 0.29.0 sit inside
`code.py` and only cover exceptions; there is no `safemode.py` and no watchdog.

## Why it was missed

- **By me, three times.** The morning's write-up blamed random mode and
  advised against running it unattended, as a recommendation rather than a
  change; the load that actually preceded both stops, frame-stream switching,
  kept running in another scene. Then at ≈17:30
  I told the owner both boards were reporting on the new firmware without
  looking at the S3, which by then had been dark for 8.5 hours; I found it
  only because the next deploy needed a baseline. Then I drafted this
  write-up, and asked the owner to "pause random mode", before checking which
  scene the log said was running; random mode was not running at all.
- **By monitoring:** it did not miss this. The alert fired 16 minutes in and
  was delivered. What was missing was anything that acted on it, on the
  board or by a person.

## Verification

```sh
kubectl -n visuals logs deploy/led-visualsgen --timestamps | grep -E '\[boot:s3\]|GET /p/64x64/stream' | tail -3
# expect the 18:24 boot (reset=POWER_ON run=STARTUP) and stream holds since
curl -s 127.0.0.1:18080/p/s3/status | jq '{streams, boot}'   # via a port-forward to svc/led-visualsgen
# max(homeassistant_entity_available{entity="media_player.led_s3"}): 0 from 08:54 to 18:24
```

## Prevention

**Landed now:** this write-up. The M4's ESP32 reset (0.31.0, #37) is
unrelated to this stop.

**Open, each with an issue:**

- [#30](https://github.com/redondos/ledwall/issues/30) **A `safemode.py` for the S3**
  that records `supervisor.runtime.safe_mode_reason` in nvm and resets the board
  back out of safe mode, with a counter so a crash at boot cannot loop. This
  would have turned 9.5 hours into about a minute and named the cause.
- [#31](https://github.com/redondos/ledwall/issues/31) **A hardware watchdog**
  for the hang case, which this stop was not.
- **Frame-stream scenes on the S3** (`generative-dim`, random mode): the S3 is
  off as of 18:24:35, and turning it on resumes `generative-dim`. The owner
  chose to pause the suspected load until safe-mode recovery ships, so until
  then the S3 should be turned on to something without frame-stream steps.
