"""
Lock position keeps a docked widget at a fixed spot (2.3, #647).

Before: Lock only blocked dragging. With Free Move off the widget is placed at a fixed distance from
the tray on every reposition (the 1 s refresh, a tray-width change), so it slid each time a tray icon
came or went - "Lock position keeps resetting, and the widget keeps moving". Now, while locked, the
spot is recorded once per screen layout and placement uses it; it still stays on the visible strip,
the app-button yield still hides it (never moves it), side bars lock too, and turning the lock off
goes back to the tray-relative placement.
"""
from unittest.mock import MagicMock, patch

from PyQt6.QtCore import QPoint, QRect

from netspeedtray import constants
from netspeedtray.core.position_manager import PositionManager, WindowState
from netspeedtray.utils.taskbar_utils import TaskbarInfo

W_WIDTH, W_HEIGHT = 190, 48
BOTTOM_TRAY = (1694, 1032, 1920, 1080)
WIDER_TRAY = (1646, 1032, 1920, 1080)     # two more tray icons


def _bottom_bar(tray=BOTTOM_TRAY, screen_w=1920):
    screen = MagicMock()
    screen.name.return_value = "DISPLAY1"
    screen.geometry.return_value = QRect(0, 0, screen_w, 1080)
    screen.availableGeometry.return_value = QRect(0, 0, screen_w, 1032)
    tb = MagicMock(spec=TaskbarInfo)
    tb.hwnd = 2884060
    tb.rect = (0, 1032, screen_w, 1080)
    tb.dpi_scale = 1.0
    tb.tasklist_rect = (651, 1032, 1136, 1080)
    tb.widgets_rect = None
    tb.toolbars_rect = None
    tb.get_tray_rect.return_value = tray
    tb.get_edge_position.return_value = constants.taskbar.edge.BOTTOM
    tb.get_screen.return_value = screen
    return tb


def _left_bar(tray_top=1000):
    """A classic (task-list) LEFT bar: the tray sits at the bottom, the widget just above it."""
    screen = MagicMock()
    screen.name.return_value = "DISPLAY1"
    screen.geometry.return_value = QRect(0, 0, 1920, 1080)
    screen.availableGeometry.return_value = QRect(62, 0, 1858, 1080)
    tb = MagicMock(spec=TaskbarInfo)
    tb.hwnd = 2884060
    tb.rect = (0, 0, 62, 1080)
    tb.dpi_scale = 1.0
    tb.tasklist_rect = (0, 100, 62, 800)
    tb.widgets_rect = None
    tb.toolbars_rect = None
    tb.get_tray_rect.return_value = (0, tray_top, 62, 1080)
    tb.get_edge_position.return_value = constants.taskbar.edge.LEFT
    tb.get_screen.return_value = screen
    return tb


def _key(tb=None):
    """The saved key for a bar's layout (edge|size|scale|display pseudonym)."""
    return PositionManager._lock_key(tb if tb is not None else _bottom_bar())


def _manager(config, width=W_WIDTH, height=W_HEIGHT, settle=None, **kwargs):
    """A widget whose pos() follows move(), like a real QWidget; saves land in ``saved``."""
    widget = MagicMock()
    widget.width.return_value = width
    widget.height.return_value = height
    widget.isVisible.return_value = True
    state = {"pos": QPoint(0, 0)}
    widget.pos.side_effect = lambda: state["pos"]
    widget.move.side_effect = lambda x, y: state.__setitem__("pos", QPoint(x, y))
    pm = PositionManager(WindowState(config=config, widget=widget, taskbar_info=None), **kwargs)
    if settle is None:
        pm._lock_settle_s = 0.0          # these tests are about the spot, not the settle wait (review 4)
    saved = []
    pm.on_lock_persist = saved.append
    return pm, state, saved


def _refresh(pm, tb):
    pm.update_position(fresh_taskbar_info=tb, _float_refreshed=True)


