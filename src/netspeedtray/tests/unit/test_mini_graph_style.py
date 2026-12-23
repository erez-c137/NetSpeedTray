"""
Mini graph style: "trend" (each series smoothed by widget_renderer.trend_smooth and drawn as a clean
line, the default), "bars" (one bar per time bucket, upload and download mirrored around a center
line) and "detailed", shown as "Trend + bars" since 2.3 (the bars of both directions on one shared
scale, the Trend lines on top; it replaced the every-sample Detailed graph under the same stored name).

Pins: the config key (default, validation, RenderConfig sanitising), the smoother (calmer than the
raw series, a step still reaches its level, the right edge does not lag a trailing average), the
trend paint path (smoother plotted y, auto-fit sized to the smoothed data, fixed scale untouched),
the cache keyed by style, the bar math (bucket means, whole-device-pixel slots at fractional scaling,
wall-clock buckets that hold still as the graph scrolls), each style's draw calls, maintainer-only
pixel hashes of the bar styles, and the Settings control.
"""
import hashlib
import math
import os
import random
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from PyQt6.QtCore import QT_VERSION_STR
from PyQt6.QtGui import QColor, QImage, QPainter

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core.widget_state import AggregatedSpeedData, HardwareStatSnapshot
from netspeedtray.utils.config import ConfigManager
from netspeedtray.tests.color_helpers import themed
from netspeedtray.utils.widget_renderer import (RenderConfig, WidgetRenderer, bar_bucket_means, bar_grid,
                                                trend_smooth, trend_window)

MBPS = 125_000.0
T0 = datetime(2026, 1, 1)
W, H = 120, 40


def _cfg(**overrides):
    cfg = dict(constants.config.defaults.DEFAULT_CONFIG)
    cfg.update(graph_enabled=True, default_color="#FFFFFF", graph_upload_color=constants.graph.UPLOAD_LINE_COLOR,
               graph_download_color=constants.graph.DOWNLOAD_LINE_COLOR)
    cfg.update(overrides)
    return themed(cfg)


def _noisy_history(n=180, seed=3):
    rng = random.Random(seed)
    return [AggregatedSpeedData(upload=abs(rng.gauss(2.0, 1.0)) * MBPS,
                                download=(abs(rng.gauss(10.0, 5.0)) + (60.0 if 80 <= i < 120 else 0.0)) * MBPS,
                                timestamp=T0 + timedelta(seconds=i)) for i in range(n)]


def _draw(renderer, history, w=W, h=H, **kw):
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.draw_mini_graph(p, w, h, renderer.config, history, **kw)
    p.end()
    return img


def _points(renderer, key):
    """The cached (upload, download) polylines of a graph kind, as y arrays."""
    _size, _hash, up, down, _ceiling = renderer._graph_cache[key]
    return np.array([pt.y() for pt in up]), np.array([pt.y() for pt in down])


# --- config ------------------------------------------------------------------------------------------

def test_graph_style_default_and_schema():
    d = constants.config.defaults
    assert d.DEFAULT_GRAPH_STYLE == "trend"   # owner decision after the renders (#395)
    assert d.DEFAULT_CONFIG["graph_style"] == d.DEFAULT_GRAPH_STYLE
    rules = constants.config.defaults.VALIDATION_SCHEMA["graph_style"]
    assert rules["type"] is str and rules["choices"] == ["trend", "bars", "detailed"]   # the picker's order


@pytest.mark.parametrize("raw,expected", [("trend", "trend"), ("TREND", "trend"), ("detailed", "detailed"),
                                          ("bars", "bars"), ("Bars", "bars"), ("sparkline", "trend"),
                                          (3, "trend")])
def test_config_manager_validates_graph_style(tmp_path, raw, expected):
    cm = ConfigManager(tmp_path / "nst.conf")
    with patch.object(cm.logger, "warning"):
        assert cm._validate_config({"graph_style": raw})["graph_style"] == expected


@pytest.mark.parametrize("raw,expected", [(None, "trend"), ("trend", "trend"), ("detailed", "detailed"),
                                          ("bars", "bars"), ("bogus", "trend")])
def test_render_config_sanitises_graph_style(raw, expected):
    cfg = _cfg()
    if raw is None:
        cfg.pop("graph_style", None)
    else:
        cfg["graph_style"] = raw
    assert RenderConfig.from_dict(cfg).graph_style == expected


# --- the smoother --------------------------------------------------------------------------------------

def test_trend_window_is_a_fraction_of_the_visible_samples_with_a_floor():
    assert trend_window(180) == round(180 * constants.renderer.TREND_WINDOW_FRACTION)
    assert trend_window(1800) > trend_window(180)
    assert trend_window(10) == constants.renderer.TREND_MIN_WINDOW


def test_trend_smooth_calms_noise_and_keeps_length():
    rng = np.random.default_rng(0)
    y = rng.normal(10.0, 3.0, 180)
    s = np.array(trend_smooth(y.tolist(), trend_window(180)))
    assert len(s) == len(y)
    assert np.std(np.diff(s)) < 0.3 * np.std(np.diff(y))   # far less second-to-second jitter
    assert abs(s.mean() - y.mean()) < 0.5                   # same level


