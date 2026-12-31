"""Auto-hide taskbar ride-along (#135): the bar geometry helpers, the state machine in
core/autohide_ride.py, the visibility gate's auto-hide check, and the widget's wiring of it all
(_on_taskbar_moved, the hook's attach / detach, the refresh tick, the fullscreen hide, the #24 yield,
shutdown). Fake bar rects throughout: a 48 px bottom bar on a 1920x1080 monitor unless said otherwise."""
import logging
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from netspeedtray import constants
from netspeedtray.core.autohide_ride import (
    MODE_HIDE_ONLY, MODE_OFF, MODE_RIDE, NOTHING, AutohideRide, RideAction,
)
from netspeedtray.utils import taskbar_utils
from netspeedtray.utils.taskbar_utils import autohide_bar_hidden, autohide_bar_offset
from netspeedtray.views.widget import main as widget_main

E = constants.taskbar.edge
MON = (0, 0, 1920, 1080)
DOCK = (1700, 1036)


def bar(slid: int):
    """A bottom bar slid ``slid`` px down from flush (0 = fully out, 46 = hidden with 2 px showing)."""
    return (0, 1032 + slid, 1920, 1080 + slid)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _ride():
    clock = Clock()
    return AutohideRide(clock=clock), clock


def _ev(ride, slid, *, visible, pos=DOCK, mode=MODE_RIDE, allowed=True, dpi=1.0):
    return ride.bar_moved(bar(slid), MON, E.BOTTOM, dpi, visible=visible, pos=pos, mode=mode,
                          ride_in_allowed=lambda: allowed)


# --- the bar geometry helpers -----------------------------------------------------------------------

# (edge, fully out, 18 px into the slide, hidden with 2 px peeking)
EDGE_CASES = [
    (E.BOTTOM, (0, 1032, 1920, 1080), (0, 1050, 1920, 1098), (0, 1078, 1920, 1126)),
    (E.TOP, (0, 0, 1920, 48), (0, -18, 1920, 30), (0, -46, 1920, 2)),
    (E.LEFT, (0, 0, 48, 1080), (-18, 0, 30, 1080), (-46, 0, 2, 1080)),
    (E.RIGHT, (1872, 0, 1920, 1080), (1890, 0, 1938, 1080), (1918, 0, 1966, 1080)),
]


@pytest.mark.parametrize("edge, shown, sliding, hidden", EDGE_CASES)
def test_offset_and_hidden_tell_out_sliding_and_hidden_apart(edge, shown, sliding, hidden):
    assert [autohide_bar_offset(r, MON, edge) for r in (shown, sliding, hidden)] == [0, 18, 46]
    assert [autohide_bar_hidden(r, MON, edge) for r in (shown, sliding, hidden)] == [False, False, True]


# --- the visibility gate's auto-hide check (review round 2, point 1) ------------------------------------

# A 4K monitor at 150 % stacked under a 1080p primary at 100 %: physical top 1080, but Qt's logical
# geometry keeps the native origin (top 1080 too), so logical * dpi puts it at 1620..3779.
MON_150 = (0, 1080, 3840, 3240)


def _tb(rect, monitor_rect=MON_150):
    return SimpleNamespace(hwnd=4242, rect=rect, monitor_rect=monitor_rect, dpi_scale=1.5,
                           get_edge_position=lambda: E.BOTTOM,
                           get_screen=lambda: pytest.fail("the logical fallback was used"))


@pytest.fixture
def real_bar_window(monkeypatch):
    monkeypatch.setattr(taskbar_utils.win32gui, "IsWindow", lambda h: True)
    monkeypatch.setattr(taskbar_utils.win32gui, "IsWindowVisible", lambda h: True)
    monkeypatch.setattr(taskbar_utils, "is_autohide_enabled",
                        lambda h: pytest.fail("auto-hide state re-read although the caller passed it"))


def test_visibility_gate_judges_a_mixed_dpi_bar_on_its_physical_monitor(real_bar_window):
    """The same test as the ride, so the ride's hide is never undone by the next tick."""
    hidden = (0, 3237, 3840, 3309)          # slid off, 3 px peeking
    shown = (0, 3168, 3840, 3240)
    assert taskbar_utils.is_taskbar_visible(_tb(hidden), autohide=True) is False
    assert taskbar_utils.is_taskbar_visible(_tb(shown), autohide=True) is True
    assert taskbar_utils.is_taskbar_visible(_tb(hidden), autohide=False) is True


