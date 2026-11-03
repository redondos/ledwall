#!/bin/sh
# mpy-cross for the MatrixPortal M4's CircuitPython (10.2.1, the .uf2 in
# firmware/), Adafruit's prebuilt binary pinned by digest — the same pin
# visualsgen/Dockerfile uses, so the cable path and the image compile the
# same bytes. Caches under .cache/ and forwards every argument:
#
#   scripts/mpy-cross.sh -o boards/matrixportal-m4/m4app.mpy /tmp/app.py
#
# Build the M4's code.py for the cable exactly as the server would send it:
#
#   python3 -m ledwall.firmware boards/matrixportal-m4/app.py > /tmp/app.py
#   scripts/mpy-cross.sh -o boards/matrixportal-m4/m4app.mpy /tmp/app.py
#   cp boards/matrixportal-m4/m4app.mpy /Volumes/CIRCUITPY/m4app.mpy
#   python3 -m ledwall.firmware boards/matrixportal-m4/code.py \
#       boards/matrixportal-m4/m4app.mpy > /Volumes/CIRCUITPY/code.py && sync
#
# The .mpy goes first and separately: writing code.py auto-reloads the board,
# and over USB the Mac owns the flash, so the loader cannot write /m4app.mpy
# itself (it runs whatever is there). Over the air the server's code.py is
# enough; the loader extracts it on the first wall-power boot.
#
# A CircuitPython upgrade on the board means a new pin here AND in the
# Dockerfile: a .mpy from the wrong major does not load (ValueError at
# import; the loader resets into boot.py's rollback).
set -eu
VERSION=10.2.1
case "$(uname -s)-$(uname -m)" in
  Darwin-arm64)
    NAME="mpy-cross-macos-$VERSION-arm64"
    URL="https://adafruit-circuit-python.s3.amazonaws.com/bin/mpy-cross/macos/$NAME"
    SHA256=7c5c3f4c85be14a552ddc3d84ec9339af3a1e4a0a43196750a00baa642da5c85 ;;
  Linux-x86_64)
    NAME="mpy-cross-linux-amd64-$VERSION.static"
    URL="https://adafruit-circuit-python.s3.amazonaws.com/bin/mpy-cross/linux-amd64/$NAME"
    SHA256=c85a9bdb3db06d8e77b600d1d025686b753448be89bb14082ee6e3a01e3c13fe ;;
  *) echo "mpy-cross.sh: no pinned binary for $(uname -s)-$(uname -m)" >&2; exit 2 ;;
esac
HERE=$(cd "$(dirname "$0")/.." && pwd)
BIN="$HERE/.cache/$NAME"
if [ ! -x "$BIN" ]; then
  mkdir -p "$HERE/.cache"
  curl -fsSL "$URL" -o "$BIN.part"
  echo "$SHA256  $BIN.part" | shasum -a 256 -c - >/dev/null
  chmod +x "$BIN.part" && mv "$BIN.part" "$BIN"
fi
exec "$BIN" "$@"
