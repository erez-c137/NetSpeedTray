"""
Windows System Event Hook Utility.

Provides a threaded listener for system-wide WinEvents, allowing the main
application to react to events like foreground window changes without polling.
"""

import logging
import functools
import threading
import ctypes
from ctypes import wintypes, windll, byref
from typing import FrozenSet, Optional, Union

import win32process

from PyQt6.QtCore import QObject, pyqtSignal, QTimer

logger = logging.getLogger("NetSpeedTray.WinEventHook")

# Ctypes definitions for the Windows API
WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD
)

# WinEvent Constants
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
# A window's children changed Z-order. For top-level windows the source is the desktop
# window (#32769): explorer fires it right before it raises the taskbar over the widget.
EVENT_OBJECT_REORDER = 0x8004
EVENT_SYSTEM_MOVESIZEEND = 0x000B # Fired when a window finishes moving or resizing
# idObject of an event about the window itself (not its caret / cursor / scroll bars / a child element).
OBJID_WINDOW = 0
WINEVENT_OUTOFCONTEXT = 0x0000
# Drop events raised by our own process (e.g. the widget's own re-seat echoing back as a
# reorder). The caller's periodic safety net still covers anything our own UI does.
WINEVENT_SKIPOWNPROCESS = 0x0002
_WM_QUIT = 0x0012
_PM_NOREMOVE = 0x0000
# How long stop() waits for a just-started hook thread to install its hook and message
# queue, so it can always be told to unhook (a SYSTEM-WIDE hook must never leak).
_THREAD_READY_TIMEOUT_S = 2.0

# A private user32 handle with explicit prototypes: HWINEVENTHOOK is pointer-sized, so the
# default int restype would truncate it on 64-bit Python. Private, so the global
# windll.user32 prototypes other modules rely on are untouched.
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_SetWinEventHook = _user32.SetWinEventHook
_SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WINEVENTPROC,
                             wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
_SetWinEventHook.restype = wintypes.HANDLE
_UnhookWinEvent = _user32.UnhookWinEvent
_UnhookWinEvent.argtypes = [wintypes.HANDLE]
_UnhookWinEvent.restype = wintypes.BOOL
_PeekMessageW = _user32.PeekMessageW
_PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT,
                          wintypes.UINT, wintypes.UINT]
_PeekMessageW.restype = wintypes.BOOL
_PostThreadMessageW = _user32.PostThreadMessageW
_PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_PostThreadMessageW.restype = wintypes.BOOL


class _HookLife:
    """The part of a hook's state its native callback and its owner's ``destroyed`` handler share.

    Plain Python, never Qt: it stays valid after the QObject's C++ side is gone, so the hook thread
    can always ask "may I still touch Qt?" without touching a possibly deleted object. ``lock`` makes
    that question and the emit that follows one step - the GUI thread takes the same lock before it
    marks the QObject dead, so it can never be destroyed between the check and the emit."""

    __slots__ = ("lock", "qt_alive", "stop_requested", "thread_id")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.qt_alive = True
        self.stop_requested = False
        self.thread_id: Optional[int] = None


def _on_hook_qobject_destroyed(life: _HookLife, *_args) -> None:
    """``destroyed`` of the hook's QObject (its parent was deleted, sip.delete, or GC): never call
    into it again, and stop the thread - a hook must not outlive its owner. Runs on the GUI thread;
    holds only ``life``, never the hook (a closure over the hook would keep it alive and could run
    after its wrapper is gone)."""
    with life.lock:
        life.qt_alive = False
        already_stopping = life.stop_requested
        life.stop_requested = True
        # Read under the lock: run() clears it (under the same lock) as the thread ends, so a
        # WM_QUIT can never reach a recycled thread id.
        tid = life.thread_id
        if tid is not None and not already_stopping:
            _PostThreadMessageW(tid, _WM_QUIT, 0, 0)


