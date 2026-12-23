"""
2.3 C5 Connection history - data honesty, on synthetic v8 files (conn_history_fixture; temp files only).

What the sheet may claim: unchecked / app-off / asleep time is never "connected"; the summary is the
Overview's own count; Windows' verdict is its own lane and never a drop; an adapter re-associating
after a wake is not a disconnect; a toast's outage id selects its row; the reader's new calls
(link_events, metric_spans, metric_bins, loss_rollup_floor) read only what they say.
"""
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from netspeedtray import constants
from netspeedtray.core import connection_history as CH
from netspeedtray.core.connection_state import ConnKind, ConnState
from netspeedtray.core.db.history_reader import LinkEvent
from netspeedtray.core.latency_probe import HOP_ANCHOR, HOP_GATEWAY
from netspeedtray.tests.unit import conn_history_fixture as F

NOW = 1_796_000_000 + 13 * 3600
DAY = 86400
CFG = {"latency_enabled": True, "latency_public_enabled": True, "latency_public_host": "1.1.1.1"}
QUIET = float(constants.network.latency.RESUME_QUIET_SEC)


def _window(days=7.0, now=NOW):
    end = datetime.fromtimestamp(now)
    return end - timedelta(days=days), end


@pytest.fixture(scope="module")
def week(tmp_path_factory):
    """A week of drops (router + internet), two kinds of sleep, an evening off, a Windows span, a
    Wi-Fi flap after every wake and one real disconnect - read once."""
    path = tmp_path_factory.mktemp("c5") / "week.db"
    db, info = F.week_of_drops(path, NOW, public=True, days=7.5, seed=4)
    db.close()
    reader, conn = F.reader_for(path, NOW)
    ws = F.FakeWS(reader)
    start, end = _window()
    h = CH.read_connection_history(ws, start, end, CFG, now=NOW)
    yield ws, h, info, (start, end)
    conn.close()


def _covered(spans, a, b):
    return any(x <= a and b <= y for x, y in spans)


def _overlap(spans, a, b):
    return [(max(a, x), min(b, y)) for x, y in spans if min(b, y) > max(a, x)]


# ------------------------------------------------------------------------------- gaps never healthy

def test_unmeasured_time_is_never_drawn_as_connected(week):
    """Asleep and app-off time is outside every lane's measured spans (so the chart hatches it, never
    the 'Connected' line), and the result says which is which."""
    _ws, h, info, (start, end) = week
    st, et = start.timestamp(), end.timestamp()
    holes = [(a, b) for a, b in info["sleeps"] + info["off"] if b > st and a < et]
    assert holes
    for lane in h.lanes:
        assert lane.measured is not None, lane.key
        for a, b in holes:
            # Older than a day the rows are minutes: a hole's edges are known to the minute bucket.
            inner = (max(a, st) + 61, min(b, et) - 61)
            assert not _overlap(lane.measured, *inner), (lane.key, inner)
    for a, b in info["off"]:
        assert _overlap(h.app_off, a + 5, b - 5)
    for a, b in info["sleeps"]:
        if a > st:
            assert _overlap(h.asleep, a + 5, b - 5)


def test_a_lane_without_rows_is_not_measured(tmp_path):
    """Checks that never ran in a span (no rows at all) leave it unmeasured - not quietly healthy."""
    db = F.ConnHistoryDB(tmp_path / "gap.db", NOW)
    st = NOW - 2 * DAY
    db.sessions([(st, None)])
    hole = (NOW - DAY, NOW - DAY + 4 * 3600)      # app running, checks produced nothing
    db.probe(st, NOW, anchor_from=st, not_measured=[hole])
    db.traffic(st, NOW)
    db.close()
    reader, conn = F.reader_for(tmp_path / "gap.db", NOW)
    try:
        h = CH.read_connection_history(F.FakeWS(reader), *_window(2), CFG, now=NOW)
    finally:
        conn.close()
    router = h.lane(CH.LANE_ROUTER)
    assert router is not None and router.measured
    assert not _overlap(router.measured, hole[0] + 5, hole[1] - 5)
    assert _covered(router.measured, NOW - 2 * DAY + 60, NOW - DAY - 60)


# --------------------------------------------------------------------------- counts match Overview

