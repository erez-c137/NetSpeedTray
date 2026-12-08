"""
The stats worker must be a multithreaded (MTA) COM apartment: WMI sensor reads and Windows' WinRT
network-change notifications (ConnectivityWatcher, NetworkIdentityMonitor) run there, and WinRT's
init_apartment(MTA) fails with RPC_E_CHANGED_MODE on an STA thread.

pywin32 initialises COM on whichever thread imports ``pythoncom`` FIRST - STA unless
``sys.coinit_flags`` says otherwise - and a later CoInitializeEx(MTA) on that thread fails silently.
Since #486 the first import ran inside the worker's _init_com, so the worker was STA and Windows'
verdict was never read (2.3 review of #675). The suite never saw it: tests/conftest.py imports
pythoncom on the main thread first. So these checks run in a FRESH interpreter, where nothing has
imported pythoncom yet - exactly like the app.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3]

_SCRIPT = r"""
import json, sys, threading, types, logging
assert "pythoncom" not in sys.modules
from netspeedtray.core.monitor_thread import StatsMonitorThread
from netspeedtray.utils.com_utils import apartment_type, import_pythoncom
out = {}

def worker():
    fake = types.SimpleNamespace(logger=logging.getLogger("t"))
    StatsMonitorThread._init_com(fake)
    out["worker"] = apartment_type()
    out["worker_initialized"] = fake._com_initialized
    from winrt.runtime import ApartmentType, init_apartment, uninit_apartment
    try:
        init_apartment(ApartmentType.MULTI_THREADED)
        uninit_apartment()
        out["winrt_mta"] = True
    except Exception as e:
        out["winrt_mta"] = repr(e)

def sta_site():
    # The latency probe / connection check / shortcut reader ask for STA, after the worker imported.
    pythoncom = import_pythoncom(multithreaded=False)
    pythoncom.CoInitialize()
    out["sta_site"] = apartment_type()
    pythoncom.CoUninitialize()

t = threading.Thread(target=worker); t.start(); t.join()
t = threading.Thread(target=sta_site); t.start(); t.join()
out["coinit_flags_left"] = hasattr(sys, "coinit_flags")
print(json.dumps(out))
"""

_STA_FIRST = r"""
import json, sys, threading, types, logging
from netspeedtray.core.monitor_thread import StatsMonitorThread
from netspeedtray.utils.com_utils import apartment_type, import_pythoncom
out = {}
def sta_site():
    pythoncom = import_pythoncom(multithreaded=False)
    pythoncom.CoInitialize()
    out["sta_site"] = apartment_type()
def worker():
    fake = types.SimpleNamespace(logger=logging.getLogger("t"))
    StatsMonitorThread._init_com(fake)
    out["worker"] = apartment_type()
t = threading.Thread(target=sta_site); t.start(); t.join()
t = threading.Thread(target=worker); t.start(); t.join()
print(json.dumps(out))
"""


def _run(script: str) -> dict:
    env = dict(os.environ, PYTHONPATH=str(SRC))
    r = subprocess.run([sys.executable, "-c", script], cwd=str(SRC), env=env, capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(sys.platform != "win32", reason="COM apartments are Windows-only")
def test_worker_is_mta_when_it_imports_pythoncom_first():
    out = _run(_SCRIPT)
    assert out["worker"] == 1, f"stats worker apartment {out['worker']} (0 = STA): must be MTA"
    assert out["worker_initialized"] is True
    assert out["winrt_mta"] is True, out["winrt_mta"]
    assert out["sta_site"] in (0, 3), "an STA site must still get STA"
    assert out["coinit_flags_left"] is False, "sys.coinit_flags must not leak"


@pytest.mark.skipif(sys.platform != "win32", reason="COM apartments are Windows-only")
def test_worker_is_mta_when_another_thread_imported_pythoncom_first():
    out = _run(_STA_FIRST)
    assert out["sta_site"] in (0, 3)
    assert out["worker"] == 1


def test_failed_subscription_is_a_warning_once(monkeypatch, caplog):
    """A watcher that cannot subscribe never reads Windows' verdict: that must reach a user's log
    (WARNING), once - not hide at debug as it did while the worker was STA."""
    import logging
    from netspeedtray.utils import connectivity_watcher as cw

    monkeypatch.setattr(cw.ConnectivityWatcher, "_subscribe_warned", False, raising=False)

    def boom(_cb):
        raise OSError("RPC_E_CHANGED_MODE")

    caplog.set_level(logging.DEBUG, logger=cw.logger.name)
    for _ in range(3):
        w = cw.ConnectivityWatcher(reader=lambda: None, subscribe=boom, clock=lambda: 0.0)
        assert w.read() is None
        w.close()
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING and "notifications" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "RPC_E_CHANGED_MODE" in warnings[0].getMessage()
