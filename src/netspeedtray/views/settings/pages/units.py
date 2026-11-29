"""
Units and "Speed text layout" (was "Interface Layout" until 2.2.2 D7), embedded in the Appearance page.
"""
from typing import Dict, Any, Callable, Optional, Tuple

from PyQt6.QtWidgets import QWidget

from netspeedtray import constants
from netspeedtray.utils.components import Win11Toggle, Win11Segmented, SettingCard, Win11ComboBox
from netspeedtray.utils.helpers import line_spacing_px, get_unit_labels_for_type
from netspeedtray.views.settings.pages._fluent import section_header, page_layout, as_int

# The "Speed units" choices (#633), in list order: (unit_type, speed_display_mode). None is the separator
# between the everyday decimal units and the binary ones. One choice stands for the old "Unit type" combo
# plus the "Always show megabytes" switch; the config keys and their values are unchanged.
SPEED_UNIT_CHOICES: Tuple[Optional[Tuple[str, str]], ...] = (
    ("bits_decimal", "always_mbps"),
    ("bits_decimal", "auto"),
    ("bytes_decimal", "always_mbps"),
    ("bytes_decimal", "auto"),
    None,
    ("bits_binary", "always_mbps"),
    ("bits_binary", "auto"),
    ("bytes_binary", "always_mbps"),
    ("bytes_binary", "auto"),
)


def speed_units_text(i18n, unit_type: str, speed_display_mode: str) -> str:
    """A choice's text, from the unit labels the widget paints: the mega and giga units for the fixed
    mode ("Mbps · Gbps"), kilo to giga for automatic ("Kbps · Mbps · Gbps"). No string per entry, and a
    locale that translates its units ("Mbit/s") shows its own. The labels are Latin/Cyrillic/CJK runs
    around a neutral middle dot, so a right-to-left (Hebrew) list keeps them in reading order as one
    left-to-right run - no bidi marks, which Segoe UI has no glyph for (see _line_spacing_text)."""
    labels = [str(label) for label in get_unit_labels_for_type(i18n, unit_type, False)]
    return " · ".join(labels[2:] if speed_display_mode == "always_mbps" else labels[1:])


