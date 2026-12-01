"""
2.2.3 F4-F7 - the persisted latency loss series must say what was measured, nothing more.

F5. Router-only outage stored as healthy: with no route nothing is sent, yet 0.0 % gateway loss was
    persisted every 3 s - history read "steady" while the pill said "No connection". Now a cycle that
    sent nothing writes NO row (a gap = not checked), and the live window reads unknown, not 0 %.

The probe runs against a fake network (route table, who answers, clocks); the widget's real
``_on_latency`` persists into a recorder; the Monitor's real ``summaries.monitor_outages`` counts.
"""
import types
from datetime import datetime

import pytest

from netspeedtray import constants
from netspeedtray.core import latency_probe as LP
from netspeedtray.utils import summaries as S
from netspeedtray.views.widget.main import NetworkSpeedWidget

LAT = constants.network.latency
GW, ANCHOR = "192.168.1.1", "1.1.1.1"
T0 = 1_780_000_000


class _Net:
    """Fake network that behaves like Windows: the default gateway (None = no route - Windows removes
    the route the moment the adapter disconnects, and then NOTHING answers, not even a cached
    router), who answers, a monotonic + wall clock."""

    def __init__(self, monkeypatch, gateway=GW, answering=(GW, ANCHOR), onlink=False):
        self.gateway = gateway
        self.onlink = onlink     # an on-link default route (PPP / some VPNs): routed, but no gateway
        self.answering = set(answering)
        self.t = 1000.0          # monotonic
        self.wall = float(T0)    # time.time()
        self.awake = 0.0         # the awake clock (QueryUnbiasedInterruptTime): stops while asleep
        monkeypatch.setattr(LP, "default_gateway_ip", lambda: self.gateway)
        monkeypatch.setattr(LP, "icmp_ping_ms",
                            lambda ip, timeout_ms=1000: 3.0 if ((self.gateway or self.onlink) and ip in self.answering) else None)
        monkeypatch.setattr(LP, "link_state", lambda gw: LP.LINK_UNKNOWN)
        monkeypatch.setattr(LP.time, "monotonic", lambda: self.t)
        monkeypatch.setattr(LP.time, "time", lambda: self.wall)
        monkeypatch.setattr(LP, "_awake_seconds", lambda: self.awake)
        monkeypatch.setattr(LP.LatencyProbe, "_pause", lambda p, s: p._active)

    def advance(self, seconds):
        self.t += seconds
        self.wall += seconds
        self.awake += seconds

    def sleep(self, seconds):
        """The PC sleeps: wall time and (on Windows) the monotonic tick move, the awake clock does not."""
        self.t += seconds
        self.wall += seconds


class _Recorder:
    """The widget's WidgetState stand-in: every persisted row, stamped with the fake wall clock."""

    def __init__(self, net):
        self.net = net
        self.rows = []

    def add_hardware_stat(self, stat, value, now=None, persist=True):
        self.rows.append((int(self.net.wall), stat, float(value)))

    def series(self, stat):
        return [(datetime.fromtimestamp(t), v) for t, s, v in self.rows if s == stat]


def _widget(net):
    return types.SimpleNamespace(_latency_loss_windows=LP.LatencyLossWindows(), widget_state=_Recorder(net))


def _run(probe, net, widget, cycles, cadence=3.0):
    samples = []
    for _ in range(cycles):
        s = probe._probe_cycle()
        assert s is not None
        NetworkSpeedWidget._on_latency(widget, s)
        samples.append(s)
        net.advance(cadence)
    return samples


# --- F5 ---------------------------------------------------------------------------------------------

def test_f5_no_route_writes_no_gateway_row(monkeypatch):
    net = _Net(monkeypatch, gateway=None)
    w = _widget(net)
    samples = _run(LP.LatencyProbe({}), net, w, 5)
    assert all(s.gw_sent == 0 for s in samples)
    assert w.widget_state.series(LAT.STAT_GW_TIMEOUT) == [], "nothing was sent: no '0 % loss' row"


