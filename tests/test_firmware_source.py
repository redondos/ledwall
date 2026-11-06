"""Static checks on the board firmware, which has no other safety net.

`boards/*/code.py` runs on CircuitPython: it is never imported by this test
suite, never type-checked, and its only real exercise is a panel in another
room. A whole class of mistake survives that gap — a name declared `global` in
one function and never given a module-level value reads fine until the branch
that touches it runs, and on a board the symptom arrives as a retry loop with
no console attached.

Found the hard way on 2026-10-25: `fw_error` was introduced with
`global fw_error` inside `fw_fail()` and no initialiser. `stream_connect()`
reads it on every connect, so the M4 associated with WiFi, raised NameError
building its request headers, counted it as a network failure and retried on
the 10-20-40-60 s ladder for two hours while the panel played happily from
flash. The server saw nothing at all. One `assert` here would have cost
nothing.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# app.py is the M4's real firmware since its code.py became a loader (see
# boards/matrixportal-m4/code.py); the loader alone is not the program.
FIRMWARES = sorted((ROOT / "boards").glob("*/code.py")) + \
    sorted((ROOT / "boards").glob("*/app.py")) + \
    sorted((ROOT / "boards").glob("*/boot.py"))


def _module_bindings(tree: ast.Module) -> set[str]:
    """Every name the module body binds: assignment, import, def, class, for."""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(a.asname or a.name.split(".")[0] for a in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For,
                               ast.While, ast.If, ast.Try, ast.With)):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    names.add(sub.id)
    return names


def _initialiser_globals(tree: ast.Module) -> set[str]:
    """Globals bound by a function the module body calls at import.

    `boards/matrixportal-s3/code.py` ends its constant block with
    `srv_set_server(SERVER_BASE)`, which assigns SRV_HOST, SRV_PORT and friends
    through `global`. That is initialisation, not the bug below: the names
    exist before anything can read them. One hop is deliberate — a name that
    only appears after two nested calls is not obviously initialised to a
    reader either.
    """
    assigns: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assigns[node.name] = {
                sub.id for sub in ast.walk(node)
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store)}
    bound: set[str] = set()
    for node in tree.body:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                bound |= assigns.get(sub.func.id, set())
    return bound


@pytest.mark.parametrize("path", FIRMWARES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_global_a_function_writes_exists_at_import(path: Path):
    """A `global x` with no module-level `x = ...` is a NameError waiting for
    the first reader, and on a board the first reader is usually a network
    path nobody is watching."""
    tree = ast.parse(path.read_text())
    bound = _module_bindings(tree) | _initialiser_globals(tree)
    declared: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Global):
                    for name in sub.names:
                        declared.setdefault(name, node.name)
    missing = {n: fn for n, fn in declared.items() if n not in bound}
    assert not missing, (
        f"{path.relative_to(ROOT)}: declared global but never initialised at "
        f"module level: " + ", ".join(f"{n} (in {fn}())" for n, fn in sorted(missing.items()))
    )
