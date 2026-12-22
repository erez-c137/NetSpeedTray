"""
ConnectionHistorySheet - "Connection history" (2.3 C5, design-signature §4): when the connection
dropped, for how long, and where - router, internet, Windows' own check or the adapter - with a plain
text to paste into a support ticket.

Opened from the Overview's connection-health line, a drop notification's "Show history" (it selects
that outage), the widget's hover card / double-click while a problem shows, and the Network tab's
"Connection history" button. A modal sheet in the Monitor's sheet pattern (StatsDetailSheet,
UsageHistorySheet): one read on a reader thread into ONE immutable ``ConnectionHistory``
(core/connection_history.py); a reply for a range the user has already left is dropped.

Top to bottom:
1. **Summary** - the Overview's own drop count for the range (the same ``window_outages`` call), or the
   calm empty / edge sentence (design §4.3).
2. **Chart** (QPainter) - one strip per lane with data: Router, Internet, Windows' check, Adapter.
   Measured-and-answering is a thin neutral line (never green); a drop a solid block; Windows' verdict
   a hollow block ("about" - it lags); time nobody checked and time NetSpeedTray wasn't running two
   neutral hatches - never drawn as healthy. Below: the average ping per bin and packet loss as each
   bin's PEAK. Drawn by Qt, not matplotlib: no first-open import cost on the 1 s budget, the system
   colors in High Contrast, and Bengali shaped like the rest of the sheet.
3. **List** - the accessible form: one focusable row per entry, newest first; Copy puts a plain text on
   the clipboard that says what was measured and the time zone, and names no address but the internet
   test server the user chose.
"""
from __future__ import annotations

import logging
import time
import weakref
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6 import sip
from PyQt6.QtCore import QObject, QPointF, QRectF, Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QBrush, QColor, QFontMetrics, QPainter, QPainterPath, QPen, QTextOption
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QToolTip, QVBoxLayout, QWidget,
)

from netspeedtray import constants
from netspeedtray.constants.styles import styles as tokens
from netspeedtray.core import connection_history as CH
from netspeedtray.utils import styles as su
from netspeedtray.utils.components import Win11Segmented
from netspeedtray.utils.helpers import clock_label, drop_time_label, format_outage_duration, tr as _tr
from netspeedtray.views.monitor.graph_host import bind_reader_thread, stop_reader_thread

_LRE, _PDF, _RLM = "‪", "‬", "‏"
_SEP = " · "


def _a11y(text: str) -> str:
    """``text`` for an accessible name: without the RLM / LRE / PDF marks the RTL layout adds."""
    return su.bidi_plain(str(text)).replace(_LRE, "").replace(_PDF, "")


def _sep(i18n) -> str:
    """The row separator. In an RTL UI it carries an RLM: between two LTR pieces ("Wi-Fi", "5m") a bare
    " · " resolves LTR and the two read in the wrong order."""
    return f" {_RLM}·{_RLM} " if _rtl(i18n) else _SEP

# Range key -> (i18n key of the segment / the {range} phrase, English fallback).
_RANGE_TEXT = {
    "TIMELINE_24_HOURS": ("CONN_HISTORY_RANGE_DAY", "24 hours"),
    "TIMELINE_WEEK": ("CONN_HISTORY_RANGE_WEEK", "7 days"),
    "TIMELINE_MONTH": ("CONN_HISTORY_RANGE_MONTH", "30 days"),
    "TIMELINE_ALL": ("TIMELINE_ALL", "All"),
}


# ------------------------------------------------------------------------------------- text (pure)

def _rtl(i18n) -> bool:
    return bool(getattr(i18n, "is_rtl", False))


def _ltr(text: str, i18n) -> str:
    """One left-to-right run inside a right-to-left line (LRE ... PDF, the internet_offer.py pattern -
    never FSI/PDI, which Segoe UI Variable lacks): a clock range "14:02 – 14:06" must not reverse."""
    return f"{_LRE}{text}{_PDF}" if _rtl(i18n) and text else text


def _line(text: str, i18n) -> str:
    """A whole line for an RTL UI: RLM first, so a line that starts with a Latin word or a digit is still
    laid out right to left (conn_state_ui's rule)."""
    return f"{_RLM}{text}" if _rtl(i18n) and text and not text.startswith(_RLM) else text


def _lang(i18n) -> Optional[str]:
    return getattr(i18n, "language", None)


def range_text(key: str, i18n) -> str:
    """A segment's label: the sheet's own range words, or - for the temporary segment an opener's
    period adds (30 minutes, Session, ...) - the Monitor's own label for that period."""
    if key not in _RANGE_TEXT and key in constants.data.history_period.PERIOD_MAP.values():
        return _tr(i18n, key, key)
    k, default = _RANGE_TEXT.get(key, _RANGE_TEXT[constants.network.history.DEFAULT_RANGE])
    return _tr(i18n, k, default)


def when_text(start: float, until: float, ongoing: bool, i18n, now: datetime) -> str:
    """"12/7 14:02 – 14:06" (the clock alone today), "since 14:02" while ongoing - the Monitor's and the
    notifications' own time formats (helpers.drop_time_label / clock_label)."""
    lang = _lang(i18n)
    a = datetime.fromtimestamp(start)
    first = drop_time_label(a, now, lang)
    if ongoing:
        return _tr(i18n, "CONN_STATE_SINCE", "since {time}").format(time=_ltr(first, i18n))
    b = datetime.fromtimestamp(until)
    second = clock_label(b, lang) if b.date() == a.date() else drop_time_label(b, now, lang)
    return _ltr(f"{first} – {second}", i18n)


def hops_text(hops, i18n) -> str:
    router = _tr(i18n, "CHECK_CONN_ROUTER", "Router")
    internet = _tr(i18n, "LATENCY_LABEL", "Internet")
    if CH.LANE_ROUTER in hops and CH.LANE_INTERNET in hops:
        return _tr(i18n, "CONN_HISTORY_BOTH", "Router and internet")
    return internet if CH.LANE_INTERNET in hops else router


def _duration(seconds: float, i18n) -> str:
    """The notifications' own rule (helpers.format_outage_duration): one outage, one length."""
    return _ltr(format_outage_duration(seconds, i18n), i18n)


def row_text(e: CH.Entry, i18n, now: datetime) -> str:
    """One list row - also the copied line. "12/7 14:02 – 14:06 · Router · 4m"; "Windows reported no
    internet, about 14:02 – 14:09"; "... · Adapter disconnected · Wi-Fi · 5m"; "since 14:02 · ongoing"."""
    when = when_text(e.start, e.until, e.ongoing, i18n, now)
    ongoing = _tr(i18n, "CONN_HISTORY_ONGOING", "ongoing")
    if e.kind in (CH.KIND_WINDOWS, CH.KIND_WINDOWS_LIMITED):
        key, default = (("CONN_HISTORY_ROW_WINDOWS", "Windows reported no internet, about {time}")
                        if e.kind == CH.KIND_WINDOWS else
                        ("CONN_HISTORY_ROW_WINDOWS_LIMITED", "Windows reported limited internet, about {time}"))
        text = _tr(i18n, key, default).format(time=when)
        return _line(text + (_sep(i18n) + ongoing if e.ongoing else ""), i18n)
    parts = [when]
    if e.kind == CH.KIND_ADAPTER:
        parts.append(_tr(i18n, "CONN_HISTORY_ADAPTER_DOWN", "Adapter disconnected"))
        if e.name:
            parts.append(_ltr(e.name, i18n) if e.name.isascii() else e.name)
    else:
        parts.append(hops_text(e.hops, i18n))
    parts.append(ongoing if e.ongoing else _duration(e.down_seconds, i18n))
    if e.kind == CH.KIND_DROP and e.drops > 1:
        # One outage (as the notification reported it) that the summary's hop counts as several
        # drops: "· 2 drops", the Overview's own words, so the rows add up to the summary's count.
        parts.append(f"{e.drops} {_tr(i18n, 'CONN_HEALTH_DROPS', 'drops')}")
    return _line(_sep(i18n).join(parts), i18n)


