"""2.3.1 integration of #604 (the left-end pin) with the 2.3 cycle on main.

The two PRs were reviewed against older mains; these pin what the merge had to compose:

* Lock position (#616 / #647) and the pin: Lock stops a pinned widget's drag too (so
  `left_anchor_drag_dx` never changes while locked), and the placement still keeps the pin's
  Widgets-button layout current while the locked spot is applied (the pin outranks the locked x in
  _apply_geometry, so its anchor must not go stale).
* #695's placement scale (Qt's ratio once it stays out of step with the taskbar's) converts every
  physical rect the pin and the auto-hide ride read - the anchor, the free-left-end test, the
  last-good cache, both tray clamps (drop and placement), the #24 yield's context and the ride step -
  exactly as the tray-side placement does. When the two scales agree nothing changes.
* The graph beside the numbers (#691, left / right, every style) with `slack_on_right`: the readout
  AND its strip hug the anchor; the slack stays on the right.
"""
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import QPoint, QPointF, QRect, Qt
from PyQt6.QtGui import QImage, QMouseEvent, QPainter
from PyQt6.QtWidgets import QApplication, QWidget

from netspeedtray import constants
from netspeedtray.core.input_handler import InputHandler
from netspeedtray.core.position_manager import PositionManager, WindowState

BOTTOM = constants.taskbar.edge.BOTTOM
TGAP = constants.layout.TRAY_EDGE_MIN_GAP_PX


@pytest.fixture(scope="module", autouse=True)
def q_app():
    return QApplication.instance() or QApplication([])


def _screen(left: int = 0, width: int = 1920, height: int = 1080) -> MagicMock:
    scr = MagicMock()
    scr.geometry.return_value = QRect(left, 0, width, height)
    scr.availableGeometry.return_value = QRect(left, 0, width, height - 40)
    scr.name.return_value = f"\\\\_DISPLAY_{left}"
    return scr


def _taskbar(screen: MagicMock, dpi: float = 1.0, tray=(1790, 1040, 1920, 1080)) -> MagicMock:
    info = MagicMock()
    info.hwnd = 5151
    info.dpi_scale = dpi
    info.is_primary = True
    info.get_edge_position.return_value = BOTTOM
    info.get_screen.return_value = screen
    info.get_tray_rect.return_value = tray
    info.tasklist_rect = None
    info.widgets_extent = None
    info.widgets_rect = None
    info.rect = (0, 1032, 1920, 1080)
    info.screen_name = screen.name()
    info.screen_geometry = (0, 0, 1920, 1080)
    info.toolbars_rect = None
    return info


class _DragWidget(QWidget):
    def __init__(self, config):
        super().__init__()
        self._dragging = False
        self.config = config
        self.is_paused = False


def _move_event(global_x: float, global_y: float) -> MagicMock:
    event = MagicMock(spec=QMouseEvent)
    event.buttons.return_value = Qt.MouseButton.LeftButton
    event.button.return_value = Qt.MouseButton.LeftButton
    event.globalPosition.return_value = QPointF(global_x, global_y)
    return event


# --- Lock position x the pin ---------------------------------------------------------------------

def test_lock_blocks_a_pinned_drag_so_the_anchor_offset_never_changes():
    w = _DragWidget({"pin_left_edge": True, "position_locked": True, "left_anchor_drag_dx": 40})
    w.move = MagicMock()
    w.update_config = MagicMock()
    w.setGeometry(100, 100, 85, 48)
    pm = MagicMock()
    pm.constrain_drag.side_effect = lambda p: p
    handler = InputHandler(widget=w, position_manager=pm, tray_manager=MagicMock())
    press = MagicMock(spec=QMouseEvent)
    press.button.return_value = Qt.MouseButton.LeftButton
    press.globalPosition.return_value = QPointF(120.0, 130.0)
    handler.handle_mouse_press(press)
    handler.handle_mouse_move(_move_event(400, 130))
    assert handler._is_dragging is False
    w.move.assert_not_called()
    w.update_config.assert_not_called()
    assert w.config["left_anchor_drag_dx"] == 40