def test_visibility_gate_falls_back_to_the_logical_screen_without_a_monitor_rect(monkeypatch,
                                                                                real_bar_window):
    from PyQt6.QtCore import QRect
    tb = _tb((0, 1078, 1920, 1126), monitor_rect=None)
    tb.dpi_scale = 1.0
    tb.get_screen = lambda: SimpleNamespace(geometry=lambda: QRect(0, 0, 1920, 1080))
    assert taskbar_utils.is_taskbar_visible(tb, autohide=True) is False


# --- the state machine ------------------------------------------------------------------------------


def test_slide_out_rides_along_then_hides_and_parks_on_the_dock():
    ride, _ = _ride()
    assert _ev(ride, 10, visible=True) == RideAction(move_to=(1700, 1046))
    assert ride.sliding
    # The widget is now at the offset spot; the dock is still the spot the slide started from.
    assert _ev(ride, 30, visible=True, pos=(1700, 1046)) == RideAction(move_to=(1700, 1066))
    assert _ev(ride, 46, visible=True, pos=(1700, 1066)) == RideAction(hide=True, move_to=DOCK)
    assert not ride.sliding and ride.hid_widget


def test_slide_in_rides_a_bar_hidden_widget_back_and_runs_the_full_gate_once_out():
    ride, _ = _ride()
    ride.hid_widget = True
    assert _ev(ride, 40, visible=False) == RideAction(move_to=(1700, 1076), show=True)
    assert _ev(ride, 20, visible=True, pos=(1700, 1076)) == RideAction(move_to=(1700, 1056))
    assert _ev(ride, 0, visible=True, pos=(1700, 1056)) == RideAction(move_to=DOCK, refresh=True)
    assert not ride.sliding


def test_no_ride_in_when_the_fullscreen_or_yield_check_says_no():
    """Point 2: bar hidden, a borderless game starts, the edge is poked - the widget stays hidden."""
    ride, _ = _ride()
    ride.hid_widget = True
    assert _ev(ride, 40, visible=False, allowed=False) is NOTHING
    assert not ride.sliding
    # Fully out: the full gate (which has the fullscreen latch) decides, nothing is shown here.
    assert _ev(ride, 0, visible=False) == RideAction(refresh=True)


def test_no_ride_in_for_a_widget_not_hidden_by_its_bar():
    ride, _ = _ride()
    assert ride.hid_widget is False
    assert _ev(ride, 40, visible=False) is NOTHING


def test_cancel_drops_the_ride_in_claim_and_returns_a_riding_widget_to_its_dock():
    ride, _ = _ride()
    _ev(ride, 10, visible=True)
    ride.hid_widget = True
    assert ride.cancel() == RideAction(move_to=DOCK)
    assert not ride.sliding and not ride.hid_widget
    assert ride.cancel() is NOTHING


def test_free_float_ignores_the_bar_entirely():
    """Point 1: free-float follows nothing on the primary bar - no hide, no shift."""
    ride, _ = _ride()
    for slid in (0, 10, 30, 46, 20, 0):
        assert _ev(ride, slid, visible=True, mode=MODE_OFF) is NOTHING
    assert not ride.sliding


def test_free_move_is_never_shifted_only_hidden_and_re_gated():
    """Point 1: a Free Move widget parked by the user hides with its bar but never moves."""
    ride, _ = _ride()
    assert _ev(ride, 10, visible=True, mode=MODE_HIDE_ONLY) is NOTHING
    assert _ev(ride, 46, visible=True, mode=MODE_HIDE_ONLY) == RideAction(hide=True)
    ride.hid_widget = True
    assert _ev(ride, 20, visible=False, mode=MODE_HIDE_ONLY) is NOTHING
    assert _ev(ride, 0, visible=False, mode=MODE_HIDE_ONLY) == RideAction(refresh=True)


