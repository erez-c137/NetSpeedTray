"""
Every process's name, CPU time and private memory from ONE system call.

NtQuerySystemInformation(SystemProcessInformation) is where Task Manager's figures come from, and it
answers for every process without opening any of them. psutil has no call for that: it asks per process,
and for each one it may not open (services and protected processes, when not elevated) it takes this same
full snapshot again and keeps a single entry. With ~360 processes that added up to 2.6-3.6 s per reading,
with the GIL held, so the Monitor window froze (#732).
"""
from __future__ import annotations

import ctypes
import struct
import time
from ctypes import wintypes
from typing import Final, List, NamedTuple

_SYSTEM_PROCESS_INFORMATION: Final[int] = 5
_STATUS_INFO_LENGTH_MISMATCH: Final[int] = 0xC0000004
_FIRST_BUFFER_BYTES: Final[int] = 1024 * 1024
_ATTEMPTS: Final[int] = 6

# The head of SYSTEM_PROCESS_INFORMATION (x64; its thread array follows and is skipped):
#   NextEntryOffset, NumberOfThreads, WorkingSetPrivateSize, HardFaultCount, ThreadsHighWatermark,
#   CycleTime, CreateTime, UserTime, KernelTime, ImageName{Length, MaximumLength, Buffer},
#   BasePriority, UniqueProcessId
_HEAD: Final[struct.Struct] = struct.Struct("<IIqIIQqqqHH4xQi4xQ")


class ProcessReading(NamedTuple):
    pid: int
    name: str            # image name, e.g. "chrome.exe"; "" for the idle process
    create_time: int     # with the pid, tells a reused pid from the same process
    cpu_time: float      # user + kernel, seconds since the process started
    private_bytes: int   # private working set - Task Manager's "Memory" column


class Snapshot(NamedTuple):
    taken_at: float      # time.perf_counter()
    processes: List[ProcessReading]


class ProcessSnapshotReader:
    """Reads the snapshot into a buffer it keeps, grown to fit, so a poll allocates nothing big."""

    def __init__(self) -> None:
        # Our own WinDLL handle: argtypes on the shared ctypes.windll one would leak to other callers.
        # A WinDLL call also releases the GIL while the kernel works.
        self._query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        self._query.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
        self._query.restype = ctypes.c_ulong
        self._buffer = ctypes.create_string_buffer(_FIRST_BUFFER_BYTES)

    def read(self) -> Snapshot:
        """Raises OSError when Windows refuses."""
        needed = wintypes.ULONG(0)
        for _ in range(_ATTEMPTS):
            status = self._query(_SYSTEM_PROCESS_INFORMATION, self._buffer, len(self._buffer),
                                 ctypes.byref(needed))
            if status != _STATUS_INFO_LENGTH_MISMATCH:
                break
            # Room to spare: processes keep starting between the two calls.
            self._buffer = ctypes.create_string_buffer(
                max(needed.value + needed.value // 4, 2 * len(self._buffer)))
        if status != 0:
            raise OSError(f"NtQuerySystemInformation failed: 0x{status:08X}")
        taken_at = time.perf_counter()
        return Snapshot(taken_at, _parse(memoryview(self._buffer).cast("B")[:needed.value],
                                         ctypes.addressof(self._buffer)))


def _parse(data: memoryview, base: int) -> List[ProcessReading]:
    """`base` is the address `data` was written at: the names are pointers into the same block."""
    out: List[ProcessReading] = []
    offset = 0
    while True:
        (step, _threads, private, _faults, _peak, _cycles, created, user, kernel,
         name_len, _name_max, name_ptr, _prio, pid) = _HEAD.unpack_from(data, offset)
        name = ""
        if name_ptr and name_len:
            start = name_ptr - base
            name = bytes(data[start:start + name_len]).decode("utf-16-le", "replace")
        out.append(ProcessReading(pid, name, created, (user + kernel) / 1e7, private))
        if not step:
            return out
        offset += step
