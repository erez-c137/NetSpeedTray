"""
#334 UI: the Usage history sheet (Overview usage card -> "Usage by day"), the card's link, the
WidgetState wiring (same adapters as the card's Today), and Settings > Advanced > Back up history.
"""
import csv
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtWidgets import QFileDialog, QMessageBox

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core.db import schema_v8 as S8
from netspeedtray.core.db.history_reader import DayVolume, HourVolume, V8HistoryReader, local_day_bounds
from netspeedtray.core.widget_state import WidgetState
from netspeedtray.views.monitor.usage_history_sheet import (
    UsageHistorySheet, VIEW_DAYS, VIEW_MONTHS, VIEW_YEARS)

TODAY = date.today()


class _FrozenDate(date):
    """The sheet's ``date``, pinned to the module's TODAY: a suite run that crosses midnight otherwise
    compares the import-time day with the sheet's own date.today() (failed 2026-11-09 00:0x)."""

    @classmethod
    def today(cls):
        return TODAY


@pytest.fixture(autouse=True)
def _pin_today(monkeypatch):
    import netspeedtray.views.monitor.usage_history_sheet as sheet_mod
    monkeypatch.setattr(sheet_mod, "date", _FrozenDate)


def _days():
    """60 days ending today; days 50-59 back are pre-2.2 (estimated)."""
    out = []
    for i in range(60):
        d = TODAY - timedelta(days=i)
        out.append(DayVolume(d, 0, 1e9, 5e9, i >= 50))
    return list(reversed(out))


class _WS:
    def __init__(self, days):
        self._days = days
        self.calls = 0

    def get_metered_daily_volume(self, start, end):
        self.calls += 1
        return self._days


def _sheet(qt_owned, days=None, config=None, ceiling=None, lang="en_US"):
    ws = _WS(_days() if days is None else days)
    s = qt_owned(UsageHistorySheet(ws, config or {}, I18nStrings(lang),
                                   period_ceiling=(lambda: ceiling) if ceiling else None))
    return s, ws


def _cells(s, row):
    return [s._table.item(row, c).text() for c in range(4)]


def test_loads_on_a_reader_thread_and_lists_days_newest_first(qt_owned, qtbot):
    s, ws = _sheet(qt_owned)
    qtbot.waitUntil(s.is_loaded, timeout=5000)
    assert ws.calls == 1
    assert s._table.rowCount() == 60
    first = _cells(s, 0)
    assert TODAY.strftime("%m/%d/%Y").lstrip("0").replace("/0", "/") in first[0]   # en_US M/d/yyyy
    assert first[1:] == ["5.00 GB", "1.00 GB", "6.00 GB"]
    assert _cells(s, 59)[1] == "~5.00 GB"                       # the oldest day is estimated
    assert not s._estimated_note.isHidden() and not s._footnote.isHidden()
    assert s._export_btn.isEnabled()


def test_months_and_years_sum_the_days(qt_owned):
    s, _ws = _sheet(qt_owned)
    s.set_days(_days())
    s._seg.setValue(VIEW_YEARS)
    s._on_view_changed(VIEW_YEARS)
    total_down = sum(float(_cells(s, r)[1].strip("~").split()[0]) for r in range(s._table.rowCount()))
    assert total_down == pytest.approx(300.0)                   # 60 days x 5 GB
    s._on_view_changed(VIEW_MONTHS)
    months = [_cells(s, r) for r in range(s._table.rowCount())]
    assert 2 <= len(months) <= 3
    assert months[0][0] == f"{TODAY.strftime('%B')} {TODAY.year}"
    assert s._period_note.isHidden()                            # calendar months: no billing-period line


def test_months_follow_the_billing_period_with_a_reset_day(qt_owned):
    cfg = {"data_cap_enabled": True, "data_cap_gb": 100, "data_cap_reset_day": 15}
    s, _ws = _sheet(qt_owned, config=cfg)
    s.set_days(_days())
    s._on_view_changed(VIEW_MONTHS)
    label = _cells(s, 0)[0]
    assert " – " in label                                       # "M/15/yyyy – M/14/yyyy"
    assert not s._period_note.isHidden() and "day 15" in s._period_note.text()
    newest = s._rows()[-1]
    assert newest.start.day == 15 and newest.start <= TODAY <= newest.end


