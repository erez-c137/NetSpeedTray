"""
MonitorWindow - the unified Monitor (Overview / Network / Hardware).

The shell: native Win11 chrome, remembered geometry, a flat pivot tab-bar over a lazy
QStackedWidget. Each resource tab starts as a cheap placeholder; the real page (and, for chart
tabs, the matplotlib canvas via GraphHost) is built on first activation - so a glance at Overview
never imports matplotlib.

Import firewall: this module imports only Qt + app utils at module scope. The graph package is
imported lazily, inside the Network/Hardware tab factories, never here.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QEvent, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QGuiApplication, QPalette
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QStackedWidget, QApplication, QToolButton,
)

from netspeedtray import constants
from netspeedtray.utils import styles as su
from netspeedtray.utils.dwm import apply_win11_chrome
from netspeedtray.utils.window_state import (
    restore_window_geometry, attach_geometry_memory, save_window_geometry,
    set_window_always_on_top,
)
from netspeedtray.views.monitor.tab_bar import FlatTabBar
from netspeedtray.views.monitor.lazy import LazyTabDescriptor

_POS_KEY = "monitor_window_pos"
# Qt's theme events: ThemeChange (210; not every PyQt6 names it) and the app palette following Windows.
_THEME_EVENTS = frozenset((210, QEvent.Type.ApplicationPaletteChange.value))
_RETHEME_DEBOUNCE_MS = 50
_RETHEME_RETRY_MS = 500   # while deferred: recheck whether the sheet / dialog has closed


class MonitorWindow(QWidget):
    """Top-level Monitor window. Created via the main widget; one per app (deleted on close)."""

    window_closed = pyqtSignal()  #: emitted in closeEvent so the owner clears its ref synchronously

    def __init__(self, main_widget, config: Dict[str, Any], i18n, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        if parent is None:
            # The owner drops its reference in closeEvent (window_closed); Qt must be the one that
            # destroys the window, on the GUI thread - never Python's GC (utils/qt_lifetime).
            from netspeedtray.utils.qt_lifetime import hand_to_qt
            hand_to_qt(self)
        self._main_widget = main_widget
        self.config = config
        self.i18n = i18n
        self.logger = logging.getLogger("NetSpeedTray.MonitorWindow")
        self._is_closing = False
        self._graph_host = None  # one shared graph engine, built on first chart-tab activation
        self._settings_flyout = None  # one reusable display-settings popup (not rebuilt per click)

        # Prefix the app name so the taskbar/Alt-Tab entry reads "NetSpeedTray Monitor" - consistent
        # with the Settings window ("NetSpeedTray Settings …").
        self.setWindowTitle(f"{constants.app.APP_NAME} {self._tr('MONITOR_WINDOW_TITLE', 'Monitor')}")
        # Default sized so the WHOLE wide Overview fits without scrolling (content ≈700px + chrome),
        # clamped to the screen so it never opens off-screen on a small display. The min is deliberately
        # small - every tab scrolls/reflows, so the window is safe at any size.
        self.setMinimumSize(660, 420)
        # Snug to the Overview's natural height (content ≈680 + chrome ≈90 → ~770; +30 breathing room),
        # so a fresh open shows the whole dashboard without scrolling AND without a big dead strip at the
        # bottom. Clamped to fit a 1080p screen. (Returning users keep their remembered size instead.)
        default_w, default_h = 960, 800
        scr = QApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            default_w = min(default_w, max(660, avail.width() - 60))
            default_h = min(default_h, max(420, avail.height() - 60))
        self.resize(default_w, default_h)
        self.setObjectName("monitorWindow")
        # A live dark/light (or High Contrast) switch re-themes the whole window from ONE pass
        # (_retheme): the shell, the tab bar, the support card and every built tab are re-made in the
        # new theme. Every surface computes its colors once, at construction - patching them one by one
        # is what left the Monitor half-themed (dark cards, light bar tracks, a black "Internet:" label).
        self._theme_sig = None
        self._retired_pages: List[QWidget] = []   # torn-down pages from re-themes (see _sweep_retired)
        self._carried_state: Dict[str, Dict[str, Any]] = {}   # tab_id -> view_state, until rebuilt
        self._retheme_pending = False   # a theme change waits for a sheet / dialog to close (_busy)
        self._base_loop_level: Optional[int] = None
        self._note_loop_level()
        self._retheme_timer = QTimer(self)
        self._retheme_timer.setSingleShot(True)
        self._retheme_timer.setInterval(_RETHEME_DEBOUNCE_MS)   # one pass per flip, however many events
        self._retheme_timer.timeout.connect(self._retheme)
        self._sweep_timer = QTimer(self)
        self._sweep_timer.setSingleShot(True)
        self._sweep_timer.timeout.connect(self._sweep_retired)
        self._apply_window_theme()

        self._descriptors: List[LazyTabDescriptor] = self._build_descriptors()

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header row: the pivot tab bar (left) + a gear that opens the live display-settings flyout.
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 8, 0)
        header.setSpacing(0)
        # Segoe Fluent Icons per tab (Win10-safe MDL2 codepoints): Home / NetworkTower / DeveloperTools.
        self._tab_bar = FlatTabBar([(d.tab_id, d.label) for d in self._descriptors],
                                   icons={"overview": 0xE80F, "network": 0xEC05, "hardware": 0xEC7A})
        self._tab_bar.tab_selected.connect(self._on_tab_changed)
        header.addWidget(self._tab_bar)
        header.addStretch(1)
        self._gear = QToolButton()
        _gear_sp = self._gear.sizePolicy()
        _gear_sp.setRetainSizeWhenHidden(True)   # keep the header slot when hidden so hiding never reflows (#170)
        self._gear.setSizePolicy(_gear_sp)
        self._gear.setVisible(False)             # shown only on the Hardware tab (set in _on_tab_changed)
        self._gear.setText(chr(0xE713))   # Segoe Fluent Icons "Settings" - monochrome, obeys QSS color
        self._gear.setCursor(Qt.CursorShape.PointingHandCursor)
        self._gear.setToolTip(self._tr("MONITOR_SETTINGS_TIP", "Monitor display settings"))
        self._gear.setAccessibleName(self._tr("MONITOR_SETTINGS_TIP", "Monitor display settings"))
        self._style_gear()
        self._gear.clicked.connect(self._open_settings_flyout)
        header.addWidget(self._gear, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        self._stack = QStackedWidget()
        root.addWidget(self._stack, 1)

        # Seed the stack with cheap placeholders (indexes line up with descriptors).
        for i, d in enumerate(self._descriptors):
            d.stack_index = i
            self._stack.addWidget(self._placeholder())

        # Apply per-tab visibility. NOTE: the Hardware tab is intentionally ALWAYS visible - its
        # descriptor uses the default is_visible (lambda cfg: True) because the Monitor force-enables
        # hardware collection while it's open (see _build_descriptors). No tab is config-gated today.
        for d in self._descriptors:
            self._tab_bar.set_tab_visible(d.tab_id, d.is_visible(self.config))

        # Remembered geometry - position + SIZE + maximized state - multi-monitor safe, auto-saved on
        # move/resize/maximize.
        attach_geometry_memory(self, self._main_widget, _POS_KEY)
        if not restore_window_geometry(self, self.config, _POS_KEY):
            self._center_on_primary()

        # Open on the LAST tab the user left (if it's still visible), else the first visible one.
        saved_tab = self.config.get("monitor_active_tab")
        first = next((i for i, d in enumerate(self._descriptors)
                      if d.tab_id == saved_tab and d.is_visible(self.config)), None)
        if first is None:
            first = next((i for i, d in enumerate(self._descriptors) if d.is_visible(self.config)), 0)
        self._tab_bar.setCurrentIndex(first)

        # 2.2.2 D8: the one-time "rate / star / support" card, inline under the tabs - only on an open
        # at least 30 days after the first 2.2.2 run, once ever (views/monitor/support_card.py).
        self._support_prompt = None
        try:
            from netspeedtray.views.monitor.support_card import SupportPrompt
            self._support_prompt = SupportPrompt(self, self._main_widget, self.i18n,
                                                 focus_target=self._tab_bar.current_button)
            self._support_prompt.attach(root, root.indexOf(self._stack), tab_after=self._gear)
        except Exception as e:
            self.logger.error("Support card not attached: %s", e, exc_info=True)

        # Apply the Win11 dark title bar + rounded corners BEFORE the caller's show(), so the window
        # never maps with the default light title bar and then flashes dark on the first frame. winId()
        # here forces the native handle to be realized early (it does NOT show the window). The showEvent
        # re-assert stays as an idempotent safety net (also covers an OS theme change between opens).
        try:
            apply_win11_chrome(int(self.winId()), dark=su.is_dark_mode())
        except Exception:
            pass

        self._theme_sig = self._theme_signature()
        # Qt's own signal for an apps-mode flip; changeEvent and the widget's theme_changed
        # (NetworkSpeedWidget._on_theme_changed) reach the same entry point. Deduped by _theme_sig.
        self._color_scheme_connected = False
        try:
            QGuiApplication.styleHints().colorSchemeChanged.connect(self.on_system_theme_changed)
            self._color_scheme_connected = True
        except Exception:
            pass

    # ----------------------------------------------------------------- theme

    def _apply_window_theme(self) -> None:
        """The shell's own colors: palette + the stylesheet that cascades to splitters and scroll bars."""
        c = su.monitor_colors()
        # Palette too, not only QSS: the first native frame is filled from the palette before any
        # stylesheet paint, so a light system palette flashed a white window on open.
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, QColor(c['card_bg']))
        pal.setColor(QPalette.ColorRole.Base, QColor(c['card_bg']))
        self.setPalette(pal)
        self.setAutoFillBackground(True)
        # Splitter handles and scroll bars cascade from here so no tab shows the light native ones.
        self.setStyleSheet(
            f"#monitorWindow {{ background: {c['card_bg']}; }}"
            f" QSplitter::handle {{ background: transparent; }}"
            f" QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}"
            f" QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}"
            f" QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}"
            f" QScrollBar::handle {{ background: {c['card_stroke']}; border-radius: 4px; }}"
            f" QScrollBar::handle:vertical {{ min-height: 24px; margin: 1px 2px; }}"
            f" QScrollBar::handle:horizontal {{ min-width: 24px; margin: 2px 1px; }}"
            f" QScrollBar::handle:hover {{ background: {c['text_secondary']}; }}"
            f" QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}"
            f" QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}")

    def _style_gear(self) -> None:
        c = su.monitor_colors()
        self._gear.setStyleSheet(
            f"QToolButton {{ background: transparent; color: {c['text_primary']};"
            f" font-family: '{su.icon_font_family()}'; font-size: 15px;"
            f" border: none; padding: 4px 6px; }} QToolButton:hover {{ color: {c['accent']}; }}"
            f" QToolButton:disabled {{ color: {c['text_secondary']}; }}")

    @staticmethod
    def _theme_signature() -> tuple:
        """Everything the Monitor's colors come from: the apps mode and the resolved Monitor tokens
        (which carry the accent and a contrast theme's system colors)."""
        try:
            return (su.is_dark_mode(), tuple(sorted(su.monitor_colors().items())))
        except Exception:
            return (su.is_dark_mode(),)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        try:
            t = event.type()
            if t.value in _THEME_EVENTS:
                self.on_system_theme_changed()
            elif t == QEvent.Type.ActivationChange and self._retheme_pending and self.isActiveWindow():
                self._retheme_timer.start(0)   # back from a sheet / dialog: run the deferred re-theme
        except Exception:
            pass

    def on_system_theme_changed(self, *_args) -> None:
        """THE entry point for a Windows theme change (apps mode, accent, High Contrast). Coalesces
        the burst of events one flip sends; _retheme does nothing if the colors did not change."""
        if self._is_closing or getattr(self, "_theme_sig", None) is None:
            return   # (None until __init__ has built the window)
        self._note_loop_level()
        self._retheme_timer.start(_RETHEME_DEBOUNCE_MS)

    def _note_loop_level(self) -> None:
        """The lowest event-loop level seen: the app's main loop (a menu or sheet runs a nested one)."""
        level = QThread.currentThread().loopLevel()
        if self._base_loop_level is None or level < self._base_loop_level:
            self._base_loop_level = level

    def _owns(self, w: QWidget) -> bool:
        p = w.parentWidget()
        while p is not None:
            if p is self:
                return True
            p = p.parentWidget()
        return False

    def _busy(self) -> bool:
        """Something is open over the window: a sheet or box of ours, a popup / menu / the settings
        flyout, or a native dialog (the Export save dialog disables this window). A re-theme never
        runs under one - it would rebuild the page the dialog belongs to, mid-use."""
        modal = QApplication.activeModalWidget()
        if modal is not None and modal is not self and self._owns(modal):
            return True
        for w in QApplication.topLevelWidgets():
            try:
                if w is not self and w.isVisible() and self._owns(w):
                    return True
            except RuntimeError:
                continue
        return self._native_window_disabled()

    def _native_window_disabled(self) -> bool:
        """Windows disables the owner while a native modal dialog (the Export save dialog) is up."""
        if not self.isVisible() or QGuiApplication.platformName() != "windows":
            return False   # a never-shown window reads as disabled; offscreen has no real HWND
        try:
            import ctypes
            return not ctypes.windll.user32.IsWindowEnabled(int(self.winId()))
        except Exception:
            return False

    def _retheme(self) -> None:
        """Re-make the whole window in the current theme - what closing and reopening it did. Deferred
        while anything is open over the window (_busy): it runs when that closes."""
        if self._is_closing:
            return
        self._note_loop_level()
        sig = self._theme_signature()
        if sig == self._theme_sig:
            self._retheme_pending = False
            return
        if self._busy():
            self._retheme_pending = True   # rechecked on activation, and every so often until then
            self._retheme_timer.start(_RETHEME_RETRY_MS)
            return
        self._retheme_pending = False
        self._theme_sig = sig
        self.logger.info("Windows theme changed; re-theming the Monitor.")
        if self._settings_flyout is not None:   # closed (else _busy): the next open builds it anew
            fly, self._settings_flyout = self._settings_flyout, None
            try:
                fly.deleteLater()
            except RuntimeError:
                pass
        self._apply_window_theme()
        self._style_gear()
        try:
            self._tab_bar.retheme()
        except Exception as e:
            self.logger.error("Tab bar re-theme failed: %s", e, exc_info=True)
        if self._support_prompt is not None:
            try:
                self._support_prompt.retheme()
            except Exception as e:
                self.logger.error("Support card re-theme failed: %s", e, exc_info=True)
        self._rebuild_pages()
        try:
            apply_win11_chrome(int(self.winId()), dark=su.is_dark_mode())
        except Exception:
            pass

    def _sweep_retired(self) -> None:
        """Delete the pages earlier re-themes parked - only from the main loop. A re-theme never runs
        under an open sheet or native dialog (_busy), but it can run inside some other nested loop
        (a QEventLoop a page started), where a parked page may still have a frame on the stack: then
        they wait, rechecked shortly, or go with the window."""
        if not self._retired_pages:
            return
        if QThread.currentThread().loopLevel() > (self._base_loop_level or 0):
            self._sweep_timer.start(_RETHEME_RETRY_MS)
            return
        retired, self._retired_pages = self._retired_pages, []
        for old in retired:
            try:
                old.deleteLater()
            except RuntimeError:
                pass

    def _rebuild_pages(self) -> None:
        """Rebuild every built tab in the new theme: the shown one now, the others lazily on their next
        activation (as on a fresh open). What the user set up - scroll position, splitter sizes, the open
        app detail, the CPU/GPU toggle - is carried over (view_state / restore_view_state); the shared
        graph engine (period, interface filter, Live/Paused) is kept and re-themed in place. An old page
        is torn down and parked rather than deleted at once (_sweep_retired)."""
        self._sweep_retired()
        focus = QApplication.focusWidget()
        lost_focus = False
        current = self._stack.currentIndex()
        if self._graph_host is not None:
            try:
                self._graph_host.park_canvas()   # out of the tab about to be retired
            except Exception as e:
                self.logger.debug("Graph canvas park failed: %s", e)
        # A blank page stays on top during the swap: removing the shown page makes the stack show its
        # neighbor, and an old chart tab shown that way took the shared canvas back, to be deleted with it.
        blank = self._placeholder()
        self._stack.addWidget(blank)   # last, so the tabs keep their indexes
        self._stack.setCurrentWidget(blank)
        for i, d in enumerate(self._descriptors):
            if d.page is None:
                continue
            page, d.page = d.page, None
            if focus is not None and (focus is page or page.isAncestorOf(focus)):
                lost_focus = True
            if hasattr(page, "view_state"):
                try:
                    self._carried_state[d.tab_id] = page.view_state()
                except Exception as e:
                    self.logger.debug("Monitor page view state not kept: %s", e)
            if hasattr(page, "teardown"):
                try:
                    page.teardown()
                except Exception as e:
                    self.logger.debug("Monitor page teardown on re-theme failed: %s", e)
            self._stack.insertWidget(i, self._placeholder())   # the page shifts to i + 1
            self._stack.removeWidget(page)
            page.hide()
            try:
                from netspeedtray.views.monitor.live_toggle import LiveToggle
                for toggle in page.findChildren(LiveToggle):
                    toggle.release()   # the shared host outlives this page
            except Exception:
                pass
            self._retired_pages.append(page)
        if self._graph_host is not None:
            try:
                self._graph_host.retheme()
            except Exception as e:
                self.logger.debug("Graph re-theme failed: %s", e)
        if 0 <= current < len(self._descriptors):
            self._stack.setCurrentIndex(current)
            self._on_tab_changed(current)
        self._stack.removeWidget(blank)
        blank.deleteLater()
        self._sweep_timer.start(0)   # delete the parked pages once back in the event loop
        if lost_focus:
            btn = self._tab_bar.current_button()
            if btn is not None:
                btn.setFocus(Qt.FocusReason.OtherFocusReason)

    # ----------------------------------------------------------------- tabs

    def _build_descriptors(self) -> List[LazyTabDescriptor]:
        # The Monitor forces hardware collection while it's open (see _set_force_hardware), so the
        # Hardware tab always has data to show - it's a dedicated monitoring screen, not gated on
        # whether the taskbar widget happens to display hardware.
        return [
            LazyTabDescriptor("overview", self._tr("MONITOR_TAB_OVERVIEW", "Overview"),
                              factory=self._make_overview, needs_graph=False),
            LazyTabDescriptor("network", self._tr("MONITOR_TAB_NETWORK", "Network"),
                              factory=self._make_network, needs_graph=True),
            LazyTabDescriptor("hardware", self._tr("MONITOR_TAB_HARDWARE", "Hardware"),
                              factory=self._make_hardware, needs_graph=True),
        ]

    def select_tab(self, tab_id: str) -> None:
        """Programmatically switch tabs (e.g. an Overview hardware tile click drills into Hardware)."""
        for i, d in enumerate(self._descriptors):
            if d.tab_id == tab_id:
                self._tab_bar.setCurrentIndex(i)
                return

    def _on_tab_changed(self, index: int) -> None:
        if self._is_closing or not (0 <= index < len(self._descriptors)):
            return
        d = self._descriptors[index]
        if d.page is None:
            try:
                real = d.factory()
            except Exception as e:
                self.logger.error("Failed to build Monitor tab '%s': %s", d.tab_id, e, exc_info=True)
                return
            carried = self._carried_state.pop(d.tab_id, None)   # rebuilt after a theme change
            if carried and hasattr(real, "restore_view_state"):
                try:
                    real.restore_view_state(carried)
                except Exception as e:
                    self.logger.debug("Monitor page view state not restored: %s", e)
            d.page = real
            old = self._stack.widget(index)
            self._stack.insertWidget(index, real)   # real now at `index`, old shifted to index+1
            self._stack.removeWidget(old)
            old.deleteLater()
        self._stack.setCurrentIndex(index)
        # The display-settings gear only configures the Hardware graph, so it shows on the Hardware tab
        # and hides elsewhere (a visible-but-inert gear on Overview/Network confused users - #170). Its
        # layout slot is retained when hidden (setRetainSizeWhenHidden at construction), so hiding it
        # never reflows the header - which is what used to make it flicker in/out on pivot.
        is_hw = (d.tab_id == "hardware")
        self._gear.setVisible(is_hw)
        if not is_hw and self._settings_flyout is not None:
            self._settings_flyout.hide()
        # Remember the active tab so the Monitor reopens where the user left it.
        try:
            mgr = getattr(self._main_widget, "config_manager", None)
            if mgr is not None and self.config.get("monitor_active_tab") != d.tab_id:
                self.config["monitor_active_tab"] = d.tab_id
                mgr.save(self.config)
        except Exception:
            pass

    # --- tab factories (real pages, built lazily on first activation) ---

    def _make_overview(self) -> QWidget:
        from netspeedtray.views.monitor.overview.tab import OverviewTab
        return OverviewTab(self._main_widget, self.config, self.i18n, self)

    def _make_network(self) -> QWidget:
        from netspeedtray.views.monitor.network.tab import NetworkTab
        return NetworkTab(self._ensure_graph_host(), self._main_widget, self.config, self.i18n, self)

    def _ensure_graph_host(self):
        """The single shared graph engine, created lazily (matplotlib still doesn't load until a
        chart tab is actually shown - GraphHost.__init__ imports no graph package)."""
        if self._graph_host is None:
            from netspeedtray.views.monitor.graph_host import GraphHost
            self._graph_host = GraphHost(
                self._main_widget, self.config, self.i18n,
                session_start_time=getattr(self._main_widget, "session_start_time", None))
        return self._graph_host

    def _make_hardware(self) -> QWidget:
        from netspeedtray.views.monitor.hardware.tab import HardwareTab
        return HardwareTab(self._ensure_graph_host(), self._main_widget, self.config, self.i18n, self)

    # ----------------------------------------------------------------- settings flyout

    def _open_settings_flyout(self) -> None:
        """Open the live display-settings popup anchored under the gear (reused, not rebuilt per click)."""
        from PyQt6.QtGui import QGuiApplication
        from netspeedtray.views.monitor.settings_flyout import MonitorSettingsFlyout
        if self._settings_flyout is None:
            self._settings_flyout = MonitorSettingsFlyout(self._main_widget, self.config, self.i18n, self)
            self._settings_flyout.changed.connect(self._on_settings_changed)
        fly = self._settings_flyout
        fly.refresh()              # re-read the current config + theme into the controls
        fly.adjustSize()
        anchor = self._gear.mapToGlobal(self._gear.rect().bottomRight())
        x, y = anchor.x() - fly.width(), anchor.y() + 4
        scr = QGuiApplication.screenAt(anchor) or self.screen()
        if scr is not None:
            g = scr.availableGeometry()
            x = max(g.left(), min(x, g.right() - fly.width() + 1))
            if y + fly.height() > g.bottom():   # flip above the gear if it would overflow the bottom
                y = self._gear.mapToGlobal(self._gear.rect().topRight()).y() - fly.height() - 4
            y = max(g.top(), y)
        fly.move(x, y)
        fly.show()

    def current_tab_id(self) -> str:
        """The shown tab's id ("overview" / "network" / "hardware"), "?" if none - for the GUI stall
        log's context (#218)."""
        idx = self._stack.currentIndex()
        return self._descriptors[idx].tab_id if 0 <= idx < len(self._descriptors) else "?"

    def _on_settings_changed(self) -> None:
        # Live-apply. The active page may need more than a re-render - a graph-mode change re-resolves
        # which stat is shown - so delegate to its on_settings_changed when it has one. Otherwise just
        # re-render the active graph (color/legend/smoothing/axis). No-op until a chart tab built the host.
        idx = self._stack.currentIndex()
        page = self._descriptors[idx].page if 0 <= idx < len(self._descriptors) else None
        if page is not None and hasattr(page, "on_settings_changed"):
            try:
                page.on_settings_changed()
                return
            except Exception:
                pass
        if self._graph_host is not None:
            try:
                self._graph_host.update_graph(show_loading=False)
            except Exception:
                pass

    # ----------------------------------------------------------------- helpers

    def _placeholder(self) -> QWidget:
        return QWidget()

    def _center_on_primary(self) -> None:
        screen = QApplication.primaryScreen()
        if not screen:
            return
        g = screen.availableGeometry()
        self.move(g.x() + (g.width() - self.width()) // 2, g.y() + (g.height() - self.height()) // 2)

    def _tr(self, key: str, default: str) -> str:
        from netspeedtray.utils.helpers import tr
        return tr(self.i18n, key, default)

    # ----------------------------------------------------------------- lifecycle

    def _set_force_hardware(self, on: bool) -> None:
        """While the Monitor is open, force the stats thread to collect CPU/GPU/RAM/VRAM (+ temps)
        even when the taskbar widget has hardware monitoring off - this IS a dedicated monitoring
        screen, so it shows everything. Reverts to the widget's config when the Monitor closes."""
        try:
            self._main_widget.monitor_thread._force_hardware_collection = bool(on)
        except Exception:
            pass

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._set_force_hardware(True)
        try:
            apply_win11_chrome(int(self.winId()), dark=su.is_dark_mode())
        except Exception:
            pass
        # Always-on-top (#213) - same native flip the Settings dialog uses.
        set_window_always_on_top(self, bool(self.config.get("keep_windows_on_top", False)))

    def closeEvent(self, event) -> None:
        self._is_closing = True
        self._retheme_timer.stop()
        self._sweep_timer.stop()   # parked pages go with the window
        if getattr(self, "_color_scheme_connected", False):
            try:
                QGuiApplication.styleHints().colorSchemeChanged.disconnect(self.on_system_theme_changed)
            except (TypeError, RuntimeError):
                pass
            self._color_scheme_connected = False
        self._set_force_hardware(False)
        self.window_closed.emit()  # let the owner drop its ref before WA_DeleteOnClose destroys us
        try:
            save_window_geometry(self, self._main_widget, _POS_KEY)
        except Exception:
            pass
        for d in self._descriptors:
            if d.page is not None and hasattr(d.page, "teardown"):
                try:
                    d.page.teardown()
                except Exception:
                    pass
        if self._graph_host is not None:
            try:
                self._graph_host.teardown()
            except Exception:
                pass
        # A Check-connection sheet is our child: close it and stop + wait its worker before
        # WA_DeleteOnClose takes the sheet down with us (a running QThread must never be destroyed).
        try:
            from netspeedtray.views.monitor.connection_check import stop_all_checks
            stop_all_checks()
        except Exception:
            pass
        event.accept()
