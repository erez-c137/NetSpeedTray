"""
Drop / restore notifications (2.3 C1a; design-signature §3, the owner's answers of 2026-12-07 and the
toast spike's three conditions - research/spike-toasts.md).

Reads the ONE connection state (core/connection_state.py): its ``changed`` signal (the state) and its
``disrupted`` signal (start / resume / network switch). It never re-derives a drop: a drop is the
state's drop, so the notification, the widget mark and the history are the same event.

When a notification is sent (constants.network.alerts):
  * Only for ROUTER_LOST, INTERNET_LOST and WINDOWS_NO_INTERNET (Windows' verdict alone, and only on a
    real change - the state's edge rule; its join-time variant never notifies). NEVER for a plain
    adapter disconnect (Windows' own tray icon shows it; it is often the user's own doing), never for
    "starting", "can't check" or limited internet (Windows opens the sign-in page itself).
  * Once the state has lasted MIN_DOWN_SEC (60 s) - counted from the drop's start, and only while it
    is a notifiable kind (time disconnected does not count towards it).
  * Quiet for QUIET_AFTER_CHANGE_SEC (90 s) after app start, a resume or a network switch: a drop
    that BEGAN inside that window is not notified while it lasts. If it is still down when the window
    ends, its minute starts THEN (the window's end is its start for the rule above): one
    notification. That covers waking back onto a router that has stopped answering, and a router that
    answered after start and then died inside the window. A router that has NEVER answered since start
    or a network switch is not a drop at all - the state says "can't check" (F6), so nothing is sent.
    A drop that recovers inside the window stays silent. A drop still pending when the PC sleeps
    waits out the wake's window the same way (it was never shown, so this is its only notification). One already notified restores with no
    duration (the time asleep is not "down"). A network switch during a drop delays nothing.
  * One outage = one notification: escalations replace it silently (same Tag + Group); "back" replaces
    it once the connection has been back RESTORE_DEBOUNCE_SEC (15 s). A Windows-only outage is never
    "back" (that would be Windows' claim): its notification is removed silently instead.
  * A new drop within COALESCE_SEC (120 s) of a "back" continues the same outage and entry.
  * At most RATE_LIMIT (3) "lost" banners per rolling hour; the next drop becomes one "keeps dropping"
    notice, then silence until the hour clears.
  * Off: the Settings switch, the latency checks off, or IT's DisableConnectionAlerts policy - and any
    open notification is removed silently.

``AlertPolicy`` is the pure rule engine (injectable clock; a sink receives what to show).
``ConnectionAlerts`` wires it to the state, the config, the policy, a timer and a delivery (native
toasts - core/toast_notifier.ToastDelivery - or the in-app card for portable builds).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Deque, List, Optional, Set
from collections import deque

from PyQt6.QtCore import QObject, QTimer

from netspeedtray import constants
from netspeedtray.core.connection_state import (ConnKind, ConnState, DISRUPT_RESUME, EV_INTERNET_OK,
                                                EV_ROUTER_OK)

logger = logging.getLogger("NetSpeedTray.ConnectionAlerts")

# The kinds a notification is sent for (design §3.1, owner Q2 / Q5).
ALERT_KINDS = frozenset({ConnKind.ROUTER_LOST, ConnKind.INTERNET_LOST, ConnKind.WINDOWS_NO_INTERNET})
# Kinds that keep an outage open without being notified themselves.
_HOLD_KINDS = frozenset({ConnKind.DISCONNECTED})

REPEAT_TAG = "repeat"

# Episode phases.
_PENDING = "pending"         # an outage is open, nothing shown (yet)
_SHOWN = "shown"             # a "lost" notification is up
_BACK = "back"               # "back" was shown; a new drop within COALESCE_SEC continues this entry
_SKIPPED = "skipped"         # never notified (quiet window, rate limit, refused); ends with the outage


def outage_tag(outage_id: int) -> str:
    return f"drop-{int(outage_id)}"


@dataclass
class _Episode:
    outage_id: int
    tag: str
    start: float                       # the outage's start, MONOTONIC seconds (since_ts converted once)
    quiet_until: Optional[float] = None  # began inside (or slept through) a quiet window: no banner
                                         # before it ends, and its minute counts from then (monotonic)
    phase: str = _PENDING
    alert_since: Optional[float] = None    # this stretch of a notifiable kind began (monotonic)
    seg_start: float = 0.0             # this down segment's start (a coalesced outage has several)
    down_total: float = 0.0            # completed segments' down time
    popped: bool = False               # this segment's "lost" was a banner (so its "back" is one too)
    claim: Optional[tuple] = None      # (kind, router answered, host) the shown text describes
    claim_windows: bool = False        # the shown text is Windows' verdict
    claim_internet: bool = False       # the shown text is the internet check's
    out_since: Optional[float] = None  # the state left the outage (monotonic)
    back_since: Optional[float] = None  # back evidence began (monotonic)
    back_shown_at: Optional[float] = None
    slept: bool = False                # a sleep (or a hung GUI) happened inside: no duration
    resumed_at: Optional[float] = None  # the last resume inside it (monotonic): a rewrite's "for X"
                                        # counts from here, never across the sleep


class AlertSink:
    """What AlertPolicy asks to show. Each "show" returns True when it was shown (or handed to Windows),
    False when it could not be (Windows has our notifications off, nobody at the screen for the card)."""

    def lost(self, tag: str, outage_id: int, state: ConnState, down_sec: float, popup: bool) -> bool:
        raise NotImplementedError

    def back(self, tag: str, outage_id: int, down_sec: Optional[float], popup: bool) -> bool:
        raise NotImplementedError

    def repeated(self, count: int, until_ts: float) -> bool:
        raise NotImplementedError

    def remove(self, tag: str) -> None:
        raise NotImplementedError


class AlertPolicy:
    """The rules of the module docstring. Feed it ``on_state``, ``on_disrupted`` and ``tick``; it calls
    the sink.

    Every interval (the minute, the debounce, coalescing, the hourly limit, the sleep-gap detector, the
    quiet windows) runs on the MONOTONIC clock ``mono``, so changing the PC's clock neither delays,
    drops nor fakes an alert. The wall clock ``clock`` is read only to convert the state's wall
    ``since_ts`` once, when an episode opens (``start = mono - max(0, wall - since_ts)``), and for the
    time shown in the "keeps dropping" notice. A test that injects only ``clock`` drives both."""

    def __init__(self, sink: AlertSink, enabled: Callable[[], bool],
                 clock: Optional[Callable[[], float]] = None,
                 on_open_tag: Optional[Callable[[Optional[str]], None]] = None,
                 orphans: Optional[Set[str]] = None,
                 mono: Optional[Callable[[], float]] = None) -> None:
        self._sink = sink
        self._enabled = enabled
        self._wall = clock or time.time
        self._clock = mono or (clock if clock is not None else time.monotonic)
        self._on_open_tag = on_open_tag
        self._c = constants.network.alerts
        now = self._clock()
        self._quiet: Deque[float] = deque([now], maxlen=8)   # app start is the first quiet window
        self._state: Optional[ConnState] = None
        self._ep: Optional[_Episode] = None
        self._banners: Deque[float] = deque()                 # wall times of "lost" banners
        self._silenced_until: Optional[float] = None
        self._orphans: Set[str] = set(orphans or ())          # an earlier run's open notifications
        self._orphan_ok_since: Optional[float] = None
        # Outages already dealt with while notifications were switched off: switching them back on
        # mid-outage must not announce the same outage again.
        self._handled: Deque[int] = deque(maxlen=8)
        self._was_enabled: Optional[bool] = None             # None until the first step
        self._started = now
        self._last_seen = now

    # --- reading (tests, the wrapper's timer) -------------------------------------------------------
    @property
    def episode(self) -> Optional[_Episode]:
        return self._ep

    def needs_ticks(self) -> bool:
        """True while a clock must be re-checked: an outage is open, or an earlier run's notification
        waits to be cleared."""
        return self._ep is not None or bool(self._orphans)

    # --- inputs -------------------------------------------------------------------------------------
    def on_state(self, state: ConnState) -> None:
        now = self._clock()
        self._check_gap(now)
        self._state = state
        self._step(now)

    def on_disrupted(self, reason: str) -> None:
        now = self._clock()
        self._check_gap(now)
        self._disrupt(reason, now)
        self._step(now)

    def tick(self) -> None:
        now = self._clock()
        self._check_gap(now)
        self._step(now)

    def reconsider(self) -> None:
        """The config or the policy may have changed (a Settings apply)."""
        self.tick()

    # --- internals ----------------------------------------------------------------------------------
    def _check_gap(self, now: float) -> None:
        """While an outage is open the wrapper re-checks every TICK_MS: a much longer silence is a
        sleep the resume notice has not reached us for yet (or a hung GUI) - read as a resume."""
        gap = now - self._last_seen
        self._last_seen = now
        if self._ep is not None and gap > self._c.SLEEP_GAP_SEC:
            logger.debug("Connection alerts: %.0f s without a check - treated as a sleep.", gap)
            self._disrupt(DISRUPT_RESUME, now)

    def _disrupt(self, reason: str, now: float) -> None:
        self._quiet.append(now)
        ep = self._ep
        if reason == DISRUPT_RESUME and ep is not None:
            ep.slept = True
            ep.resumed_at = now
            if ep.phase == _PENDING:
                # Never shown before the sleep: if it is still down once the wake's quiet window
                # ends, the minute starts then - one notification, never one per side of the sleep.
                ep.quiet_until = max(ep.quiet_until or now, now + self._c.QUIET_AFTER_CHANGE_SEC)

    def _quiet_end(self, start: float) -> Optional[float]:
        """The end of the quiet window ``start`` falls in (the latest, if several), else None."""
        q = self._c.QUIET_AFTER_CHANGE_SEC
        ends = [t + q for t in self._quiet if t <= start < t + q]
        return max(ends) if ends else None

    def _minute_from(self, ep: _Episode) -> Optional[float]:
        """When the notifiable stretch's minute starts counting: its own start, or the quiet window's
        end if that is later."""
        if ep.alert_since is None:
            return None
        return ep.alert_since if ep.quiet_until is None else max(ep.alert_since, ep.quiet_until)

    def _set_open_tag(self, tag: Optional[str]) -> None:
        if self._on_open_tag is not None:
            try:
                self._on_open_tag(tag)
            except Exception as e:
                logger.debug("Open notification not recorded: %s", e)

    def _close(self, remove: bool) -> None:
        ep, self._ep = self._ep, None
        if ep is not None and remove and ep.phase in (_SHOWN, _BACK):
            self._sink.remove(ep.tag)
        if ep is not None and ep.phase == _SHOWN:
            self._set_open_tag(None)

    def _clear_orphans(self) -> None:
        for tag in sorted(self._orphans):
            self._sink.remove(tag)
        if self._orphans:
            self._orphans.clear()
            if self._ep is None or self._ep.phase not in (_SHOWN, _BACK):
                self._set_open_tag(None)

    @staticmethod
    def _claim(state: ConnState) -> tuple:
        return (state.kind, EV_ROUTER_OK in state.evidence, state.host)

    def _to_mono(self, since_ts: Optional[float], now: float) -> float:
        """The state's wall ``since_ts`` on the monotonic clock - read once, when it is first seen."""
        if since_ts is None:
            return now
        try:
            return now - max(0.0, float(self._wall()) - float(since_ts))
        except (TypeError, ValueError):
            return now

    def _note_enabled(self, enabled: bool, s: Optional[ConnState]) -> None:
        """Switched on (Settings, the checks, the policy) during an outage: that outage was not
        watched from its start, so it is never announced - no banner "down for 40m" at the click."""
        was, self._was_enabled = self._was_enabled, enabled
        if (enabled and was is False and s is not None and s.since_ts is not None
                and (s.kind in ALERT_KINDS or s.kind in _HOLD_KINDS)):
            self._handled.append(int(s.since_ts))

    def _step(self, now: float) -> None:
        s = self._state
        enabled = self._safe_enabled()
        self._note_enabled(enabled, s)
        if not enabled or s is None or s.kind == ConnKind.NOT_CHECKED:
            if self._ep is not None:
                self._handled.append(self._ep.outage_id)
            self._close(remove=True)
            self._clear_orphans()
            return
        self._step_orphans(s, now)
        alertable = s.kind in ALERT_KINDS
        in_outage = alertable or s.kind in _HOLD_KINDS
        ep = self._ep
        if ep is not None and ep.phase == _BACK:
            if alertable and now - (ep.back_shown_at or now) <= self._c.COALESCE_SEC:
                self._continue(ep, s, now)
                return
            if now - (ep.back_shown_at or now) > self._c.COALESCE_SEC:
                self._close(remove=False)
                ep = None
            else:
                return
        if ep is None:
            if not in_outage:
                return
            outage_id = int(s.since_ts if s.since_ts is not None else self._wall())
            start = self._to_mono(s.since_ts, now)
            ep = self._ep = _Episode(outage_id=outage_id, tag=outage_tag(outage_id), start=start,
                                     quiet_until=self._quiet_end(start), seg_start=start)
            if ep.outage_id in self._handled:
                ep.phase = _SKIPPED
            if alertable:
                ep.alert_since = start
        if ep.phase == _SKIPPED:
            if not in_outage:
                self._close(remove=False)
            return
        if ep.phase == _PENDING:
            self._step_pending(ep, s, now, alertable, in_outage)
        elif ep.phase == _SHOWN:
            self._step_shown(ep, s, now, alertable, in_outage)

    def _safe_enabled(self) -> bool:
        try:
            return bool(self._enabled())
        except Exception:
            return False

    def _step_orphans(self, s: ConnState, now: float) -> None:
        if not self._orphans:
            return
        if s.kind == ConnKind.OK:
            if self._orphan_ok_since is None:
                self._orphan_ok_since = now
            if now - self._orphan_ok_since >= self._c.RESTORE_DEBOUNCE_SEC:
                # An earlier run's notification: this run cannot know what it claimed or how long
                # the outage was - removed silently, never a "back" it cannot vouch for.
                self._clear_orphans()
        else:
            self._orphan_ok_since = None
            if (s.kind not in ALERT_KINDS and s.kind not in _HOLD_KINDS
                    and now - self._started >= self._c.STALE_REMOVE_SEC):
                self._clear_orphans()

    def _step_pending(self, ep: _Episode, s: ConnState, now: float, alertable: bool,
                      in_outage: bool) -> None:
        if not in_outage:
            self._close(remove=False)    # a short drop: the history has it, no notification
            return
        if not alertable:
            ep.alert_since = None        # disconnected: never notified, and its time does not count
            return
        if ep.alert_since is None:
            ep.alert_since = now
        if now - self._minute_from(ep) < self._c.MIN_DOWN_SEC:
            return
        if not self._rate_allows(now):
            ep.phase = _SKIPPED
            return
        self._clear_orphans()
        down = now - (ep.resumed_at if ep.slept and ep.resumed_at is not None else ep.start)
        if self._sink.lost(ep.tag, ep.outage_id, s, down, True):
            ep.phase = _SHOWN
            ep.popped = True
            self._take_claim(ep, s)
            self._banners.append(now)
            self._set_open_tag(ep.tag)
        else:
            ep.phase = _SKIPPED   # Windows has us off / the card refused (fullscreen, DND): never queued.
            # (A card for a user who is AWAY is held by the delivery and reported shown.)

    def _rate_allows(self, now: float) -> bool:
        window = self._c.RATE_WINDOW_SEC
        while self._banners and now - self._banners[0] >= window:
            self._banners.popleft()
        if self._silenced_until is not None:
            if now < self._silenced_until:
                return False
            self._silenced_until = None
        if len(self._banners) < self._c.RATE_LIMIT:
            return True
        until = self._banners[0] + window
        self._silenced_until = until
        self._sink.repeated(len(self._banners) + 1, float(self._wall()) + (until - now))  # shown: wall
        return False

    def _take_claim(self, ep: _Episode, s: ConnState) -> None:
        ep.claim = self._claim(s)
        ep.claim_windows = s.kind == ConnKind.WINDOWS_NO_INTERNET
        ep.claim_internet = s.kind == ConnKind.INTERNET_LOST

    def _step_shown(self, ep: _Episode, s: ConnState, now: float, alertable: bool,
                    in_outage: bool) -> None:
        if in_outage:
            ep.out_since = ep.back_since = None
            if not alertable:
                ep.alert_since = None
                return
            if ep.alert_since is None:
                ep.alert_since = now
            if self._claim(s) != ep.claim:
                # An escalation (router lost -> internet lost, Windows -> router...): the same entry,
                # rewritten without a new banner.
                since = ep.resumed_at if ep.slept and ep.resumed_at is not None else ep.start
                self._sink.lost(ep.tag, ep.outage_id, s, now - since, False)
                self._take_claim(ep, s)
            if (not ep.popped and now - self._minute_from(ep) >= self._c.MIN_DOWN_SEC
                    and self._rate_allows(now)):
                # A coalesced drop that lasted the minute on its own: now it is a banner too.
                if self._sink.lost(ep.tag, ep.outage_id, s, now - ep.seg_start, True):
                    ep.popped = True
                    self._banners.append(now)
            return
        if ep.out_since is None:
            ep.out_since = now
        if ep.claim_windows:
            # Windows' verdict cleared (or ours took over and ended): removed silently - never "back"
            # on Windows' word.
            if s.kind != ConnKind.STARTING and now - ep.out_since >= self._c.RESTORE_DEBOUNCE_SEC:
                self._close(remove=True)
            elif now - ep.out_since >= self._c.STALE_REMOVE_SEC:
                self._close(remove=True)
            return
        back = s.kind == ConnKind.OK and (not ep.claim_internet or EV_INTERNET_OK in s.evidence)
        if not back:
            ep.back_since = None
            if now - ep.out_since >= self._c.STALE_REMOVE_SEC:
                self._close(remove=True)
            return
        if ep.back_since is None:
            ep.back_since = now
        if now - ep.back_since < self._c.RESTORE_DEBOUNCE_SEC:
            return
        down = None if ep.slept else ep.down_total + max(0.0, ep.out_since - ep.seg_start)
        self._sink.back(ep.tag, ep.outage_id, down, ep.popped)
        ep.down_total = down or 0.0
        ep.phase = _BACK
        ep.back_shown_at = now
        self._set_open_tag(None)   # a "back" left in Notification Center claims nothing stale

    def _continue(self, ep: _Episode, s: ConnState, now: float) -> None:
        """A drop within COALESCE_SEC of "back": the same outage and entry - rewritten silently now,
        a banner only if it lasts the minute on its own."""
        start = self._to_mono(s.since_ts, now)
        ep.phase = _SHOWN
        ep.seg_start = start
        ep.alert_since = start
        ep.popped = False
        ep.quiet_until = self._quiet_end(start)
        ep.out_since = ep.back_since = ep.back_shown_at = None
        self._sink.lost(ep.tag, ep.outage_id, s, now - start, False)
        self._take_claim(ep, s)
        self._set_open_tag(ep.tag)
        self._step_shown(ep, s, now, True, True)


