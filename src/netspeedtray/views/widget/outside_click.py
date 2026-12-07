"""A pinned hover card closes on a click anywhere outside it, as a Win11 flyout does (#648).

The card used to close when the user clicked back into their app only because the click on the widget
had made the widget the foreground window, so that click was a foreground change. The widget no longer
activates, so the click into the app is no foreground change at all. This watch restores the
behaviour without a global hook: only while a card is pinned, it polls the PHYSICAL mouse buttons
(GetAsyncKeyState) every OUTSIDE_CLICK_POLL_MS - the held bit, and the "pressed since the last call"
bit, so a click shorter than one poll (a quick tap: verified live, a 30 ms click slipped between two
polls) still counts - and, on a press that starts outside every excluded
window (the card and the widget - a click on the widget still toggles the pin there), calls
``on_outside``. Stopped the moment the card is unpinned or closed.
"""
from __future__ import annotations

import logging
from typing import Callable, Iterable, Optional, Sequence, Tuple

from PyQt6.QtCore import QObject, QTimer

from netspeedtray import constants

logger = logging.getLogger("NetSpeedTray.OutsideClick")

Rect = Tuple[int, int, int, int]   # left, top, right, bottom - native (physical) pixels

_VK_LBUTTON, _VK_RBUTTON, _VK_MBUTTON = 0x01, 0x02, 0x04


def _buttons_state() -> Tuple[bool, bool]:
    """(a button is held now, a button was pressed since the previous call)."""
    import win32api
    states = [win32api.GetAsyncKeyState(vk) for vk in (_VK_LBUTTON, _VK_RBUTTON, _VK_MBUTTON)]
    return any(st & 0x8000 for st in states), any(st & 0x0001 for st in states)


def _cursor() -> Tuple[int, int]:
    import win32api
    x, y = win32api.GetCursorPos()
    return int(x), int(y)


def window_rect(hwnd: int) -> Optional[Rect]:
    """GetWindowRect of a live ``hwnd`` (physical pixels, like GetCursorPos); None when it fails."""
    try:
        import win32gui
        if not hwnd or not win32gui.IsWindow(int(hwnd)):
            return None
        return tuple(win32gui.GetWindowRect(int(hwnd)))   # type: ignore[return-value]
    except Exception:
        return None


class OutsideClickWatch(QObject):
    """Calls ``on_outside`` once per mouse press that starts outside every rect ``excluded()`` gives."""

    def __init__(self, parent: Optional[QObject], excluded: Callable[[], Iterable[Optional[Rect]]],
                 on_outside: Callable[[], None], *,
                 buttons: Callable[[], Tuple[bool, bool]] = _buttons_state,
                 cursor: Callable[[], Tuple[int, int]] = _cursor) -> None:
        super().__init__(parent)
        self._excluded = excluded
        self._on_outside = on_outside
        self._buttons = buttons
        self._cursor = cursor
        self._was_down = False
        self._timer = QTimer(self)
        self._timer.setInterval(constants.timeouts.OUTSIDE_CLICK_POLL_MS)
        self._timer.timeout.connect(self.poll)

    def start(self) -> None:
        # A button already held, or pressed just before (the click that pinned the card), is not a
        # new press: this first read also clears the "pressed since" bit.
        self._was_down = self._safe_state()[0]
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def is_active(self) -> bool:
        return self._timer.isActive()

    def _safe_state(self) -> Tuple[bool, bool]:
        try:
            down, recent = self._buttons()
            return bool(down), bool(recent)
        except Exception:
            return False, False

    def poll(self) -> None:
        if not self._timer.isActive():   # stopped (unpinned / closed): a queued tick does nothing
            return
        down, recent = self._safe_state()
        pressed = not self._was_down and (down or recent)
        self._was_down = down
        if not pressed:
            return
        try:
            x, y = self._cursor()
            rects: Sequence[Optional[Rect]] = list(self._excluded())
        except Exception as e:
            logger.debug("outside-click check failed: %s", e)
            return
        if any(r is not None and r[0] <= x < r[2] and r[1] <= y < r[3] for r in rects):
            return
        self.stop()
        self._on_outside()
