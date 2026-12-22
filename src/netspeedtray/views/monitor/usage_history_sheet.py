"""
UsageHistorySheet - "Usage by day / month / year" (#334), opened from the Overview's usage card.

Days | Months | Years, newest first, with a chart and table for a selected day's hours.
The CSV export writes the displayed rows in bytes. Read-only.

Where the numbers come from (``core/usage_history.py`` has the rules):

* ``WidgetState.get_metered_daily_volume`` - the v8 reader's exact byte totals per LOCAL day (DST-safe),
  over the adapters the usage card counts, so the Today row is the card's Today. With a cap set the card
  shows the odometer for the period and never shows Today above it; the same caps apply here - Today
  (``clamp_day``), the current month / period row and its year (``clamp_current_period``).
* Months and Years are sums of those days. With a data cap that resets on a day other than the 1st,
  Months are the cap's billing periods, labelled as such.
* Rows holding history recorded before 2.2 (estimated from saved speeds) carry a ``~`` and the
  existing recorded-history footnote; the CSV says so per row.
* A footnote says what history cannot, per interface mode: the data-cap count also covers traffic
  while the app was closed, and in auto mode it meters only the adapter in use (history: every
  physical one), so it can read higher or lower.

The history read runs on a reader thread (the Stats-detail sheet's lifecycle: ``bind_reader_thread`` /
``stop_reader_thread``); a year of minute + hour rows is tens to hundreds of milliseconds.
"""
from __future__ import annotations

from collections import Counter
import logging
import os
from datetime import date, datetime, timezone
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6 import sip
from PyQt6.QtCore import QDate, QLocale, QObject, QThread, QTime, Qt, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from netspeedtray.constants.styles import styles as tokens
from netspeedtray.core import usage_history as U
from netspeedtray.core.db.history_reader import local_day_bounds
from netspeedtray.utils import styles as su
from netspeedtray.utils.components import Win11Segmented
from netspeedtray.utils.helpers import fixed_digits, format_data_size, format_decimal, reveal_in_explorer, tr as _tr
from netspeedtray.views.monitor.graph_host import bind_reader_thread, stop_reader_thread
from netspeedtray.views.monitor.hourly_usage_chart import HourlyUsageChart

VIEW_DAYS, VIEW_MONTHS, VIEW_YEARS = "days", "months", "years"
_ESTIMATED_MARK = "~"
_PENDING_UPGRADE = "pending_upgrade"     # loader result: a 2.1 file waiting for its upgrade


def _load(ws, end_time: datetime):
    """The reader-thread read: day volumes up to ``end_time``, None (unreadable) or _PENDING_UPGRADE."""
    available = getattr(ws, "usage_history_available", None)
    if available is not None and not available():
        return _PENDING_UPGRADE
    return ws.get_metered_daily_volume(None, end_time)


class _Loader(QObject):
    """One history read on its own QThread, then ends that thread (one shot)."""

    loaded = pyqtSignal(int, object)

    def __init__(self, fn) -> None:
        super().__init__()
        self._fn = fn

    @pyqtSlot(int)
    def run(self, seq: int) -> None:
        try:
            result = self._fn()
        except Exception as e:
            logging.getLogger("NetSpeedTray.UsageHistorySheet").debug("load failed: %s", e)
            result = None
        self.loaded.emit(seq, result)
        thread = QThread.currentThread()
        if thread is not None:
            thread.quit()


# Every reader thread a sheet started, referenced until it has ended (a QThread destroyed while running
# aborts the process); finished entries are dropped on the next start. As stats_detail._live_readers.
_live_readers: List[Tuple[QThread, _Loader]] = []


def _keep_reader(thread: QThread, loader: _Loader) -> None:
    def running(t: QThread) -> bool:
        try:
            return not sip.isdeleted(t) and t.isRunning()
        except RuntimeError:
            return False
    _live_readers[:] = [(t, w) for t, w in _live_readers if running(t)]
    _live_readers.append((thread, loader))


