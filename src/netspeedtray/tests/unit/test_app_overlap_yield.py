"""#24: the widget steps aside for app buttons on a native horizontal Win11 taskbar (rc.2 W17/F11).

Design of record: Docs/releases/v2.2/design-24-app-overlap.md (owner chose "yield", 2026-10-22).
On a left-aligned (or crowded / user-dragged centred) Win11 bar the app buttons grow into the widget
and both become illegible; Win11 has no ``ToolbarWindow32``, so the classic safe-zone snap never fires.
``core/app_overlap_yield.py`` hides the widget through ``_execute_refresh``'s visibility gate while the
contiguous Start-led button run (incl. the "..." overflow, ``ToggleButton`` / ``OverflowButton``) comes
within TRAY_EDGE_MIN_GAP_PX of it, and shows it after two clear readings >= 300 ms apart. It never
moves the widget (#200). Fixtures: the owner's bottom-centred probe (scratchpad
``d24/bottom_centered_probe.txt``, 1920x1080 @ 96 DPI, 11 apps, Start 674..719, last app ..1247).
"""
import types
from unittest.mock import MagicMock, call, patch

import pytest
from PyQt6.QtCore import QPoint, QRect
from PyQt6.QtWidgets import QApplication

from netspeedtray import constants
from netspeedtray.core import app_overlap_yield as aoy
from netspeedtray.core.app_overlap_yield import (
    BUSY, NO_TASKBAR, AppOverlapYield, OverlapContext, YieldHysteresis, group_reaches_widget, group_span,
    predict_group,
)
from netspeedtray.core.position_manager import PositionManager, WindowState
from netspeedtray.utils import taskbar_utils, uia_widgets
from netspeedtray.utils.taskbar_utils import TaskbarInfo

# Captured before conftest's autouse no-op replaces it (the copy tests below run the real one).
REAL_BACKGROUND_PROBE = taskbar_utils.request_background_layout_probe
T = constants.timeouts
GAP = constants.layout.TRAY_EDGE_MIN_GAP_PX
BOTTOM = constants.taskbar.edge.BOTTOM
RIGHT = constants.taskbar.edge.RIGHT
HWND = 5151
Y0, Y1 = 1032, 1080
APP = "Taskbar.TaskListButtonAutomationPeer"


def _b(cls, aid, left, right):
    return (cls, aid, (left, Y0, right, Y1))


# The owner's bar, verbatim from the probe (non-button text/image children kept: they must not count).
CENTERED = [
    ("Taskbar.TaskbarFrameAutomationPeer", "TaskbarFrame", (0, 1032, 1920, 1080)),
    _b("ToggleButton", "WidgetsButton", 6, 158),
    ("NamedContainerAutomationPeer", "", (16, 1036, 152, 1076)),
    ("Image", "BadgeAnchorLargeTicker", (19, 1043, 43, 1067)),
    ("TextBlock", "", (51, 1039, 122, 1055)),
    ("TextBlock", "WidgetsBadgeText", (37, 1038, 40, 1053)),
    _b("ToggleButton", "StartButton", 674, 719),
    _b("ToggleButton", "SearchButton", 719, 763),
    ("Microsoft.UI.Xaml.Controls.AnimatedVisualPlayer", "Icon", (729, 1044, 753, 1068)),
] + [_b(APP, "Appid: app%d" % i, 763 + 44 * i, 807 + 44 * i) for i in range(11)] + [
    _b("SystemTray.NormalButton", "SystemTrayIcon", 1694, 1726),
    _b("SystemTray.NormalButton", "SystemTrayIcon", 1726, 1770),
    _b("SystemTray.AccentButton", "SystemTrayIcon", 1774, 1798),
    _b("SystemTray.OmniButtonRight", "SystemTrayIcon", 1802, 1826),
    _b("SystemTray.OmniButton", "SystemTrayIcon", 1834, 1904),
    _b("SystemTray.ShowDesktopButton", "SystemTrayIcon", 1908, 1920),
]
OWNER_WIDGET_X = 1496            # where the owner's widget sits on that bar (tray-anchored default)
WIDGET_W = 150


def left_aligned(n_apps, overflow=False, stray=None, widgets=True):
    """Win11 Left alignment: Start at ~12, apps growing right, Widgets beside the tray."""
    els = [_b("ToggleButton", "StartButton", 12, 57), _b("ToggleButton", "SearchButton", 57, 101)]
    x = 101
    for i in range(n_apps):
        els.append(_b(APP, "Appid: app%d" % i, x, x + 44))
        x += 44
    if overflow:   # the real identity of Win11's "..." button
        els.append(_b("ToggleButton", "OverflowButton", x, x + 44))
        x += 44
    if widgets:
        els.append(_b("ToggleButton", "WidgetsButton", 1530, 1690))
    if stray is not None:
        els.append(_b("ToggleButton", "SomeFutureShellButton", stray[0], stray[1]))
    els += [_b("SystemTray.OmniButton", "SystemTrayIcon", 1834, 1904),
            _b("SystemTray.ShowDesktopButton", "SystemTrayIcon", 1908, 1920)]
    return els


@pytest.fixture
def layout():
    """The REAL layout cache, its worker run synchronously on the REAL element parsing."""
    ctl = types.SimpleNamespace(elements=None, workers=[], requests=[], fail=False, bar=None)

    def start():
        ctl.workers.append(taskbar_utils._layout_worker)

    def query(_hwnd):
        if ctl.fail or ctl.elements is None:
            return None
        return uia_widgets._layout_from_elements_ext(ctl.elements, False)

    def land(elements=None, fail=False):
        ctl.elements, ctl.fail = (elements if elements is not None else ctl.elements), fail
        while ctl.workers:
            ctl.workers.pop(0)()

    real_request = taskbar_utils.request_taskbar_layout_probe

    def request(h, keep_last=False):
        ctl.requests.append(keep_last)
        real_request(h, keep_last=keep_last)

    ctl.land = land
    fresh = {"hwnd": 0, "apps": None, "widgets": None, "group": None, "overflow": None, "pending": False,
             "done": False, "gen": 0, "running": False, "started": 0.0, "landed": 0}
    taskbar_utils._layout_state.update(fresh)
    with patch.object(taskbar_utils, "_start_layout_worker", side_effect=start), \
            patch.object(taskbar_utils, "_query_taskbar_layout_blocking", side_effect=query), \
            patch.object(taskbar_utils, "request_taskbar_layout_probe", side_effect=request),             patch.object(taskbar_utils, "_taskbar_window_rect", side_effect=lambda _h: ctl.bar):
        yield ctl
    taskbar_utils._layout_state.update(fresh)


class Rig:
    """An AppOverlapYield on a fake bottom bar; the clock and the widget's x are the test's."""

    def __init__(self, layout, widget_x, *, dpi=1.0, width=WIDGET_W, centered=None, drop_key=None,
                 saved_drop=None, enabled=True, background_probes=False, return_jitter=0.0, return_confirm_ms=0,
                 decide_before_show=False, hiding=True):
        self.layout = layout
        self.hiding = hiding
        self.return_jitter = return_jitter
        self.return_confirm_ms = return_confirm_ms
        self.decide_before_show = decide_before_show
        self.widget_x = widget_x
        self.width = width
        self.dpi = dpi
        self.busy = False
        self.eligible = True
        self.no_taskbar = False
        self.hwnd = HWND
        self.centered = centered
        self.drop_key = drop_key
        self.saved_drop = saved_drop
        self.layout_key = None
        self.stepped = None          # rc.3: the two default spots beside a Widgets button (or None)
        self.tray_spot = None
        self.tray_spot_clear = False   # rc.3: the tray spot clears the weather text
        self.persisted = []
        self.now = 1000.0
        self.changes = 0
        self.firsts = 0
        self.y = AppOverlapYield(self._ctx, self._changed, self._first, clock=lambda: self.now,
                                 on_persist_drop=self._persist, enabled=enabled,
                                 background_probes=background_probes)

    def _ctx(self):
        if not self.eligible:
            return "the setting is off"
        if self.no_taskbar:
            return NO_TASKBAR
        if self.busy:
            return BUSY
        return OverlapContext(hwnd=self.hwnd, dpi=self.dpi, widget=(self.widget_x, self.widget_x + self.width),
                              centered=self.centered, drop_key=self.drop_key, saved_drop=self.saved_drop,
                              layout_key=self.layout_key, stepped=self.stepped, tray_spot=self.tray_spot,
                              tray_spot_clear=self.tray_spot_clear, return_jitter=self.return_jitter,
                              return_confirm_ms=self.return_confirm_ms, may_hide=self.hiding,
                              decide_before_show=self.decide_before_show)

    def _persist(self, value):
        self.persisted.append(value)
        self.saved_drop = value

    def _changed(self):
        self.changes += 1

    def _first(self):
        self.firsts += 1

    def pending_probe(self):
        return self.y._probe_timer.isActive()

    def probe(self, elements=None, fail=False, advance=0.0):
        """Run the scheduled probe now (the timer's wait is the rate limit, not under test here)."""
        assert self.pending_probe(), "no probe was scheduled"
        self.now += advance
        self.y._probe_timer.stop()
        self.y._fire_probe()
        self.layout.land(elements, fail=fail)
        self.y._poll_probe()

    def start(self, elements):
        self.y.sync()
        self.probe(elements)

    def close(self):
        self.y.detach()


@pytest.fixture
def rig(layout):
    made = []

    def make(widget_x, **kw):
        r = Rig(layout, widget_x, **kw)
        made.append(r)
        return r
    yield make
    for r in made:
        r.close()


# --- the group: what counts as "the app buttons" -------------------------------------------------

def test_owner_centred_bar_group_is_start_to_last_app():
    group = uia_widgets.app_group_from_elements(CENTERED, vertical=False)
    assert group == (674, 1032, 1247, 1080)            # Widgets (6..158) and the tray stay out


def test_left_aligned_group_includes_the_overflow_button_but_not_widgets():
    assert uia_widgets.app_group_from_elements(left_aligned(5), False)[2] == 101 + 5 * 44
    assert uia_widgets.app_group_from_elements(left_aligned(5, overflow=True), False)[2] == 101 + 6 * 44


def test_a_stray_button_near_the_tray_does_not_join_the_group():
    els = left_aligned(5, stray=(1700, 1744))
    assert uia_widgets.app_group_from_elements(els, False)[2] == 101 + 5 * 44


# --- the predicate -------------------------------------------------------------------------------

def test_predicate_clear_touching_overlapping_unknown():
    widget = (1000.0, 1150.0)
    assert group_reaches_widget((100.0, 1000.0 - GAP), widget) is False        # exactly GAP: fits
    assert group_reaches_widget((100.0, 1000.0 - GAP + 1), widget) is True     # inside the gap
    assert group_reaches_widget((100.0, 1100.0), widget) is True               # overlapping
    assert group_reaches_widget((1150.0 + GAP, 1500.0), widget) is False       # widget left of Start
    assert group_reaches_widget((1150.0 + GAP - 1, 1500.0), widget) is True
    assert group_reaches_widget(None, widget) is None                          # unknown: never yield


def test_group_span_converts_physical_to_logical_at_125_percent():
    assert group_span((15, 1290, 1250, 1350), 1.25) == (12.0, 1000.0)
    assert group_span(None, 1.25) is None
    assert group_span((10, 0, 10, 5), 1.0) is None                  # empty rect


# --- the hysteresis ------------------------------------------------------------------------------

def test_hysteresis_hides_at_once_and_shows_after_two_clear_readings_300ms_apart():
    h = YieldHysteresis(confirm_ms=300)
    assert h.observe(False, 0.0) is None and not h.yielded
    assert h.observe(True, 1.0) == "yield" and h.yielded
    assert h.observe(True, 1.5) is None
    assert h.observe(False, 2.0) == "confirm" and h.yielded
    assert h.observe(False, 2.1) == "confirm" and h.yielded        # only 100 ms apart
    assert h.observe(False, 2.35) == "show" and not h.yielded


def test_hysteresis_a_collision_between_the_clear_readings_restarts_the_count():
    h = YieldHysteresis(confirm_ms=300)
    h.observe(True, 0.0)
    assert h.observe(False, 1.0) == "confirm"
    assert h.observe(True, 1.2) is None and h.yielded
    assert h.observe(False, 1.5) == "confirm"
    assert h.observe(False, 1.85) == "show"


def test_hysteresis_drop_baseline_and_unknown():
    h = YieldHysteresis()
    h.suppressed = True                          # the user dropped it on the buttons
    assert h.observe(True, 0.0) is None and not h.yielded
    assert h.observe(False, 1.0) is None and not h.suppressed      # seen clear once: spent
    assert h.observe(True, 2.0) == "yield"
    assert h.observe(None, 3.0) == "show" and not h.yielded        # unknown: show (the watcher holds first)
    assert h.observe(None, 4.0) is None


# --- the watcher on the owner's real bar ---------------------------------------------------------

def test_owner_bottom_centred_bar_never_yields_on_foreground_probes(rig, layout):
    r = rig(OWNER_WIDGET_X)
    r.start(CENTERED)
    assert layout.requests == [True]             # keep_last: never falls back to the lagging HWND rect
    assert not r.y.yielded and r.changes == 0
    probes = 1
    for _ in range(30):                          # 30 alt-tabs, 2 s apart, the bar unchanged
        r.now += 2.0
        r.y.note_foreground_change()
        r.y.sync()
        if r.pending_probe():
            r.probe(CENTERED)
            probes += 1
        r.y._followup_timer.stop()
    assert not r.y.yielded and r.changes == 0 and r.firsts == 0
    # Measure each event: a newly opened uncombined button need not be a 44 px slot.
    assert probes == 31


def test_owner_bar_idle_tick_never_probes(rig, layout):
    r = rig(OWNER_WIDGET_X)
    r.start(CENTERED)
    for _ in range(120):
        r.now += 1.0
        r.y.sync()
        assert not r.pending_probe()


def test_a_live_relayout_of_the_same_bar_re_probes_once(rig, layout):
    """rc.3 review: on a top/bottom bar the yield is the only layout prober, and once the group is
    far from the widget it never probes again - so the Widgets box the default spot steps left of
    froze at its startup value. A Settings alignment flip, a tray icon appearing (the tray widens)
    or Widgets toggled re-lay the bar on the SAME HWND: each must re-probe, once."""
    r = rig(OWNER_WIDGET_X)
    r.layout_key = (0, 1770, True)
    r.start(left_aligned(3))
    for _ in range(5):
        r.now += 1.0
        r.y.sync()
        assert not r.pending_probe()                 # unchanged inputs: idle, as before
    for key in [(1, 1770, True),                     # TaskbarAl flipped to centred
                (1, 1746, True),                     # a tray icon appeared
                (1, 1746, False)]:                   # Widgets turned off
        r.layout_key = key
        r.now += 1.0
        r.y.sync()
        assert r.pending_probe(), key
        r.probe(left_aligned(3))
        r.now += 1.0
        r.y.sync()
        assert not r.pending_probe(), key            # once per change, not every tick


def test_a_live_relayout_also_re_probes_after_the_button_has_slid(rig):
    """rc.3 VM: the tray end moves first and the Widgets button slides after it; a probe taken right
    at the layout change caught the button mid-slide and nothing probed again (the widget sat 39 px
    short of the button). A layout change arms the foreground follow-ups too."""
    r = rig(OWNER_WIDGET_X)
    r.layout_key = (0, 1738, True)
    r.start(left_aligned(3))
    r.layout_key = (0, 1694, True)                   # an input-language indicator appeared
    r.now += 1.0
    r.y.sync()
    assert r.pending_probe()
    r.probe(left_aligned(3))
    assert r.y._followup_timer.isActive()
    assert r.y._followups_left == T.APP_YIELD_FOREGROUND_FOLLOWUPS
    r.y._followup_timer.stop()
    r.y._on_followup()                               # 800 ms later: one more measurement
    assert r.pending_probe()


