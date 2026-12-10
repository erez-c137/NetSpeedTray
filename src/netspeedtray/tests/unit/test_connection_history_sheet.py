"""
2.3 C5 Connection history - the sheet and its doors: the reader thread and stale replies, the list,
the toast's outage id selecting its row, the Copy text (what was measured, time zone, no addresses),
the empty states, RTL, and every entry point (main widget, Overview health line, hover card,
double-click, Network tab).
"""
import types
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QCoreApplication, Qt

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core import connection_history as CH
from netspeedtray.tests.unit import conn_history_fixture as F
from netspeedtray.views.monitor import connection_history_sheet as S

NOW = 1_796_000_000 + 13 * 3600
DAY = 86400
CFG = {"latency_enabled": True, "latency_public_enabled": True, "latency_public_host": "1.1.1.1"}
EN = I18nStrings("en_US")
HE = I18nStrings("he_IL")
MARKS = ("‏", "‪", "‬")


@pytest.fixture(scope="module")
def week_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("c5ui") / "week.db"
    db, info = F.week_of_drops(path, NOW, public=True, days=7.5, seed=4)
    db.close()
    return path, info


@pytest.fixture
def ws(week_db):
    w, reads = F.threaded_ws(week_db[0], NOW)
    w.get_earliest_data_timestamp = lambda flush=False: datetime.fromtimestamp(NOW - 8 * DAY)
    yield w
    # A sheet still open closes its own thread's connection (bind_reader_thread -> release); wait for
    # the readers before closing the rest, never under a running read.
    for t, _loader in list(S._live_readers):
        try:
            t.quit()
            t.wait(5000)
        except RuntimeError:
            pass
    reads.close_all()


def _sheet(qt_owned, ws, i18n=EN, cfg=CFG, **kw):
    s = qt_owned(S.ConnectionHistorySheet(ws, dict(cfg), i18n, clock=lambda: float(NOW), **kw))
    return s


def _loaded(qtbot, s):
    qtbot.waitUntil(lambda: s.history() is not None, timeout=10000)
    return s.history()


# --------------------------------------------------------------------------------- reading

def test_reads_on_its_own_thread_and_lists_every_entry(qt_owned, qtbot, ws):
    import threading
    seen = []
    real = CH.read_connection_history

    def spy(*a, **k):
        seen.append(threading.get_ident())
        return real(*a, **k)

    S.CH.read_connection_history, saved = spy, S.CH.read_connection_history
    try:
        s = _sheet(qt_owned, ws)
        h = _loaded(qtbot, s)
    finally:
        S.CH.read_connection_history = saved
    assert seen and seen[0] != threading.get_ident()
    assert s.range_key() == constants.network.history.DEFAULT_RANGE
    assert len(s.row_texts()) == len(h.entries) > 0
    assert s.summary_label() == S.summary_text(h, s.range_key(), EN, datetime.fromtimestamp(NOW))
    assert s.summary_label().startswith(f"Internet: {h.summary.count} drops")


def test_a_reply_for_a_range_already_left_is_dropped(qt_owned, qtbot, ws):
    s = _sheet(qt_owned, ws)
    first = _loaded(qtbot, s)
    stale_seq = s._seq
    s._on_range_changed("TIMELINE_24_HOURS")          # a new request: the old seq is stale now
    fake = CH._empty(0.0, 1.0, CFG, ok=True)
    s._on_loaded(stale_seq, fake)                      # the earlier read answering late
    assert s.history() is first
    qtbot.waitUntil(lambda: s.history() is not first, timeout=10000)
    assert s.history() is not fake
    assert s.history().end - s.history().start == pytest.approx(DAY, abs=2)


def test_closing_stops_the_reader_and_ignores_late_replies(qt_owned, qtbot, ws):
    s = _sheet(qt_owned, ws)
    _loaded(qtbot, s)
    thread = s._thread
    s.done(0)
    assert s._closed and s._thread is None
    qtbot.waitUntil(lambda: not thread.isRunning(), timeout=5000)
    before = s.history()
    s._on_loaded(s._seq, CH._empty(0.0, 1.0, CFG, ok=True))
    assert s.history() is before