def test_f5_router_outage_is_recorded_down_never_healthy(monkeypatch):
    """Router answers; the cable is pulled - Windows removes the route at once - for 5 minutes; then
    it is back. The router's route vanished under it while awake: that is the outage, recorded as
    lost for its whole length (2.2.2 wrote 0.0 rows = "steady" through it; the first F5 cut wrote
    nothing at all, hiding the drop)."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe({})
    _run(p, net, w, 10)
    net.gateway = None                        # cable pulled: Windows drops the default route
    _run(p, net, w, 100)                      # 5 minutes without a route
    net.gateway = GW
    _run(p, net, w, 10)

    rows = w.widget_state.series(LAT.STAT_GW_TIMEOUT)
    assert 0.0 not in [v for ts, v in rows[10:-10]], "a healthy row was written during the outage"
    out = S.monitor_outages(rows)
    assert out["count"] == 1
    assert 280 <= out["total_down_seconds"] <= 310


def test_f5_gap_slack_still_splits_runs_across_an_unmeasured_stretch():
    """One lost cycle, a 2-minute gap with no rows (no route), one lost cycle: two blips, not one
    2-cycle drop - OUTAGE_GAP_SLACK_SEC still splits on the gap the fix creates."""
    rows = [(datetime.fromtimestamp(T0 + 3 * i), 0.0) for i in range(5)]
    rows += [(datetime.fromtimestamp(T0 + 15), 1.0)]
    rows += [(datetime.fromtimestamp(T0 + 15 + 120), 1.0)]
    rows += [(datetime.fromtimestamp(T0 + 138 + 3 * i), 0.0) for i in range(5)]
    assert S.monitor_outages(rows)["count"] == 0


def test_f5_live_window_with_nothing_sent_is_unknown_not_zero():
    w = LP.LatencyLossWindows(min_samples=1)
    for _ in range(10):
        w.add(LP.LatencySample(gw_ms=None, anchor_ms=None, gw_timed_out=False, gw_sent=0, gw_lost=0))
    assert w.gw_loss is None


# --- F4 ---------------------------------------------------------------------------------------------

_INTERNET_ON = {"latency_public_enabled": True, "latency_public_host": ANCHOR}


def _settle(p, net, w, cycles=20):
    """A healthy stretch: both hops answering."""
    net.gateway, net.answering = GW, {GW, ANCHOR}
    _run(p, net, w, cycles)


@pytest.mark.parametrize("reconnect_sec", [6, 8, 10])
@pytest.mark.parametrize("route_during_reconnect", [False, True])
@pytest.mark.parametrize("resume_message", [True, False])
def test_f4_waking_up_while_wifi_reconnects_counts_no_drop(monkeypatch, reconnect_sec,
                                                           route_during_reconnect, resume_message):
    """Sleep -> wake; the Wi-Fi needs ``reconnect_sec`` to come back. Without a route, or with the
    old route still in the table while nothing gets through. With or without the resume message
    (the probe's own sleep detector must catch a missing / late one)."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _settle(p, net, w)
    net.sleep(3600)                                  # asleep for an hour
    net.answering = set()
    net.gateway = GW if route_during_reconnect else None
    if resume_message:
        p.note_resume()
    _run(p, net, w, -(-reconnect_sec // 3))          # cycles while reconnecting
    _settle(p, net, w)
    for stat in (LAT.STAT_ANCHOR_TIMEOUT, LAT.STAT_GW_TIMEOUT):
        rows = w.widget_state.series(stat)
        assert S.monitor_outages(rows)["count"] == 0, f"{stat}: a wake-up counted as a drop"
        assert not [v for _, v in rows if v > 0], f"{stat}: wake-up loss stored as loss"
    assert w.latency_loss_anchor in (None, 0.0) and w.latency_loss_gw in (None, 0.0)


def test_f4_no_route_writes_no_internet_row(monkeypatch):
    net = _Net(monkeypatch, gateway=None, answering=())
    w = _widget(net)
    samples = _run(LP.LatencyProbe(_INTERNET_ON), net, w, 10)
    assert all(s.anchor_sent == 0 for s in samples)
    assert w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT) == []


def test_f4_a_route_without_a_gateway_still_measures_the_internet(monkeypatch):
    """An on-link default route (PPP / some VPNs) has no gateway to find: once the anchor has
    answered, its loss is real internet loss and is recorded."""
    net = _Net(monkeypatch, gateway=None, answering=(ANCHOR,), onlink=True)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 5)
    net.answering = set()
    _run(p, net, w, 3)
    rows = w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT)
    assert [v for _, v in rows] == [0.0] * 5 + [1.0] * 3
    assert S.monitor_outages(rows)["count"] == 1