def test_centred_bar_few_apps_never_yields_even_when_the_group_recentres(rig):
    r = rig(OWNER_WIDGET_X)
    few = [e for e in CENTERED if not e[1].startswith("Appid: app") or int(e[1][10:]) < 3]
    r.start(few)
    assert not r.y.yielded


def test_dragged_next_to_the_last_app_then_apps_open_yields_once_and_comes_back(rig):
    """The live test's same-code-path case: a centred group's right end grows ~22 px per app."""
    r = rig(1247 + GAP)                          # exactly GAP right of the last app: fits
    r.start(CENTERED)
    assert not r.y.yielded
    grown = [(c, a, (rc[0] - 22, rc[1], rc[2] - 22, rc[3])) if a in ("StartButton", "SearchButton")
             or a.startswith("Appid") else (c, a, rc) for c, a, rc in CENTERED]
    grown.append(_b(APP, "Appid: new", 1225, 1269))          # the 12th app, group 652..1269
    r.now += 2.0
    r.y.note_foreground_change()
    assert r.pending_probe()                     # 0 px away: near
    r.probe(grown)
    assert r.y.yielded and r.changes == 1 and r.firsts == 1
    # The app closes: hidden until two clear readings >= 300 ms apart.
    r.now += 2.0
    r.y.note_foreground_change()
    r.probe(CENTERED)
    assert r.y.yielded and r.pending_probe()     # the confirmation is scheduled
    r.probe(CENTERED, advance=0.5)
    assert not r.y.yielded and r.changes == 2 and r.firsts == 1


def test_left_aligned_apps_grow_into_the_widget_with_and_without_overflow(rig):
    widget_x = 1380                              # tray-anchored, left of the Widgets button's spot
    r = rig(widget_x)
    r.start(left_aligned(20))                    # ends at 981: 9 slots away, nothing polls
    assert not r.y.yielded
    fg = 0
    while not r.pending_probe():                 # opening a window must request a real measurement
        r.now += 2.0
        r.y.note_foreground_change()
        fg += 1
        assert fg < 10
    assert fg == 1                               # measurement is not gated by the slot prediction
    r.probe(left_aligned(28))                    # ends at 1333: 47 px clear
    assert not r.y.yielded
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)   # the "..." button ends at 1377
    assert r.y.yielded


def test_a_stray_button_under_the_widget_never_hides_it(rig):
    r = rig(1700)
    r.start(left_aligned(5, stray=(1700, 1744), widgets=False))
    assert not r.y.yielded


def test_dpi_125_uses_logical_coordinates(rig):
    # Physical group end 1650 = logical 1320. At 1340 the widget is 20 logical px clear (but would be
    # INSIDE the group if physical px were compared); at 1325 it is 5 px away - inside GAP.
    els = [_b("ToggleButton", "StartButton", 15, 71), _b(APP, "Appid: a", 71, 1650)]
    clear = rig(1340, dpi=1.25)
    clear.start(els)
    assert not clear.y.yielded
    near = rig(1325, dpi=1.25)
    near.start(els)
    assert near.y.yielded


# --- fail-safe ------------------------------------------------------------------------------------

def test_uia_failure_never_yields_and_a_lasting_failure_while_yielded_shows_it(rig):
    r = rig(1380)
    r.y.sync()
    r.probe(fail=True)
    assert not r.y.yielded
    r.now += T.SIDE_BAR_NEAR_RECHECK_MS / 1000.0
    r.y.sync()                                   # no group known: retried on the backed-off tick
    r.probe(left_aligned(28, overflow=True))
    assert r.y.yielded
    r.now += 2.0
    r.y.note_foreground_change()
    r.probe(fail=True)
    assert r.y.yielded and r.changes == 1        # a transient unknown keeps it aside (window storm) ...
    r.probe(fail=True, advance=T.APP_YIELD_UNKNOWN_HOLD_MS / 1000.0 + 0.1)
    assert not r.y.yielded and r.changes == 2    # ... a lasting one shows it (its only surface)


def test_a_bar_without_start_button_is_unknown(rig):
    r = rig(1380)
    r.start([_b(APP, "Appid: a", 101, 1400)])
    assert not r.y.yielded


def test_timed_out_probe_never_yields(rig, layout):
    r = rig(1380)
    r.y.sync()
    r.y._probe_timer.stop()
    r.y._fire_probe()
    with patch.object(taskbar_utils.time, "monotonic",
                      return_value=taskbar_utils._layout_state["started"] + 99):
        r.y._poll_probe()                        # past LAYOUT_PROBE_TIMEOUT_S, nothing landed
    assert not r.y.yielded and not r.y._inflight


def test_ineligible_context_detaches_and_unyields(rig):
    r = rig(1380)
    r.start(left_aligned(28, overflow=True))
    assert r.y.yielded
    r.eligible = False                           # side bar / Free Move / ExplorerPatcher bar
    r.y.sync()
    assert not r.y.yielded and r.y.attached_hwnd == 0


# --- the user's drop -------------------------------------------------------------------------------

def test_a_drop_onto_the_buttons_is_respected_until_seen_clear_once(rig):
    r = rig(900)
    r.start(left_aligned(5))                     # clear
    r.y.note_user_drop()                         # dropped on the buttons...
    r.probe(left_aligned(20), advance=1.0)       # ...which end at 981
    assert not r.y.yielded
    r.now += T.SIDE_BAR_NEAR_RECHECK_MS / 1000.0
    r.y.sync()
    r.probe(left_aligned(20))
    assert not r.y.yielded                       # still theirs
    r.widget_x = 1380                            # dragged away again (or apps closed): clear once
    r.y.note_user_drop()
    r.probe(left_aligned(27), advance=1.0)
    assert not r.y._state.suppressed
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert r.y.yielded                           # a later collision yields again


def test_nothing_is_decided_mid_drag(rig):
    r = rig(1380)
    r.start(left_aligned(27))
    r.y.note_foreground_change()
    r.busy = True
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert not r.y.yielded and r.pending_probe()  # re-asked once the drag is over
    r.busy = False
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert r.y.yielded


# --- cadence ---------------------------------------------------------------------------------------

def test_rate_limit_one_probe_per_500ms(rig):
    r = rig(1380)
    r.start(left_aligned(27))                    # 1289: 91 px away -> near (< 3 slots)
    r.y.note_foreground_change()
    assert r.pending_probe()
    assert r.y._probe_timer.remainingTime() > T.SIDE_BAR_MIN_PROBE_INTERVAL_MS - 50


def test_foreground_change_probes_now_and_800ms_later_when_near(rig):
    r = rig(1380)
    r.start(left_aligned(27))
    r.now += 2.0
    r.y.note_foreground_change()
    assert r.pending_probe() and r.y._followup_timer.isActive()
    assert r.y._followup_timer.interval() == T.SIDE_BAR_FOREGROUND_FOLLOWUP_MS
    r.probe(left_aligned(27))
    r.y._followup_timer.stop()
    r.now += 0.8
    r.y._on_followup()
    assert r.pending_probe()


def test_near_tick_stays_responsive_while_nothing_changes(rig):
    r = rig(1380)
    r.start(left_aligned(27))
    intervals = []
    for _ in range(6):
        r.now += 0.5
        r.y.sync()
        waited = 0.5
        while not r.pending_probe():
            r.now += 0.5
            waited += 0.5
            r.y.sync()
            assert waited < 200
        intervals.append(waited)
        r.probe(left_aligned(27))
    assert intervals == [T.APP_YIELD_ACTIVE_RECHECK_MS / 1000.0] * 6


def test_far_widget_tick_never_probes_but_yielded_one_does(rig):
    r = rig(1700)
    r.start(left_aligned(5, widgets=False))
    for _ in range(10):
        r.now += 3.5
        r.y.sync()
    assert not r.pending_probe()
    r2 = rig(1380)
    r2.start(left_aligned(28, overflow=True))
    assert r2.y.yielded
    r2.now += T.SIDE_BAR_NEAR_RECHECK_MS / 1000.0
    r2.y.sync()
    assert r2.pending_probe()


def test_keep_last_group_answers_while_the_recheck_is_pending(layout):
    taskbar_utils.request_taskbar_layout_probe(HWND)
    layout.land(CENTERED)
    taskbar_utils.request_taskbar_layout_probe(HWND, keep_last=True)
    assert taskbar_utils.taskbar_layout_probe_pending(HWND)
    assert taskbar_utils.taskbar_layout_group(HWND) == (674, 1032, 1247, 1080)


# --- PositionManager: who is eligible --------------------------------------------------------------

def _pm(edge=BOTTOM, tasklist=None, config=None, x=1380):
    tb = MagicMock(spec=TaskbarInfo)
    tb.hwnd, tb.dpi_scale, tb.rect, tb.height, tb.tasklist_rect = HWND, 1.0, (0, Y0, 1920, Y1), 48, tasklist
    tb.get_edge_position.return_value = edge
    screen = MagicMock()
    screen.geometry.return_value = QRect(0, 0, 1920, 1080)
    tb.get_screen.return_value = screen
    widget = MagicMock()
    widget.width.return_value, widget.height.return_value = WIDGET_W, 48
    widget.pos.return_value = QPoint(x, Y0)
    widget._dragging = False
    widget._is_context_menu_visible = False
    pm = PositionManager(WindowState(config=config or {}, widget=widget, taskbar_info=tb))
    return pm, tb, widget


def test_position_manager_context_only_for_native_horizontal_bars(q_app):
    pm, tb, widget = _pm()
    pm._app_overlap_info = tb
    tb.get_tray_rect.return_value = (1770, Y0, 1920, Y1)
    with patch("netspeedtray.core.system_events.read_taskbar_alignment", return_value=1),             patch.object(taskbar_utils, "widgets_button_enabled", return_value=True):
        ctx = pm._app_overlap_context()
    assert ctx == OverlapContext(hwnd=HWND, dpi=1.0, widget=(1380.0, 1380.0 + WIDGET_W), centered=True,
                                 layout_key=(1, 1770, True))
    tb.get_edge_position.return_value = RIGHT
    assert isinstance(pm._app_overlap_context(), str)              # side bars: #406's watcher
    tb.get_edge_position.return_value = BOTTOM
    tb.tasklist_rect = (0, Y0, 1200, Y1)
    assert isinstance(pm._app_overlap_context(), str)              # ExplorerPatcher / Win10
    tb.tasklist_rect = None
    pm._state.config["free_move"] = True
    assert isinstance(pm._app_overlap_context(), str)
    pm._state.config["free_move"] = False
    widget._dragging = True
    assert pm._app_overlap_context() == BUSY


def test_position_manager_yield_end_to_end_and_reset(layout, q_app):
    pm, tb, widget = _pm()
    pm.sync_app_overlap(tb)
    pm._app_yield._probe_timer.stop()
    pm._app_yield._fire_probe()
    layout.land(left_aligned(28, overflow=True))
    pm._app_yield._poll_probe()
    assert pm.is_yielding_to_apps() is True
    pm.stop_app_overlap()
    assert pm.is_yielding_to_apps() is False


def test_position_manager_forwards_drop_and_foreground(q_app):
    pm, _tb, _w = _pm()
    with patch.object(pm._app_yield, "note_user_drop") as drop, \
            patch.object(pm._app_yield, "note_foreground_change") as fg:
        pm.note_user_drop()
        pm.note_foreground_change()
    drop.assert_called_once()
    fg.assert_called_once()


def test_drag_release_tells_the_position_manager(q_app):
    from netspeedtray.core.input_handler import InputHandler
    from PyQt6.QtCore import Qt
    handler = InputHandler.__new__(InputHandler)
    handler.widget = MagicMock()
    handler.position_manager = MagicMock()
    handler.logger = MagicMock()
    handler._is_dragging = True
    handler._swallow_release = False
    handler._drag_start_pos = QPoint(0, 0)
    handler._save_dragged_position = MagicMock()
    event = MagicMock()
    event.button.return_value = Qt.MouseButton.LeftButton
    handler.handle_mouse_release(event)
    handler.position_manager.note_user_drop.assert_called_once()


# --- the visibility gate ---------------------------------------------------------------------------

@pytest.fixture
def refresh(monkeypatch):
    from netspeedtray.views.widget import main as widget_main
    state = {"obstructed": False}
    monkeypatch.setattr(widget_main, "get_taskbar_info",
                        lambda preferred_screen_name=None: types.SimpleNamespace(hwnd=HWND))
    monkeypatch.setattr(widget_main, "is_taskbar_visible", lambda tb, **_: True)
    monkeypatch.setattr(widget_main, "is_taskbar_obstructed", lambda tb, hwnd: state["obstructed"])
    # A real (stand-in) foreground window: a NULL foreground is "no information" to the fullscreen
    # gate since #503, so it could not report the obstruction these tests set up.
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 0x77)
    monkeypatch.setattr(widget_main, "is_window_on_screen", lambda h: bool(h))

    def run(yielded=False, keep_visible=False, obstructed=False, visible=True, holds_first_show=False,
            live=None, vetoes=False):
        """``live``: an AppOverlapYield whose real state the gate reads (sync / yielded / hold)."""
        state["obstructed"] = obstructed
        w = MagicMock()
        w.config = {"preferred_monitor": None, "free_move": False, "keep_visible_fullscreen": keep_visible}
        w._is_context_menu_visible = False
        w._dragging = False
        w._taskbar_lost_count = 0
        shown = {"v": visible}
        w.isVisible.side_effect = lambda: shown["v"]
        w.setVisible.side_effect = lambda v: shown.update(v=v)
        w.position_manager.refresh_float_state.return_value = None     # not free-floating
        w.position_manager.is_yielding_to_apps.return_value = yielded
        w.position_manager.app_yield_holds_first_show.return_value = holds_first_show
        w.position_manager.app_yield_vetoes_show.return_value = vetoes
        if live is not None:
            w.position_manager.sync_app_overlap.side_effect = lambda _tb: live.sync()
            w.position_manager.is_yielding_to_apps.side_effect = lambda: live.yielded
            w.position_manager.app_yield_holds_first_show.side_effect = lambda: live.holds_first_show
        widget_main.NetworkSpeedWidget._execute_refresh(w)
        w.position_manager.sync_app_overlap.assert_called_once()
        return w
    return run


def test_yield_hides_the_widget_on_the_refresh_path(refresh):
    w = refresh(yielded=True)
    w.setVisible.assert_called_once_with(False)
    w.position_manager.update_position.assert_not_called()          # it never moves for the apps


def test_keep_visible_fullscreen_does_not_override_the_yield(refresh):
    refresh(yielded=True, keep_visible=True).setVisible.assert_called_once_with(False)


def test_the_yield_ending_does_not_override_a_fullscreen_hide(refresh):
    refresh(yielded=False, obstructed=True).setVisible.assert_called_once_with(False)


def test_not_yielded_is_todays_behaviour(refresh):
    w = refresh(yielded=False, visible=False)
    w.setVisible.assert_called_once_with(True)


# --- the one-time heads-up -------------------------------------------------------------------------

