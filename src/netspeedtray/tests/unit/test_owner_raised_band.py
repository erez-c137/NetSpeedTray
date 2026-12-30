"""
The taskbar owner across raised Z-bands (VM pass 4, bug 2).

Auto-hide on, Start opened and closed: Windows can leave the bar in Z-band 6. The ride-in then
dropped the widget's owner (release_owner_for_show, #624) and nothing could put it back - Windows
refuses an owner in another band without an error (a band-1 window set to a band-6 owner keeps
owner 0, last error 0: local probe 2026-12-30), and the unowned band-6 window dropped out of
EnumWindows, so --shutdown, the second launch and Setup's graceful close could not find it.

* the owner is never dropped while the bar or the widget is in a raised band;
* a refused owner set is not counted as a dock (no HWND_TOPMOST seat on every tick) and is retried;
* a hidden docked widget gets its owner back on every refresh tick, not only after a ride's hide.
"""
import logging
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from netspeedtray.core import position_manager as pm_mod
from netspeedtray.core.position_manager import PositionManager, WindowState
from netspeedtray.views.widget import main as widget_main
from netspeedtray.views.widget.mirror import MirrorWidget
from netspeedtray.views.widget import mirror as mirror_mod

TB = 0xABC
W = 0x1000


def _pm(visible=False):
    widget = MagicMock()
    widget.winId.return_value = W
    widget.effectiveWinId.return_value = W
    widget.isVisible.return_value = visible
    return PositionManager(WindowState(config={}, widget=widget, taskbar_info=SimpleNamespace(hwnd=TB)))


def _field(owner):
    """The owner field as Windows keeps it; ``refuse`` makes every non-zero set a silent no-op."""
    f = {"v": owner, "refuse": False}

    def set_(h, i, v):
        if v == 0 or not f["refuse"]:
            f["v"] = v
    return f, (lambda h, i: f["v"]), set_


@pytest.mark.parametrize("bands, dropped", [
    ({}, True),                       # API missing / failed: the #624 drop, as before
    ({W: 1, TB: 1}, True),            # the desktop band: drop, so the show never waits on Explorer
    ({W: 1, TB: 6}, False),           # the bar left in band 6 after Start
    ({W: 6, TB: 6}, False),           # the widget went along with it
])
def test_release_owner_for_show_keeps_the_owner_in_a_raised_band(bands, dropped):
    f, get, set_ = _field(TB)
    with patch.object(pm_mod, "_GetWindowLongPtr", side_effect=get), \
            patch.object(pm_mod, "_SetWindowLongPtr", side_effect=set_), \
            patch.object(pm_mod, "_window_band", side_effect=lambda h: bands.get(h)):
        _pm().release_owner_for_show()
    assert (f["v"] == 0) is dropped


def test_a_refused_owner_set_is_not_a_dock_and_is_retried(caplog):
    f, get, set_ = _field(0)
    f["refuse"] = True
    pm = _pm(visible=True)
    with patch.object(pm_mod, "win32gui") as win32, \
            patch.object(pm_mod, "_GetWindowLongPtr", side_effect=get), \
            patch.object(pm_mod, "_SetWindowLongPtr", side_effect=set_) as set_owner, \
            patch.object(pm_mod, "_window_band", side_effect=lambda h: {W: 1, TB: 6}[h]):
        win32.IsWindow.return_value = True
        with caplog.at_level(logging.INFO, logger=pm_mod.logger.name):
            assert pm._ensure_taskbar_owner(W) is False
            pm.ensure_topmost()
            pm.ensure_topmost()
        win32.SetWindowPos.assert_not_called()          # no topmost seat for a dock that did not happen
        assert set_owner.call_count == 3                 # tried again on every call
        refused = [r for r in caplog.records if "refused" in r.getMessage()]
        assert len(refused) == 1 and "Z-band 1" in refused[0].getMessage()
        f["refuse"] = False                              # the bar is back in band 1
        pm.ensure_topmost()
        assert f["v"] == TB
        assert win32.SetWindowPos.call_count == 1        # the one seat, now that it is docked


# --- the refresh tick ------------------------------------------------------------------------------

@pytest.fixture
def tick(monkeypatch):
    monkeypatch.setattr(widget_main, "get_taskbar_info",
                        lambda preferred_screen_name=None: types.SimpleNamespace(hwnd=TB))
    monkeypatch.setattr(widget_main, "is_taskbar_visible", lambda tb, **_: True)
    monkeypatch.setattr(widget_main, "_judge_fullscreen", lambda *a, **k: False)
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 0x77)

    def run(yielded=True, free_float=False, visible=False):
        w = MagicMock()
        w.config = {"preferred_monitor": None, "free_move": False, "keep_visible_fullscreen": False}
        w._is_context_menu_visible = False
        w._dragging = False
        w._taskbar_lost_count = 0
        shown = {"v": visible}
        w.isVisible.side_effect = lambda: shown["v"]
        w.setVisible.side_effect = lambda v: shown.update(v=v)
        w.position_manager.refresh_float_state.return_value = object() if free_float else None
        w.position_manager.holding_for_taskbar.return_value = False
        w.position_manager.is_yielding_to_apps.return_value = yielded
        w.position_manager.app_yield_holds_first_show.return_value = False
        w.position_manager.app_yield_vetoes_show.return_value = False
        widget_main.NetworkSpeedWidget._execute_refresh(w)
        return w
    return run


