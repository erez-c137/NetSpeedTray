"""
C8 (2.3): GPU utilization (and temperature / power) as the GPU maker reports it - #638.

Per adapter: the maker's library (NVML / Level Zero / ADL, core/gpu_vendor) -> LibreHardwareMonitor's
"GPU Core" load -> PDH's busiest engine. The libraries are faked at their boundary (a fake pynvml
module, a fake pyzes module, a fake atiadlxx.dll): nothing here loads a real vendor DLL.
"""
import ctypes
import threading
import time
import types

import pytest

from netspeedtray import constants
from netspeedtray.core import gpu_vendor
from netspeedtray.core.gpu_vendor import amd_adl, base, intel, nvidia, reader
from netspeedtray.core.gpu_vendor.base import DeviceInfo, ProviderUnavailable, Sample, match_devices
from netspeedtray.core.gpu_vendor.reader import VendorGpuReader
from netspeedtray.core.lhm_http import LhmGpu, LhmSnapshot
# The 2.2.1 Optimus harness: a StatsMonitorThread with faked PDH, battery facts and nvidia-smi.
from netspeedtray.tests.unit.test_optimus_nvidia_smi_wake import (  # noqa: F401  (clock is a fixture)
    BRD, DGPU_BUSY, IG_LUID, IGPU_BUSY, NV_LUID, RTX, UHD, _eng, _thread, _tick, clock)

RTX_DEV, RTX_SUB = 0x28E0, 0x8A2C103C
UHD_DEV = 0x4690
RTXd = RTX._replace(device_id=RTX_DEV, subsys_id=RTX_SUB)
UHDd = UHD._replace(device_id=UHD_DEV, subsys_id=0x894E103C)
NV_DEVICE = DeviceInfo(0x10DE, RTX_DEV, RTX_SUB, "NVIDIA GeForce RTX 4060 Laptop GPU")
IG_DEVICE = DeviceInfo(0x8086, UHD_DEV, 0, "Intel(R) Graphics [0x4690]")
FURMARK_PDH = {_eng(IG_LUID, 10): 3.0, _eng(NV_LUID, 11): 34.0}   # #638: Task Manager's ~34 %


class FakeProvider:
    """A vendor library at the provider boundary: counts opens / reads / closes."""

    def __init__(self, source, devices, samples=None, open_exc=None):
        self.source = source
        self.devices = list(devices)
        self.samples = dict(samples or {})
        self.open_exc = open_exc
        self.read_exc = None
        self.opens = self.reads = self.closes = 0
        self.block: threading.Event = None

    def open(self):
        self.opens += 1
        if self.open_exc is not None:
            raise self.open_exc
        return list(self.devices)

    def read(self):
        self.reads += 1
        if self.block is not None:
            self.block.wait(5.0)
        if self.read_exc is not None:
            raise self.read_exc
        return dict(self.samples)

    def close(self):
        self.closes += 1


def _with_vendor(t, clock, **providers):
    t._vendor_gpu = VendorGpuReader(factories={k: (lambda p=p: p) for k, p in providers.items()},
                                    threaded=False, clock=clock.monotonic)
    return t


# --- device matching ---------------------------------------------------------------------------

def test_match_devices_by_pci_identity_and_never_twins():
    assert match_devices([UHDd, RTXd, BRD], [NV_DEVICE, IG_DEVICE]) == {0: (0, NV_LUID), 1: (0, IG_LUID)}
    # A subsystem id that disagrees is another card.
    assert match_devices([RTXd], [NV_DEVICE._replace(subsys_id=0x1)]) == {}
    # Two identical cards: neither side can say which is which -> no vendor reading for either.
    twin = RTXd._replace(luid=(0, 0xBEEF))
    assert match_devices([RTXd, twin], [NV_DEVICE, NV_DEVICE]) == {}
    # AMD's second PCI vendor id is still AMD; an unknown device id never matches.
    radeon = UHDd._replace(vendor_id=0x1022, device_id=0x73BF, subsys_id=0)
    assert match_devices([radeon], [DeviceInfo(0x1002, 0x73BF, 0x0E3A1002)]) == {0: (0, IG_LUID)}
    assert match_devices([radeon], [DeviceInfo(0x1002, 0, 0)]) == {}


# --- the reader: which libraries start, policies, failures, freshness ----------------------------

def test_only_the_makers_present_get_a_library_and_blocked_ones_none(clock):
    made = []
    factories = {s: (lambda s=s: made.append(s) or FakeProvider(s, [])) for s in ("nvidia", "intel", "amd")}
    r = VendorGpuReader(factories=factories, threaded=False, clock=clock.monotonic)
    r.sync_adapters([UHDd, RTXd, BRD])
    assert sorted(made) == ["intel", "nvidia"] and r.has("nvidia") and not r.has("amd")
    r.sync_adapters([UHDd, RTXd], blocked=("intel",))
    assert not r.has("intel")
    nv = r._workers["nvidia"].provider
    r.tick()
    r.sync_adapters([UHDd])   # the NVIDIA eGPU unplugged: its library is closed
    assert not r.has("nvidia") and nv.closes == 1


