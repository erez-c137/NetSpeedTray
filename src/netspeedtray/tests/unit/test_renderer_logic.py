import pytest
from unittest.mock import MagicMock
from netspeedtray.views.graph.renderer import GraphRenderer
from netspeedtray.utils.widget_renderer import WidgetRenderer
from netspeedtray.constants.i18n import I18nStrings

# 1 Mbps expressed in bytes/sec (1_000_000 bits / 8 bits-per-byte).
MBPS_IN_BYTES = 125_000

# The real canvas initializer, captured at import. Tests stub it through the ``stub_init`` fixture
# (monkeypatch), never by assigning the class attribute: an assignment has no teardown, so every later
# test in the session - pytest collects alphabetically - silently built renderers with a mocked init
# (rc.2 S9, graph-plan 0.3). ``test_init_matplotlib_is_restored`` pins it.
_REAL_INIT_MATPLOTLIB = GraphRenderer._init_matplotlib


@pytest.fixture
def stub_init(monkeypatch):
    """Replace GraphRenderer._init_matplotlib for one test, undone at teardown."""
    stub = MagicMock()
    monkeypatch.setattr(GraphRenderer, "_init_matplotlib", stub)
    return stub


def test_speed_band_uses_canonical_mbps():
    """
    Color banding must compare the canonical speed (Mbps) against the thresholds,
    never the on-screen number. Regression guard for the unit-mismatch bug where a
    sub-Mbps speed shown in Kbps (e.g. "500 Kbps") was banded as 'high' because the
    displayed number 500 was compared directly to the 10 (Mbps) high threshold.
    """
    band = WidgetRenderer._speed_band  # static method; no Qt needed
    high, low = 10.0, 1.0  # Mbps

    # Idle and below-low speeds -> default band.
    assert band(0, high, low) == "default"
    assert band(0.5 * MBPS_IN_BYTES, high, low) == "default"  # 0.5 Mbps; old code => 'high'

    # Low band is inclusive at the low threshold, up to (not incl.) high.
    assert band(1 * MBPS_IN_BYTES, high, low) == "low"
    assert band(5 * MBPS_IN_BYTES, high, low) == "low"

    # High band is inclusive at the high threshold and above.
    assert band(10 * MBPS_IN_BYTES, high, low) == "high"
    assert band(100 * MBPS_IN_BYTES, high, low) == "high"

    # Boundary edges (the >= bands are where an off-by-one would hide).
    assert band(0.99 * MBPS_IN_BYTES, high, low) == "default"  # just below low
    assert band(9.99 * MBPS_IN_BYTES, high, low) == "low"      # just below high


def test_speed_band_handles_bad_input():
    """Non-numeric input must fall back to the default band, never raise."""
    assert WidgetRenderer._speed_band(None, 10.0, 1.0) == "default"


def test_hw_percent_is_plain_text():
    """The percent is plain text now; the fixed percent COLUMN in draw_hardware_stats provides the
    constant width (right-aligned when memory is inline, left-aligned above a memory row), so the
    value reads naturally and still lines up. Regression guard against re-padding the string."""
    f = WidgetRenderer({}, I18nStrings("en_US"))._fmt_hw_percent
    assert f(9) == "9%"
    assert f(10) == "10%"
    assert f(100) == "100%"
    assert f(0) == "0%"
    assert f(7.8) == "7%"            # truncates toward zero


def test_hw_percent_without_a_measurement_is_na():
    """A non-finite value means "enabled, but nothing has measured it" - the widget seeds cpu_usage
    and gpu_usage with NaN. Rendering that as "0%" showed a confident number that was really just
    the initialiser, which is precisely what happens under RDP: monitor_thread skips the GPU poll
    entirely, so update_gpu_usage is never called for the whole session."""
    f = WidgetRenderer({}, I18nStrings("en_US"))._fmt_hw_percent
    na = I18nStrings("en_US").DEFAULT_TEXT
    assert f(float("nan")) == na
    assert f(float("inf")) == na
    assert f(float("-inf")) == na
    assert f(None) == na
    assert f("nonsense") == na
    # A real zero is still a real measurement and must NOT become N/A.
    assert f(0) == "0%"
    assert f(0.0) == "0%"

# --- 6.2b hardware-graph shaping (smoothing + fixed/auto axis) -------------------

# --- 6.2b hardware-graph shaping (smoothing + fixed/auto axis) -------------------

def test_smooth_series_preserves_length_and_range():
    """The Hann moving-average must keep the sample count and stay within the data envelope (a
    smoother can't introduce a spike above the max or below the min)."""
    import numpy as np
    ys = np.array([0, 100, 0, 100, 0, 100, 0, 100, 0, 100], dtype=float)
    out = GraphRenderer._smooth_series(ys, 5)
    assert len(out) == len(ys)
    assert out.min() >= ys.min() - 1e-9 and out.max() <= ys.max() + 1e-9
    # A real average pulls the alternating spikes toward the middle.
    assert out.max() < ys.max()