# --------------------------------------------------------------------- the toast's outage id

def test_outage_id_selects_its_row(qt_owned, qtbot, ws, week_db):
    """A notification's "Show history" (outage id = first lost cycle) opens on that drop's row."""
    _path, info = week_db
    a, _b = sorted(info["gw_lost"])[0]
    s = _sheet(qt_owned, ws, outage_id=a)
    h = _loaded(qtbot, s)
    row = s.selected_row()
    assert row is not None
    e = h.entries[row]
    assert e.kind == CH.KIND_DROP and abs(e.start - a) <= 60
    assert s.chart()._selected == row


def test_an_old_outage_widens_the_range(qt_owned, qtbot, ws):
    old = NOW - 12 * DAY
    s = _sheet(qt_owned, ws, outage_id=old)
    assert s.range_key() == "TIMELINE_MONTH"


def test_a_second_click_reuses_the_open_sheet(qt_owned, qtbot, ws, week_db, monkeypatch):
    _path, info = week_db
    a, _b = sorted(info["an_lost"])[-1]
    s = _sheet(qt_owned, ws)
    _loaded(qtbot, s)
    monkeypatch.setattr(S, "open_sheet", lambda: s)
    mw = types.SimpleNamespace(widget_state=ws, config=dict(CFG))
    S.open_connection_history(mw, None, EN, outage_id=a)
    row = s.selected_row()
    assert row is not None and abs(s.history().entries[row].start - a) <= 60


# ------------------------------------------------------------------------------------ copy text

def _hist(entries, **kw):
    base = dict(start=NOW - 7 * DAY, end=NOW, ok=True, latency_enabled=True, public_enabled=True,
                host="1.1.1.1", summary=CH.Summary("anchor", 1, 120.0, datetime.fromtimestamp(NOW - 3600), 50),
                lanes=(), entries=tuple(entries), app_off=(), asleep=(), unknown_before=None, series=(),
                bin_seconds=600, reach_before=None, router_silent=False, has_data=True)
    base.update(kw)
    return CH.ConnectionHistory(**base)


def _entries():
    return [CH.Entry(CH.KIND_DROP, NOW - 3600, NOW - 3480, 120.0, (CH.LANE_ROUTER, CH.LANE_INTERNET)),
            CH.Entry(CH.KIND_WINDOWS, NOW - 2 * DAY, NOW - 2 * DAY + 420, 420.0),
            CH.Entry(CH.KIND_ADAPTER, NOW - 3 * DAY, NOW - 3 * DAY + 300, 300.0, name="Wi-Fi")]


def test_copy_text_says_what_was_measured_and_the_time_zone():
    now = datetime.fromtimestamp(NOW)
    text = S.copy_text(_hist(_entries()), "TIMELINE_WEEK", EN, now)
    lines = text.split("\n")
    tz = S._tz_text(now)
    assert lines[0].startswith("NetSpeedTray connection history, ")
    assert "Router = pings to your router; Internet = pings to 1.1.1.1." in lines[0]
    assert lines[0].endswith(f"Times are local ({tz}).")
    assert lines[1] == "Windows = Windows' own internet check; its times are approximate."
    assert lines[2].startswith("Internet: 1 drop, 2m down")
    assert lines[3].endswith(" · Router and internet · 2m")
    assert lines[4].startswith("Windows reported no internet, about ")
    assert lines[5].endswith(" · Adapter disconnected · Wi-Fi · 5m")
    assert len(lines) == 6


