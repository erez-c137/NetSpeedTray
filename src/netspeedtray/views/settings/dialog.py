"""
Settings Dialog Module for NetSpeedTray.

Provides the `SettingsDialog` class for configuring application settings with a modern,
Windows 11-inspired UI featuring a sidebar navigation and native-looking toggles/sliders.
Handles live updates to the parent widget via signals and throttling.
"""

from __future__ import annotations


import copy
import logging
from typing import Any, Dict, List, Optional, TYPE_CHECKING

# Use TYPE_CHECKING to avoid circular import issues at runtime
if TYPE_CHECKING:
    from netspeedtray.views.widget import NetworkSpeedWidget

from PyQt6.QtCore import Qt, pyqtSignal, QTimer, QSize
from PyQt6.QtGui import QColor, QFont, QIcon, QCloseEvent, QKeySequence, QShortcut, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractSpinBox, QApplication, QCheckBox, QColorDialog, QDialog, QFileDialog,
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMessageBox, QPushButton, QScrollArea,
    QStackedWidget, QVBoxLayout, QWidget
)

# --- Custom Application Imports ---
from netspeedtray import constants
from netspeedtray.utils import styles as style_utils
from netspeedtray.utils.window_state import (restore_window_position, save_window_position,
                                             set_window_always_on_top)
from netspeedtray.utils.helpers import get_app_data_path, get_app_asset_path, reveal_in_explorer
from netspeedtray.utils.styles import is_dark_mode
from netspeedtray.utils import color_scheme
from netspeedtray.utils.support_bundle import build_support_bundle
from netspeedtray.utils.dwm import apply_win11_chrome

# --- Settings Pages (2.0 IA: General · Widget · Appearance · Hardware · Network · Advanced) ---
from netspeedtray.views.settings.pages.interfaces import InterfacesPage
from netspeedtray.views.settings.pages.general import GeneralPage
from netspeedtray.views.settings.pages.widget import WidgetPage
from netspeedtray.views.settings.pages.appearance import AppearancePage
from netspeedtray.views.settings.pages.hardware import HardwarePage
from netspeedtray.views.settings.pages.advanced import AdvancedPage
# units.py + colors.py are now embedded inside AppearancePage (the dialog reaches them via
# appearance_page.units_section / .colors_section for the threshold unit + color-picker routing).
from netspeedtray.views.widget.preview import PreviewWidget


# A config key the snapshot does not have: never equal to any value a page returns.
_MISSING = object()