def test_locked_placement_still_refreshes_the_left_anchor_layout(monkeypatch):
    """Lock only stops drags for a pinned widget: the placement pass keeps the Widgets-button box
    current even when the locked spot is what gets applied."""
    scr = _screen()
    info = _taskbar(scr)
    widget = MagicMock()
    widget.width.return_value, widget.height.return_value = 85, 48
    pm = PositionManager(WindowState(config={"pin_left_edge": True, "position_locked": True},
                                     widget=widget, taskbar_info=info))
    calls = []
    monkeypatch.setattr(pm, "_refresh_left_anchor_layout", lambda tb: calls.append(tb))
    monkeypatch.setattr(pm, "_apply_saved_position", lambda: False)
    monkeypatch.setattr(pm, "holding_for_taskbar", lambda tb: False)
    monkeypatch.setattr(pm, "_tray_rect_ready", lambda: True)
    monkeypatch.setattr(pm, "_apply_locked_position", lambda tray_ready=True: True)
    pm.update_position(fresh_taskbar_info=info, _float_refreshed=True)
    assert calls == [info]


def test_pinned_drop_clamp_uses_the_placement_scale():
    """The drop's tray clamp converts with the placement's scale (#695) - the scale the drag
    constraint and _left_anchor_drag_x convert the tray edge with. With the placement at 1.25 and
    the bar at 1.0 the tray's left edge is 1790 / 1.25 = 1432 logical px."""
    w = _DragWidget({"pin_left_edge": True})
    w.resize(85, 48)
    w.pos = MagicMock(return_value=QPoint(1800, 1040))   # dropped past the tray limit
    w.update_config = MagicMock()
    pm = MagicMock()
    pm.is_floating.return_value = False
    pm.left_anchor_spot_x.return_value = 100
    pm.placement_scale.return_value = 1.25
    handler = InputHandler(widget=w, position_manager=pm, tray_manager=MagicMock())
    with patch("netspeedtray.utils.taskbar_utils.get_taskbar_info",
               return_value=_taskbar(_screen(), dpi=1.0)):
        handler._save_dragged_position()
    w.update_config.assert_called_once_with({"left_anchor_drag_dx": round(1790 / 1.25) - 85 - TGAP - 100})


# --- #695 (Qt's ratio stuck at 1.0, the taskbar at 1.75, a 4K panel) x the pin and the ride -------

GAP = constants.layout.LEFT_ANCHOR_GAP_PX
BUTTON_RIGHT = 280          # the weather button's right edge, physical px
NARROW_TRAY = (3300, 2088, 3840, 2160)
WIDE_TRAY = (2669, 2088, 3840, 2160)   # its midpoint / 1.75 falls in the bar's left half