def test_copy_text_across_a_daylight_saving_change_names_each_rows_offset(monkeypatch):
    """A week that crosses a DST change: the header lists both offsets and every row its own - one
    offset would misplace the rows on the other side by an hour."""
    change = NOW - 2.5 * DAY
    monkeypatch.setattr(S, "_tz_text", lambda d: "UTC+03:00" if d.timestamp() < change else "UTC+02:00")
    text = S.copy_text(_hist(_entries()), "TIMELINE_WEEK", EN, datetime.fromtimestamp(NOW))
    lines = text.split("\n")
    assert lines[0].endswith("Times are local (UTC+03:00 / UTC+02:00).")
    assert lines[3].endswith(" · 2m (UTC+02:00)")                    # 1 hour ago
    assert lines[4].endswith("(UTC+02:00)")                          # 2 days ago
    assert lines[5].endswith(" · 5m (UTC+03:00)")                    # 3 days ago
    # No change in the range: one offset, rows as they are.
    monkeypatch.setattr(S, "_tz_text", lambda d: "UTC+02:00")
    one = S.copy_text(_hist(_entries()), "TIMELINE_WEEK", EN, datetime.fromtimestamp(NOW)).split("\n")
    assert one[0].endswith("Times are local (UTC+02:00).") and one[5].endswith(" · 5m")


def test_copy_text_names_no_address_but_the_chosen_server():
    import re
    text = S.copy_text(_hist(_entries(), host="9.9.9.9"), "TIMELINE_WEEK", EN, datetime.fromtimestamp(NOW))
    assert re.findall(r"\b\d+\.\d+\.\d+\.\d+\b", text) == ["9.9.9.9"]
    router_only = S.copy_text(_hist(_entries(), public_enabled=False), "TIMELINE_WEEK", EN,
                              datetime.fromtimestamp(NOW))
    assert not re.findall(r"\b\d+\.\d+\.\d+\.\d+\b", router_only)
    assert "internet-side outages weren't checked" in router_only
    # The internet WAS checked in the range (since turned off): the header says what it pinged.
    was_checked = S.copy_text(_hist(_entries(), public_enabled=False, internet_checked=True), "TIMELINE_WEEK",
                              EN, datetime.fromtimestamp(NOW))
    assert "weren't checked" not in was_checked and "Internet = pings to 1.1.1.1" in was_checked


def test_hebrew_lines_are_rtl_with_ltr_runs():
    text = S.copy_text(_hist(_entries()), "TIMELINE_WEEK", HE, datetime.fromtimestamp(NOW))
    for line in text.split("\n"):
        assert line.startswith("‏"), line
    adapter = text.split("\n")[-1]
    # Wi-Fi and the duration are two LTR runs: the separator between them carries an RLM so they
    # keep their order in an RTL line.
    assert "‪Wi-Fi‬ ‏·‏ " in adapter
    assert "⁦" not in text and "⁩" not in text          # never FSI / PDI (Segoe UI Variable)


def test_accessible_texts_carry_no_bidi_marks(qt_owned, qtbot, ws):
    s = _sheet(qt_owned, ws, i18n=HE)
    _loaded(qtbot, s)
    assert not any(m in s._summary.accessibleName() for m in MARKS)
    item = s._list.item(0)
    assert not any(m in item.data(Qt.ItemDataRole.AccessibleTextRole) for m in MARKS)
    assert not any(m in s.chart().accessibleDescription() for m in MARKS)


# ------------------------------------------------------------------------------- empty states

@pytest.mark.parametrize("h, key, want", [
    (_hist([], pending_upgrade=True, ok=False), "TIMELINE_WEEK", "once NetSpeedTray finishes upgrading"),
    (_hist([], ok=False), "TIMELINE_WEEK", "can't be read right now"),
    (_hist([], latency_enabled=False), "TIMELINE_WEEK", "Connection checks are off."),
    (_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 0), has_data=False), "TIMELINE_WEEK", "Nothing recorded yet"),
    (_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 99)), "TIMELINE_WEEK", "No drops in the last 7 days."),
    (_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 99)), "TIMELINE_ALL", "No drops recorded."),
    (_hist([], public_enabled=False, summary=CH.Summary("gateway", 0, 0.0, None, 99)), "TIMELINE_24_HOURS",
     "No router drops in the last 24 hours. Internet-side outages aren't checked."),
    (_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 0)), "TIMELINE_WEEK", "Internet: checking…"),
    (_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 99, datetime.fromtimestamp(NOW - 2 * DAY),
                                  datetime.fromtimestamp(NOW - 7 * DAY))), "TIMELINE_WEEK",
     "Internet: steady since "),
    (_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 99, datetime.fromtimestamp(NOW - 7 * DAY + 60),
                                  datetime.fromtimestamp(NOW - 7 * DAY))), "TIMELINE_WEEK",
     "No drops in the last 7 days."),
    (_hist([], public_enabled=False, internet_checked=True, summary=CH.Summary("gateway", 0, 0.0, None, 99)),
     "TIMELINE_WEEK", "Router: steady"),
])
def test_empty_states_say_why(h, key, want):
    assert want in S.summary_text(h, key, EN, datetime.fromtimestamp(NOW))


