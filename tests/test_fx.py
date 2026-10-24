"""Every fx/*.py must satisfy the contract boards/matrixportal-s3/code.py drives
it with, and the rules the fx/ docstrings state (dark by construction, moving,
palette-indexed). Runs under the ulab->numpy shim; board-only properties
(allocation, fps) are out of scope here."""
import numpy as np
import pytest

from ledwall import fxsim

FX = fxsim.fx_names()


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


def test_seeded_runs_are_reproducible():
    def run(name):
        s = fxsim.Sim(name, seed=7)
        return [np.asarray(s.frame()).copy() for _ in range(40)]
    for name in FX:
        x, y = run(name), run(name)
        assert all(np.array_equal(p, q) for p, q in zip(x, y)), name