def test_first_yield_notice_is_the_non_activating_flyout_once_ever(q_app):
    from netspeedtray.views.widget import main as main_mod
    i18n = types.SimpleNamespace(SIDE_BAR_NO_ROOM_TITLE="t", APP_OVERLAP_YIELD_BODY="b {setting}",
                                 HIDE_WHEN_APPS_COVER_LABEL="S", SETTINGS_WINDOW_TITLE="W", WIDGET_SETTINGS_GROUP="P")
    stub = types.SimpleNamespace(config={}, logger=MagicMock(), update_config=MagicMock(), i18n=i18n,
                                 _show_notice_flyout=MagicMock(return_value=True))
    stub._app_overlap_text = lambda t: main_mod.NetworkSpeedWidget._app_overlap_text(stub, t)
    stub._show_app_overlap_notice = lambda t, b: main_mod.NetworkSpeedWidget._show_app_overlap_notice(stub, t, b)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        main_mod.NetworkSpeedWidget._maybe_show_app_overlap_notice(stub)
        main_mod.NetworkSpeedWidget._maybe_show_app_overlap_notice(stub)
    stub._show_notice_flyout.assert_called_once_with("t", "b S")
    stub.update_config.assert_called_once_with({"app_overlap_notice_shown": True})


def test_notice_flag_is_kept_by_reset_all_and_validated():
    from netspeedtray.views.settings.dialog import SettingsDialog
    assert "app_overlap_notice_shown" in SettingsDialog.RESET_ALL_KEEPS
    assert constants.config.defaults.DEFAULT_CONFIG["app_overlap_notice_shown"] is False
    assert constants.config.defaults.VALIDATION_SCHEMA["app_overlap_notice_shown"]["type"] is bool

# --- rc.2 review of #438: a way back (H1) ---------------------------------------------------------

def test_the_setting_off_means_no_yield_and_ends_a_yield(rig):
    r = rig(1380)
    r.start(left_aligned(28, overflow=True))
    assert r.y.yielded
    r.eligible = False                           # Settings > Widget > Hide while app buttons cover...
    r.y.sync()
    assert not r.y.yielded and r.y.attached_hwnd == 0


def test_position_manager_reads_the_setting_default_on(q_app):
    pm, tb, _w = _pm()
    pm._app_overlap_info = tb
    assert isinstance(pm._app_overlap_context(), OverlapContext)   # absent key = the default, on
    pm._state.config["hide_when_apps_cover"] = False
    assert "setting" in pm._app_overlap_context()
    assert constants.config.defaults.DEFAULT_CONFIG["hide_when_apps_cover"] is True
    assert constants.config.defaults.VALIDATION_SCHEMA["hide_when_apps_cover"]["type"] is bool


def test_settings_widget_page_has_the_switch(q_app):
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.settings.pages.widget import WidgetPage
    page = WidgetPage(I18nStrings(), lambda: None)
    page.load_settings({"hide_when_apps_cover": False})
    assert page.get_settings()["hide_when_apps_cover"] is False
    page.load_settings({})
    assert page.get_settings()["hide_when_apps_cover"] is True


def test_second_launch_suspends_the_yield_for_the_session(rig):
    r = rig(1380)
    r.start(left_aligned(28, overflow=True))
    assert r.y.yielded
    assert r.y.suspend_for_session() is True
    assert not r.y.yielded and r.y.suspended
    for _ in range(5):                           # nothing re-attaches or probes for this session
        r.now += 5.0
        r.y.sync()
        r.y.note_foreground_change()
        assert not r.pending_probe() and not r.y.yielded
    assert r.y.suspend_for_session() is False    # a second one: it was not yielded


def test_second_launch_while_not_yielded_does_not_suspend(rig):
    """#373: a second launch that finds the widget NOT yielded (still starting, mid-hysteresis) leaves
    the yield working - relu616's widget sat over the app buttons for a whole session."""
    r = rig(1380)
    r.start(left_aligned(3))                     # plenty of room: shown
    assert not r.y.yielded
    assert r.y.suspend_for_session() is False
    assert not r.y.suspended and r.y.attached_hwnd == HWND


def _second_launch_widget(pm, *, fullscreen=False, visible=False, config=None, flyout_ok=True):
    """A stand-in widget running the REAL second-launch methods (#440's show_from_second_launch and the
    #24 stand-down / explanation), recording the order things happen in. ``config`` is shared across
    stand-ins to model a restart; ``flyout_ok`` is what showing the notice flyout returns."""
    from netspeedtray.views.widget import main as main_mod
    W = main_mod.NetworkSpeedWidget
    order = []
    i18n = types.SimpleNamespace(SIDE_BAR_NO_ROOM_TITLE="t", SECOND_LAUNCH_SHOWN_TITLE="t2",
                                 APP_OVERLAP_ACTIVATE_BODY="a {setting} {settings} {page}",
                                 HIDE_WHEN_APPS_COVER_LABEL="S", SETTINGS_WINDOW_TITLE="W", WIDGET_SETTINGS_GROUP="P")
    w = types.SimpleNamespace(logger=MagicMock(), i18n=i18n, config={} if config is None else config,
                              position_manager=pm, _taskbar_lost_count=3,
                              _ACTIVATE_FLYOUT_DELAY_MS=W._ACTIVATE_FLYOUT_DELAY_MS)
    w.update_config = lambda updates: w.config.update(updates)
    shown = {"v": visible}
    w.isVisible = lambda: shown["v"]
    w.setVisible = lambda v: (order.append(("setVisible", v)), shown.update(v=v))
    w._is_off_screen = lambda: False
    w._execute_refresh = lambda *a: order.append(("refresh", pm.is_yielding_to_apps()))
    w._show_notice_flyout = lambda title, body: (order.append(("flyout", title, body)), flyout_ok)[1]
    w.system_event_handler = types.SimpleNamespace(is_fullscreen_active=lambda: fullscreen)
    # 2.2.2 D3: the activate message goes through handle_activate_request; its step 2 (the "running"
    # panel) is a stub here - these tests are about step 1.
    w.show_running_panel = MagicMock(name="show_running_panel")
    w._app_is_quitting = lambda: False
    for name in ("handle_activate_request", "show_from_second_launch", "_stand_down_app_yield",
                 "_explain_app_yield_stand_down", "_app_overlap_text", "_show_second_launch_notice"):
        if hasattr(W, name):
            setattr(w, name, getattr(W, name).__get__(w))
    return w, order


def _stub_placement(pm):
    for name in ("reset_reseat_state", "update_position", "ensure_topmost", "reseat_above_taskbar"):
        setattr(pm, name, MagicMock(name=name))
    pm.is_buried_behind_taskbar = MagicMock(return_value=False)


def _yielded_pm(layout):
    pm, tb, _widget = _pm()
    pm.sync_app_overlap(tb)
    pm._app_yield._probe_timer.stop()
    pm._app_yield._fire_probe()
    layout.land(left_aligned(28, overflow=True))
    pm._app_yield._poll_probe()
    assert pm.is_yielding_to_apps() is True
    _stub_placement(pm)
    return pm, tb


def test_second_launch_un_yields_first_then_shows_then_explains(layout, q_app):
    from netspeedtray.views.widget import main as main_mod
    pm, _tb = _yielded_pm(layout)
    pm.update_position.side_effect = lambda *a, **k: order.append(("update_position", pm.is_yielding_to_apps()))
    w, order = _second_launch_widget(pm)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch()
    # 1. the yield is off before anything is shown; 2. #440's show + re-place; 3. the flyout, last.
    assert order[0] == ("setVisible", True)
    assert ("update_position", False) in order and ("refresh", False) in order
    assert order[-1] == ("flyout", "t2", "a S W P")   # its own title (#373 R3), not the side-bar one
    assert pm._app_yield.suspended and pm.is_yielding_to_apps() is False
    assert w.config["second_launch_notice_shown"] is True


def test_second_launch_without_a_yield_shows_no_flyout(layout, q_app):
    from netspeedtray.views.widget import main as main_mod
    pm, tb, _widget = _pm()
    _stub_placement(pm)
    w, order = _second_launch_widget(pm)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch()
    assert ("setVisible", True) in order
    assert not [o for o in order if o[0] == "flyout"]
    assert not pm._app_yield.suspended             # #373: nothing to stand down, the yield stays on


def test_second_launch_while_starting_keeps_the_yield_for_the_next_full_bar(layout, q_app):
    """#373 (relu616, rc.3): the second launch came while the widget was NOT yielded - attached, its
    first probe still out. The yield must stay on: the full-bar reading that lands next hides it."""
    from netspeedtray.views.widget import main as main_mod
    pm, tb, _widget = _pm()
    pm.sync_app_overlap(tb)
    pm._app_yield._probe_timer.stop()
    pm._app_yield._fire_probe()                    # in flight, nothing landed yet
    assert pm.is_yielding_to_apps() is False
    _stub_placement(pm)
    w, order = _second_launch_widget(pm)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch()
    assert pm._app_yield.suspended is False
    assert not [o for o in order if o[0] == "flyout"]
    layout.land(left_aligned(28, overflow=True))
    pm._app_yield._poll_probe()
    assert pm.is_yielding_to_apps() is True        # the yield still works


def test_second_launch_notice_shows_once_ever(layout, q_app):
    """#373 R3: the stand-down happens on every second launch that finds the widget yielded, but its
    notice only the first time ever (``second_launch_notice_shown`` persists across restarts)."""
    from netspeedtray.views.widget import main as main_mod
    config = {}
    flyouts = []
    for _session in range(2):                      # a restart in between: a fresh pm + widget, same config
        pm, _tb = _yielded_pm(layout)
        w, order = _second_launch_widget(pm, config=config)
        with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
            w.show_from_second_launch()
        assert pm._app_yield.suspended and pm.is_yielding_to_apps() is False
        flyouts += [o for o in order if o[0] == "flyout"]
    assert len(flyouts) == 1
    assert config["second_launch_notice_shown"] is True


def test_install_then_launch_stands_down_and_explains(layout, q_app):
    """#373 review: Setup's Finish-page launch starts the app, it yields at once on a full bar, and the
    user double-clicks the shortcut seconds later. That is the user asking - stand down + notice, even
    though the running instance is only seconds old (an instance-age grace swallowed exactly this)."""
    import time
    from netspeedtray.views.widget import main as main_mod
    pm, _tb = _yielded_pm(layout)
    w, order = _second_launch_widget(pm)
    w._reachable_since = time.monotonic()          # just started (what an instance-age check would read)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch()                # the activate message's default: a user launch
    assert pm._app_yield.suspended and pm.is_yielding_to_apps() is False
    assert order[0] == ("setVisible", True) and order[-1] == ("flyout", "t2", "a S W P")
    assert w.config["second_launch_notice_shown"] is True


def test_sign_in_duplicate_leaves_a_yielded_widget_aside(layout, q_app):
    """#373: the SECOND process said it is a duplicate autostart at sign-in (wParam): the yield is
    untouched, a yielded widget stays aside, no notice."""
    from netspeedtray.views.widget import main as main_mod
    pm, _tb = _yielded_pm(layout)
    w, order = _second_launch_widget(pm)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch(sign_in_duplicate=True)
    assert pm._app_yield.suspended is False and pm.is_yielding_to_apps() is True
    assert order == []                             # no show, no flyout
    assert "second_launch_notice_shown" not in w.config


def test_only_the_first_sign_in_duplicate_is_ignored(layout, q_app):
    """#373 re-review: a deliberate launch within the sign-in window also arrives flagged. Only the
    FIRST flagged activation of an instance is the duplicate autostart; the next one, flagged too, is
    the user - it stands down and explains."""
    from netspeedtray.views.widget import main as main_mod
    pm, _tb = _yielded_pm(layout)
    w, order = _second_launch_widget(pm)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch(sign_in_duplicate=True)
    assert pm._app_yield.suspended is False and order == []
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch(sign_in_duplicate=True)
    assert pm._app_yield.suspended and pm.is_yielding_to_apps() is False
    assert order[0] == ("setVisible", True) and order[-1] == ("flyout", "t2", "a S W P")


def test_sign_in_duplicate_while_not_yielded_still_shows_and_reseats(layout, q_app):
    from netspeedtray.views.widget import main as main_mod
    pm, tb, _widget = _pm()
    _stub_placement(pm)
    w, order = _second_launch_widget(pm)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch(sign_in_duplicate=True)
    assert ("setVisible", True) in order and not [o for o in order if o[0] == "flyout"]
    pm.ensure_topmost.assert_called_once_with()
    assert pm._app_yield.suspended is False


def test_the_activate_wparam_reaches_the_second_launch_path(layout, q_app):
    """The REAL atom through nativeEvent: wParam 1 (the second process's sign-in verdict) leaves the yield
    alone; wParam 0 (a user launch, and all any pre-rc.4 sender posts) stands it down."""
    import ctypes
    from netspeedtray.core import shutdown_channel
    from netspeedtray.views.widget import main as main_mod
    for wparam, suspended in ((constants.app.ACTIVATE_WPARAM_SIGN_IN_DUPLICATE, False),
                              (constants.app.ACTIVATE_WPARAM_USER, True)):
        pm, _tb = _yielded_pm(layout)
        w, _order = _second_launch_widget(pm)
        msg = main_mod._NativeMSG()
        msg.message = shutdown_channel.activate_message_id()
        msg.wParam = wparam
        with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
            assert main_mod.NetworkSpeedWidget.nativeEvent(
                w, b"windows_generic_MSG", ctypes.addressof(msg)) == (True, 0)
        assert pm._app_yield.suspended is suspended
        assert w.show_running_panel.called is suspended   # D3: the panel only for the user's launch


def test_second_launch_notice_flag_waits_for_the_flyout(layout, q_app):
    """#373 review: the flag is saved when the (delayed) flyout really showed - not when it was queued,
    and not at all when showing failed (the next yielded launch may then try again)."""
    from netspeedtray.views.widget import main as main_mod
    pm, _tb = _yielded_pm(layout)
    w, order = _second_launch_widget(pm)
    queued = []
    with patch.object(main_mod.QTimer, "singleShot",
                      side_effect=lambda ms, fn: queued.append(fn) if ms == w._ACTIVATE_FLYOUT_DELAY_MS else fn()):
        w.show_from_second_launch()
    assert len(queued) == 1 and "second_launch_notice_shown" not in w.config   # queued, not shown yet
    queued.pop()()
    assert w.config["second_launch_notice_shown"] is True
    # A failed show saves nothing.
    config = {}
    pm2, _tb2 = _yielded_pm(layout)
    w2, order2 = _second_launch_widget(pm2, config=config, flyout_ok=False)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w2.show_from_second_launch()
    assert [o for o in order2 if o[0] == "flyout"] and "second_launch_notice_shown" not in config
    assert w2._second_launch_notice_shown is False


def test_second_launch_notice_flag_is_kept_by_reset_all():
    from netspeedtray.views.settings.dialog import SettingsDialog
    assert "second_launch_notice_shown" in SettingsDialog.RESET_ALL_KEEPS
    assert constants.config.defaults.DEFAULT_CONFIG["second_launch_notice_shown"] is False
    assert constants.config.defaults.VALIDATION_SCHEMA["second_launch_notice_shown"]["type"] is bool


def test_second_launch_under_fullscreen_stands_down_but_shows_nothing(layout, q_app):
    from netspeedtray.views.widget import main as main_mod
    pm, _tb = _yielded_pm(layout)
    w, order = _second_launch_widget(pm, fullscreen=True)
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        w.show_from_second_launch()
    assert order == []                             # no show, no flyout over the fullscreen app
    assert pm.is_yielding_to_apps() is False       # but it comes back when the fullscreen app ends