def test_read_hold_close_policies(clock):
    p = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=80.0)})
    r = VendorGpuReader(factories={"nvidia": lambda: p}, threaded=False, clock=clock.monotonic)
    r.sync_adapters([RTXd])
    r.tick({"nvidia": gpu_vendor.HOLD})
    assert (p.opens, p.reads) == (0, 0)           # HOLD never opens or calls
    r.tick({"nvidia": gpu_vendor.READ})
    assert (p.opens, p.reads) == (1, 1)
    assert r.reading((0, NV_LUID), 3.0) == (Sample(util=80.0), "nvidia")
    r.tick({"nvidia": gpu_vendor.HOLD})
    assert p.reads == 1                            # open, but no call
    r.tick({"nvidia": gpu_vendor.CLOSE})
    assert p.closes == 1 and r.reading((0, NV_LUID), 3.0) is None   # closed: its readings go too


def test_failing_reads_keep_the_last_value_then_close_and_retry_later(clock):
    p = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=99.0)})
    r = VendorGpuReader(factories={"nvidia": lambda: p}, threaded=False, clock=clock.monotonic)
    r.sync_adapters([RTXd])
    r.tick()
    p.read_exc = RuntimeError("GPU is lost")
    seen = []
    for _ in range(constants.gpu.VENDOR_FAIL_AFTER):
        clock.t += 1.0
        r.tick()
        got = r.reading((0, NV_LUID), 3.0)
        seen.append(got[0].util if got else None)
    assert seen == [99.0] * (constants.gpu.VENDOR_FAIL_AFTER - 1) + [None]
    assert p.closes == 1 and not r.available("nvidia")
    clock.t += constants.gpu.VENDOR_RETRY_SEC - 1
    r.tick()
    assert p.opens == 1                             # still backing off
    clock.t += 2
    p.read_exc = None
    r.tick()
    assert p.opens == 2 and r.reading((0, NV_LUID), 3.0)[0].util == 99.0


def test_a_library_that_cannot_load_is_never_retried(clock):
    p = FakeProvider("intel", [], open_exc=ProviderUnavailable("no ze_loader.dll", permanent=True))
    r = VendorGpuReader(factories={"intel": lambda: p}, threaded=False, clock=clock.monotonic)
    r.sync_adapters([UHDd])
    for _ in range(3):
        r.tick()
        clock.t += 10 * constants.gpu.VENDOR_RETRY_SEC
    assert p.opens == 1 and not r.available("intel")


def test_a_stale_reading_expires(clock):
    p = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=70.0)})
    r = VendorGpuReader(factories={"nvidia": lambda: p}, threaded=False, clock=clock.monotonic)
    r.sync_adapters([RTXd])
    r.tick()
    clock.t += 2.9
    assert r.reading((0, NV_LUID), 3.0)[0].util == 70.0
    clock.t += 0.2
    assert r.reading((0, NV_LUID), 3.0) is None


def test_a_slow_call_runs_off_the_tick_keeps_the_last_value_then_hits_the_deadline():
    """Threaded: tick() never waits for the library. A call still running keeps the last good value
    until VENDOR_CALL_DEADLINE_SEC, then the readings are stale at once (the next source shows)."""
    now = [100.0]
    p = FakeProvider("intel", [IG_DEVICE], {0: Sample(util=40.0)})
    r = VendorGpuReader(factories={"intel": lambda: p}, threaded=True, clock=lambda: now[0])
    try:
        r.sync_adapters([UHDd])
        r.tick()
        _wait(lambda: r.reading((0, IG_LUID), 30.0) is not None)
        p.block = threading.Event()               # the driver's telemetry wait
        t0 = time.perf_counter()
        r.tick()
        assert time.perf_counter() - t0 < 0.05    # the tick does not wait for the call
        _wait(lambda: r._workers["intel"].busy_since is not None)
        now[0] += constants.gpu.VENDOR_CALL_DEADLINE_SEC - 0.1
        assert r.reading((0, IG_LUID), 30.0)[0].util == 40.0      # the last good value
        now[0] += 0.2
        assert r.reading((0, IG_LUID), 30.0) is None               # past the deadline: next source
        p.samples = {0: Sample(util=42.0)}
        p.block.set()
        _wait(lambda: (r.reading((0, IG_LUID), 30.0) or (Sample(),))[0].util == 42.0)
    finally:
        p.block = None
        r.close()


def _wait(cond, timeout=3.0):
    end = time.perf_counter() + timeout
    while time.perf_counter() < end:
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError("timed out")


# --- StatsMonitorThread: the chosen source per GPU -------------------------------------------------

