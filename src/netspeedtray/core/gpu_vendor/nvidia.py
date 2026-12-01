"""
NVIDIA through NVML, via NVIDIA's official binding ``nvidia-ml-py`` (module ``pynvml``, BSD-3-Clause).

``nvmlDeviceGetUtilizationRates().gpu`` is the number nvidia-smi, the NVIDIA app and HWiNFO's "GPU Core
Load" show (#638: Task Manager read ~34 % / 16 % under FurMark while these read 99-100 %). Temperature
and power come from the same library, so the nvidia-smi subprocess is no longer started while NVML works.

pynvml loads nvml.dll only by absolute path (System32 for DCH drivers, then NVSMI), lazily inside
``nvmlInit`` - never by bare name. It is imported here only when an NVIDIA adapter exists.

Optimus: the caller (StatsMonitorThread) initialises NVML only while the 2.2.1 gate says the dGPU is
awake, and closes it (``nvmlShutdown``) when the gate closes - see VendorGpuReader policies.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from netspeedtray import constants
from netspeedtray.core.gpu_vendor.base import (
    SOURCE_NVIDIA, DeviceInfo, ProviderUnavailable, Sample, clamp_pct, finite)

_MIB = 1024.0 * 1024.0


class NvmlProvider:
    source = SOURCE_NVIDIA
    vendor_ids = frozenset({constants.gpu.VENDOR_NVIDIA})

    def __init__(self, nvml: Any = None) -> None:
        self._nvml = nvml            # injected in tests; else pynvml, imported on first open
        self._handles: List[Any] = []
        self._totals: Dict[int, Optional[float]] = {}
        self._open = False

    def _lib(self) -> Any:
        if self._nvml is None:
            try:
                import pynvml   # nvidia-ml-py
            except Exception as e:   # pragma: no cover - the package is bundled
                raise ProviderUnavailable(f"nvidia-ml-py unavailable: {e}", permanent=True)
            self._nvml = pynvml
        return self._nvml

    def open(self) -> List[DeviceInfo]:
        nv = self._lib()
        try:
            nv.nvmlInit()
        except nv.NVMLError as e:
            missing = isinstance(e, getattr(nv, "NVMLError_LibraryNotFound", ())) or \
                getattr(e, "value", None) == getattr(nv, "NVML_ERROR_LIBRARY_NOT_FOUND", -1)
            raise ProviderUnavailable(f"nvmlInit: {e}", permanent=bool(missing))
        self._open = True
        try:
            devices = []
            self._handles = []
            self._totals = {}
            for i in range(int(nv.nvmlDeviceGetCount())):
                h = nv.nvmlDeviceGetHandleByIndex(i)
                pci = nv.nvmlDeviceGetPciInfo(h)
                try:
                    name = nv.nvmlDeviceGetName(h)
                    name = name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name)
                except nv.NVMLError:
                    name = ""
                self._handles.append(h)
                devices.append(DeviceInfo(constants.gpu.VENDOR_NVIDIA, (int(pci.pciDeviceId) >> 16) & 0xFFFF,
                                          int(pci.pciSubSystemId) & 0xFFFFFFFF, name))
            return devices
        except nv.NVMLError as e:
            self.close()
            raise ProviderUnavailable(f"NVML device list: {e}")

    def read(self) -> Dict[int, Sample]:
        nv = self._nvml
        out: Dict[int, Sample] = {}
        for i, h in enumerate(self._handles):
            # Utilization is the reason this library is here: a failure other than "not supported"
            # counts against the provider (a lost GPU, a driver reset).
            try:
                util = clamp_pct(nv.nvmlDeviceGetUtilizationRates(h).gpu)
            except nv.NVMLError as e:
                if not self._not_supported(e):
                    raise
                util = None
            temp = self._optional(lambda: self._temperature(h))
            power = self._optional(lambda: nv.nvmlDeviceGetPowerUsage(h) / 1000.0)   # mW -> W
            if i not in self._totals:   # a card property: asked once per open
                self._totals[i] = self._optional(lambda: nv.nvmlDeviceGetMemoryInfo(h).total / _MIB)
            out[i] = Sample(util=util, temp=finite(temp, 0.0, 150.0), power=finite(power, 0.0, 1000.0),
                            vram_total_mib=finite(self._totals[i], 0.0, float("inf")))
        return out

    def close(self) -> None:
        if self._open:
            self._open = False
            self._handles = []
            try:
                self._nvml.nvmlShutdown()
            except Exception:
                pass

    # --- helpers ---------------------------------------------------------------------------------

    def _temperature(self, h: Any) -> float:
        nv = self._nvml
        sensor = getattr(nv, "NVML_TEMPERATURE_GPU", 0)
        try:
            return nv.nvmlDeviceGetTemperatureV(h, sensor)
        except (nv.NVMLError, AttributeError):
            # Drivers before nvmlDeviceGetTemperatureV: the older call (deprecated, still present).
            return nv.nvmlDeviceGetTemperature(h, sensor)

    def _not_supported(self, e: Exception) -> bool:
        nv = self._nvml
        return getattr(e, "value", None) == getattr(nv, "NVML_ERROR_NOT_SUPPORTED", -1)

    def _optional(self, fn) -> Optional[float]:
        try:
            return fn()
        except Exception:
            return None