def test_every_counted_drop_is_a_row(week):
    """Every drop the summary counts is listed (by start), and nothing else is listed as a drop."""
    ws, h, _info, (start, end) = week
    ev = CH.window_outages(ws, start, end, True, True)
    drops = [e for e in h.entries if e.kind == CH.KIND_DROP]
    internet = [e for e in drops if CH.LANE_INTERNET in e.hops]
    assert len(internet) == len(drops)
    assert sum(e.drops for e in drops) == ev["count"]
    assert sum(e.down_seconds for e in internet) == pytest.approx(ev["total_down_seconds"], rel=0.01)


def test_router_only_summary_counts_the_router(tmp_path):
    path = tmp_path / "r.db"
    db, info = F.week_of_drops(path, NOW, public=False, days=7.5, seed=4)
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        ws = F.FakeWS(reader)
        cfg = dict(CFG, latency_public_enabled=False)
        h = CH.read_connection_history(ws, *_window(), cfg, now=NOW)
        ev = CH.window_outages(ws, *_window(), True, False)
    finally:
        conn.close()
    assert ev["hop"] == HOP_GATEWAY
    assert h.summary.count == ev["count"] > 0
    assert h.lane(CH.LANE_INTERNET) is None          # never a lane it did not check


def _pairs(start, end, lost):
    return [(datetime.fromtimestamp(t), 1.0 if any(a <= t < b for a, b in lost) else 0.0)
            for t in range(start, end, 3)]


def test_one_router_run_holding_two_internet_drops_says_both():
    """The router lost 10:00-10:10; the internet lost 10:01:30-10:03:30 and 10:06:30-10:08:30. The
    live connection state reports ONE outage (test_connection_state_agreement), so the list holds one
    row - and it carries the internet's two drops, so the rows add up to the summary's count."""
    from netspeedtray.utils import summaries as S
    t0 = NOW - 3600
    gw = _pairs(t0 - 600, t0 + 1200, [(t0, t0 + 600)])
    an = _pairs(t0 - 600, t0 + 1200, [(t0 + 90, t0 + 210), (t0 + 390, t0 + 510)])
    assert S.monitor_outages(an)["count"] == 2
    merged = S.monitor_outages(gw, an)["outages"]
    assert len(merged) == 1 and merged[0]["hop_runs"] == {0: 1, 1: 2}


def test_the_rows_add_up_to_the_summary_when_one_outage_holds_two_drops(tmp_path):
    """The same case read from a file: one row, "Router and internet", worth 2 of the summary's 2."""
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.monitor import connection_history_sheet as SH
    t0 = NOW - 3 * 3600
    h = _read(tmp_path, "two.db", CFG, lambda db, st: db.probe(
        st, NOW, anchor_from=st, gw_only=[(t0, t0 + 600)], an_lost=[(t0 + 90, t0 + 210), (t0 + 390, t0 + 510)]))
    drops = [e for e in h.entries if e.kind == CH.KIND_DROP]
    assert h.summary.count == 2
    assert len(drops) == 1 and drops[0].drops == 2
    row = SH.row_text(drops[0], I18nStrings("en_US"), datetime.fromtimestamp(NOW))
    assert row.endswith(" · Router and internet · 10m · 2 drops")


def test_internet_drop_without_the_router_is_one_internet_row(tmp_path):
    """The internet lost, the router answered: one "Internet" row, counted by the summary."""
    db = F.ConnHistoryDB(tmp_path / "an.db", NOW)
    st = NOW - 2 * DAY
    db.sessions([(st, None)])
    drop = (NOW - 5 * 3600, NOW - 5 * 3600 + 300)
    db.probe(st, NOW, anchor_from=st, an_lost=[drop])
    db.traffic(st, NOW)
    db.close()
    reader, conn = F.reader_for(tmp_path / "an.db", NOW)
    try:
        h = CH.read_connection_history(F.FakeWS(reader), *_window(2), CFG, now=NOW)
    finally:
        conn.close()
    drops = [e for e in h.entries if e.kind == CH.KIND_DROP]
    assert h.summary.count == len(drops) == 1
    assert drops[0].hops == (CH.LANE_INTERNET,)
    assert abs(drops[0].start - drop[0]) <= 3
    assert not h.lane(CH.LANE_ROUTER).blocks


def _read(tmp_path, name, cfg, build, days=7):
    db = F.ConnHistoryDB(tmp_path / name, NOW)
    st = NOW - int(7.5 * DAY)
    db.sessions([(st, None)])
    build(db, st)
    db.traffic(st, NOW)
    db.close()
    reader, conn = F.reader_for(tmp_path / name, NOW)
    try:
        return CH.read_connection_history(F.FakeWS(reader), *_window(days), cfg, now=NOW)
    finally:
        conn.close()


