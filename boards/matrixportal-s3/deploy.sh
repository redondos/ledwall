#!/bin/sh
# Flash, deploy, push or restart the MatrixPortal S3 without touching the M4 volume.
#
#   boards/matrixportal-s3/deploy.sh firmware            # UF2 -> MATRXS3BOOT
#   boards/matrixportal-s3/deploy.sh deploy              # code/boot/lib -> mounted CIRCUITPY (USB)
#   boards/matrixportal-s3/deploy.sh push [FILE...]      # code.py + fx/*.py -> the board over WiFi
#   boards/matrixportal-s3/deploy.sh restart             # reboot the board over WiFi (no RESET press)
#
# restart exists because this board has no console CDC port to hold a REPL
# (see docs/matrixportal-s3.md: the S3 USB endpoint budget), so microcontroller.reset() is not
# reachable over USB and every code.py change would otherwise need a physical
# RESET press. It drives the web workflow's WebSocket REPL at /cp/serial/.
# push is the wall-powered counterpart of deploy: CircuitPython refuses to
# write its own filesystem while a USB host owns it (409, verified 2026-09-02
# and again 2026-10-23), so with the cable in use 'deploy'; with the board on
# wall power the web workflow's PUT /fs/<path> is the only way in, and it is
# followed by a byte-for-byte readback. code.py auto-reloads on the write.
# The board also updates itself from the server image (fw_check), so a pushed
# code.py is a bootstrap or a recovery, not a release: push drops /code.etag
# first, the board then reports no X-Firmware, and its first check (~30 s
# after it reconnects) installs the image's build over the pushed one.
# Needs S3_HOST plus the settings.toml web API password:
#   export S3_HOST=198.51.100.195 S3_WEB_PASSWORD=...
set -eu

cd "$(dirname "$0")/../.."
ROOT=$(pwd)  # repo root: boards/matrixportal-s3/, fx/, firmware/ hang off it
MODE=${1:-deploy}

