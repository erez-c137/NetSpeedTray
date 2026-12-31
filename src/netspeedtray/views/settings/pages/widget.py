"""
Widget Settings Page (2.0 IA).

Everything about the on-taskbar widget itself - how its stats are laid out (display mode + order),
where it sits and how it behaves on the taskbar (preferred monitor, show on all taskbars, free-move,
free-float, keep-visible-in-fullscreen), and the mini graph. These controls used to be scattered across the
General page (behavior, preferred monitor), the Hardware page (layout) and the Appearance page (mini
graph); the 2.0 IA and the 2.2 IA pass gather them here so "the widget" is one place.

Slider→Segmented and QListWidget upgrades are intentionally NOT done here - the controls move as-is
(same widgets, same config mappings) so the reshuffle can't silently corrupt a saved value.
"""
from typing import Dict, Any, Callable, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QWidget, QComboBox, QLabel

from netspeedtray import constants
from netspeedtray.utils import styles as su
from netspeedtray.utils.helpers import fixed_digits
from netspeedtray.utils.components import Win11Toggle, SettingCard, Win11ComboBox
from netspeedtray.views.settings.pages._fluent import section_header, page_layout
from netspeedtray.views.settings.pages.mini_graph_section import MiniGraphSection
from netspeedtray.views.settings.pages.general import strip_mnemonic


