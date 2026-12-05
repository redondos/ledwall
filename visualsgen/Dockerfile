# led-visualsgen — bakes ledwall.gen patterns into GIF loops for BOTH LED
# panels (64x32 MatrixPortal M4 + 64x64 MatrixPortal S3) and serves them,
# plus a web UI, over one HTTP port. Deployed to the microk8s cluster as
# `visuals/led-visualsgen` (the gitops repo: argocd/visuals/led-visualsgen/).
#
# Released images are built by CI, not by hand: pushing tag vX.Y.Z runs
# .github/workflows/release.yml on the cluster's ledwall-build runners and
# publishes registry.example.home/led-visualsgen:X.Y.Z. See
# docs/visualsgen-deploy.md "Release".
#
# A local build, to try the image before tagging, runs from the repo root,
# NOT from visualsgen/ (the image needs the ledwall/ package, which server.py
# imports rather than duplicating):
#
#   podman build --platform linux/amd64 -f visualsgen/Dockerfile -t led-visualsgen:dev .
#
# The cluster node is linux/amd64; on an Apple Silicon Mac --platform makes
# that a qemu cross-build. The base is fully qualified because buildah on the
# runners has no short-name search registries.
FROM docker.io/library/python:3.12-slim

# numpy/pillow ship manylinux wheels, so this is a wheel-only install: no
# compiler, no build-essential, no cache. Versions are the ones the local
# smoke test resolved and validated. pyserial is not used by the server but is
# imported at module scope by ledwall.sink.usb (the USB streaming path) — it is
# pure Python and ~200KB, cheaper and less fragile than stubbing the import.
RUN pip install --no-cache-dir \
      numpy==2.5.2 \
      pillow==12.3.0 \
      pyserial==3.5

# The caption renderer (ledwall.gen.patterns) looks for a bold TrueType face
# and silently falls back to PIL's ~6px bitmap default if none is found; these
# DejaVu paths are in its candidate list. ~1MB, and `led text` is unreadable
# without it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

# The ledwall package is copied, not pip-installed: no build backend to fetch,
# and PYTHONPATH=/app is the whole install. server.py reads the web UI from
# ui.html beside itself (missing file = it refuses to start, so a botched COPY
# cannot become a 500 on the first browser hit).
COPY ledwall /app/ledwall
COPY fx /app/fx
COPY catalog /app/catalog
COPY live /app/live
COPY visualsgen/server.py /app/visualsgen/server.py
COPY visualsgen/ui.html /app/visualsgen/ui.html
# The image is the firmware's delivery channel: GET /firmware/<panel>/code.py.
COPY boards /app/boards

# The M4 runs its firmware precompiled (boards/matrixportal-m4/code.py is a
# loader; app.py is the program): CircuitPython's compiler leaves a source
# import's heap in pieces too small for the gif decoder (ledwall/firmware.py).
# mpy-cross must match the board's CircuitPython — 10.2.1, the .uf2 in
# firmware/ — and is Adafruit's static build, pinned by digest. The stripped
# source is what gets compiled, the same bytes the cable path uses.
# scripts/mpy-cross.sh is the same download for a Mac.
ARG MPY_CROSS_URL=https://adafruit-circuit-python.s3.amazonaws.com/bin/mpy-cross/linux-amd64/mpy-cross-linux-amd64-10.2.1.static
ARG MPY_CROSS_SHA256=c85a9bdb3db06d8e77b600d1d025686b753448be89bb14082ee6e3a01e3c13fe
RUN python -c 'import hashlib, os, urllib.request; \
url, want = os.environ["MPY_CROSS_URL"], os.environ["MPY_CROSS_SHA256"]; \
data = urllib.request.urlopen(url, timeout=120).read(); \
got = hashlib.sha256(data).hexdigest(); \
assert got == want, "mpy-cross digest %s != pinned %s" % (got, want); \
open("/usr/local/bin/mpy-cross", "wb").write(data)' \
 && chmod +x /usr/local/bin/mpy-cross \
 && PYTHONPATH=/app python -m ledwall.firmware /app/boards/matrixportal-m4/app.py > /tmp/app.py \
 && /usr/local/bin/mpy-cross -o /app/boards/matrixportal-m4/m4app.mpy /tmp/app.py \
 && rm /tmp/app.py /usr/local/bin/mpy-cross \
 && ls -l /app/boards/matrixportal-m4/m4app.mpy

ENV DATA_DIR=/data \
    PYTHONPATH=/app \
    PORT=8080 \
    HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 65532 = nonroot, the usual nonroot securityContext uid. /data is a
# PVC mount at runtime; create it so a bare `docker run` (no volume) also works.
RUN install -d -o 65532 -g 65532 /data
USER 65532:65532

EXPOSE 8080
ENTRYPOINT ["python", "/app/visualsgen/server.py"]
