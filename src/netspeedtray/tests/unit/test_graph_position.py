"""
The mini graph beside the numbers (#691, 2.3): ``graph_position`` "behind" (the default - every widget
before 2.3) | "left" | "right".

  * the setting: a validated config key (an unknown value falls back to behind), a Settings combo that
    round-trips and grays out with the graph off or with separate graphs on;
  * the size: on a horizontal taskbar the widget grows by exactly the strip + its gap (font metrics, never
    live values), in the two-row, small (32 px), side-by-side and Auto-Cycle layouts; nothing changes
    with "behind", with the graph off, with separate graphs, or on a side taskbar (the graph stays behind);
  * the paint: the graph is drawn only in its strip, the gap away from the readout, and no text pixel
    lands in the strip; the strip counts in the content bounds; the connection rail never sits on it;
  * Lock position keeps the tray-side edge of a wider widget and still steps aside for the tray.
"""
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import numpy as np
import pytest
from PyQt6.QtCore import QRect
from PyQt6.QtGui import QColor, QImage, QPainter

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core.widget_state import AggregatedSpeedData, HardwareStatSnapshot
from netspeedtray.tests.unit import test_ram_vram_render_guard as g
from netspeedtray.utils import widget_paint
from netspeedtray.utils.widget_paint import (WidgetMetrics, font_from_config, render_widget,
                                             side_graph_geometry, side_graph_position)
from netspeedtray.utils.widget_renderer import RenderConfig, WidgetRenderer

D = constants.config.defaults
R = constants.renderer
EN = I18nStrings("en_US")
MBPS = 125_000.0
T0 = datetime(2026, 1, 1)
HIST = [AggregatedSpeedData(upload=(3.0 + 1.5 * ((i % 20) / 10 - 1)) * MBPS,
                            download=(48.0 if i >= 60 else 1.0 + (i % 7) * 3) * MBPS,
                            timestamp=T0 + timedelta(seconds=i)) for i in range(120)]
METRICS = WidgetMetrics(upload_mbps=4.2, download_mbps=48.7, cpu_usage=37.0, gpu_usage=52.0, net_history=HIST,
                        cpu_history=[HardwareStatSnapshot(20.0 + (i % 30) * 2, T0 + timedelta(seconds=i))
                                     for i in range(120)])
NET = dict(widget_display_mode="network_only")
SBS = dict(widget_display_mode="side_by_side", monitor_cpu_enabled=True, monitor_gpu_enabled=True)
CYCLE = dict(widget_display_mode="cycle", monitor_cpu_enabled=True)
# name: (overrides, taskbar thickness, small taskbar, cycle phase)
LAYOUTS = {
    "two_row_48": (NET, 48, False, "network_only"),
    "small_32": (NET, 32, True, "network_only"),
    "side_by_side": (SBS, 48, False, "network_only"),
    "cycle_network": (CYCLE, 48, False, "network_only"),
    "cycle_cpu": (CYCLE, 48, False, "cpu_only"),
}


def _cfg(**over):
    return g._config(dict(dict(graph_enabled=True), **over))


def _strip():
    """(strip, gap) as the layout measures them: the default widget font's metrics."""
    from PyQt6.QtGui import QFontMetrics
    return side_graph_geometry(QFontMetrics(font_from_config(_cfg())))


# --- The setting ---------------------------------------------------------------------------------------

def test_the_key_defaults_to_behind_and_is_validated():
    assert D.DEFAULT_CONFIG["graph_position"] == D.DEFAULT_GRAPH_POSITION == "behind"
    assert D.GRAPH_POSITION_CHOICES == ["behind", "left", "right"]
    schema = constants.config.defaults.VALIDATION_SCHEMA["graph_position"]
    assert schema["default"] == "behind" and schema["choices"] == ["behind", "left", "right"]


@pytest.mark.parametrize("bad", ["middle", "", 3, None, ["left"]])
def test_an_unknown_value_falls_back_to_behind(tmp_path, bad):
    from netspeedtray.utils.config import ConfigManager
    cm = ConfigManager(config_path=tmp_path / "c.json")
    assert cm._validate_config({"graph_position": bad})["graph_position"] == "behind"
    assert RenderConfig.from_dict(_cfg(graph_position=bad)).graph_position == "behind"


