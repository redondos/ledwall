# twozero MCP: a session that could never see TouchDesigner

**Date:** 2026-09-02
**Scope:** `matrix-stream` — first wiring of the twozero MCP plugin (3.312) so an
agent can drive TouchDesigner alongside the existing Chromatik and bridge paths.
**User impact:** none. No production service, no confirmed data loss, no change
to the M4/S3 frame path.
**Why this exists anyway:** the user asked "show me what you can see in my TD
project" and the honest answer was *nothing*, for a reason no amount of fixing
TouchDesigner could resolve. Two of my probes reported the right answer for the
wrong reason, one claim was made from a stale directory listing, and a 51x drop
in operator count came within one sentence of being reported as data loss. The
ordering constraint at the centre of this is armed every time TD restarts or the
plugin updates.

## Summary

The agent session was opened before twozero's MCP server existed. That single
ordering mistake is unrecoverable within the session:

1. An agent samples its MCP tool set **once, at connect, and never retries**.
   My session connected while port 40404 was refusing connections, so it mounted
   108 tool devices — `chromatik`, `semble`, and **zero `td_*`** — and held that
   set for its entire life.
2. Everything downstream then looked like a TouchDesigner problem and was not.
   The plugin installed correctly mid-conversation, the hub came up, a project
   loaded, and the tool count never moved off zero.
3. The hub *was* healthy well before the end, but registered to
   **`twozero.1.toe` in `~/Downloads`** — the installer's own scratch project.
   A fresh session at that moment would have connected successfully and shown
   the user the installer patch. Healthy transport, wrong target.
4. Operator count then read 3519 on that instance and 68 on the saved project.
   The seductive reading is 3451 lost operators. It is almost certainly the
   plugin's own UI networks (`rudiment_browser.tox`, `hub2.tox`,
   `connect_wizard.tox` — 2.4 MB of `.tox`), which the installer project
   legitimately contains and a saved project does not.

The instruments and the ordering cost the entire session. The plugin worked.

## Timeline (local, 2026-09-02)

| Time | Event | Evidence |
|---|---|---|
| 13:48:12 | `twozero.tox` downloaded, 2,470,748 B | `~/Downloads/twozero.tox` mtime |
| 13:59:28 | TD started with **no project argument** (untitled) | `ps -o lstart -p 57355` |
| ~14:00 | **Agent session connects.** Port 40404 refused; tool set frozen at 108 devices, 0 `td_*` | `curl` exit 7; `xd://` listing |
| 14:01:30 | Second TD started on `~/Downloads/twozero.tox` — the installer | `ps -o lstart -p 62248` |
| 14:01:52 | Install completes: `cleanUi stripped foreign /ui injection(s): ['start']` | `pisangVersions/install_debug.log` |
| ~14:02 | First scan sees `twozero_install_fda_pending`; a live `stat` seconds later shows it gone | `glob` vs `stat` disagreeing |
| ~14:02 | Hub first observed: pid 64319, **uptime 0.84 s**, instance `twozero.1.toe`, 56 ops, `connected_agents: 0` | `curl :40404/` |
| ~14:05 | Hub pid 71718, instance pid 70154, **3519 ops**, `connected_agents: 1` | `curl :40404/` |
| 14:07:29 | `integrations/touchdesigner/Example.toe` written, 4,298 B | file mtime |
| ~14:08 | Hub instance pid 76238 → `Example.toe`, 68 ops, role `controller` | `curl :40404/` |
| — | This session's tool count re-checked: still 108 devices, still **0** `td_*` | `xd://` listing |

## Root cause

**The tool set is sampled at connect and never refreshed.** That is the layer
that *enforces* what an agent can do. Everything else in the chain is a
declaration:

- `~/.claude.json` declaring `twozero_td → http://localhost:40404/mcp` says only
  where a session *would* connect. It was correct the entire time and bought
  nothing.
- twozero's **MCP → Auto start** being on says the server will come up
  eventually. It did — roughly two minutes too late.
- TD's **ACTIONS → Reconnect agents** reconnects *TD's* side. It cannot inject
  tools into an agent process that already sampled its inventory.

Same shape as this repo's earlier `boot.py` finding: `usb_cdc.enable(...)`
declaring two CDC ports does not mean the hardware has the endpoints. Verify the
layer that enforces, not the layer that declares.

The forced ordering, which nothing in the software will tell you:

```
TD open + project loaded  ->  hub listening on 40404  ->  NEW agent session  ->  td_* mounted
                                     |
                                     +-- already-running session: never retries, 0 tools, unfixable
```

## My mistakes, recorded so they are not repeated

**1. A probe that could not fail correctly — and got the right answer anyway.**
To check whether `td_*` tools were mounted I ran, in bash:

```sh
read xd:// | grep -ci 'td_'      # => 0
```

`read` in bash is the **shell builtin**, not the harness tool. It consumed the
string `xd://` as a variable name and printed nothing; `grep -c` counted zero
lines. The `0` was correct — there really were no `td_*` tools — which is
precisely what makes it dangerous: a broken instrument that agrees with reality
is indistinguishable from a working one, and I nearly banked the conclusion on
it. Re-checked with the actual `read` tool on `xd://`. Same family as this
repo's `wget`-less MinIO container.

**2. A claim made from a stale directory listing.** I reported
`twozero_install_fda_pending` as *the* live blocker, i.e. that the installer was
stopped awaiting Full Disk Access. A `glob` had shown the file; by the time I
ran `ls`/`stat`, it was gone — FDA had been granted and the installer had
finished at 14:01:52. The marker was a fossil of a state that had already
resolved. The correct move is a live `stat` before asserting current state, not
after. Directly the "never allege drift from a stale local read" rule.

