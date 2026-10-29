# led-visualsgen — bakes ledwall.gen patterns into GIF loops for BOTH LED
# panels (64x32 MatrixPortal M4 + 64x64 MatrixPortal S3) and serves them,
# plus a web UI, over one HTTP port. Deployed to the microk8s cluster as
# `visuals/led-visualsgen` (homelab: argocd/visuals/led-visualsgen/).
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

ENV DATA_DIR=/data \
    PYTHONPATH=/app \
    PORT=8080 \
    HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 65532 = nonroot, matching the repo's buzz-acp securityContext. /data is a
# PVC mount at runtime; create it so a bare `docker run` (no volume) also works.
RUN install -d -o 65532 -g 65532 /data
USER 65532:65532

EXPOSE 8080
ENTRYPOINT ["python", "/app/visualsgen/server.py"]
