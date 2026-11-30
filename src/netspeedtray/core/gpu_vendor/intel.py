"""
Intel discrete GPUs (Arc) through Level Zero Sysman, via Intel's official binding ``pyzes`` (MIT, pure Python).

Used only when DXGI lists a discrete Intel GPU (StatsMonitorThread._vendor_library_adapters, owner
decision 2026-11-30): an integrated one reads within ~1 point of this counter through PDH, and Level Zero
costs ~+10 MiB USS. Beside an Arc, the iGPU Level Zero also lists is never matched (PDH).

Utilization = engine activity: the busy share of each engine group between two reads
(Delta activeTime / Delta timestamp). The ALL group ("any engine busy") is what Intel's control library
reports as global activity - measured equal to IGCL in every sample and to PDH within ~1 point on a UHD
770 (Docs research c8-library-evaluation). Without an ALL group, the busiest group.
Power = the GPU (or Arc card) power domain's Delta energy / Delta time - never the PACKAGE
domain, which on an iGPU is the whole CPU package. Temperature = a GPU sensor when the
device has one (Arc); an iGPU has none in any Intel API, so it stays "-" as today.

pyzes loads ze_loader.dll AT IMPORT. Its search order: its own package folder (inside our signed bundle -
we ship no ze_loader.dll there), System32, the Intel driver's DriverStore folders, and last the bare DLL
name. It is imported only when an Intel adapter exists and System32\\ze_loader.dll is there, so the
System32 copy is always found before that bare-name fallback. Calls can block 0.1-0.4 s while the
iGPU idles (driver telemetry wait) - the reader runs them on a worker, never on the monitor tick.
"""
from __future__ import annotations

import ctypes
import os
from typing import Any, Dict, List, Optional, Tuple

from netspeedtray import constants
from netspeedtray.core.gpu_vendor.base import (
    SOURCE_INTEL, DeviceInfo, ProviderUnavailable, Sample, clamp_pct, finite)

_ALL_GROUPS = ("ZES_ENGINE_GROUP_ALL",)
# The aggregate groups (one per engine kind). Used only when the device has no ALL group.
_AGGREGATE_GROUPS = ("ZES_ENGINE_GROUP_ALL", "ZES_ENGINE_GROUP_COMPUTE_ALL", "ZES_ENGINE_GROUP_MEDIA_ALL",
                     "ZES_ENGINE_GROUP_COPY_ALL", "ZES_ENGINE_GROUP_RENDER_ALL", "ZES_ENGINE_GROUP_3D_ALL",
                     "ZES_ENGINE_GROUP_3D_RENDER_COMPUTE_ALL")


def _loader_path() -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "ze_loader.dll")


class _Device:
    def __init__(self, handle: Any) -> None:
        self.handle = handle
        self.engines: List[Tuple[Any, bool]] = []     # (engine handle, is the ALL group)
        self.power: Optional[Any] = None
        self.temp: Optional[Any] = None
        self.prev_engine: Dict[int, Tuple[int, int]] = {}
        self.prev_energy: Optional[Tuple[int, int]] = None


