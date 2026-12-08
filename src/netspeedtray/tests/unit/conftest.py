import os

# Run Qt tests headless and deterministically. Must be set before any QApplication
# is created (pytest-qt's qtbot fixture and the q_app fixture below). `setdefault`
# lets a developer override it locally (e.g. to actually see a dialog) without
# editing this file.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "1")  # pin DPI for render determinism

# The real %APPDATA% / %LOCALAPPDATA% are redirected for the whole session in tests/conftest.py
# (one level up, so it also runs before the integration tests import anything).

import pytest
from PyQt6.QtWidgets import QApplication

# ONE QApplication for the whole process, created here and held by this module until exit.
# Many test modules used to declare their own ``q_app``/``qt_app`` fixture (all removed in 2.2.1) (``QApplication.instance() or
# QApplication([])``), several module-scoped. Whichever of them ran first in a process used to CREATE
# the app, and was then its only owner: at that module's teardown the wrapper was released, the C++
# QApplication was destroyed, and the next Qt test made a second one. After that recreate, PyQt6 no
# longer releases the wrappers of C++-created children (a scroll area's viewport, a combo's line
# edit, ...) when their Python-created parent is destroyed, so those stale wrappers stay in sip's
# address map. A later object allocated at a reused address (a QBoxLayout) was then handed back by
# findChildren(QWidget) as the old QWidget wrapper, and name_controls' accessibleName() read it as a
# widget: an access violation or "Negative size passed to PyUnicode_New" (PR #505, parallel order).
# The product creates exactly one QApplication (monitor.py) and never hits this.
_SESSION_APP = QApplication.instance() or QApplication([])


@pytest.fixture(scope="session")
def q_app():
    """Provides a QApplication instance for the test session.

    pytest-qt's own ``qtbot``/``qapp`` fixtures reuse ``QApplication.instance()``,
    so this coexists with them (both return the same singleton).
    """
    return QApplication.instance() or _SESSION_APP


@pytest.fixture(scope="session")
def qt_app(q_app):
    """The same session app under the other name some modules use. Test modules no longer declare their
    own ``q_app``/``qt_app`` that only returns the app (this module creates it at import): only a
    fixture that does EXTRA setup belongs in a test module, and it should say so."""
    return q_app


def dispose_widget(widget) -> None:
    """Destroy a test's top-level widget NOW, on the C++ side, instead of leaving it to Python's
    cyclic GC. A parentless page or dialog with signal/lambda reference cycles was otherwise
    collected at a random point in some LATER test, which crashed the run with an access violation
    (depending on test order). Safe to call twice."""
    from PyQt6 import sip
    if widget is None or sip.isdeleted(widget):
        return
    try:
        widget.close()
    except RuntimeError:
        pass
    if not sip.isdeleted(widget):
        sip.delete(widget)


@pytest.fixture
def qt_owned(q_app):
    """``qt_owned(widget)`` -> widget, destroyed deterministically at teardown (dispose_widget)."""
    owned = []

    def own(widget):
        owned.append(widget)
        return widget
    yield own
    for w in reversed(owned):
        dispose_widget(w)
    from PyQt6.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def _live_win_event_hooks() -> list:
    import threading
    from netspeedtray.utils.win_event_hook import WinEventHook
    return [t for t in threading.enumerate() if isinstance(t, WinEventHook) and t.is_alive()]


@pytest.fixture(autouse=True)
def _no_leaked_win_event_hooks():
    """No test may leave a WinEventHook thread running. Each one is a real, often SYSTEM-WIDE
    SetWinEventHook whose callback keeps firing on whatever the desktop does for the rest of the run;
    nine of them were alive when the integration/2.2.3 suite died with an access violation
    (2026-12-01). A leaked hook is stopped here and the test fails, naming it - fix the owner's
    cleanup (stop() / its Qt parent), never this check."""
    before = set(_live_win_event_hooks())
    yield
    leaked = [t for t in _live_win_event_hooks() if t not in before]
    # stop() only posts WM_QUIT, it does not join: a hook its owner already stopped may still be
    # unwinding its message loop. Give those a moment; only a hook nobody stopped is a leak.
    for t in leaked:
        if getattr(t, "_stop_requested", False):
            t.join(2.0)
    leaked = [t for t in leaked if t.is_alive()]
    if not leaked:
        return
    for t in leaked:
        t.stop()
    for t in leaked:
        t.join(2.0)
    pytest.fail("WinEventHook thread(s) still running after the test: " + ", ".join(
        f"event 0x{t.event_to_watch:X}" for t in leaked), pytrace=False)


