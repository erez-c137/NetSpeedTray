"""
The close question on a REAL window (review 9): only the user's own close asks.

SettingsDialog.closeEvent asks only for a spontaneous close event - what Windows' WM_CLOSE (the
title-bar X, Alt+F4, the taskbar thumbnail's close: WM_SYSCOMMAND SC_CLOSE) becomes - and reverts
silently for close() from code. The offscreen tests fake spontaneity with a QCloseEvent subclass; this
one sends the real messages to a real native window on Qt's "windows" platform, in a subprocess.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parents[3]

_PROBE = r"""
import ctypes, json, sys
from unittest.mock import MagicMock
from PyQt6.QtWidgets import QApplication
app = QApplication(sys.argv)
from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.views.settings.dialog import SettingsDialog
from netspeedtray.views.settings.unsaved_prompt import UnsavedChangesPrompt

asked = []
def _exec(prompt):
    asked.append(1)
    prompt.choice = UnsavedChangesPrompt.CANCEL    # back to Settings
    return 0
UnsavedChangesPrompt.exec = _exec

class Main:
    def __init__(self):
        self.config = dict(constants.config.defaults.DEFAULT_CONFIG)
        self.config_manager = MagicMock()
    def handle_settings_changed(self, updated, save_to_disk=True):
        self.config.update(updated)
    def toggle_startup(self, on):
        pass
    def update(self):
        pass

main = Main()
dlg = SettingsDialog(main_widget=main, config=dict(main.config), version="2.3.0",
                     i18n=I18nStrings("en_US"), available_interfaces=["Ethernet"], is_startup_enabled=False)
dlg.settings_changed.connect(lambda c: main.handle_settings_changed(c, save_to_disk=False))
dlg.show()
dlg.move(-4000, -4000)                              # a real window, off the visible desktop
app.processEvents()
dlg.widget_page.position_locked.setChecked(True)    # an unsaved change, previewed live
dlg._update_timer.stop()
dlg._emit_settings_changed_throttled()
app.processEvents()
previewed = main.config.get("position_locked")
hwnd = int(dlg.winId())
user32 = ctypes.windll.user32
user32.SendMessageW(hwnd, 0x0010, 0, 0)             # WM_CLOSE
app.processEvents()
after_wm_close = (len(asked), dlg.isVisible())
user32.SendMessageW(hwnd, 0x0112, 0xF060, 0)        # WM_SYSCOMMAND SC_CLOSE
app.processEvents()
after_sc_close = (len(asked), dlg.isVisible())
dlg.close()                                         # from code
app.processEvents()
after_code_close = (len(asked), dlg.isVisible())
print("RESULT" + json.dumps({"wm_close": after_wm_close, "sc_close": after_sc_close,
                             "code_close": after_code_close, "previewed": previewed,
                             "locked": main.config.get("position_locked")}))
sys.stdout.flush()
"""


@pytest.mark.native_desktop
@pytest.mark.skipif(sys.platform != "win32", reason="needs real Win32 windows")
def test_a_real_wm_close_asks_and_close_from_code_does_not(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("QT_QPA_PLATFORM", "QT_QPA_FONTDIR")}
    env.update({"QT_QPA_PLATFORM": "windows", "APPDATA": str(tmp_path), "LOCALAPPDATA": str(tmp_path),
                "PYTHONPATH": str(SRC_DIR), "PYTHONIOENCODING": "utf-8"})
    proc = subprocess.run([sys.executable, "-X", "faulthandler", "-c", _PROBE], env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT")]
    assert lines, (f"probe died ({proc.returncode & 0xFFFFFFFF:#x}):\n{proc.stdout[-2000:]}\n"
                   f"{proc.stderr[-4000:]}")
    r = json.loads(lines[-1][len("RESULT"):])
    assert r["wm_close"] == [1, True], r          # the user's X: asked, Cancel kept Settings open
    assert r["sc_close"] == [2, True], r          # SC_CLOSE (Alt+F4, the thumbnail's close): asked
    assert r["code_close"] == [2, False], r       # close() from code: no question, closed
    assert r["previewed"] is True and r["locked"] is False, r   # ...and reverted, as before
