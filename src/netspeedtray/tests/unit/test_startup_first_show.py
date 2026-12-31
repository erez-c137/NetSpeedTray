"""
The first show goes through the visibility gate (VM pass 4, bug 1) - and a backstop keeps a failing
gate from hiding the app for the whole session.

monitor.py used to schedule a bare ``widget.show`` 500 ms after start. With a pinned widget and no
room on the bar, the #24 yield had already decided to keep it aside, yet the bare show put it over the
Widgets button and Start for 0.4-0.5 s at every launch until the next refresh hid it again. Now the one
first-show path is __init__'s ``singleShot(0, _delayed_initial_show)``, which runs the gate.

That made the gate the only path that shows the widget, and its except can only hide: a gate raising
before its decision on every tick would leave the app with no widget (and no tray icon) all session.
``_startup_show_backstop`` shows a never-shown widget STARTUP_SHOW_BACKSTOP_MS later unless a known
reason holds it, with a WARNING naming the gate's state.
"""
import inspect
import logging
import types
from unittest.mock import MagicMock

import pytest

import monitor
from netspeedtray import constants
from netspeedtray.views.widget import main as widget_main

HWND = 0x5150
BACKSTOP_MS = constants.timeouts.STARTUP_SHOW_BACKSTOP_MS
_BOUND = ("_execute_refresh", "_delayed_initial_show", "_startup_show_backstop", "_startup_known_hold")


@pytest.fixture
def startup(monkeypatch):
    """Run the REAL first-show path (_delayed_initial_show -> the real _execute_refresh gate) on a
    stand-in widget. Timers are recorded, not fired: ``timers`` holds (ms, fn)."""
    timers = []
    monkeypatch.setattr(widget_main.QTimer, "singleShot", lambda ms, fn: timers.append((ms, fn)))
    state = {"taskbar_error": None, "taskbar_shown": True, "fullscreen": False, "zcover": 0}

    def taskbar(preferred_screen_name=None):
        if state["taskbar_error"]:
            raise state["taskbar_error"]
        return types.SimpleNamespace(hwnd=HWND)
    monkeypatch.setattr(widget_main, "get_taskbar_info", taskbar)
    monkeypatch.setattr(widget_main, "is_taskbar_visible", lambda tb, **_: state["taskbar_shown"])
    monkeypatch.setattr(widget_main, "_judge_fullscreen", lambda *a, **k: state["fullscreen"])
    monkeypatch.setattr(widget_main, "taskbar_fullscreen_cover", lambda *a, **k: state["zcover"])
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 0x77)

    def run(yielded=False, holds_first_show=False, holding_for_taskbar=False, taskbar_error=None,
            taskbar_shown=True, fullscreen=False, zcover=0, fs_taskbar=None):
        state.update(taskbar_error=taskbar_error, taskbar_shown=taskbar_shown, fullscreen=fullscreen,
                     zcover=zcover)
        w = MagicMock()
        w.config = {"preferred_monitor": None, "free_move": False, "keep_visible_fullscreen": False}
        w._is_context_menu_visible = False
        w._dragging = False
        w._taskbar_lost_count = 0
        w._ever_shown = False
        w._will_quit_app = False
        w._gate_hold = None
        w._gate_last_error = None
        w._fs_taskbar_info = fs_taskbar           # the taskbar an earlier gate run judged
        w._fs_latch = None
        w.logger = logging.getLogger("test.startup_first_show")
        shown = {"v": False}                       # __init__ leaves the widget hidden

        def set_visible(v):
            shown["v"] = v
            if v:
                w._ever_shown = True               # showEvent
        w.isVisible.side_effect = lambda: shown["v"]
        w.setVisible.side_effect = set_visible
        w.show.side_effect = lambda: set_visible(True)
        w.system_event_handler.is_fullscreen_active.return_value = fullscreen
        w.position_manager.refresh_float_state.return_value = None
        w.position_manager.holding_for_taskbar.return_value = holding_for_taskbar
        w.position_manager.is_yielding_to_apps.return_value = yielded
        w.position_manager.app_yield_holds_first_show.return_value = holds_first_show
        w.position_manager.app_yield_vetoes_show.return_value = False
        for name in _BOUND:
            setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
        w._delayed_initial_show()
        return w, shown
    run.timers = timers
    return run


def _backstops(timers):
    return [fn for ms, fn in timers if ms == BACKSTOP_MS]


def test_monitor_py_schedules_no_show_of_its_own():
    """One first-show path: __init__'s _delayed_initial_show. monitor.main shows nothing itself."""
    assert not hasattr(monitor, "_schedule_first_show")
    src = inspect.getsource(monitor.main)
    assert "widget.show" not in src
    assert not hasattr(widget_main.NetworkSpeedWidget, "show_at_startup")
    init_src = inspect.getsource(widget_main.NetworkSpeedWidget.__init__)
    assert "QTimer.singleShot(0, self._delayed_initial_show)" in init_src


@pytest.mark.parametrize("why", [dict(yielded=True), dict(holds_first_show=True),
                                 dict(holding_for_taskbar=True)])
