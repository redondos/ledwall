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


@pytest.mark.parametrize("rel", ["matrixportal-s3/code.py", "matrixportal-m4/app.py"])
def test_a_board_records_a_crash_and_reports_it_on_the_next_boot(rel):
    """The crash record (issue #30), run for real: the functions are lifted
    out of each board's firmware and executed against a fake nvm, so a wrong
    slice length or a counter that wraps fails here instead of on the wall."""
    import types

    path = ROOT / "boards" / rel
    tree = ast.parse(path.read_text())
    wanted = {"_enum_word", "_header_safe", "_crash_room", "crash_read",
              "crash_record", "boot_report"}
    # The S3's boot_report also reads the safe-mode record (0.32.0).
    wanted |= {"safemode_read"} & {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    consts = {"NVM_CRASH_COUNT", "NVM_CRASH", "NVM_CRASH_LEN",
              "NVM_SM_TOTAL", "NVM_SM", "NVM_SM_LEN"}
    body = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in wanted)
            or (isinstance(n, ast.Assign) and {t.id for t in n.targets
                                               if isinstance(t, ast.Name)} & consts)]
    assert {n.name for n in body if isinstance(n, ast.FunctionDef)} == wanted

    nvm = bytearray(b"\xff" * 256)                     # never-written flash
    env = {
        "nvm": nvm,
        "microcontroller": types.SimpleNamespace(
            cpu=types.SimpleNamespace(reset_reason="microcontroller.ResetReason.SOFTWARE")),
        "supervisor": types.SimpleNamespace(
            runtime=types.SimpleNamespace(run_reason="supervisor.RunReason.STARTUP")),
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), env)

    assert env["boot_report"]() == "reset=SOFTWARE run=STARTUP"   # nothing recorded yet
    try:
        # Not an OSError: CPython maps errnos to subclasses per platform
        # (104 is ConnectionResetError on Linux only), and the type is the point.
        raise RuntimeError("socket gone \n with a newline")
    except RuntimeError as err:
        env["crash_record"](err)
    count, line = env["crash_read"]()
    assert count == 1 and line.startswith("RuntimeError: socket gone") and "@line " in line
    assert "\n" not in line and all(32 <= ord(c) < 127 for c in line)
    assert env["boot_report"]().endswith("crashes=1 last=" + line)

    env["crash_record"](ValueError("x" * 500))            # longer than the slot
    count, line = env["crash_read"]()
    assert count == 2 and line.startswith("ValueError: x") and len(line) <= 157
    nvm[env["NVM_CRASH_COUNT"]] = 0xFE
    env["crash_record"](ValueError("again"))
    assert env["crash_read"]()[0] == 0xFE                  # saturates, never wraps to 0xFF


def test_the_m4_resets_its_esp32_after_failed_connects_and_says_so():
    """Issue #35, run for real against a fake ESP32: the reset fires on the
    6th failed connect and every 15th after, frees the tracked sockets
    first, survives an ESP32 that will not rejoin, and shows up in X-Boot."""
    import types

    path = ROOT / "boards" / "matrixportal-m4" / "app.py"
    tree = ast.parse(path.read_text())
    wanted = {"net_reset_due", "srv_esp_reset", "net_note"}
    consts = {"NET_RESET_AFTER", "NET_RESET_EVERY", "WIFI_TIMEOUT_S"}
    body = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in wanted)
            or (isinstance(n, ast.Assign) and {t.id for t in n.targets
                                               if isinstance(t, ast.Name)} & consts)]
    assert {n.name for n in body if isinstance(n, ast.FunctionDef)} == wanted

    calls = []

    class Esp:
        rejoin = True

        def reset(self):
            calls.append("reset")

        def connect_AP(self, ssid, password, timeout_s):
            calls.append(("join", ssid, timeout_s))
            if not self.rejoin:
                raise ConnectionError("No such ssid")

    cm = types.ModuleType("adafruit_connection_manager")
    cm.connection_manager_close_all = lambda pool: calls.append(("close_all", pool))
    env = {"srv_esp": Esp(), "srv_pool": "pool", "net_resets": 0, "net_last": None,
           "os": types.SimpleNamespace(getenv=lambda k: {"CIRCUITPY_WIFI_SSID": "home"}.get(k))}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), env)

    due = [n for n in range(1, 40) if env["net_reset_due"](n)]
    assert due == [6, 21, 36]
    assert env["net_note"]() == ""                        # X-Boot unchanged until a reset

    import sys
    sys.modules["adafruit_connection_manager"] = cm
    try:
        env["net_last"] = "OSError: No sockets available"
        env["srv_esp_reset"]()
        assert calls == [("close_all", "pool"), "reset", ("join", "home", env["WIFI_TIMEOUT_S"])]
        env["srv_esp"].rejoin = False
        env["srv_esp_reset"]()                              # must not raise
    finally:
        del sys.modules["adafruit_connection_manager"]
    assert env["net_note"]() == " net=esp-reset x2 last=OSError: No sockets available"


