"""
#659: VLC's fullscreen controls (the timeline bar) are a small window OWNED by the fullscreen video
window. Clicking the timeline makes the controls the foreground window; Windows keeps the taskbar under
the video (the foreground's owner is still fullscreen), but the fullscreen test only looked at the
foreground window itself (rect == its monitor), so the widget appeared over the video for as long as the
controls stayed in front.

A foreground window that is not fullscreen now counts as covering when a window up its owner chain, of
the same process and on screen, fills the taskbar's monitor. Unowned windows, other processes, owners
that are merely maximized and fullscreen windows on another monitor behave as before.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import win32con

from netspeedtray.core.fullscreen_gate import FullscreenLatch
from netspeedtray.utils import taskbar_utils as tu

MON1 = (0, 0, 1920, 1080)          # our taskbar's monitor
MON2 = (1920, 0, 4480, 1440)
TASKBAR = 0xABC
VIDEO = 0x100                      # VLC's fullscreen main window
CONTROLS = 0x200                   # the timeline bar, owned by VIDEO
PLAYER_PID = 4321


def _win(rect, pid=PLAYER_PID, owner=0, visible=True, monitor=1, cls="Qt5QWindowToolSaveBits"):
    return SimpleNamespace(rect=rect, pid=pid, owner=owner, visible=visible, monitor=monitor, cls=cls)


def _vlc(overrides=None):
    """The #659 desktop: the fullscreen video on MON1 and its controls bar in front of it."""
    windows = {
        TASKBAR: _win((0, 1032, 1920, 1080), pid=1, cls="Shell_TrayWnd"),
        VIDEO: _win(MON1, cls="Qt5QWindowIcon"),
        CONTROLS: _win((560, 1016, 1360, 1080), owner=VIDEO),
    }
    for hwnd, changes in (overrides or {}).items():
        windows[hwnd] = SimpleNamespace(**{**vars(windows.get(hwnd, _win(MON1))), **changes})
    return windows


def _desktop(windows):
    """Patch taskbar_utils' Win32 surface with a fake set of top-level windows."""
    gui = MagicMock()
    gui.error = Exception
    gui.IsWindow.side_effect = lambda h: h in windows
    gui.IsWindowVisible.side_effect = lambda h: h in windows and windows[h].visible
    gui.GetClassName.side_effect = lambda h: windows[h].cls
    gui.GetWindowRect.side_effect = lambda h: windows[h].rect
    gui.GetWindow.side_effect = lambda h, cmd: windows[h].owner if cmd == win32con.GW_OWNER else 0
    gui.GetWindowLong.return_value = 0
    api = MagicMock()
    api.MonitorFromWindow.side_effect = lambda h, flags=0: windows[h].monitor
    api.GetMonitorInfo.side_effect = lambda m: {"Monitor": MON1 if m == 1 else MON2}
    proc = MagicMock()
    proc.GetWindowThreadProcessId.side_effect = lambda h: (1, windows[h].pid)
    return patch.multiple(tu, win32gui=gui, win32api=api, win32process=proc,
                          get_process_name_from_hwnd=MagicMock(return_value="vlc.exe"),
                          dwm=MagicMock(is_cloaked=MagicMock(return_value=False)))


def _taskbar():
    return MagicMock(hwnd=TASKBAR)


def test_controls_of_a_fullscreen_video_obstruct_the_taskbar():
    """The #659 bug: the timeline bar in front of the fullscreen video must keep the widget hidden."""
    with _desktop(_vlc()):
        assert tu.is_taskbar_obstructed(_taskbar(), CONTROLS) is True
        assert tu.fullscreen_cover_window(CONTROLS) == VIDEO


def test_the_fullscreen_video_itself_still_obstructs():
    with _desktop(_vlc()):
        assert tu.is_taskbar_obstructed(_taskbar(), VIDEO) is True
        assert tu.fullscreen_cover_window(VIDEO) == VIDEO