def test_today_row_takes_the_cards_cap_clamp(qt_owned):
    s, _ws = _sheet(qt_owned, ceiling=(TODAY.replace(day=1), (0.5e9, 2e9)))
    s.set_days(_days())
    assert _cells(s, 0)[1:] == ["2.00 GB", "500.00 MB", "2.50 GB"]
    assert _cells(s, 1)[1] == "5.00 GB"                         # only today is clamped


def test_empty_and_unreadable_states(qt_owned):
    s, _ws = _sheet(qt_owned, days=[])
    s.set_days([])
    assert s._table.isHidden() and not s._export_btn.isEnabled()
    assert s._status.text() == I18nStrings("en_US").USAGE_HISTORY_EMPTY
    s.set_days(None)
    assert s._status.text() == I18nStrings("en_US").USAGE_HISTORY_UNAVAILABLE


def test_export_writes_the_shown_view_in_bytes(qt_owned, tmp_path, monkeypatch):
    s, _ws = _sheet(qt_owned)
    s.set_days(_days())
    s._on_view_changed(VIEW_MONTHS)
    out = tmp_path / "u"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: 0)
    s._export()
    rows = list(csv.reader((tmp_path / "u.csv").open(encoding="utf-8")))
    assert rows[0] == ["date", "download_bytes", "upload_bytes", "total_bytes", "estimated"]
    assert sum(int(r[1]) for r in rows[1:]) == 300 * 10 ** 9
    assert rows[-1][0] == f"{TODAY.year:04d}-{TODAY.month:02d}"     # oldest first in the file
    assert {r[4] for r in rows[1:]} <= {"true", "false"}


