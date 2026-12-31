"""
#726: a borderless window LARGER than its monitor is fullscreen too.

After a monitor power cycle (3840x2160 at 200% -> 100% -> 200%) the widget came back over a fullscreen
app and stayed: every check wanted window rect == monitor rect. Windows itself only asks that the window
covers the monitor and has no normal frame (measured on Win11 26300: 1-20 px over keeps the taskbar under
the window, 1 px short on any side does not).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import win32con

from netspeedtray.core.fullscreen_gate import FullscreenLatch
from netspeedtray.tests.unit.fake_zorder_desktop import (DESKTOP, MON1, TASKBAR, TASKBAR2, VIDEO, WORK, base,
                                                         patch_desktop, taskbar)
from netspeedtray.utils import support_bundle, taskbar_utils as tu
from netspeedtray.views.widget import mirror

FRAMED = win32con.WS_CAPTION | win32con.WS_THICKFRAME
OVER = [(-1, -1, 1921, 1081), (0, 0, 1920, 1081), (0, 0, 1921, 1080), (-8, -8, 1928, 1088), (-20, -20, 1940, 1100)]
SHORT = [(0, 0, 1920, 1079), (0, 0, 1919, 1080), (0, 1, 1920, 1080), (1, 0, 1920, 1080), (0, 0, 1920, 1032),
         (-8, -8, 1928, 1040)]


@pytest.mark.parametrize("rect", OVER)
def test_an_oversized_borderless_window_covers_in_every_check(rect):
    with patch_desktop(base(rect=rect)):
        assert tu.taskbar_fullscreen_cover(taskbar()) == VIDEO
        assert tu.is_taskbar_obstructed(taskbar(), VIDEO)
        assert tu.fullscreen_cover_window(VIDEO) == VIDEO


@pytest.mark.parametrize("rect", SHORT)
def test_a_window_short_of_the_monitor_on_any_side_does_not_cover(rect):
    with patch_desktop(base(rect=rect)):
        assert tu.taskbar_fullscreen_cover(taskbar()) == 0
        assert not tu.is_taskbar_obstructed(taskbar(), VIDEO)


@pytest.mark.parametrize("style, covers", [
    (FRAMED, False),                       # a maximized app over an auto-hide taskbar's desktop
    (win32con.WS_CAPTION, True),           # caption without a sizing frame: Windows calls it fullscreen
    (win32con.WS_THICKFRAME, True),
])
def test_only_a_normal_window_frame_exempts_an_oversized_window(style, covers):
    with patch_desktop(base(rect=(-8, -8, 1928, 1088), style=style)):
        assert tu.is_taskbar_obstructed(taskbar(), VIDEO) is covers
        assert tu.taskbar_fullscreen_cover(taskbar()) == (VIDEO if covers else 0)


def test_an_oversized_non_rude_window_does_not_cover():
    with patch_desktop(base(rect=(-8, -8, 1928, 1088), nonrude=True)):
        assert not tu.is_taskbar_obstructed(taskbar(), VIDEO)


_LAYERED = win32con.WS_EX_LAYERED


@pytest.mark.parametrize("ex, layered, covers", [
    (_LAYERED, None, False),                                           # per-pixel alpha
    (_LAYERED, (0, 60, win32con.LWA_ALPHA), False),                    # a dimming tint
    (win32con.WS_EX_TRANSPARENT | win32con.WS_EX_NOACTIVATE, None, False),
    (_LAYERED, (0, 255, win32con.LWA_ALPHA), True),
    (0, None, True),                                                   # an app across both monitors
])
def test_a_desktop_wide_overlay_covers_only_when_opaque(ex, layered, covers):
    """A region capture or annotation overlay spans every monitor; it must not hide the widget, nor stick
    as the gate's known cover."""
    with patch_desktop(base(rect=(0, 0, 3840, 1080), ex=ex, layered=layered)):
        assert tu.is_taskbar_obstructed(taskbar(), VIDEO) is covers
        assert tu.taskbar_fullscreen_cover(taskbar(), VIDEO) == (VIDEO if covers else 0)


@pytest.mark.parametrize("rect, expected", [(r, True) for r in OVER] + [(r, False) for r in SHORT])
def test_the_hook_and_the_fast_poll_agree(rect, expected):
    from netspeedtray.core import system_events as se
    with patch_desktop(base(rect=rect)):
        with patch.multiple(se, win32gui=tu.win32gui, win32api=tu.win32api):
            stand_in = SimpleNamespace(_gate_taskbar=taskbar, logger=MagicMock())
            assert se.SystemEventHandler._is_fullscreen_obstruction(stand_in, VIDEO) is expected


