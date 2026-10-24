#!/usr/bin/env bash
# Preflight for the twozero MCP bridge into TouchDesigner.
#
# Why this exists: an agent samples its MCP tool set ONCE, when the session
# connects, and never retries. A session opened while port 40404 was refusing
# connections has zero td_* tools for its entire life, and nothing you do in
# TouchDesigner afterwards changes that. Run this BEFORE opening the session.
#
# See docs/operations/incident-2026-09-02-twozero-mcp-session-ordering.md
#
# Usage:  ./integrations/td/twozero_preflight.sh
# Exit:   0 = safe to open an agent session, 1 = do not bother yet.

set -uo pipefail

HUB_URL="${TWOZERO_URL:-http://localhost:40404/}"
AGENT_CFG="${TWOZERO_AGENT_CFG:-$HOME/.claude.json}"
MIN_BUILD=33070   # skill requirement: TD 2025.33070+
fails=0

pass() { printf '  \033[32mPASS\033[0m  %s\n' "$1"; }
fail() { printf '  \033[31mFAIL\033[0m  %s\n' "$1"; fails=$((fails + 1)); }
warn() { printf '  \033[33mWARN\033[0m  %s\n' "$1"; }
note() { printf '        %s\n' "$1"; }

echo "twozero preflight -> $HUB_URL"
echo

# 0. The instruments themselves. A probe that cannot succeed is not evidence:
#    a missing binary and a dead server both look like silence otherwise.
echo "[0] instruments"
for bin in curl jq; do
    command -v "$bin" >/dev/null 2>&1 \
        && pass "$bin present ($(command -v "$bin"))" \
        || fail "$bin missing — every check below would report a false negative"
done
[ "$fails" -eq 0 ] || { echo; echo "cannot probe reliably; install the above first"; exit 1; }

# 1. Is the hub actually answering? Distinguish refused from garbage.
echo
echo "[1] hub"
body="$(curl -s -m 5 "$HUB_URL" 2>/dev/null)"
rc=$?
if [ "$rc" -ne 0 ]; then
    fail "no answer on $HUB_URL (curl exit $rc; 7 = connection refused)"
    note "TouchDesigner is not running, or twozero's MCP server is off."
    note "In TD: TOOLS -> Settings -> MCP -> Auto start / Port 40404."
    echo; echo "PREFLIGHT FAILED ($fails)"; exit 1
elif ! printf '%s' "$body" | jq -e '.hub == true' >/dev/null 2>&1; then
    fail "$HUB_URL answered but it is not a twozero hub"
    note "another process owns that port: $(printf '%s' "$body" | head -c 120)"
    echo; echo "PREFLIGHT FAILED ($fails)"; exit 1
fi
pass "hub responding (uptime $(printf '%s' "$body" | jq -r '.uptime | floor')s)"

# 2. Which project is registered? The installer's own scratch project is the
#    trap here: the hub is perfectly healthy and serving the wrong patch.
echo
echo "[2] registered project"
count="$(printf '%s' "$body" | jq -r '.instances | length')"
if [ "$count" -eq 0 ]; then
    fail "hub is up but no TD instance is registered"
    note "open your project in TD, or TOOLS -> Settings -> ACTIONS -> Reconnect agents"
else
    printf '%s' "$body" | jq -r '.instances[] | "\(.project)\t\(.projectPath)\t\(.ops)\t\(.role)"' |
        while IFS=$'\t' read -r proj path ops role; do
            pass "$proj  ($ops ops, role=$role)"
            note "$path"
            case "$proj" in
                twozero*|Untitled*) warn "that is the installer's scratch project, not your work — File -> Save As first" ;;
            esac
            case "$path" in
                "$HOME/Downloads"*) warn "project lives in ~/Downloads; an unsaved project there is never written to disk" ;;
            esac
        done
    [ "$count" -gt 1 ] && warn "$count instances registered; the agent will need the right instanceId"
fi

# 3. Build floor. Declared support is not the same as an installed build.
echo
echo "[3] TD build"
build="$(printf '%s' "$body" | jq -r '[.instances[].tdVersion] | first // empty')"
if [ -z "$build" ]; then
    warn "no instance to report a build"
else
    minor="${build#*.}"
    if [ "${minor%%[^0-9]*}" -ge "$MIN_BUILD" ] 2>/dev/null; then
        pass "$build (>= 2025.$MIN_BUILD)"
    else
        fail "$build is below the required 2025.$MIN_BUILD"
    fi
fi

# 4. Agent-side registration. This is a declaration, not enforcement — it only
#    says where a session WOULD connect.
echo
echo "[4] agent registration"
if [ ! -r "$AGENT_CFG" ]; then
    fail "cannot read $AGENT_CFG"
elif entry="$(jq -e -c '.mcpServers.twozero_td' "$AGENT_CFG" 2>/dev/null)"; then
    pass "twozero_td -> $entry"
    cfg_port="$(printf '%s' "$entry" | jq -r '.url' | sed -n 's|.*:\([0-9]*\)/.*|\1|p')"
    hub_port="$(printf '%s' "$HUB_URL" | sed -n 's|.*:\([0-9]*\)/*$|\1|p')"
    [ -n "$cfg_port" ] && [ -n "$hub_port" ] && [ "$cfg_port" != "$hub_port" ] &&
        fail "registered port $cfg_port != live hub port $hub_port"
else
    fail "twozero_td absent from $AGENT_CFG mcpServers"
fi

# 5. Who holds the agent slot.
echo
echo "[5] agent slot"
agents="$(printf '%s' "$body" | jq -r '.connected_agents')"
if [ "$agents" -eq 0 ]; then
    pass "connected_agents=0 — free, the next session claims it"
else
    warn "connected_agents=$agents — a client is already attached"
    note "if your new session has no td_* tools, that slot is held by another one"
fi

echo
if [ "$fails" -eq 0 ]; then
    echo "PREFLIGHT OK — open a NEW agent session now."
    echo
    echo "This script CANNOT verify the one thing that matters most: whether that"
    echo "session mounted the tools. Confirm both, in the new session:"
    echo "    curl -s $HUB_URL | jq '.connected_agents'   # must have incremented"
    echo "    ask the agent to call td_get_focus           # must not be 'no such tool'"
    echo "A live session with no td_* tools is unfixable. Quit it and reopen."
    exit 0
fi
echo "PREFLIGHT FAILED ($fails) — a session opened now would be blind."
exit 1