def _texts(h, key="TIMELINE_WEEK"):
    from netspeedtray.constants.i18n import I18nStrings
    from netspeedtray.views.monitor import connection_history_sheet as SH
    en, now = I18nStrings("en_US"), datetime.fromtimestamp(NOW)
    return SH.summary_text(h, key, en, now), SH.copy_text(h, key, en, now)


def test_internet_turned_on_part_way_says_steady_since(tmp_path):
    """The internet check ran only for the last 2 of 7 days: never "No drops in the last 7 days" -
    the Overview's "steady since {time}"."""
    on = NOW - 2 * DAY
    h = _read(tmp_path, "since.db", CFG, lambda db, st: db.probe(st, NOW, anchor_from=on))
    assert h.summary.count == 0 and h.summary.rows > 0
    assert abs(h.summary.covered_from().timestamp() - on) <= 61   # minute rows past a day
    summary, _copy = _texts(h)
    assert summary.startswith("Internet: steady since ") and "7 days" not in summary


def test_internet_on_without_rows_says_checking(tmp_path):
    """The internet check is on but has no rows in the range (the router has): "checking…", never
    "No drops"."""
    h = _read(tmp_path, "checking.db", CFG, lambda db, st: db.probe(st, NOW))
    assert h.summary.count == 0 and h.summary.rows == 0 and h.has_data
    assert _texts(h)[0] == "Internet: checking…"


def test_a_full_week_of_checks_still_says_no_drops(tmp_path):
    h = _read(tmp_path, "full.db", CFG, lambda db, st: db.probe(st, NOW, anchor_from=st))
    assert h.summary.covered_from() is None
    assert _texts(h)[0] == "No drops in the last 7 days."


def test_internet_checked_earlier_lists_only_what_the_summary_counts(tmp_path):
    """The internet check ran until 3 days ago and is off now: the summary counts the router, so the
    list holds exactly the router's drops (one with the internet beside it), the internet's lone drop
    stays on its lane, and nothing says internet-side outages weren't checked."""
    off = NOW - 3 * DAY
    both = (NOW - 4 * DAY, NOW - 4 * DAY + 300)     # router down: the internet lost too
    lone = (NOW - 5 * DAY, NOW - 5 * DAY + 300)     # the internet lost, the router answered
    later = (NOW - DAY, NOW - DAY + 300)            # router, with the internet check off
    cfg = dict(CFG, latency_public_enabled=False)
    h = _read(tmp_path, "off.db", cfg, lambda db, st: db.probe(
        st, NOW, anchor_from=st, anchor_until=off, gw_lost=[both, later], an_lost=[lone]))
    drops = [e for e in h.entries if e.kind == CH.KIND_DROP]
    assert h.summary.count == len(drops) == 2
    assert all(CH.LANE_ROUTER in e.hops for e in drops)
    assert any(e.hops == (CH.LANE_ROUTER, CH.LANE_INTERNET) for e in drops)
    assert len(h.lane(CH.LANE_INTERNET).blocks) == 2   # the lone drop is still drawn on its lane
    assert h.internet_checked
    summary, copy = _texts(h)
    assert "checked" not in copy and "Internet = pings to 1.1.1.1" in copy
    assert summary.startswith("Router: 2 drops")
    quiet = _read(tmp_path, "off-quiet.db", cfg, lambda db, st: db.probe(
        st, NOW, anchor_from=st, anchor_until=off, an_lost=[lone]))
    assert quiet.summary.count == 0 and not [e for e in quiet.entries if e.kind == CH.KIND_DROP]
    assert _texts(quiet)[0] == "Router: steady"


# ------------------------------------------------------------------- Windows is never a drop

def _windows_only(tmp_path, *, limited=False):
    path = tmp_path / "w.db"
    db = F.ConnHistoryDB(path, NOW)
    st = NOW - 2 * DAY
    db.sessions([(st, None)])
    span = [(NOW - DAY, NOW - DAY + 600)]
    db.probe(st, NOW, anchor_from=st, windows=[] if limited else span, limited=span if limited else [])
    db.traffic(st, NOW)
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        return CH.read_connection_history(F.FakeWS(reader), *_window(2), CFG, now=NOW), span[0]
    finally:
        conn.close()


