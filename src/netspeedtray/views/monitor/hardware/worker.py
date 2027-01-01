r"""
HardwareActivityWorker - per-process CPU / RAM / GPU sampler for the Monitor's Hardware tab.

Honest, admin-free, and every number measured (not estimated):
  * CPU%  - each process's CPU time since the last poll, summed across a program's PIDs, normalized to
            total-CPU (0-100%).
  * RAM   - private working set, summed across PIDs. This is what Task Manager's "Memory" column
            shows; the full working set would double-count shared DLLs across a multi-process app and
            read 2-3x high.
            Both come from one system-wide snapshot (utils/process_snapshot.py), never from a call per
            process: that froze the window for seconds on a PC with many processes (#732).
  * GPU%  - Windows PDH "\GPU Engine(*)\Utilization Percentage", parsed pid_<PID>_..._engtype_ and
            reduced with MAX across that PID's engines - the per-engine busy fractions overlap in the
            same wall-clock interval (a frame uses 3D + Copy + Video at once) so they are NOT
            additive; max mirrors the app's system-wide _poll_gpu_hybrid. No admin, no ETW. Absent
            gracefully when the GPU Engine counter set isn't present (non-Windows / odd drivers).

Runs in a dedicated QThread, only while the Hardware tab is visible. The first sample is a baseline
(CPU time and PDH rate counters both need two reads), so CPU/GPU read ~0 on the
very first emit and settle on the next.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, Optional

import psutil
from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

try:
    import win32pdh
except ImportError:  # pragma: no cover - non-Windows / missing pywin32
    win32pdh = None

from netspeedtray import constants
from netspeedtray.utils import pdh_counters
from netspeedtray.utils.process_snapshot import ProcessSnapshotReader, Snapshot

_PID_RE = re.compile(r"pid_(\d+)_")
_GPU_COUNTER_PATH = r"\GPU Engine(*)\Utilization Percentage"

# Pseudo-processes Task Manager keeps out of the normal per-app list: the Idle process reports idle
# time as "CPU"; System (PID 4) is kernel DPC/ISR time; Memory Compression / Registry / Secure System
# are rolled into System. Including any of them distorts the list order and the CPU/RAM totals.
# The PID rule is shared with the connection lists - see constants.hardware.processes.
_SKIP_PIDS = constants.hardware.processes.HARDWARE_SKIP_PIDS
_SKIP_NAMES = {"system idle process", "system", "secure system", "registry",
               "memcompression", "memory compression"}


class HardwareActivityWorker(QObject):
    """Collects per-application CPU%, RAM, and GPU% grouped by program identity."""

    data_ready = pyqtSignal(object)
    error = pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        self.logger = logging.getLogger("NetSpeedTray.HardwareActivityWorker")
        self._cpu_count = psutil.cpu_count(logical=True) or 1
        self._gpu_query = None
        self._gpu_counter = None
        self._reader: Optional[ProcessSnapshotReader] = None
        self._previous: Optional[Snapshot] = None

    @pyqtSlot()
    def sample(self) -> None:
        try:
            gpu_by_pid = self._sample_gpu_by_pid()
            agg: Dict[str, Dict[str, Any]] = defaultdict(self._new_agg)

            if self._reader is None:
                self._reader = ProcessSnapshotReader()
            snapshot = self._reader.read()
            cpu_by_pid = self._cpu_since_previous(snapshot)
            for proc in snapshot.processes:
                name = proc.name or f"PID {proc.pid}"
                name_key = name.casefold()
                if proc.pid in _SKIP_PIDS or name_key in _SKIP_NAMES:
                    continue
                a = agg[name_key]
                a["display_name"] = name
                a["pids"].add(proc.pid)
                a["cpu"] += cpu_by_pid.get(proc.pid, 0.0)
                a["memory"] += proc.private_bytes
                a["gpu"] += float(gpu_by_pid.get(proc.pid, 0.0))

            rows = []
            for key, a in agg.items():
                rows.append({
                    "identity_key": key,
                    "display_name": a["display_name"],
                    "pids": sorted(a["pids"]),
                    # Normalize summed-across-cores CPU to a 0-100% share of the whole CPU.
                    "cpu_pct": min(100.0, a["cpu"] / self._cpu_count),
                    "rss_bytes": a["memory"],
                    "gpu_pct": min(100.0, a["gpu"]),   # max-of-engines is already 0-100; clamp is belt-and-braces
                })
            rows.sort(key=lambda r: (-r["cpu_pct"], -r["gpu_pct"], r["display_name"].casefold()))

            total_cpu = min(100.0, sum(r["cpu_pct"] for r in rows))
            self.data_ready.emit({
                "updated_at": datetime.now().strftime("%H:%M:%S"),
                "rows": rows,
                "proc_count": len(rows),
                "total_cpu_pct": total_cpu,
                "total_rss_bytes": sum(r["rss_bytes"] for r in rows),
                "gpu_available": bool(gpu_by_pid) or self._gpu_query is not None,
            })
        except Exception as exc:
            self.logger.error("Failed to sample hardware activity: %s", exc, exc_info=True)
            self.error.emit(str(exc))

    @staticmethod
    def _new_agg() -> Dict[str, Any]:
        return {"display_name": "", "pids": set(), "cpu": 0.0, "memory": 0, "gpu": 0.0}

    def _cpu_since_previous(self, snapshot: Snapshot) -> Dict[int, float]:
        """Percent of ONE core each pid used since the last poll; empty on the first. A process that was
        not there last time (or has a reused pid) spent all of its CPU time in between."""
        previous, self._previous = self._previous, snapshot
        if previous is None:
            return {}
        elapsed = snapshot.taken_at - previous.taken_at
        if elapsed <= 0:
            return {}
        before = {(p.pid, p.create_time): p.cpu_time for p in previous.processes}
        return {p.pid: max(0.0, p.cpu_time - before.get((p.pid, p.create_time), 0.0)) / elapsed * 100.0
                for p in snapshot.processes}

    # --- GPU% via PDH (per the verified spike) ----------------------------------
    def _ensure_gpu_query(self) -> None:
        if self._gpu_query is not None or win32pdh is None:
            return
        try:
            self._gpu_query = win32pdh.OpenQuery()
            self._gpu_counter = pdh_counters.add_counter(win32pdh, self._gpu_query, _GPU_COUNTER_PATH)   # English path (F1)
            win32pdh.CollectQueryData(self._gpu_query)   # prime (rate counters need two collects)
        except Exception as exc:
            self.logger.debug("Per-PID GPU PDH unavailable: %s", exc)
            self._gpu_query = None
            self._gpu_counter = None

    def _sample_gpu_by_pid(self) -> Dict[int, float]:
        if win32pdh is None:
            return {}
        self._ensure_gpu_query()
        if self._gpu_query is None:
            return {}
        try:
            win32pdh.CollectQueryData(self._gpu_query)
            arr = win32pdh.GetFormattedCounterArray(self._gpu_counter, win32pdh.PDH_FMT_DOUBLE)
        except Exception as exc:
            self.logger.debug("Per-PID GPU PDH read failed: %s", exc)
            return {}
        per_pid: Dict[int, float] = defaultdict(float)
        for inst, val in arr.items():
            m = _PID_RE.search(inst)
            if m and isinstance(val, (int, float)) and val > 0:
                pid = int(m.group(1))
                per_pid[pid] = max(per_pid[pid], float(val))   # engines overlap in time -> MAX, not sum
        return per_pid

    def close_gpu_query(self) -> None:
        """Release the PDH query. Called on the worker thread before it stops (see HardwareFeed)."""
        if win32pdh is None or self._gpu_query is None:
            return
        try:
            win32pdh.CloseQuery(self._gpu_query)
        except Exception:
            pass
        self._gpu_query = None
        self._gpu_counter = None
