"""2.3.1 integration of #604 (the left-end pin) with the 2.3 cycle on main.

The two PRs were reviewed against older mains; these pin what the merge had to compose:

* Lock position (#616 / #647) and the pin: Lock stops a pinned widget's drag too (so
  `left_anchor_drag_dx` never changes while locked), and the placement still keeps the pin's
  Widgets-button layout current while the locked spot is applied (the pin outranks the locked x in
  _apply_geometry, so its anchor must not go stale).
* The pinned drop's tray clamp converts with the taskbar's own scale, as _left_anchor_drag_x
  re-clamps it - not with #695's placement scale, which the tray-relative offset uses.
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


def test_pinned_drop_clamp_uses_the_taskbar_scale_not_the_placement_scale():
    """The drop's tray clamp must match _left_anchor_drag_x (taskbar dpi). With #695's placement
    scale out of step (1.25 vs the bar's 1.0) the old composition clamped ~360 px short."""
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
    w.update_config.assert_called_once_with({"left_anchor_drag_dx": 1790 - 85 - TGAP - 100})


# --- the graph beside the numbers (#691) x slack on the right ------------------------------------

def _paint(slack_on_right: bool, position: str, style: str):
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
    })
    renderer = WidgetRenderer(cfg, I18nStrings("en_US"))
    renderer.config.graph_enabled = True
    renderer.config.graph_position = position
    renderer.config.graph_style = style
    metrics = WidgetMetrics(upload_mbps=0.1, download_mbps=1.2, cpu_usage=8.0, gpu_usage=None,
                            net_history=[(0.1, 1.2)] * 30)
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