def test_open_day_click_bar_and_export_the_same_hourly_rows(qt_owned, qtbot, tmp_path, monkeypatch):
    sheet, ws = _sheet(qt_owned)
    queries = []
    start, _ = local_day_bounds(TODAY)

    def read(day, end_time=None):
        queries.append((day, end_time, threading.get_ident()))
        return [HourVolume(start, 500, 1500, False), HourVolume(start + 7200, 100, 900, True)]

    ws.get_metered_hourly_volume = read
    sheet.show()
    qtbot.waitUntil(sheet.is_loaded)
    assert not sheet._hours_btn.isEnabled()                     # nothing selected: nothing to open
    day = sheet._table.visualItemRect(sheet._table.item(0, 0)).center()
    qtbot.mouseClick(sheet._table.viewport(), Qt.MouseButton.LeftButton, pos=day)
    assert sheet._table.isVisible() and sheet._hours_btn.isEnabled() and not queries   # a click selects
    qtbot.mouseDClick(sheet._table.viewport(), Qt.MouseButton.LeftButton, pos=day)
    qtbot.waitUntil(lambda: sheet._hour_table.isVisible())
    # Read up to the day rows' own end, so today's hours add up to today's row.
    assert [(d, end) for d, end, _ in queries] == [(TODAY, sheet._days_end)]
    assert queries[0][2] != threading.get_ident()
    assert sheet._hour_date.text() == sheet._table.item(0, 0).text()    # weekday and date, as the row
    assert sheet._hour_table.rowCount() == 2
    assert sheet._chart._hours[1][2] is None
    assert sheet._chart._hours[2][2] == 1000
    assert sheet._hour_table.item(1, 3).text().startswith("~")

    plot = sheet._chart._plot()
    bar = QPoint(round(plot.left() + 2.5 * plot.width() / len(sheet._chart._hours)), round(plot.center().y()))
    qtbot.mouseClick(sheet._chart, Qt.MouseButton.LeftButton, pos=bar)
    assert sheet._hour_table.currentRow() == 1
    assert sheet._chart._selected == start + 7200

    out = tmp_path / "hours.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: 0)
    sheet._export_btn.click()
    with out.open(encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["hour_start", "download_bytes", "upload_bytes", "total_bytes", "estimated"]
    assert datetime.fromisoformat(rows[1][0]).timestamp() == start
    assert rows[1][1:] == ["1500", "500", "2000", "false"]
    assert rows[2][1:] == ["900", "100", "1000", "true"]
    # Esc goes back to the days (the sheet stays open), with the opened day still selected.
    qtbot.keyClick(sheet._hour_table, Qt.Key.Key_Escape)
    assert sheet.isVisible() and sheet._table.isVisible() and sheet._hour_table.isHidden()
    assert sheet._table.rowCount() == 60 and sheet._hours_btn.isEnabled()
    qtbot.keyClick(sheet._table, Qt.Key.Key_Escape)             # on the days, Esc closes it
    assert not sheet.isVisible()


def test_switching_days_drops_an_older_hourly_read(qt_owned, qtbot):
    sheet, ws = _sheet(qt_owned)
    entered, release = threading.Event(), threading.Event()
    yesterday = TODAY - timedelta(days=1)

    def read(day, end_time=None):
        if day == TODAY:
            entered.set()
            release.wait(5)
        start, _ = local_day_bounds(day)
        return [HourVolume(start, 0, 100, False)]

    ws.get_metered_hourly_volume = read
    qtbot.waitUntil(sheet.is_loaded)
    try:
        sheet._table.cellActivated.emit(0, 0)
        qtbot.waitUntil(entered.is_set)
        sheet._back_btn.click()
        sheet._table.cellActivated.emit(1, 0)
        assert sheet._hour_day == yesterday
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(sheet._hours))
    assert sheet._hours[0].start.date() == yesterday


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_enter_on_a_day_opens_its_hours_and_stays_there(qt_owned, qtbot, key):
    """The table emits activated on Enter and then ignores the key, so the same Enter reaches the
    dialog - which clicked "Back to days" (an auto-default button that had just taken focus) and
    bounced straight back to the days. No sheet button is a default button."""
    sheet, ws = _sheet(qt_owned)
    opened = []
    ws.get_metered_hourly_volume = lambda day, end_time=None: (
        opened.append(day) or [HourVolume(local_day_bounds(day)[0], 0, 100, False)])
    sheet.show()
    qtbot.waitExposed(sheet)
    qtbot.waitUntil(sheet.is_loaded)
    sheet.activateWindow()
    sheet._table.setFocus()
    sheet._table.setCurrentCell(1, 0)
    qtbot.keyClick(sheet._table, key)
    assert sheet._hour_day == TODAY - timedelta(days=1)
    qtbot.waitUntil(lambda: sheet._hour_table.isVisible())
    assert sheet._table.isHidden() and opened == [TODAY - timedelta(days=1)]
    qtbot.keyClick(sheet._hour_table, key)                      # Enter on an hour does nothing either
    assert sheet._hour_day == TODAY - timedelta(days=1) and sheet._hour_table.isVisible()
    from PyQt6.QtWidgets import QPushButton
    assert not any(b.autoDefault() or b.isDefault() for b in sheet.findChildren(QPushButton))


def test_an_hour_outside_the_day_is_skipped(qt_owned, caplog):
    """An hour the day has no slot for (before midnight, at or after the next one, or off the hour -
    e.g. the time zone changed between the read and the render) is skipped and logged, not a
    KeyError that leaves the sheet on "Reading history..."."""
    import logging
    sheet, _ws = _sheet(qt_owned)
    sheet.set_days(_days())
    day = TODAY - timedelta(days=1)
    start, end = local_day_bounds(day)
    sheet._hour_day = day
    with caplog.at_level(logging.DEBUG, logger="NetSpeedTray.UsageHistorySheet"):
        sheet._render_hours([HourVolume(start - 3600, 1, 1, False), HourVolume(start, 0, 100, False),
                             HourVolume(start + 1800, 5, 5, False), HourVolume(end, 7, 7, False)])
    assert [int(r.start.timestamp()) for r in sheet._hours] == [start]
    assert sheet._hour_table.rowCount() == 1 and sheet._hour_table.item(0, 3).text().startswith("100")
    assert sum(v or 0 for _, _, v in sheet._chart._hours) == 100
    assert sum("outside" in r.getMessage() for r in caplog.records) == 1
    sheet._render_hours([HourVolume(end, 7, 7, False)])          # nothing left: the empty state
    assert sheet._hours == [] and "No usage" in sheet._status.text()


