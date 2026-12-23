"""High Contrast: the Monitor window's own surfaces use the contrast theme's system colors (VM
2026-12-10, F4). Before, only the frame followed a contrast theme; the shell, the tab bar and the
Overview / Network / Hardware tabs kept the light (or dark) Fluent palette - the same since 2.0. The
Connection history sheet was already right and is the reference (styles.monitor_colors uses its rule).
"""
import re
from unittest.mock import MagicMock

import pytest
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QWidget

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.constants.styles import styles as tokens
from netspeedtray.utils import styles as su
from netspeedtray.utils import taskbar_appearance as TA

HC = {"text": "#fefd01", "background": "#0a0b0c", "highlight": "#1aebfe", "highlight_text": "#000001"}
# Every Fluent surface / text token that must not survive under a contrast theme (Light and Dark).
FLUENT = [tokens.CARD_BG_LIGHT, tokens.CARD_BG_DARK, tokens.CARD_STROKE_LIGHT, tokens.CARD_STROKE_DARK,
          tokens.SUBTLE_TEXT_COLOR_LIGHT, tokens.SUBTLE_TEXT_COLOR_DARK, tokens.SUBTLE_FILL_LIGHT,
          tokens.SUBTLE_FILL_DARK]


def _window(monkeypatch, hc):
    monkeypatch.setattr(TA, "read_high_contrast_ui_colors", lambda: hc)
    # The shared NoticeLink reads the contrast theme's link colors itself (utils/components).
    links = dict(hc, link=hc["highlight"], focus=hc["highlight"]) if hc else None
    monkeypatch.setattr(TA, "read_high_contrast_link_colors", lambda: links)
    from netspeedtray.views.monitor.window import MonitorWindow
    mw = MagicMock()
    mw.config = {}
    cfg = dict(constants.config.defaults.DEFAULT_CONFIG)
    return MonitorWindow(mw, cfg, I18nStrings("en_US"))


def _sheets(w) -> str:
    return "\n".join(x.styleSheet() for x in [w, *w.findChildren(QWidget)]).lower()


def test_monitor_colors_are_the_system_colors_in_high_contrast(monkeypatch):
    monkeypatch.setattr(TA, "read_high_contrast_ui_colors", lambda: HC)
    c = su.monitor_colors()
    assert c["high_contrast"] is True
    assert (c["card_bg"], c["subtle_fill"]) == (HC["background"],) * 2
    assert (c["text_primary"], c["text_secondary"], c["card_stroke"]) == (HC["text"],) * 3
    assert (c["accent"], c["accent_text"]) == (HC["highlight"], HC["highlight_text"])
    monkeypatch.setattr(TA, "read_high_contrast_ui_colors", lambda: None)
    plain = su.monitor_colors()
    assert plain["high_contrast"] is False
    assert {k: plain[k] for k in su.semantic_colors()} == su.semantic_colors()


def test_every_tab_draws_in_the_contrast_theme(q_app, monkeypatch):
    w = _window(monkeypatch, HC)
    try:
        for i in range(len(w._descriptors)):   # build Network and Hardware too (lazy tabs)
            w._on_tab_changed(i)
        assert w.palette().color(QPalette.ColorRole.Window).name() == HC["background"]
        css = _sheets(w)
        assert HC["background"] in css and HC["text"] in css
        left = [t for t in FLUENT if t.lower() in css]
        assert left == [], left
        tabs = w._tab_bar.styleSheet().lower()   # the selected tab in Highlight, never the accent blue
        assert HC["highlight"] in tabs and su.get_accent_color().name().lower() not in tabs
        w._graph_host.ensure_loaded()   # the chart engine (built on the first chart-tab paint)
        renderer = w._graph_host.renderer
        bg = renderer.figure.patch.get_facecolor()
        assert "#%02x%02x%02x" % tuple(round(v * 255) for v in bg[:3]) == HC["background"]
        assert renderer._current_text_color == HC["text"]
    finally:
        w.close()


def test_without_high_contrast_the_fluent_palette_stays(q_app, monkeypatch):
    w = _window(monkeypatch, None)
    try:
        css = _sheets(w)
        assert HC["background"] not in css
        assert any(t.lower() in css for t in FLUENT)
    finally:
        w.close()


# --- The Monitor's sheets, the app rows, the tab states and the code-painted surfaces (review 12-10) ---

def _hc(monkeypatch, hc=HC):
    monkeypatch.setattr(TA, "read_high_contrast_ui_colors", lambda: hc)
    links = dict(hc, link=hc["highlight"], focus=hc["highlight"]) if hc else None
    monkeypatch.setattr(TA, "read_high_contrast_link_colors", lambda: links)