def test_unlocked_widget_follows_the_tray_as_before():
    pm, state, saved = _manager({})
    _refresh(pm, _bottom_bar())
    before = state["pos"]
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    assert state["pos"].x() == before.x() - 48            # slid left with the tray
    assert saved == [] and "locked_positions" not in pm._state.config


def test_locked_widget_stays_put_when_the_tray_shrinks():
    """#647: tray icons going away no longer slide the widget toward the tray."""
    pm, state, saved = _manager({"position_locked": True})   # an old config: no locked_positions key
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    spot = state["pos"]
    _refresh(pm, _bottom_bar())
    assert state["pos"] == spot
    _refresh(pm, _bottom_bar((1742, 1032, 1920, 1080)))     # more icons gone
    assert state["pos"] == spot
    # Recorded once, for this screen layout, and saved through the persist hook.
    assert len(saved) == 1
    (records,) = saved[0].values()
    assert records == {_key(): {"x": spot.x(), "y": spot.y(),
                                                          "w": W_WIDTH, "h": W_HEIGHT}}


def test_turning_the_lock_off_goes_back_to_the_tray_and_forgets_the_spot():
    config = {"position_locked": True}
    pm, state, saved = _manager(config)
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    locked = state["pos"]
    _refresh(pm, _bottom_bar())
    assert state["pos"] == locked
    config["position_locked"] = False
    pm.lock_setting_saved(False)                          # the menu / Settings' Save
    _refresh(pm, _bottom_bar())
    assert state["pos"].x() == locked.x() + 48            # back by the tray
    assert config["locked_positions"] is None and saved[-1] == {"locked_positions": None}
    # On again: the spot is where the widget is NOW, not the old one.
    config["position_locked"] = True
    _refresh(pm, _bottom_bar())
    _refresh(pm, _bottom_bar((1742, 1032, 1920, 1080)))   # the tray shrinks: it stays
    assert state["pos"].x() == locked.x() + 48


def test_a_spot_off_the_taskbar_falls_back_to_the_tray_and_is_kept(caplog):
    key = _key()
    config = {"position_locked": True,
              "locked_positions": {key: {"x": -100, "y": 1032, "w": 190, "h": 48}}}   # left of the screen
    pm, state, saved = _manager(config)
    with caplog.at_level("WARNING"):
        _refresh(pm, _bottom_bar())
        _refresh(pm, _bottom_bar())
    unlocked, _s, _v = _manager({})
    _refresh(unlocked, _bottom_bar())
    assert state["pos"] == unlocked._state.widget.pos()       # the normal tray spot
    assert sum("off the taskbar" in r.getMessage() for r in caplog.records) == 1   # logged once
    assert saved == [] and key in config["locked_positions"]   # kept for when it fits again


def test_the_cross_bar_coordinate_still_follows_the_visible_strip():
    """Only the along-bar coordinate is locked: a thicker bar re-centers the widget in it."""
    pm, state, _saved = _manager({"position_locked": True})
    _refresh(pm, _bottom_bar())
    spot = state["pos"]
    thick = _bottom_bar()
    thick.rect = (0, 1016, 1920, 1080)
    thick.get_screen.return_value.availableGeometry.return_value = QRect(0, 0, 1920, 1016)
    _refresh(pm, thick)
    assert state["pos"].x() == spot.x() and state["pos"].y() == 1016 + (64 - W_HEIGHT) // 2


def test_a_new_screen_layout_records_its_own_spot():
    pm, state, saved = _manager({"position_locked": True})
    _refresh(pm, _bottom_bar())
    _refresh(pm, _bottom_bar(tray=(2254, 1032, 2560, 1080), screen_w=2560))
    assert set(pm._state.config["locked_positions"]) == {_key(),
                                                         _key(_bottom_bar(screen_w=2560))}
    _refresh(pm, _bottom_bar((1742, 1032, 1920, 1080)))           # back on the first layout
    assert state["pos"] == QPoint(*[pm._state.config["locked_positions"][_key()][k]
                                    for k in ("x", "y")])


