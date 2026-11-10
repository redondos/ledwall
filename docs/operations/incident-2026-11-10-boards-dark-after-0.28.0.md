# Both panels stopped running their program after the 0.28.0 deploy

**Date:** 2026-11-10
**Scope:** MatrixPortal S3 and M4, server mode, against `led-visualsgen` 0.28.0
(ledwall #29, homelab #1927), with random mode (new in 0.28.0) running on
the S3.
**User impact:** the **S3 panel was blank for about 50 minutes** (from about
03:20:37 to 04:10:40 UTC) until the owner reset it. HomeKit showed `LED S3`
as No Response from 03:23 to 04:08. The **M4 stopped talking to the server at
03:08:37** and was back at 04:11:50; HomeKit showed `LED M4` unavailable from
03:20 for 52 minutes. Whether the M4's panel was dark too is not known: when
the M4 loses the server, it normally keeps playing from flash, but it did not
reconnect either, so its program may have stopped as well. No data was lost.
Nothing was written to either board's flash.
**Resolved by:** the owner resetting both boards by hand. Neither recovered
by itself.
**Why this exists:** a user-facing outage that I caused or at least
triggered. I declared the deploy done with random mode left running and
nothing watching the boards, and the only alert waits an hour.

## Summary

0.28.0 added random mode: a scene that streams a new pick from the server to
the S3's frame port (:5001) every 1–5 minutes, picks switched by closing one
TCP connection and opening the next. After deploying it I started a random mix on
the S3, watched 20 seconds of it and one `next`, saw frames flowing, and
reported it working.

Fourteen minutes into that mix, at a stream switch (`clock` to
`gif:desert-barracuda`, 03:20:31), the S3 took 7 frames and stopped reading.
From then on its frame port **refused** connections and it never held its
control stream again. In this firmware the frame listener is bound once at
boot and never closed (`tcp_listen` in `boards/matrixportal-s3/code.py`), so
a refused port together with no `/stream` hold means **`code.py` itself was
no longer running**: an uncaught exception, a hang, or CircuitPython safe
mode. When code.py stops, CircuitPython releases the display and the sockets,
which matches a blank panel and a refused port. CircuitPython does not
restart code.py after that until it is reset, and nothing on the board does
that reset (no watchdog), so the S3 stayed blank until the owner pressed reset.

The M4 is a separate puzzle. Nothing in 0.28.0 changes what the M4 receives:
the server kept relaying its `M4-slots` scene, one `CTL gif …` every 30 s, as
it had all evening. It took four of those after the restart and went silent
after `gif liquid-surface` at 03:08:37. This is the M4's known weak spot
(opening a gif under heap pressure, incidents 2026-10-25 and 2026-10-26), but
that is a guess, not a finding.

**Update, 04:48 the same night: it happened again, and the trigger is the
server restart** ([#35](https://github.com/redondos/ledwall/issues/35)).
Deploying 0.29.0 restarted the server pod at 04:48:07. The S3 reconnected
within 15 s; the M4 made **no request at all** to the new pod, and
`media_player.led_m4` went from available (since the 04:12 reset) to
unavailable at 04:48. That makes two restarts and two M4 losses in one night.
Random mode touches only the S3, so the M4's part of this incident is the
restart, not random mode. Earlier restarts never showed it because the M4 was
unpowered from 11-03 to 11-09. And since the M4's loader already resets it after any
uncaught exception (when a `code.py.bak` exists), a board that stays silent
for an hour points at a hang, most likely in its ESP32SPI reconnect path,
not an exception.

**The cause of either stop is not established.** Both boards were reset
before anyone looked at a console, and neither firmware records why it last
stopped. What is established is the S3's trigger window, the absence of
self-recovery on both boards, and the absence of an alert within 50 minutes.

## Base rate, measured before theorising

`homeassistant_entity_available` for the two TVs over the 7 days before the
incident, 60 s resolution:

| Panel | Disconnections | 10 min or longer |
|---|---|---|
| S3 | 51 | **only this one** (03:21, 50 min) |
| M4 | 12 | an unpowered stretch from 11-03 11:16 (6.4 days), and **this one** (03:20, 52 min) |

Hour-long silences do not happen on their own. Three deploys in that window
(0.26.0, 0.27.0, 0.27.1 on 11-06) restarted the server pod the same way and
caused none, so a pod restart alone does not explain this. Random mode, a
continuous stream with a reconnect at every pick, was the new load on the S3.
It cannot explain the M4.

## Impact

- **S3:** blank about 50 min. No flash writes; slots, settings and the scene
  library are intact. It came back on `lava_lamp` (slot 11), the slot saved
  in its nvm.
- **M4:** no control from the server for 63 min (03:08:37 to 04:11:50). What its
  panel showed is unknown.
- **Not affected:** the server (one pod, healthy throughout), Home
  Assistant's other integrations, the scene library, schedules, the catalog.
- **HomeKit:** both TVs showed No Response for most of the window.
  `LedPanelDisconnected` did not fire (it needs 1 h).

## Timeline (UTC, 2026-11-10)

Server lines are from `kubectl -n visuals logs deploy/led-visualsgen
--timestamps`; availability from Prometheus; PR times from GitHub.

| Time | Event |
|---|---|
| 02:45:31 | ledwall #29 (random mode, 0.28.0) merged; `v0.28.0` tagged; image built |
| 03:02:24 | homelab #1927 merged (pin 0.28.0) |
| 03:05:45 | led-visualsgen 0.28.0 pod starts. The `M4-slots` scene resumes; the S3's `generative-dim` scene resumes |
| 03:06:21 | S3 holds `/p/64x64/stream` |
| 03:06:33 | M4 holds `/p/64x32/stream`, takes `CTL gif chladni`, reconnects (normal) |
| 03:06:45 | **I start a random mix on the S3** (`POST /p/s3/scene {"random": true}`): `live physarum`, about 15 fps accepted |
| 03:07:05 | I send `next`: `fx:ripples` with drawn knobs, about 21 fps accepted. I report random mode working on the hardware |
| 03:07:32 | homelab #1928 merged (HomeKit "Random mix" input) |
| 03:08:36 | M4 takes `CTL gif liquid-surface`, closes. **Last request from the M4** |
| 03:11:50 | Home Assistant pod restarts with #1928 |
| ≈03:15 | I report the deploy done, without looking at either board again |
| 03:06:45–03:20:31 | S3 streams: physarum, ripples, summit-city, cyclic, particles, clock, all accepted |
| 03:20:31 | Stream switch to `gif:desert-barracuda`: **7 frames, then the S3 stops reading** |
| 03:20 | HA: `LED M4` unavailable (the server's ghost hold on the M4 had just lapsed) |
| 03:21:07 | Server: `198.51.100.195:5001 unreachable for 30s: [Errno 111] Connection refused` |
| 03:23 | HA: `LED S3` unavailable |
| 03:25:13–04:10:05 | Every random-mode step: `s3 is not listening on …:5001 (Connection refused)`, one every 5 s |
| 04:10:08 | Owner selects an input in the Home app: the random mix is cancelled; the show answers 409 (no stream held) |
| ~04:10 | Owner reports "nothing is showing" |
| ~04:10:40 | **Owner resets the S3** |
| 04:10:48 | S3 holds its stream again. Its firmware check follows at 04:11:18 (304, unchanged), the usual boot +30 s; its status line says `stream none yet`, a fresh boot |
| ~04:11:50 | **Owner resets the M4** |
| 04:11:56 | M4 holds its stream again (firmware check at 04:12:27, also boot +30 s) |
| 04:13 / 04:14 | HA: both TVs available |
| 04:48:07 | led-visualsgen 0.29.0 pod starts (the S3 crash-report release). The S3 reconnects in 15 s and updates its firmware at 04:48:59 |
| 04:48 | HA: `LED M4` unavailable again; the M4 makes no request to the new pod ([#35](https://github.com/redondos/ledwall/issues/35)) |

## Root cause, at the layer that enforces it

**Not established.** What is known, layer by layer:

- **Server:** behaved as designed. It streamed, saw the refusal, kept the
  error in `scene.last_error`, and retried every step. Nothing it sent the
  S3 was different in kind from earlier live and stream scenes; random mode
  makes it continuous and adds a reconnect every few minutes.
- **S3 firmware:** the program stopped. That is the layer that has to decide
  what happens next, and today it decides nothing: no watchdog, no record of
  why it stopped. Its frame path also cannot take a new client while one is
  attached (`tcp_ready` returns early); every pick waits out the old
  connection (ENOTCONN, or `IDLE_S` = 3 s) before accepting the next. That
  path ran about 30 times without fault before this.
- **M4 firmware:** went silent after a gif switch. Same missing watchdog and
  missing record.

So the enforcing gap shared by both boards is that **a board whose program
stops stays down and cannot say why**. That gap turned an unexplained crash
into a 50-minute outage that needed a human.

## Fix

Nothing in software restored the panels. The owner reset the S3 and then the
M4. Random mode was cancelled at 04:10:08 by the
owner's Home app selection; neither board is streaming random mode now.

Verified after the reset:

```sh
(printf 'status\n'; sleep 2) | nc -w 4 198.51.100.195 5002
# ok slot 11 lava_lamp | status … srv_state=1 … gif=True err=none | stream none yet
curl -s http://led-visualsgen.visuals.svc.cluster.local:8080/p/s3/status | jq '.streams, .now'
# 1, {"kind": "fx", "name": "lava_lamp", …}
```

## Why it was missed

- **By me.** I counted 20 seconds of frames and one `next` as "random mode
  works on the real S3". I left a new, continuous load running on a board
  that had never carried it for longer than a single scene step, set no
  watch on the boards, and called the deploy done about 13 minutes before the
  S3 stopped. My post-deploy check looked at Home Assistant's logs, not at
  either board. A watch on `status.panels.*.streams` and the S3's frame
  acceptance for the next 30 minutes would have caught both stops within
  minutes. I then repeated the mistake on the 0.29.0 deploy (04:48): I
  watched the S3 take its firmware and never looked at the M4, which had
  dropped at the same minute; I found it 11 minutes later only because the
  next deploy needed an M4 baseline.
- **By monitoring.** `LedPanelDisconnected` waits **1 h**, tuned on
  2026-10-28 to ride out the S3's routine 30 s drops. The 7-day count above
  shows nothing between 10 minutes and the real outages, so the hour bought
  silence and nothing else here. Its description also assumes a disconnected
  board "keeps playing whatever is on its own flash", which was false for the S3 tonight.
- **By design.** Neither board can report why its previous run ended, so even
  a prompt alert would have arrived with no evidence. The reset that brought
  the S3 back destroyed whatever its console showed.

## Verification

```sh
# Both boards connected, S3 back on its own content:
curl -s http://visuals.example.home/status | jq '.panels | map_values({streams, now: .now.name})'
# The availability gap, as Prometheus saw it:
#   max(homeassistant_entity_available{entity=~"media_player.led_(s3|m4)"})  over 03:00–04:20Z
# No refusal from the S3 since the reset:
kubectl -n visuals logs deploy/led-visualsgen --since=10m | grep -c 'not listening'
```

## Prevention

**Landed (same night):**

- This document, and its line in `docs/components.md`.
- **Alert: homelab #1930** (merged 04:53Z). `LedPanelDisconnected` waits
  15 min instead of 1 h, justified by the 7-day count above (it would have
  fired at about 03:36 for both boards and at no other time that week), and
  its description and runbook no longer claim a disconnected board keeps
  playing from flash.
- **S3: why the last run ended, and recovery from an exception**: 0.29.0,
  ledwall #33, deployed by homelab #1933 and installed over the air by the
  S3 at 04:48:59Z. On every connect it sends `X-Boot` with its reset and run
  reason and its last uncaught exception, which it keeps in nvm across power
  cycles (shown in `status.boot` and on the Health page). An exception that
  escapes its main loop is recorded and the board resets itself, once that
  run was healthy. Verified on the board: `boot[reset=SOFTWARE run=STARTUP]`.

**Open, each with an issue:**

- **[#30](https://github.com/redondos/ledwall/issues/30) The rest of "why the last run ended".** The M4, and the
  two stops the S3 change cannot see: a hang (no exception) and a C-level
  crash into safe mode, where code.py does not run (needs a `safemode.py`).
- **[#31](https://github.com/redondos/ledwall/issues/31) Firmware, both boards: a hardware watchdog.** `microcontroller.watchdog`
  in RESET mode, fed by the main loop, so a stopped or wedged program resets
  the board within about a minute instead of waiting for a person. This is an
  OTA firmware change to both boards. The M4 has burned a night on a bad OTA
  before (2026-10-26), so it ships S3 first, with the boot.py rollback in place.
- **[#35](https://github.com/redondos/ledwall/issues/35) The M4 stops talking to the server after a server restart.** Until
  fixed, every led-visualsgen rollout needs an M4 reset afterwards. 0.30.0
  gives the M4 `X-Boot` (#30) so the next stop leaves a record; the watchdog
  (#31) is what would bring it back without a person.
- **Random mode** (tracked in #30): it is still the suspected trigger for
  the S3. **Superseded at 08:52 the same day:** the S3 stopped again under a
  scene with no random mode, so the suspect is frame-stream switching; see
  [incident-2026-11-10-s3-dark-9h-frame-streams](incident-2026-11-10-s3-dark-9h-frame-streams.md). An exception is now recorded and recovered from, but a hang is not
  until #31 lands, so a supervised run of an hour or more should come before
  it is left unattended again.

## Open questions

- Did the S3 stop on an exception, a hang, or a C-level crash into safe mode?
  Unknown; the reset cleared the evidence.
- Is there a common cause behind the two boards? For the M4, the server
  restart (above). For the S3, nothing points there: it came through both
  restarts and stopped 15 minutes after the first one, at a stream switch.
- What does the M4 do in the reconnect path after a restart: a socket the
  ESP32 never frees, a blocking call with no timeout? Unknown until #35 is
  looked at with a console or `X-Boot`.
