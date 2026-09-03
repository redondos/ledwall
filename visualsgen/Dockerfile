# led-visualsgen — bakes bridge.py patterns into GIF loops for BOTH LED
# panels (64x32 MatrixPortal M4 + 64x64 MatrixPortal S3) and serves them,
# plus a web UI, over one HTTP port. Deployed to the microk8s cluster as
# `visuals/led-visualsgen` (homelab: argocd/visuals/led-visualsgen/).
#
# Build from the matrix-stream/ directory, NOT from server/ — the image needs
# bridge/bridge.py, which server.py imports rather than duplicating:
#
#   cd matrix-stream
#   docker build --platform linux/amd64 -f server/Dockerfile \
#     -t registry.example.home/led-visualsgen:0.3.0 .
#
# The cluster node is linux/amd64 — keep --platform linux/amd64 even on an
# Apple Silicon Mac (qemu cross-build; an arm64 image dies in-cluster with
# `exec format error`). See matrix-stream/README.md "Server (led-visualsgen)"
# for the push flow and homelab docs/infrastructure/docker-registry.md for
# the registry itself.
FROM python:3.12-slim

# numpy/pillow ship manylinux aarch64 wheels, so this is a wheel-only install:
# no compiler, no build-essential, no cache. Versions are the ones the local
# smoke test resolved and validated. pyserial is not used by the server but is
# imported at module scope by bridge.py (the USB streaming path) — it is pure
# Python and ~200KB, which is cheaper and far less fragile than stubbing the
# import or forking bridge.py.
RUN pip install --no-cache-dir \
      numpy==2.5.2 \
      pillow==12.3.0 \
      pyserial==3.5

# bridge.py's caption renderer looks for a bold TrueType face and silently
# falls back to PIL's ~6px bitmap default if none is found; server.py appends
# these DejaVu paths to its candidate list. ~1MB, and `led text` is unreadable
# without it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

# Mirror the repo layout exactly: server.py resolves bridge.py as ../bridge,
# and reads the web UI from ui.html beside itself (missing file = it refuses
# to start, so a botched COPY cannot become a 500 on the first browser hit).
COPY bridge/bridge.py /app/bridge/bridge.py
COPY server/server.py /app/server/server.py
COPY server/ui.html /app/server/ui.html

ENV DATA_DIR=/data \
    PORT=8080 \
    HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 65532 = nonroot, matching the repo's buzz-acp securityContext. /data is a
# PVC mount at runtime; create it so a bare `docker run` (no volume) also works.
RUN install -d -o 65532 -g 65532 /data
USER 65532:65532

EXPOSE 8080
ENTRYPOINT ["python", "/app/server/server.py"]