def test_a_locked_widget_on_a_side_bar_stays_put():
    pm, state, _saved = _manager({"position_locked": True}, width=62, height=60)
    _refresh(pm, _left_bar(950))
    spot = state["pos"]
    _refresh(pm, _left_bar(1000))                                # the tray shrank downward
    assert state["pos"] == spot
    unlocked, ustate, _ = _manager({}, width=62, height=60)
    _refresh(unlocked, _left_bar(950))
    _refresh(unlocked, _left_bar(1000))
    assert ustate["pos"].y() == spot.y() + 50                    # what the lock prevents


def test_the_app_button_yield_sees_one_spot_so_it_hides_instead_of_moving():
    """The yield's two default spots (left of a Widgets button / by the tray) are both the locked spot,
    so it has no second spot to retreat to: covered, it hides the widget where it is."""
    pm, state, _saved = _manager({"position_locked": True})
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    spot = float(state["pos"].x())
    wide = _bottom_bar()                                         # the tray shrank: the spot stays
    assert pm._would_be_x(wide, None, widgets_step=True) == spot
    assert pm._would_be_x(wide, None, widgets_step=False) == spot
    pm._state.config["position_locked"] = False
    assert pm._would_be_x(wide, None, widgets_step=True) != spot


def test_free_move_keeps_its_own_saved_spot_and_records_nothing():
    pm, state, saved = _manager({"position_locked": True, "free_move": True,
                                 "position_x": 400, "position_y": 1030})
    screen = MagicMock()
    screen.geometry.return_value = QRect(0, 0, 1920, 1080)
    screen.name.return_value = "DISPLAY1"
    with patch("netspeedtray.core.position_manager.QApplication.screenAt", return_value=screen):
        _refresh(pm, _bottom_bar())
    assert state["pos"] == QPoint(400, 1030) and saved == []


def test_a_show_on_all_taskbars_copy_is_not_locked():
    pm, state, saved = _manager({"position_locked": True}, app_yield_copy=True)
    _refresh(pm, _bottom_bar())
    before = state["pos"]
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    assert state["pos"].x() == before.x() - 48 and saved == []


def test_reset_position_relocks_at_the_default_spot():
    config = {"position_locked": True}
    pm, state, saved = _manager(config)
    tb = _bottom_bar()
    _refresh(pm, tb)
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    locked = state["pos"]
    pm._state.taskbar_info = _bottom_bar(WIDER_TRAY)
    pm.ensure_topmost = MagicMock()
    with patch("netspeedtray.core.position_manager.get_taskbar_info", return_value=_bottom_bar(WIDER_TRAY)):
        pm.reset_to_default()
    assert state["pos"].x() == 1646 - 8 - W_WIDTH          # the default spot by today's wider tray
    rec = config["locked_positions"][_key()]
    assert (rec["x"], rec["y"]) == (state["pos"].x(), state["pos"].y())


def test_the_new_key_is_in_the_defaults_the_schema_and_reset_alls_keep_list():
    from netspeedtray.views.settings.dialog import SettingsDialog
    defaults = constants.config.defaults
    assert defaults.DEFAULT_CONFIG["locked_positions"] is None
    assert defaults.VALIDATION_SCHEMA["locked_positions"]["default"] is None
    assert "locked_positions" in SettingsDialog.RESET_ALL_KEEPS


# --- a locked widget never covers the tray (coordinator, #647 follow-up) ------------------------------

KEY = _key()


