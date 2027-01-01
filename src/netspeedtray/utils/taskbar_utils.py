"""
Taskbar Utilities for Windows System Integration.

Provides functions and data structures for detecting taskbar properties such as
position, visibility, state, associated screen, DPI, and system tray location.
Relies on Windows API calls via pywin32 and ctypes.
"""

import os
import logging
import ctypes
import threading
import time
from ctypes import wintypes, windll, byref, Structure
import dataclasses
from dataclasses import dataclass
from typing import Tuple, Optional, List, Any, Dict
import psutil

# Win32 Imports
import win32gui
import win32api
import win32con
import win32process
from win32con import (
    MONITOR_DEFAULTTONEAREST, MONITORINFOF_PRIMARY
)

# Qt Imports
from PyQt6.QtCore import QRect
from PyQt6.QtGui import QScreen


class _NativeMSG(ctypes.Structure):
    """The Win32 MSG layout the app's native event filters share (one definition;
    must not be rebuilt per call - see system_events / the widget's shutdown filter)."""
    _fields_ = [
        ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
        ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t),
        ("time", wintypes.DWORD), ("pt_x", wintypes.LONG), ("pt_y", wintypes.LONG),
    ]

from PyQt6.QtWidgets import QApplication

from netspeedtray import constants
from netspeedtray.utils import dwm
# Screen names are logged pseudonymized: the support bundle's MANIFEST promises
# no display names ship (v2.1.5 item 7).
from netspeedtray.utils.config import stable_pseudonym

logger = logging.getLogger("NetSpeedTray.TaskbarUtils")
# Monitor handles whose DPI query failed once: the fallback warning is logged once per handle.
# (No DPI VALUE cache: an HMONITOR survives a live display-scale change, so a cached scale went stale
# until restart - the rc.2 live-DPI bugs. GetDpiForMonitor is a cheap user-mode call.)
_logged_warnings: set = set()


def get_process_name_from_hwnd(hwnd: int) -> Optional[str]:
    """Gets the executable name of the process that owns the given window handle."""
    try:
        if not hwnd or not win32gui.IsWindow(hwnd):
            return None
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid == 0:
            return None
        process = psutil.Process(pid)
        return process.name().lower()
    except (psutil.NoSuchProcess, psutil.AccessDenied, win32gui.error):
        return None # Gracefully handle cases where process info isn't available
    except Exception as e:
        logger.error(f"Error getting process name for HWND {hwnd}: {e}")
        return None


# Windows API Structures
class RECT(ctypes.Structure):
    """Ctypes structure representing a Windows RECT."""
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class APPBARDATA(ctypes.Structure):
    """Ctypes structure for SHAppBarMessage function (used for auto-hide state)."""
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uCallbackMessage", wintypes.UINT),
        ("uEdge", wintypes.UINT),
        ("rc", RECT),
        ("lParam", wintypes.LPARAM),
    ]