def test_desktop_nvidia_reads_nvml_not_task_manager_and_never_spawns_nvidia_smi(q_app, monkeypatch, clock):
    """#638's case on a desktop: PDH 34 %, the vendor 99 % -> 99 % everywhere; temperature, power and
    the total from NVML; nvidia-smi is never started while NVML works."""
    t = _thread([RTXd, BRD], False, monkeypatch)
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=99.0, temp=61.0, power=95.0, vram_total_mib=8188.0)})
    _with_vendor(t, clock, nvidia=nv)
    for _ in range(30):
        r = _tick(t, clock, FURMARK_PDH)
    assert (r.util, r.util_source) == (99.0, "nvidia")
    assert (r.temp, r.power, r.vram_total) == (61.0, 95.0, 8188.0)
    assert t._run_child.call_count == 0
    assert t.gpu_util_sources == {(0, NV_LUID): "nvidia"}


def test_nvml_missing_keeps_nvidia_smi_and_pdh_exactly_as_before(q_app, monkeypatch, clock):
    t = _thread([RTXd, BRD], False, monkeypatch)
    nv = FakeProvider("nvidia", [], open_exc=ProviderUnavailable("no nvml.dll", permanent=True))
    _with_vendor(t, clock, nvidia=nv)
    spawns = []
    for i in range(12):
        before = t._run_child.call_count
        r = _tick(t, clock, FURMARK_PDH)
        if t._run_child.call_count > before:
            spawns.append(i)
    assert spawns == [0, 5, 10]                      # nvidia-smi's 5 s cadence, unchanged
    assert (r.util, r.util_source, r.temp, r.power) == (34.0, "pdh", 52.0, 21.5)
    assert nv.opens == 1


def test_each_provider_unavailable_falls_through_to_lhm_then_pdh(q_app, monkeypatch, clock):
    """NVIDIA: no NVML utilization (not supported) -> LHM's GPU Core load. Intel: no library -> PDH."""
    t = _thread([UHDd._replace(outputs=1), RTXd._replace(outputs=1), BRD], False, monkeypatch)
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=None, temp=50.0)})
    ig = FakeProvider("intel", [], open_exc=ProviderUnavailable("no ze_loader.dll", permanent=True))
    _with_vendor(t, clock, nvidia=nv, intel=ig)
    t._lhm_http.get_snapshot.return_value = LhmSnapshot(gpus=(
        LhmGpu("/gpu-nvidia/0", RTX.name, temperature=50.0, load=55.0),))
    _tick(t, clock, FURMARK_PDH)
    r = _tick(t, clock, FURMARK_PDH)
    assert t.gpu_util_sources == {(0, NV_LUID): "lhm", (0, IG_LUID): "pdh"}
    assert (r.util, r.util_source) == (55.0, "lhm")
    # LHM off (temperatures / power off: its web server is not read) -> PDH for both.
    r = _tick(t, clock, FURMARK_PDH, temp=False, power=False)
    assert (r.util, r.util_source) == (34.0, "pdh")


def test_multi_gpu_routes_each_vendor_to_its_own_card(q_app, monkeypatch, clock):
    t = _thread([UHDd._replace(outputs=1), RTXd._replace(outputs=1), BRD], False, monkeypatch)
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=80.0, temp=60.0, power=120.0, vram_total_mib=8188.0)})
    ig = FakeProvider("intel", [IG_DEVICE], {0: Sample(util=12.0, power=4.4)})
    _with_vendor(t, clock, nvidia=nv, intel=ig)
    t.config["hover_list_all_gpus"] = True
    pdh = {_eng(IG_LUID, 10): 30.0, _eng(NV_LUID, 11): 20.0}
    r = _tick(t, clock, pdh)
    assert (r.util, r.util_source, r.temp, r.power) == (80.0, "nvidia", 60.0, 120.0)   # Automatic
    rtx, uhd = t._gpu_cards(True, True)
    assert (rtx.util, rtx.util_source, rtx.temp, rtx.power, rtx.vram_total_gib) == (80.0, "nvidia", 60.0, 120.0,
                                                                                    8188.0 / 1024)
    assert (uhd.util, uhd.util_source, uhd.temp, uhd.power) == (12.0, "intel", None, 4.4)
    t.config["gpu_adapter"] = UHD.name   # the iGPU picked: its own vendor reading, never NVIDIA's
    r = _tick(t, clock, pdh)
    assert (r.util, r.util_source, r.temp, r.power) == (12.0, "intel", None, 4.4)


def test_a_failing_library_holds_its_value_briefly_then_the_widget_reads_pdh(q_app, monkeypatch, clock):
    t = _thread([RTXd, BRD], False, monkeypatch)
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=99.0)})
    _with_vendor(t, clock, nvidia=nv)
    assert _tick(t, clock, FURMARK_PDH).util == 99.0
    nv.read_exc = RuntimeError("driver reset")
    utils = [_tick(t, clock, FURMARK_PDH).util for _ in range(constants.gpu.VENDOR_FAIL_AFTER)]
    assert utils == [99.0] * (constants.gpu.VENDOR_FAIL_AFTER - 1) + [34.0]