def _setup_695(monkeypatch, tray=NARROW_TRAY, qt_ratio=1.0):
    """A pinned manager on the #695 state: logical geometry == physical (Qt at 1.0) while the
    taskbar reports 1.75. ``qt_ratio=1.75`` is the healthy case on the same panel."""
    monkeypatch.setattr(PositionManager, "_read_taskbar_alignment", staticmethod(lambda: 1))
    monkeypatch.setattr("netspeedtray.utils.taskbar_utils.widgets_button_enabled", lambda: True)
    logical = (round(3840 / qt_ratio), round(2160 / qt_ratio))
    scr = MagicMock()
    scr.geometry.return_value = QRect(0, 0, *logical)
    scr.availableGeometry.return_value = QRect(0, 0, logical[0], logical[1] - round(84 / qt_ratio))
    scr.name.return_value = "\\\\.\\DISPLAY1"
    scr.devicePixelRatio.return_value = qt_ratio
    info = MagicMock()
    info.hwnd = 5151
    info.dpi_scale = 1.75
    info.is_primary = True
    info.get_edge_position.return_value = BOTTOM
    info.get_screen.return_value = scr
    info.get_tray_rect.return_value = tray
    info.tasklist_rect = None
    info.widgets_extent = (10, 2076, BUTTON_RIGHT, 2160)
    info.widgets_rect = None
    info.rect = (0, 2076, 3840, 2160)
    info.toolbars_rect = None
    w = MagicMock()
    w.width.return_value, w.height.return_value = 150, 60
    w.pos.return_value = QPoint(0, 0)
    w.screen.return_value = scr
    w.isVisible.return_value = True
    pm = PositionManager(WindowState(config={"pin_left_edge": True}, widget=w, taskbar_info=info))
    pm._last_applied_geometry = None
    t = [1000.0]
    pm._calculator._clock = lambda: t[0]
    pm.placement_scale(info)
    t[0] += 60.0   # past QT_SCALE_MISMATCH_GRACE_MS
    assert pm.placement_scale(info) == qt_ratio
    return pm, w, scr, info


def _place(pm, scr, x=3000, y=2090):
    with patch("netspeedtray.core.position_manager.QApplication.screenAt", return_value=scr):
        pm._apply_geometry(x, y)
    return pm._state.widget.move.call_args[0][0]


def test_695_pin_sits_clear_of_the_weather_button(monkeypatch):
    pm, w, scr, info = _setup_695(monkeypatch)
    # The button ends at physical 280 = Qt 280 here; at the taskbar's 1.75 it read as 160, ON it.
    assert _place(pm, scr) == BUTTON_RIGHT + GAP


def test_695_wide_tray_does_not_turn_the_pin_off(monkeypatch):
    pm, w, scr, info = _setup_695(monkeypatch, tray=WIDE_TRAY)
    with patch("netspeedtray.core.position_manager.QApplication.screenAt", return_value=scr):
        assert pm.left_anchor_spot_x(info, scr) == BUTTON_RIGHT + GAP
    assert _place(pm, scr) == BUTTON_RIGHT + GAP
    assert pm.is_left_anchored() is True


def test_695_settings_pin_card_judges_the_left_end_in_the_placement_scale(monkeypatch):
    """The Settings grey-out asks left_end_is_free in the placement's scale (the dialog hands the
    page PositionManager.placement_scale): a wide tray must not grey the card while the pin
    applies on the bar."""
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.settings.pages.widget import WidgetPage
    pm, w, scr, info = _setup_695(monkeypatch, tray=WIDE_TRAY)
    page = WidgetPage(I18nStrings("en_US"), on_change=lambda: None,
                      placement_scale_provider=pm.placement_scale)
    with patch("netspeedtray.utils.taskbar_utils.get_taskbar_info", return_value=info), \
            patch("netspeedtray.core.system_events.read_taskbar_alignment", return_value=1):
        page._sync_pin_card()
    assert page._pin_card.isEnabled() is True


def test_695_dialog_hands_the_widget_page_the_placement_scale():
    from netspeedtray.views.settings.dialog import SettingsDialog
    fake = MagicMock()
    fake.parent_widget.position_manager.placement_scale.return_value = 1.0
    assert SettingsDialog._placement_scale(fake, object()) == 1.0
    fake.parent_widget.position_manager.placement_scale.return_value = MagicMock()   # unreadable
    assert SettingsDialog._placement_scale(fake, object()) is None


