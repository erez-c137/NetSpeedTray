"""
HardwareActivityWorker + HardwareBarList - the Monitor Hardware tab. Verifies per-process CPU is
normalized to total-CPU and the idle process is excluded, GPU% is summed per PID from PDH instance
names, and the bar list builds/updates/sorts + handles empty/RDP states.
"""
import types

import pytest

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.views.monitor.hardware.list import HardwareBarList, HardwareRow
from netspeedtray.views.monitor.hardware.feed import HardwareFeed
from netspeedtray.utils.process_snapshot import ProcessReading, ProcessSnapshotReader, Snapshot
import netspeedtray.views.monitor.hardware.worker as W


def _proc(pid, name, cpu_time=0.0, mem=0, created=1):
    return ProcessReading(pid, name, created, cpu_time, mem)


def _worker(monkeypatch, *polls, cores=4, every=2.0):
    """A worker whose successive samples read `polls` (lists of processes), `every` seconds apart."""
    shots = iter([Snapshot(100.0 + i * every, procs) for i, procs in enumerate(polls)])
    monkeypatch.setattr(W, "ProcessSnapshotReader", lambda: types.SimpleNamespace(read=lambda: next(shots)))
    w = W.HardwareActivityWorker()
    w._cpu_count = cores
    got = []
    w.data_ready.connect(got.append)
    for _ in polls:
        w.sample()
    return got


def _hrow(name, cpu, rss=0, gpu=0.0):
    return {"identity_key": name.casefold(), "display_name": name,
            "cpu_pct": cpu, "rss_bytes": rss, "gpu_pct": gpu}


def _hpayload(rows, gpu=True):
    return {"rows": rows, "proc_count": len(rows),
            "total_cpu_pct": sum(r["cpu_pct"] for r in rows),
            "total_rss_bytes": sum(r["rss_bytes"] for r in rows),
            "updated_at": "12:00:00", "gpu_available": gpu}


# --- worker --------------------------------------------------------------------

def test_worker_excludes_idle_and_normalises_cpu(monkeypatch, q_app):
    monkeypatch.setattr(W, "win32pdh", None)   # no GPU column in this test
    MB = 1024 * 1024
    got = _worker(
        monkeypatch,
        [_proc(0, "", 1000.0), _proc(10, "a.exe", 50.0), _proc(11, "a.exe", 7.0), _proc(20, "b.exe", 1.0)],
        [_proc(0, "", 1008.0),                     # idle time is not work: must be excluded
         _proc(10, "a.exe", 54.0, 100 * MB),       # 4 s of CPU in 2 s = 200% of a core
         _proc(11, "a.exe", 9.0, 50 * MB),         # same identity -> summed
         _proc(20, "b.exe", 1.8, 10 * MB)])
    assert all(r["cpu_pct"] == 0.0 for r in got[0]["rows"])   # the first read is only a baseline
    rows = {r["display_name"]: r for r in got[-1]["rows"]}
    assert set(rows) == {"a.exe", "b.exe"}
    assert abs(rows["a.exe"]["cpu_pct"] - 75.0) < 0.1      # (200+100)/4
    assert rows["a.exe"]["rss_bytes"] == 150 * MB
    assert abs(rows["b.exe"]["cpu_pct"] - 10.0) < 0.1
    assert got[-1]["rows"][0]["display_name"] == "a.exe"   # sorted busiest-first
    assert got[-1]["gpu_available"] is False


def test_worker_counts_a_reused_pid_as_a_new_process(monkeypatch, q_app):
    """The new owner of a pid has its own CPU clock: neither negative nor the old owner's total."""
    monkeypatch.setattr(W, "win32pdh", None)
    got = _worker(monkeypatch,
                  [_proc(10, "old.exe", 500.0, created=1), _proc(11, "old2.exe", 1.0, created=1)],
                  [_proc(10, "new.exe", 2.0, created=2), _proc(11, "new2.exe", 2.0, created=2)])
    rows = {r["display_name"]: r["cpu_pct"] for r in got[-1]["rows"]}
    assert rows == {"new.exe": pytest.approx(25.0), "new2.exe": pytest.approx(25.0)}   # 2 s of 2 s, 4 cores