def test_the_s3_resets_out_of_safe_mode_a_few_times_and_says_why(tmp_path):
    """Issue #30's safe-mode half, run for real: the safemode.py that code.py
    installs is executed against a fake nvm, from the copy the server actually
    serves (stripped), so the cap on resets, the reasons it refuses, and the
    X-Boot report are checked on the bytes the board gets."""
    import types

    from ledwall.firmware import strip_source

    path = ROOT / "boards" / "matrixportal-s3" / "code.py"
    tree = ast.parse(strip_source(path.read_text()))
    wanted = {"_enum_word", "_header_safe", "_crash_room", "crash_read",
              "safemode_read", "safemode_install", "boot_report"}
    consts = {"NVM_CRASH_COUNT", "NVM_CRASH", "NVM_CRASH_LEN", "NVM_SM_RUN",
              "NVM_SM_TOTAL", "NVM_SM", "NVM_SM_LEN", "SAFEMODE_SRC"}
    body = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in wanted)
            or (isinstance(n, ast.Assign) and {t.id for t in n.targets
                                               if isinstance(t, ast.Name)} & consts)]
    nvm = bytearray(b"\xff" * 256)                      # never-written flash
    env = {"nvm": nvm, "os": __import__("os"), "flash_writable": lambda: True,
           "SAFEMODE_PATH": str(tmp_path / "safemode.py"),
           "microcontroller": types.SimpleNamespace(
               cpu=types.SimpleNamespace(reset_reason="microcontroller.ResetReason.SOFTWARE")),
           "supervisor": types.SimpleNamespace(
               runtime=types.SimpleNamespace(run_reason="supervisor.RunReason.STARTUP"))}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), env)
    src = env["SAFEMODE_SRC"]
    assert (env["NVM_SM_RUN"], env["NVM_SM_TOTAL"], env["NVM_SM"], env["NVM_SM_LEN"]) == (4, 5, 176, 24)

    import builtins

    def safe_mode(reason):
        resets = []
        fakes = {   # what safemode.py imports, standing in for CircuitPython's
            "microcontroller": types.SimpleNamespace(nvm=nvm, reset=lambda: resets.append(1)),
            "supervisor": types.SimpleNamespace(runtime=types.SimpleNamespace(
                safe_mode_reason="supervisor.SafeModeReason." + reason)),
            "time": types.SimpleNamespace(sleep=lambda s: None)}
        exec(compile(src, "safemode.py", "exec"), {
            "__builtins__": {**vars(builtins), "__import__": lambda name, *a: fakes[name]}})
        return bool(resets)

    assert env["boot_report"]() == "reset=SOFTWARE run=STARTUP"
    assert [safe_mode("HARD_FAULT") for _ in range(4)] == [True, True, True, False]
    assert env["boot_report"]().endswith("safemode=4 last=HARD_FAULT")
    nvm[env["NVM_SM_RUN"]] = 0                          # what a healthy run does
    assert safe_mode("BROWNOUT") is True
    assert safe_mode("PROGRAMMATIC") is False           # recorded, never reset out of
    assert env["safemode_read"]() == (6, "PROGRAMMATIC")

    env["safemode_install"]()
    assert (tmp_path / "safemode.py").read_text() == src
    assert not (tmp_path / "safemode.py.tmp").exists()


def test_the_s3_arms_a_reset_watchdog_that_outlasts_its_longest_blocking_call():
    """Issue #31: the S3 arms microcontroller.watchdog in RESET mode, feeds
    it only through wdt_feed, says wdt=off when the build has no watchdog,
    and no single blocking call it makes can outlast the timeout."""
    import builtins
    import types

    path = ROOT / "boards" / "matrixportal-s3" / "code.py"
    tree = ast.parse(path.read_text())
    body = [n for n in tree.body
            if (isinstance(n, ast.FunctionDef) and n.name in {"wdt_arm", "wdt_feed"})
            or (isinstance(n, ast.Assign) and {t.id for t in n.targets if isinstance(t, ast.Name)}
                & {"WDT_S", "WIFI_TIMEOUT_S", "HTTP_TIMEOUT_S", "IDLE_S", "wdt"})]
    code = compile(ast.Module(body=body, type_ignores=[]), str(path), "exec")

    def boot(has_watchdog):
        feeds = []
        dog = types.SimpleNamespace(timeout=None, mode=None, feed=lambda: feeds.append(1))
        mode = types.SimpleNamespace(RESET="RESET", RAISE="RAISE")

        def imp(name, *a):
            if name == "watchdog":
                if not has_watchdog:
                    raise ImportError("no module named 'watchdog'")
                return types.SimpleNamespace(WatchDogMode=mode)
            return builtins.__import__(name, *a)

        env = {"__builtins__": {**vars(builtins), "__import__": imp},
               "microcontroller": types.SimpleNamespace(watchdog=dog)}
        exec(code, env)
        why = env["wdt_arm"]()
        env["wdt_feed"]()
        return env, dog, why, len(feeds)

    env, dog, why, fed = boot(True)
    assert why is None and env["wdt"] is dog
    assert (dog.mode, dog.timeout, fed) == ("RESET", env["WDT_S"], 1)
    # Wifi connect (fed per candidate) and the TLS request timeout are the
    # longest single calls between feeds; keep a 2x margin under the timeout.
    assert max(env["WIFI_TIMEOUT_S"], 8.0, env["HTTP_TIMEOUT_S"], env["IDLE_S"]) * 2 <= env["WDT_S"]

    env, dog, why, fed = boot(False)
    assert why and env["wdt"] is None and fed == 0     # plays on, reports wdt=off