def test_the_real_activate_message_runs_the_real_second_launch_path(layout, q_app):
    """End to end: the REAL registered NetSpeedTray_Activate_v1 atom through nativeEvent into the real
    show_from_second_launch, which un-yields the real AppOverlapYield."""
    import ctypes
    from netspeedtray.core import shutdown_channel
    from netspeedtray.views.widget import main as main_mod
    atom = shutdown_channel.activate_message_id()
    assert atom and atom == main_mod._WM_NST_ACTIVATE
    assert atom >= 0xC000                          # a RegisterWindowMessage atom, not a fixed WM_*
    pm, _tb = _yielded_pm(layout)
    w, order = _second_launch_widget(pm)
    msg = main_mod._NativeMSG()
    msg.message = atom
    with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
        result = main_mod.NetworkSpeedWidget.nativeEvent(w, b"windows_generic_MSG", ctypes.addressof(msg))
    assert result == (True, 0)                     # #440 consumes its own message
    assert pm.is_yielding_to_apps() is False and pm._app_yield.suspended
    # wParam 0 is the user: the "running" panel is the one surface (C4), no stand-down flyout.
    assert order[0] == ("setVisible", True) and not [o for o in order if o[0] == "flyout"]
    w.show_running_panel.assert_called_once()


def test_notices_say_how_to_get_the_widget_back_in_every_locale():
    import json
    import pathlib
    folder = pathlib.Path(constants.__file__).parent / "locales"
    en = json.loads((folder / "en_US.json").read_text(encoding="utf-8"))
    assert "start NetSpeedTray again" in en["APP_OVERLAP_YIELD_BODY"]
    for f in folder.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        for key in ("APP_OVERLAP_YIELD_BODY", "APP_OVERLAP_ACTIVATE_BODY"):
            text = d[key].format(setting="<S>", settings="<W>", page="<P>")
            assert "<S>" in text and "<W>" in text and "<P>" in text, (f.name, key)


# --- H2: the drop baseline survives a restart -------------------------------------------------------

def test_a_drop_on_the_buttons_is_saved_and_kept_after_a_restart(rig):
    r = rig(900, drop_key=-500)
    r.start(left_aligned(5))
    r.y.note_user_drop()
    r.probe(left_aligned(20), advance=1.0)       # on the buttons, by choice
    assert not r.y.yielded and r.persisted == [-500]
    r.close()
    # Restart: a fresh watcher, the saved offset still matches the user's offset.
    again = rig(900, drop_key=-500, saved_drop=-500)
    again.start(left_aligned(20))
    assert not again.y.yielded                   # no instant hide on launch (live: x 905)
    # Seen clear once (apps closed): the baseline is spent and cleared from the config.
    again.y.note_foreground_change()
    again.probe(left_aligned(3), advance=1.0)
    assert again.persisted[-1] is None
    while not again.pending_probe():             # apps opening again, one foreground change each
        again.now += 2.0
        again.y.note_foreground_change()
    again.probe(left_aligned(20), advance=1.0)
    assert again.y.yielded


def test_a_different_offset_than_the_saved_drop_is_not_suppressed(rig):
    r = rig(900, drop_key=-480, saved_drop=-500)  # dragged elsewhere since
    r.start(left_aligned(20))
    assert r.y.yielded


def test_reset_position_clears_the_saved_drop(rig):
    r = rig(900, drop_key=-500, saved_drop=-500)
    r.start(left_aligned(20))
    r.y.note_position_reset()
    assert r.persisted[-1] is None


def test_position_manager_persists_the_drop_through_the_widget(q_app):
    pm, _tb, _w = _pm()
    saved = []
    pm.on_app_yield_persist = saved.append
    pm._persist_app_drop(-500)
    assert pm._state.config["app_overlap_drop_offset"] == -500 and saved == [{"app_overlap_drop_offset": -500}]
    from netspeedtray.views.settings.dialog import SettingsDialog
    assert "app_overlap_drop_offset" in SettingsDialog.RESET_ALL_KEEPS
    schema = constants.config.defaults.VALIDATION_SCHEMA["app_overlap_drop_offset"]
    assert schema["type"] == (int, type(None)) and schema["default"] is None


def test_position_manager_context_carries_the_drop_key_and_saved_drop(q_app):
    pm, tb, _w = _pm(config={"tray_offset_x": -500, "app_overlap_drop_offset": -500})
    pm._app_overlap_info = tb
    ctx = pm._app_overlap_context()
    assert ctx.drop_key == -500 and ctx.saved_drop == -500
    pm._state.config["tray_offset_x"] = constants.config.defaults.DEFAULT_TRAY_OFFSET_X
    assert pm._app_overlap_context().drop_key is None


# --- H3: a hidden widget is judged where it WOULD be ------------------------------------------------

def test_hidden_widget_is_judged_at_its_computed_position(q_app):
    from netspeedtray.core.position_manager import ScreenPosition
    pm, tb, widget = _pm(x=1227)                  # the stale window spot (live: 1255 -> 1227)
    pm._app_overlap_info = tb
    widget.isVisible.return_value = False
    with patch.object(pm._calculator, "calculate_position", return_value=ScreenPosition(1255, Y0)) as calc:
        ctx = pm._app_overlap_context()
    assert ctx.widget == (1255.0, 1255.0 + WIDGET_W)
    assert calc.called                            # (rc.3: also asked for both default spots)
    widget.isVisible.return_value = True          # shown: its real position
    assert pm._app_overlap_context().widget[0] == 1227.0


def test_a_stale_hidden_spot_does_not_keep_it_hidden(rig):
    r = rig(1227)
    r.start(CENTERED)                             # group ends 1247: the stale spot overlaps
    assert r.y.yielded
    r.widget_x = 1255                             # the would-be spot: clear (exactly GAP)
    r.now += T.SIDE_BAR_NEAR_RECHECK_MS / 1000.0
    r.y.sync()
    r.probe(CENTERED)
    r.probe(CENTERED, advance=0.5)
    assert not r.y.yielded


# --- M4: mirrors don't yield --------------------------------------------------------------------------

def test_a_disabled_yield_never_probes_or_hides(rig):
    r = rig(1380, enabled=False)
    for _ in range(5):
        r.y.sync()
        r.y.note_foreground_change()
        r.now += 5.0
    assert not r.pending_probe() and not r.y.yielded and r.y.attached_hwnd == 0


def test_position_manager_can_be_built_without_the_yield(q_app):
    tb = _pm()[1]
    widget = MagicMock()
    pm = PositionManager(WindowState(config={}, widget=widget, taskbar_info=tb), app_yield_enabled=False)
    pm.sync_app_overlap(tb)
    assert pm.is_yielding_to_apps() is False and pm._app_yield.attached_hwnd == 0


# --- rc.5 #373: "Show on all taskbars" copies yield on THEIR bar, without the probe slot ------------------

MAIN_BAR = 7070      # the main widget's bar: it holds the one-taskbar probe slot


@pytest.fixture
def bg(layout, monkeypatch):
    """The layout fixture plus the REAL background probe (conftest no-ops it for every other test)."""
    monkeypatch.setattr(taskbar_utils, "request_background_layout_probe", REAL_BACKGROUND_PROBE)
    return layout


def _main_holds_the_slot(bg):
    taskbar_utils.request_taskbar_layout_probe(MAIN_BAR)
    bg.land(CENTERED)
    assert taskbar_utils._layout_state["hwnd"] == MAIN_BAR


def _assert_main_slot_untouched():
    assert taskbar_utils._layout_state["hwnd"] == MAIN_BAR
    assert not taskbar_utils.taskbar_layout_probe_pending(MAIN_BAR)
    assert taskbar_utils.taskbar_layout_group(MAIN_BAR) == (674, 1032, 1247, 1080)


def test_a_copy_yields_on_its_own_bar_without_taking_the_main_widgets_probe_slot(rig, bg):
    """Each copy probing through the slot would evict the main widget's reading (its yield then reads
    'unknown' and the slot thrashes between bars): a copy's probes go to the background queue."""
    _main_holds_the_slot(bg)
    r = rig(1380, background_probes=True)
    r.start(left_aligned(28, overflow=True))
    assert r.y.yielded and r.changes == 1
    _assert_main_slot_untouched()
    assert True not in bg.requests[1:]              # no keep_last slot re-check was asked for
    # ...and it comes back by the same hysteresis: two clear readings >= 300 ms apart.
    r.y._schedule(0)
    r.probe(left_aligned(3))
    assert r.y.yielded
    r.probe(left_aligned(3), advance=T.APP_YIELD_SHOW_CONFIRM_MS / 1000.0)
    assert not r.y.yielded
    _assert_main_slot_untouched()


def test_a_copy_probe_stays_in_flight_until_its_bar_lands(rig, bg):
    _main_holds_the_slot(bg)
    r = rig(1380, background_probes=True)
    r.y.sync()
    r.y._probe_timer.stop()
    r.y._fire_probe()
    r.y._poll_probe()                                   # nothing landed yet: still polling
    assert r.y._inflight and r.y._poll_timer.isActive()
    bg.land(left_aligned(28, overflow=True))
    r.y._poll_probe()
    assert not r.y._inflight and r.y.yielded


def test_a_copy_probe_that_never_lands_times_out_as_unknown(rig, bg):
    _main_holds_the_slot(bg)
    r = rig(1380, background_probes=True)
    r.y.sync()
    r.y._probe_timer.stop()
    r.y._fire_probe()
    bg.workers.clear()                              # a hung Explorer: the probe never lands
    r.y._poll_probe()
    assert r.y._inflight                                # still waiting inside the timeout
    r.now += taskbar_utils.LAYOUT_PROBE_TIMEOUT_S + 0.1
    r.y._poll_probe()
    assert not r.y._inflight and not r.y.yielded


def test_a_copy_ignores_a_landing_whose_probe_began_before_it_asked(rig, bg):
    """Review M1: a probe of this bar already running when the copy fired (the 30 s tray-less refresh, a
    slow earlier re-check) lands the bar as it WAS - taken as this reading, every judgement would lag
    one probe and two 'clear' readings could show the copy over buttons that came back."""
    _main_holds_the_slot(bg)
    r = rig(1380, background_probes=True)
    r.y.sync()
    r.y._probe_timer.stop()
    r.y._fire_probe()
    with taskbar_utils._layout_lock:                    # the older probe lands: a clear bar
        taskbar_utils._store_landed_layout(HWND, {"group": (12, Y0, 300, Y1),
                                                  "probe_start": r.y._fired_mono - 0.5})
    r.y._poll_probe()
    assert r.y._inflight and not r.y.yielded            # not this probe's reading: still waiting
    bg.land(left_aligned(28, overflow=True))            # this probe: the buttons reach the copy
    r.y._poll_probe()
    assert not r.y._inflight and r.y.yielded


def test_a_copy_whose_bar_holds_the_slot_re_checks_it_there(rig, bg):
    """The copy's own bar can be the slot's (its fresh dock probe): the background request is then a
    keep_last re-check of that bar, and it still lands as this reading."""
    taskbar_utils.request_taskbar_layout_probe(HWND)
    bg.land(left_aligned(3))
    r = rig(1380, background_probes=True)
    r.start(left_aligned(28, overflow=True))
    assert r.y.yielded
    assert bg.requests[-1] is True                      # a keep_last re-check, not a fresh slot probe


def _copy_pm(*, config=None, x=1380, dpi=1.0, origin=0, width_px=1920):
    """A PositionManager built the way a mirror builds it, on a bottom bar of its own screen."""
    pm, tb, widget = _pm(config=config, x=x)
    pm._app_yield.detach()
    tb.dpi_scale = dpi
    tb.rect = (origin, Y0, origin + width_px, Y1)
    tb.get_tray_rect.return_value = None
    screen = MagicMock()
    screen.geometry.return_value = QRect(origin, 0, int(width_px / dpi), int(1080 / dpi))
    tb.get_screen.return_value = screen
    copy = PositionManager(WindowState(config=pm._state.config, widget=widget, taskbar_info=tb),
                           app_yield_copy=True)
    return copy, tb, widget


def _probe_pm(pm, bg, elements):
    pm._app_yield._probe_timer.stop()
    pm._app_yield._fire_probe()
    bg.land(elements)
    pm._app_yield._poll_probe()


def test_a_copy_never_shows_the_first_yield_notice_nor_touches_the_main_drop(bg, q_app):
    """The first-yield notice and the saved drop are the main widget's (#472 stays main-only): a copy
    yielding must not show a notice per copy, and a copy seeing its bar clear must not clear the main
    widget's 'dropped on the buttons' offset."""
    _main_holds_the_slot(bg)
    config = {"app_overlap_drop_offset": -420}
    pm, tb, _w = _copy_pm(config=config)
    pm.on_app_yield_first = first = MagicMock()
    pm.on_app_yield_persist = persist = MagicMock()
    with patch.object(taskbar_utils, "widgets_button_enabled", return_value=False):
        ctx = pm._app_overlap_context()
        assert ctx.drop_key is None and ctx.saved_drop is None
        pm.sync_app_overlap(tb)
        _probe_pm(pm, bg, left_aligned(28, overflow=True))
        assert pm.is_yielding_to_apps() is True
        pm._app_yield._schedule(0)
        _probe_pm(pm, bg, left_aligned(3))          # clear: would spend a drop baseline
    first.assert_not_called()
    persist.assert_not_called()
    assert config["app_overlap_drop_offset"] == -420
    _assert_main_slot_untouched()


def test_a_copy_obeys_the_setting_off(bg, q_app):
    pm, tb, _w = _copy_pm(config={"hide_when_apps_cover": False})
    pm.sync_app_overlap(tb)
    assert pm._app_yield.attached_hwnd == 0 and pm.is_yielding_to_apps() is False
    assert not pm._app_yield._probe_timer.isActive()


def test_a_copy_on_a_mixed_dpi_secondary_judges_in_its_screens_logical_px(bg, q_app):
    """A copy on a 150 % secondary right of the primary (#473's VM layout): the UIA group (physical px)
    converts around THAT screen's Qt origin, as the copy's own window position is in it."""
    def shifted(elements, dx):
        return [(c, a, (r[0] + dx, r[1], r[2] + dx, r[3])) for c, a, r in elements]
    _main_holds_the_slot(bg)
    origin = 1920
    # 28 apps + overflow end at physical 1920 + 1377 = 3297 -> logical 1920 + 1377 / 1.5 = 2838.
    pm, tb, widget = _copy_pm(x=2900, dpi=1.5, origin=origin)
    with patch.object(taskbar_utils, "widgets_button_enabled", return_value=False), \
            patch.object(taskbar_utils, "current_dpi_for_hwnd", return_value=1.5):
        pm.sync_app_overlap(tb)
        _probe_pm(pm, bg, shifted(left_aligned(28, overflow=True, widgets=False), origin))
        assert pm.is_yielding_to_apps() is False        # 62 logical px clear (raw physical px would collide)
        widget.pos.return_value = QPoint(2840, Y0)      # now within the gap of the group's end
        pm._app_yield._schedule(0)
        _probe_pm(pm, bg, shifted(left_aligned(28, overflow=True, widgets=False), origin))
        assert pm.is_yielding_to_apps() is True
    _assert_main_slot_untouched()


def test_a_copy_on_a_side_bar_never_yields_like_the_main_widget(bg, q_app):
    pm, tb, _w = _copy_pm()
    tb.get_edge_position.return_value = RIGHT
    pm.sync_app_overlap(tb)
    assert pm._app_yield.attached_hwnd == 0 and pm.is_yielding_to_apps() is False


# --- lows --------------------------------------------------------------------------------------------

