"""
Reading a widget's native handle without creating one (utils.window_state.existing_hwnd).

PyQt6 has no ``QWidget.internalWinId()``. Four call sites used it inside ``try``/``except``, so each
was a silent no-op in the real app while its tests passed on MagicMocks that have every attribute:
the per-tick owner restore on a hidden widget (PositionManager.restore_owner_while_hidden), the
shutdown channel's re-arm on WinIdChange, a mirror's own handle (detach / owner_lost / native_alive)
and a notice card's foreground hand-back. These tests use REAL widgets.
"""
import pathlib
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtWidgets import QWidget

from netspeedtray.core import position_manager as pm_mod
from netspeedtray.core.position_manager import PositionManager, WindowState
from netspeedtray.utils.window_state import existing_hwnd

SRC = pathlib.Path(__file__).resolve().parents[2]


def test_pyqt6_has_no_internal_win_id_and_the_app_never_calls_it():
    assert not hasattr(QWidget, "internalWinId")
    callers = [str(p.relative_to(SRC)) for p in SRC.rglob("*.py")
               if "tests" not in p.parts and "internalWinId()" in p.read_text(encoding="utf-8")
               and p.name != "window_state.py"]
    assert callers == []


def test_existing_hwnd_is_zero_until_created_and_never_creates(qtbot):
    w = QWidget()
    qtbot.addWidget(w)
    assert existing_hwnd(w) == 0
    assert existing_hwnd(w) == 0          # still not created by the read
    hwnd = int(w.winId())
    assert hwnd and existing_hwnd(w) == hwnd


def test_restore_owner_while_hidden_reaches_the_owner_set_on_a_real_widget(qtbot):
    w = QWidget()
    qtbot.addWidget(w)
    hwnd = int(w.winId())                 # created, never shown: hidden
    pm = PositionManager(WindowState(config={}, widget=w, taskbar_info=SimpleNamespace(hwnd=0xABC)))
    with patch.object(pm_mod, "win32gui") as win32, \
            patch.object(PositionManager, "_ensure_taskbar_owner", return_value=True) as own:
        win32.IsWindow.return_value = True
        pm.restore_owner_while_hidden()
    own.assert_called_once_with(hwnd)