class SettingsDialog(QDialog):
    """
    Dialog window for configuring NetSpeedTray settings.

    Features sidebar navigation, live preview updates (throttled),
    and custom Win11-styled controls.
    """
    settings_changed = pyqtSignal(dict) #: Signal emitted when settings are changed (throttled).

    # Sidebar/stack page indices for deep-links (the tray "Hardware monitor" row jumps here).
    # Must stay in sync with the sidebar order in _setup_ui; test_settings_pages guards it so a
    # future page reshuffle trips a red test instead of silently opening the wrong page.
    PAGE_HARDWARE: int = 3
    PAGE_NETWORK: int = 4   # Network (was "Network interfaces") - hosts the "Data usage" / data-cap section

    # Reset all (Advanced). Settings no page shows - legacy / hand-edited / Monitor-flyout display
    # options - that Reset all still returns to factory, as 2.1.7 did. Includes the left-anchor
    # pin's drag offset and its drop baseline: no page shows them, and "Reset all settings"
    # clearing the widget's dragged spot means clearing both (Reset position clears them too).
    RESET_ALL_HIDDEN = (
        "text_alignment", "force_decimals", "dynamic_update_enabled", "dark_mode", "show_legend",
        "legend_position", "excluded_interfaces", "widget_cycle_interval", "secondary_clock_reserve_px",
        "monitor_graph_legend", "monitor_graph_smoothing", "monitor_graph_fixed_axis",
        "monitor_hw_graph_mode", "monitor_cpu_graph_color", "monitor_gpu_graph_color",
        "left_anchor_drag_dx", "left_anchor_drop_offset",
    )
    # ...and the app's STATE, which Reset all keeps: where windows and the widget sit, onboarding /
    # nudge / notice flags, the Monitor's remembered tab and period, pause, update bookkeeping, the
    # data-cap alert state, the schema version - and start_with_windows, which mirrors the Run key
    # (General page shows the live state).
    RESET_ALL_KEEPS = (
        "config_version", "position_x", "position_y", "tray_offset_x", "tray_offset_y",
        "settings_window_pos", "graph_window_pos", "app_activity_window_pos", "monitor_window_pos",
        "first_run_ever", "first_run_v2_seen", "tooltip_hint_shown_count", "temp_onboarding_dismissed",
        "widgets_overlap_nudge_shown", "history_upgrade_notice_shown",
        "monitor_active_tab", "history_period", "history_period_slider_value", "history_period_chosen",
        "paused", "last_update_check", "skipped_version", "update_snooze", "usage_alert_state",
        "start_with_windows", "pin_hint_shown_count", "side_bar_no_room_notice_shown", "app_overlap_notice_shown",
        "app_overlap_drop_offset", "second_launch_notice_shown", "internet_offer_declines", "conn_state_taught",
        "connection_alert_open",
        "first_run_tip_shown", "last_seen_version", "first_seen_at", "support_prompt_shown",
        "cpu_sensor_source_last", "gpu_sensor_source_last", "locked_positions",
    )

    def __init__(
        self,
        main_widget: "NetworkSpeedWidget",
        config: Dict[str, Any],
        version: str,
        i18n: constants.I18nStrings,
        available_interfaces: Optional[List[str]] = None,
        is_startup_enabled: bool = False,
        parent: QWidget | None = None,
        primary_interface: Optional[str] = None,
    ) -> None:
        """
        Initializes the settings dialog.
        """
        super().__init__(parent)
        self.parent_widget = main_widget
        self.logger = logging.getLogger(f"NetSpeedTray.{self.__class__.__name__}")
        self.logger.debug("Initializing SettingsDialog...")

        self.config = config.copy() # Work on a copy to allow cancellation
        self.original_config = config.copy() # Keep original for rollback on reject
        self.version = version
        self.i18n = i18n
        self.available_interfaces = available_interfaces or []
        self.primary_interface = primary_interface   # the routing interface, marked in the picker
        self.startup_enabled_initial_state = is_startup_enabled

        self._ui_setup_done = False
        # The last deep link's landing: (anchor_key, outlined widgets) - open_page (D4).
        self._last_anchor: tuple = (None, [])
        self._closing_via_save = False   # Save's accept() is under way (closeEvent must not revert)
        # What each built page returned right after it loaded (has_unsaved_changes, 2.3 #647). Frozen
        # by Reset all, whose reload must not become the "unchanged" state.
        self._page_baselines: Dict[str, Dict[str, Any]] = {}
        self._baselines_frozen = False
        self._close_prompt_open = False
        self._saving = False   # Save is applying (is_saving)
        
        # Timer for throttling live setting updates
        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(constants.ui.dialogs.THROTTLE_INTERVAL_MS)
        self._update_timer.timeout.connect(self._emit_settings_changed_throttled)

        self.setWindowTitle(f"{constants.app.APP_NAME} {self.i18n.SETTINGS_WINDOW_TITLE} v{self.version}")
        
        try:
            icon_filename = getattr(constants.app, 'ICON_FILENAME', 'NetSpeedTray.ico')
            icon_path = get_app_asset_path(icon_filename)
            if icon_path.exists():
                self.setWindowIcon(QIcon(str(icon_path)))
            else:
                self.logger.warning(f"Icon file not found at {icon_path}")
        except Exception as e:
            self.logger.error(f"Error setting window icon: {e}", exc_info=True)
            
        # Apply the main dialog style from our style engine
        self.setStyleSheet(style_utils.dialog_style())

        # --- Initialization Steps ---
        self.setup_ui()
        self._init_ui_state()
        self._connect_signals()

        # Auto-size the dialog to the widest page's content so settings never
        # need a horizontal scrollbar. We measure each page's sizeHint with the
        # real on-machine fonts/DPI (which differ from any hardcoded width), then
        # add the sidebar, content margins, and room for a vertical scrollbar.
        margin = constants.layout.SETTINGS_CONTENT_MARGIN
        content_w = 560   # comfortable floor so the window is roomy and cards aren't pinned to their min
        floor_w = 0       # the widest page's floor: below it some page would scroll sideways
        try:
            # minimumSizeHint is the floor below which the page can't shrink
            # without forcing a horizontal scrollbar. Cards wrap their titles and
            # drop their control under the title when narrow, so these floors are
            # small (~300px) in every locale; the window may never go below them.
            page_widths = [
                self.stack.widget(i).widget().minimumSizeHint().width()
                for i in range(self.stack.count())
                if self.stack.widget(i).widget() is not None
            ]
            if page_widths:
                floor_w = max(page_widths)
                content_w = max(floor_w, content_w)   # keep the comfortable floor
        except Exception:
            pass
        # +40 leaves room for the vertical scrollbar plus a little slack so the
        # horizontal scrollbar stays hidden even with slightly wider translations.
        # The final width is bounded by the screen below, so this can't run away.
        sidebar_w = self.sidebar.maximumWidth()   # fixed; widened past SIDEBAR_WIDTH for long page names
        chrome_w = sidebar_w + (2 * margin) + 40
        desired_w = chrome_w + content_w
        # Pages built later widen the window if their floor needs it (_fit_width_to_page).
        self._chrome_w, self._floor_w = chrome_w, floor_w

        # Resizing the window narrower never makes a page scroll sideways, and never clips the footer
        # (preview strip + Support bundle / Cancel / Save, whose labels are longer in some languages).
        footer_w = sidebar_w + self._content_widget.minimumSizeHint().width()
        min_w = max(640, chrome_w + floor_w, footer_w)
        screen = self.screen() or QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            min_w = min(min_w, avail.width())
        self.setMinimumSize(min_w, 400)
        if screen:
            width = min(desired_w, avail.width() - 80)
            # Open just tall enough for the short/moderate pages (General/Widget/Advanced ≈ 720px incl.
            # chrome) without scrolling, while staying compact. The genuinely long pages (Network,
            # Appearance) have too many options to ever fit a sane window, so they scroll by design.
            height = min(740, avail.height() - 80)
            self.resize(max(640, width), max(450, height))
            # Restore the last-used position (clamped to this screen); else center.
            if not restore_window_position(self, self.config, "settings_window_pos"):
                self.move(
                    avail.center().x() - self.width() // 2,
                    avail.center().y() - self.height() // 2
                )
        else:
            self.resize(max(640, desired_w), 700)

        # NOTE: unlike the Graph / App Activity windows, the Settings dialog does NOT
        # auto-save its position on move. During a live preview it mutates the live
        # config in memory (handle_settings_changed save_to_disk=False), so a debounced
        # move-save would flush those un-applied edits to disk - which Cancel wouldn't
        # undo. The dialog is always closed via Save/Cancel/X, whose handlers persist
        # the position AFTER the apply/revert, so the close-path save is leak-free.

        self.logger.debug("SettingsDialog initialization completed.")


    def setup_ui(self) -> None:
        """Creates and arranges all UI elements within the dialog."""
        try:
            main_layout = QHBoxLayout(self)
            main_layout.setContentsMargins(0, 0, 0, 0)
            main_layout.setSpacing(0)

            # --- Sidebar ---
            sidebar_container = QWidget()
            sidebar_container.setObjectName("sidebarContainer")
            sidebar_layout = QVBoxLayout(sidebar_container)
            sidebar_layout.setContentsMargins(0,0,0,0)
            self.sidebar = QListWidget()
            self.sidebar.setFixedWidth(constants.layout.SIDEBAR_WIDTH)
            self.sidebar.setMinimumWidth(180)
            # The sidebar never scrolls sideways either: it widens to its longest page name (de_DE
            # "Netzwerkschnittstellen" overflowed 200 px), and anything still too long elides.
            self.sidebar.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.sidebar.setTextElideMode(Qt.TextElideMode.ElideRight)
            self.sidebar.setStyleSheet(style_utils.sidebar_style())
            # Keyboard-reachable (S4): Tab lands on the sidebar and the arrow keys switch pages; the
            # Ctrl+Tab family below switches from anywhere in the dialog.
            self.sidebar.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self._page_shortcuts = []
            for seq, delta in (("Ctrl+Tab", 1), ("Ctrl+PgDown", 1), ("Ctrl+Shift+Tab", -1),
                               ("Ctrl+Shift+Backtab", -1), ("Ctrl+PgUp", -1)):
                sc = QShortcut(QKeySequence(seq), self)
                sc.setContext(Qt.ShortcutContext.WindowShortcut)
                sc.activated.connect(lambda d=delta: self._step_page(d))
                self._page_shortcuts.append(sc)
            self.sidebar.setIconSize(QSize(16, 16))
            # (label, Segoe Fluent codepoint) - Win10-safe MDL2 glyphs; Hardware/Network match the
            # Monitor tabs for cross-window consistency. Settings/Personalize/Color/DeveloperTools/
            # FontSize/Ethernet/Repair.
            # 2.0 IA - 6 pages: Settings / View(Widget) / Personalize / DeveloperTools / Ethernet / Repair.
            self._sidebar_icons = [0xE713, 0xE8A9, 0xE771, 0xEC7A, 0xE839, 0xE90F]
            for label in (self.i18n.GENERAL_SETTINGS_GROUP, self.i18n.WIDGET_SETTINGS_GROUP,
                          self.i18n.APPEARANCE_SETTINGS_GROUP, self.i18n.HARDWARE_MONITORING_GROUP,
                          self.i18n.NETWORK_INTERFACES_GROUP, self.i18n.ADVANCED_SETTINGS_GROUP):
                self.sidebar.addItem(QListWidgetItem(label))
            self.sidebar.currentRowChanged.connect(lambda *_: self._tint_sidebar_icons())
            self.sidebar.setCurrentRow(0)
            self._tint_sidebar_icons()
            for row in range(self.sidebar.count()):     # the full name, should it ever elide
                self.sidebar.item(row).setToolTip(self.sidebar.item(row).text())
            needed = self.sidebar.sizeHintForColumn(0) + 2 * self.sidebar.frameWidth() + 4
            self.sidebar.setFixedWidth(min(max(constants.layout.SIDEBAR_WIDTH, needed),
                                           constants.layout.SIDEBAR_MAX_WIDTH))
            sidebar_layout.addWidget(self.sidebar)
            main_layout.addWidget(sidebar_container)

            # --- Content Area ---
            content_widget = QWidget()
            content_widget.setObjectName("contentWidget")
            self._content_widget = content_widget
            content_layout = QVBoxLayout(content_widget)
            # Generous horizontal inset around the card column (Win11 insets its content well clear of the
            # sidebar + window edge); matches the window-width budget so cards keep their width as the
            # inset grows. Vertical margin stays tighter so the preview strip + buttons sit close.
            _cm = constants.layout.SETTINGS_CONTENT_MARGIN
            content_layout.setContentsMargins(_cm, constants.layout.MAIN_MARGIN,
                                              _cm, constants.layout.MAIN_MARGIN)
            content_layout.setSpacing(constants.layout.MAIN_SPACING)

            # Page-level H1 (the native Win11 Settings header) - fixed above the scrolling content, giving
            # the page identity + the top breathing room WinUI opens with. Updated on sidebar selection.
            self._page_title = QLabel()
            # The UI face's Display cut, one family ("Segoe UI Variable Display" is a cut of Segoe UI
            # Variable - the same file -, not a family Qt can match: asking for it loads every family).
            self._page_title.setFont(style_utils.font(("Display Semibold", 24, 600)))
            # Size + weight in the stylesheet too: the dialog's QSS sets a body font-size on every QLabel,
            # which beat setFont() and drew this H1 at 13 px (S9).
            self._page_title.setStyleSheet(
                f"color: {style_utils.semantic_colors()['text_primary']}; background: transparent;"
                f" font-size: 24px; font-weight: 600;")
            self._page_title.setContentsMargins(0, 4, 0, 6)
            try:   # seed from the initially-selected sidebar row (set before this label existed)
                self._page_title.setText(self.sidebar.item(max(0, self.sidebar.currentRow())).text())
            except Exception:
                pass
            content_layout.addWidget(self._page_title)

            self.stack = QStackedWidget()
            content_layout.addWidget(self.stack)

            # Pages are built LAZILY (memory plan, rc.7): one empty scroll area per sidebar row now, the
            # page itself when it is first shown or first used (_ensure_page). Opening Settings builds
            # only the page it opens on.
            self._built_pages: Dict[str, QWidget] = {}
            self._page_scrolls: List[QScrollArea] = []
            self._loading_page = False
            for _name in self._PAGE_NAMES:
                scroll = self._make_scroll()
                self._page_scrolls.append(scroll)
                self.stack.addWidget(scroll)
            # Safety net for Delete all history: if the worker never answers, give the button back.
            self._delete_timeout = QTimer(self)
            self._delete_timeout.setSingleShot(True)
            self._delete_timeout.setInterval(constants.timeouts.DB_DELETE_HISTORY_UI_TIMEOUT_MS)
            self._delete_timeout.timeout.connect(self._on_delete_timeout)

            # Hairline that anchors the fixed footer (preview + command buttons) below the scrolling
            # content - the native Win11 command-bar separator.
            footer_sep = QWidget()
            footer_sep.setObjectName("footerSep")
            footer_sep.setFixedHeight(1)
            footer_sep.setStyleSheet(
                f"#footerSep {{ background-color: {style_utils.semantic_colors()['card_stroke']}; }}")
            content_layout.addWidget(footer_sep)

            # --- Live preview strip (C5) - a faithful, inert render of the widget that
            # reflects the current settings as you change them, on a taskbar-like backdrop.
            # Uses the shared PreviewWidget keystone, so it matches the real widget exactly.
            try:
                preview_strip = QWidget()
                preview_strip.setObjectName("previewStrip")
                ps_layout = QHBoxLayout(preview_strip)
                ps_layout.setContentsMargins(12, 6, 12, 6)
                # Label the strip so it reads as a live preview of the taskbar widget, not a status bar.
                ps_label = QLabel(self.i18n.SETTINGS_PREVIEW_LABEL)
                ps_label.setStyleSheet(
                    f"color: {style_utils.semantic_colors()['text_secondary']}; background: transparent;")
                ps_layout.addWidget(ps_label)
                self._preview_label = ps_label   # recoloured on an accent strip (_paint_preview_backdrop)
                ps_layout.addStretch(1)
                self.preview_widget = PreviewWidget(self.config, self.i18n, width=300, height=40)
                ps_layout.addWidget(self.preview_widget)
                ps_layout.addStretch(1)
                # A subtle taskbar-ish backdrop so the preview reads as "on the taskbar" - in the
                # TASKBAR's theme (the Windows mode the colours resolve for), not the app mode.
                self._preview_strip = preview_strip
                self._paint_preview_backdrop()
                content_layout.addWidget(preview_strip)
            except Exception as e:
                self.logger.error("Could not build settings live-preview: %s", e, exc_info=True)
                self.preview_widget = None

            # --- Bottom Buttons (Support Bundle / Cancel / Save) ---
            button_layout = QHBoxLayout()
            self.export_log_button = QPushButton(self.i18n.EXPORT_SUPPORT_BUNDLE_BUTTON)
            self.export_log_button.setStyleSheet(style_utils.button_style())
            self.export_log_button.setToolTip(self.i18n.EXPORT_SUPPORT_BUNDLE_TOOLTIP)
            self.export_log_button.clicked.connect(self.export_support_bundle)
            button_layout.addWidget(self.export_log_button)
            button_layout.addStretch()
            self.cancel_button = QPushButton(self.i18n.CANCEL_BUTTON)
            self.cancel_button.setStyleSheet(style_utils.button_style())
            self.save_button = QPushButton(self.i18n.SAVE_BUTTON)
            self.save_button.setStyleSheet(style_utils.button_style(accent=True))
            # Save is the dialog's default (Enter on a switch saves). setDefault(True) is applied below,
            # once the button is in the dialog: before that it has no QDialog ancestor, Qt never
            # records it, and on show QDialog made the FIRST auto-default button - Export - the
            # default. Export and Cancel stay auto-default: Enter on a FOCUSED one presses that one.
            button_layout.addWidget(self.cancel_button)
            button_layout.addWidget(self.save_button)
            content_layout.addLayout(button_layout)

            content_widget.setMinimumWidth(300) 
            main_layout.addWidget(content_widget, stretch=1)
            self.save_button.setDefault(True)   # now inside the dialog: QDialog records it

            self.sidebar.currentRowChanged.connect(self._on_sidebar_selection_changed)
            self.cancel_button.clicked.connect(self._cancel_and_close)
            self.save_button.clicked.connect(self._save_and_close)

            self._ui_setup_done = True

            self.logger.debug(f"UI setup completed. Stack has {self.stack.count()} pages.")
        except Exception as e:
            self.logger.error(f"Error setting up UI: {e}", exc_info=True)
            QMessageBox.critical(
                self, self.i18n.ERROR_TITLE,
                self.i18n.ERROR_UI_SETUP_FAILED.format(error=str(e))
            )
            QTimer.singleShot(0, self.reject)

    def _sync_record_card(self, _on: bool = False) -> None:
        """Grey "Record hardware history" by the LIVE Hardware-page toggles - never by a config
        snapshot, which is stale once the user flips CPU/GPU in this session (S6). The battery hover
        toggle counts too: with CPU/GPU monitoring off it governs battery recording, and a user who
        switched the record card off could not switch it back on (#323 review). A page not built yet
        still shows what it loaded from, so its value is the dialog's config."""
        if not self._is_built("advanced"):
            return   # built later: _ensure_page syncs it then
        def on(page_name: str, attr: str, key: str) -> bool:
            if self._is_built(page_name):
                return getattr(self._built_pages[page_name], attr).isChecked()
            return bool(self.config.get(key, False))
        # RAM history is recorded on its own switch (2.2.1), so it counts too. VRAM does not: it is
        # never recorded (core/controller.py, "No VRAM history"), so it alone would show On for nothing.
        self.advanced_page.set_hardware_monitoring_active(
            on("hardware", "monitor_cpu", "monitor_cpu_enabled")
            or on("hardware", "monitor_gpu", "monitor_gpu_enabled")
            or on("hardware", "monitor_ram", "monitor_ram_enabled")
            or on("general", "power_display", "power_display_enabled"))

    # --- Lazy pages ---------------------------------------------------------------------------------
    # Sidebar / stack order. A page is built the first time it is shown or used (any access to its
    # attribute builds it), loaded from the dialog's config, and wired up then. Until then it holds
    # exactly what it would have loaded, so get_settings() takes its keys from self.config unchanged.
    _PAGE_NAMES = ("general", "widget", "appearance", "hardware", "interfaces", "advanced")

    def _is_built(self, name: str) -> bool:
        return name in getattr(self, "_built_pages", {})

    def _construct_page(self, name: str) -> QWidget:
        s = self._schedule_settings_update
        if name == "general":
            return GeneralPage(self.i18n, s)
        if name == "widget":
            return WidgetPage(self.i18n, s, self._open_color_dialog,
                              placement_scale_provider=self._placement_scale)
        if name == "appearance":
            return AppearancePage(self.i18n, s, self._open_font_dialog, self._open_color_dialog)
        if name == "hardware":
            return HardwarePage(self.i18n, s, self._open_color_dialog, lhm_status_provider=self._lhm_status,
                                temp_setup_callback=self._open_temp_setup,
                                sensor_source_provider=self._sensor_sources)
        if name == "interfaces":
            return InterfacesPage(self.i18n, self.available_interfaces, s,
                                  primary_interface=self.primary_interface)
        if name == "advanced":
            return AdvancedPage(
                self.i18n, s,
                reset_page_callback=self._reset_advanced_page,
                reset_all_callback=self._reset_all_to_defaults,
                delete_history_callback=self._delete_all_history,
                history_path_callback=self._history_db_path,
                notify_callback=self._notify_backup_result,
            )
        raise KeyError(name)

    def _placement_scale(self, info) -> Optional[float]:
        """The scale the main widget's placement converts ``info``'s physical rects with
        (PositionManager.placement_scale, #695), or None when it can't be read - the Widget page's
        pin check then falls back to the taskbar's own scale."""
        try:
            pm = getattr(self.parent_widget, "position_manager", None)
            scale = pm.placement_scale(info) if pm is not None else None
        except Exception:
            return None
        if isinstance(scale, (int, float)) and not isinstance(scale, bool) and scale > 0:
            return float(scale)
        return None

    def _ensure_page(self, name: str) -> QWidget:
        """The page ``name``, built (and loaded and wired) on first use."""
        built = self._built_pages
        if name in built:
            return built[name]
        page = self._construct_page(name)
        built[name] = page
        self._fill_scroll(self._page_scrolls[self._PAGE_NAMES.index(name)], page)
        self._load_page(name)
        self._wire_page(name, page)   # after the load, as before (its signals would echo the load)
        self._fit_width_to_page(page)
        if name in ("advanced", "hardware", "general"):
            self._sync_record_card()
        if name == "advanced":
            self._refresh_metrics_status()
        if name == "widget":   # its display-mode note, from the preview as it stands
            try:
                pv = getattr(self, "preview_widget", None)
                page.set_display_mode_note(self._display_mode_note_kind(
                    self.get_settings() or self.config, pv.side_fit if pv is not None else None))
            except Exception as e:
                self.logger.debug("display-mode note not set: %s", e)
        if name in ("appearance", "widget"):   # its accent-taskbar note, from the settings as they stand
            self._sync_accent_notes()
        self._snapshot_baseline(name)
        return page

    def _wire_page(self, name: str, page: QWidget) -> None:
        """The cross-page and dialog hookups a page needs, made when it is built."""
        if name in ("general", "widget", "appearance", "interfaces", "hardware"):
            page.layout_changed.connect(self._adjust_size_and_reposition)
        if name == "appearance":
            units, colors = page.units_section, page.colors_section
            units.speed_units.currentIndexChanged.connect(
                lambda _i: colors.set_unit_type(units.current_unit_type()))
        if name == "hardware":
            # The Record-hardware-history card greys out live as CPU/GPU monitoring is switched.
            page.monitor_cpu.toggled.connect(self._sync_record_card)
            page.monitor_gpu.toggled.connect(self._sync_record_card)
            page.monitor_ram.toggled.connect(self._sync_record_card)
            # Enabling a hardware monitor nudges the Widget page out of network-only (display-mode
            # lives there), so the freshly-enabled stat is actually visible.
            try:
                page.hardware_enabled.connect(lambda: self.widget_page.ensure_hardware_visible())
            except Exception:
                pass
        if name == "general":
            # The battery hover toggle counts too (#323) - see _sync_record_card.
            page.power_display.toggled.connect(self._sync_record_card)

    def _load_page(self, name: str) -> None:
        """Load one built page from the dialog's config. A page that fails is remembered, and
        get_settings() leaves its keys at their loaded values instead of reading them back from
        half-initialised controls (C1)."""
        page = self._built_pages[name]
        failed = getattr(self, "_failed_pages", None)
        if failed is None:
            failed = self._failed_pages = set()
        failed.discard(name)
        self._loading_page = True   # loading changes nothing: no live-apply round trip
        try:
            if name == "general":
                page.load_settings(self.config, self.startup_enabled_initial_state)
            else:
                page.load_settings(self.config)   # Appearance includes its units + colours sections
        except Exception as e:
            failed.add(name)
            self.logger.error("Settings page '%s' failed to load; its settings will be kept as "
                              "they are on Save: %s", name, e, exc_info=True)
        finally:
            self._loading_page = False

    def _fit_width_to_page(self, page: QWidget) -> None:
        """A page built after the window was sized: widen the window if this page's floor needs it,
        so no page ever scrolls sideways (the __init__ sizing measured only the pages built then)."""
        chrome_w = getattr(self, "_chrome_w", None)
        if chrome_w is None:
            return   # still in __init__: its sizing pass measures this page
        try:
            floor_w = page.minimumSizeHint().width()
            if floor_w <= self._floor_w:
                return
            self._floor_w = floor_w
            need = chrome_w + floor_w
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                need = min(need, screen.availableGeometry().width())
            if need > self.minimumWidth():
                self.setMinimumWidth(need)
            if self.width() < need:
                self.resize(need, self.height())
                self._adjust_size_and_reposition()
        except Exception as e:
            self.logger.debug("Fitting the window to a new page failed: %s", e)

    general_page = property(lambda self: self._ensure_page("general"))
    widget_page = property(lambda self: self._ensure_page("widget"))
    appearance_page = property(lambda self: self._ensure_page("appearance"))
    hardware_page = property(lambda self: self._ensure_page("hardware"))
    interfaces_page = property(lambda self: self._ensure_page("interfaces"))
    advanced_page = property(lambda self: self._ensure_page("advanced"))
    # The old Color Coding + Display(Units) pages are sections INSIDE Appearance; these keep the
    # color-picker routing + Force-MB rule reaching the same objects.
    colors_page = property(lambda self: self.appearance_page.colors_section)
    units_page = property(lambda self: self.appearance_page.units_section)

    @staticmethod
    def _make_scroll() -> QScrollArea:
        """A frameless, transparent scroll area for a settings page (filled by _fill_scroll)."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        # Let the dark content background show through the scroll region so cards FLOAT on it (the page
        # otherwise renders an opaque mid-gray that the cards blend into - the "cards section is a
        # different shade" bug). Mirrors how the Monitor's Overview scroll content is made transparent.
        scroll.viewport().setAutoFillBackground(False)
        return scroll

    @staticmethod
    def _fill_scroll(scroll: QScrollArea, page: QWidget) -> None:
        page.setStyleSheet("background: transparent;")   # cards/inputs keep their own fill (more specific)
        scroll.setWidget(page)
        # Scrolling the page should scroll it - not change the slider/combo/spin box the cursor
        # happens to pass over. The guard forwards stray wheel events to this scroll area.
        from netspeedtray.utils.components import install_wheel_guard
        install_wheel_guard(page)

    def _init_ui_state(self) -> None:
        """Loads current configuration into all UI elements and restores window position."""
        self.logger.debug("Initializing UI state from config...")
        # Each page loads on its own (C1): one page raising used to abort the whole load, leaving
        # every LATER page on its blank constructor defaults - and Save then wrote those blanks over
        # ~25 real settings. A page that fails is remembered, and get_settings() leaves its keys at
        # their loaded values instead of reading them back from half-initialised controls.
        # Only the pages built so far are loaded (the rest load from self.config when they are built);
        # on the first call none is: the page the dialog opens on is built here.
        self._failed_pages = set()
        if not self._built_pages:
            self._ensure_page(self._PAGE_NAMES[max(0, self.sidebar.currentRow())])
        else:
            for name in list(self._built_pages):
                self._load_page(name)
            self._sync_record_card()
            for name in list(self._built_pages):
                self._snapshot_baseline(name)
        try:
            self._refresh_metrics_status()

            # Seed the live preview from the loaded config.
            self._update_preview(self.config)

            # Restore window position via the shared helper so reopen is multi-monitor
            # safe and consistent with the first-open path. This runs on every reopen
            # (reset_with_config -> _init_ui_state), where the __init__ auto-size restore
            # does not. The old hand-rolled clamp used self.screen(), which reports the
            # primary screen for a not-yet-shown window and yanked secondary-monitor
            # positions back to primary.
            restore_window_position(self, self.config, "settings_window_pos")

        except Exception as e:
             self.logger.error(f"Error initializing UI state: {e}", exc_info=True)

    def _connect_signals(self) -> None:
        """Page hookups are made per page as it is built (_wire_page)."""

    def _step_page(self, delta: int) -> None:
        """Ctrl+Tab / Ctrl+PgDn (+1) and Ctrl+Shift+Tab / Ctrl+PgUp (-1): the next / previous page,
        wrapping - the keyboard way through the sidebar (S4)."""
        n = self.sidebar.count()
        if n:
            self.sidebar.setCurrentRow((max(0, self.sidebar.currentRow()) + delta) % n)

    def _on_sidebar_selection_changed(self, row: int) -> None:
        """Handles sidebar row changes to switch the stacked page + retitle the page header."""
        if 0 <= row < len(self._PAGE_NAMES):
            try:
                self._ensure_page(self._PAGE_NAMES[row])   # built on first visit
            except Exception as e:
                self.logger.error("Building settings page %s failed: %s", row, e, exc_info=True)
        self.stack.setCurrentIndex(row)
        try:
            item = self.sidebar.item(row)
            if item is not None and hasattr(self, "_page_title"):
                self._page_title.setText(item.text())
        except Exception:
            pass

    def _tint_sidebar_icons(self) -> None:
        """Re-render each sidebar glyph in the right color (a QIcon pixmap can't be tinted by QSS):
        accent on the selected row to match the accent indicator bar, text_secondary on the rest."""
        try:
            c = style_utils.semantic_colors()
            accent = style_utils.get_accent_color().name()
            current = self.sidebar.currentRow()
            for i, cp in enumerate(getattr(self, "_sidebar_icons", [])):
                item = self.sidebar.item(i)
                if item is not None:
                    item.setIcon(style_utils.fluent_icon(cp, 16, accent if i == current else c["text_secondary"]))
        except Exception as e:
            self.logger.debug("sidebar icon tint failed: %s", e)

    def navigate_to_page(self, index: int) -> None:
        """Select a settings page by sidebar index (e.g. deep-link to Hardware). Selecting the
        sidebar row drives the stacked page via _on_sidebar_selection_changed."""
        try:
            if self.sidebar is not None and 0 <= index < self.sidebar.count():
                self.sidebar.setCurrentRow(index)
        except Exception as e:
            self.logger.debug("navigate_to_page(%s) failed: %s", index, e)

    # --- Deep links (2.2.2 D4): a page + the control to land on ------------------------------------------
    # Page ids are the stable internal names (_PAGE_NAMES), not the sidebar labels, so a renamed page
    # ("Network interfaces" -> "Network", D7) keeps every link working. "network" is the user-facing alias.
    _PAGE_ALIASES = {"network": "interfaces"}

    def page_index(self, page) -> int:
        """Sidebar index for ``page`` - an index, or a page id ("hardware", "network", ...). -1 if unknown."""
        if isinstance(page, int):
            return page if 0 <= page < len(self._PAGE_NAMES) else -1
        name = self._PAGE_ALIASES.get(str(page), str(page))
        return self._PAGE_NAMES.index(name) if name in self._PAGE_NAMES else -1

    def open_page(self, page, anchor_key: Optional[str] = None) -> bool:
        """Show ``page`` and, with ``anchor_key``, scroll to, outline and focus the control(s) the page
        names for it (each page's ``anchor_widgets(key)``). A collapsed expander on the way is opened -
        unless its header is the feature's own on/off switch: opening it would turn that feature ON,
        and a deep link never changes a setting, so the header is the landing spot then. Returns True
        when the anchor was found (the page is shown either way)."""
        index = self.page_index(page)
        if index < 0:
            self.logger.debug("open_page: unknown page %r", page)
            return False
        self.navigate_to_page(index)
        self._last_anchor = (None, [])
        if not anchor_key:
            return False
        try:
            built = self._ensure_page(self._PAGE_NAMES[index])
            finder = getattr(built, "anchor_widgets", None)
            controls = [w for w in (finder(anchor_key) if finder else []) if w is not None]
        except Exception as e:
            self.logger.debug("open_page: anchor %r on %r failed: %s", anchor_key, page, e)
            controls = []
        if not controls:
            self.logger.debug("open_page: no anchor %r on page %r", anchor_key, page)
            return False
        targets = []
        for control in controls:
            target = self._anchor_target(control)
            if target not in targets:
                targets.append(target)
        self._last_anchor = (anchor_key, targets)
        scroll = self._page_scrolls[index]
        from netspeedtray.utils.components import flash_highlight
        # One calm landing mark, on the first card only (the CPU switch, for "hardware_monitoring"): a
        # tint on every card of a group read as three focus rings at once (UX review). The rest of the
        # group sits right below it.
        flash_highlight(targets[0])
        self._focus_anchor(targets[0], controls[0])
        self._scroll_to_anchor(scroll, targets[0])
        # Once more after the layout settles: a page built just now (or an expander just opened) has no
        # final geometry until the event loop has run. The timer is the dialog's child, so a dialog
        # closed (and destroyed) first takes it along.
        settle = QTimer(self)
        settle.setSingleShot(True)
        settle.timeout.connect(lambda s=scroll, t=targets[0]: self._scroll_to_anchor(s, t))
        settle.timeout.connect(settle.deleteLater)
        settle.start(0)
        return True

    @staticmethod
    def _anchor_target(control: QWidget) -> QWidget:
        """What to outline for ``control``: its setting card, or the header of an expander anchor.

        Collapsed expanders on the way - ``control`` itself included - are opened, so the control is on
        screen. Except one whose header is the feature's own on/off switch: its body shows only while
        the feature is ON, so opening it would change a setting. Then the outermost such header is the
        landing spot, and nothing is opened."""
        from netspeedtray.utils.components import SettingExpander
        chain = []
        node = control
        while node is not None:
            if isinstance(node, SettingExpander):
                chain.append(node)
            node = node.parentWidget()
        switched_off = [e for e in chain if e.hasHeaderToggle() and not e.isExpanded()]
        if switched_off:
            return switched_off[-1].header()
        for expander in chain:
            if not expander.isExpanded():
                expander.setExpanded(True)
        node = control
        while node is not None:
            if node.objectName() in ("settingCard", "expanderHeader"):
                return node
            if isinstance(node, SettingExpander):
                return node.header()
            node = node.parentWidget()
        return control

    @staticmethod
    def _focus_anchor(target: QWidget, control: QWidget) -> None:
        """Keyboard focus on the control (a screen reader announces the setting it landed on); the
        target's first Tab stop when the control itself is hidden, disabled or takes no focus; and when
        the whole card is disabled (a grayed switch), its nearest enabled container - the page - so focus
        leaves the sidebar and the next Tab goes into the page, at the card."""
        tab = Qt.FocusPolicy.TabFocus.value
        for w in [control] + control.findChildren(QWidget) + [target] + target.findChildren(QWidget):
            if (w.focusPolicy().value & tab) and w.isVisibleTo(w.window()) and w.isEnabled():
                w.setFocus(Qt.FocusReason.OtherFocusReason)
                # a switch shows its keyboard focus ring now (the window may not be active yet)
                node = w
                while node is not None and not hasattr(node, "show_keyboard_focus"):
                    node = node.parentWidget()
                if node is not None:
                    node.show_keyboard_focus()
                return
        node = target
        while node is not None and not node.isEnabled():
            node = node.parentWidget()
        if node is not None:
            node.setFocus(Qt.FocusReason.OtherFocusReason)

    def _scroll_to_anchor(self, scroll: QScrollArea, target: QWidget) -> None:
        try:
            from PyQt6 import sip
            if sip.isdeleted(scroll) or sip.isdeleted(target):
                return
            scroll.ensureWidgetVisible(target, 0, constants.styles.SPACE_L)
        except Exception as e:
            self.logger.debug("scroll to anchor failed: %s", e)

    def _adjust_size_and_reposition(self) -> None:
        """Ensures dialog stays within screen bounds after layout changes."""
        screen = self.screen()
        if not screen:
            return
        avail = screen.availableGeometry()
        geo = self.geometry()
        x = max(avail.left(), min(geo.x(), avail.right() - geo.width()))
        y = max(avail.top(), min(geo.y(), avail.bottom() - geo.height()))
        if x != geo.x() or y != geo.y():
            self.move(x, y)

    def _schedule_settings_update(self) -> None:
        """Starts the throttle timer to emit settings_changed. Not once the dialog is hidden: a dialog
        kept alive after Cancel (a backup still running) still gets a field's editingFinished on focus
        out, which restarted the timer _revert_live_preview had stopped and re-applied the cancelled
        values live."""
        if not self._ui_setup_done or getattr(self, "_loading_page", False) or not self.isVisible(): return
        self._update_timer.start()

    def _emit_settings_changed_throttled(self) -> None:
        """Emits the signal settings_changed with the current configuration - only while the dialog is
        on screen (see _schedule_settings_update)."""
        if not self.isVisible():
            return
        current_settings = self.get_settings()
        self._update_preview(current_settings)
        self.settings_changed.emit(self._for_widget(current_settings))
        # The emit applied the settings synchronously (incl. starting/stopping the metrics endpoint),
        # so the endpoint's status now describes what the user just chose.
        self._refresh_metrics_status()

    def _lhm_status(self):
        """(status, port) of the running LibreHardwareMonitor client, for Settings > Hardware."""
        mt = getattr(self.parent_widget, "monitor_thread", None)
        status, port = getattr(mt, "lhm_status", None), getattr(mt, "lhm_port", None)
        return (status, port) if isinstance(status, str) and isinstance(port, int) else None

    def _sensor_sources(self):
        """(cpu, gpu): can anything supply each device's temperature / power? (#609, the widget's
        verdicts; None = not known yet) - for Settings > Hardware's "no sensor source" bar."""
        w = self.parent_widget
        return tuple(v if isinstance(v, bool) else None
                     for v in (getattr(w, "cpu_sensor_source", None), getattr(w, "gpu_sensor_source", None)))

    def _open_temp_setup(self, step: int = 1) -> None:
        """Settings > Hardware's "How to set it up" / "How to turn it on" (D6): the temperature setup
        dialog, modal over Settings, at ``step``, for the port in the page's field. No "Don't remind me"
        box here - the user asked for it."""
        try:
            from netspeedtray.views.temp_onboarding_dialog import TempOnboardingDialog
            page = getattr(self, "hardware_page", None)
            port = int(page.lhm_port.value()) if page is not None else constants.lhm.HTTP_PORT
            TempOnboardingDialog(self.i18n, self, lhm_port=port, focus_step=step, show_remind=False,
                                 status_provider=self._lhm_status_for_setup).exec()
        except Exception as e:
            self.logger.error("Could not open the temperature setup: %s", e, exc_info=True)

    def _lhm_status_for_setup(self):
        """The LHM status the setup dialog follows live (D6): only when it describes the port in the
        Hardware page's field."""
        result = self._lhm_status()
        page = getattr(self, "hardware_page", None)
        if not result or page is None or result[1] != int(page.lhm_port.value()):
            return None
        return result[0]

    def _refresh_metrics_status(self) -> None:
        """Show the local metrics endpoint's live status (listening / port in use) under its address."""
        try:
            from netspeedtray.core.metrics_endpoint import EndpointStatus
            if not self._is_built("advanced"):
                return   # shown when the page is built (_ensure_page)
            ep = getattr(self.parent_widget, "metrics_endpoint", None)
            status = getattr(ep, "status", None) if ep is not None else None
            self.advanced_page.set_metrics_endpoint_status(
                status if isinstance(status, EndpointStatus) else None)
        except Exception as e:
            self.logger.debug("metrics endpoint status unavailable: %s", e)

    def _update_preview(self, settings: Dict[str, Any]) -> None:
        """Refresh the live-preview strip to reflect the current (merged) settings."""
        pv = getattr(self, "preview_widget", None)
        if pv is None:
            return
        try:
            # Preview parity on a side (LEFT/RIGHT) taskbar: as wide as the bar, laid out as there.
            pv.set_bar_width(self._docked_side_bar_width())
            merged = {**self.config, **(settings or {})}
            pv.set_config(merged)
            if self._is_built("widget"):
                self._built_pages["widget"].set_display_mode_note(self._display_mode_note_kind(merged, pv.side_fit))
        except Exception as e:
            self.logger.debug("preview update failed: %s", e)
        self._sync_accent_notes(settings)

    def _sync_accent_notes(self, settings: Optional[Dict[str, Any]] = None) -> None:
        """The accent-taskbar notes (#556) on the built Appearance / Widget pages: each shown, right under
        its colour rows, while the widget - painting these settings - swaps one of those colours for a
        readable text colour (color_scheme.accent_swapped), the swap the paint-time guard used to make
        silently."""
        try:
            if not (self._is_built("appearance") or self._is_built("widget")):
                return
            merged = {**self.config, **(settings if settings is not None else (self.get_settings() or {}))}
            swapped = set(color_scheme.accent_swapped(merged))
            if self._is_built("appearance"):
                self._built_pages["appearance"].set_accent_notes(swapped)
            if self._is_built("widget"):
                self._built_pages["widget"].mini_graph_section.set_accent_notes(swapped)
        except Exception as e:
            self.logger.debug("accent-taskbar notes not set: %s", e)

    @staticmethod
    def _display_mode_note_kind(settings: Dict[str, Any], side_fit) -> Optional[str]:
        """Which note goes under Widget > Display Mode (WidgetPage.set_display_mode_note). The
        hover-card switch wins on every edge - it is the reason the bar shows network only, and the
        more specific explanation on a side bar too; else the side-bar note when a docked side bar
        has no room for the hardware; else none."""
        from netspeedtray.utils.helpers import hardware_in_hover_card_active
        if hardware_in_hover_card_active(settings):
            return "hover_card"
        if side_fit is not None and side_fit.hides_hardware:
            return "side_bar"
        return None

    def _docked_side_bar_width(self) -> Optional[int]:
        """The live widget's width when it is docked to a side taskbar (it is exactly the bar's
        thickness there), else None."""
        w = self.parent_widget
        try:
            if getattr(w, "_cached_layout_mode", None) == "vertical" and int(w.width()) > 0:
                return int(w.width())
        except Exception:
            pass
        return None

    def _pages(self) -> list:
        """The pages whose controls hold real values, in sidebar order (the Appearance page includes
        the embedded units + colour sections). A page that failed to load is left out: its keys are
        never written from controls that never received them (C1)."""
        failed = getattr(self, "_failed_pages", set())
        built = getattr(self, "_built_pages", None)
        if built is None:   # a stand-in object with plain page attributes (tests)
            return [page for name, page in (
                ("general", self.general_page), ("widget", self.widget_page),
                ("appearance", self.appearance_page), ("hardware", self.hardware_page),
                ("interfaces", self.interfaces_page), ("advanced", self.advanced_page),
            ) if name not in failed]
        # Only BUILT pages: an unbuilt one never left its loaded state, so its keys are self.config's
        # (get_settings starts from that copy) - never a constructor's defaults.
        return [built[name] for name in self._PAGE_NAMES if name in built and name not in failed]

    def _for_widget(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        """What Save, Cancel and the live preview send to the widget: ``settings`` WITHOUT the app-state
        keys (RESET_ALL_KEEPS) that no page owns. The dialog's snapshots are from when it opened, and
        the app keeps writing its state meanwhile - a one-time notice shown while Settings is open
        (first_run_tip_shown, last_seen_version), a nudge, update bookkeeping, a drag of the widget.
        Sending the snapshot back would undo those (2.2.2 D1/D2 review M1). Keys a page shows (e.g.
        start_with_windows) still go through: they are the user's edit."""
        keeps = self.unowned_app_state_keys()
        return {k: v for k, v in settings.items() if k not in keeps}

    def unowned_app_state_keys(self) -> set:
        """The app-state keys (RESET_ALL_KEEPS) no built page owns - the ones whose truth is the LIVE
        config while this dialog is open, never its snapshots. Shared by _for_widget and the main
        widget's save_config_keys (integration 2.2.2: #592's save filter x #597's Monitor saves)."""
        owned = set()
        for page in self._pages():
            try:
                owned |= set(page.get_settings())
            except Exception:
                continue
        return set(SettingsDialog.RESET_ALL_KEEPS) - owned

    def _build_all_pages(self) -> None:
        for name in self._PAGE_NAMES:
            self._ensure_page(name)

    def get_settings(self) -> Dict[str, Any]:
        """Collects settings from all pages."""
        try:
            settings = self.config.copy()
            for page in self._pages():
                settings.update(page.get_settings())

            # Save current window position
            settings["settings_window_pos"] = {"x": self.pos().x(), "y": self.pos().y()}
            
            # No colour bookkeeping: the theme never writes the config (each themed colour is a
            # dark/light pair, resolved by the renderer), so what the fields show is what is saved.
            return settings
        except Exception as e:
            self.logger.error(f"Error collecting settings: {e}", exc_info=True)
            return {}

    # --- Callbacks ---

    def _make_font_picker(self, initial_font: QFont, target: str = "main"):
        """Our own font picker (memory plan 2.2), preselected on the page's current family / weight /
        size. Not QFontDialog: that one loads the styles of every installed font (~38 MB)."""
        from netspeedtray.views.settings.font_picker import FontPickerDialog
        page = self.appearance_page
        if target == "main":
            size, weight = int(page.font_size.value()), page.current_weight()
        else:
            size, weight = int(page.arrow_font_size.value()), None
        return FontPickerDialog(self.i18n, initial_font.family(), size, weight,
                                preview_config=self.get_settings() or self.config,
                                target=target, parent=self)

    def _open_font_dialog(self, initial_font: QFont, target: str = "main") -> None:
        picker = self._make_font_picker(initial_font, target)
        try:
            if picker.exec() == QDialog.DialogCode.Accepted and picker.selected_family():
                if target == "main":
                    self.appearance_page.apply_font_choice(
                        picker.selected_family(), picker.selected_size(), picker.selected_weight())
                else:
                    self.appearance_page.apply_arrow_font_choice(
                        picker.selected_family(), picker.selected_size())
        finally:
            picker.deleteLater()

    def _paint_preview_backdrop(self) -> None:
        """The preview strip's backdrop follows the Windows (taskbar) mode, like the colours drawn on
        it: with Windows dark and apps light (a common Win11 'Custom' mode), an app-mode backdrop put
        the dark-taskbar colours on a light strip."""
        strip = getattr(self, "_preview_strip", None)
        if strip is None:
            return
        c = constants.color.PREVIEW_STRIP_LIGHT if color_scheme.shell_is_light() else constants.color.PREVIEW_STRIP_DARK
        # On an accent-coloured taskbar the strip is that bar's shade - the one the widget's colours are
        # judged against (#556) - so a colour the guard swaps, or a custom label colour that is hard to
        # read there, shows as it will on the taskbar instead of on a neutral grey.
        label_color = style_utils.semantic_colors()['text_secondary']
        app = color_scheme.appearance()
        if app.accent_on and app.accent_bar and not app.high_contrast:
            c = app.accent_bar
            # The app theme's muted grey can vanish on the bar's shade (a light app on a dark accent).
            label_color = max((constants.color.WHITE, constants.color.TEXT_LIGHT),
                              key=lambda t: color_scheme.contrast_ratio(t, c))
        strip.setStyleSheet(f"#previewStrip {{ background: {c}; border-radius: 6px; }}")
        label = getattr(self, "_preview_label", None)
        if label is not None:
            label.setStyleSheet(f"color: {label_color}; background: transparent;")

    def on_taskbar_theme_changed(self) -> None:
        """A Windows Light/Dark flip (called by the widget after the theme manager refreshed the flag):
        repaint the preview strip in the new taskbar theme and its colours."""
        self._paint_preview_backdrop()
        preview = getattr(self, "preview_widget", None)
        if preview is not None:
            try:
                preview.set_config(self.get_settings() or self.config)   # re-resolves the colour pairs
            except Exception as e:
                self.logger.debug("Preview refresh after a theme flip failed: %s", e)
        self._sync_accent_notes()

    def _color_pages(self) -> list:
        """The sections that hold colour fields, most specific first (Appearance's get_settings also
        carries its embedded Color coding section's keys)."""
        b = self._built_pages   # the colour button that asked is on a built page; never build the rest
        out = []
        if "appearance" in b:
            out += [b["appearance"].colors_section, b["appearance"]]
        if "hardware" in b:
            out.append(b["hardware"])
        if "widget" in b:
            out.append(b["widget"].mini_graph_section)
        return out

    def _open_color_dialog(self, key_name: str) -> None:
        """Pick a colour for config key ``key_name`` (e.g. ``high_speed_color_light``) and show it in the
        field of the section that owns the key - the first whose get_settings() has it. Every section
        takes the full key in set_color_input (the old ``key.replace("_color", "")`` convention could not
        express the _dark / _light suffixes)."""
        page = next((pg for pg in self._color_pages() if key_name in pg.get_settings()), None)
        if page is None:   # asked for a field on a page not built yet: build them, then look again
            self._build_all_pages()
            page = next((pg for pg in self._color_pages() if key_name in pg.get_settings()), None)
        if page is None:
            self.logger.warning("No settings section owns colour key %r", key_name)
            return
        initial_hex = page.get_settings().get(key_name, "#FFFFFF")

        color = QColorDialog.getColor(QColor(initial_hex), self, self.i18n.SELECT_COLOR_TITLE)
        if color.isValid():
            page.set_color_input(key_name, color.name().upper())
            self._schedule_settings_update()

    def export_support_bundle(self) -> None:
        """Exports a sanitized bundle (logs + config + system info) for bug reports."""
        self.logger.info("Support bundle export requested.")
        try:
            default_name = (
                f"NetSpeedTray_Support_"
                f"{__import__('datetime').datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
            )
            from pathlib import Path
            default_dir = Path.home() / "Desktop"
            default_path = str(default_dir / default_name) if default_dir.exists() else default_name

            dest_path, _ = QFileDialog.getSaveFileName(
                self,
                self.i18n.EXPORT_SUPPORT_BUNDLE_TITLE,
                default_path,
                f"{self.i18n.STATS_DETAIL_EXPORT_ZIP_LABEL} (*.zip)",   # shared with the stats export
            )

            if not dest_path:
                return

            written = build_support_bundle(
                destination_zip=Path(dest_path),
                config=self.config,
            )
            self.logger.info("Support bundle written to %s", written)
            # The next step is attaching the zip to an issue, so offer to show it in Explorer.
            box = QMessageBox(QMessageBox.Icon.Information, self.i18n.SUCCESS_TITLE,
                              self.i18n.SUPPORT_BUNDLE_SUCCESS_MESSAGE.format(file_path=str(written)),
                              parent=self)
            open_btn = box.addButton(self.i18n.STATS_DETAIL_OPEN_FOLDER, QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Ok)
            box.exec()
            if box.clickedButton() is open_btn:
                reveal_in_explorer(str(written))
        except Exception as e:
            self.logger.error("Failed to export support bundle: %s", e, exc_info=True)
            QMessageBox.critical(
                self,
                self.i18n.ERROR_TITLE,
                self.i18n.SUPPORT_BUNDLE_ERROR_MESSAGE.format(error=str(e)),
            )

    def update_interface_list(self, new_interfaces: List[str],
                              primary_interface: Optional[str] = None) -> None:
        """Updates the list of available network interfaces and the marked primary one (None
        clears the mark - no route right now)."""
        self.available_interfaces = new_interfaces
        self.primary_interface = primary_interface
        if self._is_built("interfaces"):
            # Read what the page shows NOW, before the rebuild throws its checkboxes away (S2): reading
            # after it found no boxes ticked, so re-opening Settings while it was open (tray, Monitor
            # "Set a limit" link) emptied selected_interfaces and a Save made the widget show 0.
            current = self.get_settings() or self.config
            self.interfaces_page.update_interface_list(new_interfaces, primary_interface)
            self.interfaces_page.load_settings(current)

    def reset_with_config(self, config: Dict[str, Any], is_startup_enabled: bool,
                          keep_baseline: bool = False) -> None:
        """Resets the UI state with a new configuration dictionary. ``keep_baseline`` (Reset all) keeps
        the pre-dialog config as what Cancel restores (S5); a fresh open replaces it."""
        self.config = config.copy()
        if not keep_baseline:
            self.original_config = config.copy()
            self.startup_enabled_initial_state = is_startup_enabled
            self._page_baselines = {}
            self._baselines_frozen = False
        else:
            self._baselines_frozen = True   # Reset all: unsaved until Save, whatever the pages now show
        self._init_ui_state()

    def _reset_advanced_page(self) -> None:
        """Reset only the Advanced page's settings to their defaults (C6)."""
        defaults = constants.config.defaults.DEFAULT_CONFIG
        cfg = self.config.copy()
        for k in self.advanced_page.get_settings():
            if k in defaults:
                cfg[k] = defaults[k]
        self.advanced_page.load_settings(cfg)
        self._sync_record_card()   # load_settings greyed it from the stale snapshot (S6)
        self._schedule_settings_update()

    def _reset_all_to_defaults(self) -> None:
        """Reset every setting to factory defaults (after confirmation); history is kept (C6)."""
        resp = QMessageBox.question(
            self, self.i18n.RESET_ALL_CONFIRM_TITLE,
            self.i18n.RESET_ALL_CONFIRM_TEXT,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if resp != QMessageBox.StandardButton.Yes:
            return
        factory = constants.config.defaults.DEFAULT_CONFIG
        # Reset every SETTING - the keys the pages own plus RESET_ALL_HIDDEN, the settings no page
        # shows (2.1.7 reset them too; without Reset all the user has no way back to their defaults)
        # - and keep RESET_ALL_KEEPS, the app's state, as it is. test_rc_settings_fixes requires every
        # DEFAULT_CONFIG key to be in one of the three, so a new key forces a decision.
        owned = set(self.RESET_ALL_HIDDEN)
        self._build_all_pages()   # every page's keys are needed (rare action)
        for page in self._pages():
            owned |= set(page.get_settings())
        owned -= set(self.RESET_ALL_KEEPS)
        reset = dict(self.config)
        for k in owned:
            if k in factory:
                reset[k] = factory[k]
        # keep_baseline: Cancel after Reset all restores the config the dialog opened with (S5), and
        # the window-position save on Cancel then writes THAT, not the defaults, to disk.
        self.reset_with_config(reset, self.startup_enabled_initial_state, keep_baseline=True)
        self._schedule_settings_update()

    def _confirm_delete_history(self) -> Optional[bool]:
        """The destructive-action confirmation. Returns None if cancelled, else whether the user also
        ticked "reset this period's data usage" (unchecked by default: the odometer is the data cap's
        billing source, D5, and is the one thing here that history retention never touches)."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.i18n.DELETE_HISTORY_CONFIRM_TITLE)
        box.setText(self.i18n.DELETE_HISTORY_CONFIRM_TEXT)
        # Said plainly: after a delete the cap still reads e.g. "120 of 200 GB" while "This month"
        # (computed from the now-empty speed history) drops to ~0 - by design, not a bug.
        box.setInformativeText(self.i18n.DELETE_HISTORY_USAGE_NOTE)
        usage = QCheckBox(self.i18n.DELETE_HISTORY_INCLUDE_USAGE)
        usage.setChecked(False)
        box.setCheckBox(usage)
        delete_btn = box.addButton(self.i18n.DELETE_HISTORY_CONFIRM_BUTTON,
                                   QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton(self.i18n.CANCEL_BUTTON, QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        if box.clickedButton() is not delete_btn:
            return None
        return usage.isChecked()

    def _history_db_path(self):
        """The live history file for Settings > Advanced > Back up history (#334), or None."""
        ws = getattr(self.parent_widget, "widget_state", None)
        return getattr(ws, "history_db_path", None) if ws is not None else None

    def _notify_backup_result(self, title: str, body: str, path) -> None:
        """A backup that finished while Settings was closed: the widget's non-focus flyout (#334)."""
        notify = getattr(self.parent_widget, "show_backup_notice", None)
        if notify is not None:
            notify(title, body, path)

    def _delete_all_history(self) -> None:
        """Settings > Advanced > Delete all history (2.2 item C). Immediate - not deferred to Save."""
        ws = getattr(self.parent_widget, "widget_state", None)
        if ws is None or not hasattr(ws, "delete_all_history") or not ws.can_delete_history():
            # Checked BEFORE asking: no point confirming a delete nobody will carry out, and the
            # button must never sit disabled waiting for a worker that isn't there.
            self.logger.error("Delete all history: the history database is not available for writing.")
            QMessageBox.critical(self, self.i18n.ERROR_TITLE, self.i18n.DELETE_HISTORY_FAILED)
            return
        include_usage = self._confirm_delete_history()
        if include_usage is None:
            return
        if not getattr(self, "_history_deleted_connected", False):
            try:
                ws.history_deleted.connect(self._on_history_deleted)
                self._history_deleted_connected = True
            except Exception as e:
                self.logger.debug("history_deleted not connectable: %s", e)
        self.advanced_page.delete_history_btn.setEnabled(False)   # re-enabled on completion/timeout
        self._delete_timeout.start()
        # The cap alerts are re-armed only once the delete has SUCCEEDED (_on_history_deleted): a
        # failed delete leaves the odometer as it was, so its alert state must stay too.
        self._delete_include_usage = bool(include_usage)
        ws.delete_all_history(include_usage=include_usage)
        try:
            self.parent_widget.update()   # repaint the mini graph from the now-empty series
        except Exception:
            pass

    def _on_history_deleted(self, status: str) -> None:
        """The worker's answer - a DatabaseWorker.DELETE_* status - reported as it is: 'compact_pending'
        means the rows are gone but the file is still being cleaned (the worker keeps retrying)."""
        from netspeedtray.core.database import DatabaseWorker
        self._delete_timeout.stop()
        try:
            self.advanced_page.delete_history_btn.setEnabled(True)
        except Exception:
            pass
        include_usage = getattr(self, "_delete_include_usage", False)
        self._delete_include_usage = False
        if status != DatabaseWorker.DELETE_FAILED and include_usage:
            # The odometer restarted at 0, so re-arm the 80%/100% cap alerts for this period. Written
            # into BOTH dialog snapshots too - Save writes self.config back, Cancel original_config,
            # and either would otherwise restore the stale "already alerted" state.
            self.config["usage_alert_state"] = ""
            self.original_config["usage_alert_state"] = ""
            if hasattr(self.parent_widget, "update_config"):
                self.parent_widget.update_config({"usage_alert_state": ""})
        if status != DatabaseWorker.DELETE_FAILED:
            # The hover card caches its today/this-month totals; they were computed from the
            # history that is now gone.
            if hasattr(self.parent_widget, "invalidate_usage_cache"):
                try:
                    self.parent_widget.invalidate_usage_cache()
                except Exception as e:
                    self.logger.debug("hover usage cache not invalidated: %s", e)
        if status == DatabaseWorker.DELETE_DONE:
            self._show_result("information", self.i18n.SUCCESS_TITLE, self.i18n.DELETE_HISTORY_DONE)
        elif status == DatabaseWorker.DELETE_COMPACT_PENDING:
            self._show_result("information", self.i18n.SUCCESS_TITLE, self.i18n.DELETE_HISTORY_DONE_COMPACTING)
        elif status == DatabaseWorker.DELETE_BACKUP_KEPT_UPGRADE:
            # Honest: the upgrade's backup is still needed by an unfinished upgrade - not "shortly".
            self._show_result("information", self.i18n.SUCCESS_TITLE, self.i18n.DELETE_HISTORY_DONE_BACKUP_UPGRADE)
        elif status == DatabaseWorker.DELETE_BACKUP_KEPT:
            self._show_result("warning", self.i18n.SUCCESS_TITLE, self.i18n.DELETE_HISTORY_DONE_BACKUP_KEPT)
        else:
            self._show_result("critical", self.i18n.ERROR_TITLE, self.i18n.DELETE_HISTORY_FAILED)

    def _on_delete_timeout(self) -> None:
        """No answer from the write thread in DB_DELETE_HISTORY_UI_TIMEOUT_MS: give the button back
        and say so, rather than leaving Delete disabled for the rest of the session."""
        self.logger.warning("Delete all history: no answer from the database worker; giving up waiting.")
        try:
            self.advanced_page.delete_history_btn.setEnabled(True)
        except Exception:
            pass
        self._show_result("critical", self.i18n.ERROR_TITLE, self.i18n.DELETE_HISTORY_FAILED)

    def _save_and_close(self) -> None:
        """Saves settings and closes."""
        self.logger.debug("Save and close requested.")
        try:
            final_settings = self.get_settings()
            if not final_settings:
                # get_settings() returns {} only when a page raised while collecting. Don't silently
                # no-op (the user clicked Save and would see nothing happen) - tell them it failed (#18).
                self.logger.warning("Could not retrieve settings from pages.")
                QMessageBox.critical(
                    self, self.i18n.ERROR_TITLE,
                    getattr(self.i18n, "SETTINGS_SAVE_FAILED",
                            "Settings could not be saved - a settings page failed to provide its "
                            "values, so your changes were not applied. See the log for details."))
                return

            # Does a restart actually change the language? Compare EFFECTIVE locales, not raw
            # config values. Two ways to get this wrong, and the naive fixes hit one each:
            #   * `selected and (selected != initial)` - the old code - treated None ("Auto-detect")
            #     as "unchanged", so switching TO auto-detect never prompted (#234).
            #   * A plain `!=` on raw values prompts whenever the value changes but the language
            #     does not - e.g. a Korean user pinning the ko_KR that auto-detect already resolved,
            #     which is the common path now that auto-detect works.
            # i18n.language is the locale actually loaded in this process, so it is both the right
            # baseline and immune to going stale when this cached dialog is reopened.
            selected_language = final_settings.get("language")
            i18n_cls = constants.i18n.I18nStrings
            effective_language = (i18n_cls.resolve_language(selected_language) if selected_language
                                  else i18n_cls.detect_system_language())
            language_changed = effective_language != self.i18n.language

            # Apply settings to the main widget/application. From here on the live config IS what is
            # saved: a key the app saves meanwhile (Lock position's spot, recorded as the apply places
            # the widget) must go to the file on top of it - never on top of this dialog's baseline,
            # which reverted the settings just saved (#647 review 3). is_saving() tells the widget.
            self._update_timer.stop()
            self._saving = True
            if hasattr(self.parent_widget, 'handle_settings_changed'):
                self.parent_widget.handle_settings_changed(self._for_widget(final_settings), save_to_disk=True)
            self._refresh_metrics_status()
            # "Get beta versions" turned on (off -> on only): check now rather than at the next due
            # automatic check, up to 24 h away (review 2.2.3 S4). The widget keeps every other gate.
            if (final_settings.get("beta_updates") is True
                    and self.original_config.get("beta_updates", False) is not True
                    and hasattr(self.parent_widget, "beta_updates_turned_on")):
                self.parent_widget.beta_updates_turned_on()
            
            # Determine startup change
            requested_startup = final_settings.get("start_with_windows", False)
            if requested_startup != self.startup_enabled_initial_state:
                 if hasattr(self.parent_widget, 'toggle_startup'):
                     self.parent_widget.toggle_startup(requested_startup)

            if language_changed:
                QMessageBox.information(
                    self, self.i18n.LANGUAGE_RESTART_TITLE, 
                    self.i18n.LANGUAGE_RESTART_MESSAGE
                )
                
            # Persist the position after the settings save so it can't be clobbered
            # by the saved config snapshot.
            save_window_position(self, self.parent_widget, "settings_window_pos")
            # accept(), not hide(): it emits finished, and the owner destroys the dialog (memory plan 2.3).
            # Qt eats the close event done() sends, and the flag keeps closeEvent from reverting anyway.
            self._closing_via_save = True
            self.accept()
            self.logger.info("Settings saved and dialog closed.")
        except Exception as e:
            self._saving = False
            self.logger.error(f"Failed to save settings: {e}", exc_info=True)
            QMessageBox.critical(
                self, self.i18n.ERROR_TITLE,
                f"{self.i18n.SETTINGS_ERROR_MESSAGE}\n\n{str(e)}"
            )

    def is_saving(self) -> bool:
        """Save is under way: the live config is the saved one (widget.save_config_keys)."""
        return bool(getattr(self, "_saving", False))

    def _cancel_and_close(self) -> None:
        """The footer's Cancel: reverts settings, then persists the window position, then closes. It
        never asks - the button says what it does (2.3, #647); the title-bar X and Esc do ask."""
        self.reject()

    # --- Unsaved changes (2.3, #647) ---------------------------------------------------------------

    def _snapshot_baseline(self, name: str) -> None:
        """Remember what page ``name`` returns right after loading: its own "unchanged" state, in its
        own types (a page may normalize a config value as it loads it)."""
        if self._baselines_frozen:
            return
        page = getattr(self, "_built_pages", {}).get(name)
        if page is None or name in getattr(self, "_failed_pages", set()):
            return
        try:
            self._page_baselines[name] = copy.deepcopy(page.get_settings())
        except Exception as e:
            self.logger.debug("No unsaved-changes baseline for page '%s': %s", name, e)

    def has_unsaved_changes(self) -> bool:
        """True when a page shows a value Save would change. A value counts as changed only when it
        differs both from what the page showed when it loaded AND from the config the dialog would put
        back - so a switch flipped and flipped back, or one the app already saved meanwhile (the
        right-click menu's Lock position, the Monitor's internet check - both written into the
        snapshots), is not a change. Pages never built hold no edits."""
        built = getattr(self, "_built_pages", None)
        if not isinstance(built, dict):
            return False
        failed = getattr(self, "_failed_pages", set())
        for name, page in built.items():
            if name in failed:
                continue
            try:
                current = page.get_settings()
            except Exception:
                return True   # can't tell: asking is the safe side
            baseline = self._page_baselines.get(name)
            for key, value in current.items():
                original = self.original_config.get(key, _MISSING)
                if key == "start_with_windows":   # its truth is the Run key, not the config (General page)
                    original = bool(self.startup_enabled_initial_state)
                # After Reset all (frozen) - or for a page whose load could not be recorded - the
                # config the dialog opened with is the only reference.
                reference = original if (self._baselines_frozen or baseline is None) \
                    else baseline.get(key, _MISSING)
                if value != reference and value != original:
                    return True
        return False

    def request_close(self) -> None:
        """The title-bar X and Esc: close, asking first when there are unsaved changes - Save /
        Don't save / Cancel (back to Settings). Without changes it closes as before (a revert that
        changes nothing)."""
        if self._close_prompt_open:
            return
        self._commit_typed_spin_value()
        if not self.has_unsaved_changes():
            self.reject()
            return
        from netspeedtray.views.settings.unsaved_prompt import UnsavedChangesPrompt
        self._close_prompt_open = True
        prompt = None
        try:
            prompt = UnsavedChangesPrompt(self.i18n, self)
            prompt.exec()
            choice = prompt.choice
        except Exception as e:
            # The question could not be asked: keep the dialog open rather than guess (the footer's
            # Save / Cancel still work).
            self.logger.error("Could not ask about unsaved changes: %s", e, exc_info=True)
            choice = "cancel"
        finally:
            self._close_prompt_open = False
            if prompt is not None:
                prompt.deleteLater()
        self.logger.info("Closing Settings with unsaved changes: %s.", choice)
        if choice == "save":
            self._save_and_close()
        elif choice == "discard":
            self.reject()

    def _commit_typed_spin_value(self) -> None:
        """A number typed into a spin box that applies on Enter / focus-out (keyboard tracking off: the
        LHM and metrics ports) is not its value yet: commit it, so the question sees it (review 8)."""
        widget = QApplication.focusWidget()
        while widget is not None and widget is not self:
            if isinstance(widget, QAbstractSpinBox):
                try:
                    widget.interpretText()
                except Exception as e:
                    self.logger.debug("Typed spin box value not committed: %s", e)
                return
            widget = widget.parentWidget()

    def _quitting(self) -> bool:
        """The app (or the Windows session) is going away: never block it with a question."""
        app = QApplication.instance()
        if QApplication.closingDown() or (app is not None and app.isSavingSession()):
            return True
        quitting = getattr(self.parent_widget, "_app_is_quitting", None)
        try:
            return callable(quitting) and quitting() is True
        except Exception:
            return False

    def keyPressEvent(self, event) -> None:
        # Esc: QDialog sends it straight to reject(); ask first instead, like the title-bar X.
        if event.key() == Qt.Key.Key_Escape and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            event.accept()
            self.request_close()
            return
        super().keyPressEvent(event)

    def reject(self) -> None:
        """Every non-Save close - Cancel, the title-bar X, and Esc (QDialog routes Esc straight here) -
        reverts the live preview first (S1: Esc used to close with the previewed changes still applied)."""
        self._revert_live_preview()
        super().reject()

    def _revert_live_preview(self) -> None:
        self._update_timer.stop()   # a pending throttled apply must not land after the revert
        if hasattr(self.parent_widget, 'handle_settings_changed'):
            # The pre-dialog config as it was: the theme never wrote into it (or into the live config),
            # so after a Windows Light/Dark flip it still paints the right theme's colours.
            self.parent_widget.handle_settings_changed(self._for_widget(self.original_config),
                                                       save_to_disk=False)
        # Save the position AFTER the revert: handle_settings_changed merges
        # original_config back into the live config, which would otherwise clobber
        # settings_window_pos with the value from when the dialog opened.
        save_window_position(self, self.parent_widget, "settings_window_pos")

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._closing_via_save = False
        self._saving = False
        # Native Win11 chrome (dark title bar + rounded corners), applied at
        # show-time so the native handle exists. Fail-safe: a silent no-op on
        # Windows 10 / older builds. Mica stays off until the dialog surface is
        # reworked translucent (see utils/dwm.py).
        try:
            apply_win11_chrome(int(self.winId()), dark=is_dark_mode())
        except Exception as e:
            self.logger.debug(f"Win11 chrome not applied: {e}")
        # Always-on-top (#213). Applied here rather than as a Qt window flag: setWindowFlags on a live
        # window re-creates the native handle - which is exactly what makes frame-vs-client geometry
        # drift - and the rare dialog kept alive for an unfinished backup is shown again, not rebuilt.
        set_window_always_on_top(self, bool(self.config.get("keep_windows_on_top", False)))

    def closeEvent(self, event: QCloseEvent) -> None:
        # The title-bar X (or a system close): revert like Cancel. reject() closes the dialog and emits
        # finished, on which the owner destroys it; the event itself is ignored, as reject() already hid it.
        if self._closing_via_save or not self.isVisible():
            event.ignore()
            return
        event.ignore()
        # Only the user's own close asks (the title-bar X, Alt+F4 - a spontaneous event from Windows);
        # a close() from code, and any close while the app or the session ends, reverts as before.
        if not event.spontaneous() or self._quitting():
            self.reject()
            return
        self.request_close()   # asks first when there are unsaved changes (2.3, #647)

    def has_pending_work(self) -> bool:
        """A history backup or delete started here has not reported back yet: destroying the dialog now
        would lose its result (the backup's flyout, the delete's re-armed cap alerts)."""
        try:
            page = getattr(self, "_built_pages", {}).get("advanced")   # never build it just to ask
            if page is not None and page.backup_running():
                return True
            timeout = getattr(self, "_delete_timeout", None)
            if timeout is not None and timeout.isActive():
                return True
            # A box or picker of ours still up (it may be running its own exec loop on our stack).
            if any(d.isVisible() for d in self.findChildren(QDialog)):
                return True
            return False
        except RuntimeError:   # already being destroyed
            return False

    def _show_result(self, kind: str, title: str, text: str) -> None:
        """A result that arrives on its own (Delete all history's answer or timeout): a message box over
        Settings while it is on screen; once it is closed, the widget's non-focus notice flyout - never
        a modal box hanging off a hidden dialog that is about to be destroyed (#490 review P0)."""
        if self.isVisible() and not self.isMinimized():
            getattr(QMessageBox, kind)(self, title, text)
            return
        notify = getattr(self.parent_widget, "show_backup_notice", None)
        if notify is not None:
            try:
                notify(title, text, None)
                return
            except Exception as e:
                self.logger.error("Could not show the result as a notice: %s", e, exc_info=True)
        self.logger.info("%s: %s", title, text)
