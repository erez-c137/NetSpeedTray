"""
Mini Graph settings section (Widget page).

Moved from the Appearance page by the 2.2 Settings IA pass: the graph is a "what the widget shows"
decision (it gained split graphs, a fixed scale and a plan-speed line, and the hardware graphs follow
the display mode), so it sits on the Widget page with the other layout choices. It goes LAST there,
so the fixed-scale reveal grows at the bottom of the page and shifts nothing.

Embedded as a section (the way Appearance embeds UnitsPage / ColorsPage). The controls, their config
keys and the load/get wiring moved as-is.
"""
from typing import Dict, Any, Callable, Optional

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QWidget, QVBoxLayout, QLabel

from netspeedtray import constants
from netspeedtray.constants.styles import styles as tokens
from netspeedtray.utils import styles as style_utils
from netspeedtray.utils.helpers import format_percent
from netspeedtray.utils.components import Win11Slider, Win11Toggle, Win11ComboBox, SettingCard
from netspeedtray.views.settings.pages._fluent import (
    section_header, page_layout, as_int, LastValidHex, ThemedColorPair, swatch_style, AccentNote)


class MiniGraphSection(QWidget):
    """Show Mini Graph, style, position, timespan, opacity, split upload/download, fixed scale (+ headroom,
    plan line)."""

    layout_changed = pyqtSignal()

    # The mini graph's direction colours (#117), a dark- and a light-taskbar value each (2.2 rc.2).
    COLOR_KEYS = tuple(f"{stem}_{suffix}" for stem in ("graph_upload_color", "graph_download_color")
                       for suffix in constants.config.defaults.THEME_SUFFIXES)

    def __init__(self, i18n, on_change: Callable[[], None],
                 color_dialog_callback: Optional[Callable[[str], None]] = None):
        super().__init__()
        self.i18n = i18n
        self.on_change = on_change
        # SettingsDialog._open_color_dialog(key) - the same QColorDialog flow the Appearance colours use.
        self.open_color_dialog = color_dialog_callback or (lambda _key: None)
        self._hex = LastValidHex({k: constants.config.defaults.DEFAULT_CONFIG[k] for k in self.COLOR_KEYS})
        self._swatches: Dict[str, tuple] = {}   # config key -> (swatch button, hex field)
        self._setup_ui()

    def _setup_ui(self) -> None:
        layout = page_layout(self)

        layout.addWidget(section_header(self.i18n.MINI_GRAPH_SECTION_TITLE))
        self.enable_graph = Win11Toggle(label_text="")
        self.enable_graph.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.ENABLE_GRAPH_LABEL, control=self.enable_graph))

        layout.addWidget(self._note(self.i18n.GRAPH_NOTE_TEXT))

        # Trend (a smoothed line), Bars (mirrored per-bucket bars) or Trend + bars (stored "detailed") -
        # the look of every mini graph, network and hardware alike. Grays out with the graph off, like
        # the split toggle.
        self.graph_style = Win11ComboBox()
        style_names = {"trend": self.i18n.GRAPH_STYLE_TREND, "bars": self.i18n.GRAPH_STYLE_BARS,
                       "detailed": self.i18n.GRAPH_STYLE_DETAILED}
        for style in constants.config.defaults.GRAPH_STYLE_CHOICES:
            self.graph_style.addItem(style_names[style], style)
        self.graph_style.currentIndexChanged.connect(lambda _i: self.on_change())
        self._style_card = SettingCard(self.i18n.GRAPH_STYLE_LABEL, self.i18n.GRAPH_STYLE_DESC,
                                       control=self.graph_style)
        layout.addWidget(self._style_card)

        # Where the graph sits (#691): behind the numbers (the default, as before 2.3), or in a strip of
        # its own to their left / right - the widget grows by the strip. Grays out with the graph off and
        # with separate graphs on (their panels keep the graph behind; _sync_position_card).
        self.graph_position = Win11ComboBox()
        position_names = {"behind": self.i18n.GRAPH_POSITION_BEHIND, "left": self.i18n.GRAPH_POSITION_LEFT,
                          "right": self.i18n.GRAPH_POSITION_RIGHT}
        for position in constants.config.defaults.GRAPH_POSITION_CHOICES:
            self.graph_position.addItem(position_names[position], position)
        self.graph_position.currentIndexChanged.connect(lambda _i: self.on_change())
        self._position_card = SettingCard(self.i18n.GRAPH_POSITION_LABEL, self.i18n.GRAPH_POSITION_DESC,
                                          control=self.graph_position)
        layout.addWidget(self._position_card)

        self.history_duration = Win11Slider(editable=False)
        hist_min, hist_max = constants.ui.history.HISTORY_MINUTES_RANGE
        self.history_duration.setRange(hist_min, hist_max)
        self.history_duration.setMinimumWidth(260)
        self.history_duration.valueChanged.connect(self.on_change)
        self._duration_card = SettingCard(self.i18n.HISTORY_DURATION_LABEL, control=self.history_duration)
        layout.addWidget(self._duration_card)

        self.graph_opacity = Win11Slider(editable=False)
        self.graph_opacity.setRange(constants.ui.sliders.OPACITY_MIN, constants.ui.sliders.OPACITY_MAX)
        self.graph_opacity.setMinimumWidth(260)
        self.graph_opacity.valueChanged.connect(self.on_change)
        self._opacity_card = SettingCard(self.i18n.GRAPH_OPACITY_LABEL, control=self.graph_opacity)
        layout.addWidget(self._opacity_card)

        # Upload / download line colours (#117), per taskbar theme. They gray out with the graph off.
        self._color_cards = []
        for stem, label in (("graph_upload_color", self.i18n.GRAPH_UPLOAD_COLOR_LABEL),
                            ("graph_download_color", self.i18n.GRAPH_DOWNLOAD_COLOR_LABEL)):
            pair = ThemedColorPair(self.i18n, stem, label, self.open_color_dialog, self._on_hex_edited)
            for key, button in pair.buttons.items():
                setattr(self, f"{key}_button", button)
                setattr(self, f"{key}_input", pair.inputs[key])
                self._swatches[key] = (button, pair.inputs[key])
            card = SettingCard(label, control=pair)
            self._color_cards.append(card)
            layout.addWidget(card)

        # The accent-taskbar note (#556), as on the Appearance page: shown only while the widget swaps
        # one of the two graph colours above for a readable text colour (set_accent_notes).
        self.accent_graph_note = AccentNote(self.i18n, ("graph_upload_color", "graph_download_color"))
        layout.addWidget(self.accent_graph_note)

        # The hardware graphs reuse the two settings right above, so the note sits under them (it used
        # to hang under Display Mode, a page away from the controls it describes).
        layout.addWidget(self._note(self.i18n.HARDWARE_GRAPH_NOTE))

        # Separate upload/download graphs (DU Meter-style), each on its own scale. It splits the mini
        # graph, so it grays out while the graph itself is off. Off by default.
        self.graph_split = Win11Toggle(label_text="")
        self.graph_split.toggled.connect(self.on_change)
        self._split_card = SettingCard(self.i18n.GRAPH_SPLIT_LABEL, self.i18n.GRAPH_SPLIT_DESC,
                                       control=self.graph_split)
        layout.addWidget(self._split_card)
        self.enable_graph.toggled.connect(lambda _on: self._sync_split_card())
        self.enable_graph.toggled.connect(lambda _on: self._sync_style_card())
        self.enable_graph.toggled.connect(lambda _on: self._sync_graph_dependents())
        self.enable_graph.toggled.connect(lambda _on: self._sync_position_card())
        self.graph_split.toggled.connect(lambda _on: self._sync_position_card())
        self.graph_style.currentIndexChanged.connect(lambda _i: self._sync_split_card())
        self.graph_style.currentIndexChanged.connect(lambda _i: self._sync_position_card())

        # Fixed scale (DU Meter-style): the axis tops out at the advertised plan speed instead of re-fitting
        # to the busiest recent sample. The plan speed is the one already set on the Network page, so there
        # is no second "how fast is my line" number to keep in sync. Off by default.
        self.graph_fixed_scale = Win11Toggle(label_text="")
        self.graph_fixed_scale.toggled.connect(self._on_graph_fixed_scale_toggle)
        self._fixed_card = SettingCard(self.i18n.GRAPH_FIXED_SCALE_LABEL, self.i18n.GRAPH_FIXED_SCALE_DESC,
                                       control=self.graph_fixed_scale)
        layout.addWidget(self._fixed_card)

        # Headroom + plan-speed line only mean something with the fixed scale on, so they sit in a
        # container shown with the toggle (same pattern as the custom arrow font/colors on Appearance).
        self.graph_scale_container = QWidget()
        scale_layout = QVBoxLayout(self.graph_scale_container)
        scale_layout.setContentsMargins(0, 0, 0, 0)
        scale_layout.setSpacing(tokens.SPACE_XS)
        self.graph_scale_headroom = Win11ComboBox()
        for pct in constants.config.defaults.GRAPH_SCALE_HEADROOM_CHOICES:
            self.graph_scale_headroom.addItem(format_percent(pct, self.i18n), pct)   # "%10" in tr_TR
        self.graph_scale_headroom.currentIndexChanged.connect(self._on_graph_headroom_changed)
        scale_layout.addWidget(SettingCard(self.i18n.GRAPH_SCALE_HEADROOM_LABEL, control=self.graph_scale_headroom))
        self.graph_show_ceiling = Win11Toggle(label_text="")
        self.graph_show_ceiling.toggled.connect(self.on_change)
        self._ceiling_card = SettingCard(self.i18n.GRAPH_SHOW_CEILING_LABEL, self.i18n.GRAPH_SHOW_CEILING_DESC,
                                         control=self.graph_show_ceiling)
        scale_layout.addWidget(self._ceiling_card)
        layout.addWidget(self.graph_scale_container)

    def set_accent_notes(self, swapped) -> None:
        """Show the accent-taskbar note while a graph colour is swapped (color_scheme.accent_swapped)."""
        if self.accent_graph_note.sync(swapped):
            self.layout_changed.emit()

    @staticmethod
    def _note(text: str) -> QLabel:
        note = QLabel(text)
        note.setWordWrap(True)
        note.setStyleSheet(
            f"color: {style_utils.semantic_colors()['text_secondary']}; background: transparent; padding: 0 2px;")
        return note

    # --- config ------------------------------------------------------------------
    def load_settings(self, config: Dict[str, Any]) -> None:
        self.enable_graph.setChecked(config.get("graph_enabled", True))
        self.history_duration.setValue(as_int(config.get("history_minutes"),
                                              constants.config.defaults.DEFAULT_HISTORY_MINUTES))
        # graph_opacity may be a float on disk (schema: (int, float)); the slider takes int only.
        self.graph_opacity.setValue(as_int(config.get("graph_opacity"),
                                           constants.config.defaults.DEFAULT_GRAPH_OPACITY))
        d = constants.config.defaults
        self.graph_fixed_scale.setChecked(bool(config.get("graph_fixed_scale", d.DEFAULT_GRAPH_FIXED_SCALE)))
        headroom_idx = self.graph_scale_headroom.findData(
            config.get("graph_scale_headroom", d.DEFAULT_GRAPH_SCALE_HEADROOM))
        if headroom_idx < 0:
            headroom_idx = self.graph_scale_headroom.findData(d.DEFAULT_GRAPH_SCALE_HEADROOM)
        self.graph_scale_headroom.setCurrentIndex(headroom_idx)
        self.graph_show_ceiling.setChecked(bool(config.get("graph_show_ceiling", d.DEFAULT_GRAPH_SHOW_CEILING)))
        self.graph_scale_container.setVisible(self.graph_fixed_scale.isChecked())
        self._sync_ceiling_card()
        self.graph_split.setChecked(bool(config.get("graph_split_directions", d.DEFAULT_GRAPH_SPLIT_DIRECTIONS)))
        self._sync_split_card()
        style_idx = self.graph_style.findData(config.get("graph_style", d.DEFAULT_GRAPH_STYLE))
        if style_idx < 0:   # a hand-edited value the combo doesn't offer
            style_idx = self.graph_style.findData(d.DEFAULT_GRAPH_STYLE)
        self.graph_style.setCurrentIndex(style_idx)
        position_idx = self.graph_position.findData(config.get("graph_position", d.DEFAULT_GRAPH_POSITION))
        if position_idx < 0:   # a hand-edited value the combo doesn't offer
            position_idx = self.graph_position.findData(d.DEFAULT_GRAPH_POSITION)
        self.graph_position.setCurrentIndex(position_idx)
        for key, (button, line) in self._swatches.items():
            c = str(config.get(key) or d.DEFAULT_CONFIG[key])
            button.setStyleSheet(swatch_style(c))
            line.setText(c)
        self._sync_style_card()
        self._sync_split_card()
        self._sync_graph_dependents()
        self._sync_position_card()

    def get_settings(self) -> Dict[str, Any]:
        return {
            "graph_enabled": self.enable_graph.isChecked(),
            "history_minutes": self.history_duration.value(),
            "graph_opacity": self.graph_opacity.value(),
            "graph_fixed_scale": self.graph_fixed_scale.isChecked(),
            "graph_scale_headroom": int(self.graph_scale_headroom.currentData()),
            "graph_show_ceiling": self.graph_show_ceiling.isChecked(),
            "graph_split_directions": self.graph_split.isChecked(),
            "graph_style": str(self.graph_style.currentData()),
            "graph_position": str(self.graph_position.currentData()),
            **{key: self._hex.get(key, line.text()) for key, (_b, line) in self._swatches.items()},
        }

    def set_color_input(self, key: str, hex_code: str) -> None:
        """Show a picked colour in the field of config key ``key`` (e.g. ``graph_upload_color_light``)."""
        if key in self._swatches:
            button, line = self._swatches[key]
            line.setText(hex_code)
            button.setStyleSheet(swatch_style(hex_code))
            self.on_change()

    def _on_hex_edited(self, key: str, text: str) -> None:
        """Only a complete #RRGGBB repaints the swatch and reaches the live preview (S8)."""
        if not self._hex.remember(key, text):
            return
        self._swatches[key][0].setStyleSheet(swatch_style(text.strip()))
        self.on_change()

    # --- behavior ----------------------------------------------------------------
    def _on_graph_fixed_scale_toggle(self, checked: bool):
        self.graph_scale_container.setVisible(checked)
        self.layout_changed.emit()
        self.on_change()

    def _on_graph_headroom_changed(self, _index: int):
        self._sync_ceiling_card()
        self.on_change()

    def _sync_ceiling_card(self) -> None:
        """At 0% headroom the plan speed is the graph's top edge and no line is drawn, so gray the
        plan-speed-line toggle out."""
        self._set_card_enabled(self._ceiling_card, bool(self.graph_scale_headroom.currentData()))

    def _bars_style(self) -> bool:
        """The mirrored Bars style is split already, so separate graphs don't apply to it
        (widget_paint.split_requested)."""
        return self.graph_style.currentData() == "bars"

    def _sync_split_card(self) -> None:
        """Separate upload/download graphs split the mini graph, so gray the toggle out while it's off -
        and with the Bars style, which shows upload and download apart already. The stored choice
        is kept either way."""
        self._set_card_enabled(self._split_card, self.enable_graph.isChecked() and not self._bars_style())

    def _sync_graph_dependents(self) -> None:
        """Timespan, opacity, the line colours and the fixed scale (with its headroom / plan line) only
        shape the mini graph, so they grey out while it is off, like the style and split cards (S9)."""
        on = self.enable_graph.isChecked()
        for card in (self._duration_card, self._opacity_card, *self._color_cards, self._fixed_card):
            self._set_card_enabled(card, on)
        self.graph_scale_container.setEnabled(on)

    def _sync_style_card(self) -> None:
        """The style is the mini graph's look, so it grays out while the graph is off."""
        self._set_card_enabled(self._style_card, self.enable_graph.isChecked())

    def _sync_position_card(self) -> None:
        """The position only places the combined graph: gray it out while the graph is off, and while
        separate upload/download graphs are on (each panel keeps its graph behind its row) - unless
        the Bars style sets them aside."""
        split = self.graph_split.isChecked() and not self._bars_style()
        self._set_card_enabled(self._position_card, self.enable_graph.isChecked() and not split)

    @staticmethod
    def _set_card_enabled(card: SettingCard, enabled: bool) -> None:
        """The Win11 dependent-control look (shared helper - HardwarePage's docstring applies)."""
        from netspeedtray.views.settings.pages._fluent import set_card_enabled
        set_card_enabled(card, enabled)