def test_a_slide_whose_last_event_never_comes_turns_stuck():
    """Point 3: the refresh tick's way out."""
    ride, clock = _ride()
    _ev(ride, 10, visible=True)
    assert not ride.stuck()
    clock.t += (constants.timeouts.AUTOHIDE_SLIDE_STUCK_MS - 50) / 1000.0
    assert not ride.stuck()
    _ev(ride, 20, visible=True)                     # a fresh event restarts the wait
    clock.t += (constants.timeouts.AUTOHIDE_SLIDE_STUCK_MS - 50) / 1000.0
    assert not ride.stuck()
    clock.t += 0.1
    assert ride.stuck()


def test_the_dock_is_wherever_the_widget_is_when_a_slide_starts():
    """Point 4: a drag / alignment change / resize just before the slide is never undone."""
    ride, _ = _ride()
    _ev(ride, 10, visible=True, pos=DOCK)
    _ev(ride, 46, visible=True)
    _ev(ride, 0, visible=False)
    moved = (1500, 1036)                            # the user dragged it between two slides
    assert _ev(ride, 10, visible=True, pos=moved) == RideAction(move_to=(1500, 1046))
    assert _ev(ride, 46, visible=True)              == RideAction(hide=True, move_to=moved)


def test_a_stationary_bar_does_nothing():
    ride, _ = _ride()
    assert _ev(ride, 0, visible=True) is NOTHING


@pytest.mark.parametrize("edge, slid_rect, expect", [
    (E.TOP, (0, -30, 1920, 18), (1700, 970)),
    (E.LEFT, (-30, 0, 18, 1080), (1670, 1000)),
    (E.RIGHT, (1902, 0, 1950, 1080), (1730, 1000)),
])
def test_every_edge_rides_outward(edge, slid_rect, expect):
    ride, _ = _ride()
    act = ride.bar_moved(slid_rect, MON, edge, 1.0, visible=True, pos=(1700, 1000), mode=MODE_RIDE,
                         ride_in_allowed=lambda: True)
    assert act.move_to == expect


def test_the_slide_is_scaled_to_logical_px():
    ride, _ = _ride()
    assert _ev(ride, 30, visible=True, dpi=1.5).move_to == (1700, 1056)


# --- the widget's wiring ----------------------------------------------------------------------------


def _widget(visible=True, free_float=False, free_move=False):
    w = MagicMock()
    w.config = {"free_move": free_move, "keep_visible_fullscreen": False, "preferred_monitor": None}
    w._is_context_menu_visible = False
    w._dragging = False
    w._visible = visible
    w.isVisible.side_effect = lambda: w._visible
    w.setVisible.side_effect = lambda v: setattr(w, "_visible", v)
    w.x.return_value, w.y.return_value = DOCK
    w.position_manager.is_free_float_active.return_value = free_float
    w.position_manager.is_yielding_to_apps.return_value = False
    w._autohide_ride_state = AutohideRide(clock=Clock())
    w._fs_latch = widget_main.FullscreenLatch()
    w._autohide_taskbar_info = SimpleNamespace(hwnd=4242, monitor_rect=MON, dpi_scale=1.0,
                                               get_edge_position=lambda: E.BOTTOM)
    for name in ("_on_taskbar_moved", "_apply_autohide_action", "_cancel_autohide_ride",
                 "_autohide_ride_in_allowed"):
        setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
    return w


def _slide(monkeypatch, w, *steps):
    for slid in steps:
        monkeypatch.setattr(widget_main.win32gui, "GetWindowRect", lambda h, s=slid: bar(s))
        w._on_taskbar_moved(4242)


def test_widget_rides_out_and_hides(monkeypatch):
    w = _widget()
    _slide(monkeypatch, w, 10, 30, 46)
    moves = [c.args[0] for c in w.move.call_args_list]
    assert [(p.x(), p.y()) for p in moves] == [(1700, 1046), (1700, 1066), DOCK]
    assert w._visible is False


def test_free_floating_widget_never_hides_or_moves_with_the_primary_bar(monkeypatch):
    w = _widget(free_float=True)
    _slide(monkeypatch, w, 10, 30, 46, 20, 0)
    w.move.assert_not_called()
    w.setVisible.assert_not_called()


def test_free_move_widget_hides_but_is_never_shifted(monkeypatch):
    w = _widget(free_move=True)
    _slide(monkeypatch, w, 10, 30, 46)
    w.move.assert_not_called()
    assert w._visible is False