def test_worker_never_asks_psutil_per_process(monkeypatch, q_app):
    """#732: one call per process, each refused one taking a full snapshot, froze the window for
    seconds. The sampler reads the one system-wide snapshot."""
    import psutil
    monkeypatch.setattr(W, "win32pdh", None)
    monkeypatch.setattr(psutil, "process_iter",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("per-process sweep")))
    w = W.HardwareActivityWorker()
    got, errors = [], []
    w.data_ready.connect(got.append)
    w.error.connect(errors.append)
    w.sample()
    assert errors == [] and got[0]["proc_count"] > 5


def test_snapshot_matches_psutil_for_this_process():
    """The struct offsets against the live system: our own name, start, CPU time and memory."""
    import os
    import psutil
    me = psutil.Process()
    reader = ProcessSnapshotReader()
    before = sum(me.cpu_times()[:2])
    processes = {p.pid: p for p in reader.read().processes}
    after = sum(me.cpu_times()[:2])
    mine = processes[os.getpid()]
    assert mine.name.casefold() == me.name().casefold()
    assert before - 0.02 <= mine.cpu_time <= after + 0.02
    assert mine.create_time / 1e7 - 11644473600 == pytest.approx(me.create_time(), abs=1.0)
    assert mine.private_bytes == pytest.approx(me.memory_full_info().uss, rel=0.25)
    assert processes[4].name == "System"
    assert len(processes) == pytest.approx(len(psutil.pids()), abs=25)


def test_snapshot_grows_its_buffer(monkeypatch):
    import ctypes
    import os
    reader = ProcessSnapshotReader()
    reader._buffer = ctypes.create_string_buffer(64)
    assert os.getpid() in {p.pid for p in reader.read().processes}


def test_snapshot_refused_raises():
    reader = ProcessSnapshotReader()
    reader._query = lambda *a: 0xC0000022
    with pytest.raises(OSError, match="C0000022"):
        reader.read()


def test_worker_max_gpu_per_pid_from_pdh(monkeypatch, q_app):
    """GPU% is the MAX across a PID's engines (they overlap in time), matching the system sampler."""
    class _PDH:
        PDH_FMT_DOUBLE = 0
        def OpenQuery(self): return "q"
        def AddCounter(self, q, path): return "c"
        def CollectQueryData(self, q): pass
        def GetFormattedCounterArray(self, c, fmt):
            return {
                "pid_10_luid_x_eng_0_engtype_3D": 30.0,
                "pid_10_luid_x_eng_1_engtype_Copy": 10.0,   # same PID -> MAX(30,10) = 30, not 40
                "pid_20_luid_x_eng_0_engtype_3D": 5.0,
                "pid_0_luid_x_engtype_3D": 99.0,            # idle pid, no proc -> ignored
            }
        def CloseQuery(self, q): pass

    monkeypatch.setattr(W, "win32pdh", _PDH())
    got = _worker(monkeypatch, [_proc(10, "a.exe"), _proc(20, "b.exe")])
    rows = {r["display_name"]: r for r in got[-1]["rows"]}
    assert abs(rows["a.exe"]["gpu_pct"] - 30.0) < 0.1       # max(30, 10) across engines
    assert abs(rows["b.exe"]["gpu_pct"] - 5.0) < 0.1
    assert got[-1]["gpu_available"] is True


def test_worker_excludes_system_and_pseudo_processes(monkeypatch, q_app):
    """PID 4 System and the Memory Compression / Registry pseudo-processes are excluded too."""
    monkeypatch.setattr(W, "win32pdh", None)
    got = _worker(monkeypatch, [_proc(4, "System", 60.0), _proc(100, "MemCompression", 0.0, 900 << 20),
                                _proc(101, "Registry", 0.0, 59 << 20), _proc(200, "real.exe", 8.0, 10 << 20)])
    names = {r["display_name"] for r in got[-1]["rows"]}
    assert names == {"real.exe"}   # System / MemCompression / Registry all excluded


# --- bar list ------------------------------------------------------------------

def test_list_builds_and_summarises(q_app):
    lst = HardwareBarList(I18nStrings("en_US"))
    lst.set_payload(_hpayload([_hrow("a.exe", 40, 100, 5), _hrow("b.exe", 2, 50)]))
    assert set(lst._rows.keys()) == {"a.exe", "b.exe"}
    assert "2 processes" in lst._summary.text()


