"""
ConnectionCheckSheet - the "Check connection" sheet (2.2 D3): a one-shot report you can paste.

Opened from the Overview's network hero (beside the latency pill) and from the Network tab header.
Modelled on StatsDetailSheet: the same dialog style, cards and stat cells, a Copy action. It starts a
`core.connection_check.ConnectionCheck` on open and fills in live (a `12 / 20` progress per hop), then
shows each hop's verdict and one plain attribution sentence from the D1 rule.

Privacy: the internet hop runs only when the public probe is on in Settings, or when the user ticks
"Also check the internet (sends pings to <host>)" here - a one-off that is never saved, with the host
named in the label. Changing the box restarts the check so it always matches what the box says.
Nothing the sheet measures is persisted; the standing probe is the record.

Network details (#214): the adapter the default gateway is on, its addresses and DNS servers, read once
per check by the worker (one WMI query, nothing sent). "Copy figures" includes the adapter, PRIVATE
IPv4 addresses and the DNS servers - like the router address the report already carries, they are
local facts a helper needs - but NOT IPv6 addresses or a public IPv4 (a PC on a modem with no NAT):
those are globally routable and identify the household (the #306 rule: a pasted report must not leak
more than the problem needs).
"""
from __future__ import annotations

import logging
import weakref
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QObject, Qt, pyqtSlot
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QToolButton, QVBoxLayout,
)

from netspeedtray import constants
from netspeedtray.constants.styles import styles as tokens
from netspeedtray.core import connection_check as CC
from netspeedtray.core import latency_probe as LP
from netspeedtray.utils import styles as su
from netspeedtray.utils.helpers import tr as _tr

_VERDICT_KEYS = {
    LP.VERDICT_GOOD: ("LATENCY_GOOD", "Good"),
    LP.VERDICT_OK: ("LATENCY_OK", "OK"),
    LP.VERDICT_SLOW: ("LATENCY_SLOW", "Slow"),
}
_ATTRIBUTION_KEYS = {
    LP.LOSS_NONE: ("CHECK_CONN_VERDICT_NONE", "No packet loss."),
    LP.LOSS_LOCAL: ("CHECK_CONN_VERDICT_LOCAL",
                    "Loss at your router points to Wi-Fi or the local network."),
    LP.LOSS_BEYOND_ROUTER: ("CHECK_CONN_VERDICT_BEYOND",
                            "Your router answered every ping, so the loss is beyond it - your ISP or "
                            "the path."),
    LP.LOSS_LOCAL_AND_BEYOND: ("CHECK_CONN_VERDICT_BOTH",
                               "Loss starts at your router (Wi-Fi or the local network) and grows "
                               "beyond it."),
    LP.LOSS_UNKNOWN: ("CHECK_CONN_VERDICT_UNKNOWN",
                      "Without replies from your router, this check can't tell whether loss is on "
                      "your Wi-Fi or local network or beyond it."),
    LP.LOSS_NO_CONNECTION: ("CHECK_CONN_VERDICT_NO_CONNECTION",
                            "Nothing got through - the connection is down, not just losing packets."),
}
# Network details rows: (NetworkDetails field, i18n key, English fallback, in the copied report).
_DETAIL_ROWS = [
    ("adapter", "CHECK_CONN_DETAILS_ADAPTER", "Adapter", True),
    ("ipv4", "CHECK_CONN_DETAILS_IPV4", "IPv4 address", True),
    ("ipv6", "CHECK_CONN_DETAILS_IPV6", "IPv6 address", False),
    ("dns", "CHECK_CONN_DETAILS_DNS", "DNS servers", True),
]
# Plain-words tooltips for the two figures people ask about (2.2.2 D7): field -> (i18n key, English
# fallback). Every figure here is a ping time, so the p95 text can say "this fast or faster" (the
# Statistics sheet's p95 text stays neutral: it also shows speeds, where higher is better).
_CELL_TIPS = {
    "p95_ms": ("CHECK_CONN_P95_TOOLTIP",
               "95% of replies came back this fast or faster; the slowest 5% took longer."),
    "jitter_ms": ("CHECK_CONN_JITTER_TOOLTIP",
                  "How much the ping time varies from one reply to the next. Lower is steadier - it matters "
                  "most for calls and games."),
}
# Stat cells per hop, in grid order: (field, i18n key, English fallback).
_CELLS = [
    ("sent", "CHECK_CONN_SENT", "Sent"),
    ("received", "CHECK_CONN_RECEIVED", "Received"),
    ("lost", "CHECK_CONN_LOST", "Lost"),
    ("loss_pct", "CHECK_CONN_LOSS", "Loss"),
    ("min_ms", "STAT_CELL_MIN", "Min"),
    ("median_ms", "STAT_CELL_MEDIAN", "Median"),
    ("p95_ms", "STAT_CELL_P95", "95th pct"),
    ("max_ms", "CHECK_CONN_MAX", "Max"),
    ("jitter_ms", "CHECK_CONN_JITTER", "Jitter"),
]