def test_no_ride_in_over_a_fullscreen_window_started_while_the_bar_was_hidden(monkeypatch):
    w = _widget()
    _slide(monkeypatch, w, 10, 46)                  # bar hides: widget hidden by its bar
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 777)
    monkeypatch.setattr(widget_main, "is_taskbar_obstructed", lambda tb, hwnd: hwnd == 777)
    w.move.reset_mock()
    _slide(monkeypatch, w, 40, 20)                  # edge poked over the game
    assert w._visible is False
    w.move.assert_not_called()


def test_no_ride_in_while_the_fullscreen_latch_is_covered(monkeypatch):
    w = _widget()
    _slide(monkeypatch, w, 10, 46)
    w._fs_latch.note_covered(777)
    monkeypatch.setattr(widget_main, "is_taskbar_obstructed", lambda tb, hwnd: False)
    _slide(monkeypatch, w, 40)
    assert w._visible is False


def test_no_ride_in_under_a_fullscreen_window_the_z_order_shows_over_the_bar(monkeypatch):
    """#716: a fullscreen app on this monitor with the focus on another one - neither the foreground
    nor the latch (not judged while the bar is hidden) knows it; the Z-order above the bar does."""
    w = _widget()
    _slide(monkeypatch, w, 10, 46)
    monkeypatch.setattr(widget_main, "is_taskbar_obstructed", lambda tb, hwnd: False)
    monkeypatch.setattr(widget_main, "taskbar_fullscreen_cover", lambda tb, known=0: 0xF00D)
    w.move.reset_mock()
    _slide(monkeypatch, w, 40, 20)
    assert w._visible is False
    w.move.assert_not_called()


def test_immediate_fullscreen_hide_drops_the_ride_in_claim(monkeypatch):
    w = _widget()
    _slide(monkeypatch, w, 10, 46)
    assert w._autohide_ride_state.hid_widget
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 777)
    monkeypatch.setattr(widget_main, "is_window_on_screen", lambda h: True)
    widget_main.NetworkSpeedWidget._on_immediate_hide_requested(w)
    assert not w._autohide_ride_state.hid_widget


def test_missing_monitor_rect_cancels_a_slide(monkeypatch):
    w = _widget()
    _slide(monkeypatch, w, 10)
    w._autohide_taskbar_info.monitor_rect = None
    _slide(monkeypatch, w, 20)
    assert not w._autohide_ride_state.sliding
    assert (w.move.call_args.args[0].x(), w.move.call_args.args[0].y()) == DOCK


def _refresh_world(monkeypatch):
    monkeypatch.setattr(widget_main, "get_taskbar_info",
                        lambda preferred_screen_name=None: SimpleNamespace(hwnd=4242))
    monkeypatch.setattr(widget_main, "is_taskbar_visible", lambda tb, **_: True)
    monkeypatch.setattr(widget_main, "_judge_fullscreen", lambda *a, **k: False)
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 0)


def _refresh_self(w):
    w._taskbar_lost_count = 0
    w.position_manager.refresh_float_state.return_value = None
    w.position_manager.holding_for_taskbar.return_value = False
    return w


def test_refresh_tick_leaves_a_live_slide_alone(monkeypatch):
    _refresh_world(monkeypatch)
    w = _refresh_self(_widget())
    _slide(monkeypatch, w, 10)
    w.position_manager.update_position.reset_mock()
    widget_main.NetworkSpeedWidget._execute_refresh(w)
    w.position_manager.update_position.assert_not_called()


def test_refresh_tick_recovers_a_stuck_slide(monkeypatch):
    """Point 3: the last event never came - back to the dock, then the normal refresh."""
    _refresh_world(monkeypatch)
    w = _refresh_self(_widget())
    _slide(monkeypatch, w, 10)
    w._autohide_ride_state._clock.t += constants.timeouts.AUTOHIDE_SLIDE_STUCK_MS / 1000.0 + 0.1
    widget_main.NetworkSpeedWidget._execute_refresh(w)
    assert not w._autohide_ride_state.sliding
    last = w.move.call_args.args[0]
    assert (last.x(), last.y()) == DOCK
    w.position_manager.update_position.assert_called_once()