# --- text --------------------------------------------------------------------------------------------

_LRE, _PDF, _RLM = "‪", "‬", "‏"


def _tr(i18n: Any, key: str, default: str) -> str:
    from netspeedtray.utils.helpers import tr
    return tr(i18n, key, default)


def _rtl(i18n: Any) -> bool:
    return getattr(i18n, "is_rtl", False) is True


def _ltr(text: str, i18n: Any) -> str:
    """A duration / clock / host name kept one left-to-right run inside a right-to-left sentence."""
    return f"{_LRE}{text}{_PDF}" if _rtl(i18n) else text


def _para(text: str, i18n: Any) -> str:
    """A right-to-left paragraph in an RTL UI (RLM first) - C10's rule: a Hebrew line that starts with
    a Latin word ("Windows") is otherwise laid out left-to-right."""
    return f"{_RLM}{text}" if _rtl(i18n) and text and not text.startswith(_RLM) else text


def duration_text(seconds: float, i18n: Any) -> str:
    """"1m", "1h 5m" in the locale's units - the Connection history's own rule (helpers.format_outage_duration),
    so a toast and the history row never disagree about one outage."""
    from netspeedtray.utils.helpers import format_outage_duration
    return _ltr(format_outage_duration(seconds, i18n), i18n)


def lost_text(state: ConnState, down_sec: float, i18n: Any) -> tuple:
    """(title, body) of a "lost" notification for ``state``. Says the router answers only when it did."""
    duration = duration_text(down_sec, i18n)
    router_ok = EV_ROUTER_OK in state.evidence
    if state.kind == ConnKind.INTERNET_LOST:
        host = _ltr(str(state.host or ""), i18n)
        title = _tr(i18n, "ALERT_INTERNET_LOST_TITLE", "Can't reach the internet")
        if router_ok:
            body = _tr(i18n, "ALERT_INTERNET_LOST_BODY",
                       "Your router answers, but {host} hasn't answered for about {duration}.")
        else:
            body = _tr(i18n, "ALERT_INTERNET_LOST_BODY_NO_ROUTER",
                       "{host} hasn't answered for about {duration}.")
        body = body.format(host=host, duration=duration)
    elif state.kind == ConnKind.WINDOWS_NO_INTERNET:
        title = _tr(i18n, "ALERT_WINDOWS_TITLE", "Windows reports no internet")
        if router_ok:
            body = _tr(i18n, "ALERT_WINDOWS_BODY",
                       "Your router answers, but Windows' own check has failed for about {duration}.")
        else:
            body = _tr(i18n, "ALERT_WINDOWS_BODY_NO_ROUTER",
                       "Windows' own check has failed for about {duration}.")
        body = body.format(duration=duration)
    else:
        title = _tr(i18n, "ALERT_ROUTER_LOST_TITLE", "Lost contact with your router")
        body = _tr(i18n, "ALERT_ROUTER_LOST_BODY",
                   "No reply for about {duration}. Your Wi-Fi or local network may be down.").format(
            duration=duration)
    return _para(title, i18n), _para(body, i18n)