def test_notes_name_a_silent_router_and_the_reach():
    h = _hist([], router_silent=True, reach_before=datetime.fromtimestamp(NOW - 31 * DAY))
    notes = S.notes_text(h, EN)
    assert notes[0] == "Your router doesn't answer pings, so router drops can't be checked."
    assert notes[1].startswith("Before ") and "2.2.3" in notes[1]


def test_checks_off_offers_the_one_click_turn_on(qt_owned, qtbot, ws):
    mw = MagicMock()
    s = _sheet(qt_owned, ws, cfg=dict(CFG, latency_enabled=False), main_widget=mw)
    _loaded(qtbot, s)
    assert s.summary_label() == "Connection checks are off."
    assert s._checks_link.isVisibleTo(s)
    s._turn_on_checks()
    mw.turn_on_connection_checks.assert_called_once()


def test_no_rows_hides_the_list_and_nothing_is_selected(qt_owned, qtbot, ws):
    s = _sheet(qt_owned, ws)
    _loaded(qtbot, s)
    s.set_history(_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 99)))
    assert s._list.count() == 0 and not s._list.isVisibleTo(s)
    assert s.selected_row() is None


# ------------------------------------------------------------------------------- chart honesty

def test_chart_hatches_unmeasured_time(qt_owned, qtbot, ws, week_db):
    """Paint the real sheet, then look at the pixels: inside a sleep the lane is hatched (mixed
    pixels), never the solid 'Connected' line alone."""
    _path, info = week_db
    s = _sheet(qt_owned, ws)
    s.resize(900, 900)
    s.show()
    h = _loaded(qtbot, s)
    QCoreApplication.processEvents()
    chart = s.chart()
    img = chart.grab().toImage()
    a, b = info["sleeps"][-1]
    x = int(chart._x((a + b) / 2))
    strip = chart._lane_rects[CH.LANE_ROUTER]
    dpr = img.devicePixelRatio()

    def colors_at(xc):
        return {img.pixel(int((xc + dx) * dpr), int((strip.top() + dy) * dpr))
                for dx in range(-6, 6) for dy in range(1, int(strip.height()) - 1)}
    line_y = strip.center().y()
    # Asleep: hatched - several colors above and below the center line, not one flat fill.
    asleep = colors_at(x)
    assert len(asleep) > 2
    # Measured, no drop: only the thin line on the background (two colors at most, plus antialiasing).
    quiet_t = info["sleeps"][-1][1] + 3 * 3600
    assert not any(e.start - 600 <= quiet_t <= e.until + 600 for e in h.entries)
    xq = int(chart._x(quiet_t))
    bg = img.pixel(int(xq * dpr), int((strip.top() + 1) * dpr))
    above = {img.pixel(int((xq + dx) * dpr), int((strip.top() + 2) * dpr)) for dx in range(-6, 6)}
    assert above == {bg}
    on_line = img.pixel(int(xq * dpr), int(line_y * dpr))
    assert on_line != bg


def _graph_hist():
    t0 = NOW - DAY
    rtt = tuple((t0 + i * 600, 10.0 + (i % 7)) for i in range(144))
    lane = CH.Lane(CH.LANE_ROUTER, (), ((t0, NOW),))
    return _hist([], start=t0, lanes=(lane,), series=(CH.GraphSeries(CH.LANE_ROUTER, rtt, ()),))