def test_explorer_restart_keeps_a_yield_instead_of_flashing(rig):
    r = rig(1380)
    r.start(left_aligned(28, overflow=True))
    assert r.y.yielded and r.changes == 1
    # Explorer gone: #440's holding_for_taskbar hides the widget and _execute_refresh returns
    # BEFORE syncing the yield - so nothing reaches it for those seconds (no second hold).
    r.now += 3.0
    r.hwnd = HWND + 1                             # the re-created taskbar
    r.y.sync()
    assert r.y.yielded and r.y.attached_hwnd == HWND + 1
    r.probe(fail=True, advance=0.5)               # its first probe sees no buttons yet (live C5)
    assert r.y.yielded and r.pending_probe()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert r.y.yielded and r.changes == 1         # never shown in between


def test_no_taskbar_after_440s_hold_lets_go_at_once(rig):
    """The yield only sees NO_TASKBAR once #440's missing-taskbar hold has run out (15 s): it must not
    start a second 15 s hold of its own."""
    r = rig(1380)
    r.start(left_aligned(28, overflow=True))
    r.no_taskbar = True
    r.y.sync()
    assert not r.y.yielded and r.y.attached_hwnd == 0


def test_execute_refresh_never_syncs_the_yield_while_440_holds(monkeypatch):
    from netspeedtray.views.widget import main as widget_main
    monkeypatch.setattr(widget_main, "get_taskbar_info", lambda preferred_screen_name=None: types.SimpleNamespace(hwnd=0))
    monkeypatch.setattr(widget_main.win32gui, "GetForegroundWindow", lambda: 0)
    w = MagicMock()
    w.config = {"preferred_monitor": None, "free_move": False, "keep_visible_fullscreen": False}
    w._is_context_menu_visible = w._dragging = False
    w._taskbar_lost_count = 0
    w._no_taskbar_ticks = 0
    w.position_manager.refresh_float_state.return_value = None
    w.position_manager.holding_for_taskbar.return_value = True
    widget_main.NetworkSpeedWidget._execute_refresh(w)
    w.position_manager.sync_app_overlap.assert_not_called()


def test_unknown_after_the_hold_shows_it(rig):
    r = rig(1380)
    r.start(left_aligned(28, overflow=True))
    r.hwnd = HWND + 1
    r.y.sync()
    r.now += T.APP_YIELD_NEW_TASKBAR_HOLD_MS / 1000.0 + 1
    r.probe(fail=True)
    assert not r.y.yielded


def _tick_gaps(r, elements, seconds, step=0.25):
    """Drive the 1 s tick in ``step`` s increments for ``seconds``; the gaps between probes."""
    gaps, last, end = [], r.now, r.now + seconds
    while r.now < end:
        r.now += step
        r.y.sync()
        if r.pending_probe():
            gaps.append(round(r.now - last, 2))
            last = r.now
            r.probe(elements)
    return gaps


def test_yielded_rechecks_every_second_while_active_then_back_off_to_the_idle_cap(rig):
    r = rig(1380)
    crowded = left_aligned(28, overflow=True)
    r.start(crowded)
    assert r.y.yielded
    gaps = _tick_gaps(r, crowded, 120.0)
    active = T.APP_YIELD_ACTIVE_WINDOW_MS / 1000.0
    assert set(gaps[:int(active) - 1]) == {T.APP_YIELD_ACTIVE_RECHECK_MS / 1000.0}
    assert max(gaps) <= T.APP_YIELD_IDLE_RECHECK_MAX_MS / 1000.0 + 0.25
    assert gaps[-1] == pytest.approx(T.APP_YIELD_IDLE_RECHECK_MAX_MS / 1000.0, abs=0.3)
    # Hours crowded: a probe every 8 s, not every second (one probe ~19 ms of CPU incl. Explorer's).
    assert len(gaps) < 120.0 / 2


def test_a_long_idle_yield_still_returns_within_the_idle_cap_on_a_background_close(rig):
    r = rig(1380)
    crowded = left_aligned(28, overflow=True)
    r.start(crowded)
    _tick_gaps(r, crowded, 300.0)
    assert r.y.yielded
    waited = 0.0
    while not r.pending_probe():                 # an app closed in the background: no foreground hint
        r.now += 0.25
        waited += 0.25
        r.y.sync()
    assert waited <= T.APP_YIELD_IDLE_RECHECK_MAX_MS / 1000.0
    r.probe(left_aligned(20))
    r.probe(left_aligned(20), advance=0.5)
    assert not r.y.yielded


def test_foreground_change_restores_the_one_second_cadence_after_idle(rig):
    r = rig(1380)
    near = left_aligned(27)                       # 91 px clear: near, never yields
    r.start(near)
    _tick_gaps(r, near, 120.0)
    assert r.y._near_interval_ms == T.APP_YIELD_IDLE_RECHECK_MAX_MS
    r.y.note_foreground_change()
    r.probe(near)
    r.y._followup_timer.stop()
    r.y._followups_left = 0
    assert set(_tick_gaps(r, near, 10.0)) == {T.APP_YIELD_ACTIVE_RECHECK_MS / 1000.0}


def test_a_tick_slightly_under_one_second_after_the_probe_still_rechecks(rig):
    """The tick is a 1000 ms QTimer and its probe fires a few ms after it: without slack the next
    tick sees 0.99x s and skips (real-QTimer measurement: median gap 2.0 s, not 1 s)."""
    r = rig(1380)
    near = left_aligned(27)
    r.start(near)
    r.now += 0.995
    r.y.sync()
    assert r.pending_probe()


def test_centred_prediction_grows_half_a_slot_at_each_end():
    slot = constants.layout.APP_BUTTON_SLOT_PX
    assert predict_group((674.0, 1247.0), 2, True) == (674.0 - slot, 1247.0 + slot)
    assert predict_group((12.0, 981.0), 2, False) == (12.0, 981.0 + 2 * slot)
    assert predict_group((12.0, 981.0), 1, None) == (12.0 - slot, 981.0 + slot)


def test_even_a_far_centred_bar_is_measured_after_one_foreground_change(rig):
    r = rig(OWNER_WIDGET_X, centered=True)
    r.start(CENTERED)
    r.now += 2.0
    r.y.note_foreground_change()
    assert r.pending_probe()


def test_shutdown_and_restart_log_their_own_reason(rig, caplog):
    import logging
    r = rig(1380)
    r.start(left_aligned(28, overflow=True))
    with caplog.at_level(logging.INFO, logger="NetSpeedTray.AppOverlapYield"):
        r.hwnd = HWND + 1                         # Explorer restart: no "off" line at all
        r.y.sync()
        assert not [x for x in caplog.messages if "yield off" in x]
        r.y.detach("shutting down")
    assert any("shutting down" in x for x in caplog.messages)
    assert not any("no longer" in x for x in caplog.messages)


def test_a_copys_yield_lines_carry_its_tag_and_the_main_widgets_do_not(caplog, q_app):
    """VM follow-up (#478): the main widget and every copy logged identical yield lines - a tester's
    log could not tell which window stepped aside. A copy's lines carry its PositionManager tag."""
    import logging
    copy = AppOverlapYield(lambda: None, lambda: None, log_tag="mirror D-1a2b")
    main = AppOverlapYield(lambda: None, lambda: None)
    for y in (copy, main):
        y._hwnd = HWND
        y._state.yielded = True
    with caplog.at_level(logging.INFO, logger="NetSpeedTray.AppOverlapYield"):
        copy.detach("test")
        main.detach("test")
    lines = [m for m in caplog.messages if "App-button yield off" in m]
    assert lines == ["[mirror D-1a2b] App-button yield off: test.", "App-button yield off: test."]
    tb = _pm()[1]
    pm = PositionManager(WindowState(config={}, widget=MagicMock(), taskbar_info=tb),
                         log_tag="mirror D-1a2b", app_yield_copy=True)
    assert pm._app_yield._log.extra == {"tag": "mirror D-1a2b"}


def test_wide_labelled_button_is_measured_even_when_old_model_is_far(rig):
    r = rig(500, centered=False)
    r.start(left_aligned(1, widgets=False))       # last app ends at 145, well outside the near band
    wide = [_b("ToggleButton", "StartButton", 12, 57),
            _b("ToggleButton", "SearchButton", 57, 101),
            _b(APP, "Appid: wide labelled window", 101, 601)]
    r.now += 1.0
    r.y.note_foreground_change()
    assert r.pending_probe()
    r.probe(wide)
    assert r.y.yielded


def test_followup_detects_layout_that_changes_after_first_800ms(rig):
    r = rig(1380, centered=False)
    original = left_aligned(27, widgets=False)
    r.start(original)
    r.now += 1.0
    r.y.note_foreground_change()
    r.probe(original)
    r.y._followup_timer.stop()
    r.now += 0.8
    r.y._on_followup()
    r.probe(original)                            # first follow-up still sees the old layout
    assert not r.y.yielded and r.y._followup_timer.isActive()
    r.y._followup_timer.stop()
    r.now += 0.8
    r.y._on_followup()
    r.probe(left_aligned(30, widgets=False))      # final layout only arrives after 800 ms
    assert r.y.yielded


def test_far_bar_followup_burst_is_bounded_and_then_idle(rig, layout):
    r = rig(OWNER_WIDGET_X, centered=True)
    r.start(CENTERED)
    r.now += 1.0
    r.y.note_foreground_change()
    r.probe(CENTERED)
    for _ in range(T.APP_YIELD_FOREGROUND_FOLLOWUPS):
        r.y._followup_timer.stop()
        r.now += 0.8
        r.y._on_followup()
        r.probe(CENTERED)
    assert not r.y._followup_timer.isActive() and r.y._followups_left == 0
    assert len(layout.requests) == 2 + T.APP_YIELD_FOREGROUND_FOLLOWUPS
    for _ in range(60):
        r.now += 1.0
        r.y.sync()
        assert not r.pending_probe()


def test_background_close_returns_widget_without_a_foreground_change(rig):
    r = rig(1380)
    crowded = left_aligned(28, overflow=True)
    r.start(crowded)
    for _ in range(12):                          # do not accumulate a long idle back-off
        r.now += 1.0
        r.y.sync()
        r.probe(crowded)
    assert r.y.yielded
    r.now += 1.0                                # background close: no foreground hint
    r.y.sync()
    r.probe(left_aligned(20))
    assert r.y.yielded and r.pending_probe()     # still require the anti-flicker confirmation
    r.probe(left_aligned(20), advance=0.5)
    assert not r.y.yielded


def test_foreground_event_resets_old_backoff_and_works_before_first_layout(rig):
    r = rig(1380)
    r.y.sync()                                  # attach, initial probe has not landed yet
    r.y._near_interval_ms = 60000
    r.y.note_foreground_change()
    assert r.y._near_interval_ms == T.APP_YIELD_ACTIVE_RECHECK_MS
    assert r.y._followups_left == T.APP_YIELD_FOREGROUND_FOLLOWUPS
    assert r.pending_probe() and r.y._followup_timer.isActive()


def test_detach_discards_pending_foreground_followups(rig):
    r = rig(OWNER_WIDGET_X)
    r.start(CENTERED)
    r.y.note_foreground_change()
    r.y.detach()
    assert r.y._followups_left == 0 and not r.y._followup_timer.isActive()
    r.y._on_followup()
    assert not r.pending_probe()


# --- a live scale change: Explorer's buttons in a stale scale's coordinates (rc.2 final VM run) ---

def _centred_group(scale, n_apps=11, screen=1920, y0=Y0, y1=Y1, factor=1.0):
    """Start, Search and ``n_apps`` apps centred on the bar at ``scale``; every coordinate times
    ``factor`` (factor 1.5 at scale 1.0: the stale-scale report seen right after 150 -> 100 %)."""
    slot = 44 * scale
    width = (n_apps + 2) * slot
    x = (screen - width) / 2
    names = [("StartButton", "ToggleButton"), ("SearchButton", "ToggleButton")] +         [("Appid: app%d" % i, APP) for i in range(n_apps)]
    els = []
    for aid, cls in names:
        els.append((cls, aid, tuple(int(round(v * factor)) for v in (x, y0, x + slot, y1))))
        x += slot
    return els


def test_a_stale_scale_group_after_150_to_100_never_yields(rig, layout):
    """The 10 s false step-aside: 150 -> 100 % (auto-hide bar), the widget re-placed at 100 %
    (1611..1698, as logged), and the first probes report the centred group at 1.5x its real place -
    group 1007..1873 in the log. That rect does not fit the bar's window (0,1032)-(1920,1080)."""
    layout.bar = (0, Y0, 1920, Y1)
    r = rig(1611, width=87, dpi=1.5, centered=True)
    r.start(_centred_group(1.5))
    assert not r.y.yielded

    r.dpi = 1.0                                    # the live change reaches the snapshot
    r.now += 1.0
    r.y.sync()                                     # #444: the old group is dropped, re-probe at once
    stale = _centred_group(1.0, factor=1.5)
    left, _t, right, _b = uia_widgets.app_group_from_elements(stale, False)
    assert abs(left - 1007) < 8 and abs(right - 1873) < 8          # ~ the logged span
    r.probe(stale, advance=0.6)
    assert not r.y.yielded and r.changes == 0, "a rect outside the bar is not a collision"

    r.now += 3.0
    r.y.sync()
    r.probe(_centred_group(1.0), advance=0.6)      # Explorer caught up: the real 671..1249
    assert not r.y.yielded and r.changes == 0


def test_an_auto_hide_bar_slid_off_screen_still_yields_for_real_buttons(rig, layout):
    """The fit check is against the bar's OWN rect, wherever it is: a hidden auto-hide bar (slid
    down to y 1078) with buttons that really reach the widget still yields."""
    layout.bar = (0, 1078, 1920, 1126)
    els = [(c, a, (r[0], 1078, r[2], 1126)) for c, a, r in left_aligned(30, widgets=False)]
    r = rig(1380)
    r.start(els)
    assert r.y.yielded


def test_group_fits_bar():
    bar = (0, 1032, 1920, 1080)
    assert taskbar_utils.group_fits_bar((671, 1032, 1249, 1080), bar)
    assert taskbar_utils.group_fits_bar((671, 1029, 1249, 1083), bar)               # rounding slack
    assert not taskbar_utils.group_fits_bar((1007, 1548, 1873, 1620), bar)          # every coord x1.5
    assert not taskbar_utils.group_fits_bar((1007, 1032, 1873, 1104), bar)          # sizes x1.5
    assert not taskbar_utils.group_fits_bar((1500, 1032, 2100, 1080), bar)          # past the bar's end
    assert taskbar_utils.group_fits_bar((671, 1032, 1249, 1080), None)              # unknown: no check
    assert taskbar_utils.group_fits_bar(None, bar)


def test_the_bar_rect_spans_a_slide_during_the_probe(layout):
    """Read before AND after the UIA call: a bar sliding meanwhile is covered by the union."""
    rects = iter([(0, 1032, 1920, 1080), (0, 1060, 1920, 1108)])
    layout.elements = CENTERED
    with patch.object(taskbar_utils, "_taskbar_window_rect", side_effect=lambda _h: next(rects)):
        taskbar_utils.request_taskbar_layout_probe(HWND)
        layout.land()
    assert taskbar_utils.taskbar_layout_bar(HWND) == (0, 1032, 1920, 1108)


# --- rc.3: the full-bar fallback - stay at the rc.2 tray spot instead of hiding -------------------------
# left_aligned(): Widgets button 1530..1690, apps from 101 in 44 px slots. Default spots for a 150 px
# widget: left of the button (1372..1522, the rc.3 step) and the rc.2 tray spot (1676..1826).
STEPPED = (1372.0, 1522.0)
TRAY_SPOT = (1676.0, 1826.0)