def back_text(down_sec: Optional[float], i18n: Any) -> tuple:
    title = _tr(i18n, "ALERT_BACK_TITLE", "Back online")
    if down_sec is None:
        body = _tr(i18n, "ALERT_BACK_BODY_NO_DURATION", "Your connection is back.")
    else:
        body = _tr(i18n, "ALERT_BACK_BODY", "Your connection was down for about {duration}.").format(
            duration=duration_text(down_sec, i18n))
    return _para(title, i18n), _para(body, i18n)


def repeated_text(count: int, until_ts: float, i18n: Any) -> tuple:
    title = _tr(i18n, "ALERT_REPEATED_TITLE", "Your connection keeps dropping")
    from netspeedtray.utils.helpers import clock_label
    try:
        # The UI language's own clock (12 h / 24 h), Western digits - helpers.clock_label.
        until = clock_label(datetime.fromtimestamp(float(until_ts)), getattr(i18n, "language", None))
    except (OverflowError, OSError, ValueError, TypeError):
        until = ""
    body = _tr(i18n, "ALERT_REPEATED_BODY",
               "{count} drops in the last hour. No more alerts until {time} - every drop is still in "
               "the history.").format(count=int(count), time=_ltr(until, i18n))
    return _para(title, i18n), _para(body, i18n)


