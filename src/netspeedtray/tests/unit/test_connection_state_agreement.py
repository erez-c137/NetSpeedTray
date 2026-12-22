"""
2.3 design §1/§7 - the AGREEMENT test (the core promise): for the same stream of probe samples, the
drops the live ConnectionState reports are the drops the history lists.

The stream goes through the widget's real ``_on_latency`` (which persists it and feeds the state),
into the REAL WriterV8, its real ``run_maintenance`` (raw -> minute -> hour), and the real
V8HistoryReader's ``loss_history``; ``summaries.monitor_outages`` (the Overview's and Stats sheet's
reading) counts. The same scenario is written three times - 2 hours, 3 days and 40 days old - so it is
read from the raw, the minute and the hour tier.

Raw tier: the intervals are equal to the second. Rollup tiers: the same number of drops, each at the
bin of the state's own drop (a rollup row knows its bin, not the second). Events are 2 h apart: a
rollup tier cannot tell two drops in one bin apart, which is a property of the tier, not a disagreement.
"""
import logging
import sqlite3
import types
from datetime import datetime

import pytest

from netspeedtray import constants
from netspeedtray.core import connection_state as CS
from netspeedtray.core import latency_probe as LP
from netspeedtray.core.db import schema_v8 as S8
from netspeedtray.core.db import writer_v8 as W8
from netspeedtray.core.db.history_reader import V8HistoryReader
from netspeedtray.tests.unit.v8_twin_fixture import fixed_now
from netspeedtray.utils import summaries as S
from netspeedtray.views.widget.main import NetworkSpeedWidget

LAT = constants.network.latency
NOW = int(fixed_now().timestamp())
DAY = 86400
CYCLE = 3


def _sample(gw="good", anchor="good", **kw):
    """One cycle with the internet check on. ``gw``/``anchor``: good / lost / none (not measured)."""
    gw_sent = 0 if gw == "none" else 4
    gw_lost = 4 if gw == "lost" else 0
    if gw == "lost" and anchor == "lost" and "anchor_skipped" not in kw:
        kw["anchor_skipped"] = True   # the attribution rule: a dead router means a dead anchor
    an_sent = 0 if anchor == "none" else 4
    an_lost = 4 if anchor == "lost" else 0
    kw.setdefault("gw_excluded", gw == "none")
    return LP.LatencySample(
        gw_ms=3.0 if gw == "good" else None, anchor_ms=14.0 if anchor == "good" else None,
        gw_timed_out=gw == "lost", anchor_timed_out=anchor == "lost", anchor_enabled=True,
        gw_sent=gw_sent, gw_lost=gw_lost, anchor_sent=an_sent, anchor_lost=an_lost, **kw)


CLEAN = [(CYCLE, _sample())] * 200   # 10 min of healthy cycles


def _event(*cycles):
    """[(seconds to the next cycle, sample)] - 10 min clean either side."""
    return CLEAN + [(CYCLE, c) for c in cycles] + CLEAN


LOST = _sample("lost", "lost")
GOOD = _sample()

# Each event: (name, cycles, drops expected). Together they cover every way a run starts, ends,
# splits and joins in summaries._loss_runs / outage_summary.
EVENTS = [
    ("router drop, the 2-cycle minimum", _event(LOST, LOST), 1),
    ("router blip, one cycle", _event(LOST), 0),
    ("lost, not measured, lost: one run (the raw tier's reading, now at every tier)",
     _event(LOST, _sample("none", "none"), LOST), 1),
    ("internet-only drop, router answering", _event(*[_sample("good", "lost")] * 4), 1),
    ("router drop then internet drop 6 s later: one outage (OUTAGE_HOP_JOIN_SEC)",
     _event(LOST, LOST, LOST, GOOD, _sample("good", "lost"), _sample("good", "lost")), 1),
    ("cable pulled: route gone under an answering router, link down",
     _event(*[_sample("lost", "lost", link_down=True)] * 5), 1),
    ("an ICMP-silent router (F6): never a drop",
     _event(*[_sample("lost", "none", gw_answered=False, anchor_answered=False)] * 6), 0),
    ("waking up: lossy cycles in the quiet window are not measured (F4)",
     _event(*[_sample("none", "none", quiet_window=True)] * 6), 0),
]

def _gap_event():
    """Lost, then nothing for 40 s (the app off - no sample at all), then lost: two blips."""
    cycles = list(CLEAN)
    cycles.append((40, LOST))      # 40 s until the next sample: nothing recorded in between
    cycles.append((CYCLE, LOST))
    return ("lost, a 40 s gap, lost: two blips", cycles + CLEAN, 0)


