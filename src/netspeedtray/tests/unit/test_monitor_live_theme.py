"""A live Windows theme switch re-themes the WHOLE Monitor window (2.3.0 VM pass).

Before: switching Windows app mode dark -> light with the Monitor open left it half-themed - dark
cards and backgrounds, light bar tracks, a white graph rule, a near-black "Internet:" label - until
the window was closed and reopened. Every Monitor surface computes its colors once, at construction;
only a few followed Qt's own palette. Now one entry point (MonitorWindow.on_system_theme_changed,
reached by Qt's theme events, colorSchemeChanged and the widget's theme_changed) re-makes the shell,
the tab bar and every built tab, and re-themes the graph engine in place. It never runs under an open
sheet, popup or native dialog (it waits for it to close), keeps what the user set up, and never deletes
a retired page from inside a nested event loop.
"""
from unittest.mock import MagicMock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QEventLoop, QThread, QTimer
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QSplitter, QWidget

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
    mw.get_unified_interface_list.return_value = ["Ethernet", "Wi-Fi"]
    mw.session_start_time = None   # the graph engine then uses now()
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


def _settle(w, timeout_ms=10000):
    """Until the re-theme ran (or was deferred) - a condition, not a fixed sleep (a cold matplotlib
    load can take a while)."""
    for _ in range(timeout_ms // 10):
        if not w._retheme_timer.isActive() or getattr(w, "_retheme_pending", False):
            break
        QTest.qWait(10)
    sweep = getattr(w, "_sweep_timer", None)
    for _ in range(100):   # the parked pages' prompt sweep (a 0 ms timer)
        if sweep is None or not sweep.isActive():
            break
        QTest.qWait(10)
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def _flip(w):
    """What Windows' broadcast does to the window: Qt's ThemeChange, then let the debounce run."""
    QCoreApplication.sendEvent(w, QEvent(QEvent.Type(_THEME_CHANGE)))
    _settle(w)


def _count_rebuilds(monkeypatch):
    from netspeedtray.views.monitor.window import MonitorWindow
    calls = []
    orig = MonitorWindow._rebuild_pages

    def spy(self):
        calls.append(self)
        return orig(self)
    monkeypatch.setattr(MonitorWindow, "_rebuild_pages", spy)
    return calls


def _graph_split(page) -> QSplitter:
    """The tab's graph/list splitter (the vertical one)."""
    from PyQt6.QtCore import Qt
    return next(x for x in page.findChildren(QSplitter) if x.orientation() == Qt.Orientation.Vertical)


def _wait_for(cond, timeout_ms=5000) -> bool:
    for _ in range(timeout_ms // 10):
        if cond():
            return True
        QTest.qWait(10)
    return cond()


def _graph_bg(w) -> str:
    w._ensure_graph_host().ensure_loaded()
    bg = w._graph_host.renderer.figure.patch.get_facecolor()
    return "#%02x%02x%02x" % tuple(round(v * 255) for v in bg[:3])


def _hover_css(w) -> str:
    """The graph's hover readout (styled once at attach - it must follow a theme change too)."""
    w._ensure_graph_host().ensure_loaded()
    return w._graph_host._hover._label.styleSheet()


@pytest.mark.parametrize("start_dark", [True, False], ids=["dark_to_light", "light_to_dark"])
def test_a_live_dark_light_switch_rethemes_every_tab(q_app, monkeypatch, start_dark):
    # The reference: a Monitor opened fresh in the target theme (what closing + reopening gave).
    _theme(monkeypatch, not start_dark)
    fresh = _window()
    try:
        _build_all(fresh)
        want_css = _css(fresh)
        want_bg = _graph_bg(fresh)
        want_hover = _hover_css(fresh)
    finally:
        fresh.close()
    old, new = (DARK, LIGHT) if start_dark else (LIGHT, DARK)
    allowed_old = _tokens_in(want_css, old)   # tokens a fresh window legitimately uses in this theme

    _theme(monkeypatch, start_dark)
    w = _window()
    try:
        _build_all(w)
        assert _tokens_in(_css(w), old) - allowed_old   # built in the start theme
        assert _hover_css(w) != want_hover               # the graph engine loaded in the start theme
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
        assert _hover_css(w) == want_hover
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


def test_an_accent_change_waits_for_an_open_sheet_then_rebuilds_once(q_app, monkeypatch):
    """Auto accent + a wallpaper slideshow changes the accent often: an open sheet (a running Check
    connection) must never be closed or rebuilt under the user. The re-theme waits for it."""
    _theme(monkeypatch, True)
    monkeypatch.setattr(su, "get_accent_color", lambda: QColor("#0078d4"))
    calls = _count_rebuilds(monkeypatch)
    w = _window()
    try:
        page = w._descriptors[0].page
        sheet = QDialog(w)
        sheet.show()
        monkeypatch.setattr(su, "get_accent_color", lambda: QColor("#d40078"))
        _flip(w)
        QTest.qWait(700)   # past a retry
        assert sheet.isVisible()
        assert w._descriptors[0].page is page and calls == []
        assert w._retheme_pending
        sheet.close()
        assert _wait_for(lambda: len(calls) == 1)
        assert w._descriptors[0].page is not page
        QTest.qWait(700)
        assert len(calls) == 1 and not w._retheme_pending
    finally:
        w.close()


def test_the_settings_flyout_defers_and_is_rebuilt_after(q_app, monkeypatch):
    _theme(monkeypatch, True)
    calls = _count_rebuilds(monkeypatch)
    w = _window()
    try:
        w._open_settings_flyout()
        fly = w._settings_flyout
        assert fly.isVisible()
        _theme(monkeypatch, False)
        _flip(w)
        assert calls == [] and fly.isVisible() and w._settings_flyout is fly
        fly.hide()
        assert _wait_for(lambda: len(calls) == 1)
        assert w._settings_flyout is None   # the next open builds it in the new theme
    finally:
        w.close()


def test_a_native_dialog_over_the_window_defers(q_app, monkeypatch):
    """The Export save dialog is native: Qt sees no modal widget, but Windows disables the owner
    (_native_window_disabled reads IsWindowEnabled; the test platform has no real HWND)."""
    _theme(monkeypatch, True)
    calls = _count_rebuilds(monkeypatch)
    w = _window()
    disabled = [True]
    monkeypatch.setattr(w, "_native_window_disabled", lambda: disabled[0])
    try:
        _theme(monkeypatch, False)
        _flip(w)
        QTest.qWait(600)
        assert calls == [] and w._retheme_pending
        disabled[0] = False
        assert _wait_for(lambda: len(calls) == 1)
    finally:
        w.close()


def test_what_the_user_set_up_survives_a_rebuild(q_app, monkeypatch):
    from netspeedtray.tests.unit.test_monitor_network_detail import _payload
    _theme(monkeypatch, True)
    w = _window()
    w.resize(700, 450)   # short enough that the Overview scrolls
    w.show()
    QTest.qWait(50)
    try:
        ov = w._descriptors[0].page
        sb = ov._scroll.verticalScrollBar()
        assert _wait_for(lambda: sb.maximum() > 40)
        sb.setValue(40)
        _build_all(w)
        net, hw = w._descriptors[1].page, w._descriptors[2].page
        host = w._graph_host
        net._header._select_iface("Ethernet", "Ethernet")
        host.set_live(False)
        _graph_split(net).setSizes([250, 150])
        split = _graph_split(net).sizes()
        net._on_payload(_payload())
        net._app_list._on_row_clicked("chrome.exe")
        assert not net._detail.isHidden()
        hw._cpu_gpu.setValue("gpu")
        assert hw._toggle_role == "gpu"
        w._on_tab_changed(0)

        _theme(monkeypatch, False)
        _flip(w)
        ov2 = w._descriptors[0].page
        assert ov2 is not ov
        assert _wait_for(lambda: ov2._scroll.verticalScrollBar().value() == 40)
        assert w._graph_host is host   # the engine is kept: period, filter and Live/Paused with it
        assert host.interface_filter == "Ethernet" and host.is_live is False
        w._on_tab_changed(1)            # rebuilt lazily, with its state
        net2 = w._descriptors[1].page
        assert net2 is not net
        assert net2._header._iface_value == "Ethernet"
        assert _graph_split(net2).sizes() == split
        net2._on_payload(_payload())    # the feed lists the app again: its detail reopens
        assert net2._app_list.selected_key() == "chrome.exe" and not net2._detail.isHidden()
        w._on_tab_changed(2)
        hw2 = w._descriptors[2].page
        assert hw2 is not hw and hw2._toggle_role == "gpu" and hw2._cpu_gpu.value() == "gpu"
    finally:
        w.close()


def test_a_second_flip_inside_a_nested_loop_deletes_no_page(q_app, monkeypatch):
    """Overview Export -> a native save dialog runs a loop while the page's frame is on the stack;
    two theme changes inside it must not delete that page."""
    _theme(monkeypatch, True)
    w = _window()
    w.show()
    QTest.qWait(50)
    page = w._descriptors[0].page
    seen = {}

    def nested():
        loop = QEventLoop()

        def flip_to(dark):
            _theme(monkeypatch, dark)
            QCoreApplication.sendEvent(w, QEvent(QEvent.Type(_THEME_CHANGE)))
        QTimer.singleShot(10, lambda: flip_to(False))
        QTimer.singleShot(300, lambda: flip_to(True))
        QTimer.singleShot(700, loop.quit)
        loop.exec()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        seen["deleted"] = sip.isdeleted(page)
        seen["parked"] = len(w._retired_pages)
    try:
        QTimer.singleShot(0, nested)
        assert _wait_for(lambda: "deleted" in seen, 5000)
        assert seen["deleted"] is False and seen["parked"] == 2
        assert _wait_for(lambda: w._retired_pages == [])   # back in the main loop: swept
    finally:
        w.close()


def test_retired_pages_are_swept_promptly(q_app, monkeypatch):
    _theme(monkeypatch, True)
    w = _window()
    w.show()
    QTest.qWait(50)
    try:
        page = w._descriptors[0].page
        _theme(monkeypatch, False)
        _flip(w)
        assert _wait_for(lambda: w._retired_pages == [])
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        assert sip.isdeleted(page)
    finally:
        w.close()


def test_retired_pages_are_quiet_on_a_shown_window(q_app, monkeypatch):
    from netspeedtray.views.monitor.window import MonitorWindow
    monkeypatch.setattr(MonitorWindow, "_sweep_retired", lambda self: None)   # keep them to inspect
    _theme(monkeypatch, True)
    w = _window()
    w.show()
    QTest.qWait(50)
    try:
        _build_all(w)
        w._on_tab_changed(1)
        old_toggle = w._descriptors[1].page._header._live
        _theme(monkeypatch, False)
        _flip(w)
        QTest.qWait(300)
        assert len(w._retired_pages) == 3
        before = old_toggle.text()
        w._graph_host.set_live(False)   # the shared host lives on: a retired pill no longer follows it
        assert old_toggle.text() == before
        for page in w._retired_pages:
            active = [t for t in page.findChildren(QTimer) if t.isActive()]
            running = [t for t in page.findChildren(QThread) if t.isRunning()]
            assert active == [] and running == [], (type(page).__name__, active, running)
            assert not page.isVisible()
    finally:
        w.close()


def test_a_restored_selection_settles_on_the_first_payload(q_app, monkeypatch):
    """Rebuilt with an app's detail open: if the next list lacks that app, the selection is dropped -
    it must not jump back later, after the user picked another app."""
    from netspeedtray.tests.unit.test_monitor_network_detail import _payload
    _theme(monkeypatch, True)
    w = _window()
    w.show()
    QTest.qWait(50)
    try:
        w._on_tab_changed(1)
        net = w._descriptors[1].page
        net._on_payload(_payload())
        net._app_list._on_row_clicked("chrome.exe")   # a click
        _theme(monkeypatch, False)
        _flip(w)
        net2 = w._descriptors[1].page
        assert net2 is not net
        net2._on_payload(_payload(include_chrome=False))   # chrome is gone from the next list
        assert net2._app_list.selected_key() is None and net2._detail.isHidden()
        net2._app_list._on_row_clicked("svchost.exe")      # the user clicks another app
        net2._on_payload(_payload())                        # chrome comes back
        assert net2._app_list.selected_key() == "svchost.exe"
    finally:
        w.close()


def test_close_while_a_retheme_is_pending(q_app, monkeypatch):
    _theme(monkeypatch, True)
    calls = _count_rebuilds(monkeypatch)
    w = _window()
    w.show()
    QTest.qWait(50)
    _theme(monkeypatch, False)
    w.on_system_theme_changed()
    w.close()
    QTest.qWait(300)
    assert calls == []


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


def _flip_on_overview(w, monkeypatch, dark):
    """A theme change while Overview shows, on a SHOWN window: only then does the page stack bring an
    old chart tab up for a moment as it swaps pages. Returns the old chart tabs that were shown."""
    shown = []
    for d in w._descriptors[1:]:
        if d.page is not None:
            page, real = d.page, d.page.showEvent
            monkeypatch.setattr(page, "showEvent", lambda e, p=page, r=real: (shown.append(p), r(e)))
    _theme(monkeypatch, dark)
    w._retheme()
    QTest.qWait(50)   # the retired pages are deleted
    return shown


def test_a_theme_change_on_overview_keeps_the_charts(q_app, monkeypatch):
    """The old chart tab was shown while it was being replaced, took the shared canvas back and was
    deleted with it: every chart stayed empty until the Monitor was reopened."""
    _theme(monkeypatch, True)
    w = _window()
    try:
        w.show()
        w.select_tab("network")
        assert _wait_for(lambda: w._graph_host._loaded)
        w.select_tab("overview")
        shown = _flip_on_overview(w, monkeypatch, False)
        canvas = w._graph_host.renderer.canvas
        assert not shown and not sip.isdeleted(canvas)
        assert w._stack.count() == len(w._descriptors) and w._stack.currentIndex() == 0
        w.select_tab("network")
        slot = w._descriptors[1].page._plot_slot
        assert slot.layout().count() == 1 and canvas.parentWidget() is slot
    finally:
        w.close()