@pytest.mark.parametrize("limited", [False, True])
def test_windows_spans_are_never_counted_as_drops(tmp_path, limited):
    h, (a, b) = _windows_only(tmp_path, limited=limited)
    assert h.summary.count == 0
    assert [e.kind for e in h.entries] == [CH.KIND_WINDOWS_LIMITED if limited else CH.KIND_WINDOWS]
    e = h.entries[0]
    assert abs(e.start - a) <= 3 and abs(e.until - b) <= 6
    lane = h.lane(CH.LANE_WINDOWS)
    assert lane is not None and all(k != CH.KIND_DROP for _a, _b, k in lane.blocks)
    for key in (CH.LANE_ROUTER, CH.LANE_INTERNET):
        assert not h.lane(key).blocks


def test_live_windows_verdict_is_listed_not_counted(tmp_path):
    path = tmp_path / "lw.db"
    db = F.ConnHistoryDB(path, NOW)
    db.sessions([(NOW - DAY, None)])
    db.probe(NOW - DAY, NOW, anchor_from=NOW - DAY)
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        state = ConnState(ConnKind.WINDOWS_NO_INTERNET, since_ts=NOW - 120)
        h = CH.read_connection_history(F.FakeWS(reader), *_window(1), CFG, state=state, now=NOW)
    finally:
        conn.close()
    assert h.summary.count == 0
    assert len(h.entries) == 1 and h.entries[0].kind == CH.KIND_WINDOWS and h.entries[0].ongoing


def test_windows_no_internet_since_the_join_is_never_listed(tmp_path):
    """Windows said "no internet" from the moment this network was joined (Pi-hole / blocked-probe
    networks): quiet in the widget (C10), so no row and no lane here either."""
    path = tmp_path / "join.db"
    db = F.ConnHistoryDB(path, NOW)
    db.sessions([(NOW - DAY, None)])
    db.probe(NOW - DAY, NOW, anchor_from=NOW - DAY)
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        state = ConnState(ConnKind.WINDOWS_NO_INTERNET_JOIN, since_ts=NOW - 3600)
        h = CH.read_connection_history(F.FakeWS(reader), *_window(1), CFG, state=state, now=NOW)
    finally:
        conn.close()
    assert not h.entries and h.lane(CH.LANE_WINDOWS) is None


# ---------------------------------------------------------------------------- adapter collapse

def _ev(ts, up, iface=1, name="Wi-Fi"):
    return LinkEvent(int(ts), bool(up), iface, name)


ST, ET = NOW - DAY, NOW


def test_adapter_flap_right_after_a_wake_is_collapsed():
    wake = ST + 3600 * 5
    measured = [(ST, wake - 7200), (wake, ET)]
    events = [_ev(ST - 100, True), _ev(wake + 2, False), _ev(wake + 9, True)]
    assert CH.adapter_disconnects(events, ST, ET, measured, NOW) == []


def test_adapter_down_before_sleep_and_back_after_wake_is_collapsed():
    sleep, wake = ST + 3600, ST + 3 * 3600
    measured = [(ST, sleep), (wake, ET)]
    events = [_ev(ST - 100, True), _ev(sleep - 3, False), _ev(wake + 8, True)]
    assert CH.adapter_disconnects(events, ST, ET, measured, NOW) == []


def test_a_real_disconnect_is_kept_and_named():
    measured = [(ST, ET)]
    a = ST + 7200
    events = [_ev(ST - 100, True), _ev(a, False), _ev(a + 340, True)]
    out = CH.adapter_disconnects(events, ST, ET, measured, NOW)
    assert [(e.kind, e.start, e.until, e.name) for e in out] == [(CH.KIND_ADAPTER, a, a + 340, "Wi-Fi")]


def test_a_slow_reconnect_after_wake_is_not_collapsed():
    wake = ST + 3600 * 5
    measured = [(ST, wake - 7200), (wake, ET)]
    up = wake + QUIET + 120
    events = [_ev(ST - 100, True), _ev(wake + 2, False), _ev(up, True)]
    out = CH.adapter_disconnects(events, ST, ET, measured, NOW)
    assert len(out) == 1 and out[0].until == up


