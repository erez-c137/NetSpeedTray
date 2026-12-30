"""
Core Position Manager for NetworkSpeedTray.

This module consolidates all widget positioning logic, including:
1. Calculation of optimal positions relative to the taskbar.
2. Active monitoring of position drift.
3. specific monitoring of tray geometry changes (Smart Polling).
4. Handling of drag constraints.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from collections import deque
from typing import Optional, Tuple, List, Protocol, runtime_checkable, Dict, Any, Callable, Deque, TYPE_CHECKING
import math
import time
import ctypes
from ctypes import wintypes
import win32con
import win32gui

from PyQt6.QtCore import QObject, QTimer, QPoint, QRect, QSize, pyqtSlot
from PyQt6.QtGui import QFontMetrics, QScreen
from PyQt6.QtWidgets import QApplication, QWidget

from netspeedtray import constants
# Screen names are logged pseudonymized: the support bundle's MANIFEST promises
# no display names ship (v2.1.5 item 7).
from netspeedtray.utils.config import stable_pseudonym
# We import taskbar_utils for low-level detection
from netspeedtray.utils import taskbar_utils
from netspeedtray.utils.window_state import existing_hwnd
from netspeedtray.utils.taskbar_utils import (TaskbarInfo, get_taskbar_info, is_small_taskbar,
                                              horizontal_taskbar_strip, vertical_taskbar_strip)

if TYPE_CHECKING:
    from netspeedtray.views.widget import NetworkSpeedWidget

# Logger Setup
logger = logging.getLogger("NetSpeedTray.Core.PositionManager")


# --- Owner-window (taskbar Z-order dock) ------------------------------------
# Making the widget an OWNED window of the taskbar (GWLP_HWNDPARENT) lets the
# window manager keep it ABOVE the taskbar in Z-order permanently, so shell
# activity (Start menu, quick-settings flyout, taskbar clicks) can never raise
# the taskbar over the widget -- the occlusion that made the widget appear to
# "vanish". Use the pointer-width (…Ptr) API with explicit 64-bit-safe types so
# the HWND value is not truncated on 64-bit Python.
_GWLP_HWNDPARENT = -8
_user32 = ctypes.WinDLL("user32", use_last_error=True)
try:
    _SetWindowLongPtr = _user32.SetWindowLongPtrW
    _GetWindowLongPtr = _user32.GetWindowLongPtrW
except AttributeError:  # 32-bit Python has no …Ptr variant
    _SetWindowLongPtr = _user32.SetWindowLongW
    _GetWindowLongPtr = _user32.GetWindowLongW
_SetWindowLongPtr.restype = ctypes.c_void_p
_SetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
_GetWindowLongPtr.restype = ctypes.c_void_p
_GetWindowLongPtr.argtypes = [wintypes.HWND, ctypes.c_int]

# --- Burial recovery: re-seat directly above the taskbar (#314, #238, PR #327) ---
# The owner link keeps the widget above the taskbar in theory, but the shell can still
# raise the taskbar over it (Win10: maximize + restore; Win11: Start/flyout churn, hovering
# grouped previews). Recovery seats the widget DIRECTLY above its taskbar - never at the
# top of the topmost band - so anything already above the taskbar (open menus, jump lists,
# tooltips, Start/Search/Widgets flyouts) stays above the widget, and SWP_NOOWNERZORDER
# keeps the taskbar's owner cluster where it is (the #200 clipping came from dragging it
# up). With that insertion point the re-seat no longer has to recognise popups at all.
_SHELL_TASKBAR_CLASSES = ("Shell_TrayWnd", "Shell_SecondaryTrayWnd")
# The taskbar and the desktop. Show desktop (and a click on the taskbar or the desktop) moves the
# foreground to or from one of these, and the shell can bury the widget on every click: a burial
# that comes with such a switch is the user's doing, never a fight (see reseat_above_taskbar).
_SHELL_FOREGROUND_CLASSES = frozenset(_SHELL_TASKBAR_CLASSES + ("Progman", "WorkerW"))
_GW_HWNDPREV = 3
_SWP_NOOWNERZORDER = 0x0200
_RESEAT_SWP_FLAGS = (win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
                     | _SWP_NOOWNERZORDER)
# Upper bound for the walk from the taskbar up to the top of the Z-order. The taskbar sits
# near the top of the topmost band (a dozen windows above it on a live Win11 26200 probe),
# so this never binds in practice; it only stops a pathological list from spinning.
_ZORDER_WALK_LIMIT = 1024

# GetWindowBand (user32, undocumented but exported since Win8). Win11 lifts the taskbar into
# a higher Z-band while Start is open; a band-1 widget cannot be seated inside another band,
# so the re-seat waits for the taskbar to come back instead of fighting it. None = unknown.
try:
    _GetWindowBandRaw = _user32.GetWindowBand
    _GetWindowBandRaw.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _GetWindowBandRaw.restype = wintypes.BOOL
except AttributeError:
    _GetWindowBandRaw = None


def _window_band(hwnd: int) -> Optional[int]:
    """The window's Z-band, or None when the API is missing or the call fails."""
    if _GetWindowBandRaw is None or not hwnd:
        return None
    try:
        band = wintypes.DWORD(0)
        if _GetWindowBandRaw(hwnd, ctypes.byref(band)):
            return int(band.value)
    except Exception:
        pass
    return None


def _is_access_denied(exc: Exception) -> bool:
    """True for a pywin32 error carrying ERROR_ACCESS_DENIED (winerror or the first arg)."""
    code = getattr(exc, "winerror", None)
    if code is None and getattr(exc, "args", None):
        code = exc.args[0]
    return code == _ERROR_ACCESS_DENIED


# The taskbar's normal Z-band (ZBID_DESKTOP). Opening Start or Task View lifts the taskbar into a
# higher band (6 on a live Win11 26200 probe) and the widget, owned by it, goes along. While it is
# up there the GW_HWNDPREV walk from the taskbar no longer finds the widget, so the burial check
# cannot tell burial from "moved with the taskbar" - it must not guess, re-seat or charge the
# backoff; the band dropping back (a foreground / reorder event, or the 1 s tick) re-checks.
# Only bands ABOVE the desktop band count as raised: a setup that keeps the taskbar in band 0
# (or the API reporting it) must not switch recovery off.
_ZBID_DESKTOP = 1
# A taskbar that stays "raised" this long is not Start / Task View: it is a shell that keeps it
# there. Log once and fall back to checking the Z-order as if the band were normal.
_BAND_RAISED_FALLBACK_S = 60.0
# Closing Start / Task View drops the taskbar back to band 1 with the widget UNDER it (~0.3 s
# later on a live Win11 26200 probe). The first re-seat within this long of the last raised
# observation is the shell's doing, not a fight: it is immediate and charges no backoff.
_BAND_RETURN_GRACE_S = 3.0


# Re-seat backoff, the safety net against a shell that re-buries the widget the instant it
# is re-seated: the first recovery fires immediately, then each re-seat that does not hold
# doubles the wait (1, 2, 4 ... 60 s). The seat above the taskbar cannot clip a menu, so the
# backoff only has to stop a fight, not every recovery: it retires after the widget has
# stayed on top for _RESEAT_HEALTHY_S. That is shorter than an ordinary gap between two user
# actions that bury it (pasharm's Win10 repro buries it on every maximize/restore), so those
# always recover at once, while a real fight still decays to one re-seat a minute.
# Since rc.2 the backoff is charged only for a burial found within the fight window of our own
# last re-seat (_BURIAL_FIGHT_WINDOW_S below): pasharm toggled maximize/restore faster than the
# 10 s reset and the widget sat out 1/2/4 s windows. A later burial is fresh: immediate, free.
_RESEAT_BACKOFF_BASE_S = 1.0
_RESEAT_BACKOFF_MAX_S = 60.0
_RESEAT_BACKOFF_EXP_CAP = 6
_RESEAT_HEALTHY_S = 10.0
# Only a burial found within this long of our own last re-seat is charged to the backoff (a
# real fight re-buries within a frame or two); a later one is fresh - immediate and free. The
# rationale lives with the constant (constants/timeouts.py, BURIAL_FIGHT_WINDOW_MS).
_BURIAL_FIGHT_WINDOW_S = constants.timeouts.BURIAL_FIGHT_WINDOW_MS / 1000.0
# ... unless fresh burials come faster than a person can cause them (rationale with the constants).
_BURIAL_FRESH_RATE_MAX = constants.timeouts.BURIAL_FRESH_RATE_MAX
_BURIAL_FRESH_RATE_WINDOW_S = constants.timeouts.BURIAL_FRESH_RATE_WINDOW_MS / 1000.0
# ... and never for a Show desktop click (foreground to / from the taskbar or desktop), nor for the
# few re-burials right after it (rationale with the constants).
_SHOW_DESKTOP_GRACE_S = constants.timeouts.SHOW_DESKTOP_GRACE_MS / 1000.0
_SHOW_DESKTOP_GRACE_REBURIALS = constants.timeouts.SHOW_DESKTOP_GRACE_REBURIALS
# A recovery this close to a dock / tray change logs at DEBUG and keeps the INFO line (rc.2 W8).
_BURIAL_LOG_SETTLE_S = constants.timeouts.BURIAL_LOG_SETTLE_MS / 1000.0
_ERROR_ACCESS_DENIED = 5
# The on-top stretch must be OBSERVED: checks run at least once a second while the widget is
# shown, so a longer gap between two verified on-top checks (the widget was hidden, or nothing
# checked) restarts the stretch instead of counting the unobserved time as healthy.
_ON_TOP_MAX_GAP_S = 3.0


class _TrayOverride:
    """A TaskbarInfo view whose get_tray_rect() returns a substitute (or None), for placing the
    widget while the real tray rect is not ready (see PositionManager._tray_rect_ready)."""

    def __init__(self, info: Any, tray: Optional[Tuple[int, int, int, int]]) -> None:
        self._info = info
        self._tray = tray

    def get_tray_rect(self) -> Optional[Tuple[int, int, int, int]]:
        return self._tray

    def __getattr__(self, name: str) -> Any:
        return getattr(self._info, name)


# Protocols
@runtime_checkable
class PositionAwareProtocol(Protocol):
    """
    Defines the interface required by PositionManager for interacting with the widget.
    """
    def move(self, x: int, y: int) -> None: ...
    def width(self) -> int: ...
    def height(self) -> int: ...
    def pos(self) -> QPoint: ...
    def size(self) -> QSize: ...
    def isVisible(self) -> bool: ...


# Data Classes
# Lock position's fallback reason when a native side bar's app buttons reach the locked spot.
_LOCK_APPS_REACH = "the app buttons reach the locked spot"


@dataclass(frozen=True, slots=True)
class ScreenPosition:
    """Represents an immutable screen position using logical pixel coordinates."""
    x: int
    y: int


@dataclass(slots=True)
class WindowState:
    """Encapsulates configuration and references needed for position calculations."""
    config: Dict[str, Any]
    widget: PositionAwareProtocol
    taskbar_info: Optional[TaskbarInfo] = None
    font_metrics: Optional[QFontMetrics] = None


@dataclass(frozen=True, slots=True)
class SideBarGeometry:
    """A native side taskbar's spans along its length, logical px (bottoms exclusive).

    ``apps_*`` is the app-button group (Start .. last app, plus every other non-tray button such as the
    "..." overflow), None when unknown; ``limit_top`` is where a widget may start - below the Widgets
    button when there is one at the top, else the bar's top. ``end_top`` is where the tray END starts
    for placement: the tray's top, or - "Top" icon alignment, where Win11 moves the Widgets button down
    beside the tray - the Widgets button's top (rc.1 live test B4). ``tray_top`` stays the tray itself:
    a user's drag offset (``tray_offset_y``) is measured from it."""
    bar_top: float
    tray_top: float
    limit_top: float
    apps_top: Optional[float]
    apps_bottom: Optional[float]
    end_top: Optional[float] = None
    # The "..." overflow button's span (rc.2 L2): the only way to reach the apps Win11 hides on a
    # full bar, so a no-room widget never covers it. None when there is none / it is unknown.
    overflow_top: Optional[float] = None
    overflow_bottom: Optional[float] = None

    @property
    def end(self) -> float:
        return self.tray_top if self.end_top is None else self.end_top


@dataclass(frozen=True, slots=True)
class SidePlacement:
    """Where the automatic side-bar placement put the widget (decided rarely - see PositionManager).

    ``mode``: "tray" (tray end, the default), "top" (the gap between the Widgets button / bar top and
    the first app) or "tray_no_room" (tray end although the apps reach it - the user gets a one-time
    "you can drag it" heads-up). ``y`` is the absolute logical y for "top", else None."""
    mode: str
    y: Optional[int] = None


_FROM_INFO = object()


def _secondary_side_clock_top(taskbar_info: TaskbarInfo, rect: Optional[Tuple[int, int, int, int]],
                              scale: float, bar_top: float, bar_bottom: float,
                              y_origin: float = 0.0) -> float:
    """Where the tray end starts (logical y) on a side bar with no tray rect - a Win11 SECONDARY
    taskbar (Shell_SecondaryTrayWnd has no TrayNotifyWnd), or a main bar whose tray is not ready.

    Its clock still sits at the bottom (rc.2 final VM session: the #434 mirrors were painted over
    it, because the tray end used to be the bar's bottom edge). Prefer the clock UIA last saw on
    THIS bar - only when it lies inside the bar's current rect, in its lower half, so a rect probed
    on an older layout of the same HWND can't be used - else reserve
    SECONDARY_SIDE_CLOCK_RESERVE_PX, the horizontal path's clock-width reserve turned on end.
    ``y_origin``: the screen's Qt y origin the physical rect converts around (#373)."""
    try:
        probed = taskbar_utils.valid_rect(
            taskbar_utils.probed_tray_rect(getattr(taskbar_info, "hwnd", None)))
    except Exception:
        probed = None
    if probed is not None and rect is not None:
        inside = (probed[0] >= rect[0] and probed[2] <= rect[2]
                  and probed[1] >= rect[1] and probed[3] <= rect[3])
        top = taskbar_utils.physical_to_logical(probed[1], y_origin, scale)
        if inside and top > (bar_top + bar_bottom) / 2.0:
            return top
    return max(bar_top, bar_bottom - constants.layout.SECONDARY_SIDE_CLOCK_RESERVE_PX)


def side_bar_geometry(taskbar_info: TaskbarInfo, dpi_scale: float, *, apps: Any = _FROM_INFO,
                      widgets: Any = _FROM_INFO, overflow: Any = None) -> Optional[SideBarGeometry]:
    """The spans the side-bar placement and drag limits work from, or None when this is not a NATIVE
    side bar we own the rules for: a bar with a real ``ToolbarWindow32`` task list (ExplorerPatcher,
    Win10-style) keeps today's tasklist-based behaviour unchanged.

    ``apps`` / ``widgets`` override the TaskbarInfo's ``apps_extent`` / ``widgets_extent`` (the
    placement decision passes one consistent probe snapshot instead of fields read at another time)."""
    if taskbar_utils.valid_rect(getattr(taskbar_info, "tasklist_rect", None)) is not None:
        return None
    rect = taskbar_utils.valid_rect(getattr(taskbar_info, "rect", None))
    screen = taskbar_info.get_screen()
    if screen is None:
        return None
    scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    full = screen.geometry()
    # Physical y -> logical y around the screen's Qt origin (taskbar_utils.physical_to_logical, #373):
    # exactly y / scale on the primary (origin 0); a scaled monitor above or below it keeps its native
    # top in Qt, where y / scale put a bar at (3768, -2160, 3840, 0) at -1440 instead of -2160.
    y0 = float(full.top())

    def ly(v: float) -> float:
        return taskbar_utils.physical_to_logical(v, y0, scale)

    bar_top = ly(rect[1]) if rect else float(full.top())
    bar_bottom = ly(rect[3]) if rect else float(full.bottom() + 1)
    tray = taskbar_utils.valid_rect(taskbar_info.get_tray_rect())
    if tray:
        tray_top = ly(tray[1])
    else:
        tray_top = _secondary_side_clock_top(taskbar_info, rect, scale, bar_top, bar_bottom, y0)

    if apps is _FROM_INFO:
        apps = getattr(taskbar_info, "apps_extent", None)
    apps = taskbar_utils.valid_rect(apps)
    apps_top = ly(apps[1]) if apps else None
    apps_bottom = ly(apps[3]) if apps else None

    # Never park the widget on the Widgets button. With Center alignment it sits at the TOP of a side
    # bar (above Start): the widget may start below it. With "Top" alignment Win11 moves it down to
    # just above the tray (owner's PC 2026-10-22: y 852-896, tray from ~900): it then belongs to the
    # tray end, and the widget goes above it. Prefer the layout probe's full button box, else the
    # #200 probe's content rect.
    limit_top = bar_top
    end_top = None
    if widgets is _FROM_INFO:
        widgets = getattr(taskbar_info, "widgets_extent", None)
    widgets = (taskbar_utils.valid_rect(widgets)
               or taskbar_utils.valid_rect(getattr(taskbar_info, "widgets_rect", None)))
    if widgets is not None:
        w_top, w_bottom = ly(widgets[1]), ly(widgets[3])
        if apps_top is not None and apps_bottom is not None:
            above = w_bottom <= apps_top
            below = w_top >= apps_bottom
        else:                                   # apps unknown: whichever half of the bar it is in
            middle = (w_top + w_bottom) / 2.0
            above = middle < (bar_top + tray_top) / 2.0
            below = not above
        if above and bar_top <= w_bottom <= tray_top:
            limit_top = w_bottom
        elif below and bar_top <= w_top < tray_top:
            end_top = w_top
    overflow = taskbar_utils.valid_rect(overflow)
    return SideBarGeometry(bar_top=bar_top, tray_top=tray_top, limit_top=limit_top,
                           apps_top=apps_top, apps_bottom=apps_bottom, end_top=end_top,
                           overflow_top=ly(overflow[1]) if overflow else None,
                           overflow_bottom=ly(overflow[3]) if overflow else None)


def side_bar_y_limits(geo: SideBarGeometry, widget_height: int) -> Tuple[int, int]:
    """``(y_min, y_max)`` a side-bar widget may sit at: from below the Widgets button (or the bar
    top) down to the tray end (the tray, or a Widgets button beside it) minus the #161 gap. When the
    widget can't fit between the two, both are the tray-end y (never above the bar top)."""
    gap = constants.layout.TRAY_EDGE_MIN_GAP_PX
    y_max = math.floor(geo.end - gap - widget_height)
    y_min = math.ceil(geo.limit_top)
    if y_max < y_min:
        y_max = max(y_max, math.ceil(geo.bar_top))
        return y_max, y_max
    return y_min, y_max


def choose_side_placement(geo: SideBarGeometry, widget_height: int) -> SidePlacement:
    """The side-bar placement rule (side-taskbar design §3):

    1. tray end, when the gap between the last app and the tray fits the widget (or the apps'
       extent is unknown - today's behaviour);
    2. else the top gap, between the Widgets button (or the bar top) and the first app, centred;
    3. else tray end anyway, flagged so the user is told once that they can drag it - but never on
       the "..." overflow button (rc.2 L2): when the tray-end spot would cover it, the widget goes
       just above it instead (covering an app button, which "..." still reaches).
    """
    clearance = constants.layout.DEFAULT_PADDING
    y_min, y_max = side_bar_y_limits(geo, widget_height)
    if geo.apps_top is None or geo.apps_bottom is None:
        return SidePlacement("tray")
    if geo.apps_bottom + clearance <= y_max:
        return SidePlacement("tray")
    room = geo.apps_top - geo.limit_top
    if room >= widget_height + 2 * clearance:
        y = round(geo.limit_top + (room - widget_height) / 2.0)
        return SidePlacement("top", max(y_min, min(y, y_max)))
    y = y_max
    if (geo.overflow_top is not None and geo.overflow_bottom is not None
            and y < geo.overflow_bottom and y + widget_height > geo.overflow_top):
        y = max(y_min, math.floor(geo.overflow_top - widget_height))
        return SidePlacement("tray_no_room", y)
    return SidePlacement("tray_no_room")


def user_placed_side_offset(config: Dict[str, Any]) -> bool:
    """True when the user dragged the widget along a side bar: the drag saves ``tray_offset_y``, and a
    side-bar drag can't produce the default (the drag limit keeps it >= TRAY_EDGE_MIN_GAP_PX, above
    the default 3). Reset position puts the default back. The user's drag always wins."""
    default = constants.config.defaults.DEFAULT_TRAY_OFFSET_Y
    value = config.get('tray_offset_y', default)
    return isinstance(value, int) and not isinstance(value, bool) and value != default


def user_placed_horizontal_offset(config: Mapping) -> bool:
    """True when the user dragged the widget along a top/bottom bar: the drop saves ``tray_offset_x``
    (measured from the tray). The default, and the pre-1.3.0 defaults older configs still carry
    (LEGACY_DEFAULT_TRAY_OFFSETS_X, rc.2 W6), are not a choice the user made."""
    defaults = constants.config.defaults
    value = config.get('tray_offset_x', defaults.DEFAULT_TRAY_OFFSET_X)
    if not isinstance(value, int) or isinstance(value, bool):
        return False
    return value != defaults.DEFAULT_TRAY_OFFSET_X and value not in defaults.LEGACY_DEFAULT_TRAY_OFFSETS_X


def widgets_button_span_x(taskbar_info: Any, dpi_scale: float,
                          x_origin: float = 0.0) -> Optional[Tuple[float, float]]:
    """The Win11 Widgets/weather button's x span (logical px) on a top/bottom bar, or None when unknown.
    Prefers the layout probe's full button box (``widgets_extent`` - the button's whole click target,
    which reaches past the weather text), else the #200 probe's content rect (``widgets_rect``) - the
    same preference as side_bar_geometry. ``x_origin``: the screen's Qt x origin (0 on the primary,
    where this is exactly physical / scale; taskbar_utils.physical_to_logical)."""
    rect = (taskbar_utils.valid_rect(getattr(taskbar_info, "widgets_extent", None))
            or taskbar_utils.valid_rect(getattr(taskbar_info, "widgets_rect", None)))
    if rect is None:
        return None
    scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    if not x_origin:
        return rect[0] / scale, rect[2] / scale
    return (taskbar_utils.physical_to_logical(rect[0], x_origin, scale),
            taskbar_utils.physical_to_logical(rect[2], x_origin, scale))


