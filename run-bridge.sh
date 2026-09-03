#!/bin/sh
# Launcher for the Chromatik -> MatrixPortal bridge (USB serial or TCP).
#
#   ./run-bridge.sh                            # production: OPC server on :7890
#   ./run-bridge.sh --test plasma              # standalone test animation
#   ./run-bridge.sh --panel 64x64 --tcp 198.51.100.195   # S3 over WiFi
#
# Extra args pass straight through to bridge.py (--port, --tcp, --fps, ...).
# Restarts the bridge if it dies (device unplugged, serial error, board reset)
# and keeps retrying until the device comes back. Ctrl-C exits cleanly.

set -u
cd "$(dirname "$0")"

command -v uv >/dev/null 2>&1 || {
    echo "error: uv not found (brew install uv)" >&2
    exit 1
}

# --tcp reaches the board over WiFi, so a serial port is not required - and
# demanding one would loop forever against an S3 that is not plugged in.
use_tcp=no
for arg in "$@"; do
    case "$arg" in
        --tcp|--tcp=*) use_tcp=yes ;;
    esac
done

while :; do
    if [ "$use_tcp" = no ] && ! ls /dev/cu.usbmodem* >/dev/null 2>&1; then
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
