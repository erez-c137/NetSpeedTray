"""#695: after a standby Qt's ratio for a 4K @ 175 % screen stayed 1.00 while the taskbar's
GetDpiForMonitor scale was 1.75, and the widget docked ~40 % across the bar (analysis by @Vobank).

Once the two disagree for longer than QT_SCALE_MISMATCH_GRACE_MS, the placement and the drag
constraint convert the taskbar rects with Qt's ratio; inside the grace window (a live scale change,
where Qt lags the OS for a moment) they keep the taskbar's. The grace is for a screen whose scales
agreed before (a live change, the standby); one out of step from the first look (VM pass 4:
QT_ENABLE_HIGHDPI_SCALING=0) uses Qt's ratio at once.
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
    c._scale_agreed.add("DISPLAY1")   # the scales agreed before the standby / the live change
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


# --- Lock position (#647) on the #695 screen: the reporter's widget was locked by the tray ---------

from types import SimpleNamespace
from unittest.mock import patch

from netspeedtray.core.input_handler import InputHandler
from netspeedtray.core.position_manager import PositionManager, WindowState
from netspeedtray.utils.taskbar_utils import TaskbarInfo


def _locked_bar(qt_ratio):
    tb = MagicMock(spec=TaskbarInfo)
    tb.hwnd = 2884060
    tb.rect = (0, 2076, 3840, 2160)
    tb.dpi_scale = 1.75
    tb.tasklist_rect = None
    tb.widgets_rect = None
    tb.toolbars_rect = None
    tb.get_tray_rect.return_value = (TRAY_LEFT, 2076, 3840, 2160)
    tb.get_edge_position.return_value = constants.taskbar.edge.BOTTOM
    tb.get_screen.return_value = _screen(qt_ratio)
    return tb


def _locked_manager(config):
    widget = MagicMock()
    widget.width.return_value, widget.height.return_value = WIDGET
    widget.isVisible.return_value = True
    widget._dragging = False
    state = {"pos": QPoint(0, 0)}
    widget.pos.side_effect = lambda: state["pos"]
    widget.move.side_effect = lambda x, y: state.__setitem__("pos", QPoint(x, y))
    pm = PositionManager(WindowState(config=config, widget=widget, taskbar_info=None))
    pm._lock_settle_s = 0.0
    pm._calculator._clock = _Clock()
    pm._calculator._scale_agreed.add("DISPLAY1")   # the scales agreed before the standby
    saved = []
    pm.on_lock_persist = saved.append
    return pm, state, saved


def _refresh(pm, tb):
    pm.update_position(fresh_taskbar_info=tb, _float_refreshed=True)


def test_locked_widget_records_no_spot_while_the_scales_settle_then_docks_by_the_tray():
    """After the standby: no spot is recorded from the not-yet-trusted placement, and once the grace
    runs out the locked widget is recorded - and stays - by the tray, not at ~40 % of the bar."""
    config = {"position_locked": True}
    pm, state, saved = _locked_manager(config)
    tb = _locked_bar(1.0)
    _refresh(pm, tb)
    pm._calculator._clock.t += GRACE_S - 1
    _refresh(pm, tb)
    assert saved == []                                     # inside the grace: nothing recorded
    pm._calculator._clock.t += 1.5
    _refresh(pm, tb)
    by_tray = TRAY_LEFT - WIDGET[0] - GAP
    assert state["pos"].x() == by_tray
    (records,) = saved[-1].values()
    assert [r["x"] for r in records.values()] == [by_tray]
    _refresh(pm, tb)
    assert state["pos"].x() == by_tray


def test_locked_spot_steps_clear_of_the_tray_with_qt_ratio():
    """A spot recorded in the stuck state that the tray grows into steps aside by the tray's real
    left edge (2669 physical = 2669 logical at Qt's 1.00), not by 2669 / 1.75."""
    tb = _locked_bar(1.0)
    spot = {"x": 2620, "y": 2094, "w": WIDGET[0], "h": WIDGET[1]}
    # Under both scales' keys, so this pins the tray edge itself, not which record is found.
    config = {"position_locked": True,
              "locked_positions": {PositionManager._lock_key(tb, s): dict(spot) for s in (1.0, 1.75)}}
    pm, state, _saved = _locked_manager(config)
    _refresh(pm, tb)
    pm._calculator._clock.t += GRACE_S + 0.1
    _refresh(pm, tb)
    assert state["pos"].x() == TRAY_LEFT - GAP - WIDGET[0]


def test_drop_offset_is_measured_with_the_placement_scale():
    """A drop by the tray in the stuck state saves the offset the placement will re-apply there."""
    widget = SimpleNamespace(config={}, pos=lambda: QPoint(2500, 2094), width=lambda: WIDGET[0],
                             update_config=MagicMock())
    pm = MagicMock()
    pm.is_floating.return_value = False
    pm.placement_scale.return_value = 1.0
    fake = SimpleNamespace(widget=widget, position_manager=pm, logger=MagicMock())
    with patch("netspeedtray.utils.taskbar_utils.get_taskbar_info", return_value=_locked_bar(1.0)):
        InputHandler._save_dragged_position(fake)
    (updates,), _ = widget.update_config.call_args
    assert updates["tray_offset_x"] == TRAY_LEFT - 2500 - WIDGET[0]


# --- out of step from the first look (VM pass 4, QT_ENABLE_HIGHDPI_SCALING=0) ----------------------

def test_a_screen_out_of_step_from_the_start_uses_qt_ratio_at_once():
    """Under QT_ENABLE_HIGHDPI_SCALING=0 Qt's ratio is 1.0 on a 150 % screen for the whole session:
    there is no live change to wait for. The first 5 s used to place the widget at physical / 1.5 -
    while Qt's logical px ARE physical px - and the #24 yield judged that spot, converted at 1.5,
    against a width in Qt's px (mixed units)."""
    c = PositionCalculator()
    c._clock = _Clock()
    tb = _Taskbar(_screen(1.0), dpi_scale=1.5)
    assert c.placement_scale(tb, tb.get_screen()) == 1.0
    assert _place(c, tb).x == TRAY_LEFT - WIDGET[0] - GAP     # by the tray at Qt's (physical) px
    # Only the Lock-position record waits out the grace (it may still be a transient: see below).
    assert c.scale_settling(tb, tb.get_screen()) is True
    c._clock.t += GRACE_S + 0.1
    assert c.scale_settling(tb, tb.get_screen()) is False
    assert c.placement_scale(tb, tb.get_screen()) == 1.0


def test_a_live_change_on_a_screen_that_agreed_still_waits_the_grace():
    c = PositionCalculator()
    c._clock = _Clock()
    tb = _Taskbar(_screen(1.5), dpi_scale=1.5)
    assert c.placement_scale(tb, tb.get_screen()) == 1.5
    tb.dpi_scale = 1.75                                     # OS first, Qt a moment later
    assert c.placement_scale(tb, tb.get_screen()) == 1.75
    assert c.scale_settling(tb, tb.get_screen()) is True


def test_a_healthy_second_screen_does_not_reset_the_stuck_one(calc):
    """The tracker is per screen: checking a screen whose scales agree (a second monitor) between
    the stuck screen's ticks must not restart the stuck screen's grace, or it would never settle."""
    stuck = _Taskbar(_screen(1.0))
    healthy_screen = _screen(1.75)
    healthy_screen.name.return_value = "DISPLAY2"
    healthy = _Taskbar(healthy_screen)
    for _ in range(int(GRACE_S) + 2):
        assert calc.placement_scale(healthy, healthy_screen) == 1.75
        calc.placement_scale(stuck, stuck.get_screen())
        calc._clock.t += 1.0
    assert calc.placement_scale(stuck, stuck.get_screen()) == 1.0


def test_the_yield_judges_in_qt_px_from_the_first_look():
    """The #24 yield converts the UIA group with PositionManager.placement_scale - the scale the
    widget span it is compared with was placed with. Out of step from the start, that is Qt's at once:
    one coordinate space for both sides of the judgement."""
    pm = PositionManager(WindowState(config={}, widget=MagicMock(), taskbar_info=None))
    pm._calculator._clock = _Clock()
    tb = _locked_bar(1.0)
    tb.dpi_scale = 1.5
    assert pm.placement_scale(tb) == 1.0


def test_a_locked_widget_first_seen_mid_change_records_no_spot_at_the_transient_scale():
    """The app starts in the middle of a live scale change on a screen it never saw agreeing: placed
    with Qt's ratio at once (no placement change), but the Lock-position record waits while the scales
    disagree inside the grace. If Qt catches up, the spot is recorded at the settled scale only."""
    config = {"position_locked": True}
    pm, state, saved = _locked_manager(config)
    pm._calculator._scale_agreed.clear()                    # never seen agreeing: the launch landed mid-change
    tb = _locked_bar(1.0)
    _refresh(pm, tb)
    assert state["pos"].x() == TRAY_LEFT - WIDGET[0] - GAP  # placed with Qt's (1.0) from the first look
    pm._calculator._clock.t += GRACE_S - 1
    _refresh(pm, tb)
    assert saved == []                                      # transient: nothing recorded
    tb.get_screen.return_value = _screen(1.75)              # Qt caught up: the change is over
    _refresh(pm, tb)
    (records,) = saved[-1].values()
    assert list(records) == [PositionManager._lock_key(tb, 1.75)]   # keyed at the settled scale