# --- the Optimus rule, now for NVML too --------------------------------------------------------------

def _fake_pynvml(util=99, temp=63, power_mw=88000, total=8188 * 2 ** 20, pci_dev=(RTX_DEV << 16) | 0x10DE,
                 subsys=RTX_SUB):
    calls = {"init": 0, "shutdown": 0, "util": 0}

    class NVMLError(Exception):
        def __init__(self, value=999):
            super().__init__(value)
            self.value = value

    class NVMLError_LibraryNotFound(NVMLError):
        pass

    def init():
        calls["init"] += 1

    def shutdown():
        calls["shutdown"] += 1

    def util_rates(h):
        calls["util"] += 1
        return types.SimpleNamespace(gpu=util)

    nv = types.SimpleNamespace(
        NVMLError=NVMLError, NVMLError_LibraryNotFound=NVMLError_LibraryNotFound,
        NVML_ERROR_NOT_SUPPORTED=3, NVML_ERROR_LIBRARY_NOT_FOUND=12, NVML_TEMPERATURE_GPU=0,
        nvmlInit=init, nvmlShutdown=shutdown, nvmlDeviceGetCount=lambda: 1,
        nvmlDeviceGetHandleByIndex=lambda i: f"h{i}",
        nvmlDeviceGetPciInfo=lambda h: types.SimpleNamespace(pciDeviceId=pci_dev, pciSubSystemId=subsys),
        nvmlDeviceGetName=lambda h: b"NVIDIA GeForce RTX 4060 Laptop GPU",
        nvmlDeviceGetUtilizationRates=util_rates,
        nvmlDeviceGetTemperatureV=lambda h, s: temp,
        nvmlDeviceGetPowerUsage=lambda h: power_mw,
        nvmlDeviceGetMemoryInfo=lambda h: types.SimpleNamespace(total=total))
    return nv, calls


def _hybrid_with_nvml(monkeypatch, clock):
    t = _thread([UHDd, RTXd, BRD], True, monkeypatch)
    nv, calls = _fake_pynvml()
    _with_vendor(t, clock, nvidia=nvidia.NvmlProvider(nvml=nv))
    return t, calls


def test_hybrid_nvml_is_never_initialised_while_the_dgpu_sleeps(q_app, monkeypatch, clock):
    t, calls = _hybrid_with_nvml(monkeypatch, clock)
    for _ in range(120):
        r = _tick(t, clock, IGPU_BUSY)
    assert calls == {"init": 0, "shutdown": 0, "util": 0}
    assert (r.temp, r.power) == (None, None)
    assert t._run_child.call_count == 0


def test_hybrid_nvml_opens_with_the_dgpu_awake_stays_open_and_shuts_down_when_the_gate_closes(
        q_app, monkeypatch, clock):
    t, calls = _hybrid_with_nvml(monkeypatch, clock)
    busy = [_tick(t, clock, DGPU_BUSY) for _ in range(60)]
    assert calls["init"] == 1 and calls["shutdown"] == 0   # open the whole busy minute, no flapping
    assert busy[-1].util == 99.0 and busy[-1].util_source == "nvidia" and busy[-1].temp == 63.0
    # The probe gap: some ticks make no call, so the gate keeps seeing clean samples of its own.
    assert 40 <= calls["util"] < 59
    reads_at_idle = calls["util"]
    idle = []
    for _ in range(40):
        idle.append(_tick(t, clock, IGPU_BUSY))
        if not t._vendor_nv_ok and calls["shutdown"] == 0:
            # The very poll the gate closes on: NVML is still open (it shuts down on the next tick) and
            # its last reading is fresh - but asleep means "-" and PDH, never a held NVML reading.
            assert (idle[-1].temp, idle[-1].util_source) == (None, "pdh")
    assert calls["shutdown"] == 1 and calls["init"] == 1
    assert calls["util"] - reads_at_idle <= constants.gpu.HYBRID_DGPU_AWAKE_HOLD_SEC + 1
    assert (idle[-1].util, idle[-1].util_source, idle[-1].temp) == (25.0, "pdh", None)
    assert t._run_child.call_count == 0                     # NVML replaced nvidia-smi throughout


def test_hybrid_our_own_nvml_calls_never_keep_the_gate_open(q_app, monkeypatch, clock):
    """If an NVML call itself showed up as engine activity on the dGPU, the gate must still close: a
    sample whose window holds one of our calls is never counted (the 2.2.1 nvidia-smi rule)."""
    t, calls = _hybrid_with_nvml(monkeypatch, clock)
    for _ in range(3):
        _tick(t, clock, DGPU_BUSY)
    assert calls["init"] == 1
    worker = t._vendor_gpu._workers["nvidia"]
    for _ in range(60):
        # Activity only in windows that hold an NVML call (the call made at this tick's start).
        echo = worker.last_end is not None and worker.last_end >= t._gpu_collect_at
        _tick(t, clock, DGPU_BUSY if echo else IGPU_BUSY)
    assert calls["shutdown"] == 1