def test_f4_a_real_outage_that_outlasts_the_quiet_window_is_recorded(monkeypatch):
    """Wake into a dead line (route present, router answering, internet gone): recorded from the end
    of the quiet window on - the window delays, it never hides an outage."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _settle(p, net, w)
    net.sleep(3600)
    p.note_resume()
    net.answering = {GW}
    _run(p, net, w, 20)                               # 60 s
    rows = w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT)
    lost = [v for _, v in rows if v == 1.0]
    quiet_cycles = int(LAT.RESUME_QUIET_SEC // 3) + 1
    assert len(lost) >= 20 - quiet_cycles
    assert S.monitor_outages(rows)["count"] == 1


def test_f4_resume_message_reaches_the_probe(monkeypatch):
    from unittest.mock import MagicMock
    from netspeedtray.tests.unit.test_native_event_resume import _fake_widget, _msg_addr
    from netspeedtray.views.widget.main import _WM_POWERBROADCAST, _PBT_APMRESUMEAUTOMATIC
    fake = _fake_widget()
    fake.note_latency_resume = MagicMock()
    monkeypatch.setattr("netspeedtray.views.widget.main.QTimer.singleShot", lambda _ms, fn: None)
    _ref, addr = _msg_addr(_WM_POWERBROADCAST, _PBT_APMRESUMEAUTOMATIC)
    NetworkSpeedWidget.nativeEvent(fake, b"windows_generic_MSG", addr)
    fake.note_latency_resume.assert_called_once_with()
    probe = MagicMock()
    NetworkSpeedWidget.note_latency_resume(types.SimpleNamespace(latency_probe=probe, logger=MagicMock()))
    probe.note_resume.assert_called_once_with()


def test_f4_a_long_reconnect_without_a_route_counts_no_drop(monkeypatch):
    """No route for 45 s after waking - past the quiet window: still nothing stored."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _settle(p, net, w)
    net.sleep(3600)
    net.gateway, net.answering = None, set()
    p.note_resume()
    _run(p, net, w, 15)
    _settle(p, net, w)
    rows = w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT)
    assert not [v for _, v in rows if v > 0]


# --- F6 ---------------------------------------------------------------------------------------------

def test_f6_an_icmp_silent_router_is_never_a_drop(monkeypatch):
    """Mesh nodes / some ISP boxes never answer ping: 5 minutes of their silence stored nothing
    (before: 1.0 every cycle = one endless drop in history)."""
    net = _Net(monkeypatch, answering=())
    w = _widget(net)
    samples = _run(LP.LatencyProbe({}), net, w, 100)
    assert all(s.gw_sent == 4 and s.gw_lost == 4 for s in samples), "still probed - only not stored"
    rows = w.widget_state.series(LAT.STAT_GW_TIMEOUT)
    assert rows == []
    assert S.monitor_outages(rows)["count"] == 0


def test_f6_a_network_that_blocks_outbound_ping_is_not_an_internet_outage(monkeypatch):
    net = _Net(monkeypatch, answering=(GW,))
    w = _widget(net)
    _run(LP.LatencyProbe(_INTERNET_ON), net, w, 100)
    assert w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT) == []
    assert [v for _, v in w.widget_state.series(LAT.STAT_GW_TIMEOUT)] == [0.0] * 100


def test_f6_the_gate_reopens_per_network_and_per_host(monkeypatch):
    """Answered on the old network / old host proves nothing about the new one."""
    net = _Net(monkeypatch)
    w = _widget(net)
    cfg = dict(_INTERNET_ON)
    p = LP.LatencyProbe(cfg)
    _run(p, net, w, 5)
    net.gateway, net.answering = "10.0.0.1", set()     # moved to a network where nothing answers
    _run(p, net, w, 30)
    net.gateway, net.answering = GW, {GW}              # back home; the user picks a blocked host
    cfg["latency_public_host"] = "9.9.9.9"
    _run(p, net, w, 30)
    for stat in (LAT.STAT_GW_TIMEOUT, LAT.STAT_ANCHOR_TIMEOUT):
        assert not [v for _, v in w.widget_state.series(stat) if v > 0], stat


def test_f6_a_router_that_has_answered_still_records_its_outage(monkeypatch):
    net = _Net(monkeypatch, answering=(GW,))
    w = _widget(net)
    p = LP.LatencyProbe({})
    _run(p, net, w, 5)
    net.answering = set()
    _run(p, net, w, 4)
    rows = w.widget_state.series(LAT.STAT_GW_TIMEOUT)
    assert [v for _, v in rows] == [0.0] * 5 + [1.0] * 4
    assert S.monitor_outages(rows)["count"] == 1