def _fallback_rig(rig):
    r = rig(STEPPED[0])
    r.stepped, r.tray_spot, r.tray_spot_clear = STEPPED, TRAY_SPOT, True
    return r


def test_a_full_bar_keeps_the_widget_at_the_tray_spot_instead_of_hiding_it(rig):
    """Owner decision (rc.3): app buttons reaching the stepped spot while the rc.2 spot is clear move
    the widget there (visible on the button's padding, as rc.2) - never a yield."""
    r = _fallback_rig(rig)
    r.start(left_aligned(28))                    # ends 1333: 39 px clear of the stepped spot
    assert not r.y.retreated and not r.y.yielded
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)   # "..." ends 1377: reaches the stepped spot
    assert r.y.retreated and not r.y.yielded and r.changes == 1   # re-placed, still shown
    r.widget_x = TRAY_SPOT[0]                    # PositionManager places it with widgets_step=False
    for _ in range(3):                           # same full bar: it stays put, no flapping
        r.y.note_foreground_change()
        r.probe(left_aligned(28, overflow=True), advance=1.0)
        assert r.y.retreated and not r.y.yielded
    assert r.changes == 1


def test_the_fallback_returns_after_two_clear_readings_and_never_flips_per_probe(rig):
    r = _fallback_rig(rig)
    r.start(left_aligned(30))                    # ends 1421: reaches the stepped spot at once
    assert r.y.retreated and not r.y.yielded
    r.widget_x = TRAY_SPOT[0]
    r.y.note_foreground_change()
    r.probe(left_aligned(20), advance=1.0)       # apps closed: one clear reading is not enough
    assert r.y.retreated and r.pending_probe()   # the confirmation is scheduled
    r.probe(left_aligned(30), advance=0.1)       # back again before the confirmation: count restarts
    assert r.y.retreated
    r.y.note_foreground_change()
    r.probe(left_aligned(20), advance=1.0)
    assert r.y.retreated
    r.probe(left_aligned(20), advance=0.5)       # second clear reading >= 300 ms later
    assert not r.y.retreated and not r.y.yielded
    assert r.changes == 2                        # retreat + return: one re-place each


def test_a_retreated_widget_is_rechecked_on_the_tick_to_notice_a_background_close(rig):
    """Retreated, the widget sits a whole Widgets button (~150 px) right of the group - more than
    SIDE_BAR_NEAR_SLOTS slots - so 'near' alone would stop the tick re-checks and only a foreground
    change could bring it back. It is watched like a yield."""
    r = rig(STEPPED[0], width=60)
    r.stepped, r.tray_spot = (1460.0, 1520.0), (1766.0, 1826.0)   # a narrow widget: 246 px apart
    r.tray_spot_clear = True
    r.start(left_aligned(31))                    # ends 1465: reaches the stepped spot only
    assert r.y.retreated
    r.widget_x = 1766.0
    r.now += T.SIDE_BAR_NEAR_RECHECK_MS / 1000.0 + 0.1
    r.y.sync()
    assert r.pending_probe()


def test_the_fallback_returns_only_with_a_margin_of_room(rig):
    """rc.3 review: a group end hovering at the threshold (1362 clear / 1368 reaching, stepped spot
    from 1372) swung the widget 304 px every couple of probes. Returning needs the usual gap PLUS
    WIDGETS_FALLBACK_RETURN_MARGIN_PX of room."""
    margin = constants.layout.WIDGETS_FALLBACK_RETURN_MARGIN_PX
    r = _fallback_rig(rig)
    r.start(left_aligned(28, stray=(1333, 1368)))   # ends 1368: reaches the stepped spot
    assert r.y.retreated
    r.widget_x = TRAY_SPOT[0]
    for _ in range(3):                               # 1362: clear by 10 - but not by gap + margin
        r.y.note_foreground_change()
        r.probe(left_aligned(28, stray=(1333, 1362)), advance=1.0)
        assert r.y.retreated and r.y._step_clear_since is None   # not even a first clear reading
        r.y.note_foreground_change()
        r.probe(left_aligned(28, stray=(1333, 1368)), advance=1.0)
        assert r.y.retreated
    end = int(STEPPED[0] - GAP - margin)             # exactly gap + margin clear
    r.y.note_foreground_change()
    r.probe(left_aligned(28, stray=(1333, end)), advance=1.0)
    r.probe(left_aligned(28, stray=(1333, end)), advance=0.5)
    assert not r.y.retreated


def test_a_flapping_tray_arms_the_follow_up_burst_at_most_once_per_active_window(rig):
    """rc.3 review: every layout-key change armed 1 probe + 3 follow-ups, even on a far centred bar - a
    tray icon flapping every 2 s meant ~89 probes a minute. The burst is armed at most once per
    APP_YIELD_ACTIVE_WINDOW_MS; the single immediate (rate-limited) probe stays."""
    r = rig(OWNER_WIDGET_X)
    r.layout_key = (1, 1770, True)
    r.start(CENTERED)
    bursts = probes = 0
    for i in range(30):                              # 60 s of a flapping tray
        r.layout_key = (1, 1770 if i % 2 else 1746, True)
        r.now += 2.0
        r.y.sync()
        if r.y._followup_timer.isActive():
            bursts += 1
            r.y._followup_timer.stop()
        if r.pending_probe():
            probes += 1
            r.probe(CENTERED)
    window_s = T.APP_YIELD_ACTIVE_WINDOW_MS / 1000.0
    assert bursts <= int(60 / window_s) + 1
    assert probes == 30                              # one immediate re-probe per change, as before


def test_a_display_scale_change_restarts_the_fallback_confirmations(rig):
    r = _fallback_rig(rig)
    r.start(left_aligned(30))
    assert r.y.retreated
    r.y.note_foreground_change()
    r.probe(left_aligned(20), advance=1.0)           # first clear reading: confirmation pending
    assert r.y._step_clear_since is not None
    r.dpi = 1.25
    r.now += 1.0
    r.y.sync()
    assert r.y._step_clear_since is None and r.y._spot_gone_since is None


def test_buttons_reaching_the_tray_spot_too_still_yield(rig):
    r = _fallback_rig(rig)
    r.start(left_aligned(36))                    # ends 1685: covers both spots
    assert r.y.yielded and not r.y.retreated


def test_no_second_spot_means_todays_yield(rig):
    """A centred bar, no Widgets button beside the tray or a user's drag: stepped/tray_spot are None
    and the yield is exactly rc.2's."""
    r = rig(STEPPED[0])
    r.start(left_aligned(30))
    assert r.y.yielded and not r.y.retreated


def test_the_fallback_ends_when_the_second_spot_goes_away(rig):
    r = _fallback_rig(rig)
    r.start(left_aligned(30))
    assert r.y.retreated
    r.stepped = r.tray_spot = None               # e.g. Widgets turned off: one default spot again
    r.widget_x = TRAY_SPOT[0]
    r.y.note_foreground_change()
    r.probe(left_aligned(30), advance=1.0)
    assert r.y.retreated and r.pending_probe()   # one reading is no proof: confirmation scheduled
    r.probe(left_aligned(30), advance=0.5)
    assert not r.y.retreated and r.changes == 2   # retreat + release


def test_one_reading_without_the_second_spot_keeps_the_fallback(rig):
    """Review of #463: a single context without the Widgets box (the snapshot taken while the layout
    cache answered for another bar) dropped the hold; the next refresh then placed the widget at the
    stepped spot - ON the app buttons - until the backed-off probe (up to 8 s) retreated again."""
    r = _fallback_rig(rig)
    r.start(left_aligned(30))
    assert r.y.retreated and r.changes == 1
    r.widget_x = TRAY_SPOT[0]
    r.stepped = r.tray_spot = None               # one snapshot without the Widgets box
    r.y.note_foreground_change()
    r.probe(left_aligned(30), advance=1.0)
    assert r.y.retreated and r.changes == 1      # still held: no re-place onto the buttons
    r.stepped, r.tray_spot = STEPPED, TRAY_SPOT  # the box is back
    r.probe(left_aligned(30), advance=0.5)
    assert r.y.retreated and r.changes == 1


def test_position_manager_places_at_the_tray_spot_while_retreated(q_app):
    """The yield's fallback drives the calculator: widgets_step=False while retreated, and the context
    carries both default spots when a Widgets button sits beside the tray."""
    pm, tb, widget = _pm(config={"tray_offset_x": 0})
    pm._app_overlap_info = tb
    screen = tb.get_screen.return_value
    screen.availableGeometry.return_value = QRect(0, 0, 1920, Y0)
    tb.get_tray_rect.return_value = (1834, Y0, 1920, Y1)
    tb.toolbars_rect = None
    tb.widgets_extent = (1530, Y0, 1690, Y1)
    tb.widgets_rect = None
    with patch("netspeedtray.core.system_events.read_taskbar_alignment", return_value=0),             patch.object(taskbar_utils, "widgets_button_enabled", return_value=True):
        ctx = pm._app_overlap_context()
        assert ctx.stepped == (1372.0, 1522.0) and ctx.tray_spot == (1676.0, 1826.0)
        assert pm.get_calculated_position().x == 1372
        pm._app_yield._hwnd, pm._app_yield._retreated = HWND, True
        assert pm.get_calculated_position().x == 1676
        widget.isVisible.return_value = False      # hidden: judged where it WOULD go (the tray spot)
        assert pm._app_overlap_context().widget[0] == 1676.0
    pm._app_yield._hwnd = 0
    pm._state.config["tray_offset_x"] = 10        # a pre-1.3.0 default is no drop key (rc.3 review)
    assert pm._app_overlap_context().drop_key is None


# --- rc.3 verify: the fallback never draws over the weather text ----------------------------------------
# VM (Win11 26300, 100 %, left-aligned): WidgetsButton 1606..1758, its NamedContainer 1614..1750, the icon
# 1617..1641, "Sunny" ending 1682; with "Mostly cloudy" the rc.2 spot (1613..1698 on that bar) put the
# arrow and "0.0" over the text. The fallback is used only when the tray spot clears the TEXT.
WIDGETS_VM = [
    _b("ToggleButton", "WidgetsButton", 1606, 1758),
    ("NamedContainerAutomationPeer", "", (1614, 1036, 1750, 1076)),
    ("Microsoft.UI.Xaml.Controls.AnimatedVisualPlayer", "BadgeAnchorLargeTicker", (1617, 1043, 1641, 1067)),
    ("TextBlock", "", (1649, 1039, 1672, 1055)),
    ("TextBlock", "", (1649, 1055, 1682, 1071)),
]


def test_widgets_content_is_the_icon_and_text_not_the_container():
    assert uia_widgets.widgets_content_from_elements(WIDGETS_VM) == (1617, 1039, 1682, 1071)
    assert uia_widgets.widgets_content_from_elements(WIDGETS_VM[:2]) is None    # nothing visible
    assert uia_widgets.widgets_content_from_elements(CENTERED[6:]) is None      # no Widgets button
    stray = WIDGETS_VM + [("TextBlock", "", (1800, 1039, 1850, 1071))]         # a tray label: outside
    assert uia_widgets.widgets_content_from_elements(stray) == (1617, 1039, 1682, 1071)


def test_the_layout_probe_keeps_the_widgets_content(layout):
    taskbar_utils.request_taskbar_layout_probe(HWND)
    layout.land(left_aligned(3, widgets=False) + WIDGETS_VM)
    assert taskbar_utils.taskbar_layout_widgets_content(HWND) == (1617, 1039, 1682, 1071)


def test_no_clear_tray_spot_means_the_yield_steps_aside_and_returns_on_the_usual_gap(rig):
    """The tray spot would cover the weather text (or the text's extent is unknown): no fallback - the
    #24 yield hides the widget for the STEPPED spot (Windows shrinks a left-aligned bar's buttons before
    they ever reach the tray spot), and shows it again on the SAME gap it hid at (rc.5 #373: with the
    fallback's 22 px return margin, a group ending 8..30 px short kept it hidden though it fit)."""
    r = rig(STEPPED[0])
    r.stepped, r.tray_spot, r.tray_spot_clear = STEPPED, TRAY_SPOT, False
    r.start(left_aligned(28, overflow=True))         # "..." ends 1377: reaches the stepped spot only
    assert r.y.yielded and not r.y.retreated and r.changes == 1
    end = int(STEPPED[0] - GAP - 2)                  # one button gone: clear by GAP + 2, under the old margin
    r.y.note_foreground_change()
    r.probe(left_aligned(28, stray=(1333, end)), advance=1.0)
    assert r.y.yielded                                # first clear reading: confirmation pending
    r.probe(left_aligned(28, stray=(1333, end)), advance=0.5)
    assert not r.y.yielded
    r.y.note_foreground_change()                      # the same bar seen from a shown widget: stays up
    r.probe(left_aligned(28, stray=(1333, end)), advance=1.0)
    assert not r.y.yielded
    r.y.note_foreground_change()
    r.probe(left_aligned(28, stray=(1333, int(STEPPED[0] - GAP + 2))), advance=1.0)
    assert r.y.yielded                                # inside the gap: hides again at once


def test_weather_text_growing_under_a_held_widget_steps_it_aside_at_once(rig):
    r = _fallback_rig(rig)
    r.start(left_aligned(30))                         # reaches the stepped spot: held by the tray
    assert r.y.retreated and not r.y.yielded
    r.widget_x = TRAY_SPOT[0]
    r.tray_spot_clear = False                         # "Sunny" -> "Mostly cloudy"
    r.y.note_foreground_change()
    r.probe(left_aligned(30), advance=1.0)
    assert not r.y.retreated and r.y.yielded          # same reading: hidden, never on the buttons


def _pm_left_bar(content):
    pm, tb, widget = _pm(config={"tray_offset_x": 0})
    widget.width.return_value = 85
    pm._app_overlap_info = tb
    tb.get_screen.return_value.availableGeometry.return_value = QRect(0, 0, 1920, Y0)
    tb.get_tray_rect.return_value = (1770, Y0, 1920, Y1)
    tb.toolbars_rect = None
    tb.widgets_extent = (1606, Y0, 1758, Y1)
    tb.widgets_rect = None
    with patch("netspeedtray.core.system_events.read_taskbar_alignment", return_value=0), \
            patch.object(taskbar_utils, "widgets_button_enabled", return_value=True), \
            patch.object(taskbar_utils, "taskbar_layout_widgets_content", return_value=content):
        return pm._app_overlap_context()


@pytest.mark.parametrize("content,clear", [
    ((1617, 1039, 1682, 1071), False),   # "Sunny" ends 1682: the rc.2 spot (1677) would cover it
    ((1617, 1039, 1745, 1071), False),   # "Mostly cloudy"
    ((1617, 1039, 1669, 1071), True),    # text ending 1669: 1677 clears it by exactly the gap
    (None, False),                       # unknown: hide rather than collide
])
def test_position_manager_allows_the_fallback_only_clear_of_the_text(q_app, content, clear):
    ctx = _pm_left_bar(content)
    assert ctx.stepped == (1513.0, 1598.0) and ctx.tray_spot == (1677.0, 1762.0)
    assert ctx.tray_spot_clear is clear


# --- 2.2.1 item 6: hiding OFF still keeps the widget off the app buttons when another spot is clear -----
# The user turned "Hide while app buttons cover the widget" off: the widget must stay visible. Before
# item 6 the setting also switched off the rc.3 full-bar fallback, so a crowded left-aligned bar left the
# widget ON the app buttons at the spot left of the Widgets button while the tray spot was clear. Now the
# fallback runs (OverlapContext.may_hide=False); the widget only overlaps when no spot is clear.

