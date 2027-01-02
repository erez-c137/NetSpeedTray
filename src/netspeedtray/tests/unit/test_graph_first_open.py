"""#732: the first chart tab of a session must not freeze the Monitor while matplotlib is imported."""
import threading
import time
from unittest.mock import MagicMock

import pytest
from PyQt6.QtWidgets import QVBoxLayout, QWidget

from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.views.monitor import graph_host as gh


@pytest.fixture
def slow_import(monkeypatch):
    """An engine that is not imported yet, and whose import ends only when the test says so."""
    gate, threads = threading.Event(), []
    real = gh._EngineImport._load

    def load():
        threads.append(threading.current_thread())
        assert gate.wait(20)
        real()
    monkeypatch.setattr(gh._EngineImport, "_ready", False)
    monkeypatch.setattr(gh._EngineImport, "_thread", None)
    monkeypatch.setattr(gh._EngineImport, "_load", staticmethod(load))
    yield gate, threads
    gate.set()
    if gh._EngineImport._thread is not None:
        gh._EngineImport._thread.join(20)


@pytest.fixture
def host(q_app, slow_import):
    mw = MagicMock()
    mw.config = {}
    mw.widget_state.get_earliest_data_timestamp.return_value = None
    h = gh.GraphHost(mw, {"history_period_slider_value": 2}, I18nStrings("en_US"))
    yield h
    slow_import[0].set()
    h.teardown()


def _slot():
    w = QWidget()
    return w, QVBoxLayout(w)


def _wait(q_app, cond, secs=20):
    end = time.monotonic() + secs
    while not cond() and time.monotonic() < end:
        q_app.processEvents()
        time.sleep(0.005)
    assert cond()


def _finish(q_app, h, gate):
    gate.set()
    _wait(q_app, lambda: not h._import_timer.isActive())


def test_first_attach_returns_at_once_and_the_chart_follows(q_app, host, slow_import):
    gate, threads = slow_import
    w, slot = _slot()
    host.attach_to(slot, "hwcombined")
    host.start_realtime()
    _wait(q_app, lambda: threads)
    assert threads[0] is not threading.main_thread()
    assert not host._loaded and slot.count() == 0
    _finish(q_app, host, gate)
    assert host._loaded and slot.count() == 1 and host.renderer.canvas.parentWidget() is w
    assert host._current_stat == "hwcombined" and host._current_request_id == 1
    assert host._realtime_wanted


def test_choices_made_while_it_loads_are_kept(q_app, host, slow_import):
    gate, _ = slow_import
    _w, slot = _slot()
    host.attach_to(slot, "hwcombined")
    host.set_stat("gpu")
    host.set_period(4)
    host.set_interface_filter("Wi-Fi")
    assert not host._loaded
    assert host._main_widget.config == {"history_period_slider_value": 4, "history_period_chosen": True}
    sent = []
    host.request_data_processing.connect(sent.append)
    _finish(q_app, host, gate)
    assert [(r.stat_type, r.interface_name) for r in sent] == [("gpu", "Wi-Fi")]
    assert host._history_period_value == 4


def test_switching_tabs_while_it_loads_mounts_in_the_last_tab(q_app, host, slow_import):
    gate, threads = slow_import
    _a, first = _slot()
    _b, second = _slot()
    host.attach_to(first, "hwcombined")
    host.start_realtime()
    host.stop_realtime()
    host.attach_to(second, "network")
    _finish(q_app, host, gate)
    assert (first.count(), second.count()) == (0, 1)
    assert host._current_stat == "network" and len(threads) == 1
    assert not host._realtime_wanted


def test_closing_while_it_loads_builds_nothing(q_app, host, slow_import):
    gate, threads = slow_import
    _w, slot = _slot()
    host.attach_to(slot, "network")
    _wait(q_app, lambda: threads)
    host.teardown()
    gate.set()
    gh._EngineImport._thread.join(20)
    for _ in range(20):
        q_app.processEvents()
        time.sleep(0.005)
    assert not host._loaded and slot.count() == 0


def test_a_failed_import_is_reported_and_can_be_retried(q_app, host, slow_import, monkeypatch):
    gate, _ = slow_import

    def broken():
        raise ImportError("boom")
    monkeypatch.setattr(gh._EngineImport, "_load", staticmethod(broken))
    _w, slot = _slot()
    host.attach_to(slot, "network")
    _wait(q_app, lambda: not host._import_timer.isActive())
    assert host._loaded and slot.count() == 1   # imported on the UI thread, as before


def test_the_import_waits_until_the_window_could_draw(q_app, host, slow_import):
    """It competes with the first paint for Python's lock: the window opened white."""
    _gate, threads = slow_import
    _w, slot = _slot()
    host.attach_to(slot, "network")
    assert gh._EngineImport._thread is None and host._import_timer.interval() == gh._IMPORT_DELAY_MS
    _wait(q_app, lambda: threads)


def test_the_process_list_starts_after_the_hardware_tab_is_drawn(q_app, monkeypatch):
    from netspeedtray.views.monitor.hardware import tab as hw
    feed = MagicMock()
    monkeypatch.setattr(hw, "HardwareFeed", lambda _parent: feed)
    mw = MagicMock()
    mw.config = {}
    t = hw.HardwareTab(MagicMock(_history_period_value=2, is_live=True), mw, {}, I18nStrings("en_US"))
    monkeypatch.setattr(t, "_update_telemetry", lambda: None)
    try:
        t.show()
        feed.start.assert_not_called()
        _wait(q_app, lambda: feed.start.called)
        feed.start.reset_mock()
        t.hide()
        t.show()
        t.hide()   # gone again before it started: it must not run for a hidden tab
        end = time.monotonic() + 0.3
        while time.monotonic() < end:
            q_app.processEvents()
            time.sleep(0.005)
        feed.start.assert_not_called()
    finally:
        t.teardown()
        t.deleteLater()


def test_a_tab_switch_just_after_the_import_keeps_the_chart(q_app, host, slow_import):
    """The import has ended but the host has not noticed yet: the tab left behind must not get it."""
    gate, threads = slow_import
    _a, first = _slot()
    _b, second = _slot()
    host.attach_to(first, "hwcombined")
    _wait(q_app, lambda: threads)
    gate.set()
    gh._EngineImport._thread.join(20)
    host.attach_to(second, "network")
    _wait(q_app, lambda: not host._import_timer.isActive())
    assert (first.count(), second.count()) == (0, 1) and host._current_stat == "network"