def test_vendor_libraries_off_without_gpu_monitoring(q_app, monkeypatch, clock):
    t = _thread([RTXd, BRD], False, monkeypatch)
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=99.0)})
    _with_vendor(t, clock, nvidia=nv)
    _tick(t, clock, FURMARK_PDH)
    assert nv.opens == 1
    t._gpu_util_wanted = False   # VRAM alone: no vendor library
    from unittest.mock import patch
    with patch("win32pdh.CollectQueryData"), patch("win32pdh.GetFormattedCounterArray", return_value={}):
        t._poll_gpu_hybrid(include_temp=False, include_power=False, memory_only=True)
    assert nv.closes == 1 and not t._vendor_gpu.has("nvidia")


def test_a_query_rebuild_reopens_the_vendor_libraries(q_app, monkeypatch, clock):
    """Resume / a GPU change / an Apply rebuild the PDH query: the vendor libraries close with it and
    reopen on the next poll, never keeping handles from before a sleep."""
    t = _thread([RTXd, BRD], False, monkeypatch)
    nv = FakeProvider("nvidia", [NV_DEVICE], {0: Sample(util=99.0)})
    _with_vendor(t, clock, nvidia=nv)
    _tick(t, clock, FURMARK_PDH)
    t._cleanup_gpu_query()
    assert nv.closes == 1
    t._gpu_query, t._gpu_util_counter, t._gpu_vram_counter, t._gpu_shared_counter = 123, 1, 2, 3
    assert _tick(t, clock, FURMARK_PDH).util == 99.0 and nv.opens == 2


def test_hybrid_amd_or_intel_dgpu_library_is_not_started(q_app, monkeypatch, clock):
    radeon = RTXd._replace(name="AMD Radeon RX 7600S", vendor_id=0x1002, outputs=0)
    apu = UHDd._replace(name="AMD Radeon(TM) Graphics", vendor_id=0x1002, outputs=1,
                        dedicated_video_bytes=512 * 2 ** 20)
    t = _thread([apu, radeon, BRD], True, monkeypatch)
    assert t._vendor_blocked([apu, radeon]) == ("amd",)
    t = _thread([apu, radeon, BRD], False, monkeypatch)   # a desktop: started
    assert t._vendor_blocked([apu, radeon]) == ()


def test_hags_state_is_read_once_and_kept(monkeypatch):
    fake = types.SimpleNamespace(HKEY_LOCAL_MACHINE=1, KEY_READ=1)

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    fake.OpenKey = lambda *a: Key()
    fake.QueryValueEx = lambda key, name: (2, 4) if name == "HwSchMode" else (_ for _ in ()).throw(OSError())
    monkeypatch.setitem(__import__("sys").modules, "winreg", fake)
    assert base.hags_mode() == 2
    fake.QueryValueEx = lambda key, name: (_ for _ in ()).throw(FileNotFoundError())
    assert base.hags_mode() is None


# --- NVML provider (nvidia-ml-py) -------------------------------------------------------------------

def test_nvml_provider_reads_util_temp_power_total():
    nv, calls = _fake_pynvml(util=97, temp=70, power_mw=150500)
    p = nvidia.NvmlProvider(nvml=nv)
    assert p.open() == [NV_DEVICE._replace(name="NVIDIA GeForce RTX 4060 Laptop GPU")]
    assert p.read() == {0: Sample(util=97.0, temp=70.0, power=150.5, vram_total_mib=8188.0)}
    p.close()
    assert calls["shutdown"] == 1


def test_nvml_provider_unsupported_fields_are_none_and_old_drivers_use_the_old_call():
    nv, _ = _fake_pynvml()

    def no_util(h):
        raise nv.NVMLError(nv.NVML_ERROR_NOT_SUPPORTED)

    def no_v(h, s):
        raise nv.NVMLError(13)   # function not found in an older nvml.dll
    nv.nvmlDeviceGetUtilizationRates = no_util
    nv.nvmlDeviceGetTemperatureV = no_v
    nv.nvmlDeviceGetTemperature = lambda h, s: 58
    nv.nvmlDeviceGetPowerUsage = lambda h: (_ for _ in ()).throw(nv.NVMLError(nv.NVML_ERROR_NOT_SUPPORTED))
    p = nvidia.NvmlProvider(nvml=nv)
    p.open()
    assert p.read()[0] == Sample(util=None, temp=58.0, power=None, vram_total_mib=8188.0)