def test_refresh_tick_drops_the_ride_in_claim_once_the_bar_is_back(monkeypatch):
    """Review round 2, point 2: the tick's `taskbar_shown` branch."""
    _refresh_world(monkeypatch)
    w = _refresh_self(_widget(visible=False))
    w._autohide_ride_state.hid_widget = True
    widget_main.NetworkSpeedWidget._execute_refresh(w)
    assert w._autohide_ride_state.hid_widget is False


def test_refresh_tick_claims_ride_in_for_a_widget_its_hidden_bar_hides(monkeypatch):
    _refresh_world(monkeypatch)
    monkeypatch.setattr(widget_main, "is_taskbar_visible", lambda tb, **_: False)
    w = _refresh_self(_widget(visible=True))
    widget_main.NetworkSpeedWidget._execute_refresh(w)
    assert w._autohide_ride_state.hid_widget is True and w._visible is False


def test_refresh_tick_passes_the_auto_hide_state_it_already_read(monkeypatch):
    """Review round 2, point 3: one SHAppBarMessage per tick, not two."""
    _refresh_world(monkeypatch)
    seen = []
    monkeypatch.setattr(widget_main, "is_taskbar_visible", lambda tb, **k: seen.append(k) or True)
    w = _refresh_self(_widget())
    w._sync_autohide_hook.return_value = True
    widget_main.NetworkSpeedWidget._execute_refresh(w)
    w._sync_autohide_hook.return_value = MagicMock()    # anything but a bool: the gate reads it itself
    widget_main.NetworkSpeedWidget._execute_refresh(w)
    assert seen == [{"autohide": True}, {"autohide": None}]


def test_app_yield_drops_the_ride_in_claim_and_ends_a_slide(monkeypatch):
    """Review round 2, point 2: the cancel in _on_app_yield_changed."""
    monkeypatch.setattr(widget_main.QTimer, "singleShot", lambda ms, fn: None)
    w = _widget()
    _slide(monkeypatch, w, 10)
    w._autohide_ride_state.hid_widget = True
    w.position_manager.is_yielding_to_apps.return_value = True
    widget_main.NetworkSpeedWidget._on_app_yield_changed(w)
    ride = w._autohide_ride_state
    assert not ride.sliding and not ride.hid_widget
    assert (w.move.call_args.args[0].x(), w.move.call_args.args[0].y()) == DOCK


def test_fully_out_refreshes_are_coalesced(monkeypatch):
    """Review round 2, point 3: a burst of bar events while hidden costs one refresh."""
    queued = []
    monkeypatch.setattr(widget_main.QTimer, "singleShot", lambda ms, fn: queued.append((ms, fn)))
    w = _widget(visible=False)
    for name in ("_schedule_autohide_refresh", "_run_autohide_refresh"):
        setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
    w._autohide_refresh_pending = False
    _slide(monkeypatch, w, 0, 0, 0)
    assert [ms for ms, _ in queued] == [0]
    w._execute_refresh.assert_not_called()          # never from inside the hook's event
    queued[0][1]()
    w._execute_refresh.assert_called_once_with()
    _slide(monkeypatch, w, 0)                       # the next burst gets its own
    assert len(queued) == 2


def test_shutdown_stops_the_hook():
    """Review round 2, point 2: cleanup() unhooks (a WinEvent hook thread must never outlive the app)."""
    fake = SimpleNamespace(logger=logging.getLogger("test.autohide.cleanup"),
                           _stop_autohide_hook=MagicMock())
    widget_main.NetworkSpeedWidget.cleanup(fake, save_config=False)   # every other step fails harmlessly
    fake._stop_autohide_hook.assert_called_once_with()


# --- the hook only while auto-hide is on (point 5) -----------------------------------------------------


class FakeHook:
    instances = []

    def __init__(self, *a, hwnd_to_watch=0, **k):
        self.hwnd = hwnd_to_watch
        self.started = self.stopped = False
        self.event_triggered = SimpleNamespace(connect=lambda cb: None)
        FakeHook.instances.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


@pytest.fixture
def hooks(monkeypatch):
    import netspeedtray.utils.win_event_hook as weh
    FakeHook.instances = []
    monkeypatch.setattr(weh, "WinEventHook", FakeHook)
    return FakeHook.instances


def _hook_self():
    w = _widget()
    w._autohide_hook = None
    w._autohide_hook_hwnd = 0
    for name in ("_sync_autohide_hook", "_stop_autohide_hook"):
        setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
    return w