case "$MODE" in
  firmware)
    BOOT=${MATRIXS3BOOT:-/Volumes/MATRXS3BOOT}
    UF2="$ROOT/firmware/adafruit-circuitpython-adafruit_matrixportal_s3-en_US-10.3.0.uf2"
    [ -f "$UF2" ] || { echo "error: $UF2 is missing; download it (firmware/README.md)" >&2; exit 1; }
    [ -d "$BOOT" ] || {
      echo "error: $BOOT is not mounted; double-press RESET while the status LED is purple" >&2
      exit 1
    }
    [ -f "$BOOT/INFO_UF2.TXT" ] || {
      echo "error: $BOOT does not look like a UF2 boot volume" >&2
      exit 1
    }
    # cat writes only the UF2 payload. macOS cp tries to chmod after TinyUF2
    # has already rebooted/unmounted, reporting a false fcopyfile failure.
    cat "$UF2" >"$BOOT/$(basename "$UF2")"
    sync
    echo "[s3] CircuitPython 10.3.0 copied; wait for /Volumes/CIRCUITPY, then run: $0 deploy"
    ;;

  deploy)
    DEST=${CIRCUITPY:-/Volumes/CIRCUITPY}
    [ -d "$DEST" ] || {
      echo "error: $DEST is not mounted" >&2
      exit 1
    }
    [ -f "$DEST/boot_out.txt" ] || {
      echo "error: $DEST has no boot_out.txt; refusing to overwrite an unverified volume" >&2
      exit 1
    }
    BOOT_OUT=$(cat "$DEST/boot_out.txt")
    case "$BOOT_OUT" in
      *"Board ID:adafruit_matrixportal_s3"*) ;;
      *)
        echo "error: $DEST is not a MatrixPortal S3; refusing to overwrite it" >&2
        exit 1
        ;;
    esac

    # The CircuitPython library bundle is not in this repo (188 MB):
    # scripts/fetch-bundle.sh downloads the release pinned in lib.txt into
    # bundles/ (gitignored) on first use and verifies the libraries listed
    # there exist. CP_BUNDLE_LIB overrides it with any lib/ directory.
    BUNDLE=${CP_BUNDLE_LIB:-$(scripts/fetch-bundle.sh boards/matrixportal-s3/lib.txt --check)}
    [ -d "$BUNDLE" ] || {
      echo "error: no bundle lib at $BUNDLE" >&2
      exit 1
    }
    mkdir -p "$DEST/lib" "$DEST/fx"
    cp "$ROOT/boards/matrixportal-s3/boot.py" "$DEST/boot.py"
    cp "$ROOT/boards/matrixportal-s3/code.py" "$DEST/code.py"
    cp "$ROOT"/fx/*.py "$DEST/fx/"
    for LIB in $(grep -v '^bundle\|^#\|^[[:space:]]*$' "$ROOT/boards/matrixportal-s3/lib.txt"); do
      if [ -d "$BUNDLE/$LIB" ]; then cp -R "$BUNDLE/$LIB" "$DEST/lib/"; else cp "$BUNDLE/$LIB.mpy" "$DEST/lib/"; fi
    done
    rm -f "$DEST"/._* "$DEST"/fx/._*
    sync
    echo "[s3] code, boot configuration, fx effects and native-Wi-Fi libraries deployed"
    echo "[s3] copy boards/matrixportal-s3/settings.toml.example to $DEST/settings.toml and fill credentials"
    echo "[s3] on wall power, fill /gifs from the web UI's Slots tab (POST /p/s3/gifs)"
    echo "[s3] eject $DEST, then press RESET once (or: $0 restart) so boot.py applies"
    ;;

  push)
    : "${S3_HOST:?set S3_HOST}" "${S3_WEB_PASSWORD:?set S3_WEB_PASSWORD}"
    shift
    if [ $# -eq 0 ]; then
      set -- boards/matrixportal-s3/code.py fx/*.py
    fi
    WRITABLE=$(curl -s -m 8 "http://$S3_HOST/cp/diskinfo.json" | tr -d ' ' | sed -n 's/.*"writable":\([a-z]*\).*/\1/p')
    [ "$WRITABLE" = "true" ] || {
      echo "error: $S3_HOST reports writable=${WRITABLE:-unreachable}; a USB host owns the flash (use: $0 deploy)" >&2
      exit 1
    }
    for SRC in "$@"; do
      if [ "$SRC" = boards/matrixportal-s3/code.py ]; then
        # Before the write: code.py reloads the moment it lands and reads
        # /code.etag at start-up. 404 = never self-updated, also fine.
        CODE=$(curl -s -o /dev/null -w '%{http_code}' -u ":$S3_WEB_PASSWORD" \
               -X DELETE "http://$S3_HOST/fs/code.etag")
        case "$CODE" in
          200|204|404) ;;
          *) echo "error: DELETE /fs/code.etag -> HTTP $CODE" >&2; exit 1 ;;
        esac
      fi
    done
    for SRC in "$@"; do
      [ -f "$SRC" ] || { echo "error: $SRC is not a file" >&2; exit 1; }
      case "$SRC" in
        boards/matrixportal-s3/*) REL=${SRC#boards/matrixportal-s3/} ;;
        fx/*) REL=$SRC ;;
        *) echo "error: $SRC is not under boards/matrixportal-s3/ or fx/" >&2; exit 1 ;;
      esac
      CODE=$(curl -s -o /dev/null -w '%{http_code}' -u ":$S3_WEB_PASSWORD" \
             -X PUT --data-binary "@$SRC" "http://$S3_HOST/fs/$REL")
      case "$CODE" in
        201|204) ;;
        *) echo "error: PUT /fs/$REL -> HTTP $CODE" >&2; exit 1 ;;
      esac
      curl -s -f -u ":$S3_WEB_PASSWORD" "http://$S3_HOST/fs/$REL" -o "$ROOT/.push-readback" || {
        echo "error: readback of /fs/$REL failed" >&2; exit 1
      }
      cmp -s "$ROOT/.push-readback" "$SRC" || {
        echo "error: /fs/$REL differs from $SRC after push" >&2; rm -f "$ROOT/.push-readback"; exit 1
      }
      echo "[s3] /fs/$REL <- $SRC (HTTP $CODE, readback identical)"
    done
    rm -f "$ROOT/.push-readback"
    echo "[s3] code.py auto-reloads on write; switch effects with: echo 'fx NAME' | nc $S3_HOST 5002"
    ;;

  restart)
    # Delegated, not reimplemented. This used to drive the REPL inline and
    # got both hard parts wrong (2026-09-02): it sent Ctrl-C then the reset
    # command 0.4 s later, but CircuitPython's "Press any key to enter the
    # REPL" EATS the first keystroke, so `import microcontroller...` arrived
    # as `mport microcontroller...` and raised NameError. It then printed
    # success unconditionally, so a board left sitting at a stopped REPL -
    # web workflow alive, code.py not running, frame port unbound - looked
    # like a healthy restart. s3-console.py absorbs that keystroke and
    # verifies the board actually drops and comes back.
    exec "$ROOT/boards/matrixportal-s3/s3-console.py" reset
    ;;

  *)
    echo "usage: $0 [firmware|deploy|push [FILE...]|restart]" >&2
    exit 2
    ;;
esac