def _assert_contrast_sheet(dlg):
    """A Monitor sheet in a contrast theme: the dialog takes the theme's window / text colors, no
    child keeps a Fluent surface or text token, and every push button is the contrast button."""
    from PyQt6.QtWidgets import QPushButton
    own = dlg.styleSheet().lower()
    assert f"qdialog {{ background: {HC['background']}; color: {HC['text']}; }}" in own
    kids = "\n".join(x.styleSheet() for x in dlg.findChildren(QWidget)).lower()
    left = [t for t in FLUENT if t.lower() in kids]
    assert left == [], left
    for b in dlg.findChildren(QPushButton):
        css = b.styleSheet().lower()
        if css:
            assert HC["highlight"] in css and su.get_accent_color().name().lower() not in css, b.text()


def test_the_settings_flyout_follows_the_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.views.monitor.settings_flyout import MonitorSettingsFlyout
    f = qt_owned(MonitorSettingsFlyout(MagicMock(), {}, I18nStrings("en_US")))
    css = "\n".join(x.styleSheet() for x in [f, *f.findChildren(QWidget)]).lower()
    assert HC["background"] in css
    left = [t for t in FLUENT if t.lower() in css]
    assert left == [], left


def test_the_usage_history_sheet_follows_the_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.tests.unit import test_usage_history_ui_334 as UH
    monkeypatch.setattr("netspeedtray.views.monitor.usage_history_sheet.date", UH._FrozenDate)
    s = qt_owned(UH.UsageHistorySheet(UH._WS(UH._days()), {}, I18nStrings("en_US")))
    _assert_contrast_sheet(s)


def test_the_stats_detail_sheet_follows_the_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.tests.unit import test_stats_detail as SD
    subjects = [{"key": "download", "label": "Download", "unit": "Mbps", "kind": "net_down", "primary": True}]
    s = qt_owned(SD._open(SD._WS(), subjects, SD._window(), SD._cfg(), I18nStrings("en_US")))
    _assert_contrast_sheet(s)


def test_the_check_connection_sheet_follows_the_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.views.monitor import connection_check as CCV
    s = qt_owned(CCV.ConnectionCheckSheet({}, I18nStrings("en_US"), gateway_ip="192.168.1.1",
                                          autostart=False))
    _assert_contrast_sheet(s)
    assert CCV._sheet_surface() == HC["background"]   # NoticeLink measures its contrast against this


def test_app_rows_hover_focus_and_selection_are_highlight_in_a_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.views.monitor.network.app_list import AppRow
    row = qt_owned(AppRow(I18nStrings("en_US")))
    for lbl in (row._name, row._count):   # a label's own color would win over the row's states
        assert "color" not in lbl.styleSheet()
    css = row.styleSheet().lower()
    assert f"#approw:hover, #approw:focus {{ background: {HC['highlight']};" in css
    assert f"#approw:hover qlabel, #approw:focus qlabel {{ color: {HC['highlight_text']}; }}" in css
    row.set_selected(True)
    css = row.styleSheet().lower()
    assert f"#approw {{ background: {HC['highlight']};" in css
    assert css.endswith(f"#approw qlabel {{ color: {HC['highlight_text']}; }}")


def test_the_tab_bar_states_are_highlight_in_a_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.views.monitor.tab_bar import FlatTabBar
    css = FlatTabBar._hc_states(su.monitor_colors()).lower()
    assert "qtoolbutton:hover, qtoolbutton:focus, qtoolbutton:checked" in css
    assert f"background: {HC['highlight']}; color: {HC['highlight_text']};" in css
    w = _window(monkeypatch, HC)
    try:
        assert css.strip() in w._tab_bar.styleSheet().lower()
    finally:
        w.close()


def _render(widget, w, h):
    from PyQt6.QtGui import QImage
    widget.resize(w, h)
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(0)
    widget.render(img)
    return img


def test_the_empty_activity_bar_is_an_outlined_track_in_a_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.views.monitor.network.app_list import _ActivityBar
    bar = qt_owned(_ActivityBar())
    bar.set_value(0.0, False)
    img = _render(bar, 120, 8)
    assert img.pixelColor(60, 4).name() == HC["background"]   # empty inside, not a text-colored bar
    assert img.pixelColor(60, 0).name() == HC["text"]         # the outline