def find_tasklist_rect(taskbar_hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """
    Finds the bounding rectangle of the task list (running app icons) area on the taskbar.

    This is the most reliable way to determine the left-hand boundary for our widget.
    """
    try:
        # The hierarchy is Shell_TrayWnd -> ReBarWindow32 -> MSTaskSwWClass -> ToolbarWindow32
        rebar_hwnd = win32gui.FindWindowEx(taskbar_hwnd, 0, "ReBarWindow32", None)
        if not rebar_hwnd:
            return None
        
        tasklist_hwnd = win32gui.FindWindowEx(rebar_hwnd, 0, "MSTaskSwWClass", None)
        if not tasklist_hwnd:
            return None
        
        # The final container for the icons is a ToolbarWindow32
        toolbar_hwnd = win32gui.FindWindowEx(tasklist_hwnd, 0, "ToolbarWindow32", None)
        if not toolbar_hwnd:
            return None
            
        return win32gui.GetWindowRect(toolbar_hwnd)
    except Exception as e:
        logger.error(f"Error finding tasklist rect for taskbar HWND {taskbar_hwnd}: {e}")
        return None


def _rebar_band_count(rebar_hwnd: int) -> Optional[int]:
    """How many bands the taskbar's ReBarWindow32 holds (RB_GETBANDCOUNT), or None when it doesn't
    answer within REBAR_BAND_COUNT_TIMEOUT_MS or the call fails. The message carries no pointers, so
    it is safe to send into Explorer's process."""
    try:
        _rc, count = win32gui.SendMessageTimeout(
            rebar_hwnd, constants.layout.REBAR_GETBANDCOUNT_MSG, 0, 0,
            win32con.SMTO_ABORTIFHUNG, constants.layout.REBAR_BAND_COUNT_TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001 - a timeout / hung Explorer: infer nothing
        logger.debug("RB_GETBANDCOUNT failed for ReBar %s: %s", rebar_hwnd, e)
        return None
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def find_toolbar_bands_rect(taskbar_hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """
    Physical-px union of the classic taskbar toolbars (Desktop, Links, Address, a folder toolbar) that
    sit AFTER the task list - between the app buttons and the tray - or None (#324, rc.2 F12;
    best-effort, Windows 10). Each toolbar is a ReBarWindow32 band beside the MSTaskSwWClass one; the
    widget hugs the tray, so it was drawn over them.

    Windows 11 has no taskbar toolbars: its ReBarWindow32 holds MSTaskSwWClass only (probed on
    26200), so this is None there and nothing changes. A band before the task list (dragged to the
    start of the bar) is left out: the widget never sits there.

    The rect starts where the task band ENDS, not at a toolbar child window: the ReBar draws each
    band's gripper and title ("Desktop", "Links") itself, outside the child, so hugging the child put
    the widget on the title (2.2.1). And a band whose child is hidden or empty (collapsed to its title
    and chevron) still takes the room between the task band and the ReBar's end - that gap counts too,
    but only when the ReBar reports more than one band (RB_GETBANDCOUNT; Win11's says 1).
    """
    try:
        rebar = win32gui.FindWindowEx(taskbar_hwnd, 0, "ReBarWindow32", None)
        if not rebar:
            return None
        tasksw = win32gui.FindWindowEx(rebar, 0, "MSTaskSwWClass", None)
        if not tasksw:
            return None
        task = valid_rect(tuple(win32gui.GetWindowRect(tasksw)))
        if task is None:
            return None
        vertical = (task[3] - task[1]) > (task[2] - task[0])
        tol = constants.layout.TOOLBAR_BAND_ADJACENCY_TOLERANCE_PX
        task_end = task[3] if vertical else task[2]
        # Where each band after the task list ends, along the bar.
        ends = []
        child = win32gui.FindWindowEx(rebar, 0, None, None)
        for _ in range(constants.layout.TOOLBAR_BAND_SCAN_LIMIT):
            if not child:
                break
            if child != tasksw and win32gui.IsWindowVisible(child):
                r = valid_rect(tuple(win32gui.GetWindowRect(child)))
                if r is not None and ((r[1] >= task[3] - tol) if vertical else (r[0] >= task[2] - tol)):
                    ends.append(r[3] if vertical else r[2])
            child = win32gui.FindWindowEx(rebar, child, None, None)
        try:
            bar = valid_rect(tuple(win32gui.GetWindowRect(rebar)))
        except Exception:  # noqa: BLE001 - the child scan alone decides
            bar = None
        if bar is not None:
            bar_end = bar[3] if vertical else bar[2]
            # The task band fills the ReBar to its end unless bands follow it (Win11: both 1136). The
            # gap alone is geometry only - believed when the ReBar itself says it holds more bands.
            if (bar_end - task_end > constants.layout.TOOLBAR_BAND_MIN_GAP_PX
                    and (_rebar_band_count(rebar) or 0) > 1):
                ends.append(bar_end)
        if not ends:
            return None
        end = max(ends)
        if end <= task_end:
            return None
        if vertical:
            return (task[0], task_end, task[2], end)
        return (task_end, task[1], end, task[3])
    except Exception as e:
        logger.debug("Toolbar band scan failed for taskbar HWND %s: %s", taskbar_hwnd, e)
        return None


def valid_rect(rect: Any) -> Optional[Tuple[int, int, int, int]]:
    """``rect`` as a ``(left, top, right, bottom)`` tuple when it is a real, non-empty rect, else None.

    The side-bar placement reads several optional rects (apps extent, Widgets button, tasklist);
    a mocked or half-built TaskbarInfo can carry anything there, and an empty rect means "absent"."""
    if not isinstance(rect, (tuple, list)) or len(rect) != 4:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in rect):
        return None
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        return None
    return (left, top, right, bottom)


# --- Qt screen <-> physical (Win32) coordinates ---------------------------------------------------
# How Qt 6 on Windows reports a screen (per-monitor-v2 DPI aware, the default
# HighDpiScaleFactorRoundingPolicy.PassThrough, so devicePixelRatio() == the monitor's DPI / 96):
# QScreen.geometry() keeps the monitor's NATIVE origin and divides only its SIZE by the scale
# (QHighDpi::fromNativeScreenGeometry: QRect(native.topLeft(), native.size() / factor)). A 3840x2160
# monitor at 150 % placed above a laptop panel, at physical (0, -2160), is reported as
# QRect(0, -2160, 2560, 1440) - NOT (0, -1440, ...). Logical points inside it map the same way, around
# that origin: logical = origin + (physical - origin) / factor. So:
# - a screen's physical rect is (left, top, left + width * dpr, top + height * dpr) - multiplying the
#   ORIGIN by the scale too (the code before #373) puts every non-primary scaled monitor somewhere
#   else, and a taskbar on it matched no screen at all (relu616 on #373: the preferred extended monitor
#   read as taskbar-less, so the widget free-floated above its bar);
# - physical / scale is a logical coordinate only on a screen whose origin is 0 on that axis (the
#   primary, always at the virtual-desktop origin).

def qt_screen_native_rect(screen: Any) -> Optional[Tuple[int, int, int, int]]:
    """``screen``'s physical-px rect (left, top, right, bottom), derived from Qt's per-screen geometry
    as described above, or None when it can't be read."""
    try:
        geo = screen.geometry()
        dpr = float(screen.devicePixelRatio()) or 1.0
        left, top = int(geo.left()), int(geo.top())
        return valid_rect((left, top, left + int(round(geo.width() * dpr)),
                           top + int(round(geo.height() * dpr))))
    except Exception:  # noqa: BLE001 - a mocked / dying screen
        return None


def physical_to_logical(value: float, origin: float, scale: float) -> float:
    """A physical coordinate on one axis of a screen whose Qt origin on that axis is ``origin``, in
    Qt logical px (see above). With ``origin`` 0 this is exactly ``value / scale``."""
    scale = scale if scale and scale > 0 else 1.0
    return origin + (value - origin) / scale


def screen_origin(taskbar_info: Any) -> Tuple[float, float]:
    """``(x, y)``: the Qt origin of ``taskbar_info``'s screen (QScreen.geometry().topLeft()), what its
    physical rects convert around; (0, 0) - the primary's, where physical / scale is exact - when it
    can't be read (no screen, a mocked one)."""
    try:
        geo = taskbar_info.get_screen().geometry()
        x, y = geo.left(), geo.top()
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (x, y)):
            return float(x), float(y)
    except Exception:  # noqa: BLE001
        pass
    return 0.0, 0.0


def monitor_device_name_for_hwnd(hwnd: Optional[int]) -> Optional[str]:
    """The GDI device name (``\\\\.\\DISPLAY2``) of the monitor ``hwnd`` is on - what Qt reports as
    ``QScreen.name()`` on Windows - or None (no such window, any API failure)."""
    if not hwnd:
        return None
    try:
        monitor = win32api.MonitorFromWindow(int(hwnd), MONITOR_DEFAULTTONEAREST)
        if not monitor:
            return None
        name = win32api.GetMonitorInfo(monitor).get("Device")
        return name if isinstance(name, str) and name else None
    except Exception:  # noqa: BLE001 - fail-safe: geometry decides instead
        return None


def find_screen_for_taskbar(tb_rect_phys: Tuple[int, int, int, int], device_name: Optional[str] = None,
                            screens: Optional[List[Any]] = None,
                            primary: Optional[Any] = None) -> Optional[Any]:
    """The QScreen a taskbar (physical rect ``tb_rect_phys``) belongs to.

    1. ``device_name`` (the taskbar window's monitor, ``monitor_device_name_for_hwnd``) equal to a
       screen's ``name()``: exact, and independent of any coordinate maths (#373).
    2. The largest overlap between the bar and each screen's PHYSICAL rect (``qt_screen_native_rect``).
    3. The screen whose physical rect contains the bar's centre.
    4. The primary screen.
    """
    if screens is None:
        screens = QApplication.screens()
    if primary is None:
        primary = QApplication.primaryScreen()
    if device_name:
        for screen in screens:
            try:
                if screen.name() == device_name:
                    return screen
            except Exception:  # noqa: BLE001
                continue
    rect = valid_rect(tuple(tb_rect_phys) if tb_rect_phys is not None else None)
    if rect is not None:
        best, best_area = None, 0
        for screen in screens:
            phys = qt_screen_native_rect(screen)
            if phys is None:
                continue
            w = min(rect[2], phys[2]) - max(rect[0], phys[0])
            h = min(rect[3], phys[3]) - max(rect[1], phys[1])
            area = w * h if w > 0 and h > 0 else 0
            if area > best_area:
                best, best_area = screen, area
        if best is not None:
            return best
        cx, cy = (rect[0] + rect[2]) / 2.0, (rect[1] + rect[3]) / 2.0
        for screen in screens:
            phys = qt_screen_native_rect(screen)
            if phys is not None and phys[0] <= cx <= phys[2] and phys[1] <= cy <= phys[3]:
                return screen
    return primary


def find_apps_rect(taskbar_hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """The Win11 Start-to-last-app span from the classic HWNDs: ``MSTaskSwWClass`` (else its
    ``ReBarWindow32`` parent), physical px, or None.

    Only a FALLBACK for ``apps_extent``: probed live on Win11 26200 (2026-10-21) the rect stopped at
    the 10th of 12 app buttons (651..1136 while UIA put the last button at 1225..1269) - Explorer
    no longer resizes these XAML-era HWNDs as buttons come and go. The UIA union
    (``request_taskbar_layout_probe``) is the real source. Unlike ``find_tasklist_rect`` this needs
    no ``ToolbarWindow32`` (which Win11 doesn't have), and it is never used on horizontal bars, so
    it can't trigger their app-icon safe-zone snap."""
    try:
        rebar = win32gui.FindWindowEx(taskbar_hwnd, 0, "ReBarWindow32", None)
        if not rebar:
            return None
        tasksw = win32gui.FindWindowEx(rebar, 0, "MSTaskSwWClass", None)
        return valid_rect(tuple(win32gui.GetWindowRect(tasksw or rebar)))
    except Exception as e:  # noqa: BLE001 - fail-safe: no rect
        logger.debug("apps rect lookup failed for taskbar HWND %s: %s", taskbar_hwnd, e)
        return None


# --- Side-taskbar layout probe (apps extent + Widgets button) ------------------------------------
# Where the app buttons and the Widgets button sit on a SIDE taskbar decides where the widget goes
# (PositionManager side placement). Win11's buttons live in a XAML island, so the truth comes from
# UI Automation (utils/uia_widgets.query_taskbar_layout, in-process, ~10 ms cross-process) on a
# background thread. Unlike the #200 Widgets probe this one has NO periodic refresh: it is requested
# at startup, on a dock change, on Reset position, and - as re-checks that KEEP the last result until
# the new one lands (``keep_last``) - when core/side_bar_watcher predicts the app group reaching the
# widget or sees the icon alignment flip. On a TOP/BOTTOM bar only the #24 app-button yield
# (core/app_overlap_yield.py) runs it - keep_last re-checks that read the contiguous app group; the
# only thing the horizontal placement takes from it is the Widgets button's box, and only when that
# button sits beside the tray (PositionCalculator._clear_of_widgets_button).
_layout_lock = threading.Lock()
# Notified (under _layout_lock) whenever a probe lands or a request ends: wait_for_taskbar_layout.
_layout_landed = threading.Condition(_layout_lock)
# gen: bumped by every request (a result for an older gen is dropped); running: a worker thread is
# alive (at most one at a time - repeated requests re-run it instead of piling up threads);
# started: monotonic time of the current gen's request, for the timeout.
# group: the contiguous Start-led button run (uia_widgets.app_group_from_elements), for consumers that
# must not count far-away buttons; landed: how many probe results have landed (a sequence number).
_layout_state: dict = {"hwnd": 0, "apps": None, "widgets": None, "group": None, "overflow": None,
                       "widgets_content": None,
                       "bar": None, "pending": False,
                       "done": False, "gen": 0, "running": False, "started": 0.0}
# A UIA call into a hung Explorer can block for a long time. Past this, the request counts as
# finished WITHOUT a result (placement goes final on the classic HWND rect); a late result is dropped.
LAYOUT_PROBE_TIMEOUT_S = 5.0

# The last LANDED layout per taskbar HWND (#373). ``_layout_state`` is one slot - the taskbar whose probe
# was requested last - so with "Show on all taskbars" (#229/#434) every mirror's probe used to evict the
# others': the main widget's bar (and each mirror's) flipped to "no layout known" whenever another bar
# was probed, and its Widgets-button box came and went. A bar that is not in the slot now answers from
# here: its own last result, never another bar's. Bounded like _probed_tray (least recently landed goes
# first); an Explorer restart brings new HWNDs, so an old bar's entry is never answered for a new bar.
_layout_by_hwnd: dict = {}
_LAYOUT_BY_HWND_MAX = 16
# A cached (out-of-slot) result older than this no longer answers for the APP buttons (apps, group,
# overflow, bar) - they come and go all the time; the classic HWND rect / "unknown" answers instead, as
# for a bar out of the slot before #373. The Widgets box (and its content) is KEPT: it only changes with
# the weather text or the Widgets toggle, and dropping it moved a side-bar mirror from above the weather
# button onto it 90 s after launch (#473 VM run: DISPLAY2 at 150 %, right bars, weather on). A box the
# user turned off is dropped at once instead (the TaskbarDa check). Three background-refresh periods: a
# bar that is refreshed (every tray-less bar a widget or mirror docks on) never ages out.
LAYOUT_CACHE_MAX_AGE_S = 3 * constants.timeouts.TRAYLESS_BAR_LAYOUT_REFRESH_S
_APP_ENTRY_KEYS = ("apps", "group", "overflow")   # "bar" stays: taskbar_layout_matches_bar
# Background probes (request_background_layout_probe): bars to probe into _layout_by_hwnd once the slot
# has nothing pending, oldest first. They never take the slot or its gen.
_layout_background: list = []
# Slot requests superseded by another bar's before their probe started (moved to _layout_background):
# HWND -> when the request was made. taskbar_layout_snapshot reports them pending until that background
# probe lands, or LAYOUT_PROBE_TIMEOUT_S after the request - as if the slot had kept them.
_layout_superseded: dict = {}
_LAYOUT_ENTRY_KEYS = ("apps", "widgets", "group", "overflow", "widgets_content", "bar", "bar_shape")
# A process-wide sequence number for landed probes: each entry carries the number of its landing, and
# taskbar_layout_landed_count answers it PER BAR - a reseeded or timed-out request never moves it, so a
# cached result can never pass for a fresh landing.
_landing_seq = 0


def _store_landed_layout(taskbar_hwnd: int, entry: dict) -> None:
    """Remember a FRESH probe result for ``taskbar_hwnd`` (caller holds _layout_lock).

    Also the bar's LAST SEEN Widgets box (``last_widgets`` / ``last_widgets_content``). A probe that
    finds no button while its presence is unsure - Widgets turned off in Settings, or turned back on
    less than WIDGETS_REENABLE_GRACE_S ago (Explorer may not have drawn it yet) - is marked
    ``interim``: once Widgets is on, reads answer that last seen box until a probe sees the button
    again (#473 VM re-check: turned back on, the mirrors sat on the weather text for ~17 s, until
    the next 30 s refresh, because the probes made while it was off had found no button)."""
    global _landing_seq
    h = int(taskbar_hwnd)
    prev = _layout_by_hwnd.pop(h, None)             # re-inserted last: least recently landed is first
    if len(_layout_by_hwnd) >= _LAYOUT_BY_HWND_MAX:
        _layout_by_hwnd.pop(next(iter(_layout_by_hwnd)))
    _landing_seq += 1
    stored = {k: entry.get(k) for k in _LAYOUT_ENTRY_KEYS}
    # probe_start: when this result's UIA call began (taskbar_layout_landed_since).
    stored.update(ts=time.monotonic(), seq=_landing_seq, interim=False, probe_start=entry.get("probe_start"))
    if stored["widgets"] is not None:
        stored.update(last_widgets=stored["widgets"], last_widgets_content=stored["widgets_content"])
    else:
        last = prev.get("last_widgets") if prev else None
        stored.update(last_widgets=last,
                      last_widgets_content=prev.get("last_widgets_content") if prev else None,
                      interim=last is not None and _widgets_presence_unsure())
    _layout_by_hwnd[h] = stored


# _widgets_toggle_on's last answer and when it was read: it is asked 10-30 times per bar per tick (many
# under _layout_lock), and the toggle only changes when the user flips it in Settings.
_widgets_toggle_memo: Tuple[Optional[float], bool] = (None, True)   # (read at, on): one assignment


def _widgets_toggle_on() -> bool:
    """Taskbar settings > Widgets is on (TaskbarDa, a microsecond registry read), memoised for
    WIDGETS_TOGGLE_MEMO_S. Its own name so the test suite can pin it without replacing the registry
    reader its own tests exercise."""
    global _widgets_toggle_memo
    now = time.monotonic()
    at, on = _widgets_toggle_memo                  # one read of one tuple: never a torn pair
    if at is not None and 0.0 <= now - at < constants.timeouts.WIDGETS_TOGGLE_MEMO_S:
        return on
    on = _widgets_button_enabled()
    _widgets_toggle_memo = (now, on)               # one assignment
    return on


# The Widgets toggle as last seen by widgets_toggle_generation(): ``gen`` counts flips (a docked
# widget re-probes its bar on each), ``on_at`` is when it was last turned ON.
_widgets_flip: dict = {"on": None, "gen": 0, "on_at": None}


def widgets_toggle_generation() -> Tuple[int, Optional[float]]:
    """``(flips, last_turned_on_at)`` of Taskbar settings > Widgets, read now (a microsecond registry
    read). PositionManager polls it each tick for a tray-less bar and re-probes on a flip (#473)."""
    on = _widgets_toggle_on()
    with _layout_lock:
        prev = _widgets_flip["on"]
        if prev is not None and on != prev:
            _widgets_flip["gen"] += 1
            if on:
                _widgets_flip["on_at"] = time.monotonic()
        _widgets_flip["on"] = on
        return _widgets_flip["gen"], _widgets_flip["on_at"]


def _widgets_presence_unsure() -> bool:
    """A probe that finds no Widgets button may be wrong: the toggle is off, or was turned on less than
    WIDGETS_REENABLE_GRACE_S ago."""
    if not _widgets_toggle_on():
        return True
    on_at = _widgets_flip.get("on_at")
    return on_at is not None and time.monotonic() - on_at < constants.timeouts.WIDGETS_REENABLE_GRACE_S


def _interim_live(entry: Optional[dict]) -> bool:
    """``entry``'s stand-in box (the last seen one, after Widgets was turned back on) still answers:
    until a probe confirms or replaces it, and at most WIDGETS_INTERIM_MAX_S after the toggle came
    back on - a button that moved while it was off (alignment changed) must not linger. Every docked
    tray-less bar is re-probed at the grace's end, well inside that bound."""
    if entry is None or not entry.get("interim"):
        return False
    on_at = _widgets_flip.get("on_at")
    return on_at is not None and time.monotonic() - on_at <= constants.timeouts.WIDGETS_INTERIM_MAX_S


def _widgets_of(entry: Optional[dict], key: str, value: Any) -> Any:
    """The Widgets ``key`` ("widgets" / "widgets_content") to answer for a bar: None while Widgets is
    off; the last seen box for a live ``interim`` entry once it is on; else ``value`` as probed."""
    if not _widgets_toggle_on():
        return None
    if value is None and _interim_live(entry):
        return entry.get("last_" + key)
    return value


def taskbar_layout_interim(taskbar_hwnd: Optional[int]) -> bool:
    """``taskbar_hwnd`` answers a stand-in Widgets box right now (see _store_landed_layout)."""
    if not taskbar_hwnd:
        return False
    with _layout_lock:
        return _interim_live(_layout_by_hwnd.get(int(taskbar_hwnd)))


def taskbar_layout_aged(taskbar_hwnd: Optional[int]) -> bool:
    """``taskbar_hwnd`` is out of the probe slot and its cached layout is older than
    LAYOUT_CACHE_MAX_AGE_S (it answers its Widgets box from that old probe)."""
    if not taskbar_hwnd:
        return False
    with _layout_lock:
        if _layout_state["hwnd"] == int(taskbar_hwnd):
            return False
        entry = _layout_by_hwnd.get(int(taskbar_hwnd))
        return entry is not None and time.monotonic() - entry.get("ts", 0.0) > LAYOUT_CACHE_MAX_AGE_S


def _cached_layout_entry(taskbar_hwnd: Optional[int]) -> Optional[dict]:
    """The landed layout of a bar that is NOT in the slot (caller holds _layout_lock), or None. Older
    than LAYOUT_CACHE_MAX_AGE_S: the app-button rects are dropped, the Widgets box is kept. With the
    Widgets button turned off in Settings (TaskbarDa = 0) its box is dropped at once."""
    if not taskbar_hwnd:
        return None
    entry = _layout_by_hwnd.get(int(taskbar_hwnd))
    if entry is None:
        return None
    if time.monotonic() - entry.get("ts", 0.0) > LAYOUT_CACHE_MAX_AGE_S:
        entry = dict(entry, **{k: None for k in _APP_ENTRY_KEYS})
    return dict(entry, widgets=_widgets_of(entry, "widgets", entry.get("widgets")),
                widgets_content=_widgets_of(entry, "widgets_content", entry.get("widgets_content")))


def _slot_widgets(key: str) -> Any:
    """The slot bar's Widgets ``key``, by the same rules as a cached bar's (caller holds the lock)."""
    return _widgets_of(_layout_by_hwnd.get(int(_layout_state["hwnd"] or 0)), key, _layout_state.get(key))


def _query_taskbar_layout_blocking(taskbar_hwnd: int):
    """(apps_rect, widgets_rect, app_group_rect) in physical px from UIA, or None. Never raises."""
    try:
        from netspeedtray.utils import uia_widgets
        return uia_widgets.query_taskbar_layout_full(int(taskbar_hwnd))
    except Exception as e:  # noqa: BLE001
        logger.debug("Taskbar layout UIA probe failed: %s", e)
        return None


def _taskbar_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """The taskbar window's own rect (physical px), or None. Never raises."""
    try:
        return valid_rect(tuple(win32gui.GetWindowRect(int(hwnd))))
    except Exception:  # noqa: BLE001 - a dead handle, or no win32 in tests
        return None


def _rect_union(a, b) -> Optional[Tuple[int, int, int, int]]:
    """The bounding rect of two optional rects; None only when both are."""
    a, b = valid_rect(a), valid_rect(b)
    if a is None or b is None:
        return a or b
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def _layout_worker() -> None:
    """Probe until the newest request has been answered (requests made meanwhile re-run it), then
    any background probes (request_background_layout_probe)."""
    while True:
        with _layout_lock:
            if _layout_state["pending"]:
                gen, hwnd, background = _layout_state["gen"], _layout_state["hwnd"], False
                _layout_state["probing"] = gen          # this request's probe has started
            elif _layout_background:
                gen, hwnd, background = None, _layout_background.pop(0), True
            else:
                _layout_state["running"] = False
                return
        probe_start = time.monotonic()
        bar_before = _taskbar_window_rect(hwnd)
        result = _query_taskbar_layout_blocking(hwnd)
        bar = _rect_union(bar_before, _taskbar_window_rect(hwnd))   # an auto-hide bar may slide meanwhile
        overflow = content = None
        if isinstance(result, tuple) and len(result) == 6:
            apps, widgets, group, overflow, tray, content = result
            _remember_probed_tray(hwnd, tray)
        elif isinstance(result, tuple) and len(result) == 5:
            apps, widgets, group, overflow, tray = result
            _remember_probed_tray(hwnd, tray)
        elif isinstance(result, tuple) and len(result) == 4:
            apps, widgets, group, overflow = result
        elif isinstance(result, tuple) and len(result) == 3:
            apps, widgets, group = result
        elif isinstance(result, tuple) and len(result) == 2:
            (apps, widgets), group = result, None
        else:
            apps = widgets = group = None
        entry = dict(apps=valid_rect(apps), widgets=valid_rect(widgets), group=valid_rect(group),
                     overflow=valid_rect(overflow), widgets_content=valid_rect(content), bar=bar,
                     # From ONE window rect, not the union: an auto-hide bar sliding during the probe
                     # keeps its thickness, while the union grows (taskbar_layout_matches_bar).
                     bar_shape=_bar_shape(bar_before or bar), probe_start=probe_start)
        with _layout_lock:
            if background:
                _layout_superseded.pop(int(hwnd), None)
                if _layout_state["hwnd"] != int(hwnd):
                    _store_landed_layout(hwnd, entry)
                elif _layout_state["done"] and not _layout_state["pending"]:
                    # The slot moved to this bar meanwhile and has nothing newer in flight.
                    _layout_state.update(entry)
                    _store_landed_layout(hwnd, entry)
                logger.debug("Taskbar layout background probe (HWND %s): apps=%s widgets=%s",
                             hwnd, apps, widgets)
                # A slot request made while this background probe ran has waited for it: its timeout
                # counts from now, when its own probe starts - unless the background probe itself
                # outlasted the timeout (a hung Explorer: the slot request then times out as before).
                now = time.monotonic()
                if (_layout_state["pending"] and _layout_state["started"] >= probe_start
                        and now - probe_start <= LAYOUT_PROBE_TIMEOUT_S):
                    _layout_state["started"] = now
            elif _layout_state["gen"] == gen and _layout_state["pending"]:
                _layout_state.update(entry, pending=False, done=True)
                _store_landed_layout(hwnd, entry)
                _layout_landed.notify_all()
                logger.debug("Taskbar layout probe: apps=%s widgets=%s", apps, widgets)
            elif _layout_state["hwnd"] != int(hwnd):
                # Superseded by ANOTHER bar's request: still this bar's layout, from just now - and the
                # answer its (still polling) caller was told is pending.
                _layout_superseded.pop(int(hwnd), None)
                _store_landed_layout(hwnd, entry)
            # else: superseded by a newer request for the same bar (loop re-runs it) or timed out


def request_taskbar_layout_probe(taskbar_hwnd: Optional[int], keep_last: bool = False) -> None:
    """Probe ``taskbar_hwnd``'s layout afresh on a background thread.

    Default: drop the cached layout first - until the probe lands (or times out) the snapshot says
    ``pending`` and ``get_apps_extent`` answers from the classic HWNDs (a one-shot placement).
    ``keep_last=True`` (a runtime re-check of the SAME taskbar): the last landed result keeps
    answering until the new one replaces it, so nothing falls back to the lagging HWND rect meanwhile;
    a timed-out re-check keeps it too."""
    if not taskbar_hwnd:
        return
    with _layout_lock:
        h = int(taskbar_hwnd)
        old = int(_layout_state["hwnd"] or 0)
        if old and old != h and _layout_state["pending"] and old not in _layout_background:
            if _layout_state.get("probing") != _layout_state["gen"]:
                # Another bar's request whose probe never started is superseded: probe that bar in the
                # background instead of dropping it (#473 VM: on a bottom -> right change every widget
                # and mirror asks in the same tick, and the DISPLAY2 mirror's probe was lost - it sat on
                # the weather button until the next 30 s refresh).
                _layout_background.append(old)
            # else its probe is mid-UIA: the worker stores that result as the old bar's own when it
            # lands (the "superseded by ANOTHER bar" branch) - no second probe needed.
            # Either way its caller (the #24 yield, the side-bar watcher) is still polling: that bar
            # reads "pending" until its result lands (its landed count then moves - a fresh result) or
            # the request's own timeout runs out. Without the record for a STARTED probe the old bar
            # read "not pending, nothing landed" at once - an unknown reading - and a pinned widget's
            # first-show hold ended on it (VM pass 2.3.1 #3, bug A: a mirror's first placement asked
            # for its bar while the main bar's first probe was in flight, every launch).
            _layout_superseded[old] = _layout_state["started"]
        _layout_superseded.pop(h, None)           # asked for again: the slot answers it now
        _layout_state["gen"] += 1
        if h in _layout_background:
            _layout_background.remove(h)          # the slot probes it now
        same = _layout_state["hwnd"] == h and _layout_state["done"]
        cached = _cached_layout_entry(h) if _layout_state["hwnd"] != h else None
        if keep_last and same:
            _layout_state.update(pending=True, started=time.monotonic())
        elif keep_last and cached is not None:
            # A re-check of a bar whose result another bar's probe moved out of the slot (#373): its
            # own last result (not older than LAYOUT_CACHE_MAX_AGE_S) keeps answering until this one
            # lands, as for a bar still in the slot. It is NOT a landing: the per-bar landed count
            # (taskbar_layout_landed_count) moves only when this request's own probe lands.
            _layout_state.update({k: cached.get(k) for k in _LAYOUT_ENTRY_KEYS},
                                 hwnd=h, pending=True, done=True, started=time.monotonic())
        else:
            _layout_by_hwnd.pop(h, None)
            _layout_state.update(hwnd=int(taskbar_hwnd), apps=None, widgets=None, group=None,
                                 overflow=None, bar=None, pending=True, done=False,
                                 started=time.monotonic())
            # A fresh probe means a new dock (edge / thickness / DPI / widget height): the clock seen
            # on the old layout is no longer trusted - after a live 100 -> 150 % change (#444) it still
            # lies inside the same-height bar, but the clock grew. The DPI-scaled reserve answers
            # until this probe lands.
            _probed_tray.pop(int(taskbar_hwnd), None)
        start = not _layout_state["running"]
        _layout_state["running"] = True
    if start:
        _start_layout_worker()


def request_background_layout_probe(taskbar_hwnd: Optional[int]) -> None:
    """Refresh ``taskbar_hwnd``'s layout (Widgets button, clock) WITHOUT taking the one-taskbar slot
    (#373): for a top/bottom bar with no TrayNotifyWnd - a Win11 secondary taskbar, docked to by the
    main widget on a preferred monitor or by a "Show on all taskbars" mirror. The result lands in the
    per-HWND cache (and _probed_tray) once the slot has nothing pending: the slot's owner (a side bar's
    placement, the #24 yield) is never superseded and its bar's landed count never moves for another
    bar. A slot request made while a background probe is running waits for that one UIA call only;
    its timeout then counts from when its own probe starts (see _layout_worker).

    When the slot already holds this bar, a keep_last re-check of it instead (nothing if one is in
    flight). Non-blocking; a bar already queued is not queued twice."""
    if not taskbar_hwnd:
        return
    h = int(taskbar_hwnd)
    start = False
    with _layout_lock:
        in_slot = _layout_state["hwnd"] == h
        if in_slot and _layout_state["pending"]:
            if _layout_state.get("probing") == _layout_state["gen"] and h not in _layout_background:
                # That probe is already mid-UIA: it reads the bar as it was BEFORE this request, and a
                # caller timing its landing from now (a copy's #24 yield) never counts it - it read
                # "in flight" until the 5 s timeout, then unknown (VM pass 2.3.1 #3: a mirror's first
                # placement probe was running when its yield first asked). Queue a fresh one behind it;
                # the worker is running (a probe is in flight), so it gets to it.
                _layout_background.append(h)
            return
        if not in_slot:
            if h not in _layout_background:
                _layout_background.append(h)
            start = not _layout_state["running"]
            _layout_state["running"] = True
    if in_slot:
        request_taskbar_layout_probe(h, keep_last=True)
        return
    if start:
        _start_layout_worker()


def _start_layout_worker() -> None:
    threading.Thread(target=_layout_worker, name="nst-taskbar-layout-uia", daemon=True).start()


def taskbar_layout_snapshot(taskbar_hwnd: Optional[int]):
    """``(apps_rect, widgets_rect, pending)`` for ``taskbar_hwnd``, read under ONE lock so the rects
    and the pending flag always describe the same moment (a decision taken from them can't use a
    stale rect yet be marked final). Rects are None until a probe for this taskbar has landed;
    ``pending`` is True while a requested probe is in flight and not yet timed out."""
    with _layout_lock:
        if not taskbar_hwnd:
            return None, None, False
        if _layout_state["hwnd"] != int(taskbar_hwnd):
            pending = False
            since = _layout_superseded.get(int(taskbar_hwnd))
            if since is not None:
                if time.monotonic() - since <= LAYOUT_PROBE_TIMEOUT_S:
                    pending = True
                else:
                    _layout_superseded.pop(int(taskbar_hwnd), None)
            cached = _cached_layout_entry(taskbar_hwnd)   # its own last result, if any (#373)
            if cached is None:
                return None, None, pending
            return cached["apps"], cached["widgets"], pending
        if _layout_state["pending"] and time.monotonic() - _layout_state["started"] > LAYOUT_PROBE_TIMEOUT_S:
            if _layout_state["done"]:   # a keep_last re-check: the last result stays
                logger.info("Taskbar layout re-check timed out after %.0f s; keeping the last layout.",
                            LAYOUT_PROBE_TIMEOUT_S)
                _layout_state.update(pending=False)
            else:
                logger.info("Taskbar layout probe timed out after %.0f s; using the taskbar's own rect.",
                            LAYOUT_PROBE_TIMEOUT_S)
                _layout_state.update(pending=False, done=True, apps=None, widgets=None, group=None,
                                     overflow=None)
        if _layout_state["done"]:
            # A Widgets button turned off since the last probe is gone NOW, not at the next probe
            # (#473 VM: the main widget took ~15 s to move back by the clock, mirrors ~1 s).
            return (_layout_state["apps"], _slot_widgets("widgets"), bool(_layout_state["pending"]))
        return None, None, bool(_layout_state["pending"])


def taskbar_layout_widgets_content(taskbar_hwnd: Optional[int]) -> Optional[Tuple[int, int, int, int]]:
    """The last probed Widgets button's icon + text extent (physical px) for ``taskbar_hwnd``, or None
    (no probe landed, no button, nothing visible in it)."""
    taskbar_layout_snapshot(taskbar_hwnd)   # applies the timeout rule
    with _layout_lock:
        if taskbar_hwnd and _layout_state["hwnd"] != int(taskbar_hwnd):
            cached = _cached_layout_entry(taskbar_hwnd)
            return cached.get("widgets_content") if cached is not None else None
        if not taskbar_hwnd or _layout_state["hwnd"] != int(taskbar_hwnd) or not _layout_state["done"]:
            return None
        return _slot_widgets("widgets_content")


def taskbar_layout_overflow(taskbar_hwnd: Optional[int]) -> Optional[Tuple[int, int, int, int]]:
    """The last probed "..." overflow button (physical px) for ``taskbar_hwnd``, or None."""
    taskbar_layout_snapshot(taskbar_hwnd)   # applies the timeout rule
    with _layout_lock:
        if taskbar_hwnd and _layout_state["hwnd"] != int(taskbar_hwnd):
            cached = _cached_layout_entry(taskbar_hwnd)
            return cached.get("overflow") if cached is not None else None
        if not taskbar_hwnd or _layout_state["hwnd"] != int(taskbar_hwnd) or not _layout_state["done"]:
            return None
        return _layout_state["overflow"]


# The UIA tray span (physical px) per taskbar HWND, from the last probe of that taskbar. Kept apart from
# _layout_state, which holds ONE taskbar at a time: with "Show on all taskbars" (#229/#434) the main
# widget and every mirror probe their own bar, and a mirror on a Win11 SECONDARY side bar (no
# TrayNotifyWnd) must still know where its clock is after another bar's probe has replaced the
# layout cache. Bounded: a handful of taskbars; an Explorer restart brings new HWNDs.
_probed_tray: dict = {}
_PROBED_TRAY_MAX = 16


def _remember_probed_tray(taskbar_hwnd: int, tray: Any) -> None:
    rect = valid_rect(tray)
    with _layout_lock:
        if rect is None:
            _probed_tray.pop(int(taskbar_hwnd), None)
            return
        if len(_probed_tray) >= _PROBED_TRAY_MAX and int(taskbar_hwnd) not in _probed_tray:
            _probed_tray.pop(next(iter(_probed_tray)))
        _probed_tray[int(taskbar_hwnd)] = rect


def probed_tray_rect(taskbar_hwnd: Optional[int]) -> Optional[Tuple[int, int, int, int]]:
    """The tray span UIA last saw on ``taskbar_hwnd`` (physical px) - on a Win11 secondary taskbar,
    its clock - or None when that taskbar has not been probed / showed no tray. Non-blocking."""
    if not taskbar_hwnd:
        return None
    with _layout_lock:
        return _probed_tray.get(int(taskbar_hwnd))


def wait_for_taskbar_layout(taskbar_hwnd: Optional[int], timeout_s: float) -> bool:
    """Block up to ``timeout_s`` until the requested probe for ``taskbar_hwnd`` is no longer pending.
    True when it landed (or nothing was pending). For the FIRST side-bar placement only, so the
    widget appears once instead of hopping from the lagging HWND rect to the UIA spot (rc.2 L1);
    the timeout keeps a hung Explorer from holding the GUI thread."""
    if not taskbar_hwnd:
        return False
    deadline = time.monotonic() + max(0.0, timeout_s)
    with _layout_landed:
        while _layout_state["hwnd"] == int(taskbar_hwnd) and _layout_state["pending"]:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            _layout_landed.wait(left)
        return _layout_state["hwnd"] == int(taskbar_hwnd) and bool(_layout_state["done"])


def taskbar_layout_group(taskbar_hwnd: Optional[int]) -> Optional[Tuple[int, int, int, int]]:
    """The last probed contiguous Start-led button run (physical px) for ``taskbar_hwnd``, or None."""
    taskbar_layout_snapshot(taskbar_hwnd)   # applies the timeout rule
    with _layout_lock:
        if taskbar_hwnd and _layout_state["hwnd"] != int(taskbar_hwnd):
            cached = _cached_layout_entry(taskbar_hwnd)
            return cached.get("group") if cached is not None else None
        if not taskbar_hwnd or _layout_state["hwnd"] != int(taskbar_hwnd) or not _layout_state["done"]:
            return None
        return _layout_state["group"]


def taskbar_layout_bar(taskbar_hwnd: Optional[int]) -> Optional[Tuple[int, int, int, int]]:
    """The taskbar window rect (physical px) read around the last landed probe, or None: what the
    probe's rects must fit in to be in the same coordinate space (``group_fits_bar``)."""
    with _layout_lock:
        if taskbar_hwnd and _layout_state["hwnd"] != int(taskbar_hwnd):
            cached = _cached_layout_entry(taskbar_hwnd)
            return cached.get("bar") if cached is not None else None
        if not taskbar_hwnd or _layout_state["hwnd"] != int(taskbar_hwnd) or not _layout_state["done"]:
            return None
        return _layout_state.get("bar")


def group_fits_bar(group_rect, bar_rect,
                   tolerance: int = constants.layout.APP_GROUP_BAR_FIT_TOLERANCE_PX) -> bool:
    """``group_rect`` lies inside ``bar_rect`` (both physical px), within ``tolerance``. True when
    either is unknown (nothing to check against: no change from before the check existed)."""
    group, bar = valid_rect(group_rect), valid_rect(bar_rect)
    if group is None or bar is None:
        return True
    return (group[0] >= bar[0] - tolerance and group[1] >= bar[1] - tolerance
            and group[2] <= bar[2] + tolerance and group[3] <= bar[3] + tolerance)


def _bar_shape(rect: Any) -> Optional[Tuple[bool, int]]:
    """``(horizontal, thickness)`` of a taskbar window rect (physical px), or None."""
    r = valid_rect(rect)
    if r is None:
        return None
    w, h = r[2] - r[0], r[3] - r[1]
    return (w > h, int(min(w, h)))


def taskbar_layout_matches_bar(taskbar_hwnd: Optional[int], bar_rect: Any, is_primary: bool = False) -> bool:
    """The layout known for ``taskbar_hwnd`` was probed on a bar of the same SHAPE as ``bar_rect`` (the
    taskbar window now, physical px): the same orientation and, except on the primary, the same
    thickness (within BAR_SHAPE_TOLERANCE_PX). False after a live Taskbar position change bottom ->
    right (#473 VM): that layout's Widgets box / apps are another edge's. Never containment - an
    auto-hide bar probed mid-slide, or a bar that grew (Small -> Default, a DPI change), still matches
    on the primary, whose placement must not change; a tray-less bar re-probes on every dock change
    anyway. True when either is unknown."""
    cur = _bar_shape(bar_rect)
    if not taskbar_hwnd or cur is None:
        return True
    with _layout_lock:
        if _layout_state["hwnd"] == int(taskbar_hwnd):
            entry = _layout_state if _layout_state["done"] else None
        else:
            entry = _layout_by_hwnd.get(int(taskbar_hwnd))
        probed = None
        if entry is not None:
            probed = entry.get("bar_shape") or _bar_shape(entry.get("bar"))
    if probed is None:
        return True
    if probed[0] != cur[0]:
        return False                       # another orientation: another edge's layout
    if is_primary:
        return True
    return abs(probed[1] - cur[1]) <= BAR_SHAPE_TOLERANCE_PX


# Thickness slack (physical px) for taskbar_layout_matches_bar: rounding of fractional-DPI bar sizes.
BAR_SHAPE_TOLERANCE_PX = 2


def taskbar_layout_landed_count(taskbar_hwnd: Optional[int]) -> int:
    """The landing number of ``taskbar_hwnd``'s last FRESH probe result (0 when none, or none kept): a
    caller that notes it before a request knows its probe landed - rather than timed out - when it
    grows. Per bar (#373 review): it used to be the slot's count, -1 for a bar out of the slot, and a
    keep_last re-check that reseeded the slot from the per-HWND cache then read a timed-out probe as a
    landing of that (possibly long-stale) cached layout. The numbers come from one process-wide
    sequence, so a landing always moves its bar's count past any value read before."""
    with _layout_lock:
        if not taskbar_hwnd:
            return -1
        entry = _layout_by_hwnd.get(int(taskbar_hwnd))
        return int(entry.get("seq", 0)) if entry is not None else 0


def taskbar_layout_landed_since(taskbar_hwnd: Optional[int], started_at: float) -> bool:
    """A FRESH result for ``taskbar_hwnd`` landed whose probe began at or after ``started_at``
    (time.monotonic()): a probe already running when the caller asked for one does not count. For the
    #24 yield of a "Show on all taskbars" copy, whose background probes have no request generation."""
    with _layout_lock:
        if not taskbar_hwnd:
            return False
        entry = _layout_by_hwnd.get(int(taskbar_hwnd))
        began = entry.get("probe_start") if entry is not None else None
        return isinstance(began, (int, float)) and began >= started_at


def find_classic_layout_hwnds(taskbar_hwnd: int) -> Tuple[int, int, int]:
    """``(start, rebar, tasksw)``: the hidden legacy ``Start`` child of the taskbar and the
    ``ReBarWindow32`` / ``MSTaskSwWClass`` pair, 0 for any that is missing. On Win11 26200 Explorer
    still moves the ``Start`` window with the XAML Start button - 15-30 ms BEFORE UI Automation
    reports it (rc.1 live probe) - while the task-switch pair's far edge lags behind the buttons."""
    start = rebar = tasksw = 0
    try:
        start = int(win32gui.FindWindowEx(taskbar_hwnd, 0, "Start", None) or 0)
        rebar = int(win32gui.FindWindowEx(taskbar_hwnd, 0, "ReBarWindow32", None) or 0)
        if rebar:
            tasksw = int(win32gui.FindWindowEx(rebar, 0, "MSTaskSwWClass", None) or 0)
    except Exception as e:  # noqa: BLE001 - fail-safe
        logger.debug("classic layout HWND lookup failed for taskbar HWND %s: %s", taskbar_hwnd, e)
    return start, rebar, tasksw


def taskbar_layout_probe_pending(taskbar_hwnd: Optional[int]) -> bool:
    """True while a requested layout probe for ``taskbar_hwnd`` hasn't landed (or timed out)."""
    return taskbar_layout_snapshot(taskbar_hwnd)[2]


def cached_taskbar_layout(taskbar_hwnd: Optional[int]):
    """The last probed (apps_rect, widgets_rect) for ``taskbar_hwnd``, (None, None) when unknown."""
    apps, widgets, _pending = taskbar_layout_snapshot(taskbar_hwnd)
    return apps, widgets


def taskbar_layout_for(taskbar_hwnd: Optional[int]):
    """``(apps_rect, apps_source, widgets_rect, pending)`` from ONE snapshot: the probed app span
    (source ``"uia"``) when there is one, else the classic MSTaskSwWClass rect (``"hwnd"``)."""
    if not taskbar_hwnd:
        return None, None, None, False
    apps, widgets, pending = taskbar_layout_snapshot(taskbar_hwnd)
    if apps is not None:
        return apps, "uia", widgets, pending
    rect = find_apps_rect(taskbar_hwnd)
    return rect, ("hwnd" if rect is not None else None), widgets, pending


def current_widgets_extent(taskbar_hwnd: Optional[int], bar_rect: Any,
                           is_primary: bool) -> Optional[Tuple[int, int, int, int]]:
    """The Widgets box ``get_taskbar_info`` would put in a TaskbarInfo for this bar NOW (same rules:
    a layout probed on another edge / thickness is no answer, nor an aged one on the primary). Read
    from the layout cache - non-blocking."""
    if not taskbar_hwnd:
        return None
    _apps, _source, widgets, _pending = taskbar_layout_for(taskbar_hwnd)
    if not taskbar_layout_matches_bar(taskbar_hwnd, bar_rect, is_primary=is_primary):
        return None
    if is_primary and widgets is not None and taskbar_layout_aged(taskbar_hwnd):
        return None
    return widgets


def with_current_widgets_box(info: Any) -> Any:
    """``info`` with its Widgets box re-read from the layout cache, when it changed since the snapshot
    was taken (a TaskbarInfo is a snapshot: up to a tick old). A probe that just landed can carry a
    Widgets button that grew back with the room the apps left - its label reappears the moment the
    bar has space - so a judgement or a placement from the older snapshot anchored a pinned widget
    off the compact button, 156 px left of where it then showed (VM pass 2.3.1 #3, bug C). Anything
    but a real TaskbarInfo is returned unchanged."""
    if not isinstance(info, TaskbarInfo) or not info.hwnd:
        return info
    try:
        fresh = current_widgets_extent(info.hwnd, info.rect, bool(info.is_primary))
    except Exception as e:  # noqa: BLE001 - the snapshot stands
        logger.debug("Re-reading the Widgets box for HWND %s failed: %s", info.hwnd, e)
        return info
    if fresh == info.widgets_extent:
        return info
    return dataclasses.replace(info, widgets_extent=fresh)


def get_apps_extent(taskbar_hwnd: Optional[int]) -> Tuple[Optional[Tuple[int, int, int, int]], Optional[str]]:
    """``(rect, source)``: the app-button span in physical px and where it came from - ``"uia"`` (the
    probed union of Start/Search/Task View/app buttons), ``"hwnd"`` (the classic MSTaskSwWClass
    rect, which can lag behind the real buttons), or ``(None, None)``. Non-blocking."""
    apps, source, _widgets, _pending = taskbar_layout_for(taskbar_hwnd)
    return apps, source


# --- Win11 Widgets/weather element detection (#200 / #24) --------------------------------
# The Windows 11 Widgets/weather element has NO classic Win32 HWND - it lives inside a XAML island, so
# EnumChildWindows/GetWindowRect can't see it. It IS reachable via UI Automation: utils/uia_widgets.py
# calls UIA in-process (raw ctypes COM, ~8 ms) and matches the STABLE AutomationId 'WidgetsButton' (never
# the Name - it's localized and embeds live weather text), returning the VISIBLE CONTENT extent
# (min-left..max-right of its child icon/text), not the padded button box. Depending on taskbar
# alignment it sits far-left (centered) or just left of the tray (edge-aligned - the case that can
# overlap the widget). Cached + refreshed on a background thread; callers get the last-known rect
# instantly and never block. Fail-safe: any error / Widgets disabled / future-build rename -> None.
# Feeds the one-time #200 nudge, and - when the layout probe's full box is not there - the horizontal
# default spot's step left of a Widgets button beside the tray (rc.3). The cache belongs to ONE taskbar
# HWND: after an Explorer restart the old bar's rect is never answered for the new bar.
#
# This used to shell out to a hidden powershell.exe on every 30 s refresh, for the whole session
# (2.2.0-beta.1 lifecycle review). Now: zero process spawns; the probe is skipped when the Widgets
# button is off in Settings (TaskbarDa = 0, a microsecond registry read), and disabled outright once
# the nudge it feeds has been shown (set_widgets_probe_enabled).
_WIDGETS_CACHE_TTL_S = 30.0
_widgets_lock = threading.Lock()
_widgets_state: dict = {"rect": None, "ts": 0.0, "querying": False, "hwnd": 0}
_widgets_probe_enabled = True
_ADVANCED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"


def set_widgets_probe_enabled(enabled: bool) -> None:
    """Turn the Widgets-button probe on/off. Off once the one-time #200 nudge has been shown - nothing
    else reads the rect, so probing after that is pure cost. Off also drops the cached rect."""
    global _widgets_probe_enabled
    with _widgets_lock:
        _widgets_probe_enabled = bool(enabled)
        if not enabled:
            _widgets_state["rect"] = None


def _widgets_button_enabled() -> bool:
    r"""Taskbar settings > Widgets: HKCU\...\Explorer\Advanced\TaskbarDa, 0 = off; absent = the Win11
    default, on. Any read problem counts as on (the UIA probe then decides)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _ADVANCED_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, "TaskbarDa")
        return int(value) != 0
    except Exception:
        return True


# Public name: the app-button yield re-probes the layout when the Widgets toggle flips (rc.3).
widgets_button_enabled = _widgets_button_enabled


def _query_widgets_rect_blocking(taskbar_hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """The Widgets button's physical-pixel content rect, or None. ``taskbar_hwnd`` must be the
    Shell_TrayWnd root (the WidgetsButton is a descendant of the taskbar frame, NOT of TrayNotifyWnd).
    In-process UIA, no child process; always called from a background thread. Never raises."""
    try:
        if not _widgets_button_enabled():
            return None
        from netspeedtray.utils import uia_widgets
        return uia_widgets.query_widgets_rect(int(taskbar_hwnd))
    except Exception as e:  # noqa: BLE001 - fail-safe: any problem means "no Widgets rect"
        logger.debug("Widgets UIA probe failed (treating as no Widgets button): %s", e)
    return None


def rect_overlaps_x(left: float, right: float, widgets_rect: Optional[Tuple[int, int, int, int]],
                    dpi_scale: float, origin: float = 0.0) -> bool:
    """
    True if the horizontal span ``[left, right]`` (logical px, e.g. the widget's own geometry) overlaps
    the Widgets/weather element's x-extent (``widgets_rect`` is physical px; converted via ``dpi_scale``).

    Used to decide the one-time #200 nudge. ``widgets_rect`` is the visible content extent (dead space
    excluded), so a widget that merely grazes the element's padding is correctly NOT counted as overlap.
    ``origin`` is the screen's Qt x origin (screen_origin): 0 on the primary, where this is rect / dpi;
    a secondary's physical rect converts around its own origin (physical_to_logical, #373).
    """
    if not widgets_rect or dpi_scale <= 0:
        return False
    r_left = physical_to_logical(widgets_rect[0], origin, dpi_scale)
    r_right = physical_to_logical(widgets_rect[2], origin, dpi_scale)
    return left < r_right and right > r_left


def get_widgets_rect(taskbar_hwnd: Optional[int]) -> Optional[Tuple[int, int, int, int]]:
    """
    Non-blocking, cached rect of the Win11 Widgets/weather button (physical px), or None if it can't be
    detected (Widgets off, older Windows, or a future build that renamed the element).

    ``taskbar_hwnd`` is the Shell_TrayWnd root (NOT the TrayNotifyWnd - the WidgetsButton lives under the
    taskbar frame, not the tray). Returns the last-known cached value immediately; when the cache is older
    than the TTL it kicks off a one-shot background refresh so the UIA probe never runs on the
    caller's thread. The rect changes only when Widgets is toggled or its weather text resizes.
    """
    if not taskbar_hwnd:
        return None
    if not _widgets_toggle_on():
        return None          # turned off: no button, whatever the 30 s cache still holds (#473 VM)
    now = time.monotonic()
    start_refresh = False
    with _widgets_lock:
        if not _widgets_probe_enabled:
            return None
        same_bar = _widgets_state.get("hwnd", 0) == int(taskbar_hwnd)
        # Another taskbar's rect (an Explorer restart brings a new HWND, often with a new layout -
        # rc.3 VM: the left-aligned bar's rect outlived a switch to centred) is no answer for this one.
        rect = _widgets_state["rect"] if same_bar else None
        stale = not same_bar or (now - _widgets_state["ts"]) > _WIDGETS_CACHE_TTL_S
        if stale and not _widgets_state["querying"]:
            _widgets_state["querying"] = True
            start_refresh = True
    if start_refresh:
        def _refresh() -> None:
            result = _query_widgets_rect_blocking(taskbar_hwnd)
            with _widgets_lock:
                _widgets_state["rect"] = result
                _widgets_state["ts"] = time.monotonic()
                _widgets_state["querying"] = False
                _widgets_state["hwnd"] = int(taskbar_hwnd)
        threading.Thread(target=_refresh, name="nst-widgets-uia", daemon=True).start()
    return rect


# Dataclasses
@dataclass(slots=True)
class TaskbarInfo:
    """
    Holds comprehensive information about a detected taskbar.
    """
    hwnd: int
    tray_hwnd: Optional[int]
    tasklist_rect: Optional[Tuple[int, int, int, int]]
    rect: Tuple[int, int, int, int]
    screen_name: str
    screen_geometry: Tuple[int, int, int, int]  # (left, top, width, height) in logical coords
    work_area: Tuple[int, int, int, int]
    dpi_scale: float
    is_primary: bool
    height: int
    # Physical-pixel rect of the Win11 Widgets/weather button on this (primary) taskbar, or None when
    # it's absent/undetected. Used to keep the widget from landing on it in a left-aligned layout
    # (#200/#24). Defaulted so the fallback/no-taskbar constructions don't need to pass it.
    widgets_rect: Optional[Tuple[int, int, int, int]] = None
    # Physical-pixel rect of the monitor the taskbar is on (GetMonitorInfo "Monitor", the same call that
    # gives work_area), or None when unknown. Diagnostics only (support bundle, #322).
    monitor_rect: Optional[Tuple[int, int, int, int]] = None
    # Physical-pixel span of the app buttons (Start .. last app) and where it came from ("uia" /
    # "hwnd", see get_apps_extent), for SIDE-taskbar placement and drag limits only. Deliberately
    # not tasklist_rect: that one drives the horizontal app-icon safe-zone snap, and Win11 has none.
    apps_extent: Optional[Tuple[int, int, int, int]] = None
    apps_extent_source: Optional[str] = None
    # The Widgets button's full rect from the same layout probe (independent of the #200 nudge's
    # widgets_rect, which stops probing once the nudge has been shown). Side-bar placement, and on a
    # top/bottom bar the default spot's step left of a Widgets button beside the tray.
    widgets_extent: Optional[Tuple[int, int, int, int]] = None
    # Physical-pixel union of the classic toolbars (Desktop / Links / ...) between the task list and
    # the tray, or None - always None on Windows 11 (find_toolbar_bands_rect, #324).
    toolbars_rect: Optional[Tuple[int, int, int, int]] = None

    def __post_init__(self) -> None:
        """Basic validation of critical attributes after initialization."""
        if not (isinstance(self.rect, tuple) and len(self.rect) == 4):
            raise ValueError(f"TaskbarInfo.rect invalid: {self.rect}")
        if not (isinstance(self.work_area, tuple) and len(self.work_area) == 4):
            raise ValueError(f"TaskbarInfo.work_area invalid: {self.work_area}")
        if not (isinstance(self.screen_geometry, tuple) and len(self.screen_geometry) == 4):
            raise ValueError(f"TaskbarInfo.screen_geometry invalid: {self.screen_geometry}")
        if self.dpi_scale <= 0:
            raise ValueError(f"TaskbarInfo.dpi_scale must be positive: {self.dpi_scale}")
        if self.height <= 0 and self.hwnd != 0:
            raise ValueError(f"TaskbarInfo.height must be positive for non-fallback taskbar: {self.height}")
        logger.debug("TaskbarInfo initialized for HWND: %s (Primary: %s)", self.hwnd, self.is_primary)


    def get_screen(self) -> Optional[QScreen]:
        """
        Fetches the QScreen object associated with this taskbar using a robust,
        multi-layered geometric and name-based comparison.
        """
        try:
            all_screens = QApplication.screens()
            
            # Layer 1: Direct logical geometry match (fastest and most common)
            stored_geo_rect = QRect(
                self.screen_geometry[0], self.screen_geometry[1],
                self.screen_geometry[2], self.screen_geometry[3]
            )
            for screen in all_screens:
                if screen.geometry() == stored_geo_rect:
                    return screen

            # Layer 2: the taskbar window's monitor by device name (exact; no coordinate maths).
            winapi_screen_name = monitor_device_name_for_hwnd(self.hwnd)
            if winapi_screen_name:
                for screen in all_screens:
                    if screen.name() == winapi_screen_name:
                        logger.debug("Matched the screen of taskbar HWND %s by device name", self.hwnd)
                        return screen

            # Layer 3: largest intersection with each screen's PHYSICAL rect (qt_screen_native_rect:
            # Qt keeps each screen's native origin and scales only the size - #373).
            tb_rect = valid_rect(tuple(self.rect))
            best_match_screen: Optional[QScreen] = None
            max_overlap: int = 0
            for screen in all_screens:
                phys = qt_screen_native_rect(screen) if tb_rect is not None else None
                if phys is None:
                    continue
                w = min(tb_rect[2], phys[2]) - max(tb_rect[0], phys[0])
                h = min(tb_rect[3], phys[3]) - max(tb_rect[1], phys[1])
                if w > 0 and h > 0 and w * h > max_overlap:
                    max_overlap = w * h
                    best_match_screen = screen

            if best_match_screen:
                logger.warning("Used intersection-based fallback to get screen for HWND %s", self.hwnd)
                return best_match_screen

            logger.warning("Could not find any matching QScreen for taskbar HWND %s. Falling back to primary screen.", self.hwnd)
            return QApplication.primaryScreen()
        except Exception as e:
            logger.error("Unexpected error fetching QScreen for taskbar HWND %s: %s. Using primary fallback.", self.hwnd, e, exc_info=True)
            return QApplication.primaryScreen()


    @staticmethod
    def create_primary_fallback_taskbar_info(quiet: bool = False) -> 'TaskbarInfo':
        """
        Creates a fallback TaskbarInfo using the primary screen's details.
        Used when automatic taskbar detection fails entirely. ``quiet``: DEBUG instead of WARNING,
        for a caller that logs the absence once itself (the primary-bar gap, several calls a tick).
        """
        (logger.debug if quiet else logger.warning)("Creating fallback TaskbarInfo using primary screen details.")
        primary_screen = QApplication.primaryScreen()
        if not primary_screen:
            logger.warning("No primary screen detected during fallback creation. Using absolute defaults.")
            # Absolute recovery fallback (1080p assumption, 1.0 DPI)
            return TaskbarInfo(
                hwnd=0,
                tray_hwnd=None,
                tasklist_rect=None,
                rect=(0, 0, 0, 0),
                screen_name="SUPER_FALLBACK",
                screen_geometry=(0, 0, 1920, 1080),
                work_area=(0, 0, 1920, 1040),
                dpi_scale=1.0,
                is_primary=True,
                height=constants.taskbar.taskbar.DEFAULT_HEIGHT
            )

        dpi_scale = get_dpi_for_monitor(win32api.MonitorFromPoint((0, 0), MONITOR_DEFAULTTONEAREST))
        if dpi_scale is None:
            dpi_scale = primary_screen.devicePixelRatio()
            logger.debug("Using QScreen.devicePixelRatio for DPI in fallback: %s", dpi_scale)
        dpi_scale = dpi_scale if dpi_scale > 0 else 1.0

        work_area_qrect: QRect = primary_screen.availableGeometry()
        work_area_physical = (
            int(round(work_area_qrect.left() * dpi_scale)),
            int(round(work_area_qrect.top() * dpi_scale)),
            int(round(work_area_qrect.right() * dpi_scale)) + 1,
            int(round(work_area_qrect.bottom() * dpi_scale)) + 1,
        )
        logical_height = constants.taskbar.taskbar.DEFAULT_HEIGHT
        screen_geo = primary_screen.geometry()

        return TaskbarInfo(
            hwnd=0,
            tray_hwnd=None,
            tasklist_rect=None,
            rect=(0, 0, 0, 0),
            screen_name=primary_screen.name(),
            screen_geometry=(screen_geo.left(), screen_geo.top(), screen_geo.width(), screen_geo.height()),
            work_area=work_area_physical,
            dpi_scale=dpi_scale,
            is_primary=True,
            height=logical_height
        )


    def get_tray_rect(self) -> Optional[Tuple[int, int, int, int]]:
        """
        Retrieves the bounding rectangle of the system tray area (physical coords).

        Returns:
            Optional[Tuple[int, int, int, int]]: Tray rectangle (left, top, right, bottom)
                                                 in physical coordinates, or None if unavailable/invalid.
        """
        if not self.tray_hwnd:
            return None
        try:
            # --- Validate the handle before using it ---
            if not win32gui.IsWindow(self.tray_hwnd):
                logger.warning("Failed to get tray rectangle for taskbar %s: Tray HWND %s is invalid.", self.hwnd, self.tray_hwnd)
                # Invalidate the cached handle so we don't try again
                self.tray_hwnd = None
                return None
            rect = win32gui.GetWindowRect(self.tray_hwnd)
            return rect
        except win32gui.error as e:
            logger.error("Failed to get tray rectangle for taskbar %s (Tray HWND %s): %s", self.hwnd, self.tray_hwnd, e)
            return None
        except Exception as e:
            logger.error("Unexpected error getting tray rectangle for taskbar %s (Tray HWND %s): %s", self.hwnd, self.tray_hwnd, e)
            return None


    @staticmethod
    def _edge_in_rect(r: Tuple[int, int, int, int], mon: Tuple[int, int, int, int],
                      tolerance: float) -> constants.TaskbarEdge:
        """The edge of ``mon`` the bar rect ``r`` (both (l, t, r, b), same coordinate space) is
        docked to: flush with an edge, else (an auto-hide bar slid off it) the nearer half."""
        edge = constants.taskbar.edge
        if r[2] - r[0] > r[3] - r[1]:
            if abs(r[1] - mon[1]) < tolerance:
                return edge.TOP
            if abs(r[3] - mon[3]) < tolerance:
                return edge.BOTTOM
            return edge.TOP if (r[1] + r[3]) / 2 < (mon[1] + mon[3]) / 2 else edge.BOTTOM
        if abs(r[0] - mon[0]) < tolerance:
            return edge.LEFT
        if abs(r[2] - mon[2]) < tolerance:
            return edge.RIGHT
        return edge.LEFT if (r[0] + r[2]) / 2 < (mon[0] + mon[2]) / 2 else edge.RIGHT

    def get_edge_position(self) -> constants.TaskbarEdge:
        """
        Determines which edge of the screen the taskbar is docked to (logical coords).

        Returns:
            constants.taskbar.edge: Enum member representing the edge (TOP, BOTTOM, LEFT, RIGHT).
                         Defaults to BOTTOM if calculation fails or is ambiguous.
        """
        try:
            # A fallback taskbar (hwnd 0, e.g. Explorer not up yet at logon) has a (0,0,0,0) rect.
            # Width 0 is not > height 0, so it read as VERTICAL -> LEFT and the widget sized itself as a
            # compact side-bar block at the desktop's bottom-right. No taskbar = the default bottom.
            r = self.rect
            if not self.hwnd or not r or len(r) != 4 or r[2] - r[0] <= 0 or r[3] - r[1] <= 0:
                return constants.taskbar.edge.BOTTOM
            # Decide in PHYSICAL px against the taskbar's own monitor (GetMonitorInfo) when known. The
            # logical path below divides a physical rect by this monitor's DPI and compares it with
            # Qt's logical screen geometry, which keeps each screen's native origin: a 150% monitor
            # stacked below a 100% primary has a physical top of 1080 but a Qt top of 1080 too, while
            # rect/1.5 puts it at 720 - so both its bottom and its top bar read as TOP (#7).
            mon = self.monitor_rect
            if mon and len(mon) == 4 and mon[2] - mon[0] > 0 and mon[3] - mon[1] > 0:
                return self._edge_in_rect(r, mon, 5 * max(self.dpi_scale, 1.0))
            screen = self.get_screen()
            if not screen:
                logger.error("Cannot determine taskbar edge: No valid QScreen for HWND %s.", self.hwnd)
                return constants.taskbar.edge.BOTTOM

            screen_rect_log: QRect = screen.geometry()
            dpi_scale = self.dpi_scale

            # Around the screen's Qt origin (physical_to_logical, #373): rect / scale on the primary.
            x0, y0 = screen_rect_log.left(), screen_rect_log.top()
            tb_left_log = physical_to_logical(self.rect[0], x0, dpi_scale)
            tb_top_log = physical_to_logical(self.rect[1], y0, dpi_scale)
            tb_right_log = physical_to_logical(self.rect[2], x0, dpi_scale)
            tb_bottom_log = physical_to_logical(self.rect[3], y0, dpi_scale)

            tb_width_log = tb_right_log - tb_left_log
            tb_height_log = tb_bottom_log - tb_top_log

            is_horizontal = tb_width_log > tb_height_log

            tolerance = 5

            if is_horizontal:
                if abs(tb_top_log - screen_rect_log.top()) < tolerance:
                    return constants.taskbar.edge.TOP
                elif abs(tb_bottom_log - (screen_rect_log.bottom() + 1)) < tolerance:
                    return constants.taskbar.edge.BOTTOM
            else:
                if abs(tb_left_log - screen_rect_log.left()) < tolerance:
                    return constants.taskbar.edge.LEFT
                elif abs(tb_right_log - (screen_rect_log.right() + 1)) < tolerance:
                    return constants.taskbar.edge.RIGHT

            logger.debug("Taskbar edge position ambiguous for HWND %s. Comparing centers.", self.hwnd)
            taskbar_center_x = (tb_left_log + tb_right_log) / 2
            taskbar_center_y = (tb_top_log + tb_bottom_log) / 2
            screen_center_x = (screen_rect_log.left() + screen_rect_log.right()) / 2
            screen_center_y = (screen_rect_log.top() + screen_rect_log.bottom()) / 2

            if is_horizontal:
                return constants.taskbar.edge.TOP if taskbar_center_y < screen_center_y else constants.taskbar.edge.BOTTOM
            else:
                return constants.taskbar.edge.LEFT if taskbar_center_x < screen_center_x else constants.taskbar.edge.RIGHT

        except Exception as e:
            logger.error("Error calculating taskbar edge position for hwnd %s: %s. Defaulting to BOTTOM.", self.hwnd, e, exc_info=True)
            return constants.taskbar.edge.BOTTOM


# Core Utility Functions
def get_dpi_for_monitor(monitor: Any, hwnd: Optional[int] = None) -> Optional[float]:
    """
    The CURRENT DPI scaling factor of a monitor (Windows API), read on every call.

    Never cached: a monitor keeps its HMONITOR across a live Settings > Display > Scale change, and a
    per-handle cache (1.0.5 - rc.2) kept the old scale until restart - a 100% -> 150% change made the
    #24 app-button yield compare physical px with logical px and hide the widget, 150% -> 100% sized it
    for a 32-px "Small" bar. A failed query falls back to the primary QScreen's ratio, read fresh too;
    its warning is logged once per handle.
    """
    try:
        monitor_id = int(monitor)
    except (TypeError, ValueError):
        monitor_id = 0

    def get_fallback_dpi() -> float:
        """The primary QScreen's ratio; the warning once per invalid handle."""
        if monitor_id not in _logged_warnings:
            logger.warning("Falling back to QScreen for DPI detection for monitor handle '%s'.", monitor_id)
            _logged_warnings.add(monitor_id)
        screen = QApplication.primaryScreen()
        dpi_scale = screen.devicePixelRatio() if screen else 1.0
        return dpi_scale if dpi_scale and dpi_scale > 0 else 1.0

    try:
        MDT_EFFECTIVE_DPI = 0
        dpi_x = ctypes.c_uint()
        dpi_y = ctypes.c_uint()

        monitor_handle = wintypes.HMONITOR(monitor_id)

        result = ctypes.windll.shcore.GetDpiForMonitor(
            monitor_handle,
            MDT_EFFECTIVE_DPI,
            byref(dpi_x),
            byref(dpi_y)
        )

        if result != 0:  # S_OK is 0, anything else is an error
            return get_fallback_dpi()

        dpi = dpi_x.value / 96.0
        if dpi <= 0:
            return get_fallback_dpi()
        return dpi

    except (AttributeError, NameError):
        # GetDpiForMonitor is not available (e.g., older Windows)
        return get_fallback_dpi()
    except Exception as e:
        logger.error("Unexpected error getting DPI for monitor %s: %s", monitor_id, e, exc_info=True)
        return get_fallback_dpi()


def current_dpi_for_hwnd(hwnd: int) -> Optional[float]:
    """The scale of the monitor ``hwnd`` is on RIGHT NOW (a TaskbarInfo snapshot can be a tick old);
    None when it can't be read (no such window). Never the primary's scale for a dead handle -
    MonitorFromWindow(DEFAULTTONEAREST) would answer that for anything."""
    try:
        if not hwnd or not win32gui.IsWindow(hwnd):
            return None
        monitor = win32api.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if not monitor:
            return None
        dpi = get_dpi_for_monitor(monitor, hwnd)
        return dpi if dpi and dpi > 0 else None
    except Exception as e:
        logger.debug("current DPI for HWND %s failed: %s", hwnd, e)
        return None


def _taskbar_window_is_ready(hwnd: int, class_name: str) -> bool:
    """Whether an enumerated taskbar window is ready to dock to.

    The PRIMARY taskbar (``Shell_TrayWnd``) is only ready once its ``TrayNotifyWnd`` tray/clock child is a
    valid, queryable window. A SECONDARY-monitor taskbar (``Shell_SecondaryTrayWnd``) never has a
    ``TrayNotifyWnd`` child, so requiring one used to drop EVERY secondary taskbar - which left the
    enumeration with only the primary, so multi-monitor "Preferred Monitor" always fell back to primary
    (#72). For a secondary, readiness is simply that its own window is queryable.
    """
    try:
        win32gui.GetWindowRect(hwnd)
    except win32gui.error:
        return False
    if class_name == "Shell_SecondaryTrayWnd":
        return True
    tray_hwnd = win32gui.FindWindowEx(hwnd, 0, "TrayNotifyWnd", None)
    if not tray_hwnd or not win32gui.IsWindow(tray_hwnd):
        return False
    try:
        win32gui.GetWindowRect(tray_hwnd)
    except win32gui.error:
        return False
    return True


def get_all_taskbar_info() -> List[TaskbarInfo]:
    """
    Finds all taskbars (primary and secondary) and gathers their details.

    This function is robust for complex multi-monitor and virtualized (RDP)
    environments by using a multi-layered geometric heuristic to find the
    correct screen for each taskbar instead of relying on fragile name matching.

    Returns:
        List[TaskbarInfo]: List of found taskbars. Returns a list containing only
                           a fallback TaskbarInfo if none are detected.
    """
    taskbars: List[TaskbarInfo] = []
    primary_screen = QApplication.primaryScreen()
    all_screens = QApplication.screens()

    def process_taskbar(hwnd: int) -> Optional[TaskbarInfo]:
        """
        Processes a single taskbar window and constructs a TaskbarInfo object.
        """
        try:
            if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
                return None

            class_name = win32gui.GetClassName(hwnd)
            if class_name not in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                return None

            # Readiness gate (#72): the system tray/clock (TrayNotifyWnd) lives only on the PRIMARY taskbar,
            # so a secondary-monitor taskbar must NOT be required to have one - that requirement silently
            # dropped every secondary taskbar, leaving only the primary to match against.
            if not _taskbar_window_is_ready(hwnd, class_name):
                logger.debug(f"Taskbar HWND {hwnd} ({class_name}) is not ready yet. Ignoring.")
                return None

            rect_phys = win32gui.GetWindowRect(hwnd)
            if rect_phys[2] <= rect_phys[0] or rect_phys[3] <= rect_phys[1]:
                # A taskbar collapsed to zero width/height is going away (its display was unplugged,
                # or Explorer is tearing it down). Not an error: the next enumeration no longer has it
                # (#434 live run - this was 3-4 ERROR lines per unplug, from the 1 s mirror tick).
                logger.debug("Taskbar HWND %s (%s) has an empty rect %s - going away. Ignoring.",
                             hwnd, class_name, rect_phys)
                return None
            tray_hwnd = win32gui.FindWindowEx(hwnd, 0, "TrayNotifyWnd", None) or None
            tasklist_rect_phys = find_tasklist_rect(hwnd)
            
            # The taskbar's QScreen: its monitor's device name first, else the physical overlap (#373).
            screen = find_screen_for_taskbar(rect_phys, monitor_device_name_for_hwnd(hwnd),
                                             all_screens, primary_screen)
            if screen is not None:
                logger.debug("Taskbar HWND %s is on screen %s", hwnd,
                             stable_pseudonym(screen.name(), "DISPLAY"))
            if not screen:
                logger.error(f"Robust screen detection failed for HWND {hwnd}. This should not happen.")
                return None

            # Get the monitor info for the monitor that contains the taskbar's top-left corner.
            monitor = win32api.MonitorFromPoint((rect_phys[0], rect_phys[1]), MONITOR_DEFAULTTONEAREST)
            
            monitor_info = win32api.GetMonitorInfo(monitor)
            work_area_phys = monitor_info.get("Work", (0, 0, 0, 0))
            dpi_scale = get_dpi_for_monitor(monitor, hwnd) or screen.devicePixelRatio()
            physical_height = rect_phys[3] - rect_phys[1]
            logical_height = int(round(physical_height / dpi_scale)) if dpi_scale > 0 else 0
            is_primary_qt = (screen == primary_screen)
            
            screen_geo = screen.geometry()
            # One snapshot: the apps span and the Widgets box always come from the same probe.
            apps_extent, apps_source, widgets_extent, _pending = taskbar_layout_for(hwnd)
            if not taskbar_layout_matches_bar(hwnd, rect_phys, is_primary=is_primary_qt):
                # Probed on another edge / thickness of this bar (a live Taskbar position change): that
                # layout's boxes are not this one's. Unknown until the new dock's probe lands - the
                # dock change requests it at once (PositionManager._refresh_trayless_bar_layout).
                apps_extent = find_apps_rect(hwnd)
                apps_source = "hwnd" if apps_extent is not None else None
                widgets_extent = None
            widgets_rect = get_widgets_rect(hwnd) if is_primary_qt else None
            if is_primary_qt and widgets_extent is not None and taskbar_layout_aged(hwnd):
                # The aged-box rule (keep the last Widgets box) is for the tray-less bars, which the
                # background refresh re-probes every 30 s. The primary gets no such refresh: an old
                # box answers "unknown" here, as before #373, so the #200 probe's fresher rect
                # (widgets_rect, 30 s) wins in widgets_button_span_x - longer weather text can't put
                # the widget on it (#473 review).
                widgets_extent = None
            return TaskbarInfo(
                hwnd=hwnd,
                tray_hwnd=tray_hwnd,
                tasklist_rect=tasklist_rect_phys,
                rect=rect_phys,
                screen_name=screen.name(),
                screen_geometry=(screen_geo.left(), screen_geo.top(), screen_geo.width(), screen_geo.height()),
                work_area=work_area_phys,
                dpi_scale=dpi_scale,
                is_primary=is_primary_qt,
                height=logical_height,
                # The #200 nudge's probe: primary only (its cache holds ONE bar - asking for each bar
                # would make it thrash). A secondary bar's Widgets box is ``widgets_extent`` below,
                # from the per-HWND layout cache (#373). Cached + non-blocking. Pass the
                # Shell_TrayWnd root (`hwnd`), not tray_hwnd - the button is under the taskbar frame.
                widgets_rect=widgets_rect,
                monitor_rect=tuple(monitor_info["Monitor"]) if monitor_info.get("Monitor") else None,
                apps_extent=apps_extent,
                apps_extent_source=apps_source,
                widgets_extent=widgets_extent,
                toolbars_rect=find_toolbar_bands_rect(hwnd),
            )
        except win32gui.error as e:
            if e.winerror != 0:
                logger.warning(f"win32gui error during taskbar processing for HWND {hwnd}: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error during taskbar processing for HWND {hwnd}: {e}")
            return None

    # --- Main execution block of get_all_taskbar_info ---
    seen: set = set()

    def add(hwnd: int) -> None:
        if hwnd in seen:
            return
        seen.add(hwnd)
        taskbar_info = process_taskbar(hwnd)
        if taskbar_info:
            taskbars.append(taskbar_info)

    try:
        primary_hwnd = win32gui.FindWindow("Shell_TrayWnd", None)
        if primary_hwnd:
            add(primary_hwnd)

        def enum_callback(hwnd: int, _: Any) -> bool:
            add(hwnd)
            return True

        win32gui.EnumWindows(enum_callback, None)
    except Exception as e:
        logger.error(f"Failed during taskbar enumeration: {e}", exc_info=True)

    # Start / Search open on a SECONDARY display takes that display's Shell_SecondaryTrayWnd out of
    # EnumWindows for as long as it is open - same HWND, top-level, visible, uncloaked, same rect (Win11
    # 26H2 VM probe, 2026-11-26) - while FindWindowEx still finds it. Without this walk the bar was
    # "gone": its mirror was torn down and rebuilt, and a widget preferring that display fell back to
    # the primary / free-float (#629). The primary never had this: it is found with FindWindow above.
    # Own try: a failed walk keeps the EnumWindows results. Bounded: stops on 0, a repeat, or the cap.
    try:
        prev = 0
        for _ in range(constants.taskbar.taskbar.SECONDARY_TASKBAR_FIND_CAP):
            hwnd = win32gui.FindWindowEx(0, prev, "Shell_SecondaryTrayWnd", None)
            if not hwnd or hwnd == prev:
                break
            prev = hwnd
            if hwnd in seen:
                continue
            if dwm.is_cloaked(hwnd):
                seen.add(hwnd)
                continue
            before = len(taskbars)
            add(hwnd)
            if len(taskbars) > before:
                logger.debug("Taskbar HWND %s found by FindWindowEx only (not in EnumWindows - Start or "
                             "Search open on its display?).", hwnd)
    except Exception as e:
        logger.debug("Secondary taskbar FindWindowEx walk failed: %s", e)

    if not taskbars:
        logger.warning("No taskbars found. Returning fallback.")
        return [TaskbarInfo.create_primary_fallback_taskbar_info()]

    return taskbars


def _select_taskbar_for_screen(
    taskbars: List[TaskbarInfo], preferred_screen_name: str
) -> Optional[TaskbarInfo]:
    """
    Find the taskbar living on the user's preferred monitor (#72 / #166).

    Matches on any of several identities so that a single Qt-vs-WinAPI naming or
    DPI desync (common on mixed-DPI multi-monitor setups, e.g. dual 4K at 150%)
    does not silently drop the preference and fall back to primary:

      1. the name stored at enumeration time (``TaskbarInfo.screen_name``),
      2. the freshly re-resolved ``get_screen().name()``, and
      3. geometry equality with the preferred QScreen (name-independent).

    Returns the matching ``TaskbarInfo``, or ``None`` if the preferred monitor
    simply has no taskbar to attach to (e.g. "Show taskbar on all displays" is
    off) - the caller then falls back to primary and logs why.
    """
    preferred_screen = next(
        (s for s in QApplication.screens() if s.name() == preferred_screen_name), None
    )
    preferred_geo = preferred_screen.geometry() if preferred_screen is not None else None

    for tb in taskbars:
        if tb.screen_name == preferred_screen_name:
            return tb
        resolved = tb.get_screen()
        if resolved is not None and resolved.name() == preferred_screen_name:
            return tb
        if (
            preferred_geo is not None
            and resolved is not None
            and resolved.geometry() == preferred_geo
        ):
            return tb
    return None


# The preferred-monitor fallback is logged at most once per distinct state, not once per reposition
# tick. get_taskbar_info() runs on the ~1s safety-net loop, so an unmatched preferred monitor (a
# taskbar-less accessory display like the Corsair Xeneon Edge, #188) otherwise spammed this INFO line
# every second and bloated Support Bundles. Keyed on (preferred, taskbar set) so a genuine topology
# change (monitor plugged/unplugged, or a changed preference) still logs once more.
# Throttled PER preferred name ({preferred: taskbar set}): with "Show on all taskbars" (#229) the main
# widget and each mirror resolve different preferred screens every tick, and one shared key made
# them evict each other - every lookup logged again. None (tests reset it so) means empty.
_last_fallback_log_key: Optional[Dict[str, tuple]] = None


def get_taskbar_for_screen(screen_name: Optional[str]) -> Optional[TaskbarInfo]:
    """The taskbar on the screen named ``screen_name`` (a QScreen.name()), or None when that screen has
    none - never the primary as a fallback (get_taskbar_info's job). Used by the fullscreen gate under
    Free Move, which judges the taskbar of the monitor the widget actually sits on (#716)."""
    if not screen_name:
        return None
    try:
        return _select_taskbar_for_screen(get_all_taskbar_info(), screen_name)
    except Exception as e:
        logger.debug("Taskbar lookup for screen %r failed: %s", screen_name, e)
        return None


def _log_preferred_monitor_fallback(
    preferred_screen_name: str, taskbars: List[TaskbarInfo]
) -> None:
    """
    Log (at INFO, so it lands in Support Bundles) exactly why a preferred-monitor
    selection fell back to primary: the preferred name plus every enumerated
    taskbar's class, stored name, re-resolved name, and geometry. Turns an
    otherwise-silent fallback into an immediately diagnosable one (#72 / #166).

    Throttled to once per distinct (preferred, taskbar-set) state so the ~1s
    safety-net refresh can't spam it (#188).
    """
    global _last_fallback_log_key
    if _last_fallback_log_key is None:
        _last_fallback_log_key = {}
    key = tuple(sorted((tb.hwnd, tb.screen_name) for tb in taskbars))
    if _last_fallback_log_key.get(preferred_screen_name) == key:
        return
    _last_fallback_log_key[preferred_screen_name] = key

    details = []
    for tb in taskbars:
        resolved = tb.get_screen()
        details.append(
            "[%s hwnd=%s stored='%s' resolved='%s' geo=%s]"
            % (
                "primary" if tb.is_primary else "secondary",
                tb.hwnd,
                tb.screen_name,
                resolved.name() if resolved is not None else None,
                tb.screen_geometry,
            )
        )
    logger.info(
        "Preferred monitor '%s' did not match any of %d taskbar(s); using primary. "
        "Enumerated taskbars: %s. If the preferred monitor is connected but has no taskbar of "
        "its own, 'Float on a display without a taskbar' (free_float) keeps the widget on it, or "
        "turn on Windows' 'Show my taskbar on all displays' (Settings shows this under Preferred "
        "Monitor, rc.2 W13).",
        preferred_screen_name,
        len(taskbars),
        " ".join(details) if details else "(none)",
    )


_primary_missing_logged = False


def _primary_taskbar(taskbars: List[TaskbarInfo]) -> Optional[TaskbarInfo]:
    """The PRIMARY taskbar in an enumeration: the one with a TrayNotifyWnd first (only Shell_TrayWnd
    has it - process_taskbar's readiness gate requires it there, and a Shell_SecondaryTrayWnd never
    has one), else the bar on Qt's primary screen, else None. The tray first: is_primary is Qt's
    view, which lags a Windows primary-display change (primaryScreenChanged comes later) and
    find_screen_for_taskbar labels an unmatched bar as the primary's. A list holding only the hwnd-0 fallback
    answers that fallback. Never a secondary bar: with the primary momentarily missing the main
    widget must hold its spot, not dock to another monitor."""
    real = [tb for tb in taskbars if getattr(tb, "hwnd", 0)]
    if not real:
        return taskbars[0] if taskbars else None
    for tb in real:
        tray = getattr(tb, "tray_hwnd", None)
        if isinstance(tray, int) and tray:
            return tb
    for tb in real:
        if tb.is_primary:
            return tb
    return None


def _log_primary_taskbar_missing(taskbars: List[TaskbarInfo]) -> None:
    """INFO once per absence (get_taskbar_info runs several times a tick); reset when it is back."""
    global _primary_missing_logged
    if _primary_missing_logged:
        return
    _primary_missing_logged = True
    logger.info("Primary taskbar not readable (%d secondary bar(s) found) - not docking to a "
                "secondary bar; using the fallback taskbar until it is back.", len(taskbars))


def get_free_float_screen(preferred_screen_name: Optional[str]) -> Optional[QScreen]:
    """
    Return the QScreen the widget should FREE-FLOAT on, or None to dock to a taskbar as usual.

    Free-float applies only when the user's preferred monitor is (a) set, (b) currently connected, and
    (c) has NO taskbar of its own (e.g. the Corsair Xeneon Edge, or a secondary display with "Show
    taskbar on all displays" off). In every other case - no preference, preferred monitor disconnected,
    or the preferred monitor has a taskbar - this returns None and the normal docking path runs (#188).
    """
    if not preferred_screen_name:
        return None
    try:
        screen = next((s for s in QApplication.screens() if s.name() == preferred_screen_name), None)
        if screen is None:
            return None  # preferred monitor not connected -> the primary-taskbar fallback is correct
        taskbars = get_all_taskbar_info()
        if not any(getattr(tb, "hwnd", 0) for tb in taskbars):
            # NO taskbar anywhere (only the hwnd-0 fallback, or nothing): Explorer is restarting, not
            # a taskbar-less display. Floating now would put the widget off the bar for the restart;
            # the docked path's hold keeps it hidden at its last spot instead (rc.2 W5, #440 M2).
            return None
        primary_screen = QApplication.primaryScreen()
        is_primary_screen = primary_screen is not None and (
            screen is primary_screen or screen.name() == primary_screen.name())
        if is_primary_screen and _primary_taskbar(taskbars) is None:
            # The PRIMARY display preferred, secondary bars but no primary one: Explorer is
            # re-creating Shell_TrayWnd (restart, auto-hide toggle), not a taskbar-less display - it
            # looked bar-less and floated. The docked path holds instead (get_taskbar_info's hwnd-0
            # fallback). Only for the primary: a bar-less accessory display (a Xeneon) keeps floating
            # through the gap - dropping it put the widget at the fallback spot and re-sized it.
            return None
        if _select_taskbar_for_screen(taskbars, preferred_screen_name) is not None:
            return None  # it has a taskbar of its own -> dock to it normally
        return screen    # present but taskbar-less -> free-float on it
    except Exception as e:  # noqa: BLE001 - fail-safe: never break placement over float detection
        logger.error("get_free_float_screen failed for '%s': %s",
                     stable_pseudonym(preferred_screen_name, "DISPLAY"), e, exc_info=True)
        return None


def get_taskbar_info(preferred_screen_name: Optional[str] = None) -> TaskbarInfo:
    """
    Retrieves the taskbar to attach the widget to.

    By default returns the primary taskbar. If `preferred_screen_name` is
    given and a secondary taskbar exists on that screen, returns *that*
    taskbar instead - this is the implementation hook for the user-facing
    "Preferred Monitor" setting (#72).

    If the preferred screen is no longer present (monitor disconnected,
    settings imported from a different machine, etc.), gracefully falls
    back to the primary taskbar and logs the fallback at INFO so users
    can see why their preference wasn't honored.

    Args:
        preferred_screen_name: Optional QScreen.name() (e.g. "\\\\.\\DISPLAY2").

    Returns:
        TaskbarInfo for the preferred screen if found, else primary, else fallback - never another
        monitor's bar while the primary is missing (the hwnd-0 fallback then; callers hold).
    """
    global _primary_missing_logged
    try:
        all_taskbars = get_all_taskbar_info()

        if preferred_screen_name:
            preferred_tb = _select_taskbar_for_screen(all_taskbars, preferred_screen_name)
            if preferred_tb is not None:
                logger.debug(
                    "Preferred taskbar selected for screen '%s': HWND=%s",
                    preferred_screen_name, preferred_tb.hwnd,
                )
                return preferred_tb
            _log_preferred_monitor_fallback(preferred_screen_name, all_taskbars)

        primary_taskbar = _primary_taskbar(all_taskbars)
        if primary_taskbar is None:
            # Secondary bars only: the primary Shell_TrayWnd is being re-created or is unreadable for a
            # moment (Explorer restart, an auto-hide toggle). This used to return all_taskbars[0] - a
            # SECONDARY bar - so the main widget docked onto another monitor's taskbar, over its mirror,
            # for up to 2 s (VM pass 2026-12-25, BUG 1). The hwnd-0 fallback makes the callers hold
            # the last good position instead (holding_for_taskbar, rc.2 W5).
            _log_primary_taskbar_missing(all_taskbars)
            return TaskbarInfo.create_primary_fallback_taskbar_info(quiet=True)
        _primary_missing_logged = False
        logger.debug("Primary taskbar selected: HWND=%s (Is fallback: %s)", primary_taskbar.hwnd, primary_taskbar.hwnd == 0)
        return primary_taskbar
    except Exception as e:
        logger.error("Error selecting taskbar info: %s. Returning fallback.", e, exc_info=True)
        try:
            return TaskbarInfo.create_primary_fallback_taskbar_info()
        except RuntimeError:
            raise


def get_taskbar_height() -> int:
    """
    Gets the logical height of the primary taskbar.

    Returns:
        int: Height in logical pixels. Returns default if detection fails.
    """
    try:
        taskbar_info = get_taskbar_info()
        if taskbar_info.hwnd == 0 and taskbar_info.height <= 0:
            logger.warning("Using default taskbar height as detection failed.")
            return constants.taskbar.taskbar.DEFAULT_HEIGHT
        return taskbar_info.height
    except Exception as e:
        logger.error("Error getting taskbar height: %s. Returning default.", e)
        return constants.taskbar.taskbar.DEFAULT_HEIGHT
 
          

def is_autohide_enabled(taskbar_hwnd: int) -> bool:
    """True when the taskbar ``taskbar_hwnd`` has auto-hide on (SHAppBarMessage ABM_GETSTATE)."""
    abd = APPBARDATA()
    abd.cbSize = ctypes.sizeof(abd)
    abd.hWnd = taskbar_hwnd
    state_flags = windll.shell32.SHAppBarMessage(constants.shell.api.ABM_GETSTATE, byref(abd))
    return bool(state_flags & constants.shell.api.ABS_AUTOHIDE)


def autohide_bar_offset(bar_rect: Tuple[int, int, int, int],
                        monitor_rect: Tuple[int, int, int, int],
                        edge: constants.TaskbarEdge) -> int:
    """How far (physical px, >= 0) an auto-hide bar has slid outward from sitting flush on its edge of
    ``monitor_rect``: 0 while it is fully out, about its thickness once it is hidden."""
    e = constants.taskbar.edge
    if edge == e.BOTTOM:
        return max(0, bar_rect[3] - monitor_rect[3])
    if edge == e.TOP:
        return max(0, monitor_rect[1] - bar_rect[1])
    if edge == e.LEFT:
        return max(0, monitor_rect[0] - bar_rect[0])
    if edge == e.RIGHT:
        return max(0, bar_rect[2] - monitor_rect[2])
    return 0


def autohide_bar_hidden(bar_rect: Tuple[int, int, int, int],
                        monitor_rect: Tuple[int, int, int, int],
                        edge: constants.TaskbarEdge,
                        tolerance: int = constants.taskbar.taskbar.AUTOHIDE_TOLERANCE) -> bool:
    """True once an auto-hide bar has slid (all but a few px) off its edge of ``monitor_rect``."""
    e = constants.taskbar.edge
    if edge == e.BOTTOM:
        return bar_rect[1] >= monitor_rect[3] - tolerance
    if edge == e.TOP:
        return bar_rect[3] <= monitor_rect[1] + tolerance
    if edge == e.LEFT:
        return bar_rect[2] <= monitor_rect[0] + tolerance
    if edge == e.RIGHT:
        return bar_rect[0] >= monitor_rect[2] - tolerance
    return False


def _valid_monitor_rect(rect: Any) -> bool:
    return bool(rect) and len(rect) == 4 and rect[2] - rect[0] > 0 and rect[3] - rect[1] > 0


def is_taskbar_visible(taskbar_info: Optional[TaskbarInfo], autohide: Optional[bool] = None) -> bool:
    """
    Checks if the taskbar is in a visible state based on its own properties.

    ``autohide``: the bar's auto-hide state when the caller already read it this tick (#135, the
    widget's hook sync); None reads it here.
    """
    if not taskbar_info:
        return False
    
    # If the handle is 0, it means we are using a fallback TaskbarInfo (e.g. detection failed).
    # In this case, we default to TRUE (visible) to prevent the widget from disappearing
    # just because the API is flaky.
    if taskbar_info.hwnd == 0:
        return True

    if not win32gui.IsWindow(taskbar_info.hwnd):
        return False

    try:
        # CHECK 1: Is the window itself programmatically visible?
        if not win32gui.IsWindowVisible(taskbar_info.hwnd):
            return False

        # CHECK 2: Is it an auto-hiding taskbar that is currently hidden?
        if autohide is None:
            autohide = is_autohide_enabled(taskbar_info.hwnd)
        if autohide:
            # Physical px against the bar's own monitor (GetMonitorInfo) when known - the same test the
            # auto-hide ride uses (#135), so the two never disagree. Qt's logical geometry * dpi below
            # misplaces a scaled monitor that doesn't start at 0 (a 150% screen under a 100% primary).
            if _valid_monitor_rect(taskbar_info.monitor_rect):
                return not autohide_bar_hidden(taskbar_info.rect, taskbar_info.monitor_rect,
                                               taskbar_info.get_edge_position())
            screen = taskbar_info.get_screen()
            if not screen: return False

            screen_geo = screen.geometry()
            dpi = taskbar_info.dpi_scale
            screen_rect_phys = (
                int(screen_geo.left() * dpi), int(screen_geo.top() * dpi),
                int(screen_geo.right() * dpi) + 1, int(screen_geo.bottom() * dpi) + 1
            )
            tb_rect_phys = taskbar_info.rect
            edge = taskbar_info.get_edge_position()
            
            tolerance = constants.taskbar.taskbar.AUTOHIDE_TOLERANCE
            if edge == constants.taskbar.edge.BOTTOM and tb_rect_phys[1] >= screen_rect_phys[3] - tolerance: return False
            if edge == constants.taskbar.edge.TOP and tb_rect_phys[3] <= screen_rect_phys[1] + tolerance: return False
            if edge == constants.taskbar.edge.LEFT and tb_rect_phys[2] <= screen_rect_phys[0] + tolerance: return False
            if edge == constants.taskbar.edge.RIGHT and tb_rect_phys[0] >= screen_rect_phys[2] - tolerance: return False

        return True

    except Exception as e:
        logger.error(f"Error checking taskbar visibility for HWND={taskbar_info.hwnd}: {e}", exc_info=True)
        return False


def is_rdp_client_covering_monitor(hwnd: int, class_name: str,
                                   monitor_rect: Optional[Tuple[int, int, int, int]]) -> bool:
    """
    True when ``hwnd`` is a full-screen Remote Desktop client window (no caption) whose rect
    contains the whole ``monitor_rect`` - the multi-monitor RDP session ("Use all my monitors"), one
    window spanning every monitor, that the window == monitor fullscreen test misses (#132). A
    windowed session (caption on, even maximized) and any other window class are never matched.
    """
    try:
        if class_name not in constants.shell.shell.RDP_CLIENT_WINDOW_CLASSES or not monitor_rect:
            return False
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        if (style & win32con.WS_CAPTION) == win32con.WS_CAPTION:
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        m_left, m_top, m_right, m_bottom = monitor_rect
        return left <= m_left and top <= m_top and right >= m_right and bottom >= m_bottom
    except Exception:
        return False


def is_window_on_screen(hwnd: int) -> bool:
    """
    True when ``hwnd`` is a live window that is actually drawn: it exists, is visible, and is not
    DWM-cloaked. A foreground reading that fails this (NULL during an activation hand-off, a window
    already destroyed, an invisible or cloaked monitor-sized helper) says nothing about whether a
    fullscreen app still covers the taskbar, so the fullscreen gate treats it as no information
    rather than as "not covered" (#503).
    """
    try:
        if not hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return False
    except Exception:
        return False
    return not dwm.is_cloaked(int(hwnd))


def _is_non_rude(hwnd: int) -> bool:
    """True when ``hwnd`` carries the shell's NonRudeHWND property (never treated as fullscreen)."""
    try:
        return bool(windll.user32.GetPropW(wintypes.HWND(int(hwnd)), constants.shell.shell.NON_RUDE_WINDOW_PROP))
    except Exception:
        return False


def window_fills_monitor(hwnd: int, monitor_rect: Optional[Tuple[int, int, int, int]]) -> bool:
    """
    The fullscreen test: ``hwnd`` covers at least the whole ``monitor_rect``.

    Exactly the monitor, or - #726 - larger than it, without a normal window frame. Windows keeps the
    taskbar under a window that overshoots the monitor just as it does under an exact fit; an app can
    end up a few px over after the display is resized or rescaled under it (a monitor power cycle).
    Measured on Win11 26300: 1-20 px over on any side drops the taskbar out of the topmost band, 1 px
    SHORT on any side does not, and neither does a window with both a caption and a sizing frame. That
    frame is what tells an ordinary maximized window (it overshoots an auto-hide desktop by its
    borders) from a fullscreen one. An exact fit counts whatever its frame, as it always has.
    """
    if not monitor_rect:
        return False
    rect, monitor = tuple(win32gui.GetWindowRect(hwnd)), tuple(monitor_rect)
    if rect == monitor:
        return True
    try:
        if not (rect[0] <= monitor[0] and rect[1] <= monitor[1]
                and rect[2] >= monitor[2] and rect[3] >= monitor[3]):
            return False
        framed = win32con.WS_CAPTION | win32con.WS_THICKFRAME
        if (win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & framed) == framed or _is_non_rude(hwnd):
            return False
        # A see-through overlay across the whole desktop (a region capture, screen annotation) is larger
        # than the monitor too, and the taskbar shows through it.
        if _is_passive_overlay(hwnd):
            return False
        return not win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_LAYERED or \
            _is_opaque_enough_layered(hwnd, 0)
    except Exception:
        return False


def _fills_its_monitor(hwnd: int) -> bool:
    """True when ``hwnd`` is fullscreen on its own monitor (window_fills_monitor)."""
    return window_fills_monitor(hwnd, win32api.GetMonitorInfo(
        win32api.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)).get('Monitor'))


def _is_passive_overlay(hwnd: int) -> bool:
    """
    True for a window that can never be the foreground or is see-through: click-through
    (WS_EX_TRANSPARENT), no-activate (WS_EX_NOACTIVATE) or layered at alpha 0. A monitor-sized one
    of those (a screen-share border, a recorder's region frame) covers nothing - the taskbar shows
    through it - so it must not turn the small toolbar it owns into a "fullscreen" cover (#659).
    """
    try:
        ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if ex & (win32con.WS_EX_TRANSPARENT | win32con.WS_EX_NOACTIVATE):
            return True
        if ex & win32con.WS_EX_LAYERED:
            try:
                _key, alpha, flags = win32gui.GetLayeredWindowAttributes(hwnd)
            except Exception:
                return False   # drawn with UpdateLayeredWindow: no attributes to read
            return bool(flags & win32con.LWA_ALPHA) and alpha == 0
    except Exception:
        return False
    return False


def fullscreen_cover_window(hwnd: int) -> int:
    """
    The fullscreen window ``hwnd`` belongs to, or 0: ``hwnd`` itself when it fills its monitor,
    otherwise the nearest window up its OWNER chain, of the same process and on screen, that does.

    A video player's fullscreen controls (VLC's timeline bar) are a small window owned by the
    fullscreen video. Clicking them makes them the foreground, yet Windows keeps the taskbar under
    the video - the window that owns the foreground is still fullscreen - so the widget must stay
    hidden too (#659). Owned windows only: an unrelated window of the same app (a second browser
    window) is a real switch away, and Windows brings the taskbar back for it.
    """
    try:
        if not is_window_on_screen(hwnd):
            return 0
        if _fills_its_monitor(hwnd):
            return int(hwnd)
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        seen = {int(hwnd)}
        current = hwnd
        for _ in range(constants.shell.shell.FULLSCREEN_OWNER_CHAIN_MAX_DEPTH):
            owner = win32gui.GetWindow(current, win32con.GW_OWNER)
            if not isinstance(owner, int) or not owner or owner in seen:
                return 0
            seen.add(owner)
            if win32process.GetWindowThreadProcessId(owner)[1] != pid:
                return 0
            if is_window_on_screen(owner) and not _is_passive_overlay(owner) and _fills_its_monitor(owner):
                return owner
            current = owner
    except Exception:
        return 0
    return 0


_SHELL_COVER_EXEMPT_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd")


def _covers_monitor_rect(hwnd: int, monitor_rect: Tuple[int, int, int, int]) -> bool:
    """``hwnd`` is fullscreen on ``monitor_rect`` (window_fills_monitor), or it is a caption-less RDP
    client containing it (#132)."""
    if window_fills_monitor(hwnd, monitor_rect):
        return True
    class_name = win32gui.GetClassName(hwnd)
    return class_name in constants.shell.shell.RDP_CLIENT_WINDOW_CLASSES and \
        is_rdp_client_covering_monitor(hwnd, class_name, monitor_rect)


def _is_opaque_enough_layered(hwnd: int, known_cover: int) -> bool:
    """For the Z-order walk only: a WS_EX_LAYERED window hides the taskbar only when it reads back an
    LWA_ALPHA of at least FULLSCREEN_LAYERED_COVER_MIN_ALPHA, or it is ``known_cover`` - the window the
    gate already judged covering from the foreground. A color-keyed or per-pixel-alpha overlay can't be
    read and is usually see-through (a desktop pet, a crosshair, a recorder frame), yet Explorer drops
    the taskbar's topmost for it all the same; counting it would hide the widget all day."""
    if known_cover and int(hwnd) == int(known_cover):
        return True
    try:
        _key, alpha, flags = win32gui.GetLayeredWindowAttributes(hwnd)
    except Exception:
        return False   # drawn with UpdateLayeredWindow: nothing to read
    return bool(flags & win32con.LWA_ALPHA) and \
        int(alpha) >= constants.shell.shell.FULLSCREEN_LAYERED_COVER_MIN_ALPHA


def _is_cover_candidate(hwnd: int, monitor_rect: Tuple[int, int, int, int], own_pid: int,
                        known_cover: int = 0) -> bool:
    """A window that, sitting above a taskbar, hides it: drawn (visible, not cloaked, not minimized),
    not ours, not the shell's, not see-through, not NonRudeHWND, and filling the taskbar's monitor."""
    if not _covers_monitor_rect(hwnd, monitor_rect):
        return False
    if not is_window_on_screen(hwnd) or win32gui.IsIconic(hwnd):
        return False
    if win32process.GetWindowThreadProcessId(hwnd)[1] == own_pid:
        return False
    if win32gui.GetClassName(hwnd) in _SHELL_COVER_EXEMPT_CLASSES:
        return False
    if _is_passive_overlay(hwnd) or _is_non_rude(hwnd):
        return False
    if win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_LAYERED and \
            not _is_opaque_enough_layered(hwnd, known_cover):
        return False
    return get_process_name_from_hwnd(hwnd) != "explorer.exe"


_zwalk_trouble_logged = False


def _log_zwalk_trouble_once(message: str, *args: Any) -> None:
    """The walk fell back to "no cover" (it raised, or hit FULLSCREEN_ZORDER_WALK_LIMIT): the gate then
    judges from the foreground alone, as before #716. Once per run at INFO, so a support bundle shows it."""
    global _zwalk_trouble_logged
    if _zwalk_trouble_logged:
        logger.debug(message, *args)
        return
    _zwalk_trouble_logged = True
    logger.info(message, *args)


def _taskbar_monitor_rect(taskbar_info: Any, tb: int) -> Optional[Tuple[int, int, int, int]]:
    """The taskbar's monitor rect: TaskbarInfo's own (physical, from GetMonitorInfo) when it has one,
    else looked up from the taskbar window."""
    own = getattr(taskbar_info, "monitor_rect", None)
    if isinstance(own, tuple) and len(own) == 4 and all(isinstance(v, int) for v in own):
        return own
    monitor_rect = win32api.GetMonitorInfo(
        win32api.MonitorFromWindow(tb, MONITOR_DEFAULTTONEAREST)).get('Monitor')
    if not monitor_rect or len(tuple(monitor_rect)) != 4:
        return None
    return tuple(monitor_rect)


def taskbar_fullscreen_cover(taskbar_info: Optional[TaskbarInfo], known_cover: int = 0) -> int:
    """
    The fullscreen window that covers ``taskbar_info``'s taskbar right now, or 0 (#716).

    Not judged from the foreground: walks the Z-order UP from the taskbar window and returns the
    first window above it that fills the taskbar's monitor (see _is_cover_candidate). That is what
    the user sees - the taskbar under a fullscreen window - whichever monitor has the focus.

    Windows' own rule is per monitor: when the top window on a monitor is fullscreen, Explorer drops
    THAT monitor's taskbar out of the topmost band, and the video then sits above it until it is
    minimized, closed or leaves fullscreen - a click on another monitor changes nothing there (VM
    probe, Win11 26300: Shell_TrayWnd and Shell_SecondaryTrayWnd alike). The walk reads the result
    of that rule instead of re-implementing it: whenever Explorer brings the taskbar back on top
    (the user clicks it, a window is minimized), the video is below it again and this returns 0.

    Cheap: with the taskbar topmost only the topmost band is above it.

    ``known_cover``: the window the caller's gate already judges covering from the foreground; a
    layered window counts only as that or when readably opaque (_is_opaque_enough_layered).
    """
    try:
        tb = int(getattr(taskbar_info, "hwnd", 0) or 0) if taskbar_info else 0
        if not tb or not win32gui.IsWindow(tb):
            return 0
        monitor_rect = _taskbar_monitor_rect(taskbar_info, tb)
        if monitor_rect is None:
            return 0
        own_pid = os.getpid()
        known_cover = int(known_cover or 0) if isinstance(known_cover, int) else 0
        cur = tb
        for _ in range(constants.shell.shell.FULLSCREEN_ZORDER_WALK_LIMIT):
            cur = win32gui.GetWindow(cur, win32con.GW_HWNDPREV)
            if not isinstance(cur, int) or not cur:
                return 0
            try:
                if win32gui.IsWindowVisible(cur) and _is_cover_candidate(cur, monitor_rect, own_pid, known_cover):
                    return int(cur)
            except win32gui.error:
                continue   # closed mid-walk
        _log_zwalk_trouble_once("Z-order fullscreen cover check stopped at %d windows above the taskbar; "
                                "judging from the foreground only", constants.shell.shell.FULLSCREEN_ZORDER_WALK_LIMIT)
        return 0
    except Exception as e:
        _log_zwalk_trouble_once("Z-order fullscreen cover check failed (%s); judging from the foreground only", e)
        return 0


def describe_taskbar_covers(taskbar_info: Optional[TaskbarInfo], limit: int = 8) -> List[str]:
    """For the support bundle (#726): each drawn window, ours and the shell's aside, that fills the
    taskbar's monitor or misses it by up to FULLSCREEN_NEAR_MISS_PX a side - class, rect, styles, above
    or below the taskbar, whether it fills the monitor and whether the Z-order check would count it.
    No window titles. What a "widget over a fullscreen app" report turns on. Top of the Z-order first."""
    tb = int(getattr(taskbar_info, "hwnd", 0) or 0) if taskbar_info else 0
    if not tb or not win32gui.IsWindow(tb):
        return []
    monitor_rect = _taskbar_monitor_rect(taskbar_info, tb)
    if monitor_rect is None:
        return []
    near = constants.shell.shell.FULLSCREEN_NEAR_MISS_PX
    m = monitor_rect
    own_pid, above, out = os.getpid(), True, []
    cur = win32gui.GetWindow(tb, win32con.GW_HWNDFIRST)
    for _ in range(constants.shell.shell.FULLSCREEN_ZORDER_WALK_LIMIT):
        if not cur or len(out) >= limit:
            break
        try:
            if cur == tb:
                above = False
            elif is_window_on_screen(cur) and not win32gui.IsIconic(cur):
                r, cls = tuple(win32gui.GetWindowRect(cur)), win32gui.GetClassName(cur)
                if r[0] <= m[0] + near and r[1] <= m[1] + near and r[2] >= m[2] - near and r[3] >= m[3] - near \
                        and cls not in _SHELL_COVER_EXEMPT_CLASSES \
                        and win32process.GetWindowThreadProcessId(cur)[1] != own_pid:
                    style = win32gui.GetWindowLong(cur, win32con.GWL_STYLE) & 0xFFFFFFFF
                    ex = win32gui.GetWindowLong(cur, win32con.GWL_EXSTYLE) & 0xFFFFFFFF
                    out.append(f"{'above' if above else 'below'} taskbar: class={cls} rect={r} "
                               f"style=0x{style:08X} exstyle=0x{ex:08X} "
                               f"fills_monitor={window_fills_monitor(cur, monitor_rect)} "
                               f"counts={_is_cover_candidate(cur, monitor_rect, own_pid)}")
        except win32gui.error:
            pass   # closed while we looked at it
        try:
            cur = win32gui.GetWindow(cur, win32con.GW_HWNDNEXT)
        except win32gui.error:
            out.append("(list incomplete: a window closed meanwhile)")
            break
    return out


def is_taskbar_obstructed(taskbar_info: Optional[TaskbarInfo], hwnd_to_check: int) -> bool:
    """
    Checks if the taskbar is obstructed by a specific window.

    The goal is simple: widget should be visible whenever the taskbar is visible.
    Only TRUE fullscreen windows (covering the entire monitor) should hide the widget.
    An invisible or DWM-cloaked window covers nothing, whatever its rect (#503).
    """
    try:
        if not hwnd_to_check or not win32gui.IsWindow(hwnd_to_check) or not taskbar_info or not taskbar_info.hwnd:
            return False
        if not is_window_on_screen(hwnd_to_check):
            return False

        # Ignore our own windows (e.g., context menu popups)
        own_pid = os.getpid()
        _, check_pid = win32process.GetWindowThreadProcessId(hwnd_to_check)
        if own_pid == check_pid:
            return False

        # Ignore desktop and shell windows
        class_name = win32gui.GetClassName(hwnd_to_check)
        if class_name in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            return False

        # Ignore explorer.exe (File Explorer, desktop, etc.)
        process_name = get_process_name_from_hwnd(hwnd_to_check)
        if process_name == "explorer.exe":
            return False

        # Check if window is on the same monitor as the taskbar
        try:
            fg_monitor = win32api.MonitorFromWindow(hwnd_to_check, MONITOR_DEFAULTTONEAREST)
            tb_monitor = win32api.MonitorFromWindow(taskbar_info.hwnd, MONITOR_DEFAULTTONEAREST)
            # A multi-monitor RDP session is one window across all monitors - "its" monitor may be
            # another one - so it is judged against the taskbar's monitor before that check (#132).
            if class_name in constants.shell.shell.RDP_CLIENT_WINDOW_CLASSES and \
                    is_rdp_client_covering_monitor(hwnd_to_check, class_name,
                                                   win32api.GetMonitorInfo(tb_monitor).get('Monitor')):
                return True
            # Judged by the FOREGROUND window's monitor, before the owner check below: a video
            # fullscreen on our monitor with its controls in front on ANOTHER monitor still shows
            # the widget (as before #659; players keep their controls on the video's monitor).
            if fg_monitor != tb_monitor:
                return False

            monitor_info = win32api.GetMonitorInfo(fg_monitor)
            monitor_rect = monitor_info.get('Monitor')
            if not monitor_rect:
                return False
            fills_monitor = window_fills_monitor(hwnd_to_check, monitor_rect)
        except win32gui.error:
            return False

        # ONLY obstruction: True fullscreen (window covers ENTIRE monitor, or more - #726)
        # This catches fullscreen games, F11 browser mode, fullscreen videos, etc.
        if fills_monitor:
            return True

        # A fullscreen window's own controls in front (a player's timeline bar, #659): judged by the
        # fullscreen window that owns them - on OUR taskbar's monitor, or another monitor's
        # fullscreen video would hide this widget.
        cover = fullscreen_cover_window(hwnd_to_check)
        if cover and cover != hwnd_to_check:
            try:
                return win32api.MonitorFromWindow(cover, MONITOR_DEFAULTTONEAREST) == tb_monitor
            except win32gui.error:
                return False

        # All other cases: NOT an obstruction (maximized apps, snapped windows, etc.)
        return False

    except Exception as e:
        logger.error(f"Unexpected error in is_taskbar_obstructed: {e}", exc_info=True)
        return False


def is_small_taskbar(taskbar_info: Optional[TaskbarInfo]) -> bool:
    """
    Checks if the taskbar is using the 'small buttons' mode by checking its logical height.
    """
    if not taskbar_info:
        return False
    return 0 < taskbar_info.height <= constants.layout.SMALL_TASKBAR_HEIGHT_THRESHOLD

def horizontal_taskbar_strip(taskbar_info: TaskbarInfo, edge: constants.TaskbarEdge,
                             dpi_scale: float) -> Tuple[float, float]:
    """The visible strip a TOP/BOTTOM taskbar occupies, as ``(top, height)`` in logical px.

    One source of truth for the widget's size (``layout._horizontal_dock_height``), its position
    (``PositionCalculator._calculate_horizontal_position``) and the drag constraint, so the three
    can't disagree about where the strip is.

    - Height: the work-area inset (``geometry()`` minus ``availableGeometry()``, #104/PR #110),
      capped by the taskbar WINDOW's own height. The cap is new in #322: a third-party tool that
      moves the taskbar, or a second appbar on the same edge, can reserve more work area than the
      taskbar covers, and sizing to the inset then hung the widget off the bar. A widget can never
      usefully be taller than the taskbar window, so the cap only ever tightens. When the work area
      isn't inset at all (auto-hide, or the Win11 26200 quirk - #135/#221) the window height is used.
    - Top: anchored to the STABLE screen edge, never ``taskbar_info.rect[1]``, which slides while an
      auto-hide taskbar animates (#135). A docked bar always covers the edge-most ``height`` px.
    """
    screen = taskbar_info.get_screen()
    full_geom = screen.geometry()
    avail_geom = screen.availableGeometry()
    if not isinstance(avail_geom, QRect):
        avail_geom = full_geom
    scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    window_h = (taskbar_info.rect[3] - taskbar_info.rect[1]) / scale

    if edge == constants.TaskbarEdge.TOP:
        inset = avail_geom.top() - full_geom.top()
    else:
        inset = full_geom.bottom() - avail_geom.bottom()

    if inset > 0 and window_h > 0:
        height = min(inset, window_h)
    else:
        height = inset if inset > 0 else window_h

    top = full_geom.top() if edge == constants.TaskbarEdge.TOP else (full_geom.bottom() + 1) - height
    return top, height


def vertical_taskbar_strip(taskbar_info: TaskbarInfo, edge: constants.TaskbarEdge,
                           dpi_scale: float) -> Tuple[float, float]:
    """The visible strip a LEFT/RIGHT taskbar occupies, as ``(x_origin, thickness)`` in logical px.

    Twin of ``horizontal_taskbar_strip``: one source of truth for the side-bar widget's width
    (``WidgetLayoutManager``), its x (``PositionCalculator._calculate_vertical_position``), the drag
    constraint and ``dock_signature``, so the four can't disagree about where the bar is.

    - Thickness: the work-area inset, capped by the taskbar WINDOW's width (a second appbar on the
      same edge reserves more than the taskbar covers). No inset at all (auto-hide, #221 quirk): the
      window width.
    - x: the STABLE screen edge, never ``taskbar_info.rect[0]``, which slides while an auto-hide bar
      animates (#135).
    """
    screen = taskbar_info.get_screen()
    full_geom = screen.geometry()
    avail_geom = screen.availableGeometry()
    if not isinstance(avail_geom, QRect):
        avail_geom = full_geom
    scale = dpi_scale if dpi_scale and dpi_scale > 0 else 1.0
    rect = getattr(taskbar_info, "rect", None)
    if isinstance(rect, (tuple, list)) and len(rect) == 4 and all(isinstance(v, (int, float)) for v in rect):
        window_w = (rect[2] - rect[0]) / scale
    else:
        window_w = 0.0   # no usable window rect

    if edge == constants.TaskbarEdge.RIGHT:
        inset = full_geom.right() - avail_geom.right()
    else:
        inset = avail_geom.left() - full_geom.left()

    if inset > 0 and window_w > 0:
        thickness = min(inset, window_w)
    else:
        thickness = inset if inset > 0 else window_w

    if inset > 0 and 0 < window_w < inset:
        # Another appbar shares the edge: the reserved band is wider than the taskbar, and the
        # taskbar may not be the part touching the screen edge - take x from its window. Safe here:
        # a bar that reserves work area is not auto-hiding, so the rect doesn't slide (#135).
        x_origin = physical_to_logical(rect[0], full_geom.left(), scale)   # around Qt's screen origin
    elif edge == constants.TaskbarEdge.RIGHT:
        x_origin = (full_geom.right() + 1) - thickness
    else:
        x_origin = full_geom.left()
    return x_origin, thickness


def rect_overlaps_y(top: float, bottom: float, widgets_rect: Optional[Tuple[int, int, int, int]],
                    dpi_scale: float, origin: float = 0.0) -> bool:
    """The side-bar twin of ``rect_overlaps_x``: True if ``[top, bottom]`` (logical px) overlaps the
    Widgets/weather element's y-extent. On a LEFT/RIGHT taskbar the widget and the Widgets button
    share the bar's whole width, so comparing x always "overlapped" (#200 nudge false positive)."""
    if not widgets_rect or dpi_scale <= 0:
        return False
    return (top < physical_to_logical(widgets_rect[3], origin, dpi_scale)
            and bottom > physical_to_logical(widgets_rect[1], origin, dpi_scale))


def dock_signature(taskbar_info: Optional[TaskbarInfo]) -> Optional[tuple]:
    """What the docked widget's SIZE depends on: ``(edge, thickness, dpi_scale, small)``, or None
    for a fallback/unknown taskbar.

    Compared on every taskbar change so the widget is re-sized only when its dock geometry changed -
    e.g. Win11's native taskbar size switched Default (48 px) <-> Small (32 px) while running, or the
    bar moved to another edge (#322) - and not on a plain move, which only needs a reposition.

    Built from the STABLE values ``WidgetLayoutManager`` sizes from, never the window's position:
    a horizontal bar's thickness is ``horizontal_taskbar_strip`` (work-area inset, else the window
    HEIGHT), a side bar's is ``vertical_taskbar_strip`` (inset, else the window WIDTH); neither changes
    while an auto-hide bar slides (#135).
    """
    if taskbar_info is None or taskbar_info.hwnd == 0:
        return None
    edge = taskbar_info.get_edge_position()
    dpi = taskbar_info.dpi_scale if taskbar_info.dpi_scale > 0 else 1.0
    if edge in (constants.TaskbarEdge.TOP, constants.TaskbarEdge.BOTTOM):
        _, thickness = horizontal_taskbar_strip(taskbar_info, edge, dpi)
    else:
        _, thickness = vertical_taskbar_strip(taskbar_info, edge, dpi)
    return (edge, round(thickness), round(dpi, 3), is_small_taskbar(taskbar_info))
