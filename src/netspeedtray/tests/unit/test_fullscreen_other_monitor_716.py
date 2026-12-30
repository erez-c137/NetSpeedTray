"""
#716: a fullscreen app on one monitor, the user working on ANOTHER monitor.

Windows keeps a monitor's taskbar under its fullscreen app whichever monitor has the focus: Explorer
drops that taskbar out of the topmost band and the video stays above it until it is minimized, closed
or leaves fullscreen (VM probe, Win11 26300, both Shell_TrayWnd and Shell_SecondaryTrayWnd). The widget
judged fullscreen from the FOREGROUND window only, so a click on the other monitor read as "fullscreen
ended" and the widget (or a mirror) came back over the video.

The gate now also asks the Z-order: taskbar_utils.taskbar_fullscreen_cover() walks up from the taskbar
and names the first window above it that fills its monitor. These tests build a fake desktop with a
real Z-order (top first) and drive the pieces: the walk itself, the latch, the main widget's gate, a
mirror, SystemEventHandler's poll and the event-driven re-checks.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from netspeedtray.core.fullscreen_gate import FullscreenLatch
from netspeedtray.tests.unit.fake_zorder_desktop import DESKTOP, MON2, VIDEO, WORK, Clock, base, patch_desktop, taskbar, win
from netspeedtray.utils import taskbar_utils as tu


# --- the main widget's gate end to end ----------------------------------------------------------------

def _gate_stub(clock):
    return SimpleNamespace(_fs_latch=FullscreenLatch(clock=clock), _fs_recheck_pending=True)


def _readings(judge, clock, n=3, step=0.4):
    out = []
    for _ in range(n):
        clock.t += step
        out.append(judge())
    return out


def test_main_widget_stays_hidden_when_the_focus_moves_to_another_monitor(q_app):
    """THE #716 bug: fullscreen video in front, then a click on monitor 2."""
    from netspeedtray.views.widget import main as main_mod
    desk = base()
    clock = Clock()
    stub = _gate_stub(clock)
    with patch_desktop(desk), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = VIDEO
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True
        tu.win32gui.GetForegroundWindow.return_value = WORK
        results = _readings(lambda: main_mod._judge_fullscreen(stub, taskbar(), 0), clock)
    assert results == [True, True, True], stub._fs_latch.reason
    assert stub._fs_latch.reason == "still-covered-z"
    assert stub._fs_latch.cover_hwnd == VIDEO


def test_main_widget_returns_when_the_video_is_minimized_from_the_other_monitor(q_app):
    from netspeedtray.views.widget import main as main_mod
    desk = base()
    clock = Clock()
    stub = _gate_stub(clock)
    with patch_desktop(desk), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = WORK
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True
        desk.w[VIDEO].iconic = True
        results = _readings(lambda: main_mod._judge_fullscreen(stub, taskbar(), 0), clock, n=2)
    # Still the #503 debounce: one unconfirmed reading, then the confirmed exit.
    assert results == [True, False], stub._fs_latch.reason
    assert stub._fs_latch.reason == "exit-confirmed"


def test_the_desktop_of_another_monitor_in_front_is_not_an_exit(q_app):
    """A click on monitor 2's wallpaper (Progman in front) used to be a deliberate exit (#503's
    desktop-foreground); the video still covers monitor 1's taskbar, so the widget stays hidden."""
    from netspeedtray.views.widget import main as main_mod
    desk = base()
    clock = Clock()
    stub = _gate_stub(clock)
    with patch_desktop(desk), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = VIDEO
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True
        tu.win32gui.GetForegroundWindow.return_value = DESKTOP
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True


def test_a_fullscreen_window_that_never_had_the_focus_hides_the_widget(q_app):
    """Shown without activating (or the app started while it was already up): no foreground event, the
    first reading already says covered."""
    from netspeedtray.views.widget import main as main_mod
    clock = Clock()
    stub = _gate_stub(clock)
    with patch_desktop(base()), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = WORK
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True
    assert stub._fs_latch.reason == "covered-z"


def test_a_real_cover_outlasts_the_no_foreground_hold(q_app):
    """#503's no-foreground timeout releases a hold the latch cannot verify; a window above the taskbar
    is verified, so it holds."""
    from netspeedtray.views.widget import main as main_mod
    clock = Clock()
    stub = _gate_stub(clock)
    with patch_desktop(base()), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = VIDEO
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True
        tu.win32gui.GetForegroundWindow.return_value = 0
        results = _readings(lambda: main_mod._judge_fullscreen(stub, taskbar(), 0), clock, n=8, step=0.5)
    assert all(results), stub._fs_latch.reason


