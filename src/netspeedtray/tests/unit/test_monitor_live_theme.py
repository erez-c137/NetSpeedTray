"""A live Windows theme switch re-themes the WHOLE Monitor window (2.3.0 VM pass).

Before: switching Windows app mode dark -> light with the Monitor open left it half-themed - dark
cards and backgrounds, light bar tracks, a white graph rule, a near-black "Internet:" label - until
the window was closed and reopened. Every Monitor surface computes its colors once, at construction;
only a few followed Qt's own palette. Now one entry point (MonitorWindow.on_system_theme_changed,
reached by Qt's theme events, colorSchemeChanged and the widget's theme_changed) re-makes the shell,
the tab bar, every built tab and the graph engine, and closes what floats over the window.
"""
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtGui import QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QWidget

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.constants.styles import styles as tokens
from netspeedtray.utils import styles as su
from netspeedtray.utils import taskbar_appearance as TA

HC = {"text": "#fefd01", "background": "#0a0b0c", "highlight": "#1aebfe", "highlight_text": "#000001"}
DARK = [tokens.CARD_BG_DARK, tokens.CARD_STROKE_DARK, tokens.SUBTLE_FILL_DARK, tokens.SUBTLE_TEXT_COLOR_DARK]
LIGHT = [tokens.CARD_BG_LIGHT, tokens.CARD_STROKE_LIGHT, tokens.SUBTLE_FILL_LIGHT, tokens.SUBTLE_TEXT_COLOR_LIGHT]
FLUENT = DARK + LIGHT
_THEME_CHANGE = 210   # QEvent::ThemeChange


def _theme(monkeypatch, dark: bool, hc=None):
    monkeypatch.setattr(su, "is_dark_mode", lambda: dark)
    monkeypatch.setattr(TA, "read_high_contrast_ui_colors", lambda: hc)
    links = dict(hc, link=hc["highlight"], focus=hc["highlight"]) if hc else None
    monkeypatch.setattr(TA, "read_high_contrast_link_colors", lambda: links)


def _window():
    from netspeedtray.views.monitor.window import MonitorWindow
    mw = MagicMock()
    mw.config = {}
    return MonitorWindow(mw, dict(constants.config.defaults.DEFAULT_CONFIG), I18nStrings("en_US"))


def _build_all(w):
    for i in range(len(w._descriptors)):   # Network and Hardware are lazy: build them too
        w._on_tab_changed(i)
    w._on_tab_changed(0)


def _parked(x, parked) -> bool:
    while x is not None:   # by parent chain: isAncestorOf stops at a window (a page's QMenu)
        if any(p is x for p in parked):
            return True
        x = x.parentWidget()
    return False


def _live(w):
    """The window and every live descendant - not the pages a re-theme parked for deletion."""
    parked = list(getattr(w, "_retired_pages", []))
    return [x for x in [w, *w.findChildren(QWidget)] if not _parked(x, parked)]


def _css(w) -> str:
    return "\n".join(x.styleSheet() for x in _live(w)).lower()


def _tokens_in(css: str, toks) -> set:
    return {t.lower() for t in toks if t.lower() in css}


def _flip(w):
    """What Windows' broadcast does to the window: Qt's ThemeChange, then let the debounce run."""
    QCoreApplication.sendEvent(w, QEvent(QEvent.Type(_THEME_CHANGE)))
    QTest.qWait(200)


def _graph_bg(w) -> str:
    w._ensure_graph_host().ensure_loaded()
    bg = w._graph_host.renderer.figure.patch.get_facecolor()
    return "#%02x%02x%02x" % tuple(round(v * 255) for v in bg[:3])