def test_block_rows_are_found_once_per_history_not_per_paint(qt_owned, qtbot, ws, monkeypatch):
    """Which list row a lane block belongs to is worked out in set_history; a repaint (hover, focus,
    resize) only looks it up."""
    s = _sheet(qt_owned, ws)
    h = _loaded(qtbot, s)
    chart = s.chart()
    chart.resize(800, 600)
    calls = []
    real = S.HistoryChart._entry_index
    monkeypatch.setattr(S.HistoryChart, "_entry_index", lambda self, *a: calls.append(a) or real(self, *a))
    chart.set_history(h)
    per_history = len(calls)
    assert per_history == sum(len(ln.blocks) for ln in h.lanes) > 0
    for _ in range(3):
        chart.grab()
    assert len(calls) == per_history
    # Every drop block still finds its row.
    drops = [i for i, e in enumerate(h.entries) if e.kind == CH.KIND_DROP]
    assert {i for _r, i in chart._hits} >= set(drops)


def test_range_picker_uses_the_contrast_theme_colors(qt_owned, monkeypatch):
    """High Contrast: the segmented range picker (the shared Win11Segmented) in the theme's own colors
    - the chosen range in its highlight, never the accent blue."""
    from netspeedtray.utils import taskbar_appearance as TA
    from netspeedtray.utils.components import Win11Segmented
    from netspeedtray.utils.styles import get_accent_color
    hc = {"text": "#ffff00", "background": "#000000", "highlight": "#1aebff", "highlight_text": "#000001"}
    monkeypatch.setattr(TA, "read_high_contrast_ui_colors", lambda: hc)
    seg = qt_owned(Win11Segmented([("24 hours", "a"), ("7 days", "b")]))
    css = seg.styleSheet().lower()
    assert "QToolButton:checked { background-color: #1aebff; color: #000001; border-color: #1aebff; }".lower() in css
    assert "color: #ffff00;" in css and get_accent_color().name().lower() not in css
    monkeypatch.setattr(TA, "read_high_contrast_ui_colors", lambda: None)
    plain = qt_owned(Win11Segmented([("24 hours", "a"), ("7 days", "b")])).styleSheet().lower()
    assert f"background-color: {get_accent_color().name().lower()}; color: white;" in plain


def test_rtl_y_axis_numbers_sit_beside_the_graph(qt_owned):
    """The ping axis' numbers are right-aligned against the graph in every language: an RTL widget
    mirrors a bare AlignRight, which pushed them to the sheet's edge."""
    from PyQt6.QtGui import QFontMetrics
    chart = qt_owned(S.HistoryChart(HE))
    chart.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    chart.resize(700, 400)
    chart.set_history(_graph_hist())
    # Painted as on screen in an RTL UI: a painter whose layout direction is right to left (grab()
    # paints through a redirected painter that does not take the widget's direction).
    from PyQt6.QtGui import QImage, QPainter
    img = QImage(chart.width(), chart.height(), QImage.Format.Format_ARGB32)
    img.fill(chart._pal["background"])
    p = QPainter(img)
    p.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
    p.setFont(chart._font)
    chart._paint(p)
    p.end()
    dpr = 1.0
    x0, _x1 = chart._x_bounds()
    k = constants.ui.conn_history
    top = chart._lane_rects[CH.LANE_ROUTER].bottom() + k.GRAPH_TOP_GAP
    fm = QFontMetrics(chart._font)
    bg = img.pixel(1, int((top + k.GRAPH_HEIGHT / 4) * dpr))
    ink = [x for x in range(int((x0 - 6) * dpr))
           for y in range(int((top - fm.height() / 2) * dpr), int((top + k.GRAPH_HEIGHT + fm.height() / 2) * dpr))
           if img.pixel(x, y) != bg]
    assert ink
    widest = max(fm.horizontalAdvance(t) for t in ("0", "10", "20", "40"))
    assert min(ink) / dpr >= x0 - 6 - widest - 2, (min(ink) / dpr, x0)