def test_the_no_foreground_timeout_still_releases_an_unverified_hold(q_app):
    """#503 kept: the cover looks drawn and monitor-sized but is NOT above the taskbar (the Show desktop
    shell surface case) - the hold still runs out."""
    from netspeedtray.views.widget import main as main_mod
    desk = base(video_above_taskbar=False)
    clock = Clock()
    latch = FullscreenLatch(clock=clock)
    latch.note_covered(VIDEO)
    stub = SimpleNamespace(_fs_latch=latch, _fs_recheck_pending=True)
    with patch_desktop(desk), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = 0
        reasons = []

        def judge():
            covered = main_mod._judge_fullscreen(stub, taskbar(), 0)
            reasons.append(latch.reason)
            return covered
        results = _readings(judge, clock, n=6, step=0.5)
    assert results[-1] is False
    assert "no-foreground-timeout" in reasons, reasons


def test_owned_controls_on_the_other_monitor_no_longer_show_the_widget(q_app):
    """The edge test_fullscreen_owned_controls documents for is_taskbar_obstructed (controls in front on
    ANOTHER monitor than their video): the gate now hides, as the video still covers our taskbar."""
    from netspeedtray.views.widget import main as main_mod
    desk = base()
    desk.w[WORK] = win((2480, 1000, 3280, 1060), owner=VIDEO)   # the controls, on MON2
    clock = Clock()
    stub = _gate_stub(clock)
    with patch_desktop(desk), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = WORK
        assert tu.is_taskbar_obstructed(taskbar(), WORK) is False   # the foreground test alone: unchanged
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True


# --- SystemEventHandler's poll -------------------------------------------------------------------------

def test_poll_keeps_fullscreen_active_when_the_focus_moves_away(q_app):
    """The poll's edge used to fire "fullscreen ended" (a refresh, and is_fullscreen_active() False: burial
    recovery and the hover card back over the video, even with Keep visible in fullscreen on)."""
    from netspeedtray.core import system_events as se
    desk = base()
    with patch("netspeedtray.core.system_events.WinEventHook"):
        handler = se.SystemEventHandler()
    try:
        handler.cover_taskbar_provider = lambda: taskbar()
        with patch_desktop(desk), patch.object(se, "win32gui", tu.win32gui), patch.object(se, "win32api", tu.win32api), \
                patch.object(se, "get_taskbar_info", return_value=taskbar()):
            ended = []
            handler.foreground_app_changed.connect(lambda h: ended.append(h))
            tu.win32gui.GetForegroundWindow.return_value = VIDEO
            handler._poll_fullscreen()
            assert handler.is_fullscreen_active() is True
            tu.win32gui.GetForegroundWindow.return_value = WORK
            handler._poll_fullscreen()
            assert handler.is_fullscreen_active() is True
            assert ended == []
            desk.w[VIDEO].iconic = True
            handler._poll_fullscreen()
            assert handler.is_fullscreen_active() is False
            assert ended == [WORK]
    finally:
        handler.stop()


# --- the widget's event-driven re-check and Free Move ----------------------------------------------------

def _widget_stub(covered, **config):
    latch = FullscreenLatch()
    latch.covered = covered
    return SimpleNamespace(
        _is_context_menu_visible=False, _dragging=False, config={"keep_visible_fullscreen": False, **config},
        position_manager=MagicMock(is_free_float_active=MagicMock(return_value=False)),
        _fs_taskbar_info=taskbar(), _fs_latch=latch, _execute_refresh=MagicMock(), logger=MagicMock())


@pytest.mark.parametrize("covered, iconic, refresh", [
    (True, False, False),    # agrees
    (True, True, True),      # the video was minimized from monitor 2: refresh now, not at the 1 s tick
    (False, False, True),    # a fullscreen window appeared without the focus
    (False, True, False),
])
def test_zorder_change_refreshes_only_when_the_cover_changed(q_app, covered, iconic, refresh):
    from netspeedtray.views.widget import main as main_mod
    desk = base(iconic=iconic)
    stub = _widget_stub(covered)
    with patch_desktop(desk):
        main_mod.NetworkSpeedWidget._on_zorder_for_fullscreen(stub)
    assert stub._execute_refresh.called is refresh


def test_zorder_recheck_stands_down_with_keep_visible_in_fullscreen(q_app):
    from netspeedtray.views.widget import main as main_mod
    stub = _widget_stub(False, keep_visible_fullscreen=True)
    with patch_desktop(base()):
        main_mod.NetworkSpeedWidget._on_zorder_for_fullscreen(stub)
    stub._execute_refresh.assert_not_called()