def test_nvml_provider_lost_gpu_raises_and_missing_dll_is_permanent():
    nv, _ = _fake_pynvml()
    nv.nvmlDeviceGetUtilizationRates = lambda h: (_ for _ in ()).throw(nv.NVMLError(15))   # GPU is lost
    p = nvidia.NvmlProvider(nvml=nv)
    p.open()
    with pytest.raises(nv.NVMLError):
        p.read()
    nv.nvmlInit = lambda: (_ for _ in ()).throw(nv.NVMLError_LibraryNotFound(12))
    with pytest.raises(ProviderUnavailable) as e:
        nvidia.NvmlProvider(nvml=nv).open()
    assert e.value.permanent


# --- Intel provider (pyzes) -------------------------------------------------------------------------

class _ZeCore(ctypes.Structure):
    _fields_ = [("vendorId", ctypes.c_uint32), ("deviceId", ctypes.c_uint32), ("name", ctypes.c_char * 64)]


def _fake_zes(engine_types=(0, 1, 2), temps=False, power_domain=5):
    """Level Zero Sysman at the pyzes boundary: one device; counters advanced by the test."""
    C = ctypes

    class DevProps(C.Structure):
        _fields_ = [("stype", C.c_int32), ("core", _ZeCore)]

    class EngProps(C.Structure):
        _fields_ = [("stype", C.c_int32), ("type", C.c_int32), ("onSubdevice", C.c_uint8)]

    class Stats(C.Structure):
        _fields_ = [("activeTime", C.c_uint64), ("timestamp", C.c_uint64)]

    class PwrProps(C.Structure):
        _fields_ = [("stype", C.c_int32), ("pNext", C.c_void_p), ("onSubdevice", C.c_uint8)]

    class PwrExt(C.Structure):
        _fields_ = [("stype", C.c_int32), ("pNext", C.c_void_p), ("domain", C.c_int32)]

    class Energy(C.Structure):
        _fields_ = [("energy", C.c_uint64), ("timestamp", C.c_uint64)]

    class TempProps(C.Structure):
        _fields_ = [("stype", C.c_int32), ("type", C.c_int32), ("onSubdevice", C.c_uint8)]

    state = {"engines": {i: (0, 0) for i in range(len(engine_types))}, "energy": (0, 0), "temp": 71.0}

    def enum(count, handles):
        def fn(*args):   # (pCount, phHandles) or (hParent, pCount, phHandles)
            pn, arr = args[-2], args[-1]
            pn._obj.value = count
            if arr is not None:
                for i in range(count):
                    arr[i] = handles + i
            return 0
        return fn

    def get_engine_props(h, pp):
        pp._obj.type = engine_types[h - 100]
        return 0

    def get_activity(h, ps):
        ps._obj.activeTime, ps._obj.timestamp = state["engines"][h - 100]
        return 0

    def get_energy(h, pe):
        pe._obj.energy, pe._obj.timestamp = state["energy"]
        return 0

    def dev_props(h, pp):
        pp._obj.core.vendorId, pp._obj.core.deviceId, pp._obj.core.name = 0x8086, UHD_DEV, b"Intel(R) Graphics"
        return 0

    def get_power_props(h, pp):
        PwrExt.from_address(pp._obj.pNext).domain = power_domain
        return 0

    def get_temp_props(h, pp):
        pp._obj.type = 1
        return 0

    def get_temp(h, pv):
        pv._obj.value = state["temp"]
        return 0

    z = types.SimpleNamespace(
        zes_driver_handle_t=C.c_void_p, zes_device_handle_t=C.c_void_p, zes_engine_handle_t=C.c_void_p,
        zes_pwr_handle_t=C.c_void_p, zes_temp_handle_t=C.c_void_p,
        zes_device_properties_t=DevProps, zes_engine_properties_t=EngProps, zes_engine_stats_t=Stats,
        zes_power_properties_t=PwrProps, zes_power_energy_counter_t=Energy, zes_temp_properties_t=TempProps,
        ZES_STRUCTURE_TYPE_DEVICE_PROPERTIES=1, ZES_STRUCTURE_TYPE_ENGINE_PROPERTIES=5,
        ZES_STRUCTURE_TYPE_POWER_PROPERTIES=0xD, ZES_STRUCTURE_TYPE_TEMP_PROPERTIES=0x14,
        ZES_ENGINE_GROUP_ALL=0, ZES_ENGINE_GROUP_COMPUTE_ALL=1, ZES_ENGINE_GROUP_MEDIA_ALL=2,
        ZES_ENGINE_GROUP_COPY_ALL=3, ZES_ENGINE_GROUP_RENDER_ALL=12, ZES_ENGINE_GROUP_3D_ALL=13,
        ZES_ENGINE_GROUP_3D_RENDER_COMPUTE_ALL=11, ZES_TEMP_SENSORS_GPU=1,
        zesInit=lambda f: 0, zesDriverGet=enum(1, 10), zesDeviceGet=enum(1, 50),
        zesDeviceGetProperties=dev_props,
        zesDeviceEnumEngineGroups=enum(len(engine_types), 100), zesEngineGetProperties=get_engine_props,
        zesEngineGetActivity=get_activity,
        zesDeviceEnumPowerDomains=enum(1, 200), zesPowerGetProperties=get_power_props, zes_power_ext_properties_t=PwrExt,
        ZES_STRUCTURE_TYPE_POWER_EXT_PROPERTIES=0x28, ZES_POWER_DOMAIN_CARD=1, ZES_POWER_DOMAIN_PACKAGE=2,
        ZES_POWER_DOMAIN_GPU=5,
        zesPowerGetEnergyCounter=get_energy,
        zesDeviceEnumTemperatureSensors=enum(1 if temps else 0, 300), zesTemperatureGetProperties=get_temp_props,
        zesTemperatureGetState=get_temp)
    return z, state


