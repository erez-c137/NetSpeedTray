"""Bring a window the user just asked for to the front, with the keyboard (#648).

The taskbar widget never activates (WS_EX_NOACTIVATE), and the right-click menu hands the foreground
back to the user's app when it closes. So a window opened by a click on the widget or a menu item is
shown while ANOTHER process is in the foreground, and Qt's ``show()`` / ``activateWindow()`` then
leaves it behind that app. The click was ours, though: Windows lets the process that received the
last input take the foreground, and ``SetForegroundWindow`` is the call that does it.

- ``force_foreground(window)``: that call, for a window that is already shown.
- ``foreground_next_window()``: for openers that show their window inside a call we can't wrap
  (``exec()``, ``QMessageBox.information``): the next ordinary top-level window shown within a few
  seconds is brought forward, once. Only ever armed by a user's click, so nothing that appears on its
  own (an alert, an automatic update offer) is pulled in front by it.
"""
from __future__ import annotations

import ctypes
import logging
from typing import Optional

from PyQt6.QtCore import QEvent, QObject, QTimer, Qt
from PyQt6.QtWidgets import QApplication, QWidget

logger = logging.getLogger("NetSpeedTray.Foreground")

# How long an armed foreground_next_window() waits for its window. Generous: a sheet may load data
# before it shows. Disarmed by the first window it brings forward.
NEXT_WINDOW_ARM_MS = 5000

# Window types that are never "the window the user asked for": menus, tooltips, cards.
_SKIPPED_TYPES = (Qt.WindowType.Popup, Qt.WindowType.ToolTip, Qt.WindowType.Tool,
                  Qt.WindowType.SplashScreen, Qt.WindowType.Drawer)


def force_foreground(window: Optional[QWidget]) -> bool:
    """SetForegroundWindow on ``window``'s HWND. True when Windows accepted it. A no-op (False) for no
    window, a hidden one, off Qt's native "windows" platform (tests) and on any failure."""
    try:
        if window is None or not window.isVisible() or QApplication.platformName() != "windows":
            return False
        return bool(ctypes.windll.user32.SetForegroundWindow(int(window.winId())))
    except Exception as e:
        logger.debug("SetForegroundWindow failed: %s", e)
        return False


def _is_ordinary_window(obj: QObject) -> bool:
    if not isinstance(obj, QWidget) or not obj.isWindow():
        return False
    flags = obj.windowFlags()
    if flags & Qt.WindowType.WindowDoesNotAcceptFocus:
        return False
    if obj.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating):
        return False
    return obj.windowType() not in _SKIPPED_TYPES


class _NextWindowForeground(QObject):
    """Application event filter: the next ordinary top-level window shown is brought forward."""

    def __init__(self) -> None:
        super().__init__()
        self._armed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.disarm)

    def arm(self, within_ms: int) -> None:
        app = QApplication.instance()
        if app is None:
            return
        if not self._armed:
            app.installEventFilter(self)
            self._armed = True
        self._timer.start(int(within_ms))

    def disarm(self) -> None:
        self._timer.stop()
        if self._armed:
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            self._armed = False

    @property
    def armed(self) -> bool:
        return self._armed

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt override)
        try:
            if event.type() == QEvent.Type.Show and _is_ordinary_window(obj):
                self.disarm()
                # After the show completes (the native window is mapped by then).
                QTimer.singleShot(0, lambda w=obj: force_foreground(w))
        except Exception as e:
            logger.debug("foreground-on-show failed: %s", e)
        return False


_next: Optional[_NextWindowForeground] = None


def foreground_next_window(within_ms: int = NEXT_WINDOW_ARM_MS) -> None:
    """Bring the next ordinary top-level window shown within ``within_ms`` to the front - call it right
    before an opener whose window shows inside a call (``exec()``, a static QMessageBox)."""
    global _next
    try:
        if _next is None:
            _next = _NextWindowForeground()
        _next.arm(within_ms)
    except Exception as e:
        logger.debug("foreground_next_window failed: %s", e)


def next_window_armed() -> bool:
    return _next is not None and _next.armed


def disarm_next_window() -> None:
    if _next is not None:
        _next.disarm()
