#!/opt/hermes/.venv/bin/python
"""ASCII-render a 64x32 LED GIF frame so layout is inspectable without vision.

Usage: preview.py <gif> [frame_index]

vision_analyze often fails to receive images in this pod. This prints an exact
per-pixel map using the GIF's own palette, so what you read IS what is in the
file. Legend is derived from the palette (most common color = background '.'),
never hardcoded -- a hand-written color->symbol table silently misclassifies
pixels and will lie to you about missing subjects.
"""
import sys
from collections import Counter
from PIL import Image

SYMBOLS = "#@*+=%$&oxsc~-:,'`"


def main(path, idx=0):
    im = Image.open(path)
    im.seek(idx)
    f = im.convert("RGB")
    W, H = im.size

    counts = Counter(f.getpixel((x, y)) for y in range(H) for x in range(W))

    # Only the single most-common color becomes background '.'. Do NOT bucket a
    # whole third of the palette as background: on a full-bleed design that
    # silently erases real subjects (bubbles, figures) from the map and makes
    # this tool lie about what is in the file.
    bg = counts.most_common(1)[0][0]
    fg = [c for c in counts if c != bg]
    fg.sort(key=lambda c: -sum(c))
    table = {c: SYMBOLS[i % len(SYMBOLS)] for i, c in enumerate(fg)}

    print(f"{path}  frame {idx}/{im.n_frames - 1}  {W}x{H}  {len(counts)} colors")
    print("legend:", ", ".join(f"{table[c]}={c}" for c in fg[:10]))
    print("+" + "-" * W + "+")
    for y in range(H):
        row = "".join(table.get(f.getpixel((x, y)), ".") for x in range(W))
        print("|" + row + f"| {y}")
    print("+" + "-" * W + "+")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 0)