def test_intel_provider_engine_activity_and_energy_counter_deltas():
    z, state = _fake_zes()
    p = intel.ZesProvider(zes=z)
    assert p.open() == [IG_DEVICE._replace(name="Intel(R) Graphics")]
    assert p.read() == {0: Sample()}                  # first read: no delta yet
    # 1 s later: ALL group busy 0.5 s (50 %), compute 90 % - ALL wins (it is what Intel's tools show);
    # 4.4 J in 1 s on the GPU power domain = 4.4 W.
    state["engines"] = {0: (500_000, 1_000_000), 1: (900_000, 1_000_000), 2: (0, 1_000_000)}
    state["energy"] = (4_400_000, 1_000_000)
    assert p.read() == {0: Sample(util=50.0, temp=None, power=4.4)}
    # A counter that went backwards (reset) is not a reading.
    state["engines"] = {0: (100, 2_000_000), 1: (100, 2_000_000), 2: (0, 2_000_000)}
    assert p.read()[0].util is None


def test_intel_provider_without_an_all_group_takes_the_busiest_and_reads_an_arc_temperature():
    z, state = _fake_zes(engine_types=(1, 2), temps=True)
    p = intel.ZesProvider(zes=z)
    p.open()
    p.read()
    state["engines"] = {0: (300_000, 1_000_000), 1: (700_000, 1_000_000)}
    assert p.read()[0] == Sample(util=70.0, temp=71.0, power=None)


def test_intel_igpu_package_power_domain_is_not_the_gpus_power():
    """Measured on the UHD 770: Level Zero's only power domain there is PACKAGE (the CPU package, 26-45 W
    under load) - never shown as GPU power; the iGPU keeps RAPL PP1."""
    z, state = _fake_zes(power_domain=2)
    p = intel.ZesProvider(zes=z)
    p.open()
    p.read()
    state["engines"] = {0: (500_000, 1_000_000), 1: (0, 1_000_000), 2: (0, 1_000_000)}
    state["energy"] = (35_000_000, 1_000_000)
    assert p.read()[0] == Sample(util=50.0, temp=None, power=None)


def test_intel_provider_without_the_loader_is_permanently_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(intel, "_loader_path", lambda: str(tmp_path / "ze_loader.dll"))
    with pytest.raises(ProviderUnavailable) as e:
        intel.ZesProvider().open()
    assert e.value.permanent


# --- AMD provider (ADL PMLog ctypes layer) ------------------------------------------------------------

def test_adl_structs_match_the_sdk_header_sizes():
    # adl_structures.h on Windows: AdapterInfo 1572 bytes, ADLPMLogDataOutput 4 + 256 * 8.
    assert ctypes.sizeof(amd_adl.AdapterInfo) == 1572
    assert ctypes.sizeof(amd_adl.ADLPMLogDataOutput) == 2052
    assert amd_adl.AdapterInfo.strPNPString.offset == 1312 and amd_adl.AdapterInfo.iOSDisplayIndex.offset == 1568


