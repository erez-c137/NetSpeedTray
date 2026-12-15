"""
Threads that outlive their window or their bounded wait at quit.

A quit must never hang, so every worker gets a bounded wait - but some work cannot be interrupted
from outside (a DNS lookup in gethostbyname, urlopen's 10 s update check, a WMI call). A QThread
still running when Python tears the process down aborts it ("QThread: Destroyed while thread is
still running" -> a crash dialog on top of a normal quit). Such threads are handed to ``outlived``:
kept referenced so nothing destroys them, and ``any_running`` tells monitor.py's ``_finish`` to
end the process with ``os._exit`` instead - the same answer database.py gives a migration that
outlived its wait. Nothing they do at that point matters: config and history are already saved.
"""
from __future__ import annotations

import logging
import threading
from typing import Dict, List, Tuple

logger = logging.getLogger("NetSpeedTray.ThreadReaper")

_OUTLIVED: List[object] = []
_RETIRING_QT_THREADS: Dict[int, Tuple[object, object]] = {}
_lock = threading.Lock()


def _is_running(thread) -> bool:
    try:
        if hasattr(thread, "isRunning"):
            return thread.isRunning() is True
        return thread.is_alive() is True
    except RuntimeError:                    # its C++ side is already gone
        return False


def outlived(thread, what: str) -> bool:
    """Record ``thread`` if it is still running. True when it was."""
    if thread is None or not _is_running(thread):
        return False
    try:
        # A Qt parent would delete it (C++ side) when the parent goes, whatever Python holds.
        if hasattr(thread, "setParent"):
            thread.setParent(None)
    except RuntimeError:
        pass
    with _lock:
        if not any(t is thread for t in _OUTLIVED):
            _OUTLIVED.append(thread)
    logger.warning("%s did not stop within its wait at quit; the process will exit without "
                   "waiting for it.", what)
    return True


def retire_qt_thread(thread, worker, what: str) -> None:
    """Stop a window's read-only worker without waiting on the GUI thread.

    The caller has stopped scheduling work and connected finished to worker.deleteLater.
    Keep both wrappers alive until Qt deletes the thread after the current slot returns.
    """
    key = id(thread)

    def forget_thread() -> None:
        with _lock:
            _RETIRING_QT_THREADS.pop(key, None)

    thread.setParent(None)
    with _lock:
        _RETIRING_QT_THREADS[key] = (thread, worker)
    thread.destroyed.connect(forget_thread)
    thread.finished.connect(thread.deleteLater)
    if _is_running(thread):
        logger.debug("%s thread still running at close; releasing without blocking", what)
        thread.quit()
    else:
        thread.deleteLater()


def any_running() -> bool:
    with _lock:
        _OUTLIVED[:] = [t for t in _OUTLIVED if _is_running(t)]
        return bool(_OUTLIVED) or any(_is_running(thread) for thread, _ in _RETIRING_QT_THREADS.values())