@pytest.fixture(autouse=True)
def _no_real_disable_tips_policy(monkeypatch):
    """Never read the machine's real ``DisableTips`` policy (HKLM/HKCU): since 2.2.2 it also hides the
    Monitor's internet offer and the automatic temperature setup, so a PC (or CI runner) with the policy
    set would fail every test of those. Patches the reader ``startup_notices`` imported by name, not
    ``tips_disabled_by_policy`` itself: a test's own policy fixture still overrides this, and
    test_startup_notices' ``fake_policy`` puts the real reader back over a faked winreg."""
    from netspeedtray.core import startup_notices
    monkeypatch.setattr(startup_notices, "policy_value_set", lambda name: False)


@pytest.fixture(autouse=True)
def _no_shared_pdh_luids(monkeypatch):
    """Every GPU poll records the PDH adapter LUIDs it saw in gpu_adapters (#609, for Settings); one
    test's set must never collapse another test's adapters."""
    from netspeedtray.core import gpu_adapters
    monkeypatch.setattr(gpu_adapters, "_last_pdh_luids", None)


@pytest.fixture(autouse=True)
def _no_real_vendor_gpu_libraries(monkeypatch):
    """No StatsMonitorThread under test may load a real GPU vendor library (C8: NVML / Level Zero / ADL)
    on the developer's PC - pyzes would read the real Intel iGPU and make every GPU test depend on the
    machine. Tests of the vendor layer inject fake providers (VendorGpuReader(factories=...))."""
    from netspeedtray.core.gpu_vendor import reader
    monkeypatch.setattr(reader, "PROVIDER_FACTORIES", {})
    # Nor read this PC's HAGS setting (HwSchMode): with it on, a PDH-read NVIDIA/AMD card would carry
    # the F3 hover note and GPU results would depend on the machine. Tests that need it set _hags_mode.
    from netspeedtray.core import gpu_vendor
    monkeypatch.setattr(gpu_vendor, "hags_mode", lambda: None)


def fake_pynvml_module(pci_device_id=0x282010DE, subsys=0x8A2C103C):
    """A stand-in for the ``pynvml`` module (nvidia-ml-py): one NVIDIA GPU, counted calls."""
    import types
    calls = {"init": 0, "shutdown": 0}

    class NVMLError(Exception):
        def __init__(self, value=999):
            super().__init__(value)
            self.value = value

    def init():
        calls["init"] += 1

    def shutdown():
        calls["shutdown"] += 1

    nv = types.SimpleNamespace(
        NVMLError=NVMLError, NVMLError_LibraryNotFound=type("NVMLError_LibraryNotFound", (NVMLError,), {}),
        NVML_ERROR_NOT_SUPPORTED=3, NVML_ERROR_LIBRARY_NOT_FOUND=12, NVML_TEMPERATURE_GPU=0,
        nvmlInit=init, nvmlShutdown=shutdown, nvmlDeviceGetCount=lambda: 1,
        nvmlDeviceGetHandleByIndex=lambda i: f"h{i}",
        nvmlDeviceGetPciInfo=lambda h: types.SimpleNamespace(pciDeviceId=pci_device_id, pciSubSystemId=subsys),
        nvmlDeviceGetName=lambda h: b"NVIDIA GeForce RTX",
        nvmlDeviceGetUtilizationRates=lambda h: types.SimpleNamespace(gpu=99),
        nvmlDeviceGetTemperatureV=lambda h, s: 77,
        nvmlDeviceGetPowerUsage=lambda h: 123000,
        nvmlDeviceGetMemoryInfo=lambda h: types.SimpleNamespace(total=4096 * 2 ** 20))
    return nv, calls


@pytest.fixture(params=["no_vendor_library", "nvml_present"])
def vendor_nvml_present(request, monkeypatch):
    """C8 review #5: run a 2.2.1 GPU suite (Optimus, #236) both without any vendor library and with a fake
    NVML present. Those suites' adapters carry no PCI device id, so NVML can never match their cards -
    and an NVIDIA card NVML cannot match must behave exactly as in 2.2.1 (nvidia-smi, PDH, LHM), whatever
    NVML lists. The reader runs inline here (no worker threads per test)."""
    if request.param == "nvml_present":
        import functools
        from netspeedtray.core import gpu_vendor
        from netspeedtray.core.gpu_vendor import nvidia, reader
        nv, calls = fake_pynvml_module()
        monkeypatch.setattr(reader, "PROVIDER_FACTORIES", {"nvidia": lambda: nvidia.NvmlProvider(nvml=nv)})
        from netspeedtray.core import monitor_thread
        # Inline, on the monitor's own clock (the suites fake ``monitor_thread.time``).
        monkeypatch.setattr(gpu_vendor, "VendorGpuReader", functools.partial(
            reader.VendorGpuReader, threaded=False, clock=lambda: monitor_thread.time.monotonic()))
        return calls
    return None