def test_smooth_series_noop_when_too_short():
    """Below the window length there's nothing to smooth - return the series untouched."""
    import numpy as np
    ys = np.array([10.0, 20.0, 30.0])
    out = GraphRenderer._smooth_series(ys, 5)
    assert list(out) == [10.0, 20.0, 30.0]


def test_apply_hw_ylim_fixed_vs_auto():
    """Fixed pins 0-100; auto scales to the data with a 10% floor (so an idle line isn't a sliver)."""
    from unittest.mock import MagicMock
    ax = MagicMock()
    GraphRenderer._apply_hw_ylim(None, ax, True, 12.0)
    ax.set_ylim.assert_called_with(0, 100)

    ax = MagicMock()
    GraphRenderer._apply_hw_ylim(None, ax, False, 40.0)     # 40 * 1.2 = 48
    ax.set_ylim.assert_called_with(0, 48.0)

    ax = MagicMock()
    GraphRenderer._apply_hw_ylim(None, ax, False, 2.0)      # below the floor -> 10
    ax.set_ylim.assert_called_with(0, 10.0)


# --- 6.2b review fix: toggle (single-stat) mode must honor hw_styles -------------
# Regression guard for the adversarial-review finding: the Monitor's "toggle" layout renders one
# CPU/GPU line via render(stat_type="cpu"/"gpu", hw_styles=...). That path must route through the
# hw-aware _render_hwsingle (configured color + Smooth + fixed/auto axis), while the standalone
# GraphWindow (hw_styles=None) must keep the legacy _plot_high_res path. Mock-based to avoid a real
# canvas.draw() (which hangs under pytest-qt); the visual integration is covered by the render smoke.

def _mock_renderer():
    # Callers request the ``stub_init`` fixture, so the stubbed init is undone after each test.
    from unittest.mock import MagicMock
    r = GraphRenderer(MagicMock(), MagicMock())
    r.figure = MagicMock()
    r.canvas = MagicMock()
    r._current_text_color = "white"
    r._current_grid_color = "#444"
    r._render_hwsingle = MagicMock()
    r._plot_high_res = MagicMock(return_value=(None, None, None))
    r._configure_hardware_axes = MagicMock()
    return r


def _hw_list():
    import time
    now = time.time()
    data = [(now - 60 + i, 10.0 + i, 0.0) for i in range(10)]
    return data, now


def test_toggle_mode_dispatches_to_hwsingle_with_styles(stub_init):
    from datetime import datetime
    r = _mock_renderer()
    data, now = _hw_list()
    hw = {"cpu": ("#ff8800", "-"), "smoothing": True, "fixed_axis": False}
    r.render(data, datetime.fromtimestamp(now - 60), datetime.fromtimestamp(now),
             "TIMELINE_60_MINUTES", stat_type="cpu", hw_styles=hw, force_rebuild=True)
    r._render_hwsingle.assert_called_once()
    assert r._render_hwsingle.call_args[0][-1] is hw     # the color/smooth/axis styles reach the renderer
    r._plot_high_res.assert_not_called()                 # not the legacy path


def test_standalone_single_stat_uses_legacy_path(stub_init):
    from datetime import datetime
    r = _mock_renderer()
    data, now = _hw_list()
    # hw_styles=None => standalone GraphWindow: legacy _plot_high_res + unconditional 0-100 axis.
    r.render(data, datetime.fromtimestamp(now - 60), datetime.fromtimestamp(now),
             "TIMELINE_60_MINUTES", stat_type="cpu", hw_styles=None, force_rebuild=True)
    r._render_hwsingle.assert_not_called()
    r._plot_high_res.assert_called_once()


def test_hardware_refresh_coalesces_theme_and_data_draws(qtbot, qt_owned, monkeypatch):
    from datetime import datetime, timedelta

    from PyQt6.QtWidgets import QApplication, QWidget
    from netspeedtray.constants.i18n import I18nStrings

    parent = qt_owned(QWidget())
    parent.resize(600, 300)
    renderer = GraphRenderer(parent, I18nStrings("en_US"))
    renderer.apply_theme(False)
    parent.show()
    QApplication.processEvents()
    draw = MagicMock(wraps=renderer.canvas.draw)
    monkeypatch.setattr(renderer.canvas, "draw", draw)

    start = datetime(2026, 7, 1)
    end = start + timedelta(hours=24)
    data = {"cpu": [(start + timedelta(hours=i), float(i)) for i in range(24)]}
    renderer.render(data, start, end, "TIMELINE_24_HOURS", stat_type="hwcombined", force_rebuild=True)
    draw.assert_not_called()
    qtbot.waitUntil(lambda: draw.call_count > 0)
    QApplication.processEvents()
    draw.assert_called_once()


def test_init_matplotlib_is_restored():
    """Runs after every stubbing test above (file order): none of them may leave the stub behind."""
    assert GraphRenderer._init_matplotlib is _REAL_INIT_MATPLOTLIB
