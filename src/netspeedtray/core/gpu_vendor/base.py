"""
Shared pieces of the vendor GPU readers (C8, 2.3): what a provider reports, how its devices are matched
to the DXGI adapters the app already lists, and the failure type a provider raises. Qt-free.
"""
from __future__ import annotations

import logging
import sys
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

from netspeedtray import constants

logger = logging.getLogger("NetSpeedTray.GpuVendor")

# Where a GPU's utilization came from (C8). Exposed per adapter for the hover card's later "Usage from"
# line and the support bundle; never shown as text in this pass.
SOURCE_NVIDIA = "nvidia"      # NVML (nvidia-ml-py) - what nvidia-smi / the NVIDIA app show
SOURCE_INTEL = "intel"        # Level Zero Sysman (pyzes) - Intel's own engine activity
SOURCE_AMD = "amd"            # ADL PMLog (atiadlxx.dll) - the counter Adrenalin's overlay reads
SOURCE_LHM = "lhm"            # LibreHardwareMonitor's "GPU Core" load, over its web server
SOURCE_PDH = "pdh"            # Windows' busiest-engine counter (= Task Manager)

VENDOR_SOURCES = (SOURCE_NVIDIA, SOURCE_INTEL, SOURCE_AMD)


class ProviderUnavailable(RuntimeError):
    """A vendor library cannot be used. ``permanent``: it is not there at all (no DLL, no package) -
    never retried this session. Otherwise (the driver refused init) it is retried after a back-off."""

    def __init__(self, reason: str, permanent: bool = False) -> None:
        super().__init__(reason)
        self.permanent = permanent


class DeviceInfo(NamedTuple):
    """One GPU as a vendor library lists it - the PCI identity it is matched to DXGI by."""
    vendor_id: int
    device_id: int
    subsys_id: int = 0          # 0 = the library does not say
    name: str = ""
    # The library's own word that this is an integrated GPU (ADL's ASIC family: an APU); None = it
    # does not say. Read by the F3 note / C8's AMD handling only (review 2.2.3 S2).
    integrated: Optional[bool] = None


class Sample(NamedTuple):
    """One device's reading. None = not supported / not read (never a made-up 0)."""
    util: Optional[float] = None
    temp: Optional[float] = None
    power: Optional[float] = None
    vram_total_mib: Optional[float] = None


def same_vendor(a: int, b: int) -> bool:
    amd = (constants.gpu.VENDOR_AMD, constants.gpu.VENDOR_AMD_ALT)
    return a == b or (a in amd and b in amd)


def match_devices(adapters: Iterable, devices: List[DeviceInfo]) -> Dict[int, Tuple[int, int]]:
    """{device index: adapter LUID} for the devices that are, for sure, one listed DXGI adapter.

    Matched by PCI identity: same maker, same device id, and - when both sides know it - the same
    subsystem id. A key shared by two or more adapters or devices (two identical cards) is left out:
    the readings would be one card's or the other's, so those adapters keep the next source (LHM / PDH)
    rather than risk showing the wrong card's number."""
    real = [a for a in adapters if not getattr(a, "software", False)
            and a.vendor_id != 0x1414]   # Microsoft Basic Render Driver / WARP
    out: Dict[int, Tuple[int, int]] = {}
    for i, dev in enumerate(devices):
        if not dev.device_id:
            continue

        def fits(a, d=dev) -> bool:
            if not same_vendor(a.vendor_id, d.vendor_id) or a.device_id != d.device_id:
                return False
            return not (d.subsys_id and a.subsys_id) or a.subsys_id == d.subsys_id

        cands = [a for a in real if fits(a)]
        twins = [d for d in devices if d.device_id == dev.device_id and same_vendor(d.vendor_id, dev.vendor_id)
                 and (not (d.subsys_id and dev.subsys_id) or d.subsys_id == dev.subsys_id)]
        if len(cands) == 1 and len(twins) == 1:
            out[i] = tuple(cands[0].luid)
    return out


def finite(value, lo: float, hi: float) -> Optional[float]:
    """``value`` as a float when it is a number strictly inside (lo, hi) - the same sanity ranges every
    other temperature / power path uses - else None."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or not lo < v < hi:
        return None
    return v


def clamp_pct(value) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v:
        return None
    return max(0.0, min(100.0, v))


# --- Hardware-accelerated GPU scheduling (HAGS) ------------------------------------------------------

HAGS_KEY = r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers"


def hags_mode() -> Optional[int]:
    """HwSchMode from the registry, read-only: 2 = HAGS on, 1 = off, None = not set / unreadable.

    #638 (bungyblue, RTX 3070 laptop under FurMark): with HAGS on, PDH's busiest engine averaged 16 %
    while nvidia-smi read 100 %; with HAGS off PDH read 99.1 % vs 96.5 %. So the PDH fallback is only
    trustworthy without HAGS - this is kept next to the per-GPU source for the later hover-card line /
    support bundle ("Windows counter, unreliable with hardware GPU scheduling")."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, HAGS_KEY, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, "HwSchMode")
        return int(value)
    except (OSError, ValueError, TypeError):
        return None


HAGS_ON = 2   # HwSchMode value with hardware-accelerated GPU scheduling on


def windows_counter_caveat(vendor_id: object, integrated: bool, util_source: Optional[str],
                           hags: Optional[int], deliberate: bool = False) -> bool:
    """F3 (2.2.3): the hover card's "From Windows' counter - can read low while hardware-accelerated GPU
    scheduling is on" note applies to this GPU's reading. Only all three: a DISCRETE NVIDIA or AMD card
    (the #638 case - their own library or LHM was expected but is not reading), its utilization from the
    PDH fallback, and HAGS on (HwSchMode 2). Never for an integrated GPU (Windows' counter is the usual
    source there), a vendor / LHM reading, or HAGS off / unknown. ``deliberate``: the Windows counter is read
    ON PURPOSE - a hybrid laptop's sleeping dGPU, whose library the Optimus gate keeps closed (its ~0 %
    is right, next to "Idle"; review 2.2.3 S1) - no note either."""
    if util_source != SOURCE_PDH or hags != HAGS_ON or integrated or deliberate:
        return False
    return vendor_id in (constants.gpu.VENDOR_NVIDIA, constants.gpu.VENDOR_AMD)