# --- F7 ---------------------------------------------------------------------------------------------
# A realistic temp DB: the widget's real _on_latency writes through the REAL WriterV8, its real
# run_maintenance rolls raw -> minute -> hour, V8HistoryReader reads, the Overview's _read_window and
# the Stats sheet count (the 2026-11-30 outage-reader verification harness, extended past 30 days).

import logging
import sqlite3
from datetime import timedelta

from netspeedtray.core.db import schema_v8 as S8
from netspeedtray.core.db import writer_v8 as W8
from netspeedtray.core.db.history_reader import V8HistoryReader
from netspeedtray.tests.unit.v8_twin_fixture import fixed_now

NOW = int(fixed_now().timestamp())
DAY = 86400


def _db(tmp_path, events, with_runs=True):
    """``events``: [(start_ts, lost_cycle_offsets)] - 10 min of clean cycles either side of each.
    ``with_runs`` False drops the lost-run rows: history recorded before 2.2.3."""
    path = tmp_path / "speed_history.db"
    c = sqlite3.connect(path)
    S8.create_v8_schema(c)
    c.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
    c.executemany("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                  [(W8.WriterV8.CLOCK_TRUSTED_KEY, str(NOW - 3600)),
                   (W8.WriterV8.CLOCK_CONTINUOUS_SINCE_KEY, "0")])
    c.commit()
    w = W8.WriterV8(c, version="test", poll_ms=1000)
    w.start_session(NOW - 60 * DAY)
    clock = [0]

    def add(stat, value, now=None, persist=True):
        if with_runs or not stat.endswith("_lost_run"):
            w.add_hw_sample(clock[0], stat, value)

    widget = types.SimpleNamespace(_latency_loss_windows=LP.LatencyLossWindows(),
                                   widget_state=types.SimpleNamespace(add_hardware_stat=add))
    for start, lost in sorted(events):
        lost_ts = {start + 3 * i for i in lost}
        for t in range(start - 600, start + 3 * (max(lost) + 1) + 600, 3):
            clock[0] = t
            bad = t in lost_ts
            NetworkSpeedWidget._on_latency(widget, LP.LatencySample(
                gw_ms=None if bad else 3.0, anchor_ms=None if bad else 14.0, gw_timed_out=bad,
                anchor_timed_out=bad, anchor_enabled=True, gw_sent=4, gw_lost=4 if bad else 0,
                anchor_sent=4, anchor_lost=4 if bad else 0))
        assert w.flush(clock[0])
    w.run_maintenance(NOW)
    c.commit()
    rc = sqlite3.connect(path)
    reader = V8HistoryReader(lambda: rc, lambda: path, logging.getLogger("t"), clock=lambda: NOW)
    tiers = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("hw_raw", "hw_minute", "hw_hour")}
    return reader, tiers, (c, rc)


def _drops(reader, key, public):
    from netspeedtray.tests.unit.test_overview_outages import _WS
    from netspeedtray.views.monitor.overview.tab import _read_window

    class _WSAll(_WS):
        def get_earliest_data_timestamp(self):
            return datetime.fromtimestamp(NOW - 59 * DAY)

    series = {"down": [], "up": [], "cpu": [], "gpu": [], "ram": []}
    ev = _read_window(_WSAll(reader), key, datetime.fromtimestamp(NOW), None, series, 1.0, True, None,
                      public_enabled=public)[2]
    return ev["count"]


def _mid_minute(age_days):
    return (NOW - int(age_days * DAY)) // 60 * 60 + 21


def _close(conns):
    for x in conns:
        x.close()


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("n", [2, 3])
def test_f7_a_short_drop_counts_at_3_and_40_days(tmp_path, n, public):
    r, tiers, conns = _db(tmp_path, [(_mid_minute(3), range(n)), (_mid_minute(40), range(n))])
    try:
        assert tiers["hw_raw"] == 0 and tiers["hw_minute"] and tiers["hw_hour"], tiers
        assert _drops(r, "TIMELINE_WEEK", public) == 1, "3 days old: the minute tier"
        assert _drops(r, "TIMELINE_MONTH", public) == 1
        assert _drops(r, "TIMELINE_ALL", public) == 2, "40 days old: the hour tier"
    finally:
        _close(conns)


