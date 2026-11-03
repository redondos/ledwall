"""Make a board's code.py small enough to run on the board.

The MatrixPortal M4 has 192 KB of RAM and a gif decoder that wants ~24 KB of
it contiguous (measured on the panel: "allocating 24024 bytes"). CircuitPython
compiles code.py into that same heap at every boot, so the firmware's source
competes directly with the thing it exists to show.

Measured on the real board, 2026-10-25: the 55829-byte build played at
16.7 fps with 70 KB free; the 66493-byte build raised MemoryError in
gifio.OnDiskGif on both a hard boot and a soft reload, every slot, every time.
Ten kilobytes of new prose -- not new code -- was the difference between a
panel and a REPL. The same build with its comments and docstrings removed
(34400 bytes) plays at 16.7 fps.

So the bytes on the wire are not the bytes in the repo. This strips what only
a reader needs:

  * comments, which CircuitPython discards at compile time anyway, but which
    it must still read and tokenize out of flash at every boot;
  * docstrings, which it keeps as live objects in the heap for the whole run.

Everything else is left exactly as written: no renaming, no reformatting, no
dead-code removal, nothing that could change behaviour. Line numbers do move,
so a traceback read over the serial console points at the stripped file --
`ledwall.firmware.strip_source` on the repo copy reproduces it byte for byte
when a line number has to be looked up.

Stripping was never enough on the M4, only the margin. CircuitPython's
compiler interleaves its parse tree with the bytecode it emits, so a source
import leaves the heap a sieve: measured 2026-11-02 under a 192 KB heap
(scripts/m4-heap-probe), the stripped firmware left 138 KB free with no block
larger than 25 KB, one hole for a decoder that needs 24,024 B. The same code
as .mpy left 138 KB free with 130 KB in one piece. So the M4 now runs its
firmware precompiled: boards/matrixportal-m4/app.py is the program, mpy-cross
turns it into m4app.mpy at image build, and `m4_bundle` ships that inside the
one file the board already pulls, code.py (the loader), as comment lines the
lexer skips without allocating. The loader writes them back out to /m4app.mpy.
"""

from __future__ import annotations

import ast
import base64
import io
import tokenize

__all__ = ["strip_source", "m4_bundle"]

# The blob framing the M4 loader (boards/matrixportal-m4/code.py) reads back.
# One base64 line per MPY_LINE bytes, each a comment, between a header that
# names the byte count and an end marker. Keep in step with the loader.
MPY_BEGIN = "#mpy-begin "
MPY_END = "#mpy-end"
MPY_LINE = 57  # bytes per line: 76 base64 characters, the MIME width


def _docstring_lines(text: str) -> set[int]:
    """Every line occupied by a module, class or function docstring."""
    lines: set[int] = set()
    for node in ast.walk(ast.parse(text)):
        body = getattr(node, "body", None)
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)) or not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            if len(body) == 1:
                continue  # the docstring IS the body; removing it is a SyntaxError
            lines.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    return lines


def strip_source(text: str) -> str:
    """Comment- and docstring-free source, still valid Python.

    Raises SyntaxError if `text` does not parse, which is the point: a board
    is never offered a file this function could not read.
    """
    drop = _docstring_lines(text)
    kept = "".join(line for n, line in enumerate(text.splitlines(True), 1)
                   if n not in drop)
    tokens = [tok for tok in tokenize.generate_tokens(io.StringIO(kept).readline)
              if tok.type != tokenize.COMMENT]
    bare = tokenize.untokenize(tokens)
    out: list[str] = []
    blanks = 0
    for line in bare.splitlines():
        line = line.rstrip()
        if line:
            blanks = 0
        else:
            blanks += 1
            if blanks > 1:  # one blank line is structure; three are typography
                continue
        out.append(line)
    stripped = "\n".join(out).strip("\n") + "\n"
    compile(stripped, "<stripped>", "exec")  # never hand a board a syntax error
    return stripped


def m4_bundle(loader: str, mpy: bytes) -> bytes:
    """The M4's code.py as the board pulls it: the stripped loader, then the
    compiled firmware as comment lines the loader extracts to /m4app.mpy.

    `mpy` must be mpy-cross output for the board's CircuitPython (the
    Dockerfile pins the binary); an empty one is refused, because a loader
    with nothing to extract would run whatever stale /m4app.mpy the board
    has, or nothing.
    """
    if not mpy:
        raise ValueError("m4_bundle: empty .mpy")
    out = [strip_source(loader), f"{MPY_BEGIN}{len(mpy)}\n"]
    for i in range(0, len(mpy), MPY_LINE):
        out.append("#" + base64.b64encode(mpy[i:i + MPY_LINE]).decode() + "\n")
    out.append(MPY_END + "\n")
    return "".join(out).encode()


if __name__ == "__main__":  # the cable path: same bytes the server would send
    import sys

    if len(sys.argv) == 2:
        sys.stdout.write(strip_source(open(sys.argv[1]).read()))
    elif len(sys.argv) == 3:
        sys.stdout.buffer.write(m4_bundle(open(sys.argv[1]).read(),
                                          open(sys.argv[2], "rb").read()))
    else:
        sys.exit("usage: python3 -m ledwall.firmware boards/<board>/code.py "
                 "[boards/matrixportal-m4/m4app.mpy] > /Volumes/CIRCUITPY/code.py")