class UsageHistorySheet(QDialog):
    """A modal, read-only table of bytes moved per day / month (or billing period) / year."""

    _load_requested = pyqtSignal(int)

    def __init__(self, widget_state, config: Dict[str, Any], i18n,
                 period_ceiling: Optional[Callable[[], Optional[Tuple[date, Tuple[float, float]]]]] = None,
                 parent=None) -> None:
        """``period_ceiling``: with a cap set, ``(period start, (up, down))`` - the odometer's count for
        the current period, which the usage card shows and never shows Today above - else None. Called
        on the GUI thread once the rows are in; Today, the current period row and its year are capped
        at it."""
        super().__init__(parent)
        self._ws = widget_state
        self._config = config
        self._i18n = i18n
        self._period_ceiling = period_ceiling
        self._ceiling: Optional[Tuple[date, Tuple[float, float]]] = None
        self.logger = logging.getLogger("NetSpeedTray.UsageHistorySheet")
        self._locale = QLocale(str(getattr(i18n, "language", "en_US") or "en_US"))
        self._reset_day = U.billing_reset_day(config)
        self._days: Optional[List[U.UsageRow]] = None     # None until loaded (or unreadable)
        self._days_end: Optional[datetime] = None         # the end the day rows were read up to
        self._view = VIEW_DAYS
        self._hour_day: Optional[date] = None
        self._hours: List[U.UsageRow] = []
        self._reading_day: Optional[date] = None
        self._thread: Optional[QThread] = None
        self._loader: Optional[_Loader] = None
        self._thread_ident: Optional[int] = None
        self._load_seq = 0
        self._loaded = False
        self._closed = False

        self.setModal(True)
        self.setWindowTitle(self._tr("USAGE_HISTORY_TITLE", "Usage history"))
        self.setStyleSheet(su.monitor_dialog_style())
        self.setMinimumSize(520, 520)

        c = su.monitor_colors()
        self._c = c
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(12)

        head = QHBoxLayout()
        title = QLabel(self._tr("USAGE_HISTORY_TITLE", "Usage history"))
        title.setFont(su.font(tokens.TYPE_TITLE))
        title.setStyleSheet(f"color: {c['text_primary']}; background: transparent;")
        head.addWidget(title)
        head.addStretch(1)
        self._seg = Win11Segmented([(self._tr("USAGE_HISTORY_DAYS", "Days"), VIEW_DAYS),
                                    (self._tr("USAGE_HISTORY_MONTHS", "Months"), VIEW_MONTHS),
                                    (self._tr("USAGE_HISTORY_YEARS", "Years"), VIEW_YEARS)])
        self._seg.setValue(VIEW_DAYS)
        self._seg.valueChanged.connect(self._on_view_changed)
        head.addWidget(self._seg)
        self._hour_date = QLabel()
        self._hour_date.setFont(su.font(tokens.TYPE_SUBTITLE))
        self._hour_date.hide()
        head.addWidget(self._hour_date)
        self._back_btn = QPushButton(self._tr("USAGE_HISTORY_BACK_TO_DAYS", "Back to days"))
        self._back_btn.setStyleSheet(su.monitor_button_style())
        self._back_btn.clicked.connect(self._back_to_days)
        self._back_btn.hide()
        head.addWidget(self._back_btn)
        root.addLayout(head)

        self._status = QLabel(self._tr("STATS_DETAIL_LOADING", "Reading history…"))
        self._status.setFont(su.font(tokens.TYPE_BODY))
        self._status.setWordWrap(True)
        self._status.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        root.addWidget(self._status)

        self._table = self._build_table(c)
        self._table.setVisible(False)
        # Double-click or Enter opens a day's hours (a single click only selects it), as does the button.
        self._table.cellActivated.connect(self._open_hourly)
        self._table.itemSelectionChanged.connect(self._update_hours_btn)
        root.addWidget(self._table, 1)

        self._chart = HourlyUsageChart(c, self)
        self._chart.setAccessibleName(self._tr("USAGE_HISTORY_HOURLY", "Usage by hour"))
        self._chart.hour_clicked.connect(self._select_chart_hour)
        self._chart.hide()
        root.addWidget(self._chart)
        self._hour_table = self._build_table(c, self._tr("USAGE_HISTORY_COL_HOUR", "Hour"))
        self._hour_table.currentCellChanged.connect(self._highlight_hour)
        self._hour_table.hide()
        root.addWidget(self._hour_table, 1)

        # Billing-period line (Months view with a cap reset day), then the honesty footnotes.
        self._period_note = self._caption(c)
        self._estimated_note = self._caption(c)
        self._estimated_note.setText(f"{_ESTIMATED_MARK} " + self._tr(
            "USAGE_RECORDED_HISTORY_NOTE",
            "From recorded history. Days before the 2.2 update are estimated from saved speeds."))
        self._footnote = self._caption(c)
        self._footnote.setText(self._footnote_text())
        self._cap_note = self._caption(c)
        self._cap_note.setText(self._tr(
            "USAGE_HISTORY_CAP_NOTE",
            "With a data cap set, today and the current period never show more than the data-cap count."))
        self._hour_cap_note = self._caption(c)
        self._hour_cap_note.setText(self._tr(
            "USAGE_HISTORY_HOUR_CAP_NOTE", "Hours show all recorded traffic. Your data-cap count can differ."))
        for w in (self._period_note, self._estimated_note, self._footnote, self._cap_note, self._hour_cap_note):
            w.setVisible(False)
            root.addWidget(w)

        foot = QHBoxLayout()
        self._hours_btn = QPushButton(self._tr("USAGE_HISTORY_HOURLY", "Usage by hour"))
        self._hours_btn.setStyleSheet(su.monitor_button_style())
        self._hours_btn.setEnabled(False)               # until a day is selected
        self._hours_btn.clicked.connect(self._open_selected_day)
        foot.addWidget(self._hours_btn)
        foot.addStretch(1)
        self._export_btn = QPushButton(self._tr("USAGE_HISTORY_EXPORT", "Export CSV…"))
        self._export_btn.setStyleSheet(su.monitor_button_style(accent=True))
        self._export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._export_btn.setEnabled(False)            # nothing to export until the rows are in
        self._export_btn.clicked.connect(self._export)
        foot.addWidget(self._export_btn)
        root.addLayout(foot)
        # No default button: the tables emit activated on Enter and then ignore the key, so the same
        # Enter reaches QDialog, which clicks its default button - "Back to days" once it has focus
        # (auto-default), so Enter on a day row opened its hours and bounced straight back.
        for btn in (self._back_btn, self._hours_btn, self._export_btn):
            btn.setAutoDefault(False)
            btn.setDefault(False)
        self._start_load()

    # ------------------------------------------------------------------ building
    def _footnote_text(self) -> str:
        """Honest per interface mode: in auto mode the odometer meters only the adapter in use while
        history covers every physical one, so the cap's count can read higher OR lower; in every other
        mode they count the same adapters and the cap's count can only be higher (closed-app traffic)."""
        if self._config.get("interface_mode", "auto") == "auto":
            return self._tr(
                "USAGE_HISTORY_FOOTNOTE_AUTO",
                "Recorded while NetSpeedTray was running, for all physical adapters. Your data-cap count "
                "can differ: with Network adapters set to Automatic it counts only the adapter in use, and it also counts traffic "
                "while the app was closed.")
        return self._tr(
            "USAGE_HISTORY_FOOTNOTE",
            "Recorded while NetSpeedTray was running, for the adapters your data usage counts. Your "
            "data-cap count can be higher: it also counts traffic while the app was closed.")

    def _caption(self, c) -> QLabel:
        lbl = QLabel("")
        lbl.setFont(su.font(tokens.TYPE_CAPTION))
        lbl.setWordWrap(True)
        lbl.setStyleSheet(f"color: {c['text_secondary']}; background: transparent;")
        return lbl

    def _build_table(self, c, first_heading: Optional[str] = None) -> QTableWidget:
        t = QTableWidget(0, 4)
        t.setHorizontalHeaderLabels([first_heading or self._tr("USAGE_HISTORY_COL_DATE", "Date"),
                                     self._tr("DOWNLOAD_LABEL", "Download"),
                                     self._tr("UPLOAD_LABEL", "Upload"),
                                     self._tr("USAGE_HISTORY_COL_TOTAL", "Total")])
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        t.setShowGrid(False)
        t.setWordWrap(False)
        t.setAlternatingRowColors(True)
        t.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        t.setFont(su.font(tokens.TYPE_BODY))
        hh = t.horizontalHeader()
        hh.setFont(su.font(tokens.TYPE_CAPTION))
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            hh.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        hh.setHighlightSections(False)
        hh.setDefaultAlignment(Qt.AlignmentFlag.AlignLeading | Qt.AlignmentFlag.AlignVCenter)
        # The Monitor window's thin scrollbars (views/monitor/window.py) and a header that sits on the
        # card instead of the platform's light header strip.
        t.setStyleSheet(
            f"QTableWidget {{ background: {c['card_bg']}; alternate-background-color: {c['subtle_fill']};"
            f" color: {c['text_primary']}; border: 1px solid {c['card_stroke']};"
            f" border-radius: {tokens.RADIUS_CARD}px; }}"
            f"QTableWidget::item {{ padding: 4px 10px; border: none; }}"
            f"QTableWidget::item:selected {{ background: {c['card_stroke']}; color: {c['text_primary']}; }}"
            f"QHeaderView {{ background: transparent; border: none; }}"
            f"QHeaderView::section {{ background: {c['card_bg']}; color: {c['text_secondary']};"
            f" border: none; border-bottom: 1px solid {c['card_stroke']}; padding: 6px 10px; }}"
            f"QTableCornerButton::section {{ background: transparent; border: none; }}"
            f"QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}"
            f"QScrollBar::handle {{ background: {c['card_stroke']}; border-radius: 4px; }}"
            f"QScrollBar::handle:vertical {{ min-height: 24px; margin: 1px 2px; }}"
            f"QScrollBar::handle:hover {{ background: {c['text_secondary']}; }}"
            f"QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}"
            f"QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}")
        return t

    # ------------------------------------------------------------------ loading (reader thread)
    def _start_load(self, day: Optional[date] = None) -> None:
        self._load_seq += 1
        self._reading_day = day
        self._thread_ident = None
        if day is None:
            # A day's hours are later read up to this same end, so today's hours add up to today's row.
            self._days_end = datetime.now()
            fn = partial(_load, self._ws, self._days_end)
        else:
            fn = partial(self._ws.get_metered_hourly_volume, day, self._days_end)
        self._thread = QThread()
        self._loader = _Loader(fn)
        self._loader.moveToThread(self._thread)
        self._loader.loaded.connect(self._on_loaded)
        self._load_requested.connect(self._loader.run)
        bind_reader_thread(self._thread, self._ws, self._set_thread_ident)
        _keep_reader(self._thread, self._loader)
        self._thread.start()
        self._load_requested.emit(self._load_seq)

    def _set_thread_ident(self, ident: int) -> None:
        self._thread_ident = ident

    def is_loaded(self) -> bool:
        return self._loaded

    @pyqtSlot(int, object)
    def _on_loaded(self, seq: int, rows) -> None:
        if self._closed or seq != self._load_seq or sip.isdeleted(self):
            return
        self._stop_loader()
        if self._reading_day is None:
            self.set_days(rows)
        elif self._reading_day == self._hour_day:
            self._render_hours(rows)
        elif self._hour_day is not None:
            # The user went back and opened a different day while this read was in flight.
            self._start_load(self._hour_day)

    def set_days(self, days) -> None:
        """Fill the sheet from ``DayVolume`` entries (None = history could not be read;
        ``_PENDING_UPGRADE`` = a 2.1 file waiting for its upgrade)."""
        self._loaded = True
        if days == _PENDING_UPGRADE:
            self._days = None
            self._status.setText(self._tr(
                "USAGE_HISTORY_PENDING_UPGRADE",
                "Usage history will be available once your history has been upgraded to 2.2."))
            return
        if days is None:
            self._days = None
            self._status.setText(self._tr("USAGE_HISTORY_UNAVAILABLE",
                                          "Usage history can't be read right now. Try again in a moment."))
            return
        self._ceiling = None
        if self._period_ceiling is not None:
            try:
                self._ceiling = self._period_ceiling()
            except Exception as e:
                self.logger.debug("period ceiling unavailable: %s", e)
        today_cap = self._ceiling[1] if self._ceiling else None
        self._days = U.day_rows(U.clamp_day(list(days), date.today(), today_cap))
        self._render()

    def _rows(self) -> List[U.UsageRow]:
        days = self._days or []
        if self._view == VIEW_MONTHS:
            rows = U.month_rows(days, self._reset_day)
        elif self._view == VIEW_YEARS:
            rows = U.year_rows(days)
        else:
            return list(days)
        if self._ceiling:
            rows = U.clamp_current_period(rows, days, date.today(), *self._ceiling)
        return rows

    def _on_view_changed(self, value) -> None:
        if self._hour_day is not None:
            self._back_to_days()
        self._view = value if value in (VIEW_DAYS, VIEW_MONTHS, VIEW_YEARS) else VIEW_DAYS
        if self._days is not None:
            self._render()

    def _render(self) -> None:
        rows = list(reversed(self._rows()))            # newest first
        empty = not rows
        self._status.setText(self._tr("USAGE_HISTORY_EMPTY", "No usage recorded yet.") if empty else "")
        self._status.setVisible(empty)
        self._table.setVisible(not empty)
        self._export_btn.setEnabled(not empty)
        self._footnote.setVisible(True)
        self._cap_note.setVisible(bool(self._ceiling))
        t = self._table
        t.clearSelection()                              # a row picked in another view is not a day
        self._fill_table(t, rows, self.row_label)
        self._update_hours_btn()
        self._estimated_note.setVisible(any(r.estimated for r in rows))
        show_period = self._view == VIEW_MONTHS and bool(self._reset_day)
        if show_period:
            tmpl = self._tr("USAGE_HISTORY_PERIOD_NOTE",
                            "Months follow your data-cap billing period, which starts on day {day}.")
            try:
                self._period_note.setText(tmpl.format(day=fixed_digits(self._reset_day, self._i18n)))
            except Exception:
                self._period_note.setText(tmpl)
        self._period_note.setVisible(show_period)

    def _fill_table(self, t: QTableWidget, rows: List[U.UsageRow], label) -> None:
        t.setRowCount(len(rows))
        note = self._tr("USAGE_RECORDED_HISTORY_NOTE", "")
        hour_tip = self._tr("USAGE_HISTORY_HOURLY", "Usage by hour")
        num_align = Qt.AlignmentFlag.AlignTrailing | Qt.AlignmentFlag.AlignVCenter
        for i, r in enumerate(rows):
            cells = [label(r)] + [self._size(v, r.estimated) for v in (r.down_bytes, r.up_bytes, r.total_bytes)]
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if col:
                    item.setTextAlignment(num_align)
                if r.estimated and note:
                    item.setToolTip(note)
                if col == 0 and r.kind == U.KIND_DAY:
                    item.setData(Qt.ItemDataRole.UserRole, r.key)
                    item.setToolTip(hour_tip)
                if col == 0 and r.kind == U.KIND_HOUR:
                    item.setData(Qt.ItemDataRole.UserRole, int(r.start.timestamp()))
                t.setItem(i, col, item)
        t.resizeRowsToContents()

    # ------------------------------------------------------------------ hourly drill-down
    def _update_hours_btn(self) -> None:
        """The "Usage by hour" button opens the selected day: enabled only on Days with a day selected."""
        self._hours_btn.setEnabled(self._view == VIEW_DAYS
                                   and bool(self._table.selectionModel().selectedRows()))

    def _open_selected_day(self) -> None:
        selected = self._table.selectionModel().selectedRows()
        if selected:
            self._open_hourly(selected[0].row(), 0)

    def _open_hourly(self, row: int, _column: int) -> None:
        if self._view != VIEW_DAYS or self._hour_day is not None:
            return
        item = self._table.item(row, 0)
        if item is None or not item.data(Qt.ItemDataRole.UserRole):
            return
        self._hour_day = date.fromisoformat(item.data(Qt.ItemDataRole.UserRole))
        self._hours = []
        self._table.hide()
        self._seg.hide()
        self._hour_date.setText(self._day_label(self._hour_day))
        self._hour_date.show()
        self._back_btn.show()
        self._back_btn.setFocus()
        self._cap_note.hide()
        self._estimated_note.hide()
        self._hours_btn.hide()
        self._export_btn.setEnabled(False)
        self._status.setText(self._tr("STATS_DETAIL_LOADING", "Reading history…"))
        self._status.show()
        if self._thread is None:
            self._start_load(self._hour_day)

    def _back_to_days(self) -> None:
        self._hour_day = None
        self._hours = []
        self._hour_date.hide()
        self._back_btn.hide()
        self._hour_cap_note.hide()
        self._chart.hide()
        self._hour_table.hide()
        self._status.hide()
        self._seg.show()
        self._table.show()
        self._table.setFocus()
        self._estimated_note.setVisible(any(r.estimated for r in self._days or ()))
        self._cap_note.setVisible(bool(self._ceiling))
        self._hours_btn.show()
        self._update_hours_btn()
        self._export_btn.setEnabled(True)

    def _render_hours(self, hours) -> None:
        if self._hour_day is None:
            return
        if hours is None:
            self._status.setText(self._tr("USAGE_HISTORY_UNAVAILABLE",
                                          "Usage history can't be read right now. Try again in a moment."))
            return
        start, end = local_day_bounds(self._hour_day)
        stamps = range(start, end, 3600)
        # Only the day's own hour slots: one the day has none for (the time zone changed between the
        # read and this render, say) is skipped rather than a KeyError below.
        rows = U.hour_rows(hours)
        self._hours = [r for r in rows if int(r.start.timestamp()) in stamps]
        if len(self._hours) != len(rows):
            self.logger.debug("skipped %d hour row(s) outside %s", len(rows) - len(self._hours),
                              self._hour_day.isoformat())
        if not self._hours:
            self._status.setText(self._tr("USAGE_HISTORY_EMPTY", "No usage recorded yet."))
            return

        starts = {stamp: datetime.fromtimestamp(stamp, timezone.utc).astimezone() for stamp in stamps}
        clocks = {stamp: self._locale.toString(QTime(dt.hour, dt.minute), QLocale.FormatType.ShortFormat)
                  for stamp, dt in starts.items()}
        duplicates = Counter(clocks.values())
        rtl = getattr(self._i18n, "is_rtl", False)
        labels = {}
        for stamp, clock in clocks.items():
            if duplicates[clock] > 1:
                # The offset tells the two occurrences of a repeated hour apart. RTL (he_IL): one
                # left-to-right unit (LRE ... PDF, as _size), or it shows as "(0400-) 1:00".
                clock = f"{clock} ({starts[stamp]:%z})"
                clock = f"\u202a{clock}\u202c" if rtl else clock
            labels[stamp] = clock
        volumes = {int(row.start.timestamp()): row.total_bytes for row in self._hours}
        self._chart.set_hours([(stamp, clocks[stamp], volumes.get(stamp)) for stamp in stamps])
        self._fill_table(self._hour_table, self._hours, lambda row: labels[int(row.start.timestamp())])
        self._hour_table.clearSelection()
        self._chart.select_hour(None)
        self._chart.show()
        self._hour_table.show()
        self._status.hide()
        self._estimated_note.setVisible(any(r.estimated for r in self._hours))
        self._hour_cap_note.setVisible(bool(self._ceiling) and self._hour_day == date.today())
        self._export_btn.setEnabled(True)

    def _select_chart_hour(self, timestamp: int) -> None:
        for index, row in enumerate(self._hours):
            if int(row.start.timestamp()) == timestamp:
                self._hour_table.setCurrentCell(index, 0)
                self._hour_table.scrollToItem(self._hour_table.item(index, 0))
                self._chart.select_hour(timestamp)
                return

    def _highlight_hour(self, row: int, _column: int, _previous_row: int, _previous_col: int) -> None:
        item = self._hour_table.item(row, 0)
        self._chart.select_hour(item.data(Qt.ItemDataRole.UserRole) if item is not None else None)

    # ------------------------------------------------------------------ formatting
    def _size(self, value: float, estimated: bool) -> str:
        v, unit = format_data_size(float(value), self._i18n, precision=2)
        text = f"{format_decimal(v, self._i18n, 2)} {unit}"
        text = f"{_ESTIMATED_MARK}{text}" if estimated else text
        # RTL (he_IL): one left-to-right unit (LRE ... PDF, as connection_check.py), or the bidi
        # algorithm shows "~1.23 GB" as "GB 1.23~".
        return f"‪{text}‬" if getattr(self._i18n, "is_rtl", False) else text

    def _short_date(self, d: date) -> str:
        """The locale's short date with a four-digit year (``M/d/yy`` -> ``M/d/yyyy``)."""
        fmt = self._locale.dateFormat(QLocale.FormatType.ShortFormat)
        if "yyyy" not in fmt:
            fmt = fmt.replace("yy", "yyyy")
        return self._locale.toString(QDate(d.year, d.month, d.day), fmt)

    def _day_label(self, d: date) -> str:
        """The short weekday and the short date, as a day row and the hourly view's header show it."""
        qd = QDate(d.year, d.month, d.day)
        dow = self._locale.dayName(qd.dayOfWeek(), QLocale.FormatType.ShortFormat)
        return f"{dow} {self._short_date(d)}"

    def row_label(self, r: U.UsageRow) -> str:
        if r.kind == U.KIND_DAY:
            return self._day_label(r.start)
        if r.kind == U.KIND_MONTH:
            month = self._locale.standaloneMonthName(r.start.month, QLocale.FormatType.LongFormat)
            tmpl = self._tr("USAGE_HISTORY_MONTH_FORMAT", "{month} {year}")
            # The year in the digits Qt writes the day rows' dates in (Bengali: ২০২৬, as in ৩/১১/২০২৬).
            year = fixed_digits(r.start.year, self._i18n)
            try:
                return tmpl.format(month=month, year=year)
            except Exception:
                return f"{month} {year}"
        if r.kind == U.KIND_PERIOD:
            return f"{self._short_date(r.start)} – {self._short_date(r.end)}"
        return fixed_digits(r.start.year, self._i18n)

    # ------------------------------------------------------------------ export
    def _export(self) -> None:
        rows = self._hours if self._hour_day is not None else self._rows()
        if not rows:
            return
        suffix = f"hours-{self._hour_day.isoformat()}" if self._hour_day is not None else (
            f"{self._view}-{date.today().isoformat()}")
        name = f"NetSpeedTray-usage-{suffix}.csv"
        path, _sel = QFileDialog.getSaveFileName(
            self, self._tr("STATS_DETAIL_EXPORT_SAVE", "Save export"), name, "CSV (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        try:
            U.write_csv(path, rows)
        except Exception as e:
            self.logger.error("Usage CSV export failed: %s", e, exc_info=True)
            QMessageBox.warning(self, self._tr("USAGE_HISTORY_TITLE", "Usage history"),
                                self._tr("STATS_DETAIL_EXPORT_FAIL", "Could not write the export:") + f"\n{e}")
            return
        box = QMessageBox(self)
        box.setWindowTitle(self._tr("USAGE_HISTORY_TITLE", "Usage history"))
        box.setText(self._tr("STATS_DETAIL_EXPORT_OK", "Exported:") + f"\n{os.path.basename(path)}")
        open_btn = box.addButton(self._tr("STATS_DETAIL_OPEN_FOLDER", "Open folder"),
                                 QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() is open_btn:
            reveal_in_explorer(path)

    # ------------------------------------------------------------------ lifecycle
    def _stop_loader(self, interrupt_first: bool = False) -> None:
        thread, loader = self._thread, self._loader
        self._thread = self._loader = None
        if thread is None:
            return
        try:
            loader.loaded.disconnect(self._on_loaded)
            self._load_requested.disconnect(loader.run)
        except (TypeError, RuntimeError):
            pass
        if interrupt_first and thread.isRunning():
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
        self._load_seq += 1
        self._stop_loader(interrupt_first=True)

    def keyPressEvent(self, event) -> None:  # Qt override
        # Esc in a day's hours goes back to the days; on the days it closes the sheet (QDialog's own).
        if event.key() == Qt.Key.Key_Escape and self._hour_day is not None:
            self._back_to_days()
            event.accept()
            return
        super().keyPressEvent(event)

    def done(self, r: int) -> None:  # Qt override
        self._close_loader()
        super().done(r)

    def exec(self) -> int:
        try:
            return super().exec()
        finally:
            self._close_loader()

    def _tr(self, key: str, default: str) -> str:
        return _tr(self._i18n, key, default)


def open_usage_history(main_widget, config: Optional[Dict[str, Any]], i18n, parent=None) -> None:
    """Open the sheet modally - the one entry point the Overview's usage card ("Usage by day") and the
    widget's right-click "Usage history" item (#619) share. ``parent`` None (the menu) makes it a window
    of its own. No-op without a widget state."""
    ws = getattr(main_widget, "widget_state", None)
    if ws is None:
        return

    def period_ceiling():
        # The usage card's own rule with a cap set: its period row IS the odometer, and Today never
        # reads above it. (period start, (up, down)), else None.
        cap_set = getattr(main_widget, "_usage_cap_set", None)
        if cap_set is None or not cap_set():
            return None
        return date.fromisoformat(ws.get_usage_period_key()), tuple(ws.get_usage_this_period())

    sheet = None
    try:
        sheet = UsageHistorySheet(ws, config if config is not None else {}, i18n,
                                  period_ceiling=period_ceiling, parent=parent)
        sheet.exec()
    except Exception as e:
        logging.getLogger("NetSpeedTray.UsageHistorySheet").error(
            "Could not open usage history: %s", e, exc_info=True)
    finally:
        # Parented to the Monitor window, an opened sheet would otherwise stay alive as its child until
        # the Monitor closed; quitting mid-exec() can already have deleted it (the Stats-detail rule).
        if sheet is not None and not sip.isdeleted(sheet):
            sheet.deleteLater()
