"""
The in-app card for drop / restore notifications (2.3 C1a) - used where a Windows toast cannot be
shown: the portable build (no installer, so no toast identity - a toast would vanish unseen, and an
identity written at run time would be an orphan no uninstaller removes) and any copy whose installer
identity is missing (core/toast_notifier.identity_registered).

Same text and "Show history" button as the toast, on the widget's Flyout card (views/flyout.py):
auto-dismissing, never taking the keyboard. Gated like the automatic update offer - not shown while
the session is locked, the user is away, a fullscreen app or presentation runs, a dialog of ours is
modal (``blocked``), or Windows' Do not disturb / Focus is on (``notification_mode``). A card that
cannot be shown is DROPPED, never queued: the drop is still in the history.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional, Set

from PyQt6.QtCore import QPoint, QTimer

from netspeedtray import constants
from netspeedtray.core.toast_notifier import POST_FAILED, POST_SHOWN

logger = logging.getLogger("NetSpeedTray.ConnectionAlertCard")

# NotificationMode (Windows.UI.Notifications, Windows 10 2004+): 0 Unrestricted; 1 PriorityOnly (Do not
# disturb / Focus); 2 AlarmsOnly (a fullscreen app, a game).
_MODE_UNRESTRICTED = 0


def windows_quiet_mode() -> bool:
    """True while Windows itself holds notifications back (Do not disturb / Focus, or alarms only).
    Read only when a card is about to show; fails open (False) - SHQueryUserNotificationState does not
    see Do not disturb (spike §2), this does."""
    try:
        from winrt.windows.ui.notifications import ToastNotificationManager
        mode = int(ToastNotificationManager.get_default().notification_mode)
        return mode != _MODE_UNRESTRICTED
    except Exception:
        return False


class CardDelivery:
    """ToastDelivery's interface on the Flyout card. ``anchor``: the widget (the card opens beside it).
    ``blocked``: the update offer's "not now" gate. ``open_history(outage_id)``: the button's target."""

    def __init__(self, anchor: Any, open_history: Callable[[int], None],
                 blocked: Optional[Callable[[], bool]] = None,
                 quiet_mode: Callable[[], bool] = windows_quiet_mode,
                 card_factory: Optional[Callable[..., Any]] = None) -> None:
        self._anchor = anchor
        self._open_history = open_history
        self._blocked = blocked
        self._quiet_mode = quiet_mode
        self._card_factory = card_factory
        self._cards: Dict[str, Any] = {}
        self._closed = False

    @property
    def native(self) -> bool:
        return False

    def _gate_says_no(self) -> bool:
        try:
            if self._blocked is not None and self._blocked():
                return True
        except Exception as e:
            logger.debug("Card gate failed (shown anyway): %s", e)
        try:
            return bool(self._quiet_mode())
        except Exception:
            return False

    def _alive(self, card: Any) -> bool:
        if card is None:
            return False
        try:
            from PyQt6 import sip
            return not sip.isdeleted(card) and card.isVisible()
        except Exception:
            return False

    def _make(self, title: str, body: str, action_text: str) -> Any:
        if self._card_factory is not None:
            return self._card_factory(title, body, action_text)
        from netspeedtray.views.flyout import Flyout
        return Flyout(title, body, action_text=action_text,
                      auto_dismiss_ms=constants.network.alerts.CARD_DISMISS_MS)

    def _close_all(self) -> None:
        for tag in list(self._cards):
            self.remove(tag)

    def post(self, tag: str, title: str, body: str, outage_id: Optional[int], action_text: str,
             popup: bool = True) -> str:
        """Show the card (one at a time: the previous one is replaced). ``popup`` False (a silent update)
        only rewrites a card that is still on screen - it never opens one."""
        if self._closed:
            return POST_FAILED
        current = self._cards.get(tag)
        if not popup:
            if not self._alive(current):
                return POST_SHOWN   # nothing on screen to rewrite; nothing to refuse either
        elif self._gate_says_no():
            logger.info("Connection card not shown: nobody at the screen, a fullscreen app or Do not "
                        "disturb (dropped, not queued).")
            return POST_FAILED
        try:
            self._close_all()
            card = self._make(title, body, action_text)
            oid = int(outage_id or 0)
            card.action_clicked.connect(
                lambda o=oid: QTimer.singleShot(0, lambda: self._open_history(o)))
            self._cards[tag] = card
            geo = self._anchor.frameGeometry()
            card.show_at(QPoint(geo.left(), geo.top()))
            try:
                from netspeedtray.views.widget.main import _startup_notices_yield
                _startup_notices_yield(self._anchor, card)
            except Exception:
                pass
            return POST_SHOWN
        except Exception as e:
            logger.error("Connection card failed: %s", e, exc_info=True)
            return POST_FAILED

    def remove(self, tag: str) -> None:
        card = self._cards.pop(tag, None)
        if self._alive(card):
            try:
                card.close()
            except Exception:
                pass

    def shown_tags(self) -> Set[str]:
        return set()

    def shutdown(self) -> None:
        self._closed = True
        self._close_all()
