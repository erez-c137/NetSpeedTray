"""#695: after a standby Qt's ratio for a 4K @ 175 % screen stayed 1.00 while the taskbar's
GetDpiForMonitor scale was 1.75, and the widget docked ~40 % across the bar (analysis by @Vobank).

Once the two disagree for longer than QT_SCALE_MISMATCH_GRACE_MS, the placement and the drag
constraint convert the taskbar rects with Qt's ratio; inside the grace window (a live scale change,
where Qt lags the OS for a moment) they keep the taskbar's.
"""
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QPoint, QRect, QSize
from PyQt6.QtGui import QScreen

from netspeedtray import constants
from netspeedtray.core.position_manager import PositionCalculator

TRAY_LEFT = 2669            # physical, from the #695 support bundle
WIDGET = (100, 48)
GRACE_S = constants.timeouts.QT_SCALE_MISMATCH_GRACE_MS / 1000.0
GAP = max(constants.config.defaults.DEFAULT_TRAY_OFFSET_X, constants.layout.TRAY_EDGE_MIN_GAP_PX)


def _screen(qt_ratio):
    """A 3840x2160 monitor with an 84 px bottom taskbar, as Qt reports it at ``qt_ratio``."""
    screen = MagicMock(spec=QScreen)
    w, h, bar = round(3840 / qt_ratio), round(2160 / qt_ratio), round(84 / qt_ratio)
    screen.geometry.return_value = QRect(0, 0, w, h)
    screen.availableGeometry.return_value = QRect(0, 0, w, h - bar)
    screen.devicePixelRatio.return_value = qt_ratio
    screen.name.return_value = "DISPLAY1"
    return screen


class _Taskbar:
    def __init__(self, screen, dpi_scale=1.75):
        self.rect = (0, 2076, 3840, 2160)
        self.dpi_scale = dpi_scale
        self.hwnd = 1
        self.tasklist_rect = None
        self.widgets_rect = None
        self.toolbars_rect = None
        self._screen = screen

    def get_edge_position(self):
        return constants.taskbar.edge.BOTTOM

    def get_tray_rect(self):
        return (TRAY_LEFT, 2076, 3840, 2160)

    def get_screen(self, fallback=None):
        return self._screen


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def calc():
    c = PositionCalculator()
    c._clock = _Clock()
    return c


def _place(calc, tb):
    return calc.calculate_position(tb, WIDGET, {"tray_offset_x": constants.config.defaults.DEFAULT_TRAY_OFFSET_X})


def _x_by_tray(scale):
    return round(round(TRAY_LEFT / scale) - WIDGET[0] - GAP)


def test_agreeing_scales_dock_by_the_tray(calc):
    pos = _place(calc, _Taskbar(_screen(1.75)))
    assert pos.x == _x_by_tray(1.75)


def test_mismatch_inside_grace_keeps_the_taskbar_scale(calc):
    """A live scale change: Qt lags for a moment, the OS scale is the right one."""
    tb = _Taskbar(_screen(1.0))
    assert _place(calc, tb).x == _x_by_tray(1.75)
    calc._clock.t += GRACE_S - 0.5
    assert _place(calc, tb).x == _x_by_tray(1.75)


def test_settled_mismatch_places_with_qt_ratio(calc):
    """The #695 state: Qt at 1.00 for good. The widget docks by the tray at physical 2669, not 1525."""
    tb = _Taskbar(_screen(1.0))
    _place(calc, tb)
    calc._clock.t += GRACE_S + 0.1
    pos = _place(calc, tb)
    assert pos.x == _x_by_tray(1.0) == TRAY_LEFT - WIDGET[0] - GAP
    # Centered in the 84 px strip Qt reports at 1.00 (2076..2160), not the 48 px one 84 / 1.75 gives.
    assert pos.y == 2076 + (84 - WIDGET[1]) // 2


def test_agreement_resets_the_grace(calc):
    tb = _Taskbar(_screen(1.0))
    _place(calc, tb)
    calc._clock.t += GRACE_S + 0.1
    assert _place(calc, tb).x == _x_by_tray(1.0)
    # Qt picks 175 % up again: back to the taskbar scale at once...
    tb._screen = _screen(1.75)
    assert _place(calc, tb).x == _x_by_tray(1.75)
    # ...and a fresh disagreement waits out a whole grace window again.
    tb._screen = _screen(1.0)
    calc._clock.t += 1.0
    assert _place(calc, tb).x == _x_by_tray(1.75)
    calc._clock.t += GRACE_S + 0.1
    assert _place(calc, tb).x == _x_by_tray(1.0)


def test_unreadable_qt_ratio_keeps_the_taskbar_scale(calc):
    screen = _screen(1.0)
    screen.devicePixelRatio.return_value = MagicMock()   # not a number
    tb = _Taskbar(screen)
    _place(calc, tb)
    calc._clock.t += GRACE_S + 1
    assert _place(calc, tb).x == _x_by_tray(1.75)


def _drag(calc, tb, x=3500):
    return calc.constrain_drag_position(QPoint(x, 0), tb, QSize(*WIDGET))


def test_drag_limit_inside_grace_uses_the_taskbar_scale(calc):
    tb = _Taskbar(_screen(1.0))
    limit = round(TRAY_LEFT / 1.75) - WIDGET[0] - constants.layout.TRAY_EDGE_MIN_GAP_PX
    assert _drag(calc, tb).x() == limit


def test_settled_mismatch_lets_the_drag_reach_the_tray(calc):
    """#695: 'cannot place it any further right' - the drag stopped at 1525 too."""
    tb = _Taskbar(_screen(1.0))
    _drag(calc, tb)
    calc._clock.t += GRACE_S + 0.1
    res = _drag(calc, tb)
    assert res.x() == TRAY_LEFT - WIDGET[0] - constants.layout.TRAY_EDGE_MIN_GAP_PX
    assert res.y() == 2076 + (84 - WIDGET[1]) // 2
