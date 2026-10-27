# Driving Chromatik from an agent (chromatik-mcp)

[chromatik-mcp](https://oveddan.github.io/chromatik-mcp/) runs an MCP server
*inside* Chromatik, so an agent can compose into the same show you are looking
at — and, via `get_frame`, actually see the composited output instead of
guessing. That closes the loop for this project: build a look in Chromatik,
look at the frame, then bake it to a GIF with `--gif` for the flash playlist.

Installed state on this machine (2026-08-16):

| Piece | Where |
|---|---|
| Package | `~/Chromatik/Packages/chromatik-mcp.jar` |
| Plugin enable flags | `~/Chromatik/.lxpreferences` → `registry.plugins[].enabled = true` |
| Pinned port | `~/.chromatik-mcp/config.json` → `{"port": 3232, "host": "127.0.0.1"}` |
| Discovery file | `~/.chromatik-mcp/status.json` (pid, port, url, connected) |
| Client entry | `~/.claude.json` → `mcpServers.chromatik` = `http://127.0.0.1:3232/mcp` |
| Agent plugin | `~/src/chromatik-mcp` cloned; local marketplace manifest at `~/src/chromatik-mcp/.claude-plugin/marketplace.json` (see below) |
| Project profile | `~/.chromatik-mcp/profiles/matrixportal.md` — full survey of `MatrixPortal.lxp` |
| Repo-owned assets in Chromatik | `Scripts/matrix-stream` → `integrations/chromatik/scripts/`, `Images/banana.png` → `images/banana.png`, both symlinks made by `integrations/chromatik/sync-chromatik.sh link` |

Four things cost real debugging time here; they are worth knowing:

- **The jar needs Chromatik 1.2.2.** It is Java 25 bytecode (class file major
  69). Chromatik 1.2.1 bundles Java 21 (max 65) and fails every class load with
  `UnsupportedClassVersionError`, hundreds of lines of it, while still logging
  the package as "loaded". Each app version carries its own JRE, so the fix is
  upgrading Chromatik, not installing a JDK.
- **The plugin ships disabled.** With it disabled, nothing starts and no
  `status.json` appears — indistinguishable at a glance from the failure above.
  Enable it in **Preferences → Plugins → Chromatik-MCP**, or set both
  `registry.plugins[].enabled` flags in `.lxpreferences` **with Chromatik
  closed** (it rewrites that file on exit and would clobber the edit).
- **Pin the port.** The server binds an ephemeral port by default, so any static
  client config goes stale on every Chromatik restart; the agent plugin's
  bundled connection also assumes 3232 because a plugin manifest cannot run
  `jq`. With the port pinned, no client config needs touching again.
- **`status.json` can be stale.** A clean exit rewrites it with
  `connected: false`, but the file still names a dead port — check `pid`
  liveness before trusting it.

Quick health check:

```sh
jq -c '{pid, port, connected}' ~/.chromatik-mcp/status.json
curl -s -X POST "$(jq -r .url ~/.chromatik-mcp/status.json)" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}}'
```

Responses come back as SSE (`event: message` / `data: {…}`), and `initialize`
returns an `Mcp-Session-Id` header that every later call must echo. The server
is **unauthenticated**, loopback-only by default — do not change `host`.

The tool surface is 102 tools: compose (`add_channel`, `add_pattern`,
`add_effect`), animate (`add_modulator`, `wire_modulator`), tune
(`get/set_parameter`, `list_parameters`, `get_component_doc`), map
(`list_fixtures`, `set_fixture_params`, `reload_fixtures`), perform (snapshots,
clips, MIDI mappings), inspect (`get_frame`, `get_project_info`,
`list_channels`), and `save_project`. Full reference:
[docs/tools.md](https://github.com/oveddan/chromatik-mcp/blob/main/docs/tools.md).

MCP tools and the agent plugin's skills only mount when the *client* starts, so
a running agent session will not see them until it restarts.

## Skills do not mount from `~/.claude/skills/`

The upstream README's install (`ln -s …/agent-plugin ~/.claude/skills/chromatik`)
is Claude Code's `<name>@skills-dir` convention, and it mounted nothing here:
this harness discovers skills under `~/.claude/plugins/marketplaces/<mp>/skills/`
and `~/.claude/plugins/cache/<mp>/`. `/plugin marketplace add` could not fix it
either, because the repo ships no marketplace manifest — only
`agent-plugin/.claude-plugin/plugin.json`. One was added locally (untracked in
that clone), so registration is now:

```sh
# in the client, after a restart
/plugin marketplace add ~/src/chromatik-mcp
/plugin install chromatik@chromatik-local
```

Until that is verified, the fallback costs nothing: read the two skills straight
off disk — `~/src/chromatik-mcp/agent-plugin/skills/driving-chromatik/SKILL.md`
(house rules: canonical paths, error codes, undo semantics, the mutate → look →
adjust loop) and `…/skills/project-profile/SKILL.md` (the profile format).

## Restarts invalidate everything you are holding

Chromatik restarts often here, and each one moves the ground:

- **PIDs and sessions die.** In-flight tool calls fail with a timeout, then
  socket errors. Recovery is: re-read `status.json`, retry — the harness
  re-initializes the session — and re-list before reusing any canonical path.
- **Nothing reaches disk without `save_project`.** Every mutation is
  in-memory only. A restart discards the whole session's work.
- **`output.enabled` can come back off** after a restart, upstream of what
  `get_frame` shows: the frame can look right while the panel stays dark.
- **Paths are positional.** `/lx/mixer/channel/N` and `…/pattern/N` shift after
  any add/remove/move.

## Putting artwork on the panel (`ImagePattern`)

`heronarts.lx.pattern.image.ImagePattern` is registered, so arbitrary art —
stills *and* animated GIFs — can go on the panel over MCP without writing a
pattern class. Three things are not guessable:

- **The file lives on a child component**, not the pattern:
  `…/pattern/1/image/fileName`. `list_parameters` on the pattern path only
  reveals it as a `children` entry.
- **A relative `fileName` resolves against `~/Chromatik/`**, not the project
  directory: `"banana.png"` means `~/Chromatik/banana.png`, so the repo's art
  is `"Images/banana.png"` via the symlink `integrations/chromatik/sync-chromatik.sh` creates.
  Absolute paths are also accepted — the Banana channel's other patterns point
  straight at `~/Pictures/*.jpeg`, which is why nothing in `~/Chromatik/Images`
  may be assumed to be the only image source.
- **A failed load is silent over MCP.** `set_parameter` echoes back the value it
  stored with no error, while the actual `java.io.IOException: Image file not
  found` goes only to `~/Chromatik/logs/Chromatik-<timestamp>.log`. `get_frame`
  returning all-black is the first MCP-visible symptom — check the log, not the
  echo.

Also on that child: `imageMode` (Clamp/Clip/Tile/Mirror), `translateX/Y/Z`,
`yaw/pitch/roll`, `scaleX/Y`, `stretchAspect`, `scrollX/Y` — all ordinary
modulatable parameters — plus `gifAnimating`, `gifLooping` and `gifCycleTimeMs`.
The flash playlist's GIFs can therefore run *inside* Chromatik as a layer,
compositing with the noise patterns, instead of only standalone on the device.

Worked example — `images/banana.png`, authored at the model's native 32×16 so
no resampling happens (`litFraction` came back 0.2246 ≈ 115 of 512 points, the
art's own 123 lit pixels):

```sh
cp images/banana.png ~/Chromatik/Images/
```

```jsonc
// add_channel      {"class":"heronarts.lx.pattern.image.ImagePattern"}  -> /lx/mixer/channel/7
// set_parameter    {"path":"/lx/mixer/channel/7/pattern/1/image/fileName","value":"Images/banana.png"}
// apply_operations: faders 1-6 -> 0, channel 7 blendMode "Normal", fader 1.0
// get_frame        {"include_image":true}   <- always look before declaring victory
```

`add_channel` ignores a `label` argument; set `/lx/mixer/channel/N/label`
afterwards. Soloing that way is destructive to the mixer's live state — the
project's own fader positions are **ch1 0.5, ch2 0.0, ch3–ch6 1.0**, and undo
will not restore them in one step because a batch is one history entry per
operation.

## Writing patterns in JavaScript (`ScriptPattern`)

`heronarts.lx.script.ScriptPattern` runs a JS file as a pattern — arbitrary
per-pixel code with no Java, no build and no restart. `integrations/chromatik/scripts/` here is
symlinked into Chromatik's script directory, so an edit in this repo is one
`reload` trigger away from the panel:

```sh
ln -sfn "$PWD/integrations/chromatik/scripts" ~/Chromatik/Scripts/matrix-stream
```

```jsonc
// add_channel   {"class":"heronarts.lx.script.ScriptPattern"}
// set_parameter {"path":"…/pattern/1/scriptName","value":"matrix-stream/warm-particles.js"}
// fire_trigger  {"path":"…/pattern/1/reload"}          <- hot reload after every edit
// get_frame     {"bus":"cue","grid":8,"litThreshold":60}
```

`integrations/chromatik/scripts/warm-particles.js` is the worked example: the JS port of `ledwall.gen`'s
`_make_particles`, so the live show and the flash playlist share one look.

What the environment actually provides (probed, because the shipped examples in
`~/Chromatik/Scripts/Examples/` only show the happy path):

- **Every `knob()`/`toggle()` becomes a real LX parameter** at
  `…/pattern/1/<name>`, so a script's controls are modulatable, MIDI-mappable
  and settable over MCP like any other parameter. This is the whole point.
- **The engine is Nashorn — ES5.1 only.** No `let`/`const`, no arrow functions,
  no `Math.imul` (that one cost a debugging round; a bitwise xorshift PRNG
  replaced it). A parse or runtime error renders the pattern **black**.
- **Errors go to `~/Chromatik/logs/`, and only there.** `print()` is callable
  but its output never reached the log file, so debugging by log statement does
  not work. Encoding answers as pixels and reading them with `get_frame` does.
- **`renderPoint(point, deltaMs)` is the only hook** — no per-frame callback and
  no `model`/`lx` global. `point.index` and a positive per-frame `deltaMs` do
  exist, so per-frame work is hoisted into an `if (point.index <= lastIndex)`
  branch that fires once per frame instead of 512 times.
- **`bus: "cue"`** on `get_frame` reads the cue buffer, so a new pattern can be
  tuned on a cued, fader-at-zero channel without disturbing the main mix.
- Useful globals seen in the examples: `hsb()`, `gray()`, `lerp()`, `clamp()`,
  `LXUtils.dist()`, `LXColor.multiply()`, and `point.xn/yn` normalised coords.

## What the profile already answers

`~/.chromatik-mcp/profiles/matrixportal.md` is a full six-concern survey of
`MatrixPortal.lxp` (mixer, colour, effects, per-instance modulation tables,
global modulation, external control) — read it before re-deriving anything.
The short version: six single-pattern channels composited by blend mode (two of
them *subtractive*), no groups, no views, no playlist cycling; all modulation is
free-running Perlin `NoiseModulator` at full depth onto swarm/plane positions,
with tempo sync unused everywhere and MIDI/OSC wired off; colour is Static on
both palette-capable instances, and the one-colour palette has no subscribers.
The composite renders a dark-red field (`#9c2121` over ~85% of the panel) —
which is the look the GIF playlist was built to get *away* from.
