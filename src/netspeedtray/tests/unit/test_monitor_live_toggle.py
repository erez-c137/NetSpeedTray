"""
Live/Pause for the Monitor graph. The shared GraphHost owns the one canonical "is live" flag (so the
Network + Hardware tabs stay in sync); the LiveToggle pill is a thin view bound to it.

Pausing must NEVER load matplotlib (it's the cheap path), and resuming must refresh once so the frozen
view jumps to "now". The pill must reflect a state change no matter which surface caused it.
"""
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings


def _cfg(**over):
    c = dict(constants.config.defaults.DEFAULT_CONFIG)
    c.update(over)
    return c


def _host(live=True):
    from netspeedtray.views.monitor.graph_host import GraphHost
    mw = MagicMock()
    cfg = _cfg(live_update=live)
    mw.config = cfg
    mw.config_manager = MagicMock()
    return GraphHost(mw, cfg, I18nStrings("en_US")), cfg


# --- GraphHost contract ---------------------------------------------------------

def test_pause_is_transient_emits_and_never_loads_matplotlib(q_app):
    h, cfg = _host(live=True)
    assert h.is_live is True
    seen = []
    h.live_changed.connect(seen.append)

    h.set_live(False)
    assert h.is_live is False
    assert cfg["live_update"] is True          # NOT persisted - pause is per-session (reopens live)
    assert seen == [False]
    assert h._loaded is False                  # the cheap path: pausing imports nothing

    h.set_live(False)                          # idempotent - no second emit
    assert seen == [False]


def test_resume_starts_realtime_and_catches_up(q_app):
    h, cfg = _host()
    h.set_live(False)                          # every host opens live now, so pause first
    calls = []
    h.start_realtime = lambda: calls.append("start")          # stub out the matplotlib-loading path
    h.update_graph = lambda show_loading=True: calls.append(("update", show_loading))
    seen = []
    h.live_changed.connect(seen.append)

    h.set_live(True)
    assert h.is_live is True
    assert "start" in calls
    assert ("update", False) in calls          # jump to "now" instead of waiting a tick
    assert seen == [True]


def test_host_always_opens_live_even_if_config_says_paused(q_app):
    # A stale config from before pause became transient must not reopen the Monitor frozen.
    h, _c = _host(live=False)
    assert h.is_live is True


def _loaded_host(monkeypatch, *dates):
    from netspeedtray.views.graph.coordinator import GraphCoordinator

    host, _ = _host()
    host._loaded = True
    host.renderer = MagicMock()
    host.coordinator = GraphCoordinator(host)
    monkeypatch.setattr(host, "_time_range", lambda: dates)
    monkeypatch.setattr(host, "_net_styles", lambda _seq: {})
    requests = []
    host.request_data_processing.connect(requests.append)
    return host, requests


@pytest.mark.parametrize("period,days,expected_ms", [
    (0, 30.0, 1000), (8, 4 / 24, 1000), (2, 1.0, 5000), (4, 30.0, 30000), (5, 365.0, 30000),
])
def test_live_query_cadence_follows_the_selected_window(q_app, monkeypatch, period, days, expected_ms):
    end = datetime(2026, 7, 1)
    host, requests = _loaded_host(monkeypatch, end - timedelta(days=days), end)
    host._history_period_value = period
    host.update_graph()
    assert len(requests) == 1            # the first graph is immediate at any cadence
    assert host.coordinator.realtime_timer.interval() == expected_ms


def test_busy_graph_skips_timer_ticks_and_keeps_only_the_latest_filter(q_app, monkeypatch):
    end = datetime(2026, 7, 1)
    host, requests = _loaded_host(monkeypatch, end - timedelta(days=30), end)
    host.update_graph()
    first = requests[0]
    for _ in range(10):
        host.coordinator.realtime_timer.timeout.emit()
    host.set_interface_filter("Ethernet")
    host.set_interface_filter("Wi-Fi")
    assert requests == [first]

    host._on_data_ready([], 0, 0, first.sequence_id)
    assert len(requests) == 2 and requests[-1].interface_name == "Wi-Fi"
    host.renderer.render.assert_not_called()       # the first reply had the previous filter
    host._on_data_ready([], 0, 0, requests[-1].sequence_id)
    host.renderer.render.assert_called_once()
    assert len(requests) == 2


def test_graph_worker_error_releases_the_refresh_slot(q_app, monkeypatch):
    end = datetime(2026, 7, 1)
    host, requests = _loaded_host(monkeypatch, end - timedelta(days=30), end)
    host.update_graph()
    host.set_interface_filter("Wi-Fi")
    host._on_worker_error("failed read")
    assert len(requests) == 2 and requests[-1].interface_name == "Wi-Fi"
    host._on_worker_error("another failed read")
    host.coordinator.realtime_timer.timeout.emit()
    assert len(requests) == 3


# --- LiveToggle view binding ----------------------------------------------------

class _FakeHost(QObject):
    """Minimal stand-in exposing just the surface LiveToggle binds to."""
    live_changed = pyqtSignal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._live = True
        self.calls = []

    @property
    def is_live(self) -> bool:
        return self._live

    def set_live(self, v) -> None:
        v = bool(v)
        if v == self._live:
            return
        self._live = v
        self.calls.append(v)
        self.live_changed.emit(v)


def test_pill_click_pauses_and_rerenders(q_app):
    from netspeedtray.views.monitor.live_toggle import LiveToggle
    host = _FakeHost()
    pill = LiveToggle(host, I18nStrings("en_US"))
    assert "Live" in pill.text()

    pill.click()                               # user presses -> freeze
    assert host.calls == [False]
    assert "Paused" in pill.text()             # re-rendered from the host's live_changed


def test_pill_syncs_to_external_change(q_app):
    from netspeedtray.views.monitor.live_toggle import LiveToggle
    host = _FakeHost()
    pill = LiveToggle(host, I18nStrings("en_US"))
    pill.click()                               # now paused
    assert "Paused" in pill.text()

    host.set_live(True)                        # the OTHER tab's pill resumed -> this one must follow
    assert "Live" in pill.text()