def test_f7_a_drop_across_a_minute_boundary_is_one_drop(tmp_path):
    start = (NOW - 3 * DAY) // 60 * 60 + 57          # cycles at :57 and :00
    r, _, conns = _db(tmp_path, [(start, range(2))])
    try:
        assert _drops(r, "TIMELINE_WEEK", False) == 1
    finally:
        _close(conns)


def test_f7_isolated_blips_are_not_a_drop_once_the_run_is_known(tmp_path):
    """4 single lost cycles in one minute, never two in a row: the old estimate (>= 4 lost cycles per
    minute) called it a drop; the recorded run (1) says it was not."""
    r, _, conns = _db(tmp_path, [(_mid_minute(3) - 21, (0, 2, 4, 6))])
    try:
        assert _drops(r, "TIMELINE_WEEK", False) == 0
    finally:
        _close(conns)


@pytest.mark.parametrize("n, week, all_", [(2, 0, 0), (3, 0, 0), (5, 1, 1)])
def test_f7_history_without_the_metric_keeps_587s_rule(tmp_path, n, week, all_):
    """Rows from before 2.2.3: unchanged - a minute row counts from 4 estimated lost cycles; hour
    rows never count (the 40-day drop is not seen; the 3-day one only when >= 4 cycles)."""
    r, _, conns = _db(tmp_path, [(_mid_minute(3), range(n)), (_mid_minute(40), range(n))], with_runs=False)
    try:
        assert _drops(r, "TIMELINE_WEEK", False) == week
        assert _drops(r, "TIMELINE_ALL", False) == all_
    finally:
        _close(conns)


def test_f7_the_run_metric_is_written_only_while_positive(monkeypatch):
    net = _Net(monkeypatch, answering=(GW,))
    w = _widget(net)
    p = LP.LatencyProbe({})
    _run(p, net, w, 3)
    net.answering = set()
    _run(p, net, w, 3)
    net.answering = {GW}
    _run(p, net, w, 2)
    assert [v for _, v in w.widget_state.series(LAT.STAT_GW_LOST_RUN)] == [1.0, 2.0, 3.0]
    assert w.widget_state.series(LAT.STAT_ANCHOR_LOST_RUN) == []


def test_f7_the_stats_sheet_counts_the_same(tmp_path):
    from netspeedtray.tests.unit.test_overview_outages import _sheet
    r, _, conns = _db(tmp_path, [(_mid_minute(40), range(2))])
    try:
        out = _sheet(r, datetime.fromtimestamp(NOW - 59 * DAY), datetime.fromtimestamp(NOW))
        assert out is not None and out["count"] == 1
    finally:
        _close(conns)


# --- review of F4-F7 (2026-12-01): outages 2.2.2 counts must still count -----------------------------
# The reviewer's scenarios (D:\Scratch\review-f47\test_hidden_outages.py), against the Windows-like
# fake: 2.2.2 counts one drop in each; the first F4-F6 cut counted none in the first two.

def _both_hops(w):
    return S.monitor_outages(w.widget_state.series(LAT.STAT_GW_TIMEOUT),
                             w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT))


def test_review_wifi_drop_route_vanishes_immediately(monkeypatch):
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 30)
    net.gateway = None                       # media disconnect: route gone, nothing answers
    _run(p, net, w, 40)
    net.gateway = GW
    _run(p, net, w, 20)
    out = _both_hops(w)
    assert out["count"] == 1 and 110 <= out["total_down_seconds"] <= 130
    for stat in (LAT.STAT_GW_TIMEOUT, LAT.STAT_ANCHOR_TIMEOUT):
        assert sum(v >= 0.5 for _, v in w.widget_state.series(stat)) >= 38, stat


