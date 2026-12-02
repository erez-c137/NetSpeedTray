"""
AMD through ADL PMLog (atiadlxx.dll, installed by every AMD Windows driver) - a small ctypes layer.

Why our own: AMD's official Python package (``amd-adlx``) carries a licence that forbids use in a
GPL program and ships an unsigned native module; no maintained, GPL-usable binding exists. This is the
owner-approved exception (2026-11-30) to "use the vendor's library": a few functions and three structs,
declared from AMD's ADL SDK headers (include/adl_sdk.h, adl_structures.h, adl_defines.h of
https://github.com/GPUOpen-LibrariesAndSDKs/display-library, release 18.0; layouts and enum values
checked against them 2026-11-30) - "Copyright (c) 2016 - 2022 Advanced Micro Devices, Inc. All rights
reserved.", MIT licence, reproduced in THIRD-PARTY-NOTICES.txt. LibreHardwareMonitor's AmdGpu.cs reads the
same sensors the same way (Overdrive 8+); it was a cross-check only, no code is taken from it.

Sensors (ADL_PMLOG_SENSORS): INFO_ACTIVITY_GFX (19) = GPU utilization %, TEMPERATURE_EDGE (8), falling
back to TEMPERATURE_HOTSPOT (27), in deg C, ASIC_POWER (23) in W - on a discrete GPU only. On an APU
(ADL2_Adapter_ASICFamilyType_Get says integrated / Fusion; the adapter name when that call is missing)
ASIC_POWER can be the whole SoC, CPU cores included - the trap Intel's PACKAGE domain showed - so an APU
reports GFX_POWER (30) when the driver supports it, else no power (LHM, or none, as today). Needs Overdrive version 8 or later
(RDNA / Vega 20+); older GPUs - and anything this layer does not understand - fall back to LHM / PDH.

WRITTEN WITHOUT AMD HARDWARE (C8). Unit tests cover it against a fake DLL; whether ACTIVITY_GFX equals
Adrenalin's "GPU Utilization", APU behaviour and hybrid-laptop wake are tester items. Any failure =
provider unavailable, never a wrong number: every return code is checked.
"""
from __future__ import annotations

import ctypes
import os
import re
from typing import Any, Callable, Dict, List, Optional

from netspeedtray import constants
from netspeedtray.core.gpu_vendor.base import (
    SOURCE_AMD, DeviceInfo, ProviderUnavailable, Sample, clamp_pct, finite)

ADL_OK = 0
ADL_MAX_PATH = 256
ADL_PMLOG_MAX_SENSORS = 256

PMLOG_TEMPERATURE_EDGE = 8
PMLOG_INFO_ACTIVITY_GFX = 19
PMLOG_ASIC_POWER = 23
PMLOG_TEMPERATURE_HOTSPOT = 27
PMLOG_GFX_POWER = 30

ADL_ASIC_INTEGRATED = 1 << 1
ADL_ASIC_FUSION = 1 << 5

MIN_OVERDRIVE_VERSION = 8      # ADL2_New_QueryPMLogData_Get is the Overdrive 8 interface

# ADL's AdapterInfo.iVendorID: 0x1002 (4098). AMD's own samples compare it with decimal 1002, so both.
_ADL_VENDOR_IDS = (0x1002, 1002)


class AdapterInfo(ctypes.Structure):
    """adl_structures.h AdapterInfo, Windows layout (the #if defined(_WIN32) || defined(_WIN64) part)."""
    _fields_ = [
        ("iSize", ctypes.c_int),
        ("iAdapterIndex", ctypes.c_int),
        ("strUDID", ctypes.c_char * ADL_MAX_PATH),
        ("iBusNumber", ctypes.c_int),
        ("iDeviceNumber", ctypes.c_int),
        ("iFunctionNumber", ctypes.c_int),
        ("iVendorID", ctypes.c_int),
        ("strAdapterName", ctypes.c_char * ADL_MAX_PATH),
        ("strDisplayName", ctypes.c_char * ADL_MAX_PATH),
        ("iPresent", ctypes.c_int),
        ("iExist", ctypes.c_int),
        ("strDriverPath", ctypes.c_char * ADL_MAX_PATH),
        ("strDriverPathExt", ctypes.c_char * ADL_MAX_PATH),
        ("strPNPString", ctypes.c_char * ADL_MAX_PATH),
        ("iOSDisplayIndex", ctypes.c_int),
    ]


class ADLSingleSensorData(ctypes.Structure):
    _fields_ = [("supported", ctypes.c_int), ("value", ctypes.c_int)]


class ADLPMLogDataOutput(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("sensors", ADLSingleSensorData * ADL_PMLOG_MAX_SENSORS)]