def action_text(i18n: Any) -> str:
    return _para(_tr(i18n, "ALERT_ACTION_HISTORY", "Show history"), i18n)


# --- wiring ------------------------------------------------------------------------------------------

def alerts_disabled_by_policy() -> bool:
    """IT turned drop notifications off (``DisableConnectionAlerts``, a nonzero DWORD; DEPLOYING.md)."""
    from netspeedtray.core.update_checker import policy_value_set
    return policy_value_set(constants.app.POLICY_DISABLE_CONNECTION_ALERTS_VALUE)


def alerts_enabled(config: Any, policy: Callable[[], bool] = alerts_disabled_by_policy) -> bool:
    """The Settings switch AND the connection checks AND no IT policy against it."""
    try:
        if not (bool(config.get("connection_alerts_enabled", True))
                and bool(config.get("latency_enabled", True))):
            return False
    except AttributeError:
        return False
    return not policy()


class ConnectionAlerts(QObject, AlertSink):
    """The notifier: AlertPolicy fed by the connection state, shown through ``delivery``
    (ToastDelivery, or the in-app card). GUI thread only."""

    def __init__(self, connection_state: Any, config_getter: Callable[[], Any], i18n: Any,
                 delivery: Any, *, clock: Optional[Callable[[], float]] = None,
                 mono: Optional[Callable[[], float]] = None,
                 policy: Callable[[], bool] = alerts_disabled_by_policy,
                 save_open_tag: Optional[Callable[[Optional[str]], None]] = None,
                 parent: Optional[QObject] = None) -> None:
        QObject.__init__(self, parent)
        self._config_getter = config_getter
        self._i18n = i18n
        self._delivery = delivery
        self._policy_fn = policy
        self._save_open_tag = save_open_tag
        self._closed = False
        orphans: Set[str] = set()
        cfg = self._config()
        prev = cfg.get("connection_alert_open", "") if hasattr(cfg, "get") else ""
        if isinstance(prev, str) and prev and getattr(delivery, "native", False):
            orphans.add(prev)   # an earlier run's notification, still in Notification Center maybe
        self.policy = AlertPolicy(self, self._enabled, clock=clock, mono=mono,
                                  on_open_tag=self._record_open_tag,
                                  orphans=orphans)
        self._timer = QTimer(self)
        self._timer.setInterval(constants.network.alerts.TICK_MS)
        self._timer.timeout.connect(self._on_tick)
        self._state_src = connection_state
        connection_state.changed.connect(self._on_state)
        connection_state.disrupted.connect(self._on_disrupted)
        self._on_state(connection_state.state)

    def _config(self) -> Any:
        try:
            return self._config_getter() or {}
        except Exception:
            return {}

    def _enabled(self) -> bool:
        return alerts_enabled(self._config(), self._policy_fn)

    def _record_open_tag(self, tag: Optional[str]) -> None:
        if self._save_open_tag is not None and getattr(self._delivery, "native", False):
            self._save_open_tag(tag)

    # --- inputs -------------------------------------------------------------------------------------
    def _guarded(self, fn: Callable[[], None]) -> None:
        if self._closed:
            return
        try:
            fn()
        except Exception as e:
            logger.error("Connection alerts step failed: %s", e, exc_info=True)
        self._sync_timer()

    def _on_state(self, state: ConnState) -> None:
        self._guarded(lambda: self.policy.on_state(state))

    def _on_disrupted(self, reason: str) -> None:
        self._guarded(lambda: self.policy.on_disrupted(reason))

    def _on_tick(self) -> None:
        self._guarded(self.policy.tick)

    def reconsider(self) -> None:
        """A Settings apply: the switch, the checks or the policy may have changed."""
        self._guarded(self.policy.reconsider)

    def _sync_timer(self) -> None:
        if self._closed:
            return
        want = self.policy.needs_ticks()
        if want and not self._timer.isActive():
            self._timer.start()
        elif not want and self._timer.isActive():
            self._timer.stop()

    def shutdown(self) -> None:
        """aboutToQuit / widget cleanup: stop, and release every toast object (spike condition 2)."""
        self._closed = True
        try:
            self._timer.stop()
        except Exception:
            pass
        for sig, slot in ((self._state_src.changed, self._on_state),
                          (self._state_src.disrupted, self._on_disrupted)):
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        try:
            self._delivery.shutdown()
        except Exception as e:
            logger.debug("Notification delivery not shut down: %s", e)

    # --- AlertSink ----------------------------------------------------------------------------------
    def _post(self, tag: str, title: str, body: str, outage_id: Optional[int], popup: bool,
              **later: Any) -> bool:
        """``later``: what a delivery that may HOLD the card (the portable card, ``holds_cards``) needs
        to show it truthfully later; a toast is shown now, so ToastDelivery never gets it."""
        from netspeedtray.core.toast_notifier import POST_SHOWN
        extra = later if getattr(self._delivery, "holds_cards", False) else {}
        result = self._delivery.post(tag, title, body, outage_id, action_text(self._i18n), popup=popup,
                                     **extra)
        return result == POST_SHOWN

    def lost(self, tag: str, outage_id: int, state: ConnState, down_sec: float, popup: bool) -> bool:
        title, body = lost_text(state, down_sec, self._i18n)
        i18n = self._i18n
        shown = self._post(tag, title, body, outage_id, popup,
                           render=lambda later: lost_text(state, down_sec + later, i18n))
        logger.info("Connection notification %s (%s, %s): %s", tag, state.kind,
                    "banner" if popup else "silent update", "shown" if shown else "not shown")
        return shown

    def back(self, tag: str, outage_id: int, down_sec: Optional[float], popup: bool) -> bool:
        title, body = back_text(down_sec, self._i18n)
        shown = self._post(tag, title, body, outage_id, popup)
        logger.info("Connection notification %s: back (%s): %s", tag,
                    "no duration" if down_sec is None else f"{down_sec:.0f} s", "shown" if shown else "not shown")
        return shown

    def repeated(self, count: int, until_ts: float) -> bool:
        title, body = repeated_text(count, until_ts, self._i18n)
        shown = self._post(REPEAT_TAG, title, body, None, True, expires_at=float(until_ts))
        logger.info("Connection notifications paused: %s drops in the last hour.", count)
        return shown

    def remove(self, tag: str) -> None:
        try:
            self._delivery.remove(tag)
            logger.info("Connection notification %s removed.", tag)
        except Exception as e:
            logger.debug("Connection notification %s not removed: %s", tag, e)