def test_hook_attaches_only_while_auto_hide_is_on_and_detaches_when_it_turns_off(monkeypatch, hooks):
    state = {"on": False}
    monkeypatch.setattr(widget_main, "is_autohide_enabled", lambda h: state["on"])
    w = _hook_self()
    tb = SimpleNamespace(hwnd=4242)
    w._sync_autohide_hook(tb)
    assert hooks == [] and w._autohide_taskbar_info is None
    state["on"] = True
    w._sync_autohide_hook(tb)
    w._sync_autohide_hook(tb)                       # unchanged: no second hook
    assert len(hooks) == 1 and hooks[0].started and hooks[0].hwnd == 4242
    state["on"] = False
    w._sync_autohide_hook(tb)
    assert hooks[0].stopped and w._autohide_hook is None


def test_hook_is_not_attached_for_a_free_floating_widget(monkeypatch, hooks):
    monkeypatch.setattr(widget_main, "is_autohide_enabled", lambda h: True)
    w = _hook_self()
    w._sync_autohide_hook(SimpleNamespace(hwnd=4242), docked=False)
    assert hooks == []


def test_reattaching_to_a_new_bar_cancels_a_slide(monkeypatch, hooks):
    monkeypatch.setattr(widget_main, "is_autohide_enabled", lambda h: True)
    w = _hook_self()
    w._sync_autohide_hook(w._autohide_taskbar_info)
    _slide(monkeypatch, w, 10)
    assert w._autohide_ride_state.sliding
    w._sync_autohide_hook(SimpleNamespace(hwnd=5151))   # Explorer restarted: a new bar window
    assert hooks[0].stopped and hooks[1].hwnd == 5151
    assert not w._autohide_ride_state.sliding


def _show_timed(monkeypatch, w, ticks):
    """Apply one ride-in show with ``time.perf_counter`` stepping through ``ticks`` (seconds)."""
    it = iter(ticks)
    monkeypatch.setattr(widget_main.time, "perf_counter", lambda: next(it))
    w._apply_autohide_action(RideAction(move_to=(1700, 1076), show=True))


def test_a_ride_in_show_that_blocks_is_logged_once(monkeypatch):
    """VM pass 2.3.1, bug 2: the reveal was never ridden - every event after the first was read only
    once the bar was out, as if the GUI thread waited through the reveal. A ride-in show (or the
    topmost / owner re-seat after it) that blocks says so in the log, once a session, with the split."""
    w = _widget(visible=False)
    w.logger = MagicMock()
    w._note_slow_ride_show = types.MethodType(widget_main.NetworkSpeedWidget._note_slow_ride_show, w)
    _show_timed(monkeypatch, w, [10.0, 10.01, 10.02])           # 20 ms: nothing
    w.logger.info.assert_not_called()
    _show_timed(monkeypatch, w, [20.0, 20.03, 20.25])           # 250 ms, 220 of it in the re-seat
    w.logger.info.assert_called_once()
    args = w.logger.info.call_args[0]
    assert args[1:] == (250, 30, 220)
    _show_timed(monkeypatch, w, [30.0, 30.2, 30.4])             # once a session
    w.logger.info.assert_called_once()


# --- the ride-in never waits on Explorer (VM pass 2.3.1, bug 2) ----------------------------------------


def _ride_in_widget():
    """A widget hidden by its bar, wired to record the order of the native calls of a ride-in show."""
    w = _widget(visible=False)
    calls = []
    w.position_manager.release_owner_for_show.side_effect = lambda: calls.append("drop owner")
    w.position_manager.ensure_topmost.side_effect = lambda: calls.append("re-seat")
    w.move.side_effect = lambda p: calls.append(("move", p.x(), p.y()))
    w.setVisible.side_effect = lambda v: (calls.append(("show" if v else "hide")), setattr(w, "_visible", v))
    for name in ("_show_for_ride", "_ensure_win32_topmost"):
        setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
    w._autohide_ride_state.hid_widget = True
    return w, calls