# ------------------------------------------------------------------------------- entry points

def test_main_widget_opens_the_monitor_then_the_sheet_on_the_next_turn(monkeypatch):
    from netspeedtray.views.widget.main import NetworkSpeedWidget as NSW
    calls = []
    fake = types.SimpleNamespace(logger=MagicMock(), monitor_window=object(), config={}, i18n=EN)
    fake._app_is_quitting = lambda: False
    fake.open_monitor_window = lambda: calls.append("monitor")
    fake._show_connection_history = lambda oid, rk: calls.append(("sheet", oid, rk))
    shots = []
    monkeypatch.setattr("netspeedtray.views.widget.main.QTimer.singleShot",
                        lambda ms, fn: shots.append((ms, fn)))
    NSW.open_connection_history(fake, 1234)
    assert calls == ["monitor"]                      # never a modal loop inside nativeEvent
    assert shots and shots[0][0] == 0
    shots[0][1]()
    assert calls == ["monitor", ("sheet", 1234, None)]


def test_toast_forward_reaches_the_sheet_with_its_outage(monkeypatch):
    from netspeedtray.views.widget.main import NetworkSpeedWidget as NSW
    fake = types.SimpleNamespace(logger=MagicMock(), monitor_window="MON", config={"x": 1}, i18n=EN)
    fake._app_is_quitting = lambda: False
    got = {}
    monkeypatch.setattr(S, "open_connection_history",
                        lambda mw, cfg, i18n, parent=None, outage_id=0, range_key=None:
                        got.update(mw=mw, parent=parent, outage_id=outage_id))
    NSW._show_connection_history(fake, 1795895600, None)
    assert got == {"mw": fake, "parent": "MON", "outage_id": 1795895600}


def test_turn_on_connection_checks_saves_and_starts_the_probe():
    from netspeedtray.views.widget.main import NetworkSpeedWidget as NSW
    fake = types.SimpleNamespace(save_config_keys=MagicMock(), apply_latency_probe=MagicMock(),
                                 settings_dialog=None, logger=MagicMock())
    fake._sync_settings_connection = types.MethodType(NSW._sync_settings_connection, fake)
    NSW.turn_on_connection_checks(fake)
    fake.save_config_keys.assert_called_once_with({"latency_enabled": True})
    fake.apply_latency_probe.assert_called_once()


def test_double_click_opens_history_while_a_mark_shows():
    from netspeedtray.core.input_handler import InputHandler
    widget = MagicMock()
    widget.config = {"double_click_action": constants.config.defaults.CLICK_ACTION_OPEN_MONITOR}
    widget._conn_mark = lambda: "lost"
    widget._problem_outage_id = lambda: 777
    handler = InputHandler.__new__(InputHandler)
    handler.widget = widget
    handler.logger = MagicMock()
    handler._click_timer = MagicMock()
    handler._call_widget = lambda name: None
    ev = MagicMock()
    ev.button.return_value = Qt.MouseButton.LeftButton
    handler.handle_double_click(ev)
    widget.open_connection_history.assert_called_once_with(777)
    widget.open_monitor_window.assert_not_called()
    # No mark: the configured action as always.
    widget.reset_mock()
    widget._conn_mark = lambda: None
    handler.handle_double_click(ev)
    widget.open_connection_history.assert_not_called()
    widget.open_monitor_window.assert_called_once()
    # Another configured action is never overridden.
    widget.reset_mock()
    widget._conn_mark = lambda: "lost"
    widget.config["double_click_action"] = constants.config.defaults.CLICK_ACTION_SETTINGS
    handler.handle_double_click(ev)
    widget.open_connection_history.assert_not_called()
    widget.show_settings.assert_called_once()