def test_695_pinned_drop_far_right_does_not_snap_back(monkeypatch):
    """Drop at x = 3000 (left of the tray at 3300 in Qt px): the saved offset must place the widget
    at 3000 again - both clamps (the drop's and the placement's) read the tray in Qt px."""
    pm, w, scr, info = _setup_695(monkeypatch)
    widget = _DragWidget({"pin_left_edge": True})
    widget.resize(150, 60)
    widget.pos = MagicMock(return_value=QPoint(3000, 2090))
    widget.update_config = MagicMock()
    handler = InputHandler(widget=widget, position_manager=pm, tray_manager=MagicMock())
    with patch("netspeedtray.utils.taskbar_utils.get_taskbar_info", return_value=info), \
            patch("netspeedtray.core.position_manager.QApplication.screenAt", return_value=scr):
        handler._save_dragged_position()
    saved = widget.update_config.call_args[0][0]["left_anchor_drag_dx"]
    assert saved == 3000 - (BUTTON_RIGHT + GAP)
    pm._state.config["left_anchor_drag_dx"] = saved
    assert _place(pm, scr) == 3000


def test_695_pinned_offset_still_capped_at_the_tray(monkeypatch):
    pm, w, scr, info = _setup_695(monkeypatch)
    pm._state.config["left_anchor_drag_dx"] = 5000
    assert _place(pm, scr) == NARROW_TRAY[0] - 150 - TGAP


def test_695_pinned_yield_context_is_in_one_coordinate_space(monkeypatch):
    from netspeedtray.core.app_overlap_yield import BUSY, OverlapContext
    pm, w, scr, info = _setup_695(monkeypatch)
    # The OS scale now matches the snapshot: a context, converting with the placement's scale.
    monkeypatch.setattr("netspeedtray.utils.taskbar_utils.current_dpi_for_hwnd", lambda h: 1.75)
    ctx = pm._pinned_overlap_context(info, True, OverlapContext, BUSY)
    assert ctx is not BUSY and ctx is not None
    assert ctx.dpi == 1.0
    assert ctx.widget == (BUTTON_RIGHT + GAP, BUTTON_RIGHT + GAP + 150)
    # The BUSY check stays against the OS scale (as the tray side's): a live OS change is BUSY,
    # and Qt's ratio (1.0) differing from the OS one is not.
    monkeypatch.setattr("netspeedtray.utils.taskbar_utils.current_dpi_for_hwnd", lambda h: 1.5)
    assert pm._pinned_overlap_context(info, True, OverlapContext, BUSY) == BUSY


def test_695_last_good_anchor_is_dropped_when_the_placement_scale_switches(monkeypatch):
    pm, w, scr, info = _setup_695(monkeypatch)
    pm._left_anchor_last_good_store(info, scr, 290, 1.75)   # read before #695 engaged
    assert pm._left_anchor_last_good_get(info, scr, 1.0) is None
    assert pm._left_anchor_last_good_get(info, scr, 1.75) == 290


def test_695_autohide_ride_moves_the_full_slide(monkeypatch):
    from netspeedtray.tests.unit import test_autohide_ride as ride_tests
    w = ride_tests._widget()
    w._autohide_taskbar_info.dpi_scale = 1.75
    w.position_manager.placement_scale.return_value = 1.0
    ride_tests._slide(monkeypatch, w, 10)
    moved = w.move.call_args[0][0]
    assert (moved.x(), moved.y()) == (ride_tests.DOCK[0], ride_tests.DOCK[1] + 10)   # not + 6


def test_scales_agree_the_pin_is_unchanged(monkeypatch):
    """The healthy case on the same panel (Qt 1.75 == taskbar 1.75): every value is what the
    taskbar's own scale gave before #695 reached the pin."""
    pm, w, scr, info = _setup_695(monkeypatch, tray=WIDE_TRAY, qt_ratio=1.75)
    spot = round(BUTTON_RIGHT / 1.75) + GAP
    assert _place(pm, scr) == spot
    pm._state.config["left_anchor_drag_dx"] = 5000
    w.pos.return_value = QPoint(1, 1)
    assert _place(pm, scr) == round(WIDE_TRAY[0] / 1.75) - 150 - TGAP
    from netspeedtray.core.app_overlap_yield import BUSY, OverlapContext
    monkeypatch.setattr("netspeedtray.utils.taskbar_utils.current_dpi_for_hwnd", lambda h: 1.75)
    pm._state.config["left_anchor_drag_dx"] = 0
    ctx = pm._pinned_overlap_context(info, True, OverlapContext, BUSY)
    assert ctx.dpi == 1.75 and ctx.widget == (spot, spot + 150)


