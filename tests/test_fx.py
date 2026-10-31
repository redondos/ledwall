"""Every fx/*.py must satisfy the contract boards/matrixportal-s3/code.py drives
it with, and the rules the fx/ docstrings state (dark by construction, moving,
palette-indexed). Runs under the ulab->numpy shim; board-only properties
(allocation, fps) are out of scope here."""
import numpy as np
import pytest

from ledwall import fxsim

# Pinned to the repo's own effects: an effect a developer pushed into the
# server's writable directory must not change what the contract tests cover.
FX = fxsim.fx_names([fxsim.FX_DIR])


@pytest.fixture(scope="module", params=FX)
def sim(request):
    s = fxsim.Sim(request.param, seed=1)
    for _ in range(30):  # warm-up: ripples/gray_scott need drops/seeds to land
        s.frame()
    return s


def test_every_effect_is_discovered():
    assert {"aurora", "gray_scott", "ripples"} <= set(FX)


def test_module_contract(sim):
    mod = sim.mod
    assert isinstance(mod.SIZE, int) and fxsim.PANEL % mod.SIZE == 0
    assert isinstance(mod.FPS, int) and mod.FPS >= 0
    assert callable(mod.palette) and callable(mod.start)
    fxsim.warmup_of(mod)  # absent, or seconds a slot bake can run (raises otherwise)


def test_frame_is_palette_indices_of_panel_size(sim):
    idx = np.asarray(sim.frame())
    assert idx.shape == (sim.size, sim.size)
    assert idx.dtype == np.uint8  # bitmaptools.arrayblit on a 256-colour Bitmap
    assert idx.min() >= 0 and idx.max() <= 255


def test_dark_by_construction_but_not_black(sim):
    s = sim.stats(frames=90)
    # Mean luminance window: above the "is it on?" floor the aurora v1 bug sat
    # under (0.4/255), below a third of full white — these LEDs are bright.
    assert 1.0 <= s["mean_lum"] <= 85.0, s
    assert s["peak"] >= 64, s  # something in the palette actually lights up


def test_animates(sim):
    s = sim.stats(frames=60)
    assert s["moving"] >= 0.9, s


def test_gray_scott_evolves_without_settling_or_restarting():
    """#1446: the reaction settled into a still frame by ~frame 500, and a
    reseed watchdog only turned that into a visible restart every ~25 s.
    Measure the rendered frames well past that point: every window must keep
    moving, and no frame may jump the way a wipe back to seed squares does."""
    s = fxsim.Sim("gray_scott", seed=1)
    prev = s.rgb().astype(np.int16)
    deltas = []
    for _ in range(2999):
        px = s.rgb().astype(np.int16)
        deltas.append(float(np.abs(px - prev).mean()))
        prev = px
    for start in range(400, 2800, 200):
        motion = np.mean(deltas[start:start + 200])
        assert motion > 0.05, (start, motion)
    assert max(deltas[400:]) < 5.0, max(deltas[400:])


def test_gray_scott_stays_finite_at_every_knob_extreme():
    """The explicit scheme blows up to inf/NaN above DU ~ 0.19 within a dozen
    frames, and on the board a NaN raises in the uint8 conversion and drops
    the effect from the carousel. Every corner of the slider ranges has to
    survive, with STEPS at its maximum for the fastest blow-up."""
    import itertools
    knobs = fxsim.knob_schema(fxsim.load("gray_scott"))
    corners = itertools.product(*[(knobs[k]["min"], knobs[k]["max"])
                                  for k in ("F", "K", "DU", "DV")])
    for f, k, du, dv in corners:
        s = fxsim.Sim("gray_scott", seed=1,
                      knobs={"F": f, "K": k, "DU": du, "DV": dv, "STEPS": knobs["STEPS"]["max"]})
        for _ in range(150):
            s.frame()
        assert np.isfinite(s.state.U).all() and np.isfinite(s.state.V).all(), (f, k, du, dv)


def test_palette_has_true_black(sim):
    # Dead water (ripples CALM=128), dead reaction, empty sky all render
    # fully off, not dim: at least one palette entry must be exactly black.
    assert (sim.pal.rgb.sum(axis=1) == 0).any()


def test_virtual_clock_drives_time_based_effects():
    a = fxsim.Sim("aurora", seed=1)
    first = np.asarray(a.frame()).copy()
    for _ in range(20):
        a.frame()
    assert not np.array_equal(first, np.asarray(a.frame()))
    assert a.clock.t == pytest.approx(1000.0 + 22 * a.clock.dt)