@pytest.mark.parametrize("pos", ["left", "right"])
def test_a_valid_value_is_kept(tmp_path, pos):
    from netspeedtray.utils.config import ConfigManager
    cm = ConfigManager(config_path=tmp_path / "c.json")
    assert cm._validate_config({"graph_position": pos})["graph_position"] == pos
    assert RenderConfig.from_dict(_cfg(graph_position=pos)).graph_position == pos


def test_where_the_side_graph_applies():
    rc = lambda **o: RenderConfig.from_dict(_cfg(**o))   # noqa: E731
    assert side_graph_position(rc(graph_position="left"), "horizontal") == "left"
    assert side_graph_position(rc(graph_position="right"), "horizontal") == "right"
    assert side_graph_position(rc(graph_position="behind"), "horizontal") is None
    assert side_graph_position(rc(graph_position="left", graph_enabled=False), "horizontal") is None
    assert side_graph_position(rc(graph_position="left"), "vertical") is None            # a side taskbar
    assert side_graph_position(rc(graph_position="left", graph_split_directions=True), "horizontal") is None


@pytest.fixture
def section(q_app):
    from netspeedtray.views.settings.pages.mini_graph_section import MiniGraphSection
    return MiniGraphSection(EN, MagicMock())


def test_settings_combo_round_trips(section):
    assert [section.graph_position.itemData(i) for i in range(section.graph_position.count())] == \
        ["behind", "left", "right"]
    assert [section.graph_position.itemText(i) for i in range(3)] == \
        [EN.GRAPH_POSITION_BEHIND, EN.GRAPH_POSITION_LEFT, EN.GRAPH_POSITION_RIGHT]
    section.load_settings({"graph_enabled": True})
    assert section.get_settings()["graph_position"] == "behind"
    for pos in ("left", "right", "behind"):
        section.load_settings({"graph_enabled": True, "graph_position": pos})
        assert section.get_settings()["graph_position"] == pos
    section.load_settings({"graph_enabled": True, "graph_position": "bogus"})
    assert section.get_settings()["graph_position"] == "behind"
    section.on_change.reset_mock()
    section.graph_position.setCurrentIndex(section.graph_position.findData("right"))
    assert section.on_change.called


def test_settings_combo_grays_out_with_the_graph_off_or_separate_graphs(section):
    section.load_settings({"graph_enabled": False, "graph_position": "left"})
    assert section._position_card.isEnabled() is False
    assert section.get_settings()["graph_position"] == "left"     # the stored choice survives
    section.enable_graph.setChecked(True)
    assert section._position_card.isEnabled() is True
    section.graph_split.setChecked(True)
    assert section._position_card.isEnabled() is False
    section.graph_split.setChecked(False)
    assert section._position_card.isEnabled() is True
    section.load_settings({"graph_enabled": True, "graph_split_directions": True, "graph_position": "right"})
    assert section._position_card.isEnabled() is False


# --- The size ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("pos", ["left", "right"])
@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_the_widget_grows_by_the_strip_and_its_gap(q_app, layout, pos):
    over, thickness, small, _phase = LAYOUTS[layout]
    strip, gap = _strip()
    w0, h0, nw0 = g._size(_cfg(**over), g.BOTTOM, thickness, 1.0, small)
    w, h, nw = g._size(_cfg(graph_position=pos, **over), g.BOTTOM, thickness, 1.0, small)
    assert (w, h) == (w0 + strip + gap, h0)
    assert nw == nw0                           # one network block, as the paint path's slot


def test_the_strip_comes_from_the_font_not_live_values(q_app):
    """Sized once from the line height: a bigger font, a wider strip; the readout's values never enter."""
    from PyQt6.QtGui import QFontMetrics
    small = side_graph_geometry(QFontMetrics(font_from_config(_cfg(font_size=9))))
    big = side_graph_geometry(QFontMetrics(font_from_config(_cfg(font_size=14))))
    assert big[0] > small[0] and small[1] == big[1] == R.SIDE_GRAPH_GAP_PX
    fm = QFontMetrics(font_from_config(_cfg()))
    assert small[0] == round(fm.height() * R.SIDE_GRAPH_WIDTH_LINES)


@pytest.mark.parametrize("over", [dict(graph_enabled=False), dict(graph_split_directions=True),
                                  dict(SBS, graph_enabled=False), dict(SBS, graph_split_directions=True)])