def test_owner_reached_through_a_hidden_intermediate_owner():
    """Some frameworks own every window by a hidden application window; the chain is walked past it."""
    windows = _vlc({0x300: vars(_win((0, 0, 1, 1), visible=False, owner=VIDEO))})
    windows[CONTROLS].owner = 0x300
    with _desktop(windows):
        assert tu.is_taskbar_obstructed(_taskbar(), CONTROLS) is True


@pytest.mark.parametrize("case, overrides", [
    # A fullscreen video on ANOTHER monitor must not hide this monitor's widget.
    ("video on the other monitor", {VIDEO: {"rect": MON2, "monitor": 2},
                                    CONTROLS: {"rect": (2480, 1376, 3280, 1440), "monitor": 2}}),
    # The video's monitor is another one even though the controls sit on ours.
    ("controls on ours, video on the other", {VIDEO: {"rect": MON2, "monitor": 2}}),
    # A dialog owned by a maximized (not fullscreen) window: the taskbar is visible.
    ("owner only maximized", {VIDEO: {"rect": (-8, -8, 1928, 1040)}}),
    # An unowned window of the same app (a second player / browser window) is a real switch away.
    ("unowned window of the same process", {CONTROLS: {"owner": 0}}),
    # Owned across processes: not this app's own controls.
    ("owner in another process", {VIDEO: {"pid": 999}}),
    # A fullscreen owner that is not drawn covers nothing (#503).
    ("owner hidden", {VIDEO: {"visible": False}}),
])
def test_everything_else_is_unchanged(case, overrides):
    with _desktop(_vlc(overrides)):
        assert tu.is_taskbar_obstructed(_taskbar(), CONTROLS) is False, case


def test_a_cyclic_owner_chain_terminates():
    windows = _vlc({VIDEO: {"rect": (10, 10, 500, 500), "owner": CONTROLS}})
    with _desktop(windows):
        assert tu.fullscreen_cover_window(CONTROLS) == 0
        assert tu.is_taskbar_obstructed(_taskbar(), CONTROLS) is False


def test_poll_precheck_lets_the_controls_through_to_the_taskbar_check(q_app):
    """The event handler's cheap pre-check (window == its monitor) must not short-circuit the
    controls of a fullscreen video, and records the video itself as the fullscreen window."""
    from netspeedtray.core import system_events as se
    with patch("netspeedtray.core.system_events.WinEventHook"):
        handler = se.SystemEventHandler()
    try:
        windows = _vlc()
        with _desktop(windows), \
                patch.object(se, "win32gui", tu.win32gui), patch.object(se, "win32api", tu.win32api), \
                patch.object(se, "get_taskbar_info", return_value=_taskbar()):
            assert handler._is_fullscreen_obstruction(CONTROLS) is True
            se_fg = MagicMock(return_value=CONTROLS)
            with patch.object(tu.win32gui, "GetForegroundWindow", se_fg), \
                    patch.object(se, "is_window_on_screen", tu.is_window_on_screen):
                handler._poll_fullscreen()
            assert handler.is_fullscreen_active() is True
            assert handler.fullscreen_hwnd() == VIDEO
    finally:
        handler.stop()


def test_latch_holds_on_the_video_when_the_controls_hide():
    """Covered by the controls, the latch keeps the VIDEO as its cover: when the bar hides with no
    foreground to report, the video is still there and the widget stays hidden."""
    windows = _vlc()
    with _desktop(windows):
        latch = FullscreenLatch(confirm_ms=250, clock=lambda: 0.0)
        judge = lambda fg: latch.judge(fg, on_screen=tu.is_window_on_screen,
                                       obstructs=lambda h: tu.is_taskbar_obstructed(_taskbar(), h),
                                       is_desktop=lambda h: False, cover_of=tu.fullscreen_cover_window)
        assert judge(CONTROLS) is True
        assert latch.cover_hwnd == VIDEO
        windows[CONTROLS].visible = False      # the bar hides; the foreground is NULL for a moment
        assert judge(0) is True
        assert latch.reason == "still-covered"