# typedef void* (__stdcall *ADL_MAIN_MALLOC_CALLBACK)(int);
ADL_MAIN_MALLOC_CALLBACK = ctypes.WINFUNCTYPE(ctypes.c_void_p, ctypes.c_int) \
    if hasattr(ctypes, "WINFUNCTYPE") else ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_int)

_PNP_DEV = re.compile(r"DEV_([0-9A-F]{4})", re.IGNORECASE)
_PNP_SUBSYS = re.compile(r"SUBSYS_([0-9A-F]{8})", re.IGNORECASE)


def parse_pnp(pnp: str) -> tuple:
    """(device id, subsystem id) from "PCI\\VEN_1002&DEV_73BF&SUBSYS_0E3A1002&REV_C1"; 0 when absent."""
    dev = _PNP_DEV.search(pnp or "")
    sub = _PNP_SUBSYS.search(pnp or "")
    return (int(dev.group(1), 16) if dev else 0, int(sub.group(1), 16) if sub else 0)


def _dll_path() -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "atiadlxx.dll")


def _default_loader() -> Any:
    path = _dll_path()
    if not os.path.isfile(path):
        raise ProviderUnavailable("no atiadlxx.dll in System32", permanent=True)
    try:
        return ctypes.CDLL(path)   # absolute path: never a planted copy from the app folder / PATH
    except OSError as e:
        raise ProviderUnavailable(f"atiadlxx.dll: {e}", permanent=True)