def test_every_refresh_tick_puts_the_owner_back_on_a_hidden_docked_widget(tick):
    tick(visible=False).position_manager.restore_owner_while_hidden.assert_called_once()
    # ...and on one this tick hid (a hide outside the ride never restored it before)
    tick(visible=True).position_manager.restore_owner_while_hidden.assert_called_once()


def test_the_tick_leaves_a_visible_or_free_floating_widget_to_its_own_path(tick):
    tick(yielded=False, visible=True).position_manager.restore_owner_while_hidden.assert_not_called()
    tick(free_float=True, visible=False).position_manager.restore_owner_while_hidden.assert_not_called()


# --- mirrors ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("bands, detached", [({W: 1, TB: 1}, True), ({W: 6, TB: 6}, False),
                                             ({W: 1, TB: 6}, False)])
def test_a_mirror_show_or_hide_keeps_its_owner_in_a_raised_band(monkeypatch, bands, detached):
    m = MagicMock()
    m._hwnd.return_value = W
    monkeypatch.setattr(mirror_mod, "_GetWindowLongPtr", lambda h, i: TB)
    monkeypatch.setattr(pm_mod, "_window_band", lambda h: bands.get(h))
    MirrorWidget._set_visible_without_owner_wait(m, True)
    assert m.detach_owner.called is detached
    m.setVisible.assert_called_once_with(True)


# --- the owner put back while hidden still owes its seat (review of 4fab940a) ----------------------

def _seat_pm(config=None):
    widget = MagicMock()
    widget.winId.return_value = W
    widget.effectiveWinId.return_value = W
    vis = {"v": False}
    widget.isVisible.side_effect = lambda: vis["v"]
    pm = PositionManager(WindowState(config=config or {}, widget=widget,
                                     taskbar_info=SimpleNamespace(hwnd=TB)))
    return pm, vis


def test_an_owner_restored_while_hidden_still_gets_the_full_redock_on_the_next_show():
    f, get, set_ = _field(0)                             # Qt / a ride left the hidden widget unowned
    pm, vis = _seat_pm(config={"pin_left_edge": True})
    with patch.object(pm_mod, "win32gui") as win32, \
            patch.object(pm_mod, "_GetWindowLongPtr", side_effect=get), \
            patch.object(pm_mod, "_SetWindowLongPtr", side_effect=set_), \
            patch.object(pm_mod, "_window_band", return_value=1), \
            patch.object(PositionManager, "note_layout_settle") as settle, \
            patch.object(PositionManager, "update_position") as place:
        win32.IsWindow.return_value = True
        pm.restore_owner_while_hidden()
        assert f["v"] == TB                              # owned again, while hidden...
        win32.SetWindowPos.assert_not_called()           # ...with no Z work on a hidden window
        vis["v"] = True                                  # e.g. a fullscreen app ended: shown
        pm.ensure_topmost()
        assert win32.SetWindowPos.call_count == 1        # the one HWND_TOPMOST seat
        assert win32.SetWindowPos.call_args[0][1] == pm_mod.win32con.HWND_TOPMOST
        settle.assert_called_once_with("dock")           # first dock to this taskbar
        place.assert_called_once_with()                  # pin_left_edge re-place at the seat
        pm.ensure_topmost()                              # steady state: nothing more (#200)
        assert win32.SetWindowPos.call_count == 1 and place.call_count == 1
        assert f["v"] == TB                              # the owner was never dropped for it


def test_the_owed_seat_waits_for_a_visible_widget_and_an_owner_that_held():
    f, get, set_ = _field(0)
    pm, vis = _seat_pm()
    with patch.object(pm_mod, "win32gui") as win32, \
            patch.object(pm_mod, "_GetWindowLongPtr", side_effect=get), \
            patch.object(pm_mod, "_SetWindowLongPtr", side_effect=set_), \
            patch.object(pm_mod, "_window_band", return_value=1):
        win32.IsWindow.return_value = True
        pm.restore_owner_while_hidden()
        pm.ensure_topmost()                              # still hidden (e.g. Reset position)
        win32.SetWindowPos.assert_not_called()
        vis["v"] = True
        pm.ensure_topmost()                              # the show: owner already set, seat still owed
        assert win32.SetWindowPos.call_count == 1
        # Again, but the bar changed band before the show: the owner is gone and refused.
        vis["v"] = False
        f["v"] = 0
        pm.restore_owner_while_hidden()
        assert f["v"] == TB
        vis["v"] = True
        f["v"] = 0
        f["refuse"] = True
        pm.ensure_topmost()
        assert win32.SetWindowPos.call_count == 1        # refused: no seat for a dock that did not happen
        f["refuse"] = False
        pm.ensure_topmost()
        assert win32.SetWindowPos.call_count == 2        # docked: the seat
        pm.ensure_topmost()
        assert win32.SetWindowPos.call_count == 2        # paid once
