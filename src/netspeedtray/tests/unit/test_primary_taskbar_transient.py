"""
VM pass 2026-12-25, BUG 1: with "Show on all taskbars" on a multi-monitor setup, an auto-hide toggle
or an Explorer restart re-creates the primary Shell_TrayWnd. For a moment the enumeration holds only
the SECONDARY bars (the primary is not ready - no TrayNotifyWnd yet - or not visible), and
get_taskbar_info() answered ``all_taskbars[0]``: a secondary bar. The main widget docked onto another
monitor's taskbar (log: dock scale 1.0 -> 1.5), drawn over that monitor's mirror, while the mirror
manager - seeing main "provably elsewhere" - built a mirror on the primary; ~0.4-2 s later it came back.

The main widget must only ever dock to the primary (or the preferred) bar; while the primary is
unreadable it gets the hwnd-0 fallback, so holding_for_taskbar keeps its last position (rc.2 W5).
"""
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import QPoint, QRect

from netspeedtray import constants
from netspeedtray.core import position_manager as pm_mod
from netspeedtray.core.position_manager import PositionManager, WindowState
from netspeedtray.utils import taskbar_utils as tu
from netspeedtray.utils.taskbar_utils import TaskbarInfo

PRIMARY_HWND = 197666
SECONDARY_HWND = 3212250


def _screen(name, geo):
    s = MagicMock()
    s.name.return_value = name
    s.geometry.return_value = geo
    s.availableGeometry.return_value = QRect(geo.x(), geo.y(), geo.width(), geo.height() - 48)
    return s


PRIMARY_SCREEN = _screen("DISPLAY1", QRect(0, 0, 1920, 1080))
SECOND_SCREEN = _screen("DISPLAY2", QRect(1920, 0, 1920, 1080))   # 150%: native 1920x1080 at x 1920


def _primary_bar(is_primary=True):
    tb = MagicMock(spec=TaskbarInfo)
    tb.hwnd = PRIMARY_HWND
    tb.tray_hwnd = 4242
    tb.is_primary = is_primary
    tb.screen_name = "DISPLAY1"
    tb.rect = (0, 1032, 1920, 1080)
    tb.dpi_scale = 1.0
    tb.tasklist_rect = None
    tb.widgets_rect = None
    tb.get_tray_rect.return_value = (1694, 1032, 1920, 1080)
    tb.get_edge_position.return_value = constants.taskbar.edge.BOTTOM
    tb.get_screen.return_value = PRIMARY_SCREEN
    return tb


def _secondary_bar():
    tb = MagicMock(spec=TaskbarInfo)
    tb.hwnd = SECONDARY_HWND
    tb.tray_hwnd = None                     # Shell_SecondaryTrayWnd never has a TrayNotifyWnd
    tb.is_primary = False
    tb.screen_name = "DISPLAY2"
    tb.rect = (1920, 1008, 3840, 1080)      # 48 logical px at 150%
    tb.dpi_scale = 1.5
    tb.tasklist_rect = None
    tb.widgets_rect = None
    tb.get_tray_rect.return_value = None
    tb.get_edge_position.return_value = constants.taskbar.edge.BOTTOM
    tb.get_screen.return_value = SECOND_SCREEN
    return tb


@pytest.fixture(autouse=True)
def _reset_log_state():
    tu._primary_missing_logged = False
    tu._last_fallback_log_key = None
    yield
    tu._primary_missing_logged = False


# --- get_taskbar_info -------------------------------------------------------------------------------

def test_primary_missing_never_answers_a_secondary_bar():
    """THE bug: only a secondary bar enumerated -> it was returned as 'the' taskbar."""
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]):
        info = tu.get_taskbar_info()
    assert info.hwnd == 0, "docked the main widget to a secondary bar while the primary was missing"
    assert info.is_primary is True


def test_primary_missing_with_two_secondaries():
    other = _secondary_bar()
    other.hwnd, other.screen_name = 5587, "DISPLAY3"
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar(), other]):
        assert tu.get_taskbar_info().hwnd == 0


def test_primary_present_is_selected_whatever_the_enumeration_order():
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar(), _primary_bar()]):
        assert tu.get_taskbar_info().hwnd == PRIMARY_HWND


def test_primary_bar_found_by_its_tray_when_qt_screen_desyncs():
    """is_primary is Qt's view (screen == primaryScreen); a desync must not lose the real primary
    bar, which is the one with a TrayNotifyWnd."""
    with patch.object(tu, "get_all_taskbar_info",
                      return_value=[_secondary_bar(), _primary_bar(is_primary=False)]):
        assert tu.get_taskbar_info().hwnd == PRIMARY_HWND