# --- the graph beside the numbers (#691) x slack on the right ------------------------------------

def _paint(slack_on_right: bool, position: str, style: str, hide_arrows: bool = False, mark=None):
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.utils.widget_paint import WidgetMetrics, render_widget
    from netspeedtray.utils.widget_renderer import WidgetRenderer

    cfg = dict(constants.config.defaults.DEFAULT_CONFIG)
    cfg.update({
        "widget_display_mode": "side_by_side",
        "speed_display_mode": "always_mbps",
        "monitor_cpu_enabled": True,
        "monitor_gpu_enabled": True,
        "show_hardware_temps": True,
        "show_hardware_power": True,
        "graph_enabled": True,
        "graph_position": position,
        "graph_style": style,
        "hide_arrows": hide_arrows,
    })
    renderer = WidgetRenderer(cfg, I18nStrings("en_US"))
    renderer.config.graph_enabled = True
    renderer.config.graph_position = position
    renderer.config.graph_style = style
    metrics = WidgetMetrics(upload_mbps=0.1, download_mbps=1.2, cpu_usage=8.0, gpu_usage=None,
                            net_history=[(0.1, 1.2)] * 30, conn_mark=mark)
    slot_w = renderer.network_panel_width(0.1, 1.2, renderer.config) + 40
    img = QImage(560, 48, QImage.Format.Format_ARGB32_Premultiplied)
    p = QPainter(img)
    try:
        render_widget(p, QRect(0, 0, 560, 48), renderer, renderer.config, metrics,
                      layout_mode="horizontal", cycle_mode="network_only",
                      network_width=slot_w, slack_on_right=slack_on_right)
    finally:
        p.end()
    strip = renderer.side_graph_rect
    if mark is not None:
        return QRect(renderer.get_content_bounds()), strip, list(renderer.conn_mark_rects)
    return QRect(renderer.get_content_bounds()), (strip.toRect() if strip is not None else None)


@pytest.mark.parametrize("style", list(constants.config.defaults.GRAPH_STYLE_CHOICES))
@pytest.mark.parametrize("position", ["left", "right"])
def test_side_graph_and_readout_hug_the_anchor_when_pinned(position, style):
    margin = constants.renderer.TEXT_MARGIN
    tray_bounds, tray_strip = _paint(False, position, style)
    pin_bounds, pin_strip = _paint(True, position, style)
    assert tray_strip is not None and pin_strip is not None
    # Tray side: the slack is on the left, so the whole block (strip included) is pushed right.
    assert tray_bounds.left() > margin + 20
    # Pinned: the block starts at the left, the spare width sits on the right.
    assert pin_bounds.left() <= margin
    assert pin_bounds.right() < 560 - 20
    # The strip keeps its side of the readout either way, and the same width.
    assert pin_strip.width() == tray_strip.width()
    if position == "left":
        assert pin_strip.left() <= margin
        assert pin_strip.right() < pin_bounds.right()
    else:
        assert pin_strip.left() > pin_bounds.left() + margin
        assert pin_strip.right() == pin_bounds.right()


@pytest.mark.parametrize("style", list(constants.config.defaults.GRAPH_STYLE_CHOICES))
def test_pinned_hide_arrows_left_strip_stays_at_the_left_margin(style):
    """Review of a1a1b944: with Hide arrows the pinned inset pushed the readout right - and the strip,
    placed against the readout, with it, opening a gap beside the weather button. The strip stays
    where it is with arrows on, and the connection rail still fits between it and the readout."""
    lost = constants.renderer.CONN_MARK_LOST
    _b, arrows_strip = _paint(True, "left", style)
    bounds, strip, rails = _paint(True, "left", style, hide_arrows=True, mark=lost)
    assert strip.toRect().left() == arrows_strip.left() <= constants.renderer.TEXT_MARGIN
    assert len(rails) == 1
    rail = rails[0]
    assert strip.right() <= rail.left() and rail.right() <= bounds.right()


