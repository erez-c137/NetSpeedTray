"""
2.3 design §1.2 - ConnectivityWatcher: Windows' own verdict for the connection state, with its OWN
subscription on the stats worker (so it runs with the network-name readout off), a 10 s safety
refresh, the stand-down registry values read on a network change only, off while latency checks are
off, closed on its owning thread. Fakes only: no WinRT, no registry, no network.
"""
import ast
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import Qt

from netspeedtray import constants
from netspeedtray.core.connection_state import WindowsVerdict
from netspeedtray.utils import connectivity_watcher as CW

REFRESH = constants.network.connection.WINDOWS_REFRESH_SEC


class _Fake:
    """A subscribe + reader + stand-down reader pair that records calls and threads."""

    def __init__(self):
        self.t = 0.0
        self.level, self.key = 3, "a/n"
        self.reads = 0
        self.stand_down_reads = 0
        self.stand_down = False
        self.callback = None
        self.subscribed_on = None
        self.unsubscribed_on = None

    def clock(self):
        return self.t

    def subscribe(self, callback):
        self.callback = callback
        self.subscribed_on = threading.get_ident()

        def unsubscribe():
            self.unsubscribed_on = threading.get_ident()
            self.callback = None
        return unsubscribe

    def reader(self):
        self.reads += 1
        return self.level, self.key

    def stand_down_reader(self):
        self.stand_down_reads += 1
        return self.stand_down

    def watcher(self):
        return CW.ConnectivityWatcher(reader=self.reader, subscribe=self.subscribe,
                                      stand_down_reader=self.stand_down_reader, clock=self.clock)


def test_reads_once_then_from_cache_until_the_safety_refresh():
    f = _Fake()
    w = f.watcher()
    assert w.read() == WindowsVerdict(3, "a/n", False)
    f.t += REFRESH - 1
    f.level = 1
    assert w.read().level == 3 and f.reads == 1, "an unchanged tick calls nothing"
    f.t += 1
    assert w.read().level == 1 and f.reads == 2, "the 10 s safety refresh"
    assert f.stand_down_reads == 1, "the registry is read at start and on a network change only"


def test_a_network_change_rereads_level_and_stand_down():
    f = _Fake()
    w = f.watcher()
    w.read()
    f.level, f.stand_down = 1, True
    f.callback(None)                      # NetworkStatusChanged (a WinRT threadpool thread)
    v = w.read()
    assert v == WindowsVerdict(1, "a/n", True)
    assert f.reads == 2 and f.stand_down_reads == 2


def test_no_internet_profile_is_a_level_of_none():
    f = _Fake()
    f.level, f.key = None, None
    assert f.watcher().read() == WindowsVerdict(None, None, False)


def test_a_failed_read_is_none_and_not_retried_every_tick():
    f = _Fake()
    f.reader = Mock(side_effect=RuntimeError("winrt"))
    w = f.watcher()
    assert w.read() is None
    f.t += 1
    assert w.read() is None
    assert f.reader.call_count == 1


def test_close_unsubscribes_and_reenabling_starts_fresh():
    f = _Fake()
    w = f.watcher()
    w.read()
    assert w.subscribed
    w.close()
    assert not w.subscribed and f.callback is None
    w.close()   # idempotent
    w.read()
    assert w.subscribed and f.reads == 2 and f.stand_down_reads == 2


def test_never_reads_every_profile():
    """GetConnectionProfiles() lists Hyper-V / WSL vEthernet as LocalAccess - only the internet
    profile is Windows' verdict (S6 §1)."""
    tree = ast.parse(Path(CW.__file__).read_text(encoding="utf-8"))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "get_connection_profiles" not in names
    assert "get_internet_connection_profile" in names


def test_read_internet_profile_shapes(monkeypatch):
    adapter = SimpleNamespace(network_adapter_id="ad", network_item=SimpleNamespace(network_id="nw"))
    profile = SimpleNamespace(get_network_connectivity_level=lambda: 1, network_adapter=adapter)
    info = SimpleNamespace(get_internet_connection_profile=lambda: profile)
    monkeypatch.setattr(CW, "_get_network_information", lambda: info)
    assert CW.read_internet_profile() == (1, "ad/nw")
    info.get_internet_connection_profile = lambda: None
    assert CW.read_internet_profile() == (None, None)