def test_a_ride_in_moves_then_drops_the_owner_then_shows_and_defers_the_re_seat(monkeypatch):
    """Qt's show of a taskbar-OWNED window, and the HWND_TOPMOST re-seat after it, wait on Explorer's
    thread - busy animating the reveal - so the GUI thread froze for the whole slide-in. The ride-in
    places first, drops the owner before the show, and leaves the re-seat to the bar-out refresh."""
    w, calls = _ride_in_widget()
    _slide(monkeypatch, w, 40)                      # the first reveal step
    assert calls == [("move", 1700, 1076), "drop owner", "show"]
    _slide(monkeypatch, w, 20)                      # still mid-slide: still no re-seat
    assert "re-seat" not in calls


def test_the_re_seat_runs_in_full_once_the_bar_is_out(monkeypatch):
    """The deferral never weakens the final state: the refresh once the bar is out re-docks (owner +
    HWND_TOPMOST seat, PositionManager.ensure_topmost) and checks burial, as before the ride."""
    monkeypatch.setattr(widget_main.QTimer, "singleShot", lambda ms, fn: fn())
    _refresh_world(monkeypatch)
    w, calls = _ride_in_widget()
    _refresh_self(w)
    w._recover_if_buried = MagicMock()
    for name in ("_schedule_autohide_refresh", "_run_autohide_refresh", "_execute_refresh"):
        setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
    w._autohide_refresh_pending = False
    _slide(monkeypatch, w, 40, 20)
    assert "re-seat" not in calls
    _slide(monkeypatch, w, 0)                       # fully out
    assert calls[-1] == "re-seat"
    w._recover_if_buried.assert_called()


def test_a_stuck_slide_does_not_hold_the_re_seat_back(monkeypatch):
    w, calls = _ride_in_widget()
    _slide(monkeypatch, w, 40)
    w._autohide_ride_state._clock.t += constants.timeouts.AUTOHIDE_SLIDE_STUCK_MS / 1000.0 + 0.1
    w._ensure_win32_topmost()
    assert calls[-1] == "re-seat"


def test_release_owner_for_show_clears_the_owner_and_never_reorders():
    from unittest.mock import patch
    from netspeedtray.core.position_manager import PositionManager, WindowState
    widget = MagicMock()
    widget.winId.return_value = 0x1000
    pm = PositionManager(WindowState(config={}, widget=widget, taskbar_info=SimpleNamespace(hwnd=0xABC)))
    with patch("netspeedtray.core.position_manager.win32gui") as win32, \
            patch("netspeedtray.core.position_manager._GetWindowLongPtr", return_value=0xABC), \
            patch("netspeedtray.core.position_manager._SetWindowLongPtr") as set_owner:
        pm.release_owner_for_show()
        set_owner.assert_called_once_with(0x1000, -8, 0)
        win32.SetWindowPos.assert_not_called()
    with patch("netspeedtray.core.position_manager._GetWindowLongPtr", return_value=0), \
            patch("netspeedtray.core.position_manager._SetWindowLongPtr") as set_owner:
        pm.release_owner_for_show()                 # not owned: nothing to do
        set_owner.assert_not_called()


# --- a ride-in show that blocks (VM pass 2.3.1, bug D) ------------------------------------------------


def test_a_ride_in_show_that_blocks_through_the_reveal_re_reads_the_bar_and_re_docks(monkeypatch):
    """samp-I2 cycle 0: the show blocked 495 ms. By the time it returned the bar was fully out, but the
    widget sat at the y of the first reveal step, unowned, through the bar's slide-out. After a show
    that blocks, the bar is read once more: the widget goes back to its dock and the bar-out refresh
    re-docks it (owner + HWND_TOPMOST seat)."""
    monkeypatch.setattr(widget_main.QTimer, "singleShot", lambda ms, fn: fn())
    _refresh_world(monkeypatch)
    w, calls = _ride_in_widget()
    _refresh_self(w)
    w._recover_if_buried = MagicMock()
    w._note_slow_ride_show = MagicMock()
    for name in ("_schedule_autohide_refresh", "_run_autohide_refresh", "_execute_refresh",
                 "_reread_bar_after_slow_show"):
        setattr(w, name, types.MethodType(getattr(widget_main.NetworkSpeedWidget, name), w))
    w._autohide_refresh_pending = False
    clock = {"t": 50.0, "rect": bar(40)}
    monkeypatch.setattr(widget_main.time, "perf_counter", lambda: clock["t"])
    monkeypatch.setattr(widget_main.win32gui, "GetWindowRect", lambda h: clock["rect"])

    def blocking_show(v):
        calls.append("show" if v else "hide")
        w._visible = v
        if v:                                   # Explorer finishes the reveal while the show waits
            clock["t"] += 0.495
            clock["rect"] = bar(0)
    w.setVisible.side_effect = blocking_show
    w._on_taskbar_moved(4242)                   # the first reveal step: ride in
    assert calls[:3] == [("move", 1700, 1076), "drop owner", "show"]
    assert (w.move.call_args.args[0].x(), w.move.call_args.args[0].y()) == DOCK
    assert not w._autohide_ride_state.sliding
    assert calls[-1] == "re-seat"
    w._recover_if_buried.assert_called()