@pytest.mark.parametrize("style", list(constants.config.defaults.GRAPH_STYLE_CHOICES))
def test_pinned_hide_arrows_right_strip_keeps_the_inset(style):
    """Only a LEFT strip drops the inset: on the right the readout keeps its margin for the cues."""
    from netspeedtray.utils.widget_paint import _pinned_margin_inset
    bounds, _s = _paint(True, "right", style, hide_arrows=True)
    assert bounds.left() == constants.renderer.TEXT_MARGIN + _pinned_margin_inset(48)


# --- Lock position x the pin: the pin governs, no spot is recorded while pinned -----------------

def _locked_pinned(monkeypatch, config):
    from netspeedtray.tests.unit import test_lock_position_fixed_spot as lock
    monkeypatch.setattr(PositionManager, "_read_taskbar_alignment", staticmethod(lambda: 1))
    monkeypatch.setattr("netspeedtray.utils.taskbar_utils.widgets_button_enabled", lambda: False)
    tb = lock._bottom_bar()
    tb.tasklist_rect = None          # a Win11 bar: the left end is free for the pin
    pm, state, saved = lock._manager(config)
    pm._state.widget.screen.return_value = tb.get_screen()
    monkeypatch.setattr(pm, "_refresh_left_anchor_layout", lambda info: None)   # no UIA probes here
    scr = tb.get_screen()

    def refresh():
        with patch("netspeedtray.core.position_manager.QApplication.screenAt", return_value=scr):
            lock._refresh(pm, tb)
    return pm, state, saved, refresh, tb


def test_lock_while_pinned_records_no_spot(monkeypatch):
    config = {"position_locked": True, "pin_left_edge": True}
    pm, state, saved, refresh, tb = _locked_pinned(monkeypatch, config)
    refresh()
    refresh()
    assert state["pos"].x() == constants.layout.LEFT_ANCHOR_GAP_PX   # the pin places it
    assert saved == []
    assert not config.get("locked_positions")
    # Unpinned (still locked): the spot is recorded then, from where the widget now is.
    config["pin_left_edge"] = False
    refresh()
    assert len(saved) == 1
    assert state["pos"].x() > 1000


def test_spot_recorded_before_pinning_is_kept_and_returned_to(monkeypatch):
    config = {"position_locked": True}
    pm, state, saved, refresh, tb = _locked_pinned(monkeypatch, config)
    refresh()
    spot = state["pos"]
    records = dict(pm._lock_records())
    assert len(saved) == 1
    config["pin_left_edge"] = True
    refresh()
    assert state["pos"].x() == constants.layout.LEFT_ANCHOR_GAP_PX
    assert pm._lock_records() == records
    config["pin_left_edge"] = False
    refresh()
    assert state["pos"] == spot
    assert len(saved) == 1


def test_no_tray_fallback_warning_while_pinned(monkeypatch):
    """A recorded spot that doesn't fit while pinned: the pin places the widget, so the "placing the
    widget by the tray" fallback warning would be false - none is logged."""
    config = {"position_locked": True}
    pm, state, saved, refresh, tb = _locked_pinned(monkeypatch, config)
    refresh()
    config["pin_left_edge"] = True
    monkeypatch.setattr(pm, "_locked_spot",
                        lambda *a, **k: (None, "the locked spot is off the taskbar"))
    pm._logger = MagicMock()
    refresh()
    pm._logger.warning.assert_not_called()
    assert state["pos"].x() == constants.layout.LEFT_ANCHOR_GAP_PX


# --- the anchored flag drives the paint: a change repaints at once ------------------------------