class _CheckRegistry(QObject):
    """Owns every ConnectionCheck worker until its thread has really ended, and every open sheet.

    A QThread destroyed while still running aborts the process ("QThread: Destroyed while thread is
    still running"), and a check on a dead link can run ~24 s. So a worker's lifetime is never tied to
    its sheet's: the registry keeps it until `finished`, then waits (already ended - instant) and
    deleteLater()s it. On application quit (tray Exit while the modal sheet is open: exec() returns
    without done()) and on the Monitor window's close, `stop_all()` closes the open sheets and stops
    + waits every live worker. Lives in the GUI thread, parented to the application."""

    def __init__(self, app: QCoreApplication) -> None:
        super().__init__(app)
        self._live: set = set()
        self._sheets: "weakref.WeakSet" = weakref.WeakSet()
        app.aboutToQuit.connect(self.stop_all)

    def track(self, worker) -> None:
        self._live.add(worker)
        worker.finished.connect(self._reap)   # queued: runs here, in the GUI thread

    def add_sheet(self, sheet) -> None:
        self._sheets.add(sheet)

    @pyqtSlot()
    def _reap(self) -> None:
        w = self.sender()
        for live in list(self._live):
            if live is w:
                live.wait(constants.network.latency.CHECK_STOP_WAIT_MS)   # emitted just before the end
                if not live.isRunning():
                    self._live.discard(live)
                    live.deleteLater()

    def live_workers(self) -> list:
        return [w for w in self._live if w.isRunning()]

    @pyqtSlot()
    def stop_all(self) -> None:
        for sheet in list(self._sheets):
            try:
                sheet.reject()
            except RuntimeError:
                pass   # its C++ side is already gone
        for w in list(self._live):
            w.stop()
        from netspeedtray.core import thread_reaper
        for w in list(self._live):
            w.wait(constants.network.latency.CHECK_STOP_WAIT_MS)
            if not w.isRunning():
                self._live.discard(w)
            else:
                thread_reaper.outlived(w, "A connection check")   # e.g. in a DNS lookup


_registry: Optional[_CheckRegistry] = None


def _check_registry() -> Optional[_CheckRegistry]:
    global _registry
    app = QCoreApplication.instance()
    if app is None:
        return None
    if _registry is None:
        _registry = _CheckRegistry(app)
    return _registry


def stop_all_checks() -> None:
    """Close every open check sheet and stop + wait every running check (app quit, Monitor close)."""
    reg = _registry
    if reg is not None:
        reg.stop_all()