def test_hover_card_offers_the_history_on_a_problem(qt_owned):
    from netspeedtray.views.usage_flyout import UsageFlyout
    from netspeedtray.views.widget.conn_state_ui import HoverRow
    opened = []
    problem = HoverRow("Can't reach your router", True, "since 14:02", None, False, False)
    card = qt_owned(UsageFlyout(EN, connection=problem, on_history=lambda: opened.append(1)))
    # An informational card is click-through: a link there could never be clicked. Pinned: shown.
    assert card.connection_row()["history"] is False
    card.set_pinned(True)
    assert card.connection_row()["history"] is True
    card._conn_history.button().click() if hasattr(card._conn_history, "button") else card._history_clicked()
    assert opened
    card.set_connection_row(HoverRow("Router: OK", False, None, None, False, False), relayout=False)
    assert card.connection_row()["history"] is False
    card.set_connection_row(problem, relayout=False)
    assert card.connection_row()["history"] is True
    card.set_pinned(False)
    assert card.connection_row()["history"] is False


def test_overview_health_line_is_a_link_to_the_history(qt_owned, monkeypatch):
    from netspeedtray.views.monitor.overview import tab as T
    ov = types.SimpleNamespace(_context_r_lbl=None)
    from PyQt6.QtWidgets import QLabel
    lbl = qt_owned(QLabel())
    ov._context_r_lbl = lbl
    ov._context_right = lambda mw: ("<span>Internet:</span> <span>steady</span>", "anchor")
    ov._health_tooltip = lambda hop: "tip"
    ov._sync_internet_offer = lambda hop, shown: None
    T.OverviewTab._render_health_strip(ov, None)
    assert f"href='{T._HISTORY_HREF}'" in lbl.text()
    assert lbl.accessibleName() == "Internet: steady"
    # System power (no hop) is no link.
    ov._context_right = lambda mw: ("System 30 W", None)
    T.OverviewTab._render_health_strip(ov, None)
    assert "href" not in lbl.text()


def _overview(key, events, monkeypatch=None, got=None):
    """An OverviewTab stand-in with the real health-line and link methods."""
    from netspeedtray.views.monitor.overview import tab as T
    ov = types.SimpleNamespace(_main_widget=types.SimpleNamespace(config=dict(CFG)), _config=dict(CFG),
                               _i18n=EN, window=lambda: None, _period_key=lambda: key,
                               _latency_events=events, _health_hop_reload=False,
                               _window=lambda: (datetime.fromtimestamp(NOW - DAY), datetime.fromtimestamp(NOW), False))
    for name in ("_tr", "_latency_label", "_covered_since", "_checking_html"):
        setattr(ov, name, getattr(T.OverviewTab, name).__get__(ov))
    if monkeypatch is not None:
        monkeypatch.setattr(S, "open_connection_history", lambda mw, cfg, i18n, **kw: got.update(kw))
    return ov


def test_overview_link_opens_at_the_overview_window(monkeypatch):
    from netspeedtray.views.monitor.overview import tab as T
    got = {}
    a, b = datetime.fromtimestamp(NOW - 4 * 3600), datetime.fromtimestamp(NOW)
    T.OverviewTab._open_connection_history(_overview(
        "TIMELINE_4_HOURS", {"hop": "anchor", "window_start": a, "window_end": b}, monkeypatch, got))
    assert got["range_key"] == "TIMELINE_4_HOURS" and got["window"] == (a, b)
    # Nothing read yet: the period resolved now, never no window.
    got.clear()
    T.OverviewTab._open_connection_history(_overview("TIMELINE_4_HOURS", None, monkeypatch, got))
    assert got["window"] == (datetime.fromtimestamp(NOW - DAY), datetime.fromtimestamp(NOW))


