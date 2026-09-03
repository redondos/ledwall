"""Delete TouchDesigner operators the only safe way: named, verified, undoable.

    snap = snapshot('/project1')          # what I believe is there, right now
    ...                                   # think, read docs, fetch assets, etc.
    delete('/project1', ['noise1', 'out1'], expect=snap)   # refuses if the world moved

Paste into a Text DAT named `td_safe_delete` inside the project (or run it
through the MCP `td_execute_python` tool as a module import) and call it instead
of `for c in comp.children: c.destroy()`.

Why this exists
---------------
On 2026-09-02 an agent (me) deleted the default network in `Example.toe` with a
bare selector::

    for c in op('/project1').children:
        c.destroy()

The intent was the six default operators enumerated eight minutes earlier. By
the time the loop ran there were **seven** children: the user had created a
`matrix_out` baseCOMP in the meantime, live, in the network I was about to
sweep. It was destroyed with the rest, was never on disk, and had no undo entry.
See `docs/operations/incident-2026-09-02-td-blanket-destroy.md`.

Two mechanisms, both measured on build 2025.33230, make that unrecoverable:

* A `destroy()` issued from outside an undo block leaves **no** undo entry
  (`ui.undo.undoStack == []`, `ui.undo.state == False` immediately after).
  Wrapped in `ui.undo.startBlock(...)` / `endBlock()` the same call pushes
  `'Delete Node'` and `ui.undo.undo()` brings the operator back -- verified by
  creating a probe COMP, deleting it in a block, and restoring it.
* An operator created since the last save exists **only in RAM**. TD writes no
  `Backup/` for it and the `.toe` on disk predates it, so "reopen the file" is
  not a recovery path.

So the two protections this module enforces are: name every object, and confirm
the parent still looks the way you think it does. Both are cheap; the tedium of
typing the names out *is* the safety mechanism.

What it refuses
---------------
* an empty `names` list, or any name containing TD pattern characters
  (``* ? [ |``) -- a pattern is not an explicit name
* a name that is not currently a child of `parent` (your snapshot is stale)
* a `parent` under `/ui`, `/sys` or `/local` -- framework networks
* any call where `expect` was supplied and the parent's current children differ
  from it, reporting the appeared/vanished names rather than proceeding

`expect` is the load-bearing argument. Without it this module is only slightly
safer than `destroy()`; with it, a concurrent edit turns a silent deletion into
a refusal you have to read.
"""

PATTERN_CHARS = set('*?[]|^~')
PROTECTED_ROOTS = ('/ui', '/sys', '/local')


def snapshot(parent):
    """Sorted names of `parent`'s children -- capture this before you decide."""
    return sorted(c.name for c in _comp(parent).children)


def delete(parent, names, expect=None, dry_run=False):
    """Destroy exactly `names` inside `parent`, inside one undo block.

    Returns a report dict: ``{'deleted': [...], 'parent': path, 'undoable': bool}``.
    Raises ValueError with the reason on any refusal; nothing is destroyed.
    """
    comp = _comp(parent)
    path = comp.path

    if any(path == r or path.startswith(r + '/') for r in PROTECTED_ROOTS):
        raise ValueError(f'refusing to delete inside framework network {path}')

    names = list(names)
    if not names:
        raise ValueError('refusing a delete with an empty name list')

    bad = [n for n in names if set(n) & PATTERN_CHARS]
    if bad:
        raise ValueError(f'names must be literal, not patterns: {bad}')

    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ValueError(f'duplicate names in the delete list: {dupes}')

    present = snapshot(comp)
    if expect is not None:
        expect = sorted(expect)
        if present != expect:
            appeared = sorted(set(present) - set(expect))
            vanished = sorted(set(expect) - set(present))
            raise ValueError(
                f'{path} no longer matches the snapshot - refusing to delete. '
                f'appeared since snapshot: {appeared or "none"}; '
                f'gone since snapshot: {vanished or "none"}. '
                f'Re-read the network, decide again, then pass a fresh expect=.')

    missing = [n for n in names if n not in present]
    if missing:
        raise ValueError(f'not children of {path}: {missing} (present: {present})')

    if dry_run:
        return {'parent': path, 'deleted': [], 'would_delete': names, 'undoable': True}

    ui.undo.startBlock(f'delete {len(names)} op(s) in {comp.name}')
    try:
        for n in names:
            comp.op(n).destroy()
    finally:
        ui.undo.endBlock()

    left = snapshot(comp)
    still = [n for n in names if n in left]
    if still:
        raise ValueError(f'these survived the delete, investigate: {still}')

    return {'parent': path, 'deleted': names, 'remaining': left,
            'undoable': bool(ui.undo.undoStack)}


def _comp(parent):
    comp = op(parent) if isinstance(parent, str) else parent
    if comp is None:
        raise ValueError(f'no such operator: {parent!r}')
    if not comp.isCOMP:
        raise ValueError(f'{comp.path} is not a COMP')
    return comp
