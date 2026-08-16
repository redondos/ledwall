#!/bin/sh
# Point Chromatik's content directory at the assets THIS REPO owns.
#
#   ./sync-chromatik.sh          # status: what is linked, what has drifted
#   ./sync-chromatik.sh link     # (re)create the symlinks — idempotent
#   ./sync-chromatik.sh pull     # copy the live project file back into the repo
#   ./sync-chromatik.sh push     # install the repo's project file into Chromatik
#
# Chromatik resolves a RELATIVE media path against its content directory
# (~/Chromatik), not against the project file, so repo assets cannot just be
# referenced by a relative path from here. Symlinking is what keeps this repo
# the source of truth: `Images/banana.png` and `matrix-stream/<name>.js` resolve
# through links back into this checkout, so an edit here is live after a
# `reload` trigger with no copy step to forget.
#
# SCOPE — this script only ever touches assets created by this project:
#     Scripts/matrix-stream  ->  scripts/
#     Images/banana.png      ->  images/banana.png
# Everything else in ~/Chromatik belongs to the user. In particular:
#   - Fixtures/MatrixPortal.lxf is a plain copy, left alone (the repo keeps its
#     own in fixtures/; `reload_fixtures` picks up edits, nothing watches disk).
#   - The Banana channel's other ImagePatterns point at ABSOLUTE paths under
#     ~/Pictures. A MediaPathParameter accepts absolute paths as well as
#     content-relative ones; those files are not this repo's to move.
#
# The project file is deliberately a COPY, not a link: Chromatik rewrites it on
# save, and a rewrite that replaces rather than writes through would silently
# turn the link into a regular file and strand the repo copy. Run `pull` after
# saving in Chromatik, then commit.

set -u
cd "$(dirname "$0")"
REPO=$(pwd)
LX=${CHROMATIK_HOME:-$HOME/Chromatik}

[ -d "$LX" ] || { echo "error: $LX not found (is Chromatik installed?)" >&2; exit 1; }

link() {
    mkdir -p "$LX/Images" "$LX/Scripts"
    ln -sfn "$REPO/scripts"           "$LX/Scripts/matrix-stream"
    ln -sfn "$REPO/images/banana.png" "$LX/Images/banana.png"
    echo "[sync] Scripts/matrix-stream -> scripts/    (scriptName: matrix-stream/<name>.js)"
    echo "[sync] Images/banana.png     -> images/banana.png    (fileName: Images/banana.png)"
}

pull() {
    cp "$LX/Projects/MatrixPortal.lxp" chromatik/MatrixPortal.lxp || exit 1
    echo "[sync] pulled MatrixPortal.lxp into chromatik/ — commit it"
}

push() {
    cp chromatik/MatrixPortal.lxp "$LX/Projects/MatrixPortal.lxp" || exit 1
    echo "[sync] pushed MatrixPortal.lxp — reopen it in Chromatik to load"
}

status() {
    for l in "$LX/Scripts/matrix-stream" "$LX/Images/banana.png"; do
        if [ -L "$l" ]; then
            echo "  link   $(basename "$l") -> $(readlink "$l")"
        elif [ -e "$l" ]; then
            echo "  COPY   $(basename "$l")  (not linked — run: $0 link)"
        else
            echo "  absent $(basename "$l")  (run: $0 link)"
        fi
    done
    if cmp -s "$LX/Projects/MatrixPortal.lxp" chromatik/MatrixPortal.lxp 2>/dev/null; then
        echo "  same   MatrixPortal.lxp"
    else
        echo "  DRIFT  MatrixPortal.lxp — live file differs from chromatik/MatrixPortal.lxp"
        echo "         (pull to take the live one, push to overwrite it)"
    fi
}

case "${1:-status}" in
    link)   link ;;
    pull)   pull ;;
    push)   push ;;
    status) status ;;
    *) echo "usage: $0 [link|pull|push|status]" >&2; exit 2 ;;
esac
