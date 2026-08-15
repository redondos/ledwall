#!/bin/sh
# Launcher for the Chromatik -> MatrixPortal USB bridge.
#
#   ./run-bridge.sh                 # production: OPC server on :7890
#   ./run-bridge.sh --test plasma   # standalone test animation, no Chromatik
#
# Extra args pass straight through to bridge.py (--port, --fps, ...).
# Restarts the bridge if it dies (device unplugged, serial error) and keeps
# retrying until the device comes back. Ctrl-C exits cleanly.

set -u
cd "$(dirname "$0")"

command -v uv >/dev/null 2>&1 || {
    echo "error: uv not found (brew install uv)" >&2
    exit 1
}

while :; do
    if ! ls /dev/cu.usbmodem* >/dev/null 2>&1; then
        echo "[run-bridge] no MatrixPortal serial port; is the display plugged in?" >&2
        echo "[run-bridge] (if freshly plugged, the data channel needs boot.py -> press RESET once)" >&2
        sleep 3
        continue
    fi

    uv run --quiet bridge/bridge.py "$@"
    code=$?
    [ "$code" -eq 0 ] && exit 0   # clean exit (Ctrl-C)

    echo "[run-bridge] bridge exited with code $code; retrying in 2s" >&2
    sleep 2
done