def test_review_router_reboot_then_wan_resync(monkeypatch):
    """Router reboots: no route for 60 s, the SAME router comes back and answers, its WAN resyncs for
    2 minutes. One 3-minute internet drop - getting the same router back is not a new network."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 30)
    net.gateway = None
    p.invalidate_gateway()
    _run(p, net, w, 20)
    net.gateway, net.answering = GW, {GW}
    p.invalidate_gateway()
    _run(p, net, w, 40)
    net.answering = {GW, ANCHOR}
    _run(p, net, w, 20)
    out = S.monitor_outages(w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT))
    assert out["count"] == 1 and 170 <= out["total_down_seconds"] <= 190
    assert _both_hops(w)["count"] == 1


def test_review_wan_dies_lan_up(monkeypatch):
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 30)
    net.answering = {GW}
    _run(p, net, w, 40)
    net.answering = {GW, ANCHOR}
    _run(p, net, w, 10)
    assert _both_hops(w)["count"] == 1


def test_review_wake_into_a_dead_wan_counts_after_the_quiet_window(monkeypatch):
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 30)
    net.sleep(3600)
    net.answering = {GW}
    _run(p, net, w, 40)
    net.answering = {GW, ANCHOR}
    _run(p, net, w, 10)
    assert _both_hops(w)["count"] == 1


def test_review_a_new_router_whose_internet_is_down_is_not_checkable(monkeypatch):
    """Failover to a DIFFERENT gateway whose WAN is down. The internet host has not answered on this
    network yet, and this is indistinguishable from a network that blocks outbound ping (a hotel, an
    office) - F6's "can't check": nothing stored. (2.2.2 counted a drop here, and also counted the
    blocked network as one endless drop.) The router hop is recorded as usual."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 30)
    net.gateway, net.answering = "192.168.1.254", {"192.168.1.254"}
    p.invalidate_gateway()
    _run(p, net, w, 40)
    net.answering = {"192.168.1.254", ANCHOR}
    _run(p, net, w, 10)
    assert not [v for _, v in w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT) if v > 0]
    assert len(w.widget_state.series(LAT.STAT_GW_TIMEOUT)) == 80


def test_review_a_slow_cycle_inside_an_outage_is_not_a_sleep(monkeypatch):
    """Review S5: during a WAN outage a cycle can take far longer than 3 s (the host name's DNS
    lookup timing out, a stalled WMI fallback). Awake the whole time, so no quiet window: the
    outage keeps being recorded."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 10)
    net.answering = {GW}
    _run(p, net, w, 3)
    _run(p, net, w, 1, cadence=45.0)          # one very slow cycle, awake throughout
    _run(p, net, w, 10)
    lost = [v for _, v in w.widget_state.series(LAT.STAT_ANCHOR_TIMEOUT) if v >= 0.5]
    assert len(lost) == 14, "losses after a slow cycle were dropped as if the PC had slept"


def test_the_awake_clock_reads_on_windows():
    a = LP._awake_seconds()
    assert isinstance(a, float) and a > 0


# --- review S3: a rollup row whose run is below the bar is a blip, not a bridge ------------------------

def _hour_rows(n, drops, span, blip_down, drop_down):
    from netspeedtray.core.db.history_reader import LossRow
    t0 = T0 // 3600 * 3600
    return [LossRow(datetime.fromtimestamp(t0 + i * span), 1.0, drop_down if i in drops else blip_down,
                    span, 3.0 if i in drops else 1.0) for i in range(n)]


def test_review_hour_rows_with_blips_do_not_chain_two_drops():
    out = S.monitor_outages(_hour_rows(48, (10, 40), 3600, 6.0, 15.0))
    assert out["count"] == 2
    assert out["total_down_seconds"] == pytest.approx(2 * 3 * LAT.OUTAGE_CYCLE_SEC), \
        "an hour row's downtime is its known run, not the inflated estimate"


def test_review_minute_rows_with_blips_do_not_chain_two_drops():
    assert S.monitor_outages(_hour_rows(60, (5, 50), 60, 3.0, 9.0))["count"] == 2


def test_review_hour_chain_in_a_real_db(tmp_path):
    """Two real 9 s drops 20 h apart, one lost cycle in every other hour, 40 days ago: 2 drops."""
    base = (NOW - 40 * DAY) // 3600 * 3600
    events = [(base + h * 3600 + 1221, range(3) if h in (5, 25) else (0,)) for h in range(30)]
    r, _, conns = _db(tmp_path, events)
    try:
        assert _drops(r, "TIMELINE_ALL", False) == 2
    finally:
        _close(conns)


# --- review S4: coverage ("steady since") agrees with the drops counted -------------------------------

def test_review_coverage_reaches_the_hour_rows_that_drops_are_counted_from(tmp_path):
    r, _, conns = _db(tmp_path, [(_mid_minute(40), range(2)), (_mid_minute(3), range(1))])
    try:
        n, first = r.metric_coverage(LAT.STAT_ANCHOR_TIMEOUT, datetime.fromtimestamp(NOW - 59 * DAY),
                                     datetime.fromtimestamp(NOW))
        assert first is not None and first.timestamp() <= NOW - 39 * DAY, \
            "the internet line's 'since' is newer than the 40-day drop it counts"
    finally:
        _close(conns)


def test_review_coverage_never_reaches_hours_from_before_the_metric(tmp_path):
    r, _, conns = _db(tmp_path, [(_mid_minute(40), range(2)), (_mid_minute(3), range(1))], with_runs=False)
    try:
        _, first = r.metric_coverage(LAT.STAT_ANCHOR_TIMEOUT, datetime.fromtimestamp(NOW - 59 * DAY),
                                     datetime.fromtimestamp(NOW))
        assert first is not None and first.timestamp() >= NOW - 31 * DAY
    finally:
        _close(conns)


def test_review_the_lost_run_metric_is_a_count(tmp_path):
    r, _, conns = _db(tmp_path, [(_mid_minute(3), range(2))])
    try:
        units = dict(conns[0].execute(
            "SELECT name, unit FROM metrics WHERE name IN (?, ?, ?)",
            (LAT.STAT_GW_LOST_RUN, LAT.STAT_ANCHOR_LOST_RUN, "latency_gw")).fetchall())
        assert units[LAT.STAT_GW_LOST_RUN] == units[LAT.STAT_ANCHOR_LOST_RUN] == "count"
        assert units["latency_gw"] == "ms"
    finally:
        _close(conns)


# --- re-check of the review fixes (D:\Scratch\recheck-f47\test_new_paths.py) -------------------------

def test_recheck_a_route_that_vanishes_inside_the_quiet_window_is_still_an_outage(monkeypatch):
    """Wake; the router is back and answers for 9 s; then the route goes for 180 s. The vanish falls
    inside the quiet window - the window stores nothing, the rest of the outage is recorded."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe(_INTERNET_ON)
    _run(p, net, w, 30)
    net.sleep(600)
    _run(p, net, w, 3)
    net.gateway = None
    p.invalidate_gateway()
    _run(p, net, w, 60)
    net.gateway = GW
    p.invalidate_gateway()
    _run(p, net, w, 20)
    out = _both_hops(w)
    assert out["count"] == 1 and 150 <= out["total_down_seconds"] <= 180


