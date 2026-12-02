"""
GPU readings as the GPU maker reports them (C8, 2.3) - #638: Task Manager's busiest-engine counter (PDH)
under-reads badly with hardware GPU scheduling on, while the vendors' own tools read 99-100 %.

- ``nvidia``: NVML via NVIDIA's ``nvidia-ml-py`` (utilization, temperature, power, total VRAM)
- ``intel``: Level Zero Sysman via Intel's ``pyzes`` (utilization, power, temperature) - discrete Intel GPUs
  (Arc) only; an integrated Intel GPU stays on PDH and pyzes is not even imported for it (owner, 2026-11-30)
- ``amd_adl``: ADL PMLog via a small ctypes layer (utilization, temperature, power)
- ``reader``: one worker per library, policies READ / HOLD / CLOSE, freshness and deadlines

Per adapter, StatsMonitorThread picks vendor -> LibreHardwareMonitor -> PDH. Qt-free.
"""
from netspeedtray.core.gpu_vendor.base import (  # noqa: F401
    SOURCE_AMD, SOURCE_INTEL, SOURCE_LHM, SOURCE_NVIDIA, SOURCE_PDH, VENDOR_SOURCES, DeviceInfo,
    ProviderUnavailable, Sample, hags_mode, match_devices, windows_counter_caveat)
from netspeedtray.core.gpu_vendor.reader import CLOSE, HOLD, READ, VendorGpuReader  # noqa: F401