class UnitsPage(QWidget):
    def __init__(self, i18n, on_change: Callable[[], None]):
        super().__init__()
        self.i18n = i18n
        self.on_change = on_change
        self._setup_ui()

    def _tr(self, key: str, default: str) -> str:
        from netspeedtray.utils.helpers import tr
        return tr(self.i18n, key, default)

    def _setup_ui(self):
        # 2.0 IA: one Win11 Settings card per setting under light section captions (was QGroupBox grids).
        # Control objects + load/get wiring are unchanged.
        layout = page_layout(self)

        # --- Data Format ---
        layout.addWidget(section_header(self._tr("DISPLAY_FORMAT_GROUP", "Data Format")))

        # Speed units (#633): one choice for the unit family and fixed vs automatic sizing - it replaced
        # the "Unit type" combo and the "Always show megabytes" switch. Each item's data is
        # (unit_type, speed_display_mode); the separator item is disabled, so arrows and the wheel skip it.
        speed_units_label = self._tr("SPEED_UNITS_LABEL", "Speed units")
        self.speed_units = Win11ComboBox()
        for choice in SPEED_UNIT_CHOICES:
            if choice is None:
                self.speed_units.insertSeparator(self.speed_units.count())
            else:
                self.speed_units.addItem(speed_units_text(self.i18n, *choice), choice)
        self.speed_units.setMinimumWidth(180)
        self.speed_units.currentIndexChanged.connect(self.on_change)
        # The card names the combo (title) and describes it (description) for Narrator - so no
        # setAccessibleName here: name_controls skips a control that is already named.
        layout.addWidget(SettingCard(
            speed_units_label,
            description=self._tr("SPEED_UNITS_DESC", "The widget only uses the units shown. Mbps matches "
                                                     "internet plans, MB/s matches download apps."),
            control=self.speed_units))

        # Decimals - a 3-value enum {0,1,2}: a segmented control is the native Win11 idiom, NOT a
        # continuous slider (which implied a magnitude and showed a meaningless "1").
        self.decimal_places = Win11Segmented([("0", 0), ("1", 1), ("2", 2)])
        self.decimal_places.valueChanged.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.DECIMAL_PLACES_LABEL, control=self.decimal_places))

        # --- Speed text layout (INTERFACE_LAYOUT_GROUP; "Interface layout" until 2.2.2 D7) ---
        layout.addWidget(section_header(self._tr("INTERFACE_LAYOUT_GROUP", "Speed text layout")))

        # NOTE: the old "Text Alignment" (left/center/right) control was removed in 2.0 - it was wired
        # into config but never consulted by any drawText call (the widget is right-anchored to the tray
        # and left-aligns its content), so the three options did nothing. The orphan config key is left
        # in the schema for back-compat; nothing reads it.

        self.swap_upload_download = Win11Toggle(label_text="")
        self.swap_upload_download.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.SWAP_UPLOAD_DOWNLOAD_LABEL,
                                     control=self.swap_upload_download))

        self.hide_arrows = Win11Toggle(label_text="")
        self.hide_arrows.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.HIDE_ARROWS_LABEL, control=self.hide_arrows))

        self.hide_unit_suffix = Win11Toggle(label_text="")
        self.hide_unit_suffix.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.HIDE_UNIT_SUFFIX_LABEL, control=self.hide_unit_suffix))

        self.short_unit_labels = Win11Toggle(label_text="")
        self.short_unit_labels.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.SHORT_UNIT_LABELS_LABEL, control=self.short_unit_labels))

        # Extra px between the upload/download rows on top of the font's line height; 1 = old fixed gap.
        # Shown as offsets from the default ("-4 .. -1, Default, +1 .. +4"); each segment's value is the
        # stored px (default + offset). Raw px made "0" look like the default while "+1" was it.
        defaults = constants.config.defaults
        # wrap: the localized "Default" segment makes the row ~460-510 px - the widest control in
        # Settings - so let it break onto two rows rather than raise the window's minimum width.
        self.line_spacing = Win11Segmented([(self._line_spacing_text(v), v)
                                            for v in range(defaults.LINE_SPACING_MIN, defaults.LINE_SPACING_MAX + 1)],
                                           wrap=True)
        self.line_spacing.valueChanged.connect(self.on_change)
        layout.addWidget(SettingCard(self._tr("LINE_SPACING_LABEL", "Line spacing"),
                                     description=self._tr("LINE_SPACING_OFFSET_DESCRIPTION",
                                                          "Gap between the upload and download rows, "
                                                          "in pixels from the default"),
                                     control=self.line_spacing))

        layout.addStretch()

    def _line_spacing_text(self, px: int) -> str:
        """A line-spacing segment's text: "Default" for the default gap, else the signed px offset
        from it ("-4" .. "+4")."""
        offset = px - constants.config.defaults.DEFAULT_LINE_SPACING
        if not offset:
            return self._tr("LINE_SPACING_DEFAULT_OPTION", "Default")
        # A right-to-left (Hebrew) segment read "1+" / "4-": the sign is direction-neutral and lands
        # on the far side of the digit. An LTR embedding (LRE ... PDF) keeps "+1" one left-to-right
        # unit (Qt's bidi, checked with QTextLayout). Not the LRI/PDI isolates: Segoe UI, the Hebrew UI
        # face, has no glyph for those, and Qt then maps every installed font file (~850) looking for
        # one. Only there: most CJK/Bengali UI faces lack even LRE/PDF. The segment's value is
        # separate from its text, so nothing maps the label back.
        text = f"{offset:+d}"
        return f"\u202a{text}\u202c" if getattr(self.i18n, "is_rtl", False) is True else text

    def load_settings(self, config: Dict[str, Any]):
        # Speed units: the entry for unit_type + speed_display_mode (an unknown pair keeps the default).
        defaults = constants.config.defaults
        choice = (config.get("unit_type", defaults.DEFAULT_UNIT_TYPE),
                  config.get("speed_display_mode", defaults.DEFAULT_SPEED_DISPLAY_MODE))
        idx = self._speed_units_index(choice)
        if idx < 0:
            idx = self._speed_units_index((defaults.DEFAULT_UNIT_TYPE, defaults.DEFAULT_SPEED_DISPLAY_MODE))
        self.speed_units.setCurrentIndex(max(0, idx))

        # Others
        self.decimal_places.setValue(as_int(config.get("decimal_places"),
                                            constants.config.defaults.DEFAULT_DECIMAL_PLACES))

        # Toggles
        self.swap_upload_download.setChecked(config.get("swap_upload_download", constants.config.defaults.DEFAULT_SWAP_UPLOAD_DOWNLOAD))
        self.hide_arrows.setChecked(config.get("hide_arrows", False))
        self.hide_unit_suffix.setChecked(config.get("hide_unit_suffix", False))
        self.short_unit_labels.setChecked(config.get("short_unit_labels", constants.config.defaults.DEFAULT_SHORT_UNIT_LABELS))
        # The renderer's and the layout's rule (line_spacing_px), plus the range: the control has no
        # segment for a value outside it and would keep no value at all.
        defaults = constants.config.defaults
        spacing = line_spacing_px(config.get("line_spacing"))
        if not defaults.LINE_SPACING_MIN <= spacing <= defaults.LINE_SPACING_MAX:
            spacing = defaults.DEFAULT_LINE_SPACING
        self.line_spacing.setValue(spacing)


    def get_settings(self) -> Dict[str, Any]:
        unit_type, speed_mode = self.current_speed_units()

        return {
            "unit_type": unit_type,
            "speed_display_mode": speed_mode,
            "decimal_places": self.decimal_places.value(),
            "swap_upload_download": self.swap_upload_download.isChecked(),
            "hide_arrows": self.hide_arrows.isChecked(),
            "hide_unit_suffix": self.hide_unit_suffix.isChecked(),
            "short_unit_labels": self.short_unit_labels.isChecked(),
            "line_spacing": self.line_spacing.value(),
        }

    def _speed_units_index(self, choice: Tuple[str, str]) -> int:
        """The list row holding ``choice`` (unit_type, speed_display_mode), or -1. A loop, not findData:
        the data is a Python tuple, which QVariant compares by identity."""
        for row in range(self.speed_units.count()):
            data = self.speed_units.itemData(row)
            if isinstance(data, tuple) and tuple(data) == tuple(choice):
                return row
        return -1

    def current_speed_units(self) -> Tuple[str, str]:
        """(unit_type, speed_display_mode) of the selected Speed units entry."""
        data = self.speed_units.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            return data[0], data[1]
        defaults = constants.config.defaults
        return defaults.DEFAULT_UNIT_TYPE, defaults.DEFAULT_SPEED_DISPLAY_MODE

    def current_unit_type(self) -> str:
        return self.current_speed_units()[0]