def test_usage_by_hour_opens_the_selected_day_and_only_on_days(qt_owned, qtbot):
    sheet, ws = _sheet(qt_owned)
    opened = []
    ws.get_metered_hourly_volume = lambda day, end_time=None: opened.append(day) or []
    qtbot.waitUntil(sheet.is_loaded)
    assert not sheet._hours_btn.isEnabled()
    sheet._table.selectRow(2)
    assert sheet._hours_btn.isEnabled()
    sheet._on_view_changed(VIEW_MONTHS)
    assert not sheet._hours_btn.isEnabled()                     # a month is not a day
    sheet._on_view_changed(VIEW_DAYS)
    assert not sheet._hours_btn.isEnabled()                     # nor is a row picked on Months
    sheet._table.selectRow(2)
    sheet._hours_btn.click()
    qtbot.waitUntil(lambda: bool(opened))
    assert opened == [TODAY - timedelta(days=2)]


# A 25-hour day (fall back) in a subprocess with TZ set, as test_usage_history_334's DST test: the
# repeated hour's two rows carry their UTC offsets, as one left-to-right unit in an RTL language.
_REPEATED_HOUR_PROBE = textwrap.dedent(r"""
    import json, os, sys
    from datetime import date
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, sys.argv[1])
    from PyQt6.QtWidgets import QApplication
    app = QApplication([])
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.core.db.history_reader import HourVolume, local_day_bounds

    class WS:
        def get_metered_daily_volume(self, start, end):
            return []

    from netspeedtray.views.monitor.usage_history_sheet import UsageHistorySheet
    out = {}
    for lang in ("en_US", "he_IL"):
        sheet = UsageHistorySheet(WS(), {}, I18nStrings(lang))
        while not sheet.is_loaded():
            app.processEvents()
        sheet._hour_day = date(2026, 11, 1)
        start, end = local_day_bounds(sheet._hour_day)
        sheet._render_hours([HourVolume(t, 0, 1, False) for t in range(start, end, 3600)])
        out[lang] = [sheet._hour_table.item(r, 0).text() for r in range(sheet._hour_table.rowCount())]
    print(json.dumps(out))
    sys.stdout.flush()
    os._exit(0)
""")