def left_end_is_free(taskbar_info: Any, screen: Any, align: Optional[int],
                     scale: Optional[float] = None) -> Tuple[bool, Optional[Tuple[float, float]]]:
    """Whether the LEFT end of a top/bottom taskbar is free for the left-anchor pin, and the
    Widgets/weather button's x span (logical px) when one is there. ``(False, None)`` when the left
    end is not free: a Win10-style bar with a task list at the left end, a left-aligned Win11
    bar (TaskbarAl = 0; Start + apps grow from the left), or a mirrored (right-to-left Windows)
    bar whose tray/clock sits in the bar's LEFT half - the pin then falls back to the normal
    tray spot. A Widgets button in the bar's RIGHT half belongs to the tray end (a left-aligned bar
    puts it beside the tray), which says the same thing when the registry read failed.
    ``scale``: the one the physical rects convert with - the placement's (PositionManager.
    placement_scale, #695), so the tray midpoint and the button span are in the same logical px the
    widget is placed in; None falls back to the taskbar's own ``dpi_scale``."""
    if taskbar_utils.valid_rect(getattr(taskbar_info, "tasklist_rect", None)) is not None:
        return False, None
    if align == 0:
        return False, None
    screen = screen if screen is not None else taskbar_info.get_screen()
    geo = screen.geometry() if screen is not None else None
    if geo is None:
        return True, None
    if scale and scale > 0:
        dpi = scale
    else:
        dpi = taskbar_info.dpi_scale if taskbar_info.dpi_scale and taskbar_info.dpi_scale > 0 else 1.0
    x_origin = taskbar_utils.screen_origin(taskbar_info)[0]
    # A mirrored (right-to-left Windows) taskbar keeps the clock at the LEFT end: the left end is
    # the tray end there, exactly as on a left-aligned bar. The tray rect's centre in the bar's
    # left half is the same "the tray side owns this end" test the Widgets button's span makes
    # below for the button beside the tray - with Widgets off, the tray is the only tell. A
    # degenerate rect (a just-restarted Explorer reports (0,1032,0,1032) for seconds) is no
    # answer: valid_rect drops it and the pin keeps its bar-edge / last-good anchor meanwhile.
    try:
        tray = taskbar_utils.valid_rect(taskbar_info.get_tray_rect())
    except Exception:
        tray = None
    if tray is not None:
        tray_mid = taskbar_utils.physical_to_logical((tray[0] + tray[2]) / 2.0, x_origin, dpi)
        if tray_mid < geo.left() + geo.width() / 2.0:
            return False, None
    span = widgets_button_span_x(taskbar_info, dpi, x_origin)
    if span is not None and (span[0] + span[1]) / 2.0 > geo.left() + geo.width() / 2.0:
        # The button beside the tray is the tray end's, not the left end's (the same test
        # _calculate_horizontal_position applies before stepping left of it).
        return False, None
    return True, span


class ScreenUtils:
    """Provides static utility methods for screen-related operations using Qt."""
    @staticmethod
    def find_screen_for_point(point: QPoint) -> Optional[QScreen]:
        """
        Finds the QScreen that contains the given point (logical coordinates).
        """
        return QApplication.screenAt(point)

    @staticmethod
    def find_screen_for_rect(rect: QRect) -> Optional[QScreen]:
        """
        Finds the QScreen that contains the center of the given QRect (logical coordinates).
        """
        return QApplication.screenAt(rect.center())


    @staticmethod
    def validate_position(x: int, y: int, widget_size: Tuple[int, int], screen: QScreen) -> ScreenPosition:
        """
        Adjusts a desired position to ensure the widget remains fully within the given screen's full geometry.
        """
        try:
            screen_rect: QRect = screen.geometry()
            widget_width, widget_height = widget_size

            valid_x = max(screen_rect.left(), min(x, screen_rect.right() - widget_width + 1))
            valid_y = max(screen_rect.top(), min(y, screen_rect.bottom() - widget_height + 1))

            if valid_x != x or valid_y != y:
                logger.debug("Position (%s,%s) validated to (%s,%s) using full geometry for screen '%s'",
                             x, y, valid_x, valid_y, stable_pseudonym(screen.name(), "DISPLAY"))

            return ScreenPosition(valid_x, valid_y)

        except Exception as e:
            logger.error("Error validating position (%s,%s) on screen '%s': %s",
                         x, y, stable_pseudonym(screen.name(), "DISPLAY"), e, exc_info=True)
            return ScreenPosition(x, y)

    @staticmethod
    def is_position_valid(x: int, y: int, widget_size: Tuple[int, int], screen: QScreen) -> bool:
        """Checks if a given position is at least partially visible on the specified screen."""
        try:
            screen_rect: QRect = screen.geometry()
            widget_width, widget_height = widget_size
            widget_rect = QRect(x, y, widget_width, widget_height)
            return screen_rect.intersects(widget_rect)
        except Exception as e:
            logger.error("Error checking position validity: %s", e, exc_info=True)
            return False


class PositionCalculator:
    """Calculates the optimal widget position relative to a specified taskbar."""
    
    def __init__(self) -> None:
        self._last_drag_log_time: float = 0.0
        # #695: per screen, the (OS scale, Qt ratio) of a running disagreement, when it started, and
        # whether the switch to Qt's ratio was logged. A screen whose scales agree has no entry, and
        # never resets another screen's (a stuck screen beside a healthy one must still settle).
        self._scale_mismatch: Dict[Any, Tuple[tuple, float, bool]] = {}
        # Screens whose two scales have agreed at least once this session. A disagreement on a screen
        # never seen agreeing is no live change Qt is about to catch up with - it is how Qt runs here
        # (QT_ENABLE_HIGHDPI_SCALING=0, a launch after the #695 standby): Qt's ratio from the start.
        self._scale_agreed: set = set()
        self._clock: Callable[[], float] = time.monotonic

    def placement_scale(self, taskbar_info: TaskbarInfo, screen: Any) -> float:
        """The scale that turns the taskbar's physical rects into the logical px Qt places us with.

        Normally the taskbar's ``dpi_scale`` (GetDpiForMonitor): during a live scale change Qt's
        ratio can lag the OS one for a moment, and the OS one is right. But after a standby on a
        4K @ 175 % screen Qt kept 1.00 for good while Windows said 1.75, and the tray edge at
        2669 / 1.75 = 1525 logical px landed at physical 1525, ~40 % across the bar (#695, analysis
        by @Vobank). So once the two have disagreed for QT_SCALE_MISMATCH_GRACE_MS, convert with
        Qt's ratio - the one the window is actually placed with - until they agree again.
        """
        return self._scale_state(taskbar_info, screen)[0]

    def scale_settling(self, taskbar_info: TaskbarInfo, screen: Any) -> bool:
        """True while the two scales disagree but the grace hasn't run out, so a locked spot must not be
        recorded from this placement. On a screen that agreed before, the placement is still on the
        taskbar's scale and may be about to move. On a screen never seen agreeing the placement uses
        Qt's ratio at once, but the disagreement may still be a live change the launch landed in the
        middle of (Qt catching up a moment later): a spot recorded then would be keyed and placed at
        the transient scale. Past the grace, a disagreement there is how Qt runs (NoDpi, #695)."""
        return self._scale_state(taskbar_info, screen)[1]

    def _scale_state(self, taskbar_info: Any, screen: Any) -> Tuple[float, bool]:
        """(placement_scale, scale_settling) - one tracker update for both."""
        os_scale = taskbar_info.dpi_scale if taskbar_info.dpi_scale and taskbar_info.dpi_scale > 0 else 1.0
        try:
            qt_scale = screen.devicePixelRatio()
            name = screen.name()
        except Exception:
            return os_scale, False   # unreadable (no screen): nothing learned, the tracker is kept
        if not isinstance(qt_scale, (int, float)) or isinstance(qt_scale, bool) or qt_scale <= 0:
            return os_scale, False   # a mocked screen
        screen_id = name if isinstance(name, str) else None
        if abs(qt_scale - os_scale) < 1e-3:
            self._scale_mismatch.pop(screen_id, None)
            self._scale_agreed.add(screen_id)
            return os_scale, False
        key = (round(os_scale, 3), round(float(qt_scale), 3))
        now = self._clock()
        entry = self._scale_mismatch.get(screen_id)
        if screen_id not in self._scale_agreed:
            # Out of step since the first look (VM pass 4: under QT_ENABLE_HIGHDPI_SCALING=0 the first
            # 5 s placed the widget at physical / 1.5 while Qt's logical px ARE physical, and the #24
            # yield judged that spot - converted at 1.5 - against a width in Qt's px). The grace is for
            # a live change on a screen that agreed before; here there is nothing to wait for.
            if entry is None or entry[0] != key or not entry[2]:
                logger.info("Qt's display scale (%s) differs from the taskbar's (%s) from the start; "
                            "placing the widget with Qt's (#695).", round(float(qt_scale), 3),
                            round(os_scale, 3))
                entry = (key, now, True)
                self._scale_mismatch[screen_id] = entry
            # Placed with Qt's at once; only the Lock-position record waits out the grace (scale_settling).
            return float(qt_scale), (now - entry[1]) * 1000.0 < constants.timeouts.QT_SCALE_MISMATCH_GRACE_MS
        if entry is None or entry[0] != key:
            self._scale_mismatch[screen_id] = (key, now, False)
            return os_scale, True
        _, since, logged = entry
        if (now - since) * 1000.0 < constants.timeouts.QT_SCALE_MISMATCH_GRACE_MS:
            return os_scale, True
        if not logged:
            logger.info("Qt's display scale (%s) still differs from the taskbar's (%s); placing the "
                        "widget with Qt's (#695).", round(float(qt_scale), 3), round(os_scale, 3))
            self._scale_mismatch[screen_id] = (key, since, True)
        return float(qt_scale), False

    def calculate_position(self, taskbar_info: TaskbarInfo, widget_size: Tuple[int, int], config: Dict[str, Any],
                           side_placement: Optional[SidePlacement] = None,
                           widgets_step: bool = True) -> ScreenPosition:
        """
        Calculates the widget's optimal position based on taskbar edge and tray location.

        Args:
            taskbar_info: TaskbarInfo object with position/edge information
            widget_size: Tuple of (width, height) in pixels
            config: Configuration dictionary with positioning options
            side_placement: the automatic side-bar placement PositionManager decided (None = tray end)
            widgets_step: False keeps a top/bottom bar's default spot by the tray even with a Widgets
                button beside it (the rc.2 spot) - the #24 yield's full-bar fallback (rc.3)
            
        Returns:
            ScreenPosition with calculated x, y coordinates
            
        Raises:
            ValueError: If inputs are invalid/malformed
        """
        try:
            # Input validation
            if taskbar_info is None:
                raise ValueError("taskbar_info cannot be None")
            if not isinstance(widget_size, (tuple, list)) or len(widget_size) != 2:
                raise ValueError(f"widget_size must be a tuple of (width, height), got {widget_size}")
            if not all(isinstance(d, int) and d > 0 for d in widget_size):
                raise ValueError(f"widget_size dimensions must be positive integers, got {widget_size}")
            # Any read-only mapping: a "Show on all taskbars" mirror passes its config overlay (#229).
            if config is None or not isinstance(config, Mapping):
                raise ValueError(f"config must be a mapping, got {config}")
            
            # Fallback for invalid taskbar
            if taskbar_info.hwnd == 0:
                logger.warning("Calculation requested for fallback taskbar. Using safe fallback.")
                return self._get_safe_fallback_position(widget_size)

            edge = taskbar_info.get_edge_position()
            screen = taskbar_info.get_screen()
            if not screen:
                raise RuntimeError("No associated QScreen found for taskbar.")

            dpi_scale = self.placement_scale(taskbar_info, screen)   # #695
            widget_width, widget_height = widget_size

            # Clamp widget size to reasonable bounds (scaled for DPI) to prevent off-screen/huge widgets
            ui_widget = getattr(constants.ui, 'widget', None)
            if ui_widget:
                max_width = int(ui_widget.MAX_WIDGET_WIDTH_PX * dpi_scale)
                max_height = int(ui_widget.MAX_WIDGET_HEIGHT_PX * dpi_scale)
                # Clamp width
                if widget_width > max_width:
                    logger.warning(
                        "Widget width %s exceeds max %spx (DPI-scaled). Clamping to prevent off-screen positioning.",
                        widget_width, max_width
                    )
                    widget_width = max_width
                # Clamp height - but not on a side taskbar, where side_by_side stacks its segments into a
                # widget taller than the cap, and positioning it by the clamped height would sink it over
                # the tray. There the real height is bounded by the taskbar icons and validate_position.
                if widget_height > max_height and edge not in (constants.taskbar.edge.LEFT,
                                                               constants.taskbar.edge.RIGHT):
                    logger.warning(
                        "Widget height %s exceeds max %spx (DPI-scaled). Clamping to prevent off-screen positioning.",
                        widget_height, max_height
                    )
                    widget_height = max_height   # DPI-scaled bound (mirror the width clamp; was the unscaled const)

            # Use possibly-clamped size for subsequent calculations
            widget_size = (widget_width, widget_height)

            x, y = 0, 0
            
            if edge in (constants.taskbar.edge.BOTTOM, constants.taskbar.edge.TOP):
                # Horizontal taskbar: calculate Y position (centered in taskbar gap)
                x, y = self._calculate_horizontal_position(taskbar_info, widget_size, config, dpi_scale,
                                                           widgets_step)
            elif edge in (constants.taskbar.edge.LEFT, constants.taskbar.edge.RIGHT):
                # Vertical taskbar: calculate X position (centered in taskbar gap)
                x, y = self._calculate_vertical_position(taskbar_info, widget_size, config, dpi_scale,
                                                         side_placement)
            else:
                return self._get_safe_fallback_position(widget_size)

            return ScreenUtils.validate_position(x, y, widget_size, screen)

        except ValueError as e:
            logger.error("Invalid parameter in position calculation: %s", e, exc_info=True)
            return self._get_safe_fallback_position(widget_size)
        except Exception as e:
            logger.error("Error calculating position: %s", e, exc_info=True)
            return self._get_safe_fallback_position(widget_size)

    def _calculate_horizontal_position(self, taskbar_info: TaskbarInfo, widget_size: Tuple[int, int],
                                       config: Dict[str, Any], dpi_scale: float,
                                       widgets_step: bool = True) -> Tuple[int, int]:
        """
        Calculate position for horizontal (top/bottom) taskbar.
        
        Returns:
            (x, y) tuple with calculated position
            
        For horizontal taskbars:
        - Y position: centered vertically in the taskbar gap
        - X position: aligned to right edge (near system tray)
        """
        widget_width, widget_height = widget_size
        
        # Use screen available geometry to find the TRUE visible taskbar region (Fixes #104/PR #110)
        screen = taskbar_info.get_screen()
        full_geom = screen.geometry()
        avail_geom = screen.availableGeometry()
        if not isinstance(avail_geom, QRect):
            avail_geom = full_geom
        
        edge = taskbar_info.get_edge_position()
        
        if edge in (constants.taskbar.edge.BOTTOM, constants.taskbar.edge.TOP):
            # The visible strip: work-area inset capped by the taskbar window, anchored to the
            # stable screen edge (#104/#110, #135, #221, #322 - see horizontal_taskbar_strip).
            y_origin, visible_tb_height = horizontal_taskbar_strip(taskbar_info, edge, dpi_scale)
        else:
            # Fallback to rect-based if we're not sure
            visible_tb_height = (taskbar_info.rect[3] - taskbar_info.rect[1]) / dpi_scale
            # Around the screen's Qt origin (#373): rect / scale on the primary.
            y_origin = taskbar_utils.physical_to_logical(taskbar_info.rect[1], full_geom.top(), dpi_scale)

        # Calculate Y: center widget vertically in the *visible* taskbar gap
        y_center = y_origin + (visible_tb_height - widget_height) / 2.0
        y = self._clamp_into_strip(round(y_center), widget_height, y_origin, visible_tb_height, edge)

        # Calculate X: align to the right (system-tray side), keeping the widget clear of the tray.
        tray_rect = taskbar_info.get_tray_rect()
        offset = config.get('tray_offset_x', constants.config.defaults.DEFAULT_TRAY_OFFSET_X)
        # Physical x -> logical x on this screen. The primary bar (the only one with a tray rect) sits
        # at the virtual-desktop origin, where that is exactly x / dpi_scale; a secondary screen keeps
        # its native origin in Qt (taskbar_utils.physical_to_logical), so its rects convert around it.
        x_origin = 0.0 if tray_rect else float(full_geom.left())
        step_boundary = None
        beside_toolbars = False
        if tray_rect:
            # Normal taskbar: hug the tray's left edge, but floor the gap so the widget never abuts
            # the show-hidden-icons "^" chevron and steals its clicks (#161 pt1).
            right_boundary = round(tray_rect[0] / dpi_scale)
            offset = max(offset, constants.layout.TRAY_EDGE_MIN_GAP_PX)
            # Classic toolbars (Desktop / Links, Win10) between the apps and the tray: hug their left
            # edge instead of drawing over them (#324, best-effort). Always None on Win11. The DEFAULT
            # spot only: a drag's tray_offset_x is measured from the tray (input_handler), so it keeps
            # the tray as its boundary - measured from the toolbars it put the widget a whole toolbar
            # width left of where it was dropped.
            toolbars = taskbar_utils.valid_rect(getattr(taskbar_info, "toolbars_rect", None))
            if (toolbars is not None and toolbars[0] < tray_rect[0]
                    and not user_placed_horizontal_offset(config)):
                right_boundary = round(toolbars[0] / dpi_scale)
                beside_toolbars = True
        else:
            # A Win11 SECONDARY taskbar (Shell_SecondaryTrayWnd) has no TrayNotifyWnd child, so
            # get_tray_rect() is None. Its clock is shell-drawn (XAML) with no HWND to hug: hug the
            # clock UIA last saw on THIS bar (taskbar_utils.probed_tray_rect - the side-bar path uses
            # it too) when it lies inside the bar, in its right half - a clock with seconds is wider
            # than any fixed reserve (#373) - else reserve an estimate of the clock width off the
            # screen edge (#186).
            reserve = config.get('secondary_clock_reserve_px',
                                 constants.config.defaults.DEFAULT_SECONDARY_CLOCK_RESERVE_PX)
            right_boundary = (full_geom.right() + 1) - reserve
            clock_left = self._probed_clock_left(taskbar_info, x_origin, dpi_scale)
            if clock_left is not None:
                right_boundary = clock_left
                offset = max(offset, constants.layout.TRAY_EDGE_MIN_GAP_PX)
            # A Widgets/weather button in the bar's right half belongs to the tray end even when the
            # reserve under-estimates the clock and the button reaches past right_boundary: step left
            # of it all the same, instead of sitting on both (#373).
            span = widgets_button_span_x(taskbar_info, dpi_scale, x_origin)
            bar_mid = full_geom.left() + (full_geom.width() / 2.0)
            if span is not None and (span[0] + span[1]) / 2.0 > bar_mid:
                step_boundary = max(float(right_boundary), span[1])

        # left_boundary is the right edge of the task list/app-icons region when available.
        tasklist_rect = taskbar_info.tasklist_rect
        # Around the screen's Qt origin (#373): x / scale only on the primary.
        left_boundary = (round(taskbar_utils.physical_to_logical(tasklist_rect[2], full_geom.left(), dpi_scale))
                         if tasklist_rect else full_geom.left())

        x = round(right_boundary - widget_width - offset)

        # The Win11 Widgets/weather button beside the tray (a LEFT-aligned bar puts it there; a centred
        # bar keeps it at the far left, where this never applies) belongs to the tray END, as on a side
        # bar (side_bar_geometry): the DEFAULT spot sits left of it, WIDGETS_BUTTON_MIN_GAP_PX clear,
        # instead of on its right half with the arrows touching the weather text (rc.3 VM 2026-10-29).
        # A position the user chose (a drag's tray_offset_x) is never overridden: the user is free to
        # sit in the gap, overlap the button or move it (#200/#24), and gets the one-time #200 nudge
        # (main.py) when it covers the weather. The button only resizes when the weather text does, so
        # the widget follows it the way it follows a tray that gains an icon.
        # widgets_step=False: the #24 yield found the app buttons reaching that spot while the tray spot
        # is still clear (a left-aligned bar full up to the Widgets button) AND that tray spot clears
        # the weather text/icon (#466) - it stays by the tray instead of hiding (AppOverlapYield's
        # retreat). Otherwise the yield hides it, as on any full bar.
        # Also on a bar with no tray rect (a Win11 secondary taskbar, #373 - @emgeka's analysis): the
        # tray_rect condition here skipped the step on every Shell_SecondaryTrayWnd, so a widget by
        # its clock sat on a weather button beside it.
        if widgets_step and not user_placed_horizontal_offset(config):
            x = self._clear_of_widgets_button(
                taskbar_info, x, widget_width,
                right_boundary if step_boundary is None else step_boundary, dpi_scale,
                full_geom.left(), x_origin)

        # Safety check: don't overlap with app icons on left. Beside the toolbars the task list runs up
        # to them, so this snap would push the widget straight back onto them (#324): keep the spot.
        if x < left_boundary and not beside_toolbars:
            logger.warning("Calculated position overlaps app icons; snapping to safe zone.")
            x = round(left_boundary + constants.layout.DEFAULT_PADDING)

        return x, y

    @staticmethod
    def _probed_clock_left(taskbar_info: Any, x_origin: float, dpi_scale: float) -> Optional[float]:
        """The logical left edge of the clock UIA last saw on this TOP/BOTTOM bar, or None. Only a
        rect inside the bar's current window rect and in its right half counts, so a rect probed on
        an older layout of the same HWND (or anything that is not the clock) is never hugged - the
        horizontal twin of _secondary_side_clock_top."""
        try:
            probed = taskbar_utils.valid_rect(
                taskbar_utils.probed_tray_rect(getattr(taskbar_info, "hwnd", None)))
        except Exception:
            probed = None
        rect = taskbar_utils.valid_rect(getattr(taskbar_info, "rect", None))
        if probed is None or rect is None:
            return None
        inside = (probed[0] >= rect[0] and probed[2] <= rect[2]
                  and probed[1] >= rect[1] and probed[3] <= rect[3])
        if not inside or probed[0] <= (rect[0] + rect[2]) / 2.0:
            return None
        return taskbar_utils.physical_to_logical(probed[0], x_origin, dpi_scale)

    @staticmethod
    def _clear_of_widgets_button(taskbar_info: Any, x: int, widget_width: int, right_boundary: float,
                                 dpi_scale: float, screen_left: int, x_origin: float = 0.0) -> int:
        """``x`` moved left of the Widgets button when the button lies between the widget's default
        spot and the tray and the widget would cover it or come within WIDGETS_BUTTON_MIN_GAP_PX of
        it; else ``x`` unchanged (also when the spot left of it would leave the screen). ``x_origin``:
        the screen's Qt x origin the button's physical rect converts around (0 on the primary)."""
        span = widgets_button_span_x(taskbar_info, dpi_scale, x_origin)
        if span is None:
            return x
        w_left, w_right = span
        gap = constants.layout.WIDGETS_BUTTON_MIN_GAP_PX
        # Tray side only: the button ends at (or before) the tray boundary. One logical px of slack
        # absorbs fractional-DPI rounding of the two rects.
        if not (w_left < right_boundary and w_right <= right_boundary + 1):
            return x
        if x >= w_right + gap or x + widget_width + gap <= w_left:
            return x
        new_x = math.floor(w_left - gap - widget_width)
        if new_x < screen_left:
            return x
        return new_x

    @staticmethod
    def _clamp_into_strip(y: int, widget_height: int, strip_top: float, strip_height: float,
                          edge: constants.TaskbarEdge) -> int:
        """Keep a horizontal-taskbar widget inside its strip, top AND bottom edge (#322).

        ScreenUtils.validate_position only keeps the widget on the SCREEN: an over-tall widget
        centred on a TOP bar got a negative y, was pushed down to the screen top, and every pixel of
        overflow landed on the desktop. Layout now sizes the widget to the strip, so this is the
        backstop: inside the strip when it fits; when it can't fit, flush with the screen edge the
        bar sits on, so overflow is at least bounded by the screen rather than centred off it.
        """
        top = math.ceil(strip_top)
        bottom = math.floor(strip_top + strip_height)   # exclusive
        if widget_height <= bottom - top:
            return max(top, min(y, bottom - widget_height))
        return top if edge == constants.taskbar.edge.TOP else bottom - widget_height

    @staticmethod
    def _centre_in_strip(widget_width: int, x_origin: float, strip_width: float) -> int:
        """x of a side-bar widget centred in its strip.

        No clamp is needed for a fractional-DPI strip (38.4 px at 125%): when the widget fits the
        whole pixels [ceil(x0), floor(x0 + strip)] - layout floors the width so it always does - the
        centre lies strictly within half a pixel of that span's centre, so rounding it can never move
        an edge outside the span (test_side_taskbar_compact checks this exhaustively)."""
        return round(x_origin + (strip_width - widget_width) / 2.0)

    def _calculate_vertical_position(self, taskbar_info: TaskbarInfo, widget_size: Tuple[int, int],
                                     config: Dict[str, Any], dpi_scale: float,
                                     side_placement: Optional[SidePlacement] = None) -> Tuple[int, int]:
        """
        Calculate position for vertical (left/right) taskbar.
        
        Returns:
            (x, y) tuple with calculated position
            
        For vertical taskbars:
        - X position: centered horizontally in the taskbar gap
        - Y position: aligned to bottom edge (near system tray)
        """
        widget_width, widget_height = widget_size
        
        # Use screen available geometry to find the TRUE visible taskbar region (Fixes #104/PR #110)
        screen = taskbar_info.get_screen()
        full_geom = screen.geometry()
        avail_geom = screen.availableGeometry()
        if not isinstance(avail_geom, QRect):
            avail_geom = full_geom
        
        edge = taskbar_info.get_edge_position()

        # The visible strip: work-area inset capped by the taskbar window (the window when there is no
        # inset - auto-hide / #221), anchored to the STABLE screen edge, never rect[0], which slides
        # while an auto-hide bar animates (#135). Same strip the layout sizes the width from.
        x_origin, visible_tb_width = vertical_taskbar_strip(taskbar_info, edge, dpi_scale)
        x = self._centre_in_strip(widget_width, x_origin, visible_tb_width)
        
        offset_y = config.get('tray_offset_y', constants.config.defaults.DEFAULT_TRAY_OFFSET_Y)

        # A native Win11 side bar (no ToolbarWindow32): the Phase B rules - the automatic placement
        # unless the user dragged it, and either way clamped to the bar (so a stale offset saved on
        # another layout can't park it on the Widgets button or off the bar).
        geo = side_bar_geometry(taskbar_info, dpi_scale)
        if geo is not None:
            y_min, y_max = side_bar_y_limits(geo, widget_height)
            if user_placed_side_offset(config):
                y = round(geo.tray_top - widget_height - offset_y)
            elif (side_placement is not None and side_placement.mode in ("top", "tray_no_room")
                  and side_placement.y is not None):
                y = side_placement.y
            else:
                y = y_max                       # tray end, #161 gap
            return x, max(y_min, min(y, y_max))

        # Calculate Y: align to bottom (system tray side) with offset.
        tray_rect = taskbar_info.get_tray_rect()
        bottom_boundary = round(tray_rect[1] / dpi_scale) if tray_rect else (full_geom.bottom() + 1)
        # Classic toolbars above the tray on a Win10 side bar (#324, best-effort): sit above them -
        # the default spot only; a drag's tray_offset_y is measured from the tray (input_handler).
        toolbars = taskbar_utils.valid_rect(getattr(taskbar_info, "toolbars_rect", None))
        if (tray_rect and toolbars is not None and toolbars[1] < tray_rect[1]
                and not user_placed_side_offset(config)):
            bottom_boundary = round(toolbars[1] / dpi_scale)

        y = round(bottom_boundary - widget_height - offset_y)

        # Safety check: avoid overlapping top-side icons on vertical taskbars.
        tasklist_rect = taskbar_info.tasklist_rect
        top_boundary = (round(taskbar_utils.physical_to_logical(tasklist_rect[3], full_geom.top(), dpi_scale))
                        if tasklist_rect else full_geom.top())
        if y < top_boundary:
            logger.warning("Calculated position overlaps taskbar icons; snapping to safe zone.")
            y = round(top_boundary + constants.layout.DEFAULT_PADDING)
        
        return x, y

    def _get_safe_fallback_position(self, widget_size: Tuple[int, int]) -> ScreenPosition:
        """Provides a default fallback position (bottom-right of primary screen)."""
        try:
            primary_screen: Optional[QScreen] = QApplication.primaryScreen()
            if not primary_screen:
                return ScreenPosition(0, 0)

            screen_rect: QRect = primary_screen.availableGeometry()
            widget_width, widget_height = widget_size
            ui_widget = getattr(constants.ui, 'widget', None)
            margin_px = ui_widget.SCREEN_EDGE_MARGIN_PX if ui_widget else 10

            fallback_x = screen_rect.right() - widget_width - margin_px
            fallback_y = screen_rect.bottom() - widget_height - margin_px

            return ScreenPosition(
                max(screen_rect.left(), fallback_x),
                max(screen_rect.top(), fallback_y)
            )
        except Exception:
            return ScreenPosition(0, 0)

    def calculate_free_float_default_position(self, screen: QScreen,
                                              widget_size: Tuple[int, int]) -> ScreenPosition:
        """Default position for a free-floating widget on a taskbar-less display (#188): bottom-right of
        that screen's available geometry, inset by the edge margin. Mirrors `_get_safe_fallback_position`
        but targets the given screen instead of primary."""
        try:
            screen_rect: QRect = screen.availableGeometry()
            widget_width, widget_height = widget_size
            ui_widget = getattr(constants.ui, 'widget', None)
            margin_px = ui_widget.SCREEN_EDGE_MARGIN_PX if ui_widget else 10
            x = screen_rect.right() - widget_width - margin_px
            y = screen_rect.bottom() - widget_height - margin_px
            return ScreenPosition(max(screen_rect.left(), x), max(screen_rect.top(), y))
        except Exception:
            return self._get_safe_fallback_position(widget_size)

    def constrain_drag_position(self, desired_pos: QPoint, taskbar_info: TaskbarInfo, widget_size_q: QSize) -> Optional[QPoint]:
        """Constrains a desired widget position during dragging to the 'safe zone'."""
        try:
            screen = taskbar_info.get_screen()
            if not screen:
                return None

            widget_width, widget_height = widget_size_q.width(), widget_size_q.height()
            edge = taskbar_info.get_edge_position()
            dpi_scale = self.placement_scale(taskbar_info, screen)   # #695: as the placement

            if edge in (constants.taskbar.edge.BOTTOM, constants.taskbar.edge.TOP):
                # Horizontal Constraint - center on visible taskbar area
                # Same strip as the auto-placement (#322), so a drag can't park it off the bar either.
                vis_top, vis_h = horizontal_taskbar_strip(taskbar_info, edge, dpi_scale)
                fixed_y = self._clamp_into_strip(round(vis_top + (vis_h - widget_height) / 2.0),
                                                 widget_height, vis_top, vis_h, edge)
                
                # Keep the same tray-side gap as the auto-placement, so a user can't drag the widget
                # flush against the "^" chevron (#161 pt1).
                right_boundary = (round(taskbar_info.get_tray_rect()[0] / dpi_scale) - widget_width - constants.layout.TRAY_EDGE_MIN_GAP_PX) if taskbar_info.get_tray_rect() else (screen.geometry().right() - widget_width)
                left_boundary = (round(taskbar_utils.physical_to_logical(taskbar_info.tasklist_rect[2], screen.geometry().left(), dpi_scale)) + constants.layout.DEFAULT_PADDING) if taskbar_info.tasklist_rect else screen.geometry().left()
                
                constrained_x = max(left_boundary, min(desired_pos.x(), right_boundary))
                return QPoint(constrained_x, fixed_y)

            elif edge in (constants.taskbar.edge.LEFT, constants.taskbar.edge.RIGHT):
                # Vertical Constraint - the same strip as the auto-placement and the width.
                strip_x, strip_w = vertical_taskbar_strip(taskbar_info, edge, dpi_scale)
                fixed_x = self._centre_in_strip(widget_width, strip_x, strip_w)

                # Native Win11 side bar: from below the Widgets button (or the bar top) to the tray
                # top minus the #161 gap - the same limits the placement clamps to.
                geo = side_bar_geometry(taskbar_info, dpi_scale)
                if geo is not None:
                    y_min, y_max = side_bar_y_limits(geo, widget_height)
                    return QPoint(fixed_x, max(y_min, min(desired_pos.y(), y_max)))

                # Keep within the safe zone, but allow bottom-alignment as calculated choice
                bottom_boundary = (round(taskbar_info.get_tray_rect()[1] / dpi_scale) - widget_height - constants.layout.DEFAULT_PADDING) if taskbar_info.get_tray_rect() else (screen.geometry().bottom() - widget_height)
                top_boundary = (round(taskbar_utils.physical_to_logical(taskbar_info.tasklist_rect[3], screen.geometry().top(), dpi_scale)) + constants.layout.DEFAULT_PADDING) if taskbar_info.tasklist_rect else screen.geometry().top()
                
                constrained_y = max(top_boundary, min(desired_pos.y(), bottom_boundary))
                return QPoint(fixed_x, constrained_y)
            
            return desired_pos

        except Exception as e:
            logger.error("Error dragging constraint: %s", e, exc_info=True)
            return None


