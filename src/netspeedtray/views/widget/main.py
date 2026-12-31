from __future__ import annotations

# --- Standard Library Imports ---
import ctypes
import logging
import os
import sys
import time
from ctypes import wintypes
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

# --- Third-Party Imports ---
import win32api
import win32con
import win32gui
import win32process
from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QTimer, Qt
from PyQt6.QtGui import (
    QCloseEvent, QColor, QContextMenuEvent, QFont, QFontMetrics, QHideEvent,
    QIcon, QMouseEvent, QPaintEvent, QPainter, QShowEvent, QWheelEvent
)
from PyQt6.QtWidgets import QApplication, QMenu, QMessageBox, QWidget

# --- First-Party (Local) Imports ---
from netspeedtray import constants
from netspeedtray.core.controller import StatsController as CoreController
from netspeedtray.core.monitor_thread import StatsMonitorThread
from netspeedtray.core.tray_manager import TrayIconManager
from netspeedtray.core.widget_state import WidgetState as CoreWidgetState
from netspeedtray.utils.config import ConfigManager as CoreConfigManager
from netspeedtray.utils.timer_utils import resolve_poll_interval_seconds
from netspeedtray.utils.styles import set_app_reduce_motion
from netspeedtray.utils import color_scheme
from netspeedtray.core.position_manager import PositionManager, WindowState
from netspeedtray.core.input_handler import InputHandler
from netspeedtray.utils.taskbar_utils import (
    get_taskbar_info, is_taskbar_obstructed, is_taskbar_visible,
    get_process_name_from_hwnd, dock_signature, is_window_on_screen, fullscreen_cover_window,
    is_autohide_enabled, taskbar_fullscreen_cover, get_taskbar_for_screen
)
from netspeedtray.core.fullscreen_gate import FullscreenLatch
from netspeedtray.core.autohide_ride import (
    MODE_HIDE_ONLY, MODE_OFF, MODE_RIDE, AutohideRide, RideAction,
)

from netspeedtray.utils.widget_renderer import WidgetRenderer as CoreWidgetRenderer, RenderConfig
from netspeedtray.utils.widget_paint import WidgetMetrics, render_widget, split_network_phases, split_requested
from netspeedtray.core.system_events import SystemEventHandler
from netspeedtray.views.widget.layout import WidgetLayoutManager
from netspeedtray.views.widget.theme import WidgetThemeManager
from netspeedtray.core.startup_manager import StartupManager, is_process_elevated
from netspeedtray.core.config_controller import ConfigController
from netspeedtray.core.update_checker import UpdateChecker
from netspeedtray.core import shutdown_channel
from netspeedtray.utils.helpers import effective_display_mode, hardware_in_hover_card_active, hardware_slots
from netspeedtray.utils.foreground import force_foreground, foreground_next_window
from netspeedtray.utils.window_state import existing_hwnd
from netspeedtray.core.unit_hold import UnitHold

# Display modes whose taskbar widget paints a CPU (and RAM) / GPU (and VRAM) reading - a new value
# for one of them is worth a repaint. Read through effective_display_mode, so with "Show hardware in
# the hover card" on the widget stops repainting for hardware it no longer shows.
_CPU_BAR_MODES = ("cpu_only", "combined", "side_by_side", "cycle")
_GPU_BAR_MODES = ("gpu_only", "combined", "side_by_side", "cycle")


def _feed_connection_state(widget: Any, sample: Any, now: float, runs: Any, ws: Any,
                           now_dt: Any = None) -> None:
    """_on_latency, after the sample is persisted: the connection state reads it (with the lost-run
    counter just stepped), and while the state is Windows' "no internet" / "limited" one row of that
    lane is written per probe cycle (design §1.3) - its own metric, never a loss series or a drop.
    Not for WINDOWS_NO_INTERNET_JOIN: Windows has said "no internet" since this network was joined
    (Pi-hole / blocked-probe networks always do), so it says nothing about a drop - recording it would
    put a "Windows reported no internet" row in the connection history for every such session.
    A module function: test stand-ins for the widget call _on_latency unbound."""
    cs = getattr(widget, "connection_state", None)
    if cs is None:
        return
    try:
        cs.on_sample(sample, now, runs)
    except Exception as e:
        logging.getLogger("NetSpeedTray.NetworkSpeedWidget").debug("connection state not updated: %s", e)
        return
    if ws is None:
        return
    from netspeedtray.core.connection_state import ConnKind
    conn = constants.network.connection
    stat = {ConnKind.WINDOWS_NO_INTERNET: conn.STAT_WINDOWS_NO_INTERNET,
            ConnKind.WINDOWS_LIMITED: conn.STAT_WINDOWS_LIMITED}.get(cs.state.kind)
    if stat is not None:
        try:
            ws.add_hardware_stat(stat, 1.0, now=now_dt)
        except Exception:
            pass


def _connection_alert_delivery(widget: Any) -> Any:
    """C1a: native Windows toasts when this installation's toast identity is registered (the
    installer's HKLM AppUserModelId key) and this is not the portable build; else the in-app card. A
    portable / unregistered copy never POSTS a toast or creates a notifier (Windows would drop the
    toast unseen), and no winrt object may outlive QApplication (the frozen-exe exit crash). The one
    WinRT call the card makes is a read-only Do not disturb query that keeps nothing
    (core/toast_notifier.windows_notification_mode)."""
    from netspeedtray.utils.helpers import is_portable_install
    from netspeedtray.core.toast_notifier import ToastDelivery, identity_registered
    if not is_portable_install() and identity_registered():
        delivery = ToastDelivery()
        app = QApplication.instance()
        if app is not None:
            delivery.connect_quit(app)   # every winrt object released before Qt goes (spike)
        return delivery
    from netspeedtray.views.widget.conn_alert_card import CardDelivery
    return CardDelivery(widget, lambda oid: widget.open_connection_history(oid),
                        blocked=widget._connection_card_blocked)


def _remembered_source(config: Dict[str, Any], device: str) -> Optional[bool]:
    """The last session's "has a temperature / power source" verdict for ``device`` (#609), or None."""
    value = config.get(f"{device}_sensor_source_last") if isinstance(config, dict) else None
    return value if isinstance(value, bool) else None

# --- Type Checking ---
if TYPE_CHECKING:
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.settings import SettingsDialog


# The Win32 MSG layout for reading native messages in nativeEvent() lives in
# utils.taskbar_utils (one shared definition - nativeEvent is a hot path, firing for
# every native message, so the structure must not be rebuilt per call); re-exported
# here because the native-event resume test imports it from this module.
from netspeedtray.utils.taskbar_utils import _NativeMSG  # noqa: E402  (re-export)
_WM_POWERBROADCAST = 0x0218
_WM_QUERYENDSESSION = 0x0011
_WM_ENDSESSION = 0x0016
_WM_CAPTURECHANGED = 0x0215
_WM_POINTERCAPTURECHANGED = 0x024C
# Inside WM_QUERYENDSESSION / WM_ENDSESSION, how long the odometer + last history batch may wait for
# the database thread. Windows ends a logging-off app ~5 s after asking; the config save (an atomic
# file write, milliseconds) runs first, so this bounded wait is all that can use the budget.
_SESSION_END_DB_WAIT_S = 2.0
_PBT_APMSUSPEND = 0x0004
_PBT_APMRESUMESUSPEND = 0x0007
_PBT_APMRESUMEAUTOMATIC = 0x0012

# "TaskbarCreated" is broadcast by explorer whenever the taskbar window is
# (re)created - the canonical re-attach signal for tray-docked windows, and the
# instant alternative to waiting out the 3s validity poll after an explorer
# restart. RegisterWindowMessageW returns one system-wide atom for the string, so
# resolving it once at import is correct for the process lifetime. 0 means
# registration failed, in which case nativeEvent skips the branch and the
# validity poll remains the only (slower) recovery path.
try:
    _WM_TASKBARCREATED = int(ctypes.windll.user32.RegisterWindowMessageW("TaskbarCreated"))
except Exception:
    _WM_TASKBARCREATED = 0

# UIPI: a process running elevated silently drops messages broadcast by the
# non-elevated shell, so without MSGFLT_ALLOW on our window the TaskbarCreated
# re-dock never fires there. Per-window API, resolved once at import.
_MSGFLT_ALLOW = 1
try:
    _ChangeWindowMessageFilterEx = ctypes.windll.user32.ChangeWindowMessageFilterEx
    _ChangeWindowMessageFilterEx.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p]
    _ChangeWindowMessageFilterEx.restype = wintypes.BOOL
except AttributeError:  # pre-Win7, unlikely
    _ChangeWindowMessageFilterEx = None

# The installer's graceful-close request (setup.iss [Code], or `--shutdown`; core/shutdown_channel.py). A registered
# message: one system-wide atom per string, so resolving it once at import is correct. 0 = failed,
# and nativeEvent then never matches (WM_NULL is 0, so the guard matters).
try:
    _WM_NST_SHUTDOWN = shutdown_channel.shutdown_message_id()
except Exception:
    _WM_NST_SHUTDOWN = 0
# A second launch's "show yourself" (#234, rc.2 W14) - same channel, same 0 guard.
try:
    _WM_NST_ACTIVATE = shutdown_channel.activate_message_id()
except Exception:
    _WM_NST_ACTIVATE = 0


# double_click_action -> the i18n key of its Settings label (the same words the user picked it by).
_DOUBLE_CLICK_HINT_LABELS = {
    constants.config.defaults.CLICK_ACTION_OPEN_MONITOR: "CLICK_ACTION_OPEN_MONITOR_LABEL",
    constants.config.defaults.CLICK_ACTION_SETTINGS: "CLICK_ACTION_SETTINGS_LABEL",
    constants.config.defaults.CLICK_ACTION_PAUSE: "CLICK_ACTION_PAUSE_LABEL",
}


def hover_hint_text(i18n, config: Dict[str, Any]) -> str:
    """The first-run gesture hint: what the right-click menu holds, plus the double-click action
    the user actually has configured (no line when it does nothing)."""
    lines = [i18n.WIDGET_HOVER_TOOLTIP]
    key = _DOUBLE_CLICK_HINT_LABELS.get(
        config.get("double_click_action", constants.config.defaults.DEFAULT_DOUBLE_CLICK_ACTION))
    if key:
        lines.append(i18n.WIDGET_HOVER_DOUBLE_CLICK_HINT.format(action=getattr(i18n, key)))
    return "\n".join(lines)


def hover_gpu_list_wanted(config: Dict[str, Any], cards: Any) -> bool:
    """The hover card lists every GPU (#236): the switch is on, GPU monitoring is on and the last poll
    found two or more GPUs. Its own gate - on a bottom bar the card opens for the list alone."""
    try:
        return (bool(config.get("hover_list_all_gpus", constants.config.defaults.DEFAULT_HOVER_LIST_ALL_GPUS))
                and bool(config.get("monitor_gpu_enabled", False)) and len(cards or ()) >= 2)
    except (AttributeError, TypeError):
        return False


def hover_gpu_list_shown(config: Dict[str, Any], cards: Any, fit: Any = None) -> bool:
    """The list goes into a hover card the user already gets (#236 review): it never opens the card on
    its own. So: the card is on (usage / tips / battery - NetworkSpeedWidget._hover_card_enabled), or
    its hardware section already opens without them ("Show hardware only when hovering", or a side
    bar that hides the hardware)."""
    if not hover_gpu_list_wanted(config, cards):
        return False
    return (hardware_in_hover_card_active(config) or bool(fit is not None and fit.hides_hardware)
            or NetworkSpeedWidget._hover_card_enabled(config))


def taskbar_paints_gpu(config: Dict[str, Any], fit: Any = None) -> bool:
    """Whether the taskbar widget paints a GPU reading at all - what the "on taskbar" marker claims.
    Not in network-only (the user's own, or the one "Show hardware only when hovering" forces), not
    when a side bar hides the hardware, not when the mode has no GPU slot (cpu_only, a side_by_side
    order without it). Auto-Cycle paints the GPU in one of its phases, so it counts."""
    if fit is not None and fit.hides_hardware:
        return False
    mode = effective_display_mode(config)
    if mode == "network_only":
        return False
    from netspeedtray.utils.widget_paint import side_hardware_stats
    from netspeedtray.utils.widget_renderer import RenderConfig
    return "GPU" in side_hardware_stats(RenderConfig.from_dict(config), mode)


def hover_gpu_rows(config: Dict[str, Any], cards: Any, bar_shows_gpu: bool = True) -> List[Dict[str, Any]]:
    """The hover card's per-GPU rows (usage_flyout ``hardware["gpus"]``), only the readings the user
    turned on - the same switches as the single GPU/VRAM rows they replace. The "on taskbar" marker
    only when a GPU is picked AND the taskbar paints the GPU (``bar_shows_gpu``): Automatic mixes
    cards (busiest utilization, the preferred card's sensors), so naming one card as "the taskbar's"
    would not be true - and with the hardware moved into the card there is no taskbar GPU to name."""
    temps = bool(config.get("show_hardware_temps", False))
    power = bool(config.get("show_hardware_power", False))
    vram = bool(config.get("monitor_vram_enabled", False))
    rows = []
    for c in cards or ():
        row: Dict[str, Any] = {"key": c.luid, "name": c.name, "usage": c.util,
                               "on_taskbar": bool(c.picked) and bar_shows_gpu}
        if temps:
            row["temp"] = c.temp
        if power:
            row["power"] = c.power
        idle = getattr(c, "idle", None)
        if (temps or power) and idle is not None:
            # A hybrid's NVIDIA dGPU (2.2.1): the key says the card can be idle (its tag is laid out),
            # the value whether it is now - so the tag shows and hides without a rebuild.
            row["idle"] = bool(idle)
        if vram:
            row["vram"] = (c.vram_used_gib, c.vram_total_gib)
            if c.vram_shared:
                row["vram_shared"] = True
        if getattr(c, "windows_note", False) is True:
            # F3 (2.2.3): a discrete NVIDIA/AMD card read by Windows' counter with HAGS on - the card
            # adds a muted note under this GPU. The key only when it shows (no row for anyone else).
            row["windows_note"] = True
        rows.append(row)
    return rows


def widget_qt_scale(widget: Any) -> Optional[float]:
    """Qt's device pixel ratio for ``widget``'s window right now, rounded (None when it can't be read).
    What the font metrics the layout measures with follow - not always in step with the OS scale."""
    try:
        fn = getattr(widget, "devicePixelRatioF", None)
        return round(float(fn()), 3) if callable(fn) else None
    except Exception:
        return None


def _startup_notices_yield(widget: Any, card) -> None:
    """Another card of ours just showed: the first-run tip / "what's new" steps aside until it
    closes - theirs win (2.2.2 D1/D2 review M3). A module function: stand-in widgets need nothing."""
    notices = getattr(widget, "_startup_notices", None)
    if notices is not None:
        try:
            notices.yield_to(card)
        except Exception as e:
            logging.getLogger("NetSpeedTray.NetworkSpeedWidget").debug("one-time notice could not yield: %s", e)


def _startup_tip_gesture(widget: Any) -> None:
    """The user did what the first-run tip teaches (hover card, double-click, right-click menu)."""
    notices = getattr(widget, "_startup_notices", None)
    if notices is not None:
        try:
            notices.on_gesture()
        except Exception as e:
            logging.getLogger("NetSpeedTray.NetworkSpeedWidget").debug("one-time notice gesture hook failed: %s", e)


def _fullscreen_latch(widget: Any) -> FullscreenLatch:
    """The widget's fullscreen latch (#503), created on first use (a stand-in ``self`` in the tests
    gets its own the same way)."""
    latch = getattr(widget, "_fs_latch", None)
    if not isinstance(latch, FullscreenLatch):
        latch = FullscreenLatch()
        widget._fs_latch = latch
    return latch


def _autohide_ride(widget: Any) -> AutohideRide:
    """The widget's auto-hide ride-along state (#135), created on first use like the latch."""
    ride = getattr(widget, "_autohide_ride_state", None)
    if not isinstance(ride, AutohideRide):
        ride = AutohideRide()
        widget._autohide_ride_state = ride
    return ride


def _cancel_autohide_ride(widget: Any) -> None:
    """Forget any slide in progress and any ride-in claim; a riding widget goes back to its docked
    spot (visibility untouched). Module-level so the fullscreen / yield paths need nothing else."""
    action = _autohide_ride(widget).cancel()
    if action.move_to is not None:
        widget.move(QPoint(*action.move_to))


def _is_desktop_window(hwnd: int) -> bool:
    try:
        return win32gui.GetClassName(hwnd) in constants.shell.shell.DESKTOP_WINDOW_CLASSES
    except Exception:
        return False


def _window_log_desc(hwnd: int) -> str:
    """Class and pid of ``hwnd`` for the debug log - never its title (privacy)."""
    try:
        cls = win32gui.GetClassName(hwnd) if hwnd and win32gui.IsWindow(hwnd) else "-"
        pid = win32process.GetWindowThreadProcessId(hwnd)[1] if cls != "-" else 0
        return f"class={cls} pid={pid}"
    except Exception:
        return "class=? pid=?"


def _sync_pin_watch(widget: Any) -> None:
    """Start / stop the pinned card's outside-click watch (#648). Never lets the watch get in the way
    of pinning or closing the card: any failure is logged and the card goes on as before."""
    try:
        NetworkSpeedWidget._sync_outside_click_watch(widget)
    except Exception as e:
        logging.getLogger(f"{constants.app.APP_NAME}.Widget").debug("outside-click watch: %s", e)


def _judge_fullscreen(widget: Any, taskbar_info: Any, hwnd_hint: int) -> bool:
    """One fullscreen reading for the visibility gate, through the widget's latch. Judged against the
    LIVE foreground window: a debounced foreground event carries the hwnd that was foreground 250 ms
    ago, possibly closed by now (#503). ``hwnd_hint`` is used only when the live read fails."""
    try:
        fg = int(win32gui.GetForegroundWindow() or 0)
    except Exception:
        fg = int(hwnd_hint or 0)
    latch = _fullscreen_latch(widget)
    # zcover (#716): the fullscreen window above THIS taskbar in Z-order, whatever has the focus - a
    # click on another monitor leaves the video over this one, and Windows keeps the taskbar under it.
    covered = latch.judge(fg, on_screen=is_window_on_screen,
                          obstructs=lambda h: is_taskbar_obstructed(taskbar_info, h),
                          is_desktop=_is_desktop_window, cover_of=fullscreen_cover_window,
                          zcover=lambda: taskbar_fullscreen_cover(taskbar_info, latch.cover_hwnd))
    if latch.recheck_wanted and getattr(widget, "_fs_recheck_pending", False) is not True:
        widget._fs_recheck_pending = True
        QTimer.singleShot(latch.confirm_ms, Qt.TimerType.PreciseTimer, widget._fullscreen_recheck)
    return covered


def _fullscreen_taskbar(widget: Any, taskbar_info: Any) -> Any:
    """The taskbar the fullscreen gate judges (#716): the widget's own (preferred-monitor) taskbar - or,
    under Free Move, the taskbar of the monitor the widget sits on, since a free-moved widget can be
    dragged onto another monitor and a fullscreen app on the preferred one does not cover it. A monitor
    without a taskbar keeps the preferred one (nothing of its own to judge)."""
    config = getattr(widget, "config", None)
    if config is None or not config.get("free_move", False):
        return taskbar_info
    try:
        screen = widget.screen()
        name = screen.name() if screen is not None else None
        own = get_taskbar_for_screen(name) if isinstance(name, str) else None
        if own is not None and getattr(own, "hwnd", 0):
            return own
    except Exception as e:
        logging.getLogger("NetSpeedTray.NetworkSpeedWidget").debug("free-move taskbar lookup failed: %s", e)
    return taskbar_info


def _deliver_update_reply(widget, kind: str, *args) -> bool:
    """Hand a manual update check's result to whoever asked inline (check_for_updates' ``reply_to``,
    the "running" panel - D3) - read-and-clear. False when nobody did, or they could not show it (the
    caller then shows its usual message box / dialog)."""
    sink = getattr(widget, "_update_reply_sink", None)
    widget._update_reply_sink = None
    if sink is None:
        return False
    try:
        return bool(sink(kind, *args))
    except Exception as e:
        logging.getLogger("NetSpeedTray.Widget").debug("Inline update reply not shown: %s", e)
        return False


