"""
Hardware Monitoring Settings Page.
"""
from typing import Dict, Any, Callable, Optional, Tuple

from PyQt6.QtCore import pyqtSignal, QTimer, Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (QWidget, QLabel, QHBoxLayout, QVBoxLayout, QFrame,
                             QLineEdit, QPushButton, QSpinBox)

from netspeedtray import constants
from netspeedtray.core import gpu_adapters
from netspeedtray.utils import styles as su, helpers
from netspeedtray.utils import secret_store
from netspeedtray.utils import styles as su
from netspeedtray.utils.components import Win11Toggle, Win11Slider, SettingCard, SettingExpander, Win11ComboBox
from netspeedtray.views.settings.pages._fluent import section_header, page_layout

def _page_surface() -> str:
    """The Settings content background a Hardware-page notice sits on (NoticeLink contrast, D6)."""
    tokens = constants.styles
    return tokens.DIALOG_CONTENT_BG_DARK if su.is_dark_mode() else tokens.DIALOG_CONTENT_BG_LIGHT


class _InfoBar(QFrame):
    """A light Win11 InfoBar for a status (D6): a 16 px info icon in the accent colour, the message in
    the primary text colour, and a link under it (a NoticeLink without text, full width so its text
    lines up with the message). High Contrast: the theme's own colours. ``text()`` / ``action_text()`` / ``click()``
    mirror NoticeLink's."""

    _INFO_GLYPH = 0xE946   # Segoe Fluent Icons "Info"
    _ICON_PX = 16

    def __init__(self, action_text: str, on_click: Callable[[], None]) -> None:
        super().__init__()
        from netspeedtray.utils.components import NoticeLink
        self.setObjectName("lhmInfoBar")
        self._text = ""
        row = QHBoxLayout(self)
        row.setContentsMargins(2, constants.styles.SPACE_S, 2, constants.styles.SPACE_S)
        row.setSpacing(constants.styles.SPACE_S)
        self.icon = QLabel()
        self.icon.setFixedSize(self._ICON_PX, self._ICON_PX + 2)
        self.icon.setAccessibleName("")
        row.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)
        self.label = su.ui_label("")
        self.label.setWordWrap(True)
        col.addWidget(self.label)
        self.link = NoticeLink("", action_text, on_click, stacked=True, surface=_page_surface)
        col.addWidget(self.link)
        row.addLayout(col, 1)
        self.refresh_theme()

    def refresh_theme(self) -> None:
        from netspeedtray.utils.components import readable_on
        from netspeedtray.utils.taskbar_appearance import read_high_contrast_link_colors
        hc = read_high_contrast_link_colors()
        if hc:
            text, icon = hc["text"], hc["focus"]
        else:
            c = su.semantic_colors()
            text, icon = c["text_primary"], readable_on(c["accent"], _page_surface())
        self.label.setStyleSheet(f"color: {text}; background: transparent;")
        self.icon.setPixmap(su.fluent_icon(self._INFO_GLYPH, self._ICON_PX, icon).pixmap(
            self._ICON_PX, self._ICON_PX))
        self.link.refresh_theme()

    def text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        self._text = str(text)
        su.set_ui_text(self.label, self._text)
        self.link.button().setAccessibleDescription(self._text)

    def action_text(self) -> str:
        return self.link.action_text()

    def click(self) -> None:
        self.link.click()


