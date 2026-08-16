#!/bin/sh
# Copy the gifs/ playlist onto the MatrixPortal's flash.
#
#   ./sync-gifs.sh                  # sync every gifs/*.gif
#   ./sync-gifs.sh gifs/fire.gif …  # sync just these
#
# The device plays /gifs/*.gif in alphabetical order and switches with the
# side buttons (UP = next, DOWN = previous). Copying files does not disturb
# the current selection, which lives in the board's nvm.

set -u
cd "$(dirname "$0")"

VOL=${CIRCUITPY:-/Volumes/CIRCUITPY}
[ -d "$VOL" ] || {
    echo "error: $VOL not mounted (plug in the display)" >&2
    exit 1
}

[ "$#" -gt 0 ] || set -- gifs/*.gif

need=0
for f in "$@"; do
    [ -f "$f" ] || { echo "error: no such gif: $f" >&2; exit 1; }
    need=$((need + $(wc -c <"$f")))
done
free=$(($(df -k "$VOL" | awk 'NR==2 {print $4}') * 1024))
# The old playlist is replaced, so its bytes count as free.
have=$free
[ -d "$VOL/gifs" ] && have=$((free + $(du -sk "$VOL/gifs" | cut -f1) * 1024))
if [ "$need" -gt "$have" ]; then
    echo "error: playlist needs $((need / 1024)) KB, only $((have / 1024)) KB available" >&2
    echo "       (re-export with a smaller --gif-colors, or clear the unused" >&2
    echo "        weather-display leftovers: $VOL/lib and $VOL/fonts)" >&2
    exit 1
fi

rm -rf "$VOL/gifs" "$VOL/play.gif"
mkdir "$VOL/gifs"
for f in "$@"; do
    cp "$f" "$VOL/gifs/" || exit 1
done
# Drop the AppleDouble sidecars macOS leaves behind (._name.gif).
command -v dot_clean >/dev/null 2>&1 && dot_clean -m "$VOL"
sync

echo "[sync-gifs] playlist on flash (button order):"
i=0
for f in "$VOL"/gifs/*.gif; do
    echo "  $i  $(basename "$f")  $(($(wc -c <"$f") / 1024)) KB"
    i=$((i + 1))
done
echo "[sync-gifs] $(df -h "$VOL" | awk 'NR==2 {print $4}') free"