@pytest.mark.parametrize("index", sorted(constants.data.history_period.PERIOD_MAP))
def test_sheet_counts_what_the_overview_line_counted(qt_owned, qtbot, ws, monkeypatch, index):
    """For every Overview period: the Overview's health line (its own read and render) and the sheet
    its link opens say the same drop count, and the sheet lists that many drop rows."""
    from netspeedtray.views.monitor.overview import tab as T
    key = constants.data.history_period.PERIOD_MAP[index]
    now = datetime.fromtimestamp(NOW)
    monkeypatch.setattr(T, "_boot_time", lambda: now - timedelta(days=3))
    ws.get_overview_window = lambda *a: (None, {}, True)
    # A 30-hour session holds the router drop 25 h ago: resolving "Session" without the Overview's
    # session start (a 24 h fallback) would miss it.
    start, end, _s = T._resolve_window(ws, key, now, now - timedelta(hours=30),
                                       lambda: ws.get_earliest_data_timestamp(flush=False))
    _series, _summ, events, _cov, ok = T._read_db(ws, start, end, False, 1.0, True, None, True)
    assert ok
    got = {}
    ov = _overview(key, events, monkeypatch, got)
    html, _hop = T.OverviewTab._connection_health(ov, types.SimpleNamespace(latency_gw=3.0, latency_anchor=14.0))
    count = events["count"]
    assert (f">{count} drops<" in html) if count else ("steady" in html)
    T.OverviewTab._open_connection_history(ov)
    s = _sheet(qt_owned, ws, range_key=got["range_key"], window=got["window"])
    h = _loaded(qtbot, s)
    assert s.range_key() == key
    assert h.summary.count == count
    assert sum(e.drops for e in h.entries if e.kind == CH.KIND_DROP) == count
    if count:
        assert (f"{count} drops" if count > 1 else "1 drop") in s.summary_label()
    if key not in constants.network.history.RANGES:
        # The opener's own period, as a temporary segment named with the Monitor's label.
        assert any(v == key for v, _b in s._seg._items)


def test_the_extra_segment_keeps_its_window_and_the_sheet_ranges_still_work(qt_owned, qtbot, ws):
    # The Overview read a minute before the click: the sheet reads that window, not a fresh one.
    a, b = datetime.fromtimestamp(NOW - 4 * 3600 - 60), datetime.fromtimestamp(NOW - 60)
    s = _sheet(qt_owned, ws, range_key="TIMELINE_4_HOURS", window=(a, b))
    h = _loaded(qtbot, s)
    assert (h.start, h.end) == (a.timestamp(), b.timestamp())
    keys = [v for v, _b in s._seg._items]
    assert keys[0] == "TIMELINE_4_HOURS" and keys[1:] == list(constants.network.history.RANGES)
    # No "in the last 4 Hours": the segment names the period.
    assert S.summary_text(_hist([], summary=CH.Summary("anchor", 0, 0.0, None, 9)), "TIMELINE_4_HOURS",
                          EN, b) == "No drops recorded."
    s._seg.setValue("TIMELINE_WEEK")
    qtbot.waitUntil(lambda: s.history() is not None and s.history().end - s.history().start > 6 * DAY,
                    timeout=10000)
    s._seg.setValue("TIMELINE_4_HOURS")
    qtbot.waitUntil(lambda: s.history() is not None and s.history().start == a.timestamp(), timeout=10000)


def test_network_header_has_the_history_button(qt_owned):
    from netspeedtray.views.monitor.network.header import NetworkHeader
    h = qt_owned(NetworkHeader(EN))
    fired = []
    h.connection_history_requested.connect(lambda: fired.append(1))
    btn = h._history_btn
    assert btn.accessibleName() == "Connection history" and btn.toolTip() == "Connection history"
    btn.click()
    assert fired == [1]


@pytest.mark.parametrize("key, want", [
    ("TIMELINE_24_HOURS", "TIMELINE_24_HOURS"), ("TIMELINE_WEEK", "TIMELINE_WEEK"),
    ("TIMELINE_MONTH", "TIMELINE_MONTH"), ("TIMELINE_ALL", "TIMELINE_ALL"),
    ("TIMELINE_48_HOURS", "TIMELINE_WEEK"), ("TIMELINE_1_HOUR", "TIMELINE_24_HOURS"),
    ("TIMELINE_SESSION", "TIMELINE_24_HOURS"), (None, "TIMELINE_WEEK"),
])
def test_range_for_an_opener_period(key, want):
    """The Overview / Network period maps to the smallest sheet range that holds it."""
    assert S.range_for(key, 0, NOW) == want