class AdlProvider:
    source = SOURCE_AMD
    vendor_ids = frozenset({constants.gpu.VENDOR_AMD, constants.gpu.VENDOR_AMD_ALT})

    def __init__(self, loader: Optional[Callable[[], Any]] = None) -> None:
        self._loader = loader or _default_loader
        self._dll: Any = None
        self._ctx = ctypes.c_void_p()
        # Buffers ADL asks for through its malloc callback - none of the calls below return ADL-allocated
        # data, so normally none: kept alive while the context lives, dropped on close.
        self._mallocs: List[Any] = []
        self._malloc = ADL_MAIN_MALLOC_CALLBACK(self._adl_malloc)   # kept alive while ADL may call it
        self._indexes: List[int] = []      # ADL adapter index per device
        self._integrated: List[bool] = []  # per device: an APU (its ASIC_POWER may be the whole SoC)

    def _adl_malloc(self, size: int) -> Optional[int]:
        buf = ctypes.create_string_buffer(max(int(size), 1))
        self._mallocs.append(buf)
        return ctypes.addressof(buf)

    def _fn(self, name: str, argtypes: list) -> Any:
        try:
            fn = getattr(self._dll, name)
        except AttributeError:
            raise ProviderUnavailable(f"atiadlxx.dll has no {name}", permanent=True)
        fn.argtypes = argtypes
        fn.restype = ctypes.c_int
        return fn

    def open(self) -> List[DeviceInfo]:
        if self._dll is None:
            self._dll = self._loader()
        c_int_p = ctypes.POINTER(ctypes.c_int)
        create = self._fn("ADL2_Main_Control_Create",
                          [ADL_MAIN_MALLOC_CALLBACK, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)])
        # 1 = connected adapters only (as AMD's samples and LHM do).
        rc = create(self._malloc, 1, ctypes.byref(self._ctx))
        if rc != ADL_OK or not self._ctx.value:
            self._ctx = ctypes.c_void_p()
            # The DLL is there; the driver refused (mid-update, a reset): retried after the back-off.
            raise ProviderUnavailable(f"ADL2_Main_Control_Create: {rc}")
        try:
            return self._list_adapters(c_int_p)
        except ProviderUnavailable:
            self.close()
            raise

    def _list_adapters(self, c_int_p: Any) -> List[DeviceInfo]:
        count_fn = self._fn("ADL2_Adapter_NumberOfAdapters_Get", [ctypes.c_void_p, c_int_p])
        info_fn = self._fn("ADL2_Adapter_AdapterInfo_Get",
                           [ctypes.c_void_p, ctypes.POINTER(AdapterInfo), ctypes.c_int])
        caps_fn = self._fn("ADL2_Overdrive_Caps", [ctypes.c_void_p, ctypes.c_int, c_int_p, c_int_p, c_int_p])
        self._fn("ADL2_New_QueryPMLogData_Get",
                 [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ADLPMLogDataOutput)])
        n = ctypes.c_int(0)
        if count_fn(self._ctx, ctypes.byref(n)) != ADL_OK or n.value <= 0:
            raise ProviderUnavailable("ADL lists no adapter", permanent=True)
        infos = (AdapterInfo * n.value)()
        for a in infos:
            a.iSize = ctypes.sizeof(AdapterInfo)
        if info_fn(self._ctx, infos, ctypes.sizeof(infos)) != ADL_OK:
            raise ProviderUnavailable("ADL2_Adapter_AdapterInfo_Get failed")
        devices: List[DeviceInfo] = []
        self._indexes = []
        self._integrated = []
        seen = set()
        for a in infos:
            # ADL lists one entry per display output of a GPU: one GPU = one PCI location.
            if a.iVendorID not in _ADL_VENDOR_IDS:
                continue
            loc = (a.iBusNumber, a.iDeviceNumber, a.iFunctionNumber)
            if loc in seen:
                continue
            seen.add(loc)
            supported, enabled, version = ctypes.c_int(0), ctypes.c_int(0), ctypes.c_int(0)
            if caps_fn(self._ctx, a.iAdapterIndex, ctypes.byref(supported), ctypes.byref(enabled),
                       ctypes.byref(version)) != ADL_OK or version.value < MIN_OVERDRIVE_VERSION:
                continue   # no PMLog on this GPU: it keeps LHM / PDH
            dev_id, subsys = parse_pnp(a.strPNPString.decode("ascii", "replace"))
            name = a.strAdapterName.decode("utf-8", "replace")
            self._indexes.append(int(a.iAdapterIndex))
            self._integrated.append(self._is_apu(int(a.iAdapterIndex), name))
            devices.append(DeviceInfo(constants.gpu.VENDOR_AMD, dev_id, subsys, name,
                                      integrated=self._integrated[-1]))
        if not devices:
            raise ProviderUnavailable("no AMD GPU with Overdrive 8+ (PMLog)", permanent=True)
        return devices

    def read(self) -> Dict[int, Sample]:
        query = getattr(self._dll, "ADL2_New_QueryPMLogData_Get")
        out: Dict[int, Sample] = {}
        failures = 0
        for i, index in enumerate(self._indexes):
            data = ADLPMLogDataOutput()
            data.size = ctypes.sizeof(ADLPMLogDataOutput)
            if query(self._ctx, index, ctypes.byref(data)) != ADL_OK:
                failures += 1
                continue
            out[i] = pmlog_sample(data, apu=self._integrated[i])
        if self._indexes and failures == len(self._indexes):
            raise RuntimeError("ADL2_New_QueryPMLogData_Get failed on every GPU")
        return out

    def close(self) -> None:
        if self._ctx.value and self._dll is not None:
            try:
                destroy = self._fn("ADL2_Main_Control_Destroy", [ctypes.c_void_p])
                destroy(self._ctx)
            except Exception:
                pass
        self._ctx = ctypes.c_void_p()
        self._indexes = []
        self._integrated = []
        self._mallocs = []

    def _is_apu(self, index: int, name: str) -> bool:
        """ADL2_Adapter_ASICFamilyType_Get(context, index, int* types, int* valids): integrated or Fusion
        = an APU. Without that call (or when it fails): the adapter name, by LHM's APU rule."""
        fn = getattr(self._dll, "ADL2_Adapter_ASICFamilyType_Get", None)
        if fn is not None:
            try:
                fn.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                               ctypes.POINTER(ctypes.c_int)]
                fn.restype = ctypes.c_int
                types_, valids = ctypes.c_int(0), ctypes.c_int(0)
                if fn(self._ctx, index, ctypes.byref(types_), ctypes.byref(valids)) == ADL_OK:
                    return bool(types_.value & valids.value & (ADL_ASIC_INTEGRATED | ADL_ASIC_FUSION))
            except Exception:
                pass
        from netspeedtray.core.lhm_http import _is_amd_igpu
        return _is_amd_igpu(name.casefold())


def _sensor(data: ADLPMLogDataOutput, index: int) -> Optional[int]:
    s = data.sensors[index]
    return int(s.value) if s.supported else None


def pmlog_sample(data: ADLPMLogDataOutput, apu: bool = False) -> Sample:
    """One GPU's reading from a filled ADLPMLogDataOutput: unsupported sensors are None. ``apu``: power
    from GFX_POWER only (ASIC_POWER may be the whole SoC there)."""
    temp = _sensor(data, PMLOG_TEMPERATURE_EDGE)
    if finite(temp, 0.0, 150.0) is None:
        temp = _sensor(data, PMLOG_TEMPERATURE_HOTSPOT)
    util = _sensor(data, PMLOG_INFO_ACTIVITY_GFX)
    return Sample(util=clamp_pct(util) if util is not None else None,
                  temp=finite(temp, 0.0, 150.0),
                  power=finite(_sensor(data, PMLOG_GFX_POWER if apu else PMLOG_ASIC_POWER), 0.0, 1000.0))