def test_a_tray_that_grows_into_the_spot_pushes_it_aside_by_the_overlap_plus_the_gap():
    pm, state, saved = _manager({"position_locked": True})
    _refresh(pm, _bottom_bar())
    spot = state["pos"]
    assert spot.x() + W_WIDTH == 1694 - 8                        # the default spot: the normal 8 px gap
    _refresh(pm, _bottom_bar(WIDER_TRAY))                         # the tray's left edge: 1694 -> 1646
    overlap = (spot.x() + W_WIDTH) - (1646 - 8)
    assert overlap == 48 and state["pos"] == QPoint(spot.x() - overlap, spot.y())
    assert state["pos"].x() + W_WIDTH == 1646 - 8                 # exactly the normal gap, never on the tray
    rec = pm._state.config["locked_positions"][KEY]
    assert (rec["x"], rec["y"]) == (spot.x(), spot.y()) and len(saved) == 1   # the saved spot is untouched


def test_when_the_tray_shrinks_again_the_widget_returns_to_the_saved_spot():
    pm, state, saved = _manager({"position_locked": True})
    _refresh(pm, _bottom_bar())
    spot = state["pos"]
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    assert state["pos"] != spot
    _refresh(pm, _bottom_bar())
    assert state["pos"] == spot and len(saved) == 1


def test_a_spot_far_from_the_tray_never_moves_when_the_tray_grows_by_less_than_the_distance():
    config = {"position_locked": True, "locked_positions": {KEY: {"x": 1000, "y": 1032, "w": W_WIDTH, "h": W_HEIGHT}}}
    pm, state, saved = _manager(config)
    _refresh(pm, _bottom_bar())
    spot = state["pos"]
    assert spot.x() == 1000
    # The widget's right edge is at 1190: the tray may grow to 1190 + 8 without touching it.
    for tray_left in (1646, 1400, 1198):
        _refresh(pm, _bottom_bar((tray_left, 1032, 1920, 1080)))
        assert state["pos"] == spot
    _refresh(pm, _bottom_bar((1197, 1032, 1920, 1080)))          # one px more: one px aside
    assert state["pos"].x() == 999 and saved == []


def test_on_a_side_bar_a_growing_tray_pushes_it_up_and_a_shrinking_one_lets_it_back():
    pm, state, _saved = _manager({"position_locked": True}, width=62, height=60)
    _refresh(pm, _left_bar(1000))
    spot = state["pos"]
    gap = constants.config.defaults.DEFAULT_TRAY_OFFSET_Y      # a classic side bar's normal gap
    assert spot.y() + 60 == 1000 - gap
    _refresh(pm, _left_bar(950))                                 # the tray grew upward by 50
    assert state["pos"] == QPoint(spot.x(), 950 - gap - 60)
    _refresh(pm, _left_bar(1000))
    assert state["pos"] == spot


# --- review fixes (#647 follow-up) ---------------------------------------------------------------------

def test_a_tray_that_grows_far_past_the_widget_never_lets_it_land_on_the_tray():
    """Review 1: the step-aside only ran while the widget's left edge was still left of the tray, so a
    tray that grew past it put the widget back ON the tray. Any reach into the gap steps it aside."""
    pm, state, _saved = _manager({"position_locked": True}, width=60)
    _refresh(pm, _bottom_bar())
    assert (state["pos"].x(), state["pos"].x() + 60) == (1626, 1686)
    for tray_left in (1626, 1600, 1500, 1200):
        _refresh(pm, _bottom_bar((tray_left, 1032, 1920, 1080)))
        assert state["pos"].x() + 60 == tray_left - 8, tray_left


def test_on_a_side_bar_a_tray_that_grows_far_past_the_widget_still_pushes_it():
    pm, state, _saved = _manager({"position_locked": True}, width=62, height=60)
    _refresh(pm, _left_bar(1000))
    gap = constants.config.defaults.DEFAULT_TRAY_OFFSET_Y
    for tray_top in (937, 900, 700):
        _refresh(pm, _left_bar(tray_top))
        assert state["pos"].y() + 60 == tray_top - gap, tray_top