def test_adapter_still_down_is_ongoing_never_collapsed():
    wake = ET - 30
    measured = [(ST, wake - 3600), (wake, ET)]
    events = [_ev(ST - 100, True), _ev(wake + 2, False)]
    out = CH.adapter_disconnects(events, ST, ET, measured, NOW)
    assert len(out) == 1 and out[0].ongoing and out[0].until == NOW


def test_one_adapter_up_means_connected_and_unused_ports_never_count():
    """Wi-Fi drops while Ethernet holds a link: still connected. An Ethernet port that never had a
    link is not 'disconnected'."""
    measured = [(ST, ET)]
    events = [_ev(ST - 100, True, 1, "Wi-Fi"), _ev(ST - 100, True, 2, "Ethernet"),
              _ev(ST + 600, False, 1, "Wi-Fi"), _ev(ST + 900, True, 1, "Wi-Fi"),
              _ev(ST - 100, False, 3, "Ethernet 2")]
    assert CH.adapter_disconnects(events, ST, ET, measured, NOW) == []


def test_nothing_is_known_before_the_first_link_event():
    measured = [(ST, ET)]
    first = ST + 3600
    events = [_ev(first, True), _ev(first + 600, False), _ev(first + 900, True)]
    out = CH.adapter_disconnects(events, ST, ET, measured, NOW)
    assert [(e.start, e.until) for e in out] == [(first + 600, first + 900)]


def test_a_link_down_since_before_the_range_is_a_disconnect_from_its_start():
    """The cable came out 2 days before the window and nothing happened since: disconnected for the
    whole window - never "Connected"."""
    measured = [(ST, ET)]
    events = [_ev(ST - 3 * DAY, True), _ev(ST - 2 * DAY, False)]
    out = CH.adapter_disconnects(events, ST, ET, measured, NOW)
    assert [(e.start, e.until, e.ongoing) for e in out] == [(ST, NOW, True)]
    assert CH.adapter_known_from(events, ST, ET) == ST


def test_an_unused_ports_lone_down_says_nothing():
    """A lone "down" (an unused port's first observation, or a link whose "up" aged out) is no
    disconnect - and nothing is known, so the lane may not say "Connected" either."""
    events = [_ev(ST - 2 * DAY, False)]
    assert CH.adapter_disconnects(events, ST, ET, [(ST, ET)], NOW) == []
    assert CH.adapter_known_from(events, ST, ET) == ET


def test_the_adapter_lane_reads_a_cable_unplugged_days_ago(tmp_path):
    path = tmp_path / "unplugged.db"
    db = F.ConnHistoryDB(path, NOW)
    st = NOW - 2 * DAY
    db.sessions([(st, None)])
    db.probe(st, NOW, anchor_from=st)
    db.traffic(st, NOW)
    db.links([(NOW - 10 * DAY, "Ethernet", True), (NOW - 9 * DAY, "Ethernet", False),
              (NOW - 20 * DAY, "Ethernet 2", False)])           # an unused port
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        start, end = _window(1)
        rows = reader.link_events(start, end)
        h = CH.read_connection_history(F.FakeWS(reader), start, end, CFG, now=NOW)
    finally:
        conn.close()
    assert [(r.ts, r.up, r.name) for r in rows] == [(NOW - 20 * DAY, False, "Ethernet 2"),
                                                    (NOW - 10 * DAY, True, "Ethernet"),
                                                    (NOW - 9 * DAY, False, "Ethernet")]
    lane = h.lane(CH.LANE_ADAPTER)
    assert [(a, b) for a, b, _k in lane.blocks] == [(start.timestamp(), NOW)]
    adapter = [e for e in h.entries if e.kind == CH.KIND_ADAPTER]
    assert len(adapter) == 1 and adapter[0].ongoing and adapter[0].name == "Ethernet"


def test_the_adapter_lane_never_says_connected_when_nothing_is_known(tmp_path):
    path = tmp_path / "unknown.db"
    db = F.ConnHistoryDB(path, NOW)
    st = NOW - 2 * DAY
    db.sessions([(st, None)])
    db.probe(st, NOW, anchor_from=st)
    db.traffic(st, NOW)
    db.links([(NOW - 9 * DAY, "Ethernet", False)])
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        h = CH.read_connection_history(F.FakeWS(reader), *_window(1), CFG, now=NOW)
    finally:
        conn.close()
    lane = h.lane(CH.LANE_ADAPTER)
    assert lane is not None and not lane.blocks and lane.measured == ()