def test_repeated_hour_labels_carry_their_offset_left_to_right(tmp_path):
    probe = tmp_path / "probe.py"
    probe.write_text(_REPEATED_HOUR_PROBE, encoding="utf-8")
    out = subprocess.run([sys.executable, str(probe), str(Path(__file__).resolve().parents[3])],
                         env=dict(os.environ, TZ="EST5EDT"), capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    labels = json.loads(out.stdout)
    assert len(labels["en_US"]) == len(labels["he_IL"]) == 25
    assert [t[-7:] for t in labels["en_US"] if "(" in t] == ["(-0400)", "(-0500)"]
    repeated = [t for t in labels["he_IL"] if "(" in t]
    assert [t[-8:] for t in repeated] == ["(-0400)\u202c", "(-0500)\u202c"]
    assert all(t.startswith("\u202a") for t in repeated)
    assert not any("\u202a" in t for t in labels["en_US"] + [t for t in labels["he_IL"] if "(" not in t])


@pytest.mark.parametrize("lang", ["de_DE", "he_IL", "ja_JP", "hu_HU"])
def test_localized_labels(qt_owned, lang):
    s, _ws = _sheet(qt_owned, lang=lang)
    s.set_days(_days())
    s._on_view_changed(VIEW_MONTHS)
    label = _cells(s, 0)[0]
    assert str(TODAY.year) in label and "{" not in label
    if lang == "de_DE":
        assert _cells(s, 0)[1].endswith("GB") and "," in _cells(s, 0)[1]    # 5,00 GB


def test_usage_card_link_emits(q_app, qt_owned):
    from netspeedtray.views.monitor.overview.tiles import UsageTile
    t = qt_owned(UsageTile(I18nStrings("en_US")))
    got = []
    t.usage_history_requested.connect(lambda: got.append(1))
    t._history_link.click()
    assert got == [1]
    t.set((1.0, 2.0), (3.0, 4.0), (5.0, 10.0, 50.0))            # cap set: hint hidden, link stays
    assert t._cap_hint.isHidden() and not t._history_link.isHidden()


def test_widget_state_daily_volume_uses_the_cards_scope(tmp_path):
    """Through WidgetState: the sheet's today row == get_metered_volume_for_period(midnight, now)."""
    from netspeedtray.core.db import writer_v8 as W
    p = tmp_path / "h.db"
    c = sqlite3.connect(p)
    S8.create_v8_schema(c)
    c.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
    c.commit()
    # A fixed midday clock: with the real one, a run in the first minute after midnight had no
    # sample in "today" yet (the last one is a minute before now) and the [0] below raised.
    now = int(datetime(2026, 10, 23, 12, 0, 0).timestamp())
    w = W.WriterV8(c, version="t", poll_ms=1000, is_physical=lambda n: n == "Ethernet")
    for i in range(0, 3 * 3600, 60):
        w.add_net_sample(W.NetSample(ts=now - 3 * 3600 + i, dt_ms=1000, byte_deltas={
            "Ethernet": (100, 1_000), "ProtonVPN": (100, 1_000)}))
    w.flush(now)
    c.close()
    reader = V8HistoryReader(lambda: sqlite3.connect(p), lambda: p, clock=lambda: now)
    for mode in ("auto", "all_virtual", "selected"):
        cfg = {"interface_mode": mode, "selected_interfaces": ["ProtonVPN"], "excluded_interfaces": []}
        ws = SimpleNamespace(db_worker=object(), history_reader=reader, config=cfg)
        now_dt = datetime.fromtimestamp(now)
        midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        card = WidgetState.get_metered_volume_for_period(ws, midnight, now_dt)
        days = WidgetState.get_metered_daily_volume(ws, None, now_dt)
        today = [d for d in days if d.day == now_dt.date()][0]
        assert (today.up_bytes, today.down_bytes) == (card.up_bytes, card.down_bytes), mode
    assert WidgetState.get_metered_daily_volume(SimpleNamespace(db_worker=None), None, None) is None


def test_widget_state_hourly_volume_uses_the_cards_scope(tmp_path):
    """Through WidgetState: a day's hours count the adapters the card meters, per interface mode (the
    two adapters move different amounts, so a wrong scope shows in the sum)."""
    from netspeedtray.core.db import writer_v8 as W
    p = tmp_path / "h.db"
    c = sqlite3.connect(p)
    S8.create_v8_schema(c)
    c.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
    c.commit()
    now = int(datetime(2026, 10, 23, 12, 0, 0).timestamp())     # fixed midday, as the test above
    w = W.WriterV8(c, version="t", poll_ms=1000, is_physical=lambda n: n == "Ethernet")
    for i in range(0, 3 * 3600, 60):
        w.add_net_sample(W.NetSample(ts=now - 3 * 3600 + i, dt_ms=1000, byte_deltas={
            "Ethernet": (100, 1_000), "ProtonVPN": (200, 2_000)}))
    w.flush(now)
    c.close()
    reader = V8HistoryReader(lambda: sqlite3.connect(p), lambda: p, clock=lambda: now)
    now_dt = datetime.fromtimestamp(now)
    samples = 3 * 60
    for mode, (up, down) in {"auto": (100, 1_000), "all_virtual": (300, 3_000),
                             "selected": (200, 2_000)}.items():
        cfg = {"interface_mode": mode, "selected_interfaces": ["ProtonVPN"], "excluded_interfaces": []}
        ws = SimpleNamespace(db_worker=object(), history_reader=reader, config=cfg)
        hours = WidgetState.get_metered_hourly_volume(ws, now_dt.date(), now_dt)
        assert (sum(h.up_bytes for h in hours), sum(h.down_bytes for h in hours)) == (
            samples * up, samples * down), mode
        # An end before the reader's "now" (the day rows' read end): hours stop there, inclusive as
        # daily_volume. Without end_time passed through they would run on to now.
        end_dt = now_dt - timedelta(hours=1)
        hours = WidgetState.get_metered_hourly_volume(ws, now_dt.date(), end_dt)
        upto = (3 * 3600 - 3600) // 60 + 1                       # samples at ts <= end
        assert (sum(h.up_bytes for h in hours), sum(h.down_bytes for h in hours)) == (
            upto * up, upto * down), mode
    assert WidgetState.get_metered_hourly_volume(SimpleNamespace(db_worker=None), now_dt.date()) is None


# ------------------------------------------------------------------ Settings > Advanced > Back up

def _make_db(path: Path) -> None:
    c = sqlite3.connect(path)
    S8.create_v8_schema(c)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
    c.commit()
    c.close()


def test_advanced_backup_runs_off_the_gui_thread_and_reports(qt_owned, qtbot, tmp_path, monkeypatch):
    from netspeedtray.views.settings.pages.advanced import AdvancedPage
    src = tmp_path / "speed_history.db"
    _make_db(src)
    page = qt_owned(AdvancedPage(I18nStrings("en_US"), lambda: None, history_path_callback=lambda: src))
    page.show()                                                # Settings on screen: message boxes
    shown = []
    monkeypatch.setattr(QMessageBox, "exec", lambda self: shown.append(self.text()) or 0)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(("warn", a[2])))
    dest = tmp_path / "out" / "copy.db"
    dest.parent.mkdir()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(dest)[:-3], ""))   # no .db
    assert page.backup_history_btn.isEnabled()
    page._on_backup_clicked()
    assert not page.backup_history_btn.isEnabled()            # busy while the thread runs
    qtbot.waitUntil(lambda: bool(shown), timeout=10000)
    assert page.backup_history_btn.isEnabled() and page._backup_busy.isHidden()
    assert shown[0].startswith(I18nStrings("en_US").BACKUP_HISTORY_DONE) and "copy.db" in shown[0]
    chk = sqlite3.connect(dest)
    assert chk.execute("SELECT value FROM metadata WHERE key='db_version'").fetchone()[0] == "8"
    chk.close()
    # Refused target (the live name): a warning, nothing written.
    shown.clear()
    page.start_backup(src, src.parent / "speed_history.db-wal")
    qtbot.waitUntil(lambda: bool(shown), timeout=10000)
    en = I18nStrings("en_US")
    assert shown[0][0] == "warn" and shown[0][1] == f"{en.BACKUP_HISTORY_FAILED}\n{en.BACKUP_HISTORY_ERR_REFUSED}"


def test_advanced_backup_without_a_history_file(qt_owned, tmp_path, monkeypatch):
    from netspeedtray.views.settings.pages.advanced import AdvancedPage
    page = qt_owned(AdvancedPage(I18nStrings("en_US"), lambda: None,
                                 history_path_callback=lambda: tmp_path / "missing.db"))
    page.show()
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: shown.append(a[2]))
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **k: pytest.fail("no file: no save dialog"))
    page._on_backup_clicked()
    assert shown and I18nStrings("en_US").BACKUP_HISTORY_NO_FILE in shown[0]
    no_cb = qt_owned(AdvancedPage(I18nStrings("en_US"), lambda: None))
    assert not no_cb.backup_history_btn.isEnabled()