def test_recheck_router_only_flapping_link_with_a_silent_router_between(monkeypatch):
    """Default setting (router only): the link flaps 10x - route gone 9 s, the same router back but
    silent 9 s. The router had answered; getting it back is not a new network: one 3-minute drop."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe({})
    _run(p, net, w, 30)
    for _ in range(10):
        net.gateway = None
        p.invalidate_gateway()
        _run(p, net, w, 3)
        net.gateway, net.answering = GW, set()
        p.invalidate_gateway()
        _run(p, net, w, 3)
    net.answering = {GW}
    _run(p, net, w, 20)
    out = S.monitor_outages(w.widget_state.series(LAT.STAT_GW_TIMEOUT))
    assert out["count"] == 1 and out["total_down_seconds"] >= 170


def test_recheck_same_router_back_but_silent_is_still_down(monkeypatch):
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe({})
    _run(p, net, w, 30)
    net.gateway = None
    p.invalidate_gateway()
    _run(p, net, w, 10)
    net.gateway, net.answering = GW, set()
    p.invalidate_gateway()
    _run(p, net, w, 40)
    net.answering = {GW}
    _run(p, net, w, 20)
    out = S.monitor_outages(w.widget_state.series(LAT.STAT_GW_TIMEOUT))
    assert out["count"] == 1 and out["total_down_seconds"] >= 140


def test_recheck_a_false_return_from_the_awake_clock_latches_the_fallback(monkeypatch):
    """QueryUnbiasedInterruptTime returning FALSE (not raising) must not leave the detector
    alternating between two clocks."""
    calls = []

    def failing(ptr):
        calls.append(1)
        return 0
    monkeypatch.setattr(LP, "_unbiased_clock", failing)
    monkeypatch.setattr(LP.time, "monotonic", lambda: 42.0)
    assert LP._awake_seconds() == 42.0
    assert LP._awake_seconds() == 42.0
    assert len(calls) == 1, "the failing clock was asked again after it failed"