class _TaggedLogger(logging.LoggerAdapter):
    """Prefixes each message with ``[<tag>]`` (see PositionManager._logger)."""

    def process(self, msg, kwargs):
        return "[%s] %s" % (self.extra["tag"], msg), kwargs


class PositionManager(QObject):
    """
    Orchestrates all positioning logic, including calculation, application,
    and active monitoring of system changes.
    """

    # The logger every method writes to. An instance created with a ``log_tag`` (the "Show on all
    # taskbars" mirrors, #229) gets an adapter that prefixes its lines, so a support bundle tells
    # which window was buried / re-seated / re-docked. Untagged (the main widget): this module logger.
    _logger: Any = logger

    def __init__(self, window_state: WindowState, parent: Optional[QObject] = None,
                 log_tag: str = "", side_watcher_enabled: bool = True, *,
                 app_yield_enabled: bool = True, app_yield_copy: bool = False) -> None:
        """``app_yield_enabled=False``: no #24 app-button yield (it then never probes and never hides
        anything). ``app_yield_copy=True``: a "Show on all taskbars" copy's manager (#229, rc.5 #373) -
        the yield judges the copy's own taskbar with background probes (never the one-taskbar slot),
        shows no first-yield notice and keeps no drop baseline (a copy is never dragged)."""
        super().__init__(parent)
        self._state = window_state
        if log_tag:
            self._logger = _TaggedLogger(logger, {"tag": log_tag})
        # The side-taskbar watcher (#406: a WinEvent hook thread + UIA probes that keep a native side
        # bar's placement right as apps come and go) is for the MAIN widget only. A "Show on all
        # taskbars" mirror (#229) passes False: one hook thread per mirror, re-created on every
        # rebuild, is not worth it in v1 - a mirror on a secondary side bar keeps the static placement.
        self._side_watcher_enabled: bool = bool(side_watcher_enabled)
        self._calculator = PositionCalculator()
        
        # Internal State
        self._last_tray_rect: Optional[Tuple[int, int, int, int]] = None
        # The last rect _apply_geometry moved to - kept for diagnostics and the reset paths only: since
        # #570 the "skip the move" test uses the widget's ACTUAL position, never this.
        self._last_applied_geometry: Optional[QRect] = None
        self._taskbar_lost_count: int = 0
        # Free-float (#188): set by refresh_float_state() when the preferred monitor is a taskbar-less
        # display we should float on instead of docking to the primary taskbar.
        self._free_float_active: bool = False
        self._free_float_screen: Optional[QScreen] = None
        # Re-seat backoff state (see reseat_above_taskbar): consecutive acted re-seats grow
        # the delay; steady-state health retires the escalation between episodes.
        self._reseat_attempts: int = 0
        self._last_reseat_ts: float = 0.0
        self._first_recovery_logged: bool = False
        # rc.2 W8: when the widget last docked (owner set) or saw the tray rect change, and when the
        # INFO recovery line was logged - see _log_recovery / note_layout_settle. 0.0 = never.
        self._layout_settle_ts: float = 0.0
        self._recovery_info_ts: float = 0.0
        self._last_seen_tray: Optional[tuple] = None
        self._last_dock_owner: int = 0   # taskbar HWND of the last dock that started a settle window
        self._owner_set_to: int = 0      # taskbar HWND _ensure_taskbar_owner last set as the owner
        # The owner was put back on the HIDDEN widget (restore_owner_while_hidden): that re-dock had
        # no HWND_TOPMOST seat, settle or pin re-place - the next ensure_topmost on a visible widget
        # owes them, though it finds the owner already set.
        self._seat_owed: bool = False
        # (widget band, taskbar band) at the first refused owner set of the current episode (None: no
        # refusal since the last dock). Logged once per episode, whatever GetWindowBand reads later.
        self._owner_refused: Optional[tuple] = None
        # Refused owner sets in a row with the bar in the desktop band and the widget above it, the
        # escapes from that state tried this session, and whether one is queued (_escape_raised_band).
        self._owner_stuck_refusals: int = 0
        self._band_escapes: int = 0
        self._band_escape_pending: bool = False
        self._band_escapes_spent_logged: bool = False
        # Start of the current continuous on-top stretch (is_buried_behind_taskbar);
        # None while we have not verified we are on top. Gates backoff retirement.
        self._on_top_since: Optional[float] = None
        self._last_on_top_ts: float = 0.0   # last verified on-top check (gap detection)
        # (reason, backoff window) of the last DEBUG-logged deferral - one line per window.
        self._deferral_logged: Optional[tuple] = None
        # Raised taskbar band (Start / Task View), see _taskbar_band_raised.
        self._band_raised_since: Optional[float] = None
        self._band_raised_last_ts: float = 0.0
        self._band_fallback_logged: bool = False
        # Last time the burial check saw the taskbar raised; a re-seat soon after it drops
        # back is free (no backoff). 0.0 = no pending band return.
        self._band_return_pending_ts: float = 0.0
        # Fight window (see _BURIAL_FIGHT_WINDOW_S): when we last actually re-seated (charged or
        # free), and whether the current burial was classified as fresh - decided ONCE, on its
        # first re-seat attempt, so a burial we sit out in a backoff window stays a fight.
        # None = no burial classified since our last re-seat / the last verified on-top check.
        self._last_acted_reseat_ts: float = 0.0
        self._burial_fresh: Optional[bool] = None
        # Times of the last free (fresh) re-seats, and the rate cap they can trip - which holds
        # until the healthy on-top stretch (or an explorer restart) resets the backoff state.
        self._fresh_reseat_times: Deque[float] = deque(maxlen=_BURIAL_FRESH_RATE_MAX)
        self._fresh_rate_capped: bool = False
        # (hwnd, class) of the foreground window at our last acted re-seat (seeded by the first
        # verified on-top check, kept across reset_reseat_state; a failed read never replaces it).
        # A burial found after the foreground moved to / from the taskbar or the desktop (Show
        # desktop) is re-seated at once, uncharged - see _shell_foreground_switch. After such a
        # re-seat, up to _SHOW_DESKTOP_GRACE_REBURIALS more burials within _SHOW_DESKTOP_GRACE_S
        # are free too (one click can bury it twice with the foreground already settled).
        self._reseat_foreground: Optional[Tuple[int, str]] = None
        self._switch_grace_ts: float = 0.0
        self._switch_grace_left: int = 0
        # One INFO line per burial episode when SetWindowPos refuses the neighbour (Win10).
        self._access_denied_logged: bool = False
        # One INFO line per stretch of a not-ready tray rect (see _tray_rect_ready).
        self._tray_not_ready_logged: bool = False
        # No taskbar at all (Explorer restarting, rc.2 W5) - see holding_for_taskbar.
        self._had_real_taskbar: bool = False
        self._taskbar_absent_since: Optional[float] = None
        self._taskbar_hold_expired_logged: bool = False
        # Last good tray rect per (monitor, edge), as offsets from the taskbar's right/bottom.
        self._last_good_tray: Dict[tuple, Tuple[int, int, int, int]] = {}
        # Side-bar automatic placement (Phase B). Decided at startup, on a dock change (edge /
        # thickness / DPI / Small, or the widget's height), on Reset position and on an icon-alignment
        # flip; as buttons come and go it changes ONLY when they really reach the widget (the side-bar
        # watcher's re-check, rc.2 W1) - never just because an app opened (#200 jitter). "Provisional" while
        # the UIA layout probe is still in flight: decided from the classic HWND rect, re-decided
        # once when the probe lands.
        self._side_placement: Optional[SidePlacement] = None
        self._side_placement_key: Optional[tuple] = None
        self._side_placement_provisional: bool = False
        self._side_placement_source: Optional[str] = None   # "uia" / "hwnd" / None - what it used
        # Called once per decision that ends in "tray_no_room" (the widget shows the one-time heads-up).
        self.on_side_no_room: Optional[Callable[[], None]] = None
        # Runtime re-check requested by the side-bar watcher ("full" after an alignment flip, else
        # "collision"), applied on the next reposition from the watcher's fresh UIA probe.
        self._side_recheck: Optional[str] = None
        # The app span (top, bottom) the current decision was taken from: a re-check that finds the
        # same span changes nothing (rc.2 M2 - a no-room widget "collides" with it every time).
        self._side_decided_span: Optional[tuple] = None
        # Polls for the startup probe after a provisional decision, so the UIA re-decision lands
        # within ~50 ms instead of on the next 1 s tick (rc.2 L1).
        self._provisional_timer = QTimer(self)
        self._provisional_timer.setSingleShot(True)
        self._provisional_timer.setInterval(constants.timeouts.SIDE_BAR_PROBE_POLL_MS)
        self._provisional_timer.timeout.connect(self._on_provisional_poll)
        # Keeps the placement right as apps come and go and the alignment flips (rc.2 W1/W2). Only
        # ever attached to a native side bar.
        from netspeedtray.core.side_bar_watcher import SideBarWatcher
        self._side_watcher = SideBarWatcher(self._side_watch_context, self._apply_side_recheck, parent=self)
        # #24: on a native horizontal Win11 bar the widget steps aside (hides) while the app buttons
        # reach it - it never moves for them (#200). The widget wires both callbacks.
        self.on_app_yield_changed: Optional[Callable[[], None]] = None
        self.on_app_yield_first: Optional[Callable[[], None]] = None
        # Persists config updates the yield makes (the "dropped on the buttons" offset, rc.2 H2).
        self.on_app_yield_persist: Optional[Callable[[Dict[str, Any]], None]] = None
        self._app_overlap_info: Optional[TaskbarInfo] = None
        # #373: the tray-less TOP/BOTTOM bar (HWND, dock signature) whose layout was last requested in
        # the background, and when (_refresh_trayless_bar_layout).
        self._trayless_probe_key: Optional[tuple] = None
        self._trayless_probe_at: float = 0.0
        # The left-anchor pin (the reworked PR): the bar whose Widgets box the pin last requested a
        # probe for, and when (_refresh_left_anchor_layout - same shape as the tray-less refresh).
        self._left_anchor_probe_key: Optional[tuple] = None
        self._left_anchor_probe_at: float = 0.0
        # Taskbar HWNDs whose one-shot 250 ms first-sight layout wait already ran, so a bar whose
        # probe keeps failing retries in the background without stalling the UI every 30 s.
        self._left_anchor_waited_hwnds: set[int] = set()
        # Cached left-anchored state from the last placement (_apply_geometry), so paintEvent does
        # not re-read the taskbar alignment registry or tray rect on every repaint.
        self._left_anchored: bool = False
        # The last GOOD anchor the pin computed for a bar: (the bar SCREEN's device name, base x in
        # logical px, the taskbar's DPI scale, the screen geometry it was read at) - kept while the
        # Widgets button is enabled but its span is still unknown (an Explorer restart, or a
        # re-probe on the same screen: the probe is pending). In memory only - it covers a restart
        # or a re-probe within this run, not a fresh app start, which has nothing cached and falls
        # back to the bar edge until its first probe answers (round-4 review). _left_anchor_base_x
        # keeps this anchor instead of falling back to the bar's left edge, which would sit the
        # widget on the weather button until the probe lands. Keyed by SCREEN, not the taskbar HWND
        # (PR #604 third-round review): an Explorer restart's fresh HWND is exactly when the anchor
        # is needed, and a HWND key lost it - the screen keeps it across the restart. Stored with
        # the scale and geometry it was read at: a DPI or geometry change (see
        # _left_anchor_last_good_get) invalidates the stored logical x.
        # (screen name, anchor x, (the taskbar's scale, the scale the x was converted with), geometry)
        self._left_anchor_last_good: Optional[
            Tuple[str, int, Tuple[float, float], Tuple[int, int, int, int]]] = None
        # The Widgets re-enable (widgets_toggle_generation's on_at) the primary's follow-up probe ran for.
        self._primary_interim_probe_for: Optional[float] = None
        from netspeedtray.core.app_overlap_yield import AppOverlapYield
        self._app_yield_copy: bool = bool(app_yield_copy)
        self._app_yield = AppOverlapYield(self._app_overlap_context, self._app_yield_changed,
                                          None if self._app_yield_copy else self._app_yield_first,
                                          parent=self,
                                          on_persist_drop=None if self._app_yield_copy else self._persist_app_drop,
                                          enabled=app_yield_enabled,
                                          background_probes=self._app_yield_copy,
                                          log_tag=log_tag)
        # Lock position keeps a DOCKED widget at a fixed spot (2.3, #647): the spot is recorded once per
        # screen layout (_lock_key) when the lock is on, and placement uses it instead of the tray-relative
        # formula. Main widget only - a "Show on all taskbars" copy keeps its default spot as before.
        # ``on_lock_persist`` saves the records (the widget wires it to save_config_keys, so an open
        # Settings dialog's preview edits never reach the file with them).
        self._position_lock_enabled: bool = not self._app_yield_copy
        self.on_lock_persist: Optional[Callable[[Dict[str, Any]], None]] = None
        self._lock_fallback_logged: Optional[str] = None   # one log line per fallback reason
        self._lock_startup_checked: bool = False
        # A spot is recorded only from a settled layout (review 4): not in the first seconds after
        # start, a dock or a tray change, not from a provisional side-bar placement, not while a
        # layout probe for the bar is pending or answering from a stand-in Widgets box.
        self._lock_settle_s: float = constants.timeouts.LOCK_RECORD_SETTLE_MS / 1000.0
        self._lock_started_at: float = time.monotonic()
        self._lock_wait_logged: Optional[str] = None

        # Timers
        self._tray_watcher_timer = QTimer(self)
        self._tray_watcher_timer.timeout.connect(self._check_for_tray_changes)
        
        self._logger.debug("Core PositionManager initialized.")

    def start_monitoring(self) -> None:
        """Starts the periodic tray watcher."""
        if not self._tray_watcher_timer.isActive():
            self._tray_watcher_timer.start(10000) # Check every 10s
            self._logger.debug("PositionManager monitoring started.")

    def stop_monitoring(self) -> None:
        """Stops the periodic tray watcher."""
        self._tray_watcher_timer.stop()
        self._logger.debug("PositionManager monitoring stopped.")

    def is_floating(self) -> bool:
        """True when the widget should ignore taskbar docking - either the user's Free Move, or the
        runtime free-float mode active when the preferred monitor has no taskbar of its own (#188)."""
        return bool(self._state.config.get('free_move', False)) or self._free_float_active

    def is_free_float_active(self) -> bool:
        """True only when the runtime free-float mode is live (preferred monitor has no taskbar of its
        own, #188). Unlike is_floating() this excludes plain Free Move, so callers that need to protect
        the off-taskbar float specifically - e.g. not hiding it for a fullscreen app on another monitor -
        don't also change docked Free-Move behavior."""
        return self._free_float_active

    def refresh_float_state(self) -> Optional[QScreen]:
        """Re-evaluate whether the preferred monitor is a taskbar-less display to free-float on. Sets
        `_free_float_active` / `_free_float_screen` and returns the target screen (or None). Cheap;
        called each reposition. Honors the `free_float` opt-out."""
        screen: Optional[QScreen] = None
        if self._state.config.get('free_float', True):
            preferred = self._state.config.get('preferred_monitor')
            screen = taskbar_utils.get_free_float_screen(preferred)
        self._free_float_screen = screen
        self._free_float_active = screen is not None
        return screen

    @pyqtSlot()
    def update_position(self, fresh_taskbar_info: Optional[TaskbarInfo] = None,
                        _float_refreshed: bool = False) -> None:
        """
        Main entry point to update the widget's position.
        Uses fresh taskbar info if provided, otherwise fetches it - honoring
        the `preferred_monitor` setting (#72) when present. `_float_refreshed` lets the ~1s refresh
        loop (which already called refresh_float_state() for its visibility check) skip the duplicate
        taskbar enumeration here (#188).
        """
        try:
            if fresh_taskbar_info:
                self._state.taskbar_info = fresh_taskbar_info
            else:
                preferred = self._state.config.get('preferred_monitor')
                self._state.taskbar_info = get_taskbar_info(preferred_screen_name=preferred)

            # #188: is the preferred monitor a taskbar-less display we should float on?
            if not _float_refreshed:
                self.refresh_float_state()
            if self.is_floating():
                # Free Move / free-float: nothing docked to watch - unhook (L5). Turning it off
                # re-attaches through the next side-bar placement.
                self._side_watcher.detach()

            # A saved (dragged) position wins in both free-move and free-float.
            if self._apply_saved_position():
                return

            # No saved position + a taskbar-less preferred display -> default-place on that display.
            if self._free_float_active and self._apply_free_float_position():
                return

            # No taskbar at all while Explorer restarts: keep the last position (the widget hides
            # meanwhile) instead of moving to the off-bar fallback spot (rc.2 W5).
            if self.holding_for_taskbar(self._state.taskbar_info):
                return

            # Left-anchor pin: keep the docked bar's Widgets/weather box current so the anchor
            # re-derives from the current button rect (a placement pass re-runs below either way).
            # Before the lock: Lock position only stops drags for a pinned widget, and the pin
            # outranks the locked spot in _apply_geometry, so its anchor must stay current.
            self._refresh_left_anchor_layout(self._state.taskbar_info)

            tray_ready = self._tray_rect_ready()
            # Lock position (#647): the recorded spot, never the tray-relative one - a tray icon that
            # comes or goes no longer slides a locked widget. Falls through when it does not apply.
            if self._apply_locked_position(tray_ready):
                return

            # A just-restarted taskbar reports a degenerate tray rect for seconds (live: the
            # TrayNotifyWnd sat at (0,1032,0,1032) for ~11 s until TaskbarCreated); computing
            # from it snaps the widget to the far left, over the Widgets button. Place it on the
            # new taskbar from the last good tray geometry instead.
            if not tray_ready:
                self._apply_position_with_substitute_tray()
                return

            if self._apply_calculated_position():
                pass # success
            else:
                self._logger.warning("Failed to calculate position.")
        except Exception as e:
            self._logger.error("Error updating position: %s", e, exc_info=True)

    def holding_for_taskbar(self, info: Any) -> bool:
        """
        True while a DOCKED widget that has had a real taskbar sees none at all (``hwnd == 0``, the
        fallback TaskbarInfo get_taskbar_info returns while Explorer restarts) - for at most
        TASKBAR_ABSENT_HOLD_MS. Callers then keep the last position and the widget hides, instead
        of floating at the screen-fallback spot for the ~2 s until the new taskbar exists (rc.2 W5).

        False with a real taskbar (which it records), before any real taskbar was ever seen (a
        start with no shell keeps the old fallback), for Free Move / free-float (nothing docked),
        and once the hold has run out (the old behaviour; logged once per absence). The "tray rect
        not ready" stretch after the new taskbar appears is #419's (_tray_rect_ready), not this.
        """
        hwnd = getattr(info, "hwnd", 0) if info is not None else 0
        if hwnd:
            if self._taskbar_absent_since is not None:
                self._logger.info("Taskbar is back after %.1fs.", time.monotonic() - self._taskbar_absent_since)
            self._had_real_taskbar = True
            self._taskbar_absent_since = None
            self._taskbar_hold_expired_logged = False
            return False
        if not self._had_real_taskbar or self.is_floating():
            return False
        now = time.monotonic()
        if self._taskbar_absent_since is None:
            self._taskbar_absent_since = now
            self._logger.info("No taskbar found (Explorer restarting?) - hiding the widget at its last "
                        "position for up to %.0fs.", constants.timeouts.TASKBAR_ABSENT_HOLD_MS / 1000.0)
        if (now - self._taskbar_absent_since) * 1000.0 < constants.timeouts.TASKBAR_ABSENT_HOLD_MS:
            return True
        if not self._taskbar_hold_expired_logged:
            self._taskbar_hold_expired_logged = True
            self._logger.warning("Still no taskbar after %.0fs - showing the widget at the fallback position.",
                           now - self._taskbar_absent_since)
        return False

    @staticmethod
    def _tray_memory_key(info: Any) -> Optional[tuple]:
        """(monitor, edge) the remembered tray geometry belongs to; None if it can't be told."""
        try:
            return (str(info.get_screen().name()), info.get_edge_position())
        except Exception:
            return None

    def _remember_tray(self, info: Any, tray: Tuple[int, int, int, int]) -> None:
        """Store a good tray rect as offsets from its taskbar's right/bottom edges (the tray
        hugs that corner on every edge), so it can be re-applied to a new taskbar rect."""
        key = self._tray_memory_key(info)
        if key is None or not info.hwnd:
            return
        tb_right, tb_bottom = int(info.rect[2]), int(info.rect[3])
        self._last_good_tray[key] = (tb_right - int(tray[0]), tb_bottom - int(tray[1]),
                                     tb_right - int(tray[2]), tb_bottom - int(tray[3]))

    def _apply_position_with_substitute_tray(self) -> None:
        """
        The tray rect is not ready: position on the CURRENT taskbar as if its tray had the last
        good geometry seen on this monitor + edge. With nothing remembered (the very first
        launch met a not-ready rect), use the "no tray" estimate the secondary-taskbar path
        uses (screen edge minus a clock-width reserve).
        """
        info = self._state.taskbar_info
        offsets = self._last_good_tray.get(self._tray_memory_key(info))
        tray = None
        if offsets is not None:
            tb_right, tb_bottom = int(info.rect[2]), int(info.rect[3])
            tray = (tb_right - offsets[0], tb_bottom - offsets[1],
                    tb_right - offsets[2], tb_bottom - offsets[3])
        widget = self._state.widget
        size = (widget.width(), widget.height())
        if size[0] <= 0:
            return
        pos = self._calculator.calculate_position(_TrayOverride(info, tray), size, self._state.config,
                                                  widgets_step=not self._app_yield.retreated)
        if pos:
            self._apply_geometry(pos.x, pos.y)

    def _tray_rect_ready(self) -> bool:
        """
        False while the docked taskbar's tray rect exists but cannot be real: zero width or
        height, or not touching the taskbar at all - what a taskbar mid-(re)creation reports
        after an Explorer restart. No tray rect at all (a Win11 secondary taskbar, the fallback
        taskbar) is a known layout with its own estimate, so it counts as ready. A ready rect
        is remembered for the next not-ready stretch. Logs once per not-ready stretch.
        """
        info = self._state.taskbar_info
        ready = True
        tray = None
        try:
            tray = info.get_tray_rect() if info is not None else None
            if tray is not None:
                left, top, right, bottom = (int(v) for v in tray)
                tb_left, tb_top, tb_right, tb_bottom = (int(v) for v in info.rect)
                if right <= left or bottom <= top:
                    ready = False
                elif right <= tb_left or left >= tb_right or bottom <= tb_top or top >= tb_bottom:
                    ready = False
        except Exception:
            ready = True   # can't judge it: keep the old behaviour, never strand the widget
            tray = None
        if ready:
            if tray is not None:
                try:
                    self._remember_tray(info, tray)
                    seen = (int(info.hwnd or 0),) + tuple(int(v) for v in tray)
                    if self._last_seen_tray is not None and seen != self._last_seen_tray:
                        self.note_layout_settle("tray change")   # e.g. a tray icon arrived (W8)
                    self._last_seen_tray = seen
                except Exception:
                    pass
            if self._tray_not_ready_logged:
                self._logger.debug("Taskbar tray area is ready again - repositioning.")
            self._tray_not_ready_logged = False
            return True
        if not self._tray_not_ready_logged:
            self._logger.info("Taskbar tray area not ready yet (rect %s) - placing the widget from the "
                        "last known tray geometry.", tray)
            self._tray_not_ready_logged = True
        return False

    def _apply_free_float_position(self) -> bool:
        """Place the widget at a sensible default on the taskbar-less preferred display (#188). Returns
        False (so the caller falls through to normal docking) if the target screen is gone or the widget
        isn't laid out yet - a later reposition retries with valid dimensions."""
        screen = self._free_float_screen
        if screen is None:
            return False
        widget_width = self._state.widget.width()
        widget_height = self._state.widget.height()
        if widget_width <= 0 or widget_height <= 0:
            return False
        pos = self._calculator.calculate_free_float_default_position(screen, (widget_width, widget_height))
        if pos is None:
            return False
        self._apply_geometry(pos.x, pos.y)
        return True

    def _apply_saved_position(self) -> bool:
        """Applies saved position if 'free_move' is enabled.

        Multi-monitor aware: the saved coordinates are looked up against the
        screen they actually belong to via QApplication.screenAt(), not the
        primary screen's taskbar. If the saved monitor has been disconnected,
        falls through to the calculated position so the widget appears near
        the tray instead of off-screen. Fixes #133.
        """
        if not self.is_floating():
            return False

        saved_x = self._state.config.get('position_x')
        saved_y = self._state.config.get('position_y')

        if not isinstance(saved_x, int) or not isinstance(saved_y, int):
            return False

        widget_width = self._state.widget.width()
        widget_height = self._state.widget.height()
        widget_size = (widget_width, widget_height)

        # Defensive: if the widget hasn't been laid out yet, its width/height
        # report 0. A zero-size widget centered at (saved_x, saved_y) would land
        # in screenAt() lookup at the top-left corner, which could be on a
        # *different* screen than the actual widget will eventually occupy.
        # Fall through to the calculated position; a follow-up update_position()
        # after layout completes will retry with valid dimensions.
        if widget_width <= 0 or widget_height <= 0:
            self._logger.debug(
                "Widget size not yet known (w=%s, h=%s); deferring saved-position restore.",
                widget_width, widget_height,
            )
            return False

        # Use the widget's center to identify which monitor the saved position
        # belongs to. This handles the case where the user drags the widget to
        # a secondary screen - the primary-screen taskbar in self._state would
        # otherwise reject coordinates that are perfectly valid on monitor 2.
        center = QPoint(saved_x + widget_width // 2, saved_y + widget_height // 2)
        screen = QApplication.screenAt(center)

        if screen is None:
            self._logger.info(
                "Saved free-move position (%s,%s) is on a disconnected monitor; "
                "falling back to calculated position.",
                saved_x, saved_y,
            )
            return False

        clamped = ScreenUtils.validate_position(saved_x, saved_y, widget_size, screen)
        if (clamped.x, clamped.y) != (saved_x, saved_y):
            self._logger.info(
                "Clamped saved free-move position (%s,%s) onto screen '%s' -> (%s,%s).",
                saved_x, saved_y, stable_pseudonym(screen.name(), "DISPLAY"), clamped.x, clamped.y,
            )
        else:
            self._logger.info(
                "Restored saved free-move position (%s,%s) on screen '%s'.",
                saved_x, saved_y, stable_pseudonym(screen.name(), "DISPLAY"),
            )
        self._apply_geometry(clamped.x, clamped.y)
        return True

    # --- Lock position (2.3, #647) ----------------------------------------------------------------

    # How many screen layouts keep a recorded spot (oldest dropped first): a laptop that docks to a few
    # monitors, a Remote Desktop resolution - never an unbounded list in the config file.
    _LOCK_MAX_RECORDS = 8

    def placement_scale(self, info: Any) -> float:
        """The scale ``info``'s physical rects convert with wherever they place the widget: the
        taskbar's, or Qt's once the two have stayed out of step (#695, PositionCalculator)."""
        try:
            screen = info.get_screen()
        except Exception:
            screen = None
        return self._calculator.placement_scale(info, screen)

    def _lock_on(self) -> bool:
        """The lock governs placement: main widget, docked (Free Move keeps its own saved spot, and a
        display without a taskbar floats), and ``position_locked`` on."""
        if not self._position_lock_enabled or self.is_floating():
            return False
        return bool(self._state.config.get("position_locked", constants.config.defaults.DEFAULT_POSITION_LOCKED))

    @staticmethod
    def _lock_key(info: Any, scale: Optional[float] = None) -> Optional[str]:
        """The screen layout a recorded spot belongs to: ``edge|WxH|scale|display``. A spot is only
        reused on the layout it was taken on, in the units the placement uses (logical px at that
        scale); a new layout (the bar on another edge, a new resolution or scale) records its own.
        The display is a stable pseudonym of the monitor's name (never the raw name in the config) and
        matters only as a tiebreak (_lock_lookup): Windows renumbers displays after a dock or a driver
        change (review 6). ``scale``: the placement's (placement_scale, #695), else the taskbar's.
        None when it can't be told."""
        try:
            screen = info.get_screen()
            geo = screen.geometry()
            edge = info.get_edge_position()
            dpi = scale if scale else (info.dpi_scale if info.dpi_scale and info.dpi_scale > 0 else 1.0)
            return (f"{getattr(edge, 'value', edge)}|{geo.width()}x{geo.height()}|{float(dpi):.2f}"
                    f"|{stable_pseudonym(screen.name(), 'DISPLAY')}")
        except Exception:
            return None

    def _lock_lookup(self, info: Any) -> Tuple[Optional[str], Optional[Dict[str, int]]]:
        """(the saved key, its spot) for ``info``'s layout: the exact key, else the one spot saved for
        the same edge, size and scale on a display whose name changed (renumbered). (None, None) when
        there is none - or several such spots and no way to tell which."""
        key = self._lock_key(info, self.placement_scale(info))
        if key is None:
            return None, None
        records = self._lock_records()
        if key in records:
            return key, records[key]
        layout = key.rsplit("|", 1)[0] + "|"
        same = [k for k in records if k.startswith(layout)]
        if len(same) == 1:
            return same[0], records[same[0]]
        return None, None

    def _touch_lock(self, info: Any) -> None:
        """The spot for ``info`` was used: make it the most recent (eviction drops the least recently
        USED layout, never the home one first - review 6), under the display's current key."""
        found, rec = self._lock_lookup(info)
        key = self._lock_key(info, self.placement_scale(info))
        if found is None or rec is None or key is None:
            return
        records = self._lock_records()
        if found == key and list(records)[-1] == key:
            return
        records.pop(found, None)
        records[key] = rec
        self._persist_lock_records(records)

    def _lock_records(self) -> Dict[str, Dict[str, int]]:
        """The saved ``locked_positions``, as a fresh dict (malformed entries dropped)."""
        raw = self._state.config.get("locked_positions")
        records: Dict[str, Dict[str, int]] = {}
        if isinstance(raw, Mapping):
            for key, rec in raw.items():
                if (isinstance(key, str) and isinstance(rec, Mapping)
                        and all(isinstance(rec.get(k), int) and not isinstance(rec.get(k), bool)
                                for k in ("x", "y", "w", "h"))):
                    records[key] = {k: int(rec[k]) for k in ("x", "y", "w", "h")}
        return records

    def _persist_lock_records(self, records: Optional[Dict[str, Dict[str, int]]]) -> None:
        value = records or None
        self._state.config["locked_positions"] = value
        if self.on_lock_persist is not None:
            try:
                self.on_lock_persist({"locked_positions": value})
            except Exception as e:
                self._logger.error("Could not save the locked position: %s", e, exc_info=True)

    def lock_setting_saved(self, locked: bool) -> None:
        """``position_locked`` was SAVED (the right-click menu's item, Settings' Save): saved off, drop
        every recorded spot, so turning it on again records where the widget is THEN. Never from the
        live config alone - Settings' preview of "off" must not lose the spot a Cancel brings back
        (review 2: the preview wiped it, and Cancel re-recorded it at the tray, #647 again)."""
        if not self._position_lock_enabled or locked:
            return
        if self._state.config.get("locked_positions"):
            self._logger.info("Lock position is off: the widget follows the tray again.")
            self._lock_fallback_logged = None
            self._persist_lock_records(None)

    def _forget_lock_records_if_saved_unlocked(self) -> None:
        """Once, on the first placement: the config as loaded is the saved state - spots left over with
        the lock saved off (an older run that ended mid-preview) go."""
        if self._lock_startup_checked:
            return
        self._lock_startup_checked = True
        self.lock_setting_saved(bool(self._state.config.get(
            "position_locked", constants.config.defaults.DEFAULT_POSITION_LOCKED)))

    @staticmethod
    def _tray_edge_toward_widget(info: Any, edge: Any,
                                 scale: Optional[float] = None) -> Optional[Tuple[float, int]]:
        """(where the tray END starts, the normal placement's gap to it), logical px - the edge a
        locked widget keeps clear of. A top/bottom bar: the tray's left with TRAY_EDGE_MIN_GAP_PX
        (#161); the Win11 Widgets button is not part of it here - _locked_spot steps a locked widget
        left of the button the way the normal placement does (_clear_of_widgets_button), only when the
        button lies between the widget and the tray. Counting any button left of the tray took the one
        at the far left of a CENTERED bar (the Win11 default) as the tray end, so every locked spot
        stepped aside to a negative x and fell back to the normal placement (2.3.0-alpha.1 VM pass).
        A native side bar: its tray end (``geo.end`` - the tray, or the
        Widgets button beside it) with TRAY_EDGE_MIN_GAP_PX, as side_bar_y_limits; a classic one: the
        tray's top with the default tray_offset_y. None when there is no usable tray rect (a Win11
        secondary bar). ``scale``: the placement's (placement_scale, #695), else the taskbar's."""
        try:
            dpi = scale if scale else (info.dpi_scale if info.dpi_scale and info.dpi_scale > 0 else 1.0)
            side = edge in (constants.taskbar.edge.LEFT, constants.taskbar.edge.RIGHT)
            if side:
                geo = side_bar_geometry(info, dpi)
                if geo is not None:
                    return float(geo.end), constants.layout.TRAY_EDGE_MIN_GAP_PX
            tray = taskbar_utils.valid_rect(info.get_tray_rect())
            if tray is None:
                return None
            # As the normal placement converts it (the tray rect is the primary bar's, at the origin).
            if side:
                return float(round(tray[1] / dpi)), constants.config.defaults.DEFAULT_TRAY_OFFSET_Y
            return float(round(tray[0] / dpi)), max(constants.config.defaults.DEFAULT_TRAY_OFFSET_X,
                                                    constants.layout.TRAY_EDGE_MIN_GAP_PX)
        except Exception:
            return None

    def _locked_spot(self, info: Any, size: Tuple[int, int],
                     normal: ScreenPosition, tray_ready: bool = True) -> Tuple[Optional[ScreenPosition], str]:
        """Where the locked widget goes on ``info``: (position, "ok"), (None, "none") with no spot
        recorded for this layout, or (None, reason) when the recorded spot no longer fits on the bar.

        Only the coordinate ALONG the bar is locked; the one across it is the normal placement's
        (``normal``), so the widget stays centered in the visible strip even when the bar's height
        changes. The tray-side edge is what stays put (right on a top/bottom bar, bottom on a side
        bar), as the normal placement does: a widget that grows (a font, a stat turned on) grows away
        from the tray.

        It never covers the tray: a tray that grows into the spot pushes the widget aside just enough
        to keep the normal placement's gap from the tray's edge, and when the tray shrinks
        it is back on the recorded spot - which this never changes. Not while the tray rect is not
        ready (a restarting taskbar reports nonsense)."""
        _key, rec = self._lock_lookup(info)
        if rec is None:
            return None, "none"
        width, height = size
        try:
            edge = info.get_edge_position()
            geo = info.get_screen().geometry()
        except Exception:
            return None, "the taskbar can't be read"
        scale = self.placement_scale(info)   # #695: as the normal placement converts
        tray = self._tray_edge_toward_widget(info, edge, scale) if tray_ready else None
        tray_edge, gap = tray if tray is not None else (None, 0)
        if edge in (constants.taskbar.edge.BOTTOM, constants.taskbar.edge.TOP):
            x = rec["x"] + rec["w"] - width
            # The tray's whole span counts: a tray that grew past the widget's own left edge still
            # covers it (it runs from tray_edge to the bar's end).
            if tray_edge is not None and x + width > tray_edge - gap:
                x = math.floor(tray_edge - gap - width)     # the tray grew into the spot: step aside
            if tray_edge is not None and not user_placed_horizontal_offset(self._state.config):
                # A Widgets button between the widget and the tray (a left-aligned bar) that grew
                # into the spot: left of it, as the normal placement steps (review 5). The same test,
                # so a button wholly left of the widget (a centered bar's, at the far left) never moves
                # it; a position the user dragged to is never overridden there, nor here.
                x = PositionCalculator._clear_of_widgets_button(info, x, width, tray_edge, scale,
                                                                geo.left(), 0.0)
            if x < geo.left() or x + width > geo.right() + 1:
                return None, "the locked spot is off the taskbar"
            return ScreenPosition(x, normal.y), "ok"
        if edge in (constants.taskbar.edge.LEFT, constants.taskbar.edge.RIGHT):
            y = rec["y"] + rec["h"] - height
            if tray_edge is not None and y + height > tray_edge - gap:
                y = math.floor(tray_edge - gap - height)    # the tray grew into the spot: step aside
            if y < geo.top() or y + height > geo.bottom() + 1:
                return None, "the locked spot is off the taskbar"
            # A native side bar has no "hide while app buttons cover it" (the #24 yield is top/bottom
            # only): there the automatic placement moves the widget away from the apps (Phase B). A
            # locked widget the app buttons reach therefore takes that placement until they leave,
            # then returns to its spot - never sits on them (review 7).
            if tray_ready and self._side_apps_reach(info, y, height, scale):
                return None, _LOCK_APPS_REACH
            return ScreenPosition(normal.x, y), "ok"
        return None, "the taskbar edge is unknown"

    def _lock_record_wait(self, info: Any) -> Optional[str]:
        """Why a spot can't be recorded from this layout yet (None: it can)."""
        now = time.monotonic()
        if now - self._lock_started_at < self._lock_settle_s:
            return "the app just started"
        if self._layout_settle_ts and now - self._layout_settle_ts < self._lock_settle_s:
            return "the taskbar is still settling"
        if self._side_placement_provisional:
            return "the side-bar placement is provisional"
        try:
            if self._calculator.scale_settling(info, info.get_screen()):
                return "Qt's display scale and the taskbar's disagree"   # #695: the spot may move
        except Exception:
            pass
        try:
            hwnd = int(getattr(info, "hwnd", 0) or 0)
            if hwnd and (taskbar_utils.taskbar_layout_probe_pending(hwnd)
                         or taskbar_utils.taskbar_layout_interim(hwnd)):
                return "the taskbar layout probe has not landed"
        except Exception:
            pass
        return None

    @staticmethod
    def _side_apps_reach(info: Any, y: int, height: int, scale: Optional[float] = None) -> bool:
        """The native side bar's app-button group reaches the span [y, y + height) (with the #161 gap).
        ``scale``: the placement's (placement_scale, #695), else the taskbar's."""
        try:
            dpi = scale if scale else (info.dpi_scale if info.dpi_scale and info.dpi_scale > 0 else 1.0)
            geo = side_bar_geometry(info, dpi)
        except Exception:
            return False
        if geo is None or geo.apps_top is None or geo.apps_bottom is None:
            return False
        gap = constants.layout.TRAY_EDGE_MIN_GAP_PX
        return y < geo.apps_bottom + gap and y + height > geo.apps_top

    def _record_lock(self, info: Any, size: Tuple[int, int], pos: ScreenPosition) -> None:
        key = self._lock_key(info, self.placement_scale(info))
        if key is None:
            return
        records = self._lock_records()
        records.pop(key, None)
        records[key] = {"x": int(pos.x), "y": int(pos.y), "w": int(size[0]), "h": int(size[1])}
        while len(records) > self._LOCK_MAX_RECORDS:
            records.pop(next(iter(records)))
        self._logger.info("Lock position: the widget stays at (%s,%s) on this taskbar.", pos.x, pos.y)
        self._persist_lock_records(records)

    def _apply_locked_position(self, tray_ready: bool = True) -> bool:
        """Place a locked widget at its recorded spot (2.3, #647); record the spot first when this
        layout has none yet - the spot the normal placement gives now, which is where the widget is.
        False (the caller places it normally) when the lock is off or doesn't apply. A recorded spot
        that no longer fits on the bar falls back to the normal placement, logged once, and is kept:
        it applies again once the bar is back. While the left-end pin applies, no new spot is recorded
        (the pin places the widget; a spot recorded before pinning is kept for unpinning)."""
        self._forget_lock_records_if_saved_unlocked()
        if not self._lock_on():
            return False
        info = self._state.taskbar_info
        widget = self._state.widget
        if info is None or not getattr(info, "hwnd", 0) or widget is None:
            return False
        size = (widget.width(), widget.height())
        if size[0] <= 0 or size[1] <= 0:
            return False
        if not tray_ready:
            # The normal spot is not trustworthy now: use a recorded spot if there is one, but never
            # record from a half-built taskbar.
            pos, status = self._locked_spot(info, size, ScreenPosition(widget.pos().x(), widget.pos().y()),
                                            tray_ready=False)
            if pos is None:
                return False
            # The cross-bar coordinate from the widget's own position would be stale only if the bar
            # changed thickness mid-restart; the next ready tick re-centers it.
            self._apply_geometry(pos.x, pos.y)
            return True
        normal = self.get_calculated_position()
        if normal is None:
            return False
        pos, status = self._locked_spot(info, size, normal)
        # The left-end pin governs where a pinned widget sits (_apply_geometry outranks the locked x
        # with it), and Lock only stops its drags: with no spot recorded for this layout yet, record
        # NONE - the normal (tray-side) spot recorded now is a place the widget never was. A spot
        # recorded before pinning is kept, so unpinning returns there.
        # Asked only in the two branches below that need it - an applied recorded spot does not.
        def pinned() -> bool:
            return (bool(self._state.config.get('pin_left_edge', False))
                    and self.left_anchor_spot_x(info) is not None)
        if status == "none" and pinned():
            return False
        if status == "none":
            wait = self._lock_record_wait(info)
            if wait is not None:
                # Placed normally until the layout settles; the spot is recorded then.
                if self._lock_wait_logged != wait:
                    self._logger.debug("Lock position: not recording yet - %s.", wait)
                    self._lock_wait_logged = wait
                return False
            self._lock_wait_logged = None
            self._record_lock(info, size, normal)
            pos = normal
        elif pos is None:
            if pinned():
                # The pin places the widget, not the tray-side fallback: nothing to warn about.
                self._lock_fallback_logged = None
            elif self._lock_fallback_logged != status:
                if status == _LOCK_APPS_REACH:   # routine as apps come and go: not a warning
                    self._logger.info("Lock position: %s - placed clear of them until they leave.", status)
                else:
                    self._logger.warning("Lock position: %s - placing the widget by the tray until it fits.",
                                         status)
                self._lock_fallback_logged = status
            pos = normal
        else:
            self._lock_fallback_logged = None
        if status != "none":
            self._touch_lock(info)
        self._apply_geometry(pos.x, pos.y)
        return True

    def locked_x_for(self, info: Any, size: Tuple[int, int]) -> Optional[float]:
        """The locked x on a top/bottom bar ``info`` (for the app-button yield's view of where the
        widget sits), or None when the lock doesn't place it there."""
        if not self._lock_on():
            return None
        try:
            if info.get_edge_position() not in (constants.taskbar.edge.BOTTOM, constants.taskbar.edge.TOP):
                return None
        except Exception:
            return None
        pos, _status = self._locked_spot(info, size, ScreenPosition(0, 0))
        return float(pos.x) if pos is not None else None

    def _apply_calculated_position(self) -> bool:
        """Calculates and applies position based on taskbar rules."""
        target_pos = self.get_calculated_position()
        if target_pos:
            self._apply_geometry(target_pos.x, target_pos.y)
            return True
        return False

    # --- Left-anchor pin (Settings > Widget, `pin_left_edge`) -----------------------------------
    #
    # The pin anchors the widget to the FIRST shell thing on the LEFT of a top/bottom taskbar -
    # the Widgets/weather button's right edge when one is there, else the bar's left edge -
    # LEFT_ANCHOR_GAP_PX off it. When the bar's left end is not free (a Win10-style bar with its
    # task list there, a left-aligned Win11 bar: Start + apps right at the left end, or a mirrored
    # RTL bar with the clock at the left end) the pin falls back to the normal tray spot, and on a
    # side bar it does not apply at all (the setting is greyed out there). While the widget floats
    # (Free Move, or free-float on a taskbar-less display) the pin steps aside entirely - the user
    # is placing it by hand (the Widget page's card greys out with the reason while Free Move is
    # on). A drag while pinned saves `left_anchor_drag_dx` - measured FROM the anchor, never from
    # tray_offset_x - and Reset position clears it.

    def _left_anchor_base_x(self, taskbar_info: Optional[TaskbarInfo],
                            screen: Any = None) -> Optional[int]:
        """The left anchor for a pinned widget on this bar, in logical px: the Widgets/weather
        button's right edge when one is at the left end, else the bar's left edge (a top/bottom bar
        spans its screen). None when the pin does not apply to this bar (see left_end_is_free) or
        there is no real taskbar to anchor to."""
        if taskbar_info is None or not getattr(taskbar_info, "hwnd", 0) or screen is None:
            return None
        try:
            edge = taskbar_info.get_edge_position()
        except Exception:
            return None
        if edge not in (constants.taskbar.edge.TOP, constants.taskbar.edge.BOTTOM):
            return None   # side bars stay out of scope (the option is greyed out for them)
        # The placement's scale (#695): when Qt's ratio stays out of step with the taskbar's, the
        # tray-side placement converts the physical rects with Qt's - the pin must too, or its
        # anchor (and the free-left-end test) lands in different px than the widget is placed in.
        # Read on the SAME screen the free-left-end test measures against: one coordinate space,
        # even when the screen handed in is not the bar's own (VM pass 2.3.1, bug 4).
        scale = self._calculator.placement_scale(taskbar_info, screen)
        free, span = left_end_is_free(taskbar_info, screen, self._read_taskbar_alignment(), scale)
        if not free:
            return None
        if span is not None:
            base = int(round(span[1]))
            self._left_anchor_last_good_store(taskbar_info, screen, base, scale)
            return base
        # No Widgets button known. There may be none (or Widgets is off) - the first shell thing on
        # the left is then the bar's left edge itself. But while the button is ENABLED and its span
        # is merely UNKNOWN (an Explorer restart, or a re-probe on the same screen: the probe is
        # pending), falling back to the bar edge would sit the widget ON the weather button until
        # the probe lands: keep the LAST GOOD anchor for this bar's SCREEN instead - in memory
        # only, so it covers a restart or a re-probe within this run, not a fresh app start (that
        # has nothing cached; the bar edge stands until its first probe answers) (round-4 review).
        # The layout refresh keeps this bar's probe current, so the real button's edge re-anchors
        # the widget the moment the probe answers; a button that appears, moves or changes width
        # re-anchors off its edge the same way.
        if taskbar_utils.widgets_button_enabled():
            base = self._left_anchor_last_good_get(taskbar_info, screen, scale)
            if base is not None:
                return base
        return int(screen.geometry().left())

    def _left_anchor_last_good_store(self, taskbar_info: TaskbarInfo, screen: Any, base: int,
                                     scale: Optional[float] = None) -> None:
        """Remember the last GOOD anchor under the bar screen's device name (the reworked pin's
        probe-pending stand-in, PR #604 third-round review), together with the scales and the
        screen geometry it was read at - the things that would make the stored LOGICAL x stale, so
        _left_anchor_last_good_get can drop it when any changes. The scales: the taskbar's own
        (the button's physical size follows it) and the one the x was converted with (``scale``,
        the placement's - #695: Qt's ratio once it stays out of step with the taskbar's)."""
        try:
            name = screen.name()
        except Exception:  # noqa: BLE001 - a mocked / dying screen: nothing worth caching
            return
        dpi = taskbar_info.dpi_scale if taskbar_info.dpi_scale and taskbar_info.dpi_scale > 0 else 1.0
        converted = scale if scale and scale > 0 else dpi
        try:
            geo = screen.geometry()
            geo_key = (int(geo.left()), int(geo.top()), int(geo.width()), int(geo.height()))
        except Exception:  # noqa: BLE001
            geo_key = (0, 0, 0, 0)
        self._left_anchor_last_good = (name, base, (dpi, converted), geo_key)

    def _left_anchor_last_good_get(self, taskbar_info: TaskbarInfo, screen: Any,
                                   scale: Optional[float] = None) -> Optional[int]:
        """The cached last-good anchor for this bar's screen, or None: no anchor for THIS screen
        yet, or it went stale. Keyed by the screen (not the taskbar HWND), so an Explorer restart's
        fresh HWND on the same screen still hits - that restart is exactly when the anchor is
        needed. A DPI scale or a geometry change (resolution, arrangement, a scale change) drops
        it: the cached logical x was read at the old scale / arrangement and could sit anywhere.
        That includes the placement scale (``scale``, #695) switching between the taskbar's and
        Qt's: the same physical edge is a different logical x under each."""
        cached = self._left_anchor_last_good
        if cached is None or screen is None:
            return None
        name, base, (dpi, converted), geo_key = cached
        try:
            if screen.name() != name:
                return None
            geo = screen.geometry()
            if (int(geo.left()), int(geo.top()), int(geo.width()), int(geo.height())) != geo_key:
                return None
        except Exception:  # noqa: BLE001 - a mocked / dying screen
            return None
        cur_dpi = taskbar_info.dpi_scale if taskbar_info.dpi_scale and taskbar_info.dpi_scale > 0 else 1.0
        cur_converted = scale if scale and scale > 0 else cur_dpi
        if abs(cur_dpi - dpi) > 1e-3 or abs(cur_converted - converted) > 1e-3:
            return None
        return base

    def left_anchor_spot_x(self, taskbar_info: Optional[TaskbarInfo] = None,
                           screen: Any = None) -> Optional[int]:
        """Where a left-anchored widget is placed: anchor + LEFT_ANCHOR_GAP_PX, WITHOUT the user's
        drag offset (``left_anchor_drag_dx``). None when the pin does not apply - while the widget
        floats (Free Move / free-float: the user is placing it by hand, the same test
        _app_overlap_context makes) or on a bar the pin cannot serve - the drag path and the #24
        yield use that to fall back to the normal tray-side behaviour. ``screen``: the target
        screen (the incoming position's probe in _apply_geometry); defaults to ``taskbar_info``'s
        own screen when a bar is handed in (the #24 yield judges THAT bar, and the widget can sit on
        another screen for a moment), else to the widget's."""
        if self.is_floating():
            return None   # Free Move / free-float: the pin steps aside while the widget floats
        info = taskbar_info if taskbar_info is not None else self._state.taskbar_info
        if screen is None and taskbar_info is not None:
            try:
                screen = taskbar_info.get_screen()
            except Exception:
                screen = None
        if screen is None:
            try:
                screen = self._state.widget.screen()
            except Exception:
                screen = None
        base = self._left_anchor_base_x(info, screen)
        if base is None:
            return None
        return base + constants.layout.LEFT_ANCHOR_GAP_PX

    def is_left_anchored(self) -> bool:
        """Whether the widget was placed at the left end (`pin_left_edge` applying)."""
        return bool(self._state.config.get('pin_left_edge', False)) and self._left_anchored

    def _left_anchor_drag_dx(self) -> int:
        """The user's drag offset from the left anchor (``left_anchor_drag_dx``, clamped >= 0)."""
        value = self._state.config.get("left_anchor_drag_dx",
                                       constants.config.defaults.DEFAULT_LEFT_ANCHOR_DRAG_DX)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return 0
        return value

    def _left_anchor_drag_x(self, spot: int, screen: Any = None,
                            taskbar_info: Optional[TaskbarInfo] = None) -> int:
        """The anchored spot plus the user's drag offset (``left_anchor_drag_dx``), clamped to the
        same right limit the drag itself uses (PositionCalculator.constrain_drag_position): the
        TRAY's left edge minus the widget width and TRAY_EDGE_MIN_GAP_PX - not the screen edge, so
        an offset saved near the tray cannot land on the clock after a monitor change, or when the
        tray grows (a new tray icon, an IME indicator) (PR #604 third-round review). With no tray
        rect known (a secondary bar has none - a known limit) the bar's screen edge stands, as
        before. A wide offset saved on one monitor (say a 2560 px bar) must not end up off-screen
        on a narrower one (a 1920 px bar) - the off-screen recovery cannot clear it, because the
        offset is measured FROM the anchor and would only be re-saved by another drag. Mirrors the
        clamp the drop path saves with (input_handler). ``taskbar_info``: the bar the spot was
        anchored on - the #24 yield's (``_app_overlap_info``), which can be fresher than the
        placement's snapshot; defaults to the placement's."""
        x = spot + self._left_anchor_drag_dx()
        try:
            info = taskbar_info if taskbar_info is not None else self._state.taskbar_info
            if screen is None:
                screen = info.get_screen() if info is not None else None
            geo = screen.geometry() if screen is not None else None
            width = max(int(self._state.widget.width()), 0)
            right_limit = geo.left() + geo.width() - width if geo is not None else None
            if info is not None and right_limit is not None:
                tray = taskbar_utils.valid_rect(info.get_tray_rect())
                if tray is not None:
                    # The placement's scale (#695) - the one the drag constraint and the drop
                    # clamp (input_handler) convert the tray edge with - read on the screen the
                    # anchor was converted on (_left_anchor_base_x), so spot and limit share px.
                    dpi = self._calculator.placement_scale(info, screen)
                    tray_limit = round(tray[0] / dpi) - width - constants.layout.TRAY_EDGE_MIN_GAP_PX
                    # Never pull the widget LEFT of its anchored spot: a degenerate tray rect (a
                    # just-restarted Explorer reports (0, 1032, 0, 1032) for seconds) must not
                    # re-anchor the widget at the tray - the clamp only caps the drag offset's
                    # reach to the right.
                    right_limit = min(right_limit, max(tray_limit, spot))
            if right_limit is not None:
                x = min(x, right_limit)
        except Exception as e:  # noqa: BLE001 - a clamped position is best-effort
            self._logger.debug("left-anchor drag-offset clamp skipped: %s", e)
        return x

    def _refresh_left_anchor_layout(self, taskbar_info: Optional[TaskbarInfo]) -> None:
        """Keep THIS bar's Widgets/weather button box current for a left-anchored widget (the pin):
        the anchor is that button's right edge when one is there, so its rect must be. Requests a
        layout probe - on FIRST sight of the bar (startup, a TaskbarCreated's fresh HWND) a one-shot
        slot probe with a short bounded wait so the first placement anchors off the real button;
        afterwards a background-queue probe (never the slot - the #24 yield and the side-bar
        placement own it) at most every TRAYLESS_BAR_LAYOUT_REFRESH_S and on a Widgets toggle flip
        (the gen is in the key). The next placement pass (the 1 s refresh, TaskbarCreated's
        staggered refreshes) re-derives the anchor from whatever the probe answers: a button that
        appears, moves or changes width re-anchors the widget."""
        try:
            if not self._state.config.get('pin_left_edge', False):
                return
            info = taskbar_info if taskbar_info is not None else self._state.taskbar_info
            if info is None or not getattr(info, "hwnd", 0):
                return
            if self.left_anchor_spot_x(info) is None:
                return   # the pin does not apply to this bar - no anchor to keep current
            hwnd = int(info.hwnd)
            flips, on_at = taskbar_utils.widgets_toggle_generation()
            key = (hwnd, taskbar_utils.dock_signature(info), flips)
            now = time.monotonic()
            grace_end = on_at + constants.timeouts.WIDGETS_REENABLE_GRACE_S if on_at is not None else None
            follow_up = grace_end is not None and self._left_anchor_probe_at < grace_end <= now
            if (key == self._left_anchor_probe_key and not follow_up
                    and now - self._left_anchor_probe_at < constants.timeouts.TRAYLESS_BAR_LAYOUT_REFRESH_S):
                return
            self._left_anchor_probe_key, self._left_anchor_probe_at = key, now
            apps, widgets, pending = taskbar_utils.taskbar_layout_snapshot(hwnd)
            if pending:
                return   # a probe is in flight; it answers the next placement pass
            if apps is None and widgets is None:
                if hwnd not in self._left_anchor_waited_hwnds:
                    # First sight of this bar HWND (startup, a TaskbarCreated's fresh HWND): a
                    # one-shot slot probe with a short bounded wait, so the FIRST pinned placement
                    # anchors off the real button instead of flashing on it until a background probe
                    # lands - the same L1 precedent as the side-bar placement's first decision. Keyed
                    # to the HWND so a bar whose probe keeps failing never stalls the UI every 30 s.
                    self._left_anchor_waited_hwnds.add(hwnd)
                    taskbar_utils.request_taskbar_layout_probe(hwnd)
                    taskbar_utils.wait_for_taskbar_layout(
                        hwnd, constants.timeouts.SIDE_BAR_FIRST_LAYOUT_WAIT_MS / 1000.0)
                else:
                    taskbar_utils.request_background_layout_probe(hwnd)
            else:
                # A box is already known: refresh it on the background queue (never the slot - the
                # #24 yield and the side-bar placement own it), so a button that widens / moves is
                # followed on the next placement pass.
                taskbar_utils.request_background_layout_probe(hwnd)
        except Exception as e:  # noqa: BLE001 - never break placement over a probe request
            self._logger.debug("left-anchor layout refresh failed: %s", e)

    def _apply_geometry(self, x: int, y: int, *, use_left_anchor_drag: bool = True) -> None:
        """Moves the widget to (x, y) unless it is already there (no redundant OS calls)."""
        # Left-anchor pin (Settings > Widget, `pin_left_edge`): anchor the widget to the FIRST
        # shell thing on the LEFT of its taskbar - the Widgets/weather button's right edge when
        # one is there, else the bar's left edge - LEFT_ANCHOR_GAP_PX off it, plus the user's
        # drag offset (left_anchor_drag_dx). Applied HERE - the single funnel every placement
        # path ends in (saved free-move spot, free-float, calculated, substitute-tray) - so the
        # pin outranks them all while it applies, and each re-placement re-derives the anchor
        # from the CURRENT bar layout: a Widgets button that appears, moves or widens re-anchors
        # on the next pass. The screen is picked from the incoming position - never clamping y
        # to 0: a monitor arranged fully above the primary has a negative y-range, and a clamped
        # probe would land in the primary - so a "Show on all taskbars" mirror pins to its own
        # screen's bar. When the pin does not apply to this bar (a side bar, or a bar whose left
        # end is not free: left-aligned / Win10-style), it is IGNORED for placement and the
        # path's own spot - the normal tray spot - stands.
        anchored = False
        if self._state.config.get('pin_left_edge', False):
            try:
                widget_w = self._state.widget.width()
                # Probe the incoming position itself: the pin follows the screen the placement
                # targeted, so a mirror re-anchors on its own screen after a topology change.
                probe = QPoint(int(x) + max(int(widget_w) // 2, 0), int(y))
                screen = QApplication.screenAt(probe)
                if screen is None:
                    screen = self._state.widget.screen() or QApplication.primaryScreen()
                spot = self.left_anchor_spot_x(screen=screen)
                if spot is not None:
                    x = self._left_anchor_drag_x(spot, screen) if use_left_anchor_drag else spot
                    anchored = True
            except Exception:
                self._logger.debug("Left-anchor pin could not resolve an anchor; keeping x=%s", x)
        if anchored != self._left_anchored:
            self._left_anchored = anchored
            # The paint reads it (slack_on_right: which side the spare width goes): repaint now, not
            # on the next data tick, or the readout sits on the wrong side until then. The widget is
            # the main one or a mirror - each paints from its own manager's flag, nothing cached.
            try:
                self._state.widget.update()
            except Exception:  # noqa: BLE001 - a dying / mocked widget: the next paint catches up
                pass
        new_rect = QRect(x, y, self._state.widget.width(), self._state.widget.height())

        # A drag owns the position until its drop saves the new spot. Not every reposition path checks
        # _dragging (taskbar_changed, screenAdded/Removed, a resize's update_position): with the
        # "already there?" test below, any of them would yank the widget back mid-drag.
        if getattr(self._state.widget, "_dragging", False) is True:
            return

        # Judged against where the widget IS, never only against what we last applied: Windows moves
        # top-level windows on a display-topology change (a Remote Desktop connect, #314) while the
        # computed taskbar spot stays the same, and a "same target as last time" skip left the widget
        # mid-screen for the whole session - the 1 s refresh and the screenAdded / screenRemoved
        # recovery both landed here and returned. pos() round-trips exactly at any scale >= 100 %.
        if self._state.widget.pos() == QPoint(x, y):
            self._last_applied_geometry = new_rect
            return

        self._state.widget.move(x, y)
        self._last_applied_geometry = new_rect
        self._logger.debug("Widget geometry updated to: %s", new_rect)

    def get_calculated_position(self) -> Optional[ScreenPosition]:
        """Returns the intended position without moving the widget."""
        if not self._state.taskbar_info or not self._state.widget:
            return None
            
        widget_size = (self._state.widget.width(), self._state.widget.height())
        if widget_size[0] <= 0:
            return None

        self._refresh_trayless_bar_layout(self._state.taskbar_info)
        return self._calculator.calculate_position(
            self._state.taskbar_info,
            widget_size,
            self._state.config,
            side_placement=self._side_placement_for(self._state.taskbar_info, widget_size[1]),
            widgets_step=not self._app_yield.retreated,
        )

    def _refresh_trayless_bar_layout(self, taskbar_info: Optional[TaskbarInfo]) -> None:
        """Keep THIS bar's probed layout fresh when it has no tray rect - a Win11 secondary taskbar on
        any edge (#373): its clock and Widgets/weather button are XAML with no HWND, so the default
        spot can only clear them from a UIA probe of this very HWND. The #24 yield probes
        only while it is on and the app buttons are near (and never on a side bar), so this refresh
        is what keeps a far / side / yield-off bar's Widgets box current - for a mirror too. A
        background probe on a new dock, then at most every TRAYLESS_BAR_LAYOUT_REFRESH_S; it never
        takes the one-taskbar slot the side-bar placement and the yield work from. The primary bar
        (with or without a tray rect) and classic task-list bars are left alone."""
        try:
            if taskbar_info is None or not getattr(taskbar_info, "hwnd", 0):
                return
            # The primary bar never gets the periodic refresh: even one without a TrayNotifyWnd
            # (ExplorerPatcher / StartAllBack builds) - its probes belong to the slot owners (the #24
            # yield, the side placement). Only Widgets turned back ON: when it answers the stand-in
            # (last seen) box at the grace's end, one probe confirms or replaces it (#473 review).
            if getattr(taskbar_info, "is_primary", False) is True:
                _flips, on_at = taskbar_utils.widgets_toggle_generation()
                if (on_at is not None and on_at != self._primary_interim_probe_for
                        and time.monotonic() >= on_at + constants.timeouts.WIDGETS_REENABLE_GRACE_S):
                    self._primary_interim_probe_for = on_at
                    if taskbar_utils.taskbar_layout_interim(int(taskbar_info.hwnd)):
                        taskbar_utils.request_background_layout_probe(int(taskbar_info.hwnd))
                return
            if taskbar_info.get_tray_rect() is not None:
                return
            if taskbar_utils.valid_rect(getattr(taskbar_info, "tasklist_rect", None)) is not None:
                return
            # Every edge: a SIDE bar's placement reads the same per-HWND cache (side_bar_geometry's
            # Widgets box), and a mirror on one that nothing re-probed aged out of it - the #473 VM
            # run's DISPLAY2 mirror dropped onto the weather button 90 s after launch.
            # A Widgets toggle flip re-probes at once (its gen is in the key); turned back ON, once more
            # after WIDGETS_REENABLE_GRACE_S in case Explorer had not drawn the button yet (#473 VM).
            flips, on_at = taskbar_utils.widgets_toggle_generation()
            key = (int(taskbar_info.hwnd), taskbar_utils.dock_signature(taskbar_info), flips)
            now = time.monotonic()
            grace_end = on_at + constants.timeouts.WIDGETS_REENABLE_GRACE_S if on_at is not None else None
            follow_up = grace_end is not None and self._trayless_probe_at < grace_end <= now
            if (key == self._trayless_probe_key and not follow_up
                    and now - self._trayless_probe_at < constants.timeouts.TRAYLESS_BAR_LAYOUT_REFRESH_S):
                return
            self._trayless_probe_key, self._trayless_probe_at = key, now
            taskbar_utils.request_background_layout_probe(int(taskbar_info.hwnd))
        except Exception as e:  # noqa: BLE001 - never break placement over a probe request
            self._logger.debug("tray-less bar layout refresh failed: %s", e)

    def _side_placement_for(self, taskbar_info: TaskbarInfo, widget_height: int) -> Optional[SidePlacement]:
        """The automatic side-bar placement for this dock, re-decided only when the dock changed (or a
        decision taken without the UIA layout can now use it). None on TOP/BOTTOM bars,
        ExplorerPatcher-style bars and fallback taskbars, where nothing changes."""
        try:
            if taskbar_info is None or not taskbar_info.hwnd:
                self._side_placement_key = None
                return None
            edge = taskbar_info.get_edge_position()
            dpi = self.placement_scale(taskbar_info)   # #695
            if (edge not in (constants.taskbar.edge.LEFT, constants.taskbar.edge.RIGHT)
                    or side_bar_geometry(taskbar_info, dpi) is None):
                # Not a native side bar (any more): forget the dock, so coming back to the same side
                # bar (side -> bottom -> side, same signature) decides and probes afresh.
                self._side_placement_key = None
                self._side_recheck = None
                self._side_watcher.detach()
                return None
            hwnd = int(taskbar_info.hwnd)
            # Never for a "Show on all taskbars" mirror (side_watcher_enabled=False, #229): no hook
            # thread per mirror; a mirror keeps the placement decided here, without W1-W4 updates.
            if self._side_watcher_enabled:
                self._side_watcher.attach(hwnd)
            key = (taskbar_utils.dock_signature(taskbar_info), hwnd, int(widget_height))
            if key != self._side_placement_key:
                # New dock (or first sight): probe the layout afresh; decide now from what we have.
                self._side_placement_key = key
                self._side_recheck = None
                self._side_decided_span = None
                taskbar_utils.request_taskbar_layout_probe(hwnd)
                # Appear once (L1): give the probe a short, bounded wait before the first decision.
                taskbar_utils.wait_for_taskbar_layout(
                    hwnd, constants.timeouts.SIDE_BAR_FIRST_LAYOUT_WAIT_MS / 1000.0)
                placement = self._decide_side_placement(taskbar_info, dpi, widget_height)
                if self._side_placement_provisional:
                    self._provisional_timer.start()
                return placement
            if self._side_recheck is not None and not self._widget_busy():
                kind, self._side_recheck = self._side_recheck, None
                return self._recheck_side_placement(taskbar_info, dpi, widget_height, kind)
            if self._side_placement_source != "uia":
                # Decided from the classic HWND rect: re-decide once the probe has finished - with
                # its result, or (failed / timed out) to make the HWND-based decision final.
                apps, _widgets, pending = taskbar_utils.taskbar_layout_snapshot(hwnd)
                if apps is not None or (self._side_placement_provisional and not pending):
                    return self._decide_side_placement(taskbar_info, dpi, widget_height)
            return self._side_placement
        except Exception as e:
            self._logger.error("Side-bar placement failed: %s", e, exc_info=True)
            return None

    def _decide_side_placement(self, taskbar_info: TaskbarInfo, dpi: float,
                               widget_height: int) -> Optional[SidePlacement]:
        # ONE snapshot of the probe: the rects used and the provisional flag describe the same
        # moment, so a probe landing mid-decision can't leave a lagging-rect decision marked final.
        # The TaskbarInfo's own apps/widgets fields are not trusted here (read at another time).
        apps, source, widgets, pending = taskbar_utils.taskbar_layout_for(taskbar_info.hwnd)
        overflow = taskbar_utils.taskbar_layout_overflow(taskbar_info.hwnd) if source == "uia" else None
        geo = side_bar_geometry(taskbar_info, dpi, apps=apps, widgets=widgets, overflow=overflow)
        if geo is None:
            return None
        placement = choose_side_placement(geo, widget_height)
        previous = self._side_placement
        was_provisional = self._side_placement_provisional
        self._side_placement = placement
        self._side_placement_source = source
        self._side_placement_provisional = bool(pending) and source != "uia"
        self._side_decided_span = (geo.apps_top, geo.apps_bottom)
        # INFO only when the outcome changes (M2: a re-check every few seconds that lands on the same
        # spot used to log two INFO lines each time).
        changed = (previous is None or previous != placement
                   or was_provisional != self._side_placement_provisional)
        self._logger.log(logging.INFO if changed else logging.DEBUG,
                   "Side-bar placement: %s%s (apps %s..%s, overflow %s..%s, tray %s, from %s%s).",
                   placement.mode, "" if placement.y is None else " y=%d" % placement.y,
                   geo.apps_top, geo.apps_bottom, geo.overflow_top, geo.overflow_bottom, geo.tray_top,
                   source, ", provisional" if self._side_placement_provisional else "")
        if (placement.mode == "tray_no_room" and not self._side_placement_provisional
                and not user_placed_side_offset(self._state.config) and self.on_side_no_room is not None):
            try:
                self.on_side_no_room()
            except Exception as e:
                self._logger.debug("no-room callback failed: %s", e)
        return placement

    def _recheck_side_placement(self, taskbar_info: TaskbarInfo, dpi: float, widget_height: int,
                                kind: str) -> Optional[SidePlacement]:
        """Apply the side-bar watcher's fresh UIA probe. ``"full"`` (the icon alignment flipped: the
        Widgets button and the app group moved) decides the placement afresh. ``"collision"`` moves the
        widget only when the fresh app span really reaches it - apps coming and going elsewhere never
        move it (#200) - and never while the user's drag offset is in force."""
        if kind == "full" or self._side_placement is None:
            return self._decide_side_placement(taskbar_info, dpi, widget_height)
        if user_placed_side_offset(self._state.config):
            return self._side_placement
        apps, source, widgets, _pending = taskbar_utils.taskbar_layout_for(taskbar_info.hwnd)
        geo = side_bar_geometry(taskbar_info, dpi, apps=apps, widgets=widgets)
        if geo is None or geo.apps_top is None or geo.apps_bottom is None or source != "uia":
            return self._side_placement
        span = (geo.apps_top, geo.apps_bottom)
        if self._side_decided_span is not None and all(
                abs(a - b) < 1.0 for a, b in zip(span, self._side_decided_span)):
            # The decision was taken from this very span (a no-room widget overlaps it by design).
            return self._side_placement
        try:
            top = float(self._state.widget.pos().y())
        except Exception:
            return self._side_placement
        clearance = constants.layout.DEFAULT_PADDING
        bottom = top + widget_height
        if geo.apps_bottom + clearance <= top or bottom + clearance <= geo.apps_top:
            self._logger.debug("Side-bar re-check: apps %s..%s clear of the widget %s..%s - staying.",
                         geo.apps_top, geo.apps_bottom, top, bottom)
            return self._side_placement
        self._logger.debug("Side-bar re-check: apps %s..%s now reach the widget %s..%s - re-deciding.",
                     geo.apps_top, geo.apps_bottom, top, bottom)
        return self._decide_side_placement(taskbar_info, dpi, widget_height)

    def _apply_side_recheck(self, full: bool) -> None:
        """SideBarWatcher callback: its probe landed; re-place from it on this (GUI) thread.

        Never while the user drags the widget or has its menu open (rc.2 live test M1: a probe landing
        mid-drag moved the widget 183 -> 92 -> 186 in 13 ms, and the release could save the automatic
        spot as the user's): the request is kept and applied by the first reposition after it."""
        if full or self._side_recheck is None:
            self._side_recheck = "full" if full else "collision"
        if self._widget_busy():
            self._logger.debug("Side-bar re-check deferred: the widget is being dragged / its menu is open.")
            return
        self._last_applied_geometry = None
        self.update_position()

    def _widget_busy(self) -> bool:
        widget = self._state.widget
        # ``is True``: the real widget keeps plain bools; a stand-in without them is never "busy".
        return (getattr(widget, "_dragging", False) is True
                or getattr(widget, "_is_context_menu_visible", False) is True)

    def _on_provisional_poll(self) -> None:
        """A provisional (HWND-rect) first decision: re-place as soon as its UIA probe is in (L1)."""
        info = self._state.taskbar_info
        if not self._side_placement_provisional or info is None or not info.hwnd:
            return
        _apps, _widgets, pending = taskbar_utils.taskbar_layout_snapshot(info.hwnd)
        if pending:
            self._provisional_timer.start()
            return
        if self._widget_busy():
            self._provisional_timer.start()
            return
        self._last_applied_geometry = None
        self.update_position()

    def _side_watch_context(self):
        """What the side-bar watcher compares against: None while there is nothing to watch (not a
        native side bar, floating, hidden, or mid-drag)."""
        from netspeedtray.core.side_bar_watcher import SideWatchContext
        info = self._state.taskbar_info
        widget = self._state.widget
        if info is None or not info.hwnd or self._side_placement_key is None or self.is_floating():
            return None
        if self._widget_busy() or not widget.isVisible():
            return None
        dpi = self.placement_scale(info)   # #695: the widget's y is placed with it
        top = float(widget.pos().y())
        y_origin = taskbar_utils.screen_origin(info)[1]   # Qt's screen origin (#373)
        return SideWatchContext(hwnd=int(info.hwnd), dpi=dpi, widget=(top, top + widget.height()),
                                user_placed=user_placed_side_offset(self._state.config),
                                y_origin=y_origin)

    def note_foreground_change(self) -> None:
        """The widget saw a foreground change: a new app's button may be growing the app group toward
        it (side-bar watcher on a side bar, the #24 yield on a horizontal one; each a no-op elsewhere)."""
        self._side_watcher.note_foreground_change()
        self._app_yield.note_foreground_change()

    # --- #24: app-button yield on a native horizontal Win11 bar --------------------------------

    def sync_app_overlap(self, taskbar_info: Optional[TaskbarInfo]) -> None:
        """Every refresh (1 s tick + foreground changes), BEFORE the visibility gate: attach / detach
        the yield for this taskbar and run its bounded re-check."""
        self._app_overlap_info = taskbar_info
        self._app_yield.sync()

    def is_widgets_fallback_active(self) -> bool:
        """True while a full left-aligned bar keeps the widget at the rc.2 tray spot, on the Widgets
        button's padding, instead of left of it (AppOverlapYield.retreated, rc.3)."""
        return self._app_yield.retreated

    def app_yield_holds_first_show(self) -> bool:
        """True while a HIDDEN widget must wait for the yield's first reading of its bar before it is
        shown (a pinned spot, VM pass 2.3.1 bug A - AppOverlapYield.holds_first_show)."""
        return self._app_yield.holds_first_show

    def app_yield_vetoes_show(self) -> bool:
        """Judge, then show: the HIDDEN widget has just been placed for its show - True (and yielded
        again) when the app buttons of the last reading reach the spot it now sits at. The pinned
        context only (AppOverlapYield.vetoes_show); VM pass 2.3.1 #3, bug C: a return judged at one
        spot showed the widget at another, over Start."""
        widget = self._state.widget
        try:
            left = float(widget.pos().x())
            width = float(widget.width())
        except Exception:
            return False
        if width <= 0:
            return False
        return self._app_yield.vetoes_show((left, left + width))

    def is_yielding_to_apps(self) -> bool:
        """True while the widget steps aside for app buttons that reach it (#24)."""
        return self._app_yield.yielded

    def note_user_drop(self) -> None:
        """A drag ended: a drop onto the app buttons is the user's choice (no yield until clear once)."""
        self._app_yield.note_user_drop()

    def stop_app_overlap(self) -> None:
        """App shutdown."""
        self._app_yield.detach("shutting down")

    def suspend_app_yield(self) -> bool:
        """A second launch asked for the widget (#440): when it was yielded at that moment, no yield for
        the rest of this session, and True; otherwise the yield stays on (#373) and False."""
        return self._app_yield.suspend_for_session()

    def _persist_app_drop(self, value: Optional[int], key: Optional[str] = None) -> None:
        target = key if key is not None else self._app_yield.drop_config_key
        self._state.config[target] = value
        if self.on_app_yield_persist is not None:
            self.on_app_yield_persist({target: value})

    def _app_overlap_context(self):
        """The yield's view of the widget. A string when it must not yield (the reason, for the log):
        not a native Win11 TOP/BOTTOM bar (side bars, ExplorerPatcher / Win10 bars with a real task
        list), floating, or the user turned the setting off and the bar has no second default spot
        (with one, the context carries ``may_hide=False``: the full-bar fallback only); NO_TASKBAR
        with no taskbar at all (only reached once holding_for_taskbar's own hold has run out -
        _execute_refresh returns before it); BUSY while the widget is dragged or its menu is open.
        With the left-anchor pin on (and applying to this bar), the context judges the ANCHORED
        left spot instead of the tray side (#24 on that side - _pinned_overlap_context)."""
        from netspeedtray.core.app_overlap_yield import BUSY, NO_TASKBAR, OverlapContext
        # Off (2.2.1 item 6): no hiding, but the full-bar fallback still keeps the widget off the app
        # buttons when the tray spot is clear - so a context (may_hide=False) is built while there IS a
        # second default spot (or the fallback holds one); everywhere else the yield stays detached and
        # probe-free, as before.
        may_hide = bool(self._state.config.get("hide_when_apps_cover",
                                               constants.config.defaults.DEFAULT_HIDE_WHEN_APPS_COVER))
        if self.is_floating():
            return "the widget is floating (Free Move or a display without a taskbar)"
        info = self._app_overlap_info or self._state.taskbar_info
        if info is None or not getattr(info, "hwnd", 0):
            return NO_TASKBAR
        try:
            edge = info.get_edge_position()
        except Exception:
            return None
        if edge not in (constants.taskbar.edge.TOP, constants.taskbar.edge.BOTTOM):
            return "the widget is not on a top/bottom taskbar"
        if taskbar_utils.valid_rect(getattr(info, "tasklist_rect", None)) is not None:
            return "this taskbar has a classic task list"
        if self._widget_busy():
            return BUSY
        # The left-anchor pin: the anchored spot is judged exactly like the tray side's widget spot -
        # a centred bar with lots of apps grows until its buttons reach the left end, so a
        # left-anchored widget yields (hides) there and returns when room comes back (#24).
        # _pinned_overlap_context is asked FIRST (PR #604 third-round review): when the pin is on
        # but does NOT apply to this bar (side bar, left-aligned / Win10 fallback: the widget sits
        # at the normal tray spot) it returns None and the tray-side judgement below runs as before
        # - INCLUDING its watch probe for a left-aligned bar with Widgets on while hiding is off,
        # so the not-applying fallback behaves exactly like the normal tray spot (an early "setting
        # is off" return used to skip it). When the pin DOES apply and hiding is off, the pinned
        # path stands down like the tray side does when there is no second spot: the pinned context
        # has no stepped / tray-spot pair for the full-bar fallback to weigh, so a context would
        # keep the yield attached - and probing - for nothing.
        if self._state.config.get('pin_left_edge', False):
            pinned = self._pinned_overlap_context(info, may_hide, OverlapContext, BUSY)
            if pinned is not None:
                if not may_hide:
                    return "the 'Hide while app buttons cover the widget' setting is off"
                return pinned
        widget = self._state.widget
        os_dpi = info.dpi_scale if info.dpi_scale and info.dpi_scale > 0 else 1.0
        dpi = self.placement_scale(info)   # #695: the scale the widget span below was placed with
        # One coordinate space per judgement: the widget span below (and its would-be spot, computed
        # from ``info``) is logical px at ``info``'s scale, and the UIA group is converted with ``dpi``.
        # The monitor's scale is read NOW; a snapshot that disagrees (a live display-scale change in the
        # last tick) decides nothing until the next tick brings a fresh one and the widget is re-sized.
        current = taskbar_utils.current_dpi_for_hwnd(int(info.hwnd))
        if current is not None and abs(current - os_dpi) > 1e-3:   # OS snapshot vs OS now
            return BUSY
        width = float(widget.width())
        left = float(widget.pos().x())
        # The screen's Qt x origin: the UIA rects (physical px) convert to logical px around it
        # (taskbar_utils.physical_to_logical, #373) - 0 on the primary, where that is rect / dpi.
        x_origin = taskbar_utils.screen_origin(info)[0]
        # The two default spots when a Widgets button sits beside the tray (rc.3): left of it
        # (``stepped``) and the rc.2 spot by the tray (``tray_spot``). Both None when they coincide (no
        # such button, a centred bar, a user's drag): the yield then has no fallback to weigh.
        stepped_x = self._would_be_x(info, None, widgets_step=True)
        tray_x = self._would_be_x(info, None, widgets_step=False)
        if not widget.isVisible():
            # Hidden: it is never re-placed, so its window can sit at a stale spot (rc.2 H3: 28 px
            # off after a tray-width change) - judge where it WOULD go.
            would = tray_x if self._app_yield.retreated else stepped_x
            left = would if would is not None else left
        stepped = tray_spot = None
        tray_spot_clear = False
        text_known = True
        if stepped_x is not None and tray_x is not None and abs(stepped_x - tray_x) >= 1.0:
            stepped, tray_spot = (stepped_x, stepped_x + width), (tray_x, tray_x + width)
            # The full-bar fallback may use the tray spot only when it clears the weather text/icon
            # by the usual gap; an unknown extent counts as not clear (hide rather than collide).
            content = taskbar_utils.valid_rect(
                taskbar_utils.taskbar_layout_widgets_content(int(info.hwnd)))
            text_known = content is not None
            if content is not None:
                c_left = taskbar_utils.physical_to_logical(content[0], x_origin, dpi)
                c_right = taskbar_utils.physical_to_logical(content[2], x_origin, dpi)
                tray_spot_clear = (tray_x >= c_right + constants.layout.WIDGETS_BUTTON_MIN_GAP_PX
                                   or tray_x + width + constants.layout.WIDGETS_BUTTON_MIN_GAP_PX
                                   <= c_left)
        align_read = False
        if not may_hide and stepped is None and not self._app_yield.retreated:
            # No second spot known. On the PRIMARY bar that can be only because nothing probed its
            # layout: with hiding off nothing else does (the tray-less refresh skips the primary, and
            # the #200 probe stops for good once its nudge was shown), so the widget would never learn
            # the Widgets button it must step left of. A left-aligned bar with Widgets on is the one
            # layout that can have it beside the tray: watch it (probe, never hide). Two registry reads,
            # as every tick with the setting on; no UIA here (the yield's own rate-limited probes).
            align = self._read_taskbar_alignment()
            align_read = True
            if not (getattr(info, "is_primary", False) is True and align == 0
                    and taskbar_utils.widgets_button_enabled()):
                return "the 'Hide while app buttons cover the widget' setting is off"
        offset = self._state.config.get("tray_offset_x", constants.config.defaults.DEFAULT_TRAY_OFFSET_X)
        # A drag's offset - the same rule the placement uses, so a pre-1.3.0 default (10 / 1 / 3) is no
        # drop key either.
        drop_key = int(offset) if user_placed_horizontal_offset(self._state.config) else None
        saved = self._state.config.get("app_overlap_drop_offset")
        if self._app_yield_copy:
            # A copy is never dragged (default offsets pinned), and the saved drop it would read is
            # the MAIN widget's: a copy seeing its own bar clear must never spend that baseline.
            drop_key = saved = None
        if not align_read:
            align = self._read_taskbar_alignment()
        try:
            tray = info.get_tray_rect()
            tray_left = int(tray[0]) if tray else None
        except Exception:
            tray_left = None
        layout_key = (align, tray_left, taskbar_utils.widgets_button_enabled())
        return OverlapContext(hwnd=int(info.hwnd), dpi=dpi, widget=(left, left + width), x_origin=x_origin,
                              centered=None if align is None else align == 1,
                              drop_key=drop_key, saved_drop=saved if isinstance(saved, int) else None,
                              layout_key=layout_key, stepped=stepped, tray_spot=tray_spot,
                              tray_spot_clear=tray_spot_clear, may_hide=may_hide,
                              tray_spot_text_known=text_known)

    def _pinned_overlap_context(self, info: TaskbarInfo, may_hide: bool,
                                OverlapContext, BUSY: str):
        """The #24 yield's context for a LEFT-ANCHORED widget (the pin). The anchored spot is the
        "widget spot" on that side: judged shown or hidden (rc.2 H3 - a hidden window is never
        re-placed, so its stale spot must not keep it hidden) - when the app buttons' rect reaches
        it the widget hides through the same visibility gate as the tray side, and it returns once
        two clear readings PINNED_YIELD_RETURN_CONFIRM_MS apart confirm room - by
        PINNED_YIELD_RETURN_JITTER_PX more than the usual gap after a borderline hide (jitter
        hysteresis, VM pass 2.3.1 bug B), at the gap after a clear one (one app opening and closing
        always brings it back). There is no second spot (no stepped/tray_spot pair): the
        pin has a single place to be. ``None`` when the pin does not apply to this bar (the caller
        then judges the normal tray spot); ``BUSY`` when the monitor's scale disagrees with the
        taskbar snapshot - one coordinate space per judgement, as on the tray side. Dropping a
        dragged pinned widget onto the app buttons saves ``left_anchor_drop_offset`` (the pinned
        counterpart of ``app_overlap_drop_offset``) until seen clear once or reset."""
        # The anchored spot from the Widgets box of the probe being judged, not the (up to a tick old)
        # snapshot's: the button's label grows back with the room the apps leave, and a return judged
        # off the compact button showed a mirror 156 px further right - over Start (VM pass 2.3.1 #3,
        # bug C). The placement that follows reads the same cache.
        info = taskbar_utils.with_current_widgets_box(info)
        spot = self.left_anchor_spot_x(info)
        if spot is None:
            return None
        widget = self._state.widget
        width = float(widget.width())
        if width <= 0:
            return None
        # As on the tray side: the snapshot is checked against the OS scale NOW, while the UIA group
        # converts with the scale the anchored span was placed with (#695 - Qt's ratio once it stays
        # out of step), so the widget span and the app buttons are judged in one coordinate space.
        os_dpi = info.dpi_scale if info.dpi_scale and info.dpi_scale > 0 else 1.0
        dpi = self.placement_scale(info)
        current = taskbar_utils.current_dpi_for_hwnd(int(info.hwnd))
        if current is not None and abs(current - os_dpi) > 1e-3:   # OS snapshot vs OS now
            return BUSY
        dx = self._left_anchor_drag_dx()
        anchored_x = self._left_anchor_drag_x(spot, taskbar_info=info)
        drop_key = dx if dx != constants.config.defaults.DEFAULT_LEFT_ANCHOR_DRAG_DX else None
        saved = self._state.config.get("left_anchor_drop_offset")
        if self._app_yield_copy:
            drop_key = saved = None
        # The screen's Qt x origin: the UIA group is converted around it, the same space the
        # anchored span is judged in (taskbar_utils.physical_to_logical, #373).
        x_origin = taskbar_utils.screen_origin(info)[0]
        align = self._read_taskbar_alignment()
        try:
            tray = info.get_tray_rect()
            tray_left = int(tray[0]) if tray else None
        except Exception:
            tray_left = None
        layout_key = (align, tray_left, taskbar_utils.widgets_button_enabled())
        return OverlapContext(hwnd=int(info.hwnd), dpi=dpi, widget=(anchored_x, anchored_x + width),
                              centered=None if align is None else align == 1,
                              drop_key=drop_key,
                              saved_drop=saved if isinstance(saved, int) else None,
                              drop_config_key="left_anchor_drop_offset",
                              layout_key=layout_key, stepped=None, tray_spot=None,
                              may_hide=may_hide, x_origin=x_origin,
                              return_jitter=float(constants.layout.PINNED_YIELD_RETURN_JITTER_PX),
                              return_confirm_ms=constants.timeouts.PINNED_YIELD_RETURN_CONFIRM_MS,
                              # Only while hiding is on: with it off the yield never hides the widget,
                              # so holding its first show would only delay it.
                              decide_before_show=may_hide)

    @staticmethod
    def _read_taskbar_alignment():
        """TaskbarAl (0 left, 1 centre), or None when it can't be read."""
        try:
            from netspeedtray.core.system_events import read_taskbar_alignment
            return read_taskbar_alignment()
        except Exception:
            return None

    def _would_be_x(self, info: TaskbarInfo, fallback: Optional[float],
                    widgets_step: Optional[bool] = None) -> Optional[float]:
        """The x the docked widget would be placed at on ``info`` right now (its window may be stale
        while hidden); ``fallback`` when it can't be computed. ``widgets_step`` None: as placed now
        (the yield's full-bar fallback decides); True / False: left of / ignoring a Widgets button
        beside the tray."""
        try:
            widget = self._state.widget
            # A locked widget has ONE spot (#647): both default spots are it, so the yield never sees
            # a second one to retreat to - covered, it hides and does not move.
            locked = self.locked_x_for(info, (widget.width(), widget.height()))
            if locked is not None:
                return locked
            if widgets_step is None:
                widgets_step = not self._app_yield.retreated
            pos = self._calculator.calculate_position(info, (widget.width(), widget.height()),
                                                      self._state.config, widgets_step=widgets_step)
            return float(pos.x) if pos is not None else fallback
        except Exception as e:
            logger.debug("would-be position for the app yield failed: %s", e)
            return fallback

    def _app_yield_changed(self) -> None:
        if self.on_app_yield_changed is not None:
            self.on_app_yield_changed()

    def _app_yield_first(self) -> None:
        if self.on_app_yield_first is not None:
            self.on_app_yield_first()

    def note_taskbar_alignment_hint(self) -> None:
        """A WM_SETTINGCHANGE / alignment signal: let the side-bar watcher compare TaskbarAl."""
        self._side_watcher.note_alignment_maybe_changed()

    def side_bar_tick(self) -> None:
        """The widget's 1 s safety-net tick (side-bar watcher: alignment + bounded near re-check)."""
        self._side_watcher.on_tick()

    def stop_side_watcher(self) -> None:
        """Unhook (app shutdown)."""
        self._provisional_timer.stop()
        self._side_watcher.detach()

    def forget_side_placement(self) -> None:
        """Re-decide the side-bar placement on the next reposition (Reset position)."""
        self._side_recheck = None
        self._side_decided_span = None
        self._side_placement = None
        self._side_placement_key = None
        self._side_placement_provisional = False
        self._side_placement_source = None

    @pyqtSlot()
    def _check_for_tray_changes(self) -> None:
        """Checks if the system tray geometry has changed (Stub for smart polling)."""
        if self.is_floating() or not self._state.widget.isVisible():
            return

        try:
            # We re-fetch info here to be accurate, honoring preferred monitor.
            preferred = self._state.config.get('preferred_monitor')
            tb_info = get_taskbar_info(preferred_screen_name=preferred)
            if not tb_info:
                return

            current_tray_rect = tb_info.get_tray_rect()
            
            if self._last_tray_rect is None:
                self._last_tray_rect = current_tray_rect
                return

            if self._last_tray_rect != current_tray_rect:
                self._logger.debug("Tray geometry changed. Triggering reposition.")
                self.update_position(fresh_taskbar_info=tb_info)
                self._last_tray_rect = current_tray_rect

        except Exception as e:
            self._logger.error("Error checking tray changes: %s", e)

    def constrain_drag(self, pos: QPoint) -> QPoint:
        """
        Helper for InputHandler to constrain dragging.
        """
        if not self._state.taskbar_info:
             preferred = self._state.config.get('preferred_monitor')
             self._state.taskbar_info = get_taskbar_info(preferred_screen_name=preferred)

        # FIX for #87: specific check for Free Move (and #188 free-float - both are "floating")
        if self.is_floating():
            # If floating, only constrain to screen bounds (prevent total loss)
            # FIX for #102: Use the screen at the drag destination, not the taskbar's screen
            # This allows the widget to be dragged freely across all connected monitors
            screen = QApplication.screenAt(pos)
            if not screen:
                # Fallback to taskbar screen if no screen found at pos (shouldn't happen)
                screen = self._state.taskbar_info.get_screen() if self._state.taskbar_info else None
            
            if screen:
                widget_size = (self._state.widget.width(), self._state.widget.height())
                validated = ScreenUtils.validate_position(pos.x(), pos.y(), widget_size, screen)
                return QPoint(validated.x, validated.y)
            return pos

        # Otherwise, snap/constrain to taskbar
        res = self._calculator.constrain_drag_position(
            pos,
            self._state.taskbar_info,
            self._state.widget.size()
        )
        res = res if res else pos
        # Left-anchor pin: the drag slides the widget along the bar FROM the anchor, so it can
        # never go left of anchor + LEFT_ANCHOR_GAP_PX - the offset (`left_anchor_drag_dx`) is
        # clamped >= 0 live, and the widget cannot be dropped onto the shell button it is
        # anchored off. When the pin does not apply to this bar (left-aligned / Win10 fallback,
        # side bars) the spot is None and the tray-side drag rules stand.
        if not self.is_floating() and self._state.config.get('pin_left_edge', False):
            spot = self.left_anchor_spot_x()
            if spot is not None:
                res = QPoint(max(res.x(), spot), res.y())
        return res

    def reset_to_default(self) -> None:
        """
        Resets the widget to its default position: clears the saved free-move spot AND the docked
        drag offsets (tray_offset_x / tray_offset_y - a docked drag's offset otherwise outlived every
        reset; for a left-anchored widget, `left_anchor_drag_dx`, the drag offset measured from the
        anchor), forgets the side-bar placement so it is decided afresh, and repositions.
        """
        defaults = constants.config.defaults
        self._state.config['position_x'] = None
        self._state.config['position_y'] = None
        self._state.config['tray_offset_x'] = defaults.DEFAULT_TRAY_OFFSET_X
        self._state.config['tray_offset_y'] = defaults.DEFAULT_TRAY_OFFSET_Y
        self._state.config['left_anchor_drag_dx'] = defaults.DEFAULT_LEFT_ANCHOR_DRAG_DX
        self.forget_side_placement()
        self._last_applied_geometry = None
        # A locked widget is locked at the default spot from now on (#647): drop this layout's spot,
        # and the update below records the default one.
        key = (self._lock_lookup(self._state.taskbar_info)[0]
               if self._state.taskbar_info is not None else None)
        records = self._lock_records()
        if key is not None and key in records:
            records.pop(key)
            self._persist_lock_records(records)
        # We rely on the caller (Widget) to persist this config change to disk if needed.
        self.update_position()
        self.ensure_topmost()
        self._app_yield.note_position_reset()
        for key in ("app_overlap_drop_offset", "left_anchor_drop_offset"):
            if self._state.config.get(key) is not None:
                self._persist_app_drop(None, key=key)

    def move_to_default_for_session(self) -> bool:
        """
        Put the widget at its automatic docked spot NOW, without touching the saved Free Move spot or
        the drag offsets (unlike reset_to_default). For the second launch (#234): a duplicate start at
        sign-in can arrive before a slow monitor holding the saved spot connects, and must not wipe
        that spot (#440 review L3). Returns True if the widget was moved.
        """
        defaults = constants.config.defaults
        info = self._state.taskbar_info or get_taskbar_info(
            preferred_screen_name=self._state.config.get('preferred_monitor'))
        widget = self._state.widget
        size = (widget.width(), widget.height())
        if info is None or size[0] <= 0 or size[1] <= 0:
            return False
        session_cfg = dict(self._state.config)
        session_cfg.update(position_x=None, position_y=None,
                           tray_offset_x=defaults.DEFAULT_TRAY_OFFSET_X,
                           tray_offset_y=defaults.DEFAULT_TRAY_OFFSET_Y)
        pos = self._calculator.calculate_position(
            info, size, session_cfg, side_placement=self._side_placement_for(info, size[1]))
        if not pos:
            return False
        self._last_applied_geometry = None
        self._apply_geometry(pos.x, pos.y, use_left_anchor_drag=False)
        return True

    def _ensure_taskbar_owner(self, hwnd: int) -> bool:
        """
        Dock the widget to the taskbar by making it an OWNED window of the taskbar
        (GWLP_HWNDPARENT). The window manager then keeps the widget above its owner
        at all times, so shell activity (Start menu, quick-settings, taskbar clicks)
        can no longer raise the taskbar over the widget and occlude it.

        Re-checked on the topmost cadence because Qt can reset the owner across
        show/flag changes, and the taskbar HWND changes on an explorer restart
        (we re-own to the fresh handle automatically via _state.taskbar_info). The
        check is a cheap no-op once the owner is already correct, so in steady state
        it never touches Z-order -- which is what keeps open shell menus undisturbed
        (see the #200 note in ensure_topmost()).

        Returns:
            True iff the owner was just (re)established on this call.
        """
        try:
            # Fallback: the widget's own (preferred-monitor) taskbar, never a bare lookup - that is
            # the PRIMARY's, and would dock a secondary-monitor widget to it (rc.2 W12).
            tb_info = self._state.taskbar_info or get_taskbar_info(
                preferred_screen_name=self._state.config.get('preferred_monitor'))
            tb_hwnd = int(tb_info.hwnd) if tb_info and tb_info.hwnd else 0
            if not tb_hwnd or not win32gui.IsWindow(tb_hwnd):
                return False
            if (_GetWindowLongPtr(hwnd, _GWLP_HWNDPARENT) or 0) != tb_hwnd:
                _SetWindowLongPtr(hwnd, _GWLP_HWNDPARENT, tb_hwnd)
                # Read it back: Windows refuses an owner in another Z-band WITHOUT an error (a band-1
                # window owned by a band-6 one keeps owner 0, last error 0 - local probe 2026-12-30).
                # The taskbar sits in band 6 while Start / Task View is open, and an auto-hide bar
                # can stay there after Start closes (VM pass 4, bug 2). A refused set is not a dock:
                # no HWND_TOPMOST seat for it, and the next tick (or ride exit) tries again.
                if (_GetWindowLongPtr(hwnd, _GWLP_HWNDPARENT) or 0) != tb_hwnd:
                    bands = (_window_band(hwnd), _window_band(tb_hwnd))
                    # Once per episode (first refusal -> next dock): a GetWindowBand call failing on
                    # alternate ticks flips the pair between (1, 6) and (None, 6) and would log every
                    # tick if the pair keyed the log.
                    if self._owner_refused is None:
                        self._owner_refused = bands
                        self._logger.info("Docking to the taskbar was refused (widget Z-band %s, taskbar "
                                          "Z-band %s) - retrying until the bands match again.", *bands)
                    self._note_refused_owner(bands)
                    return False
                self._owner_stuck_refusals = 0
                if self._owner_refused is not None:
                    self._owner_refused = None
                    self._logger.info("Docked to the taskbar again after a refused owner change.")
                self._owner_set_to = tb_hwnd
                self._logger.debug("Widget docked to taskbar HWND %s (owner Z-order).", tb_hwnd)
                return True
        except Exception as e:
            self._logger.error("Failed to set taskbar owner: %s", e)
        return False

    def _note_refused_owner(self, bands: tuple) -> None:
        """Count a refused owner set toward the stuck-band escape. Only a KNOWN stuck state counts: the
        widget above the desktop band while the bar is back in it - waiting cannot fix that, since
        Windows moves an unowned window out of a raised band never, and refuses the owner that would
        take it along. Any other refusal (the bar itself still raised: wait for it) restarts the count."""
        widget_band, taskbar_band = bands
        stuck = (widget_band is not None and taskbar_band is not None
                 and widget_band > _ZBID_DESKTOP >= taskbar_band)
        if not stuck:
            self._owner_stuck_refusals = 0
            return
        self._owner_stuck_refusals += 1
        if (self._owner_stuck_refusals < constants.timeouts.OWNER_STUCK_BAND_REFUSALS
                or self._band_escape_pending):
            return
        if self._band_escapes >= constants.timeouts.OWNER_STUCK_BAND_ESCAPES_MAX:
            if not self._band_escapes_spent_logged:
                self._band_escapes_spent_logged = True
                self._logger.warning("The widget is stuck in Z-band %s without its taskbar owner after %d "
                                     "escapes this session - leaving it to burial recovery.",
                                     widget_band, self._band_escapes)
            return
        # Out of the Z-order call that noticed it (a refresh tick, a ride's hide): it hides and may
        # rebuild the window.
        self._band_escape_pending = True
        QTimer.singleShot(0, self._escape_raised_band)

    def _escape_raised_band(self) -> None:
        """Get a widget stuck above the desktop Z-band, unowned, back under its taskbar (VM pass 4, bug 2
        follow-up). The owner was lost while the bar sat in band 6 (Qt drops it across a show / flag
        change); once the bar is back in band 1 the widget is not taken along - nothing moves an
        unowned window out of a raised band - and every owner set is refused across the bands.

        1. Hide, then set the owner (cheap, same window). Shown again if it was visible.
        2. Still refused: rebuild the native window (QWidget.destroy + create - same flags, styles and
           geometry; a new window starts in the desktop band, checked with a throwaway window
           2026-12-30), own it, and show it if it was visible. WinIdChange re-arms the shutdown
           channel on the new handle.
        The re-dock's HWND_TOPMOST seat is owed to the next ensure_topmost on the shown widget."""
        self._band_escape_pending = False
        try:
            widget = self._state.widget
            hwnd = existing_hwnd(widget)
            tb_info = self._state.taskbar_info
            tb_hwnd = int(tb_info.hwnd) if tb_info and tb_info.hwnd else 0
            if not hwnd or not tb_hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindow(tb_hwnd):
                return
            if (_GetWindowLongPtr(hwnd, _GWLP_HWNDPARENT) or 0) == tb_hwnd:
                return                                    # docked meanwhile
            bands = (_window_band(hwnd), _window_band(tb_hwnd))
            if not (bands[0] is not None and bands[1] is not None and bands[0] > _ZBID_DESKTOP >= bands[1]):
                self._owner_stuck_refusals = 0            # no longer the stuck state: the normal retry
                return
            self._band_escapes += 1
            self._owner_stuck_refusals = 0
            was_visible = bool(widget.isVisible())
            self._logger.info("The widget stayed in Z-band %s, unowned, after its taskbar returned to Z-band "
                              "%s - re-docking it (escape %d of %d this session).", bands[0], bands[1],
                              self._band_escapes, constants.timeouts.OWNER_STUCK_BAND_ESCAPES_MAX)
            dismiss = getattr(widget, "dismiss_hover_card", None)
            if callable(dismiss):
                dismiss()   # a rebuild also rebuilds the native windows of Qt children; none stay up
            if was_visible:
                widget.setVisible(False)
            how = "hide and re-own"
            if not self._ensure_taskbar_owner(hwnd):
                how = "rebuilt native window"
                widget.destroy()
                widget.create()
                hwnd = existing_hwnd(widget) or int(widget.winId())
                if not self._ensure_taskbar_owner(hwnd):
                    self._logger.warning("Re-docking the widget out of Z-band %s failed (new window in Z-band "
                                         "%s, taskbar in %s).", bands[0], _window_band(hwnd), bands[1])
                    how = ""
            if how:
                self._seat_owed = True
                self._logger.info("Widget re-docked out of the raised Z-band (%s, now Z-band %s).", how,
                                  _window_band(hwnd))
            if was_visible:
                widget.setVisible(True)
        except Exception as e:
            self._logger.error("Escaping the raised Z-band failed: %s", e)

    @staticmethod
    def _owner_in_raised_band(hwnd: int, owner: int) -> bool:
        """True when the widget or its owner sits ABOVE the desktop Z-band (Start / Task View open, or
        an auto-hide bar Windows left in band 6 after Start closed). An owner dropped there cannot be
        put back: Windows refuses an owner in another band, and a band-6 window without an owner
        stays in band 6 - hidden from EnumWindows - until the bar's band changes (VM pass 4, bug 2).
        Unknown bands (no API, a failed call) count as not raised: that is the pre-2.3.1 path."""
        for h in (hwnd, owner):
            band = _window_band(h) if h else None
            if band is not None and band > _ZBID_DESKTOP:
                return True
        return False

    def release_owner_for_show(self) -> None:
        """
        Drop the HIDDEN widget's taskbar owner just before Qt shows it for an auto-hide ride-in
        (#624, VM pass 2.3.1 bug 2). Qt's show of an OWNED window waits on the owner's thread -
        Explorer's, busy animating the very reveal the widget is meant to ride - so the GUI thread
        froze for the whole slide-in and the widget appeared only once the bar was out (measured
        live: 163-208 ms, the length of the slide; reproduced with a busy owner: a 2 s block).
        Qt drops the owner across that show anyway (updateTransientParent), so dropping it first
        changes nothing but the wait. Never reorders Z (owner field only).

        The owner and the one HWND_TOPMOST seat come back through the normal ensure_topmost()
        re-dock, which the widget defers to the refresh that runs once the bar is fully out.

        NOT while the bar or the widget is in a raised Z-band (_owner_in_raised_band; VM pass 4,
        bug 2): after Start on an auto-hide bar the bar can stay in band 6, and an owner dropped
        there never came back - not on the next tick, not after an Explorer restart - and the
        unowned band-6 window vanished from EnumWindows (--shutdown, the second launch and Setup's
        graceful close could not find it). That ride-in show may wait on Explorer instead, as every
        ride-in did before #624.
        """
        try:
            hwnd = int(self._state.widget.winId())
            owner = int(_GetWindowLongPtr(hwnd, _GWLP_HWNDPARENT) or 0) if hwnd else 0
            if owner and not self._owner_in_raised_band(hwnd, owner):
                _SetWindowLongPtr(hwnd, _GWLP_HWNDPARENT, 0)
        except Exception as e:
            self._logger.debug("Dropping the taskbar owner before a ride-in show failed: %s", e)

    def restore_owner_while_hidden(self) -> None:
        """
        Put the taskbar owner back on a HIDDEN widget whose owner was dropped for a show or a hide
        that must not wait on Explorer's thread (release_owner_for_show, a mirror's show / hide;
        VM pass 2.3.1 bug D and the 16.5 s mirror freeze). Owner field only: a hidden window has
        no Z-order to keep, and setting the field never waits on the owner's thread. A visible
        widget is left to ensure_topmost(), which re-docks AND seats HWND_TOPMOST. Never creates
        a native window.
        """
        try:
            widget = self._state.widget
            if widget is None or widget.isVisible():
                return
            hwnd = existing_hwnd(widget)
            if hwnd and win32gui.IsWindow(hwnd) and self._ensure_taskbar_owner(hwnd):
                # A re-dock with no seat: a hidden window has no Z-order to seat. Once the owner is
                # back, the show finds it set and _ensure_taskbar_owner reports no change - so the
                # one-time HWND_TOPMOST seat, the dock settle and the pin_left_edge re-place would
                # never run after e.g. a fullscreen exit, and staying on top would rest on burial
                # recovery alone. The first ensure_topmost on the visible widget pays them.
                self._seat_owed = True
        except Exception as e:
            self._logger.debug("Restoring the taskbar owner on a hidden widget failed: %s", e)

    def ensure_topmost(self) -> None:
        """
        Keep the widget docked above the taskbar -- WITHOUT re-inserting it at the top of
        the topmost Z-band on every call.

        The widget is an OWNED window of the taskbar (_ensure_taskbar_owner). That owner
        relationship alone keeps it above the taskbar through all shell activity (Start
        menu, taskbar clicks, the taskbar being explicitly raised) -- an owned window is
        always kept above its owner. So no periodic HWND_TOPMOST re-assert is needed to
        stop the taskbar occluding the widget.

        Why the old re-assert was actively harmful (#200): the previous code called
        SetWindowPos(HWND_TOPMOST) here on every foreground change and on a ~1 Hz timer.
        Because the widget is owned by the taskbar, each assert dragged the taskbar's whole
        owner-cluster back up to the top of the topmost band -- ABOVE any classic shell
        menu/flyout that happened to be open (taskbar right-click "Close", "Safely remove
        hardware", jump lists, ...). That clipped exactly the menu rows overlapping the
        taskbar strip. Measured with a genuine #32768 menu: with the periodic assert the
        taskbar sat above the open menu in 23/23 samples; without it, 0/23.

        We therefore assert HWND_TOPMOST only ONCE, at the moment we (re)establish the
        owner -- first dock at startup and after an explorer restart -- when no such menu
        can be up. In steady state this method only re-verifies the (unchanged) owner and
        reorders nothing.
        """
        try:
            hwnd = int(self._state.widget.winId())
            if not win32gui.IsWindow(hwnd):
                return

            # Dock (or re-dock) to the taskbar. Only reorders Z when the owner is actually
            # (re)established; a single topmost assert then seats it in the band. This
            # never runs in steady state, so open shell menus are left alone (#200).
            docked = self._ensure_taskbar_owner(hwnd)
            if not docked and self._seat_owed and self._state.widget.isVisible():
                # The owner went back while hidden (restore_owner_while_hidden); this is the first
                # visible call since: the re-dock's seat is still owed - if the owner is still set
                # (a refused or dropped one is retried by _ensure_taskbar_owner above, not seated).
                docked = bool(self._owner_set_to) and (
                    (_GetWindowLongPtr(hwnd, _GWLP_HWNDPARENT) or 0) == self._owner_set_to)
            if docked and self._state.widget.isVisible():
                self._seat_owed = False
            elif docked:
                self._seat_owed = True   # re-docked while hidden (Reset position): seat on the show
            if docked:
                win32gui.SetWindowPos(
                    hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
                )
                # A burial right after docking to a NEW taskbar (startup, Explorer restart) is the
                # shell laying it out (W8). Qt also drops the owner across show / flag changes (e.g.
                # after a fullscreen app) and it is re-set to the SAME taskbar: a burial then is real
                # and keeps its INFO line (#440 review L4).
                owner = self._owner_set_to
                if owner != self._last_dock_owner:
                    self._last_dock_owner = owner
                    self.note_layout_settle("dock")
                # Left-anchor pin: the one-time topmost seat at a (re)dock (first dock at startup,
                # an Explorer restart, Qt dropping the owner across a show / flag change) must land
                # AT the anchor too - a (re)dock places nothing by itself. A placement pass here
                # re-derives the anchored spot from the current bar layout, so the docked pinned
                # widget holds HWND_TOPMOST and its anchor in one step. Only on the (re)dock
                # itself - never periodic (#200): steady state reorders nothing and re-places
                # through the normal refresh.
                if self._state.config.get('pin_left_edge', False):
                    self.update_position()
            # A widget that fell out of the topmost band (Qt can drop WS_EX_TOPMOST across
            # show/flag changes) is necessarily BELOW the topmost taskbar, so it is "buried"
            # in is_buried_behind_taskbar()'s terms and the widget's guarded recovery path
            # (_recover_if_buried: menu / drag / fullscreen guards, backoff, deferral logging)
            # restores it with the safe seat. Nothing is re-seated from here (#327 review).
        except Exception as e:
            self._logger.error("Failed to ensure topmost status: %s", e)

    @pyqtSlot()
    def enforce_topmost_status(self) -> None:
        """
        Periodically ensures the widget's topmost status.
        """
        if self._state.widget.isVisible():
            self.ensure_topmost()

    def reset_reseat_state(self) -> None:
        """Forget the burial-recovery backoff: a fresh taskbar (explorer restart) is a fresh start."""
        self._reseat_attempts = 0
        self._last_reseat_ts = 0.0
        self._first_recovery_logged = False
        self._on_top_since = None
        self._deferral_logged = None
        self._band_raised_since = None
        self._band_raised_last_ts = 0.0
        self._band_fallback_logged = False
        self._band_return_pending_ts = 0.0
        self._last_acted_reseat_ts = 0.0
        self._burial_fresh = None
        self._fresh_reseat_times.clear()
        self._fresh_rate_capped = False
        self._switch_grace_ts = 0.0
        self._switch_grace_left = 0
        self._access_denied_logged = False

    def _taskbar_band_raised(self, tb: int, now: float) -> Optional[int]:
        """
        The taskbar's band when it is known to be ABOVE the desktop band (Start / Task View
        open), else None. A raised stretch that lasts over _BAND_RAISED_FALLBACK_S (observed
        continuously, same gap rule as the on-top stretch) is a shell that keeps the taskbar
        there: log once at INFO and report None, so the Z-order is checked as before.
        """
        band = _window_band(tb)
        if band is None or band <= _ZBID_DESKTOP:
            self._band_raised_since = None
            self._band_fallback_logged = False
            return None
        if self._band_raised_since is None or now - self._band_raised_last_ts > _ON_TOP_MAX_GAP_S:
            self._band_raised_since = now
        self._band_raised_last_ts = now
        if now - self._band_raised_since > _BAND_RAISED_FALLBACK_S:
            if not self._band_fallback_logged:
                self._logger.info("Taskbar has stayed in Z-band %s for over %.0fs - checking burial "
                            "as if it were in the normal band.", band, _BAND_RAISED_FALLBACK_S)
                self._band_fallback_logged = True
            return None
        return band

    def _docked_taskbar_hwnd(self, hwnd: int) -> int:
        """
        The taskbar the widget is docked to: its owner (GWLP_HWNDPARENT) when that is a
        taskbar window - the primary or a secondary one - else the detected taskbar. 0 if
        neither is a live window.
        """
        try:
            owner = int(_GetWindowLongPtr(hwnd, _GWLP_HWNDPARENT) or 0)
            if owner and win32gui.IsWindow(owner) and \
                    win32gui.GetClassName(owner) in _SHELL_TASKBAR_CLASSES:
                return owner
        except Exception:
            pass
        tb_info = self._state.taskbar_info
        tb = int(tb_info.hwnd) if tb_info and tb_info.hwnd else 0
        return tb if tb and win32gui.IsWindow(tb) else 0

    @staticmethod
    def _is_above_in_zorder(hwnd: int, other: int) -> Optional[bool]:
        """
        True when hwnd is above `other` in the Z-order, False when it is below, None when
        the walk could not tell (it never acts on a guess). Walks GW_HWNDPREV from `other`
        towards the top: a dozen steps for the taskbar.
        """
        cur = other
        for _ in range(_ZORDER_WALK_LIMIT):
            cur = win32gui.GetWindow(cur, _GW_HWNDPREV) or 0
            if not cur:
                return False
            if cur == hwnd:
                return True
        return None

    def is_buried_behind_taskbar(self) -> bool:
        """
        True when the widget is visible but sits BELOW its taskbar in Z-order - invisible to
        the user although isVisible() is True (#314, #238).

        The owner link (GWLP_HWNDPARENT) is supposed to make that impossible, yet the shell
        does it anyway (pasharm: maximize + restore on Win10 raises the taskbar over the
        widget with the owner link intact; kamal63442 saw it on a fresh Win11 launch). The
        check is a pure Z-order comparison: no hit-test, so no DPI conversion and no need to
        tell a covering menu from the taskbar - a menu above the widget is not burial, and
        a widget under the taskbar is burial even while a menu covers its centre.

        Also tracks how long the widget has stayed on top, which retires the re-seat backoff.
        """
        try:
            widget = self._state.widget
            if not widget.isVisible():
                self.note_on_top_unverified()
                return False
            hwnd = int(widget.winId())
            if not hwnd or not win32gui.IsWindow(hwnd):
                self.note_on_top_unverified()
                return False
            tb = self._docked_taskbar_hwnd(hwnd)
            if not tb:
                self.note_on_top_unverified()
                return False
            raised = self._taskbar_band_raised(tb, time.monotonic())
            if raised is not None:
                # Start / Task View is open: the Z-order walk cannot verify anything (PR #327 B1).
                # Closing it buries the widget; that re-seat must not count as a fight (M1).
                self._band_return_pending_ts = time.monotonic()
                self.note_on_top_unverified()
                self._log_deferral(
                    "tb-band", "Burial check deferred: the taskbar is in Z-band %s (Start / Task View).",
                    raised)
                return False
            above = self._is_above_in_zorder(hwnd, tb)
            if above is None:
                self.note_on_top_unverified()
                return False
            if above:
                self._burial_fresh = None   # any earlier burial is over (fight window)
                if self._reseat_foreground is None:
                    # Seed the Show desktop baseline once, so the very first click is a switch too.
                    seed = self._foreground_snapshot()
                    if seed[0]:
                        self._reseat_foreground = seed
                now = time.monotonic()
                if self._on_top_since is None or now - self._last_on_top_ts > _ON_TOP_MAX_GAP_S:
                    self._on_top_since = now
                elif (self._reseat_attempts or self._last_reseat_ts) and \
                        now - self._on_top_since >= _RESEAT_HEALTHY_S:
                    # The last re-seat held: retire the escalation, so the next burial
                    # recovers at once and logs at INFO again.
                    self.reset_reseat_state()
                    self._on_top_since = now
                self._last_on_top_ts = now
                return False
            self._on_top_since = None
            return True
        except Exception as e:
            self.note_on_top_unverified()
            self._logger.debug("Buried-behind-taskbar check failed: %s", e)
            return False

    def note_on_top_unverified(self) -> None:
        """
        A check that could not confirm the widget is on top (hidden, a fullscreen app, our
        own menu open, ...) breaks the continuous on-top stretch that retires the backoff -
        otherwise a hide/show in the middle of a fight would count as "held" (#327 review).
        """
        self._on_top_since = None

    def reseat_above_taskbar(self) -> bool:
        """
        Re-insert the widget directly above its taskbar in Z-order (pasharm's insertion
        point): hWndInsertAfter = the window right above the taskbar, or HWND_TOPMOST when
        the taskbar is first in the Z-order. Flags: NOMOVE | NOSIZE | NOACTIVATE |
        NOOWNERZORDER - never moves, never takes focus, never drags the taskbar's owner
        cluster (#200). This is the ONE #327 seat for every docked widget.

        Because everything already above the taskbar stays above the widget, this cannot
        clip an open menu, jump list or flyout, and it never lifts the widget over a
        fullscreen app: the shell drops the taskbar out of the topmost band under one, and
        the re-seat refuses to follow it there.

        Guards, in order (each one defers; the next event or the 1 s tick retries):
        backoff -> taskbar not topmost -> taskbar out of its normal Z-band -> widget in another
        Z-band -> already seated. The backoff applies only to a burial found within the fight
        window of our last re-seat; a fresh burial, the Start / Task View band return and a
        foreground switch to / from the taskbar or desktop (Show desktop) skip it and charge
        nothing. If SetWindowPos refuses the neighbour with
        Access denied, see _reseat_after_access_denied.

        A left-anchored widget (the `pin_left_edge` pin) gets the SAME seat - there is no
        pinned special case (2.2.2 review): Z-order does not depend on x, so the insertion
        above the taskbar is already right for it, and the regular placement pass (the 1 s
        refresh, every re-placement) re-derives the anchored spot from the current bar
        layout and puts the widget back AT its anchor afterwards. A bare HWND_TOPMOST
        re-assert instead would be the #200 bug - it pulls the owner cluster above open
        menus / jump lists and skips the band checks.

        Returns True when the widget was actually re-seated.
        """
        try:
            hwnd = int(self._state.widget.winId())
            if not hwnd or not win32gui.IsWindow(hwnd):
                return False
            now = time.monotonic()
            # The burial the shell leaves behind when Start / Task View closes: re-seat at once
            # and charge nothing, or quick repeated Win+Tab escalates the backoff (M1).
            band_return = bool(self._band_return_pending_ts) and                 now - self._band_return_pending_ts <= _BAND_RETURN_GRACE_S
            # Show desktop, either way: the foreground moved to / from the taskbar or the desktop
            # since our last re-seat. A person did that - re-seat at once, charge nothing, and do
            # not count it toward the fresh-burial rate cap: ~13 clicks in 8 s tripped the cap and
            # every later click left the widget under the taskbar for the 1-60 s backoff (owner,
            # rc.7 / rc.8). A re-burier that leaves the foreground alone is classified as before.
            foreground = self._foreground_snapshot()
            shell_switch = not band_return and self._shell_foreground_switch(foreground)
            # The same click can bury it again with the foreground already settled (the taskbar
            # takes the click, the desktop follows): a few burials right after a switch re-seat
            # are free as well, so the second one is not charged as a fight.
            switch_grace = not (band_return or shell_switch) and self._switch_grace_left > 0 and \
                now - self._switch_grace_ts <= _SHOW_DESKTOP_GRACE_S
            exempt = shell_switch or switch_grace
            # Fight window: a burial first seen more than _BURIAL_FIGHT_WINDOW_S after our last
            # re-seat is a fresh one (Win10 buries the widget on every maximize AND restore) -
            # immediate and free, whatever window an earlier fight left behind. Classified once
            # per burial: while we sit out a backoff we are not re-seating, so a later check of
            # the SAME burial must stay a fight.
            if self._burial_fresh is None and not exempt:
                fresh = bool(self._last_acted_reseat_ts) and \
                    now - self._last_acted_reseat_ts > _BURIAL_FIGHT_WINDOW_S
                times = self._fresh_reseat_times
                if fresh and not self._fresh_rate_capped and len(times) == times.maxlen and \
                        now - times[0] < _BURIAL_FRESH_RATE_WINDOW_S:
                    # Faster than a person buries it: a periodic re-burier just outside the
                    # fight window, or a fight only the 1 s tick sees. Charge it from here on.
                    self._fresh_rate_capped = True
                    self._logger.info("Widget buried %d times in %.0fs - treating further burials as a "
                                "fight (backoff) until it stays on top.",
                                len(times) + 1, now - times[0])
                self._burial_fresh = fresh and not self._fresh_rate_capped
            fresh = bool(self._burial_fresh)
            delay = self._reseat_delay()
            if not (band_return or exempt or fresh) and self._last_reseat_ts and \
                    (now - self._last_reseat_ts) < delay:
                self._log_deferral("backoff", "Re-seat deferred: backoff (%.0fs window).", delay)
                return False
            tb = self._docked_taskbar_hwnd(hwnd)
            if not tb:
                return False
            if not (win32gui.GetWindowLong(tb, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST):
                # A fullscreen app (or anything else) took the taskbar out of the topmost band:
                # following it down would put the widget under that window - leave it alone.
                self._log_deferral("tb-not-topmost", "Re-seat deferred: the taskbar is not topmost.")
                return False
            raised = self._taskbar_band_raised(tb, now)
            if raised is not None:
                self._log_deferral(
                    "tb-band", "Re-seat deferred: the taskbar is in Z-band %s (Start / Task View).", raised)
                return False
            # The left-anchor pin gets NO special case here (2.2.2 review): a bare
            # SetWindowPos(HWND_TOPMOST) without SWP_NOOWNERZORDER on a taskbar-owned window pulls
            # the owner cluster above open menus / jump lists - the #200 bug - and it skipped the
            # band checks. Z-order does not depend on x, so the #327 seat below is already right
            # for a pinned widget too; the regular placement pass (the 1 s refresh, every
            # re-placement) re-derives the anchored spot from the current bar layout and puts the
            # widget back AT its anchor afterwards.
            own_band, tb_band = _window_band(hwnd), _window_band(tb)
            if own_band is not None and tb_band is not None and own_band != tb_band:
                self._log_deferral(
                    "band", "Re-seat deferred: taskbar is in Z-band %s, the widget in %s.",
                    tb_band, own_band)
                return False
            prev = int(win32gui.GetWindow(tb, _GW_HWNDPREV) or 0)
            if prev == hwnd:
                self._burial_fresh = None
                return False  # already directly above the taskbar
            insert_after = prev if prev else win32con.HWND_TOPMOST
            try:
                win32gui.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, _RESEAT_SWP_FLAGS)
            except Exception as e:
                if prev and not win32gui.IsWindow(prev):
                    # The window above the taskbar (often a transient tooltip) was destroyed
                    # between GetWindow and SetWindowPos. Benign: no backoff charged, the
                    # next Z-order event or tick retries against the new neighbour.
                    self._logger.debug("Re-seat raced a closing window (%s) - retrying on the next check.", e)
                    return False
                if not (prev and _is_access_denied(e)):
                    raise
                if not self._reseat_after_access_denied(hwnd, tb, prev, tb_band):
                    return False   # not charged; the next check retries
            self._last_acted_reseat_ts = now
            if foreground[0]:
                self._reseat_foreground = foreground   # a failed read keeps the last good one
            self._burial_fresh = None
            self._access_denied_logged = False
            self._deferral_logged = None
            if exempt:
                if shell_switch:
                    self._switch_grace_ts = now
                    self._switch_grace_left = _SHOW_DESKTOP_GRACE_REBURIALS
                else:
                    self._switch_grace_left -= 1
                self._log_recovery(now, "Widget re-seated above the taskbar after a switch to / from the "
                                        "desktop or taskbar (no backoff charged).")
                return True
            if band_return:
                self._band_return_pending_ts = 0.0   # consumed; the backoff is untouched
                self._logger.debug("Widget re-seated above the taskbar after Start / Task View closed "
                             "(no backoff charged).")
                return True
            if fresh:
                self._fresh_reseat_times.append(now)
                self._log_recovery(now, "Widget re-seated above the taskbar after a fresh burial "
                                        "(no backoff charged).")
                return True
            self._last_reseat_ts = now
            self._reseat_attempts = min(self._reseat_attempts + 1, _RESEAT_BACKOFF_EXP_CAP + 1)
            self._deferral_logged = None
            self._log_recovery(now, "Widget re-seated above the taskbar (attempt %d).", self._reseat_attempts)
            return True
        except Exception as e:
            self._logger.error("Failed to re-seat the widget above the taskbar: %s", e)
            return False

    @staticmethod
    def _foreground_snapshot() -> Tuple[int, str]:
        """(hwnd, class name) of the foreground window; (0, "") when there is none or it fails."""
        try:
            fg = int(win32gui.GetForegroundWindow() or 0)
            return (fg, str(win32gui.GetClassName(fg))) if fg else (0, "")
        except Exception:
            return 0, ""

    def _shell_foreground_switch(self, foreground: Tuple[int, str]) -> bool:
        """
        True when the foreground is another window than at our last acted re-seat and the taskbar
        or the desktop is on either side of that switch: Show desktop (app -> desktop and back), a
        click on the taskbar or the desktop. A person caused it, and each switch buys at most ONE
        free re-seat (the snapshot is re-taken on every re-seat), so a re-burier that leaves the
        foreground alone still meets the fight window, the rate cap and the backoff.
        """
        last = self._reseat_foreground
        if last is None or not foreground[0] or foreground[0] == last[0]:
            return False
        return foreground[1] in _SHELL_FOREGROUND_CLASSES or last[1] in _SHELL_FOREGROUND_CLASSES

    def _reseat_after_access_denied(self, hwnd: int, tb: int, prev: int,
                                    tb_band: Optional[int]) -> bool:
        """
        SetWindowPos refused to insert the widget after `prev` with ERROR_ACCESS_DENIED
        (pasharm, Win10: 4x in 1.6 s, nothing elevated open). The likely cause is that `prev`
        - often a hidden explorer tooltip - sits in another Z-band than the taskbar (he saw
        band 1 and band 16 tooltips right above it). Only reached after that failure, so the
        normal re-seat path is unchanged.

        Fallback: insert after the first window above the taskbar that is in the TASKBAR'S
        band. Every same-band window that was above the taskbar (open menus, jump lists, the
        #200 guarantee) stays above the widget; the windows skipped are in other bands, whose
        order against a band-1 window the bands decide anyway. If no window above is in the
        taskbar's band, HWND_TOPMOST puts the widget at the top of its own band - which, with
        nothing of that band above the taskbar, is the same seat. When the bands are unknown
        (no API, a call fails) or the walk runs out, it does not guess: nothing moves, nothing
        is charged, the next check retries. One INFO line per burial episode names `prev`.

        Returns True when the widget was re-seated.
        """
        target = None
        if tb_band is not None:
            cur = tb
            for _ in range(_ZORDER_WALK_LIMIT):
                cur = int(win32gui.GetWindow(cur, _GW_HWNDPREV) or 0)
                if not cur:
                    target = win32con.HWND_TOPMOST
                    break
                if cur == hwnd:
                    continue
                band = _window_band(cur)
                if band is None:
                    break
                if band == tb_band:
                    target = cur
                    break
        if target == prev:
            target = None   # the refused window IS in the taskbar's band: nothing safer to try
        outcome = "not retried (no safe neighbour)"
        ok = False
        if target is not None:
            try:
                win32gui.SetWindowPos(hwnd, target, 0, 0, 0, 0, _RESEAT_SWP_FLAGS)
                ok = True
                outcome = ("re-seated at the top of the taskbar's band"
                           if target == win32con.HWND_TOPMOST
                           else "re-seated after the first window in the taskbar's band")
            except Exception as e2:
                outcome = "fallback also failed (%s)" % (e2,)
        if not self._access_denied_logged:
            self._access_denied_logged = True
            try:
                prev_class = win32gui.GetClassName(prev)
            except Exception:
                prev_class = "?"
            self._logger.info("Re-seat refused (Access denied) inserting after window class %r, "
                        "Z-band %s (taskbar Z-band %s): %s.",
                        prev_class, _window_band(prev), tb_band, outcome)
        return ok

    def _log_recovery(self, now: float, debug_msg: str, *args) -> None:
        """
        Log a re-seat: INFO for the first one of an episode, DEBUG for the rest (#327). A re-seat
        within _BURIAL_LOG_SETTLE_S of the widget docking or of a tray change is the shell laying
        the taskbar out, not a burial worth a support-bundle line: DEBUG, and the INFO line stays
        for the next real one (rc.2 W8 - a startup false burial or a tray-icon arrival used it up).
        """
        settling = bool(self._layout_settle_ts) and now - self._layout_settle_ts < _BURIAL_LOG_SETTLE_S
        if self._first_recovery_logged or settling:
            self._logger.debug(debug_msg + (" (taskbar settling after a dock / tray change)" if settling else ""),
                         *args)
            return
        self._logger.info("Widget recovered from taskbar burial - re-seated directly above the taskbar.")
        self._first_recovery_logged = True
        self._recovery_info_ts = now

    def note_layout_settle(self, reason: str = "") -> None:
        """
        The widget just docked (owner set) or the tray rect changed: the shell is re-laying the
        taskbar, and a burial now is part of that (rc.2 W8). Starts the settle window; an INFO
        recovery logged just BEFORE it (the tray-icon arrival buries the widget first, the tray rect
        changes on the next ~1 s refresh) is handed back, so the next real burial logs at INFO.
        """
        now = time.monotonic()
        self._layout_settle_ts = now
        if self._first_recovery_logged and self._recovery_info_ts and \
                now - self._recovery_info_ts < _BURIAL_LOG_SETTLE_S:
            self._first_recovery_logged = False
            self._logger.debug("The last burial recovery came with a %s - the next one logs at INFO again.",
                         reason or "layout change")

    def _log_deferral(self, reason: str, msg: str, *args) -> None:
        """DEBUG-log a deferred re-seat once per (reason, backoff window), not once per tick."""
        key = (reason, self._last_reseat_ts)
        if self._deferral_logged != key:
            self._deferral_logged = key
            self._logger.debug(msg, *args)

    def _reseat_delay(self) -> float:
        """Seconds of quiet required before the next re-seat: 0 first, then doubling, capped."""
        if not self._last_reseat_ts:
            return 0.0
        return min(_RESEAT_BACKOFF_BASE_S * (2 ** min(self._reseat_attempts - 1, _RESEAT_BACKOFF_EXP_CAP)),
                   _RESEAT_BACKOFF_MAX_S)