ALL_EVENTS = EVENTS + [_gap_event()]
TIERS = {"raw": 2 * 3600, "minute": 3 * DAY, "hour": 40 * DAY}
SPACING = 2 * 3600 + 600    # events further apart than an hour bin (+ the hop-join slack)


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _record(tmp_path, monkeypatch, age, events=None):
    """Write ALL_EVENTS, ending about ``age`` seconds before NOW; return (state drops, history
    drops, rows per tier)."""
    path = tmp_path / f"speed_history_{age}.db"
    c = sqlite3.connect(path)
    S8.create_v8_schema(c)
    c.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
    c.executemany("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                  [(W8.WriterV8.CLOCK_TRUSTED_KEY, str(NOW - 3600)),
                   (W8.WriterV8.CLOCK_CONTINUOUS_SINCE_KEY, "0")])
    c.commit()
    w = W8.WriterV8(c, version="test", poll_ms=1000)
    w.start_session(NOW - 60 * DAY)
    clock = _Clock()
    monkeypatch.setattr(CS, "wall_now", clock)   # the timestamp _on_latency stamps rows + state with

    def add(stat, value, now=None, persist=True):
        # The timestamp _on_latency hands every row - the one it also gives the state (review E).
        w.add_hw_sample(int(now.timestamp()), stat, value)

    cs = CS.ConnectionState(enabled=True, public_enabled=True, host="1.1.1.1", clock=clock, mono=clock)
    widget = types.SimpleNamespace(_latency_loss_windows=LP.LatencyLossWindows(),
                                   widget_state=types.SimpleNamespace(add_hardware_stat=add),
                                   connection_state=cs)
    events = ALL_EVENTS if events is None else events
    state_drops = {}
    start = NOW - age - len(events) * SPACING   # the last event ends ``age`` before NOW
    first = start
    for i, (name, cycles, _n) in enumerate(events):
        clock.t = float(start + i * SPACING)
        for step, sample in cycles:
            NetworkSpeedWidget._on_latency(widget, sample)
            d = cs.state.drop
            if d is not None:
                state_drops[d[0]] = max(state_drops.get(d[0], d[1]), d[1])
            clock.t += step
        cs.tick()
        assert w.flush(int(clock.t))
    w.run_maintenance(NOW)
    c.commit()
    rc = sqlite3.connect(path)
    reader = V8HistoryReader(lambda: rc, lambda: path, logging.getLogger("t"), clock=lambda: NOW)
    rows = reader.loss_history([LAT.STAT_GW_TIMEOUT, LAT.STAT_ANCHOR_TIMEOUT],
                               datetime.fromtimestamp(first - 3600), datetime.fromtimestamp(NOW))
    tiers = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("hw_raw", "hw_minute", "hw_hour")}
    out = S.monitor_outages(rows[LAT.STAT_GW_TIMEOUT], rows[LAT.STAT_ANCHOR_TIMEOUT])
    c.close()
    rc.close()
    history = [(a.timestamp(), b.timestamp()) for a, b in out["runs"]]
    return sorted(state_drops.items()), history, tiers


def test_the_scenario_expects_what_the_history_counts():
    assert sum(n for _, _, n in ALL_EVENTS) == 5


@pytest.mark.parametrize("tier", ["raw", "minute", "hour"])
def test_the_live_state_and_the_history_list_the_same_drops(tmp_path, monkeypatch, tier):
    state, history, tiers = _record(tmp_path, monkeypatch, TIERS[tier])
    table = {"raw": "hw_raw", "minute": "hw_minute", "hour": "hw_hour"}[tier]
    assert tiers[table], f"the scenario must be read from the {tier} tier: {tiers}"
    expected = sum(n for _, _, n in ALL_EVENTS)
    assert len(state) == expected, state
    assert len(history) == expected, history
    if tier == "raw":
        assert [(float(a), float(b)) for a, b in state] == history
        return
    span = 60 if tier == "minute" else 3600
    for (s, e), (hs, he) in zip(state, history):
        # A rollup row is stamped with its bin: the history's drop lies in the state's bins.
        assert s // span * span <= hs <= e, (s, e, hs, he)
        assert he == e // span * span, (s, e, hs, he)


def test_the_windows_lane_is_never_a_drop(tmp_path):
    """§1.3: the Windows verdict rows are their own metric - monitor_outages never reads them, and
    writing them beside a clean loss series adds no drop."""
    path = tmp_path / "h.db"
    c = sqlite3.connect(path)
    S8.create_v8_schema(c)
    c.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
    c.executemany("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                  [(W8.WriterV8.CLOCK_TRUSTED_KEY, str(NOW - 3600)),
                   (W8.WriterV8.CLOCK_CONTINUOUS_SINCE_KEY, "0")])
    c.commit()
    w = W8.WriterV8(c, version="test", poll_ms=1000)
    w.start_session(NOW - DAY)
    conn = constants.network.connection
    for i in range(100):
        t = NOW - 3600 + 3 * i
        w.add_hw_sample(t, LAT.STAT_GW_TIMEOUT, 0.0)
        w.add_hw_sample(t, conn.STAT_WINDOWS_NO_INTERNET, 1.0)
    assert w.flush(NOW - 3000)
    c.commit()
    units = dict(c.execute("SELECT name, unit FROM metrics WHERE name LIKE 'conn_windows%'").fetchall())
    assert units == {conn.STAT_WINDOWS_NO_INTERNET: "flag"}
    rc = sqlite3.connect(path)
    reader = V8HistoryReader(lambda: rc, lambda: path, logging.getLogger("t"), clock=lambda: NOW)
    rows = reader.loss_history([LAT.STAT_GW_TIMEOUT], datetime.fromtimestamp(NOW - 7200),
                               datetime.fromtimestamp(NOW))
    assert S.monitor_outages(rows[LAT.STAT_GW_TIMEOUT])["count"] == 0
    c.close()
    rc.close()