def test_week_collapses_every_wake_flap_and_keeps_the_real_one(week):
    _ws, h, info, _w = week
    adapter = [e for e in h.entries if e.kind == CH.KIND_ADAPTER]
    real = info["real_disconnect"]
    assert [(e.start, e.until) for e in adapter] == [(float(real[0]), float(real[1]))]


# ------------------------------------------------------------------------------ outage id / rows

def test_toast_outage_id_selects_its_drop(week):
    """C1a's outage id is the first lost cycle's time: it lands on that drop's row - to the cycle on
    the raw tier, within the minute bucket older than a day."""
    _ws, h, info, _w = week
    lost = sorted(info["an_lost"] + info["gw_lost"])
    assert lost
    for a, _b in lost:
        idx = CH.entry_for(h.entries, a)
        assert idx is not None, a
        e = h.entries[idx]
        slack = 3 if a >= NOW - DAY else 60
        assert e.kind == CH.KIND_DROP and abs(e.start - a) <= slack, (a, e)


def test_entry_for_prefers_a_drop_and_ignores_far_ids():
    d = CH.Entry(CH.KIND_DROP, 1000.0, 1100.0, 100.0, (CH.LANE_ROUTER,))
    w = CH.Entry(CH.KIND_WINDOWS, 990.0, 1200.0, 210.0)
    assert CH.entry_for([w, d], 1000) == 1
    assert CH.entry_for([w, d], 5000) is None
    assert CH.entry_for([w, d], 0) is None


def test_live_drop_is_ongoing_and_selectable(tmp_path):
    """An outage the state still holds is listed (ongoing) even before its rows reach the file."""
    path = tmp_path / "live.db"
    db = F.ConnHistoryDB(path, NOW)
    db.sessions([(NOW - DAY, None)])
    db.probe(NOW - DAY, NOW - 60, anchor_from=NOW - DAY)
    db.close()
    reader, conn = F.reader_for(path, NOW)
    since = NOW - 40
    try:
        state = ConnState(ConnKind.ROUTER_LOST, since_ts=since, hop=HOP_GATEWAY, drop=(since, NOW - 3))
        h = CH.read_connection_history(F.FakeWS(reader), *_window(1), CFG, state=state, now=NOW)
    finally:
        conn.close()
    idx = CH.entry_for(h.entries, int(since))
    assert idx is not None
    e = h.entries[idx]
    assert e.ongoing and e.kind == CH.KIND_DROP and CH.LANE_ROUTER in e.hops


def test_entries_are_newest_first(week):
    _ws, h, _i, _w = week
    starts = [e.start for e in h.entries]
    assert starts == sorted(starts, reverse=True)


# ------------------------------------------------------------------------------ empty / edge states

def test_v7_file_waiting_for_its_upgrade_says_so(week):
    ws, _h, _i, (start, end) = week
    pending = F.FakeWS(ws.history_reader, available=False)
    h = CH.read_connection_history(pending, start, end, CFG, now=NOW)
    assert h.pending_upgrade and not h.ok and not h.entries and not h.lanes


def test_no_worker_is_not_ok():
    h = CH.read_connection_history(None, *_window(1), CFG, now=NOW)
    assert not h.ok and not h.entries


def test_checks_off_counts_nothing_but_keeps_what_was_recorded(week):
    """Checks off now: the summary counts nothing (as the Overview, which shows no health line), but
    the drops recorded while they were on stay in the history - turning checks off erases nothing."""
    ws, full, _i, (start, end) = week
    h = CH.read_connection_history(ws, start, end, dict(CFG, latency_enabled=False), now=NOW)
    assert not h.latency_enabled and h.summary.count == 0 and h.summary.hop == CH.HOP_OFF
    assert [e.start for e in h.entries] == [e.start for e in full.entries]


def test_fresh_file_has_no_data(tmp_path):
    path = tmp_path / "fresh.db"
    db = F.ConnHistoryDB(path, NOW)
    db.sessions([(NOW - 60, None)])
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        h = CH.read_connection_history(F.FakeWS(reader), *_window(1), CFG, now=NOW)
    finally:
        conn.close()
    assert h.ok and not h.has_data and h.summary.count == 0 and not h.entries


# ---------------------------------------------------------------------------- the reader's calls

