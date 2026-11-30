"""
F1 (2.2.3): every PDH counter is added by its ENGLISH path, so non-English Windows reads GPU %, VRAM,
temperatures and power.

``PdhAddCounter`` wants the path in the display language of Windows; NetSpeedTray only ever wrote
English paths. ``PdhAddEnglishCounter`` is locale-neutral. ``PdhEnumObjectItems`` (used to find the
thermal-zone and Energy Meter instances) has no English twin, so instances are discovered through an
English wildcard counter when the English object name is unknown to it.

The fakes below model a GERMAN Windows: the localized calls (AddCounter, EnumObjectItems) do not
know the English names, AddEnglishCounter does.
"""
from unittest.mock import patch

import pytest

from netspeedtray.utils import pdh_counters


class PdhError(Exception):
    """Stands in for pywintypes.error."""


class GermanPdh:
    """win32pdh on German Windows: only the English-aware call accepts English paths."""
    PDH_FMT_DOUBLE = 0x200
    PERF_DETAIL_WIZARD = 400

    def __init__(self, arrays=None):
        self.added_english = []
        self.added_localized = []
        self.arrays = arrays or {}
        self._next = 100
        self.closed = []
        self.handles = {}

    def OpenQuery(self):
        return 7

    def CloseQuery(self, q):
        self.closed.append(q)

    def CollectQueryData(self, q):
        pass

    def _handle(self, path):
        self._next += 1
        self.handles[self._next] = path
        return self._next

    def AddEnglishCounter(self, q, path):   # noqa: N802 (pywin32 API name)
        self.added_english.append(path)
        return self._handle(path)

    def AddCounter(self, q, path):          # noqa: N802
        self.added_localized.append(path)
        raise PdhError(-1073738824, "AddCounter", "Das angegebene Objekt wurde nicht gefunden.")

    def EnumObjectItems(self, src, machine, obj, detail):   # noqa: N802
        raise PdhError(-1073738824, "EnumObjectItems", "Das angegebene Objekt wurde nicht gefunden.")

    def GetFormattedCounterArray(self, c, fmt):              # noqa: N802
        path = self.handles[c]
        for key, arr in self.arrays.items():
            if key in path:
                return dict(arr)
        raise PdhError(-2147481643, "GetFormattedCounterArray", "no data")

    def GetFormattedCounterValue(self, c, fmt):              # noqa: N802
        return (0, 0.0)


class EnglishOnlyPdh(GermanPdh):
    """A pywin32 that refuses AddEnglishCounter but whose localized AddCounter works (English Windows)."""

    def AddEnglishCounter(self, q, path):   # noqa: N802
        raise PdhError(1, "AddEnglishCounter", "refused")

    def AddCounter(self, q, path):          # noqa: N802
        self.added_localized.append(path)
        return self._handle(path)


# --- the helper ---------------------------------------------------------------------------------

def test_add_counter_uses_the_english_api():
    pdh = GermanPdh()
    handle = pdh_counters.add_counter(pdh, 7, r"\GPU Engine(*)\Utilization Percentage")
    assert handle is not None
    assert pdh.added_english == [r"\GPU Engine(*)\Utilization Percentage"]
    assert pdh.added_localized == []


def test_add_counter_falls_back_to_addcounter_when_the_english_api_fails():
    pdh = EnglishOnlyPdh()
    handle = pdh_counters.add_counter(pdh, 7, r"\Processor(_Total)\% Processor Time")
    assert pdh.handles[handle] == r"\Processor(_Total)\% Processor Time"
    assert pdh.added_localized == [r"\Processor(_Total)\% Processor Time"]


def test_add_counter_falls_back_when_the_english_api_is_missing():
    class OldPdh(EnglishOnlyPdh):
        pass
    pdh = OldPdh()
    pdh.AddEnglishCounter = None
    pdh_counters.add_counter(pdh, 7, r"\GPU Adapter Memory(*)\Dedicated Usage")
    assert pdh.added_localized == [r"\GPU Adapter Memory(*)\Dedicated Usage"]