**3. Wrong tool for a device listing.** `grep` against `xd://` returned
`xd:// is not mounted in this session`, which reads like a damning finding about
the session and is in fact just an unsupported search root. Only `read` lists
that namespace.

**4. Near-miss on alleging data loss.** 3519 ops → 68 ops is exactly the
"seductive arithmetic" trap. I counted before theorising: the plugin ships
`rudiment_browser.tox`, `hub2.tox`, `connect_wizard.tox` and `quickTour.tox`
under `pisangVersions/2025.33230/`, totalling 2.4 MB of network, so an installer
project holding thousands of operators is the expected state and a saved project
not holding them is also expected. I reported it as *almost certainly benign,
stated plainly rather than assumed* — and then verified the recovery position
honestly, because "probably fine" is not "checked":

- pid 70154 is gone (`ps -p 70154` → not found)
- no `.toe` was ever written to `~/Downloads` (`find` → nothing)
- no TD `Backup/` directory exists anywhere in the project tree or `~/Downloads`

So **had** it been real work, it would have been unrecoverable. An unsaved TD
project named after a `.tox` lives only in RAM. The near-miss is real even
though the loss was not.

## What I did not do

I did not quit, kill, or reopen the TD instance holding 3519 unsaved operators,
and did not run `pkill TouchDesigner` to "clean up" the duplicate instances.
Restarting TD was tempting — it would have reset the hub onto the right project
in one step — and it would have destroyed an unsaved network to fix a problem
that lived entirely in my own process. Naming the objects explicitly and letting
the user save first cost one extra round trip.

## Verification (copy-pasteable)

```sh
cd matrix-stream

# every gate, with pass/fail and the reason
./integrations/td/twozero_preflight.sh          # exit 0 = safe to open a session

# the raw state it reads
curl -s http://localhost:40404/ | jq '{
  connected_agents,
  instances: (.instances | map_values({project, projectPath, ops, role, tdVersion}))
}'
```

Expected shape when correct — note `project`, which is the field that catches
the installer-patch trap:

```json
{
  "connected_agents": 0,
  "instances": {
    "127.0.0.1_76238": {
      "project": "Example.toe",
      "projectPath": ".../matrix-stream/touchdesigner",
      "ops": 68,
      "role": "controller",
      "tdVersion": "2025.33230"
    }
  }
}
```

Then, **in the new session**, both checks — either alone can lie:

```sh
curl -s http://localhost:40404/ | jq '.connected_agents'   # must have incremented
```

and have the agent call `td_get_focus`. `connected_agents` incremented but
`td_get_focus` missing means a *different* client holds the slot. A live session
with no `td_*` tools is unfixable: quit it and reopen.

`integrations/td/twozero_preflight.sh` is itself held to the standard this repo already
applies to `probe_socket.py` — it was not shipped until every branch had been
*seen to fail*. Exercised against stub hubs on ports 40997/40998:

| Forced condition | Reported |
|---|---|
| Port refused | `FAIL no answer (curl exit 7)`, exit 1 |
| Port answered by a non-hub | `FAIL answered but it is not a twozero hub`, exit 1 |
| Installer project in `~/Downloads` | two `WARN`s naming the scratch-project and never-written-to-disk traps |
| Build 2025.32820 | `FAIL below the required 2025.33070`, exit 1 |
| Registered port ≠ live hub port | `FAIL registered port 40404 != live hub port 40998`, exit 1 |
| `twozero_td` absent from config | `FAIL absent from mcpServers`, exit 1 |
| `curl`/`jq` missing | `FAIL … every check below would report a false negative`, exits before probing |

That last row exists because of mistake #1: the script refuses to report on a
world it cannot actually measure. Forcing the non-hub case also found a real bug
— the failure note hardcoded "port 40404" while probing 40997 — which is the
whole argument for testing the negative path.

## Prevention — what landed in this change

| Fault | Fix |
|---|---|
| Session opened before the hub exists → 0 tools, whole session wasted | `integrations/td/twozero_preflight.sh`: one command, six gates, exit code; run it *before* opening a session |
| Hub healthy but serving the installer's scratch project | preflight warns on `twozero*`/`Untitled*` project names and on any project under `~/Downloads` |
| Unsaved project named after a `.tox` has no disk copy and no `Backup/` | the same warning names the consequence, not just the condition |
| Preflight itself returning false negatives | gate 0 verifies `curl`/`jq` exist and exits before probing if not; every branch exercised against stub hubs |
| Build floor assumed rather than read | preflight compares the hub's reported `tdVersion` against 2025.33070 numerically |
| Registered port silently diverging from the live hub | preflight compares `~/.claude.json`'s URL port against the probed port |
| The one thing preflight *cannot* check | it says so in its own success output, and prints the two in-session commands that do check it |
| Ordering constraint undocumented | this file, plus a `README.md` component-table row |

## Still open

- **No way to detect a blind session from inside it.** `connected_agents` is
  the only signal, and it cannot distinguish "my session holds the slot" from
  "another client does". During this session it read `1` while my own tool count
  was `0`. A per-session identifier in the hub's instance report would settle
  it; that is upstream in twozero, not here.
- **`Example.toe` has no recovery point.** 4,298 B, no `Backup/` beside it. TD
  writes backups only for projects that have been saved at least once, so the
  first real network needs an explicit save before iteration, not after.
- **Preflight cannot see a second TD instance's project.** It warns when more
  than one instance is registered but does not resolve which `instanceId` an
  agent will bind to. Only one instance has existed at a time so far.