def test_settings_preview_of_lock_off_then_cancel_keeps_the_same_spot():
    """Review 2: the live preview of "off" wiped the spots (and saved that); Cancel then re-recorded
    the spot at the tray - #647 again. Only a SAVED off drops them now."""
    config = {"position_locked": True}
    pm, state, saved = _manager(config)
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    spot = state["pos"]
    records = dict(config["locked_positions"])
    config["position_locked"] = False                     # Settings' preview: off
    _refresh(pm, _bottom_bar())
    assert state["pos"].x() == spot.x() + 48              # previews the unlocked placement
    assert config["locked_positions"] == records and len(saved) == 1   # nothing dropped or saved
    config["position_locked"] = True                      # Cancel / Don't save - or the switch on again
    _refresh(pm, _bottom_bar())
    assert state["pos"] == spot and config["locked_positions"] == records


def test_lock_off_saved_from_settings_drops_the_spots_but_a_preview_does_not():
    import types
    from netspeedtray.core.config_controller import ConfigController
    widget = types.SimpleNamespace(config={"position_locked": True}, position_manager=MagicMock())
    cc = ConfigController(widget, MagicMock())
    cc.apply_all_settings = MagicMock()
    cc.handle_settings_changed({"position_locked": False}, save_to_disk=False)
    widget.position_manager.lock_setting_saved.assert_not_called()
    cc.handle_settings_changed({"position_locked": False}, save_to_disk=True)
    widget.position_manager.lock_setting_saved.assert_called_once_with(False)


def test_saved_off_at_startup_drops_leftover_spots():
    config = {"position_locked": False,
              "locked_positions": {_key(): {"x": 1, "y": 2, "w": 3, "h": 4}}}
    pm, _state, saved = _manager(config)
    _refresh(pm, _bottom_bar())
    assert config["locked_positions"] is None and saved == [{"locked_positions": None}]


def test_a_spot_recorded_while_settings_saves_never_reverts_the_saved_settings(qtbot):
    """Review 3: Save writes the settings, then applies them; that apply places the widget, which can
    record (or drop) a lock spot, saved through save_config_keys. With Settings still on screen that
    wrote the dialog's BASELINE plus the spot - the settings just saved went back on disk."""
    import types
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.settings.dialog import SettingsDialog
    from netspeedtray.views.widget.main import NetworkSpeedWidget as NSW
    from PyQt6.QtCore import Qt

    defaults = dict(constants.config.defaults.DEFAULT_CONFIG)
    disk = []
    manager = MagicMock()
    manager.save.side_effect = lambda cfg: disk.append(dict(cfg))
    fake = types.SimpleNamespace(config=dict(defaults), logger=MagicMock())

    def update_config(updates, save_to_disk=True, apply_and_repaint=True):
        fake.config.update(updates)
        if save_to_disk:
            manager.save(dict(fake.config))
    fake.config_controller = types.SimpleNamespace(update_config=update_config, config_manager=manager)
    fake.save_config_keys = types.MethodType(NSW.save_config_keys, fake)

    def handle_settings_changed(updated, save_to_disk=True):
        fake.config.update(updated)
        if save_to_disk:
            manager.save(dict(fake.config))
        # apply_all_settings -> update_position: Lock just turned on records its spot.
        if fake.config.get("position_locked"):
            fake.save_config_keys({"locked_positions": {"k": {"x": 1, "y": 2, "w": 3, "h": 4}}})
    fake.handle_settings_changed = handle_settings_changed
    fake.toggle_startup = lambda on: None

    dlg = SettingsDialog(main_widget=fake, config=dict(defaults), version="2.3.0", i18n=I18nStrings("en_US"),
                         available_interfaces=["Ethernet"], is_startup_enabled=False)
    dlg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    qtbot.addWidget(dlg)
    fake.settings_dialog = dlg
    dlg.show()
    dlg.widget_page.position_locked.setChecked(True)      # Lock on + Save inside the 250 ms throttle
    dlg.save_button.click()
    assert disk and disk[-1]["position_locked"] is True, disk[-1].get("position_locked")
    assert disk[-1]["locked_positions"] == {"k": {"x": 1, "y": 2, "w": 3, "h": 4}}


