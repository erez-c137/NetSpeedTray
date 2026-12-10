"""
Closing Settings with unsaved changes asks first (2.3, #647).

Settings applies every switch live while it is open, and every close that is not Save puts them all
back. The title-bar X and Esc used to do that without a word - in #647 a user's Lock position was
undone that way and looked like a bug. Now those two ask "Save your changes?" (Save / Don't save /
Cancel); without changes they close as before, and the footer's Cancel button never asks (it says what
it does).
"""
import pytest
from unittest.mock import MagicMock

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.views.settings.dialog import SettingsDialog
from netspeedtray.views.settings.unsaved_prompt import UnsavedChangesPrompt

DEFAULTS = constants.config.defaults.DEFAULT_CONFIG


class _Main:
    """The parts of NetworkSpeedWidget the dialog touches, with ConfigController's merge semantics."""

    def __init__(self, cfg):
        self.config = dict(cfg)
        self.config_manager = MagicMock()
        self.calls = []
        self.quitting = False

    def handle_settings_changed(self, updated, save_to_disk=True):
        self.calls.append((dict(updated), save_to_disk))
        self.config.update(updated)

    def _app_is_quitting(self):
        return self.quitting

    def toggle_startup(self, on):
        pass

    def update(self):
        pass


@pytest.fixture
def make(qtbot, monkeypatch):
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    def _make(cfg=None):
        cfg = dict(DEFAULTS if cfg is None else cfg)
        main = _Main(cfg)
        dlg = SettingsDialog(main_widget=main, config=cfg, version="2.3.0", i18n=I18nStrings("en_US"),
                             available_interfaces=["Ethernet", "Wi-Fi"], is_startup_enabled=False)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        dlg.settings_changed.connect(lambda c: main.handle_settings_changed(c, save_to_disk=False))
        qtbot.addWidget(dlg)
        dlg.show()
        return dlg, main
    return _make


@pytest.fixture
def answer(monkeypatch):
    """Answer the prompt with ``answer.choice`` instead of showing it; ``answer.asked`` counts."""
    state = MagicMock()
    state.asked = 0
    state.choice = UnsavedChangesPrompt.CANCEL

    def _exec(prompt):
        state.asked += 1
        state.prompt = prompt
        prompt.choice = state.choice
        return 0 if state.choice == UnsavedChangesPrompt.CANCEL else 1
    monkeypatch.setattr(UnsavedChangesPrompt, "exec", _exec)
    return state


def _flush(dlg):
    if dlg._update_timer.isActive():
        dlg._update_timer.stop()
    dlg._emit_settings_changed_throttled()


def _lock(dlg, on=True):
    dlg.widget_page.position_locked.setChecked(on)   # the #647 switch
    _flush(dlg)


class _UserClose(QCloseEvent):
    """The title-bar X / Alt+F4: Windows' WM_CLOSE arrives as a SPONTANEOUS close event."""

    def spontaneous(self):
        return True


def _x(dlg):
    dlg.closeEvent(_UserClose())


def _close(dlg, how):
    if how == "x":
        _x(dlg)
    else:
        QTest.keyClick(dlg, Qt.Key.Key_Escape)


@pytest.mark.parametrize("how", ["x", "escape"])
def test_no_changes_closes_silently(make, answer, how):
    dlg, main = make()
    dlg._ensure_page("widget")
    _close(dlg, how)
    assert answer.asked == 0 and not dlg.isVisible()


@pytest.mark.parametrize("how", ["x", "escape"])
def test_cancel_in_the_prompt_goes_back_to_settings_with_the_change_still_on(make, answer, how):
    dlg, main = make()
    _lock(dlg)
    assert main.config["position_locked"] is True
    answer.choice = UnsavedChangesPrompt.CANCEL
    _close(dlg, how)
    assert answer.asked == 1
    assert dlg.isVisible() and main.config["position_locked"] is True
    assert dlg.widget_page.position_locked.isChecked()


@pytest.mark.parametrize("how", ["x", "escape"])
def test_dont_save_reverts_and_closes(make, answer, how):
    dlg, main = make()
    _lock(dlg)
    answer.choice = UnsavedChangesPrompt.DISCARD
    _close(dlg, how)
    assert answer.asked == 1 and not dlg.isVisible()
    assert main.config["position_locked"] is False
    assert main.calls[-1][1] is False                     # a revert, never a save


@pytest.mark.parametrize("how", ["x", "escape"])
def test_save_saves_and_closes(make, answer, how):
    dlg, main = make()
    _lock(dlg)
    answer.choice = UnsavedChangesPrompt.SAVE
    _close(dlg, how)
    assert answer.asked == 1 and not dlg.isVisible()
    updated, save_to_disk = main.calls[-1]
    assert save_to_disk is True and updated["position_locked"] is True


def test_the_footer_cancel_button_discards_without_asking(make, answer):
    dlg, main = make()
    _lock(dlg)
    dlg.cancel_button.click()
    assert answer.asked == 0 and not dlg.isVisible()
    assert main.config["position_locked"] is False


def test_a_change_undone_by_hand_is_no_change(make, answer):
    dlg, main = make()
    _lock(dlg, True)
    _lock(dlg, False)
    _x(dlg)
    assert answer.asked == 0 and not dlg.isVisible()


def test_a_setting_the_app_saved_meanwhile_is_no_change(make, answer):
    """The right-click menu's Lock position while Settings is open: saved at once into both of the
    dialog's snapshots and shown on the switch (widget.set_position_locked) - nothing left to save."""
    dlg, main = make()
    page = dlg._ensure_page("widget")
    for snapshot in (dlg.config, dlg.original_config, main.config):
        snapshot["position_locked"] = True
    page.position_locked.blockSignals(True)
    page.position_locked.setChecked(True)
    page.position_locked.blockSignals(False)
    _x(dlg)
    assert answer.asked == 0 and not dlg.isVisible()