def _fake_adl(od_versions=(8, 7), sensors=None, query_rc=0, create_rc=0, missing=()):
    """atiadlxx.dll: a Radeon dGPU listed twice (two outputs, bus 3) and an APU (bus 7)."""
    sensors = sensors or {19: 97, 8: 65, 27: 80, 23: 180}
    calls = {"destroy": 0, "query": []}
    entries = [  # (adapter index, bus, vendor id, pnp)
        (0, 3, 0x1002, b"PCI\\VEN_1002&DEV_73BF&SUBSYS_0E3A1002&REV_C1"),
        (1, 3, 0x1002, b"PCI\\VEN_1002&DEV_73BF&SUBSYS_0E3A1002&REV_C1"),
        (2, 7, 1002, b"PCI\\VEN_1002&DEV_164E&SUBSYS_88771043&REV_C1"),
    ]

    def create(cb, connected, pctx):
        pctx._obj.value = 0x1234 if create_rc == 0 else None
        return create_rc

    def count(ctx, pn):
        pn._obj.value = len(entries)
        return 0

    def info(ctx, arr, size):
        assert size == ctypes.sizeof(amd_adl.AdapterInfo) * len(entries)
        for a, (idx, bus, ven, pnp) in zip(arr, entries):
            a.iAdapterIndex, a.iBusNumber, a.iVendorID, a.strPNPString = idx, bus, ven, pnp
            a.strAdapterName = b"AMD Radeon RX 6900 XT" if bus == 3 else b"AMD Radeon(TM) Graphics"
        return 0

    def caps(ctx, idx, ps, pe, pv):
        pv._obj.value = od_versions[0] if idx in (0, 1) else od_versions[1]
        return 0

    def query(ctx, idx, pdata):
        calls["query"].append(idx)
        for k, v in sensors.items():
            pdata._obj.sensors[k].supported, pdata._obj.sensors[k].value = 1, v
        return query_rc

    def destroy(ctx):
        calls["destroy"] += 1
        return 0

    fns = {"ADL2_Main_Control_Create": create, "ADL2_Adapter_NumberOfAdapters_Get": count,
           "ADL2_Adapter_AdapterInfo_Get": info, "ADL2_Overdrive_Caps": caps,
           "ADL2_New_QueryPMLogData_Get": query, "ADL2_Main_Control_Destroy": destroy}
    dll = types.SimpleNamespace(**{k: v for k, v in fns.items() if k not in missing})
    return dll, calls


def test_adl_lists_each_gpu_once_skips_pre_overdrive8_and_parses_pmlog():
    dll, calls = _fake_adl()
    p = amd_adl.AdlProvider(loader=lambda: dll)
    devices = p.open()
    assert devices == [DeviceInfo(0x1002, 0x73BF, 0x0E3A1002, "AMD Radeon RX 6900 XT")]   # APU: OD 7
    assert p.read() == {0: Sample(util=97.0, temp=65.0, power=180.0)}
    assert calls["query"] == [0]
    p.close()
    assert calls["destroy"] == 1


def test_adl_pmlog_unsupported_sensors_are_none_and_edge_falls_back_to_hotspot():
    dll, _ = _fake_adl(od_versions=(8, 8), sensors={19: 12, 27: 77})
    p = amd_adl.AdlProvider(loader=lambda: dll)
    assert [d.device_id for d in p.open()] == [0x73BF, 0x164E]   # decimal 1002 vendor id still AMD
    assert p.read() == {0: Sample(util=12.0, temp=77.0, power=None), 1: Sample(util=12.0, temp=77.0, power=None)}


@pytest.mark.parametrize("kwargs", [dict(create_rc=-1), dict(od_versions=(7, 7)),
                                    dict(missing=("ADL2_New_QueryPMLogData_Get",))],
                         ids=["no_adl_context", "no_overdrive8", "old_dll"])
def test_adl_fails_cleanly_as_unavailable(kwargs):
    dll, _ = _fake_adl(**kwargs)
    with pytest.raises(ProviderUnavailable):
        amd_adl.AdlProvider(loader=lambda: dll).open()


def test_adl_query_failing_on_every_gpu_is_a_failed_read():
    dll, _ = _fake_adl(query_rc=-1)
    p = amd_adl.AdlProvider(loader=lambda: dll)
    p.open()
    with pytest.raises(RuntimeError):
        p.read()


def test_adl_pnp_parsing():
    assert amd_adl.parse_pnp("PCI\\VEN_1002&DEV_73BF&SUBSYS_0E3A1002&REV_C1") == (0x73BF, 0x0E3A1002)
    assert amd_adl.parse_pnp("") == (0, 0)


def test_the_suite_never_loads_a_real_vendor_library():
    assert reader.PROVIDER_FACTORIES == {}   # conftest's guard is in place


def test_lhm_gpu_core_load_is_parsed_and_no_other_load_counts():
    from netspeedtray.core.lhm_http import parse_snapshot

    def sensor(text, sid, typ, value):
        return {"Text": text, "SensorId": sid, "Type": typ, "Value": value}

    tree = {"Text": "Sensor", "Children": [
        {"Text": "NVIDIA GeForce RTX 3070 Laptop GPU", "HardwareId": "/gpu-nvidia/0", "Children": [
            sensor("GPU Core", "/gpu-nvidia/0/temperature/0", "Temperature", "71,0 °C"),
            sensor("GPU Memory", "/gpu-nvidia/0/load/1", "Load", "40,0 %"),
            sensor("GPU Core", "/gpu-nvidia/0/load/0", "Load", "99,0 %")]},
        {"Text": "Intel(R) UHD Graphics", "HardwareId": "/gpu-intel-integrated/0", "Children": [
            sensor("GPU Power", "/gpu-intel-integrated/0/power/0", "Power", "3,0 W"),
            sensor("D3D 3D", "/gpu-intel-integrated/0/load/0", "Load", "35,0 %")]}]}
    nv, ig = parse_snapshot(tree).gpus
    assert (nv.load, ig.load) == (99.0, None)   # Intel's D3D loads are PDH's own counters