def test_preferred_secondary_still_wins():
    with patch.object(tu, "get_all_taskbar_info", return_value=[_primary_bar(), _secondary_bar()]), \
            patch.object(tu.QApplication, "screens", return_value=[PRIMARY_SCREEN, SECOND_SCREEN]):
        assert tu.get_taskbar_info(preferred_screen_name="DISPLAY2").hwnd == SECONDARY_HWND


def test_preferred_primary_missing_holds_instead_of_a_secondary():
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]), \
            patch.object(tu.QApplication, "screens", return_value=[PRIMARY_SCREEN, SECOND_SCREEN]):
        assert tu.get_taskbar_info(preferred_screen_name="DISPLAY1").hwnd == 0


def test_missing_primary_is_logged_once_per_absence(caplog):
    caplog.set_level("INFO", logger=tu.logger.name)
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]):
        for _ in range(5):
            tu.get_taskbar_info()
    assert sum("Primary taskbar not readable" in r.getMessage() for r in caplog.records) == 1
    with patch.object(tu, "get_all_taskbar_info", return_value=[_primary_bar(), _secondary_bar()]):
        tu.get_taskbar_info()
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]):
        tu.get_taskbar_info()
    assert sum("Primary taskbar not readable" in r.getMessage() for r in caplog.records) == 2


# --- free-float must not mistake the transient for a taskbar-less primary ---------------------------

THIRD_SCREEN = _screen("DISPLAY3", QRect(3840, 0, 1920, 480))   # a taskbar-less accessory display


def test_preferred_primary_does_not_free_float_while_its_bar_is_recreated():
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]), \
            patch.object(tu.QApplication, "screens", return_value=[PRIMARY_SCREEN, SECOND_SCREEN]), \
            patch.object(tu.QApplication, "primaryScreen", return_value=PRIMARY_SCREEN):
        assert tu.get_free_float_screen("DISPLAY1") is None


def test_taskbarless_accessory_display_keeps_floating_through_the_primary_gap():
    """#717 review: 3 monitors, the preferred one bar-less (a Xeneon). The primary bar's gap must not
    turn floating off - free-float users never record a real taskbar, so nothing would hold and the
    widget landed at the fallback spot on the primary, re-sized."""
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]), \
            patch.object(tu.QApplication, "screens",
                         return_value=[PRIMARY_SCREEN, SECOND_SCREEN, THIRD_SCREEN]), \
            patch.object(tu.QApplication, "primaryScreen", return_value=PRIMARY_SCREEN):
        assert tu.get_free_float_screen("DISPLAY3") is THIRD_SCREEN


def test_shell_traywnd_wins_over_a_stale_qt_primary_label():
    """#717 review: Qt's primary lags a Windows primary-display change (and an unmatched bar is
    labelled primary); the bar with the TrayNotifyWnd is the real primary."""
    stale = _secondary_bar()
    stale.is_primary = True
    with patch.object(tu, "get_all_taskbar_info", return_value=[stale, _primary_bar(is_primary=False)]):
        assert tu.get_taskbar_info().hwnd == PRIMARY_HWND


def test_the_gap_does_not_log_a_fallback_warning_every_call(caplog):
    caplog.set_level("DEBUG", logger=tu.logger.name)
    with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]):
        for _ in range(5):
            tu.get_taskbar_info()
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


# --- end to end: PositionManager keeps the main widget on the primary bar -----------------------

class _Clock:
    def __init__(self, t=500.0):
        self.t = t

    def monotonic(self):
        return self.t


def test_main_widget_holds_its_spot_on_the_primary_while_the_bar_is_recreated():
    widget = MagicMock()
    widget.width.return_value = 190
    widget.height.return_value = 48
    widget.isVisible.return_value = True
    widget.pos.return_value = QPoint(-1, -1)
    m = PositionManager(WindowState(config={}, widget=widget, taskbar_info=None))
    clock = _Clock()
    with patch.object(pm_mod.time, "monotonic", side_effect=clock.monotonic), \
            patch.object(m, "refresh_float_state", return_value=None):
        with patch.object(tu, "get_all_taskbar_info", return_value=[_primary_bar(), _secondary_bar()]):
            m.update_position()
        assert m._state.taskbar_info.hwnd == PRIMARY_HWND
        docked = widget.move.call_count
        assert docked == 1
        x0 = widget.move.call_args[0][0]
        assert x0 < 1920

        # The auto-hide toggle: Shell_TrayWnd is unreadable for ~2 refreshes.
        for _ in range(2):
            clock.t += 0.5
            with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar()]):
                m.update_position()
            assert m._state.taskbar_info.hwnd != SECONDARY_HWND
        assert widget.move.call_count == docked, \
            "the main widget moved onto the secondary bar: %s" % (widget.move.call_args,)

        clock.t += 0.5
        with patch.object(tu, "get_all_taskbar_info", return_value=[_secondary_bar(), _primary_bar()]):
            m.update_position()
        assert m._state.taskbar_info.hwnd == PRIMARY_HWND