class WinEventHook(QObject, threading.Thread):
    """
    Listens for a specific WinEvent in a separate thread and emits signals.
    This implementation is thread-safe, using signals and slots to communicate
    from the hook's worker thread back to the main GUI thread.
    """
    event_triggered = pyqtSignal(int)
    event_triggered_debounced = pyqtSignal(int)

    # Internal signal for safe cross-thread communication
    _internal_event_received = pyqtSignal(int)

    def __init__(self, event_to_watch: int, hwnd_to_watch: int = 0, debounce_ms: Optional[int] = None,
                 parent=None, source_hwnd_filter: Optional[Union[int, FrozenSet[int]]] = None,
                 skip_own_process: bool = False, object_id_filter: Optional[int] = None,
                 process_scope: bool = False):
        """
        Initializes the hook.

        source_hwnd_filter: when set, events whose source HWND differs are dropped on the hook
        thread, before they cross into Qt - for a system-wide hook (hwnd_to_watch=0) on a
        frequent event where only one source matters (EVENT_OBJECT_REORDER on the desktop).
        One HWND, or a frozenset of HWNDs (any of them passes); see set_source_hwnd_filter.
        skip_own_process: add WINEVENT_SKIPOWNPROCESS (ignore events our own process raises).
        object_id_filter: when set, only events with this idObject pass (OBJID_WINDOW: the window
        itself moved, not its caret or a child element).
        process_scope: with hwnd_to_watch, hook that window's whole PROCESS (every thread) instead
        of only its thread.
        """
        super().__init__(parent)
        threading.Thread.__init__(self)
        self.daemon = True
        self._hook = None
        self._is_running = False
        # Shared with the hook thread's callback and with the destroyed handler below (see _HookLife).
        self._life = _HookLife()
        # Set by run() once the hook + message queue exist (or it gave up): stop() waits on it.
        self._ready = threading.Event()
        self._flags = WINEVENT_OUTOFCONTEXT | (WINEVENT_SKIPOWNPROCESS if skip_own_process else 0)

        self.event_to_watch = event_to_watch
        self.hwnd_to_watch = hwnd_to_watch
        self.source_hwnd_filter = source_hwnd_filter
        self.object_id_filter = object_id_filter
        self.process_scope = process_scope
        self.c_callback = WINEVENTPROC(self.callback)

        self._debounced_timer = QTimer()
        self._debounced_timer.setSingleShot(True)
        self._last_hwnd = 0
        if debounce_ms is not None:
            self._debounced_timer.setInterval(debounce_ms)
            self._debounced_timer.timeout.connect(self._emit_debounced_signal)

        # Connect the internal signal to the main-thread handler slot
        self._internal_event_received.connect(self._handle_event_on_main_thread)
        # A hook never outlives its QObject: when Qt destroys it (its parent went, or sip.delete),
        # the thread stops and the callback stops emitting. functools.partial over the plain _life
        # record, not a bound method: it must run after this wrapper's C++ side is gone.
        self.destroyed.connect(functools.partial(_on_hook_qobject_destroyed, self._life))

    # Kept as attributes for callers and tests that read or set them; both live in _life.
    @property
    def _stop_requested(self) -> bool:
        return self._life.stop_requested

    @_stop_requested.setter
    def _stop_requested(self, value: bool) -> None:
        self._life.stop_requested = bool(value)

    @property
    def _thread_id(self) -> Optional[int]:
        return self._life.thread_id

    @_thread_id.setter
    def _thread_id(self, value: Optional[int]) -> None:
        self._life.thread_id = value

    def run(self):
        """The main loop for the hook thread."""
        try:
            self._run_hook()
        finally:
            self._is_running = False
            with self._life.lock:
                self._life.thread_id = None   # gone: nothing may post to this id any more
            self._ready.set()   # never leave stop() waiting

    def _run_hook(self):
        process_id = 0
        thread_id = 0
        if self.hwnd_to_watch != 0:
            try:
                thread_id, process_id = win32process.GetWindowThreadProcessId(self.hwnd_to_watch)
            except Exception as e:
                logger.error(f"Could not get process/thread for HWND {self.hwnd_to_watch}: {e}")
                return
            if not thread_id:
                # The window does not exist (any more - e.g. Explorer restarted). pywin32 does not
                # raise here: it returns thread 0 and an UNINITIALISED process id, so hooking on would
                # watch a random process - or, when that garbage is 0, every process on the desktop.
                logger.warning("HWND %s is not a window; not hooking event %s.",
                               self.hwnd_to_watch, self.event_to_watch)
                return
            if self.process_scope:
                thread_id = 0
        if self._stop_requested:
            return
        # A local reference to the ctypes thunk for as long as the hook can call it (until
        # UnhookWinEvent below has returned), whatever happens to this object's attributes.
        c_callback = self.c_callback
        self._hook = _SetWinEventHook(
            self.event_to_watch, self.event_to_watch, None, c_callback,
            process_id, thread_id, self._flags
        )
        if not self._hook:
            logger.error(f"SetWinEventHook failed for event {self.event_to_watch}.")
            return
        try:
            # Force this thread's message queue into existence BEFORE publishing the thread
            # id, so stop()'s WM_QUIT can never be posted to a thread without a queue (and
            # silently dropped, leaving the hook installed).
            msg = wintypes.MSG()
            _PeekMessageW(byref(msg), None, 0, 0, _PM_NOREMOVE)
            self._thread_id = windll.kernel32.GetCurrentThreadId()
            self._is_running = True
            self._ready.set()
            logger.debug("WinEventHook started successfully for event %s in thread %d.", self.event_to_watch, self._thread_id)
            while not self._stop_requested and windll.user32.GetMessageW(byref(msg), 0, 0, 0) > 0:
                windll.user32.TranslateMessage(byref(msg))
                windll.user32.DispatchMessageW(byref(msg))
        finally:
            _UnhookWinEvent(self._hook)
            self._hook = None
            del c_callback
            logger.debug("WinEventHook stopped and unhooked for event %s.", self.event_to_watch)

    def callback(self, hWinEventHook, event, hwnd, idObject, idChild, dwEventThread, dwmsEventTime):
        """
        The C-compatible callback. Runs on the worker thread.
        Its ONLY job is to emit the internal signal to safely cross the thread boundary
        (after the optional source filter).
        """
        # idObject first: the cheapest test, and the one that drops the bulk of a process-scoped
        # LOCATIONCHANGE stream (Explorer reports every cursor move as OBJID_CURSOR - rc.2 L4).
        if self.object_id_filter is not None and idObject != self.object_id_filter:
            return
        flt = self.source_hwnd_filter
        if flt is not None:
            if isinstance(flt, frozenset):
                if (hwnd or 0) not in flt:
                    return
            elif (hwnd or 0) != flt:
                return
        life = self._life
        with life.lock:
            # The QObject may have been destroyed (or the hook stopped) since the event was queued
            # to this thread: never emit through a deleted object.
            if not life.qt_alive or life.stop_requested:
                return
            try:
                self._internal_event_received.emit(hwnd or 0)
            except RuntimeError:
                life.qt_alive = False   # deleted behind our back (cannot happen with the lock; belt)

    def set_source_hwnd_filter(self, hwnds: Optional[Union[int, FrozenSet[int]]]) -> None:
        """Replace the source filter while the hook runs (one attribute store, read by the hook
        thread's callback - atomic in CPython)."""
        self.source_hwnd_filter = hwnds

    def _handle_event_on_main_thread(self, hwnd: int):
        """
        This slot runs on the main GUI thread, thanks to the signal/slot connection.
        It is now safe to interact with QTimer and emit public signals.
        """
        # Emit the raw, immediate signal safely.
        self.event_triggered.emit(hwnd)

        # If debouncing is enabled, store the latest HWND and restart the timer safely.
        if self._debounced_timer.interval() > 0:
            self._last_hwnd = hwnd
            self._debounced_timer.start()

    def _emit_debounced_signal(self):
        """Fires on the main thread after the debounce timer finishes."""
        self.event_triggered_debounced.emit(self._last_hwnd)

    def stop(self):
        """
        Stops the event listener thread, and with it the hook. Safe at any point: when the
        thread was started but has not finished installing the hook yet, this waits (bounded)
        for it, so a start() followed at once by stop() still unhooks - leaking a system-wide
        hook would keep a thread and a cross-process event stream alive for the whole session.
        Idempotent, and safe from any thread and after the QObject's C++ side was destroyed.
        """
        life = self._life
        life.stop_requested = True
        # The debounce timer lives on the GUI thread; only touch it there (and only while it exists).
        if threading.current_thread() is threading.main_thread():
            try:
                if self._debounced_timer.isActive():
                    self._debounced_timer.stop()
            except RuntimeError:
                pass   # already destroyed
        if self.ident is None:
            return   # never started: nothing to unhook
        if self.ident == threading.get_ident():
            return   # called on the hook thread itself (from a slot): the loop checks the flag
        if life.thread_id is None:
            self._ready.wait(_THREAD_READY_TIMEOUT_S)
        if life.thread_id is not None and self.is_alive():
            _PostThreadMessageW(life.thread_id, _WM_QUIT, 0, 0)
        self._is_running = False
