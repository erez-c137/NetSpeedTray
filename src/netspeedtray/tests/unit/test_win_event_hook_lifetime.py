"""
A WinEventHook never outlives its QObject, and its native callback never calls into a deleted one.

The hook is a QObject AND a thread with a real SetWinEventHook behind it. Before this was fixed, the
thread knew nothing about the QObject's C++ side: when its owner was destroyed (the widget deleted
without cleanup(), sip.delete, a parent going away) the thread kept running for the rest of the
process, its system-wide hook kept firing, and every event ran ``self._internal_event_received.emit``
on a deleted object from the hook thread. The integration/2.2.3 suite carried 9 such threads by the
time it died with an access violation (2026-12-01).

Real hooks on a real event: EVENT_OBJECT_NAMECHANGE raised by NotifyWinEvent on a window this test
creates (an out-of-context hook delivers our own process's events too), so nothing depends on what
the desktop happens to be doing. The end-to-end checks run in a child process, so a native crash is
a non-zero exit code here, not a dead pytest.
"""
import ctypes
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QWidget

from netspeedtray.utils import win_event_hook as weh
from netspeedtray.utils.win_event_hook import WinEventHook

SRC = Path(__file__).resolve().parents[3]
EVENT_OBJECT_NAMECHANGE = 0x800C

_CHILD = textwrap.dedent(r'''
    import ctypes, faulthandler, os, sys, time
    faulthandler.enable()
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6 import sip
    from PyQt6.QtCore import QObject
    from PyQt6.QtWidgets import QApplication
    import win32con, win32gui
    from netspeedtray.utils.win_event_hook import WinEventHook

    EV = 0x800C                                  # EVENT_OBJECT_NAMECHANGE
    app = QApplication([])
    hwnd = win32gui.CreateWindow("STATIC", "nst", win32con.WS_OVERLAPPED, 0, 0, 10, 10, 0, 0, 0, None)

    def fire(n=5):
        for _ in range(n):
            ctypes.windll.user32.NotifyWinEvent(EV, hwnd, 0, 0)
        deadline = time.monotonic() + 0.4
        while time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)

    mode = sys.argv[1]
    seen = []
    owner = QObject()
    hook = WinEventHook(EV, debounce_ms=10, parent=owner if mode == "owner" else None)
    hook.event_triggered.connect(seen.append)
    hook.start()
    assert hook._ready.wait(2.0), "hook thread never got ready"
    fire()
    assert seen, "the hook delivered nothing while its QObject was alive"
    sip.delete(owner if mode == "owner" else hook)
    fire()                                        # events after the QObject is gone
    hook.join(2.0)
    print("ALIVE_AFTER_DELETE", hook.is_alive(), flush=True)
    hook.stop()                                   # still safe on a deleted hook; idempotent
    hook.stop()
    fire()
    print("DONE", flush=True)
''')


def _run_child(mode):
    env = dict(os.environ, PYTHONPATH=str(SRC), PYTHONIOENCODING="utf-8")
    return subprocess.run([sys.executable, "-c", _CHILD, mode], env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=60)


@pytest.mark.parametrize("mode", ["owner", "self"])
def test_hook_thread_ends_with_its_qobject_and_never_emits_through_it(mode):
    """``owner``: the hook's parent is deleted (Qt deletes the hook with it); ``self``: the hook itself
    is sip.delete'd. Either way the thread must end and no event may reach the deleted object."""
    res = _run_child(mode)
    assert res.returncode == 0, f"child died ({res.returncode}):\n{res.stdout}\n{res.stderr[-3000:]}"
    assert "ALIVE_AFTER_DELETE False" in res.stdout, (
        f"the hook thread outlived its QObject:\n{res.stdout}\n{res.stderr[-2000:]}")
    assert "has been deleted" not in res.stderr, res.stderr[-2000:]
    assert "DONE" in res.stdout


# --- in-process: the callback's guard, stop() hygiene, the owners --------------------------------

def test_callback_after_the_qobject_is_destroyed_is_a_silent_noop(q_app):
    """The native callback can be mid-dispatch when the GUI thread destroys the QObject. It must
    return quietly: before the fix it emitted through the deleted object (RuntimeError raised inside a
    ctypes callback, printed on every event for the rest of the run)."""
    hook = WinEventHook(EVENT_OBJECT_NAMECHANGE)
    sip.delete(hook)
    hook.callback(None, EVENT_OBJECT_NAMECHANGE, 0x1234, 0, 0, 0, 0)   # must not raise


def test_stop_is_idempotent_and_safe_after_destroy_and_from_another_thread(q_app):
    hook = WinEventHook(EVENT_OBJECT_NAMECHANGE, debounce_ms=50)
    hook.start()
    assert hook._ready.wait(2.0)
    errors = []

    def stop_elsewhere():
        try:
            hook.stop()
        except Exception as e:      # pragma: no cover - the failure we guard against
            errors.append(e)

    t = threading.Thread(target=stop_elsewhere)
    t.start()
    t.join(5.0)
    hook.join(2.0)
    assert not errors and not hook.is_alive()
    sip.delete(hook)
    hook.stop()                     # after destroy
    hook.stop()                     # and again


