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
    net.advance(3600)                                # asleep for an hour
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
    net = _Net(monkeypatch, gateway=None, answering=(ANCHOR,))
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
    net.advance(3600)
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
    net.advance(3600)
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