class WidgetPage(QWidget):
    """Layout (display mode + order), on-taskbar placement/behavior, and the mini graph."""

    layout_changed = pyqtSignal()

    def __init__(self, i18n, on_change: Callable[[], None],
                 color_dialog_callback: Optional[Callable[[str], None]] = None,
                 placement_scale_provider: Optional[Callable[[Any], Optional[float]]] = None):
        super().__init__()
        self.i18n = i18n
        self.on_change = on_change
        self._color_dialog_callback = color_dialog_callback   # the Mini graph colour swatches
        # The main widget's placement scale for a taskbar (#695), so the pin card's left-end check
        # converts the bar's rects exactly as the placement does; None -> the taskbar's own scale.
        self._placement_scale_provider = placement_scale_provider
        self._setup_ui()

    def _setup_ui(self) -> None:
        layout = page_layout(self)

        # --- Display mode ---
        layout.addWidget(section_header(self.i18n.WIDGET_DISPLAY_MODE_LABEL))
        self.display_mode_combo = Win11ComboBox()
        self.display_mode_combo.addItem(self.i18n.DISPLAY_MODE_NETWORK, userData="network_only")
        self.display_mode_combo.addItem(self.i18n.DISPLAY_MODE_COMBINED, userData="side_by_side")
        self.display_mode_combo.addItem(self.i18n.DISPLAY_MODE_STACKED_COLUMN, userData="side_by_stack")
        self.display_mode_combo.addItem(self.i18n.DISPLAY_MODE_CYCLE, userData="cycle")
        self.display_mode_combo.currentIndexChanged.connect(self.on_change)
        # Under a section header, not in a SettingCard - so it names itself.
        self.display_mode_combo.setAccessibleName(self.i18n.WIDGET_DISPLAY_MODE_LABEL)
        layout.addWidget(self.display_mode_combo)
        # (HARDWARE_GRAPH_NOTE moved to the Mini Graph section below, next to the opacity/timespan
        # controls it describes.)
        # ONE note slot under Display Mode, saying where the hardware went (set_display_mode_note):
        # "side_bar" - docked to a side taskbar with no room for it; "hover_card" - the Hardware page's
        # "Show hardware only when hovering the widget" is on, so the bar shows network only on any edge.
        self.display_mode_note = QLabel("")
        self.display_mode_note.setWordWrap(True)
        self.display_mode_note.setStyleSheet(
            f"color: {su.semantic_colors()['text_secondary']}; background: transparent; padding: 0 2px;")
        self.display_mode_note.setVisible(False)
        self._display_mode_note_kind: Optional[str] = None
        layout.addWidget(self.display_mode_note)

        # --- Display order ---
        layout.addWidget(section_header(self.i18n.WIDGET_DISPLAY_ORDER_LABEL))
        self.pos_combos: List[QComboBox] = []
        for i in range(3):
            combo = Win11ComboBox()
            combo.addItem(self.i18n.ORDER_TYPE_NETWORK, userData="network")
            combo.addItem(self.i18n.ORDER_TYPE_CPU, userData="cpu")
            combo.addItem(self.i18n.ORDER_TYPE_GPU, userData="gpu")
            combo.addItem(self.i18n.ORDER_TYPE_NONE, userData="none")
            combo.setMinimumWidth(160)
            combo.currentIndexChanged.connect(lambda _, idx=i: self._on_pos_changed(idx))
            layout.addWidget(SettingCard(getattr(self.i18n, f"ORDER_POSITION_{i+1}"), control=combo))
            self.pos_combos.append(combo)

        # --- Placement and visibility (was "Behavior", 2.2.2 D7): which taskbar, dragging, floating, and
        # when the widget steps out of the way (full screen, the app buttons). ---
        layout.addWidget(section_header(self.i18n.PLACEMENT_GROUP_TITLE))
        # Preferred Monitor (#72) - pin the widget to a specific display (default = primary). It picks
        # the taskbar the widget docks to, and "Float on a display without a taskbar" below only acts on
        # it, so it lives here with the other placement controls (moved from General, 2.2 IA pass).
        self.preferred_monitor_combo = Win11ComboBox()
        self.preferred_monitor_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.preferred_monitor_combo.setMinimumWidth(constants.ui.dialogs.MONITOR_COMBO_MIN_WIDTH)
        self._populate_monitor_combo()   # (re)connects on_change itself - connecting here too doubled it
        self._monitor_card = SettingCard(self.i18n.PREFERRED_MONITOR_LABEL, control=self.preferred_monitor_combo)
        layout.addWidget(self._monitor_card)
        # rc.2 W13: a chosen monitor with no taskbar of its own, with floating off, silently docked the
        # widget to the PRIMARY taskbar. Say so right under the picker (see _sync_monitor_note).
        self.monitor_note = QLabel("")
        self.monitor_note.setWordWrap(True)
        self.monitor_note.setStyleSheet(
            f"color: {su.semantic_colors()['text_secondary']}; background: transparent; padding: 0 2px;")
        self.monitor_note.setVisible(False)
        layout.addWidget(self.monitor_note)

        # "Show on all taskbars" (#229): a copy of the widget on every other taskbar. Right under
        # Preferred Monitor, which still picks where the main widget (the one you can drag) docks.
        self.show_on_all_taskbars = Win11Toggle(label_text="")
        self.show_on_all_taskbars.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.SHOW_ON_ALL_TASKBARS_LABEL,
                                     description=self.i18n.SHOW_ON_ALL_TASKBARS_DESC,
                                     control=self.show_on_all_taskbars))

        # Left-anchor pin (the reworked PR #554): anchor the widget to the FIRST shell thing on the
        # LEFT of a top/bottom taskbar - the Widgets/weather button's right edge when one is there,
        # else the bar's left edge - and keep it a fixed gap off it. Dragging still works (it saves
        # the offset FROM the anchor; Reset position clears it). It lives right next to "Show on
        # all taskbars" - both decide where the widget sits on the bar(s), ahead of the
        # free-move / float escape hatches below. Side bars and bars whose left end is busy (a
        # left-aligned Win11 bar, a Win10-style task list, a mirrored RTL bar with the clock at the
        # left end), and Free Move while it is on, grey the card out with a reason (_sync_pin_card,
        # re-checked on load, on show and on a Free Move flip); the placement ignores the pin in
        # those cases. The reason is said OUTSIDE the card too - a small secondary-text line under
        # it, the monitor_note pattern: a disabled card can't be reached by Tab or touch, and
        # Narrator lands on the greyed switch, so the switch's accessible description carries the
        # reason too (round-4 review; restored to the card description when the card enables),
        # while the cause here is a Windows setting the user can't see (the tooltip stays as a
        # bonus).
        self.pin_left_edge = Win11Toggle(label_text="")
        self.pin_left_edge.toggled.connect(self.on_change)
        self._pin_card = SettingCard(
            getattr(self.i18n, "PIN_LEFT_EDGE_LABEL", "Dock at the left end of the taskbar"),
            description=getattr(self.i18n, "PIN_LEFT_EDGE_DESC",
                                "Sits beside the Widgets button, or at the far left if Widgets is "
                                "turned off. Drag it along the bar to move it; Reset position "
                                "brings it back."),
            control=self.pin_left_edge)
        layout.addWidget(self._pin_card)
        # The grey-out reason's visible line (set together with the card in _sync_pin_card).
        self.pin_note = QLabel("")
        self.pin_note.setWordWrap(True)
        self.pin_note.setStyleSheet(
            f"color: {su.semantic_colors()['text_secondary']}; background: transparent; padding: 0 2px;")
        self.pin_note.setVisible(False)
        layout.addWidget(self.pin_note)

        self.free_move = Win11Toggle(label_text="")
        self.free_move.toggled.connect(self.on_change)
        self.free_move.toggled.connect(lambda _checked: self._sync_pin_card())
        layout.addWidget(SettingCard(self.i18n.FREE_MOVE_LABEL, control=self.free_move))

        # Lock position (#616): the same switch as the right-click menu's checkable item. Right under
        # Free Move - the other "how dragging behaves" control. Docked, it also keeps the widget where it
        # is when the tray grows or shrinks (2.3, #647 - PositionManager._apply_locked_position).
        self.position_locked = Win11Toggle(label_text="")
        self.position_locked.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(
            strip_mnemonic(getattr(self.i18n, "LOCK_POSITION_MENU_ITEM", "&Lock position")),
            description=getattr(self.i18n, "LOCK_POSITION_DESC", ""),
            control=self.position_locked))

        # #188: float the widget on a preferred monitor that has no taskbar of its own.
        self.free_float = Win11Toggle(label_text="")
        self.free_float.toggled.connect(self.on_change)
        self.free_float.toggled.connect(lambda _checked: self._sync_monitor_note())
        self._free_float_card = SettingCard(
            getattr(self.i18n, "FREE_FLOAT_LABEL", "Float on a display without a taskbar"),
            control=self.free_float)
        layout.addWidget(self._free_float_card)
        # Floating only ever applies to a chosen monitor (get_free_float_screen): with "Primary (auto)"
        # the switch does nothing, so it greys out (S9) - see _on_monitor_changed.
        self._sync_free_float_card()

        self.keep_visible_fullscreen = Win11Toggle(label_text="")
        self.keep_visible_fullscreen.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.KEEP_VISIBLE_FULLSCREEN_LABEL,
                                     control=self.keep_visible_fullscreen))

        # #24: on a horizontal Win11 taskbar the widget steps aside while the app buttons reach it.
        # Off = it stays put (and may cover them). The way back for a user who prefers that.
        self.hide_when_apps_cover = Win11Toggle(label_text="")
        self.hide_when_apps_cover.toggled.connect(self.on_change)
        layout.addWidget(SettingCard(self.i18n.HIDE_WHEN_APPS_COVER_LABEL,
                                     description=self.i18n.HIDE_WHEN_APPS_COVER_DESC,
                                     control=self.hide_when_apps_cover))

        # Every toggle the pin card's grey-out reads now exists: sync it once here (then on load,
        # on show and on a Free Move flip).
        self._sync_pin_card()

        # NOTE: there is intentionally no tray-offset slider. Free Move (drag the widget anywhere) is the
        # reposition escape hatch; the auto-position uses sensible default offsets. tray_offset_x/y remain
        # in config for the position engine (position_manager) but aren't surfaced as fiddly px sliders.

        # --- Mini Graph (moved from Appearance, 2.2 IA pass) - LAST on the page, so its fixed-scale
        # reveal grows at the bottom and shifts nothing above it.
        self.mini_graph_section = MiniGraphSection(self.i18n, self.on_change, self._color_dialog_callback)
        self.mini_graph_section.layout_changed.connect(self.layout_changed)
        layout.addWidget(self.mini_graph_section)

        layout.addStretch()

    # --- preferred monitor ------------------------------------------------------
    def _populate_monitor_combo(self) -> None:
        """Fill the preferred-monitor dropdown with detected screens.

        First entry is always "Primary (auto)" mapped to None. Subsequent
        entries are real QScreens labeled with their resolution. We store
        the screen's name() as userData so reselection survives reboots,
        while showing a friendlier label.

        Called on construction AND on every showEvent so users who plug in
        a monitor after the app started still see it in the dropdown.
        """
        # Remember the current selection so we can preserve it across refresh.
        previous_selection = self.preferred_monitor_combo.currentData() if self.preferred_monitor_combo.count() else None

        # Temporarily disconnect to avoid firing on_change during the rebuild.
        try:
            self.preferred_monitor_combo.currentIndexChanged.disconnect(self._on_monitor_changed)
        except (TypeError, RuntimeError):
            pass

        self.preferred_monitor_combo.clear()
        self.preferred_monitor_combo.addItem(self.i18n.PREFERRED_MONITOR_PRIMARY, userData=None)

        app = QGuiApplication.instance()
        if app is not None:
            primary = app.primaryScreen()
            for i, screen in enumerate(app.screens(), start=1):
                width, height, scale = self._native_mode(screen)
                # "Monitor 1" is a fixed label: its number in the language's own digits (Bengali "১");
                # the resolution and scale are technical values and stay Western.
                label = self.i18n.PREFERRED_MONITOR_ITEM.format(index=fixed_digits(i, self.i18n),
                                                                width=width, height=height,
                                                                scale=scale)
                if screen is primary:
                    label = f"{label} {self.i18n.PREFERRED_MONITOR_PRIMARY_TAG}"
                self.preferred_monitor_combo.addItem(label, userData=screen.name())

        # The saved monitor, while it is unplugged (S7): listed as "(not connected)" and kept, so an
        # untouched Save doesn't silently reset the choice to Primary. The runtime already falls back
        # to the primary display while it is away (position_manager).
        saved = getattr(self, "_saved_monitor", None)
        if saved and self.preferred_monitor_combo.findData(saved) < 0:
            # The device name ("\\.\DISPLAY2") is left-to-right text whose leading "\\." are
            # direction-neutral: in Hebrew they jumped to the far end ("2DISPLAY\.\\"). An LTR
            # embedding (LRE ... PDF) plus an LRM after it keeps it one left-to-right unit - its
            # trailing digit included - in any UI direction (Qt's bidi, checked with QTextLayout).
            # In a right-to-left UI a leading RLM makes the line itself RTL (Qt picks a label's
            # direction from its first strong character, which would otherwise be the "D").
            # Left to right the name needs no marks - and must get none: most CJK/Bengali UI faces have no
            # glyph for them, and Qt then searches every installed family (Segoe UI, the Hebrew face, has).
            rtl = QGuiApplication.layoutDirection() == Qt.LayoutDirection.RightToLeft
            name = f"\u200f\u202a{saved}\u202c\u200e" if rtl else saved
            self.preferred_monitor_combo.addItem(f"{name} {self.i18n.SETTINGS_NOT_CONNECTED_TAG}", userData=saved)

        # Restore previous selection if it still exists; otherwise fall back to "Primary (auto)".
        if previous_selection is not None:
            idx = self.preferred_monitor_combo.findData(previous_selection)
            if idx >= 0:
                self.preferred_monitor_combo.setCurrentIndex(idx)

        # Reconnect the change signal.
        self.preferred_monitor_combo.currentIndexChanged.connect(self._on_monitor_changed)
        self._fit_monitor_combo_width()
        self._sync_free_float_card()

    @staticmethod
    def _native_mode(screen) -> "tuple[int, int, int]":
        """``(width, height, scale %)`` as Windows Settings > Display shows them. Qt's geometry is in
        logical px - a 1920 x 1080 screen at 150 % reads 1280 x 720, which confused a tester (rc.4) -
        so scale it back by the screen's device pixel ratio."""
        from netspeedtray.utils.taskbar_utils import qt_screen_native_rect
        geom = screen.geometry()
        try:
            dpr = float(screen.devicePixelRatio()) or 1.0
        except Exception:
            dpr = 1.0
        native = qt_screen_native_rect(screen)
        if native is None:
            return geom.width(), geom.height(), int(round(dpr * 100))
        return native[2] - native[0], native[3] - native[1], int(round(dpr * 100))

    def _fit_monitor_combo_width(self) -> None:
        """Wide enough for the longest entry (it was cut off at 220 px: "Monitor 1: 1280 x 720
        (Hauptbildschirm)"), within MONITOR_COMBO_MIN/MAX_WIDTH; the open list always fits it."""
        combo = self.preferred_monitor_combo
        d = constants.ui.dialogs
        combo.ensurePolished()           # measure with the font the QSS paints, not the default one
        fm = combo.fontMetrics()
        text_w = max((fm.horizontalAdvance(combo.itemText(i)) for i in range(combo.count())), default=0)
        needed = text_w + d.MONITOR_COMBO_CHROME_PX
        combo.setMinimumWidth(max(d.MONITOR_COMBO_MIN_WIDTH, min(needed, d.MONITOR_COMBO_MAX_WIDTH)))
        combo.view().setMinimumWidth(needed)
        # A refill (a monitor plugged in) can change the width: let the card re-decide side by side vs
        # stacked now, not at the next window resize.
        card = getattr(self, "_monitor_card", None)
        if card is not None and card.width() > 0:
            card._reflow(card.width())

    def _on_monitor_changed(self, _index: int = 0) -> None:
        self._sync_free_float_card()
        self.on_change()

    def _sync_free_float_card(self) -> None:
        if hasattr(self, "_free_float_card"):
            MiniGraphSection._set_card_enabled(self._free_float_card,
                                               self.preferred_monitor_combo.currentData() is not None)
        self._sync_monitor_note()

    def _sync_monitor_note(self) -> None:
        """Show the "no taskbar on this monitor" note (rc.2 W13) when the chosen monitor is connected,
        has no taskbar of its own and floating is off - the one case where the widget docks to the
        primary taskbar instead. With floating on it floats there (#188); an unplugged monitor already
        reads "(not connected)" in the list. Re-checked on every change and each time the page shows."""
        note = getattr(self, "monitor_note", None)
        if note is None or not hasattr(self, "free_float"):
            return
        name = self.preferred_monitor_combo.currentData()
        show = False
        if name and not self.free_float.isChecked():
            try:
                from netspeedtray.utils.taskbar_utils import get_free_float_screen
                show = get_free_float_screen(name) is not None   # connected AND taskbar-less
            except Exception:
                show = False
        if show:
            note.setText(self.i18n.PREFERRED_MONITOR_NO_TASKBAR_NOTE.format(
                option=self.i18n.FREE_FLOAT_LABEL))
        if note.isVisibleTo(self) != show:
            note.setVisible(show)
            self.layout_changed.emit()

    def _placement_scale_for(self, info: Any) -> Optional[float]:
        """The placement's scale for ``info`` (placement_scale_provider), or None."""
        provider = getattr(self, "_placement_scale_provider", None)
        if provider is None:
            return None
        try:
            scale = provider(info)
        except Exception:
            return None
        if isinstance(scale, (int, float)) and not isinstance(scale, bool) and scale > 0:
            return float(scale)
        return None

    def _sync_pin_card(self) -> None:
        """Grey the left-anchor pin out where it would silently do nothing, and say why - on the
        card (tooltip, the rc.2 G6 precedent the Hardware page uses), on the switch's accessible
        description for Narrator (round-4 review), AND in a small visible line under it, the
        monitor_note pattern: a disabled card can't be reached by Tab or touch and Narrator only
        lands on the greyed switch, while the cause here is a Windows setting the user can't see:

        * "free_move" - Free Move is on: the pin steps aside while the widget floats, so the
          switch does nothing until Free Move is off;
        * "side" - a SIDE taskbar: the placement ignores the pin there (out of scope);
        * "left_busy" - a horizontal bar whose LEFT end is busy - the same test the placement
          makes: the pin falls back to the normal tray spot, so the widget stays next to the
          clock either way. Asked from PositionManager.left_end_is_free (the placement's own
          single source of truth, PR #604 third-round review) instead of repeating its checks
          here - a Win10-style task list at the left end, a left-aligned Win11 bar (TaskbarAl = 0)
          and a mirrored (RTL) bar with the clock at the left end all read the same in Settings
          as they do on the bar.

        Reads the same taskbar the widget docks to (preferred monitor honoured, like
        _sync_monitor_note); re-checked on every load, each time the page shows and on a Free
        Move flip. A horizontal bar - or a moment where the taskbar can't be read - leaves the
        card enabled."""
        reasons = {
            "free_move": getattr(self.i18n, "PIN_LEFT_EDGE_GREY_FREE_MOVE",
                                 "Turn off Free move to dock the widget at the left end."),
            "side": getattr(self.i18n, "PIN_LEFT_EDGE_GREY_SIDE",
                            "Only for taskbars at the top or bottom of the screen."),
            "left_busy": getattr(self.i18n, "PIN_LEFT_EDGE_GREY_LEFT_ALIGNED",
                                 "The left end of your taskbar is already in use, so the widget "
                                 "stays next to the clock."),
        }
        kind: Optional[str] = None
        try:
            from netspeedtray.utils.taskbar_utils import get_taskbar_info
            info = get_taskbar_info(
                preferred_screen_name=getattr(self, "_saved_monitor", None))
        except Exception:
            info = None
        free_move_on = bool(self.free_move.isChecked()) if hasattr(self, "free_move") else False
        if free_move_on:
            kind = "free_move"
        elif info is not None:
            try:
                edge = info.get_edge_position()
                if edge in (constants.taskbar.edge.LEFT, constants.taskbar.edge.RIGHT):
                    kind = "side"
                else:
                    # The placement's own test (PositionManager.left_end_is_free): a Win10-style
                    # task list at the left end, a left-aligned Win11 bar, or a mirrored bar with
                    # the clock/tray in the left half - exactly when the pin falls back to the
                    # tray spot, so the card must say so (the mirrored case the old local checks
                    # missed: the card stayed enabled while the widget sat by the clock).
                    from netspeedtray.core.position_manager import left_end_is_free
                    try:
                        from netspeedtray.core.system_events import read_taskbar_alignment
                        align = read_taskbar_alignment()
                    except Exception:
                        align = None   # registry unreadable: left_end_is_free still decides
                    # In the placement's own scale (#695): a wide tray judged at the taskbar's
                    # scale while the widget is placed at Qt's would grey the card for a pin
                    # that applies (or the reverse).
                    free, _span = left_end_is_free(info, info.get_screen(), align,
                                                   self._placement_scale_for(info))
                    if not free:
                        kind = "left_busy"
            except Exception:
                kind = None   # an unreadable bar: leave the card enabled (the probe decides)
        card = getattr(self, "_pin_card", None)
        if card is not None:
            MiniGraphSection._set_card_enabled(card, kind is None)
            # A greyed card says why; an enabled card carries no stale tooltip.
            card.setToolTip("" if kind is None else reasons[kind])
            # Narrator (round-4 review): while the card is greyed, the reason goes into the
            # switch's accessible description too (the widgets the card named); an enabled card
            # restores its own description - the setDescriptionVisible pattern.
            desc = getattr(card, "_desc_label", None)
            restore = desc.text() if (desc is not None and desc.isVisibleTo(card)) else ""
            for w in getattr(card, "_named", []):
                w.setAccessibleDescription(restore if kind is None else reasons[kind])
        # The same reason as a VISIBLE line under the card (PR #604 third-round review) - the
        # monitor_note pattern: text only when it shows, visibility flips emit layout_changed so
        # the dialog re-flows.
        note = getattr(self, "pin_note", None)
        if note is not None:
            show = kind is not None
            if show:
                note.setText(reasons[kind])
            if note.isVisibleTo(self) != show:
                note.setVisible(show)
                self.layout_changed.emit()
        self._pin_grey_kind = kind

    def showEvent(self, event):  # type: ignore[override]
        """Refresh the monitor dropdown whenever the page becomes visible.

        Catches the case where a user plugs/unplugs a monitor while the app
        is running, then opens Settings - the dropdown should reflect the
        current monitor topology, not the topology at app launch.
        """
        super().showEvent(event)
        if hasattr(self, "preferred_monitor_combo"):
            self._populate_monitor_combo()
        # A live re-check of the pin's grey-out: the taskbar may have moved edges since the last
        # load (the nice-to-have in the rework spec).
        if hasattr(self, "pin_left_edge"):
            self._sync_pin_card()

    # --- behavior ---------------------------------------------------------------
    def set_display_mode_note(self, kind: Optional[str]) -> None:
        """The note under Display Mode: None (hidden), "side_bar" (a side taskbar has no room for the
        hardware - it is in the hover card) or "hover_card" (the hover-card switch is on: the bar shows
        network only, and this Display Mode returns when it is turned off). The dialog decides on every
        preview update, so it follows the settings live; one label, so only one note ever shows."""
        texts = {"side_bar": self.i18n.SIDE_TASKBAR_HOVER_NOTE,
                 "hover_card": self.i18n.HOVER_CARD_DISPLAY_MODE_NOTE}
        kind = kind if kind in texts else None
        if kind == self._display_mode_note_kind:
            return
        self._display_mode_note_kind = kind
        if kind is not None:
            self.display_mode_note.setText(texts[kind])
        self.display_mode_note.setVisible(kind is not None)
        self.layout_changed.emit()

    def ensure_hardware_visible(self) -> None:
        """Called by the dialog when a hardware monitor is enabled on the Hardware page: switch the
        widget out of network-only so the freshly-enabled stat is actually visible. This is the
        convenience the Hardware page did itself before display-mode moved to this page."""
        if self.display_mode_combo.currentData() == "network_only":
            # Back to the side-by-side layout the user had: stacked if that is what they last chose.
            target = "side_by_stack" if getattr(self, "_stack_loaded", False) else "side_by_side"
            idx = self.display_mode_combo.findData(target)
            if idx >= 0:
                self.display_mode_combo.setCurrentIndex(idx)   # fires on_change

    def _on_pos_changed(self, combo_index: int) -> None:
        """Prevents duplicate positional items by auto-swapping with the absent item."""
        values = [c.currentData() for c in self.pos_combos]
        new_val = values[combo_index]
        if new_val == "none":
            self.on_change()
            return
        for i in range(3):
            if i != combo_index and values[i] == new_val:
                used = set(values)
                missing = {"network", "cpu", "gpu"} - used
                if missing:
                    next_item = list(missing)[0]
                    idx = self.pos_combos[i].findData(next_item)
                    if idx >= 0:
                        self.pos_combos[i].blockSignals(True)
                        self.pos_combos[i].setCurrentIndex(idx)
                        self.pos_combos[i].blockSignals(False)
                break
        self.on_change()

    # --- config ------------------------------------------------------------------
    def load_settings(self, config: Dict[str, Any]) -> None:
        mode = config.get("widget_display_mode", "network_only")
        # Remembered for the modes the dropdown can't express it in (network only / cycle): an
        # untouched Save there must not flip the stored preference (review item 3).
        self._stack_loaded = bool(config.get("stack_hardware_stats",
                                             constants.config.defaults.DEFAULT_CONFIG.get("stack_hardware_stats", False)))
        # "side_by_stack" is the side-by-side layout with the hardware column stacked - encoded as
        # widget_display_mode="side_by_side" + stack_hardware_stats=True on disk.
        if mode == "side_by_side" and config.get("stack_hardware_stats", False):
            mode = "side_by_stack"
        index = self.display_mode_combo.findData(mode)
        if index >= 0:
            self.display_mode_combo.setCurrentIndex(index)

        order = config.get("widget_display_order", ["network", "cpu", "gpu"])
        for i, combo in enumerate(self.pos_combos):
            val = order[i] if i < len(order) else "none"
            idx = combo.findData(val)
            if idx >= 0:
                combo.setCurrentIndex(idx)

        # Preferred monitor (#72) - match by stored screen name. A saved monitor that isn't
        # connected right now stays selectable as "(not connected)" (S7) - it used to fall to
        # "Primary (auto)" here, and an untouched Save then erased the user's choice.
        preferred_name = config.get("preferred_monitor")
        self._saved_monitor = preferred_name
        self._populate_monitor_combo()
        idx = self.preferred_monitor_combo.findData(preferred_name)
        self.preferred_monitor_combo.setCurrentIndex(idx if idx >= 0 else 0)

        self.show_on_all_taskbars.setChecked(
            config.get("show_on_all_taskbars", constants.config.defaults.DEFAULT_SHOW_ON_ALL_TASKBARS))
        self.free_move.setChecked(config.get("free_move", False))
        self.position_locked.setChecked(bool(config.get(
            "position_locked", constants.config.defaults.DEFAULT_POSITION_LOCKED)))
        self.free_float.setChecked(config.get("free_float", True))
        self._sync_monitor_note()
        self.keep_visible_fullscreen.setChecked(
            config.get("keep_visible_fullscreen", constants.config.defaults.DEFAULT_KEEP_VISIBLE_FULLSCREEN))
        self.hide_when_apps_cover.setChecked(
            config.get("hide_when_apps_cover", constants.config.defaults.DEFAULT_HIDE_WHEN_APPS_COVER))
        # Left-anchor pin (the reworked PR): the saved choice stays under a greyed-out card (a side
        # bar ignores it until the bar moves back to top/bottom).
        self.pin_left_edge.setChecked(bool(config.get("pin_left_edge", False)))
        self._sync_pin_card()

        self.mini_graph_section.load_settings(config)

    def get_settings(self) -> Dict[str, Any]:
        mode = self.display_mode_combo.currentData()
        order = [c.currentData() for c in self.pos_combos]
        return {
            "widget_display_mode": "side_by_side" if mode == "side_by_stack" else mode,
            # The two side-by-side entries ARE the stack choice; every other mode keeps the stored one.
            "stack_hardware_stats": (mode == "side_by_stack") if mode in ("side_by_side", "side_by_stack")
                                    else getattr(self, "_stack_loaded", False),
            "widget_display_order": order,
            "preferred_monitor": self.preferred_monitor_combo.currentData(),
            "show_on_all_taskbars": self.show_on_all_taskbars.isChecked(),
            "free_move": self.free_move.isChecked(),
            "position_locked": self.position_locked.isChecked(),
            "free_float": self.free_float.isChecked(),
            "keep_visible_fullscreen": self.keep_visible_fullscreen.isChecked(),
            "hide_when_apps_cover": self.hide_when_apps_cover.isChecked(),
            "pin_left_edge": self.pin_left_edge.isChecked(),
            **self.mini_graph_section.get_settings(),
        }
