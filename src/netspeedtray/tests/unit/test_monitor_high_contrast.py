"""High Contrast: the Monitor window's own surfaces use the contrast theme's system colors (VM
2026-12-10, F4). Before, only the frame followed a contrast theme; the shell, the tab bar and the
Overview / Network / Hardware tabs kept the light (or dark) Fluent palette - the same since 2.0. The
Connection history sheet was already right and is the reference (styles.monitor_colors uses its rule).
"""
import re
from unittest.mock import MagicMock

import pytest
from PyQt6.QtGui import QPalette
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
