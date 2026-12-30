"""
The first show goes through the visibility gate (VM pass 4, bug 1).

monitor.py used to schedule a bare ``widget.show`` 500 ms after start. With a pinned widget and no
room on the bar, the #24 yield had already decided to keep it aside, yet the bare show put it over the
Widgets button and Start for 0.4-0.5 s at every launch until the next refresh hid it again. The
startup path now schedules ``show_at_startup``, which runs the gate - so nothing shows a widget the
gate wants hidden, and a widget it may show still appears at the same moment.
"""
import types
from unittest.mock import MagicMock

import pytest

import monitor
from netspeedtray.views.widget import main as widget_main

HWND = 0x5150


@pytest.fixture
def startup(monkeypatch):
    """Run the REAL startup scheduling (monitor._schedule_first_show) against a widget whose gate is
    the real _execute_refresh, with the timer fired at once."""
    monkeypatch.setattr(monitor.QTimer, "singleShot", lambda ms, fn: fn())
    monkeypatch.setattr(widget_main, "get_taskbar_info",
                        lambda preferred_screen_name=None: types.SimpleNamespace(hwnd=HWND))
    monkeypatch.setattr(widget_main, "is_taskbar_visible", lambda tb, **_: True)
    monkeypatch.setattr(widget_main, "_judge_fullscreen", lambda *a, **k: False)
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 0x77)

    def run(yielded=False, holds_first_show=False, holding_for_taskbar=False):
        w = MagicMock()
        w.config = {"preferred_monitor": None, "free_move": False, "keep_visible_fullscreen": False}
        w._is_context_menu_visible = False
        w._dragging = False
        w._taskbar_lost_count = 0
        shown = {"v": False}                       # __init__ leaves the widget hidden
        w.isVisible.side_effect = lambda: shown["v"]
        w.setVisible.side_effect = lambda v: shown.update(v=v)
        w.show.side_effect = lambda: shown.update(v=True)
        w.position_manager.refresh_float_state.return_value = None
        w.position_manager.holding_for_taskbar.return_value = holding_for_taskbar
        w.position_manager.is_yielding_to_apps.return_value = yielded
        w.position_manager.app_yield_holds_first_show.return_value = holds_first_show
        w.position_manager.app_yield_vetoes_show.return_value = False
        for name in ("show_at_startup", "_execute_refresh"):
            setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
        monitor._schedule_first_show(w)
        return w, shown["v"]
    return run


@pytest.mark.parametrize("why", [dict(yielded=True), dict(holds_first_show=True),
                                 dict(holding_for_taskbar=True)])
def test_the_first_show_never_shows_a_widget_the_gate_keeps_hidden(startup, why):
    w, visible = startup(**why)
    assert visible is False
    w.show.assert_not_called()


def test_the_first_show_still_shows_a_widget_the_gate_allows_placed_first(startup):
    w, visible = startup()
    assert visible is True
    names = [c[0] for c in w.mock_calls]
    # Place, then show: the spot is computed before the window appears.
    assert names.index("position_manager.update_position") < names.index("setVisible")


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
