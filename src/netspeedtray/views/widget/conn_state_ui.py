"""
What the widget says about the connection (2.3 C10): the mark it paints, the hover card's row and the
accessible name - all read from the ONE ConnectionState (core/connection_state.py). Pure functions: no
widgets, no painting, no I/O, so every kind's wording and gating is testable on its own.

Rules (design-signature §2):
  * The mark is a SHAPE (renderer constants CONN_MARK_*): a slashed ring for what we measured
    (disconnected, router lost, internet lost), a warning triangle for Windows' own verdict (no / limited
    internet). Nothing at all while all is well, while starting, while the router can't be checked, for
    Windows' join-time "no internet" (Pi-hole / blocked-probe networks read that from the moment they
    join) and while connection checks are off.
  * "Show connection problems on the widget" (show_connection_state) off, or the checks off
    (latency_enabled): no mark, no hover row, a plain accessible name.
  * The hover card's row names what was measured - "Router: OK", never "connected to the internet"
    when only the router was checked.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Dict, NamedTuple, Optional

from netspeedtray import constants
from netspeedtray.core.connection_state import (ConnKind, ConnState, EV_INTERNET_OK, OUTAGE_KINDS,
                                                WINDOWS_KINDS)

_R = constants.renderer

# Kind -> mark shape. Kinds not listed draw nothing.
MARK_FOR_KIND: Dict[str, str] = {
    ConnKind.DISCONNECTED: _R.CONN_MARK_LOST,
    ConnKind.ROUTER_LOST: _R.CONN_MARK_LOST,
    ConnKind.INTERNET_LOST: _R.CONN_MARK_LOST,
    ConnKind.WINDOWS_NO_INTERNET: _R.CONN_MARK_WINDOWS,
    ConnKind.WINDOWS_LIMITED: _R.CONN_MARK_WINDOWS,
}

# Kinds that are a problem worth saying in the hover card (with "since") and the accessible name.
# WINDOWS_NO_INTERNET_JOIN is here but has no mark: a hover line only.
PROBLEM_KINDS = frozenset(OUTAGE_KINDS | WINDOWS_KINDS)

# Kind -> (en_US key, fallback). OK picks OK_ROUTER / OK_BOTH by what was measured (state_label).
_LABELS: Dict[str, tuple] = {
    ConnKind.NOT_CHECKED: ("CONN_STATE_CHECKS_OFF", "Connection checks are off"),
    ConnKind.STARTING: ("CONN_STATE_RECONNECTING", "Reconnecting…"),
    ConnKind.CANT_CHECK: ("CONN_STATE_CANT_CHECK", "Can't check - your router doesn't answer pings"),
    ConnKind.DISCONNECTED: ("CONN_STATE_DISCONNECTED", "Disconnected"),
    ConnKind.ROUTER_LOST: ("CONN_STATE_ROUTER_LOST", "Can't reach your router"),
    ConnKind.INTERNET_LOST: ("CONN_STATE_INTERNET_LOST", "Router OK - internet not responding"),
    ConnKind.WINDOWS_NO_INTERNET: ("CONN_STATE_WINDOWS_NO_INTERNET", "Windows reports no internet"),
    ConnKind.WINDOWS_NO_INTERNET_JOIN: ("CONN_STATE_WINDOWS_NO_INTERNET", "Windows reports no internet"),
    ConnKind.WINDOWS_LIMITED: ("CONN_STATE_WINDOWS_LIMITED",
                               "Windows reports limited internet (sign-in may be needed)"),
}

# Right-to-left UIs only: LRE ... PDF keeps a clock / short date one left-to-right run inside a Hebrew
# sentence (the internet_offer.py pattern - never FSI/PDI, which Segoe UI Variable lacks).
_LRE, _PDF = "‪", "‬"


def _tr(i18n: Any, key: str, default: str) -> str:
    from netspeedtray.utils.helpers import tr
    return tr(i18n, key, default)


def _rtl(i18n: Any) -> bool:
    return getattr(i18n, "is_rtl", False) is True


def shows_state(config: Dict[str, Any]) -> bool:
    """The widget says anything about the connection: the setting is on and the checks run."""
    return (bool(config.get("show_connection_state", True))
            and bool(config.get("latency_enabled", True)))


def widget_mark(state: Optional[ConnState], config: Dict[str, Any]) -> Optional[str]:
    """The mark to paint (CONN_MARK_LOST / CONN_MARK_WINDOWS), or None."""
    if state is None or not shows_state(config):
        return None
    return MARK_FOR_KIND.get(state.kind)


def state_label(state: ConnState, i18n: Any) -> str:
    """The honest short label of ``state`` - for OK, what was measured: the router alone, or the
    router and the internet (only once the internet check has answered on this network)."""
    if state.kind == ConnKind.OK:
        if EV_INTERNET_OK in state.evidence:
            return _tr(i18n, "CONN_STATE_OK_BOTH", "Router and internet: OK")
        return _tr(i18n, "CONN_STATE_OK_ROUTER", "Router: OK")
    key, default = _LABELS.get(state.kind, _LABELS[ConnKind.STARTING])
    return _tr(i18n, key, default)


def since_text(state: ConnState, i18n: Any, now: Optional[datetime] = None) -> Optional[str]:
    """"since 14:02" (an older start adds the short date: "since 10/11 16:48"), or None without a
    start. Clocks stay Western digits in every language; embedded left-to-right in an RTL UI."""
    if state.since_ts is None:
        return None
    from netspeedtray.utils.helpers import drop_time_label
    try:
        start = datetime.fromtimestamp(float(state.since_ts))
    except (OverflowError, OSError, ValueError, TypeError):
        return None
    when = drop_time_label(start, now or datetime.now(), getattr(i18n, "language", None))
    if _rtl(i18n):
        when = f"{_LRE}{when}{_PDF}"
    return _tr(i18n, "CONN_STATE_SINCE", "since {time}").format(time=when)


class HoverRow(NamedTuple):
    """The hover card's connection row. ``problem``: primary text with ``since``; else a quiet line in
    secondary text. ``windows_detail``: the CONN_STATE_WINDOWS_DETAIL caption under it. ``offer``: the
    one-click "Also check your internet" link. ``teach``: the one-time connection-history line."""
    text: str
    problem: bool
    since: Optional[str]
    windows_detail: bool
    offer: bool
    teach: bool


def hover_row(state: Optional[ConnState], config: Dict[str, Any], i18n: Any, *,
              offer_available: Optional[Callable[[], bool]] = None,
              teach: bool = False, now: Optional[datetime] = None) -> Optional[HoverRow]:
    """The connection row for the hover card, or None (the setting is off, or no state).
    ``offer_available`` is InternetOffer.available - asked only for Windows' verdict, where the
    internet check is the moment-of-need answer. ``teach``: the caller's one-time-line decision."""
    if state is None or not bool(config.get("show_connection_state", True)):
        return None
    kind = state.kind
    problem = kind in PROBLEM_KINDS
    windows_no_internet = kind in (ConnKind.WINDOWS_NO_INTERNET, ConnKind.WINDOWS_NO_INTERNET_JOIN)
    offer = False
    if windows_no_internet and offer_available is not None:
        try:
            offer = bool(offer_available())
        except Exception:
            offer = False
    return HoverRow(text=state_label(state, i18n), problem=problem,
                    since=since_text(state, i18n, now) if problem else None,
                    windows_detail=kind in WINDOWS_KINDS, offer=offer,
                    teach=bool(teach and kind in MARK_FOR_KIND))


def accessible_name(state: Optional[ConnState], config: Dict[str, Any], i18n: Any,
                    up_text: str, down_text: str) -> str:
    """The widget's accessible name: "{state}. Upload {up}, download {down}." while a problem holds
    (and the widget may say so), else "" - Qt's own default, as before 2.3."""
    if state is None or not shows_state(config) or state.kind not in PROBLEM_KINDS:
        return ""
    return _tr(i18n, "CONN_STATE_A11Y", "{state}. Upload {up}, download {down}.").format(
        state=state_label(state, i18n), up=up_text, down=down_text)