def test_warm_up_runs_board_seconds_at_the_effects_own_pace():
    """A slot bake reads frames at its own fps (2 here); a step-per-frame
    effect still needs the steps it would take on the board in that time, so
    the warm-up runs at the effect's FPS and hands the caller's clock back."""
    s = fxsim.Sim("gray_scott", seed=1, default_fps=2.0)
    s.mod.FPS = 20  # a paced effect; every shipped one runs flat out (FPS = 0)
    s.clock.dt = 0.5
    assert s.warm_up(20.0) == 400 and s.frames == 400
    assert s.clock.t == pytest.approx(1000.0 + 20.0)
    assert s.clock.dt == 0.5
    assert fxsim.Sim("ripples", seed=1).warm_up(1.0) == round(fxsim.FLAT_OUT_FPS)  # FPS = 0


def test_seeded_runs_are_reproducible():
    def run(name):
        s = fxsim.Sim(name, seed=7)
        return [np.asarray(s.frame()).copy() for _ in range(40)]
    for name in FX:
        x, y = run(name), run(name)
        assert all(np.array_equal(p, q) for p, q in zip(x, y)), name


def test_the_shim_refuses_what_ulab_does_not_have():
    """The simulator exists to catch things before the panel does, so it must
    not be more generous than ulab: `np.abs` is numpy's, not the board's, and
    an effect using it imports fine here and raises on the board — where a
    failed effect is quietly dropped from the carousel."""
    fxsim.install()
    from ulab import numpy as unp
    assert callable(unp.sin) and unp.float is np.float32
    for missing in ("abs", "hypot", "outer", "random", "newaxis", "pi"):
        with pytest.raises(AttributeError, match="ulab.numpy has no"):
            getattr(unp, missing)


# ---- knobs (fx/README.md "Knobs") -------------------------------------------

def _valid_frames(s, n=8):
    for _ in range(n):
        idx = np.asarray(s.frame())
        assert idx.shape == (s.size, s.size) and idx.dtype == np.uint8


def test_knobs_schema_is_well_formed(sim):
    # knob_schema raises on a bad row; this pins the declared shape too.
    schema = fxsim.knob_schema(sim.mod)
    assert set(schema) == set(getattr(sim.mod, "KNOBS", {}))
    for key, k in schema.items():
        assert k["type"] in ("int", "float") and k["scope"] in fxsim.SCOPES
        assert k["min"] <= k["default"] <= k["max"] and k["step"] > 0
        assert k["help"], key
        if k["type"] == "int":
            assert all(float(k[f]).is_integer() for f in ("min", "max", "step")), key


@pytest.mark.parametrize("name", FX)
def test_every_knob_renders_at_both_ends(name):
    """The whole slider range must keep producing frames: a palette that
    divides by zero at min, or a gain that pushes indices past 255 (the
    uint8 conversion range-checks on the board), fails here, not on the
    panel."""
    schema = fxsim.knob_schema(fxsim.load(name))
    for key, k in schema.items():
        for end in ("min", "max"):
            s = fxsim.Sim(name, seed=1, knobs={key: k[end]})
            _valid_frames(s, 12)
            assert getattr(s.mod, key) == k[end]


@pytest.mark.parametrize("name", FX)
def test_set_applies_live_per_scope(name):
    s = fxsim.Sim(name, seed=1)
    for _ in range(30):
        s.frame()
    for key, k in s.knobs.items():
        before_pal = s.pal.rgb.copy()
        before_state = s.state
        s.set(key, k["max"] if k["default"] != k["max"] else k["min"])
        _valid_frames(s, 4)
        if k["scope"] == "palette":
            assert not np.array_equal(before_pal, s.pal.rgb), key
            assert s.state is before_state
        elif k["scope"] == "start":
            assert s.state is not before_state
        else:
            assert s.state is before_state
            assert np.array_equal(before_pal, s.pal.rgb)
        s.set(key, k["default"])


@pytest.mark.parametrize("name", FX)
def test_frame_scope_knobs_are_read_each_frame(name):
    """A knob declared `frame` but copied into self in __init__ would
    silently ignore `set`: with everything else equal, moving it must
    change what the next frames look like."""
    schema = fxsim.knob_schema(fxsim.load(name))
    for key, k in schema.items():
        if k["scope"] != "frame":
            continue
        far = k["max"] if abs(k["max"] - k["default"]) >= abs(k["default"] - k["min"]) \
            else k["min"]
        a, b = fxsim.Sim(name, seed=3), fxsim.Sim(name, seed=3)
        for _ in range(20):
            a.frame(); b.frame()
        b.set(key, far)
        diff = any(not np.array_equal(np.asarray(a.frame()), np.asarray(b.frame()))
                   for _ in range(60))
        assert diff, f"{name}.{key} is declared frame-scope but set() changed nothing"