def test_add_counter_raises_when_both_apis_fail():
    class Broken(GermanPdh):
        def AddEnglishCounter(self, q, path):   # noqa: N802
            raise PdhError(2, "AddEnglishCounter", "no object")
    with pytest.raises(PdhError):
        pdh_counters.add_counter(Broken(), 7, r"\Nope(*)\Nothing")


def test_object_instances_finds_instances_through_an_english_wildcard():
    pdh = GermanPdh(arrays={"Thermal Zone Information": {r"\_TZ.TZ00": 300.0, r"\_TZ.TZ01": 310.0}})
    names = pdh_counters.object_instances(pdh, "Thermal Zone Information", "Temperature")
    assert sorted(names) == [r"\_TZ.TZ00", r"\_TZ.TZ01"]
    assert pdh.added_english == [r"\Thermal Zone Information(*)\Temperature"]
    assert pdh.closed == [7]                          # the probe query is not leaked


def test_object_instances_is_empty_when_the_object_has_no_instances():
    pdh = GermanPdh()
    assert pdh_counters.object_instances(pdh, "Energy Meter", "Power") == []
    assert pdh.closed == [7]


def test_object_instances_keeps_the_cheap_enum_path_when_it_works():
    class EnglishWindows(GermanPdh):
        def EnumObjectItems(self, src, machine, obj, detail):   # noqa: N802
            return ([], ["RAPL_Package0_PKG"])
    pdh = EnglishWindows()
    assert pdh_counters.object_instances(pdh, "Energy Meter", "Power") == ["RAPL_Package0_PKG"]
    assert pdh.added_english == []


# --- every call site --------------------------------------------------------------------------

@pytest.fixture
def thread(q_app):
    from netspeedtray.core.monitor_thread import StatsMonitorThread
    t = StatsMonitorThread(interval=0.1)
    return t


def test_gpu_query_adds_all_three_counters_on_german_windows(thread):
    from netspeedtray.core import monitor_thread as mt
    pdh = GermanPdh()
    with patch.object(mt, "win32pdh", pdh), \
         patch.object(mt.gpu_adapters, "enumerate_adapters", return_value=None):
        assert thread._init_gpu_query() is True
    assert thread._gpu_util_counter is not None
    assert thread._gpu_vram_counter is not None
    assert thread._gpu_shared_counter is not None
    assert pdh.added_english == [r"\GPU Engine(*)\Utilization Percentage",
                                 r"\GPU Adapter Memory(*)\Dedicated Usage",
                                 r"\GPU Adapter Memory(*)\Shared Usage"]


def test_thermal_query_finds_zones_on_german_windows(thread):
    from netspeedtray.core import monitor_thread as mt
    pdh = GermanPdh(arrays={"Thermal Zone Information": {r"\_TZ.TZ00": 300.0}})
    with patch.object(mt, "win32pdh", pdh):
        assert thread._init_thermal_query() is True
    assert len(thread._thermal_hp_counters) == 1 and len(thread._thermal_counters) == 1
    assert r"\Thermal Zone Information(\_TZ.TZ00)\High Precision Temperature" in pdh.added_english
    assert r"\Thermal Zone Information(\_TZ.TZ00)\Temperature" in pdh.added_english


def test_power_query_finds_rapl_on_german_windows(thread):
    from netspeedtray.core import monitor_thread as mt
    pdh = GermanPdh(arrays={"Energy Meter": {"RAPL_Package0_PKG": 1.0, "RAPL_Package0_PP1": 1.0}})
    with patch.object(mt, "win32pdh", pdh):
        assert thread._init_power_query() is True
    assert thread._power_pkg_counter is not None and thread._power_pp1_counter is not None
    assert r"\Energy Meter(RAPL_Package0_PKG)\Power" in pdh.added_english


def test_monitor_hardware_worker_adds_gpu_engine_by_english_path(q_app, monkeypatch):
    from netspeedtray.views.monitor.hardware import worker as W
    pdh = GermanPdh()
    monkeypatch.setattr(W, "win32pdh", pdh)
    w = W.HardwareActivityWorker()
    w._ensure_gpu_query()
    assert w._gpu_query is not None and w._gpu_counter is not None
    assert pdh.added_english == [r"\GPU Engine(*)\Utilization Percentage"]