class NetworkSpeedWidget(QWidget):
    """Main widget for displaying network speeds near the Windows system tray."""


    def __init__(self, taskbar_height: int = constants.taskbar.taskbar.DEFAULT_HEIGHT, config: Optional[Dict[str, Any]] = None, i18n: Optional[constants.i18n.I18nStrings] = None, parent: QObject | None = None) -> None:
        """Initialize the NetworkSpeedTray with core components and UI setup."""
        super().__init__(parent)
        self.logger = logging.getLogger(f"{constants.app.APP_NAME}.{self.__class__.__name__}")
        self.logger.debug("Initializing NetworkSpeedWidget...")
        self.settings_dialog: Optional[SettingsDialog] = None

        # --- Core Application State ---
        self.session_start_time = datetime.now()
        self.config_manager = CoreConfigManager()
        
        # Initialize ConfigController
        # NOTE: We pass 'self' (the widget) to the controller. This requires careful handling
        # in the controller to avoid circular discrepancies, but allows it to orchestrate updates.
        self.config_controller = ConfigController(self, self.config_manager)
        
        self.config: Dict[str, Any] = config or self.config_controller.load_initial_config(taskbar_height)
        set_app_reduce_motion(self.config.get("reduce_motion", False))   # before any toggle animates
        
        if i18n is None:
            raise ValueError("An i18n instance must be provided to NetworkSpeedWidget.")
        self.i18n = i18n
        
        # These MUST be initialized before _init_managers() because it checks self.current_metrics
        self.current_font: QFont = None
        self.current_metrics: QFontMetrics = None

        # Read the Windows (taskbar) mode before anything builds a RenderConfig, so the first frame
        # paints in the right theme's colours. Nothing is written: the config holds both themes.
        color_scheme.refresh_shell_theme()
        self._init_managers() # Initialize managers first

        # --- Declare all instance attributes for clarity ---
        self.widget_state: CoreWidgetState
        self.controller: CoreController
        self.renderer: CoreWidgetRenderer
        self.position_manager: PositionManager
        self.input_handler: InputHandler
        self.layout_manager: WidgetLayoutManager
        self.theme_manager: WidgetThemeManager
        self.tray_manager: TrayIconManager
        self.monitor_thread: StatsMonitorThread
        self._cached_layout_mode: str = 'horizontal'  # taskbar-edge orientation; updated on taskbar changes
        self._dock_sig_seen: Optional[tuple] = None  # last taskbar dock_signature seen (#322)
        self._qt_scale_seen: Optional[float] = None  # Qt's device pixel ratio the size was measured at
        self.monitor_window = None  # unified Monitor (Overview / Network / Hardware), lazy
        # GUI-thread stall logger (#218): rides on the safety-net tick, see _setup_timers.
        self._stall_watch = None
        self.update_checker: Optional[UpdateChecker] = None
        # Automatic re-checks while running (periodic + after resume); see _run_automatic_update_check.
        self._update_recheck_timer: Optional[QTimer] = None
        self._update_resume_check_timer: Optional[QTimer] = None
        self._update_offer_retry_timer: Optional[QTimer] = None
        self._update_dialog_open: bool = False        # never stack a second update prompt
        self._manual_update_check: bool = False       # the result in flight answers the menu item
        self._update_auto_source: Optional[str] = None  # "startup"/"periodic"/"resume" while one is out
        self._pending_update_offer: Optional[tuple] = None  # a flyout offer waiting out fullscreen etc.
        self._startup_notices = None  # the first-run tip / one-time "what's new" (2.2.2 D1/D2)
        self._update_flyout = None
        self.app_icon: QIcon
        # Note: self.current_font and self.current_metrics are initialized earlier before _init_managers()
        
        self.upload_speed: float = 0.0
        self.download_speed: float = 0.0
        # Automatic units hold a larger unit for a few seconds before stepping down (#633): the held
        # tiers of the painted readout - (upload, download, side-taskbar shared) - for _unit_context.
        self._unit_hold = UnitHold()
        self._unit_tiers: Optional[Tuple[int, int, int]] = None
        # NaN, not 0.0: these are seeded before anything has measured them, and 0.0 is a value a
        # user reads as a measurement. Under RDP the GPU poll is skipped outright (monitor_thread.run
        # gates the whole block on `not _in_rdp`), so update_gpu_usage is NEVER called and the seed is
        # all the widget ever has - it rendered a confident "GPU 0%" for the entire session. The
        # renderer turns a non-finite value into N/A, the same way it already does for an unavailable
        # temperature or wattage.
        self.cpu_usage: float = float('nan')
        self.gpu_usage: float = float('nan')
        self.network_identity: Optional[object] = None  # NetworkIdentity|None: Wi-Fi band/SSID, set by update_network_identity (v2.1)
        self._identity_reserve_sig_last: object = None  # last identity reserve signature (band-shown, ssid); re-layout on change
        self._widgets_nudge_shown: bool = False  # #200 Widgets/weather overlap nudge, once per session
        self.gpu_present: bool = False  # LATCHES True once any poll detects GPU counters (never flips
        #                                 back - a GPU doesn't vanish), so the Monitor's GPU tile shows
        #                                 stably for a real/integrated GPU and stays hidden only on a
        #                                 genuinely GPU-less box. Default False => hidden until proven.
        self.cpu_temp: Optional[float] = None
        self.gpu_temp: Optional[float] = None
        self.cpu_power: Optional[float] = None
        self.gpu_power: Optional[float] = None
        # Can anything supply the device's temperature / power? (#609, the monitor thread's verdict.)
        # None = not known yet (before the first poll): the "(N/A)" suffix and its width as before.
        # False = no source at all: no suffix, and the layout gives its width back.
        # Seeded from the last session's verdict (config), before the first resize_widget_for_font():
        # a PC without a source is sized without the column from the first frame.
        self.cpu_sensor_source: Optional[bool] = _remembered_source(self.config, "cpu")
        self.gpu_sensor_source: Optional[bool] = _remembered_source(self.config, "gpu")
        self.system_power: Optional[float] = None   # true whole-system W (RAPL PSYS / battery), if available
        self.battery_power: Optional[float] = None  # signed battery draw: discharge +, charge - (display only)
        self.latency_probe = None                    # apply_latency_probe owns it (startup + every apply)
        self.latency_gw: Optional[float] = None      # gateway RTT ms (LAN latency); None = timeout
        self.latency_anchor: Optional[float] = None  # public-anchor RTT ms (internet latency); opt-in
        # Live loss% (~2 min) per hop, and the HEADLINE loss: the anchor's when the public probe is on,
        # the gateway's otherwise (latency_probe.headline_hop) - the figure the Overview pill shows.
        # Loss values are None until the hop's window holds constants.network.latency.LOSS_MIN_SAMPLES.
        self.latency_loss: Optional[float] = None
        self.latency_loss_gw: Optional[float] = None
        self.latency_loss_anchor: Optional[float] = None
        self.latency_headline_hop: Optional[str] = None   # "anchor" / "gateway"; None before a sample
        # Most recent successful RTT of the headline hop within its live window - the pill's ms, so one
        # lost ping does not blank it (and the router's ms never stands in for the internet's).
        self.latency_headline_ms: Optional[float] = None
        # The last sample said the connection is down (LatencySample.gw_link_lost): the pill reads
        # "No connection" at once rather than the window's stale "Good" (rc.2 VM session).
        self.latency_link_lost: bool = False
        from netspeedtray.core.latency_probe import LatencyLossWindows
        self._latency_loss_windows = LatencyLossWindows()
        # The ONE connection state (2.3 §1): fed by _on_latency, the stats tick (Windows' verdict),
        # resume / route-change notices and the latency config. Later consumers (the widget mark,
        # drop notifications, the connection history's live edge) read ``connection_state.state``
        # or connect ``connection_state.changed``. Its lost-run counter is the one the history's
        # lost-run metric is written from (_on_latency), so both say the same.
        from netspeedtray.core.connection_state import ConnectionState, LostRuns
        self._latency_lost_runs = LostRuns()
        self.connection_state = ConnectionState(
            enabled=bool(self.config.get("latency_enabled", True)),
            public_enabled=bool(self.config.get("latency_public_enabled", False)),
            host=str(self.config.get("latency_public_host", "1.1.1.1") or "1.1.1.1"))
        self._logged_conn_state = None
        self.connection_state.changed.connect(self._log_connection_state)
        # C10: the widget's mark, hover row and accessible name follow the state (conn_state_ui).
        self._conn_a11y_key = None
        self.connection_state.changed.connect(self._on_connection_state_changed)
        # C1a: drop / restore notifications - read the same state (core/connection_alerts.py).
        self.connection_alerts = None
        try:
            from netspeedtray.core.connection_alerts import ConnectionAlerts
            self.connection_alerts = ConnectionAlerts(
                self.connection_state, lambda: self.config, self.i18n,
                _connection_alert_delivery(self), save_open_tag=self._save_open_alert_tag,
                parent=self)
            self.logger.info("Connection notifications: %s.",
                             "Windows toasts" if self.connection_alerts._delivery.native else "in-app card")
        except Exception as e:
            self.logger.error("Connection notifications not set up: %s", e, exc_info=True)
        # Local metrics endpoint (2.2 scope B) - created on first enable, None while never enabled.
        self.metrics_endpoint = None
        self.ram_used: Optional[float] = None
        self.ram_total: Optional[float] = None
        self.vram_used: Optional[float] = None
        self.vram_total: Optional[float] = None
        # True when vram_used/vram_total are an integrated GPU's shared system memory (set by the
        # controller from the stats dict's 'vram_is_shared').
        self.vram_is_shared: bool = False
        # Every GPU of a multi-GPU PC (monitor_thread.GpuCard), for the hover card's list (#236). Set
        # by the controller on every hardware poll; () with one GPU, GPU monitoring off or the list off.
        self.gpu_cards: tuple = ()
        # A PICKED hybrid dGPU as the Optimus gate judged it (2.2.1): True = idle (the hover card's single
        # GPU row says so beside its "—"), False = not, None = not judged. Set by the controller.
        self.gpu_idle: Optional[bool] = None
        # F3 (2.2.3): the single GPU row's reading is a discrete NVIDIA/AMD card's Windows-counter
        # fallback with HAGS on (StatsMonitorThread -> 'gpu_windows_note'): the hover card says so.
        self.gpu_windows_note: bool = False
        
        # Cycling State
        self._cycle_index: int = 0
        self._current_cycle_mode: str = "network_only"
        self._cycle_timer = QTimer(self)
        self._cycle_timer.timeout.connect(self._rotate_cycle)

        self.taskbar_height: int = taskbar_height
        self._dragging: bool = False
        self._drag_offset: QPoint = QPoint()
        self.startup_manager: StartupManager
        self.is_paused: bool = False
        # (net, cpu, gpu) graph histories frozen at pause() - see _graph_histories.
        self._paused_histories: Optional[Tuple[list, list, list]] = None
        self._is_context_menu_visible: bool = False
        self.last_tray_rect: Optional[Tuple[int, int, int, int]] = None
        self._taskbar_lost_count: int = 0
        self._ever_shown: bool = False          # shown at least once this session (showEvent)
        self._gate_hold: Optional[str] = None   # why the gate's last decision kept it hidden
        self._gate_last_error: Optional[str] = None
        self._no_taskbar_ticks: int = 0   # consecutive refreshes holding for a missing taskbar (W5)
        self._will_quit_app: bool = False # Flag to distinguish hide vs exit
        self._shutdown_armed_hwnd: int = 0  # HWND the --shutdown channel was armed on
        # "Show on all taskbars" (#229): the MirrorManager while the setting is on, else None - and
        # with it off nothing of views/widget/mirror.py is imported, built, connected or timed.
        self._mirrors = None
        
        # Hooks for system events
        self.system_event_handler: SystemEventHandler

        
        # Timers for periodic checks
        # self._tray_watcher_timer moved to PositionManager
        self._state_watcher_timer = QTimer(self) # The "Safety Net" timer

        # Hover usage card - a Win11 flyout we position ourselves (above the taskbar) so it is
        # never clipped, unlike Qt's built-in tooltip. Shown after a short rest on the widget.
        self._hover_card = None
        # Click-to-pin: a pinned card ignores the pointer leaving and stays until a 2nd click, another
        # app coming to the front, the context menu, the double-click action, a drag, a fullscreen app
        # or a dock change (InputHandler drives the clicks).
        self._hover_card_pinned: bool = False
        self._hover_card_timer = QTimer(self)
        self._hover_card_timer.setSingleShot(True)
        self._hover_card_timer.timeout.connect(self._show_usage_hover_card)
        self._hover_usage_cache: Optional[Tuple[Tuple[float, float], Tuple[float, float]]] = None
        self._hover_usage_cache_ts: float = 0.0
        # HWND the TaskbarCreated UIPI filter was last applied to (see _allow_taskbar_created).
        self._taskbar_created_allowed: int = 0
        self._hover_battery_avg_cache: Optional[float] = None
        self._hover_battery_avg_cache_ts: float = 0.0
        self._hover_usage_period_start: Optional[datetime] = None   # set by _hover_usage_totals

        self.setVisible(False)
        self.logger.debug("Widget initially hidden to stabilize position and size.")

        # --- Initialization Steps ---
        try:
            self.layout_manager.setup_window_properties()
            self._init_ui_components()
            self._init_core_components()
            
            # Now that all components are initialized, perform the initial resize.
            self.layout_manager.resize_widget_for_font()
            
            self._setup_connections()
            self._setup_timers()
            self.position_manager.update_position()
            self._synchronize_startup_task()
            self.apply_metrics_endpoint()   # opt-in, off by default: a no-op unless the user enabled it
            # Reachable by the installer's shutdown request from here on, not only once first shown.
            self._arm_shutdown_channel()

            QTimer.singleShot(0, self._delayed_initial_show)

            self.logger.debug("NetworkSpeedWidget initialized successfully.")

        except Exception as e:
            self.logger.critical("Initialization failed: %s", e, exc_info=True)
            # Stop whatever already started (monitor thread, DB worker, probes, hooks): the caller
            # never gets this object, so nothing else could, and a QThread still running at exit
            # aborts the process on top of this error. Not a state to save to the config.
            try:
                self.cleanup(save_config=False)
            except Exception:
                self.logger.error("Cleanup after the failed initialization failed.", exc_info=True)
            raise RuntimeError(f"Failed to initialize NetworkSpeedWidget: {e}") from e


    def _setup_timers(self) -> None:
        """Configures all application timers."""
        # PositionManager handles tray monitoring
        if hasattr(self, 'position_manager'):
            self.position_manager.start_monitoring()
        self.logger.debug("PositionManager monitoring started.")

        # This is the "Safety Net" timer. It runs to catch states missed by events.
        self._state_watcher_timer.setInterval(constants.timeouts.STATE_WATCHER_INTERVAL_MS)
        # It is also the GUI-thread heartbeat for the stall logger (#218) - connected FIRST, so it
        # measures the tick's lateness before this tick's refresh adds its own time. No timer or
        # thread of its own (core/gui_stall_watch.py).
        try:
            from netspeedtray.core.gui_stall_watch import GuiStallWatch
            self._stall_watch = GuiStallWatch(constants.timeouts.STATE_WATCHER_INTERVAL_MS,
                                              context=self._gui_stall_context)
            self._state_watcher_timer.timeout.connect(self._stall_watch.on_tick)
            self._stall_watch.start()
        except Exception as e:
            self._stall_watch = None
            self.logger.warning("GUI stall logger unavailable: %s", e)
        self._state_watcher_timer.timeout.connect(self._execute_refresh)
        self._state_watcher_timer.start()
        self.logger.debug(f"Safety net state watcher timer started ({constants.timeouts.STATE_WATCHER_INTERVAL_MS}ms).")

        # Data-cap usage alerts: check usage-vs-cap on a slow cadence (cheap; no-op unless
        # the cap + alerts are enabled). Notifies via the flyout (no system-tray icon).
        try:
            from netspeedtray.core.usage_alerts import UsageAlertController
            self._usage_alert = UsageAlertController(
                usage_getter=self.widget_state.get_usage_this_period,
                config_getter=lambda: self.config,
                period_getter=self.widget_state.get_usage_period_key,
                notify=self._show_usage_alert,
                save_state=lambda s: self.update_config({"usage_alert_state": s}),
                i18n=self.i18n,
            )
            self._usage_alert_timer = QTimer(self)
            self._usage_alert_timer.timeout.connect(self._usage_alert.check)
            self._usage_alert_timer.start(60 * 1000)  # every 60s
        except Exception as e:
            self.logger.error(f"Could not start usage-alert controller: {e}", exc_info=True)

        # Update Checker - delayed startup check
        self.update_checker = UpdateChecker(self.config, self)
        self.update_checker.update_available.connect(self._on_update_available)
        # Persistent, like update_available: the manual "up to date" / "failed" boxes show only when
        # the result answers the menu item (_manual_update_check). Per-click SingleShot connections
        # outlived a manual check that FOUND an update and fired on the next automatic one (#508).
        self.update_checker.up_to_date.connect(self._on_update_check_up_to_date)
        self.update_checker.check_failed.connect(self._on_update_check_failed)
        self._snooze_refused_update()
        if self.update_checker.should_check():
            # Offered like every automatic check: a flyout behind the same gates (fullscreen, nobody
            # at the screen, a modal up), never a dialog the user did not ask for (#508).
            QTimer.singleShot(5000, lambda: self._run_automatic_update_check("startup"))
        # The startup check runs once; a PC that sleeps instead of rebooting keeps this instance for
        # weeks, so re-ask periodically and after a wake (both gated by should_check's 24 h interval).
        try:
            self._update_offer_retry_timer = QTimer(self)
            self._update_offer_retry_timer.setSingleShot(True)
            self._update_offer_retry_timer.setInterval(constants.app.UPDATE_OFFER_RETRY_MS)
            self._update_offer_retry_timer.timeout.connect(self._show_pending_update_offer)
            self._update_recheck_timer = QTimer(self)
            self._update_recheck_timer.setInterval(constants.app.UPDATE_RECHECK_INTERVAL_MS)
            self._update_recheck_timer.timeout.connect(lambda: self._run_automatic_update_check("periodic"))
            self._update_recheck_timer.start()
            self._update_resume_check_timer = QTimer(self)
            self._update_resume_check_timer.setSingleShot(True)   # start() again coalesces both PBT_* messages
            self._update_resume_check_timer.setInterval(constants.app.UPDATE_RESUME_CHECK_DELAY_MS)
            self._update_resume_check_timer.timeout.connect(lambda: self._run_automatic_update_check("resume"))
        except Exception as e:
            self.logger.error(f"Could not start the update re-check timers: {e}", exc_info=True)

        # Cycle Timer (not while "Show hardware in the hover card" collapses the widget to network-only)
        if effective_display_mode(self.config) == "cycle":
            self._cycle_timer.start(constants.renderer.CYCLE_INTERVAL_MS)
            self.logger.debug("Cycle timer started.")


    def _init_core_components(self) -> None:
        """
        Initialize non-UI core logic components.

        Sets up WidgetState, the stats monitor thread, StatsController, and WidgetRenderer.
        """
        self.logger.debug("Initializing core components...")
        if not self.config:
            raise RuntimeError("Cannot initialize core: Config missing")
        try:
            self.widget_state = CoreWidgetState(self.config)
            
            # Background Monitoring Thread
            # The monitor thread's sleep loop is the only sampling pacer. The rate is one of the
            # UpdateMode presets (the config migration put it there); the shared resolver is the same
            # clamp every seconds-per-sample computation uses, so they can never disagree.
            effective_interval = resolve_poll_interval_seconds(
                self.config.get("update_rate", constants.config.defaults.DEFAULT_UPDATE_RATE))
            self.monitor_thread = StatsMonitorThread(interval=effective_interval, config=self.config)
            
            self.controller = CoreController(config=self.config, widget_state=self.widget_state)
            self.controller.set_view(self)
            self.renderer = CoreWidgetRenderer(self.config, self.i18n)
            
            self.logger.debug("Core components initialized; monitor thread ready.")
        except Exception as e:
            self.logger.error("Failed to initialize core components: %s", e, exc_info=True)
            raise RuntimeError("Failed to initialize core application components") from e


    def _init_managers(self) -> None:
        """Initialize all helper managers."""
        self.logger.debug("Initializing Managers...")
        
        # 1. Layout & Theme Managers
        self.layout_manager = WidgetLayoutManager(self)
        self.theme_manager = WidgetThemeManager(self)
        self.startup_manager = StartupManager()
        
        if not self.current_metrics:
            self.layout_manager.init_font()

        try:
            # Position Manager. The widget's OWN taskbar from the start (preferred monitor, #72): a bare
            # get_taskbar_info() seeded the primary's, which the owner fallback and every read of
            # _state.taskbar_info before the first refresh then used (rc.2 W12).
            taskbar_info = get_taskbar_info(preferred_screen_name=self.config.get("preferred_monitor"))
            window_state = WindowState(
                config=self.config,
                widget=self,
                taskbar_info=taskbar_info,
                font_metrics=self.current_metrics
            )
            self.position_manager = PositionManager(window_state, parent=self)
            self.position_manager.on_side_no_room = self._maybe_show_side_no_room_notice
            # #24: the app buttons reached the widget (or left it) - re-run the visibility gate. Late
            # bound (looked up when called), like the persist hook below.
            self.position_manager.on_app_yield_changed = lambda: self._on_app_yield_changed()
            self.position_manager.on_app_yield_first = lambda: self._maybe_show_app_overlap_notice()
            self.position_manager.on_app_yield_persist = lambda updates: self.update_config(updates)
            # Lock position's recorded spot (#647): save_config_keys, so an open Settings dialog's preview
            # edits never reach the file with it, and neither its Save nor its Cancel undoes it.
            self.position_manager.on_lock_persist = lambda updates: self.save_config_keys(updates)
            # Note: InputHandler is initialized in _init_ui_components() after tray_manager is created
            
            self.logger.debug("Managers initialized successfully.")

        except Exception as e:
            self.logger.critical(f"Failed to initialize managers: {e}", exc_info=True)
            raise RuntimeError("Manager initialization failed") from e











    def _on_immediate_hide_requested(self) -> None:
        """Handle the fast fullscreen-obstruction hide, honoring the two states that must
        stay visible: the user's keep_visible_fullscreen choice (#107), and runtime
        free-float (#188) - where a taskbar-less preferred monitor falls back to the
        primary taskbar, so a fullscreen app on the primary would otherwise transiently
        hide the off-taskbar widget. Mirrors the visibility gate in _execute_refresh()."""
        # Never leave an always-on-top card (pinned or not) over a game/video - even when the widget
        # itself stays (keep_visible_fullscreen / free-float).
        self.dismiss_hover_card()
        notices = getattr(self, "_startup_notices", None)
        if notices is not None:
            notices.on_fullscreen()   # the first-run tip / "what's new" steps aside, comes back after
        if self.config.get("keep_visible_fullscreen", False):
            return
        if self.position_manager and self.position_manager.is_free_float_active():
            return
        # Latch it (#503): the refresh that follows must not undo this hide on a stray reading.
        try:
            fg = int(win32gui.GetForegroundWindow() or 0)
            if not is_window_on_screen(fg):   # the hand-off moved on: latch the window that was judged
                fg = int(self.system_event_handler.fullscreen_hwnd())
            else:
                fg = fullscreen_cover_window(fg) or fg   # the video, not its controls (#659)
        except Exception:
            fg = 0
        _fullscreen_latch(self).note_covered(fg)
        if self.isVisible():
            self.logger.debug("Fullscreen gate: hiding widget (reason=immediate, %s)", _window_log_desc(fg))
        self.setVisible(False)
        # Hidden for a fullscreen app, not by its bar: it must not ride back in on the next slide.
        _cancel_autohide_ride(self)

    def _on_zorder_for_fullscreen(self) -> None:
        """The Z-order changed (#716): refresh at once when the Z-order's answer to "is a fullscreen window
        over our taskbar?" CHANGED and differs from the gate's - the video was minimized or closed from
        another monitor, or appeared without taking the focus. One short Z-order walk otherwise; nothing
        while the gate is not consulted (Keep visible in fullscreen, free-float, our menu, a drag).

        Only on a change of the Z answer: a refresh does not always bring the gate round to it (an
        auto-hidden taskbar is never judged; a cover seen only from the foreground - a NonRudeHWND or
        exclusive-mode window with the taskbar still topmost - has no Z cover), and re-refreshing on
        every coalesced reorder would then churn for as long as that lasts."""
        try:
            if self._is_context_menu_visible or self._dragging \
                    or self.config.get("keep_visible_fullscreen", False):
                self._fs_last_zcover = None
                return
            pm = getattr(self, "position_manager", None)
            if pm is not None and pm.is_free_float_active() is True:
                self._fs_last_zcover = None
                return
            taskbar_info = getattr(self, "_fs_taskbar_info", None)
            if taskbar_info is None:
                return
            latch = getattr(self, "_fs_latch", None)
            is_latch = isinstance(latch, FullscreenLatch)
            covered = is_latch and latch.covered
            zcover = bool(taskbar_fullscreen_cover(taskbar_info, latch.cover_hwnd if is_latch else 0))
            changed = zcover != getattr(self, "_fs_last_zcover", None)
            self._fs_last_zcover = zcover
            if changed and zcover != covered:
                self._execute_refresh()
        except Exception as e:
            self.logger.debug("Z-order fullscreen re-check failed: %s", e)

    def _fullscreen_recheck(self) -> None:
        """The confirming second reading for a fullscreen exit (#503), FULLSCREEN_EXIT_CONFIRM_MS
        after the first, so a real exit shows the widget without waiting for the 1 s tick."""
        self._fs_recheck_pending = False
        self._execute_refresh()

    def _execute_refresh(self, hwnd: int = 0) -> None:
        """
        The AUTHORITATIVE refresh trigger. This version includes a grace period
        to handle temporary taskbar detection failures (e.g., during shell restarts).
        """
        if self._is_context_menu_visible or self._dragging:
            return
        # Why this tick's gate keeps the widget hidden - None until it has decided (an exception
        # before the decision leaves None). The startup backstop reads it (_startup_show_backstop).
        self._gate_hold = None

        try:
            # Resolve the widget's OWN taskbar (honoring the preferred_monitor
            # setting, #72), not the primary. Using a bare get_taskbar_info()
            # here re-pinned the widget to the primary taskbar within one
            # event-loop tick, dragging it off a secondary monitor even after
            # the initial placement landed correctly. The visibility/obstruction
            # checks below are also judged against the widget's own taskbar.
            preferred = self.config.get("preferred_monitor")
            taskbar_info = get_taskbar_info(preferred_screen_name=preferred)

            # Implement the "coasting" logic for taskbar detection failures.
            if taskbar_info.hwnd == 0: # hwnd=0 signifies a fallback object from get_taskbar_info
                self._taskbar_lost_count += 1
                if self._taskbar_lost_count % 10 == 0: # Log warning every 10 seconds
                    self.logger.warning(
                        f"Taskbar detection failing. Coasting on fallback/safe mode. "
                        f"Failure count: {self._taskbar_lost_count}"
                    )
                # Removed logic that hides widget after 5 failures. 
                # We now rely on 'safe fallback position' (bottom-right of screen) instead.
            else:
                # If we successfully found a real taskbar, reset the counter.
                self._taskbar_lost_count = 0

            if hwnd == 0:
                hwnd = win32gui.GetForegroundWindow()

            # #188: is the preferred monitor a taskbar-less display we should free-float on?
            free_float_active = self.position_manager.refresh_float_state() is not None
            # #135: hook the bar's slide only while it auto-hides and the widget is docked to it.
            autohide_state = self._sync_autohide_hook(taskbar_info, docked=not free_float_active)
            if not isinstance(autohide_state, bool):
                autohide_state = None

            # No taskbar at all (Explorer restarting, rc.2 W5): hide and keep the last position until
            # the new taskbar exists, rather than float at the screen-fallback spot. Bounded - past
            # TASKBAR_ABSENT_HOLD_MS the old fallback applies. `is True`: a mocked manager is not.
            # Debounced (#440 review L5): the first no-taskbar tick only holds the position; the widget
            # hides from the second consecutive one, so one transient failed lookup can't flicker it.
            if not free_float_active and self.position_manager.holding_for_taskbar(taskbar_info) is True:
                ticks = getattr(self, "_no_taskbar_ticks", 0)
                ticks = (ticks if isinstance(ticks, int) else 0) + 1
                self._no_taskbar_ticks = ticks
                if ticks >= constants.timeouts.TASKBAR_ABSENT_HIDE_AFTER_TICKS and self.isVisible():
                    self.dismiss_hover_card()
                    self.setVisible(False)
                self._gate_hold = "no taskbar (Explorer restarting)"
                return
            self._no_taskbar_ticks = 0

            # Allow user override to keep widget visible even when a fullscreen window is present
            keep_visible = self.config.get("keep_visible_fullscreen", False)
            hold = None   # why should_be_visible is False, for _gate_hold
            # #24 app-button yield: attach / detach for this taskbar first (floating detaches it).
            self.position_manager.sync_app_overlap(taskbar_info)
            if free_float_active:
                # The accessory display has no taskbar to hide behind, and the visibility/obstruction
                # checks are judged against the (irrelevant) primary taskbar - so just keep it shown.
                should_be_visible = True
            else:
                taskbar_shown = is_taskbar_visible(taskbar_info, autohide=autohide_state)
                # Through the latch (#503): one stray foreground reading can neither show the widget
                # over a fullscreen app nor hide it on the desktop. Judged against the taskbar the
                # widget is over (#716: Free Move may have put it on another monitor); remembered for
                # the event-driven re-checks (SystemEventHandler's poll, _on_zorder_for_fullscreen).
                fs_taskbar = _fullscreen_taskbar(self, taskbar_info)
                self._fs_taskbar_info = fs_taskbar
                fs_covered = (taskbar_shown and not keep_visible
                              and _judge_fullscreen(self, fs_taskbar, hwnd))
                should_be_visible = taskbar_shown and not fs_covered
                hold = ("fullscreen app" if fs_covered else None) if taskbar_shown else "taskbar hidden"
                latch = _fullscreen_latch(self)
                if taskbar_shown and not keep_visible and latch.reason == "no-foreground-timeout":
                    # Rare, and the one case a support bundle should show (the file log is INFO): a
                    # window kept "covering" after it left the foreground. Names its class. The poll
                    # forgets it too - even while #24 yields - or burial recovery and the hover card
                    # would stand down for a fullscreen app that is no longer in front.
                    self.logger.info("Fullscreen gate: released a hold on a cover with no foreground (%s)",
                                     _window_log_desc(latch.probe_hwnd))
                    handler = getattr(self, "system_event_handler", None)
                    if handler is not None and hasattr(handler, "forget_fullscreen"):
                        handler.forget_fullscreen()
                # #24: a native horizontal Win11 bar whose app buttons reach the widget - it steps
                # aside on this same hide path (never moves, #200). ANDed: neither this nor the
                # fullscreen hide / keep_visible_fullscreen overrides the other. ``is True``: a stand-in
                # position manager without the yield never hides the widget.
                if self.position_manager.is_yielding_to_apps() is True:
                    should_be_visible = False
                    hold = "app-button yield"
                elif (not self.isVisible()
                      and self.position_manager.app_yield_holds_first_show() is True):
                    # Decide first, then show (VM pass 2.3.1 bug A): a pinned spot on a newly watched
                    # bar stays hidden until the yield's first reading of it (bounded), instead of
                    # flashing up over the Widgets button and Start until that reading hides it.
                    should_be_visible = False
                    hold = "app-button yield's first reading"
                elif (taskbar_shown and not keep_visible and self.isVisible() != should_be_visible
                      and (fs_covered or latch.reason in FullscreenLatch.RELEASE_REASONS)):
                    self.logger.debug("Fullscreen gate: %s widget (reason=%s, %s)",
                                      "hiding" if fs_covered else "showing", latch.reason,
                                      _window_log_desc(latch.probe_hwnd))

            ride = _autohide_ride(self)
            if not free_float_active:
                # A widget hidden only because its bar slid away may ride back in with the bar; one
                # hidden for any other reason (fullscreen, #24 yield) may not (#135).
                if taskbar_shown:
                    ride.hid_widget = False
                elif self.isVisible():
                    ride.hid_widget = True

            if ride.sliding:
                if not ride.stuck():
                    # Mid-slide, riding along with the bar (_on_taskbar_moved): neither re-place the
                    # widget on its docked spot nor flip its visibility under it.
                    self._gate_hold = hold or "auto-hide slide"
                    self._ensure_win32_topmost()
                    return
                # The slide's last event never came: back to the docked spot, then the normal gate.
                self._cancel_autohide_ride()

            placed_for_show = False
            if self.isVisible() != should_be_visible:
                if should_be_visible and not self.config.get("free_move", False):
                    # Place, then show (VM pass 2.3.1 bug A): a hidden window is never re-placed, so
                    # one hidden for a while (the #24 yield, a fullscreen app) still sits where it was
                    # placed then - during #695's start-up grace that can be ON the Widgets button.
                    # Qt applies a hidden window's new geometry as it shows it, so it appears there.
                    self.position_manager.update_position(fresh_taskbar_info=taskbar_info,
                                                          _float_refreshed=True)
                    placed_for_show = True
                    # ...and judge THAT spot before the show (VM pass 2.3.1 #3, bug C): the yield's
                    # return was judged where its context put the widget; placed from a fresher bar
                    # layout it can sit elsewhere - on Start. Pinned spot only; ``is True``: a
                    # stand-in position manager never vetoes.
                    if self.position_manager.app_yield_vetoes_show() is True:
                        should_be_visible = False
                        hold = "app-button yield (placed spot)"
                if self.isVisible() != should_be_visible:
                    self.setVisible(should_be_visible)
            # Decided: from here an exception no longer means "the gate never got to say".
            self._gate_hold = None if should_be_visible else (hold or "hidden by the gate")

            # A hidden docked widget is owned by its taskbar on every tick (VM pass 4, bug 2): a ride-in
            # show, Qt's show or a hide outside the ride (this gate, the fullscreen hide) can leave it
            # unowned, and before this only the ride's own hide put the owner back. Owner field only,
            # a no-op once it is set. A visible one is re-docked by _ensure_win32_topmost below.
            if not self.isVisible() and not free_float_active:
                self.position_manager.restore_owner_while_hidden()

            # Only update position if we are supposed to be visible.
            if self.isVisible():
                # Taskbar thickness/edge changed while running (#322): re-size (which repositions).
                if not free_float_active:
                    self._resize_if_dock_changed(taskbar_info)
                # Free-move keeps the user's exact saved spot (applied once); docked and free-float both
                # reposition on the refresh (free-float re-places on / re-detects its taskbar-less display).
                if not self.config.get("free_move", False):
                    # _float_refreshed=True: we already called refresh_float_state() above for the
                    # visibility check this tick, so don't re-enumerate taskbars inside (#188).
                    # Not twice in one tick: a widget just placed for its show is where this would put it.
                    if not placed_for_show:
                        self.position_manager.update_position(fresh_taskbar_info=taskbar_info,
                                                              _float_refreshed=True)
                    # Side bars: the icon alignment and the bounded "apps near the widget" re-check.
                    self.position_manager.side_bar_tick()
                
                # Always re-assert topmost status when visible to prevent falling behind taskbar (#77)
                self._ensure_win32_topmost()

                # (_ensure_win32_topmost also runs _recover_if_buried: the 1 s safety net behind
                # the event-driven burial recovery.)

                # One-time heads-up if we're sitting over the Win11 Widgets/weather panel (#200).
                self._maybe_nudge_widgets_overlap(taskbar_info)

        except Exception as e:
            self._gate_last_error = f"{type(e).__name__}: {e}"
            self.logger.error(f"Critical error in _execute_refresh (failure count: {self._taskbar_lost_count}): {e}")
            # If we've had many consecutive failures, only then hide as a last resort.
            # Otherwise, keep it visible and hope for recovery on next tick.
            if self._taskbar_lost_count > 30 and self.isVisible():
                 self.logger.warning("Hiding widget as a last resort after sustained detection failure.")
                 self.setVisible(False)


    # --- Auto-hide taskbar tracking (#135) --------------------------------------------------------
    # The 1 s state watcher alone left the widget on the desktop for up to a second after an auto-hide
    # taskbar slid away. While the bar auto-hides and the widget is docked to it, a LOCATIONCHANGE hook
    # on the bar reports the slide as it happens; core/autohide_ride.py turns each report into a ride
    # along with the bar, a hide, or one full refresh once the bar is back out.

    def _sync_autohide_hook(self, taskbar_info, docked: bool = True) -> Optional[bool]:
        """Once per refresh tick: attach the bar-move hook while ``taskbar_info``'s bar auto-hides and
        the widget is docked to it (not free-float), detach it otherwise, and re-attach it to a new
        bar (Explorer restart, monitor switch). Any slide in progress is cancelled on a change.

        Returns the auto-hide state it read (None when it didn't read one), so the visibility gate
        reuses it instead of asking SHAppBarMessage again this tick."""
        hwnd = int(getattr(taskbar_info, "hwnd", 0) or 0)
        autohide: Optional[bool] = None
        if hwnd and docked:
            try:
                autohide = bool(is_autohide_enabled(hwnd))
            except Exception as e:
                self.logger.debug("Auto-hide state read failed: %s", e)
        want = autohide is True
        self._autohide_taskbar_info = taskbar_info if want else None
        current = getattr(self, "_autohide_hook_hwnd", 0)
        if (hwnd if want else 0) == current:
            return autohide
        self._stop_autohide_hook()
        self._cancel_autohide_ride()
        if not want:
            return autohide
        try:
            from netspeedtray.utils.win_event_hook import (
                EVENT_OBJECT_LOCATIONCHANGE, OBJID_WINDOW, WinEventHook,
            )
            hook = WinEventHook(EVENT_OBJECT_LOCATIONCHANGE, hwnd_to_watch=hwnd,
                                source_hwnd_filter=hwnd, skip_own_process=True,
                                object_id_filter=OBJID_WINDOW)
            hook.event_triggered.connect(self._on_taskbar_moved)
            hook.start()
            self._autohide_hook = hook
            self._autohide_hook_hwnd = hwnd
        except Exception as e:
            self.logger.warning("Auto-hide taskbar hook unavailable: %s", e)
        return autohide

    def _stop_autohide_hook(self) -> None:
        hook = getattr(self, "_autohide_hook", None)
        self._autohide_hook = None
        self._autohide_hook_hwnd = 0
        if hook is not None:
            try:
                hook.stop()
            except Exception as e:
                self.logger.debug("Stopping the auto-hide taskbar hook failed: %s", e)

    def _cancel_autohide_ride(self) -> None:
        """Method form of the module-level _cancel_autohide_ride."""
        _cancel_autohide_ride(self)

    def _apply_autohide_action(self, action: RideAction) -> None:
        if action.hide:
            self.setVisible(False)
            # The slide ended with the bar hidden. A widget shown for a ride-in had its owner dropped,
            # and the re-dock is deferred while a slide is on; if the bar slid back out and away before
            # a refresh could re-dock it (VM pass 2.3.1, bug D), the hidden widget would be left
            # unowned. Put the owner back now (owner field only, no Z change).
            pm = getattr(self, "position_manager", None)
            if pm is not None:
                pm.restore_owner_while_hidden()
        if action.move_to is not None:
            self.move(QPoint(*action.move_to))
        if action.show:
            # Mid-reveal: nothing here may wait on Explorer's UI thread, which is animating the bar
            # (VM pass 2.3.1, bug 2). The move above is applied before the show (Qt places a hidden
            # window as it shows it), the owner is dropped first so the show doesn't wait on the
            # taskbar, and the owner / topmost re-seat is NOT run here: _ensure_win32_topmost
            # defers it while the slide is on, and the refresh once the bar is out runs it.
            started = time.perf_counter()
            self._show_for_ride()
            shown = time.perf_counter()
            self._ensure_win32_topmost()
            done = time.perf_counter()
            self._note_slow_ride_show(started, shown, done)
            if (done - started) * 1000.0 >= constants.timeouts.AUTOHIDE_SHOW_SLOW_LOG_MS:
                self._reread_bar_after_slow_show()
        if action.refresh:
            self._schedule_autohide_refresh()

    def _reread_bar_after_slow_show(self) -> None:
        """A ride-in show blocked the GUI thread (VM pass 2.3.1, bug D: 495 ms on a short reveal). The
        bar kept moving during the block, so the widget sits at the y of the first reveal step. The
        events queued meanwhile may not show where the bar is now. Read the bar once more, right away:
        the widget then rides to the bar's real offset. If the bar is out, it goes back to its dock
        and the refresh re-docks it. If the bar is hidden, it hides. Never re-entered."""
        if getattr(self, "_ride_rereading", False) is True:
            return
        self._ride_rereading = True
        try:
            self._on_taskbar_moved()
        finally:
            self._ride_rereading = False

    def _show_for_ride(self) -> None:
        """Show the widget for an auto-hide ride-in without waiting on the taskbar's thread: drop its
        owner first (PositionManager.release_owner_for_show), then the normal Qt show."""
        pm = getattr(self, "position_manager", None)
        if pm is not None:
            pm.release_owner_for_show()
        self.setVisible(True)

    def _note_slow_ride_show(self, started: float, shown: float, done: float) -> None:
        """Log (once per session, INFO) a ride-in show that blocked the GUI thread: while it blocks,
        the bar's further reveal events queue up and are read only once the bar is out, so the
        widget cannot ride in (VM pass 2.3.1, bug 2). Split into the show and the topmost / owner
        re-seat, the two calls that can wait on Explorer's UI thread mid-animation."""
        total_ms = (done - started) * 1000.0
        if total_ms < constants.timeouts.AUTOHIDE_SHOW_SLOW_LOG_MS:
            return
        if getattr(self, "_slow_ride_show_logged", False) is True:
            return
        self._slow_ride_show_logged = True
        self.logger.info("Auto-hide ride-in: showing the widget took %d ms (show %d ms, topmost %d ms); "
                         "the reveal can't be ridden while the GUI thread waits.",
                         round(total_ms), round((shown - started) * 1000.0), round((done - shown) * 1000.0))

    def _schedule_autohide_refresh(self) -> None:
        """The full refresh a ride asks for once the bar is out, run from the event loop and
        coalesced: a burst of bar events (a hidden widget sees one per frame) costs one refresh."""
        if getattr(self, "_autohide_refresh_pending", False) is True:
            return
        self._autohide_refresh_pending = True
        QTimer.singleShot(0, self._run_autohide_refresh)

    def _run_autohide_refresh(self) -> None:
        self._autohide_refresh_pending = False
        self._execute_refresh()

    def _autohide_ride_in_allowed(self, taskbar_info) -> bool:
        """May a widget hidden by its bar's slide ride back in with it? Not while the #24 yield holds
        it (or still holds its first show), the fullscreen latch is covered, or a fullscreen window sits over the bar right now (the
        250 ms fullscreen poll may not have seen a game started while the bar was hidden)."""
        try:
            if self.position_manager.is_yielding_to_apps() is True:
                return False
            # Decide first, then show (VM pass 2.3.1 bug A) holds for a ride-in too: a pinned spot on a
            # newly watched bar waits for the yield's first reading of it, as the refresh gate does.
            if self.position_manager.app_yield_holds_first_show() is True:
                return False
            if _fullscreen_latch(self).covered:
                return False
            if self.config.get("keep_visible_fullscreen", False):
                return True
            if is_taskbar_obstructed(taskbar_info, win32gui.GetForegroundWindow()):
                return False
            # #716: a fullscreen window above this bar in Z-order with the focus on another monitor.
            # The gate does not judge fullscreen while the bar is hidden, so the latch may not know it.
            return not taskbar_fullscreen_cover(taskbar_info, _fullscreen_latch(self).cover_hwnd)
        except Exception:
            return False

    def _on_taskbar_moved(self, _hwnd: int = 0) -> None:
        """The auto-hide bar moved: hand its rect to the ride-along state machine and apply the result."""
        info = getattr(self, "_autohide_taskbar_info", None)
        if info is None or self._is_context_menu_visible or self._dragging:
            return
        mon = getattr(info, "monitor_rect", None)
        if not mon or len(mon) != 4:
            self._cancel_autohide_ride()   # nothing to measure the slide against
            return
        try:
            rect = tuple(win32gui.GetWindowRect(info.hwnd))
            edge = info.get_edge_position()
        except Exception:
            self._cancel_autohide_ride()
            return
        pm = self.position_manager
        if pm is not None and pm.is_free_float_active() is True:
            mode = MODE_OFF
        elif self.config.get("free_move", False):
            mode = MODE_HIDE_ONLY
        else:
            mode = MODE_RIDE
        # The slide is in physical px: convert it with the scale the widget is placed with (#695 -
        # Qt's ratio once it stays out of step with the taskbar's), so it rides the full slide.
        scale = info.dpi_scale
        try:
            placed = pm.placement_scale(info) if pm is not None else None
            if isinstance(placed, (int, float)) and not isinstance(placed, bool) and placed > 0:
                scale = float(placed)
        except Exception:
            pass
        action = _autohide_ride(self).bar_moved(
            rect, tuple(mon), edge, scale,
            visible=self.isVisible(), pos=(self.x(), self.y()), mode=mode,
            ride_in_allowed=lambda: self._autohide_ride_in_allowed(info))
        self._apply_autohide_action(action)

    def _delayed_initial_show(self) -> None:
        """The first show (scheduled by __init__, so it runs once the event loop does): the gate's
        first run. The gate has the only say over whether the widget is visible (fullscreen, the #24
        yield and its first-reading hold, the no-taskbar hold) and places it before showing it - a
        bare show() here put a pinned widget with no room over the Widgets button and Start for
        ~0.5 s at every launch (VM pass 4, bug 1). A widget the gate keeps hidden now is shown by a
        later refresh once it may be; the startup backstop shows it if the gate itself keeps failing."""
        self.logger.debug("Executing delayed initial show...")
        # Armed before the gate runs: a gate that raises must not take the backstop down with it.
        QTimer.singleShot(constants.timeouts.STARTUP_SHOW_BACKSTOP_MS, self._startup_show_backstop)
        try:
            # Replace the call to the old manager with the proven, authoritative function.
            self._execute_refresh()
            
            if self.isVisible():
                self.logger.debug("Widget shown after stabilization")
        except Exception as e:
            self.logger.error(f"Error in delayed initial show: {e}", exc_info=True)
            # Ensure widget is hidden if an error occurs during the initial check.
            self.setVisible(False)
        # One-time 2.0 welcome, once the widget has settled.
        QTimer.singleShot(1200, self._maybe_show_welcome)

    def _startup_known_hold(self) -> Optional[str]:
        """Why the never-shown widget may rightly still be hidden, or None. The gate's own decision on
        its last run (_gate_hold: None when it raised before deciding), plus a live look at the two
        holds that must never be overridden even when the gate cannot run: a fullscreen app (the
        latch or the event handler) and the #24 yield. ``is True``: a stand-in manager never holds."""
        hold = getattr(self, "_gate_hold", None)
        if isinstance(hold, str) and hold:
            return hold
        try:
            if not self.config.get("keep_visible_fullscreen", False):
                handler = getattr(self, "system_event_handler", None)
                if _fullscreen_latch(self).covered or (
                        handler is not None and handler.is_fullscreen_active() is True):
                    return "fullscreen app"
        except Exception:
            pass
        try:
            # #716: a live Z-order look too - a fullscreen app on our monitor with the focus on another
            # one is seen by neither the foreground hook nor (when the gate raised first) the latch.
            if not self.config.get("keep_visible_fullscreen", False):
                taskbar_info = getattr(self, "_fs_taskbar_info", None) or get_taskbar_info(
                    preferred_screen_name=self.config.get("preferred_monitor"))
                if taskbar_fullscreen_cover(taskbar_info, _fullscreen_latch(self).cover_hwnd):
                    return "fullscreen app (Z-order)"
        except Exception:
            pass
        pm = getattr(self, "position_manager", None)
        try:
            if pm is not None and pm.is_yielding_to_apps() is True:
                return "app-button yield"
            if pm is not None and pm.app_yield_holds_first_show() is True:
                return "app-button yield's first reading"
        except Exception:
            pass
        return None

    def _startup_show_backstop(self) -> None:
        """STARTUP_SHOW_BACKSTOP_MS after the first gate run: a widget never shown this session, with no
        known reason to stay hidden, is shown anyway - with a WARNING naming the gate's state.

        The refresh gate is the only path that shows the widget (VM pass 4, bug 1), and its except can
        only hide. A gate that raises before deciding, every tick, would keep the app's only surface
        hidden for the whole session - no widget, no tray icon: the app looks dead. While a known
        reason holds (a fullscreen app, the #24 yield or its first-reading hold, no taskbar, a hidden
        auto-hide bar), the check comes back every STARTUP_SHOW_BACKSTOP_MS until the widget has shown
        once; after that the normal gate owns visibility."""
        if getattr(self, "_ever_shown", False) is True or self.isVisible():
            return
        if getattr(self, "_will_quit_app", False) is True:
            return
        hold = self._startup_known_hold()
        if hold is not None:
            self.logger.debug("Startup backstop: the widget is still hidden (%s); checking again.", hold)
            QTimer.singleShot(constants.timeouts.STARTUP_SHOW_BACKSTOP_MS, self._startup_show_backstop)
            return
        self.logger.warning(
            "The widget has not been shown %d s after start and nothing holds it hidden (gate decision: "
            "%s; last gate error: %s; taskbar lookups failing: %s) - showing it.",
            constants.timeouts.STARTUP_SHOW_BACKSTOP_MS // 1000,
            "none - the gate did not decide" if getattr(self, "_gate_hold", None) is None else self._gate_hold,
            getattr(self, "_gate_last_error", None) or "none", getattr(self, "_taskbar_lost_count", 0))
        if not self.config.get("free_move", False):
            try:
                self.position_manager.update_position()
            except Exception as e:
                self.logger.error("Startup backstop: placing the widget failed (%s); showing it where it is.", e)
        self.setVisible(True)

    def _maybe_show_welcome(self) -> None:
        """First-run onboarding, once the widget has settled. A 1.x upgrader gets the one-time 2.0
        welcome dialog; everyone else goes to the one-time notices (2.2.2): a brand-new install's
        first-run tip (D1), or the first launch of a newer final release's "what's new" (D2) -
        views/widget/startup_notices.py, decided by core/startup_notices.py. Never both in one launch."""
        try:   # 2.2.2 D8: start the "rate / star / support" clock on the first 2.2.2+ run (once)
            from netspeedtray.views.monitor.support_card import ensure_first_seen
            ensure_first_seen(self)
        except Exception as e:
            self.logger.error(f"Error recording first_seen_at: {e}", exc_info=True)
        if self.config.get("first_run_ever", True) or self.config.get("first_run_v2_seen", False):
            try:
                from netspeedtray.views.widget.startup_notices import StartupNotices
                self._startup_notices = StartupNotices(self)
                self._startup_notices.start()
            except Exception as e:
                self.logger.error(f"Error starting the one-time notices: {e}", exc_info=True)
            return
        try:
            from netspeedtray.views.welcome_dialog import WelcomeDialog
            dlg = WelcomeDialog(self.i18n, parent=self)
            dlg.exec()
            if dlg.action == WelcomeDialog.ACTION_WHATS_NEW:
                from netspeedtray.utils.helpers import open_external
                open_external(
                    f"https://github.com/{constants.app.GITHUB_OWNER}/{constants.app.GITHUB_REPO}/releases/latest"
                )
        except Exception as e:
            self.logger.error(f"Error showing welcome dialog: {e}", exc_info=True)
        # Mark seen (even if the dialog errored) so it appears at most once - and record this version,
        # so the next launch does not follow it with this release's "what's new" (D2).
        from netspeedtray.core.startup_notices import later_version
        seen = later_version(self.config.get("last_seen_version"), constants.app.VERSION)
        self.config["first_run_v2_seen"] = True
        self.config["last_seen_version"] = seen
        self.update_config({"first_run_v2_seen": True, "last_seen_version": seen})

    def _on_latency(self, sample) -> None:
        """A LatencySample arrived (main thread, queued from the probe thread). Update the live
        attributes + each hop's rolling loss%, and persist both RTTs and both hops' loss fractions so the
        Monitor's window loss% (the ISP-dispute figure) is honest for the internet, not just the router."""
        from netspeedtray.core.latency_probe import HOP_ANCHOR, headline_hop
        lat = constants.network.latency
        self.latency_gw = sample.gw_ms
        self.latency_anchor = sample.anchor_ms
        windows = self._latency_loss_windows
        windows.add(sample)
        self.latency_loss_gw = windows.gw_loss
        self.latency_loss_anchor = windows.anchor_loss
        self.latency_headline_hop = headline_hop(sample.anchor_enabled)
        self.latency_loss = (self.latency_loss_anchor if self.latency_headline_hop == HOP_ANCHOR
                             else self.latency_loss_gw)
        self.latency_headline_ms = windows.last_ms(self.latency_headline_hop)
        self.latency_link_lost = bool(getattr(sample, "gw_link_lost", False))
        ws = getattr(self, "widget_state", None)
        from netspeedtray.core.connection_state import LostRuns, wall_now
        # ONE timestamp for this cycle: every row below, the lost-run counter and the connection
        # state - a row and the state's drop can never straddle a second boundary.
        ts = int(wall_now())
        now_dt = datetime.fromtimestamp(ts)
        # A hop that was not measured this cycle (None: nothing sent - no route - or the gateway
        # changed mid-cycle) writes NO row: a gap reads "not checked", never healthy.
        gw_loss = sample.gw_loss_to_record
        anchor_loss = sample.anchor_loss_to_record
        # Lost checks in a row, per hop (F7), stepped BEFORE (and apart from) the persistence below,
        # so a failing write can never leave the counter the connection state reads unstepped. The
        # count is LostRuns (core/connection_state): the history's own raw-tier rule - a cycle not
        # measured neither extends nor ends the run, no row for the history's gap does end it - and
        # the SAME object the connection state reads, so the live state and the drop count agree. It
        # lives in memory: after a restart it starts again at 1 (the app-off gap splits runs anyway).
        runs = getattr(self, "_latency_lost_runs", None)
        if not isinstance(runs, LostRuns):
            runs = LostRuns()
            try:
                self._latency_lost_runs = runs
            except Exception:
                runs = None
        run_len = {}
        if runs is not None:
            for stat, loss in ((lat.STAT_GW_TIMEOUT, gw_loss), (lat.STAT_ANCHOR_TIMEOUT, anchor_loss)):
                run_len[stat] = runs.step(stat, loss, ts)
        if ws is not None:
            try:
                if sample.gw_ms is not None:
                    ws.add_hardware_stat(lat.STAT_GW_RTT, float(sample.gw_ms), now=now_dt)
                if sample.anchor_ms is not None:
                    ws.add_hardware_stat(lat.STAT_ANCHOR_RTT, float(sample.anchor_ms), now=now_dt)
                # The loss series: lost / sent of this cycle's burst (0, .25, .5, .75, 1). Old 0/1 rows
                # (one echo per cycle) mean the same thing - the share of that cycle's probes lost - so
                # every reader (rollup AVG, outage_summary's >= 0.5, the exporter) takes both unchanged.
                if gw_loss is not None:
                    ws.add_hardware_stat(lat.STAT_GW_TIMEOUT, float(gw_loss), now=now_dt)
                if anchor_loss is not None:
                    ws.add_hardware_stat(lat.STAT_ANCHOR_TIMEOUT, float(anchor_loss), now=now_dt)
                # The run, beside its loss row, only while > 0: the rollups' MAX keeps the longest
                # run of each minute / hour.
                for stat, loss in ((lat.STAT_GW_TIMEOUT, gw_loss), (lat.STAT_ANCHOR_TIMEOUT, anchor_loss)):
                    n = run_len.get(stat, 0)
                    if loss is not None and n:
                        ws.add_hardware_stat(lat.LOST_RUN_FOR[stat], float(n), now=now_dt)
            except Exception:
                pass
        _feed_connection_state(self, sample, ts, runs, ws, now_dt)

    def _log_connection_state(self, state) -> None:
        """One log line per change of kind or of Windows' level - never per cycle, no addresses."""
        key = (state.kind, state.windows_level)
        if key == getattr(self, "_logged_conn_state", None):
            return
        self._logged_conn_state = key
        self.logger.info("Connection state: %s (Windows level %s; %s)", state.kind,
                         state.windows_level, ", ".join(state.evidence) or "-")

    def _save_open_alert_tag(self, tag: Optional[str]) -> None:
        """C1a: the native notification left open (its tag), so the next run can clear it if this one
        ends first - "" once it is gone. Saved without a repaint; failures only cost the cleanup."""
        try:
            controller = getattr(self, "config_controller", None)
            if controller is not None:
                controller.update_config({"connection_alert_open": tag or ""}, apply_and_repaint=False)
        except Exception as e:
            self.logger.debug("Open notification not saved: %s", e)

    def open_connection_history(self, outage_id: int = 0, range_key: Optional[str] = None) -> None:
        """The one door to the connection history sheet (2.3 C5) for the widget's own entry points: a
        notification's "Show history" (toast click via the second-launch forward, or the in-app card's
        button), the hover card's link and the widget's double-click while it shows a problem. The
        Monitor opens first (the sheet is its modal child), then the sheet - on the NEXT event-loop
        turn: the toast forward arrives inside nativeEvent, where a nested modal loop must not start.
        ``outage_id`` (the outage's start, epoch seconds; 0 = none) is the row the sheet selects. An
        open sheet is reused: it selects that row instead."""
        if self._app_is_quitting():
            return
        self.logger.info("Connection history requested (outage %s).", int(outage_id or 0))
        self.open_monitor_window()
        QTimer.singleShot(0, lambda: self._show_connection_history(int(outage_id or 0), range_key))

    def _problem_outage_id(self) -> int:
        """The outage a showing problem belongs to (its first lost cycle - the id C1a's notifications
        carry), so the history opens on it; 0 for none."""
        state = self._conn_state()
        try:
            from netspeedtray.views.widget.conn_state_ui import PROBLEM_KINDS
            if state is not None and state.kind in PROBLEM_KINDS and state.since_ts:
                return int(state.since_ts)
        except Exception:
            pass
        return 0

    def _open_history_from_card(self) -> None:
        """The hover card's "See connection history" (2.3 C5): the card goes, the history opens on the
        problem it showed."""
        outage = self._problem_outage_id()
        try:
            self.dismiss_hover_card()
        except Exception as e:
            self.logger.debug("Hover card not dismissed: %s", e)
        self.open_connection_history(outage)

    def _show_connection_history(self, outage_id: int, range_key: Optional[str]) -> None:
        if self._app_is_quitting():
            return
        try:
            from netspeedtray.views.monitor.connection_history_sheet import open_connection_history
            window = getattr(self, "monitor_window", None)
            open_connection_history(self, self.config, self.i18n, parent=window, outage_id=outage_id,
                                    range_key=range_key)
        except Exception as e:
            self.logger.error("Connection history not opened: %s", e, exc_info=True)

    def turn_on_connection_checks(self) -> None:
        """The connection history's "Turn on connection checks" (2.3 C5) - only ever called from that
        click. Saves ``latency_enabled`` (save_config_keys: never Settings' unsaved edits) and starts
        the probe. Reversible in Settings > Network."""
        self.save_config_keys({"latency_enabled": True})
        self.apply_latency_probe()
        self._sync_settings_connection("set_latency_enabled", True)

    def _sync_settings_connection(self, method: str, value: bool) -> None:
        """Show a connection switch changed outside Settings in an open Settings dialog - only if its
        Network page was built (the page is lazy; a built-later page loads the updated snapshot)."""
        dialog = getattr(self, "settings_dialog", None)
        if dialog is None:
            return
        try:
            built = getattr(dialog, "_built_pages", None)
            page = built.get("interfaces") if isinstance(built, dict) else None
            section = getattr(page, "connection", None) if page is not None else None
            if section is not None and hasattr(section, method):
                getattr(section, method)(value)
        except Exception as e:
            self.logger.debug("Open Settings not synced (%s): %s", method, e)

    def _on_conn_stats(self, stats: object) -> None:
        """Every stats tick: Windows' verdict (when the watcher sent one) and the state's clocks."""
        cs = getattr(self, "connection_state", None)
        if cs is None:
            return
        try:
            if isinstance(stats, dict) and "conn_windows" in stats:
                cs.on_windows(stats["conn_windows"])
            else:
                cs.tick()
        except Exception as e:
            self.logger.debug("connection state tick failed: %s", e)

    def apply_latency_probe(self) -> None:
        """Start / stop the latency probe to match ``latency_enabled``. Called at startup and from every
        settings apply; idempotent. Switching it off stops the probe at once (the probe also reads the
        switch before every echo, so not even the rest of a burst goes out - to the router or the public
        host) and clears the live figures; switching it back on starts a fresh probe. Never blocks the
        GUI thread: a stopped probe finishes its in-flight echo (<= 1 s) on its own and is joined at
        shutdown if it has not by then."""
        enabled = bool(self.config.get("latency_enabled", True))
        cs = getattr(self, "connection_state", None)
        if cs is not None:
            try:
                cs.set_config(enabled, bool(self.config.get("latency_public_enabled", False)),
                              str(self.config.get("latency_public_host", "1.1.1.1") or "1.1.1.1"))
            except Exception as e:
                self.logger.debug("connection state config not applied: %s", e)
            # show_connection_state may have changed with this apply (the state itself may not have).
            if hasattr(self, "_sync_conn_accessible_name"):
                self._sync_conn_accessible_name()
        alerts = getattr(self, "connection_alerts", None)
        if alerts is not None:
            alerts.reconsider()   # the notifications switch (or the checks) may have changed
        probe = getattr(self, "latency_probe", None)
        if probe is not None:
            probe.set_config(self.config)   # a settings rollback replaces the dict
            if enabled and probe.isRunning() and probe._running:
                return
            self._retire_latency_probe(probe)
            self.latency_probe = None
        if not enabled:
            if probe is not None:
                self._clear_live_latency()
            return
        try:
            from netspeedtray.core.latency_probe import LatencyProbe
            self.latency_probe = LatencyProbe(self.config)
            self.latency_probe.latency_ready.connect(self._on_latency)
            self.latency_probe.start()
        except Exception as e:
            self.latency_probe = None
            self.logger.debug("LatencyProbe not started: %s", e)

    def invalidate_latency_gateway(self) -> None:
        """Resume from sleep / a new primary route: the probe looks its default gateway up again before
        the next burst (it would otherwise ping the cached one for up to a minute and record that
        router's silence as loss)."""
        cs = getattr(self, "connection_state", None)
        if cs is not None:
            cs.note_network_change()
        probe = getattr(self, "latency_probe", None)
        if probe is not None:
            try:
                probe.invalidate_gateway()
            except Exception as e:
                self.logger.debug("latency gateway not invalidated: %s", e)

    def note_latency_resume(self) -> None:
        """Resume from sleep: the probe re-resolves its gateway AND opens its wake-up quiet window
        (RESUME_QUIET_SEC), so the seconds the Wi-Fi takes to reconnect are never stored as an
        internet or router drop (2.2.3 F4)."""
        cs = getattr(self, "connection_state", None)
        if cs is not None:
            cs.note_resume()
        probe = getattr(self, "latency_probe", None)
        if probe is not None:
            try:
                probe.note_resume()
            except Exception as e:
                self.logger.debug("latency resume not noted: %s", e)

    def _retire_latency_probe(self, probe) -> None:
        """Stop ``probe`` without waiting; keep a reference until its thread has ended (a QThread
        destroyed while running aborts the process). Shutdown joins whatever is still here."""
        try:
            probe.stop()
            probe.latency_ready.disconnect(self._on_latency)   # a sample already in flight is dropped
        except Exception:
            pass
        retiring = getattr(self, "_retired_latency_probes", None)
        if retiring is None:
            retiring = self._retired_latency_probes = []
        retiring[:] = [p for p in retiring if p.isRunning()]
        if probe.isRunning():
            retiring.append(probe)

    def _clear_live_latency(self) -> None:
        """Latency switched off: nothing on screen may keep showing the last reading."""
        from netspeedtray.core.latency_probe import LatencyLossWindows
        self.latency_gw = self.latency_anchor = None
        self.latency_loss = self.latency_loss_gw = self.latency_loss_anchor = None
        self.latency_headline_hop = None
        self.latency_headline_ms = None
        self.latency_link_lost = False
        self._latency_loss_windows = LatencyLossWindows()
        from netspeedtray.core.connection_state import LostRuns
        self._latency_lost_runs = LostRuns()

    def apply_metrics_endpoint(self) -> None:
        """Start / stop / move the local metrics endpoint to match the config (2.2 scope B). Called at
        startup and from every settings apply; idempotent, so a live-preview tick that did not touch
        the endpoint keys costs nothing. A port that cannot be bound is reported via
        metrics_endpoint.status (Settings shows it), never raised."""
        enabled = bool(self.config.get("metrics_endpoint_enabled", False))
        if self.metrics_endpoint is None and not enabled:
            return   # never enabled: not even the object exists
        try:
            if self.metrics_endpoint is None:
                from netspeedtray.core.metrics_endpoint import MetricsEndpoint
                self.metrics_endpoint = MetricsEndpoint()
            was_running = self.metrics_endpoint.running
            self.metrics_endpoint.apply(enabled, int(self.config.get(
                "metrics_endpoint_port", constants.network.metrics.DEFAULT_PORT)))
            if self.metrics_endpoint.running and not was_running:
                self._publish_metrics_snapshot()   # the first scrape should not wait for a tick
        except Exception as e:
            self.logger.error("Could not apply the metrics endpoint setting: %s", e, exc_info=True)

    def _publish_metrics_snapshot(self, _stats: object = None) -> None:
        """GUI thread: freeze the live values into the endpoint's snapshot. The server thread only
        ever reads that frozen object - it never touches the widget, controller or WidgetState."""
        ep = self.metrics_endpoint
        if ep is None:
            return
        if not ep.running:
            try:
                # A port that was busy is retried with backoff; cheap when nothing is due.
                if not ep.retry_if_due():
                    return
            except Exception as e:
                self.logger.debug("metrics endpoint retry failed: %s", e)
                return
        try:
            from netspeedtray.core.metrics_snapshot import build_snapshot
            ep.publish(build_snapshot(self))
        except Exception as e:
            self.logger.debug("metrics snapshot not published: %s", e)

    def _on_monitor_error(self, message: str) -> None:
        """
        The monitor thread crossed its error threshold (now recoverable - it keeps retrying
        with backoff). Surface a calm one-time flyout so a degraded readout isn't silent.
        """
        try:
            self._show_usage_alert(
                self.i18n.MONITOR_ERROR_FLYOUT_TITLE,
                self.i18n.MONITOR_ERROR_FLYOUT_BODY,
            )
        except Exception as e:
            self.logger.error("Error showing monitor-error notice: %s", e, exc_info=True)

    def _on_db_schema_incompatible(self, file_version: int, supported_version: int,
                                   backup_path: str) -> None:
        """
        The database on disk was written by a newer build, so the worker runs read-only
        and records nothing (the downgrade guard). Without this flyout a rolled-back
        install looks perfectly healthy while silently recording nothing, forever - the
        exact shape that gets filed as "this version stopped recording". The worker's
        ERROR log names the newest pre-migration backup by full path; the flyout stays
        calm and short.
        """
        try:
            self.logger.info(
                "Surfacing read-only database notice (file v%d > supported v%d; backup: %s).",
                file_version, supported_version, backup_path or "none found",
            )
            self._show_usage_alert(
                self.i18n.DB_READONLY_FLYOUT_TITLE,
                self.i18n.DB_READONLY_FLYOUT_BODY,
            )
        except Exception as e:
            self.logger.error("Error showing database read-only notice: %s", e, exc_info=True)

    def _on_db_migration_deferred(self, reason: str) -> None:
        """
        The v7 -> v8 history upgrade could not finish this launch (low disk, the file held by
        another program, an interrupted earlier attempt), so the worker records nothing until the
        next start, when it retries. Same calm flyout as the downgrade notice - the title is shared,
        the body says what happens next; the worker's ERROR log carries the technical reason.
        """
        try:
            self.logger.info("Surfacing deferred database upgrade notice (reason: %s).", reason)
            body = (self.i18n.DB_UPGRADE_PAUSED_NO_SPACE_FLYOUT_BODY if reason == "no_space"
                    else self.i18n.DB_UPGRADE_PAUSED_FLYOUT_BODY)
            self._show_usage_alert(self.i18n.DB_READONLY_FLYOUT_TITLE, body)
        except Exception as e:
            self.logger.error("Error showing deferred database upgrade notice: %s", e, exc_info=True)

    def _on_db_history_upgraded(self) -> None:
        """
        This launch upgraded the history to v8 (2.2). Say so once, calmly: older days now read as
        estimates and can total LESS than 2.1 showed - 2.1 over-counted quiet minutes - and the
        data-cap count (the odometer) is unaffected. Without it the drop looks like lost history.
        The persisted flag keeps it to one showing even if a v7 file is ever upgraded again.
        """
        try:
            if self.config.get("history_upgrade_notice_shown", False):
                return
            self.logger.info("Surfacing the one-time history-upgraded notice.")
            self._show_usage_alert(self.i18n.DB_UPGRADE_DONE_FLYOUT_TITLE,
                                   self.i18n.DB_UPGRADE_DONE_FLYOUT_BODY,
                                   auto_dismiss_ms=constants.timers.HISTORY_UPGRADE_NOTICE_MS)
            self.config_controller.update_config({"history_upgrade_notice_shown": True},
                                                 apply_and_repaint=False)
        except Exception as e:
            self.logger.error("Error showing the history-upgraded notice: %s", e, exc_info=True)

    def _show_usage_alert(self, title: str, message: str, auto_dismiss_ms: int = 15000) -> None:
        """Show a data-cap usage alert via the flyout (no system-tray icon needed)."""
        try:
            from netspeedtray.views.flyout import Flyout
            from PyQt6 import sip
            previous = getattr(self, "_usage_alert_flyout", None)
            if previous is not None and not sip.isdeleted(previous):
                previous.close()   # Qt-owned and self-deleting: replace it, never stack two
            self._usage_alert_flyout = Flyout(title, message, auto_dismiss_ms=auto_dismiss_ms)
            geo = self.frameGeometry()
            self._usage_alert_flyout.show_at(QPoint(geo.left(), geo.top()))
            _startup_notices_yield(self, self._usage_alert_flyout)
        except Exception as e:
            self.logger.error(f"Error showing usage alert: {e}", exc_info=True)

    def pause(self) -> None:
        """Freeze the live readout. The monitor keeps recording history in the background; only
        the on-widget numbers stop updating (see the `is_paused` gate in the update_* slots),
        until resume(). Opt-in - surfaced in the tray menu only when `pause_in_menu` is set."""
        if self.is_paused:
            self.logger.debug("Widget already paused")
            return
        self.logger.info("Pausing widget updates")
        # is_paused is a transient live-view toggle only - deliberately NOT persisted, so the
        # widget never reboots into a frozen state that looks like a hang.
        self.is_paused = True
        self._paused_histories = None
        try:
            self._paused_histories = self._live_graph_histories()
        except Exception as e:
            self.logger.debug("Could not snapshot the graph for pause: %s", e)
        self.update()


    def resume(self) -> None:
        """Resume the live readout after pause()."""
        if not self.is_paused:
            self.logger.debug("Widget already running")
            return
        self.logger.info("Resuming widget updates")
        self.is_paused = False
        self._paused_histories = None
        hold = getattr(self, "_unit_hold", None)
        if hold is not None:
            hold.restart_countdowns()   # the rate was not watched while paused (#633)
        monitor = getattr(self, "monitor_thread", None)
        if monitor is not None:
            monitor.request_network_identity_update()
        self.update()


    def update_display_speeds(self, upload_mbps: float, download_mbps: float) -> None:
        """
        Slot for the controller's `display_speed_updated` signal.
        Receives aggregated speeds in Mbps and schedules a repaint of the widget.
        """
        if self.is_paused:  # frozen by the user - keep the last numbers on screen
            return
        self.upload_speed = upload_mbps
        self.download_speed = download_mbps
        self._feed_unit_hold(upload_mbps, download_mbps)
        self.update() # Trigger a repaint
        if getattr(self, "_hover_card_pinned", False):
            self._refresh_pinned_usage()


    def _unit_context(self) -> Tuple[str, str]:
        d = constants.config.defaults
        return (str(self.config.get("unit_type", d.DEFAULT_UNIT_TYPE)),
                str(self.config.get("speed_display_mode", d.DEFAULT_SPEED_DISPLAY_MODE)))

    def _feed_unit_hold(self, upload_mbps: float, download_mbps: float) -> None:
        """Feed the new rates to the automatic-units hold (#633). Only "auto" uses it; a change of unit
        type or display mode starts it fresh. A failure here never stops the repaint."""
        from netspeedtray.utils.helpers import (compact_reads_nonzero_at, compact_speed_unit_tier,
                                                speed_reads_nonzero_at, speed_unit_tier)
        try:
            context = self._unit_context()
            hold = self._unit_hold
            hold.set_context(context)
            unit_type, mode = context
            if mode != "auto":
                self._unit_tiers = None
                return
            try:
                dp = int(self.config.get("decimal_places", constants.config.defaults.DEFAULT_DECIMAL_PLACES))
            except (TypeError, ValueError):
                dp = constants.config.defaults.DEFAULT_DECIMAL_PLACES
            units = constants.network.units
            up_b = float(upload_mbps or 0.0) * units.MEGA_DIVISOR / units.BITS_PER_BYTE
            dw_b = float(download_mbps or 0.0) * units.MEGA_DIVISOR / units.BITS_PER_BYTE
            def one(rate: float, slot: str) -> int:
                return hold.update(slot, speed_unit_tier(rate, decimal_places=dp, unit_type=unit_type),
                                   lambda t: speed_reads_nonzero_at(rate, t, decimal_places=dp,
                                                                    unit_type=unit_type))

            self._unit_tiers = (
                one(up_b, "upload"),
                one(dw_b, "download"),
                hold.update("compact", compact_speed_unit_tier(up_b, dw_b, unit_type=unit_type),
                            lambda t: compact_reads_nonzero_at(up_b, dw_b, t, decimal_places=dp,
                                                               unit_type=unit_type)),
            )
        except Exception as e:
            self.logger.debug("unit hold not fed: %s", e)
            self._unit_tiers = None

    def held_unit_tiers(self) -> Optional[Tuple[int, int, int]]:
        """The painted readout's held unit tiers (upload, download, side-taskbar shared), or None when
        automatic units are off or the settings changed since the last reading."""
        if self._unit_tiers is None or self._unit_hold.context != self._unit_context():
            return None
        return self._unit_tiers

    def speeds_share_one_unit(self) -> bool:
        """The widget paints the compact side-taskbar readout - both speeds in ONE shared unit
        (widget_paint._draw_side_compact) - rather than a unit per row."""
        from netspeedtray.utils.widget_paint import TIER_CLASSIC
        fit = self._side_bar_fit()
        if fit is None or fit.classic:
            return False
        # Separate upload/download graphs in network-only mode always use the compact rows there.
        split = split_requested(self.config) and effective_display_mode(self.config) == "network_only"
        return split or fit.tier != TIER_CLASSIC

    def _bar_shows(self, modes: Tuple[str, ...]) -> bool:
        """The widget's painted display mode is one of ``modes`` (see _CPU_BAR_MODES). The reading is
        stored either way - the hover card and the Monitor window use it."""
        return effective_display_mode(self.config) in modes

    def _set_hw_metric(self, attr: str, value, modes: "Tuple[str, ...]",
                       refresh_hover: bool = False) -> None:
        """Store a hardware reading, refresh the hover card when it shows hardware, and repaint
        when the painted bar displays that metric's family. The reading is stored either way -
        the hover card and the Monitor window use it."""
        if self.is_paused:
            return
        setattr(self, attr, value)
        if refresh_hover:
            self._refresh_hover_hardware()
        if self._bar_shows(modes):
            self.update()

    def update_cpu_usage(self, usage: float) -> None:
        """Update CPU usage and trigger repaint."""
        self._set_hw_metric("cpu_usage", usage, _CPU_BAR_MODES, refresh_hover=True)

    def update_gpu_usage(self, usage: float) -> None:
        """Update GPU usage and trigger repaint."""
        self._set_hw_metric("gpu_usage", usage, _GPU_BAR_MODES, refresh_hover=True)

    def update_network_identity(self, identity: Optional[object]) -> None:
        """Update the connected network's identity (Wi-Fi band / SSID) and repaint if shown.

        `identity` is a NetworkIdentity (or None), cached on the stats worker and refreshed on
        network changes or by its safety interval. Store it for the paint path and update the layout.
        """
        if self.is_paused:
            return
        self.network_identity = identity
        if not self.config.get("show_network_identity", False):
            return
        # The reserved identity slot depends on which band shows (alert_only flips on/off 2.4G) and on
        # the SSID text (variable width). Both change only on a network change (rare), so re-lay out on
        # that transition - keeping the widget tight - and otherwise just repaint.
        sig = self._identity_reserve_signature()
        if sig != self._identity_reserve_sig_last:
            self._identity_reserve_sig_last = sig
            try:
                self.layout_manager.resize_widget_for_font()
                return
            except Exception:
                pass
        self.update()

    def update_sensor_source(self, device: str, available: bool) -> None:
        """Whether ``device`` ("cpu" / "gpu") has a temperature / power source (#609). The suffix
        column is reserved unless this is False, so the widget re-lays out only when the verdict
        crosses False - a source found or lost for good, rare - never on a reading; and only when the
        bar shows that device (a mode change re-lays out anyway). The verdict is remembered in config
        (``*_sensor_source_last``) on a change, so the next launch is sized right from its first frame.
        Mirrors follow on their next tick (their layout signature includes the verdicts)."""
        if self.is_paused:
            return
        attr = f"{device}_sensor_source"
        old = getattr(self, attr, None)
        if old is available:
            return
        setattr(self, attr, available)
        key = f"{device}_sensor_source_last"
        if self.config.get(key) is not available:
            try:
                self.save_config_keys({key: available})
            except Exception as e:
                self.logger.debug("Could not remember %s: %s", key, e)
        if not self._bar_shows(_CPU_BAR_MODES if device == "cpu" else _GPU_BAR_MODES):
            return
        if (old is False) != (available is False):
            try:
                self.layout_manager.resize_widget_for_font()
            except Exception:
                pass
        self.update()

    def update_cpu_temp(self, temp: Optional[float]) -> None:
        """Update CPU temperature and trigger repaint."""
        self._set_hw_metric("cpu_temp", temp, _CPU_BAR_MODES)

    def update_gpu_temp(self, temp: Optional[float]) -> None:
        """Update GPU temperature and trigger repaint."""
        self._set_hw_metric("gpu_temp", temp, _GPU_BAR_MODES)

    def update_cpu_power(self, power: Optional[float]) -> None:
        """Update CPU power draw and trigger repaint."""
        self._set_hw_metric("cpu_power", power, _CPU_BAR_MODES)

    def update_gpu_power(self, power: Optional[float]) -> None:
        """Update GPU power draw and trigger repaint."""
        self._set_hw_metric("gpu_power", power, _GPU_BAR_MODES)

    def update_ram_info(self, used: float, total: float) -> None:
        """Update RAM info and trigger repaint."""
        # ram_total first: the hover refresh rides the LAST store, so the card can never see
        # the new used with the old total (on the first sample that renders "10.0 GB" for a
        # tick instead of "10.0 / 16.0 GB").
        self._set_hw_metric("ram_total", total, _CPU_BAR_MODES)
        self._set_hw_metric("ram_used", used, _CPU_BAR_MODES, refresh_hover=True)

    def update_vram_info(self, used: float, total: float) -> None:
        """Update VRAM info and trigger repaint."""
        if self.is_paused:
            return
        self.vram_used = used
        self.vram_total = total if total >= 0 else None
        self._refresh_hover_hardware()   # VRAM can be the card's only GPU-side row (2.2.1)
        if self._bar_shows(_GPU_BAR_MODES):
            self.update()

    def _rotate_cycle(self) -> None:
        """Rotates the displayed metric forward when in 'cycle' mode (auto-timer)."""
        self._step_cycle(1)

    def _step_cycle(self, step: int) -> None:
        """
        Steps the cycle index by `step` (wrapping) and repaints with the new metric.
        `step` is +1 for the auto-timer / scroll-down, -1 for scroll-up. A no-op when
        only one metric is available (nothing to cycle through).
        """
        modes = ["network_only"]
        if split_requested(self.config):
            # Separate upload/download graphs: each direction is a phase of its own, so the widget
            # keeps its size instead of widening every phase to two panels.
            modes = split_network_phases(bool(self.config.get("swap_upload_download", False)))
        # A phase per hardware SLOT (2.2.1): cpu_only is CPU or RAM alone, gpu_only GPU or VRAM alone.
        cpu_slot, gpu_slot = hardware_slots(self.config)
        if cpu_slot: modes.append("cpu_only")
        if gpu_slot: modes.append("gpu_only")

        if not modes: return

        self._cycle_index = (self._cycle_index + step) % len(modes)
        self._current_cycle_mode = modes[self._cycle_index]
        self.update() # Trigger repaint with new mode





    # _load_initial_config removed as it is now handled by ConfigController class


    def _on_taskbar_alignment_changed(self) -> None:
        """WM_SETTINGCHANGE saw TaskbarAl flip (rc.1 B3). On build 26200 this broadcast never arrives,
        so the side-bar watcher also reads the value on its own hook and on the 1 s tick; this is
        one more hint. The watcher re-decides once the re-laid bar has settled."""
        pm = getattr(self, "position_manager", None)
        if pm is None:
            return
        try:
            pm.note_taskbar_alignment_hint()
        except Exception as e:
            self.logger.debug("alignment change handling failed: %s", e)

    def _on_foreground_for_side_bar(self, _hwnd: int = 0) -> None:
        """A new foreground window often means a new app button on the taskbar (side-bar watcher)."""
        pm = getattr(self, "position_manager", None)
        if pm is None or self.config.get("free_move", False):
            return
        try:
            pm.note_foreground_change()
        except Exception as e:
            self.logger.debug("side-bar foreground hint failed: %s", e)

    def _on_theme_changed(self) -> None:
        """Delegates theme change handling."""
        # An open card (pinned ones last for minutes) keeps the old theme's colours: close it; the
        # next hover builds it in the new theme.
        self.dismiss_hover_card()
        self.theme_manager.on_theme_changed()   # refreshes the Windows-mode flag first
        dialog = getattr(self, "settings_dialog", None)
        if dialog is not None:
            try:
                dialog.on_taskbar_theme_changed()   # preview strip backdrop + colours
            except Exception as e:
                self.logger.debug("Settings preview theme refresh failed: %s", e)
        monitor = getattr(self, "monitor_window", None)
        if monitor is not None:
            try:   # deduped there: a no-op when Qt's own theme event already re-themed it
                monitor.on_system_theme_changed()
            except Exception as e:
                self.logger.debug("Monitor theme refresh failed: %s", e)





    def _init_ui_components(self) -> None:
        """Initialize UI-related elements: icon, tray, event handler."""
        self.logger.debug("Initializing UI components...")

        self.tray_manager = TrayIconManager(self, self.i18n)
        self.tray_manager.initialize()
        
        # Input Handler must be initialized here, after tray_manager and position_manager exist
        self.input_handler = InputHandler(
            widget=self,
            position_manager=self.position_manager,
            tray_manager=self.tray_manager
        )
        
        self.system_event_handler = SystemEventHandler(self)






    def _setup_connections(self) -> None:
        """
        Connects signals from core components and initializes the WinEventHooks for
        stable, debounced visibility management.
        """
        self.logger.debug("Setting up signal connections and WinEventHooks...")
        if not all([self.widget_state, self.controller]):
            raise RuntimeError("Core components missing during signal connection setup.")
        try:
            # Connect core component signals
            self.monitor_thread.stats_ready.connect(self.controller.handle_stats)
            # AFTER the controller (queued slots run in connection order): the metrics endpoint's
            # snapshot is built from what the controller just computed. No-op while it is off.
            self.monitor_thread.stats_ready.connect(self._publish_metrics_snapshot)
            # The connection state's tick: Windows' verdict (stats["conn_windows"]) and its clocks.
            self.monitor_thread.stats_ready.connect(self._on_conn_stats)
            
            # NOTE: the display/cpu/gpu/temp/power/ram/vram slots are wired exactly
            # once in StatsController.set_view() (called at construction). Wiring any
            # of them again here ran the slot twice per tick, and the legacy
            # update_display_hardware lambda also repainted unconditionally even in
            # network_only mode. Do not re-add them.
            
            # One-time LHM notice
            self.monitor_thread.lhm_not_detected.connect(self._on_lhm_not_detected)

            # Degraded-monitor notice (recoverable circuit breaker fired). Previously wired to
            # nothing, so a stalled monitor died silently; now it surfaces a calm flyout.
            self.monitor_thread.error_occurred.connect(self._on_monitor_error)

            # Downgrade guard (DB written by a newer build): the worker refuses every write;
            # make that visible instead of log-only. The rolled-back build is the only one
            # that can ever show this message. Delivery is queued through WidgetState, so
            # a guard tripped during startup arrives once the event loop spins - after this
            # connect has run.
            self.widget_state.db_schema_incompatible.connect(self._on_db_schema_incompatible)
            self.widget_state.db_migration_deferred.connect(self._on_db_migration_deferred)
            self.widget_state.db_history_upgraded.connect(self._on_db_history_upgraded)

            # Start the monitoring thread
            self.monitor_thread.start()

            # Latency probe on its own thread (gateway by default; public anchor opt-in). A 1 s ICMP
            # timeout must never sit on the stats poll, so it's a separate QThread.
            # Started / stopped live with Settings > Connection > Latency (apply_latency_probe).
            self.apply_latency_probe()

            # 1. System Event Handler (replaces manual WinEventHooks)
            self.system_event_handler.foreground_app_changed.connect(self._execute_refresh)
            self.system_event_handler.foreground_app_changed.connect(self._on_foreground_for_hover_card)
            self.system_event_handler.foreground_app_changed.connect(self._on_foreground_for_side_bar)
            self.system_event_handler.taskbar_changed.connect(self.update_position)
            self._refresh_cached_layout_mode()
            self.system_event_handler.theme_changed.connect(self._on_theme_changed)
            self.system_event_handler.taskbar_alignment_changed.connect(self._on_taskbar_alignment_changed)
            
            # Emergency-hide on unambiguous fullscreen - but honor the user's
            # "keep visible over fullscreen" choice (issue #107). Without this guard
            # the immediate-hide path bypassed keep_visible_fullscreen, which
            # _execute_refresh() already respects, so the widget vanished anyway.
            #
            # Also skip the hide when free-floating (#188): a taskbar-less preferred
            # monitor falls back to the *primary* taskbar for obstruction checks, so a
            # fullscreen app on the primary would otherwise blink the off-taskbar widget
            # out until the next refresh re-shows it. _execute_refresh() already forces
            # it visible in this state; mirror that here so there's no transient flicker.
            self.system_event_handler.immediate_hide_requested.connect(self._on_immediate_hide_requested)

            # Immediately re-assert topmost when the taskbar gains focus, so the widget
            # never lingers behind the activating taskbar (the debounced refresh is too
            # slow and shows as a "hide and return"). Restores a410aae's _handle_taskbar_focus.
            self.system_event_handler.taskbar_focused.connect(self._ensure_win32_topmost)

            # Handle taskbar restarts - both the 3s validity poll and the instant
            # TaskbarCreated broadcast (nativeEvent) land in _recover_taskbar_restarted.
            self.system_event_handler.taskbar_restarted.connect(self._recover_taskbar_restarted)

            # Burial recovery, event-driven (#314, #238): the shell raised a window - possibly
            # the taskbar over the widget. Coalesced in SystemEventHandler; the check itself is
            # a short Z-order walk, and it re-seats only when the widget really is buried.
            self.system_event_handler.zorder_changed.connect(self._recover_if_buried)
            # #716: a fullscreen window above our taskbar can appear or go with the focus on another
            # monitor (minimized or closed from there, shown without activating) - no foreground event
            # here. Explorer reorders the desktop for each such change, so the same coalesced signal
            # re-decides the gate at once instead of at the 1 s tick. No new timer, no new hook.
            self.system_event_handler.zorder_changed.connect(self._on_zorder_for_fullscreen)
            self.system_event_handler.cover_taskbar_provider = lambda: getattr(self, "_fs_taskbar_info", None)

            # React to monitor topology changes (add/remove/primary swap, KVM, dock/undock):
            # re-validate the position + re-assert the widget. A set-and-forget app must follow
            # its taskbar across these without the user nudging it.
            app = QApplication.instance()
            if app is not None:
                app.screenAdded.connect(lambda _s: self._on_environment_changed("screenAdded"))
                app.screenRemoved.connect(lambda _s: self._on_environment_changed("screenRemoved"))
                app.primaryScreenChanged.connect(lambda _s: self._on_environment_changed("primaryScreenChanged"))

            self.system_event_handler.start()

            # Last, so the mirrors' slots run after the widget's own on every shared signal.
            self.apply_mirrors()

            self.logger.debug("Signal connections and WinEventHooks established successfully.")
        except Exception as e:
            self.logger.error("Error setting up signal connections: %s", e, exc_info=True)
            raise RuntimeError("Failed to establish critical signal connections") from e

        



    def paintEvent(self, event: QPaintEvent) -> None:
        """
        Handles all painting for the widget via the shared `render_widget` path so the
        live widget and every preview draw identically (refactor C1).
        """
        if not self.isVisible():
            return

        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            # Base hit-test layer (nearly transparent) - widget-only, so the frameless
            # window still receives mouse events across its full rect.
            painter.fillRect(self.rect(), QColor(0, 0, 0, 1))

            if not self.renderer or not self.current_metrics:
                self._draw_paint_error(painter, "Render Error")
                return

            pm = self.position_manager
            slack_on_right = bool(
                self.config.get("pin_left_edge", False)
                and pm is not None
                and pm.is_left_anchored() is True
            )
            render_widget(
                painter, self.rect(), self.renderer, self.layout_manager.paint_config(self.renderer.config),
                self._build_metrics(),
                layout_mode=self._cached_layout_mode,
                cycle_mode=self._current_cycle_mode,
                network_width=getattr(self.layout_manager, "_network_width", None),
                font=self.current_font,
                paused=self.is_paused,
                slack_on_right=slack_on_right,
            )
        except Exception as e:
            self.logger.error(f"Error in paintEvent: {e}", exc_info=True)
        finally:
            if painter.isActive():
                painter.end()

    def _live_graph_histories(self) -> Tuple[list, list, list]:
        ws = self.widget_state
        return (list(ws.get_aggregated_speed_history()), list(ws.cpu_history), list(ws.gpu_history))

    def _graph_histories(self) -> Tuple[list, list, list]:
        """The (net, cpu, gpu) histories the mini-graph draws. While paused, the ones frozen at
        pause(): the numbers are frozen, and the history keeps recording underneath, so any repaint
        (the Auto-Cycle tick, a hover, a resize) used to scroll a live graph under frozen numbers."""
        frozen = getattr(self, "_paused_histories", None)
        if getattr(self, "is_paused", False) and frozen is not None:
            return frozen
        return self._live_graph_histories()

    def _build_metrics(self) -> WidgetMetrics:
        """Snapshot the current live state into the shared paint path's metrics object."""
        identity_text, identity_color, identity_solid = self._identity_presentation()
        identity_ssid = self._identity_ssid_text()
        net_history, cpu_history, gpu_history = self._graph_histories()
        return WidgetMetrics(
            upload_mbps=self.upload_speed,
            download_mbps=self.download_speed,
            cpu_usage=self.cpu_usage,
            gpu_usage=self.gpu_usage,
            cpu_temp=self.cpu_temp,
            gpu_temp=self.gpu_temp,
            cpu_power=self.cpu_power,
            gpu_power=self.gpu_power,
            cpu_sensor_source=self.cpu_sensor_source,
            gpu_sensor_source=self.gpu_sensor_source,
            ram_used=self.ram_used,
            ram_total=self.ram_total,
            vram_used=self.vram_used,
            vram_total=self.vram_total,
            net_history=net_history,
            cpu_history=cpu_history,
            gpu_history=gpu_history,
            identity_band=identity_text,
            identity_band_color=identity_color,
            identity_band_solid=identity_solid,
            identity_ssid=identity_ssid,
            unit_tiers=self.held_unit_tiers(),
            conn_mark=self._conn_mark(),
        )

    # --- Connection state on the widget (2.3 C10) ------------------------------------------------------

    def _conn_state(self):
        cs = getattr(self, "connection_state", None)
        return cs.state if cs is not None else None

    def _conn_mark(self) -> Optional[str]:
        """The mark this frame paints (views/widget/conn_state_ui.widget_mark). Read every paint, so the
        setting and the state apply at once - and a paused widget still shows the current truth."""
        try:
            from netspeedtray.views.widget.conn_state_ui import widget_mark
            return widget_mark(self._conn_state(), self.config)
        except Exception:
            return None

    def _on_connection_state_changed(self, state) -> None:
        """A new state: repaint (the mark), refresh the accessible name, and an open hover card's row. A
        card opened for a problem alone closes when the problem clears - never a lone "Router: OK"."""
        try:
            self.update()
        except Exception:
            pass
        self._sync_conn_accessible_name()
        card = getattr(self, "_hover_card", None)
        if card is not None and hasattr(card, "set_connection_row"):
            try:
                row = self._hover_conn_row(card_open=True)
                only = getattr(card, "connection_only", None)
                if callable(only) and only() and (row is None or not row.problem):
                    self._hide_usage_hover_card()
                    return
                card.set_connection_row(row)
            except Exception as e:
                self.logger.debug("hover card connection row not refreshed: %s", e)

    def _sync_conn_accessible_name(self) -> None:
        """The state ("Can't reach your router") while a problem holds, else Qt's default (""). Set only
        when the state (or whether the widget may say it) changes - never per tick, and never with the
        speeds in it: Narrator re-reads a name that changes."""
        try:
            from netspeedtray.views.widget.conn_state_ui import PROBLEM_KINDS, accessible_name, shows_state
            state = self._conn_state()
            kind = state.kind if state is not None else None
            key = (kind, kind in PROBLEM_KINDS and shows_state(self.config))
            if key == getattr(self, "_conn_a11y_key", None):
                return
            self._conn_a11y_key = key
            self.setAccessibleName(accessible_name(state, self.config, self.i18n))
        except Exception as e:
            self.logger.debug("accessible name not updated: %s", e)

    def _conn_teach_due(self) -> bool:
        """The one-time "Double-click for your connection history" line is due: enabled (it waits for
        the connection history, TEACH_LINE_ENABLED), not shown before, IT has not turned tips off, and a
        double-click does open the history (input_handler: only the default "Open Monitor" action
        opens it while a mark shows - with any other action the line would teach a gesture that does
        something else)."""
        if not constants.network.connection.TEACH_LINE_ENABLED:
            return False
        d = constants.config.defaults
        if self.config.get("double_click_action", d.DEFAULT_DOUBLE_CLICK_ACTION) != d.CLICK_ACTION_OPEN_MONITOR:
            return False
        if bool(self.config.get("conn_state_taught", False)):
            return False
        try:
            from netspeedtray.core import startup_notices
            return not startup_notices.tips_disabled_by_policy()
        except Exception:
            return False

    def _hover_conn_row(self, card_open: bool = False):
        """The hover card's connection row (conn_state_ui.hover_row), or None. A card that shows the
        teach line marks it taught (once, ever)."""
        from netspeedtray.views.widget.conn_state_ui import hover_row
        offer = self._hover_internet_offer()
        row = hover_row(self._conn_state(), self.config, self.i18n,
                        offer_available=(offer.available if offer is not None else None),
                        teach=self._conn_teach_due())
        if row is not None and row.teach and not card_open:
            try:
                self.config_controller.update_config({"conn_state_taught": True}, apply_and_repaint=False)
            except Exception as e:
                self.logger.debug("conn_state_taught not saved: %s", e)
        return row

    def _hover_internet_offer(self):
        try:
            from netspeedtray.views.monitor.internet_offer import offer_for
            return offer_for(self, self.config)
        except Exception:
            return None

    def _open_hover_internet_tip(self, anchor) -> None:
        """The hover card's "Also check your internet" (Windows reports no internet): the same confirm
        the Overview opens - Turn on / Not now - anchored to the link. Nothing turns on without Turn on."""
        offer = self._hover_internet_offer()
        if offer is None or not offer.available() or anchor is None:
            return
        try:
            from netspeedtray.views.monitor.internet_offer import InternetOfferTip
            card = getattr(self, "_hover_card", None)
            tip = InternetOfferTip(self.i18n, card)
            tip.confirm.set_host(offer.host())
            tip.confirm.set_ends_offer(offer.ends_offer())

            def turn_on() -> None:
                tip.close_for_action()
                offer.turn_on()
                self._on_connection_state_changed(self._conn_state())

            def not_now() -> None:
                tip.close_for_action()
                offer.decline()
                self._on_connection_state_changed(self._conn_state())

            tip.confirm.turn_on_clicked.connect(turn_on)
            tip.confirm.not_now_clicked.connect(not_now)
            self._hover_internet_tip = tip
            tip.show_for(anchor)
        except Exception as e:
            self.logger.error("Could not open the internet check offer: %s", e, exc_info=True)

    def _identity_ssid_text(self) -> Optional[str]:
        """The truncated SSID / connection name to draw, or None (off, band-only mode, or unavailable).

        A missing connected-profile name stays unavailable; it is not replaced with a stale SSID.
        """
        if not self.config.get("show_network_identity", False):
            return None
        if self.config.get("identity_mode", "band") not in ("ssid", "both"):
            return None
        from netspeedtray.utils.network_utils import truncate_ssid
        ni = self.network_identity
        return truncate_ssid(getattr(ni, "name", None) if ni is not None else None)

    def _identity_presentation(self) -> "tuple[Optional[str], Optional[str], bool]":
        """(text, color_hex, solid) for the band pill, honoring show_network_identity + mode + band_display.

        Returns (None, None, False) when the feature is off, the mode hides the band, the band is
        unknown, or band_display == 'alert_only' and the current band is good (clean widget = you're fine).
        """
        if not self.config.get("show_network_identity", False):
            return None, None, False
        if self.config.get("identity_mode", "band") == "ssid":
            return None, None, False
        from netspeedtray.utils.network_utils import resolve_band_presentation
        ni = self.network_identity
        band = getattr(ni, "band", None) if ni is not None else None
        return resolve_band_presentation(band, self.config.get("band_display", "always"))

    def _identity_reserve_px(self, fm) -> int:
        """Total width to reserve for the identity badge (band pill / SSID pill / compound), given `fm`.

        Uses the exact `identity_layout` geometry the renderer draws with, so reserve == draw (no #106
        clip). The badge width tracks the ACTUAL band + truncated SSID; a network change (rare) re-lays
        out. Either element being absent (alert_only on a good band, blocked SSID, band-only) shrinks it.
        """
        from netspeedtray.utils.widget_renderer import IDENTITY_BAND_GAP_PX, identity_layout
        band_text, _c, _s = self._identity_presentation()
        ssid = self._identity_ssid_text()
        total, _parts = identity_layout(fm, ssid, band_text)
        return (IDENTITY_BAND_GAP_PX + total) if total else 0

    def _identity_reserve_signature(self) -> object:
        """What determines the badge width - re-layout only when this changes (a network change)."""
        band_text, _c, _s = self._identity_presentation()
        return (band_text, self._identity_ssid_text())

    # Number of app runs the gesture hint rides along in the hover card before it fades for good.
    _TOOLTIP_HINT_MAX_SHOWS = 8
    # How long the pointer must rest on the widget before the usage card appears.
    _HOVER_CARD_DELAY_MS = 350
    # Cache window for the (today, this-month) DB totals so rapid hovers don't hammer the DB.
    _HOVER_USAGE_TTL_SEC = 30.0
    # Hover-opened cards that carry the "Click the widget to keep this open" footer (once pinned: 0).
    _PIN_HINT_MAX_SHOWS = 5

    def invalidate_usage_cache(self) -> None:
        """Drop the hover card's cached today/this-month totals so the next hover re-reads them
        (after Delete all history - otherwise it shows deleted usage for up to the TTL)."""
        self._hover_usage_cache = None
        self._hover_usage_cache_ts = 0.0

    @staticmethod
    def _hover_card_enabled(config: Dict[str, Any]) -> bool:
        """Whether ANY section of the hover card can render - enterEvent's arm gate.

        Must stay in sync with _show_usage_hover_card, which decides what actually
        shows: the usage rows, the gesture hint, the battery section
        (power_display_enabled - the General tab's battery display) and the hardware
        section."""
        return (bool(config.get("show_usage_on_hover", True))
                or bool(config.get("show_hover_tips", True))
                or bool(config.get("power_display_enabled", False)))

    def enterEvent(self, event) -> None:
        """On hover, arm the usage card (shown after a short rest, positioned above the taskbar).
        Skipped entirely when the user has turned every hover section off in Settings."""
        try:
            hover_enabled = (self._hover_card_enabled(self.config)
                             or self._hover_hardware_wanted())
            if hover_enabled and self._hover_card is None and not self._hover_card_timer.isActive():
                self._hover_card_timer.start(self._HOVER_CARD_DELAY_MS)
        except Exception as e:
            self.logger.debug("hover card arm failed: %s", e)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        """When the pointer leaves the widget, cancel/hide the usage card - unless it is pinned."""
        self._on_pointer_left()
        super().leaveEvent(event)

    def _on_pointer_left(self) -> None:
        try:
            self._hover_card_timer.stop()
            if not self._hover_card_pinned:
                self._hide_usage_hover_card()
        except Exception as e:
            self.logger.debug("hover card hide failed: %s", e)

    # --- Click-to-pin (side-taskbar design §2, Phase B) -------------------------------------------

    def hover_card_state(self) -> Optional[str]:
        """"pinned", "hover" (shown by resting the pointer) or None (no card up)."""
        if self._hover_card is None:
            return None
        return "pinned" if self._hover_card_pinned else "hover"

    def pin_hover_card(self) -> None:
        """Keep the card open: pin the one showing from hover, or (a touch tap / a click before the
        hover delay) open it pinned. Pinning itself never activates anything: the card keeps its
        no-activate style and is only moved / restyled, and the click that pins it does not activate
        the widget either (WindowDoesNotAcceptFocus, #648): the app the user was typing in keeps the
        keyboard, and no foreground change reaches ``_on_foreground_for_hover_card``."""
        self._hover_card_timer.stop()
        card = self._hover_card
        if card is None:
            self._show_usage_hover_card(pinned=True)
            return
        self._hover_card_pinned = True
        set_pinned = getattr(card, "set_pinned", None)
        if callable(set_pinned):
            set_pinned(True)
        self._retire_pin_hint()
        _sync_pin_watch(self)

    # --- A pinned card closes on a click outside it (#648) ------------------------------------------

    def _sync_outside_click_watch(self) -> None:
        """Run the outside-click watch exactly while a card is pinned (views/widget/outside_click)."""
        pinned = bool(getattr(self, "_hover_card_pinned", False)) and getattr(self, "_hover_card", None) is not None
        watch = getattr(self, "_outside_click_watch", None)
        if not pinned:
            if watch is not None:
                watch.stop()
            return
        try:
            if watch is None:
                from netspeedtray.views.widget.outside_click import OutsideClickWatch
                watch = OutsideClickWatch(self, self._outside_click_excluded,
                                          self._on_click_outside_pinned_card)
                self._outside_click_watch = watch
            if not watch.is_active():
                watch.start()
        except Exception as e:
            self.logger.debug("outside-click watch failed: %s", e)

    def _outside_click_excluded(self) -> List[Optional[Tuple[int, int, int, int]]]:
        """The windows a press may start in without closing the pinned card: the widget (its click
        toggles the pin itself) and the card (its own click closes it)."""
        from netspeedtray.views.widget.outside_click import window_rect
        card = getattr(self, "_hover_card", None)
        # The card's "Also check your internet" confirm (C10) is a popup of its own: a click in it is
        # not a click outside the card.
        tip = getattr(self, "_hover_internet_tip", None)
        try:
            tip_rect = window_rect(int(tip.winId())) if tip is not None and tip.isVisible() else None
        except RuntimeError:   # the tip went with its card
            tip_rect = None
        return [window_rect(int(self.winId())),
                window_rect(int(card.winId())) if card is not None else None, tip_rect]

    def _on_click_outside_pinned_card(self) -> None:
        if getattr(self, "_hover_card_pinned", False):
            self.dismiss_hover_card()

    def _retire_pin_hint(self) -> None:
        """The user has pinned a card: they know the gesture - stop showing the footer line."""
        try:
            if int(self.config.get("pin_hint_shown_count", 0)) < self._PIN_HINT_MAX_SHOWS:
                self.config_controller.update_config(
                    {"pin_hint_shown_count": self._PIN_HINT_MAX_SHOWS}, apply_and_repaint=False)
        except Exception as e:
            self.logger.debug("pin hint retire failed: %s", e)

    def _pin_hint_text(self) -> Optional[str]:
        """The "Click the widget to keep this open" footer for a card opened by hover: on the first
        _PIN_HINT_MAX_SHOWS such cards (its own counter - independent of the gesture hint's
        graduation, which may already be over for an upgrader), and never again once pinned."""
        try:
            count = int(self.config.get("pin_hint_shown_count", 0))
            if count >= self._PIN_HINT_MAX_SHOWS:
                return None
            self.config_controller.update_config({"pin_hint_shown_count": count + 1},
                                                 apply_and_repaint=False)
            return self.i18n.HOVER_CARD_PIN_HINT
        except Exception:
            return None

    def dismiss_hover_card(self) -> None:
        """Close the card (pinned or not), cancel a pending hover show and a pending click-to-pin."""
        try:
            self._hover_card_timer.stop()
        except Exception:
            pass
        handler = getattr(self, "input_handler", None)
        cancel = getattr(handler, "cancel_pending_click", None)
        if callable(cancel):
            cancel()
        self._hide_usage_hover_card()

    def _reanchor_hover_card(self) -> None:
        """The widget moved without a dock change (tray grew, reposition): a pinned card follows it.
        A hover card needs nothing - the pointer leaving the moved widget closes it."""
        card = getattr(self, "_hover_card", None)    # moveEvent can fire mid-__init__
        if card is None or not getattr(self, "_hover_card_pinned", False):
            return
        try:
            card.reanchor(self.frameGeometry())
        except Exception as e:
            self.logger.debug("hover card re-anchor failed: %s", e)

    def _refresh_pinned_usage(self) -> None:
        """A pinned card stays up for minutes: keep its usage rows current, at the hardware rows'
        cadence (the totals themselves are TTL-cached, so this is not a DB read per tick)."""
        card = self._hover_card
        if card is None or not self._hover_card_pinned or not self.config.get("show_usage_on_hover", True):
            return
        now = time.monotonic()
        if now - getattr(self, "_hover_usage_refreshed", 0.0) < self._HOVER_HW_REFRESH_SEC:
            return
        self._hover_usage_refreshed = now
        try:
            today, month = self._hover_usage_totals()
            card.update_usage(today, month, self._hover_cap_info())
        except Exception as e:
            self.logger.debug("pinned card usage refresh failed: %s", e)

    def _on_foreground_for_hover_card(self, hwnd: int = 0) -> None:
        """Another app came to the front: a pinned card has done its job. Our own windows (the context
        menu, a dialog of ours) don't count. A click on the widget never changes the foreground (#648)."""
        if not self._hover_card_pinned or not hwnd:
            return
        try:
            import win32process
            _tid, pid = win32process.GetWindowThreadProcessId(int(hwnd))
            if pid == os.getpid():
                return
        except Exception:
            pass
        self.dismiss_hover_card()

    def _show_usage_hover_card(self, pinned: bool = False, rebuild_of: Optional[Any] = None) -> None:
        """Build and show the usage card just above the widget (never under the taskbar). ``pinned``
        opens it already pinned (a click/tap, not a hover). ``rebuild_of``: the open card this one
        replaces - it keeps that card's pin-hint footer as it is, without counting another show."""
        if self._is_context_menu_visible or self._dragging or not self.isVisible():
            return
        # Don't pop an always-on-top card over a fullscreen app, even when the widget itself is
        # kept visible there (keep_visible_fullscreen).
        handler = getattr(self, "system_event_handler", None)
        if handler is not None and handler.is_fullscreen_active():
            return
        try:
            from netspeedtray.views.usage_flyout import UsageFlyout
            show_data = bool(self.config.get("show_usage_on_hover", True))
            show_tips = bool(self.config.get("show_hover_tips", True))
            show_power = bool(self.config.get("power_display_enabled", False))
            notices = getattr(self, "_startup_notices", None)
            tip_up = notices is not None and notices.tip_visible()
            # While the first-run tip is up, the hover card does not repeat its gesture hint.
            hint = self._hover_hint_text() if show_tips and not tip_up else None
            today, month = self._hover_usage_totals() if show_data else (None, None)
            cap = self._hover_cap_info() if show_data else None
            power = self._hover_power_summary() if show_power else None
            hardware = self._hover_hardware_snapshot() if self._hover_hardware_wanted() else None
            # C10: the connection row. A problem row is worth a card of its own; the quiet "Router: OK"
            # line only rides along with the card's other content.
            conn_fn = getattr(self, "_hover_conn_row", None)   # (test stand-ins may not have it)
            conn_row = conn_fn() if callable(conn_fn) else None
            if hint is None and today is None and power is None and not hardware and not (
                    conn_row is not None and conn_row.problem):
                return  # nothing to show (all toggles off, or tips graduated while data is off)
            note = (self.i18n.USAGE_RECORDED_HISTORY_NOTE
                    if today is not None and getattr(self, "_hover_usage_reconstructed", False) else None)
            month_label = (self.i18n.USAGE_THIS_PERIOD_LABEL
                           if today is not None and getattr(self, "_hover_usage_period_start", None)
                           else None)
            # "Click the widget to keep this open" footer: on a card opened by hover only (a pinned
            # card is already open), for the first few such cards.
            if pinned:
                pin_hint = None
            elif rebuild_of is not None:
                pin_hint = (self.i18n.HOVER_CARD_PIN_HINT
                            if getattr(rebuild_of, "pin_hint_visible", False) else None)
            else:
                pin_hint = self._pin_hint_text()
            card = UsageFlyout(self.i18n, today, month, hint=hint, cap=cap, power=power,
                               history_note=note, hardware=hardware, month_label=month_label,
                               pin_hint=pin_hint, connection=conn_row,
                               on_internet_offer=getattr(self, "_open_hover_internet_tip", None),
                               on_history=getattr(self, "_open_history_from_card", None))
            self._hover_card_pinned = bool(pinned)
            self._hover_hw_refreshed = time.monotonic()
            self._hover_usage_refreshed = time.monotonic()
            dismiss_signal = getattr(card, "dismiss_requested", None)
            if dismiss_signal is not None:
                dismiss_signal.connect(self.dismiss_hover_card)   # a click on the pinned card
            screen = self.screen() or QApplication.primaryScreen()
            avail = screen.availableGeometry() if screen else self.frameGeometry()
            # Never stack two cards - but show the new one BEFORE the old one goes: a rebuild
            # while the pointer rests on the widget (refresh_hover_power) then swaps cards with
            # no frame in between, instead of a visible blink.
            old, self._hover_card = self._hover_card, card
            card.show_for(self.frameGeometry(), avail, edge=self._hover_card_edge(), screen=screen)
            _startup_tip_gesture(self)   # the user found the hover card: the tip has done its job
            if pinned:
                card.set_pinned(True)    # opened by a click/tap: takes clicks (not pass-through)
                self._retire_pin_hint()
            _sync_pin_watch(self)
            if old is not None:
                try:
                    old.hide()
                    old.deleteLater()
                except Exception:
                    pass
        except Exception as e:
            self.logger.error("Error showing usage hover card: %s", e, exc_info=True)

    def _hide_usage_hover_card(self) -> None:
        """Tear down the usage card if one is up (pinned or not)."""
        self._hover_card_pinned = False
        card, self._hover_card = self._hover_card, None
        if card is not None:
            try:
                card.hide()
                # Qt deletes it on the GUI thread; dropped here, a Python-owned card could
                # otherwise be destroyed by the cyclic GC on a worker thread (utils/qt_lifetime).
                from netspeedtray.utils.qt_lifetime import hand_to_qt
                hand_to_qt(card)
                card.deleteLater()
            except Exception:
                pass
        _sync_pin_watch(self)

    def _usage_cap_set(self) -> bool:
        try:
            return bool(self.config.get("data_cap_enabled")) and float(self.config.get("data_cap_gb", 0) or 0) > 0
        except (TypeError, ValueError):
            return False

    def _usage_billing_period_start(self, month_start: datetime) -> Optional[datetime]:
        """Start of the data-cap billing period when a cap is set and the period does not begin on
        the 1st (else None - the calendar month IS the period). The "month" usage row follows it so
        it never disagrees with the cap row beneath it; the start comes from the odometer, which
        owns the period."""
        try:
            if not self.config.get("data_cap_enabled") or float(self.config.get("data_cap_gb", 0) or 0) <= 0:
                return None
            start = date.fromisoformat(self.widget_state.get_usage_period_key())
        except Exception:
            return None
        start_dt = datetime(start.year, start.month, start.day)
        return None if start_dt == month_start else start_dt

    def _hover_usage_totals(self) -> Tuple[Tuple[float, float], Tuple[float, float]]:
        """(today, this-month) bandwidth as (up, down) byte pairs, cached with a short TTL. "This
        month" is the billing period when a data cap with a reset day other than the 1st is set
        (``_hover_usage_period_start`` then holds its start, else None)."""
        now = time.monotonic()
        if self._hover_usage_cache is not None and (now - self._hover_usage_cache_ts) < self._HOVER_USAGE_TTL_SEC:
            return self._hover_usage_cache
        today: Tuple[float, float] = (0.0, 0.0)
        month: Tuple[float, float] = (0.0, 0.0)
        reconstructed = False
        period_start: Optional[datetime] = None
        try:
            now_dt = datetime.now()
            midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            month_start = midnight.replace(day=1)
            period_start = self._usage_billing_period_start(month_start)
            if period_start is not None:
                month_start = period_start
            # Only the adapters the cap's odometer meters: summing every adapter counts a VPN / WSL /
            # Hyper-V adapter's traffic twice and could read up to 2x the cap row beneath it.
            vt = self.widget_state.get_metered_volume_for_period(midnight, now_dt)
            today = (vt.up_bytes, vt.down_bytes)
            reconstructed = bool(vt.reconstructed)
            if self._usage_cap_set():
                # With a cap the period row IS the cap's count: the odometer, not a history read that
                # can only approximate it (auto mode meters one routing adapter history cannot replay;
                # the odometer also recovers bytes moved while the app was closed).
                month = tuple(self.widget_state.get_usage_this_period())
                # Today is history (in auto mode every physical adapter, not just the routing one the
                # cap meters), so it can read above the period's own count: never show Today > Period.
                today = (min(today[0], month[0]), min(today[1], month[1]))
            else:
                vm = self.widget_state.get_metered_volume_for_period(month_start, now_dt)
                month = (vm.up_bytes, vm.down_bytes)
                # D5: part of the month was estimated from speeds recorded before 2.2 -> label it.
                reconstructed = reconstructed or bool(vm.reconstructed)
        except Exception as e:
            self.logger.debug("hover usage fetch failed: %s", e)
        self._hover_usage_reconstructed = reconstructed
        self._hover_usage_period_start = period_start
        self._hover_usage_cache = (today, month)
        self._hover_usage_cache_ts = now
        return self._hover_usage_cache

    def _hover_power_summary(self) -> Optional[dict]:
        """Everything the hover card's battery section needs, in one dict.

        The live watts come from the monitor thread's battery poll (``self.system_power``
        while discharging, the signed ``self.battery_power`` while charging), the mode and
        charge percent from one GetSystemPowerStatus syscall, and today's average from the
        system_power stat history via the 30-second TTL cache below. None (section omitted)
        when the machine reports no battery or the state read failed - battery data is a
        nice-to-have, never worth an error card."""
        from netspeedtray.utils import power_utils
        try:
            state = power_utils.read_power_state()
            if state.mode == power_utils.MODE_NONE:
                return None
            mode = state.mode
            # Signed poll value: negative while charging (the card renders it as "+X W").
            # system_power is only a battery draw while the state says discharging: on
            # AC a whole-system reading (e.g. RAPL PSYS) must never be shown as drain
            # (#323 review). Charge detection still wins via the signed battery_power.
            if self.battery_power is not None:
                live_w = self.battery_power
            elif state.mode == power_utils.MODE_DISCHARGE:
                live_w = self.system_power
            else:
                live_w = None
            # The signed watts outrank the API's mode when they disagree: the charging bit can
            # lag the real flow around a plug-in. Watts are the ground truth for the state.
            # (With the AC line unknown, only the signed charge flow is trusted - a
            # whole-system reading is never guessed into a drain.)
            if live_w is not None and live_w < 0:
                mode = power_utils.MODE_CHARGE
            elif live_w:
                mode = power_utils.MODE_DISCHARGE
            else:
                mode = state.mode
            projected = None
            if mode == power_utils.MODE_DISCHARGE:
                # Windows' own estimate first; else design capacity x charge at the live draw.
                # The capacity comes from the cache the monitor thread fills - never WMI here,
                # on the GUI thread.
                projected = power_utils.windows_runtime_hours()
                if projected is None and live_w:
                    projected = power_utils.projected_runtime_hours(
                        live_w, state.charge_pct, power_utils.cached_design_capacity_mwh())
            return {
                "mode": mode,
                "live_w": live_w,
                "today_avg_w": self._hover_battery_today_avg(),
                "projected_hours": projected,
                "charge_pct": state.charge_pct,
            }
        except Exception as e:
            self.logger.debug("hover power summary failed: %s", e)
            return None

    def _hover_battery_today_avg(self) -> Optional[float]:
        """Today's average discharge in watts, from the battery_drain stat history
        (mirror of system_power written only while the machine is actually
        discharging, so an AC-side RAPL PSYS reading can never creep in).

        Cached with a short TTL like the bandwidth totals: rapid hovers shouldn't
        re-run the DB summary, but the figure only changes minute-to-minute."""
        now = time.monotonic()
        if self._hover_battery_avg_cache is not None and \
                (now - self._hover_battery_avg_cache_ts) < self._HOVER_USAGE_TTL_SEC:
            return self._hover_battery_avg_cache
        avg: Optional[float] = None
        try:
            now_dt = datetime.now()
            midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            summary = self.widget_state.summarize_hardware('battery_drain', midnight, now_dt,
                                                            poll_interval=resolve_poll_interval_seconds(
                                                                self.config.get("update_rate", 1.0)))
            # Only claim an average once real history exists - a fresh install (or the
            # first hours after the battery section was enabled) has no samples yet.
            if summary and summary.avg and summary.count:
                avg = float(summary.avg)
        except Exception as e:
            self.logger.debug("hover battery average fetch failed: %s", e)
        self._hover_battery_avg_cache = avg
        self._hover_battery_avg_cache_ts = now
        return avg

    def _hover_hint_text(self) -> Optional[str]:
        """The fading gesture hint - shown for the first few app runs, then retired. Counted at
        most once per run so it teaches without nagging."""
        try:
            count = int(self.config.get("tooltip_hint_shown_count", 0))
            if count >= self._TOOLTIP_HINT_MAX_SHOWS:
                return None
            if not getattr(self, "_tooltip_counted_this_session", False):
                self._tooltip_counted_this_session = True
                self.config_controller.update_config(
                    {"tooltip_hint_shown_count": count + 1}, apply_and_repaint=False)
            return hover_hint_text(self.i18n, self.config)
        except Exception:
            return None

    def _hover_cap_info(self) -> Optional[Tuple[float, float, float]]:
        """(used_gb, cap_gb, pct) when a data cap is set - preserves the live cap glance that
        used to live in the tray menu - else None (the card stays clean when no cap is set)."""
        try:
            cap = float(self.config.get("data_cap_gb", 0) or 0)
            if not self.config.get("data_cap_enabled") or cap <= 0:
                return None
            up, down = self.widget_state.get_usage_this_period()
            cnt = self.config.get("data_cap_count", "total")
            used = down if cnt == "download" else up if cnt == "upload" else (up + down)
            used_gb = used / (1000 ** 3)
            return used_gb, cap, (used_gb / cap) * 100.0
        except Exception:
            return None

    # The hover card's hardware rows refresh at most this often while it is open.
    _HOVER_HW_REFRESH_SEC = 0.9

    def _side_bar_fit(self):
        """The side-taskbar fit the widget was last sized for (widget_paint.SideBarFit), or None on a
        TOP/BOTTOM bar / free-float."""
        if self._cached_layout_mode != 'vertical':
            return None
        return getattr(getattr(self, "layout_manager", None), "_side_fit", None)

    def _hover_hardware_wanted(self) -> bool:
        """The hover card's hardware section has its own gate: the bar hides enabled hardware (or the
        Wi-Fi identity). Independent of show_usage_on_hover / show_hover_tips - turning the usage card
        off must not make CPU/GPU/memory unreachable on a side taskbar.

        "Show hardware in the hover card" (hardware_in_hover_card) opens the same gate on EVERY edge:
        the widget then paints network-only (helpers.effective_display_mode), and the card is where
        the enabled CPU/GPU/memory live."""
        if hardware_in_hover_card_active(self.config):
            return True
        fit = self._side_bar_fit()
        if hover_gpu_list_shown(self.config, getattr(self, "gpu_cards", ()), fit):
            return True
        return bool(fit is not None and (fit.hides_hardware or fit.hides_identity))

    def _hover_hardware_snapshot(self) -> Optional[dict]:
        """Live values for the hover card's hardware section - only the stats the user turned on."""
        cfg = self.config
        hw: Dict[str, Any] = {}
        fit = self._side_bar_fit()
        in_card = hardware_in_hover_card_active(cfg)
        if in_card or (fit is not None and fit.hides_hardware):
            # Only what this display mode shows on the widget: cpu_only never lists the GPU/VRAM.
            # With the hover-card switch on, the user's OWN Display Mode decides (the widget paints
            # network_only then): side_by_side keeps its order and "None" slots, network_only and
            # Auto-Cycle list every enabled monitor.
            from netspeedtray.utils.widget_paint import side_hardware_stats
            from netspeedtray.utils.widget_renderer import RenderConfig
            rc = RenderConfig.from_dict(cfg)
            mode = (str(cfg.get("widget_display_mode", "network_only") or "network_only") if in_card
                    else rc.widget_display_mode)
            stats = side_hardware_stats(rc, mode)
            temps = bool(cfg.get("show_hardware_temps", False))
            power = bool(cfg.get("show_hardware_power", False))
            # stats names each slot: 'CPU'/'GPU' with its usage monitor on, 'RAM'/'VRAM' for memory
            # shown on its own (2.2.1) - then the card lists the memory without a usage row.
            for key, usage, temp, watts in (("cpu", self.cpu_usage, self.cpu_temp, self.cpu_power),
                                            ("gpu", self.gpu_usage, self.gpu_temp, self.gpu_power)):
                if key.upper() in stats:
                    stat: Dict[str, Any] = {"usage": usage}
                    if temps:
                        stat["temp"] = temp   # Celsius; the card converts to temp_unit (rc.2 F8)
                        from netspeedtray.utils.helpers import temperature_unit
                        unit = temperature_unit(cfg)
                        if unit != constants.hardware.temperature.CELSIUS:
                            hw["temp_unit"] = unit   # absent = Celsius, the snapshot as before
                    if power:
                        stat["power"] = watts
                    idle = getattr(self, "gpu_idle", None) if key == "gpu" else None
                    if (temps or power) and idle is not None:
                        stat["idle"] = bool(idle)   # the picked hybrid dGPU (2.2.1), as in the list
                    if key == "gpu" and getattr(self, "gpu_windows_note", False) is True:
                        stat["windows_note"] = True   # F3: the key only when the note shows
                    hw[key] = stat
            if ("CPU" in stats or "RAM" in stats) and cfg.get("monitor_ram_enabled", False):
                hw["ram"] = (self.ram_used, self.ram_total)
            if ("GPU" in stats or "VRAM" in stats) and cfg.get("monitor_vram_enabled", False):
                hw["vram"] = (self.vram_used, self.vram_total)
                if getattr(self, "vram_is_shared", False):
                    hw["vram_shared"] = True
        cards = getattr(self, "gpu_cards", ())
        if hover_gpu_list_shown(cfg, cards, fit):
            # Every GPU, each with its own usage/temperature/power/memory - in place of the single
            # GPU/VRAM rows (the taskbar's figure is one of them, or in Automatic the highest usage).
            for key in ("gpu", "vram", "vram_shared"):
                hw.pop(key, None)
            hw["gpus"] = hover_gpu_rows(cfg, cards, bar_shows_gpu=taskbar_paints_gpu(cfg, fit))
            # F3 (2.2.3, #638): a row whose reading is a discrete NVIDIA/AMD card's Windows-counter
            # fallback with HAGS on carries "windows_note" (hover_gpu_rows). TODO(2.3 string batch): one
            # quiet "Usage from: NVIDIA driver / Intel driver / AMD driver / LibreHardwareMonitor / Windows"
            # line per GPU from GpuCard.util_source (and, for the single row, GpuPollResult.util_source).
            if cfg.get("show_hardware_temps", False):
                from netspeedtray.utils.helpers import temperature_unit
                unit = temperature_unit(cfg)
                if unit != constants.hardware.temperature.CELSIUS:
                    hw["temp_unit"] = unit
        if fit is not None and fit.hides_identity:
            band, _color, _solid = self._identity_presentation()
            parts = [p for p in (self._identity_ssid_text(), band) if p]
            if parts:
                hw["identity"] = "  ".join(parts)
        return hw or None

    def _refresh_hover_hardware(self) -> None:
        """Push fresh values into an open hover card's hardware rows (~1 Hz)."""
        card = self._hover_card
        if card is None:
            return
        has_hardware = bool(getattr(card, "has_hardware", False))
        if not has_hardware and not hover_gpu_list_shown(self.config, getattr(self, "gpu_cards", ()),
                                                         self._side_bar_fit()):
            return
        now = time.monotonic()
        if now - getattr(self, "_hover_hw_refreshed", 0.0) < self._HOVER_HW_REFRESH_SEC:
            return
        self._hover_hw_refreshed = now
        pinned = bool(getattr(self, "_hover_card_pinned", False))
        try:
            if not has_hardware:
                # The GPU list arrived after this card opened (the first GPU poll, GPU monitoring
                # switched on, an eGPU plugged in): rebuilt with it. A rebuild that bails leaves this
                # card up - it has no hardware rows that could freeze (#236 review).
                self._show_usage_hover_card(pinned=pinned, rebuild_of=card)
                return
            snapshot = self._hover_hardware_snapshot() if self._hover_hardware_wanted() else None
            if not snapshot and getattr(card, "lists_gpus", False) is True:
                # The GPU list was the card's only hardware and it went away (one GPU left, the list
                # or GPU monitoring switched off): the usage / tips / battery rows the user opened -
                # maybe pinned - stay, rebuilt without it; closed only when nothing is left (#236
                # review). Before the list, a bottom-bar card never closed under the pointer.
                self._show_usage_hover_card(pinned=pinned, rebuild_of=card)
                if self._hover_card is card:
                    self._hide_usage_hover_card()
                return
            if not snapshot:
                # Hardware turned off, display mode changed, or the bar now fits it: the rows would
                # only freeze on their last values - close the card (the next hover rebuilds it).
                self._hide_usage_hover_card()
                return
            if card.update_hardware(snapshot) is False:
                # A GPU came or went (or the pick changed): the card needs other rows - rebuilt and
                # swapped, the new one shown before the old one hides; a pinned card stays pinned.
                self._show_usage_hover_card(pinned=pinned, rebuild_of=card)
                if self._hover_card is card:
                    # The rebuild bailed (menu open, a drag, a fullscreen app): never leave the old
                    # card up frozen on its last values.
                    self._hide_usage_hover_card()
        except Exception as e:
            self.logger.debug("hover card hardware refresh failed: %s", e)

    def refresh_hover_power(self) -> None:
        """Push a fresh battery summary into an open hover card (~1 Hz; the controller calls this on
        every poll). When the summary needs different rows - plugged in or unplugged mid-hover,
        today's history arrived - the card is rebuilt and swapped (the new one shown before the
        old one hides). Not closed like the hardware rows: the pointer is still resting on the
        widget, so no enterEvent would bring a closed card back, and a plug-in is exactly the
        moment the user is watching it. With nothing left to show it is closed."""
        card = self._hover_card
        if card is None or not getattr(card, "has_power", False):
            return
        now = time.monotonic()
        if now - getattr(self, "_hover_power_refreshed", 0.0) < self._HOVER_HW_REFRESH_SEC:
            return
        self._hover_power_refreshed = now
        try:
            power = (self._hover_power_summary()
                     if self.config.get("power_display_enabled", False) else None)
            if power is None or not card.update_power(power):
                # Builds the new card, then hides this one. A pinned card stays pinned across the
                # rebuild (a plug-in while the user reads the pinned card must not unpin it).
                if getattr(self, "_hover_card_pinned", False):
                    self._show_usage_hover_card(pinned=True)
                else:
                    self._show_usage_hover_card()
                if self._hover_card is card:           # nothing to show (or not now): close it
                    self._hide_usage_hover_card()
        except Exception as e:
            self.logger.debug("hover card power refresh failed: %s", e)

    def _hover_card_edge(self):
        """The edge of the taskbar the widget is docked to (the card opens away from it)."""
        try:
            if self.position_manager is not None and self.position_manager.is_free_float_active():
                return None
            return get_taskbar_info(preferred_screen_name=self.config.get("preferred_monitor")).get_edge_position()
        except Exception:
            return None

    def _draw_paint_error(self, painter: Optional[QPainter], text: str) -> None:
        """Draws a visual error indicator on the widget background."""
        try:
            if painter is None or not painter.isActive():
                p = QPainter(self)
                created_painter = True
            else:
                p = painter
                created_painter = False

            error_color = QColor(constants.color.RED)
            error_color.setAlpha(200) # Keep alpha for translucency
            p.fillRect(self.rect(), error_color)
            p.setPen(Qt.GlobalColor.white)
            if self.current_font:
                p.setFont(self.current_font)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, text)

            if created_painter:
                p.end()

        except Exception as paint_err:
            self.logger.critical(f"CRITICAL: Failed to draw paint error indicator: {paint_err}", exc_info=True)






    def mousePressEvent(self, event: QMouseEvent) -> None:
        """Delegates mouse press events to the InputHandler."""
        if self.input_handler:
            self.input_handler.handle_mouse_press(event)


    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        """Delegates mouse move events to the InputHandler."""
        if self.input_handler:
            self.input_handler.handle_mouse_move(event)


    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        """Delegates mouse release events to the InputHandler."""
        if self.input_handler:
            self.input_handler.handle_mouse_release(event)


    def changeEvent(self, event: QEvent) -> None:
        """
        This event is handled for proper superclass behavior, but all custom
        logic is now managed by the debounced WinEventHooks to prevent blinking.
        """
        super().changeEvent(event)


    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        """Delegates double-click events to the InputHandler."""
        _startup_tip_gesture(self)
        if self.input_handler:
            self.input_handler.handle_double_click(event)


    def wheelEvent(self, event: QWheelEvent) -> None:
        """
        In 'cycle' display mode, scrolling over the widget flips through the metrics
        (network -> CPU -> GPU) instead of waiting for the auto-rotation. The auto
        timer is restarted so the metric the user lands on stays put for a full
        interval. In every other display mode the scroll is passed through untouched.
        """
        if effective_display_mode(self.config) != "cycle":
            super().wheelEvent(event)
            return
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        # Scroll up -> previous metric, scroll down -> next metric.
        self._step_cycle(1 if delta < 0 else -1)
        if self._cycle_timer.isActive():
            self._cycle_timer.start(constants.renderer.CYCLE_INTERVAL_MS)
        event.accept()


    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        """
        Shows the context menu on a right-click (and on a touch long-press). The widget never takes
        keyboard focus (#648), so there is no keyboard route here; the menu itself still takes the
        keyboard once open (Qt activates its popup).
        """
        try:
            if self.tray_manager:
                self.tray_manager.show_context_menu()
            event.accept()
        except Exception as e:
            self.logger.error(f"Error showing context menu: {e}", exc_info=True)
            event.ignore()


    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._reanchor_hover_card()
        notices = getattr(self, "_startup_notices", None)
        if notices is not None:
            notices.on_widget_moved()

    def showEvent(self, event: QShowEvent) -> None:
        self.logger.debug(f"Widget showEvent triggered. New visibility: {self.isVisible()}")
        super().showEvent(event)
        self._ever_shown = True   # the startup backstop stands down (_startup_show_backstop)
        self._arm_shutdown_channel()
        # Windows broadcasts the theme change (WM_SETTINGCHANGE "ImmersiveColorSet") to top-level
        # windows, and an owned window that was hidden (fullscreen app) may not get it. One registry
        # read on re-show catches a flip made meanwhile; a no-op when nothing changed.
        handler = getattr(self, "system_event_handler", None)
        if handler is not None:
            try:
                handler.check_shell_theme()
            except Exception as e:
                self.logger.debug("theme re-check on show failed: %s", e)
        notices = getattr(self, "_startup_notices", None)
        if notices is not None:
            notices.on_widget_shown()   # a deferred first-run tip / "what's new" gets its moment

    def event(self, event: QEvent) -> bool:
        # Qt sends WinIdChange whenever the native window is created or recreated (a window-flag
        # change, a re-parent, #327's re-dock after an explorer restart) - re-arm on the new HWND, so
        # --shutdown can always find us. existing_hwnd() never creates a window (it is 0 while the
        # HWND is being torn down, and arming is then skipped).
        if event.type() == QEvent.Type.WinIdChange:
            self._arm_shutdown_channel(create=False)
        elif event.type() == QEvent.Type.WindowDeactivate:
            # A UAC prompt, Win+L or Alt+Tab mid-drag takes the activation and the release with it:
            # end the drag here instead of leaving _dragging set (relu616, rc.4 on #373). Since #648 no
            # click activates the widget, so this fires only if something else activated it; a lost
            # release is ended by the drag watchdog (mouse) and a lost capture (nativeEvent: touch/pen).
            self._end_lost_drag("the widget lost activation")
        return super().event(event)

    def _end_lost_drag(self, reason: str) -> None:
        handler = getattr(self, "input_handler", None)
        if handler is None:
            return
        try:
            handler.end_lost_drag(reason)
        except Exception as e:
            self.logger.debug("Ending a lost drag failed: %s", e)

    def _arm_shutdown_channel(self, create: bool = True) -> None:
        """
        Make this window the target of the installer's graceful close (setup.iss, or `--shutdown`):
        mark it and let the message through UIPI, so an unelevated sender reaches an elevated app.
        Idempotent per native window; re-armed when Qt hands us a new HWND. Called at the end of
        __init__ (create=True realizes the HWND, so a starting, not-yet-shown instance is already
        reachable), on every WinIdChange, and on show.
        """
        try:
            hwnd = int(self.winId()) if create else existing_hwnd(self)
            if not hwnd or hwnd == self._shutdown_armed_hwnd:
                return
            if shutdown_channel.arm_window(hwnd):
                self._shutdown_armed_hwnd = hwnd
        except Exception as e:
            self.logger.debug("Arming the shutdown channel failed: %s", e)


    def hideEvent(self, event: QHideEvent) -> None:
        self.logger.debug("Widget hideEvent triggered.")
        # Hidden mid-drag (a fullscreen app, a yield): no release will come to a hidden window.
        self._end_lost_drag("the widget was hidden")
        # Don't leave a usage card floating if the widget hides (e.g. a fullscreen app).
        try:
            self._hover_card_timer.stop()
            self._hide_usage_hover_card()
        except Exception:
            pass
        notices = getattr(self, "_startup_notices", None)
        if notices is not None:
            notices.on_widget_hidden()   # ...nor a first-run tip / "what's new" card (it comes back)
        super().hideEvent(event)


    def closeEvent(self, event: QCloseEvent) -> None:
        """
        Handles widget closure.
        By default, closing the widget just hides it (standard Tray behavior).
        The application only exits if _will_quit_app is set to True.
        """
        if self._will_quit_app:
            self.logger.info("Application exit requested. Cleaning up...")
            try:
                self.cleanup()
                event.accept()
                
                # Explicitly ensure the app quits loop
                app = QApplication.instance()
                if app:
                    app.quit()
                    
            except Exception as e:
                self.logger.error(f"Error during shutdown cleanup: {e}", exc_info=True)
                event.accept()
        else:
            self.logger.debug("Close event received but not quitting app. Hiding widget.")
            self.setVisible(False)
            event.ignore() # Prevent destruction of the widget

    def fully_exit_application(self) -> None:
        """Helper to cleanly exit the entire application."""
        self.logger.info("Fully exiting application...")
        self._will_quit_app = True
        self.close()






 

    def _ensure_win32_topmost(self) -> None:
        """Delegates to PositionManager. No-op while hidden (e.g. over a fullscreen app), and deferred
        while the widget rides an auto-hide slide (#624): the owner re-dock and its HWND_TOPMOST seat
        move the taskbar's owner cluster, a call that waits on Explorer mid-animation and froze the
        ride-in (VM pass 2.3.1, bug 2). The refresh the ride asks for once the bar is fully out runs
        it in full; a stuck slide (its last event never came) does not hold it back."""
        if not self.isVisible():
            pm = getattr(self, "position_manager", None)
            if pm is not None:
                pm.note_on_top_unverified()   # hidden time never counts as "held" on top
            return
        ride = _autohide_ride(self)
        if ride.sliding and not ride.stuck():
            return
        self._allow_taskbar_created()
        self.position_manager.ensure_topmost()
        # Burial / lost-topmost recovery, through the one guarded path (#327 review).
        self._recover_if_buried()

    def _allow_taskbar_created(self) -> None:
        """
        Allow "TaskbarCreated" through UIPI on our native window (ChangeWindowMessageFilterEx).

        Without this, a process running elevated silences the shell's broadcast and the
        instant re-dock only ever fires from the 3 s validity poll (the insta-recover
        from TaskbarCreated goes off). Idempotent per native window: re-applied when Qt
        hands us a fresh HWND after a native-window recreation.
        """
        if not _WM_TASKBARCREATED or _ChangeWindowMessageFilterEx is None:
            return
        try:
            hwnd = int(self.winId())
        except Exception:
            return
        if not hwnd or hwnd == getattr(self, "_taskbar_created_allowed", 0):
            return
        try:
            # Four arguments: the prototype declares a (nullable) FILTER_STATUS
            # pointer slot, so a 3-arg call raises TypeError and the ctypes
            # try/except would silently swallow it - leaving the UIPI filter
            # never applied (#327 review).
            ok = _ChangeWindowMessageFilterEx(hwnd, _WM_TASKBARCREATED, _MSGFLT_ALLOW, None)
            if not ok:
                # TRUE=1 on success. Do not cache: a later call retries.
                self.logger.debug(
                    "ChangeWindowMessageFilterEx(TaskbarCreated) returned FALSE on HWND %s (elevated=%s) - will retry.",
                    hwnd, is_process_elevated()
                )
                return
            self._taskbar_created_allowed = hwnd
            self.logger.debug(
                "TaskbarCreated allowed through UIPI on HWND %s (elevated=%s).", hwnd, is_process_elevated()
            )
        except Exception as e:
            self.logger.debug("ChangeWindowMessageFilterEx(TaskbarCreated) failed: %s", e)

    def _on_environment_changed(self, reason: str = "") -> None:
        """
        The display/power environment changed (monitor add/remove, primary swap, wake from
        sleep). Re-validate position and re-assert visibility/Z-order with a couple of
        staggered passes, since Windows needs a moment to settle taskbar + monitor geometry.
        """
        self.logger.debug("Environment changed (%s) - re-asserting widget.", reason)
        try:
            # PDH counter handles do not survive a suspend cycle or a GPU adapter coming and going:
            # they keep returning nothing, so VRAM reads a flat 0.0 after every wake. Nothing else
            # invalidated them - the only path that did was update_config, so opening Settings and
            # clicking Save was genuinely the user's sole recovery (#237). Flag them here; the
            # worker rebuilds on its own thread at the top of the next tick.
            if getattr(self, "monitor_thread", None):
                self.monitor_thread.invalidate_hardware_queries()
            self.update_position()
            for i in range(1, constants.timeouts.TASKBAR_RESTART_RETRIES + 1):
                QTimer.singleShot(i * constants.timeouts.TASKBAR_RESTART_RECOVERY_DELAY_MS,
                                  self._execute_refresh)
        except Exception as e:
            self.logger.error("Error handling environment change (%s): %s", reason, e, exc_info=True)

    def nativeEvent(self, eventType, message):
        """
        Observe WM_POWERBROADCAST so the widget re-asserts itself on wake from sleep/hibernate
        (monitors and the taskbar are often re-arranged across a suspend cycle). We only watch
        the message - we never consume it.

        The one message we DO consume is our own registered shutdown message (``--shutdown``, sent
        by the installer): it schedules ``fully_exit_application`` - the tray Exit path - and
        returns ``(True, 0)``. Nothing else ever carries that atom.

        CRITICAL: do NOT call ``super().nativeEvent(eventType, message)`` here. Re-dispatching the
        native message through the base implementation from a Python override access-violates
        inside Qt during window creation - it crashed the widget on its very first show() (a hard
        0xC0000005 in QtCore, no Python traceback). Since this handler only *observes*, returning
        ``(False, 0)`` - "not handled, let Qt continue normal processing" - is the correct and
        safe contract, and is equivalent to what a working base call would return for us.
        """
        try:
            if eventType == b"windows_generic_MSG" and message is not None:
                msg = _NativeMSG.from_address(int(message))
                if msg.message in (_WM_CAPTURECHANGED, _WM_POINTERCAPTURECHANGED):
                    # A drag that lost its capture to another window ends (#648; observe only). The
                    # widget never activates, so WindowDeactivate no longer covers it.
                    if msg.message == _WM_POINTERCAPTURECHANGED or int(msg.lParam or 0) != int(msg.hwnd or 0):
                        handler = getattr(self, "input_handler", None)
                        lost = getattr(handler, "on_capture_lost", None)
                        if callable(lost):
                            lost()
                    return False, 0
                if _WM_NST_SHUTDOWN and msg.message == _WM_NST_SHUTDOWN:
                    # Deferred out of the native dispatch, then exactly the tray Exit path.
                    self.logger.info("Shutdown requested by another process (installer/--shutdown) - exiting cleanly.")
                    QTimer.singleShot(0, self.fully_exit_application)
                    return True, 0
                if _WM_NST_ACTIVATE and msg.message == _WM_NST_ACTIVATE:
                    # A second launch (#234): deferred out of the native dispatch like the shutdown.
                    # wParam: the second process's own verdict - the user, a duplicate start at
                    # sign-in (#373) or the updater's relaunch (handle_activate_request).
                    wparam = int(msg.wParam or 0)
                    lparam = int(msg.lParam or 0)   # the launch monitor's centre (D3), 0 = none
                    QTimer.singleShot(0, lambda: self.handle_activate_request(wparam, lparam))
                    return True, 0
                if msg.message in (_WM_QUERYENDSESSION, _WM_ENDSESSION):
                    ending = msg.message == _WM_QUERYENDSESSION or bool(msg.wParam)
                    monitor = getattr(self, "monitor_thread", None)
                    if monitor is not None:
                        try:
                            monitor.set_session_ending(ending)
                        except Exception as e:
                            self.logger.debug("Could not update monitor session state: %s", e)
                    if not ending:
                        return False, 0
                    # Logoff / shutdown / restart. The normal quit path (closeEvent -> cleanup) never
                    # runs: Windows terminates us soon after WM_ENDSESSION returns, so the essential
                    # saves happen HERE, synchronously, inside its ~5 s budget. Observe only - Qt
                    # still answers (TRUE: never veto the logoff). Repeating it on ENDSESSION is
                    # cheap and catches anything changed in between.
                    self._save_session_essentials(
                        "query-end-session" if msg.message == _WM_QUERYENDSESSION else "end-session")
                    return False, 0
                if _WM_TASKBARCREATED and msg.message == _WM_TASKBARCREATED:
                    self.logger.info("TaskbarCreated received - re-docking to the new taskbar.")
                    self._recover_taskbar_restarted()
                elif msg.message == _WM_POWERBROADCAST and msg.wParam == _PBT_APMSUSPEND:
                    # Going to sleep: the night is not a GUI stall, and no watchdog stays armed (#218).
                    watch = getattr(self, "_stall_watch", None)
                    if watch is not None:
                        watch.suspend()
                elif msg.message == _WM_POWERBROADCAST and msg.wParam in (
                    _PBT_APMRESUMESUSPEND, _PBT_APMRESUMEAUTOMATIC
                ):
                    self.logger.info("Resume from sleep detected - re-asserting widget.")
                    watch = getattr(self, "_stall_watch", None)
                    if watch is not None:
                        watch.resume()
                    QTimer.singleShot(constants.timeouts.TASKBAR_RESTART_RECOVERY_DELAY_MS,
                                      lambda: self._on_environment_changed("resume"))
                    resumed = getattr(self, "note_latency_resume", None)
                    if resumed is not None:
                        resumed()   # the router may differ after sleep; reconnect losses aren't drops
                    schedule_update = getattr(self, "_schedule_resume_update_check", None)
                    if schedule_update is not None:
                        schedule_update()
        except Exception as e:
            self.logger.debug("nativeEvent power handling failed: %s", e)
        return False, 0

    def _gui_stall_context(self) -> str:
        """What was open when the GUI thread stalled (#218): our visible top-level windows by class
        name (MonitorWindow with its tab, SettingsDialog, flyouts, menus) and a few states. Never
        titles or text. Called only from a stall's log line, so its cost is off the steady state."""
        parts: List[str] = []
        app = QApplication.instance()
        if app is not None:
            for w in app.topLevelWidgets():
                if w is self or not w.isVisible():
                    continue
                name = type(w).__name__
                tab = getattr(w, "current_tab_id", None)
                if callable(tab):
                    try:
                        name = "%s[%s]" % (name, tab())
                    except Exception:
                        pass
                parts.append(name)
        if self._is_context_menu_visible:
            parts.append("context-menu")
        if self._dragging:
            parts.append("dragging")
        if self.is_paused:
            parts.append("paused")
        return ", ".join(sorted(parts)) or "widget only"

    def _recover_if_buried(self) -> None:
        """
        Put the widget back on top of its taskbar if the shell buried it (#314, #238).

        Ownership keeps the widget above the taskbar in theory, but the shell can raise the
        taskbar over it without breaking the owner link, and steady-state ensure_topmost()
        deliberately never touches Z-order (#200). Runs on every coalesced Z-order change
        (EVENT_OBJECT_REORDER / foreground) and on the 1 s safety-net tick; re-seats the
        widget directly above the taskbar only when it really is below it.

        Skipped while hidden, while our own menu is open or a drag is under way, and while a
        fullscreen app owns the screen - with Keep visible in fullscreen on, the widget's
        place over the video stays exactly as it was before this recovery existed.
        """
        try:
            pm = getattr(self, "position_manager", None)
            if pm is None:
                return
            handler = getattr(self, "system_event_handler", None)
            if (not self.isVisible() or self._is_context_menu_visible or self._dragging
                    or (handler is not None and handler.is_fullscreen_active())):
                pm.note_on_top_unverified()   # not a verified on-top tick (backoff stretch)
                return
            if pm.is_buried_behind_taskbar():
                pm.reseat_above_taskbar()
        except Exception as e:
            self.logger.debug("Burial recovery check failed: %s", e)

    def _recover_taskbar_restarted(self) -> None:
        """
        Explorer is (re)building the taskbar. Ride out the shell's startup with the
        established staggered refreshes: each pass re-detects the taskbar, re-docks
        the owner link and seats the widget back in the topmost band once detection
        succeeds. Fired by the 3s validity poll and - via nativeEvent - by the
        TaskbarCreated broadcast, which arrives the moment the new taskbar window
        exists instead of up to a poll interval later.
        """
        try:
            pm = getattr(self, "position_manager", None)
            if pm is not None:
                pm.reset_reseat_state()   # a new taskbar starts a new burial history
            for i in range(constants.timeouts.TASKBAR_RESTART_RETRIES):
                QTimer.singleShot(i * constants.timeouts.TASKBAR_RESTART_RECOVERY_DELAY_MS,
                                  self._execute_refresh)
        except Exception as e:
            self.logger.error("Error recovering from taskbar restart: %s", e, exc_info=True)

    def reset_to_default_position(self) -> None:
        """Right-click > Reset position: back to the automatic spot by the tray (or the side bar's
        chosen gap; for a left-anchored widget, back to its anchor) - clears the free-move spot AND
        the docked drag offsets (including `left_anchor_drag_dx`), then re-places."""
        self.logger.info("Resetting widget position to default.")
        self._hide_usage_hover_card()
        defaults = constants.config.defaults
        self.position_manager.reset_to_default()
        # Persist exactly what reset_to_default cleared in the (shared) config dict.
        self.update_config({'position_x': None, 'position_y': None,
                            'tray_offset_x': defaults.DEFAULT_TRAY_OFFSET_X,
                            'tray_offset_y': defaults.DEFAULT_TRAY_OFFSET_Y,
                            'left_anchor_drag_dx': defaults.DEFAULT_LEFT_ANCHOR_DRAG_DX})

    def handle_activate_request(self, wparam: int, lparam: int = 0) -> None:
        """
        Another launch of this user's app asked for it (the activate message; ``wparam`` is the second
        process's verdict - shutdown_channel.activation_kind). Step 1, always: bring the widget back
        (show_from_second_launch - its #373 sign-in rule included). Step 2 (2.2.2 D3), only for
        ACTIVATE_WPARAM_USER and never while the app is quitting: the "NetSpeedTray is running" panel,
        in front and focused (the second process allowed this one to take the foreground first), on
        the monitor ``lparam`` names (shutdown_channel.pack_point; 0 = none). A duplicate autostart at
        sign-in, the updater's relaunch and any value this build doesn't know get step 1 only. Under a
        fullscreen app the widget waits as always, but the panel still opens: launching the app is an
        explicit request for a window.
        """
        app = constants.app
        if wparam == app.ACTIVATE_WPARAM_SHOW_HISTORY:
            # 2.3 C1a: a toast click (a netspeedtray: URI, already allow-listed by the second process).
            # The widget comes back and the connection history opens - nothing else.
            try:
                self.show_from_second_launch(sign_in_duplicate=False, explain_yield=False)
            except Exception as e:
                self.logger.error("Second launch: bringing the widget back failed: %s", e, exc_info=True)
            if not self._app_is_quitting():
                self.open_connection_history(int(lparam or 0) & 0xFFFFFFFF)
            return
        # Combined review C4: a launch that opens the panel shows ONE surface - the yield's stand-down
        # flyout is skipped (and its once-ever notice stays owed); the panel is what the user asked for.
        opens_panel = wparam == app.ACTIVATE_WPARAM_USER and not self._app_is_quitting()
        try:
            self.show_from_second_launch(sign_in_duplicate=(wparam == app.ACTIVATE_WPARAM_SIGN_IN_DUPLICATE),
                                         explain_yield=not opens_panel)
        except Exception as e:
            self.logger.error("Second launch: bringing the widget back failed: %s", e, exc_info=True)
        if not opens_panel or self._app_is_quitting():
            return
        self.show_running_panel(lparam)

    def show_running_panel(self, lparam: int = 0) -> None:
        """Open the "NetSpeedTray is running" panel (D3) - or bring the open one to the front: one at a
        time. Released when it closes (WA_DeleteOnClose); the next launch builds a fresh one.

        An app-modal dialog of ours already up (Welcome, the update dialog, Check connection...) owns
        input: a panel opened beside it would take no clicks or keys, so that dialog comes to the front
        instead and no panel opens."""
        try:
            from PyQt6 import sip
            from netspeedtray.views import running_panel
            modal = QApplication.activeModalWidget()
            if modal is not None:
                self.logger.info("Second launch: a dialog is open - bringing it forward, no panel.")
                running_panel.bring_to_front(modal)
                return
            panel = getattr(self, "_running_panel", None)
            if panel is not None and sip.isdeleted(panel):
                panel = self._running_panel = None
            if panel is None:
                panel = running_panel.RunningPanel(self, self.i18n, version=constants.app.VERSION)
                running_panel.keep_until_destroyed(self, "_running_panel", panel)
                panel.place_on_screen(running_panel.screen_for_new_window(lparam, self))
            running_panel.bring_to_front(panel)
            self.logger.info("Second launch: the 'running' panel is open.")
            # Integration 2.2.2 (#591 x #592): a first-run tip / "what's new" up or waiting steps
            # aside for the panel and returns after it closes (StartupNotices.yield_to_window).
            notices = getattr(self, "_startup_notices", None)
            if notices is not None:
                try:
                    notices.yield_to_window(panel)
                except Exception as e:
                    self.logger.debug("one-time notice could not yield to the panel: %s", e)
        except Exception as e:
            self.logger.error("Opening the 'running' panel failed: %s", e, exc_info=True)

    def close_running_panel(self) -> None:
        """Close the panel if it is open (quit's first cleanup step)."""
        panel = getattr(self, "_running_panel", None)
        self._running_panel = None
        if panel is None:
            return
        from PyQt6 import sip
        if not sip.isdeleted(panel):
            panel.close()

    def open_usage_history(self) -> None:
        """Right-click > Usage history (#619, opt-in): the Monitor usage card's per-day / month / year
        sheet, through the card's own opener - parentless, so it is a window of its own."""
        try:
            from netspeedtray.views.monitor import usage_history_sheet
            foreground_next_window()   # the click was ours: the sheet comes to the front (#648)
            usage_history_sheet.open_usage_history(self, self.config, self.i18n)
        except Exception as e:
            self.logger.error("Opening usage history failed: %s", e, exc_info=True)

    def open_connection_check(self) -> None:
        """The Check connection sheet (the Monitor's Overview/Network headers open the same one), here
        for the "running" panel - parentless, so it is a window of its own."""
        try:
            from netspeedtray.views.monitor.connection_check import open_connection_check
            foreground_next_window()   # the click was ours: the sheet comes to the front (#648)
            open_connection_check(self, self.config, self.i18n)
        except Exception as e:
            self.logger.error("Opening the connection check failed: %s", e, exc_info=True)

    def show_from_second_launch(self, sign_in_duplicate: bool = False, explain_yield: bool = True) -> None:
        """
        The app was launched again while running (#234, rc.2 W14; the second process posts
        ACTIVATE_MESSAGE_NAME and exits). Bring the widget back however it was lost: hidden -> shown;
        re-placed and re-docked to the current taskbar; still off-screen -> the docked spot for this
        session (nothing saved is cleared); re-seated above the taskbar if it was buried, with the
        burial backoff forgotten so nothing defers it. The 1 s refresh then applies the usual rules
        (an auto-hidden taskbar still hides it). A fullscreen app keeps it hidden, as always - unless
        Keep visible in fullscreen is on. Never opens a window: a duplicate Run-key start at sign-in
        must stay invisible.

        The #24 app-button yield (#373): only a widget the yield had HIDDEN makes the yield stand down
        for the session (it is the user asking for it back). A widget that was not yielded - still
        starting, mid-hysteresis, in the full-bar fallback by the tray - keeps the yield working.
        ``sign_in_duplicate`` (the activate message's wParam, decided by the SECOND process from the
        session's logon time - see shutdown_channel.is_sign_in_duplicate): a duplicate autostart (Run
        key + a Startup shortcut) touches the yield not at all, and a yielded widget then simply stays
        aside (no flash, no notice). Only the FIRST such activation of this instance is taken as the
        duplicate: any later one, even flagged, is the user starting it again within the sign-in window
        and stands down as usual. A user's launch right after Setup's Finish-page launch is NOT one.
        ``explain_yield`` False (a launch that opens the "running" panel, combined review C4): the
        stand-down happens, its flyout does not.
        """
        try:
            pm = getattr(self, "position_manager", None)
            if pm is None:
                return
            self.logger.info("Another launch asked the widget to show itself (visible=%s).", self.isVisible())
            # #24, first: the app-button yield stands down for this session (it would hide the widget
            # again on the refresh below) - only when it had hidden the widget. Also under a fullscreen
            # app - it comes back when that ends. Its own try: nothing about the yield may stop the
            # widget coming back.
            was_yielded = False
            try:
                if sign_in_duplicate and not getattr(self, "_sign_in_duplicate_seen", False):
                    self._sign_in_duplicate_seen = True   # one duplicate per instance; later = the user
                    if pm.is_yielding_to_apps() is True:
                        self.logger.info("Second launch: a duplicate start at sign-in - the app-button "
                                         "yield keeps the widget aside.")
                        return
                    self.logger.info("Second launch: a duplicate start at sign-in - the app-button "
                                     "yield is left as it is.")
                else:
                    was_yielded = self._stand_down_app_yield() is True
            except Exception as e:
                self.logger.debug("app-yield stand-down skipped: %s", e)
            handler = getattr(self, "system_event_handler", None)
            if (handler is not None and handler.is_fullscreen_active()
                    and not self.config.get("keep_visible_fullscreen", False)):
                self.logger.info("A fullscreen app is active - the widget comes back when it ends.")
                return
            self._taskbar_lost_count = 0
            # The one show outside the refresh gate (the user asked for the widget). It still never
            # shows a widget the #24 yield keeps aside or still holds for its first reading of the
            # bar (a launch while starting, VM pass 4, bug 1): the refresh below shows it once the
            # reading lands. A widget the yield HAD hidden was stood down above.
            if not self.isVisible() and pm.is_yielding_to_apps() is not True \
                    and pm.app_yield_holds_first_show() is not True:
                self.setVisible(True)
            pm.reset_reseat_state()
            pm.update_position()   # a saved spot on a monitor that is gone already falls back here
            if self._is_off_screen():
                # Still nowhere visible: the docked spot for THIS session only. Nothing saved is
                # cleared - a duplicate start at sign-in can beat a slow monitor that holds the
                # saved Free Move spot (#440 review L3); Reset position stays the explicit choice.
                self.logger.info("The widget was off-screen - showing it at its docked spot for now.")
                pm.move_to_default_for_session()
            pm.ensure_topmost()
            if pm.is_buried_behind_taskbar():
                pm.reseat_above_taskbar()
            QTimer.singleShot(0, self._execute_refresh)
            if was_yielded and explain_yield:
                # Last: only when the yield had hidden it (never over a fullscreen app - returned above).
                self._explain_app_yield_stand_down()
        except Exception as e:
            self.logger.error("Bringing the widget back for a second launch failed: %s", e, exc_info=True)

    def _is_off_screen(self) -> bool:
        """True when the widget's centre is on no connected screen (e.g. a saved spot on an unplugged
        monitor, or a stray position from elsewhere)."""
        try:
            return QApplication.screenAt(self.frameGeometry().center()) is None
        except Exception:
            return False

    def has_custom_position(self) -> bool:
        """Whether the widget sits where the user put it (a drag, or a saved free-move spot) - the
        tray menu offers Reset position only then. A left-anchored widget's drag counts too: it
        saves `left_anchor_drag_dx`, which Reset position clears - but only while the pin is on:
        with the pin off the offset is inert (the widget sits at the tray spot), so a stale one
        must not keep offering Reset position."""
        defaults = constants.config.defaults
        cfg = self.config or {}
        offset_x = cfg.get('tray_offset_x', defaults.DEFAULT_TRAY_OFFSET_X)
        # An older release's default offset (10 / 1 / 3) is not a move the user made (rc.2 W6).
        default_x = offset_x == defaults.DEFAULT_TRAY_OFFSET_X or offset_x in defaults.LEGACY_DEFAULT_TRAY_OFFSETS_X
        pinned_offset = (bool(cfg.get('pin_left_edge', False))
                         and cfg.get('left_anchor_drag_dx', defaults.DEFAULT_LEFT_ANCHOR_DRAG_DX)
                         != defaults.DEFAULT_LEFT_ANCHOR_DRAG_DX)
        return (cfg.get('position_x') is not None or cfg.get('position_y') is not None
                or not default_x
                or cfg.get('tray_offset_y', defaults.DEFAULT_TRAY_OFFSET_Y) != defaults.DEFAULT_TRAY_OFFSET_Y
                or pinned_offset)

    def _maybe_show_side_no_room_notice(self) -> None:
        """One-time heads-up (ever): a side taskbar's app buttons leave no free spot, so the widget sits
        by the tray and may cover some of them - it can be dragged anywhere along the bar. Called by
        PositionManager when its placement ends in "tray_no_room" (never while the user's own drag
        is in force)."""
        try:
            if getattr(self, "_side_no_room_shown", False) or self.config.get("side_bar_no_room_notice_shown", False):
                return
            self._side_no_room_shown = True
            self.update_config({"side_bar_no_room_notice_shown": True})
            title = self.i18n.SIDE_BAR_NO_ROOM_TITLE
            body = self.i18n.SIDE_BAR_NO_ROOM_BODY
            # Deferred out of the reposition. A non-activating flyout, NOT a QMessageBox: this can fire
            # while the user types in another app (apps opened after placement, rc.2 W1), and a modal
            # message box took the keyboard away from it (rc.1 live test, W4).
            QTimer.singleShot(0, lambda: self._show_notice_flyout(title, body))
        except Exception as e:
            self.logger.debug("side-bar no-room notice failed: %s", e)

    def _on_app_yield_changed(self) -> None:
        """The #24 yield flipped (its probe landed): apply it through the authoritative refresh, out
        of the probe's poll callback. A hover card (pinned ones last minutes) goes with the widget."""
        try:
            if self.position_manager.is_yielding_to_apps() is True:
                self.dismiss_hover_card()
                # Hidden by the yield, not by its bar: no riding back in with the next slide (#135).
                _cancel_autohide_ride(self)
        except Exception as e:
            self.logger.debug("hover card dismiss on app yield failed: %s", e)
        QTimer.singleShot(0, self._execute_refresh)

    def _stand_down_app_yield(self) -> bool:
        """Step 1 of a second launch (show_from_second_launch): a yielded widget has no other way back
        (no tray icon), so the #24 yield stands down for the rest of this session - BEFORE the show /
        re-seat, so the refresh that follows can't hide it again. Only when the yield had HIDDEN it
        (#373): otherwise the yield keeps working. True when it was hidden by the yield."""
        try:
            pm = getattr(self, "position_manager", None)
            if pm is None:
                return False
            was_yielded = pm.suspend_app_yield() is True
            if was_yielded:
                self.logger.info("Second launch: the widget was yielded - the app-button yield is off "
                                 "for this session.")
            else:
                self.logger.info("Second launch: the widget was not yielded - the app-button yield stays on.")
            return was_yielded
        except Exception as e:
            self.logger.error("App-yield second-launch handling failed: %s", e, exc_info=True)
            return False

    def _explain_app_yield_stand_down(self) -> None:
        """The last step of a second launch that brought a YIELDED widget back: a non-activating flyout
        says why it had stepped aside and how to keep it visible for good. After the show / re-seat, so
        it is anchored to the widget's real spot. Once ever (``second_launch_notice_shown``, #373) - the
        stand-down itself happens on every such launch. The flag is saved only once the flyout really
        showed (it is shown after a delay, and a failed show must not use up the one notice)."""
        try:
            if getattr(self, "_second_launch_notice_shown", False) or self.config.get("second_launch_notice_shown", False):
                return
            self._second_launch_notice_shown = True   # this session: no second one queued meanwhile
            title = self.i18n.SECOND_LAUNCH_SHOWN_TITLE
            body = self._app_overlap_text(self.i18n.APP_OVERLAP_ACTIVATE_BODY)
            QTimer.singleShot(self._ACTIVATE_FLYOUT_DELAY_MS,
                              lambda: self._show_second_launch_notice(title, body))
        except Exception as e:
            self.logger.debug("app-yield second-launch notice failed: %s", e)

    def _show_second_launch_notice(self, title: str, body: str) -> None:
        """The delayed half of _explain_app_yield_stand_down: show, then persist the once-ever flag."""
        try:
            if self._show_notice_flyout(title, body) is True:
                self.update_config({"second_launch_notice_shown": True})
            else:
                self._second_launch_notice_shown = False   # not shown: the next launch may try again
        except Exception as e:
            self.logger.debug("app-yield second-launch notice failed: %s", e)

    # The flyout follows the show + the refresh it queues, so it sits next to the re-placed widget.
    _ACTIVATE_FLYOUT_DELAY_MS = 250

    def _app_overlap_text(self, template: str) -> str:
        """Fill a #24 notice with the exact Settings words it points at (the switch, the window and the
        page names), so it can never drift from the UI."""
        try:
            return template.format(setting=self.i18n.HIDE_WHEN_APPS_COVER_LABEL,
                                   settings=self.i18n.SETTINGS_WINDOW_TITLE,
                                   page=self.i18n.WIDGET_SETTINGS_GROUP)
        except Exception:
            return template

    def _maybe_show_app_overlap_notice(self) -> None:
        """One-time heads-up (ever), the first time the widget steps aside for app buttons on a
        horizontal taskbar (#24): why it is gone, and how to get it back (start the app again, or the
        Settings switch). Reuses the side-bar no-room title and flyout; non-activating. The flag is
        saved only once the flyout really showed (as #472's second-launch notice): it was saved before
        the deferred show, so a failed show used up the one notice for good."""
        try:
            if getattr(self, "_app_overlap_notice_shown", False) or self.config.get("app_overlap_notice_shown", False):
                return
            self._app_overlap_notice_shown = True   # this session: no second one queued meanwhile
            title = self.i18n.SIDE_BAR_NO_ROOM_TITLE
            body = self._app_overlap_text(self.i18n.APP_OVERLAP_YIELD_BODY)
            QTimer.singleShot(0, lambda: self._show_app_overlap_notice(title, body))
        except Exception as e:
            self.logger.debug("app-overlap notice failed: %s", e)

    def _show_app_overlap_notice(self, title: str, body: str) -> None:
        """The deferred half of _maybe_show_app_overlap_notice: show, then persist the once-ever flag."""
        try:
            if self._show_notice_flyout(title, body) is True:
                self.update_config({"app_overlap_notice_shown": True})
            else:
                self._app_overlap_notice_shown = False   # not shown: the next yield may try again
        except Exception as e:
            self.logger.debug("app-overlap notice failed: %s", e)

    # The no-room notice is longer than a usage alert: give it time to be read.
    _NOTICE_FLYOUT_DISMISS_MS = 30000

    def _show_notice_flyout(self, title: str, body: str, action_text: Optional[str] = None,
                            on_action=None) -> bool:
        """A one-time notice next to the widget that never takes focus (the data-cap alerts' flyout).
        ``action_text`` / ``on_action``: an optional button (e.g. "Open folder"). True once shown."""
        try:
            from netspeedtray.views.flyout import Flyout
            from PyQt6 import sip
            previous = getattr(self, "_notice_flyout", None)
            if previous is not None and not sip.isdeleted(previous):
                previous.close()
            self._notice_flyout = Flyout(title, body, action_text=action_text if on_action else None,
                                         auto_dismiss_ms=self._NOTICE_FLYOUT_DISMISS_MS)
            if on_action is not None and action_text:
                self._notice_flyout.action_clicked.connect(on_action)
            geo = self.frameGeometry()
            self._notice_flyout.show_at(QPoint(geo.left(), geo.top()))
            _startup_notices_yield(self, self._notice_flyout)
            return True
        except Exception as e:
            self.logger.error("Error showing a notice: %s", e, exc_info=True)
            return False


    def show_backup_notice(self, title: str, body: str, path: Optional[str] = None) -> None:
        """Settings > Advanced > Back up history finished while Settings was closed (#334): say so in the
        non-focus flyout, with "Open folder" when a copy was written - never a modal box with no visible
        parent, which would take focus and block the Monitor."""
        from netspeedtray.utils.helpers import reveal_in_explorer
        self._show_notice_flyout(title, body, action_text=self.i18n.STATS_DETAIL_OPEN_FOLDER if path else None,
                                 on_action=(lambda: reveal_in_explorer(path)) if path else None)

    def apply_mirrors(self) -> None:
        """
        "Show on all taskbars" (#229): build the MirrorManager when the setting turns on, retire it
        when it turns off, and re-size the live mirrors on any other apply. Off (the default) is a
        plain dict lookup - the mirror module is not even imported.
        """
        want = bool(self.config.get("show_on_all_taskbars",
                                    constants.config.defaults.DEFAULT_SHOW_ON_ALL_TASKBARS))
        mgr = getattr(self, "_mirrors", None)
        try:
            if want and mgr is None:
                from netspeedtray.views.widget.mirror import MirrorManager
                self._mirrors = MirrorManager(self)
                self._mirrors.start()
            elif not want and mgr is not None:
                self._mirrors = None
                mgr.shutdown()
                mgr.deleteLater()
            elif mgr is not None:
                mgr.apply_settings()
        except Exception as e:
            self.logger.error("Applying 'Show on all taskbars' failed: %s", e, exc_info=True)

    def docked_taskbar(self) -> Optional[Tuple[int, Optional[str]]]:
        """(HWND, screen name) of the taskbar this widget is docked to - the one the mirrors leave
        alone; (0, None) while it free-floats on a taskbar-less display (#188); None when unknown
        (a fallback taskbar at logon).

        With Free Move the widget sits wherever it was dragged, so the screen is the one it is ON, not
        the configured one: dragged onto monitor 2, monitor 2 gets no mirror and the primary does."""
        pm = getattr(self, "position_manager", None)
        if pm is None:
            return None
        if pm.is_free_float_active():
            return 0, None
        if self.config.get("free_move", False):
            screen = QApplication.screenAt(self.frameGeometry().center()) or self.screen()
            return (0, screen.name()) if screen is not None else None
        info = pm._state.taskbar_info
        hwnd = int(info.hwnd) if info is not None and info.hwnd else 0
        return (hwnd, info.screen_name) if hwnd else None

    def apply_all_settings(self) -> None:
        """Delegates to ConfigController."""
        self.config_controller.apply_all_settings()


    def handle_settings_changed(self, updated_config: Dict[str, Any], save_to_disk: bool = True) -> None:
        """Delegates to ConfigController."""
        self.config_controller.handle_settings_changed(updated_config, save_to_disk)


    def open_settings(self, page, anchor_key: Optional[str] = None) -> None:
        """The settings router (2.2.2 D4): open Settings on ``page`` - a page id ("general", "widget",
        "appearance", "hardware", "network" / "interfaces", "advanced") or a sidebar index - and, with
        ``anchor_key``, scroll to, briefly outline and focus that control (each page's
        ``anchor_widgets``). Every NoticeLink that sends the user to Settings comes through here. It
        never changes a setting: the user flips the switch it lands on."""
        try:
            self.show_settings()
            dialog = self.settings_dialog
            if dialog is not None:
                dialog.open_page(page, anchor_key)
        except Exception as e:
            self.logger.error("Error opening settings at %r / %r: %s", page, anchor_key, e, exc_info=True)

    def save_config_keys(self, updates: Dict[str, Any]) -> None:
        """Save a few keys the Monitor changes on its own (2.2.2 D5: the internet check's Turn on, the
        offer's Not now) - applied to the live config at once. While a Settings dialog is open the live
        config also holds its unsaved PREVIEW edits, so the file gets the dialog's baseline plus these
        keys instead (never those edits); and both of the dialog's snapshots take the keys, so neither
        its Cancel nor its Save undoes them."""
        dialog = getattr(self, "settings_dialog", None)
        # Combined review C5: only a dialog that is really open (alive and visible). One that was saved
        # or cancelled but is still referenced holds a stale snapshot - the live config is the truth.
        open_now = False
        if dialog is not None:
            try:
                from PyQt6 import sip
                alive = not sip.isdeleted(dialog)
            except TypeError:
                alive = True            # not a Qt object (a test stand-in)
            except Exception:
                alive = False
            try:
                open_now = alive and bool(dialog.isVisible())
                # Saving: the live config is what Save just wrote - its baseline would revert it
                # (#647 review 3: Lock's spot recorded during the Save's apply).
                saving = getattr(dialog, "is_saving", None)
                if open_now and callable(saving) and saving() is True:
                    open_now = False
            except Exception:
                open_now = False
        baseline = getattr(dialog, "original_config", None) if open_now else None
        if not isinstance(baseline, dict):
            self.config_controller.update_config(dict(updates), apply_and_repaint=False)
            return
        self.config.update(updates)
        for snapshot in (getattr(dialog, "config", None), baseline):
            if isinstance(snapshot, dict):
                snapshot.update(updates)
        # Integration 2.2.2 (#597 x #592): Settings no longer sends the app state it doesn't own back
        # (RESET_ALL_KEEPS minus its pages' keys - SettingsDialog._for_widget), so for THOSE keys the
        # live config is the truth, not the snapshot from when the dialog opened: a tip shown, an
        # update snoozed or the widget dragged meanwhile. The baseline stays the truth only for the
        # user's settings (the preview must never reach the file).
        live_state: Dict[str, Any] = {}
        keys_of = getattr(dialog, "unowned_app_state_keys", None)
        if callable(keys_of):
            try:
                live_state = {k: self.config[k] for k in keys_of() if k in self.config}
            except Exception as e:
                self.logger.debug("Settings' app-state keys unreadable; saving its baseline: %s", e)
        try:
            self.config_controller.config_manager.save({**baseline, **live_state, **updates})
        except Exception as e:
            self.logger.error("Could not save %s: %s", sorted(updates), e, exc_info=True)

    def set_position_locked(self, locked: bool) -> None:
        """Right-click > Lock position (#616). Saved through save_config_keys, like the internet check's
        Turn on: with Settings open the file gets its baseline plus this key (never its unsaved preview
        edits), and both of the dialog's snapshots take the key, so a later preview, Save or Cancel
        keeps it. An open Settings shows the switch to match - only if its Widget page was built (a
        built-later page loads the updated snapshot)."""
        locked = bool(locked)
        self.save_config_keys({"position_locked": locked})
        pm = getattr(self, "position_manager", None)
        if pm is not None and hasattr(pm, "lock_setting_saved"):
            pm.lock_setting_saved(locked)   # saved off: its spots go (#647)
        dialog = getattr(self, "settings_dialog", None)
        if dialog is None:
            return
        try:
            built = getattr(dialog, "_built_pages", None)
            page = built.get("widget") if isinstance(built, dict) else None
            switch = getattr(page, "position_locked", None) if page is not None else None
            if switch is not None:
                was_blocked = switch.blockSignals(True)     # no preview of its own: it is already saved
                try:
                    switch.setChecked(locked)
                finally:
                    switch.blockSignals(was_blocked)
        except Exception as e:
            self.logger.debug("Open Settings not synced to the position lock: %s", e)

    def turn_on_internet_check(self) -> None:
        """The "Also check your internet?" confirm's Turn on (2.2.2 D5) - only ever called from that
        click. Saves ``latency_public_enabled`` (save_config_keys: never Settings' unsaved edits), makes
        sure the probe is running (it reads the shared config before every cycle, so the internet ping
        starts within one 3 s cycle), and shows the switch On in an open Settings dialog - only if its
        Network page was built: the page is lazy, and a built-later page loads the updated snapshot.
        Reversible in Settings > Network."""
        self.save_config_keys({"latency_public_enabled": True})
        self.apply_latency_probe()
        dialog = getattr(self, "settings_dialog", None)
        if dialog is None:
            return
        try:
            built = getattr(dialog, "_built_pages", None)
            page = built.get("interfaces") if isinstance(built, dict) else None
            section = getattr(page, "connection", None) if page is not None else None
            if section is not None and hasattr(section, "set_public_enabled"):
                section.set_public_enabled(True)
        except Exception as e:
            self.logger.debug("Open Settings not synced to the internet check: %s", e)

    def open_data_usage_settings(self) -> None:
        """Open Settings straight on the Network page's 'Data usage' section - the Monitor's 'Set a
        monthly limit' hint's door (was dropping the user on General)."""
        self.open_settings("network", "data_cap")

    def show_settings(self) -> None:
        """Build and show the Settings dialog (non-modal, top-level), or bring the open one forward.

        The dialog is destroyed when it closes and rebuilt on the next open (memory plan 2.3: a hidden,
        reused dialog kept ~26 MB, most of it fonts). Everything the hidden-reuse design gave is per
        instance anyway: the config is read fresh at construction, the position is restored from
        ``settings_window_pos`` (saved by every close path), and always-on-top is applied in its
        showEvent. The one exception is a dialog still running a history backup / delete when it
        closes: it is kept, hidden, until that work reports back (_release_settings_dialog), and a
        reopen in the meantime reuses it the old way."""
        self.logger.debug("Showing settings dialog...")
        try:
            from netspeedtray.views.settings import SettingsDialog

            if self.settings_dialog is None:
                self.logger.debug("Creating new SettingsDialog instance.")
                # Create the dialog as a top-level window (parent=None)
                dialog = SettingsDialog(
                    main_widget=self,
                    config=self.config.copy(),
                    version=constants.app.VERSION,
                    i18n=self.i18n,
                    available_interfaces=self.get_unified_interface_list(),
                    is_startup_enabled=self.is_startup_enabled(),
                    primary_interface=self._primary_interface_for_picker(),
                )
                # Qt destroys it (deleteLater in _release_settings_dialog), never Python's GC on some
                # other thread (utils/qt_lifetime) - the wrapper is kept until its destroyed signal.
                from netspeedtray.utils.qt_lifetime import hand_to_qt
                hand_to_qt(dialog)
                # Connect signal for live preview updates (don't save to disk during preview)
                dialog.settings_changed.connect(
                    lambda cfg: self.handle_settings_changed(cfg, save_to_disk=False)
                )
                dialog.finished.connect(self._on_settings_dialog_finished)
                self.settings_dialog = dialog
                dialog.show()
            elif not self.settings_dialog.isVisible():
                # Only a dialog kept alive for an unfinished backup / delete gets here: reuse it.
                self.settings_dialog.update_interface_list(
                    self.get_unified_interface_list(), self._primary_interface_for_picker())
                self.settings_dialog.reset_with_config(
                    config=self.config.copy(),
                    is_startup_enabled=self.is_startup_enabled()
                )
                self.settings_dialog.show()
            else:
                self.logger.debug("Settings dialog already visible. Activating.")
                # Also update the interface list when re-activating the dialog
                self.settings_dialog.update_interface_list(
                    self.get_unified_interface_list(), self._primary_interface_for_picker())
                self.settings_dialog.raise_()
                self.settings_dialog.activateWindow()
            force_foreground(self.settings_dialog)

        except Exception as e:
            self.logger.error(f"Error showing settings: {e}", exc_info=True)
            QMessageBox.critical(self, self.i18n.ERROR_TITLE, f"Could not open settings:\n\n{str(e)}")

    def _on_settings_dialog_finished(self, _result: int = 0) -> None:
        """Save, Cancel, Esc or the title-bar X: the dialog has applied/reverted and saved its position."""
        self._release_settings_dialog()

    def _release_settings_dialog(self) -> None:
        """Destroy the closed Settings dialog - deferred (deleteLater), never inside its own handlers.
        A dialog with a history backup / delete still running stays alive, hidden, until it is done,
        so the result is still reported (the flyout for a backup, the delete's re-armed cap alerts)."""
        dialog = self.settings_dialog
        if dialog is None:
            return
        try:
            from PyQt6 import sip
            if sip.isdeleted(dialog):
                self.settings_dialog = None
                return
            if dialog.isVisible():
                return   # reopened meanwhile
            # Never from inside a nested event loop (a message box's exec, anyone's modal dialog): a
            # deleteLater posted there is processed there, possibly under a box parented to this
            # dialog (#490 review P0, heap corruption). Re-checked on the next retry.
            from PyQt6.QtCore import QThread
            nested = (QApplication.activeModalWidget() is not None
                      or QThread.currentThread().loopLevel() > 1)
            if nested or dialog.has_pending_work():
                QTimer.singleShot(constants.timeouts.SETTINGS_DESTROY_RETRY_MS, self._release_settings_dialog)
                return
            self.settings_dialog = None
            dialog.destroyed.connect(self._on_font_heavy_window_destroyed)
            dialog.deleteLater()
        except Exception as e:
            self.logger.error("Releasing the Settings dialog failed: %s", e, exc_info=True)

    def _font_heavy_window_open(self) -> bool:
        """Settings or the Monitor is (still / again) open: they may need Qt's full font database."""
        return self.settings_dialog is not None or getattr(self, "monitor_window", None) is not None

    def _on_font_heavy_window_destroyed(self, *_args) -> None:
        """Settings / the Monitor is gone: hand back the font memory it made Qt load (utils/font_release),
        on the event loop, unless the other one is still open by then."""
        from netspeedtray.utils.font_release import schedule_font_release
        schedule_font_release(self._font_heavy_window_open)



    def update_config(self, updates: Dict[str, Any], save_to_disk: bool = True) -> None:
        """Delegates to ConfigController."""
        self.config_controller.update_config(updates, save_to_disk)


    def open_monitor_window(self) -> None:
        """Open the unified Monitor window (Overview / Network / Hardware)."""
        try:
            from netspeedtray.views.monitor import MonitorWindow
            if self.monitor_window is None:
                self.monitor_window = MonitorWindow(self, self.config, self.i18n)
                self.monitor_window.window_closed.connect(self._on_monitor_window_closed)
                # If the user left it maximized, map straight to maximized - otherwise restore_window_geometry
                # sets the WindowMaximized flag but the window still maps at the normal size for one frame,
                # then expands (the "small window then grows" flash). showMaximized() skips that frame.
                if self.monitor_window.windowState() & Qt.WindowState.WindowMaximized:
                    self.monitor_window.showMaximized()
                else:
                    self.monitor_window.show()
            else:
                self.monitor_window.show()
                self.monitor_window.raise_()
                self.monitor_window.activateWindow()
            force_foreground(self.monitor_window)
        except Exception as e:
            self.logger.error(f"Error showing Monitor window: {e}", exc_info=True)

    def _on_monitor_window_closed(self) -> None:
        # Restore the widget's Z-order/visibility after the Monitor closes - via the authoritative
        # refresh, which RESPECTS fullscreen obstruction (so it won't flash the widget over a
        # fullscreen app). A second deferred pass lets the Windows focus transition settle.
        window, self.monitor_window = self.monitor_window, None
        if window is not None:
            try:   # WA_DeleteOnClose destroys it right after this close: release the fonts then
                window.destroyed.connect(self._on_font_heavy_window_destroyed)
            except Exception as e:
                self.logger.debug("Monitor destroyed hook not connected: %s", e)
        self._execute_refresh()
        QTimer.singleShot(constants.timeouts.GRAPH_CLOSE_REFRESH_DELAY_MS, self._execute_refresh)


    def check_for_updates(self, reply_to=None) -> None:
        """Manually trigger an update check (from menu). ``reply_to`` (the "running" panel, D3) takes the
        result inline instead of the message boxes: called once with ("up_to_date",), ("failed", error)
        or ("available", version, offer) and returning True when it showed it - a panel closed
        meanwhile returns False (or raises), and the usual manual reply is shown instead."""
        from netspeedtray.core.update_checker import update_check_disabled_by_policy
        if update_check_disabled_by_policy():
            # The menu item is hidden under the policy (U1); a stale menu opened just before the
            # policy landed must not arm the manual replies for a check that will never run.
            if reply_to is not None:
                reply_to("none")
            return
        if not self.update_checker and reply_to is not None:
            reply_to("failed", "")
        if self.update_checker:
            # update_available / up_to_date / check_failed are all wired ONCE at construction
            # (persistent, see _setup_timers). Do NOT connect anything here: a second
            # update_available handler showed the dialog twice (the first started the download,
            # the second raced the install/quit), and per-click SingleShot up_to_date / failed
            # connections outlived a manual check that found an update, so the next AUTOMATIC
            # check popped a surprise "up to date" / "failed" box (#508 review). The flag below
            # is what makes this result a manual one.
            self._manual_update_check = True
            self._update_reply_sink = reply_to
            self.update_checker.check_now()

    def _take_update_check_context(self) -> Tuple[bool, Optional[str]]:
        """Read-and-clear who asked for the result now arriving: (manual, automatic source)."""
        manual = bool(getattr(self, "_manual_update_check", False))
        source = getattr(self, "_update_auto_source", None)
        self._manual_update_check = False
        self._update_auto_source = None
        return manual, source

    def _on_update_check_up_to_date(self) -> None:
        manual, _source = self._take_update_check_context()
        if manual and not _deliver_update_reply(self, "up_to_date"):
            self._on_up_to_date_manual()

    def _on_update_check_failed(self, error: str = "") -> None:
        manual, _source = self._take_update_check_context()
        if manual and not _deliver_update_reply(self, "failed", error):
            self._on_check_failed_manual(error)



    def _schedule_resume_update_check(self) -> None:
        """Wake from sleep: check for updates once the network is likely back (coalesced)."""
        timer = getattr(self, "_update_resume_check_timer", None)
        if timer is not None:
            timer.start()

    def _app_is_quitting(self) -> bool:
        return bool(getattr(self, "_will_quit_app", False) or getattr(self, "_cleanup_running", False)
                    or getattr(self, "_cleanup_done", False))

    def beta_updates_turned_on(self) -> None:
        """Settings saved "Get beta versions" turned on (off -> on): look for a beta now, not up to
        24 h later at the next due check (review 2.2.3 S4). An automatic check in every other way -
        the user's toggle and both IT policies still apply, and an offer comes as the flyout."""
        self._run_automatic_update_check("beta versions turned on", skip_interval=True)

    def _run_automatic_update_check(self, reason: str, skip_interval: bool = False) -> None:
        """Periodic / after-resume update check. Silent like the startup one, and an available
        release is offered with a non-modal flyout, never a dialog (_show_pending_update_offer).
        Never runs while a prompt is open, an update is being applied, or the app is quitting;
        should_check() enforces the 24 h interval, the user's toggle and the IT policy.
        ``skip_interval`` (the beta switch just turned on): everything but the 24 h interval - the
        toggle, DisableUpdateCheck and DisableBetaUpdates still stop it."""
        try:
            checker = getattr(self, "update_checker", None)
            if checker is None or self._app_is_quitting():
                return
            if getattr(self, "_update_dialog_open", False):
                return
            updater = getattr(self, "_secure_updater", None)
            if updater is not None:
                try:
                    if updater.is_running():
                        return
                except RuntimeError:   # already deleteLater'd: nothing in flight
                    pass
            if skip_interval:
                from netspeedtray.core.update_checker import (automatic_update_checks_allowed,
                                                              beta_channel_enabled)
                if not (automatic_update_checks_allowed(self.config) and beta_channel_enabled(self.config)):
                    return
            elif not checker.should_check():
                return
            self.logger.info("Automatic update check (%s).", reason)
            if not getattr(self, "_manual_update_check", False):
                self._update_auto_source = reason
            checker.check_now()
        except Exception as e:
            self.logger.debug("Automatic update check (%s) failed to start: %s", reason, e)

    def _snooze_refused_update(self) -> None:
        """A portable update the applier refused at its pre-swap file check restarted this (old)
        version; without a hold the next automatic check re-offers that release, and a copy that
        fails the same way each time loops daily. So record the "Not now" snooze for it, counted
        from the refusal - written here, by the app's own config path (the applier never writes the
        user's config). A manual check still shows it."""
        try:
            from netspeedtray.core.update_applier import refused_update_versions
            from netspeedtray.core.update_checker import format_snooze, merge_snooze, snooze_suppresses
            refused = refused_update_versions()
            if not refused:
                return
            version, failed_at = refused[-1]
            snooze_s = constants.app.UPDATE_NOT_NOW_SNOOZE_S
            snooze = format_snooze(version, snooze_s, datetime.fromtimestamp(failed_at, timezone.utc))
            current = self.config.get("update_snooze", "")
            if not snooze_suppresses(snooze, version, snooze_s) or snooze_suppresses(current, version, snooze_s):
                return   # expired, or already held (this snooze, or a newer version's)
            merged = merge_snooze(current, snooze, snooze_s)   # other "Not now" holds keep theirs
            self.config["update_snooze"] = merged
            self.update_config({"update_snooze": merged})
            self.logger.info("Update %s was refused at its file check; not re-offering it before %s.",
                             version, snooze.rpartition("@")[2])
        except Exception as e:
            self.logger.warning("Could not snooze a refused update: %s", e)

    def _update_recently_dismissed(self, version: str) -> bool:
        """'Not now' (config ``update_snooze``, survives restarts) holds automatic offers of that
        version back for UPDATE_NOT_NOW_SNOOZE_S; a newer release is offered at once."""
        from netspeedtray.core.update_checker import snooze_suppresses
        config = getattr(self, "config", None) or {}
        return snooze_suppresses(config.get("update_snooze", ""), version,
                                 constants.app.UPDATE_NOT_NOW_SNOOZE_S)

    def _on_update_available(self, latest_version: str, release_url: str, body: str = "",
                             installer_url: str = "", portable_url: str = "",
                             prerelease: bool = False) -> None:
        """Handle update available - from a manual menu check (the dialog) or an automatic one (the
        5 s startup check, the periodic tick, after a resume: a non-modal flyout that opens the
        dialog only when clicked). One persistent handler for all; see check_for_updates."""
        manual, _source = self._take_update_check_context()
        if getattr(self, "_update_dialog_open", False) or self._app_is_quitting():
            if manual:
                _deliver_update_reply(self, "none")   # an inline asker goes back to its idle state
            if getattr(self, "_update_dialog_open", False):
                self.logger.info("Update %s found while an update prompt is open; not stacking another.",
                                 latest_version)
            return
        from netspeedtray.core.update_checker import offer_allowed
        if not offer_allowed(getattr(self, "config", None) or {}, latest_version, prerelease):
            # Backstop (2.3 C9): the checker already refuses a prerelease to anyone not opted in to
            # beta versions; nothing may reach the flyout, the panel or the dialog around it.
            self.logger.info("Update %s is a prerelease and beta versions are off; not offering it.",
                             latest_version)
            if manual and not _deliver_update_reply(self, "up_to_date"):
                self._on_up_to_date_manual()
            return
        # The 6th field is GitHub's prerelease flag: every later gate and the "Beta" label use it.
        offer = (latest_version, release_url, body, installer_url, portable_url, bool(prerelease))
        if manual:
            if not _deliver_update_reply(self, "available", latest_version, offer):
                self._show_update_dialog(*offer)
            return
        if self._update_recently_dismissed(latest_version):
            self.logger.info("Update %s was answered 'Not now' recently; not re-offering yet.",
                             latest_version)
            return
        self._pending_update_offer = offer
        self._show_pending_update_offer()

    def _update_offer_blocked(self) -> bool:
        """A fullscreen app, someone's modal dialog, a nested event loop, or nobody at the screen
        (locked, screen saver, idle - the shell's notification state): not now, retry later."""
        handler = getattr(self, "system_event_handler", None)
        if handler is not None and handler.is_fullscreen_active():
            return True
        latch = getattr(self, "_fs_latch", None)
        if isinstance(latch, FullscreenLatch) and latch.covered:
            return True   # the widget's own fullscreen decision (#503) can lag the poll's on exit
        from netspeedtray.utils.user_presence import notice_would_go_unseen
        if notice_would_go_unseen(constants.app.UPDATE_OFFER_MAX_IDLE_S):
            return True
        from PyQt6.QtCore import QThread
        return (QApplication.activeModalWidget() is not None
                or QThread.currentThread().loopLevel() > 1)

    def _connection_card_blocked(self) -> bool:
        """The portable connection card's app-side "not now": a fullscreen app (the widget's check and
        its latch), a modal dialog of ours or a nested event loop. The shell's own states (D3D
        fullscreen, presentation, quiet time) are the card's quiet probe (conn_alert_card.windows_quiet_mode).
        NOT idle / locked: an away user's card is held by the card itself (conn_alert_card.user_away),
        never refused - the update offer's gate would drop it."""
        handler = getattr(self, "system_event_handler", None)
        if handler is not None and handler.is_fullscreen_active():
            return True
        latch = getattr(self, "_fs_latch", None)
        if isinstance(latch, FullscreenLatch) and latch.covered:
            return True
        from PyQt6.QtCore import QThread
        return (QApplication.activeModalWidget() is not None
                or QThread.currentThread().loopLevel() > 1)

    def _show_pending_update_offer(self) -> None:
        """Show the waiting automatic offer as a flyout - takes no focus, auto-dismisses - or retry
        later while _update_offer_blocked(). Replaces an earlier update flyout, never stacks."""
        offer = getattr(self, "_pending_update_offer", None)
        if offer is None:
            return
        if self._app_is_quitting() or getattr(self, "_update_dialog_open", False):
            self._pending_update_offer = None
            return
        try:
            # The offer may have waited (fullscreen, idle) past the user turning automatic checks
            # off, or IT pushing the policy: then it is dropped, not shown. The checker's own gate.
            from netspeedtray.core.update_checker import (automatic_update_checks_allowed, offer_allowed,
                                                          offer_is_prerelease)
            if not automatic_update_checks_allowed(getattr(self, "config", None) or {}):
                self._pending_update_offer = None
                self.logger.info("Update %s not offered: automatic update checks are now off.", offer[0])
                return
            if not offer_allowed(getattr(self, "config", None) or {}, offer[0], offer_is_prerelease(offer)):
                # A beta found while opted in, then "Get beta versions" was turned off (or IT pushed
                # DisableBetaUpdates) while the offer waited: dropped, never shown.
                self._pending_update_offer = None
                self.logger.info("Update %s not offered: beta versions are now off.", offer[0])
                return
            if self._update_offer_blocked():
                timer = getattr(self, "_update_offer_retry_timer", None)
                if timer is not None:
                    timer.start()
                else:
                    self._pending_update_offer = None   # no retry possible; the next due check re-offers
                return
            self._pending_update_offer = None
            from netspeedtray.views.flyout import Flyout
            from PyQt6 import sip
            previous = getattr(self, "_update_flyout", None)
            if previous is not None and not sip.isdeleted(previous):
                previous.close()   # Qt-owned and self-deleting: replace it, never stack two
            latest = offer[0].lstrip("vV")
            # Existing, already-translated strings: no new locale keys. A prerelease offer (only ever
            # reached with "Get beta versions" on) says "Beta" in the title, the running panel's badge.
            title = self.i18n.UPDATE_AVAILABLE_TITLE
            if offer_is_prerelease(offer):
                title = f"{title} · {getattr(self.i18n, 'RUNNING_PANEL_BETA', 'Beta')}"
            flyout = Flyout(title,
                            self.i18n.UPDATE_AVAILABLE_TEXT.format(current=constants.app.VERSION,
                                                                   latest=latest),
                            action_text=self.i18n.WELCOME_2_0_WHATS_NEW_BUTTON,
                            auto_dismiss_ms=constants.app.UPDATE_FLYOUT_DISMISS_MS)
            # Deferred: the flyout closes (and deletes itself) right after action_clicked returns -
            # the dialog's nested event loop must not run inside its button's click handler.
            flyout.action_clicked.connect(
                lambda o=offer: QTimer.singleShot(0, lambda: self._open_update_dialog_from_offer(o)))
            self._update_flyout = flyout
            geo = self.frameGeometry()
            flyout.show_at(QPoint(geo.left(), geo.top()))
            _startup_notices_yield(self, flyout)
            self.logger.info("Update %s offered (flyout).", latest)
        except Exception as e:
            self.logger.error("Error offering the update: %s", e, exc_info=True)

    def _open_update_dialog_from_offer(self, offer: tuple) -> None:
        """The user clicked the update flyout: now the dialog (Download / Skip / Not now)."""
        if self._app_is_quitting() or getattr(self, "_update_dialog_open", False):
            return
        self._show_update_dialog(*offer)

    def _on_up_to_date_manual(self) -> None:
        """Show up-to-date message for manual check."""
        foreground_next_window()   # the user asked: the reply comes to the front (#648)
        QMessageBox.information(
            None, self.i18n.UPDATE_UP_TO_DATE_TITLE,
            self.i18n.UPDATE_UP_TO_DATE_TEXT.format(current=constants.app.VERSION)
        )

    def _on_check_failed_manual(self, error: str) -> None:
        """Show error message for manual check."""
        foreground_next_window()   # the user asked: the reply comes to the front (#648)
        QMessageBox.warning(self, self.i18n.UPDATE_CHECK_TITLE, self.i18n.UPDATE_CHECK_FAILED_TEXT)

    def _show_update_dialog(self, latest_version: str, release_url: str, body: str = "",
                            installer_url: str = "", portable_url: str = "",
                            prerelease: bool = False) -> None:
        """Show the update-available dialog: version delta + inert release notes,
        with Download / Skip / Not Now. A prerelease (beta channel, 2.3 C9) is marked "Beta" with a
        link to its release page - and is never shown at all unless beta versions are on NOW."""
        from netspeedtray.core.update_checker import is_prerelease_release, offer_allowed
        if not offer_allowed(getattr(self, "config", None) or {}, latest_version, prerelease):
            self.logger.info("Update %s not shown: a prerelease, and beta versions are off.", latest_version)
            return
        from netspeedtray.views.update_dialog import UpdateDialog
        latest = latest_version.lstrip("vV")
        dlg = UpdateDialog(self.i18n, constants.app.VERSION, latest, body, parent=self,
                           prerelease=is_prerelease_release(latest, prerelease), release_url=release_url)
        # This dialog answers any automatic offer still waiting out a fullscreen app / an idle
        # desk (#508 review): left queued, its retry re-offered the release a minute after the user
        # chose "Not now" here, or while the download they just started was running.
        self._pending_update_offer = None
        self._update_dialog_open = True
        foreground_next_window()   # always a user's click (manual check / the offer flyout), #648
        try:
            dlg.exec()   # nested event loop: timers still fire, hence the open flag
        finally:
            self._update_dialog_open = False

        if dlg.action == UpdateDialog.ACTION_DISMISS:
            # Snoozes automatic offers of this version (UPDATE_NOT_NOW_SNOOZE_S), across restarts.
            # Added to the other "Not now" holds, never replacing them (each keeps its own window).
            from netspeedtray.core.update_checker import format_snooze, merge_snooze
            snooze = merge_snooze(getattr(self, "config", {}).get("update_snooze", ""),
                                  format_snooze(latest, constants.app.UPDATE_NOT_NOW_SNOOZE_S),
                                  constants.app.UPDATE_NOT_NOW_SNOOZE_S)
            try:
                self.config["update_snooze"] = snooze
                self.update_config({"update_snooze": snooze})
            except Exception as e:
                self.logger.warning("Could not save the update snooze: %s", e)
        if dlg.action == UpdateDialog.ACTION_DOWNLOAD and not offer_allowed(
                getattr(self, "config", None) or {}, latest_version, prerelease):
            # The switch went off (or IT pushed DisableBetaUpdates) while the dialog was open.
            self.logger.info("Update %s not downloaded: a prerelease, and beta versions are now off.",
                             latest_version)
        elif dlg.action == UpdateDialog.ACTION_DOWNLOAD:
            self._start_secure_update(installer_url, release_url,
                                      portable_url=portable_url, latest_version=latest)
        elif dlg.action == UpdateDialog.ACTION_SKIP:
            self.config["skipped_version"] = latest
            self.update_config({"skipped_version": latest})

    def _start_secure_update(self, installer_url: str, release_url: str,
                             *, portable_url: str = "", latest_version: str = "") -> None:
        """
        One-click update: download the signed installer, verify it (Authenticode +
        SignPath pin), and run it. Any failure falls back to opening the release page
        in the browser (the old behavior), so the worst case is never worse than before.

        On the portable build (detected via the packaged marker file) the installer can't update the
        unzipped folder in place, so this runs the guided portable flow instead: download + verify the
        portable ZIP and stage it for the user to copy over (#195).
        """
        try:
            from netspeedtray.core.update_installer import SecureUpdater
            from netspeedtray.utils.helpers import is_portable_install
            # In-flight guard: don't start a second download over a running one.
            existing = getattr(self, "_secure_updater", None)
            if existing is not None and existing.is_running():
                return
            portable = is_portable_install()
            # Parented to self (not GC'd); it self-destructs via deleteLater when done.
            self._secure_updater = SecureUpdater(
                self, installer_url, release_url, self.i18n,
                portable=portable, portable_url=portable_url, latest_version=latest_version)
            self._secure_updater.launching.connect(self._quit_for_update)
            self._secure_updater.start()
        except Exception as e:
            self.logger.error(f"Secure update failed to start: {e}", exc_info=True)
            try:
                from netspeedtray.utils.helpers import open_external
                open_external(release_url)
            except Exception:
                pass

    def _quit_for_update(self) -> None:
        """The verified installer was launched; quit so it can replace our files."""
        self.logger.info("Verified installer launched; quitting for update.")
        self._will_quit_app = True
        QApplication.instance().quit()

    def show_support_dialog(self) -> None:
        """Show the support/donate dialog - a Win11-styled custom dialog (replaces the old QMessageBox)."""
        try:
            from netspeedtray.views.support_dialog import SupportDialog
            foreground_next_window()   # the click was ours: the dialog comes to the front (#648)
            SupportDialog(self.i18n, self, app_icon=self.windowIcon()).exec()
        except Exception as e:
            self.logger.error("Error showing support dialog: %s", e, exc_info=True)

    def _on_lhm_not_detected(self) -> None:
        """
        Temps/power are enabled but no sensor source was found: the two-step temperature setup
        (install LibreHardwareMonitor, turn on its web server; clear that the app never runs as admin).
        With LHM already running but its web server off (D6), it opens at step 2. Its "Get
        LibreHardwareMonitor" link opens the browser itself.

        Combined review C11: shown on its own at most ONCE ever - showing it uses it up
        (``temp_onboarding_dismissed``), however it is closed, so no "Don't remind me again" box -
        and only through the startup cards' gates (``_temp_setup_blocked_reason``: the sign-in rush, a
        fullscreen app / modal dialog / nobody at the screen, Settings open, another card or the
        "running" panel up, and one one-time moment per session). Blocked, it retries every
        STARTUP_NOTICE_RETRY_MS this session (another moment taken: next launch). After that only
        Settings > Hardware's link opens it.

        Off by policy: ``DisableTips`` (DEPLOYING.md), re-read here and on every retry, drops it for the
        session without using it up or retrying - lifted later, it can show from the next launch (the
        monitor thread asks once per session) while still needed.
        Settings > Hardware's link opens it regardless (the user asked).
        """
        try:
            if self.config.get("temp_onboarding_dismissed", False):
                return
            quitting = getattr(self, "_app_is_quitting", None)
            if callable(quitting) and quitting():
                return
            # It may have waited behind the gates: still wanted, and still no sensor? Else dropped
            # for this session, its one showing NOT used up (C11 follow-up).
            if not NetworkSpeedWidget._temp_setup_still_needed(self):
                self.logger.info("Temperature setup dropped: temperatures are off or a sensor reads now.")
                return
            from netspeedtray.core import startup_notices as notice_logic
            if notice_logic.tips_disabled_by_policy():
                self.logger.info("Temperature setup dropped: turned off by policy (DisableTips).")
                return
            reason = NetworkSpeedWidget._temp_setup_blocked_reason(self)
            if reason:
                self.logger.info("Temperature setup owed, not now: %s.", reason)
                from netspeedtray.views.widget.startup_notices import moment_taken
                if moment_taken(self) is None:
                    QTimer.singleShot(constants.app.STARTUP_NOTICE_RETRY_MS, self._on_lhm_not_detected)
                return
            from netspeedtray.views.temp_onboarding_dialog import TempOnboardingDialog
            from netspeedtray.views.widget.startup_notices import MOMENT_TEMP_SETUP, take_moment
            # The port the user configured for LHM (Settings > Hardware), as step 2 names it.
            lhm_port = getattr(self.monitor_thread, "lhm_port", constants.lhm.HTTP_PORT)
            server_off = getattr(self.monitor_thread, "lhm_status", None) == constants.lhm.STATUS_SERVER_OFF
            mt = self.monitor_thread
            dlg = TempOnboardingDialog(self.i18n, self, lhm_port=lhm_port, focus_step=2 if server_off else 1,
                                       show_remind=False,
                                       status_provider=lambda: getattr(mt, "lhm_status", None))
            # Used up the moment it shows (a crash or a quit while it is open never brings it back).
            self.update_config({"temp_onboarding_dismissed": True})
            take_moment(self, MOMENT_TEMP_SETUP)
            self.logger.info("Temperature setup shown (once, ever).")
            try:
                dlg.exec()
            finally:
                dlg.deleteLater()   # C10: parented to the widget - never kept until quit
        except Exception as e:
            self.logger.error("Error showing temperature onboarding: %s", e, exc_info=True)

    def _temp_setup_still_needed(self) -> bool:
        """What made the monitor thread ask (StatsMonitorThread._update_lhm_notice) still holds:
        temperatures or power are on, for a CPU / GPU the user monitors, and LibreHardwareMonitor is
        not connected (``monitor_thread.lhm_status``)."""
        from netspeedtray.core.monitor_thread import hardware_collection_gates
        cfg = getattr(self, "config", None) or {}
        if not (cfg.get("show_hardware_temps", False) or cfg.get("show_hardware_power", False)):
            return False
        try:
            cpu, gpu = hardware_collection_gates(cfg, False)
        except Exception:
            cpu = gpu = True
        if not (cpu or gpu):
            return False
        status = getattr(getattr(self, "monitor_thread", None), "lhm_status", None)
        return status != constants.lhm.STATUS_OK

    def _temp_setup_blocked_reason(self) -> Optional[str]:
        """Why the automatic temperature setup may not show now (the startup cards' gates), or None.
        Tolerant of a stand-in widget: an attribute it lacks blocks nothing."""
        from netspeedtray.views.widget import startup_notices as sn
        since = sn._seconds_since_sign_in()
        if since is not None and 0 <= since < constants.app.SIGN_IN_DUPLICATE_WINDOW_S:
            return "the sign-in rush"
        blocked = getattr(self, "_update_offer_blocked", None)
        try:
            if callable(blocked) and blocked():
                return "fullscreen app, modal dialog, or nobody at the screen"
        except Exception:
            pass
        for name, why in (("settings_dialog", "Settings is open"), ("_update_flyout", "another card is up"),
                          ("_notice_flyout", "another card is up"), ("_usage_alert_flyout", "another card is up"),
                          ("_running_panel", "the running panel is open")):
            obj = getattr(self, name, None)
            try:
                if sn._alive(obj) and obj.isVisible():
                    return why
            except Exception:
                continue
        return sn.one_time_moment_blocked(self, sn.MOMENT_TEMP_SETUP)

    @staticmethod
    def _widgets_text_within(rect, content, side: bool):
        """The #200 probe's ``rect`` narrowed to the layout probe's weather icon + text (``content``),
        the extent the placement keeps clear of: the #200 probe unions every descendant of the button,
        its full-size container too, so it reaches the button's padding (2.2.1 live: 1538..1674 against
        text at 1541..1644). The layout answer may only NARROW the fresh rect, never move it: on the
        primary bar its slot never ages and nothing re-probes it with hiding off, so after a re-layout
        (left-aligned -> centred) it can describe a button that is no longer there - the TaskbarInfo
        builder prefers the #200 rect over an aged primary box for the same reason (#473 review). So:
        the overlap of the two on the bar's long axis (x, or y on a side bar), else ``rect`` as is."""
        from netspeedtray.utils.taskbar_utils import valid_rect
        rect = valid_rect(rect)
        content = valid_rect(content)
        if rect is None or content is None:
            return rect
        lo, hi = (1, 3) if side else (0, 2)
        start, end = max(rect[lo], content[lo]), min(rect[hi], content[hi])
        if end <= start:
            return rect
        narrowed = list(rect)
        narrowed[lo], narrowed[hi] = start, end
        return tuple(narrowed)

    def _maybe_nudge_widgets_overlap(self, taskbar_info) -> None:
        """One-time heads-up (#200): if the widget currently overlaps the Win11 Widgets/weather panel's
        visible content, tell the user once that they can drag the widget wherever they like and it's
        remembered. A dragged widget is never auto-moved off it - the user may want it right where it
        is. (Since rc.3 the DEFAULT spot steps left of a Widgets button beside the tray - its box keeps
        one width across weather texts - so on a top/bottom bar this fires only for drags: a spot the
        app chose itself, the full-bar fallback by the tray included, never shows it.) Fires at most
        once, ever (session flag + persisted config flag)."""
        try:
            if self._widgets_nudge_shown or self.config.get("widgets_overlap_nudge_shown", False):
                # Nothing else needs the #200 probe once its nudge has been shown - except the
                # left-anchor pin: its anchor is the Widgets/weather button's right edge when one
                # is there, and it reads the probe's rect (the layout probe's extent ages off the
                # primary), so with the pin on the probe stays alive even after the nudge.
                from netspeedtray.utils.taskbar_utils import set_widgets_probe_enabled
                set_widgets_probe_enabled(bool(self.config.get("pin_left_edge", False)))
                return
            from netspeedtray.utils import taskbar_utils as tbu
            widgets_rect = getattr(taskbar_info, "widgets_rect", None)
            hwnd = int(getattr(taskbar_info, "hwnd", 0) or 0)
            # The #200 probe's own rect (fresh, 30 s) may be narrowed to the weather text below.
            narrow_to_text = bool(widgets_rect) and bool(hwnd)
            if not widgets_rect and getattr(taskbar_info, "is_primary", True) is False:
                # A secondary bar: the #200 probe is primary-only, so read that bar's own Widgets box
                # from the per-HWND layout cache (#373) - its visible content (what widgets_rect is on
                # the primary), else the full box. widgets_extent is None when the cached layout is
                # another dock's or Widgets is off, so the content is only trusted alongside it.
                extent = getattr(taskbar_info, "widgets_extent", None)
                if extent:
                    widgets_rect = (tbu.taskbar_layout_widgets_content(hwnd) if hwnd else None) or extent
            if not widgets_rect:
                return
            dpi = getattr(taskbar_info, "dpi_scale", 1.0) or 1.0
            try:   # the scale the widget was placed with (#695)
                placed = self.position_manager.placement_scale(taskbar_info)
                if isinstance(placed, (int, float)) and not isinstance(placed, bool) and placed > 0:
                    dpi = float(placed)
            except Exception:
                pass
            # Physical rects convert around the screen's Qt origin (#473): (0, 0) on the primary.
            x_origin, y_origin = tbu.screen_origin(taskbar_info)
            try:
                edge = taskbar_info.get_edge_position()
            except Exception:
                edge = None
            side = edge in (constants.TaskbarEdge.LEFT, constants.TaskbarEdge.RIGHT)
            if narrow_to_text:
                widgets_rect = NetworkSpeedWidget._widgets_text_within(
                    widgets_rect, tbu.taskbar_layout_widgets_content(hwnd), side)
            if side:
                # A side bar: the widget and the Widgets button both span the bar's width, so only
                # their y-extents can tell an overlap apart (comparing x always "overlapped").
                overlaps = tbu.rect_overlaps_y(self.y(), self.y() + self.height(), widgets_rect, dpi,
                                               origin=y_origin)
            else:
                from netspeedtray.core.position_manager import user_placed_horizontal_offset
                if not user_placed_horizontal_offset(self.config):
                    # A spot the app chose, never the user - the notice is about dragging it. The
                    # default spot keeps clear of the button by construction (rc.3); an overlap seen
                    # there is the #200 probe and the layout probe disagreeing for a moment while the
                    # bar re-lays (rc.3 VM: a tray icon appearing slid the button under the widget for
                    # one probe). The full-bar fallback's tray spot (the #24 yield's retreat, hiding on
                    # or off - #463/#522) is taken only when it clears the weather text (#466), yet it
                    # always overlaps the button's box: the app moved it there on purpose (2.2.1 live).
                    # Neither is a reason for a one-time, never-again notice.
                    return
                overlaps = tbu.rect_overlaps_x(self.x(), self.x() + self.width(), widgets_rect, dpi,
                                               origin=x_origin)
            if not overlaps:
                return
            # Latch immediately so a re-entrant refresh (or the deferred call below) can't double-fire.
            self._widgets_nudge_shown = True
            self.update_config({"widgets_overlap_nudge_shown": True})
            from netspeedtray.utils.taskbar_utils import set_widgets_probe_enabled
            # The nudge's job is done - but the left-anchor pin's anchor is the Widgets button's
            # right edge when one is there, so with the pin on the probe stays alive (the latch
            # path above keeps it that way on every later refresh).
            set_widgets_probe_enabled(bool(self.config.get("pin_left_edge", False)))
            title = getattr(self.i18n, "WIDGETS_OVERLAP_NUDGE_TITLE", "NetSpeedTray overlaps the Widgets panel")
            body = getattr(
                self.i18n, "WIDGETS_OVERLAP_NUDGE_BODY",
                "NetSpeedTray is sitting over the Windows Widgets/weather panel on your taskbar. You can "
                "drag it anywhere you like - it'll remember the spot. (This message won't show again.)")
            # Defer out of the refresh tick so the modal doesn't run inside the timer callstack.
            QTimer.singleShot(0, lambda: QMessageBox.information(self, title, body))
        except Exception as e:
            self.logger.debug("widgets-overlap nudge check failed: %s", e)


    # update_config (redundant definition) removed


    def set_app_version(self, version: str) -> None:
        self.app_version = version
        self.logger.debug(f"Application version set to: {version}")


    def update_position(self) -> None:
        """
        The single, authoritative method to reposition the widget based on its current state.
        """
        self.logger.debug("Authoritative request to update widget position.")
        self._refresh_cached_layout_mode()
        if self.position_manager:
            try:
                taskbar_info = get_taskbar_info(preferred_screen_name=self.config.get("preferred_monitor"))
                # A taskbar that changed thickness or edge needs a re-SIZE, not just a move (#322).
                # The resize ends in update_position() itself, so the move is already done.
                if self._resize_if_dock_changed(taskbar_info):
                    return
                self.position_manager.update_position(fresh_taskbar_info=taskbar_info)
            except Exception as e:
                self.logger.error(f"Error during position update: {e}", exc_info=True)

    def _resize_if_dock_changed(self, taskbar_info) -> bool:
        """Re-run the layout sizing when the taskbar's dock geometry changed since last seen (#322).

        The widget is sized once at startup to the taskbar strip; a live switch of Win11's native
        taskbar size (Default 48 px <-> Small 32 px) or edge only fired a reposition, so the widget kept
        its old height and hung off a thinner bar. Cheap tuple compare on every taskbar change; a plain
        move (same signature) resizes nothing. ``_dock_sig_seen`` is recorded by
        ``resize_widget_for_font`` from the taskbar it actually sized against - the same preferred-monitor
        taskbar read here - and is None when that was a fallback taskbar (Explorer not ready at logon)
        or a free-float, so the first real taskbar after either re-sizes. No loop: the resize's own
        update_position() sees the signature it just recorded. Returns True if it resized.
        """
        try:
            if self.position_manager is not None and self.position_manager.is_free_float_active():
                return False   # a free-floating widget isn't sized to a taskbar (#188)
            sig = dock_signature(taskbar_info)
            if sig is None:
                return False   # fallback taskbar now
            qt_scale = widget_qt_scale(self)
            if sig == self._dock_sig_seen:
                # Same dock - but a live display-scale change reaches the OS (the signature) and Qt (the
                # widget's own device pixel ratio, which the font metrics follow) at different moments: a
                # re-size run in between measured the text at the old scale (rc.2 live run: 87 px wide
                # at 100% after 100 -> 150 -> 100, a fresh start is 85). Re-size once Qt catches up.
                seen = getattr(self, "_qt_scale_seen", None)
                if qt_scale is None or seen is None or abs(qt_scale - seen) < 1e-3:
                    return False   # nothing changed
                self._qt_scale_seen = qt_scale   # a failed resize can't retry every tick
                self.logger.info("Display scale for the widget changed %s -> %s; re-sizing the widget.",
                                 seen, qt_scale)
                self.layout_manager.resize_widget_for_font()   # ends with update_position()
                return True
            prev, self._dock_sig_seen = self._dock_sig_seen, sig   # a failed resize can't retry every tick
            self.logger.info("Taskbar dock geometry changed %s -> %s; re-sizing the widget.", prev, sig)
            self.layout_manager.resize_widget_for_font()   # ends with update_position()
            return True
        except Exception as e:
            self.logger.error(f"Error checking taskbar dock geometry: {e}", exc_info=True)
            return False


    def _refresh_cached_layout_mode(self) -> None:
        """Update the cached paint ``layout_mode`` from the current taskbar edge.

        Naming follows the taskbar's *orientation*: a TOP/BOTTOM taskbar is 'horizontal', a LEFT/RIGHT
        taskbar is 'vertical'. This is the value passed to ``render_widget(layout_mode=...)`` and must
        match what ``PreviewWidget`` uses for the same scenario (it renders a horizontal taskbar strip,
        so it passes 'horizontal') - otherwise the live widget and the Settings/Overview preview of the
        same config diverge. In particular the side-by-side right-align probe only fires for 'horizontal'
        (the over-reserved, right-anchored-to-the-tray case); a side taskbar is docked differently and is
        left as-is. (Beyond the right-align decision and the live/preview parity, 'vertical' only stacks
        the side_by_side segments top-to-bottom, since a side taskbar has no room for them in a row.)
        """
        try:
            # A free-floating widget on a taskbar-less display has no taskbar edge; render it as a
            # compact horizontal readout (#188).
            from netspeedtray.utils.taskbar_utils import get_free_float_screen
            if self.config.get("free_float", True) and \
                    get_free_float_screen(self.config.get("preferred_monitor")) is not None:
                self._cached_layout_mode = 'horizontal'
                return
            # The widget's OWN taskbar (preferred monitor, #72) - the one it is sized and positioned
            # against. A bare get_taskbar_info() read the primary's edge, wrong for a preferred bar
            # on another edge (#229 design §3.7).
            taskbar_info = get_taskbar_info(preferred_screen_name=self.config.get("preferred_monitor"))
            self._cached_layout_mode = self._layout_mode_for_edge(taskbar_info.get_edge_position())
        except Exception:
            pass  # Keep previous cached value

    @staticmethod
    def _layout_mode_for_edge(edge) -> str:
        """Map a taskbar edge to the paint ``layout_mode`` - 'vertical' for a side (LEFT/RIGHT) taskbar,
        'horizontal' for TOP/BOTTOM. See ``_refresh_cached_layout_mode`` for why this drives the
        side-by-side right-align and live/preview parity."""
        return 'vertical' if edge in (
            constants.TaskbarEdge.LEFT, constants.TaskbarEdge.RIGHT
        ) else 'horizontal'

    def is_startup_enabled(self, force_check: bool = False) -> bool:
        """Checks if startup is enabled via StartupManager."""
        return self.startup_manager.is_startup_enabled(force_check)


    def toggle_startup(self, enable: bool) -> None:
        """Toggles startup via StartupManager."""
        try:
            self.startup_manager.toggle_startup(enable)
            self.config['start_with_windows'] = enable
            self.update_config({'start_with_windows': enable})
            self.logger.info(f"Application startup successfully {'enabled' if enable else 'disabled'}.")
        except Exception as e:
            self.logger.error(f"Failed to {'enable' if enable else 'disable'} startup: {e}", exc_info=True)
            QMessageBox.warning(
                self,
                "Startup Error",
                f"Could not {'enable' if enable else 'disable'} automatic startup.\n\n{e}"
            )


    def _synchronize_startup_task(self) -> None:
        """Synchronizes startup state using StartupManager."""
        should_be_enabled = self.config.get("start_with_windows", constants.config.defaults.DEFAULT_START_WITH_WINDOWS)
        self.startup_manager.synchronize_startup_task(should_be_enabled)


    def update_retention_period(self, days: int) -> None:
        """
        Public method called by child windows (like GraphWindow) to update
        the data retention period and trigger the necessary backend logic.
        
        Args:
            days: The new retention period in days.
        """
        self.logger.info("Request received to update data retention period to %d days.", days)
        if not self.widget_state:
            self.logger.error("Cannot update retention period: WidgetState is not available.")
            return
        
        # 1. Update the in-memory config dictionary.
        self.config["keep_data"] = days
        
        # 2. Persist the change immediately to the config file.
        self.update_config(self.config)
        
        # 3. Notify the WidgetState, which will trigger the grace period logic.
        self.widget_state.update_retention_period()

    def get_unified_interface_list(self) -> List[str]:
        """
        Returns a comprehensive, sorted list of network interfaces by combining
        currently active interfaces with all interfaces found in the history database.
        This serves as the single source of truth for all UI elements.
        """
        if not self.controller or not self.widget_state:
            self.logger.warning("Cannot get unified interface list: core components not initialized.")
            return []
        
        try:
            # Call the controller directly, as it is the true source of the live list.
            live_interfaces = set(self.controller.get_available_interfaces())
            
            # Get interfaces from the database history
            historical_interfaces = set(self.widget_state.get_distinct_interfaces())
            
            # Combine them, which automatically handles duplicates, then sort for a consistent UI.
            unified_list = sorted(list(live_interfaces.union(historical_interfaces)))
            
            self.logger.debug(f"Unified interface list created with {len(unified_list)} items.")
            return unified_list
        except Exception as e:
            self.logger.error(f"Error creating unified interface list: {e}", exc_info=True)
            return [] # Return an empty list on error
        

    def _primary_interface_for_picker(self) -> Optional[str]:
        """The routing interface, marked "Active connection" in the Settings picker. None if the
        controller isn't up or there is no route."""
        if not self.controller:
            return None
        try:
            return self.controller.current_primary_interface()
        except Exception as e:
            self.logger.debug("Primary interface lookup for the picker failed: %s", e)
            return None

    def get_active_interfaces(self) -> List[str]:
        """
        Provides a passthrough to the controller's method for getting a list
        of currently active network interfaces.
        """
        if self.controller:
            return self.controller.get_active_interfaces()
        return []


    def _capture_position_config(self) -> None:
        """Put the widget's current spot into self.config (not saved here).

        Persist the absolute spot when it's actively floating (Free Move or #188 free-float). Only CLEAR
        the saved coords when the widget is genuinely docked - i.e. BOTH free_move and free_float are
        OFF in config. Crucially we do NOT clear just because the free-float display is currently
        absent (asleep/unplugged): is_floating() is runtime state, so gating the clear on it would wipe
        a user's dragged spot every time the accessory panel sleeps. (config_controller clears on an
        explicit switch to docked.) (#188)"""
        if self.position_manager and self.position_manager.is_floating():
            pos = self.pos()
            self.update_config({"position_x": pos.x(), "position_y": pos.y()}, save_to_disk=False)
        elif not self.config.get("free_move", False) and not self.config.get("free_float", True):
            self.update_config({"position_x": None, "position_y": None}, save_to_disk=False)
        # else: free-float-capable but the display is temporarily absent -> keep the saved spot.

    def _save_session_essentials(self, reason: str) -> None:
        """The saves that must survive a logoff/shutdown, inside Windows' ~5 s WM_ENDSESSION budget:
        the widget position + config (an atomic file write) first, then the odometer tail and the
        last history batch, waited for at most _SESSION_END_DB_WAIT_S. Nothing here stops a thread or
        waits DB_SHUTDOWN_WAIT_MS; the database thread keeps draining best-effort until the process
        ends. Each step is guarded, so a failing one never skips the next."""
        self.logger.info("Windows session ending (%s): saving settings and the usage counter.", reason)
        # Sign-out blocks the GUI thread on purpose (these saves, Windows' own end-session dance): not
        # a stall to log or dump (#218). A cancelled logoff heals after GUI_STALL_SUSPEND_HOLD_SEC.
        watch = getattr(self, "_stall_watch", None)
        if watch is not None:
            try:
                watch.suspend()
            except Exception:
                pass

        def _odometer() -> None:
            if getattr(self, "widget_state", None):
                self.widget_state.persist_essentials(timeout=_SESSION_END_DB_WAIT_S)

        for name, fn in (
            ("position config", self._capture_position_config),
            ("config save", lambda: self.config_manager.save(self.config)),
            ("odometer + history", _odometer),
        ):
            try:
                fn()
            except Exception as e:
                self.logger.error("Session-end step '%s' failed: %s", name, e, exc_info=True)

    def cleanup(self, save_config: bool = True) -> None:
        """Performs necessary cleanup and a single, final save of the configuration.

        ``save_config=False`` (after a failed startup) stops everything the same way but writes
        nothing to the config file.

        Runs once. An exit reaches it twice - closeEvent calls it, then app.quit() fires aboutToQuit,
        which is connected here too - and a second pass would repeat the bounded waits (latency probe,
        and the database thread's DB_SHUTDOWN_WAIT_MS when a migration outlived the first one),
        doubling a slow quit past the installer's --shutdown timeout. The done-flag is set only after
        every step has had its turn; the running-flag stops a re-entrant call meanwhile.

        Every step runs in its own guard (log and continue), so one failing teardown - an event hook
        that will not unhook, a thread that raises on stop - can never skip the history flush or the
        final config save that come after it.
        """
        if getattr(self, "_cleanup_done", False) or getattr(self, "_cleanup_running", False):
            return
        self._cleanup_running = True
        self.logger.debug("Performing widget cleanup...")
        failed: List[str] = []

        def _stall_watch() -> None:
            # First: disarm the stall watchdog (#218) - the bounded waits below are expected, not
            # stalls, and must not dump stacks into the crash log.
            watch = getattr(self, "_stall_watch", None)
            if watch is not None:
                watch.stop()

        def _connection_alerts() -> None:
            # C1a: every winrt toast object released while Qt and COM are alive (a toast object
            # outliving app.exec() crashed the frozen exe on exit - spike). Also on aboutToQuit.
            alerts = getattr(self, "connection_alerts", None)
            if alerts is not None:
                alerts.shutdown()

        def _running_panel() -> None:
            # Integration (2.2.2): second - after the stall watch (#218 wants it disarmed first),
            # before the mirrors (D3: the panel is never left open past quit).
            NetworkSpeedWidget.close_running_panel(self)

        def _mirrors() -> None:
            # "Show on all taskbars" (#229): close every mirror while the data they paint still exists.
            mgr = getattr(self, "_mirrors", None)
            if mgr is not None:
                self._mirrors = None
                mgr.shutdown()

        def _hover_card() -> None:
            # Tear down the hover usage card + its armed timer first, before the data layer
            # (widget_state / monitor thread) goes away - otherwise a pending 350ms singleShot
            # could fire _show_usage_hover_card into half-torn-down state, or leave an orphan
            # card window during shutdown.
            self._hover_card_timer.stop()
            self._hide_usage_hover_card()

        def _event_hooks() -> None:
            # self.foreground_hook is likely legacy, but keeping the check is harmless
            if getattr(self, 'system_event_handler', None):
                self.system_event_handler.stop()
            elif getattr(self, 'foreground_hook', None):
                self.foreground_hook.stop()
            self._stop_autohide_hook()

        def _position_manager() -> None:
            if getattr(self, 'position_manager', None):
                self.position_manager.stop_monitoring()
                self.position_manager.stop_side_watcher()
                self.position_manager.stop_app_overlap()

        def _state_watcher() -> None:
            timer = getattr(self, '_state_watcher_timer', None)
            if timer is not None and timer.isActive():
                timer.stop()

        def _monitor_thread() -> None:
            if getattr(self, 'monitor_thread', None):
                self.logger.debug("Stopping StatsMonitorThread...")
                self.monitor_thread.stop()

        def _latency_probe() -> None:
            probes = list(getattr(self, '_retired_latency_probes', None) or [])
            if getattr(self, 'latency_probe', None):
                probes.append(self.latency_probe)
            for p in probes:
                p.stop()
            for p in probes:   # all stopped first, so the waits overlap (one in-flight echo each)
                p.wait(1500)
            from netspeedtray.core import thread_reaper
            for p in probes:   # e.g. inside gethostbyname for the anchor - DNS cannot be cancelled
                thread_reaper.outlived(p, "A latency probe")

        def _update_checker() -> None:
            # A check in flight sits in urlopen for up to 10 s; it is not waited for.
            self._pending_update_offer = None
            for name in ('_update_recheck_timer', '_update_resume_check_timer', '_update_offer_retry_timer'):
                timer = getattr(self, name, None)
                if timer is not None:
                    timer.stop()
            if getattr(self, 'update_checker', None):
                self.update_checker.stop()

        def _metrics_endpoint() -> None:
            # Joins its threads; nothing is left listening.
            if getattr(self, 'metrics_endpoint', None):
                self.metrics_endpoint.stop()

        def _controller() -> None:
            if getattr(self, 'controller', None):
                self.controller.cleanup()

        def _history_flush() -> None:
            # The final batch is written and the DB thread stopped (bounded by DB_SHUTDOWN_WAIT_MS).
            if getattr(self, 'widget_state', None):
                self.widget_state.cleanup()

        def _monitor_window() -> None:
            # Close the Monitor if it's open (it persists its own geometry + active tab on close).
            if getattr(self, 'monitor_window', None):
                try:
                    self.monitor_window.close()
                finally:
                    self.monitor_window = None

        def _position_config() -> None:
            self._capture_position_config()

        def _font_release() -> None:
            from netspeedtray.utils.font_release import cancel_pending_release
            cancel_pending_release(shutdown=True)   # and none scheduled later (the Monitor's destroyed)

        def _history_backup() -> None:
            # A running Settings > Advanced > Back up history (#334): interrupt its copy and give its
            # thread a moment to delete the unfinished file + -journal. It only ever reads the live
            # file, so a thread still running after the wait loses nothing (it is a daemon thread).
            from netspeedtray.core.db import history_backup
            history_backup.cancel_all(constants.timeouts.HISTORY_BACKUP_CANCEL_WAIT_MS / 1000.0)

        def _config_save() -> None:
            self.logger.debug("Performing final configuration save...")
            self.config_manager.save(self.config)

        # Order matters (2.2.0-beta.1 lifecycle review):
        # * "monitor window" before "history flush": closing the Monitor stops + joins its graph worker
        #   (bounded), which closes its own read connection - WidgetState.cleanup() must never find a
        #   reader mid-query. It also persists the Monitor's geometry into self.config.
        # * "config save" before "history flush": the DB step can wait DB_SHUTDOWN_WAIT_MS (15 s) for a
        #   busy database thread, and a logoff ends the process ~5 s in - the save must already be done.
        steps = (
            ("stall watch", _stall_watch),
            ("running panel", _running_panel),   # D3: never left open past quit
            ("connection alerts", _connection_alerts),
            ("mirrors", _mirrors),
            ("hover card", _hover_card), ("event hooks", _event_hooks),
            ("position manager", _position_manager), ("state watcher", _state_watcher),
            ("monitor window", _monitor_window), ("font release", _font_release),
            ("history backup", _history_backup),
            ("monitor thread", _monitor_thread), ("latency probe", _latency_probe),
            ("update checker", _update_checker),
            ("metrics endpoint", _metrics_endpoint), ("controller", _controller),
            ("position config", _position_config), ("config save", _config_save),
            ("history flush", _history_flush),
        )
        if not save_config:
            steps = tuple(s for s in steps if s[0] not in ("position config", "config save"))
        try:
            for name, fn in steps:
                try:
                    fn()
                except Exception as e:
                    failed.append(name)
                    self.logger.error("Cleanup step '%s' failed: %s", name, e, exc_info=True)
        finally:
            self._cleanup_running = False
            self._cleanup_done = True
        if failed:
            self.logger.warning("Widget cleanup finished; failed steps: %s", ", ".join(failed))
        else:
            self.logger.debug("Widget cleanup finished successfully.")