def test_a_change_on_another_page_counts(make, answer):
    dlg, main = make()
    dlg._ensure_page("appearance").bg_opacity.setValue(77)
    _flush(dlg)
    _x(dlg)
    assert answer.asked == 1


def test_reset_all_counts_as_a_change(make, answer, monkeypatch):
    cfg = dict(DEFAULTS, background_opacity=42)
    dlg, main = make(cfg)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    dlg._reset_all_to_defaults()
    _x(dlg)
    assert answer.asked == 1


def test_a_close_from_code_never_asks(make, answer):
    """close() from code (not the user's X) reverts as before - nothing to ask anyone about."""
    dlg, main = make()
    _lock(dlg)
    dlg.close()
    assert answer.asked == 0 and not dlg.isVisible()
    assert main.config["position_locked"] is False


def test_closing_while_the_app_quits_never_asks(make, answer):
    dlg, main = make()
    _lock(dlg)
    main.quitting = True
    _x(dlg)
    assert answer.asked == 0 and not dlg.isVisible()
    assert main.config["position_locked"] is False       # reverted, as before


# --- the prompt itself -------------------------------------------------------------------------------

@pytest.fixture
def prompt(qtbot):
    def _make(lang="en_US"):
        p = UnsavedChangesPrompt(I18nStrings(lang))
        p.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        qtbot.addWidget(p)
        return p
    return _make


def test_the_prompt_says_save_your_changes_with_three_named_buttons(prompt):
    p = prompt()
    assert p.title_label.text() == "Save your changes?"
    assert p.accessibleName() == "Save your changes?"
    assert "go back" in p.accessibleDescription()
    assert [b.text() for b in (p.save_button, p.discard_button, p.cancel_button)] == \
        ["&Save", "Do&n't save", "&Cancel"]
    assert [b.accessibleName() for b in (p.save_button, p.discard_button, p.cancel_button)] == \
        ["Save", "Don't save", "Cancel"]
    assert p.save_button.isDefault() and not p.discard_button.isDefault()


def test_enter_saves_and_escape_cancels(prompt, qtbot):
    p = prompt()
    p.show()
    QTest.keyClick(p, Qt.Key.Key_Return)
    assert p.choice == UnsavedChangesPrompt.SAVE
    p = prompt()
    p.show()
    QTest.keyClick(p, Qt.Key.Key_Escape)
    assert p.choice == UnsavedChangesPrompt.CANCEL and not p.isVisible()


@pytest.mark.parametrize("button,choice", [("save_button", "save"), ("discard_button", "discard"),
                                           ("cancel_button", "cancel")])
def test_each_button_answers(prompt, button, choice):
    p = prompt()
    p.show()
    getattr(p, button).click()
    assert p.choice == choice and not p.isVisible()


def test_the_prompt_follows_a_right_to_left_app(prompt):
    app = QApplication.instance()
    before = app.layoutDirection()
    app.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    try:
        p = prompt("he_IL")
        assert p.layoutDirection() == Qt.LayoutDirection.RightToLeft
        assert p.save_button.accessibleName() == "שמור"
    finally:
        app.setLayoutDirection(before)


def test_high_contrast_draws_in_the_theme_colors(prompt, monkeypatch):
    from netspeedtray.utils import taskbar_appearance
    monkeypatch.setattr(taskbar_appearance, "read_high_contrast_ui_colors",
                        lambda: {"text": "#FFFF00", "background": "#000000",
                                 "highlight": "#1AEBFF", "highlight_text": "#000000"})
    p = prompt()
    sheet = p.styleSheet()
    assert p.palette_tokens["hc"] and "#1AEBFF" in sheet and "#FFFF00" in sheet
    assert su_accent_absent(sheet)


def su_accent_absent(sheet: str) -> bool:
    from netspeedtray.utils import styles as su
    return su.get_accent_color().name().upper() not in sheet.upper()


def test_every_locale_has_the_prompt_strings_with_distinct_access_keys():
    import json
    import re
    from pathlib import Path
    folder = Path(constants.__file__).parent / "locales"
    for path in sorted(folder.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        keys = []
        for key in ("SAVE_BUTTON", "SETTINGS_UNSAVED_DONT_SAVE", "CANCEL_BUTTON"):
            text = data[key]
            m = re.search(r"&([^&])", text)
            assert m, f"{path.name}: {key} has no access key"
            keys.append(m.group(1).lower())
        assert len(set(keys)) == 3, f"{path.name}: access keys clash: {keys}"
        assert data["SETTINGS_UNSAVED_TITLE"] and data["SETTINGS_UNSAVED_TEXT"]


def test_a_port_typed_but_not_yet_committed_still_counts(make, answer, monkeypatch):
    """Review 8: the LHM / metrics ports apply on Enter or focus-out (keyboard tracking off), so a
    typed number was not the spin box's value yet when Esc / X asked - and Settings closed silently."""
    dlg, main = make()
    page = dlg._ensure_page("hardware")
    spin = page.lhm_port
    assert not spin.keyboardTracking()
    monkeypatch.setattr(QApplication, "focusWidget", staticmethod(lambda: spin.lineEdit()))
    spin.lineEdit().setText(str(spin.value() + 1))             # typed, Enter not pressed
    assert spin.value() != spin.value() + 1 and not dlg.has_unsaved_changes()
    answer.choice = UnsavedChangesPrompt.CANCEL
    _x(dlg)
    assert answer.asked == 1 and dlg.isVisible()
