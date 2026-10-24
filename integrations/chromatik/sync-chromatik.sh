#!/bin/sh
# Point Chromatik's content directory at the assets THIS REPO owns.
#
#   integrations/chromatik/sync-chromatik.sh          # status: links, S3 fixture, both projects
#   integrations/chromatik/sync-chromatik.sh link     # (re)create links and install the S3 fixture
#   integrations/chromatik/sync-chromatik.sh pull     # copy the live M4 project back into the repo
#   integrations/chromatik/sync-chromatik.sh push     # install the repo's M4 project
#   integrations/chromatik/sync-chromatik.sh pull-s3  # copy the live S3 project back into the repo
#   integrations/chromatik/sync-chromatik.sh push-s3  # install the repo's S3 project
#
# Chromatik resolves a RELATIVE media path against its content directory
# (~/Chromatik), not against the project file, so repo assets cannot just be
# referenced by a relative path from here. Symlinking is what keeps this repo
# the source of truth: `Images/banana.png` and `matrix-stream/<name>.js` resolve
# through links back into this checkout, so an edit here is live after a
# `reload` trigger with no copy step to forget.
#
# SCOPE — this script only ever touches assets created by this project:
#     Scripts/matrix-stream       -> integrations/chromatik/scripts/
#     Images/banana.png           -> images/banana.png
#     Fixtures/MatrixPortalS3.lxf <- integrations/chromatik/fixtures/MatrixPortalS3.lxf
# The existing M4 fixture and everything else in ~/Chromatik stay untouched.
#   - The Banana channel's other ImagePatterns point at ABSOLUTE paths under
#     ~/Pictures. A MediaPathParameter accepts absolute paths as well as
#     content-relative ones; those files are not this repo's to move.
#
# The project file is deliberately a COPY, not a link: Chromatik rewrites it on
# save, and a rewrite that replaces rather than writes through would silently
# turn the link into a regular file and strand the repo copy. Run `pull` after
# saving in Chromatik, then commit.

set -u
cd "$(dirname "$0")/../.."  # repo root
REPO=$(pwd)
LX=${CHROMATIK_HOME:-$HOME/Chromatik}

[ -d "$LX" ] || { echo "error: $LX not found (is Chromatik installed?)" >&2; exit 1; }

link() {
    mkdir -p "$LX/Images" "$LX/Scripts" "$LX/Fixtures"
    ln -sfn "$REPO/integrations/chromatik/scripts" "$LX/Scripts/matrix-stream"
    ln -sfn "$REPO/images/banana.png" "$LX/Images/banana.png"
    cp "$REPO/integrations/chromatik/fixtures/MatrixPortalS3.lxf" "$LX/Fixtures/MatrixPortalS3.lxf"
    echo "[sync] Scripts/matrix-stream -> integrations/chromatik/scripts/ (scriptName: matrix-stream/<name>.js)"
    echo "[sync] Images/banana.png     -> images/banana.png    (fileName: Images/banana.png)"
    echo "[sync] installed Fixtures/MatrixPortalS3.lxf"
}

pull() {
    cp "$LX/Projects/MatrixPortal.lxp" integrations/chromatik/MatrixPortal.lxp || exit 1
    echo "[sync] pulled MatrixPortal.lxp into integrations/chromatik/ — commit it"
}
pull_s3() {
    cp "$LX/Projects/MatrixPortalS3.lxp" integrations/chromatik/MatrixPortalS3.lxp || exit 1
    echo "[sync] pulled MatrixPortalS3.lxp into integrations/chromatik/ — commit it"
}

push() {
    cp integrations/chromatik/MatrixPortal.lxp "$LX/Projects/MatrixPortal.lxp" || exit 1
    echo "[sync] pushed MatrixPortal.lxp — reopen it in Chromatik to load"
}
push_s3() {
    cp integrations/chromatik/MatrixPortalS3.lxp "$LX/Projects/MatrixPortalS3.lxp" || exit 1
    echo "[sync] pushed MatrixPortalS3.lxp — reopen it in Chromatik to load"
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
    if cmp -s "$LX/Fixtures/MatrixPortalS3.lxf" integrations/chromatik/fixtures/MatrixPortalS3.lxf 2>/dev/null; then
        echo "  same   MatrixPortalS3.lxf"
    else
        echo "  DRIFT  MatrixPortalS3.lxf — run: $0 link"
    fi
    for p in MatrixPortal MatrixPortalS3; do
        if cmp -s "$LX/Projects/$p.lxp" "integrations/chromatik/$p.lxp" 2>/dev/null; then
            echo "  same   $p.lxp"
        else
            echo "  DRIFT  $p.lxp — live file differs from integrations/chromatik/$p.lxp"
        fi
    done
}

case "${1:-status}" in
    link)     link ;;
    pull)     pull ;;
    push)     push ;;
    pull-s3)  pull_s3 ;;
    push-s3)  push_s3 ;;
    status)   status ;;
    *) echo "usage: $0 [link|pull|push|pull-s3|push-s3|status]" >&2; exit 2 ;;
esac