class _OffRig(Rig):
    """A Rig whose context says the setting is off (``may_hide``)."""

    def __init__(self, *a, **kw):
        self.may_hide = False
        self.text_known = True
        super().__init__(*a, **kw)

    def _ctx(self):
        ctx = super()._ctx()
        if isinstance(ctx, OverlapContext):
            return OverlapContext(**{**ctx.__dict__, "may_hide": self.may_hide,
                                     "tray_spot_text_known": self.text_known})
        return ctx


@pytest.fixture
def off_rig(layout):
    made = []

    def make(widget_x=STEPPED[0], *, clear=True, **kw):
        r = _OffRig(layout, widget_x, **kw)
        r.stepped, r.tray_spot, r.tray_spot_clear = STEPPED, TRAY_SPOT, clear
        made.append(r)
        return r
    yield make
    for r in made:
        r.close()


def test_hiding_off_a_full_bar_moves_the_widget_to_the_clear_tray_spot(off_rig):
    r = off_rig()
    r.start(left_aligned(28))                        # ends 1333: clear of the stepped spot
    assert not r.y.retreated and not r.y.yielded
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)   # "..." ends 1377: reaches the stepped spot
    assert r.y.retreated and not r.y.yielded and r.changes == 1
    r.widget_x = TRAY_SPOT[0]
    for _ in range(3):                               # the same full bar: it stays put, never hides
        r.y.note_foreground_change()
        r.probe(left_aligned(28, overflow=True), advance=1.0)
        assert r.y.retreated and not r.y.yielded
    assert r.changes == 1 and r.firsts == 0


def test_hiding_off_the_fallback_returns_after_two_clear_readings(off_rig):
    r = off_rig()
    r.start(left_aligned(30))
    assert r.y.retreated
    r.widget_x = TRAY_SPOT[0]
    r.y.note_foreground_change()
    r.probe(left_aligned(20), advance=1.0)
    assert r.y.retreated                             # one clear reading is no proof
    r.probe(left_aligned(20), advance=0.5)
    assert not r.y.retreated and not r.y.yielded and r.changes == 2


@pytest.mark.parametrize("apps,clear", [
    (dict(n_apps=36), True),                         # ends 1685: covers both spots
    (dict(n_apps=28, overflow=True), False),         # the tray spot would cover the weather text
])
def test_hiding_off_with_no_clear_spot_the_widget_stays_visible_where_it_is(off_rig, apps, clear):
    """Neither spot is clear: the user chose visible over hidden, so it stays at the default spot
    (over the buttons) - never hidden, never moved onto the weather text."""
    r = off_rig(clear=clear)
    r.start(left_aligned(**apps))
    assert not r.y.yielded and not r.y.retreated
    for _ in range(3):
        r.y.note_foreground_change()
        r.probe(left_aligned(**apps), advance=1.0)
        assert not r.y.yielded and not r.y.retreated
    assert r.changes == 0 and r.firsts == 0


def test_weather_text_growing_under_a_held_widget_with_hiding_off_puts_it_back_not_away(off_rig):
    r = off_rig()
    r.start(left_aligned(30))
    assert r.y.retreated
    r.widget_x = TRAY_SPOT[0]
    r.tray_spot_clear = False                        # "Sunny" -> "Mostly cloudy"
    r.y.note_foreground_change()
    r.probe(left_aligned(30), advance=1.0)
    assert not r.y.retreated and not r.y.yielded and r.changes == 2


def test_turning_hiding_off_ends_a_yield_at_once_and_on_again_judges_afresh(off_rig):
    r = off_rig(clear=False)
    r.may_hide = True
    r.start(left_aligned(28, overflow=True))         # tray spot not clear: the yield hides it
    assert r.y.yielded
    r.may_hide = False                               # Settings: hiding off
    r.y.sync()
    assert not r.y.yielded and r.y.attached_hwnd == HWND   # shown before the visibility gate runs
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert not r.y.yielded and not r.y.retreated
    r.may_hide = True                                # and on again: the next reading decides
    r.y.sync()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert r.y.yielded


def _pm_full_left_bar(hide):
    """The left-aligned bar of test_position_manager_places_at_the_tray_spot_while_retreated, its
    weather text ending at 1600 (the tray spot 1676 clears it)."""
    pm, tb, widget = _pm(config={"tray_offset_x": 0, "hide_when_apps_cover": hide})
    pm._app_overlap_info = tb
    tb.get_screen.return_value.availableGeometry.return_value = QRect(0, 0, 1920, Y0)
    tb.get_tray_rect.return_value = (1834, Y0, 1920, Y1)
    tb.toolbars_rect = None
    tb.widgets_extent = (1530, Y0, 1690, Y1)
    tb.widgets_rect = None
    return pm, tb, widget


def _left_bar_patches(content=(1538, 1039, 1600, 1071), widgets=True):
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch("netspeedtray.core.system_events.read_taskbar_alignment", return_value=0))
    stack.enter_context(patch.object(taskbar_utils, "widgets_button_enabled", return_value=widgets))
    stack.enter_context(patch.object(taskbar_utils, "taskbar_layout_widgets_content", return_value=content))
    stack.enter_context(patch.object(taskbar_utils, "current_dpi_for_hwnd", return_value=1.0))
    return stack


def test_position_manager_with_hiding_off_moves_off_the_app_buttons_on_a_full_left_bar(layout, q_app):
    """The item-6 defect end to end: hiding off, a left-aligned bar full up to the Widgets button. Before
    the fix the yield was detached and the widget sat at 1372, ON the "..." button (ending 1377), while
    the tray spot (1676) was clear."""
    pm, tb, _w = _pm_full_left_bar(hide=False)
    with _left_bar_patches():
        assert pm.get_calculated_position().x == 1372
        pm.sync_app_overlap(tb)
        assert pm._app_yield.attached_hwnd == HWND
        pm._app_yield._probe_timer.stop()
        pm._app_yield._fire_probe()
        layout.land(left_aligned(28, overflow=True))
        pm._app_yield._poll_probe()
        assert pm.is_widgets_fallback_active() is True and pm.is_yielding_to_apps() is False
        assert pm.get_calculated_position().x == 1676
    pm.stop_app_overlap()


def test_position_manager_with_hiding_off_and_one_spot_stays_inert(q_app):
    """No Widgets button beside the tray (one default spot): nothing to fall back to, so the yield stays
    detached and never probes - the pre-item-6 cost and behaviour."""
    pm, tb, _w = _pm_full_left_bar(hide=False)
    tb.widgets_extent = None
    with _left_bar_patches(widgets=False):
        assert "setting" in pm._app_overlap_context()
        pm.sync_app_overlap(tb)
    assert pm._app_yield.attached_hwnd == 0 and not pm._app_yield._probe_timer.isActive()


def test_position_manager_hiding_off_context_and_setting_on_unchanged(q_app):
    pm, _tb, _w = _pm_full_left_bar(hide=False)
    with _left_bar_patches():
        ctx = pm._app_overlap_context()
    assert isinstance(ctx, OverlapContext) and ctx.may_hide is False and ctx.tray_spot_clear
    pm, _tb, _w = _pm_full_left_bar(hide=True)
    with _left_bar_patches():
        ctx = pm._app_overlap_context()
    assert ctx.may_hide is True and ctx.stepped == STEPPED and ctx.tray_spot == TRAY_SPOT


def test_a_probe_landing_before_the_tick_after_turning_hiding_on_does_not_blink(off_rig):
    """Hiding turned on, and a probe lands before the 1 s tick: it hides the widget under the new setting,
    and the tick must not then reset that yield (it showed the widget for one probe interval: a blink)."""
    r = off_rig(clear=False)
    r.start(left_aligned(28, overflow=True))         # hiding off: stays visible at the default spot
    assert not r.y.yielded
    r.may_hide = True
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert r.y.yielded and r.changes == 1
    r.y.sync()                                       # the tick
    assert r.y.yielded and r.changes == 1


def test_a_probe_landing_before_the_tick_after_turning_hiding_off_shows_the_widget(off_rig):
    r = off_rig(clear=False)
    r.may_hide = True
    r.start(left_aligned(28, overflow=True))
    assert r.y.yielded and r.changes == 1
    r.may_hide = False
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert not r.y.yielded and r.changes == 2        # the gate re-ran: shown without waiting for the tick
    r.y.sync()
    assert not r.y.yielded and r.changes == 2


# --- #522 review: hiding off on a primary bar whose Widgets box nothing has probed ---------------------
# With hiding off and the yield detached, nothing probed the primary bar's layout (the tray-less refresh
# skips it; the #200 probe stops for good once its nudge was shown), so the widget never learned the
# Widgets button: it sat ON it, and the full-bar fallback never ran.

def _pm_unprobed_left_bar(align=0, widgets=True, primary=True):
    pm, tb, widget = _pm_full_left_bar(hide=False)
    tb.widgets_extent = None                         # no layout probe has landed for this bar
    tb.widgets_rect = None                           # the #200 probe is off (nudge already shown)
    tb.is_primary = primary
    patches = _left_bar_patches(widgets=widgets)
    patches.enter_context(patch("netspeedtray.core.system_events.read_taskbar_alignment", return_value=align))
    return pm, tb, widget, patches


def test_hiding_off_nudge_shown_primary_left_bar_learns_the_widgets_button_and_falls_back(layout, q_app):
    pm, tb, _w, patches = _pm_unprobed_left_bar()
    with patches:
        assert pm.get_calculated_position().x == 1676        # ON the Widgets button (1530..1690)
        pm.sync_app_overlap(tb)
        assert pm._app_yield.attached_hwnd == HWND           # watched: its probe learns the layout
        pm._app_yield._probe_timer.stop()
        pm._app_yield._fire_probe()
        layout.land(left_aligned(20))
        pm._app_yield._poll_probe()
        assert pm.is_yielding_to_apps() is False and not pm.is_widgets_fallback_active()
        box = taskbar_utils.taskbar_layout_snapshot(HWND)[1]
        assert box is not None and box[0] == 1530 and box[2] == 1690
        tb.widgets_extent = box                              # the next tick's TaskbarInfo
        pm.sync_app_overlap(tb)
        x = pm.get_calculated_position().x
        assert x == 1372 and x + WIDGET_W <= 1530            # left of the Widgets button
        pm._app_yield.note_foreground_change()               # ...and the full-bar fallback works
        pm._app_yield._probe_timer.stop()
        pm._app_yield._fire_probe()
        layout.land(left_aligned(28, overflow=True))
        pm._app_yield._poll_probe()
        assert pm.is_widgets_fallback_active() is True and pm.is_yielding_to_apps() is False
        assert pm.get_calculated_position().x == 1676
    pm.stop_app_overlap()


@pytest.mark.parametrize("kw", [dict(align=1), dict(widgets=False), dict(primary=False)])
def test_hiding_off_unprobed_bar_without_a_widgets_button_beside_the_tray_stays_detached(layout, q_app, kw):
    """Centred (the button is at the far left), Widgets off, or a non-primary bar (the tray-less refresh
    probes those): nothing to learn - detached, no probe."""
    pm, tb, _w, patches = _pm_unprobed_left_bar(**kw)
    with patches:
        assert "setting" in pm._app_overlap_context()
        pm.sync_app_overlap(tb)
    assert pm._app_yield.attached_hwnd == 0 and not pm._app_yield._probe_timer.isActive()
    assert layout.requests == []


def test_hiding_off_the_tray_spot_hold_survives_one_unknown_text_reading(off_rig):
    r = off_rig()
    r.start(left_aligned(28, overflow=True))
    assert r.y.retreated
    r.widget_x = TRAY_SPOT[0]
    r.tray_spot_clear, r.text_known = False, False   # the weather text's extent: unknown for a moment
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert r.y.retreated and r.changes == 1          # held, not dropped onto the app buttons
    r.tray_spot_clear, r.text_known = True, True
    r.probe(left_aligned(28, overflow=True), advance=0.5)
    assert r.y.retreated and r.changes == 1
    r.tray_spot_clear, r.text_known = False, False   # unknown twice, confirm_ms apart: let go
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert r.y.retreated
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert not r.y.retreated and not r.y.yielded and r.changes == 2


def test_hiding_on_an_unknown_text_reading_still_steps_aside_at_once(off_rig):
    r = off_rig()
    r.may_hide = True
    r.start(left_aligned(28, overflow=True))
    assert r.y.retreated
    r.widget_x = TRAY_SPOT[0]
    r.tray_spot_clear, r.text_known = False, False
    r.y.note_foreground_change()
    r.probe(left_aligned(28, overflow=True), advance=1.0)
    assert not r.y.retreated and r.y.yielded         # unchanged: hiding beats colliding


def test_a_launch_that_opens_the_panel_skips_the_stand_down_flyout(layout, q_app):
    """Combined review C4: Start -> NetSpeedTray while the widget is yielded stands the yield down and
    opens the "running" panel - exactly one surface, no stand-down flyout beside it (the once-ever
    notice stays owed). A launch that opens no panel still gets the flyout."""
    from netspeedtray.views.widget import main as main_mod
    for wparam, panel, flyout in ((constants.app.ACTIVATE_WPARAM_USER, True, False),
                                  (constants.app.ACTIVATE_WPARAM_BACKGROUND, False, True)):
        pm, _tb = _yielded_pm(layout)
        w, order = _second_launch_widget(pm)
        with patch.object(main_mod.QTimer, "singleShot", side_effect=lambda ms, fn: fn()):
            w.handle_activate_request(wparam)
        assert pm._app_yield.suspended and pm.is_yielding_to_apps() is False
        assert w.show_running_panel.called is panel
        assert bool([o for o in order if o[0] == "flyout"]) is flyout
        assert bool(w.config.get("second_launch_notice_shown", False)) is flyout


# --- the pinned spot's return margin (VM pass 2.3.1, bug B) ----------------------------------------


def _crowded_from(start_left, n_apps=12):
    """A crowded centred bar whose Start edge is at ``start_left``; Widgets at the left end."""
    els = [_b("ToggleButton", "WidgetsButton", 6, 158), _b("ToggleButton", "StartButton", start_left, start_left + 45)]
    x = start_left + 45
    for i in range(n_apps):
        els.append(_b(APP, "Appid: app%d" % i, x, x + 44))
        x += 44
    return els


PIN_X, PIN_W = 166, 125                          # the pinned widget: 166..291, right of Widgets (+8)


def _flap(r, start_lefts):
    """Feed one foreground-change probe per Start edge, 2 s apart, plus the confirming re-check when
    one is scheduled; returns the yielded state after each."""
    seen = []
    for left in start_lefts:
        r.now += 2.0
        r.y.note_foreground_change()
        if r.pending_probe():
            r.probe(_crowded_from(left))
        if r.y.yielded and r.pending_probe():   # a clear reading asks for its confirmation
            r.probe(_crowded_from(left), advance=0.5)
        seen.append(r.y.yielded)
    return seen


JITTER = constants.layout.PINNED_YIELD_RETURN_JITTER_PX
CONFIRM_S = T.PINNED_YIELD_RETURN_CONFIRM_MS / 1000.0
HALF_SLOT = constants.layout.APP_BUTTON_SLOT_PX // 2     # one app on a centred bar moves Start this far
PINNED = dict(return_jitter=float(JITTER), return_confirm_ms=T.PINNED_YIELD_RETURN_CONFIRM_MS)


def _readings(r, start_lefts, dt=0.5):
    """One probe per Start edge, ``dt`` s apart (no automatic confirmation); the yielded state after
    each - a re-check cadence the yield itself drives while hidden."""
    seen = []
    for left in start_lefts:
        r.now += dt
        r.y._schedule(0)
        r.probe(_crowded_from(left))
        seen.append(r.y.yielded)
    return seen