@pytest.mark.skipif(sys.platform != "win32", reason="winreg")
@pytest.mark.parametrize("probing, policy, expected", [
    (None, None, False), (1, None, False), (0, None, True), (None, 1, True), (1, 0, False)])
def test_probing_disabled_from_either_registry_value(monkeypatch, probing, policy, expected):
    c = constants.network.connection
    values = {(c.PROBING_KEY, c.PROBING_VALUE): probing, (c.PROBING_POLICY_KEY, c.PROBING_POLICY_VALUE): policy}
    monkeypatch.setattr(CW, "_read_hklm_dword", lambda path, name: values[(path, name)])
    assert CW.read_probing_disabled() is expected


# --- on the stats worker ------------------------------------------------------------------------------

def _worker(monkeypatch, config, fake):
    from netspeedtray.core import monitor_thread as module
    thread = module.StatsMonitorThread(interval=0.05, config=config)
    thread._conn_watcher = fake.watcher()
    thread._network_identity_monitor = Mock()
    thread._init_com = Mock()
    thread._update_lhm_notice = Mock()
    for name in ("_cleanup_gpu_query", "_cleanup_thermal_query", "_cleanup_power_query",
                 "_cleanup_ohm_wmi", "_cleanup_com", "_collect_power_stats"):
        monkeypatch.setattr(thread, name, Mock())
    monkeypatch.setattr(module, "is_rdp_session", lambda: False)
    monkeypatch.setattr(module, "hardware_collection_gates", lambda _config, _force: (False, False))
    monkeypatch.setattr(module, "memory_collection_gates", lambda _config, _force: (False, False))
    monkeypatch.setattr(module.psutil, "net_io_counters", lambda **_kwargs: {"eth": 1})
    monkeypatch.setattr(module.psutil, "cpu_percent", lambda **_kwargs: 0)
    return thread


def test_runs_with_the_network_name_readout_off_and_closes_on_its_own_thread(monkeypatch):
    f = _Fake()
    thread = _worker(monkeypatch, {"show_network_identity": False, "latency_enabled": True}, f)
    emitted = []

    def on_stats(stats):
        emitted.append(stats)
        if len(emitted) >= 3:
            thread._is_running = False
    thread.stats_ready.connect(on_stats, Qt.ConnectionType.DirectConnection)
    thread.start()
    assert thread.wait(10000)
    assert all(s.get("conn_windows") == WindowsVerdict(3, "a/n", False) for s in emitted)
    assert all("network_identity" not in s for s in emitted)
    main = threading.get_ident()
    assert f.subscribed_on is not None and f.subscribed_on != main
    assert f.unsubscribed_on == f.subscribed_on, "closed on the thread that subscribed"


def test_off_while_latency_checks_are_off(monkeypatch):
    f = _Fake()
    thread = _worker(monkeypatch, {"latency_enabled": True}, f)
    stats = {}
    thread._collect_conn_windows(stats)
    assert "conn_windows" in stats and thread._conn_watcher.subscribed
    thread.config = {"latency_enabled": False}
    stats = {}
    thread._collect_conn_windows(stats)
    assert "conn_windows" not in stats
    assert not thread._conn_watcher.subscribed and f.unsubscribed_on is not None
    reads = f.reads
    thread._collect_conn_windows({})
    assert f.reads == reads, "no Windows calls while off"


def test_no_subscription_means_no_winrt_call():
    """The subscription holds this thread's WinRT apartment: without it (init_apartment failed - an
    STA thread - or not Windows) WinRT is never called; the subscribe is retried at the interval."""
    f = _Fake()
    f.subscribe = Mock(side_effect=RuntimeError("RPC_E_CHANGED_MODE"))
    w = f.watcher()
    assert w.read() is None and f.reads == 0 and f.stand_down_reads == 0
    f.t += REFRESH
    assert w.read() is None and f.subscribe.call_count == 2 and f.reads == 0