def test_a_layered_fullscreen_game_judged_from_the_foreground_stays_covered_when_the_focus_moves(q_app):
    """The gate passes its own cover to the walk: a per-pixel-alpha fullscreen window it caught from the
    foreground keeps the widget hidden after a click on another monitor (guard for the layered rule)."""
    import win32con
    from netspeedtray.views.widget import main as main_mod
    clock = Clock()
    stub = _gate_stub(clock)
    desk = base(ex=win32con.WS_EX_LAYERED, layered=None)
    with patch_desktop(desk), patch.object(main_mod, "win32gui", tu.win32gui):
        tu.win32gui.GetForegroundWindow.return_value = VIDEO
        assert main_mod._judge_fullscreen(stub, taskbar(), 0) is True
        tu.win32gui.GetForegroundWindow.return_value = WORK
        assert _readings(lambda: main_mod._judge_fullscreen(stub, taskbar(), 0), clock) == [True, True, True]


# --- one taskbar for the gate, the foreground hook and the poll (PR #722 review) ----------------------

def _handler():
    from netspeedtray.core import system_events as se
    with patch("netspeedtray.core.system_events.WinEventHook"):
        return se, se.SystemEventHandler()


def test_free_move_hook_and_poll_judge_the_widgets_monitor_not_the_preferred_one(q_app):
    """Widget free-moved onto monitor 2, fullscreen video on the preferred monitor 1: the gate judges
    monitor 2 (uncovered), so the hook and the poll must too - else the widget blinks off on every
    fullscreen entry and is_fullscreen_active() (burial recovery, hover card, notices) reads monitor 1."""
    from netspeedtray.tests.unit.fake_zorder_desktop import TASKBAR, TASKBAR2
    se, handler = _handler()
    try:
        handler.cover_taskbar_provider = lambda: taskbar(TASKBAR2)
        hides = []
        handler.immediate_hide_requested.connect(lambda: hides.append(1))
        desk = base()
        with patch_desktop(desk), patch.object(se, "win32gui", tu.win32gui), patch.object(se, "win32api", tu.win32api), \
                patch.object(se, "get_taskbar_info", return_value=taskbar(TASKBAR)):
            tu.win32gui.GetForegroundWindow.return_value = VIDEO
            assert handler._is_fullscreen_obstruction(VIDEO) is False
            handler._on_foreground_change_immediate(VIDEO)
            handler._poll_fullscreen()
            assert hides == []
            assert handler.is_fullscreen_active() is False
            handler.cover_taskbar_provider = lambda: taskbar(TASKBAR)   # widget back on monitor 1
            assert handler._is_fullscreen_obstruction(VIDEO) is True
    finally:
        handler.stop()


def test_a_dead_gate_taskbar_falls_back_to_the_preferred_one(q_app):
    """After an Explorer restart the remembered taskbar is gone until the next refresh."""
    from netspeedtray.tests.unit.fake_zorder_desktop import TASKBAR
    se, handler = _handler()
    try:
        handler.cover_taskbar_provider = lambda: taskbar(0xDEAD)
        with patch_desktop(base()), patch.object(se, "win32gui", tu.win32gui), patch.object(se, "win32api", tu.win32api), \
                patch.object(se, "get_taskbar_info", return_value=taskbar(TASKBAR)):
            assert handler._is_fullscreen_obstruction(VIDEO) is True
    finally:
        handler.stop()


# --- the Z re-check refreshes on a CHANGE of the Z answer only (PR #722 review) ------------------------

@pytest.mark.parametrize("covered, change", [
    (False, {}),                    # Z covered, but the refresh can't latch it (an auto-hidden bar is never judged)
    (True, {"nonrude": True}),      # a foreground-only cover: the gate covered, no Z cover
])
def test_a_refresh_that_cannot_settle_the_gate_is_not_repeated_on_every_reorder(q_app, covered, change):
    from netspeedtray.views.widget import main as main_mod
    stub = _widget_stub(covered)
    with patch_desktop(base(**change)):
        for _ in range(5):
            main_mod.NetworkSpeedWidget._on_zorder_for_fullscreen(stub)
    assert stub._execute_refresh.call_count == 1


def test_mirror_manager_does_not_retick_on_every_reorder_when_the_tick_cannot_settle(q_app):
    from netspeedtray.views.widget import mirror as mirror_mod
    mgr = SimpleNamespace(_shut=False, _main=SimpleNamespace(config={"keep_visible_fullscreen": False}),
                          tick=MagicMock())
    mgr.mirrors = {"k": SimpleNamespace(dead=False, _tb=taskbar(), _obstructed=False)}   # auto-hidden: never judged
    with patch_desktop(base()):
        for _ in range(5):
            mirror_mod.MirrorManager._on_zorder_for_fullscreen(mgr)
    assert mgr.tick.call_count == 1
