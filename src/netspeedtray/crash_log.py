"""
A crash record that exists before logging does - stdlib only, armed first thing by src/monitor.py.

The windowed exe has no console (``sys.stderr`` is None), and logging starts only once Qt, pywin32
and the app's own modules are imported. A crash at logon - a DLL that fails to load, an access
violation inside one, an exception in an import - therefore left no trace anywhere. This module:

- turns on ``faulthandler`` into ``%APPDATA%\\NetSpeedTray\\NetSpeedTray_Crash.log`` (all threads),
  so a hard fault (access violation, stack overflow, abort) writes its Python stacks - during
  STARTUP only: ``startup_complete()`` turns it off once the widget is up, because on Windows it
  also reports access violations that the code raising them handles (see there);
- installs a ``sys.excepthook`` / ``threading.excepthook`` that append any unhandled exception's
  traceback there, until (and also after) logging takes over;
- hosts the GUI-stall watchdog (``arm_stall_dump``, #218): a separate faulthandler feature
  (``dump_traceback_later``) that writes the stacks of a GUI thread stuck for seconds, all run long.

Each start appends one line, so a fault can be placed in time. The file is kept small: when it is
over ``MAX_BYTES`` at start it is rotated to ``.1`` (one generation). The support bundle ships both,
scrubbed like the logs. It is never written anywhere else, and every failure here is swallowed - a
crash recorder must never be what crashes.

The module lives directly in the ``netspeedtray`` package (whose ``__init__`` only sets
``__version__``) so importing it pulls in nothing heavy.
"""
from __future__ import annotations

import faulthandler
import os
import re
import sys
import threading
import time
import traceback
from typing import Optional, TextIO

CRASH_LOG_FILENAME = "NetSpeedTray_Crash.log"
MAX_BYTES = 256 * 1024

_file: Optional[TextIO] = None
# The crash log's size when the stall watchdog was last armed (None: not armed / unknown).
_stall_armed_size: Optional[int] = None
_STALL_DUMP_MARK = b"Timeout ("
_lock = threading.Lock()

# The stall sampler (see _StallSampler): how long after faulthandler's own deadline it looks (and
# waits once more when faulthandler has not written yet), and what it finds in the crash log since the
# arm: no "Timeout (" header, a header with the GUI thread's stack, or a header without it.
_SAMPLER_GRACE_S = 0.5
_DUMP_ABSENT = "absent"
_DUMP_GUI_STACK = "gui_stack"
_DUMP_NO_GUI_STACK = "no_gui_stack"


def crash_log_dir() -> str:
    """The app-data folder (same as helpers.get_app_data_path(), without importing it)."""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "NetSpeedTray")


def crash_log_path() -> str:
    return os.path.join(crash_log_dir(), CRASH_LOG_FILENAME)


def _rotate(path: str) -> None:
    try:
        if os.path.getsize(path) > MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def _write(text: str) -> None:
    fh = _file
    if fh is None:
        return
    try:
        with _lock:
            fh.write(text)
            fh.flush()
    except Exception:
        pass


def record_exception(exc_type, exc_value, exc_tb, where: str = "") -> None:
    """Append one unhandled exception to the crash log (no-op when it is not armed)."""
    try:
        head = "%s unhandled exception%s (pid %d)\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), " in " + where if where else "", os.getpid())
        body = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _write(head + body)
    except Exception:
        pass


def _sys_hook(exc_type, exc_value, exc_tb) -> None:
    record_exception(exc_type, exc_value, exc_tb)


def _thread_hook(args) -> None:
    if args.exc_type is SystemExit:
        return
    name = getattr(args.thread, "name", "?") if args.thread is not None else "?"
    record_exception(args.exc_type, args.exc_value, args.exc_traceback, "thread %s" % name)


def startup_complete() -> None:
    """The app has come up: turn faulthandler OFF, keep the exception hooks.

    faulthandler's Windows handler is a vectored exception handler, so it sees first-chance SEH
    exceptions - including ones that are HANDLED: drivers, PDH, WMI providers, Qt and AV hooks
    probe memory and catch the access violation themselves (IsBadReadPtr is the textbook case).
    Left on for the whole run it logged each of those as "Windows fatal exception" with every
    thread's stack, which reads as a crash in a support bundle when nothing crashed. The window
    that matters - DLL loads and imports at logon, before logging exists - is covered by then."""
    try:
        if faulthandler.is_enabled():
            faulthandler.disable()
        _write("%s startup complete pid %d; fault handler off\n"
               % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid()))
    except Exception:
        pass


