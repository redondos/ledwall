#!/bin/sh
# Copy the matching playlist onto the MatrixPortal S3's flash.
#
#   scripts/sync-gifs.sh            # the numbered playlist: S3 <- catalog/gifs-s3/
#   scripts/sync-gifs.sh catalog/gifs/fire.gif …  # sync an explicit set
#
# The M4 is refused: led-visualsgen owns that board's /gifs now and keeps a
# manifest of what it put there, which a USB copy would silently invalidate.
#
# The device plays /gifs/*.gif in alphabetical order and switches with the
# side buttons (UP = next, DOWN = previous). Copying files does not disturb
# the current selection, which lives in the board's nvm.

set -u
cd "$(dirname "$0")/.."  # repo root

VOL=${CIRCUITPY:-/Volumes/CIRCUITPY}
[ -d "$VOL" ] || {
    echo "error: $VOL not mounted (plug in the display)" >&2
    exit 1
}
[ -f "$VOL/boot_out.txt" ] || {
    echo "error: $VOL has no boot_out.txt; refusing to replace files on an unverified volume" >&2
    exit 1
}
BOOT_OUT=$(cat "$VOL/boot_out.txt")
case "$BOOT_OUT" in
    *"Board ID:matrixportal_m4"*)
        echo "error: the server owns the M4's /gifs; it keeps a manifest of" >&2
        echo "       what is on that flash and a USB copy would invalidate it." >&2
        echo "       Use the web UI's Slots tab, or POST /p/m4/gifs and" >&2
        echo "       DELETE /p/m4/gifs/<name>." >&2
        exit 1
        ;;
    *"Board ID:adafruit_matrixportal_s3"*) DEFAULT_GIFS='catalog/gifs-s3/[0-9]-*.gif' ;;
    *)
        echo "error: $VOL is not a supported MatrixPortal; refusing to replace files" >&2
        exit 1
        ;;
esac

[ "$#" -gt 0 ] || set -- $DEFAULT_GIFS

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
    echo "       (re-export with a smaller --gif-colors or remove unrelated" >&2
    echo "        files from the board after backing them up)" >&2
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