def test_a_change_in_left_anchored_repaints_the_widget(monkeypatch):
    pm, w, scr, info = _setup_695(monkeypatch, qt_ratio=1.75)
    w.update.reset_mock()
    _place(pm, scr)                       # not anchored -> anchored
    assert pm.is_left_anchored() is True
    assert w.update.call_count == 1
    _place(pm, scr, x=3001)               # still anchored: no extra repaint
    assert w.update.call_count == 1
    pm._state.config["pin_left_edge"] = False
    _place(pm, scr, x=1500)               # anchored -> not
    assert pm.is_left_anchored() is False
    assert w.update.call_count == 2


# --- VM pass bug 4: #695 at 150 % (Qt held at 1.0) with the Widgets button icon-only ---------------
# Primary 1920 x 1080 at 150 %, QT_ENABLE_HIGHDPI_SCALING=0: Qt places in physical px while the bar
# reports 1.5. A crowded bar shrinks the Widgets button to its icon, physical 15..81 - the pin's spot
# is 81 + LEFT_ANCHOR_GAP_PX in Qt's px once the grace has run out (QT_SCALE_MISMATCH_GRACE_MS; during
# it every rect converts with the bar's 1.5, by design, so the VM's 81 / 1.5 + 8 = 62 at launch).

COMPACT_BUTTON = (15, 1008, 81, 1080)
VM_TRAY = (1600, 1008, 1920, 1080)


def _vm_screen(left: int = 0, qt_ratio: float = 1.0, name: str = "\\\\.\\DISPLAY1") -> MagicMock:
    scr = MagicMock()
    scr.geometry.return_value = QRect(left, 0, 1920, 1080)
    scr.availableGeometry.return_value = QRect(left, 0, 1920, 1008)
    scr.name.return_value = name
    scr.devicePixelRatio.return_value = qt_ratio
    return scr


def _vm_info(scr, tray=VM_TRAY) -> MagicMock:
    info = MagicMock()
    info.hwnd = 5151
    info.dpi_scale = 1.5
    info.is_primary = True
    info.get_edge_position.return_value = BOTTOM
    info.get_screen.return_value = scr
    info.get_tray_rect.return_value = tray
    info.tasklist_rect = None
    info.widgets_extent = COMPACT_BUTTON
    info.widgets_rect = None
    info.rect = (0, 1008, 1920, 1080)
    info.toolbars_rect = None
    return info


def _vm_manager(monkeypatch, config=None):
    monkeypatch.setattr(PositionManager, "_read_taskbar_alignment", staticmethod(lambda: 1))
    monkeypatch.setattr("netspeedtray.utils.taskbar_utils.widgets_button_enabled", lambda: True)
    monkeypatch.setattr("netspeedtray.utils.taskbar_utils.current_dpi_for_hwnd", lambda h: 1.5)
    scr = _vm_screen()
    info = _vm_info(scr)
    w = MagicMock()
    w.width.return_value, w.height.return_value = 125, 48
    w.pos.return_value = QPoint(0, 0)
    w.screen.return_value = scr
    w.isVisible.return_value = True
    pm = PositionManager(WindowState(config=dict(config or {}, pin_left_edge=True), widget=w,
                                     taskbar_info=info))
    pm._last_applied_geometry = None
    t = [1000.0]
    pm._calculator._clock = lambda: t[0]
    pm.placement_scale(info)
    t[0] += 60.0   # past the grace: Qt's 1.0 governs
    assert pm.placement_scale(info) == 1.0
    return pm, w, scr, info


def _vm_context(pm, info):
    from netspeedtray.core.app_overlap_yield import BUSY, OverlapContext
    return pm._pinned_overlap_context(info, True, OverlapContext, BUSY)


def test_vm_compact_button_pin_spot_in_qt_px(monkeypatch):
    pm, w, scr, info = _vm_manager(monkeypatch)
    assert _place(pm, scr, x=1400, y=1020) == COMPACT_BUTTON[2] + GAP
    ctx = _vm_context(pm, info)
    assert ctx.dpi == 1.0 and ctx.widget == (COMPACT_BUTTON[2] + GAP, COMPACT_BUTTON[2] + GAP + 125)