def test_no_spot_is_recorded_in_the_first_seconds_after_start():
    """Review 4: sign-in / first launch after an upgrade with Lock on - the first tick's layout can be
    an early one (a Widgets probe still out). The widget is placed normally until it settles."""
    import time
    pm, state, saved = _manager({"position_locked": True}, settle=True)
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    assert saved == [] and not pm._state.config.get("locked_positions")
    pm._lock_started_at = time.monotonic() - 10                 # settled
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    assert len(saved) == 1
    spot = state["pos"]
    _refresh(pm, _bottom_bar())
    assert state["pos"] == spot


def test_no_spot_is_recorded_while_the_taskbar_settles_or_a_probe_is_out():
    import time
    from netspeedtray.utils import taskbar_utils
    pm, state, saved = _manager({"position_locked": True}, settle=True)
    pm._lock_started_at = time.monotonic() - 10
    pm._layout_settle_ts = time.monotonic()                     # a dock / tray change just now
    _refresh(pm, _bottom_bar())
    assert saved == []
    pm._layout_settle_ts = time.monotonic() - 10
    pm._side_placement_provisional = True
    _refresh(pm, _bottom_bar())
    assert saved == []
    pm._side_placement_provisional = False
    with patch.object(taskbar_utils, "taskbar_layout_probe_pending", return_value=True):
        _refresh(pm, _bottom_bar())
    assert saved == []
    with patch.object(taskbar_utils, "taskbar_layout_interim", return_value=True):
        _refresh(pm, _bottom_bar())
    assert saved == []
    _refresh(pm, _bottom_bar())
    assert len(saved) == 1


def test_a_widgets_button_beside_the_tray_counts_as_part_of_the_tray_end():
    """Review 5: on a left-aligned bar the Win11 Widgets button sits beside the tray and the normal
    spot steps left of it; a locked widget must keep clear of it the same way when it grows (the
    weather text gets longer) - never sit on it."""
    def bar(w_left):
        tb = _bottom_bar()
        tb.widgets_extent = (w_left, 1032, 1690, 1080)
        return tb
    pm, state, _saved = _manager({"position_locked": True})
    _refresh(pm, bar(1600))
    spot = state["pos"]
    assert spot.x() + W_WIDTH == 1600 - 8                       # the normal spot: left of the button
    _refresh(pm, bar(1540))                                      # the button grew leftward by 60
    assert state["pos"].x() + W_WIDTH == 1540 - 8
    _refresh(pm, bar(1600))
    assert state["pos"] == spot


def test_on_a_native_side_bar_the_tray_end_includes_a_widgets_button_beside_it():
    from netspeedtray.core import position_manager as pm_mod
    from netspeedtray.core.position_manager import SideBarGeometry
    geo = SideBarGeometry(bar_top=0.0, tray_top=1000.0, limit_top=0.0, apps_top=None, apps_bottom=None,
                          end_top=940.0)
    tb = _left_bar()
    with patch.object(pm_mod, "side_bar_geometry", return_value=geo):
        assert PositionManager._tray_edge_toward_widget(tb, constants.taskbar.edge.LEFT) == \
            (940.0, constants.layout.TRAY_EDGE_MIN_GAP_PX)


def test_the_saved_key_never_holds_the_raw_display_name():
    assert "DISPLAY1" not in _key() and _key().startswith("bottom|1920x1080|1.00|")


def test_a_renumbered_display_keeps_its_spot():
    """Review 6: Windows renumbers displays after a dock or a driver change - the spot saved for the
    same edge, size and scale is found by the layout, the name being only a tiebreak."""
    pm, state, saved = _manager({"position_locked": True})
    _refresh(pm, _bottom_bar(WIDER_TRAY))
    spot = state["pos"]
    renamed = _bottom_bar()
    renamed.get_screen.return_value.name.return_value = "DISPLAY7"
    _refresh(pm, renamed)
    assert state["pos"] == spot
    assert list(pm._state.config["locked_positions"]) == [_key(renamed)]   # re-keyed, not duplicated