@pytest.mark.parametrize("start_dark", [True, False], ids=["dark_to_light", "light_to_dark"])
def test_a_live_dark_light_switch_rethemes_every_tab(q_app, monkeypatch, start_dark):
    # The reference: a Monitor opened fresh in the target theme (what closing + reopening gave).
    _theme(monkeypatch, not start_dark)
    fresh = _window()
    try:
        _build_all(fresh)
        want_css = _css(fresh)
        want_bg = _graph_bg(fresh)
    finally:
        fresh.close()
    old, new = (DARK, LIGHT) if start_dark else (LIGHT, DARK)
    allowed_old = _tokens_in(want_css, old)   # tokens a fresh window legitimately uses in this theme

    _theme(monkeypatch, start_dark)
    w = _window()
    try:
        _build_all(w)
        assert _tokens_in(_css(w), old) - allowed_old   # built in the start theme
        _theme(monkeypatch, not start_dark)
        _flip(w)
        css = _css(w)
        _build_all(w)   # the other tabs rebuild lazily, in the new theme
        css += _css(w)
        stale = _tokens_in(css, old) - allowed_old
        assert stale == set(), stale
        assert _tokens_in(css, new)
        target = tokens.CARD_BG_DARK if not start_dark else tokens.CARD_BG_LIGHT
        assert w.palette().color(QPalette.ColorRole.Window).name().lower() == target.lower()
        assert _graph_bg(w) == want_bg
        assert w._tab_bar.styleSheet().lower().count(su.monitor_colors()["text_secondary"].lower())
    finally:
        w.close()


def test_high_contrast_on_and_off_live(q_app, monkeypatch):
    _theme(monkeypatch, True)
    w = _window()
    try:
        _build_all(w)
        _theme(monkeypatch, True, HC)
        _flip(w)
        _build_all(w)
        css = _css(w)
        assert HC["background"] in css and HC["text"] in css
        left = _tokens_in(css, FLUENT)
        assert left == set(), left
        assert w.palette().color(QPalette.ColorRole.Window).name() == HC["background"]
        _theme(monkeypatch, True, None)   # and back off
        _flip(w)
        _build_all(w)
        css = _css(w)
        assert HC["background"] not in css
        assert _tokens_in(css, DARK)
    finally:
        w.close()


def test_no_theme_change_rebuilds_nothing(q_app, monkeypatch):
    """Qt sends theme/palette events for other reasons too: with the colors unchanged it is a no-op."""
    _theme(monkeypatch, True)
    w = _window()
    try:
        page = w._descriptors[0].page
        _flip(w)
        assert w._descriptors[0].page is page
        assert w._retired_pages == []
    finally:
        w.close()


def test_open_sheets_and_the_settings_flyout_close(q_app, monkeypatch):
    """Built in the old theme, they close as Esc would; the next open builds them in the new one."""
    _theme(monkeypatch, True)
    w = _window()
    try:
        sheet = QDialog(w)
        sheet.show()
        w._open_settings_flyout()
        fly = w._settings_flyout
        assert fly is not None and fly.isVisible()
        _theme(monkeypatch, False)
        _flip(w)
        assert not sheet.isVisible()
        assert w._settings_flyout is None
        unrelated = QDialog()   # not the Monitor's: left alone
        unrelated.show()
        _theme(monkeypatch, True)
        _flip(w)
        assert unrelated.isVisible()
        unrelated.close()
    finally:
        w.close()


def test_the_widget_theme_signal_reaches_the_monitor(q_app, monkeypatch):
    """NetworkSpeedWidget._on_theme_changed (the Windows-mode / High Contrast path) forwards to the
    Monitor's one entry point."""
    from netspeedtray.views.widget.main import NetworkSpeedWidget
    fake = MagicMock()
    fake.monitor_window = MagicMock()
    fake.settings_dialog = None
    NetworkSpeedWidget._on_theme_changed(fake)
    fake.monitor_window.on_system_theme_changed.assert_called_once()


def test_the_support_card_is_rebuilt_in_the_new_theme(q_app, monkeypatch):
    from netspeedtray.views.monitor import support_card as SC
    _theme(monkeypatch, True)
    monkeypatch.setattr(SC, "should_offer", lambda *_a, **_k: True)
    monkeypatch.setattr(SC.logic, "installed_from_store", lambda: False)
    monkeypatch.setattr("netspeedtray.views.widget.startup_notices.take_moment", lambda *_a, **_k: None)
    w = _window()
    try:
        prompt = w._support_prompt
        old = prompt.card
        assert old is not None
        _theme(monkeypatch, False)
        _flip(w)
        assert prompt.card is not None and prompt.card is not old
        assert tokens.SUBTLE_FILL_LIGHT.lower() in prompt.card.styleSheet().lower()
        assert prompt.host.layout().indexOf(prompt.card) >= 0
    finally:
        w.close()