class _HopCard(QFrame):
    """One hop: name + address on the left, live progress / verdict on the right, a 3x3 stat grid."""

    def __init__(self, title: str, i18n, c: Dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self._i18n = i18n
        self._c = c
        self.setObjectName("hopCard")
        self.setStyleSheet(
            f"#hopCard {{ background: {c['card_bg']}; border: 1px solid {c['card_stroke']};"
            f" border-radius: 8px; }}")
        box = QVBoxLayout(self)
        box.setContentsMargins(16, 14, 16, 14)
        box.setSpacing(10)
        head = QHBoxLayout()
        self.title = QLabel(title)
        self.title.setFont(su.font(tokens.TYPE_BODY_STRONG))
        self.title.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
        self.address = QLabel("")
        self.address.setFont(su.font(tokens.TYPE_CAPTION))
        self.address.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        self.status = QLabel("")
        self.status.setFont(su.font(tokens.TYPE_BODY_STRONG))
        self.status.setTextFormat(Qt.TextFormat.RichText)
        self.status.setStyleSheet("background: transparent;")
        head.addWidget(self.title, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.address, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addStretch(1)
        head.addWidget(self.status, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        self.values: Dict[str, QLabel] = {}
        for i, (field, key, default) in enumerate(_CELLS):
            cell, val = self._cell(_tr(i18n, key, default))
            if field in _CELL_TIPS:
                tip = _tr(i18n, *_CELL_TIPS[field])
                cell.setToolTip(tip)
                cell.setAccessibleDescription(tip)
            self.values[field] = val
            grid.addWidget(cell, i // 3, i % 3)
        box.addLayout(grid)

        self.note = QLabel("")
        self.note.setFont(su.font(tokens.TYPE_CAPTION))
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        self.note.setVisible(False)
        box.addWidget(self.note)

    def _cell(self, caption: str) -> Tuple[QFrame, QLabel]:
        c = self._c
        cell = QFrame()
        cell.setStyleSheet(f"QFrame {{ background: {c['subtle_fill']}; border-radius: 6px; }}")
        v = QVBoxLayout(cell)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(1)
        val = QLabel("-")
        if QApplication.layoutDirection() == Qt.LayoutDirection.RightToLeft:
            # Digits carry no direction of their own, so an RTL UI would still left-align "20" / "4 ms"
            # under a right-aligned Hebrew caption; pin the value to the caption's edge.
            val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignAbsolute
                             | Qt.AlignmentFlag.AlignVCenter)
        val.setFont(su.font(tokens.TYPE_SUBTITLE))
        val.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
        cap = QLabel(caption)
        cap.setFont(su.font(tokens.TYPE_CAPTION))
        cap.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        v.addWidget(val)
        v.addWidget(cap)
        return cell, val


class _DetailsCard(QFrame):
    """Network details (#214): label / value rows, values selectable so an address can be copied."""

    def __init__(self, i18n, c: Dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("detailsCard")
        self.setStyleSheet(
            f"#detailsCard {{ background: {c['card_bg']}; border: 1px solid {c['card_stroke']};"
            f" border-radius: 8px; }}")
        box = QVBoxLayout(self)
        box.setContentsMargins(16, 12, 16, 12)
        box.setSpacing(8)
        title = QLabel(_tr(i18n, "CHECK_CONN_DETAILS_TITLE", "Network details"))
        title.setFont(su.font(tokens.TYPE_BODY_STRONG))
        title.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
        box.addWidget(title)
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(4)
        self.values: Dict[str, QLabel] = {}
        self._rows: Dict[str, Tuple[QLabel, QLabel]] = {}
        for i, (field, key, default, _copied) in enumerate(_DETAIL_ROWS):
            name = QLabel(_tr(i18n, key, default))
            name.setFont(su.font(tokens.TYPE_CAPTION))
            name.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
            val = QLabel("")
            val.setFont(su.font(tokens.TYPE_CAPTION))
            val.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
            val.setWordWrap(True)
            val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(name, i, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(val, i, 1)
            self.values[field] = val
            self._rows[field] = (name, val)
        grid.setColumnStretch(1, 1)
        box.addLayout(grid)

    def show_details(self, details) -> None:
        """Fill the rows from a NetworkDetails; a field with nothing to show hides its row."""
        for field, (name, val) in self._rows.items():
            text = _detail_text(details, field)
            su.set_text_in_face(val, text)   # the adapter's driver name can be a localized one
            name.setVisible(bool(text))
            val.setVisible(bool(text))


def _detail_text(details, field: str) -> str:
    value = getattr(details, field, None) if details is not None else None
    if isinstance(value, (tuple, list)):
        return ", ".join(str(v) for v in value if v)
    return str(value or "")


def _copied_detail_text(details, field: str) -> str:
    """``_detail_text`` for the pasted report. The own-address row keeps only PRIVATE addresses: a PC
    connected straight to a modem (no NAT) holds a public IPv4, which identifies the household just
    as an IPv6 one does (review L1). DNS servers stay: a resolver's address says nothing about you."""
    if field != "ipv4":
        return _detail_text(details, field)
    import ipaddress
    keep = []
    for a in (getattr(details, field, None) or ()) if details is not None else ():
        try:
            if ipaddress.ip_address(str(a)).is_private:
                keep.append(str(a))
        except ValueError:
            continue
    return ", ".join(keep)


class ConnectionCheckSheet(QDialog):
    """The modal check sheet. ``gateway_ip`` is the standing probe's router (None = look it up)."""

    def __init__(self, config: Dict[str, Any], i18n, gateway_ip: Optional[str] = None,
                 app_version: str = "", autostart: bool = True, parent=None,
                 gateway_answered: bool = False, offer_settings_link: bool = False,
                 internet_offer=None) -> None:
        super().__init__(parent)
        # D5: with an InternetOffer (open_connection_check, from the main widget) the notice asks INLINE -
        # "Watch the internet all the time" opens a confirm in the sheet, so its figures stay on screen.
        # The Settings trip below stays only for when the latency probe itself is off (the internet
        # ping rides on it, and its switch is in Settings) or no offer can be made at all.
        self._internet_offer = internet_offer
        # D4: the "measure the internet all the time?" notice, offered only when the caller can open
        # Settings (open_connection_check, with the widget's router). Its click closes the sheet and
        # leaves the trip in settings_request; the caller routes once exec() has returned - routing from
        # inside the sheet's own event loop let the Monitor's re-activation bury Settings.
        self._offer_settings_link = bool(offer_settings_link)
        self.settings_request: Optional[Tuple[str, str]] = None
        self._config = config
        self._i18n = i18n
        self._app_version = app_version
        self._gateway_ip = gateway_ip
        # The standing probe has seen this router answer (LatencyProbe.gateway_answered): 0 replies
        # now is a lost connection, not a router that never answers pings.
        self._gateway_answered = bool(gateway_answered)
        self._link: str = LP.LINK_UNKNOWN       # latency_probe.link_state() at the end of the check
        self._include_internet = False          # the one-off tick; never written to config
        self._worker: Optional[CC.ConnectionCheck] = None
        self._echoes: Dict[str, List[Optional[float]]] = {}
        self._stats: Dict[str, CC.HopStats] = {}
        self._state = "idle"                    # idle / running / done / stopped
        self._started_at: Optional[datetime] = None
        self._resolved_gw: Optional[str] = gateway_ip
        self._anchor_host: Optional[str] = None
        self._details = None                    # latency_probe.NetworkDetails of the last check (#214)
        self.logger = logging.getLogger("NetSpeedTray.ConnectionCheck")
        lat = constants.network.latency
        self._total = lat.CHECK_ECHOES

        self.setModal(True)
        # Release the sheet once closed (workers are owned by the registry, not by the sheet).
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        reg = _check_registry()
        if reg is not None:
            reg.add_sheet(self)
        self.setWindowTitle(self._tr("CHECK_CONN_TITLE", "Connection check"))
        self.setStyleSheet(su.monitor_dialog_style())
        self.setMinimumWidth(440)

        c = su.monitor_colors()
        self._c = c
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(14)

        title = QLabel(self._tr("CHECK_CONN_TITLE", "Connection check"))
        title.setFont(su.font(tokens.TYPE_TITLE))
        title.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
        root.addWidget(title)

        self._cards = {
            CC.HOP_GATEWAY: _HopCard(self._tr("CHECK_CONN_ROUTER", "Router"), i18n, c),
            CC.HOP_ANCHOR: _HopCard(self._tr("LATENCY_LABEL", "Internet"), i18n, c),
        }
        root.addWidget(self._cards[CC.HOP_GATEWAY])
        root.addWidget(self._cards[CC.HOP_ANCHOR])
        # Network details (#214) - hidden until the worker has read them (and when it found none).
        self._details_card = _DetailsCard(i18n, c)
        self._details_card.setVisible(False)
        root.addWidget(self._details_card)

        # One plain sentence from the D1 attribution rule, right under the figures it explains.
        self._sentence = QLabel("")
        self._sentence.setFont(su.font(tokens.TYPE_BODY))
        self._sentence.setWordWrap(True)
        self._sentence.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        self._sentence.setVisible(False)
        root.addWidget(self._sentence)

        # The one-off internet tick - offered only while the public probe is off in Settings.
        from netspeedtray.views.monitor import internet_offer as IO
        self._public_on = bool(config.get("latency_public_enabled", False))
        host = str(config.get("latency_public_host", "1.1.1.1") or "1.1.1.1")
        self._tick = QCheckBox()   # the host is the user's (an internationalized name): text in its face
        su.set_text_in_face(self._tick, self._tr(
            "CHECK_CONN_INCLUDE_INTERNET", "Include the internet this time (pings {host})").format(
            host=IO.include_once_target(host)))
        self._tick.setChecked(False)
        self._tick.toggled.connect(self._on_tick)
        # "Check your internet all the time" with a one-click way there. D5: a compact inline confirm
        # (the same confirm as the Overview's tip), so the sheet's figures stay on screen; D4's Settings
        # trip only when the latency probe itself is off (the internet ping rides on it).
        from netspeedtray.utils.components import NoticeLink
        offer = internet_offer
        latency_on = bool(config.get("latency_enabled", True))
        self._inline_offer = offer is not None and latency_on and offer.available()
        if self._inline_offer:
            self._hint = NoticeLink(
                "", self._tr("INTERNET_CHECK_ALWAYS", "Check your internet all the time"),
                self._open_internet_confirm, stacked=True, surface=_sheet_surface)
        else:
            self._hint = NoticeLink(
                self._tr("CHECK_CONN_ALWAYS_NOTICE", "Check your internet all the time?"),
                self._tr("NOTICE_TURN_ON_IN_SETTINGS", "Turn on in Settings"),
                self._open_internet_setting, stacked=True, surface=_sheet_surface)   # narrow sheet: no side-by-side wrap
        # Built empty: its text is set when it opens (a typed host in another script loads its face then).
        self._internet_confirm = IO.InternetCheckConfirm(i18n, framed=True)
        self._internet_confirm.setVisible(False)
        self._internet_confirm.turn_on_clicked.connect(self._internet_turn_on)
        self._internet_confirm.not_now_clicked.connect(self._internet_not_now)
        root.addWidget(self._tick)
        root.addWidget(self._hint)
        root.addWidget(self._internet_confirm)
        self._tick.setVisible(not self._public_on)
        # The Settings trip only where no inline offer applies: a declined offer (Not now) stays gone, and
        # DisableTips hides it like the inline offer (the one-off tick above stays: the user asked).
        settings_trip = (self._offer_settings_link and (offer is None or not latency_on)
                         and not IO.offers_disabled_by_policy())
        self._hint.setVisible(not self._public_on and (self._inline_offer or settings_trip))

        root.addSpacing(2)
        row = QHBoxLayout()
        row.setSpacing(8)
        self._copy_btn = QPushButton(self._tr("STATS_DETAIL_COPY", "Copy figures"))
        self._copy_btn.setStyleSheet(su.monitor_button_style(accent=False))
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.clicked.connect(self._copy)
        self._run_btn = QPushButton(self._tr("CHECK_CONN_AGAIN", "Check again"))
        self._run_btn.setStyleSheet(su.monitor_button_style(accent=True))
        self._run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._run_btn.clicked.connect(self._on_run_clicked)
        row.addWidget(self._copy_btn)
        row.addStretch(1)
        row.addWidget(self._run_btn)
        root.addLayout(row)

        self._reset_view()
        if autostart:
            self.start_check()

    # ------------------------------------------------------------------ run control
    def include_internet(self) -> bool:
        return self._public_on or self._include_internet

    def start_check(self) -> None:
        """(Re)start the check with the hops the settings and the tick allow."""
        self._stop_worker(wait=False)
        self._anchor_host = CC.anchor_host_for_check(self._config, self._include_internet)
        self._echoes = {CC.HOP_GATEWAY: []}
        if self._anchor_host:
            self._echoes[CC.HOP_ANCHOR] = []
        self._stats = {}
        self._link = LP.LINK_UNKNOWN
        self._started_at = datetime.now()
        self._state = "running"
        self._reset_view()
        w = CC.ConnectionCheck(self._gateway_ip, self._anchor_host)
        w.gateway_resolved.connect(self._on_gateway)
        w.details_resolved.connect(self._on_details)
        w.echo_done.connect(self._on_echo)
        w.link_resolved.connect(self._on_link)
        w.check_finished.connect(self._on_finished)
        self._worker = w
        reg = _check_registry()
        if reg is not None:
            reg.track(w)   # outlives the sheet until the thread has ended
        w.start()

    def stop_check(self) -> None:
        if self._state == "running":
            self._stop_worker(wait=False)
            self._state = "stopped"
            self._refresh()

    def _stop_worker(self, wait: bool) -> None:
        w = self._worker
        if w is None:
            return
        self._worker = None
        if sip.isdeleted(w):
            return   # finished and already released by the registry
        for sig, slot in ((w.gateway_resolved, self._on_gateway), (w.details_resolved, self._on_details),
                          (w.echo_done, self._on_echo), (w.link_resolved, self._on_link),
                          (w.check_finished, self._on_finished)):
            try:
                sig.disconnect(slot)
            except Exception:
                pass
        w.stop()   # the registry keeps the thread alive until it has really ended
        if wait:
            w.wait(constants.network.latency.CHECK_STOP_WAIT_MS)

    def _on_run_clicked(self) -> None:
        if self._state == "running":
            self.stop_check()
        else:
            self.start_check()

    def _open_internet_setting(self) -> None:
        """The notice's action: close this (modal) sheet - Settings could not be used behind it - and
        ask for Settings at the internet-check switch (open_connection_check opens it after exec()).
        Only the click opens it; nothing is turned on."""
        if not self._offer_settings_link:
            return
        self.settings_request = ("network", "latency_public_enabled")
        self.reject()

    def _set_run_accent(self, accent: bool) -> None:
        """One accent button per surface: "Check again" steps down while the confirm's Turn on is up."""
        self._run_btn.setStyleSheet(su.monitor_button_style(accent=accent))

    def _open_internet_confirm(self) -> None:
        offer = self._internet_offer
        if offer is None or not offer.available():
            return
        keyboard = self._hint.button().hasFocus()   # the link takes Tab focus only: focused = keyboard
        self._internet_confirm.set_host(offer.host())
        self._internet_confirm.set_ends_offer(offer.ends_offer())
        self._hint.hide()
        self._internet_confirm.show()
        self._set_run_accent(False)
        if keyboard:
            self._internet_confirm.focus_first()

    def _internet_turn_on(self) -> None:
        """Turn on: the check runs all the time now, so the one-off tick goes (the next "Check again"
        includes the internet); the figures on screen stay. The confirm becomes one quiet "is on" line,
        focused for Narrator."""
        offer = self._internet_offer
        if offer is not None and offer.turn_on():
            self._public_on = True
            self._tick.setVisible(False)
            self._internet_confirm.show_done()
            self._internet_confirm.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            self._internet_confirm.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self._internet_confirm.hide()
        self._set_run_accent(True)

    def _internet_not_now(self) -> None:
        if self._internet_offer is not None:
            self._internet_offer.decline()
        self._internet_confirm.hide()
        self._hint.hide()
        self._set_run_accent(True)
        target = self._tick if self._tick.isVisibleTo(self) else self._run_btn
        target.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_tick(self, checked: bool) -> None:
        self._include_internet = bool(checked)
        self.start_check()   # the check always matches the box: unticking stops the public pings now

    # ------------------------------------------------------------------ worker signals
    def _on_gateway(self, ip) -> None:
        self._resolved_gw = ip
        self._refresh()

    def _on_details(self, details) -> None:
        self._details = details
        self._details_card.show_details(details)
        self._details_card.setVisible(details is not None and any(
            _detail_text(details, f) for f, _k, _d, _c in _DETAIL_ROWS))
        self.adjustSize()

    def _on_echo(self, hop: str, index: int, ms) -> None:
        if hop in self._echoes:
            self._echoes[hop].append(None if ms is None else float(ms))
            self._refresh()

    def _on_link(self, link) -> None:
        self._link = str(link)

    def _on_finished(self, stats) -> None:
        self._worker = None   # done; the registry deleteLater()s it once its thread has ended
        self._stats = dict(stats or {})
        self._state = "done"
        self._refresh()

    # ------------------------------------------------------------------ view
    def _hop_stats(self, hop: str) -> Optional[CC.HopStats]:
        if hop in self._stats:
            return self._stats[hop]
        if hop not in self._echoes:
            return None
        echoes = self._echoes[hop]
        return CC.hop_stats([e for e in echoes if e is not None], len(echoes))

    def _reset_view(self) -> None:
        for card in self._cards.values():
            for v in card.values.values():
                v.setText("-")
            card.status.setText("")
            card.note.setVisible(False)
        self._refresh()

    def _refresh(self) -> None:
        c = self._c
        anchor_on = CC.HOP_ANCHOR in self._echoes
        self._cards[CC.HOP_ANCHOR].setVisible(anchor_on)
        su.set_text_in_face(self._cards[CC.HOP_ANCHOR].address, self._anchor_host or "")   # the user's host
        gw_card = self._cards[CC.HOP_GATEWAY]
        gw_card.address.setText(self._resolved_gw or "")
        for hop in self._echoes:
            card = self._cards[hop]
            st = self._hop_stats(hop)
            if st is None:
                continue
            if st.sent:
                for field, _k, _d in _CELLS:
                    card.values[field].setText(self._fmt_cell(field, getattr(st, field)))
            card.status.setText(self._status_html(hop, st))
            silent = (hop == CC.HOP_GATEWAY and self._state == "done" and self._resolved_gw
                      and st.sent and not st.answered)
            card.note.setText(self._tr("CHECK_CONN_ROUTER_SILENT",
                                       "Your router doesn't answer pings - some never do. "
                                       "That alone is not packet loss."))
            card.note.setVisible(bool(silent))
        if self._state == "done" and not self._resolved_gw:
            gw_card.status.setText(
                f"<span style='color:{c['text_secondary']};'>"
                f"{self._tr('CHECK_CONN_NO_ROUTER', 'No router found')}</span>")
        lost = self.lost_reason()
        if lost is not None:
            # A dead link reads as one - never as a router that ignores pings (rc.2 VM session).
            gw_card.status.setText(
                f"<span style='color:{constants.network.latency.VERDICT_COLORS[LP.VERDICT_SLOW]};'>"
                f"{self._tr('LATENCY_NO_CONNECTION', 'No connection')}</span>")
            gw_card.note.setText(self._lost_note(lost))
            gw_card.note.setVisible(True)

        sentence = self._attribution_text()
        self._sentence.setText(sentence)
        self._sentence.setVisible(bool(sentence))
        self._run_btn.setText(self._tr("CHECK_CONN_STOP", "Stop") if self._state == "running"
                              else self._tr("CHECK_CONN_AGAIN", "Check again"))
        self._copy_btn.setEnabled(self._state in ("done", "stopped"))
        self.adjustSize()

    def _status_html(self, hop: str, st: CC.HopStats) -> str:
        sub = self._c["text_secondary"]
        if self._state == "running":
            # An LTR embedding keeps "12 / 20" reading left to right in an RTL (Hebrew) layout, not "20 / 12".
            # Only there: Yu Gothic UI, Malgun Gothic, YaHei/JhengHei UI and Nirmala UI have no glyph for
            # the embedding marks, and Qt searched every installed family for one (Segoe UI, the Hebrew UI
            # face, has them).
            done = len(self._echoes.get(hop, []))
            text = f"{done} / {self._total}"
            if getattr(self._i18n, "is_rtl", False):
                text = f"\u202a{text}\u202c"
            return f"<span style='color:{sub};'>{text}</span>"
        if self._state == "stopped":
            return f"<span style='color:{sub};'>{self._tr('CHECK_CONN_STOPPED', 'Stopped')}</span>"
        if not st.sent:
            return ""
        if st.verdict is None:
            return f"<span style='color:{sub};'>{self._tr('CHECK_CONN_NO_REPLY', 'No reply')}</span>"
        lat = constants.network.latency
        key, default = _VERDICT_KEYS[st.verdict]
        color = lat.VERDICT_COLORS[st.verdict]
        out = f"<span style='color:{color};'>{self._tr(key, default)}</span>"
        loss = self._loss_text(st)
        if loss:
            # Loss is its own word in its own colour: amber for one lost echo, red from two.
            out += (f"<span style='color:{sub};'> · </span>"
                    f"<span style='color:{lat.CHECK_LOSS_COLORS[st.loss_level]};'>{loss}</span>")
        return out

    def _loss_text(self, st: CC.HopStats) -> str:
        """ "5% loss" for an answering hop that lost echoes, else "" (the Lost cell has the count)."""
        if st.loss_level not in (CC.LOSS_LEVEL_SOME, CC.LOSS_LEVEL_HIGH):
            return ""
        pct = self._fmt_cell("loss_pct", st.loss_pct).rstrip("%")
        return self._tr("MONITOR_LATENCY_LOSS_FMT", "{pct}% loss").format(pct=pct)

    def lost_reason(self) -> Optional[str]:
        """CC.LOST_NO_LINK / CC.LOST_ROUTER once a finished check shows a lost connection, else None."""
        if self._state != "done" or CC.HOP_GATEWAY not in self._stats:
            return None
        # The probe's record belongs to the router IT saw. A router this check looked up itself (the
        # probe had none - its answering one had vanished) has proven nothing: an ICMP-silent new
        # router must not read "was answering a moment ago".
        answered = self._gateway_answered and (
            not self._resolved_gw or self._resolved_gw == self._gateway_ip)
        return CC.connection_lost(self._stats[CC.HOP_GATEWAY], bool(self._resolved_gw), self._link,
                                  answered, self._stats.get(CC.HOP_ANCHOR))

    def _lost_note(self, lost: str) -> str:
        if lost == CC.LOST_NO_LINK:
            return self._tr("CHECK_CONN_NO_LINK",
                            "Your network adapter has no connection - check the cable or Wi-Fi.")
        return self._tr("CHECK_CONN_ROUTER_LOST",
                        "Your router was answering a moment ago and now answers nothing - "
                        "the connection to it is lost.")

    def attribution_code(self) -> Optional[str]:
        if self._state != "done" or CC.HOP_GATEWAY not in self._stats:
            return None
        return CC.check_attribution(self._stats[CC.HOP_GATEWAY], self._stats.get(CC.HOP_ANCHOR),
                                    lost=self.lost_reason())

    def _attribution_text(self) -> str:
        code = self.attribution_code()
        if code is None:
            return ""
        key, default = _ATTRIBUTION_KEYS[code]
        return self._tr(key, default)

    # ------------------------------------------------------------------ formatting
    def _num(self, value: float, places: int = 1) -> str:
        s = f"{value:.{places}f}"
        sep = getattr(self._i18n, "DECIMAL_SEPARATOR", ".")
        return s.replace(".", sep) if sep and sep != "." else s

    def _fmt_cell(self, field: str, v) -> str:
        if v is None:
            return "-"
        if field in ("sent", "received", "lost"):
            return str(int(v))
        if field == "loss_pct":
            return f"{v:.0f}%" if abs(v - round(v)) < 0.05 else f"{self._num(v)}%"
        if field == "jitter_ms":
            return f"{self._num(v)} ms" if v < 10 else f"{v:.0f} ms"
        # RTTs: Windows reports whole milliseconds, so a LAN reply often reads 0 - say "<1 ms", as ping does.
        if v < 1:
            return "<1 ms"
        return f"{v:.0f} ms" if abs(v - round(v)) < 0.05 else f"{self._num(v)} ms"

    # ------------------------------------------------------------------ copy
    def copy_text(self) -> str:
        """The paste-able report: local time, app version, both hops' rows, router IP, anchor host."""
        stamp = (self._started_at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        version = f" {self._app_version}" if self._app_version else ""
        lines = [f"NetSpeedTray{version} - {self._tr('CHECK_CONN_TITLE', 'Connection check')} - {stamp}"]
        if self._state == "stopped":
            lines[0] += f" ({self._tr('CHECK_CONN_STOPPED', 'Stopped')})"
        hops = [(CC.HOP_GATEWAY, self._tr("CHECK_CONN_ROUTER", "Router"), self._resolved_gw),
                (CC.HOP_ANCHOR, self._tr("LATENCY_LABEL", "Internet"), self._anchor_host)]
        for hop, name, addr in hops:
            st = self._hop_stats(hop)
            if hop == CC.HOP_ANCHOR and st is None:
                lines.append(f"{name}: {self._tr('CHECK_CONN_NOT_CHECKED', 'not checked')}")
                continue
            lost = self.lost_reason() if hop == CC.HOP_GATEWAY else None
            if hop == CC.HOP_GATEWAY and not addr:
                word = (self._tr("LATENCY_NO_CONNECTION", "No connection") if lost
                        else self._tr("CHECK_CONN_NO_ROUTER", "No router found"))
                lines.append(f"{name}: {word}")
                if lost:
                    lines.append(f"  {self._lost_note(lost)}")
                continue
            head = f"{name} {addr}" if addr else name
            cells = "  ".join(f"{_tr(self._i18n, key, default)}: {self._fmt_cell(field, getattr(st, field))}"
                              for field, key, default in _CELLS)
            verdict = ""
            if self._state == "done" and st is not None and st.sent:
                if lost:
                    verdict = f"  [{self._tr('LATENCY_NO_CONNECTION', 'No connection')}]"
                elif st.verdict is None:
                    verdict = f"  [{self._tr('CHECK_CONN_NO_REPLY', 'No reply')}]"
                else:
                    k, d = _VERDICT_KEYS[st.verdict]
                    loss = self._loss_text(st)
                    verdict = f"  [{self._tr(k, d)}{', ' + loss if loss else ''}]"
            lines.append(f"{head}{verdict}\n  {cells}")
            if lost:
                lines.append(f"  {self._lost_note(lost)}")
        details = [f"{_tr(self._i18n, key, default)}: {_copied_detail_text(self._details, field)}"
                   for field, key, default, copied in _DETAIL_ROWS
                   if copied and _copied_detail_text(self._details, field)]
        if details:
            lines.append("  ".join(details))
        sentence = self._attribution_text()
        if sentence:
            lines.append(sentence)
        return "\n".join(lines)

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.copy_text())

    # ------------------------------------------------------------------ lifecycle
    def done(self, result: int) -> None:  # noqa: D401 (Qt override: accept/reject/close all land here)
        self._stop_worker(wait=True)   # any earlier (restarted) worker is already stopped; the
        super().done(result)           # registry holds it until its one in-flight echo returns

    def _tr(self, key: str, default: str) -> str:
        return _tr(self._i18n, key, default)


def make_check_button(i18n) -> QToolButton:
    """The "Check connection" action, styled like the Overview header's Export action - the same
    control on the network hero and in the Network tab header."""
    c = su.monitor_colors()   # a Monitor-tab control (network hero, Network header)
    btn = QToolButton()
    btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    # Fluent "Globe" - the right-click menu's and the running panel's Check connection glyph (U2).
    btn.setIcon(su.fluent_icon(tokens.GLYPH_GLOBE, 16, c['text_secondary']))
    btn.setText(_tr(i18n, "CHECK_CONN_ACTION", "Check connection"))
    btn.setToolTip(_tr(i18n, "CHECK_CONN_ACTION_TIP",
                       "Ping your router 20 times (and the internet, if you choose) and show what came back"))
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    r = tokens.RADIUS_CONTROL
    btn.setStyleSheet(
        f"QToolButton {{ background: transparent; color: {c['text_secondary']};"
        f" border: 1px solid {c['card_stroke']}; border-radius: {r}px; padding: 4px 12px; }}"
        f" QToolButton:hover {{ color: {c['text_primary']}; border-color: {c['accent']}; }}"
        f" QToolButton:focus {{ border-color: {c['accent']}; }}")
    return btn


def make_history_button(i18n) -> QToolButton:
    """The Network tab's "Connection history" button (2.3 C5): the Check connection button's look,
    icon only (Fluent "History"), named in its tooltip and accessible name."""
    c = su.monitor_colors()
    btn = QToolButton()
    btn.setObjectName("connectionHistoryButton")
    btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
    btn.setIcon(su.fluent_icon(tokens.GLYPH_HISTORY, 16, c['text_secondary']))
    name = _tr(i18n, "CONN_HISTORY_TITLE", "Connection history")
    btn.setText(name)
    btn.setToolTip(name)
    btn.setAccessibleName(name)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    r = tokens.RADIUS_CONTROL
    btn.setStyleSheet(
        f"QToolButton {{ background: transparent; color: {c['text_secondary']};"
        f" border: 1px solid {c['card_stroke']}; border-radius: {r}px; padding: 4px 8px; }}"
        f" QToolButton:hover {{ color: {c['text_primary']}; border-color: {c['accent']}; }}"
        f" QToolButton:focus {{ border-color: {c['accent']}; }}")
    return btn


def _sheet_surface() -> str:
    """The Check connection sheet's background (dialog_style's QDialog colour) - NoticeLink measures its
    link contrast against it."""
    c = su.monitor_colors()
    if c["high_contrast"]:
        return c["card_bg"]   # monitor_dialog_style's QDialog background in a contrast theme
    return tokens.DIALOG_SIDEBAR_BG_DARK if su.is_dark_mode() else tokens.DIALOG_SIDEBAR_BG_LIGHT


def open_connection_check(main_widget, config: Dict[str, Any], i18n, parent=None) -> None:
    """Open the sheet modally - the one entry point the Overview hero and the Network header share.
    The router address comes from the standing probe when it has one (no second WMI lookup)."""
    probe = getattr(main_widget, "latency_probe", None)
    gateway = getattr(probe, "gateway", None) if probe is not None else None
    answered = getattr(probe, "gateway_answered", False) is True if probe is not None else False
    try:
        from netspeedtray import __version__
    except Exception:
        __version__ = ""
    try:
        router = getattr(main_widget, "open_settings", None)
        router = router if callable(router) else None
        from netspeedtray.views.monitor.internet_offer import offer_for
        sheet = ConnectionCheckSheet(config, i18n, gateway_ip=gateway, app_version=__version__,
                                     parent=parent, gateway_answered=answered,
                                     offer_settings_link=router is not None,
                                     internet_offer=offer_for(main_widget, config))
        sheet.exec()
        # After the modal loop has ended and the sheet is gone: Settings opens on top (D4).
        request = getattr(sheet, "settings_request", None)   # a Python attribute: safe after close
    except Exception as e:
        logging.getLogger("NetSpeedTray.ConnectionCheck").error(
            "Could not open the connection check: %s", e, exc_info=True)
        return
    if request and router is not None:
        router(*request)