@pytest.fixture(autouse=True)
def _isolate_update_marker(tmp_path, monkeypatch):
    """No test may read or write the real %APPDATA%/NetSpeedTray/staged_update.json or stage into
    the real %LOCALAPPDATA%/NetSpeedTray/updates (#260): ``apply_update`` records its outcome
    there, and an unisolated CLI test once wrote a stray entry into the maintainer's live marker.
    Tests that need the marker override ``_marker_path`` themselves; this is the floor."""
    from netspeedtray.core import update_applier
    root = tmp_path / "_isolated_update_state"
    monkeypatch.setattr(update_applier, "_marker_path",
                        lambda: str(root / "appdata" / update_applier._STAGED_MARKER_NAME))
    monkeypatch.setattr(update_applier, "staging_root",
                        lambda: str(root / "localappdata" / "NetSpeedTray" / "updates"))
    # Recorded staged folders are only deleted from a staging location; in tests that is the
    # test's own Downloads stand-in (or tmp_path itself) - never the real Downloads.
    monkeypatch.setattr(update_applier, "_downloads_dirs", raising=False, value=
                        lambda: [str(tmp_path / "Downloads"), str(tmp_path)])


@pytest.fixture(autouse=True)
def _no_real_shell_launch(monkeypatch):
    """No test may open a real browser or Explorer window on the machine running the suite:
    ``os.startfile`` (behind ``helpers.open_external``, the guided-copy folder reveal and
    ``webbrowser.open`` on Windows) is a no-op here. A test that checks a launch fakes it itself."""
    if hasattr(os, "startfile"):
        monkeypatch.setattr(os, "startfile", lambda *a, **k: None)


class _NoLhmWebServer:
    """Stand-in for LhmHttpClient: LibreHardwareMonitor's web server is not running."""

    def __init__(self, *args, **kwargs):
        from netspeedtray import constants
        self.calls = 0
        self.host = constants.lhm.HTTP_HOST
        self.port = constants.lhm.HTTP_PORT
        self.status = constants.lhm.STATUS_NOT_FOUND

    def get_snapshot(self):
        self.calls += 1
        return None

    def reset_backoff(self):
        pass

    def configure(self, port, username="", password=""):
        self.port = port


@pytest.fixture(autouse=True)
def _no_real_lhm_web_server(monkeypatch):
    """No StatsMonitorThread under test may read a real LibreHardwareMonitor on the developer's
    machine (127.0.0.1:8085, #187): a live LHM would answer ahead of the WMI/ACPI sources a test
    pins, and its absence costs a connect attempt. Tests of the HTTP source itself use
    netspeedtray.core.lhm_http directly, against servers they start; tests that want an LHM
    reading set ``thread._lhm_http`` themselves."""
    from netspeedtray.core import monitor_thread
    monkeypatch.setattr(monitor_thread, "LhmHttpClient", _NoLhmWebServer)


class _NoWindowsVerdict:
    """Stand-in for ConnectivityWatcher: no WinRT, no registry - Windows' verdict is not known."""

    def __init__(self, *args, **kwargs):
        self.reads = 0
        self.closed = 0

    def read(self):
        self.reads += 1
        return None

    def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def _no_real_windows_verdict(monkeypatch):
    """No StatsMonitorThread under test may read this PC's real Windows connectivity verdict (2.3,
    utils/connectivity_watcher): it is on whenever latency checks are, and a WinRT call on a test's
    thread - many tests run the poll loop on pytest's own (STA) thread - crashed a worker with an
    access violation. Tests of the watcher build ConnectivityWatcher with fakes, or set
    ``thread._conn_watcher`` themselves."""
    from netspeedtray.core import monitor_thread
    monkeypatch.setattr(monitor_thread, "ConnectivityWatcher", _NoWindowsVerdict)


@pytest.fixture(autouse=True)
def _backups_not_quitting(monkeypatch):
    """A widget ``cleanup()`` under test calls ``history_backup.cancel_all`` (the app is quitting), which
    refuses every later backup for the rest of the process - right for the app, wrong for the next
    test (#334). Each test starts with backups allowed."""
    from netspeedtray.core.db import history_backup
    monkeypatch.setattr(history_backup, "_cancelled", False)