def test_list_bar_relative_to_busiest(q_app):
    lst = HardwareBarList(I18nStrings("en_US"))
    lst.set_payload(_hpayload([_hrow("busy", 40), _hrow("light", 10)]))
    assert lst._rows["busy"]._bar._frac == 1.0            # 40/40
    assert abs(lst._rows["light"]._bar._frac - 0.25) < 0.01  # 10/40


def test_list_inplace_update_and_prune(q_app):
    lst = HardwareBarList(I18nStrings("en_US"))
    lst.set_payload(_hpayload([_hrow("a", 5), _hrow("b", 3)]))
    row_a = lst._rows["a"]
    lst.set_payload(_hpayload([_hrow("a", 9)]))
    assert lst._rows["a"] is row_a and "b" not in lst._rows
    assert lst._list_layout.count() == 2   # 1 row + 1 stretch


def test_list_keeps_layout_and_styles_while_readings_update(qt_owned, mocker):
    lst = qt_owned(HardwareBarList(I18nStrings("en_US")))
    lst.set_payload(_hpayload([_hrow("a", 5), _hrow("b", 3)]))
    layout = lst._list_layout
    item_a, item_b = layout.itemAt(0), layout.itemAt(1)
    row_a = lst._rows["a"]
    name_style = mocker.spy(row_a._name, "setStyleSheet")

    lst.set_payload(_hpayload([_hrow("a", 7), _hrow("b", 3)]))
    assert layout.itemAt(0) is item_a and layout.itemAt(1) is item_b
    name_style.assert_not_called()
    assert row_a._cpu.text() == "7%" and "CPU 7%" in row_a.accessibleName()

    lst.set_payload(_hpayload([_hrow("b", 3), _hrow("a", 0)]))
    assert layout.itemAt(0).widget() is lst._rows["b"]
    assert layout.itemAt(1).widget() is row_a
    name_style.assert_called_once()


def test_list_empty_and_rdp(q_app):
    lst = HardwareBarList(I18nStrings("en_US"))
    lst.set_payload(_hpayload([]))
    assert lst._summary.text() == getattr(I18nStrings("en_US"), "HARDWARE_NO_DATA_MESSAGE", "No process data.")
    lst.set_unavailable("rdp")
    assert "Remote Desktop" in lst._summary.text() or "RDP" in lst._summary.text()


def test_gpu_column_shows_dash_when_unavailable(q_app):
    lst = HardwareBarList(I18nStrings("en_US"))
    lst.set_payload(_hpayload([_hrow("a.exe", 5, 100, 0)], gpu=False))
    assert lst._rows["a.exe"]._gpu.text() == "-"


def test_feed_rdp_degrades_without_thread(q_app, monkeypatch):
    import netspeedtray.utils.rdp_utils as rdp
    monkeypatch.setattr(rdp, "is_rdp_session", lambda: True)
    seen = []
    feed = HardwareFeed()
    feed.unavailable.connect(seen.append)
    feed.start()
    assert seen == ["rdp"] and feed._worker is None
    feed.teardown()


def test_feed_never_queues_a_second_sample_behind_a_slow_one(q_app):
    """#732: samples slower than the 2 s timer piled up and kept running after the tab was left."""
    feed = HardwareFeed()
    asked = []
    feed._request_sample.connect(lambda: asked.append(1))
    for _ in range(4):
        feed._poll()
    assert len(asked) == 1
    feed._on_sample_done({})
    feed._poll()
    assert len(asked) == 2
    feed._on_worker_error("refused")    # a failed sample must not stop the polling
    feed._poll()
    assert len(asked) == 3
    feed.teardown()


def test_feed_keeps_polling_after_a_real_sample(q_app, monkeypatch):
    """The worker's data_ready must reach the in-flight flag, or the list would update once and stop."""
    import time
    import netspeedtray.utils.rdp_utils as rdp
    monkeypatch.setattr(rdp, "is_rdp_session", lambda: False)
    monkeypatch.setattr(W, "win32pdh", None)
    feed = HardwareFeed()
    got = []
    feed.payload_ready.connect(got.append)
    try:
        feed.start()
        deadline = time.monotonic() + 20
        while len(got) < 2 and time.monotonic() < deadline:
            q_app.processEvents()
            feed._poll()
            time.sleep(0.01)
        assert len(got) >= 2
    finally:
        feed.teardown()