def test_no_wm_quit_reaches_a_finished_hooks_recycled_thread_id(q_app):
    """When the thread ends it forgets its id, so a late destroy can never post WM_QUIT to whatever
    thread Windows hands that id to next."""
    hook = WinEventHook(EVENT_OBJECT_NAMECHANGE)
    hook.start()
    assert hook._ready.wait(2.0)
    hook.stop()
    hook.join(2.0)
    assert hook._thread_id is None
    with patch.object(weh, "_PostThreadMessageW") as post:
        sip.delete(hook)
    post.assert_not_called()


def _hook_threads():
    return [t for t in threading.enumerate() if isinstance(t, WinEventHook) and t.is_alive()]


def test_system_event_handler_hooks_die_with_the_widget(q_app):
    """The widget destroyed without cleanup() (a test's teardown, a failed start): the handler's
    hooks must not keep running - they are its Qt children and stop with it."""
    from netspeedtray.core import system_events as se_mod
    before = set(_hook_threads())
    widget = QWidget()
    handler = se_mod.SystemEventHandler(widget)
    with patch.object(se_mod, "get_taskbar_info") as tb:
        tb.return_value.hwnd = 0          # no move/size hook: foreground + desktop reorder only
        handler.start()
    started = [h for h in (handler.foreground_hook, handler.reorder_hook) if h is not None]
    try:
        assert started and all(h.is_alive() for h in started)
        sip.delete(widget)
        for h in started:
            h.join(2.0)
        assert not [h for h in started if h.is_alive()], "hooks outlived their destroyed handler"
        assert set(_hook_threads()) <= before
    finally:
        for h in started:
            h.stop()


def test_side_bar_watcher_hook_dies_with_the_watcher(q_app):
    from netspeedtray.core import side_bar_watcher as sbw
    made = []

    def factory(taskbar_hwnd, watched, on_event):
        hook = WinEventHook(EVENT_OBJECT_NAMECHANGE)    # a real hook, on a harmless event
        hook.event_triggered.connect(on_event)
        hook.start()
        made.append(hook)
        return hook

    watcher = sbw.SideBarWatcher(lambda: None, lambda full: None, hook_factory=factory,
                                 read_alignment=lambda: None)
    with patch.object(sbw.taskbar_utils, "find_classic_layout_hwnds", return_value=(11, 22, 33)):
        watcher.attach(0x5150)
    try:
        assert len(made) == 1 and made[0]._ready.wait(2.0) and made[0].is_alive()
        assert made[0].parent() is watcher
        sip.delete(watcher)
        made[0].join(2.0)
        assert not made[0].is_alive(), "the side-bar hook outlived its watcher"
    finally:
        for h in made:
            h.stop()


def test_detach_retires_the_side_bar_hook(q_app):
    from netspeedtray.core import side_bar_watcher as sbw
    made = []

    def factory(taskbar_hwnd, watched, on_event):
        hook = WinEventHook(EVENT_OBJECT_NAMECHANGE)
        hook.start()
        made.append(hook)
        return hook

    watcher = sbw.SideBarWatcher(lambda: None, lambda full: None, hook_factory=factory,
                                 read_alignment=lambda: None)
    try:
        with patch.object(sbw.taskbar_utils, "find_classic_layout_hwnds", return_value=(11, 22, 33)):
            watcher.attach(0x5150)
        assert made[0]._ready.wait(2.0)
        watcher.detach()
        made[0].join(2.0)
        assert not made[0].is_alive()
    finally:
        for h in made:
            h.stop()
        sip.delete(watcher)


def test_a_dead_hwnd_installs_no_hook(q_app):
    """pywin32's GetWindowThreadProcessId does not raise for a handle that is not a window: it returns
    thread 0 and an UNINITIALISED process id. The hook then went on to watch that random process -
    or, when the garbage was 0, every process (a SYSTEM-WIDE LOCATIONCHANGE stream for a process-scoped
    side-bar hook). Unit tests with fake taskbar handles left nine such threads running in the
    2.2.3 suite. A window that does not exist must install nothing and end the thread."""
    import win32con
    import win32gui
    hwnd = win32gui.CreateWindow("STATIC", "gone", win32con.WS_OVERLAPPED, 0, 0, 10, 10, 0, 0, 0, None)
    win32gui.DestroyWindow(hwnd)                       # a real handle value that is no window now
    for process_scope in (False, True):
        hook = WinEventHook(weh.EVENT_OBJECT_LOCATIONCHANGE, hwnd_to_watch=hwnd, process_scope=process_scope)
        # A failing fake install (0): without the guard _run_hook returns at once instead of pumping.
        with patch.object(weh, "_SetWinEventHook", return_value=0) as setter:
            hook._run_hook()
        assert not setter.called, f"hooked a dead window: pid/tid {setter.call_args.args[4:6]}"
