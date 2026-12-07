"""A click on the taskbar widget never takes the keyboard from the app in front (#648).

The widget (and every "Show on all taskbars" mirror - both are set up by
``WidgetLayoutManager.setup_window_properties``) is created with ``Qt.WindowDoesNotAcceptFocus``:
natively WS_EX_NOACTIVATE, and Qt answers WM_MOUSEACTIVATE with MA_NOACTIVATE. Before #648 only
``WA_ShowWithoutActivating`` was set, which covers showing the window, never a click on it - every
click made the widget the foreground window and a game in front lost the keyboard.

Answering WM_MOUSEACTIVATE alone (without the native style) is not enough: verified live, the app in
front then loses the foreground and nothing gets it. So the native test checks the style itself.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import QWidget

from netspeedtray.views.widget.layout import WidgetLayoutManager

SRC_DIR = Path(__file__).resolve().parents[3]


def test_widget_window_never_accepts_focus(q_app):
    w = QWidget()
    try:
        WidgetLayoutManager(w).setup_window_properties()
        flags = w.windowFlags()
        assert flags & Qt.WindowType.WindowDoesNotAcceptFocus
        # The rest of the dock's window contract is unchanged.
        for f in (Qt.WindowType.FramelessWindowHint, Qt.WindowType.WindowStaysOnTopHint,
                  Qt.WindowType.Tool, Qt.WindowType.NoDropShadowWindowHint):
            assert flags & f, f
        assert w.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    finally:
        w.deleteLater()


_PROBE = r"""
import ctypes, ctypes.wintypes as wt, json, sys
from PyQt6.QtWidgets import QApplication, QWidget
app = QApplication(sys.argv)
from netspeedtray.views.widget.layout import WidgetLayoutManager

u = ctypes.windll.user32
u.SendMessageW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
u.SendMessageW.restype = ctypes.c_ssize_t
u.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
u.GetWindowLongW.restype = ctypes.c_long

w = QWidget()
WidgetLayoutManager(w).setup_window_properties()
w.setGeometry(-3000, -3000, 40, 20)   # off every screen: nothing to see, nothing to click
w.show()
for _ in range(20):
    app.processEvents()
h = int(w.winId())
ex = u.GetWindowLongW(h, -20) & 0xFFFFFFFF
lp = lambda m: (m << 16) | 1           # HTCLIENT + the mouse message
out = {"noactivate": bool(ex & 0x08000000), "topmost": bool(ex & 0x8), "toolwindow": bool(ex & 0x80),
       "left": u.SendMessageW(h, 0x0021, h, lp(0x0201)),
       "right": u.SendMessageW(h, 0x0021, h, lp(0x0204)),
       "middle": u.SendMessageW(h, 0x0021, h, lp(0x0207))}
