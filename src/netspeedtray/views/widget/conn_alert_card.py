"""
The in-app card for drop / restore notifications (2.3 C1a) - used where a Windows toast cannot be
shown: the portable build (no installer, so no toast identity - a toast would vanish unseen, and an
identity written at run time would be an orphan no uninstaller removes) and any copy whose installer
identity is missing (core/toast_notifier.identity_registered).

Same text and "Show history" button as the toast, on the widget's Flyout card (views/flyout.py):
auto-dismissing, never taking the keyboard.

Waiting for the user (2.3, owner 2026-12-10 - a portable user who stepped away came back to nothing):
  * Posted while the user is AWAY (no input for CARD_MAX_IDLE_S, or the session locked -
    utils/user_presence.user_away), the card is HELD and shown on the first input after they return.
    Only the latest state is held: a "back" replaces the "lost", a silent rewrite updates it, the
    "keeps dropping" notice replaces either - as the toasts replace each other. A card held longer than
    TOAST_EXPIRY_SEC (24 h, the toasts' own expiry) is dropped silently.
  * The CARD_DISMISS_MS countdown runs only while the user is at the screen and the pointer is not on
    the card (once it has come in from outside since the card opened; CARD_HOVER_PAUSE_MAX_S at most). A card left on screen while the user went away gets the full countdown again when they
    return (its first sight of them, like a held card's).
  * The other gates: no card while a fullscreen app runs or a dialog of ours is modal (``blocked``,
    the widget's _connection_card_blocked), or while the shell says notifications should wait - D3D
    fullscreen, presentation mode, quiet time, or Do not disturb / Focus (``quiet_mode``: the shell's
    state, then one read-only NotificationMode query that keeps no winrt object; the card path never
    posts a toast or creates a notifier). A card those gates refuse when it is posted is DROPPED, never queued: the drop is still
    in the history. A HELD card the user returns to under them keeps waiting until they clear (the
    promise to wait for the user), up to its expiry.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional, Tuple

from PyQt6.QtCore import QPoint, QTimer

from netspeedtray import constants
from netspeedtray.core.toast_notifier import POST_FAILED, POST_SHOWN

logger = logging.getLogger("NetSpeedTray.ConnectionAlertCard")

def windows_quiet_mode() -> bool:
    """True while Windows says notifications should wait: the shell's state
    (SHQueryUserNotificationState: a fullscreen app, D3D fullscreen, presentation mode, an immersive app
    in front, quiet time), else Do not disturb / Focus, which that state does not show (toast spike §2)
    - read by core/toast_notifier.windows_notification_mode, one read-only query that keeps no winrt
    object. The card path never posts a toast or creates a notifier. Fails open (False)."""
    try:
        from netspeedtray.utils.user_presence import QUNS_QUIET_TIME, BUSY_STATES, notification_state
        if notification_state() in (BUSY_STATES | {QUNS_QUIET_TIME}):
            return True
    except Exception:
        pass
    from netspeedtray.core.toast_notifier import MODE_UNRESTRICTED, windows_notification_mode
    mode = windows_notification_mode()
    return mode is not None and mode != MODE_UNRESTRICTED


def _cursor_pos() -> Any:
    from PyQt6.QtGui import QCursor
    return QCursor.pos()


def user_away() -> bool:
    """Nobody at the screen (utils/user_presence.user_away at CARD_MAX_IDLE_S). Fails open (False)."""
    try:
        from netspeedtray.utils.user_presence import user_away as _away
        return _away(constants.network.alerts.CARD_MAX_IDLE_S)
    except Exception:
        return False


@dataclass
class _Content:
    tag: str
    title: str
    body: str
    outage_id: Optional[int]
    action_text: str
    since: float          # monotonic: when this state was posted (a silent rewrite keeps it)
    expires_at: Optional[float] = None   # WALL time after which it says something false ("no more
                                         # alerts until 09:40"), or None
    render: Optional[Callable[[float], Tuple[str, str]]] = None   # (title, body) N s after ``posted``
    posted: float = 0.0   # monotonic: when THIS text was posted (a rewrite resets it, not ``since``)

    def fresh(self, now: float) -> "_Content":
        """The same state, its text rendered for now: a "lost" held overnight says how long it has
        really been down, not the minute it had been when it was posted."""
        if self.render is None:
            return self
        try:
            title, body = self.render(max(0.0, now - self.posted))
        except Exception as e:
            logger.debug("Connection card text not refreshed: %s", e)
            return self
        return replace(self, title=title, body=body, render=self.render, posted=now)


class CardDelivery:
    """ToastDelivery's interface on the Flyout card. ``anchor``: the widget (the card opens beside it).
    ``blocked``: the update offer's "not now" gate. ``open_history(outage_id)``: the button's target.
    ``away``: is the user away (held, not dropped). ``clock``: monotonic seconds. ``card_factory`` /
    ``away`` / ``clock`` are injected by the tests; ``tick()`` is what the timer calls."""

    def __init__(self, anchor: Any, open_history: Callable[[int], None],
                 blocked: Optional[Callable[[], bool]] = None,
                 quiet_mode: Optional[Callable[[], bool]] = None,
                 card_factory: Optional[Callable[..., Any]] = None,
                 away: Optional[Callable[[], bool]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 cursor: Optional[Callable[[], Any]] = None) -> None:
        self._anchor = anchor
        self._open_history = open_history
        self._blocked = blocked
        self._quiet_mode = quiet_mode if quiet_mode is not None else windows_quiet_mode
        self._card_factory = card_factory
        self._away = away if away is not None else user_away   # looked up here: tests stub it
        self._clock = clock
        self._wall = wall
        self._cursor = cursor if cursor is not None else _cursor_pos
        self._outside_seen = False                   # the pointer was off the card since it opened
        self._hover_paused = 0.0                     # seconds the countdown has been paused by hover
        self._held: Optional[_Content] = None        # waiting for the user to come back
        self._shown: Optional[_Content] = None       # what the card on screen says
        self._card: Any = None
        self._remaining = 0.0                        # seconds of the dismiss countdown left
        self._paused_away = False                    # the user went away while the card was up
        self._last_tick = 0.0
        self._timer: Optional[QTimer] = None
        self._closed = False

    @property
    def native(self) -> bool:
        return False

    @property
    def holds_cards(self) -> bool:
        """It may hold a card for later: ConnectionAlerts gives it what a later showing needs."""
        return True

    # --- gates ---------------------------------------------------------------------------------------

    def _user_away(self) -> bool:
        try:
            return bool(self._away())
        except Exception as e:
            logger.debug("Away check failed (treated as present): %s", e)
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

    def _pointer_on(self, card: Any) -> bool:
        """The pointer is on the card: Qt's under-mouse flag, or (right after the show, before Qt has
        seen a mouse move) the cursor inside the card's frame."""
        try:
            if card.underMouse():
                return True
        except Exception:
            pass
        try:
            pos = self._cursor()
            return pos is not None and card.frameGeometry().contains(pos)
        except Exception:
            return False

    # --- the card ------------------------------------------------------------------------------------

    def _make(self, title: str, body: str, action_text: str) -> Any:
        if self._card_factory is not None:
            return self._card_factory(title, body, action_text)
        from netspeedtray.views.flyout import Flyout
        # auto_dismiss_ms=0: the countdown is ours (tick) - it pauses while the user is away or
        # the pointer is on the card, which the Flyout's own timer cannot do.
        return Flyout(title, body, action_text=action_text, auto_dismiss_ms=0)

    def _close_card(self) -> None:
        card, self._card, self._shown = self._card, None, None
        if self._alive(card):
            try:
                card.close()
            except Exception:
                pass

    def _show(self, content: _Content, restart_countdown: bool = True) -> bool:
        """Open the card for ``content`` (replacing any card on screen). False if it failed."""
        try:
            self._close_card()
            card = self._make(content.title, content.body, content.action_text)
            oid = int(content.outage_id or 0)
            card.action_clicked.connect(
                lambda o=oid: QTimer.singleShot(0, lambda: self._open_history(o)))
            self._card, self._shown = card, content
            if restart_countdown:
                self._remaining = constants.network.alerts.CARD_DISMISS_MS / 1000.0
                self._paused_away = False
            geo = self._anchor.frameGeometry()
            card.show_at(QPoint(geo.left(), geo.top()))
            if restart_countdown:
                self._outside_seen = not self._pointer_on(card)
                self._hover_paused = 0.0
            try:
                from netspeedtray.views.widget.main import _startup_notices_yield
                _startup_notices_yield(self._anchor, card)
            except Exception:
                pass
            return True
        except Exception as e:
            logger.error("Connection card failed: %s", e, exc_info=True)
            self._card = self._shown = None
            return False

    # --- ToastDelivery's interface ---------------------------------------------------------------------

    def post(self, tag: str, title: str, body: str, outage_id: Optional[int], action_text: str,
             popup: bool = True, *, expires_at: Optional[float] = None,
             render: Optional[Callable[[float], Tuple[str, str]]] = None) -> str:
        """Show the card (one at a time: the previous one is replaced), or hold it while the user is
        away. ``popup`` False (a silent update) only rewrites the card on screen or the held one - it
        never opens one. ``expires_at`` (wall time): past it the card is dropped unseen - the rate
        limit's "no more alerts until HH:MM". ``render(seconds_since_post)``: the (title, body) to
        show later - a held "lost" says how long it has really been down. ConnectionAlerts passes both
        to deliveries that ``holds_cards``; ToastDelivery has no such arguments."""
        if self._closed:
            return POST_FAILED
        now = self._clock()
        content = _Content(tag, title, body, outage_id, action_text, now, expires_at, render, now)
        if not popup:
            # A rewrite of the same state keeps its age: the 24 h expiry counts from the banner.
            if self._held is not None and self._held.tag == tag:
                content.since = self._held.since
                self._held = content
            elif self._shown is not None and self._shown.tag == tag and self._alive(self._card):
                content.since = self._shown.since
                # Rewritten in place: same countdown (a silent update is no new banner).
                if not self._show(content, restart_countdown=False):
                    return POST_FAILED
            return POST_SHOWN   # nothing on screen or held to rewrite; nothing to refuse either
        self._last_tick = now
        if self._user_away():
            # Nobody there: hold the latest state for their return (a card on screen is replaced).
            self._close_card()
            self._held = content
            logger.info("Connection card held: nobody at the screen (shown on the next input).")
            self._sync_timer()
            return POST_SHOWN
        if self._gate_says_no():
            logger.info("Connection card not shown: a fullscreen app, a presentation or Do not "
                        "disturb (dropped, not queued).")
            # Only what this post replaces goes (the same tag); another card stays as it is.
            if self._held is not None and self._held.tag == tag:
                self._held = None
            if self._shown is not None and self._shown.tag == tag:
                self._close_card()
            self._sync_timer()
            return POST_FAILED
        self._held = None
        shown = self._show(content)
        self._sync_timer()
        return POST_SHOWN if shown else POST_FAILED

    def remove(self, tag: str) -> None:
        if self._held is not None and self._held.tag == tag:
            self._held = None
        if self._shown is not None and self._shown.tag == tag:
            self._close_card()
        self._sync_timer()

    def shutdown(self) -> None:
        self._closed = True
        self._held = None
        self._close_card()
        self._sync_timer()

    # --- the clock -------------------------------------------------------------------------------------

    def _sync_timer(self) -> None:
        """The tick runs only while a card is held or on screen."""
        want = not self._closed and (self._held is not None or self._card is not None)
        if want:
            if self._timer is None:
                self._timer = QTimer()
                self._timer.setInterval(constants.network.alerts.CARD_TICK_MS)
                self._timer.timeout.connect(self.tick)
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer is not None:
            self._timer.stop()
            if self._closed:
                self._timer.deleteLater()
                self._timer = None

    def tick(self) -> None:
        """Expire / show a held card, and run the dismiss countdown of the card on screen."""
        try:
            self._tick()
        except Exception as e:
            logger.debug("Connection card tick failed: %s", e)
        self._sync_timer()

    def _tick(self) -> None:
        if self._closed:
            return
        alerts = constants.network.alerts
        now = self._clock()
        # A tick late by far more than its interval (a sleep, a hung GUI) is not reading time.
        elapsed = min(max(0.0, now - self._last_tick), 2.0 * alerts.CARD_TICK_MS / 1000.0)
        self._last_tick = now
        if self._card is not None and not self._alive(self._card):
            self._card = self._shown = None   # closed by the user (X, Show history) or by Windows
        # The 24 h expiry is measured on the monotonic clock: QueryPerformanceCounter on Windows, which
        # keeps counting through standby and hibernate - a card held over a night asleep still expires.
        wall = self._wall()
        for content in (self._held, self._shown):
            if content is None:
                continue
            if now - content.since >= alerts.TOAST_EXPIRY_SEC or (
                    content.expires_at is not None and wall >= content.expires_at):
                logger.info("Connection card dropped: past its expiry (%s).", content.tag)
                if content is self._held:
                    self._held = None
                else:
                    self._close_card()
        if self._held is None and self._card is None:
            return
        if self._user_away():
            if self._card is not None:
                self._paused_away = True
            return
        if self._held is not None:
            if self._gate_says_no():
                return   # back, but into a fullscreen app / a modal: it keeps waiting (up to the expiry)
            held, self._held = self._held, None
            if self._show(held.fresh(now)):
                logger.info("Held connection card shown: the user is back.")
            return
        if self._paused_away:
            # Back after walking away from a card on screen: a full countdown from their return.
            self._paused_away = False
            self._remaining = alerts.CARD_DISMISS_MS / 1000.0
            shown = self._shown
            if shown is not None and shown.render is not None:
                self._show(shown.fresh(now))   # what it says is true at their return, too
            return
        if not self._pointer_on(self._card):
            self._outside_seen = True
        elif self._outside_seen and self._hover_paused < alerts.CARD_HOVER_PAUSE_MAX_S:
            self._hover_paused += elapsed   # the user moved onto it: reading, or about to click
            return
        self._remaining -= elapsed
        if self._remaining <= 0:
            self._close_card()