def test_eviction_drops_the_least_recently_used_layout_not_the_home_one():
    pm, state, saved = _manager({"position_locked": True})
    _refresh(pm, _bottom_bar(WIDER_TRAY))                         # home, locked with a wide tray
    home = state["pos"]
    for w in range(2000, 2000 + PositionManager._LOCK_MAX_RECORDS * 10, 10):
        _refresh(pm, _bottom_bar(tray=(w - 300, 1032, w, 1080), screen_w=w))   # RDP sizes
        _refresh(pm, _bottom_bar())                               # back home in between (narrower tray)
        assert state["pos"] == home, w                            # the home spot, never re-recorded
    keys = list(pm._state.config["locked_positions"])
    assert len(keys) == PositionManager._LOCK_MAX_RECORDS and _key() in keys
    assert _key(_bottom_bar(screen_w=2000)) not in keys           # the oldest unused one went


def test_on_a_native_side_bar_app_buttons_that_reach_the_spot_move_it_clear_until_they_leave():
    """Review 7: a native side bar has no hide-when-covered (the #24 yield is top/bottom only); its
    automatic placement moves the widget away from the apps (here: into the top gap). A locked widget
    the app buttons reach takes that placement until they leave, then returns to its spot."""
    from netspeedtray.core import position_manager as pm_mod
    from netspeedtray.core.position_manager import SideBarGeometry

    def geo(apps_bottom):
        return SideBarGeometry(bar_top=0.0, tray_top=1000.0, limit_top=0.0, apps_top=200.0,
                               apps_bottom=apps_bottom)
    tb = _left_bar()
    config = {"position_locked": True, "locked_positions": {_key(tb): {"x": 0, "y": 932, "w": 62, "h": 60}}}
    pm, state, _saved = _manager(config, width=62, height=60)
    unlocked, ustate, _ = _manager({}, width=62, height=60)
    reached = geo(960.0)
    decide = patch.object(PositionManager, "_side_placement_for",          # the automatic decision
                          lambda self, info, h: pm_mod.choose_side_placement(reached, h))
    with patch.object(pm_mod, "side_bar_geometry", return_value=reached), decide:   # apps reach the spot
        _refresh(pm, tb)
        _refresh(unlocked, tb)
        assert ustate["pos"].y() < 200                              # the automatic placement: the top gap
        assert state["pos"] == ustate["pos"]
        assert config["locked_positions"]                           # the spot is kept
    with patch.object(pm_mod, "side_bar_geometry", return_value=geo(500.0)):   # they left
        _refresh(pm, tb)
        assert state["pos"].y() == 932


# --- the Win11 Widgets button on a CENTERED bar (2.3.0-alpha.1 VM pass) -------------------------------
# The VM's default Windows 11 taskbar: 1920x1080 at 100%, centered, the Widgets/weather button at the far
# left, a 91 px widget. The tray's left edge is at 1712, or 1616 with three more icons. Every spot it
# recorded logged "the locked spot is off the taskbar" in the same second: the far-left button was taken
# as the tray end, so the widget "stepped aside" to a negative x and fell back to the tray-following
# placement for good, and it still slid when the icons went away.

VM_W = 91
VM_TRAY = (1712, 1032, 1920, 1080)
VM_TRAY_3_ICONS = (1616, 1032, 1920, 1080)
VM_WIDGETS_FAR_LEFT = (0, 1032, 160, 1080)


def _vm_bar(tray=VM_TRAY, widgets=VM_WIDGETS_FAR_LEFT, left_aligned=False):
    tb = _bottom_bar(tray)
    tb.widgets_extent = widgets
    tb.tasklist_rect = (widgets[2] if widgets else 0, 1032, 700, 1080) if left_aligned else (690, 1032, 1230, 1080)
    return tb