w.hide()
print("RESULT" + json.dumps(out), flush=True)
"""


@pytest.mark.native_desktop
@pytest.mark.skipif(sys.platform != "win32", reason="needs real Win32 windows")
def test_real_widget_window_is_no_activate(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("QT_QPA_PLATFORM", "QT_QPA_FONTDIR")}
    env.update({"QT_QPA_PLATFORM": "windows", "APPDATA": str(tmp_path), "LOCALAPPDATA": str(tmp_path),
                "PYTHONPATH": str(SRC_DIR), "PYTHONIOENCODING": "utf-8"})
    proc = subprocess.run([sys.executable, "-c", _PROBE], env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=120)
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT")]
    assert lines, f"probe failed ({proc.returncode}):\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}"
    r = json.loads(lines[-1][len("RESULT"):])
    assert r["noactivate"], r                  # WS_EX_NOACTIVATE: no click / tap activates it
    assert r["topmost"] and r["toolwindow"], r  # the dock's styles are still there
    MA_NOACTIVATE = 3
    # Every button, the right one included: Qt activates the context menu's popup itself.
    assert r["left"] == r["middle"] == r["right"] == MA_NOACTIVATE, r




# --- what a click opens comes to the front ---------------------------------------------------------
# The widget never takes the foreground, and the right-click menu hands it back to the user's app when
# it closes. Verified live: without these calls the Monitor / Settings / sheets opened BEHIND that app.

import types as _types
from unittest.mock import MagicMock

from netspeedtray.utils import foreground as fg_mod
from netspeedtray.views.widget import main as wm


@pytest.fixture
def fg_spy(monkeypatch):
    """Records force_foreground(window) and foreground_next_window() calls, in order, with the opener."""
    log = []
    monkeypatch.setattr(wm, "force_foreground", lambda w: log.append(("force", w)))
    monkeypatch.setattr(wm, "foreground_next_window", lambda *a, **k: log.append(("arm",)))
    return log


class _Win:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *a, **k: self.calls.append(name) or True


def _fake_widget(**kw):
    w = _types.SimpleNamespace(logger=MagicMock(), i18n=MagicMock(), config={}, **kw)
    return w


def test_monitor_reopened_takes_the_foreground(fg_spy):
    win = _Win()
    w = _fake_widget(monitor_window=win)
    wm.NetworkSpeedWidget.open_monitor_window(w)
    assert ("force", win) in fg_spy and "show" in win.calls


def test_settings_reopened_takes_the_foreground(fg_spy):
    win = _Win()
    w = _fake_widget(settings_dialog=win, get_unified_interface_list=lambda: [],
                     _primary_interface_for_picker=lambda: None)
    wm.NetworkSpeedWidget.show_settings(w)
    assert ("force", win) in fg_spy


def _arm_then(fg_spy, monkeypatch, target, attr):
    """Patch ``target.attr`` so it records when it runs; the arm must come first."""
    monkeypatch.setattr(target, attr, lambda *a, **k: fg_spy.append(("open", attr)))


def test_usage_history_arms_before_opening(fg_spy, monkeypatch):
    from netspeedtray.views.monitor import usage_history_sheet
    _arm_then(fg_spy, monkeypatch, usage_history_sheet, "open_usage_history")
    wm.NetworkSpeedWidget.open_usage_history(_fake_widget())
    assert fg_spy == [("arm",), ("open", "open_usage_history")]


def test_connection_check_arms_before_opening(fg_spy, monkeypatch):
    from netspeedtray.views.monitor import connection_check
    _arm_then(fg_spy, monkeypatch, connection_check, "open_connection_check")
    wm.NetworkSpeedWidget.open_connection_check(_fake_widget())
    assert fg_spy == [("arm",), ("open", "open_connection_check")]


def test_support_dialog_arms_before_exec(fg_spy, monkeypatch):
    from netspeedtray.views import support_dialog

    class FakeSupport:
        def __init__(self, *a, **k):
            pass

        def exec(self):
            fg_spy.append(("open", "support"))
    monkeypatch.setattr(support_dialog, "SupportDialog", FakeSupport)
    w = _fake_widget(windowIcon=lambda: None)
    wm.NetworkSpeedWidget.show_support_dialog(w)
    assert fg_spy == [("arm",), ("open", "support")]


@pytest.mark.parametrize("method, box", [("_on_up_to_date_manual", "information"),
                                         ("_on_check_failed_manual", "warning")])
def test_manual_update_replies_arm_before_the_box(fg_spy, monkeypatch, method, box):
    monkeypatch.setattr(wm.QMessageBox, box, staticmethod(lambda *a, **k: fg_spy.append(("open", box))))
    w = _fake_widget()
    if method == "_on_check_failed_manual":
        getattr(wm.NetworkSpeedWidget, method)(w, "")
    else:
        getattr(wm.NetworkSpeedWidget, method)(w)
    assert fg_spy == [("arm",), ("open", box)]


def test_update_dialog_arms_before_exec(fg_spy, monkeypatch):
    from netspeedtray.core import update_checker
    from netspeedtray.views import update_dialog
    monkeypatch.setattr(update_checker, "offer_allowed", lambda *a, **k: True)

    class FakeUpdateDialog:
        ACTION_DISMISS, ACTION_DOWNLOAD, ACTION_SKIP = "dismiss", "download", "skip"

        def __init__(self, *a, **k):
            self.action = "dismiss"

        def exec(self):
            fg_spy.append(("open", "update"))
    monkeypatch.setattr(update_dialog, "UpdateDialog", FakeUpdateDialog)
    w = _fake_widget(_note_update_dismissed=lambda *a, **k: None)
    try:
        wm.NetworkSpeedWidget._show_update_dialog(w, "9.9.9", "https://example.invalid")
    except Exception:
        pass   # what follows a dismiss is not this test's business
    assert fg_spy[:2] == [("arm",), ("open", "update")]


def test_next_window_brings_the_next_dialog_forward_once(q_app, monkeypatch):
    from PyQt6.QtWidgets import QDialog
    calls = []
    monkeypatch.setattr(fg_mod, "force_foreground", lambda w: calls.append(w))
    first, second = QDialog(), QDialog()
    tool = QWidget(None, Qt.WindowType.Tool)
    try:
        fg_mod.foreground_next_window()
        tool.show()                     # a card / tool window is never "the window the user asked for"
        q_app.processEvents()
        assert calls == [] and fg_mod.next_window_armed()
        first.show()
        q_app.processEvents()
        assert calls == [first]
        assert not fg_mod.next_window_armed()
        second.show()                   # one-shot: nothing that shows later is pulled in front
        q_app.processEvents()
        assert calls == [first]
    finally:
        fg_mod.disarm_next_window()
        for w in (first, second, tool):
            w.hide()
            w.deleteLater()


def test_force_foreground_is_a_no_op_off_windows_or_hidden(q_app, monkeypatch):
    called = []
    monkeypatch.setattr(fg_mod.ctypes, "windll",
                        _types.SimpleNamespace(user32=_types.SimpleNamespace(
                            SetForegroundWindow=lambda h: called.append(h) or 1)))
    w = QWidget()
    try:
        assert fg_mod.force_foreground(None) is False
        assert fg_mod.force_foreground(w) is False          # hidden
        w.show()
        q_app.processEvents()
        if fg_mod.QApplication.platformName() != "windows":
            assert fg_mod.force_foreground(w) is False      # the offscreen test platform
        monkeypatch.setattr(fg_mod.QApplication, "platformName", staticmethod(lambda: "windows"))
        assert fg_mod.force_foreground(w) is True and called == [int(w.winId())]
    finally:
        w.hide()
        w.deleteLater()


# --- a pinned card closes on a click outside it --------------------------------------------------

from netspeedtray.views.widget.outside_click import OutsideClickWatch  # noqa: E402

WIDGET = (100, 1000, 200, 1040)
CARD = (80, 900, 220, 990)


def _watch(q_app, states, cursors):
    fired = []
    states, cursors = list(states), list(cursors)
    watch = OutsideClickWatch(None, lambda: [WIDGET, CARD, None], lambda: fired.append(1),
                              buttons=lambda: (lambda st: st if isinstance(st, tuple) else (st, False))(states.pop(0)),
                              cursor=lambda: cursors.pop(0))
    return watch, fired


def test_a_press_outside_closes_once(q_app):
    watch, fired = _watch(q_app, [False, False, True, True, False, True], [(500, 500)] * 3)
    watch.start()                      # reads the first state
    for _ in range(5):
        watch.poll()
    assert fired == [1]                # the press edge fired; the held button did not fire again
    assert not watch.is_active()       # stops itself


def test_presses_on_the_widget_or_the_card_do_not_close(q_app):
    watch, fired = _watch(q_app, [False, True, False, True, False],
                          [(150, 1020), (150, 950)])
    watch.start()
    for _ in range(4):
        watch.poll()
    assert fired == [] and watch.is_active()
    watch.stop()


def test_a_click_shorter_than_one_poll_still_counts(q_app):
    """Live, a 30 ms click fell between two polls: the "pressed since the last call" bit catches it."""
    watch, fired = _watch(q_app, [False, (False, True)], [(500, 500)])
    watch.start()
    watch.poll()
    assert fired == [1]


def test_a_press_just_before_the_pin_is_cleared_at_start(q_app):
    watch, fired = _watch(q_app, [(False, True), False, False], [(500, 500)])
    watch.start()                      # the pinning click's "pressed since" bit is read away here
    watch.poll()
    watch.poll()
    assert fired == []
    watch.stop()


def test_the_click_that_pinned_it_does_not_count(q_app):
    watch, fired = _watch(q_app, [True, True, True], [(500, 500)])
    watch.start()                      # the pinning press is still held
    watch.poll()
    watch.poll()
    assert fired == []
    watch.stop()


class _PinHost(QWidget):
    """Just enough of the widget for the pin <-> watch wiring."""
    logger = MagicMock()
    _sync_outside_click_watch = wm.NetworkSpeedWidget._sync_outside_click_watch
    _outside_click_excluded = wm.NetworkSpeedWidget._outside_click_excluded
    _on_click_outside_pinned_card = wm.NetworkSpeedWidget._on_click_outside_pinned_card


def test_watch_runs_exactly_while_a_card_is_pinned(q_app):
    host = _PinHost()
    try:
        host._hover_card, host._hover_card_pinned = object(), True
        host._sync_outside_click_watch()
        assert host._outside_click_watch.is_active()
        host._hover_card_pinned = False
        host._sync_outside_click_watch()
        assert not host._outside_click_watch.is_active()
        host.dismiss_hover_card = MagicMock()
        host._on_click_outside_pinned_card()          # not pinned any more: nothing to close
        host.dismiss_hover_card.assert_not_called()
        host._hover_card_pinned = True
        host._on_click_outside_pinned_card()
        host.dismiss_hover_card.assert_called_once()
    finally:
        host.deleteLater()


def test_hiding_the_card_stops_the_watch(q_app):
    host = _PinHost()
    host._hide_usage_hover_card = _types.MethodType(wm.NetworkSpeedWidget._hide_usage_hover_card, host)
    try:
        host._hover_card, host._hover_card_pinned = None, False
        card = QWidget()
        host._hover_card, host._hover_card_pinned = card, True
        host._sync_outside_click_watch()
        assert host._outside_click_watch.is_active()
        host._hide_usage_hover_card()
        assert not host._outside_click_watch.is_active()
    finally:
        host.deleteLater()


# --- a touch / pen drag that lost its capture ends ------------------------------------------------

from netspeedtray.core.input_handler import InputHandler  # noqa: E402
from netspeedtray.views.widget.main import _NativeMSG  # noqa: E402

WM_CAPTURECHANGED, WM_POINTERCAPTURECHANGED = 0x0215, 0x024C


def _native(message, hwnd, lparam):
    import ctypes
    m = _NativeMSG()
    m.message, m.hwnd, m.lParam = message, hwnd, lparam
    return m, ctypes.addressof(m)


@pytest.mark.parametrize("message, lparam, expected", [
    (WM_CAPTURECHANGED, 0x99, True),          # another window took the capture
    (WM_CAPTURECHANGED, 0x55, False),         # our own window (re-captured)
    (WM_POINTERCAPTURECHANGED, 0, True),
])
def test_native_capture_change_reaches_the_drag(message, lparam, expected):
    handler = MagicMock()
    fake = _types.SimpleNamespace(logger=MagicMock(), input_handler=handler)
    _ref, addr = _native(message, 0x55, lparam)
    assert wm.NetworkSpeedWidget.nativeEvent(fake, b"windows_generic_MSG", addr) == (False, 0)
    assert handler.on_capture_lost.called is expected


def _drag_host(monkeypatch):
    timers = []
    monkeypatch.setattr("netspeedtray.core.input_handler.QTimer.singleShot",
                        lambda ms, fn: timers.append((ms, fn)))
    h = _types.SimpleNamespace(_is_dragging=True, drag_serial=3, end_lost_drag=MagicMock())
    return h, timers


def test_lost_capture_ends_the_drag_after_the_grace(monkeypatch):
    h, timers = _drag_host(monkeypatch)
    InputHandler.on_capture_lost(h)
    assert len(timers) == 1 and timers[0][0] == wm.constants.timeouts.LOST_CAPTURE_DRAG_END_MS
    timers[0][1]()
    h.end_lost_drag.assert_called_once()


def test_a_release_or_a_new_drag_in_the_grace_is_left_alone(monkeypatch):
    h, timers = _drag_host(monkeypatch)
    InputHandler.on_capture_lost(h)
    h.drag_serial += 1                 # released, and a NEW drag started within the grace
    timers[0][1]()
    h.end_lost_drag.assert_not_called()
    h2, timers2 = _drag_host(monkeypatch)
    InputHandler.on_capture_lost(h2)
    h2._is_dragging = False            # the real release finished the drag
    timers2[0][1]()
    h2.end_lost_drag.assert_not_called()


def test_no_drag_no_timer(monkeypatch):
    h, timers = _drag_host(monkeypatch)
    h._is_dragging = False
    InputHandler.on_capture_lost(h)
    assert timers == []


def test_a_real_drag_counts_its_serial(q_app):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QMouseEvent
    widget = QWidget()
    widget._dragging = False
    widget.config = {}
    pm = MagicMock()
    pm.constrain_drag.side_effect = lambda p: p
    handler = InputHandler(widget, pm, MagicMock())
    try:
        before = handler.drag_serial
        press = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(5, 5), QPointF(5, 5),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        handler.handle_mouse_press(press)
        move = QMouseEvent(QEvent.Type.MouseMove, QPointF(60, 5), QPointF(60, 5), Qt.MouseButton.NoButton,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        handler.handle_mouse_move(move)
        assert handler._is_dragging and handler.drag_serial == before + 1
    finally:
        handler._stop_drag_watchdog()
        widget.deleteLater()
