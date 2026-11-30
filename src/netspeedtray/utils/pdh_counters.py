"""
Language-neutral Windows performance counters (F1, 2.2.3).

Every counter path in NetSpeedTray is written in English. ``PdhAddCounter`` expects the path in the
*display language* of Windows. Measured on German Windows 11 26H2 (F1 VM test, 2026-12-01):
``Thermal Zone Information`` is ``Thermozoneninformationen`` and ``Energy Meter`` is ``Energiemessung``,
so AddCounter and EnumObjectItems failed with PDH_CSTATUS_NO_OBJECT (0xC0000BB8) and the ACPI CPU
temperature and the Intel RAPL power readings were silently empty. ``GPU Engine`` and ``GPU Adapter
Memory`` ship untranslated there, so GPU % / VRAM happened to work - by luck, not by design.
``PdhAddEnglishCounter`` takes the English path on every language, and with an instance wildcard
``(*)`` ``GetFormattedCounterArray`` still returns the full per-instance array (German VM: Processor
3 instances, Processor Information 4, GPU Engine 30 - identical to AddCounter on English Windows).

``PdhEnumObjectItems`` has no English twin: it takes the LOCALIZED object name. ``object_instances``
therefore discovers the instances through an English wildcard counter instead.

Both helpers take the caller's ``win32pdh`` module (``pdh``), so each module keeps its own import
seam (tests swap ``monitor_thread.win32pdh`` for a fake). Every call keeps a fallback to the old localized API, so a pywin32 without ``AddEnglishCounter``
(or a provider that refuses it) behaves exactly as before this module existed.
"""

from __future__ import annotations

import logging
from typing import Any, List

logger = logging.getLogger("NetSpeedTray.pdh")


def add_counter(pdh: Any, query: Any, path: str) -> Any:
    """Add the ENGLISH counter `path` to `query`, whatever the display language of Windows.

    Tries ``AddEnglishCounter`` first; if it is missing or fails, falls back to ``AddCounter`` (the
    pre-2.2.3 behaviour, which works on English Windows). Raises what ``AddCounter`` raises when
    both fail, so callers keep their existing error handling.
    """
    add_english = getattr(pdh, "AddEnglishCounter", None)
    if add_english is not None:
        try:
            return add_english(query, path)
        except Exception as exc:
            logger.debug("AddEnglishCounter(%s) failed (%s); trying AddCounter", path, exc)
    return pdh.AddCounter(query, path)


def object_instances(pdh: Any, object_name: str, counter_name: str) -> List[str]:
    """Instance names of the counter object `object_name` (ENGLISH name), on any display language.

    ``EnumObjectItems`` wants the localized object name, so it is tried first only as the cheap path
    that works on English Windows; when it fails or lists nothing, the instances are read from a
    one-shot English wildcard counter ``\\<object>(*)\\<counter>``. Returns [] when the object does
    not exist or has no instances. (On English Windows a missing object makes EnumObjectItems fail
    too, so the wildcard probe also runs there - one OpenQuery, cheap, and only at query init.)
    """
    if pdh is None:
        return []
    try:
        _, instances = pdh.EnumObjectItems(None, None, object_name, pdh.PERF_DETAIL_WIZARD)
        if instances:
            return list(instances)
    except Exception as exc:
        logger.debug("EnumObjectItems(%s) failed (%s); trying an English wildcard", object_name, exc)
    query = None
    try:
        query = pdh.OpenQuery()
        counter = add_counter(pdh, query, f"\\{object_name}(*)\\{counter_name}")
        pdh.CollectQueryData(query)
        # Only the instance names matter here. `counter_name` must be an instantaneous / raw counter
        # (Temperature, Energy): a rate counter (Energy Meter's Power) needs two collections and
        # its first array read fails with PDH_INVALID_DATA.
        arr = pdh.GetFormattedCounterArray(counter, pdh.PDH_FMT_DOUBLE)
        return list(arr) if arr else []
    except Exception as exc:
        logger.debug("No instances of %s via English wildcard: %s", object_name, exc)
        return []
    finally:
        if query is not None:
            try:
                pdh.CloseQuery(query)
            except Exception:
                pass