@pytest.mark.parametrize("pos", ["left", "right"])
def test_no_growth_where_the_graph_stays_behind(q_app, over, pos):
    assert g._size(_cfg(graph_position=pos, **over), g.BOTTOM, 48, 1.0, False) == \
        g._size(_cfg(**over), g.BOTTOM, 48, 1.0, False)


@pytest.mark.parametrize("thickness", [48, 32])
@pytest.mark.parametrize("pos", ["left", "right"])
def test_a_side_taskbar_keeps_the_graph_behind(q_app, monkeypatch, thickness, pos):
    assert g._size(_cfg(graph_position=pos), g.RIGHT, thickness, 1.0, False) == \
        g._size(_cfg(), g.RIGHT, thickness, 1.0, False)
    calls = _graph_calls(monkeypatch, _cfg(graph_position=pos), g.RIGHT, thickness, False, "network_only")
    w, _h, _nw = g._size(_cfg(), g.RIGHT, thickness, 1.0, False)
    assert calls and all(width == w for _x, width in calls)       # drawn behind, the full width


# --- The paint -----------------------------------------------------------------------------------------

def _graph_calls(monkeypatch, cfg, edge, thickness, small, phase, i18n=EN):
    """[(x, width)] of every mini graph the frame draws (x in widget coords)."""
    calls = []
    real = WidgetRenderer.draw_mini_graph

    def spy(self, painter, width, height, *a, **kw):
        calls.append((round(painter.worldTransform().dx()), width))
        return real(self, painter, width, height, *a, **kw)
    monkeypatch.setattr(WidgetRenderer, "draw_mini_graph", spy)
    _render(cfg, edge, thickness, small, phase, i18n=i18n)
    monkeypatch.setattr(WidgetRenderer, "draw_mini_graph", real)
    return calls


def _render(cfg, edge, thickness, small, phase, metrics=METRICS, no_graph=False, i18n=EN):
    w, h, nw = g._size(cfg, edge, thickness, 1.0, small)
    r = WidgetRenderer(cfg, i18n)
    if no_graph:
        r.draw_mini_graph = lambda *a, **kw: None
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    try:
        render_widget(p, QRect(0, 0, w, h), r, r.config, metrics,
                      layout_mode="horizontal" if edge == g.BOTTOM else "vertical",
                      cycle_mode=phase, network_width=nw, font=font_from_config(cfg))
    finally:
        p.end()
    img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    ptr = img.constBits()
    ptr.setsize(img.sizeInBytes())
    return np.frombuffer(ptr, dtype=np.uint8).reshape((h, w, 4)).copy(), r, (w, h)


def _ink_columns(arr):
    """Columns with visible ink (the widget's near-transparent hit-test background is not ink)."""
    return np.nonzero(arr[:, :, 3].max(axis=0) > 16)[0]


@pytest.mark.parametrize("pos", ["left", "right"])
@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_the_graph_is_drawn_only_in_its_strip_and_the_text_never_in_it(q_app, monkeypatch, layout, pos):
    over, thickness, small, phase = LAYOUTS[layout]
    cfg = _cfg(graph_position=pos, **over)
    strip, gap = _strip()
    calls = _graph_calls(monkeypatch, cfg, g.BOTTOM, thickness, small, phase)
    assert len(calls) == 1 and calls[0][1] == strip, calls
    gx = calls[0][0]
    full, r, (w, h) = _render(cfg, g.BOTTOM, thickness, small, phase)
    text, _r, _ = _render(cfg, g.BOTTOM, thickness, small, phase, no_graph=True)
    text_cols = _ink_columns(text)
    graph_cols = _ink_columns(np.where((np.abs(full.astype(int) - text.astype(int)) > 16).any(axis=2, keepdims=True),
                                       full, 0))
    assert graph_cols.size, "the graph drew nothing"
    assert graph_cols.min() >= gx and graph_cols.max() < gx + strip          # the graph: in its strip
    assert not ((text_cols >= gx) & (text_cols < gx + strip)).any()         # the text: never in it
    assert 0 <= gx and gx + strip <= w
    # The gap: the strip sits exactly SIDE_GRAPH_GAP_PX from the readout's measured edge.
    bounds = r.get_content_bounds()
    assert bounds.left() <= gx and bounds.right() >= gx + strip - 1      # the strip counts in the bounds
    if pos == "left":
        assert text_cols.min() >= gx + strip + gap - 1
    else:
        assert text_cols.max() <= gx - gap