class HardwarePage(QWidget):
    layout_changed = pyqtSignal()
    # Emitted when a hardware monitor is switched ON. The dialog forwards it to the Widget page (which
    # now owns the display-mode control) so the widget switches out of network-only and the freshly
    # enabled stat is actually visible - the convenience this page used to do itself.
    hardware_enabled = pyqtSignal()

    # Config keys of the two custom label colours; each has a "<key>_button" swatch and "<key>_input" hex.
    # Throttle temperature ceiling, Celsius - the config schema's max for throttle_temp_c.
    THROTTLE_MAX_C = int(constants.config.defaults.VALIDATION_SCHEMA["throttle_temp_c"]["max"])
    LABEL_COLOR_KEYS = ("cpu_label_color", "gpu_label_color")

    def __init__(self, i18n, on_change: Callable[[], None],
                 color_dialog_callback: Optional[Callable[[str], None]] = None,
                 lhm_status_provider: Optional[Callable[[], Optional[Tuple[str, int]]]] = None,
                 temp_setup_callback: Optional[Callable[[int], None]] = None,
                 sensor_source_provider: Optional[Callable[[], Tuple[Optional[bool], Optional[bool]]]] = None):
        super().__init__()
        self.i18n = i18n
        self.on_change = on_change
        # SettingsDialog._open_color_dialog(key) - the same QColorDialog flow the Appearance colours use.
        self.open_color_dialog = color_dialog_callback or (lambda _key: None)
        # () -> (status, port) of the running LHM client (constants.lhm.STATUS_*), or None. Polled while
        # this page is visible, so a fixed password or port shows its result within a second or two.
        self.lhm_status_provider = lhm_status_provider or (lambda: None)
        # step -> opens the temperature setup dialog at that step (SettingsDialog._open_temp_setup, D6).
        self.open_temp_setup = temp_setup_callback or (lambda _step: None)
        # () -> (cpu, gpu) "has a temperature / power source" verdicts of the running app (#609;
        # None = not known). Polled with the LHM status while this page is visible.
        self.sensor_source_provider = sensor_source_provider or (lambda: (None, None))
        # The LHM password as config stores it (a DPAPI blob) and the plain text it was made from, so an
        # unchanged field never re-encrypts (DPAPI output differs on every call).
        self._lhm_password_blob = ""
        self._lhm_password_plain = ""
        # True while the field holds the user's password (decrypted or typed). False after a hide (the
        # field is wiped so the plain text does not sit in a hidden, cached dialog) and while the saved
        # blob cannot be decrypted for this Windows user - in both cases get_settings keeps the blob.
        self._lhm_password_loaded = True
        self._lhm_password_unreadable = False
        self._lhm_status_shown: Optional[str] = None
        # Last complete #RRGGBB per custom label colour - what get_settings reports while a field is mid-edit.
        self._last_valid_hex = {k: getattr(constants.config.defaults, f"DEFAULT_{k.upper()}")
                                for k in self.LABEL_COLOR_KEYS}
        self._setup_ui()

    def _setup_ui(self):
        # 2.0 IA: the primary monitoring toggles are Win11 Settings cards under a plain section caption;
        # the lower-frequency groups (display mode / order / load colors) stay behind Fluent expanders.
        # All control objects + the load/get wiring are unchanged.
        layout = page_layout(self)

        # --- Hardware monitoring (primary - sits directly under the page's "Hardware" H1 title, so no
        # redundant section caption here). ---
        self.monitor_cpu = Win11Toggle(label_text="")
        self.monitor_cpu.toggled.connect(self._on_monitor_toggled)
        # "Show CPU usage" (2.2.2 D7, was "Monitor CPU utilization"): the line under CPU, GPU and RAM says
        # the switch also keeps the history the Monitor draws (Advanced > Record hardware history can
        # narrow that). Not under VRAM: its history is not kept (controller.handle_stats).
        layout.addWidget(SettingCard(self.i18n.MONITOR_CPU_LABEL, description=self.i18n.HARDWARE_USAGE_DESC,
                                     control=self.monitor_cpu))

        # RAM / VRAM are monitors of their own (2.2.1): they show without CPU / GPU monitoring.
        self.monitor_ram = Win11Toggle(label_text="")
        self.monitor_ram.toggled.connect(self._on_monitor_toggled)
        self._ram_card = SettingCard(self.i18n.MONITOR_RAM_LABEL, description=self.i18n.HARDWARE_USAGE_DESC,
                                     control=self.monitor_ram)
        layout.addWidget(self._ram_card)

        self.monitor_gpu = Win11Toggle(label_text="")
        self.monitor_gpu.toggled.connect(self._on_monitor_toggled)
        layout.addWidget(SettingCard(self.i18n.MONITOR_GPU_LABEL, description=self.i18n.HARDWARE_USAGE_DESC,
                                     control=self.monitor_gpu))

        self.monitor_vram = Win11Toggle(label_text="")
        self.monitor_vram.toggled.connect(self._on_monitor_toggled)
        self._vram_card = SettingCard(self.i18n.MONITOR_VRAM_LABEL, control=self.monitor_vram)
        layout.addWidget(self._vram_card)

        # GPU picker (#236), small form: Automatic (the busiest GPU - the readout before the picker)
        # or one adapter by its DXGI name. Shown only on a machine with two or more GPUs (or with a
        # pick saved for a GPU that is unplugged now, so the user can switch back); load_settings
        # fills it. Temperature / power follow only a sensor of the picked GPU's maker (description).
        self.gpu_adapter = Win11ComboBox()
        self.gpu_adapter.setMinimumWidth(200)
        self.gpu_adapter.currentIndexChanged.connect(self.on_change)
        self._gpu_adapter_card = SettingCard(self.i18n.GPU_ADAPTER_LABEL,
                                             description=self.i18n.GPU_ADAPTER_DESCRIPTION,
                                             control=self.gpu_adapter)
        layout.addWidget(self._gpu_adapter_card)
        self._gpu_adapter_card.setVisible(False)
        # Beside the picker, by the same rules (#236): the hover card lists every GPU - only on a
        # machine with two or more, so it is shown and hidden with the picker.
        self.hover_list_all_gpus = Win11Toggle(label_text="")
        self.hover_list_all_gpus.toggled.connect(self.on_change)
        self._hover_gpus_card = SettingCard(self.i18n.HOVER_LIST_ALL_GPUS_LABEL,
                                            control=self.hover_list_all_gpus)
        layout.addWidget(self._hover_gpus_card)
        self._hover_gpus_card.setVisible(False)

        # #250: "RAM"/"VRAM" in front of the memory values. Only meaningful when one of them shows
        # (the RAM/VRAM toggles re-sync its enabled state via _on_monitor_toggled).
        self.show_memory_labels = Win11Toggle(label_text="")
        self.show_memory_labels.toggled.connect(self.on_change)
        self._mem_labels_card = SettingCard(self.i18n.SHOW_MEMORY_LABELS_LABEL, control=self.show_memory_labels)
        layout.addWidget(self._mem_labels_card)

        self.show_temps = Win11Toggle(label_text="")
        self.show_temps.toggled.connect(self.on_change)
        self.show_temps.toggled.connect(lambda _on: self.refresh_lhm_status())   # the D6 notice
        self._temps_card = SettingCard(self.i18n.SHOW_HARDWARE_TEMPS_LABEL, control=self.show_temps)
        layout.addWidget(self._temps_card)

        # °C / °F (rc.2 F8). Display only - readings, history, the export and throttle_temp_c stay
        # Celsius. Never greyed: the Monitor shows temperatures whatever the taskbar toggles say.
        self.temperature_unit = Win11ComboBox()
        self.temperature_unit.addItem(self.i18n.TEMPERATURE_UNIT_CELSIUS,
                                      userData=constants.hardware.temperature.CELSIUS)
        self.temperature_unit.addItem(self.i18n.TEMPERATURE_UNIT_FAHRENHEIT,
                                      userData=constants.hardware.temperature.FAHRENHEIT)
        self.temperature_unit.setMinimumWidth(200)
        self.temperature_unit.currentIndexChanged.connect(self._on_temperature_unit_changed)
        layout.addWidget(SettingCard(self.i18n.TEMPERATURE_UNIT_LABEL, control=self.temperature_unit))

        self.show_power = Win11Toggle(label_text="")
        self.show_power.toggled.connect(self.on_change)
        self.show_power.toggled.connect(lambda _on: self.refresh_lhm_status())
        self._power_card = SettingCard(self.i18n.SHOW_HARDWARE_POWER_LABEL, control=self.show_power)
        layout.addWidget(self._power_card)

        # D6: LibreHardwareMonitor runs, but nothing accepts a connection on its web-server port - current
        # LHM is read only over that server (#187), off by default. Shown while temperatures or power
        # are on and the monitor thread reports STATUS_SERVER_OFF (refresh_lhm_status); the action opens
        # the setup dialog at its step 2. A light InfoBar (status, not a hint) right under the switches.
        from netspeedtray.utils.components import NoticeLink
        self.lhm_server_off_notice = _InfoBar(
            self.i18n.LHM_SERVER_OFF_ACTION, lambda: self.open_temp_setup(2))
        self.lhm_server_off_notice.setVisible(False)
        layout.addWidget(self.lhm_server_off_notice)
        # #609: temperatures / power are on, but nothing can supply them for a monitored CPU / GPU (an
        # Intel / AMD GPU without LibreHardwareMonitor) - so the taskbar shows no suffix for it. The
        # same words as the static note below, raised to a status bar while it is true, with the setup
        # link (step 1). The note and its link hide meanwhile, as they do for the server-off bar,
        # which wins when both are true (it is the more precise next step). No new strings.
        self.no_source_notice = _InfoBar(
            self.i18n.HARDWARE_TEMPS_SETUP_ACTION, lambda: self.open_temp_setup(1))
        self.no_source_notice.set_text(self.i18n.HARDWARE_TEMPS_LIMITATION_NOTE)
        self.no_source_notice.setVisible(False)
        layout.addWidget(self.no_source_notice)

        temps_note = su.ui_label(self.i18n.HARDWARE_TEMPS_LIMITATION_NOTE)   # RTL: isolates LHM's menu path
        self.temps_note = temps_note
        temps_note.setWordWrap(True)
        temps_note.setStyleSheet(
            f"color: {su.semantic_colors()['text_secondary']}; background: transparent; padding: 0 2px;")
        layout.addWidget(temps_note)
        # The two setup steps (and the version / firewall details) live in the setup dialog (D6) - it
        # replaced the long web-server paragraph that used to sit here.
        self.temps_setup_link = NoticeLink("", self.i18n.HARDWARE_TEMPS_SETUP_ACTION,
                                           lambda: self.open_temp_setup(1), stacked=True,
                                           surface=_page_surface)
        layout.addWidget(self.temps_setup_link)
        self._build_lhm_connection(layout)

        # Throttle temperature (Statistics): flags time spent at/above this temp in the Stats-detail
        # sheet so thermal throttling is provable (0 = off). Only meaningful when temps are collected,
        # so it sits right after the temperature toggle and the sensor note (2.2 IA pass).
        # Shown in the temperature unit, stored as throttle_temp_c (see _throttle_c / _show_throttle).
        self._throttle_unit = constants.hardware.temperature.CELSIUS
        self.throttle_temp = Win11Slider(editable=True, suffix=helpers.temperature_symbol(self._throttle_unit))
        self.throttle_temp.setRange(0, self.THROTTLE_MAX_C)
        # 0 turns the feature off: say "Off", not "0°C" (same word as the plan-speed spinbox's 0).
        self.throttle_temp.setSpecialValueText(str(getattr(self.i18n, "CONN_PLAN_OFF", "Off")))
        self.throttle_temp.setMinimumWidth(260)
        self.throttle_temp.valueChanged.connect(self.on_change)
        layout.addWidget(SettingCard(str(getattr(self.i18n, "HW_THROTTLE_LABEL", "Throttle temp (stats)")),
                                     control=self.throttle_temp))

        # --- Appearance: how the CPU/GPU readouts look (indicator shape/colour, colour by load). Reuses
        # the sidebar's "Appearance" string as the section caption, so it needs no new translation.
        layout.addWidget(section_header(self.i18n.APPEARANCE_SETTINGS_GROUP))

        # Where the readouts show (side-taskbar design phase C): first under Appearance, because it is
        # the biggest "how hardware looks" choice - on the taskbar, or only in the hover card, leaving
        # a clean speed-only widget. Keeps the Widget page's Display Mode for when it is turned off.
        # Greyed with CPU, GPU, RAM and VRAM all off (nothing to move).
        self.hardware_in_hover_card = Win11Toggle(label_text="")
        self.hardware_in_hover_card.toggled.connect(self.on_change)
        self._hover_card_card = SettingCard(self.i18n.HARDWARE_IN_HOVER_CARD_LABEL,
                                            description=self.i18n.HARDWARE_IN_HOVER_CARD_DESCRIPTION,
                                            control=self.hardware_in_hover_card)
        layout.addWidget(self._hover_card_card)

        # Indicator SHAPE (icons / text) and COLOUR (brand / match text / custom) are separate choices;
        # pre-2.2 configs carried both in one three-way style and are split by the config migration.
        self.label_style = Win11ComboBox()
        self.label_style.addItem(self.i18n.HARDWARE_LABEL_STYLE_ICONS, userData="icons")
        self.label_style.addItem(self.i18n.HARDWARE_LABEL_STYLE_TEXT_LABELS, userData="text")
        self.label_style.setMinimumWidth(200)
        self.label_style.currentIndexChanged.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.HARDWARE_INDICATOR_STYLE_LABEL, control=self.label_style))

        self.label_color = Win11ComboBox()
        # The four brand palettes (2.3); "brand" is Vivid, the 2.2 colors (see hardware_vendors).
        self.label_color.addItem(self.i18n.HARDWARE_LABEL_COLOR_SOFT, userData="brand_soft")
        self.label_color.addItem(self.i18n.HARDWARE_LABEL_COLOR_VIVID, userData="brand")
        self.label_color.addItem(self.i18n.HARDWARE_LABEL_COLOR_MUTED, userData="brand_muted")
        self.label_color.addItem(self.i18n.HARDWARE_LABEL_COLOR_PASTEL, userData="brand_pastel")
        self.label_color.addItem(self.i18n.HARDWARE_LABEL_COLOR_MATCH_TEXT, userData="match_text")
        self.label_color.addItem(self.i18n.HARDWARE_LABEL_COLOR_CUSTOM, userData="custom")
        self.label_color.setMinimumWidth(200)
        self.label_color.setToolTip(self.i18n.HARDWARE_LABEL_COLOR_TOOLTIP)
        self.label_color.currentIndexChanged.connect(self._on_label_color_changed)
        layout.addWidget(SettingCard(self.i18n.HARDWARE_LABEL_COLOR_LABEL, control=self.label_color))

        # Custom: a swatch (opens the colour dialog) + hex field per label, like the arrow colours.
        self.label_colors_container = QWidget()
        lc_layout = QVBoxLayout(self.label_colors_container)
        lc_layout.setContentsMargins(0, 0, 0, 0)
        lc_layout.setSpacing(4)
        for key, label in (("cpu_label_color", self.i18n.CPU_LABEL_COLOR_LABEL),
                           ("gpu_label_color", self.i18n.GPU_LABEL_COLOR_LABEL)):
            button = QPushButton()
            button.setObjectName(key)
            button.setFixedSize(36, 26)
            button.clicked.connect(lambda _=False, k=key: self.open_color_dialog(k))
            line = QLineEdit()
            line.setMaxLength(7)
            line.setFixedWidth(90)
            line.textChanged.connect(lambda _text, k=key: self._on_label_hex_edited(k))
            setattr(self, f"{key}_button", button)
            setattr(self, f"{key}_input", line)
            row = QWidget()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            row_layout.addWidget(button)
            row_layout.addWidget(line)
            lc_layout.addWidget(SettingCard(label, control=row))
        layout.addWidget(self.label_colors_container)
        self.label_colors_container.setVisible(False)

        # NOTE (2.0 IA): "Widget Display Mode" + "Display Order" moved to the new Widget page - they're
        # about the widget's layout, not hardware monitoring. The monitor toggles here still nudge that
        # layout via the hardware_enabled signal (see _on_monitor_toggled).

        # --- Color-code by load (advanced - collapsible): thresholds for tinting CPU/GPU % by load.
        load_section = SettingExpander(self.i18n.HARDWARE_LOAD_COLOR_SECTION, expanded=False, i18n=self.i18n)
        load_section.expandedChanged.connect(lambda _on: self.layout_changed.emit())

        def _make_load_slider() -> Win11Slider:
            s = Win11Slider(editable=True, suffix="%")
            s.setRange(0, 100)
            s.setMinimumWidth(240)
            s.valueChanged.connect(self.on_change)
            return s

        self.cpu_load_high = _make_load_slider()
        self.cpu_load_low = _make_load_slider()
        self.gpu_load_high = _make_load_slider()
        self.gpu_load_low = _make_load_slider()
        for label, widget in [
            (self.i18n.HARDWARE_CPU_HIGH_LOAD_LABEL, self.cpu_load_high),
            (self.i18n.HARDWARE_CPU_LOW_LOAD_LABEL, self.cpu_load_low),
            (self.i18n.HARDWARE_GPU_HIGH_LOAD_LABEL, self.gpu_load_high),
            (self.i18n.HARDWARE_GPU_LOW_LOAD_LABEL, self.gpu_load_low),
        ]:
            load_section.contentLayout().addWidget(SettingCard(label, control=widget))
        layout.addWidget(load_section)

        layout.addStretch()

    def _build_lhm_connection(self, layout) -> None:
        """LibreHardwareMonitor connection (G2/G3), collapsed: LHM's port, and the user name and
        password of its optional web-server authentication. The port card's description carries the
        live result (connected / not answering / password needed or rejected)."""
        L = constants.lhm
        section = SettingExpander(self.i18n.LHM_CONNECTION_SECTION, expanded=False)
        section.expandedChanged.connect(lambda _on: self.layout_changed.emit())
        self.lhm_connection_section = section

        self.lhm_port = QSpinBox()
        self.lhm_port.setRange(L.MIN_PORT, L.MAX_PORT)
        self.lhm_port.setValue(L.HTTP_PORT)
        self.lhm_port.setKeyboardTracking(False)   # apply on Enter / focus-out, not per keystroke
        self.lhm_port.setMinimumWidth(110)
        self.lhm_port.valueChanged.connect(self._on_lhm_port_changed)
        self._lhm_port_card = SettingCard(self.i18n.LHM_PORT_LABEL, description=" ", control=self.lhm_port)
        section.contentLayout().addWidget(self._lhm_port_card)

        # Credentials apply on Enter / focus-out (editingFinished): applying per keystroke would send
        # LHM one rejected half-typed password per character.
        self.lhm_username = QLineEdit()
        self.lhm_username.setMaxLength(256)
        self.lhm_username.setMinimumWidth(200)
        self.lhm_username.setProperty("fieldStyle", "input")
        self.lhm_username.editingFinished.connect(self.on_change)
        section.contentLayout().addWidget(SettingCard(self.i18n.LHM_USERNAME_LABEL, control=self.lhm_username))

        self.lhm_password = QLineEdit()
        self.lhm_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.lhm_password.setMaxLength(256)
        self.lhm_password.setMinimumWidth(200)
        self.lhm_password.setProperty("fieldStyle", "input")
        self.lhm_password.editingFinished.connect(self.on_change)
        self.lhm_password.textEdited.connect(self._on_lhm_password_edited)
        self._lhm_password_card = SettingCard(self.i18n.LHM_PASSWORD_LABEL, description=" ",
                                              control=self.lhm_password)
        section.contentLayout().addWidget(self._lhm_password_card)
        layout.addWidget(section)

        self._lhm_status_timer = QTimer(self)
        self._lhm_status_timer.setInterval(L.STATUS_REFRESH_MS)
        self._lhm_status_timer.timeout.connect(self.refresh_lhm_status)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._lhm_password_loaded:
            self._restore_lhm_password()
        self.refresh_lhm_status()
        self._lhm_status_timer.start()

    def hideEvent(self, event) -> None:
        self._lhm_status_timer.stop()
        self._forget_lhm_password()
        super().hideEvent(event)

    def _forget_lhm_password(self) -> None:
        """Keep the plain-text password in memory only while the page is on screen: the Settings dialog
        hides before it is destroyed, and a page switch hides it too. A pending edit is encrypted into the
        blob first."""
        self._lhm_password_setting()
        self.lhm_password.clear()
        self._lhm_password_plain = ""
        self._lhm_password_loaded = False

    def _restore_lhm_password(self) -> None:
        """Fill the field from the saved blob (load_settings, and every show after a hide)."""
        blob = self._lhm_password_blob
        plain = (secret_store.unprotect(blob) or "") if blob else ""
        self._lhm_password_unreadable = bool(blob) and not plain
        self._lhm_password_plain = plain
        self._lhm_password_loaded = not self._lhm_password_unreadable
        self.lhm_password.setText(plain)
        self._sync_lhm_password_hint()

    def _on_lhm_password_edited(self, _text: str) -> None:
        # The user takes over: whatever is in the field now (even empty) replaces an unreadable blob.
        self._lhm_password_loaded = True
        if self._lhm_password_unreadable:
            self._lhm_password_unreadable = False
            self._lhm_password_plain = None   # force a re-encrypt (or a clear) on the next read
            self._sync_lhm_password_hint()

    def _sync_lhm_password_hint(self) -> None:
        self._lhm_password_card.set_description(
            self.i18n.LHM_PASSWORD_UNREADABLE if self._lhm_password_unreadable else " ")

    def _on_lhm_port_changed(self, _value: int = 0) -> None:
        self.refresh_lhm_status()
        self.on_change()

    def lhm_status_text(self, status: Optional[str], status_port: Optional[int]) -> str:
        """What the LHM client's last attempt found, for the port in the field (a status for another
        port describes the old setting, not this one)."""
        L = constants.lhm
        port = int(self.lhm_port.value())
        if status is None or status_port != port:
            return ""
        key = {
            L.STATUS_OK: "LHM_STATUS_CONNECTED",
            L.STATUS_NOT_FOUND: "LHM_STATUS_NOT_FOUND",
            L.STATUS_SERVER_OFF: "LHM_STATUS_NOT_FOUND",   # the notice above says why (D6)
            L.STATUS_AUTH_REQUIRED: "LHM_STATUS_AUTH_REQUIRED",
            L.STATUS_AUTH_FAILED: "LHM_STATUS_AUTH_FAILED",
            L.STATUS_OTHER: "LHM_STATUS_OTHER",
        }.get(status)
        return getattr(self.i18n, key).format(port=port) if key else ""

    def refresh_lhm_status(self) -> None:
        try:
            result = self.lhm_status_provider()
        except Exception:
            result = None
        status, port = result if result else (None, None)
        text = self.lhm_status_text(status, port) or " "
        # Polled every second: touch the card only on a change (set_description relays out the card
        # and resets its accessible description).
        if text != self._lhm_status_shown:
            self._lhm_status_shown = text
            self._lhm_port_card.set_description(text)
        self._sync_server_off_notice(status, port)

    def _sync_server_off_notice(self, status: Optional[str], status_port: Optional[int]) -> None:
        """Show the "Remote Web Server is off" InfoBar (D6) only while it is true for the port in the
        field, and only while temperatures or power - the readings LHM gives - are on. While it shows,
        the note's "How to set it up" link hides (the bar's own link is the next step). Touched only on
        a change: refresh_lhm_status runs every second.

        The wording is as sure as the facts: on LHM's default port, LHM running with nothing listening
        there means its server is off; on another port, NetSpeedTray only knows nothing answers there
        (LHM may be serving on its default port), so it says exactly that."""
        port = int(self.lhm_port.value())
        want = (status == constants.lhm.STATUS_SERVER_OFF and status_port == port
                and (self.show_temps.isChecked() or self.show_power.isChecked()))
        if want:
            text = (self.i18n.LHM_SERVER_OFF_NOTICE if port == constants.lhm.HTTP_PORT
                    else self.i18n.LHM_SERVER_NO_ANSWER_NOTICE.format(port=port))
            if text != self.lhm_server_off_notice.text():
                self.lhm_server_off_notice.set_text(text)
        changed = want == self.lhm_server_off_notice.isHidden()
        if changed:
            self.lhm_server_off_notice.setVisible(want)
        if self._sync_no_source_notice(server_off=want) or changed:
            self.layout_changed.emit()

    def _sync_no_source_notice(self, server_off: bool) -> bool:
        """Show the "no sensor source" InfoBar (#609) while temperatures or power are on and a
        monitored CPU / GPU has none (the app's verdict is False) - unless the server-off bar shows.
        Then sets the static note and its link: the note hides under this bar, the link under either.
        True if anything changed (the caller re-lays out once)."""
        try:
            cpu_src, gpu_src = self.sensor_source_provider() or (None, None)
        except Exception:
            cpu_src = gpu_src = None
        readings_on = self.show_temps.isChecked() or self.show_power.isChecked()
        no_source = ((cpu_src is False and self.monitor_cpu.isChecked())
                     or (gpu_src is False and self.monitor_gpu.isChecked()))
        want = readings_on and no_source and not server_off
        changed = False
        for w, visible in ((self.no_source_notice, want), (self.temps_note, not want),
                           (self.temps_setup_link, not (want or server_off))):
            if w.isHidden() == visible:
                w.setVisible(visible)
                changed = True
        return changed

    def _lhm_password_setting(self) -> str:
        """The password field as config stores it: a DPAPI blob, re-made only when the text changed.
        While the field does not hold the user's password (wiped on hide, or the blob is unreadable
        here), the saved blob is kept as it is."""
        if not self._lhm_password_loaded:
            return self._lhm_password_blob
        text = self.lhm_password.text()
        if text != self._lhm_password_plain:
            self._lhm_password_plain = text
            self._lhm_password_blob = secret_store.protect(text) if text else ""
        return self._lhm_password_blob

    def anchor_widgets(self, key: str) -> list:
        """The control(s) a Settings deep link for ``key`` lands on (SettingsDialog.open_page, D4).
        "hardware_monitoring" is every switch whose history the Hardware graph shows - CPU, GPU and
        RAM (recorded on its own switch since 2.2.1): the history note asks for any of them."""
        return {
            "hardware_monitoring": [self.monitor_cpu, self.monitor_gpu, self.monitor_ram],
            "monitor_cpu_enabled": [self.monitor_cpu],
            "monitor_gpu_enabled": [self.monitor_gpu],
            "monitor_ram_enabled": [self.monitor_ram],
        }.get(key, [])

    def load_settings(self, config: Dict[str, Any]):
        # Block signals to prevent setChecked from triggering _on_monitor_toggled
        # which would auto-switch the display mode dropdown unexpectedly during load.
        self.monitor_cpu.blockSignals(True)
        self.monitor_gpu.blockSignals(True)
        self.monitor_ram.blockSignals(True)
        self.monitor_vram.blockSignals(True)
        self.show_temps.blockSignals(True)
        self.show_power.blockSignals(True)
        self.show_memory_labels.blockSignals(True)
        self.hardware_in_hover_card.blockSignals(True)
        self.temperature_unit.blockSignals(True)
        self.gpu_adapter.blockSignals(True)
        self.hover_list_all_gpus.blockSignals(True)

        self.hardware_in_hover_card.setChecked(bool(config.get(
            "hardware_in_hover_card", constants.config.defaults.DEFAULT_HARDWARE_IN_HOVER_CARD)))
        self.monitor_cpu.setChecked(config.get("monitor_cpu_enabled", False))
        self.monitor_gpu.setChecked(config.get("monitor_gpu_enabled", False))
        self.monitor_ram.setChecked(config.get("monitor_ram_enabled", False))
        self.monitor_vram.setChecked(config.get("monitor_vram_enabled", False))
        self.show_temps.setChecked(config.get("show_hardware_temps", False))
        self.show_power.setChecked(config.get("show_hardware_power", False))
        self.show_memory_labels.setChecked(config.get("show_memory_labels", False))

        d = constants.config.defaults
        style_idx = self.label_style.findData(config.get("hardware_label_style", d.DEFAULT_HARDWARE_LABEL_STYLE))
        self.label_style.setCurrentIndex(max(0, style_idx))
        self.label_color.blockSignals(True)
        color_idx = self.label_color.findData(config.get("hardware_label_color", d.DEFAULT_HARDWARE_LABEL_COLOR))
        if color_idx < 0:
            color_idx = self.label_color.findData(d.DEFAULT_HARDWARE_LABEL_COLOR)
        self.label_color.setCurrentIndex(color_idx)
        self.label_color.blockSignals(False)
        self.label_colors_container.setVisible(self.label_color.currentData() == "custom")
        for key in self.LABEL_COLOR_KEYS:
            self.set_color_input(key, str(config.get(key, getattr(d, f"DEFAULT_{key.upper()}"))))

        unit_idx = self.temperature_unit.findData(helpers.temperature_unit(config))
        self.temperature_unit.setCurrentIndex(max(0, unit_idx))
        self._load_gpu_adapters(str(config.get("gpu_adapter", constants.gpu.ADAPTER_AUTO) or ""))
        self.hover_list_all_gpus.setChecked(bool(config.get(
            "hover_list_all_gpus", constants.config.defaults.DEFAULT_HOVER_LIST_ALL_GPUS)))
        self._show_throttle(float(config.get("throttle_temp_c", 0) or 0),
                            self.temperature_unit.currentData())

        L = constants.lhm
        try:
            lhm_port = int(config.get("lhm_port", L.HTTP_PORT))
        except (TypeError, ValueError):
            lhm_port = L.HTTP_PORT
        self.lhm_port.blockSignals(True)
        self.lhm_port.setValue(lhm_port if L.MIN_PORT <= lhm_port <= L.MAX_PORT else L.HTTP_PORT)
        self.lhm_port.blockSignals(False)
        self.lhm_username.setText(str(config.get("lhm_username", "") or ""))
        # A blob this Windows user cannot decrypt (a config copied from another account or PC, DPAPI
        # broken) shows as an empty field with a hint, and is KEPT until the user types a new password
        # or clears the field (secret_store logs a WARNING once).
        self._lhm_password_blob = str(config.get("lhm_password_protected", "") or "")
        self._restore_lhm_password()
        self.refresh_lhm_status()

        self.monitor_cpu.blockSignals(False)
        self.monitor_gpu.blockSignals(False)
        self.monitor_ram.blockSignals(False)
        self.monitor_vram.blockSignals(False)
        self.show_temps.blockSignals(False)
        self.show_power.blockSignals(False)
        self.show_memory_labels.blockSignals(False)
        self.hardware_in_hover_card.blockSignals(False)
        self.temperature_unit.blockSignals(False)
        self.gpu_adapter.blockSignals(False)
        self.hover_list_all_gpus.blockSignals(False)
        # Signals were blocked above, so _on_monitor_toggled never fired - sync the dependent
        # (temp/power) cards' enabled state to the just-loaded CPU/GPU monitor values directly.
        self._sync_dependent_cards()
        # widget_display_mode / widget_display_order are loaded by the Widget page now.

        d = constants.config.defaults
        self.cpu_load_high.setValue(int(config.get("cpu_load_high_threshold", d.DEFAULT_CPU_LOAD_HIGH_THRESHOLD)))
        self.cpu_load_low.setValue(int(config.get("cpu_load_low_threshold", d.DEFAULT_CPU_LOAD_LOW_THRESHOLD)))
        self.gpu_load_high.setValue(int(config.get("gpu_load_high_threshold", d.DEFAULT_GPU_LOAD_HIGH_THRESHOLD)))
        self.gpu_load_low.setValue(int(config.get("gpu_load_low_threshold", d.DEFAULT_GPU_LOAD_LOW_THRESHOLD)))

    # --- GPU picker / temperature unit -------------------------------------------------------
    def _load_gpu_adapters(self, saved: str) -> None:
        """Fill the GPU picker from this machine's real adapters (DXGI, ~0.3 ms, no device created).
        A saved pick that is not present right now stays listed, so saving does not drop it."""
        self.gpu_adapter.clear()
        self.gpu_adapter.addItem(self.i18n.GPU_ADAPTER_AUTO, userData=constants.gpu.ADAPTER_AUTO)
        names = []
        # Phantom duplicates of one GPU (#609) dropped by the PDH set the GPU poll last saw - none
        # dropped before it has seen one, so the switch below may show until then.
        real = gpu_adapters.hardware_adapters(gpu_adapters.collapse_phantom_duplicates(
            gpu_adapters.enumerate_adapters() or [], gpu_adapters.last_pdh_luids()))
        for a in real:
            name = a.name.strip()
            if name and name.casefold() not in {n.casefold() for n in names}:
                names.append(name)
        for name in names:   # the driver's name: in its own face if the UI face lacks it
            su.add_combo_item_in_face(self.gpu_adapter, name, name)
        saved = saved.strip()
        idx = 0
        if saved:
            idx = next((i for i in range(self.gpu_adapter.count())
                        if str(self.gpu_adapter.itemData(i)).casefold() == saved.casefold()), -1)
            if idx < 0:
                su.add_combo_item_in_face(self.gpu_adapter, saved, saved)
                idx = self.gpu_adapter.count() - 1
        self.gpu_adapter.setCurrentIndex(idx)
        su.keep_combo_face(self.gpu_adapter)
        self._gpu_adapter_card.setVisible(len(names) >= 2 or bool(saved))
        # The list counts cards, not names: two identical cards are listed as #1 and #2. Not kept up
        # for a saved pick like the picker is - with one GPU there is no list to switch.
        self._hover_gpus_card.setVisible(len(real) >= 2)

    def _throttle_c(self) -> int:
        """The throttle slider's value as stored: whole Celsius, 0 = off."""
        shown = int(self.throttle_temp.value())
        if shown <= self.throttle_temp.slider.minimum():   # the "Off" stop (0 °C / 32 °F)
            return 0
        c = int(round(helpers.unit_to_celsius(shown, self._throttle_unit)))
        return max(1, min(self.THROTTLE_MAX_C, c))   # a non-zero pick never collapses to "Off"

    def _show_throttle(self, celsius: float, unit: str) -> None:
        """Show a stored throttle temperature (Celsius) on the slider in ``unit``."""
        self._throttle_unit = unit if unit else constants.hardware.temperature.CELSIUS
        self.throttle_temp.blockSignals(True)
        self.throttle_temp.setSuffix(helpers.temperature_symbol(self._throttle_unit))
        # The scale starts at the user-unit value of the Celsius minimum (0 °C = 32 °F, shown "Off"),
        # so every stop above it is a real, positive Celsius threshold (L6: a 0 °F floor saved
        # anything under ~33 °F as 1 °C).
        lo = int(round(helpers.celsius_to_unit(0, self._throttle_unit)))
        hi = int(round(helpers.celsius_to_unit(self.THROTTLE_MAX_C, self._throttle_unit)))
        self.throttle_temp.setRange(lo, hi)
        self.throttle_temp.setValue(int(round(helpers.celsius_to_unit(celsius, self._throttle_unit)))
                                    if celsius > 0 else lo)
        self.throttle_temp.blockSignals(False)
        self.throttle_temp.setSpecialValueText(str(getattr(self.i18n, "CONN_PLAN_OFF", "Off")))

    def _on_temperature_unit_changed(self, _index: int) -> None:
        self._show_throttle(self._throttle_c(), self.temperature_unit.currentData())
        self.on_change()

    # --- CPU/GPU label colour -------------------------------------------------------------------
    @staticmethod
    def _is_hex(text: str) -> bool:
        t = (text or "").strip()
        return len(t) == 7 and t.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in t[1:])

    def _label_hex(self, key: str) -> str:
        """The last COMPLETE #RRGGBB in the field. A half-typed value never reaches the config - saving
        mid-edit keeps the colour the user had, not the default (validation would reset a partial one)."""
        text = getattr(self, f"{key}_input").text().strip()
        if self._is_hex(text):
            self._last_valid_hex[key] = text.upper()
        return self._last_valid_hex[key]

    def _paint_swatch(self, key: str, hex_code: str) -> None:
        if self._is_hex(hex_code):
            getattr(self, f"{key}_button").setStyleSheet(
                f"background-color: {hex_code}; border: 1px solid #5A5A5A; border-radius: 4px;")

    def set_color_input(self, key: str, hex_code: str) -> None:
        """Set a custom label colour (from load_settings or the colour dialog); key is a config key."""
        if key not in self.LABEL_COLOR_KEYS:
            return
        line = getattr(self, f"{key}_input")
        line.blockSignals(True)
        line.setText(QColor(hex_code).name().upper() if QColor.isValidColorName(hex_code) else hex_code)
        line.blockSignals(False)
        if self._is_hex(line.text()):
            self._last_valid_hex[key] = line.text().upper()
        self._paint_swatch(key, line.text())
        self.on_change()

    def _on_label_hex_edited(self, key: str) -> None:
        """Typing in a hex field: only a complete #RRGGBB updates the swatch, the stored colour and the
        live preview; keystrokes in between change nothing."""
        text = getattr(self, f"{key}_input").text().strip()
        if not self._is_hex(text):
            return
        self._last_valid_hex[key] = text.upper()
        self._paint_swatch(key, text)
        self.on_change()

    def _on_label_color_changed(self, _index: int) -> None:
        self.label_colors_container.setVisible(self.label_color.currentData() == "custom")
        self.layout_changed.emit()
        self.on_change()

    def _on_monitor_toggled(self, checked: bool):
        """A monitor was toggled. When turned ON, ask the Widget page (via the dialog) to make sure the
        widget isn't in network-only mode, so the new stat is actually visible. Display-mode itself now
        lives on the Widget page, so this page only signals intent."""
        if checked:
            self.hardware_enabled.emit()
        self._sync_dependent_cards()
        self.on_change()

    def _set_card_enabled(self, card: SettingCard, enabled: bool) -> None:
        from netspeedtray.views.settings.pages._fluent import set_card_enabled
        set_card_enabled(card, enabled)

    def _sync_dependent_cards(self) -> None:
        """Gray out the toggles that have nowhere to render (Win11 dependent-control pattern):
        temperature & power ride on the CPU/GPU utilization lines, so they need at least one of CPU/GPU
        on. RAM and VRAM are never grayed - since 2.2.1 each shows on its own, without CPU / GPU
        monitoring (a memory-only row). The GPU picker serves GPU and VRAM alike (VRAM follows the
        pick), the hover-card switch any of the four readouts, and the memory labels RAM or VRAM."""
        cpu_on, gpu_on = self.monitor_cpu.isChecked(), self.monitor_gpu.isChecked()
        ram_on, vram_on = self.monitor_ram.isChecked(), self.monitor_vram.isChecked()
        has_util = cpu_on or gpu_on
        any_hw = has_util or ram_on or vram_on
        self._set_card_enabled(self._temps_card, has_util)
        self._set_card_enabled(self._power_card, has_util)
        self._set_card_enabled(self._hover_card_card, any_hw)
        self._set_card_enabled(self._ram_card, True)
        self._set_card_enabled(self._vram_card, True)
        self._set_card_enabled(self._gpu_adapter_card, gpu_on or vram_on)
        self._set_card_enabled(self._hover_gpus_card, gpu_on)
        # The labels switch only changes memory shown BESIDE a usage row (RAM with CPU, VRAM with GPU):
        # a memory-only row always draws its "RAM" / "VRAM" (a bare number would not say what it is).
        mem_on = (ram_on and cpu_on) or (vram_on and gpu_on)
        self._set_card_enabled(self._mem_labels_card, mem_on)
        # A greyed card says why (rc.2 G6). Qt shows a tooltip on a disabled widget, and the card's
        # children (the dimmed toggle) carry none of their own, so hovering anywhere on it explains.
        needs_util = self.i18n.HARDWARE_NEEDS_CPU_OR_GPU_TOOLTIP
        self._temps_card.setToolTip(self.i18n.SHOW_HARDWARE_TEMPS_TOOLTIP if has_util
                                    else f"{needs_util}\n\n{self.i18n.SHOW_HARDWARE_TEMPS_TOOLTIP}")
        self._power_card.setToolTip(self.i18n.SHOW_HARDWARE_POWER_TOOLTIP if has_util
                                    else f"{needs_util}\n\n{self.i18n.SHOW_HARDWARE_POWER_TOOLTIP}")
        self._hover_card_card.setToolTip("" if any_hw else self.i18n.HARDWARE_NEEDS_ANY_MONITOR_TOOLTIP)
        self._ram_card.setToolTip("")
        self._vram_card.setToolTip("")
        self._gpu_adapter_card.setToolTip("" if (gpu_on or vram_on) else self.i18n.HARDWARE_NEEDS_GPU_TOOLTIP)
        self._hover_gpus_card.setToolTip("" if gpu_on else self.i18n.HARDWARE_NEEDS_GPU_TOOLTIP)
        self._mem_labels_card.setToolTip("" if mem_on else self._mem_labels_reason(cpu_on, gpu_on, ram_on, vram_on))

    def _mem_labels_reason(self, cpu_on: bool, gpu_on: bool, ram_on: bool, vram_on: bool) -> str:
        """Why the memory-labels card is greyed: no memory readout is on, or each one that is on is a
        memory-only row (its usage monitor is off) that always shows its label. The reason names only
        the monitor that would help: RAM needs CPU, VRAM needs GPU (A5 - RAM alone used to say "CPU or
        GPU", and turning GPU on did nothing)."""
        if not (ram_on or vram_on):
            return self.i18n.SHOW_MEMORY_LABELS_INACTIVE_TOOLTIP          # "Turn on RAM or VRAM usage..."
        if ram_on and vram_on:
            return self.i18n.HARDWARE_NEEDS_CPU_OR_GPU_TOOLTIP            # either would pair with its memory
        if ram_on:
            return self.i18n.HARDWARE_NEEDS_CPU_TOOLTIP                   # "Turn on CPU monitoring..."
        return self.i18n.HARDWARE_NEEDS_GPU_TOOLTIP                       # "Turn on GPU monitoring..."

    def get_settings(self) -> Dict[str, Any]:
        return {
            "monitor_cpu_enabled": self.monitor_cpu.isChecked(),
            "monitor_gpu_enabled": self.monitor_gpu.isChecked(),
            "monitor_ram_enabled": self.monitor_ram.isChecked(),
            "monitor_vram_enabled": self.monitor_vram.isChecked(),
            "show_memory_labels": self.show_memory_labels.isChecked(),
            "show_hardware_temps": self.show_temps.isChecked(),
            "show_hardware_power": self.show_power.isChecked(),
            "hardware_in_hover_card": self.hardware_in_hover_card.isChecked(),
            "hardware_label_style": self.label_style.currentData(),
            "hardware_label_color": self.label_color.currentData(),
            "cpu_label_color": self._label_hex("cpu_label_color"),
            "gpu_label_color": self._label_hex("gpu_label_color"),
            "cpu_load_high_threshold": float(self.cpu_load_high.value()),
            "cpu_load_low_threshold": float(self.cpu_load_low.value()),
            "gpu_load_high_threshold": float(self.gpu_load_high.value()),
            "gpu_load_low_threshold": float(self.gpu_load_low.value()),
            "throttle_temp_c": self._throttle_c(),
            "temperature_unit": self.temperature_unit.currentData() or constants.hardware.temperature.CELSIUS,
            "gpu_adapter": str(self.gpu_adapter.currentData() or constants.gpu.ADAPTER_AUTO),
            "hover_list_all_gpus": self.hover_list_all_gpus.isChecked(),
            "lhm_port": int(self.lhm_port.value()),
            "lhm_username": self.lhm_username.text(),
            "lhm_password_protected": self._lhm_password_setting(),
        }
