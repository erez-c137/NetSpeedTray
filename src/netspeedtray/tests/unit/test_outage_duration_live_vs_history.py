"""One outage, two measurements: the "Back online" notification's length (AlertPolicy, on the live
ConnectionState) and the Connection history's (summaries.monitor_outages over the stored rows) - fed
the SAME probe samples through the widget's real _on_latency, the real WriterV8 and V8HistoryReader
(the agreement test's pipeline). Both start at the first lost cycle (ConnState.since_ts = the
history's run start). The live state leaves the outage at the first good cycle, one probe cycle
after the last lost one; the history ends a run at its last lost row + one raw cycle. So the two
are the same number of seconds and the same text, whatever the length.
"""
import logging
import sqlite3
import types
from datetime import datetime

import pytest

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.core import connection_alerts as CA
from netspeedtray.core import connection_state as CS
from netspeedtray.core import latency_probe as LP
from netspeedtray.core.db import schema_v8 as S8
from netspeedtray.core.db import writer_v8 as W8
from netspeedtray.core.db.history_reader import V8HistoryReader
from netspeedtray.tests.unit.test_connection_state_agreement import CYCLE, NOW, _sample
from netspeedtray.utils import summaries as S
from netspeedtray.utils.helpers import format_outage_duration
from netspeedtray.views.monitor import connection_history_sheet as SH
from netspeedtray.views.widget.main import NetworkSpeedWidget

LAT = constants.network.latency
EN = I18nStrings("en_US")


class _Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


class _Sink(CA.AlertSink):
    def __init__(self):
        self.backs = []

    def lost(self, tag, outage_id, state, down_sec, popup):
        return True

    def back(self, tag, outage_id, down_sec, popup):
        self.backs.append(down_sec)
        return True

    def repeated(self, count, until_ts):
        return True

    def remove(self, tag):
        pass


def _run(tmp_path, monkeypatch, lost_cycles, lost=None):
    lost = lost or _sample("lost", "lost")
    path = tmp_path / f"h{lost_cycles}.db"
    c = sqlite3.connect(path)
    S8.create_v8_schema(c)
    c.execute("INSERT INTO metadata (key, value) VALUES ('db_version', '8')")
    c.executemany("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                  [(W8.WriterV8.CLOCK_TRUSTED_KEY, str(NOW - 6 * 3600)),
                   (W8.WriterV8.CLOCK_CONTINUOUS_SINCE_KEY, "0")])
    c.commit()
    w = W8.WriterV8(c, version="test", poll_ms=1000)
    w.start_session(NOW - 86400)
    start = NOW - 5 * 3600
    clock = _Clock(start)
    monkeypatch.setattr(CS, "wall_now", clock)

    def add(stat, value, now=None, persist=True):
        w.add_hw_sample(int(now.timestamp()), stat, value)

    cs = CS.ConnectionState(enabled=True, public_enabled=True, host="1.1.1.1", clock=clock, mono=clock)
    widget = types.SimpleNamespace(_latency_loss_windows=LP.LatencyLossWindows(),
                                   widget_state=types.SimpleNamespace(add_hardware_stat=add),
                                   connection_state=cs)
    sink = _Sink()
    policy = CA.AlertPolicy(sink, lambda: True, clock=clock)
    cycles = [_sample()] * 200 + [lost] * lost_cycles + [_sample()] * 200
    last = None
    for sample in cycles:
        NetworkSpeedWidget._on_latency(widget, sample)
        if cs.state != last:
            last = cs.state
            policy.on_state(last)
        policy.tick()
        clock.t += CYCLE
        policy.tick()
    cs.tick()
    assert w.flush(int(clock.t))
    c.commit()
    rc = sqlite3.connect(path)
    reader = V8HistoryReader(lambda: rc, lambda: path, logging.getLogger("t"), clock=lambda: NOW)
    rows = reader.loss_history([LAT.STAT_GW_TIMEOUT, LAT.STAT_ANCHOR_TIMEOUT],
                               datetime.fromtimestamp(start - 600), datetime.fromtimestamp(NOW))
    out = S.monitor_outages(rows[LAT.STAT_GW_TIMEOUT], rows[LAT.STAT_ANCHOR_TIMEOUT])
    c.close()
    rc.close()
    return sink.backs, out["outages"]


@pytest.mark.parametrize("hop", ["router", "internet"])
@pytest.mark.parametrize("lost_cycles", [21, 30, 45, 50, 54, 55, 60, 100, 1201])
def test_the_toast_and_the_history_measure_one_outage_alike(tmp_path, monkeypatch, lost_cycles, hop):
    lost = _sample("lost", "lost") if hop == "router" else _sample("good", "lost")
    backs, outages = _run(tmp_path, monkeypatch, lost_cycles, lost)
    assert len(outages) == 1 and len(backs) == 1, (outages, backs)
    toast, history = backs[0], outages[0]["down_seconds"]
    assert abs(toast - history) < 1.0, (toast, history)
    # The texts each surface really shows: the toast's formatter and the history row's.
    assert CA.duration_text(toast, EN) == SH._duration(history, EN) == format_outage_duration(history, EN)