def _settle(r, left, within_s=CONFIRM_S + 1.0):
    """A layout that stays put at ``left``: the probes the yield schedules, up to ``within_s``."""
    r.now += 2.0
    r.y.note_foreground_change()
    waited = 0.0
    while r.pending_probe():
        step = max(r.y._probe_timer.remainingTime(), 0) / 1000.0
        if waited + step > within_s:
            break
        waited += step
        r.probe(_crowded_from(left), advance=step)
        if not r.y.yielded:
            break
    return r.y.yielded


@pytest.mark.parametrize("gap", range(GAP, 31))
def test_one_app_opening_and_closing_always_brings_a_pinned_widget_back(rig, gap):
    """VM pass #3 review of f25ca45e: a flat 22 px return margin on a centred bar, where one app moves
    the Start edge half a slot (22 px), kept a pinned widget 8-29 px clear hidden after one app came
    and went - the rc.5 #373 dead zone. For every gap from the usual minimum up: shown -> one app
    opens (hidden - from 30 px on, the app leaves the gap and it stays up) -> it closes -> shown
    again within the debounce."""
    r = rig(PIN_X, width=PIN_W, centered=True, **PINNED)
    right = PIN_X + PIN_W
    r.start(_crowded_from(right + gap))
    assert not r.y.yielded                         # shown, ``gap`` px clear
    opened = _settle(r, right + gap - HALF_SLOT)
    assert opened is (gap - HALF_SLOT < GAP)       # an app opened: hidden when it reaches
    assert _settle(r, right + gap) is False        # it closed: back


def test_a_borderline_start_edge_does_not_blink_a_pinned_widget(rig):
    """VM pass 2.3.1 bug B, kept: a Start edge hovering a few px either side of the gap (3 px inside
    it, then exactly at it, a transient a little further) - hidden once, it stays hidden."""
    r = rig(PIN_X, width=PIN_W, centered=True, **PINNED)
    right = PIN_X + PIN_W
    r.start(_crowded_from(right + GAP - 3))
    assert r.y.yielded and r.changes == 1
    jitter = [right + GAP, right + GAP - 3, right + GAP + 2, right + GAP - 1, right + GAP + JITTER - 1,
              right + GAP, right + GAP - 3]
    assert _readings(r, jitter) == [True] * len(jitter)
    assert r.changes == 1                          # never shown in between
    assert _settle(r, right + GAP + JITTER) is False        # real room: shows


def test_a_one_reading_transient_does_not_show_a_pinned_widget(rig):
    """The time debounce: a reading with room, then the buttons back within the debounce (a console
    window's button flashing in and out - VM pass #3) - no show; room that holds shows it."""
    r = rig(PIN_X, width=PIN_W, centered=True, **PINNED)
    right = PIN_X + PIN_W
    r.start(_crowded_from(right - 20))
    assert r.y.yielded
    assert _readings(r, [right + 60, right - 20, right + 60, right - 20]) == [True] * 4
    assert r.changes == 1
    assert _readings(r, [right + 60, right + 60]) == [True, True]   # 0.5 s apart: not yet
    assert _readings(r, [right + 60]) == [False]                    # >= the debounce: back
    assert r.changes == 2


def test_the_jitter_margin_never_delays_a_hide(rig):
    """The margin only raises the bar for showing again: a shown pinned widget still hides on the
    first reading within the usual gap, and stays up for one clear by just the gap."""
    r = rig(PIN_X, width=PIN_W, centered=True, **PINNED)
    right = PIN_X + PIN_W
    r.start(_crowded_from(right + GAP))          # exactly the gap clear: fits
    assert not r.y.yielded
    assert _readings(r, [right + GAP - 1]) == [True]


def test_the_tray_side_keeps_one_gap_and_the_short_confirmation(rig):
    """rc.5 #373: no hysteresis on the tray side - the same borderline readings flip it."""
    r = rig(PIN_X, width=PIN_W, centered=True)
    r.start(_crowded_from(PIN_X + PIN_W + 2))
    right = PIN_X + PIN_W
    assert _flap(r, [right + GAP + 2, right + 2, right + GAP + 10]) == [False, True, False]



# --- decide first, then show; place, then show (VM pass 2.3.1, bug A) ---------------------------------


def test_a_pinned_bar_holds_a_hidden_widget_until_its_first_reading(rig):
    """Every launch showed the pinned widget over the Widgets button and Start for ~0.5 s before the
    yield's first reading hid it. Attached with decide_before_show, the yield holds the first show
    until that reading is judged - then tells the caller at once (one on_change, not the next tick)."""
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    r.y.sync()
    assert r.y.holds_first_show
    r.probe(_crowded_from(PIN_X + PIN_W + 60))   # room: no yield
    assert not r.y.yielded and not r.y.holds_first_show
    assert r.changes == 1                         # the gate is re-run now, to show it


def test_a_first_reading_that_reaches_yields_with_one_notification(rig):
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    r.y.sync()
    r.probe(_crowded_from(PIN_X + PIN_W + 2))
    assert r.y.yielded and not r.y.holds_first_show
    assert r.changes == 1                         # the yield's own flip, not a second one


def test_the_first_show_hold_is_bounded(rig):
    """A probe that never lands must not keep the app's only surface hidden."""
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    r.y.sync()
    assert r.y.holds_first_show
    r.y._probe_timer.stop()                       # no probe on its way
    r.now += constants.timeouts.APP_YIELD_FIRST_JUDGEMENT_MAX_MS / 1000.0
    assert not r.y.holds_first_show


def test_a_probe_in_flight_at_the_bound_keeps_the_hold_until_the_hard_bound(rig):
    """VM pass 3 (samp-A3): on a slow start the first reading of a secondary bar took > 3 s and the
    mirror flashed up over Start until it came. A probe still on its way keeps the wait - bounded."""
    t = constants.timeouts
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    r.y.sync()
    attached = r.now
    r.y._probe_timer.stop()
    r.y._fire_probe()                             # in flight, nothing landed yet
    r.now = attached + t.APP_YIELD_FIRST_JUDGEMENT_MAX_MS / 1000.0 + 0.5
    assert r.y.holds_first_show
    r.now = attached + t.APP_YIELD_FIRST_JUDGEMENT_PROBE_MAX_MS / 1000.0
    assert not r.y.holds_first_show


def test_an_unknown_first_reading_keeps_the_hold_and_asks_again(rig):
    """VM pass 3 bug A: a reading that knows nothing (no group, a probe that did not land) ended the
    hold, and the gate showed the pinned widget over Start until the next probe hid it."""
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    r.y.sync()
    r.probe(fail=True)                            # UIA answered nothing
    assert r.y.holds_first_show and not r.y.yielded
    assert r.changes == 0                         # the gate was not told to show it
    assert r.pending_probe()                      # asked again
    r.probe(_crowded_from(PIN_X + PIN_W + 2), advance=0.5)
    assert r.y.yielded and not r.y.holds_first_show and r.changes == 1


OTHER_BAR = 9292      # another taskbar (a mirror's), asking for the probe slot


def test_launch_a_pinned_widget_never_shows_when_another_bar_takes_the_slot_mid_probe(rig, layout, refresh):
    """VM pass 3 bug A, the launch path: the first refresh attaches the yield and holds the hidden
    pinned widget; its first probe is mid-UIA when a mirror's first placement asks the slot for its
    own bar. The main bar then read "not pending, nothing landed" - the hold ended on that unknown
    reading and the gate showed the widget over Start (~0.5 s, every launch) until the next probe
    hid it. Now that probe still counts as pending, its result lands as this bar's, and the widget
    goes from hidden to yielded without ever showing."""
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    crowded = _crowded_from(PIN_X + PIN_W + 2)    # Start right beside the pinned spot
    gates = []

    def query(hwnd):
        if hwnd == HWND and not gates:
            taskbar_utils.request_taskbar_layout_probe(OTHER_BAR)   # the mirror, meanwhile
            r.y._poll_probe()                                         # the GUI thread polls...
            gates.append(refresh(visible=False, live=r.y))            # ...and its gate runs
        return uia_widgets._layout_from_elements_ext(crowded, False)

    first = refresh(visible=False, live=r.y)      # _delayed_initial_show's refresh: attach + hold
    first.setVisible.assert_not_called()
    with patch.object(taskbar_utils, "_query_taskbar_layout_blocking", side_effect=query):
        r.probe(crowded)
    assert gates and gates[0].setVisible.call_count == 0     # never shown mid-probe
    assert r.changes == 1 and r.y.yielded                    # the landed reading: hide (yield)
    refresh(visible=False, live=r.y).setVisible.assert_not_called()


def test_a_started_slot_probe_superseded_by_another_bar_still_reads_pending_and_lands(layout):
    """The slot bookkeeping under the launch race: a probe already mid-UIA when another bar takes
    the slot stores its result as its own bar's - so that bar's caller must keep reading "pending"
    until it does (it used to read "not pending" at once, with nothing landed)."""
    before = taskbar_utils.taskbar_layout_landed_count(HWND)
    seen = []

    def query(hwnd):
        if hwnd == HWND and not seen:
            taskbar_utils.request_taskbar_layout_probe(OTHER_BAR)
            seen.append(taskbar_utils.taskbar_layout_snapshot(HWND)[2])
        return uia_widgets._layout_from_elements_ext(CENTERED, False)

    taskbar_utils.request_taskbar_layout_probe(HWND, keep_last=True)
    with patch.object(taskbar_utils, "_query_taskbar_layout_blocking", side_effect=query):
        layout.land(CENTERED)
    assert seen == [True]                                         # still pending mid-probe
    assert not taskbar_utils.taskbar_layout_snapshot(HWND)[2]     # landed: no longer pending
    assert taskbar_utils.taskbar_layout_landed_count(HWND) > before
    assert taskbar_utils.taskbar_layout_group(HWND) == (674, 1032, 1247, 1080)


def test_a_copy_asking_while_its_bars_slot_probe_is_mid_uia_gets_a_reading_behind_it(rig, bg):
    """A mirror's first placement probes its bar through the slot; its yield fires while that probe
    is mid-UIA. That landing began before the yield asked, so it never counted, and nothing else was
    queued: the copy read "in flight" until the 5 s timeout (past its first-show hold), then unknown.
    A fresh probe is queued behind the running one, and lands as the copy's reading."""
    r = rig(PIN_X, width=PIN_W, centered=True, background_probes=True, decide_before_show=True)
    crowded = _crowded_from(PIN_X + PIN_W + 2)
    fired = []

    def query(hwnd):
        if hwnd == HWND and not fired:
            r.y.sync()                            # the copy's first refresh attaches...
            r.y._probe_timer.stop()
            r.y._fire_probe()                     # ...and its yield asks, mid-UIA
            fired.append(True)
        return uia_widgets._layout_from_elements_ext(crowded, False)

    taskbar_utils.request_taskbar_layout_probe(HWND)   # the mirror's first-sight slot probe
    with patch.object(taskbar_utils, "_query_taskbar_layout_blocking", side_effect=query):
        bg.land(crowded)
    r.y._poll_probe()
    assert fired and not r.y._inflight
    assert r.y.yielded and r.changes == 1


def test_the_tray_side_never_holds_the_first_show(rig):
    r = rig(OWNER_WIDGET_X)
    r.y.sync()
    assert not r.y.holds_first_show


def test_the_gate_keeps_a_hidden_widget_hidden_while_the_first_reading_is_pending(refresh):
    w = refresh(yielded=False, visible=False, holds_first_show=True)
    w.setVisible.assert_not_called()


def test_the_hold_never_hides_a_widget_that_is_showing(refresh):
    w = refresh(yielded=False, visible=True, holds_first_show=True)
    w.setVisible.assert_not_called()
    w.position_manager.update_position.assert_called_once()


def test_a_hidden_widget_is_placed_before_it_is_shown(refresh):
    """A yield-hidden window is never re-placed: during #695's start-up grace the pin converted with
    the bar's 1.5 (x=62, ON the compact Widgets button) and the window stayed there all session. The
    gate re-places it BEFORE the show (Qt applies the geometry as it shows it), so it never appears
    at the stale spot."""
    w = refresh(yielded=False, visible=False)
    names = [c[0] for c in w.mock_calls]
    shown_at = w.mock_calls.index(call.setVisible(True))
    assert "position_manager.update_position" in names[:shown_at]


# --- judge the spot it will show at (VM pass 2.3.1 #3, bug C) ------------------------------------------


def test_a_return_is_re_judged_at_the_spot_the_widget_was_placed_for_its_show(rig):
    """The return was judged at the spot the context computed (room); placed, the widget sits
    elsewhere - on Start. Judged there before the show, it is yielded again, and nothing shows."""
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    r.start(_crowded_from(PIN_X + PIN_W + 60))   # room at the judged spot
    assert not r.y.yielded
    placed = (PIN_X + 156, PIN_X + 156 + PIN_W)   # where the placement actually put it
    assert r.y.vetoes_show(placed) is True
    assert r.y.yielded and r.pending_probe()      # aside, and measuring again
    assert r.y.vetoes_show(placed) is False       # already aside: nothing more to decide


def test_the_spot_check_lets_a_clear_spot_show_and_never_touches_the_tray_side(rig):
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    r.start(_crowded_from(PIN_X + PIN_W + 60))
    assert r.y.vetoes_show((PIN_X, PIN_X + PIN_W)) is False and not r.y.yielded
    tray = rig(OWNER_WIDGET_X)
    tray.start(CENTERED)
    assert tray.y.vetoes_show((1100.0, 1250.0)) is False       # over the apps, but not the pin's call
    unknown = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=True)
    unknown.y.sync()
    assert unknown.y.vetoes_show((PIN_X, PIN_X + PIN_W)) is False   # no reading yet: nothing known


def test_a_pin_attached_with_hiding_off_judges_its_shows_once_hiding_turns_on(rig):
    """decide_before_show follows may_hide for the pin, and the yield stays attached across the
    flip: turning hiding on must bring the first-show judgement and the placed-spot check with it."""
    r = rig(PIN_X, width=PIN_W, centered=True, decide_before_show=False, hiding=False)
    r.start(_crowded_from(PIN_X + PIN_W - 22))
    assert not r.y.holds_first_show
    assert r.y.vetoes_show((PIN_X, PIN_X + PIN_W)) is False      # hiding off: never
    r.hiding = r.decide_before_show = True
    r.y.sync()
    r.probe(_crowded_from(PIN_X + PIN_W - 22))
    r.y._state.yielded = False                                    # as just after a return
    assert r.y.vetoes_show((PIN_X, PIN_X + PIN_W)) is True


def test_the_gate_keeps_a_widget_hidden_when_its_placed_spot_is_vetoed(refresh):
    w = refresh(yielded=False, visible=False, vetoes=True)
    w.setVisible.assert_not_called()
    names = [c[0] for c in w.mock_calls]
    assert names.index("position_manager.update_position") < names.index("position_manager.app_yield_vetoes_show")


def test_a_widget_placed_for_its_show_is_not_placed_again_in_the_same_tick(refresh):
    """Place-then-show already put it where the visible path would: one placement per tick."""
    w = refresh(yielded=False, visible=False, vetoes=False)
    w.setVisible.assert_called_once_with(True)
    w.position_manager.update_position.assert_called_once()


def test_a_visible_widget_is_still_placed_on_every_tick(refresh):
    refresh(yielded=False, visible=True).position_manager.update_position.assert_called_once()


def test_the_gate_shows_a_widget_whose_placed_spot_is_clear(refresh):
    w = refresh(yielded=False, visible=False, vetoes=False)
    w.setVisible.assert_called_once_with(True)