def test_trend_smooth_step_reaches_its_new_level_within_the_window():
    n, w = 180, trend_window(180)
    y = [0.0] * 100 + [1.0] * 80
    s = trend_smooth(y, w)
    assert s[100 + w // 2] > 0.95          # interior: there within half a window of the step
    assert max(s) <= 1.0 + 1e-9 and min(s) >= -1e-9   # and no overshoot / undershoot


def test_trend_smooth_right_edge_beats_a_trailing_average():
    """The right edge is "now": a step 2 samples old must already show most of its height - more than
    a trailing mean over the same half-window would - without overshooting."""
    n, w = 180, trend_window(180)
    y = [0.0] * (n - 3) + [1.0] * 3
    last = trend_smooth(y, w)[-1]
    trailing = float(np.mean(y[-(w // 2 + 1):]))
    assert last > 0.8 and last > trailing + 0.2 and last <= 1.0


def test_trend_smooth_short_series_is_safe():
    assert trend_smooth([1.0, 2.0], 11) == [1.0, 2.0]
    assert len(trend_smooth([1.0, 5.0, 2.0], 11)) == 3


# --- the paint path ------------------------------------------------------------------------------------

def test_trend_plots_a_smoother_line_than_the_raw_samples(q_app):
    hist = _noisy_history()
    tr = WidgetRenderer(_cfg(graph_style="trend"), I18nStrings("en_US"))
    _draw(tr, hist)
    _, tr_down = _points(tr, (False, "both", "trend"))
    assert len(tr_down) == len(hist)   # one point per sample here (180 samples over 116 px)
    # Sample-to-sample jitter relative to the overall spread, plotted line vs the raw samples (the
    # y axis is inverted and scaled, which the ratio cancels).
    raw = np.array([d.download for d in hist])
    assert np.var(np.diff(tr_down)) / np.var(tr_down) * 10 < np.var(np.diff(raw)) / np.var(raw)


def test_trend_auto_fit_uses_the_smoothed_data(q_app):
    """Trend sizes the axis to what it draws: a lone 200 Mbps second smooths to a much lower peak, and
    that peak (not the raw 200) reaches the top of the graph instead of sitting at a fraction of it."""
    hist = [AggregatedSpeedData(upload=1 * MBPS, download=(10.0 + (i % 2)) * MBPS,
                                timestamp=T0 + timedelta(seconds=i)) for i in range(180)]
    hist[90] = AggregatedSpeedData(upload=1 * MBPS, download=200 * MBPS, timestamp=hist[90].timestamp)
    tr = WidgetRenderer(_cfg(graph_style="trend"), I18nStrings("en_US"))
    _draw(tr, hist)
    _, tr_down = _points(tr, (False, "both", "trend"))
    # y grows downward: the trend's highest point reaches near the top of the graph.
    assert tr_down.min() < constants.renderer.GRAPH_MARGIN + 0.25 * H


GRAPH_TOP = constants.renderer.GRAPH_MARGIN
GRAPH_BOTTOM = H - constants.renderer.GRAPH_BOTTOM_PADDING - 1   # QRect.bottom() of the graph rect


def _idle_with(n, burst_at, burst_len, level=50.0, idle=1.15):
    """n samples of idle with a `burst_len`-second burst starting `burst_at` samples before "now"."""
    vals = [idle] * n
    for i in range(n - 1 - burst_at, min(n, n - 1 - burst_at + burst_len)):
        vals[i] = level
    return [AggregatedSpeedData(upload=0.1 * MBPS, download=v * MBPS, timestamp=T0 + timedelta(seconds=i))
            for i, v in enumerate(vals)]


SHAPES = {
    **{f"spike{b}s@{age}": (b, age) for b in (1, 2, 3, 5, 8) for age in (0, 1, 3, 12, 90)},
    "burst40s@60": (40, 60), "step@20": (21, 20), "step@0": (1, 0),
}


@pytest.mark.parametrize("fixed", [False, True], ids=["auto", "fixed"])
@pytest.mark.parametrize("shape", sorted(SHAPES) + ["zero"])
def test_trend_line_never_leaves_the_graph_rect(q_app, shape, fixed):
    """Review finding: the 95th-percentile outlier rule fed with the smoothed series set the axis
    at 1.39 Mbps under a smoothed 50 Mbps spike, and with no cap in auto-fit the line was drawn 200+
    px above the widget. Every Trend point must sit inside the graph rect, auto or fixed scale."""
    if shape == "zero":
        hist = [AggregatedSpeedData(upload=0.0, download=0.0, timestamp=T0 + timedelta(seconds=i))
                for i in range(180)]
    else:
        hist = _idle_with(180, SHAPES[shape][1], SHAPES[shape][0])
    extra = dict(graph_fixed_scale=True, plan_down_mbps=20, plan_up_mbps=5) if fixed else {}
    tr = WidgetRenderer(_cfg(graph_style="trend", **extra), I18nStrings("en_US"))
    _draw(tr, hist)
    up, down = _points(tr, (False, "both", "trend"))
    ys = np.concatenate([up, down])
    assert ys.min() >= GRAPH_TOP - 1e-6 and ys.max() <= GRAPH_BOTTOM + 1e-6


@pytest.mark.parametrize("minutes", [3, 10, 30])
def test_trend_edge_follows_a_drop_at_every_timespan(minutes):
    """Review finding: the window is 6% of the samples on screen, so on 30 min the right edge still
    showed 59% of a finished download 10 s later while the text read 0. The edge window is fixed."""
    n = minutes * 60
    w = trend_window(n)
    for k, most in ((5, 15.0), (10, 1.0)):
        y = [100.0] * (n - k) + [0.0] * k
        assert trend_smooth(y, w)[-1] <= most, (minutes, k)


def test_trend_auto_fit_does_not_chase_a_fresh_spike(q_app):
    """Review finding: a lone 1 s spike is drawn high at the edge and settles lower as it scrolls in;
    sizing the axis to the edge peak re-scaled the whole graph 2.2x over 3 s. Measured by the idle
    baseline's height (far from the spike) as the spike ages 0..9 s: it must stay within 1.4x."""
    heights = []
    for age in range(10):
        tr = WidgetRenderer(_cfg(graph_style="trend"), I18nStrings("en_US"))
        _draw(tr, _idle_with(180, age, 1))
        _, down = _points(tr, (False, "both", "trend"))
        heights.append(GRAPH_BOTTOM - down[20])
    assert max(heights) / min(heights) <= 1.4, heights


def test_trend_and_bars_share_the_fixed_scale(q_app):
    """With a fixed scale Trend + bars draws its lines on the plan-speed axis exactly as Trend does
    (same plan line row, a flat 50 Mbps on the same row) - the bars' auto-fit floor only applies to an
    automatic axis - and its bars reach the same height."""
    flat = [AggregatedSpeedData(upload=10 * MBPS, download=50 * MBPS, timestamp=T0 + timedelta(seconds=i))
            for i in range(60)]
    fixed = dict(graph_fixed_scale=True, plan_down_mbps=100, plan_up_mbps=20, graph_scale_headroom=10)
    combo = WidgetRenderer(_cfg(graph_style="detailed", **fixed), I18nStrings("en_US"))
    tr = WidgetRenderer(_cfg(graph_style="trend", **fixed), I18nStrings("en_US"))
    _draw(combo, flat)
    _draw(tr, flat)
    c, t = combo._graph_cache[(False, "both", "trend+bars")], tr._graph_cache[(False, "both", "trend")]
    assert c[4] == t[4] and c[4] is not None
    assert c[5] == pytest.approx(100 * MBPS * 1.1)      # the axis: plan speed + 10%
    assert c[3][-1].y() == pytest.approx(t[3][-1].y(), abs=1e-6)


def test_trend_split_panel_and_hardware_graph_paint(q_app):
    tr = WidgetRenderer(_cfg(graph_style="trend", graph_split_directions=True), I18nStrings("en_US"))
    img = _draw(tr, _noisy_history(), series="upload")
    up, down = _points(tr, (False, "upload", "trend"))
    assert len(up) and not len(down)
    hw = [HardwareStatSnapshot(value=50 + 20 * math.sin(i / 5), timestamp=T0 + timedelta(seconds=i))
          for i in range(120)]
    img = _draw(tr, hw, is_hardware=True, hardware_color="#00FF00")
    up, _ = _points(tr, (True, "both", "trend"))
    assert len(up)
    assert any(QColor(img.pixel(x, y)).green() > 100 for x in range(W) for y in range(H))


def test_graph_cache_key_includes_the_style(q_app):
    """One renderer drawing every style (e.g. a preview built from another config) must not hand one
    style another's cached points."""
    hist = _noisy_history()
    r = WidgetRenderer(_cfg(graph_style="detailed"), I18nStrings("en_US"))
    _draw(r, hist)
    for style in ("trend", "bars"):
        img = QImage(W, H, QImage.Format.Format_ARGB32)
        p = QPainter(img)
        r.draw_mini_graph(p, W, H, RenderConfig.from_dict(_cfg(graph_style=style)), hist)
        p.end()
    assert {(False, "both", "trend+bars"), (False, "both", "trend"), (False, "both", "bars")} <= set(r._graph_cache)
    # Trend + bars draws on the bars' time scale (the 3 min window), plain Trend stretches 180 samples.
    assert len(r._graph_cache[(False, "both", "trend+bars")]) == 6
    assert len(r._graph_cache[(False, "both", "trend")]) == 5


# --- the bar styles: bucket math ------------------------------------------------------------------------

@pytest.mark.parametrize("dpr,expected", [(1.0, (3, 2)), (1.25, (4, 3)), (1.5, (5, 3)), (1.75, (5, 3)),
                                          (2.0, (6, 4)), (2.5, (8, 5)), (0, (3, 2)), (math.nan, (3, 2))])
def test_bar_grid_is_whole_device_pixels(dpr, expected):
    pitch, bar = bar_grid(dpr)
    assert (pitch, bar) == expected
    assert isinstance(pitch, int) and isinstance(bar, int) and pitch - bar >= 1   # a real gap, always


def test_bar_bucket_means_are_means():
    times = [float(t) for t in range(10)]
    assert bar_bucket_means(times, [float(v) for v in range(10)], 5.0, 2) == [2.0, 7.0]
    # A burst of 100 in one second of a 5 s bucket is 20 on average - the bar's area is the data moved.
    vals = [0.0, 0.0, 100.0, 0.0, 0.0]
    assert bar_bucket_means([0.0, 1.0, 2.0, 3.0, 4.0], vals, 5.0, 1) == [20.0]


def test_bar_buckets_sit_on_wall_clock_multiples():
    """Buckets start on whole multiples of their length since the epoch, not at the oldest sample: 3 and
    4 share [0, 5), 5-9 share [5, 10), and the newest bucket [10, 15) is still filling (partial)."""
    times = [float(t) for t in range(3, 13)]
    assert bar_bucket_means(times, times, 5.0, 3) == [3.5, 7.0, 11.0]
    # Older buckets than the history covers, and a gap in it, are None (no bar), never 0-filled.
    gap = [0.0, 1.0, 11.0, 12.0]
    assert bar_bucket_means(gap, [1.0, 1.0, 2.0, 2.0], 5.0, 4) == [None, 1.0, None, 2.0]


def test_bar_buckets_hold_still_as_the_graph_scrolls():
    """A sliding 60 s window, one sample per tick: every bar between the oldest (cut by the window) and
    the newest (still filling) keeps its value, and when a new bucket opens they all move one slot left
    - nothing in between re-buckets, so the bars don't jitter."""
    rng = random.Random(11)
    t0 = 1_766_400_000.0 + 0.37            # a real epoch, off the second
    times = [t0 + i for i in range(400)]
    vals = [rng.uniform(0, 1e6) for _ in times]
    bucket, slots = 60.0 / 12, 12          # a 60 s window over 12 slots
    prev = None
    for end in range(100, 160):
        cur = bar_bucket_means(times[end - 60:end], vals[end - 60:end], bucket, slots)
        if prev is not None:
            same = math.floor(times[end - 1] / bucket) == math.floor(times[end - 2] / bucket)
            if same:
                assert cur[1:-1] == prev[1:-1]
            else:
                assert cur[1:-1] == prev[2:]
        prev = cur


def test_bar_buckets_skip_nan_and_hold_inf_at_the_top():
    times = [0.0, 1.0, 2.0, 5.0, 6.0]
    out = bar_bucket_means(times, [1.0, math.nan, 3.0, math.inf, 1.0], 5.0, 2)
    assert out == [2.0, math.inf]
    assert bar_bucket_means(times, [math.nan] * 5, 5.0, 2) == [None, None]
    assert bar_bucket_means([], [], 5.0, 3) == [None, None, None]
    assert bar_bucket_means(times, [1.0] * 5, 0.0, 2) == [None, None]


@pytest.mark.parametrize("rate,expected", [(1.0, 1.0), (0.5, 1.0), (2.0, 2.0)])
def test_render_config_carries_the_graph_sample_seconds(rate, expected):
    assert RenderConfig.from_dict(_cfg(update_rate=rate)).graph_sample_seconds == expected


@pytest.mark.parametrize("dpr,slots", [(1.0, 38), (1.25, 36), (1.5, 34), (2.0, 38)])
def test_bar_slots_come_from_pixels_and_the_timespan(q_app, dpr, slots):
    """A 120 px widget leaves a 116 px graph: 38 slots of 3 px at 100 %, 145 device px / 4 at 125 %,
    174 / 5 at 150 %, 232 / 6 at 200 %. Each bucket is the 3 min timespan over those slots - set by pixels, not by how much
    history there is yet."""
    r = WidgetRenderer(_cfg(graph_style="bars"), I18nStrings("en_US"))
    img = QImage(round(W * dpr), round(H * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    r.draw_mini_graph(p, W, H, r.config, _noisy_history(40))
    p.end()
    _key, got, ups, downs = r._graph_cache[(False, "both", "bars")]
    assert got == slots and len(ups) == len(downs) == slots
    # 40 s of history in a 180 s window: only the newest slots have bars, right-aligned.
    filled = [k for k, v in enumerate(downs) if v is not None]
    assert filled[-1] == slots - 1 and len(filled) <= math.ceil(40 / (180 / slots)) + 1


# --- the bar styles: device pixels -------------------------------------------------------------------

def _flat(n=180, up=20.0, down=40.0):
    return [AggregatedSpeedData(upload=up * MBPS, download=down * MBPS, timestamp=T0 + timedelta(seconds=i))
            for i in range(n)]


def _device_alphas(style, dpr, dx=0, **cfg):
    """Draw the graph alone at ``dpr``, translated by ``dx`` logical px, and return the device alphas."""
    r = WidgetRenderer(_cfg(graph_style=style, graph_opacity=100, **cfg), I18nStrings("en_US"))
    img = QImage(round((W + 8) * dpr), round(H * dpr), QImage.Format.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.translate(dx, 0)
    r.draw_mini_graph(p, W, H, r.config, _flat())
    p.end()
    return np.array([[QColor.fromRgba(img.pixel(x, y)).alpha() for x in range(img.width())]
                     for y in range(img.height())])


def _bar_runs(a, dpr):
    """(widths, starts) of the bar runs along a device row through the top half's bars."""
    row = a[round(10 * dpr)]
    cols = np.flatnonzero(row == constants.renderer.BAR_ALPHA)
    assert cols.size > 0
    runs = np.split(cols, np.flatnonzero(np.diff(cols) > 1) + 1)
    return {len(r) for r in runs}, set(np.diff([r[0] for r in runs]))


@pytest.mark.parametrize("dpr", [1.0, 1.25, 1.5, 1.75, 2.0])
@pytest.mark.parametrize("dx", [0, 3])
def test_bars_and_gaps_are_whole_device_pixels(q_app, dpr, dx):
    """Antialiasing on, a fractional scale, the graph at an odd logical x (a side strip): every device
    pixel is a whole bar (alpha 190), a whole gap (0) or the center line - no half-covered column
    blurring a gap - and every bar is the same width at the same pitch."""
    a = _device_alphas("bars", dpr, dx)
    line = round(255 * constants.renderer.BAR_CENTER_LINE_ALPHA)
    assert set(np.unique(a)) <= {0, constants.renderer.BAR_ALPHA, line}, sorted(set(np.unique(a)))
    pitch, bar = bar_grid(dpr)
    assert _bar_runs(a, dpr) == ({bar}, {pitch})


def test_without_snapping_a_fractional_scale_makes_uneven_bars(q_app, monkeypatch):
    """The control for the test above: bars laid out on the logical grid (3 px pitch, 2 px bars) at
    125 % land on fractional device pixels, so bars and gaps come out uneven."""
    import netspeedtray.utils.widget_renderer as wr
    monkeypatch.setattr(wr, "_device_frame", lambda painter, rect: wr._DeviceFrame(
        1.0, rect.left(), rect.top(), rect.right() + 1, rect.bottom() + 1, False))
    monkeypatch.setattr(wr, "bar_grid", lambda dpr: (3, 2))
    widths, pitches = _bar_runs(_device_alphas("bars", 1.25), 1.25)
    assert len(widths) > 1 or len(pitches) > 1, (widths, pitches)


# --- the bar styles: what each draws -------------------------------------------------------------------

def _record(style, history=None, **kw):
    """Draw through a recording painter (plain painter coordinates at a ratio of 1)."""
    cfg = _cfg(graph_style=style, graph_opacity=40, **kw.pop("cfg", {}))
    r = WidgetRenderer(cfg, I18nStrings("en_US"))
    painter = MagicMock()
    r.draw_mini_graph(painter, W, H, r.config, history if history is not None else _noisy_history(), **kw)
    rects = [(c.args[0], c.args[1]) for c in painter.fillRect.call_args_list]
    return r, painter, rects


GRAPH_TOP, GRAPH_BOTTOM = constants.renderer.GRAPH_MARGIN, H - constants.renderer.GRAPH_BOTTOM_PADDING
CENTER = GRAPH_TOP + (GRAPH_BOTTOM - GRAPH_TOP - 1) // 2      # the 1 px center line's row


@pytest.mark.parametrize("swap", [False, True])
def test_bars_mirror_the_readout_rows(q_app, swap):
    """The combined Bars graph: the top row's direction (upload; download with swap on) grows UP from a
    1 px center line, the other DOWN, each in its own colour at alpha 190, under the graph opacity; no
    line is drawn."""
    _r, painter, rects = _record("bars", cfg=dict(swap_upload_download=swap))
    painter.setOpacity.assert_called_once_with(pytest.approx(0.40))
    assert not painter.drawPolyline.called
    up_c, dn_c = QColor(constants.graph.UPLOAD_LINE_COLOR), QColor(constants.graph.DOWNLOAD_LINE_COLOR)
    bars = [(rc, c) for rc, c in rects if c.alpha() == constants.renderer.BAR_ALPHA]
    ups = [rc for rc, c in bars if c.rgb() == up_c.rgb()]
    dns = [rc for rc, c in bars if c.rgb() == dn_c.rgb()]
    assert ups and dns and len(ups) + len(dns) == len(bars)
    above = [rc for rc in bars if rc[0].bottom() == CENTER]
    below = [rc for rc in bars if rc[0].top() == CENTER + 1]
    assert len(above) + len(below) == len(bars)
    top_rects, bottom_rects = (dns, ups) if swap else (ups, dns)
    assert all(rc.bottom() == CENTER and rc.top() >= GRAPH_TOP for rc in top_rects)
    assert all(rc.top() == CENTER + 1 and rc.bottom() <= GRAPH_BOTTOM for rc in bottom_rects)
    line = [rc for rc, c in rects if c.alpha() != constants.renderer.BAR_ALPHA]
    assert len(line) == 1 and line[0].height() == 1 and line[0].top() == CENTER
    assert line[0].left() == constants.renderer.GRAPH_LEFT_PADDING and line[0].width() == W - 4


def test_bars_halves_have_their_own_scale(q_app):
    """A 1 Mbps upload next to a 100 Mbps download still fills its half (the mirrored style's point)."""
    _r, _p, rects = _record("bars", _flat(up=1.0, down=100.0))
    up_c = QColor(constants.graph.UPLOAD_LINE_COLOR).rgb()
    tallest_up = max(rc.height() for rc, c in rects if c.rgb() == up_c and c.alpha() == 190)
    half = CENTER - GRAPH_TOP
    assert tallest_up >= half * 0.8


def test_bars_bars_are_right_aligned_at_the_pitch(q_app):
    _r, _p, rects = _record("bars", _flat())
    lefts = sorted({rc.left() for rc, c in rects if c.alpha() == 190})
    assert set(np.diff(lefts)) == {3.0}
    assert max(rc.right() for rc, c in rects if c.alpha() == 190) == W - constants.renderer.GRAPH_LEFT_PADDING
    assert all(rc.width() == 2.0 for rc, c in rects if c.alpha() == 190)


def test_bars_hardware_and_single_direction_grow_from_the_baseline(q_app):
    hw = [HardwareStatSnapshot(value=50 + 20 * math.sin(i / 5), timestamp=T0 + timedelta(seconds=i))
          for i in range(120)]
    _r, _p, rects = _record("bars", hw, is_hardware=True, hardware_color="#76B900")
    assert rects and all(rc.bottom() == GRAPH_BOTTOM and c.name() == "#76b900" for rc, c in rects)
    _r, _p, rects = _record("bars", series="upload")
    up_c = QColor(constants.graph.UPLOAD_LINE_COLOR).rgb()
    assert rects and all(rc.bottom() == GRAPH_BOTTOM and c.rgb() == up_c for rc, c in rects)


def test_trend_and_bars_draws_bars_under_the_trend_lines(q_app):
    """Trend + bars ("detailed"): bars of both directions from the baseline (download first, so the
    usually smaller upload sits on top), then the Trend lines - the same pens as plain Trend - over them,
    all on one axis that fits both."""
    r, painter, rects = _record("detailed")
    names = [c[0] for c in painter.method_calls]
    last_fill = max(i for i, n in enumerate(names) if n == "fillRect")
    lines = [i for i, n in enumerate(names) if n == "drawPolyline"]
    assert len(lines) == 2 and min(lines) > last_fill
    assert all(rc.bottom() == GRAPH_BOTTOM and c.alpha() == 190 for rc, c in rects)
    colors = [c.rgb() for _rc, c in rects]
    up_c, dn_c = (QColor(constants.graph.UPLOAD_LINE_COLOR).rgb(), QColor(constants.graph.DOWNLOAD_LINE_COLOR).rgb())
    assert colors.index(up_c) > len(colors) - 1 - colors[::-1].index(dn_c)   # every download bar first
    pens = [c.args[0] for c in painter.setPen.call_args_list if hasattr(c.args[0], "widthF")]
    assert [p.widthF() for p in pens][-2:] == [constants.renderer.TREND_LINE_WIDTH] * 2
    # One axis: no bar is taller than the graph, and the axis is at least the bars' own auto-fit.
    entry = r._graph_cache[(False, "both", "trend+bars")]
    _key, _slots, ups, downs = r._graph_cache[(False, "both", "bars")]
    tallest = max(v for v in ups + downs if v is not None)
    assert entry[5] >= tallest * constants.renderer.GRAPH_Y_AXIS_PADDING_FACTOR - 1e-6


def test_trend_and_bars_lines_use_the_bars_time_scale(q_app):
    """60 s of history in a 3 min graph: Trend stretches it over the width, Trend + bars draws it on the
    right third, where its bars are."""
    hist = _noisy_history(60)
    combo = WidgetRenderer(_cfg(graph_style="detailed"), I18nStrings("en_US"))
    tr = WidgetRenderer(_cfg(graph_style="trend"), I18nStrings("en_US"))
    _draw(combo, hist)
    _draw(tr, hist)
    left = constants.renderer.GRAPH_LEFT_PADDING
    assert tr._graph_cache[(False, "both", "trend")][3][0].x() <= left
    first = combo._graph_cache[(False, "both", "trend+bars")][3][0].x()
    assert first > left + (W - 2 * left) * 0.6


def test_plain_trend_draws_no_bars(q_app):
    _r, painter, rects = _record("trend")
    assert not rects and painter.drawPolyline.call_count == 2


def test_bars_set_separate_graphs_aside(q_app):
    """Bars is split already: the separate upload/download graphs don't apply (the widget keeps the
    combined layout); the other styles still honor them."""
    from netspeedtray.utils.widget_paint import split_active, split_requested
    for style, split in (("bars", False), ("trend", True), ("detailed", True)):
        cfg = _cfg(graph_style=style, graph_split_directions=True)
        assert split_active(RenderConfig.from_dict(cfg)) is split
        assert split_requested(cfg) is split
    assert split_requested({"graph_enabled": True, "graph_split_directions": True}) is True   # default trend


@pytest.mark.parametrize("light", [False, True])
@pytest.mark.parametrize("style", ["bars", "detailed"])
def test_bars_use_the_themed_graph_colours(q_app, monkeypatch, light, style):
    from netspeedtray.utils import color_scheme
    monkeypatch.setattr(color_scheme, "_shell_light", light)
    half = "light" if light else "dark"
    cfg = dict(constants.config.defaults.DEFAULT_CONFIG, graph_enabled=True, graph_style=style,
               **{f"graph_upload_color_{half}": "#FF00FF", f"graph_download_color_{half}": "#00FFFF"})
    r = WidgetRenderer(cfg, I18nStrings("en_US"))
    painter = MagicMock()
    r.draw_mini_graph(painter, W, H, r.config, _noisy_history())
    names = {c.args[1].name() for c in painter.fillRect.call_args_list if c.args[1].alpha() == 190}
    assert names == {"#ff00ff", "#00ffff"}


# --- the bar styles: exact pixels (maintainer-only) ----------------------------------------------------

# sha256 prefixes of graph-only renders of the bar styles, captured on the maintainer's PC when they were
# added (2.3). Antialiased raster output differs between machines even on one Qt build, so this runs only
# with NST_PIXEL_HASH=1 on the Qt it was captured with; the portable checks above pin the geometry.
PINNED_QT = "6.10.0"
PINNED = {
    ('bars', 'auto', 120, 40, 1.0): 'c59fa7467db89716',
    ('bars', 'auto', 120, 40, 1.5): '97e3f9eb8c84af8e',
    ('bars', 'auto', 60, 22, 1.0): '8298582172cfdb56',
    ('bars', 'auto', 60, 22, 1.5): '8286e8d270e06ceb',
    ('bars', 'fixed', 120, 40, 1.0): 'a6926bf558840dd2',
    ('bars', 'fixed', 120, 40, 1.5): '0c0026cc5aadd5cf',
    ('bars', 'fixed', 60, 22, 1.0): '7e5cbdc65d82bba9',
    ('bars', 'fixed', 60, 22, 1.5): '752d9f23e72e7e6b',
    ('bars', 'hw', 120, 40, 1.0): '5c49c3e59e5a3b61',
    ('bars', 'hw', 120, 40, 1.5): '6214036608570e61',
    ('bars', 'hw', 60, 22, 1.0): '97c8f85e1d53137c',
    ('bars', 'hw', 60, 22, 1.5): 'ef1331ddaea24f6f',
    ('bars', 'op40', 120, 40, 1.0): 'f95970de27303e4f',
    ('bars', 'op40', 120, 40, 1.5): '5aff92b4a4ea95f9',
    ('bars', 'op40', 60, 22, 1.0): '2e90f8cd07a3d7b4',
    ('bars', 'op40', 60, 22, 1.5): '531388bc5d43fc3f',
    ('bars', 'split_up', 120, 40, 1.0): '2a2ee622f7e33208',
    ('bars', 'split_up', 120, 40, 1.5): 'fad72e0bb45479ce',
    ('bars', 'split_up', 60, 22, 1.0): 'fb1ba7e336fdcac4',
    ('bars', 'split_up', 60, 22, 1.5): 'c8bdbcbe1661ee48',
    ('bars', 'swap', 120, 40, 1.0): '5e0014e2cd1da9cf',
    ('bars', 'swap', 120, 40, 1.5): 'd93287a16c3d4277',
    ('bars', 'swap', 60, 22, 1.0): 'ebfa53d8a9124273',
    ('bars', 'swap', 60, 22, 1.5): 'ffd3b0d59858a13a',
    ('detailed', 'auto', 120, 40, 1.0): 'fae94e81ec2b4faf',
    ('detailed', 'auto', 120, 40, 1.5): 'ee03151e9ecdf65e',
    ('detailed', 'auto', 60, 22, 1.0): 'bef51820f2e9d77f',
    ('detailed', 'auto', 60, 22, 1.5): '2487c3cbec55896e',
    ('detailed', 'fixed', 120, 40, 1.0): '2e2f1c9b9acfedae',
    ('detailed', 'fixed', 120, 40, 1.5): '9328c06d33fee174',
    ('detailed', 'fixed', 60, 22, 1.0): 'f479df78147ef35e',
    ('detailed', 'fixed', 60, 22, 1.5): 'fec3fef2af78766b',
    ('detailed', 'hw', 120, 40, 1.0): '314ebaeecad368db',
    ('detailed', 'hw', 120, 40, 1.5): 'cdadf615086d3322',
    ('detailed', 'hw', 60, 22, 1.0): 'f180566d74363b1c',
    ('detailed', 'hw', 60, 22, 1.5): 'c3bbe6b725aab5d9',
    ('detailed', 'op40', 120, 40, 1.0): '10be51a1781eafd9',
    ('detailed', 'op40', 120, 40, 1.5): '0e3f6034b0e9b8ac',
    ('detailed', 'op40', 60, 22, 1.0): 'd0a56455cb203e2e',
    ('detailed', 'op40', 60, 22, 1.5): '6531c0409f229342',
    ('detailed', 'split_up', 120, 40, 1.0): 'c4f590f76e97fa97',
    ('detailed', 'split_up', 120, 40, 1.5): '8049598246bcfc49',
    ('detailed', 'split_up', 60, 22, 1.0): '0712e66375003cc4',
    ('detailed', 'split_up', 60, 22, 1.5): '0377ba23b21fec67',
    ('detailed', 'swap', 120, 40, 1.0): 'fae94e81ec2b4faf',
    ('detailed', 'swap', 120, 40, 1.5): 'ee03151e9ecdf65e',
    ('detailed', 'swap', 60, 22, 1.0): 'bef51820f2e9d77f',
    ('detailed', 'swap', 60, 22, 1.5): '2487c3cbec55896e',
}

BAR_CASES = {
    "auto": ({}, {}), "fixed": (dict(graph_fixed_scale=True, plan_down_mbps=50, plan_up_mbps=20,
                                     graph_scale_headroom=10), {}),
    "op40": (dict(graph_opacity=40), {}), "swap": (dict(swap_upload_download=True), {}),
    "split_up": (dict(graph_split_directions=True), dict(series="upload")),
    "hw": ({}, dict(is_hardware=True, hardware_color="#76B900")),
}


def _pinned_data():
    rng = random.Random(5)
    hist = [AggregatedSpeedData(upload=abs(rng.gauss(2e5, 8e4)) + (3e6 if 60 < i < 70 else 0),
                                download=abs(rng.gauss(1e6, 4e5)) + (8e6 if 100 < i < 150 else 0),
                                timestamp=T0 + timedelta(seconds=i)) for i in range(180)]
    hw = [HardwareStatSnapshot(value=30 + 20 * math.sin(i / 7) + rng.uniform(-10, 10),
                               timestamp=T0 + timedelta(seconds=i)) for i in range(180)]
    return hist, hw


def _pinned_render(style, name, w, h, dpr):
    hist, hw = _pinned_data()
    overrides, kw = BAR_CASES[name]
    r = WidgetRenderer(_cfg(graph_style=style, **overrides), I18nStrings("en_US"))
    img = QImage(round(w * dpr), round(h * dpr), QImage.Format.Format_ARGB32)
    img.setDevicePixelRatio(dpr)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    r.draw_mini_graph(p, w, h, r.config, hw if name == "hw" else hist, **kw)
    p.end()
    bits = img.constBits()
    bits.setsize(img.sizeInBytes())
    return hashlib.sha256(bytes(bits)).hexdigest()[:16]


PINNED_KEYS = [(style, name, w, h, dpr) for style in ("bars", "detailed") for name in sorted(BAR_CASES)
               for (w, h) in ((120, 40), (60, 22)) for dpr in (1.0, 1.5)]


@pytest.mark.skipif(os.environ.get("NST_PIXEL_HASH") != "1",
                    reason="exact pixel hashes are machine-specific; set NST_PIXEL_HASH=1 to run")
@pytest.mark.skipif(QT_VERSION_STR != PINNED_QT, reason=f"hashes captured on Qt {PINNED_QT}")
@pytest.mark.parametrize("style,name,w,h,dpr", PINNED_KEYS)
def test_bar_styles_pixels_are_pinned(q_app, style, name, w, h, dpr):
    assert _pinned_render(style, name, w, h, dpr) == PINNED[(style, name, w, h, dpr)]

# --- Settings ----------------------------------------------------------------------------------------

@pytest.fixture
def section(q_app):
    from netspeedtray.views.settings.pages.mini_graph_section import MiniGraphSection
    return MiniGraphSection(I18nStrings("en_US"), MagicMock())


def test_settings_offers_three_styles_in_order(section):
    names = [(section.graph_style.itemText(i), section.graph_style.itemData(i))
             for i in range(section.graph_style.count())]
    assert names == [("Trend", "trend"), ("Bars", "bars"), ("Trend + bars", "detailed")]


def test_settings_bars_grays_out_the_split_toggle_and_frees_the_position(section):
    """Bars mirrors upload and download in one graph, so separate graphs don't apply: the toggle
    grays out (its stored value kept) and the position card - grayed out by separate graphs - is back."""
    section.load_settings({"graph_enabled": True, "graph_split_directions": True, "graph_style": "trend"})
    assert section._split_card.isEnabled() and not section._position_card.isEnabled()
    section.graph_style.setCurrentIndex(section.graph_style.findData("bars"))
    assert not section._split_card.isEnabled() and section._position_card.isEnabled()
    assert section.get_settings()["graph_split_directions"] is True
    section.load_settings({"graph_enabled": True, "graph_split_directions": True, "graph_style": "bars"})
    assert not section._split_card.isEnabled() and section._position_card.isEnabled()
    section.graph_style.setCurrentIndex(section.graph_style.findData("detailed"))
    assert section._split_card.isEnabled() and not section._position_card.isEnabled()


def test_settings_graph_style_round_trip(section):
    section.load_settings({"graph_enabled": True})
    assert section.get_settings()["graph_style"] == "trend"   # the default
    section.load_settings({"graph_enabled": True, "graph_style": "trend"})
    assert section.graph_style.currentData() == "trend"
    assert section.get_settings()["graph_style"] == "trend"
    section.load_settings({"graph_enabled": True, "graph_style": "bogus"})
    assert section.get_settings()["graph_style"] == "trend"
    section.load_settings({"graph_enabled": True, "graph_style": "detailed"})
    assert section.get_settings()["graph_style"] == "detailed"
    section.load_settings({"graph_enabled": True, "graph_style": "bars"})
    assert section.get_settings()["graph_style"] == "bars"


def test_settings_graph_style_change_fires_on_change(section):
    section.load_settings({"graph_enabled": True, "graph_style": "detailed"})
    section.on_change.reset_mock()
    section.graph_style.setCurrentIndex(section.graph_style.findData("trend"))
    assert section.on_change.called


def test_settings_graph_style_grays_out_with_the_graph_off(section):
    section.load_settings({"graph_enabled": False, "graph_style": "trend"})
    assert section._style_card.isEnabled() is False
    assert section.get_settings()["graph_style"] == "trend"   # the stored choice survives
    section.enable_graph.setChecked(True)
    assert section._style_card.isEnabled() is True
