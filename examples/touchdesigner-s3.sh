#!/bin/sh
# TouchDesigner -> S3 panel, 64x64 native, OPC on the default port 7890.
#
#   ./examples/touchdesigner-s3.sh                  # the S3 by its mDNS name
#   S3_HOST=192.0.2.42 ./examples/touchdesigner-s3.sh
#
# TD side (already wired in integrations/touchdesigner/Example.toe): /project1/opc_out is a
# Text DAT synced to ../integrations/td/opc_out.py with SOURCE='banana64/matrix_out', and
# /project1/panel_send is an Execute DAT whose onFrameEnd calls send(frame).
# Nothing here starts TD - open the project and the frames follow.
#
# Three things that decide whether this works:
#   - No --test/--video/--gif flag, or the bridge never opens the OPC socket.
#   - the bridge's OPC reader is listen(1): ONE sender owns the panel. Stop
#     Chromatik's output first (its own launcher, examples/chromatik.sh, uses
#     --opc-port 7891 to stay off this one, but the panel is still one panel).
#   - The TOP must be panel-native: 64x64 = 4096 px. The bridge silently drops
#     any other pixel count, which looks exactly like a dead link.
#
# Healthy log line, once TD is cooking:
#   [bridge] in  30.0 fps | out  30.0 fps | dropped 0 | duty 0.15
# Read it as: in = what TD delivers, out = what the panel takes, duty = mean
# subpixel level, i.e. panel current (this loop measures 0.15; real video runs
# 0.58-0.85 and wants --max-duty).
#
# Two failure shapes, distinguished by which counter sags:
#   in < 30            -> host side: TD is not cooking that fast.
#   out < in, dropping -> device or link. If out sticks near 4 fps and does not
#     recover, the S3 is stuck resyncing mid-frame; only a fresh TCP connection
#     clears it, so Ctrl-C and rerun this script. The bridge reconnects on a
#     broken pipe but NOT on sustained under-delivery, so nothing will say so.
#
# Is the panel even up?  nc -z "${S3_HOST:-matrixportal-s3.local}" 5001

cd "$(dirname "$0")/.." || exit 1
exec ./run-bridge.sh --panel 64x64 --tcp "${S3_HOST:-matrixportal-s3.local}"
