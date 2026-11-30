"""
VendorGpuReader (C8, 2.3): the GPU makers' own readings, kept off the monitor tick.

One worker per vendor library that this PC has a GPU for (an NVIDIA / Intel / AMD adapter in DXGI) -
no thread, no import, no DLL load for a maker that is not there. The monitor thread calls ``tick`` once
per poll with a policy per library and reads the latest cached readings with ``reading``; it never waits
for a library call:
- READ: (open the library if needed, then) read every device once, in the background.
- HOLD: stay open, make no call this tick (the Optimus probe gap - see StatsMonitorThread).
- CLOSE: shut the library down (nvmlShutdown) and drop its readings - the Optimus gate closed.

A reading carries the time it was taken and is used only while it is fresh (``max_age``); a library call
that has been running for longer than VENDOR_CALL_DEADLINE_SEC makes its readings stale at once. Three
failed reads in a row close the library and retry it after VENDOR_RETRY_SEC; a library that cannot load
(no DLL) is never retried. Qt-free.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from netspeedtray import constants
from netspeedtray.core.gpu_vendor.base import (
    DeviceInfo, ProviderUnavailable, Sample, match_devices)

logger = logging.getLogger("NetSpeedTray.GpuVendor")

READ = "read"
HOLD = "hold"
CLOSE = "close"


def _default_factories() -> Dict[str, Callable[[], object]]:
    from netspeedtray.core.gpu_vendor.amd_adl import AdlProvider
    from netspeedtray.core.gpu_vendor.intel import ZesProvider
    from netspeedtray.core.gpu_vendor.nvidia import NvmlProvider
    return {NvmlProvider.source: NvmlProvider, ZesProvider.source: ZesProvider, AdlProvider.source: AdlProvider}


# vendor id -> source of the provider that reads it (the factories' classes say which ids they read).
_VENDOR_SOURCE = {
    constants.gpu.VENDOR_NVIDIA: "nvidia",
    constants.gpu.VENDOR_INTEL: "intel",
    constants.gpu.VENDOR_AMD: "amd",
    constants.gpu.VENDOR_AMD_ALT: "amd",
}

# The test suite replaces this (conftest) so no test loads a real vendor DLL on the developer's PC.
PROVIDER_FACTORIES: Optional[Dict[str, Callable[[], object]]] = None


def source_for_vendor(vendor_id: int) -> Optional[str]:
    return _VENDOR_SOURCE.get(int(vendor_id))


class _Worker:
    """One vendor library: its own thread (``threaded``) or inline calls (tests)."""

    def __init__(self, source: str, provider: object, clock: Callable[[], float], threaded: bool) -> None:
        self.source = source
        self.provider = provider
        self._clock = clock
        self._lock = threading.Lock()
        self.devices: List[DeviceInfo] = []
        self.readings: Dict[int, Tuple[Sample, float]] = {}
        self.opened = False
        self.dead = False                  # cannot load at all: never retried
        self.retry_at = 0.0
        self.fails = 0
        self.busy_since: Optional[float] = None
        self.last_end: Optional[float] = None
        self.generation = 0                # bumped on every open (device list may differ)
        self._stall_logged = False
        self._threaded = threaded
        self._policy: Optional[str] = None
        self._event = threading.Event()
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        if threaded:
            self._thread = threading.Thread(target=self._loop, name=f"GpuVendor-{source}", daemon=True)
            self._thread.start()

    # --- monitor thread side ---------------------------------------------------------------------

    def request(self, policy: str) -> None:
        if not self._threaded:
            self._run_once(policy)
            return
        with self._lock:
            # CLOSE always wins over a READ still queued; a READ never overrides a queued CLOSE.
            if self._policy != CLOSE or policy == CLOSE:
                self._policy = policy
        self._event.set()

    def stop(self, join_sec: float = 0.5) -> None:
        if not self._threaded:
            self._close()
            return
        with self._lock:
            self._stop = True
        self._event.set()
        if self._thread is not None:
            # Daemon thread: a driver call that never returns cannot hold up the app's exit.
            self._thread.join(join_sec)

    def available(self) -> bool:
        """Not given up on: the library loaded (or is still to be tried) and is not backing off."""
        return not self.dead and (self.opened or self._clock() >= self.retry_at)

    def last_activity_at(self) -> Optional[float]:
        """Now while a call runs; else when the last one ended (None = never called)."""
        with self._lock:
            if self.busy_since is not None:
                return self._clock()
            return self.last_end

    def stalled(self, now: float) -> bool:
        with self._lock:
            busy = self.busy_since
        stalled = busy is not None and now - busy > constants.gpu.VENDOR_CALL_DEADLINE_SEC
        if stalled and not self._stall_logged:
            self._stall_logged = True
            logger.info("%s GPU library call has run %.1f s; using the next source meanwhile.",
                        self.source, now - busy)
        return stalled

    def snapshot(self) -> Tuple[List[DeviceInfo], Dict[int, Tuple[Sample, float]], int]:
        with self._lock:
            return list(self.devices), dict(self.readings), self.generation

    # --- library side (worker thread, or inline) -------------------------------------------------

    def _loop(self) -> None:
        try:
            while True:
                self._event.wait()
                with self._lock:
                    self._event.clear()
                    policy, self._policy = self._policy, None
                    stop = self._stop
                if stop:
                    break
                if policy is not None:
                    self._run_once(policy)
        finally:
            self._close()   # on its own thread: NVML / ADL are used from the thread that opened them

    def _run_once(self, policy: str) -> None:
        if policy == CLOSE:
            if self.opened:
                logger.debug("%s GPU library closed.", self.source)
            self._close()
            return
        if policy != READ or self.dead:
            return
        now = self._clock()
        if not self.opened:
            if now < self.retry_at:
                return
            self._set_busy(now)
            try:
                devices = self.provider.open()
            except ProviderUnavailable as e:
                self._set_idle()
                self._unavailable(str(e), e.permanent)
                return
            except Exception as e:
                self._set_idle()
                self._unavailable(f"{type(e).__name__}: {e}", False)
                return
            with self._lock:
                self.devices = list(devices)
                self.readings = {}
                self.opened = True
                self.generation += 1
                self.busy_since = None
                self.last_end = self._clock()
            logger.info("%s GPU library open: %d GPU(s).", self.source, len(devices))
        self._set_busy(self._clock())
        try:
            data = self.provider.read()
        except Exception as e:
            self._set_idle()
            self.fails += 1
            logger.debug("%s GPU read failed (%d in a row): %s", self.source, self.fails, e)
            if self.fails >= constants.gpu.VENDOR_FAIL_AFTER:
                self._close()
                self._unavailable(f"{self.fails} failed reads in a row ({type(e).__name__})", False)
            return
        end = self._clock()
        with self._lock:
            self.readings = {i: (s, end) for i, s in data.items()}
            self.busy_since = None
            self.last_end = end
        self.fails = 0
        self._stall_logged = False

    def _set_busy(self, now: float) -> None:
        with self._lock:
            self.busy_since = now

    def _set_idle(self) -> None:
        with self._lock:
            self.busy_since = None
            self.last_end = self._clock()

    def _unavailable(self, reason: str, permanent: bool) -> None:
        self.fails = 0
        if permanent:
            self.dead = True
            logger.info("%s GPU library unavailable (%s); using LibreHardwareMonitor / Windows counters.",
                        self.source, reason)
        else:
            self.retry_at = self._clock() + constants.gpu.VENDOR_RETRY_SEC
            logger.info("%s GPU library failed (%s); retrying in %d s.", self.source, reason,
                        int(constants.gpu.VENDOR_RETRY_SEC))

    def _close(self) -> None:
        if self.opened:
            try:
                self.provider.close()
            except Exception as e:
                logger.debug("%s GPU library close failed: %s", self.source, e)
        with self._lock:
            self.opened = False
            self.readings = {}


class VendorGpuReader:
    """The vendor libraries for the adapters this PC has. Driven by StatsMonitorThread (one thread)."""

    def __init__(self, factories: Optional[Dict[str, Callable[[], object]]] = None, threaded: bool = True,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._factories = factories
        self._threaded = threaded
        self._clock = clock
        self._workers: Dict[str, _Worker] = {}
        self._adapters: List[object] = []
        self._luid_map: Dict[Tuple[int, int], Tuple[str, int]] = {}
        self._map_key: Optional[tuple] = None

    def _factory_table(self) -> Dict[str, Callable[[], object]]:
        if self._factories is not None:
            return self._factories
        if PROVIDER_FACTORIES is not None:
            return PROVIDER_FACTORIES
        return _default_factories()

    def sync_adapters(self, adapters: Optional[Iterable], blocked: Iterable[str] = ()) -> None:
        """Start a worker for each maker with a real adapter in ``adapters`` (not in ``blocked``), stop
        the others. Cheap when nothing changed."""
        self._adapters = [a for a in (adapters or []) if not getattr(a, "software", False)]
        wanted = {source_for_vendor(a.vendor_id) for a in self._adapters} - {None} - set(blocked)
        table = self._factory_table()
        for source in list(self._workers):
            if source not in wanted:
                self._workers.pop(source).stop()
        for source in sorted(wanted):
            if source in self._workers or source not in table:
                continue
            try:
                provider = table[source]()
            except Exception as e:
                logger.debug("%s GPU provider not created: %s", source, e)
                continue
            self._workers[source] = _Worker(source, provider, self._clock, self._threaded)
        self._map_key = None

    def has(self, source: str) -> bool:
        return source in self._workers

    def available(self, source: str) -> bool:
        w = self._workers.get(source)
        return w is not None and w.available()

    def last_activity_at(self, source: str) -> Optional[float]:
        w = self._workers.get(source)
        return w.last_activity_at() if w is not None else None

    def tick(self, policies: Optional[Dict[str, str]] = None) -> None:
        """One request per library: ``policies[source]`` (READ when not given)."""
        for source, w in self._workers.items():
            w.request((policies or {}).get(source, READ))

    def reading(self, luid: Tuple[int, int], max_age: float) -> Optional[Tuple[Sample, str]]:
        """(sample, source) for the adapter ``luid`` from its maker's library, or None: no library, not
        matched for sure, never read, older than ``max_age``, or the library's call is stalled."""
        self._refresh_map()
        hit = self._luid_map.get(tuple(luid))
        if hit is None:
            return None
        source, index = hit
        w = self._workers.get(source)
        if w is None:
            return None
        now = self._clock()
        if w.stalled(now):
            return None
        _devices, readings, _gen = w.snapshot()
        got = readings.get(index)
        if got is None or now - got[1] > max_age:
            return None
        return got[0], source

    def matched_luids(self) -> Dict[Tuple[int, int], str]:
        self._refresh_map()
        return {luid: src for luid, (src, _i) in self._luid_map.items()}

    def _refresh_map(self) -> None:
        key = tuple((s, w.generation) for s, w in sorted(self._workers.items()))
        if key == self._map_key:
            return
        self._map_key = key
        out: Dict[Tuple[int, int], Tuple[str, int]] = {}
        for source, w in self._workers.items():
            devices, _readings, _gen = w.snapshot()
            mine = [a for a in self._adapters if source_for_vendor(a.vendor_id) == source]
            for index, luid in match_devices(mine, devices).items():
                out[luid] = (source, index)
        self._luid_map = out

    def close(self) -> None:
        """Stop every worker (GPU monitoring off, or the monitor thread ending)."""
        for w in self._workers.values():
            w.stop()
        self._workers = {}
        self._luid_map = {}
        self._map_key = None