def test_the_first_show_never_shows_a_widget_the_gate_keeps_hidden(startup, why):
    w, shown = startup(**why)
    assert shown["v"] is False
    w.show.assert_not_called()


def test_the_first_show_still_shows_a_widget_the_gate_allows_placed_first(startup):
    w, shown = startup()
    assert shown["v"] is True
    names = [c[0] for c in w.mock_calls]
    # Place, then show: the spot is computed before the window appears.
    assert names.index("position_manager.update_position") < names.index("setVisible")


# --- the startup backstop ------------------------------------------------------------------------------

def test_a_gate_that_raises_before_deciding_is_backstopped_with_a_warning(startup, caplog):
    w, shown = startup(taskbar_error=RuntimeError("taskbar lookup exploded"))
    assert shown["v"] is False                      # the gate never decided
    (backstop,) = _backstops(startup.timers)
    with caplog.at_level(logging.WARNING, logger="test.startup_first_show"):
        backstop()
    assert shown["v"] is True
    warn = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warn) == 1 and "taskbar lookup exploded" in warn[0] and "did not decide" in warn[0]
    names = [c[0] for c in w.mock_calls]
    assert names.index("position_manager.update_position") < names.index("setVisible")


@pytest.mark.parametrize("why", [dict(yielded=True), dict(holds_first_show=True),
                                 dict(holding_for_taskbar=True), dict(taskbar_shown=False),
                                 dict(fullscreen=True),
                                 # the gate failing while a fullscreen app / the yield holds live:
                                 dict(taskbar_error=RuntimeError("x"), fullscreen=True),
                                 dict(taskbar_error=RuntimeError("x"), yielded=True),
                                 # #716: the gate failing while a fullscreen app covers our bar with
                                 # the focus on another monitor - only the Z-order knows it:
                                 dict(taskbar_error=RuntimeError("x"), zcover=0xF00D,
                                      fs_taskbar=types.SimpleNamespace(hwnd=HWND))])
def test_the_backstop_never_overrides_a_known_hold_and_checks_again(startup, why):
    w, shown = startup(**why)
    (backstop,) = _backstops(startup.timers)
    startup.timers.clear()
    backstop()
    assert shown["v"] is False
    assert len(_backstops(startup.timers)) == 1      # re-armed until the widget has shown once


def test_the_backstop_stands_down_once_the_widget_has_shown(startup):
    w, shown = startup()
    assert shown["v"] is True
    w.setVisible(False)                              # hidden later by the gate, after a real show
    (backstop,) = _backstops(startup.timers)
    startup.timers.clear()
    backstop()
    assert shown["v"] is False and _backstops(startup.timers) == []


def test_show_event_marks_the_widget_shown_and_gives_a_waiting_notice_its_moment(qtbot):
    """A first-run tip / what's new deferred while the widget is hidden (the yield, a fullscreen app)
    gets its moment on the widget's first real show, the backstop's included."""
    from PyQt6.QtGui import QShowEvent
    from PyQt6.QtWidgets import QWidget
    W = widget_main.NetworkSpeedWidget
    w = W.__new__(W)
    QWidget.__init__(w)
    w.logger = MagicMock()
    w._startup_notices = MagicMock()
    w._arm_shutdown_channel = lambda create=True: None
    w._ever_shown = False
    w.showEvent(QShowEvent())
    assert w._ever_shown is True
    w._startup_notices.on_widget_shown.assert_called_once_with()


# --- a second launch (#234) keeps bringing the widget back, but not over the yield's hold ---------------

def _second_launch_widget(holds_first_show):
    w = MagicMock()
    w.config = {"keep_visible_fullscreen": False}
    shown = {"v": False}
    w.isVisible.side_effect = lambda: shown["v"]
    w.setVisible.side_effect = lambda v: shown.update(v=v)
    w._stand_down_app_yield.return_value = False
    w.system_event_handler.is_fullscreen_active.return_value = False
    w._is_off_screen.return_value = False
    w.position_manager.is_yielding_to_apps.return_value = False
    w.position_manager.app_yield_holds_first_show.return_value = holds_first_show
    w.position_manager.is_buried_behind_taskbar.return_value = False
    return w, shown


def test_a_second_launch_still_brings_a_hidden_widget_back(monkeypatch):
    monkeypatch.setattr(widget_main.QTimer, "singleShot", lambda ms, fn: None)
    w, shown = _second_launch_widget(holds_first_show=False)
    widget_main.NetworkSpeedWidget.show_from_second_launch(w)
    assert shown["v"] is True


def test_a_second_launch_while_starting_waits_for_the_yields_first_reading(monkeypatch):
    refreshes = []
    monkeypatch.setattr(widget_main.QTimer, "singleShot", lambda ms, fn: refreshes.append(fn))
    w, shown = _second_launch_widget(holds_first_show=True)
    widget_main.NetworkSpeedWidget.show_from_second_launch(w)
    assert shown["v"] is False
    assert refreshes == [w._execute_refresh]      # the gate shows it once the reading lands