class ZesProvider:
    source = SOURCE_INTEL
    vendor_ids = frozenset({constants.gpu.VENDOR_INTEL})

    def __init__(self, zes: Any = None) -> None:
        self._z = zes           # injected in tests; else pyzes, imported on first open
        self._devices: List[_Device] = []

    def _lib(self) -> Any:
        if self._z is None:
            if not os.path.isfile(_loader_path()):
                raise ProviderUnavailable("no ze_loader.dll in System32", permanent=True)
            try:
                import pyzes   # loads ze_loader.dll now
            except Exception as e:
                raise ProviderUnavailable(f"pyzes unavailable: {e}", permanent=True)
            self._z = pyzes
        return self._z

    def open(self) -> List[DeviceInfo]:
        z = self._lib()
        C = ctypes
        rc = z.zesInit(0)
        if rc != 0:
            raise ProviderUnavailable(f"zesInit: 0x{rc & 0xFFFFFFFF:08X}")
        n = C.c_uint32(0)
        if z.zesDriverGet(C.byref(n), None) != 0 or not n.value:
            raise ProviderUnavailable("no Level Zero driver", permanent=True)
        drivers = (z.zes_driver_handle_t * n.value)()
        z.zesDriverGet(C.byref(n), drivers)
        self._devices = []
        infos: List[DeviceInfo] = []
        for drv in drivers:
            nd = C.c_uint32(0)
            if z.zesDeviceGet(drv, C.byref(nd), None) != 0 or not nd.value:
                continue
            handles = (z.zes_device_handle_t * nd.value)()
            z.zesDeviceGet(drv, C.byref(nd), handles)
            for h in handles:
                props = z.zes_device_properties_t()
                props.stype = z.ZES_STRUCTURE_TYPE_DEVICE_PROPERTIES
                if z.zesDeviceGetProperties(h, C.byref(props)) != 0:
                    continue
                # GPUs only: Level Zero also lists a Core Ultra's NPU (ZE_DEVICE_TYPE_VPU), same maker.
                if (int(props.core.vendorId) != constants.gpu.VENDOR_INTEL
                        or int(props.core.type) != getattr(z, "ZE_DEVICE_TYPE_GPU", 1)):
                    continue
                dev = _Device(h)
                self._enum_engines(dev)
                self._enum_power(dev)
                self._enum_temp(dev)
                name = props.core.name
                name = name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name)
                self._devices.append(dev)
                infos.append(DeviceInfo(constants.gpu.VENDOR_INTEL, int(props.core.deviceId) & 0xFFFF, 0, name))
        if not self._devices:
            raise ProviderUnavailable("Level Zero lists no Intel GPU", permanent=True)
        return infos

    def read(self) -> Dict[int, Sample]:
        out: Dict[int, Sample] = {}
        failures = 0
        for i, dev in enumerate(self._devices):
            util, ok = self._util(dev)
            failures += 0 if ok else 1
            out[i] = Sample(util=util, temp=self._temperature(dev), power=self._power(dev))
        if self._devices and failures == len(self._devices):
            raise RuntimeError("zesEngineGetActivity failed on every device")
        return out

    def close(self) -> None:
        # Sysman has no shutdown call; dropping the handles is all there is.
        self._devices = []

    # --- discovery -------------------------------------------------------------------------------

    def _enum(self, fn_name: str, handle_type: Any, dev: Any) -> list:
        z, C = self._z, ctypes
        n = C.c_uint32(0)
        fn = getattr(z, fn_name)
        if fn(dev, C.byref(n), None) != 0 or not n.value:
            return []
        arr = (handle_type * n.value)()
        if fn(dev, C.byref(n), arr) != 0:
            return []
        return list(arr)[: n.value]

    def _enum_engines(self, dev: _Device) -> None:
        z, C = self._z, ctypes
        all_t = getattr(z, "ZES_ENGINE_GROUP_ALL", 0)
        aggregate = {getattr(z, g) for g in _AGGREGATE_GROUPS if hasattr(z, g)}
        for h in self._enum("zesDeviceEnumEngineGroups", z.zes_engine_handle_t, dev.handle):
            p = z.zes_engine_properties_t()
            p.stype = z.ZES_STRUCTURE_TYPE_ENGINE_PROPERTIES
            if z.zesEngineGetProperties(h, C.byref(p)) != 0 or p.onSubdevice:
                continue
            if int(p.type) in aggregate:
                dev.engines.append((h, int(p.type) == all_t))
        if any(is_all for _, is_all in dev.engines):
            dev.engines = [(h, True) for h, is_all in dev.engines if is_all]

    def _enum_power(self, dev: _Device) -> None:
        """The GPU's own power domain: GPU, else CARD (a discrete Arc's whole board) - never PACKAGE.
        Measured on a UHD 770 (2026-11-30): its ONLY domain is PACKAGE, default limit 65 W = the CPU's
        PL1 - the whole CPU package (26-45 W under load), not the iGPU. An iGPU therefore keeps today's
        RAPL PP1 reading; a domain whose kind cannot be read is not used either."""
        z, C = self._z, ctypes
        wanted = [getattr(z, "ZES_POWER_DOMAIN_GPU", 5), getattr(z, "ZES_POWER_DOMAIN_CARD", 1)]
        found = {}
        for h in self._enum("zesDeviceEnumPowerDomains", z.zes_pwr_handle_t, dev.handle):
            ext = z.zes_power_ext_properties_t()
            ext.stype = z.ZES_STRUCTURE_TYPE_POWER_EXT_PROPERTIES
            ext.domain = -1
            p = z.zes_power_properties_t()
            p.stype = z.ZES_STRUCTURE_TYPE_POWER_PROPERTIES
            p.pNext = C.cast(C.pointer(ext), C.c_void_p)
            if z.zesPowerGetProperties(h, C.byref(p)) == 0 and not p.onSubdevice:
                found.setdefault(int(ext.domain), h)
        dev.power = next((found[d] for d in wanted if d in found), None)

    def _enum_temp(self, dev: _Device) -> None:
        z, C = self._z, ctypes
        gpu_t = getattr(z, "ZES_TEMP_SENSORS_GPU", 1)
        for h in self._enum("zesDeviceEnumTemperatureSensors", z.zes_temp_handle_t, dev.handle):
            p = z.zes_temp_properties_t()
            p.stype = z.ZES_STRUCTURE_TYPE_TEMP_PROPERTIES
            if z.zesTemperatureGetProperties(h, C.byref(p)) == 0 and int(p.type) == gpu_t and not p.onSubdevice:
                dev.temp = h
                return

    # --- readings --------------------------------------------------------------------------------

    def _util(self, dev: _Device) -> Tuple[Optional[float], bool]:
        """(busiest group's activity %, any group read). None on the first read (no delta yet)."""
        z, C = self._z, ctypes
        best: Optional[float] = None
        read_any = not dev.engines
        for k, (h, _all) in enumerate(dev.engines):
            s = z.zes_engine_stats_t()
            if z.zesEngineGetActivity(h, C.byref(s)) != 0:
                continue
            read_any = True
            cur = (int(s.activeTime), int(s.timestamp))
            prev, dev.prev_engine[k] = dev.prev_engine.get(k), cur
            if prev is None or cur[1] <= prev[1] or cur[0] < prev[0]:
                continue   # first read, a timestamp that did not move, or a counter reset
            pct = clamp_pct(100.0 * (cur[0] - prev[0]) / (cur[1] - prev[1]))
            if pct is not None and (best is None or pct > best):
                best = pct
        return best, read_any

    def _power(self, dev: _Device) -> Optional[float]:
        if dev.power is None:
            return None
        z, C = self._z, ctypes
        e = z.zes_power_energy_counter_t()
        if z.zesPowerGetEnergyCounter(dev.power, C.byref(e)) != 0:
            return None
        cur = (int(e.energy), int(e.timestamp))   # microjoules, microseconds
        prev, dev.prev_energy = dev.prev_energy, cur
        if prev is None or cur[1] <= prev[1] or cur[0] < prev[0]:
            return None
        return finite((cur[0] - prev[0]) / (cur[1] - prev[1]), 0.0, 1000.0)   # uJ/us = W

    def _temperature(self, dev: _Device) -> Optional[float]:
        if dev.temp is None:
            return None
        z, C = self._z, ctypes
        v = C.c_double()
        if z.zesTemperatureGetState(dev.temp, C.byref(v)) != 0:
            return None
        return finite(v.value, 0.0, 150.0)