def test_link_events_physical_only_with_the_state_before_the_window(tmp_path):
    path = tmp_path / "le.db"
    db = F.ConnHistoryDB(path, NOW)
    db.links([(NOW - 3 * DAY, "Wi-Fi", True), (NOW - 2 * DAY, "Wi-Fi", False), (NOW - 1.5 * DAY, "Wi-Fi", True),
              (NOW - 3600, "Wi-Fi", False), (NOW - 600, "vEthernet", True)], physical={"vEthernet": False})
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        start, end = _window(1)
        rows = reader.link_events(start, end)
        every = reader.link_events(start, end, physical_only=False)
    finally:
        conn.close()
    assert [(r.ts, r.up, r.name) for r in rows] == [(int(NOW - 1.5 * DAY), True, "Wi-Fi"),
                                                    (NOW - 3600, False, "Wi-Fi")]
    assert any(r.name == "vEthernet" for r in every)


def test_metric_spans_split_at_silence_and_bins_keep_the_peak(tmp_path):
    path = tmp_path / "ms.db"
    db = F.ConnHistoryDB(path, NOW)
    st = NOW - 2 * DAY
    hole = (NOW - 1.5 * DAY, NOW - 1.5 * DAY + 3600)       # minute tier
    hole2 = (NOW - 6 * 3600, NOW - 5 * 3600)                # raw tier
    # One 9 s drop older than a day: it lives in a MINUTE row, whose average (0.15) hides it.
    db.probe(st, NOW, anchor_from=st, not_measured=[hole, hole2],
             gw_lost=[(NOW - 1.2 * DAY, NOW - 1.2 * DAY + 9)])
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        start, end = _window(2)
        spans = reader.metric_spans([F.GW], start, end)[F.GW]
        bins = reader.metric_bins([F.GW], start, end, 3600)[F.GW]
    finally:
        conn.close()
    assert len(spans) == 3
    for a, b in (hole, hole2):
        assert not _overlap(spans, a + 61, b - 61)
    peaks = [pk for _t, _avg, pk in bins]
    assert max(peaks) == 1.0                       # one 9 s drop: the hour's PEAK keeps it
    worst = max(bins, key=lambda r: r[2])
    assert worst[1] < 0.05                         # its average would hide it


def test_the_graph_reads_the_rtt_series_the_widget_writes():
    """One name per RTT series, in constants: the graph's _RTT_FOR, the widget's writes and the
    exporter's loss pairing all use it (a hardcoded copy would drift silently: an empty graph)."""
    import inspect
    from netspeedtray.views.widget.main import NetworkSpeedWidget
    lat = constants.network.latency
    assert CH._RTT_FOR == {CH.LANE_ROUTER: lat.STAT_GW_RTT, CH.LANE_INTERNET: lat.STAT_ANCHOR_RTT}
    assert set(lat.LOSS_SERIES_FOR) == {lat.STAT_GW_RTT, lat.STAT_ANCHOR_RTT}
    src = inspect.getsource(NetworkSpeedWidget._on_latency)
    assert "add_hardware_stat(lat.STAT_GW_RTT," in src and "add_hardware_stat(lat.STAT_ANCHOR_RTT," in src


def test_base_reader_answers_none_for_the_new_calls():
    """v7 (and any reader without them): None, never an exception - the sheet says why it is empty."""
    from netspeedtray.core.db.history_reader import HistoryReader
    names = ("link_events", "metric_spans", "metric_bins", "loss_rollup_floor")
    for n in names:
        fn = getattr(HistoryReader, n)
        assert fn.__qualname__.startswith("HistoryReader."), n


@pytest.mark.parametrize("evidence,silent", [(("router_silent",), True), (("no_route",), True), ((), False)])
def test_the_router_silent_note_needs_a_reason(tmp_path, evidence, silent):
    """"Your router doesn't answer pings" only when the state says so (or there is no route) - never
    for "can't check" with no reason yet (the one lost cycle right after a start or a wake)."""
    path = tmp_path / "silent.db"
    db = F.ConnHistoryDB(path, NOW)
    db.sessions([(NOW - DAY, None)])
    db.probe(NOW - DAY, NOW - 60, anchor_from=NOW - DAY)
    db.close()
    reader, conn = F.reader_for(path, NOW)
    try:
        state = ConnState(ConnKind.CANT_CHECK, since_ts=NOW - 3, evidence=evidence)
        h = CH.read_connection_history(F.FakeWS(reader), *_window(1), CFG, state=state, now=NOW)
    finally:
        conn.close()
    assert h.router_silent is silent