def test_the_sparkline_scale_rule_is_the_contrast_text(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch)
    from netspeedtray.views.monitor.overview.tiles import Sparkline
    sp = qt_owned(Sparkline("#ff0000"))
    sp.set_dual([1.0, 2.0, 1.0, 3.0], [0.5, 0.5, 0.5, 0.5], "#00ff00", scale_label="3 Mbps")
    img = _render(sp, 240, 40)
    assert img.pixelColor(200, 2).name() == HC["text"]   # the top-of-scale rule


def test_the_monitor_menus_select_in_highlight_text(q_app, monkeypatch):
    from PyQt6.QtWidgets import QMenu
    w = _window(monkeypatch, HC)
    try:
        for i in range(len(w._descriptors)):
            w._on_tab_changed(i)
        menus = w.findChildren(QMenu)
        assert len(menus) >= 2
        for m in menus:
            css = m.styleSheet().lower()
            if "item:selected" in css:
                assert f"qmenu::item:selected {{ background: {HC['highlight']}; color: {HC['highlight_text']}; }}" in css
    finally:
        w.close()


def test_light_and_dark_sheets_are_unchanged_without_a_contrast_theme(q_app, qt_owned, monkeypatch):
    _hc(monkeypatch, None)
    assert su.monitor_dialog_style() == su.dialog_style()
    for accent in (False, True):
        assert su.monitor_button_style(accent=accent) == su.button_style(accent=accent)
    from netspeedtray.views.monitor import connection_check as CCV
    from netspeedtray.views.monitor.network.app_list import AppRow
    from netspeedtray.views.monitor.tab_bar import FlatTabBar
    assert FlatTabBar._hc_states(su.monitor_colors()) == ""
    c = su.semantic_colors()
    row = qt_owned(AppRow(I18nStrings("en_US")))
    assert row._name.styleSheet() == f"color: {c['text_primary']}; background: transparent;"
    assert row._count.styleSheet() == f"color: {c['text_secondary']}; background: transparent;"
    assert HC["highlight"] not in row.styleSheet()
    assert CCV._sheet_surface() in (tokens.DIALOG_SIDEBAR_BG_DARK, tokens.DIALOG_SIDEBAR_BG_LIGHT)


def _hourly_chart(qt_owned, monkeypatch, hc):
    _hc(monkeypatch, hc)
    from netspeedtray.views.monitor.hourly_usage_chart import HourlyUsageChart
    chart = qt_owned(HourlyUsageChart(su.monitor_colors()))
    # 24 slots; hour 3 small (1/10 of the tallest) and selected, so its slot has empty space above the bar.
    chart.set_hours([(i * 3600, f"{i}:00", 100 if i == 3 else (1000 if i == 5 else None)) for i in range(24)])
    chart.select_hour(3 * 3600)
    from PyQt6.QtGui import QColor, QImage
    w, h = 480, 140
    chart.resize(w, h)
    img = QImage(w, h, QImage.Format.Format_ARGB32)
    img.fill(QColor(HC["background"]))   # the sheet's window color; the chart paints no background
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QRegion
    chart.render(img, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    plot = chart._plot()
    step = plot.width() / 24
    mid = lambda i: round(plot.left() + (i + 0.5) * step)   # noqa: E731
    return img, plot, mid


def test_the_hourly_chart_draws_in_the_contrast_theme(q_app, qt_owned, monkeypatch):
    """Bars in Highlight; the selected hour outlined in the text color, never a text-colored slot
    behind Highlight bars (the empty part of the slot stays the window color)."""
    img, plot, mid = _hourly_chart(qt_owned, monkeypatch, HC)
    above_bar = round(plot.top() + plot.height() / 3)
    assert img.pixelColor(mid(3), above_bar).name() == HC["background"]       # not a filled slot
    assert img.pixelColor(mid(3), round(plot.bottom()) - 5).name() == HC["highlight"]   # its bar
    assert img.pixelColor(mid(5), round(plot.bottom()) - 5).name() == HC["highlight"]
    assert img.pixelColor(mid(3), round(plot.top()) + 1).name() == HC["text"]   # the outline
    assert img.pixelColor(mid(4), above_bar).name() == HC["background"]


def test_the_hourly_chart_fills_the_selected_slot_without_high_contrast(q_app, qt_owned, monkeypatch):
    img, plot, mid = _hourly_chart(qt_owned, monkeypatch, None)
    c = su.monitor_colors()
    above_bar = round(plot.top() + plot.height() / 3)
    assert img.pixelColor(mid(3), above_bar).name() == QColor(c["card_stroke"]).name()
