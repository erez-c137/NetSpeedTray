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
    """Fake network: the default gateway (None = no route), who answers, a monotonic + wall clock."""

    def __init__(self, monkeypatch, gateway=GW, answering=(GW, ANCHOR)):
        self.gateway = gateway
        self.answering = set(answering)
        self.t = 1000.0          # monotonic
        self.wall = float(T0)    # time.time()
        monkeypatch.setattr(LP, "default_gateway_ip", lambda: self.gateway)
        monkeypatch.setattr(LP, "icmp_ping_ms", lambda ip, timeout_ms=1000: 3.0 if ip in self.answering else None)
        monkeypatch.setattr(LP, "link_state", lambda gw: LP.LINK_UNKNOWN)
        monkeypatch.setattr(LP.time, "monotonic", lambda: self.t)
        monkeypatch.setattr(LP.time, "time", lambda: self.wall)
        monkeypatch.setattr(LP.LatencyProbe, "_pause", lambda p, s: p._active)

    def advance(self, seconds):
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


def test_f5_router_outage_is_a_gap_not_a_healthy_stretch(monkeypatch):
    """Router answers; the cable is pulled: 3 lost bursts against the cached route, then the route is
    gone for 5 minutes; then it is back. History must hold the drop, then NOTHING - never 0.0 rows
    that read as "steady" through the outage."""
    net = _Net(monkeypatch)
    w = _widget(net)
    p = LP.LatencyProbe({})
    _run(p, net, w, 10)
    net.answering = set()                     # link dies; the route is still cached for a moment
    _run(p, net, w, 3)
    outage_start = net.wall
    net.gateway = None                        # Windows drops the default route
    p.invalidate_gateway()
    _run(p, net, w, 100)                      # 5 minutes without a route
    net.gateway, net.answering = GW, {GW}
    p.invalidate_gateway()
    _run(p, net, w, 10)

    rows = w.widget_state.series(LAT.STAT_GW_TIMEOUT)
    during = [v for ts, v in rows if outage_start <= ts.timestamp() < outage_start + 300]
    assert during == [], f"{len(during)} row(s) written while no route existed"
    out = S.monitor_outages(rows)
    assert out["count"] == 1
    # The drop ends at its last measured lost cycle: the 5-minute gap is "not checked", not downtime.
    assert out["total_down_seconds"] <= 3 * LAT.OUTAGE_CYCLE_SEC + 1e-6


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
