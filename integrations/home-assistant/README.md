# Home Assistant and Apple Home

[`ledwall.yaml`](ledwall.yaml) is a Home Assistant package that turns each
panel into a TV: in Home Assistant a `media_player`, in Apple Home a
television with power and an input list. Turn a panel off from the Home app,
pick "Aurora" as its input, ask Siri, or switch it from any automation.

Home Assistant is just another client of the ledwall server's API. It never
talks to the boards, and every call it makes (`show`, `power`, `scene`) is
one a guest may make, so it needs no owner rights.

## How it maps

| Apple Home | Home Assistant | ledwall |
|---|---|---|
| TV power off | `media_player.turn_off` | `POST /p/<panel>/power {"on": false}`: black |
| TV power on | `media_player.turn_on` | `POST /p/<panel>/power {"on": true}`: whatever was up before |
| Inputs | `source_list` | everything the panel can switch to **without a flash write**: Server, its scenes, the effects and GIF slots on its flash, and presets for streams, live scripts or tuned effects |
| No Response | `unavailable` | the board holds no stream to the server |

Baked content (`catalog`, `pattern`) is never an input: every apply would be
a flash write, and a remote with a flash-wear button is a bad remote.

New inputs appear on their own. The package polls `/presets`, `/scenes` and
each panel's slots every 5 minutes and HomeKit rebuilds the TV when the list
changes; an automation also rebuilds a TV two minutes after it comes back
from No Response, because HomeKit skips rebuilds while a TV is unavailable.
Room, position and input names set in the Home app survive the rebuilds.

## Install

1. Enable packages in `configuration.yaml`, if you have not already:

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

2. Copy `ledwall.yaml` into `config/packages/` and replace every
   `http://ledwall.example:8080` with your server's address.
3. Edit `rules` in the `LED wall — follow scenes` automation to match your
   own scenes, or delete that automation.
4. Restart Home Assistant. It posts a notification per TV with a HomeKit
   setup code (**Settings → Notifications**).
5. In the Home app: **+ → Add Accessory → More options…**, pick `LED S3` or
   `LED M4`, and enter the code.

The panel ids (`s3`, `m4`) and names are this repo's two boards; for other
panels, rename them throughout.

## From automations

```yaml
- action: media_player.select_source       # an input, by its label
  target: {entity_id: media_player.led_s3}
  data: {source: Aurora}
- action: script.ledwall_show              # anything POST /show takes
  data: {panel: s3, spec: {kind: fx, name: ripples, knobs: {SPEED: 2}}}
- action: script.ledwall_power
  data: {panel: m4, "on": false}
```

Never call `ledwall_show` with `pattern` or `catalog` on a timer: each one
rewrites the board's flash. A manual show cancels a scene running on that
panel, by design.

## What else is in the package

- `sensor.ledwall_<panel>_status`: what the board reports it is showing,
  refreshed every 30 s, with streams, slots and scene as attributes.
- `binary_sensor.ledwall_<panel>_scene_dark`: on when a scene is playing but
  the board shows black, which means it fell back on its own. Alert on it.
- `LED wall — follow scenes`: panels follow your house scenes, and a panel
  that was offline when a scene fired catches up when it reconnects.