def test_knob_coerce_clamps_snaps_and_types():
    spec = {"type": "int", "min": 40, "max": 255, "step": 5}
    assert fxsim.knob_coerce(spec, "203") == 205
    assert fxsim.knob_coerce(spec, 9999) == 255
    assert fxsim.knob_coerce(spec, -1) == 40
    f = {"type": "float", "min": 0.95, "max": 0.998, "step": 0.001}
    assert fxsim.knob_coerce(f, "0.9876") == pytest.approx(0.988)
    assert fxsim.knob_coerce(f, 2) == 0.998
    with pytest.raises(ValueError):
        fxsim.knob_coerce(f, "nan")
    with pytest.raises(ValueError):
        fxsim.knob_coerce(f, "abc")


KINDS_FX = '''"""Kinds: one of each knob row."""
from ulab import numpy as np
SIZE = 16
FPS = 10
LEVEL = 3
WORDS = "kiss:2"
MOOD = "calm"
KNOBS = {%s}

def palette(pal):
    for i in range(256):
        pal[i] = i

class State:
    def __init__(self, size):
        self.idx = np.zeros((size, size), dtype=np.uint8)
        self.events = []
%s
    def frame(self):
        return self.idx

def start(size):
    return State(size)
'''
GOOD_ROWS = ('"LEVEL": (1, 9, 1, "start", "rebuilds"), "WORDS": (12, "str", "text"), '
             '"MOOD": (("calm", "wild"), "enum", "a choice"), '
             '"WAVE": (("left", "right"), "event", "one-shot")')
EVENT_METHOD = '''
    def event(self, key, value):
        self.events.append((key, value))
'''


def _kinds(tmp_path, rows=GOOD_ROWS, method=EVENT_METHOD, name="kinds"):
    (tmp_path / f"{name}.py").write_text(KINDS_FX % (rows, method))
    return fxsim.load(name, [tmp_path])


def test_text_choice_and_event_rows_parse(tmp_path):
    schema = fxsim.knob_schema(_kinds(tmp_path))
    assert schema["WORDS"] == {"type": "str", "default": "kiss:2", "max": 12, "help": "text"}
    assert schema["MOOD"] == {"type": "enum", "default": "calm",
                              "options": ["calm", "wild"], "help": "a choice"}
    assert schema["WAVE"] == {"type": "event", "options": ["left", "right"],
                              "help": "one-shot"}


@pytest.mark.parametrize("rows", [
    '"WORDS": (3, "str", "default longer than max")',
    '"WORDS": (500, "str", "longer than a control line carries")',
    '"MOOD": (("wild", "calmer"), "enum", "default not an option")',
    '"LEVEL": (("a", "b"), "enum", "a choice on an int global")',
    '"WAVE": (("two words",), "event", "options are single words")',
    '"WAVE": (("a", "a"), "event", "options are distinct")',
    '"WAVE": (("a",), "toggle", "no such kind")',
    '"LEVEL": (1, 9, 1, "start")',
])
def test_malformed_rows_are_refused(tmp_path, rows):
    with pytest.raises(ValueError):
        fxsim.knob_schema(_kinds(tmp_path, rows))


def test_text_and_choice_coerce():
    text = {"type": "str", "max": 8}
    assert fxsim.knob_coerce(text, "  a b  ") == "a b"   # the board's line parser trims too
    assert fxsim.knob_coerce(text, 12) == "12"           # X-Knobs typed it as a number
    for bad in ("x" * 9, "caf\u00e9", "a\nb", None):
        with pytest.raises(ValueError):
            fxsim.knob_coerce(text, bad)
    choice = {"type": "event", "options": ["left", "right"]}
    assert fxsim.knob_coerce(choice, "left") == "left"
    with pytest.raises(ValueError):
        fxsim.knob_coerce(choice, "up")


def test_events_fire_every_time_and_unchanged_settings_cost_nothing(tmp_path):
    _kinds(tmp_path)
    s = fxsim.Sim("kinds", dirs=[tmp_path], knobs={"WAVE": "left", "LEVEL": 5})
    assert s.state.events == [("WAVE", "left")] and s.mod.LEVEL == 5
    s.set("WAVE", "left")
    s.set("WAVE", "left")
    assert s.state.events == [("WAVE", "left")] * 3
    built = s.state
    s.set("LEVEL", 5)                  # same value: no rebuild (the board's blink_eye freeze)
    assert s.state is built
    s.set("LEVEL", 6)
    assert s.state is not built and s.state.events == []
    s.set("WORDS", "bite:1")
    assert s.mod.WORDS == "bite:1"


def test_event_rows_need_an_event_method(tmp_path):
    _kinds(tmp_path, method="", name="deaf")
    with pytest.raises(ValueError, match="event"):
        fxsim.Sim("deaf", dirs=[tmp_path])
