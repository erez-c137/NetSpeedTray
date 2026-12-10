"""
"Save your changes?" - what closing Settings with unsaved changes asks (2.3, #647).

Settings applies every switch live while it is open, and a close that is not Save puts them all back.
Closing with the title-bar X or Esc used to do that silently, so a change the user saw take effect
(Lock position, in #647) was undone without a word. Now those two ask first: Save / Don't save /
Cancel, the Windows 11 content-dialog shape (Notepad's own save prompt) - title, one line of body, and
a footer band with three equal-width buttons, Save the accent default. Enter = Save, Esc and the
title-bar X = Cancel (back to Settings). The footer's Cancel button of Settings itself never asks: it
says what it does.

High Contrast draws in the system colors (the accent becomes Highlight); right-to-left follows the app
(Qt mirrors the button row); every button and the dialog carry Narrator names without the "&".
"""
from __future__ import annotations

from typing import Dict, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QDialog, QFrame, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from netspeedtray import constants
from netspeedtray.constants.styles import styles as tokens
from netspeedtray.utils import styles as su
from netspeedtray.utils.dwm import apply_win11_chrome

_MIN_WIDTH = 440
_BUTTON_MIN_WIDTH = 96


def _strip_mnemonic(text: str) -> str:
    from netspeedtray.views.settings.pages.general import strip_mnemonic
    return strip_mnemonic(text)


def prompt_palette() -> Dict[str, str]:
    """The prompt's colors: the app's Fluent tokens, or in High Contrast the theme's own colors."""
    from netspeedtray.utils.taskbar_appearance import read_high_contrast_ui_colors
    hc = read_high_contrast_ui_colors()
    if hc:
        return {"hc": "1", "bg": hc["background"], "footer": hc["background"], "stroke": hc["text"],
                "text": hc["text"], "sub": hc["text"], "btn_bg": hc["background"], "btn_text": hc["text"],
                "hover_bg": hc["highlight"], "hover_text": hc["highlight_text"],
                "accent_bg": hc["highlight"], "accent_text": hc["highlight_text"],
                "accent_hover": hc["highlight"], "focus": hc["text"]}
    c = su.semantic_colors()
    dark = su.is_dark_mode()
    accent = su.get_accent_color()
    return {"hc": "", "bg": c["card_bg"],
            "footer": tokens.DIALOG_CONTENT_BG_DARK if dark else tokens.DIALOG_CONTENT_BG_LIGHT,
            "stroke": c["card_stroke"], "text": c["text_primary"], "sub": c["text_secondary"],
            "btn_bg": c["card_bg"], "btn_text": c["text_primary"],
            "hover_bg": c["subtle_fill"], "hover_text": c["text_primary"],
            "accent_bg": accent.name(), "accent_text": "#FFFFFF",
            "accent_hover": accent.lighter(110).name(), "focus": c["text_primary"]}


def _style_sheet(p: Dict[str, str]) -> str:
    r = tokens.RADIUS_CONTROL
    # The focus ring replaces the 1 px border with 2 px and gives back 1 px of padding, so nothing moves.
    return (
        f"QDialog#UnsavedPrompt {{ background: {p['bg']}; }}"
        f" QLabel {{ color: {p['text']}; background: transparent; }}"
        f" QLabel#Body {{ color: {p['sub']}; }}"
        f" QFrame#Footer {{ background: {p['footer']}; border: none; border-top: 1px solid {p['stroke']}; }}"
        f" QPushButton {{ background: {p['btn_bg']}; color: {p['btn_text']}; border: 1px solid {p['stroke']};"
        f" border-radius: {r}px; padding: 5px 12px; min-height: 22px; outline: none; }}"
        f" QPushButton:hover {{ background: {p['hover_bg']}; color: {p['hover_text']}; }}"
        f" QPushButton:focus {{ border: 2px solid {p['focus']}; padding: 4px 11px; }}"
        f" QPushButton#Primary {{ background: {p['accent_bg']}; color: {p['accent_text']};"
        f" border-color: {p['accent_bg']}; }}"
        f" QPushButton#Primary:hover {{ background: {p['accent_hover']}; }}"
        f" QPushButton#Primary:focus {{ border: 2px solid {p['focus']}; }}")