def test_an_oversized_window_does_not_cover_the_other_monitors_taskbar():
    desk = base(rect=(-8, -8, 1928, 1088))
    desk.z = [WORK, VIDEO, TASKBAR2, TASKBAR, DESKTOP]
    with patch_desktop(desk):
        assert tu.taskbar_fullscreen_cover(taskbar(TASKBAR2)) == 0
        assert tu.taskbar_fullscreen_cover(taskbar(TASKBAR)) == VIDEO


@pytest.mark.parametrize("settled", [(0, 0, 1920, 1081), (-8, -8, 1928, 1088)])
def test_the_gate_holds_through_a_monitor_power_cycle(settled):
    """The app stays in front the whole time; its window ends up a little over the restored monitor."""
    desk = base()
    now = [100.0]
    latch = FullscreenLatch(clock=lambda: now[0])

    def judge():
        now[0] += 1.0
        return latch.judge(VIDEO, on_screen=tu.is_window_on_screen,
                           obstructs=lambda h: tu.is_taskbar_obstructed(taskbar(), h),
                           is_desktop=lambda h: False, cover_of=tu.fullscreen_cover_window,
                           zcover=lambda: tu.taskbar_fullscreen_cover(taskbar(), latch.cover_hwnd))
    with patch_desktop(desk):
        assert judge()
        desk.w[VIDEO].rect = settled
        assert [judge() for _ in range(5)] == [True] * 5


def test_a_mirror_sees_an_oversized_window_too():
    desk = base(rect=(-1, -1, 1921, 1081))
    with patch_desktop(desk):
        with patch.multiple(mirror, win32gui=tu.win32gui, win32api=tu.win32api):
            assert mirror._fullscreen_monitor(VIDEO) == 1
            desk.w[VIDEO].rect = (0, 0, 1920, 1079)
            assert mirror._fullscreen_monitor(VIDEO) == 0


# --- the support bundle ---------------------------------------------------------------------------------

def _walkable(desk):
    """fake_zorder_desktop answers GW_HWNDPREV; the bundle walks down from GW_HWNDFIRST."""
    prev = tu.win32gui.GetWindow.side_effect

    def get_window(h, cmd):
        if cmd == win32con.GW_HWNDFIRST:
            return desk.z[0]
        if cmd == win32con.GW_HWNDNEXT:
            i = desk.z.index(h) + 1
            return desk.z[i] if i < len(desk.z) else 0
        return prev(h, cmd)
    tu.win32gui.GetWindow.side_effect = get_window


@pytest.mark.parametrize("above", [True, False])
def test_the_bundle_describes_what_covers_the_bar(above):
    desk = base(video_above_taskbar=above, rect=(-1, -1, 1921, 1081), cls="FLUTTER_RUNNER_WIN32_WINDOW")
    with patch_desktop(desk):
        _walkable(desk)
        lines = tu.describe_taskbar_covers(taskbar())
    assert len(lines) == 1   # not the work window, the desktop or the other taskbar
    assert lines[0].startswith("above" if above else "below")
    assert "FLUTTER_RUNNER_WIN32_WINDOW" in lines[0] and "(-1, -1, 1921, 1081)" in lines[0]
    assert lines[0].endswith("fills_monitor=True counts=True")


@pytest.mark.parametrize("rect, listed", [(r, True) for r in SHORT[:4]] + [((0, 0, 1920, 1032), False)])
def test_the_bundle_lists_a_near_miss_but_not_a_maximized_app(rect, listed):
    desk = base(rect=rect)
    with patch_desktop(desk):
        _walkable(desk)
        lines = tu.describe_taskbar_covers(taskbar())
    assert len(lines) == listed
    assert all("fills_monitor=False counts=False" in line for line in lines)


def test_a_window_closing_under_the_bundle_walk_does_not_hide_the_ones_below():
    desk = base()
    desk.z.insert(0, 0x999)
    desk.w[0x999] = desk.w[WORK]
    with patch_desktop(desk):
        _walkable(desk)
        rects = tu.win32gui.GetWindowRect.side_effect

        def closing(h):
            if h == 0x999:
                raise Exception("closed")
            return rects(h)
        tu.win32gui.GetWindowRect.side_effect = closing
        assert len(tu.describe_taskbar_covers(taskbar())) == 1


def test_a_failing_cover_list_keeps_the_rest_of_the_geometry():
    tb = MagicMock(rect=(0, 1032, 1920, 1080), monitor_rect=MON1, work_area=(0, 0, 1920, 1032), dpi_scale=1.0,
                   height=48, hwnd=1, is_primary=True)
    tb.get_edge_position.return_value = SimpleNamespace(name="LEFT")
    tb.get_screen.return_value = None
    with patch.object(tu, "get_taskbar_info", return_value=tb), \
            patch.object(tu, "describe_taskbar_covers", side_effect=RuntimeError("x")):
        text = "\n".join(support_bundle._taskbar_geometry_lines({}))
    assert "(0, 1032, 1920, 1080)" in text and "<unavailable: RuntimeError>" in text
