"""
MonitorWindow shell - the unified Monitor (Overview / Network / Hardware): construction, lazy tab
building, and Hardware-tab config gating. Plus the import firewall (the whole point of the lazy
design): the shell must not pull matplotlib at module scope, or a glance at Overview would regress
the idle-RAM win.
"""
import os
import subprocess
import sys
import threading
from unittest.mock import MagicMock

import pytest

from netspeedtray import constants
from netspeedtray.constants.i18n import I18nStrings
from netspeedtray.views.monitor.window import MonitorWindow


def _main_widget():
    m = MagicMock()
    m.config = {}
    m.config_manager = MagicMock()
    return m


def _cfg(**over):
    c = dict(constants.config.defaults.DEFAULT_CONFIG)
    c.update(over)
    return c


def test_constructs_and_lazily_builds_tabs(q_app):
    w = MonitorWindow(_main_widget(), _cfg(monitor_cpu_enabled=True), I18nStrings("en_US"))
    # Overview is the default tab and is built eagerly on open.
    assert w._descriptors[0].tab_id == "overview"
    assert w._descriptors[0].page is not None
    # Network starts as a placeholder; activating it builds the real page.
    assert w._descriptors[1].page is None
    w._on_tab_changed(1)
    assert w._descriptors[1].page is not None


def test_hardware_tab_always_visible(q_app):
    # The Monitor forces hardware collection while open, so the Hardware tab is a dedicated
    # monitoring screen that always appears - not gated on the widget's monitor_*_enabled flags.
    off = MonitorWindow(_main_widget(), _cfg(monitor_cpu_enabled=False, monitor_gpu_enabled=False,
                                             monitor_ram_enabled=False, monitor_vram_enabled=False),
                        I18nStrings("en_US"))
    assert not off._tab_bar._buttons["hardware"].isHidden()


def test_gear_visible_only_on_hardware_tab(q_app):
    """The display-settings gear configures only the Hardware graph, so it shows on the Hardware tab
    and hides on Overview/Network - a persistent but inert gear on the other tabs confused users
    (#170). Its layout slot is retained when hidden so hiding it never reflows the header (the reason
    it used to be kept persistent-but-dimmed)."""
    w = MonitorWindow(_main_widget(), _cfg(monitor_cpu_enabled=True), I18nStrings("en_US"))
    hw = next(i for i, d in enumerate(w._descriptors) if d.tab_id == "hardware")
    ov = next(i for i, d in enumerate(w._descriptors) if d.tab_id == "overview")

    w._on_tab_changed(ov)
    assert w._gear.isHidden(), "gear must be hidden on Overview"
    w._on_tab_changed(hw)
    assert not w._gear.isHidden(), "gear must be shown on Hardware"
    w._on_tab_changed(ov)
    assert w._gear.isHidden(), "gear must hide again when leaving Hardware"
    # retained slot => hiding never reflows the header (no pivot flicker)
    assert w._gear.sizePolicy().retainSizeWhenHidden() is True


def test_monitor_forces_hardware_collection_while_open(q_app):
    # The Monitor flips the stats thread's override on while open (set in showEvent) and reverts it
    # on close - so its Overview/Hardware screens show hardware even with the widget's flags off.
    mw = _main_widget()
    win = MonitorWindow(mw, _cfg(monitor_cpu_enabled=False), I18nStrings("en_US"))
    win._set_force_hardware(True)
    assert mw.monitor_thread._force_hardware_collection is True
    win._set_force_hardware(False)
    assert mw.monitor_thread._force_hardware_collection is False


