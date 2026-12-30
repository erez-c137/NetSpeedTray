"""A fake desktop with a real Z-order, for the #716 fullscreen tests (taskbar_utils patched)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import win32con

from netspeedtray.utils import taskbar_utils as tu

MON1 = (0, 0, 1920, 1080)          # our taskbar's monitor
MON2 = (1920, 0, 3840, 1080)       # the monitor the user works on
TASKBAR = 0xAB0                    # Shell_TrayWnd on MON1
TASKBAR2 = 0xAB2                   # Shell_SecondaryTrayWnd on MON2
VIDEO = 0x100                      # a fullscreen player / browser video on MON1
WORK = 0x200                       # an ordinary window on MON2 (where the user clicked)
DESKTOP = 0x300                    # Progman
OWN_PID = 999
PLAYER_PID = 4321


def win(rect, *, pid=PLAYER_PID, cls="Chrome_WidgetWin_1", proc="msedge.exe", visible=True, iconic=False,
       cloaked=False, ex=0, style=0, nonrude=False, owner=0, layered=None):
    """``layered``: what GetLayeredWindowAttributes returns, (color_key, alpha, flags); None makes it
    fail, as it does for a window drawn with UpdateLayeredWindow (per-pixel alpha)."""
    return SimpleNamespace(rect=rect, pid=pid, cls=cls, proc=proc, visible=visible, iconic=iconic,
                           cloaked=cloaked, ex=ex, style=style, nonrude=nonrude, owner=owner, layered=layered)


class Desk:
    """A fake desktop: ``windows`` by hwnd and ``z`` the Z-order, top first."""

    def __init__(self, z, windows):
        self.z = list(z)
        self.w = dict(windows)

    def above(self, hwnd):
        i = self.z.index(hwnd)
        return self.z[i - 1] if i > 0 else 0

    def raise_(self, hwnd):
        self.z.remove(hwnd)
        self.z.insert(0, hwnd)

    def monitor_of(self, h):
        r = self.w[h].rect
        return 2 if r[0] >= MON2[0] else 1


def base(video_above_taskbar=True, **video):
    """The #716 desktop: the video on MON1 (above the taskbar Explorer dropped from topmost), the work
    window on MON2 above everything (it has the focus), the second taskbar still topmost."""
    windows = {
        TASKBAR: win((0, 1032, 1920, 1080), pid=1, cls="Shell_TrayWnd", proc="explorer.exe"),
        TASKBAR2: win((1920, 1032, 3840, 1080), pid=1, cls="Shell_SecondaryTrayWnd", proc="explorer.exe"),
        VIDEO: win(video.pop("rect", MON1), **video),
        WORK: win((2320, 200, 3220, 800), pid=777, cls="Notepad", proc="notepad.exe"),
        DESKTOP: win(MON1, pid=1, cls="Progman", proc="explorer.exe"),
    }
    z = [TASKBAR2, WORK, VIDEO, TASKBAR, DESKTOP] if video_above_taskbar else \
        [TASKBAR2, TASKBAR, WORK, VIDEO, DESKTOP]
    return Desk(z, windows)


def patch_desktop(desk):
    gui = MagicMock()
    gui.error = Exception
    w = desk.w
    gui.IsWindow.side_effect = lambda h: h in w
    gui.IsWindowVisible.side_effect = lambda h: h in w and w[h].visible
    gui.IsIconic.side_effect = lambda h: w[h].iconic
    gui.GetClassName.side_effect = lambda h: w[h].cls
    gui.GetWindowRect.side_effect = lambda h: w[h].rect

    def get_window(h, cmd):
        if cmd == win32con.GW_HWNDPREV:
            return desk.above(h)
        if cmd == win32con.GW_OWNER:
            return w[h].owner
        return 0
    gui.GetWindow.side_effect = get_window
    gui.GetWindowLong.side_effect = lambda h, i: w[h].ex if i == win32con.GWL_EXSTYLE else w[h].style
    def layered_attributes(h):
        if w[h].layered is None:
            raise Exception("UpdateLayeredWindow")
        return w[h].layered
    gui.GetLayeredWindowAttributes.side_effect = layered_attributes
    gui.GetForegroundWindow.return_value = 0
    api = MagicMock()
    api.MonitorFromWindow.side_effect = lambda h, flags=0: desk.monitor_of(h)
    api.GetMonitorInfo.side_effect = lambda m: {"Monitor": MON1 if m == 1 else MON2}
    proc = MagicMock()
    proc.GetWindowThreadProcessId.side_effect = lambda h: (1, w[h].pid)
    return patch.multiple(
        tu, win32gui=gui, win32api=api, win32process=proc,
        get_process_name_from_hwnd=MagicMock(side_effect=lambda h: w[h].proc),
        _is_non_rude=MagicMock(side_effect=lambda h: w[h].nonrude),
        dwm=MagicMock(is_cloaked=MagicMock(side_effect=lambda h: w[h].cloaked)),
        os=SimpleNamespace(getpid=lambda: OWN_PID))


def taskbar(hwnd=TASKBAR):
    return MagicMock(hwnd=hwnd)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