def test_a_ride_in_show_that_does_not_block_reads_nothing_more(monkeypatch):
    w, calls = _ride_in_widget()
    w._note_slow_ride_show = MagicMock()
    w._reread_bar_after_slow_show = MagicMock()
    _slide(monkeypatch, w, 40)
    w._reread_bar_after_slow_show.assert_not_called()


def test_a_slide_that_ends_hidden_puts_the_owner_back_on_the_hidden_widget(monkeypatch):
    """A widget shown for a ride-in has no owner until the bar-out refresh re-docks it. If the bar
    hides again first, the hidden widget ends owned anyway."""
    w = _widget()
    _slide(monkeypatch, w, 10, 30)
    w.position_manager.restore_owner_while_hidden.assert_not_called()
    _slide(monkeypatch, w, 46)
    assert w._visible is False
    names = [c[0] for c in w.mock_calls]
    assert names.index("setVisible") < names.index("position_manager.restore_owner_while_hidden")


def _owner_pm(visible, hwnd=0x1000):
    from netspeedtray.core.position_manager import PositionManager, WindowState
    widget = MagicMock()
    widget.isVisible.return_value = visible
    widget.effectiveWinId.return_value = hwnd
    return PositionManager(WindowState(config={}, widget=widget, taskbar_info=SimpleNamespace(hwnd=0xABC)))


def test_restore_owner_while_hidden_sets_the_owner_field_and_never_reorders():
    from unittest.mock import patch
    with patch("netspeedtray.core.position_manager.win32gui") as win32, \
            patch("netspeedtray.core.position_manager._GetWindowLongPtr", return_value=0), \
            patch("netspeedtray.core.position_manager._SetWindowLongPtr") as set_owner:
        win32.IsWindow.return_value = True
        _owner_pm(visible=False).restore_owner_while_hidden()
        set_owner.assert_called_once_with(0x1000, -8, 0xABC)
        win32.SetWindowPos.assert_not_called()


@pytest.mark.parametrize("visible, hwnd", [(True, 0x1000), (False, 0)])
def test_restore_owner_while_hidden_leaves_a_shown_or_never_created_widget_alone(visible, hwnd):
    from unittest.mock import patch
    with patch("netspeedtray.core.position_manager.win32gui") as win32, \
            patch("netspeedtray.core.position_manager._GetWindowLongPtr", return_value=0), \
            patch("netspeedtray.core.position_manager._SetWindowLongPtr") as set_owner:
        win32.IsWindow.return_value = True
        _owner_pm(visible=visible, hwnd=hwnd).restore_owner_while_hidden()
        set_owner.assert_not_called()


def test_no_ride_in_while_the_yield_still_holds_the_first_show(monkeypatch):
    """Decide first, then show (VM pass 2.3.1 bug A) holds for a ride-in too: a pinned widget on a
    newly watched bar waits for the yield's first reading of it."""
    w = _widget()
    _slide(monkeypatch, w, 10, 46)                  # bar hides: widget hidden by its bar
    assert w._autohide_ride_state.hid_widget
    w.position_manager.app_yield_holds_first_show.return_value = True
    monkeypatch.setattr(widget_main, "is_taskbar_obstructed", lambda tb, hwnd: False)
    w.move.reset_mock()
    _slide(monkeypatch, w, 40, 20)
    w._show_for_ride.assert_not_called()
    w.move.assert_not_called()
    w.position_manager.app_yield_holds_first_show.return_value = False
    _slide(monkeypatch, w, 10)                      # the reading landed: the next step rides in
    w._show_for_ride.assert_called_once()