@pytest.mark.parametrize("kind", ["hardware", "network"])
def test_closing_process_feed_leaves_an_inflight_poll_to_finish(kind, qtbot, monkeypatch, mocker,
                                                                caplog):
    from PyQt6 import sip
    from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

    from netspeedtray.core import thread_reaper
    from netspeedtray.utils import rdp_utils
    from netspeedtray.views.monitor.hardware import feed as hardware
    from netspeedtray.views.monitor.network import app_feed as network

    entered, release, gpu_closed = threading.Event(), threading.Event(), threading.Event()

    class HeldSampler(QObject):
        data_ready = pyqtSignal(object)
        error = pyqtSignal(str)

        @pyqtSlot()
        def sample(self):
            entered.set()
            release.wait(5)
            self.data_ready.emit({})

        @pyqtSlot()
        def close_gpu_query(self):
            gpu_closed.set()

    monkeypatch.setattr(rdp_utils, "is_rdp_session", lambda: False)
    if kind == "hardware":
        monkeypatch.setattr(hardware, "HardwareActivityWorker", HeldSampler)
        feed = hardware.HardwareFeed()
    else:
        monkeypatch.setattr(network, "AppActivityWorker", HeldSampler)
        feed = network.AppActivityFeed()

    values = []
    feed.payload_ready.connect(values.append)
    feed.start()
    thread = feed._thread
    join = thread.wait
    wait = mocker.spy(thread, "wait")
    try:
        qtbot.waitUntil(entered.is_set)
        with caplog.at_level("DEBUG", logger="NetSpeedTray.ThreadReaper"):
            feed.teardown()
        assert "still running at close; releasing without blocking" in caplog.text
        wait.assert_not_called()
        assert feed._thread is None and thread.isRunning()
        assert thread_reaper.any_running()
        feed.teardown()
    finally:
        release.set()
        if not sip.isdeleted(thread):
            thread.quit()
            assert join(2000)

    qtbot.waitUntil(lambda: sip.isdeleted(thread))
    assert id(thread) not in thread_reaper._RETIRING_QT_THREADS
    assert not values
    assert gpu_closed.is_set() == (kind == "hardware")


def test_import_firewall_no_matplotlib_at_module_scope():
    """Importing the Monitor shell modules must NOT pull matplotlib (the lazy-loading contract)."""
    src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))  # .../src
    # Import the shell AND the at-risk modules (graph_host / network.tab / overview.tab). These sit
    # behind lazy factories so the shell never pulls them - but a module-scope `from views.graph...`
    # in any of them would load matplotlib (graph/__init__.py eagerly imports GraphWindow). Importing
    # them here directly is what catches such a regression.
    code = (
        "import sys\n"
        "import netspeedtray.views.monitor.window\n"
        "import netspeedtray.views.monitor.tab_bar\n"
        "import netspeedtray.views.monitor.lazy\n"
        "import netspeedtray.views.monitor.graph_host\n"
        "import netspeedtray.views.monitor.network.tab\n"
        "import netspeedtray.views.monitor.network.header\n"
        "import netspeedtray.views.monitor.network.app_list\n"
        "import netspeedtray.views.monitor.network.app_feed\n"
        "import netspeedtray.views.monitor.hardware.tab\n"
        "import netspeedtray.views.monitor.hardware.list\n"
        "import netspeedtray.views.monitor.hardware.feed\n"
        "import netspeedtray.views.monitor.hardware.worker\n"
        "import netspeedtray.views.monitor.overview.tab\n"
        "leaked = [m for m in sys.modules if m == 'matplotlib' or m.startswith('matplotlib.')]\n"
        "assert not leaked, 'matplotlib leaked into the Monitor modules: %r' % leaked\n"
        # The firewall contract names numpy too (it's the heaviest dep after matplotlib). The Overview's
        # summaries pull numpy, so they must be lazy - importing the modules must not load numpy.
        "assert 'numpy' not in sys.modules, 'numpy leaked into the Monitor modules at import time'\n"
        "assert 'netspeedtray.views.graph.window' not in sys.modules, 'graph package imported at module scope'\n"
        "print('FIREWALL_OK')\n"
    )
    env = dict(os.environ, PYTHONPATH=src, QT_QPA_PLATFORM="offscreen")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert r.returncode == 0, (r.stdout + "\n" + r.stderr)
    assert "FIREWALL_OK" in r.stdout
