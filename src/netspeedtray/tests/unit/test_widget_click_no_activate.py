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
from PyQt6.QtCore import Qt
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


def test_mirrors_use_the_same_window_setup():
    """A mirror is set up by the same layout manager, so it gets the same no-activate window."""
    import inspect
    from netspeedtray.views.widget.mirror import MirrorWidget
    assert "layout_manager.setup_window_properties()" in inspect.getsource(MirrorWidget.__init__)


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


# --- what a click opens still comes to the front --------------------------------------------------
# The widget never takes the foreground now, so a Monitor / Settings window a double- or middle-click
# opens is brought forward explicitly (verified live: without it, it opened behind the app in front).

class _Win:
    def __init__(self, visible=True, hwnd=4242):
        self._visible, self._hwnd = visible, hwnd

    def isVisible(self):
        return self._visible

    def winId(self):
        return self._hwnd


def _patch_sfw(monkeypatch, platform="windows"):
    from netspeedtray.views.widget import main as wm
    calls = []
    monkeypatch.setattr(wm.QApplication, "platformName", staticmethod(lambda: platform))
    fake_user32 = type("U", (), {"SetForegroundWindow": staticmethod(lambda h: calls.append(h) or 1)})
    monkeypatch.setattr(wm.ctypes, "windll", type("W", (), {"user32": fake_user32}))
    return wm, calls


def test_take_foreground_on_windows(monkeypatch):
    wm, calls = _patch_sfw(monkeypatch)
    wm._take_foreground(_Win())
    assert calls == [4242]


def test_take_foreground_skips_hidden_none_and_other_platforms(monkeypatch):
    wm, calls = _patch_sfw(monkeypatch)
    wm._take_foreground(None)
    wm._take_foreground(_Win(visible=False))
    assert calls == []
    wm, calls = _patch_sfw(monkeypatch, platform="offscreen")
    wm._take_foreground(_Win())
    assert calls == []


def test_open_monitor_and_settings_take_the_foreground():
    import inspect
    from netspeedtray.views.widget.main import NetworkSpeedWidget
    assert "_take_foreground(self.monitor_window)" in inspect.getsource(NetworkSpeedWidget.open_monitor_window)
    assert "_take_foreground(self.settings_dialog)" in inspect.getsource(NetworkSpeedWidget.show_settings)