def test_the_windows_lane_is_written_only_while_the_state_holds(monkeypatch):
    """§1.3: one conn_windows_* row per probe cycle while the state is Windows' "no internet" (an edge:
    this network had internet before) or "limited" - absent otherwise; never with the internet check
    on, and never for "no internet since it was joined" (Pi-hole / blocked-probe networks)."""
    clock = _Clock()
    clock.t = float(NOW - 3600)
    monkeypatch.setattr(CS, "wall_now", clock)
    rows = []
    conn = constants.network.connection

    def run(public, level, key="ad/net", cycles=10, first=3):
        cs = CS.ConnectionState(enabled=True, public_enabled=public, clock=clock, mono=clock)
        widget = types.SimpleNamespace(
            _latency_loss_windows=LP.LatencyLossWindows(), connection_state=cs,
            widget_state=types.SimpleNamespace(add_hardware_stat=lambda s, v, now=None, persist=True:
                                               rows.append((s, v))))
        good = _sample("good", "good" if public else "none") if public else LP.LatencySample(
            gw_ms=3.0, anchor_ms=None, gw_timed_out=False, gw_sent=4, gw_lost=0)
        cs.on_windows(CS.WindowsVerdict(first, key))
        NetworkSpeedWidget._on_latency(widget, good)
        for _ in range(cycles):
            clock.t += CYCLE
            cs.on_windows(CS.WindowsVerdict(level, key))
            NetworkSpeedWidget._on_latency(widget, good)
        return [s for s, _ in rows if s.startswith("conn_windows_")]

    lane = run(public=False, level=1)
    # Local from cycle 1; WINDOWS_HOLD_SEC (10 s) of it is reached at cycle 5: cycles 5-10 are written.
    assert lane == [conn.STAT_WINDOWS_NO_INTERNET] * 6
    rows.clear()
    assert run(public=False, level=2) == [conn.STAT_WINDOWS_LIMITED] * 6
    rows.clear()
    assert run(public=False, level=3) == []
    rows.clear()
    assert run(public=True, level=1) == [], "our own internet check wins: no Windows lane"
    rows.clear()
    joined = run(public=False, level=1, key="ad/pihole", first=1)
    assert joined == [], "no internet since the join: never a Windows span"
    assert all(v == 1.0 for s, v in rows if s.startswith("conn_windows_"))


# --- the thresholds, at the raw tier (review C) ---------------------------------------------------------
# The minute / hour comparison above reads rows whose run value came from the same LostRuns the state
# reads, so it cannot catch an off-by-one in LostRuns' own split or join. These events sit exactly on
# outage_summary's thresholds - a run splits when the next row is more than RAW_ROW_SPAN_SEC (1) +
# OUTAGE_GAP_SLACK_SEC (30) = 31 s later; another hop's run joins when it starts within 1 + 10 = 11 s
# of the last lost row - and are compared to the second against the raw tier.

ANCHOR_LOST = _sample("good", "lost")


def _gap(seconds, drops):
    return (f"lost, {seconds} s, lost", CLEAN + [(seconds, LOST), (CYCLE, LOST)] + CLEAN, drops)


def _join(seconds, drops):
    """Router + internet lost twice; the router answers 5 s later; an internet-only run starts
    ``seconds`` after the last lost row."""
    return (f"internet run {seconds} s after a router run",
            CLEAN + [(CYCLE, LOST), (5, LOST), (seconds - 5, GOOD), (CYCLE, ANCHOR_LOST),
                     (CYCLE, ANCHOR_LOST)] + CLEAN, drops)


BOUNDARY_EVENTS = [_gap(30, 1), _gap(31, 1), _gap(32, 0), _join(10, 1), _join(11, 1), _join(12, 2)]


def test_the_raw_tier_agrees_at_the_split_and_join_thresholds(tmp_path, monkeypatch):
    state, history, tiers = _record(tmp_path, monkeypatch, TIERS["raw"], BOUNDARY_EVENTS)
    assert tiers["hw_raw"] and not tiers["hw_minute"]
    assert len(history) == sum(n for _, _, n in BOUNDARY_EVENTS), history
    assert [(float(a), float(b)) for a, b in state] == history