def summary_text(h: CH.ConnectionHistory, range_key: str, i18n, now: datetime) -> str:
    """The sheet's first line: the Overview's drop count for the range, or the calm sentence that
    says why there is none (design §4.3)."""
    if h.pending_upgrade:
        return _line(_tr(i18n, "CONN_HISTORY_PENDING_UPGRADE",
                         "Connection history will appear once NetSpeedTray finishes upgrading your history."), i18n)
    if not h.ok:
        return _line(_tr(i18n, "CONN_HISTORY_UNAVAILABLE",
                         "Connection history can't be read right now. Try again in a moment."), i18n)
    if not h.latency_enabled:
        return _line(_tr(i18n, "CONN_HISTORY_CHECKS_OFF", "Connection checks are off."), i18n)
    s = h.summary
    hop = (_tr(i18n, "LATENCY_LABEL", "Internet") if h.public_enabled
           else _tr(i18n, "CHECK_CONN_ROUTER", "Router"))
    if s.count > 0:
        last = drop_time_label(s.last_start, now, _lang(i18n)) if s.last_start is not None else ""
        if s.count == 1:
            tmpl = _tr(i18n, "CONN_HISTORY_SUMMARY_ONE", "{hop}: 1 drop, {duration} down · last {time}")
        else:
            tmpl = _tr(i18n, "CONN_HISTORY_SUMMARY", "{hop}: {count} drops, {duration} down in total · last {time}")
        return _line(tmpl.format(hop=hop, count=s.count, duration=_duration(s.total_down_seconds, i18n),
                                 time=_ltr(last, i18n)), i18n)
    if not s.rows and not h.has_data:
        return _line(_tr(i18n, "CONN_HISTORY_FRESH",
                         "Nothing recorded yet. Drops will appear here as they happen."), i18n)
    # "No drops" only for what the counted hop covered - the Overview's words for the rest: "checking…"
    # while it has no rows in the range, "steady since {time}" when it started well inside it.
    if not s.rows:
        return _line(f"{hop}: " + _tr(i18n, "CONN_HEALTH_CHECKING", "checking…"), i18n)
    since = s.covered_from()
    if since is not None:
        word = _tr(i18n, "CONN_HEALTH_STEADY_SINCE", "steady since {time}").format(
            time=_ltr(drop_time_label(since, now, _lang(i18n)), i18n))
        return _line(f"{hop}: {word}", i18n)
    # An opener's own period (Session, 4 hours, ...) has no "in the last {range}" phrase: the segment
    # beside the line names it, so it reads as "All" does.
    every = range_key == "TIMELINE_ALL" or range_key not in _RANGE_TEXT
    rng = range_text(range_key, i18n)
    if not h.public_enabled and h.internet_checked:
        # The internet WAS checked in this range (turned off since): never "aren't checked".
        return _line(f"{hop}: " + _tr(i18n, "CONN_HEALTH_STEADY", "steady"), i18n)
    if h.public_enabled:
        text = (_tr(i18n, "CONN_HISTORY_EMPTY_ALL", "No drops recorded.") if every else
                _tr(i18n, "CONN_HISTORY_EMPTY", "No drops in the last {range}.").format(range=rng))
    else:
        text = (_tr(i18n, "CONN_HISTORY_EMPTY_ROUTER_ONLY_ALL",
                    "No router drops recorded. Internet-side outages aren't checked.") if every else
                _tr(i18n, "CONN_HISTORY_EMPTY_ROUTER_ONLY",
                    "No router drops in the last {range}. Internet-side outages aren't checked.").format(range=rng))
    return _line(text, i18n)


def notes_text(h: CH.ConnectionHistory, i18n) -> List[str]:
    """The quiet notes under the summary: the router never answers ping; the range reaches past the
    minute tier."""
    out = []
    if h.ok and h.router_silent:
        out.append(_line(_tr(i18n, "CONN_HISTORY_ROUTER_SILENT",
                             "Your router doesn't answer pings, so router drops can't be checked."), i18n))
    if h.ok and h.reach_before is not None:
        out.append(_line(_tr(i18n, "CONN_HISTORY_REACH",
                             "Before {date}, only drops recorded by version 2.2.3 or later are shown.").format(
            date=_ltr(_date_label(h.reach_before, i18n), i18n)), i18n))
    return out


def _date_label(d: datetime, i18n) -> str:
    """The locale's numeric short date WITH the year, Western digits (as every date in the app)."""
    try:
        from PyQt6.QtCore import QDate, QLocale
        fmt = QLocale(str(_lang(i18n) or "en_US")).dateFormat(QLocale.FormatType.ShortFormat)
        if "MMM" in fmt:
            fmt = fmt.replace("MMMM", "M").replace("MMM", "M")
        if "yyyy" not in fmt:
            fmt = fmt.replace("yy", "yyyy")
        return QLocale.c().toString(QDate(d.year, d.month, d.day), fmt)
    except Exception:
        return d.strftime("%Y-%m-%d")


def _short_day(d: datetime, i18n) -> str:
    """The axis' day label: drop_time_label's date part (no year, Western digits)."""
    midnight = d.replace(hour=0, minute=0, second=0, microsecond=0)
    full = drop_time_label(midnight, datetime(1970, 1, 2), _lang(i18n))
    hm = clock_label(midnight, _lang(i18n))   # "12:00 AM" is two words: strip the whole clock
    return full[:-len(hm)].strip() if hm and full.endswith(hm) else full.split(" ", 1)[0]


