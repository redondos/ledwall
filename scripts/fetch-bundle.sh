#!/bin/sh
# Fetch the pinned CircuitPython library bundle into bundles/ (gitignored) and
# print the path of its lib/ directory. boards/*/deploy.sh calls this when
# CP_BUNDLE_LIB is unset, so a fresh checkout can deploy a board with no
# manual download. The pin lives in boards/<board>/lib.txt, first line:
#
#   bundle 10.x-mpy 20260825
#   adafruit_connection_manager
#   adafruit_requests
#
# Lines after the pin name the libraries the board needs; `--check` verifies
# each exists in the fetched lib/ (as NAME.mpy or a NAME/ package).
#
#   scripts/fetch-bundle.sh boards/matrixportal-s3/lib.txt          # fetch if absent, print lib dir
#   scripts/fetch-bundle.sh boards/matrixportal-s3/lib.txt --check  # also verify the listed libs
set -eu

cd "$(dirname "$0")/.."
LIBTXT=${1:?usage: fetch-bundle.sh boards/<board>/lib.txt [--check]}
CHECK=${2:-}
[ -f "$LIBTXT" ] || { echo "error: $LIBTXT not found" >&2; exit 1; }

set -- $(sed -n 's/^bundle[[:space:]]\{1,\}//p' "$LIBTXT" | head -1)
[ $# -eq 2 ] || { echo "error: $LIBTXT needs a line: bundle <flavour> <release>" >&2; exit 1; }
FLAVOUR=$1 RELEASE=$2
NAME="adafruit-circuitpython-bundle-$FLAVOUR-$RELEASE"
DIR="bundles/$NAME"
URL="https://github.com/adafruit/Adafruit_CircuitPython_Bundle/releases/download/$RELEASE/$NAME.zip"

if [ ! -d "$DIR/lib" ]; then
  mkdir -p bundles
  echo "[bundle] fetching $NAME (~190 MB) from GitHub releases" >&2
  curl -fL --progress-bar -o "bundles/$NAME.zip" "$URL"
  unzip -q "bundles/$NAME.zip" -d bundles
  rm -f "bundles/$NAME.zip"
  [ -d "$DIR/lib" ] || { echo "error: $DIR/lib missing after unzip" >&2; exit 1; }
fi

if [ "$CHECK" = "--check" ]; then
  MISSING=0
  for LIB in $(grep -v '^bundle\|^#\|^[[:space:]]*$' "$LIBTXT"); do
    if [ ! -e "$DIR/lib/$LIB.mpy" ] && [ ! -d "$DIR/lib/$LIB" ]; then
      echo "error: $LIB is not in $DIR/lib" >&2
      MISSING=1
    fi
  done
  [ $MISSING -eq 0 ] || exit 1
fi

echo "$DIR/lib"
