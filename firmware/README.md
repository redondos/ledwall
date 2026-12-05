# firmware/

CircuitPython and bootloader images for the two boards. The `.uf2` files are
not tracked (`.gitignore`); download the exact versions below into this
directory. `boards/matrixportal-s3/deploy.sh` and the docs refer to them by
these file names.

| File | Board | Source |
|------|-------|--------|
| `adafruit-circuitpython-adafruit_matrixportal_s3-en_US-10.3.0.uf2` | MatrixPortal S3 | <https://circuitpython.org/board/adafruit_matrixportal_s3/> |
| `adafruit-circuitpython-matrixportal_m4-en_US-10.2.1.uf2` | MatrixPortal M4 (current) | <https://circuitpython.org/board/matrixportal_m4/> |
| `adafruit-circuitpython-matrixportal_m4-en_US-9.2.8.uf2` | MatrixPortal M4 (rollback) | same page, "Browse S3" for older releases |
| `update-bootloader-matrixportal_m4-v4.0.0.uf2` | MatrixPortal M4 UF2 bootloader | <https://github.com/adafruit/uf2-samdx1/releases/tag/v4.0.0> |

Older builds of any version are listed at
<https://adafruit-circuit-python.s3.amazonaws.com/index.html?prefix=bin/>.
The image's `mpy-cross` (`visualsgen/Dockerfile`) must match the M4's
CircuitPython version.