@pytest.mark.parametrize("layout", ["two_row_48", "small_32", "side_by_side"])
def test_behind_is_unchanged(q_app, monkeypatch, layout):
    """The default draws the graph behind the numbers as before: across the whole widget from x 0, or
    across the network block in side-by-side (anchored with the readout)."""
    over, thickness, small, phase = LAYOUTS[layout]
    calls = _graph_calls(monkeypatch, _cfg(**over), g.BOTTOM, thickness, small, phase)
    w, _h, nw = g._size(_cfg(**over), g.BOTTOM, thickness, 1.0, small)
    if over is SBS:   # (the right-anchoring probe paints the segment once more, off screen)
        assert calls and calls[-1][1] == nw and calls[-1][0] + nw <= w
    else:
        assert calls == [(0, w)]


def test_hebrew_keeps_the_physical_side(q_app, monkeypatch):
    """The readout is never mirrored in a right-to-left language, so "left" is the left there too."""
    he = I18nStrings("he_IL")
    assert he.is_rtl is True
    monkeypatch.setattr(g, "EN", he)    # the layout measures in Hebrew too
    w, _h, _nw = g._size(_cfg(graph_position="left", **NET), g.BOTTOM, 48, 1.0, False)
    calls = _graph_calls(monkeypatch, _cfg(graph_position="left", **NET), g.BOTTOM, 48, False, "network_only", he)
    assert len(calls) == 1 and calls[0][1] == _strip()[0] and calls[0][0] < w // 2
    w, _h, _nw = g._size(_cfg(graph_position="right", **NET), g.BOTTOM, 48, 1.0, False)
    calls = _graph_calls(monkeypatch, _cfg(graph_position="right", **NET), g.BOTTOM, 48, False, "network_only", he)
    assert len(calls) == 1 and calls[0][0] > w // 2


def test_the_connection_rail_stays_off_a_left_strip(q_app):
    """"Hide arrows" + a connection mark: the rail goes in the free margin left of the numbers - after
    the strip, never on it (or, no room, dimming alone)."""
    cfg = _cfg(graph_position="left", hide_arrows=True)
    strip, _gap = _strip()
    _arr, r, _ = _render(cfg, g.BOTTOM, 48, False, "network_only",
                         metrics=replace(METRICS, conn_mark=R.CONN_MARK_LOST))
    strip_rect = r.side_graph_rect
    assert strip_rect is not None and strip_rect.width() == strip
    assert len(r.conn_mark_rects) == 1                      # there is room for it between the two
    rail = r.conn_mark_rects[0]
    assert strip_rect.right() <= rail.left() and rail.right() <= r._conn_rows.left()


# --- Lock position and the tray step-aside --------------------------------------------------------------

def test_a_locked_widget_keeps_its_tray_side_edge_when_the_graph_widens_it():
    from netspeedtray.tests.unit import test_lock_position_fixed_spot as lk
    strip, gap = 34, 4    # any extra width: the position code only reads widget.width()
    pm, state, _saved = lk._manager({"position_locked": True})
    lk._refresh(pm, lk._bottom_bar())
    spot = state["pos"]
    right = spot.x() + lk.W_WIDTH
    wider = lk.W_WIDTH + strip + gap
    pm._state.widget.width.return_value = wider
    lk._refresh(pm, lk._bottom_bar())
    assert state["pos"].x() + wider == right and state["pos"].y() == spot.y()   # grew away from the tray
    lk._refresh(pm, lk._bottom_bar(lk.WIDER_TRAY))                              # the tray grows into it
    assert state["pos"].x() + wider == 1646 - 8                                  # stepped aside, normal gap
    lk._refresh(pm, lk._bottom_bar())
    assert state["pos"].x() + wider == right                                     # and back


def test_an_unlocked_wider_widget_keeps_the_normal_gap_from_the_tray():
    from netspeedtray.tests.unit import test_lock_position_fixed_spot as lk
    pm, state, _saved = lk._manager({}, width=lk.W_WIDTH + 38)
    lk._refresh(pm, lk._bottom_bar())
    assert state["pos"].x() + lk.W_WIDTH + 38 == 1694 - 8
