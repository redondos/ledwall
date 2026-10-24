#!/bin/sh
# Mirror the LED pattern catalog from the cluster into catalog/.
#
#   scripts/sync-catalog.sh          # pull, then show what changed (git status)
#   scripts/sync-catalog.sh --diff   # pull into a temp dir and diff only; write nothing
#
# The catalog (registry.json, gifs/, gifs-s3/, src/, ledp, verify.py, ...) is
# authored by the hermes agent on the `hermes-agent-data` PVC, mounted at
# /catalog in the led-picker pod. Until visualsgen serves it from this repo
# (TODO "Consolidation" step 6) the PVC is the write side and this repo is the
# mirror, so the tree is copied VERBATIM: same layout, same README (written for
# the agent, hence the /opt/data/led-patterns paths), same `gifs/` dir names
# that registry.json's legacy `gif` key and the tools' ROOT-relative paths rely
# on. Files that exist only here (the bridge-baked playlist loops
# catalog/gifs/0-particles.gif ... 4-lastcall-fire.gif and their 64x64
# counterparts) are left alone: no --delete.
set -eu
cd "$(dirname "$0")/.."  # repo root

NS=${CATALOG_NS:-hermes}
POD=${CATALOG_POD:-deploy/led-picker}
SRC=${CATALOG_PATH:-/catalog}

tmp=$(mktemp -d) || exit 1
trap 'rm -rf "$tmp"' EXIT
kubectl -n "$NS" exec "$POD" -- tar cf - --exclude='__pycache__' -C "$SRC" . | tar xf - -C "$tmp"
n=$(find "$tmp" -type f | wc -l | tr -d ' ')
[ "$n" -gt 0 ] || { echo "error: nothing copied from $NS/$POD:$SRC" >&2; exit 1; }

if [ "${1:-}" = "--diff" ]; then
    diff -rq "$tmp" catalog | grep -v '^Only in catalog' || echo "[catalog] in sync ($n files)"
    exit 0
fi
rsync -a "$tmp"/ catalog/
echo "[catalog] pulled $n files from $NS/$POD:$SRC"
git status --short catalog | sed 's/^/  /'
