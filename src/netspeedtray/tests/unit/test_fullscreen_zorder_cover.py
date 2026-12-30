"""
#716: taskbar_utils.taskbar_fullscreen_cover() - the fullscreen window above a taskbar in Z-order.

Windows keeps a monitor's taskbar under its fullscreen app whichever monitor has the focus (Explorer
drops that taskbar out of the topmost band; VM probe, Win11 26300). The walk goes up from the taskbar
and names the first window above it that fills its monitor - ignoring windows that cover nothing.
"""

import pytest
import win32con

from netspeedtray.tests.unit.fake_zorder_desktop import OWN_PID, TASKBAR2, VIDEO, base, patch_desktop, taskbar
from netspeedtray.utils import taskbar_utils as tu


# --- taskbar_fullscreen_cover --------------------------------------------------------------------------

def test_the_video_above_the_taskbar_covers_it_whatever_has_the_focus():
    desk = base()
    with patch_desktop(desk):
        assert tu.taskbar_fullscreen_cover(taskbar()) == VIDEO


def test_a_taskbar_on_top_of_the_video_is_not_covered():
    """Explorer put the taskbar back on top (the user clicked it, Start, the video left fullscreen)."""
    with patch_desktop(base(video_above_taskbar=False)):
        assert tu.taskbar_fullscreen_cover(taskbar()) == 0


def test_the_other_monitors_taskbar_is_not_covered_by_this_monitors_video():
    with patch_desktop(base()):
        assert tu.taskbar_fullscreen_cover(taskbar(TASKBAR2)) == 0


@pytest.mark.parametrize("change", [
    {"iconic": True},                                  # minimized from the other monitor
    {"visible": False},
    {"cloaked": True},                                 # another virtual desktop / a shell surface
    {"rect": (-8, -8, 1928, 1040)},                    # merely maximized
    {"ex": win32con.WS_EX_TRANSPARENT},                # click-through overlay
    {"ex": win32con.WS_EX_NOACTIVATE},
    {"nonrude": True},                                 # NonRudeHWND: Explorer keeps the taskbar on top
    {"pid": OWN_PID},                                  # one of our own windows
    {"proc": "explorer.exe", "cls": "CabinetWClass"},  # File Explorer / shell surfaces
])
def test_windows_that_do_not_cover_the_taskbar(change):
    with patch_desktop(base(**change)):
        assert tu.taskbar_fullscreen_cover(taskbar()) == 0


def test_a_multi_monitor_rdp_session_above_the_taskbar_covers_it():
    """#132: one caption-less mstsc window spanning both monitors."""
    desk = base(rect=(0, 0, 3840, 1080), cls="TscShellContainerClass", proc="mstsc.exe")
    with patch_desktop(desk):
        assert tu.taskbar_fullscreen_cover(taskbar()) == VIDEO


def test_no_taskbar_or_a_dead_one_is_never_covered():
    with patch_desktop(base()):
        assert tu.taskbar_fullscreen_cover(None) == 0
        assert tu.taskbar_fullscreen_cover(taskbar(0)) == 0
        assert tu.taskbar_fullscreen_cover(taskbar(0xDEAD)) == 0


def test_the_walk_is_bounded():
    desk = base()
    desk.above = lambda h: h + 1 if h < 10_000_000 else 0   # an endless chain of unknown windows
    desk.w = {**desk.w}
    with patch_desktop(desk):
        tu.win32gui.IsWindowVisible.side_effect = lambda h: False
        assert tu.taskbar_fullscreen_cover(taskbar()) == 0
        assert tu.win32gui.IsWindowVisible.call_count <= tu.constants.shell.shell.FULLSCREEN_ZORDER_WALK_LIMIT




# --- layered overlays (PR #722 review) -------------------------------------------------------------------
# A topmost, monitor-sized WS_EX_LAYERED window shown without activation - a desktop pet, a crosshair or
# annotation tool, a recorder frame - makes Explorer drop the taskbar's topmost too, yet it is see-through.
# Only a readably opaque one, or the cover the gate already judged from the foreground, counts.

_LAYERED = win32con.WS_EX_LAYERED | win32con.WS_EX_TOPMOST


@pytest.mark.parametrize("layered, covers", [
    ((0x00FF00, 0, win32con.LWA_COLORKEY), False),     # color-keyed: no alpha to read
    (None, False),                                     # per-pixel alpha (UpdateLayeredWindow): unreadable
    ((0, 0, win32con.LWA_ALPHA), False),               # alpha 0
    ((0, 60, win32con.LWA_ALPHA), False),              # faint tint: the taskbar shows through
    ((0, 255, win32con.LWA_ALPHA), True),              # opaque
])
def test_a_layered_window_covers_only_when_readably_opaque(layered, covers):
    with patch_desktop(base(ex=_LAYERED, layered=layered)):
        assert tu.taskbar_fullscreen_cover(taskbar()) == (VIDEO if covers else 0)


@pytest.mark.parametrize("layered", [None, (0x00FF00, 0, win32con.LWA_COLORKEY)])
def test_a_layered_window_the_gate_already_judged_covering_still_covers(layered):
    """A layered fullscreen game the gate caught from the foreground keeps covering when the focus moves."""
    with patch_desktop(base(ex=_LAYERED, layered=layered)):
        assert tu.taskbar_fullscreen_cover(taskbar(), VIDEO) == VIDEO
        assert tu.taskbar_fullscreen_cover(taskbar(), 0x777) == 0


# --- the monitor rect and the support-bundle line (PR #722 review nits) ---------------------------------

def test_the_walk_uses_the_taskbars_own_monitor_rect():
    tb = taskbar()
    tb.monitor_rect = (0, 0, 1920, 1080)
    with patch_desktop(base()):
        assert tu.taskbar_fullscreen_cover(tb) == VIDEO
        tu.win32api.MonitorFromWindow.assert_not_called()


def test_a_failing_walk_is_logged_once_at_info(caplog, monkeypatch):
    monkeypatch.setattr(tu, "_zwalk_trouble_logged", False)
    with patch_desktop(base()), caplog.at_level("DEBUG", logger=tu.logger.name):
        tu.win32gui.GetWindow.side_effect = RuntimeError("boom")
        assert tu.taskbar_fullscreen_cover(taskbar()) == 0
        assert tu.taskbar_fullscreen_cover(taskbar()) == 0
    infos = [r for r in caplog.records if r.levelname == "INFO" and "Z-order" in r.getMessage()]
    assert len(infos) == 1


def test_hitting_the_walk_limit_is_logged_at_info(caplog, monkeypatch):
    monkeypatch.setattr(tu, "_zwalk_trouble_logged", False)
    desk = base()
    desk.above = lambda h: h + 1 if h < 10_000_000 else 0
    with patch_desktop(desk), caplog.at_level("INFO", logger=tu.logger.name):
        tu.win32gui.IsWindowVisible.side_effect = lambda h: False
        assert tu.taskbar_fullscreen_cover(taskbar()) == 0
    assert any(r.levelname == "INFO" and "1024" in r.getMessage() for r in caplog.records)
