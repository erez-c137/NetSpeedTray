"""
FlatTabBar - the Monitor window's primary tab strip.

A Fluent "pivot": a flat row of checkable buttons where the active tab is marked by the accent
color + a 2px underline, not a heavy segmented pill - the premium Win11 idiom for top-level
horizontal tabs (Settings sub-pages, Edge). Deliberately NOT a QTabWidget: the Monitor keeps each
page lazy (a QStackedWidget swaps a cheap placeholder for the real, matplotlib-bearing page on
first activation), so the idle-RAM win survives. The bar holds only (tab_id, label) and emits the
selected stack index; it owns no page references and never imports matplotlib.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from PyQt6.QtCore import Qt, QSize, pyqtSignal
from PyQt6.QtWidgets import QWidget, QHBoxLayout, QToolButton, QButtonGroup

from netspeedtray.utils import styles as su


class FlatTabBar(QWidget):
    """A flat Fluent pivot tab strip. Emits ``tab_selected(index)`` - the stack index."""

    tab_selected = pyqtSignal(int)

    def __init__(self, tabs: List[Tuple[str, str]], parent: Optional[QWidget] = None,
                 icons: Optional[Dict[str, int]] = None) -> None:
        """tabs: ordered ``(tab_id, label)`` pairs; a tab's index is its position in this list.
        icons: optional ``{tab_id: Segoe-Fluent-codepoint}`` - a glyph is shown beside each label and
        tinted text_secondary→accent as selection moves (the native Win11 pivot pairs glyph + label)."""
        super().__init__(parent)
        self._buttons: Dict[str, QToolButton] = {}
        self._order: List[str] = [tab_id for tab_id, _ in tabs]
        self._icons: Dict[str, int] = dict(icons or {})

        row = QHBoxLayout(self)
        row.setContentsMargins(8, 0, 8, 0)
        row.setSpacing(2)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)

        for index, (tab_id, label) in enumerate(tabs):
            btn = QToolButton()
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if tab_id in self._icons:
                btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                btn.setIconSize(QSize(16, 16))
                # Qt's icon↔text gap is a tight ~4px; pad the label so the glyph isn't crammed against it.
                btn.setText(f"  {label}")
            else:
                btn.setText(str(label))
            # Reachable by Tab with a visible focus cue; activation stays manual (Space/Enter) so
            # tabbing THROUGH the strip never builds a heavy lazy page - only deliberate activation does.
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            btn.setAccessibleName(str(label))
            btn.clicked.connect(lambda _checked=False, i=index: self.tab_selected.emit(i))
            self._group.addButton(btn)
            row.addWidget(btn)
            self._buttons[tab_id] = btn
        row.addStretch(1)

        if self._order:
            self._buttons[self._order[0]].setChecked(True)

        self._apply_style()
        # A QIcon pixmap can't be tinted by QSS, so re-render each tab's glyph in the right color
        # whenever selection moves (secondary at rest, accent when checked).
        self._group.buttonToggled.connect(lambda *_: self._update_icons())
        self._update_icons()

    def retheme(self) -> None:
        """Re-read the theme into the strip's stylesheet and glyphs (a live Windows theme change)."""
        self._apply_style()
        self._update_icons()

    def _update_icons(self) -> None:
        if not self._icons:
            return
        c = su.monitor_colors()
        accent = c["accent"]   # the accent; Highlight in a contrast theme
        for tab_id, btn in self._buttons.items():
            cp = self._icons.get(tab_id)
            if cp is None:
                continue
            on = accent if not c["high_contrast"] else c["accent_text"]   # on the Highlight fill
            btn.setIcon(su.fluent_icon(cp, 16, on if btn.isChecked() else c["text_secondary"]))

    def _apply_style(self) -> None:
        c = su.monitor_colors()
        accent = c["accent"]   # the accent; Highlight in a contrast theme
        self.setStyleSheet(f"""
            QToolButton {{
                background: transparent;
                color: {c['text_secondary']};
                border: none;
                border-bottom: 2px solid transparent;
                padding: 8px 14px 6px 14px;
                {su.ui_family_css()}
                font-size: 14px;
            }}
            QToolButton:hover {{
                color: {c['text_primary']};
                background: {c['subtle_fill']};
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
            }}
            QToolButton:checked {{
                color: {accent};
                border-bottom: 2px solid {accent};
                font-weight: 600;
            }}
        """ + self._hc_states(c))

    @staticmethod
    def _hc_states(c: dict) -> str:
        """A contrast theme: hover, focus and the selected tab as a Highlight fill with HighlightText
        (the Connection history sheet's rule) - not a faint fill or a colored underline alone."""
        if not c["high_contrast"]:
            return ""
        return (f" QToolButton:hover, QToolButton:focus, QToolButton:checked {{"
                f" background: {c['accent']}; color: {c['accent_text']};"
                f" border-bottom: 2px solid {c['accent_text']}; }}")

    def setCurrentIndex(self, index: int) -> None:
        """Programmatically select a tab (also fires ``tab_selected`` so the window activates it)."""
        if 0 <= index < len(self._order):
            self._buttons[self._order[index]].setChecked(True)
            self.tab_selected.emit(index)

    def current_button(self) -> Optional[QToolButton]:
        """The checked (active) tab's button - where the keyboard goes when an inline card above the
        pages closes (2.2.2 D8)."""
        for btn in self._buttons.values():
            if btn.isChecked():
                return btn
        return None

    def set_tab_visible(self, tab_id: str, visible: bool) -> None:
        """Show/hide a tab button (e.g. Hardware, only when hardware monitoring is enabled)."""
        btn = self._buttons.get(tab_id)
        if btn is not None:
            btn.setVisible(visible)