def test_vm_centered_bar_with_widgets_on_locks_at_once_without_the_off_taskbar_warning(caplog):
    pm, state, saved = _manager({"position_locked": True}, width=VM_W)
    with caplog.at_level("INFO"):
        _refresh(pm, _vm_bar())
        _refresh(pm, _vm_bar())
    assert state["pos"].x() == 1613 and len(saved) == 1
    assert not any("off the taskbar" in r.getMessage() for r in caplog.records)
    _refresh(pm, _vm_bar(VM_TRAY_3_ICONS))                       # three icons: pushed aside by the overlap
    assert state["pos"].x() == 1517
    _refresh(pm, _vm_bar())                                       # gone again: back on the spot
    assert state["pos"].x() == 1613


def test_vm_repro_a_spot_recorded_with_three_icons_stays_when_they_go(caplog):
    """The report's steps 2-3: recorded at x=1517 with three tray icons, the widget slid back to 1613
    when they went away. Locked, it stays at 1517."""
    pm, state, saved = _manager({"position_locked": True}, width=VM_W)
    with caplog.at_level("WARNING"):
        _refresh(pm, _vm_bar(VM_TRAY_3_ICONS))
        assert state["pos"].x() == 1517
        _refresh(pm, _vm_bar())
    assert state["pos"].x() == 1517
    assert pm._state.config["locked_positions"][KEY]["x"] == 1517 and len(saved) == 1
    assert not any("off the taskbar" in r.getMessage() for r in caplog.records)


def test_vm_centered_bar_with_widgets_hidden_still_locks():
    pm, state, _saved = _manager({"position_locked": True}, width=VM_W)
    _refresh(pm, _vm_bar(VM_TRAY_3_ICONS, widgets=None))
    _refresh(pm, _vm_bar(widgets=None))
    assert state["pos"].x() == 1517


def test_vm_left_aligned_bar_keeps_the_widget_left_of_the_widgets_button_as_the_tray_grows():
    """Left-aligned, the Widgets button sits beside the tray and moves with it: the locked widget steps
    left of the button (the normal placement's own step) and returns when the tray shrinks."""
    def bar(tray_left):
        return _vm_bar((tray_left, 1032, 1920, 1080),
                       widgets=(tray_left - 84, 1032, tray_left - 4, 1080), left_aligned=True)
    unlocked, ustate, _ = _manager({}, width=VM_W)
    _refresh(unlocked, bar(1604))
    pm, state, _saved = _manager({"position_locked": True}, width=VM_W)
    _refresh(pm, bar(1604))
    assert state["pos"] == ustate["pos"] and state["pos"].x() == 1520 - 8 - VM_W
    _refresh(pm, bar(1508))                                       # three icons: the button moved left with the tray
    assert state["pos"].x() + VM_W == 1424 - constants.layout.WIDGETS_BUTTON_MIN_GAP_PX
    _refresh(pm, bar(1604))
    assert state["pos"].x() == 1520 - 8 - VM_W


def test_a_widgets_button_left_of_the_locked_widget_is_not_the_tray_end():
    """Unit view: on a top/bottom bar the tray end is the tray itself, wherever the Widgets button is."""
    for widgets in (VM_WIDGETS_FAR_LEFT, (1600, 1032, 1700, 1080)):
        assert PositionManager._tray_edge_toward_widget(_vm_bar(widgets=widgets), constants.taskbar.edge.BOTTOM) \
            == (1712.0, max(constants.config.defaults.DEFAULT_TRAY_OFFSET_X, constants.layout.TRAY_EDGE_MIN_GAP_PX))


def test_the_tray_end_keeps_the_placement_scale():
    """#702's ``scale`` still drives the conversion (placement_scale, #695)."""
    tb = _vm_bar((3424, 2064, 3840, 2160), widgets=None)
    tb.dpi_scale = 1.5
    assert PositionManager._tray_edge_toward_widget(tb, constants.taskbar.edge.BOTTOM, 2.0)[0] == 1712.0