def _tz_text(now: datetime) -> str:
    off = now.astimezone().utcoffset()
    mins = int(off.total_seconds() // 60) if off is not None else 0
    sign = "+" if mins >= 0 else "-"
    return f"UTC{sign}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"


def range_offsets(h: CH.ConnectionHistory) -> List[str]:
    """The UTC offsets the range's local times carry, in order (one, unless the range crosses a
    daylight-saving change: then a row's offset is the one at its own start)."""
    out: List[str] = []
    for t in [h.start] + sorted(e.start for e in h.entries) + [h.end]:
        tz = _tz_text(datetime.fromtimestamp(t))
        if tz not in out:
            out.append(tz)
    return out


def copy_text(h: CH.ConnectionHistory, range_key: str, i18n, now: datetime) -> str:
    """The Copy text: a header that says what was measured, the range and the local time zone, the
    summary, then every row. No address but the internet test server the user chose."""
    lang = _lang(i18n)
    a, b = datetime.fromtimestamp(h.start), datetime.fromtimestamp(h.end)
    rng = _ltr(f"{_date_label(a, i18n)} {clock_label(a, lang)} – {_date_label(b, i18n)} {clock_label(b, lang)}",
               i18n)
    offsets = range_offsets(h)
    tz = _ltr(" / ".join(offsets), i18n)
    if h.public_enabled or h.internet_checked:
        head = _tr(i18n, "CONN_HISTORY_COPY_HEADER",
                   "NetSpeedTray connection history, {range}. Router = pings to your router; Internet = pings "
                   "to {host}. Times are local ({tz}).").format(range=rng, host=_ltr(h.host, i18n), tz=tz)
    else:
        head = _tr(i18n, "CONN_HISTORY_COPY_HEADER_ROUTER",
                   "NetSpeedTray connection history, {range}. Router = pings to your router; internet-side "
                   "outages weren't checked. Times are local ({tz}).").format(range=rng, tz=tz)
    lines = [_line(head, i18n)]
    if any(e.kind in (CH.KIND_WINDOWS, CH.KIND_WINDOWS_LIMITED) for e in h.entries):
        lines.append(_line(_tr(i18n, "CONN_HISTORY_COPY_WINDOWS",
                               "Windows = Windows' own internet check; its times are approximate."), i18n))
    lines.append(summary_text(h, range_key, i18n, now))
    lines.extend(notes_text(h, i18n))
    if len(offsets) > 1:
        # Across a daylight-saving change one offset in the header cannot place every row: each row
        # names its own (an hour repeats in the fall).
        lines.extend(row_text(e, i18n, now) + " " + _ltr(f"({_tz_text(datetime.fromtimestamp(e.start))})", i18n)
                     for e in h.entries)
    else:
        lines.extend(row_text(e, i18n, now) for e in h.entries)
    return "\n".join(lines)


# ------------------------------------------------------------------------------------ colors

def chart_palette() -> Dict[str, QColor]:
    """The chart's colors for the current theme - the system's own in High Contrast."""
    from netspeedtray.utils.taskbar_appearance import read_high_contrast_ui_colors
    k = constants.ui.conn_history
    hc = read_high_contrast_ui_colors()
    if hc:
        text, back, hi = QColor(hc["text"]), QColor(hc["background"]), QColor(hc["highlight"])
        return {"hc": True, "text": text, "secondary": text, "background": back, "drop": hi, "windows": text,
                "adapter": text, "hatch": text, "line": text, "router": text, "internet": hi,
                "selected": hi, "grid": text}
    dark = su.is_dark_mode()
    i = 0 if dark else 1
    c = su.semantic_colors()
    sec = QColor(c["text_secondary"])
    hatch = QColor(sec)
    hatch.setAlpha(k.HATCH_ALPHA)
    line = QColor(sec)
    line.setAlpha(150)
    grid = QColor(c["card_stroke"])
    return {"hc": False, "text": QColor(c["text_primary"]), "secondary": sec,
            "background": QColor(tokens.DIALOG_SIDEBAR_BG_DARK if dark else tokens.DIALOG_SIDEBAR_BG_LIGHT),
            "drop": QColor(k.DROP_COLORS[i]), "windows": QColor(k.WINDOWS_COLORS[i]), "adapter": sec,
            "hatch": hatch, "line": line, "router": QColor(k.ROUTER_LINE_COLORS[i]),
            "internet": QColor(k.INTERNET_LINE_COLORS[i]), "selected": QColor(c["text_primary"]), "grid": grid}


# ------------------------------------------------------------------------------------- the chart

class HistoryChart(QWidget):
    """Lanes + the ping / loss graph + a legend in words. Pointer only: the list below is the keyboard
    and screen-reader form (a click on a block selects its row)."""

    entry_clicked = pyqtSignal(int)

    def __init__(self, i18n, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._i18n = i18n
        self._h: Optional[CH.ConnectionHistory] = None
        self._selected: Optional[int] = None
        self._pal = chart_palette()
        self._hits: List[Tuple[QRectF, int]] = []
        self._lane_rects: Dict[str, QRectF] = {}   # where each lane strip was last painted (tests)
        self._block_rows: Dict[Tuple[str, float, str], Optional[int]] = {}   # per set_history
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setAccessibleName(_a11y(self._tr("CONN_HISTORY_TITLE", "Connection history")))
        self.setAccessibleDescription(_a11y(self._tr(
            "CONN_HISTORY_CHART_A11Y",
            "A timeline of your router, internet, Windows' check and adapter. The list below has every entry.")))
        self._font = su.font(tokens.TYPE_CAPTION)
        self.setMinimumHeight(self._layout_height(600))

    def _tr(self, key: str, default: str) -> str:
        # Every painted label is a whole line: RLM-led in an RTL UI ("NetSpeedTray לא פעל" stays RTL).
        return _line(_tr(self._i18n, key, default), self._i18n)

    def set_history(self, h: Optional[CH.ConnectionHistory], selected: Optional[int] = None) -> None:
        self._h = h
        self._selected = selected
        # Each block's list row, once per history (not per paint: blocks x entries on every repaint).
        self._block_rows = ({(ln.key, a, kind): self._entry_index(ln.key, a, kind)
                             for ln in h.lanes for a, _b, kind in ln.blocks} if h is not None else {})
        self._pal = chart_palette()
        self.setMinimumHeight(self._layout_height(max(self.width(), 300)))
        self.update()

    def set_selected(self, index: Optional[int]) -> None:
        self._selected = index
        self.update()

    # --- geometry ---------------------------------------------------------------------------
    def _lane_keys(self) -> List[str]:
        return [ln.key for ln in self._h.lanes] if self._h is not None else []

    def _caption_h(self) -> int:
        return QFontMetrics(self._font).height()

    def _legend_items(self) -> List[Tuple[str, str]]:
        h = self._h
        items = [("connected", self._tr("CONN_HISTORY_CONNECTED", "Connected")),
                 ("drop", self._tr("CONN_HISTORY_DROPPED", "Dropped")),
                 ("unchecked", self._tr("CONN_HISTORY_NOT_CHECKED", "Not checked")),
                 ("off", self._tr("CONN_HISTORY_APP_OFF", "NetSpeedTray wasn't running"))]
        if h is not None and h.lane(CH.LANE_WINDOWS) is not None:
            items.append(("windows", self._tr("CONN_HISTORY_WINDOWS_LEGEND", "Windows reported no internet")))
        if h is not None and h.lane(CH.LANE_ADAPTER) is not None and h.lane(CH.LANE_ADAPTER).blocks:
            items.append(("adapter", self._tr("CONN_HISTORY_ADAPTER_DOWN", "Adapter disconnected")))
        if h is not None:
            hops = {s.hop for s in h.series if s.rtt}
            if CH.LANE_ROUTER in hops:
                items.append(("router", self._tr("CHECK_CONN_ROUTER", "Router") + " (ms)"))
            if CH.LANE_INTERNET in hops:
                items.append(("internet", self._tr("LATENCY_LABEL", "Internet") + " (ms)"))
            if any(pk > 0 for s in h.series for _t, pk in s.loss):
                items.append(("loss", self._tr("CONN_HISTORY_GRAPH_LOSS", "Packet loss (worst moment)")))
        return items

    def _legend_rows(self, width: int) -> List[List[Tuple[str, str, int]]]:
        k = constants.ui.conn_history
        fm = QFontMetrics(self._font)
        rows: List[List[Tuple[str, str, int]]] = [[]]
        x = 0
        for kind, text in self._legend_items():
            w = k.LEGEND_SWATCH_PX + 6 + fm.horizontalAdvance(text) + k.LEGEND_GAP
            if rows[-1] and x + w > width:
                rows.append([])
                x = 0
            rows[-1].append((kind, text, w))
            x += w
        return rows

    def _graph_on(self) -> bool:
        return self._h is not None and any(s.rtt or s.loss for s in self._h.series)

    def _layout_height(self, width: int) -> int:
        k = constants.ui.conn_history
        n = len(self._lane_keys())
        lanes = n * (self._caption_h() + k.LANE_CAPTION_GAP + k.LANE_HEIGHT) + max(0, n - 1) * k.LANE_GAP
        graph = (k.GRAPH_TOP_GAP + k.GRAPH_HEIGHT) if self._graph_on() else 0
        legend = len(self._legend_rows(width)) * (self._caption_h() + 4)
        return lanes + graph + k.AXIS_HEIGHT + k.LEGEND_GAP + legend + 4

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        want = self._layout_height(event.size().width())
        if want != self.minimumHeight():
            self.setMinimumHeight(want)

    def _x_bounds(self) -> Tuple[float, float]:
        fm = QFontMetrics(self._font)
        left = fm.horizontalAdvance("8888") + 8 if self._graph_on() else 2
        return float(left), float(self.width() - 6)

    # --- painting ---------------------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setFont(self._font)
            self._hits = []
            if self._h is None or self._h.end <= self._h.start:
                return
            self._paint(p)
        finally:
            p.end()

    def _x(self, t: float) -> float:
        h = self._h
        x0, x1 = self._x_bounds()
        return x0 + (min(max(t, h.start), h.end) - h.start) / (h.end - h.start) * (x1 - x0)

    def _span_rect(self, a: float, b: float, top: float, height: float, min_px: float = 0.0) -> QRectF:
        xa, xb = self._x(a), self._x(b)
        if xb - xa < min_px:
            mid = (xa + xb) / 2
            xa, xb = mid - min_px / 2, mid + min_px / 2
        return QRectF(xa, top, max(0.5, xb - xa), height)

    def _hatch(self, p: QPainter, rect: QRectF, dense: bool) -> None:
        """Neutral hatch: single diagonals = not checked; crossed = NetSpeedTray wasn't running."""
        k = constants.ui.conn_history
        p.save()
        p.setClipRect(rect)
        pen = QPen(self._pal["hatch"], 1.0)
        p.setPen(pen)
        step = k.HATCH_STEP_PX
        top, bottom = rect.top(), rect.bottom()
        hgt = bottom - top
        x = rect.left() - hgt
        while x < rect.right() + hgt:
            p.drawLine(QPointF(x, bottom), QPointF(x + hgt, top))
            if dense:
                p.drawLine(QPointF(x, top), QPointF(x + hgt, bottom))
            x += step
        p.restore()

    def _paint(self, p: QPainter) -> None:
        h, pal = self._h, self._pal
        k = constants.ui.conn_history
        x0, x1 = self._x_bounds()
        cap = self._caption_h()
        rtl = _rtl(self._i18n)
        y = 0.0
        off = list(h.app_off)
        unknown = [(h.start, h.unknown_before)] if h.unknown_before else []
        entries = list(h.entries)
        sel = entries[self._selected] if self._selected is not None and 0 <= self._selected < len(entries) else None
        names = {CH.LANE_ROUTER: self._tr("CHECK_CONN_ROUTER", "Router"),
                 CH.LANE_INTERNET: self._tr("LATENCY_LABEL", "Internet"),
                 CH.LANE_WINDOWS: self._tr("CONN_HISTORY_LANE_WINDOWS", "Windows' check"),
                 CH.LANE_ADAPTER: self._tr("CONN_HISTORY_LANE_ADAPTER", "Adapter")}
        for lane in h.lanes:
            p.setPen(pal["text"])
            cap_rect = QRectF(x0, y, x1 - x0, cap)
            self._text(p, cap_rect, (Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft)
                       | Qt.AlignmentFlag.AlignVCenter, names.get(lane.key, lane.key))
            top = y + cap + k.LANE_CAPTION_GAP
            strip = QRectF(x0, top, x1 - x0, k.LANE_HEIGHT)
            self._lane_rects[lane.key] = strip
            # 1. Unmeasured time: never healthy. App off (crossed) wins over "not checked" (single).
            if lane.measured is not None:
                gaps = CH._complement(list(lane.measured), h.start, h.end)
                offs = CH._intersect(gaps, off)
                for a, b in CH._complement(offs, h.start, h.end):
                    for ga, gb in CH._intersect([(a, b)], gaps):
                        self._hatch(p, self._span_rect(ga, gb, top, k.LANE_HEIGHT), dense=False)
                for a, b in offs:
                    self._hatch(p, self._span_rect(a, b, top, k.LANE_HEIGHT), dense=True)
                # 2. Measured: a thin neutral line.
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(pal["line"])
                mid = top + k.LANE_HEIGHT / 2 - k.CONNECTED_LINE_PX / 2
                for a, b in lane.measured:
                    p.drawRect(self._span_rect(a, b, mid, k.CONNECTED_LINE_PX))
            else:
                for a, b in off:
                    self._hatch(p, self._span_rect(a, b, top, k.LANE_HEIGHT), dense=True)
                p.setPen(QPen(pal["grid"], 1.0, Qt.PenStyle.DotLine))
                p.drawLine(QPointF(x0, top + k.LANE_HEIGHT / 2), QPointF(x1, top + k.LANE_HEIGHT / 2))
            # 3. Blocks.
            for a, b, kind in lane.blocks:
                r = self._span_rect(a, b, top, k.LANE_HEIGHT, k.MIN_BLOCK_PX)
                if kind in (CH.KIND_WINDOWS, CH.KIND_WINDOWS_LIMITED):
                    fill = QColor(pal["windows"])
                    fill.setAlpha(255 if pal["hc"] else 70)
                    p.setBrush(QBrush(fill, Qt.BrushStyle.SolidPattern if not pal["hc"] else Qt.BrushStyle.NoBrush))
                    p.setPen(QPen(pal["windows"], 1.5))
                    p.drawRect(r.adjusted(0.75, 0.75, -0.75, -0.75))
                else:
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(pal["adapter"] if kind == CH.KIND_ADAPTER else pal["drop"])
                    p.drawRoundedRect(r, 2, 2)
                idx = self._block_rows.get((lane.key, a, kind))
                if idx is not None:
                    self._hits.append((r.adjusted(-3, -3, 3, 3), idx))
                if sel is not None and idx is not None and idx == self._selected:
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.setPen(QPen(pal["selected"], k.SELECTED_OUTLINE_PX))
                    p.drawRoundedRect(r.adjusted(-2, -2, 2, 2), 3, 3)
            y = top + k.LANE_HEIGHT + k.LANE_GAP
        y -= k.LANE_GAP
        if self._graph_on():
            y = self._paint_graph(p, y + k.GRAPH_TOP_GAP, sel)
        self._paint_axis(p, y)
        self._paint_legend(p, y + k.AXIS_HEIGHT + k.LEGEND_GAP)

    def _entry_index(self, lane: str, start: float, kind: str) -> Optional[int]:
        """The list row a block belongs to: the entry with that kind (and, for a drop, that hop)
        starting closest to the block (a hop's own run can start a cycle after the merged outage)."""
        best, dist = None, None
        for i, e in enumerate(self._h.entries):
            if e.kind != kind:
                continue
            if kind == CH.KIND_DROP and lane not in e.hops:
                continue
            if not (e.start - 1 <= start <= e.until + 1):
                continue
            d = abs(e.start - start)
            if dist is None or d < dist:
                best, dist = i, d
        return best

    def _nice_max(self, v: float) -> float:
        for step in (5, 10, 20, 30, 50, 100, 150, 200, 300, 500, 1000, 2000, 5000):
            if v <= step:
                return float(step)
        return float(int(v) + 1)

    def _paint_graph(self, p: QPainter, top: float, sel) -> float:
        h, pal = self._h, self._pal
        k = constants.ui.conn_history
        x0, x1 = self._x_bounds()
        gh = float(k.GRAPH_HEIGHT)
        bottom = top + gh
        frame = QRectF(x0, top, x1 - x0, gh)
        # Unmeasured by every hop: hatched, never a flat healthy line.
        measured = []
        for key in (CH.LANE_ROUTER, CH.LANE_INTERNET):
            ln = h.lane(key)
            if ln is not None and ln.measured:
                measured.extend(ln.measured)
        if any((h.lane(k_) is not None and h.lane(k_).measured is not None)
               for k_ in (CH.LANE_ROUTER, CH.LANE_INTERNET)):
            gaps = CH._complement(CH._union(measured), h.start, h.end)
            offs = CH._intersect(gaps, list(h.app_off))
            for a, b in CH._complement(offs, h.start, h.end):
                for ga, gb in CH._intersect([(a, b)], gaps):
                    self._hatch(p, self._span_rect(ga, gb, top, gh), dense=False)
            for a, b in offs:
                self._hatch(p, self._span_rect(a, b, top, gh), dense=True)
        # Drop bands.
        band = QColor(pal["drop"])
        band.setAlpha(110 if pal["hc"] else k.DROP_BAND_ALPHA)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(band)
        for e in h.entries:
            if e.kind == CH.KIND_DROP:
                p.drawRect(self._span_rect(e.start, e.until, top, gh, k.MIN_BLOCK_PX))
        # Grid + labels.
        vals = [v for s in h.series for _t, v in s.rtt]
        ymax = self._nice_max(max(vals) * 1.15) if vals else 10.0
        p.setPen(QPen(pal["grid"], 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawLine(QPointF(x0, bottom), QPointF(x1, bottom))
        p.setPen(QPen(pal["grid"], 1.0, Qt.PenStyle.DotLine))
        p.drawLine(QPointF(x0, top), QPointF(x1, top))
        p.drawLine(QPointF(x0, top + gh / 2), QPointF(x1, top + gh / 2))
        p.setPen(pal["secondary"])
        fm = QFontMetrics(self._font)
        for val, yy in ((ymax, top), (ymax / 2, top + gh / 2), (0.0, bottom)):
            label = f"{val:g}"
            # AlignAbsolute: the chart paints in LTR coordinates; in an RTL widget a bare AlignRight is
            # mirrored, and the numbers would hug the sheet's edge instead of the graph.
            p.drawText(QRectF(0, yy - fm.height() / 2, x0 - 6, fm.height()),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignAbsolute | Qt.AlignmentFlag.AlignVCenter,
                       label)
        # Loss: each bin's PEAK, as bars in the bottom band.
        loss_h = gh * k.LOSS_BAND_RATIO
        peaks: Dict[int, float] = {}
        for s in h.series:
            for t, pk in s.loss:
                if pk > 0:
                    peaks[t] = max(peaks.get(t, 0.0), pk)
        bar = QColor(pal["drop"])
        if not pal["hc"]:
            bar.setAlpha(200)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bar)
        for t, pk in peaks.items():
            r = self._span_rect(t, t + h.bin_seconds, bottom - loss_h * min(1.0, pk), loss_h * min(1.0, pk), 2.0)
            p.drawRect(r)
        # Ping lines: broken wherever a bin is missing.
        for s in h.series:
            if not s.rtt:
                continue
            color = pal["router"] if s.hop == CH.LANE_ROUTER else pal["internet"]
            pen = QPen(color, 1.6)
            if pal["hc"] and s.hop == CH.LANE_INTERNET:
                pen.setStyle(Qt.PenStyle.DashLine)   # shape, not only color, in High Contrast
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            path, prev = QPainterPath(), None
            for t, v in s.rtt:
                pt = QPointF(self._x(t + h.bin_seconds / 2), bottom - min(1.0, v / ymax) * gh)
                if prev is None or t - prev > 1.5 * h.bin_seconds:
                    path.moveTo(pt)
                else:
                    path.lineTo(pt)
                prev = t
            p.drawPath(path)
        if sel is not None:
            p.setPen(QPen(pal["selected"], 1.0, Qt.PenStyle.DashLine))
            for t in (sel.start, sel.until):
                p.drawLine(QPointF(self._x(t), top), QPointF(self._x(t), bottom))
        p.setPen(QPen(pal["grid"], 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(frame)
        return bottom

    def _paint_axis(self, p: QPainter, y: float) -> None:
        h = self._h
        x0, x1 = self._x_bounds()
        span = h.end - h.start
        lang = _lang(self._i18n)
        fm = QFontMetrics(self._font)
        p.setPen(self._pal["secondary"])
        ticks: List[Tuple[float, str]] = []
        if span <= 2 * 86400:
            step_h = 3 if span <= 86400 else 6
            d = datetime.fromtimestamp(h.start).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
            while d.hour % step_h:
                d += timedelta(hours=1)
            while d.timestamp() < h.end:
                ticks.append((d.timestamp(), clock_label(d, lang)))
                d += timedelta(hours=step_h)
        else:
            every = max(1, round(span / 86400 / 8))
            d = datetime.fromtimestamp(h.start).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            n = 0
            while d.timestamp() < h.end:
                if n % every == 0:
                    ticks.append((d.timestamp(), _short_day(d, self._i18n)))
                d += timedelta(days=1)
                n += 1
        last_right = -1e9
        for t, label in ticks:
            x = self._x(t)
            w = fm.horizontalAdvance(label)
            if x - w / 2 < last_right + 8 or x - w / 2 < x0 - 4 or x + w / 2 > x1 + 4:
                continue
            p.drawLine(QPointF(x, y), QPointF(x, y + 3))
            p.drawText(QRectF(x - w / 2, y + 3, w, fm.height()), Qt.AlignmentFlag.AlignCenter, label)
            last_right = x + w / 2

    def _text(self, p: QPainter, rect: QRectF, align, text: str) -> None:
        """A label in the UI's own direction. The chart paints in LTR coordinates (time runs left to
        right in every language), so the painter's direction is not the UI's: an RTL label says so
        itself, or "NetSpeedTray לא פעל" reads backwards."""
        opt = QTextOption(Qt.AlignmentFlag(align) | Qt.AlignmentFlag.AlignAbsolute)   # left / right as given
        opt.setTextDirection(Qt.LayoutDirection.RightToLeft if _rtl(self._i18n) else Qt.LayoutDirection.LeftToRight)
        opt.setWrapMode(QTextOption.WrapMode.NoWrap)   # one line, as measured (_legend_rows)
        p.drawText(rect, text, opt)

    def _paint_legend(self, p: QPainter, y: float) -> None:
        k = constants.ui.conn_history
        pal = self._pal
        x0, x1 = self._x_bounds()
        fm = QFontMetrics(self._font)
        rtl = _rtl(self._i18n)
        sw = k.LEGEND_SWATCH_PX
        for row in self._legend_rows(int(self.width() - 4)):
            x = 2.0 if not rtl else float(self.width() - 2)
            for kind, text, w in row:
                left = x if not rtl else x - w + k.LEGEND_GAP
                sx = left if not rtl else left + w - k.LEGEND_GAP - sw
                sr = QRectF(sx, y + (fm.height() - sw) / 2, sw, sw)
                self._swatch(p, kind, sr)
                p.setPen(pal["text"])
                tx = sx + sw + 6 if not rtl else left
                self._text(p, QRectF(tx, y, w - sw - 6 - k.LEGEND_GAP, fm.height()),
                           (Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft)
                           | Qt.AlignmentFlag.AlignVCenter, text)
                x = x + w if not rtl else x - w
            y += fm.height() + 4

    def _swatch(self, p: QPainter, kind: str, r: QRectF) -> None:
        pal = self._pal
        p.save()
        if kind == "connected":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal["line"])
            p.drawRect(QRectF(r.left(), r.center().y() - 1, r.width(), 2))
        elif kind == "drop":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal["drop"])
            p.drawRoundedRect(r, 2, 2)
        elif kind in ("unchecked", "off"):
            p.setPen(QPen(pal["grid"], 1.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(r)
            self._hatch(p, r, dense=(kind == "off"))
        elif kind == "windows":
            fill = QColor(pal["windows"])
            fill.setAlpha(255 if pal["hc"] else 70)
            p.setBrush(Qt.BrushStyle.NoBrush if pal["hc"] else fill)
            p.setPen(QPen(pal["windows"], 1.5))
            p.drawRect(r.adjusted(0.75, 0.75, -0.75, -0.75))
        elif kind == "adapter":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal["adapter"])
            p.drawRoundedRect(r, 2, 2)
        elif kind in ("router", "internet"):
            pen = QPen(pal[kind], 2.0)
            if pal["hc"] and kind == "internet":
                pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.drawLine(QPointF(r.left(), r.center().y()), QPointF(r.right(), r.center().y()))
        elif kind == "loss":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal["drop"])
            p.drawRect(QRectF(r.left() + 2, r.top() + 3, 3, r.height() - 3))
            p.drawRect(QRectF(r.left() + 7, r.top() + 7, 3, r.height() - 7))
        p.restore()

    # --- pointer ----------------------------------------------------------------------------
    def _hit(self, pos) -> Optional[int]:
        for rect, idx in self._hits:
            if rect.contains(QPointF(pos)):
                return idx
        return None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        idx = self._hit(event.position())
        if idx is not None and event.button() == Qt.MouseButton.LeftButton:
            self.entry_clicked.emit(idx)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        idx = self._hit(event.position())
        if idx is not None and self._h is not None:
            QToolTip.showText(event.globalPosition().toPoint(),
                              row_text(self._h.entries[idx], self._i18n, datetime.now()), self)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            QToolTip.hideText()
            self.unsetCursor()
        super().mouseMoveEvent(event)


# --------------------------------------------------------------------------------------- loader

class _Loader(QObject):
    """Lives on the sheet's reader thread; runs one read per request."""

    loaded = pyqtSignal(int, object)

    @pyqtSlot(int, object)
    def run(self, seq: int, fn) -> None:
        try:
            result = fn()
        except Exception as e:
            logging.getLogger("NetSpeedTray.ConnectionHistory").error("read failed: %s", e, exc_info=True)
            result = None
        self.loaded.emit(seq, result)


_live_readers: List[Tuple[QThread, _Loader]] = []


def _keep_reader(thread: QThread, loader: _Loader) -> None:
    def running(t: QThread) -> bool:
        try:
            return not sip.isdeleted(t) and t.isRunning()
        except RuntimeError:
            return False
    _live_readers[:] = [(t, w) for t, w in _live_readers if running(t)]
    _live_readers.append((thread, loader))


def resolve_window(ws, key: str, now: datetime) -> Tuple[datetime, datetime]:
    """(start, end) for a range key - the Overview's own window rule (``_resolve_window``), so the 24
    hours / week / month the sheet reads are the Overview's. Reader thread only ("All" reads the
    earliest sample)."""
    from netspeedtray.views.monitor.overview.tab import _resolve_window
    earliest = None
    if key == "TIMELINE_ALL" and ws is not None:
        fn = getattr(ws, "get_earliest_data_timestamp", None)
        if callable(fn):
            earliest = lambda: fn(flush=False)   # noqa: E731
    start, end, _s = _resolve_window(ws, key, now, None, earliest)
    return start, end


def range_for(key: Optional[str], outage_id: int = 0, now: Optional[float] = None) -> str:
    """The sheet's range for an opener's period (the Overview's) and / or a notification's outage: the
    smallest of the sheet's ranges that holds both."""
    ranges = constants.network.history.RANGES
    want = key if key in ranges else None
    if want is None and key:
        days = constants.data.history_period.CUTOFF_DAYS.get(key)
        if days is not None:
            want = next((r for r in ranges if r != "TIMELINE_ALL"
                         and constants.data.history_period.CUTOFF_DAYS[r] >= days), "TIMELINE_ALL")
        else:
            want = ranges[0]   # Session / System uptime: a day holds them in nearly every case
    if want is None:
        want = constants.network.history.DEFAULT_RANGE
    if outage_id:
        age = float(now if now is not None else time.time()) - float(outage_id)
        cut = constants.data.history_period.CUTOFF_DAYS
        order = list(ranges)
        i = order.index(want)
        while i < len(order) - 1 and order[i] != "TIMELINE_ALL" and age > cut[order[i]] * 86400:
            i += 1
        want = order[i]
    return want


# ---------------------------------------------------------------------------------------- the sheet

_open_sheet: Optional["weakref.ReferenceType"] = None


class ConnectionHistorySheet(QDialog):
    """The modal Connection history sheet. ``state_fn``: the live ConnState (the live edge), read on the
    GUI thread at each request. ``main_widget``: for the one-click actions (turn checks on, the
    internet offer)."""

    _load_requested = pyqtSignal(int, object)
    history_loaded = pyqtSignal()

    def __init__(self, widget_state, config: Dict[str, Any], i18n, *, range_key: Optional[str] = None,
                 outage_id: int = 0, state_fn: Optional[Callable[[], Any]] = None, main_widget=None,
                 parent=None, clock: Callable[[], float] = time.time,
                 window: Optional[Tuple[datetime, datetime]] = None) -> None:
        super().__init__(parent)
        self._ws = widget_state
        self._config = config
        self._i18n = i18n
        self._state_fn = state_fn
        self._mw = main_widget
        self._clock = clock
        self.logger = logging.getLogger("NetSpeedTray.ConnectionHistory")
        # ``window``: the opener's exact (start, end) for ``range_key`` - the Overview's, so the sheet
        # counts the drops its line counted. A period the sheet has no range for (Session, 4 hours,
        # ...) gets a temporary extra segment that keeps reading that window; one of the sheet's own
        # ranges reads it once, then resolves afresh like any range.
        self._extra: Optional[str] = None
        self._fixed: Dict[str, Tuple[datetime, datetime]] = {}
        self._fixed_once: Optional[str] = None
        ranges = constants.network.history.RANGES
        if window is not None and range_key and (not outage_id or self._holds(window, outage_id)):
            self._range = range_key
            self._fixed[range_key] = (window[0], window[1])
            if range_key in ranges:
                self._fixed_once = range_key
            else:
                self._extra = range_key
        else:
            self._range = range_for(range_key, outage_id, clock())
        self._pending_outage = int(outage_id or 0)
        self._history: Optional[CH.ConnectionHistory] = None
        self._seq = 0
        self._closed = False
        self._thread: Optional[QThread] = None
        self._loader: Optional[_Loader] = None
        self._thread_ident: Optional[int] = None
        self._internet_tip = None
        k = constants.ui.conn_history

        self.setModal(True)
        self.setWindowTitle(self._tr("CONN_HISTORY_TITLE", "Connection history"))
        self.setStyleSheet(su.dialog_style() + self._hc_style())
        self.setMinimumSize(k.SHEET_MIN_WIDTH, k.SHEET_MIN_HEIGHT)
        c = su.semantic_colors()
        self._c = c
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel(self._tr("CONN_HISTORY_TITLE", "Connection history"))
        title.setFont(su.font(tokens.TYPE_TITLE))
        title.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
        head.addWidget(title)
        head.addStretch(1)
        self._seg = Win11Segmented([(range_text(key, i18n), key) for key in self._segment_keys()])
        self._seg.setValue(self._range)
        self._seg.valueChanged.connect(self._on_range_changed)
        head.addWidget(self._seg)
        root.addLayout(head)

        self._summary = QLabel(self._tr("STATS_DETAIL_LOADING", "Reading history…"))
        self._summary.setObjectName("connHistorySummary")
        self._summary.setFont(su.font(tokens.TYPE_BODY_STRONG))
        self._summary.setWordWrap(True)
        self._summary.setFocusPolicy(Qt.FocusPolicy.TabFocus)   # Narrator reads the summary on Tab
        self._summary.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
        root.addWidget(self._summary)

        self._notes = QLabel("")
        self._notes.setFont(su.font(tokens.TYPE_CAPTION))
        self._notes.setWordWrap(True)
        self._notes.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        self._notes.setVisible(False)
        root.addWidget(self._notes)

        # The one-click doors: "Turn on connection checks" (checks off) and "Also check your internet"
        # (router-only history, while the offer stands).
        from netspeedtray.utils.components import NoticeLink
        self._checks_link = NoticeLink("", self._tr("CONN_HISTORY_TURN_ON_CHECKS", "Turn on connection checks"),
                                       self._turn_on_checks)
        self._checks_link.setObjectName("connHistoryTurnOnChecks")
        self._checks_link.setVisible(False)
        root.addWidget(self._checks_link, 0, Qt.AlignmentFlag.AlignLeading)
        from netspeedtray.views.monitor.internet_offer import offer_for
        self._offer = offer_for(main_widget, config) if main_widget is not None else None
        self._offer_link = NoticeLink("", self._tr("INTERNET_CHECK_OFFER", "Also check your internet"),
                                      self._open_internet_tip)
        self._offer_link.setObjectName("connHistoryInternetOffer")
        self._offer_link.setVisible(False)
        root.addWidget(self._offer_link, 0, Qt.AlignmentFlag.AlignLeading)

        self._chart = HistoryChart(i18n)
        self._chart.entry_clicked.connect(self.select_row)
        root.addWidget(self._chart)

        self._list = QListWidget()
        self._list.setObjectName("connHistoryList")
        self._list.setAccessibleName(self._tr("CONN_HISTORY_LIST_NAME", "Drops and outages, newest first"))
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._list.setFont(su.font(tokens.TYPE_BODY))
        self._list.setWordWrap(True)
        self._list.setUniformItemSizes(False)
        self._list.currentRowChanged.connect(self._on_row_changed)
        self._list.setStyleSheet(self._list_style(c))
        # Lay one row out now (about 1 ms, while the read runs): without it, the first fill of the list
        # in a session paid ~250 ms of one-time item-layout setup on the GUI thread after the read had
        # returned (perf gate: the first open's set_history 250 ms -> 8 ms).
        self._list.blockSignals(True)
        self._list.addItem(QListWidgetItem(" "))
        self._list.sizeHintForRow(0)
        self._list.clear()
        self._list.blockSignals(False)
        root.addWidget(self._list, 1)
        root.addStretch(0)   # with no rows the list hides: the space goes here, not between the lines

        foot = QHBoxLayout()
        self._tz_lbl = QLabel("")
        self._tz_lbl.setFont(su.font(tokens.TYPE_CAPTION))
        self._tz_lbl.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        foot.addWidget(self._tz_lbl)
        foot.addStretch(1)
        self._copy_btn = QPushButton(self._tr("METRICS_COPY_BUTTON", "Copy"))
        self._copy_btn.setObjectName("connHistoryCopy")
        self._copy_btn.setStyleSheet(self._hc_button_style() or su.button_style(accent=True))
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setToolTip(self._tr("CONN_HISTORY_COPY_TIP",
                                           "Copy this history as text, for a support ticket or a forum post"))
        self._copy_btn.setEnabled(False)
        self._copy_btn.clicked.connect(self._copy)
        foot.addWidget(self._copy_btn)
        root.addLayout(foot)

        from netspeedtray.utils.taskbar_appearance import read_high_contrast_ui_colors
        hc = read_high_contrast_ui_colors()
        if hc:   # High Contrast: every line in the system's text color (no theme grays)
            for lbl in (title, self._summary, self._notes, self._tz_lbl):
                lbl.setStyleSheet(f"color: {hc['text']}; background: transparent;")

        self._start_thread()
        self._request()

    # ----------------------------------------------------------------- styling
    @staticmethod
    def _hc_style() -> str:
        from netspeedtray.utils.taskbar_appearance import read_high_contrast_ui_colors
        hc = read_high_contrast_ui_colors()
        if not hc:
            return ""
        return (f" QDialog {{ background: {hc['background']}; color: {hc['text']}; }}"
                f" QLabel {{ color: {hc['text']}; }}")

    @staticmethod
    def _hc_button_style() -> str:
        """High Contrast: the Copy button in the system's own colors, never the accent blue."""
        from netspeedtray.utils.taskbar_appearance import read_high_contrast_ui_colors
        hc = read_high_contrast_ui_colors()
        if not hc:
            return ""
        return (f"QPushButton {{ background: {hc['background']}; color: {hc['text']};"
                f" border: 2px solid {hc['text']}; border-radius: 4px; padding: 5px 18px; }}"
                f" QPushButton:hover, QPushButton:focus {{ background: {hc['highlight']};"
                f" color: {hc['highlight_text']}; border-color: {hc['highlight']}; }}"
                f" QPushButton:disabled {{ color: {hc['text']}; border-style: dashed; }}")

    @staticmethod
    def _list_style(c) -> str:
        from netspeedtray.utils.taskbar_appearance import read_high_contrast_ui_colors
        hc = read_high_contrast_ui_colors()
        if hc:
            return (f"QListWidget {{ background: {hc['background']}; color: {hc['text']};"
                    f" border: 1px solid {hc['text']}; }}"
                    f"QListWidget::item {{ padding: 5px 10px; }}"
                    f"QListWidget::item:selected {{ background: {hc['highlight']}; color: {hc['highlight_text']}; }}")
        return (f"QListWidget {{ background: {c['card_bg']}; color: {c['text_primary']};"
                f" border: 1px solid {c['card_stroke']}; border-radius: {tokens.RADIUS_CARD}px; padding: 2px; }}"
                f"QListWidget::item {{ padding: 5px 10px; border: none; border-radius: 4px; }}"
                f"QListWidget::item:selected {{ background: {c['subtle_fill']}; color: {c['text_primary']};"
                f" border-left: 3px solid {c['accent']}; }}"
                f"QListWidget:focus {{ border-color: {c['accent']}; }}"
                f"QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}"
                f"QScrollBar::handle {{ background: {c['card_stroke']}; border-radius: 4px; }}"
                f"QScrollBar::handle:vertical {{ min-height: 24px; margin: 1px 2px; }}"
                f"QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}"
                f"QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}")

    # ----------------------------------------------------------------- loading
    def _start_thread(self) -> None:
        self._thread = QThread()
        self._loader = _Loader()
        self._loader.moveToThread(self._thread)
        self._loader.loaded.connect(self._on_loaded)
        self._load_requested.connect(self._loader.run)
        bind_reader_thread(self._thread, self._ws, self._set_thread_ident)
        _keep_reader(self._thread, self._loader)
        self._thread.start()

    def _set_thread_ident(self, ident: int) -> None:
        self._thread_ident = ident

    def _request(self) -> None:
        """Ask the reader thread for the current range. Every request gets a new sequence number: a
        reply for one the user has already left is dropped (_on_loaded)."""
        self._seq += 1
        ws, key = self._ws, self._range
        cfg = {k_: self._config.get(k_) for k_ in ("latency_enabled", "latency_public_enabled",
                                                    "latency_public_host")}
        cfg = {k_: v for k_, v in cfg.items() if v is not None}
        state = None
        if self._state_fn is not None:
            try:
                state = self._state_fn()
            except Exception:
                state = None
        now = self._clock()

        fixed = self._fixed.get(key)
        if key == self._fixed_once:
            self._fixed.pop(key, None)
            self._fixed_once = None

        def read():
            start, end = fixed if fixed is not None else resolve_window(ws, key, datetime.fromtimestamp(now))
            return CH.read_connection_history(ws, start, end, cfg, state=state, now=now)

        self._summary.setText(self._tr("STATS_DETAIL_LOADING", "Reading history…"))
        self._load_requested.emit(self._seq, read)

    @pyqtSlot(int, object)
    def _on_loaded(self, seq: int, result) -> None:
        if self._closed or seq != self._seq or sip.isdeleted(self):
            return   # a range the user has already left, or the sheet is closing
        if not isinstance(result, CH.ConnectionHistory):
            result = CH._empty(0.0, 0.0, self._config, ok=False)
        self.set_history(result)

    def set_history(self, h: CH.ConnectionHistory) -> None:
        self._history = h
        now = datetime.fromtimestamp(self._clock())
        i18n = self._i18n
        self._summary.setText(summary_text(h, self._range, i18n, now))
        self._summary.setAccessibleName(_a11y(self._summary.text()))
        notes = notes_text(h, i18n)
        self._notes.setText("\n".join(notes))
        self._notes.setVisible(bool(notes))
        self._checks_link.setVisible(not h.latency_enabled and self._mw is not None and not h.pending_upgrade)
        self._sync_offer()
        self._tz_lbl.setText(_line(self._tr("CONN_HISTORY_TIMES_LOCAL", "Times are local ({tz}).").format(
            tz=_ltr(" / ".join(range_offsets(h)) if h.end > h.start else _tz_text(now), i18n)), i18n))
        self._list.blockSignals(True)
        self._list.clear()
        for e in h.entries:
            item = QListWidgetItem(row_text(e, i18n, now))
            item.setData(Qt.ItemDataRole.AccessibleTextRole, _a11y(item.text()))
            self._list.addItem(item)
        self._list.blockSignals(False)
        self._list.setVisible(bool(h.entries))
        self._chart.setVisible(bool(h.lanes))
        selected = None
        if self._pending_outage:
            selected = CH.entry_for(h.entries, self._pending_outage)
            self._pending_outage = 0
        self._chart.set_history(h, selected)
        if selected is not None:
            self.select_row(selected)
        self._copy_btn.setEnabled(h.ok)
        self.history_loaded.emit()

    # ----------------------------------------------------------------- interaction
    def _segment_keys(self) -> List[str]:
        """The segments: the sheet's ranges, plus the opener's own period (if any) where it falls."""
        keys = list(constants.network.history.RANGES)
        if self._extra is not None:
            cut = constants.data.history_period.CUTOFF_DAYS
            days = cut.get(self._extra)
            at = 0 if days is None else sum(1 for k in keys if k != "TIMELINE_ALL" and cut.get(k, 0) < days)
            keys.insert(at, self._extra)
        return keys

    @staticmethod
    def _holds(window: Tuple[datetime, datetime], outage_id: int) -> bool:
        match = constants.network.history.ENTRY_MATCH_SEC
        return window[0].timestamp() - match <= float(outage_id) <= window[1].timestamp() + match

    def _on_range_changed(self, value) -> None:
        if value in self._segment_keys() and value != self._range:
            self._range = value
            self._request()

    def select_row(self, index: int) -> None:
        if 0 <= index < self._list.count():
            self._list.setCurrentRow(index)
            self._list.scrollToItem(self._list.item(index), QAbstractItemView.ScrollHint.PositionAtCenter)
            self._chart.set_selected(index)

    def select_outage(self, outage_id: int) -> None:
        """A later notification click while the sheet is open: select it, widening the range if it is
        outside the current one."""
        fixed = self._fixed.get(self._range) if self._range == self._extra else None
        if fixed is not None and self._holds(fixed, outage_id):
            want = self._range
        else:
            want = range_for(self._range, outage_id, self._clock())
        self._pending_outage = int(outage_id or 0)
        if want != self._range:
            self._range = want
            self._seg.setValue(want)
            self._request()
        elif self._history is not None:
            idx = CH.entry_for(self._history.entries, self._pending_outage)
            self._pending_outage = 0
            if idx is not None:
                self.select_row(idx)

    def _on_row_changed(self, row: int) -> None:
        self._chart.set_selected(row if row >= 0 else None)

    def _copy(self) -> None:
        text = self.copy_text()
        if text:
            QApplication.clipboard().setText(text)

    def copy_text(self) -> str:
        if self._history is None:
            return ""
        return copy_text(self._history, self._range, self._i18n, datetime.fromtimestamp(self._clock()))

    def _turn_on_checks(self) -> None:
        fn = getattr(self._mw, "turn_on_connection_checks", None)
        if callable(fn):
            try:
                fn()
            except Exception as e:
                self.logger.error("Could not turn connection checks on: %s", e, exc_info=True)
                return
        self._request()

    def _sync_offer(self) -> None:
        h = self._history
        show = bool(h is not None and h.ok and h.latency_enabled and not h.public_enabled
                    and self._offer is not None and self._offer.available())
        self._offer_link.setVisible(show)

    def _open_internet_tip(self) -> None:
        offer = self._offer
        if offer is None or not offer.available():
            return
        from netspeedtray.views.monitor.internet_offer import InternetOfferTip
        if self._internet_tip is None:
            tip = InternetOfferTip(self._i18n, self)
            tip.confirm.turn_on_clicked.connect(self._internet_turn_on)
            tip.confirm.not_now_clicked.connect(self._internet_not_now)
            self._internet_tip = tip
        self._internet_tip.confirm.set_host(offer.host())
        self._internet_tip.confirm.set_ends_offer(offer.ends_offer())
        self._internet_tip.show_for(self._offer_link.button(), focus=self._offer_link.button().hasFocus())

    def _internet_turn_on(self) -> None:
        if self._internet_tip is not None:
            self._internet_tip.close_for_action()
        if self._offer is not None and self._offer.turn_on():
            self._request()
        self._sync_offer()

    def _internet_not_now(self) -> None:
        if self._internet_tip is not None:
            self._internet_tip.close_for_action()
        if self._offer is not None:
            self._offer.decline()
        self._sync_offer()

    # ----------------------------------------------------------------- test hooks
    def history(self) -> Optional[CH.ConnectionHistory]:
        return self._history

    def range_key(self) -> str:
        return self._range

    def row_texts(self) -> List[str]:
        return [self._list.item(i).text() for i in range(self._list.count())]

    def selected_row(self) -> Optional[int]:
        r = self._list.currentRow()
        return r if r >= 0 else None

    def summary_label(self) -> str:
        return self._summary.text()

    def chart(self) -> HistoryChart:
        return self._chart

    # ----------------------------------------------------------------- lifecycle
    def _stop_loader(self) -> None:
        thread, loader = self._thread, self._loader
        self._thread = self._loader = None
        if thread is None:
            return
        try:
            loader.loaded.disconnect(self._on_loaded)
            self._load_requested.disconnect(loader.run)
        except (TypeError, RuntimeError):
            pass
        if thread.isRunning():
            interrupt = getattr(self._ws, "interrupt_reads", None)
            if interrupt is not None and self._thread_ident is not None:
                try:
                    interrupt(thread_id=self._thread_ident)
                except Exception:
                    pass
        if stop_reader_thread(thread, loader, self._ws, self._thread_ident, self.logger):
            loader.deleteLater()
            thread.deleteLater()

    def _close_loader(self) -> None:
        self._closed = True
        self._seq += 1
        self._stop_loader()

    def done(self, r: int) -> None:  # Qt override
        if self._internet_tip is not None:
            try:
                self._internet_tip.close_for_action()
            except RuntimeError:
                pass
        self._close_loader()
        super().done(r)

    def exec(self) -> int:
        try:
            return super().exec()
        finally:
            self._close_loader()

    def _tr(self, key: str, default: str) -> str:
        return _tr(self._i18n, key, default)


def open_sheet() -> Optional[ConnectionHistorySheet]:
    """The sheet that is open now, if any (a second notification click reuses it)."""
    sheet = _open_sheet() if _open_sheet is not None else None
    if sheet is None or sip.isdeleted(sheet) or not sheet.isVisible():
        return None
    return sheet


def open_connection_history(main_widget, config: Optional[Dict[str, Any]], i18n, parent=None,
                            outage_id: int = 0, range_key: Optional[str] = None,
                            window: Optional[Tuple[datetime, datetime]] = None) -> None:
    """Open the sheet modally - the one opener every entry point shares (Overview health line, the
    notification's "Show history", the widget's hover card / double-click, the Network tab). An open
    sheet is reused: it selects ``outage_id`` instead of stacking a second one. No-op without a widget
    state. ``window``: the opener's exact (start, end) for ``range_key`` (the Overview's)."""
    global _open_sheet
    existing = open_sheet()
    if existing is not None:
        if outage_id:
            existing.select_outage(outage_id)
        existing.raise_()
        existing.activateWindow()
        return
    ws = getattr(main_widget, "widget_state", None)
    if ws is None:
        return
    cfg = config if config is not None else (getattr(main_widget, "config", None) or {})

    def state():
        cs = getattr(main_widget, "connection_state", None)
        return cs.state if cs is not None else None

    sheet = None
    try:
        sheet = ConnectionHistorySheet(ws, cfg, i18n, range_key=range_key, outage_id=outage_id,
                                       state_fn=state, main_widget=main_widget, parent=parent,
                                       window=window)
        _open_sheet = weakref.ref(sheet)
        sheet.exec()
    except Exception as e:
        logging.getLogger("NetSpeedTray.ConnectionHistory").error(
            "Could not open the connection history: %s", e, exc_info=True)
    finally:
        _open_sheet = None
        if sheet is not None and not sip.isdeleted(sheet):
            sheet.deleteLater()