def test_vm_yield_judges_its_bar_on_that_bars_screen(monkeypatch):
    """The widget sits on another display for a moment (VM bug 1: the main widget lands on a
    secondary bar while auto-hide flips): the #24 yield judging the primary bar must still read the
    primary's screen - not the widget's, whose geometry put the primary's tray in the "left half"
    (no pin at all) while the scale came from the primary."""
    pm, w, scr, info = _vm_manager(monkeypatch)
    w.screen.return_value = _vm_screen(left=1920, qt_ratio=1.5, name="\\\\.\\DISPLAY2")
    ctx = _vm_context(pm, info)
    assert ctx is not None
    assert ctx.dpi == 1.0 and ctx.widget == (COMPACT_BUTTON[2] + GAP, COMPACT_BUTTON[2] + GAP + 125)


def test_vm_yield_clamps_the_drag_with_its_own_bar(monkeypatch):
    """The yield's bar (``_app_overlap_info``) can be fresher than the placement's snapshot: the
    dragged spot's tray clamp reads the yield's bar, not a stale one whose tray sat far left."""
    pm, w, scr, info = _vm_manager(monkeypatch, {"left_anchor_drag_dx": 300})
    stale = _vm_info(scr, tray=(240, 1008, 560, 1080))
    pm._state.taskbar_info = stale
    pm._app_overlap_info = info
    ctx = _vm_context(pm, info)
    spot = COMPACT_BUTTON[2] + GAP
    assert ctx.widget == (spot + 300, spot + 300 + 125)


def test_vm_anchor_and_clamp_convert_on_the_screen_they_measure(monkeypatch):
    """_apply_geometry hands the pin the screen its incoming position falls on. The anchor, the
    free-left-end test and the drag offset's tray clamp all convert with THAT screen's placement
    scale - a screen whose Qt ratio agrees with the bar (1.5) gets the bar's px, even while the bar's
    recorded screen is the stuck one (Qt 1.0): never one screen's geometry with another's scale."""
    pm, w, scr, info = _vm_manager(monkeypatch, {"left_anchor_drag_dx": 5000})
    healthy = _vm_screen(qt_ratio=1.5, name="\\\\.\\DISPLAY9")
    healthy.geometry.return_value = QRect(0, 0, 1280, 720)
    healthy.availableGeometry.return_value = QRect(0, 0, 1280, 672)
    spot = round(COMPACT_BUTTON[2] / 1.5) + GAP
    assert pm.left_anchor_spot_x(info, healthy) == spot
    assert pm._left_anchor_drag_x(spot, healthy) == round(VM_TRAY[0] / 1.5) - 125 - TGAP


def test_an_applied_locked_spot_does_not_ask_for_the_pin_anchor(monkeypatch):
    """Review nit: _apply_locked_position computed the pin's anchor (a free-left-end test, maybe a
    layout snapshot) on every pass, though only the "record nothing" and "spot does not fit" branches
    use it. A recorded spot that applies never asks for it."""
    config = {"position_locked": True}
    pm, state, saved, refresh, tb = _locked_pinned(monkeypatch, config)
    refresh()                                   # records the spot, unpinned
    assert len(saved) == 1
    config["pin_left_edge"] = True              # pinned now: the spot is kept and still applies
    asked = []
    real = pm.left_anchor_spot_x
    monkeypatch.setattr(pm, "left_anchor_spot_x",
                        lambda taskbar_info=None, screen=None: (asked.append(taskbar_info),
                                                                real(taskbar_info, screen))[1])
    refresh()
    assert [a for a in asked if a is not None] == []
    assert state["pos"].x() == constants.layout.LEFT_ANCHOR_GAP_PX   # the pin still places it