def note(text: str) -> None:
    """Append one timestamped line (no-op when the crash log is not armed). Never raises."""
    try:
        _write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass


class _StallSampler:
    """The GUI thread's stack when faulthandler's stall dump comes out empty.

    faulthandler walks the interpreter's thread list from its head - the NEWEST thread state - and
    stops at the first one it judges freed. A thread that ``threading.Thread.start()`` has created
    but whose OS thread has not run yet has ``thread_id == 0``, which CPython 3.13's check
    (traceback.c tstate_is_freed / _PyMem_IsULongFreed) reads as freed: the dump is the header plus
    "<freed thread state>" and no stack at all. That is a thread being started while the Windows
    loader lock is held (the new thread waits in its DLL attach): exactly when the GUI thread is
    likely stuck too - in Thread.start() waiting for it, or in a DLL load (VM 2026-12-10, F5;
    reproduced in tests/unit/test_gui_stall_watch.py with LdrLockLoaderLock).

    So one daemon thread of our own, started on the first arm, waits for the same deadline (plus
    _SAMPLER_GRACE_S). Re-arms only move the deadline (no wake-up per tick: it wakes about once per
    timeout); cancel clears it. Past the deadline with no re-arm it reads the crash log since the arm.
    Only when faulthandler's "Timeout (" header is there WITHOUT the armed (GUI) thread's own
    "Thread 0x..." block does it write that thread's stack from ``sys._current_frames()``, under the
    same header. No header yet: it waits one more grace period and looks again (faulthandler may just
    be late); still none - the watchdog never fired - and it writes nothing. It needs the GIL, so a stall that
    holds the GIL in C code is still faulthandler's alone; one that waits (a lock, I/O, a Qt call,
    Thread.start) is covered. Never raises."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._deadline: Optional[float] = None
        self._armed_at = 0.0
        self._timeout = 0.0
        self._ident: Optional[int] = None
        self._size: Optional[int] = None
        self._gen = 0
        self._thread: Optional[threading.Thread] = None

    def arm(self, timeout_s: float, size: Optional[int]) -> None:
        now = time.monotonic()
        with self._cond:
            self._gen += 1
            self._ident = threading.get_ident()
            self._timeout = float(timeout_s)
            self._armed_at = now
            self._size = size
            idle = self._deadline is None
            self._deadline = now + float(timeout_s) + _SAMPLER_GRACE_S
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="NST-StallSampler", daemon=True)
                self._thread.start()
            elif idle:
                self._cond.notify()

    def cancel(self) -> None:
        with self._cond:
            self._gen += 1
            self._deadline = None

    def _run(self) -> None:
        while True:
            try:
                with self._cond:
                    while self._deadline is None:
                        self._cond.wait()
                    left = self._deadline - time.monotonic()
                    if left > 0:
                        self._cond.wait(left)
                        continue
                    self._deadline = None   # once per arm
                    gen, ident, size = self._gen, self._ident, self._size
                    armed_at, timeout = self._armed_at, self._timeout
                self._sample(gen, ident, size, armed_at, timeout)
            except Exception:
                pass

    def _sample(self, gen: int, ident: Optional[int], size: Optional[int], armed_at: float,
                timeout: float) -> None:
        if ident is None or _file is None:
            return
        state = _faulthandler_dump_state(size, ident)
        if state == _DUMP_ABSENT:
            # faulthandler's watchdog may be late to write: one more grace period, then look again.
            with self._cond:
                if gen != self._gen:
                    return
                self._cond.wait(_SAMPLER_GRACE_S)   # a re-arm (the stall ended) wakes this early
                if gen != self._gen:
                    return
            state = _faulthandler_dump_state(size, ident)
        if state != _DUMP_NO_GUI_STACK:   # faulthandler has the GUI stack, or it never fired
            return
        frame = sys._current_frames().get(ident)
        if frame is None:
            return
        stack = "".join(traceback.format_stack(frame))
        del frame
        with self._cond:
            if gen != self._gen:   # re-armed meanwhile: the stall ended, this is not its stack
                return
        late = time.monotonic() - armed_at
        import datetime   # faulthandler's own header format: "Timeout (0:00:03)!"
        _write("Timeout (%s)! faulthandler's dump has no stack; the GUI thread (0x%08x) as NetSpeedTray's "
               "own sampler saw it %.1f s after the last heartbeat (most recent call last):\n%s"
               % (datetime.timedelta(seconds=timeout), ident, late, stack))


def _faulthandler_dump_state(size: Optional[int], ident: int) -> str:
    """What faulthandler has written since the crash log was ``size`` long: _DUMP_ABSENT (no "Timeout ("
    header), _DUMP_GUI_STACK (the header, then the thread ``ident``'s own "Thread 0x..." / "Current
    thread 0x..." block with at least one frame) or _DUMP_NO_GUI_STACK (the header without that block -
    e.g. the walk stopped at "<freed thread state>" before reaching it). Unknown size: _DUMP_ABSENT."""
    fh = _file
    if fh is None or size is None:
        return _DUMP_ABSENT
    try:
        with _lock:   # the same lock as _write: a TextIO buffer is not safe to flush from two threads
            fh.flush()
        with open(crash_log_path(), "rb") as rf:
            rf.seek(size)
            new = rf.read(256 * 1024)
        at = new.find(_STALL_DUMP_MARK)
        if at < 0:
            return _DUMP_ABSENT
        # CPython writes the id as "0x" + zero-padded lowercase hex (traceback.c write_thread_id).
        block = re.compile(rb"(?:Current thread|Thread) 0x0*%x \(most recent call first\):\r?\n  File \""
                           % ident)
        return _DUMP_GUI_STACK if block.search(new, at) else _DUMP_NO_GUI_STACK
    except Exception:
        return _DUMP_ABSENT


_sampler = _StallSampler()


def arm_stall_dump(timeout_s: float) -> bool:
    """(Re)arm the GUI-stall watchdog (core/gui_stall_watch.py): unless called again or cancelled
    within ``timeout_s``, faulthandler writes every thread's stack here, headed "Timeout (...)!".

    This is ``faulthandler.dump_traceback_later`` - separate from the startup fault handler
    (``enable``/``startup_complete`` never touch it, and it never reports access violations). Its C
    watchdog thread blocks on a timed lock wait; it only wakes to be cancelled by the next re-arm or
    to write a dump. Returns False (nothing armed) when the crash log is not open."""
    global _stall_armed_size
    fh = _file
    if fh is None:
        return False
    try:
        faulthandler.dump_traceback_later(timeout_s, repeat=False, file=fh)   # flushes fh first
    except Exception:
        _stall_armed_size = None
        return False
    try:
        _stall_armed_size = os.fstat(fh.fileno()).st_size
    except Exception:
        _stall_armed_size = None
    try:
        _sampler.arm(timeout_s, _stall_armed_size)
    except Exception:
        pass
    return True


def stall_dump_written() -> bool:
    """True when the crash log grew since the last ``arm_stall_dump`` AND the new bytes hold a
    faulthandler "Timeout (" header - i.e. the watchdog really fired (an exception record appended
    meanwhile does not count). Called only on a late tick; never raises."""
    fh, start = _file, _stall_armed_size
    if fh is None or start is None:
        return False
    try:
        fh.flush()
        if os.fstat(fh.fileno()).st_size <= start:
            return False
        with open(crash_log_path(), "rb") as rf:
            rf.seek(start)
            return _STALL_DUMP_MARK in rf.read(256 * 1024)
    except Exception:
        return False


def cancel_stall_dump() -> None:
    """Disarm the GUI-stall watchdog (quit, sleep). Safe when nothing is armed."""
    global _stall_armed_size
    _stall_armed_size = None
    try:
        faulthandler.cancel_dump_traceback_later()
    except Exception:
        pass
    try:
        _sampler.cancel()
    except Exception:
        pass


def enable(argv=None) -> Optional[str]:
    """Arm the crash log. Returns its path, or None if it could not be opened. Idempotent."""
    global _file
    if _file is not None:
        return crash_log_path()
    try:
        folder = crash_log_dir()
        os.makedirs(folder, exist_ok=True)
        path = crash_log_path()
        _rotate(path)
        # Line-buffered text in append mode; faulthandler writes to its fd directly.
        _file = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
        args = " ".join(list(sys.argv[1:] if argv is None else argv))[:200]
        _write("%s start pid %d%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(),
                                        " args: " + args if args else ""))
        faulthandler.enable(file=_file, all_threads=True)
        sys.excepthook = _sys_hook
        threading.excepthook = _thread_hook
        return path
    except Exception:
        _file = None
        return None