@pytest.fixture(autouse=True)
def _pin_windows_theme(monkeypatch):
    """Pin the Windows (taskbar) theme the colour scheme resolves against, so no test depends on the
    machine running it (on a light-mode CI runner the factory white text once turned black and failed
    exact assertions that pass on a dark-mode dev PC, PR #409).

    Dark by default; NST_TEST_WINDOWS_THEME=light runs the suite under a light taskbar, to prove a test
    doesn't depend on it. The cached flag is cleared, so the first resolve reads the pinned value. A
    test that needs a specific theme patches color_scheme itself (or passes ``light=``), which overrides
    this floor."""
    import os
    from netspeedtray.utils import color_scheme
    light = os.environ.get("NST_TEST_WINDOWS_THEME", "dark").strip().lower() == "light"
    monkeypatch.setattr(color_scheme, "read_system_uses_light_theme", lambda: 1 if light else 0)
    monkeypatch.setattr(color_scheme, "_shell_light", None)
    # ...and no High Contrast / accent taskbar (legibility "L"): a dev PC with an accent bar must not
    # change what the suite paints. Tests of those states patch read_taskbar_appearance themselves.
    from netspeedtray.utils.taskbar_appearance import PLAIN
    monkeypatch.setattr(color_scheme, "read_taskbar_appearance", lambda shell_light=False: PLAIN)
    monkeypatch.setattr(color_scheme, "_appearance", None)


@pytest.fixture(autouse=True)
def _fresh_per_taskbar_layout_cache(monkeypatch):
    """The per-HWND layout cache and background-probe queue (#373) are process-wide; tests reuse the
    same fake HWNDs, so each test starts (and ends) with both empty - one test's landed layout must
    never answer for another's taskbar. And no test starts a real background UIA probe thread by
    placing a widget on a mocked tray-less bar (PositionManager._refresh_trayless_bar_layout): it
    would flip the layout worker's ``running`` flag under tests that drive the worker by hand. Tests of
    the background probe import the real function at module level (before this patch applies)."""
    from netspeedtray.utils import taskbar_utils
    monkeypatch.setattr(taskbar_utils, "request_background_layout_probe", lambda _hwnd: None)
    # The Widgets toggle (TaskbarDa) is pinned ON: layout reads drop the Widgets box while it is off
    # (#473), and no test may depend on the machine's setting. Tests of the toggle patch it themselves.
    monkeypatch.setattr(taskbar_utils, "_widgets_toggle_on", lambda: True, raising=False)
    monkeypatch.setattr(taskbar_utils, "_widgets_flip", {"on": None, "gen": 0, "on_at": None},
                        raising=False)
    taskbar_utils._layout_by_hwnd.clear()
    del taskbar_utils._layout_background[:]
    getattr(taskbar_utils, "_layout_superseded", {}).clear()
    # The slot's "probing" key (the gen whose probe has started) is set by _layout_worker and is in
    # none of the tests' FRESH dicts, which reset "gen" to 0. A stale value from an earlier test then
    # equals a low gen of the next one, and request_taskbar_layout_probe takes a never-started request
    # for a started one - it is dropped instead of moved to the background queue. Order-dependent:
    # surfaced by `pytest -n auto` (test_a_stand_in_box_expires_when_no_probe_confirms_it, then
    # test_slot_requests_from_several_bars_in_one_tick_all_get_probed).
    taskbar_utils._layout_state.pop("probing", None)
    yield
    taskbar_utils._layout_state.pop("probing", None)
    taskbar_utils._layout_by_hwnd.clear()
    del taskbar_utils._layout_background[:]


@pytest.fixture(autouse=True)
def _fresh_font_release_state():
    """utils/font_release keeps one process-wide flag: ``shut_down``, set by NetworkSpeedWidget.cleanup()
    (app quit) so that no window destroyed during cleanup schedules a release - and never cleared, as
    the process is exiting. Tests run cleanup() on real widgets (test_quit_bounded, test_quit_order_...)
    and the process does NOT exit, so every later schedule_font_release in that process was a silent
    no-op: test_settings_font_memory's release tests timed out whenever a quit test had run before them
    on the same pytest-xdist worker. Each test starts (and ends) with no release pending and the flag off."""
    from netspeedtray.utils import font_release
    font_release.cancel_pending_release()
    font_release._state["shut_down"] = False
    yield
    font_release.cancel_pending_release()
    font_release._state["shut_down"] = False