class UnsavedChangesPrompt(QDialog):
    """Save / Don't save / Cancel. ``choice`` is one of SAVE, DISCARD, CANCEL after exec(); anything
    but a button press (Esc, the title-bar X) is CANCEL."""

    SAVE = "save"
    DISCARD = "discard"
    CANCEL = "cancel"

    def __init__(self, i18n, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.i18n = i18n
        self.choice = self.CANCEL
        self.setObjectName("UnsavedPrompt")
        self.setModal(True)
        # Title and Close only: no "?" help button, no min / max boxes on a small question.
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.CustomizeWindowHint
                            | Qt.WindowType.WindowTitleHint | Qt.WindowType.WindowCloseButtonHint)
        self.setLayoutDirection(QApplication.layoutDirection())
        self.setWindowTitle(constants.app.APP_NAME)

        title_text = self._tr("SETTINGS_UNSAVED_TITLE", "Save your changes?")
        body_text = self._tr("SETTINGS_UNSAVED_TEXT",
                             "If you don't save, your settings go back to how they were.")
        self.setAccessibleName(title_text)
        self.setAccessibleDescription(body_text)
        self.palette_tokens = prompt_palette()
        self.setStyleSheet(_style_sheet(self.palette_tokens))

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        content = QVBoxLayout()
        content.setContentsMargins(24, 20, 24, 24)
        content.setSpacing(tokens.SPACE_M)
        self.title_label = su.ui_label(title_text, self)
        self.title_label.setFont(su.font(tokens.TYPE_SUBTITLE))
        self.title_label.setWordWrap(True)
        content.addWidget(self.title_label)
        self.body_label = su.ui_label(body_text, self)
        self.body_label.setObjectName("Body")
        self.body_label.setFont(su.font(tokens.TYPE_BODY))
        self.body_label.setWordWrap(True)
        content.addWidget(self.body_label)
        if self.layoutDirection() == Qt.LayoutDirection.RightToLeft:
            for label in (self.title_label, self.body_label):
                label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignAbsolute)
        root.addLayout(content)

        footer = QFrame(self)
        footer.setObjectName("Footer")
        row = QHBoxLayout(footer)
        row.setContentsMargins(24, 20, 24, 20)
        row.setSpacing(tokens.SPACE_S)
        self.save_button = self._button(self._tr("SAVE_BUTTON", "&Save"), self.SAVE, primary=True)
        self.discard_button = self._button(self._tr("SETTINGS_UNSAVED_DONT_SAVE", "Do&n't save"), self.DISCARD)
        self.cancel_button = self._button(self._tr("CANCEL_BUTTON", "&Cancel"), self.CANCEL)
        for button in (self.save_button, self.discard_button, self.cancel_button):
            row.addWidget(button, 1)
        root.addWidget(footer)

        # Equal widths, as a Win11 content dialog: the widest label decides.
        widest = max(b.sizeHint().width() for b in (self.save_button, self.discard_button, self.cancel_button))
        for button in (self.save_button, self.discard_button, self.cancel_button):
            button.setMinimumWidth(max(_BUTTON_MIN_WIDTH, widest))
        # A fixed width - the body wraps to it, the height follows - as a Win11 content dialog (never a
        # window as wide as its longest sentence).
        self.setFixedWidth(max(_MIN_WIDTH, 3 * max(_BUTTON_MIN_WIDTH, widest) + 2 * tokens.SPACE_S + 48))

        self.save_button.setDefault(True)   # Enter saves (after the buttons are in the dialog)
        self.save_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _tr(self, key: str, fallback: str) -> str:
        value = getattr(self.i18n, key, None)
        return value if isinstance(value, str) and value else fallback

    def _button(self, text: str, choice: str, primary: bool = False) -> QPushButton:
        button = QPushButton(text, self)
        if primary:
            button.setObjectName("Primary")
        button.setFont(su.font(tokens.TYPE_BODY))
        button.setAccessibleName(_strip_mnemonic(text))
        button.setAutoDefault(True)   # Enter presses the focused button; Save is the default
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        # Bound methods, never a lambda capturing the dialog (#686).
        button.clicked.connect({self.SAVE: self._on_save, self.DISCARD: self._on_discard,
                                self.CANCEL: self.reject}[choice])
        return button

    def _on_save(self) -> None:
        self.choice = self.SAVE
        self.accept()

    def _on_discard(self) -> None:
        self.choice = self.DISCARD
        self.accept()

    def reject(self) -> None:
        """Esc, the title-bar X and Cancel: back to Settings."""
        self.choice = self.CANCEL
        super().reject()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            apply_win11_chrome(int(self.winId()), dark=su.is_dark_mode())
        except Exception:
            pass
